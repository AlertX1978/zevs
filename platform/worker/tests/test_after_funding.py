"""
In a backtest result that counted funding, every figure made from closed trades is after funding.

A trade's `pnl` is the engine's profit plus its payments (`pnl_before_funding` keeps the engine's), the summary and the
All / Long / Short tables are made from it over the COMPLETE trade list, and `summary.figures_after_funding` says so.
A position still open at the end belongs to no trade. A result without funding is what it was before:
`after_funding_base_results.json` holds the documents release 1.1.3 made for `base_jobs()`.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any

from platform_worker import fixtures, runner

from .test_d64_realistic import (
    FIVE,
    QUIET5,
    QUIET_MARKS,
    bars_of,
    job_of,
    mark_rows,
    run_hand,
    stable,
    with_marks,
)
from .test_d66_funding_orders import frow, on

BASE_RESULTS = Path(__file__).with_name("after_funding_base_results.json")
UP = (
    60000.0,
    60106.0,
    59994.0,
    60100.0,
)  # the last candle closes higher: the long that ends there wins
RISING = [*FIVE[:4], UP]
# the mark reaches the stop of the first long at minute 13; the strategy buys again at minute 20
STOPPED = with_marks(QUIET_MARKS, {12: (60000.0, 60010.0, 59380.0, 59500.0)})
# the first long loses 666 and receives 1200; the second wins 28 and pays 60: both signs change
BOTH_FLIP = (frow(10, -0.02), frow(25, 0.001))


def run_two(*rows: list, **extra: Any) -> dict[str, Any]:
    return run_hand(
        "lvl_long",
        RISING,
        mark_rows(STOPPED),
        options={"close_positions_on_stop": True},
        **(on(*rows) if rows else {}),
        **extra,
    )


def base_jobs() -> dict[str, dict[str, Any]]:
    """
    The results that must not change: a Fast job, a Realistic job with funding off, one without the key at all and one
    whose funding cannot be applied (as for a coin without funding).
    """
    instrument = fixtures.make_instrument()
    bars = bars_of(instrument, RISING, 5)
    fast = job_of("lvl_long", instrument, bars)
    del fast["mode"]
    fast["funding"] = {"on": True, "rows": [frow(10, 0.001)]}  # a Fast job is never funded
    out = {
        "fast": runner.execute(fast, lambda *_: None, instrument=instrument, bars=bars),
        "realistic_funding_off": run_two(funding={"on": False}),
        "realistic_no_funding_key": run_two(),
        "realistic_funding_not_applied": run_two(funding={"on": True, "rows": "bad"}),
    }
    return {name: json.loads(stable(doc)) for name, doc in out.items()}


def sums(pnls: list[float]) -> tuple[float, float]:
    return sum(p for p in pnls if p > 0), -sum(p for p in pnls if p < 0)


class TestEveryFigureIsAfterFunding(unittest.TestCase):
    def setUp(self) -> None:
        self.result = run_two(*BOTH_FLIP)
        self.trades = self.result["trades"]
        self.summary = self.result["summary"]

    def test_a_trade_row_holds_the_engine_figure_plus_its_funding(self) -> None:
        self.assertEqual(len(self.trades), 2)
        first, second = self.trades
        self.assertLess(first["pnl_before_funding"], 0)
        self.assertGreater(first["pnl"], 0)
        self.assertGreater(second["pnl_before_funding"], 0)
        self.assertLess(second["pnl"], 0)
        for t in self.trades:
            self.assertAlmostEqual(t["pnl"], t["pnl_before_funding"] + t["funding"])
            # the engine's trade profit is after the trading fees of the trade
            gross = (t["exit_price"] - t["entry_price"]) * t["qty"]
            self.assertAlmostEqual(t["pnl_before_funding"], gross - t["fees"], places=6)
        off = run_two()["trades"]
        self.assertEqual([t["pnl_before_funding"] for t in self.trades], [t["pnl"] for t in off])

    def test_the_summary_is_made_from_the_new_figures(self) -> None:
        s = self.summary
        pnls = [t["pnl"] for t in self.trades]
        win, loss = sums(pnls)
        self.assertEqual((s["winning_trades"], s["losing_trades"], s["win_rate"]), (1, 1, 0.5))
        self.assertAlmostEqual(s["profit_factor"], win / loss)
        self.assertAlmostEqual(s["avg_win"], self.trades[0]["pnl"])
        self.assertAlmostEqual(s["avg_loss"], self.trades[1]["pnl"])
        self.assertAlmostEqual(s["expectancy"], sum(pnls) / 2)
        self.assertAlmostEqual(s["realized_pnl"], sum(pnls))
        self.assertAlmostEqual(
            s["realized_pnl_before_funding"], sum(t["pnl_before_funding"] for t in self.trades)
        )
        self.assertIs(s["figures_after_funding"], True)
        self.assertAlmostEqual(s["net_pnl"], s["realized_pnl"])
        self.assertAlmostEqual(s["net_pnl_before_funding"], s["realized_pnl_before_funding"])
        self.assertAlmostEqual(self.result["equity"][-1]["v"], s["ending_equity"])

    def test_the_sides_their_curves_and_the_markers_follow_it(self) -> None:
        stats = self.result["by_side"]["stats"]
        first, second = self.trades
        for side in ("all", "long"):
            s = stats[side]
            self.assertEqual((s["winning_trades"], s["losing_trades"]), (1, 1))
            self.assertAlmostEqual(s["largest_win"], first["pnl"])
            self.assertAlmostEqual(s["largest_loss"], second["pnl"])
            self.assertAlmostEqual(s["net_pnl"], first["pnl"] + second["pnl"])
            self.assertAlmostEqual(s["funding"], first["funding"] + second["funding"])
            self.assertAlmostEqual(s["final_equity"], 100000 + s["net_pnl"])
            # the curve rises with the first trade and falls with the second: the other way round before funding
            self.assertAlmostEqual(s["max_equity"], 100000 + first["pnl"])
            self.assertAlmostEqual(s["max_drawdown"], -second["pnl"])
            curve = [p["v"] for p in self.result["by_side"]["curves"][side]]
            self.assertAlmostEqual(max(curve), 100000 + first["pnl"])
            self.assertAlmostEqual(curve[-1], s["final_equity"])
        self.assertEqual((stats["short"]["trades"], stats["short"]["funding"]), (0, 0))
        exits = [m["pnl"] for m in self.result["markers"] if m["kind"] == "exit"]
        self.assertEqual(exits, [first["pnl"], second["pnl"]])

    def test_a_short_that_receives_funding_is_a_winner_on_its_side(self) -> None:
        result = run_hand("lvl_short", FIVE, mark_rows(QUIET_MARKS), **on(frow(10, 0.002)))
        (trade,) = result["trades"]
        self.assertLess(trade["pnl_before_funding"], 0)
        self.assertAlmostEqual(trade["funding"], 120.0)
        stats = result["by_side"]["stats"]["short"]
        self.assertEqual((stats["winning_trades"], stats["losing_trades"]), (1, 0))
        self.assertTrue(stats["profit_factor_infinite"])
        self.assertAlmostEqual(stats["funding"], 120.0)
        self.assertEqual(result["summary"]["win_rate"], 1.0)

    def test_a_cut_table_still_counts_every_trade(self) -> None:
        cut = run_two(*BOTH_FLIP, max_table_rows=1)
        self.assertEqual(len(cut["trades"]), 1)
        self.assertEqual(cut["summary"], {**self.summary, "orders": cut["summary"]["orders"]})
        self.assertEqual(cut["by_side"], self.result["by_side"])

    def test_the_open_position_keeps_its_payments_and_the_figures_still_add_up(self) -> None:
        def run(**extra: Any) -> dict[str, Any]:
            return run_hand(
                "lvl_long",
                [QUIET5] * 5,
                mark_rows(STOPPED),
                options={"close_positions_on_stop": False},
                **extra,
            )

        off = run()["summary"]
        # the entry commission of the open position is in the balance, in no trade and not in its unrealised profit
        open_fee = off["net_pnl"] - off["realized_pnl"] - off["open_position"]["unrealized_pnl"]
        result = run(**on(frow(10, 0.0001), frow(25, 0.0002)))
        s, (trade,) = result["summary"], result["trades"]
        self.assertAlmostEqual(trade["funding"], -6.0)
        self.assertAlmostEqual(s["open_position"]["funding"], -12.0)
        self.assertAlmostEqual(s["realized_pnl"], trade["pnl_before_funding"] - 6.0)
        self.assertAlmostEqual(result["by_side"]["stats"]["all"]["funding"], -6.0)
        self.assertAlmostEqual(
            s["net_pnl"],
            s["realized_pnl"]
            + s["open_position"]["funding"]
            + s["open_position"]["unrealized_pnl"]
            + open_fee,
            places=6,
        )

    def test_drawdown_of_the_account_is_on_the_curve_with_funding(self) -> None:
        dd, pct = runner.R.max_drawdown([p["v"] for p in self.result["equity"]])
        self.assertAlmostEqual(self.summary["max_drawdown"], dd)
        self.assertAlmostEqual(self.summary["max_drawdown_pct"], pct * 100)


class TestTheWorkedExample(unittest.TestCase):
    """
    A worked example: three trades, the second wins 1.20 and pays 1.50.
    """

    def test_one_payment_turns_a_win_into_a_loss(self) -> None:
        def trade(pnl: float, funding: float) -> dict[str, Any]:
            return {
                "side": "LONG",
                "pnl": pnl + funding,
                "funding": funding,
                "exit_time": "2025-01-01T00:00:00+00:00",
            }

        before = runner.R.side_breakdown(
            [{**trade(p, 0.0)} for p in (2.0, 1.2, -1.0)], 100.0, 0, 1
        )["stats"]["all"]
        after = runner.R.side_breakdown(
            [trade(2.0, 0.0), trade(1.2, -1.5), trade(-1.0, 0.0)], 100.0, 0, 1, after_funding=True
        )["stats"]["all"]
        self.assertEqual(before["winning_trades"], 2)
        self.assertAlmostEqual(before["profit_factor"], 3.2)
        self.assertNotIn("funding", before)
        self.assertEqual(after["winning_trades"], 1)
        self.assertAlmostEqual(after["win_rate"], 1 / 3)
        self.assertAlmostEqual(after["profit_factor"], 2.0 / 1.3)
        self.assertAlmostEqual(after["funding"], -1.5)


class TestAResultWithoutFundingIsUnchanged(unittest.TestCase):
    def test_every_key_and_value_is_that_of_the_code_before_this_change(self) -> None:
        before = json.loads(BASE_RESULTS.read_text(encoding="utf-8"))
        now = base_jobs()
        self.assertEqual(sorted(now), sorted(before))
        for name, doc in now.items():
            self.assertEqual(doc, before[name], name)
            self.assertNotIn("figures_after_funding", doc["summary"], name)
            self.assertNotIn("realized_pnl_before_funding", doc["summary"], name)
            self.assertGreaterEqual(len(doc["trades"]), 1, name)
            for t in doc["trades"]:
                self.assertNotIn("pnl_before_funding", t, name)


if __name__ == "__main__":
    unittest.main()
