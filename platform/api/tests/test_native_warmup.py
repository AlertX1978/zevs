"""
Patch 2.4d-2: native higher-timeframe warm-up and the catalog coverage check. No network.

* warm-up counts per timeframe (`info.native_warmup`): the bars of each timeframe's OWN length, the base
  series' own need, which timeframes are listed, when the native path is off;
* code generation: single-timeframe graphs (and multi-timeframe graphs with volume blocks) contain none
  of it; the native methods pass the static safety checks;
* the coverage computation (gaps at the start, at the end, in the middle, none, series absent), against a
  real Parquet catalog;
* the routes: `POST /api/coverage/check` and `POST /api/coverage/download` (the Data download job is
  faked: no real Bybit call).
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from platform_api import catalog_ops, coverage
from platform_api.compiler import compile_graph, safety
from platform_worker import fixtures

from .helpers import logged_in_env

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
INSTRUMENT = fixtures.make_instrument()
HOUR_MS = 3_600_000
MIN_MS = 60_000


def load(name: str) -> dict[str, Any]:
    return json.loads((GOLDEN / f"{name}.graph.json").read_text())


def bars_node(g: dict[str, Any]) -> dict[str, Any]:
    return next(n for n in g["nodes"] if n["type"] == "bars")


def node(g: dict[str, Any], node_id: str) -> dict[str, Any]:
    return next(n for n in g["nodes"] if n["id"] == node_id)


def variant(name: str = "mtf_native_warmup", **bars: Any) -> dict[str, Any]:
    g = copy.deepcopy(load(name))
    bars_node(g)["params"].update(bars)
    return g


def compiled(g: dict[str, Any]) -> Any:
    result = compile_graph(g)
    assert result.ok, [i.to_json() for i in result.issues if i.severity == "error"]
    return result


def ms(text: str) -> int:
    return coverage.parse_iso_ms(text)


class TestWarmupCounts(unittest.TestCase):
    def test_counts_per_timeframe_in_bars_of_its_own_length(self) -> None:
        nw = compiled(load("mtf_trend_filter")).info["native_warmup"]
        self.assertTrue(nw["enabled"])
        self.assertEqual(nw["base_bars"], 16)  # EMA(15) slow + one bar for the cross
        slots = {s["interval"]: s for s in nw["slots"]}
        self.assertEqual(slots["15-MINUTE"]["bars"], 8)  # EMA(8)
        self.assertEqual(slots["1-HOUR"]["bars"], 6)  # EMA(6)
        self.assertEqual(slots["1-HOUR"]["seconds"], 3600)
        self.assertEqual(slots["1-HOUR"]["slot"], 3)

    def test_the_user_example_200_hour_klines_instead_of_12000_minute_bars(self) -> None:
        g = copy.deepcopy(load("mtf_native_warmup"))
        node(g, "e60")["params"]["period"] = 200
        info = compiled(g).info
        (slot,) = info["native_warmup"]["slots"]
        self.assertEqual((slot["interval"], slot["bars"]), ("1-HOUR", 200))
        self.assertGreaterEqual(info["warmup_bars"], 12_000)  # the aggregated warm-up, as before
        self.assertEqual(info["native_warmup"]["base_bars"], 16)

    def test_only_timeframes_something_reads_are_listed(self) -> None:
        g = variant("mtf_native_warmup", interval_3="4-HOUR")  # a third timeframe nothing reads
        slots = compiled(g).info["native_warmup"]["slots"]
        self.assertEqual([s["interval"] for s in slots], ["1-HOUR"])

    def test_a_slower_trigger_and_the_base_clock(self) -> None:
        info = compiled(variant(trigger_interval="1-HOUR")).info
        nw = info["native_warmup"]
        self.assertEqual(nw["base_bars"], 16)  # the 1-minute EMAs still need their own history
        self.assertEqual(nw["slots"][0]["interval"], "1-HOUR")
        self.assertGreaterEqual(nw["slots"][0]["bars"], 50)

    def test_second_candles_base_has_native_minute_and_hour_klines(self) -> None:
        g = variant(interval="5-SECOND", interval_2="1-MINUTE", interval_3="1-HOUR")
        g = copy.deepcopy(g)
        # make the 1-hour slot used: the filter reads bar_3 instead of bar_2
        for e in g["edges"]:
            if e["source"] == "src" and e["source_port"] == "bar_2":
                e["source_port"] = "bar_3"
        info = compiled(g).info
        self.assertTrue(info["second_bars"])
        self.assertEqual(
            [(s["interval"], s["bars"]) for s in info["native_warmup"]["slots"]],
            [("1-MINUTE", 1), ("1-HOUR", 50)],  # the 1-minute timeframe is the trigger
        )

    def test_single_timeframe_graphs_have_no_native_info(self) -> None:
        for path in sorted(GOLDEN.glob("*.graph.json")):
            info = compiled(json.loads(path.read_text())).info
            if "timeframes" not in info:
                self.assertNotIn("native_warmup", info, path.name)

    def test_volume_blocks_keep_the_aggregated_warmup(self) -> None:
        g = copy.deepcopy(load("mtf_native_warmup"))
        g["nodes"] += [
            {"id": "ob", "type": "obv", "params": {}},
            {"id": "ob_ma", "type": "ema", "params": {"period": 5}},
            {"id": "ob_up", "type": "greater_than", "params": {}},
        ]
        g["nodes"].append({"id": "e2", "type": "and", "params": {}})
        for e in g["edges"]:
            if e["source"] == "e1" and e["target"] == "buy":
                e["source"] = "e2"
        g["edges"] += [
            {"source": "src", "source_port": "bar", "target": "ob", "target_port": "bar"},
            {"source": "ob", "source_port": "value", "target": "ob_ma", "target_port": "input"},
            {"source": "ob", "source_port": "value", "target": "ob_up", "target_port": "a"},
            {"source": "ob_ma", "source_port": "value", "target": "ob_up", "target_port": "b"},
            {"source": "e1", "source_port": "out", "target": "e2", "target_port": "a"},
            {"source": "ob_up", "source_port": "out", "target": "e2", "target_port": "b"},
        ]
        result = compile_graph(g)
        if not result.ok:  # keep the test honest about why it could not be built
            self.fail([i.to_json() for i in result.issues if i.severity == "error"])
        self.assertFalse(result.info["native_warmup"]["enabled"])
        self.assertNotIn("NATIVE_SLOTS", result.code or "")
        self.assertIn("_vol_prewarm", result.code or "")


class TestCodegen(unittest.TestCase):
    MARKERS = ("NATIVE_", "native_plan", "native_set", "_native", "_warm_feed", "_agg_from")

    def test_only_native_multi_timeframe_modules_have_the_new_code(self) -> None:
        native = []
        for path in sorted(GOLDEN.glob("*.graph.json")):
            result = compiled(json.loads(path.read_text()))
            code = result.code or ""
            has = [m for m in self.MARKERS if m in code]
            if "feeds" in result.info:  # Patch D45: supplementary coins use no native klines
                self.assertEqual(has, [], path.name)
            elif "timeframes" in result.info and result.info["native_warmup"]["enabled"]:
                native.append(path.name)
                self.assertEqual(len(has), len(self.MARKERS), path.name)
            else:
                self.assertEqual(has, [], path.name)
        self.assertIn("mtf_native_warmup.graph.json", native)
        self.assertIn("mtf_trend_filter.graph.json", native)

    def test_compiler_version_and_safety(self) -> None:
        result = compiled(load("mtf_trend_filter"))
        self.assertIn("compiler v30", result.code or "")
        self.assertIn("COMPILER_VERSION = 30", result.code or "")
        self.assertEqual(safety.check_source(result.code or "", strict_names=True), [])

    def test_the_generated_native_code_is_deterministic(self) -> None:
        a = compiled(load("mtf_trend_filter"))
        b = compiled(load("mtf_trend_filter"))
        self.assertEqual(a.code, b.code)
        self.assertEqual(a.code_sha256, b.code_sha256)

    def test_aggregator_and_tail_hooks(self) -> None:
        code = compiled(load("mtf_trend_filter")).code or ""
        self.assertIn("if bar.ts_event > self._agg_from.get(slot, 0)", code)
        self.assertIn("limit=self._warm_bars()", code)
        self.assertIn("fed = self._warm_feed(", code)
        # a backtest requests no history, so it feeds at once; a live start feeds with the history
        self.assertIn("if not self.config.request_warmup:\n            self._warm_feed_now()", code)

    def test_second_candle_modules_feed_at_once(self) -> None:
        g = variant(interval="5-SECOND", interval_2="1-MINUTE", interval_3="1-HOUR")
        for e in g["edges"]:
            if e["source"] == "src" and e["source_port"] == "bar_2":
                e["source_port"] = "bar_3"
        code = compiled(g).code or ""
        self.assertIn("self._warm_feed_now()", code)
        self.assertNotIn(
            "NATIVE_HIST_CAP:", code.split("def _native_prepare")[1].split("def _warm_bars")[0]
        )


class TestRequirements(unittest.TestCase):
    def info(self) -> dict[str, Any]:
        return compiled(load("mtf_native_warmup")).info

    def test_backtest_windows(self) -> None:
        start, end = ms("2025-10-10T01:30:00Z"), ms("2025-10-10T05:00:00Z")
        reqs = coverage.requirements(
            self.info(), "backtest", start, end, ms("2026-01-01T00:00:00Z")
        )
        base, native = reqs
        self.assertEqual((base.role, base.interval), ("base", "1-MINUTE"))
        # the base series starts at the last 1-hour boundary before the start (the open bucket)
        self.assertEqual(base.start_ms, ms("2025-10-10T01:00:00Z"))
        self.assertEqual(base.end_ms, end)
        self.assertEqual((native.role, native.interval), ("native", "1-HOUR"))
        # 50 one-hour klines ending at the last boundary at or before the start
        self.assertEqual(native.end_ms, ms("2025-10-10T01:00:00Z"))
        self.assertEqual(native.start_ms, native.end_ms - 50 * HOUR_MS)

    def test_backtest_range_is_clamped_to_now(self) -> None:
        start, end = ms("2025-10-10T01:30:00Z"), ms("2025-10-10T05:00:00Z")
        now = ms("2025-10-10T03:00:00Z")
        base = coverage.requirements(self.info(), "backtest", start, end, now)[0]
        self.assertEqual(base.end_ms, now)
        self.assertEqual(coverage.requirements(self.info(), "backtest", start, start, now), [])

    def test_deploy_needs_only_the_native_klines_up_to_now(self) -> None:
        now = ms("2025-10-10T07:30:30Z")
        (req,) = coverage.requirements(self.info(), "deploy", None, None, now)
        self.assertEqual(req.interval, "1-HOUR")
        self.assertEqual(req.end_ms, ms("2025-10-10T07:00:00Z"))
        self.assertEqual(req.start_ms, req.end_ms - 50 * HOUR_MS)
        # the node asks for the newest kline 2 s after it closed: just after 08:00 the cut is still 07:00
        (early,) = coverage.requirements(
            self.info(), "deploy", None, None, ms("2025-10-10T08:00:01Z")
        )
        self.assertEqual(early.end_ms, ms("2025-10-10T07:00:00Z"))
        (later,) = coverage.requirements(
            self.info(), "deploy", None, None, ms("2025-10-10T08:00:03Z")
        )
        self.assertEqual(later.end_ms, ms("2025-10-10T08:00:00Z"))

    def test_single_timeframe_strategy(self) -> None:
        info = compiled(load("ema_cross")).info
        start, end = ms("2025-10-10T00:00:00Z"), ms("2025-10-11T00:00:00Z")
        reqs = coverage.requirements(info, "backtest", start, end, ms("2026-01-01T00:00:00Z"))
        self.assertEqual([(r.role, r.start_ms, r.end_ms) for r in reqs], [("base", start, end)])
        self.assertEqual(
            coverage.requirements(info, "deploy", None, None, ms("2026-01-01T00:00:00Z")), []
        )

    def test_second_candles_base_is_not_a_download_but_the_klines_are(self) -> None:
        g = variant(interval="5-SECOND", interval_2="1-MINUTE", interval_3="1-HOUR")
        for e in g["edges"]:
            if e["source"] == "src" and e["source_port"] == "bar_2":
                e["source_port"] = "bar_3"
        reqs = coverage.requirements(
            compiled(g).info,
            "backtest",
            ms("2025-10-10T01:30:00Z"),
            ms("2025-10-10T02:00:00Z"),
            ms("2026-01-01T00:00:00Z"),
        )
        self.assertEqual([r.interval for r in reqs], ["1-MINUTE", "1-HOUR"])
        self.assertEqual({r.role for r in reqs}, {"native"})

    def test_bad_purpose_and_missing_range(self) -> None:
        with self.assertRaises(ValueError):
            coverage.requirements(self.info(), "nonsense", None, None, 0)
        with self.assertRaises(ValueError):
            coverage.requirements(self.info(), "backtest", None, None, 0)


class CatalogCase(unittest.TestCase):
    """
    A real Parquet catalog in a temp directory.
    """

    def setUp(self) -> None:
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "catalog"
        self.cat = catalog_ops.open_catalog(self.dir)
        self.cat.write_instruments([INSTRUMENT])

    def write(
        self, interval: str, first_open: str, count: int, skip: set[int] = frozenset()
    ) -> None:  # type: ignore[assignment]
        step = {"1-MINUTE": 60, "1-HOUR": 3600}[interval]
        start_ns = ms(first_open) * 1_000_000
        bars = fixtures.make_bars(INSTRUMENT, count, interval=interval, start_ns=start_ns)
        bars = [b for k, b in enumerate(bars) if k not in skip]
        assert step
        with catalog_ops.write_lock(self.dir):
            catalog_ops.merge_bars(self.dir, self.cat, str(bars[0].bar_type), bars)

    @staticmethod
    def missing_opens(series: dict[str, Any], step_ms: int) -> list[int]:
        out = []
        for r in series["missing"]:
            first = ms(r["start"])
            out += [first + k * step_ms for k in range(r["bars"])]
            self_end = ms(r["end"])
            assert first + r["bars"] * step_ms == self_end
        return out


class TestCoverageCheck(CatalogCase):
    START = "2025-10-10T01:30:00Z"
    END = "2025-10-10T03:30:00Z"
    NOW = ms("2026-01-01T00:00:00Z")

    def check(self, purpose: str = "backtest") -> dict[str, Any]:
        info = compiled(load("mtf_native_warmup")).info
        if purpose == "deploy":
            return coverage.check(self.dir, info, purpose, None, None, ms("2025-10-10T07:30:30Z"))
        return coverage.check(self.dir, info, purpose, ms(self.START), ms(self.END), self.NOW)

    def by_role(self, report: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {s["role"]: s for s in report["series"]}

    # the 1-hour window of the fixture strategy: 50 klines, opens 2025-10-07T23:00 .. 2025-10-10T00:00
    H0 = ms("2025-10-07T23:00:00Z")

    def test_nothing_missing(self) -> None:
        self.write("1-HOUR", "2025-10-07T00:00:00Z", 80)  # opens 10-07 00:00 .. 10-10 07:00
        self.write("1-MINUTE", "2025-10-09T23:00:00Z", 6 * 60)  # base window from 01:00 - 18 min
        report = self.check()
        self.assertTrue(report["complete"], report)
        self.assertEqual(report["missing_total_bars"], 0)
        self.assertFalse(report["auto_download"])
        self.assertEqual(self.by_role(report)["native"]["expected_bars"], 50)
        self.assertEqual(self.by_role(report)["native"]["existing_bars"], 50)
        self.assertEqual(coverage.download_bodies(report), [])

    def test_gap_at_the_start_of_the_warmup_window(self) -> None:
        self.write("1-HOUR", "2025-10-08T08:00:00Z", 60)  # starts 9 klines late
        self.write("1-MINUTE", "2025-10-09T23:00:00Z", 6 * 60)
        native = self.by_role(self.check())["native"]
        self.assertEqual(native["missing_bars"], 9)
        self.assertEqual(
            self.missing_opens(native, HOUR_MS), [self.H0 + k * HOUR_MS for k in range(9)]
        )

    def test_gap_at_the_end_of_the_window(self) -> None:
        # ends before the cut-over: 4 missing at the end
        self.write("1-HOUR", "2025-10-07T00:00:00Z", 69)
        self.write("1-MINUTE", "2025-10-09T23:00:00Z", 6 * 60)
        native = self.by_role(self.check())["native"]
        self.assertEqual(native["missing_bars"], 4)
        self.assertEqual(
            self.missing_opens(native, HOUR_MS),
            [ms("2025-10-09T21:00:00Z") + k * HOUR_MS for k in range(4)],
        )

    def test_a_hole_in_the_middle(self) -> None:
        self.write("1-HOUR", "2025-10-07T00:00:00Z", 80, skip={30, 31, 32, 60})
        self.write("1-MINUTE", "2025-10-09T23:00:00Z", 6 * 60, skip={150})
        report = self.check()
        native, base = self.by_role(report)["native"], self.by_role(report)["base"]
        self.assertEqual(
            self.missing_opens(native, HOUR_MS),
            [ms("2025-10-07T00:00:00Z") + k * HOUR_MS for k in (30, 31, 32, 60)],
        )
        self.assertEqual([r["bars"] for r in native["missing"]], [3, 1])
        self.assertEqual(base["missing_bars"], 1)
        self.assertEqual(report["missing_total_bars"], 5)
        self.assertEqual(report["missing_series"], 2)

    def test_series_absent_means_the_whole_window_is_missing(self) -> None:
        report = self.check()
        native, base = self.by_role(report)["native"], self.by_role(report)["base"]
        self.assertEqual(native["missing_bars"], 50)
        self.assertEqual(native["existing_bars"], 0)
        self.assertEqual(len(native["missing"]), 1)
        # base: from 01:00 (the open 1-hour bucket) to 03:30
        self.assertEqual(base["missing_bars"], 150)
        self.assertEqual(report["missing_total_bars"], 200)
        self.assertTrue(report["auto_download"])  # 200 klines, below the threshold
        self.assertEqual(report["auto_download_max_klines"], coverage.AUTO_DOWNLOAD_MAX_KLINES)
        self.assertEqual(report["estimated_requests"], 2)

    def test_the_threshold(self) -> None:
        # the mechanism at a small limit (the real one, 600,000, is tested in test_backtest_data.py)
        with mock.patch.object(coverage, "AUTO_DOWNLOAD_MAX_KLINES", 2000):
            info = compiled(load("mtf_native_warmup")).info
            small = coverage.check(
                self.dir,
                info,
                "backtest",
                ms("2025-10-10T01:30:00Z"),
                ms("2025-10-11T00:00:00Z"),
                self.NOW,
            )
            self.assertEqual(
                small["missing_total_bars"], 1430
            )  # a day of 1-minute bars + the klines
            self.assertTrue(small["auto_download"])  # at most 2000 klines: no question asked
            big = coverage.check(
                self.dir,
                info,
                "backtest",
                ms("2025-10-10T01:30:00Z"),
                ms("2025-10-14T00:00:00Z"),
                self.NOW,
            )
            self.assertGreater(big["missing_total_bars"], 2000)
            self.assertFalse(big["auto_download"])
            self.assertEqual(
                coverage.check(self.dir, info, "backtest", 5, 5, self.NOW)["applicable"], False
            )

    def test_deploy_lists_only_the_native_series(self) -> None:
        report = self.check("deploy")
        self.assertEqual([s["role"] for s in report["series"]], ["native"])
        self.assertEqual(report["series"][0]["missing_bars"], 50)

    def test_download_bodies_name_exactly_the_missing_series(self) -> None:
        self.write("1-HOUR", "2025-10-07T00:00:00Z", 80)
        report = self.check()
        bodies = coverage.download_bodies(report)
        self.assertEqual([b["interval"] for b in bodies], ["1-MINUTE"])
        body = bodies[0]
        self.assertEqual(body["symbols"], ["BTCUSDT"])
        self.assertEqual(body["product"], "LINEAR")
        self.assertFalse(body["full_refresh"])
        from platform_api.downloader import parse_request

        parsed = parse_request(
            body, now_ms=self.NOW
        )  # accepted by the existing download validation
        self.assertEqual(parsed.interval, "1-MINUTE")


class TestCoverageRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.dir = self.env.config.catalog_dir
        cat = catalog_ops.open_catalog(self.dir)
        cat.write_instruments([INSTRUMENT])

    def strategy(self, graph: dict[str, Any]) -> str:
        r = self.c.post(
            "/api/strategies", json={"name": "native", "graph": graph}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    def body(self, sid: str, **extra: Any) -> dict[str, Any]:
        return {
            "purpose": "backtest",
            "strategy_id": sid,
            "start": "2025-10-10T01:30:00Z",
            "end": "2025-10-10T03:30:00Z",
            **extra,
        }

    def test_check_lists_the_missing_ranges(self) -> None:
        sid = self.strategy(load("mtf_native_warmup"))
        r = self.c.post("/api/coverage/check", json=self.body(sid), headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["instrument_id"], "BTCUSDT-LINEAR.BYBIT")
        self.assertTrue(data["native_warmup"])
        self.assertEqual([s["interval"] for s in data["series"]], ["1-MINUTE", "1-HOUR"])
        hour = data["series"][1]
        self.assertEqual(
            (hour["missing_bars"], hour["start"], hour["end"]),
            (50, "2025-10-07T23:00:00Z", "2025-10-10T01:00:00Z"),
        )
        self.assertEqual(hour["missing"][0]["bars"], 50)
        self.assertEqual(data["missing_total_bars"], 200)
        self.assertTrue(data["auto_download"])

    def test_check_for_a_single_timeframe_strategy_and_overrides(self) -> None:
        sid = self.strategy(load("ema_cross"))
        r = self.c.post(
            "/api/coverage/check",
            json=self.body(sid, interval="5-MINUTE", instrument_id="ETHUSDT-LINEAR.BYBIT"),
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertFalse(data["native_warmup"])
        self.assertEqual(
            [(s["role"], s["interval"]) for s in data["series"]], [("base", "5-MINUTE")]
        )
        self.assertEqual(data["series"][0]["symbol"], "ETHUSDT")
        deploy = self.c.post(
            "/api/coverage/check",
            json={"purpose": "deploy", "strategy_id": sid},
            headers=self.env.mh,
        ).json()
        self.assertFalse(deploy["applicable"])
        self.assertTrue(deploy["complete"])

    def test_check_errors(self) -> None:
        sid = self.strategy(load("mtf_native_warmup"))
        post = lambda b: self.c.post("/api/coverage/check", json=b, headers=self.env.mh)  # noqa: E731
        self.assertEqual(post({"purpose": "backtest", "strategy_id": sid}).status_code, 422)
        self.assertEqual(post(self.body("nope")).status_code, 404)
        self.assertEqual(post({**self.body(sid), "start": "yesterday"}).status_code, 422)
        self.assertEqual(post({**self.body(sid), "extra": 1}).status_code, 422)
        self.assertEqual(post({**self.body(sid), "version": 99}).status_code, 404)
        anon = self.c.post(
            "/api/coverage/check", json=self.body(sid), headers={"Origin": "http://localhost"}
        )
        self.assertIn(anon.status_code, (401, 403))

    def test_download_starts_one_job_per_missing_series_and_never_twice(self) -> None:
        sid = self.strategy(load("mtf_native_warmup"))
        gate = threading.Event()
        calls: list[Any] = []

        async def fake_run(request, catalog, base, progress, cancelled, client=None):  # type: ignore[no-untyped-def]
            calls.append(request)
            while not gate.is_set():
                await asyncio.sleep(0.01)
            return {"BTCUSDT": {"bars_fetched": 1, "bars_added": 1}}

        with mock.patch("platform_api.data_jobs.run_download", fake_run):
            r = self.c.post("/api/coverage/download", json=self.body(sid), headers=self.env.mh)
            self.assertEqual(r.status_code, 202, r.text)
            data = r.json()
            self.assertEqual([j["interval"] for j in data["jobs"]], ["1-MINUTE", "1-HOUR"])
            self.assertFalse(any(j["reused"] for j in data["jobs"]))
            self.assertEqual(data["report"]["missing_total_bars"], 200)
            first_ids = [j["id"] for j in data["jobs"]]
            # a second click while they run reuses them
            again = self.c.post("/api/coverage/download", json=self.body(sid), headers=self.env.mh)
            self.assertEqual([j["id"] for j in again.json()["jobs"]], first_ids)
            self.assertTrue(all(j["reused"] for j in again.json()["jobs"]))
            deadline = time.time() + 5
            while time.time() < deadline and not calls:
                time.sleep(0.02)
            jobs = self.c.get("/api/data/jobs").json()["jobs"]
            self.assertEqual({j["params"]["interval"] for j in jobs}, {"1-MINUTE", "1-HOUR"})
            hour = next(j for j in jobs if j["params"]["interval"] == "1-HOUR")
            self.assertEqual(hour["params"]["symbols"], ["BTCUSDT"])
            self.assertEqual(hour["params"]["product"], "LINEAR")
            self.assertEqual(hour["params"]["start"], "2025-10-07T23:00:00Z")
            self.assertEqual(hour["params"]["end"], "2025-10-10T01:00:00Z")
            gate.set()
            deadline = time.time() + 5
            while time.time() < deadline:
                states = {self.c.get(f"/api/data/jobs/{i}").json()["state"] for i in first_ids}
                if states == {"completed"}:
                    break
                time.sleep(0.05)
            self.assertEqual(states, {"completed"})

    def test_download_with_nothing_missing_starts_nothing(self) -> None:
        sid = self.strategy(load("mtf_native_warmup"))
        cat = catalog_ops.open_catalog(self.dir)
        for interval, first, count in (
            ("1-HOUR", "2025-10-07T00:00:00Z", 80),
            ("1-MINUTE", "2025-10-09T23:00:00Z", 6 * 60),
        ):
            bars = fixtures.make_bars(
                INSTRUMENT, count, interval=interval, start_ns=ms(first) * 1_000_000
            )
            with catalog_ops.write_lock(self.dir):
                catalog_ops.merge_bars(self.dir, cat, str(bars[0].bar_type), bars)
        r = self.c.post("/api/coverage/download", json=self.body(sid), headers=self.env.mh)
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.json()["jobs"], [])
        self.assertTrue(r.json()["report"]["complete"])
        self.assertEqual(self.c.get("/api/data/jobs").json()["jobs"], [])

    def test_the_client_cannot_choose_the_windows(self) -> None:
        sid = self.strategy(load("mtf_native_warmup"))
        r = self.c.post(
            "/api/coverage/download", json={**self.body(sid), "windows": [1]}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 422)


def _unused() -> None:  # keep the imports honest for the linter
    _ = (datetime, UTC, timedelta)


if __name__ == "__main__":
    unittest.main()
