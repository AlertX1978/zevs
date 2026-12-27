"""
Paper session journal (Patch D18): the history of earlier paper-trading sessions.

A paper node run starts from a fresh simulation (the node runs with an in-memory cache and purges
its account/order/position event streams), so the live Monitor only ever shows the current run.
This module keeps what each run did, so it stays visible after the next (re)start:

* `PaperJournal` is the synchronous in-memory half. `DashboardState` hands it the trading events as
  they arrive (orders, fills, positions, balances) and tells it when the trading epoch changes. It
  decides which session an event belongs to, de-duplicates (replayed seeds, dashboard restarts),
  enforces the caps, and queues storage operations. It does no I/O, so it is deterministic in tests.
* `JournalStore` is the async half: it writes the queued operations to a small Redis key namespace
  (`trader-<ID>:dashboard:paper_journal:*`) and reads sessions back for the read-only endpoints.

Only paper epochs (`demo:<paper epoch>:<run id>`) are journaled. In the real modes the venue is the
source of truth and nothing is recorded.

Storage layout (all keys below `trader-<ID>:dashboard:paper_journal:`; no expiry, Redis runs AOF):

* `current`        JSON meta of the live session (resumed after a dashboard restart)
* `rec:<sid>`      list of compact JSON records of a session (events, fills, positions, balances)
* `meta:<sid>`     JSON meta (the summary) of a finished session
* `index`          sorted set of the finished session ids, scored by their start time
* `equity:<sid>`   JSON document with the (capped) equity / drawdown series of a session (Patch D20)
* `spnl:<sid>`     JSON document with the (capped) per-strategy P&L curves of a session (Patch 4.4)
* `ledger:run:<id>`  JSON summary of one ended strategy run (Patch D53), `ledger:index` the sorted set of
                   the run ids by end time (at most `ledger.MAX_RUNS`), `ledger:sessions` the sessions whose
                   runs were turned into entries

"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from .earlier import (
    MAX_LISTED,
    PAGE_ROWS,
    EarlierCache,
    build_session,
    clean_session,
    failed_session,
    record_types_ok,
    segments_of,
)
from .equity import thin
from .labels import SINGLE_ENGINE_ID_RE, SINGLE_ENGINE_STRATEGY_ID
from .ledger import (
    DETAIL_ROWS,
    Ledger,
    build_entry,
    clean_entry,
    entries_from_meta,
    run_id,
    select_records,
    with_figures,
)
from .ledger import MAX_RUNS as LEDGER_MAX_RUNS
from .ledger import SCHEMA as LEDGER_SCHEMA
from .position_history import rows_from_records, seed_record_ok
from .safe import (
    contains_lone_surrogate,
    finite_float,
    loads_checked,
    replace_lone_surrogates,
)
from .strategy_pnl import (
    OTHER,
    UNATTRIBUTED,
    Acc,
    Segments,
    add_close,
    add_fill,
    new_stats,
    resolve_label,
    rollup,
)

LOG = logging.getLogger("dashboard.journal")

SCHEMA = 1
NAMESPACE = "dashboard:paper_journal"
MAX_SESSIONS = 30
MAX_RECORDS = 5000  # records per session (then `truncated`; the summary counters stay exact)
READ_LIMIT = (
    MAX_RECORDS + 500
)  # records read back for one earlier session (Patch D57): the rest is counted, not read
MAX_ORDER_RECORDS = 3000  # order lifecycle records leave room for fills/positions/balances
MAX_SESSION_BYTES = 2_500_000
MAX_TOTAL_BYTES = 32_000_000  # all finished sessions together
RECENT_EIDS = 600  # event ids kept in the live meta to de-duplicate after a dashboard restart
MAX_KNOWN_EIDS = 20_000
MAX_HELD = 2000  # events seen before the session is known (Redis/status not read yet)
MAX_PENDING_RECORDS = 10_000  # queued while Redis is unreachable
MAX_STRATEGIES = 50
BALANCE_MIN_INTERVAL_S = 30.0
META_TOUCH_INTERVAL_S = 10.0
EARLY_EVENT_SLACK_S = 5.0
REPORT_MAX_POSITIONS = 50
MAX_EQUITY_POINTS = 2000  # per session (Patch D20): older points are thinned, the shape is kept
EQUITY_STORE_INTERVAL_S = 20.0  # the equity document is rewritten at most this often
EQUITY_COMMIT_LAG_S = (
    15.0  # a sample is stored this long after it was taken (a seal may still arrive)
)
EQUITY_EARLY_GAP_S = 10.0  # minimum spacing of stored points once the series was thinned
MAX_PNL_SERIES = 20  # per-strategy P&L curves stored per session (Patch 4.4)
MAX_PNL_POINTS = 500  # points per stored strategy curve (thinned like the equity series)
LEFT_CODES = ("stopped", "removed", "error", "killed", "paused")
# the deployment states the node status can show instead of "running" -> how the run ended
LEFT_BY_STATE = {
    "error": "error",
    "killed": "killed",
    "kill_incomplete": "killed",
    "paused_restart": "paused",
    "stopped": "stopped",
    "stopping": "stopped",
}
RUN_STOP_GRACE_S = 15.0  # missing from the node status this long = stopped (Patch D53)
MAX_ACTIVE_RUNS = 100  # runs followed at once in a session
MAX_DONE_RUNS = 200  # ended runs of the live session remembered by id
PREVIOUS_SESSION_WINDOW_S = 3600.0  # a session that ended this close to a start is "before it"
CURVE_POINTS = 300  # points of a run's P&L curve in its detail

SID_RE = re.compile(r"^[0-9]{9,12}-[A-Za-z0-9_-]{1,40}$")

REASONS = ("node_restart", "paper_reset", "mode_switch")
RESTART_NOTE = "closed by restart at the last mark price"
RESTART_NOTE_UNPRICED = "closed by restart at the realized balance (a position had no price)"
# Patch D72: the dashboard was not running when the node restarted and holds no price of the node's own
# for the position: the price of the last fill is not the price it was closed at, so none is given
RESTART_NOTE_LATE = (
    "closed by restart; the dashboard was not running, so the closing price is not known"
)
SOURCE_NODE = "node_paper_state"
SOURCE_ESTIMATE = "estimate"
SOURCE_UNKNOWN = "unknown"

# fields of the public session summary (everything else in the meta is internal bookkeeping)
PUBLIC_FIELDS = (
    "sid",
    "epoch",
    "paper_epoch",
    "run_id",
    "started_at",
    "ended_at",
    "end_reason",
    "end_detected_late",
    "strategies",
    "strategy_labels",
    "equity_summary",
    "strategy_pnl",
    "fills",
    "trades",
    "realized_pnl",
    "fees",
    "start_balance",
    "end_balance",
    "end_equity",
    "closed_by_restart",
    "end_estimated",
    "truncated",
    "records",
)


def parse_paper_epoch(epoch: str | None) -> tuple[str, str] | None:
    """
    Split `demo:<paper epoch>:<run id>` into `(paper epoch, run id)`; None for any other epoch
    (a real environment name, or something unexpected).
    """
    if not isinstance(epoch, str) or not epoch.startswith("demo:"):
        return None
    paper_epoch, sep, run_id = epoch[5:].rpartition(":")
    if not sep or not paper_epoch or not run_id:
        return None
    return paper_epoch, run_id


def end_reason(old_epoch: str, new_epoch: str | None) -> str:
    """
    Why the session of `old_epoch` ended: a node restart (same paper account, new run), a paper
    account reset (new paper epoch), or a switch to another mode.
    """
    old, new = parse_paper_epoch(old_epoch), parse_paper_epoch(new_epoch)
    if old is None or new is None:
        return "mode_switch"
    return "paper_reset" if old[0] != new[0] else "node_restart"


def _dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _fmt(value: Decimal) -> str:
    return format(value, "f")


def _add_money(into: dict[str, str], money: Mapping[str, Any] | None) -> None:
    """
    Add a `{"amount", "currency"}` money value to a per-currency total (decimal strings).
    """
    if not money:
        return
    amount, currency = _dec(money.get("amount")), money.get("currency")
    if amount is None or not isinstance(currency, str) or not currency:
        return
    into[currency] = _fmt((_dec(into.get(currency)) or Decimal(0)) + amount)


def _clean_risk(risk: Mapping[str, Any]) -> dict[str, dict[str, list[str]]]:
    """
    Patch D75: stored strategy figures as `key -> currency -> [peak, fall]` text; anything malformed is skipped.
    """
    out: dict[str, dict[str, list[str]]] = {}
    if not isinstance(risk, Mapping):
        return out
    for key, by_ccy in list(risk.items())[: 4 * MAX_STRATEGIES]:
        if not isinstance(key, str) or not isinstance(by_ccy, Mapping):
            continue
        for ccy, pair in list(by_ccy.items())[:8]:
            if (
                not isinstance(ccy, str)
                or not ccy
                or not isinstance(pair, (list, tuple))
                or len(pair) != 2
            ):
                continue
            peak, fall = _dec(pair[0]), _dec(pair[1])
            if peak is None or fall is None or peak < 0 or fall < 0:
                continue
            out.setdefault(key, {})[ccy] = [_fmt(peak), _fmt(fall)]
    return out


def _money(value: Any) -> dict[str, str] | None:
    if (
        isinstance(value, Mapping)
        and _dec(value.get("amount")) is not None
        and isinstance(value.get("currency"), str)
    ):
        return {"amount": str(value["amount"]), "currency": value["currency"]}
    return None


def _event_id(event: Mapping[str, Any], name: str, key: str, ts: float) -> str:
    """
    The id used to de-duplicate an event: the node's event id, else a stable composite.
    """
    return str(event.get("event_id") or f"{name}:{key}:{event.get('ts_event') or int(ts * 1e9)}")


def trim_report(report: Mapping[str, Any]) -> dict[str, Any] | None:
    """
    Reduce the node's published paper account document (`paper_state.build_account_report`) to the
    fields the journal needs. None if it is not a usable paper report.
    """
    if not isinstance(report, Mapping) or not report.get("paper"):
        return None
    positions = []
    for item in report.get("positions") or []:
        if isinstance(item, Mapping) and isinstance(item.get("instrument_id"), str):
            positions.append(
                {
                    key: (None if item.get(key) is None else str(item[key]))
                    for key in (
                        "instrument_id",
                        "side",
                        "quantity",
                        "avg_px_open",
                        "last_px",
                        "unrealized",
                    )
                },
            )
    updated = report.get("updated_at")
    return {
        "epoch": report.get("epoch") if isinstance(report.get("epoch"), str) else None,
        "currency": report.get("currency") if isinstance(report.get("currency"), str) else None,
        "balance": _text(report.get("balance")),
        "unrealized": _text(report.get("unrealized")),
        "equity": _text(report.get("equity")),
        "all_positions_priced": report.get("all_positions_priced") is not False,
        "updated_at": finite_float(updated),  # Patch DB1: never inf / nan / beyond a float
        "positions": positions[:REPORT_MAX_POSITIONS],
    }


def _position_pnl(pos: Mapping[str, Any], close_px: Any) -> dict[str, str] | None:
    """
    PnL of a tracked position against a closing price, as the node reporter computes it:
    `(price - avg_px_open) * signed_qty` in the position currency; None if anything is missing.
    """
    px, avg, qty = _dec(close_px), _dec(pos.get("avg_px_open")), _dec(pos.get("quantity"))
    currency = pos.get("currency")
    if px is None or avg is None or qty is None or not currency:
        return None
    if pos.get("side") == "LONG":
        signed = qty
    elif pos.get("side") == "SHORT":
        signed = -qty
    else:
        return None
    return {"amount": _fmt(round((px - avg) * signed, 4)), "currency": currency}


def _text(value: Any) -> str | None:
    return None if value is None or _dec(value) is None else str(value)


def public_meta(meta: Mapping[str, Any]) -> dict[str, Any]:
    """
    The summary of a session as the endpoints and the web page see it.
    """
    return {key: meta.get(key) for key in PUBLIC_FIELDS if key in meta}


class Session:
    """
    One paper session in memory: its meta (persisted) and the sets used to de-duplicate.
    """

    def __init__(self, meta: dict[str, Any], eids: Iterable[str] = ()) -> None:
        self.meta = meta
        # which deployment each strategy id belonged to (Patch 4.4); lives in the meta, so it is stored
        self.segs = Segments(meta.setdefault("strategy_segs", {}))
        self.eids: set[str] = set(eids)
        self.recent: deque[str] = deque(meta.get("recent_eids") or [], maxlen=RECENT_EIDS)
        self.eids.update(self.recent)
        self.last_balance_rec_total: str | None = None
        self.last_balance_rec_ts = 0.0
        self.persisted_seen = float(meta.get("last_seen") or 0.0)
        # equity / drawdown series [ts, equity, drawdown %] (Patch D20), capped at MAX_EQUITY_POINTS
        self.equity: list[list[float]] = []
        self.equity_min_gap = 0.0
        self.equity_queued_ts = 0.0
        self.equity_seed_pending = False
        # samples not yet committed: (point, currency, peak, max drawdown %, max drawdown amount (Patch D75))
        self.equity_pending: list[tuple[list[float], str | None, Any, float, Any]] = []
        # per-strategy P&L curves [ts, pnl] (Patch 4.4) and the samples not yet committed
        self.pnl: dict[str, list[list[float]]] = {}
        self.pnl_currency: str | None = None
        self.pnl_min_gap: dict[str, float] = {}
        self.pnl_queued_ts = 0.0
        self.pnl_seed_pending = False
        # Patch D75: the best P&L and deepest fall of each strategy row, key -> currency -> [peak, fall] (text)
        self.pnl_risk: dict[str, dict[str, list[str]]] = {}
        self.pnl_pending: list[tuple[str, list[float], str | None]] = []
        # the closed positions and fills the stored session holds (Patch D43): seed of the Monitor's
        # position history after a dashboard restart
        self.history_records: list[dict[str, Any]] = []
        self.history_seed_pending = False


class PaperJournal:
    """
    Decides which paper session each trading event belongs to and queues what to store.

    The state calls `on_epoch` with every change of the node's trading epoch, and `record_*` /
    `touch` / `note_report` for the events it applies. Nothing here raises for odd input.
    """

    def __init__(self) -> None:
        self.loaded = False  # the stored live session has been read (or there is none)
        self._unresolved_stored = False  # a stored session not yet compared with the live epoch
        self.epoch: str | None = None
        self.current: Session | None = None
        self._held: deque[tuple[str, tuple[Any, ...]]] = deque(maxlen=MAX_HELD)
        self._held_overflow = False
        self._queue: list[tuple[Any, ...]] = []
        self._pending_records = 0
        self._version = 0
        self._saved_version = 0
        self._taken = 0
        self.dropped_records = 0
        self._labels: tuple[str | None, dict[str, dict[str, Any]]] = (None, {})
        # Patch D53: the ended strategy runs of every session (bounded, stored beside the journal), whether
        # the latest status listed its deployments in a shape that tells a stopped one, and how the
        # session before the live one ended
        self.ledger = Ledger()
        self._complete = True
        self.last_end: dict[str, Any] | None = None
        self._gone: dict[str, str] = {}

    # ----------------------------------------------------------------- lifecycle

    def adopt(
        self,
        stored_meta: Mapping[str, Any] | None,
        eids: Iterable[str] = (),
        *,
        now: float | None = None,
        equity: Mapping[str, Any] | None = None,
        pnl: Mapping[str, Any] | None = None,
        records: Iterable[Mapping[str, Any]] | None = None,
        ledger: Iterable[Any] | None = None,
        backfill: Iterable[tuple[str, float, list[dict[str, Any]]]] | None = None,
        last_finished: Mapping[str, Any] | None = None,
    ) -> None:
        """
        Take the live session found in storage (None: there is none) and mark the journal loaded.
        `equity` and `pnl` are its stored equity and per-strategy P&L documents, if any; `records` its
        stored closed-position and fill records (Patch D43). Patch D53: `ledger` are the stored run
        documents, `backfill` the entries built from finished sessions that have none yet
        (`(session id, start, entries)`), `last_finished` the summary of the newest finished session.
        """
        now = time.time() if now is None else now
        self._adopt_ledger(ledger, backfill)
        if isinstance(last_finished, Mapping):
            ended = finite_float(last_finished.get("ended_at"))
            reason = last_finished.get("end_reason")
            if ended is not None and self.last_end is None:
                self.last_end = {"ended_at": ended, "reason": reason if reason in REASONS else None}
        if any(contains_lone_surrogate(doc) for doc in (stored_meta, equity, pnl)):
            # Patch DB1: a session stored before the parser refused lone surrogates (they went to the
            # journal escaped, as `\ud800`). Clean it, never refuse it: an unreadable meta would make
            # `JournalStore.load` delete the live session.
            LOG.warning("The stored paper session holds a lone surrogate; replaced by '?'")
            stored_meta = replace_lone_surrogates(stored_meta)
            equity = replace_lone_surrogates(equity)
            pnl = replace_lone_surrogates(pnl)
        if self.current is None and stored_meta is not None:
            if self._valid_meta(stored_meta):
                self.current = Session(dict(stored_meta), eids)
                self._unresolved_stored = True
                self._adopt_equity(self.current, equity)
                self._adopt_pnl(self.current, pnl)
                self._adopt_records(self.current, records)
                self._adopt_runs(self.current)
            else:
                LOG.warning("Ignoring an unreadable stored paper session")
                self._queue.append(("drop_current",))
        self.loaded = True
        self._resolve(now, {})

    @staticmethod
    def _adopt_equity(s: Session, doc: Mapping[str, Any] | None) -> None:
        points = doc.get("points") if isinstance(doc, Mapping) else None
        if not isinstance(points, list):
            return
        good = [
            [float(p[0]), float(p[1]), float(p[2])]
            for p in points
            if isinstance(p, list)
            and len(p) == 3
            and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in p)
        ]
        s.equity = thin(good, MAX_EQUITY_POINTS)
        if s.equity:
            s.equity_queued_ts = s.equity[-1][0]
            s.equity_seed_pending = True

    @staticmethod
    def _adopt_pnl(s: Session, doc: Mapping[str, Any] | None) -> None:
        series = doc.get("series") if isinstance(doc, Mapping) else None
        if not isinstance(series, dict):
            return
        for sid, points in series.items():
            if not isinstance(sid, str) or not isinstance(points, list):
                continue
            good = [
                [float(p[0]), float(p[1])]
                for p in points
                if isinstance(p, list)
                and len(p) == 2
                and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in p)
            ]
            if good and len(s.pnl) < MAX_PNL_SERIES:
                s.pnl[sid] = thin(good, MAX_PNL_POINTS)
        risk = doc.get("risk") if isinstance(doc, Mapping) else None
        if isinstance(risk, Mapping):
            s.pnl_risk = _clean_risk(risk)
        if s.pnl:
            s.pnl_currency = doc.get("currency") if isinstance(doc.get("currency"), str) else None  # type: ignore[union-attr]
            s.pnl_queued_ts = max(pts[-1][0] for pts in s.pnl.values())
            s.pnl_seed_pending = True

    @staticmethod
    def _adopt_records(s: Session, records: Iterable[Mapping[str, Any]] | None) -> None:
        kept = [
            dict(r)
            for r in records or ()
            if isinstance(r, Mapping)
            and seed_record_ok(r)
            and (
                r.get("k") == "fill"
                or (
                    r.get("k") == "position"
                    and r.get("event") in {"PositionClosed", "PositionOpened", "PositionChanged"}
                )
            )
        ]
        s.history_records = kept[-MAX_RECORDS:]
        s.history_seed_pending = any(r.get("event") == "PositionClosed" for r in kept)

    def _adopt_ledger(
        self,
        docs: Iterable[Any] | None,
        backfill: Iterable[tuple[str, float, list[dict[str, Any]]]] | None,
    ) -> None:
        """
        Take the stored run documents (each checked; a bad one is skipped) and the entries built from
        finished sessions that had none (queued for storage, the session marked done).
        """
        for doc in docs or ():
            entry = clean_entry(doc)
            if entry is not None:
                self._ledger_put(entry, store=False)
        for sid, started, entries in backfill or ():
            for entry in entries:
                if self.ledger.get(entry["id"]) is None:
                    self._ledger_put(entry)
            self._queue.append(("lsession", sid, float(started)))

    def _adopt_runs(self, s: Session) -> None:
        """
        Check the runs a resumed session stored (an unreadable shape is dropped). A session stored before
        this patch has none: its deployments are taken from its segments, started when the session was
        (approximate), and the first status tells which of them still run.
        """
        meta = s.meta
        runs, done = meta.get("runs"), meta.get("runs_done")
        meta["runs"] = clean = {}
        if isinstance(runs, dict):
            for key, run in runs.items():
                ok = self._clean_run(key, run, meta)
                if ok is not None and len(clean) < MAX_ACTIVE_RUNS:
                    ok["seen"] = False  # not yet seen listed by this dashboard process
                    clean[key] = ok
        meta["runs_done"] = clean_done = {}
        if isinstance(done, dict):
            for rid, info in done.items():
                keys = info.get("keys") if isinstance(info, dict) else None
                sids = info.get("sids") if isinstance(info, dict) else None
                if (
                    isinstance(rid, str)
                    and isinstance(keys, list)
                    and isinstance(sids, list)
                    and all(isinstance(k, str) for k in [*keys, *sids])
                    and len(clean_done) < MAX_DONE_RUNS
                ):
                    clean_done[rid] = {"keys": keys[:4], "sids": sids[:4]}
                    if isinstance(info.get("rkey"), str) and len(info["rkey"]) <= 140:
                        clean_done[rid]["rkey"] = info["rkey"]
        if runs is None and done is None:
            for key, info in s.segs.info.items():
                dep = info.get("dep") if isinstance(info, dict) else None
                sid = info.get("sid") if isinstance(info, dict) else None
                if isinstance(dep, str) and dep and isinstance(sid, str) and key == f"{sid}@{dep}":
                    label = info.get("label") if isinstance(info.get("label"), dict) else {}
                    run = {
                        "lsid": sid,
                        "dep": dep,
                        "name": label.get("name"),
                        "version": label.get("version"),
                        "instrument_id": label.get("instrument_id"),
                        "started_at": meta["started_at"],
                        "approx_start": True,
                    }
                    ok = self._clean_run(key, run, meta)
                    if ok is not None and len(clean) < MAX_ACTIVE_RUNS:
                        ok["seen"] = False
                        clean[key] = ok

    @staticmethod
    def _clean_run(key: Any, run: Any, meta: Mapping[str, Any]) -> dict[str, Any] | None:
        """
        A stored run record rebuilt from its known fields; None when it is not usable.
        """
        if not isinstance(key, str) or not isinstance(run, dict):
            return None
        lsid, dep = run.get("lsid"), run.get("dep")
        started = finite_float(run.get("started_at"))
        if not (isinstance(lsid, str) and lsid and isinstance(dep, str) and dep) or started is None:
            return None
        if key != f"{lsid}@{dep}" or len(key) > 140:
            return None
        version = run.get("version")
        name, instrument = run.get("name"), run.get("instrument_id")
        return {
            "id": run_id(meta["sid"], key),
            "lsid": lsid[:64],
            "dep": dep[:64],
            "name": name[:80] if isinstance(name, str) else None,
            "version": version
            if isinstance(version, int) and not isinstance(version, bool)
            else None,
            "instrument_id": instrument[:64] if isinstance(instrument, str) else None,
            "started_at": started,
            "absent_since": finite_float(run.get("absent_since")),
            "stopped_at": finite_float(run.get("stopped_at")),
            "last_ts": finite_float(run.get("last_ts")),
            "approx_start": run.get("approx_start") is True,
            "approx_end": run.get("approx_end") is True,
            "seen": run.get("seen") is not False,
            "reopened": run.get("reopened") is True,
            "left": run["left"] if run.get("left") in LEFT_CODES else None,
        }

    @staticmethod
    def _valid_meta(meta: Mapping[str, Any]) -> bool:
        return (
            meta.get("v") == SCHEMA
            and isinstance(meta.get("sid"), str)
            and SID_RE.fullmatch(meta["sid"]) is not None
            and isinstance(meta.get("epoch"), str)
            and isinstance(meta.get("started_at"), (int, float))
            and isinstance(meta.get("open_positions"), dict)
        )

    def on_epoch(
        self,
        epoch: str,
        *,
        now: float,
        estimates: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        """
        The node's trading epoch is `epoch` (first value seen, or a change). A session of another
        epoch ends here, with `estimates` (the dashboard's own view of its open positions) as the
        fallback for how they were closed; this runs BEFORE the dashboard clears its state.
        """
        self.epoch = epoch
        self._resolve(now, estimates or {})

    def _resolve(self, now: float, estimates: Mapping[str, Mapping[str, Any]]) -> None:
        if not self.loaded or self.epoch is None:
            return
        cur = self.current
        if cur is not None and cur.meta["epoch"] != self.epoch:
            late = self._unresolved_stored  # ended while the dashboard was not watching
            self._finalize(cur, end_reason(cur.meta["epoch"], self.epoch), now, estimates, late)
            self.current = None
            # events of the ended session that were replayed before this point must not move over
            self._held = deque(
                (item for item in self._held if item[1] and item[1][0] not in cur.eids),
                maxlen=MAX_HELD,
            )
        self._unresolved_stored = False
        if self.current is None and parse_paper_epoch(self.epoch) is not None:
            self.current = self._start(self.epoch, now)
        if self.current is not None:
            self._apply_labels()
            self._track_runs(now)
            self._drain()
        else:
            self._held.clear()

    def _start(self, epoch: str, now: float) -> Session:
        parsed = parse_paper_epoch(epoch)
        assert parsed is not None
        paper_epoch, run_id = parsed
        exact = run_id.isdigit() and 0 < int(run_id) <= now + 60
        started = float(min(int(run_id), int(now))) if exact else now
        tag = re.sub(r"[^A-Za-z0-9]", "", paper_epoch)[:8] or "paper"
        meta: dict[str, Any] = {
            "v": SCHEMA,
            "sid": f"{int(started)}-{tag}",
            "epoch": epoch,
            "paper_epoch": paper_epoch,
            "run_id": run_id,
            "started_at": started,
            "started_exact": exact,
            "sealed_at": None,
            "last_seen": max(started, now),
            "ended_at": None,
            "end_reason": None,
            "strategies": [],
            "strategy_labels": {},
            "equity_summary": None,
            "strategy_stats": {},
            "strategy_pnl": None,
            "fills": 0,
            "trades": 0,
            "positions_seen": 0,
            "orders_seen": 0,
            "realized_pnl": {},
            "fees": {},
            "start_balance": None,
            "end_balance": None,
            "end_equity": None,
            "balance_ts": 0.0,
            "open_positions": {},
            "report": None,
            "records": 0,
            "order_records": 0,
            "bytes": 0,
            "truncated": False,
            "recent_eids": [],
            "runs": {},
            "runs_done": {},
        }
        self._version += 1
        return Session(meta)

    def note_labels(
        self,
        labels: Mapping[str, Mapping[str, Any]],
        epoch: str | None,
        *,
        now: float | None = None,
        complete: bool = True,
        gone: Mapping[str, str] | None = None,
    ) -> None:
        """
        The strategy names and versions the node status lists for trading epoch `epoch`. They are
        filed under the live session of that same epoch (a label of another run never lands in it).
        Patch D53: the list also tells which deployments run. `complete` is False for a status document
        of a shape that cannot tell (nothing then counts as stopped). `gone` = the deployments the status
        still holds in a state other than running (deployment id -> state): why a run ended.
        """
        self._labels = (epoch, {k: dict(v) for k, v in labels.items()})
        self._complete = complete
        self._gone = {
            k: v for k, v in (gone or {}).items() if isinstance(k, str) and isinstance(v, str)
        }
        self._apply_labels()
        self._track_runs(time.time() if now is None else now)

    # ------------------------------------------------------- strategy runs (Patch D53)

    def _run_segments(self, s: Session, run: Mapping[str, Any]) -> list[str]:
        """
        The segment keys (see `strategy_pnl.Segments`) a run's figures are kept under: the segments of
        its deployment under its strategy id (the single engine's `GraphStrategy-NNN` ids count as one).
        """
        lsid, dep = run["lsid"], run["dep"]
        family = SINGLE_ENGINE_ID_RE.fullmatch(lsid) is not None
        keys = []
        for key, info in s.segs.info.items():
            sid = info.get("sid") if isinstance(info, dict) else None
            if not isinstance(info, dict) or info.get("dep") != dep or not isinstance(sid, str):
                continue
            if sid == lsid or (family and SINGLE_ENGINE_ID_RE.fullmatch(sid)):
                keys.append(key)
        return sorted(keys)[:4]

    def _open_count(self, s: Session, keys: Iterable[str], dep: str | None = None) -> int:
        """
        How many open positions the segments `keys` (or deployment `dep`) own. A position belongs to the
        segment the live P&L table books it to: the label-aware one (`Segments.peek` with the label the
        status gives the strategy id now), so both always agree on who holds it.
        """
        wanted = set(keys)
        epoch, labels = self._labels
        labels = labels if epoch == s.meta["epoch"] else {}
        n = 0
        for pos in s.meta["open_positions"].values():
            sid = pos.get("strategy_id") or UNATTRIBUTED
            key = s.segs.peek(sid, resolve_label(sid, labels))
            if key in wanted or (dep is not None and key == f"{sid}@{dep}"):
                n += 1
        return n

    def _track_runs(self, now: float) -> None:
        """
        Follow the deployments of the live paper session by the node status: a deployment that is
        listed starts a run (the first time the dashboard sees it); a run whose strategy id another
        deployment now uses is replaced; one missing from the list for `RUN_STOP_GRACE_S` was stopped
        (while the session is sealed by a restart, or the document says nothing, nobody is stopped).
        A stopped run ends when it has no open position left.
        """
        cur = self.current
        epoch, labels = self._labels
        if (
            cur is None
            or not self.loaded
            or epoch is None
            or epoch != self.epoch
            or cur.meta["epoch"] != epoch
            or parse_paper_epoch(epoch) is None
        ):
            return
        meta = cur.meta
        runs: dict[str, dict[str, Any]] = meta.setdefault("runs", {})
        done: dict[str, dict[str, Any]] = meta.setdefault("runs_done", {})
        listed: dict[str, tuple[str, dict[str, Any]]] = {}
        for lsid, label in labels.items():
            dep = label.get("deployment_id")
            if isinstance(dep, str) and dep:
                listed[f"{lsid}@{dep}"] = (lsid, label)
        changed = False
        for key, (lsid, label) in listed.items():
            run = runs.get(key)
            if run is not None:
                run["seen"] = True
            if run is None:
                if len(runs) >= MAX_ACTIVE_RUNS:
                    continue
                rid = run_id(meta["sid"], key)
                started = max(now, float(meta["started_at"]))
                if done.pop(rid, None) is not None:  # the same deployment is back: the run goes on
                    prior = self.ledger.get(rid)
                    started = prior["started_at"] if prior else started
                    self._ledger_drop(rid)
                run = {
                    "id": rid,
                    "lsid": lsid,
                    "dep": label["deployment_id"],
                    "started_at": started,
                    "absent_since": None,
                    "stopped_at": None,
                    "last_ts": None,
                    "approx_start": False,
                    "approx_end": False,
                    "seen": True,
                    "left": None,
                }
                runs[key] = run
                changed = True
            elif run["absent_since"] is not None or run["stopped_at"] is not None:
                run["absent_since"] = run["stopped_at"] = None
                run["reopened"] = False  # it runs again: the next end has its own reason
                run["left"] = None
                changed = True
            for field in ("name", "version", "instrument_id"):
                if run.get(field) != label.get(field):
                    run[field] = label.get(field)
                    changed = True
        for key in list(runs):
            if key in listed:
                continue
            run = runs[key]
            successor = next((lbl for ls, lbl in listed.values() if ls == run["lsid"]), None)
            if successor is not None:
                # the position the old deployment leaves open belongs to the new one from now on, in the
                # journal's books as in the live table (the segment must exist for that)
                for seg in self._run_segments(cur, run):
                    self._segment(cur, cur.segs.info[seg].get("sid") or run["lsid"])
                name = successor.get("name")
                version = successor.get("version")
                text = f"{name} v{version}" if name and version is not None else name
                self._end_run(cur, key, now, "replaced", text or successor.get("deployment_id"))
                changed = True
            elif self._complete and meta.get("sealed_at") is None:
                left = LEFT_BY_STATE.get(
                    self._gone.get(key) or self._gone.get(run["dep"]) or "", "removed"
                )
                if run.get("reopened"):
                    left = run.get("left") or left  # the reason it ended the first time stays
                if run.get("left") != left:
                    run["left"] = left
                    changed = True
                if run["absent_since"] is None:
                    run["absent_since"] = now
                    # it was already gone when this dashboard came back: dated by that
                    if not run.get("seen", True):
                        run["approx_end"] = True
                    changed = True
                elif run["stopped_at"] is None and now - run["absent_since"] >= RUN_STOP_GRACE_S:
                    run["stopped_at"] = run["absent_since"]
                    changed = True
        if changed:
            self._version += 1
        self._finish_stopped(cur)

    def _finish_stopped(self, s: Session) -> None:
        """
        End the stopped runs that have no open position left (a stopped run that still holds one stays
        in the live P&L table, marked as stopping, so the position is never hidden).
        """
        runs = s.meta.get("runs") or {}
        for key in [k for k, r in runs.items() if r.get("stopped_at") is not None]:
            run = runs[key]
            if self._open_count(s, self._run_segments(s, run), run["dep"]) > 0:
                continue
            ended = max(run["stopped_at"], run.get("last_ts") or 0.0)
            self._end_run(s, key, ended, run.get("left") or "removed", None)

    def _note_close(self, s: Session, segment: str, ts: float) -> None:
        """
        A position of segment `segment` closed at `ts`: the run that owns it is not over before that, and
        a stopped run that has just gone flat ends now.
        """
        runs = s.meta.get("runs") or {}
        for run in runs.values():
            if segment in self._run_segments(s, run):
                run["last_ts"] = max(run.get("last_ts") or 0.0, ts)
        self._finish_stopped(s)

    def _segments_acc(self, s: Session, keys: Iterable[str]) -> Acc:
        acc = Acc()
        book = s.meta.get("strategy_stats") or {}
        for key in keys:
            if key in book:
                acc.add_stats(book[key])
        return acc

    def _shared(self, s: Session, keys: Iterable[str]) -> bool:
        """
        Whether another deployment used one of these segments' strategy ids in the session.
        """
        mine = set(keys)
        sids = {s.segs.info.get(k, {}).get("sid") for k in mine}
        return any(k not in mine and v.get("sid") in sids for k, v in s.segs.info.items())

    def _end_run(
        self, s: Session, key: str, ended_at: float, by: str, replaced_by: str | None
    ) -> None:
        """
        A run is over: its entry goes to the ledger (and to storage) at once, with the figures the
        session's P&L table holds for its segments.
        """
        meta = s.meta
        run = meta["runs"].pop(key)
        keys = self._run_segments(s, run)
        sids = sorted({s.segs.info.get(k, {}).get("sid") or run["lsid"] for k in keys})
        entry = build_entry(
            session=meta["sid"],
            key=key,
            sids=sids or [run["lsid"]],
            keys=keys,
            deployment_id=run["dep"],
            label=run,
            started_at=run["started_at"],
            ended_at=ended_at,
            ended_by=by,
            acc=self._segments_acc(s, keys),
            replaced_by=replaced_by,
            approx=run.get("approx_start", False) or run.get("approx_end", False),
            shared=by == "replaced" or self._shared(s, keys),
        )
        if entry is not None:
            self._ledger_put(entry)
        done = meta.setdefault("runs_done", {})
        done[run["id"]] = {"keys": keys, "sids": sids or [run["lsid"]], "rkey": key}
        while len(done) > MAX_DONE_RUNS:
            # a marker of a run that never traded (no segment) goes first: the markers of runs with figures
            # (at most one per segment, 80) are what keeps an ended run out of the live table
            done.pop(next((r for r, i in done.items() if not i["keys"]), next(iter(done))))
        self._queue_pnl(s)  # the curves of the run are stored with the session now
        self._version += 1

    def _reopen_done(self, s: Session, key: str, ts: float) -> None:
        """
        A position opens on a segment whose run already ended (a stray one: the deployment is gone from the
        status). The run is a running one again, as a stopped run that holds a position: its entry leaves the
        ledger and it goes back to the live table, so the two never count the same figures. It ends again,
        with the same id and reason, when it is flat (its end is then that close).
        """
        done = s.meta.get("runs_done") or {}
        for rid, info in list(done.items()):
            if key not in info["keys"]:
                continue
            old = self.ledger.get(rid)
            if old is None or old["ended_by"] == "replaced" or not old["deployment_id"]:
                continue  # a replaced run's position belongs to its successor; nothing to reopen without an entry
            rkey = info.get("rkey") or f"{old['sids'][0]}@{old['deployment_id']}"
            runs = s.meta.setdefault("runs", {})
            if rkey in runs:
                continue
            if len(runs) >= MAX_ACTIVE_RUNS:
                # make room with the oldest followed run that never traded, so the table's guard and the ledger
                # never hold the same key; with none to give up the reopen is skipped (a known limit)
                victims = [k for k, r in runs.items() if not self._run_segments(s, r)]
                if not victims:
                    continue
                runs.pop(min(victims, key=lambda k: runs[k]["started_at"]))
            runs[rkey] = {
                "id": rid,
                "lsid": rkey.rsplit("@", 1)[0],
                "dep": old["deployment_id"],
                "name": old["name"],
                "version": old["version"],
                "instrument_id": old["instrument_id"],
                "started_at": old["started_at"],
                "absent_since": old["ended_at"],
                "stopped_at": old["ended_at"],
                "last_ts": None,
                "approx_start": old["approx"],
                "approx_end": False,
                "seen": True,
                "left": old["ended_by"] if old["ended_by"] in LEFT_CODES else "removed",
                "reopened": True,
            }
            done.pop(rid)
            self._ledger_drop(rid)
            self._version += 1

    def _refresh_done(self, s: Session, key: str) -> None:
        """
        A fill or a close was booked to segment `key`: when that segment belongs to a run of this session that
        already ended, its entry gets the figures again, so the ledger plus the running rows is the whole
        session at every moment.
        """
        for rid, info in (s.meta.get("runs_done") or {}).items():
            if key not in info["keys"]:
                continue
            old = self.ledger.get(rid)
            if old is None:
                continue
            new = with_figures(
                old, self._segments_acc(s, info["keys"]), self._shared(s, info["keys"])
            )
            if new is not None and new != old:
                self._ledger_put(new)

    def _ledger_put(self, entry: dict[str, Any], *, store: bool = True) -> None:
        dropped = self.ledger.put(entry)
        if store:
            doc = json.dumps({"v": LEDGER_SCHEMA, **entry}, separators=(",", ":"), allow_nan=False)
            self._queue.append(("lput", entry["id"], doc, entry["ended_at"]))
        if dropped:
            self._queue.append(("ldel", dropped))

    def _ledger_drop(self, rid: str) -> None:
        if self.ledger.delete(rid):
            self._queue.append(("ldel", [rid]))

    def run_view(self) -> tuple[frozenset[str], frozenset[str]]:
        """
        `(ended, stopping)`: the segment keys of the live session's ended runs (their rows leave the live
        P&L table) and of its stopped runs that still hold a position (their rows stay, marked).
        """
        cur = self.current
        if (
            cur is None
            or not self.loaded
            or self.epoch is None
            or cur.meta["epoch"] != self.epoch
            or parse_paper_epoch(self.epoch) is None
        ):
            return frozenset(), frozenset()
        ended = {k for info in (cur.meta.get("runs_done") or {}).values() for k in info["keys"]}
        stopping: set[str] = set()
        for run in (cur.meta.get("runs") or {}).values():
            if run.get("stopped_at") is not None:
                stopping.update(self._run_segments(cur, run))
        return frozenset(ended), frozenset(stopping)

    def live_segments(self, sid: str) -> dict[str, Any] | None:
        """
        The `(strategy id, deployment)` segments of the live session `sid` (None for any other session).
        """
        cur = self.current
        if cur is None or cur.meta.get("sid") != sid:
            return None
        return {
            k: {"sid": v.get("sid"), "dep": v.get("dep")}
            for k, v in cur.segs.info.items()
            if isinstance(v, dict)
        }

    def session_info(self) -> dict[str, Any] | None:
        """
        The live paper session as the Monitor tells it (a new session, and how the one before ended);
        None when there is none (real modes, or the journal is not loaded yet).
        """
        cur = self.current
        if (
            cur is None
            or not self.loaded
            or self.epoch is None
            or cur.meta["epoch"] != self.epoch
            or parse_paper_epoch(self.epoch) is None
        ):
            return None
        started = float(cur.meta["started_at"])
        prev = self.last_end
        previous = None
        if prev is not None and abs(started - prev["ended_at"]) <= PREVIOUS_SESSION_WINDOW_S:
            previous = {"ended_at": round(prev["ended_at"], 3), "reason": prev.get("reason")}
        return {
            "sid": cur.meta["sid"],
            "started_at": round(started, 3),
            "previous": previous,
            "has_earlier": len(self.ledger) > 0 or prev is not None,
        }

    def _apply_labels(self) -> None:
        epoch, labels = self._labels
        cur = self.current
        if cur is None or epoch is None or cur.meta["epoch"] != epoch or not labels:
            return
        stored = cur.meta.setdefault("strategy_labels", {})
        changed = False
        for sid, label in labels.items():
            if (sid in stored or len(stored) < MAX_STRATEGIES) and stored.get(sid) != label:
                stored[sid] = label
                changed = True
        if changed:
            self._version += 1

    def _drain(self) -> None:
        held, self._held = list(self._held), deque(maxlen=MAX_HELD)
        if self._held_overflow and self.current is not None:
            self.current.meta["truncated"] = True  # the oldest held events were dropped
            self._version += 1
        self._held_overflow = False
        for name, args in held:  # args = (event id, *call arguments)
            getattr(self, name)(*args[1:])

    def _hold(self, name: str, eid: str, args: tuple[Any, ...]) -> None:
        if len(self._held) >= MAX_HELD:
            if not self._held_overflow:
                LOG.warning(
                    "Paper journal: more than %d events held; dropping the oldest", MAX_HELD
                )
            self._held_overflow = True
        self._held.append((name, (eid, *args)))

    def note_child_start(self, ts: float) -> None:
        """
        The node supervisor started a child process at `ts`. If that is later than the live
        session start, a newer run exists: from `ts` on, events, heartbeats and paper reports
        are the NEXT run's and must not enter this session (they are held for the next one).
        """
        cur = self.current
        if (
            cur is None
            or cur.meta["epoch"] != self.epoch
            or not isinstance(ts, (int, float))
            or ts <= cur.meta["started_at"] + EARLY_EVENT_SLACK_S
        ):
            return
        sealed = cur.meta.get("sealed_at")
        if sealed is None or ts < sealed:
            cur.meta["sealed_at"] = float(ts)
            # samples taken after the new process started belong to the next session
            cur.equity_pending = [p for p in cur.equity_pending if p[0][0] < cur.meta["sealed_at"]]
            cur.pnl_pending = [p for p in cur.pnl_pending if p[1][0] < cur.meta["sealed_at"]]
            self._version += 1

    # --------------------------------------------------------------- gating

    def _target(self, name: str, eid: str, args: tuple[Any, ...]) -> Session | None:
        """
        The session an event belongs to; None when it is ignored (real mode) or held for later.
        """
        if self.epoch is not None and parse_paper_epoch(self.epoch) is None:
            return None  # real mode: the venue is the source of truth, nothing is recorded
        cur = self.current
        if self.loaded and cur is not None and cur.meta["epoch"] == self.epoch:
            sealed = cur.meta.get("sealed_at")
            if sealed is None or float(args[-1]) < sealed:  # args end with the event time
                return cur
        self._hold(name, eid, args)
        return None

    def _accept(self, s: Session, eid: str, ts: float) -> bool:
        if eid in s.eids:
            return False
        if s.meta.get("started_exact") and ts < s.meta["started_at"] - EARLY_EVENT_SLACK_S:
            return False  # older than this node run: a leftover of the previous session
        s.eids.add(eid)
        s.recent.append(eid)
        if len(s.eids) > MAX_KNOWN_EIDS:
            s.eids = set(s.recent)
        s.meta["recent_eids"] = list(s.recent)
        return True

    def _append(self, s: Session, record: dict[str, Any]) -> None:
        line = json.dumps(record, separators=(",", ":"), allow_nan=False)
        meta = s.meta
        is_order = record["k"] == "order"
        if (
            meta["records"] >= MAX_RECORDS
            or (is_order and meta["order_records"] >= MAX_ORDER_RECORDS)
            or meta["bytes"] + len(line) > MAX_SESSION_BYTES
        ):
            meta["truncated"] = True
            self._version += 1
            return
        meta["records"] += 1
        meta["order_records"] += 1 if is_order else 0
        meta["bytes"] += len(line)
        self._version += 1
        if self._pending_records >= MAX_PENDING_RECORDS:
            self.dropped_records += 1
            meta["truncated"] = True
            return
        self._pending_records += 1
        if self._queue and self._queue[-1][0] == "rpush" and self._queue[-1][1] == meta["sid"]:
            self._queue[-1][2].append(line)
        else:
            self._queue.append(("rpush", meta["sid"], [line]))

    @staticmethod
    def _note_strategy(meta: dict[str, Any], strategy_id: Any) -> None:
        if (
            isinstance(strategy_id, str)
            and strategy_id
            and strategy_id not in meta["strategies"]
            and len(meta["strategies"]) < MAX_STRATEGIES
        ):
            meta["strategies"].append(strategy_id)
            meta["strategies"].sort()

    def _stats(self, s: Session, strategy_id: Any) -> dict[str, Any]:
        """
        The accounting record of the segment (strategy id + deployment, see `strategy_pnl.Segments`) an
        event belongs to, by the labels the node status filed for this session; past the cap `(other)`.
        """
        return self._segment(s, strategy_id)[1]

    def _segment(self, s: Session, strategy_id: Any) -> tuple[str, dict[str, Any]]:
        """
        `(segment key, accounting record)` of `_stats`.
        """
        meta = s.meta
        book = meta.setdefault("strategy_stats", {})
        sid = strategy_id if isinstance(strategy_id, str) and strategy_id else UNATTRIBUTED
        epoch, labels = self._labels
        key, moved = s.segs.key_for(
            sid, resolve_label(sid, labels) if epoch == meta["epoch"] else None
        )
        if moved:
            if moved[0] in book:
                book[moved[1]] = book.pop(moved[0])
            if moved[0] in s.pnl and moved[1] not in s.pnl:
                s.pnl[moved[1]] = s.pnl.pop(moved[0])
        if key not in book and len(book) >= MAX_STRATEGIES:
            key = OTHER
        return key, book.setdefault(key, new_stats())

    def live_pnl(self) -> tuple[dict[str, dict[str, Any]], Segments] | None:
        """
        The per-segment accounting of the live paper session (None when there is none or the node is
        in another epoch): the dashboard's live table reads it, so it never falls back to what a
        replay of the node's stream happens to still hold after a dashboard restart. Events held
        back (not yet attributable, or at/after the seal) are not in it.
        """
        cur = self.current
        if (
            cur is None
            or not self.loaded
            or self.epoch is None
            or cur.meta["epoch"] != self.epoch
            or parse_paper_epoch(self.epoch) is None
        ):
            return None
        return cur.meta.setdefault("strategy_stats", {}), cur.segs

    # ------------------------------------------------------------------ records

    def touch(self, ts: float) -> None:
        """
        The node was heard from at `ts` (the end time of a session that is cut off by a restart).
        """
        cur = self.current
        if cur is None or ts <= cur.meta["last_seen"]:
            return
        if cur.meta.get("sealed_at") is not None and ts >= cur.meta["sealed_at"]:
            return  # heard from the next run
        cur.meta["last_seen"] = ts
        if ts - cur.persisted_seen >= META_TOUCH_INTERVAL_S:
            cur.persisted_seen = ts
            self._version += 1

    def record_order(
        self, order: Mapping[str, Any], event: Mapping[str, Any], name: str, ts: float
    ) -> None:
        """
        An order lifecycle event or a fill (`name == "Filled"`); `order` is the state's order.
        """
        order_id = str(order.get("client_order_id") or event.get("client_order_id") or "")
        eid = _event_id(event, name, order_id, ts)
        s = self._target("record_order", eid, (order, event, name, ts))
        if s is None or not self._accept(s, eid, ts):
            return
        meta = s.meta
        strategy = order.get("strategy_id") or event.get("strategy_id")
        self._note_strategy(meta, strategy)
        if name == "Filled":
            meta["fills"] += 1
            fee = _money(event.get("commission"))
            _add_money(meta["fees"], fee)
            key, stats = self._segment(s, strategy)
            add_fill(stats, fee)
            self._refresh_done(s, key)
            self._append(
                s,
                {
                    "k": "fill",
                    "eid": eid,
                    "ts": ts,
                    "instrument_id": order.get("instrument_id"),
                    "side": order.get("side"),
                    "qty": event.get("last_qty"),
                    "px": event.get("last_px"),
                    "fee": fee,
                    "strategy_id": strategy,
                    "order_id": order_id,
                    "trade_id": event.get("trade_id"),
                    "position_id": event.get("position_id"),
                },
            )
            return
        self._append(
            s,
            {
                "k": "order",
                "eid": eid,
                "ts": ts,
                "event": name,
                "instrument_id": order.get("instrument_id"),
                "side": order.get("side"),
                "qty": order.get("quantity"),
                "px": order.get("price"),
                "status": order.get("status"),
                "strategy_id": strategy,
                "order_id": order_id,
                "detail": event.get("reason"),
            },
        )

    def record_position(self, event: Mapping[str, Any], ts: float) -> None:
        """
        A position event (opened / changed / closed / adjusted).
        """
        name = str(event.get("event"))
        position_id = str(event.get("position_id"))
        eid = _event_id(event, name, position_id, ts)
        s = self._target("record_position", eid, (event, ts))
        if s is None or not self._accept(s, eid, ts):
            return
        meta = s.meta
        tracked = meta["open_positions"].get(position_id) or {}
        strategy = event.get("strategy_id") or tracked.get("strategy_id")
        self._note_strategy(meta, strategy)
        closed = name == "PositionClosed" or event.get("side") == "FLAT"
        record: dict[str, Any] = {
            "k": "position",
            "eid": eid,
            "ts": ts,
            "event": name,
            "position_id": position_id,
            "instrument_id": event.get("instrument_id") or tracked.get("instrument_id"),
            "strategy_id": strategy,
            "side": (tracked.get("side") or event.get("side")) if closed else event.get("side"),
            "qty": (tracked.get("quantity") if closed and tracked else event.get("quantity")),
            "avg_px_open": event.get("avg_px_open") or tracked.get("avg_px_open"),
            "avg_px_close": event.get("avg_px_close") if closed else None,
            "px": event.get("last_px"),
            "realized_pnl": _money(event.get("realized_pnl")),
            "ts_opened": event.get("ts_opened") or tracked.get("ts_opened"),
        }
        if name == "PositionAdjusted":
            self._append(s, record)
            return
        if closed:
            if meta["open_positions"].pop(position_id, None) is not None:
                self._version += 1
            meta["trades"] += 1
            _add_money(meta["realized_pnl"], record["realized_pnl"])
            # the final realized PnL of the position holds its partial closes
            key, stats = self._segment(s, strategy)
            add_close(stats, record["realized_pnl"] or tracked.get("realized_pnl"))
            self._refresh_done(s, key)
            # Patch D51: the deployment of the segment the close was booked to (the one the P&L table
            # counts it under), so a restart can give the row its deployment even when the strategy id
            # was reused later in the session. None when the segment has no deployment id.
            dep = s.segs.info.get(key, {}).get("dep")
            record["dep"] = dep if isinstance(dep, str) and dep else None
            self._note_close(s, key, ts)  # Patch D53: a stopped run that went flat ends
        else:
            sid_ = strategy if isinstance(strategy, str) and strategy else UNATTRIBUTED
            epoch_, labels_ = self._labels
            self._reopen_done(
                s,
                s.segs.peek(sid_, resolve_label(sid_, labels_ if epoch_ == meta["epoch"] else {})),
                ts,
            )
            if position_id not in meta["open_positions"]:
                meta["positions_seen"] += 1
            meta["open_positions"][position_id] = {
                "instrument_id": event.get("instrument_id") or tracked.get("instrument_id"),
                "strategy_id": strategy,
                "side": event.get("side") or tracked.get("side"),
                "quantity": event.get("quantity") or tracked.get("quantity"),
                "avg_px_open": event.get("avg_px_open") or tracked.get("avg_px_open"),
                "last_px": event.get("last_px") or tracked.get("last_px"),
                "currency": event.get("currency") or tracked.get("currency"),
                "realized_pnl": record["realized_pnl"] or tracked.get("realized_pnl"),
                "ts_opened": event.get("ts_opened") or tracked.get("ts_opened"),
            }
        self._append(s, record)

    def record_account(self, event: Mapping[str, Any], ts: float) -> None:
        """
        An account state from the message bus: keeps the start/end balance and sparse snapshots.
        """
        eid = f"account:{event.get('ts_event') or int(ts * 1e9)}"
        s = self._target("record_account", eid, (event, ts))
        if s is None:
            return
        meta = s.meta
        balances = [b for b in event.get("balances") or [] if isinstance(b, Mapping)]
        if not balances or ts <= (meta.get("balance_ts") or 0.0):
            return  # replayed or out of order
        if meta.get("started_exact") and ts < meta["started_at"] - EARLY_EVENT_SLACK_S:
            return
        base = event.get("base_currency")
        primary = next((b for b in balances if b.get("currency") == base), balances[0])
        snap = {
            "currency": primary.get("currency"),
            "total": primary.get("total"),
            "free": primary.get("free"),
            "locked": primary.get("locked"),
            "ts": ts,
        }
        meta["balance_ts"] = ts
        meta["end_balance"] = snap
        if meta["start_balance"] is None:
            meta["start_balance"] = snap
        self._version += 1
        changed = snap["total"] != s.last_balance_rec_total
        if s.last_balance_rec_ts == 0.0 or (
            changed and ts - s.last_balance_rec_ts >= BALANCE_MIN_INTERVAL_S
        ):
            s.last_balance_rec_total, s.last_balance_rec_ts = snap["total"], ts
            self._append(
                s,
                {
                    "k": "balance",
                    "ts": ts,
                    "balances": [
                        {k: b.get(k) for k in ("currency", "total", "free", "locked")}
                        for b in balances[:8]
                    ],
                },
            )

    def record_equity(
        self,
        point: list[float],
        currency: str | None,
        peak: Any,
        max_drawdown_pct: float,
        max_drawdown_amount: Any = None,
    ) -> None:
        """
        An equity sample `[ts, equity, drawdown %]` of the live paper session (real modes record
        nothing). Samples are not held for a session that is not known yet.
        """
        cur = self.current
        if (
            cur is None
            or not self.loaded
            or self.epoch is None
            or cur.meta["epoch"] != self.epoch
            or parse_paper_epoch(self.epoch) is None
        ):
            return
        ts = float(point[0])
        sealed = cur.meta.get("sealed_at")
        if sealed is not None and ts >= sealed:
            return
        if cur.meta.get("started_exact") and ts < cur.meta["started_at"] - EARLY_EVENT_SLACK_S:
            return
        cur.equity_pending.append(
            (
                [ts, float(point[1]), float(point[2])],
                currency,
                peak,
                float(max_drawdown_pct),
                max_drawdown_amount,
            )
        )
        self._commit_equity(cur, ts - EQUITY_COMMIT_LAG_S)

    def record_strategy_pnl(
        self, strategy_id: str, point: list[float], currency: str | None
    ) -> None:
        """
        A P&L sample `[ts, pnl]` of one strategy of the live paper session (Patch 4.4). Real modes
        record nothing; the equity series' commit lag, seal and start rules apply.
        """
        cur = self.current
        if (
            cur is None
            or not self.loaded
            or self.epoch is None
            or cur.meta["epoch"] != self.epoch
            or parse_paper_epoch(self.epoch) is None
            or not isinstance(strategy_id, str)
        ):
            return
        ts = float(point[0])
        sealed = cur.meta.get("sealed_at")
        if sealed is not None and ts >= sealed:
            return
        if cur.meta.get("started_exact") and ts < cur.meta["started_at"] - EARLY_EVENT_SLACK_S:
            return
        cur.pnl_pending.append((strategy_id, [ts, float(point[1])], currency))
        self._commit_pnl(cur, ts - EQUITY_COMMIT_LAG_S)

    def record_strategy_risk(self, risk: Mapping[str, Any]) -> None:
        """
        Patch D75: the peaks and deepest falls of the strategy rows of the live paper session (stored with the
        P&L curves in the next write). A figure only ever grows here, like in the Monitor. Real modes record nothing.
        """
        cur = self.current
        if (
            cur is None
            or not self.loaded
            or self.epoch is None
            or cur.meta["epoch"] != self.epoch
            or parse_paper_epoch(self.epoch) is None
        ):
            return
        for key, by_ccy in _clean_risk(risk).items():
            mine = cur.pnl_risk.setdefault(key, {})
            for ccy, (peak, fall) in by_ccy.items():
                old = mine.get(ccy)
                if old is None:
                    mine[ccy] = [peak, fall]
                else:
                    mine[ccy] = [
                        _fmt(max(Decimal(old[0]), Decimal(peak))),
                        _fmt(max(Decimal(old[1]), Decimal(fall))),
                    ]

    def _commit_pnl(self, cur: Session, upto: float | None) -> None:
        """
        Move the pending P&L samples taken at or before `upto` (all when None) into the stored
        curves, except those at or after the session's seal.
        """
        sealed = cur.meta.get("sealed_at")
        due = [p for p in cur.pnl_pending if upto is None or p[1][0] <= upto]
        cur.pnl_pending = [p for p in cur.pnl_pending if p not in due]
        for sid, point, currency in due:
            if sealed is not None and point[0] >= sealed:
                continue
            self._store_pnl_point(cur, sid, point, currency)

    def _store_pnl_point(
        self, cur: Session, sid: str, point: list[float], currency: str | None
    ) -> None:
        series = cur.pnl.get(sid)
        if series is None:
            if len(cur.pnl) >= MAX_PNL_SERIES:
                return
            series = cur.pnl[sid] = []
        ts = point[0]
        gap = cur.pnl_min_gap.get(sid, 0.0)
        if series and (ts <= series[-1][0] or ts - series[-1][0] < gap):
            return
        series.append([ts, float(point[1])])
        if len(series) > MAX_PNL_POINTS:
            cur.pnl[sid] = thin(series, MAX_PNL_POINTS // 2 + 1)
            cur.pnl_min_gap[sid] = max(gap * 2, EQUITY_EARLY_GAP_S)
        cur.pnl_currency = currency
        if ts - cur.pnl_queued_ts >= EQUITY_STORE_INTERVAL_S:
            self._queue_pnl(cur, ts)

    def _queue_pnl(self, s: Session, ts: float | None = None) -> None:
        """
        Queue the whole per-strategy curves document of `s` (a newer one replaces a not yet taken
        older one).
        """
        if not s.pnl:
            return
        sid = s.meta["sid"]
        doc = json.dumps(
            {
                "v": SCHEMA,
                "currency": s.pnl_currency,
                "series": s.pnl,
                **({"risk": s.pnl_risk} if s.pnl_risk else {}),
            },
            separators=(",", ":"),
            allow_nan=False,
        )
        self._queue[self._taken :] = [
            op for op in self._queue[self._taken :] if not (op[0] == "spnl" and op[1] == sid)
        ]
        self._queue.append(("spnl", sid, doc))
        s.pnl_queued_ts = ts if ts is not None else max(p[-1][0] for p in s.pnl.values())
        self._version += 1

    def take_history_seed(self) -> dict[str, Any] | None:
        """
        The closed positions and fills the resumed live session stored, once (like the equity and P&L
        seeds): for the state to rebuild its position history after a dashboard restart.
        """
        cur = self.current
        if (
            cur is None
            or not cur.history_seed_pending
            or self.epoch is None
            or cur.meta["epoch"] != self.epoch
        ):
            return None
        cur.history_seed_pending = False
        records, cur.history_records = cur.history_records, []
        return {
            "records": records,
            "labels": dict(cur.meta.get("strategy_labels") or {}),
            "truncated": bool(cur.meta.get("truncated")),
            # Patch D51: the (strategy id, deployment id) segments the session has seen, for records
            # written before they carried `dep`
            "segments": {
                k: {"sid": v.get("sid"), "dep": v.get("dep")}
                for k, v in (cur.segs.info.items() if isinstance(cur.segs.info, Mapping) else ())
                if isinstance(v, dict)
            },
        }

    def session_floor(self) -> float | None:
        """
        The time before which a close cannot belong to the live paper session (the journal's own rule: a
        node run of known start ignores events older than it, minus a small slack): None when there is
        no live session of the node's epoch or its start is not exact.
        """
        cur = self.current
        if (
            cur is None
            or not self.loaded
            or self.epoch is None
            or cur.meta["epoch"] != self.epoch
            or not cur.meta.get("started_exact")
        ):
            return None
        return float(cur.meta["started_at"]) - EARLY_EVENT_SLACK_S

    def take_pnl_seed(self) -> dict[str, Any] | None:
        """
        The stored per-strategy curves of the resumed live session, once (like the equity seed).
        """
        cur = self.current
        if (
            cur is None
            or not cur.pnl_seed_pending
            or self.epoch is None
            or cur.meta["epoch"] != self.epoch
        ):
            return None
        cur.pnl_seed_pending = False
        return {
            "series": {k: [list(p) for p in v] for k, v in cur.pnl.items()},
            "currency": cur.pnl_currency,
            "risk": {k: {c: list(v) for c, v in by.items()} for k, by in cur.pnl_risk.items()},
        }

    def _commit_equity(self, cur: Session, upto: float | None) -> None:
        """
        Move the pending samples taken at or before `upto` (all when None) into the stored series,
        except those at or after the session's seal (they belong to the next run).
        """
        sealed = cur.meta.get("sealed_at")
        due = [p for p in cur.equity_pending if upto is None or p[0][0] <= upto]
        cur.equity_pending = [p for p in cur.equity_pending if p not in due]
        for point, currency, peak, max_dd, amount in due:
            ts = point[0]
            if sealed is not None and ts >= sealed:
                continue
            self._store_equity_point(cur, point, currency, peak, max_dd, amount)
        self._commit_pnl(cur, upto)

    def _store_equity_point(
        self,
        cur: Session,
        point: list[float],
        currency: str | None,
        peak: Any,
        max_dd: float,
        amount: Any = None,
    ) -> None:
        ts = point[0]
        last = cur.equity[-1][0] if cur.equity else None
        if last is not None and (ts <= last or ts - last < cur.equity_min_gap):
            return
        cur.equity.append([ts, float(point[1]), float(point[2])])
        if len(cur.equity) > MAX_EQUITY_POINTS:
            cur.equity = thin(cur.equity, MAX_EQUITY_POINTS // 2 + 1)
            cur.equity_min_gap = max(cur.equity_min_gap * 2, EQUITY_EARLY_GAP_S)
        cur.meta["equity_summary"] = {
            "currency": currency,
            "points": len(cur.equity),
            "start": cur.equity[0][1],
            "end": cur.equity[-1][1],
            "peak": None if peak is None else float(peak),
            "max_drawdown_pct": float(max_dd),
            **({} if amount is None else {"max_drawdown_amount": float(amount)}),
            "first_ts": cur.equity[0][0],
            "last_ts": cur.equity[-1][0],
        }
        if ts - cur.equity_queued_ts >= EQUITY_STORE_INTERVAL_S:
            self._queue_equity(cur, ts)

    def _queue_equity(self, s: Session, ts: float | None = None) -> None:
        """
        Queue the whole equity document of `s` (a newer one replaces a not yet taken older one).
        """
        summary = s.meta.get("equity_summary")
        if not s.equity or summary is None:
            return
        sid = s.meta["sid"]
        doc = json.dumps(
            {
                "v": SCHEMA,
                "currency": summary.get("currency"),
                "peak": summary.get("peak"),
                "max_drawdown_pct": summary.get("max_drawdown_pct"),
                **(
                    {}
                    if summary.get("max_drawdown_amount") is None
                    else {"max_drawdown_amount": summary["max_drawdown_amount"]}
                ),
                "points": s.equity,
            },
            separators=(",", ":"),
            allow_nan=False,
        )
        self._queue[self._taken :] = [
            op for op in self._queue[self._taken :] if not (op[0] == "equity" and op[1] == sid)
        ]
        self._queue.append(("equity", sid, doc))
        s.equity_queued_ts = ts if ts is not None else s.equity[-1][0]
        self._version += 1

    def take_equity_seed(self) -> dict[str, Any] | None:
        """
        The stored equity series of the resumed live session, once, for the state to continue it
        (only when the node's epoch is known and is the session's own).
        """
        cur = self.current
        if (
            cur is None
            or not cur.equity_seed_pending
            or self.epoch is None
            or cur.meta["epoch"] != self.epoch
        ):
            return None
        cur.equity_seed_pending = False
        summary = cur.meta.get("equity_summary") or {}
        return {
            "points": [list(p) for p in cur.equity],
            "currency": summary.get("currency"),
            "peak": summary.get("peak"),
            "max_drawdown_pct": summary.get("max_drawdown_pct"),
            "start_equity": summary.get("start"),
            "max_drawdown_amount": summary.get("max_drawdown_amount"),
        }

    def note_report(
        self, report: Mapping[str, Any], now: float, *, before: float | None = None
    ) -> None:
        """
        Remember the node's latest stored paper account document (read-only from Redis): it is
        what the node itself settles the open positions with when it restarts.
        """
        cur = self.current
        trimmed = trim_report(report)
        if cur is None or trimmed is None or trimmed["epoch"] != cur.meta["paper_epoch"]:
            return
        updated = trimmed["updated_at"] or 0.0
        if updated < cur.meta["started_at"] - EARLY_EVENT_SLACK_S:
            return  # a document of an earlier run of the same account
        if before is not None and updated >= before:
            return  # written by the next run (it starts with no positions)
        sealed = cur.meta.get("sealed_at")
        if sealed is not None and updated >= sealed:
            return
        if cur.meta["report"] and (cur.meta["report"].get("updated_at") or 0.0) >= updated:
            return
        cur.meta["report"] = trimmed
        self._version += 1

    def wants_report(self) -> bool:
        """
        Whether a live paper session exists (the caller then polls the node's paper state).
        """
        cur = self.current
        return cur is not None and cur.meta["epoch"] == self.epoch

    # --------------------------------------------------------------- finalizing

    def _finalize(
        self,
        s: Session,
        reason: str,
        now: float,
        estimates: Mapping[str, Mapping[str, Any]],
        late: bool,
    ) -> None:
        meta = s.meta
        report = meta.get("report")
        if report and report.get("updated_at") is None:
            report = None
        by_instrument: dict[str, list[dict[str, Any]]] = {}
        for item in (report or {}).get("positions") or []:
            by_instrument.setdefault(item["instrument_id"], []).append(item)
        # the node settles at the realized balance only when a position had no price (carry_equity)
        unpriced = bool(
            report and report.get("all_positions_priced") is False and report.get("positions")
        )

        closed: list[dict[str, Any]] = []
        accs: dict[str, Acc] = {}
        for stat_sid, stats in (meta.get("strategy_stats") or {}).items():
            accs.setdefault(stat_sid, Acc()).add_stats(stats)
        for position_id, pos in sorted(meta["open_positions"].items()):
            entry = {
                "position_id": position_id,
                "instrument_id": pos.get("instrument_id"),
                "strategy_id": pos.get("strategy_id"),
                "side": pos.get("side"),
                "quantity": pos.get("quantity"),
                "avg_px_open": pos.get("avg_px_open"),
                "close_px": None,
                "pnl": None,
                "source": SOURCE_UNKNOWN,
                "note": RESTART_NOTE,
            }
            rows = by_instrument.get(str(pos.get("instrument_id")), [])
            node = next(
                (
                    r
                    for r in rows
                    if not r.get("side") or not pos.get("side") or r["side"] == pos["side"]
                ),
                None,
            )
            if node is not None:
                rows.remove(node)  # one report row per position
            # a dashboard that was not running at the restart holds no price of that moment (its own
            # mark is the price of now), so a late session uses the node's own price or none (Patch D72)
            estimate = None if late else estimates.get(position_id)
            if unpriced and node is not None:
                entry["close_px"] = node.get("last_px")
                entry["pnl"] = {"amount": "0", "currency": report.get("currency")}
                entry["source"] = SOURCE_NODE
                entry["note"] = RESTART_NOTE_UNPRICED
            elif node is not None and node.get("last_px") is not None:
                entry["close_px"] = node["last_px"]
                if node.get("unrealized") is not None and report and report.get("currency"):
                    entry["pnl"] = {"amount": node["unrealized"], "currency": report["currency"]}
                entry["source"] = SOURCE_NODE
            elif estimate is not None and estimate.get("close_px") is not None:
                entry["close_px"] = estimate["close_px"]
                entry["pnl"] = _position_pnl(pos, estimate["close_px"])
                entry["source"] = SOURCE_ESTIMATE
            elif pos.get("last_px") is not None and not late:
                entry["close_px"] = pos["last_px"]
                entry["pnl"] = _position_pnl(pos, pos["last_px"])
                entry["source"] = SOURCE_ESTIMATE  # the last price of the last position event
            elif late:
                entry["note"] = RESTART_NOTE_LATE  # no price of the node's own: say so, invent none
            closed.append(entry)
            # still open at the end: the partial closes are realized, the settlement is the rest
            accs.setdefault(
                s.segs.peek(pos.get("strategy_id") or UNATTRIBUTED, None), Acc()
            ).add_position(pos.get("realized_pnl"), entry["pnl"], priced=entry["pnl"] is not None)

        no_activity = (
            meta["fills"] == 0
            and meta["trades"] == 0
            and meta["positions_seen"] == 0
            and meta["order_records"] == 0
        )
        meta["closed_by_restart"] = closed
        self._commit_equity(s, None)  # the pending samples before the seal (if any) count
        labels = dict(meta.get("strategy_labels") or {})
        single = labels.get(SINGLE_ENGINE_STRATEGY_ID)
        for sid in meta["strategies"]:
            if single is not None and sid not in labels and SINGLE_ENGINE_ID_RE.fullmatch(sid):
                labels[sid] = single  # the single engine's strategy may run as -000 or -001
        meta["strategy_labels"] = {k: v for k, v in labels.items() if k in meta["strategies"]}
        meta["end_estimated"] = any(c["source"] != SOURCE_NODE for c in closed)
        if accs:
            segs = {k: (v.get("sid", k), v.get("label")) for k, v in s.segs.info.items()}
            strategies, deployments, combined = rollup(accs, segs, meta["strategy_labels"])
            meta["strategy_pnl"] = {
                "strategies": strategies,
                "deployments": deployments,
                "combined": combined,
                "unrealized_is": "settled_at_restart",
            }
        meta.pop("strategy_stats", None)
        meta.pop("strategy_segs", None)
        if report:
            total = report.get("balance") if unpriced else report.get("equity")
            if total is not None:
                meta["end_equity"] = {"currency": report.get("currency"), "total": total}
        meta["ended_at"] = min(now, max(meta["last_seen"], meta["started_at"]))
        if meta.get("sealed_at") is not None:
            meta["ended_at"] = min(meta["ended_at"], meta["sealed_at"])
        meta["end_reason"] = reason
        meta["end_detected_late"] = late
        self.last_end = {"ended_at": meta["ended_at"], "reason": reason}
        self._ledger_finish(s, accs, closed, no_activity)
        meta.pop("runs", None)
        meta.pop("runs_done", None)
        meta["open_positions"] = {}
        meta["report"] = None
        meta["recent_eids"] = []
        self._version += 1
        if no_activity:
            # a start/stop without any trading activity would only push real history out
            self._queue.append(("discard", meta["sid"]))
            return
        self._queue_equity(s)
        self._queue_pnl(s)
        self._queue.append(
            ("finalize", meta["sid"], json.dumps(meta, separators=(",", ":")), meta["started_at"])
        )

    def _ledger_finish(
        self,
        s: Session,
        accs: Mapping[str, Acc],
        closed: list[dict[str, Any]],
        no_activity: bool,
    ) -> None:
        """
        The session is over (Patch D53): every run that was still going ends with it, and the runs that
        ended earlier get the figures of the session's final table (so the runs of a session always add
        up to the table the finished session shows). A session without any activity leaves nothing.
        """
        meta = s.meta
        done = meta.get("runs_done") or {}
        if no_activity:
            for rid in list(done):
                self._ledger_drop(rid)
            return
        session, ended_at, reason = meta["sid"], meta["ended_at"], meta["end_reason"]
        covered: set[str] = set()

        def figures(keys: list[str]) -> Acc:
            acc = Acc()
            for k in keys:
                if k in accs:
                    acc.merge(accs[k])
            return acc

        for rid, info in done.items():
            old = self.ledger.get(rid)
            covered.update(info["keys"])
            if old is None:
                continue
            new = with_figures(old, figures(info["keys"]), self._shared(s, info["keys"]))
            if new is not None and new != old:
                self._ledger_put(new)

        def open_at_end(keys: list[str]) -> list[dict[str, Any]]:
            wanted = set(keys)
            return [
                c
                for c in closed
                if s.segs.peek(c.get("strategy_id") or UNATTRIBUTED, None) in wanted
            ]

        for key, run in (meta.get("runs") or {}).items():
            keys = [k for k in self._run_segments(s, run) if k not in covered]
            covered.update(keys)
            sids = sorted({s.segs.info.get(k, {}).get("sid") or run["lsid"] for k in keys})
            entry = build_entry(
                session=session,
                key=key,
                sids=sids or [run["lsid"]],
                keys=keys,
                deployment_id=run["dep"],
                label=run,
                started_at=run["started_at"],
                ended_at=ended_at,
                ended_by=reason,
                acc=figures(keys),
                approx=run.get("approx_start", False),
                shared=self._shared(s, keys),
                open_at_end=open_at_end(keys),
            )
            if entry is not None:
                self._ledger_put(entry)
        for key in sorted(k for k in accs if k not in covered):
            info = s.segs.info.get(key) or {}
            sid = info.get("sid") if isinstance(info.get("sid"), str) else key
            label = info.get("label") if isinstance(info.get("label"), dict) else {}
            entry = build_entry(
                session=session,
                key=key,
                sids=[sid],
                keys=[key],
                deployment_id=info.get("dep") if isinstance(info.get("dep"), str) else None,
                label=label,
                started_at=meta["started_at"],
                ended_at=ended_at,
                ended_by=reason,
                acc=accs[key],
                approx=True,  # when it began is not recorded: the session's start
                shared=self._shared(s, [key]),
                open_at_end=open_at_end([key]),
            )
            if entry is not None:
                self._ledger_put(entry)
        self._queue.append(("lsession", session, float(meta["started_at"])))

    # ------------------------------------------------------------------ storage

    def take_pending(self) -> tuple[list[tuple[Any, ...]], int, int]:
        """
        The operations to store now: `(ops, queued, version)`; give the last two to `ack`.
        """
        ops = list(self._queue)
        queued = len(ops)
        self._taken = queued
        version = self._version
        cur = self.current
        if cur is not None and self._saved_version != version:
            ops.append(("current", json.dumps(cur.meta, separators=(",", ":"))))
        return ops, queued, version

    def unsaved_sessions(self) -> int:
        """
        Finished sessions queued to be stored and not stored yet (Patch D57: a page of earlier sessions
        that is read now would miss them, so it says so and the Monitor asks again).
        """
        return sum(1 for op in self._queue if op[0] == "finalize")

    def nack(self) -> None:
        """
        The operations handed out by `take_pending` were not stored.
        """
        self._taken = 0

    def ack(self, queued: int, version: int) -> None:
        """
        The first `queued` operations were stored (together with the live meta as of `version`).
        """
        for op in self._queue[:queued]:
            if op[0] == "rpush":
                self._pending_records = max(0, self._pending_records - len(op[2]))
        del self._queue[:queued]
        self._taken = 0
        self._saved_version = version


class JournalStore:
    """
    Redis side of the journal: writes the queued operations and reads sessions for the endpoints.

    Uses the connection the dashboard already has (same user and password as for the streams);
    writes go only to keys below `trader-<ID>:dashboard:paper_journal:`.
    """

    def __init__(
        self,
        trader_key: str,
        journal: PaperJournal | None = None,
        *,
        max_sessions: int = MAX_SESSIONS,
        max_total_bytes: int = MAX_TOTAL_BYTES,
    ) -> None:
        self.prefix = f"{trader_key}:{NAMESPACE}:"
        self.journal = journal
        self.max_sessions = max_sessions
        self.max_total_bytes = max_total_bytes
        # Patch D57: the few sessions read last for the earlier-session pages (bounded, in memory only)
        self.earlier_cache = EarlierCache()
        # reads of earlier sessions under way, by session and summary stamp: concurrent requests share one
        self._earlier_inflight: dict[tuple[Any, ...], asyncio.Future[dict[str, Any]]] = {}

    def key(self, *parts: str) -> str:
        return self.prefix + ":".join(parts)

    async def load(self, client: Any) -> None:
        """
        Read the stored live session (and the event ids it recorded) into the journal.
        """
        assert self.journal is not None
        raw = await client.get(self.key("current"))
        meta: dict[str, Any] | None = None
        eids: list[str] = []
        records: list[dict[str, Any]] = []
        equity: dict[str, Any] | None = None
        pnl: dict[str, Any] | None = None
        if raw:
            try:
                doc = json.loads(raw)
            except ValueError:
                doc = None
            if isinstance(doc, dict) and PaperJournal._valid_meta(doc):
                meta = doc
                if await client.zscore(self.key("index"), doc["sid"]) is not None:
                    meta = None  # finalized just before a crash: the live key is a leftover
                    await client.delete(self.key("current"))
                else:
                    for line in await client.lrange(self.key("rec", doc["sid"]), 0, -1):
                        try:
                            rec = json.loads(line)
                            eid = rec.get("eid")
                        except (ValueError, AttributeError):
                            continue  # a corrupt or truncated line is skipped
                        if isinstance(eid, str):
                            eids.append(eid)
                            records.append(rec)
                    equity = self._parse_equity(await client.get(self.key("equity", doc["sid"])))
                    pnl = self._parse_pnl(await client.get(self.key("spnl", doc["sid"])))
            else:
                await client.delete(self.key("current"))  # unreadable leftover
        ledger, backfill, last = await self._load_ledger(client)
        self.journal.adopt(
            meta,
            eids,
            equity=equity,
            pnl=pnl,
            records=records,
            ledger=ledger,
            backfill=backfill,
            last_finished=last,
        )

    async def _load_ledger(
        self, client: Any
    ) -> tuple[list[Any], list[tuple[str, float, list[dict[str, Any]]]], dict[str, Any] | None]:
        """
        Patch D53: the stored run documents (untrusted: the journal checks each), the entries to build
        for finished sessions that have none yet (an older dashboard finished them, or they predate the
        ledger), and the summary of the newest finished session.
        """
        index_key = self.key("ledger", "index")
        ids = list(await client.zrange(index_key, 0, -1))[-LEDGER_MAX_RUNS:]
        docs: list[Any] = []
        dangling: list[str] = []
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            raws = await client.mget([self.key("ledger", "run", i) for i in chunk])
            for rid, raw in zip(chunk, raws, strict=True):
                doc = self._parse_doc(raw)
                if doc is None or clean_entry(doc) is None:
                    dangling.append(
                        rid
                    )  # missing, not JSON, or not a usable entry: it must not hold a slot
                    continue
                docs.append(doc)
        if dangling:
            pipe = client.pipeline(transaction=True)
            pipe.zrem(index_key, *dangling)
            pipe.delete(*[self.key("ledger", "run", i) for i in dangling])
            await pipe.execute()
        finished = list(await client.zrange(self.key("index"), 0, -1))
        have = set(await client.zrange(self.key("ledger", "sessions"), 0, -1))
        todo = [sid for sid in finished if sid not in have]
        backfill: list[tuple[str, float, list[dict[str, Any]]]] = []
        if todo:
            raws = await client.mget([self.key("meta", sid) for sid in todo])
            for sid, raw in zip(todo, raws, strict=True):
                doc = self._parse_doc(raw)
                started = finite_float(doc.get("started_at")) if isinstance(doc, dict) else None
                entries = entries_from_meta(doc) if isinstance(doc, dict) else []
                backfill.append((sid, started or 0.0, entries))
        last: dict[str, Any] | None = None
        if finished:
            newest = self._parse_doc(await client.get(self.key("meta", finished[-1])))
            last = newest if isinstance(newest, dict) else None
        return docs, backfill, last

    @staticmethod
    def _parse_doc(raw: Any) -> Any:
        """
        A stored JSON document, or None when it is missing, not JSON, nested absurdly or holds a lone
        surrogate (Patch DB1: such a document is refused, never trusted).
        """
        if not raw:
            return None
        try:
            return loads_checked(raw)
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _parse_equity(raw: Any) -> dict[str, Any] | None:
        try:
            doc = json.loads(raw) if raw else None
        except ValueError:
            return None
        return doc if isinstance(doc, dict) and isinstance(doc.get("points"), list) else None

    @staticmethod
    def _parse_pnl(raw: Any) -> dict[str, Any] | None:
        try:
            doc = json.loads(raw) if raw else None
        except ValueError:
            return None
        return doc if isinstance(doc, dict) and isinstance(doc.get("series"), dict) else None

    async def flush(self, client: Any) -> None:
        """
        Store everything queued since the last successful flush (all or nothing per call).
        """
        assert self.journal is not None
        ops, queued, version = self.journal.take_pending()
        if not ops:
            return
        pipe = client.pipeline(transaction=True)
        finalized = False
        for op in ops:
            kind = op[0]
            if kind == "rpush":
                pipe.rpush(self.key("rec", op[1]), *op[2])
            elif kind == "finalize":
                pipe.set(self.key("meta", op[1]), op[2])
                pipe.zadd(self.key("index"), {op[1]: op[3]})
                pipe.delete(self.key("current"))
                finalized = True
            elif kind == "equity":
                pipe.set(self.key("equity", op[1]), op[2])
            elif kind == "spnl":
                pipe.set(self.key("spnl", op[1]), op[2])
            elif kind == "discard":
                pipe.delete(
                    self.key("rec", op[1]), self.key("equity", op[1]), self.key("spnl", op[1])
                )
                pipe.delete(self.key("current"))
            elif kind == "lput":
                pipe.set(self.key("ledger", "run", op[1]), op[2])
                pipe.zadd(self.key("ledger", "index"), {op[1]: op[3]})
            elif kind == "ldel":
                pipe.delete(*[self.key("ledger", "run", rid) for rid in op[1]])
                pipe.zrem(self.key("ledger", "index"), *op[1])
            elif kind == "lsession":
                pipe.zadd(self.key("ledger", "sessions"), {op[1]: op[2]})
            elif kind == "drop_current":
                pipe.delete(self.key("current"))
            elif kind == "current":
                pipe.set(self.key("current"), op[1])
        try:
            await pipe.execute()
        except BaseException:
            self.journal.nack()  # nothing was stored: the queued operations may be replaced again
            raise
        self.journal.ack(queued, version)
        if finalized:
            await self.retain(client)

    async def retain(self, client: Any) -> None:
        """
        Keep the newest `max_sessions` finished sessions and at most `max_total_bytes` in all.
        """
        sids = list(await client.zrange(self.key("index"), 0, -1))  # oldest first
        metas = await client.mget([self.key("meta", s) for s in sids]) if sids else []
        sizes: dict[str, int] = {}
        orphans: list[str] = []
        for sid, raw in zip(sids, metas, strict=True):
            try:
                sizes[sid] = int(json.loads(raw)["bytes"]) + len(raw) if raw else -1
            except (ValueError, KeyError, TypeError):
                sizes[sid] = -1
            if sizes[sid] < 0:
                orphans.append(sid)
        keep = [s for s in sids if s not in orphans]
        drop = list(orphans)
        while len(keep) > self.max_sessions:
            drop.append(keep.pop(0))
        total = sum(sizes[s] for s in keep)
        while total > self.max_total_bytes and len(keep) > 1:
            oldest = keep.pop(0)
            total -= sizes[oldest]
            drop.append(oldest)
        if drop:
            pipe = client.pipeline(transaction=True)
            for sid in drop:
                pipe.delete(
                    self.key("meta", sid),
                    self.key("rec", sid),
                    self.key("equity", sid),
                    self.key("spnl", sid),
                )
                pipe.zrem(self.key("index"), sid)
            await pipe.execute()
            LOG.info("Paper journal retention dropped %d old session(s)", len(drop))
        # Patch D53: the list of sessions turned into ledger entries follows the stored sessions
        marked = list(await client.zrange(self.key("ledger", "sessions"), 0, -1))
        stale = [sid for sid in marked if sid not in set(keep)]
        if stale:
            pipe = client.pipeline(transaction=True)
            pipe.zrem(self.key("ledger", "sessions"), *stale)
            await pipe.execute()

    async def list_sessions(self, client: Any) -> list[dict[str, Any]]:
        """
        The finished sessions, newest first, as summaries.
        """
        sids = list(await client.zrevrange(self.key("index"), 0, self.max_sessions - 1))
        if not sids:
            return []
        out = []
        for raw in await client.mget([self.key("meta", s) for s in sids]):
            try:
                meta = json.loads(raw) if raw else None
            except ValueError:
                meta = None
            if isinstance(meta, dict):
                out.append(public_meta(meta))
        return out

    async def earlier_page(
        self, client: Any, kind: str, after: str | None, limit: int
    ) -> dict[str, Any]:
        """
        One page of earlier paper sessions for the Monitor's main blocks (Patch D57): the stored finished
        sessions, newest first, the `limit` sessions that follow session `after` (the first ones without
        it), but fewer when their rows would pass `PAGE_ROWS` (the first session always comes). `kind` is
        `positions` (the rows of the Position history block) or `fills`. A session whose summary is not
        usable is skipped and counted; one whose records are partly unusable is listed with the count of
        what was left out. Returns `sessions`, `next` (the session to ask after, None at the end),
        `stored` (the sessions with details) and `skipped`.
        """
        listed = [
            sid
            for sid in await client.zrevrange(self.key("index"), 0, MAX_LISTED - 1)
            if isinstance(sid, str) and SID_RE.fullmatch(sid)
        ]
        # anything older than a pruned session is pruned too, so an unknown `after` means the end
        start = (listed.index(after) + 1) if after in listed else (len(listed) if after else 0)
        window = listed[start : start + limit]
        raws = await client.mget([self.key("meta", sid) for sid in window]) if window else []
        sessions: list[dict[str, Any]] = []
        used = consumed = skipped = 0
        for sid, raw in zip(window, raws, strict=True):
            meta = self._parse_doc(raw)
            summary = clean_session(meta, sid)
            if summary is None:
                skipped += 1
                consumed += 1
                continue
            built = self.earlier_cache.get(summary)
            if built is None:
                built = await self._built_once(client, sid, meta, summary)
            if built["failed"]:
                skipped += 1  # the rows of this session could not be built: skipped and counted
                consumed += 1
                continue
            part = built[kind]
            if sessions and used + len(part["rows"]) > PAGE_ROWS:
                break
            used += len(part["rows"])
            consumed += 1
            sessions.append(
                {
                    **summary,
                    "truncated": summary["truncated"] or built["read_cut"],
                    "available": built["available"],
                    "skipped": built["skipped"],
                    "rows_total": part["rows_total"],
                    "rows": part["rows"],
                }
            )
        more = consumed > 0 and start + consumed < len(listed)
        return {
            "sessions": sessions,
            "next": window[consumed - 1] if more else None,
            "stored": len(listed),
            "skipped": skipped,
            "listed": listed,
        }

    async def _built_once(
        self, client: Any, sid: str, meta: Any, summary: Mapping[str, Any]
    ) -> dict[str, Any]:
        """
        The built session, read once however many requests ask for it at the same time (the Position
        history and Orders blocks both ask at a page load). A Redis failure is raised to every waiter
        and nothing is cached; a session that cannot be built is cached as failed.
        """
        key = (sid, EarlierCache.stamp(summary))
        waiting = self._earlier_inflight.get(key)
        if waiting is not None:
            return await waiting
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._earlier_inflight[key] = future
        try:
            built = await self._read_earlier(client, sid, meta, summary)
        except asyncio.CancelledError:
            future.cancel()
            raise
        except BaseException as exc:
            future.set_exception(exc)
            future.exception()  # marked as retrieved when nobody else waits
            raise
        else:
            self.earlier_cache.put(summary, built)
            future.set_result(built)
            return built
        finally:
            self._earlier_inflight.pop(key, None)

    async def _read_earlier(
        self, client: Any, sid: str, meta: Any, summary: Mapping[str, Any]
    ) -> dict[str, Any]:
        """
        A stored session's records (at most `READ_LIMIT`; the rest is counted as skipped and the session
        is marked truncated) turned into what the earlier-session blocks show; see `earlier.build_session`.
        The parsing and the build run in a thread, so the event loop (the stream consumer and the
        sockets) is not held; they touch only their own data.
        """
        lines = await client.lrange(self.key("rec", sid), 0, READ_LIMIT)
        cut = len(lines) > READ_LIMIT
        over = 0
        if cut:
            lines = lines[:READ_LIMIT]
            over = max(1, int(summary["records"]) - READ_LIMIT)
        built = await asyncio.to_thread(self._digest_earlier, sid, lines, meta, over)
        built["read_cut"] = cut
        return built

    @staticmethod
    def _digest_earlier(sid: str, lines: list[Any], meta: Any, unreadable: int) -> dict[str, Any]:
        """
        Check the stored records one by one (Patch DB1) and build the session. A failure of the build
        itself (a record shape nobody foresaw) is logged and gives a failed session, never an exception.
        """
        records: list[dict[str, Any]] = []
        seen: set[str] = set()
        for line in lines:
            rec = JournalStore._parse_doc(line)
            if not isinstance(rec, dict) or not seed_record_ok(rec) or not record_types_ok(rec):
                unreadable += 1
                continue
            eid = rec.get("eid")
            if isinstance(eid, str):
                if eid in seen:
                    continue  # a batch that was stored twice
                seen.add(eid)
            records.append(rec)
        records.sort(key=lambda r: finite_float(r.get("ts")) or 0.0)
        try:
            return build_session(segments_of(meta), records, unreadable)
        except Exception as exc:
            LOG.warning("Earlier session %s could not be built: %s", sid, type(exc).__name__)
            return failed_session(unreadable)

    async def get_session(
        self, client: Any, sid: str, events_limit: int = 1000
    ) -> dict[str, Any] | None:
        """
        One finished session: summary, fills, closed trades, balance snapshots and events.
        """
        if SID_RE.fullmatch(sid) is None:
            return None
        raw = await client.get(self.key("meta", sid))
        if not raw:
            return None
        try:
            meta = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(meta, dict):
            return None
        records: list[dict[str, Any]] = []
        seen: set[str] = set()
        for line in await client.lrange(self.key("rec", sid), 0, -1):
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            eid = rec.get("eid")
            if isinstance(eid, str):
                if eid in seen:
                    continue  # a batch that was stored twice
                seen.add(eid)
            records.append(rec)
        records.sort(key=lambda r: r.get("ts") or 0.0)
        equity = self._parse_equity(await client.get(self.key("equity", sid)))
        pnl = self._parse_pnl(await client.get(self.key("spnl", sid)))
        events = [r for r in records if r.get("k") in {"order", "fill", "position"}]
        return {
            "session": public_meta(meta),
            "fills": [r for r in records if r.get("k") == "fill"],
            "trades": [
                r
                for r in records
                if r.get("k") == "position" and r.get("event") == "PositionClosed"
            ],
            "balances": [r for r in records if r.get("k") == "balance"],
            "events": events[-events_limit:],
            "events_total": len(events),
            "equity": None
            if equity is None
            else {
                "currency": equity.get("currency"),
                "peak": equity.get("peak"),
                "max_drawdown_pct": equity.get("max_drawdown_pct"),
                "points": equity["points"],
            },
            "strategy_pnl_series": None
            if pnl is None
            else {"currency": pnl.get("currency"), "series": pnl["series"]},
        }

    async def get_run_detail(
        self,
        client: Any,
        entry: Mapping[str, Any],
        *,
        segments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        What the stored session holds of one ledger run (Patch D53): its closed positions (the rows of the
        Position history block, built by the same function that rebuilds them after a restart), fills,
        order and position events and its P&L curve. A session whose records are gone says so
        (`available` false and why) instead of answering with empty lists.
        """
        sid = entry["session"]
        records: list[dict[str, Any]] = []
        seen: set[str] = set()
        for line in await client.lrange(self.key("rec", sid), 0, -1):
            rec = self._parse_doc(line)
            if not isinstance(rec, dict) or not seed_record_ok(rec):
                continue
            eid = rec.get("eid")
            if isinstance(eid, str):
                if eid in seen:
                    continue  # a batch that was stored twice
                seen.add(eid)
            records.append(rec)
        records.sort(key=lambda r: finite_float(r.get("ts")) or 0.0)
        meta = self._parse_doc(await client.get(self.key("meta", sid)))
        if not isinstance(meta, dict):
            live = self._parse_doc(await client.get(self.key("current")))
            meta = live if isinstance(live, dict) and live.get("sid") == sid else {}
        if segments is not None:
            # a strategy id that more than one deployment of the session used (known now, maybe not
            # when the run ended)
            mine = set(entry["sids"])
            used = [v for v in segments.values() if isinstance(v, Mapping) and v.get("sid") in mine]
            if len(used) > len(entry["keys"]) or len({v.get("dep") for v in used}) > 1:
                entry = {**entry, "shared": True}
        chosen, skipped = select_records(entry, records)
        if segments is None:
            dep = entry["deployment_id"]
            segments = {f"{sid_}@{dep}": {"sid": sid_, "dep": dep} for sid_ in entry["sids"] if dep}
        rows = rows_from_records([dict(r) for r in chosen], {}, resolve_label, dict(segments))
        mine = [r for r in rows if r["strategy_id"] in entry["sids"]]
        fills = [r for r in chosen if r.get("k") == "fill"]
        events = [r for r in chosen if r.get("k") in {"order", "position"}]
        reason = None
        if not records:
            reason = "idle" if entry["idle"] else "removed"
        elif not chosen and skipped:
            reason = "unattributed"
        pnl = self._parse_pnl(await client.get(self.key("spnl", sid)))
        return {
            "run": dict(entry),
            "available": bool(records),
            "reason": reason,
            "positions": list(reversed(mine))[:DETAIL_ROWS],
            "positions_total": len(mine),
            "fills": fills[-DETAIL_ROWS:],
            "fills_total": len(fills),
            "events": events[-DETAIL_ROWS:],
            "events_total": len(events),
            "curve": self._run_curve(pnl, entry),
            "truncated": meta.get("truncated") is True,
            "skipped": skipped,
        }

    @staticmethod
    def _run_curve(
        pnl: Mapping[str, Any] | None, entry: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        series = pnl.get("series") if isinstance(pnl, Mapping) else None
        if not isinstance(series, Mapping):
            return None
        for key in entry["keys"]:
            raw = series.get(key)
            if not isinstance(raw, list):
                continue
            points = [
                [float(p[0]), float(p[1])]
                for p in raw
                if isinstance(p, list)
                and len(p) == 2
                and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in p)
                and finite_float(p[0]) is not None
                and finite_float(p[1]) is not None
            ]
            if points:
                currency = pnl.get("currency") if isinstance(pnl, Mapping) else None
                return {
                    "key": key,
                    "currency": currency if isinstance(currency, str) else None,
                    "points": thin(points, CURVE_POINTS),
                }
        return None
