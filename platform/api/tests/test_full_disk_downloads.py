"""
A download on a full disk: the job says how it ended, and free space is kept so that Flatten and Kill can write.
"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from typing import Any
from unittest import mock

from platform_api import catalog_ops, data_jobs, downloader
from platform_api.db import Database
from platform_worker import fixtures

Usage = namedtuple("Usage", "total used free")
SENTENCE = "the disk is full: free some space and start again; what was downloaded is kept"
BARS = "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"


class TestAnEndThatCannotBeWritten(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Database(Path(temp.name) / "platform.db")
        self.addCleanup(self.db.close)
        self.catalog = Path(temp.name) / "catalog"
        self.full = False
        real = self.db.execute

        def execute(sql: str, params: tuple[Any, ...] = ()) -> int:
            if self.full and sql.startswith("UPDATE data_jobs"):
                raise sqlite3.OperationalError("database or disk is full")
            return real(sql, params)

        self.db.execute = execute  # type: ignore[method-assign]

    def fail_on_a_full_disk(self) -> tuple[data_jobs.DataJobService, str]:
        async def run_download(*_: Any) -> dict[str, Any]:
            self.full = True
            raise sqlite3.OperationalError("database or disk is full")

        async def run() -> tuple[data_jobs.DataJobService, str]:
            service = data_jobs.DataJobService(self.db, self.catalog, "http://bybit")
            request = downloader.DownloadRequest(("BTCUSDT",), "LINEAR", "1-MINUTE", 0, 60_000)
            raw = {"symbols": ["BTCUSDT"], "product": "LINEAR", "interval": "1-MINUTE"}
            job_id = service.create(request, raw)["id"]
            await asyncio.gather(*service._tasks.values())
            return service, job_id

        with mock.patch.object(data_jobs, "run_download", run_download):
            return asyncio.run(run())

    def stored(self, job_id: str) -> str:
        return self.db.one("SELECT state FROM data_jobs WHERE id=?", (job_id,))["state"]

    def test_it_is_not_running_while_the_disk_stays_full(self) -> None:
        service, job_id = self.fail_on_a_full_disk()
        job = service.get(job_id)
        self.assertEqual((job["state"], job["message"]), ("failed", SENTENCE))
        self.assertEqual(service.list()[0]["state"], "failed")
        self.assertEqual(service.active_for(BARS), [])
        self.assertFalse(service.cancel(job_id))

    def test_it_is_written_at_the_next_look(self) -> None:
        looks = {
            "get": lambda service, job_id: service.get(job_id),
            "list": lambda service, _: service.list(),
            "active_for": lambda service, _: service.active_for(BARS),
        }
        for name, look in looks.items():
            with self.subTest(name):
                self.full = False
                service, job_id = self.fail_on_a_full_disk()
                self.assertEqual(self.stored(job_id), "running")
                self.full = False
                look(service, job_id)
                self.assertEqual(self.stored(job_id), "failed")

    def test_a_finished_download_stays_finished(self) -> None:
        results = {"BTCUSDT": {"bars_added": 3}}

        async def run_download(*_: Any) -> dict[str, Any]:
            self.full = True
            return results

        async def run() -> tuple[data_jobs.DataJobService, str]:
            service = data_jobs.DataJobService(self.db, self.catalog, "http://bybit")
            request = downloader.DownloadRequest(("BTCUSDT",), "LINEAR", "1-MINUTE", 0, 60_000)
            raw = {"symbols": ["BTCUSDT"], "product": "LINEAR", "interval": "1-MINUTE"}
            job_id = service.create(request, raw)["id"]
            await asyncio.gather(*service._tasks.values())
            return service, job_id

        with mock.patch.object(data_jobs, "run_download", run_download):
            service, job_id = asyncio.run(run())
        job = service.get(job_id)
        self.assertEqual((job["state"], job["results"]), ("completed", results))
        self.assertEqual(self.stored(job_id), "running")
        self.full = False
        service.list()
        self.assertEqual(self.stored(job_id), "completed")
        self.assertEqual(service.get(job_id)["results"], results)


class TestSpaceKeptFree(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.instrument = fixtures.make_instrument("BTCUSDT")
        self.bars = fixtures.make_bars(self.instrument, 3)

    def write(self, **disk: Any) -> dict[str, Any]:
        with mock.patch.object(catalog_ops.shutil, "disk_usage", **disk):
            return downloader.write_symbol(
                self.root, self.instrument, str(self.bars[0].bar_type), self.bars
            )

    def test_nothing_is_written_when_too_little_is_free(self) -> None:
        free = catalog_ops.FREE_SPACE_EXTRA - 1
        with self.assertRaises(catalog_ops.DiskFull) as caught:
            self.write(return_value=Usage(10**12, 0, free))
        self.assertEqual(str(caught.exception), SENTENCE)
        self.assertEqual(list(self.root.rglob("*.parquet")), [])

    def test_enough_and_unknown_free_space_write(self) -> None:
        free = catalog_ops.FREE_SPACE_EXTRA
        self.assertEqual(self.write(return_value=Usage(10**12, 0, free))["bars_added"], 3)
        self.assertEqual(self.write(side_effect=OSError("?"))["bars_added"], 0)
