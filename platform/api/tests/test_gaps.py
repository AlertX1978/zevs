"""
Patch D1 tests: gap-only downloads (edges, internal holes, alignment, exchange gaps, full refresh).
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from platform_api import catalog_ops, downloader, gaps
from platform_api.compiler.registry import INTERVAL_SECONDS
from platform_worker import fixtures

from .helpers import FakeRedis, logged_in_env
from .test_data import FakeBybit, client_for

INSTRUMENT = fixtures.make_instrument()


def klines(step_ms: int, first_idx: int, last_idx: int, skip: set[int] = frozenset()) -> list:  # type: ignore[assignment]
    """
    Kline rows for bar indices first..last (open = idx * step), minus `skip`.
    """
    return [
        [str(i * step_ms), "100.0", "101.0", "99.0", "100.5", "1.5", "150"]
        for i in range(first_idx, last_idx + 1)
        if i not in skip
    ]


class TestPureGapDetection(unittest.TestCase):
    STEP = 60_000

    def test_complete(self) -> None:
        plan = gaps.plan_from_indices(10, 19, list(range(10, 20)), self.STEP)
        self.assertEqual((plan.expected_bars, plan.existing_bars, plan.missing), (10, 10, ()))

    def test_empty_catalog(self) -> None:
        plan = gaps.plan_from_indices(10, 19, [], self.STEP)
        self.assertEqual(plan.missing, (gaps.MissingRange(10 * self.STEP, 19 * self.STEP, 10),))
        self.assertEqual(plan.missing_bars, 10)

    def test_edges_and_internal_holes(self) -> None:
        present = [13, 14, 15, 18, 19, 25, 40]  # 40 is outside the window, 25 inside
        plan = gaps.plan_from_indices(10, 29, present, self.STEP)
        spans = [(r.first_open_ms // self.STEP, r.last_open_ms // self.STEP) for r in plan.missing]
        self.assertEqual(spans, [(10, 12), (16, 17), (20, 24), (26, 29)])
        self.assertEqual(plan.existing_bars, 6)
        self.assertEqual(plan.missing_bars, 3 + 2 + 5 + 4)
        self.assertEqual(plan.missing_bars + plan.existing_bars, plan.expected_bars)

    def test_single_bar_hole(self) -> None:
        plan = gaps.plan_from_indices(0, 4, [0, 1, 3, 4, 3, 3], self.STEP)
        self.assertEqual([r.bars for r in plan.missing], [1])
        self.assertEqual(plan.missing[0].first_open_ms, 2 * self.STEP)

    def test_ranges_from_indices(self) -> None:
        got = gaps.ranges_from_indices([5, 3, 4, 9, 9, 12], self.STEP)
        self.assertEqual(
            [(r.first_open_ms // self.STEP, r.bars) for r in got], [(3, 3), (9, 1), (12, 1)]
        )
        self.assertEqual(gaps.ranges_from_indices([], self.STEP), ())

    def test_expected_window_alignment_all_intervals(self) -> None:
        for interval, secs in INTERVAL_SECONDS.items():
            step = secs * 1000
            with self.subTest(interval=interval):
                base = 1_700_000_000_000 // step * step
                # start/end unaligned: first open >= start, last open <= end
                win = gaps.expected_window(base + 1, base + 5 * step + 1, step, 2**62)
                self.assertEqual(win, (base // step + 1, base // step + 5))
                # aligned boundaries are inclusive on both ends (as fetch_klines asks Bybit)
                win = gaps.expected_window(base, base + 3 * step, step, 2**62)
                self.assertEqual(win, (base // step, base // step + 3))
                # a still-forming bar is not expected
                win = gaps.expected_window(base, base + 3 * step, step, base + 3 * step + 1)
                self.assertEqual(win, (base // step, base // step + 2))
                # shorter than one bar -> nothing
                self.assertIsNone(gaps.expected_window(base + 1, base + step - 1, step, 2**62))

    def test_describe_and_summary(self) -> None:
        rng = (gaps.MissingRange(0, 60_000, 2),)
        self.assertEqual(
            gaps.describe_ranges(rng, 60_000),
            [{"start": "1970-01-01T00:00:00Z", "end": "1970-01-01T00:02:00Z", "bars": 2}],
        )
        self.assertIn("already complete", gaps.summarize_symbol("X", {"already_complete": True}))
        text = gaps.summarize_symbol(
            "X",
            {
                "bars_added": 3,
                "bars_fetched": 3,
                "missing_ranges_found": 2,
                "still_missing_bars": 4,
            },
        )
        self.assertIn("4 bars still missing: Bybit returned no data for these ranges", text)
        self.assertEqual(gaps.summarize_symbol("X", {"bars_added": 1}), "X: +1 bars (0 fetched)")


class TestParseFullRefresh(unittest.TestCase):
    base = {
        "symbols": ["BTCUSDT"],
        "start": "2026-10-01T00:00:00Z",
        "end": "2026-10-02T00:00:00Z",
    }

    def test_default_false_and_explicit(self) -> None:
        now = int(time.time() * 1000)
        self.assertFalse(downloader.parse_request(self.base, now).full_refresh)
        self.assertFalse(
            downloader.parse_request({**self.base, "full_refresh": None}, now).full_refresh
        )
        self.assertTrue(
            downloader.parse_request({**self.base, "full_refresh": True}, now).full_refresh
        )

    def test_rejects_non_boolean(self) -> None:
        for bad in ("yes", 1, "false", [], {}):
            with self.subTest(bad=bad), self.assertRaises(downloader.DownloadError):
                downloader.parse_request(
                    {**self.base, "full_refresh": bad}, int(time.time() * 1000)
                )


class TestGapDownloads(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.catalog = Path(self.tmp.name) / "catalog"
        self.instrument_calls = 0
        self.progress: list[tuple[float, str]] = []

        async def fake_instrument(product: str, symbol: str) -> Any:
            self.instrument_calls += 1
            return INSTRUMENT

        patcher = mock.patch.object(downloader, "fetch_instrument", fake_instrument)
        patcher.start()
        self.addCleanup(patcher.stop)
        # a base index safely in the past, aligned for every interval used below
        self.base = (int(time.time()) // 86400 - 20) * 86400 // 60  # in 1-minute units

    def request(
        self, first: int, last: int, interval: str = "1-MINUTE", full: bool = False
    ) -> downloader.DownloadRequest:
        step = INTERVAL_SECONDS[interval] * 1000
        return downloader.DownloadRequest(
            ("BTCUSDT",), "LINEAR", interval, first * step, last * step, full
        )

    async def run_dl(
        self, server: FakeBybit, req: downloader.DownloadRequest, cancelled: Any = lambda: False
    ) -> dict[str, Any]:
        async with client_for(server) as client:
            out = await downloader.run_download(
                req, self.catalog, "x", lambda f, m: self.progress.append((f, m)), cancelled, client
            )
        return out["BTCUSDT"]

    def stored(self, interval: str = "1-MINUTE") -> int:
        catalog_ops._COUNT_CACHE.clear()  # the cache is keyed by file intervals only
        bt = f"BTCUSDT-LINEAR.BYBIT-{interval}-LAST-EXTERNAL"
        return next(
            (
                b["rows"]
                for b in catalog_ops.list_catalog(self.catalog)["bar_types"]
                if b["bar_type"] == bt
            ),
            0,
        )

    async def test_empty_catalog_fetches_everything(self) -> None:
        b = self.base
        server = FakeBybit(klines(60_000, b, b + 299))
        res = await self.run_dl(server, self.request(b, b + 299))
        self.assertEqual((res["existing_bars"], res["missing_ranges_found"]), (0, 1))
        self.assertEqual(
            (res["missing_bars_found"], res["bars_fetched"], res["bars_added"]), (300, 300, 300)
        )
        self.assertEqual((res["still_missing_bars"], res["already_complete"]), (0, False))
        self.assertEqual(res["mode"], "gaps_only")
        self.assertEqual(self.instrument_calls, 1)

    async def test_complete_period_makes_no_bybit_calls(self) -> None:
        b = self.base
        await self.run_dl(FakeBybit(klines(60_000, b, b + 99)), self.request(b, b + 99))
        calls = self.instrument_calls
        idle = FakeBybit(klines(60_000, b, b + 99))
        res = await self.run_dl(idle, self.request(b, b + 99))
        self.assertTrue(res["already_complete"])
        self.assertEqual(
            (res["existing_bars"], res["missing_bars_found"], res["bars_fetched"]), (100, 0, 0)
        )
        self.assertEqual(idle.requests, [])
        self.assertEqual(self.instrument_calls, calls)  # no instrument fetch either
        self.assertEqual(self.stored(), 100)

    async def test_edges_and_internal_hole_requested_exactly(self) -> None:
        b = self.base
        full = klines(60_000, b, b + 299)
        # seed the catalog with 100..199 but without 140..144 (a hole)
        await self.run_dl(
            FakeBybit(klines(60_000, b + 100, b + 199, set(range(b + 140, b + 145)))),
            self.request(b + 100, b + 199),
        )
        self.assertEqual(self.stored(), 95)
        calls = self.instrument_calls
        server = FakeBybit(full)
        res = await self.run_dl(server, self.request(b, b + 299))
        # edges and the hole are within 1000 bars: one window, stored bars are skipped by the merge
        self.assertEqual(
            [(int(r["start"]), int(r["end"])) for r in server.requests],
            [(b * 60_000, (b + 299) * 60_000)],
        )
        self.assertEqual((res["existing_bars"], res["missing_ranges_found"]), (95, 3))
        self.assertEqual((res["bars_fetched"], res["bars_added"]), (300, 205))
        self.assertEqual(res["still_missing_bars"], 0)
        self.assertEqual(self.instrument_calls, calls)  # instrument reused from the catalog
        self.assertEqual(self.stored(), 300)

    async def test_exchange_gap_reported_and_requested_again(self) -> None:
        b = self.base
        gap = set(range(b + 30, b + 40))
        server = FakeBybit(klines(60_000, b, b + 99, gap))
        first = await self.run_dl(server, self.request(b, b + 99))
        self.assertEqual(
            (first["bars_added"], first["still_missing_bars"], first["still_missing_ranges"]),
            (90, 10, 1),
        )
        self.assertEqual(first["still_missing"][0]["bars"], 10)
        again_server = FakeBybit(klines(60_000, b, b + 99, gap))
        again = await self.run_dl(again_server, self.request(b, b + 99))
        self.assertEqual(
            [(int(r["start"]), int(r["end"])) for r in again_server.requests],
            [((b + 30) * 60_000, (b + 39) * 60_000)] * 2,  # an empty answer is asked once more
        )
        self.assertEqual(
            (again["bars_fetched"], again["bars_added"], again["still_missing_bars"]), (0, 0, 10)
        )
        self.assertFalse(again["already_complete"])
        # the exchange later delivers the candles: only the hole is fetched and healed
        healed = await self.run_dl(FakeBybit(klines(60_000, b, b + 99)), self.request(b, b + 99))
        self.assertEqual(
            (healed["bars_fetched"], healed["bars_added"], healed["still_missing_bars"]),
            (10, 10, 0),
        )
        self.assertEqual(self.stored(), 100)

    async def test_full_refresh_refetches_whole_period(self) -> None:
        b = self.base
        rows = klines(60_000, b, b + 99)
        await self.run_dl(FakeBybit(rows), self.request(b, b + 99))
        calls = self.instrument_calls
        server = FakeBybit(rows)
        res = await self.run_dl(server, self.request(b, b + 99, full=True))
        self.assertEqual(res["mode"], "full_refresh")
        self.assertEqual(
            (res["bars_fetched"], res["bars_added"], res["still_missing_bars"]), (100, 0, 0)
        )
        self.assertEqual(
            [(int(r["start"]), int(r["end"])) for r in server.requests],
            [(b * 60_000, (b + 99) * 60_000)],
        )
        self.assertEqual(self.instrument_calls, calls + 1)  # definition refreshed
        self.assertEqual(self.stored(), 100)

    async def test_nearby_holes_share_one_request(self) -> None:
        b = self.base
        rows = klines(60_000, b, b + 499)
        holes = {b + 10, b + 11, b + 200, b + 450}
        await self.run_dl(FakeBybit(klines(60_000, b, b + 499, holes)), self.request(b, b + 499))
        self.assertEqual(self.stored(), 496)
        server = FakeBybit(rows)
        res = await self.run_dl(server, self.request(b, b + 499))
        self.assertEqual(len(server.requests), 1)
        self.assertEqual(res["missing_ranges_found"], 3)
        self.assertEqual(res["fetch_windows"], 1)
        self.assertEqual((res["bars_added"], res["still_missing_bars"]), (4, 0))
        self.assertEqual(self.stored(), 500)  # no duplicates despite re-fetched stored bars

    async def test_far_holes_use_separate_windows(self) -> None:
        b = self.base
        holes = {b + 10, b + 2500}
        await self.run_dl(FakeBybit(klines(60_000, b, b + 2999, holes)), self.request(b, b + 2999))
        server = FakeBybit(klines(60_000, b, b + 2999))
        res = await self.run_dl(server, self.request(b, b + 2999))
        self.assertEqual(res["fetch_windows"], 2)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(res["bars_added"], 2)

    async def test_windowed_exchange_gap_reported_exactly(self) -> None:
        b = self.base
        holes = {b + 10, b + 20, b + 30}
        await self.run_dl(FakeBybit(klines(60_000, b, b + 99, holes)), self.request(b, b + 99))
        # exchange delivers only one of the three
        res = await self.run_dl(
            FakeBybit(klines(60_000, b, b + 99, {b + 10, b + 30})), self.request(b, b + 99)
        )
        self.assertEqual(
            (res["bars_added"], res["still_missing_bars"], res["still_missing_ranges"]), (1, 2, 2)
        )

    async def test_exchange_gap_only_does_not_write(self) -> None:
        b = self.base
        await self.run_dl(FakeBybit(klines(60_000, b, b + 49)), self.request(b, b + 49))
        before = (self.catalog / "data").stat().st_mtime
        res = await self.run_dl(
            FakeBybit(klines(60_000, b, b + 99, set(range(b + 50, b + 100)))),
            self.request(b, b + 99),
        )
        self.assertEqual(
            (res["bars_fetched"], res["bars_added"], res["still_missing_bars"]), (0, 0, 50)
        )
        self.assertFalse(res["instrument_written"])
        self.assertEqual((self.catalog / "data").stat().st_mtime, before)
        self.assertEqual(self.stored(), 50)

    async def test_exchange_gap_on_empty_catalog_creates_nothing(self) -> None:
        res = await self.run_dl(FakeBybit([]), self.request(self.base, self.base + 9))
        self.assertEqual((res["bars_added"], res["still_missing_bars"]), (0, 10))
        self.assertFalse(self.catalog.exists())

    async def test_full_refresh_survives_planner_failure(self) -> None:
        b = self.base
        server = FakeBybit(klines(60_000, b, b + 99))
        with mock.patch.object(downloader, "plan_gaps", side_effect=RuntimeError("boom")):
            res = await self.run_dl(server, self.request(b, b + 99, full=True))
            self.assertEqual((res["bars_fetched"], res["bars_added"]), (100, 100))
            self.assertEqual(self.stored(), 100)
            with self.assertRaises(RuntimeError):  # gap-only stays strict
                await self.run_dl(server, self.request(b, b + 99))

    async def test_no_closed_bar_is_not_reported_complete(self) -> None:
        step = 86_400_000
        today = int(time.time() * 1000) // step * step
        res = await self.run_dl(
            FakeBybit([]),
            downloader.DownloadRequest(
                ("BTCUSDT",), "LINEAR", "1-DAY", today, int(time.time() * 1000)
            ),
        )
        self.assertTrue(res["no_closed_bars"])
        self.assertFalse(res["already_complete"])
        self.assertIn("no completed bar", gaps.summarize_symbol("X", res))

    async def test_pagination_per_range(self) -> None:
        b = self.base
        server = FakeBybit(klines(60_000, b, b + 2499))
        res = await self.run_dl(server, self.request(b, b + 2499))
        self.assertEqual(res["bars_added"], 2500)
        self.assertEqual(len(server.requests), 3)

    async def test_alignment_for_every_interval(self) -> None:
        for interval, secs in INTERVAL_SECONDS.items():
            with self.subTest(interval=interval):
                step = secs * 1000
                b = (int(time.time()) // 86400 - 40) * 86400_000 // step
                n = 40
                skip = {b + 10, b + 11}
                seed = FakeBybit(klines(step, b, b + n - 1, skip))
                req = self.request(b, b + n - 1, interval)
                first = await self.run_dl(seed, req)
                self.assertEqual((first["bars_added"], first["still_missing_bars"]), (n - 2, 2))
                server = FakeBybit(klines(step, b, b + n - 1))
                res = await self.run_dl(server, req)
                self.assertEqual(
                    [(int(r["start"]), int(r["end"])) for r in server.requests],
                    [((b + 10) * step, (b + 11) * step)],
                )
                self.assertEqual((res["bars_added"], res["still_missing_bars"]), (2, 0))
                self.assertEqual(self.stored(interval), n)

    async def test_unfinished_bar_not_counted_missing(self) -> None:
        step = 60_000
        now_idx = int(time.time() * 1000) // step
        res = await self.run_dl(
            FakeBybit(klines(step, now_idx - 5, now_idx)),
            downloader.DownloadRequest(
                ("BTCUSDT",), "LINEAR", "1-MINUTE", (now_idx - 5) * step, now_idx * step
            ),
        )
        # the forming bar (index now_idx) is neither expected nor fetched
        self.assertEqual((res["expected_bars"], res["still_missing_bars"]), (5, 0))
        self.assertEqual(res["bars_added"], 5)

    async def test_cancel_stops_before_write(self) -> None:
        b = self.base
        with self.assertRaises(downloader.DownloadError):
            await self.run_dl(
                FakeBybit(klines(60_000, b, b + 9)), self.request(b, b + 9), lambda: True
            )
        self.assertEqual(self.stored(), 0)

    async def test_planning_does_not_create_catalog_dir(self) -> None:
        plan, instrument = await asyncio.to_thread(
            gaps.plan_gaps,
            self.catalog,
            "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
            "BTCUSDT-LINEAR.BYBIT",
            60,
            0,
            600_000,
            2**60,
        )
        self.assertEqual((plan.existing_bars, plan.missing_bars, instrument), (0, 11, None))
        self.assertFalse(self.catalog.exists())


class TestJobSummary(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env(redis=FakeRedis())
        self.addCleanup(self.env.close)
        self.c = self.env.client

    def post(self, **extra: Any) -> dict[str, Any]:
        seen: dict[str, Any] = {}

        async def fake_run(request, catalog, base, progress, cancelled, client=None):  # type: ignore[no-untyped-def]
            seen["full"] = request.full_refresh
            return {
                "BTCUSDT": {
                    "already_complete": False,
                    "bars_fetched": 3,
                    "bars_added": 3,
                    "missing_ranges_found": 2,
                    "still_missing_bars": 5,
                }
            }

        body = {
            "symbols": ["BTCUSDT"],
            "start": "2026-10-01T00:00:00Z",
            "end": "2026-10-02T00:00:00Z",
            **extra,
        }
        with mock.patch("platform_api.data_jobs.run_download", fake_run):
            r = self.c.post("/api/data/download", json=body, headers=self.env.mh)
            if r.status_code != 202:
                return {"status": r.status_code}
            job_id = r.json()["id"]
            for _ in range(100):
                state = self.c.get(f"/api/data/jobs/{job_id}").json()
                if state["state"] in ("completed", "failed"):
                    break
                time.sleep(0.05)
        state["seen"] = seen
        return state

    def test_summary_message_and_flag(self) -> None:
        state = self.post(full_refresh=True)
        self.assertEqual(state["state"], "completed", state)
        self.assertTrue(state["seen"]["full"])
        self.assertTrue(state["params"]["full_refresh"])
        self.assertIn("5 bars still missing: Bybit returned no data", state["message"])
        self.assertFalse(self.post()["seen"]["full"])

    def test_bad_flag_rejected(self) -> None:
        self.assertEqual(self.post(full_refresh="yes")["status"], 422)
