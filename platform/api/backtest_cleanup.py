"""
Patch D81: clean up stored backtests (the Settings screen's "Storage" block).

Two parts.

1. `build_plan` is ONE pure function: it reads (never writes) the database, the store folder and the jobs
   folder, and says which backtest belongs to which group. The summary, the cleanup itself (once at the start
   and again before every chunk) and a dry run on real data all call it. It needs only a read-only SQLite
   connection (or a `Database`) and plain folder paths, so it can be called from a one-off script:

       import sqlite3
       from pathlib import Path
       from platform_api.backtest_cleanup import build_plan
       conn = sqlite3.connect("file:/data/platform.db?mode=ro", uri=True)
       plan = build_plan(conn, Path("/data/backtests"), Path("/jobs"))
       print(plan.summary())

2. `CleanupService` removes the groups the owner ticked, in chunks, in one background task. Rows first (one
   transaction per chunk, after the plan has been made again inside that transaction), then that chunk's files.
   A crash in between leaves files without rows, which the `orphan_files` group removes next time.

Every backtest belongs to exactly ONE group. A group is either removed (when ticked) or kept. When in doubt a
backtest is kept: the rules that say what is never removed come before every rule that removes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .backtests import TERMINAL_STATES

LOG = logging.getLogger("platform_api.backtest_cleanup")

# a backtest that is not finished and younger than this is "in progress" whatever the folders say
IN_PROGRESS_HOURS = 24
# a file in the store with no row is an orphan only when it is older than this
ORPHAN_MIN_AGE_S = 3600.0
# a deployment in one of these states with `stopped_at` set is ended (deployments.py writes both together)
ENDED_DEPLOYMENT_STATES = ("stopped", "superseded")

REMOVE_GROUPS = ("deleted_strategies", "stuck", "orphan_files")
KEPT_GROUPS = (
    "deployed",
    "comparisons",
    "in_progress",
    "manual",
    "other",
)
ALL_GROUPS = (*REMOVE_GROUPS, *KEPT_GROUPS)

_FILE_RE = re.compile(r"^(?P<id>[A-Za-z0-9_-]{1,80})(?P<trace>\.trace)?\.json$")
_CHUNK_SQL_IDS = 400


# ---- reading --------------------------------------------------------------------------------------
def _rows(db: Any, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """
    Rows of a SELECT as dicts, from a `Database` (has `.all`) or a plain `sqlite3.Connection` of any row factory.
    """
    if hasattr(db, "all"):
        return db.all(sql, params)  # type: ignore[no-any-return]
    cur = db.execute(sql, params)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def scan_store(store: Path) -> dict[str, dict[str, Any]]:
    """
    The recognised files of the store: `{id: {"main": (size, mtime) | None, "trace": (size, mtime) | None}}`.
    Only names of exactly `<id>.json` and `<id>.trace.json` count; a temporary file of an atomic write, a folder,
    a link and anything else is not listed (and so never touched).
    """
    out: dict[str, dict[str, Any]] = {}
    try:
        it = os.scandir(store)
    except OSError:
        return out
    with it:
        for entry in it:
            m = _FILE_RE.match(entry.name)
            if m is None:
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            slot = out.setdefault(m.group("id"), {"main": None, "trace": None})
            slot["trace" if m.group("trace") else "main"] = (st.st_size, st.st_mtime)
    return out


_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_DEPLOYED_SQL = (
    "SELECT DISTINCT strategy_id FROM deployments WHERE NOT "
    f"(state IN ({','.join('?' * len(ENDED_DEPLOYMENT_STATES))}) AND stopped_at IS NOT NULL)"
)


def copy_keys(d: Any, tries: int = 20) -> list[str]:
    """
    A copy of the keys of a dict that the event loop may change at the same moment (retried on `RuntimeError`).
    """
    for _ in range(tries):
        try:
            return list(d)
        except RuntimeError:
            continue
    return list(dict(d))


def job_is_active(
    bid: str, created: float, pend: set[str], cutoff_fresh: float, jobs_dir: Path
) -> bool:
    """
    Rule 4 for a job that is not finished: being prepared by the API, a file in the jobs folder's `inbox` or
    `running`, or younger than 24 hours.
    """
    return (
        bid in pend
        or created > cutoff_fresh
        or any(os.path.lexists(jobs_dir / f / f"{bid}.json") for f in ("inbox", "running"))
    )


def guard_ids(
    db: Any,
    group_of: dict[str, str],
    jobs_dir: Path,
    pending: Iterable[str] = (),
    now: float | None = None,
) -> set[str]:
    """
    The narrow check made inside the transaction of a chunk (a few small queries, a few milliseconds): of the ids
    the full plan put into a ticked group, which still may go? Rules 1 to 4 again (comparison mark, a deployment
    that is not ended, a job that is active, a run that can continue names it) and the strategy's deleted flag the
    group depends on. Anything not sure is dropped.
    """
    now = time.time() if now is None else now
    cutoff_fresh = now - IN_PROGRESS_HOURS * 3600.0
    pend = set(pending)
    ids = list(group_of)
    rows: dict[str, dict[str, Any]] = {}
    for k in range(0, len(ids), _CHUNK_SQL_IDS):
        part = ids[k : k + _CHUNK_SQL_IDS]
        for r in _rows(
            db,
            "SELECT id, strategy_id, state, created_at, comparison_key FROM backtests "
            f"WHERE id IN ({','.join('?' * len(part))})",
            tuple(part),
        ):
            rows[r["id"]] = r
    sids = sorted({r["strategy_id"] for r in rows.values() if r["strategy_id"]})
    deleted: dict[str, int] = {}
    for k in range(0, len(sids), _CHUNK_SQL_IDS):
        part = sids[k : k + _CHUNK_SQL_IDS]
        for r in _rows(
            db,
            f"SELECT id, deleted FROM strategies WHERE id IN ({','.join('?' * len(part))})",
            tuple(part),
        ):
            deleted[r["id"]] = r["deleted"]
    deployed = {r["strategy_id"] for r in _rows(db, _DEPLOYED_SQL, ENDED_DEPLOYMENT_STATES)}
    ok: set[str] = set()
    for bid, group in group_of.items():
        r = rows.get(bid)
        if r is None or r["comparison_key"] is not None or r["strategy_id"] in deployed:
            continue
        finished = r["state"] in TERMINAL_STATES
        if group == "stuck":
            if finished or job_is_active(bid, r["created_at"] or 0.0, pend, cutoff_fresh, jobs_dir):
                continue
            if os.path.lexists(jobs_dir / "results" / f"{bid}.json"):
                continue
        else:
            if not finished:
                continue
            flag = deleted.get(r["strategy_id"])
            if group == "deleted_strategies" and flag != 1:
                continue
        ok.add(bid)
    return ok


# ---- the plan ---------------------------------------------------------------------------------------
@dataclass
class Group:
    ids: list[str] = field(default_factory=list)
    bytes: int = 0
    trace_bytes: int = 0


@dataclass
class Plan:
    groups: dict[str, Group]
    rows: int  # rows in the table
    bytes: int  # bytes of every recognised file in the store
    trace_bytes: int
    sizes: dict[str, int]  # id -> bytes of its files (empty when the plan was made without sizes)
    created_at: float

    def summary(self) -> dict[str, Any]:
        """
        What the screen and a dry run need: counts and bytes, never the ids.
        """
        return {
            "totals": {
                "backtests": self.rows,
                "bytes": self.bytes,
                "trace_bytes": self.trace_bytes,
            },
            "groups": {
                name: {
                    "kind": "remove" if name in REMOVE_GROUPS else "kept",
                    "count": len(g.ids),
                    "bytes": g.bytes,
                    "trace_bytes": g.trace_bytes,
                }
                for name, g in self.groups.items()
            },
        }


def build_plan(
    db: Any,
    store_dir: Path,
    jobs_dir: Path,
    *,
    now: float | None = None,
    pending: Iterable[str] = (),
    with_sizes: bool = True,
) -> Plan:
    """
    Sort every backtest row (and every stray file of the store) into one group. Writes nothing.

    `db`: a `Database` or a `sqlite3.Connection` (a read-only one is fine). `pending`: ids of jobs the API is
    still preparing (`BacktestService._pending`). `with_sizes=False` skips the folder scan (counts only; the
    orphan group is then empty): the cleanup makes the plan again before each chunk and has no use for sizes there.

    Order of the rules, first match wins (rules 1 to 3 can only keep, they come first):
      1 comparison backtest -> comparisons          2 strategy with a deployment that is not ended -> deployed
      3 in progress -> in_progress
    then, a job that never finished: stuck.  A finished one: strategy deleted -> deleted_strategies; the rest is
    kept as manual (strategy exists) or other.
    """
    now = time.time() if now is None else now
    pend = set(pending)
    cutoff_fresh = now - IN_PROGRESS_HOURS * 3600.0

    backtests = _rows(
        db,
        "SELECT id, strategy_id, strategy_version, state, created_at, comparison_key FROM backtests",
    )
    strategies = {r["id"]: r["deleted"] for r in _rows(db, "SELECT id, deleted FROM strategies")}
    deployed = {r["strategy_id"] for r in _rows(db, _DEPLOYED_SQL, ENDED_DEPLOYMENT_STATES)}

    def unfinished_group(bid: str, created: float) -> str:
        """
        The ONE rule for a job that is not finished (rule 3, then stuck).
        """
        if job_is_active(bid, created, pend, cutoff_fresh, jobs_dir):
            return "in_progress"
        # a job that never ran: a result file still in the jobs folder means it is only waiting to be read
        waiting = os.path.lexists(jobs_dir / "results" / f"{bid}.json")
        return "in_progress" if waiting else "stuck"

    # the files
    files = scan_store(store_dir) if with_sizes else {}

    groups = {name: Group() for name in ALL_GROUPS}
    sizes: dict[str, int] = {}
    ordered = sorted(backtests, key=lambda b: (b["created_at"] or 0.0, b["id"]))
    row_ids = {b["id"] for b in backtests}
    for b in ordered:
        bid, sid = b["id"], b["strategy_id"]
        finished = b["state"] in TERMINAL_STATES
        created = b["created_at"] or 0.0
        if b["comparison_key"] is not None:
            name = "comparisons"
        elif sid in deployed:
            name = "deployed"
        elif not finished:
            name = unfinished_group(bid, created)
        elif sid in strategies and strategies[sid] == 1:
            name = "deleted_strategies"
        elif sid in strategies:
            name = "manual"
        else:
            name = "other"
        g = groups[name]
        g.ids.append(bid)
        f = files.get(bid)
        if f:
            main = f["main"][0] if f["main"] else 0
            trace = f["trace"][0] if f["trace"] else 0
            g.bytes += main + trace
            g.trace_bytes += trace
            sizes[bid] = main + trace

    total_bytes = sum(g.bytes for g in groups.values())
    total_trace = sum(g.trace_bytes for g in groups.values())
    # files with no row, old enough to be sure
    orphan = groups["orphan_files"]
    for fid, f in sorted(files.items()):
        if fid in row_ids:
            continue
        mtimes = [x[1] for x in (f["main"], f["trace"]) if x]
        if not mtimes or max(mtimes) > now - ORPHAN_MIN_AGE_S:
            continue
        main = f["main"][0] if f["main"] else 0
        trace = f["trace"][0] if f["trace"] else 0
        orphan.ids.append(fid)
        orphan.bytes += main + trace
        orphan.trace_bytes += trace
        sizes[fid] = main + trace
        total_bytes += main + trace
        total_trace += trace
    # a young stray file (under an hour) is still part of the folder: it is counted, in no group's ids
    for fid, f in files.items():
        if fid in row_ids or fid in sizes:
            continue
        total_bytes += (f["main"][0] if f["main"] else 0) + (f["trace"][0] if f["trace"] else 0)
        total_trace += f["trace"][0] if f["trace"] else 0
    return Plan(
        groups=groups,
        rows=len(backtests),
        bytes=total_bytes,
        trace_bytes=total_trace,
        sizes=sizes,
        created_at=now,
    )


# ---- the cleanup ------------------------------------------------------------------------------------
class CleanupBusy(Exception):
    """
    A cleanup is already running.
    """


class PlanChanged(Exception):
    """
    The fresh plan has more in a chosen group than the page confirmed (`counts`: the fresh count per chosen group).
    """

    def __init__(self, counts: dict[str, int]) -> None:
        super().__init__("plan changed")
        self.counts = counts


SUMMARY_CACHE_S = 30.0


class CleanupService:
    """
    Removes the chosen groups in chunks, in one background task, with a status the page polls.
    """

    def __init__(
        self,
        db: Any,
        store_dir: Path,
        jobs_dir: Path,
        *,
        pending: Callable[[], Iterable[str]] = lambda: (),
        chunk: int = 300,
    ) -> None:
        self.db = db
        self.store = store_dir
        self.jobs = jobs_dir
        self._pending = pending
        self.chunk = max(1, chunk)
        self._task: asyncio.Task[None] | None = None
        self._starting = False
        self._status: dict[str, Any] = {"state": "idle"}
        self._cache: tuple[float, dict[str, Any]] | None = None
        # test hook: called as hook(stage, ids). Stage "planned": the plan of a chunk is made and the transaction
        # has not begun; stage "rows_deleted": right after a chunk's rows are gone, before its files.
        self.hook: Callable[[str, list[str]], None] | None = None

    # ---- status -----------------------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._starting or (self._task is not None and not self._task.done())

    def status(self) -> dict[str, Any]:
        return dict(self._status)

    def plan(self) -> Plan:
        return build_plan(self.db, self.store, self.jobs, pending=self._pending())

    # ---- the summary the page reads: never made again while a cleanup runs, kept a little while when idle -------
    def cached_summary(self) -> dict[str, Any] | None:
        if self._cache is None:
            return None
        made, doc = self._cache
        if self.running or time.monotonic() - made < SUMMARY_CACHE_S:
            return doc
        return None

    def store_summary(self, doc: dict[str, Any]) -> None:
        self._cache = (time.monotonic(), doc)

    # ---- start --------------------------------------------------------------------------------------
    async def start(
        self, groups: list[str], expected: dict[str, int], actor: str = "user"
    ) -> dict[str, Any]:
        """
        Make the plan again; refuse (`PlanChanged`) when a chosen group holds MORE than the page confirmed
        (`expected` is only an upper bound); otherwise start the background task. `CleanupBusy` while one runs.
        """
        if self.running:
            raise CleanupBusy
        self._starting = True
        try:
            plan = await asyncio.to_thread(self.plan)
            self.store_summary(plan.summary())
            chosen = [g for g in REMOVE_GROUPS if g in groups]
            fresh = {g: len(plan.groups[g].ids) for g in chosen}
            if any(fresh[g] > int(expected.get(g, 0)) for g in chosen):
                raise PlanChanged(fresh)
            self.db.audit(
                actor,
                "backtest_cleanup_started",
                {
                    "groups_asked": chosen,
                    "expected": {g: expected.get(g) for g in chosen},
                    "planned": fresh,
                },
            )
            self._status = {
                "state": "running",
                "groups": chosen,
                "total": None,
                "removed": 0,
                "bytes_freed": 0,
                "failures": 0,
                "by_group": dict.fromkeys(chosen, 0),
                "started_at": time.time(),
                "finished_at": None,
            }
            self._task = asyncio.create_task(self._run(chosen, actor, plan))
        finally:
            self._starting = False
        return self.status()

    async def _run(self, chosen: list[str], actor: str, plan: Plan) -> None:
        try:
            await asyncio.to_thread(self.work, chosen, plan)
            state = "done"
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception("backtest cleanup failed")
            state = "failed"
            self._status["failures"] = int(self._status.get("failures") or 0) + 1
        self._cache = None  # the figures changed: the next read makes them again
        self._status["state"] = state
        self._status["finished_at"] = time.time()
        try:
            st = self._status
            self.db.audit(
                actor,
                "backtest_cleanup",
                {
                    "groups_asked": chosen,
                    "removed": dict(st["by_group"]),
                    "removed_total": st["removed"],
                    "bytes_freed": st["bytes_freed"],
                    "failures": st["failures"],
                    "state": st["state"],
                    "seconds": round(st["finished_at"] - st["started_at"], 1),
                },
            )
        except Exception:
            LOG.exception("backtest cleanup: the audit entry was not written")

    async def shutdown(self) -> None:
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    # ---- the work (runs in a thread; tests call it directly) -------------------------------------------
    def work(self, chosen: list[str], first: Plan | None = None) -> dict[str, Any]:
        """
        Remove the chosen groups. Returns the status. For each chunk the plan is made again OUTSIDE the database
        lock (its queries take the lock one at a time, briefly); inside the chunk's transaction only a narrow
        guard runs, then the rows go; then the chunk's files; the orphan files last.
        """
        if not self._status.get("by_group") or self._status.get("state") != "running":
            self._status = {
                "state": "running",
                "groups": chosen,
                "total": None,
                "removed": 0,
                "bytes_freed": 0,
                "failures": 0,
                "by_group": dict.fromkeys(chosen, 0),
                "started_at": time.time(),
                "finished_at": None,
            }
        st = self._status
        if first is None:
            first = build_plan(self.db, self.store, self.jobs, pending=self._pending())
        self.store_summary(first.summary())
        row_groups = [g for g in chosen if g != "orphan_files"]
        queue = [i for g in row_groups for i in first.groups[g].ids]
        n_orphans = len(first.groups["orphan_files"].ids) if "orphan_files" in chosen else 0
        st["total"] = len(queue) + n_orphans
        bad_in_a_row = 0
        for start in range(0, len(queue), self.chunk):
            ids = queue[start : start + self.chunk]
            try:
                self._chunk(ids, row_groups)
                bad_in_a_row = 0
            except Exception:
                LOG.exception("backtest cleanup: a chunk failed")
                st["failures"] += len(ids)
                bad_in_a_row += 1
                if bad_in_a_row >= 3:
                    raise
        if "orphan_files" in chosen:
            self._orphans()
        return self.status()

    def _unlink_files(self, bid: str) -> int:
        st = self._status
        freed = 0
        if (
            _ID_RE.match(bid) is None
        ):  # never build a path from an id that is not of the shape we write
            LOG.error("backtest cleanup: id %r is not a plain id, its files are not touched", bid)
            st["failures"] += 1
            return 0
        for name in (f"{bid}.json", f"{bid}.trace.json"):
            path = self.store / name
            try:
                freed += os.lstat(path).st_size
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError:
                LOG.exception("backtest cleanup: %s was not removed", path)
                st["failures"] += 1
        return freed

    def _chunk(self, ids: list[str], groups: list[str]) -> None:
        st = self._status
        wanted = set(ids)
        # the whole plan, made again, WITHOUT holding the database lock
        fresh = build_plan(
            self.db, self.store, self.jobs, pending=self._pending(), with_sizes=False
        )
        group_of: dict[str, str] = {}
        for g in groups:
            for i in fresh.groups[g].ids:
                if i in wanted:
                    group_of[i] = g
        if self.hook is not None:
            self.hook("planned", list(group_of))
        with self.db.transaction():
            ok = guard_ids(self.db, group_of, self.jobs, self._pending())
            keep_going = [i for i in ids if i in ok]
            for k in range(0, len(keep_going), _CHUNK_SQL_IDS):
                part = keep_going[k : k + _CHUNK_SQL_IDS]
                self.db.execute(
                    f"DELETE FROM backtests WHERE id IN ({','.join('?' * len(part))})", tuple(part)
                )
        if self.hook is not None:
            self.hook("rows_deleted", keep_going)
        for bid in keep_going:
            freed = self._unlink_files(bid)
            if group_of[bid] == "stuck" and _ID_RE.match(
                bid
            ):  # a cancel marker nobody will ever read
                with contextlib.suppress(OSError):
                    os.unlink(self.jobs / "cancel" / bid)
            st["bytes_freed"] += freed
            st["by_group"][group_of[bid]] += 1
            st["removed"] += 1

    def _orphans(self) -> None:
        st = self._status
        now = time.time()
        for fid, f in sorted(scan_store(self.store).items()):
            mtimes = [x[1] for x in (f["main"], f["trace"]) if x]
            if not mtimes or max(mtimes) > now - ORPHAN_MIN_AGE_S:
                continue
            if self.db.one("SELECT 1 AS x FROM backtests WHERE id=?", (fid,)) is not None:
                continue  # a row exists after all
            st["bytes_freed"] += self._unlink_files(fid)
            st["by_group"]["orphan_files"] += 1
            st["removed"] += 1


def sqlite_readonly(path: Path | str) -> sqlite3.Connection:
    """
    A read-only connection for a dry run (`file:<path>?mode=ro`).
    """
    return sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
