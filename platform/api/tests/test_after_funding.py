"""
Backtest figures after funding: the comparison with live trades.

A result with `summary.figures_after_funding` holds the funding in each trade's `pnl`. The live side's profit has no
funding in it, so the comparison reads the backtest's profit before funding. A result without the mark is read as
before.
"""

from __future__ import annotations

import unittest

from platform_api import comparison


class TestTheComparison(unittest.TestCase):
    def test_the_comparison_reads_the_profit_before_funding(self) -> None:
        row = {
            "side": "LONG",
            "qty": 1.0,
            "entry_time": "2025-10-09T08:58:00.000Z",
            "entry_price": 100.0,
            "exit_time": "2025-10-09T09:10:00.000Z",
            "exit_price": 101.0,
            "pnl": -0.3,
            "funding": -1.5,
            "pnl_before_funding": 1.2,
        }
        new = comparison.backtest_trade(row)
        assert new is not None
        self.assertEqual(new["pnl"], 1.2)
        self.assertEqual(comparison.totals_of([new])["wins"], 1)
        # an older result: its `pnl` is the figure before funding
        del row["pnl_before_funding"]
        old = comparison.backtest_trade({**row, "pnl": 1.2})
        assert old is not None
        self.assertEqual(old["pnl"], 1.2)


if __name__ == "__main__":
    unittest.main()
