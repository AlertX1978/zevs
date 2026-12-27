"""
Patch D2: entries skipped because of the order size are counted per reason (`skip_stats`), logged
at WARNING with rate limiting, and reported in the backtest result (`skipped_entries`, `warnings`).
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from platform_worker import fixtures, results, runner
from platform_worker.sandbox import load_strategy_module

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
BARS = 2500
HOUR_NS = 3_600_000_000_000


def run(
    name: str,
    *,
    instrument: Any = None,
    options: dict[str, Any] | None = None,
    balance: float = 10000,
) -> dict[str, Any]:
    instrument = instrument or fixtures.make_instrument()
    bars = fixtures.make_bars(instrument, BARS)
    job = {
        "job_id": f"skip-{name}",
        "code": (GOLDEN / f"{name}.py").read_text(),
        "instrument_id": str(instrument.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": balance,
        "options": options or {},
    }
    return runner.execute(job, lambda phase, frac: None, instrument=instrument, bars=bars)


def reasons(result: dict[str, Any]) -> dict[str, int]:
    return {r["reason"]: r["count"] for r in result["skipped_entries"]["by_reason"]}


class TestSkippedEntriesInResults(unittest.TestCase):
    def test_sol_like_max_position_below_lot_gives_zero_trades_and_a_reason(self) -> None:
        sol = fixtures.make_instrument("SOLUSDT", size_increment="0.1", max_quantity="1500.0")
        result = run("sol_min_lot", instrument=sol)
        self.assertEqual(result["summary"]["trades"], 0)
        self.assertEqual(result["summary"]["orders"], 0)
        skipped = result["skipped_entries"]
        self.assertGreater(skipped["total"], 3)
        self.assertEqual([r["reason"] for r in skipped["by_reason"]], ["max_position_below_lot"])
        self.assertEqual(skipped["by_reason"][0]["count"], skipped["total"])
        detail = skipped["by_reason"][0]["detail"]
        self.assertIn("max position 0.02", detail)
        self.assertIn("SOLUSDT min order 0.1 (lot 0.1)", detail)
        codes = [w["code"] for w in result["warnings"]]
        self.assertEqual(codes, ["no_trades_entries_skipped"])
        self.assertIn("0 trades and no fills", result["warnings"][0]["message"])

    def test_same_graph_trades_when_the_lot_is_small_enough(self) -> None:
        result = run("sol_min_lot")  # BTC-like 0.001 lot: 0.02 is tradable
        self.assertGreater(result["summary"]["trades"], 3)
        self.assertEqual(result["skipped_entries"], {"total": 0, "by_reason": []})
        self.assertEqual(result["warnings"], [])

    def test_fixed_size_below_min(self) -> None:
        instrument = fixtures.make_instrument(size_increment="0.1", max_quantity="1500.0")
        result = run("ema_cross", instrument=instrument)  # size 0.01 < lot 0.1, max position 0.02
        self.assertEqual(result["summary"]["trades"], 0)
        self.assertEqual(set(reasons(result)), {"size_below_min"})
        self.assertIn("order size 0.01 <", result["skipped_entries"]["by_reason"][0]["detail"])

    def test_size_option_max_position_below_lot_uses_the_strictest_limit(self) -> None:
        result = run("ema_cross", options={"max_position_qty": 0.0005})
        self.assertEqual(result["summary"]["trades"], 0)
        self.assertEqual(set(reasons(result)), {"max_position_below_lot"})
        self.assertIn("max position 0.0005", result["skipped_entries"]["by_reason"][0]["detail"])

    def test_percent_equity_too_small(self) -> None:
        result = run("rsi_reversion", balance=100)  # 10 % of 100 USDT ~ 0.0002 BTC < 0.001
        self.assertEqual(result["summary"]["trades"], 0)
        self.assertEqual(set(reasons(result)), {"percent_equity_too_small"})
        self.assertIn("% of equity", result["skipped_entries"]["by_reason"][0]["detail"])

    def test_max_order_notional_too_low(self) -> None:
        result = run("ema_cross", options={"max_order_notional": 10})
        self.assertEqual(result["summary"]["trades"], 0)
        self.assertEqual(set(reasons(result)), {"max_order_notional_too_low"})
        self.assertIn("max order notional 10", result["skipped_entries"]["by_reason"][0]["detail"])

    def test_exit_chunk_cap_is_named_in_the_detail(self) -> None:
        result = run("ema_cross", options={"max_order_notional": 70})
        self.assertEqual(result["summary"]["trades"], 0)
        self.assertEqual(set(reasons(result)), {"max_order_notional_too_low"})
        self.assertIn("exit chunk", result["skipped_entries"]["by_reason"][0]["detail"])

    def test_at_the_chunk_limit_with_a_position_is_informational(self) -> None:
        result = run("capped_exits", options={"max_order_notional": 2000})
        self.assertGreater(result["summary"]["trades"], 0)
        self.assertNotIn("max_order_notional_too_low", reasons(result))
        self.assertNotIn("entries_skipped", [w["code"] for w in result["warnings"]])

    def test_zero_trades_message_needs_no_fills(self) -> None:
        skipped = {
            "total": 3,
            "by_reason": [{"reason": "size_below_min", "count": 3, "detail": "x"}],
        }
        self.assertEqual(
            results.result_warnings(skipped, 0, 0)[0]["code"], "no_trades_entries_skipped"
        )
        self.assertEqual(results.result_warnings(skipped, 0, 2)[0]["code"], "entries_skipped")

    def test_skipped_rows_and_counts_are_bounded(self) -> None:
        stats = {f"r{i}": {"count": 10**15, "detail": "d"} for i in range(50)}
        skipped = results.skipped_entries(stats)
        self.assertEqual(len(skipped["by_reason"]), results.MAX_SKIP_ROWS)
        self.assertEqual(skipped["by_reason"][0]["count"], results.MAX_SKIP_COUNT)

    def test_below_min_notional(self) -> None:
        instrument = fixtures.make_instrument(min_notional="100.00000000 USDT")
        result = run("ema_cross", instrument=instrument)  # 0.01 * ~60000 = 600 (ok)
        self.assertGreater(result["summary"]["trades"], 0)
        big = fixtures.make_instrument(min_notional="1000.00000000 USDT")
        result = run("ema_cross", instrument=big)  # 600 < 1000
        self.assertEqual(result["summary"]["trades"], 0)
        self.assertEqual(set(reasons(result)), {"below_min_notional"})
        self.assertIn("min notional", result["skipped_entries"]["by_reason"][0]["detail"])

    def test_instrument_max_qty(self) -> None:
        instrument = fixtures.make_instrument(
            size_increment="0.001", min_quantity="0.010", max_quantity="0.005"
        )
        result = run("ema_cross", instrument=instrument)
        self.assertEqual(result["summary"]["trades"], 0)
        self.assertEqual(set(reasons(result)), {"instrument_max_qty"})

    def test_partial_skips_warn_but_do_not_claim_zero_trades(self) -> None:
        # max position 0.02 and a size of 0.01: adds up to the cap, later entries hit the cap
        result = run("double_buy")
        for entry in result["skipped_entries"]["by_reason"]:
            self.assertNotEqual(entry["reason"], "other")
        for warning in result["warnings"]:
            self.assertNotIn("0 trades", warning["message"])

    def test_expected_cap_reached_is_not_a_warning(self) -> None:
        stats = {"max_position_reached": {"count": 4, "detail": "at the cap"}}
        skipped = results.skipped_entries(stats)
        self.assertEqual(skipped["total"], 4)
        self.assertEqual(results.result_warnings(skipped, 3), [])

    def test_dry_run_behaviour_is_unchanged(self) -> None:
        result = run("ema_cross", options={"enable_orders": False})
        self.assertEqual(result["summary"]["orders"], 0)
        self.assertEqual(result["skipped_entries"]["total"], 0)

    def test_result_helpers_sanitise_untrusted_stats(self) -> None:
        skipped = results.skipped_entries(
            {
                "a": {"count": 2, "detail": "x" * 1000},
                "b": {"count": "many"},
                "c": "nope",
                "d": {"count": True},
            }
        )
        self.assertEqual(skipped["total"], 2)
        self.assertEqual(len(skipped["by_reason"][0]["detail"]), 300)
        self.assertEqual(results.skipped_entries(None), {"total": 0, "by_reason": []})

    def test_strategy_without_skip_stats_reports_nothing(self) -> None:
        self.assertEqual(results.skipped_entries(getattr(object(), "skip_stats", None))["total"], 0)


class FakeLog:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def warning(self, text: str) -> None:
        self.lines.append(("WARNING", text))

    def info(self, text: str) -> None:
        self.lines.append(("INFO", text))


class TestSkipLogging(unittest.TestCase):
    def setUp(self) -> None:
        module = load_strategy_module((GOLDEN / "ema_cross.py").read_text())
        self.skip = module.GraphStrategy._skip
        self.now = 1_000
        self.stub = SimpleNamespace(
            skip_stats={},
            _skip_warned_ns={},
            log=FakeLog(),
            clock=SimpleNamespace(timestamp_ns=lambda: self.now),
            _tele_skip=lambda *args: None,  # Patch 4.2: the telemetry hook of `_skip`
        )

    def test_first_occurrence_warns_then_rate_limits_per_reason_and_hour(self) -> None:
        self.skip(self.stub, "max_position_below_lot", "max position 0.02 < X")
        self.assertEqual(len(self.stub.log.lines), 1)
        self.assertEqual(self.stub.log.lines[0][0], "WARNING")
        self.assertIn("[max_position_below_lot]", self.stub.log.lines[0][1])
        for _ in range(50):
            self.now += 60_000_000_000
            self.skip(self.stub, "max_position_below_lot", "max position 0.02 < X")
        self.assertEqual(len(self.stub.log.lines), 1)  # still within the hour
        self.assertEqual(self.stub.skip_stats["max_position_below_lot"]["count"], 51)
        self.now += HOUR_NS
        self.skip(self.stub, "max_position_below_lot", "max position 0.02 < X")
        self.assertEqual(len(self.stub.log.lines), 2)
        self.assertIn("count 52", self.stub.log.lines[1][1])

    def test_each_reason_has_its_own_first_warning(self) -> None:
        self.skip(self.stub, "size_below_min", "a")
        self.skip(self.stub, "below_min_notional", "b")
        self.skip(self.stub, "size_below_min", "a")
        self.assertEqual([lvl for lvl, _ in self.stub.log.lines], ["WARNING", "WARNING"])

    def test_cap_reached_is_logged_at_info(self) -> None:
        self.skip(self.stub, "max_position_reached", "at the cap")
        self.assertEqual(self.stub.log.lines[0][0], "INFO")


if __name__ == "__main__":
    unittest.main()
