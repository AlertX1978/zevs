"""
Patch 2.4b "Conditions & state blocks": 10 more blocks for conditions and memory. Unlike the indicators
of Patch 2.4a nothing here is a NautilusTrader indicator: every block is a few lines of plain Python
over the already evaluated inputs, emitted by `update_lines` into `_process` (so a backtest and a live
node run the same code), with a small bounded history or state attribute per block.

This module is self-contained so the registry, graph and codegen hunks stay one-liners:

* `build_nodes`     the `NodeSpec`s appended to the palette by `registry.py`
* `TYPES`           the node types
* `WARMUP_INPUTS`   node type -> bars of input the block needs (the WARMUP_BARS estimate)
* `semantic_issues` cross-parameter rules (between: low <= high)
* `init_lines` / `update_lines`   the code templates used by `codegen.py`

Common rules
------------
* A bool input that is `None` ("not ready", e.g. an indicator that is still warming up) never counts as
  True. What the output is then is stated per block below; the gates and the state blocks never output
  None, the window and range blocks do.
* The history of a window block holds the last N (or N + 1) input values and nothing else (a plain list
  trimmed every bar). N is a whole-number parameter, 1..500, and may be a `$name` of a constant or an
  input variable (fixed when the strategy starts).
* State (latch, bars since, counter, once per day, the histories) lives in the strategy object. The
  histories of the window blocks are NOT persisted: a restart (or a redeploy) starts them empty and a
  live strategy rebuilds them from its warm-up bars. The four STATE blocks (counter, latch, bars since
  and once per DAY) are persisted per deployment by the trusted node (Patch D7, see `persist_methods`):
  the generated module only exposes `export_state()` / `import_state()` (primitive values, strictly
  validated) and does no I/O. A restart of the SAME deployment restores them and the warm-up bars that
  are newer than the stored bar timestamp update them (older ones are not counted twice); a different
  graph, compile or deployment starts fresh. A backtest never restores anything. Without a restore
  (first start, redeploy, stale or invalid state) the old rule holds: they rebuild only from the
  warm-up bars (none for second candles) and can differ from a longer backtest, like OBV in 2.4a.
  A backtest and a live node run the same generated code, so they give the same outputs for the same
  bar sequence from the same start bar.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

MAX_BARS = 500  # the largest N of any window block
NS_PER_DAY = 86_400_000_000_000
BOUND = 1e12  # |low|, |high| limit of the range blocks


@dataclass(frozen=True)
class _Param:
    name: str
    type: str  # int | float | enum
    default: Any
    min: float | None = None
    max: float | None = None
    label: str = ""
    choices: tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class _Port:
    name: str
    type: str
    label: str
    required: bool = True


@dataclass(frozen=True)
class _Block:
    type: str
    category: str
    label: str
    description: str
    params: tuple[_Param, ...]
    inputs: tuple[_Port, ...]
    outputs: tuple[_Port, ...]


_SERIES_IN = _Port("input", "series", "Input")
_BOOL_OUT = (_Port("out", "bool", "Signal"),)


def _bars(default: int, label: str = "Bars") -> _Param:
    return _Param(
        "bars",
        "int",
        default,
        1,
        MAX_BARS,
        label,
        description=f"Number of bars, 1 to {MAX_BARS}.",
    )


_BETWEEN_TEXT = (
    "Bounds are fixed numbers (or a `$name` of a constant / input variable) in the units of the "
    "input; low must be <= high."
)

_BLOCKS: tuple[_Block, ...] = (
    _Block(
        "between",
        "condition",
        "Between",
        "True while low <= input <= high (both bounds INCLUSIVE). No value while the input has no "
        "value. " + _BETWEEN_TEXT,
        (
            _Param("low", "float", 30.0, -BOUND, BOUND, "Low"),
            _Param("high", "float", 70.0, -BOUND, BOUND, "High"),
        ),
        (_SERIES_IN,),
        _BOOL_OUT,
    ),
    _Block(
        "outside",
        "condition",
        "Outside",
        "True while input < low or input > high (the exact opposite of Between: a value ON a "
        "bound is NOT outside). No value while the input has no value. " + _BETWEEN_TEXT,
        (
            _Param("low", "float", 30.0, -BOUND, BOUND, "Low"),
            _Param("high", "float", 70.0, -BOUND, BOUND, "High"),
        ),
        (_SERIES_IN,),
        _BOOL_OUT,
    ),
    _Block(
        "rising",
        "condition",
        "Rising",
        "True when the input rose on each of the last N bars: x > x[1] > x[2] > ... > x[N] "
        "(N strict steps over N + 1 values; an equal value, a flat step, breaks it). No value "
        "until N + 1 values exist or while any of them has no value.",
        (_bars(3),),
        (_SERIES_IN,),
        _BOOL_OUT,
    ),
    _Block(
        "falling",
        "condition",
        "Falling",
        "True when the input fell on each of the last N bars: x < x[1] < x[2] < ... < x[N] "
        "(N strict steps over N + 1 values; an equal value, a flat step, breaks it). No value "
        "until N + 1 values exist or while any of them has no value.",
        (_bars(3),),
        (_SERIES_IN,),
        _BOOL_OUT,
    ),
    _Block(
        "changed_pct",
        "condition",
        "Changed by %",
        "True when the input changed by at least X percent over the last N bars, change = "
        "(x - x[N]) / |x[N]| * 100. Direction up: change >= X; down: change <= -X; either: "
        "|change| >= X. The base x[N] being 0 gives no value (never a crash); a negative base "
        "is measured against its absolute value. No value until N + 1 values exist or while "
        "x or x[N] has no value.",
        (
            _Param(
                "percent",
                "float",
                1.0,
                0.001,
                100000.0,
                "Percent (X)",
                description="Percent value: 2 means 2 %.",
            ),
            _bars(10),
            _Param(
                "direction",
                "enum",
                "up",
                label="Direction",
                choices=("up", "down", "either"),
                description="up: rose by X % or more; down: fell by X % or more; "
                "either: moved by X % or more in any direction.",
            ),
        ),
        (_SERIES_IN,),
        _BOOL_OUT,
    ),
    _Block(
        "true_for",
        "logic",
        "True for N bars",
        "True when the input has been True on each of the last N bars (including this one). "
        "False if any of them was False. No value until N bars exist or while any of them has no "
        "value.",
        (_bars(3),),
        (_Port("a", "bool", "A"),),
        _BOOL_OUT,
    ),
    _Block(
        "latch",
        "logic",
        "Latch",
        "Set / reset memory, starting False. Each bar: Reset true -> False; otherwise Set true "
        "-> True; otherwise the state is kept. RESET WINS when both are true. An input with no "
        "value (e.g. an indicator that is still warming up) counts as not true, so a Reset with no "
        "value keeps the state, exactly like Counter. The output is always a bool. The state is "
        "kept across a restart of the same deployment (see Patch D7); a fresh start, a redeploy or "
        "a stale state starts False, and a live start rebuilds it only from the warm-up bars (none "
        "for second candles), so it can differ from a longer backtest.",
        (),
        (_Port("set", "bool", "Set"), _Port("reset", "bool", "Reset")),
        _BOOL_OUT,
    ),
    _Block(
        "bars_since",
        "logic",
        "Bars since",
        "Number of bars since the input was last True: 0 on the bar where it is True, then "
        "1, 2, 3 ... No value (never 0) before the first True, and no value on a bar where the "
        "input itself has no value (the count keeps advancing). Kept across a restart of the same "
        "deployment (Patch D7); after a fresh start or redeploy it is rebuilt only from the "
        "warm-up bars (none for second candles) and has no value until the input is True "
        "again, while a longer backtest already has a count.",
        (),
        (_Port("a", "bool", "A"),),
        (_Port("value", "series", "Bars"),),
    ),
    _Block(
        "counter",
        "logic",
        "Counter",
        "Counts the bars on which Event is True, starting at 0. The optional Reset (true) sets "
        "it back to 0 and wins over an Event on the same bar (that event is not counted). "
        "No-value input (also a Reset) counts as False. The output is always a number. "
        "Kept across a restart of the same deployment (Patch D7); after a fresh start or redeploy "
        "it counts from the warm-up bars only (none for second candles), so the count can differ "
        "from a longer backtest. Do not expect backtest parity when comparing it with a fixed "
        "number.",
        (),
        (_Port("event", "bool", "Event"), _Port("reset", "bool", "Reset", required=False)),
        (_Port("value", "series", "Count"),),
    ),
    _Block(
        "once_per",
        "logic",
        "Once per bar / day",
        "A gate on a signal. Per bar: the output equals the input being True (a strategy is "
        "evaluated once per bar, so this is the identity; a no-value input gives False). Per "
        "UTC day: True only on the FIRST bar of the UTC day on which the input is True, False "
        "on every later True bar of that day. The day of a bar is the UTC day of its close "
        "time minus 1 ns (the 00:00 bar of a 1-minute chart closes 00:01 and belongs to the new "
        "day; a bar that closes exactly at 00:00:00 belongs to the day it ended). The gate "
        "'uses up' its day when the input is True, whether or not an order follows: also on warm-up "
        "bars, before the indicators are ready, while an exit is in progress, or when the entry is "
        "blocked by cooldown, max position or the one-entry-per-bar rule. A restart of the same "
        "deployment keeps the day (Patch D7: the stored day must be the current UTC day); a "
        "redeploy re-arms it, so it is not 'at most once per day' across deployments.",
        (
            _Param(
                "per",
                "enum",
                "day",
                label="Per",
                choices=("bar", "day"),
                description="bar: identity; day: first True of each UTC day.",
            ),
        ),
        (_Port("a", "bool", "A"),),
        _BOOL_OUT,
    ),
)

_BY_TYPE: dict[str, _Block] = {b.type: b for b in _BLOCKS}

TYPES: frozenset[str] = frozenset(_BY_TYPE)

# bars of input a block needs before it can give a value (graph._build_info: ready at upstream + n - 1)
WARMUP_INPUTS: dict[str, Callable[[dict[str, Any]], int]] = {
    "rising": lambda p: int(p["bars"]) + 1,
    "falling": lambda p: int(p["bars"]) + 1,
    "changed_pct": lambda p: int(p["bars"]) + 1,
    "true_for": lambda p: int(p["bars"]),
}


def build_nodes(node_spec: Any, param_spec: Any, port_spec: Any) -> tuple[Any, ...]:
    """
    The registry specs of the pack (`registry.py` passes its `NodeSpec`, `ParamSpec`, `PortSpec`).
    Every number parameter accepts a static `$name` (Patch 2.1), like the indicators.
    """

    def params(items: tuple[_Param, ...]) -> tuple[Any, ...]:
        out = []
        for q in items:
            label = q.label or q.name.replace("_", " ").title()
            if q.type == "enum":
                out.append(
                    param_spec(
                        q.name,
                        "enum",
                        label,
                        q.default,
                        choices=q.choices,
                        description=q.description,
                    )
                )
            else:
                out.append(
                    param_spec(
                        q.name,
                        q.type,
                        label,
                        q.default,
                        q.min,
                        q.max,
                        description=q.description,
                        ref="static",
                    )
                )
        return tuple(out)

    return tuple(
        node_spec(
            b.type,
            b.category,
            b.label,
            b.description,
            params=params(b.params),
            inputs=tuple(port_spec(p.name, p.type, p.label, required=p.required) for p in b.inputs),
            outputs=tuple(port_spec(p.name, p.type, p.label) for p in b.outputs),
        )
        for b in _BLOCKS
    )


def semantic_issues(node_type: str, params: dict[str, Any]) -> list[str]:
    """
    Cross-parameter rules (messages only; the caller wraps them in issues).
    """
    if node_type in ("between", "outside"):
        low, high = params.get("low"), params.get("high")
        numbers = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (low, high))
        if numbers and low > high:
            return [f"{node_type}: low must be <= high"]
    return []


# ---- code templates ------------------------------------------------------------------------
Lines = list[tuple[int, str]]  # (indent relative to the method body, text)


def init_lines(ptype: str, index: int, sval: Callable[..., str], nid: str) -> Lines:
    """
    State attributes for `__init__`. A window length read from a `$variable` is passed through `int()`;
    the range rule of `between` is re-checked at runtime when its bounds come from variables.
    """
    s = f"self._c{index}"
    if ptype in ("rising", "falling", "changed_pct", "true_for"):
        return [(0, f"{s}n = {sval(nid, 'bars', True)}"), (0, f"{s}: list = []")]
    if ptype == "latch":
        return [(0, f"{s} = False")]
    if ptype == "counter":
        return [(0, f"{s} = 0")]
    if ptype == "bars_since":
        return [(0, f"{s}: int | None = None")]
    if ptype == "once_per":
        return [(0, f"{s}: int | None = None")]
    return []


def runtime_checks(
    ptype: str, nid: str, sval: Callable[..., str], has_ref: Callable[[str, str], bool]
) -> Lines:
    """
    `low <= high` re-checked when a bound comes from a variable (the combination of input values is
    also checked by the platform before a run, this is the node's own guard).
    """
    if ptype in ("between", "outside") and (has_ref(nid, "low") or has_ref(nid, "high")):
        return [
            (0, f"if not {sval(nid, 'low')} <= {sval(nid, 'high')}:"),
            (1, f"raise ValueError('{ptype}: low must be <= high')"),
        ]
    return []


def update_lines(
    ptype: str,
    index: int,
    input_var: Callable[[str], str],
    params: dict[str, Any],
    sval: Callable[..., str],
    nid: str,
) -> Lines:
    """
    The per-bar evaluation for `_process`. `input_var(port)` is the variable that holds the wired
    input ("None" for an optional input that is not wired). `bar` is the bar being processed.

    A persisted state block (Patch D7) updates only on a bar NEWER than the restored state
    (`self._pst_ts`, 0 without a restore, so always in a backtest); on a warm-up bar the restored
    state has already counted, it holds the restored state and gives the output from it.
    """
    lines = _plain_update_lines(ptype, index, input_var, params, sval, nid)
    if not persistent(ptype, params):
        return lines
    s = f"self._c{index}"
    out, val = f"o{index}_out", f"o{index}_value"
    hold = {
        "latch": f"{out} = {s}",
        "counter": f"{val} = float({s})",
        "bars_since": f"{val} = None if {s} is None else float({s})",
        "once_per": f"{out} = False",
    }[ptype]
    return [
        (0, "if bar.ts_event > self._pst_ts:"),
        *[(ind + 1, text) for ind, text in lines],
        (0, "else:"),
        (1, hold),
        (1, "self._pst_held = True"),
    ]


def _plain_update_lines(
    ptype: str,
    index: int,
    input_var: Callable[[str], str],
    params: dict[str, Any],
    sval: Callable[..., str],
    nid: str,
) -> Lines:
    s = f"self._c{index}"
    out, val = f"o{index}_out", f"o{index}_value"
    w = f"w{index}"
    if ptype in ("between", "outside"):
        x = input_var("input")
        low, high = sval(nid, "low"), sval(nid, "high")
        test = f"{low} <= {x} <= {high}" if ptype == "between" else f"{x} < {low} or {x} > {high}"
        return [(0, f"{out} = None if {x} is None else ({test})")]
    if ptype in ("rising", "falling", "changed_pct"):
        x = input_var("input")
        lines: Lines = [
            (0, f"{s}.append({x})"),
            (0, f"del {s}[:-({s}n + 1)]"),
            (0, f"{w} = {s}"),
            (0, f"{out} = None"),
            (0, f"if len({w}) == {s}n + 1 and None not in {w}:"),
        ]
        if ptype == "changed_pct":
            want = {
                "up": f"change >= {sval(nid, 'percent')}",
                "down": f"change <= -{sval(nid, 'percent')}",
                "either": f"abs(change) >= {sval(nid, 'percent')}",
            }[params["direction"]]
            return [
                *lines[:-1],
                (
                    0,
                    f"if len({w}) == {s}n + 1 and {w}[-1] is not None and {w}[0] not in (None, 0.0):",
                ),
                (1, f"change = ({w}[-1] - {w}[0]) * 100.0 / abs({w}[0])"),
                (1, f"{out} = {want}"),
            ]
        step = ">" if ptype == "rising" else "<"
        return [
            *lines,
            (1, f"{out} = True"),
            (1, f"for k in range({s}n):"),
            (2, f"if not {w}[k + 1] {step} {w}[k]:"),
            (3, f"{out} = False"),
            (3, "break"),
        ]
    if ptype == "true_for":
        a = input_var("a")
        return [
            (0, f"{s}.append({a})"),
            (0, f"del {s}[:-{s}n]"),
            (0, f"{w} = {s}"),
            (0, f"{out} = None"),
            (0, f"if len({w}) == {s}n and None not in {w}:"),
            (1, f"{out} = all({w})"),
        ]
    if ptype == "latch":
        set_, reset = input_var("set"), input_var("reset")
        return [
            (0, f"if {reset} is True:"),  # a Reset with no value keeps the state (like Counter)
            (1, f"{s} = False"),
            (0, f"elif {set_}:"),  # None is falsy: a Set with no value does nothing
            (1, f"{s} = True"),
            (0, f"{out} = {s}"),
        ]
    if ptype == "bars_since":
        a = input_var("a")
        return [
            (0, f"if {s} is not None:"),
            (1, f"{s} += 1"),
            (0, f"if {a} is True:"),
            (1, f"{s} = 0"),
            (0, f"{val} = None if ({s} is None or {a} is None) else float({s})"),
        ]
    if ptype == "counter":
        event, reset = input_var("event"), input_var("reset")
        return [
            (0, f"if {reset} is True:"),
            (1, f"{s} = 0"),
            (0, f"elif {event} is True:"),
            (1, f"{s} += 1"),
            (0, f"{val} = float({s})"),
        ]
    if ptype == "once_per":
        a = input_var("a")
        if params["per"] == "bar":
            return [(0, f"{out} = {a} is True")]
        return [
            (0, f"{out} = False"),
            (0, f"if {a} is True:"),
            (1, f"day = (bar.ts_event - 1) // {NS_PER_DAY}"),
            (1, f"if {s} != day:"),
            (2, f"{s} = day"),
            (2, f"{out} = True"),
        ]
    raise KeyError(ptype)


# ---- persistence of the state blocks (Patch D7) ---------------------------------------------
PERSIST_VERSION = 1
MAX_COUNT = 10**12  # sanity bound of a restored counter / bars-since value
MAX_DAY = 10**7  # sanity bound of a restored UTC day number (days since 1970)


def persistent(ptype: str, params: dict[str, Any]) -> bool:
    """
    Whether a block keeps state that the trusted node saves and restores: counter, latch,
    bars since and once per DAY. Once per bar is stateless; the window blocks are not persisted.
    """
    return ptype in ("latch", "counter", "bars_since") or (
        ptype == "once_per" and params.get("per") == "day"
    )


def restore_gap_ns(bar_seconds: int, second_candles: bool) -> int:
    """
    Largest gap between the stored bar and the first newer bar for which a counter, latch or
    bars-since state is still trusted. Bars with history: no bar may be missing (the warm-up replay
    covers the downtime, a longer outage is not covered). Second candles have no history and the
    first live candle is dropped, so a short restart is tolerated (10 candles, at least 2 minutes).
    """
    ns = int(bar_seconds) * 1_000_000_000
    return max(10 * ns, 120_000_000_000) if second_candles else ns


def persist_init_lines() -> Lines:
    return [
        (0, "self._pst_ts = 0"),
        (0, "self._pst_snap = None"),
        (0, "self._pst_held = False"),  # a warm-up bar at or before the stored time was seen
    ]


def persist_prelude_lines() -> Lines:
    """
    At the top of `_process` (after the bar-order guard): resolve a pending restore.
    """
    return [(0, "if self._pst_ts:"), (1, "self._pst_step(bar.ts_event)")]


LEDGER = "day_ledger"  # Patch 2.4c-1: the day guards' ledger, one pseudo block `self._dl`


def _attr(index: int, ptype: str) -> str:
    return "self._dl" if ptype == LEDGER else f"self._c{index}"


def _key(index: int, ptype: str) -> str:
    return "dl" if ptype == LEDGER else f"c{index}"


def snapshot_values(blocks: list[tuple[int, str]]) -> str:
    """
    The tuple items of the published snapshot: one attribute per persisted block.
    """
    return "".join(f"{_attr(i, t)}, " for i, t in blocks)


def persist_snapshot_lines(blocks: list[tuple[int, str]]) -> Lines:
    """
    After the graph evaluation: publish one immutable snapshot (bar time, state values) with a single
    assignment, so the node's saver thread never sees a half-updated state.
    """
    attrs = snapshot_values(blocks)
    return [
        (0, "# state snapshot for the node (Patch D7): one assignment, read by the saver thread"),
        (0, f"self._pst_snap = (self._pst_ts or bar.ts_event, ({attrs}))"),
    ]


_INITIAL = {"latch": "False", "counter": "0", "bars_since": "None", "once_per": "None"}


def _valid(ptype: str, var: str) -> str:
    if ptype == LEDGER:  # [day, entries today, realised pnl today, equity at the start of the day]
        num = f"type({var}[{{k}}]) in (int, float) and {var}[{{k}}] - {var}[{{k}}] == 0.0"
        return (
            f"(isinstance({var}, list) and len({var}) == 4 "
            f"and ({var}[0] is None or (type({var}[0]) is int and 0 <= {var}[0] <= {MAX_DAY})) "
            f"and (type({var}[1]) is int and 0 <= {var}[1] <= {MAX_COUNT}) "
            f"and ({num.format(k=2)} and abs({var}[2]) <= 1e15) "
            f"and ({var}[3] is None or ({num.format(k=3)} and 0 < {var}[3] <= 1e15)))"
        )
    if ptype == "latch":
        return f"(type({var}) is bool)"
    if ptype == "counter":
        return f"(type({var}) is int and 0 <= {var} <= {MAX_COUNT})"
    if ptype == "bars_since":
        return f"({var} is None or (type({var}) is int and 0 <= {var} <= {MAX_COUNT}))"
    return f"({var} is None or (type({var}) is int and 0 <= {var} <= {MAX_DAY}))"


def persist_methods(blocks: list[tuple[int, str]]) -> str:
    """
    Source of `export_state`, `import_state` and `_pst_step` (class body) for the persisted blocks
    `[(index, type), ...]`.

    * `export_state()` -> `{"v", "ts", "blocks": {"c<i>": [type, value]}}` or None before the first
      bar. `ts` is the close time of the last bar the values include. Primitive values only.
    * `import_state(state)` -> True when `state` is accepted. It runs before the first bar and
      changes NOTHING unless every field has exactly the expected type and range. It does no I/O and
      never raises on a bad document.
    * `_pst_step(ts)` decides, on the first bar newer than the stored one, whether the restore
      stands: the bar-granular blocks (counter, latch, bars since) need `ts - stored <=
      RESTORE_MAX_GAP_NS` (no unseen bar in between), else they start fresh; the day gate needs the
      stored day to be the day of this bar, else it is cleared. Bars not newer than the stored one
      are warm-up bars that the restored state already counted: they only hold it.
    """
    n = len(blocks)
    items = ", ".join(f'"{_key(i, t)}": ["{t}", v[{k}]]' for k, (i, t) in enumerate(blocks))
    lines = [
        "def export_state(self) -> dict | None:",
        "    snap = self._pst_snap",
        "    if snap is None:",
        "        return None",
        "    ts, v = snap",
        f'    return {{"v": {PERSIST_VERSION}, "ts": ts, "blocks": {{{items}}}}}',
        "",
        "def import_state(self, state) -> bool:",
        "    if self._pst_snap is not None or self._last_ts != 0:",
        "        return False  # only before the first bar",
        '    if not isinstance(state, dict) or type(state.get("v")) is not int:',
        "        return False",
        f'    if state["v"] != {PERSIST_VERSION}:',
        "        return False",
        '    ts = state.get("ts")',
        '    blocks = state.get("blocks")',
        '    if set(state) != {"v", "ts", "blocks"}:',
        "        return False",
        "    if type(ts) is not int or not 0 < ts < 2**63:",
        "        return False",
        f"    if not isinstance(blocks, dict) or len(blocks) != {n}:",
        "        return False",
    ]
    for k, (i, t) in enumerate(blocks):
        lines += [
            f'    b{k} = blocks.get("{_key(i, t)}")',
            f'    if not (isinstance(b{k}, list) and len(b{k}) == 2 and b{k}[0] == "{t}"):',
            "        return False",
            f"    if not {_valid(t, f'b{k}[1]')}:",
            "        return False",
        ]
    for k, (i, t) in enumerate(blocks):
        if t == LEDGER:
            lines.append(
                f"    self._dl = (b{k}[1][0], b{k}[1][1], float(b{k}[1][2]), "
                f"None if b{k}[1][3] is None else float(b{k}[1][3]))"
            )
        else:
            lines.append(f"    self._c{i} = b{k}[1]")
    values = snapshot_values(blocks)
    lines += [
        "    self._pst_ts = ts",
        f"    self._pst_snap = (ts, ({values}))",
        "    return True",
        "",
        "def _pst_step(self, ts: int) -> None:",
        "    saved = self._pst_ts",
        "    if ts <= saved:",
        "        return  # a warm-up bar the restored state has already counted",
        "    self._pst_ts = 0",
    ]
    bar_level = [(i, t) for i, t in blocks if t not in ("once_per", LEDGER)]
    if bar_level:
        # History that overlapped the stored bar proves no bar was missed since: a later gap is a
        # real gap in the market that an uninterrupted run saw too. Without overlap the first newer
        # bar must follow within the gap limit.
        lines.append("    if not self._pst_held and ts - saved > RESTORE_MAX_GAP_NS:")
        lines += [f"        self._c{i} = {_INITIAL[t]}" for i, t in bar_level]
        lines.append(
            '        self.log.warning(f"Stored state of counters/latches discarded: the first '
            'newer bar is {(ts - saved) / 1e9:.0f} s after the stored one")'
        )
    gates = [i for i, t in blocks if t == "once_per"]
    if gates:
        lines.append(f"    day = (ts - 1) // {86_400_000_000_000}")
        for i in gates:
            lines += [
                f"    if self._c{i} is not None and self._c{i} != day:",
                f"        self._c{i} = None  # the stored day is not this day: armed again",
            ]
    if bar_level:
        lines.append("    if self._pst_held or ts - saved <= RESTORE_MAX_GAP_NS:")
        lines.append('        self.log.info("Stored strategy state restored")')
    else:
        lines.append('    self.log.info("Stored strategy state restored")')
    return "\n".join(lines) + "\n"
