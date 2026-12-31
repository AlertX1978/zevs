"""
Backtest sandbox job poller.

Runs inside the `backtester` container (no network, no secrets, read-only root). It polls the
shared jobs volume, runs every job in a child process with a wall-clock timeout and resource
limits, and publishes results atomically:

    /jobs/inbox/<id>.json      submitted by platform-api (atomic rename)
    /jobs/running/<id>.json    claimed by this worker
    /jobs/status/<id>.json     {state, phase, progress, ...}
    /jobs/results/<id>.json    final result (status completed|failed|timeout|cancelled)
    /jobs/results/<id>.trace.json  block trace of a completed run (Patch 2.9; optional, validated)
    /jobs/cancel/<id>          created by platform-api to request cancellation
    /jobs/done/<id>.json       the processed job file

The catalog is mounted read-only at /catalog.

Privilege separation (production: container user 0:0 with only SETUID, SETGID, CHOWN,
DAC_OVERRIDE and KILL; no network; read-only root)
-------------------------------------------------------------------------------------------------
* The worker itself runs with effective uid `WORKER_UID` (10001, the owner of /jobs) and only
  switches back to root for the few steps that need it (create the job's work dir group, spawn the
  child, kill leftovers, clean up).
* The job child runs as `JOB_UID`/`JOB_GID` (10002), which cannot write or even read /jobs. It gets
  a private work directory on the tmpfs (`/tmp/jobs/<id>`), containing the job copy, its status
  file, result file and log. The worker validates what the child wrote there (no symlinks/FIFOs,
  size cap, shape) and publishes it into /jobs itself. A compromised strategy therefore cannot
  forge other jobs' results, edit queued jobs, plant files the API follows, or fill the shared
  volume (its writes are bounded by the 1 GB tmpfs).
* After every job all processes of the job uid are SIGKILLed (a grandchild that called setsid()
  escapes the process-group kill).
Without `JOB_UID` (unit tests, development) the child simply runs as the current user.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import memory_guard, realistic, safeio

JOBS_DIR = Path(os.environ.get("JOBS_DIR", "/jobs"))
CATALOG_DIR = Path(os.environ.get("CATALOG_DIR", "/catalog"))
WORK_DIR = Path(os.environ.get("WORK_DIR", "/tmp/jobs"))  # noqa: S108 - tmpfs inside the sandbox
DEFAULT_TIMEOUT_SECS = int(os.environ.get("JOB_TIMEOUT_SECS", "900"))
MAX_TIMEOUT_SECS = int(os.environ.get("JOB_MAX_TIMEOUT_SECS", "3600"))
MIN_TIMEOUT_SECS = 10
MEMORY_LIMIT_MB = int(os.environ.get("JOB_MEMORY_MB", "3800"))
MAX_JOB_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 128 * 1024 * 1024  # RLIMIT_FSIZE per file written by the child
MAX_RESULT_BYTES = 32 * 1024 * 1024  # what the worker is willing to read back and republish
RESULT_RETENTION_SECS = int(os.environ.get("RESULT_RETENTION_SECS", str(14 * 86400)))
# stays free for Flatten and Kill (as FREE_SPACE_EXTRA of the API)
KEEP_FREE = 50 * 1024**2
DISK_FULL = "the disk is full: free some space and run the backtest again"
POLL_SECS = 1.0
JOB_POLL_SECS = 0.05  # how often a running job is looked at (memory, cancel, time)
JOB_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
# Patch D54: what process_job returns for a file that vanished before it was claimed
WITHDRAWN = "withdrawn"
LOG_TAIL_BYTES = 4000
RUNNER_MODULE = os.environ.get("RUNNER_MODULE", "platform_worker.runner")
CHILD_RESULT_STATES = ("completed", "failed")

WORKER_UID = int(os.environ["WORKER_UID"]) if os.environ.get("WORKER_UID") else None
JOB_UID = int(os.environ["JOB_UID"]) if os.environ.get("JOB_UID") else None
JOB_GID = int(os.environ.get("JOB_GID") or (JOB_UID if JOB_UID is not None else 0))

SUBDIRS = ("inbox", "running", "status", "results", "cancel", "done")


def ensure_dirs(root: Path = JOBS_DIR) -> None:
    for name in SUBDIRS:
        (root / name).mkdir(parents=True, exist_ok=True)


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, separators=(",", ":"))
    if len(text) > 64 * 1024 and shutil.disk_usage(path.parent).free < len(text) + KEEP_FREE:
        raise OSError(errno.ENOSPC, "too little free space")
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)  # half a file must not take the last free space
        raise


# ---- privilege handling -------------------------------------------------------------------------
def drop_worker_privileges() -> None:
    """
    Keep root only as the SAVED uid: effective uid becomes WORKER_UID (owner of the jobs volume).
    """
    if WORKER_UID is not None and os.geteuid() == 0:
        os.setresgid(-1, WORKER_UID, 0)
        os.setresuid(-1, WORKER_UID, 0)


@contextlib.contextmanager
def privileged() -> Iterator[None]:
    """
    Temporarily regain root (effective uid 0) for the few steps that need capabilities.
    """
    if WORKER_UID is None or os.geteuid() == 0:
        yield
        return
    os.seteuid(0)
    try:
        yield
    finally:
        os.setresuid(-1, WORKER_UID, -1)


def _become_job_user() -> None:  # pragma: no cover - needs root; exercised in the live container
    """
    In a forked child: shed every privilege and become the job user for good.
    """
    if JOB_UID is None:
        return
    if os.geteuid() != 0:
        os.seteuid(0)
    os.setgroups([])
    os.setgid(JOB_GID)
    os.setuid(JOB_UID)


_KILL_ALL_CODE = "\n".join(
    [
        "import contextlib, os, signal",
        "with contextlib.suppress(OSError):",
        "    os.kill(-1, signal.SIGKILL)",
    ]
)


def kill_job_user_processes() -> None:
    """
    SIGKILL every process owned by the job user (escaped grandchildren included).
    """
    if JOB_UID is None:
        return
    with privileged():
        subprocess.run(
            [sys.executable, "-c", _KILL_ALL_CODE],
            check=False,
            env={"PATH": "/usr/local/bin:/usr/bin:/bin"},
            preexec_fn=_become_job_user,  # noqa: PLW1509 - must drop privileges before exec
            timeout=15,
        )


_last_beat = 0.0


def heartbeat(root: Path = JOBS_DIR, force: bool = False) -> None:
    """
    Publish a liveness timestamp (read by the API health check), at most every 5 seconds.
    """
    global _last_beat
    now = time.time()
    if force or now - _last_beat >= 5:
        _last_beat = now
        try:
            # D64: what this backtester can do (the API refuses a Realistic job to one that lacks it)
            write_json_atomic(
                root / "status" / "_worker.json", {"ts": now, "features": list(realistic.FEATURES)}
            )
        except OSError:
            pass


def set_status(root: Path, job_id: str, **fields: Any) -> None:
    path = root / "status" / f"{job_id}.json"
    current: dict[str, Any] = {}
    try:
        loaded = json.loads(path.read_text())
        current = loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        pass
    current.update(fields)
    current["job_id"] = job_id
    current["updated_at"] = time.time()
    write_json_atomic(path, current)


def _child_setup(timeout: int) -> None:  # pragma: no cover - runs in the forked child
    mem = MEMORY_LIMIT_MB * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
    resource.setrlimit(resource.RLIMIT_CPU, (timeout * 2, timeout * 2))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE_BYTES, MAX_FILE_BYTES))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 1024))
    os.setsid()
    _become_job_user()
    os.umask(0o022)


def _child_env(work: Path) -> dict[str, str]:
    # Explicit minimal environment: nothing from the worker's own environment leaks through.
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "PYTHONPATH": "/srv",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "HOME": str(work),
        "TMPDIR": str(work),
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        # Patch D46: the engine's allocator reserves address space in steps of 1 GB; a job's limit is on
        # address space, so the steps are made small (what the job really uses is unchanged)
        **memory_guard.child_environment(),
    }


def _tail(path: Path) -> str:
    try:
        data = safeio.read_bytes_nofollow(path, 256 * 1024 * 1024)[-LOG_TAIL_BYTES:]
    except (OSError, safeio.UnsafeFile):
        return ""
    return data.decode(errors="replace")


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    with privileged():
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover
        pass


def _relay_child_status(root: Path, job_id: str, work: Path) -> None:
    """
    Copy ONLY `phase` and `progress` from the child's status file into the published status.
    """
    try:
        data = safeio.read_json_nofollow(work / "status.json", 64 * 1024)
    except (OSError, ValueError, safeio.UnsafeFile):
        return
    if not isinstance(data, dict):
        return
    fields: dict[str, Any] = {}
    if isinstance(data.get("phase"), str):
        fields["phase"] = data["phase"][:40]
    prog = data.get("progress")
    if isinstance(prog, (int, float)) and not isinstance(prog, bool):
        fields["progress"] = min(1.0, max(0.0, float(prog)))
    if fields:
        set_status(root, job_id, **fields)


def _read_child_result(work: Path) -> dict[str, Any] | None:
    """
    Read and validate the child's result file; None if it is missing or untrustworthy.
    """
    try:
        data = safeio.read_json_nofollow(work / "result.json", MAX_RESULT_BYTES)
    except (OSError, ValueError, safeio.UnsafeFile):
        return None
    if not isinstance(data, dict) or data.get("status") not in CHILD_RESULT_STATES:
        return None
    return data


def _child_phase(work: Path) -> str:
    """
    What the job was doing, from the child's own status file ("running" when it cannot be read).
    """
    try:
        data = safeio.read_json_nofollow(work / "status.json", 64 * 1024)
        if isinstance(data, dict) and isinstance(data.get("phase"), str):
            return data["phase"][:40]
    except (OSError, ValueError, safeio.UnsafeFile):
        pass
    return "running"


# what the child's log says when the engine (Rust) or Python ran out of memory: the process aborts (exit -6) or
# is killed (-9, -11) and writes no result
OUT_OF_MEMORY_MARKS = ("memory allocation of", "MemoryError", "PyObject pointer is null")


def _no_result_document(work: Path, returncode: int | None) -> dict[str, Any]:
    """
    The result of a job whose child ended without a valid result. Patch D46: a child that ran out of memory
    (the engine aborts with exit -6 or the kernel kills it) and a result that is too large to publish are job
    errors that say what to do; any other case keeps the plain message with the log tail.
    """
    tail = _tail(work / "child.log")
    try:
        size = (work / "result.json").stat().st_size
    except OSError:
        size = 0
    if size > MAX_RESULT_BYTES:
        return {
            "status": "failed",
            "kind": "job",
            "error": f"too many trades: the result of this backtest is {size // (1024 * 1024)} MB, more "
            f"than the {MAX_RESULT_BYTES // (1024 * 1024)} MB this backtester publishes. {memory_guard.REMEDY}",
        }
    if returncode not in (0, None) and any(mark in tail for mark in OUT_OF_MEMORY_MARKS):
        return {
            "status": "failed",
            "kind": "job",
            "error": memory_guard.out_of_memory_message(_child_phase(work)),
            "log_tail": tail,
        }
    hint = " (killed: out of memory or a resource limit)" if returncode in (-9, -11) else ""
    return {
        "status": "failed",
        "error": f"backtest process exited with code {returncode} without a valid result{hint}",
        "log_tail": tail,
    }


def _read_child_trace(work: Path) -> dict[str, Any] | None:
    """
    Patch 2.9: the block trace the child wrote next to its result (None if missing / untrustworthy).
    """
    try:
        data = safeio.read_json_nofollow(work / "trace.json", MAX_RESULT_BYTES)
    except (OSError, ValueError, safeio.UnsafeFile):
        return None
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not isinstance(data.get("snapshots"), list)
        or not isinstance(data.get("columns"), list)
    ):
        return None
    return data


def _prepare_work_dir(work: Path, running: Path) -> None:
    """
    Private work dir: owned by the worker, group = job group, mode 0770, plus the job copy.
    """
    work.parent.mkdir(parents=True, exist_ok=True)
    work.mkdir(mode=0o770, exist_ok=True)
    if JOB_UID is not None:
        with privileged():
            os.chown(work, -1, JOB_GID)
    os.chmod(work, 0o770)
    job_copy = work / "job.json"
    job_copy.write_bytes(safeio.read_bytes_nofollow(running, MAX_JOB_BYTES))
    os.chmod(job_copy, 0o644)


def _remove_work_dir(work: Path) -> None:
    def onerror(func: Any, path: str, _exc: Any) -> None:  # pragma: no cover
        with contextlib.suppress(OSError):
            os.chmod(path, stat.S_IRWXU)
            func(path)

    if not work.exists():
        return
    with privileged():
        shutil.rmtree(work, onerror=onerror)


def process_job(
    job_file: Path,
    root: Path = JOBS_DIR,
    catalog: Path = CATALOG_DIR,
    work_root: Path = WORK_DIR,
) -> str:
    """
    Run one job file from `inbox`; returns the final state string.
    """
    job_id = job_file.stem
    result_path = root / "results" / f"{job_id}.json"
    trace_path = root / "results" / f"{job_id}.trace.json"
    if not JOB_ID_RE.fullmatch(job_id):
        job_file.unlink(missing_ok=True)
        return "rejected"
    running = root / "running" / job_file.name
    try:
        os.replace(job_file, running)
    except FileNotFoundError:
        # Patch D54: withdrawn between the listing and the claim. A missing `running/` folder raises the
        # same error while the file is still there: that one goes on to `main`, which reports it.
        if job_file.exists():
            raise
        return WITHDRAWN
    started = time.time()
    set_status(root, job_id, state="running", phase="starting", progress=0.0, started_at=started)

    try:
        raw = safeio.read_bytes_nofollow(running, MAX_JOB_BYTES)
        job = json.loads(raw)
        if (
            not isinstance(job, dict)
            or job.get("kind") != "backtest"
            or job.get("job_id") != job_id
        ):
            raise ValueError("job file is not a valid backtest job")
        timeout = max(
            MIN_TIMEOUT_SECS,
            min(int(job.get("timeout_secs", DEFAULT_TIMEOUT_SECS)), MAX_TIMEOUT_SECS),
        )
    except (OSError, ValueError, TypeError, safeio.UnsafeFile) as exc:
        write_json_atomic(result_path, {"status": "failed", "error": f"invalid job: {exc}"})
        set_status(root, job_id, state="failed", phase="invalid", progress=1.0)
        shutil.move(str(running), str(root / "done" / running.name))
        return "failed"

    work = work_root / job_id
    final_state = "failed"
    reason = None
    memory_used = 0
    returncode: int | None = None
    try:
        _prepare_work_dir(work, running)
        log_path = work / "child.log"
        with log_path.open("wb") as log:
            with privileged():  # fork + setuid(JOB_UID) happens in the child (preexec_fn)
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        RUNNER_MODULE,
                        str(work / "job.json"),
                        str(work / "result.json"),
                        str(work / "status.json"),
                        str(catalog),
                    ],
                    cwd="/srv" if Path("/srv").exists() else None,
                    env=_child_env(work),
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    preexec_fn=lambda: _child_setup(timeout),  # noqa: PLW1509 - rlimits + setuid
                )
            last_relay = 0.0
            memory_ceiling = memory_guard.ceiling_mb(MEMORY_LIMIT_MB)
            while proc.poll() is None:
                heartbeat(root)
                now = time.time()
                if now - started > timeout:
                    reason = "timeout"
                elif (root / "cancel" / job_id).exists():
                    reason = "cancelled"
                else:
                    # Patch D46: a job about to use up its address space ends here with a job error instead
                    # of aborting in the engine a moment later (the engine's growth is in jumps; a thread
                    # in the job is not scheduled while it runs, so the worker looks from outside)
                    used = memory_guard.vm_size_mb(proc.pid)
                    if used >= memory_ceiling:
                        reason = "memory"
                        memory_used = used
                if reason:
                    if reason == "memory":
                        _relay_child_status(root, job_id, work)  # (the phase it was in)
                    _kill_group(proc)
                    break
                if now - last_relay >= 1.0:
                    _relay_child_status(root, job_id, work)
                    last_relay = now
                time.sleep(JOB_POLL_SECS)
            returncode = proc.returncode
        kill_job_user_processes()

        if reason == "timeout":
            write_json_atomic(
                result_path,
                {"status": "timeout", "error": f"job exceeded the {timeout}s time limit"},
            )
            final_state = "timeout"
        elif reason == "cancelled":
            write_json_atomic(result_path, {"status": "cancelled", "error": "cancelled by user"})
            final_state = "cancelled"
        elif reason == "memory":
            write_json_atomic(
                result_path,
                {
                    "status": "failed",
                    "kind": "job",
                    "error": memory_guard.out_of_memory_message(
                        _child_phase(work), memory_used, MEMORY_LIMIT_MB
                    ),
                },
            )
            final_state = "failed"
        else:
            result = _read_child_result(work)
            if result is not None:
                trace = (
                    _read_child_trace(work)
                    if result["status"] == "completed" and job.get("code_origin") == "compiled"
                    else None
                )
                if trace is not None:  # before the result, which is what the API waits for
                    try:
                        write_json_atomic(trace_path, trace)
                    except OSError as exc:  # the result is worth more than its trace
                        print(f"job {job_id}: no trace stored: {exc}", flush=True)
                write_json_atomic(result_path, result)  # re-serialised parsed data, not a copy
                final_state = str(result["status"])
            else:
                write_json_atomic(result_path, _no_result_document(work, returncode))
                final_state = "failed"
    except Exception as exc:  # never let one job take the worker down
        error = f"worker error: {type(exc).__name__}: {exc}"[:300]
        if getattr(exc, "errno", None) == errno.ENOSPC:
            error = DISK_FULL
        trace_path.unlink(missing_ok=True)
        write_json_atomic(result_path, {"status": "failed", "error": error})
        final_state = "failed"
    finally:
        kill_job_user_processes()
        set_status(
            root,
            job_id,
            state=final_state,
            phase="finished",
            progress=1.0,
            finished_at=time.time(),
        )
        (root / "cancel" / job_id).unlink(missing_ok=True)
        _remove_work_dir(work)
        try:
            shutil.move(str(running), str(root / "done" / running.name))
        except OSError:  # pragma: no cover
            pass
    return final_state


def _list_dir(directory: Path, pattern: str) -> list[Path]:
    """
    Patch D54: the files of a directory that match `pattern`; a directory that cannot be read right now gives
    an empty list (the next scan looks again).
    """
    try:
        return list(directory.glob(pattern))
    except OSError:
        return []


def _inbox_jobs(inbox: Path) -> list[Path]:
    """
    Patch D54: the files of `inbox`, oldest first. A file that is withdrawn (cancelled) while the directory is
    scanned is skipped; it must never end the worker.
    """
    stamped: list[tuple[float, Path]] = []
    for path in _list_dir(inbox, "*.json"):
        try:
            stamped.append((path.stat().st_mtime, path))
        except OSError:
            continue
    stamped.sort(key=lambda item: item[0])
    return [path for _, path in stamped]


def prune(root: Path = JOBS_DIR, max_age: int = RESULT_RETENTION_SECS) -> None:
    """
    Delete old results/status/done files.
    """
    cutoff = time.time() - max_age
    for name in ("results", "status", "done"):
        for path in _list_dir(root / name, "*"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                pass


def recover(root: Path = JOBS_DIR) -> None:
    """
    Fail jobs left in `running/` by a worker that died mid-job (so the API never waits forever).
    """
    for path in _list_dir(root / "running", "*.json"):
        job_id = path.stem
        result = root / "results" / f"{job_id}.json"
        if not result.exists():
            write_json_atomic(
                result,
                {"status": "failed", "error": "the worker restarted while the job was running"},
            )
        set_status(root, job_id, state="failed", phase="finished", progress=1.0)
        try:
            shutil.move(str(path), str(root / "done" / path.name))
        except OSError:
            path.unlink(missing_ok=True)


def main() -> int:
    drop_worker_privileges()
    ensure_dirs()
    recover()
    mode = f"jobs run as uid {JOB_UID}" if JOB_UID is not None else "jobs run as the worker user"
    print(
        f"backtester worker ready: jobs={JOBS_DIR} catalog={CATALOG_DIR} euid={os.geteuid()} ({mode})",
        flush=True,
    )
    last_prune = 0.0
    while True:
        heartbeat()
        jobs = _inbox_jobs(JOBS_DIR / "inbox")
        if jobs:
            try:
                state = process_job(jobs[0])
                if state == WITHDRAWN:  # cancelled before it was claimed: look at the inbox again
                    continue
                print(f"job {jobs[0].stem}: {state}", flush=True)
            except Exception as exc:  # keep the worker alive whatever a job does
                print(f"job {jobs[0].stem}: worker error {type(exc).__name__}: {exc}", flush=True)
            continue
        if time.time() - last_prune > 3600:
            prune()
            last_prune = time.time()
        time.sleep(POLL_SECS)


if __name__ == "__main__":
    sys.exit(main())
