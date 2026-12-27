"""
Data layer tests: catalog merge semantics, the Bybit kline downloader (mock transport), the data
job endpoints and the recording status endpoint.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import httpx

from platform_api import catalog_ops, downloader
from platform_worker import fixtures

from .helpers import FakeRedis, logged_in_env

INSTRUMENT = fixtures.make_instrument()
BAR_MS = 60_000


def make_klines(count: int, start_ms: int) -> list[list[str]]:
    """
    Kline rows (oldest first) in Bybit's string format.
    """
    rows = []
    price = 60000.0
    for k in range(count):
        o = price
        c = round(price + ((k * 37) % 21 - 10) * 0.7, 1)
        h, low = max(o, c) + 1.0, min(o, c) - 1.0
        price = c
        rows.append(
            [
                str(start_ms + k * BAR_MS),
                f"{o:.1f}",
                f"{h:.1f}",
                f"{low:.1f}",
                f"{c:.1f}",
                "12.345",
                "740000",
            ],
        )
    return rows


class FakeBybit:
    """
    httpx MockTransport handler emulating `/v5/market/kline` (newest first, limit, start/end).
    """

    def __init__(self, rows: list[list[str]], failures: list[httpx.Response] | None = None) -> None:
        self.rows = rows
        self.failures = failures or []
        self.requests: list[dict[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.requests.append(params)
        if self.failures:
            return self.failures.pop(0)
        start, end = int(params["start"]), int(params["end"])
        limit = int(params["limit"])
        sel = [r for r in self.rows if start <= int(r[0]) <= end]
        sel.sort(key=lambda r: -int(r[0]))
        return httpx.Response(
            200, json={"retCode": 0, "retMsg": "OK", "result": {"list": sel[:limit]}}
        )


def client_for(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="https://api.test", transport=httpx.MockTransport(handler))


class TestParseRequest(unittest.TestCase):
    base = {
        "symbols": ["btcusdt"],
        "product": "linear",
        "interval": "1-minute",
        "start": "2026-10-01T00:00:00Z",
        "end": "2026-10-02T00:00:00Z",
    }

    def parse(self, **kw: Any) -> downloader.DownloadRequest:
        return downloader.parse_request({**self.base, **kw}, now_ms=int(time.time() * 1000))

    def test_valid(self) -> None:
        req = self.parse()
        self.assertEqual(
            (req.symbols, req.product, req.interval), (("BTCUSDT",), "LINEAR", "1-MINUTE")
        )
        self.assertEqual(req.end_ms - req.start_ms, 86_400_000)

    def test_rejections(self) -> None:
        for kw in (
            {"symbols": []},
            {"symbols": ["BTC/USDT"]},
            {"symbols": ["A" * 25]},
            {"symbols": ["X"] * 11},
            {"product": "OPTION"},
            {"interval": "7-MINUTE"},
            {"start": "yesterday"},
            {"end": "2026-09-01T00:00:00Z"},
            {"start": "2020-01-01T00:00:00Z", "end": "2026-10-01T00:00:00Z"},
        ):
            with self.subTest(kw=kw), self.assertRaises(downloader.DownloadError):
                self.parse(**kw)

    def test_end_is_clamped_to_now(self) -> None:
        req = downloader.parse_request(
            {**self.base, "end": "2999-01-01T00:00:00Z"}, now_ms=1_800_000_000_000
        )
        self.assertEqual(req.end_ms, 1_800_000_000_000)


class TestRowsToBars(unittest.TestCase):
    def test_drops_unfinished_and_sets_close_time(self) -> None:
        from nautilus_trader.model import BarType

        rows = make_klines(3, 1_760_000_040_000)
        bar_type = BarType.from_str(f"{INSTRUMENT.id}-1-MINUTE-LAST-EXTERNAL")
        now_ns = (1_760_000_040_000 + 2 * BAR_MS + 30_000) * 1_000_000  # third bar still forming
        bars = downloader.rows_to_bars(rows, INSTRUMENT, bar_type, "1-MINUTE", now_ns)
        self.assertEqual(len(bars), 2)
        self.assertEqual(int(bars[0].ts_event), (1_760_000_040_000 + BAR_MS) * 1_000_000)
        self.assertEqual(int(bars[0].ts_init), int(bars[0].ts_event))
        self.assertEqual(str(bars[0].open), "60000.00")

    def test_malformed_rows_are_skipped(self) -> None:
        from nautilus_trader.model import BarType

        rows = make_klines(2, 1_760_000_040_000)
        rows[0][2] = "1.0"  # high below low -> invalid bar
        bar_type = BarType.from_str(f"{INSTRUMENT.id}-1-MINUTE-LAST-EXTERNAL")
        bars = downloader.rows_to_bars(rows, INSTRUMENT, bar_type, "1-MINUTE", 2**62)
        self.assertEqual(len(bars), 1)


class TestFetchKlines(unittest.IsolatedAsyncioTestCase):
    async def test_paginates_backwards_without_gaps_or_duplicates(self) -> None:
        start = 1_760_000_040_000
        rows = make_klines(2500, start)
        server = FakeBybit(rows)
        async with client_for(server) as client:
            got = await downloader.fetch_klines(
                client,
                "LINEAR",
                "BTCUSDT",
                "1-MINUTE",
                start,
                start + 2499 * BAR_MS,
                lambda oldest: None,
                lambda: False,
            )
        self.assertEqual([r[0] for r in got], [r[0] for r in rows])
        self.assertEqual(len(server.requests), 3)
        self.assertTrue(
            all(p["category"] == "linear" and p["interval"] == "1" for p in server.requests)
        )

    async def test_retries_rate_limits_and_server_errors(self) -> None:
        start = 1_760_000_040_000
        rows = make_klines(10, start)
        failures = [
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(200, json={"retCode": 10006, "retMsg": "Too many visits", "result": {}}),
            httpx.Response(502),
        ]
        server = FakeBybit(rows, failures)
        with mock.patch("platform_api.downloader.asyncio.sleep", new=mock.AsyncMock()):
            async with client_for(server) as client:
                got = await downloader.fetch_klines(
                    client,
                    "LINEAR",
                    "BTCUSDT",
                    "1-MINUTE",
                    start,
                    start + 9 * BAR_MS,
                    lambda o: None,
                    lambda: False,
                )
        self.assertEqual(len(got), 10)
        self.assertEqual(len(server.requests), 4)

    async def test_exchange_error_is_surfaced(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={"retCode": 10001, "retMsg": "params error", "result": {}}
            )

        async with client_for(handler) as client:
            with self.assertRaises(downloader.DownloadError) as ctx:
                await downloader.fetch_klines(
                    client,
                    "LINEAR",
                    "NOPE",
                    "1-MINUTE",
                    0,
                    10 * BAR_MS,
                    lambda o: None,
                    lambda: False,
                )
        self.assertIn("params error", str(ctx.exception))

    async def test_cancel(self) -> None:
        async with client_for(FakeBybit([])) as client:
            with self.assertRaises(downloader.DownloadError):
                await downloader.fetch_klines(
                    client,
                    "LINEAR",
                    "X",
                    "1-MINUTE",
                    0,
                    10,
                    lambda o: None,
                    lambda: True,
                )


class TestPublicInstruments(unittest.IsolatedAsyncioTestCase):
    async def test_lists_trading_perpetuals_only(self) -> None:
        pages = [
            {
                "list": [
                    {
                        "symbol": "BTCUSDT",
                        "status": "Trading",
                        "baseCoin": "BTC",
                        "quoteCoin": "USDT",
                    },
                    {
                        "symbol": "BTCUSDT-06NOV26",
                        "status": "Trading",
                        "baseCoin": "BTC",
                        "quoteCoin": "USDT",
                    },
                    {
                        "symbol": "OLDUSDT",
                        "status": "Closed",
                        "baseCoin": "OLD",
                        "quoteCoin": "USDT",
                    },
                ],
                "nextPageCursor": "c2",
            },
            {
                "list": [
                    {
                        "symbol": "ETHUSDT",
                        "status": "Trading",
                        "baseCoin": "ETH",
                        "quoteCoin": "USDT",
                    }
                ]
            },
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"retCode": 0, "result": pages.pop(0)})

        async with client_for(handler) as client:
            out = await downloader.list_public_instruments(client, "LINEAR")
        self.assertEqual(
            [i["instrument_id"] for i in out], ["BTCUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"]
        )


class TestRunDownloadIntoCatalog(unittest.IsolatedAsyncioTestCase):
    async def test_idempotent_and_merge_safe(self) -> None:
        start = (int(time.time()) // 3600 - 50) * 3600 * 1000  # fully in the past
        rows = make_klines(1800, start)  # 30 hours of 1-minute bars
        server = FakeBybit(rows)

        async def fake_instrument(product: str, symbol: str) -> Any:
            return INSTRUMENT

        def request(first: int, last: int, full: bool = False) -> downloader.DownloadRequest:
            return downloader.DownloadRequest(
                ("BTCUSDT",),
                "LINEAR",
                "1-MINUTE",
                start + first * BAR_MS,
                start + last * BAR_MS,
                full,
            )

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(downloader, "fetch_instrument", fake_instrument),
        ):
            catalog = Path(tmp) / "catalog"

            async def go(first: int, last: int, full: bool = False) -> dict:
                async with client_for(server) as client:
                    out = await downloader.run_download(
                        request(first, last, full),
                        catalog,
                        "x",
                        lambda f, m: None,
                        lambda: False,
                        client,
                    )
                return out["BTCUSDT"]

            a = await go(0, 999)
            self.assertEqual((a["bars_fetched"], a["bars_added"]), (1000, 1000))
            again = await go(0, 999, full=True)  # D1: full_refresh keeps the idempotent re-fetch
            self.assertEqual((again["bars_fetched"], again["bars_added"]), (1000, 0))
            gap_only = await go(0, 999)  # D1 default: nothing missing, nothing fetched
            self.assertEqual((gap_only["bars_fetched"], gap_only["bars_added"]), (0, 0))
            overlap = await go(500, 1799, full=True)
            self.assertEqual((overlap["bars_fetched"], overlap["bars_added"]), (1300, 800))
            listing = catalog_ops.list_catalog(catalog)
            self.assertEqual(listing["bar_types"][0]["rows"], 1800)
            self.assertEqual(len(listing["bar_types"][0]["segments"]), 1)
            self.assertEqual(len(listing["instruments"]), 1)


class TestMergeBars(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "catalog"
        self.cat = catalog_ops.open_catalog(self.path)
        self.bars = fixtures.make_bars(INSTRUMENT, 300)
        self.bt = str(self.bars[0].bar_type)

    def merge(self, bars: list) -> int:
        with catalog_ops.write_lock(self.path):
            return catalog_ops.merge_bars(self.path, self.cat, self.bt, bars)

    def count(self) -> int:
        from nautilus_trader.model import NautilusDataType

        return len(self.cat.query(NautilusDataType.Bar, identifiers=[self.bt]))

    def test_heals_holes_inside_existing_intervals(self) -> None:
        self.assertEqual(self.merge(self.bars[:100]), 100)
        self.assertEqual(self.merge(self.bars[200:]), 100)
        self.assertEqual(self.count(), 200)
        self.assertEqual(self.merge(self.bars[50:250]), 100)  # fills the hole 100..199
        self.assertEqual(self.count(), 300)
        self.assertEqual(self.merge(self.bars), 0)
        self.assertEqual(self.count(), 300)
        # the recovery copy lives INSIDE the catalog volume and is cleaned up afterwards
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["catalog"])
        self.assertFalse((self.path / ".recovery").exists())

    def test_listing_coalesces_adjacent_files_into_one_segment(self) -> None:
        self.merge(self.bars[:100])
        self.merge(self.bars[100:200])  # a second file directly after the first
        self.merge(self.bars[250:])  # separated by a real gap
        listing = catalog_ops.list_catalog(self.path)
        self.assertEqual(len(listing["bar_types"][0]["segments"]), 2)
        self.assertEqual(listing["bar_types"][0]["rows"], 250)

    def test_duplicates_within_one_batch(self) -> None:
        self.assertEqual(self.merge([*self.bars[:10], *self.bars[5:15]]), 15)
        self.assertEqual(self.count(), 15)

    def test_crash_between_delete_and_rewrite_is_restored_on_the_next_write(self) -> None:
        from nautilus_trader.model import NautilusDataType

        self.merge(self.bars[:100])
        # simulate the crash window of merge_bars: recovery copy written, span deleted, no rewrite
        recovery = catalog_ops.open_catalog(self.path / ".recovery" / "merge-crashed")
        recovery.write_bars(self.bars[:100])
        self.cat.delete_data_range(
            NautilusDataType.Bar, self.bt, int(self.bars[0].ts_init), int(self.bars[99].ts_init)
        )
        self.assertEqual(self.count(), 0)
        with catalog_ops.write_lock(self.path):
            restored = catalog_ops.restore_recoveries(self.path, self.cat)
        self.assertEqual(restored, 100)
        self.assertEqual(self.count(), 100)
        self.assertFalse((self.path / ".recovery").exists())

    def test_downloader_write_restores_first(self) -> None:
        recovery = catalog_ops.open_catalog(self.path / ".recovery" / "merge-crashed")
        recovery.write_bars(self.bars[:50])
        downloader.write_symbol(self.path, INSTRUMENT, self.bt, self.bars[50:60])
        self.assertEqual(self.count(), 60)

    def test_shared_read_lock_waits_for_a_writer_but_never_forever(self) -> None:
        import time as _time

        with catalog_ops.write_lock(self.path):
            t0 = _time.time()
            with catalog_ops.read_lock(self.path, timeout=0.5):
                pass
            self.assertGreaterEqual(_time.time() - t0, 0.4)
        t0 = _time.time()
        with catalog_ops.read_lock(self.path, timeout=5):
            pass
        self.assertLess(_time.time() - t0, 1)

    def test_instrument_written_once(self) -> None:
        self.assertTrue(catalog_ops.ensure_instrument(self.cat, INSTRUMENT))
        self.assertFalse(catalog_ops.ensure_instrument(self.cat, INSTRUMENT))

    def test_lock_is_exclusive_across_handles(self) -> None:
        with catalog_ops.write_lock(self.path), self.assertRaises(TimeoutError):
            with catalog_ops.write_lock(self.path, timeout=0.5):
                pass

    def test_parse_bar_type(self) -> None:
        self.assertEqual(
            catalog_ops.parse_bar_type("BTCUSDT-LINEAR.BYBIT-5-MINUTE-LAST-EXTERNAL")["interval"],
            "5-MINUTE",
        )


class TestDataEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        self.redis = FakeRedis()
        self.env = logged_in_env(redis=self.redis)
        self.addCleanup(self.env.close)
        self.c = self.env.client

    def test_catalog_listing_empty_then_populated(self) -> None:
        self.assertEqual(
            self.c.get("/api/data/catalog").json(), {"instruments": [], "bar_types": []}
        )
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        cat.write_instruments([INSTRUMENT])
        cat.write_bars(fixtures.make_bars(INSTRUMENT, 100))
        data = self.c.get("/api/data/catalog").json()
        bt = data["bar_types"][0]
        self.assertEqual((bt["interval"], bt["rows"]), ("1-MINUTE", 100))
        self.assertTrue(bt["start"] and bt["end"])
        self.assertEqual(data["instruments"][0]["instrument_id"], "BTCUSDT-LINEAR.BYBIT")

    def test_download_validation(self) -> None:
        r = self.c.post("/api/data/download", json={"symbols": ["BTCUSDT"]}, headers=self.env.mh)
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "bad_request")

    def test_download_job_lifecycle(self) -> None:
        async def fake_run(request, catalog, base, progress, cancelled, client=None):  # type: ignore[no-untyped-def]
            progress(0.5, "half way")
            await asyncio.sleep(0.05)
            return {"BTCUSDT": {"bars_fetched": 10, "bars_added": 10}}

        body = {
            "symbols": ["BTCUSDT"],
            "product": "LINEAR",
            "interval": "1-MINUTE",
            "start": "2026-10-01T00:00:00Z",
            "end": "2026-10-02T00:00:00Z",
        }
        with mock.patch("platform_api.data_jobs.run_download", fake_run):
            r = self.c.post("/api/data/download", json=body, headers=self.env.mh)
            self.assertEqual(r.status_code, 202, r.text)
            job_id = r.json()["id"]
            deadline = time.time() + 5
            state = {}
            while time.time() < deadline:
                state = self.c.get(f"/api/data/jobs/{job_id}").json()
                if state["state"] in ("completed", "failed"):
                    break
                time.sleep(0.05)
        self.assertEqual(state["state"], "completed", state)
        self.assertEqual(state["progress"], 1.0)
        self.assertEqual(state["results"]["BTCUSDT"]["bars_added"], 10)
        self.assertEqual(len(self.c.get("/api/data/jobs").json()["jobs"]), 1)

    def test_failed_download_job_reports_message(self) -> None:
        async def fake_run(*a, **k):  # type: ignore[no-untyped-def]
            raise downloader.DownloadError("Bybit has no LINEAR instrument NOPEUSDT")

        body = {
            "symbols": ["NOPEUSDT"],
            "start": "2026-10-01T00:00:00Z",
            "end": "2026-10-02T00:00:00Z",
        }
        with mock.patch("platform_api.data_jobs.run_download", fake_run):
            job_id = self.c.post("/api/data/download", json=body, headers=self.env.mh).json()["id"]
            deadline = time.time() + 5
            while time.time() < deadline:
                state = self.c.get(f"/api/data/jobs/{job_id}").json()
                if state["state"] != "queued" and state["state"] != "running":
                    break
                time.sleep(0.05)
        self.assertEqual(state["state"], "failed")
        self.assertIn("NOPEUSDT", state["message"])

    def test_recording_status(self) -> None:
        empty = self.c.get("/api/data/recording").json()
        self.assertFalse(empty["recorder"]["alive"])
        prefix = f"{self.env.config.streams_prefix}:stream:data.bars."
        self.redis.stream_lengths[prefix + "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"] = 12
        self.redis.values[self.env.config.recorder_status_key] = json.dumps(
            {"bars_written_total": 5, "last_flush": time.time()}
        )
        self.env.publish_node_status(record_bars={"enabled": True, "bar_spec": "1-MINUTE-LAST"})
        data = self.c.get("/api/data/recording").json()
        self.assertTrue(data["recorder"]["alive"])
        self.assertEqual(data["recorder"]["bars_written_total"], 5)
        self.assertEqual(data["streams"][0]["entries"], 12)
        self.assertTrue(data["node_recording"]["enabled"])


if __name__ == "__main__":
    unittest.main()
