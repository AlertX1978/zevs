"""
Patch D64: the realistic backtest mode, the API side. No network (a test that would reach Bybit fails loudly).

* the request: `mode` and `slippage_bps` (validation, defaults, what is stored and what a job file carries), the
  list and the result carry the mode;
* the mark price candles in the downloader (path, five-field rows, volume 0, merge, holes, the LAST paths unchanged),
  the catalog listing label and the rule that a MARK series is never a strategy series;
* the data phase of a job (`downloading_data`): realistic jobs download the missing mark candles first, Bybit
  unreachable fails the job with a message that says Fast mode still works, a job with all its data is queued at once;
* the coverage guard (both modes): the missing series are downloaded, a series that still does not
  cover the period fails the job and names the series and the range, a warm-up that is only partly there does not.
"""

from __future__ import annotations

import asyncio
import json
import socket
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import httpx

from platform_api import backtest_prep, catalog_ops, data_jobs, downloader
from platform_api.backtests import REALISTIC_MAX_DAYS, BacktestRequest, SlippageParams
from platform_api.downloader import DownloadError
from platform_worker import fixtures
from platform_worker import realistic as worker_realistic

from .helpers import logged_in_env
from .test_api import golden_graph
from .test_data import INSTRUMENT, FakeBybit, client_for, make_klines

START = "2025-10-09T08:53:00Z"  # the first minute of `fixtures.make_bars`
END = "2025-10-09T09:43:00Z"  # 50 minutes later
MIN_MS = 60_000
START_MS = fixtures.T0_NS // 1_000_000
IID = "BTCUSDT-LINEAR.BYBIT"
MARK_TYPE = f"{IID}-1-MINUTE-MARK-EXTERNAL"
LAST_TYPE = f"{IID}-1-MINUTE-LAST-EXTERNAL"
HOUR_TYPE = f"{IID}-1-HOUR-LAST-EXTERNAL"

_real_connect = socket.socket.connect


def setUpModule() -> None:  # noqa: N802 - unittest hook
    def guarded(self: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) else None
        if host is not None and host not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError(f"test tried to reach the network: {address!r}")
        return _real_connect(self, address)

    patcher = mock.patch.object(socket.socket, "connect", guarded)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def series(
    interval: str,
    first_open_ms: int,
    last_open_ms: int,
    price_type: str = "LAST",
    price: float = 60000.0,
) -> list[Any]:
    """
    Completed candles of one series (close-time stamps) from the open `first_open_ms` to the open `last_open_ms`.
    """
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    step = {"1-MINUTE": 60_000, "1-HOUR": 3_600_000}[interval]
    bar_type = BarType.from_str(f"{IID}-{interval}-{price_type}-EXTERNAL")
    out = []
    for open_ms in range(first_open_ms // step * step, last_open_ms + 1, step):
        ts = (open_ms + step) * 1_000_000
        out.append(
            Bar(
                bar_type,
                Price(price, 2),
                Price(price + 5, 2),
                Price(price - 5, 2),
                Price(price, 2),
                Quantity(0 if price_type == "MARK" else 10, 3),
                ts,
                ts,
            )
        )
    return out


def write(env: Any, *chunks: list[Any]) -> None:
    cat = catalog_ops.open_catalog(env.config.catalog_dir)
    cat.write_instruments([INSTRUMENT])
    for chunk in chunks:
        if chunk:
            cat.write_bars(chunk)


class FakeDownloads:
    """
    Stands in for `run_download` of the data jobs: records the requests and, per request, writes the candles `fill`
    says (or raises). Nothing leaves the process.
    """

    def __init__(self, env: Any, fill: Any = None, fail: str | None = None) -> None:
        self.env, self.fill, self.fail = env, fill, fail
        self.requests: list[downloader.DownloadRequest] = []

    async def __call__(
        self, request: Any, catalog_path: Any, base_url: Any, progress: Any, cancelled: Any
    ) -> dict[str, Any]:
        self.requests.append(request)
        progress(0.5, "fake")
        if self.fail:
            raise DownloadError(self.fail)
        if self.fill is not None:
            bars = self.fill(request)
            if bars:
                symbol = request.symbols[0]
                bar_type = f"{symbol}-{request.product}.BYBIT-{request.interval}-{request.price_type}-EXTERNAL"
                await asyncio.to_thread(
                    downloader.write_symbol, catalog_path, INSTRUMENT, bar_type, bars
                )
        return {request.symbols[0]: {"bars_added": 0}}


def beat(env: Any, features: list[str] | None = None, age: float = 0.0) -> None:
    """
    The heartbeat of the backtester (`jobs/status/_worker.json`), as the current worker writes it.
    """
    doc: dict[str, Any] = {"ts": time.time() - age}
    if features is not None:
        doc["features"] = features
    (env.config.jobs_dir / "status" / "_worker.json").write_text(json.dumps(doc))


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        beat(self.env, ["realistic"])
        self.c = self.env.client
        self.sid = self.create(golden_graph("ema_cross"))
        write(self.env, fixtures.make_bars(INSTRUMENT, 50))

    def create(self, graph: dict[str, Any], name: str = "S") -> str:
        r = self.c.post("/api/strategies", json={"name": name, "graph": graph}, headers=self.env.mh)
        self.assertIn(r.status_code, (200, 201), r.text)
        return r.json()["id"]

    def start(self, sid: str | None = None, **over: Any) -> Any:
        body = {
            "source": "strategy",
            "strategy_id": sid or self.sid,
            "start": START,
            "end": END,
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


class TestTheRequest(Base):
    def test_a_job_is_fast_unless_it_says_otherwise(self) -> None:
        r = self.start()
        self.assertEqual(r.status_code, 202, r.text)
        job = r.json()
        self.assertEqual((job["mode"], job["slippage_bps"]), ("fast", None))
        # a fast job's file is the file it always was: no new key (the sandbox reads a missing mode as fast)
        self.assertNotIn("mode", self.job_file(job["id"]))
        self.assertNotIn("slippage_bps", self.job_file(job["id"]))
        got = self.c.get(f"/api/backtests/{job['id']}").json()
        self.assertEqual(got["mode"], "fast")
        self.assertEqual(
            [b["mode"] for b in self.c.get("/api/backtests").json()["backtests"]], ["fast"]
        )

    def test_a_fast_job_ignores_slippage_it_is_given(self) -> None:
        job = self.start(slippage_bps={"stop": 9}).json()
        self.assertEqual((job["mode"], job["slippage_bps"]), ("fast", None))
        self.assertNotIn("slippage_bps", self.job_file(job["id"]))

    def test_bad_values_are_refused(self) -> None:
        for bad in (
            {"mode": "fancy"},
            {"mode": "REALISTIC"},
            {"mode": "realistic", "slippage_bps": {"stop": -1}},
            {"mode": "realistic", "slippage_bps": {"target": -0.5}},
            {"mode": "realistic", "slippage_bps": {"candle_close": 100.1}},
            {"mode": "realistic", "slippage_bps": {"slow": 1}},
            {"mode": "realistic", "slippage_bps": {"stop": None}},
            {"mode": "fast", "slippage_bps": {"stop": 101}},
        ):
            r = self.start(**bad)
            self.assertEqual(r.status_code, 422, (bad, r.text))
        self.assertEqual(list((self.env.config.jobs_dir / "inbox").glob("*.json")), [])

    def test_the_model_defaults_and_limits(self) -> None:
        self.assertEqual(
            SlippageParams().model_dump(), {"candle_close": 1.0, "stop": 5.0, "target": 0.0}
        )
        self.assertEqual(BacktestRequest(start="a", end="b").mode, "fast")
        # the sandbox and the API hold the same longest period
        self.assertEqual(REALISTIC_MAX_DAYS, worker_realistic.MAX_PERIOD_DAYS)
        top = worker_realistic.SLIPPAGE_MAX_BPS
        self.assertEqual(SlippageParams(stop=top).stop, top)
        for bad in (
            {"stop": top + 0.1},
            {"stop": "5"},
            {"stop": True},
            {"target": -1},
            {"stop": float("nan")},
        ):
            with self.assertRaises(ValueError, msg=bad):
                SlippageParams(**bad)

    def test_a_realistic_job_with_all_its_data_is_queued_at_once_with_its_slippage(self) -> None:
        write(self.env, series("1-MINUTE", START_MS - 5 * MIN_MS, START_MS + 50 * MIN_MS, "MARK"))
        r = self.start(mode="realistic")
        self.assertEqual(r.status_code, 202, r.text)
        job = r.json()
        self.assertEqual(
            (job["mode"], job["state"], job["phase"]), ("realistic", "queued", "queued")
        )
        self.assertEqual(job["slippage_bps"], {"candle_close": 1.0, "stop": 5.0, "target": 0.0})
        sent = self.job_file(job["id"])
        self.assertEqual(sent["mode"], "realistic")
        self.assertEqual(sent["slippage_bps"], {"candle_close": 1.0, "stop": 5.0, "target": 0.0})
        custom = self.start(mode="realistic", slippage_bps={"stop": 7.5}).json()
        self.assertEqual(
            self.job_file(custom["id"])["slippage_bps"],
            {"candle_close": 1.0, "stop": 7.5, "target": 0.0},
        )

    def test_a_realistic_period_over_the_limit_is_refused_and_names_it(self) -> None:
        r = self.start(mode="realistic", start="2025-01-01T00:00:00Z", end="2025-12-01T00:00:00Z")
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"], "realistic_not_possible")
        self.assertIn("270 days", r.json()["message"])
        # the same period in fast mode is not looked at here
        self.assertEqual(
            self.start(start="2025-01-01T00:00:00Z", end="2025-12-01T00:00:00Z").status_code, 202
        )

    def test_a_queued_realistic_job_holds_its_mark_series_against_deletion(self) -> None:
        write(self.env, series("1-MINUTE", START_MS - 5 * MIN_MS, START_MS + 50 * MIN_MS, "MARK"))
        st = self.env.app.state.platform
        self.assertEqual(st.backtests.active_for(MARK_TYPE), [])
        realistic_job = self.start(mode="realistic").json()
        fast_job = self.start().json()
        self.assertEqual(st.backtests.active_for(MARK_TYPE), [realistic_job["id"]])
        self.assertEqual(
            sorted(st.backtests.active_for(LAST_TYPE)),
            sorted([realistic_job["id"], fast_job["id"]]),
        )
        r = self.c.delete(f"/api/data/catalog/{MARK_TYPE}", headers=self.env.mh)
        self.assertEqual(r.status_code, 409, r.text)

    def test_the_limit_is_exactly_270_days(self) -> None:
        day = 86_400_000
        now = 10**13
        self.assertIsNone(backtest_prep.realistic_problem(IID, 0, 270 * day, now))
        message = backtest_prep.realistic_problem(IID, 0, 270 * day + 60_000, now)
        self.assertIn("271 days", message or "")
        self.assertIn("at most 270 days", message or "")

    def test_a_coin_without_a_mark_price_is_refused(self) -> None:
        self.assertIn(
            "LINEAR or INVERSE",
            backtest_prep.realistic_problem("BTCUSDT-SPOT.BYBIT", 0, 1000, 10**13) or "",
        )
        self.assertIsNone(backtest_prep.realistic_problem(IID, 0, 1000, 10**13))
        self.assertIsNone(backtest_prep.realistic_problem("BTCUSD-INVERSE.BYBIT", 0, 1000, 10**13))

    def test_the_result_says_its_mode(self) -> None:
        job = self.start().json()
        jobs = self.env.config.jobs_dir
        (jobs / "inbox" / f"{job['id']}.json").unlink()
        doc = {"status": "completed", "summary": {"trades": 1}, "meta": {"bar_type": "x"}}
        (jobs / "results" / f"{job['id']}.json").write_text(json.dumps(doc))
        got = self.c.get(f"/api/backtests/{job['id']}/result").json()
        self.assertEqual(got["meta"]["mode"], "fast")
        self.assertEqual(got["job"]["mode"], "fast")
        # a document that says realistic WITHOUT the realistic block is not one (round 3): served as fast
        (jobs / "results" / f"{job['id']}.json").write_text(
            json.dumps({**doc, "meta": {"mode": "realistic"}})
        )
        (self.env.config.data_dir / "backtests" / f"{job['id']}.json").unlink(missing_ok=True)
        got = self.c.get(f"/api/backtests/{job['id']}/result").json()
        self.assertEqual(got["meta"]["mode"], "fast")


class PathBybit(FakeBybit):
    """
    The fake Bybit of the data tests that also remembers the paths it was asked for.
    """

    def __init__(self, rows: list[list[str]]) -> None:
        super().__init__(rows)
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        return super().__call__(request)


class TestTheDownloader(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def mark_rows(count: int, start_ms: int) -> list[list[str]]:
        return [row[:5] for row in make_klines(count, start_ms)]  # five fields: no volume

    def test_parse_request_knows_the_price_type(self) -> None:
        base = {
            "symbols": ["btcusdt"],
            "product": "linear",
            "interval": "1-minute",
            "start": "2026-10-01T00:00:00Z",
            "end": "2026-10-02T00:00:00Z",
        }
        now = int(time.time() * 1000)
        self.assertEqual(downloader.parse_request(base, now_ms=now).price_type, "LAST")
        self.assertEqual(
            downloader.parse_request({**base, "price_type": "mark"}, now_ms=now).price_type, "MARK"
        )
        for bad in (
            {"price_type": "INDEX"},
            {"price_type": "MARK", "interval": "5-minute"},
            {"price_type": "MARK", "product": "spot"},
        ):
            with self.assertRaises(DownloadError, msg=bad):
                downloader.parse_request({**base, **bad}, now_ms=now)

    async def test_mark_rows_have_five_fields_and_become_bars_with_volume_zero(self) -> None:
        from nautilus_trader.model import BarType

        rows = self.mark_rows(3, 1_760_000_040_000)
        bar_type = BarType.from_str(f"{IID}-1-MINUTE-MARK-EXTERNAL")
        bars = downloader.rows_to_bars(rows, INSTRUMENT, bar_type, "1-MINUTE", 2**62, "MARK")
        self.assertEqual(len(bars), 3)
        self.assertTrue(all(float(b.volume) == 0.0 for b in bars))
        self.assertEqual(int(bars[0].ts_event), 1_760_000_040_000 * 1_000_000 + 60 * 10**9)
        self.assertEqual(str(bars[0].bar_type), str(bar_type))
        # the LAST reading is the old one (it needs the sixth field)
        with self.assertRaises(IndexError):
            downloader.rows_to_bars(rows, INSTRUMENT, bar_type, "1-MINUTE", 2**62)

    async def test_the_mark_path_is_used_and_the_last_path_is_unchanged(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.path)
            return httpx.Response(200, json={"retCode": 0, "retMsg": "OK", "result": {"list": []}})

        async with client_for(handler) as client:
            await downloader.fetch_klines(
                client, "LINEAR", "BTCUSDT", "1-MINUTE", 0, 1000, lambda o: None, lambda: False
            )
            await downloader.fetch_klines(
                client,
                "LINEAR",
                "BTCUSDT",
                "1-MINUTE",
                0,
                1000,
                lambda o: None,
                lambda: False,
                "MARK",
            )
        # (an empty answer is asked once more, the same question)
        self.assertEqual(seen, ["/v5/market/kline"] * 2 + ["/v5/market/mark-price-kline"] * 2)

    async def test_a_mark_download_merges_fills_holes_and_never_touches_the_last_series(
        self,
    ) -> None:
        import tempfile

        start = (int(time.time()) // 3600 - 50) * 3600 * 1000
        rows = self.mark_rows(300, start)
        server = PathBybit(rows)

        async def fake_instrument(product: str, symbol: str) -> Any:
            return INSTRUMENT

        def request(first: int, last: int) -> downloader.DownloadRequest:
            return downloader.DownloadRequest(
                ("BTCUSDT",),
                "LINEAR",
                "1-MINUTE",
                start + first * 60_000,
                start + last * 60_000,
                False,
                "MARK",
            )

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(downloader, "fetch_instrument", fake_instrument),
        ):
            catalog = Path(tmp) / "catalog"

            async def go(first: int, last: int) -> dict:
                async with client_for(server) as client:
                    out = await downloader.run_download(
                        request(first, last), catalog, "x", lambda f, m: None, lambda: False, client
                    )
                return out["BTCUSDT"]

            a = await go(0, 99)
            self.assertEqual(
                (a["bars_fetched"], a["bars_added"], a["price_type"]), (100, 100, "MARK")
            )
            self.assertEqual(a["bar_type"], f"{IID}-1-MINUTE-MARK-EXTERNAL")
            again = await go(0, 99)  # nothing missing: nothing fetched
            self.assertEqual((again["bars_fetched"], again["bars_added"]), (0, 0))
            wider = await go(50, 199)  # the hole at the end only
            self.assertEqual((wider["bars_fetched"], wider["bars_added"]), (100, 100))
            self.assertEqual(set(server.paths), {"/v5/market/mark-price-kline"})
            listing = catalog_ops.list_catalog(catalog)
            (entry,) = listing["bar_types"]
            self.assertEqual((entry["price_type"], entry["rows"]), ("MARK", 200))
            self.assertIn("Mark price", entry["label"])

    def test_a_last_catalog_entry_has_no_label(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            cat = catalog_ops.open_catalog(Path(tmp) / "c")
            cat.write_instruments([INSTRUMENT])
            cat.write_bars(fixtures.make_bars(INSTRUMENT, 5))
            (entry,) = catalog_ops.list_catalog(Path(tmp) / "c")["bar_types"]
            self.assertNotIn("label", entry)
            self.assertEqual(entry["price_type"], "LAST")

    def test_the_active_download_of_a_mark_series_blocks_only_that_series(self) -> None:
        env = logged_in_env()
        self.addCleanup(env.close)
        st = env.app.state.platform
        body = {
            "symbols": ["BTCUSDT"],
            "product": "LINEAR",
            "interval": "1-MINUTE",
            "price_type": "MARK",
            "start": "2025-10-01T00:00:00Z",
            "end": "2025-10-02T00:00:00Z",
        }
        st.db.execute(
            "INSERT INTO data_jobs (id, params_json, state, progress, message, created_at) VALUES (?,?,?,?,?,?)",
            ("j1", json.dumps(body), "running", 0.1, "x", time.time()),
        )
        self.assertEqual(st.data_jobs.active_for(MARK_TYPE), ["j1"])
        self.assertEqual(st.data_jobs.active_for(LAST_TYPE), [])


MTF = "mtf_native_warmup"


class TestTheDataPhase(Base):
    def run_with(self, fake: FakeDownloads, **start: Any) -> dict[str, Any]:
        with mock.patch.object(data_jobs, "run_download", fake):
            r = self.start(**start)
            self.assertEqual(r.status_code, 202, r.text)
            return r.json()  # type: ignore[no-any-return]

    def test_missing_mark_candles_are_downloaded_first_then_the_job_is_queued(self) -> None:
        def fill(request: Any) -> list[Any]:
            self.assertEqual((request.price_type, request.interval), ("MARK", "1-MINUTE"))
            return series("1-MINUTE", request.start_ms, request.end_ms, "MARK")

        fake = FakeDownloads(self.env, fill)
        with mock.patch.object(data_jobs, "run_download", fake):
            r = self.start(mode="realistic")
            self.assertEqual(r.status_code, 202, r.text)
            job = r.json()
            self.assertEqual(
                (job["state"], job["phase"], job["mode"]),
                ("queued", "downloading_data", "realistic"),
            )
            self.assertFalse((self.env.config.jobs_dir / "inbox" / f"{job['id']}.json").exists())
            done = self.wait_for(job["id"], lambda j: j["phase"] != "downloading_data")
        self.assertEqual((done["state"], done["phase"]), ("queued", "queued"), done)
        self.assertEqual(len(fake.requests), 1)
        self.assertEqual(self.job_file(job["id"])["mode"], "realistic")
        self.assertNotIn("forecasts", self.job_file(job["id"]))

    def test_bybit_that_cannot_be_reached_fails_the_job_and_says_fast_mode_still_works(
        self,
    ) -> None:
        fake = FakeDownloads(
            self.env, fail="Bybit request kept failing (network error: ConnectError)"
        )
        job = self.run_with(fake, mode="realistic")
        done = self.wait_for(job["id"], lambda j: j["state"] != "queued")
        self.assertEqual(done["state"], "failed", done)
        self.assertIn("Bybit", done["error"])
        self.assertIn("Fast mode", done["error"])
        self.assertIn("still works", done["error"])
        self.assertEqual(list((self.env.config.jobs_dir / "inbox").glob("*.json")), [])

    def test_no_mark_candle_at_all_after_the_download_fails_the_job(self) -> None:
        job = self.run_with(FakeDownloads(self.env, lambda request: []), mode="realistic")
        done = self.wait_for(job["id"], lambda j: j["state"] != "queued")
        self.assertEqual(done["state"], "failed")
        self.assertIn("no mark price candles", done["error"])

    def test_a_hole_in_the_marks_is_not_a_failure(self) -> None:
        def fill(request: Any) -> list[Any]:
            rows = series("1-MINUTE", request.start_ms, request.end_ms, "MARK")
            return rows[:10] + rows[11:]  # one minute Bybit did not send (1.8 % of the period)

        job = self.run_with(FakeDownloads(self.env, fill), mode="realistic")
        done = self.wait_for(job["id"], lambda j: j["phase"] != "downloading_data")
        self.assertEqual((done["state"], done["phase"]), ("queued", "queued"), done)

    def test_a_job_that_only_waited_for_data_runs_in_its_turn_a_kronos_one_is_dated_ahead(
        self,
    ) -> None:
        st = self.env.app.state.platform

        def pending(kind: str) -> str:
            req = BacktestRequest(
                source="strategy",
                strategy_id=self.sid,
                instrument_id=IID,
                interval="1-MINUTE",
                start=START,
                end=END,
            )
            job = st.backtests.submit(
                req,
                code="x = 1" + chr(10),
                code_sha256="0" * 64,
                instrument_id=IID,
                interval="1-MINUTE",
                origin="compiled",
                name=kind,
                strategy_id=self.sid,
                strategy_version=1,
                defer=True,
                defer_phase=backtest_prep.PHASE,
            )
            return job["id"]

        waited, kronos = pending("data"), pending("kronos")
        self.assertTrue(st.backtests.release(waited, None))
        self.assertTrue(st.backtests.release(kronos, {"table": []}))
        inbox = self.env.config.jobs_dir / "inbox"
        now = time.time()
        self.assertLess((inbox / f"{waited}.json").stat().st_mtime, now + 30)  # its turn: now
        self.assertGreater(
            (inbox / f"{kronos}.json").stat().st_mtime, now + 200
        )  # D58: dated ahead
        self.assertNotIn("forecasts", json.loads((inbox / f"{waited}.json").read_text()))
        self.assertIn("forecasts", json.loads((inbox / f"{kronos}.json").read_text()))

    def test_cancel_in_the_data_phase(self) -> None:
        class Slow(FakeDownloads):
            async def __call__(self, request: Any, *a: Any) -> dict[str, Any]:  # type: ignore[override]
                await asyncio.sleep(30)
                return {}

        with mock.patch.object(data_jobs, "run_download", Slow(self.env)):
            job = self.start(mode="realistic").json()
            self.assertEqual(job["phase"], "downloading_data")
            self.assertEqual(
                self.c.post(f"/api/backtests/{job['id']}/cancel", headers=self.env.mh).status_code,
                200,
            )
            got = self.wait_for(job["id"], lambda j: j["state"] == "cancelled")
        self.assertEqual(got["state"], "cancelled")


class TestTheCoverageGuard(Base):
    """
    A strategy with a higher timeframe: its 1-hour candles must cover the period (both modes).
    """

    def setUp(self) -> None:
        super().setUp()
        self.mtf = self.create(golden_graph(MTF), "MTF")

    def hours(self, first_ms: int, last_ms: int) -> list[Any]:
        return series("1-HOUR", first_ms, last_ms)

    @staticmethod
    def hour_floor(ms: int) -> int:
        return ms // 3_600_000 * 3_600_000

    def test_a_series_that_is_all_there_is_queued_at_once_without_a_download(self) -> None:
        cut = self.hour_floor(START_MS)
        write(self.env, self.hours(cut - 80 * 3_600_000, START_MS + 6 * 3_600_000))
        fake = FakeDownloads(self.env)
        with mock.patch.object(data_jobs, "run_download", fake):
            job = self.start(self.mtf).json()
        self.assertEqual((job["state"], job["phase"]), ("queued", "queued"))
        self.assertEqual(fake.requests, [])

    def test_missing_candles_are_downloaded_and_the_job_goes_on(self) -> None:
        def fill(request: Any) -> list[Any]:
            self.assertEqual((request.interval, request.price_type), ("1-HOUR", "LAST"))
            return self.hours(request.start_ms, request.end_ms)

        fake = FakeDownloads(self.env, fill)
        with mock.patch.object(data_jobs, "run_download", fake):
            job = self.start(self.mtf).json()
            self.assertEqual(job["phase"], "downloading_data")
            done = self.wait_for(job["id"], lambda j: j["phase"] != "downloading_data")
        self.assertEqual((done["state"], done["phase"]), ("queued", "queued"), done)
        self.assertEqual(len(fake.requests), 1)

    def test_a_series_that_still_does_not_cover_the_period_fails_naming_it_and_the_range(
        self,
    ) -> None:
        cut = self.hour_floor(START_MS)
        write(
            self.env, self.hours(cut - 80 * 3_600_000, cut)
        )  # the warm-up, no candle in the period
        job = self.run_start(self.mtf, lambda request: [])
        self.assertEqual(job["state"], "failed", job)
        self.assertIn(HOUR_TYPE, job["error"])
        self.assertIn("2025-10-09T0", job["error"])  # the missing range
        self.assertIn("does not cover the period", job["error"])

    def run_start(self, sid: str, fill: Any, **over: Any) -> dict[str, Any]:
        with mock.patch.object(data_jobs, "run_download", FakeDownloads(self.env, fill)):
            job = self.start(sid, **over).json()
            return self.wait_for(
                job["id"], lambda j: j["state"] != "queued" or j["phase"] == "queued"
            )

    def test_a_warm_up_that_is_only_partly_there_keeps_the_old_behaviour(self) -> None:
        cut = self.hour_floor(START_MS)
        write(
            self.env, self.hours(cut - 20 * 3_600_000, START_MS + 6 * 3_600_000)
        )  # the period is covered
        done = self.run_start(self.mtf, lambda request: [])  # Bybit sends nothing more
        self.assertEqual((done["state"], done["phase"]), ("queued", "queued"), done)
        self.assertIsNone(done["error"])

    def test_bybit_unreachable_fails_a_job_whose_period_is_not_covered(self) -> None:
        with mock.patch.object(
            data_jobs,
            "run_download",
            FakeDownloads(self.env, fail="Bybit request kept failing (HTTP 403)"),
        ):
            job = self.start(self.mtf).json()
            done = self.wait_for(job["id"], lambda j: j["state"] != "queued")
        self.assertEqual(done["state"], "failed")
        self.assertIn("Bybit", done["error"])
        self.assertIn("does not cover the period", done["error"])
        self.assertNotIn("Fast mode", done["error"])  # a fast job: no mark data involved

    def test_a_job_submitted_without_the_route_has_no_data_phase(self) -> None:
        """
        A caller of `BacktestService.submit` (not the route) gets no data phase and no guard.
        """
        st = self.env.app.state.platform
        fake = FakeDownloads(self.env)
        with mock.patch.object(data_jobs, "run_download", fake):
            req = BacktestRequest(
                source="strategy",
                strategy_id=self.mtf,
                instrument_id=IID,
                interval="1-MINUTE",
                start=START,
                end=END,
            )
            job = st.backtests.submit(
                req,
                code="x = 1\n",
                code_sha256="0" * 64,
                instrument_id=IID,
                interval="1-MINUTE",
                origin="compiled",
                name="Direct submit",
                strategy_id=self.mtf,
                strategy_version=1,
            )
        self.assertEqual((job["state"], job["phase"], job["mode"]), ("queued", "queued", "fast"))
        sent = json.loads((self.env.config.jobs_dir / "inbox" / f"{job['id']}.json").read_text())
        self.assertNotIn("mode", sent)
        self.assertEqual(fake.requests, [])


class TestTheGuardsRules(Base):
    def test_a_series_with_a_hole_covers_the_period_but_one_with_many_does_not(self) -> None:
        # 200 hourly candles; the guard tolerates 2 % missing (4), not more, and not none at all
        first = START_MS // 3_600_000 * 3_600_000
        last = first + 199 * 3_600_000
        stamp = backtest_prep.Series(HOUR_TYPE, IID, "BTCUSDT", "1-HOUR", "native", 3600)

        def plan() -> backtest_prep.Plan:
            return backtest_prep.Plan(IID, first, last + 3_600_000, 10**13, (stamp,), None, [])

        def problems(missing: set[int]) -> list[str]:
            import tempfile

            with tempfile.TemporaryDirectory() as tmp:
                rows = [b for k, b in enumerate(series("1-HOUR", first, last)) if k not in missing]
                cat = catalog_ops.open_catalog(Path(tmp) / "c")
                cat.write_instruments([INSTRUMENT])
                if rows:
                    cat.write_bars(rows)
                return backtest_prep.verify(Path(tmp) / "c", plan())[0]

        self.assertEqual(problems(set()), [])
        self.assertEqual(problems({50}), [])  # one candle Bybit never had
        self.assertEqual(problems({10, 20, 30, 40}), [])
        found = problems({10, 20, 30, 40, 50})
        self.assertEqual(len(found), 1)
        self.assertIn(HOUR_TYPE, found[0])
        self.assertIn("5 of 200 candles are missing", found[0])
        self.assertEqual(len(problems(set(range(200)))), 1)  # none at all

    def test_an_api_shutdown_in_the_data_phase_says_so(self) -> None:
        class Slow(FakeDownloads):
            async def __call__(self, request: Any, *a: Any) -> dict[str, Any]:  # type: ignore[override]
                await asyncio.sleep(30)
                return {}

        with mock.patch.object(data_jobs, "run_download", Slow(self.env)):
            job = self.start(mode="realistic").json()
            self.assertEqual(job["phase"], "downloading_data")
            prep = self.env.app.state.platform.data_prep
            self.c.portal.call(prep.shutdown)
            got = self.c.get(f"/api/backtests/{job['id']}").json()
        self.assertEqual(got["state"], "failed", got)
        self.assertEqual(got["error"], "interrupted by an API shutdown")

    def test_a_running_download_of_the_same_series_is_waited_for_then_our_own_runs(self) -> None:
        st = self.env.app.state.platform
        body = {
            "symbols": ["BTCUSDT"],
            "product": "LINEAR",
            "interval": "1-MINUTE",
            "price_type": "MARK",
            "start": "2025-10-01T00:00:00Z",
            "end": "2025-10-02T00:00:00Z",
        }
        st.db.execute(
            "INSERT INTO data_jobs (id, params_json, state, progress, message, created_at) VALUES (?,?,?,?,?,?)",
            ("other", json.dumps(body), "running", 0.1, "x", time.time()),
        )

        def fill(request: Any) -> list[Any]:
            return series("1-MINUTE", request.start_ms, request.end_ms, "MARK")

        fake = FakeDownloads(self.env, fill)
        with mock.patch.object(data_jobs, "run_download", fake):
            job = self.start(mode="realistic").json()
            time.sleep(1.0)
            self.assertEqual(fake.requests, [])  # waiting for the other download, started nothing
            self.assertEqual(
                self.c.get(f"/api/backtests/{job['id']}").json()["phase"], "downloading_data"
            )
            st.db.execute("UPDATE data_jobs SET state='completed' WHERE id='other'")
            done = self.wait_for(job["id"], lambda j: j["phase"] != "downloading_data")
        self.assertEqual((done["state"], done["phase"]), ("queued", "queued"), done)
        self.assertEqual(len(fake.requests), 1)  # our own, for the period this job needs

    def test_a_fast_job_goes_on_when_the_catalog_check_breaks_a_realistic_one_does_not(
        self,
    ) -> None:
        mtf = self.create(golden_graph(MTF), "MTF")
        with mock.patch.object(backtest_prep, "make_plan", side_effect=RuntimeError("odd series")):
            fast = self.start(mtf)
            self.assertEqual(fast.status_code, 202, fast.text)
            self.assertEqual(fast.json()["phase"], "queued")
            real = self.start(mtf, mode="realistic")
        self.assertEqual(real.status_code, 503, real.text)
        self.assertEqual(real.json()["error"], "catalog_unavailable")


class TestTheModeThatRan(Base):
    """
    D64 round 2 (B1): the mode of a result is what the backtester RAN, never what was asked for.
    """

    def finish(self, jid: str, doc: dict[str, Any]) -> None:
        jobs = self.env.config.jobs_dir
        (jobs / "inbox" / f"{jid}.json").unlink(missing_ok=True)
        (jobs / "results" / f"{jid}.json").write_text(json.dumps(doc))

    def test_an_old_backtester_that_ran_a_realistic_job_as_fast_fails_it(self) -> None:
        write(self.env, series("1-MINUTE", START_MS - 5 * MIN_MS, START_MS + 50 * MIN_MS, "MARK"))
        job = self.start(mode="realistic").json()
        self.finish(
            job["id"], {"status": "completed", "summary": {"trades": 3}, "meta": {}, "warnings": []}
        )
        got = self.c.get(f"/api/backtests/{job['id']}").json()
        self.assertEqual(got["state"], "failed")
        self.assertIn("ran it as Fast", got["error"])
        self.assertIn("run it again after the backtester is updated", got["error"])
        self.assertIsNone(got["summary"])  # its numbers are not shown
        self.assertEqual(got["requested_mode"], "realistic")
        self.assertEqual(got["mode"], "fast")  # it ran as Fast (round 3: also for the failed job)
        # no result page, and the lists never say it ran in Realistic mode with numbers
        self.assertEqual(self.c.get(f"/api/backtests/{job['id']}/result").status_code, 409)
        # and a document that says "realistic" but has no realistic block is not one either
        again = self.start(mode="realistic").json()
        self.finish(
            again["id"],
            {"status": "completed", "summary": {"trades": 1}, "meta": {"mode": "realistic"}},
        )
        self.assertEqual(self.c.get(f"/api/backtests/{again['id']}").json()["state"], "failed")

    def test_a_realistic_document_is_realistic_and_a_fast_one_is_fast_whatever_was_asked(
        self,
    ) -> None:
        write(self.env, series("1-MINUTE", START_MS - 5 * MIN_MS, START_MS + 50 * MIN_MS, "MARK"))
        job = self.start(mode="realistic").json()
        real = {
            "status": "completed",
            "summary": {"trades": 2},
            "meta": {
                "mode": "realistic",
                "slippage_bps": {"stop": 5.0},
                "realistic": {"mark_holes": 0},
            },
            "warnings": [],
        }
        self.finish(job["id"], real)
        got = self.c.get(f"/api/backtests/{job['id']}").json()
        self.assertEqual(
            (got["state"], got["mode"], got["requested_mode"]),
            ("completed", "realistic", "realistic"),
        )
        self.assertEqual(
            self.c.get(f"/api/backtests/{job['id']}/result").json()["meta"]["mode"], "realistic"
        )
        self.assertEqual(
            [b["mode"] for b in self.c.get("/api/backtests").json()["backtests"]], ["realistic"]
        )
        # a fast job whose document has no mode is stamped fast
        fast = self.start().json()
        self.finish(
            fast["id"], {"status": "completed", "summary": {"trades": 1}, "meta": {"bar_type": "x"}}
        )
        self.assertEqual(
            self.c.get(f"/api/backtests/{fast['id']}/result").json()["meta"]["mode"], "fast"
        )

    def test_a_document_that_claims_realistic_without_the_block_is_served_as_fast(self) -> None:
        job = self.start().json()
        self.finish(
            job["id"],
            {"status": "completed", "summary": {"trades": 1}, "meta": {"mode": "realistic"}},
        )
        self.assertEqual(
            self.c.get(f"/api/backtests/{job['id']}/result").json()["meta"]["mode"], "fast"
        )

    def test_the_mode_of_a_job_is_the_one_its_document_says(self) -> None:
        job = self.start().json()  # asked for fast
        doc = {
            "status": "completed",
            "summary": {"trades": 1},
            "meta": {
                "mode": "realistic",
                "slippage_bps": {"stop": 5.0},
                "realistic": {"mark_holes": 0},
            },
        }
        self.finish(job["id"], doc)
        got = self.c.get(f"/api/backtests/{job['id']}").json()
        self.assertEqual(
            (got["state"], got["mode"], got["requested_mode"]), ("completed", "realistic", "fast")
        )

    def test_a_document_without_a_mode_is_never_stamped_realistic_from_the_request(self) -> None:
        write(self.env, series("1-MINUTE", START_MS - 5 * MIN_MS, START_MS + 50 * MIN_MS, "MARK"))
        job = self.start(mode="realistic").json()
        self.finish(job["id"], {"status": "completed", "summary": {}, "meta": {}})
        got = self.env.app.state.platform.backtests.result(job["id"])
        self.assertEqual(got["meta"]["mode"], "fast")

    def test_the_export_carries_the_mode(self) -> None:
        write(self.env, series("1-MINUTE", START_MS - 5 * MIN_MS, START_MS + 50 * MIN_MS, "MARK"))
        job = self.start(mode="realistic", slippage_bps={"stop": 7}).json()
        real = {
            "status": "completed",
            "summary": {"trades": 2, "bars": 50},
            "meta": {
                "mode": "realistic",
                "slippage_bps": {"candle_close": 1.0, "stop": 7.0, "target": 0.0},
                "realistic": {"mark_holes": 0, "exits_on_mark": 2},
            },
            "warnings": [],
            "equity": [],
            "trades": [],
        }
        self.finish(job["id"], real)
        doc = self.c.get(f"/api/backtests/{job['id']}/export").json()
        self.assertEqual(doc["backtest"]["mode"], "realistic")
        self.assertEqual(doc["backtest"]["slippage_bps"]["stop"], 7.0)
        self.assertEqual(doc["backtest"]["realistic"]["exits_on_mark"], 2)
        fast = self.start().json()
        self.finish(
            fast["id"],
            {
                "status": "completed",
                "summary": {"trades": 1},
                "meta": {},
                "equity": [],
                "trades": [],
            },
        )
        fast_doc = self.c.get(f"/api/backtests/{fast['id']}/export").json()
        self.assertEqual(fast_doc["backtest"]["mode"], "fast")
        self.assertNotIn("realistic", fast_doc["backtest"])

    def test_realistic_needs_a_backtester_that_says_it_can(self) -> None:
        for features, age, word in (
            (None, 0.0, "does not support Realistic"),  # an old worker: no features
            ([], 0.0, "does not support Realistic"),
            (["realistic"], 600.0, "not running"),  # a stale heartbeat
        ):
            beat(self.env, features, age)
            r = self.start(mode="realistic")
            self.assertEqual(r.status_code, 409, (features, age, r.text))
            self.assertEqual(r.json()["error"], "backtester_outdated")
            self.assertIn(word, r.json()["message"])
            self.assertEqual(self.start().status_code, 202)  # a fast job is not asked
        (self.env.config.jobs_dir / "status" / "_worker.json").unlink()
        self.assertEqual(self.start(mode="realistic").status_code, 409)
        self.assertEqual(
            len(list((self.env.config.jobs_dir / "inbox").glob("*.json"))), 3
        )  # the fast ones


class TestTheGuardHoles(Base):
    """
    D64 round 2: what the data guard downloads, warns about and fails on (non-blocking findings 2 to 4).
    """

    def setUp(self) -> None:
        super().setUp()
        self.mtf = self.create(golden_graph(MTF), "MTF")

    @staticmethod
    def hour_first() -> int:
        return START_MS // 3_600_000 * 3_600_000

    def test_a_fast_job_with_good_data_starts_at_once_with_bybit_unreachable(self) -> None:
        # the hour series covers the warm-up and the period; the newest candle of the period is missing (the period
        # ends about now) and part of the warm-up is missing: nothing verify would fail on
        first = self.hour_first()
        hours = series("1-HOUR", first - 20 * 3_600_000, first + 5 * 3_600_000)
        write(self.env, hours[:-1])  # the newest candle of the period (open 13:00) is missing
        fake = FakeDownloads(
            self.env, fail="Bybit request kept failing (network error: ConnectError)"
        )
        with mock.patch.object(data_jobs, "run_download", fake):
            job = self.start(self.mtf, end="2025-10-09T14:00:00Z").json()
        self.assertEqual((job["state"], job["phase"]), ("queued", "queued"))
        self.assertEqual(fake.requests, [])

    def test_the_end_of_the_period_is_about_now(self) -> None:
        # the same with the real clock: a 1-HOUR series ends at the last hour that closed; one newer is missing
        now_ms = int(time.time() * 1000)
        last_closed_open = (now_ms // 3_600_000 - 1) * 3_600_000
        start_ms = last_closed_open - 30 * 3_600_000
        write(self.env, series("1-HOUR", start_ms - 100 * 3_600_000, last_closed_open - 3_600_000))
        write(self.env, series("1-MINUTE", start_ms, start_ms + 60_000 * 30))
        fake = FakeDownloads(self.env, fail="Bybit request kept failing (HTTP 403)")
        with mock.patch.object(data_jobs, "run_download", fake):
            r = self.start(
                self.mtf,
                start=backtest_prep.coverage.iso(start_ms),
                end=backtest_prep.coverage.iso(now_ms + 60_000),
            )
            self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual((r.json()["state"], r.json()["phase"]), ("queued", "queued"))
        self.assertEqual(fake.requests, [])

    def test_a_small_hole_is_a_warning_in_the_answer_and_in_the_result(self) -> None:
        first = self.hour_first()
        hours = series("1-HOUR", first - 80 * 3_600_000, first + 120 * 3_600_000)
        write(self.env, [b for k, b in enumerate(hours) if k != 120])  # one candle in the period
        job = self.start(self.mtf, end="2025-10-14T08:00:00Z")
        self.assertEqual(job.status_code, 202, job.text)
        codes = [w["code"] for w in job.json()["warnings"]]
        self.assertIn("guarded_series_holes", codes)
        jid = job.json()["id"]
        (self.env.config.jobs_dir / "inbox" / f"{jid}.json").unlink()
        (self.env.config.jobs_dir / "results" / f"{jid}.json").write_text(
            json.dumps({"status": "completed", "summary": {}, "meta": {}, "warnings": []})
        )
        got = self.c.get(f"/api/backtests/{jid}/result").json()
        self.assertEqual(
            [w["code"] for w in got["warnings"]], ["guarded_series_holes", "candle_holes"]
        )

    def test_one_long_hole_fails_the_job_although_its_share_is_small(self) -> None:
        first = self.hour_first()
        hours = series("1-HOUR", first - 80 * 3_600_000, first + 2000 * 3_600_000)  # 2,000 candles
        missing = set(range(1000, 1030))  # 30 in a row: 1.5 % of them, but a hole of 30
        write(self.env, [b for k, b in enumerate(hours) if k not in missing])
        done = self.run_start_to_end(self.mtf, lambda request: [], end="2025-12-31T00:00:00Z")
        self.assertEqual(done["state"], "failed", done)
        self.assertIn("longest hole is 30", done["error"])

    def run_start_to_end(self, sid: str, fill: Any, **over: Any) -> dict[str, Any]:
        with mock.patch.object(data_jobs, "run_download", FakeDownloads(self.env, fill)):
            job = self.start(sid, **over).json()
            return self.wait_for(
                job["id"], lambda j: j["state"] != "queued" or j["phase"] == "queued"
            )

    def test_marks_missing_beyond_two_percent_fail_a_realistic_job_after_the_download(self) -> None:
        def fill(request: Any) -> list[Any]:
            rows = series("1-MINUTE", request.start_ms, request.end_ms, "MARK")
            return rows[:10] + rows[16:]  # six minutes of 55: 11 %

        done = self.run_start_to_end(self.sid, fill, mode="realistic")
        self.assertEqual(done["state"], "failed", done)
        self.assertIn("Fast mode", done["error"])
        self.assertIn("2 %", done["error"])

    def test_a_missing_tail_of_a_few_minutes_is_no_failure_and_no_download(self) -> None:
        rows = series("1-MINUTE", START_MS - 5 * MIN_MS, START_MS + 50 * MIN_MS, "MARK")
        write(self.env, rows[:-8])  # the newest eight minutes are not there yet
        fake = FakeDownloads(self.env, fail="Bybit request kept failing")
        with mock.patch.object(data_jobs, "run_download", fake):
            job = self.start(mode="realistic", end="2025-10-09T09:43:00Z").json()
        self.assertEqual((job["state"], job["phase"]), ("queued", "queued"))
        self.assertEqual(fake.requests, [])

    def test_bybit_unreachable_but_the_marks_are_good_enough_starts_the_job(self) -> None:
        rows = series("1-MINUTE", START_MS - 5 * MIN_MS, START_MS + 50 * MIN_MS, "MARK")
        write(self.env, [b for k, b in enumerate(rows) if k != 20])  # one hole: 1.8 %
        fake = FakeDownloads(self.env, fail="Bybit request kept failing")
        with mock.patch.object(data_jobs, "run_download", fake):
            job = self.start(mode="realistic").json()
            # a realistic job asks for the missing minute (round 3); the download fails, the data is good enough
            self.assertEqual(job["phase"], "downloading_data")
            done = self.wait_for(job["id"], lambda j: j["phase"] != "downloading_data")
        self.assertEqual((done["state"], done["phase"]), ("queued", "queued"), done)
        self.assertEqual(
            [(r.price_type, r.interval) for r in fake.requests], [("MARK", "1-MINUTE")]
        )

    def test_a_realistic_job_fetches_a_small_mark_hole_when_bybit_can_be_reached(self) -> None:
        rows = series("1-MINUTE", START_MS - 5 * MIN_MS, START_MS + 50 * MIN_MS, "MARK")
        write(self.env, [b for k, b in enumerate(rows) if k != 20])  # one hole: 1.8 %

        def fill(request: Any) -> list[Any]:
            return series("1-MINUTE", request.start_ms, request.end_ms, "MARK")

        fake = FakeDownloads(self.env, fill)
        with mock.patch.object(data_jobs, "run_download", fake):
            job = self.start(mode="realistic").json()
            done = self.wait_for(job["id"], lambda j: j["phase"] != "downloading_data")
        self.assertEqual((done["state"], done["phase"]), ("queued", "queued"), done)
        self.assertEqual(len(fake.requests), 1)
        # the hole is filled: nothing is missing now, so a second job needs nothing
        again = FakeDownloads(self.env)
        with mock.patch.object(data_jobs, "run_download", again):
            second = self.start(mode="realistic").json()
        self.assertEqual(second["phase"], "queued")
        self.assertEqual(again.requests, [])

    def test_a_realistic_job_fetches_a_small_hole_of_a_guarded_series_a_fast_one_does_not(
        self,
    ) -> None:
        mtf = self.create(golden_graph(MTF), "MTF")
        write(self.env, series("1-MINUTE", START_MS - 5 * MIN_MS, START_MS + 50 * MIN_MS, "MARK"))
        first = START_MS // 3_600_000 * 3_600_000
        hours = series("1-HOUR", first - 80 * 3_600_000, first + 120 * 3_600_000)
        write(self.env, [b for k, b in enumerate(hours) if k != 120])  # one candle in the period
        fake = FakeDownloads(
            self.env,
            lambda r: series(
                "1-MINUTE" if r.price_type == "MARK" else "1-HOUR",
                r.start_ms,
                r.end_ms,
                r.price_type,
            ),
        )
        with mock.patch.object(data_jobs, "run_download", fake):
            fast = self.start(mtf, end="2025-10-14T08:00:00Z").json()
            self.assertEqual(fast["phase"], "queued")  # fast: warning only, nothing asked for
            self.assertEqual(fake.requests, [])
            real = self.start(mtf, mode="realistic", end="2025-10-14T08:00:00Z")
            self.assertEqual(real.status_code, 202, real.text)
            done = self.wait_for(real.json()["id"], lambda j: j["phase"] != "downloading_data")
        self.assertEqual((done["state"], done["phase"]), ("queued", "queued"), done)
        self.assertIn("1-HOUR", [r.interval for r in fake.requests])
        self.assertEqual(len([r for r in fake.requests if r.interval == "1-HOUR"]), 1)


if __name__ == "__main__":
    unittest.main()
