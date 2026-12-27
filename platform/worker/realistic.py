"""
Patch D64: the realistic backtest mode.

A FAST backtest (the default, unchanged) fills an exit at its level whenever a LAST candle touches it and fills
every market order at the candle's price. A REALISTIC backtest runs the strategy the way the live node runs it:

* the stop loss, take profit and trailing exits are judged on the Bybit MARK price (the generated strategy's own
  "mark" path: a 1-second timer compares the latest mark with the levels), so the job runs with `level_exits`
  off and the engine is given the mark price as data;
* the mark price comes from the 1-minute MARK candles of the traded coin in the catalog. Each candle becomes four
  `MarkPriceUpdate`s: the extreme nearer to the open first, then the other extreme, then the close (twice: 45 s
  after the open, and exactly on the minute boundary, which is also the close time of the strategy's candle, so at
  every candle close the newest mark is fresh);
* a Python fill model prices every MARKET order a few basis points against the order (see `RealisticFillModel`).

Only the strategy's own candles are candles in the engine. The marks are added BEFORE every candle, so a mark and a
candle with the same time stamp are delivered mark first.

Nothing here runs in a fast job.
"""

from __future__ import annotations

import bisect
import math
from array import array
from collections import Counter
from collections.abc import Callable, Iterator
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any

from . import funding as funding_mod

NS = 1_000_000_000
MINUTE_NS = 60 * NS
MARK_INTERVAL = "1-MINUTE"
MARK_PRODUCTS = ("LINEAR", "INVERSE")

# the marks of one minute, seconds after the minute's open: first extreme, second extreme, close, close
MARK_OFFSETS_S = (15, 30, 45, 60)
MARKS_PER_MINUTE = len(MARK_OFFSETS_S)

# marks handed to the engine in one `add_data` call (all at once needs far more memory for a long period)
CHUNK_MARKS = 50_000
# mark candles read from the catalog in one query
READ_SLICE_NS = 30 * 86_400 * NS

# slippage, in basis points of the reference price (1 bp = 0.01 %)
DEFAULT_SLIPPAGE_BPS = {"candle_close": 1.0, "stop": 5.0, "target": 0.0}
SLIPPAGE_MAX_BPS = 100.0

# The longest period the engine can hold (its marks, the strategy's candles and the result). Measured in
# memory tests. The API checks the same figure before it queues a job
# (`api/backtests.py: REALISTIC_MAX_DAYS`); the two numbers are kept equal by a test of each side.
MAX_PERIOD_DAYS = 270

# more than this share of the period's minutes without a mark candle (a missing tail of at most
# TAIL_FREE_MINUTES not counted) is no Realistic run any more: it fails (D64 round 2)
MAX_HOLE_SHARE = 0.02
TAIL_FREE_MINUTES = 15
# a stop exit whose previous mark is older than this before the deciding mark saw no crossing (a hole)
GAP_SECS = 15
# the worker says in `_worker.json` which features it has (the API refuses a mode the worker lacks)
# Patch D66: `funding` (funding payments as a cost line), `limit_through` (a resting limit order fills only when the
# price trades through it), `stop_entry_slippage` (a resting stop-market entry is priced with the `stop` slippage)
FEATURES = ["realistic", "funding", "limit_through", "stop_entry_slippage"]
LIMIT_FILL_MODES = ("through", "touch")

# a mark exit (decided by the strategy's 1-second timer) says so in its exit reason
MARK_TAG = "(mark 1 s)"

# Row of a mark candle: (close time ns, open, high, low, close)
MarkRow = tuple[int, float, float, float, float]
MarkReader = Callable[[int, int], list[MarkRow]]


class RealisticError(RuntimeError):
    """
    A problem the user can correct (the runner turns it into a job error).
    """


def mark_bar_type(instrument_id: str) -> str:
    return f"{instrument_id}-{MARK_INTERVAL}-MARK-EXTERNAL"


def normalize_slippage(raw: Any) -> dict[str, float]:
    """
    The slippage of a job: the three numbers (basis points, 0 to 100, `target` never negative), the defaults
    for what is missing. Raises `RealisticError` for anything else.
    """
    out = dict(DEFAULT_SLIPPAGE_BPS)
    if raw is None:
        return out
    if not isinstance(raw, dict):
        raise RealisticError("slippage_bps must be an object with candle_close, stop and target")
    for key, value in raw.items():
        if key not in out:
            raise RealisticError(f"slippage_bps has no field {key!r}")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
            raise RealisticError(f"slippage_bps.{key} must be a number")
        if not 0.0 <= float(value) <= SLIPPAGE_MAX_BPS:
            raise RealisticError(f"slippage_bps.{key} must be between 0 and {SLIPPAGE_MAX_BPS:g}")
        out[key] = float(value)
    return out


def normalize_limit_fill(raw: Any) -> str:
    """
    Patch D66: how a resting limit order fills. `through` (the API's default): only when the price trades through
    it by at least one tick; `touch`: as soon as a candle touches it (D64). A job without the key (an API from
    before D66) behaves as before: `touch`. Raises `RealisticError` for anything else.
    """
    if raw is None:
        return "touch"
    if raw not in LIMIT_FILL_MODES:
        raise RealisticError(f"limit_fill must be one of {', '.join(LIMIT_FILL_MODES)}")
    return str(raw)


def period_problem(first_ns: int, last_close_ns: int) -> str | None:
    """
    The message of a period longer than the engine can hold with the marks, or None. The period is counted from
    `first_ns` (the close of the first strategy candle: never earlier than the job's start, so the sandbox never
    refuses a period the API accepted) to the close of the last one.
    """
    days = (last_close_ns - first_ns) / (86_400 * NS)
    if days > MAX_PERIOD_DAYS:
        return (
            f"the period is {math.ceil(days)} days; Realistic mode holds at most {MAX_PERIOD_DAYS} days "
            f"(about {MAX_PERIOD_DAYS // 30} months) because the mark price adds {MARKS_PER_MINUTE} "
            f"prices for every minute. Shorten the period to {MAX_PERIOD_DAYS} days or less, or use "
            "Fast mode"
        )
    return None


class MarkSeries:
    """
    The mark candles of the period as packed numbers (40 bytes a candle), plus what the run reports about them.
    """

    __slots__ = ("c", "h", "lo", "o", "ts")

    def __init__(self) -> None:
        self.ts = array("q")  # close time of the candle (ns)
        self.o = array("d")
        self.h = array("d")
        self.lo = array("d")
        self.c = array("d")

    def __len__(self) -> int:
        return len(self.ts)

    def add(self, row: MarkRow) -> None:
        self.ts.append(int(row[0]))
        self.o.append(float(row[1]))
        self.h.append(float(row[2]))
        self.lo.append(float(row[3]))
        self.c.append(float(row[4]))


def load_marks(reader: MarkReader, first_open_ns: int, last_close_ns: int) -> MarkSeries:
    """
    Read the mark candles with a close time in `[first_open, last_close]` (in slices, oldest first, each minute
    on the grid once).
    """
    series = MarkSeries()
    start = first_open_ns
    last_seen = -1
    while start <= last_close_ns:
        stop = min(start + READ_SLICE_NS - 1, last_close_ns)
        for row in sorted(reader(start, stop), key=lambda r: r[0]):
            ts = int(row[0])
            if ts % MINUTE_NS or ts <= last_seen or not first_open_ns < ts <= last_close_ns:
                continue  # off the minute grid, a repeat, or outside the period
            series.add(row)
            last_seen = ts
        start = stop + 1
    return series


def holes_of(
    series: MarkSeries, first_open_ns: int, last_close_ns: int
) -> list[tuple[int, int, int]]:
    """
    The minutes of the period that have no mark candle, as runs `(first close, last close, minutes)`.
    """
    first = -(-first_open_ns // MINUTE_NS) * MINUTE_NS
    if first == first_open_ns:
        first += (
            MINUTE_NS  # a candle closing at the very start is not needed for the minute after it
        )
    last = last_close_ns // MINUTE_NS * MINUTE_NS
    runs: list[tuple[int, int, int]] = []
    if first > last:
        return runs
    have = set(series.ts)
    run_start: int | None = None
    prev = first
    for t in range(first, last + 1, MINUTE_NS):
        if t in have:
            if run_start is not None:
                runs.append((run_start, prev, (prev - run_start) // MINUTE_NS + 1))
                run_start = None
        else:
            if run_start is None:
                run_start = t
            prev = t
    if run_start is not None:
        runs.append((run_start, prev, (prev - run_start) // MINUTE_NS + 1))
    return runs


def _snap(value: float, increment: Decimal) -> Decimal:
    """
    The price on the instrument's grid nearest to `value`.
    """
    steps = (Decimal(repr(value)) / increment).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return steps * increment


def mark_path(o: float, h: float, lo: float, c: float) -> tuple[float, float, float, float]:
    """
    The four prices of one minute, in time order (at +15, +30, +45 and +60 s): the extreme nearer to the open first
    (a tie: the one against the candle's direction), then the other extreme, then the close twice.
    """
    up_first = (h - o) < (o - lo) or ((h - o) == (o - lo) and c < o)
    return (h, lo, c, c) if up_first else (lo, h, c, c)


def hole_share_problem(
    holes: list[tuple[int, int, int]], minutes: int, last_close_ns: int
) -> str | None:
    """
    Why a run has too few mark candles to be called Realistic, or None: more than `MAX_HOLE_SHARE` of the period's
    minutes are missing. A missing tail of at most `TAIL_FREE_MINUTES` (the candle that closed seconds ago) is not
    counted.
    """
    missing = sum(h[2] for h in holes)
    if holes:
        first, last, n = holes[-1]
        if last >= last_close_ns // MINUTE_NS * MINUTE_NS and n <= TAIL_FREE_MINUTES:
            missing -= n
    if missing > MAX_HOLE_SHARE * minutes:
        return (
            f"{missing} of {minutes} minutes ({missing / minutes:.1%}) of the mark price data are missing; "
            f"Realistic mode needs at least {1 - MAX_HOLE_SHARE:.0%} of it. Download the mark data again, "
            "or use Fast mode (it does not need it)"
        )
    return None


def mark_chunks(
    series: MarkSeries, instrument: Any, chunk: int = CHUNK_MARKS
) -> Iterator[list[Any]]:
    """
    The `MarkPriceUpdate`s of the mark candles, oldest first, in lists of about `chunk` (the engine takes them
    chunk by chunk: the Python objects of one chunk are freed before the next is made).
    """
    from nautilus_trader.model import MarkPriceUpdate, Price

    inc = instrument.price_increment.as_decimal()
    precision = int(instrument.price_precision)
    iid = instrument.id
    out: list[Any] = []
    for k in range(len(series)):
        close_ns = series.ts[k]
        o, h, lo, c = series.o[k], series.h[k], series.lo[k], series.c[k]
        # the extreme nearer to the open comes first (a tie: the one against the candle's direction)
        path = mark_path(o, h, lo, c)
        open_ns = close_ns - MINUTE_NS
        for offset, price in zip(MARK_OFFSETS_S, path, strict=True):
            ts = open_ns + offset * NS
            out.append(MarkPriceUpdate(iid, Price(float(_snap(price, inc)), precision), ts, ts))
        if len(out) >= chunk:
            yield out
            out = []
    if out:
        yield out


def _hms(ns: int) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ns / NS, tz=UTC).strftime("%Y-%m-%d %H:%M")


def make_fill_model_class() -> type:
    """
    The fill model class (built on first use: nautilus_trader is imported only by a realistic run).
    """
    from nautilus_trader.execution import FillModel
    from nautilus_trader.model import BookOrder, BookType, OrderBook, OrderSide, Price, Quantity

    class RealisticFillModel(FillModel):  # type: ignore[misc]
        """
        Prices every MARKET order as reference x (1 +/- N bp), always against the order (a buy pays more, a sell
        gets less), on the instrument's price grid:

        * an order sent at a candle close (entries, signal exits, the candle-close fallback): the reference is
          that candle's close, N is `candle_close`;
        * an exit decided on the mark price (its reason says "(mark 1 s)"): the reference is the LEVEL that was
          hit (the strategy's own `_lv_wanted`), not the synthetic mark: the live node acts within a second of
          the price crossing the level. N is `stop` for a stop loss, a trailing stop and a break-even stop, and
          `target` for a take profit. A level that cannot be found falls back to the latest mark (counted).

        Limit and other orders keep the engine's rules (the model returns no book for them).
        """

        def __init__(
            self,
            slippage_bps: dict[str, float],
            prob_fill_on_limit: float = 1.0,
            seed: int = 42,
            limit_fill: str = "touch",
        ) -> None:
            self.bps = dict(slippage_bps)
            self.prob_fill_on_limit = float(prob_fill_on_limit)
            self.limit_fill = limit_fill
            # Patch D66: limit orders the price touched without trading through (order id -> time), in `through` mode
            self.touched: dict[str, int] = {}
            import random

            self._rng = random.Random(seed)  # noqa: S311 - a simulation, not a secret
            self.strategy: Any = None
            self.ts: Any = ()
            self.close: Any = ()
            self.counts: Counter[str] = Counter()
            self.no_level_examples: list[str] = []
            self._exit_ref: tuple[tuple[int, bool, str], Decimal] | None = None
            # Patch D65: what each market order was priced from, by client order id (the trade rows read it)
            self.fills: dict[str, dict[str, Any]] = {}
            self.marks: Any = (
                None  # the MarkSeries (set by `prepare`): the mark before the deciding one
            )
            self.inc: Any = None

        def bind(self, strategy: Any, series: Any) -> None:
            self.strategy, self.ts, self.close = strategy, series.ts, series.close
            self.open, self.high, self.low = series.open, series.high, series.low

        # limit orders and the engine's own slippage: as a default fast job without slippage
        def is_limit_filled(self) -> bool:
            """
            rc9 asks this ONLY when the market price is exactly AT the limit price (a touch). A price that trades
            through the limit fills it without asking (at the limit price). So `through` mode answers False here, which
            is deterministic and needs no change to the strategy; `touch` mode answers as D64 did.
            """
            if self.limit_fill == "through":
                self._note_touch()
                return False
            return self.prob_fill_on_limit >= 1.0 or self._rng.random() < self.prob_fill_on_limit

        def _note_touch(self) -> None:
            """
            Remember which resting limit order the price touched (the engine does not say): the open limit orders
            of the strategy whose price is one of the current candle's four prices. Never raises.
            """
            self.counts["limit_touches"] += 1
            try:
                now = int(self.strategy.clock.timestamp_ns())
                i = bisect.bisect_left(self.ts, now)
                prices: set[Decimal] | None = None
                if i < len(self.ts) and self.ts[i] == now:
                    prices = {
                        Decimal(repr(x))
                        for x in (self.open[i], self.high[i], self.low[i], self.close[i])
                    }
                for order in self.strategy.cache.orders_open(strategy_id=self.strategy.strategy_id):
                    if str(order.order_type).split(".")[-1] != "LIMIT":
                        continue
                    if prices is None or order.price.as_decimal() in prices:
                        self.touched.setdefault(str(order.client_order_id), now)
            except Exception:  # a count must never fail a run
                self.counts["limit_touch_errors"] += 1

        def touched_unfilled(self) -> int:
            """
            The touched limit orders that never got a fill in the whole run.
            """
            from nautilus_trader.model import ClientOrderId

            n = 0
            for oid in self.touched:
                order = self.strategy.cache.order(ClientOrderId(oid))
                if order is None or order.filled_qty.as_decimal() == 0:
                    n += 1
            return n

        def is_slipped(self) -> bool:
            return False

        def fill_limit_inside_spread(self) -> bool:
            return False

        # -- the reference price of an order ----------------------------------------------------
        def _candle_close(self, now: int) -> Decimal | None:
            i = bisect.bisect_right(self.ts, now) - 1
            return Decimal(repr(self.close[i])) if i >= 0 else None

        def _level(self, reason: str, instrument: Any) -> Decimal | None:
            found = self._level_and_position(reason, instrument)
            return None if found is None else found[0]

        def _exact_stop(self, reason: str, pos: Any) -> float | None:
            """
            The exact (unrounded) price a stop-type exit triggers at, from the strategy's own numbers.
            """
            strategy = self.strategy
            if reason.startswith("stop loss"):
                pct = strategy._lv_wanted.__func__.__globals__.get("GRAPH_STOP_LOSS_PCT")
                if pct is None:
                    return None
                sign = 1.0 if pos.signed_qty > 0 else -1.0
                return float(pos.avg_px_open) * (1.0 - sign * pct / 100.0)
            if reason.startswith("trailing stop"):
                return getattr(strategy, "trail_level", None)
            if reason.startswith("break-even stop"):
                return getattr(strategy, "be_level", None)
            return None

        def _toward_the_mark(
            self, level: Decimal, reason: str, pos: Any, instrument: Any
        ) -> Decimal:
            """
            A stop-type level on the grid on the side the mark crossed: a long's mark triggers at or below the exact
            level, so the reference is its floor on the grid (the strategy's own level rounds up); a short's, its
            ceiling. Falls back to `level` when the exact value is not known or does not fit it.
            """
            exact = self._exact_stop(reason, pos)
            if exact is None or exact != exact:
                return level
            inc = instrument.price_increment.as_decimal()
            is_long = pos.signed_qty > 0
            steps = (Decimal(repr(exact)) / inc).to_integral_value(
                rounding=ROUND_FLOOR if is_long else ROUND_CEILING
            )
            near = steps * inc
            return near if abs(near - level) <= inc else level

        def _previous_mark(self, ts: int) -> tuple[int, Decimal] | None:
            """
            `(time, price)` of the synthetic mark just before the one stamped `ts`, or None (a hole, or `ts` is not
            one of the marks).
            """
            series = self.marks
            if series is None or not len(series.ts):
                return None
            i = bisect.bisect_left(series.ts, ts)
            if i >= len(series.ts):
                return None
            step = GAP_SECS * NS
            offset = ts - (series.ts[i] - MINUTE_NS)
            if offset not in (step, 2 * step, 3 * step, 4 * step):
                return None
            j = offset // step - 1  # 0..3
            k = i
            if j == 0:  # the last mark of the minute before, only if that minute is there
                if i == 0 or series.ts[i - 1] != series.ts[i] - MINUTE_NS:
                    return None
                k, j = i - 1, 3
            else:
                j -= 1
            price = mark_path(series.o[k], series.h[k], series.lo[k], series.c[k])[j]
            return ts - step, _snap(price, self.inc)

        def _level_and_position(self, reason: str, instrument: Any) -> tuple[Decimal, Any] | None:
            strategy = self.strategy
            helper = getattr(strategy, "_lv_wanted", None)
            if helper is None:
                return None
            positions = list(
                strategy.cache.positions_open(
                    instrument_id=strategy._instrument_id, strategy_id=strategy.strategy_id
                )
            )
            if not positions:
                return None
            pos = positions[0]
            for kind, trigger, _qty in helper(pos, instrument):
                if reason.startswith(kind):
                    return Decimal(trigger), pos
            # a partial trailing exit marks itself spent before it sends the order: its level is still the trail's
            level = getattr(strategy, "trail_level", None)
            if reason.startswith("trailing stop") and level is not None:
                return Decimal(strategy._lv_trigger(level, pos.signed_qty > 0, instrument)), pos
            return None

        def _latest_mark(self) -> Decimal | None:
            px = getattr(self.strategy, "_mk_px", None)
            return Decimal(repr(px)) if px else None

        def stop_reference(
            self, level: Decimal, pos: Any, reason: str, instrument: Any, is_target: bool
        ) -> Decimal:
            """
            The price a mark exit is priced from. A take profit: its level. A stop-type exit: its level on the side
            the mark crossed (see `_toward_the_mark`), and, when the crossing was NOT seen (the previous mark is
            missing, older than the position or already beyond the level: a gap or a hole), no better than the
            deciding mark itself (a long sells at the lower, a short buys at the higher). Fast mode fills a gapped
            stop at the open for the same reason.
            """
            if is_target:
                return level
            # the chunks of one exit (an exit under an order-notional cap goes on a second or a candle later) keep
            # the reference of its first chunk and are not counted as gaps
            key = (int(pos.ts_opened), pos.signed_qty > 0, reason)
            if self._exit_ref is not None and self._exit_ref[0] == key:
                return self._exit_ref[1]
            ref = self._first_reference(level, pos, reason, instrument)
            self._exit_ref = (key, ref)
            return ref

        def _first_reference(
            self, level: Decimal, pos: Any, reason: str, instrument: Any
        ) -> Decimal:
            ref = self._toward_the_mark(level, reason, pos, instrument)
            mark = self._latest_mark()
            mark_ts = int(getattr(self.strategy, "_mk_ts", 0) or 0)
            if mark is None or not mark_ts:
                return ref
            is_long = pos.signed_qty > 0
            before = self._previous_mark(mark_ts)
            seen = (
                before is not None
                and before[0] >= int(pos.ts_opened)
                and (before[1] > ref if is_long else before[1] < ref)
            )
            if seen:
                return ref
            self.counts["gap_exits"] += 1
            return min(ref, mark) if is_long else max(ref, mark)

        def _stop_entry_reference(self, order: Any, now: int, buy: bool) -> Decimal:
            """
            The price a triggered resting stop entry is priced from: its trigger, or, when the candle OPENED beyond the
            trigger (a gap), the candle's open. That is what the engine fills it at without this model (checked on
            rc9: the trigger inside the candle, the open in a gap); the slippage goes on top, against the order, so it
            is never better. Without the candle (no exact time match) the trigger is used.
            """
            trigger: Decimal = order.trigger_price.as_decimal()
            i = bisect.bisect_left(self.ts, now)
            if i < len(self.ts) and self.ts[i] == now:
                opened = Decimal(repr(self.open[i]))
                if (buy and opened > trigger) or (not buy and opened < trigger):
                    self.counts["stop_entry_gaps"] += 1
                    return opened
            return trigger

        def get_orderbook_for_fill_simulation(
            self, instrument: Any, order: Any, best_bid: Any, best_ask: Any
        ) -> Any:
            otype = str(order.order_type).split(".")[-1]
            if self.strategy is None:
                return None
            # Patch D66: a resting STOP_MARKET ENTRY (a breakout entry) is a market order once it triggers
            stop_entry = otype == "STOP_MARKET" and not order.is_reduce_only
            if otype != "MARKET" and not stop_entry:
                return None
            now = int(self.strategy.clock.timestamp_ns())
            buy = order.side == OrderSide.BUY
            reason = str(getattr(self.strategy, "_exit_reason", None) or "")
            ref: Decimal | None = None
            gaps_before = self.counts["gap_exits"]
            level_found = True
            if stop_entry:
                kind = "stop_entry"
                ref = self._stop_entry_reference(order, now, buy)
                self.counts["stop_entries"] += 1
            elif order.is_reduce_only and MARK_TAG in reason:
                is_target = reason.startswith("take profit")
                kind = "target" if is_target else "stop"
                found = self._level_and_position(reason, instrument)
                level_found = found is not None
                if found is None:
                    ref = self._latest_mark()
                    self.counts["exits_without_level"] += 1
                    if len(self.no_level_examples) < 3:
                        self.no_level_examples.append(f"{reason} at {_hms(now)}")
                else:
                    ref = self.stop_reference(found[0], found[1], reason, instrument, is_target)
                    self.counts["level_exits"] += 1
            else:
                kind = "candle_close"
                self.counts["entries" if not order.is_reduce_only else "candle_exits"] += 1
            if ref is None:
                ref = self._candle_close(now)
            if ref is None:
                return None
            self.fills[str(order.client_order_id)] = {
                "kind": kind,
                "reference": float(ref),
                "gap": self.counts["gap_exits"] > gaps_before,
                "reason": reason if order.is_reduce_only else None,
                "ts": now,
                "qty": float(order.quantity),
                "buy": buy,
                "reduce": bool(order.is_reduce_only),
                "level": level_found,
                "oid": str(order.client_order_id),
            }
            n = Decimal(repr(self.bps["stop" if kind == "stop_entry" else kind]))
            shifted = ref * (1 + n / 10000) if buy else ref * (1 - n / 10000)
            inc = instrument.price_increment.as_decimal()
            steps = (shifted / inc).to_integral_value(
                rounding=ROUND_CEILING if buy else ROUND_FLOOR
            )
            if steps <= 0:
                return None
            price = Price(float(steps * inc), instrument.price_precision)
            size = Quantity(max(float(order.quantity) * 2.0, 1.0), instrument.size_precision)
            book = OrderBook(instrument.id, BookType.L2_MBP)
            book.add(BookOrder(OrderSide.SELL if buy else OrderSide.BUY, price, size, 1), 0, 1, now)
            return book

    return RealisticFillModel


class Context:
    """
    What a realistic run needs: the fill model, the mark candles, the numbers for the result.
    """

    def __init__(
        self,
        slippage: dict[str, float],
        marks: MarkSeries,
        holes: list[tuple[int, int, int]],
        minutes: int,
        fill_model: Any,
        instrument: Any,
        custom_code: bool = False,
        sub_minute: bool = False,
        limit_fill: str = "touch",
        funding: funding_mod.FundingPlan | None = None,
        last_close_ns: int = 0,
    ) -> None:
        self.limit_fill = limit_fill
        self.funding = funding or funding_mod.FundingPlan()
        self.funding.marks = marks
        self.last_close_ns = last_close_ns
        self.custom_code = custom_code
        self.sub_minute = sub_minute
        self.slippage = slippage
        self.marks = marks
        self.holes = holes
        self.minutes = minutes
        self.fill_model = fill_model
        self.instrument = instrument

    def chunks(self) -> Iterator[list[Any]]:
        return mark_chunks(self.marks, self.instrument)

    def annotate(self, trades: list[dict[str, Any]]) -> None:
        """
        Patch D65: add to every trade row how its fills were priced: `exit_reason` (as the strategy gave it, None
        when the strategy gave none), `entry_kind` and `exit_kind` (`candle_close`, `stop`, `target`, `stop_entry` or, since D69, `limit`: a position opened or
        closed by a resting limit order, whose reference is the limit price; no fill, price or count changes),
        `exit_gap` (True when the stop exit was priced from the deciding mark, not the level),
        `exit_level_found` (False when the exit was decided on the mark but no level could be found, so it was priced
        from the latest mark), `exit_mixed` (True when the orders that closed the position were not all of one kind and
        reason, for example a partial take profit and then a stop) and `entry_reference` and `exit_reference` (the
        price before the slippage was applied). The kind, the reason, the gap and the level flags of an exit are those
        of the order that closed the position; the references of a position that was entered or closed in several
        orders (chunks under an order-notional cap, partial exits) are the average of its orders' references weighted
        by their size.

        Only the orders of the position itself count: the fills between its first entry order and its closing order,
        never the opening or closing order of another trade (a strategy that enters again on the candle close it was
        stopped on). Needs the private `_open_oid`, `_close_oid`, `_entry_ns` and `_exit_ns` of the rows, so it runs
        before they are removed. The fills are sorted once and each trade looks at its own window (bisect), so the cost
        is about linear in the number of trades.
        """
        fills = self.fill_model.fills
        slack = (
            1_000_000_000  # without a recorded order: its fill follows the pricing within a second
        )
        others: set[str] = set()  # the opening and closing orders of every trade
        for t in trades:
            others.add(str(t.get("_open_oid")))
            others.add(str(t.get("_close_oid")))
        groups: dict[tuple[bool, bool], tuple[list[int], list[dict[str, Any]]]] = {}
        for key in ((False, True), (False, False), (True, True), (True, False)):
            rows = sorted(
                (f for f in fills.values() if (f["reduce"], f["buy"]) == key), key=lambda f: f["ts"]
            )
            groups[key] = ([f["ts"] for f in rows], rows)

        def window(key: tuple[bool, bool], lo: int, hi: int, own: set[str]) -> list[dict[str, Any]]:
            times, rows = groups[key]
            a, b = bisect.bisect_left(times, lo), bisect.bisect_right(times, hi)
            return [f for f in rows[a:b] if f["oid"] in own or f["oid"] not in others]

        def average(rows: list[dict[str, Any]]) -> float | None:
            size = sum(r["qty"] for r in rows)
            if not rows or size <= 0:
                return None
            return round(sum(r["reference"] * r["qty"] for r in rows) / size, 8)

        strategy = getattr(self.fill_model, "strategy", None)

        def limit_price(oid: str) -> float | None:
            """
            Patch D69: the limit price of a FILLED resting limit order (it fills at that price: the engine's own rule,
            the fill model prices only market orders), else None. Never raises: a label must not fail a run.
            """
            if strategy is None or oid in fills:
                return None
            try:
                from nautilus_trader.model import ClientOrderId

                order = strategy.cache.order(ClientOrderId(oid))
                if order is None or str(order.order_type).split(".")[-1] != "LIMIT":
                    return None
                if order.filled_qty.as_decimal() <= 0:
                    return None
                price = float(order.price.as_decimal())
            except Exception:
                return None
            return price if math.isfinite(price) and price > 0 else None

        for t in trades:
            open_id, close_id = str(t.get("_open_oid")), str(t.get("_close_oid"))
            entry, close = fills.get(open_id), fills.get(close_id)
            lo = entry["ts"] if entry else int(t["_entry_ns"]) - slack
            hi = close["ts"] if close else int(t["_exit_ns"]) + slack
            long = t["side"] == "LONG"
            own = {open_id, close_id}
            ins = window((False, long), lo, hi, own)
            outs = window((True, not long), lo, hi, own)
            t["exit_reason"] = (close or {}).get("reason") or None
            entry_limit = None if entry else limit_price(open_id)
            exit_limit = None if close else limit_price(close_id)
            t["entry_kind"] = entry["kind"] if entry else ("limit" if entry_limit else None)
            t["exit_kind"] = close["kind"] if close else ("limit" if exit_limit else None)
            t["exit_gap"] = bool(close["gap"]) if close else False
            t["exit_level_found"] = bool(close["level"]) if close else True
            t["exit_mixed"] = len({(f["kind"], f["reason"]) for f in outs}) > 1
            t["entry_reference"] = average(ins) or (entry["reference"] if entry else entry_limit)
            t["exit_reference"] = average(outs) or (close["reference"] if close else exit_limit)

    def funding_for_result(self) -> funding_mod.FundingPlan | None:
        """
        The funding plan `collect_result` applies, or None when funding is off or cannot be applied.
        """
        return self.funding if self.funding.applied else None

    def meta(self) -> dict[str, Any]:
        counts = self.fill_model.counts
        missing = sum(h[2] for h in self.holes)
        unfilled = self.fill_model.touched_unfilled() if self.limit_fill == "through" else 0
        # what was APPLIED (the API compares it with what was asked for; an older backtester has none of this)
        applied = ["limit_through"] if self.limit_fill == "through" else []
        applied.append("stop_entry_slippage")
        if self.funding.applied and self.funding.computed:
            applied.append("funding")
        return {
            "mode": "realistic",
            "slippage_bps": dict(self.slippage),
            "realistic": {
                "mark_minutes": self.minutes,
                "mark_candles": len(self.marks),
                "mark_holes": len(self.holes),
                "mark_hole_minutes": missing,
                "first_holes": [
                    {"from": _hms(a), "to": _hms(b), "minutes": n} for a, b, n in self.holes[:5]
                ],
                "exits_on_mark": int(counts["level_exits"]),
                "exits_without_level": int(counts["exits_without_level"]),
                "gap_exits": int(counts["gap_exits"]),
                "entries": int(counts["entries"]),
                "candle_exits": int(counts["candle_exits"]),
                "applied": applied,
                "limit_fill": self.limit_fill,
                "limit_touches": int(counts["limit_touches"]),
                "limit_touched_unfilled": unfilled,
                "stop_entries": int(counts["stop_entries"]),
                "stop_entry_gaps": int(counts["stop_entry_gaps"]),
                "funding": self.funding.meta(self.last_close_ns),
            },
        }

    def warnings(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        missing = sum(h[2] for h in self.holes)
        if missing:
            first = self.holes[0]
            out.append(
                {
                    "severity": "warning",
                    "code": "mark_data_holes",
                    "message": (
                        f"The mark price data has {len(self.holes)} hole(s) in the period "
                        f"({missing} of {self.minutes} minutes missing; the first is {_hms(first[0])} "
                        f"to {_hms(first[1])} UTC). There the strategy judged its stop loss and take "
                        "profit on the candle high and low, as the live node does when the mark price "
                        "stops. Download the mark data again to fill the holes."
                    ),
                }
            )
        out.extend(self.funding.warnings())
        if self.limit_fill == "through":
            unfilled = self.fill_model.touched_unfilled()
            if unfilled:
                out.append(
                    {
                        "severity": "warning",
                        "code": "limit_touched_unfilled",
                        "message": (
                            f"{unfilled} limit order(s) were touched by the price but not filled, because a "
                            "limit order here fills only when the price trades through it by at least one tick "
                            "(a candle cannot show the queue at the exchange). Choose 'on touch' for limit "
                            "orders to fill them as soon as a candle touches the price."
                        ),
                    }
                )
        gaps_seen = self.fill_model.counts["gap_exits"]
        if gaps_seen:
            out.append(
                {
                    "severity": "warning",
                    "code": "stop_gap_exits",
                    "message": (
                        f"{gaps_seen} stop exit(s) were decided on a mark price that was already beyond the "
                        "stop (a gap, or a hole in the mark data) with no earlier mark to show the crossing. "
                        "They were priced from that mark, not from the stop level, as the live node would "
                        "have filled them."
                    ),
                }
            )
        if self.sub_minute:
            out.append(
                {
                    "severity": "warning",
                    "code": "realistic_sub_minute",
                    "message": (
                        "This strategy runs on candles shorter than a minute, but the mark price data is "
                        "one-minute candles: each minute's high and low arrive 15 and 30 seconds into the "
                        "minute, so a position opened later in a minute never meets the rest of that "
                        "minute's range. Stop and take profit exits are less exact than on longer candles."
                    ),
                }
            )
        if self.custom_code:
            out.append(
                {
                    "severity": "warning",
                    "code": "realistic_custom_code",
                    "message": (
                        "This is custom code. Its market orders were priced with the slippage, but its own "
                        "stop loss and take profit are judged on the mark price only if the code reads the "
                        "mark price itself."
                    ),
                }
            )
        lost = self.fill_model.counts["exits_without_level"]
        if lost:
            out.append(
                {
                    "severity": "warning",
                    "code": "exit_level_unknown",
                    "message": (
                        f"{lost} exit(s) decided on the mark price had no level to price from "
                        f"(for example {self.fill_model.no_level_examples[0]}); they were priced from "
                        "the latest mark price instead."
                    ),
                }
            )
        return out


def prepare(
    job: dict[str, Any],
    instrument: Any,
    first_open_ns: int,
    last_close_ns: int,
    reader: MarkReader,
    period_start_ns: int | None = None,
    bar_seconds: int = 60,
) -> Context:
    """
    Check the job and read the mark candles. Raises `RealisticError` (a job the user must change) when the coin
    has no mark price, the period is too long or the catalog has no mark candles in it.
    """
    product = str(job["instrument_id"]).split("-")[-1].split(".")[0]
    if product not in MARK_PRODUCTS:
        raise RealisticError(
            f"Realistic mode needs a LINEAR or INVERSE coin (it uses the mark price); {job['instrument_id']} "
            "is not one. Use Fast mode"
        )
    slippage = normalize_slippage(job.get("slippage_bps"))
    problem = period_problem(
        first_open_ns if period_start_ns is None else period_start_ns, last_close_ns
    )
    if problem:
        raise RealisticError(problem)
    marks = load_marks(reader, first_open_ns, last_close_ns)
    if not len(marks):
        raise RealisticError(
            f"no mark price candles ({mark_bar_type(job['instrument_id'])}) in the catalog for the "
            "period; download the mark data first, or use Fast mode"
        )
    minutes = max(1, (last_close_ns - first_open_ns) // MINUTE_NS)
    holes = holes_of(marks, first_open_ns, last_close_ns)
    problem = hole_share_problem(holes, minutes, last_close_ns)
    if problem:
        raise RealisticError(problem)
    fill = job.get("fill_model") or {}
    limit_fill = normalize_limit_fill(job.get("limit_fill"))
    model = make_fill_model_class()(
        slippage,
        prob_fill_on_limit=float(fill.get("prob_fill_on_limit", 1.0)),
        seed=int(fill.get("random_seed", 42)),
        limit_fill=limit_fill,
    )
    funding = funding_mod.FundingPlan.from_job(job.get("funding"), inverse=product == "INVERSE")
    model.marks = marks
    model.inc = instrument.price_increment.as_decimal()
    return Context(
        slippage,
        marks,
        holes,
        minutes,
        model,
        instrument,
        custom_code=job.get("code_origin") != "compiled",
        sub_minute=bar_seconds < 60,
        limit_fill=limit_fill,
        funding=funding,
        last_close_ns=last_close_ns,
    )


def catalog_reader(catalog_path: str, instrument_id: str) -> MarkReader:
    """
    A reader of the MARK candles of `instrument_id` in the Parquet catalog (read-only; waits for a writer).
    """
    from nautilus_trader.model import NautilusDataType
    from nautilus_trader.persistence import ParquetDataCatalog

    from .runner import _shared_catalog_lock

    series_id = mark_bar_type(instrument_id)
    catalog = ParquetDataCatalog(catalog_path)

    def read(a: int, b: int) -> list[MarkRow]:
        with _shared_catalog_lock(catalog_path):
            found = catalog.query(NautilusDataType.Bar, identifiers=[series_id], start=a, end=b)
        return [
            (int(x.ts_event), float(x.open), float(x.high), float(x.low), float(x.close))
            for x in found
        ]

    return read
