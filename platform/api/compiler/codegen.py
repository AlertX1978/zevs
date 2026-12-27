"""
Deterministic graph -> Python code generator (vetted templates only).

The generated module is a single self-contained file: a `StrategyConfig` subclass, a `Strategy`
subclass and a `create_strategy()` factory, using only NautilusTrader v2 imports plus
`decimal`/`math`/`collections`/`typing`. Every user-controlled value is emitted through `lit()`,
which accepts only validated int/float/bool/str values and renders them with `repr()`; raw user
text is never concatenated into code. Node ids never appear in executable code: variables are
indexed by topological position (`o<index>_<port>`).

Semantics of the generated strategy
-----------------------------------
* Every indicator is fed with `update_raw()` from the evaluated input series, so any series can
  feed any indicator. A node value is `None` until all of its inputs and itself are initialized.
* Conditions/logic propagate `None` ("not ready"); an action fires only on a `True` signal, and
  only once EVERY indicator in the graph is initialized (global warm-up gate).
* Orders are submitted on bar close. Stop loss / take profit / armed trailing exit close the position
  with a market order (not exchange-native stops); since Patch 2.7 they read the live Bybit mark price
  once a second (see "Live exits" below), not the bar high/low of a closed bar.
* `enable_orders=False` turns every order into a log line (dry run).

Variables and Calculus (Patch 2.1/2.2)
--------------------------------------
Expressions are compiled from the parsed tree (`expr.py`) into nested calls of the fixed `_x_*`
helper functions emitted once per module; every name is mapped to a generated identifier
(`o<index>_value`, `self._v<index>`, `self._h<index>_<k>`), never to user text. A `$name` in a
number parameter becomes `self._v<index>` (set from a constant, or from the validated input
parameters, when the strategy is built). Nothing below is emitted for a graph that has no
variables or Calculus, so such graphs compile exactly as before apart from the version number.

Armed Trailing Exit (Patch 2.3)
-------------------------------
A graph with an `armed_trailing_exit` node gets the extra methods in `_TRAIL_HELPERS` and a
trailing-aware `_check_stops`, `_start_exit`, `_exit_step`, `_exit_done` and `_close` (partial
exits keep a quantity). Everything is emitted only for such graphs, so any other graph compiles
exactly as before apart from the version number. Parameters reach the code through `lit()` or the
variable attributes; the arm signal and a `$variable` arm value are the evaluated `o<i>_*` locals.

Volume Profile POC (Patch 2.5)
------------------------------
A graph with a `volume_profile_poc` node gets the `_vp_*` helpers and the `_VolumeProfile` class of
`volume_profile.HELPERS_SOURCE` (builtins only, no new import), one `self._vp<i>` per block, and the
per-bar snippets from `volume_profile.emit_*`. A `precise` block also gets `subscribe_trades` in
`on_start` and an `on_trade` handler. Nothing is emitted for other graphs (version number aside).

Live exits (Patch 2.7)
----------------------
A graph with a stop loss, a take profit or an armed trailing exit also gets the machinery of
`exits.py`. Live (the node), a LINEAR / INVERSE contract subscribes to the Bybit mark price
(`subscribe_mark_prices` / `on_mark_price`); a 1-second timer evaluates the latest mark price against
the stop loss, take profit and trail (arming on profit % / price level, the best price, the level,
the tightening steps and the exit all run on it) and exits with a market order at once, through the
same `_start_exit` path. If no mark price arrived for 10 s the bar-close check (bar high / low)
takes over until it returns; while it is alive the bar close does not test the levels. A backtest
has bars only: the worker sets the `level_exits` option and the same levels rest in the simulated
exchange as reduce-only STOP_MARKET / MARKET_IF_TOUCHED orders that fill at the level (or the open
on a gap). Graphs without these blocks compile as before apart from the version lines.

Volume pre-warm from klines (Patch 2.8)
---------------------------------------
A graph with a Volume Profile POC (rolling or session), a VWAP or an OBV block also gets `vol_plan`,
`vol_set`, `_vol_prewarm` and `_warm_bars`. Live, the trusted node asks `vol_plan(now_ns)` which
instants the blocks need history from, reads whole klines of mixed sizes (Data catalog, Bybit for the
recent gap) and hands them over with `vol_set`; `on_start` feeds only the volume blocks from them
(`_vol_prewarm`) before the normal history request, which then asks for the other blocks' warm-up and
the minutes since the cut-over only. Bars at or before the cut-over (`_vol_cut`) are not fed to the
volume blocks again. Backtests never set a payload (`_vol_cut` stays 0), so they behave as before.
Graphs without such blocks compile as before apart from the version lines.

Native higher-timeframe warm-up (Patch 2.4d-2)
----------------------------------------------------
A multi-timeframe graph (no volume blocks) also gets `native_plan`, `native_set`, `_native_prepare`,
`_warm_feed` and `_native_event`. The trusted node (live) or the backtest runner reads the NATIVE
klines of every longer timeframe (Data catalog, Bybit public klines for the gap) and hands them over
with `native_set`; they are fed into that timeframe's blocks, merged in time order with the base
history, and the timeframe's aggregator ignores base bars up to the last native bar (`_agg_from`),
so the first aggregated bar continues it exactly. During the run the longer bars are still built from
the base series (parity). No payload (every backtest of the goldens, a failed fetch): the code path is
the 2.4d-1 one. Single-timeframe graphs compile as before apart from the version lines.

Execution & risk blocks, part 1 (Patch 2.4c-1)
----------------------------------------------
`execution_pack.py` holds the eight blocks (Partial close %, Reverse position, Cancel open orders,
Risk-based size, Break-even stop, Time exit, Daily loss limit, Max trades per day), their exact
semantics and the static text emitted for them. A graph with a partial close gets the partial-exit
path (`keep`) of the trailing exit, a break-even stop joins the stop step and the level orders of
`exits.py`, the day guards share one ledger that D7 persists (`day_ledger` pseudo block), the entry
guards sit in `_enter` and the risk size is one more mode of `_size`. Nothing is emitted for other
graphs, so they compile as before apart from the version lines.

Kronos forecast (Patch 5.3)
---------------------------
A graph with a `kronos_forecast` block gets the module constant `KRONOS`, the `_kr_*` state and the
methods of `kronos.METHODS`. The module never talks to the forecaster: it keeps the last `lookback`
closed bars, hands a plain list of them to a feed (`kronos_set`, attached by the trusted node, or the
backtest's table) on the bars of its every-N-bars schedule and reads the newest forecast made on an
EARLIER bar back from it. No feed, or any failure: the outputs have no value. Nothing is emitted for
other graphs (version number aside).

Kronos and Volume Profile on any timeframe (Patch D44, compiler v27)
--------------------------------------------------------------------
A Kronos block wired to a port other than the subscribed series gets the module constant `KRONOS_TF` (per block: slot,
interval, its own bar length, and the trigger's bar length when the block is slower than the trigger) and the method set
`kronos.METHODS_TF`; a block slower than the trigger runs on the trigger clock (`_kr_late`) while its window is kept by
`_kr_push` in the function of its own timeframe. A Rolling / Session profile on another timeframe is an ordinary block of
that timeframe's function (own `interval_ns`, no pre-warm cut-over gate); the timeframes of such blocks are seeded from
native klines even when the graph also has pre-warmed volume blocks (`graph._native_seed_slots`), with one merged
`_warm_bars`. A graph that needs none of this compiles to the v26 text apart from the version lines.

Supplementary coins (Patch D45, compiler v28)
---------------------------------------------
A graph with a used `market_bars` block (another coin's bars, at most three) also gets the module constants
`FEEDS` / `FEED_*`, one aggregator list per feed, `_process_tf<10 x feed + slot>` functions for the clocks of
its timeframes (the held values reach the trigger evaluation like those of the longer timeframes of the Bars
block), `on_bar` dispatching on the bar type, the same-instant rule (`_main_in`, a kept main bar and a time
alert) and the history contract (`feeds_plan`, `feeds_set`): all the text is in `feeds.py`. A feed bar never
reaches the traded coin's state. Graphs without such a block compile as before apart from the version lines.

Resting entry orders (Patch 2.4c-2)
-----------------------------------
Limit entry and Stop / breakout entry place ONE resting entry order through `_enter` (`rest=`
argument: the same guards, sizing and conflict rules as a market entry), tracked in `self._rest`
and expired / cancelled by `_rest_tick`; the exact rules are in `execution_pack.py`. The text is
emitted only for graphs that contain one of the two blocks.
"""

from __future__ import annotations

import math
import re
import textwrap
from typing import Any

from . import (
    conditions_pack,
    direction_pack,
    execution_pack,
    exits,
    expr,
    indicators_pack,
    kronos,
    telemetry,
    timeframes,
    volume_profile,
)
from . import feeds as feed_rt
from .graph import MTF_WARMUP_ERROR_BARS, Analysis, GraphNode, graph_hash
from .registry import NODE_SPECS, SCHEMA_VERSION, interval_seconds

COMPILER_VERSION = 30

_SAFE_STR = re.compile(r"^[A-Za-z0-9 _.,:;()+=/-]{0,200}$")

_INDICATOR_CLASSES = {
    "ema": "ExponentialMovingAverage",
    "sma": "SimpleMovingAverage",
    "rsi": "RelativeStrengthIndex",
    "macd": "MovingAverageConvergenceDivergence",
    "bollinger": "BollingerBands",
    "atr": "AverageTrueRange",
    **indicators_pack.CLASSES,  # Patch 2.4a
}


class CodegenError(ValueError):
    """
    Raised when a value cannot be rendered as a safe literal (a validator bug, never user input).
    """


def lit(value: Any) -> str:
    """
    Render a validated value as a Python literal.
    """
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, int):
        return repr(int(value))
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CodegenError("non-finite float literal")
        return repr(float(value))
    if isinstance(value, str):
        if not _SAFE_STR.fullmatch(value):
            raise CodegenError(f"unsafe string literal {value!r}")
        return repr(value)
    raise CodegenError(f"unsupported literal type {type(value).__name__}")


NL = chr(10)


class _Out:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def add(self, text: str = "", indent: int = 0) -> None:
        self.lines.append(("    " * indent + text) if text else "")

    def block(self, text: str, indent: int = 0) -> None:
        for line in textwrap.dedent(text).strip(NL).split(NL):
            if line.strip():
                self.add(line, indent)
            else:
                self.add()


def _source_var(idx: int, port: str) -> str:
    return f"o{idx}_{port}"


# what a built-in name reads in `_process` (fixed text; `bar` is the bar being processed)
_BUILTIN_CODE = {
    "close": "float(bar.close)",
    "open": "float(bar.open)",
    "high": "float(bar.high)",
    "low": "float(bar.low)",
    "volume": "float(bar.volume)",
    "position_qty": "float(self._own_net_qty())",
    "entry_price": "self._entry_px()",
}

_INPUT_HELPERS = """\
INPUT_SPECS = (@@SPECS@@)


def _read_inputs(given):
    # the validated input parameters (name -> float); every value is checked again here, whatever
    # the platform already checked, because this runs inside the live node
    given = dict(given or {})
    values = {}
    for name, default, lo, hi, integer in INPUT_SPECS:
        value = given.pop(name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"input {name}: must be a number")
        value = float(value)
        if value - value != 0.0:
            raise ValueError(f"input {name}: must be a finite number")
        if integer and value != int(value):
            raise ValueError(f"input {name}: must be a whole number")
        if not lo <= value <= hi:
            raise ValueError(f"input {name}: must be between {lo:g} and {hi:g}")
        values[name] = value
    if given:
        raise ValueError("unknown input(s): " + ", ".join(sorted(str(k) for k in given)))
    return values
"""


# ---- Patch 2.3: armed trailing exit ---------------------------------------------------------
# Static method text added to a strategy that has an `armed_trailing_exit` node. All parameters are
# instance attributes set in `__init__` (from `lit()` values or variable attributes).
_TRAIL_HELPERS = """
    def _trail_reset(self) -> None:
        self._trail_key = None
        self.trail_armed = False
        self.trail_spent = False
        self.trail_extreme = None
        self.trail_level = None

    def _trail_distance(self, extreme: float, side: int, entry: float) -> float | None:
        # the trail distance in price units; each tightening step narrows it once the best price
        # since arming is far enough in profit (steps can only narrow it, never widen it)
        value = self._trail_value
        peak = side * (extreme - entry) / entry * 100.0
        for at, to in self._trail_steps:
            if at > 0.0 and to > 0.0 and peak >= at and to < value:
                value = to
        if self._trail_kind == "percent":
            dist = extreme * value / 100.0
        elif self._trail_kind == "absolute":
            dist = value
        else:
            if not self._trail_atr.initialized:
                return None
            dist = value * float(self._trail_atr.value)
        return dist if dist - dist == 0.0 and dist > 0.0 else None

    def _trail_arm_ok(self, entry, side, close, signal, level, value) -> bool:
        kind = self._trail_arm_kind
        if kind == "profit_pct":
            return side * (close - entry) / entry * 100.0 >= self._trail_arm_pct
        if kind == "price_level":
            ok = level is not None and level - level == 0.0 and level > 0.0
            return ok and side * (close - level) >= 0.0
        if kind == "condition":
            return signal is True
        return value is not None and value - value == 0.0 and value != 0.0

    def _trail_step(self, pos, entry, is_long, high, low, close, signal, level, value, mode=0):
        # One bar of the armed trailing exit for the open position. Returns the trail level when
        # this bar touches it (the position must be exited), else None.
        #   mode 0 = a whole bar, 1 = one live mark price (high = low = close = the price),
        #   2 = a bar close while the live mark price owns the exits (only a `condition` /
        #   `variable` trigger arms there; an armed trail is left to the live prices).
        #   Live prices judge the `profit_pct` / `price_level` triggers; a `condition` / `variable`
        #   trigger depends on values that update on bar close, so it is judged there.
        #   not armed: judge the arming trigger on the bar CLOSE; the trail starts next bar
        #   armed:     the best price since arming takes this bar's high (long) / low (short),
        #              the level only ever moves in the favourable direction, then the bar's
        #              low (long) / high (short) is tested against it. Taking the new extreme
        #              first is the protective order: the bar's favourable extreme comes before
        #              its adverse one (long: high before low; short: low before high), so an exit
        #              is never later than on any real intrabar path.
        side = 1 if is_long else -1
        key = (int(pos.ts_opened), side)
        if key != self._trail_key:
            self._trail_reset()  # a new position (or a restart that adopted one): start clean
            self._trail_key = key
        if self.trail_spent:
            return None
        if not self.trail_armed:
            signal_kind = self._trail_arm_kind in ("condition", "variable")
            if (mode == 1 and signal_kind) or (mode == 2 and not signal_kind):
                return None
            if self._trail_arm_ok(entry, side, close, signal, level, value):
                dist = self._trail_distance(close, side, entry)
                if dist is not None:
                    self.trail_armed = True
                    self.trail_extreme = close
                    self.trail_level = close - side * dist
                    where = " (mark)" if mode == 1 else ""
                    self.log.info(
                        f"Trailing exit ARMED{where} at {close}: level {self.trail_level:.8g} "
                        f"(distance {dist:.8g})"
                    )
            return None
        if mode == 2:
            return None
        best = high if is_long else low
        if side * (best - self.trail_extreme) > 0.0:
            self.trail_extreme = best
        dist = self._trail_distance(self.trail_extreme, side, entry)
        if dist is not None:
            candidate = self.trail_extreme - side * dist
            if side * (candidate - self.trail_level) > 0.0:
                self.trail_level = candidate
        worst = low if is_long else high
        if side * (worst - self.trail_level) <= 0.0:
            return self.trail_level
        return None

    def _trail_keep(self, pos, whole: bool):
        # the quantity a partial trailing exit keeps (None = the whole position is closed)
        pct = self._trail_exit_pct
        if pct >= 100.0 or whole:
            return None
        instrument = self.cache.instrument(self._instrument_id)
        if instrument is None:
            return None
        qty = pos.quantity.as_decimal()
        inc = instrument.size_increment.as_decimal()
        part = (qty * Decimal(repr(pct)) / Decimal(100) // inc) * inc
        floor = inc
        minimum = instrument.min_quantity
        if minimum is not None and minimum.as_decimal() > inc:
            floor = minimum.as_decimal()
        if part >= floor and qty - part >= floor:  # never leave an unclosable remainder
            return qty - part
        return None

    def _trail_exit(self, pos, price: float, whole: bool, live: bool = False) -> None:
        # Close the position (or `exit_percent` of it, once) through the normal chunked exit.
        if live and self._dry_dup(pos, "trailing stop (mark 1 s)"):
            return
        keep = self._trail_keep(pos, whole)
        pct = self._trail_exit_pct
        share = "the whole position" if keep is None else f"{pct:g} % of the position"
        if keep is not None:
            self.trail_spent = True  # a partial exit fires once per position
        self.log.info(
            f"Trailing exit hit: level {self.trail_level:.8g}, best price {self.trail_extreme:.8g}; "
            f"closing {share}"
        )
        self._exit_now("trailing stop", price, pos, live, keep, True)
"""


# Patch 2.3b: the `profit_steps` trail distance. Only graphs that use it get this text instead of
# the `_trail_distance` above, so every other graph compiles byte-identically.
_TRAIL_DISTANCE_PROFIT_STEPS = """    def _trail_distance(self, extreme: float, side: int, entry: float) -> float | None:
        # profit_steps: a percent distance of the best price that moves in fixed steps as the best
        # profit since ENTRY grows: start_distance + floor((peak - start_profit) / profit_step) x
        # distance_step, kept between min and max (below the start profit: the start distance).
        # `peak` is taken from the best price seen since the position opened (`_ps_best`, tracked
        # before arming too) or the trail's best price if that is better; it only ever grows, so the
        # distance never shrinks back when price retreats; the caller keeps the level from ever
        # moving against the trade (the level itself trails the best price since arming).
        start_profit, start, step, dstep, lo, hi = self._trail_ps
        top = extreme
        if self._ps_best is not None and side * (self._ps_best - extreme) > 0.0:
            top = self._ps_best
        peak = side * (top - entry) / entry * 100.0
        count = 0
        if peak >= start_profit and step > 0.0:
            count = int((peak - start_profit) / step + 1e-9)
        value = min(max(start + count * dstep, lo), hi)
        dist = extreme * value / 100.0
        return dist if dist - dist == 0.0 and dist > 0.0 else None

"""


def _trail_helpers(profit_steps: bool) -> str:
    if not profit_steps:
        return _TRAIL_HELPERS
    text = _swap(
        _TRAIL_HELPERS,
        "        self.trail_level = None\n\n    def _trail_distance(",
        "        self.trail_level = None\n        self._ps_best = None\n\n    def _trail_distance(",
    )
    # the best price since the position opened, also before the trail is armed (not on a bar close
    # while the live mark price owns the exits: every mark reading is mode 1 and tracked there)
    text = _swap(
        text,
        "            self._trail_key = key\n        if self.trail_spent:\n",
        "            self._trail_key = key\n"
        "        if mode != 2:\n"
        "            seen = high if is_long else low\n"
        "            if self._ps_best is None or side * (seen - self._ps_best) > 0.0:\n"
        "                self._ps_best = seen\n"
        "        if self.trail_spent:\n",
    )
    start = text.index("    def _trail_distance(")
    end = text.index("    def _trail_arm_ok(")
    return text[:start] + _TRAIL_DISTANCE_PROFIT_STEPS + text[end:]


def _with_telemetry(helpers: str, mtf: bool, has_trail: bool, has_be: bool) -> str:
    """
    Patch 4.2 + 4.3: the telemetry methods, the wrappers that report entries, exits and the other
    actions (the original helpers are renamed `<name>_core` and called unchanged), and the hooks in
    `_skip` and `on_order_denied`. Every call is guarded by `self._tele_on`.
    """

    def parts(params: str) -> list[str]:
        out, depth, current = [], 0, ""
        for ch in params:
            depth += ch in "[("
            depth -= ch in "])"
            if ch == "," and depth == 0:
                out.append(current)
                current = ""
            else:
                current += ch
        if current.strip():
            out.append(current)
        return out

    def wrap(text: str, name: str, template: str, required: bool) -> tuple[str, str]:
        """
        Rename `name` to `<name>_core` and return the wrapper (same parameter list) that calls it.
        """
        old = f"    def {name}("
        tail = r"\)( -> [^:\n]+)?:\n"
        found = re.search(re.escape(old) + r"(.*?)" + tail, text, re.S)
        if text.count(old) != 1 or found is None:
            if required:
                raise CodegenError(f"template drift in the telemetry patch: {old!r}")
            return text, ""
        names = [re.match(r"\s*(\w+)", item).group(1) for item in parts(found.group(1))[1:]]  # type: ignore[union-attr]
        sig = f"{old}{found.group(1)}){found.group(2) or ''}:"
        body = (
            template.replace("@@SIG@@", sig)
            .replace("@@CALL@@", ", ".join(names))
            .replace("@@NAME@@", name)
            .replace("@@REST_ARG@@", ", rest" if "rest" in names else "")
        )
        return text.replace(old, f"    def {name}_core("), body

    helpers, text = wrap(helpers, "_enter", telemetry.WRAP_ENTER, True)
    helpers, more = wrap(helpers, "_start_exit", telemetry.WRAP_EXIT, True)
    wrappers = [text, more]
    for name in ("_partial_close", "_reverse", "_place_rest", "_cancel_orders"):
        helpers, more = wrap(helpers, name, telemetry.WRAP_ACTION, False)
        wrappers.append(more)
    levels = []
    if has_trail:
        levels += ['        out["tr"] = self.trail_level', '        out["ta"] = self.trail_armed']
    if has_be:
        levels += ['        out["be"] = self.be_level', '        out["ba"] = self.be_armed']
    has_rest = "    def _rest_cur(" in helpers
    guard = ""
    adjust = ""
    if has_rest:
        guard = NL.join(
            [
                "        if rest is not None and self._rest_cur() is not None:",
                "            return None  # the core moves / replaces / reports the resting order",
                "",
            ]
        )
        adjust = NL.join(
            [
                "        if rest is None:",
                "            cur = self._rest_cur()",
                "            if cur is not None and cur[0].side != side:",
                "                exposure -= self._rest_exposure()  # cancelled by the core: not counted",
                "",
            ]
        )
    text = telemetry.METHODS.replace("@@REST_PARAM@@", ", rest=None" if has_rest else "")
    text = text.replace("@@REST_GUARD@@", guard).replace("@@REST_EXPOSURE@@", adjust)
    text = text.replace("@@LEVELS@@", "".join(line + NL for line in levels)).replace(
        "@@LAST@@", "_eval_ts" if mtf else "_last_ts"
    )
    text += "".join(wrappers)
    skip_def = "    def _skip(self, reason: str, detail: str) -> None:" + NL
    helpers = _swap(helpers, skip_def, skip_def + "        self._tele_skip(reason, detail)" + NL)
    denied = '        self.log.error(f"Order DENIED: {event.reason}")' + NL
    helpers = _swap(helpers, denied, denied + "        self._tele_denied(event)" + NL)
    return helpers + text


def _swap(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise CodegenError(f"template drift in the trailing exit patch: {old!r}")
    return text.replace(old, new)


def _with_keep(helpers: str) -> str:
    """
    The static helper text with partial exits (`keep`): an exit that closes all but a quantity,
    through the same chunked reduce-only path. Used by the trailing exit (Patch 2.3) and by Partial
    close % (Patch 2.4c-1).
    """
    swap = _swap
    helpers = swap(
        helpers,
        "        return self._own_net_qty() == 0 and self._pending_reduce() == 0\n",
        "        keep = self._exit_keep\n"
        "        if keep is not None:  # partial exit: done once only `keep` is left\n"
        "            return abs(self._own_net_qty()) <= keep and self._pending_reduce() == 0\n"
        "        return self._own_net_qty() == 0 and self._pending_reduce() == 0\n",
    )
    helpers = swap(
        helpers,
        "    def _start_exit(self, reason: str, price: float) -> None:\n",
        "    def _start_exit(self, reason: str, price: float, keep: Decimal | None = None) -> None:\n",
    )
    helpers = swap(
        helpers,
        "            self._close(reason, price)  # logs only\n",
        "            self._close(reason, price, keep=keep)  # logs only\n",
    )
    helpers = swap(
        helpers,
        "            self._exit_reason = reason\n"
        "            self._exit_alerts_left = 120\n"
        "            self._exit_stall_logged = False\n",
        "            self._exit_reason = reason\n"
        "            self._exit_keep = keep\n"
        "            self._exit_alerts_left = 120\n"
        "            self._exit_stall_logged = False\n"
        "        elif keep is None:\n"
        "            self._exit_keep = None  # a full exit overrides a partial one\n",
    )
    helpers = swap(
        helpers,
        "        if self._exit_done():\n"
        "            self._exit_reason = None\n"
        "            return\n"
        "        self._close(self._exit_reason, price)\n",
        "        if self._exit_done():\n"
        "            self._exit_reason = None\n"
        "            self._exit_keep = None\n"
        "            return\n"
        "        self._close(self._exit_reason, price, keep=self._exit_keep)\n",
    )
    helpers = swap(
        helpers,
        "    def _close(self, reason: str, price: float, limit: int | None = MAX_CLOSE_ORDERS_PER_BAR) -> bool:\n",
        "    def _close(\n"
        "        self,\n"
        "        reason: str,\n"
        "        price: float,\n"
        "        limit: int | None = MAX_CLOSE_ORDERS_PER_BAR,\n"
        "        keep: Decimal | None = None,\n"
        "    ) -> bool:\n",
    )
    helpers = swap(
        helpers,
        "        if (self._max_order_notional is None or instrument is None or price <= 0) and not too_big:\n"
        "            if self._exit_wait > 0:",
        "        if keep is None and (\n"
        "            (self._max_order_notional is None or instrument is None or price <= 0)\n"
        "            and not too_big\n"
        "        ):\n"
        "            if self._exit_wait > 0:",
    )
    helpers = swap(
        helpers,
        "        increment = instrument.size_increment.as_decimal()\n"
        "        if self._max_order_notional is None or price <= 0:\n"
        "            chunk = order_max\n",
        "        if instrument is None:\n"
        "            return False\n"
        "        increment = instrument.size_increment.as_decimal()\n"
        "        if self._max_order_notional is None or price <= 0:\n"
        "            # a partial exit without an order limit: one order\n"
        "            chunk = order_max if order_max is not None else Decimal(10) ** 12\n",
    )
    helpers = swap(
        helpers,
        "            remaining = pos.quantity.as_decimal()\n            covered",
        "            remaining = pos.quantity.as_decimal()\n"
        "            if keep is not None:\n"
        "                remaining = max(remaining - keep, Decimal(0))\n"
        "            covered",
    )
    return helpers


def _with_trailing(helpers: str, stops: str = exits.TRAIL_STOPS, profit_steps: bool = False) -> str:
    """
    The static helper text with the Patch 2.3 changes: partial exits (`keep`), the trailing-aware
    `_check_stops` and the trail methods. Only used for graphs with an `armed_trailing_exit`.
    `stops` is the stop step (`exits.TRAIL_STOPS`, or the same with the break-even stop).
    """
    helpers = _with_keep(helpers)
    start = helpers.index("    def _check_stops(self, bar: Bar) -> None:\n")
    end = helpers.index("    def _equity(self, instrument)")
    return (
        helpers[:start] + stops.lstrip("\n") + "\n" + helpers[end:] + _trail_helpers(profit_steps)
    )


def _emit_vol_prewarm(
    out: _Out,
    nodes: dict[str, GraphNode],
    params: dict[str, dict[str, Any]],
    index: dict[str, int],
    vol_nodes: list[str],
    persisted: list[tuple[int, str]],
    second: bool,
    native: bool = False,
) -> None:
    """
    Patch 2.8: `vol_plan`, `vol_set`, `_vol_prewarm` and `_warm_bars` (class body, indent 1).

    `vol_plan(now_ns)` is pure: the cut-over instant and the first instant each block needs klines
    from. The cut-over lies BEFORE the history the other blocks replay (`now - 2 s - HIST_BACK_NS`,
    and before the stored state's bar of the D7 blocks, floored to `VOL_UNIT_NS`), so every history
    bar after it feeds the volume blocks normally; the few bars at or before it give those blocks
    "no value" (never a frozen one). `_vol_prewarm` runs once in `on_start`, before the history
    request: it feeds ONLY the volume blocks (profiles through `add_kline`, VWAP / OBV through
    `update_raw`, from the kline's typical price / close and volume) and records the cut-over;
    bars at or before it are not fed to those blocks again (see the gates in `_process`).
    """
    day_ns = indicators_pack.DAY_NS
    needs_day = any(nodes[nid].type in indicators_pack.VOLUME_TYPES for nid in vol_nodes)
    starts: list[str] = []
    feeds: list[str] = []
    for nid in vol_nodes:
        i = index[nid]
        t = nodes[nid].type
        if t == volume_profile.NODE_TYPE:
            starts.append(f"self._vp{i}.prewarm_start(cut)")
            feeds += [
                f"if open_ns >= s{i}:",
                f"    self._vp{i}.add_kline(open_ns, k_high, k_low, k_close, k_volume, "
                f"max(1, size_ns // self._vp{i}.interval_ns))",
            ]
        else:
            if "day" not in starts:
                starts.append("day")
            feeds.append("if open_ns >= day:")
            if t == "vwap" and params[nid].get("reset") == "day":
                feeds += [
                    f"    _vd = (open_ns + size_ns - 1) // {day_ns}",
                    f"    if _vd != self._vd{i}:",
                    f"        self._vd{i} = _vd",
                    f"        self._i{i}.reset()",
                ]
            if t == "vwap":
                feeds.append(
                    f"    self._i{i}.update_raw((k_high + k_low + k_close) / 3.0, k_volume)"
                )
            else:
                feeds.append(f"    self._i{i}.update_raw(k_close, k_volume)")
    out.add("def vol_plan(self, now_ns: int) -> dict:", 1)
    out.add(
        "# Patch 2.8: what the volume blocks want pre-warmed (pure; the trusted node calls it)", 2
    )
    out.add("cut = (now_ns - 2_000_000_000 - HIST_BACK_NS) // VOL_UNIT_NS * VOL_UNIT_NS", 2)
    if persisted:  # Patch D7: the history must reach the stored bar, so the cut-over lies before it
        out.add("if self._pst_ts:", 2)
        out.add("cut = min(cut, self._pst_ts // VOL_UNIT_NS * VOL_UNIT_NS)", 3)
    if needs_day:
        out.add(f"day = (cut - 1) // {day_ns} * {day_ns}", 2)
    out.add(f"return {{'unit_ns': VOL_UNIT_NS, 'cut_ns': cut, 'starts': [{', '.join(starts)}]}}", 2)
    out.add()
    out.add("def vol_set(self, payload) -> None:", 1)
    out.add("self._vol_payload = payload", 2)
    out.add()
    out.add("def _vol_prewarm(self) -> None:", 1)
    out.add("payload, self._vol_payload = self._vol_payload, None", 2)
    out.add("if not payload:", 2)
    out.add("return", 3)
    out.add("began = self.clock.timestamp_ns()", 2)
    out.add("cut = int(payload['cut_ns'])", 2)
    if needs_day:
        out.add(f"day = (cut - 1) // {day_ns} * {day_ns}", 2)
    names = []
    for nid in vol_nodes:
        if nodes[nid].type == volume_profile.NODE_TYPE:
            out.add(f"s{index[nid]} = self._vp{index[nid]}.prewarm_start(cut)", 2)
            names.append(f"s{index[nid]}")
        elif "day" not in names:
            names.append("day")
    # a rolling window of sub-minute candles starts inside a minute: the first kline may open up to
    # one unit later (the window is then a few candles short until they arrive)
    out.add(f"if int(payload['from_ns']) - min([{', '.join(names)}]) >= VOL_UNIT_NS:", 2)
    out.add("self.log.warning('Volume pre-warm skipped: it starts after the window needed')", 3)
    out.add("return", 3)
    if not second:  # the history must reach back to the pre-warm's end, or candles would be lost
        out.add("if self._vol_need(cut) + 5 > max(WARMUP_BARS + 5, VOL_HIST_CAP):", 2)
        out.add("self.log.warning(", 3)
        out.add(
            "'Volume pre-warm skipped: it ends too long ago for the history to cover the gap'", 4
        )
        out.add(")", 3)
        out.add("return", 3)
    out.add("klines = payload['klines']", 2)
    out.add("for open_ns, size_ns, k_open, k_high, k_low, k_close, k_volume in klines:", 2)
    for line in feeds:
        out.add(line, 3)
    out.add("self._vol_cut = cut", 2)
    out.add("self.log.info(", 2)
    out.add("f\"Volume pre-warm: {payload['summary']}; fed {len(klines)} klines in \"", 3)
    out.add('f"{(self.clock.timestamp_ns() - began) / 1e9:.2f} s"', 3)
    out.add(")", 2)
    out.add()
    if not second:
        out.add("def _vol_need(self, cut: int) -> int:", 1)
        out.add(
            "# history bars that reach back from now to the pre-warm's cut-over (and the D7 state)",
            2,
        )
        out.add("now = self.clock.timestamp_ns()", 2)
        out.add("base = int(self._bar_type.spec.get_interval_ns())", 2)
        out.add("need = max(WARMUP_BARS_OTHER, (now - cut) // base + 2)", 2)
        if persisted:
            out.add("if self._pst_ts:", 2)
            out.add("need = max(need, (now - self._pst_ts) // base + 2)", 3)
        out.add("return need", 2)
        out.add()
        out.add("def _warm_bars(self) -> int:", 1)
        if native:
            # Patch D44: the kline pre-warm (volume blocks) and the native seeds (a Kronos block / a
            # profile on another timeframe) in one graph: each shortens the history on its own, and
            # the request must reach what BOTH leave to the base history
            out.block(
                """
        # history to request (Patch 2.8 + 2.4d-2 + D44): all of it when nothing was pre-warmed, what
        # reaches the pre-warm cut-over / the first native cut-over when one of them worked, the
        # longer of the two when both did
        now = self.clock.timestamp_ns()
        if not self._native:
            if self._vol_cut <= 0:
                return WARMUP_BARS + 5
            return self._vol_need(self._vol_cut) + 5
        back = (now - min(self._native_cuts.values())) // BASE_INTERVAL_NS
        if self._vol_cut <= 0:
            return max(NATIVE_BASE_BARS, back + 2) + 5
        need = max(
            NATIVE_BASE_BARS_OTHER, back + 2, (now - self._vol_cut) // BASE_INTERVAL_NS + 2
        )""",
                2,
            )
            if persisted:
                out.add("if self._pst_ts:", 2)
                out.add("need = max(need, (now - self._pst_ts) // BASE_INTERVAL_NS + 2)", 3)
            out.add("return need + 5", 2)
        else:
            out.add(
                "# history to request: all of it, or after a kline pre-warm what reaches the cut-over",
                2,
            )
            out.add("if self._vol_cut <= 0:", 2)
            out.add("return WARMUP_BARS + 5", 3)
            out.add("return self._vol_need(self._vol_cut) + 5", 2)
        out.add()


def generate(analysis: Analysis) -> str:
    """
    Generate the strategy module source for a valid `analysis`.
    """
    if not analysis.ok:
        raise CodegenError("cannot generate code for an invalid graph")
    assert analysis.graph is not None
    nodes: dict[str, GraphNode] = {n.id: n for n in analysis.graph.nodes}
    order = [nid for nid in analysis.order if nid in analysis.used]
    index = {nid: i for i, nid in enumerate(order)}
    edge_to: dict[tuple[str, str], tuple[str, str]] = {
        (e.target, e.target_port): (e.source, e.source_port) for e in analysis.graph.edges
    }

    def input_var(nid: str, port: str) -> str:
        src, src_port = edge_to[(nid, port)]
        return _source_var(index[src], src_port)

    types = {nid: n.type for nid, n in nodes.items()}  # Patch 2.6 branch tracing
    info = analysis.info
    ghash = graph_hash(analysis)
    # Patch 2.4d-1: a Bars block with several timeframes. `mtf` is False for every other graph and
    # all the code below then produces exactly what it produced before.
    mtf = "timeframes" in info
    bars_params = next(analysis.params[n.id] for n in nodes.values() if n.type == "bars")
    clocks: dict[str, int] = timeframes.compute_clocks(analysis) if mtf else {}
    trig_slot = timeframes.trigger_slot(bars_params) if mtf else 1
    base_slot = timeframes.base_slot(bars_params) if mtf else 1
    tf_ns = {
        t["slot"]: interval_seconds(t["interval"]) * 1_000_000_000
        for t in info.get("timeframes", [])
    }
    # Patch D45: supplementary coins (Market bars blocks). Their timeframes have the clocks 10 x feed + slot
    feed_rows: list[dict[str, Any]] = list(info.get("feeds", []))
    feed_of_node = {f.node_id: f for f in analysis.feeds}
    feed_tf_label: dict[int, str] = {}
    for fr in feed_rows:
        for t in fr["timeframes"]:
            tf_ns[t["clock"]] = interval_seconds(t["interval"]) * 1_000_000_000
            feed_tf_label[t["clock"]] = t["interval"]
    sizing_types = ("position_size", execution_pack.RISK_SIZE)  # risk-category size sources
    risk: dict[str, dict[str, Any]] = {
        n.type: analysis.params[n.id]
        for n in nodes.values()
        if NODE_SPECS[n.type].category == "risk" and n.type not in sizing_types
    }
    risk_id = {
        n.type: n.id
        for n in nodes.values()
        if NODE_SPECS[n.type].category == "risk" and n.type not in sizing_types
    }
    trail_id = risk_id.get("armed_trailing_exit")  # Patch 2.3
    trail = analysis.params[trail_id] if trail_id else None
    # Patch 2.7: live exits. True for a graph with a stop loss, a take profit or a trailing exit;
    # every hook below emits nothing otherwise (version lines aside)
    # Patch 2.4c-1: a break-even stop is a stop-type exit too, so it brings the same machinery
    be = risk.get(execution_pack.BREAK_EVEN)
    te = risk.get(execution_pack.TIME_EXIT)
    dl = risk.get(execution_pack.DAILY_LOSS)
    mt = risk.get(execution_pack.MAX_TRADES)
    ledger = dl is not None or mt is not None  # the day guards share one persisted ledger
    has_exits = "stop_loss" in risk or "take_profit" in risk or trail is not None or be is not None
    live_level = "None"  # the arm level a live mark tick reads (price_level trigger)

    # Patch 2.4d-1: which timeframes need their own evaluation function, and which values they hand
    # to the trigger evaluation (outputs of a foreign-clock block read by a block of another clock)
    def src_clock(src: str, port: str) -> int:
        if nodes[src].type == timeframes.FEED_TYPE:  # Patch D45
            return feed_of_node[src].clock(timeframes.port_slot(port) or 1)
        return (timeframes.port_slot(port) or 1) if nodes[src].type == "bars" else clocks[src]

    # Patch D44: a Kronos block on a timeframe slower than the trigger runs on the trigger clock (it only
    # looks its forecast up there) while its window is kept by the function of its OWN timeframe
    late_kr = {
        r["node_id"]: r for r in info.get("kronos", []) if r.get("late") and mtf
    }  # node id -> info row
    foreign_slots: list[int] = []
    held: list[tuple[str, str]] = []
    if mtf:
        foreign_slots = sorted(
            {clocks[n] for n in order if clocks[n] not in (timeframes.NEUTRAL, trig_slot)}
            | {
                src_clock(e.source, e.source_port)
                for e in analysis.graph.edges
                if e.source in index
                and e.target in index
                and e.target not in late_kr
                and src_clock(e.source, e.source_port) not in (timeframes.NEUTRAL, trig_slot)
            }
            | {int(r["slot"]) for r in late_kr.values()}
        )
        held = sorted(
            {
                (e.source, e.source_port)
                for e in analysis.graph.edges
                if e.source in index
                and e.target in index
                and e.target not in late_kr
                and src_clock(e.source, e.source_port) != clocks[e.target]
                and src_clock(e.source, e.source_port) not in (timeframes.NEUTRAL, trig_slot)
            }
        )
    agg_slots = [
        sl
        for sl in sorted({trig_slot, *foreign_slots})
        if mtf and sl != base_slot and not timeframes.is_feed_clock(sl)
    ]  # timeframes built by an aggregator (the base series is the subscribed one)
    main_foreign = [sl for sl in foreign_slots if not timeframes.is_feed_clock(sl)]
    feed_foreign = [sl for sl in foreign_slots if timeframes.is_feed_clock(sl)]
    # Patch D45: per feed, the clock of its base series and the timeframes built from it
    feed_base_clock = {
        fr["index"]: feed_of_node[fr["node_id"]].clock(feed_of_node[fr["node_id"]].base)
        for fr in feed_rows
    }
    feed_built: dict[int, list[tuple[int, int]]] = {
        fr["index"]: [
            (c, tf_ns[c])
            for c in feed_foreign
            if c // timeframes.FEED_CLOCK_BASE == fr["index"] and c != feed_base_clock[fr["index"]]
        ]
        for fr in feed_rows
    }

    # Patch 2.4d-2: the timeframes warmed from native klines (none for single-timeframe graphs and
    # for graphs with volume blocks, which keep the aggregated warm-up)
    native_slots: list[dict[str, Any]] = []
    if mtf and info["native_warmup"]["enabled"]:
        by_slot = {t["slot"]: t for t in info["native_warmup"]["slots"]}
        native_slots = [by_slot[sl] for sl in agg_slots if sl in by_slot]
    native = bool(native_slots)

    def held_attr(src: str, port: str) -> str:
        return f"self._f{index[src]}_{port}"

    # ---- Patch 2.1/2.2: variables, `$name` parameters, expressions ---------------------------
    refs = analysis.refs
    var_attr = {
        name: f"self._v{index[v.node_id]}"
        for name, v in analysis.variables.items()
        if v.node_id in index and v.kind in ("constant", "input")
    }

    def sval(nid: str, pname: str, as_int: bool = False) -> str:
        """
        A parameter as Python source: the literal, or the variable attribute set at construction.
        """
        ref = refs.get((nid, pname))
        if ref is None:
            return lit(analysis.params[nid][pname])
        return f"int({var_attr[ref]})" if as_int else var_attr[ref]

    def risk_lit(rtype: str, pname: str, absent: str) -> str:
        if rtype not in risk:
            return absent
        if (risk_id[rtype], pname) in refs:
            return absent  # the value is read from a variable when the strategy is built
        return lit(risk[rtype][pname])

    pc_ids = [nid for nid in order if nodes[nid].type == execution_pack.PARTIAL_CLOSE]
    rv_ids = [nid for nid in order if nodes[nid].type == execution_pack.REVERSE]
    cx_ids = [nid for nid in order if nodes[nid].type == execution_pack.CANCEL]
    rs_ids = [nid for nid in order if nodes[nid].type == execution_pack.RISK_SIZE]
    rest_ids = [nid for nid in order if nodes[nid].type in execution_pack.REST_TYPES]
    expr_nodes = [nid for nid in order if nid in analysis.exprs]
    math_names = ["exp", "log", "sqrt"] if expr_nodes else []  # what the helper functions use
    uses_entry_px = any("entry_price" in analysis.exprs[nid].builtins for nid in expr_nodes)
    state_vars = [
        v for v in analysis.variables.values() if v.kind == "state" and v.node_id in index
    ]
    declared_inputs: list[dict[str, Any]] = list(info.get("inputs", []))
    # a position adopted at start (restart, resume, new deployment) seeds the `entry_price` state;
    # a backtest starts flat, so this never runs there
    seed = "".join(
        f"        if adopted:\n            self._s{index[v.node_id]} = float(adopted[0].avg_px_open)\n"
        for v in state_vars
        if v.state == "entry_price"
    )
    if trail is not None:  # the trail state is not persisted: say so when a position is adopted
        # Patch 2.7: a profit / price-level trigger is judged on the live mark price
        when = (
            "on the live mark price (checked once a second)"
            if trail["arm_kind"] in ("profit_pct", "price_level")
            else "on a bar close"
        )
        seed += (
            "        if adopted:\n"
            "            self.log.warning(\n"
            '                "Armed trailing exit: state is not persisted; the trail starts "\n'
            '                "DISARMED for the adopted position and arms again only when its "\n'
            f'                "trigger ({trail["arm_kind"]}) holds {when}"\n'
            "            )\n"
        )

    if be is not None:  # Patch 2.4c-1: the break-even state is not persisted either
        seed += (
            "        if adopted:\n"
            "            self.log.warning(\n"
            '                "Break-even stop: state is not persisted; it starts DISARMED for the "\n'
            '                "adopted position and arms again when its profit reaches the trigger "\n'
            '                "(checked on the live mark price once a second)"\n'
            "            )\n"
        )
    if dl is not None:  # realised PnL already in an adopted position is not today's result
        seed += (
            "        if adopted:\n"
            "            for _pos in adopted:\n"
            "                self._dl_last[str(_pos.id)] = self._dl_money(_pos.realized_pnl) or 0.0\n"
        )

    if rest_ids:  # Patch 2.4c-2: entry orders left resting by a previous run are cancelled
        seed += "        self._rest_on_start()\n"

    kr_rows: list[dict[str, Any]] = list(info.get("kronos", []))  # Patch 5.3
    # Patch 2.5: Volume Profile POC blocks (their runtime is emitted only for graphs that use one)
    vp_nodes = [nid for nid in order if nodes[nid].type == volume_profile.NODE_TYPE]
    vp_precise = [nid for nid in vp_nodes if analysis.params[nid]["mode"] == "precise"]
    # Patch 2.8: the blocks a live start pre-warms from klines (rolling / session profiles, VWAP, OBV)
    vol_nodes = [
        nid
        for nid in order
        if (
            nodes[nid].type in indicators_pack.VOLUME_TYPES
            # Patch D45: VWAP / OBV on another coin are fed with that coin's own bars (never pre-warmed)
            and not (mtf and timeframes.is_feed_clock(clocks[nid]))
        )
        or (
            nodes[nid].type == volume_profile.NODE_TYPE
            and nid not in vp_precise
            # Patch D44: a profile on another timeframe is fed with the real candles of that timeframe
            # (native warm-up), not pre-warmed from klines
            and (not mtf or clocks[nid] == trig_slot)
        )
    ]
    vol_start = "        self._vol_prewarm()\n" if vol_nodes else ""
    vp_start = ""  # first thing in on_start's subscription block: the profiles need the tick first
    if vp_nodes:
        vp_start = "        _vp_inst = self.cache.instrument(self._instrument_id)\n"
        for nid in vp_nodes:
            vp_feed = (
                clocks[nid] // timeframes.FEED_CLOCK_BASE
                if mtf and timeframes.is_feed_clock(clocks[nid])
                else 0
            )
            if vp_feed:  # Patch D45: a profile on another coin's candles uses THAT coin's tick
                # (a flatten-only start ignores the other coins: they may not even be in the cache)
                vp_start += "        if not self._fd_skip:\n"
                vp_start += f"            _vp_inst{vp_feed} = self.cache.instrument(self._fd_ids[{vp_feed}])\n"
            for line in volume_profile.emit_start(index[nid], tf_ns[clocks[nid]] if mtf else None):
                if vp_feed:
                    line = line.replace("_vp_inst.", f"_vp_inst{vp_feed}.")
                    vp_start += f"            {line}\n"
                else:
                    vp_start += f"        {line}\n"
        if vp_precise:  # exact volume at price: every trade tick of the instrument (live only)
            vp_start += "        self.subscribe_trades(self._instrument_id)\n"

    indicator_classes = {
        _INDICATOR_CLASSES[n.type] for n in nodes.values() if n.type in _INDICATOR_CLASSES
    }
    if trail is not None and trail["trail_kind"] == "atr":
        indicator_classes.add(_INDICATOR_CLASSES["atr"])
    used_indicators = sorted(indicator_classes)
    # Patch D7: the state blocks whose state the trusted node saves and restores (none: nothing emitted)
    persisted = [
        (index[nid], nodes[nid].type)
        for nid in order
        if nodes[nid].type in conditions_pack.TYPES
        and conditions_pack.persistent(nodes[nid].type, analysis.params[nid])
    ]
    # Patch 2.4c-1: the day guards' ledger is saved through the same export_state / import_state
    persisted_all = [*persisted, *([(-1, conditions_pack.LEDGER)] if ledger else [])]
    out = _Out()
    out.block(
        f'''
"""
Generated by the visual strategy compiler v{COMPILER_VERSION}. DO NOT EDIT.

Deterministic output of the graph below; recompile instead of editing. The deployment pipeline
refuses any module whose SHA-256 does not match the one recorded at compile time.
"""

# graph_sha256: {ghash}
# compiler_version: {COMPILER_VERSION}
# schema_version: {SCHEMA_VERSION}
'''
    )
    out.add("from __future__ import annotations")
    out.add()
    out.add("from decimal import Decimal")
    if math_names:
        out.add(f"from math import {', '.join(sorted(math_names))}")
    out.add()
    out.add("from nautilus_trader.config import StrategyConfig")
    if used_indicators:
        out.add("from nautilus_trader.indicators import (")
        for name in used_indicators:
            out.add(f"{name},", 1)
        out.add(")")
    out.add("from nautilus_trader.model import (")
    for name in ("Bar", "BarType", "InstrumentId", "OrderSide", "PriceType", "StrategyId"):
        out.add(f"{name},", 1)
    out.add(")")
    out.add("from nautilus_trader.trading import Strategy")
    out.add()
    out.add(f"GRAPH_SHA256 = {lit(ghash)}")
    out.add(f"COMPILER_VERSION = {COMPILER_VERSION}")
    out.add(f"INSTRUMENT_ID = {lit(info['instrument_id'])}")
    out.add(f"BAR_TYPE = {lit(info['bar_type'])}")
    warm_cap = MTF_WARMUP_ERROR_BARS if info.get("needs_node") else None  # Patch D44
    warm_full = int(info["warmup_bars"])
    if warm_cap is not None and warm_full > warm_cap:
        # a strategy with a block on another timeframe is compiled although the aggregated fallback
        # (when the native klines cannot be had) would need more history than any start may request:
        # the request is capped at the old limit and the blocks have no value until their windows fill
        out.add(
            f"WARMUP_BARS = {warm_cap}  # capped: the full aggregated warm-up is {warm_full} bars"
        )
        out.add(f"WARMUP_FULL_BARS = {warm_full}")
    else:
        out.add(f"WARMUP_BARS = {lit(warm_full)}")
    if vol_nodes:  # Patch 2.8
        unit_ns = interval_seconds(info["interval"]) * 1_000_000_000
        if info["second_bars"]:  # the finest kline is 1 minute
            unit_ns = math.lcm(unit_ns, 60_000_000_000)
        if mtf and any(nodes[nid].type == volume_profile.NODE_TYPE for nid in vol_nodes):
            unit_ns = math.lcm(unit_ns, tf_ns[trig_slot])  # the profiles run on the trigger bars
        out.add(
            f"VOL_UNIT_NS = {unit_ns}  # pre-warm klines are whole multiples of this; the cut-over is aligned to it"
        )
        out.add(
            f"WARMUP_BARS_OTHER = {lit(min(int(info['warmup_bars_other']), warm_cap or 10**12))}"
            "  # history the other blocks need"
        )
        back = (
            0
            if info["second_bars"]
            else min(int(info["warmup_bars_other"]), warm_cap or 10**12)
            * (interval_seconds(info["interval"]) * 1_000_000_000)
        )
        out.add(
            f"HIST_BACK_NS = {back}  # the pre-warm ends this long before the history it leaves"
        )
        out.add("VOL_HIST_CAP = 10085  # the largest history request the old code could make")
    if persisted:
        # state blocks run on the trigger clock, so consecutive stored bars are one TRIGGER bar apart
        gap = conditions_pack.restore_gap_ns(
            interval_seconds(info.get("trigger_interval", info["interval"])),
            bool(info["second_bars"]),
        )
        out.add(
            f"RESTORE_MAX_GAP_NS = {gap}  # stored state is trusted only across a gap this short"
        )
    if kr_rows:  # Patch 5.3
        for line in kronos.module_constants(kr_rows, lit):
            out.add(line)
        if feed_rows:  # Patch D45: per block, the coin and series it reads (for the node's hub)
            src = ", ".join(
                f"{lit(r['index'])}: ({lit(r['instrument_id'])}, {lit(r['bar_type'])})"
                for r in kr_rows
            )
            out.add(
                f"KRONOS_SRC = {{{src}}}  # block index -> (instrument, bar type of its series)"
            )
    out.add(f"PLACES_ORDERS = {lit(bool(info['places_orders']))}")
    out.add("MAX_CLOSE_ORDERS_PER_BAR = 5  # keeps chunked exits under the risk engine submit rate")
    out.add("SKIP_LOG_INTERVAL_NS = 3_600_000_000_000  # one skipped-entry WARNING per reason/hour")
    info_reasons = (
        "('max_position_reached', 'reverse_flat')" if rv_ids else "('max_position_reached',)"
    )
    if rest_ids:  # Patch 2.4c-2: an entry order already resting / a trigger in the market
        info_reasons = (
            info_reasons.rstrip(",)").rstrip()
            + ", 'resting_entry', 'rest_trigger_in_market', 'rest_level_invalid', 'rest_price_in_market')"
        )
    out.add(f"SKIP_INFO_REASONS = {info_reasons}  # expected, not a mis-sized strategy")
    # Patch 4.2 + 4.3: strategy telemetry (off unless the config says so; see telemetry.py)
    out.add(f"TELE_MAX_BYTES = {telemetry.MAX_BYTES}  # one bar or event message, JSON text")
    out.add(
        f"TELE_META_MAX_BYTES = {telemetry.META_MAX_BYTES}  # the block table message, JSON text"
    )
    out.add(
        f"TELE_META_ACTION_ROWS = {telemetry.META_ACTION_ROWS}  # action rows the Monitor reads"
    )
    out.add(f"TELE_MIN_GAP_NS = {telemetry.MIN_GAP_NS}  # a bar message at most this often")
    out.add(
        f"TELE_META_EVERY = {telemetry.META_EVERY}  # the block tables are repeated every N bars"
    )
    out.add(f"TELE_META_GAP_NS = {telemetry.META_GAP_NS}  # ... and at least this often")
    out.add(f"TELE_MAX_EVENTS = {telemetry.MAX_EVENTS_PER_BAR}  # event messages per bar")
    out.add(
        f"TELE_BAR_S = {interval_seconds(info.get('trigger_interval', info['interval']))}"
        "  # length of the evaluated bar"
    )
    tele_at = len(out.lines)  # TELE_BLOCKS / TELE_ACTIONS are inserted here once the graph is known
    out.add(f"GRAPH_STOP_LOSS_PCT = {risk_lit('stop_loss', 'percent', 'None')}")
    out.add(f"GRAPH_TAKE_PROFIT_PCT = {risk_lit('take_profit', 'percent', 'None')}")
    out.add(f"GRAPH_MAX_POSITION = {risk_lit('max_position', 'qty', 'None')}")
    out.add(f"GRAPH_COOLDOWN_BARS = {risk_lit('cooldown', 'bars', '0')}")
    if ledger:  # Patch 2.4c-1
        out.add(f"DAY_NS = {execution_pack.DAY_NS}  # a day (UTC) is the clock's time // DAY_NS")
    if te is not None or rest_ids:
        trig_ns = interval_seconds(info.get("trigger_interval", info["interval"])) * 1_000_000_000
        out.add(f"TE_INTERVAL_NS = {trig_ns}  # the bar length of the strategy's clock")
    if has_exits:  # Patch 2.7
        out.add(
            "MARK_PRODUCTS = ('LINEAR', 'INVERSE')  # the Bybit products that stream a mark price"
        )
        for line in exits.CONSTANTS.split(NL):
            out.add(line)
    if mtf:  # Patch 2.4d-1
        base_tf = info["interval"]
        out.add(f"BASE_INTERVAL_NS = {lit(interval_seconds(base_tf) * 1_000_000_000)}")
        out.add(
            f"BASE_BAR_SUFFIX = {lit(f'-{base_tf}-LAST-')}  # the only series this graph accepts"
        )
        out.add(
            f"TRIGGER_SLOT = {lit(trig_slot)}  # rules and actions run on this timeframe's bars"
        )
        out.add(f"BASE_SLOT = {lit(base_slot)}  # the subscribed (shortest) timeframe")
        out.add(
            "TIMEFRAMES = ("
            + ", ".join(
                f"({lit(t['slot'])}, {lit(t['interval'])}, {lit(tf_ns[t['slot']])})"
                for t in info["timeframes"]
            )
            + ",)"
        )
        if feed_rows:  # Patch D45
            for line in feed_rt.module_constants(
                feed_rows,
                feed_built,
                feed_base_clock,
                interval_seconds(info["interval"]) * 1_000_000_000,
                lit,
                not info["second_bars"],
            ):
                out.add(line)
        if native:  # Patch 2.4d-2
            out.add(
                f"NATIVE_BASE_BARS = {lit(int(info['native_warmup']['base_bars']))}"
                "  # base bars of history the base series needs on its own"
            )
            if (
                vol_nodes and not info["second_bars"]
            ):  # Patch D44: pre-warm and native seeds combined
                out.add(
                    f"NATIVE_BASE_BARS_OTHER = {lit(int(info['native_warmup']['base_bars_other']))}"
                    "  # ... without the pre-warmed volume blocks"
                )
            out.add(
                "NATIVE_SLOTS = ("
                + ", ".join(
                    f"({lit(t['slot'])}, {lit(tf_ns[t['slot']])}, {lit(int(t['bars']))})"
                    for t in native_slots
                )
                + ",)  # (slot, bar length ns, native bars needed)"
            )
            out.add("NATIVE_MARGIN = 2  # klines requested beyond the need")
            out.add(
                "NATIVE_HIST_CAP = 5000  # a live payload older than this many base bars is ignored"
            )
    # Size specifications (position_size nodes), referenced by the actions
    size_names: dict[str, str] = {}
    for nid in order:
        node = nodes[nid]
        if node.type == "position_size":
            p = analysis.params[nid]
            name = f"SIZE_{index[nid]}"
            size_names[nid] = name
            active = "qty" if p["mode"] == "fixed_qty" else "percent"
            if (nid, active) in refs:
                size_names[nid] = f"self._sz{index[nid]}"  # built in __init__ from the variable
            elif p["mode"] == "fixed_qty":
                out.add(f"{name} = ('fixed_qty', {lit(p['qty'])})")
            else:
                out.add(f"{name} = ('percent_equity', {lit(p['percent'])})")
    for nid in rs_ids:  # Patch 2.4c-1: the stop distance is read where the entry is made
        graph_stop = "None"
        if "stop_loss" in risk:
            graph_stop = (
                "self._sl_pct"
                if (risk_id["stop_loss"], "percent") in refs
                else "GRAPH_STOP_LOSS_PCT"
            )
        own = sval(nid, "stop_pct")
        if (nid, "stop_pct") in edge_to:
            stop_src = input_var(nid, "stop_pct")
        elif (nid, "stop_pct") in refs:
            stop_src = f"({own} if {own} > 0.0 else {graph_stop})"
        else:
            stop_src = own if analysis.params[nid]["stop_pct"] > 0 else graph_stop
        size_names[nid] = f"('risk_percent', ({sval(nid, 'risk_percent')}, {stop_src}))"
    if expr_nodes:
        out.add()
        out.add()
        out.add("# ---- expression helpers (Patch 2.2): no value is None, never an error ----")
        for line in expr.HELPERS_SOURCE.rstrip().split(NL):
            out.add(line)
    if mtf:
        out.add()
        out.add()
        out.add(
            "# ---- multi-timeframe runtime (Patch 2.4d-1): longer bars built from the closed base bars ----"
        )
        for line in timeframes.AGGREGATOR_SOURCE.strip(NL).split(NL):
            out.add(line)
    if vp_nodes:
        out.add()
        out.add()
        out.add(
            "# ---- volume profile runtime (Patch 2.5): integer volumes, no value rather than a lie ----"
        )
        for line in volume_profile.HELPERS_SOURCE.rstrip().split(NL):
            out.add(line)
    if declared_inputs:
        specs = "".join(
            f"\n    ({lit(d['name'])}, {lit(float(d['default']))}, {lit(float(d['min']))}, "
            f"{lit(float(d['max']))}, {lit(bool(d['integer']))}),"
            for d in declared_inputs
        )
        out.add()
        out.add()
        for line in _INPUT_HELPERS.replace("@@SPECS@@", specs + NL).rstrip().split(NL):
            out.add(line)
    out.add()
    out.add()

    out.block(telemetry.RUNTIME_MODULE)
    out.add()
    out.add()

    # ---- config ---------------------------------------------------------------------------
    out.block(
        """
class GraphStrategyConfig(StrategyConfig):
    def __new__(cls, *args, **kwargs):
        # Claim reconciled / external orders and positions of this instrument for this strategy,
        # so they are counted against the limits and managed by stop loss / take profit.
        instrument_id = kwargs.get("instrument_id", INSTRUMENT_ID)
        # Patch 3.0: a deployment slot (one per instrument, derived by the platform) gives the
        # strategy its own stable id GraphStrategy-<slot> and order id tag. Without a slot (backtests,
        # the single-deployment engine) nothing is set and Nautilus picks the positional id as before.
        slot = kwargs.get("slot")
        ids = {}
        if slot is not None:
            if not (isinstance(slot, str) and 1 <= len(slot) <= 8 and slot.isalnum()):
                raise ValueError("slot must be 1-8 letters or digits")
            ids = {"strategy_id": StrategyId("GraphStrategy-" + slot), "order_id_tag": slot}
        return super().__new__(
            cls,
            external_order_instrument_ids=[InstrumentId.from_str(instrument_id)],
            **ids,
        )

    def __init__(
        self,
        *,
        instrument_id: str = INSTRUMENT_ID,
        bar_type: str = BAR_TYPE,
        slot: str | None = None,
        max_order_notional: float | None = None,
        max_position_qty: float | None = None,
        max_market_qty: float | None = None,
        sizing_leverage: float = 1.0,
        enable_orders: bool = True,
        close_positions_on_stop: bool = False,
        request_warmup: bool = False,
        telemetry: bool = False,
        flatten_only: bool = False,
        **_kwargs: object,
    ) -> None:
        super().__init__()
        self.instrument_id = instrument_id
        self.bar_type = bar_type
        self.slot = slot
        self.max_order_notional = max_order_notional
        self.max_position_qty = max_position_qty
        self.max_market_qty = max_market_qty
        self.sizing_leverage = sizing_leverage
        self.enable_orders = enable_orders
        self.close_positions_on_stop = close_positions_on_stop
        self.request_warmup = request_warmup
        self.telemetry = telemetry
        self.flatten_only = flatten_only
""".replace(
            "        flatten_only: bool = False,\n",
            "        flatten_only: bool = False,\n        inputs: dict | None = None,\n"
            if declared_inputs
            else "        flatten_only: bool = False,\n",
        )
        .replace(
            "        self.flatten_only = flatten_only\n",
            "        self.flatten_only = flatten_only\n        self.inputs = inputs\n"
            if declared_inputs
            else "        self.flatten_only = flatten_only\n",
        )
        .replace(
            "        flatten_only: bool = False,\n",
            "        flatten_only: bool = False,\n        level_exits: bool = False,\n"
            if has_exits
            else "        flatten_only: bool = False,\n",
        )
        .replace(
            "        self.flatten_only = flatten_only\n",
            "        self.flatten_only = flatten_only\n        self.level_exits = level_exits\n"
            if has_exits
            else "        self.flatten_only = flatten_only\n",
        )
    )
    out.add()
    out.add()

    # ---- strategy: __init__ ---------------------------------------------------------------
    out.add("class GraphStrategy(Strategy):")
    out.add("def __init__(self, config: GraphStrategyConfig) -> None:", 1)
    out.add("super().__init__(config)", 2)
    if declared_inputs:
        out.add("inputs = _read_inputs(config.inputs)", 2)
    for nid in order:  # variables first: indicator periods and sizes may read them
        node = nodes[nid]
        i = index[nid]
        if node.type != "variable":
            continue
        v = analysis.variables[analysis.params[nid]["name"]]
        if v.kind == "constant":
            out.add(f"self._v{i} = {lit(float(v.value))}", 2)
        elif v.kind == "input":
            out.add(f"self._v{i} = inputs[{lit(v.name)}]", 2)
        elif v.kind == "state":
            out.add(f"self._s{i} = {'0.0' if v.state == 'entry_count' else 'None'}", 2)
    for nid in expr_nodes:  # previous-bar histories (x[k]); filled after each evaluation
        for j, _ in enumerate(analysis.exprs[nid].lookbacks):
            out.add(f"self._h{index[nid]}_{j}: list = []", 2)
    for rtype, pname, attr in (
        ("stop_loss", "percent", "self._sl_pct"),
        ("take_profit", "percent", "self._tp_pct"),
        ("max_position", "qty", "self._gmp"),
        ("cooldown", "bars", "self._cooldown_bars"),
    ):
        if rtype in risk and (risk_id[rtype], pname) in refs:
            out.add(f"{attr} = {sval(risk_id[rtype], pname, rtype == 'cooldown')}", 2)
    for nid, name in size_names.items():
        if name.startswith("self."):
            p = analysis.params[nid]
            if p["mode"] == "fixed_qty":
                out.add(f"{name} = ('fixed_qty', {sval(nid, 'qty')})", 2)
            else:
                out.add(f"{name} = ('percent_equity', {sval(nid, 'percent')})", 2)
    out.add("self._instrument_id = InstrumentId.from_str(config.instrument_id)", 2)
    out.add("self._bar_type = BarType.from_str(config.bar_type)", 2)
    if mtf:  # Patch 2.4d-1: the bar series must be the base timeframe the graph was compiled for
        out.add("if BASE_BAR_SUFFIX not in str(config.bar_type):", 2)
        out.add("raise ValueError(", 3)
        out.add(
            'f"multi-timeframe strategy: bar type must be the shortest timeframe '
            '({BASE_BAR_SUFFIX}...), got {config.bar_type}"',
            4,
        )
        out.add(")", 3)
        out.add(
            "self._aggs = ["
            + ", ".join(f"({sl}, _Aggregator({tf_ns[sl]}, BASE_INTERVAL_NS))" for sl in agg_slots)
            + "]",
            2,
        )
        if feed_rows:  # Patch D45
            for line in feed_rt.init_lines(feed_rows, feed_built, feed_base_clock):
                out.add(line, 2)
        for src, port in held:
            out.add(f"{held_attr(src, port)} = None  # last closed value of another timeframe", 2)
        if native:  # Patch 2.4d-2
            out.add(
                "self._native_payload = None  # native klines handed over by the node / runner", 2
            )
            out.add("self._native = None  # {slot: [closed bars]} until they are fed", 2)
            out.add("self._native_cuts = {}", 2)
            out.add("self._native_base = []", 2)
            out.add(
                "self._live_seen = False  # a live bar was processed: native bars would arrive late",
                2,
            )
            out.add(
                "self._agg_from = {}  # slot -> base bars up to here are covered by native bars", 2
            )
    out.add("self._enable_orders = bool(config.enable_orders)", 2)
    out.add("self._max_order_notional = config.max_order_notional", 2)
    out.add("mm = config.max_market_qty  # Bybit's largest market order; None = not known", 2)
    out.add(
        "self._max_market_qty = (\n"
        "            Decimal(repr(float(mm)))\n"
        "            if isinstance(mm, (int, float)) and not isinstance(mm, bool) and 0 < mm < 1e18\n"
        "            else None\n"
        "        )",
        2,
    )
    out.add("leverage = float(config.sizing_leverage)", 2)
    out.add("self._leverage = leverage if 1.0 <= leverage <= 100.0 else 1.0", 2)
    gmp = (
        "self._gmp" if "max_position" in risk and (risk_id["max_position"], "qty") in refs else None
    )
    out.add(
        f"limits = [v for v in ({gmp or 'GRAPH_MAX_POSITION'}, config.max_position_qty) "
        "if v is not None]",
        2,
    )
    out.add("self._max_position = min(limits) if limits else None", 2)
    out.add("self._last_ts = 0", 2)
    out.add("self._bar_count = 0", 2)
    out.add("self._cooldown_left = 0", 2)
    out.add("self._exit_wait = 0", 2)
    if persisted_all:
        for ind, text in conditions_pack.persist_init_lines():
            out.add(text, 2 + ind)
    out.add("self._exit_reason: str | None = None", 2)
    out.add("self._exit_price = 0.0", 2)
    out.add("self._exit_alerts_left = 0", 2)
    out.add("self._exit_alert_seq = 0", 2)
    out.add("self._exit_alert_pending = False", 2)
    out.add("self._exit_stall_logged = False", 2)
    out.add("self._entry_ts = 0", 2)
    if mtf:
        out.add("self._eval_ts = 0  # close time of the trigger bar being evaluated", 2)
    out.add("self.skip_stats: dict[str, dict] = {}  # reason -> count/detail of skipped entries", 2)
    out.add("self._skip_warned_ns: dict[str, int] = {}", 2)
    out.add("self._last_close = 0.0", 2)
    for line in telemetry.INIT_LINES:
        out.add(line, 2)
    out.add("self._flatten_only = bool(config.flatten_only)", 2)
    if has_exits:  # Patch 2.7
        out.add("# live exits: the mark price (live) or resting level orders (backtest)", 2)
        out.add("self._level_exits = bool(config.level_exits)", 2)
        # decided from the RUNTIME instrument (a deployment may override the compiled one)
        out.add("product = str(self._instrument_id.symbol).rsplit('-', 1)[-1]", 2)
        out.add("self._mark_exits = not self._level_exits and product in MARK_PRODUCTS", 2)
        out.add("self._mk_px: float | None = None", 2)
        out.add("self._mk_ts = 0", 2)
        out.add("self._mk_start_ns = 0", 2)
        out.add("self._mk_pending = False", 2)
        out.add("self._mk_warned = False", 2)
        out.add("self._mk_timer = False", 2)
        out.add("self._dry_logged: set = set()", 2)
        out.add("self._lv: dict = {}", 2)
        out.add("self._lv_cancelling: set = set()", 2)
        out.add("self._lv_bad: set = set()", 2)
        out.add("self._lv_exit = False", 2)
        if trail is not None and trail["arm_kind"] == "price_level":
            out.add("self._arm_lv: float | None = None", 2)
    if rest_ids:  # Patch 2.4c-2: the resting entry order (one at a time)
        out.add("self._rest = None  # the entry order of this strategy that rests", 2)
        out.add("self._rest_cx: set = set()  # resting orders with a cancel on its way", 2)
        out.add("self._rest_ts = 0  # close time of the bar being evaluated", 2)
        out.add("self._rest_mark = 0  # the bar a resting entry was placed on", 2)
        out.add("self._rest_fill_ns = 0  # when a resting entry last filled", 2)
    if pc_ids:  # Patch 2.4c-1: Partial close % (the trail declares `_exit_keep` itself)
        if trail is None:
            out.add("self._exit_keep: Decimal | None = None  # partial exit: quantity to keep", 2)
        out.add(
            "self._pc_done: dict = {}  # slot -> the position a once-only partial close used", 2
        )
    if be is not None:
        be_id = risk_id[execution_pack.BREAK_EVEN]
        out.add("# break-even stop state, read by the monitor / decision log", 2)
        out.add(f"self._be_trigger = {sval(be_id, 'trigger_pct')}", 2)
        out.add(f"self._be_offset = {sval(be_id, 'offset_pct')}", 2)
        out.add("self._be_key = None", 2)
        out.add("self.be_armed = False", 2)
        out.add("self.be_level: float | None = None", 2)
    if te is not None:
        out.add(f"self._te_bars = {sval(risk_id[execution_pack.TIME_EXIT], 'bars', True)}", 2)
        out.add("self._te_logged = None  # dry run: the position already reported", 2)
    if ledger:
        out.add("# day guards: (day, entries today, realised pnl today, day-start equity)", 2)
        out.add("self._dl = (None, 0, 0.0, None)", 2)
    if dl is not None:
        dl_id = risk_id[execution_pack.DAILY_LOSS]
        out.add(f"self._dl_kind = {lit(dl['limit_kind'])}", 2)
        out.add(f"self._dl_amount = {sval(dl_id, 'limit_amount')}", 2)
        out.add(f"self._dl_percent = {sval(dl_id, 'limit_percent')}", 2)
        out.add(f"self._dl_close = {lit(bool(dl['close_open']))}", 2)
        out.add("self._dl_last: dict = {}  # position id -> the realised pnl already counted", 2)
        out.add("self._dl_closed_day = None", 2)
    if mt is not None:
        out.add(f"self._mt_max = {sval(risk_id[execution_pack.MAX_TRADES], 'max_trades', True)}", 2)
    if trail is not None:
        assert trail_id is not None
        out.add("self._exit_keep: Decimal | None = None  # partial exit: quantity to keep", 2)
        out.add("self._trail_key = None", 2)
        out.add("# armed-trailing-exit state, read by the monitor / decision log", 2)
        out.add("self.trail_armed = False", 2)
        out.add("self.trail_spent = False", 2)
        out.add("self.trail_extreme: float | None = None", 2)
        out.add("self.trail_level: float | None = None", 2)
        out.add(f"self._trail_arm_kind = {lit(trail['arm_kind'])}", 2)
        out.add(f"self._trail_arm_pct = {sval(trail_id, 'arm_profit_pct')}", 2)
        out.add(f"self._trail_kind = {lit(trail['trail_kind'])}", 2)
        if trail["trail_kind"] == "profit_steps":  # Patch 2.3b
            ps_names = (
                "ps_start_profit",
                "ps_start_distance",
                "ps_profit_step",
                "ps_distance_step",
                "ps_min_distance",
                "ps_max_distance",
            )
            ps = {n: sval(trail_id, n) for n in ps_names}
            out.add("self._ps_best: float | None = None", 2)
            out.add(
                f"self._trail_ps = ({ps['ps_start_profit']}, {ps['ps_start_distance']}, "
                f"{ps['ps_profit_step']}, {ps['ps_distance_step']}, {ps['ps_min_distance']}, "
                f"{ps['ps_max_distance']})",
                2,
            )
        else:
            value_param = {
                "percent": "trail_percent",
                "absolute": "trail_absolute",
                "atr": "atr_mult",
            }
            out.add(f"self._trail_value = {sval(trail_id, value_param[trail['trail_kind']])}", 2)
            out.add(
                f"self._trail_steps = (({sval(trail_id, 'tighten_1_profit')}, "
                f"{sval(trail_id, 'tighten_1_trail')}), ({sval(trail_id, 'tighten_2_profit')}, "
                f"{sval(trail_id, 'tighten_2_trail')}))",
                2,
            )
        out.add(f"self._trail_exit_pct = {sval(trail_id, 'exit_percent')}", 2)
        if trail["trail_kind"] == "atr":
            out.add(f"self._trail_atr = AverageTrueRange({sval(trail_id, 'atr_period', True)})", 2)
    if info["second_bars"]:
        out.add("self._first_bar_pending = True", 2)
    indicator_attrs: list[str] = []
    for nid in order:
        node = nodes[nid]
        p = analysis.params[nid]
        i = index[nid]
        if node.type in ("ema", "sma", "rsi", "atr"):
            cls = _INDICATOR_CLASSES[node.type]
            out.add(f"self._i{i} = {cls}({sval(nid, 'period', True)})", 2)
            indicator_attrs.append(f"self._i{i}")
        elif node.type == "macd":
            fast, slow, sig = (
                sval(nid, k, True) for k in ("fast_period", "slow_period", "signal_period")
            )
            if any((nid, k) in refs for k in ("fast_period", "slow_period")):
                out.add(f"if not {fast} < {slow}:", 2)
                out.add("raise ValueError('macd: fast_period must be < slow_period')", 3)
            out.add(
                f"self._i{i} = MovingAverageConvergenceDivergence({fast}, {slow}, {sig})",
                2,
            )
            indicator_attrs.append(f"self._i{i}")
        elif node.type == "bollinger":
            out.add(
                f"self._i{i} = BollingerBands({sval(nid, 'period', True)}, {sval(nid, 'k')})", 2
            )
            indicator_attrs.append(f"self._i{i}")
        elif node.type in indicators_pack.PACK_TYPES:  # Patch 2.4a
            for ind, text in indicators_pack.init_lines(
                node.type, i, sval, nid, lambda n, k: (n, k) in refs, p
            ):
                out.add(text, 2 + ind)
            indicator_attrs.append(f"self._i{i}")
        elif node.type in conditions_pack.TYPES:  # Patch 2.4b
            for ind, text in (
                *conditions_pack.runtime_checks(node.type, nid, sval, lambda n, k: (n, k) in refs),
                *conditions_pack.init_lines(node.type, i, sval, nid),
            ):
                out.add(text, 2 + ind)
        elif node.type in ("crosses_above", "crosses_below"):
            out.add(f"self._p{i}: tuple[float, float] | None = None", 2)
        elif node.type == volume_profile.NODE_TYPE:  # Patch 2.5
            for line in volume_profile.emit_init(
                i,
                p,
                sval(nid, "bin_ticks", True),
                sval(nid, "rolling_bars", True),
                sval(nid, "value_area_pct"),
                tf_ns[clocks[nid]] // 1_000_000_000
                if mtf
                else interval_seconds(info.get("trigger_interval", info["interval"])),
                any(
                    e.source == nid and e.source_port in volume_profile.PREV_PORTS
                    for e in analysis.graph.edges
                ),
            ):
                out.add(line, 2)
    if vol_nodes:  # Patch 2.8
        out.add("self._vol_cut = 0  # volume blocks already hold every bar up to here", 2)
        out.add("self._vol_payload = None  # klines handed over by the node (live only)", 2)
    elif any(
        nodes[nid].type in indicators_pack.VOLUME_TYPES for nid in order
    ):  # Patch D45: VWAP / OBV on another coin: no pre-warm, the gate is always open
        out.add("self._vol_cut = 0  # no kline pre-warm for another coin's volume blocks", 2)
    if kr_rows:  # Patch 5.3
        for line in kronos.init_lines(kr_rows):
            out.add(line, 2)
    out.add(f"self._indicators = [{', '.join(indicator_attrs)}]", 2)
    out.add()

    # ---- lifecycle ------------------------------------------------------------------------
    # Patch 1.1b: second candles (INTERNAL) are built by the data engine from the live trade stream,
    # which it subscribes itself. Bybit has no sub-minute history, so there is no warm-up request:
    # the indicators warm up on the live candles. No subscription params (a params dict makes the
    # binding import `json`, which the strategy import guards block), so the node's engine config
    # (`time_bars_skip_first_non_full_bar`) skips the partial first window, and the strategy also
    # drops the first candle it receives (it may miss trades from before the subscription).
    first_bar = ""
    if info["second_bars"]:
        first_bar = """        if self._first_bar_pending:
            # second candles: the first candle after a (re)start may miss trades from before the subscription
            self._first_bar_pending = False
            return
"""
        subscribe = """        # second candles are built from live trades: no history, the indicators warm up live
        self.subscribe_bars(self._bar_type)
        if self.config.request_warmup:
            self.log.info(
                f"Second candles have no history: {WARMUP_BARS + 1} live bars are needed "
                "before the indicators are ready"
            )"""
    else:
        subscribe = """        if self.config.request_warmup:
            self.request_bars(self._bar_type, limit=WARMUP_BARS + 5)
        self.subscribe_bars(self._bar_type)"""
        if vol_nodes:  # Patch 2.8: after a kline pre-warm only part of the history is needed
            subscribe = subscribe.replace("limit=WARMUP_BARS + 5", "limit=self._warm_bars()")
    if has_exits:  # Patch 2.7: the live mark price, evaluated by a 1-second timer
        subscribe = (
            "        if self._mark_exits and not self._flatten_only:\n"
            "            self._mk_start_ns = self.clock.timestamp_ns()\n"
            "            self.subscribe_mark_prices(self._instrument_id)\n"
            "            self.log.info(\n"
            '                "Live exits: stop loss / take profit / trailing exit read the Bybit mark "\n'
            '                "price once a second"\n'
            "            )\n" + subscribe
        )
    if (
        native
    ):  # Patch 2.4d-2: native higher-timeframe klines (see `_native_prepare` / `_warm_feed`)
        if info["second_bars"]:  # no history request: the klines are fed at once
            subscribe += "\n        self._warm_feed_now()"
        else:  # live: fed with the history; a backtest requests none, so it is fed here
            subscribe = subscribe.replace("limit=WARMUP_BARS + 5", "limit=self._warm_bars()")
            subscribe += (
                "\n        if not self.config.request_warmup:\n            self._warm_feed_now()"
            )
        subscribe = "        self._native_prepare()\n" + subscribe
    if warm_cap is not None and warm_full > warm_cap and not info["second_bars"]:
        subscribe += (
            "\n        if self.config.request_warmup and not getattr(self, '_native', None):  # Patch D44: capped\n"
            "            self.log.warning(\n"
            '                f"Warm-up history is capped at {WARMUP_BARS} bars (the full warm-up is "\n'
            '                f"{WARMUP_FULL_BARS}): blocks on the longer timeframes have no value until "\n'
            '                "enough candles have arrived"\n'
            "            )"
        )
    subscribe = vp_start + vol_start + subscribe
    if feed_rows:  # Patch D45: the other coins first (instruments, history, subscriptions)
        subscribe = (
            "        if not self._feeds_start():\n"
            "            self._feeds_refuse()\n"
            "            return\n" + subscribe + "\n        self._feeds_begin()"
        )
    warm_log = '        self.log.info(f"Warm-up: {fed} historical bars processed (indicators ready: {ready})")\n'
    if vp_nodes:  # the profiles make a long history slow: say how long it took (wall clock in live)
        warm_log = (
            "        took = (self.clock.timestamp_ns() - now) / 1e9\n"
            "        self.log.info(\n"
            '            f"Warm-up: {fed} historical bars processed in {took:.1f} s "\n'
            '            f"(indicators ready: {ready})"\n'
            "        )\n"
        )
    if kr_rows:  # Patch 5.3: ONE forecast per block when the history replay is over
        warm_log += "        self._kr_warm_done()" + chr(10)
    out.block(
        """
    def on_start(self) -> None:
        if self.cache.instrument(self._instrument_id) is None:
            self.log.error(f"Instrument {self._instrument_id} is not in the cache; stopping")
            self.stop()
            return
        @@SUBSCRIBE@@
        self.log.info(
            f"Graph {GRAPH_SHA256[:12]} started: {self._bar_type} "
            f"(orders {'ENABLED' if self._enable_orders and PLACES_ORDERS else 'disabled'})"
        )
        # Without a slot every compiled graph shares one positional strategy id; with a slot (Patch 3.0)
        # the id is GraphStrategy-<slot> of the instrument, so a new graph on the same instrument still
        # inherits the open positions of the previous deployment (and reconciled/external ones are claimed).
        adopted = self.cache.positions_open(instrument_id=self._instrument_id)
        if adopted:
            listing = ", ".join(f"{p.id}: {p.signed_qty}" for p in adopted)
            self.log.warning(f"Adopting open position(s) on {self._instrument_id}: {listing}")
        if self._flatten_only:
            self.log.warning("FLATTEN-ONLY mode: closing open positions, no new entries")
            price = self._known_price()
            if price is not None:
                self._start_exit("flatten (stop requested)", price)
            else:
                self.subscribe_quotes(self._instrument_id)  # a price arrives within moments

    def on_quote(self, quote) -> None:
        if self._flatten_only and self._exit_reason is None:
            self.unsubscribe_quotes(self._instrument_id)
            mid = (float(quote.bid_price) + float(quote.ask_price)) / 2.0
            self._start_exit("flatten (stop requested)", mid)

    def on_stop(self) -> None:
        self.clock.cancel_timers()  # a pending exit alert must not fire on a stopped strategy
        self._exit_alert_pending = False
        if self.config.close_positions_on_stop and self._enable_orders:
            self._close("strategy stop", self._last_close, None)

    def on_historical_bars(self, bars) -> None:
        now = self.clock.timestamp_ns()
        fed = 0
        for bar in sorted(bars, key=lambda b: b.ts_event):
            if bar.ts_event <= now:
                self._process(bar, False)
                fed += 1
        ready = all(ind.initialized for ind in self._indicators)
        @@WARMLOG@@
        if self._flatten_only and fed:
            last = max(bars, key=lambda b: b.ts_event)
            self._start_exit("flatten (stop requested)", float(last.close))

    def on_bar(self, bar: Bar) -> None:
        @@FIRSTBAR@@
        self._process(bar, True)
""".replace(feed_rt.ON_BAR_OLD, feed_rt.ON_BAR_NEW if feed_rows else feed_rt.ON_BAR_OLD)
        .replace("        @@SUBSCRIBE@@", subscribe)
        .replace("        @@WARMLOG@@\n", warm_log)
        .replace("        @@FIRSTBAR@@\n", first_bar)
        .replace(
            "        for bar in sorted(bars, key=lambda b: b.ts_event):\n"
            "            if bar.ts_event <= now:\n"
            "                self._process(bar, False)\n"
            "                fed += 1\n",
            "        fed = self._warm_feed(\n"
            "            [b for b in sorted(bars, key=lambda b: b.ts_event) if b.ts_event <= now]\n"
            "        )\n"
            if native
            else "        for bar in sorted(bars, key=lambda b: b.ts_event):\n"
            "            if bar.ts_event <= now:\n"
            "                self._process(bar, False)\n"
            "                fed += 1\n",
        )
        .replace(
            '        if self._flatten_only:\n            self.log.warning("FLATTEN',
            seed + '        if self._flatten_only:\n            self.log.warning("FLATTEN',
        )
        .replace(
            "        self.clock.cancel_timers()  # a pending exit alert must not fire on a stopped strategy\n",
            "        self.clock.cancel_timers()  # a pending exit alert must not fire on a stopped strategy\n"
            "        self._rest_cancel('strategy stop')\n"
            if rest_ids
            else "        self.clock.cancel_timers()  # a pending exit alert must not fire on a stopped strategy\n",
        )
        .replace(
            "        self._exit_alert_pending = False\n        if self.config.close_positions_on_stop",
            "        self._exit_alert_pending = False\n        self._lv_cancel_all()\n"
            "        self._mk_timer = False  # on_stop cancelled the timers: a restart starts one again\n"
            "        self._mk_pending = False\n"
            "        if self.config.close_positions_on_stop"
            if has_exits
            else "        self._exit_alert_pending = False\n        if self.config.close_positions_on_stop",
        )
        .replace(
            "        self._process(bar, True)\n",
            "        self._process(bar, True)\n        self._lv_exit = False\n        self._level_sync()\n"
            if has_exits
            else "        self._process(bar, True)\n",
        )
        .replace(
            "        for bar in sorted(bars, key=lambda b: b.ts_event):\n"
            "            if bar.ts_event <= now:\n"
            "                self._process(bar, False)\n"
            "                fed += 1\n",
            "        rows, self._fd_rows = self._fd_rows, None\n"
            "        fed = self._feeds_replay(\n"
            "            [b for b in sorted(bars, key=lambda b: b.ts_event) if b.ts_event <= now], rows\n"
            "        )\n"
            if feed_rows
            else "        for bar in sorted(bars, key=lambda b: b.ts_event):\n"
            "            if bar.ts_event <= now:\n"
            "                self._process(bar, False)\n"
            "                fed += 1\n",
        )
        .replace(
            '            self._start_exit("flatten (stop requested)", float(last.close))\n',
            '            self._start_exit("flatten (stop requested)", float(last.close))\n'
            "        self._feeds_released()\n"
            if feed_rows
            else '            self._start_exit("flatten (stop requested)", float(last.close))\n',
        )
        .replace(
            '            self.log.error(f"Instrument {self._instrument_id} is not in the cache; stopping")\n'
            "            self.stop()\n",
            '            self.log.error(f"Instrument {self._instrument_id} is not in the cache; stopping")\n'
            "            self._feeds_refuse()\n"
            if feed_rows
            else '            self.log.error(f"Instrument {self._instrument_id} is not in the cache; stopping")\n'
            "            self.stop()\n",
        )
        .replace(
            "        self.clock.cancel_timers()  # a pending exit alert must not fire on a stopped strategy\n",
            "        if self._fd_refused:\n"
            "            # Patch D45: a refused start stops from inside a timer callback, where the engine refuses\n"
            '            # the rest of this method ("already mutably borrowed"); nothing was started, so nothing to undo\n'
            "            return\n"
            "        self.clock.cancel_timers()  # a pending exit alert must not fire on a stopped strategy\n"
            "        self._pend = None  # Patch D45: a kept main bar is dropped with the strategy\n"
            if feed_rows
            else "        self.clock.cancel_timers()  # a pending exit alert must not fire on a stopped strategy\n",
        ),
        1,
    )
    out.add()
    if (
        vp_precise
    ):  # Patch 2.5: the trade stream (subscribed in on_start) feeds the precise profiles
        out.add("def on_trade(self, tick) -> None:", 1)
        out.add("price = float(tick.price)", 2)
        out.add("size = float(tick.size)", 2)
        out.add("stamp = int(tick.ts_event)", 2)
        for nid in vp_precise:
            for line in volume_profile.emit_trade(index[nid]):
                out.add(line, 2)
        out.add()

    if persisted_all:  # Patch D7: export_state / import_state (no I/O: the trusted node saves)
        out.block(conditions_pack.persist_methods(persisted_all), 1)
        out.add()

    if vol_nodes:  # Patch 2.8: volume pre-warm from klines
        _emit_vol_prewarm(
            out,
            nodes,
            analysis.params,
            index,
            vol_nodes,
            persisted,
            bool(info["second_bars"]),
            native=native and not info["second_bars"],
        )

    if kr_rows:  # Patch 5.3: the Kronos forecast blocks' window and feed methods
        kr_methods = kronos.METHODS_TF if kronos.multi_series(kr_rows) else kronos.METHODS
        if feed_rows:  # Patch D45: the plan also names the series each block reads
            kr_methods = kr_methods.replace(
                '"series": dict(KRONOS_TF)}',
                '"series": dict(KRONOS_TF), "sources": dict(KRONOS_SRC)}',
            )
        out.block(kr_methods, 1)
        out.add()

    if feed_rows:  # Patch D45: the supplementary coins' runtime (see compiler/feeds.py)
        out.block(
            feed_rt.METHODS
            if kr_rows
            else feed_rt.METHODS.replace("    self._kr_live = live\n", ""),
            1,
        )
        out.add("def _feed_tf(self, clock: int, bar) -> None:", 1)
        for line in feed_rt.dispatch_lines(feed_foreign):
            out.add(line, 2)
        out.add()

    if native:  # Patch 2.4d-2
        second_base = bool(info["second_bars"])
        out.block(
            """
        def native_plan(self, ref_ns: int) -> dict:
            # Patch 2.4d-2 (pure): the native klines each longer timeframe needs, ending at the last
            # bar boundary at or before `ref_ns` (live: now - 2 s; a backtest: its first bar's open)
            slots = []
            for slot, step, bars in NATIVE_SLOTS:
                slots.append(
                    {
                        "slot": slot,
                        "step_ns": step,
                        "need": bars,
                        "bars": bars + NATIVE_MARGIN,
                        "cut_ns": ref_ns // step * step,
                    }
                )
            return {
                "slots": slots,
                "base_ns": BASE_INTERVAL_NS,
                "base_bars": NATIVE_BASE_BARS,
                "from_ns": min(s["cut_ns"] for s in slots),
            }

        def native_set(self, payload) -> None:
            self._native_payload = payload

        def _native_prepare(self) -> None:
            payload, self._native_payload = self._native_payload, None
            if not payload:
                return
            try:
                native = {}
                cuts = {}
                for slot, step, bars in NATIVE_SLOTS:
                    entry = payload["slots"][slot]
                    cut = int(entry["cut_ns"])
                    rows = entry["bars"]
                    if cut % step or len(rows) < bars:
                        raise ValueError(f"slot {slot}: {len(rows)} klines, {bars} needed")
                    built = []
                    for k, row in enumerate(rows):
                        ts = int(row[0])
                        if ts != cut - (len(rows) - 1 - k) * step:
                            raise ValueError(f"slot {slot}: the klines are not contiguous")
                        built.append(
                            _AggBar(
                                float(row[1]),
                                float(row[2]),
                                float(row[3]),
                                float(row[4]),
                                float(row[5]),
                                ts,
                            )
                        )
                    native[slot] = built
                    cuts[slot] = cut
                base = list(payload.get("base") or [])
            except Exception as exc:
                self.log.warning(f"Native higher-timeframe warm-up skipped: {exc}")
                return
@@PST@@@@HIST_CAP@@            self._native = native
            self._native_cuts = cuts
            self._native_base = base

@@WARM_BARS@@        def _warm_feed_now(self) -> None:
            if self._native:
                self._warm_feed(self._native_base)

        def _warm_feed(self, base_bars) -> int:
            # the history, in time order: base bars and the native bars of the longer timeframes (at
            # the same instant the non-trigger timeframes first, as in `_process`). Each longer
            # timeframe's aggregator ignores base bars up to its last native bar, so its first built
            # bar starts on a bucket boundary and continues the native series exactly.
            native, self._native = self._native, None
            if native and self._live_seen:
                self.log.warning("Native warm-up skipped: a live bar arrived before the history")
                native = None
            events = [(int(b.ts_event), BASE_SLOT == TRIGGER_SLOT, 0, b) for b in base_bars]
            if native:
                for slot, rows in native.items():
                    self._agg_from[slot] = self._native_cuts[slot]
                    events.extend((int(r.ts_event), slot == TRIGGER_SLOT, slot, r) for r in rows)
            events.sort(key=lambda ev: (ev[0], ev[1]))
            fed = 0
            for _ts, _trigger, slot, item in events:
                if slot == 0:
                    self._process(item, False)
                    fed += 1
                else:
                    self._native_event(slot, item)
            if native:
                names = {s: iv for s, iv, _ in TIMEFRAMES}
                parts = ", ".join(f"{names[s]} x{len(r)}" for s, r in sorted(native.items()))
                self.log.info(f"Native warm-up: {parts} klines fed with {fed} base bars")
            return fed
""".replace(
                "@@WARM_BARS@@",
                ""  # Patch D44: the merged `_warm_bars` of the volume pre-warm is the one in use
                if vol_nodes and not second_base
                else """        def _warm_bars(self) -> int:
            # history to request: all of the aggregated warm-up, or after a native payload what
            # reaches the first cut-over (the longer timeframes are covered by their native klines)
            if not self._native:
                return WARMUP_BARS + 5
            back = (self.clock.timestamp_ns() - min(self._native_cuts.values())) // BASE_INTERVAL_NS
            return max(NATIVE_BASE_BARS, back + 2) + 5

""",
            )
            .replace(
                "@@HIST_CAP@@",
                ""
                if second_base
                else (
                    "            if self.config.request_warmup:\n"
                    "                back = (\n"
                    "                    self.clock.timestamp_ns() - min(cuts.values())\n"
                    "                ) // BASE_INTERVAL_NS\n"
                    "                if back > NATIVE_HIST_CAP:\n"
                    "                    self.log.warning(\n"
                    '                        f"Native warm-up skipped: the klines end {back} base bars ago"\n'
                    "                    )\n"
                    "                    return\n"
                ),
            )
            .replace(
                "@@PST@@",
                (
                    "            if self._pst_ts:\n"
                    "                # D7: the native history must reach the stored bar, or the aggregated\n"
                    "                # warm-up (which bridged longer outages) is used instead\n"
                    "                if BASE_SLOT == TRIGGER_SLOT:\n"
                    "                    start = min(cuts.values())\n"
                    "                else:\n"
                    "                    step = [st for sl, st, _ in NATIVE_SLOTS if sl == TRIGGER_SLOT][0]\n"
                    "                    start = cuts[TRIGGER_SLOT] - (len(native[TRIGGER_SLOT]) - 1) * step\n"
                    "                if self._pst_ts < start:\n"
                    "                    self.log.info(\n"
                    '                        "Native warm-up skipped: the stored strategy state is older than "\n'
                    '                        "the native history; using the aggregated warm-up"\n'
                    "                    )\n"
                    "                    return\n"
                )
                if any(t not in ("once_per", conditions_pack.LEDGER) for _, t in persisted)
                else "",
            ),
            1,
        )
        out.add("def _native_event(self, slot: int, bar) -> None:", 1)
        out.add("if slot == TRIGGER_SLOT:", 2)
        out.add("self._evaluate(bar, False)", 3)
        for sl in main_foreign:
            out.add(f"elif slot == {sl}:", 2)
            out.add(f"self._process_tf{sl}(bar)", 3)
        out.add()

    # ---- graph evaluation -----------------------------------------------------------------
    action_order = sorted(
        (n for n in order if NODE_SPECS[nodes[n].type].category == "action"),
        key=lambda n: (execution_pack.ACTION_PRIORITY.get(nodes[n].type, 3), n),
    )

    def act_test(nid: str) -> str:
        """
        The Python condition that fires an action (also read by the telemetry call site).
        """
        return direction_pack.action_test(
            nodes[nid].type,
            nid,
            types,
            edge_to,
            analysis.params,
            input_var,
            lambda owner: _source_var(index[edge_to[(owner, "bias")][0]], "out"),
        )

    eval_start = len(out.lines)  # the lines of the evaluation function start here
    out.add("def _process(self, bar: Bar, trade: bool) -> None:", 1)
    if mtf:
        # Patch 2.4d-1. `bar` is a closed BASE bar. It completes zero or more bars of the longer
        # timeframes; every timeframe other than the trigger is updated first (so a bar that
        # closes together with the trigger bar is already visible), then the graph is evaluated
        # once per closed bar of the trigger timeframe.
        out.block(
            """
@@LIVE@@        if bar.ts_event <= self._last_ts:
            return
        self._last_ts = bar.ts_event
        self._last_close = float(bar.close)
        events = [(BASE_SLOT, bar)]
        for slot, agg in self._aggs:
@@NATIVE_SKIP@@            events.extend((slot, done) for done in agg.push(bar))
        if len(events) > 1:
            # time order; at the same instant the other timeframes first, then the trigger. A bucket
            # flushed after a data gap ends BEFORE this base bar and must not see it.
            events.sort(key=lambda ev: (int(ev[1].ts_event), ev[0] == TRIGGER_SLOT))
        for slot, tf_bar in events:
            if slot == TRIGGER_SLOT:
                self._evaluate(tf_bar, trade)
""".replace(
                "@@NATIVE_SKIP@@",
                "            if bar.ts_event > self._agg_from.get(slot, 0):  # native bars cover the past\n    "
                if native
                else "",
            ).replace(
                "@@LIVE@@",
                (
                    "        self._kr_live = trade  # Patch 5.3: the Kronos blocks need to know\n"
                    if kr_rows
                    else ""
                )
                + ("        if trade:\n            self._live_seen = True\n" if native else ""),
            ),
            2,
        )
        for sl in main_foreign:
            out.add(f"elif slot == {sl}:", 3)
            out.add(f"self._process_tf{sl}(tf_bar)", 4)
        out.add()
        eval_start = len(out.lines)
        out.add("def _evaluate(self, bar: Bar, trade: bool) -> None:", 1)
        out.block(
            """
        self._eval_ts = int(bar.ts_event)
        self._bar_count += 1
        if trade:
            if self._cooldown_left > 0:
                self._cooldown_left -= 1
            if self._exit_wait > 0:
                self._exit_wait -= 1
""",
            2,
        )
    else:
        out.block(
            """
        if bar.ts_event <= self._last_ts:
            return
        self._last_ts = bar.ts_event
        self._last_close = float(bar.close)
        self._bar_count += 1
        if trade:
            if self._cooldown_left > 0:
                self._cooldown_left -= 1
            if self._exit_wait > 0:
                self._exit_wait -= 1
""",
            2,
        )
    if persisted_all:
        for ind, text in conditions_pack.persist_prelude_lines():
            out.add(text, 2 + ind)
    for v in state_vars:  # state variables advance by one bar before the graph is evaluated
        if v.state == "bars_since_entry":
            out.add(f"if self._s{index[v.node_id]} is not None:", 2)
            out.add(f"self._s{index[v.node_id]} += 1.0", 3)

    def var_value(name: str) -> str:
        return _source_var(index[analysis.variables[name].node_id], "value")

    def expr_code(nid: str) -> tuple[str, list[tuple[str, str, int]]]:
        parsed = analysis.exprs[nid]
        slots = {(k, n): j for j, (k, n, _) in enumerate(parsed.lookbacks)}

        def current(kind: str, name: str) -> str:
            if kind == "builtin":
                return _BUILTIN_CODE[name]
            if kind == "input":
                return input_var(nid, name)
            return var_value(name)

        def symbol(kind: str, name: str, lag: int) -> str:
            if lag == 0:
                return current(kind, name)
            return f"_x_prev(self._h{index[nid]}_{slots[(kind, name)]}, {lag})"

        code = expr.emit(parsed.tree, symbol)
        history = [
            (f"self._h{index[nid]}_{j}", current(k, n), lag)
            for j, (k, n, lag) in enumerate(parsed.lookbacks)
        ]
        return code, history

    def push_history(history: list[tuple[str, str, int]]) -> None:
        for attr, value, lag in history:
            out.add(f"{attr}.append({value})", 2)
            out.add(f"del {attr}[:-{lag}]", 2)

    def emit_nodes(ids: list[str], slot: int) -> None:
        for nid in ids:
            node = nodes[nid]
            p = analysis.params[nid]
            i = index[nid]
            out.add(f"# node {node.type}: {nid}", 2)
            t = node.type
            if t == "bars":
                if not mtf:
                    out.add(f"{_source_var(i, 'bar')} = bar", 2)
                elif not timeframes.is_feed_clock(slot):
                    # one output port per timeframe; this function sees the bar of `slot`
                    out.add(f"{_source_var(i, timeframes.SLOT_PORTS[slot - 1])} = bar", 2)
            elif t == timeframes.FEED_TYPE:  # Patch D45: the functions of this coin's own clocks
                if (
                    nid in feed_of_node
                    and slot // timeframes.FEED_CLOCK_BASE == feed_of_node[nid].index
                ):
                    out.add(f"{_source_var(i, timeframes.clock_port(slot))} = bar", 2)
            elif t == "price":
                field = p["field"]
                out.add(f"{_source_var(i, 'value')} = float(bar.{field})", 2)
            elif t == "constant":
                if (nid, "value") in refs:
                    out.add(f"{_source_var(i, 'value')} = {var_value(refs[(nid, 'value')])}", 2)
                else:
                    out.add(f"{_source_var(i, 'value')} = {lit(float(p['value']))}", 2)
            elif t == "variable":
                v = analysis.variables[p["name"]]
                if v.kind == "calculated":
                    code, history = expr_code(nid)
                    out.add(f"{_source_var(i, 'value')} = {code}", 2)
                    push_history(history)
                elif v.kind == "state":
                    out.add(f"{_source_var(i, 'value')} = self._s{i}", 2)
                else:
                    out.add(f"{_source_var(i, 'value')} = self._v{i}", 2)
            elif t == "get_variable":
                out.add(f"{_source_var(i, 'value')} = {var_value(analysis.getters[nid])}", 2)
            elif t == "calculus":
                code, history = expr_code(nid)
                port = "value" if analysis.exprs[nid].type == "number" else "out"
                out.add(f"{_source_var(i, port)} = {code}", 2)
                push_history(history)
            elif t in ("ema", "sma", "rsi"):
                x = input_var(nid, "input")
                v = _source_var(i, "value")
                out.add(f"{v} = None", 2)
                out.add(f"if {x} is not None:", 2)
                out.add(f"self._i{i}.update_raw({x})", 3)
                out.add(f"if self._i{i}.initialized:", 3)
                out.add(f"{v} = float(self._i{i}.value)", 4)
            elif t == "atr":
                b = input_var(nid, "bar")
                v = _source_var(i, "value")
                out.add(
                    f"self._i{i}.update_raw(float({b}.high), float({b}.low), float({b}.close))",
                    2,
                )
                out.add(f"{v} = float(self._i{i}.value) if self._i{i}.initialized else None", 2)
            elif t == "macd":
                x = input_var(nid, "input")
                m, s, h = (_source_var(i, k) for k in ("macd", "signal", "hist"))
                out.add(f"{m} = {s} = {h} = None", 2)
                out.add(f"if {x} is not None:", 2)
                out.add(f"self._i{i}.update_raw({x})", 3)
                out.add(f"if self._i{i}.initialized:", 3)
                out.add(f"{m} = float(self._i{i}.value)", 4)
                out.add(f"{s} = float(self._i{i}.signal)", 4)
                out.add(f"{h} = float(self._i{i}.histogram)", 4)
            elif t == "bollinger":
                x = input_var(nid, "input")
                u, mid, lo = (_source_var(i, k) for k in ("upper", "mid", "lower"))
                out.add(f"{u} = {mid} = {lo} = None", 2)
                out.add(f"if {x} is not None:", 2)
                out.add(f"self._i{i}.update_raw({x})", 3)
                out.add(f"if self._i{i}.initialized:", 3)
                out.add(f"{u} = float(self._i{i}.upper)", 4)
                out.add(f"{mid} = float(self._i{i}.middle)", 4)
                out.add(f"{lo} = float(self._i{i}.lower)", 4)
            elif t in indicators_pack.PACK_TYPES:  # Patch 2.4a
                for ind, text in indicators_pack.update_lines(
                    t, i, lambda port: input_var(nid, port), p
                ):
                    out.add(text, 2 + ind)
            elif t in conditions_pack.TYPES:  # Patch 2.4b
                for ind, text in conditions_pack.update_lines(
                    t,
                    i,
                    lambda port: input_var(nid, port) if (nid, port) in edge_to else "None",
                    p,
                    sval,
                    nid,
                ):
                    out.add(text, 2 + ind)
            elif t == volume_profile.NODE_TYPE:  # Patch 2.5
                for line in volume_profile.emit_process(
                    i, p, input_var(nid, "bar"), nid in vol_nodes
                ):
                    out.add(line, 2)
            elif t == kronos.NODE_TYPE:  # Patch 5.3
                for line in kronos.node_lines(
                    i,
                    input_var(nid, "bar"),
                    "self._kr_live" if mtf else "trade",
                    nid in late_kr,
                ):
                    out.add(line, 2)
            elif t in ("crosses_above", "crosses_below"):
                a, b = input_var(nid, "a"), input_var(nid, "b")
                v = _source_var(i, "out")
                op_prev, op_now = ("<=", ">") if t == "crosses_above" else (">=", "<")
                out.add(f"{v} = None", 2)
                out.add(f"if {a} is not None and {b} is not None:", 2)
                out.add(
                    f"{v} = self._p{i} is not None and self._p{i}[0] {op_prev} self._p{i}[1] "
                    f"and {a} {op_now} {b}",
                    3,
                )
                out.add(f"self._p{i} = ({a}, {b})", 3)
            elif t in ("greater_than", "less_than"):
                a, b = input_var(nid, "a"), input_var(nid, "b")
                v = _source_var(i, "out")
                op = ">" if t == "greater_than" else "<"
                out.add(f"{v} = None if ({a} is None or {b} is None) else ({a} {op} {b})", 2)
            elif t in ("and", "or"):
                a, b = input_var(nid, "a"), input_var(nid, "b")
                v = _source_var(i, "out")
                out.add(f"{v} = None if ({a} is None or {b} is None) else ({a} {t} {b})", 2)
            elif t == "not":
                a = input_var(nid, "a")
                v = _source_var(i, "out")
                out.add(f"{v} = None if {a} is None else (not {a})", 2)
            elif t == direction_pack.BIAS:  # Patch 2.6: (long allowed, short allowed)
                for line in direction_pack.bias_lines(
                    _source_var(i, "out"),
                    input_var(nid, "long"),
                    input_var(nid, "short") if (nid, "short") in edge_to else None,
                ):
                    out.add(line, 2)
            # actions, risk nodes and position_size emit nothing here

    if mtf:
        for src, port in held:  # last closed values of the other timeframes
            out.add(f"{_source_var(index[src], port)} = {held_attr(src, port)}", 2)
        emit_nodes(
            [n for n in order if clocks[n] in (trig_slot, timeframes.NEUTRAL)],
            trig_slot,
        )
    else:
        emit_nodes(order, trig_slot)
    if persisted_all:
        for ind, text in conditions_pack.persist_snapshot_lines(persisted_all):
            out.add(text, 2 + ind)
    # Patch 4.2 + 4.3: telemetry. Once per processed bar, after the graph was evaluated and never
    # during warm-up (`trade` is False there). Read-only; a failure is counted and swallowed.
    tele_vars, tele_blocks, tele_actions = telemetry.build_tables(
        analysis,
        order,
        index,
        edge_to,
        telemetry.assigned_top_level(out.lines[eval_start:]),
        action_order,
    )
    out.add("if trade and self._tele_on:", 2)
    out.add("try:", 3)
    out.add("self._tele_bar(", 4)
    out.add("bar,", 5)
    out.add("{", 5)
    for key, local in tele_vars:
        out.add(f"{lit(key)}: {local},", 6)
    out.add("},", 5)
    out.add("(" + "".join(f"bool({act_test(n)}), " for n in action_order).rstrip() + "),", 5)
    out.add(")", 4)
    out.add("except Exception:", 3)
    out.add("self._tele_fail()", 4)
    tables = ["TELE_BLOCKS = ("]
    tables += [f"    {row!r}," for row in tele_blocks]
    tables += [")", "TELE_ACTIONS = ("]
    tables += [f"    {row!r}," for row in tele_actions]
    tables += [")"]
    out.lines[tele_at:tele_at] = tables
    if trail is not None and trail["trail_kind"] == "atr":  # warms up on historical bars too
        out.add("# node armed_trailing_exit: ATR", 2)
        out.add("self._trail_atr.update_raw(float(bar.high), float(bar.low), float(bar.close))", 2)
    out.add()

    # ---- actions --------------------------------------------------------------------------
    check_stops_call = "self._check_stops(bar)"
    if trail is not None:
        assert trail_id is not None
        signal = input_var(trail_id, "arm") if trail["arm_kind"] == "condition" else "None"
        level = "None"
        if trail["arm_kind"] == "price_level":
            level = (
                var_value(refs[(trail_id, "arm_level")])
                if (trail_id, "arm_level") in refs
                else lit(float(trail["arm_level"]))
            )
        value = (
            var_value(refs[(trail_id, "arm_variable")])
            if trail["arm_kind"] == "variable"
            else "None"
        )
        check_stops_call = f"self._check_stops(bar, {signal}, {level}, {value})"
        if trail["arm_kind"] == "price_level":
            if (trail_id, "arm_level") in refs:  # re-read every bar; live ticks use the last one
                check_stops_call = f"self._arm_lv = {level}\n        " + check_stops_call
                live_level = "self._arm_lv"
            else:
                live_level = level
    if ledger:  # Patch 2.4c-1: roll the day, learn the day-start equity, maybe close
        check_stops_call += "\n        self._day_guard(price)"
    if te is not None:  # after the stops of the same bar
        check_stops_call += "\n        self._time_exit(int(bar.ts_event), price)"
    if rest_ids:  # Patch 2.4c-2: expire / cancel the resting entry order
        check_stops_call += "\n        self._rest_tick(int(bar.ts_event), price)"
    out.block(
        """
        if not trade:
            return
        price = float(bar.close)
        if self._flatten_only:
            self._start_exit("flatten (stop requested)", price)
            return
        if self._exit_reason is not None:
            self._exit_step(price)
            if self._exit_reason is not None:
                return  # an exit is still in progress: no entries, no other actions this bar
        @@CHECK_STOPS@@
        if self._exit_reason is not None:
            return
        if not all(ind.initialized for ind in self._indicators):
            return
""".replace("@@CHECK_STOPS@@", check_stops_call).replace(
            "        if self._exit_reason is not None:\n            return\n        if not all(",
            "        if self._exit_reason is not None or self._lv_took_exit():\n"
            "            return  # an exit bar takes no other action\n        if not all("
            if has_exits
            else "        if self._exit_reason is not None:\n            return\n        if not all(",
        ),
        2,
    )
    for nid in action_order:
        node = nodes[nid]
        p = analysis.params[nid]
        test = act_test(nid)
        out.add(f"if {test}:", 2)
        if node.type in ("market_buy", "market_sell", direction_pack.ENTER):
            if node.type == direction_pack.ENTER:  # Patch 2.6: the branch's direction
                side = "OrderSide." + direction_pack.enter_side(
                    nid, types, edge_to, analysis.params
                )
            else:
                side = "OrderSide.BUY" if node.type == "market_buy" else "OrderSide.SELL"
            size_src, _ = edge_to[(nid, "size")]
            out.add(
                f"self._enter({side}, {size_names[size_src]}, "
                f"{lit(p['close_opposite'])}, {lit(p['allow_add'])}, price)",
                3,
            )
        elif node.type == "close_position":
            out.add("self._start_exit('close_position signal', price)", 3)
        elif node.type == execution_pack.PARTIAL_CLOSE:  # Patch 2.4c-1
            out.add(
                f"self._partial_close({sval(nid, 'percent')}, {lit(p['once_per_position'])}, "
                f"{index[nid]}, price)",
                3,
            )
        elif node.type == execution_pack.REVERSE:
            size_arg = size_names[edge_to[(nid, "size")][0]] if (nid, "size") in edge_to else "None"
            out.add(f"self._reverse({size_arg}, price)", 3)
        elif node.type == execution_pack.CANCEL:
            out.add("self._cancel_orders('cancel_orders signal')", 3)
        elif node.type in execution_pack.REST_TYPES:  # Patch 2.4c-2
            is_limit = node.type == execution_pack.LIMIT_ENTRY
            level_port = "price" if is_limit else "level"
            use_level = (nid, level_port) in edge_to
            size_src, _ = edge_to[(nid, "size")]
            out.add("self._place_rest(", 3)
            out.add(f"{'limit' if is_limit else 'stop'!r},", 4)
            out.add(f"OrderSide.{p['side'].upper()},", 4)
            out.add(f"{size_names[size_src]},", 4)
            out.add(f"{lit(p['close_opposite'])},", 4)
            out.add(f"{lit(p['allow_add'])},", 4)
            out.add("price,", 4)
            out.add(f"{sval(nid, 'offset_pct')},", 4)
            out.add(f"{lit(use_level)},", 4)
            out.add(f"{input_var(nid, level_port) if use_level else 'None'},", 4)
            out.add(f"{lit(bool(p['post_only'])) if is_limit else 'False'},", 4)
            out.add(f"{sval(nid, 'expire_bars', True)},", 4)
            out.add(f"{lit(p['if_resting'] == 'replace')},", 4)
            out.add(f"{index[nid]},", 4)
            out.add(")", 3)
        elif node.type == "log_only":
            out.add(f"self.log.info('[log_only] ' + {lit(p['message'])})", 3)
    if state_vars:  # an entry order was submitted on this bar (market buy/sell or dry run)
        # (a resting entry updates them when it fills, in `_rest_filled`)
        rest_gate = " and self._rest_mark != self._entry_ts" if rest_ids else ""
        out.add(
            f"if self._entry_ts == self._{'eval' if mtf else 'last'}_ts{rest_gate}:",
            2,
        )
        for v in state_vars:
            attr = f"self._s{index[v.node_id]}"
            if v.state == "entry_price":
                out.add(f"{attr} = price", 3)
            elif v.state == "bars_since_entry":
                out.add(f"{attr} = 0.0", 3)
            else:
                out.add(f"{attr} += 1.0", 3)
    out.add("return", 2)
    out.add()
    for sl in foreign_slots:  # Patch 2.4d-1: one function per non-trigger timeframe that has blocks
        out.add(f"def _process_tf{sl}(self, bar) -> None:", 1)
        out.add(
            f"# timeframe {sl} ({feed_tf_label[sl] if sl in feed_tf_label else info['timeframes'][[t['slot'] for t in info['timeframes']].index(sl)]['interval']}): "
            "runs when one of its bars closes, then keeps the values for the trigger evaluation",
            2,
        )
        emit_nodes(
            [n for n in order if clocks[n] in (sl, timeframes.NEUTRAL)],
            sl,
        )
        for nid, row in late_kr.items():  # Patch D44: the windows of the slower Kronos blocks
            if int(row["slot"]) == sl:
                out.add(f"self._kr_push({index[nid]}, bar, self._kr_live)", 2)
        for src, port in held:
            if src_clock(src, port) == sl:
                out.add(f"{held_attr(src, port)} = {_source_var(index[src], port)}", 2)
        out.add()

    # ---- helpers (static) -----------------------------------------------------------------
    helpers = """
    def on_order_denied(self, event) -> None:
        self.log.error(f"Order DENIED: {event.reason}")
        self._exit_wait = 0  # retry an exit on the next bar

    def _net_qty(self) -> Decimal:
        total = Decimal(0)
        for pos in self.cache.positions_open(instrument_id=self._instrument_id):
            total += pos.signed_qty
        return total

    def _live_orders(self) -> list:
        seen = {}
        for order in (
            *self.cache.orders_open(instrument_id=self._instrument_id, strategy_id=self.strategy_id),
            *self.cache.orders_inflight(
                instrument_id=self._instrument_id,
                strategy_id=self.strategy_id,
            ),
        ):
            seen[str(order.client_order_id)] = order
        return list(seen.values())

    def _pending_entries(self) -> Decimal:
        total = Decimal(0)
        for order in self._live_orders():
            if not order.is_reduce_only:
                qty = order.leaves_qty.as_decimal()
                total += qty if order.side == OrderSide.BUY else -qty
        return total

    def _pending_reduce(self) -> Decimal:
        total = Decimal(0)
        for order in self._live_orders():
            if order.is_reduce_only:
                total += order.leaves_qty.as_decimal()
        return total

    def _order_max(self, instrument, market: bool = True) -> Decimal | None:
        # The largest quantity one order may have. The instrument's maximum is the limit for every
        # order type; Bybit also has a lower maximum for an order that executes as a market order
        # (market, stop market, market if touched), when the platform knows it. None = no limit known.
        limit = instrument.max_quantity.as_decimal() if instrument.max_quantity is not None else None
        if market and self._max_market_qty is not None:
            limit = self._max_market_qty if limit is None else min(limit, self._max_market_qty)
        return limit

    def _known_price(self) -> float | None:
        for price_type in (PriceType.LAST, PriceType.MID):
            price = self.cache.price(self._instrument_id, price_type)
            if price is not None:
                return float(price)
        bar = self.cache.bar(self._bar_type)
        return float(bar.close) if bar is not None else None

    def _own_net_qty(self) -> Decimal:
        total = Decimal(0)
        for pos in self.cache.positions_open(
            instrument_id=self._instrument_id,
            strategy_id=self.strategy_id,
        ):
            total += pos.signed_qty
        return total

    def _exit_done(self) -> bool:
        return self._own_net_qty() == 0 and self._pending_reduce() == 0

    def _start_exit(self, reason: str, price: float) -> None:
        # An exit is remembered until the position is flat and no reduce-only order is queued, so a
        # stop loss that needs several bars/chunks is never abandoned when price recovers.
        if not self._enable_orders:
            self._close(reason, price)  # logs only
            return
        if self._exit_reason is None:
            self._exit_reason = reason
            self._exit_alerts_left = 120
            self._exit_stall_logged = False
        self._exit_price = price
        self._exit_step(price)

    def _exit_step(self, price: float) -> None:
        if self._exit_reason is None:
            return
        if self._exit_done():
            self._exit_reason = None
            return
        self._close(self._exit_reason, price)
        self._schedule_exit_alert()

    def _schedule_exit_alert(self) -> None:
        # continue the exit within the bar (matters for hourly/daily bars)
        if self._exit_alert_pending:
            return
        if self._exit_alerts_left <= 0:
            if not self._exit_stall_logged:
                self._exit_stall_logged = True
                self.log.error(
                    f"Exit ({self._exit_reason}) is still not complete after 120 retries; "
                    "continuing on bars only. Check the position and orders."
                )
            return
        self._exit_alerts_left -= 1
        self._exit_alert_seq += 1
        self._exit_alert_pending = True
        self.clock.set_time_alert_ns(
            f"exit-{self._exit_alert_seq}",
            self.clock.timestamp_ns() + 1_000_000_000,
            self._on_exit_alert,
        )

    def _on_exit_alert(self, event) -> None:
        self._exit_alert_pending = False
        # price chunks at the highest known price: a buy-to-close is priced at the ask by the risk
        # engine, so a stale (lower) bar close could get continuation chunks denied
        live = self._known_price()
        known = [p for p in (live, self._last_close, self._exit_price) if p and p > 0]
        self._exit_step(max(known) if known else 0.0)

    def _close(self, reason: str, price: float, limit: int | None = MAX_CLOSE_ORDERS_PER_BAR) -> bool:
        # Returns True when every open position is (being) fully closed.
        # With an order notional limit the risk engine denies plain reduce-only market orders larger
        # than the cap (only StopMarket/MIT close_position orders are exempt), so exits are submitted
        # in reduce-only chunks of at most 95 % of the cap instead of close_all_positions().
        # The same holds for the largest order quantity (the instrument's, or Bybit's lower one for
        # market orders): a position above it is closed in chunks of at most that quantity.
        positions = list(
            self.cache.positions_open(
                instrument_id=self._instrument_id,
                strategy_id=self.strategy_id,
            )
        )
        if not positions:
            return self._net_qty() == 0
        if not self._enable_orders:
            self.log.info(f"[dry-run] would close position ({reason})")
            return True
        instrument = self.cache.instrument(self._instrument_id)
        order_max = self._order_max(instrument) if instrument is not None else None
        too_big = order_max is not None and any(p.quantity.as_decimal() > order_max for p in positions)
        if (self._max_order_notional is None or instrument is None or price <= 0) and not too_big:
            if self._exit_wait > 0:
                return True
            self.log.info(f"Closing position ({reason})")
            self.close_all_positions(self._instrument_id)
            self._exit_wait = 2
            return True
        increment = instrument.size_increment.as_decimal()
        if self._max_order_notional is None or price <= 0:
            chunk = order_max
        else:
            chunk = Decimal(repr(0.95 * self._max_order_notional)) / Decimal(repr(price))
            if order_max is not None:
                chunk = min(chunk, order_max)
        chunk = (chunk // increment) * increment
        if chunk <= 0:
            self.log.error(f"Cannot close ({reason}): the largest order is below one lot")
            return False
        pending = self._pending_reduce()
        submitted = 0
        complete = True
        for pos in positions:
            remaining = pos.quantity.as_decimal()
            covered = min(pending, remaining)
            pending -= covered
            remaining -= covered
            side = OrderSide.SELL if pos.signed_qty > 0 else OrderSide.BUY
            while remaining > 0:
                if limit is not None and submitted >= limit:
                    complete = False
                    break
                qty = min(chunk, remaining)
                order = self.order_factory.market(
                    self._instrument_id,
                    side,
                    instrument.make_qty(qty),
                    reduce_only=True,
                )
                self.submit_order(order, position_id=pos.id)
                remaining -= qty
                submitted += 1
        if submitted:
            self.log.info(f"Closing position with {submitted} reduce-only order(s) ({reason})")
        return complete

    def _check_stops(self, bar: Bar) -> None:
        if GRAPH_STOP_LOSS_PCT is None and GRAPH_TAKE_PROFIT_PCT is None:
            return
        high, low, price = float(bar.high), float(bar.low), float(bar.close)
        for pos in self.cache.positions_open(
            instrument_id=self._instrument_id,
            strategy_id=self.strategy_id,
        ):
            entry = float(pos.avg_px_open)
            if entry <= 0:
                continue
            is_long = pos.signed_qty > 0
            sl = GRAPH_STOP_LOSS_PCT
            tp = GRAPH_TAKE_PROFIT_PCT
            if is_long:
                sl_hit = sl is not None and low <= entry * (1.0 - sl / 100.0)
                tp_hit = tp is not None and high >= entry * (1.0 + tp / 100.0)
            else:
                sl_hit = sl is not None and high >= entry * (1.0 + sl / 100.0)
                tp_hit = tp is not None and low <= entry * (1.0 - tp / 100.0)
            if sl_hit:
                self._start_exit("stop loss", price)
            elif tp_hit:
                self._start_exit("take profit", price)

    def _equity(self, instrument) -> float | None:
        code = instrument.quote_currency.code
        for currency, money in self.portfolio.equity(instrument.id.venue).items():
            if currency.code == code:
                return float(money)
        return None

    def _size(self, spec, instrument, price: float) -> Decimal | None:
        mode, value = spec
        if mode == "fixed_qty":
            return Decimal(repr(value))
        equity = self._equity(instrument)
        if equity is None or equity <= 0 or price <= 0:
            self.log.warning("Equity unavailable; cannot size a percent-of-equity order")
            return None
        return Decimal(repr(equity * value / 100.0 * self._leverage / price))

    def _skip(self, reason: str, detail: str) -> None:
        # Count every skipped entry; log the first of each reason at WARNING and then at most one
        # WARNING per reason per hour of strategy time (with the running count).
        now = self.clock.timestamp_ns()
        entry = self.skip_stats.get(reason)
        if entry is None:
            entry = {"count": 0, "detail": detail, "first_ts": now, "last_ts": now}
            self.skip_stats[reason] = entry
        entry["count"] += 1
        entry["last_ts"] = now
        last = self._skip_warned_ns.get(reason)
        if last is not None and now - last < SKIP_LOG_INTERVAL_NS:
            return
        self._skip_warned_ns[reason] = now
        text = f"Entry skipped [{reason}] (count {entry['count']}): {detail}"
        if reason in SKIP_INFO_REASONS:
            self.log.info(text)
        else:
            self.log.warning(text)

    def _enter(
        self,
        side: OrderSide,
        size_spec,
        close_opposite: bool,
        allow_add: bool,
        price: float,
    ) -> None:
        instrument = self.cache.instrument(self._instrument_id)
        if instrument is None or self._cooldown_left > 0 or price <= 0:
            return
        if self._exit_reason is not None or self._pending_reduce() > 0:
            return  # an exit is in progress: never add to a position that is being closed
        if self._entry_ts == self._last_ts:
            return  # at most one entry per bar, however many action nodes fire
        sign = 1 if side == OrderSide.BUY else -1
        net = self._net_qty()
        exposure = net + self._pending_entries()  # positions (any owner) + queued entry orders
        same = exposure * sign > 0
        opposite = exposure * sign < 0
        if same and not allow_add:
            return
        if opposite and self._exit_wait > 0:
            return
        flip = opposite and close_opposite
        effective = Decimal(0) if flip else exposure
        qty = self._size(size_spec, instrument, price)
        if qty is None:
            return
        # `limiter` remembers which limit last reduced the size, so a skipped entry can say why
        initial = qty
        limiter = "size_below_min" if size_spec[0] == "fixed_qty" else "percent_equity_too_small"
        cap_note = ""
        if self._max_position is not None:
            room = Decimal(repr(self._max_position)) - sign * effective
            if room <= qty:
                limiter = "max_position"
                cap_note = f"max position {self._max_position}, room {room}"
            qty = min(qty, room)
        if self._max_order_notional is not None:
            # live market orders are priced at the ask/bid, so leave 3 % head-room under the cap
            cap = Decimal("0.97") * Decimal(repr(self._max_order_notional)) / Decimal(repr(price))
            if cap <= qty:
                limiter = "max_order_notional_too_low"
                cap_note = f"max order notional {self._max_order_notional} at price {price}"
            qty = min(qty, cap)
            # a full exit must fit in ONE bar of chunks even if price rises 25 %
            lot = instrument.size_increment.as_decimal()
            chunk = Decimal(repr(0.95 * self._max_order_notional)) / Decimal(repr(price * 1.25))
            exit_max = self._order_max(instrument)  # an exit chunk is a market order too
            by_max = ""
            if exit_max is not None and exit_max < chunk:
                chunk, by_max = exit_max, ", cut to the largest order"
            chunk = (chunk // lot) * lot
            chunk_cap = MAX_CLOSE_ORDERS_PER_BAR * chunk - sign * effective
            if chunk_cap <= qty:
                limiter = "chunk_cap"
                cap_note = (
                    f"max order notional {self._max_order_notional}: an exit chunk "
                    f"(95 % of the cap at +25 % price{by_max}) is {chunk}, 5-chunk limit "
                    f"{MAX_CLOSE_ORDERS_PER_BAR * chunk}"
                )
            qty = min(qty, chunk_cap)
        market_order = True  # an entry is a market order unless it rests as a limit order
        order_max = self._order_max(instrument, market_order)
        if order_max is not None:
            if order_max <= qty:
                limiter = "instrument_max_qty"
                cap_note = f"instrument max quantity {instrument.max_quantity}"
                if market_order and order_max == self._max_market_qty:
                    cap_note = (
                        f"max market order quantity {order_max.normalize():f} (Bybit's limit for market orders)"
                    )
            qty = min(qty, order_max)
        increment = instrument.size_increment.as_decimal()
        qty = (qty // increment) * increment
        minimum = instrument.min_quantity
        min_order = increment
        if minimum is not None and minimum.as_decimal() > increment:
            min_order = minimum.as_decimal()
        if qty <= 0 or (minimum is not None and qty < minimum.as_decimal()):
            symbol = str(self._instrument_id.symbol).split("-")[0]
            where = f"{symbol} min order {min_order} (lot {increment})"
            if limiter == "max_position":
                if self._max_position < min_order:
                    limiter = "max_position_below_lot"
                    detail = f"max position {self._max_position} < {where}"
                else:
                    limiter = "max_position_reached"
                    detail = f"{cap_note}; min order is {min_order}"
            elif limiter == "size_below_min":
                detail = f"order size {initial} < {where}"
            elif limiter == "percent_equity_too_small":
                times = f" x {self._leverage:g}" if self._leverage != 1.0 else ""
                detail = f"{size_spec[1]}% of equity{times} = {initial} {symbol} < {where}"
            elif limiter == "chunk_cap":
                if chunk > 0 and sign * effective > 0:
                    limiter = "max_position_reached"
                    detail = (
                        f"position {effective} at the 5-chunk limit {MAX_CLOSE_ORDERS_PER_BAR * chunk} "
                        f"of max order notional {self._max_order_notional}"
                    )
                else:
                    limiter = "max_order_notional_too_low"
                    detail = f"{cap_note}; allows {qty} < {where}"
            elif limiter == "max_order_notional_too_low":
                detail = f"{cap_note} allows {qty} < {where}"
            elif limiter == "instrument_max_qty":
                detail = f"{cap_note} is below {where}"
            else:
                limiter = "other"
                detail = f"order size {qty} (requested {initial}) not tradable, {where}"
            self._skip(limiter, detail)
            return
        min_notional = instrument.min_notional
        if min_notional is not None and float(qty) * price < float(min_notional):
            self._skip(
                "below_min_notional",
                f"order notional {float(qty) * price:.4f} < instrument min notional "
                f"{float(min_notional)} (size {qty} at price {price})",
            )
            return
        if not self._enable_orders:
            self._entry_ts = self._last_ts
            self.log.info(f"[dry-run] would {side.name} {qty} @ ~{price}")
            return
        if flip and not self._close("reverse", price):
            self._start_exit("reverse", price)  # needs more than one bar of chunks: keep exiting
            return
        order = self.order_factory.market(self._instrument_id, side, instrument.make_qty(qty))
        self.submit_order(order)
        self._entry_ts = self._last_ts
        self._cooldown_left = GRAPH_COOLDOWN_BARS
"""
    if rs_ids:  # Patch 2.4c-1
        helpers = execution_pack.patch_enter_for_risk_size(helpers)
    if ledger:
        helpers = execution_pack.patch_enter_for_day_guards(helpers, True)
    if rest_ids:  # Patch 2.4c-2
        helpers = execution_pack.patch_enter_for_resting(helpers, ledger)
        helpers = execution_pack.patch_denied_for_resting(helpers)
    if trail is not None:
        trail_stops = (
            execution_pack.be_trail_stops(exits.TRAIL_STOPS)
            if be is not None
            else exits.TRAIL_STOPS
        )
        if rest_ids:  # Patch 2.4c-2: the fill bar's range before the fill is not the position's
            trail_stops = execution_pack.patch_stops_for_resting(trail_stops)
        helpers = _with_trailing(helpers, trail_stops, trail["trail_kind"] == "profit_steps")
    else:
        if pc_ids:  # Patch 2.4c-1: the partial exit path of the trailing exit
            helpers = _with_keep(helpers)
        if has_exits:  # Patch 2.7: stop loss / take profit only
            start = helpers.index("    def _check_stops(self, bar: Bar) -> None:\n")
            end = helpers.index("    def _equity(self, instrument)")
            stops = (
                execution_pack.be_plain_stops(exits.PLAIN_STOPS)
                if be is not None
                else exits.PLAIN_STOPS
            )
            if rest_ids:  # Patch 2.4c-2
                stops = execution_pack.patch_stops_for_resting(stops)
            helpers = helpers[:start] + stops.lstrip(NL) + NL + helpers[end:]
    if rest_ids:  # an exit that starts cancels the resting entry (after the `keep` patch)
        helpers = execution_pack.patch_start_exit_for_resting(helpers)
    if has_exits:
        # the resting level orders of a backtest are not "an exit in progress"
        old_pending = "            if order.is_reduce_only:\n                total += order.leaves_qty.as_decimal()\n"
        if helpers.count(old_pending) != 1:
            raise CodegenError("template drift in _pending_reduce")
        helpers = helpers.replace(
            old_pending,
            "            if order.is_reduce_only and str(order.client_order_id) not in self._lv:\n"
            "                total += order.leaves_qty.as_decimal()\n",
        )
        common = exits.COMMON
        lv_parts = ([exits.LV_TRAIL] if trail is not None else []) + (
            [execution_pack.LV_BE] if be is not None else []
        )
        if trail is not None:
            common = (
                common.replace("@@START_EXIT@@", "self._start_exit(reason, price, held)")
                .replace(
                    "@@MARK_STEP@@",
                    f"self._stops_step(px, px, px, None, {live_level}, None, 1)",
                )
                .replace("@@LV_TRAIL@@", (NL + "        ").join(lv_parts))
                .replace("@@LV_FILLED@@", exits.LV_FILLED_TRAIL)
            )
        else:
            common = (
                common.replace("@@START_EXIT@@", "self._start_exit(reason, price)")
                .replace("@@MARK_STEP@@", "self._stops_step(px, px, px, True)")
                .replace(
                    "        @@LV_TRAIL@@\n",
                    "        " + (NL + "        ").join(lv_parts) + NL if lv_parts else "",
                )
                .replace("            @@LV_FILLED@@\n", "")
            )
        if rest_ids:  # the fill / rejection of the resting entry are handled first
            common = _swap(
                common,
                "    def on_order_filled(self, event) -> None:\n        if not self._level_exits:\n",
                "    def on_order_filled(self, event) -> None:\n"
                "        self._rest_filled(event)\n        if not self._level_exits:\n",
            )
            common = _swap(
                common,
                "    def on_order_rejected(self, event) -> None:\n        item = ",
                "    def on_order_rejected(self, event) -> None:\n"
                "        self._rest_rejected(event)\n        item = ",
            )
        helpers += common
    # Patch 2.4c-1: the runtime text of the blocks that are in the graph
    if has_exits and (pc_ids or te is not None or dl is not None):
        # a partial / time / daily-loss exit that completes in the 1 s exit alert must re-align the
        # resting level orders at once (a backtest), or the next bar would run without them
        old = "        if self._exit_done():\n            self._exit_reason = None\n"
        if "self._exit_keep = None" in helpers:
            old += "            self._exit_keep = None\n"
        helpers = _swap(helpers, old, old + "            self._level_sync()\n")
    snapshot_values = conditions_pack.snapshot_values(persisted_all) if ledger else ""
    if be is not None:
        helpers += execution_pack.BE_METHODS
    if te is not None:
        helpers += execution_pack.TE_METHODS
    if pc_ids:
        helpers += execution_pack.PC_METHODS
    if rv_ids:
        helpers += (
            execution_pack.patch_reverse_for_resting(execution_pack.REVERSE_METHODS)
            if rest_ids
            else execution_pack.REVERSE_METHODS
        )
    if cx_ids:
        cancel_text = execution_pack.CANCEL_METHODS
        if rest_ids:
            cancel_text = execution_pack.patch_cancel_for_resting(cancel_text)
        helpers += cancel_text.replace(
            "@@NOT_LEVEL@@", execution_pack.NOT_LEVEL if has_exits else ""
        )
    if rs_ids:
        helpers += execution_pack.RISK_SIZE_METHODS
    if ledger:
        helpers += execution_pack.ledger_methods(
            dl is not None, mt is not None, snapshot_values, bool(rest_ids)
        )
    if rest_ids:
        rest_vars: list[str] = []  # the state variables a resting entry updates when it fills
        for v in state_vars:
            attr = f"self._s{index[v.node_id]}"
            if v.state == "entry_price":
                rest_vars.append(f"{attr} = float(event.last_px)")
            elif v.state == "bars_since_entry":
                rest_vars.append(f"{attr} = 0.0")
            else:
                rest_vars.append(f"{attr} += 1.0")
        helpers += execution_pack.rest_methods(ledger, dl is not None, has_exits, rest_vars)
        if not has_exits:
            helpers += execution_pack.REST_ORDER_HANDLERS_PLAIN
    helpers = _with_telemetry(helpers, mtf, trail is not None, be is not None)
    # a risk guard read from a variable lives on the instance instead of the module constant
    for const, attr, rtype, pname in (
        ("GRAPH_STOP_LOSS_PCT", "self._sl_pct", "stop_loss", "percent"),
        ("GRAPH_TAKE_PROFIT_PCT", "self._tp_pct", "take_profit", "percent"),
        ("GRAPH_COOLDOWN_BARS", "self._cooldown_bars", "cooldown", "bars"),
    ):
        if rtype in risk and (risk_id[rtype], pname) in refs:
            if const not in helpers:
                raise CodegenError(f"template drift: {const} not found")
            helpers = helpers.replace(const, attr)
    if (
        mtf
    ):  # one entry per trigger EVALUATION (a base bar can complete two trigger bars after a gap)
        helpers = helpers.replace(
            "self._entry_ts == self._last_ts", "self._entry_ts == self._eval_ts"
        )
        helpers = helpers.replace(
            "self._entry_ts = self._last_ts", "self._entry_ts = self._eval_ts"
        )
    out.block(helpers, 1)
    if uses_entry_px:
        out.add()
        out.block(
            """
    def _entry_px(self) -> float | None:
        for pos in self.cache.positions_open(
            instrument_id=self._instrument_id,
            strategy_id=self.strategy_id,
        ):
            return float(pos.avg_px_open)
        return None
""",
            1,
        )
    out.add()
    out.add()
    out.block(
        """
def create_strategy(instrument_id: str, bar_type: str, options: dict) -> GraphStrategy:
    allowed = (
        "slot",
        "max_order_notional",
        "max_position_qty",
        "max_market_qty",
        "sizing_leverage",
        "enable_orders",
        "close_positions_on_stop",
        "request_warmup",
        "telemetry",
        "flatten_only",
    )
    kwargs = {key: options[key] for key in allowed if key in options}
    return GraphStrategy(
        GraphStrategyConfig(instrument_id=instrument_id, bar_type=bar_type, **kwargs),
    )
""".replace(
            '        "flatten_only",\n    )',
            '        "flatten_only",\n        "inputs",\n    )'
            if declared_inputs
            else '        "flatten_only",\n    )',
        ).replace(
            '        "flatten_only",\n',
            '        "flatten_only",\n        "level_exits",\n'
            if has_exits
            else '        "flatten_only",\n',
        )
    )
    return "\n".join(out.lines).rstrip() + "\n"
