"""
Second candles (Patch 1.1a), recorder side: which stream entries are stored (enabled 5/10/15/30-second
INTERNAL candles; 1-second readings NEVER), the settings the recorder follows, the retention that only
ever deletes second-candle series, and the catalog listing of the new series.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from platform_api import catalog_ops, runtime_settings
from platform_api.recorder import (
    Recorder,
    RecorderConfig,
    apply_retention,
    is_second_bar_type,
    parse_entry,
)
from platform_worker import fixtures

INSTRUMENT = fixtures.make_instrument()
IID = str(INSTRUMENT.id)
PREFIX = "trader-TRADER-001:stream:data.bars."
NS = 1_000_000_000
DAY = 86_400 * NS


def make_second_bars(
    instrument_id: str, step: int, count: int, *, end_ns: int, price: float = 60_000.0
) -> list[Any]:
    """
    `count` consistent candles of `step` seconds whose last one closes at `end_ns`.
    """
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    bar_type = BarType.from_str(f"{instrument_id}-{step}-SECOND-LAST-INTERNAL")
    bars = []
    for k in range(count):
        close_ns = end_ns - (count - 1 - k) * step * NS
        o = price + (k % 7)
        c = price + ((k * 3) % 5)
        bars.append(
            Bar(
                bar_type,
                Price.from_str(f"{o:.2f}"),
                Price.from_str(f"{max(o, c) + 1.5:.2f}"),
                Price.from_str(f"{min(o, c) - 1.5:.2f}"),
                Price.from_str(f"{c:.2f}"),
                Quantity.from_str("1.250"),
                close_ns,
                close_ns,
            )
        )
    return bars


def entry(bar: Any, entry_id: str) -> tuple[str, dict[str, str]]:
    payload = {
        "type": "Bar",
        "bar_type": str(bar.bar_type),
        "open": str(bar.open),
        "high": str(bar.high),
        "low": str(bar.low),
        "close": str(bar.close),
        "volume": str(bar.volume),
        "ts_event": int(bar.ts_event),
        "ts_init": int(bar.ts_event),
    }
    return entry_id, {
        "topic": f"data.bars.{bar.bar_type}",
        "type": "Bar",
        "payload": json.dumps(payload),
        "encoding": "json",
    }


class MultiStreamRedis:
    """
    Several streams; every bar goes on the stream named after its own bar type unless overridden.
    """

    def __init__(self) -> None:
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.values: dict[str, str] = {}
        self._seq = 0

    def add(self, bar: Any, stream_bar_type: str | None = None) -> None:
        self._seq += 1
        key = PREFIX + (stream_bar_type or str(bar.bar_type))
        self.streams.setdefault(key, []).append(entry(bar, f"{self._seq}-0"))

    def scan_iter(self, match: str = "*", count: int = 100):  # type: ignore[no-untyped-def]
        yield from list(self.streams)

    def xread(self, streams: dict[str, str], count: int = 100, block: int = 0):  # type: ignore[no-untyped-def]
        out = []
        for key, last in streams.items():
            fresh = [e for e in self.streams.get(key, []) if last == "0" or e[0] > last]
            if fresh:
                out.append((key, fresh))
        return out

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.values[key] = value


class RecorderCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.catalog = Path(self.tmp.name) / "catalog"
        self.deploy = Path(self.tmp.name) / "deploy"
        self.deploy.mkdir()
        self.cfg = RecorderConfig(
            {
                "CATALOG_DIR": str(self.catalog),
                "DEPLOY_DIR": str(self.deploy),
                "RECORDER_FLUSH_SECS": "1",
            }
        )
        self.redis = MultiStreamRedis()

    def recorder(self) -> Recorder:
        rec = Recorder(self.cfg, self.redis)
        rec.instruments[IID] = INSTRUMENT  # no network in tests
        rec.load_market_data()
        return rec

    def write_settings(self, market_data: dict[str, Any] | None) -> None:
        doc = runtime_settings.default_settings("e" * 12, "2026-11-04T00:00:00Z")
        if market_data is not None:
            doc["market_data"] = market_data
        runtime_settings.write_settings(self.deploy, doc)

    def rows(self, bar_type: str) -> list[Any]:
        from nautilus_trader.model import NautilusDataType

        return catalog_ops.open_catalog(self.catalog).query(
            NautilusDataType.Bar, identifiers=[bar_type]
        )

    def run_recorder(self, rec: Recorder) -> int:
        rec.discover()
        rec.poll(block_ms=0)
        return rec.flush(force=True)


class TestAcceptDropRules(RecorderCase):
    def now_end(self) -> int:
        return (time.time_ns() // (30 * NS)) * 30 * NS - 60 * NS

    def test_defaults_without_settings_store_the_four_intervals_never_one_second(self) -> None:
        end = self.now_end()
        for step in (1, 5, 10, 15, 30):
            for bar in make_second_bars(IID, step, 4, end_ns=end):
                self.redis.add(bar)
        rec = self.recorder()
        self.assertIsNone(rec.market_data)
        self.assertEqual(self.run_recorder(rec), 16)  # 4 intervals x 4 candles
        for step in (5, 10, 15, 30):
            self.assertEqual(len(self.rows(f"{IID}-{step}-SECOND-LAST-INTERNAL")), 4)
        self.assertEqual(self.rows(f"{IID}-1-SECOND-LAST-INTERNAL"), [])
        self.assertEqual(rec.dropped_by_reason, {"one_second_live_only": 4})
        from nautilus_trader.model import NautilusDataType

        listed = catalog_ops.open_catalog(self.catalog).list_instruments(NautilusDataType.Bar)
        self.assertFalse([b for b in listed if "-1-SECOND" in b])  # 1-second never reaches disk

    def test_only_enabled_intervals_of_the_instrument_are_stored(self) -> None:
        self.write_settings({"second_intervals": {IID: ["10-SECOND", "30-SECOND"]}})
        end = self.now_end()
        for step in (5, 10, 15, 30):
            for bar in make_second_bars(IID, step, 3, end_ns=end):
                self.redis.add(bar)
        rec = self.recorder()
        self.assertEqual(self.run_recorder(rec), 6)
        self.assertEqual(len(self.rows(f"{IID}-10-SECOND-LAST-INTERNAL")), 3)
        self.assertEqual(len(self.rows(f"{IID}-30-SECOND-LAST-INTERNAL")), 3)
        self.assertEqual(self.rows(f"{IID}-5-SECOND-LAST-INTERNAL"), [])
        self.assertEqual(self.rows(f"{IID}-15-SECOND-LAST-INTERNAL"), [])
        self.assertEqual(rec.dropped_by_reason, {"interval_disabled": 6})

    def test_all_intervals_off_stores_no_second_candle(self) -> None:
        self.write_settings({"second_intervals": {IID: []}})
        for bar in make_second_bars(IID, 5, 3, end_ns=self.now_end()):
            self.redis.add(bar)
        rec = self.recorder()
        self.assertEqual(self.run_recorder(rec), 0)
        self.assertEqual(rec.dropped_by_reason, {"interval_disabled": 3})

    def test_settings_changes_are_followed_and_a_broken_file_keeps_the_last_good_one(self) -> None:
        self.write_settings({"second_intervals": {IID: ["5-SECOND"]}})
        rec = self.recorder()
        self.assertTrue(rec.second_enabled(IID, "5-SECOND"))
        self.assertFalse(rec.second_enabled(IID, "10-SECOND"))
        self.write_settings({"second_intervals": {IID: ["10-SECOND"]}})
        rec.load_market_data()
        self.assertFalse(rec.second_enabled(IID, "5-SECOND"))
        self.assertTrue(rec.second_enabled(IID, "10-SECOND"))
        (self.deploy / runtime_settings.SETTINGS_FILE).write_text("{broken")
        rec.load_market_data()
        self.assertIn("not valid JSON", rec.market_data_error or "")
        self.assertTrue(rec.second_enabled(IID, "10-SECOND"))  # last good value kept
        self.write_settings(None)  # section gone -> defaults
        rec.load_market_data()
        self.assertIsNone(rec.market_data_error)
        self.assertTrue(rec.second_enabled(IID, "5-SECOND"))
        self.assertEqual(rec.status()["second_candles"]["market_data_error"], None)

    def test_missing_deploy_dir_means_defaults(self) -> None:
        cfg = RecorderConfig({"CATALOG_DIR": str(self.catalog), "DEPLOY_DIR": "/nonexistent"})
        rec = Recorder(cfg, self.redis)
        rec.load_market_data()
        self.assertIsNone(rec.market_data)
        self.assertTrue(rec.second_enabled(IID, "30-SECOND"))

    def test_forged_and_malformed_second_entries_are_dropped(self) -> None:
        end = self.now_end()
        good = make_second_bars(IID, 5, 1, end_ns=end)[0]
        self.redis.add(good)
        # a 5-second bar on the stream of another bar type
        other = make_second_bars(IID, 10, 1, end_ns=end)[0]
        self.redis.add(other, stream_bar_type=str(good.bar_type))
        # a future timestamp
        self.redis.add(make_second_bars(IID, 15, 1, end_ns=time.time_ns() + 10**15)[0])
        # not a supported step (60 s) / not LAST-INTERNAL (BID quotes bars)
        from nautilus_trader.model import Bar, BarType, Price, Quantity

        for text in (
            f"{IID}-60-SECOND-LAST-INTERNAL",
            f"{IID}-5-SECOND-BID-INTERNAL",
            f"{IID}-5-SECOND-LAST-EXTERNAL-XX",
        ):
            try:
                bar_type = BarType.from_str(text)
            except Exception:
                continue
            forged = Bar(
                bar_type,
                Price.from_str("1.00"),
                Price.from_str("2.00"),
                Price.from_str("1.00"),
                Price.from_str("1.50"),
                Quantity.from_str("1.000"),
                end,
                end,
            )
            self.redis.add(forged)
        # inconsistent OHLC (high below close)
        broken = make_second_bars(IID, 30, 1, end_ns=end)[0]
        key, fields = entry(broken, "999-0")
        payload = json.loads(fields["payload"])
        payload["high"] = "1.00"
        fields["payload"] = json.dumps(payload)
        self.redis.streams.setdefault(PREFIX + str(broken.bar_type), []).append((key, fields))
        rec = self.recorder()
        self.assertEqual(self.run_recorder(rec), 1)
        self.assertEqual(len(self.rows(str(good.bar_type))), 1)
        reasons = rec.dropped_by_reason
        self.assertEqual(reasons["stream_mismatch"], 1)
        self.assertEqual(reasons["future_timestamp"], 1)
        # the inconsistent candle (high below close) never becomes a Bar at all
        self.assertIsNone(parse_entry(fields))
        self.assertEqual(sum(reasons.values()), rec.dropped)

    def test_second_candles_are_idempotent_across_a_restart(self) -> None:
        for bar in make_second_bars(IID, 5, 6, end_ns=self.now_end()):
            self.redis.add(bar)
        self.assertEqual(self.run_recorder(self.recorder()), 6)
        self.assertEqual(self.run_recorder(self.recorder()), 0)  # re-read from the stream start
        self.assertEqual(len(self.rows(f"{IID}-5-SECOND-LAST-INTERNAL")), 6)

    def test_minute_recording_is_unchanged(self) -> None:
        bars = fixtures.make_bars(INSTRUMENT, 5)
        from .test_recorder import BAR_TYPE
        from .test_recorder import entry as minute_entry

        self.redis.streams[PREFIX + BAR_TYPE] = [
            minute_entry(b, f"{i + 1}-0") for i, b in enumerate(bars)
        ]
        rec = self.recorder()
        self.assertEqual(self.run_recorder(rec), 5)
        self.assertEqual(rec.dropped, 0)
        self.assertEqual(len(self.rows(BAR_TYPE)), 5)

    def test_status_reports_the_drop_reasons_and_retention(self) -> None:
        for bar in make_second_bars(IID, 1, 2, end_ns=self.now_end()):
            self.redis.add(bar)
        rec = self.recorder()
        rec.discover()
        rec.poll(block_ms=0)
        status = rec.status()
        self.assertEqual(status["dropped_by_reason"], {"one_second_live_only": 2})
        self.assertEqual(status["second_candles"]["retention"]["retention_days"], 7)
        json.dumps(status)  # the status travels as JSON


class TestRetention(RecorderCase):
    def seed(self, iid: str, step: int, count: int, end_ns: int) -> str:
        bars = make_second_bars(iid, step, count, end_ns=end_ns)
        bar_type = str(bars[0].bar_type)
        from platform_api import downloader

        downloader.write_symbol(self.catalog, INSTRUMENT, bar_type, bars)
        return bar_type

    def test_only_old_second_candles_are_deleted_and_nothing_else(self) -> None:
        now = time.time_ns()
        old_end = now - 10 * DAY  # 10 days old: outside the 7 day window
        # a series that straddles the cutoff: 2 days of 30 s candles, from 8 to 6 days ago
        straddle_end = now - 6 * DAY
        straddle = self.seed(IID, 30, 2 * 2880, straddle_end)
        recent = self.seed(IID, 5, 50, now - 120 * NS)
        old_only = self.seed(IID, 10, 40, old_end)
        # minute and daily data far older than any retention must survive
        minute_bars = fixtures.make_bars(INSTRUMENT, 30)
        minute_type = f"{IID}-1-MINUTE-LAST-EXTERNAL"
        from platform_api import downloader

        downloader.write_symbol(self.catalog, INSTRUMENT, minute_type, minute_bars)
        before_minute = len(self.rows(minute_type))
        first_minute_ts = int(minute_bars[0].ts_event)
        self.assertLess(first_minute_ts, now - 30 * DAY)  # fixtures date from 2025

        cutoff = now - 7 * DAY
        before_straddle = self.rows(straddle)
        expected_deleted = sum(1 for b in before_straddle if int(b.ts_event) < cutoff) + 40
        result = apply_retention(self.catalog, 7, now_ns=now)
        self.assertEqual(result["deleted_rows"], expected_deleted)
        self.assertEqual(result["series_trimmed"], 2)

        after_straddle = self.rows(straddle)
        self.assertEqual(len(after_straddle), len(before_straddle) - (expected_deleted - 40))
        self.assertGreaterEqual(int(after_straddle[0].ts_event), cutoff)
        self.assertEqual(int(after_straddle[-1].ts_event), int(before_straddle[-1].ts_event))
        self.assertEqual(self.rows(old_only), [])
        self.assertEqual(len(self.rows(recent)), 50)  # inside the window: untouched
        self.assertEqual(len(self.rows(minute_type)), before_minute)  # never touched
        self.assertEqual(int(self.rows(minute_type)[0].ts_event), first_minute_ts)
        # instrument definitions stay
        self.assertEqual(
            [str(i.id) for i in catalog_ops.open_catalog(self.catalog).instruments()], [IID]
        )
        # a second run has nothing left to do
        again = apply_retention(self.catalog, 7, now_ns=now)
        self.assertEqual((again["deleted_rows"], again["series_trimmed"]), (0, 0))

    def test_retention_window_follows_the_setting(self) -> None:
        now = time.time_ns()
        series = self.seed(IID, 30, 3 * 2880, now - 60 * NS)  # three days of candles
        self.assertEqual(apply_retention(self.catalog, 90, now_ns=now)["deleted_rows"], 0)
        result = apply_retention(self.catalog, 1, now_ns=now)
        self.assertGreater(result["deleted_rows"], 2 * 2880 - 5)
        remaining = self.rows(series)
        self.assertGreaterEqual(int(remaining[0].ts_event), now - DAY)
        with self.assertRaises(ValueError):
            apply_retention(self.catalog, 0, now_ns=now)

    def test_empty_or_missing_catalog_is_fine(self) -> None:
        self.assertEqual(apply_retention(self.catalog, 7)["deleted_rows"], 0)  # directory missing
        catalog_ops.open_catalog(self.catalog)
        self.assertEqual(apply_retention(self.catalog, 7)["deleted_rows"], 0)

    def test_only_second_bar_types_qualify(self) -> None:
        for yes in (
            f"{IID}-5-SECOND-LAST-INTERNAL",
            f"{IID}-1-SECOND-LAST-INTERNAL",
            f"{IID}-30-SECOND-LAST-INTERNAL",
        ):
            self.assertTrue(is_second_bar_type(yes), yes)
        for no in (
            f"{IID}-1-MINUTE-LAST-EXTERNAL",
            f"{IID}-1-MINUTE-LAST-INTERNAL",
            f"{IID}-1-HOUR-LAST-EXTERNAL",
            f"{IID}-1-DAY-LAST-EXTERNAL",
            f"{IID}-5-SECOND-LAST-EXTERNAL",
            f"{IID}-SECOND-LAST-INTERNAL",
            f"{IID}-5-SECONDS-LAST-INTERNAL",
        ):
            self.assertFalse(is_second_bar_type(no), no)

    def test_run_retention_updates_the_status_and_survives_errors(self) -> None:
        now = time.time_ns()
        self.seed(IID, 10, 40, now - 10 * DAY)
        rec = self.recorder()
        result = rec.run_retention(now_ns=now)
        self.assertEqual(result["deleted_rows"], 40)
        status = rec.status()["second_candles"]["retention"]
        self.assertEqual(status["last_deleted_rows"], 40)
        self.assertEqual(status["deleted_rows_total"], 40)
        self.assertEqual(status["retention_days"], 7)
        self.assertIsNone(status["last_error"])
        self.assertGreater(status["next_run"], time.time() + 23 * 3600)
        # retention days come from the settings
        self.write_settings({"retention_days": 30})
        rec.load_market_data()
        rec.run_retention(now_ns=now)
        self.assertEqual(rec.status()["second_candles"]["retention"]["retention_days"], 30)
        # a failing run is reported and retried in about an hour, never raised
        from unittest import mock

        with mock.patch("platform_api.recorder.apply_retention", side_effect=TimeoutError("lock")):
            failed = rec.run_retention(now_ns=now)
        self.assertIn("lock", failed["error"])
        self.assertIn("TimeoutError", rec.status()["second_candles"]["retention"]["last_error"])
        self.assertLess(rec._next_retention, time.time() + 3601)


class TestRetentionNeedsReadableSettings(TestRetention):
    def settings_path(self) -> Path:
        return self.deploy / runtime_settings.SETTINGS_FILE

    def test_unreadable_or_invalid_settings_at_start_delete_nothing(self) -> None:
        now = time.time_ns()
        old = self.seed(IID, 10, 40, now - 20 * DAY)  # a user who chose 30 days keeps this
        for content in (b"{broken", b"\xff\xfe\x00 not utf-8", b"[" * 25000 + b"]" * 25000):
            self.settings_path().write_bytes(content)
            rec = self.recorder()  # must not raise (UnicodeDecodeError / RecursionError)
            self.assertTrue(rec.market_data_error)
            result = rec.run_retention(now_ns=now)
            self.assertTrue(result.get("skipped"))
            self.assertEqual(len(self.rows(old)), 40)
            self.assertIn("skipped", rec.status()["second_candles"]["retention"]["last_error"])
            self.assertLess(rec._next_retention, time.time() + 3601)

    def test_good_then_broken_uses_the_last_good_retention(self) -> None:
        now = time.time_ns()
        old = self.seed(IID, 10, 40, now - 20 * DAY)
        self.write_settings({"retention_days": 30})
        rec = self.recorder()
        self.settings_path().write_bytes(b"\xff\xfe")
        rec.load_market_data()  # does not raise, keeps the last good value
        self.assertTrue(rec.market_data_error)
        self.assertEqual(rec.run_retention(now_ns=now)["deleted_rows"], 0)  # 30 days: still kept
        self.assertEqual(len(self.rows(old)), 40)
        self.assertEqual(rec.status()["second_candles"]["retention"]["retention_days"], 30)

    def test_absent_settings_file_means_the_default_and_runs(self) -> None:
        now = time.time_ns()
        old = self.seed(IID, 10, 40, now - 20 * DAY)
        rec = self.recorder()
        self.assertEqual(rec.run_retention(now_ns=now)["deleted_rows"], 40)
        self.assertEqual(self.rows(old), [])


class TestCatalogListing(RecorderCase):
    def test_second_series_are_listed_with_rows_and_contiguous_coverage(self) -> None:
        from platform_api import downloader

        end = (time.time_ns() // (5 * NS)) * 5 * NS - 60 * NS
        bars = make_second_bars(IID, 5, 24, end_ns=end)
        # two writes with a normal 30 s flush gap in between: still one contiguous segment
        downloader.write_symbol(self.catalog, INSTRUMENT, str(bars[0].bar_type), bars[:12])
        downloader.write_symbol(self.catalog, INSTRUMENT, str(bars[0].bar_type), bars[12:])
        listing = catalog_ops.list_catalog(self.catalog)
        (series,) = listing["bar_types"]
        self.assertEqual(series["bar_type"], f"{IID}-5-SECOND-LAST-INTERNAL")
        self.assertEqual(series["interval"], "5-SECOND")
        self.assertEqual(series["aggregation_source"], "INTERNAL")
        self.assertEqual(series["rows"], 24)
        self.assertEqual(len(series["segments"]), 1)
        # ts on the window close, candle consistent
        got = self.rows_of(series["bar_type"])
        self.assertEqual([int(b.ts_event) for b in got], [int(b.ts_event) for b in bars])
        for b in got:
            self.assertGreaterEqual(
                b.high.as_double(), max(b.open.as_double(), b.close.as_double())
            )
            self.assertLessEqual(b.low.as_double(), min(b.open.as_double(), b.close.as_double()))

    def test_row_count_follows_a_healed_hole(self) -> None:
        from platform_api import downloader

        end = (time.time_ns() // (5 * NS)) * 5 * NS - 60 * NS
        bars = make_second_bars(IID, 5, 12, end_ns=end)
        bar_type = str(bars[0].bar_type)
        downloader.write_symbol(self.catalog, INSTRUMENT, bar_type, bars[:4] + bars[8:])
        self.assertEqual(catalog_ops.list_catalog(self.catalog)["bar_types"][0]["rows"], 8)
        downloader.write_symbol(self.catalog, INSTRUMENT, bar_type, bars[4:8])  # heals the hole
        self.assertEqual(catalog_ops.list_catalog(self.catalog)["bar_types"][0]["rows"], 12)
        # same files -> cached; a changed file (size/mtime) -> recounted even with equal intervals
        key = next(iter(catalog_ops._COUNT_CACHE))
        signature, rows = catalog_ops._COUNT_CACHE[key]
        catalog_ops._COUNT_CACHE[key] = (((signature[0][0], -5, -5),), 999)
        self.assertEqual(catalog_ops.list_catalog(self.catalog)["bar_types"][0]["rows"], 12)

    def rows_of(self, bar_type: str) -> list[Any]:
        return self.rows(bar_type)

    def test_interval_seconds(self) -> None:
        self.assertEqual(catalog_ops.interval_seconds("5-SECOND"), 5)
        self.assertEqual(catalog_ops.interval_seconds("30-SECOND"), 30)
        self.assertEqual(catalog_ops.interval_seconds("1-MINUTE"), 60)
        self.assertEqual(catalog_ops.interval_seconds("1-HOUR"), 3600)
        self.assertEqual(catalog_ops.interval_seconds("weird"), 60)


if __name__ == "__main__":
    unittest.main()
