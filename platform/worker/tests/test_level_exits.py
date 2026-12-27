"""
Patch 2.7 "Live exits", the BACKTEST side: a backtest has bars only, so the stop loss, take profit
and trailing exit of a compiled strategy rest in the simulated exchange as reduce-only STOP_MARKET /
MARKET_IF_TOUCHED orders at the level (`level_exits` option, set by the worker). The exchange's
open-high-low path triggers them: the exit fills AT THE LEVEL, or at the open when the bar gaps
through it.

* Hand-calculated fixtures: stop loss / take profit for longs and shorts (level, tick rounding, gap
  through the level at the open), the trailing exit (level, gap) and the same-bar conflict rule.
* Golden backtests compared order by order with `TrailOracle(rest=True)`, a plain-Python model of
  the rule that shares no code with the generated strategy: every arming trigger, tightening, ATR,
  stop loss + take profit + trail together, a partial exit.
* The mark-price path inside the engine: `MarkPriceUpdate` data reaches `on_mark_price`, the 1 s
  timer evaluates the latest price, the exit fires once.
* Order-notional caps (chunked level orders, never denied), dry run, flatten.
"""

from __future__ import annotations

import unittest
from decimal import Decimal
from typing import Any

from platform_worker import fixtures, runner
from platform_worker.results import iso
from platform_worker.sandbox import load_strategy_module

from .test_golden_backtests import BAR_COUNT, GOLDEN, run_golden
from .test_trailing_exit import (
    RECORDER,
    GoldenCase,
    actual_orders,
    hand_bars,
    orders_of,
    run_fixture,
)

LEVEL = {"level_exits": True}

# ---- stop loss / take profit (long: buy when flat, SL 1 %, TP 2 %) -------------------------------

LONG_ROWS = [
    (100.0, 100.4, 99.8, 100.0),  # 0 buy at 100.0   -> SL 99.00, TP 102.00
    (100.0, 100.8, 99.6, 100.5),  # 1 quiet
    (100.5, 101.0, 98.8, 99.2),  # 2 low 98.8 <= 99.0: stop loss fills AT 99.0 (not the close 99.2)
    (99.2, 99.5, 99.0, 99.4),  # 3 flat: buy at 99.4 -> SL 98.406 -> 98.5, TP 101.388 -> 101.4
    (99.4, 102.0, 99.0, 101.0),  # 4 high 102.0 >= 101.4: take profit fills AT 101.4 (grid: up)
    (101.0, 101.2, 100.8, 101.0),  # 5 buy at 101.0 -> SL 99.99 -> 100.0, TP 103.02 -> 103.1
    (99.5, 99.9, 99.2, 99.6),  # 6 GAP: opens at 99.5 below the stop 100.0: fills at the OPEN
    (99.6, 99.8, 99.5, 99.7),  # 7 buy at 99.7 -> SL 98.703 -> 98.8, TP 101.694 -> 101.7
    (103.0, 103.5, 102.9, 103.2),  # 8 GAP up: opens at 103.0 above the target: fills at the OPEN
    (103.2, 103.4, 103.0, 103.3),  # 9 buy at 103.3 -> SL 102.267 -> 102.3, TP 105.366 -> 105.4
    (103.3, 103.4, 102.3, 102.5),  # 10 low 102.3 == the stop: touching counts
    (102.5, 102.6, 102.4, 102.5),  # 11 buy at 102.5
]
LONG_ORDERS = [
    ("BUY", 1.0, 100.0, False),
    ("SELL", 1.0, 99.0, True),  # stop loss at the level
    ("BUY", 1.0, 99.4, False),
    ("SELL", 1.0, 101.4, True),  # take profit at the level
    ("BUY", 1.0, 101.0, False),
    ("SELL", 1.0, 99.5, True),  # stop loss, gap at the open
    ("BUY", 1.0, 99.7, False),
    ("SELL", 1.0, 103.0, True),  # take profit, gap at the open
    ("BUY", 1.0, 103.3, False),
    ("SELL", 1.0, 102.3, True),  # stop loss touched exactly
    ("BUY", 1.0, 102.5, False),
]

# a short: sell when flat. SL = entry + 1 %, TP = entry - 2 %; a short rounds its levels DOWN
SHORT_ROWS = [
    (100.0, 100.4, 99.8, 100.0),  # 0 sell at 100.0  -> SL 101.00, TP 98.00
    (100.0, 100.5, 99.6, 99.9),  # 1 quiet
    (99.9, 101.3, 99.7, 100.6),  # 2 high 101.3 >= 101.0: stop loss fills AT 101.0
    (100.6, 100.8, 100.2, 100.4),  # 3 sell at 100.4 -> SL 101.404 -> 101.4, TP 98.392 -> 98.3
    (100.4, 100.5, 98.0, 99.0),  # 4 low 98.0 <= 98.3: take profit fills AT 98.3 (grid: down)
    (99.0, 99.2, 98.8, 99.0),  # 5 sell at 99.0 -> SL 99.99 -> 99.9, TP 97.02 -> 97.0
    (100.5, 100.8, 100.3, 100.4),  # 6 GAP up: opens at 100.5 above the stop 99.9: fills at the OPEN
    (100.4, 100.6, 100.3, 100.5),  # 7 sell at 100.5 -> SL 101.505 -> 101.5, TP 98.49 -> 98.4
    (97.0, 97.5, 96.8, 97.2),  # 8 GAP down: opens at 97.0 below the target 98.4: fills at the OPEN
    (97.2, 97.4, 97.0, 97.1),  # 9 sell at 97.1
]
SHORT_ORDERS = [
    ("SELL", 1.0, 100.0, False),
    ("BUY", 1.0, 101.0, True),
    ("SELL", 1.0, 100.4, False),
    ("BUY", 1.0, 98.3, True),
    ("SELL", 1.0, 99.0, False),
    ("BUY", 1.0, 100.5, True),
    ("SELL", 1.0, 100.5, False),
    ("BUY", 1.0, 97.0, True),
    ("SELL", 1.0, 97.1, False),
]

# same-bar conflicts. The exchange visits the open, then the high, then the low (bar_adaptive off):
# a long's take profit (above) is reached before its stop (below); a short meets its stop first.
CONFLICT_ROWS = [
    (100.0, 100.4, 99.8, 100.0),  # buy at 100.0 -> SL 99.0, TP 102.0
    (100.0, 103.0, 98.0, 100.0),  # touches both
    (100.0, 100.2, 99.9, 100.0),
]


def actual_fills(result: dict) -> list[tuple]:
    """
    (time, side, qty, price, reduce-only) of every filled order, by fill time (a level order is
    listed when it filled, not when it was placed).
    """
    return actual_orders(result)


def fills_of(result: dict) -> list[tuple]:
    return orders_of(result)  # side, qty, price, reduce


def level_run(name: str, rows: list) -> tuple[dict, Any]:
    # a plain graph runs without the recorder (it records trailing-exit state)
    extra = RECORDER if name.startswith("trail_") else ""
    return run_fixture(name, rows, extra=extra, options=LEVEL)


class TestStopLossAndTakeProfitAtTheLevel(unittest.TestCase):
    def test_a_long_exits_at_the_level_and_at_the_open_on_a_gap(self) -> None:
        result, _ = level_run("lvl_long", LONG_ROWS)
        self.assertEqual(result["status"], "completed", result.get("error"))
        got = fills_of(result)
        self.assertEqual(got[: len(LONG_ORDERS) - 1], LONG_ORDERS[:-1])
        self.assertEqual(got[len(LONG_ORDERS) - 1][0], "BUY")  # entered on the last bar

    def test_a_short_exits_at_the_level_and_at_the_open_on_a_gap(self) -> None:
        result, _ = level_run("lvl_short", SHORT_ROWS)
        self.assertEqual(result["status"], "completed", result.get("error"))
        self.assertEqual(fills_of(result)[: len(SHORT_ORDERS) - 1], SHORT_ORDERS[:-1])

    def test_the_old_bar_close_rule_is_what_the_option_off_gives(self) -> None:
        # without the level orders (the live fallback / Patch 2.3): market exits at the bar close
        result, _ = run_fixture("lvl_long", LONG_ROWS, extra="")
        exits = [o for o in fills_of(result) if o[3]]
        self.assertEqual([o[2] for o in exits[:3]], [99.2, 101.0, 99.6])

    def test_an_exit_bar_takes_no_other_action(self) -> None:
        # bar 2 stops the long out and its close would buy again (flat): the entry waits for bar 3
        result, _ = level_run("lvl_long", LONG_ROWS)
        times = [(o["time"], o["side"]) for o in sorted(result["orders"], key=lambda o: o["id"])]
        bar2 = hand_bars(fixtures.make_instrument(), LONG_ROWS)[2]
        stamp = bar2.ts_event
        self.assertNotIn((iso(int(stamp)), "BUY"), times)

    def test_the_same_bar_conflict_follows_the_exchange_path(self) -> None:
        result, _ = level_run("lvl_long", CONFLICT_ROWS)
        exits = [o for o in fills_of(result) if o[3]]
        self.assertEqual(exits[0], ("SELL", 1.0, 102.0, True))  # the high comes first (long)
        result, _ = level_run(
            "lvl_short", [(100.0, 100.4, 99.8, 100.0), (100.0, 102.0, 97.0, 100.0)]
        )
        exits = [o for o in fills_of(result) if o[3]]
        self.assertEqual(exits[0], ("BUY", 1.0, 101.0, True))  # a short meets its stop first

    def test_the_level_orders_show_in_the_order_list_and_the_unused_one_is_cancelled(self) -> None:
        result, _ = level_run("lvl_long", LONG_ROWS)
        kinds: dict[str, set[str]] = {}
        for o in result["orders"]:
            kinds.setdefault(o["type"], set()).add(o["status"])
        self.assertEqual(kinds["STOP_MARKET"], {"FILLED", "CANCELED"})
        self.assertEqual(kinds["MARKET_IF_TOUCHED"], {"FILLED", "CANCELED"})
        self.assertNotIn("DENIED", {s for v in kinds.values() for s in v})
        self.assertNotIn("REJECTED", {s for v in kinds.values() for s in v})


# ---- the trailing exit (arm at +2 % on the close, trail 3 %) -------------------------------------

TRAIL_ROWS = [
    (100.0, 100.5, 99.5, 100.0),  # 0 buy at 100.0
    (100.0, 101.0, 99.8, 101.0),  # 1 +1 %: not armed
    (101.0, 103.0, 100.5, 102.5),  # 2 armed on the close: level 99.425 -> rests at 99.5
    (102.5, 104.0, 101.0, 103.5),  # 3 best 104.0 -> level 100.88 -> rests at 100.9
    (103.5, 105.0, 102.5, 104.5),  # 4 best 105.0 -> 101.85 -> 101.9
    (104.5, 104.8, 103.0, 103.2),  # 5 no new high
    (103.2, 103.5, 101.0, 101.2),  # 6 low 101.0 <= 101.9: the trail fills AT 101.9 (not the close)
    (101.2, 101.6, 100.8, 101.0),  # 7 buy at 101.0
    (101.0, 101.5, 100.6, 101.2),  # 8 +0.2 %
    (101.2, 104.5, 101.0, 104.2),  # 9 armed (+3.2 %): level 101.074 -> 101.1
    (104.2, 106.0, 103.9, 105.0),  # 10 best 106.0 -> 102.82 -> 102.9
    (105.0, 105.5, 104.0, 104.4),  # 11
    (104.4, 104.6, 102.0, 102.5),  # 12 low 102.0 <= 102.9: fills AT 102.9
    (102.5, 102.8, 102.2, 102.6),  # 13 buy at 102.6
]
TRAIL_ORDERS = [
    ("BUY", 1.0, 100.0, False),
    ("SELL", 1.0, 101.9, True),
    ("BUY", 1.0, 101.0, False),
    ("SELL", 1.0, 102.9, True),
]
GAP_TRAIL_ROWS = [
    (100.0, 100.5, 99.5, 100.0),  # 0 buy at 100.0
    (100.0, 101.0, 99.8, 101.0),
    (101.0, 103.0, 100.5, 102.5),  # 2 armed
    (102.5, 104.0, 101.0, 103.5),  # 3 best 104.0: level 100.88 rests at 100.9
    (99.0, 99.8, 98.5, 99.5),  # 4 GAP: opens at 99.0 below the trail: fills at the OPEN, not 100.9
    (99.5, 99.9, 99.3, 99.6),  # 5 buy at 99.6
]


class TestTrailingExitAtTheLevel(unittest.TestCase):
    def test_the_trail_fills_at_its_level(self) -> None:
        result, strategy = level_run("trail_fix_long", TRAIL_ROWS)
        self.assertEqual(result["status"], "completed", result.get("error"))
        self.assertEqual(fills_of(result)[: len(TRAIL_ORDERS)], TRAIL_ORDERS)
        # the level series (what rests for the next bar) is the Patch 2.3 series
        self.assertEqual([s[0] for s in strategy.series][:7], [False, False] + [True] * 4 + [False])
        self.assertAlmostEqual(strategy.series[4][2], 101.85)

    def test_a_gap_through_the_trail_fills_at_the_open(self) -> None:
        result, _ = level_run("trail_fix_long", GAP_TRAIL_ROWS)
        self.assertEqual(
            fills_of(result)[:3],
            [("BUY", 1.0, 100.0, False), ("SELL", 1.0, 99.0, True), ("BUY", 1.0, 99.6, False)],
        )

    def test_a_trail_level_that_moves_is_modified_not_re_submitted(self) -> None:
        result, _ = level_run("trail_fix_long", TRAIL_ROWS)
        stops = [o for o in result["orders"] if o["type"] == "STOP_MARKET"]
        # one order per position: moved with each new level, filled once
        self.assertEqual(len(stops), 2, [(o["status"], o["time"]) for o in stops])
        self.assertEqual([o["status"] for o in stops], ["FILLED", "FILLED"])

    def test_the_ratchet_corner_falls_back_to_the_bar_close(self) -> None:
        # bar 3 makes a high of 108 (level 104.76) and closes at 103.0 under it; the low 104.0 is
        # above the level that rested during the bar (99.5), so the exchange did not fill; the bar
        # close check (the Patch 2.3 rule on the new level) exits at the close
        rows = [
            (100.0, 100.5, 99.5, 100.0),
            (100.0, 101.0, 99.8, 101.0),
            (101.0, 103.0, 100.5, 102.5),
            (102.5, 108.0, 102.0, 103.0),
            (103.0, 103.2, 102.9, 103.0),
        ]
        result, _ = level_run("trail_fix_long", rows)
        # bar 3: best 108 -> level 104.76 -> low 102.0 <= 104.76 -> a market exit at the close 103.0
        self.assertEqual(
            fills_of(result)[:2], [("BUY", 1.0, 100.0, False), ("SELL", 1.0, 103.0, True)]
        )


# ---- golden backtests against the independent oracle ---------------------------------------------


class TestLevelGoldens(GoldenCase):
    def run_level(self, name: str, oracle_run: dict, *, minimum: int = 8, **kw: Any) -> dict:
        result = run_golden(name, options=dict(LEVEL), **kw)
        self.assertEqual(result["status"], "completed", result.get("error"))
        want = [(t, s, q, round(p, 2), r) for t, s, q, p, r in oracle_run["orders"]]
        self.assertGreaterEqual(len(want), minimum)
        self.assertEqual(actual_fills(result), want)
        return result

    def test_profit_trigger_longs_and_shorts_with_rearming(self) -> None:
        run = self.oracle.run(
            buy=self.up, sell=self.dn, mode="flip", qty="0.01", warm=20, rest=True,
            trail={"arm": "profit", "arm_pct": 0.25, "dist": "percent", "value": 0.15},
        )  # fmt: skip
        result = self.run_level("trail_profit", run, minimum=40)
        reasons = self.reasons(run)
        self.assertGreater(reasons["trailing stop"], 8, reasons)
        # every trail exit filled at the (grid) level, never at a bar close
        closes = {round(c, 2) for (_t, _o, _h, _l, c) in self.oracle.bars}
        level_fills = [f for f in actual_fills(result) if f[4] and f[3] not in closes]
        self.assertGreater(len(level_fills), 8)

    def test_price_level_trigger_from_a_variable_longs(self) -> None:
        run = self.oracle.run(
            buy=self.up, sell=self.dn, mode="long", qty="0.01", warm=20, rest=True,
            trail={"arm": "level", "arm_level": lambda e: e * 1.002, "dist": "absolute",
                   "value": 90.0},
        )  # fmt: skip
        self.run_level("trail_level", run, minimum=8)
        self.assertGreater(self.reasons(run)["trailing stop"], 3)

    def test_condition_trigger_shorts(self) -> None:
        signal = [((o - c) / o * 100 > 0.08) for (_ts, o, _h, _l, c) in self.oracle.bars]
        run = self.oracle.run(
            buy=self.up, sell=self.dn, mode="short", qty="0.01", warm=20, rest=True,
            trail={"arm": "signal", "signal": signal, "dist": "percent", "value": 0.2},
        )  # fmt: skip
        self.run_level("trail_condition", run, minimum=8)
        self.assertGreater(self.reasons(run)["trailing stop"], 3)

    def test_tightening(self) -> None:
        trail = {"arm": "profit", "arm_pct": 0.2, "dist": "percent", "value": 0.3,
                 "tiers": [(0.5, 0.2), (1.0, 0.1)]}  # fmt: skip
        run = self.oracle.run(
            buy=self.up, sell=self.dn, mode="flip", qty="0.01", warm=20, rest=True, trail=trail
        )
        self.run_level("trail_tighten", run, minimum=20)

    def test_profit_steps_distance(self) -> None:
        # Patch 2.3b: the resting level is recomputed at each bar close with the scheduled distance
        run = self.oracle.run(
            buy=self.up, sell=self.dn, mode="flip", qty="0.01", warm=20, rest=True,
            trail={"arm": "profit", "arm_pct": 0.1, "dist": "profit_steps", "value": 0.05,
                   "steps": (0.05, 0.05, 0.03, 0.05, 0.01, 0.6)},
        )  # fmt: skip
        result = self.run_level("trail_profit_steps", run, minimum=20)
        reasons = self.reasons(run)
        self.assertGreater(reasons["trailing stop"], 3, reasons)
        closes = {round(c, 2) for (_t, _o, _h, _l, c) in self.oracle.bars}
        level_fills = [f for f in actual_fills(result) if f[4] and f[3] not in closes]
        self.assertGreater(len(level_fills), 2)  # filled at the resting level, not a bar close

    def test_atr_distance(self) -> None:
        atr = self.oracle.atr(14)
        run = self.oracle.run(
            buy=self.up, sell=self.dn, mode="flip", qty="0.01", warm=20, rest=True,
            trail={"arm": "profit", "arm_pct": 0.2, "dist": "atr", "value": 2.0, "atr": atr},
        )  # fmt: skip
        self.run_level("trail_atr", run, minimum=20)

    def test_fixed_stop_loss_and_take_profit_next_to_the_trail(self) -> None:
        run = self.oracle.run(
            buy=self.up, sell=self.dn, mode="flip", qty="0.01", warm=20, sl=0.12, tp=0.6, rest=True,
            trail={"arm": "profit", "arm_pct": 0.1, "dist": "percent", "value": 0.2},
        )  # fmt: skip
        self.run_level("trail_with_stops", run, minimum=20)
        reasons = self.reasons(run)
        self.assertGreater(reasons.get("take profit", 0), 3, reasons)
        self.assertGreater(reasons.get("stop loss", 0), 0, reasons)

    def test_partial_exit_closes_a_share_once_per_position(self) -> None:
        run = self.oracle.run(
            buy=self.up, sell=self.dn, mode="flip", qty="0.03", warm=20, sl=0.4, rest=True,
            trail={"arm": "profit", "arm_pct": 0.2, "dist": "percent", "value": 0.15,
                   "exit_pct": 40.0},
        )  # fmt: skip
        result = self.run_level("trail_partial", run, minimum=10)
        partials = [f for f in actual_fills(result) if f[4] and f[2] == 0.012]
        self.assertGreater(len(partials), 5)

    def test_goldens_are_deterministic(self) -> None:
        for name in ("trail_profit", "trail_with_stops"):
            a, b = run_golden(name), run_golden(name)
            self.assertEqual(actual_fills(a), actual_fills(b))
            self.assertEqual(a["equity"], b["equity"])

    def test_the_level_and_bar_close_rules_differ_on_the_same_graph(self) -> None:
        level = run_golden("trail_with_stops", options=dict(LEVEL))
        bar = run_golden("trail_with_stops", options={"level_exits": False})
        self.assertNotEqual(actual_fills(level), actual_fills(bar))
        self.assertGreater(len(level["trades"]), 10)


# ---- the mark price inside the engine -------------------------------------------------------------


def mark_updates(instrument: Any, start_ns: int, stop_ns: int, price_at: Any, step_ns: int) -> list:
    from nautilus_trader.model import MarkPriceUpdate, Price

    out = []
    t = start_ns
    while t < stop_ns:
        out.append(MarkPriceUpdate(instrument.id, Price(price_at(t), 2), t, t))
        t += step_ns
    return out


class TestMarkPriceInTheEngine(unittest.TestCase):
    """
    The strategy of a live node (`level_exits` off) subscribes to the mark price: MarkPriceUpdate data
    reaches `on_mark_price`, a 1-second timer evaluates the latest price and the exit fires once, in
    the middle of a bar. (The fill price is the engine's: bars only; a live node fills at the quote.)
    """

    def run_marks(self, price_at: Any, name: str = "trail_fix_stops_a", rows: int = 8):
        instrument = fixtures.make_instrument()
        quiet = [(100.0, 100.2, 99.8, 100.0)] * rows
        bars = hand_bars(instrument, quiet)
        marks = mark_updates(
            instrument,
            fixtures.T0_NS + 2 * fixtures.BAR_NS,
            fixtures.T0_NS + (rows + 1) * fixtures.BAR_NS,
            price_at,
            500_000_000,
        )
        code = (GOLDEN / f"{name}.py").read_text() + RECORDER
        module = load_strategy_module(code)
        job = {
            "job_id": "mark",
            "instrument_id": str(instrument.id),
            "bar_type": str(bars[0].bar_type),
            "starting_balance": 10000,
            "options": {},
        }
        import time

        engine = runner.build_engine(instrument, bars, job)
        engine.add_data(marks)
        try:
            strategy = module.create_strategy(str(instrument.id), job["bar_type"], {})
            engine.add_strategy(strategy)
            engine.run()
            result = runner.collect_result(engine, instrument, bars, job, time.time(), strategy)
        finally:
            engine.dispose()
        return result, strategy

    def test_a_mark_price_through_the_stop_exits_between_bar_closes_and_only_once(self) -> None:
        drop_at = fixtures.T0_NS + 3 * fixtures.BAR_NS + 20_000_000_000  # 20 s into bar 4

        def price_at(t: int) -> float:
            # a long (entered at 100.0) has its stop at 98.0: three seconds below it, then back
            return 97.0 if drop_at <= t < drop_at + 3_000_000_000 else 100.0

        result, strategy = self.run_marks(price_at)
        self.assertTrue(strategy._mark_exits)
        exits = [c for c in strategy.calls if "stop loss" in c[1]]
        self.assertEqual(len(exits), 1, strategy.calls)
        self.assertEqual(exits[0][1], "stop loss (mark 1 s)")
        # the SELL happened 20 s after a bar boundary, i.e. not on a bar close
        sells = [o for o in result["orders"] if o["side"] == "SELL" and o["status"] == "FILLED"]
        self.assertTrue(sells)
        first = sells[0]["time"]
        self.assertTrue(first.endswith(":20.000Z") or first.endswith(":21.000Z"), first)

    def test_no_mark_prices_means_the_bar_close_check_runs(self) -> None:
        instrument = fixtures.make_instrument()
        rows = [
            (100.0, 100.2, 99.8, 100.0),
            (100.0, 100.2, 99.8, 100.0),
            (100.0, 100.5, 97.0, 98.5),
        ]
        bars = hand_bars(instrument, rows)
        module = load_strategy_module((GOLDEN / "lvl_long.py").read_text() + PLAIN_RECORDER)
        job = {
            "job_id": "nomark",
            "instrument_id": str(instrument.id),
            "bar_type": str(bars[0].bar_type),
            "starting_balance": 10000,
            "options": {},
        }
        engine = runner.build_engine(instrument, bars, job)
        try:
            strategy = module.create_strategy(str(instrument.id), job["bar_type"], {})
            engine.add_strategy(strategy)
            engine.run()
        finally:
            engine.dispose()
        self.assertEqual([c[1] for c in strategy.calls], ["stop loss"])  # bar rule, no "(mark"


PLAIN_RECORDER = """

class _Rec(GraphStrategy):
    def __init__(self, config):
        super().__init__(config)
        self.calls = []

    def _start_exit(self, reason, price):
        self.calls.append((self._bar_count - 1, reason))
        super()._start_exit(reason, price)


def create_strategy(instrument_id, bar_type, options):
    allowed = ("max_order_notional", "enable_orders", "close_positions_on_stop", "level_exits")
    kwargs = {k: options[k] for k in allowed if k in options}
    return _Rec(GraphStrategyConfig(instrument_id=instrument_id, bar_type=bar_type, **kwargs))
"""


# ---- caps, dry run, flatten ----------------------------------------------------------------------


class TestLevelOrdersAndLimits(unittest.TestCase):
    def test_order_notional_cap_chunks_the_level_orders_and_nothing_is_denied(self) -> None:
        result = run_golden("capped_exits", options={"max_order_notional": 2000, **LEVEL})
        self.assertEqual([o for o in result["orders"] if o["status"] == "DENIED"], [])
        self.assertIsNone(result["summary"]["open_position"])
        self.assertGreater(result["summary"]["trades"], 3)
        for o in result["orders"]:
            if o["reduce_only"] and o["avg_price"]:
                self.assertLessEqual(o["qty"] * o["avg_price"], 2000 + 1e-6, o)
        types = {o["type"] for o in result["orders"]}
        self.assertTrue({"STOP_MARKET", "MARKET_IF_TOUCHED"} <= types)

    def test_a_much_smaller_cap_never_leaves_a_position_behind(self) -> None:
        result = run_golden("capped_exits", options={"max_order_notional": 300, **LEVEL})
        self.assertEqual([o for o in result["orders"] if o["status"] == "DENIED"], [])
        self.assertIsNone(result["summary"]["open_position"])

    def test_a_dry_run_places_no_level_orders(self) -> None:
        result = run_golden("trail_with_stops", options={"enable_orders": False, **LEVEL})
        self.assertEqual(result["orders"], [])

    def test_level_exits_are_off_unless_the_worker_asks(self) -> None:
        instrument = fixtures.make_instrument()
        bars = hand_bars(instrument, LONG_ROWS)
        module = load_strategy_module((GOLDEN / "lvl_long.py").read_text())
        strategy = module.create_strategy(str(instrument.id), str(bars[0].bar_type), {})
        self.assertFalse(strategy._level_exits)
        self.assertTrue(strategy._mark_exits)  # a LINEAR contract reads the mark price
        on = module.create_strategy(str(instrument.id), str(bars[0].bar_type), LEVEL)
        self.assertTrue(on._level_exits)
        self.assertFalse(on._mark_exits)

    def test_a_compiled_job_gets_level_exits_by_default(self) -> None:
        job = {
            "job_id": "default",
            "code": (GOLDEN / "lvl_long.py").read_text(),
            "code_origin": "compiled",
            "instrument_id": "BTCUSDT-LINEAR.BYBIT",
            "bar_type": "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
            "starting_balance": 10000,
            "options": {},
        }
        instrument = fixtures.make_instrument()
        bars = hand_bars(instrument, LONG_ROWS)
        result = runner.execute(job, lambda p, f: None, instrument=instrument, bars=bars)
        self.assertEqual(result["status"], "completed", result.get("error"))
        self.assertIn("STOP_MARKET", {o["type"] for o in result["orders"]})
        self.assertEqual(
            [o for o in fills_of(result) if o[3]][0], ("SELL", 1.0, 99.0, True)
        )  # at the level


if __name__ == "__main__":
    unittest.main()
    _ = (Decimal, BAR_COUNT)
