"""
`GET /api/candles/history` (Patch D22): closed candles of the native Bybit sizes with automatic gap
fill. The public Bybit kline API is a mock transport that records every request, so the tests
assert the EXACT ranges asked (and that a complete catalog asks nothing). Login required, strict
validation (422), the caps (candles, pages, ranges, call budget, time), a failing Bybit never fails
the request, the catalog is never written, the cache answers a repeated request.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import httpx

from platform_api import candle_history, catalog_ops, downloader, monitor_bars
from platform_worker import fixtures

from .helpers import Env, logged_in_env

INSTRUMENT = fixtures.make_instrument()
IID = str(INSTRUMENT.id)
NS = 1_000_000_000
NOW = 1_800_000_000 + 17  # a fixed "now", 17 s into a minute/hour/day grid cell
URL = "/api/candles/history"
CODE = {
    "1-MINUTE": "1",
    "3-MINUTE": "3",
    "5-MINUTE": "5",
    "15-MINUTE": "15",
    "30-MINUTE": "30",
    "1-HOUR": "60",
    "4-HOUR": "240",
    "1-DAY": "D",
}
STEP = {
    "1-MINUTE": 60,
    "3-MINUTE": 180,
    "5-MINUTE": 300,
    "15-MINUTE": 900,
    "30-MINUTE": 1800,
    "1-HOUR": 3600,
    "4-HOUR": 14400,
    "1-DAY": 86400,
}


def last_open(interval: str) -> int:
    """
    Open time (s) of the newest closed candle at `NOW`.
    """
    step = STEP[interval]
    return (NOW // step) * step - step


def opens(interval: str, first_back: int, last_back: int = 0) -> list[int]:
    """
    Open times of the candles `first_back` ... `last_back` steps before the newest closed one
    (`opens(i, 2)` = the newest 3; `opens(i, 5, 3)` = the 4 candles 5..3 back).
    """
    step = STEP[interval]
    return [last_open(interval) - k * step for k in range(first_back, last_back - 1, -1)]


def make_bars(interval: str, open_times: list[int]) -> list[Any]:
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    bar_type = BarType.from_str(f"{IID}-{interval}-LAST-EXTERNAL")
    step = STEP[interval]
    out = []
    for t in open_times:
        close_ns = (t + step) * NS
        base = 60_000.0 + (t // step) % 50
        out.append(
            Bar(
                bar_type,
                Price.from_str(f"{base:.2f}"),
                Price.from_str(f"{base + 3:.2f}"),
                Price.from_str(f"{base - 2:.2f}"),
                Price.from_str(f"{base + 1:.2f}"),
                Quantity.from_str("2.500"),
                close_ns,
                close_ns,
            )
        )
    return out


def write_series(catalog_dir: Path, bars: list[Any]) -> None:
    cat = catalog_ops.open_catalog(catalog_dir)
    catalog_ops.ensure_instrument(cat, INSTRUMENT)
    with catalog_ops.write_lock(catalog_dir):
        catalog_ops.merge_bars(catalog_dir, cat, str(bars[0].bar_type), bars)


def tree(root: Path) -> dict[str, tuple[int, int]]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            st = p.stat()
            out[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns)
    return out


class FakeBybit:
    """
    The public kline API: answers `GET /v5/market/kline` from a synthetic series and records the
    parameters of every request. `absent` open times (s) are skipped (an exchange gap), `forming`
    adds the candle that has not closed yet, `fail` makes it answer with an error.
    """

    def __init__(
        self,
        interval: str = "1-MINUTE",
        *,
        absent: set[int] | None = None,
        forming: bool = False,
        junk: bool = False,
        fail: str | None = None,
        delay: float = 0.0,
    ) -> None:
        self.interval = interval
        self.absent = absent or set()
        self.forming = forming
        self.junk = junk
        self.fail = fail
        self.delay = delay
        self.calls: list[dict[str, str]] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.calls.append({"path": request.url.path, **params})
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail == "429":
            return httpx.Response(429, headers={"Retry-After": "30"}, json={})
        if self.fail == "http":
            return httpx.Response(400, json={})
        if self.fail == "code":
            return httpx.Response(200, json={"retCode": 10001, "retMsg": "params error"})
        step_ms = STEP[self.interval] * 1000
        start, end, limit = int(params["start"]), int(params["end"]), int(params["limit"])
        first = -(-start // step_ms) * step_ms
        rows = []
        t = (end // step_ms) * step_ms
        while t >= first and len(rows) < limit:
            if t // 1000 not in self.absent:
                rows.append([str(t), "100.5", "101.5", "99.5", "100.75", "12.5", "1256.2"])
            t -= step_ms
        if self.forming:
            rows.insert(
                0,
                [
                    str((last_open(self.interval) + STEP[self.interval]) * 1000),
                    "1",
                    "1",
                    "1",
                    "1",
                    "1",
                    "1",
                ],
            )
        if self.junk and rows:
            rows.insert(1, ["x", "1", "1", "1", "1", "1", "1"])
            rows.insert(1, [str(first + 1), "1", "1", "1", "1", "1", "1"])  # off the grid
            rows.insert(1, [str(first), "nan", "1", "1", "1", "1", "1"])
        return httpx.Response(200, json={"retCode": 0, "retMsg": "OK", "result": {"list": rows}})

    def ranges(self) -> list[tuple[int, int]]:
        """
        (start, end) in seconds of every request, in the order they were made.
        """
        return [(int(c["start"]) // 1000, int(c["end"]) // 1000) for c in self.calls]


class HistoryCase(unittest.TestCase):
    bybit: FakeBybit

    def setUp(self) -> None:
        self.start_env(FakeBybit())
        clock = SimpleNamespace(time=lambda: NOW, monotonic=time.monotonic)
        patcher = mock.patch.object(candle_history, "time", clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start_env(self, bybit: FakeBybit) -> None:
        env = getattr(self, "env", None)
        if env is not None:
            env.close()
        self.bybit = bybit
        self.env = logged_in_env(public_transport=bybit.transport())
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.catalog = self.env.config.catalog_dir

    def get(self, interval: str = "1-MINUTE", **params: Any) -> Any:
        query = {"instrument_id": IID, "interval": interval, **params}
        return self.c.get(URL, params=query)

    def ok(self, interval: str = "1-MINUTE", **params: Any) -> dict[str, Any]:
        r = self.get(interval, **params)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def store(self, interval: str, open_times: list[int]) -> None:
        write_series(self.catalog, make_bars(interval, open_times))


def times(body: dict[str, Any]) -> list[int]:
    return [c["t"] for c in body["candles"]]


class TestAuthAndValidation(HistoryCase):
    def test_login_required_and_no_bybit_call(self) -> None:
        env = Env(public_transport=self.bybit.transport())
        self.addCleanup(env.close)  # never logged in
        r = env.client.get(URL, params={"instrument_id": IID, "interval": "1-MINUTE"})
        self.assertEqual(r.status_code, 401)
        self.assertNotIn("candles", r.text)
        self.assertEqual(env.client.get(URL).status_code, 401)  # malformed: still the login first
        self.assertEqual(self.bybit.calls, [])

    def test_get_only(self) -> None:
        self.assertEqual(self.c.post(URL, headers=self.env.mh, json={}).status_code, 405)
        self.assertEqual(self.c.delete(URL, headers=self.env.mh).status_code, 405)

    def test_malformed_requests_are_422_and_ask_nobody(self) -> None:
        bad_instruments = (
            "btcusdt-linear.bybit",
            "BTCUSDT.BYBIT",
            "BTCUSDT-LINEAR.BINANCE",
            "BTCUSDT-LINEAR.BYBIT;x",
            "",
            "../etc",
        )
        for bad in bad_instruments:
            r = self.c.get(URL, params={"instrument_id": bad, "interval": "1-MINUTE"})
            self.assertEqual(r.status_code, 422, bad)
            self.assertEqual(r.json()["error"], "bad_instrument", bad)
        for bad in ("1-SECOND", "5-SECOND", "30-SECOND", "2-HOUR", "1-WEEK", "1-minute", "", "1m"):
            r = self.get(bad)
            self.assertEqual(r.status_code, 422, bad)
            self.assertEqual(r.json()["error"], "bad_interval", bad)
        for params in (
            {"limit": 0},
            {"limit": 1501},
            {"limit": -1},
            {"limit": "x"},
            {"start": -1},
            {"start": "yesterday"},
            {"end": 1.5},
            {"end": 99_999_999_999},
        ):
            r = self.get(**params)
            self.assertEqual(r.status_code, 422, params)
            self.assertEqual(r.json()["error"], "validation_error", params)
        r = self.get(start=2000, end=1000)
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "bad_range")
        self.assertEqual(self.c.get(URL).status_code, 422)  # nothing given
        self.assertEqual(self.c.get(URL, params={"instrument_id": IID}).status_code, 422)
        self.assertEqual(self.bybit.calls, [])


class TestCatalogOnly(HistoryCase):
    def test_a_complete_catalog_asks_bybit_nothing(self) -> None:
        self.store("1-MINUTE", opens("1-MINUTE", 29))
        body = self.ok(limit=30)
        self.assertEqual(self.bybit.calls, [])
        self.assertEqual(times(body), opens("1-MINUTE", 29))
        self.assertEqual(body["count"], 30)
        self.assertEqual(body["fill"], {"status": "none", "bybit_calls": 0})
        self.assertEqual(body["sources"], {"catalog": 30, "bybit": 0})
        self.assertEqual(body["missing"], [])
        self.assertTrue(body["found"])
        self.assertEqual(body["bar_type"], f"{IID}-1-MINUTE-LAST-EXTERNAL")
        first = body["candles"][0]
        self.assertEqual(set(first), {"t", "o", "h", "l", "c", "v"})
        self.assertEqual(first["h"] - first["l"], 5)  # catalog prices as stored

    def test_the_newest_limit_candles_and_the_open_candle_is_never_returned(self) -> None:
        self.store("1-MINUTE", opens("1-MINUTE", 59))
        body = self.ok(limit=10)
        self.assertEqual(times(body), opens("1-MINUTE", 9))
        self.assertEqual(body["candles"][-1]["t"], last_open("1-MINUTE"))
        self.assertEqual(self.bybit.calls, [])
        # `end` in the future is clamped to the newest closed candle
        self.assertEqual(times(self.ok(limit=3, end=NOW + 99_999)), opens("1-MINUTE", 2))

    def test_start_and_end_select_a_window(self) -> None:
        self.store("1-MINUTE", opens("1-MINUTE", 59))
        wanted = opens("1-MINUTE", 20, 10)
        body = self.ok(start=wanted[0], end=wanted[-1])
        self.assertEqual(times(body), wanted)
        self.assertEqual(self.bybit.calls, [])
        # a start that is between two candles starts at the next one
        body = self.ok(start=wanted[0] - 30, end=wanted[-1])
        self.assertEqual(times(body), wanted)


class TestGapFill(HistoryCase):
    def test_a_hole_and_a_missing_tail_ask_exactly_those_ranges(self) -> None:
        present = opens("1-MINUTE", 29, 8) + opens("1-MINUTE", 4, 3)
        self.store("1-MINUTE", present)
        # missing: 7..5 back (a hole of 3) and 2..0 back (the tail of 3)
        body = self.ok(limit=30)
        hole, tail = opens("1-MINUTE", 7, 5), opens("1-MINUTE", 2, 0)
        self.assertEqual(
            self.bybit.ranges(), [(tail[0], tail[-1]), (hole[0], hole[-1])]
        )  # newest range first
        self.assertEqual(times(body), opens("1-MINUTE", 29))
        self.assertEqual(body["count"], 30)
        self.assertEqual(body["fill"], {"status": "complete", "bybit_calls": 2})
        self.assertEqual(body["sources"], {"catalog": 24, "bybit": 6})
        self.assertEqual(body["missing"], [])
        for call in self.bybit.calls:
            self.assertEqual(call["path"], "/v5/market/kline")
            self.assertEqual(
                (call["category"], call["symbol"], call["interval"]), ("linear", "BTCUSDT", "1")
            )
        # the filled candles carry Bybit's values
        filled = {c["t"]: c for c in body["candles"]}
        self.assertEqual(
            filled[hole[0]],
            {"t": hole[0], "o": 100.5, "h": 101.5, "l": 99.5, "c": 100.75, "v": 12.5},
        )

    def test_the_missing_head_of_a_window_is_asked_too(self) -> None:
        self.store("1-MINUTE", opens("1-MINUTE", 9))
        wanted_first = opens("1-MINUTE", 14)[0]
        body = self.ok(start=wanted_first, end=last_open("1-MINUTE"), limit=100)
        head = opens("1-MINUTE", 14, 10)
        self.assertEqual(self.bybit.ranges(), [(head[0], head[-1])])
        self.assertEqual(times(body), opens("1-MINUTE", 14))

    def test_an_empty_catalog_asks_for_the_whole_window_once(self) -> None:
        body = self.ok(limit=50)
        window = opens("1-MINUTE", 49)
        self.assertEqual(self.bybit.ranges(), [(window[0], window[-1])])
        self.assertEqual(times(body), window)
        self.assertFalse(body["found"])
        self.assertEqual(body["sources"], {"catalog": 0, "bybit": 50})

    def test_a_filled_range_is_cached_and_the_catalog_is_never_written(self) -> None:
        self.store("1-MINUTE", opens("1-MINUTE", 29, 4))
        before = tree(self.catalog)
        first = self.ok(limit=30)
        self.assertEqual(len(self.bybit.calls), 1)
        again = self.ok(limit=30)
        self.assertEqual(len(self.bybit.calls), 1, "the cache answers the second request")
        self.assertEqual(first["candles"], again["candles"])
        self.assertEqual(again["fill"]["bybit_calls"], 0)
        self.assertEqual(again["sources"], {"catalog": 26, "bybit": 4})
        self.assertEqual(tree(self.catalog), before, "the chart history never writes the catalog")

    def test_two_requests_at_once_ask_bybit_once(self) -> None:
        self.start_env(FakeBybit(delay=0.3))
        self.store("1-MINUTE", opens("1-MINUTE", 29, 4))
        bodies: list[dict[str, Any]] = []
        threads = [
            threading.Thread(target=lambda: bodies.append(self.get(limit=30).json()))
            for _ in range(2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(bodies), 2)
        self.assertEqual(len(self.bybit.calls), 1, "the second request waited and found the cache")
        self.assertEqual(times(bodies[0]), opens("1-MINUTE", 29))
        self.assertEqual(bodies[0]["candles"], bodies[1]["candles"])

    def test_an_exchange_gap_is_remembered_for_a_while_not_asked_each_time(self) -> None:
        absent = opens("1-MINUTE", 3, 3)[0]
        self.start_env(FakeBybit(absent={absent}))
        self.store("1-MINUTE", opens("1-MINUTE", 29, 6))
        body = self.ok(limit=30)
        self.assertEqual(len(self.bybit.calls), 1)
        self.assertEqual(body["count"], 29)
        self.assertEqual(body["fill"]["status"], "partial")
        self.assertEqual([m["bars"] for m in body["missing"]], [1])
        again = self.ok(limit=30)
        self.assertEqual(len(self.bybit.calls), 1, "the known hole is not requested again")
        self.assertEqual(again["count"], 29)
        self.assertEqual(again["fill"]["status"], "none")

    def test_unclosed_malformed_and_off_grid_klines_are_dropped(self) -> None:
        self.start_env(FakeBybit(forming=True, junk=True))
        body = self.ok(limit=5)
        self.assertEqual(times(body), opens("1-MINUTE", 4))
        for c in body["candles"]:
            self.assertLessEqual(c["t"], last_open("1-MINUTE"))
            self.assertEqual(c["t"] % 60, 0)

    def test_every_interval_is_mapped_to_its_native_bybit_size(self) -> None:
        self.assertEqual(set(CODE), set(candle_history.NATIVE_INTERVALS))
        for interval, code in CODE.items():
            with self.subTest(interval=interval):
                self.start_env(FakeBybit(interval))
                body = self.ok(interval, limit=4)
                self.assertEqual(candle_history.bybit_interval_code(interval), code)
                window = opens(interval, 3)
                self.assertEqual(self.bybit.ranges(), [(window[0], window[-1])])
                self.assertEqual(self.bybit.calls[0]["interval"], code)
                self.assertEqual(times(body), window)
                self.assertEqual(body["bar_type"], f"{IID}-{interval}-LAST-EXTERNAL")
                self.assertTrue(all(t % STEP[interval] == 0 for t in times(body)))

    def test_the_catalog_of_a_longer_interval_is_used_first(self) -> None:
        self.start_env(FakeBybit("1-HOUR"))
        self.store("1-HOUR", opens("1-HOUR", 9, 3) + opens("1-HOUR", 1, 0))
        body = self.ok("1-HOUR", limit=10)
        gap = opens("1-HOUR", 2, 2)
        self.assertEqual(self.bybit.ranges(), [(gap[0], gap[-1])])
        self.assertEqual(body["count"], 10)
        self.assertEqual(body["sources"], {"catalog": 9, "bybit": 1})

    def test_a_perpetual_and_a_spot_instrument_use_their_own_category(self) -> None:
        r = self.c.get(
            URL, params={"instrument_id": "ETHUSDT-SPOT.BYBIT", "interval": "5-MINUTE", "limit": 2}
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.bybit.calls[0]["category"], "spot")
        self.assertEqual(self.bybit.calls[0]["symbol"], "ETHUSDT")
        self.assertEqual(self.bybit.calls[0]["interval"], "5")


class TestCaps(HistoryCase):
    def test_pages_ranges_budget_and_time_are_capped(self) -> None:
        self.assertEqual(candle_history.MAX_CANDLES, 1500)
        self.assertEqual(candle_history.MAX_PAGES, 4)
        self.assertEqual(candle_history.MAX_RANGES, 8)
        self.assertEqual(candle_history.CALLS_PER_MINUTE, 30)
        self.assertEqual(candle_history.FILL_TIMEOUT, 15.0)
        self.assertEqual(candle_history.MAX_FILLS, 2)
        self.assertEqual(downloader.KLINE_LIMIT, 1000)

    def test_1500_candles_take_two_pages_and_the_page_cap_keeps_the_newest(self) -> None:
        body = self.ok(limit=1500)
        self.assertEqual(body["count"], 1500)
        self.assertEqual(len(self.bybit.calls), 2)  # 1000 + 500 (newest page first)
        self.assertEqual(int(self.bybit.calls[0]["end"]) // 1000, last_open("1-MINUTE"))
        self.assertEqual(self.bybit.calls[0]["limit"], "1000")
        with mock.patch.object(candle_history, "MAX_PAGES", 1):
            self.start_env(FakeBybit())
            body = self.ok(limit=1500)
        self.assertEqual(len(self.bybit.calls), 1)
        self.assertEqual(body["count"], 1000)
        self.assertEqual(times(body), opens("1-MINUTE", 999))  # the NEWEST page
        self.assertEqual(body["fill"]["status"], "partial")
        self.assertEqual(body["missing"][0]["bars"], 500)

    def test_at_most_max_ranges_are_asked_newest_first(self) -> None:
        # holes at 20, 18, 16, 14 back: four ranges
        present = [
            t
            for t in opens("1-MINUTE", 24)
            if t not in {opens("1-MINUTE", k, k)[0] for k in (20, 18, 16, 14)}
        ]
        self.store("1-MINUTE", present)
        with mock.patch.object(candle_history, "MAX_RANGES", 2):
            body = self.ok(limit=25)
        self.assertEqual(len(self.bybit.calls), 2)
        self.assertEqual(
            self.bybit.ranges(),
            [(opens("1-MINUTE", 14, 14)[0],) * 2, (opens("1-MINUTE", 16, 16)[0],) * 2],
        )
        self.assertEqual(body["fill"]["status"], "partial")
        self.assertEqual(body["count"], 23)

    def test_the_call_budget_per_coin_gives_a_rate_limited_answer(self) -> None:
        present = [
            t
            for t in opens("1-MINUTE", 24)
            if t not in {opens("1-MINUTE", k, k)[0] for k in (20, 10)}
        ]
        self.store("1-MINUTE", present)
        with mock.patch.object(candle_history, "CALLS_PER_MINUTE", 1):
            body = self.ok(limit=25)
            self.assertEqual(len(self.bybit.calls), 1)
            self.assertEqual(body["fill"]["status"], "rate_limited")
            self.assertEqual(body["count"], 24)  # the newest hole was filled first
            # another coin has its own budget
            r = self.c.get(
                URL,
                params={
                    "instrument_id": "ETHUSDT-LINEAR.BYBIT",
                    "interval": "1-MINUTE",
                    "limit": 3,
                },
            )
            self.assertEqual(r.json()["fill"]["status"], "complete")
            # the first coin is still over budget
            again = self.ok(limit=25)
            self.assertEqual(again["fill"]["status"], "rate_limited")
            self.assertEqual(len(self.bybit.calls), 2)

    def test_a_slow_bybit_hits_the_time_limit_and_the_catalog_part_is_still_returned(self) -> None:
        self.start_env(FakeBybit(delay=3.0))
        self.store("1-MINUTE", opens("1-MINUTE", 9, 3))
        with mock.patch.object(candle_history, "FILL_TIMEOUT", 0.3):
            t0 = time.monotonic()
            body = self.ok(limit=10)
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertEqual(body["fill"]["status"], "error")
        self.assertIn("in time", body["fill"]["message"])
        self.assertEqual(times(body), opens("1-MINUTE", 9, 3))

    def test_bybit_errors_never_fail_the_request(self) -> None:
        for fail in ("http", "code"):
            with self.subTest(fail=fail):
                self.start_env(FakeBybit(fail=fail))
                self.store("1-MINUTE", opens("1-MINUTE", 9, 3))
                body = self.ok(limit=10)
                self.assertEqual(body["fill"]["status"], "error")
                self.assertTrue(body["fill"]["message"])
                self.assertEqual(times(body), opens("1-MINUTE", 9, 3))
                self.assertEqual(body["count"], 7)

    def test_the_cache_is_bounded(self) -> None:
        cache = candle_history.KlineCache()
        series = ("LINEAR", "BTCUSDT", "1-MINUTE")
        cache.put(
            series,
            [
                {"t": 60 * k, "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}
                for k in range(candle_history.MAX_CACHE_ROWS + 50)
            ],
        )
        self.assertEqual(len(cache.rows[series]), candle_history.MAX_CACHE_ROWS)
        self.assertNotIn(0, cache.rows[series])  # the oldest went
        for k in range(candle_history.MAX_CACHE_SERIES + 5):
            cache.put(
                ("LINEAR", f"C{k}USDT", "1-MINUTE"),
                [{"t": 60, "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}],
            )
        self.assertEqual(len(cache.rows), candle_history.MAX_CACHE_SERIES)
        self.assertNotIn(series, cache.rows)

    def test_the_budget_window_slides(self) -> None:
        now = [1000.0]
        cache = candle_history.KlineCache(clock=lambda: now[0])
        coin = ("LINEAR", "BTCUSDT")
        for _ in range(candle_history.CALLS_PER_MINUTE):
            cache.spend(coin)
        self.assertEqual(cache.budget_left(coin), 0)
        now[0] += 61
        self.assertEqual(cache.budget_left(coin), candle_history.CALLS_PER_MINUTE)


class TestOverallBudget(HistoryCase):
    def coin(self, n: int, interval: str = "1-MINUTE", **params: Any) -> Any:
        iid = f"C{n:03d}USDT-LINEAR.BYBIT"
        return self.c.get(
            URL, params={"instrument_id": iid, "interval": interval, "limit": 2, **params}
        )

    def test_many_coins_share_one_overall_budget_with_a_fair_first_page(self) -> None:
        self.assertEqual(candle_history.GLOBAL_CALLS_PER_MINUTE, 120)
        self.assertEqual(candle_history.GLOBAL_HARD_CALLS_PER_MINUTE, 180)
        with (
            mock.patch.object(candle_history, "GLOBAL_CALLS_PER_MINUTE", 10),
            mock.patch.object(candle_history, "GLOBAL_HARD_CALLS_PER_MINUTE", 15),
        ):
            bodies = [self.coin(n).json() for n in range(25)]
        statuses = [b["fill"]["status"] for b in bodies]
        self.assertEqual(len(self.bybit.calls), 15, "never more than the hard cap in a minute")
        # past the soft cap a request still gets its first page: candles, not an empty chart
        self.assertEqual(statuses[:15], ["complete"] * 15)
        self.assertTrue(all(b["count"] == 2 for b in bodies[:15]))
        self.assertEqual(set(statuses[15:]), {"rate_limited"})
        self.assertTrue(all(b["count"] == 0 for b in bodies[15:]))

    def test_past_the_soft_cap_only_the_first_page_is_made(self) -> None:
        with (
            mock.patch.object(candle_history, "GLOBAL_CALLS_PER_MINUTE", 3),
            mock.patch.object(candle_history, "GLOBAL_HARD_CALLS_PER_MINUTE", 100),
        ):
            for n in range(3):
                self.coin(n)
            before = len(self.bybit.calls)
            body = self.coin(50, limit=1500).json()
        self.assertEqual(len(self.bybit.calls) - before, 1, "the first page only")
        self.assertEqual(body["fill"]["status"], "rate_limited")
        self.assertEqual(body["count"], 1000)  # the newest page

    def test_a_429_raises_at_once_instead_of_sleeping(self) -> None:
        self.start_env(FakeBybit(fail="429"))
        t0 = time.monotonic()
        body = self.ok(limit=2)
        self.assertLess(time.monotonic() - t0, 5.0)
        self.assertEqual(body["fill"]["status"], "error")
        self.assertEqual(len(self.bybit.calls), 1)

    def test_every_http_attempt_is_charged_and_a_failure_is_not_retried_inside(self) -> None:
        self.start_env(FakeBybit(fail="http"))
        body = self.ok(limit=2)
        self.assertEqual(body["fill"]["status"], "error")
        self.assertEqual(len(self.bybit.calls), 1)
        cache = candle_history.KlineCache()
        cache.spend(("LINEAR", "BTCUSDT"))
        self.assertEqual(cache.global_budget_left(), candle_history.GLOBAL_CALLS_PER_MINUTE - 1)
        self.assertEqual(
            cache.budget_left(("LINEAR", "BTCUSDT")), candle_history.CALLS_PER_MINUTE - 1
        )

    def test_bookkeeping_stays_bounded_over_many_coins(self) -> None:
        cache = candle_history.KlineCache()
        for n in range(500):
            coin = ("LINEAR", f"C{n}USDT")
            cache.spend(coin)
            cache.lock_for(coin)
            cache.remember_hole((*coin, "1-MINUTE"), 1, 2)
            cache.put((*coin, "1-MINUTE"), [{"t": 60, "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}])
        self.assertLessEqual(len(cache.calls), candle_history.MAX_COINS)
        self.assertLessEqual(len(cache.locks), candle_history.MAX_COINS)
        self.assertLessEqual(len(cache.holes), candle_history.MAX_CACHE_SERIES)
        self.assertLessEqual(len(cache.rows), candle_history.MAX_CACHE_SERIES)

    def test_a_held_lock_is_never_dropped_and_expired_entries_go(self) -> None:
        now = [0.0]
        cache = candle_history.KlineCache(clock=lambda: now[0])
        held = ("LINEAR", "HELDUSDT")
        lock = cache.lock_for(held)
        asyncio.run(lock.acquire())
        for n in range(candle_history.MAX_COINS + 50):
            cache.lock_for(("LINEAR", f"C{n}USDT"))
        self.assertIs(cache.locks.get(held), lock)
        cache.spend(held)
        cache.remember_hole((*held, "1-MINUTE"), 1, 2)
        now[0] += 3600
        self.assertEqual(cache.budget_left(held), candle_history.CALLS_PER_MINUTE)
        self.assertNotIn(held, cache.calls)
        self.assertFalse(cache.is_known_hole((*held, "1-MINUTE"), 1, 2))
        self.assertEqual(len(cache.holes), 0)

    def test_the_newest_closed_candle_is_not_remembered_as_a_hole(self) -> None:
        newest = last_open("1-MINUTE")
        self.start_env(FakeBybit(absent={newest}))
        self.store("1-MINUTE", opens("1-MINUTE", 9, 1))
        body = self.ok(limit=10)
        self.assertEqual(len(self.bybit.calls), 1)
        self.assertEqual(body["count"], 9)
        self.ok(limit=10)
        self.assertEqual(len(self.bybit.calls), 2, "the tail is asked again at once")

    def test_an_unknown_instrument_costs_no_bybit_call(self) -> None:
        from platform_api import instruments_sync

        row = instruments_sync.parse_instrument(
            "LINEAR",
            {
                "symbol": "BTCUSDT",
                "baseCoin": "BTC",
                "quoteCoin": "USDT",
                "status": "Trading",
                "contractType": "LinearPerpetual",
                "priceFilter": {"tickSize": "0.1"},
                "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001", "maxOrderQty": "100"},
                "leverageFilter": {"maxLeverage": "100.00"},
            },
        )
        self.assertIsNotNone(row)
        self.env.app.state.platform.db.instruments_apply("LINEAR", [row], 1.0)
        known = self.ok(limit=2)
        self.assertEqual(known["fill"]["status"], "complete")
        calls = len(self.bybit.calls)
        r = self.c.get(
            URL,
            params={"instrument_id": "FAKEUSDT-LINEAR.BYBIT", "interval": "1-MINUTE", "limit": 2},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["fill"]["status"], "unknown_instrument")
        self.assertEqual(r.json()["count"], 0)
        self.assertEqual(len(self.bybit.calls), calls)


class TestCatalogAccess(HistoryCase):
    def test_a_writer_holding_the_lock_gives_503_and_asks_bybit_nothing(self) -> None:
        self.store("1-MINUTE", opens("1-MINUTE", 29))
        with catalog_ops.write_lock(self.catalog):
            r = self.get(limit=30)
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual(r.json()["error"], "catalog_busy")
        self.assertEqual(r.headers.get("retry-after"), "2")
        self.assertEqual(self.bybit.calls, [])

    def test_too_many_concurrent_reads_give_up_at_once(self) -> None:
        self.store("1-MINUTE", opens("1-MINUTE", 29))
        taken = [
            monitor_bars._SLOTS.acquire(blocking=False) for _ in range(monitor_bars.MAX_CONCURRENT)
        ]
        try:
            r = self.get(limit=30)
        finally:
            for ok in taken:
                if ok:
                    monitor_bars._SLOTS.release()
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["error"], "catalog_busy")
        self.assertEqual(self.get(limit=30).status_code, 200)

    def test_an_unreadable_catalog_is_503_unavailable(self) -> None:
        with mock.patch.object(candle_history, "read_catalog_candles", side_effect=OSError("disk")):
            r = self.get()
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["error"], "catalog_unavailable")
        self.assertNotIn("disk", r.text)

    def test_a_missing_catalog_directory_is_just_empty(self) -> None:
        self.assertFalse(self.catalog.exists())
        body = self.ok(limit=3)
        self.assertFalse(body["found"])
        self.assertEqual(body["count"], 3)  # all from Bybit
        self.assertFalse(self.catalog.exists(), "the read never creates the catalog")

    def test_the_request_log_has_no_secret_and_json_is_plain(self) -> None:
        body = self.ok(limit=2)
        json.dumps(body)
        self.assertNotIn("api_key", json.dumps(body).lower())


if __name__ == "__main__":
    unittest.main()
