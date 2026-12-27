"""
Patch D44 through the HTTP API (stub forecaster): the pre-flight per timeframe, a backtest of the
acceptance graph with its forecast table, the deploy refusal for a node that cannot run the new blocks,
the coverage windows of a block's own timeframe.
"""

from __future__ import annotations

import json
import unittest
from typing import Any

from platform_api import coverage
from platform_api.compiler import compile_graph
from platform_api.deployments import DeployError, DeploymentService
from platform_api.tests.d44_graphs import acceptance_graph
from platform_api.tests.test_kronos_api import Base
from platform_worker import fixtures

HOUR_MS = 3_600_000
BTC = "BTCUSDT-LINEAR.BYBIT"


def btc_graph(**over: Any) -> dict[str, Any]:
    over.setdefault("kr_slow", {"lookback": 16, "every_n": 1})
    over.setdefault("kr_base", {"lookback": 16, "every_n": 30})
    over.setdefault("poc", {"rolling_bars": 5})
    return acceptance_graph(extra_bars={"instrument_id": BTC}, **over)


class Rig(Base):
    bars = 1500

    def setUp(self) -> None:
        super().setUp()
        from platform_api import catalog_ops

        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        btc = fixtures.make_instrument()
        cat.write_bars(
            fixtures.make_bars(
                btc,
                120,
                interval="1-HOUR",
                start_ns=fixtures.T0_NS // 3_600_000_000_000 * 3_600_000_000_000
                - 40 * 3_600_000_000_000,
            )
        )
        r = self.c.post(
            "/api/strategies",
            json={"name": "Example timeframes", "graph": btc_graph()},
            headers=self.env.mh,
        )
        self.assertIn(r.status_code, (200, 201), r.text)
        self.mtf = r.json()["id"]
        self.period = {"start": "2025-10-09T08:00:00Z", "end": "2025-10-09T20:00:00Z"}

    def body(self, sid: str, **kw: Any) -> dict:
        return {"source": "strategy", "strategy_id": sid, **self.period, **kw}


class TestPreflightAndBacktest(Rig):
    def test_the_pre_flight_counts_per_timeframe(self) -> None:
        r = self.preflight(self.mtf)
        self.assertEqual(r.status_code, 200, r.text)
        doc = r.json()["forecast"]
        by = {t["interval"]: t for t in doc["timeframes"]}
        self.assertEqual(set(by), {"1-HOUR", "1-MINUTE"})
        self.assertGreater(by["1-HOUR"]["forecasts"], 0)
        self.assertEqual(by["1-HOUR"]["candles"]["source"], "catalog")
        self.assertEqual(doc["forecasts"], sum(t["forecasts"] for t in doc["timeframes"]))
        slow = next(b for b in doc["blocks"] if b.get("interval") == "1-HOUR")
        self.assertEqual(slow["slot"], 1 + 1)
        self.assertIn("1-HOUR", slow["bar_type"])

    def test_a_single_timeframe_strategy_has_its_old_document(self) -> None:
        doc = self.preflight(self.basic).json()["forecast"]
        for block in doc["blocks"]:
            for key in ("interval", "slot", "bar_type"):
                self.assertNotIn(key, block)

    def test_the_backtest_runs_with_a_table_for_both_timeframes(self) -> None:
        r = self.submit(self.mtf, **{k: v for k, v in self.period.items()})
        self.assertEqual(r.status_code, 202, r.text)
        job_id = r.json()["id"]
        self.wait(job_id, lambda j: j.get("phase") != "forecasting", timeout=60)
        doc = json.loads(self.inbox(job_id).read_text())
        table = doc["forecasts"]
        self.assertEqual(len(table["nodes"]), 2)
        slow_index = next(
            i
            for i, b in enumerate(compile_graph(btc_graph()).info["kronos"])
            if b["node_id"] == "kr_h"
        )
        _ = slow_index
        series = table["meta"]["series"]
        self.assertEqual(
            sorted(series.values()),
            [f"{BTC}-1-HOUR-LAST-EXTERNAL", f"{BTC}-1-MINUTE-LAST-EXTERNAL"],
        )
        hour_index = next(k for k, v in series.items() if "1-HOUR" in v)
        for row in table["nodes"][hour_index]:
            self.assertEqual(row[0] % 3_600_000_000_000, 0)  # made on an hourly candle's open
        self.assertGreater(len(table["nodes"][hour_index]), 5)


class TestDeployNeedsTheNewNode(Rig):
    def dep(self, sid: str) -> dict:
        return {
            "strategy_id": sid,
            "environment": "demo",
            "dry_run": True,
            "validate_only": True,
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
        }

    def test_a_node_that_does_not_publish_the_capability_is_refused_cleanly(self) -> None:
        self.env.publish_node_status()  # an older node: no `capabilities`
        self.env.set_mode("demo")
        r = self.c.post("/api/deployments", json=self.dep(self.mtf), headers=self.env.mh)
        self.assertEqual(r.status_code, 409, r.text)
        err = r.json()
        self.assertEqual(err["error"], "node_needs_restart")
        self.assertIn("restart the node", err["message"])
        self.assertEqual(err["needs"], ["timeframe_blocks"])

    def test_a_node_that_publishes_it_accepts(self) -> None:
        self.env.publish_node_status(capabilities=["timeframe_blocks"])
        self.env.set_mode("demo")
        r = self.c.post("/api/deployments", json=self.dep(self.mtf), headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["validated"])

    def test_an_old_style_strategy_does_not_need_it(self) -> None:
        self.env.publish_node_status()
        self.env.set_mode("demo")
        r = self.c.post("/api/deployments", json=self.dep(self.basic), headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)

    def test_the_check_itself(self) -> None:
        check = DeploymentService._check_node_features
        check({}, None)  # nothing needed
        check({"needs_node": ["timeframe_blocks"]}, {"capabilities": ["timeframe_blocks", "x"]})
        with self.assertRaises(DeployError) as ctx:
            check({"needs_node": ["timeframe_blocks"]}, {"capabilities": []})
        self.assertEqual(ctx.exception.code, "node_needs_restart")
        self.assertEqual(ctx.exception.status, 409)


class TestCoverageOfABlocksOwnTimeframe(unittest.TestCase):
    START = 1_760_000_000_000 // 3_600_000 * 3_600_000 + 10 * 60_000

    def info(self, **over: Any) -> dict[str, Any]:
        return {
            "interval": "1-MINUTE",
            "instrument_id": BTC,
            **over,
        }

    def roles(self, info: dict[str, Any]) -> list[tuple[str, int, str]]:
        reqs = coverage.requirements(
            info, "backtest", self.START, self.START + 6 * HOUR_MS, 2 * self.START
        )
        return [(r.role, r.slot, r.interval) for r in reqs]

    def test_a_base_block_extends_the_base_window_before_the_start(self) -> None:
        plain = coverage.requirements(
            self.info(), "backtest", self.START, self.START + HOUR_MS, 2 * self.START
        )
        with_kronos = coverage.requirements(
            self.info(kronos=[{"interval": "1-MINUTE", "lookback": 128, "base": True, "slot": 1}]),
            "backtest",
            self.START,
            self.START + HOUR_MS,
            2 * self.START,
        )
        self.assertEqual(plain[0].start_ms, self.START)
        self.assertEqual(with_kronos[0].start_ms, self.START - 128 * 60_000)

    def test_a_slow_block_not_covered_by_a_native_seed_is_listed_on_its_own_timeframe(self) -> None:
        info = self.info(
            native_warmup={"enabled": False, "slots": [], "base_bars": 1},
            kronos=[{"interval": "1-HOUR", "lookback": 64, "base": False, "slot": 2}],
        )
        self.assertEqual(self.roles(info), [("base", 1, "1-MINUTE"), ("kronos", 2, "1-HOUR")])
        kr = next(
            r
            for r in coverage.requirements(
                info, "backtest", self.START, self.START + HOUR_MS, 2 * self.START
            )
            if r.role == "kronos"
        )
        self.assertEqual(kr.start_ms, self.START // HOUR_MS * HOUR_MS - 64 * HOUR_MS)
        self.assertEqual(kr.end_ms, self.START // HOUR_MS * HOUR_MS)

    def test_a_seeded_timeframe_is_not_listed_twice(self) -> None:
        info = self.info(
            native_warmup={
                "enabled": True,
                "base_bars": 10,
                "slots": [{"slot": 2, "interval": "1-HOUR", "seconds": 3600, "bars": 128}],
            },
            kronos=[{"interval": "1-HOUR", "lookback": 64, "base": False, "slot": 2}],
        )
        self.assertEqual(self.roles(info), [("base", 1, "1-MINUTE"), ("native", 2, "1-HOUR")])


if __name__ == "__main__":
    unittest.main()
