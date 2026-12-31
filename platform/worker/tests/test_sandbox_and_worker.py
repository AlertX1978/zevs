"""
Sandbox (restricted builtins/imports), catalog round trip, and the job lifecycle of `worker.py`
(completion, timeout, cancellation, invalid jobs, worker restart recovery).
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

from platform_worker import fixtures, runner, sandbox, worker

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))

MINIMAL_OK = """
from decimal import Decimal
import math
from nautilus_trader.trading import Strategy

class S(Strategy):
    pass

def create_strategy(instrument_id, bar_type, options):
    return S()
"""


class TestSandbox(unittest.TestCase):
    def test_allowed_module_loads(self) -> None:
        module = sandbox.load_strategy_module(MINIMAL_OK)
        self.assertTrue(callable(module.create_strategy))

    def test_blocked_imports(self) -> None:
        for name in ("os", "subprocess", "socket", "sys", "pathlib", "json", "builtins", "ctypes"):
            with self.subTest(module=name), self.assertRaises(sandbox.ImportBlocked):
                sandbox.load_strategy_module(f"import {name}")
        with self.assertRaises(sandbox.ImportBlocked):
            sandbox.load_strategy_module("from os import path")

    def test_removed_builtins(self) -> None:
        for expr in ("open('/etc/passwd')", "eval('1')", "exec('1')", "compile('1','x','eval')"):
            with self.subTest(expr=expr), self.assertRaises(NameError):
                sandbox.load_strategy_module(f"x = {expr}")

    def test_runner_reports_blocked_import_as_job_error(self) -> None:
        job = {
            "job_id": "x",
            "code": "import os\n",
            "instrument_id": "BTCUSDT-LINEAR.BYBIT",
            "bar_type": "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
        }
        with self.assertRaises(runner.JobError):
            runner.execute(job, lambda p, f: None)

    def test_module_without_factory_is_rejected(self) -> None:
        job = {
            "job_id": "x",
            "code": "x = 1\n",
            "instrument_id": "BTCUSDT-LINEAR.BYBIT",
            "bar_type": "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
        }
        with self.assertRaises(runner.JobError):
            runner.execute(job, lambda p, f: None)


def make_catalog(path: str, count: int = 800) -> tuple[object, list]:
    from nautilus_trader.persistence import ParquetDataCatalog

    instrument = fixtures.make_instrument()
    bars = fixtures.make_bars(instrument, count)
    Path(path).mkdir(parents=True, exist_ok=True)
    catalog = ParquetDataCatalog(path)
    catalog.write_instruments([instrument])
    catalog.write_bars(bars)
    return instrument, bars


class TestCatalogRoundTrip(unittest.TestCase):
    def test_load_from_catalog_and_period_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            instrument, bars = make_catalog(tmp)
            loaded_inst, loaded = runner.load_from_catalog(
                tmp,
                str(instrument.id),
                str(bars[0].bar_type),
                None,
                None,
            )
            self.assertEqual(len(loaded), len(bars))
            self.assertEqual(str(loaded_inst.id), str(instrument.id))
            mid = int(bars[400].ts_event)
            _, part = runner.load_from_catalog(
                tmp,
                str(instrument.id),
                str(bars[0].bar_type),
                mid,
                None,
            )
            self.assertEqual(len(part), 400)
            with self.assertRaises(runner.JobError):
                runner.load_from_catalog(tmp, "ETHUSDT-LINEAR.BYBIT", "x", None, None)


class TestWorkerLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "jobs"
        self.catalog = Path(self.tmp.name) / "catalog"
        self.work = Path(self.tmp.name) / "work"
        worker.ensure_dirs(self.root)
        self.instrument, self.bars = make_catalog(str(self.catalog))
        self.addCleanup(self.tmp.cleanup)
        if os.geteuid() == 0:
            # with JOB_UID set the job child is uid 10002: it must be able to enter the temp dirs
            os.chmod(self.tmp.name, 0o755)
            for path in (self.catalog, *self.catalog.rglob("*")):
                os.chmod(path, 0o755 if path.is_dir() else 0o644)

    def submit(self, job_id: str, code: str, **extra: object) -> Path:
        job = {
            "job_id": job_id,
            "kind": "backtest",
            "code": code,
            "instrument_id": str(self.instrument.id),
            "bar_type": str(self.bars[0].bar_type),
            "starting_balance": 5000,
            "options": {},
            **extra,
        }
        path = self.root / "inbox" / f"{job_id}.json"
        path.write_text(json.dumps(job))
        return path

    def run_job(self, path: Path) -> str:
        return worker.process_job(path, self.root, self.catalog, self.work)

    def result(self, job_id: str) -> dict:
        return json.loads((self.root / "results" / f"{job_id}.json").read_text())

    def test_completed_job(self) -> None:
        code = (GOLDEN / "ema_cross.py").read_text()
        state = self.run_job(self.submit("job-complete-1", code))
        self.assertEqual(state, "completed")
        result = self.result("job-complete-1")
        self.assertEqual(result["status"], "completed")
        self.assertGreater(result["summary"]["orders"], 0)
        status = json.loads((self.root / "status" / "job-complete-1.json").read_text())
        self.assertEqual((status["state"], status["progress"]), ("completed", 1.0))
        self.assertTrue((self.root / "done" / "job-complete-1.json").exists())
        self.assertFalse((self.root / "inbox" / "job-complete-1.json").exists())
        self.assertFalse(self.work.joinpath("job-complete-1").exists())

    def test_user_error_is_reported(self) -> None:
        state = self.run_job(self.submit("job-badcode-1", "import os\n"))
        self.assertEqual(state, "failed")
        self.assertIn("not allowed", self.result("job-badcode-1")["error"])

    def test_timeout_kills_runaway_code(self) -> None:
        code = MINIMAL_OK.replace("return S()", "while True:\n        pass")
        old = worker.MIN_TIMEOUT_SECS
        worker.MIN_TIMEOUT_SECS = 2
        self.addCleanup(setattr, worker, "MIN_TIMEOUT_SECS", old)
        started = time.time()
        state = self.run_job(self.submit("job-timeout-1", code, timeout_secs=2))
        self.assertEqual(state, "timeout")
        self.assertLess(time.time() - started, 30)
        self.assertEqual(self.result("job-timeout-1")["status"], "timeout")

    def test_cancellation(self) -> None:
        code = MINIMAL_OK.replace("return S()", "while True:\n        pass")
        path = self.submit("job-cancel-1", code)

        def cancel() -> None:
            time.sleep(3)
            (self.root / "cancel" / "job-cancel-1").write_text("")

        threading.Thread(target=cancel, daemon=True).start()
        self.assertEqual(self.run_job(path), "cancelled")

    def test_invalid_job_file(self) -> None:
        path = self.root / "inbox" / "job-invalid-1.json"
        path.write_text("{not json")
        self.assertEqual(self.run_job(path), "failed")
        self.assertEqual(self.result("job-invalid-1")["status"], "failed")

    def test_job_id_must_match_file_name(self) -> None:
        path = self.submit("job-mismatch-1", MINIMAL_OK)
        data = json.loads(path.read_text())
        data["job_id"] = "someone-elses-job"
        path.write_text(json.dumps(data))
        self.assertEqual(self.run_job(path), "failed")

    def test_unsafe_job_ids_are_rejected(self) -> None:
        path = self.root / "inbox" / "..evil.json"
        path.write_text("{}")
        self.assertEqual(worker.process_job(path, self.root, self.catalog, self.work), "rejected")

    def test_child_environment_has_no_secrets(self) -> None:
        os.environ["BYBIT_API_KEY"] = "must-not-leak"
        self.addCleanup(os.environ.pop, "BYBIT_API_KEY", None)
        env = worker._child_env(Path("/tmp/x"))
        self.assertNotIn("BYBIT_API_KEY", env)
        self.assertFalse(any("KEY" in k or "SECRET" in k or "TOKEN" in k for k in env))

    # ---- a result must not fill the disk (Flatten and Kill need room to write) -----------------
    BIG = "x" * (6 * 1024 * 1024)
    FULL = "the disk is full: free some space and run the backtest again"

    def run_big(self, job_id: str) -> str:
        path = self.submit(job_id, MINIMAL_OK, code_origin="compiled")
        result = {"status": "completed", "summary": {}, "pad": self.BIG}
        with (
            mock.patch.object(worker, "_read_child_result", lambda _: result),
            mock.patch.object(worker, "_read_child_trace", lambda _: {"pad": self.BIG}),
        ):
            return self.run_job(path)

    def files(self) -> list[str]:
        return sorted(p.name for p in (self.root / "results").iterdir())

    def test_a_big_result_is_not_written_when_too_little_is_free(self) -> None:
        usage = namedtuple("Usage", "total used free")(10**12, 0, 20 * 1024**2)
        with mock.patch.object(worker.shutil, "disk_usage", return_value=usage):
            state = self.run_big("job-nospace-1")
        self.assertEqual(state, "failed")
        self.assertEqual(self.files(), ["job-nospace-1.json"])
        self.assertEqual(self.result("job-nospace-1"), {"status": "failed", "error": self.FULL})

    def half_write(
        self, part: str
    ):  # the disk fills while the file whose name has `part` is written
        real = Path.write_text

        def write_text(path: Path, text: str, *args: object, **kw: object) -> int:
            if part in path.name and len(text) > len(self.BIG):
                real(path, text[: len(text) // 2])
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(path, text, *args, **kw)

        return mock.patch.object(Path, "write_text", write_text)

    def test_a_write_that_fails_half_way_leaves_no_file(self) -> None:
        with self.half_write("job-half-1.json.tmp"):
            state = self.run_big("job-half-1")
        self.assertEqual(state, "failed")
        self.assertEqual(self.files(), ["job-half-1.json"])
        self.assertEqual(self.result("job-half-1")["error"], self.FULL)

    def test_a_trace_that_cannot_be_written_does_not_cost_the_result(self) -> None:
        with self.half_write("trace.json.tmp"):
            state = self.run_big("job-notrace-1")
        self.assertEqual(state, "completed")
        self.assertEqual(self.files(), ["job-notrace-1.json"])

    # ---- a hostile child cannot make the worker publish forged or dangerous data ---------------
    def run_evil(self, mode: str, job_id: str) -> tuple[str, dict]:
        old = worker.RUNNER_MODULE
        worker.RUNNER_MODULE = "platform_worker.tests.evil_runner"
        self.addCleanup(setattr, worker, "RUNNER_MODULE", old)
        state = self.run_job(self.submit(job_id, MINIMAL_OK, evil=mode))
        return state, self.result(job_id)

    def test_symlinked_result_is_rejected(self) -> None:
        state, result = self.run_evil("symlink_result", "job-evil-symlink")
        self.assertEqual(state, "failed")
        self.assertNotIn("root:", json.dumps(result))  # /etc/passwd content never published

    def test_fifo_result_does_not_hang_the_worker(self) -> None:
        import time as _time

        t0 = _time.time()
        state, _ = self.run_evil("fifo_result", "job-evil-fifo-1")
        self.assertEqual(state, "failed")
        self.assertLess(_time.time() - t0, 20)

    def test_child_cannot_forge_terminal_states_or_garbage(self) -> None:
        self.assertEqual(self.run_evil("forged_state", "job-evil-state-1")[0], "failed")
        self.assertEqual(self.run_evil("garbage_result", "job-evil-garbage")[0], "failed")
        self.assertEqual(self.run_evil("exit_without_result", "job-evil-exit-1")[0], "failed")

    def test_oversize_result_is_rejected(self) -> None:
        old = worker.MAX_RESULT_BYTES
        worker.MAX_RESULT_BYTES = 1024 * 1024
        self.addCleanup(setattr, worker, "MAX_RESULT_BYTES", old)
        state, result = self.run_evil("oversize_result", "job-evil-big-1")
        self.assertEqual(state, "failed")
        self.assertNotIn("pad", result)

    def test_only_phase_and_progress_are_taken_from_the_child_status(self) -> None:
        state, _ = self.run_evil("forged_status", "job-evil-status")
        status = json.loads((self.root / "status" / "job-evil-status.json").read_text())
        self.assertEqual(status["job_id"], "job-evil-status")
        self.assertEqual(status["state"], state)
        self.assertEqual(status["phase"], "finished")

    def test_relay_copies_only_phase_and_progress(self) -> None:
        work = Path(self.tmp.name) / "relay"
        work.mkdir()
        (work / "status.json").write_text(
            json.dumps(
                {"state": "completed", "phase": "p" * 100, "progress": 7, "job_id": "x", "evil": 1}
            )
        )
        worker.set_status(self.root, "job-relay-0001", state="running")
        worker._relay_child_status(self.root, "job-relay-0001", work)
        status = json.loads((self.root / "status" / "job-relay-0001.json").read_text())
        self.assertEqual(status["state"], "running")
        self.assertEqual(status["progress"], 1.0)
        self.assertEqual(len(status["phase"]), 40)
        self.assertNotIn("evil", status)
        self.assertEqual(status["job_id"], "job-relay-0001")

    def test_planted_status_symlink_is_ignored_and_work_dir_is_cleaned(self) -> None:
        state, _ = self.run_evil("plant_symlink_status", "job-evil-plant-1")
        self.assertEqual(state, "completed")
        self.assertFalse((self.work / "job-evil-plant-1").exists())

    def test_job_file_symlink_in_inbox_is_not_followed(self) -> None:
        secret = Path(self.tmp.name) / "secret.json"
        secret.write_text(
            json.dumps({"kind": "backtest", "job_id": "job-linked-0001", "code": "x"})
        )
        link = self.root / "inbox" / "job-linked-0001.json"
        link.symlink_to(secret)
        self.assertEqual(self.run_job(link), "failed")
        self.assertIn("invalid job", self.result("job-linked-0001")["error"])

    def test_recover_fails_orphaned_running_jobs(self) -> None:
        (self.root / "running" / "job-orphan-1.json").write_text("{}")
        worker.recover(self.root)
        self.assertEqual(self.result("job-orphan-1")["status"], "failed")


@unittest.skipUnless(os.geteuid() == 0, "needs root + SETUID/SETGID/CHOWN/KILL capabilities")
class TestPrivilegeSeparation(unittest.TestCase):
    """
    Run with:  docker run --rm --user 0:0 --cap-drop ALL --cap-add SETUID --cap-add SETGID
               --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add KILL <image> python -m unittest ...
    """

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = Path(self.tmp) / "jobs"
        self.work_root = Path(self.tmp) / "work"
        self.catalog = Path(self.tmp) / "catalog"
        worker.ensure_dirs(self.root)
        os.chmod(self.tmp, 0o755)
        os.chown(self.tmp, 10001, 10001)
        os.chmod(self.root, 0o750)
        self.instrument, self.bars = make_catalog(str(self.catalog))
        for path in (self.catalog, *self.catalog.rglob("*")):
            os.chmod(path, 0o755 if path.is_dir() else 0o644)
        old = (worker.WORKER_UID, worker.JOB_UID, worker.JOB_GID, worker.RUNNER_MODULE)
        worker.WORKER_UID, worker.JOB_UID, worker.JOB_GID = 10001, 10002, 10002
        self.addCleanup(lambda: setattr(worker, "WORKER_UID", old[0]))
        self.addCleanup(lambda: setattr(worker, "JOB_UID", old[1]))
        self.addCleanup(lambda: setattr(worker, "JOB_GID", old[2]))
        self.addCleanup(lambda: setattr(worker, "RUNNER_MODULE", old[3]))
        os.chown(self.root, 10001, 10001)
        for sub in worker.SUBDIRS:
            os.chown(self.root / sub, 10001, 10001)
        worker.drop_worker_privileges()
        self.addCleanup(os.seteuid, 0)  # runs first (LIFO): tests continue as root afterwards

    def run_with(self, module: str, job_id: str, **extra: object) -> tuple[str, dict]:
        worker.RUNNER_MODULE = module
        job = {
            "job_id": job_id,
            "kind": "backtest",
            "code": MINIMAL_OK,
            "instrument_id": str(self.instrument.id),
            "bar_type": str(self.bars[0].bar_type),
            "jobs_root": str(self.root),
            **extra,
        }
        path = self.root / "inbox" / f"{job_id}.json"
        path.write_text(json.dumps(job))
        state = worker.process_job(path, self.root, self.catalog, self.work_root)
        return state, json.loads((self.root / "results" / f"{job_id}.json").read_text())

    def test_job_child_runs_as_the_job_user_and_cannot_touch_the_jobs_volume(self) -> None:
        state, result = self.run_with("platform_worker.tests.identity_runner", "job-priv-0001")
        self.assertEqual(state, "completed", result)
        facts = result["summary"]["facts"]
        self.assertEqual((facts["uid"], facts["euid"], facts["gid"]), (10002, 10002, 10002))
        self.assertEqual(facts["groups"], [])
        self.assertFalse(facts["can_write_jobs"])
        self.assertFalse(facts["can_list_jobs"])
        self.assertFalse(facts["can_write_catalog"])
        self.assertTrue(facts["can_write_own_work"])
        self.assertEqual(facts["caps_eff"], "0000000000000000")
        self.assertFalse((self.work_root / "job-priv-0001").exists())

    def test_processes_that_escape_the_process_group_are_killed(self) -> None:
        import time as _time

        state, _ = self.run_with(
            "platform_worker.tests.evil_runner", "job-escape-001", evil="escape"
        )
        self.assertEqual(state, "completed")
        _time.sleep(0.5)
        survivors = []
        for status in Path("/proc").glob("[0-9]*/status"):
            try:
                text = status.read_text()
            except OSError:
                continue
            fields = dict(line.split(":", 1) for line in text.splitlines() if ":" in line)
            zombie = fields.get("State", "").strip().startswith("Z")  # killed, not yet reaped
            if fields.get("Uid", "").split()[:1] == ["10002"] and not zombie:
                survivors.append(status.parent.name)
        self.assertEqual(survivors, [])

    def test_worker_effective_uid_is_unprivileged_between_steps(self) -> None:
        self.assertEqual(os.geteuid(), 10001)
        with worker.privileged():
            self.assertEqual(os.geteuid(), 0)
        self.assertEqual(os.geteuid(), 10001)


if __name__ == "__main__":
    unittest.main()
