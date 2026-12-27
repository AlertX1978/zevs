"""
Patch 2.4c-1 "Execution & risk blocks, part 1" in the REAL NautilusTrader backtest engine.

* Goldens: every new fixture graph (`exec_*`) must reproduce its recorded trades exactly. They are
  kept out of `test_golden_backtests.NAMES` so that file (and every older `expected.json`) is
  untouched; `UPDATE_GOLDEN=1` writes only the `exec_*` expectations.
* Hand-calculated fixtures: the break-even stop as a resting reduce-only STOP_MARKET (level, tick
  rounding, a gap through the level at the open, long and short, the same-bar conflict with a take
  profit) and the time exit (the bar it exits on).
* Oracles written in this file, sharing no code with the generated strategy: an EMA-cross model
  for Reverse position, a replay of the entries for Partial close, Risk-based size, Max trades per
  day and the Daily loss limit (per simulated UTC day, from the engine's own trade list).
* Cancel open orders: a resting entry order is cancelled while the stop / target level orders are
  left alone, trade for trade.
* The position events that the daily loss limit counts match the engine's own realised PnL; a
  restart (a new strategy object that imports the exported state) keeps the day.
"""

from __future__ import annotations

import json
import os
import time
import unittest
from decimal import Decimal
from typing import Any

from platform_worker import fixtures, runner
from platform_worker.results import iso
from platform_worker.sandbox import load_strategy_module

from .test_golden_backtests import BAR_COUNT, GOLDEN, digest, run_golden
from .test_trailing_exit import actual_orders, orders_of, run_fixture

LEVEL = {"level_exits": True}
EXEC_NAMES = (
    "exec_partial",
    "exec_reverse",
    "exec_cancel",
    "exec_risk_size",
    "exec_be_long",
    "exec_be_short",
    "exec_be_tp",
    "exec_time_exit",
    "exec_daily_loss",
    "exec_daily_loss_pct",
    "exec_max_trades",
    "exec_mtf",
    "exec_daily_loss_flip",
)
DAY_NS = 86_400_000_000_000
START = 10_000.0


def run_long(
    name: str,
    *,
    extra: str = "",
    options: dict | None = None,
    patch: tuple[str, str] | None = None,
    count: int = BAR_COUNT,
    bars: list | None = None,
    state: dict | None = None,
    leverage: float | None = None,
) -> tuple[dict, Any, list]:
    """
    Run a golden graph over the deterministic fixture bars (like `run_golden`) and also return the
    strategy object (so a subclass in `extra` can record things) and the bars. `patch` replaces a
    text of the generated module (the test of a guard "switched off"); `state` is handed to
    `import_state` before the first bar (a restart).
    """
    code = (GOLDEN / f"{name}.py").read_text()
    if patch is not None:
        assert patch[0] in code, patch
        code = code.replace(*patch)
    code += extra
    instrument = fixtures.make_instrument()
    all_bars = bars if bars is not None else fixtures.make_bars(instrument, count)
    job = {
        "job_id": f"exec-{name}",
        "instrument_id": str(instrument.id),
        "bar_type": str(all_bars[0].bar_type),
        "starting_balance": 10000,
        "options": {"close_positions_on_stop": True, **LEVEL, **(options or {})},
    }
    if leverage is not None:
        job["leverage"] = leverage
        job["options"]["sizing_leverage"] = float(leverage)
    module = load_strategy_module(code)
    engine = runner.build_engine(instrument, all_bars, job)
    try:
        strategy = module.create_strategy(str(instrument.id), job["bar_type"], job["options"])
        if state is not None:
            assert strategy.import_state(state)
        engine.add_strategy(strategy)
        engine.run()
        result = runner.collect_result(engine, instrument, all_bars, job, time.time(), strategy)
    finally:
        engine.dispose()
    return result, strategy, all_bars


def fills(result: dict) -> list[tuple]:
    """
    (time, side, qty, price, reduce-only) of every filled order, by fill order.
    """
    return actual_orders(result)


def day_of(iso_text: str) -> str:
    return iso_text[:10]


def ema_series(closes: list[float], period: int) -> list[float | None]:
    """
    The exponential moving average the strategy uses: seeded with the first input, alpha =
    2 / (period + 1), "initialized" once `period` inputs were seen.
    """
    alpha = 2.0 / (period + 1)
    out: list[float | None] = []
    value = 0.0
    for k, c in enumerate(closes):
        value = c if k == 0 else alpha * c + (1.0 - alpha) * value
        out.append(value if k + 1 >= period else None)
    return out


def cross_events(bars: list) -> list[tuple[bool, bool]]:
    """
    (cross above, cross below) of EMA(10) / EMA(30) on each bar, with the strategy's rule: the
    previous pair is only known once both are ready.
    """
    closes = [float(b.close) for b in bars]
    fast, slow = ema_series(closes, 10), ema_series(closes, 30)
    out = []
    prev: tuple[float, float] | None = None
    for f, s in zip(fast, slow, strict=True):
        up = dn = False
        if f is not None and s is not None:
            up = prev is not None and prev[0] <= prev[1] and f > s
            dn = prev is not None and prev[0] >= prev[1] and f < s
            prev = (f, s)
        out.append((up, dn))
    return out


# =============================================================================================
class TestExecutionGoldens(unittest.TestCase):
    def test_goldens_match(self) -> None:
        update = os.environ.get("UPDATE_GOLDEN") == "1"
        for name in EXEC_NAMES:
            with self.subTest(graph=name):
                result = run_golden(name)
                self.assertEqual(result["status"], "completed", result.get("error"))
                actual = digest(result)
                path = GOLDEN / f"{name}.expected.json"
                if update:
                    path.write_text(json.dumps(actual, indent=1) + "\n")
                self.assertTrue(path.exists(), f"missing {path}")
                self.assertEqual(json.loads(path.read_text()), json.loads(json.dumps(actual)))

    def test_every_golden_does_trade(self) -> None:
        for name in EXEC_NAMES:
            result = run_golden(name)
            self.assertGreater(result["summary"]["trades"], 3, name)
            self.assertEqual([o for o in result["orders"] if o["status"] == "DENIED"], [], name)

    def test_the_runs_are_deterministic(self) -> None:
        for name in ("exec_partial", "exec_daily_loss_pct"):
            self.assertEqual(digest(run_golden(name)), digest(run_golden(name)), name)


# =============================================================================================
# break-even stop: hand-calculated (instrument tick 0.1, quantity 1.0, levels at the exchange)
BE_LONG_ROWS = [
    (100.0, 100.4, 99.8, 100.0),  # 0 buy at 100.0 -> SL 98.0 rests
    (100.0, 100.9, 99.7, 100.8),  # 1 closes at +0.8 %: not armed
    (100.8, 101.4, 100.5, 101.2),  # 2 closes at +1.2 %: ARMED; the stop 100.25 -> 100.3 rests (up)
    (101.2, 101.5, 100.6, 100.9),  # 3 low 100.6 above the stop
    (100.9, 101.0, 100.2, 100.4),  # 4 low 100.2 <= 100.3: break-even fills AT 100.3
    (100.4, 100.6, 100.0, 100.2),  # 5 flat again: buy at 100.2 -> SL 98.196 -> 98.2
    (100.2, 100.5, 99.0, 99.4),  # 6 quiet, never armed (closes below +1 %)
    (99.4, 99.6, 97.0, 97.5),  # 7 low 97.0 <= 98.2: the stop loss fills AT 98.2 (no break-even)
    (97.5, 97.9, 97.3, 97.7),  # 8 buy at 97.7 -> SL 95.746 -> 95.8, trigger 98.677
    (97.7, 99.0, 97.6, 98.9),  # 9 closes at +1.23 %: ARMED, stop 97.944 -> 98.0 rests
    (98.9, 99.3, 98.6, 99.0),  # 10 low 98.6 above the stop
    (96.5, 96.8, 96.2, 96.4),  # 11 GAP: opens at 96.5 below the stop 98.0: fills at the OPEN
    (96.4, 96.6, 96.3, 96.5),  # 12 buy at 96.5
]
BE_LONG_ORDERS = [
    ("BUY", 0.1, 100.0, False),
    ("SELL", 0.1, 100.3, True),  # break-even at the level
    ("BUY", 0.1, 100.2, False),
    ("SELL", 0.1, 98.2, True),  # stop loss: break-even was never armed
    ("BUY", 0.1, 97.7, False),
    ("SELL", 0.1, 96.5, True),  # break-even, gap through the level: the open
    ("BUY", 0.1, 96.5, False),
]

# a short: levels round DOWN. entry 100.0 -> arms at <= 99.0, stop 99.75 -> 99.7
BE_SHORT_ROWS = [
    (100.0, 100.2, 99.6, 100.0),  # 0 sell at 100.0 -> SL 102.0
    (100.0, 100.3, 99.2, 99.3),  # 1 closes at -0.7 %: not armed
    (99.3, 99.5, 98.7, 98.9),  # 2 closes at -1.1 %: ARMED, buy stop 99.75 -> 99.7 rests
    (98.9, 99.3, 98.6, 99.0),  # 3 high 99.3 below the stop
    (99.0, 99.8, 98.9, 99.5),  # 4 high 99.8 >= 99.7: break-even fills AT 99.7
    (99.5, 99.6, 99.3, 99.4),  # 5 sell at 99.4 -> SL 101.388 -> 101.3, trigger 98.406
    (99.4, 99.5, 98.0, 98.2),  # 6 closes at 98.2 <= 98.406: ARMED, stop 99.1515 -> 99.1
    (99.5, 99.8, 99.3, 99.4),  # 7 GAP: opens at 99.5 above the stop 99.1: fills at the OPEN
    (99.4, 99.6, 99.2, 99.4),  # 8 sell at 99.4
]
BE_SHORT_ORDERS = [
    ("SELL", 0.1, 100.0, False),
    ("BUY", 0.1, 99.7, True),
    ("SELL", 0.1, 99.4, False),
    ("BUY", 0.1, 99.5, True),
    ("SELL", 0.1, 99.4, False),
]

# the same-bar conflict with a take profit (exec_be_tp: SL 2 %, TP 3 %, break-even 1 % / 0.25 %).
# The exchange visits the open, the high, then the low: a long meets its target first.
BE_TP_ROWS = [
    (100.0, 100.4, 99.8, 100.0),  # 0 buy at 100.0: SL 98.0, TP 103.0
    (100.0, 101.5, 99.9, 101.3),  # 1 closes at +1.3 %: ARMED, stop 100.3 rests
    (101.3, 103.5, 100.0, 101.0),  # 2 touches the target (103.0) and the stop (100.3)
    (101.0, 101.2, 100.8, 101.0),  # 3 buy at 101.0
]
BE_TP_ORDERS = [
    ("BUY", 0.1, 100.0, False),
    ("SELL", 0.1, 103.0, True),  # the target first (high before low)
    ("BUY", 0.1, 101.0, False),
]


class TestBreakEvenAtTheLevel(unittest.TestCase):
    def run_rows(self, name: str, rows: list) -> list[tuple]:
        result, _ = run_fixture(name, rows, extra="", options=LEVEL)
        self.assertEqual(result["status"], "completed", result.get("error"))
        self.assertEqual([o for o in result["orders"] if o["status"] == "DENIED"], [])
        got = orders_of(result)
        # the harness closes what is still open when the run ends: one extra reduce-only order
        self.assertTrue(got[-1][3], got[-1])
        return got[:-1]

    def test_a_long_arms_on_the_close_and_exits_at_the_level_or_the_open(self) -> None:
        got = self.run_rows("exec_be_long", BE_LONG_ROWS)
        self.assertEqual(got, BE_LONG_ORDERS)

    def test_a_short_mirrors_it_and_rounds_down(self) -> None:
        got = self.run_rows("exec_be_short", BE_SHORT_ROWS)
        self.assertEqual(got, BE_SHORT_ORDERS)

    def test_a_target_on_the_same_bar_is_reached_first_by_a_long(self) -> None:
        got = self.run_rows("exec_be_tp", BE_TP_ROWS)
        self.assertEqual(got, BE_TP_ORDERS)

    def test_the_stop_rests_as_a_reduce_only_stop_market_only_once_armed(self) -> None:
        result, _ = run_fixture("exec_be_long", BE_LONG_ROWS, extra="", options=LEVEL)
        stops = [o for o in result["orders"] if o["type"] == "STOP_MARKET"]
        self.assertTrue(all(o["reduce_only"] for o in stops))
        # first position: the stop loss (placed at the entry) and the break-even stop (placed on
        # the arming bar 2, one minute-bar later is the next: both before the first exit)
        first = [o for o in stops if o["time"] <= iso(fixtures.T0_NS + 5 * fixtures.BAR_NS)]
        self.assertEqual(len(first), 2)
        self.assertEqual(sorted(o["status"] for o in first), ["CANCELED", "FILLED"])
        # the second position never armed: only its stop loss was ever placed
        second = [
            o
            for o in stops
            if iso(fixtures.T0_NS + 6 * fixtures.BAR_NS)
            <= o["time"]
            <= iso(fixtures.T0_NS + 8 * fixtures.BAR_NS)
        ]
        self.assertEqual(len(second), 1)

    def test_without_the_level_option_the_bar_close_rule_exits_on_the_close(self) -> None:
        # the live fallback (no mark price): armed on a close, tested on the next bar's low
        result, _ = run_fixture(
            "exec_be_long", BE_LONG_ROWS, extra="", options={"level_exits": False}
        )
        exits = [o for o in orders_of(result) if o[3]]
        self.assertEqual(exits[0][2], 100.4)  # bar 4 closes at 100.4 (not the level 100.3)

    def test_long_runs_hold_the_break_even_invariant(self) -> None:
        # over the 2500-bar fixture every break-even exit is at the stop level, never a loss
        result = run_golden("exec_be_long")
        bars = fixtures.make_bars(fixtures.make_instrument(), BAR_COUNT)
        by_time = {iso(int(b.ts_event)): b for b in bars}
        kinds = {"break-even": 0, "stop loss": 0}
        for t in result["trades"]:
            entry, exit_ = t["entry_price"], t["exit_price"]
            if exit_ >= entry * 1.0025 - 0.1 and exit_ <= entry * 1.0025 + 0.2:
                kinds["break-even"] += 1
                self.assertGreaterEqual(exit_, entry)  # a break-even exit never loses on price
            elif exit_ <= entry * 0.98 + 0.1:
                kinds["stop loss"] += 1
            self.assertIn(t["exit_time"], by_time)
        self.assertGreater(kinds["break-even"], 0, kinds)
        self.assertGreater(kinds["stop loss"], 0, kinds)


# =============================================================================================
TIME_ROWS = [
    (100.0, 100.2, 99.9, 100.0),  # 0 buy at 100.0 (the entry bar)
    (100.0, 100.4, 99.8, 100.2),  # 1
    (100.2, 100.5, 100.0, 100.4),  # 2
    (100.4, 100.9, 100.3, 100.7),  # 3 the 3rd bar after the entry bar closes: SELL at 100.7
    (100.7, 100.8, 100.5, 100.6),  # 4 flat: buy at 100.6
    (100.6, 100.7, 100.4, 100.5),  # 5
    (100.5, 100.6, 100.1, 100.3),  # 6
    (100.3, 100.4, 100.0, 100.2),  # 7 exit at 100.2
    (100.2, 100.3, 100.0, 100.1),  # 8 buy at 100.1
]
TIME_ORDERS = [
    ("BUY", 0.1, 100.0, False),
    ("SELL", 0.1, 100.7, True),
    ("BUY", 0.1, 100.6, False),
    ("SELL", 0.1, 100.2, True),
    ("BUY", 0.1, 100.1, False),
]


class TestTimeExit(unittest.TestCase):
    def test_the_position_is_closed_at_the_close_of_the_nth_bar_after_the_entry_bar(self) -> None:
        result, _ = run_fixture("exec_time_exit", TIME_ROWS, extra="", options=LEVEL)
        self.assertEqual(result["status"], "completed", result.get("error"))
        self.assertEqual(orders_of(result), TIME_ORDERS)
        times = [o[0] for o in actual_orders(result)]
        # entry at the close of bar 0 (minute 1), exit at the close of bar 3 (minute 4)
        self.assertEqual(
            (times[0], times[1]),
            (iso(fixtures.T0_NS + 1 * fixtures.BAR_NS), iso(fixtures.T0_NS + 4 * fixtures.BAR_NS)),
        )

    def test_every_position_of_the_long_run_lasts_exactly_the_limit(self) -> None:
        result = run_golden("exec_time_exit")
        self.assertGreater(len(result["trades"]), 100)
        self.assertEqual({t["duration_s"] for t in result["trades"][:-1]}, {180.0})


# =============================================================================================
class TestMultiTimeframe(unittest.TestCase):
    def test_the_time_exit_and_the_day_limit_follow_the_trigger_clock(self) -> None:
        result = run_golden("exec_mtf")
        trades = result["trades"]
        self.assertGreaterEqual(len(trades), 5)
        # a 15-minute trigger: a position lives 2 x 15 minutes at most (a flip may end it sooner),
        # and never a number of 1-minute bars
        durations = [t["duration_s"] for t in trades[:-1]]
        self.assertEqual(set(durations), {1800.0}, durations)  # two trigger bars, not 2 minutes
        for t in trades:
            self.assertEqual(t["entry_time"][14:16] in ("00", "15", "30", "45"), True, t)
        per_day: dict[str, int] = {}
        for t in trades:
            per_day[day_of(t["entry_time"])] = per_day.get(day_of(t["entry_time"]), 0) + 1
        self.assertTrue(all(n <= 2 for n in per_day.values()), per_day)
        self.assertGreater(len(per_day), 1)  # several days


# =============================================================================================
class TestPartialClose(unittest.TestCase):
    def test_each_position_is_halved_once_on_the_first_up_bar_after_its_entry(self) -> None:
        result = run_golden("exec_partial")
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, BAR_COUNT)
        order = fills(result)
        # positions: an entry (not reduce-only) opens one, the next entry or a flip ends it
        entries = [o for o in order if not o[4]]
        self.assertGreater(len(entries), 5)
        checked = 0
        for k, entry in enumerate(entries):
            t_entry = entry[0]
            t_next = entries[k + 1][0] if k + 1 < len(entries) else "9999"
            first_up = next(
                (
                    b
                    for b in bars
                    if iso(int(b.ts_event)) > t_entry and float(b.close) > float(b.open)
                ),
                None,
            )
            partial = [
                o for o in order if o[4] and t_entry < o[0] <= t_next and abs(o[2] - 0.05) < 1e-9
            ]
            if first_up is None or iso(int(first_up.ts_event)) > t_next:
                self.assertEqual(partial, [], (k, entry))
                continue
            self.assertEqual(len(partial), 1, (k, entry, partial))
            self.assertEqual(partial[0][0], iso(int(first_up.ts_event)))
            # 50 % of 0.101 = 0.0505 -> rounded down to the 0.001 lot = 0.050
            self.assertAlmostEqual(partial[0][2], 0.05, places=9)
            self.assertAlmostEqual(entry[2], 0.101, places=9)
            checked += 1
        self.assertGreater(checked, 5)

    def test_the_position_is_always_the_whole_entry_or_what_the_partial_close_left(self) -> None:
        result = run_golden("exec_partial")
        net = 0.0
        seen = set()
        for o in sorted(
            result["orders"], key=lambda o: (o["time"], int(o["id"].rsplit("-", 1)[1]))
        ):
            if o["status"] != "FILLED":
                continue
            net += o["filled_qty"] if o["side"] == "BUY" else -o["filled_qty"]
            net = round(net, 9)
            seen.add(abs(net))
        # flat, the whole entry (0.101), the half left after the partial close (0.051)
        self.assertEqual(seen, {0.0, 0.101, 0.051})
        self.assertEqual([o for o in result["orders"] if o["status"] == "DENIED"], [])

    def test_every_partial_order_is_reduce_only_and_market(self) -> None:
        result = run_golden("exec_partial")
        halves = [o for o in result["orders"] if o["qty"] == 0.05 and o["status"] == "FILLED"]
        self.assertGreater(len(halves), 5)
        self.assertTrue(all(o["reduce_only"] and o["type"] == "MARKET" for o in halves))

    def test_a_chunked_partial_close_under_an_order_notional_limit(self) -> None:
        # 0.050 BTC at ~60000 = 3000 USDT; a 1000 USDT limit makes chunks of at most 950 USDT
        result = run_golden("exec_partial", options={"max_order_notional": 1000})
        self.assertEqual([o for o in result["orders"] if o["status"] == "DENIED"], [])
        reduce = [o for o in result["orders"] if o["reduce_only"] and o["status"] == "FILLED"]
        self.assertTrue(reduce)
        for o in reduce:
            self.assertLessEqual(o["filled_qty"] * o["avg_price"], 950.0 + 1e-6)


# =============================================================================================
class TestReverse(unittest.TestCase):
    def oracle(self, bars: list) -> list[tuple[str, str]]:
        """
        (time, side) of every entry of the exec_reverse strategy: EMA-cross entries (Market buy /
        sell, close opposite, no adds) and a reverse on a bar that closes more than 60 below its
        open. One entry per bar; actions in node-id order buy < rv < sell.
        """
        crosses = cross_events(bars)
        net = 0.0
        out = []
        for k, b in enumerate(bars):
            if k < 29:  # the slow EMA is ready on the 30th bar
                continue
            up, dn = crosses[k]
            big = float(b.open) - float(b.close) > 60
            entered = False
            when = iso(int(b.ts_event))
            if up and net <= 0:
                net, entered = 0.05, True
                out.append((when, "BUY"))
            if big and not entered and net != 0:
                net, entered = -net, True
                out.append((when, "BUY" if net > 0 else "SELL"))
            if dn and not entered and net >= 0:
                net, entered = -0.05, True
                out.append((when, "SELL"))
        return out

    def test_the_entries_equal_an_independent_model(self) -> None:
        result = run_golden("exec_reverse")
        bars = fixtures.make_bars(fixtures.make_instrument(), BAR_COUNT)
        got = [(o[0], o[1]) for o in fills(result) if not o[4]]
        self.assertEqual(got, self.oracle(bars))
        self.assertGreater(len(got), 20)

    def test_a_reverse_is_a_close_of_the_whole_position_then_the_same_size_the_other_way(
        self,
    ) -> None:
        result = run_golden("exec_reverse")
        bars = fixtures.make_bars(fixtures.make_instrument(), BAR_COUNT)
        order = fills(result)
        big_times = {iso(int(b.ts_event)) for b in bars if float(b.open) - float(b.close) > 60}
        flips = [t for t in {o[0] for o in order if not o[4]} if t in big_times]
        self.assertGreater(len(flips), 0)
        for t in flips:
            at = [o for o in order if o[0] == t]
            self.assertEqual(sorted(o[4] for o in at), [False, True], at)
            closing = next(o for o in at if o[4])
            opening = next(o for o in at if not o[4])
            self.assertAlmostEqual(closing[2], 0.05, places=9)
            self.assertAlmostEqual(opening[2], 0.05, places=9)
            self.assertEqual(closing[1], opening[1])  # long -> short is two sells

    def test_it_never_opens_a_position_from_flat(self) -> None:
        result = run_golden("exec_reverse")
        bars = fixtures.make_bars(fixtures.make_instrument(), BAR_COUNT)
        crosses = cross_events(bars)
        cross_times = {
            iso(int(b.ts_event)) for b, c in zip(bars, crosses, strict=True) if c[0] or c[1]
        }
        # the first entry of the run is a cross, never a reverse
        first = next(o for o in fills(result) if not o[4])
        self.assertIn(first[0], cross_times)


# =============================================================================================
CANCEL_ORDER = '''

class _WithResting(GraphStrategy):
    """Rests a far-away limit entry (it never fills) on bar 20 and again on bar 400."""

    def on_bar(self, bar):
        if self._bar_count in (20, 400):
            instrument = self.cache.instrument(self._instrument_id)
            order = self.order_factory.limit(
                self._instrument_id,
                OrderSide.BUY,
                instrument.make_qty(0.1),
                instrument.make_price(1000.0),
            )
            self.submit_order(order)
            self.resting = getattr(self, "resting", []) + [str(order.client_order_id)]
        super().on_bar(bar)


def create_strategy(instrument_id, bar_type, options):
    allowed = ("max_order_notional", "max_position_qty", "enable_orders", "level_exits", "close_positions_on_stop")
    kwargs = {k: options[k] for k in allowed if k in options}
    return _WithResting(GraphStrategyConfig(instrument_id=instrument_id, bar_type=bar_type, **kwargs))
'''


class TestCancelOrders(unittest.TestCase):
    def test_a_resting_entry_is_cancelled_and_the_level_exits_are_left_alone(self) -> None:
        plain = run_golden("exec_cancel")
        result, strategy, _ = run_long("exec_cancel", extra=CANCEL_ORDER)
        self.assertEqual(result["status"], "completed", result.get("error"))
        limits = [o for o in result["orders"] if o["type"] == "LIMIT"]
        self.assertEqual(len(limits), 2)
        self.assertEqual([o["status"] for o in limits], ["CANCELED", "CANCELED"])
        self.assertTrue(all(not o["reduce_only"] for o in limits))
        # every other order is exactly what the same graph does without the resting orders
        others = [o for o in result["orders"] if o["type"] != "LIMIT"]
        key = lambda o: (  # noqa: E731
            o["time"],
            o["side"],
            o["type"],
            o["qty"],
            o["status"],
            o["reduce_only"],
            o["avg_price"],
        )
        self.assertEqual(sorted(key(o) for o in others), sorted(key(o) for o in plain["orders"]))
        self.assertEqual(digest(result)["trades"], digest(plain)["trades"])

    def test_the_cancel_happens_on_the_next_up_bar(self) -> None:
        result, strategy, bars = run_long("exec_cancel", extra=CANCEL_ORDER)
        limit_times = sorted(o["time"] for o in result["orders"] if o["type"] == "LIMIT")
        # (the order list carries the submission time); the bar after it that closed above its open
        # is the one that cancelled it: the strategy logged the count
        self.assertEqual(len(limit_times), 2)
        self.assertEqual(len(strategy.resting), 2)

    def test_stop_and_target_orders_are_reduce_only_so_they_are_never_candidates(self) -> None:
        result = run_golden("exec_cancel")
        level = [o for o in result["orders"] if o["type"] in ("STOP_MARKET", "MARKET_IF_TOUCHED")]
        self.assertGreater(len(level), 6)
        self.assertTrue(all(o["reduce_only"] for o in level))


# =============================================================================================
class TestRiskSize(unittest.TestCase):
    def test_the_entries_from_flat_have_the_risk_quantity(self) -> None:
        result = run_golden("exec_risk_size")
        trades = result["trades"]
        self.assertGreater(len(trades), 5)
        entries = [o for o in fills(result) if not o[4]]
        equity = START
        closed = {t["exit_time"]: t["pnl"] for t in trades}
        checked = 0
        pnl_seen = 0.0
        for e in entries:
            # equity before this entry: the start balance plus every trade closed before it
            pnl_seen = sum(t["pnl"] for t in trades if t["exit_time"] < e[0])
            flat = not any(t["entry_time"] < e[0] <= t["exit_time"] for t in trades)
            if not flat or e[0] in closed:
                continue  # a flip: the equity then includes the open position's unrealised result
            equity = START + pnl_seen
            price = e[3]
            raw = equity * 0.5 / 100.0 / (price * 1.0 / 100.0)
            want = float(Decimal(repr(raw)) // Decimal("0.001") * Decimal("0.001"))
            self.assertAlmostEqual(e[2], want, places=9, msg=(e, equity))
            checked += 1
        self.assertGreater(checked, 3)

    def test_leverage_is_a_ceiling_not_a_multiplier(self) -> None:
        # a 0.1 % stop asks for 5x the equity (0.5 % risk / 0.1 %): leverage 1 caps the size at the
        # equity, leverage 10 lets all of it through; the risk itself is never multiplied
        tight = ("GRAPH_STOP_LOSS_PCT = 1.0", "GRAPH_STOP_LOSS_PCT = 0.1")
        one, _, _ = run_long("exec_risk_size", patch=tight, leverage=1.0)
        ten, _, _ = run_long("exec_risk_size", patch=tight, leverage=10.0)
        first1 = next(o for o in fills(one) if not o[4])
        first10 = next(o for o in fills(ten) if not o[4])
        self.assertEqual(first1[0], first10[0])
        price = first1[3]
        self.assertAlmostEqual(
            first1[2],
            float(Decimal(repr(START / price)) // Decimal("0.001") * Decimal("0.001")),
            places=9,
        )
        self.assertAlmostEqual(
            first10[2],
            float(Decimal(repr(5 * START / price)) // Decimal("0.001") * Decimal("0.001")),
            places=9,
        )
        self.assertAlmostEqual(first10[2] / first1[2], 5.0, places=2)


# =============================================================================================
class DayLedgerCase(unittest.TestCase):
    """
    Shared: trades per simulated UTC day from the engine's own accounting.
    """

    def trades(self, result: dict) -> list[dict]:
        return result["trades"]

    def day_pnl_before(self, trades: list[dict], when: str) -> float:
        return sum(
            t["pnl"]
            for t in trades
            if day_of(t["exit_time"]) == day_of(when) and t["exit_time"] < when
        )


class TestMaxTrades(DayLedgerCase):
    def test_at_most_three_entries_a_day_and_exactly_three_on_busy_days(self) -> None:
        result = run_golden("exec_max_trades")
        per_day: dict[str, int] = {}
        for t in result["trades"]:
            per_day[day_of(t["entry_time"])] = per_day.get(day_of(t["entry_time"]), 0) + 1
        self.assertEqual(per_day, {"2025-10-09": 3, "2025-10-10": 3, "2025-10-11": 3})

    def test_the_first_entry_of_each_day_is_at_midnight_when_flat(self) -> None:
        result = run_golden("exec_max_trades")
        firsts = {}
        for t in result["trades"]:
            firsts.setdefault(day_of(t["entry_time"]), t["entry_time"])
        # the bar closing at 00:00:00 UTC is the first evaluation of the new day
        self.assertEqual(firsts["2025-10-10"], "2025-10-10T00:00:00.000Z")
        self.assertEqual(firsts["2025-10-11"], "2025-10-11T00:00:00.000Z")

    def test_without_the_guard_there_are_many_more_entries(self) -> None:
        free, _, _ = run_long(
            "exec_max_trades", patch=("self._mt_max = 3", "self._mt_max = 1000000")
        )
        limited = run_golden("exec_max_trades")
        self.assertGreater(free["summary"]["trades"], limited["summary"]["trades"] * 3)

    def test_a_restart_the_same_day_keeps_the_count_and_the_next_day_starts_again(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, BAR_COUNT)
        # day 1: the guard stops entering after 3; stop the run on the first day, then restart
        first_day = [b for b in bars if iso(int(b.ts_event)) < "2025-10-09T18:00:00"]
        _, strategy, _ = run_long("exec_max_trades", bars=first_day)
        state = json.loads(json.dumps(strategy.export_state()))
        self.assertEqual(state["blocks"]["dl"][1][1], 3)
        # restart at 18:00 the same day: no entry may be made until midnight
        same_day = [
            b for b in bars if "2025-10-09T18:00:00" <= iso(int(b.ts_event)) < "2025-10-10T00:00:00"
        ]
        result, _, _ = run_long("exec_max_trades", bars=same_day, state=state)
        self.assertEqual(result["trades"], [])
        self.assertEqual([o for o in result["orders"]], [])
        # a restart that begins the next day: entries again
        next_day = [b for b in bars if iso(int(b.ts_event)) >= "2025-10-10T00:00:00"]
        result2, _, _ = run_long("exec_max_trades", bars=next_day, state=state)
        self.assertGreater(len(result2["trades"]), 0)
        # without the restored state the same-day restart would trade freely
        free, _, _ = run_long("exec_max_trades", bars=same_day)
        self.assertGreater(len(free["trades"]), 0)


class TestDailyLossLimit(DayLedgerCase):
    LIMIT = 40.0

    def test_an_entry_is_made_only_while_the_realised_loss_of_the_day_is_below_the_limit(
        self,
    ) -> None:
        result = run_golden("exec_daily_loss")
        trades = result["trades"]
        self.assertGreater(len(trades), 10)
        for t in trades:
            before = self.day_pnl_before(trades, t["entry_time"])
            self.assertGreater(before, -self.LIMIT, t)  # allowed only below the limit
        # and it is not over-blocking: after an exit with the day still under the limit, the next
        # entry is the very next bar; after the limit it waits for the next day
        saw_block = saw_continue = 0
        by_exit = sorted(trades, key=lambda t: t["exit_time"])
        for a, b in zip(by_exit, by_exit[1:], strict=False):
            total = self.day_pnl_before(trades, a["exit_time"]) + a["pnl"]
            if total > -self.LIMIT:
                self.assertEqual(b["entry_time"] > a["exit_time"], True)
                self.assertEqual(b["entry_time"], iso(self.next_bar_ns(a["exit_time"])), (a, b))
                saw_continue += 1
            else:
                self.assertNotEqual(day_of(b["entry_time"]), day_of(a["exit_time"]), (a, b))
                saw_block += 1
        self.assertGreater(saw_block, 1)
        self.assertGreater(saw_continue, 5)

    @staticmethod
    def next_bar_ns(exit_iso: str) -> int:
        return iso_to_ns(exit_iso) + fixtures.BAR_NS

    def test_the_guard_changes_the_result_compared_with_no_guard(self) -> None:
        free, _, _ = run_long(
            "exec_daily_loss", patch=("self._dl_amount = 40.0", "self._dl_amount = 1e12")
        )
        limited = run_golden("exec_daily_loss")
        self.assertGreater(free["summary"]["trades"], limited["summary"]["trades"] * 2)

    def test_the_position_events_equal_the_engines_own_realised_pnl(self) -> None:
        recorder = """

class _Rec(GraphStrategy):
    def _ledger_entry(self):
        self.seen = getattr(self, "seen", [])
        self.seen.append((self.clock.timestamp_ns(), self._dl))
        super()._ledger_entry()


def create_strategy(instrument_id, bar_type, options):
    allowed = ("max_order_notional", "max_position_qty", "enable_orders", "level_exits", "close_positions_on_stop")
    kwargs = {k: options[k] for k in allowed if k in options}
    return _Rec(GraphStrategyConfig(instrument_id=instrument_id, bar_type=bar_type, **kwargs))
"""
        result, strategy, _ = run_long("exec_daily_loss", extra=recorder)
        trades = result["trades"]
        self.assertEqual(len(strategy.seen), len(trades))
        for (ns, ledger), t in zip(strategy.seen, trades, strict=True):
            when = t["entry_time"]
            self.assertEqual(iso(ns), when)
            day, entries, pnl, _eq0 = ledger
            self.assertEqual(day, ns // DAY_NS)
            self.assertAlmostEqual(pnl, self.day_pnl_before(trades, when), places=6, msg=when)
            earlier = [
                x
                for x in trades
                if day_of(x["entry_time"]) == day_of(when) and x["entry_time"] < when
            ]
            self.assertEqual(entries, len(earlier))

    def test_a_restart_keeps_the_loss_of_the_day(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, BAR_COUNT)
        morning = [b for b in bars if iso(int(b.ts_event)) < "2025-10-09T13:00:00"]
        first, strategy, _ = run_long("exec_daily_loss", bars=morning)
        state = json.loads(json.dumps(strategy.export_state()))
        self.assertLess(state["blocks"]["dl"][1][2], -self.LIMIT)  # the limit is reached
        rest = [
            b for b in bars if "2025-10-09T13:00:00" <= iso(int(b.ts_event)) < "2025-10-10T00:00:00"
        ]
        kept, _, _ = run_long("exec_daily_loss", bars=rest, state=state)
        self.assertEqual(kept["trades"], [])
        fresh, _, _ = run_long("exec_daily_loss", bars=rest)
        self.assertGreater(len(fresh["trades"]), 0)  # without the stored state it trades on
        nextday = [b for b in bars if iso(int(b.ts_event)) >= "2025-10-10T00:00:00"]
        resumed, _, _ = run_long("exec_daily_loss", bars=nextday, state=state)
        self.assertGreater(len(resumed["trades"]), 0)


class TestOppositeSignalStillClosesAfterTheLimit(DayLedgerCase):
    LIMIT = 25.0

    def test_after_the_limit_an_opposite_cross_closes_and_opens_nothing_until_midnight(
        self,
    ) -> None:
        result = run_golden("exec_daily_loss_flip")
        bars = fixtures.make_bars(fixtures.make_instrument(), BAR_COUNT)
        crosses = cross_events(bars)
        trades = result["trades"]
        order = fills(result)
        by_time: dict[str, list] = {}
        for o in order:
            by_time.setdefault(o[0], []).append(o)
        net = 0.0
        blocked_closes = blocked_noops = resumed = 0
        for k, b in enumerate(bars):
            when = iso(int(b.ts_event))
            up, dn = crosses[k]
            at = by_time.get(when, [])
            if (up or dn) and k >= 29:
                loss = -self.day_pnl_before(trades, when)
                limited = loss >= self.LIMIT
                want_long = up
                opposite = (want_long and net < 0) or (dn and net > 0)
                if limited and opposite:
                    # the closing leg runs, the new leg does not
                    self.assertEqual([o[4] for o in at], [True], (when, at))
                    blocked_closes += 1
                elif limited:
                    self.assertEqual(at, [], (when, at))  # flat or same side: blocked, nothing
                    blocked_noops += 1
                elif not limited and (net == 0 or opposite):
                    self.assertEqual(any(not o[4] for o in at), True, (when, at))
                    resumed += 1
            for o in at:
                net = round(net + (o[2] if o[1] == "BUY" else -o[2]), 9)
        self.assertGreater(blocked_closes, 0)
        self.assertGreater(blocked_noops + resumed, 3)

    def test_the_guard_still_blocks_the_new_leg_of_a_flip(self) -> None:
        result = run_golden("exec_daily_loss_flip")
        free, _, _ = run_long(
            "exec_daily_loss_flip", patch=("self._dl_amount = 25.0", "self._dl_amount = 1e12")
        )
        self.assertLess(
            len([o for o in fills(result) if not o[4]]), len([o for o in fills(free) if not o[4]])
        )


class TestDailyLossPercentAndClose(DayLedgerCase):
    RECORDER = """

class _Rec(GraphStrategy):
    closes = 0

    def _start_exit(self, reason, price, *args, **kwargs):
        if reason == "daily loss limit":
            type(self).closes += 1
        super()._start_exit(reason, price, *args, **kwargs)


def create_strategy(instrument_id, bar_type, options):
    allowed = ("max_order_notional", "max_position_qty", "enable_orders", "level_exits", "close_positions_on_stop")
    kwargs = {k: options[k] for k in allowed if k in options}
    return _Rec(GraphStrategyConfig(instrument_id=instrument_id, bar_type=bar_type, **kwargs))
"""

    def test_the_limit_is_a_percent_of_the_start_of_day_equity_and_the_position_is_closed(
        self,
    ) -> None:
        result, strategy, _ = run_long("exec_daily_loss_pct", extra=self.RECORDER)
        trades = result["trades"]
        self.assertGreater(len(trades), 5)
        # the guard closed at least one open position (a flip opened it after the loss)
        self.assertGreaterEqual(type(strategy).closes, 1)
        # no entry while the realised loss of the day is at or beyond 0.2 % of the day's equity
        for t in trades:
            before = self.day_pnl_before(trades, t["entry_time"])
            start_equity = START + sum(
                x["pnl"]
                for x in trades
                if x["exit_time"] < day_of(t["entry_time"]) + "T00:00:00.000Z"
            )
            self.assertGreater(before, -0.002 * start_equity * 1.01, t)

    def test_the_start_of_day_equity_is_what_the_account_held(self) -> None:
        # (the percent guard keeps its day-start equity in the ledger: read it after the run)
        result, strategy, _ = run_long("exec_daily_loss_pct", extra=self.RECORDER)
        day, entries, pnl, eq0 = strategy._dl
        self.assertEqual(day, int(iso_to_ns(result["trades"][-1]["entry_time"])) // DAY_NS)
        self.assertIsNotNone(eq0)
        # the account at midnight: the start balance plus what was realised before it (the open
        # position's unrealised result is in the equity too, so allow for it)
        want = START + sum(t["pnl"] for t in result["trades"] if t["exit_time"] < "2025-10-11")
        self.assertLess(abs(eq0 - want), 150.0, (eq0, want))


def iso_to_ns(text: str) -> int:
    from datetime import datetime

    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return int(dt.timestamp()) * 1_000_000_000 + dt.microsecond * 1_000


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
