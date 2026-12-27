"""
Second-interval strategies and backtests (Patch 1.1b): the compiler emits the INTERNAL bar type for
5/10/15/30-second intervals (EXTERNAL as before for minutes), the API accepts backtests on the
recorded second series within their coverage (and nothing else INTERNAL), the deploy checks refuse
instruments/intervals that are not recorded and report the live warm-up estimate.
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from typing import Any

from platform_api import catalog_ops, runtime_settings
from platform_api.compiler import compile_graph
from platform_api.compiler.codegen import COMPILER_VERSION
from platform_api.compiler.registry import (
    INTERVALS,
    SECOND_INTERVALS,
    STRATEGY_INTERVALS,
    bar_type_for,
    catalog_json,
    interval_seconds,
)
from platform_api.deployments import DeployError, DeployRequest, _fmt_duration
from platform_api.tests.helpers import logged_in_env
from platform_api.tests.test_second_candles import make_second_bars
from platform_worker import fixtures

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
INSTRUMENT = fixtures.make_instrument()
IID = str(INSTRUMENT.id)
NS = 1_000_000_000
END_NS = 1_764_547_200 * NS  # 2025-12-01T00:00:00Z
RISK = {"max_order_notional": 500, "max_position_qty": 0.02}


def graph(interval: str = "5-SECOND", golden: str = "ema_cross") -> dict:
    g = json.loads((GOLDEN / f"{golden}.graph.json").read_text())
    for node in g["nodes"]:
        if node["type"] == "bars":
            node["params"]["interval"] = interval
    return g


class TestCompiler(unittest.TestCase):
    def test_second_intervals_emit_internal_bar_types(self) -> None:
        for interval in SECOND_INTERVALS:
            with self.subTest(interval=interval):
                result = compile_graph(graph(interval))
                self.assertTrue(result.ok, [i.to_json() for i in result.issues])
                self.assertEqual(result.info["bar_type"], f"{IID}-{interval}-LAST-INTERNAL")
                self.assertIn(f"-{interval}-LAST-INTERNAL'", result.code or "")
                self.assertTrue(result.info["second_bars"])

    def test_minute_and_larger_intervals_stay_external(self) -> None:
        for interval in INTERVALS:
            with self.subTest(interval=interval):
                result = compile_graph(graph(interval))
                self.assertTrue(result.ok)
                self.assertEqual(result.info["bar_type"], f"{IID}-{interval}-LAST-EXTERNAL")
                self.assertFalse(result.info["second_bars"])
                self.assertIsNone(result.info["live_warmup_seconds"])
                self.assertIn(
                    "self.request_bars(self._bar_type, limit=WARMUP_BARS + 5)", result.code
                )

    def test_second_module_has_no_history_request(self) -> None:
        code = compile_graph(graph("5-SECOND")).code or ""
        self.assertNotIn("request_bars", code)
        self.assertIn("self.subscribe_bars(self._bar_type)", code)
        compile(code, "<second>", "exec")  # valid Python

    def test_version_and_estimate(self) -> None:
        self.assertEqual(COMPILER_VERSION, 30)
        info = compile_graph(graph("5-SECOND")).info
        # EMA(30) is ready after 30 bars, the crossover needs one more
        self.assertEqual(info["warmup_bars"], 31)
        self.assertEqual(info["live_warmup_seconds"], 32 * 5)
        self.assertEqual(compile_graph(graph("30-SECOND")).info["live_warmup_seconds"], 32 * 30)

    def test_registry_helpers_and_palette(self) -> None:
        self.assertEqual(bar_type_for(IID, "5-SECOND"), f"{IID}-5-SECOND-LAST-INTERNAL")
        self.assertEqual(bar_type_for(IID, "1-MINUTE"), f"{IID}-1-MINUTE-LAST-EXTERNAL")
        self.assertEqual(interval_seconds("15-SECOND"), 15)
        self.assertEqual(interval_seconds("1-HOUR"), 3600)
        palette = catalog_json()
        bars = next(n for n in palette["nodes"] if n["id"] == "bars")
        interval = next(p for p in bars["params"] if p["name"] == "interval")
        self.assertEqual(interval["choices"][:4], list(SECOND_INTERVALS))
        self.assertEqual(tuple(interval["choices"]), STRATEGY_INTERVALS)
        self.assertEqual(interval["default"], "1-MINUTE")
        # the download / gap tooling keeps its EXTERNAL-only list
        self.assertEqual(palette["intervals"], list(INTERVALS))
        self.assertNotIn("5-SECOND", palette["intervals"])

    def test_unknown_second_interval_is_a_compile_error(self) -> None:
        for bad in ("1-SECOND", "7-SECOND", "60-SECOND"):
            self.assertFalse(compile_graph(graph(bad)).ok, bad)

    def test_first_bar_rule_is_for_second_modules_only(self) -> None:
        second = compile_graph(graph("5-SECOND")).code or ""
        self.assertIn("self._first_bar_pending = True", second)
        self.assertIn("if self._first_bar_pending:", second)
        for path in sorted(GOLDEN.glob("*.py")):
            if path.name.endswith("_5s.py") or path.name == "mtf_seconds_minute.py":
                continue  # (the Patch 2.4d-1 golden has a 5-second base series)
            self.assertNotIn("_first_bar_pending", path.read_text(), path.name)
        self.assertNotIn("_first_bar_pending", compile_graph(graph("1-MINUTE")).code or "")

    def test_fmt_duration(self) -> None:
        self.assertEqual(_fmt_duration(45), "45 seconds")
        self.assertEqual(_fmt_duration(150), "2.5 minutes")
        self.assertEqual(_fmt_duration(120), "2 minutes")


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.sid = self.create("Seconds", graph("5-SECOND"))
        self.minute_sid = self.create("Minutes", graph("1-MINUTE"))

    def create(self, name: str, g: dict) -> str:
        r = self.c.post("/api/strategies", json={"name": name, "graph": g}, headers=self.env.mh)
        self.assertEqual(r.status_code, 201 if r.status_code == 201 else 200, r.text)
        return r.json()["id"]

    def record(self, steps: tuple[int, ...] = (5, 10), count: int = 1000) -> None:
        """
        Put second-candle series into the catalog: `count` candles ending at END_NS.
        """
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        cat.write_instruments([INSTRUMENT])
        for step in steps:
            cat.write_bars(make_second_bars(IID, step, count, end_ns=END_NS))

    def backtest(self, sid: str | None = None, **kw: Any):  # noqa: ANN201
        body = {
            "source": "strategy",
            "strategy_id": sid or self.sid,
            "start": "2025-11-30T23:00:00Z",
            "end": "2025-12-01T00:00:00Z",
            **kw,
        }
        return self.c.post("/api/backtests", json=body, headers=self.env.mh)


class TestBacktestApi(Base):
    def test_recorded_second_series_is_accepted(self) -> None:
        self.record((5, 10, 15, 30))
        for interval in SECOND_INTERVALS:
            with self.subTest(interval=interval):
                r = self.backtest(interval=interval)
                self.assertEqual(r.status_code, 202, r.text)
                params = r.json()["params"]
                self.assertEqual(params["bar_type"], f"{IID}-{interval}-LAST-INTERNAL")
                job = json.loads(
                    (self.env.config.jobs_dir / "inbox" / f"{r.json()['id']}.json").read_text()
                )
                self.assertEqual(job["bar_type"], f"{IID}-{interval}-LAST-INTERNAL")

    def test_strategy_interval_is_the_default_series(self) -> None:
        self.record((5,))
        r = self.backtest()
        self.assertEqual(r.status_code, 202, r.text)
        self.assertTrue(r.json()["params"]["bar_type"].endswith("-5-SECOND-LAST-INTERNAL"))
        self.assertIn("warnings", r.json())  # the D2 sizing check ran

    def test_minute_backtests_are_unchanged(self) -> None:
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        cat.write_instruments([INSTRUMENT])
        cat.write_bars(fixtures.make_bars(INSTRUMENT, 50))
        r = self.backtest(self.minute_sid, start="2025-10-01T00:00:00Z", end="2025-12-01T00:00:00Z")
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(r.json()["params"]["bar_type"], f"{IID}-1-MINUTE-LAST-EXTERNAL")

    def test_other_internal_series_are_rejected(self) -> None:
        self.record((5,))
        for interval in ("1-SECOND", "7-SECOND", "60-SECOND", "5-SECOND-LAST-INTERNAL"):
            with self.subTest(interval=interval):
                self.assertEqual(self.backtest(interval=interval).status_code, 422)

    def test_unrecorded_series_is_refused_with_a_clear_message(self) -> None:
        self.record((5,))
        r = self.backtest(interval="15-SECOND")
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "no_data")
        self.assertIn("recorded live by the node", r.json()["message"])
        self.assertNotIn("download it first", r.json()["message"])

    def test_coverage_limits(self) -> None:
        self.record((5,), count=1000)  # 1000 x 5 s = 83 min, ending 2025-12-01T00:00:00Z
        before = self.backtest(start="2025-11-30T20:00:00Z", end="2025-12-01T00:00:00Z")
        self.assertEqual((before.status_code, before.json()["error"]), (422, "outside_coverage"))
        self.assertIn("start is before", before.json()["message"])
        after = self.backtest(start="2025-11-30T23:00:00Z", end="2025-12-01T01:00:00Z")
        self.assertEqual((after.status_code, after.json()["error"]), (422, "outside_coverage"))
        self.assertIn("end is after", after.json()["message"])
        inside = self.backtest(start="2025-11-30T23:00:00Z", end="2025-12-01T00:00:00Z")
        self.assertEqual(inside.status_code, 202, inside.text)
        # a window ending one candle late is still fine (UI minute rounding)
        edge = self.backtest(start="2025-11-30T23:00:00Z", end="2025-12-01T00:00:04Z")
        self.assertEqual(edge.status_code, 202, edge.text)
        self.assertEqual(len(self.c.get("/api/backtests").json()["backtests"]), 2)

    def test_custom_code_may_use_second_series(self) -> None:
        self.record((5,))
        code = compile_graph(graph("5-SECOND")).code
        r = self.c.post(
            "/api/backtests",
            json={
                "source": "custom",
                "code": code,
                "instrument_id": IID,
                "interval": "5-SECOND",
                "start": "2025-11-30T23:00:00Z",
                "end": "2025-12-01T00:00:00Z",
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 202, r.text)

    def test_preflight_reads_the_second_series(self) -> None:
        self.record((5,))
        r = self.c.post(
            "/api/backtests/preflight",
            json={
                "source": "strategy",
                "strategy_id": self.sid,
                "start": "2025-11-30T23:00:00Z",
                "end": "2025-12-01T00:00:00Z",
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["checked"])

    def test_downloads_stay_external_only(self) -> None:
        r = self.c.post(
            "/api/data/download",
            json={
                "symbols": ["BTCUSDT"],
                "product": "LINEAR",
                "interval": "5-SECOND",
                "start": "2025-11-30T00:00:00Z",
                "end": "2025-12-01T00:00:00Z",
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 422, r.text)

    def test_catalog_lists_the_second_series(self) -> None:
        self.record((5,))
        listing = self.c.get("/api/data/catalog").json()["bar_types"]
        found = next(b for b in listing if b["bar_type"].endswith("-5-SECOND-LAST-INTERNAL"))
        self.assertEqual(found["aggregation_source"], "INTERNAL")
        self.assertEqual(found["interval"], "5-SECOND")


class TestDeployChecks(Base):
    def deploy(self, sid: str | None = None, **kw: Any):  # noqa: ANN201
        body = {
            "strategy_id": sid or self.sid,
            "environment": "demo",
            "risk": RISK,
            "dry_run": True,
            "validate_only": True,
            **kw,
        }
        return self.c.post("/api/deployments", json=body, headers=self.env.mh)

    def status(self, *, enabled: bool = True, feature: bool | None = True) -> None:
        seconds: dict[str, Any] = {"enabled": True, "intervals": {IID: ["5-SECOND"]}}
        if feature is not None:
            seconds["feature_enabled"] = feature
        self.env.publish_node_status(record_bars={"enabled": enabled, "second_candles": seconds})

    def market_data(self, intervals: list[str]) -> None:
        doc = self.env.settings_doc()
        doc["market_data"] = {"second_intervals": {IID: intervals}, "retention_days": 7}
        runtime_settings.write_settings(self.env.config.deploy_dir, doc)

    def test_recorded_instrument_validates_with_the_warmup_estimate(self) -> None:
        self.status()
        r = self.deploy()
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["manifest_preview"]["bar_type"], f"{IID}-5-SECOND-LAST-INTERNAL")
        second = body["second_bars"]
        self.assertEqual(second["interval"], "5-SECOND")
        self.assertFalse(second["history_warmup"])
        self.assertEqual(second["warmup_bars"], 31)
        self.assertEqual(second["live_warmup_seconds"], 160)
        self.assertIn("2.7 minutes", second["note"])
        self.assertIn("no exchange history", second["note"])

    def test_minute_deployments_have_no_second_block(self) -> None:
        self.status(enabled=False, feature=False)  # recording off does not matter for minutes
        r = self.deploy(self.minute_sid)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(r.json()["second_bars"])
        self.assertTrue(r.json()["manifest_preview"]["bar_type"].endswith("-LAST-EXTERNAL"))

    def test_refuses_an_interval_not_recorded_for_the_instrument(self) -> None:
        self.status()
        self.market_data(["10-SECOND", "15-SECOND"])
        r = self.deploy()
        self.assertEqual((r.status_code, r.json()["error"]), (422, "second_candles_not_recorded"))
        self.assertIn("Settings -> Market data", r.json()["message"])
        self.assertIn("5-SECOND", r.json()["message"])
        self.assertIn(IID, r.json()["message"])
        self.market_data(["5-SECOND"])
        self.assertEqual(self.deploy().status_code, 200)

    def test_an_unlisted_instrument_records_every_interval(self) -> None:
        # no market_data section for the instrument: all intervals (the 1.1a default)
        self.status()
        self.assertEqual(self.deploy().status_code, 200)

    def test_refuses_when_recording_is_switched_off_on_the_node(self) -> None:
        self.status(enabled=False)
        r = self.deploy()
        self.assertEqual((r.status_code, r.json()["error"]), (422, "second_candles_not_recorded"))
        self.assertIn("bar recording is switched off on the node", r.json()["message"])
        self.assertIn("Settings (Market data, Recording)", r.json()["message"])
        self.assertNotIn(".env", r.json()["message"])
        self.status(feature=False)
        r = self.deploy()
        self.assertEqual(r.status_code, 422)
        self.assertIn("second candles are switched off on the node", r.json()["message"])
        self.assertNotIn(".env", r.json()["message"])

    def test_an_older_node_status_without_the_flag_is_not_blocked(self) -> None:
        self.status(feature=None)
        self.assertEqual(self.deploy().status_code, 200)

    def test_real_deploy_writes_the_internal_bar_type_in_the_manifest(self) -> None:
        self.status()
        r = self.deploy(validate_only=False)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["written"])
        self.assertEqual(r.json()["second_bars"]["warmup_bars"], 31)
        manifest = next(self.env.config.deploy_dir.glob("*.json"), None)
        text = " ".join(p.read_text() for p in self.env.config.deploy_dir.glob("*.json"))
        self.assertIn(f"{IID}-5-SECOND-LAST-INTERNAL", text)
        self.assertIsNotNone(manifest)

    def test_flatten_and_resume_skip_the_recording_check(self) -> None:
        # an emergency flatten of a running second-candle strategy must never be refused
        self.status()
        self.assertEqual(self.deploy(validate_only=False).status_code, 200)
        self.status(enabled=False, feature=False)
        self.market_data(["30-SECOND"])
        self.assertEqual(self.deploy().status_code, 422)
        svc = self.env.app.state.platform.deployments
        status = json.loads(self.env.redis.values[self.env.config.node_status_key])
        plan = svc.prepare(
            DeployRequest(strategy_id=self.sid, environment="demo", risk=RISK, dry_run=True),
            status,
            reuse_stored=True,
        )
        self.assertEqual(plan["second_bars"]["interval"], "5-SECOND")
        with self.assertRaises(DeployError):
            svc.prepare(
                DeployRequest(strategy_id=self.sid, environment="demo", risk=RISK, dry_run=True),
                status,
            )


if __name__ == "__main__":
    unittest.main()
