"""
Patch D4: leverage sizes positions. "% of equity" is % of equity x leverage; fixed quantities are
unchanged; Max position / Max order notional still cap the size; the result reports the engine's
margin figures.

The modules are the compiled goldens with their position size / caps edited as text, run through the
real BacktestEngine on deterministic fixture bars.
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from typing import Any

from platform_worker import fixtures, results, runner
from platform_worker.sandbox import load_strategy_module

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
BARS = 2500


def percent_code(percent: float, *, max_position: str = "None") -> str:
    """
    The ema_cross golden with a percent-of-equity size and the graph's own max position replaced.
    """
    code = (GOLDEN / "ema_cross.py").read_text()
    code = code.replace("SIZE_0 = ('fixed_qty', 0.01)", f"SIZE_0 = ('percent_equity', {percent})")
    code = code.replace("GRAPH_MAX_POSITION = 0.02", f"GRAPH_MAX_POSITION = {max_position}")
    assert "percent_equity" in code and f"GRAPH_MAX_POSITION = {max_position}" in code
    return code


def v6_equivalent(code: str) -> str:
    """
    The same module with the pre-D4 sizing arithmetic (no leverage factor).
    """
    old = code.replace(
        "equity * value / 100.0 * self._leverage / price", "equity * value / 100.0 / price"
    )
    assert old != code
    return old


def job_for(code: str, instrument: Any, bars: list[Any], **extra: Any) -> dict[str, Any]:
    return {
        "job_id": "lev",
        "code_origin": "compiled",
        "code": code,
        "instrument_id": str(instrument.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": 10000,
        "options": {},
        **extra,
    }


def run(code: str, **extra: Any) -> dict[str, Any]:
    instrument = fixtures.make_instrument()
    bars = fixtures.make_bars(instrument, BARS)
    return runner.execute(
        job_for(code, instrument, bars, **extra),
        lambda phase, frac: None,
        instrument=instrument,
        bars=bars,
    )


def trades_of(result: dict[str, Any]) -> list[tuple]:
    return [
        (
            t["side"],
            t["qty"],
            t["entry_time"],
            t["entry_price"],
            t["exit_time"],
            t["exit_price"],
            t["pnl"],
        )
        for t in result["trades"]
    ]


def entry_qtys(result: dict[str, Any]) -> list[float]:
    return [o["qty"] for o in result["orders"] if not o["reduce_only"]]


class TestLeverageSizing(unittest.TestCase):
    def test_one_x_is_identical_to_the_pre_d4_arithmetic(self) -> None:
        code = percent_code(20.0)
        new = run(code, leverage=1)
        old = run(v6_equivalent(code), leverage=1)
        self.assertGreater(len(new["trades"]), 3)
        self.assertEqual(trades_of(new), trades_of(old))
        self.assertEqual(new["summary"], old["summary"])
        self.assertEqual(new["orders"], old["orders"])
        # an absent leverage is 1x as well
        self.assertEqual(trades_of(run(code)), trades_of(new))

    def test_ten_x_gives_ten_times_the_quantity(self) -> None:
        code = percent_code(20.0)
        one, ten = run(code, leverage=1), run(code, leverage=10)
        q1, q10 = entry_qtys(one)[0], entry_qtys(ten)[0]
        self.assertAlmostEqual(q10 / q1, 10.0, delta=0.25)  # the lot (0.001) rounds both
        self.assertGreater(q10, 9 * q1)

    def test_ten_x_is_still_capped_by_max_position(self) -> None:
        capped = percent_code(20.0, max_position="0.05")
        ten = run(capped, leverage=10)
        self.assertGreater(len(ten["trades"]), 3)
        self.assertTrue(all(q <= 0.05 + 1e-12 for q in entry_qtys(ten)))
        self.assertAlmostEqual(entry_qtys(ten)[0], 0.05)
        via_option = run(percent_code(20.0), leverage=10, options={"max_position_qty": 0.05})
        self.assertAlmostEqual(entry_qtys(via_option)[0], 0.05)

    def test_ten_x_is_still_capped_by_max_order_notional(self) -> None:
        ten = run(percent_code(20.0), leverage=10, options={"max_order_notional": 1000})
        first = ten["orders"][0]
        self.assertLessEqual(first["qty"] * first["avg_price"], 1000.0)
        self.assertGreater(len(ten["trades"]), 3)
        free = run(percent_code(20.0), leverage=10)
        self.assertGreater(entry_qtys(free)[0] * free["orders"][0]["avg_price"], 1000.0)

    def test_fixed_qty_is_unaffected_by_leverage(self) -> None:
        code = (GOLDEN / "ema_cross.py").read_text()
        one, ten = run(code, leverage=1), run(code, leverage=10)
        self.assertEqual(trades_of(one), trades_of(ten))
        self.assertEqual(one["summary"], ten["summary"])

    def test_backtest_and_paper_style_sizing_are_identical(self) -> None:
        # Backtest: the job's leverage. Paper/live: the same `sizing_leverage` strategy option set by
        # the node (deployment.strategy_options). Same generated code, same config key, same size.
        code = percent_code(20.0)
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, BARS)
        backtest = run(code, leverage=7)
        engine = runner.build_engine(instrument, bars, job_for(code, instrument, bars, leverage=7))
        module = load_strategy_module(code)
        strategy = module.create_strategy(
            str(instrument.id),
            str(bars[0].bar_type),
            {"close_positions_on_stop": True, "sizing_leverage": 7.0},  # what the node passes
        )
        engine.add_strategy(strategy)
        engine.run()
        paper = runner.collect_result(
            engine, instrument, bars, job_for(code, instrument, bars, leverage=7), 0.0, strategy
        )
        engine.dispose()
        self.assertEqual(trades_of(backtest), trades_of(paper))
        self.assertEqual(entry_qtys(backtest), entry_qtys(paper))

    def test_out_of_range_leverage_option_falls_back_to_one(self) -> None:
        module = load_strategy_module(percent_code(20.0))
        for bad in (0, 0.5, -3, 100.01, float("nan")):
            strategy = module.create_strategy(
                "BTCUSDT-LINEAR.BYBIT",
                "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
                {"sizing_leverage": bad},
            )
            self.assertEqual(strategy._leverage, 1.0, bad)

    def test_custom_code_gets_no_sizing_leverage_and_says_so(self) -> None:
        code = percent_code(20.0)
        custom = run(code, leverage=10, code_origin="custom")
        self.assertFalse(custom["margin"]["sizing_applied"])
        one = run(code, leverage=1)
        self.assertEqual(entry_qtys(custom)[0], entry_qtys(one)[0])
        self.assertTrue(run(code, leverage=10)["margin"]["sizing_applied"])

    def test_pre_v7_modules_report_that_sizing_was_not_scaled(self) -> None:
        old = v6_equivalent(percent_code(20.0))
        old = old.replace(
            "        self._leverage = leverage if 1.0 <= leverage <= 100.0 else 1.0" + chr(10), ""
        )
        self.assertNotIn("self._leverage = ", old)
        stale = run(old, leverage=5)
        self.assertFalse(stale["margin"]["sizing_applied"])
        self.assertEqual(stale["margin"]["leverage"], 5.0)
        self.assertTrue(run(percent_code(20.0), leverage=5)["margin"]["sizing_applied"])


class TestMarginStats(unittest.TestCase):
    def engine_run(
        self, code: str, balance: float = 10000, leverage: float = 1
    ) -> tuple[Any, dict]:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, BARS)
        job = job_for(code, instrument, bars, leverage=leverage, starting_balance=balance)
        engine = runner.build_engine(instrument, bars, job)
        module = load_strategy_module(code)
        strategy = module.create_strategy(
            job["instrument_id"],
            job["bar_type"],
            {"close_positions_on_stop": True, "sizing_leverage": float(leverage)},
        )
        engine.add_strategy(strategy)
        engine.run()
        result = runner.collect_result(engine, instrument, bars, job, 0.0, strategy)
        return engine, result

    def test_figures_equal_the_engines_account_report(self) -> None:
        engine, result = self.engine_run(percent_code(20.0), leverage=5)
        venue = fixtures.make_instrument().id.venue
        account = engine.generate_account_report(venue)
        margin = result["margin"]
        self.assertEqual(margin["leverage"], 5.0)
        self.assertAlmostEqual(
            margin["peak_margin_used"], float(account["locked"].astype(float).max())
        )
        self.assertAlmostEqual(
            margin["lowest_free_balance"], float(account["free"].astype(float).min())
        )
        self.assertGreater(margin["peak_margin_used"], 0.0)
        self.assertLess(margin["lowest_free_balance"], 10000.0)
        self.assertEqual(margin["margin_denied_orders"], 0)
        self.assertAlmostEqual(
            margin["peak_margin_pct_of_start"], margin["peak_margin_used"] / 10000 * 100
        )
        engine.dispose()

    def test_margin_denied_orders_are_counted_from_the_engine(self) -> None:
        code = (GOLDEN / "ema_cross.py").read_text()
        code = code.replace("('fixed_qty', 0.01)", "('fixed_qty', 1000.0)")
        code = code.replace("GRAPH_MAX_POSITION = 0.02", "GRAPH_MAX_POSITION = None")
        engine, result = self.engine_run(code)
        denied = [o for o in engine.cache.orders() if "DENIED" in str(o.status)]
        self.assertGreater(len(denied), 5)
        self.assertEqual(result["margin"]["margin_denied_orders"], len(denied))
        self.assertEqual(result["margin"]["denied_orders"], len(denied))
        self.assertEqual(result["summary"]["trades"], 0)
        self.assertEqual(result["margin"]["peak_margin_used"], 0.0)
        self.assertEqual(result["margin"]["lowest_free_balance"], 10000.0)
        engine.dispose()

    def test_unit_margin_stats_classify_denials(self) -> None:
        stats = results.margin_stats(
            [(0.0, 100.0), (30.0, 70.0), (10.0, 90.0)],
            [
                "INITIAL_MARGIN_EXCEEDS_FREE_BALANCE: free=1 USDT, margin=2 USDT",
                "NOTIONAL_EXCEEDS_FREE_BALANCE",
                "EXCEEDS_MAX_NOTIONAL: 5 > 3",
                "CUMULATIVE_INITIAL_MARGIN_EXCEEDS_FREE_BALANCE: x",
                "INITIAL_MARGIN_CALCULATION_FAILED: x",
                "SUBMIT_FAILED: margin free_balance text",
            ],
            3,
            100,
        )
        self.assertEqual(stats["peak_margin_used"], 30.0)
        self.assertEqual(stats["lowest_free_balance"], 70.0)
        self.assertEqual(stats["margin_denied_orders"], 3)
        self.assertEqual(stats["denied_orders"], 6)
        self.assertEqual(stats["peak_margin_pct_of_start"], 30.0)
        empty = results.margin_stats([], [], 1, 500)
        self.assertEqual((empty["peak_margin_used"], empty["lowest_free_balance"]), (0.0, 500.0))


if __name__ == "__main__":
    unittest.main()
