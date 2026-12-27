"""
Patch D14: KPIs and realised equity curves by side (All / Long / Short), on hand-made trade lists.
"""

from __future__ import annotations

import json
import os
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

from platform_worker import results as R

START = 1000.0
T0 = 1_000_000  # period start (epoch s)
T_END = T0 + 10_000


def trade(side: str, pnl: float, close_s: int, dur: float = 60.0) -> dict[str, Any]:
    """
    A trade as the runner builds it (`_exit_ns` present while collecting).
    """
    return {"side": side, "pnl": pnl, "_exit_ns": close_s * R.NS_PER_SEC, "duration_s": dur}


def breakdown(trades: list[dict[str, Any]]) -> dict[str, Any]:
    return R.side_breakdown(trades, START, T0, T_END)


class SideKpis(unittest.TestCase):
    def test_mixed(self) -> None:
        out = breakdown(
            [
                trade("LONG", 100, T0 + 10, 30),
                trade("SHORT", -40, T0 + 20, 90),
                trade("LONG", -20, T0 + 30, 60),
                trade("SHORT", 60, T0 + 40, 30),
                trade("LONG", 50, T0 + 50, 120),
            ]
        )
        a, lo, sh = (out["stats"][k] for k in ("all", "long", "short"))
        self.assertEqual((a["trades"], lo["trades"], sh["trades"]), (5, 3, 2))
        self.assertEqual((lo["winning_trades"], lo["losing_trades"]), (2, 1))
        self.assertAlmostEqual(lo["win_rate"], 2 / 3)
        self.assertAlmostEqual(lo["profit_factor"], 150 / 20)
        self.assertAlmostEqual(lo["avg_win"], 75)
        self.assertAlmostEqual(lo["avg_loss"], -20)
        self.assertAlmostEqual(lo["avg_win_loss_ratio"], 75 / 20)
        self.assertAlmostEqual(lo["net_pnl"], 130)
        self.assertAlmostEqual(lo["largest_win"], 100)
        self.assertAlmostEqual(lo["largest_loss"], -20)
        self.assertAlmostEqual(lo["avg_duration_s"], 70)
        self.assertAlmostEqual(sh["profit_factor"], 60 / 40)
        self.assertAlmostEqual(sh["net_pnl"], 20)
        self.assertAlmostEqual(a["net_pnl"], lo["net_pnl"] + sh["net_pnl"])
        self.assertAlmostEqual(a["profit_factor"], 210 / 60)
        self.assertEqual(a["winning_trades"], lo["winning_trades"] + sh["winning_trades"])

    def test_longs_only_leaves_shorts_empty(self) -> None:
        out = breakdown([trade("LONG", 10, T0 + 5), trade("LONG", -4, T0 + 6)])
        sh = out["stats"]["short"]
        self.assertEqual(sh["trades"], 0)
        self.assertIsNone(sh["win_rate"])
        self.assertIsNone(sh["profit_factor"])
        self.assertFalse(sh["profit_factor_infinite"])
        self.assertIsNone(sh["avg_win"])
        self.assertIsNone(sh["avg_win_loss_ratio"])
        self.assertIsNone(sh["largest_win"])
        self.assertIsNone(sh["avg_duration_s"])
        self.assertEqual((sh["net_pnl"], sh["max_drawdown"], sh["max_drawdown_pct"]), (0, 0, 0))
        self.assertEqual((sh["max_equity"], sh["final_equity"]), (START, START))
        self.assertEqual(out["stats"]["all"], out["stats"]["long"])

    def test_shorts_only(self) -> None:
        out = breakdown([trade("SHORT", 25, T0 + 5), trade("SHORT", -5, T0 + 9)])
        self.assertEqual(out["stats"]["long"]["trades"], 0)
        self.assertEqual(out["stats"]["short"]["trades"], 2)
        self.assertAlmostEqual(out["stats"]["short"]["final_equity"], START + 20)
        self.assertEqual(out["stats"]["all"]["final_equity"], out["stats"]["short"]["final_equity"])

    def test_reversal_is_one_trade_per_side(self) -> None:
        # one order closes a long and opens a short: the engine reports two positions
        out = breakdown(
            [trade("LONG", 30, T0 + 100), trade("SHORT", -10, T0 + 200), trade("LONG", 5, T0 + 300)]
        )
        self.assertEqual(out["stats"]["long"]["trades"], 2)
        self.assertEqual(out["stats"]["short"]["trades"], 1)
        self.assertEqual(out["stats"]["all"]["trades"], 3)

    def test_no_losses_is_infinite_profit_factor(self) -> None:
        s = breakdown([trade("LONG", 10, T0 + 1), trade("LONG", 5, T0 + 2)])["stats"]["long"]
        self.assertIsNone(s["profit_factor"])
        self.assertTrue(s["profit_factor_infinite"])
        self.assertIsNone(s["avg_loss"])
        self.assertIsNone(s["avg_win_loss_ratio"])
        self.assertEqual(s["win_rate"], 1.0)

    def test_no_trades(self) -> None:
        out = breakdown([])
        for side in R.SIDES:
            s = out["stats"][side]
            self.assertEqual(s["trades"], 0)
            self.assertIsNone(s["profit_factor"])
            self.assertFalse(s["profit_factor_infinite"])
            self.assertEqual(s["final_equity"], START)
            self.assertEqual(out["curves"][side], [{"t": T0, "v": START}, {"t": T_END, "v": START}])

    def test_breakeven_is_neither_win_nor_loss(self) -> None:
        s = breakdown([trade("LONG", 0.0, T0 + 1), trade("LONG", 10, T0 + 2)])["stats"]["long"]
        self.assertEqual((s["trades"], s["winning_trades"], s["losing_trades"]), (2, 1, 0))
        self.assertEqual(s["win_rate"], 0.5)

    def test_losses_only(self) -> None:
        s = breakdown([trade("SHORT", -10, T0 + 1), trade("SHORT", -30, T0 + 2)])["stats"]["short"]
        self.assertEqual(s["profit_factor"], 0.0)  # no wins: 0 / 40
        self.assertFalse(s["profit_factor_infinite"])
        self.assertEqual(s["avg_loss"], -20)
        self.assertEqual(s["largest_loss"], -30)
        self.assertEqual(s["win_rate"], 0.0)

    def test_commissions_are_in_the_trade_pnl(self) -> None:
        # trade pnl is already net of fees (engine realised pnl): a +1.0 gross trade with 1.2 fees is -0.2
        gross, fee = 1.0, 1.2
        s = breakdown([trade("LONG", gross - fee, T0 + 1)])["stats"]["long"]
        self.assertAlmostEqual(s["net_pnl"], -0.2)
        self.assertEqual(s["winning_trades"], 0)
        self.assertEqual(s["losing_trades"], 1)
        self.assertAlmostEqual(s["final_equity"], START - 0.2)


class SideCurves(unittest.TestCase):
    def test_curves_are_realised_steps(self) -> None:
        out = breakdown(
            [trade("LONG", 100, T0 + 10), trade("SHORT", -40, T0 + 20), trade("LONG", -20, T0 + 30)]
        )
        self.assertEqual(
            out["curves"]["long"],
            [
                {"t": T0, "v": 1000},
                {"t": T0 + 10, "v": 1100},
                {"t": T0 + 30, "v": 1080},
                {"t": T_END, "v": 1080},
            ],
        )
        self.assertEqual(
            out["curves"]["short"],
            [{"t": T0, "v": 1000}, {"t": T0 + 20, "v": 960}, {"t": T_END, "v": 960}],
        )
        self.assertEqual([p["v"] for p in out["curves"]["all"]], [1000, 1100, 1060, 1040, 1040])

    def test_curve_times_strictly_increase_when_trades_close_together(self) -> None:
        trades = [trade("LONG", 10, T0 + 5), trade("SHORT", 5, T0 + 5), trade("LONG", 1, T0 + 5)]
        out = breakdown(trades)
        times = [p["t"] for p in out["curves"]["all"]]
        self.assertEqual(times, sorted(set(times)))
        self.assertEqual(out["curves"]["all"][1], {"t": T0 + 5, "v": 1016})
        # the statistics use every step, not the merged chart points
        self.assertEqual(out["stats"]["all"]["max_equity"], 1016)

    def test_trade_closing_before_period_start_does_not_break_order(self) -> None:
        out = breakdown([trade("LONG", 10, T0 - 5)])
        self.assertEqual(out["curves"]["long"][0], {"t": T0, "v": 1010})

    def test_drawdown_on_a_known_curve(self) -> None:
        # 1000 -> 1200 -> 900 -> 1000 -> 1300 -> 1170: worst peak-to-trough is 1200 -> 900
        pnls = [200, -300, 100, 300, -130]
        trades = [trade("LONG", p, T0 + 10 * (i + 1)) for i, p in enumerate(pnls)]
        s = breakdown(trades)["stats"]["long"]
        self.assertAlmostEqual(s["max_drawdown"], 300)
        self.assertAlmostEqual(s["max_drawdown_pct"], 25.0)
        self.assertEqual(s["max_equity"], 1300)
        self.assertEqual(s["final_equity"], 1170)

    def test_drawdown_includes_the_start_as_a_peak(self) -> None:
        s = breakdown([trade("SHORT", -100, T0 + 1), trade("SHORT", 20, T0 + 2)])["stats"]["short"]
        self.assertAlmostEqual(s["max_drawdown"], 100)
        self.assertAlmostEqual(s["max_drawdown_pct"], 10.0)
        self.assertEqual(s["max_equity"], START)  # never above the start
        self.assertEqual(s["final_equity"], 920)

    def test_trades_may_arrive_unsorted_and_with_iso_times(self) -> None:
        a = {"side": "LONG", "pnl": 5.0, "exit_time": "2001-09-09T01:46:50.000Z", "duration_s": 1.0}
        b = {
            "side": "SHORT",
            "pnl": 7.0,
            "exit_time": "2001-09-09T01:46:40.000Z",
            "duration_s": 1.0,
        }
        out = R.side_breakdown([a, b], START, 900_000_000, 1_000_000_100)
        self.assertEqual([p["v"] for p in out["curves"]["all"]], [1000, 1007, 1012, 1012])
        self.assertEqual(out["curves"]["all"][1]["t"], 1_000_000_000)

    def test_downsampling_keeps_first_and_last_points(self) -> None:
        trades = [trade("LONG", 1, T0 + i + 1) for i in range(50)]
        out = R.side_breakdown(trades, START, T0, T_END, max_points=10)
        c = out["curves"]["long"]
        self.assertLessEqual(len(c), 12)
        self.assertEqual(c[0], {"t": T0, "v": START})
        self.assertEqual(c[-1]["v"], START + 50)
        self.assertEqual(out["stats"]["long"]["final_equity"], START + 50)


# Real engine output (golden runs with both sides and chunked exits), shared with the web unit test
# `src/lib/sidekpis.test.ts`, which must derive the same figures from the same trades.
# Regenerate with UPDATE_SIDE_FIXTURE=1 (and SIDE_FIXTURE pointing at the writable file).
FIXTURE = Path(os.environ.get("SIDE_FIXTURE", "/srv/web_fixtures/side_kpis_golden.json"))
FIXTURE_RUNS = ("ema_cross", "trail_partial")


def _epoch(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp())


class SideFixture(unittest.TestCase):
    def test_fixture_is_reproduced_by_side_breakdown(self) -> None:
        if os.environ.get("UPDATE_SIDE_FIXTURE"):
            from platform_worker.tests.test_golden_backtests import run_golden

            data = {}
            for name in FIXTURE_RUNS:
                r = run_golden(name)
                data[name] = {
                    "summary": r["summary"],
                    "trades": r["trades"],
                    "by_side": r["by_side"],
                }
            FIXTURE.write_text(json.dumps(data, indent=1) + chr(10))
        data = json.loads(FIXTURE.read_text())
        self.assertEqual(sorted(data), sorted(FIXTURE_RUNS))
        for name, d in data.items():
            s = d["summary"]
            self.assertEqual(len(d["trades"]), s["trades"], name)
            self.assertTrue({t["side"] for t in d["trades"]} >= {"LONG", "SHORT"}, name)
            out = R.side_breakdown(
                d["trades"],
                s["starting_balance"],
                _epoch(s["period_start"]),
                _epoch(s["period_end"]),
            )
            self.assertEqual(out["stats"], d["by_side"]["stats"], name)
            self.assertEqual(out["curves"], d["by_side"]["curves"], name)


if __name__ == "__main__":
    unittest.main()
