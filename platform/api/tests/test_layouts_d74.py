"""
Patch D74: Monitor layout version 3 (24 columns, rows of 14 px, `fit` on info panels, `compact` on the layout).
Each version is validated with its own limits, a stored version 1 / 2 document stays readable exactly as it is and
is not rewritten when it is read, and the new settings exist in version 3 only.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from platform_api import layouts
from platform_api.db import Database

from .test_layouts import BTC, URL, LayoutCase, panel


def chart3(pid: str = "c1", **over: Any) -> dict[str, Any]:
    return panel(pid, **{"kind": "chart", "w": 12, "h": 33, **over})


def info3(kind: str = "pnl", pid: str | None = None, **over: Any) -> dict[str, Any]:
    return {"id": pid or kind, "kind": kind, "x": 0, "y": 40, "w": 24, "h": 30, **over}


def spec3(*panels: dict[str, Any], **top: Any) -> dict[str, Any]:
    return {"version": 3, "panels": list(panels) or [chart3()], **top}


def spec2(*panels: dict[str, Any]) -> dict[str, Any]:
    return {"version": 2, "panels": list(panels)}


class V3Case(LayoutCase):
    def rejected(self, sp: Any, name: str = "R") -> None:
        before = self.c.get(URL).json()["layouts"]
        r = self.post(name, sp)
        self.assertEqual(r.status_code, 422, f"{sp!r} -> {r.status_code} {r.text}")
        self.assertEqual(r.json()["error"], "validation_error")
        self.assertEqual(
            self.c.get(URL).json()["layouts"], before, "a rejected layout is not stored"
        )

    def stored(self, name: str, sp: Any) -> dict[str, Any]:
        r = self.post(name, sp)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()


class TestVersion3(V3Case):
    def test_the_current_limits(self) -> None:
        self.assertEqual(
            (layouts.GRID_COLS, layouts.MIN_W, layouts.MIN_H, layouts.MAX_H, layouts.MAX_ROWS),
            (24, 4, 6, 180, 600),
        )
        self.assertEqual(layouts.MAX_PANELS, 24)
        self.assertEqual(layouts.MAX_LAYOUTS, 50)
        self.assertEqual(layouts.MAX_SPEC_BYTES, 32 * 1024)
        self.assertEqual(layouts.LIMITS[3], layouts.V3_LIMITS)
        self.assertEqual(layouts.LIMITS[1], layouts.LIMITS[2])

    def test_a_version_3_layout_round_trips_with_fit_and_compact(self) -> None:
        sp = spec3(
            chart3("c1"),
            chart3("c2", x=12),
            info3("pnl", fit=False),
            info3("equity", y=70, h=45, fit=True),
            info3("orders", y=120),
            compact=False,
        )
        made = self.stored("Grid", sp)
        self.assertEqual(made["spec"], sp)
        self.assertEqual(self.c.get(f"{URL}/{made['id']}").json()["spec"], sp)
        self.assertIs(made["spec"]["compact"], False)
        self.assertEqual(
            [p.get("fit") for p in made["spec"]["panels"]], [None, None, False, True, None]
        )

    def test_absent_settings_stay_absent(self) -> None:
        made = self.stored("Plain", spec3(info3("pnl")))
        self.assertNotIn("compact", made["spec"])
        self.assertNotIn("fit", made["spec"]["panels"][0])

    def test_version_3_boxes(self) -> None:
        # inside the 24 columns, 600 rows, widths from 4, heights 6..180
        edge = spec3(
            panel("a", kind="chart", x=20, w=4, y=594, h=6),
            panel("b", kind="chart", x=0, w=24, y=0, h=180),
        )
        self.assertEqual(self.post("edge", edge).status_code, 201)
        for over in (
            {"x": 13, "w": 12},  # x + w > 24
            {"x": 21, "w": 4},
            {"x": 25},
            {"x": -1},
            {"w": 3},
            {"w": 25},
            {"h": 5},
            {"h": 181},
            {"y": 595, "h": 6},  # y + h > 600
            {"y": 601},
            {"x": 1.5},
            {"w": "12"},
            {"h": True},
        ):
            self.rejected(spec3(chart3(**over)))
            self.rejected(spec3(info3("pnl", **over)))

    def test_x_plus_w_beyond_the_columns_is_refused(self) -> None:
        self.rejected(spec3(chart3(x=14)))  # 14 + 12 = 26
        self.rejected(spec3(info3("pnl", x=12, w=13)))
        self.assertEqual(self.post("ok", spec3(chart3(x=12))).status_code, 201)

    def test_fit_is_for_info_panels_only(self) -> None:
        self.rejected(spec3(chart3(fit=True)))
        self.rejected(spec3(chart3(fit=False)))
        self.rejected(spec3(panel("p1", w=12, h=33, fit=True)))  # a chart with no kind named
        self.rejected(spec3(info3("pnl", fit="yes")))
        self.rejected(spec3(info3("pnl", fit=1)))
        self.rejected(spec3(info3("pnl", fit=None)))
        self.assertEqual(self.post("a", spec3(info3("pnl", fit=True))).status_code, 201)
        self.assertEqual(self.post("b", spec3(info3("pnl", fit=False))).status_code, 201)

    def test_compact_is_a_boolean_and_not_null(self) -> None:
        for bad in ("yes", 1, 0, None, [], {}):
            self.rejected(spec3(compact=bad))
        self.assertEqual(self.post("on", spec3(compact=True)).status_code, 201)
        self.assertEqual(self.post("off", spec3(compact=False)).status_code, 201)

    def test_unknown_fields_are_refused(self) -> None:
        self.rejected(spec3(extra=1))
        self.rejected(spec3(chart3(script="x")))
        self.rejected(spec3(info3("pnl", height=3)))
        self.rejected(spec3(info3("pnl", instrument_id=BTC)))

    def test_version_4_and_odd_versions_are_refused(self) -> None:
        for v in (0, 4, "3", 3.0, True, None):
            self.rejected({"version": v, "panels": []})

    def test_the_other_rules_apply_to_version_3(self) -> None:
        self.rejected(spec3(info3("pnl"), info3("pnl", pid="again", y=100)))  # once per kind
        self.rejected(spec3(chart3("a"), chart3("a", x=12)))  # unique ids
        many = [chart3(f"p{i}", y=i) for i in range(layouts.MAX_PANELS)]
        self.assertEqual(self.post("full", spec3(*many)).status_code, 201)
        self.rejected(spec3(*many, chart3("extra", y=30)))
        self.assertEqual(self.post("empty", {"version": 3, "panels": []}).status_code, 201)

    def test_the_size_limit_is_32_kb(self) -> None:
        sp = spec3(chart3())
        sp["blob"] = "x" * (layouts.MAX_SPEC_BYTES + 10)
        self.assertEqual(self.post("big", sp).status_code, 422)
        # 24 maximal version 3 panels (longest ids and instruments, every setting) stay far below the cap
        many = [
            panel(
                f"p{i:014d}",
                kind="chart",
                x=0,
                y=i,
                w=24,
                h=180,
                instrument_id="A" * 20 + "-LINEAR.BYBIT",
            )
            for i in range(layouts.MAX_PANELS)
        ]
        self.assertLess(len(json.dumps(many)), layouts.MAX_SPEC_BYTES)
        self.assertEqual(self.post("maximal", spec3(*many, compact=False)).status_code, 201)


class TestOlderVersionsKeepTheirLimits(V3Case):
    def test_version_1_and_2_keep_12_columns_and_the_old_rows(self) -> None:
        old = lambda v, *p: {"version": v, "panels": list(p)}  # noqa: E731
        for v in (1, 2):
            self.rejected(old(v, panel(x=8, w=6)))  # x + w > 12
            self.rejected(old(v, panel(w=13)))
            self.rejected(old(v, panel(h=61)))
            self.rejected(old(v, panel(x=11)))
            self.rejected(old(v, panel(y=195, h=10)))
            self.rejected(old(v, panel(y=300)))
            made = self.stored(
                f"edge{v}", old(v, panel(x=10, w=2, y=190, h=10), panel("b", y=0, h=60, w=12, x=0))
            )
            self.assertEqual(made["spec"]["version"], v)

    def test_a_panel_that_is_fine_in_version_3_is_not_fine_in_version_2(self) -> None:
        wide = chart3(x=12)
        self.assertEqual(self.post("v3", spec3(wide)).status_code, 201)
        self.rejected(spec2(wide))
        self.rejected({"version": 1, "panels": [{k: v for k, v in wide.items() if k != "kind"}]})

    def test_fit_and_compact_need_version_3(self) -> None:
        self.rejected(spec2(info3("pnl", y=0, w=12, h=9, fit=True)))
        self.rejected({**spec2(info3("pnl", y=0, w=12, h=9)), "compact": True})
        self.rejected({**spec2(info3("pnl", y=0, w=12, h=9)), "compact": False})
        self.rejected({"version": 1, "panels": [panel()], "compact": True})
        self.rejected({"version": 1, "panels": [panel(fit=True)]})

    def test_version_1_and_2_documents_keep_their_exact_shape(self) -> None:
        one = {"version": 1, "panels": [panel("p1")]}
        two = spec2(panel("p1", kind="chart"), info3("equity", y=10, w=12, h=15))
        for name, sp in (("one", one), ("two", two)):
            made = self.stored(name, sp)
            self.assertEqual(made["spec"], sp)
            self.assertNotIn("compact", made["spec"])
            self.assertTrue(all("fit" not in p for p in made["spec"]["panels"]))


class TestStoredDocumentsAreNotRewrittenOnRead(V3Case):
    def raw(self, layout_id: str) -> str:
        db = self.env.app.state.platform.db
        row = db.one("SELECT spec_json FROM monitor_layouts WHERE id=?", (layout_id,))
        return row["spec_json"]

    def test_reading_a_version_1_or_2_row_leaves_the_stored_text_alone(self) -> None:
        one = self.stored("One", {"version": 1, "panels": [panel("p1")]})
        two = self.stored(
            "Two", spec2(panel("p1", kind="chart"), info3("equity", y=10, w=12, h=15))
        )
        before = {i["id"]: self.raw(i["id"]) for i in (one, two)}
        for _ in range(2):
            listed = self.c.get(URL).json()["layouts"]
            self.assertEqual({x["spec"]["version"] for x in listed}, {1, 2})
            for i in (one, two):
                self.assertEqual(
                    self.c.get(f"{URL}/{i['id']}").json()["spec"]["version"], i["spec"]["version"]
                )
        self.assertEqual({i["id"]: self.raw(i["id"]) for i in (one, two)}, before)

    def test_a_rename_or_startup_change_does_not_convert_the_spec(self) -> None:
        one = self.stored("One", {"version": 1, "panels": [panel("p1")]})
        before = self.raw(one["id"])
        r = self.c.put(
            f"{URL}/{one['id']}", json={"name": "Renamed", "is_default": True}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.raw(one["id"]), before)
        self.assertEqual(r.json()["spec"]["version"], 1)

    def test_a_save_with_a_version_3_spec_replaces_it(self) -> None:
        one = self.stored("One", {"version": 1, "panels": [panel("p1")]})
        sp = spec3(chart3(), info3("pnl", fit=True), compact=False)
        r = self.c.put(f"{URL}/{one['id']}", json={"spec": sp}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["spec"], sp)
        self.assertEqual(json.loads(self.raw(one["id"])), sp)

    def test_a_refused_version_3_save_keeps_the_stored_layout(self) -> None:
        one = self.stored("One", {"version": 1, "panels": [panel("p1")]})
        before = self.raw(one["id"])
        r = self.c.put(
            f"{URL}/{one['id']}", json={"spec": spec3(chart3(x=14))}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.raw(one["id"]), before)

    def test_old_rows_written_straight_into_the_database_still_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "platform.db")
            try:
                store = layouts.LayoutStore(db)
                for n, doc in enumerate(
                    (
                        {"version": 1, "panels": [panel("p1")]},
                        spec2(panel("p1", kind="chart"), info3("orders", y=10, w=12, h=11)),
                        spec3(chart3(), info3("orders", fit=False), compact=False),
                    )
                ):
                    text = json.dumps(doc, separators=(",", ":"))
                    db.execute(
                        "INSERT INTO monitor_layouts (id, name, spec_json, is_default, created_at, updated_at) "
                        "VALUES (?,?,?,0,1,1)",
                        (f"{n}" * 36, f"L{n}", text),
                    )
                got = store.list_all()
                self.assertEqual([g["invalid"] for g in got], [False, False, False])
                self.assertEqual([g["spec"]["version"] for g in got], [1, 2, 3])
                self.assertEqual(got[2]["spec"]["compact"], False)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
