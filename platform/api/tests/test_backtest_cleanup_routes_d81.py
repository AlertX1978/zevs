"""
Patch D81: the routes of the backtest cleanup (`GET /api/storage/backtests`, `POST /api/storage/backtests/cleanup`).

Summary shape, validation, sessions and CSRF, 409 while one runs, the audit entry, the status the page
polls and the event loop staying free while thousands of backtests go.
"""

from __future__ import annotations

import json
import threading
import time
import unittest
from typing import Any
from unittest import mock

from platform_api import backtest_cleanup as bc
from platform_api.db import new_id

from .helpers import ORIGIN, Env, logged_in_env
from .test_api import golden_graph

SUMMARY = "/api/storage/backtests"
CLEANUP = "/api/storage/backtests/cleanup"
DAY = 86400.0
OK_BODY = {"groups": ["stuck"], "expected": {"stuck": 0}}


class RouteCase(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.st = self.env.app.state.platform
        self.db = self.st.db
        self.store = self.st.backtests.store
        self.svc = self.env.app.state.backtest_cleanup

    # ---- data -----------------------------------------------------------------------------------
    def strategy(self, deleted: int = 0) -> str:
        sid = new_id()
        now = time.time()
        self.db.execute(
            "INSERT INTO strategies (id, name, created_at, updated_at, deleted) VALUES (?,?,?,?,?)",
            (sid, "s", now, now, deleted),
        )
        return sid

    def backtest(self, sid: str | None, *, state: str = "completed", age_days: float = 30) -> str:
        bid = new_id()
        self.db.execute(
            "INSERT INTO backtests (id, source, strategy_id, strategy_version, name, code_sha256, "
            "params_json, state, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (bid, "web", sid, 1, "n", "x", "{}", state, time.time() - age_days * DAY),
        )
        if state == "completed":
            (self.store / f"{bid}.json").write_bytes(b"x" * 100)
            (self.store / f"{bid}.trace.json").write_bytes(b"x" * 50)
        return bid

    def post(self, groups: list[str], expected: dict[str, int] | None = None) -> Any:
        if expected is None:  # what a page would confirm: the fresh counts
            plan = self.svc.plan()
            expected = {g: len(plan.groups[g].ids) for g in groups}
        return self.env.client.post(
            CLEANUP, json={"groups": groups, "expected": expected}, headers=self.env.mh
        )

    def wait_done(self, timeout: float = 60.0) -> dict[str, Any]:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            doc = self.env.client.get(SUMMARY).json()["cleanup"]
            if doc["state"] != "running":
                return doc  # type: ignore[no-any-return]
            time.sleep(0.05)
        self.fail("the cleanup did not finish")

    def audit(self) -> list[dict[str, Any]]:
        return [e for e in self.db.list_audit(500) if e["action"] == "backtest_cleanup"]


class TestSummary(RouteCase):
    def test_the_shape(self) -> None:
        gone = self.strategy(deleted=1)
        self.backtest(gone)
        self.backtest(self.strategy())
        r = self.env.client.get(SUMMARY)
        self.assertEqual(r.status_code, 200)
        doc = r.json()
        self.assertEqual(set(doc), {"totals", "groups", "cleanup"})
        self.assertEqual(doc["totals"], {"backtests": 2, "bytes": 300, "trace_bytes": 100})
        self.assertEqual(doc["groups"]["deleted_strategies"]["count"], 1)
        self.assertEqual(doc["groups"]["deleted_strategies"]["bytes"], 150)
        self.assertEqual(doc["groups"]["manual"]["count"], 1)
        self.assertEqual(doc["cleanup"], {"state": "idle"})
        self.assertNotIn("ids", json.dumps(doc))

    def test_reading_needs_a_session_and_nothing_else(self) -> None:
        r = self.env.client.get(SUMMARY)
        self.assertEqual(r.status_code, 200)
        anon = Env()
        self.addCleanup(anon.close)
        self.assertEqual(anon.client.get(SUMMARY).status_code, 401)

    def test_the_summary_changes_nothing(self) -> None:
        gone = self.strategy(deleted=1)
        bid = self.backtest(gone)
        self.env.client.get(SUMMARY)
        self.assertEqual(len(self.db.all("SELECT id FROM backtests")), 1)
        self.assertTrue((self.store / f"{bid}.json").exists())

    def test_the_route_is_not_swallowed_by_the_backtest_id_route(self) -> None:
        r = self.env.client.get("/api/backtests/storage")
        self.assertEqual(r.status_code, 404)  # that one is a job id
        self.assertEqual(self.env.client.get(SUMMARY).status_code, 200)


class TestStart(RouteCase):
    def test_a_cleanup_removes_and_reports(self) -> None:
        gone = self.strategy(deleted=1)
        ids = [self.backtest(gone) for _ in range(3)]
        keep = self.backtest(self.strategy())
        r = self.post(["deleted_strategies"])
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.json()["cleanup"]["state"], "running")
        done = self.wait_done()
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["removed"], 3)
        self.assertEqual(done["total"], 3)
        self.assertEqual(done["bytes_freed"], 450)
        self.assertEqual(done["by_group"], {"deleted_strategies": 3})
        left = {x["id"] for x in self.db.all("SELECT id FROM backtests")}
        self.assertEqual(left, {keep})
        for i in ids:
            self.assertFalse((self.store / f"{i}.json").exists())
        after = self.env.client.get(SUMMARY).json()
        self.assertEqual(after["totals"]["backtests"], 1)
        self.assertEqual(after["groups"]["deleted_strategies"]["count"], 0)

    def test_the_audit_entry(self) -> None:
        gone = self.strategy(deleted=1)
        for _ in range(2):
            self.backtest(gone)
        self.post(["deleted_strategies", "stuck"])
        self.wait_done()
        rows = self.audit()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["actor"], "user")
        d = rows[0]["detail"]
        self.assertEqual(d["groups_asked"], ["deleted_strategies", "stuck"])
        self.assertEqual(d["removed"], {"deleted_strategies": 2, "stuck": 0})
        self.assertEqual(d["removed_total"], 2)
        self.assertEqual(d["bytes_freed"], 300)
        self.assertEqual(d["failures"], 0)
        self.assertEqual(d["state"], "done")

    def test_the_groups_are_checked(self) -> None:
        for body in (
            {"groups": []},
            {"groups": ["deployed"]},
            {"groups": ["comparisons"]},
            {"groups": ["nonsense"]},
            {"groups": ["stuck"], "expected": {"stuck": 0}, "force": True},
            {},
            {"groups": "stuck"},
            {"groups": ["stuck"]},  # `expected` is required
            {"groups": ["stuck"], "expected": {}},
            {
                "groups": ["stuck", "deleted_strategies"],
                "expected": {"stuck": 0},
            },  # a figure for every group
            {"groups": ["stuck"], "expected": {"stuck": -1}},
            {"groups": ["stuck"], "expected": {"stuck": "many"}},
            {"groups": ["stuck"], "expected": {"deployed": 5, "stuck": 0}},
        ):
            r = self.env.client.post(CLEANUP, json=body, headers=self.env.mh)
            self.assertEqual(r.status_code, 422, body)
        self.assertEqual(self.audit(), [])

    def test_the_same_group_twice_is_read_once(self) -> None:
        gone = self.strategy(deleted=1)
        self.backtest(gone)
        self.post(["deleted_strategies", "deleted_strategies"])
        done = self.wait_done()
        self.assertEqual(done["groups"], ["deleted_strategies"])
        self.assertEqual(done["removed"], 1)

    def test_it_needs_a_session_and_the_csrf_token(self) -> None:
        gone = self.strategy(deleted=1)
        self.backtest(gone)
        no_csrf = self.env.client.post(CLEANUP, json=OK_BODY, headers=ORIGIN)
        self.assertEqual(no_csrf.status_code, 403)
        anon = Env()
        self.addCleanup(anon.close)
        r = anon.client.post(CLEANUP, json=OK_BODY, headers=ORIGIN)
        self.assertIn(r.status_code, (401, 403))
        self.assertEqual(len(self.db.all("SELECT id FROM backtests")), 1)
        self.assertEqual(self.audit(), [])

    def test_a_second_start_while_one_runs_answers_409(self) -> None:
        gone = self.strategy(deleted=1)
        for _ in range(6):
            self.backtest(gone)
        gate = threading.Event()
        entered = threading.Event()

        def hook(stage: str, ids: list[str]) -> None:
            entered.set()
            gate.wait(20)

        self.svc.hook = hook
        self.svc.chunk = 2
        self.assertEqual(self.post(["deleted_strategies"]).status_code, 202)
        self.assertTrue(entered.wait(20))
        second = self.post(["deleted_strategies"])
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json()["error"], "cleanup_running")
        mid = self.env.client.get(SUMMARY).json()["cleanup"]
        self.assertEqual(mid["state"], "running")
        self.assertEqual(mid["total"], 6)
        gate.set()
        self.assertEqual(self.wait_done()["removed"], 6)
        self.assertEqual(len(self.audit()), 1)
        self.assertEqual(
            self.post(["deleted_strategies"]).status_code, 202
        )  # and again once it ended
        self.wait_done()

    def test_the_plan_is_made_again_at_the_start_not_taken_from_the_page(self) -> None:
        gone = self.strategy(deleted=1)
        self.backtest(gone)
        self.env.client.get(SUMMARY)  # the page saw one
        self.backtest(gone)
        # the page's figure is only an upper bound: there are two now, so nothing is removed (see TestExpected)
        r = self.post(["deleted_strategies"], {"deleted_strategies": 1})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(len(self.db.all("SELECT id FROM backtests")), 2)
        self.post(["deleted_strategies"], {"deleted_strategies": 2})
        self.assertEqual(self.wait_done()["removed"], 2)

    def test_nothing_to_remove_ends_at_once(self) -> None:
        self.post(["deleted_strategies", "stuck", "orphan_files"])
        done = self.wait_done()
        self.assertEqual((done["state"], done["removed"], done["total"]), ("done", 0, 0))

    def test_a_failing_cleanup_ends_as_failed_with_an_audit_entry(self) -> None:
        self.backtest(self.strategy(deleted=1))
        with mock.patch.object(self.svc, "work", side_effect=RuntimeError("boom")):
            self.post(["deleted_strategies"])
            done = self.wait_done()
        self.assertEqual(done["state"], "failed")
        self.assertEqual(self.audit()[0]["detail"]["state"], "failed")
        self.assertFalse(self.svc.running)


class TestLoad(RouteCase):
    def test_thousands_of_backtests_go_and_the_loop_stays_free(self) -> None:
        gone = self.strategy(deleted=1)
        n = 3000
        now = time.time()
        self.db.execute("BEGIN")
        for _ in range(n):
            bid = new_id()
            self.db.execute(
                "INSERT INTO backtests (id, source, strategy_id, strategy_version, name, code_sha256, "
                "params_json, state, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (bid, "web", gone, 1, "n", "x", "{}", "completed", now - 30 * DAY),
            )
            (self.store / f"{bid}.json").write_bytes(b"x" * 20)
            (self.store / f"{bid}.trace.json").write_bytes(b"x" * 20)
        self.db.execute("COMMIT")
        self.assertEqual(self.post(["deleted_strategies"]).status_code, 202)
        slowest = 0.0
        polls = 0
        end = time.monotonic() + 120
        while time.monotonic() < end:
            t0 = time.monotonic()
            r = self.env.client.get("/api/auth/session")
            slowest = max(slowest, time.monotonic() - t0)
            self.assertEqual(r.status_code, 200)
            polls += 1
            if not self.svc.running:
                break
            time.sleep(0.01)
        done = self.wait_done()
        self.assertEqual(done["removed"], n)
        self.assertGreater(polls, 3)  # the page could ask while it worked
        self.assertLess(slowest, 3.0)
        self.assertEqual(list(self.store.iterdir()), [])


class TestCopiesKeepTheSameHash(RouteCase):
    def test_a_web_copy_keeps_the_graph_hash(self) -> None:
        graph = golden_graph("adx_trend_filter")
        made = self.env.client.post(
            "/api/strategies", json={"name": "orig", "graph": graph}, headers=self.env.mh
        )
        self.assertEqual(made.status_code, 201, made.text)
        sid = made.json()["id"]
        cur = self.env.client.get(f"/api/strategies/{sid}").json()
        graph = cur["version"]["graph"]
        sha = cur["version"]["graph_sha256"]
        self.assertTrue(sha)
        # the web copies the graph under a new name
        for name in ("orig (copy)", "another name"):
            copy = self.env.client.post(
                "/api/strategies",
                json={"name": name, "graph": {**graph, "name": name}},
                headers=self.env.mh,
            )
            self.assertEqual(copy.status_code, 201, copy.text)
            self.assertEqual(copy.json()["version"]["graph_sha256"], sha)


class TestExpected(RouteCase):
    """
    Review 1, N-c: `expected` is the count the owner confirmed. It is only an upper bound.
    """

    def three(self) -> list[str]:
        gone = self.strategy(deleted=1)
        return [self.backtest(gone) for _ in range(3)]

    def test_more_than_confirmed_is_refused_and_nothing_is_removed(self) -> None:
        self.three()
        r = self.post(["deleted_strategies"], {"deleted_strategies": 2})
        self.assertEqual(r.status_code, 409)
        body = r.json()
        self.assertEqual(body["error"], "plan_changed")
        self.assertEqual(body["counts"], {"deleted_strategies": 3})
        self.assertEqual(len(self.db.all("SELECT id FROM backtests")), 3)
        self.assertFalse(self.svc.running)
        self.assertEqual(self.audit(), [])
        self.assertEqual(
            [e for e in self.db.list_audit(50) if e["action"] == "backtest_cleanup_started"], []
        )

    def test_it_is_checked_for_every_chosen_group(self) -> None:
        self.three()
        self.backtest(None, state="queued")
        r = self.post(["deleted_strategies", "stuck"], {"deleted_strategies": 3, "stuck": 0})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["counts"], {"deleted_strategies": 3, "stuck": 1})

    def test_equal_proceeds(self) -> None:
        self.three()
        self.assertEqual(
            self.post(["deleted_strategies"], {"deleted_strategies": 3}).status_code, 202
        )
        self.assertEqual(self.wait_done()["removed"], 3)

    def test_smaller_proceeds_and_removes_what_is_there(self) -> None:
        self.three()
        self.assertEqual(
            self.post(["deleted_strategies"], {"deleted_strategies": 50}).status_code, 202
        )
        self.assertEqual(self.wait_done()["removed"], 3)

    def test_the_refusal_refreshes_what_the_page_reads(self) -> None:
        self.three()
        self.env.client.get(SUMMARY)  # cached: 3
        self.backtest(self.strategy(deleted=1))
        self.assertEqual(
            self.post(["deleted_strategies"], {"deleted_strategies": 3}).status_code, 409
        )
        doc = self.env.client.get(SUMMARY).json()
        self.assertEqual(doc["groups"]["deleted_strategies"]["count"], 4)

    def test_a_group_that_is_not_chosen_is_not_compared(self) -> None:
        self.three()
        self.backtest(None, state="queued")  # a stuck one the page did not know about
        self.assertEqual(
            self.post(["deleted_strategies"], {"deleted_strategies": 3, "stuck": 0}).status_code,
            202,
        )
        self.wait_done()

    def test_the_start_is_written_to_the_audit_log(self) -> None:
        self.three()
        self.post(["deleted_strategies"], {"deleted_strategies": 5})
        self.wait_done()
        rows = [e for e in self.db.list_audit(50) if e["action"] == "backtest_cleanup_started"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["actor"], "user")
        self.assertEqual(rows[0]["detail"]["groups_asked"], ["deleted_strategies"])
        self.assertEqual(rows[0]["detail"]["expected"], {"deleted_strategies": 5})
        self.assertEqual(rows[0]["detail"]["planned"], {"deleted_strategies": 3})
        self.assertEqual(len(self.audit()), 1)  # and the final entry as before


class TestSummaryCache(RouteCase):
    def counting(self) -> list[int]:
        calls: list[int] = []
        real = bc.build_plan

        def wrapper(*a: Any, **k: Any) -> Any:
            calls.append(1)
            return real(*a, **k)

        patcher = mock.patch.object(bc, "build_plan", wrapper)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_the_summary_is_kept_for_a_while_when_idle(self) -> None:
        calls = self.counting()
        for _ in range(3):
            self.assertEqual(self.env.client.get(SUMMARY).status_code, 200)
        self.assertEqual(len(calls), 1)

    def test_an_old_summary_is_made_again(self) -> None:
        calls = self.counting()
        self.env.client.get(SUMMARY)
        made, doc = self.svc._cache  # type: ignore[misc]
        self.svc._cache = (made - 3600, doc)
        self.env.client.get(SUMMARY)
        self.assertEqual(len(calls), 2)

    def test_a_get_during_a_running_cleanup_does_not_make_the_plan(self) -> None:
        gone = self.strategy(deleted=1)
        for _ in range(4):
            self.backtest(gone)
        self.env.client.get(SUMMARY)
        calls = self.counting()
        gate = threading.Event()
        entered = threading.Event()

        def hook(stage: str, ids: list[str]) -> None:
            entered.set()
            gate.wait(20)

        self.svc.hook = hook
        self.svc.chunk = 2
        self.assertEqual(
            self.post(["deleted_strategies"], {"deleted_strategies": 4}).status_code, 202
        )
        self.assertTrue(entered.wait(20))
        before = len(calls)
        for _ in range(5):
            doc = self.env.client.get(SUMMARY).json()
            self.assertEqual(doc["cleanup"]["state"], "running")
            self.assertEqual(
                doc["groups"]["deleted_strategies"]["count"], 4
            )  # the figures of the start
        self.assertEqual(len(calls), before)
        gate.set()
        self.wait_done()
        after = self.env.client.get(SUMMARY).json()  # finished: made again
        self.assertEqual(after["groups"]["deleted_strategies"]["count"], 0)


class TestSecondStartWhilePlanning(RouteCase):
    def test_a_second_post_while_the_first_is_still_making_its_plan_is_refused(self) -> None:
        gone = self.strategy(deleted=1)
        for _ in range(3):
            self.backtest(gone)
        entered = threading.Event()
        release = threading.Event()
        real = bc.build_plan
        calls: list[int] = []

        def slow(*a: Any, **k: Any) -> Any:
            calls.append(1)
            if len(calls) == 1:  # the plan of the first start
                entered.set()
                release.wait(20)
            return real(*a, **k)

        tasks: list[Any] = []
        real_create = asyncio_create_task_spy(tasks)
        body = {"groups": ["deleted_strategies"], "expected": {"deleted_strategies": 3}}
        results: list[Any] = []
        with mock.patch.object(bc, "build_plan", slow), real_create:
            t = threading.Thread(
                target=lambda: results.append(
                    self.env.client.post(CLEANUP, json=body, headers=self.env.mh)
                )
            )
            t.start()
            try:
                self.assertTrue(entered.wait(20))
                second = self.env.client.post(CLEANUP, json=body, headers=self.env.mh)
                self.assertEqual(second.status_code, 409)
                self.assertEqual(second.json()["error"], "cleanup_running")
            finally:  # a failing check must not leave the first request waiting
                release.set()
                t.join(30)
        self.assertEqual(results[0].status_code, 202)
        self.wait_done()
        self.assertEqual(len(tasks), 1)  # one task only, the second start made none
        self.assertEqual(
            len([e for e in self.db.list_audit(50) if e["action"] == "backtest_cleanup"]), 1
        )


def asyncio_create_task_spy(tasks: list[Any]) -> Any:
    """
    Records every task the cleanup module creates.
    """
    import asyncio

    real = asyncio.create_task

    def spy(coro: Any, **k: Any) -> Any:
        task = real(coro, **k)
        tasks.append(task)
        return task

    return mock.patch.object(bc.asyncio, "create_task", spy)


if __name__ == "__main__":
    unittest.main()
