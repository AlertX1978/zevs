"""
Patch D66: funding payments, resting limit orders and stop entries in Realistic backtests, the API side. No network:
Bybit is a mock transport (a test that would reach it fails loudly).

* the funding history (`platform_api/funding.py`): paging (limit 200, newest first), the `startTime` rule, merge with the
  stored rows, only the missing range fetched, the interval read from the rows (8 h, 4 h, 1 h), a hole, no data at all,
  Bybit unreachable, counts far above the page cap;
* the request: `funding` and `limit_fill` (strict, realistic only), what the job file carries and what the backtester has
  to list for it, the funding rows reaching the job in the phase `downloading_data`, a job that never fails because
  of funding;
* an older backtester: the job completes and the result names what was NOT applied, never claims it;
* the comparison of a deployment: demo without funding, mainnet with it, slippage unchanged, stop entries left out;
"""

from __future__ import annotations

import asyncio
import json
import socket
import time
import unittest
from typing import Any
from unittest import mock

import httpx

from platform_api import backtests as backtests_module
from platform_api import comparison
from platform_api import funding as funding_mod
from platform_api.db import Database
from platform_api.downloader import DownloadError
from platform_worker import fixtures, realistic

from .helpers import logged_in_env
from .test_api import golden_graph
from .test_d64_realistic_api import (
    END,
    MIN_MS,
    START,
    START_MS,
    beat,
    series,
    write,
)
from .test_d65_comparison import bt_row, live_row, report
from .test_d65_comparison_api import Base as ComparisonBase
from .test_data import INSTRUMENT

HOUR = 3_600_000
NOW = 1_800_000_000_000  # a "now" far after every period used here
_real_connect = socket.socket.connect
ALL_FEATURES = list(realistic.FEATURES)


def setUpModule() -> None:  # noqa: N802 - unittest hook
    def guarded(self: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) else None
        if host is not None and host not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError(f"test tried to reach the network: {address!r}")
        return _real_connect(self, address)

    patcher = mock.patch.object(socket.socket, "connect", guarded)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def grid(start_ms: int, end_ms: int, hours: float) -> list[int]:
    """
    The funding times of a coin that charges every `hours` hours (aligned to the epoch: 00:00, 08:00, 16:00 for 8 h).
    """
    step = int(hours * HOUR)
    first = -(-start_ms // step) * step
    return list(range(first, end_ms + 1, step))


class FakeFunding:
    """
    A mock transport that answers `GET /v5/market/funding/history` like Bybit: both `startTime` and `endTime` are
    required (an answer with an error code otherwise), at most 200 rows, newest first.
    """

    def __init__(
        self,
        times: list[int],
        rate: float = 0.0001,
        fail: Exception | None = None,
        error_code: int | None = None,
    ) -> None:
        self.times = sorted(times)
        self.rate = rate
        self.fail = fail
        self.error_code = error_code
        self.requests: list[dict[str, str]] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != funding_mod.PATH:
            return httpx.Response(404, json={})
        params = dict(request.url.params)
        self.requests.append(params)
        if self.fail is not None:
            raise self.fail
        if self.error_code is not None:
            return httpx.Response(
                200, json={"retCode": self.error_code, "retMsg": "nope", "result": {}}
            )
        if "startTime" not in params or "endTime" not in params:
            return httpx.Response(
                200, json={"retCode": 10001, "retMsg": "startTime alone is an error", "result": {}}
            )
        start, end, limit = int(params["startTime"]), int(params["endTime"]), int(params["limit"])
        assert limit <= 200 and params["category"] == "linear" and params["symbol"]
        rows = sorted((t for t in self.times if start <= t <= end), reverse=True)[:limit]
        body = [
            {
                "symbol": params["symbol"],
                "fundingRate": f"{self.rate:.8f}",
                "fundingRateTimestamp": str(t),
            }
            for t in rows
        ]
        return httpx.Response(
            200,
            json={"retCode": 0, "retMsg": "OK", "result": {"category": "linear", "list": body}},
        )


def service(fake: FakeFunding) -> funding_mod.FundingService:
    client = httpx.AsyncClient(base_url="https://api.test", transport=fake.transport())
    return funding_mod.FundingService(Database(":memory:"), client)


_real_sleep = asyncio.sleep


async def _fast_sleep(delay: float = 0, result: Any = None) -> Any:
    """
    A sleep that still yields to the event loop (a mock that returns at once would starve every polling loop).
    """
    await _real_sleep(0)
    return result


def fast_sleep() -> Any:
    return mock.patch("asyncio.sleep", new=_fast_sleep)


class TestTheHistoryFetch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        patcher = fast_sleep()
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_pages_of_200_newest_first_with_both_times_every_time(self) -> None:
        start, end = NOW - 90 * 24 * HOUR, NOW
        times = grid(start, end, 1)  # 2,161 rows: 11 pages
        fake = FakeFunding(times)
        client = httpx.AsyncClient(base_url="https://api.test", transport=fake.transport())
        rows, short = await funding_mod.fetch_history(
            client, "linear", "BTCUSDT", start, end, lambda: False
        )
        self.assertIsNone(short)
        self.assertEqual([t for t, _ in rows], times)
        self.assertEqual(len(fake.requests), 11)
        for params in fake.requests:  # `startTime` alone is an error: never sent alone
            self.assertIn("startTime", params)
            self.assertIn("endTime", params)
            self.assertEqual(params["limit"], "200")
        ends = [int(p["endTime"]) for p in fake.requests]
        self.assertEqual(ends, sorted(ends, reverse=True))  # backwards in time
        self.assertEqual(len(set(ends)), len(ends))

    async def test_a_request_with_only_a_start_is_an_error_at_bybit(self) -> None:
        fake = FakeFunding([NOW])
        client = httpx.AsyncClient(base_url="https://api.test", transport=fake.transport())
        with self.assertRaises(DownloadError):
            await funding_mod._get_json(
                client, funding_mod.PATH, {"category": "linear", "symbol": "X", "startTime": 1}
            )

    async def test_270_days_of_one_hour_funding_come_in_many_pages(self) -> None:
        start, end = NOW - 270 * 24 * HOUR, NOW
        times = grid(start, end, 1)
        self.assertGreater(len(times), 6_000)
        fake = FakeFunding(times)
        client = httpx.AsyncClient(base_url="https://api.test", transport=fake.transport())
        rows, short = await funding_mod.fetch_history(
            client, "linear", "BTCUSDT", start, end, lambda: False
        )
        self.assertIsNone(short)
        self.assertEqual(len(rows), len(times))
        self.assertEqual(len(fake.requests), -(-len(times) // 200))

    async def test_a_history_far_over_the_page_cap_stops_and_says_where(self) -> None:
        start, end = NOW - 2_000 * 24 * HOUR, NOW
        times = grid(start, end, 1)  # 48,001 rows: far over 20,000
        fake = FakeFunding(times)
        client = httpx.AsyncClient(base_url="https://api.test", transport=fake.transport())
        rows, short = await funding_mod.fetch_history(
            client, "linear", "BTCUSDT", start, end, lambda: False
        )
        self.assertEqual(len(fake.requests), funding_mod.MAX_PAGES)
        self.assertEqual(len(rows), funding_mod.MAX_ROWS)
        self.assertEqual(short, rows[0][0])  # what is older than the oldest row got is missing

    async def test_a_cancel_stops_the_loop(self) -> None:
        fake = FakeFunding(grid(NOW - 100 * HOUR, NOW, 1))
        client = httpx.AsyncClient(base_url="https://api.test", transport=fake.transport())
        with self.assertRaises(DownloadError):
            await funding_mod.fetch_history(
                client, "linear", "BTCUSDT", NOW - 100 * HOUR, NOW, lambda: True
            )
        self.assertEqual(fake.requests, [])


class TestTheStoredHistory(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        patcher = fast_sleep()
        patcher.start()
        self.addCleanup(patcher.stop)

    async def ensure(self, svc: Any, start: int, end: int) -> funding_mod.Funding:
        return await svc.ensure("BTCUSDT", "LINEAR", start, end, NOW)

    async def test_the_interval_is_read_from_the_rows_8_4_and_1_hours(self) -> None:
        start, end = NOW - 30 * 24 * HOUR, NOW - 24 * HOUR
        for hours in (8, 4, 1):
            times = grid(start - 12 * HOUR, end, hours)
            fake = FakeFunding(times)
            got = await self.ensure(service(fake), start, end)
            self.assertEqual(got.uncovered, [], hours)
            self.assertEqual(got.covered, (start, end), hours)
            self.assertEqual([t for t, _ in got.rows], [t for t in times if t >= start], hours)
            self.assertAlmostEqual(got.rows[0][1], 0.0001)

    async def test_only_the_missing_range_is_fetched_and_the_rest_is_kept(self) -> None:
        start, end = NOW - 20 * 24 * HOUR, NOW - 10 * 24 * HOUR
        fake = FakeFunding(grid(NOW - 40 * 24 * HOUR, NOW, 8))
        svc = service(fake)
        first = await self.ensure(svc, start, end)
        fetched = len(fake.requests)
        self.assertGreater(fetched, 0)
        again = await self.ensure(svc, start, end)
        self.assertEqual(len(fake.requests), fetched)  # nothing asked twice
        self.assertEqual(again.rows, first.rows)
        # the same period, later end: only the new part is asked for
        await self.ensure(svc, start, end + 5 * 24 * HOUR)
        new = fake.requests[fetched:]
        self.assertTrue(new)
        for params in new:
            self.assertGreater(int(params["endTime"]), end)
            self.assertGreaterEqual(int(params["startTime"]), end - 1)
        # and an earlier start: only the older part
        mark = len(fake.requests)
        await self.ensure(svc, start - 5 * 24 * HOUR, end)
        for params in fake.requests[mark:]:
            self.assertLess(int(params["endTime"]), start - 12 * HOUR + 1)

    async def test_the_stored_rows_survive_in_the_database(self) -> None:
        start, end = NOW - 5 * 24 * HOUR, NOW - 24 * HOUR
        fake = FakeFunding(grid(NOW - 10 * 24 * HOUR, NOW, 8), rate=0.00025)
        svc = service(fake)
        await self.ensure(svc, start, end)
        stored = svc.stored("BTCUSDT", start, end)
        self.assertEqual(len(stored), len(grid(start, end, 8)))
        self.assertAlmostEqual(stored[0][1], 0.00025)
        self.assertEqual(svc.covered("BTCUSDT")[0][1], end)

    async def test_a_row_bybit_has_not_published_yet_is_fetched_by_the_next_job(self) -> None:
        # 8-hour funding. Job 1 runs 30 s after the funding time T: Bybit does not list T yet.
        t8 = NOW  # a multiple of 8 hours
        start = t8 - 30 * 24 * HOUR
        published = grid(start - 12 * HOUR, t8 - 1, 8)
        fake = FakeFunding(published)
        svc = service(fake)
        first = await svc.ensure("BTCUSDT", "LINEAR", start, t8 + 30_000, t8 + 30_000)
        # row T is due and not published: the job says so (round 3, B4) and is not stamped as covered
        self.assertEqual(first.uncovered, [(t8, t8 + 30_000)])
        self.assertIsNone(first.covered)
        self.assertNotIn(t8, [t for t, _ in first.rows])
        # coverage stops at the newest row received, never at "now"
        self.assertEqual(svc.covered("BTCUSDT")[-1][1], published[-1])
        # later T is published; job 2 runs 20 hours after T
        fake.times = grid(start - 12 * HOUR, t8 + 20 * HOUR, 8)
        before = len(fake.requests)
        second = await svc.ensure("BTCUSDT", "LINEAR", start, t8 + 20 * HOUR, t8 + 20 * HOUR)
        self.assertIn(t8, [t for t, _ in second.rows])  # row T arrived
        self.assertEqual(second.uncovered, [])
        self.assertGreater(len(fake.requests), before)
        for params in fake.requests[before:]:
            self.assertGreater(int(params["endTime"]), published[-1])  # only the tail was asked for
        # a job over the same time later still has the row and no hole
        third = await svc.ensure("BTCUSDT", "LINEAR", start, t8 + 20 * HOUR, t8 + 21 * HOUR)
        self.assertIn(t8, [t for t, _ in third.rows])
        self.assertEqual(third.uncovered, [])

    async def test_b5_a_job_ending_at_a_funding_time_whose_row_is_there_has_no_warning(
        self,
    ) -> None:
        t8 = NOW
        start = t8 - 30 * 24 * HOUR
        fake = FakeFunding(grid(start - 12 * HOUR, t8, 8))  # the row at T is published
        svc = service(fake)
        got = await svc.ensure("BTCUSDT", "LINEAR", start, t8, t8)
        self.assertIn(t8, [t for t, _ in got.rows])
        self.assertEqual(got.uncovered, [])
        self.assertEqual(got.covered, (start, t8))
        # the next job asks only for the part after the newest row
        fake.times = grid(start - 12 * HOUR, t8 + 20 * HOUR, 8)
        before = len(fake.requests)
        later = await svc.ensure("BTCUSDT", "LINEAR", start, t8 + 20 * HOUR, t8 + 20 * HOUR)
        self.assertEqual(later.uncovered, [])
        self.assertGreater(len(fake.requests), before)
        for params in fake.requests[before:]:
            self.assertGreater(
                int(params["startTime"]), t8 - 1
            )  # nothing at or before the newest row again
        # and a job ending 5 minutes after T with the row present is as clean
        again = await service(FakeFunding(grid(start - 12 * HOUR, t8, 8))).ensure(
            "BTCUSDT", "LINEAR", start, t8 + 300_000, t8 + 300_000 - 1
        )
        self.assertEqual(again.uncovered, [])

    async def test_b6_an_old_period_whose_last_row_is_missing_is_reported_from_the_tail_rule(
        self,
    ) -> None:
        # the range is older than 12 hours, so its coverage is recorded whole: only `find_holes` sees the gap
        start = NOW - 10 * 24 * HOUR
        old = [t for t in grid(start - 12 * HOUR, NOW, 8) if t <= NOW - 5 * 24 * HOUR]
        tl = old[-1]
        fake = FakeFunding([t for t in grid(start - 12 * HOUR, NOW, 8) if t != tl])
        got = await service(fake).ensure("BTCUSDT", "LINEAR", start, tl + 5 * 60_000, NOW)
        self.assertEqual(got.uncovered, [(tl, tl + 5 * 60_000)])
        self.assertIsNone(got.covered)

    async def test_c1_a_job_just_after_a_funding_time_without_its_row_warns_for_it(self) -> None:
        t8 = NOW
        start = t8 - 30 * 24 * HOUR
        svc = service(FakeFunding(grid(start - 12 * HOUR, t8 - 1, 8)))
        got = await svc.ensure("BTCUSDT", "LINEAR", start, t8 + 30_000, t8 + 30_000)
        self.assertEqual(got.uncovered, [(t8, t8 + 30_000)])
        self.assertIsNone(got.covered)

    async def test_c2_a_failed_fetch_of_a_due_row_is_not_hidden(self) -> None:
        t8 = NOW
        start = t8 - 30 * 24 * HOUR
        fake = FakeFunding(grid(start - 12 * HOUR, t8 - 1, 8))
        svc = service(fake)
        job1 = await svc.ensure("BTCUSDT", "LINEAR", start, t8 - HOUR, t8 - HOUR)
        self.assertEqual(job1.uncovered, [])  # nothing is due yet
        self.assertEqual(job1.covered, (start, t8 - HOUR))
        down = FakeFunding([], fail=httpx.ConnectError("down"))
        svc.client = httpx.AsyncClient(base_url="https://api.test", transport=down.transport())
        job2 = await svc.ensure("BTCUSDT", "LINEAR", start, t8 + 5 * 60_000, t8 + 5 * 60_000)
        self.assertTrue(job2.error)
        self.assertEqual(job2.uncovered, [(t8, t8 + 5 * 60_000)])  # from T, never dropped
        self.assertIsNone(job2.covered)

    async def test_a_hole_in_the_history_is_named_and_the_rest_counted(self) -> None:
        start, end = NOW - 30 * 24 * HOUR, NOW - 24 * HOUR
        times = grid(start - 12 * HOUR, end, 8)
        gone = times[len(times) // 2]
        got = await self.ensure(service(FakeFunding([t for t in times if t != gone])), start, end)
        self.assertEqual(got.uncovered, [(gone, gone)])
        self.assertIsNone(got.covered)
        self.assertEqual(len(got.rows), len([t for t in times if t >= start and t != gone]))
        self.assertIsNone(got.error)

    async def test_two_missing_rows_in_a_row_are_one_range(self) -> None:
        start, end = NOW - 30 * 24 * HOUR, NOW - 24 * HOUR
        times = grid(start - 12 * HOUR, end, 4)
        mid = len(times) // 2
        got = await self.ensure(service(FakeFunding(times[:mid] + times[mid + 2 :])), start, end)
        self.assertEqual(got.uncovered, [(times[mid], times[mid + 1])])

    async def test_a_coin_that_changed_its_interval_has_no_hole(self) -> None:
        start, end = NOW - 30 * 24 * HOUR, NOW - 24 * HOUR
        middle = start + 15 * 24 * HOUR
        times = grid(start - 12 * HOUR, middle, 8) + grid(middle + 1, end, 4)
        got = await self.ensure(service(FakeFunding(times)), start, end)
        self.assertEqual(got.uncovered, [])

    async def test_no_data_at_all_is_the_whole_period(self) -> None:
        start, end = NOW - 30 * 24 * HOUR, NOW - 24 * HOUR
        got = await self.ensure(service(FakeFunding([])), start, end)
        self.assertEqual(got.rows, [])
        self.assertEqual(got.uncovered, [(start, end)])

    async def test_history_that_starts_late_or_ends_early_leaves_the_edge_uncovered(self) -> None:
        start, end = NOW - 30 * 24 * HOUR, NOW - 24 * HOUR
        times = grid(start - 12 * HOUR, end, 8)
        late = [t for t in times if t > start + 5 * 24 * HOUR]
        got = await self.ensure(service(FakeFunding(late)), start, end)
        self.assertEqual(got.uncovered[0][0], start)
        early = [t for t in times if t < end - 5 * 24 * HOUR]
        got = await self.ensure(service(FakeFunding(early)), start, end)
        self.assertEqual(got.uncovered[-1][1], end)
        self.assertGreaterEqual(got.uncovered[-1][0], end - 5 * 24 * HOUR)

    async def test_bybit_that_cannot_be_reached_is_an_uncovered_period_never_an_error(self) -> None:
        start, end = NOW - 30 * 24 * HOUR, NOW - 24 * HOUR
        for fake in (
            FakeFunding([], fail=httpx.ConnectError("down")),
            FakeFunding([], error_code=10006),
            FakeFunding([], error_code=10001),
        ):
            got = await self.ensure(service(fake), start, end)
            self.assertEqual(got.rows, [], fake.error_code)
            self.assertEqual(got.uncovered, [(start, end)], fake.error_code)
            self.assertTrue(got.error)

    async def test_a_hole_left_by_an_unreachable_bybit_is_fetched_when_it_is_back(self) -> None:
        start, end = NOW - 30 * 24 * HOUR, NOW - 24 * HOUR
        times = grid(start - 12 * HOUR, end, 8)
        down = FakeFunding(times, fail=httpx.ConnectError("down"))
        svc = service(down)
        self.assertTrue((await self.ensure(svc, start, end)).uncovered)
        fake = FakeFunding(times)
        svc.client = httpx.AsyncClient(base_url="https://api.test", transport=fake.transport())
        got = await self.ensure(svc, start, end)
        self.assertEqual(got.uncovered, [])
        self.assertTrue(fake.requests)

    async def test_a_history_far_over_the_cap_is_partly_uncovered_and_says_so(self) -> None:
        start, end = NOW - 2_000 * 24 * HOUR, NOW - 24 * HOUR
        fake = FakeFunding(grid(start - 12 * HOUR, end, 1))
        got = await self.ensure(service(fake), start, end)
        self.assertEqual(len(fake.requests), funding_mod.MAX_PAGES)
        self.assertEqual(len(got.rows), funding_mod.MAX_ROWS)
        self.assertIn("20000", got.error)
        self.assertEqual(got.uncovered[0][0], start)
        self.assertGreater(got.uncovered[0][1], start)

    async def test_an_inverse_contract_is_not_fetched(self) -> None:
        fake = FakeFunding([])
        got = await service(fake).ensure("BTCUSD", "INVERSE", NOW - 10 * HOUR, NOW - HOUR, NOW)
        self.assertEqual(fake.requests, [])
        self.assertIn("inverse", got.error)

    async def test_the_end_is_never_after_now(self) -> None:
        fake = FakeFunding(grid(NOW - 50 * HOUR, NOW + 50 * HOUR, 8))
        got = await service(fake).ensure("BTCUSDT", "LINEAR", NOW - 30 * HOUR, NOW + 40 * HOUR, NOW)
        self.assertTrue(all(int(p["endTime"]) <= NOW for p in fake.requests))
        self.assertTrue(all(t <= NOW for t, _ in got.rows))

    def test_the_job_document_has_the_rows_the_ranges_and_no_python_types(self) -> None:
        doc = funding_mod.Funding(
            rows=[(1000, 0.0001)], uncovered=[(2000, 3000)], covered=None
        ).job_doc()
        self.assertEqual(
            json.loads(json.dumps(doc)),
            {"on": True, "rows": [[1000, 0.0001]], "uncovered": [[2000, 3000]]},
        )

    def test_find_holes_pure_cases(self) -> None:
        start, end = 100 * HOUR, 200 * HOUR
        pad = start - funding_mod.PAD_MS
        times = list(range(pad + HOUR, end + 1, 8 * HOUR))
        self.assertEqual(funding_mod.find_holes(times, start, end, pad), [])
        self.assertEqual(funding_mod.find_holes([], start, end, pad), [(start, end)])
        # a due row missing at the end of an old period (round 4, B6): the tail rule alone reports it
        tl = 150 * HOUR
        upto = list(range(pad + HOUR, tl - 8 * HOUR + 1, 8 * HOUR))
        self.assertEqual(
            funding_mod.find_holes(upto, start, tl + 300_000, pad),
            [(upto[-1] + 8 * HOUR, tl + 300_000)],
        )
        self.assertEqual(funding_mod.missing_in([(0, 10), (20, 30)], 5, 40), [(11, 19), (31, 40)])
        self.assertEqual(funding_mod.merge_ranges([(5, 9), (1, 3), (4, 4)]), [(1, 9)])


# ===================================================================================================
class Base(unittest.TestCase):
    """
    A job started over HTTP with a backtester that has every feature, and a fake Bybit.
    """

    features = ALL_FEATURES
    times: list[int] | None = None

    def setUp(self) -> None:
        # the period is 50 minutes (a 1-hour coin has one funding time in it: 09:00); the history around it
        self.fake = FakeFunding(
            self.times
            if self.times is not None
            else grid(START_MS - 3 * 24 * HOUR, START_MS + 3 * 24 * HOUR, 1)
        )
        sleeper = fast_sleep()
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.env = logged_in_env(public_transport=self.fake.transport())
        self.addCleanup(self.env.close)
        beat(self.env, self.features)
        self.c = self.env.client
        r = self.c.post(
            "/api/strategies",
            json={"name": "S", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        )
        self.sid = r.json()["id"]
        write(
            self.env,
            fixtures.make_bars(INSTRUMENT, 50),
            series("1-MINUTE", START_MS - 5 * MIN_MS, START_MS + 50 * MIN_MS, "MARK"),
        )
        self.st = self.env.app.state.platform

    def start(self, **over: Any) -> Any:
        body = {
            "source": "strategy",
            "strategy_id": self.sid,
            "start": START,
            "end": END,
            "mode": "realistic",
            **over,
        }
        return self.c.post("/api/backtests", json=body, headers=self.env.mh)

    def job_file(self, jid: str) -> dict[str, Any]:
        return json.loads((self.env.config.jobs_dir / "inbox" / f"{jid}.json").read_text())

    def wait_for(self, jid: str, done: Any, seconds: float = 20.0) -> dict[str, Any]:
        deadline = time.monotonic() + seconds
        while True:
            job = self.c.get(f"/api/backtests/{jid}").json()
            if done(job) or time.monotonic() > deadline:
                return job  # type: ignore[no-any-return]
            time.sleep(0.05)

    def queued(self, **over: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """
        Start a job, wait until it leaves the data phase, return `(the job as listed, its job file)`.
        """
        r = self.start(**over)
        self.assertEqual(r.status_code, 202, r.text)
        jid = r.json()["id"]
        job = self.wait_for(jid, lambda j: j["phase"] != "downloading_data")
        self.assertEqual((job["state"], job["phase"]), ("queued", "queued"), job)
        return job, self.job_file(jid)


class TestTheRequestFields(Base):
    def test_the_defaults_are_funding_on_and_limit_orders_through(self) -> None:
        job, file = self.queued()
        self.assertEqual(job["params"]["requested"]["funding"], True)
        self.assertEqual(job["params"]["requested"]["limit_fill"], "through")
        self.assertEqual(file["limit_fill"], "through")
        self.assertTrue(file["funding"]["on"])

    def test_the_switches_are_stored_and_sent(self) -> None:
        job, file = self.queued(funding=False, limit_fill="touch")
        self.assertEqual(
            job["params"]["requested"],
            {"funding": False, "limit_fill": "touch", "rest_entries": []},
        )
        self.assertEqual(file["limit_fill"], "touch")
        self.assertEqual(file["funding"], {"on": False})

    def test_funding_off_asks_bybit_for_nothing(self) -> None:
        self.queued(funding=False)
        self.assertEqual(self.fake.requests, [])

    def test_bad_values_are_refused_strictly(self) -> None:
        for body in (
            {"funding": "yes"},
            {"funding": 1},
            {"funding": "true"},
            {"funding": []},
            {"limit_fill": "near"},
            {"limit_fill": ""},
            {"limit_fill": True},
            {"limit_fill": 1},
        ):
            r = self.start(**body)
            self.assertEqual(r.status_code, 422, body)

    def test_a_fast_job_ignores_both_and_stores_neither(self) -> None:
        r = self.start(mode="fast", funding=False, limit_fill="touch")
        self.assertEqual(r.status_code, 202, r.text)
        jid = r.json()["id"]
        file = self.job_file(jid)
        self.assertNotIn("funding", file)
        self.assertNotIn("limit_fill", file)
        self.assertNotIn("requested", self.c.get(f"/api/backtests/{jid}").json()["params"])
        self.assertEqual(self.fake.requests, [])
        # and a fast job equals the one that said nothing
        plain = self.start(mode="fast").json()["id"]
        a, b = self.job_file(jid), self.job_file(plain)
        for doc in (a, b):
            doc.pop("job_id")
        self.assertEqual(a, b)

    def test_the_default_mode_is_still_fast(self) -> None:
        r = self.c.post(
            "/api/backtests",
            json={"source": "strategy", "strategy_id": self.sid, "start": START, "end": END},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 202, r.text)
        self.assertNotIn("funding", self.job_file(r.json()["id"]))


class TestFundingRowsReachTheJob(Base):
    def test_the_job_waits_in_the_data_phase_and_then_carries_the_rows(self) -> None:
        r = self.start()
        self.assertEqual(r.status_code, 202, r.text)
        job = r.json()
        self.assertEqual((job["state"], job["phase"]), ("queued", "downloading_data"))
        self.assertFalse((self.env.config.jobs_dir / "inbox" / f"{job['id']}.json").exists())
        done = self.wait_for(job["id"], lambda j: j["phase"] != "downloading_data")
        self.assertEqual((done["state"], done["phase"]), ("queued", "queued"), done)
        file = self.job_file(job["id"])
        # the 1-hour coin: one funding time (09:00) in the 50 minutes
        self.assertEqual([t for t, _ in file["funding"]["rows"]], [START_MS + 7 * MIN_MS])
        self.assertAlmostEqual(file["funding"]["rows"][0][1], 0.0001)
        self.assertEqual(file["funding"]["uncovered"], [])
        self.assertEqual(file["funding"]["covered"], [START_MS, START_MS + 50 * MIN_MS])
        self.assertTrue(self.fake.requests)

    def test_the_stored_parameters_keep_a_summary_not_the_rows(self) -> None:
        job, _ = self.queued()
        self.assertNotIn("rows", job["params"]["funding"])
        info = job["params"]["funding_info"]
        self.assertEqual((info["rows"], info["uncovered_ranges"], info["error"]), (1, 0, None))

    def test_the_second_job_of_the_same_coin_asks_bybit_for_nothing(self) -> None:
        self.queued()
        asked = len(self.fake.requests)
        self.queued()
        self.assertEqual(len(self.fake.requests), asked)

    def test_a_job_never_fails_because_funding_could_not_be_fetched(self) -> None:
        self.fake.fail = httpx.ConnectError("down")
        job, file = self.queued()
        self.assertEqual(file["funding"]["rows"], [])
        self.assertEqual(file["funding"]["uncovered"], [[START_MS, START_MS + 50 * MIN_MS]])
        info = job["params"]["funding_info"]
        self.assertIn("Bybit", info["error"])

    def test_a_hole_in_the_history_goes_to_the_job_as_an_uncovered_range(self) -> None:
        times = grid(START_MS - 3 * 24 * HOUR, START_MS + 3 * 24 * HOUR, 1)
        hole = START_MS + 7 * MIN_MS  # 09:00
        self.fake.times = [t for t in times if t != hole]
        _, file = self.queued()
        # the row before it is 08:00 and nothing after the period is read, so the range runs from where 09:00 should
        # be to the end of the period
        self.assertEqual(file["funding"]["uncovered"], [[hole, START_MS + 50 * MIN_MS]])
        self.assertEqual(file["funding"]["rows"], [])
        self.assertNotIn("covered", file["funding"])

    def test_an_unexpected_error_in_the_funding_code_never_fails_the_job_either(self) -> None:
        self.st.data_prep.funding = mock.Mock(
            ensure=mock.AsyncMock(side_effect=RuntimeError("boom"))
        )
        job, file = self.queued()
        self.assertEqual(file["funding"]["rows"], [])
        self.assertEqual(file["funding"]["uncovered"], [[START_MS, START_MS + 50 * MIN_MS]])
        self.assertIn("RuntimeError", job["params"]["funding_info"]["error"])
        self.st.data_prep.funding = None  # no funding service at all: the same
        job, file = self.queued()
        self.assertEqual(file["funding"]["uncovered"], [[START_MS, START_MS + 50 * MIN_MS]])

    def test_a_cancel_in_the_data_phase_still_works(self) -> None:
        self.fake.fail = httpx.ConnectError("down")
        r = self.start()
        jid = r.json()["id"]
        self.assertTrue(self.c.post(f"/api/backtests/{jid}/cancel", headers=self.env.mh).json())
        done = self.wait_for(jid, lambda j: j["state"] != "queued")
        self.assertEqual(done["state"], "cancelled")


class TestWhatTheExportAndTheComparisonSay(Base):
    def finish(self, jid: str, summary: dict[str, Any]) -> None:
        jobs = self.env.config.jobs_dir
        (jobs / "inbox" / f"{jid}.json").unlink(missing_ok=True)
        doc = {
            "status": "completed",
            "summary": summary,
            "warnings": [],
            "equity": [],
            "trades": [],
            "meta": {
                "mode": "realistic",
                "realistic": {"applied": ["funding"], "funding": {"applied": True}},
            },
        }
        (jobs / "results" / f"{jid}.json").write_text(json.dumps(doc))


class TestAnOlderBacktester(Base):
    features = ["realistic"]

    def finish(self, jid: str, doc_meta: dict[str, Any]) -> None:
        jobs = self.env.config.jobs_dir
        (jobs / "inbox" / f"{jid}.json").unlink(missing_ok=True)
        doc = {
            "status": "completed",
            "summary": {"trades": 0},
            "warnings": [],
            "meta": {"mode": "realistic", "realistic": doc_meta},
        }
        (jobs / "results" / f"{jid}.json").write_text(json.dumps(doc))

    def test_the_job_file_is_the_one_of_d64_and_nothing_is_fetched(self) -> None:
        r = self.start()
        self.assertEqual(r.status_code, 202, r.text)
        file = self.job_file(r.json()["id"])
        self.assertNotIn("funding", file)
        self.assertNotIn("limit_fill", file)
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(r.json()["phase"], "queued")  # no data phase for funding

    def test_the_result_completes_with_a_warning_naming_what_was_not_applied(self) -> None:
        jid = self.start().json()["id"]
        self.finish(jid, {"mark_holes": 0})
        job = self.c.get(f"/api/backtests/{jid}").json()
        self.assertEqual(job["state"], "completed")
        result = self.c.get(f"/api/backtests/{jid}/result").json()
        (warning,) = [w for w in result["warnings"] if w["code"] == "backtester_older"]
        self.assertIn("funding payments", warning["message"])
        self.assertIn("NOT apply", warning["message"])
        # never shown as applied
        self.assertNotIn("funding", result["meta"]["realistic"])
        self.assertNotIn("applied", result["meta"]["realistic"])

    def test_a_strategy_with_resting_entries_is_told_about_them_too(self) -> None:
        st = self.st
        graph = golden_graph("rest_limit")
        sid = self.c.post(
            "/api/strategies", json={"name": "R", "graph": graph}, headers=self.env.mh
        ).json()["id"]
        jid = self.start(strategy_id=sid).json()["id"]
        self.assertEqual(
            st.backtests.get(jid)["params"]["requested"]["rest_entries"], ["limit_entry"]
        )
        self.finish(jid, {"mark_holes": 0})
        message = self.c.get(f"/api/backtests/{jid}/result").json()["warnings"][-1]["message"]
        self.assertIn("limit orders that fill only when the price trades through them", message)
        self.assertNotIn("stop (breakout)", message)

    def test_switched_off_there_is_nothing_to_warn_about(self) -> None:
        jid = self.start(funding=False, limit_fill="touch").json()["id"]
        self.finish(jid, {"mark_holes": 0})
        result = self.c.get(f"/api/backtests/{jid}/result").json()
        self.assertEqual([w for w in result["warnings"] if w["code"] == "backtester_older"], [])

    def test_a_current_backtester_result_gets_no_such_warning(self) -> None:
        jid = self.start().json()["id"]
        self.finish(
            jid,
            {
                "applied": ["limit_through", "stop_entry_slippage", "funding"],
                "funding": {"requested": True, "applied": True},
            },
        )
        result = self.c.get(f"/api/backtests/{jid}/result").json()
        self.assertEqual([w for w in result["warnings"] if w["code"] == "backtester_older"], [])

    def test_a_backtester_that_could_not_apply_funding_says_so_itself(self) -> None:
        jid = self.start().json()["id"]
        self.finish(
            jid,
            {
                "applied": ["limit_through", "stop_entry_slippage"],
                "funding": {"requested": True, "applied": False, "reason": "x"},
            },
        )
        result = self.c.get(f"/api/backtests/{jid}/result").json()
        self.assertEqual([w for w in result["warnings"] if w["code"] == "backtester_older"], [])


class TestJobFileKeepsOnlyWhatTheBacktesterHas(Base):
    features = ["realistic", "funding"]

    def test_a_backtester_with_only_funding_gets_only_the_funding_switch(self) -> None:
        r = self.start()
        jid = r.json()["id"]
        self.wait_for(jid, lambda j: j["phase"] != "downloading_data")
        file = self.job_file(jid)
        self.assertIn("funding", file)
        self.assertNotIn("limit_fill", file)


# ===================================================================================================
class TestTheComparisonOfADeployment(ComparisonBase):
    """
    The paper account of the demo node has no funding: its comparison backtest runs without it; the mainnet node's
    runs with it. The slippage measured from the pairs does not change.
    """

    def setUp(self) -> None:
        super().setUp()
        beat(self.env, ALL_FEATURES)

    def test_a_demo_comparison_runs_with_funding_off(self) -> None:
        self.add_deployment()
        self.assertEqual(self.post().status_code, 202)
        jid = self.job_id()
        self.assertEqual(self.job_file(jid)["funding"], {"on": False})
        self.assertFalse(self.st.backtests.get(jid)["params"]["requested"]["funding"])

    def test_a_mainnet_comparison_runs_with_funding_on(self) -> None:
        self.add_deployment(node="mainnet", environment="mainnet")
        self.st.data_prep.funding = mock.Mock(
            ensure=mock.AsyncMock(
                return_value=funding_mod.Funding(rows=[(START_MS + MIN_MS, 0.0001)])
            )
        )
        self.assertEqual(self.post().status_code, 202)
        jid = self.job_id()
        deadline = time.monotonic() + 20
        while not (self.env.config.jobs_dir / "inbox" / f"{jid}.json").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        file = self.job_file(jid)
        self.assertTrue(file["funding"]["on"])
        self.assertEqual(len(file["funding"]["rows"]), 1)
        self.assertTrue(self.st.backtests.get(jid)["params"]["requested"]["funding"])

    def result_doc(self, applied: bool, total: float | None) -> list[dict[str, Any]]:
        return [
            {
                "side": "LONG",
                "qty": 1.0,
                "entry_time": "2025-10-09T08:58:00.000Z",
                "entry_price": 100.0,
                "exit_time": "2025-10-09T09:10:00.000Z",
                "exit_price": 101.0,
                "pnl": 1.0,
                "exit_reason": None,
                "entry_kind": "candle_close",
                "exit_kind": "candle_close",
                "entry_reference": 100.0,
                "exit_reference": 101.0,
            }
        ]

    def finish_with(self, jid: str, applied: bool, total: float | None) -> None:
        self.finish(jid, self.result_doc(applied, total))
        path = self.env.config.jobs_dir / "results" / f"{jid}.json"
        doc = json.loads(path.read_text())
        doc["meta"]["realistic"]["funding"] = {"requested": True, "applied": applied}
        if total is not None:
            doc["summary"]["funding_total"] = total
        path.write_text(json.dumps(doc))

    def test_the_report_says_whether_funding_was_counted_from_what_the_backtest_applied(
        self,
    ) -> None:
        self.add_deployment(node="mainnet", environment="mainnet")
        self.st.data_prep.funding = mock.Mock(
            ensure=mock.AsyncMock(return_value=funding_mod.Funding())
        )
        self.post()
        jid = self.job_id()
        self.finish_with(jid, True, -12.5)
        report = self.get()["report"]
        self.assertEqual(
            (report["funding"]["asked"], report["funding"]["counted"], report["funding"]["total"]),
            (True, True, -12.5),
        )
        self.assertIn("Funding was counted", report["funding"]["note"])
        self.assertIn("before funding on both sides", report["funding"]["note"])

    def test_funding_asked_but_not_applied_is_never_shown_as_counted(self) -> None:
        self.add_deployment(node="mainnet", environment="mainnet")
        self.st.data_prep.funding = mock.Mock(
            ensure=mock.AsyncMock(return_value=funding_mod.Funding())
        )
        self.post()
        jid = self.job_id()
        self.finish_with(jid, False, None)
        report = self.get()["report"]
        self.assertEqual((report["funding"]["asked"], report["funding"]["counted"]), (True, False))
        self.assertIn("did not count it", report["funding"]["note"])

    def test_a_demo_report_says_the_paper_account_has_no_funding(self) -> None:
        self.add_deployment()
        self.post()
        jid = self.job_id()
        self.finish_with(jid, False, None)
        report = self.get()["report"]
        self.assertEqual((report["funding"]["asked"], report["funding"]["counted"]), (False, False))
        self.assertIn("paper account", report["funding"]["note"])
        self.assertIn("before funding on both sides", report["funding"]["note"])


class TestStopEntriesAreNotCandleCloseSamples(unittest.TestCase):
    def pairs(
        self, count: int, entry_kind: str
    ) -> list[tuple[dict[str, Any], dict[str, Any], bool]]:
        out = []
        for i in range(count):
            live = comparison.live_trade(
                live_row(
                    i * 600, i * 600 + 300, entry=100.02, exit_=98.9, reason="stop loss (mark 1 s)"
                )
            )
            bt = comparison.backtest_trade(
                bt_row(
                    i * 600,
                    i * 600 + 300,
                    entry=100.0,
                    exit_=98.9,
                    exit_ref=99.0,
                    entry_kind=entry_kind,
                )
            )
            assert live is not None and bt is not None
            out.append((live, bt, False))
        return out

    def test_a_stop_entry_gives_no_candle_close_sample_and_is_counted(self) -> None:
        got = comparison.measure_slippage(self.pairs(5, "stop_entry"))
        entry = got["kinds"]["candle_close"]
        self.assertEqual(entry["count"], 0)
        self.assertEqual(entry["left_out"]["stop_entry"], 5)
        # the exits of the same trades are still measured as before
        self.assertEqual(got["kinds"]["stop"]["count"], 5)
        self.assertNotIn("candle_close", got["ready"])

    def test_a_candle_close_entry_is_a_sample_as_before(self) -> None:
        got = comparison.measure_slippage(self.pairs(5, "candle_close"))
        entry = got["kinds"]["candle_close"]
        self.assertEqual((entry["count"], entry["left_out"]["stop_entry"]), (5, 0))
        self.assertAlmostEqual(entry["mean"], 2.0, places=2)  # 100.02 against 100.0
        self.assertIn("candle_close", got["ready"])

    def test_the_report_says_it_in_a_note(self) -> None:
        live = [live_row(i * 600, i * 600 + 300, entry=100.02, exit_=98.9) for i in range(3)]
        bts = [
            bt_row(
                i * 600,
                i * 600 + 300,
                entry=100.0,
                exit_=98.9,
                exit_ref=99.0,
                entry_kind="stop_entry",
            )
            for i in range(3)
        ]
        made = report(live, bts)
        self.assertTrue(any("resting stop (breakout) order" in n for n in made["notes"]))
        self.assertEqual(made["slippage"]["kinds"]["candle_close"]["left_out"]["stop_entry"], 3)


class TestTheLimitsAndTheDocumentsAgree(unittest.TestCase):
    def test_the_features_the_api_looks_for_are_the_ones_the_worker_lists(self) -> None:
        for feature in (
            backtests_module.FEATURE_FUNDING,
            backtests_module.FEATURE_LIMIT,
            backtests_module.FEATURE_STOP_ENTRY,
        ):
            self.assertIn(feature, realistic.FEATURES)

    def test_the_row_cap_of_the_api_fits_the_job_file_and_the_worker(self) -> None:
        from platform_worker import funding as worker_funding

        self.assertEqual(funding_mod.MAX_ROWS, worker_funding.MAX_FUNDING_ROWS)
        # a full job file of rows stays far under the 2 MiB the worker reads
        rows = [[1_760_000_000_000 + k * HOUR, 0.0001] for k in range(funding_mod.MAX_ROWS)]
        self.assertLess(len(json.dumps({"rows": rows}, separators=(",", ":"))), 1_000_000)

    def test_the_longest_period_of_one_hour_funding_is_inside_the_cap(self) -> None:
        self.assertLess(270 * 24, funding_mod.MAX_ROWS)

    def test_asyncio_is_available(self) -> None:
        self.assertTrue(asyncio.iscoroutinefunction(funding_mod.fetch_history))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
