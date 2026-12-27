"""
Node type registry: the single source of truth for the visual graph's palette.

Every node type declares its category, parameter schema (types, defaults, bounds) and typed
input/output ports. The validator, the code generator and `GET /api/nodes` all read from here,
so the palette the frontend shows can never drift from what the compiler accepts.

Port types
----------
bar     a completed bar (output of the `bars` source)
series  a float time series evaluated once per bar
bool    a boolean signal evaluated once per bar (may be "not ready" during warm-up)
size    an order-size specification (output of `position_size`)
branch  a trade branch (Patch 2.6: Direction -> Filter -> Enter, see `direction_pack.py`)
bias    the allowed directions (Patch 2.6: output of the Bias block)

Patch 2.1/2.2 adds `variable` (a named constant / input parameter / calculated value / event
state, no ports), `get_variable` (a variable as a series) and `calculus` (an expression over wired
series, `$variables` and built-ins, see `expr.py`). Numeric parameters can take `$name` instead of a
number (`ParamSpec.ref`).

Patch 2.3 adds the `armed_trailing_exit` risk guard (one per strategy). Unlike the other guards it
has one optional `bool` input, `arm`, used by the "condition" arming kind.

Patch 2.5 adds `volume_profile_poc` (an indicator on the bar; defined in `volume_profile.py`).

Patch 5.3 adds the `kronos_forecast` indicator (a candle forecast from the optional forecaster
service; defined in `kronos.py`).

Patch 2.4c-1 adds three actions (`partial_close`, `reverse_position`, `cancel_orders`), the size source
`risk_percent_size` and four singleton risk guards (`break_even_stop`, `time_exit`, `daily_loss_limit`,
`max_trades_per_day`); defined in `execution_pack.py`.

Action nodes are sinks (they consume `bool` signals and `size` specs and produce no ports).
Risk guard nodes (`stop_loss`, `take_profit`, `max_position`, `cooldown`) have no ports: they are
strategy-wide settings and at most one of each may exist.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from . import conditions_pack, direction_pack, execution_pack, indicators_pack, kronos
from .expr import MAX_EXPR_CHARS

SCHEMA_VERSION = 1

CATEGORIES = (
    "source",
    "variable",
    "indicator",
    "math",
    "condition",
    "logic",
    "direction",
    "action",
    "risk",
)
PORT_TYPES = ("bar", "series", "bool", "size", "branch", "bias")

# Bar intervals that Bybit can stream (crates/adapters/bybit/src/common/parse.rs
# `bar_spec_to_bybit_interval`) mapped to (step, aggregation, kline `interval` query value).
INTERVALS: dict[str, tuple[int, str, str]] = {
    "1-MINUTE": (1, "MINUTE", "1"),
    "3-MINUTE": (3, "MINUTE", "3"),
    "5-MINUTE": (5, "MINUTE", "5"),
    "15-MINUTE": (15, "MINUTE", "15"),
    "30-MINUTE": (30, "MINUTE", "30"),
    "1-HOUR": (1, "HOUR", "60"),
    "2-HOUR": (2, "HOUR", "120"),
    "4-HOUR": (4, "HOUR", "240"),
    "6-HOUR": (6, "HOUR", "360"),
    "12-HOUR": (12, "HOUR", "720"),
    "1-DAY": (1, "DAY", "D"),
}
INTERVAL_SECONDS: dict[str, int] = {
    "1-MINUTE": 60,
    "3-MINUTE": 180,
    "5-MINUTE": 300,
    "15-MINUTE": 900,
    "30-MINUTE": 1800,
    "1-HOUR": 3600,
    "2-HOUR": 7200,
    "4-HOUR": 14400,
    "6-HOUR": 21600,
    "12-HOUR": 43200,
    "1-DAY": 86400,
}

# Patch 1.1b: sub-minute strategy intervals. Bybit has no sub-minute klines, so the node builds
# these candles from the live trade stream (INTERNAL aggregation), exactly like the 5/10/15/30 s
# candles the recorder stores (Patch 1.1a). They are deliberately NOT part of `INTERVALS`
# (downloads, gap checks and the kline API are EXTERNAL-only).
SECOND_INTERVALS: dict[str, int] = {
    "5-SECOND": 5,
    "10-SECOND": 10,
    "15-SECOND": 15,
    "30-SECOND": 30,
}
# every interval a Bars node may use (seconds first, then the Bybit-streamable ones)
STRATEGY_INTERVALS: tuple[str, ...] = (*SECOND_INTERVALS, *INTERVALS)


def is_second_interval(interval: str) -> bool:
    return interval in SECOND_INTERVALS


def interval_seconds(interval: str) -> int:
    """
    Length in seconds of a strategy interval (`INTERVALS` or `SECOND_INTERVALS`).
    """
    return SECOND_INTERVALS.get(interval) or INTERVAL_SECONDS[interval]


def bar_type_for(instrument_id: str, interval: str) -> str:
    """
    The bar type a strategy subscribes to and the catalog stores for `instrument_id`/`interval`:
    `...-LAST-INTERNAL` for second intervals (built from trades), `...-LAST-EXTERNAL` otherwise.
    """
    source = "INTERNAL" if is_second_interval(interval) else "EXTERNAL"
    return f"{instrument_id}-{interval}-LAST-{source}"


PRODUCT_TYPES = ("SPOT", "LINEAR", "INVERSE")

# Patch 2.1: variable kinds and the events a state variable tracks
VARIABLE_KINDS = ("constant", "input", "calculated", "state")
STATE_OPS = ("entry_price", "bars_since_entry", "entry_count")

# Patch 2.3: what arms the trailing exit and how its distance is measured
ARM_KINDS = ("profit_pct", "price_level", "condition", "variable")
TRAIL_KINDS = ("percent", "absolute", "atr", "profit_steps")

# `BTCUSDT-LINEAR.BYBIT`: raw symbol (letters/digits), product, venue. Options are not supported
# (Bybit has no kline data for options).
INSTRUMENT_ID_RE = re.compile(r"^[A-Z0-9]{2,20}-(SPOT|LINEAR|INVERSE)\.BYBIT$")
NODE_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")
LOG_MESSAGE_RE = re.compile(r"^[A-Za-z0-9 _.,:;()+=/-]{0,80}$")


@dataclass(frozen=True)
class ParamSpec:
    """
    One node parameter.
    """

    name: str
    type: str  # int | float | bool | enum | instrument | text | ident | expr
    label: str
    default: Any = None
    min: float | None = None
    max: float | None = None
    choices: tuple[str, ...] = ()
    description: str = ""
    # Patch 2.1: a number parameter may hold `$name` (a variable) instead of a number.
    #   "static"   needs a constant or input variable (the value is fixed when the strategy starts)
    #   "dynamic"  any variable (re-read every bar)
    ref: str = ""
    # Patch 2.1: the parameter only applies when every listed parameter has one of the listed
    # values (e.g. a variable's `expr` only for kind `calculated`); inactive ones are ignored.
    show_if: tuple[tuple[str, tuple[Any, ...]], ...] = ()
    # Patch 2.4a+: the value of a SAVED node that lacks this parameter, when it differs from the
    # `default` a newly added node gets (VWAP `reset`: old graphs mean "none", new blocks "day").
    absent: Any = None

    def when_absent(self) -> Any:
        """
        The value a saved node without this parameter has.
        """
        return self.default if self.absent is None else self.absent

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "type": self.type,
            "label": self.label,
            "default": self.default,
            "description": self.description,
        }
        if self.min is not None:
            out["min"] = self.min
        if self.max is not None:
            out["max"] = self.max
        if self.choices:
            out["choices"] = list(self.choices)
        if self.ref:
            out["ref"] = self.ref
        if self.show_if:
            out["show_if"] = {k: list(v) for k, v in self.show_if}
        if self.absent is not None:
            out["absent"] = self.absent
        return out

    def active(self, values: dict[str, Any]) -> bool:
        """
        Whether the parameter applies given the node's other parameter values.
        """
        return all(values.get(k) in allowed for k, allowed in self.show_if)


@dataclass(frozen=True)
class PortSpec:
    """
    One input or output port.
    """

    name: str
    type: str
    label: str
    required: bool = True  # inputs only
    # Output ports only (Patch D5): the value scale of a series, used for scale warnings and as a
    # hint for the UI. See the `RANGE_*` descriptors below. None = unknown.
    range: dict[str, Any] | None = None

    def to_json(self, *, is_input: bool) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "type": self.type, "label": self.label}
        if is_input:
            out["required"] = self.required
        elif self.range is not None:
            out["range"] = dict(self.range)
        return out


@dataclass(frozen=True)
class NodeSpec:
    """
    A node type.
    """

    type: str
    category: str
    label: str
    description: str
    params: tuple[ParamSpec, ...] = ()
    inputs: tuple[PortSpec, ...] = ()
    outputs: tuple[PortSpec, ...] = ()
    singleton: bool = False  # at most one per graph

    def param(self, name: str) -> ParamSpec | None:
        return next((p for p in self.params if p.name == name), None)

    def input(self, name: str) -> PortSpec | None:
        return next((p for p in self.inputs if p.name == name), None)

    def output(self, name: str) -> PortSpec | None:
        return next((p for p in self.outputs if p.name == name), None)

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.type,
            "category": self.category,
            "label": self.label,
            "description": self.description,
            "params": [p.to_json() for p in self.params],
            "inputs": [p.to_json(is_input=True) for p in self.inputs],
            "outputs": [p.to_json(is_input=False) for p in self.outputs],
            "singleton": self.singleton,
        }


# Value-scale descriptors for series outputs (Patch D5). They never change compilation.
#   bounded     the value always lies in [min, max] (RSI is 0-100, NOT 0-1)
#   price       same unit as the instrument price (EMA, SMA, Bollinger bands, OHLC fields)
#   price_diff  a price-unit difference that can be negative (MACD, ATR is a positive range)
#   constant    a user-chosen number
RANGE_RSI: dict[str, Any] = {"kind": "bounded", "min": 0, "max": 100}
RANGE_PRICE: dict[str, Any] = {"kind": "price"}
RANGE_PRICE_DIFF: dict[str, Any] = {"kind": "price_diff"}
RANGE_CONSTANT: dict[str, Any] = {"kind": "constant"}


def _period(name: str = "period", default: int = 14, lo: int = 2, hi: int = 500) -> ParamSpec:
    return ParamSpec(name, "int", name.replace("_", " ").title(), default, lo, hi, ref="static")


_SERIES_IN = (PortSpec("input", "series", "Input"),)
_BOOL_A = PortSpec("a", "bool", "A")
_BOOL_B = PortSpec("b", "bool", "B")
_SER_A = PortSpec("a", "series", "A")
_SER_B = PortSpec("b", "series", "B")
_WHEN = PortSpec("when", "bool", "When")
_SIZE = PortSpec("size", "size", "Size")
_BIAS = PortSpec("bias", "bias", "Bias", required=False)  # Patch 2.6
_SIGNAL_OUT = (PortSpec("out", "bool", "Signal"),)

_NODES: tuple[NodeSpec, ...] = (
    # ---- sources ---------------------------------------------------------------------------
    NodeSpec(
        "bars",
        "source",
        "Bars",
        "Completed bars of one Bybit instrument. Exactly one per strategy. Up to four timeframes "
        "of the same instrument (Patch 2.4d-1): one output port per timeframe; the Trigger "
        "timeframe drives the strategy (rules and actions run on each of its closed bars) and a "
        "block fed by another timeframe sees that timeframe's last CLOSED bar.",
        params=(
            ParamSpec(
                "instrument_id",
                "instrument",
                "Instrument",
                "BTCUSDT-LINEAR.BYBIT",
                description="Nautilus instrument ID, e.g. BTCUSDT-LINEAR.BYBIT",
            ),
            ParamSpec(
                "interval",
                "enum",
                "Timeframe 1",
                "1-MINUTE",
                choices=STRATEGY_INTERVALS,
                description="Port Bar. With a single timeframe this is the strategy's interval.",
            ),
            *(
                ParamSpec(
                    f"interval_{n}",
                    "enum",
                    f"Timeframe {n}",
                    "",
                    choices=("", *STRATEGY_INTERVALS),
                    description=f"Optional extra timeframe (port Bar {n}). Every timeframe must be "
                    "a whole multiple of the shortest one; the shortest is the series that is "
                    "subscribed/backtested, longer ones are built from it (UTC-aligned).",
                )
                for n in (2, 3, 4)
            ),
            ParamSpec(
                "trigger_interval",
                "enum",
                "Trigger timeframe",
                "",
                choices=("", *STRATEGY_INTERVALS),
                description="The timeframe that drives the strategy: rules and actions are "
                "evaluated on each of its closed bars. Empty = Timeframe 1. Other timeframes "
                "provide the value of their last closed bar (no look-ahead). Stop loss, take profit, "
                "trailing exit and cooldown are checked on trigger bars only.",
            ),
        ),
        outputs=(
            PortSpec("bar", "bar", "Bar"),
            PortSpec("bar_2", "bar", "Bar 2"),
            PortSpec("bar_3", "bar", "Bar 3"),
            PortSpec("bar_4", "bar", "Bar 4"),
        ),
        singleton=True,
    ),
    NodeSpec(
        "market_bars",
        "source",
        "Market bars (other coin)",
        "Completed bars of ANOTHER Bybit coin that the strategy only reads (Patch D45): indicators, "
        "conditions, math and a Volume Profile can be built on it, for example BTC's trend "
        "while the main Bars block trades SOL. Up to three such blocks, each a different coin of the "
        "same product type as the traded coin, each with up to four timeframes (one output port per "
        "timeframe). It never trades: orders, sizing, stops, take profit, cooldown and the built-in "
        "values of a Calculus (close, open, high, low, volume, position_qty, entry_price) always mean "
        "the coin of the Bars block; wire a Price field block to this block's port to get this coin's "
        "price. A block fed only by one of its timeframes runs when that candle closes; rules and "
        "actions are evaluated on the trigger timeframe of the Bars block and see the last CLOSED "
        "candle of this coin (no look-ahead). No second-based timeframes.",
        params=(
            ParamSpec(
                "instrument_id",
                "instrument",
                "Instrument",
                "ETHUSDT-LINEAR.BYBIT",
                description="Nautilus instrument ID of the other coin, e.g. BTCUSDT-LINEAR.BYBIT",
            ),
            ParamSpec(
                "interval",
                "enum",
                "Timeframe 1",
                "1-MINUTE",
                choices=tuple(INTERVALS),
                description="Port Bar. The shortest selected timeframe is the series that is "
                "subscribed/backtested for this coin; longer ones are built from it (UTC-aligned).",
            ),
            *(
                ParamSpec(
                    f"interval_{n}",
                    "enum",
                    f"Timeframe {n}",
                    "",
                    choices=("", *INTERVALS),
                    description=f"Optional extra timeframe (port Bar {n}). Every timeframe must be "
                    "a whole multiple of the shortest one.",
                )
                for n in (2, 3, 4)
            ),
        ),
        outputs=(
            PortSpec("bar", "bar", "Bar"),
            PortSpec("bar_2", "bar", "Bar 2"),
            PortSpec("bar_3", "bar", "Bar 3"),
            PortSpec("bar_4", "bar", "Bar 4"),
        ),
    ),
    NodeSpec(
        "price",
        "source",
        "Price field",
        "One OHLCV field of the bar as a series.",
        params=(
            ParamSpec(
                "field",
                "enum",
                "Field",
                "close",
                choices=("open", "high", "low", "close", "volume"),
            ),
        ),
        inputs=(PortSpec("bar", "bar", "Bar"),),
        # the `volume` field is not a price (the validator accounts for that)
        outputs=(PortSpec("value", "series", "Value", range=RANGE_PRICE),),
    ),
    NodeSpec(
        "constant",
        "source",
        "Constant",
        "A fixed number (for example an RSI threshold).",
        params=(ParamSpec("value", "float", "Value", 0.0, -1e12, 1e12, ref="dynamic"),),
        outputs=(PortSpec("value", "series", "Value", range=RANGE_CONSTANT),),
    ),
    # ---- variables (Patch 2.1) -------------------------------------------------------------
    NodeSpec(
        "variable",
        "variable",
        "Variable",
        "A named value, used anywhere as $name (a number parameter accepts $name, a Calculus "
        "expression can read it, a Get variable block puts it on a wire). Kinds: constant (a "
        "fixed number), input (an editable field in the Backtest form and Deploy wizard), "
        "calculated (an expression refreshed every bar) and state (set by entries: price at the "
        "last entry, bars since it, number of entries).",
        params=(
            ParamSpec(
                "name",
                "ident",
                "Name",
                "my_var",
                description="Letters, digits and _ (max 32); written $name where it is used.",
            ),
            ParamSpec("kind", "enum", "Kind", "constant", choices=VARIABLE_KINDS),
            ParamSpec(
                "value",
                "float",
                "Value (input: default)",
                0.0,
                -1e12,
                1e12,
                show_if=(("kind", ("constant", "input")),),
            ),
            ParamSpec(
                "min",
                "float",
                "Minimum",
                -1e12,
                -1e12,
                1e12,
                description="Smallest value the input field accepts.",
                show_if=(("kind", ("input",)),),
            ),
            ParamSpec(
                "max",
                "float",
                "Maximum",
                1e12,
                -1e12,
                1e12,
                description="Largest value the input field accepts.",
                show_if=(("kind", ("input",)),),
            ),
            ParamSpec(
                "integer",
                "bool",
                "Whole numbers only",
                False,
                show_if=(("kind", ("input",)),),
            ),
            ParamSpec(
                "expr",
                "expr",
                "Expression",
                "close",
                max=MAX_EXPR_CHARS,
                description="Numbers, $variables, close/open/high/low/volume/position_qty/"
                "entry_price, x[1] (previous bar), + - * /, abs min max round sqrt log exp pow.",
                show_if=(("kind", ("calculated",)),),
            ),
            ParamSpec(
                "state",
                "enum",
                "Tracks",
                "bars_since_entry",
                choices=STATE_OPS,
                description="entry_price: close of the bar where the last entry was submitted; "
                "bars_since_entry: bars since that entry (1 on the next bar); "
                "entry_count: entries submitted since the strategy started. "
                "No value until the first entry (counts start at 0). State is NOT persisted: after a restart, "
                "resume or a new deployment bars_since_entry is empty and entry_count is 0 (entry_price is "
                "seeded from an adopted open position); for exits use the built-in entry_price.",
                show_if=(("kind", ("state",)),),
            ),
        ),
    ),
    NodeSpec(
        "get_variable",
        "variable",
        "Get variable",
        "Puts a variable on a wire as a series (constant and input variables are flat lines).",
        params=(
            ParamSpec("variable", "ident", "Variable", "my_var", description="Name without $."),
        ),
        outputs=(PortSpec("value", "series", "Value"),),
    ),
    # ---- indicators ------------------------------------------------------------------------
    NodeSpec(
        "ema",
        "indicator",
        "EMA",
        "Exponential moving average.",
        params=(_period(default=20),),
        inputs=_SERIES_IN,
        # follows its input's scale (price when fed by a price field)
        outputs=(PortSpec("value", "series", "Value", range=RANGE_PRICE),),
    ),
    NodeSpec(
        "sma",
        "indicator",
        "SMA",
        "Simple moving average.",
        params=(_period(default=20),),
        inputs=_SERIES_IN,
        # follows its input's scale (price when fed by a price field)
        outputs=(PortSpec("value", "series", "Value", range=RANGE_PRICE),),
    ),
    NodeSpec(
        "rsi",
        "indicator",
        "RSI",
        "Relative strength index (0-100).",
        params=(_period(default=14, hi=200),),
        inputs=_SERIES_IN,
        outputs=(PortSpec("value", "series", "Value", range=RANGE_RSI),),
    ),
    NodeSpec(
        "macd",
        "indicator",
        "MACD",
        "Moving average convergence/divergence.",
        params=(
            _period("fast_period", 12, 2, 200),
            _period("slow_period", 26, 3, 400),
            _period("signal_period", 9, 2, 200),
        ),
        inputs=_SERIES_IN,
        outputs=(
            PortSpec("macd", "series", "MACD line", range=RANGE_PRICE_DIFF),
            PortSpec("signal", "series", "Signal", range=RANGE_PRICE_DIFF),
            PortSpec("hist", "series", "Histogram", range=RANGE_PRICE_DIFF),
        ),
    ),
    NodeSpec(
        "bollinger",
        "indicator",
        "Bollinger Bands",
        "Moving average with k standard deviation bands.",
        params=(
            _period(default=20),
            ParamSpec("k", "float", "Std devs (k)", 2.0, 0.1, 10.0, ref="static"),
        ),
        inputs=_SERIES_IN,
        outputs=(
            PortSpec("upper", "series", "Upper", range=RANGE_PRICE),
            PortSpec("mid", "series", "Middle", range=RANGE_PRICE),
            PortSpec("lower", "series", "Lower", range=RANGE_PRICE),
        ),
    ),
    NodeSpec(
        "atr",
        "indicator",
        "ATR",
        "Average true range (needs the full bar).",
        params=(_period(default=14, hi=200),),
        inputs=(PortSpec("bar", "bar", "Bar"),),
        outputs=(PortSpec("value", "series", "Value", range=RANGE_PRICE_DIFF),),
    ),
    # ---- calculus (Patch 2.2) --------------------------------------------------------------
    NodeSpec(
        "calculus",
        "math",
        "Calculus",
        "A formula over the wired inputs a, b, c, $variables and close/open/high/low/volume/"
        "position_qty/entry_price. x[1] is the previous bar's value. Operators + - * / and "
        "comparisons < <= > >= == !=; functions abs min max round sqrt log exp pow. A number "
        "result leaves on 'Number', a comparison on 'Signal'. round() is half-to-even "
        "(round(2.5) = 2); (close)[1] is the same as close[1]. No value (division by zero, log of "
        "a negative ...) means 'not ready' this bar, never an error.",
        params=(
            ParamSpec(
                "expr",
                "expr",
                "Expression",
                "a - b",
                max=MAX_EXPR_CHARS,
                description="e.g. (a - b) / close * 100   or   $fast > $slow",
            ),
        ),
        inputs=(
            PortSpec("a", "series", "A", required=False),
            PortSpec("b", "series", "B", required=False),
            PortSpec("c", "series", "C", required=False),
        ),
        outputs=(
            PortSpec("value", "series", "Number"),
            PortSpec("out", "bool", "Signal"),
        ),
    ),
    # ---- conditions ------------------------------------------------------------------------
    NodeSpec(
        "crosses_above",
        "condition",
        "Crosses above",
        "True on the bar where A moves from <= B to > B.",
        inputs=(_SER_A, _SER_B),
        outputs=_SIGNAL_OUT,
    ),
    NodeSpec(
        "crosses_below",
        "condition",
        "Crosses below",
        "True on the bar where A moves from >= B to < B.",
        inputs=(_SER_A, _SER_B),
        outputs=_SIGNAL_OUT,
    ),
    NodeSpec(
        "greater_than",
        "condition",
        "Greater than",
        "True while A > B.",
        inputs=(_SER_A, _SER_B),
        outputs=_SIGNAL_OUT,
    ),
    NodeSpec(
        "less_than",
        "condition",
        "Less than",
        "True while A < B.",
        inputs=(_SER_A, _SER_B),
        outputs=_SIGNAL_OUT,
    ),
    # ---- logic -----------------------------------------------------------------------------
    NodeSpec(
        "and",
        "logic",
        "AND",
        "True when both inputs are true.",
        inputs=(_BOOL_A, _BOOL_B),
        outputs=_SIGNAL_OUT,
    ),
    NodeSpec(
        "or",
        "logic",
        "OR",
        "True when either input is true.",
        inputs=(_BOOL_A, _BOOL_B),
        outputs=_SIGNAL_OUT,
    ),
    NodeSpec(
        "not",
        "logic",
        "NOT",
        "Inverts a signal.",
        inputs=(PortSpec("a", "bool", "A"),),
        outputs=_SIGNAL_OUT,
    ),
    # ---- actions ---------------------------------------------------------------------------
    NodeSpec(
        "market_buy",
        "action",
        "Market buy",
        "Submit a market BUY when the signal is true.",
        params=(
            ParamSpec(
                "close_opposite",
                "bool",
                "Close short first",
                True,
                description="Close an open short position before buying.",
            ),
            ParamSpec(
                "allow_add",
                "bool",
                "Allow adding",
                False,
                description="Also buy while already long (bounded by Max position).",
            ),
        ),
        inputs=(_WHEN, _SIZE, _BIAS),
    ),
    NodeSpec(
        "market_sell",
        "action",
        "Market sell",
        "Submit a market SELL when the signal is true.",
        params=(
            ParamSpec(
                "close_opposite",
                "bool",
                "Close long first",
                True,
                description="Close an open long position before selling.",
            ),
            ParamSpec(
                "allow_add",
                "bool",
                "Allow adding",
                False,
                description="Also sell while already short (bounded by Max position).",
            ),
        ),
        inputs=(_WHEN, _SIZE, _BIAS),
    ),
    NodeSpec(
        "close_position",
        "action",
        "Close position",
        "Close the open position of the instrument when the signal is true.",
        inputs=(_WHEN,),
    ),
    NodeSpec(
        "log_only",
        "action",
        "Log only",
        "Log a message when the signal is true. Places NO orders (safe for dry runs).",
        params=(ParamSpec("message", "text", "Message", "signal", description="<= 80 chars"),),
        inputs=(_WHEN,),
    ),
    # ---- risk ------------------------------------------------------------------------------
    NodeSpec(
        "position_size",
        "risk",
        "Position size",
        "Order size for market buy/sell: a fixed quantity or a percentage of account equity "
        "multiplied by the run's leverage (1x unless set in the backtest form, the paper account or "
        "the deploy wizard). Max position and Max order notional still cap the size.",
        params=(
            ParamSpec(
                "mode",
                "enum",
                "Mode",
                "fixed_qty",
                choices=("fixed_qty", "percent_equity"),
            ),
            ParamSpec("qty", "float", "Quantity (base units)", 0.001, 1e-9, 1e9, ref="static"),
            ParamSpec(
                "percent", "float", "Percent of equity (× leverage)", 1.0, 0.01, 100.0, ref="static"
            ),
        ),
        outputs=(PortSpec("size", "size", "Size"),),
    ),
    NodeSpec(
        "stop_loss",
        "risk",
        "Stop loss %",
        "Close the position when price moves this far against the entry. Live, on a LINEAR or "
        "INVERSE contract, the Bybit mark price is read once a second and the position is closed "
        "at once with a market order, without waiting for a bar to close (if no mark price arrives "
        "for 10 s the bar-close check takes over; SPOT has no mark price and always uses the "
        "bar-close check). In a backtest only bars exist (trade bars, not mark price): the exit "
        "fills at the stop level itself, or at the bar's open if the bar gaps through it. A "
        "backtest bar that touches both the stop and the target of a long fills the target (the "
        "simulated bar path visits the high first); a short takes its stop. With an order-size "
        "limit smaller than the position, a backtest exits at the bar close in chunks.",
        params=(ParamSpec("percent", "float", "Percent", 2.0, 0.01, 99.0, ref="static"),),
        singleton=True,
    ),
    NodeSpec(
        "take_profit",
        "risk",
        "Take profit %",
        "Close the position when price moves this far in favour of the entry. Live, on a LINEAR "
        "or INVERSE contract, the Bybit mark price is read once a second and the position is "
        "closed at once with a market order, without waiting for a bar to close (if no mark price "
        "arrives for 10 s the bar-close check takes over; SPOT has no mark price and always uses "
        "the bar-close check). In a backtest only bars exist (trade bars, not mark price): the "
        "exit fills at the target level itself, or at the bar's open if the bar gaps through it. "
        "A backtest bar that touches both the stop and the target of a long fills the target (the "
        "simulated bar path visits the high first); a short takes its stop. With an order-size "
        "limit smaller than the position, a backtest exits at the bar close in chunks.",
        params=(ParamSpec("percent", "float", "Percent", 4.0, 0.01, 1000.0, ref="static"),),
        singleton=True,
    ),
    NodeSpec(
        "max_position",
        "risk",
        "Max position",
        "Cap on the absolute net position quantity (base units); entries are cut to fit.",
        params=(ParamSpec("qty", "float", "Max quantity", 0.01, 1e-9, 1e9, ref="static"),),
        singleton=True,
    ),
    NodeSpec(
        "cooldown",
        "risk",
        "Cooldown (bars)",
        "Minimum number of bars between two entries.",
        params=(ParamSpec("bars", "int", "Bars", 5, 1, 100000, ref="static"),),
        singleton=True,
    ),
    # ---- armed trailing exit (Patch 2.3) ---------------------------------------------------
    NodeSpec(
        "armed_trailing_exit",
        "risk",
        "Armed trailing exit",
        "A trailing exit that only starts once it is ARMED, then follows the best price and "
        "closes at once with a market order when price falls back by the distance (a long) or "
        "rises back (a short). Live, on a LINEAR or INVERSE contract, everything runs on the "
        "Bybit mark price read once a second, not on bar closes: arming at X % profit or at a "
        "price level, the best price, the trail level, the tightening steps and the exit. Arming "
        "on a connected signal or a $variable depends on values that update on bar close, so it "
        "is judged there; once armed it also trails live. An ATR distance uses the ATR of the "
        "last closed bar. SPOT has no mark price and uses the bar-close check, as does a contract "
        "whose mark price has been missing for 10 s. The level only moves in the favourable "
        "direction; the distance is a percent, a price distance or an ATR multiple and can narrow "
        "as profit grows; the 'profit_steps' distance is a percent that widens (or narrows) in "
        "fixed steps as the best profit since entry grows (e.g. 0.5 % at 1 % profit, +0.1 % per "
        "+0.2 % profit, up to 2 %), and the level still never moves back. If a fixed stop loss is hit at the same time, the level closer to the "
        "price wins; a stop loss or take profit hit at the same time makes the trail exit a full "
        "one. In a backtest only bars exist (trade bars, not mark price): at each bar close the "
        "level is recomputed from that bar's high (long) or low (short) and rests until the next "
        "bar; the exit fills at the resting level (at the open if the bar gaps through it). If a "
        "bar raises the best price and then falls through the new level but not through the "
        "resting one, it exits at that bar's close. A backtest bar that touches both the take "
        "profit and the trail of a long fills the take profit (the simulated bar path visits the "
        "high first); a short takes its trail. With an order-size limit smaller than the position, "
        "a backtest exits at the bar close in chunks. State is not persisted: after a restart the "
        "trail starts disarmed and arms again when its trigger holds.",
        params=(
            ParamSpec(
                "arm_kind",
                "enum",
                "Arm when",
                "profit_pct",
                choices=ARM_KINDS,
                description="profit_pct: the live price is X % in profit from the entry price; "
                "price_level: the live price reaches the level (a long at or above it, a short at "
                "or below); both are read on the mark price once a second (bar close in a "
                "backtest). condition: the signal wired to 'Arm when' is true; variable: the "
                "$variable is not 0; both are judged on bar close. Once armed it stays armed "
                "until the position is flat.",
            ),
            ParamSpec(
                "arm_profit_pct",
                "float",
                "Arm at profit (%)",
                1.0,
                0.01,
                1000.0,
                ref="static",
                show_if=(("arm_kind", ("profit_pct",)),),
            ),
            ParamSpec(
                "arm_level",
                "float",
                "Arm at price",
                100.0,
                1e-9,
                1e12,
                ref="dynamic",
                description="A price, or a $variable (re-read every bar).",
                show_if=(("arm_kind", ("price_level",)),),
            ),
            ParamSpec(
                "arm_variable",
                "float",
                "Arm while variable is not 0",
                1.0,
                -1e12,
                1e12,
                ref="dynamic",
                description="Write a variable as $name (any kind, re-read every bar).",
                show_if=(("arm_kind", ("variable",)),),
            ),
            ParamSpec(
                "trail_kind",
                "enum",
                "Trail distance",
                "percent",
                choices=TRAIL_KINDS,
                description="percent: % of the best price since arming; absolute: a price "
                "distance; atr: a multiple of the Average True Range; profit_steps: a percent "
                "distance that widens (or narrows) in steps as the best profit since entry grows (see the "
                "'Steps' fields). profit_steps cannot be combined with the tightening steps.",
            ),
            ParamSpec(
                "trail_percent",
                "float",
                "Distance (%)",
                1.0,
                0.01,
                99.0,
                ref="static",
                show_if=(("trail_kind", ("percent",)),),
            ),
            ParamSpec(
                "trail_absolute",
                "float",
                "Distance (price units)",
                100.0,
                1e-9,
                1e9,
                ref="static",
                show_if=(("trail_kind", ("absolute",)),),
            ),
            ParamSpec(
                "atr_period",
                "int",
                "ATR period",
                14,
                2,
                200,
                ref="static",
                show_if=(("trail_kind", ("atr",)),),
            ),
            ParamSpec(
                "atr_mult",
                "float",
                "ATR multiple",
                2.0,
                0.1,
                50.0,
                ref="static",
                show_if=(("trail_kind", ("atr",)),),
            ),
            ParamSpec(
                "ps_start_profit",
                "float",
                "Steps: start at peak profit (%)",
                1.0,
                0.0,
                1000.0,
                ref="static",
                description="Below this best profit the distance is the start distance. The best profit is since ENTRY: the best high (a long) or low (a short) since the position opened, also before the trail is armed, against the entry price; so the distance never shrinks back when price retreats.",
                show_if=(("trail_kind", ("profit_steps",)),),
            ),
            ParamSpec(
                "ps_start_distance",
                "float",
                "Steps: start distance (%)",
                0.5,
                0.01,
                99.0,
                ref="static",
                description="The trail distance, as a percent of the best price, at the start profit.",
                show_if=(("trail_kind", ("profit_steps",)),),
            ),
            ParamSpec(
                "ps_profit_step",
                "float",
                "Steps: profit step (%)",
                0.2,
                0.01,
                1000.0,
                ref="static",
                description="Every full step of this many % of extra profit above the start profit changes the distance by 'distance step'.",
                show_if=(("trail_kind", ("profit_steps",)),),
            ),
            ParamSpec(
                "ps_distance_step",
                "float",
                "Steps: distance change per step (%)",
                0.1,
                -99.0,
                99.0,
                ref="static",
                description="Added to the distance for every full profit step (positive widens, negative tightens). Example: start 1 % profit, start distance 0.5 %, profit step 0.2 %, distance step +0.1 %, max 2 % gives 0.5 % at 1 %, 0.6 % at 1.2 %, 0.7 % at 1.4 % and so on up to 2 % at 4 % profit. distance = start distance + floor((profit - start profit) / profit step) x distance step, kept between min and max. The trail level never moves back: a wider distance only makes it rise (a long) more slowly.",
                show_if=(("trail_kind", ("profit_steps",)),),
            ),
            ParamSpec(
                "ps_max_distance",
                "float",
                "Steps: max distance (%)",
                2.0,
                0.01,
                99.0,
                ref="static",
                description="Upper limit of the distance. Must be at least the start distance when the step is positive.",
                show_if=(("trail_kind", ("profit_steps",)),),
            ),
            ParamSpec(
                "ps_min_distance",
                "float",
                "Steps: min distance (%)",
                0.01,
                0.01,
                99.0,
                ref="static",
                description="Lower limit of the distance. Must be at most the start distance when the step is negative.",
                show_if=(("trail_kind", ("profit_steps",)),),
            ),
            ParamSpec(
                "tighten_1_profit",
                "float",
                "Tighten 1: at peak profit (%)",
                0.0,
                0.0,
                1000.0,
                ref="static",
                description="0 = off. Once the best price since arming is this many % in profit, "
                "the distance narrows to 'Tighten 1: distance'.",
            ),
            ParamSpec(
                "tighten_1_trail",
                "float",
                "Tighten 1: distance",
                0.0,
                0.0,
                1e9,
                ref="static",
                description="Same unit as the trail distance (%, price units or ATR multiple); "
                "must be narrower than it.",
            ),
            ParamSpec(
                "tighten_2_profit",
                "float",
                "Tighten 2: at peak profit (%)",
                0.0,
                0.0,
                1000.0,
                ref="static",
                description="0 = off. A second, higher step (must be above step 1).",
            ),
            ParamSpec(
                "tighten_2_trail",
                "float",
                "Tighten 2: distance",
                0.0,
                0.0,
                1e9,
                ref="static",
                description="Narrower than step 1's distance (and the trail distance).",
            ),
            ParamSpec(
                "exit_percent",
                "float",
                "Close at the trail (%)",
                100.0,
                1.0,
                100.0,
                ref="static",
                description="100 = the whole position. Below 100 only that share is closed, "
                "once; the rest is then managed by the stop loss, take profit and signals (the "
                "trail does not arm again for that position).",
            ),
        ),
        inputs=(PortSpec("arm", "bool", "Arm when", required=False),),
        singleton=True,
    ),
)

# Patch 2.4a: the indicator pack's blocks (self-contained in indicators_pack.py)
_NODES = (*_NODES, *indicators_pack.build_nodes(NodeSpec, ParamSpec, PortSpec))
# ---- volume profile POC (Patch 2.5): the definition lives in volume_profile.py ----------------
from . import volume_profile as _volume_profile  # noqa: E402

_NODES = (*_NODES, _volume_profile.node_spec())

# Patch 5.3: the Kronos forecast block (self-contained in kronos.py). Registered here, before the later packs,
# so the blocks that were added after the volume profile keep their place at the end of the palette order.
_NODES = (
    *_NODES,
    *kronos.build_nodes(NodeSpec, ParamSpec, PortSpec, RANGE_PRICE, RANGE_PRICE_DIFF),
)

# Patch 2.4b: the conditions & state blocks (self-contained in conditions_pack.py)
_NODES = (*_NODES, *conditions_pack.build_nodes(NodeSpec, ParamSpec, PortSpec))

# Patch 2.6: the Direction blocks (self-contained in direction_pack.py)
_NODES = (*_NODES, *direction_pack.build_nodes(NodeSpec, ParamSpec, PortSpec))

# Patch 2.4c-1: the execution & risk blocks (self-contained in execution_pack.py)
_NODES = (*_NODES, *execution_pack.build_nodes(NodeSpec, ParamSpec, PortSpec))

NODE_SPECS: dict[str, NodeSpec] = {n.type: n for n in _NODES}
ACTION_TYPES = tuple(n.type for n in _NODES if n.category == "action")
ORDER_ACTION_TYPES = (
    "market_buy",
    "market_sell",
    "close_position",
    direction_pack.ENTER,
    *execution_pack.ORDER_ACTIONS,
)


def catalog_json() -> dict[str, Any]:
    """
    Return the palette document served by `GET /api/nodes`.
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "categories": list(CATEGORIES),
        "port_types": list(PORT_TYPES),
        "intervals": list(INTERVALS),
        "nodes": [n.to_json() for n in _NODES],
    }
