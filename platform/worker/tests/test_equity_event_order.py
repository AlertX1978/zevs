"""
Patch D15: account states that share a timestamp keep the report's event order, so the LAST state
is the balance at that time (the old sort on `(ts, total)` ranked them by value and the highest won).
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from platform_worker import fixtures, runner
from platform_worker import results as R

STEP_NS = 60 * 1_000_000_000


class FakeState:
    """
    An account state event: what `AccountState.to_dict()` gives, for one balance.
    """

    def __init__(self, ts_ns: int, total: float, locked: float, free: float) -> None:
        self._doc = {
            "type": "AccountState",
            "ts_event": ts_ns,
            "ts_init": ts_ns,
            "balances": [
                {
                    "type": "AccountBalance",
                    "total": f"{total:.8f}",
                    "locked": f"{locked:.8f}",
                    "free": f"{free:.8f}",
                    "currency": "USDT",
                }
            ],
        }

    def to_dict(self) -> dict:
        return {**self._doc, "balances": [dict(b) for b in self._doc["balances"]]}


class FakeEngine:
    """
    Just enough engine for runner.collect_result (Patch D46: it reads the engine's cache and its account
    events, not the pandas reports): no orders or positions, and hand-made account states in event order.
    """

    def __init__(self, states: list[FakeState]) -> None:
        self.cache = SimpleNamespace(
            orders=lambda: [], positions=lambda: [], position_snapshots=lambda: []
        )
        self.portfolio = SimpleNamespace(account=lambda _venue: SimpleNamespace(events=states))

    def get_result(self) -> SimpleNamespace:
        return SimpleNamespace(
            stats_pnls={},
            stats_returns={},
            stats_general={},
            iterations=0,
            total_orders=0,
            total_positions=0,
        )


class TestEquityEventOrder(unittest.TestCase):
    def setUp(self) -> None:
        self.instrument = fixtures.make_instrument()
        self.bars = fixtures.make_bars(self.instrument, 20)

    def _collect(self, balances: list[tuple[int, float]]) -> dict:
        """
        `balances` are (bar_index, total) in EVENT order; the state's time is the bar's close time.
        """
        states = [FakeState(int(self.bars[i].ts_event), b, 0.0, b) for i, b in balances]
        job = {"starting_balance": 10000, "max_chart_points": 1500}
        return runner.collect_result(
            FakeEngine(states), self.instrument, self.bars, job, started=0.0
        )

    def test_the_last_state_at_a_timestamp_wins_not_the_highest(self) -> None:
        result = self._collect(
            [
                (5, 10000.0),
                (5, 10100.0),  # e.g. a position's realised PnL ...
                (5, 10050.0),  # ... then the fee: the later, LOWER state is the balance
                (12, 10050.0),
                (12, 10020.0),  # a loss booked in the same bar
            ]
        )
        values = {p["t"]: p["v"] for p in result["equity"]}
        at = lambda i: values[int(self.bars[i].ts_event) // R.NS_PER_SEC]  # noqa: E731
        self.assertAlmostEqual(at(4), 10000.0, 9)
        self.assertAlmostEqual(at(5), 10050.0, 9)  # not 10100
        self.assertAlmostEqual(at(11), 10050.0, 9)
        self.assertAlmostEqual(at(12), 10020.0, 9)  # not 10050
        s = result["summary"]
        self.assertAlmostEqual(s["ending_equity"], 10020.0, 9)
        self.assertAlmostEqual(s["net_pnl"], 20.0, 9)
        # peak 10050 (bars 5-11), trough 10020 (bar 12 on): the drawdown only exists when the
        # later, lower state is kept
        self.assertAlmostEqual(s["max_drawdown"], 30.0, 9)
        self.assertAlmostEqual(s["max_drawdown_pct"], 30.0 / 10050.0 * 100.0, 9)

    def test_build_equity_curve_takes_the_last_step_per_timestamp(self) -> None:
        bar_closes = [(STEP_NS * i, 100.0) for i in range(1, 5)]
        steps = [(STEP_NS * 2, 10100.0), (STEP_NS * 2, 10050.0)]
        curve = R.build_equity_curve(bar_closes, [], steps, 10000.0, 1.0)
        self.assertEqual([v for _, v in curve], [10000.0, 10050.0, 10050.0, 10050.0])


if __name__ == "__main__":
    unittest.main()
