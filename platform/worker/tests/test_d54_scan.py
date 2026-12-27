"""
Patch D54: the worker's scan of the inbox.

A job that is withdrawn (cancelled) while the worker lists the inbox must never end the worker: the file is
skipped, the other jobs keep their order (oldest first), and a directory that cannot be read for a moment is
looked at again on the next round.
"""

from __future__ import annotations

import contextlib
import io
import os
import pathlib
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from platform_worker import worker


class Stop(Exception):
    """Ends the endless loop of `worker.main` from inside the test."""


class Halt(BaseException):
    """Ends the loop from inside `process_job`, past `main`'s `except Exception`."""


class MainLoopCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = Path(self.tmp) / "jobs"
        for name in ("inbox", "running", "results", "status", "done", "cancel"):
            (self.root / name).mkdir(parents=True)
        self.processed: list[str] = []
        self.sleeps = 0
        self.max_sleeps = 2

    def add(self, job_id: str, age: int) -> Path:
        path = self.root / "inbox" / f"{job_id}.json"
        path.write_text("{}")
        os.utime(path, (1_000_000 - age, 1_000_000 - age))
        return path

    def fake_process(self, job_file: Path, *_a: Any, **_k: Any) -> str:
        self.processed.append(job_file.stem)
        job_file.unlink(missing_ok=True)
        return "completed"

    def run_main(self, process: Any = None) -> str:
        def sleep(_secs: float) -> None:
            self.sleeps += 1
            if self.sleeps >= self.max_sleeps:
                raise Stop

        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(worker, "JOBS_DIR", self.root))
            stack.enter_context(mock.patch.object(worker, "drop_worker_privileges"))
            stack.enter_context(mock.patch.object(worker, "ensure_dirs"))
            stack.enter_context(mock.patch.object(worker, "recover"))
            stack.enter_context(mock.patch.object(worker, "heartbeat"))
            stack.enter_context(mock.patch.object(worker, "prune"))
            stack.enter_context(
                mock.patch.object(worker, "process_job", process or self.fake_process)
            )
            stack.enter_context(mock.patch.object(worker.time, "sleep", sleep))
            stack.enter_context(contextlib.redirect_stdout(out))
            with self.assertRaises((Stop, Halt)):
                worker.main()
        return out.getvalue()


class TestInboxScan(MainLoopCase):
    def test_jobs_run_oldest_first(self) -> None:
        self.add("job-middle-0001", 50)
        self.add("job-newest-0001", 10)
        self.add("job-oldest-0001", 90)
        self.run_main()
        self.assertEqual(self.processed, ["job-oldest-0001", "job-middle-0001", "job-newest-0001"])

    def test_a_file_removed_between_the_listing_and_the_stat_is_skipped(self) -> None:
        doomed = self.add("job-doomed-0001", 90)  # the oldest: would have been first
        self.add("job-second-0001", 50)
        self.add("job-third-0001", 10)
        real_stat = pathlib.Path.stat

        def stat(path: Path, *args: Any, **kwargs: Any) -> Any:
            if path == doomed:
                doomed.unlink()  # cancelled right after the listing
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(pathlib.Path, "stat", stat):
            self.run_main()
        self.assertEqual(self.processed, ["job-second-0001", "job-third-0001"])

    def test_every_file_removed_during_the_scan_leaves_the_worker_running(self) -> None:
        paths = [self.add(f"job-gone-000{i}", i) for i in range(3)]
        real_stat = pathlib.Path.stat

        def stat(path: Path, *args: Any, **kwargs: Any) -> Any:
            if path in paths:
                path.unlink(missing_ok=True)
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(pathlib.Path, "stat", stat):
            self.run_main()
        self.assertEqual(self.processed, [])
        self.assertEqual(self.sleeps, 2)  # it went on to wait, twice

    def test_a_file_removed_between_the_sort_and_the_claim_is_skipped(self) -> None:
        doomed = self.add("job-doomed-0002", 90)
        self.add("job-after-00001", 10)
        real_process = worker.process_job
        seen: list[str] = []

        def process(job_file: Path, *_a: Any, **_k: Any) -> str:
            if job_file == doomed:
                doomed.unlink()  # withdrawn after the listing, before the claim
                seen.append(real_process(job_file, self.root, self.root, self.root))
                return seen[-1]
            return self.fake_process(job_file)

        out = self.run_main(process)
        self.assertEqual(seen, [worker.WITHDRAWN])
        self.assertEqual(self.processed, ["job-after-00001"])
        self.assertNotIn("worker error", out)
        self.assertNotIn("withdrawn", out)  # a withdrawal is silent: no new line in the log
        self.assertNotIn("job-doomed-0002", out)
        self.assertFalse((self.root / "status" / "job-doomed-0002.json").exists())

    def test_a_missing_running_folder_is_not_a_withdrawal(self) -> None:
        # os.replace raises FileNotFoundError for a missing destination folder too: the file is still
        # there, so this must stay loud (the old "worker error" line), never a silent busy loop
        self.add("job-stuck-0001", 10)
        shutil.rmtree(self.root / "running")
        real_process = worker.process_job
        results: list[Any] = []
        calls = {"n": 0}

        def process(job_file: Path, *_a: Any, **_k: Any) -> str:
            calls["n"] += 1
            if calls["n"] > 3:
                raise Halt
            try:
                results.append(real_process(job_file, self.root, self.root, self.root))
            except FileNotFoundError as exc:
                results.append(exc)
                raise
            return str(results[-1])

        out = self.run_main(process)
        self.assertNotIn(worker.WITHDRAWN, results)
        self.assertTrue(all(isinstance(r, FileNotFoundError) for r in results), results)
        self.assertEqual(out.count("worker error FileNotFoundError"), 3)
        self.assertTrue((self.root / "inbox" / "job-stuck-0001.json").exists())

    def test_an_inbox_that_cannot_be_read_for_a_moment_is_read_again(self) -> None:
        self.add("job-wait-00001", 10)
        self.max_sleeps = 4
        real_glob = pathlib.Path.glob
        calls = {"n": 0}

        def glob(path: Path, pattern: str, *args: Any, **kwargs: Any) -> Any:
            if path == self.root / "inbox":
                calls["n"] += 1
                if calls["n"] == 1:
                    raise PermissionError("busy")
                if calls["n"] == 2:
                    raise FileNotFoundError("being replaced")
            return real_glob(path, pattern, *args, **kwargs)

        with mock.patch.object(pathlib.Path, "glob", glob):
            self.run_main()
        self.assertEqual(self.processed, ["job-wait-00001"])
        self.assertGreaterEqual(calls["n"], 3)

    def test_a_listing_that_fails_half_way_is_read_again(self) -> None:
        self.add("job-half-00001", 10)
        self.max_sleeps = 3
        real_glob = pathlib.Path.glob
        first = {"done": False}

        def glob(path: Path, pattern: str, *args: Any, **kwargs: Any) -> Any:
            if path == self.root / "inbox" and not first["done"]:
                first["done"] = True

                def broken() -> Any:
                    raise OSError("listing failed")
                    yield  # pragma: no cover

                return broken()
            return real_glob(path, pattern, *args, **kwargs)

        with mock.patch.object(pathlib.Path, "glob", glob):
            self.run_main()
        self.assertEqual(self.processed, ["job-half-00001"])


class TestOtherScans(MainLoopCase):
    def test_recover_and_prune_survive_an_unreadable_directory(self) -> None:
        def glob(path: Path, pattern: str, *args: Any, **kwargs: Any) -> Any:
            raise PermissionError("no")

        with mock.patch.object(pathlib.Path, "glob", glob):
            worker.recover(self.root)
            worker.prune(self.root)

    def test_recover_still_fails_orphans(self) -> None:
        (self.root / "running" / "job-orphan-0001.json").write_text("{}")
        worker.recover(self.root)
        self.assertTrue((self.root / "results" / "job-orphan-0001.json").exists())


if __name__ == "__main__":
    unittest.main()
