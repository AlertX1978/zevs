"""
Patch 2.8: the node's volume pre-warm (`volume_prewarm.py`): the catalog read, the Bybit gap fill, the
window decomposition, the deadline and the caps. Everything runs on fakes: no real Bybit call, no real
catalog (one test writes a throw-away Parquet catalog when Nautilus is installed).

    cd node && python -m unittest test_volume_prewarm
"""

from __future__ import annotations

import json
import os
import random
import tempfile
import unittest
import urllib.parse
from datetime import UTC, datetime
from typing import Any

import volume_prewarm as vp

NS = 1_000_000_000
MIN = 60 * NS
HOUR = 60 * MIN
DAY = 24 * HOUR
MIDNIGHT = int(datetime(2025, 10, 10, tzinfo=UTC).timestamp()) * NS
INST = "BTCUSDT-LINEAR.BYBIT"
STANDARD = vp.sizes_for(MIN)
BYBIT_CODES = {code: seconds for seconds, (_, code) in vp.INTERVALS.items()}


def minute_klines(
    start_ns: int, count: int, seed: int = 3
) -> list[tuple[int, float, float, float, float, float]]:
    rng = random.Random(seed)
    price = 100.0
    out = []
    for k in range(count):
        o = price
        price = max(20.0, round(price + rng.gauss(0, 0.25), 1))
        hi = round(max(o, price) + abs(rng.gauss(0, 0.15)), 1)
        lo = round(min(o, price) - abs(rng.gauss(0, 0.15)), 1)
        out.append((start_ns + k * MIN, o, hi, lo, price, round(rng.uniform(0.5, 9.0), 3)))
    return out


def aggregated(minutes: list, opened: int, size: int) -> tuple:
    parts = [m for m in minutes if opened <= m[0] < opened + size]
    assert len(parts) == size // MIN, (opened, size, len(parts))
    return (
        opened,
        size,
        parts[0][1],
        max(p[2] for p in parts),
        min(p[3] for p in parts),
        parts[-1][4],
        sum(p[5] for p in parts),
    )


class FakeMarket:
    """
    The exchange: a 1-minute market from which any kline size is aggregated; serves the public kline
    endpoint to `BybitKlines`. Records every request.
    """

    def __init__(
        self, minutes: list, *, fail_after: int | None = None, error: bool = False
    ) -> None:
        self.minutes = minutes
        self.requests: list[dict[str, str]] = []
        self.urls: list[str] = []
        self.fail_after = fail_after
        self.error = error
        self.clock = 0.0  # advanced by `latency` per request
        self.latency = 0.0

    def fetch(self, url: str, timeout: float) -> Any:
        self.urls.append(url)
        query = {
            k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()
        }
        self.requests.append(query)
        self.clock += self.latency
        if self.error or (self.fail_after is not None and len(self.requests) > self.fail_after):
            raise OSError("network down")
        size = next(s for s, (_, code) in vp.INTERVALS.items() if code == query["interval"]) * NS
        lo, hi = int(query["start"]) * 1_000_000, int(query["end"]) * 1_000_000
        rows = []
        opened = -(-lo // size) * size
        have = {m[0] for m in self.minutes}
        last = self.minutes[-1][0] + MIN
        while opened <= hi and opened + size <= last:
            if all(opened + j * MIN in have for j in range(size // MIN)):
                k = aggregated(self.minutes, opened, size)
                rows.append([str(opened // 1_000_000), *(str(x) for x in k[2:6]), str(k[6]), "0"])
            opened += size
        rows = rows[-int(query["limit"]) :]
        return {"retCode": 0, "retMsg": "OK", "result": {"list": list(reversed(rows))}}


def catalog_reader(series: dict[str, list]) -> Any:
    """
    A `Reader` over `{"1-MINUTE": [(open_ns, o, h, l, c, v)], ...}` (the other series do not exist).
    """
    calls: list[tuple[str, int, int]] = []

    def read(bar_type: str, start: int, end: int) -> list:
        calls.append((bar_type, start, end))
        name = bar_type.removeprefix(f"{INST}-").removesuffix("-LAST-EXTERNAL")
        size = next(s for s, (n, _) in vp.INTERVALS.items() if n == name) * NS
        return [(m[0] + size, *m[1:]) for m in series.get(name, []) if start <= m[0] + size <= end]

    read.calls = calls  # type: ignore[attr-defined]
    return read


def plan(cut: int, *starts: int, unit: int = MIN) -> dict[str, Any]:
    return {"unit_ns": unit, "cut_ns": cut, "starts": list(starts)}


class Clock:
    def __init__(self, market: FakeMarket | None = None) -> None:
        self.market = market
        self.base = 1000.0

    def __call__(self) -> float:
        return self.base + (self.market.clock if self.market else 0.0)


class TestWindow(unittest.TestCase):
    def test_user_example_and_sizes(self) -> None:
        got = vp.decompose(MIDNIGHT, MIDNIGHT + 6 * HOUR + 56 * MIN, STANDARD)
        self.assertEqual([s // MIN for _, s in got], [240, 60, 60, 30, 15, 5, 5, 1])
        self.assertEqual(vp.mix_text(got), "4h x1, 1h x2, 30m x1, 15m x1, 5m x2, 1m x1")
        self.assertEqual(tuple(s // MIN for s in STANDARD), (240, 60, 30, 15, 5, 1))
        self.assertEqual(vp.decompose(MIDNIGHT, MIDNIGHT + 30 * NS, STANDARD), [])

    def test_aggregate(self) -> None:
        parts = [
            (0, MIN, 10.0, 12.0, 9.0, 11.0, 1.0),
            (MIN, MIN, 11.0, 15.0, 10.0, 14.0, 2.5),
        ]
        self.assertEqual(vp.aggregate(parts), (0, 2 * MIN, 10.0, 15.0, 9.0, 14.0, 3.5))


class TestBuildPayload(unittest.TestCase):
    def setUp(self) -> None:
        self.cut = MIDNIGHT + 6 * HOUR + 56 * MIN
        self.minutes = minute_klines(MIDNIGHT - 3 * DAY, 3 * 1440 + 6 * 60 + 56 + 10)
        self.upto = [m for m in self.minutes if m[0] + MIN <= self.cut]

    def build(self, series: dict, market: FakeMarket | None, *starts: int, **kw: Any) -> tuple:
        market = market or FakeMarket(self.minutes)
        clock = kw.pop("clock", None) or Clock(market)
        return vp.build_payload(
            plan(self.cut, *starts),
            INST,
            reader=catalog_reader(series),
            fetch=market.fetch,
            clock=clock,
            **kw,
        ), market

    def check_tiles(self, payload: dict, first: int, end: int) -> None:
        klines = payload["klines"]
        self.assertEqual(klines[0][0], first)
        for k, nxt in zip(klines, klines[1:], strict=False):
            self.assertEqual(k[0] + k[1], nxt[0])  # no hole, no overlap
        self.assertEqual(klines[-1][0] + klines[-1][1], end)
        self.assertEqual(payload["cut_ns"], end)
        self.assertEqual(payload["from_ns"], first)
        for opened, size, o, h, lo, c, v in klines:
            want = aggregated(self.minutes, opened, size)
            self.assertEqual((opened, size, o, h, lo, c), want[:6])
            self.assertAlmostEqual(v, want[6], places=9)
        json.dumps(payload)  # plain data: the node hands it to the strategy as is

    def test_the_catalog_alone_is_enough(self) -> None:
        (payload, summary), market = self.build({"1-MINUTE": self.upto}, None, MIDNIGHT)
        self.assertIsNotNone(payload)
        self.check_tiles(payload, MIDNIGHT, self.cut)
        self.assertEqual(market.requests, [])  # no network when the catalog covers the window
        self.assertIn("4h x1", summary)
        self.assertIn("catalog 1", summary)  # the final 1m kline is exact; the rest is built
        self.assertIn("built from finer 7", summary)
        self.assertIn("Bybit 0", summary)
        self.assertRegex(summary, r"loaded in \d+\.\d s")

    def test_exact_size_catalog_series_are_used_as_they_are(self) -> None:
        series = {
            "1-MINUTE": self.upto,
            "5-MINUTE": [
                aggregated(self.minutes, o, 5 * MIN)[:1] + aggregated(self.minutes, o, 5 * MIN)[2:]
                for o in range(MIDNIGHT, self.cut, 5 * MIN)
                if o + 5 * MIN <= self.cut
            ],
        }
        (payload, summary), market = self.build(series, None, MIDNIGHT)
        self.assertEqual(market.requests, [])
        self.assertIn("catalog 3", summary)  # two 5m klines and the final 1m kline of the window
        self.assertIn("built from finer 5", summary)
        self.check_tiles(payload, MIDNIGHT, self.cut)

    def test_the_recent_gap_is_filled_from_bybit(self) -> None:
        stale = [m for m in self.upto if m[0] + MIN <= self.cut - 2 * HOUR]  # catalog ends 2 h ago
        (payload, summary), market = self.build({"1-MINUTE": stale}, None, MIDNIGHT)
        self.assertIsNotNone(payload)
        self.check_tiles(payload, MIDNIGHT, self.cut)
        self.assertGreater(len(market.requests), 0)
        self.assertLessEqual(len(market.requests), vp.MAX_BYBIT_REQUESTS)
        self.assertIn("Bybit", summary)
        self.assertNotIn("missing", summary)
        for url in market.urls:
            self.assertTrue(url.startswith("https://api.bybit.com/v5/market/kline?"))
        for q in market.requests:
            self.assertEqual((q["category"], q["symbol"]), ("linear", "BTCUSDT"))
            self.assertLessEqual(int(q["limit"]), 1000)

    def test_without_a_catalog_everything_comes_from_bybit(self) -> None:
        (payload, summary), market = self.build({}, None, MIDNIGHT)
        self.check_tiles(payload, MIDNIGHT, self.cut)
        self.assertIn("catalog 0", summary)
        self.assertIn("Bybit 8", summary)
        self.assertLessEqual(
            sum(int(q["limit"]) > 0 for q in market.requests), vp.MAX_BYBIT_REQUESTS
        )

    def test_a_hole_in_the_catalog_series_falls_back_to_bybit_for_that_kline_only(self) -> None:
        holey = [m for m in self.upto if not (MIDNIGHT + 30 * MIN <= m[0] < MIDNIGHT + 31 * MIN)]
        (payload, summary), market = self.build({"1-MINUTE": holey}, None, MIDNIGHT)
        self.check_tiles(payload, MIDNIGHT, self.cut)
        # the 4h kline cannot be built (a minute is missing): Bybit gives that one kline
        self.assertEqual([q["interval"] for q in market.requests], ["240"])
        self.assertIn("Bybit 1", summary)

    def test_both_sources_unavailable_gives_no_payload(self) -> None:
        market = FakeMarket(self.minutes, error=True)
        (payload, summary), _ = self.build({}, market, MIDNIGHT)
        self.assertIsNone(payload)
        self.assertIn("none usable", summary)
        self.assertIn("network down", summary)
        self.assertEqual(len(market.requests), 1)  # one failure ends the Bybit use: no hammering

    def test_a_late_bybit_failure_ends_the_prewarm_early(self) -> None:
        # the catalog is 3 hours old and Bybit answers the first request(s) only
        stale = [m for m in self.upto if m[0] + MIN <= self.cut - 3 * HOUR]
        market = FakeMarket(self.minutes, fail_after=1)
        (payload, summary), _ = self.build({"1-MINUTE": stale}, market, MIDNIGHT)
        self.assertIsNotNone(payload)
        self.assertLess(payload["cut_ns"], self.cut)
        self.assertGreaterEqual(payload["cut_ns"], self.cut - 3 * HOUR)
        self.check_tiles(payload, MIDNIGHT, payload["cut_ns"])
        self.assertIn("missing", summary)
        self.assertIn("history warm-up covers the time after", summary)

    def test_a_hole_at_the_start_gives_no_payload(self) -> None:
        # the oldest 4h kline is neither in the catalog nor at Bybit: nothing contiguous from the start
        market = FakeMarket([m for m in self.minutes if not MIDNIGHT <= m[0] < MIDNIGHT + 4 * HOUR])
        late = [m for m in self.upto if m[0] >= MIDNIGHT + 4 * HOUR]
        (payload, _), _ = self.build({"1-MINUTE": late}, market, MIDNIGHT)
        self.assertIsNone(payload)

    def test_the_deadline_stops_the_requests(self) -> None:
        market = FakeMarket(self.minutes)
        market.latency = 8.0  # every answer takes 8 s on the fake clock
        (payload, summary), _ = self.build({}, market, MIDNIGHT, clock=Clock(market))
        self.assertLessEqual(len(market.requests), 3)  # 20 s deadline: the 4th starts too late
        self.assertIn("deadline reached", summary if payload is None else payload["summary"])

    def test_the_request_and_kline_caps(self) -> None:
        wide = minute_klines(MIDNIGHT - 90 * DAY, 90 * 1440 + 6 * 60 + 56 + 10)
        market = FakeMarket(wide)
        plan_ = plan(self.cut, self.cut - 60 * DAY)
        vp.build_payload(
            plan_, INST, reader=catalog_reader({}), fetch=market.fetch, clock=Clock(market)
        )
        self.assertLessEqual(len(market.requests), vp.MAX_BYBIT_REQUESTS)
        self.assertLessEqual(
            sum(int(q["limit"]) for q in market.requests), vp.MAX_BYBIT_REQUESTS * 1000
        )
        asked = sum(
            (int(q["end"]) - int(q["start"])) * 1_000_000 // (BYBIT_CODES[q["interval"]] * NS) + 1
            for q in market.requests
        )
        self.assertLessEqual(asked, vp.MAX_BYBIT_KLINES)

    def test_bad_rows_and_error_answers_are_not_used(self) -> None:
        self.assertEqual(
            vp._parse_bybit(
                {
                    "retCode": 0,
                    "result": {
                        "list": [
                            ["1760000000000", "10", "11", "9", "10.5", "3", "0"],
                            ["1760000060000", "10", "9", "11", "10.5", "3", "0"],  # high < low
                            ["1760000120000", "x", "11", "9", "10.5", "3", "0"],
                            [
                                "1760000180000",
                                "10",
                                "11",
                                "9",
                                "10.5",
                                "-1",
                                "0",
                            ],  # negative volume
                            ["1760000240000"],
                        ]
                    },
                }
            ),
            [(1760000000000 * 1_000_000, 10.0, 11.0, 9.0, 10.5, 3.0)],
        )
        with self.assertRaises(ValueError):
            vp._parse_bybit({"retCode": 10006, "retMsg": "rate limit"})
        with self.assertRaises(ValueError):
            vp._parse_bybit("<html>")

    def test_catalog_rows_that_are_not_on_a_boundary_or_invalid_are_ignored(self) -> None:
        rows = [(MIDNIGHT + MIN, 10.0, 11.0, 9.0, 10.5, 1.0)]
        rows += [(MIDNIGHT + 2 * MIN + 7, 10.0, 11.0, 9.0, 10.5, 1.0)]  # close not on a minute
        rows += [(MIDNIGHT + 3 * MIN, 10.0, 8.0, 9.0, 10.5, 1.0)]  # high below low
        got = vp.load_catalog(lambda bt, a, b: rows, INST, [MIN], MIDNIGHT, MIDNIGHT + HOUR)
        self.assertEqual(sorted(got[MIN]), [MIDNIGHT])

    def test_an_unreadable_series_is_skipped_not_fatal(self) -> None:
        def broken(bar_type: str, a: int, b: int) -> list:
            raise RuntimeError("corrupt parquet")

        payload, _ = vp.build_payload(
            plan(self.cut, MIDNIGHT),
            INST,
            reader=broken,
            fetch=FakeMarket(self.minutes).fetch,
            clock=Clock(),
        )
        self.assertIsNotNone(payload)  # everything came from Bybit

    def test_a_unit_that_is_not_a_kline_size_gives_nothing(self) -> None:
        payload, summary = vp.build_payload(
            plan(self.cut, MIDNIGHT, unit=7 * MIN),
            INST,
            reader=catalog_reader({}),
            fetch=FakeMarket(self.minutes).fetch,
        )
        self.assertIsNone(payload)
        self.assertIn("not available", summary)
        self.assertEqual(vp.build_payload({}, INST)[0], None)

    def test_bybit_product_mapping(self) -> None:
        for inst, category, symbol in (
            ("BTCUSDT-LINEAR.BYBIT", "linear", "BTCUSDT"),
            ("BTCUSD-INVERSE.BYBIT", "inverse", "BTCUSD"),
            ("BTCUSDT-SPOT.BYBIT", "spot", "BTCUSDT"),
        ):
            b = vp.BybitKlines(inst)
            self.assertEqual((b.category, b.symbol), (category, symbol))
        self.assertIsNone(vp.BybitKlines("garbage").category)
        self.assertEqual(vp.BybitKlines("garbage").get(MIN, 0, MIN), {})


class FakeStrategy:
    def __init__(self, the_plan: dict | None = None, boom: bool = False) -> None:
        self.the_plan = the_plan
        self.boom = boom
        self.payload: Any = None
        self.planned_at: list[int] = []

    def vol_plan(self, now_ns: int) -> dict:
        self.planned_at.append(now_ns)
        if self.boom:
            raise RuntimeError("bug in the plan")
        assert self.the_plan is not None
        return self.the_plan

    def vol_set(self, payload: Any) -> None:
        self.payload = payload


class TestAttach(unittest.TestCase):
    def setUp(self) -> None:
        self.cut = MIDNIGHT + 6 * HOUR + 56 * MIN
        self.minutes = minute_klines(MIDNIGHT - DAY, 1440 + 6 * 60 + 56 + 10)
        self.market = FakeMarket(self.minutes)

    def attach(self, strategy: Any, **kw: Any) -> str:
        kw.setdefault("environment_ok", True)
        return vp.attach(
            strategy,
            instrument_id=INST,
            now_ns=self.cut + 20 * NS,
            reader=catalog_reader(
                {"1-MINUTE": [m for m in self.minutes if m[0] + MIN <= self.cut]}
            ),
            fetch=self.market.fetch,
            clock=Clock(self.market),
            **kw,
        )

    def test_hands_the_payload_to_the_strategy(self) -> None:
        s = FakeStrategy(plan(self.cut, MIDNIGHT))
        out = self.attach(s)
        self.assertIsNotNone(s.payload)
        self.assertEqual(s.planned_at, [self.cut + 20 * NS])
        self.assertEqual(s.payload["cut_ns"], self.cut)
        self.assertIn("klines", out)

    def test_testnet_is_skipped_without_touching_anything(self) -> None:
        s = FakeStrategy(plan(self.cut, MIDNIGHT))
        out = self.attach(s, environment_ok=False)
        self.assertIsNone(s.payload)
        self.assertEqual(s.planned_at, [])
        self.assertEqual(self.market.requests, [])
        self.assertIn("skipped", out)

    def test_a_strategy_without_volume_blocks_is_left_alone(self) -> None:
        class Plain:
            pass

        self.assertIn("no volume blocks", self.attach(Plain()))

    def test_it_never_raises(self) -> None:
        s = FakeStrategy(boom=True)
        self.assertIn("failed", self.attach(s))
        self.assertIsNone(s.payload)
        s = FakeStrategy({"unit_ns": "x"})
        self.assertIsNone(self.attach(s) and s.payload)

    def test_no_payload_leaves_the_strategy_untouched(self) -> None:
        market = FakeMarket(self.minutes, error=True)
        s = FakeStrategy(plan(self.cut, MIDNIGHT))
        out = vp.attach(
            s,
            environment_ok=True,
            instrument_id=INST,
            now_ns=self.cut,
            reader=catalog_reader({}),
            fetch=market.fetch,
            clock=Clock(market),
        )
        self.assertIsNone(s.payload)
        self.assertIn("not available", out)


class TestHardening(unittest.TestCase):
    def serve(self, handler_body: Any) -> tuple[Any, str]:
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                handler_body(self)

            def log_message(self, *args: Any) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_port}/v5/market/kline"

    def test_a_hung_preparation_falls_back_and_never_sets_the_payload_later(self) -> None:
        import time

        cut = MIDNIGHT + 6 * HOUR
        minutes = minute_klines(MIDNIGHT - DAY, 1440 + 400)

        def slow_fetch(url: str, timeout: float) -> Any:
            time.sleep(0.6)  # a DNS stall / slow-dripping body: the caller must not wait for it
            return FakeMarket(minutes).fetch(url, timeout)

        s = FakeStrategy(plan(cut, MIDNIGHT))
        started = time.monotonic()
        out = vp.attach(
            s,
            environment_ok=True,
            instrument_id=INST,
            now_ns=cut,
            reader=catalog_reader({}),
            fetch=slow_fetch,
            join_timeout=0.2,
        )
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertIn("timed out", out)
        time.sleep(1.0)  # the worker finishes in the background
        self.assertIsNone(s.payload)  # ... and still never touches the strategy

    def test_a_redirect_fails_closed(self) -> None:
        def redirect(h: Any) -> None:
            h.send_response(302)
            h.send_header("Location", "http://127.0.0.1:1/evil")
            h.end_headers()

        _, url = self.serve(redirect)
        with self.assertRaises(OSError):
            vp.default_fetch(url, 2.0)

    def test_a_foreign_host_and_an_oversize_body_fail_closed(self) -> None:
        from unittest import mock

        def big(h: Any) -> None:
            body = b'{"retCode":0,"result":{"list":[]},"pad":"' + b"x" * 5000 + b'"}'
            h.send_response(200)
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)

        _, url = self.serve(big)
        with self.assertRaises(ValueError):  # the host is not api.bybit.com
            vp.default_fetch(url, 2.0)
        with mock.patch.object(vp, "BYBIT_HOST", "127.0.0.1"):
            self.assertEqual(vp.default_fetch(url, 2.0)["retCode"], 0)
            with mock.patch.object(vp, "MAX_BODY", 1000), self.assertRaises(ValueError):
                vp.default_fetch(url, 2.0)


@unittest.skipUnless(os.name == "posix", "flock")
class TestSharedLock(unittest.TestCase):
    def test_a_writer_holding_the_lock_delays_the_reader_but_never_blocks_it(self) -> None:
        import fcntl
        import time

        with tempfile.TemporaryDirectory() as tmp:
            lock = os.path.join(tmp, ".write.lock")
            with open(lock, "wb") as writer:
                fcntl.flock(writer, fcntl.LOCK_EX)
                started = time.monotonic()
                with vp._shared_lock(tmp, timeout=0.3):
                    pass
                self.assertGreaterEqual(time.monotonic() - started, 0.25)
                self.assertLess(time.monotonic() - started, 2.0)

    def test_no_lock_file_is_fine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, vp._shared_lock(tmp, timeout=0.1):
            pass


def _nautilus() -> bool:
    try:
        import nautilus_trader.persistence  # noqa: F401
    except Exception:
        return False
    return True


@unittest.skipUnless(_nautilus(), "needs Nautilus (run in the node image)")
class TestRealCatalog(unittest.TestCase):
    def test_reads_a_real_parquet_catalog_read_only(self) -> None:
        from nautilus_trader.model import Bar, BarType, Price, Quantity
        from nautilus_trader.persistence import ParquetDataCatalog

        bar_type = BarType.from_str(f"{INST}-1-MINUTE-LAST-EXTERNAL")
        minutes = minute_klines(MIDNIGHT, 30)
        bars = [
            Bar(
                bar_type,
                Price(m[1], 1),
                Price(m[2], 1),
                Price(m[3], 1),
                Price(m[4], 1),
                Quantity(m[5], 3),
                m[0] + MIN,
                m[0] + MIN,
            )
            for m in minutes
        ]
        with tempfile.TemporaryDirectory() as tmp:
            ParquetDataCatalog(tmp).write_bars(bars)
            before = sorted(
                (p, os.stat(p).st_mtime_ns, os.stat(p).st_size)
                for p in (os.path.join(d, f) for d, _, fs in os.walk(tmp) for f in fs)
            )
            rows = vp.read_catalog_bars(tmp, str(bar_type), MIDNIGHT, MIDNIGHT + HOUR)
            self.assertEqual(len(rows), 30)
            self.assertEqual(rows[0][0], MIDNIGHT + MIN)
            self.assertEqual(rows[0][1:], tuple(round(x, 3) for x in minutes[0][1:]))
            # a series that is not there is empty, not an error
            other = f"{INST}-5-MINUTE-LAST-EXTERNAL"
            self.assertEqual(vp.read_catalog_bars(tmp, other, MIDNIGHT, MIDNIGHT + HOUR), [])
            # and a payload built from it
            payload, _ = vp.build_payload(
                plan(MIDNIGHT + 30 * MIN, MIDNIGHT),
                INST,
                catalog_dir=tmp,
                fetch=FakeMarket(minutes, error=True).fetch,
            )
            self.assertIsNotNone(payload)
            self.assertEqual(payload["klines"][0][:2], [MIDNIGHT, 30 * MIN])
            after = sorted(
                (p, os.stat(p).st_mtime_ns, os.stat(p).st_size)
                for p in (os.path.join(d, f) for d, _, fs in os.walk(tmp) for f in fs)
            )
            self.assertEqual(before, after)  # nothing was written


if __name__ == "__main__":
    unittest.main()
