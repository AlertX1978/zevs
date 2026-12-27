"""
Position history (Patch D43): the closed positions (round-trip trades) of the current trading state.

One row per position that went FLAT while the dashboard watched. The row is built by `DashboardState`
from the node's `PositionClosed` event, the open position it tracked, the fills of that position and
the strategy telemetry; this module only holds the rows: a bounded list, newest first on output,
de-duplicated by row id, with paging and the filters of the endpoint. Nothing here does I/O.

Lifetime: the same as the other trading state (orders, positions, events, per-strategy P&L): cleared by
`DashboardState.reset_trading()` (a new trading epoch: a paper restart or reset, a mode switch).
`generation` counts those clears, so a client can tell that the rows it holds belong to a discarded run.
"""

from __future__ import annotations

import bisect
import math
import time
from collections import deque
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from .parser import _dec as parse_decimal
from .safe import contains_lone_surrogate, finite_float

MAX_ROWS = 1000  # closed positions kept in memory (the oldest are dropped, and counted)
SNAPSHOT_ROWS = 50  # the newest rows a snapshot carries
UPDATE_ROWS = 50  # at most this many new / changed rows in one WebSocket update
MAX_PAGE = 500
DEFAULT_PAGE = 100
MAX_OFFSET = 10_000
MAX_SEEN_IDS = 5000  # row ids remembered after a row was dropped, so a replay cannot bring it back

RETURN_PLACES = 4


def _dec(value: Any) -> Decimal | None:
    return parse_decimal(value)  # Patch DB1: the parser's rule (finite, a float can hold it)


def seed_record_ok(record: Mapping[str, Any]) -> bool:
    """
    Whether a stored journal record may seed the history (Patch DB1): a session stored before the
    parser refused them may hold a lone surrogate or a time that is infinite or out of range.
    """
    if contains_lone_surrogate(record):
        return False
    for key in ("ts", "ts_opened"):
        value = record.get(key)
        is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
        # a non-number is left to the existing handling (the row is skipped there)
        if is_number and (finite_float(value) is None or abs(value) >= 1 << 64):
            return False
    return True


def return_pct(
    instrument_id: str | None,
    quantity: Any,
    avg_px_open: Any,
    realized: Any,
) -> str | None:
    """
    The realized result as a percentage of the entry notional (`quantity * avg_px_open`), as a decimal
    string; None when it cannot be computed exactly. Only instruments whose result is in the quote
    currency (linear perpetuals and spot, with the result currency being the symbol's quote) qualify:
    for an inverse contract the notional is not `quantity * price`.
    """
    if not isinstance(realized, dict) or not instrument_id:
        return None
    qty, px, pnl = _dec(quantity), _dec(avg_px_open), _dec(realized.get("amount"))
    currency = realized.get("currency")
    if qty is None or px is None or pnl is None or not isinstance(currency, str) or not currency:
        return None
    symbol, _, rest = instrument_id.partition("-")
    product = rest.partition(".")[0]
    if product not in {"LINEAR", "SPOT"} or not symbol.endswith(currency):
        return None
    notional = qty * px
    if notional <= 0:
        return None
    try:
        result = round(pnl / notional * 100, RETURN_PLACES)
    except (
        InvalidOperation
    ):  # Patch DB1: two valid numbers whose ratio has too many digits to round
        return None
    return format(result, "f") if math.isfinite(float(result)) else None


class PositionHistory:
    """
    The bounded list of closed positions of the current trading state.
    """

    def __init__(self, max_rows: int = MAX_ROWS) -> None:
        self.max_rows = max_rows
        self.generation = 0
        self._sorted: list[
            tuple[float, int, dict[str, Any]]
        ] = []  # (ts_closed, seq, row), oldest first
        self._ids: set[str] = set()
        self._seen: deque[str] = deque()
        self._seen_set: set[str] = set()
        self._seq = 0
        self.dropped = 0
        self.incomplete = False  # the journal this list was seeded from was truncated
        self._changed: dict[str, dict[str, Any]] = {}
        # Patch D51: which telemetry entry gave each held row its exit reason, `(entry n, entry ts)`.
        # One item per held row at most, so it is bounded by `max_rows`; it leaves with its row.
        self._exit_pair: dict[str, tuple[int, float]] = {}
        # Patch D51: the version of each held row, sent as `rev` (see `stamp`). One integer per held row.
        self._rev: dict[str, int] = {}
        self._rev_last = 0
        self.reset()

    def reset(self) -> None:
        """
        Forget every row (the trading state was discarded).
        """
        self.generation += 1
        self._sorted = []
        self._ids = set()
        self._seen = deque()
        self._seen_set = set()
        self._seq = 0
        self.dropped = 0
        self.incomplete = False
        self._changed = {}
        self._exit_pair = {}
        self._rev = {}  # `_rev_last` is kept: a version number never goes back

    def __len__(self) -> int:
        return len(self._sorted)

    @property
    def rows(self) -> list[dict[str, Any]]:
        """
        The held rows, oldest first (a view for the state's own lookups; do not mutate the list).
        """
        return [item[2] for item in self._sorted]

    def add(self, row: dict[str, Any]) -> bool:
        """
        Add a closed position; False (nothing changes) when a row with this id was already held or
        dropped. The oldest row falls out past the cap and is counted in `dropped`.
        """
        row_id = row["id"]
        if row_id in self._ids or row_id in self._seen_set:
            return False
        self._seq += 1
        bisect.insort(self._sorted, (float(row["ts_closed"]), self._seq, row), key=lambda i: i[:2])
        self._ids.add(row_id)
        self._changed[row_id] = row
        self._bump(row_id)
        while len(self._sorted) > self.max_rows:
            _, _, old = self._sorted.pop(0)
            self._ids.discard(old["id"])
            self._changed.pop(old["id"], None)
            self._exit_pair.pop(old["id"], None)
            self._rev.pop(old["id"], None)
            self._remember(old["id"])
            self.dropped += 1
        return True

    def _bump(self, row_id: str) -> None:
        """
        A new version of a row: a number larger than every one given before, also across a dashboard
        restart (microseconds of the clock, and at least one more than the last).
        """
        self._rev_last = max(self._rev_last + 1, int(time.time() * 1_000_000))
        self._rev[row_id] = self._rev_last

    def stamp(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """
        Copies of `rows` for the wire, each with its version as the last key, `rev` (Patch D51): a page
        built later than an update always carries the higher number, so a client can keep the newer
        copy of a row whichever way the two reached it. The held rows themselves do not carry it.
        """
        return [{**r, "rev": self._rev.get(r["id"], 0)} for r in rows]

    def _remember(self, row_id: str) -> None:
        self._seen.append(row_id)
        self._seen_set.add(row_id)
        if len(self._seen) > MAX_SEEN_IDS:
            self._seen_set.discard(self._seen.popleft())

    def between(self, lo: float, hi: float, limit: int = 200) -> list[dict[str, Any]]:
        """
        The rows closed in `[lo, hi]`, newest first, at most `limit` (a bisect, not a scan).
        """
        a = bisect.bisect_left(self._sorted, lo, key=lambda i: i[0])
        b = bisect.bisect_right(self._sorted, hi, key=lambda i: i[0])
        return [i[2] for i in reversed(self._sorted[max(a, b - limit) : b])]

    def drop_before(self, floor: float) -> int:
        """
        Remove the rows closed before `floor` (closes of an earlier run that a replay brought in); they
        are not counted as `dropped`. Returns how many went.
        """
        keep = [i for i in self._sorted if i[0] >= floor]
        gone = len(self._sorted) - len(keep)
        if gone:
            for item in self._sorted:
                if item[0] < floor:
                    self._ids.discard(item[2]["id"])
                    self._changed.pop(item[2]["id"], None)
                    self._exit_pair.pop(item[2]["id"], None)
                    self._rev.pop(item[2]["id"], None)
            self._sorted = keep
        return gone

    def complete(self, row: dict[str, Any], node_peak: bool = False) -> None:
        """
        A row with this id is held (for example seeded from the journal): take over the fields it lacks
        from `row`, so a replay of the same close can add the fees or the exit reason.
        """
        held = next((i[2] for i in reversed(self._sorted) if i[2]["id"] == row["id"]), None)
        if held is None:
            return
        changed = False
        if node_peak and row.get("quantity") is not None:
            # the node's own `peak_quantity` is the primary figure; a seeded one is derived and yields
            mine, theirs = _dec(held.get("quantity")), _dec(row["quantity"])
            if mine != theirs:
                held["quantity"] = row["quantity"]
                held["return_pct"] = row.get("return_pct")
                changed = True
        for key in (
            "fees",
            "exit_reason",
            "avg_px_close",
            "side",
            "quantity",
            "return_pct",
            "realized_pnl",
        ):
            if held.get(key) is None and row.get(key) is not None:
                held[key] = row[key]
                changed = True
        if changed:
            self._changed[held["id"]] = held
            self._bump(held["id"])

    def exit_pair(self, row_id: str) -> tuple[int, float] | None:
        """
        The telemetry entry `(n, ts)` this row's exit reason was taken from (Patch D51), if any.
        """
        return self._exit_pair.get(row_id)

    def set_exit_pair(self, row_id: str, pair: tuple[int, float] | None) -> None:
        """
        Remember (or, with None, forget) the entry a held row's exit reason came from.
        """
        if row_id not in self._ids:
            return
        if pair is None:
            self._exit_pair.pop(row_id, None)
        else:
            self._exit_pair[row_id] = pair

    def touch(self, row: dict[str, Any]) -> None:
        """
        A held row changed (its exit reason became known): it travels in the next update again.
        """
        if row["id"] in self._ids:
            self._changed[row["id"]] = row
            self._bump(row["id"])

    def page(
        self,
        limit: int = DEFAULT_PAGE,
        offset: int = 0,
        *,
        strategy_id: str | None = None,
        instrument_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """
        `(rows, total)`: the newest-first slice `[offset, offset + limit)` of the rows matching the
        filters, and how many rows match.
        """
        matching = [
            item[2]
            for item in reversed(self._sorted)
            if (strategy_id is None or item[2].get("strategy_id") == strategy_id)
            and (instrument_id is None or item[2].get("instrument_id") == instrument_id)
        ]
        return matching[offset : offset + limit], len(matching)

    def newest(self, count: int) -> list[dict[str, Any]]:
        """
        The newest `count` rows, newest first.
        """
        return [item[2] for item in reversed(self._sorted[-count:])] if count > 0 else []

    def take_changed(self, count: int = UPDATE_ROWS) -> tuple[list[dict[str, Any]], bool]:
        """
        The rows added or changed since the last call, newest first (at most `count`), and whether
        some were left out. Clears the pending set.
        """
        changed = sorted(
            self._changed.values(), key=lambda r: (float(r["ts_closed"]), r["id"]), reverse=True
        )
        self._changed = {}
        return changed[:count], len(changed) > count

    def has_changes(self) -> bool:
        return bool(self._changed)

    def summary(self) -> dict[str, Any]:
        """
        The figures that describe the list as a whole.
        """
        return {
            "generation": self.generation,
            "total": len(self._sorted),
            "dropped": self.dropped,
            "capacity": self.max_rows,
            "incomplete": self.incomplete,
        }


# ---------------------------------------------------------------------- rows from the paper journal


def _ns_s(value: Any) -> float | None:
    return value / 1e9 if isinstance(value, int) and not isinstance(value, bool) and value else None


def _journal_trade(
    fills: list[dict[str, Any]],
    changes: list[dict[str, Any]],
    opened: float | None,
    closed: float,
) -> tuple[dict[str, str] | None, Decimal | None]:
    """
    `(fees, peak size)` of ONE trade from the journal's records, each only when exact.
    Peak size: the largest running position the trade's fills (from its opening to its close) reach,
    when they net to zero; else the largest quantity of the trade's PositionOpened / PositionChanged
    records; else None (never the last tracked size, which is smaller after a partial close).
    Fees (the same rule as live): every fill with a commission, one currency, bought and sold cancelling.
    """
    if opened is None:
        return None, None
    mine = [f for f in fills if opened <= float(f.get("ts") or 0) <= closed]
    peak: Decimal | None = None
    fees: dict[str, str] | None = None
    if mine:
        signed = Decimal(0)
        top = Decimal(0)
        usable = True
        totals: dict[str, Decimal] = {}
        paid = True
        for f in mine:
            qty, side = _dec(f.get("qty")), f.get("side")
            if qty is None or side not in {"BUY", "SELL"}:
                usable = False
                break
            signed += qty if side == "BUY" else -qty
            top = max(top, abs(signed))
            fee = f.get("fee")
            amount = _dec(fee.get("amount")) if isinstance(fee, dict) else None
            currency = fee.get("currency") if isinstance(fee, dict) else None
            if amount is None or not currency:
                paid = False
            else:
                totals[currency] = totals.get(currency, Decimal(0)) + amount
        if usable and signed == 0:
            peak = top
            if paid and len(totals) == 1:
                ((ccy, total),) = totals.items()
                if math.isfinite(float(total)):  # Patch DB1: a sum can pass the range of a float
                    fees = {"amount": format(total, "f"), "currency": ccy}
    if peak is None:
        sizes = [
            q
            for c in changes
            if opened
            <= float(c.get("ts") or 0)
            < closed  # a record AT the close is the next trade's (a flip)
            for q in [_dec(c.get("qty"))]
            if q is not None
        ]
        if sizes:
            peak = max(sizes)
    return fees, peak


def _seed_deployment(
    rec: Mapping[str, Any],
    sid: str | None,
    labels: Mapping[str, Any],
    resolve: Any,
    segments: Mapping[str, Any] | None,
) -> str | None:
    """
    The deployment a journal-seeded row belongs to (Patch D51). The deployment is the one the close was
    booked to, the same one the per-strategy P&L table counts the trade under, and the one a live row
    gets (the label at the close). The journal now stores it in the close record (`dep`). A record
    from before that has none, so: when the session saw only one deployment under that strategy id
    (`segments`), that is the answer; when it saw several, the data does not say which one closed the
    trade and the answer is None. The session's latest label is used only when no segment list was
    given at all (a caller that cannot know better), never when it could be a different deployment.
    """
    recorded = rec.get("dep")
    if isinstance(recorded, str) and recorded:
        return recorded
    if sid is None:
        return None
    if segments is None:
        label = resolve(sid, labels)
        dep = label.get("deployment_id") if label else None
        return dep if isinstance(dep, str) and dep else None
    deps = {
        v.get("dep")
        for v in segments.values()
        if isinstance(v, Mapping)
        and v.get("sid") == sid
        and isinstance(v.get("dep"), str)
        and v.get("dep")
    }
    return next(iter(deps)) if len(deps) == 1 else None


def rows_from_records(
    records: list[dict[str, Any]],
    labels: dict[str, Any],
    resolve: Any,
    segments: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """
    The history rows of the closed positions a paper session's journal stored (oldest first). The row id
    follows the live rule (`<position id>:<close event id>`, the event's `ts_event` when it had no id),
    so a replay of the same close is recognised. What the journal does not hold is None: the exit reason
    (matched later from telemetry), `deployment_id` when the session recorded no label, and the peak
    size (and so the return) when neither the fills nor the open / change records give it exactly.
    """
    seen: set[str] = set()
    fills_by_position: dict[str, list[dict[str, Any]]] = {}
    changes_by_position: dict[str, list[dict[str, Any]]] = {}
    closes: list[dict[str, Any]] = []
    for rec in records:
        eid = rec.get("eid")
        if not isinstance(eid, str) or eid in seen:
            continue  # a batch that was stored twice
        seen.add(eid)
        if rec.get("k") == "fill" and isinstance(rec.get("position_id"), str):
            fills_by_position.setdefault(rec["position_id"], []).append(rec)
        elif rec.get("k") == "position" and rec.get("event") == "PositionClosed":
            closes.append(rec)
        elif (
            rec.get("k") == "position"
            and rec.get("event") in {"PositionOpened", "PositionChanged"}
            and isinstance(rec.get("position_id"), str)
        ):
            changes_by_position.setdefault(rec["position_id"], []).append(rec)
    rows: list[dict[str, Any]] = []
    for rec in closes:
        ts = rec.get("ts")
        position_id = rec.get("position_id")
        if not isinstance(ts, (int, float)) or not isinstance(position_id, str):
            continue
        eid = rec["eid"]
        parts = eid.split(":", 2)
        tail = parts[2] if eid.startswith("PositionClosed:") and len(parts) == 3 else eid
        opened = _ns_s(rec.get("ts_opened"))
        fees, peak = _journal_trade(
            fills_by_position.get(position_id, []),
            changes_by_position.get(position_id, []),
            opened,
            float(ts),
        )
        quantity = format(peak, "f") if peak is not None and peak > 0 else None
        sid = rec.get("strategy_id") if isinstance(rec.get("strategy_id"), str) else None
        dep = _seed_deployment(rec, sid, labels, resolve, segments)
        money = rec.get("realized_pnl")
        money = money if isinstance(money, dict) and money.get("currency") else None
        instrument_id = rec.get("instrument_id")
        avg_open = rec.get("avg_px_open")
        rows.append(
            {
                "id": f"{position_id}:{tail}",
                "position_id": position_id,
                "instrument_id": instrument_id,
                "strategy_id": sid,
                "deployment_id": dep,
                "side": rec.get("side") if rec.get("side") in {"LONG", "SHORT"} else None,
                "quantity": quantity,
                "avg_px_open": avg_open,
                "avg_px_close": rec.get("avg_px_close"),
                "ts_opened": opened,
                "ts_closed": float(ts),
                "duration_s": (
                    round(float(ts) - opened, 3) if opened is not None and ts >= opened else None
                ),
                "realized_pnl": money,
                "fees": fees,
                "return_pct": return_pct(instrument_id, quantity, avg_open, money),
                "exit_reason": None,
            }
        )
    return rows
