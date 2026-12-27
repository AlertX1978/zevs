"""
In-memory dashboard state and the reducer that folds parsed events into it.

`DashboardState.apply()` consumes the normalized events produced by `parser.py`.
`snapshot()` returns the full JSON-serializable state (REST `/api/state`, first WebSocket
message) and `flush()` returns only what changed since the previous flush (WebSocket
updates, throttled by the caller). Everything here is synchronous and free of I/O; the
current time is always passed in, so the behaviour is deterministic in tests.

"""

from __future__ import annotations

import bisect
import contextlib
import itertools
import logging
import math
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from .config import CANDLE_BUFFER, TELEMETRY_HOURS
from .equity import FORCE_MIN_GAP_S, EquityTracker
from .exit_reasons import ExitReasonBook
from .journal import parse_paper_epoch
from .labels import SINGLE_ENGINE_ID_RE, SINGLE_ENGINE_STRATEGY_ID
from .position_history import SNAPSHOT_ROWS, PositionHistory, return_pct, rows_from_records
from .safe import Throttle
from .strategy_pnl import (
    DEPLOYMENT_RISK_PREFIX,
    MAX_STRATEGIES,
    OTHER,
    UNATTRIBUTED,
    Acc,
    Segments,
    StrategyPnlBook,
    resolve_label,
    rollup,
)
from .strategy_pnl import (
    FORCE_MIN_GAP_S as PNL_FORCE_MIN_GAP_S,
)
from .streams import StreamReport
from .telemetry import TelemetryBook

LOG = logging.getLogger("dashboard.state")

STALE_AFTER_SECONDS = 10.0
MAX_FUTURE_CANDLE_S = 120.0
MAX_SEEN_EVENT_IDS = 5000
EQUITY_SETTLE_S = 1.0  # no equity sample this soon after an order/position/account event
EQUITY_LOAD_WAIT_S = 15.0
PNL_UPDATE_INTERVAL_S = 2.0  # the per-strategy P&L table travels in updates at most this often
PNL_NEW_POINTS_PER_UPDATE = 20  # new curve points per strategy in one update (a cap, not a rate)
# a telemetry `exit` entry this close (seconds) to a position's close names its exit reason
EXIT_MATCH_S = 5.0
# telemetry entries / history rows looked at for that (bounded, never the whole log)
EXIT_LOOKBACK = 60
# Patch D72: the kinds of event that make up the trading state of the node's current run
TRADING_KINDS = frozenset({"order", "position", "account"})
EPOCH_FUTURE_SLACK_S = (
    60.0  # a paper run that "started" later than this is not a readable start time
)
DIFFER_GRACE_S = 30.0  # the Monitor and the paper account may disagree this long before it is said
MONITOR_NOTE = (
    "The Monitor's open positions differ from the paper account's. "
    "The account's own balance and equity are shown, not the Monitor's sums."
)
UNKNOWN_START_NOTE = (
    "The start time of this paper run could not be read, so positions of an earlier run "
    "cannot be told apart. Check the open positions against the paper account."
)
MAX_UNSCREENED = 10_000  # trading events kept to be sorted out when the first epoch becomes known
MAX_TRACKED_FILL_POSITIONS = 200  # open positions whose fills are summed for the fees column
MAX_FILLS_PER_POSITION = 200

ORDER_EVENT_STATUS = {
    "Initialized": "INITIALIZED",
    "Denied": "DENIED",
    "Emulated": "EMULATED",
    "Released": "RELEASED",
    "Submitted": "SUBMITTED",
    "Accepted": "ACCEPTED",
    "Rejected": "REJECTED",
    "Canceled": "CANCELED",
    "Expired": "EXPIRED",
    "Triggered": "TRIGGERED",
    "PendingUpdate": "PENDING_UPDATE",
    "PendingCancel": "PENDING_CANCEL",
}
STATUS_RANK = {
    "INITIALIZED": 0,
    "EMULATED": 1,
    "RELEASED": 2,
    "SUBMITTED": 3,
    "ACCEPTED": 4,
    "TRIGGERED": 5,
    "PARTIALLY_FILLED": 6,
}
CLOSED_ORDER_STATUSES = frozenset({"DENIED", "REJECTED", "CANCELED", "EXPIRED", "FILLED"})
PENDING_ORDER_STATUSES = frozenset({"PENDING_UPDATE", "PENDING_CANCEL"})
REVERT_PENDING_EVENTS = frozenset(
    {"Updated", "ModifyRejected", "ModifyDenied", "CancelRejected", "CancelDenied"},
)
POSITION_FIELDS = (
    "instrument_id",
    "strategy_id",
    "account_id",
    "side",
    "signed_qty",
    "quantity",
    "avg_px_open",
    "peak_quantity",
    "last_px",
    "currency",
    "realized_pnl",
    "unrealized_pnl",
    "ts_opened",
    "ts_event",
)


def _dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _fmt(value: Decimal, places: int | None = None) -> str:
    if places is not None:
        try:
            value = round(value, places)
        except InvalidOperation:  # Patch DB1: too many digits to round (a price of 1e300)
            pass
    return format(value, "f")


def _ns_to_s(ns: int | None) -> float | None:
    return None if ns is None else ns / 1e9


@dataclass
class InstrumentState:
    """
    Latest market data and a rolling 1-second mid-price history of one instrument.
    """

    instrument_id: str
    quote: dict[str, Any] | None = None
    trade: dict[str, Any] | None = None
    mark: dict[str, Any] | None = None
    index: dict[str, Any] | None = None
    funding: dict[str, Any] | None = None
    last_rx: float | None = None
    history: deque[tuple[int, float]] = field(default_factory=deque)
    history_sent_from: int = 0

    def mid(self) -> Decimal | None:
        """
        Return the current mid price, if a quote has been seen.
        """
        if self.quote is None:
            return None
        bid, ask = _dec(self.quote["bid"]), _dec(self.quote["ask"])
        if bid is None or ask is None:
            return None
        return (bid + ask) / 2

    def reference_price(self) -> Decimal | None:
        """
        Return the price used to value positions: mark price, else mid price.
        """
        if self.mark is not None:
            return _dec(self.mark["value"])
        return self.mid()


class DashboardState:
    """
    Everything the dashboard shows, kept in memory and updated by `apply()`.
    """

    def __init__(
        self,
        *,
        environment: str = "demo",
        msgbus_streams: bool = True,
        history_seconds: int = 3600,
        max_events: int = 200,
        max_closed_orders: int = 100,
        max_orders: int = 500,
        max_instruments: int = 64,
        candle_buffer: int = CANDLE_BUFFER,
        journal: Any | None = None,
        telemetry_hours: float = TELEMETRY_HOURS,
        exit_reason_store: bool = False,
    ) -> None:
        self.environment = environment
        # Paper session journal (Patch D18): receives the trading events of a paper epoch. Optional
        # and duck-typed (`journal.PaperJournal`); it never affects what the state shows.
        self.journal = journal
        # Local paper trading (Demo): simulated account, set from the node's published status.
        self.paper = False
        # Opaque id of the trading state shown; when the node publishes a different one the
        # account/order/position state is discarded (mode switch, paper restart/reset).
        self.trading_epoch: str | None = None
        self._reset_pending = False
        # Patch D72: when the node's current PAPER run began (UNIX seconds; None for a real mode or an
        # unreadable epoch), the oldest trading event applied before any epoch was known, how many
        # events older than the run were left out, and what the node's account says it holds
        self._epoch_start_ns: int | None = None
        self._epoch_start_bad = False
        self._unscreened_min_ns: int | None = None
        self._unscreened: list[tuple[Any, ...]] = []
        self._unscreened_lost = False
        self._replaying = False
        self.pre_epoch_dropped = 0
        self._node_account: dict[str, Any] | None = None
        self._differs_since: float | None = None
        self._monitor_note: str | None = None
        self._account_figures: tuple[Decimal, str] | None = None
        self.msgbus_streams = msgbus_streams
        self.history_seconds = history_seconds
        self.max_closed_orders = max_closed_orders
        self.max_orders = max_orders
        self.max_instruments = max_instruments
        self.candle_buffer = candle_buffer

        self.instruments: dict[str, InstrumentState] = {}
        self.accounts: dict[str, dict[str, Any]] = {}
        self.positions: dict[str, dict[str, Any]] = {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.events: deque[dict[str, Any]] = deque(maxlen=max_events)
        # Candles (Patch 1.1c): instrument -> interval -> bounded deque of
        # (open time s, open, high, low, close, volume). Memory only, nothing is stored; the
        # 1-second series exists nowhere else. Kept apart from `instruments` so a candle stream
        # alone never creates a monitor card.
        self.candles: dict[
            str, dict[str, deque[tuple[int, float, float, float, float, float]]]
        ] = {}
        self._new_candles: dict[str, dict[str, list[list[float]]]] = {}

        self.last_msg_ts: float | None = None
        self.last_heartbeat_ts: float | None = None
        self.redis_connected = False
        self.redis_error: str | None = None
        self.stream_count = 0
        self.stream_report = StreamReport()  # Patch D55: what is followed, ignored and why
        self.messages = 0

        self.seq = 0
        self._event_seq = 0
        self._order_fills: dict[str, list[Decimal]] = {}
        self._closed_order_ids: deque[str] = deque()
        self._seen_event_ids: deque[str] = deque()
        self._seen_event_set: set[str] = set()

        self._dirty_instruments: set[str] = set()
        self._dirty_accounts: set[str] = set()
        self._dirty_positions: set[str] = set()
        self._dirty_orders: set[str] = set()
        self._removed_positions: set[str] = set()
        self._removed_orders: set[str] = set()
        self._new_events: list[dict[str, Any]] = []
        self._status_dirty = True

        # Strategy names/versions (Patch D20), from the node status: strategy id -> label
        self.strategy_labels: dict[str, dict[str, Any]] = {}
        self._labels_dirty = False
        # Running equity and drawdown (Patch D20): the account total, sampled by `sample_equity`
        self.equity = EquityTracker()
        self._new_equity: list[list[float]] = []
        self._equity_force = False
        self.equity_unpriced = 0
        self._equity_ccy: str | None = None
        self._last_trade_event_at = float("-inf")
        self._equity_wait_until: float | None = None
        # Strategy telemetry (Patch 4.2 + 4.3): bounded, memory only, read through GET endpoints (never
        # part of the WebSocket snapshot, so a busy strategy cannot grow the updates)
        self.telemetry = TelemetryBook(telemetry_hours)
        # Per-strategy P&L (Patch 4.4): accounting + bounded P&L curves, fed by the same events
        self.pnl = StrategyPnlBook()
        # Position history (Patch D43): the closed positions of the current trading state
        self.history = PositionHistory()
        # Patch D69: the exit reasons that survive a restart of the dashboard (off unless asked for)
        self.exit_book = ExitReasonBook(enabled=exit_reason_store)
        self.history_step_failures = 0  # Patch DB1: history steps that raised (see `_contained`)
        self._history_log = Throttle()
        self._fills: dict[str, list[dict[str, Any]]] = {}  # position id -> its fills, for the fees
        self._new_pnl_points: dict[str, list[list[float]]] = {}
        self._pnl_force = False
        self._pnl_sent_at = float("-inf")
        self._pnl_sent: dict[str, Any] | None = None
        # Patch D53: the paper session as the last snapshot told it (a change makes a new snapshot)
        self._session_sent: dict[str, Any] | None = None

    # ------------------------------------------------------------------ status

    def set_redis(self, connected: bool, error: str | None = None) -> None:
        """
        Record the Redis connection state (shown in the header).
        """
        if connected != self.redis_connected or error != self.redis_error:
            self._status_dirty = True
        self.redis_connected = connected
        self.redis_error = error

    def set_stream_count(self, count: int) -> None:
        """
        Record how many node message bus streams are currently being consumed.
        """
        if count != self.stream_count:
            self._status_dirty = True
        self.stream_count = count

    def set_stream_report(self, report: Any) -> None:
        """
        Patch D55: record what the consumer says about the streams (the limit, what is ignored by
        class). Anything that is not a well formed report is replaced by an empty one.
        """
        try:
            clean = report.clean() if isinstance(report, StreamReport) else StreamReport()
        except Exception:
            LOG.exception("Stream report refused")
            clean = StreamReport()
        if clean != self.stream_report:
            self._status_dirty = True
        self.stream_report = clean

    def set_node_info(
        self,
        environment: str | None,
        paper: bool,
        trading_epoch: str | None,
        *,
        now: float | None = None,
        child_started_at: float | None = None,
    ) -> bool:
        """
        Take the node's active mode from its published status (the mode is switched at runtime).

        A changed `trading_epoch` means the node discarded its trading state (a paper restart or
        reset, or a switch between testnet/mainnet/paper): accounts, orders, positions and the
        event log are cleared so no ghost positions of the previous account stay on screen.
        Returns True when the trading state was reset.

        Patch D72: a paper epoch ends with the start time of its run, and the node discards its
        trading state at that moment. From then on an order, position or account event older than the
        run is never applied (`apply`). When this is the first epoch the dashboard learns (it has just
        started) and it already applied events older than the run, they are cleared the same way and
        the caller re-reads the event streams (the return value is True), so the result does not depend
        on whether the events or the status arrived first. A real environment (`testnet`, `mainnet`)
        keeps its positions across a node restart, so nothing is left out there.
        """
        reset = False
        if child_started_at is not None and self.journal is not None:
            # a newer node process than the live paper session: seal that session first
            self._journal_call("note_child_start", child_started_at)
        if environment and (environment != self.environment or paper != self.paper):
            self.environment = environment
            self.paper = paper
            self._status_dirty = True
        if trading_epoch and trading_epoch != self.trading_epoch:
            if self.journal is not None:
                # BEFORE the reset: the journal closes the previous paper session from what is
                # still in memory (open positions and their last prices)
                self._journal_call(
                    "on_epoch",
                    trading_epoch,
                    now=time.time() if now is None else now,
                    estimates=self._close_estimates(),
                )
            first = self.trading_epoch is None
            if not first:
                self.reset_trading()
                reset = True
            self.trading_epoch = trading_epoch
            self._learn_epoch_start(trading_epoch, paper, time.time() if now is None else now)
            held, self._unscreened_min_ns = self._unscreened_min_ns, None
            buffered, lost = self._unscreened, self._unscreened_lost
            self._unscreened, self._unscreened_lost = [], False
            if (
                first
                and self._epoch_start_ns is not None
                and held is not None
                and held < self._epoch_start_ns
            ):
                kept = dict(self.telemetry.strategies)  # the decision log is not replayed
                self.reset_trading()
                self.telemetry.strategies.update(kept)
                if lost:
                    reset = True  # too many to sort out here: the caller reads the streams again
                else:
                    self._replay(buffered)
            self._status_dirty = True
        self._refresh_note(time.time() if now is None else now)
        return reset

    def _replay(self, events: list[tuple[Any, ...]]) -> None:
        """
        Patch D72: apply again the trading events that arrived before the epoch was known, now that
        the run's start is known; the ones older than the run are left out by `apply`.
        """
        self._replaying = True
        try:
            for event, now, seeded, entry_ms, source in events:
                self.apply(event, now=now, seeded=seeded, entry_ms=entry_ms, source=source)
        finally:
            self._replaying = False

    def _learn_epoch_start(self, epoch: str, paper: bool, now: float) -> None:
        """
        Patch D72: the start time of the node's paper run, the last part of `demo:<account>:<run>`
        (whole seconds). Not a paper epoch: no start time and nothing to say. A paper epoch whose run
        part is not a plausible time: unknown, and the Monitor says so (`UNKNOWN_START_NOTE`).
        """
        self._epoch_start_ns, self._epoch_start_bad = None, False
        parsed = parse_paper_epoch(epoch) if paper else None
        if parsed is None:
            return
        run = parsed[1]
        if run.isascii() and run.isdigit() and len(run) <= 12:
            started = int(run)
            if 0 < started <= now + EPOCH_FUTURE_SLACK_S:
                self._epoch_start_ns = started * 1_000_000_000
                return
        self._epoch_start_bad = True

    @staticmethod
    def _event_ns(event: dict[str, Any], entry_ms: int | None) -> int | None:
        """
        When a trading event happened (UNIX nanoseconds, compared as whole numbers): its own time,
        else the time of its Redis entry.
        """
        ts = event.get("ts_event")
        if isinstance(ts, int) and not isinstance(ts, bool) and ts > 0:
            return ts
        if isinstance(ts, float) and math.isfinite(ts) and ts > 0:
            return int(ts)
        return entry_ms * 1_000_000 if entry_ms else None

    def _is_pre_epoch(self, event: dict[str, Any], entry_ms: int | None) -> bool:
        """
        Patch D72: whether a trading event belongs to a run before the node's current paper run. An
        event without any time cannot be shown to be current, so it counts as older (the side that
        never shows a phantom position).
        """
        start = self._epoch_start_ns
        if start is None:
            return False
        ts = self._event_ns(event, entry_ms)
        return ts is None or ts < start

    def set_node_account(self, account: Any, *, now: float) -> None:
        """
        Patch D72: take the account block of the node status (its own list of open positions and its
        own equity). Only a block that says it knows the positions and is not stale is used.
        """
        usable: dict[str, Any] | None = None
        if (
            isinstance(account, dict)
            and account.get("paper") is True
            and account.get("positions_known") is True
            and not account.get("stale")
            and isinstance(account.get("positions"), list)
            and all(isinstance(p, dict) for p in account["positions"])
        ):
            parsed = parse_paper_epoch(self.trading_epoch)
            theirs = account.get("epoch")
            if not isinstance(theirs, str) or parsed is None or theirs == parsed[0]:
                equity, currency = _dec(account.get("equity")), account.get("currency")
                usable = {
                    "positions": {
                        (str(p.get("instrument_id") or ""), str(p.get("side") or "").upper())
                        for p in account["positions"]
                    },
                    "figures": (equity, currency)
                    if equity is not None
                    and equity.is_finite()
                    and isinstance(currency, str)
                    and currency
                    else None,
                }
        self._node_account = usable
        self._refresh_note(now)

    def _refresh_note(self, now: float) -> None:
        """
        Patch D72: the one plain line about the open positions. It is said when the node's account
        and the Monitor have listed different open positions for more than `DIFFER_GRACE_S` (events
        and status arrive apart), or at once when the start of the paper run is unreadable. While it
        is said the account's own equity is used for the Monitor's equity.
        """
        account = self._node_account if self.paper else None
        differs = False
        if account is not None:
            mine = {
                (str(p.get("instrument_id") or ""), str(p.get("side") or "").upper())
                for p in self.positions.values()
            }
            differs = mine != account["positions"]
        if not differs:
            self._differs_since = None
        elif self._differs_since is None:
            self._differs_since = now
        mismatch = (
            differs
            and self._differs_since is not None
            and now - self._differs_since >= DIFFER_GRACE_S
        )
        unknown = self.paper and self._epoch_start_bad
        note = MONITOR_NOTE if mismatch else UNKNOWN_START_NOTE if unknown else None
        figures = account["figures"] if account is not None and (mismatch or unknown) else None
        if note != self._monitor_note:
            self._monitor_note = note
            self._status_dirty = True
        if figures != self._account_figures:
            self._account_figures = figures
            self._equity_force = True

    def set_strategy_labels(
        self,
        labels: dict[str, dict[str, Any]],
        epoch: str | None = None,
        *,
        now: float | None = None,
        complete: bool = True,
        gone: dict[str, str] | None = None,
    ) -> None:
        """
        Take the strategy names and versions the node status lists (`epoch`: the trading epoch of
        that same status document, so the paper journal files them under the right session).
        Patch D53: the journal also gets an empty list (every deployment was stopped), and `complete`
        says whether the document was of a shape that lists the deployments at all; `gone` names the
        deployments the document still holds in a state other than running (deployment id -> state).
        """
        if labels != self.strategy_labels:
            self.strategy_labels = dict(labels)
            self._labels_dirty = True
        if self.journal is not None and (labels or complete):
            self._journal_call(
                "note_labels",
                labels,
                epoch,
                now=time.time() if now is None else now,
                complete=complete,
                gone=gone or {},
            )

    def _contained(self, what: str, fn: Any, *args: Any) -> Any:
        """
        Run a step of the derived position history (Patch DB1); it is a view of the event, so a failure
        building it is logged and costs that step, never the event (fill, close, journal) itself.
        """
        try:
            return fn(*args)
        except Exception:
            self.history_step_failures += 1
            if (
                self._history_log.due()
            ):  # once a minute: a persistent failure must not flood the log
                LOG.exception(
                    "Position history step %s failed (%d so far)", what, self.history_step_failures
                )
            return None

    def _journal_call(self, method: str, *args: Any, **kwargs: Any) -> None:
        """
        Call the paper journal; a journal bug must never break the reducer.
        """
        if self.journal is None:
            return
        try:
            getattr(self.journal, method)(*args, **kwargs)
        except Exception:
            LOG.exception("Paper journal %s failed", method)

    def _close_estimates(self) -> dict[str, dict[str, Any]]:
        """
        The dashboard's own estimate of how each open position would close right now: the last
        mark/mid price and the PnL against it (the fallback when the node's paper state is unknown).
        """
        out: dict[str, dict[str, Any]] = {}
        for position_id, position in self.positions.items():
            inst = self.instruments.get(position.get("instrument_id") or "")
            px = inst.reference_price() if inst is not None else None
            pnl = self._unrealized_pnl(position)
            out[position_id] = {
                "close_px": None if px is None else _fmt(px),
                "pnl": None if pnl is None else {k: pnl[k] for k in ("amount", "currency")},
            }
        return out

    def reset_trading(self) -> None:
        """
        Forget accounts, orders, positions and the event log (market data is kept).
        """
        self.accounts.clear()
        self.positions.clear()
        self.orders.clear()
        self.events.clear()
        self._unscreened_min_ns = None
        self._unscreened, self._unscreened_lost = [], False
        self._order_fills.clear()
        self._closed_order_ids.clear()
        self._seen_event_ids.clear()
        self._seen_event_set.clear()
        self._dirty_accounts.clear()
        self._dirty_positions.clear()
        self._dirty_orders.clear()
        self._removed_positions.clear()
        self._removed_orders.clear()
        self._new_events = []
        self._reset_pending = True
        self._status_dirty = True
        # positions closed by the restart end the equity series; the journal has its own copy
        self.equity.reset()
        self._new_equity = []
        self._equity_force = False
        self._equity_ccy = None
        # the per-strategy figures belong to the discarded trading state as well
        self.pnl.reset("restart")
        self._new_pnl_points = {}
        self._pnl_force = False
        self._pnl_sent_at = float("-inf")
        self._pnl_sent = None
        self.telemetry.clear()  # belongs to the discarded run as well
        self.history.reset()
        # Patch D69: the rows are gone, so none of them holds a restored reason any more. The reasons
        # waiting in the book are kept: they belong to close events, so they can only ever match the very
        # row of that close, and they leave by the age limit and the cap of the store.
        self.exit_book.restored.clear()
        self._fills.clear()

    def consume_reset(self) -> bool:
        """
        Return (and clear) whether trading state was reset since the last call: the caller then
        sends a full snapshot instead of an incremental update.
        """
        pending, self._reset_pending = self._reset_pending, False
        return pending

    def node_age(self, now: float) -> float | None:
        """
        Return seconds since the node was last heard from (any message), if ever.
        """
        return None if self.last_msg_ts is None else max(0.0, now - self.last_msg_ts)

    def mode(self) -> str:
        """
        Return `DATA+ACCOUNT` once any account state is known, else `DATA-ONLY`.
        """
        return "DATA+ACCOUNT" if self.accounts else "DATA-ONLY"

    def status(self, now: float) -> dict[str, Any]:
        """
        Return the header status block.
        """
        age = self.node_age(now)
        hb_age = None if self.last_heartbeat_ts is None else max(0.0, now - self.last_heartbeat_ts)
        self._refresh_note(now)
        out: dict[str, Any] = {
            "environment": self.environment,
            "paper": self.paper,
            "mode": self.mode(),
            "msgbus_streams": self.msgbus_streams,
            "redis_connected": self.redis_connected,
            "redis_error": self.redis_error,
            "streams": self.stream_count,
            "node_age_s": age,
            "heartbeat_age_s": hb_age,
            "node_stale": age is None or age > STALE_AFTER_SECONDS,
            "messages": self.messages,
            "streams_note": self.stream_report.note(),
        }
        if (
            self._monitor_note is not None
        ):  # Patch D72: only present while there is something to say
            out["monitor_note"] = self._monitor_note
        return out

    # ------------------------------------------------------------------ equity

    def current_equity(self) -> tuple[Decimal, str] | None:
        """
        Account balance plus the unrealized PnL of the open positions, in the account currency
        (None before an account is known). Positions without a price or in another currency add
        nothing; their number is kept in `equity_unpriced`.
        """
        if self._account_figures is not None:
            # Patch D72: the Monitor's positions and the node's disagree: the account's own figure
            total, currency = self._account_figures
            self._equity_ccy = currency
            self.equity_unpriced = 0
            return total, currency
        total: Decimal | None = None
        currency: str | None = None
        for account_id in sorted(self.accounts):
            account = self.accounts[account_id]
            by_ccy = {
                b["currency"]: b
                for b in account.get("balances") or []
                if isinstance(b, dict) and b.get("currency") and _dec(b.get("total")) is not None
            }
            if not by_ccy:
                continue
            currency = self._pick_equity_currency(account.get("base_currency"), by_ccy)
            total = _dec(by_ccy[currency].get("total"))
            break
        if total is None or not currency:
            return None
        self._equity_ccy = currency
        upnl = Decimal(0)
        unpriced = 0
        for position in self.positions.values():
            pnl = self._unrealized_pnl(position)
            amount = _dec(pnl.get("amount")) if pnl else None
            if pnl is None or amount is None or pnl.get("currency") != currency:
                unpriced += 1
                continue
            upnl += amount
        self.equity_unpriced = unpriced
        return total + upnl, currency

    def _pick_equity_currency(self, base: Any, balances: dict[str, Any]) -> str:
        """
        The account currency of the equity series, chosen deterministically: kept while it is still
        in the balances; else the account's base currency; else the one settlement currency of the
        open positions; else USDT, USDC; else the first alphabetically.
        """
        if self._equity_ccy in balances:
            return str(self._equity_ccy)
        if base in balances:
            return str(base)
        settle = {
            p["currency"]
            for p in self.positions.values()
            if isinstance(p.get("currency"), str) and p["currency"] in balances
        }
        if len(settle) == 1:
            return next(iter(settle))
        for preferred in ("USDT", "USDC"):
            if preferred in balances:
                return preferred
        return sorted(balances)[0]

    def restore_equity(self) -> bool:
        """
        Continue the equity series of the paper session the journal resumed after a dashboard
        restart (once; nothing happens if this process already sampled). Clients get a fresh
        snapshot, which makes them reload the series.
        """
        if self.journal is None:
            return False
        seed = self.journal.take_equity_seed()
        if seed is None:
            return False
        self.equity.restore(
            seed["points"],
            seed["currency"],
            seed["peak"],
            seed["max_drawdown_pct"],
            seed.get("start_equity"),
            seed.get("max_drawdown_amount"),
        )
        self._reset_pending = True
        return True

    def _sampling_blocked(self, now: float) -> bool:
        """
        Whether no sample may be taken now: a fill's balance update may still be on its way (a
        force stays pending), or the stored paper series has not been read yet (at most 15 s).
        """
        if 0 <= now - self._last_trade_event_at < EQUITY_SETTLE_S:
            return True
        if self.journal is not None and not self.journal.loaded and self.redis_connected:
            # wait for the stored paper series (so a resumed session continues it), at most 15 s
            if self._equity_wait_until is None:
                self._equity_wait_until = now + EQUITY_LOAD_WAIT_S
            if now < self._equity_wait_until:
                return True
        return False

    def sample_equity(self, now: float) -> bool:
        """
        Record an equity sample if one is due (every few seconds while the value changes, at once
        after a fill). Returns whether a point was added.
        """
        current = self.current_equity()
        if current is None:
            return False
        if self._sampling_blocked(now):
            return False
        equity, currency = current
        force, self._equity_force = self._equity_force, False
        if not self.equity.due(now, equity, force=force):
            self._equity_force = self._equity_force or (
                force and now - self.equity.last_ts < FORCE_MIN_GAP_S
            )
            return False
        generation = self.equity.generation
        point = self.equity.add(now, equity, currency)
        if point is None:
            return False
        if self.equity.generation != generation:
            self._new_equity = []  # the currency changed: a new series
        self._new_equity.append(point)
        self._journal_call(
            "record_equity",
            point,
            currency,
            self.equity.peak,
            self.equity.max_drawdown_pct,
            self.equity.max_drawdown_amount,
        )
        return True

    # -------------------------------------------------------- per-strategy P&L (4.4)

    def _pnl_source(self) -> tuple[dict[str, dict[str, Any]], Segments]:
        """
        Where the closed-trade accounting comes from. In a paper session whose journal is loaded and
        matches the node's epoch it is the journal's record (complete, de-duplicated by event id and
        the seal, and it survives a dashboard restart); otherwise (real modes, or before the journal
        is loaded) this process's own book, which only holds what it has seen since it started.
        """
        if self.journal is not None:
            live = self.journal.live_pnl()
            if live is not None:
                return live
        return self.pnl.stats, self.pnl.seg

    def _label_of(self, strategy_id: Any) -> Any:
        return (
            resolve_label(strategy_id, self.strategy_labels)
            if isinstance(strategy_id, str)
            else None
        )

    def _pnl_accs(
        self, ended: frozenset[str] = frozenset()
    ) -> tuple[dict[str, Acc], dict[str, tuple[str, Any]]]:
        """
        One accumulator per segment (strategy id + deployment, see `Segments`): the closed-trade
        accounting plus the open positions (their partial-close realized PnL and unrealized PnL from
        `_unrealized_pnl`, the positions table's own function), which belong to the id's current
        deployment. Strategies the node status lists are included with zeros; past the cap further
        segments fold into `(other)`. Also returns `key -> (strategy id, recorded label)`.
        """
        accs: dict[str, Acc] = {}
        stats_src, seg = self._pnl_source()
        sids: dict[str, tuple[str, Any]] = {}
        running = 0  # Patch D53: the cap counts the strategies that run, not the ended runs kept for the session total

        def acc_for(key: str, sid: str) -> Acc:
            nonlocal running
            if key not in accs and key not in ended and running >= MAX_STRATEGIES:
                self.pnl.truncated = True
                key = OTHER
            if key not in accs and key not in ended:
                running += 1
            sids.setdefault(key, (key if key == OTHER else sid, seg.info.get(key, {}).get("label")))
            return accs.setdefault(key, Acc())

        for key, stats in stats_src.items():
            acc_for(key, seg.info.get(key, {}).get("sid", key)).add_stats(stats)
        for position in self.positions.values():
            sid = position.get("strategy_id")
            sid = sid if isinstance(sid, str) and sid else UNATTRIBUTED
            pnl = self._unrealized_pnl(position)
            priced = pnl is not None and _dec(pnl.get("amount")) is not None
            acc_for(seg.peek(sid, self._label_of(sid)), sid).add_position(
                position.get("realized_pnl"), pnl, priced=priced
            )
        single_running = any(SINGLE_ENGINE_ID_RE.fullmatch(v[0]) for v in sids.values())
        for sid in sorted(self.strategy_labels):
            if sid == SINGLE_ENGINE_STRATEGY_ID and single_running:
                continue  # the single engine's strategy already runs under another number
            acc_for(seg.peek(sid, self._label_of(sid)), sid)
        return accs, sids

    def _pnl_currency(self, accs: dict[str, Acc]) -> str | None:
        """
        The currency of the P&L curves: the equity series' account currency, else (no account yet)
        USDT, USDC or the first alphabetically of what the strategies traded.
        """
        if self._equity_ccy:
            return self._equity_ccy
        seen = {c for acc in accs.values() for d in (acc.realized, acc.unrealized) for c in d}
        for preferred in ("USDT", "USDC"):
            if preferred in seen:
                return preferred
        return sorted(seen)[0] if seen else None

    def pnl_table(self, now: float, *, deployments: bool = True) -> dict[str, Any]:
        """
        The per-strategy P&L table: strategies (Nautilus ids), deployments (instances rolled up by
        the label's deployment id) and the combined row. Summary figures only, capped rows. The
        snapshot and the socket updates leave the roll-up out (`deployments=False`): the web
        groups the rows itself, with the platform's deployment names.
        """
        ended, stopping = self._run_view()
        accs, sids = self._pnl_accs(ended)
        # an ended run whose key still holds an open position is never hidden (a position is never taken out of sight)
        held = {k for k in ended if k in accs and accs[k].open_positions > 0}
        hidden = ended - held
        stopping = stopping | held
        running = {k: a for k, a in accs.items() if k not in hidden} if hidden else accs
        strategies, groups, combined = rollup(running, sids, self.strategy_labels)
        start = self.equity.start_equity
        by_dep: dict[str, dict[str, Decimal]] = {}
        for row in strategies:
            row["run_state"] = "stopping" if row["key"] in stopping else "running"
            acc = running.get(row["key"])
            totals = {c: acc.total(c) for c in {*acc.realized, *acc.unrealized}} if acc else {}
            # Patch D75: the best P&L the row has shown and the fall from it (an older web ignores the key)
            row["risk"] = self.pnl.risk.view(row["key"], totals, start, self.equity.currency)
            dep = row.get("deployment_id")
            if isinstance(dep, str) and dep:
                into = by_dep.setdefault(dep, {})
                for ccy, amount in totals.items():
                    into[ccy] = into.get(ccy, Decimal(0)) + amount
        session = Acc()
        for acc in accs.values():
            session.merge(acc)
        return {
            "generation": self.pnl.generation,
            "paper": self.paper,
            "scope": "session" if self.paper else "since_monitor_start",
            "since": round(self.pnl.started_at, 3),
            "currency": self.pnl.currency or self._pnl_currency(accs),
            "strategies": strategies,
            "deployments": groups if deployments else [],
            "combined": combined,
            "series": [k for k in sorted(self.pnl.curves) if k not in hidden],
            "truncated": self.pnl.truncated,
            "server_time": now,
            "session": session.row(),
            "ended_runs": sum(1 for k in accs if k in hidden),
            # Patch D75: the same figures for a whole deployment (its instances added up: the best P&L of the sum is
            # not the sum of the best P&Ls); an older web ignores the key
            "deployment_risk": {
                dep: self.pnl.risk.view(
                    f"{DEPLOYMENT_RISK_PREFIX}{dep}", totals, start, self.equity.currency
                )
                for dep, totals in by_dep.items()
            },
        }

    def _run_view(self) -> tuple[frozenset[str], frozenset[str]]:
        """
        Patch D53: the segment keys of the live paper session's ended strategy runs (left out of the live
        P&L table, still in the session total) and of the stopped runs that hold a position (marked).
        """
        if self.journal is None:
            return frozenset(), frozenset()
        try:
            return self.journal.run_view()
        except Exception:
            LOG.exception("Paper journal run_view failed")
            return frozenset(), frozenset()

    def pnl_series(self, ids: list[str] | None = None) -> dict[str, Any]:
        """
        The P&L curves `[time, pnl]` of the given strategy ids (all of them when None).
        """
        wanted = sorted(self.pnl.curves) if ids is None else ids
        curves = self.pnl.curves
        return {
            "generation": self.pnl.generation,
            "currency": self.pnl.currency,
            "series": {sid: curves[sid].series() for sid in wanted if sid in curves},
            "unknown": [sid for sid in wanted if sid not in curves],
            "thinned": sorted(sid for sid, c in curves.items() if c.thinned),
        }

    def sample_strategy_pnl(self, now: float) -> bool:
        """
        Record the P&L of every strategy with activity (every few seconds while its value changes,
        at once after a fill; the equity series' settling pause and journal wait apply). Returns
        whether a point was added.
        """
        if self._sampling_blocked(now):
            return False
        ended, _ = self._run_view()
        accs, sids = self._pnl_accs(ended)
        if not accs:
            return False
        self._observe_risk(accs, sids, ended)
        if self._equity_ccy is None:
            self.current_equity()  # picks the account currency the equity series uses
        currency = self._pnl_currency(accs)
        if currency is None:
            return False
        book = self.pnl
        if book.currency is not None and book.currency != currency:
            book.clear_curves()  # the account currency changed: every curve starts over
            self._new_pnl_points = {}
            self._reset_pending = True
        book.currency = currency
        force, self._pnl_force = self._pnl_force, False
        retry = False
        added = False
        for sid in sorted(accs):
            acc = accs[sid]
            if sid in ended and not acc.open_positions:
                continue  # a run that ended: its curve stays as it was (Patch D53)
            if not (acc.fills or acc.trades or acc.open_positions):
                continue  # listed by the node status only: no activity, no curve
            curve = book.curve(sid)
            if curve is None:
                continue
            value = acc.total(currency)
            if not curve.due(now, value, force=force):
                retry = retry or (
                    force
                    and curve.last_value is not None
                    and now - curve.last_ts < PNL_FORCE_MIN_GAP_S
                )
                continue
            points: list[list[float]] = []
            first = book.first_seen.setdefault(sid, now)
            if not curve.points and first < now:
                zero = curve.add(first, Decimal(0))  # every curve starts at 0
                if zero is not None:
                    points.append(zero)
            point = curve.add(now, value)
            if point is not None:
                points.append(point)
            for item in points:
                self._journal_call("record_strategy_pnl", sid, item, currency)
                bucket = self._new_pnl_points.setdefault(sid, [])
                bucket.append(item)
                del bucket[:-PNL_NEW_POINTS_PER_UPDATE]
            added = added or bool(points)
        self._pnl_force = self._pnl_force or retry
        return added

    def _deployment_of(self, sid: str, stored: Any) -> str | None:
        """
        The deployment a row belongs to, the way `rollup` decides it (the current label while it still names the
        deployment the row was recorded under, else the recorded one).
        """
        current = self._label_of(sid)
        stored_dep = stored.get("deployment_id") if isinstance(stored, Mapping) else None
        cur_dep = current.get("deployment_id") if isinstance(current, Mapping) else None
        label = (
            current if (stored is None or stored_dep is None or cur_dep == stored_dep) else stored
        )
        dep = label.get("deployment_id") if isinstance(label, Mapping) else None
        return dep if isinstance(dep, str) and dep else None

    def _observe_risk(
        self, accs: dict[str, Acc], sids: dict[str, tuple[str, Any]], ended: frozenset[str]
    ) -> None:
        """
        Patch D75: take the current P&L of every row that shows activity into its peak and deepest fall, in every
        currency it has figures in, and the sum of a deployment's rows into the deployment's own figures. Called at
        every sampling tick, whether or not a curve point is due, so a rise or a fall of an open position's mark
        price counts as much as a fill. The journal gets the figures when they change (it stores them with the
        curves).
        """
        changed = False
        deployments: dict[str, dict[str, Decimal]] = {}
        for key, acc in accs.items():
            if key in ended and not acc.open_positions:
                continue  # a run that ended: its figures stay as they were
            if not (acc.fills or acc.trades or acc.open_positions):
                continue  # listed by the node status only
            sid, stored = sids.get(key, (key, None))
            dep = self._deployment_of(sid, stored)
            for ccy in sorted({*acc.realized, *acc.unrealized}):
                total = acc.total(ccy)
                if self.pnl.risk.observe(key, ccy, total):
                    changed = True
                if dep is not None:
                    into = deployments.setdefault(dep, {})
                    into[ccy] = into.get(ccy, Decimal(0)) + total
        for dep, totals in deployments.items():
            for ccy, total in totals.items():
                if self.pnl.risk.observe(f"{DEPLOYMENT_RISK_PREFIX}{dep}", ccy, total):
                    changed = True
        if changed:
            self._journal_call("record_strategy_risk", self.pnl.risk.dump())

    def restore_strategy_pnl(self) -> bool:
        """
        Continue the P&L curves of the paper session the journal resumed after a dashboard restart
        (once). Clients get a fresh snapshot.
        """
        if self.journal is None:
            return False
        seed = self.journal.take_pnl_seed()
        if seed is None:
            return False
        for sid, points in seed["series"].items():
            curve = self.pnl.curve(sid)
            if curve is not None and points:
                curve.restore(points)
                self.pnl.first_seen.setdefault(sid, float(points[0][0]))
            if (
                points
            ):  # Patch D75: a journal that stored no figures still gives the peaks its curves show
                self.pnl.risk.restore_curve(sid, seed.get("currency"), points)
        # Patch D75: a journal written before the figures were stored: each deployment's figures from its rows' curves
        by_dep: dict[str, list[list[list[float]]]] = {}
        for key, points in seed["series"].items():
            if not points:
                continue
            if "@" in key:
                dep: Any = key.split("@", 1)[1]
            else:
                label = self._label_of(key)
                dep = label.get("deployment_id") if isinstance(label, Mapping) else None
            if isinstance(dep, str) and dep:
                by_dep.setdefault(dep, []).append(points)
        stored = seed.get("risk")
        for dep, curves in by_dep.items():
            key = f"{DEPLOYMENT_RISK_PREFIX}{dep}"
            if isinstance(stored, Mapping) and key in stored:
                continue  # a journal written by D75 has this deployment's own figures: never rebuilt
            self.pnl.risk.restore_sum(key, seed.get("currency"), curves)
        self.pnl.risk.restore(stored)
        if self.pnl.currency is None and isinstance(seed.get("currency"), str):
            self.pnl.currency = seed["currency"]
        self._reset_pending = True
        return True

    def restore_history(self) -> bool:
        """
        Rebuild the position history of the paper session the journal resumed after a dashboard restart
        (once; the same moment and source as the equity and P&L seeds). The stream replay that runs
        beside it adds no row twice (same row id) but completes a seeded row's missing fees and exit
        reason. Clients get a fresh snapshot.
        """
        if self.journal is None:
            return False
        floor = self.journal.session_floor()
        if floor is not None and self.history.drop_before(floor):
            self._reset_pending = True  # closes of the earlier run that a replay brought in first
        seed = self.journal.take_history_seed()
        if seed is None:
            return False
        rows = (
            self._contained(
                "seed rows",
                rows_from_records,
                seed["records"],
                seed["labels"],
                resolve_label,
                seed.get("segments"),
            )
            or []
        )
        for row in rows:
            if self._contained("seed row", self.history.add, row):
                self._adopt_stored_reason(row)
        for sid in {r["strategy_id"] for r in rows if isinstance(r["strategy_id"], str)}:
            self._contained("pair exits", self._pair_exits, sid)
        if seed.get("truncated"):
            self.history.incomplete = True
        if rows:
            self._reset_pending = True
        return bool(rows)

    # ----------------------------------------------------------------- reducer

    def apply(
        self,
        event: dict[str, Any],
        *,
        now: float,
        seeded: bool = False,
        entry_ms: int | None = None,
        source: str = "stream",
    ) -> None:
        """
        Fold one parsed event into the state.

        Parameters
        ----------
        event : dict
            A normalized event from `parser.parse_entry` (or the cache loader).
        now : float
            Current UNIX time in seconds.
        seeded : bool, default False
            True for history replay at startup: the node "last seen" time is taken from
            `entry_ms` (the Redis entry time) instead of `now`.
        entry_ms : int, optional
            The Redis stream entry timestamp (milliseconds) of a seeded event.
        source : str, default "stream"
            `stream` for message bus entries, `cache` for the Redis cache snapshot. Cache
            events update the state but add nothing to the event log and do not count as
            node activity.

        """
        kind = event.get("kind")
        if source == "stream" and not self._replaying:
            self.messages += 1
            heard_at = (entry_ms / 1000.0) if (seeded and entry_ms is not None) else now
            if self.last_msg_ts is None or heard_at > self.last_msg_ts:
                self.last_msg_ts = heard_at
                self._status_dirty = True
            if self.journal is not None:
                self._journal_call("touch", heard_at)
            if kind == "heartbeat":
                if self.last_heartbeat_ts is None or heard_at > self.last_heartbeat_ts:
                    self.last_heartbeat_ts = heard_at
                return

        if kind in TRADING_KINDS:
            # Patch D72: the node's paper run began at a known time; what happened before is the
            # previous run's, never the current state (the streams in Redis still hold it)
            if self._is_pre_epoch(event, entry_ms):
                self.pre_epoch_dropped += 1
                return
            if self.trading_epoch is None and not self._replaying:
                ts = self._event_ns(event, entry_ms) or 0
                self._unscreened_min_ns = (
                    ts if self._unscreened_min_ns is None else min(self._unscreened_min_ns, ts)
                )
                if len(self._unscreened) < MAX_UNSCREENED:
                    self._unscreened.append((event, now, seeded, entry_ms, source))
                else:
                    self._unscreened_lost = True

        if kind == "bar":
            self._apply_bar(event, now=now, seeded=seeded)
        elif kind in {"quote", "trade", "mark", "index", "funding"}:
            self._apply_market(event, now)
        elif kind == "account":
            self._apply_account(event, now, source)
        elif kind == "order":
            self._apply_order(event, now, log=source != "cache")
        elif kind == "position":
            self._apply_position(event, now, log=source != "cache")
        elif kind == "telemetry":
            self.telemetry.apply(event["msg"], now)
            msg = event["msg"]
            if msg.get("t") == "ev" and msg.get("e") == "exit":
                self._contained("pair exits", self._pair_exits, msg["s"])

    def _first_seen(self, event: dict[str, Any]) -> bool:
        """
        Return False for an event ID that was already applied (cache and stream overlap).
        """
        event_id = event.get("event_id")
        if not event_id:
            return True
        if event_id in self._seen_event_set:
            return False
        self._seen_event_set.add(event_id)
        self._seen_event_ids.append(event_id)
        if len(self._seen_event_ids) > MAX_SEEN_EVENT_IDS:
            self._seen_event_set.discard(self._seen_event_ids.popleft())
        return True

    def _instrument(self, instrument_id: str) -> InstrumentState | None:
        inst = self.instruments.get(instrument_id)
        if inst is None:
            if len(self.instruments) >= self.max_instruments:
                return None
            inst = InstrumentState(instrument_id, history=deque(maxlen=self.history_seconds))
            self.instruments[instrument_id] = inst
        return inst

    def _apply_market(self, event: dict[str, Any], now: float) -> None:
        inst = self._instrument(event["instrument_id"])
        if inst is None:
            return
        kind = event["kind"]
        ts = _ns_to_s(event.get("ts_event"))
        inst.last_rx = now
        if kind == "quote":
            inst.quote = {
                "bid": event["bid"],
                "ask": event["ask"],
                "bid_size": event.get("bid_size"),
                "ask_size": event.get("ask_size"),
                "ts": ts,
            }
            mid = inst.mid()
            if mid is not None:
                self._add_history(inst, ts if ts is not None else now, float(mid))
        elif kind == "trade":
            inst.trade = {
                "price": event["price"],
                "size": event.get("size"),
                "side": event.get("side"),
                "ts": ts,
            }
        elif kind == "mark":
            inst.mark = {"value": event["value"], "ts": ts}
        elif kind == "index":
            inst.index = {"value": event["value"], "ts": ts}
        elif kind == "funding":
            inst.funding = {
                "rate": event["rate"],
                "interval_min": event.get("interval_min"),
                "next_funding_ts": _ns_to_s(event.get("next_funding_ns")),
                "ts": ts,
            }
        self._dirty_instruments.add(inst.instrument_id)

    def _apply_bar(self, event: dict[str, Any], *, now: float, seeded: bool) -> None:
        """
        Fold one completed candle into its bounded per-instrument, per-interval buffer.

        A candle with the same open time replaces the stored one (re-delivery after a reconnect);
        an older one is only accepted as such a replacement. Candles that arrive live are also
        queued for the next `flush()`; the replayed history of a newly found stream is not (the
        browser loads it with `candle_history()`), so a flush stays small.
        """
        if event["open_s"] > now + MAX_FUTURE_CANDLE_S:
            return  # a bogus future time would freeze the series: every real candle would be "older"
        instrument_id, interval = event["instrument_id"], event["interval"]
        by_interval = self.candles.get(instrument_id)
        if by_interval is None:
            if len(self.candles) >= self.max_instruments:
                return
            by_interval = self.candles[instrument_id] = {}
        series = by_interval.get(interval)
        if series is None:
            series = by_interval[interval] = deque(maxlen=self.candle_buffer)
        candle = (
            event["open_s"],
            event["open"],
            event["high"],
            event["low"],
            event["close"],
            event["volume"],
        )
        if series and candle[0] <= series[-1][0]:
            for i in range(len(series) - 1, max(len(series) - 9, -1), -1):
                if series[i][0] == candle[0]:
                    series[i] = candle
                    break
                if series[i][0] < candle[0]:
                    return  # a gap that was never delivered: not worth reordering the buffer
            else:
                return
        else:
            series.append(candle)
        if not seeded:
            pending = self._new_candles.setdefault(instrument_id, {}).setdefault(interval, [])
            pending.append(list(candle))
            if len(pending) > self.candle_buffer:
                del pending[: len(pending) - self.candle_buffer]

    def candle_history(
        self, instrument_id: str, interval: str, limit: int | None = None
    ) -> list[list[float]]:
        """
        Return the buffered candles of one series, oldest first (at most the newest `limit`).
        """
        series = self.candles.get(instrument_id, {}).get(interval)
        if not series:
            return []
        items = list(series) if limit is None else list(series)[-limit:]
        return [list(c) for c in items]

    @staticmethod
    def _add_history(inst: InstrumentState, ts: float, mid: float) -> None:
        bucket = int(ts)
        history = inst.history
        if history and bucket < history[-1][0]:
            return  # older than the newest bucket (out of order): ignore
        if history and bucket == history[-1][0]:
            history[-1] = (bucket, mid)
        else:
            history.append((bucket, mid))

    def _apply_account(self, event: dict[str, Any], now: float, source: str) -> None:
        account_id = event["account_id"]
        previous = self.accounts.get(account_id)
        new_ts = event.get("ts_event")
        if (
            previous is not None
            and source == "cache"
            and previous.get("source") == "stream"
            and new_ts is not None
            and (previous.get("ts_event") or 0) >= new_ts
        ):
            return
        self.accounts[account_id] = {
            "account_id": account_id,
            "account_type": event.get("account_type"),
            "base_currency": event.get("base_currency"),
            "balances": event.get("balances", []),
            "margins": event.get("margins", []),
            "is_reported": event.get("is_reported", False),
            "ts_event": new_ts,
            "updated": _ns_to_s(new_ts) or now,
            "source": source,
        }
        self._dirty_accounts.add(account_id)
        self._status_dirty = True
        self._last_trade_event_at = now
        if source == "stream":
            self._journal_call("record_account", event, _ns_to_s(new_ts) or now)

    # ------------------------------------------------------------------ orders

    def _apply_order(self, event: dict[str, Any], now: float, *, log: bool) -> None:
        if not self._first_seen(event):
            return
        name = event["event"]
        client_order_id = event["client_order_id"]
        ts = _ns_to_s(event.get("ts_event")) or now
        order = self.orders.get(client_order_id)
        if order is None:
            order = {
                "client_order_id": client_order_id,
                "instrument_id": event.get("instrument_id"),
                "strategy_id": event.get("strategy_id"),
                "side": event.get("side"),
                "order_type": event.get("order_type"),
                "quantity": event.get("quantity"),
                "price": event.get("price"),
                "trigger_price": event.get("trigger_price"),
                "status": "INITIALIZED",
                "filled_qty": "0",
                "avg_px": None,
                "venue_order_id": None,
                "reason": None,
                "created": ts,
                "updated": ts,
            }
            self.orders[client_order_id] = order
            self._order_fills[client_order_id] = [Decimal(0), Decimal(0)]
        self._last_trade_event_at = now
        self._merge_order_fields(order, event, name)
        order["updated"] = max(order["updated"], ts)

        closed_before = order["status"] in CLOSED_ORDER_STATUSES
        if name == "Filled":
            self._apply_fill(order, event)
        elif name in ORDER_EVENT_STATUS:
            new_status = ORDER_EVENT_STATUS[name]
            if not closed_before and not _regresses(order["status"], new_status):
                order["status"] = new_status
        elif name in REVERT_PENDING_EVENTS and order["status"] in PENDING_ORDER_STATUSES:
            order["status"] = self._resting_status(order)
        if name == "Updated" and order["status"] == "PENDING_UPDATE":
            order["status"] = self._resting_status(order)
        if name in {"Rejected", "Denied", "Canceled", "Expired"} and event.get("reason"):
            order["reason"] = event["reason"]

        if order["status"] == "PARTIALLY_FILLED":
            # An order first seen through a fill has no quantity yet; once the quantity is
            # known (Initialized arrives later) it may turn out to be completely filled.
            total, filled = _dec(order.get("quantity")), _dec(order["filled_qty"])
            if total is not None and filled is not None and filled >= total:
                order["status"] = "FILLED"

        self._dirty_orders.add(client_order_id)
        if order["status"] in CLOSED_ORDER_STATUSES and not closed_before:
            self._closed_order_ids.append(client_order_id)
            self._evict_closed_orders()
        self._evict_excess_orders()
        if log:
            self._log_order_event(order, event, name, ts)
            self._journal_call("record_order", order, event, name, ts)
            if name == "Filled":
                self._contained("track fill", self._track_fill, order, event)
                self._equity_force = True
                self._pnl_force = True
                self.pnl.on_fill(
                    order.get("strategy_id"),
                    self._label_of(order.get("strategy_id")),
                    event.get("commission"),
                    now,
                )

    @staticmethod
    def _merge_order_fields(order: dict[str, Any], event: dict[str, Any], name: str) -> None:
        for key in ("instrument_id", "strategy_id", "side", "order_type"):
            if order.get(key) is None and event.get(key) is not None:
                order[key] = event[key]
        if event.get("venue_order_id"):
            order["venue_order_id"] = event["venue_order_id"]
        if name in {"Initialized", "Updated"}:
            for key in ("quantity", "price", "trigger_price"):
                if event.get(key) is not None:
                    order[key] = event[key]

    @staticmethod
    def _resting_status(order: dict[str, Any]) -> str:
        filled = _dec(order["filled_qty"]) or Decimal(0)
        return "PARTIALLY_FILLED" if filled > 0 else "ACCEPTED"

    def _apply_fill(self, order: dict[str, Any], event: dict[str, Any]) -> None:
        qty, px = _dec(event.get("last_qty")), _dec(event.get("last_px"))
        if qty is None or px is None:
            return
        acc = self._order_fills[order["client_order_id"]]
        acc[0] += qty
        acc[1] += qty * px
        order["filled_qty"] = _fmt(acc[0])
        order["avg_px"] = _fmt(acc[1] / acc[0]) if acc[0] else None
        total = _dec(order.get("quantity"))
        if order["status"] not in CLOSED_ORDER_STATUSES or order["status"] == "FILLED":
            order["status"] = (
                "FILLED" if total is not None and acc[0] >= total else "PARTIALLY_FILLED"
            )

    def _drop_order(self, client_order_id: str) -> None:
        if self.orders.pop(client_order_id, None) is not None:
            self._order_fills.pop(client_order_id, None)
            self._dirty_orders.discard(client_order_id)
            self._removed_orders.add(client_order_id)
        with contextlib.suppress(ValueError):
            self._closed_order_ids.remove(client_order_id)

    def _evict_closed_orders(self) -> None:
        while len(self._closed_order_ids) > self.max_closed_orders:
            self._drop_order(self._closed_order_ids[0])

    def _evict_excess_orders(self) -> None:
        """
        Hard cap on the order map: drop closed orders first, then the least recently updated.
        """
        while len(self.orders) > self.max_orders:
            victim = min(
                self.orders.values(),
                key=lambda o: (o["status"] not in CLOSED_ORDER_STATUSES, o["updated"]),
            )
            self._drop_order(victim["client_order_id"])

    def _log_order_event(
        self,
        order: dict[str, Any],
        event: dict[str, Any],
        name: str,
        ts: float,
    ) -> None:
        is_fill = name == "Filled"
        self._log(
            {
                "kind": "fill" if is_fill else "order",
                "event": name,
                "ts": ts,
                "instrument_id": order.get("instrument_id"),
                "side": order.get("side"),
                "order_id": order["client_order_id"],
                "quantity": event.get("last_qty") if is_fill else order.get("quantity"),
                "price": event.get("last_px") if is_fill else order.get("price"),
                "status": order["status"],
                "detail": event.get("reason"),
                "strategy_id": order.get("strategy_id"),
            },
        )

    def _log(self, entry: dict[str, Any]) -> None:
        self._event_seq += 1
        entry["seq"] = self._event_seq
        self.events.append(entry)
        self._new_events.append(entry)

    # --------------------------------------------------------------- positions

    def _apply_position(self, event: dict[str, Any], now: float, *, log: bool) -> None:
        if not self._first_seen(event):
            return
        position_id = event["position_id"]
        name = event["event"]
        ts = _ns_to_s(event.get("ts_event")) or now
        closed = name == "PositionClosed" or event.get("side") == "FLAT"
        self._last_trade_event_at = now
        prior = self.positions.get(position_id) or {}
        strategy_id = event.get("strategy_id") or prior.get("strategy_id")
        if closed:
            if self.positions.pop(position_id, None) is not None:
                self._removed_positions.add(position_id)
                self._dirty_positions.discard(position_id)
        elif name == "PositionAdjusted":
            # Carries no side/quantity: it can only touch a position we already know.
            existing = self.positions.get(position_id)
            if existing is not None:
                existing["updated"] = ts
                self._dirty_positions.add(position_id)
        else:
            position = self.positions.setdefault(position_id, {"position_id": position_id})
            peaks = [_dec(position.get("peak_quantity")), _dec(event.get("quantity"))]
            for key in POSITION_FIELDS:
                if event.get(key) is not None:
                    position[key] = event[key]
            # the largest size the position reached (the closed row's quantity)
            peaks.append(_dec(position.get("peak_quantity")))
            known = [p for p in peaks if p is not None]
            if known:
                position["peak_quantity"] = _fmt(max(known))
            position["updated"] = ts
            self._dirty_positions.add(position_id)
            self._removed_positions.discard(position_id)
        if log:
            self._equity_force = True
            self._pnl_force = True
            if closed:
                # the final realized PnL of the position already holds its partial closes
                close_key = f"{position_id}:{event.get('event_id') or event.get('ts_event') or ts}"
                realized = event.get("realized_pnl") or prior.get("realized_pnl")
                fresh = self.pnl.on_close(
                    strategy_id, self._label_of(strategy_id), realized, close_key, now
                )
                fees = self._contained("fees", self._take_fees, position_id, event, prior)
                if fresh:  # a replayed close is neither counted nor listed twice
                    self._contained(
                        "close row",
                        self._record_closed,
                        close_key,
                        event,
                        prior,
                        strategy_id,
                        realized,
                        fees,
                        ts,
                    )
            else:
                self.pnl.touch(strategy_id, self._label_of(strategy_id), now)
            self._journal_call("record_position", event, ts)
            self._log(
                {
                    "kind": "position",
                    "event": name,
                    "ts": ts,
                    "instrument_id": event.get("instrument_id"),
                    "side": event.get("side"),
                    "order_id": None,
                    "quantity": event.get("quantity"),
                    "price": event.get("last_px"),
                    "status": None,
                    "detail": _money_text(event.get("realized_pnl")) if closed else None,
                    "strategy_id": strategy_id,
                },
            )

    def _position_view(self, position: dict[str, Any]) -> dict[str, Any]:
        view = dict(position)
        view["unrealized_pnl"] = self._unrealized_pnl(position)
        return view

    def _unrealized_pnl(self, position: dict[str, Any]) -> dict[str, str] | None:
        """
        Estimate unrealized PnL from the live mark/mid price for linear contracts.

        For other instrument types (or without market data) the last PnL reported in a
        position event is returned instead, which only updates when the position changes.
        """
        reported = position.get("unrealized_pnl")
        instrument_id = position.get("instrument_id") or ""
        inst = self.instruments.get(instrument_id)
        signed = _dec(position.get("signed_qty"))
        avg = _dec(position.get("avg_px_open"))
        px = inst.reference_price() if inst is not None else None
        currency = position.get("currency")
        if (
            "-LINEAR" in instrument_id
            and px is not None
            and signed is not None
            and avg is not None
            and currency
        ):
            return {
                "amount": _fmt((px - avg) * signed, 4),
                "currency": currency,
                "source": "mark" if inst is not None and inst.mark is not None else "mid",
            }
        if reported:
            return {**reported, "source": "event"}
        return None

    # --------------------------------------------------------- position history (D43)

    def _track_fill(self, order: dict[str, Any], event: dict[str, Any]) -> None:
        """
        Remember a fill of a position (time, signed quantity, commission) so the fees of its closed row
        can be attributed. A position id is reused by every trade of a strategy on an instrument, so the
        fills are kept with their times and a close takes only the ones inside its own trade. A fill
        without quantity, side, commission or time is kept as unusable: the trade it falls into gets no
        fees. A fill without a position id cannot be placed at all and is not kept.
        """
        position_id = event.get("position_id")
        if not isinstance(position_id, str) or not position_id:
            return
        fills = self._fills.get(position_id)
        if fills is None:
            while len(self._fills) >= MAX_TRACKED_FILL_POSITIONS:
                del self._fills[next(iter(self._fills))]  # the position that has been open longest
            fills = self._fills[position_id] = []
        fill_id = event.get("trade_id") or event.get("event_id") or event.get("ts_event")
        key = f"{order.get('client_order_id')}:{fill_id}"
        if any(f["key"] == key for f in fills):
            return
        qty = _dec(event.get("last_qty"))
        side = order.get("side") or event.get("side")
        commission = event.get("commission")
        amount = _dec(commission.get("amount")) if isinstance(commission, dict) else None
        currency = commission.get("currency") if isinstance(commission, dict) else None
        ts_ns = event.get("ts_event") if isinstance(event.get("ts_event"), int) else None
        usable = (
            qty is not None
            and side in {"BUY", "SELL"}
            and amount is not None
            and isinstance(currency, str)
            and bool(currency)
            and ts_ns is not None
        )
        fills.append(
            {
                "key": key,
                "ts": ts_ns,
                "usable": usable,
                "signed": (qty if side == "BUY" else -qty) if usable and qty is not None else None,
                "currency": currency if usable else None,
                "fee": amount if usable else None,
            }
        )
        del fills[:-MAX_FILLS_PER_POSITION]

    def _take_fees(
        self, position_id: str, event: dict[str, Any], prior: dict[str, Any]
    ) -> dict[str, str] | None:
        """
        The commissions of the trade that has just closed `position_id` as `{"amount", "currency"}`
        (and forget the fills up to its close), only when they are certain: the fills inside the trade
        (from its opening to its close) were all seen with their commission, are in one currency, and
        the bought and sold quantities cancel exactly. A missing fill, a fill that closed AND opened
        (a flip), a position first seen mid-way, or an unknown opening time all fail that. Otherwise
        None: a number that might be wrong is never shown.
        """
        fills = self._fills.get(position_id)
        if not fills:
            return None
        closed_ns = event.get("ts_closed") or event.get("ts_event")
        opened_ns = event.get("ts_opened") or prior.get("ts_opened")
        if not isinstance(closed_ns, int):
            return None
        inside = [f for f in fills if f["ts"] is None or f["ts"] <= closed_ns]
        later = [f for f in fills if f["ts"] is not None and f["ts"] > closed_ns]
        if later:
            self._fills[position_id] = later
        else:
            del self._fills[position_id]
        if not isinstance(opened_ns, int):
            return None
        mine = [f for f in inside if f["ts"] is None or f["ts"] >= opened_ns]
        if not mine or not all(f["usable"] for f in mine):
            return None
        if sum((f["signed"] for f in mine), Decimal(0)) != 0:
            return None
        currencies = {f["currency"] for f in mine}
        if len(currencies) != 1:
            return None
        total = sum((f["fee"] for f in mine), Decimal(0))
        if not math.isfinite(float(total)):  # Patch DB1: a sum can pass the range of a float
            return None
        return {"amount": format(total, "f"), "currency": next(iter(currencies))}

    def _record_closed(
        self,
        close_key: str,
        event: dict[str, Any],
        prior: dict[str, Any],
        strategy_id: Any,
        realized: Any,
        fees: dict[str, str] | None,
        ts: float,
    ) -> None:
        """
        Add the row of a position that went flat (what is known; the rest is None).
        """
        floor = self.journal.session_floor() if self.journal is not None else None
        if floor is not None and (_ns_to_s(event.get("ts_closed")) or ts) < floor:
            return  # a close of the run before this one, replayed: it belongs to a finished session
        instrument_id = event.get("instrument_id") or prior.get("instrument_id")
        opened = _ns_to_s(event.get("ts_opened") or prior.get("ts_opened"))
        closed_at = _ns_to_s(event.get("ts_closed")) or ts
        side = prior.get("side") if prior.get("side") in {"LONG", "SHORT"} else None
        if side is None:  # first seen mid-position: the position's entry order side tells it
            side = {"BUY": "LONG", "SELL": "SHORT"}.get(str(event.get("entry")))
        quantity = event.get("peak_quantity") or prior.get("peak_quantity") or prior.get("quantity")
        avg_open = event.get("avg_px_open") or prior.get("avg_px_open")
        label = self._label_of(strategy_id)
        deployment_id = label.get("deployment_id") if label else None
        money = realized if isinstance(realized, dict) and realized.get("currency") else None
        row = {
            "id": close_key,
            "position_id": event["position_id"],
            "instrument_id": instrument_id,
            "strategy_id": strategy_id if isinstance(strategy_id, str) and strategy_id else None,
            "deployment_id": deployment_id if isinstance(deployment_id, str) else None,
            "side": side,
            "quantity": quantity,
            "avg_px_open": avg_open,
            "avg_px_close": event.get("avg_px_close"),
            "ts_opened": opened,
            "ts_closed": closed_at,
            "duration_s": (
                round(closed_at - opened, 3) if opened is not None and closed_at >= opened else None
            ),
            "realized_pnl": money,
            "fees": fees,
            "return_pct": return_pct(instrument_id, quantity, avg_open, money),
            "exit_reason": None,
        }
        if not self.history.add(row):
            self.history.complete(row, node_peak=bool(event.get("peak_quantity")))
        else:
            self._adopt_stored_reason(row)
            if isinstance(row["strategy_id"], str):
                self._pair_exits(row["strategy_id"])

    def _adopt_stored_reason(self, row: dict[str, Any]) -> bool:
        """
        Patch D69: a row that has no exit reason takes the one stored before a restart of the dashboard (the
        row id names the very close event). Only a row WITHOUT a reason takes it; the live pairing
        (`_pair_exits`) replaces it as soon as it finds an entry of its own.
        """
        book = self.exit_book
        if not book.enabled or row.get("exit_reason") is not None:
            return False
        reason = book.stored.get(row["id"])
        if reason is None:
            return False
        row["exit_reason"] = reason
        book.restored.add(row["id"])
        # a deletion queued before the store was read (the pairing cleared the row meanwhile) must not erase the reason
        # the row now shows
        queued = book.pending.get(row["id"])
        if queued is not None and queued[0] is None:
            del book.pending[row["id"]]
        self.history.touch(row)
        return True

    def restore_exit_reasons(self, entries: dict[str, str]) -> int:
        """
        Patch D69: take over the reasons read from the store (once, at start) and give them to the rows
        already held that have none; rows that arrive later take theirs when they are added. Returns how
        many held rows got one.
        """
        book = self.exit_book
        if not book.enabled:
            return 0
        book.stored = dict(list(entries.items())[-book.max_stored :])
        book.loaded = True
        return sum(
            1
            for row in self.history.rows
            if self._contained("adopt", self._adopt_stored_reason, row)
        )

    def _pair_exits(self, strategy_id: str) -> None:
        """
        Name the exit reasons of a strategy's recent rows from its own telemetry `exit` entries. Rows and
        entries within `EXIT_MATCH_S` of each other are paired closest first, each row and each entry at
        most once (and only when the entry's instrument, if known, is the row's); a row's reason follows
        the pairing, so a later entry can take a reason from a farther row and a row without a partner
        has none. Bounded: the newest `EXIT_LOOKBACK` entries, the rows closed in their time range
        (found by bisect, at most 400), a bisect for each row's candidates. Called whenever a row of the
        strategy is added and whenever one of its exit entries arrives (they travel on another stream and
        are replayed after the position events).

        Patch D51: the history remembers which entry each row's reason came from (`exit_pair`). A row
        whose entry has left the lookback is settled: its reason never changes, whatever text arrives
        later. It still takes part in the pairing (it claims the entries closest to it, exactly as before),
        so an entry that belongs to it is never handed to another row; only its own reason is left alone.
        The memory is one small item per held row (at most the history's cap) and goes with the row.
        """
        strategy = self.telemetry.strategies.get(strategy_id)
        if strategy is None:
            return
        entries = [
            e
            for e in itertools.islice(reversed(strategy.log), EXIT_LOOKBACK)
            if e.get("kind") == "exit" and e.get("text")
        ]
        if not entries:
            return
        entries.sort(key=lambda e: e["ts"])
        stamps = [e["ts"] for e in entries]
        rows = [
            r
            for r in self.history.between(stamps[0] - EXIT_MATCH_S, stamps[-1] + EXIT_MATCH_S, 400)
            if r.get("strategy_id") == strategy_id
        ]
        in_view = {(e["n"], e["ts"]) for e in entries}
        settled: set[str] = set()
        for row in rows:
            source = self.history.exit_pair(row["id"])
            if row["exit_reason"] is not None and source is not None and source not in in_view:
                settled.add(
                    row["id"]
                )  # its own entry has left the lookback: keep what it was given
        pairs: list[tuple[float, float, str, int, float, str]] = []
        for row in rows:
            at = row["ts_closed"]
            for i in range(bisect.bisect_left(stamps, at - EXIT_MATCH_S), len(entries)):
                if stamps[i] > at + EXIT_MATCH_S:
                    break
                entry = entries[i]
                seen_in = entry.get("i")
                if seen_in and row.get("instrument_id") and seen_in != row["instrument_id"]:
                    continue
                pairs.append(
                    (abs(stamps[i] - at), at, row["id"], entry["n"], stamps[i], entry["text"])
                )
        pairs.sort(key=lambda p: p[:4])
        taken_rows: set[str] = set()
        taken_entries: set[int] = set()
        reason: dict[str, tuple[str, tuple[int, float]]] = {}
        for _, _, row_id, n, stamp, text in pairs:
            if row_id in taken_rows or n in taken_entries:
                continue
            taken_rows.add(row_id)
            taken_entries.add(n)
            reason[row_id] = (text, (n, stamp))
        for row in rows:
            if row["id"] in settled:
                continue
            found = reason.get(row["id"])
            if found is None and row["id"] in self.exit_book.restored:
                continue  # Patch D69: nothing live names it (yet): the stored reason stays
            self.exit_book.restored.discard(row["id"])  # live knowledge wins from here on
            new = found[0] if found else None
            if row["exit_reason"] != new:
                row["exit_reason"] = new
                self.history.touch(row)
                self.exit_book.note(row["id"], new, row["ts_closed"])
            self.history.set_exit_pair(row["id"], found[1] if found else None)

    def history_block(self, count: int = SNAPSHOT_ROWS) -> dict[str, Any]:
        """
        The position history as the snapshot carries it: the figures of the list and its newest rows.
        """
        return {
            **self.history.summary(),
            "trading_epoch": self.trading_epoch,
            "rows": self.history.stamp(self.history.newest(count)),
            "cut": False,
        }

    def history_page(
        self,
        limit: int,
        offset: int,
        *,
        strategy_id: str | None,
        instrument_id: str | None,
        now: float,
    ) -> dict[str, Any]:
        """
        One page of the position history (newest first) for the endpoint.
        """
        rows, total = self.history.page(
            limit, offset, strategy_id=strategy_id, instrument_id=instrument_id
        )
        return {
            **self.history.summary(),
            "trading_epoch": self.trading_epoch,
            "paper": self.paper,
            "limit": limit,
            "offset": offset,
            "total": total,
            "held": len(self.history),
            "rows": self.history.stamp(rows),
            "server_time": now,
        }

    # ----------------------------------------------------------------- outputs

    def _instrument_view(self, inst: InstrumentState, now: float) -> dict[str, Any]:
        spread = spread_bps = None
        mid = inst.mid()
        if inst.quote is not None:
            bid, ask = _dec(inst.quote["bid"]), _dec(inst.quote["ask"])
            if bid is not None and ask is not None:
                spread = _fmt(ask - bid)
                if mid:
                    spread_bps = round(float((ask - bid) / mid * 10000), 3)
        return {
            "instrument_id": inst.instrument_id,
            "quote": inst.quote,
            "mid": None if mid is None else _fmt(mid),
            "spread": spread,
            "spread_bps": spread_bps,
            "trade": inst.trade,
            "mark": inst.mark,
            "index": inst.index,
            "funding": inst.funding,
            "age_s": None if inst.last_rx is None else max(0.0, now - inst.last_rx),
        }

    def _sorted_orders(self) -> list[dict[str, Any]]:
        return sorted(
            (dict(o) for o in self.orders.values()),
            key=lambda o: (o["status"] in CLOSED_ORDER_STATUSES, -o["updated"]),
        )

    def snapshot(self, now: float) -> dict[str, Any]:
        """
        Return the complete state as a JSON-serializable dict.
        """
        instruments = {}
        for instrument_id in sorted(self.instruments):
            inst = self.instruments[instrument_id]
            view = self._instrument_view(inst, now)
            view["history"] = [[t, v] for t, v in inst.history]
            instruments[instrument_id] = view
        return {
            "type": "snapshot",
            "seq": self.seq,
            "server_time": now,
            "status": self.status(now),
            "instruments": instruments,
            "accounts": list(self.accounts.values()),
            "positions": [self._position_view(p) for p in self.positions.values()],
            "orders": self._sorted_orders(),
            "events": sorted(self.events, key=lambda e: (e["ts"], e["seq"])),
            "strategies": self.strategy_labels,
            "equity": {**self.equity.summary(), "unpriced_positions": self.equity_unpriced},
            "strategy_pnl": self.pnl_table(now, deployments=False),
            "position_history": self.history_block(SNAPSHOT_ROWS),
            "paper_session": self._tell_session(),
        }

    def session_info(self) -> dict[str, Any] | None:
        """
        Patch D53: the live paper session (when it started and how the one before ended), or None.
        """
        if self.journal is None or not self.paper:
            return None
        try:
            return self.journal.session_info()
        except Exception:
            LOG.exception("Paper journal session_info failed")
            return None

    def _tell_session(self) -> dict[str, Any] | None:
        info = self.session_info()
        self._session_sent = info
        return info

    def restore_ledger(self) -> bool:
        """
        Patch D53: the session the journal knows changed since the last snapshot (the journal was just
        loaded, or a new session began): clients get a fresh snapshot, which carries it.
        """
        info = self.session_info()
        if info == self._session_sent:
            return False
        self._session_sent = info
        self._reset_pending = True
        return True

    def has_changes(self) -> bool:
        """
        Return whether `flush()` would produce anything.
        """
        return bool(
            self._dirty_instruments
            or self._dirty_accounts
            or self._dirty_positions
            or self._dirty_orders
            or self._removed_positions
            or self._removed_orders
            or self._new_events
            or self._new_candles
            or self._new_equity
            or self._new_pnl_points
            or self.history.has_changes()
            or self._labels_dirty
            or self._status_dirty,
        )

    def _add_pnl_to_update(self, update: dict[str, Any], now: float) -> None:
        """
        Put the per-strategy P&L into an update: the new curve points whenever there are some, the
        table only when it changed and at most every `PNL_UPDATE_INTERVAL_S`.
        """
        block: dict[str, Any] = {}
        if self._new_pnl_points:
            block["new_points"] = self._new_pnl_points
            self._new_pnl_points = {}
        if now - self._pnl_sent_at >= PNL_UPDATE_INTERVAL_S:
            self._pnl_sent_at = now  # looked at; the next look is due in PNL_UPDATE_INTERVAL_S
            table = self.pnl_table(now, deployments=False)
            comparable = {k: v for k, v in table.items() if k != "server_time"}
            if comparable != self._pnl_sent:
                self._pnl_sent = comparable
                block.update(table)
        if block:
            block.setdefault("generation", self.pnl.generation)
            block.setdefault("currency", self.pnl.currency)
            update["strategy_pnl"] = block

    def flush(self, now: float, *, force: bool = False) -> dict[str, Any] | None:
        """
        Return the changes since the previous flush as one batched update, or `None`.

        Chart history is delivered as the points from the last already-delivered bucket
        onwards, so each dirty instrument costs a handful of numbers per call.
        """
        if not force and not self.has_changes():
            return None
        self.seq += 1
        instruments: dict[str, Any] = {}
        dirty_positions = set(self._dirty_positions)
        for instrument_id in sorted(self._dirty_instruments):
            inst = self.instruments[instrument_id]
            view = self._instrument_view(inst, now)
            points = []
            for t, v in reversed(inst.history):
                if t < inst.history_sent_from:
                    break
                points.append([t, v])
            points.reverse()
            if inst.history:
                inst.history_sent_from = inst.history[-1][0]
            view["points"] = points
            instruments[instrument_id] = view
            # Position PnL estimates follow the market price.
            dirty_positions.update(
                pid for pid, p in self.positions.items() if p.get("instrument_id") == instrument_id
            )
        update = {
            "type": "update",
            "seq": self.seq,
            "server_time": now,
            "status": self.status(now),
            "instruments": instruments,
            "accounts": [self.accounts[a] for a in sorted(self._dirty_accounts)],
            "positions": [
                self._position_view(self.positions[p])
                for p in sorted(dirty_positions)
                if p in self.positions
            ],
            "orders": [
                dict(self.orders[o]) for o in sorted(self._dirty_orders) if o in self.orders
            ],
            "removed": {
                "positions": sorted(self._removed_positions),
                "orders": sorted(self._removed_orders),
            },
            "events": self._new_events,
            "candles": self._new_candles,
        }
        if self._labels_dirty:
            update["strategies"] = self.strategy_labels
        if self._new_equity:
            update["equity"] = {
                **self.equity.summary(),
                "unpriced_positions": self.equity_unpriced,
                "new_points": self._new_equity,
            }
        self._add_pnl_to_update(update, now)
        if self.history.has_changes():
            rows, cut = self.history.take_changed()
            update["position_history"] = {
                **self.history.summary(),
                "rows": self.history.stamp(rows),
                "cut": cut,
            }
        self._labels_dirty = False
        self._new_equity = []
        self._new_candles = {}
        self._dirty_instruments = set()
        self._dirty_accounts = set()
        self._dirty_positions = set()
        self._dirty_orders = set()
        self._removed_positions = set()
        self._removed_orders = set()
        self._new_events = []
        self._status_dirty = False
        return update


def _regresses(current: str, new: str) -> bool:
    """
    Return whether moving from `current` to `new` would step back in the order lifecycle.
    """
    return STATUS_RANK.get(new, 99) < STATUS_RANK.get(current, -1)


def _money_text(money: dict[str, str] | None) -> str | None:
    if not money:
        return None
    return f"realized {money.get('amount')} {money.get('currency')}"
