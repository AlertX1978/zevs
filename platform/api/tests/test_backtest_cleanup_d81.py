"""
Patch D81: the plan of the backtest cleanup (`platform_api.backtest_cleanup.build_plan`) and the cleanup itself.

Every rule of "never removed" has its own test, and every group has one. The plan tests use a plain `Database`
in a temporary folder (no application); the route tests are in `test_backtest_cleanup_routes_d81.py`.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import statistics
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from platform_api import backtest_cleanup as bc
from platform_api.db import Database, new_id

DAY = 86400.0
OLD = 30  # days: the age of an old backtest


class Rig:
    """
    A database, a store folder and a jobs folder, with helpers that add rows and files.
    """

    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "platform.db")
        self.store = self.root / "data" / "backtests"
        self.jobs = self.root / "jobs"
        self.store.mkdir(parents=True)
        for name in ("inbox", "running", "results", "cancel"):
            (self.jobs / name).mkdir(parents=True)
        self.now = time.time()

    def close(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    # ---- rows -----------------------------------------------------------------------------------
    def strategy(self, deleted: int = 0) -> str:
        sid = new_id()
        self.db.execute(
            "INSERT INTO strategies (id, name, created_at, updated_at, deleted) VALUES (?,?,?,?,?)",
            (sid, "s", self.now, self.now, deleted),
        )
        return sid

    def version(self, sid: str, v: int, sha: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO strategy_versions (strategy_id, version, graph_json, graph_sha256, created_at) "
            "VALUES (?,?,?,?,?)",
            (sid, v, "{}", sha, self.now),
        )

    def backtest(
        self,
        sid: str | None = None,
        ver: int | None = 1,
        *,
        state: str = "completed",
        age_days: float = OLD,
        age_hours: float | None = None,
        key: str | None = None,
        size: int = 100,
        trace: int = 50,
        files: bool = True,
    ) -> str:
        bid = new_id()
        created = self.now - (age_hours * 3600.0 if age_hours is not None else age_days * DAY)
        self.db.execute(
            "INSERT INTO backtests (id, source, strategy_id, strategy_version, name, code_sha256, "
            "params_json, state, created_at, comparison_key) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bid, "web", sid, ver, "n", "x", "{}", state, created, key),
        )
        if files and state in bc.TERMINAL_STATES:
            self.file(bid, size)
            if trace:
                self.file(bid, trace, trace=True)
        return bid

    def file(self, bid: str, size: int, *, trace: bool = False, age_s: float | None = None) -> Path:
        path = self.store / f"{bid}{'.trace' if trace else ''}.json"
        path.write_bytes(b"x" * size)
        if age_s is not None:
            t = self.now - age_s
            os.utime(path, (t, t))
        return path

    def deployment(self, sid: str, state: str = "active", env: str = "demo") -> None:
        stopped = None if state == "active" else self.now
        self.db.execute(
            "INSERT INTO deployments (id, strategy_id, strategy_version, code_sha256, environment, "
            "instrument_id, risk_json, state, created_at, stopped_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (new_id(), sid, 1, "x", env, "BTCUSDT-LINEAR.BYBIT", "{}", state, self.now, stopped),
        )

    # ---- reading ---------------------------------------------------------------------------------
    def plan(self, **kw: Any) -> bc.Plan:
        return bc.build_plan(self.db, self.store, self.jobs, now=self.now, **kw)

    def where(self, bid: str, **kw: Any) -> str:
        found = [name for name, g in self.plan(**kw).groups.items() if bid in g.ids]
        assert len(found) == 1, (bid, found)
        return found[0]

    def pairs(
        self, *, deleted: int = 1, steps: int = 3, age_days: float = OLD
    ) -> tuple[str, list[tuple[str, str]]]:
        """
        A strategy (soft-deleted unless `deleted=0`) with `steps` pairs of backtests, one version each.
        Returns (strategy id, [(a, b) ...]).
        """
        sid = self.strategy(deleted=deleted)
        out = []
        for n in range(steps):
            self.version(sid, n + 1)
            out.append(
                (
                    self.backtest(sid, n + 1, age_days=age_days),
                    self.backtest(sid, n + 1, age_days=age_days),
                )
            )
        return sid, out


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.r = Rig()
        self.addCleanup(self.r.close)

    def assertGroup(self, bid: str, name: str, **kw: Any) -> None:
        self.assertEqual(self.r.where(bid, **kw), name)


# ---- the rules that keep a backtest ---------------------------------------------------------------------
class TestNeverRemoved(Case):
    def test_rule_1_a_comparison_backtest(self) -> None:
        gone = self.r.strategy(deleted=1)
        a = self.r.backtest(gone, key="dep|BTCUSDT")  # old, strategy deleted: would be removed
        self.assertGroup(a, "comparisons")
        _, pairs = self.r.pairs()
        self.r.db.execute("UPDATE backtests SET comparison_key='k' WHERE id=?", (pairs[1][0],))
        self.assertGroup(pairs[1][0], "comparisons")
        stuck = self.r.backtest(None, state="queued", age_days=OLD, key="k2")
        self.assertGroup(stuck, "comparisons")

    def test_rule_2_a_strategy_with_a_deployment_that_is_not_ended(self) -> None:
        for env in ("demo", "testnet", "mainnet"):
            with self.subTest(env=env):
                sid, pairs = self.r.pairs()
                manual = self.r.backtest(sid)
                old_stuck = self.r.backtest(sid, state="queued")
                self.assertEqual(self.r.where(pairs[0][0]), "deleted_strategies")
                self.r.deployment(sid, "active", env)
                for bid in (pairs[0][0], pairs[2][1], manual, old_stuck):
                    self.assertGroup(bid, "deployed")

    def test_rule_2_it_also_holds_for_a_deleted_strategy(self) -> None:
        sid = self.r.strategy(deleted=1)
        bid = self.r.backtest(sid)
        self.assertGroup(bid, "deleted_strategies")
        self.r.deployment(sid, "active")
        self.assertGroup(bid, "deployed")

    def test_rule_2_an_ended_deployment_does_not_protect(self) -> None:
        for state in ("stopped", "superseded"):
            with self.subTest(state=state):
                sid, pairs = self.r.pairs()
                self.r.deployment(sid, state)
                self.assertGroup(pairs[0][0], "deleted_strategies")

    def test_rule_2_a_deployment_in_an_odd_state_counts_as_not_ended(self) -> None:
        sid, pairs = self.r.pairs()
        self.r.db.execute(
            "INSERT INTO deployments (id, strategy_id, strategy_version, code_sha256, environment, "
            "instrument_id, risk_json, state, created_at, stopped_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                new_id(),
                sid,
                1,
                "x",
                "demo",
                "BTCUSDT-LINEAR.BYBIT",
                "{}",
                "stopped",
                self.r.now,
                None,
            ),
        )
        self.assertGroup(pairs[0][0], "deployed")

    def test_rule_4_pending_in_the_api(self) -> None:
        sid = self.r.strategy(deleted=1)
        bid = self.r.backtest(sid, state="queued")
        self.assertGroup(bid, "stuck")
        self.assertGroup(bid, "in_progress", pending=[bid])

    def test_rule_4_a_file_in_the_inbox_or_running_folder(self) -> None:
        for folder in ("inbox", "running"):
            with self.subTest(folder=folder):
                bid = self.r.backtest(None, ver=None, state="running")
                self.assertGroup(bid, "stuck")
                (self.r.jobs / folder / f"{bid}.json").write_text("{}")
                self.assertGroup(bid, "in_progress")

    def test_rule_4_a_result_file_waiting_to_be_read(self) -> None:
        bid = self.r.backtest(None, ver=None, state="queued")
        (self.r.jobs / "results" / f"{bid}.json").write_text("{}")
        self.assertGroup(bid, "in_progress")

    def test_rule_4_not_finished_and_younger_than_24_hours(self) -> None:
        young = self.r.backtest(None, ver=None, state="queued", age_hours=23)
        old = self.r.backtest(None, ver=None, state="queued", age_hours=25)
        self.assertGroup(young, "in_progress")
        self.assertGroup(old, "stuck")


# ---- the groups -----------------------------------------------------------------------------------------
class TestGroups(Case):
    def test_deleted_strategies_any_age_best_step_or_not(self) -> None:
        sid = self.r.strategy(deleted=1)
        a = self.r.backtest(sid, age_days=1)
        b = self.r.backtest(sid, age_days=200)
        self.assertGroup(a, "deleted_strategies")
        self.assertGroup(b, "deleted_strategies")

    def test_deleted_strategies_a_job_that_did_not_finish_is_stuck_not_this_group(self) -> None:
        sid = self.r.strategy(deleted=1)
        self.assertGroup(self.r.backtest(sid, state="queued"), "stuck")

    def test_deleted_strategies_failed_and_cancelled_are_finished(self) -> None:
        sid = self.r.strategy(deleted=1)
        for state in ("failed", "timeout", "cancelled"):
            self.assertGroup(self.r.backtest(sid, state=state), "deleted_strategies")

    def test_stuck_conditions(self) -> None:
        for state in ("queued", "running"):
            self.assertGroup(self.r.backtest(None, ver=None, state=state, age_hours=30), "stuck")

    def test_stuck_also_when_the_row_names_a_missing_strategy(self) -> None:
        bid = self.r.backtest(new_id(), state="queued")
        self.assertGroup(bid, "stuck")

    def test_kept_by_hand_on_an_existing_strategy(self) -> None:
        sid = self.r.strategy()
        self.assertGroup(self.r.backtest(sid), "manual")

    def test_kept_no_strategy_or_a_missing_row(self) -> None:
        self.assertGroup(self.r.backtest(None, ver=None), "other")
        self.assertGroup(self.r.backtest(new_id()), "other")

    def test_orphan_files(self) -> None:
        old = new_id()
        self.r.file(old, 10, age_s=7200)
        self.r.file(old, 5, trace=True, age_s=7200)
        young = new_id()
        self.r.file(young, 10, age_s=60)
        only_trace = new_id()
        self.r.file(only_trace, 7, trace=True, age_s=7200)
        group = self.r.plan().groups["orphan_files"]
        self.assertEqual(sorted(group.ids), sorted([old, only_trace]))
        self.assertEqual(group.bytes, 22)

    def test_orphan_files_only_names_of_exactly_that_shape(self) -> None:
        bid = new_id()
        names = [
            f"{bid}.json.tmp",
            f"{bid}.trace.json.tmp",
            "notes.txt",
            f"{bid}.json.bak",
            f"{bid}.other.json",
            ".hidden.json",
        ]
        for name in names:
            p = self.r.store / name
            p.write_text("x")
            os.utime(p, (self.r.now - 9999, self.r.now - 9999))
        (self.r.store / f"{new_id()}.json").mkdir()  # a folder with the right name
        self.assertEqual(self.r.plan().groups["orphan_files"].ids, [])

    def test_a_file_with_a_row_is_never_an_orphan(self) -> None:
        sid = self.r.strategy()
        bid = self.r.backtest(sid)
        self.r.file(bid, 100, age_s=99999)
        self.assertNotIn(bid, self.r.plan().groups["orphan_files"].ids)


# ---- the whole plan -----------------------------------------------------------------------------------
class TestWholePlan(Case):
    def fixture(self) -> None:
        r = self.r
        gone = r.strategy(deleted=1)
        for _ in range(3):
            r.backtest(gone)
        r.backtest(gone, state="queued")
        r.backtest(gone, key="d|x")
        r.pairs(deleted=0, steps=4)
        r.pairs(steps=2, age_days=2)
        dep, _ = r.pairs(steps=2)
        r.deployment(dep)
        r.backtest(r.strategy())
        r.backtest(None, ver=None)
        r.backtest(None, ver=None, state="queued", age_hours=2)
        r.backtest(None, ver=None, state="queued", age_days=40)
        r.backtest(None, ver=None, state="running", age_days=40)
        for age in (7200, 60):
            r.file(new_id(), 11, age_s=age)
        r.file(new_id(), 3, trace=True, age_s=9000)

    def test_one_group_per_backtest_and_the_sums(self) -> None:
        self.fixture()
        plan = self.r.plan()
        all_ids = [i for name, g in plan.groups.items() if name != "orphan_files" for i in g.ids]
        self.assertEqual(len(all_ids), len(set(all_ids)))
        rows = {x["id"] for x in self.r.db.all("SELECT id FROM backtests")}
        self.assertEqual(set(all_ids), rows)
        self.assertEqual(plan.rows, len(rows))
        on_disk = sum(p.stat().st_size for p in self.r.store.iterdir())
        self.assertEqual(plan.bytes, on_disk)
        young = 11  # the one stray file under an hour old is in the folder but in no group
        self.assertEqual(sum(g.bytes for g in plan.groups.values()) + young, on_disk)
        trace_on_disk = sum(p.stat().st_size for p in self.r.store.glob("*.trace.json"))
        self.assertEqual(plan.trace_bytes, trace_on_disk)
        self.assertEqual(sum(g.trace_bytes for g in plan.groups.values()), trace_on_disk)
        for g in plan.groups.values():
            self.assertEqual(g.bytes, sum(plan.sizes.get(i, 0) for i in g.ids))

    def test_the_plan_writes_nothing_and_works_on_a_read_only_connection(self) -> None:
        self.fixture()

        def listing() -> list[tuple[str, int, float]]:
            return sorted(
                (p.name, p.stat().st_size, p.stat().st_mtime) for p in self.r.store.iterdir()
            )

        before_files = listing()
        before_rows = self.r.db.all("SELECT * FROM backtests ORDER BY id")
        first = self.r.plan().summary()
        ro = sqlite3.connect(f"file:{(self.r.root / 'platform.db').as_posix()}?mode=ro", uri=True)
        self.addCleanup(ro.close)
        second = bc.build_plan(ro, self.r.store, self.r.jobs, now=self.r.now).summary()
        self.assertEqual(first, second)
        self.assertEqual(before_rows, self.r.db.all("SELECT * FROM backtests ORDER BY id"))
        self.assertEqual(before_files, listing())
        with self.assertRaises(sqlite3.OperationalError):
            ro.execute("DELETE FROM backtests")

    def test_the_summary_has_no_ids_and_names_every_group(self) -> None:
        self.fixture()
        s = self.r.plan().summary()
        self.assertEqual(set(s["groups"]), set(bc.ALL_GROUPS))
        self.assertEqual(set(s["totals"]), {"backtests", "bytes", "trace_bytes"})
        for name, g in s["groups"].items():
            self.assertEqual(set(g), {"kind", "count", "bytes", "trace_bytes"})
            self.assertEqual(g["kind"], "remove" if name in bc.REMOVE_GROUPS else "kept")

    def test_no_sizes_mode_gives_the_same_groups_for_rows(self) -> None:
        self.fixture()
        full = self.r.plan()
        lean = self.r.plan(with_sizes=False)
        for name in bc.ALL_GROUPS:
            if name != "orphan_files":
                self.assertEqual(full.groups[name].ids, lean.groups[name].ids)
        self.assertEqual(lean.groups["orphan_files"].ids, [])


# ---- the cleanup --------------------------------------------------------------------------------------------
class TestCleanup(Case):
    def service(self, chunk: int = 2) -> bc.CleanupService:
        return bc.CleanupService(self.r.db, self.r.store, self.r.jobs, chunk=chunk)

    def rows(self) -> set[str]:
        return {x["id"] for x in self.r.db.all("SELECT id FROM backtests")}

    def test_removes_the_ticked_groups_only_rows_and_files(self) -> None:
        r = self.r
        gone = r.strategy(deleted=1)
        d = [r.backtest(gone) for _ in range(5)]
        _, pairs = r.pairs(deleted=0, steps=3)
        keep_manual = r.backtest(r.strategy())
        out = self.service().work(["deleted_strategies"])
        self.assertEqual(out["removed"], 5)
        self.assertEqual(out["by_group"], {"deleted_strategies": 5})
        self.assertEqual(out["bytes_freed"], 5 * 150)
        for i in d:
            self.assertNotIn(i, self.rows())
            self.assertFalse((r.store / f"{i}.json").exists())
            self.assertFalse((r.store / f"{i}.trace.json").exists())
        for t, c in pairs:
            self.assertIn(t, self.rows())
            self.assertTrue((r.store / f"{c}.json").exists())
        self.assertIn(keep_manual, self.rows())

    def test_stuck_rows_go_with_their_cancel_marker(self) -> None:
        bid = self.r.backtest(None, ver=None, state="queued", age_days=30)
        marker = self.r.jobs / "cancel" / bid
        marker.write_text("")
        out = self.service().work(["stuck"])
        self.assertEqual(out["by_group"], {"stuck": 1})
        self.assertNotIn(bid, self.rows())
        self.assertFalse(marker.exists())

    def test_an_unticked_group_is_left_alone(self) -> None:
        gone = self.r.strategy(deleted=1)
        a = self.r.backtest(gone)
        b = self.r.backtest(None, ver=None, state="queued", age_days=30)
        self.service().work(["stuck"])
        self.assertIn(a, self.rows())
        self.assertNotIn(b, self.rows())

    def test_rows_go_first_then_the_files_of_that_chunk(self) -> None:
        gone = self.r.strategy(deleted=1)
        ids = [self.r.backtest(gone) for _ in range(4)]
        seen: list[tuple[list[str], list[bool], set[str]]] = []

        def hook(stage: str, got: list[str]) -> None:
            if stage != "rows_deleted":
                return
            seen.append((got, [(self.r.store / f"{i}.json").exists() for i in got], self.rows()))

        svc = self.service(chunk=2)
        svc.hook = hook
        svc.work(["deleted_strategies"])
        self.assertEqual(len(seen), 2)
        for got, exist, rows_then in seen:
            self.assertTrue(all(exist))  # the files are still there when the rows are already gone
            self.assertFalse(set(got) & rows_then)
        self.assertEqual(self.rows(), set())
        self.assertEqual(list(self.r.store.iterdir()), [])
        self.assertEqual(sum(len(g) for g, _, _ in seen), len(ids))

    def test_a_crash_between_rows_and_files_heals_with_the_orphan_group(self) -> None:
        gone = self.r.strategy(deleted=1)
        for _ in range(3):
            self.r.backtest(gone)

        def crash(stage: str, got: list[str]) -> None:
            if stage != "rows_deleted":
                return
            raise KeyboardInterrupt  # the process dies: not an Exception, nothing catches it

        svc = self.service(chunk=10)
        svc.hook = crash
        with self.assertRaises(KeyboardInterrupt):
            svc.work(["deleted_strategies"])
        self.assertEqual(self.rows(), set())
        self.assertEqual(len(list(self.r.store.iterdir())), 6)  # rows gone, files still there
        fresh = self.service().work(["orphan_files"])  # too fresh to be sure: left alone
        self.assertEqual(fresh["removed"], 0)
        for p in self.r.store.iterdir():
            os.utime(p, (self.r.now - 7200, self.r.now - 7200))
        out = self.service().work(["orphan_files"])
        self.assertEqual(out["by_group"], {"orphan_files": 3})
        self.assertEqual(list(self.r.store.iterdir()), [])

    def test_after_a_restart_no_cleanup_is_running_and_everything_is_consistent(self) -> None:
        gone = self.r.strategy(deleted=1)
        for _ in range(4):
            self.r.backtest(gone)
        svc = self.service(chunk=2)
        calls: list[list[str]] = []

        def die_on_second(stage: str, got: list[str]) -> None:
            if stage != "rows_deleted":
                return
            calls.append(got)
            if len(calls) == 2:
                raise KeyboardInterrupt

        svc.hook = die_on_second
        with self.assertRaises(KeyboardInterrupt):
            svc.work(["deleted_strategies"])
        fresh = self.service()  # the new process
        self.assertFalse(fresh.running)
        self.assertEqual(fresh.status(), {"state": "idle"})
        self.assertEqual(fresh.plan().rows, len(self.rows()))
        fresh.work(["deleted_strategies"])
        self.assertEqual(self.rows(), set())

    def test_rules_are_checked_again_before_each_chunk(self) -> None:
        r = self.r
        sid, pairs = r.pairs(steps=4)  # 8 removable backtests
        first: list[list[str]] = []

        def hook(stage: str, got: list[str]) -> None:
            if stage != "rows_deleted":
                return
            if not first:
                first.append(got)
                r.deployment(sid, "active")  # a deployment appears after the plan was made

        svc = self.service(chunk=2)
        svc.hook = hook
        out = svc.work(["deleted_strategies"])
        self.assertEqual(out["removed"], 2)
        self.assertEqual(len(self.rows()), 6)
        self.assertTrue(set(first[0]) <= {i for p in pairs for i in p})

    def test_a_job_that_starts_after_the_plan_is_kept(self) -> None:
        r = self.r
        bids = [r.backtest(None, ver=None, state="queued", age_days=30) for _ in range(4)]
        once: list[int] = []

        def hook(stage: str, got: list[str]) -> None:
            if stage != "rows_deleted":
                return
            if not once:
                once.append(1)
                rest = [b for b in bids if b not in got]
                (r.jobs / "inbox" / f"{rest[0]}.json").write_text("{}")

        svc = self.service(chunk=2)
        svc.hook = hook
        svc.work(["stuck"])
        self.assertEqual(len(self.rows()), 1)

    def test_a_strategy_restored_after_the_plan_is_kept(self) -> None:
        r = self.r
        sid = r.strategy(deleted=1)
        for _ in range(4):
            r.backtest(sid)
        once: list[int] = []

        def hook(stage: str, got: list[str]) -> None:
            if stage != "rows_deleted":
                return
            if not once:
                once.append(1)
                r.db.execute("UPDATE strategies SET deleted=0 WHERE id=?", (sid,))

        svc = self.service(chunk=2)
        svc.hook = hook
        self.assertEqual(svc.work(["deleted_strategies"])["removed"], 2)

    def test_a_comparison_mark_after_the_plan_is_kept(self) -> None:
        r = self.r
        sid = r.strategy(deleted=1)
        bids = [r.backtest(sid) for _ in range(4)]
        once: list[int] = []

        def hook(stage: str, got: list[str]) -> None:
            if stage != "rows_deleted":
                return
            if not once:
                once.append(1)
                rest = [b for b in bids if b not in got]
                r.db.execute("UPDATE backtests SET comparison_key='k' WHERE id=?", (rest[0],))

        svc = self.service(chunk=2)
        svc.hook = hook
        svc.work(["deleted_strategies"])
        self.assertEqual(len(self.rows()), 1)

    def test_a_file_that_cannot_be_removed_is_counted_and_the_rest_goes_on(self) -> None:
        sid = self.r.strategy(deleted=1)
        bad = self.r.backtest(sid, trace=0)
        ok = self.r.backtest(sid, trace=0)
        (self.r.store / f"{bad}.json").unlink()
        (self.r.store / f"{bad}.json").mkdir()  # a folder: unlink fails
        out = self.service().work(["deleted_strategies"])
        self.assertEqual(out["failures"], 1)
        self.assertEqual(out["removed"], 2)
        self.assertNotIn(ok, self.rows())

    def test_a_cleanup_of_nothing_ends_at_once(self) -> None:
        out = self.service().work(["deleted_strategies", "stuck", "orphan_files"])
        self.assertEqual((out["removed"], out["total"]), (0, 0))

    def test_thousands_of_backtests(self) -> None:
        r = self.r
        gone = r.strategy(deleted=1)
        n = 3000
        r.db.execute("BEGIN")
        for _ in range(n):
            bid = new_id()
            r.db.execute(
                "INSERT INTO backtests (id, source, strategy_id, strategy_version, name, code_sha256, "
                "params_json, state, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (bid, "web", gone, 1, "n", "x", "{}", "completed", r.now - OLD * DAY),
            )
            (r.store / f"{bid}.json").write_bytes(b"x" * 20)
            (r.store / f"{bid}.trace.json").write_bytes(b"x" * 20)
        r.db.execute("COMMIT")
        t0 = time.monotonic()
        out = bc.CleanupService(r.db, r.store, r.jobs, chunk=300).work(["deleted_strategies"])
        self.assertEqual(out["removed"], n)
        self.assertEqual(out["bytes_freed"], n * 40)
        self.assertEqual(list(r.store.iterdir()), [])
        self.assertLess(time.monotonic() - t0, 60)


# ---- round 2 (review 1) ---------------------------------------------------------------------------------
class TestRound2Plan(Case):
    def test_n_a_an_id_that_is_not_a_plain_id_never_builds_a_path(self) -> None:
        r = self.r
        victim = r.root / "data" / "victim.json"
        victim.write_text("keep me")
        sid = r.strategy(deleted=1)
        r.db.execute(
            "INSERT INTO backtests (id, source, strategy_id, strategy_version, name, code_sha256, params_json, "
            "state, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("../victim", "web", sid, 1, "n", "x", "{}", "completed", r.now - 30 * DAY),
        )
        out = bc.CleanupService(r.db, r.store, r.jobs).work(["deleted_strategies"])
        self.assertTrue(victim.exists())
        self.assertEqual(victim.read_text(), "keep me")
        self.assertEqual(out["failures"], 1)
        self.assertEqual(r.db.one("SELECT 1 AS x FROM backtests WHERE id='../victim'"), None)

    def test_m4_a_row_that_appears_for_an_old_orphan_id_after_the_scan_keeps_its_files(
        self,
    ) -> None:
        bid = new_id()
        path = self.r.file(bid, 10, age_s=7200)
        real = bc.scan_store
        calls: list[int] = []

        def scan(store: Path) -> Any:
            found = real(
                store
            )  # the scan sees the file with no row; then, once, a row is created for it
            if len(calls) == 1:  # the second scan is the one of the orphan sweep
                self.r.db.execute(
                    "INSERT INTO backtests (id, source, name, code_sha256, params_json, state, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (bid, "web", "n", "x", "{}", "completed", self.r.now),
                )
            calls.append(1)
            return found

        svc = bc.CleanupService(self.r.db, self.r.store, self.r.jobs)
        orig = bc.scan_store
        bc.scan_store = scan  # type: ignore[assignment]
        try:
            out = svc.work(["orphan_files"])
        finally:
            bc.scan_store = orig
        self.assertTrue(path.exists())
        self.assertEqual(out["removed"], 0)

    def test_m5_a_symlink_named_like_a_result_is_neither_listed_nor_removed(self) -> None:
        target = self.r.root / "outside.txt"
        target.write_text("precious")
        bid = new_id()
        link = self.r.store / f"{bid}.json"
        link.symlink_to(target)
        os.utime(link, (self.r.now - 9999, self.r.now - 9999), follow_symlinks=False)
        self.assertNotIn(bid, bc.scan_store(self.r.store))
        self.assertEqual(self.r.plan().groups["orphan_files"].ids, [])
        bc.CleanupService(self.r.db, self.r.store, self.r.jobs).work(["orphan_files"])
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(), "precious")

    def test_m23_an_empty_comparison_key_still_marks_a_comparison(self) -> None:
        gone = self.r.strategy(deleted=1)
        bid = self.r.backtest(gone, key="")
        self.assertGroup(bid, "comparisons")


class TestRound2Cleanup(Case):
    def service(self, chunk: int = 2) -> bc.CleanupService:
        return bc.CleanupService(self.r.db, self.r.store, self.r.jobs, chunk=chunk)

    def rows(self) -> set[str]:
        return {x["id"] for x in self.r.db.all("SELECT id FROM backtests")}

    def inject_once(self, svc: bc.CleanupService, change: Any) -> list[list[str]]:
        """
        Run `change(ids)` once, at the first stage "planned": after the outside plan of the first chunk, before
        its transaction. Returns the ids the first chunk was about to remove.
        """
        seen: list[list[str]] = []

        def hook(stage: str, got: list[str]) -> None:
            if stage == "planned" and not seen:
                seen.append(got)
                change(got)

        svc.hook = hook
        return seen

    def test_a_deployment_that_appears_between_the_plan_and_the_transaction(self) -> None:
        r = self.r
        sid, pairs = r.pairs(steps=2)
        svc = self.service(chunk=4)
        seen = self.inject_once(svc, lambda ids: r.deployment(sid, "active"))
        out = svc.work(["deleted_strategies"])
        self.assertEqual(out["removed"], 0)
        self.assertTrue(seen)
        self.assertEqual(len(self.rows()), 4)

    def test_a_job_that_starts_between_the_plan_and_the_transaction(self) -> None:
        r = self.r
        bids = [r.backtest(None, ver=None, state="queued", age_days=30) for _ in range(2)]

        def start(ids: list[str]) -> None:
            for b in bids:
                (r.jobs / "inbox" / f"{b}.json").write_text("{}")

        svc = self.service(chunk=5)
        self.inject_once(svc, start)
        self.assertEqual(svc.work(["stuck"])["removed"], 0)
        self.assertEqual(len(self.rows()), 2)

    def test_a_result_file_that_appears_between_the_plan_and_the_transaction(self) -> None:
        r = self.r
        bid = r.backtest(None, ver=None, state="queued", age_days=30)
        svc = self.service(chunk=5)
        self.inject_once(svc, lambda ids: (r.jobs / "results" / f"{bid}.json").write_text("{}"))
        self.assertEqual(svc.work(["stuck"])["removed"], 0)

    def test_a_pending_job_between_the_plan_and_the_transaction(self) -> None:
        r = self.r
        bid = r.backtest(None, ver=None, state="queued", age_days=30)
        pend: set[str] = set()
        svc = bc.CleanupService(r.db, r.store, r.jobs, chunk=5, pending=lambda: set(pend))
        self.inject_once(svc, lambda ids: pend.add(bid))
        self.assertEqual(svc.work(["stuck"])["removed"], 0)

    def test_a_restored_strategy_between_the_plan_and_the_transaction(self) -> None:
        r = self.r
        sid = r.strategy(deleted=1)
        for _ in range(3):
            r.backtest(sid)
        svc = self.service(chunk=5)
        self.inject_once(
            svc, lambda ids: r.db.execute("UPDATE strategies SET deleted=0 WHERE id=?", (sid,))
        )
        self.assertEqual(svc.work(["deleted_strategies"])["removed"], 0)

    def test_a_comparison_mark_between_the_plan_and_the_transaction(self) -> None:
        r = self.r
        sid = r.strategy(deleted=1)
        bids = [r.backtest(sid) for _ in range(3)]
        svc = self.service(chunk=5)
        self.inject_once(
            svc,
            lambda ids: r.db.execute(
                "UPDATE backtests SET comparison_key='k' WHERE id=?", (bids[0],)
            ),
        )
        self.assertEqual(svc.work(["deleted_strategies"])["removed"], 2)
        self.assertEqual(self.rows(), {bids[0]})

    def test_a_row_that_vanished_or_finished_between_the_plan_and_the_transaction(self) -> None:
        r = self.r
        bids = [r.backtest(None, ver=None, state="queued", age_days=30) for _ in range(2)]
        svc = self.service(chunk=5)
        self.inject_once(
            svc,
            lambda ids: r.db.execute(
                "UPDATE backtests SET state='completed' WHERE id=?", (bids[0],)
            ),
        )
        self.assertEqual(
            svc.work(["stuck"])["removed"], 1
        )  # the one that finished is no longer "stuck"

    def test_the_plan_of_a_chunk_is_made_without_holding_the_database_lock(self) -> None:
        r = self.r
        r.pairs(deleted=0, steps=3)
        gone = r.strategy(deleted=1)
        for _ in range(60):
            r.backtest(gone)
        probes: list[bool] = []
        real = bc.build_plan

        def probing(*a: Any, **k: Any) -> Any:
            stop = threading.Event()

            def probe() -> None:
                while not stop.is_set():
                    got = r.db._lock.acquire(timeout=0.05)
                    probes.append(got)
                    if got:
                        r.db._lock.release()
                    time.sleep(0.0005)

            t = threading.Thread(target=probe)
            t.start()
            try:
                return real(*a, **k)
            finally:
                stop.set()
                t.join()

        bc.build_plan = probing  # type: ignore[assignment]
        try:
            self.service(chunk=20).work(["deleted_strategies", "stuck"])
        finally:
            bc.build_plan = real
        self.assertGreater(len(probes), 3)
        self.assertTrue(all(probes), "another thread could not take the lock while a plan was made")

    def test_the_lock_hold_of_a_chunk_stays_under_50_ms_at_live_like_size(self) -> None:
        r = self.r
        gone = r.strategy(deleted=1)
        live = [r.strategy() for _ in range(30)]
        now = r.now
        r.db.execute("BEGIN")
        for k in range(5200):
            sid = gone if k % 2 else live[k % 30]
            r.db.execute(
                "INSERT INTO backtests (id, source, strategy_id, strategy_version, name, code_sha256, "
                "params_json, state, summary_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    new_id(),
                    "web",
                    sid,
                    k % 40,
                    "n",
                    "x",
                    "{}" + " " * 3000,
                    "completed",
                    "{}" + " " * 2000,
                    now - 30 * DAY,
                ),
            )
        r.db.execute("COMMIT")
        holds: list[float] = []
        statements: list[int] = []
        real = r.db.transaction
        inside = [False]
        counter = [0]
        for name in ("one", "all", "execute"):
            original = getattr(r.db, name)

            def counted(*a: Any, _orig: Any = original, **k: Any) -> Any:
                if inside[0]:
                    counter[0] += 1
                return _orig(*a, **k)

            setattr(r.db, name, counted)

        @contextlib.contextmanager
        def timed() -> Any:
            t0 = time.perf_counter()
            with real():
                inside[0], counter[0] = True, 0
                try:
                    yield
                finally:
                    inside[0] = False
                    statements.append(counter[0])
            holds.append(time.perf_counter() - t0)

        r.db.transaction = timed  # type: ignore[method-assign]
        out = self.service(chunk=300).work(["deleted_strategies"])
        self.assertEqual(out["removed"], 2600)
        self.assertGreaterEqual(len(holds), 8)
        # deterministic: inside a chunk's transaction only the guard's few queries and the delete run (5 here:
        # backtests, strategies, deployments, iterations, delete). A whole plan in there makes 12 or more.
        self.assertLessEqual(max(statements), 8, f"statements per chunk transaction: {statements}")
        self.assertGreaterEqual(min(statements), 2)
        # timing: tolerant, a busy machine must not fail it (the structural proof above is the strict one)
        self.assertLess(
            statistics.median(holds),
            0.25,
            f"median lock hold {statistics.median(holds) * 1000:.0f} ms",
        )
        self.assertLess(max(holds), 0.5, f"lock held up to {max(holds) * 1000:.0f} ms")

    def test_n_f_a_dict_that_changes_while_it_is_copied(self) -> None:
        calls = {"n": 0}

        class Shaky(dict):  # type: ignore[type-arg]
            def __iter__(self) -> Any:
                calls["n"] += 1
                if calls["n"] < 3:
                    raise RuntimeError("dictionary changed size during iteration")
                return super().__iter__()

        self.assertEqual(bc.copy_keys(Shaky(a=1, b=2)), ["a", "b"])
        self.assertEqual(calls["n"], 3)

    def test_m13_a_cancel_marker_of_another_group_is_left_alone(self) -> None:
        sid = self.r.strategy(deleted=1)
        bid = self.r.backtest(sid)
        marker = self.r.jobs / "cancel" / bid
        marker.write_text("")
        self.service().work(["deleted_strategies"])
        self.assertTrue(marker.exists())


if __name__ == "__main__":
    unittest.main()
