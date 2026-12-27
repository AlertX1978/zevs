"""
Patch D77: the `indicators` block kind in both layout validators.

* `/api/monitor/layouts` (the "All" tab, `layouts.py`): version 3 only, single-instance, no `fit`, no coin, no interval.
* `/api/monitor/tab-layouts` (a strategy tab, `tab_layouts.py`): a `slot` and the box, nothing else; may be on a layout once per coin.
* Every earlier rule still holds, a layout without the kind is read and stored as before.
"""

from __future__ import annotations

import json
import unittest
from typing import Any

from platform_api import layouts, tab_layouts

from . import test_layouts as tl
from . import test_tab_layouts_d75 as t75


def ind(pid: str = "indicators", **over: Any) -> dict[str, Any]:
    return {"id": pid, "kind": "indicators", "x": 0, "y": 0, "w": 24, "h": 45, **over}


def spec3(*panels: dict[str, Any], **top: Any) -> dict[str, Any]:
    return {"version": 3, "panels": list(panels), **top}


def chart3(pid: str = "c1", **over: Any) -> dict[str, Any]:
    return tl.panel(pid, **{"kind": "chart", "w": 12, "h": 33, **over})


def info3(kind: str = "pnl", **over: Any) -> dict[str, Any]:
    return {"id": kind, "kind": kind, "x": 0, "y": 60, "w": 24, "h": 30, **over}


class AllCase(tl.LayoutCase):
    def rejected(self, sp: Any) -> None:
        before = self.c.get(tl.URL).json()["layouts"]
        r = self.post("R", sp)
        self.assertEqual(r.status_code, 422, f"{sp!r} -> {r.status_code} {r.text}")
        self.assertEqual(r.json()["error"], "validation_error")
        self.assertEqual(self.c.get(tl.URL).json()["layouts"], before, "nothing was stored")

    def stored(self, name: str, sp: Any) -> dict[str, Any]:
        r = self.post(name, sp)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()


class TestAllTab(AllCase):
    def test_the_kind_exists_but_is_not_one_of_the_old_info_kinds(self) -> None:
        self.assertEqual(layouts.INDICATORS_KIND, "indicators")
        self.assertNotIn("indicators", layouts.INFO_KINDS)
        self.assertEqual(len(layouts.INFO_KINDS), 11, "the old list is unchanged")

    def test_it_is_accepted_and_comes_back_as_sent(self) -> None:
        sp = spec3(chart3(), ind(y=33), info3("orders", y=80, fit=True), compact=True)
        made = self.stored("With indicators", sp)
        self.assertEqual(made["spec"], sp)
        self.assertNotIn("fit", made["spec"]["panels"][1])
        again = self.c.get(f"{tl.URL}/{made['id']}").json()["spec"]
        self.assertEqual(again, sp)

    def test_it_can_be_added_by_a_save_over_an_older_layout(self) -> None:
        made = self.stored("Plain", spec3(chart3()))
        sp = spec3(chart3(), ind(y=33))
        r = self.c.put(f"{tl.URL}/{made['id']}", json={"spec": sp}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["spec"], sp)

    def test_only_in_a_version_3_document(self) -> None:
        for version in (1, 2):
            self.rejected({"version": version, "panels": [ind(w=12, h=15)]})

    def test_fit_is_refused_for_it(self) -> None:
        for fit in (True, False, None, 1, "yes"):
            self.rejected(spec3(ind(fit=fit)))

    def test_it_has_no_coin_interval_chart_type_or_volume_and_no_other_key(self) -> None:
        for extra in (
            {"instrument_id": tl.BTC},
            {"interval": "1-MINUTE"},
            {"chart": "candles"},
            {"volume": True},
            {"slot": 0},
            {"script": "x"},
        ):
            self.rejected(spec3(ind(**extra)))

    def test_it_exists_once(self) -> None:
        self.rejected(spec3(ind(), ind("i2", y=45)))

    def test_the_version_3_box_limits_apply(self) -> None:
        edge = spec3(ind("a", x=20, w=4, y=594, h=6), ind("a2", x=0, w=24, y=0, h=180))
        self.rejected(edge)  # two of the kind
        self.assertEqual(self.post("e1", spec3(ind(x=20, w=4, y=594, h=6))).status_code, 201)
        self.assertEqual(self.post("e2", spec3(ind(x=0, w=24, y=0, h=180))).status_code, 201)
        for over in (
            {"x": 13, "w": 12 + 1},
            {"x": 21, "w": 4},
            {"x": -1},
            {"w": 3},
            {"w": 25},
            {"h": 5},
            {"h": 181},
            {"y": 595, "h": 6},
            {"y": 601},
            {"x": 1.5},
            {"w": "12"},
            {"h": True},
        ):
            self.rejected(spec3(ind(**over)))

    def test_it_counts_as_a_panel_toward_the_cap_of_24(self) -> None:
        many = [chart3(f"c{n}", x=(n % 2) * 12, y=(n // 2) * 6, h=6, w=12) for n in range(23)]
        self.assertEqual(self.post("full", spec3(*many, ind(y=200))).status_code, 201)
        self.rejected(spec3(*many, ind(y=200), info3("pnl")))

    def test_earlier_refusals_still_hold(self) -> None:
        self.rejected(spec3(chart3(fit=True)))  # `fit` on a chart
        self.rejected(spec3(info3("pnl", fit="yes")))
        self.rejected(spec3(info3("pnl"), info3("pnl", **{"y": 100})))  # an info kind twice
        self.rejected(spec3(chart3(x=14)))
        self.rejected(
            spec3({"id": "p1", "kind": "chart", "x": 0, "y": 0, "w": 12, "h": 33})
        )  # a chart with no coin
        self.rejected(spec3({"id": "t", "kind": "teleport", "x": 0, "y": 0, "w": 12, "h": 33}))
        self.assertEqual(self.post("fit ok", spec3(info3("pnl", fit=False))).status_code, 201)

    def test_a_layout_without_it_is_stored_and_read_exactly_as_before(self) -> None:
        sp = spec3(chart3(), info3("pnl", fit=True), compact=False)
        made = self.stored("Old kind", sp)
        self.assertEqual(made["spec"], sp)
        raw = self.env.app.state.platform.db.one(
            "SELECT spec_json FROM monitor_layouts WHERE id=?", (made["id"],)
        )
        self.assertEqual(json.loads(raw["spec_json"]), sp)
        one = self.stored("Version one", {"version": 1, "panels": [tl.panel("p1")]})
        self.assertEqual(one["spec"]["version"], 1)

    def test_a_stored_layout_with_it_that_becomes_unreadable_is_listed_as_invalid(self) -> None:
        # what an OLDER platform-api would see is the reverse; here a hand-damaged row (a `fit` on the block) is flagged, not an error
        made = self.stored("Damaged soon", spec3(ind()))
        bad = spec3(ind(fit=True))
        db = self.env.app.state.platform.db
        db.execute(
            "UPDATE monitor_layouts SET spec_json=? WHERE id=?", (json.dumps(bad), made["id"])
        )
        row = self.c.get(f"{tl.URL}/{made['id']}").json()
        self.assertTrue(row["invalid"])
        self.assertIsNone(row["spec"])


class TestStrategyTab(t75.Case):
    def test_it_is_a_slot_block_in_the_list_of_kinds_the_server_knows(self) -> None:
        self.assertNotIn("indicators", tab_layouts.TAB_INFO_KINDS)

    def ind(self, pid: str = "i1", **over: Any) -> dict[str, Any]:
        return {
            "id": pid,
            "kind": "indicators",
            "slot": 0,
            "x": 0,
            "y": 33,
            "w": 24,
            "h": 45,
            **over,
        }

    def refused(self, panel: dict[str, Any], *others: dict[str, Any]) -> None:
        sid = self.strategy()
        r = self.put(sid, t75.spec(t75.chart(), panel, *others))
        self.assertEqual(r.status_code, 422, f"{panel!r} -> {r.status_code} {r.text}")
        self.assertIsNone(self.c.get(f"{t75.URL}/{sid}").json()["own"], "nothing was stored")

    def test_it_round_trips_with_its_slot(self) -> None:
        sid = self.strategy()
        sp = t75.spec(
            t75.chart(),
            self.ind(),
            t75.chart("c2", slot=1, x=12),
            self.ind("i2", slot=1, x=12, w=12, y=78),
            t75.info("orders", y=125),
        )
        r = self.put(sid, sp)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["own"]["spec"], sp)
        self.assertEqual(self.c.get(f"{t75.URL}/{sid}").json()["own"]["spec"], sp)

    def test_it_may_be_on_a_layout_once_per_coin(self) -> None:
        sid = self.strategy()
        self.assertEqual(
            self.put(
                sid,
                t75.spec(
                    self.ind("i1", slot=0),
                    self.ind("i2", slot=1, y=80),
                    self.ind("i3", slot=2, y=130),
                ),
            ).status_code,
            200,
        )
        self.refused(self.ind("i1"), self.ind("i1", slot=1, y=80))  # an id twice

    def test_a_second_block_on_the_same_slot_is_refused(self) -> None:
        self.refused(self.ind("i1", slot=1), self.ind("i2", slot=1, y=80))
        sid = self.strategy()
        ok = t75.spec(self.ind("i1", slot=1), self.ind("i2", slot=2, y=80))
        self.assertEqual(self.put(sid, ok).status_code, 200)

    def test_it_needs_a_slot_in_range(self) -> None:
        sid = self.strategy()
        self.assertEqual(
            self.put(sid, t75.spec(self.ind(slot=tab_layouts.MAX_SLOT))).status_code, 200
        )
        no_slot = self.ind()
        del no_slot["slot"]
        self.refused(no_slot)
        for slot in (-1, tab_layouts.MAX_SLOT + 1, 1.5, "0", True, None):
            self.refused(self.ind(slot=slot))

    def test_it_has_no_fit_interval_chart_volume_coin_or_other_key(self) -> None:
        for extra in (
            {"fit": True},
            {"fit": False},
            {"fit": None},
            {"interval": "1-MINUTE"},
            {"chart": "candles"},
            {"volume": True},
            {"instrument_id": tl.BTC},
            {"script": "x"},
        ):
            self.refused(self.ind(**extra))

    def test_the_box_limits_apply(self) -> None:
        for over in (
            {"w": 3},
            {"w": 25},
            {"h": 5},
            {"h": 181},
            {"x": 13, "w": 12 + 1},
            {"x": -1},
            {"y": 595, "h": 7},
            {"y": 601},
            {"w": "24"},
            {"h": True},
        ):
            self.refused(self.ind(**over))
        sid = self.strategy()
        self.assertEqual(self.put(sid, t75.spec(self.ind(x=20, w=4, y=594, h=6))).status_code, 200)

    def test_an_unknown_spelling_of_the_kind_is_refused(self) -> None:
        for kind in ("indicator", "Indicators", "indicators ", "indicators2"):
            self.refused(self.ind(kind=kind))

    def test_the_cap_of_24_blocks_counts_it(self) -> None:
        sid = self.strategy()
        charts = [t75.chart(f"c{n}", x=(n % 2) * 12, y=n * 6, h=6) for n in range(23)]
        self.assertEqual(self.put(sid, t75.spec(*charts, self.ind(y=200))).status_code, 200)
        self.assertEqual(
            self.put(
                sid, t75.spec(*charts, self.ind(y=200), t75.info("orders", y=210))
            ).status_code,
            422,
        )

    def test_earlier_refusals_still_hold(self) -> None:
        sid = self.strategy()
        for sp in (
            t75.spec(t75.chart(fit=True)),
            t75.spec(t75.chart(instrument_id=tl.BTC)),
            t75.spec(t75.info("equity")),
            t75.spec(t75.info("orders"), t75.info("orders", id="o2", y=70)),  # an info kind twice
            t75.spec(t75.info("orders", slot=0)),
            t75.spec(t75.chart(slot=tab_layouts.MAX_SLOT + 1)),
        ):
            self.assertEqual(self.put(sid, sp).status_code, 422, sp)
        self.assertEqual(
            self.put(sid, t75.spec(t75.chart(), t75.info("orders", fit=False))).status_code, 200
        )

    def test_the_shared_layout_takes_it_and_replace_own_still_works(self) -> None:
        a, b = self.strategy("A"), self.strategy("B")
        self.put(a, t75.spec(t75.chart(slot=2)))
        sp = t75.spec(t75.chart(), self.ind())
        r = self.shared(sp, replace_own=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["removed_own"], 1)
        self.assertEqual(self.c.get(f"{t75.URL}/{b}").json()["shared"]["spec"], sp)
        bad = t75.spec(t75.chart(), self.ind(fit=True))
        self.assertEqual(self.shared(bad, replace_own=True).status_code, 422)
        self.assertEqual(
            self.c.get(f"{t75.URL}/{b}").json()["shared"]["spec"],
            sp,
            "a refused document changes nothing",
        )

    def test_a_slot_with_no_coin_on_this_strategy_is_a_matter_of_the_page(self) -> None:
        # the server does not know the coins of a deployment: any slot 0..19 is stored, the page leaves out what has no coin
        sid = self.strategy()
        self.assertEqual(self.put(sid, t75.spec(self.ind(slot=7))).status_code, 200)

    def test_a_layout_stored_before_the_kind_existed_is_read_as_it_is(self) -> None:
        sid = self.strategy()
        old = t75.spec(t75.chart(), t75.info("orders"))
        self.assertEqual(self.put(sid, old).status_code, 200)
        body = self.c.get(f"{t75.URL}/{sid}").json()
        self.assertEqual(body["own"]["spec"], old)
        self.assertFalse(body["own"]["invalid"])
        raw = self.db.one("SELECT spec_json FROM monitor_tab_layouts WHERE scope=?", (sid,))
        before = raw["spec_json"]
        self.c.get(f"{t75.URL}/{sid}")
        self.assertEqual(
            self.db.one("SELECT spec_json FROM monitor_tab_layouts WHERE scope=?", (sid,))[
                "spec_json"
            ],
            before,
        )


if __name__ == "__main__":
    unittest.main()
