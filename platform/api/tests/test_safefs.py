"""
The API never trusts files found in the shared jobs volume: symlinks, FIFOs, oversize and forged
content are rejected, and the cancel marker can never truncate another file.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from platform_api import safefs
from platform_api.backtests import BacktestRequest, BacktestService
from platform_api.db import Database


class TestSafeFs(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_reads_regular_files_only(self) -> None:
        good = self.dir / "good.json"
        good.write_text('{"a": 1}')
        self.assertEqual(safefs.read_json_nofollow(good), {"a": 1})
        link = self.dir / "link.json"
        link.symlink_to(good)
        with self.assertRaises(safefs.UnsafeFile):
            safefs.read_json_nofollow(link)
        fifo = self.dir / "fifo.json"
        os.mkfifo(fifo)
        with self.assertRaises(safefs.UnsafeFile):  # must not hang on a FIFO
            safefs.read_json_nofollow(fifo)
        with self.assertRaises(safefs.UnsafeFile):
            safefs.read_json_nofollow(self.dir)

    def test_size_cap(self) -> None:
        big = self.dir / "big.json"
        big.write_text(json.dumps({"x": "y" * 2000}))
        with self.assertRaises(safefs.UnsafeFile):
            safefs.read_json_nofollow(big, max_bytes=1000)

    def test_marker_never_follows_or_truncates(self) -> None:
        victim = self.dir / "victim.db"
        victim.write_text("precious")
        planted = self.dir / "cancel-id"
        planted.symlink_to(victim)
        safefs.create_marker_nofollow(planted)
        self.assertEqual(victim.read_text(), "precious")
        fresh = self.dir / "fresh"
        safefs.create_marker_nofollow(fresh)
        self.assertTrue(fresh.exists())
        safefs.create_marker_nofollow(fresh)  # idempotent


class TestBacktestServiceAgainstHostileJobsDir(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = Database(root / "db.sqlite")
        self.addCleanup(self.db.close)
        self.jobs = root / "jobs"
        self.svc = BacktestService(self.db, self.jobs, root / "data")
        req = BacktestRequest(
            source="custom", code="x", start="2026-01-01T00:00:00Z", end="2026-02-01T00:00:00Z"
        )
        self.job = self.svc.submit(
            req,
            code="x",
            code_sha256="0" * 64,
            instrument_id="BTCUSDT-LINEAR.BYBIT",
            interval="1-MINUTE",
            origin="custom",
            name="t",
            strategy_id=None,
            strategy_version=None,
        )
        (self.jobs / "inbox" / f"{self.job['id']}.json").unlink()  # claimed by the worker
        self.jid = self.job["id"]

    def test_symlinked_result_is_not_followed(self) -> None:
        secret = self.jobs.parent / "secret.json"
        secret.write_text(json.dumps({"status": "completed", "summary": {"net_pnl": 1e9}}))
        (self.jobs / "results" / f"{self.jid}.json").symlink_to(secret)
        job = self.svc.get(self.jid)
        self.assertNotEqual(job["state"], "completed")
        self.assertNotIn("summary", job and (job["summary"] or {}))

    def test_forged_status_values_are_sanitised(self) -> None:
        (self.jobs / "status" / f"{self.jid}.json").write_text(
            json.dumps({"state": "exploded", "phase": "p" * 500, "progress": 99})
        )
        job = self.svc.get(self.jid)
        self.assertEqual(job["state"], "queued")  # unknown state ignored
        self.assertLessEqual(len(job["phase"]), 40)
        self.assertLessEqual(job["progress"], 1.0)

    def test_result_with_unknown_status_is_not_trusted(self) -> None:
        (self.jobs / "results" / f"{self.jid}.json").write_text(json.dumps({"status": "who-knows"}))
        self.assertNotIn(self.svc.get(self.jid)["state"], ("completed", "failed"))

    def test_cancel_marker_does_not_follow_a_planted_symlink(self) -> None:
        victim = self.jobs.parent / "platform.db"
        victim.write_text("database")
        (self.jobs / "cancel" / self.jid).symlink_to(victim)
        self.assertTrue(self.svc.cancel(self.jid))
        self.assertEqual(victim.read_text(), "database")

    def test_stored_result_is_the_parsed_object(self) -> None:
        (self.jobs / "results" / f"{self.jid}.json").write_text(
            json.dumps({"status": "completed", "summary": {"net_pnl": 2.5}, "junk": {"a": [1]}})
        )
        self.assertEqual(self.svc.get(self.jid)["state"], "completed")
        stored = self.svc.store / f"{self.jid}.json"
        self.assertFalse(stored.is_symlink())
        self.assertEqual(json.loads(stored.read_text())["summary"]["net_pnl"], 2.5)


if __name__ == "__main__":
    unittest.main()
