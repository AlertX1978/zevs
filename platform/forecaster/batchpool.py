"""Patch D61: the worker processes behind POST /forecast/batch (fast engine only).

Each worker is a process with its own copy of the model. It runs the SAME fast decoding loop on the SAME one
fixed thread as the live route (`fastengine`), so a forecast has the same numbers wherever it runs. Many
forecasts at once on one thread each are much cheaper than one after the other on eight (8 threads make one
forecast only about 2 times faster than 1).

* Every worker computes the numeric fingerprint at start-up and sends it with "ready". A worker whose
  fingerprint differs from the main process's is stopped and the whole pool is marked `mismatch`: the service
  is then not ready for fast forecasts (nothing falls back to another loop). A replacement worker after a
  crash is checked the same way.
* The live route does not use the pool and never waits for it. While a live forecast runs the workers pause
  at their next decoding step (`live_begin` / `live_end`, a shared counter), so a live forecast waits for at
  most the step in progress.
* A job is cancelled through a shared flag the worker reads at every decoding step; a job that has not left
  the queue is simply dropped. A worker is free again only when its job has ended.
* Queue, workers, restarts and waiting times are bounded; a worker that dies is replaced (at most
  MAX_RESTARTS in RESTART_WINDOW_S, then the pool reports `gave_up` and `workers: 0`: the API goes on one by
  one through the live route, which is the same engine).
"""

from __future__ import annotations

import collections
import dataclasses
import inspect
import logging
import multiprocessing as mp
import multiprocessing.connection as mpc
import os
import threading
import time
from typing import Any

import numpy as np

from .schemas import PreparedInput
from .settings import Settings

log = logging.getLogger("forecaster.pool")

MAX_RESTARTS = 5
RESTART_WINDOW_S = 120.0
FLAG_SLOTS = 4096  # cancel flags; more than any queue the service accepts
PAUSE_STEP_S = 0.002
PAUSE_MAX_S = (
    2.0  # a worker never pauses longer than this at one step, whatever the live counter says
)
WORKER_NICE = 10


class PoolBusy(Exception):
    """The queue is full (HTTP 503)."""


class PoolUnavailable(Exception):
    """No worker is ready, or the pool gave up restarting (HTTP 503)."""


@dataclasses.dataclass
class JobSpec:
    prep: PreparedInput
    pred_len: int
    sample_count: int
    temperature: float
    top_p: float
    top_k: int
    seed: int
    trace: bool = (
        False  # proofs only: also return the digest of every sampling input (not on any route)
    )
    # Patch K2: a Kronos fork reference (None = the base model) and the fingerprint the main process computed
    # for it (the worker refuses the fork when its own number differs)
    model: str | None = None
    model_fingerprint: str | None = None


@dataclasses.dataclass
class JobResult:
    ok: bool
    mean: np.ndarray | None = None
    samples_close: np.ndarray | None = None
    elapsed_ms: float = 0.0
    queue_ms: float = 0.0
    kind: str = ""  # "timeout" | "cancelled" | "error" | a forks.STATUS code such as "fork_missing" (when not ok)
    detail: str = ""
    digest: str = ""
    fork_fingerprint: str | None = (
        None  # Patch K2: the fingerprint of the fork that made this answer
    )


class _Probe:
    """The `cancel` object of a worker's forecast: cancelled flag, and the pause while a live forecast runs."""

    def __init__(self, flags, live, slot: int) -> None:
        self.flags, self.live, self.slot = flags, live, slot

    def is_set(self) -> bool:
        if self.flags[self.slot]:
            return True
        waited = 0.0
        while self.live.value > 0 and waited < PAUSE_MAX_S:
            time.sleep(PAUSE_STEP_S)
            waited += PAUSE_STEP_S
            if self.flags[self.slot]:
                return True
        return False


def _accepts_forks_limit(target) -> bool:
    """A worker body that takes a sixth argument (the shared fork limit); a test's fake body takes five."""
    try:
        return len(inspect.signature(target).parameters) >= 6
    except (TypeError, ValueError):
        return False


def next_message(conn, forks, forks_limit, poll_s: float = 1.0):
    """
    Patch D73: the next job message of a worker. The fork limit is shared with the main process: a change is
    applied here at once, also while the worker is idle (so an idle worker gives its memory back within about
    `poll_s`, not at its next job) and again before every job. `forks_limit` None (a test's body) only waits.
    """
    if forks_limit is not None:
        while not conn.poll(poll_s):
            if forks.limit != forks_limit.value:
                forks.set_limit(forks_limit.value)
        if forks.limit != forks_limit.value:
            forks.set_limit(forks_limit.value)
    return conn.recv()


def _worker_main(
    idx: int, conn, settings: Settings, flags, live, forks_limit=None
) -> None:  # pragma: no cover - subprocess
    """Process body: load the model (and check itself), then run jobs from the pipe until it closes."""
    from .engine import Engine, InferenceTimeout
    from .forks import ForkRefused, ForkRegistry

    try:
        os.nice(WORKER_NICE)
    except OSError:
        pass
    try:
        eng = Engine.load(settings)
        conn.send(("ready", idx, eng.fingerprint))
    except Exception as exc:
        conn.send(("failed", idx, f"{type(exc).__name__}: {exc}"))
        return
    forks = ForkRegistry(settings)  # Patch K2: this process's own forks, loaded on first use
    while True:
        try:
            msg = next_message(conn, forks, forks_limit)
        except (EOFError, OSError):
            return
        if msg is None:
            return
        seq, slot, spec, deadline = msg
        if flags[slot]:
            conn.send(("err", seq, "cancelled", "cancelled before it started"))
            continue
        run = eng
        if spec.model is not None:
            try:
                run = forks.get(spec.model, spec.model_fingerprint)
            except ForkRefused as exc:
                conn.send(("err", seq, exc.code, exc.message))
                continue
            except Exception as exc:
                conn.send(("err", seq, "fork_load_failed", f"{type(exc).__name__}: {exc}"))
                continue
        try:
            args = {
                "pred_len": spec.pred_len,
                "sample_count": spec.sample_count,
                "temperature": spec.temperature,
                "top_p": spec.top_p,
                "top_k": spec.top_k,
                "seed": spec.seed,
                "deadline": deadline,
                "cancel": _Probe(flags, live, slot),
            }
            digest = ""
            if spec.trace:
                from .fastengine import SamplingRecorder

                with SamplingRecorder() as rec:
                    out = run.forecast(spec.prep, **args)
                    rec.add_output(out.mean)
                    rec.add_output(out.samples_close)
                digest = rec.digest
            else:
                out = run.forecast(spec.prep, **args)
            if spec.model is not None:
                conn.send(
                    (
                        "done",
                        seq,
                        out.mean,
                        out.samples_close,
                        out.elapsed_ms,
                        digest,
                        run.fingerprint,
                    )
                )
            else:
                conn.send(("done", seq, out.mean, out.samples_close, out.elapsed_ms, digest))
        except InferenceTimeout as exc:
            kind = "cancelled" if flags[slot] else "timeout"
            conn.send(("err", seq, kind, str(exc)))
        except Exception as exc:
            conn.send(("err", seq, "error", f"{type(exc).__name__}: {exc}"))


@dataclasses.dataclass
class _Task:
    seq: int
    slot: int
    spec: JobSpec
    deadline: float
    loop: Any
    future: Any
    queued_at: float
    rows: int = (
        1  # samples x (lookback + horizon): what the forecast keeps in memory (see `_dispatch`)
    )
    cancelled: bool = False


class _Worker:
    def __init__(self, idx: int) -> None:
        self.idx = idx
        self.proc: mp.Process | None = None
        self.conn = None
        self.ready = False
        self.starting = False
        self.task: _Task | None = None


class BatchPool:
    """The worker processes and their queue. Thread-safe; `submit` / `cancel` are called from the event loop."""

    def __init__(
        self, settings: Settings, expected_fingerprint: str | None = None, target=None
    ) -> None:
        self.st = settings
        self._target = target or _worker_main  # tests pass a fake worker body
        self.expected = expected_fingerprint
        self._ctx = mp.get_context("spawn")
        self.flags = self._ctx.RawArray("b", FLAG_SLOTS)
        self.live = self._ctx.RawValue("i", 0)
        # Patch D73: how many forks each worker keeps in memory; the main process changes it at run time
        self.forks_limit = self._ctx.RawValue("i", max(1, settings.forks_in_memory))
        self._lock = threading.RLock()
        self._pending: collections.deque[_Task] = collections.deque()
        self._workers = [_Worker(i) for i in range(settings.batch_workers)]
        self._seq = 0
        self._wake_r, self._wake_w = self._ctx.Pipe(duplex=False)
        self._thread: threading.Thread | None = None
        self._stop = False
        self._restarts: collections.deque[float] = collections.deque()
        self.gave_up = ""
        # the first check of the workers at start-up is over (every worker said ready or failed, or the pool
        # gave up): a replacement worker after a crash does not undo it (the main process is checked already)
        self.initial_check_done = False
        self.mismatch = ""  # a worker's fingerprint differs from the main process's (sticky)
        self.fingerprints: dict[int, str] = {}
        self.done_count = 0
        self.on_change = (
            None  # called (no arguments) when a worker became ready or the state changed
        )

    # ------------------------------------------------------------------------------- state
    @property
    def configured(self) -> int:
        return len(self._workers)

    @property
    def ready_count(self) -> int:
        with self._lock:
            return sum(1 for w in self._workers if w.ready)

    @property
    def starting_count(self) -> int:
        with self._lock:
            return sum(1 for w in self._workers if w.starting)

    @property
    def settled(self) -> bool:
        """No worker is still starting (each is ready, failed or the pool gave up)."""
        return self.starting_count == 0

    @property
    def available(self) -> bool:
        return not self.gave_up and not self.mismatch and self.ready_count > 0

    @property
    def queued(self) -> int:
        with self._lock:
            return len(self._pending) + sum(1 for w in self._workers if w.task is not None)

    def info(self) -> dict[str, Any]:
        up = self.available
        return {
            "workers": self.ready_count if up else 0,
            "configured": self.configured,
            "starting": self.starting_count,
            "queued": self.queued,
            "max_items": self.st.max_batch_items,
            "max_queue": self.st.max_batch_queue,
            "unavailable": self.mismatch or self.gave_up or None,
        }

    # --------------------------------------------------------------------------- live first
    def live_begin(self) -> None:
        self.live.value += 1

    def live_end(self) -> None:
        self.live.value = max(0, self.live.value - 1)

    # ---------------------------------------------------------------------------- lifecycle
    def start(self) -> None:
        """Start every worker at once (each loads the model and checks itself on its own CPU)."""
        if self._thread is not None or not self._workers:
            return
        with self._lock:
            for w in self._workers:
                self._spawn(w)
        self._thread = threading.Thread(target=self._run, name="batchpool", daemon=True)
        self._thread.start()

    def _spawn(self, w: _Worker) -> None:
        parent, child = self._ctx.Pipe(duplex=True)
        w.conn = parent
        w.ready = False
        w.starting = True
        w.task = None
        w.proc = self._ctx.Process(
            target=self._target,
            args=(w.idx, child, self.st, self.flags, self.live)
            + ((self.forks_limit,) if _accepts_forks_limit(self._target) else ()),
            name=f"forecaster-worker-{w.idx}",
            daemon=True,
        )
        w.proc.start()
        child.close()

    def stop(self) -> None:
        self._stop = True
        self._poke()
        with self._lock:
            for t in list(self._pending):
                self._resolve(
                    t, JobResult(False, kind="cancelled", detail="the service is stopping")
                )
            self._pending.clear()
            for w in self._workers:
                if w.task is not None:
                    self.flags[w.task.slot] = 1
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        for w in self._workers:
            try:
                if w.conn is not None:
                    w.conn.send(None)
            except (OSError, ValueError):
                pass
        end = time.monotonic() + 5.0
        for w in self._workers:
            if w.proc is not None:
                w.proc.join(timeout=max(0.0, end - time.monotonic()))
                if w.proc.is_alive():
                    w.proc.terminate()
                    w.proc.join(timeout=2.0)

    def set_forks_limit(self, count: int) -> None:
        """Patch D73: tell every worker (also a worker started later) how many forks to keep."""
        self.forks_limit.value = max(1, int(count))

    def _poke(self) -> None:
        try:
            self._wake_w.send(1)
        except (OSError, ValueError):
            pass

    def _changed(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:  # noqa: BLE001 - a callback must never stop the scheduler
                log.exception("pool change callback failed")

    # ---------------------------------------------------------------------------------- jobs
    def submit(self, specs: list[JobSpec], loop, deadline: float) -> list[tuple[_Task, Any]]:
        """Queue the jobs (all or none). Returns `(task, future)` per spec; the future yields a JobResult."""
        if self.mismatch:
            raise PoolUnavailable(self.mismatch)
        if self.gave_up:
            raise PoolUnavailable(self.gave_up)
        if self.ready_count == 0:
            raise PoolUnavailable("the batch workers are still starting")
        with self._lock:
            if self.queued + len(specs) > self.st.max_batch_queue:
                raise PoolBusy("forecaster busy (batch queue full)")
            out = []
            now = time.monotonic()
            for spec in specs:
                self._seq += 1
                slot = self._seq % FLAG_SLOTS
                self.flags[slot] = 0
                fut = loop.create_future()
                rows = spec.sample_count * (len(spec.prep.ts) + spec.pred_len)
                task = _Task(self._seq, slot, spec, deadline, loop, fut, now, rows)
                self._pending.append(task)
                out.append((task, fut))
        self._poke()
        return out

    def cancel(self, tasks: list[_Task]) -> None:
        """Drop queued jobs and stop running ones (the worker is free again when its job has ended)."""
        with self._lock:
            for t in tasks:
                t.cancelled = True
                self.flags[t.slot] = 1
                if t in self._pending:
                    self._pending.remove(t)
                    self._resolve(t, JobResult(False, kind="cancelled", detail="cancelled"))
        self._poke()

    def _resolve(self, task: _Task, result: JobResult) -> None:
        def put() -> None:
            if not task.future.done():
                task.future.set_result(result)

        try:
            task.loop.call_soon_threadsafe(put)
        except RuntimeError:  # the loop is closed (shutdown)
            pass

    # ------------------------------------------------------------------------ scheduler thread
    def _run(self) -> None:
        while not self._stop:
            with self._lock:
                conns = [w.conn for w in self._workers if w.conn is not None]
            try:
                ready = mpc.wait([*conns, self._wake_r], timeout=1.0)
            except (OSError, ValueError):
                ready = []
            for c in ready:
                if c is self._wake_r:
                    try:
                        while self._wake_r.poll():
                            self._wake_r.recv()
                    except (EOFError, OSError):
                        pass
                    continue
                w = next((x for x in self._workers if x.conn is c), None)
                if w is None:
                    continue
                try:
                    msg = c.recv()
                except (EOFError, OSError):
                    self._lost(w, "the worker process ended")
                    continue
                self._handle(w, msg)
            for w in self._workers:
                if (
                    w.proc is not None
                    and not w.proc.is_alive()
                    and not self._stop
                    and w.conn is not None
                ):
                    self._lost(w, f"the worker process ended (exit {w.proc.exitcode})")
            self._dispatch()

    def _handle(self, w: _Worker, msg: tuple) -> None:
        kind = msg[0]
        changed = False
        with self._lock:
            if kind == "ready":
                w.starting = False
                self.fingerprints[w.idx] = str(msg[2])
                if self.expected is not None and msg[2] != self.expected:
                    self._flag_mismatch(w, str(msg[2]))
                else:
                    w.ready = True
                changed = True
                if self.starting_count == 0:
                    self.initial_check_done = True
            elif kind == "failed":
                w.starting = False
                log.error("worker %s did not start: %s", w.idx, msg[2])
                self._lost(w, msg[2], replace=False)
                if all(x.conn is None for x in self._workers):
                    self.gave_up = "no batch worker could start"
                changed = True
                if self.starting_count == 0:
                    self.initial_check_done = True
            elif kind in ("done", "err"):
                task, w.task = w.task, None
                if task is None or task.seq != msg[1]:
                    return
                if kind == "done":
                    self.done_count += 1
                    self._resolve(
                        task,
                        JobResult(
                            True,
                            mean=msg[2],
                            samples_close=msg[3],
                            elapsed_ms=msg[4],
                            queue_ms=(time.monotonic() - task.queued_at) * 1000.0 - msg[4],
                            digest=msg[5],
                            fork_fingerprint=msg[6] if len(msg) > 6 else None,
                        ),
                    )
                else:
                    self._resolve(task, JobResult(False, kind=msg[2], detail=msg[3]))
        if changed:
            self._changed()

    def _flag_mismatch(self, w: _Worker, got: str) -> None:
        """A worker computes other numbers than the main process: stop it and close the pool for good."""
        self.mismatch = (
            f"worker {w.idx} computes other numbers than the main process "
            f"(fingerprint {got[:12]} against {str(self.expected)[:12]}); fast forecasts are switched off"
        )
        log.error(self.mismatch)
        self._drop(w)
        for t in list(self._pending):
            self._resolve(t, JobResult(False, kind="error", detail=self.mismatch))
        self._pending.clear()

    def set_expected(self, fingerprint: str | None) -> None:
        """The main process's fingerprint; workers that were ready before it was known are checked now."""
        with self._lock:
            self.expected = fingerprint
            if fingerprint is None:
                return
            for w in self._workers:
                if w.ready and self.fingerprints.get(w.idx) != fingerprint:
                    self._flag_mismatch(w, str(self.fingerprints.get(w.idx)))
        self._changed()

    def _drop(self, w: _Worker) -> None:
        """Close a worker's pipe and stop its process (no replacement)."""
        w.ready = False
        w.starting = False
        if w.conn is not None:
            try:
                w.conn.close()
            except OSError:
                pass
            w.conn = None
        if w.proc is not None and w.proc.is_alive():
            w.proc.terminate()

    def _lost(self, w: _Worker, why: str, replace: bool = True) -> None:
        with self._lock:
            task, w.task = w.task, None
            self._drop(w)
            if task is not None:
                self._resolve(task, JobResult(False, kind="error", detail=f"worker lost: {why}"))
            if self._stop or not replace or self.mismatch:
                return
            now = time.monotonic()
            self._restarts.append(now)
            while self._restarts and now - self._restarts[0] > RESTART_WINDOW_S:
                self._restarts.popleft()
            if len(self._restarts) > MAX_RESTARTS:
                self.gave_up = f"the batch workers keep failing ({why})"
                self.initial_check_done = True
                log.error(self.gave_up)
                for t in list(self._pending):
                    self._resolve(t, JobResult(False, kind="error", detail=self.gave_up))
                self._pending.clear()
                changed = True
            else:
                log.warning("replacing batch worker %s: %s", w.idx, why)
                self._spawn(w)
                changed = False
        if changed:
            self._changed()

    def _dispatch(self) -> None:
        """
        Give pending jobs to free workers, oldest first. A forecast keeps about 80 KB per row of
        `samples x (lookback + horizon)` while it runs (measured), so the rows of the forecasts running at
        once are capped (`max_batch_rows`): the heaviest ones wait for each other instead of the container
        running out of memory. The oldest job always runs when nothing else does.
        """
        with self._lock:
            running = sum(w.task.rows for w in self._workers if w.task is not None)
            for w in self._workers:
                if not self._pending:
                    return
                if not w.ready or w.task is not None or w.conn is None:
                    continue
                while self._pending:
                    task = self._pending[0]
                    if task.cancelled:
                        self._pending.popleft()
                        continue
                    if running and running + task.rows > self.st.max_batch_rows:
                        return  # wait for a running one to end (first come, first served)
                    self._pending.popleft()
                    try:
                        w.conn.send((task.seq, task.slot, task.spec, task.deadline))
                    except (OSError, ValueError):
                        self._pending.appendleft(task)
                        break
                    w.task = task
                    running += task.rows
                    break
