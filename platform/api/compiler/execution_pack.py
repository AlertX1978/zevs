"""
Patch 2.4c-1 "Execution & risk blocks, part 1": the blocks that need no resting entry order.

Eight blocks, self-contained here (the rest of the compiler only has one-line hooks):

    partial_close      (action)  closes X % of the open position through the chunked exit path
    reverse_position   (action)  flips the open position through `_enter` (never opens from flat)
    cancel_orders      (action)  cancels this strategy's resting ENTRY-side orders (never exit orders)
    risk_percent_size  (risk)    a size source: equity x risk % / (price x stop distance %)
    break_even_stop    (risk)    once in profit by X %, the stop moves to entry +- offset
    time_exit          (risk)    closes the position after N bars of the strategy's clock
    daily_loss_limit   (risk)    blocks new entries (optionally closes) after a realised loss today
    max_trades_per_day (risk)    blocks new entries after N entries today

Everything emitted into a generated module comes from the static text below; the compiler only swaps
the `@@...@@` placeholders and `lit()` / variable attributes in. A graph without any of these blocks
compiles exactly as before (version lines aside).

Semantics (exact)
-----------------
Partial close   `pct` % of the position quantity, rounded DOWN to the lot step. If that part is below
                the minimum order size nothing is closed (logged). If what would REMAIN is below the
                minimum order size the WHOLE position is closed instead (never an unclosable dust
                remainder). 100 % therefore closes everything. It goes through `_start_exit(keep=...)`:
                reduce-only, `max_order_notional` chunks, the exit-in-progress rules, dry-run logs.
                By default it fires once per position (`once_per_position`), so a signal that stays
                true does not keep closing pieces; the memory is not persisted. Flat: nothing.
Reverse         Flat: nothing (logged as the skip reason `reverse_flat`). Otherwise the opposite
                market entry through `_enter(close_opposite=True, allow_add=False)`: the size is the
                `size` input's, or, with none connected, the quantity of the position being closed.
                Cooldown, position cap, notional caps, one entry per bar, the entry guards below and
                the node-id order of actions all apply, as for a market entry.
Cancel          Open or in-flight orders of this strategy and instrument that are NOT reduce-only.
                Reduce-only orders (exit chunks, the backtest level exits, a break-even stop) are
                never touched. Resting entry orders of a later patch are cancelled by the same code.
Risk size       qty = equity x risk% / 100 / (price x stop% / 100), never more than
                equity x leverage / price (the D4 leverage is the margin ceiling, it does not scale
                the risk). stop% = the `stop_pct` input when connected, else the `stop_pct`
                parameter when > 0, else the Stop loss % block. No stop at all is a compile error;
                a stop <= 0 / no value / no equity skips the entry with a log line.
Break-even      See `BE_METHODS`. Arms when the profit reaches `trigger_pct` (live: on the 1 s mark
                price; backtest / bar fallback: when a bar CLOSES there), then the stop is
                entry x (1 +- offset/100). Live it exits on the mark price; in a backtest it rests
                as a reduce-only STOP_MARKET from the next bar. Precedence: of the stop-type exits
                that are hit (stop loss, break-even, trailing) the level CLOSEST to the price wins,
                a tie goes to the stop loss. A take profit hit on the same bar loses to a stop in
                the live and bar-close checks; in a backtest the resting orders decide, and the
                simulated bar path visits the high first (a long fills the target, a short its
                stop), as for the stop loss.
                State (armed, level) is not persisted, like the trail's.
Time exit       age = (bar close - the entry bar's close) / bar length, where the entry bar's close
                is the position's `ts_opened` floored to the bar grid: exit when age >= N (an entry
                made at a bar close exits at the close of the N-th following bar). Adds and partial
                closes do not restart the count; a reversal is a new position. No persisted state:
                the position's own `ts_opened` carries it through a restart.
Daily loss      Loss realised since 00:00 UTC (the clock's time: simulated in a backtest), tracked
                from the position events (PnL including fees) in the quote currency. At or beyond
                the limit (an amount, or % of the equity at the start of the day) new entries are
                blocked until 00:00 UTC; optionally the open position is closed once a day.
Max trades      Entries made today (market entries incl. adds and the opening leg of a reversal,
                dry-run entries too); at or beyond N new entries are blocked until 00:00 UTC.
Both day guards share ONE ledger `(day, entries, realised pnl, start-of-day equity)` that the D7
persistence saves per deployment (the node is unchanged: it only needs `export_state` /
`import_state`); a restart on the same day restores it, another day starts it empty.
"""

from __future__ import annotations

from typing import Any

PARTIAL_CLOSE = "partial_close"
REVERSE = "reverse_position"
CANCEL = "cancel_orders"
RISK_SIZE = "risk_percent_size"
BREAK_EVEN = "break_even_stop"
TIME_EXIT = "time_exit"
DAILY_LOSS = "daily_loss_limit"
MAX_TRADES = "max_trades_per_day"
LIMIT_ENTRY = "limit_entry"  # Patch 2.4c-2
STOP_ENTRY = "stop_entry"  # Patch 2.4c-2

# the two resting entry blocks of Patch 2.4c-2
REST_TYPES: tuple[str, ...] = (LIMIT_ENTRY, STOP_ENTRY)
ACTION_TYPES: tuple[str, ...] = (PARTIAL_CLOSE, REVERSE, CANCEL, *REST_TYPES)
GUARD_TYPES: tuple[str, ...] = (BREAK_EVEN, TIME_EXIT, DAILY_LOSS, MAX_TRADES)
TYPES: frozenset[str] = frozenset((*ACTION_TYPES, RISK_SIZE, *GUARD_TYPES))
# the blocks of Patch 2.4c-1 only (their registry order is fixed; the 2.4c-2 blocks follow them)
# actions that place or cancel orders (they make a graph an order-placing one)
ORDER_ACTIONS: tuple[str, ...] = ACTION_TYPES
# the order in which actions of one bar run: exits first, then cancels, then entries (node id order)
ACTION_PRIORITY = {"close_position": 0, PARTIAL_CLOSE: 1, CANCEL: 2}
# the day-guard ledger is persisted as one pseudo block (see conditions_pack.persist_methods)
LEDGER_TYPE = "day_ledger"
DAY_NS = 86_400_000_000_000


# ---- registry ----------------------------------------------------------------------------------
def build_nodes(node_spec: Any, param_spec: Any, port_spec: Any) -> tuple[Any, ...]:
    """
    The registry specs of the pack (`registry.py` passes its `NodeSpec`, `ParamSpec`, `PortSpec`).
    The wording avoids the labels of the older blocks (the palette search matches descriptions).
    """
    when = port_spec("when", "bool", "When")
    return (
        node_spec(
            PARTIAL_CLOSE,
            "action",
            "Partial close %",
            "Closes this share of the open position at market when the signal is true, with "
            "reduce-only orders (split into pieces under the order notional limit). The amount is "
            "rounded down to the lot step. If that is below the minimum order size nothing is "
            "closed; if what would remain is below the minimum order size the whole position is "
            "closed instead. By default it fires once per position (not remembered across a "
            "restart, and a share skipped for being too small also counts as fired), so a signal "
            "that stays true does not keep closing pieces. Does nothing "
            "while flat. Runs before the entry blocks of the same bar.",
            params=(
                param_spec(
                    "percent",
                    "float",
                    "Percent of the position",
                    50.0,
                    0.01,
                    100.0,
                    ref="static",
                    description="Share of the open position to close; 100 closes all of it.",
                ),
                param_spec(
                    "once_per_position",
                    "bool",
                    "Once per position",
                    True,
                    description="Fire at most once for each position. Turn off to close a share "
                    "again on every bar where the signal is true.",
                ),
            ),
            inputs=(when,),
        ),
        node_spec(
            REVERSE,
            "action",
            "Reverse position",
            "Flips the open position when the signal is true: it closes it and opens the "
            "opposite one. The new size comes from the connected size block, or, with none "
            "connected, equals the quantity of the position being closed. While flat it does "
            "nothing (it never opens a position by itself). It follows the entry rules of the "
            "market order blocks: waiting period, position cap, order notional limit, one entry per "
            "bar and the entry guards (daily loss, trades per day) all apply.",
            inputs=(when, port_spec("size", "size", "Size", required=False)),
        ),
        node_spec(
            CANCEL,
            "action",
            "Cancel open orders",
            "Cancels this strategy's resting orders that open or add to a position (for example "
            "an unfilled limit entry) when the signal is true. It never cancels exit orders: "
            "stop, target, trailing and break-even exits and orders that are closing the "
            "position stay in place. With market orders nothing rests, so it has an effect "
            "only together with resting entry orders.",
            inputs=(when,),
        ),
        node_spec(
            RISK_SIZE,
            "risk",
            "Risk-based size",
            "Order size from the loss you accept: quantity = account equity x risk % / (entry "
            "price x stop distance %), so reaching the stop loses about the risk % of equity. "
            "The stop distance is the 'Stop distance' input when connected, else the stop "
            "distance parameter when above 0, else the percent of the stop loss block of the "
            "graph (none of the three is an error). Never larger than equity x leverage / price "
            "(the run's leverage is the ceiling, it does not scale the risk). The position cap, "
            "order notional limit, lot step and minimum order size still apply. An entry is "
            "skipped, with a log line, when the stop distance is 0 or below, has no value, or no "
            "equity is known. Connect its Size output to an entry block.",
            params=(
                param_spec(
                    "risk_percent",
                    "float",
                    "Risk (% of equity)",
                    1.0,
                    0.01,
                    100.0,
                    ref="static",
                    description="Share of the account equity lost when the stop is hit.",
                ),
                param_spec(
                    "stop_pct",
                    "float",
                    "Stop distance (%)",
                    0.0,
                    0.0,
                    99.0,
                    ref="static",
                    description="Stop distance as a percent of the entry price. 0 = use the "
                    "stop loss block of the graph. A connected 'Stop distance' input wins over "
                    "both.",
                ),
            ),
            inputs=(
                port_spec(
                    "stop_pct",
                    "series",
                    "Stop distance (%)",
                    required=False,
                ),
            ),
            outputs=(port_spec("size", "size", "Size"),),
        ),
        node_spec(
            BREAK_EVEN,
            "risk",
            "Break-even stop",
            "Once the profit of the position reaches the trigger %, the stop moves to the entry "
            "price plus the offset % (minus it for a short); the position is closed at market "
            "if price falls back to that level. Live, on a LINEAR or INVERSE contract, both the "
            "trigger and the stop are checked once a second on the Bybit mark price (no mark "
            "price for 10 s: the bar-close check with the bar high / low takes over; SPOT has no "
            "mark price). In a backtest only bars exist (trade bars, not mark price): it arms "
            "when a bar CLOSES at or beyond the trigger, and from the next bar a reduce-only stop "
            "order rests at the break-even level, filling there (at the open if the bar gaps "
            "through it). Together with a stop loss block, or a trailing exit, the level closest "
            "to the price wins (a tie goes to the stop loss). If one bar touches both the stop "
            "and the target: the live and bar-close checks take the stop; a backtest long fills "
            "the target (the simulated bar path visits the high first), a short takes its stop. "
            "Its state is not saved: after a restart it starts disarmed and arms again when the "
            "profit reaches the trigger. One per strategy.",
            params=(
                param_spec(
                    "trigger_pct",
                    "float",
                    "Trigger at profit (%)",
                    1.0,
                    0.01,
                    1000.0,
                    ref="static",
                    description="The profit, in % of the entry price, that arms the stop.",
                ),
                param_spec(
                    "offset_pct",
                    "float",
                    "Offset (%)",
                    0.0,
                    0.0,
                    1000.0,
                    ref="static",
                    description="Where the stop sits once armed: entry price + this % (a long) "
                    "or - this % (a short). Must be below the trigger.",
                ),
            ),
            singleton=True,
        ),
        node_spec(
            TIME_EXIT,
            "risk",
            "Time exit (bars)",
            "Closes the position at market once it has been open for this many bars of the "
            "strategy's clock (the trigger timeframe when several are used). Counted from the "
            "bar the entry was made on: an entry made at one bar close exits at the close of "
            "the Nth bar after it. Adds to the position and partial closes do not restart the "
            "count, a reversal starts a new one. It works from the time the position was "
            "opened, so a restart needs no saved state (a position adopted from the exchange "
            "counts from the opening time the platform has for it; a position rebuilt by "
            "reconciliation, with no saved cache, may carry the reconciliation time and then "
            "counts from the restart, so it exits later, never earlier). Exits are also tested "
            "after the stops of the same bar. One per strategy.",
            params=(
                param_spec(
                    "bars",
                    "int",
                    "Bars",
                    20,
                    1,
                    100000,
                    ref="static",
                    description="Number of bars the position may stay open.",
                ),
            ),
            singleton=True,
        ),
        node_spec(
            DAILY_LOSS,
            "risk",
            "Daily loss limit",
            "Blocks new entries for the rest of each day (UTC) once the loss realised since "
            "00:00 UTC reaches the limit: an amount in the quote currency, or a percent of the "
            "equity at the start of that day. Optionally it also closes the open position (once "
            "a day). Only realised results count, fees included; the unrealised loss of the open "
            "position does not (use a stop for that). Exits are never blocked, and an order of the "
            "other side (a flip, a reversal) still closes the open position while it opens "
            "nothing. The count is "
            "saved per deployment and survives a restart; it starts again at 00:00 UTC (the "
            "simulated time in a backtest). One per strategy.",
            params=(
                param_spec(
                    "limit_kind",
                    "enum",
                    "Limit is",
                    "percent_equity",
                    choices=("amount", "percent_equity"),
                    description="amount: a loss in the quote currency (USDT for a linear "
                    "contract); percent_equity: a percent of the equity at the start of the day.",
                ),
                param_spec(
                    "limit_amount",
                    "float",
                    "Loss limit (quote currency)",
                    100.0,
                    0.01,
                    1e12,
                    ref="static",
                    show_if=(("limit_kind", ("amount",)),),
                ),
                param_spec(
                    "limit_percent",
                    "float",
                    "Loss limit (% of day-start equity)",
                    2.0,
                    0.01,
                    100.0,
                    ref="static",
                    show_if=(("limit_kind", ("percent_equity",)),),
                ),
                param_spec(
                    "close_open",
                    "bool",
                    "Also close the open position",
                    False,
                    description="When the limit is reached, close the open position (once a "
                    "day) in addition to blocking new entries.",
                ),
            ),
            singleton=True,
        ),
        node_spec(
            MAX_TRADES,
            "risk",
            "Max trades per day",
            "Blocks new entries once this many entries have been made on the current day (each "
            "day starts at 00:00 UTC). Every entry order counts, adds and the opening leg of a "
            "reversal included; exits do not, and an order of the other side still closes the open "
            "position while it opens nothing. The count is saved per deployment and survives a "
            "restart; in a backtest it follows the simulated time. One per strategy.",
            params=(
                param_spec(
                    "max_trades",
                    "int",
                    "Entries per day",
                    5,
                    1,
                    10000,
                    ref="static",
                    description="The most entries allowed in one day.",
                ),
            ),
            singleton=True,
        ),
        node_spec(
            LIMIT_ENTRY,
            "action",
            "Limit entry",
            "Places a resting LIMIT order to open (or add to) a position when the signal is "
            "true, instead of trading at market. The price is the signal bar's close moved by "
            "the offset % (below it for a buy, above it for a sell), or the connected 'Price' "
            "input. Post-only (on by default) makes the exchange reject an order that would "
            "fill at once as a taker; the rejection is logged and the order is not sent again "
            "on the same bar. An order that has rested for the given number of bars of the "
            "strategy's clock without a fill is cancelled (bars are counted from the one that "
            "placed it: 5 means it can fill during the next 5 bars). It is also cancelled when "
            "an exit starts, when the daily loss limit is reached, and by a block that cancels "
            "orders. At most one entry order rests at a time: a new signal is ignored, or, with "
            "'If an order rests' = replace, the same block moves the price of its order and "
            "restarts the count. Waiting period, position cap, order notional limit and the "
            "day guards are checked when the order is placed; the size is worked out at the "
            "limit price. For the trades-per-day count an entry counts when placed and is "
            "given back if the order ends with no fill. A restart cancels an order left "
            "resting. Once filled it is an ordinary position with the same stop, target and "
            "exit blocks. With 'Close opposite first' off, no order is placed against an open "
            "position on the other side.",
            params=(
                param_spec(
                    "side",
                    "enum",
                    "Side",
                    "buy",
                    choices=("buy", "sell"),
                    description="buy: the order rests below the close; sell: above it.",
                ),
                param_spec(
                    "offset_pct",
                    "float",
                    "Offset from the close (%)",
                    0.2,
                    0.0,
                    50.0,
                    ref="static",
                    description="Distance of the limit price from the signal bar's close. "
                    "Ignored when the 'Price' input is connected.",
                ),
                param_spec(
                    "post_only",
                    "bool",
                    "Post-only",
                    True,
                    description="Reject the order instead of taking liquidity if it would "
                    "fill at once. Turn off to let an order that crosses fill as a taker.",
                ),
                param_spec(
                    "expire_bars",
                    "int",
                    "Cancel after (bars)",
                    5,
                    1,
                    100000,
                    ref="static",
                    description="Bars of the strategy's clock the order may rest before it "
                    "is cancelled.",
                ),
                param_spec(
                    "if_resting",
                    "enum",
                    "If an order rests",
                    "ignore",
                    choices=("ignore", "replace"),
                    description="ignore: a new signal does nothing while an entry order "
                    "rests. replace: this block moves its resting order to the new price and "
                    "restarts the count (a partly filled order is never moved).",
                ),
                param_spec(
                    "close_opposite",
                    "bool",
                    "Close opposite first",
                    False,
                    description="With an open position on the other side: close it at market "
                    "now and rest this order (the position is closed even if the order never "
                    "fills). Off: no order is placed against an open position.",
                ),
                param_spec(
                    "allow_add",
                    "bool",
                    "Allow adding",
                    False,
                    description="Also place the order while already on this side (bounded by "
                    "the position cap).",
                ),
            ),
            inputs=(
                when,
                port_spec("size", "size", "Size"),
                port_spec("price", "series", "Price", required=False),
            ),
        ),
        node_spec(
            STOP_ENTRY,
            "action",
            "Stop / breakout entry",
            "Places a resting STOP-MARKET order that opens (or adds to) a position when price "
            "breaks out, when the signal is true. A buy triggers when price rises to the "
            "trigger, a sell when it falls to it; it then fills at market (a backtest fills at "
            "the trigger, or at the open when a bar gaps through it). The trigger is the "
            "signal bar's close moved by the offset % (above it for a buy, below it for a "
            "sell), or the connected 'Level' input, for example a Donchian high or the POC. A "
            "trigger that the close has already reached is skipped (logged). An order that has "
            "rested for the given number of bars of the strategy's clock without triggering is "
            "cancelled (counted from the bar that placed it). It is also cancelled when an exit "
            "starts, when the daily loss limit is reached, and by a block that cancels orders. "
            "At most one entry order rests at a time: a new signal is ignored, or, with 'If an "
            "order rests' = replace, the same block moves the trigger of its order and "
            "restarts the count. Waiting period, position cap, order notional limit and the "
            "day guards are checked when the order is placed; the size is worked out at the "
            "trigger price. For the trades-per-day count an entry counts when placed and is "
            "given back if the order ends untriggered. A restart cancels an order left "
            "resting. Once filled it is an ordinary position with the same stop, target and "
            "exit blocks. With 'Close opposite first' off, no order is placed against an open "
            "position on the other side.",
            params=(
                param_spec(
                    "side",
                    "enum",
                    "Side",
                    "buy",
                    choices=("buy", "sell"),
                    description="buy: triggers above the close; sell: below it.",
                ),
                param_spec(
                    "offset_pct",
                    "float",
                    "Offset from the close (%)",
                    0.5,
                    0.0,
                    50.0,
                    ref="static",
                    description="Distance of the trigger from the signal bar's close. Must be "
                    "above 0 unless the 'Level' input is connected, which wins.",
                ),
                param_spec(
                    "expire_bars",
                    "int",
                    "Cancel after (bars)",
                    5,
                    1,
                    100000,
                    ref="static",
                    description="Bars of the strategy's clock the order may rest before it "
                    "is cancelled.",
                ),
                param_spec(
                    "if_resting",
                    "enum",
                    "If an order rests",
                    "ignore",
                    choices=("ignore", "replace"),
                    description="ignore: a new signal does nothing while an entry order "
                    "rests. replace: this block moves its resting order to the new trigger and "
                    "restarts the count.",
                ),
                param_spec(
                    "close_opposite",
                    "bool",
                    "Close opposite first",
                    False,
                    description="With an open position on the other side: close it at market "
                    "now and rest this order (the position is closed even if the order never "
                    "triggers). Off: no order is placed against an open position.",
                ),
                param_spec(
                    "allow_add",
                    "bool",
                    "Allow adding",
                    False,
                    description="Also place the order while already on this side (bounded by "
                    "the position cap).",
                ),
            ),
            inputs=(
                when,
                port_spec("size", "size", "Size"),
                port_spec("level", "series", "Level", required=False),
            ),
        ),
    )


# ---- validation --------------------------------------------------------------------------------
def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def semantic_issues(node_type: str, params: dict[str, Any]) -> list[str]:
    """
    Cross-parameter rules (messages only). Numbers only: a `$name` is checked after resolution.
    """
    if node_type == BREAK_EVEN:
        trigger, offset = params.get("trigger_pct"), params.get("offset_pct")
        if _is_num(trigger) and _is_num(offset) and offset >= trigger:
            return [
                f"break_even_stop: offset_pct ({offset:g}) must be below trigger_pct ({trigger:g}), "
                "or the stop would sit at or beyond the level that arms it"
            ]
    return []


def wiring_issues(
    node_id: str,
    params: dict[str, Any],
    stop_wired: bool,
    stop_loss_pct: Any,
    has_stop_loss: bool,
) -> list[tuple[str, str, str, str | None]]:
    """
    Whole-graph rules of one Risk-based size block as `(severity, code, message, port)`:
    it needs a stop distance from somewhere, and a stop distance of its own that differs from the
    graph's stop loss is worth a warning.
    """
    out: list[tuple[str, str, str, str | None]] = []
    own = params.get("stop_pct")
    literal_zero = _is_num(own) and own <= 0
    if not stop_wired and literal_zero and not has_stop_loss:
        out.append(
            (
                "error",
                "risk_size_no_stop",
                f"risk_percent_size {node_id!r} has no stop distance: connect a series to "
                "'Stop distance', set stop_pct above 0, or add a stop loss block to the graph",
                "stop_pct",
            )
        )
    elif (
        not stop_wired
        and _is_num(own)
        and own > 0
        and has_stop_loss
        and _is_num(stop_loss_pct)
        and abs(own - stop_loss_pct) > 1e-12
    ):
        out.append(
            (
                "warning",
                "risk_size_stop_mismatch",
                f"risk_percent_size sizes for a {own:g} % stop but the stop loss block exits at "
                f"{stop_loss_pct:g} %, so a stop hit does not lose the risk % you set",
                "stop_pct",
            )
        )
    return out


def rest_wiring_issues(
    node_id: str,
    node_type: str,
    params: dict[str, Any],
    level_wired: bool,
) -> list[tuple[str, str, str, str | None]]:
    """
    Whole-graph rules of one resting entry block as `(severity, code, message, port)`.
    """
    out: list[tuple[str, str, str, str | None]] = []
    offset = params.get("offset_pct")
    zero = _is_num(offset) and offset <= 0
    if node_type == STOP_ENTRY and zero and not level_wired:
        out.append(
            (
                "error",
                "stop_entry_no_trigger",
                f"stop_entry {node_id!r} has no trigger: set offset_pct above 0 or connect a "
                "series to 'Level' (an offset of 0 puts the trigger at the close, which is "
                "already reached)",
                "offset_pct",
            )
        )
    elif node_type == LIMIT_ENTRY and zero and not level_wired and params.get("post_only"):
        out.append(
            (
                "warning",
                "limit_entry_zero_offset",
                f"limit_entry {node_id!r} is a post-only order at the close price (offset 0): "
                "the exchange will usually reject it because it would fill at once",
                "offset_pct",
            )
        )
    return out


# ---- exit templates: the break-even stop in the stop step -------------------------------------
def _swap(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise ValueError(f"template drift in the break-even patch: {old!r}")
    return text.replace(old, new)


def be_plain_stops(stops: str) -> str:
    """
    `exits.PLAIN_STOPS` with the break-even stop: of the stop-type exits that are hit the level
    closest to the price wins (a tie goes to the stop loss), then the take profit.
    """
    return _swap(
        stops,
        "            if sl_hit:\n"
        '                self._exit_now("stop loss", price, pos, live)\n'
        "            elif tp_hit:\n"
        '                self._exit_now("take profit", price, pos, live)\n',
        "            be = self._be_step(pos, entry, is_long, high, low, price, live)\n"
        "            sl_lv = None\n"
        "            if sl is not None:\n"
        "                sl_lv = entry * (1.0 - sl / 100.0 if is_long else 1.0 + sl / 100.0)\n"
        "            if be is not None and not (\n"
        "                sl_hit and (sl_lv >= be if is_long else sl_lv <= be)\n"
        "            ):\n"
        '                self._exit_now("break-even stop", price, pos, live)\n'
        "            elif sl_hit:\n"
        '                self._exit_now("stop loss", price, pos, live)\n'
        "            elif tp_hit:\n"
        '                self._exit_now("take profit", price, pos, live)\n',
    )


def be_trail_stops(stops: str) -> str:
    """
    `exits.TRAIL_STOPS` with the break-even stop: the closest hit level among the stop loss, the
    break-even stop and the trail wins (a tie goes to the stop loss, then the break-even stop). A
    break-even or stop-loss hit on the same bar makes a partial trailing exit a full one.
    """
    stops = _swap(
        stops,
        "            if trail_level is not None:\n"
        "                # stop-type exits win over the take profit;",
        "            be = self._be_step(pos, entry, is_long, high, low, price, live)\n"
        "            if be is not None and not (\n"
        "                (sl_hit and (sl_level >= be if is_long else sl_level <= be))\n"
        "                or (trail_level is not None and (trail_level > be if is_long else trail_level < be))\n"
        "            ):\n"
        '                self._exit_now("break-even stop", price, pos, live)\n'
        "                continue\n"
        "            if trail_level is not None:\n"
        "                # stop-type exits win over the take profit;",
    )
    return _swap(
        stops,
        "                    self._trail_exit(pos, price, sl_hit or tp_hit, live)\n",
        "                    self._trail_exit(pos, price, sl_hit or tp_hit or be is not None, live)\n",
    )


# the resting level of a backtest (inserted into `_lv_wanted`, 8-space placeholder indentation)
LV_BE = """if self.be_armed and self.be_level is not None:
            if self._be_key == (int(pos.ts_opened), 1 if is_long else -1):
                trigger = self._lv_trigger(self.be_level, is_long, instrument)
                wanted.append(("break-even stop", trigger, qty))"""

BE_METHODS = """
    def _be_reset(self) -> None:
        self._be_key = None
        self.be_armed = False
        self.be_level = None

    def _be_step(self, pos, entry, is_long, high, low, close, live):
        # Break-even stop for the open position. Returns the break-even level when it is hit.
        #   live (one mark price: high = low = close): arms at the profit trigger, and tests the
        #   stop on the following prices; a bar: arms when the bar CLOSES at the trigger and tests
        #   the stop from the next bar on (the bar's low for a long, high for a short).
        side = 1 if is_long else -1
        key = (int(pos.ts_opened), side)
        if key != self._be_key:
            self._be_reset()  # a new position (or a restart that adopted one): start disarmed
            self._be_key = key
        if not self.be_armed:
            if side * (close - entry) / entry * 100.0 >= self._be_trigger:
                self.be_armed = True
                self.be_level = entry * (1.0 + side * self._be_offset / 100.0)
                where = " (mark)" if live else ""
                self.log.info(
                    f"Break-even stop ARMED{where} at {close}: stop at {self.be_level:.8g} "
                    f"(entry {entry:.8g}, offset {self._be_offset:g} %)"
                )
            return None
        worst = low if is_long else high
        if side * (worst - self.be_level) <= 0.0:
            return self.be_level
        return None
"""

TE_METHODS = """
    def _time_exit(self, ts: int, price: float) -> None:
        # close a position that has been open for the configured number of bars (see TE_INTERVAL_NS)
        if self._exit_reason is not None:
            return
        for pos in self.cache.positions_open(
            instrument_id=self._instrument_id,
            strategy_id=self.strategy_id,
        ):
            opened = (int(pos.ts_opened) // TE_INTERVAL_NS) * TE_INTERVAL_NS
            age = (ts - opened) // TE_INTERVAL_NS
            if age < self._te_bars:
                continue
            key = (int(pos.ts_opened), 1 if pos.signed_qty > 0 else -1)
            if not self._enable_orders:  # a dry run closes nothing: say it once per position
                if self._te_logged == key:
                    return
                self._te_logged = key
            self.log.info(f"Time exit: position open for {age} bars (limit {self._te_bars})")
            self._start_exit(f"time exit ({self._te_bars} bars)", price)
            return
"""

PC_METHODS = """
    def _pc_keep(self, pos, pct: float):
        # ("skip", None) | ("all", None) | ("keep", the quantity to keep)
        instrument = self.cache.instrument(self._instrument_id)
        if instrument is None:
            return "skip", None
        qty = pos.quantity.as_decimal()
        inc = instrument.size_increment.as_decimal()
        part = (qty * Decimal(repr(pct)) / Decimal(100) // inc) * inc
        floor = inc
        minimum = instrument.min_quantity
        if minimum is not None and minimum.as_decimal() > inc:
            floor = minimum.as_decimal()
        if part < floor:
            return "skip", None
        if qty - part < floor:  # never leave a remainder that cannot be closed
            return "all", None
        return "keep", qty - part

    def _partial_close(self, pct: float, once: bool, slot: int, price: float) -> None:
        if self._exit_reason is not None:
            return
        positions = list(
            self.cache.positions_open(
                instrument_id=self._instrument_id,
                strategy_id=self.strategy_id,
            )
        )
        if not positions:
            return  # flat: nothing to close
        pos = positions[0]
        key = (int(pos.ts_opened), 1 if pos.signed_qty > 0 else -1)
        if once and self._pc_done.get(slot) == key:
            return
        if self._pending_reduce() > 0:
            return  # an exit order is already on its way
        verdict, keep = self._pc_keep(pos, pct)
        if once:
            self._pc_done[slot] = key
        if verdict == "skip":
            self.log.info(
                f"Partial close skipped: {pct:g} % of {pos.quantity} is below the minimum order size"
            )
            return
        if verdict == "all":
            share = "the whole position (the rest would be below the minimum order size)"
        else:
            share = f"{pct:g} % of the position"
        self.log.info(f"Partial close: closing {share}")
        self._start_exit(f"partial close {pct:g} %", price, keep)
"""

REVERSE_METHODS = """
    def _reverse(self, size_spec, price: float) -> None:
        exposure = self._net_qty() + self._pending_entries()
        if exposure == 0:
            self._skip("reverse_flat", "no open position to reverse (it never opens one)")
            return
        side = OrderSide.SELL if exposure > 0 else OrderSide.BUY
        spec = size_spec if size_spec is not None else ("fixed_qty", float(abs(exposure)))
        self._enter(side, spec, True, False, price)
"""

CANCEL_METHODS = """
    def _cancel_orders(self, reason: str) -> None:
        # entry-side orders only: reduce-only orders (exit chunks, the level exits of a backtest,
        # a break-even stop) are never cancelled here
        orders = [
            order
            for order in self._live_orders()
            if not order.is_reduce_only
            and not order.is_closed
            and not order.is_pending_cancel@@NOT_LEVEL@@
        ]
        if not orders:
            return
        if not self._enable_orders:
            self.log.info(f"[dry-run] would cancel {len(orders)} open order(s) ({reason})")
            return
        for order in orders:
            self.cancel_order(order.client_order_id)
        self.log.info(f"Cancelling {len(orders)} open order(s) ({reason})")
"""
NOT_LEVEL = "\n            and str(order.client_order_id) not in self._lv"

RISK_SIZE_METHODS = """
    def _risk_size(self, value, instrument, price: float) -> Decimal | None:
        # value = (risk % of equity, stop distance % or None): the loss when the stop is hit
        risk, stop = value
        if stop is None or stop - stop != 0.0 or stop <= 0.0:
            self._skip("risk_stop_invalid", f"the stop distance is {stop}, it must be above 0")
            return None
        equity = self._equity(instrument)
        if equity is None or equity <= 0 or price <= 0:
            self._skip("risk_no_equity", "equity unavailable; cannot size from the risk")
            return None
        qty = equity * risk / 100.0 / (price * stop / 100.0)
        return Decimal(repr(min(qty, equity * self._leverage / price)))  # leverage = the ceiling
"""

SIZE_HOOK_OLD = '        if mode == "fixed_qty":\n            return Decimal(repr(value))\n'
SIZE_HOOK_NEW = (
    '        if mode == "risk_percent":\n'
    "            return self._risk_size(value, instrument, price)\n" + SIZE_HOOK_OLD
)


def patch_enter_for_risk_size(helpers: str) -> str:
    """
    The risk-size mode in `_size` and its skip message in `_enter`.
    """
    helpers = _swap(helpers, SIZE_HOOK_OLD, SIZE_HOOK_NEW)
    helpers = _swap(
        helpers,
        '        limiter = "size_below_min" if size_spec[0] == "fixed_qty" else "percent_equity_too_small"\n',
        "        limiter = {\n"
        '            "fixed_qty": "size_below_min",\n'
        '            "risk_percent": "risk_size_too_small",\n'
        '        }.get(size_spec[0], "percent_equity_too_small")\n',
    )
    return _swap(
        helpers,
        '            elif limiter == "chunk_cap":\n                if chunk > 0',
        '            elif limiter == "risk_size_too_small":\n'
        '                detail = f"risk {size_spec[1][0]:g}% of equity with a {size_spec[1][1]:g}% stop = {initial} {symbol} < {where}"\n'
        '            elif limiter == "chunk_cap":\n                if chunk > 0',
    )


def patch_enter_for_day_guards(helpers: str, entries_guard: bool) -> str:
    """
    The entry guards in `_enter`: blocked entries return before sizing; every submitted (or dry-run)
    entry is counted in the day ledger.
    """
    if entries_guard:
        helpers = _swap(
            helpers,
            "        flip = opposite and close_opposite\n",
            "        if self._entries_blocked():\n"
            "            if opposite:  # exits are never blocked: an opposite order still closes\n"
            '                if not self._close("entry blocked (reverse)", price):\n'
            '                    self._start_exit("entry blocked (reverse)", price)\n'
            "            return\n"
            "        flip = opposite and close_opposite\n",
        )
    helpers = _swap(
        helpers,
        "            self._entry_ts = self._last_ts\n"
        '            self.log.info(f"[dry-run] would {side.name}',
        "            self._entry_ts = self._last_ts\n"
        "            self._ledger_entry()\n"
        '            self.log.info(f"[dry-run] would {side.name}',
    )
    return _swap(
        helpers,
        "        self.submit_order(order)\n        self._entry_ts = self._last_ts\n",
        "        self.submit_order(order)\n        self._entry_ts = self._last_ts\n"
        "        self._ledger_entry()\n",
    )


# ---- the day ledger (daily loss limit and max trades per day) ----------------------------------
LEDGER_CORE = """
    def _day_sync(self) -> None:
        # each day (UTC) starts the ledger again; the day of an instant is `ns // one day`
        day = self.clock.timestamp_ns() // DAY_NS
        if self._dl[0] != day:
            self._dl = (day, 0, 0.0, None)
            self._dl_publish()

    def _dl_publish(self) -> None:
        # re-publish the state snapshot for the node (the values changed between two bars)
        snap = self._pst_snap
        if snap is not None:
            self._pst_snap = (snap[0], (@@VALUES@@))

    def _ledger_entry(self) -> None:
        self._day_sync()
        day, n, pnl, eq0 = self._dl
        self._dl = (day, n + 1, pnl, eq0)
        self._dl_publish()
"""

LEDGER_PNL = """
    def _dl_money(self, money) -> float | None:
        # a realised PnL as a number in the quote currency; an INVERSE contract settles in its base
        # coin and is converted at the last close. Anything else is not counted.
        if money is None:
            return None
        instrument = self.cache.instrument(self._instrument_id)
        if instrument is None:
            return None
        value = float(money)
        if value - value != 0.0:
            return None
        code = money.currency.code
        if code == instrument.quote_currency.code:
            return value
        base = instrument.base_currency
        if base is not None and code == base.code and self._last_close > 0:
            return value * self._last_close
        return None

    def _dl_pnl(self, event, closed: bool) -> None:
        # the position's realised PnL is cumulative: today's share is the change since the last event
        pid = str(event.position_id)
        value = self._dl_money(event.realized_pnl)
        last = self._dl_last.get(pid, 0.0)
        if closed:
            self._dl_last.pop(pid, None)
        if value is None:
            return
        if not closed:
            self._dl_last[pid] = value
        delta = value - last
        if delta == 0.0:
            return
        self._day_sync()
        day, n, pnl, eq0 = self._dl
        self._dl = (day, n, pnl + delta, eq0)
        self._dl_publish()

    def on_position_opened(self, event) -> None:
        self._dl_last[str(event.position_id)] = 0.0  # a new position starts with nothing realised

    def on_position_changed(self, event) -> None:
        self._dl_pnl(event, False)

    def on_position_closed(self, event) -> None:
        self._dl_pnl(event, True)

    def _dl_eq0(self) -> float | None:
        # the equity at the start of the day: seen at the first evaluation of the day, less what
        # was realised before it (after a mid-day start: the equity then)
        day, n, pnl, eq0 = self._dl
        if eq0 is None:
            instrument = self.cache.instrument(self._instrument_id)
            equity = self._equity(instrument) if instrument is not None else None
            if equity is not None and equity > 0:
                eq0 = equity - pnl
                self._dl = (day, n, pnl, eq0)
        return eq0

    def _dl_limit(self) -> float | None:
        # today's loss limit in the quote currency (None: a % limit and no equity known yet)
        if self._dl_kind == "amount":
            return self._dl_amount
        eq0 = self._dl_eq0()
        if eq0 is None or eq0 <= 0:
            return None
        return eq0 * self._dl_percent / 100.0
"""

LEDGER_GUARD_DL = """
    def _day_guard(self, price: float) -> None:
        # once per evaluated bar: roll the day, learn the day-start equity, and (optionally) close
        # the open position once the realised loss of the day has reached the limit
        self._day_sync()
        limit = self._dl_limit()
        if not self._dl_close or limit is None or self._exit_reason is not None:
            return
        if -self._dl[2] < limit - 1e-9 or self._dl_closed_day == self._dl[0]:
            return
        if self._own_net_qty() == 0:
            return
        self._dl_closed_day = self._dl[0]
        self.log.warning(
            f"Daily loss limit reached (realised {self._dl[2]:.2f}, limit {limit:.2f}): "
            "closing the open position"
        )
        self._start_exit("daily loss limit", price)
"""

LEDGER_GUARD_MT = """
    def _day_guard(self, price: float) -> None:
        self._day_sync()
"""


def entries_blocked_method(has_dl: bool, has_mt: bool) -> str:
    """
    `_entries_blocked()`: whether a new entry must not be made now (and why, logged as a skip).
    """
    lines = [
        "",
        "    def _entries_blocked(self) -> bool:",
        "        self._day_sync()",
    ]
    if has_mt:
        lines += [
            "        if self._dl[1] >= self._mt_max:",
            "            self._skip(",
            '                "max_trades_per_day",',
            '                f"{self._dl[1]} entries made today, the limit is {self._mt_max}; "',
            '                "entries resume at 00:00 UTC",',
            "            )",
            "            return True",
        ]
    if has_dl:
        lines += [
            "        limit = self._dl_limit()",
            "        if limit is None:",
            "            self._skip(",
            '                "daily_loss_limit_no_equity",',
            '                "the equity at the start of the day is not known yet",',
            "            )",
            "            return True",
            "        loss = -self._dl[2]",
            "        if loss >= limit - 1e-9:",
            "            self._skip(",
            '                "daily_loss_limit",',
            '                f"realised loss today {loss:.2f} reached the limit {limit:.2f}; "',
            '                "entries resume at 00:00 UTC",',
            "            )",
            "            return True",
        ]
    lines.append("        return False")
    return "\n".join(lines) + "\n"


def ledger_methods(has_dl: bool, has_mt: bool, snapshot_values: str, rest: bool = False) -> str:
    """
    The class-body text of the day guards: the ledger core, the PnL tracking and limit (daily loss
    only), `_day_guard` and `_entries_blocked`.
    """
    text = LEDGER_CORE.replace("@@VALUES@@", snapshot_values)
    if has_dl:
        text += (ledger_pnl_hook(LEDGER_PNL) if rest else LEDGER_PNL) + LEDGER_GUARD_DL
    else:
        text += LEDGER_GUARD_MT
    return text + entries_blocked_method(has_dl, has_mt)


# ---- resting entry orders (Patch 2.4c-2): Limit entry and Stop / breakout entry ---------------------
# Semantics (exact)
#   One entry order at a time: `self._rest` is the order of this strategy that rests (a dict). A
#       signal while one rests is IGNORED (`if_resting` = ignore), or, from the same block and
#       side, RE-PRICES it with `modify_order` and restarts the bar count (`replace`; never for a
#       partly filled or in-flight order). Another block's order, or a different side, is ignored.
#   Placement goes through `_enter`, so the waiting period, position cap (resting entries count as
#       exposure, as `_pending_entries` already did), notional caps, lot / min-size rounding, the
#       day guards, one entry per bar and the node-id order of actions all apply. The size is worked
#       out at the order price (limit price / trigger).
#   Day ledger: an entry counts when PLACED (`_ledger_entry`, so the trade limit sees it at once)
#       and is given back when the order ends with no fill (cancelled, expired, rejected, denied).
#   Expiry: `expire_bars` bars of the strategy's clock; (bar close - placing bar close) // bar
#       length >= N cancels it at that bar close (N = 5: it could fill during the next 5 bars).
#   Cancelled by: expiry, an exit starting (`_start_exit`, a level exit fill), the daily loss limit
#       reached, an opposite market entry, a Cancel open orders block, the strategy stopping, and
#       the loss of the position it was adding to. Never retried within the bar it was placed on.
#   Opposite exposure: an order against an open position is not placed (`rest_opposite`) unless
#       `close_opposite` is on; then the position is closed at market first, as for a flip.
#   Restart: nothing is adopted; resting non-reduce-only orders found at start are cancelled.
REST_METHODS = """
    def _rest_cur(self):
        # (order, state) of the entry order of this strategy that still rests, else None
        st = self._rest
        if st is None:
            return None
        order = self.cache.order(st["order"].client_order_id)
        if order is None or order.is_closed:
            self._rest_ended(st["cid"], None)
            return None
        return order, st

    def _rest_busy(self, order) -> bool:
        # a cancel of this order is already on its way
        return order.is_pending_cancel or str(order.client_order_id) in self._rest_cx

    def _rest_ended(self, cid, how) -> None:
        # the order is over (filled, cancelled, expired, rejected, denied): forget it@@GIVE_BACK_DOC@@
        st = self._rest
        if st is None or st["cid"] != str(cid):
            return
        self._rest = None
        self._rest_cx.discard(st["cid"])
@@GIVE_BACK@@        if how is not None:
            self.log.info(f"Resting {st['kind']} entry {how}")

    def _rest_cancel(self, reason: str) -> None:
        cur = self._rest_cur()
        if cur is None:
            return
        order, st = cur
        if self._rest_busy(order) or not self._enable_orders:
            return
        self._rest_cx.add(st["cid"])
        self.log.info(f"Cancelling the resting {st['kind']} entry ({reason})")
        self.cancel_order(order.client_order_id)

    def _rest_exposure(self) -> Decimal:
        # the signed quantity still to be filled of the resting entry order (0 when none rests)
        cur = self._rest_cur()
        if cur is None:
            return Decimal(0)
        qty = cur[0].leaves_qty.as_decimal()
        return qty if cur[0].side == OrderSide.BUY else -qty

    def _rest_cancel_opposite(self, side) -> None:
        # a market entry against a resting entry order: the resting one must not net it down later
        cur = self._rest_cur()
        if cur is not None and cur[0].side != side:
            self._rest_cancel("an opposite entry is being made")

    def _rest_existing(self, side, rest) -> bool:
        # True when an entry order of this strategy already rests (the signal is then handled here)
        cur = self._rest_cur()
        if cur is None:
            return False
        order, st = cur
        kind, px, _post_only, _expire, replace, slot = rest
        same = st["slot"] == slot and order.side == side
        movable = (
            replace
            and same
            and not self._rest_busy(order)
            and order.is_open
            and not order.is_inflight
            and order.filled_qty.as_decimal() == 0
            and self._exit_reason is None
            and self._pending_reduce() == 0
        )
        if not movable:
            self._skip(
                "resting_entry",
                f"a {st['kind']} entry order is already resting; one entry order at a time",
            )
            return True
        instrument = self.cache.instrument(self._instrument_id)
        if instrument is None:
            return True
        new_price = instrument.make_price(px)
        if kind == "limit":
            changed = order.price != new_price
            if changed:
                self.modify_order(order.client_order_id, price=new_price)
        else:
            changed = order.trigger_price != new_price
            if changed:
                self.modify_order(order.client_order_id, trigger_price=new_price)
        if changed:
            self.log.info(f"Resting {kind} entry re-priced to {new_price}")
            st["ts"] = self._rest_ts  # the bar count starts again (only for a new price)
        return True

    def _rest_submit(self, side, qty, rest, add: bool) -> None:
        kind, px, post_only, expire, _replace, slot = rest
        instrument = self.cache.instrument(self._instrument_id)
        price = instrument.make_price(px)
        tags = ["rest_entry"]
        if kind == "limit":
            order = self.order_factory.limit(
                self._instrument_id, side, qty, price, post_only=post_only, tags=tags
            )
        else:
            order = self.order_factory.stop_market(
                self._instrument_id, side, qty, price, tags=tags
            )
        self._entry_ts = self._last_ts
        self._rest_mark = self._entry_ts
@@LEDGER_ENTRY@@        self._rest = {
            "order": order,
            "cid": str(order.client_order_id),
            "slot": slot,
            "kind": kind,
            "ts": self._rest_ts,
            "expire": expire,
            "add": add,
            "day": @@DAY@@,
        }
        mode = " post-only" if kind == "limit" and post_only else ""
        self.log.info(
            f"Resting {kind} entry placed: {side.name} {qty} @ {price}{mode}, "
            f"cancelled after {expire} bar(s) without a fill"
        )
        self.submit_order(order)

    def _rest_tick(self, ts: int, price: float) -> None:
        # once per evaluated bar, after the stops: expiry, and the conditions that cancel an order
        self._rest_ts = ts
        cur = self._rest_cur()
        if cur is None:
            return
        order, st = cur
        if self._rest_busy(order):
            return
        age = (ts - st["ts"]) // TE_INTERVAL_NS
        reason = None
        if self._flatten_only:
            reason = "flatten (stop requested)"
        elif st["add"] and self._own_net_qty() == 0:
            reason = "the position it was adding to is closed"
@@LOSS_TEST@@        elif age >= st["expire"]:
            reason = f"expired: {age} bar(s) without a fill"
        if reason is not None:
            self._rest_cancel(reason)

    def _rest_on_start(self) -> None:
        # entry orders that survived a restart (at the venue or in the cache) are NOT adopted: the
        # bar count and the signal that placed them are gone, so they are cancelled
        if not self._enable_orders:
            return
        orders = [
            order
            for order in self._live_orders()
            if not order.is_reduce_only and not order.is_closed and not order.is_pending_cancel
        ]
        if not orders:
            return
        self.log.warning(
            f"Restart: cancelling {len(orders)} open non-reduce-only order(s) left from before "
            "(resting entries of this strategy, and any manual order on this instrument that "
            "it claimed): "
            + ", ".join(str(order.client_order_id) for order in orders)
        )
        for order in orders:
            self.cancel_order(order.client_order_id)

    def _rest_filled(self, event) -> None:
@@LV_FILL@@        st = self._rest
        if st is None or st["cid"] != str(event.client_order_id):
            return
        self._rest_fill_ns = int(self.clock.timestamp_ns())
        order = self.cache.order(event.client_order_id)
        done = order is None or order.is_closed
        self.log.info(
            f"Resting {st['kind']} entry {'filled' if done else 'partly filled'}: "
            f"{event.last_qty} @ {event.last_px}"
        )
        if not st.get("filled"):
            st["filled"] = True
@@VAR_LINES@@        if done:
            self._rest_ended(event.client_order_id, None)

    def _bar_range(self, bar):
        # (high, low) of the bar for the bar-close stop test. A position that a resting entry opened
        # INSIDE this bar did not exist for the whole bar: the favourable extreme of a limit entry
        # (a long's high, a short's low) may lie BEFORE the fill, so it is clipped to entry..close.
        # The adverse extreme is always reached at or after the fill (price had to cross the limit
        # first), and for a stop entry the order of the path is unknown: both are kept, never
        # hidden. An add-on does not clip: the position existed for the whole bar.
        high, low = float(bar.high), float(bar.low)
        start = int(bar.ts_event) - TE_INTERVAL_NS
        if self._rest_fill_ns > start:
            close = float(bar.close)
            for pos in self.cache.positions_open(
                instrument_id=self._instrument_id,
                strategy_id=self.strategy_id,
            ):
                if int(pos.ts_opened) <= start:
                    continue
                entry = float(pos.avg_px_open)
                if pos.signed_qty > 0:
                    high = min(high, max(entry, close))
                else:
                    low = max(low, min(entry, close))
        return high, low

    def _rest_rejected(self, event) -> None:
        st = self._rest
        if st is None or st["cid"] != str(event.client_order_id):
            return
        reason = str(event.reason)
        taker = "POST_ONLY" in reason.upper().replace(" ", "_") or "POSTONLY" in reason.upper()
        why = "post-only: it would have filled at once as a taker" if taker else reason
        kind = st["kind"]
        self._rest_ended(event.client_order_id, None)
        self._skip(
            "rest_rejected",
            f"Resting {kind} entry REJECTED ({why}); it is not sent again on this bar",
        )

    def on_order_canceled(self, event) -> None:
        self._rest_cx.discard(str(event.client_order_id))
        self._rest_ended(event.client_order_id, "cancelled")

    def on_order_expired(self, event) -> None:
        self._rest_ended(event.client_order_id, "expired")

    def on_order_cancel_rejected(self, event) -> None:
        cid = str(event.client_order_id)
        if self._rest is not None and self._rest["cid"] == cid:
            self._rest_cx.discard(cid)  # it still rests: the next bar may try again
            self.log.warning(f"Cancel of the resting entry was rejected: {event.reason}")

    def on_order_modify_rejected(self, event) -> None:
        if self._rest is not None and self._rest["cid"] == str(event.client_order_id):
            self.log.warning(f"Re-pricing of the resting entry was rejected: {event.reason}")

    def _place_rest(
        self,
        kind: str,
        side,
        size_spec,
        close_opposite: bool,
        allow_add: bool,
        price: float,
        offset: float,
        use_level: bool,
        level,
        post_only: bool,
        expire: int,
        replace: bool,
        slot: int,
    ) -> None:
        # the order price: the close moved by the offset (a limit rests below a buy / above a
        # sell, a stop triggers above a buy / below a sell), or the connected series, put on the
        # price grid on the side that cannot make the order fill earlier than the exact price
        instrument = self.cache.instrument(self._instrument_id)
        if instrument is None or price <= 0:
            return
        sign = 1 if side == OrderSide.BUY else -1
        name = "price" if kind == "limit" else "level"
        if use_level:
            if level is None or level - level != 0.0 or level <= 0.0:
                self._skip("rest_level_invalid", f"the {kind} entry has no usable {name} ({level})")
                return
            exact = Decimal(repr(float(level)))
        else:
            # in Decimal, so that 100 x (1 + 10 %) is 110 and not 110.00000000000001 (one tick up)
            move = Decimal(repr(offset)) / Decimal(100)
            move = -move if (kind == "limit") == (sign > 0) else move
            exact = Decimal(repr(price)) * (Decimal(1) + move)
        inc = instrument.price_increment.as_decimal()
        steps = exact // inc
        if (kind == "limit") != (sign > 0) and steps * inc < exact:
            steps += 1  # a limit sell and a stop buy round up, a limit buy and a stop sell down
        px = steps * inc
        if px <= 0:
            self._skip("rest_level_invalid", f"the {kind} entry {name} {exact} is not a valid price")
            return
        if kind == "limit" and use_level and sign * (float(px) - price) >= 0.0:
            self._skip(
                "rest_price_in_market",
                f"the limit entry price {px} is not {'below' if sign > 0 else 'above'} the "
                f"close {price}: it would fill at once as a taker",
            )
            return
        if kind == "stop" and sign * (float(px) - price) <= 0.0:
            self._skip(
                "rest_trigger_in_market",
                f"the stop entry trigger {px} is not {'above' if sign > 0 else 'below'} the "
                f"close {price}, it would trigger at once",
            )
            return
        self._enter(
            side,
            size_spec,
            close_opposite,
            allow_add,
            price,
            (kind, float(px), post_only, expire, replace, slot),
        )
"""

REST_GIVE_BACK = """        order = self.cache.order(st["order"].client_order_id)
        unfilled = order is None or order.filled_qty.as_decimal() == 0
        if unfilled and st["day"] is not None and self._dl[0] == st["day"] and self._dl[1] > 0:
            day, n, pnl, eq0 = self._dl
            self._dl = (day, n - 1, pnl, eq0)
            self._dl_publish()
"""

REST_LOSS_TEST = """        elif self._loss_limit_hit():
            reason = "the daily loss limit is reached"
"""

REST_LOSS_METHODS = """
    def _loss_limit_hit(self) -> bool:
        # the realised loss of the day has reached the limit (quiet: no skip is counted)
        limit = self._dl_limit()
        return limit is not None and -self._dl[2] >= limit - 1e-9

    def _rest_guard_check(self) -> None:
        # a guard that became blocking cancels the resting entry at once (not at the next bar)
        if self._rest is not None and self._loss_limit_hit():
            self._rest_cancel("the daily loss limit is reached")
"""

REST_ORDER_HANDLERS_PLAIN = """
    def on_order_filled(self, event) -> None:
        self._rest_filled(event)

    def on_order_rejected(self, event) -> None:
        self._rest_rejected(event)
"""


def rest_methods(
    ledger: bool,
    dl: bool,
    exits: bool,
    var_lines: list[str],
) -> str:
    """
    The class-body text of the resting entry machinery. `ledger`: the day guards exist (an
    unfilled order gives its entry back); `dl`: a daily loss limit exists (it cancels a resting
    order); `exits`: the 2.7 level orders exist (a level fill cancels it); `var_lines`: the state
    variable updates of a first fill (8-space indented statements).
    """
    text = REST_METHODS
    text = text.replace(
        "@@GIVE_BACK_DOC@@", " (an unfilled one gives its entry back)" if ledger else ""
    )
    text = text.replace("@@GIVE_BACK@@", REST_GIVE_BACK if ledger else "")
    text = text.replace("@@LEDGER_ENTRY@@", "        self._ledger_entry()\n" if ledger else "")
    text = text.replace("@@DAY@@", "self._dl[0]" if ledger else "None")
    text = text.replace("@@LOSS_TEST@@", REST_LOSS_TEST if dl else "")
    text = text.replace(
        "@@LV_FILL@@",
        "        if str(event.client_order_id) in self._lv:\n"
        '            self._rest_cancel("an exit order filled")\n'
        "            return\n"
        if exits
        else "",
    )
    text = text.replace("@@VAR_LINES@@", "".join(f"            {line}\n" for line in var_lines))
    if dl:
        text += REST_LOSS_METHODS
    return text


def ledger_pnl_hook(ledger_text: str) -> str:
    """
    `LEDGER_PNL` with the guard check after the day's pnl changed (resting entries only).
    """
    return _swap(
        ledger_text,
        "        self._dl = (day, n, pnl + delta, eq0)\n        self._dl_publish()\n",
        "        self._dl = (day, n, pnl + delta, eq0)\n        self._dl_publish()\n"
        "        self._rest_guard_check()\n",
    )


def patch_enter_for_resting(helpers: str, ledger: bool) -> str:
    """
    `_enter` with a `rest` argument: None = the market entry as before; otherwise
    `(kind, price, post_only, expire_bars, replace, slot)` makes it place a resting order at that
    price instead. Run after `patch_enter_for_day_guards`.
    """
    helpers = _swap(
        helpers,
        "        price: float,\n    ) -> None:\n"
        "        instrument = self.cache.instrument(self._instrument_id)\n",
        "        price: float,\n        rest=None,\n    ) -> None:\n"
        "        instrument = self.cache.instrument(self._instrument_id)\n"
        "        if rest is not None and self._rest_existing(side, rest):\n"
        "            return  # one entry order at a time\n",
    )
    helpers = _swap(
        helpers,
        "        market_order = True  # an entry is a market order unless it rests as a limit order\n",
        '        market_order = rest is None or rest[0] != "limit"  # a resting limit order is no market order\n',
    )
    helpers = _swap(
        helpers,
        "        exposure = net + self._pending_entries()  # positions (any owner) + queued entry orders\n",
        "        exposure = net + self._pending_entries()  # positions (any owner) + queued entry orders\n"
        "        if rest is None:\n"
        "            cur = self._rest_cur()\n"
        "            if cur is not None and cur[0].side != side:\n"
        "                exposure -= self._rest_exposure()  # it is cancelled below: it must not count\n",
    )
    helpers = _swap(
        helpers,
        "        if opposite and self._exit_wait > 0:\n            return\n",
        "        if opposite and self._exit_wait > 0:\n            return\n"
        "        if rest is not None and opposite and not close_opposite:\n"
        "            self._skip(\n"
        '                "rest_opposite",\n'
        '                "a resting entry order against the open position is not placed "\n'
        '                "(switch on Close opposite first to close it and rest the order)",\n'
        "            )\n"
        "            return\n",
    )
    if ledger:  # exits are never blocked, but a resting order only closes when it was asked to
        helpers = _swap(
            helpers,
            "            if opposite:  # exits are never blocked: an opposite order still closes\n",
            "            if opposite and (rest is None or close_opposite):  # exits are never blocked\n",
        )
    helpers = _swap(
        helpers,
        "        flip = opposite and close_opposite\n",
        "        close_px = price  # the exit side is priced at the close, the order at its own price\n"
        "        if rest is not None:\n"
        "            price = rest[1]\n"
        "        flip = opposite and close_opposite\n",
    )
    helpers = _swap(
        helpers,
        '        if flip and not self._close("reverse", price):\n'
        '            self._start_exit("reverse", price)',
        '        if flip and not self._close("reverse", close_px):\n'
        '            self._start_exit("reverse", close_px)',
    )
    helpers = _swap(
        helpers,
        '            self.log.info(f"[dry-run] would {side.name} {qty} @ ~{price}")\n',
        "            if rest is not None:\n"
        "                self._rest_mark = self._entry_ts\n"
        "                self.log.info(\n"
        '                    f"[dry-run] would place {rest[0]} entry {side.name} {qty} @ {price}"\n'
        '                    f" (cancelled after {rest[3]} bar(s) without a fill)"\n'
        "                )\n"
        "                return\n"
        '            self.log.info(f"[dry-run] would {side.name} {qty} @ ~{price}")\n',
    )
    return _swap(
        helpers,
        "        order = self.order_factory.market(self._instrument_id, side, instrument.make_qty(qty))\n",
        "        if rest is not None:\n"
        "            self._rest_submit(side, instrument.make_qty(qty), rest, exposure != 0)\n"
        "            self._cooldown_left = GRAPH_COOLDOWN_BARS\n"
        "            return\n"
        "        self._rest_cancel_opposite(side)\n"
        "        order = self.order_factory.market(self._instrument_id, side, instrument.make_qty(qty))\n",
    )


def patch_stops_for_resting(stops: str) -> str:
    """
    The bar-close stop step (`exits.PLAIN_STOPS` / `TRAIL_STOPS`, with or without the break-even
    patch) reads the bar range through `_bar_range`, which leaves out the part of a bar before a
    resting entry filled in it.
    """
    return _swap(
        stops,
        "float(bar.high), float(bar.low), float(bar.close)",
        "*self._bar_range(bar), float(bar.close)",
    )


def patch_reverse_for_resting(text: str) -> str:
    """
    Reverse position looks at the open position only: a resting entry order is not a position to
    flip (it never opens a position from flat).
    """
    return _swap(
        text,
        "        exposure = self._net_qty() + self._pending_entries()\n",
        "        exposure = self._net_qty() + self._pending_entries() - self._rest_exposure()\n",
    )


def patch_start_exit_for_resting(helpers: str) -> str:
    """
    An exit that starts cancels the resting entry order (in a dry run nothing rests).
    """
    return _swap(
        helpers,
        "        if self._exit_reason is None:\n            self._exit_reason = reason\n",
        "        self._rest_cancel(reason)\n"
        "        if self._exit_reason is None:\n            self._exit_reason = reason\n",
    )


def patch_denied_for_resting(helpers: str) -> str:
    """
    A denied entry order (risk engine) is over too.
    """
    return _swap(
        helpers,
        "        self._exit_wait = 0  # retry an exit on the next bar\n",
        "        self._exit_wait = 0  # retry an exit on the next bar\n"
        '        self._rest_ended(event.client_order_id, "denied")\n',
    )


def patch_cancel_for_resting(text: str) -> str:
    """
    `CANCEL_METHODS` remembers which orders it cancelled, so the resting entry is not cancelled twice.
    """
    return _swap(
        text,
        '            self.cancel_order(order.client_order_id)\n        self.log.info(f"Cancelling',
        "            self.cancel_order(order.client_order_id)\n"
        "            self._rest_cx.add(str(order.client_order_id))\n"
        '        self.log.info(f"Cancelling',
    )
