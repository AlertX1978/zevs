"""
Recorder tests: stream entries -> bars -> catalog, idempotent re-reads, status document.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from collections import namedtuple
from pathlib import Path
from typing import Any
from unittest import mock

from platform_api import catalog_ops
from platform_api.recorder import Recorder, RecorderConfig, parse_entry
from platform_worker import fixtures

INSTRUMENT = fixtures.make_instrument()
BAR_TYPE = f"{INSTRUMENT.id}-1-MINUTE-LAST-EXTERNAL"
STREAM = f"trader-TRADER-001:stream:data.bars.{BAR_TYPE}"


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
        "ts_init": int(bar.ts_event) + 5_000_000,  # received a little later than the close
    }
    return entry_id, {
        "topic": f"data.bars.{BAR_TYPE}",
        "type": "Bar",
        "payload": json.dumps(payload),
        "encoding": "json",
    }


class StreamRedis:
    def __init__(self, entries: list[tuple[str, dict[str, str]]]) -> None:
        self.entries = entries
        self.values: dict[str, str] = {}

    def scan_iter(self, match: str = "*", count: int = 100):  # type: ignore[no-untyped-def]
        yield STREAM

    def xread(self, streams: dict[str, str], count: int = 100, block: int = 0):  # type: ignore[no-untyped-def]
        last = streams[STREAM]
        fresh = [e for e in self.entries if last == "0" or e[0] > last]
        return [(STREAM, fresh)] if fresh else []

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.values[key] = value


class TestRecorder(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.catalog = Path(self.tmp.name) / "catalog"
        self.cfg = RecorderConfig({"CATALOG_DIR": str(self.catalog), "RECORDER_FLUSH_SECS": "1"})
        self.bars = fixtures.make_bars(INSTRUMENT, 30)

    def recorder(self, redis: StreamRedis) -> Recorder:
        rec = Recorder(self.cfg, redis)
        rec.instruments[str(INSTRUMENT.id)] = INSTRUMENT  # no network in tests
        return rec

    def count(self) -> int:
        from nautilus_trader.model import NautilusDataType

        return len(
            catalog_ops.open_catalog(self.catalog).query(
                NautilusDataType.Bar, identifiers=[BAR_TYPE]
            )
        )

    def test_parse_entry_sets_ts_init_to_close_time(self) -> None:
        _, fields = entry(self.bars[0], "1-0")
        bar = parse_entry(fields)
        self.assertEqual(int(bar.ts_init), int(bar.ts_event))
        self.assertEqual(str(bar.close), str(self.bars[0].close))

    def test_garbage_entries_are_ignored(self) -> None:
        for fields in ({}, {"payload": "{"}, {"payload": json.dumps({"bar_type": "x"})}):
            self.assertIsNone(parse_entry(fields))

    def test_records_dedupes_and_survives_restart(self) -> None:
        redis = StreamRedis([entry(b, f"{i + 1}-0") for i, b in enumerate(self.bars[:10])])
        rec = self.recorder(redis)
        rec.discover()
        self.assertEqual(rec.poll(block_ms=0), 10)
        self.assertEqual(rec.flush(force=True), 10)
        self.assertEqual(self.count(), 10)

        # more bars arrive; a duplicate of an old one is replayed too
        redis.entries += [entry(b, f"{i + 100}-0") for i, b in enumerate(self.bars[8:14])]
        self.assertGreater(rec.poll(block_ms=0), 0)
        self.assertEqual(rec.flush(force=True), 4)  # 6 entries, 2 already recorded
        self.assertEqual(self.count(), 14)

        # a fresh recorder (restart) re-reads the whole stream and adds nothing
        again = self.recorder(redis)
        again.discover()
        again.poll(block_ms=0)
        self.assertEqual(again.flush(force=True), 0)
        self.assertEqual(self.count(), 14)

    def test_forged_entries_are_dropped(self) -> None:
        good = entry(self.bars[0], "1-0")
        wrong_stream = entry(self.bars[1], "2-0")
        payload = json.loads(wrong_stream[1]["payload"])
        payload["bar_type"] = (
            "ETHUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"  # not this stream's type
        )
        wrong_stream[1]["payload"] = json.dumps(payload)
        internal = entry(self.bars[2], "3-0")
        payload = json.loads(internal[1]["payload"])
        payload["bar_type"] = payload["bar_type"].replace("EXTERNAL", "INTERNAL")
        internal[1]["payload"] = json.dumps(payload)
        future = entry(self.bars[3], "4-0")
        payload = json.loads(future[1]["payload"])
        payload["ts_event"] = int(time.time_ns()) + 10**15
        future[1]["payload"] = json.dumps(payload)
        redis = StreamRedis([good, wrong_stream, internal, future])
        rec = self.recorder(redis)
        rec.discover()
        self.assertEqual(rec.poll(block_ms=0), 1)
        self.assertEqual(rec.dropped, 3)
        self.assertEqual(rec.flush(force=True), 1)
        self.assertEqual(self.count(), 1)

    def test_status_document(self) -> None:
        redis = StreamRedis([entry(b, f"{i + 1}-0") for i, b in enumerate(self.bars[:3])])
        rec = self.recorder(redis)
        rec.discover()
        rec.poll(block_ms=0)
        rec.flush(force=True)
        rec.publish_status()
        status = json.loads(redis.values[self.cfg.status_key])
        self.assertEqual(status["bars_written_total"], 3)
        self.assertEqual(status["bar_types"][BAR_TYPE]["written"], 3)
        self.assertTrue(status["bar_types"][BAR_TYPE]["last_bar"].endswith("Z"))
        self.assertLess(time.time() - status["ts"], 5)

    def test_flush_failure_keeps_the_buffer(self) -> None:
        redis = StreamRedis([entry(b, f"{i + 1}-0") for i, b in enumerate(self.bars[:3])])
        rec = Recorder(self.cfg, redis)  # no instrument injected and no network access needed:
        rec._instrument = lambda bar_type: (_ for _ in ()).throw(RuntimeError("offline"))  # type: ignore[method-assign]
        rec.discover()
        rec.poll(block_ms=0)
        self.assertEqual(rec.flush(force=True), 0)
        self.assertEqual(len(rec.buffers[BAR_TYPE]), 3)
        self.assertIn("offline", rec.last_error or "")


class TestRecorderWithoutSpace(unittest.TestCase):
    def test_too_little_space_is_not_repaired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = RecorderConfig({"CATALOG_DIR": str(Path(tmp) / "catalog")})
            bars = fixtures.make_bars(INSTRUMENT, 3)
            redis = StreamRedis([entry(b, f"{i + 1}-0") for i, b in enumerate(bars)])
            rec = Recorder(cfg, redis)
            rec.instruments[str(INSTRUMENT.id)] = INSTRUMENT
            rec.discover()
            rec.poll(block_ms=0)
            usage = namedtuple("Usage", "total used free")(10**12, 0, 1)
            with (
                mock.patch.object(catalog_ops.shutil, "disk_usage", return_value=usage),
                mock.patch.object(catalog_ops, "repair_series") as repair,
            ):
                self.assertEqual(rec.flush(force=True), 0)
            repair.assert_not_called()
            self.assertEqual(rec.last_error, f"{BAR_TYPE}: {catalog_ops.DISK_FULL}")
            self.assertEqual(rec.failing[BAR_TYPE]["error"], catalog_ops.DISK_FULL)
            self.assertEqual(len(rec.buffers[BAR_TYPE]), 3)


if __name__ == "__main__":
    unittest.main()
