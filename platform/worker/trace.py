"""
Patch 2.9: block trace of a backtest (worker only, never part of the strategy code).

What it records
---------------
For a COMPILED strategy the value of every block output on every evaluated bar (the locals
`o<index>_<port>` of the generated `_evaluate` / `_process`, see the compiler's module docstring) plus
the decisions of the action blocks on that bar: which entries / exits / partial closes / reversals /
cancels / resting orders fired, and which entries were skipped and why (`_skip` reasons, or the guard
that silently returned). Two things are kept:

* **Block snapshots (always on when the job carries a `trace` option).** A ring buffer holds the last
  `snapshot_bars + 1` rows; at the first fill of every order the ring is frozen into a snapshot tied to
  that order's id (the API joins snapshots to trades through the order ids of the positions report).
* **Full trace (optional, `full`).** Every row, up to `cap_rows` rows and a byte budget; the document
  says `truncated` when either was hit.

How it hooks in, and why nothing in the generated code changes
---------------------------------------------------------------
The recorder reads the strategy's frame at the end of `_evaluate` through `sys.monitoring` (PEP 669,
Python 3.12+; a per-code-object `PY_RETURN` event, so no other code is slowed down) and wraps a few
methods on the INSTANCE (`_enter`, `_skip`, ... and `on_order_filled`). The compiled module, its hash,
the live node and every golden snapshot are untouched; with no `trace` option nothing is installed and
a run is exactly what it was.

Row format: `[t, v0, v1, ...]`, `t` = close time of the bar in unix seconds, the values in the order of
`columns` (names like `o3_value`; the API maps them to node ids). A value is a number, a bool, a list of
those (the direction bias pair) or `None` (not ready). Floats are kept to 10 significant digits.
Columns whose value is not a plain number / bool (the Bars block outputs a bar object) are left out.
"""

from __future__ import annotations

import json
import math
import re
import sys
from collections import deque
from decimal import Decimal
from typing import Any

TOOL_NAME = "platform-trace"
TOOL_IDS = (4, 3)  # sys.monitoring tool ids not reserved for debugger / coverage / profiler
LOCAL_RE = re.compile(r"^o(\d+)_([A-Za-z0-9_]+)$")
TRACE_VERSION = 1

DEFAULT_SNAPSHOT_BARS = 5
MAX_SNAPSHOT_BARS = 50
DEFAULT_CAP_ROWS = 200_000
MAX_CAP_ROWS = 500_000
SNAPSHOT_BYTES_BUDGET = 12 * 1024 * 1024
FULL_BYTES_BUDGET = 12 * 1024 * 1024
MAX_SNAPSHOTS = 20_000
MAX_EVENTS_PER_BAR = 12
DOC_BYTES_LIMIT = 28 * 1024 * 1024  # the whole trace file; the worker reads at most 32 MB
BAR_OBJECT_RE = re.compile(r"^o\d+_bar(_\d+)?$")  # a Bars block outputs a bar object
TF_METHOD_RE = re.compile(r"^_process_tf\d+$")
_MISSING = object()
_NS = 1_000_000_000

# methods wrapped on the strategy instance, and the event name they produce
_ACTION_METHODS = {
    "_enter": "enter",
    "_start_exit": "exit",
    "_partial_close": "partial_close",
    "_reverse": "reverse",
    "_cancel_orders": "cancel_orders",
    "_place_rest": "place_rest",
}


def normalize(raw: Any) -> dict[str, Any] | None:
    """
    Clean the job's `trace` option: None (no tracing) or {snapshot_bars, full, cap_rows}.
    """
    if not isinstance(raw, dict):
        return None
    try:
        bars = int(raw.get("snapshot_bars", DEFAULT_SNAPSHOT_BARS))
        cap = int(raw.get("cap_rows", DEFAULT_CAP_ROWS))
    except (TypeError, ValueError):
        return None
    return {
        "snapshot_bars": max(0, min(bars, MAX_SNAPSHOT_BARS)),
        "full": bool(raw.get("full", False)),
        "cap_rows": max(1, min(cap, MAX_CAP_ROWS)),
    }


def _cell(value: Any) -> Any:
    """
    A JSON-safe plain value, or `_MISSING` if the value is not a number / bool / list of them.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, (float, Decimal)):
        f = float(value)
        if not math.isfinite(f):
            return None
        return float(f"{f:.10g}")
    if isinstance(value, (tuple, list)) and len(value) <= 8:
        out = [_cell(v) for v in value]
        return _MISSING if any(v is _MISSING for v in out) else out
    return _MISSING


def _size(obj: Any) -> int:
    return len(json.dumps(obj, separators=(",", ":")))


class TraceRecorder:
    """
    Records rows, action decisions and block snapshots of one strategy instance.
    """

    def __init__(
        self,
        strategy: Any,
        *,
        snapshot_bars: int = DEFAULT_SNAPSHOT_BARS,
        full: bool = False,
        cap_rows: int = DEFAULT_CAP_ROWS,
    ) -> None:
        self.strategy = strategy
        self.snapshot_bars = snapshot_bars
        self.full = full
        self.cap_rows = cap_rows
        cls = type(strategy)
        fn = getattr(cls, "_evaluate", None) or getattr(cls, "_process", None)
        self.code = getattr(fn, "__code__", None)
        self.names: list[str] = []
        if self.code is not None:
            # every output local of the evaluation function, in node order (the order of assignment
            # in the source is topological, co_varnames lists them in first-use order)
            found = [
                (int(m.group(1)), n) for n in self.code.co_varnames if (m := LOCAL_RE.match(n))
            ]
            self.names = [n for _, n in found]
        # Multi-timeframe graphs: blocks of the slower timeframes are computed in `_process_tf<n>`,
        # whose locals are read when those functions return and carried into the trigger rows.
        self.tf_codes: list[Any] = []
        for attr in dir(cls):
            if TF_METHOD_RE.match(attr):
                tf = getattr(getattr(cls, attr), "__code__", None)
                if tf is not None:
                    self.tf_codes.append(tf)
        self.tf_names: set[str] = set()
        if self.tf_codes and self.names:
            have = set(self.names)
            extra = []
            for tf in self.tf_codes:
                for n in tf.co_varnames:
                    m = LOCAL_RE.match(n)
                    if m and n not in have:
                        extra.append((int(m.group(1)), n))
            self.tf_names = {n for _, n in extra}
            merged = [(int(LOCAL_RE.match(n).group(1)), n) for n in self.names] + extra  # type: ignore[union-attr]
            merged.sort(key=lambda t: t[0])  # stable: keeps the order inside one node
            seen_names: set[str] = set()
            self.names = []
            for _, n in merged:
                if n not in seen_names:
                    seen_names.add(n)
                    self.names.append(n)
        self.held: dict[str, Any] = {}  # last value of the tf-only blocks
        self.keep: list[int] | None = None  # indices into self.names that hold plain values
        self.columns: list[str] = []
        self.ring: deque[tuple[list[Any], list[Any]]] = deque(maxlen=snapshot_bars + 1)
        self.pending: list[dict[str, Any]] = []  # events since the last recorded row
        self.rows_seen = 0
        self.in_eval = False
        self.snapshots: list[dict[str, Any]] = []
        self.snap_by_order: dict[str, dict[str, Any]] = {}
        self.snap_bytes = 0
        self.snap_dropped = 0
        self.filled: set[str] = set()  # every order that had a fill event (kept or dropped)
        self.warmup_rows = 0  # evaluations of the warm-up history (trade=False): never rows
        self.full_rows: list[list[Any]] = []
        self.full_events: list[list[Any]] = []
        self.full_bytes = 0
        self.full_truncated = False
        self.errors = 0
        self._tool: int | None = None
        self._patched: list[str] = []
        self.active = False

    # ---- lifecycle --------------------------------------------------------------------------
    def install(self) -> bool:
        """
        Hook the strategy instance and the evaluation function. False when it cannot be traced
        (custom code without block locals, no sys.monitoring): the run then goes on untraced.
        """
        mon = getattr(sys, "monitoring", None)
        if mon is None or self.code is None or not self.names:
            return False
        tool = None
        for candidate in TOOL_IDS:
            if mon.get_tool(candidate) is None:
                mon.use_tool_id(candidate, TOOL_NAME)
                tool = candidate
                break
        if tool is None:
            return False
        self._tool = tool
        ev = mon.events
        mon.register_callback(tool, ev.PY_START, self._on_start)
        mon.register_callback(tool, ev.PY_RETURN, self._on_return)
        mon.set_local_events(tool, self.code, ev.PY_START | ev.PY_RETURN)
        for tf in self.tf_codes:
            mon.set_local_events(tool, tf, ev.PY_RETURN)
        self._wrap_methods()
        self.active = True
        return True

    def uninstall(self) -> None:
        mon = getattr(sys, "monitoring", None)
        if mon is not None and self._tool is not None:
            ev = mon.events
            try:
                mon.set_local_events(self._tool, self.code, 0)
                for tf in self.tf_codes:
                    mon.set_local_events(self._tool, tf, 0)
                mon.register_callback(self._tool, ev.PY_START, None)
                mon.register_callback(self._tool, ev.PY_RETURN, None)
            finally:
                mon.free_tool_id(self._tool)
            self._tool = None
        for name in self._patched:
            self.strategy.__dict__.pop(name, None)
        self._patched.clear()
        self.active = False

    # ---- instance wrappers ------------------------------------------------------------------
    def _wrap_methods(self) -> None:
        s = self.strategy
        for name, kind in _ACTION_METHODS.items():
            original = getattr(s, name, None)
            if original is not None and callable(original):
                self._wrap(name, self._action_wrapper(original, kind))
        original = getattr(s, "_skip", None)
        if original is not None and callable(original):
            self._wrap("_skip", self._skip_wrapper(original))
        original = getattr(s, "on_order_filled", None)
        if original is not None and callable(original):
            self._wrap("on_order_filled", self._fill_wrapper(original))

    def _wrap(self, name: str, wrapper: Any) -> None:
        setattr(self.strategy, name, wrapper)
        self._patched.append(name)

    def _event(self, event: dict[str, Any]) -> None:
        if len(self.pending) < MAX_EVENTS_PER_BAR:
            if not self.in_eval:
                event["off_bar"] = True
            self.pending.append(event)

    def _action_wrapper(self, original: Any, kind: str) -> Any:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            event: dict[str, Any] | None = None
            marker = 0
            before: tuple[Any, str] = (None, "")
            try:
                s = self.strategy
                event = {"k": kind, **_describe(kind, args)}
                if kind in ("enter", "place_rest"):
                    event["why_not"] = self._guard_reason(kind, args)
                    before = (getattr(s, "_entry_ts", None), repr(getattr(s, "_rest", None)))
                self._event(event)
                marker = len(self.pending)
            except Exception:
                self.errors += 1
            result = original(*args, **kwargs)
            try:
                if event is not None and kind in ("enter", "place_rest"):
                    self._settle(event, marker, before)
            except Exception:
                self.errors += 1
            return result

        return wrapper

    def _skip_wrapper(self, original: Any) -> Any:
        def wrapper(reason: Any, detail: Any = "", *args: Any, **kwargs: Any) -> Any:
            try:
                self._event({"k": "skip", "reason": str(reason)[:60], "detail": str(detail)[:200]})
            except Exception:
                self.errors += 1
            return original(reason, detail, *args, **kwargs)

        return wrapper

    def _fill_wrapper(self, original: Any) -> Any:
        def wrapper(event: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                self._on_fill(event)
            except Exception:
                self.errors += 1
            return original(event, *args, **kwargs)

        return wrapper

    # ---- decisions --------------------------------------------------------------------------
    def _guard_reason(self, kind: str, args: tuple[Any, ...]) -> str | None:
        """
        The guard that would silently refuse this entry (best effort, read from the strategy state
        BEFORE the call; replaced by the `_skip` reason when the code reports one).
        """
        s = self.strategy
        if getattr(s, "_cooldown_left", 0) > 0:
            return "cooldown"
        if getattr(s, "_exit_reason", None) is not None:
            return "exit in progress"
        pending_reduce = getattr(s, "_pending_reduce", None)
        if callable(pending_reduce) and pending_reduce() > 0:
            return "exit orders pending"
        if getattr(s, "_entry_ts", None) is not None and s._entry_ts == getattr(s, "_last_ts", -1):
            return "one entry per bar"
        if kind == "enter" and len(args) >= 4:
            side, allow_add = str(args[0]).upper(), bool(args[3])
            net = getattr(s, "_net_qty", None)
            if callable(net) and not allow_add:
                held = float(net())
                if (held > 0 and "BUY" in side) or (held < 0 and "SELL" in side):
                    return "already in the position (Allow add is off)"
        return None

    def _settle(self, event: dict[str, Any], marker: int, before: tuple[Any, str]) -> None:
        """
        After an entry call: submitted, or skipped (with the reason `_skip` gave, else the guard).
        """
        s = self.strategy
        if event["k"] == "place_rest":
            rest = getattr(s, "_rest", None)
            placed = bool(rest) and repr(rest) != before[1]
        else:
            now = getattr(s, "_entry_ts", None)
            placed = now is not None and now == getattr(s, "_last_ts", None) and now != before[0]
        skips = [e for e in self.pending[marker:] if e.get("k") == "skip"]
        why = event.pop("why_not", None)
        if skips:
            event["result"] = "skipped"
            event["reason"] = skips[0]["reason"]
            event["detail"] = skips[0]["detail"]
        elif placed:
            event["result"] = "submitted"
        else:
            event["result"] = "not_submitted"
            if why:
                event["reason"] = why

    # ---- rows -------------------------------------------------------------------------------
    def _on_start(self, code: Any, offset: int) -> Any:
        # (an evaluation that raises leaves this set; it crashes the run anyway, and the next
        # return resets it)
        self.in_eval = True

    def _on_return(self, code: Any, offset: int, retval: Any) -> Any:
        try:
            if code is self.code:
                self.in_eval = False
                self._record(sys._getframe(1))
            else:
                self._hold(sys._getframe(1))
        except Exception:
            self.errors += 1

    def _hold(self, frame: Any) -> None:
        """
        A slower timeframe's function returned: keep its blocks' values for the trigger rows.
        """
        loc = frame.f_locals
        for name in self.tf_names:
            v = loc.get(name, _MISSING)
            if v is not _MISSING:
                self.held[name] = v

    def _row_from(self, frame: Any) -> list[Any] | None:
        loc = frame.f_locals
        bar = loc.get("bar")
        if bar is None:
            return None
        seen = False
        values: list[Any] = []
        for name in self.names:
            v = loc.get(name, _MISSING)
            if v is _MISSING:
                values.append(self.held.get(name) if name in self.tf_names else None)
            else:
                seen = True
                values.append(v)
        if not seen:
            return None  # the function returned before the graph was evaluated (duplicate bar)
        if self.keep is None:
            keep = []
            for i, v in enumerate(values):
                if _cell(v) is not _MISSING and not BAR_OBJECT_RE.match(self.names[i]):
                    keep.append(i)
            self.keep = keep
            self.columns = [self.names[i] for i in keep]
        row: list[Any] = [int(bar.ts_event) // _NS]
        for i in self.keep:
            c = _cell(values[i])
            row.append(None if c is _MISSING else c)
        return row

    def _record(self, frame: Any) -> None:
        if frame.f_locals.get("trade") is False:
            # the warm-up history before the period (native klines, historical bars): the blocks are
            # fed but this is not a bar of the run, so it is no row, no ring entry and no count
            self.warmup_rows += 1
            return
        row = self._row_from(frame)
        events = self.pending
        self.pending = []
        if row is None:
            self.pending = events  # keep them for the next recorded row
            return
        self.rows_seen += 1
        self.ring.append((row, events))
        if self.full and not self.full_truncated:
            cost = _size(row) + 1 + (_size(events) + 8 if events else 0)
            if len(self.full_rows) >= self.cap_rows or self.full_bytes + cost > FULL_BYTES_BUDGET:
                self.full_truncated = True
            else:
                if events:
                    self.full_events.append([len(self.full_rows), events])
                self.full_rows.append(row)
                self.full_bytes += cost

    # ---- fills ------------------------------------------------------------------------------
    def _current_row(self) -> tuple[list[Any], list[Any]] | None:
        """
        The ring entries up to now; if a fill arrives while the bar is still being evaluated its
        row is built from the live frame.
        """
        if not self.in_eval:
            return None
        frame = sys._getframe(1)
        for _ in range(12):
            if frame is None:
                return None
            if frame.f_code is self.code:
                row = self._row_from(frame)
                return (row, list(self.pending)) if row is not None else None
            frame = frame.f_back
        return None

    def _on_fill(self, event: Any) -> None:
        cid = str(event.client_order_id)
        first = cid not in self.filled
        self.filled.add(cid)
        if not first and cid not in self.snap_by_order:
            return  # a later fill of an order whose snapshot was dropped
        known = self.snap_by_order.get(cid)
        if known is not None:
            known["fills"] += 1
            return
        if len(self.snapshots) >= MAX_SNAPSHOTS or self.snap_bytes >= SNAPSHOT_BYTES_BUDGET:
            self._drop(cid)
            return
        entries = list(self.ring)
        live = self._current_row()
        if live is not None and live[0] is not None:
            entries.append(live)
            entries = entries[-(self.snapshot_bars + 1) :]
        s = self.strategy
        reason = None
        lv = getattr(s, "_lv", None)
        if isinstance(lv, dict) and cid in lv:
            reason = f"level: {lv[cid][2]}"
        elif getattr(s, "_exit_reason", None):
            reason = f"exit: {s._exit_reason}"
        snap: dict[str, Any] = {
            "order_id": cid,
            "ts": int(event.ts_event) // _NS,
            "side": str(event.order_side).upper().split(".")[-1],
            "qty": float(event.last_qty),
            "px": float(event.last_px),
            "reason": reason,
            "fills": 1,
            # False for a resting / level order: it filled during the bar AFTER the last row
            "fill_bar_in_rows": bool(entries) and entries[-1][0][0] == int(event.ts_event) // _NS,
            "rows": [r for r, _ in entries],
        }
        ev = [[i, e] for i, (_, e) in enumerate(entries) if e]
        if ev:
            snap["ev"] = ev
        if self.pending and live is None:
            snap["after_last_bar"] = list(self.pending)  # events since the last bar (timers)
        cost = _size(snap)
        if self.snap_bytes + cost > SNAPSHOT_BYTES_BUDGET:
            self._drop(cid)
            return
        self.snap_bytes += cost
        self.snapshots.append(snap)
        self.snap_by_order[cid] = snap

    def _drop(self, cid: str) -> None:
        self.snap_dropped += 1

    # ---- result -----------------------------------------------------------------------------
    def _close_unseen(self, links: list[dict[str, Any]]) -> None:
        """
        The order that closes the position when the backtest ends is filled after the strategy has
        stopped (it gets no fill event): give it a snapshot of the last bars. Only an exit order that
        never had a fill event AND that closed at or after the last recorded bar qualifies.
        """
        if not self.ring:
            return
        entries = list(self.ring)
        last_t = entries[-1][0][0]
        for link in links:
            oid = link.get("exit_order_id")
            if not isinstance(oid, str) or oid in self.filled or oid in self.snap_by_order:
                continue
            closed = link.get("exit_time_s")
            if not isinstance(closed, (int, float)) or closed < last_t:
                continue
            if len(self.snapshots) >= MAX_SNAPSHOTS or self.snap_bytes >= SNAPSHOT_BYTES_BUDGET:
                break
            snap: dict[str, Any] = {
                "order_id": oid,
                "ts": last_t,
                "side": None,
                "qty": None,
                "px": None,
                "reason": "position closed when the backtest ended",
                "fills": 0,
                "fill_bar_in_rows": False,
                "rows": [r for r, _ in entries],
            }
            ev = [[i, e] for i, (_, e) in enumerate(entries) if e]
            if ev:
                snap["ev"] = ev
            self.snap_bytes += _size(snap)
            self.snapshots.append(snap)
            self.snap_by_order[oid] = snap

    def finish(self, links: list[dict[str, Any]]) -> dict[str, Any]:
        """
        The trace document (stored next to the result, never inside it).
        """
        self._close_unseen(links)
        doc: dict[str, Any] = {
            "version": TRACE_VERSION,
            "snapshot_bars": self.snapshot_bars,
            "columns": self.columns,
            "bars_evaluated": self.rows_seen,
            "warmup_rows": self.warmup_rows,
            "time": "unix seconds, close time of the bar",
            "snapshots": self.snapshots,
            "snapshots_dropped": self.snap_dropped,
            "links": links,
            "recorder_errors": self.errors,
        }
        if self.full:
            doc["full"] = {
                "rows": self.full_rows,
                "events": self.full_events,
                "truncated": self.full_truncated,
                "cap_rows": self.cap_rows,
                "bars_evaluated": self.rows_seen,
                "warmup_rows": self.warmup_rows,
            }
        self._fit(doc)
        return doc

    def _fit(self, doc: dict[str, Any]) -> None:
        """
        Keep the whole file under `DOC_BYTES_LIMIT` (links and end-of-run snapshots are not counted
        while recording): drop the full trace first, then the latest snapshots.
        """
        if _size(doc) <= DOC_BYTES_LIMIT:
            return
        full = doc.get("full")
        if full is not None:
            full["rows"], full["events"] = [], []
            full["truncated"] = True
            full["reason"] = "the trace file would have been too large"
        snaps = doc["snapshots"]
        while snaps and _size(doc) > DOC_BYTES_LIMIT:
            cut = max(1, len(snaps) // 10)
            del snaps[-cut:]
            doc["snapshots_dropped"] += cut


def _f(value: Any) -> float | None:
    c = _cell(float(value))
    return None if c is _MISSING else c


def _describe(kind: str, args: tuple[Any, ...]) -> dict[str, Any]:
    """
    The readable arguments of an action call (positions as in the generated helpers).
    """
    try:
        if kind == "enter":
            return {
                "side": str(args[0]).upper().split(".")[-1],
                "close_opposite": bool(args[2]),
                "allow_add": bool(args[3]),
                "price": _f(args[4]),
            }
        if kind == "exit":
            return {"reason": str(args[0])[:80], "price": _f(args[1])}
        if kind == "partial_close":
            return {"percent": _f(args[0]), "price": _f(args[3])}
        if kind == "reverse":
            return {"price": _f(args[-1])}
        if kind == "cancel_orders":
            return {"reason": str(args[0])[:80]} if args else {}
        if kind == "place_rest":
            return {
                "type": str(args[0]),
                "side": str(args[1]).upper().split(".")[-1],
                "price": _f(args[5]),
            }
    except (IndexError, TypeError, ValueError):
        pass
    return {}
