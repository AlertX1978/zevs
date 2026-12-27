"""
`/api/monitor/tab-layouts` (Patch D75): the layouts of the Monitor's strategy tabs, stored per PLATFORM strategy id plus
one shared layout. Login on every route, CSRF on every mutation, strict validation (unknown keys, limits, null, `fit` on a
chart, a chart without a slot, a coin in a chart, more than 24 blocks, 32 KB), a cap on the number of own layouts, an
atomic "save for all strategies" and a table that is new and leaves `monitor_layouts` alone.
"""

from __future__ import annotations

import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from platform_api import layouts, tab_layouts
from platform_api.db import Database

from .helpers import Env, logged_in_env

URL = "/api/monitor/tab-layouts"
SHARED = f"{URL}/shared"
GHOST = "00000000-0000-4000-8000-000000000000"


def chart(pid: str = "c1", **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": pid,
        "kind": "chart",
        "slot": 0,
        "interval": "1-MINUTE",
        "chart": "candles",
        "volume": True,
        "x": 0,
        "y": 0,
        "w": 12,
        "h": 33,
    }
    return {**base, **over}


def info(kind: str = "orders", **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": kind,
        "kind": kind,
        "x": 0,
        "y": 33,
        "w": 24,
        "h": 30,
        "fit": True,
    }
    return {**base, **over}


def spec(*panels: dict[str, Any], **over: Any) -> dict[str, Any]:
    return {"version": 1, "compact": True, "panels": list(panels) if panels else [chart()], **over}


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.db = self.env.app.state.platform.db

    def strategy(self, name: str = "S") -> str:
        return self.db.create_strategy(name)

    def put(self, sid: str, sp: Any = None, **kw: Any) -> Any:
        return self.c.put(
            f"{URL}/{sid}", json={"spec": spec() if sp is None else sp}, headers=self.env.mh, **kw
        )

    def shared(self, sp: Any = None, **extra: Any) -> Any:
        body = {"spec": spec() if sp is None else sp, **extra}
        return self.c.put(SHARED, json=body, headers=self.env.mh)

    def audit_actions(self) -> list[str]:
        return [e["action"] for e in self.c.get("/api/audit").json()["entries"]]


class TestAuth(unittest.TestCase):
    def test_login_required_for_every_route(self) -> None:
        env = Env()
        self.addCleanup(env.close)
        c = env.client
        for call in (
            lambda: c.delete(SHARED),
            lambda: c.get(f"{URL}/{GHOST}"),
            lambda: c.put(f"{URL}/{GHOST}", json={"spec": spec()}),
            lambda: c.delete(f"{URL}/{GHOST}"),
            lambda: c.put(SHARED, json={"spec": spec()}),
        ):
            self.assertEqual(call().status_code, 401)

    def test_mutations_need_csrf_and_origin(self) -> None:
        env = logged_in_env()
        self.addCleanup(env.close)
        c = env.client
        sid = env.app.state.platform.db.create_strategy("S")
        for call in (
            lambda h: c.put(f"{URL}/{sid}", json={"spec": spec()}, headers=h),
            lambda h: c.delete(f"{URL}/{sid}", headers=h),
            lambda h: c.put(SHARED, json={"spec": spec()}, headers=h),
            lambda h: c.delete(SHARED, headers=h),
        ):
            self.assertEqual(call({}).status_code, 403)
            self.assertEqual(call({"Origin": "http://localhost"}).status_code, 403)  # no CSRF token
        self.assertEqual(c.get(f"{URL}/{sid}").json()["own"], None)  # nothing was written


class TestRoundTrip(Case):
    def test_nothing_stored_is_all_empty(self) -> None:
        sid = self.strategy()
        body = self.c.get(f"{URL}/{sid}").json()
        self.assertEqual(body["own"], None)
        self.assertEqual(body["shared"], None)
        self.assertEqual(body["own_count"], 0)
        self.assertEqual(body["max_own_layouts"], tab_layouts.MAX_STRATEGY_LAYOUTS)

    def test_own_layout_round_trip_and_replace(self) -> None:
        sid = self.strategy()
        sp = spec(chart(), chart("c2", slot=1, x=12), info("orders"), info("events", y=63))
        r = self.put(sid, sp)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            r.json()["own"]["spec"], sp
        )  # absent keys stay absent, present ones come back as sent
        self.assertFalse(r.json()["own"]["invalid"])
        again = self.c.get(f"{URL}/{sid}").json()
        self.assertEqual(again["own"]["spec"], sp)
        self.assertEqual(again["own_count"], 1)
        newer = spec(chart(slot=2))
        self.assertEqual(self.put(sid, newer).status_code, 200)
        self.assertEqual(self.c.get(f"{URL}/{sid}").json()["own"]["spec"], newer)
        self.assertEqual(self.c.get(f"{URL}/{sid}").json()["own_count"], 1)

    def test_another_strategy_does_not_see_it(self) -> None:
        a, b = self.strategy("A"), self.strategy("B")
        self.put(a)
        self.assertIsNone(self.c.get(f"{URL}/{b}").json()["own"])
        self.assertEqual(self.c.get(f"{URL}/{b}").json()["own_count"], 1)

    def test_remove_own_layout_and_a_second_remove_is_not_found(self) -> None:
        sid = self.strategy()
        self.put(sid)
        r = self.c.delete(f"{URL}/{sid}", headers=self.env.mh)
        self.assertEqual(r.status_code, 204)
        self.assertIsNone(self.c.get(f"{URL}/{sid}").json()["own"])
        self.assertEqual(self.c.delete(f"{URL}/{sid}", headers=self.env.mh).status_code, 404)

    def test_shared_layout_is_seen_by_every_strategy(self) -> None:
        a, b = self.strategy("A"), self.strategy("B")
        sp = spec(info("pnl"))
        r = self.shared(sp)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["shared"]["spec"], sp)
        self.assertEqual(r.json()["removed_own"], 0)
        for sid in (a, b):
            self.assertEqual(self.c.get(f"{URL}/{sid}").json()["shared"]["spec"], sp)
        self.assertEqual(
            self.c.get(f"{URL}/{a}").json()["own_count"], 0
        )  # the shared one is not counted

    def test_shared_layout_can_be_stored_without_any_strategy(self) -> None:
        self.assertEqual(self.shared().status_code, 200)

    def test_audit_names_the_strategy_never_the_document(self) -> None:
        sid = self.strategy()
        self.put(sid)
        self.shared(replace_own=True)
        self.put(sid)
        self.c.delete(f"{URL}/{sid}", headers=self.env.mh)
        actions = self.audit_actions()
        for a in (
            "monitor_tab_layout_save",
            "monitor_tab_layout_shared",
            "monitor_tab_layout_delete",
        ):
            self.assertIn(a, actions)
        entries = self.c.get("/api/audit").json()["entries"]
        text = json.dumps([e for e in entries if e["action"].startswith("monitor_tab_layout")])
        self.assertNotIn("panels", text)
        self.assertIn(sid, text)


class TestRemoveShared(Case):
    def test_removing_the_shared_layout_leaves_the_own_layouts_and_the_old_table_alone(
        self,
    ) -> None:
        a, b = self.strategy("A"), self.strategy("B")
        own = spec(chart(slot=2))
        self.put(a, own)
        self.shared(spec(info("pnl")))
        self.assertEqual(self.c.delete(SHARED, headers=self.env.mh).status_code, 204)
        body = self.c.get(f"{URL}/{b}").json()
        self.assertIsNone(body["shared"])
        self.assertEqual(self.c.get(f"{URL}/{a}").json()["own"]["spec"], own)
        self.assertEqual(body["own_count"], 1)
        self.assertEqual(self.c.get("/api/monitor/layouts").json()["layouts"], [])
        self.assertIn("monitor_tab_layout_shared_delete", self.audit_actions())

    def test_a_second_removal_is_not_found(self) -> None:
        self.shared()
        self.assertEqual(self.c.delete(SHARED, headers=self.env.mh).status_code, 204)
        r = self.c.delete(SHARED, headers=self.env.mh)
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["error"], "not_found")

    def test_the_shared_layout_can_be_stored_again_after_the_removal(self) -> None:
        self.shared()
        self.c.delete(SHARED, headers=self.env.mh)
        self.assertEqual(self.shared(spec(info("events"))).status_code, 200)


class TestSoftDeletedStrategy(Case):
    def test_a_soft_deleted_strategy_can_still_have_a_layout(self) -> None:
        # a strategy that was deleted in the lab can still be deployed (and so have a tab): its layout stays saveable
        sid = self.strategy("Gone")
        self.db.execute("UPDATE strategies SET deleted=1 WHERE id=?", (sid,))
        self.assertEqual(self.put(sid).status_code, 200)
        self.assertIsNotNone(self.c.get(f"{URL}/{sid}").json()["own"])


class TestSharedForAll(Case):
    def test_replace_own_removes_every_own_layout_in_one_call(self) -> None:
        ids = [self.strategy(f"S{i}") for i in range(3)]
        for sid in ids:
            self.put(sid)
        self.assertEqual(self.c.get(f"{URL}/{ids[0]}").json()["own_count"], 3)
        sp = spec(info("positions"))
        r = self.shared(sp, replace_own=True)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["removed_own"], 3)
        self.assertEqual(r.json()["own_count"], 0)
        for sid in ids:
            body = self.c.get(f"{URL}/{sid}").json()
            self.assertIsNone(body["own"])
            self.assertEqual(body["shared"]["spec"], sp)

    def test_without_replace_own_the_own_layouts_stay(self) -> None:
        sid = self.strategy()
        self.put(sid)
        r = self.shared(replace_own=False)
        self.assertEqual(r.json()["removed_own"], 0)
        self.assertIsNotNone(self.c.get(f"{URL}/{sid}").json()["own"])

    def test_a_refused_shared_layout_changes_nothing(self) -> None:
        sid = self.strategy()
        self.put(sid)
        good = spec(info("pnl"))
        self.shared(good)
        r = self.shared(
            spec(chart(fit=True)), replace_own=True
        )  # invalid: nothing is removed, nothing replaced
        self.assertEqual(r.status_code, 422)
        body = self.c.get(f"{URL}/{sid}").json()
        self.assertIsNotNone(body["own"])
        self.assertEqual(body["shared"]["spec"], good)

    def test_the_shared_write_and_the_removal_are_one_transaction(self) -> None:
        sid = self.strategy()
        self.put(sid)
        store = tab_layouts.TabLayoutStore(self.db)
        real = store._upsert

        def boom(scope: str, text: str) -> None:
            real(scope, text)
            raise RuntimeError("disk full")

        store._upsert = boom  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            store.put_shared(tab_layouts.TabSpec.model_validate(spec()), replace_own=True)
        self.assertIsNone(store.shared())  # rolled back together
        self.assertEqual(store.own_count(), 1)

    def test_the_layouts_of_the_all_tab_are_not_touched(self) -> None:
        sid = self.strategy()
        before = self.c.post(
            "/api/monitor/layouts",
            json={"name": "Keep", "spec": {"version": 3, "panels": []}},
            headers=self.env.mh,
        ).json()
        self.put(sid)
        self.shared(replace_own=True)
        self.c.delete(f"{URL}/{sid}", headers=self.env.mh)
        after = self.c.get("/api/monitor/layouts").json()["layouts"]
        self.assertEqual(after, [before])


class TestRefusals(Case):
    def refused(self, sp: Any, code: int = 422) -> Any:
        sid = self.strategy(f"S{id(sp)}")
        r = self.put(sid, sp)
        self.assertEqual(r.status_code, code, r.text)
        self.assertIsNone(self.c.get(f"{URL}/{sid}").json()["own"])
        return r

    def test_unknown_strategy_and_malformed_ids(self) -> None:
        self.assertEqual(self.put(GHOST).status_code, 404)  # a well-formed id that is no strategy
        self.assertEqual(self.put(GHOST).json()["error"], "strategy_not_found")
        for bad in (
            "shared2",
            "x",
            "../x",
            "A" * 36,
            "AAAAAAAA-0000-4000-8000-000000000000",
            GHOST[:-1],
            GHOST + "0",
            "g" * 36,
        ):
            self.assertEqual(self.c.get(f"{URL}/{bad}").status_code, 404, bad)
            self.assertEqual(
                self.c.put(f"{URL}/{bad}", json={"spec": spec()}, headers=self.env.mh).status_code,
                404,
                bad,
            )
            self.assertEqual(
                self.c.delete(f"{URL}/{bad}", headers=self.env.mh).status_code, 404, bad
            )

    def test_unknown_keys(self) -> None:
        self.refused({**spec(), "extra": 1})
        self.refused(spec(chart(extra=1)))
        self.refused(spec(info(extra=1)))
        r = self.put(self.strategy("T"), spec())
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            self.c.put(
                f"{URL}/{self.strategy('U')}",
                json={"spec": spec(), "name": "x"},
                headers=self.env.mh,
            ).status_code,
            422,
        )
        self.assertEqual(
            self.c.put(f"{URL}/{self.strategy('V')}", json={}, headers=self.env.mh).status_code, 422
        )
        self.assertEqual(
            self.c.put(SHARED, json={"spec": spec(), "other": 1}, headers=self.env.mh).status_code,
            422,
        )
        self.assertEqual(
            self.c.put(
                SHARED, json={"spec": spec(), "replace_own": "yes"}, headers=self.env.mh
            ).status_code,
            422,
        )

    def test_version(self) -> None:
        for v in (0, 2, 3, "1", 1.0, True, None):
            self.refused({"version": v, "panels": []})
        self.refused({"panels": []})

    def test_a_chart_names_a_slot_not_a_coin(self) -> None:
        self.refused(spec(chart(instrument_id="BTCUSDT-LINEAR.BYBIT")))
        bad = chart()
        del bad["slot"]
        self.refused(spec(bad))
        for slot in (-1, 20, "0", 1.5, True, None):
            self.refused(spec(chart(slot=slot)))
        self.assertEqual(self.put(self.strategy("ok"), spec(chart(slot=19))).status_code, 200)

    def test_chart_settings(self) -> None:
        for over in (
            {"interval": "2-MINUTE"},
            {"chart": "bars"},
            {"volume": 1},
            {"interval": None},
            {"fit": True},
            {"fit": False},
        ):
            self.refused(spec(chart(**over)))
        for key in ("interval", "chart", "volume"):
            bad = chart()
            del bad[key]
            self.refused(spec(bad))

    def test_a_chart_has_no_fit_and_an_info_block_has_no_chart_fields(self) -> None:
        self.refused(spec(info(slot=0)))
        self.refused(spec(info(interval="1-MINUTE")))
        self.refused(spec(info(chart="line")))
        self.refused(spec(info(volume=True)))
        self.refused(spec(info(fit=None)))
        self.refused(spec(info(fit=1)))
        self.refused(spec(info(fit="yes")))

    def test_only_the_blocks_a_strategy_tab_can_show(self) -> None:
        for kind in ("equity", "balances", "ledger", "sessions", "indicator", "chartx", ""):
            self.refused(spec(info(kind)))
        for kind in tab_layouts.TAB_INFO_KINDS:
            self.assertEqual(self.put(self.strategy(kind), spec(info(kind))).status_code, 200, kind)

    def test_kind_is_required_and_a_block_kind_is_single(self) -> None:
        bad = chart()
        del bad["kind"]
        self.refused(spec(bad))
        self.refused(spec(info("orders"), info("orders", id="o2", y=70)))
        self.refused(spec(chart(), chart()))  # the same id twice
        self.assertEqual(
            self.put(self.strategy("two"), spec(chart(), chart("c2", x=12))).status_code, 200
        )

    def test_box_limits(self) -> None:
        for over in (
            {"x": -1}, {"x": 21}, {"x": 13, "w": 12}, {"w": 3}, {"w": 25}, {"h": 5}, {"h": 181},
            {"y": 595, "h": 6 + 1}, {"y": -1}, {"x": 0.5}, {"w": "12"}, {"h": True},
        ):  # fmt: skip
            self.refused(spec(chart(**over)))
        edge = chart(x=20, w=4, y=594, h=6)
        self.assertEqual(self.put(self.strategy("edge"), spec(edge)).status_code, 200)

    def test_panel_ids(self) -> None:
        for pid in ("", "a b", "x" * 17, "é", "a/b", 5):
            self.refused(spec(chart(pid)))

    def test_compact(self) -> None:
        self.refused(spec(compact=None))
        self.refused(spec(compact="yes"))
        self.refused(spec(compact=1))
        self.assertEqual(self.put(self.strategy("c"), spec(compact=False)).status_code, 200)
        doc = {"version": 1, "panels": [chart()]}
        sid = self.strategy("absent")
        self.put(sid, doc)
        self.assertEqual(
            self.c.get(f"{URL}/{sid}").json()["own"]["spec"], doc
        )  # absent stays absent

    def test_at_most_24_blocks_and_32_kb(self) -> None:
        many = [chart(f"c{i}", slot=i % 20, x=(i % 2) * 12, y=(i // 2) * 8, h=8) for i in range(25)]
        self.refused(spec(*many))
        self.assertEqual(self.put(self.strategy("max"), spec(*many[:24])).status_code, 200)
        self.assertEqual(tab_layouts.MAX_SPEC_BYTES, 32 * 1024)
        self.assertEqual(tab_layouts.MAX_PANELS, 24)

    def test_the_size_limit_is_enforced(self) -> None:
        sp = tab_layouts.TabSpec.model_validate(spec(chart()))
        self.assertLess(len(json.dumps(tab_layouts.spec_doc(sp))), tab_layouts.MAX_SPEC_BYTES)
        old = tab_layouts.MAX_SPEC_BYTES
        try:
            tab_layouts.MAX_SPEC_BYTES = 50
            with self.assertRaises(ValueError):
                tab_layouts.TabSpec.model_validate(spec(chart(), chart("c2", x=12)))
        finally:
            tab_layouts.MAX_SPEC_BYTES = old

    def test_a_document_that_is_not_an_object(self) -> None:
        for bad in ([], "x", 5, None):
            sid = self.strategy(f"n{id(bad)}")
            self.assertEqual(
                self.c.put(f"{URL}/{sid}", json={"spec": bad}, headers=self.env.mh).status_code, 422
            )

    def test_validation_does_not_change_the_document(self) -> None:
        raw = spec(chart(), info())
        before = copy.deepcopy(raw)
        tab_layouts.TabSpec.model_validate(raw)
        self.assertEqual(raw, before)


class TestCap(Case):
    def test_at_most_the_cap_of_own_layouts_with_a_plain_error(self) -> None:
        old = tab_layouts.MAX_STRATEGY_LAYOUTS
        try:
            tab_layouts.MAX_STRATEGY_LAYOUTS = 3
            ids = [self.strategy(f"S{i}") for i in range(4)]
            for sid in ids[:3]:
                self.assertEqual(self.put(sid).status_code, 200)
            r = self.put(ids[3])
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["error"], "layout_limit")
            self.assertIn("shared layout", r.json()["message"])
            self.assertIsNone(self.c.get(f"{URL}/{ids[3]}").json()["own"])
            # a strategy that already has one can still replace it, and the shared layout is never counted
            self.assertEqual(self.put(ids[0], spec(chart(slot=3))).status_code, 200)
            self.assertEqual(self.shared().status_code, 200)
            # removing one makes room
            self.c.delete(f"{URL}/{ids[1]}", headers=self.env.mh)
            self.assertEqual(self.put(ids[3]).status_code, 200)
        finally:
            tab_layouts.MAX_STRATEGY_LAYOUTS = old

    def test_the_real_cap(self) -> None:
        self.assertEqual(tab_layouts.MAX_STRATEGY_LAYOUTS, 200)


class TestStoredDocuments(Case):
    def test_an_unreadable_row_is_listed_as_invalid_and_can_be_replaced(self) -> None:
        sid = self.strategy()
        self.db.execute(
            "INSERT INTO monitor_tab_layouts (scope, spec_json, updated_at) VALUES (?,?,1)",
            (sid, "{not json"),
        )
        self.db.execute(
            "INSERT INTO monitor_tab_layouts (scope, spec_json, updated_at) VALUES ('shared', ?, 1)",
            (json.dumps({"version": 9, "panels": []}),),
        )
        body = self.c.get(f"{URL}/{sid}").json()
        self.assertEqual(body["own"]["spec"], None)
        self.assertTrue(body["own"]["invalid"])
        self.assertTrue(body["shared"]["invalid"])
        self.assertEqual(self.put(sid).status_code, 200)
        self.assertFalse(self.c.get(f"{URL}/{sid}").json()["own"]["invalid"])

    def test_a_deeply_nested_document_does_not_crash_a_read(self) -> None:
        sid = self.strategy()
        self.db.execute(
            "INSERT INTO monitor_tab_layouts (scope, spec_json, updated_at) VALUES (?,?,1)",
            (sid, "[" * 5000 + "]" * 5000),
        )
        self.assertTrue(self.c.get(f"{URL}/{sid}").json()["own"]["invalid"])


class TestTable(unittest.TestCase):
    def test_the_table_is_new_idempotent_and_an_old_database_gains_it(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "p.db"
            old = sqlite3.connect(path)
            old.executescript(
                "CREATE TABLE strategies (id TEXT PRIMARY KEY, name TEXT);"
                "CREATE TABLE monitor_layouts (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, "
                "spec_json TEXT NOT NULL, is_default INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL);"
                "INSERT INTO monitor_layouts VALUES ('l1','Old','{\"version\":2,\"panels\":[]}',1,1,1);"
            )
            old.commit()
            old.close()
            for _ in range(3):
                db = Database(path)
                try:
                    tables = {
                        r["name"]
                        for r in db.all("SELECT name FROM sqlite_master WHERE type='table'")
                    }
                    self.assertIn("monitor_tab_layouts", tables)
                    self.assertEqual(tab_layouts.TabLayoutStore(db).own_count(), 0)
                finally:
                    db.close()
            db = Database(path)
            try:
                # the named layouts of the All tab are exactly as they were
                self.assertEqual(
                    db.one("SELECT * FROM monitor_layouts WHERE id='l1'"),
                    {
                        "id": "l1",
                        "name": "Old",
                        "spec_json": '{"version":2,"panels":[]}',
                        "is_default": 1,
                        "created_at": 1.0,
                        "updated_at": 1.0,
                    },
                )
                self.assertEqual(len(layouts.LayoutStore(db).list_all()), 1)
            finally:
                db.close()

    def test_the_columns_of_the_old_table_are_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db = Database(Path(d) / "p.db")
            try:
                cols = [r["name"] for r in db.all("PRAGMA table_info(monitor_layouts)")]
                self.assertEqual(
                    cols, ["id", "name", "spec_json", "is_default", "created_at", "updated_at"]
                )
                tcols = [r["name"] for r in db.all("PRAGMA table_info(monitor_tab_layouts)")]
                self.assertEqual(tcols, ["scope", "spec_json", "updated_at"])
            finally:
                db.close()

    def test_the_old_layout_routes_do_not_see_the_new_table(self) -> None:
        env = logged_in_env()
        self.addCleanup(env.close)
        sid = env.app.state.platform.db.create_strategy("S")
        env.client.put(f"{URL}/{sid}", json={"spec": spec()}, headers=env.mh)
        env.client.put(SHARED, json={"spec": spec()}, headers=env.mh)
        self.assertEqual(env.client.get("/api/monitor/layouts").json()["layouts"], [])


if __name__ == "__main__":
    unittest.main()
