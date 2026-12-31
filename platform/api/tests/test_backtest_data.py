"""
A backtest gets its market data by itself: a new computer with an empty catalog, the missing series of a run (also
the mark price candles and other coins), the limit without a question, listing dates, cancel and failure.

Bybit is a fake behind `httpx.MockTransport`; nothing here opens a network connection.
"""

from __future__ import annotations

import asyncio
import errno
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import httpx

from .. import catalog_ops, coverage, coverage_routes, data_jobs, downloader, gaps, instruments_sync
from ..db import Database
from .test_api import golden_graph, logged_in_env
from .test_data import INSTRUMENT, client_for

BTC = "BTCUSDT-LINEAR.BYBIT"
HOUR = 3_600_000
MINUTE = 60_000
_REAL_RUN = data_jobs.run_download


class Bybit:
    """
    The kline and mark price endpoints for any minute grid: candles exist from `listed_ms` on.
    """

    def __init__(self, listed_ms: int = 0, fail_intervals: tuple[str, ...] = ()) -> None:
        self.listed_ms = listed_ms
        self.fail_intervals = fail_intervals
        self.requests: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        interval = params["interval"]
        self.requests.append((request.url.path, interval))
        if interval in self.fail_intervals:
            return httpx.Response(200, json={"retCode": 10001, "retMsg": "refused"})
        step = (1440 if interval == "D" else int(interval)) * MINUTE
        first = max(int(params["start"]), self.listed_ms)
        first = -(-first // step) * step
        last = int(params["end"]) // step * step
        opens = range(last, first - 1, -step)[: int(params["limit"])]
        mark = "mark-price" in request.url.path
        rows = [
            [str(o), "100", "101", "99", "100"] + ([] if mark else ["1.5", "150"]) for o in opens
        ]
        return httpx.Response(200, json={"retCode": 0, "retMsg": "OK", "result": {"list": rows}})


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client

    def bybit(self, server: Bybit) -> None:
        async def run(request, catalog, base, progress, cancelled, client=None):  # type: ignore[no-untyped-def]
            async with client_for(server) as fake:
                return await _REAL_RUN(request, catalog, base, progress, cancelled, fake)

        async def instrument(product: str, symbol: str) -> Any:
            return INSTRUMENT

        for patch in (
            mock.patch.object(data_jobs, "run_download", run),
            mock.patch.object(downloader, "fetch_instrument", instrument),
            mock.patch.object(downloader, "REQUEST_PAUSE_SECS", 0),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def strategy(self, name: str) -> str:
        r = self.c.post(
            "/api/strategies",
            json={"name": name, "graph": golden_graph(name)},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    def post(self, path: str, body: dict[str, Any]) -> httpx.Response:
        return self.c.post(path, json=body, headers=self.env.mh)

    def check(self, body: dict[str, Any]) -> dict[str, Any]:
        r = self.post("/api/coverage/check", body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def download(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        r = self.post("/api/coverage/download", body)
        self.assertEqual(r.status_code, 202, r.text)
        return [self.wait(j["id"]) for j in r.json()["jobs"]]

    def wait(self, job_id: str, states: tuple[str, ...] = ("queued", "running")) -> dict[str, Any]:
        deadline = time.time() + 20
        while True:
            job = self.c.get(f"/api/data/jobs/{job_id}").json()
            if job["state"] not in states or time.time() > deadline:
                return job
            time.sleep(0.02)

    def registry(self, coin: str, listed_ms: int) -> None:
        symbol = coin.split("-")[0]
        item = {"symbol": symbol, "status": "Trading", "launchTime": str(listed_ms)}
        row = instruments_sync.parse_instrument("LINEAR", item)
        self.env.client.app.state.platform.db.instruments_apply("LINEAR", [row], time.time())


PART = 500
START = "2025-10-01T00:00:00Z"
SERIES = f"{BTC}-1-MINUTE-LAST-EXTERNAL"


def fetch(
    catalog: Path, minutes: int, server: Bybit, first: int = 0, stop_after: int | None = None
) -> dict[str, Any]:
    """
    The real downloader on the fake Bybit, in parts of `PART` candles: `minutes` candles from minute `first` on.
    `stop_after`: Cancel is pressed once Bybit has answered that many times.
    """
    begin = coverage.parse_iso_ms(START) + first * MINUTE
    request = downloader.DownloadRequest(
        ("BTCUSDT",), "LINEAR", "1-MINUTE", begin, begin + (minutes - 1) * MINUTE
    )

    async def instrument(product: str, symbol: str) -> Any:
        return INSTRUMENT

    def cancelled() -> bool:
        return stop_after is not None and len(server.requests) >= stop_after

    async def run() -> dict[str, Any]:
        async with client_for(server) as fake:
            return await downloader.run_download(
                request, catalog, "http://bybit", lambda *_: None, cancelled, fake
            )

    with (
        mock.patch.object(downloader, "PART_BARS", PART),
        mock.patch.object(downloader, "fetch_instrument", instrument),
        mock.patch.object(downloader, "REQUEST_PAUSE_SECS", 0),
    ):
        return asyncio.run(run())["BTCUSDT"]


def die_in_the_middle(catalog: str) -> None:
    """
    Run in its own process, which ends without any clean-up just after the engine wrote the second part.
    """
    seen: list[str] = []

    def fault(step: str) -> None:
        seen.append(step)
        if seen.count("appended") == 2:
            os._exit(9)

    catalog_ops._FAULT = fault
    fetch(Path(catalog), 1600, Bybit())


class TestParts(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.catalog = Path(tmp.name)

    def stored(self) -> list[int]:
        """
        The minutes (from `START`) of the stored candles, in the order the catalog gives them.
        """
        first = coverage.parse_iso_ms(START)
        closes = catalog_ops._query_series(self.catalog, SERIES)
        return [(int(b.ts_event) // 1_000_000 - MINUTE - first) // MINUTE for b in closes]

    def test_no_write_holds_more_than_a_part(self) -> None:
        sizes: list[int] = []
        real = downloader.write_symbol

        def write(path: Path, instrument: Any, series: str, bars: list[Any]) -> dict[str, Any]:
            sizes.append(len(bars))
            return real(path, instrument, series, bars)

        with mock.patch.object(downloader, "write_symbol", write):
            out = fetch(self.catalog, 1600, Bybit())
        self.assertEqual(sizes, [500, 500, 500, 100])
        self.assertEqual((out["bars_fetched"], out["bars_added"]), (1600, 1600))
        self.assertEqual((out["first"], out["still_missing_bars"]), (START, 0))
        self.assertEqual(self.stored(), list(range(1600)))

    def test_cancel_and_failure_keep_the_finished_parts_and_the_next_press_goes_on(self) -> None:
        for how in ("cancel", "failure"):
            with self.subTest(how=how), tempfile.TemporaryDirectory() as tmp:
                self.catalog = Path(tmp)
                server = Bybit()
                if how == "cancel":
                    with self.assertRaisesRegex(downloader.DownloadError, "cancelled") as caught:
                        fetch(self.catalog, 1600, server, stop_after=3)
                else:

                    def fails(request: httpx.Request, server: Bybit = server) -> httpx.Response:
                        if len(server.requests) == 2:
                            return httpx.Response(200, json={"retCode": 10001, "retMsg": "gone"})
                        return server(request)

                    with self.assertRaisesRegex(downloader.DownloadError, "gone") as caught:
                        fetch(self.catalog, 1600, fails)  # type: ignore[arg-type]
                kept = self.stored()
                # the oldest parts, without a gap
                self.assertEqual(kept, list(range(len(kept))))
                self.assertEqual(len(kept), 1000)
                said = caught.exception.results["BTCUSDT"]  # type: ignore[attr-defined]
                self.assertEqual(
                    (said["bars_added"], said["still_missing_bars"]), (len(kept), 1600 - len(kept))
                )
                again = Bybit()
                out = fetch(self.catalog, 1600, again)
                self.assertEqual(out["bars_fetched"], 1600 - len(kept))
                self.assertEqual(self.stored(), list(range(1600)))

    def test_the_api_ended_in_the_middle_leaves_whole_parts(self) -> None:
        code = (
            "import sys; from platform_api.tests.test_backtest_data import die_in_the_middle as d;"
            "d(sys.argv[1])"
        )
        ended = subprocess.run(
            [sys.executable, "-c", code, str(self.catalog)], capture_output=True, check=False
        )
        self.assertEqual(ended.returncode, 9, ended.stderr.decode()[-2000:])
        catalog_ops.self_repair(self.catalog)
        kept = self.stored()
        self.assertEqual(kept, list(range(1000)))
        again = Bybit()
        self.assertEqual(fetch(self.catalog, 1600, again)["bars_fetched"], 600)
        self.assertEqual(len(again.requests), 2)
        self.assertEqual(self.stored(), list(range(1600)))

    def test_a_year_never_holds_the_api_loop(self) -> None:
        # in a process of its own: a memory clean-up of a long test run holds every thread up for as long as
        # the objects of the whole run are many
        if os.environ.get("ZEVS_LOOP_CHILD") != "1":
            child = subprocess.run(
                [sys.executable, "-m", "unittest", self.id()],
                env={**os.environ, "ZEVS_LOOP_CHILD": "1"},
                capture_output=True,
                text=True,
                timeout=900,
            )
            sys.stderr.write(child.stderr)
            self.assertEqual(child.returncode, 0, child.stderr[-2000:])
            return
        longest = 0.0

        async def instrument(product: str, symbol: str) -> Any:
            return INSTRUMENT

        idle = 0.0

        async def run() -> dict[str, Any]:
            nonlocal longest, idle
            done = asyncio.Event()

            async def beat() -> None:
                nonlocal longest
                last = time.monotonic()
                while not done.is_set():
                    await asyncio.sleep(0.01)
                    longest = max(longest, time.monotonic() - last - 0.01)
                    last = time.monotonic()

            # first the loop alone: what a busy computer holds it up is not the download's doing
            beating = asyncio.create_task(beat())
            await asyncio.sleep(5)
            done.set()
            await beating
            idle, longest = longest, 0.0
            done.clear()
            beating = asyncio.create_task(beat())
            begin = coverage.parse_iso_ms(START)
            request = downloader.DownloadRequest(
                ("BTCUSDT",), "LINEAR", "1-MINUTE", begin, begin + 525_599 * MINUTE
            )
            async with client_for(Bybit()) as fake:
                out = await downloader.run_download(
                    request, self.catalog, "http://bybit", lambda *_: None, lambda: False, fake
                )
            done.set()
            await beating
            return out["BTCUSDT"]

        with (
            mock.patch.object(downloader, "fetch_instrument", instrument),
            mock.patch.object(downloader, "REQUEST_PAUSE_SECS", 0),
        ):
            out = asyncio.run(run())
        print(
            f"\nthe loop stood still for at most {longest:.3f} s, idle {idle:.3f} s",
            file=sys.stderr,
        )
        self.assertEqual(out["bars_added"], 525_600)
        self.assertLess(longest - idle, 0.5)

    def test_history_around_stored_candles_leaves_them_alone(self) -> None:
        fetch(self.catalog, 100, Bybit(), first=700)
        folder = catalog_ops.series_dir(self.catalog, SERIES)
        before = {f.name: f.stat().st_ino for f in folder.glob("*.parquet")}
        out = fetch(self.catalog, 1500, Bybit())
        self.assertEqual(out["bars_added"], 1400)
        self.assertEqual(self.stored(), list(range(1500)))
        now = {f.name: f.stat().st_ino for f in folder.glob("*.parquet")}
        self.assertEqual({k: now.get(k) for k in before}, before)

    def test_many_small_files_are_joined_only_up_to_a_part(self) -> None:
        for n in range(14):
            fetch(self.catalog, 100, Bybit(), first=n * 100)
        folder = catalog_ops.series_dir(self.catalog, SERIES)
        rows = [catalog_ops.parquet_rows(f) for f in sorted(folder.glob("*.parquet"))]
        self.assertLessEqual(len(rows), 8)
        self.assertLessEqual(max(r or 0 for r in rows), PART)
        self.assertEqual(self.stored(), list(range(1400)))

    def test_stored_candles_are_read_in_slices(self) -> None:
        fetch(self.catalog, 1600, Bybit())
        with mock.patch.object(gaps, "READ_BARS", 300):
            plan, _ = gaps.plan_gaps(
                self.catalog,
                SERIES,
                BTC,
                60,
                coverage.parse_iso_ms(START),
                coverage.parse_iso_ms(START) + 1699 * MINUTE,
                int(time.time() * 1000),
            )
        self.assertEqual((plan.existing_bars, plan.missing_bars), (1600, 100))


def run_body(sid: str | None = None, **extra: Any) -> dict[str, Any]:
    body = {
        "purpose": "backtest",
        "instrument_id": BTC,
        "interval": "1-MINUTE",
        "start": "2025-10-01T00:00:00Z",
        "end": "2025-10-02T00:00:00Z",
        **extra,
    }
    return body if sid is None else {**body, "strategy_id": sid}


class TestNewComputer(Case):
    def test_empty_catalog_check_download_and_backtest(self) -> None:
        self.bybit(Bybit())
        sid = self.strategy("ema_cross")
        body = run_body(sid)
        report = self.check(body)
        self.assertEqual(report["missing_total_bars"], 1440)
        self.assertTrue(report["auto_download"])
        jobs = self.download(body)
        self.assertEqual([j["state"] for j in jobs], ["completed"])
        self.assertEqual(jobs[0]["params"]["requested_by"], "backtest")
        self.assertTrue(self.check(body)["complete"])
        r = self.post(
            "/api/backtests",
            {
                "source": "strategy",
                "strategy_id": sid,
                "instrument_id": BTC,
                "interval": "1-MINUTE",
                "start": body["start"],
                "end": body["end"],
                "mode": "fast",
            },
        )
        self.assertEqual(r.status_code, 202, r.text)

    def test_custom_code_needs_no_strategy(self) -> None:
        self.bybit(Bybit())
        body = run_body()
        self.assertEqual(self.check(body)["missing_total_bars"], 1440)
        self.assertEqual([j["state"] for j in self.download(body)], ["completed"])
        self.assertTrue(self.check(body)["complete"])
        for bad in (
            {"instrument_id": None},
            {"interval": None},
            {"interval": "7-MINUTE"},
            {"purpose": "deploy"},
            {"instrument_id": "../x"},
        ):
            with self.subTest(bad=bad):
                r = self.post("/api/coverage/check", run_body(**bad))
                self.assertEqual(r.status_code, 422, r.text)

    def test_a_realistic_run_counts_and_downloads_the_mark_price_candles(self) -> None:
        server = Bybit()
        self.bybit(server)
        body = run_body(mode="realistic")
        report = self.check(body)
        self.assertEqual(
            [(s["role"], s["missing_bars"]) for s in report["series"]],
            [("base", 1440), ("mark", 1441)],
        )
        self.assertEqual(report["missing_total_bars"], 2881)
        self.assertEqual([j["state"] for j in self.download(body)], ["completed", "completed"])
        self.assertIn(("/v5/market/mark-price-kline", "1"), server.requests)
        self.assertTrue(self.check(body)["complete"])
        self.assertEqual(self.check(run_body(mode="fast"))["series"][-1]["role"], "base")

    def test_second_candles_are_never_asked_for(self) -> None:
        report = self.check(run_body(interval="5-SECOND"))
        self.assertEqual((report["series"], report["missing_total_bars"]), ([], 0))
        r = self.post("/api/coverage/download", run_body(interval="5-SECOND"))
        self.assertEqual(r.json()["jobs"], [])


class TestLimit(Case):
    def test_up_to_600000_candles_download_without_a_question(self) -> None:
        self.assertEqual(coverage.AUTO_DOWNLOAD_MAX_KLINES, 600_000)
        start = "2024-01-01T00:00:00Z"
        for days_and_minutes, auto in (((416, 960), True), ((416, 961), False)):
            days, minutes = days_and_minutes
            end = coverage.iso(coverage.parse_iso_ms(start) + days * 86_400_000 + minutes * MINUTE)
            report = self.check(run_body(start=start, end=end))
            with self.subTest(missing=report["missing_total_bars"]):
                self.assertEqual(report["missing_total_bars"], days * 1440 + minutes)
                self.assertEqual(report["auto_download"], auto)
                if auto:  # the time is said only where the question comes
                    self.assertNotIn("estimated_seconds", report)
                else:
                    self.assertGreater(report["estimated_seconds"], 60)


class TestLongAndGone(Case):
    def test_a_long_period_is_several_jobs_of_what_is_missing_only(self) -> None:
        body = run_body(start="2020-06-01T00:00:00Z", end="2025-10-01T00:00:00Z")
        report = self.check(body)
        bodies = coverage.download_bodies(report)
        self.assertEqual(len(bodies), 6)
        for one in bodies:
            parsed = downloader.parse_request({k: v for k, v in one.items() if k != "series"})
            self.assertLessEqual((parsed.end_ms - parsed.start_ms) // MINUTE + 1, 500_000)
        self.assertEqual(bodies[0]["start"], "2020-06-01T00:00:00Z")
        self.assertEqual(bodies[-1]["end"], "2025-10-01T00:00:00Z")
        # almost everything stored: only the missing part is asked for
        self.bybit(Bybit())
        self.download(run_body(start="2025-09-01T00:00:00Z"))
        report = self.check(run_body(start="2025-09-01T00:00:00Z", end="2025-10-02T00:03:00Z"))
        (one,) = coverage.download_bodies(report)
        self.assertEqual(
            (one["start"], one["end"]), ("2025-10-02T00:01:00Z", "2025-10-02T00:03:00Z")
        )

    def test_a_delisted_coin_is_listed_and_not_downloaded(self) -> None:
        self.registry(BTC, 0)
        db = self.env.client.app.state.platform.db
        db.execute("UPDATE instruments SET delisted=1 WHERE instrument_id=?", (BTC,))
        self.bybit(Bybit())
        report = self.check(run_body())
        self.assertEqual(report["delisted"], ["BTCUSDT"])
        self.assertEqual((report["missing_total_bars"], report["auto_download"]), (0, False))
        self.assertEqual(report["series"][0]["missing_bars"], 1440)
        self.assertEqual(self.post("/api/coverage/download", run_body()).json()["jobs"], [])

    def test_another_coin_listed_too_late_is_said_with_the_earliest_start(self) -> None:
        sid = self.strategy("feeds_two")
        coin = next(
            n["params"]["instrument_id"]
            for n in golden_graph("feeds_two")["nodes"]
            if n["type"] == "bars"
        )
        body = run_body(sid, instrument_id=coin, interval="5-MINUTE")
        other = next(
            s["instrument_id"] for s in self.check(body)["series"] if s.get("instrument_id")
        )
        for listed in ("2025-10-01T12:00:00Z", "2026-01-01T00:00:00Z"):
            with self.subTest(listed=listed):
                self.registry(other, coverage.parse_iso_ms(listed))
                (said,) = self.check(body)["blocked"]
                day = listed.replace("T", " ")[:16]
                self.assertTrue(
                    said.startswith(f"{other.split('-')[0]} is listed on Bybit since {day}")
                )
                self.assertIn("choose a start from ", said)
        self.registry(other, coverage.parse_iso_ms("2020-01-01T00:00:00Z"))
        self.assertNotIn("blocked", self.check(body))

    def test_a_delisted_other_coin_without_history_is_not_sent_to_download(self) -> None:
        sid = self.strategy("feeds_two")
        graph = golden_graph("feeds_two")
        coin = next(n["params"]["instrument_id"] for n in graph["nodes"] if n["type"] == "bars")
        body = run_body(sid, instrument_id=coin, interval="5-MINUTE")
        other = next(
            s["instrument_id"] for s in self.check(body)["series"] if s.get("instrument_id")
        )
        self.registry(other, 0)
        self.env.client.app.state.platform.db.execute(
            "UPDATE instruments SET delisted=1 WHERE symbol=?", (other.split("-")[0],)
        )
        self.bybit(Bybit())
        self.download(run_body(instrument_id=coin, interval="5-MINUTE"))  # the traded coin only
        submit = {
            "source": "strategy",
            "strategy_id": sid,
            "instrument_id": coin,
            "interval": "5-MINUTE",
            "start": body["start"],
            "end": body["end"],
            "mode": "fast",
        }
        r = self.post("/api/backtests", submit)
        self.assertEqual((r.status_code, r.json().get("error")), (409, "feed_data_missing"), r.text)
        message = r.json()["message"]
        self.assertIn(
            f"Bybit no longer lists {other.split('-')[0]} and its history is not stored: "
            "choose another coin in the block",
            message,
        )
        # (what follows is about the other block, which can be downloaded)
        self.assertNotIn("Run backtest", message.split("; ")[0] + message.split("; ")[1])

    def test_a_job_with_an_end_after_it_was_made_covers_only_up_to_then(self) -> None:
        params = {"start": "2025-01-01T00:00:00Z", "end": "2099-01-01T00:00:00Z"}
        made = coverage.parse_iso_ms("2025-06-01T00:00:00Z") / 1000
        ours = {"start": "2025-02-01T00:00:00Z", "end": "2025-05-01T00:00:00Z"}
        self.assertTrue(coverage_routes.covers(params, ours, made))
        self.assertFalse(
            coverage_routes.covers(params, {**ours, "end": "2025-06-02T00:00:00Z"}, made)
        )

    def test_the_result_names_the_holes_of_the_traded_candles(self) -> None:
        self.bybit(Bybit(listed_ms=coverage.parse_iso_ms("2025-10-01T06:00:00Z")))
        self.download(run_body())
        r = self.post(
            "/api/backtests",
            {
                "source": "custom",
                "code": "def create_strategy(instrument_id, bar_type, options):\n    return None\n",
                "instrument_id": BTC,
                "interval": "1-MINUTE",
                "start": run_body()["start"],
                "end": run_body()["end"],
                "mode": "fast",
            },
        )
        self.assertEqual(r.status_code, 202, r.text)
        (said,) = [w for w in r.json()["warnings"] if w["code"] == "candle_holes"]
        self.assertIn("360 of 1,440 1-MINUTE candles of BTCUSDT are missing", said["message"])
        self.assertIn("longest hole is 360", said["message"])


class TestListing(Case):
    def test_candles_before_the_listing_are_neither_counted_nor_asked_for(self) -> None:
        listed = coverage.parse_iso_ms("2025-10-01T12:00:00Z")
        self.registry(BTC, listed)
        server = Bybit(listed)
        self.bybit(server)
        body = run_body()
        report = self.check(body)
        self.assertEqual(report["missing_total_bars"], 720)
        self.assertEqual(report["series"][0]["start"], "2025-10-01T12:00:00Z")
        self.download(body)
        self.assertTrue(self.check(body)["complete"])
        before = run_body(start="2025-09-01T00:00:00Z", end="2025-09-02T00:00:00Z")
        self.assertEqual(self.check(before)["series"], [])
        self.assertEqual(self.c.get(f"/api/instruments/{BTC}").json()["launch_ms"], listed)

    def test_without_a_listing_date_the_gap_is_named_and_one_round_ends_it(self) -> None:
        listed = coverage.parse_iso_ms("2025-10-01T12:00:00Z")
        server = Bybit(listed)
        self.bybit(server)
        body = run_body()
        jobs = self.download(body)
        self.assertEqual(jobs[0]["state"], "completed")
        self.assertEqual(jobs[0]["results"]["BTCUSDT"]["still_missing_bars"], 720)
        self.assertEqual(self.check(body)["missing_total_bars"], 720)
        self.assertEqual(self.check(body)["series"][0]["existing_bars"], 720)

    def test_another_coin_listed_after_the_start_is_refused_by_name_not_downloaded_again(
        self,
    ) -> None:
        listed = coverage.parse_iso_ms("2025-10-01T12:00:00Z")
        sid = self.strategy("feeds_two")
        traded = golden_graph("feeds_two")
        coin = next(n["params"]["instrument_id"] for n in traded["nodes"] if n["type"] == "bars")
        body = run_body(sid, instrument_id=coin, interval="5-MINUTE")
        other = next(
            s["instrument_id"] for s in self.check(body)["series"] if s.get("instrument_id")
        )
        self.registry(other, listed)
        report = self.check(body)
        feed = next(s for s in report["series"] if s.get("instrument_id") == other)
        self.assertEqual(feed["start"], "2025-10-01T12:00:00Z")
        self.bybit(Bybit(listed_ms=listed))
        self.download(body)
        r = self.post(
            "/api/backtests",
            {
                "source": "strategy",
                "strategy_id": sid,
                "instrument_id": coin,
                "interval": "5-MINUTE",
                "start": body["start"],
                "end": body["end"],
                "mode": "fast",
            },
        )
        self.assertEqual((r.status_code, r.json().get("error")), (409, "feed_data_missing"), r.text)
        self.assertIn(other.split("-")[0], r.json()["message"])

    def test_a_registry_from_before_gets_the_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "platform.db"
            db = Database(path)
            db.execute("ALTER TABLE instruments DROP COLUMN launch_ms")
            db = Database(path)
            columns = [r["name"] for r in db.all("PRAGMA table_info(instruments)")]
            self.assertIn("launch_ms", columns)


class Short(Bybit):
    """
    Answers one request with half of the candles.
    """

    def __init__(self, at: int = 2, empty: bool = False) -> None:
        super().__init__()
        self.at, self.empty = at, empty

    def __call__(self, request: httpx.Request) -> httpx.Response:
        response = super().__call__(request)
        if len(self.requests) != self.at:
            return response
        rows = response.json()["result"]["list"]
        rows = [] if self.empty else rows[: len(rows) // 2]
        return httpx.Response(200, json={"retCode": 0, "retMsg": "OK", "result": {"list": rows}})


class TestShortAnswers(unittest.TestCase):
    def test_one_short_or_empty_answer_is_not_the_end_of_the_history(self) -> None:
        for at, empty in ((1, False), (2, False), (1, True), (2, True)):
            with self.subTest(at=at, empty=empty), tempfile.TemporaryDirectory() as tmp:
                with mock.patch(f"{__name__}.PART", 100_000):
                    out = fetch(Path(tmp), 14_400, Short(at, empty))
                self.assertEqual((out["bars_added"], out["still_missing_bars"]), (14_400, 0))


class TestCancelAtOnce(unittest.TestCase):
    def cancel_after(self, seconds: float, handler: Any) -> float:
        begun = time.monotonic()

        async def run() -> None:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler), base_url="http://bybit"
            ) as fake:
                await downloader._get_json(
                    fake, "/k", {}, cancelled=lambda: time.monotonic() - begun > seconds
                )

        with self.assertRaisesRegex(downloader.DownloadError, "cancelled"):
            asyncio.run(run())
        return time.monotonic() - begun

    def test_while_waiting_before_a_retry_and_while_bybit_does_not_answer(self) -> None:
        def unreachable(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no internet", request=request)

        def long_pause(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, headers={"Retry-After": "60"})

        async def silent(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(30)
            return httpx.Response(500)

        for handler in (unreachable, long_pause, silent):
            with self.subTest(handler=handler.__name__):
                self.assertLess(self.cancel_after(0.3, handler), 1.5)

    def test_cancel_while_the_last_part_is_written_ends_cancelled(self) -> None:
        pressed: list[bool] = []
        real = downloader.write_symbol

        def write(*args: Any) -> dict[str, Any]:
            pressed.append(True)
            return real(*args)

        async def instrument(product: str, symbol: str) -> Any:
            return INSTRUMENT

        async def run(catalog: Path) -> None:
            begin = coverage.parse_iso_ms(START)
            request = downloader.DownloadRequest(
                ("BTCUSDT",), "LINEAR", "1-MINUTE", begin, begin + 99 * MINUTE
            )
            async with client_for(Bybit()) as fake:
                await downloader.run_download(
                    request, catalog, "http://bybit", lambda *_: None, lambda: bool(pressed), fake
                )

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(downloader, "write_symbol", write),
            mock.patch.object(downloader, "fetch_instrument", instrument),
            self.assertRaisesRegex(downloader.DownloadError, "cancelled"),
        ):
            asyncio.run(run(Path(tmp)))


class TestFailureAndCancel(Case):
    def test_too_little_space_is_said_with_the_numbers(self) -> None:
        self.bybit(Bybit())
        words = "the disk is full: 0.20 GB are needed and 0.01 GB are free"

        def full(*args: Any) -> None:
            raise catalog_ops.DiskFull(words)

        with mock.patch.object(downloader, "write_symbol", full):
            job = self.download(run_body())[0]
        self.assertEqual((job["state"], job["message"]), ("failed", words))

    def test_a_job_told_to_cancel_never_ends_completed(self) -> None:
        jobs = self.env.client.app.state.platform.data_jobs

        async def run(request, catalog, base, progress, cancelled, client=None):  # type: ignore[no-untyped-def]
            jobs._cancel.update(jobs._tasks)
            return {}

        with mock.patch.object(data_jobs, "run_download", run):
            job = self.download(run_body())[0]
        self.assertEqual(job["state"], "cancelled")

    def test_a_full_disk_is_said_in_words(self) -> None:
        self.bybit(Bybit())

        def full(*_: Any) -> Any:
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(downloader, "write_symbol", full):
            job = self.download(run_body())[0]
        self.assertEqual((job["state"], job["message"]), ("failed", data_jobs.DISK_FULL))
        self.assertEqual(job["results"]["BTCUSDT"]["still_missing_bars"], 1441)

    def test_a_download_that_fails_in_the_middle_keeps_what_came_and_names_the_rest(self) -> None:
        self.bybit(Bybit(fail_intervals=("60",)))
        sid = self.strategy("mtf_native_warmup")
        body = run_body(sid)
        jobs = self.download(body)
        self.assertEqual([j["state"] for j in jobs], ["completed", "failed"])
        self.assertIn("refused", jobs[1]["message"])
        lacking = [s["interval"] for s in self.check(body)["series"] if s["missing_bars"]]
        self.assertEqual(lacking, ["1-HOUR"])
        self.assertEqual(self.c.get("/api/backtests").json()["backtests"], [])

    def hold(self) -> threading.Event:
        gate = threading.Event()

        async def run(request, catalog, base, progress, cancelled, client=None):  # type: ignore[no-untyped-def]
            while not gate.is_set():
                if cancelled():
                    raise downloader.DownloadError("cancelled")
                await asyncio.sleep(0.01)
            return {}

        patch = mock.patch.object(data_jobs, "run_download", run)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(gate.set)
        return gate

    def test_cancel_ends_the_running_and_the_waiting_download_at_once(self) -> None:
        self.hold()
        sid = self.strategy("mtf_native_warmup")
        jobs = self.post("/api/coverage/download", run_body(sid)).json()["jobs"]
        self.assertEqual(self.wait(jobs[0]["id"], ("queued",))["state"], "running")
        # the second one waits for the first: it must not stay "queued" until that one is over
        self.assertEqual(self.post(f"/api/data/jobs/{jobs[1]['id']}/cancel", {}).status_code, 200)
        self.assertEqual(self.c.get(f"/api/data/jobs/{jobs[1]['id']}").json()["state"], "cancelled")
        self.post(f"/api/data/jobs/{jobs[0]['id']}/cancel", {})
        self.assertEqual(self.wait(jobs[0]["id"])["state"], "cancelled")

    def test_a_job_for_another_period_is_not_taken_for_ours(self) -> None:
        self.hold()
        first = self.post("/api/coverage/download", run_body()).json()["jobs"][0]
        same = self.post("/api/coverage/download", run_body()).json()["jobs"][0]
        self.assertEqual((same["id"], same["reused"]), (first["id"], True))
        longer = run_body(end="2025-10-03T00:00:00Z")
        other = self.post("/api/coverage/download", longer).json()["jobs"][0]
        self.assertFalse(other["reused"])
        self.assertNotEqual(other["id"], first["id"])
        shorter = self.post("/api/coverage/download", run_body()).json()["jobs"][0]
        self.assertTrue(shorter["reused"])


if __name__ == "__main__":
    unittest.main()
