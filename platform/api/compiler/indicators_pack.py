"""
Patch 2.4a "Indicator pack": 18 more indicator blocks, every one a thin wrapper around a NautilusTrader
v2 native indicator (`nautilus_trader.indicators`). Nothing here computes an indicator: the generated
strategy constructs the Nautilus class, feeds it with `update_raw()` (or `handle_bar()` for VWAP) and
reads its attributes once it reports `initialized`, exactly like the six original indicators.

This module is self-contained so the registry, graph and codegen hunks stay one-liners:

* `build_nodes`     the `NodeSpec`s appended to the palette by `registry.py`
* `CLASSES`         node type -> Nautilus class (the generated module's import list)
* `WARMUP_INPUTS`   node type -> bars of input until `initialized` (the WARMUP_BARS estimate)
* `FOLLOW_INPUT`    moving averages whose output scale follows their input (like EMA/SMA)
* `semantic_issues` cross-parameter rules (AMA fast < slow)
* `init_lines` / `update_lines`   the code templates used by `codegen.py`

Patch 2.4a+ adds two things here (everything stays in this module apart from one-line hooks):

* `adx`   ADX, +DI and -DI. Nautilus has no ADX, so the block is built from four native
  `WilderMovingAverage`s: of +DM, of -DM, of the true range and of DX. The per-bar +DM / -DM / TR
  are computed in the generated strategy from plain floats (so it also works on a higher-timeframe
  bar object) with ties decided on prices rounded to 9 decimals (see `_adx_lines`).
  The only arithmetic left in the generated strategy is the true range of a bar and the DI / DX
  ratios (see `_adx_lines`).
* `vwap`  parameter `reset` (`day` = restart at UTC midnight, `none` = cumulative). The registry
  default is `day`, but a saved graph WITHOUT the parameter means `none` (`absent`).
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

RESET_CHOICES: tuple[str, ...] = ("day", "none")
DAY_NS = 86_400 * 1_000_000_000
# bars of history for a daily VWAP are bounded: one UTC day of 1-minute bars (the finest interval
# that has history; second candles have none)
MAX_DAY_BARS = 1440

# value scales (Patch D5 descriptors; the same dicts as registry.RANGE_PRICE / RANGE_PRICE_DIFF)
RANGE_PRICE: dict[str, Any] = {"kind": "price"}
RANGE_PRICE_DIFF: dict[str, Any] = {"kind": "price_diff"}
RANGE_0_100: dict[str, Any] = {"kind": "bounded", "min": 0, "max": 100}
RANGE_PM_100: dict[str, Any] = {"kind": "bounded", "min": -100, "max": 100}
RANGE_0_1: dict[str, Any] = {"kind": "bounded", "min": 0, "max": 1}


# The block descriptions below are plain data (no import of `registry`, which imports this module to
# append the blocks); `build_nodes()` turns them into registry specs.
@dataclass(frozen=True)
class _Param:
    name: str
    type: str  # int | float | enum
    default: Any
    min: float | None
    max: float | None
    label: str = ""
    choices: tuple[str, ...] = ()
    description: str = ""
    absent: Any = None  # value of a saved graph that lacks the parameter (None: the default)


@dataclass(frozen=True)
class _Port:
    name: str
    type: str
    label: str
    range: dict[str, Any] | None = None


@dataclass(frozen=True)
class _Block:
    type: str
    label: str
    description: str
    params: tuple[_Param, ...]
    inputs: tuple[_Port, ...]
    outputs: tuple[_Port, ...]

    def param(self, name: str) -> _Param | None:
        return next((p for p in self.params if p.name == name), None)


_SERIES_IN = (_Port("input", "series", "Input"),)
_BAR_IN = (_Port("bar", "bar", "Bar"),)


@dataclass(frozen=True)
class _Pack:
    """
    One block: its palette description plus how the code generator builds, feeds and reads it.
    """

    node: _Block
    cls: str  # nautilus_trader.indicators class
    ctor: tuple[str, ...]  # parameter names, in the positional order of the constructor
    feed: str  # series | hlc | hl | close_volume | bar | swings
    reads: tuple[tuple[str, str], ...]  # (output port, indicator attribute)
    warmup: Callable[[dict[str, Any]], int]  # bars of input until `initialized`


def _spec(
    type_: str,
    label: str,
    description: str,
    params: tuple[_Param, ...],
    inputs: tuple[_Port, ...],
    outputs: tuple[_Port, ...],
) -> _Block:
    return _Block(type_, label, description, params, inputs, outputs)


def _out(name: str, label: str, rng: dict[str, Any] | None = None) -> _Port:
    return _Port(name, "series", label, rng)


def _period(name: str = "period", default: int = 14, lo: int = 2, hi: int = 500) -> _Param:
    return _Param(name, "int", default, lo, hi)


def _window() -> _Param:
    return _Param(
        name="window",
        type="enum",
        label="Window",
        default="previous",
        min=None,
        max=None,
        choices=("previous", "including_current"),
        description="previous: the N bars BEFORE the current bar (a breakout test `close > value` "
        "can be true); including_current: the N bars up to and including the current bar "
        "(`close > value` is never true).",
    )


def _reset() -> _Param:
    return _Param(
        name="reset",
        type="enum",
        label="Reset",
        default="day",
        min=None,
        max=None,
        choices=RESET_CHOICES,
        description="day: restart at every UTC midnight (daily VWAP); none: cumulative from the "
        "first bar, never reset. A graph saved before this option existed has no value and "
        "means none; only a newly added block defaults to day.",
        absent="none",
    )


def _float(name: str, default: float, lo: float, hi: float, label: str = "") -> _Param:
    return _Param(name, "float", default, lo, hi, label)


_PACK: tuple[_Pack, ...] = (
    # ---- momentum / oscillators (full bar in) ----------------------------------------------
    _Pack(
        _spec(
            "stochastic",
            "Stochastic",
            "Stochastic oscillator (Nautilus Stochastics): %K and its %D average, both 0-100. "
            "Needs the full bar. Slowing 1 = fast stochastic; D is a simple moving average of K.",
            (
                _period("period_k", 14, 2, 200),
                _period("period_d", 3, 1, 100),
                _period("slowing", 1, 1, 100),
            ),
            _BAR_IN,
            (_out("k", "%K", RANGE_0_100), _out("d", "%D", RANGE_0_100)),
        ),
        "Stochastics",
        ("period_k", "period_d", "slowing"),
        "hlc",
        (("k", "value_k"), ("d", "value_d")),
        lambda p: p["period_k"] + p["period_d"] + p["slowing"] - 2,
    ),
    _Pack(
        _spec(
            "cci",
            "CCI",
            "Commodity channel index (Nautilus CommodityChannelIndex), unbounded (about -100..+100 "
            "is the usual range). Needs the full bar.",
            (
                _period(default=20, hi=500),
                _float("scalar", 0.015, 0.001, 1.0),
            ),
            _BAR_IN,
            (_out("value", "Value"),),
        ),
        "CommodityChannelIndex",
        ("period", "scalar"),
        "hlc",
        (("value", "value"),),
        lambda p: p["period"],
    ),
    _Pack(
        _spec(
            "roc",
            "ROC",
            "Rate of change in percent over N bars (Nautilus RateOfChange, percentage mode): "
            "2.5 means +2.5 % versus N bars ago.",
            (_period(default=10, lo=1, hi=500),),
            _SERIES_IN,
            (_out("value", "Value"),),
        ),
        "RateOfChange",
        ("period",),
        "series",
        (("value", "value"),),
        lambda p: p["period"] + 1,
    ),
    _Pack(
        _spec(
            "aroon",
            "Aroon",
            "Aroon up / down (0-100) and the oscillator (up - down, -100..+100) "
            "(Nautilus AroonOscillator). Needs the full bar.",
            (_period(default=14, hi=500),),
            _BAR_IN,
            (
                _out("up", "Aroon up", RANGE_0_100),
                _out("down", "Aroon down", RANGE_0_100),
                _out("osc", "Oscillator", RANGE_PM_100),
            ),
        ),
        "AroonOscillator",
        ("period",),
        "hl",
        (("up", "aroon_up"), ("down", "aroon_down"), ("osc", "value")),
        lambda p: p["period"] + 1,
    ),
    _Pack(
        _spec(
            "directional_movement",
            "Directional Movement",
            "Wilder's directional movement (Nautilus DirectionalMovement): the smoothed +DM and -DM "
            "sums, in price units (the sum of N bars of upward / downward moves). Not ADX or "
            "+DI/-DI: Nautilus does not provide those. `pos > neg` is exactly the +DI > -DI signal (both "
            "are divided by the same true range). Needs the full bar.",
            (_period(default=14, hi=500),),
            _BAR_IN,
            (
                _out("pos", "+DM", RANGE_PRICE_DIFF),
                _out("neg", "-DM", RANGE_PRICE_DIFF),
            ),
        ),
        "DirectionalMovement",
        ("period",),
        "hl",
        (("pos", "pos"), ("neg", "neg")),
        lambda p: p["period"] + 1,
    ),
    _Pack(
        _spec(
            "adx",
            "ADX",
            "Wilder's average directional index with +DI and -DI, all 0-100. ADX measures trend "
            "strength, not direction (above about 25 is usually a trend; use +DI > -DI for the "
            "direction). Built from Nautilus' WilderMovingAverage (Nautilus has no ADX class): "
            "+DI / -DI = 100 x smoothed +DM / -DM over the smoothed true range, "
            "DX = 100 x |+DI - -DI| / (+DI + -DI), ADX = the Wilder average of DX over the same "
            "period. All three outputs have no value for the first 2 x period bars (period + 1 for "
            "the directional movement, then period - 1 more for the ADX average; an equal up and down move "
            "counts as neither, unlike the Directional Movement block) and all actions of the strategy "
            "are blocked until then (stop loss / take profit still run). Needs the full bar.",
            (_period(default=14, hi=500),),
            _BAR_IN,
            (
                _out("adx", "ADX", RANGE_0_100),
                _out("plus_di", "+DI", RANGE_0_100),
                _out("minus_di", "-DI", RANGE_0_100),
            ),
        ),
        "WilderMovingAverage",  # the DX average = ADX: the gate for "ready" (it initialises last)
        ("period",),
        "adx",
        (("adx", "value"), ("plus_di", ""), ("minus_di", "")),
        lambda p: 2 * p["period"],
    ),
    # ---- channels (full bar in) ------------------------------------------------------------
    _Pack(
        _spec(
            "keltner",
            "Keltner Channels",
            "Keltner channel (Nautilus KeltnerChannel): EMA of the typical price with bands at "
            "k x Wilder ATR (the ATR uses the same period).",
            (
                _period(default=20, hi=500),
                _float("k", 2.0, 0.1, 10.0, "ATR mult (k)"),
            ),
            _BAR_IN,
            (
                _out("upper", "Upper", RANGE_PRICE),
                _out("middle", "Middle", RANGE_PRICE),
                _out("lower", "Lower", RANGE_PRICE),
            ),
        ),
        "KeltnerChannel",
        ("period", "k"),
        "hlc",
        (("upper", "upper"), ("middle", "middle"), ("lower", "lower")),
        lambda p: p["period"],
    ),
    _Pack(
        _spec(
            "donchian",
            "Donchian Channels",
            "Donchian channel (Nautilus DonchianChannel): highest high, lowest low and their "
            "midpoint over the last N bars including the current bar, so close > upper (or close < lower) "
            "is never true on the same bar; for a breakout compare with the previous bar (Calculus "
            "`close > a[1]`) or use Highest high / Lowest low.",
            (_period(default=20, hi=500),),
            _BAR_IN,
            (
                _out("upper", "Upper", RANGE_PRICE),
                _out("middle", "Middle", RANGE_PRICE),
                _out("lower", "Lower", RANGE_PRICE),
            ),
        ),
        "DonchianChannel",
        ("period",),
        "hl",
        (("upper", "upper"), ("middle", "middle"), ("lower", "lower")),
        lambda p: p["period"],
    ),
    _Pack(
        _spec(
            "highest",
            "Highest high",
            "Highest high over N bars (the upper line of Nautilus' DonchianChannel, which has no "
            "separate highest-over-N indicator). Window 'previous' (default) = the N bars before "
            "the current bar, so `close > Highest` is a breakout test; 'including_current' adds "
            "the current bar, then close > Highest is never true on that bar.",
            (_period(default=20, hi=500), _window()),
            _BAR_IN,
            (_out("value", "Value", RANGE_PRICE),),
        ),
        "DonchianChannel",
        ("period",),
        "hl",
        (("value", "upper"),),
        lambda p: p["period"] + (p.get("window", "previous") == "previous"),
    ),
    _Pack(
        _spec(
            "lowest",
            "Lowest low",
            "Lowest low over N bars (the lower line of Nautilus' DonchianChannel, which has no "
            "separate lowest-over-N indicator). Window 'previous' (default) = the N bars before "
            "the current bar, so `close < Lowest` is a breakout test; 'including_current' adds "
            "the current bar, then close < Lowest is never true on that bar.",
            (_period(default=20, hi=500), _window()),
            _BAR_IN,
            (_out("value", "Value", RANGE_PRICE),),
        ),
        "DonchianChannel",
        ("period",),
        "hl",
        (("value", "lower"),),
        lambda p: p["period"] + (p.get("window", "previous") == "previous"),
    ),
    # ---- volume ----------------------------------------------------------------------------
    _Pack(
        _spec(
            "vwap",
            "VWAP",
            "Volume-weighted average price of the typical price (Nautilus "
            "VolumeWeightedAveragePrice). Reset 'day' (the default of a newly added block): "
            "restarts at every UTC midnight, so it is the daily VWAP (a bar belongs to the day, in "
            "UTC, of its close time minus 1 ns: the bar closing exactly at 00:00 is the last bar "
            "of the previous day). It has a value from the first bar of the day that traded volume. "
            "A live strategy is pre-warmed at start from the day's klines (Data catalog and Bybit; "
            "larger klines for older parts of the day, so a restart mid-day rebuilds nearly the "
            "same value, also for sub-minute candles); if no klines are reachable it loads a day of "
            "history instead (sub-minute candles then start empty). Because of the reset, "
            "a cross test against it (close crosses above VWAP) can fire on the first bar of each "
            "day (UTC), when the VWAP restarts at that bar's own typical price. Reset 'none': "
            "cumulative from the first bar the strategy sees and never reset, not a session / "
            "daily VWAP; this is how every VWAP block saved before the option existed behaves "
            "(a backtest anchors it at its own first bar; a live strategy anchors it at 00:00 UTC "
            "of the day it starts, pre-warmed from klines, so live values differ from a backtest's; if no "
            "klines are reachable at the start it anchors at the start itself, as before).",
            (_reset(),),
            _BAR_IN,
            (_out("value", "Value", RANGE_PRICE),),
        ),
        "VolumeWeightedAveragePrice",
        (),
        "bar",
        (("value", "value"),),
        lambda p: 1,
    ),
    _Pack(
        _spec(
            "obv",
            "OBV",
            "On-balance volume (Nautilus OnBalanceVolume): cumulative signed volume, starting at 0 "
            "on the first bar. In volume units, not a price. Its level depends on the start bar (live: "
            "00:00 UTC of the day the strategy starts, pre-warmed from klines; the start itself if no "
            "klines are reachable), so compare it only "
            "with itself (an average of it, or x[k]), never with a constant.",
            (),
            _BAR_IN,
            (_out("value", "Value"),),
        ),
        "OnBalanceVolume",
        (),
        "close_volume",
        (("value", "value"),),
        lambda p: 1,
    ),
    # ---- moving averages (series in) -------------------------------------------------------
    _Pack(
        _spec(
            "wma",
            "WMA",
            "Linearly weighted moving average (Nautilus WeightedMovingAverage, weights 1..N).",
            (_period(default=20, hi=500),),
            _SERIES_IN,
            (_out("value", "Value", RANGE_PRICE),),  # follows its input's scale
        ),
        "WeightedMovingAverage",
        ("period",),
        "series",
        (("value", "value"),),
        lambda p: p["period"],
    ),
    _Pack(
        _spec(
            "hma",
            "HMA",
            "Hull moving average (Nautilus HullMovingAverage): fast and smooth.",
            (_period(default=20, hi=500),),
            _SERIES_IN,
            (_out("value", "Value", RANGE_PRICE),),
        ),
        "HullMovingAverage",
        ("period",),
        "series",
        (("value", "value"),),
        lambda p: p["period"] + math.isqrt(int(p["period"])) - 1,
    ),
    _Pack(
        _spec(
            "dema",
            "DEMA",
            "Double exponential moving average (Nautilus DoubleExponentialMovingAverage): less lag "
            "than an EMA.",
            (_period(default=20, hi=500),),
            _SERIES_IN,
            (_out("value", "Value", RANGE_PRICE),),
        ),
        "DoubleExponentialMovingAverage",
        ("period",),
        "series",
        (("value", "value"),),
        lambda p: 2 * p["period"] - 1,
    ),
    _Pack(
        _spec(
            "ama",
            "Adaptive MA (AMA)",
            "Kaufman's adaptive moving average (Nautilus AdaptiveMovingAverage): follows price "
            "closely when the trend is clean and slowly when it is noisy. Slow period must be "
            "greater than the fast period.",
            (
                _period("er_period", 10, 2, 200),
                _period("fast_period", 2, 1, 100),
                _period("slow_period", 30, 2, 500),
            ),
            _SERIES_IN,
            (_out("value", "Value", RANGE_PRICE),),
        ),
        "AdaptiveMovingAverage",
        ("er_period", "fast_period", "slow_period"),
        "series",
        (("value", "value"),),
        lambda p: p["er_period"] + 1,
    ),
    # ---- statistics (series in) ------------------------------------------------------------
    _Pack(
        _spec(
            "zscore",
            "Z-score",
            "Standard deviations of the input from its N-bar average (Nautilus ZScore). Unbounded; "
            "+-2 is the usual 'stretched' level.",
            (_period(default=20, hi=500),),
            _SERIES_IN,
            (_out("value", "Value"),),
        ),
        "ZScore",
        ("period",),
        "series",
        (("value", "value"),),
        lambda p: p["period"],
    ),
    _Pack(
        _spec(
            "efficiency_ratio",
            "Efficiency ratio",
            "Kaufman's efficiency ratio (Nautilus EfficiencyRatio): net move divided by the sum of "
            "bar-to-bar moves over N bars, 0 (pure noise) to 1 (straight line).",
            (_period(default=10, hi=500),),
            _SERIES_IN,
            (_out("value", "Value", RANGE_0_1),),
        ),
        "EfficiencyRatio",
        ("period",),
        "series",
        (("value", "value"),),
        lambda p: max(2, p["period"]),
    ),
    _Pack(
        _spec(
            "swings",
            "Swing high/low",
            "Latest swing high and swing low (Nautilus Swings). Both are available once the "
            "indicator has seen one of each, which depends on the data (typically within about "
            "2-3 x period bars); until then the block has no value and all actions of the strategy are "
            "blocked (stop loss / take profit still run). Needs the full bar.",
            (_period(default=10, hi=500),),
            _BAR_IN,
            (_out("high", "Swing high", RANGE_PRICE), _out("low", "Swing low", RANGE_PRICE)),
        ),
        "Swings",
        ("period",),
        "swings",
        (("high", "high_price"), ("low", "low_price")),
        lambda p: 3 * p["period"] + 4,  # data dependent: a generous estimate
    ),
)

_BY_TYPE: dict[str, _Pack] = {p.node.type: p for p in _PACK}


PACK_TYPES: frozenset[str] = frozenset(_BY_TYPE)
# Patch 2.8: the blocks that read the bar's volume; a live start pre-warms them from klines
VOLUME_TYPES: frozenset[str] = frozenset({"vwap", "obv"})
# Patch 2.4d-1: blocks that call a Nautilus method with the Bar object itself (not its fields); a
# bar built from a longer timeframe is not one, so they only work on the shortest timeframe
BAR_OBJECT_TYPES: frozenset[str] = frozenset(t for t, p in _BY_TYPE.items() if p.feed == "bar")
CLASSES: dict[str, str] = {p.node.type: p.cls for p in _PACK}
WARMUP_INPUTS: dict[str, Callable[[dict[str, Any]], int]] = {p.node.type: p.warmup for p in _PACK}
# moving averages whose scale follows their input (an AMA of an RSI is still 0-100)
FOLLOW_INPUT: tuple[str, ...] = ("wma", "hma", "dema", "ama")
# ... of these only WMA and AMA stay inside a bounded input's range; HMA and DEMA can overshoot it
# (HMA(9) of RSI(14) reaches -12..112), so on a bounded input they have no known scale
FOLLOW_BOUNDED: tuple[str, ...] = ("wma", "ama")


def canonical_params(node_type: str, params: dict[str, Any]) -> dict[str, Any]:
    """
    The parameters the graph hash is computed over. A VWAP with `reset` "none" leaves the key out:
    it is what a graph saved before the option has, so such a graph keeps its hash (and its code).
    """
    if node_type == "vwap" and params.get("reset") == "none":
        return {k: v for k, v in params.items() if k != "reset"}
    return params


def history_bars(types_params: Any, interval_seconds: int) -> int:
    """
    Bars of history a live start must load for a daily VWAP: every bar of one UTC day, at most
    `MAX_DAY_BARS`. 1 when no block needs it (and for sub-minute candles, which have no history).
    """
    wanted = any(t == "vwap" and p.get("reset") == "day" for t, p in types_params)
    if not wanted or interval_seconds < 60:
        return 1
    return min(MAX_DAY_BARS, -(-86_400 // interval_seconds))


def build_nodes(node_spec: Any, param_spec: Any, port_spec: Any) -> tuple[Any, ...]:
    """
    The registry specs of the pack (`registry.py` passes its `NodeSpec`, `ParamSpec`, `PortSpec`).
    Every number parameter accepts a static `$name` (Patch 2.1), like the original indicators.
    """

    def ports(items: tuple[_Port, ...]) -> tuple[Any, ...]:
        return tuple(port_spec(p.name, p.type, p.label, range=p.range) for p in items)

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
                        absent=q.absent,
                    )
                )
            else:
                out.append(param_spec(q.name, q.type, label, q.default, q.min, q.max, ref="static"))
        return tuple(out)

    return tuple(
        node_spec(
            b.type,
            "indicator",
            b.label,
            b.description,
            params=params(b.params),
            inputs=ports(b.inputs),
            outputs=ports(b.outputs),
        )
        for b in (p.node for p in _PACK)
    )


def scale_label(node_type: str) -> str:
    """
    How a scale warning names a block: the block label for the pack, the upper-cased type for the
    original indicators (unchanged messages).
    """
    pack = _BY_TYPE.get(node_type)
    return pack.node.label if pack else node_type.upper()


def semantic_issues(node_type: str, params: dict[str, Any]) -> list[str]:
    """
    Cross-parameter rules of the pack (messages only; the caller wraps them in issues).
    """
    if node_type == "ama":
        fast, slow = params.get("fast_period"), params.get("slow_period")
        numbers = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (fast, slow))
        if numbers and fast >= slow:
            return ["ama: fast_period must be < slow_period"]
    return []


# ---- code templates ------------------------------------------------------------------------
Lines = list[tuple[int, str]]  # (indent relative to the method body, text)


def init_lines(
    ptype: str,
    index: int,
    sval: Callable[..., str],
    nid: str,
    has_ref: Callable[[str, str], bool],
    params: dict[str, Any] | None = None,
) -> Lines:
    """
    `self._i<index> = Class(...)` for `__init__`. A parameter read from a `$variable` is passed
    through `int()` for whole numbers (`sval(..., True)`); the AMA rule is re-checked at runtime
    when its periods come from variables.
    """
    pack = _BY_TYPE[ptype]
    args: list[str] = []
    for name in pack.ctor:
        spec = pack.node.param(name)
        assert spec is not None
        args.append(sval(nid, name, spec.type == "int"))
    lines: Lines = []
    if _lagged(ptype, params):
        lines.append((0, f"self._l{index}: float | None = None"))
    if ptype == "ama" and (has_ref(nid, "fast_period") or has_ref(nid, "slow_period")):
        lines.append((0, f"if not {args[1]} < {args[2]}:"))
        lines.append((1, "raise ValueError('ama: fast_period must be < slow_period')"))
    lines.append((0, f"self._i{index} = {pack.cls}({', '.join(args)})"))
    if ptype == "adx":
        lines += [
            (0, f"self._p{index} = WilderMovingAverage({args[0]})"),
            (0, f"self._q{index} = WilderMovingAverage({args[0]})"),
            (0, f"self._t{index} = WilderMovingAverage({args[0]})"),
            (0, f"self._c{index}: tuple[float, float, float] | None = None"),
        ]
    if ptype == "vwap" and (params or {}).get("reset") == "day":
        lines.append((0, f"self._vd{index}: int | None = None"))
    return lines


def _lagged(ptype: str, params: dict[str, Any] | None) -> bool:
    """
    Highest / Lowest with window `previous`: the output is the channel value of the PREVIOUS bar
    (a one-slot lag of the Donchian line, no indicator math).
    """
    return ptype in ("highest", "lowest") and (params or {}).get("window", "previous") == "previous"


def update_lines(
    ptype: str,
    index: int,
    input_var: Callable[[str], str],
    params: dict[str, Any] | None = None,
) -> Lines:
    """
    The per-bar feed + output assignment for `_process`. `input_var(port)` is the variable that
    holds the wired input. Outputs stay `None` until the Nautilus indicator reports `initialized`.
    """
    pack = _BY_TYPE[ptype]
    ind = f"self._i{index}"
    outs = [f"o{index}_{port}" for port, _ in pack.reads]
    lines: Lines = [(0, f"{' = '.join(outs)} = None")]
    if ptype == "adx":
        return lines + _adx_lines(index, input_var("bar"), outs)
    body: Lines = []
    if pack.feed == "series":
        x = input_var("input")
        lines.append((0, f"if {x} is not None:"))
        base = 1
        body.append((base, f"{ind}.update_raw({x})"))
    else:
        b = input_var("bar")
        base = 0
        call = {
            "hlc": f"{ind}.update_raw(float({b}.high), float({b}.low), float({b}.close))",
            "hl": f"{ind}.update_raw(float({b}.high), float({b}.low))",
            "close_volume": f"{ind}.update_raw(float({b}.close), float({b}.volume))",
            "bar": f"{ind}.handle_bar({b})",
            "swings": f"{ind}.update_raw(float({b}.high), float({b}.low), float({b}.ts_init))",
        }[pack.feed]
        feed: Lines = []
        if ptype == "vwap" and (params or {}).get("reset") == "day":
            # the UTC day of the bar's close minus 1 ns: a bar closing at 00:00 ends the old day
            feed += [
                (0, f"_vd = ({b}.ts_event - 1) // {DAY_NS}"),
                (0, f"if _vd != self._vd{index}:"),
                (1, f"self._vd{index} = _vd"),
                (1, f"{ind}.reset()"),
            ]
        feed.append((0, call))
        if ptype in VOLUME_TYPES:
            # Patch 2.8: bars up to the kline pre-warm's cut-over are already in the indicator; for
            # those the output has NO value (a frozen end-of-pre-warm value must not reach other nodes)
            body.append((base, f"if {b}.ts_event > self._vol_cut:"))
            body += [(base + 1 + d, text) for d, text in feed]
            body.append((base + 1, f"if {ind}.initialized:"))
            for (_, attr), out in zip(pack.reads, outs, strict=True):
                body.append((base + 2, f"{out} = float({ind}.{attr})"))
            return lines + body
        else:
            body += [(base + d, text) for d, text in feed]
    if _lagged(ptype, params):
        (_, attr), out = pack.reads[0], outs[0]
        body.append((base, f"{out} = self._l{index}"))
        body.append((base, f"self._l{index} = float({ind}.{attr}) if {ind}.initialized else None"))
        return lines + body
    body.append((base, f"if {ind}.initialized:"))
    for (_, attr), out in zip(pack.reads, outs, strict=True):
        body.append((base + 1, f"{out} = float({ind}.{attr})"))
    return lines + body


def _adx_lines(index: int, b: str, outs: list[str]) -> Lines:
    """
    ADX / +DI / -DI of the bar `b` (Wilder). N = period; every smoothing is a native
    `WilderMovingAverage(N)` (seed = the mean of the first N values, then (v (N-1) + x) / N, i.e.
    S / N for Wilder's smoothed sum S). Only plain floats are read (`high`, `low`, `close`), so a
    higher-timeframe bar object works.

    * from the 2nd bar: up = high - prev high, down = prev low - low, each rounded to 9 decimals
      (Nautilus' fixed price precision: float noise on an exact tie like 5.2 vs 5.2 disappears,
      so a tie is a tie as in the textbook; safe for prices below about 1e6, where a double still
      holds 9 decimals); +DM = up if up > down and up > 0 else 0, -DM likewise; TR = max(high,
      prev close) - min(low, prev close). They feed `_p`, `_q`, `_t` (all initialised at bar N + 1).
    * from bar N + 1: +DI = 100 p / t, -DI = 100 q / t (the N cancels), DX = 100 |p - q| / (p + q);
      0 when the denominator is 0 (a flat market). DX feeds `_i`.
    * `_i` (gate of the strategy) is initialised after N DX values = bar 2N: ADX = its value = the
      mean of the first N DX values, then (ADX (N-1) + DX) / N. All three outputs appear together.
    """
    p, q, t, x, c = (f"self._{k}{index}" for k in "pqtic")
    h, lo, cl = (f"float({b}.{k})" for k in ("high", "low", "close"))
    return [
        (0, f"_h, _l, _c = {h}, {lo}, {cl}"),
        (0, f"if {c} is not None:"),
        (1, f"_up, _dn = round(_h - {c}[0], 9), round({c}[1] - _l, 9)"),
        (1, f"{p}.update_raw(_up if _up > _dn and _up > 0.0 else 0.0)"),
        (1, f"{q}.update_raw(_dn if _dn > _up and _dn > 0.0 else 0.0)"),
        (1, f"{t}.update_raw(max(_h, {c}[2]) - min(_l, {c}[2]))"),
        (0, f"{c} = (_h, _l, _c)"),
        (0, f"if {p}.initialized:"),
        (1, f"_pv, _qv, _tv = float({p}.value), float({q}.value), float({t}.value)"),
        (1, f"{x}.update_raw(100.0 * abs(_pv - _qv) / (_pv + _qv) if _pv + _qv > 0.0 else 0.0)"),
        (1, f"if {x}.initialized:"),
        (2, f"{outs[0]} = float({x}.value)"),
        (2, f"{outs[1]} = 100.0 * _pv / _tv if _tv > 0.0 else 0.0"),
        (2, f"{outs[2]} = 100.0 * _qv / _tv if _tv > 0.0 else 0.0"),
    ]
