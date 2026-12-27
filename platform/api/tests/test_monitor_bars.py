"""
`GET /api/data/bars` (Patch 1.1c): recent catalog candles for the Monitor charts. Login required,
strict input validation, the 1500-candle / 7-day limits, an unknown series is an empty result, and
a read that gives up (503) instead of waiting for the catalog lock or slowing the recorder.
"""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from platform_api import catalog_ops, monitor_bars
from platform_worker import fixtures

from .helpers import Env, logged_in_env
from .test_second_candles import make_second_bars

INSTRUMENT = fixtures.make_instrument()
IID = str(INSTRUMENT.id)
NS = 1_000_000_000
END_NS = 1_800_000_000 * NS  # close time of the newest stored candle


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


class BarsCase(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.catalog = self.env.config.catalog_dir

    def bars(self, interval: str = "5-SECOND", **params: Any) -> Any:
        query = {"instrument_id": IID, "interval": interval, **params}
        return self.c.get("/api/data/bars", params=query)


class TestAuth(unittest.TestCase):
    def test_login_required(self) -> None:
        env = Env()  # never logged in
        self.addCleanup(env.close)
        query = {"instrument_id": IID, "interval": "5-SECOND"}
        r = env.client.get("/api/data/bars", params=query)
        self.assertEqual(r.status_code, 401)
        self.assertNotIn("candles", r.text)
        # even a malformed request does not get past the login
        self.assertEqual(env.client.get("/api/data/bars").status_code, 401)

    def test_logged_in_can_read_and_it_is_get_only(self) -> None:
        env = logged_in_env()
        self.addCleanup(env.close)
        r = env.client.get("/api/data/bars", params={"instrument_id": IID, "interval": "1-MINUTE"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            env.client.post("/api/data/bars", headers=env.mh, json={}).status_code, 405
        )
        self.assertEqual(env.client.delete("/api/data/bars", headers=env.mh).status_code, 405)


class TestValidation(BarsCase):
    def test_bad_input_is_422(self) -> None:
        cases: list[tuple[dict[str, Any], str]] = [
            ({"instrument_id": "btcusdt", "interval": "5-SECOND"}, "bad_instrument"),
            ({"instrument_id": "BTCUSDT-OPTION.BYBIT", "interval": "5-SECOND"}, "bad_instrument"),
            ({"instrument_id": f"../{IID}", "interval": "5-SECOND"}, "bad_instrument"),
            ({"instrument_id": f"{IID}\n", "interval": "5-SECOND"}, "bad_instrument"),
            ({"instrument_id": IID, "interval": "2-SECOND"}, "bad_interval"),
            ({"instrument_id": IID, "interval": "5-MINUTE"}, "bad_interval"),
            ({"instrument_id": IID, "interval": "5-second"}, "bad_interval"),
            ({"instrument_id": IID, "interval": ""}, "bad_interval"),
            ({"instrument_id": IID, "interval": "5-SECOND", "limit": "0"}, "validation_error"),
            ({"instrument_id": IID, "interval": "5-SECOND", "limit": "1501"}, "validation_error"),
            ({"instrument_id": IID, "interval": "5-SECOND", "limit": "-3"}, "validation_error"),
            ({"instrument_id": IID, "interval": "5-SECOND", "limit": "x"}, "validation_error"),
            ({"instrument_id": IID, "interval": "5-SECOND", "limit": "1.5"}, "validation_error"),
            ({"interval": "5-SECOND"}, "validation_error"),
            ({"instrument_id": IID}, "validation_error"),
        ]
        for params, code in cases:
            with self.subTest(params):
                r = self.c.get("/api/data/bars", params=params)
                self.assertEqual(r.status_code, 422, r.text)
                self.assertEqual(r.json()["error"], code)

    def test_one_second_candles_are_live_only(self) -> None:
        r = self.bars("1-SECOND")
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "live_only")


class TestRead(BarsCase):
    def test_unknown_series_is_an_empty_result(self) -> None:
        r = self.bars("5-SECOND")  # the catalog directory does not even exist yet
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertFalse(body["found"])
        self.assertEqual((body["candles"], body["count"]), ([], 0))
        self.assertEqual(body["bar_type"], f"{IID}-5-SECOND-LAST-INTERNAL")
        # a catalog that holds other series only
        write_series(self.catalog, make_second_bars(IID, 10, 20, end_ns=END_NS))
        for interval in ("5-SECOND", "30-SECOND", "1-MINUTE"):
            self.assertFalse(self.bars(interval).json()["found"], interval)
        other = self.c.get(
            "/api/data/bars",
            params={"instrument_id": "ETHUSDT-LINEAR.BYBIT", "interval": "10-SECOND"},
        )
        self.assertFalse(other.json()["found"])

    def test_default_cap_is_1500_newest_candles(self) -> None:
        write_series(self.catalog, make_second_bars(IID, 5, 2000, end_ns=END_NS))
        body = self.bars("5-SECOND").json()
        self.assertTrue(body["found"])
        self.assertEqual(body["count"], monitor_bars.MAX_CANDLES)
        self.assertEqual(len(body["candles"]), 1500)
        self.assertTrue(body["has_earlier"])
        times = [c["t"] for c in body["candles"]]
        self.assertEqual(times, sorted(set(times)))
        # `t` is the OPEN time: the newest candle closed at END_NS
        self.assertEqual(times[-1], END_NS // NS - 5)
        self.assertEqual(times[-1] - times[0], 5 * 1499)
        self.assertEqual(set(body["candles"][0]), {"t", "o", "h", "l", "c", "v"})

    def test_limit_returns_the_newest_n(self) -> None:
        write_series(self.catalog, make_second_bars(IID, 10, 100, end_ns=END_NS))
        body = self.bars("10-SECOND", limit=7).json()
        self.assertEqual(body["count"], 7)
        self.assertEqual(body["candles"][-1]["t"], END_NS // NS - 10)
        self.assertEqual(body["candles"][0]["t"], END_NS // NS - 70)
        self.assertEqual(self.bars("10-SECOND", limit=1500).json()["count"], 100)
        self.assertFalse(self.bars("10-SECOND", limit=1500).json()["has_earlier"])

    def test_a_short_series_returns_everything(self) -> None:
        write_series(self.catalog, make_second_bars(IID, 15, 12, end_ns=END_NS))
        body = self.bars("15-SECOND").json()
        self.assertEqual(body["count"], 12)
        self.assertFalse(body["has_earlier"])

    def test_values_follow_the_stored_bars(self) -> None:
        bars = make_second_bars(IID, 5, 3, end_ns=END_NS)
        write_series(self.catalog, bars)
        got = self.bars("5-SECOND").json()["candles"]
        for bar, candle in zip(bars, got, strict=True):
            self.assertAlmostEqual(candle["o"], float(bar.open), places=6)
            self.assertAlmostEqual(candle["h"], float(bar.high), places=6)
            self.assertAlmostEqual(candle["l"], float(bar.low), places=6)
            self.assertAlmostEqual(candle["c"], float(bar.close), places=6)
            self.assertEqual(candle["v"], 1.25)
            self.assertEqual(candle["t"], int(bar.ts_event) // NS - 5)

    def test_minute_history(self) -> None:
        bars = fixtures.make_bars(INSTRUMENT, 2000)  # 1-MINUTE, EXTERNAL
        write_series(self.catalog, bars)
        body = self.bars("1-MINUTE").json()
        self.assertEqual(body["count"], 1500)
        ts = [c["t"] for c in body["candles"]]
        self.assertEqual({b - a for a, b in zip(ts, ts[1:], strict=False)}, {60})
        self.assertEqual(ts[-1], int(bars[-1].ts_event) // NS - 60)
        self.assertEqual(body["bar_type"], f"{IID}-1-MINUTE-LAST-EXTERNAL")

    def test_series_do_not_mix(self) -> None:
        write_series(self.catalog, make_second_bars(IID, 5, 30, end_ns=END_NS))
        write_series(self.catalog, make_second_bars(IID, 30, 8, end_ns=END_NS))
        self.assertEqual(self.bars("5-SECOND").json()["count"], 30)
        self.assertEqual(self.bars("30-SECOND").json()["count"], 8)

    def test_reading_writes_nothing(self) -> None:
        write_series(self.catalog, make_second_bars(IID, 5, 50, end_ns=END_NS))
        before = tree(self.catalog)
        self.assertEqual(self.bars("5-SECOND").status_code, 200)
        self.assertEqual(self.bars("1-MINUTE").status_code, 200)
        self.assertEqual(tree(self.catalog), before)

    def test_unexpected_errors_do_not_leak(self) -> None:
        with mock.patch.object(
            monitor_bars, "read_recent_bars", side_effect=RuntimeError("/secret/path exploded")
        ):
            r = self.bars("5-SECOND")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["error"], "catalog_unavailable")
        self.assertNotIn("secret", r.text)


class TestWindows(unittest.TestCase):
    def test_second_candles_never_look_back_more_than_seven_days(self) -> None:
        self.assertEqual(monitor_bars.MAX_SECOND_WINDOW_S, 7 * 86_400)
        for interval in ("5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"):
            self.assertLessEqual(monitor_bars.window_seconds(interval, 10**9), 7 * 86_400)
            # at the API cap the window is far inside the 7 days
            self.assertLessEqual(monitor_bars.window_seconds(interval, 1500), 1500 * 30)

    def test_minute_window_is_the_candle_count(self) -> None:
        self.assertEqual(monitor_bars.window_seconds("1-MINUTE", 1500), 1500 * 60)

    def test_the_cap_is_1500(self) -> None:
        self.assertEqual(monitor_bars.MAX_CANDLES, 1500)

    def test_live_only_interval_has_no_history_series(self) -> None:
        self.assertNotIn("1-SECOND", monitor_bars.HISTORY_SERIES)
        self.assertEqual(
            set(monitor_bars.HISTORY_SERIES),
            {"5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND", "1-MINUTE"},
        )


class TestLockAndSlots(BarsCase):
    def test_gives_up_when_a_writer_holds_the_lock_and_never_blocks_it(self) -> None:
        write_series(self.catalog, make_second_bars(IID, 5, 50, end_ns=END_NS))
        with catalog_ops.write_lock(self.catalog):
            t0 = time.monotonic()
            r = self.bars("5-SECOND")
            took = time.monotonic() - t0
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual(r.json()["error"], "catalog_busy")
        self.assertEqual(r.headers.get("retry-after"), "2")
        self.assertGreaterEqual(took, monitor_bars.LOCK_TIMEOUT - 0.05)
        self.assertLess(took, 3.0)  # gave up, did not wait for the 30 s of the backtester
        # the failed read left no lock behind: a writer gets in at once
        t0 = time.monotonic()
        with catalog_ops.write_lock(self.catalog, timeout=2.0):
            pass
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(self.bars("5-SECOND").status_code, 200)

    def test_a_finished_read_releases_the_lock_for_the_recorder(self) -> None:
        write_series(self.catalog, make_second_bars(IID, 5, 50, end_ns=END_NS))
        self.assertEqual(self.bars("5-SECOND").status_code, 200)
        t0 = time.monotonic()
        with catalog_ops.write_lock(self.catalog, timeout=2.0):
            pass
        self.assertLess(time.monotonic() - t0, 0.5)

    def test_waits_a_short_while_for_a_writer_that_is_nearly_done(self) -> None:
        write_series(self.catalog, make_second_bars(IID, 5, 50, end_ns=END_NS))
        started = threading.Event()

        def writer() -> None:
            with catalog_ops.write_lock(self.catalog):
                started.set()
                time.sleep(0.2)

        thread = threading.Thread(target=writer)
        thread.start()
        started.wait(2)
        r = self.bars("5-SECOND")
        thread.join()
        self.assertEqual(r.status_code, 200, r.text)

    def test_too_many_concurrent_reads_give_up_at_once(self) -> None:
        write_series(self.catalog, make_second_bars(IID, 5, 50, end_ns=END_NS))
        taken = [
            monitor_bars._SLOTS.acquire(blocking=False) for _ in range(monitor_bars.MAX_CONCURRENT)
        ]
        try:
            t0 = time.monotonic()
            r = self.bars("5-SECOND")
            self.assertLess(time.monotonic() - t0, 0.4)
        finally:
            for ok in taken:
                if ok:
                    monitor_bars._SLOTS.release()
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["error"], "catalog_busy")
        self.assertEqual(self.bars("5-SECOND").status_code, 200)

    def test_read_only_catalog_directory_still_reads(self) -> None:
        write_series(self.catalog, make_second_bars(IID, 5, 50, end_ns=END_NS))
        # the lock file is opened read-only (an fd is all a shared lock needs)
        self.assertTrue((self.catalog / ".write.lock").exists())
        with monitor_bars.shared_lock_or_give_up(self.catalog, 0.2):
            pass


class TestRows(unittest.TestCase):
    def test_duplicates_and_order(self) -> None:
        bars = make_second_bars(IID, 5, 6, end_ns=END_NS)
        rows = monitor_bars.candle_rows([bars[3], bars[0], *bars, bars[5]], 5, 1500)
        self.assertEqual(len(rows), 6)
        self.assertEqual([r["t"] for r in rows], sorted(r["t"] for r in rows))
        self.assertEqual(len(monitor_bars.candle_rows(bars, 5, 2)), 2)

    def test_missing_catalog_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = monitor_bars.read_recent_bars(Path(tmp) / "nope", IID, "5-SECOND")
        self.assertEqual((out["found"], out["candles"]), (False, []))


@unittest.skipUnless(
    os.environ.get("REAL_CATALOG"), "set REAL_CATALOG to a (read-only) catalog dir"
)
class TestRealCatalog(unittest.TestCase):
    """
    Run against a real catalog mounted READ-ONLY.
    """

    def test_real_series(self) -> None:
        catalog = os.environ["REAL_CATALOG"]
        listing = catalog_ops.list_catalog(catalog, count_rows=False)
        checked = 0
        for entry in listing["bar_types"]:
            interval = entry["interval"]
            if interval not in monitor_bars.HISTORY_SERIES:
                continue
            if entry["aggregation_source"] != monitor_bars.HISTORY_SERIES[interval][1]:
                continue
            out = monitor_bars.read_recent_bars(catalog, entry["instrument_id"], interval)
            self.assertTrue(out["found"], entry["bar_type"])
            self.assertGreater(out["count"], 0)
            self.assertLessEqual(out["count"], 1500)
            times = [c["t"] for c in out["candles"]]
            self.assertEqual(times, sorted(set(times)))
            for c in out["candles"]:
                self.assertLessEqual(c["l"], min(c["o"], c["c"]))
                self.assertGreaterEqual(c["h"], max(c["o"], c["c"]))
                self.assertGreaterEqual(c["v"], 0)
            checked += 1
            print(
                f"real {entry['bar_type']}: {out['count']} candles "
                f"{times[0]}..{times[-1]} has_earlier={out['has_earlier']}"
            )
        self.assertGreater(checked, 0, "no chart series in the catalog")


if __name__ == "__main__":
    unittest.main()
