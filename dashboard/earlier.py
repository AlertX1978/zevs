"""
Earlier paper sessions in the Monitor's main blocks (Patch D57).

After a node restart the live blocks start empty, because a restart is a new paper session. The paper
journal keeps the finished sessions (`journal.py`); this module is the synchronous, I/O-free half of
what lets the Position history and Orders blocks show them below the live session:

* `clean_session`: the summary of one stored session (started, ended, how it ended, what was still open),
  rebuilt from known fields only (Patch DB1: a stored document is never trusted as it is);
* `build_session`: the closed positions of the session, built by `position_history.rows_from_records` (the
  function that rebuilds the Position history after a dashboard restart, so a position shows the same
  figures it showed while its session was live) and the fills, each row checked field by field;
* `EarlierCache`: the few most recently read sessions, so a second page or a refresh does not read the
  records again;
* `grand_totals`: the totals of ALL earlier sessions, taken from the Strategy ledger (the same figures
  the ledger and the stored session summaries hold), so the block can show the whole history without
  loading every page.

Nothing here does I/O. `JournalStore.earlier_page` reads Redis and uses these.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Mapping
from typing import Any

from .ledger import _count, _decimal_text, _open_at_end, _text, totals_of
from .position_history import rows_from_records
from .safe import finite_float
from .strategy_pnl import resolve_label

KINDS = ("positions", "fills")
DEFAULT_SESSIONS = 3  # sessions in a page
MAX_SESSIONS = 5  # at most this many sessions in a page (`limit`)
PAGE_ROWS = (
    500  # a page stops adding sessions once it holds this many rows (the first always comes)
)
SESSION_ROWS = 500  # the newest rows of one session an answer holds
CACHE_SESSIONS = 6  # sessions kept in memory
MAX_LABELS = 50
MAX_LISTED = 60  # stored sessions looked at (the journal keeps 30)
END_REASONS = ("node_restart", "paper_reset", "mode_switch")
SESSION_KEYS = (
    "sid",
    "started_at",
    "ended_at",
    "started_approx",
    "ended_late",
    "end_reason",
    "truncated",
    "fills",
    "trades",
    "records",
    "labels",
    "open_at_end",
    "open_at_end_total",
)
ROW_KEYS = (
    "id",
    "position_id",
    "instrument_id",
    "strategy_id",
    "deployment_id",
    "side",
    "quantity",
    "avg_px_open",
    "avg_px_close",
    "ts_opened",
    "ts_closed",
    "duration_s",
    "realized_pnl",
    "fees",
    "return_pct",
    "exit_reason",
)
FILL_KEYS = (
    "id",
    "ts",
    "instrument_id",
    "side",
    "qty",
    "px",
    "fee",
    "strategy_id",
    "order_id",
    "trade_id",
    "position_id",
)


# --------------------------------------------------------------------------- validation


def _money(value: Any) -> dict[str, str] | None:
    if not isinstance(value, Mapping):
        return None
    amount, currency = _decimal_text(value.get("amount")), _text(value.get("currency"), 20)
    return None if amount is None or currency is None else {"amount": amount, "currency": currency}


def _time(value: Any) -> float | None:
    number = finite_float(value)
    return None if number is None or abs(number) >= 1 << 64 else number


def _labels(value: Any) -> dict[str, dict[str, Any]]:
    """
    The names the session knew its strategy ids by (the web names the session's rows with these, never
    with what the same id means today).
    """
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(value, Mapping):
        return out
    for sid, raw in value.items():
        if len(out) >= MAX_LABELS:
            break
        key, name = _text(sid, 64), _text(raw.get("name"), 80) if isinstance(raw, Mapping) else None
        if key is None or name is None or not isinstance(raw, Mapping):
            continue
        version = raw.get("version")
        out[key] = {
            "name": name,
            "version": version
            if isinstance(version, int) and not isinstance(version, bool) and version >= 0
            else None,
            "deployment_id": _text(raw.get("deployment_id"), 64),
            "instrument_id": _text(raw.get("instrument_id"), 64),
        }
    return out


def clean_session(meta: Any, sid: str) -> dict[str, Any] | None:
    """
    The summary of a stored finished session (`sid` is the one the index named), from known fields only;
    None when the document is not a usable summary of that session.
    """
    if not isinstance(meta, Mapping) or meta.get("sid") != sid:
        return None
    started = _time(meta.get("started_at"))
    ended = _time(meta.get("ended_at"))
    if ended is None:
        ended = _time(meta.get("last_seen"))
    if started is None:
        return None
    ended = started if ended is None else max(started, ended)
    reason = meta.get("end_reason")
    closed = meta.get("closed_by_restart")
    return {
        "sid": sid,
        "started_at": round(started, 3),
        "ended_at": round(ended, 3),
        "started_approx": meta.get("started_exact") is False,
        "ended_late": meta.get("end_detected_late") is True,
        "end_reason": reason if reason in END_REASONS else None,
        "truncated": meta.get("truncated") is True,
        "fills": _count(meta.get("fills")),
        "trades": _count(meta.get("trades")),
        "records": _count(meta.get("records")),
        "labels": _labels(meta.get("strategy_labels")),
        "open_at_end": _open_at_end(closed),
        "open_at_end_total": len(closed) if isinstance(closed, list) else 0,
    }


def segments_of(meta: Any) -> dict[str, dict[str, Any]]:
    """
    The `(strategy id, deployment)` segments a finished session used, from its per-strategy summary (the
    live segment list is not kept in a finished session). `rows_from_records` uses them for a closed
    position stored before D51 (no `dep`): the deployment is named only when one deployment used that id.
    """
    block = meta.get("strategy_pnl") if isinstance(meta, Mapping) else None
    rows = block.get("strategies") if isinstance(block, Mapping) else None
    out: dict[str, dict[str, Any]] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        key, sid = _text(row.get("key"), 140), _text(row.get("strategy_id"), 64)
        if key is not None and sid is not None and len(out) < 200:
            out[key] = {"sid": sid, "dep": _text(row.get("deployment_id"), 64)}
    return out


def clean_row(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """
    A position-history row as `rows_from_records` built it, each field checked; None without an id and a
    close time. For a well-formed stored record the answer equals the row exactly.
    """
    row_id, position_id = _text(row.get("id"), 400), _text(row.get("position_id"), 200)
    closed = _time(row.get("ts_closed"))
    if row_id is None or position_id is None or closed is None:
        return None
    side = row.get("side")
    opened, duration = _time(row.get("ts_opened")), _time(row.get("duration_s"))
    cleaned = {
        "id": row_id,
        "position_id": position_id,
        "instrument_id": _text(row.get("instrument_id"), 64),
        "strategy_id": _text(row.get("strategy_id"), 64),
        "deployment_id": _text(row.get("deployment_id"), 64),
        "side": side if side in ("LONG", "SHORT") else None,
        "quantity": _decimal_text(row.get("quantity")),
        "avg_px_open": _decimal_text(row.get("avg_px_open")),
        "avg_px_close": _decimal_text(row.get("avg_px_close")),
        "ts_opened": opened,
        "ts_closed": closed,
        "duration_s": duration,
        "realized_pnl": _money(row.get("realized_pnl")),
        "fees": _money(row.get("fees")),
        "return_pct": _decimal_text(row.get("return_pct")),
        "exit_reason": _text(row.get("exit_reason"), 120),
    }
    return {k: cleaned[k] for k in ROW_KEYS}


def clean_fill(rec: Mapping[str, Any]) -> dict[str, Any] | None:
    """
    One stored fill record as a row: only what the journal stored (no order type, no limit price, no
    cumulative quantity, no status: they are not in the record). None without a time and an id.
    """
    ts, eid = _time(rec.get("ts")), _text(rec.get("eid"), 400)
    if ts is None or eid is None:
        return None
    side = rec.get("side")
    cleaned = {
        "id": eid,
        "ts": ts,
        "instrument_id": _text(rec.get("instrument_id"), 64),
        "side": side if side in ("BUY", "SELL") else None,
        "qty": _decimal_text(rec.get("qty")),
        "px": _decimal_text(rec.get("px")),
        "fee": _money(rec.get("fee")),
        "strategy_id": _text(rec.get("strategy_id"), 64),
        "order_id": _text(rec.get("order_id"), 200),
        "trade_id": _text(rec.get("trade_id"), 200),
        "position_id": _text(rec.get("position_id"), 200),
    }
    return {k: cleaned[k] for k in FILL_KEYS}


# --------------------------------------------------------------------------- one session's rows


_TEXT_KEYS = ("k", "event", "side", "instrument_id", "position_id", "strategy_id")


def record_types_ok(rec: Mapping[str, Any]) -> bool:
    """
    Whether the fields the row builder reads as text are text (Patch D57 review): a record that holds a
    list or an object there would raise inside `rows_from_records` and fail the whole session, so it is
    left out and counted instead.
    """
    return all(rec.get(key) is None or isinstance(rec.get(key), str) for key in _TEXT_KEYS)


def failed_session(unreadable: int = 0) -> dict[str, Any]:
    """
    What a session whose rows could not be built gives: nothing to list, counted as skipped by the page.
    """
    empty: dict[str, Any] = {"rows_total": 0, "rows": []}
    return {
        "positions": dict(empty),
        "fills": dict(empty),
        "skipped": unreadable,
        "available": False,
        "failed": True,
        "read_cut": False,
    }


def build_session(
    segments: Mapping[str, Any], records: list[dict[str, Any]], unreadable: int = 0
) -> dict[str, Any]:
    """
    What a stored session gives the two blocks, built once and cached: the closed positions (newest
    first, the newest `SESSION_ROWS`) and the fills (the same), how many each really has, and how many
    stored records could not be used (`skipped`: lines that did not read, and closes or fills that could
    not become a row). `records` are the readable records of the session, oldest first.
    """
    closes = len(
        {
            r["eid"]
            for r in records
            if r.get("k") == "position"
            and r.get("event") == "PositionClosed"
            and isinstance(r.get("eid"), str)
        }
    )
    built = rows_from_records([dict(r) for r in records], {}, resolve_label, dict(segments))
    rows = [c for c in (clean_row(r) for r in built) if c is not None]
    rows.sort(key=lambda r: (r["ts_closed"], r["id"]))
    seen: set[str] = set()
    fills: list[dict[str, Any]] = []
    fill_records = 0
    for rec in records:
        if rec.get("k") != "fill":
            continue
        eid = rec.get("eid")
        if isinstance(eid, str):
            if eid in seen:
                continue
            seen.add(eid)
        fill_records += 1
        cleaned = clean_fill(rec)
        if cleaned is not None:
            fills.append(cleaned)
    return {
        "positions": {
            "rows_total": len(rows),
            "rows": list(reversed(rows))[:SESSION_ROWS],
        },
        "fills": {
            "rows_total": len(fills),
            "rows": list(reversed(fills))[:SESSION_ROWS],
        },
        "skipped": unreadable + (closes - len(rows)) + (fill_records - len(fills)),
        "available": bool(records),
        "failed": False,
    }


class EarlierCache:
    """
    The most recently read sessions, newest use last, at most `size`. A finished session never changes,
    so an entry is valid while the summary it was built for is the same (`stamp`): a session stored
    again (a rollback finished it later) is read again.
    """

    def __init__(self, size: int = CACHE_SESSIONS) -> None:
        self.size = size
        self._items: OrderedDict[str, tuple[tuple[Any, ...], dict[str, Any]]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._items)

    @staticmethod
    def stamp(summary: Mapping[str, Any]) -> tuple[Any, ...]:
        return (
            summary["ended_at"],
            summary["records"],
            summary["fills"],
            summary["trades"],
            summary["truncated"],
        )

    def get(self, summary: Mapping[str, Any]) -> dict[str, Any] | None:
        item = self._items.get(summary["sid"])
        if item is None or item[0] != self.stamp(summary):
            return None
        self._items.move_to_end(summary["sid"])
        return item[1]

    def put(self, summary: Mapping[str, Any], built: dict[str, Any]) -> None:
        self._items[summary["sid"]] = (self.stamp(summary), built)
        self._items.move_to_end(summary["sid"])
        while len(self._items) > self.size:
            self._items.popitem(last=False)

    def clear(self) -> None:
        self._items.clear()


# --------------------------------------------------------------------------- totals


def grand_totals(
    entries: Iterable[Mapping[str, Any]],
    live_session: str | None,
    stored: Iterable[str] | None = None,
) -> dict[str, Any]:
    """
    The totals of all earlier paper sessions (every ledger run except those of the live session), the
    same `totals_of` the Strategy ledger uses, so the figures are the ledger's and the stored session
    summaries' (the runs of a session add up to its summary). With `stored` (the sessions whose details
    are still stored) it also says how much of that belongs to sessions whose details are gone
    (`unlisted_*`, they cannot be listed row by row) and how many stored sessions have no run at all
    (`without_figures`, sessions recorded before per-strategy figures).
    """
    mine = [e for e in entries if e["session"] != live_session]
    out = totals_of(mine)
    out["sessions"] = len({e["session"] for e in mine})
    # positions the sessions still held when they ended: their realized part (the fee of the opening fill,
    # partial closes) is in `realized` but they are not closed trades (Patch D57 review, B1)
    out["open_at_end"] = sum(e["open_positions"] for e in mine)
    if stored is not None:
        keep = set(stored)
        gone = [e for e in mine if e["session"] not in keep]
        out["unlisted_runs"] = len(gone)
        out["unlisted_trades"] = sum(e["trades"] for e in gone)
        out["without_figures"] = len(keep - {e["session"] for e in mine})
    return out
