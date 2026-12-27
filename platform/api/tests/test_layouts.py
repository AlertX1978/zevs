"""
`/api/monitor/layouts` (Patch 4.1): named Monitor layouts stored in the platform database.
Login required, CSRF on every mutation, strict validation of the layout document (limits, unknown
keys, instrument and interval), a CRUD round trip, unique names, the layout limit, the audit trail,
and an additive, idempotent table that an old database simply gains.
"""

from __future__ import annotations

import copy
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from platform_api import candle_history, layouts, monitor_bars
from platform_api.db import Database

from .helpers import Env, logged_in_env

BTC = "BTCUSDT-LINEAR.BYBIT"
URL = "/api/monitor/layouts"


_DEFAULT = object()


def panel(pid: str = "p1", **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": pid,
        "instrument_id": BTC,
        "interval": "1-SECOND",
        "chart": "candles",
        "volume": True,
        "x": 0,
        "y": 0,
        "w": 6,
        "h": 10,
    }
    return {**base, **over}


def spec(*panels: dict[str, Any]) -> dict[str, Any]:
    return {"version": 1, "panels": list(panels) if panels else [panel()]}


class LayoutCase(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client

    def post(self, name: str = "Main", sp: Any = _DEFAULT, **extra: Any) -> Any:
        body = {"name": name, "spec": spec() if sp is _DEFAULT else sp, **extra}
        return self.c.post(URL, json=body, headers=self.env.mh)

    def audit_actions(self) -> list[str]:
        r = self.c.get("/api/audit")
        return [e["action"] for e in r.json()["entries"]]


class TestAuth(unittest.TestCase):
    def test_login_required_for_every_route(self) -> None:
        env = Env()  # never logged in
        self.addCleanup(env.close)
        c = env.client
        lid = "0" * 36
        self.assertEqual(c.get(URL).status_code, 401)
        self.assertEqual(c.get(f"{URL}/{lid}").status_code, 401)
        self.assertEqual(c.post(URL, json={"name": "x", "spec": spec()}).status_code, 401)
        self.assertEqual(c.put(f"{URL}/{lid}", json={"name": "y"}).status_code, 401)
        self.assertEqual(c.delete(f"{URL}/{lid}").status_code, 401)

    def test_mutations_need_csrf_and_origin(self) -> None:
        env = logged_in_env()
        self.addCleanup(env.close)
        c = env.client
        created = c.post(URL, json={"name": "A", "spec": spec()}, headers=env.mh).json()
        lid = created["id"]
        no_csrf = {"Origin": "http://localhost"}
        bad_csrf = {**no_csrf, "X-CSRF-Token": "nope"}
        no_origin = {"X-CSRF-Token": env.csrf, "Origin": "http://evil.example"}
        for headers in (no_csrf, bad_csrf, no_origin):
            self.assertEqual(
                c.post(URL, json={"name": "B", "spec": spec()}, headers=headers).status_code, 403
            )
            self.assertEqual(
                c.put(f"{URL}/{lid}", json={"name": "C"}, headers=headers).status_code, 403
            )
            self.assertEqual(c.delete(f"{URL}/{lid}", headers=headers).status_code, 403)
        # nothing changed
        listed = c.get(URL).json()["layouts"]
        self.assertEqual([x["name"] for x in listed], ["A"])


class TestCrud(LayoutCase):
    def test_empty_list(self) -> None:
        r = self.c.get(URL)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"layouts": [], "max_layouts": layouts.MAX_LAYOUTS})

    def test_round_trip(self) -> None:
        sp = spec(
            panel("p1"),
            panel(
                "p2",
                instrument_id="ETHUSDT-LINEAR.BYBIT",
                chart="line",
                x=6,
                interval="1-MINUTE",
                volume=False,
            ),
        )
        r = self.post("  Scalping  ", sp)
        self.assertEqual(r.status_code, 201, r.text)
        made = r.json()
        self.assertEqual(made["name"], "Scalping")  # trimmed
        self.assertEqual(made["spec"], sp)
        self.assertFalse(made["is_default"])
        self.assertEqual(self.c.get(f"{URL}/{made['id']}").json(), made)
        self.assertEqual(self.c.get(URL).json()["layouts"], [made])

        sp2 = spec(panel("p1", w=12, h=20))
        r = self.c.put(
            f"{URL}/{made['id']}", json={"name": "Renamed", "spec": sp2}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["name"], r.json()["spec"]), ("Renamed", sp2))
        self.assertGreaterEqual(r.json()["updated_at"], made["updated_at"])
        self.assertEqual(r.json()["created_at"], made["created_at"])

        r = self.c.delete(f"{URL}/{made['id']}", headers=self.env.mh)
        self.assertEqual(r.status_code, 204)
        self.assertEqual(self.c.get(f"{URL}/{made['id']}").status_code, 404)
        self.assertEqual(self.c.get(URL).json()["layouts"], [])
        self.assertEqual(self.c.delete(f"{URL}/{made['id']}", headers=self.env.mh).status_code, 404)

    def test_empty_panel_list_is_a_valid_layout(self) -> None:
        self.assertEqual(self.post("Empty", {"version": 1, "panels": []}).status_code, 201)

    def test_unknown_and_malformed_ids_are_404(self) -> None:
        for lid in ("0" * 36, "nope", "x" * 200, "' OR 1=1 --"):
            self.assertEqual(self.c.get(f"{URL}/{lid}").status_code, 404, lid)
            self.assertEqual(
                self.c.put(f"{URL}/{lid}", json={"name": "z"}, headers=self.env.mh).status_code,
                404,
                lid,
            )
            self.assertEqual(
                self.c.delete(f"{URL}/{lid}", headers=self.env.mh).status_code, 404, lid
            )

    def test_names_are_unique_ignoring_case(self) -> None:
        self.assertEqual(self.post("Main").status_code, 201)
        r = self.post("main")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "layout_name_taken")
        other = self.post("Other").json()
        r = self.c.put(f"{URL}/{other['id']}", json={"name": "MAIN"}, headers=self.env.mh)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "layout_name_taken")
        # renaming a layout to its own name (other case) is fine
        r = self.c.put(f"{URL}/{other['id']}", json={"name": "OTHER"}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200)

    def test_startup_layout_is_exclusive(self) -> None:
        a = self.post("A", is_default=True).json()
        b = self.post("B").json()
        self.assertTrue(a["is_default"] and not b["is_default"])
        r = self.c.put(f"{URL}/{b['id']}", json={"is_default": True}, headers=self.env.mh)
        self.assertTrue(r.json()["is_default"])
        flags = {x["name"]: x["is_default"] for x in self.c.get(URL).json()["layouts"]}
        self.assertEqual(flags, {"A": False, "B": True})
        r = self.c.put(f"{URL}/{b['id']}", json={"is_default": False}, headers=self.env.mh)
        self.assertFalse(r.json()["is_default"])
        self.assertFalse(any(x["is_default"] for x in self.c.get(URL).json()["layouts"]))
        # a spec save leaves the flag alone
        self.c.put(f"{URL}/{a['id']}", json={"is_default": True}, headers=self.env.mh)
        r = self.c.put(f"{URL}/{a['id']}", json={"spec": spec(panel(w=4))}, headers=self.env.mh)
        self.assertTrue(r.json()["is_default"])

    def test_layout_limit(self) -> None:
        for i in range(layouts.MAX_LAYOUTS):
            self.assertEqual(self.post(f"L{i}").status_code, 201)
        r = self.post("one too many")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "layout_limit")
        # deleting one makes room again
        first = self.c.get(URL).json()["layouts"][0]
        self.c.delete(f"{URL}/{first['id']}", headers=self.env.mh)
        self.assertEqual(self.post("fits now").status_code, 201)

    def test_mutations_are_audited_without_the_spec(self) -> None:
        made = self.post("Audited").json()
        self.c.put(f"{URL}/{made['id']}", json={"name": "Audited 2"}, headers=self.env.mh)
        self.c.delete(f"{URL}/{made['id']}", headers=self.env.mh)
        actions = self.audit_actions()
        for a in ("monitor_layout_create", "monitor_layout_update", "monitor_layout_delete"):
            self.assertIn(a, actions)
        entries = [
            e
            for e in self.c.get("/api/audit").json()["entries"]
            if e["action"].startswith("monitor_layout")
        ]
        for e in entries:
            self.assertEqual(set(e["detail"]), {"layout_id", "name"})


class TestValidation(LayoutCase):
    def rejected(self, sp: Any, name: str = "V") -> None:
        before = self.c.get(URL).json()["layouts"]
        r = self.post(name, sp)
        self.assertEqual(r.status_code, 422, f"{sp!r} -> {r.status_code} {r.text}")
        self.assertEqual(r.json()["error"], "validation_error")
        self.assertEqual(
            self.c.get(URL).json()["layouts"], before, "a rejected layout is not stored"
        )

    def test_unknown_keys_are_rejected_everywhere(self) -> None:
        self.rejected({**spec(), "extra": 1})
        self.rejected(spec(panel(script="alert(1)")))
        r = self.c.post(URL, json={"name": "x", "spec": spec(), "admin": True}, headers=self.env.mh)
        self.assertEqual(r.status_code, 422)
        r = self.c.put(f"{URL}/{'0' * 36}", json={"nope": 1}, headers=self.env.mh)
        self.assertEqual(r.status_code, 422)

    def test_bad_instrument(self) -> None:
        for bad in (
            "btc",
            "BTCUSDT-OPTION.BYBIT",
            "BTCUSDT-LINEAR.BINANCE",
            "../etc/passwd",
            "A" * 100,
            "",
            "BTCUSDT-LINEAR.BYBIT;x",
        ):
            self.rejected(spec(panel(instrument_id=bad)))

    def test_interval_must_be_one_of_the_chart_intervals(self) -> None:
        chart_intervals = {
            monitor_bars.LIVE_ONLY_INTERVAL,
            *monitor_bars.HISTORY_SERIES,
            *candle_history.LONG_INTERVALS,
        }
        for good in sorted(chart_intervals):
            self.assertEqual(
                self.post(f"i-{good}", spec(panel(interval=good))).status_code, 201, good
            )
        self.assertEqual(set(layouts.Interval.__args__), chart_intervals)  # type: ignore[attr-defined]
        self.assertEqual(set(layouts.INTERVALS), chart_intervals)
        # Patch D22: the longer native sizes are valid in saved layouts
        self.assertEqual(
            set(candle_history.LONG_INTERVALS),
            {"3-MINUTE", "5-MINUTE", "15-MINUTE", "30-MINUTE", "1-HOUR", "4-HOUR", "1-DAY"},
        )
        for bad in ("2-SECOND", "2-HOUR", "1-WEEK", "1-minute", "", None, 5):
            self.rejected(spec(panel(interval=bad)), name="bad-interval")

    def test_chart_and_volume(self) -> None:
        self.rejected(spec(panel(chart="bars")))
        self.rejected(spec(panel(chart=None)))
        self.rejected(spec(panel(volume="yes")))
        self.rejected(spec(panel(volume=1)))
        self.rejected(spec(panel(volume=None)))
        missing = panel()
        del missing["volume"]
        self.rejected(spec(missing))

    def test_grid_coordinates_are_bounded(self) -> None:
        for field, value in (
            ("x", -1),
            ("x", 11),
            ("x", 12),
            ("y", -1),
            ("y", 10_000),
            ("w", 1),
            ("w", 13),
            ("h", 5),
            ("h", 61),
            ("x", 1.5),
            ("w", "6"),
            ("h", True),
            ("y", 1e9),
        ):
            self.rejected(spec(panel(**{field: value})))
        self.rejected(spec(panel(x=8, w=6)))  # leaves the 12 columns
        self.rejected(spec(panel(y=195, h=10)))  # leaves the 200 rows
        self.assertEqual(self.post("edge", spec(panel(x=10, w=2, y=190, h=10))).status_code, 201)

    def test_panel_limit_and_ids(self) -> None:
        many = [panel(f"p{i}", y=i) for i in range(layouts.MAX_PANELS)]
        self.assertEqual(self.post("full", spec(*many)).status_code, 201)
        self.rejected(spec(*many, panel("extra", y=30)), name="over")
        self.rejected(spec(panel("a"), panel("a")))
        for bad in ("", "x" * 17, "a b", "a/b", "<b>", "é"):
            self.rejected(spec(panel(bad)))

    def test_version_and_shape(self) -> None:
        self.rejected({"version": 4, "panels": []})  # Patch D74: version 3 exists now
        self.rejected({"version": 0, "panels": []})
        self.rejected({"version": "2", "panels": []})
        self.rejected({"panels": []})
        self.rejected({"version": 1})
        self.rejected({"version": 1, "panels": "x"})
        self.rejected({"version": 1, "panels": [1]})
        self.rejected([])
        self.rejected("nope")
        self.rejected(None)

    def test_names(self) -> None:
        for bad in ("", "   ", "x" * 65, "tab\there", "nul\x00", "line\nbreak"):
            r = self.post(bad)
            self.assertEqual(r.status_code, 422, repr(bad))
        for bad in ("ab", "ab", "evil‮gnp.exe", "a⁦b⁩"):
            self.assertEqual(self.post(bad).status_code, 422, repr(bad))
        self.assertEqual(self.post("x" * 64).status_code, 201)
        self.assertEqual(self.post("Ünïcode and symbols #1 <b>").status_code, 201)
        self.assertEqual(self.post("😀" * 64).status_code, 201)  # 64 code points

    def test_is_default_is_strict(self) -> None:
        for bad in ("yes", "true", 1, 0, None, []):
            r = self.post("Strict", is_default=bad)
            self.assertEqual(r.status_code, 422, repr(bad))
        made = self.post("Strict").json()
        for bad in ("yes", "true", 1, 0, "false"):
            r = self.c.put(f"{URL}/{made['id']}", json={"is_default": bad}, headers=self.env.mh)
            self.assertEqual(r.status_code, 422, repr(bad))
        self.assertFalse(self.c.get(f"{URL}/{made['id']}").json()["is_default"])

    def corrupt(self, layout_id: str, text: str) -> None:
        self.env.app.state.platform.db.execute(
            "UPDATE monitor_layouts SET spec_json=? WHERE id=?", (text, layout_id)
        )

    def test_unreadable_rows_are_listed_flagged_and_deletable(self) -> None:
        good = self.post("Good").json()
        broken = self.post("Broken").json()
        stale = self.post("Stale").json()
        self.corrupt(broken["id"], "this is not json{")
        self.corrupt(stale["id"], '{"version": 1, "panels": [{"id": "p1"}]}')  # JSON, invalid spec
        r = self.c.get(URL)
        self.assertEqual(r.status_code, 200)
        by_name = {x["name"]: x for x in r.json()["layouts"]}
        self.assertFalse(by_name["Good"]["invalid"])
        self.assertEqual(by_name["Good"]["spec"], good["spec"])
        for name in ("Broken", "Stale"):
            self.assertTrue(by_name[name]["invalid"], name)
            self.assertIsNone(by_name[name]["spec"], name)
            one = self.c.get(f"{URL}/{by_name[name]['id']}")
            self.assertEqual(one.status_code, 200)
            self.assertTrue(one.json()["invalid"])
        # it can be repaired by saving a spec over it ...
        r = self.c.put(f"{URL}/{broken['id']}", json={"spec": spec(panel())}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["invalid"])
        # ... or deleted
        r = self.c.delete(f"{URL}/{stale['id']}", headers=self.env.mh)
        self.assertEqual(r.status_code, 204)
        self.assertEqual(
            sorted(x["name"] for x in self.c.get(URL).json()["layouts"]), ["Broken", "Good"]
        )
        self.corrupt(good["id"], "")
        self.assertEqual(self.c.delete(f"{URL}/{good['id']}", headers=self.env.mh).status_code, 204)

    def test_oversize_spec_is_rejected(self) -> None:
        sp = spec()
        sp["blob"] = "x" * (layouts.MAX_SPEC_BYTES + 10)  # unknown key AND too big
        r = self.post("big", sp)
        self.assertEqual(r.status_code, 422)
        # 24 maximal panels (longest ids and instruments) stay far below the cap, so the cap only stops padding
        many = [
            panel(f"p{i:014d}", y=i, instrument_id="A" * 20 + "-LINEAR.BYBIT")
            for i in range(layouts.MAX_PANELS)
        ]
        self.assertLess(len(str(many)), layouts.MAX_SPEC_BYTES)
        self.assertEqual(self.post("maximal", spec(*many)).status_code, 201)
        # a body above the platform's cap is refused before parsing
        r = self.c.post(
            URL,
            content=b"x" * (self.env.config.max_body_bytes + 1),
            headers={**self.env.mh, "Content-Type": "application/json"},
        )
        self.assertEqual(r.status_code, 413)

    def test_failed_update_keeps_the_stored_layout(self) -> None:
        made = self.post("Keep").json()
        r = self.c.put(
            f"{URL}/{made['id']}",
            json={"spec": spec(panel(interval="7-SECOND"))},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.c.get(f"{URL}/{made['id']}").json(), made)
        r = self.c.put(f"{URL}/{made['id']}", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 422)

    def test_the_spec_is_stored_as_data(self) -> None:
        # a name or id that looks like markup or SQL is stored and returned verbatim, never interpreted
        made = self.post("'; DROP TABLE monitor_layouts; --", spec(panel("a-b_1"))).json()
        self.assertEqual(self.c.get(URL).json()["layouts"][0]["name"], made["name"])


def info(kind: str, pid: str | None = None, **over: Any) -> dict[str, Any]:
    return {"id": pid or kind, "kind": kind, "x": 0, "y": 0, "w": 12, "h": 9, **over}


def spec2(*panels: dict[str, Any]) -> dict[str, Any]:
    return {"version": 2, "panels": list(panels)}


class TestPanelKinds(LayoutCase):
    """
    Patch 5.4: every Monitor panel is part of a layout. `kind` is absent (4.1) or "chart" for charts, one of
    `INFO_KINDS` for the single-instance info panels (version 2).
    """

    def rejected(self, sp: Any) -> None:
        r = self.post("K", sp)
        self.assertEqual(r.status_code, 422, f"{sp!r} -> {r.status_code} {r.text}")
        self.assertEqual(r.json()["error"], "validation_error")

    def test_the_kinds_are_the_pages_kinds(self) -> None:
        self.assertEqual(
            layouts.INFO_KINDS,
            (
                "deployments",
                "pnl",
                "equity",
                "decision",
                "balances",
                "positions",
                "history",
                "orders",
                "events",
                "ledger",
                "sessions",
            ),
        )

    def test_the_strategy_ledger_panel_is_a_plain_version_2_info_panel(self) -> None:
        """
        Patch D53: `ledger` needs no new spec version; a layout saved before it keeps validating.
        """
        before = spec2(panel("p1", kind="chart"), info("events", y=10), info("sessions", y=20))
        self.assertEqual(self.post("Before ledger", before).status_code, 201)
        after = spec2(panel("p1", kind="chart"), info("events", y=10), info("ledger", y=20))
        made = self.post("After ledger", after)
        self.assertEqual(made.status_code, 201, made.text)
        self.assertEqual(made.json()["spec"], after)
        self.rejected(spec2(info("ledger"), info("ledger", "l2", y=10)))  # a kind exists once
        self.rejected(spec2(info("ledger", instrument_id="BTCUSDT-LINEAR.BYBIT")))
        self.rejected({"version": 1, "panels": [info("ledger")]})  # info panels need version 2
        self.rejected(spec2({**info("ledger"), "kind": "Ledger"}))
        self.rejected(spec2({**info("ledger"), "kind": "strategy_ledger"}))

    def test_the_position_history_panel_is_a_plain_version_2_info_panel(self) -> None:
        """
        Patch D43: `history` needs no new spec version; a layout saved before it keeps validating.
        """
        before = spec2(panel("p1", kind="chart"), info("positions", y=10), info("orders", y=20))
        self.assertEqual(self.post("Before", before).status_code, 201)
        after = spec2(panel("p1", kind="chart"), info("positions", y=10), info("history", y=20))
        made = self.post("After", after)
        self.assertEqual(made.status_code, 201, made.text)
        self.assertEqual(made.json()["spec"], after)
        self.rejected(spec2(info("history"), info("history", "h2", y=10)))  # a kind exists once
        self.rejected(spec2(info("history", instrument_id="BTCUSDT-LINEAR.BYBIT")))
        self.rejected({"version": 1, "panels": [info("history")]})  # info panels need version 2
        self.rejected(spec2({**info("history"), "kind": "History"}))
        self.rejected(spec2({**info("history"), "kind": "position_history"}))

    def test_a_version_2_layout_with_every_kind_round_trips_exactly(self) -> None:
        kinds = [info(k, y=3 * n) for n, k in enumerate(layouts.INFO_KINDS)]
        sp = spec2(
            panel("p1", kind="chart"), panel("p2", y=10, x=6, kind="chart", chart="line"), *kinds
        )
        made = self.post("All", sp)
        self.assertEqual(made.status_code, 201, made.text)
        self.assertEqual(made.json()["spec"], sp, "the stored document is the one sent")
        self.assertEqual(self.c.get(f"{URL}/{made.json()['id']}").json()["spec"], sp)
        # the info panels carry nothing but a kind and a place
        self.assertEqual(set(made.json()["spec"]["panels"][2]), {"id", "kind", "x", "y", "w", "h"})
        r = self.c.put(
            f"{URL}/{made.json()['id']}",
            json={"spec": spec2(info("equity", h=14))},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["spec"], spec2(info("equity", h=14)))

    def test_a_4_1_document_keeps_its_exact_shape(self) -> None:
        # no `kind`, no new keys: what an old client sent is what it gets back
        sp = spec(panel("p1"), panel("p2", x=6))
        made = self.post("Old", sp).json()
        self.assertEqual(made["spec"], sp)
        self.assertTrue(all("kind" not in p for p in made["spec"]["panels"]))
        # an explicit "chart" is accepted in either version and stays
        self.assertEqual(self.post("Explicit", spec(panel("p1", kind="chart"))).status_code, 201)

    def test_unknown_kinds_are_rejected(self) -> None:
        for bad in ("map", "Chart", "CHART", "", "equity ", "chart,pnl", 1, True, [], {}):
            self.rejected(spec2({**info("equity"), "kind": bad}))
        self.rejected(spec2({"id": "x", "kind": "weather", "x": 0, "y": 0, "w": 6, "h": 6}))

    def test_info_panels_are_single_instance(self) -> None:
        self.rejected(spec2(info("pnl", "a"), info("pnl", "b", y=10)))
        # charts may repeat, also at the same coin
        self.assertEqual(
            self.post(
                "Twice", spec2(panel("a", kind="chart"), panel("b", kind="chart", y=10))
            ).status_code,
            201,
        )
        self.assertEqual(
            self.post("Two", spec2(info("pnl"), info("orders", y=10))).status_code, 201
        )

    def test_info_panels_need_version_2(self) -> None:
        self.rejected({"version": 1, "panels": [info("equity")]})

    def test_info_panels_carry_no_chart_settings_and_charts_need_theirs(self) -> None:
        for extra in (
            {"instrument_id": BTC},
            {"interval": "1-MINUTE"},
            {"chart": "line"},
            {"volume": True},
            {"script": "x"},
        ):
            self.rejected(spec2(info("decision", **extra)))
        full = panel("p1", kind="chart")
        for missing in ("instrument_id", "interval", "chart", "volume"):
            self.rejected(spec2({k: v for k, v in full.items() if k != missing}))
            self.rejected(spec2({**full, missing: None}))
        # the chart settings stay strictly validated on a chart with a kind
        self.rejected(spec2(panel("p1", kind="chart", instrument_id="btc")))
        self.rejected(spec2(panel("p1", kind="chart", interval="3-SECOND")))
        self.rejected(spec2(panel("p1", kind="chart", volume="yes")))

    def test_geometry_ids_and_the_panel_limit_apply_to_every_kind(self) -> None:
        for over in ({"w": 1}, {"w": 13}, {"h": 5}, {"h": 61}, {"x": 11}, {"y": 195, "h": 9}):
            self.rejected(spec2(info("equity", **over)))
        self.rejected(spec2(info("equity", "bad id")))
        self.rejected(spec2(info("equity", "x" * 17)))
        self.rejected(spec2(info("equity", "same"), panel("same", kind="chart", y=10)))
        # 24 panels in total, info panels count
        charts = [panel(f"p{i}", kind="chart", y=i) for i in range(layouts.MAX_PANELS - 1)]
        self.assertEqual(self.post("Full", spec2(*charts, info("pnl"))).status_code, 201)
        self.rejected(spec2(*charts, info("pnl"), info("orders", y=30)))

    def test_version_is_a_plain_integer_and_null_keys_are_refused(self) -> None:
        for v in (True, 2.0, 1.0, "1", None):
            self.rejected({"version": v, "panels": []})
        self.rejected(spec2({**info("equity"), "instrument_id": None}))
        self.rejected(spec2({**info("equity"), "kind": None}))
        self.rejected(spec2({**panel("p1", kind="chart"), "volume": None}))

    def test_old_rows_in_the_database_still_read(self) -> None:
        # a version 1 row stored by 4.1 is listed unchanged by this version
        made = self.post("Row", spec(panel("p1"))).json()
        listed = self.c.get(URL).json()["layouts"][0]
        self.assertEqual(listed["spec"], made["spec"])
        self.assertFalse(listed["invalid"])


class TestDatabase(unittest.TestCase):
    def test_table_creation_is_idempotent_and_old_databases_gain_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "platform.db"
            # an "old" database: the tables of a release before 4.1 only
            old = sqlite3.connect(path)
            old.executescript(
                "CREATE TABLE strategies (id TEXT PRIMARY KEY, name TEXT);"
                "CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at REAL NOT NULL);"
            )
            old.execute("INSERT INTO strategies VALUES ('s1','kept')")
            old.commit()
            old.close()
            for _ in range(3):  # open it again and again: no error, no data loss
                db = Database(path)
                try:
                    tables = {
                        r["name"]
                        for r in db.all("SELECT name FROM sqlite_master WHERE type='table'")
                    }
                    self.assertIn("monitor_layouts", tables)
                    self.assertEqual(layouts.LayoutStore(db).list_all(), [])
                finally:
                    db.close()
            db = Database(path)
            try:
                store = layouts.LayoutStore(db)
                made = store.create(
                    "Persisted", layouts.LayoutSpec.model_validate(spec()), is_default=True
                )
            finally:
                db.close()
            db = Database(path)  # a restart keeps it
            try:
                self.assertEqual(layouts.LayoutStore(db).get(made["id"]), made)
                self.assertEqual(
                    db.one("SELECT name FROM strategies WHERE id='s1'"), {"name": "kept"}
                )
            finally:
                db.close()

    def test_spec_is_not_mutated_by_validation(self) -> None:
        raw = spec()
        before = copy.deepcopy(raw)
        layouts.LayoutSpec.model_validate(raw)
        self.assertEqual(raw, before)


if __name__ == "__main__":
    unittest.main()
