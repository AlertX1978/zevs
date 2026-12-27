"""
Patch D70 - the "Real-money trading" switch in Settings (API side).

The switch replaces the hand-typed `BYBIT_MAINNET_CONFIRM` line: one click for a signed-in session, no password,
no phrase. It lives in the MAINNET node's own `settings.json` (never the demo node's), changes nothing else, and
cannot be turned off while an order-placing mainnet deployment is active. The deploy gate reads what the mainnet
node publishes, so an old node that does not know the switch can never be opened by it.
"""

from __future__ import annotations

import json
from typing import Any
from unittest import mock

from platform_api import nodes, runtime_settings

from .helpers import ORIGIN, PASSWORD, Env, logged_in_env
from .test_d63_gates import Mainnet
from .test_two_nodes import BTC, ETH

URL = "/api/settings/mainnet-trading"
ACTION = "settings_mainnet_trading"


class Switch(Mainnet):
    """
    A lab with both nodes up, the real-money gate still closed on the mainnet node.
    """

    def setUp(self) -> None:
        super().setUp()
        self.up(mainnet_confirm_set=False)

    # ---- helpers ------------------------------------------------------------------------------
    def put(self, enabled: Any = True, headers: dict[str, str] | None = None, **extra: Any):
        return self.c.put(
            URL,
            json={"enabled": enabled, **extra},
            headers=self.env.mh if headers is None else headers,
        )

    def stored(self) -> dict[str, Any]:
        loaded = runtime_settings.read_settings(self.main_dir)
        assert loaded is not None
        return loaded[0]

    def switch_on(self) -> bool:
        return runtime_settings.mainnet_switch_on(self.stored())

    def audit(self) -> list[dict[str, Any]]:
        rows = self.env.app.state.platform.db.list_audit(500)
        return [r for r in rows if r["action"] == ACTION]

    def demo_bytes(self) -> bytes:
        return (self.demo_dir / runtime_settings.SETTINGS_FILE).read_bytes()

    def view(self) -> dict[str, Any]:
        r = self.c.get("/api/settings")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["mainnet_gate"]

    def node_opens(self, source: str = "switch") -> None:
        self.up(mainnet_confirm_set=True, mainnet_gate_source=source)


class TestTheRoute(Switch):
    def test_one_click_turns_it_on_and_off_with_nothing_typed(self) -> None:
        self.assertFalse(self.switch_on())
        r = self.put(True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["changed"], True)
        self.assertEqual((r.json()["enabled"], r.json()["previous"]), (True, False))
        self.assertTrue(r.json()["node_restarts"])
        self.assertTrue(self.switch_on())
        off = self.put(False)
        self.assertEqual(off.status_code, 200, off.text)
        self.assertEqual((off.json()["changed"], off.json()["enabled"]), (True, False))
        self.assertFalse(self.switch_on())
        # the stored document is a normal valid one: no stray key left behind
        self.assertNotIn(runtime_settings.MAINNET_TRADING_KEY, self.stored())

    def test_it_is_idempotent_and_the_second_call_writes_and_audits_nothing(self) -> None:
        self.put(True)
        before = (self.main_dir / runtime_settings.SETTINGS_FILE).read_bytes()
        again = self.put(True)
        self.assertEqual(again.status_code, 200)
        self.assertEqual((again.json()["changed"], again.json()["node_restarts"]), (False, False))
        self.assertEqual((self.main_dir / runtime_settings.SETTINGS_FILE).read_bytes(), before)
        self.assertEqual(len(self.audit()), 1)
        self.put(False)
        self.put(False)
        self.assertEqual(len(self.audit()), 2)

    def test_the_body_is_one_strict_boolean(self) -> None:
        for bad in ("true", "yes", 1, 0, None, [], {}):
            r = self.put(bad)
            self.assertEqual(r.status_code, 422, repr(bad))
        for extra in ({"password": PASSWORD}, {"confirm_phrase": "x"}, {"anything": 1}):
            self.assertEqual(self.put(True, **extra).status_code, 422, extra)
        self.assertEqual(self.c.put(URL, json={}, headers=self.env.mh).status_code, 422)
        self.assertFalse(self.switch_on())
        self.assertEqual(self.audit(), [])

    def test_turning_it_on_places_no_order_and_deploys_nothing(self) -> None:
        self.put(True)
        self.assertEqual(self.files(self.main_dir), [])
        self.assertEqual(self.files(self.demo_dir), [])
        self.assertEqual(self.c.get("/api/deployments").json()["active_all"], [])
        for _ in range(2):
            self.put(False)
            self.put(True)
        self.assertEqual(self.files(self.main_dir), [])
        self.assertEqual(self.c.get("/api/deployments").json()["history_all"], [])

    def test_a_demo_node_file_is_byte_identical_with_the_switch_on_and_off(self) -> None:
        before = self.demo_bytes()
        mainnet_before = (self.main_dir / runtime_settings.SETTINGS_FILE).read_bytes()
        self.put(True)
        self.assertEqual(self.demo_bytes(), before)
        self.assertNotEqual(
            (self.main_dir / runtime_settings.SETTINGS_FILE).read_bytes(), mainnet_before
        )
        self.assertNotIn(b"mainnet_trading", self.demo_bytes())
        self.put(False)
        self.assertEqual(self.demo_bytes(), before)

    def test_every_change_is_audited_with_the_old_and_the_new_value(self) -> None:
        self.put(True)
        self.put(False)
        rows = sorted(self.audit(), key=lambda r: r["id"])
        self.assertEqual(
            [(r["detail"]["from"], r["detail"]["to"]) for r in rows], [(False, True), (True, False)]
        )
        for row in rows:
            self.assertEqual(row["actor"], "platform-api")
            self.assertEqual(set(row["detail"]), {"from", "to", "client"})
            self.assertNotIn(PASSWORD, json.dumps(row))

    def test_a_refused_change_leaves_no_audit_entry_and_no_change(self) -> None:
        self.put(True)
        self.node_opens()
        self.live()
        self.assertEqual(self.put(False).status_code, 409)
        self.assertEqual(len(self.audit()), 1)
        self.assertTrue(self.switch_on())


class TestWhoMayCallIt(Switch):
    def test_without_a_session_it_answers_401_and_changes_nothing(self) -> None:
        self.c.cookies.clear()
        r = self.put(True)
        self.assertEqual(r.status_code, 401)
        self.assertFalse(self.switch_on())
        self.assertEqual(self.audit(), [])

    def test_without_the_csrf_header_it_answers_403_and_changes_nothing(self) -> None:
        for headers in (ORIGIN, {**ORIGIN, "X-CSRF-Token": "x" * 40}):
            r = self.put(True, headers=headers)
            self.assertEqual(r.status_code, 403, headers)
            self.assertIn("csrf_invalid", r.text)
        self.assertFalse(self.switch_on())
        self.assertEqual(self.audit(), [])

    def test_a_request_from_another_site_is_refused(self) -> None:
        token = {"X-CSRF-Token": self.env.csrf}
        for headers in (
            {**token, "Origin": "https://evil.example"},
            {**token, "Origin": "null"},
            {**token},
            {**token, "Origin": "http://localhost", "Host": "evil.example"},
        ):
            self.assertEqual(self.put(True, headers=headers).status_code, 403, headers)
        for content_type, data in (
            ("application/x-www-form-urlencoded", "enabled=true"),
            ("text/plain", '{"enabled": true}'),
        ):
            r = self.c.put(URL, content=data, headers={**self.env.mh, "Content-Type": content_type})
            self.assertGreaterEqual(r.status_code, 400, content_type)
        self.assertFalse(self.switch_on())

    def test_a_get_never_changes_it(self) -> None:
        self.assertEqual(self.c.get(URL, headers=self.env.mh).status_code, 405)
        self.assertFalse(self.switch_on())


class TestTurningItOffWithDeploymentsActive(Switch):
    def deploy_live(self, instrument: str | None = None) -> dict[str, Any]:
        self.put(True)
        self.node_opens()
        return self.live(instrument) if instrument else self.live()

    def test_it_is_refused_with_a_plain_409_that_names_the_deployment(self) -> None:
        dep = self.deploy_live()
        r = self.put(False)
        self.assertEqual(
            (r.status_code, r.json()["error"]), (409, "mainnet_trading_deployments_active")
        )
        self.assertIn("EMA", r.json()["message"])
        self.assertIn("Stop it first", r.json()["message"])
        self.assertIn("Nothing was changed", r.json()["message"])
        self.assertEqual([d["id"] for d in r.json()["deployments"]], [dep["id"]])
        self.assertTrue(self.switch_on())
        # nothing was stopped, paused or flattened
        self.assertEqual(len(self.files(self.main_dir)), 1)
        self.assertEqual(self.status_of(dep["id"])["state"], "active")
        self.assertEqual(len(self.audit()), 1)  # only the turning on

    def test_the_text_names_every_deployment_and_says_them(self) -> None:
        self.deploy_live()
        self.live(ETH)
        r = self.put(False)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(len(r.json()["deployments"]), 2)
        self.assertIn("Stop them first", r.json()["message"])

    def test_the_settings_view_says_what_blocks_it(self) -> None:
        dep = self.deploy_live()
        blocked = self.view()["switch"]["blocked_off_by"]
        self.assertEqual([b["id"] for b in blocked], [dep["id"]])

    def test_it_is_refused_whatever_source_opened_the_gate(self) -> None:
        self.deploy_live()
        self.node_opens("both")
        self.assertEqual(self.put(False).status_code, 409)

    def test_a_dry_run_does_not_block_it(self) -> None:
        self.put(True)
        self.node_opens()
        self.live(dry_run=True)
        self.assertEqual(self.put(False).status_code, 200)

    def test_after_the_deployment_is_stopped_it_can_be_turned_off(self) -> None:
        dep = self.deploy_live()
        self.assertEqual(self.put(False).status_code, 409)
        self.stop(dep["id"])
        r = self.put(False)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(self.switch_on())

    def test_turning_it_on_again_is_always_allowed(self) -> None:
        self.deploy_live()
        self.assertEqual(self.put(True).status_code, 200)


class TestTheSettingsView(Switch):
    def test_default_is_off_and_the_steps_point_to_settings_only(self) -> None:
        gate = self.view()
        self.assertEqual((gate["set"], gate["source"]), (False, None))
        self.assertEqual(gate["switch"]["on"], False)
        self.assertTrue(gate["switch"]["available"])
        self.assertTrue(gate["switch"]["node_running"])
        self.assertFalse(gate["switch"]["pending"])
        text = " ".join(gate["steps"])
        self.assertIn("Real-money trading", text)
        for word in (".env", "docker", "compose", "BYBIT_MAINNET_CONFIRM", "editor"):
            self.assertNotIn(word, text)
        # the old fields stay for an older page
        self.assertEqual(gate["required_value"], "I_UNDERSTAND_REAL_FUNDS")

    def test_it_follows_the_switch_and_the_node(self) -> None:
        self.put(True)
        waiting = self.view()
        self.assertEqual((waiting["set"], waiting["switch"]["on"]), (False, True))
        self.assertTrue(waiting["switch"]["pending"])  # the node has not picked it up yet
        self.node_opens("switch")
        done = self.view()
        self.assertEqual((done["set"], done["source"]), (True, "switch"))
        self.assertFalse(done["switch"]["pending"])
        self.put(False)
        closing = self.view()
        self.assertEqual((closing["set"], closing["switch"]["pending"]), (True, True))
        self.up(mainnet_confirm_set=False, mainnet_gate_source=None)
        self.assertEqual(self.view()["set"], False)

    def test_the_old_env_line_is_reported_as_the_source_and_never_pending(self) -> None:
        self.node_opens("env")
        gate = self.view()
        self.assertEqual((gate["set"], gate["source"], gate["switch"]["on"]), (True, "env", False))
        self.assertFalse(gate["switch"]["pending"])  # nothing to wait for
        self.put(True)
        self.node_opens("both")
        self.assertFalse(self.view()["switch"]["pending"])

    def test_a_node_of_older_code_that_says_only_yes_is_taken_as_the_env_line(self) -> None:
        self.up(mainnet_confirm_set=True)  # no `mainnet_gate_source`
        self.assertEqual(self.view()["source"], "env")

    def test_a_node_of_older_code_never_opens_on_the_switch(self) -> None:
        # the file says on, the old node (no switch support) keeps saying closed: the page says it is pending
        self.put(True)
        gate = self.view()
        self.assertEqual((gate["set"], gate["switch"]["pending"]), (False, True))

    def test_while_the_mainnet_node_publishes_nothing_the_switch_is_all_that_is_known(self) -> None:
        del self.env.redis.values[self.cfg.mainnet_node_status_key]
        gate = self.view()
        self.assertEqual((gate["set"], gate["switch"]["node_running"]), (None, False))
        self.put(True)
        gate = self.view()
        self.assertEqual((gate["set"], gate["source"]), (True, "switch"))
        self.assertFalse(gate["switch"]["pending"])

    def test_an_unreadable_file_reads_as_off_with_the_reason_and_the_switch_repairs_it(
        self,
    ) -> None:
        (self.main_dir / runtime_settings.SETTINGS_FILE).write_text("{broken")
        gate = self.view()
        self.assertFalse(gate["switch"]["on"])
        self.assertIn("not valid JSON", gate["switch"]["error"])
        r = self.put(True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(self.switch_on())
        self.assertIsNone(self.view()["switch"]["error"])

    def test_a_malformed_stored_value_reads_as_off(self) -> None:
        path = self.main_dir / runtime_settings.SETTINGS_FILE
        doc = json.loads(path.read_text())
        doc["mainnet_trading"] = "true"
        path.write_text(json.dumps(doc))
        self.assertFalse(self.view()["switch"]["on"])
        self.assertEqual(self.put(False).json()["changed"], False)

    def test_the_settings_page_without_a_second_node_has_no_switch(self) -> None:
        one = logged_in_env()
        self.addCleanup(one.close)
        gate = one.client.get("/api/settings").json()["mainnet_gate"]
        self.assertFalse(gate["switch"]["available"])
        self.assertFalse(gate["switch"]["on"])
        r = one.client.put(URL, json={"enabled": True}, headers=one.mh)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "mainnet_node_unavailable"))


class TestTheMirrorKeepsTheSwitch(Switch):
    def test_a_change_on_the_demo_side_never_loses_it(self) -> None:
        self.put(True)
        for call in (
            lambda: self.c.put(
                "/api/settings/paper",
                json={"starting_balance": 5000, "leverage": 2},
                headers=self.env.mh,
            ),
            lambda: self.c.post("/api/settings/paper/reset", json={}, headers=self.env.mh),
            lambda: self.env.put_keys("testnet"),
        ):
            self.assertEqual(call().status_code, 200)
            self.assertTrue(self.switch_on())
        service = self.env.app.state.platform.settings
        service.sync_mainnet()
        self.assertTrue(self.switch_on())

    def test_a_key_change_still_moves_the_key_revision_next_to_the_switch(self) -> None:
        self.put(True)
        before = self.stored()["key_revisions"]["mainnet"]
        r = self.env.put_keys("mainnet", confirm_phrase="TRADE REAL MONEY ON MAINNET")
        self.assertEqual(r.status_code, 200, r.text)
        doc = self.stored()
        self.assertEqual(doc["key_revisions"]["mainnet"], before + 1)
        self.assertTrue(runtime_settings.mainnet_switch_on(doc))

    def test_the_mirror_never_turns_it_on_by_itself(self) -> None:
        service = self.env.app.state.platform.settings
        self.c.post("/api/settings/paper/reset", json={}, headers=self.env.mh)
        service.sync_mainnet()
        self.assertFalse(self.switch_on())

    def test_a_switch_written_into_the_demo_document_never_reaches_the_mainnet_file(self) -> None:
        demo = dict(self.env.settings_doc())
        demo[runtime_settings.MAINNET_TRADING_KEY] = True
        runtime_settings.write_settings(self.demo_dir, demo)
        self.assertTrue(runtime_settings.mainnet_switch_on(self.env.settings_doc()))
        for call in (
            lambda: self.c.post("/api/settings/paper/reset", json={}, headers=self.env.mh),
            lambda: self.env.put_keys("testnet"),
        ):
            self.assertEqual(call().status_code, 200)
            self.assertFalse(self.switch_on())
        self.env.app.state.platform.settings.sync_mainnet()
        self.assertFalse(self.switch_on())

    def test_a_demo_side_document_never_carries_the_key(self) -> None:
        main = self.env.settings_doc()
        doc = nodes.mainnet_settings_document(main, "mainnet", trading=True)
        self.assertTrue(runtime_settings.mainnet_switch_on(doc))
        self.assertFalse(runtime_settings.mainnet_switch_on(main))
        self.assertFalse(
            runtime_settings.mainnet_switch_on(nodes.mainnet_settings_document(main, "mainnet"))
        )

    def test_with_no_platform_settings_yet_the_switch_still_works(self) -> None:
        env = Env(mainnet=True, init_settings=False)
        self.addCleanup(env.close)
        env.login()
        r = env.client.put(URL, json={"enabled": True}, headers=env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        loaded = runtime_settings.read_settings(env.config.mainnet_deploy_dir)
        assert loaded is not None
        self.assertTrue(runtime_settings.mainnet_switch_on(loaded[0]))


class TestWriteFailures(Switch):
    def test_a_folder_that_cannot_be_written_is_a_plain_500_and_nothing_changes(self) -> None:
        with mock.patch.object(nodes, "write_mainnet_switch", side_effect=OSError("disk")):
            r = self.put(True)
        self.assertEqual((r.status_code, r.json()["error"]), (500, "mainnet_settings_unwritable"))
        self.assertIn("Nothing was changed", r.json()["message"])
        self.assertNotIn("disk", r.text)
        self.assertFalse(self.switch_on())
        # the audit row comes first, then a "failed" row says the file was not written
        self.assertEqual(len(self.audit()), 1)
        rows = self.env.app.state.platform.db.list_audit(50)
        self.assertEqual(
            [r["action"] for r in rows if r["action"].startswith(ACTION)],
            [ACTION + "_failed", ACTION],
        )

    def test_when_the_audit_row_cannot_be_written_the_file_is_not_touched(self) -> None:
        service = self.env.app.state.platform.settings
        with mock.patch.object(service, "_audit", side_effect=RuntimeError("audit down")):
            with self.assertRaises(RuntimeError):
                self.put(True)
        self.assertFalse(self.switch_on())


class TestTheDeployGateHoldsByTheStoredSwitch(Switch):
    """
    Round 2 (B1): a mainnet deployment is never accepted while the stored switch is off, even while the node's
    published status (about to restart) still says the gate is open.
    """

    def test_switch_on_node_open_switch_off_then_a_deploy_is_refused(self) -> None:
        self.put(True)
        self.node_opens("switch")
        self.assertEqual(self.put(False).status_code, 200)
        r = self.bare()  # the node's status still says open (source switch)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "mainnet_env_gate"))
        self.assertEqual(self.files(self.main_dir), [])
        self.assertEqual(self.bare(validate_only=True).status_code, 409)
        self.assertEqual(self.view()["switch"]["blocked_off_by"], [])

    def test_the_old_env_line_keeps_the_gate_open_after_a_switch_off(self) -> None:
        for source in ("env", "both"):
            self.put(True)
            self.node_opens(source)
            self.put(False)
            self.node_opens(source)  # the node still says open, and says the line is why
            dep = self.live()
            self.assertEqual(dep["environment"], "mainnet")
            self.stop(dep["id"])

    def test_a_node_of_older_code_that_reports_no_source_counts_as_the_line(self) -> None:
        self.up(mainnet_confirm_set=True)  # no `mainnet_gate_source`
        self.assertEqual(self.bare().status_code, 200)

    def test_an_unreadable_mainnet_file_is_off(self) -> None:
        self.put(True)
        self.node_opens("switch")
        (self.main_dir / runtime_settings.SETTINGS_FILE).write_text("{broken")
        self.assertEqual(self.bare().status_code, 409)

    def test_the_view_lists_deployments_that_start_when_the_switch_is_turned_on(self) -> None:
        self.put(True)
        self.node_opens("env")
        dep = self.live()
        path = self.main_dir / runtime_settings.SETTINGS_FILE
        doc = json.loads(path.read_text())
        doc.pop(
            "mainnet_trading", None
        )  # the state the web must warn about (file lost or restored)
        path.write_text(json.dumps(doc))
        gate = self.view()
        self.assertFalse(gate["switch"]["on"])
        self.assertEqual([b["id"] for b in gate["switch"]["blocked_off_by"]], [dep["id"]])


class TestTheDeployGateReadsTheNode(Switch):
    def test_switch_on_but_the_node_not_open_yet_is_refused_with_the_new_words(self) -> None:
        self.put(True)  # the node still says closed
        r = self.bare()
        self.assertEqual((r.status_code, r.json()["error"]), (409, "mainnet_env_gate"))
        message = r.json()["message"]
        self.assertIn("Real-money trading is off", message)
        for word in (".env", "docker", "compose", "BYBIT_MAINNET_CONFIRM"):
            self.assertNotIn(word, message)
        self.assertEqual(self.files(self.main_dir), [])

    def test_once_the_node_says_open_the_deploy_goes_through_whatever_the_source(self) -> None:
        self.put(True)
        for source in ("switch", "env", "both"):
            self.node_opens(source)
            dep = self.live()
            self.assertEqual(dep["environment"], "mainnet")
            self.stop(dep["id"])

    def test_the_switch_alone_without_any_open_report_deploys_nothing(self) -> None:
        self.put(True)
        self.assertEqual(self.bare().status_code, 409)
        self.assertEqual(self.bare(validate_only=True).status_code, 409)
        self.assertEqual(self.files(self.main_dir), [])

    def test_the_demo_node_status_never_opens_it(self) -> None:
        self.env.publish_node_status(
            engine="multi", pinned_environment="demo", mainnet_confirm_set=True
        )
        self.assertEqual(self.bare().status_code, 409)

    def test_a_demo_deploy_is_not_asked_about_the_gate(self) -> None:
        self.assertEqual(self.post(BTC, "demo").status_code, 200)

    def test_the_other_kept_gates_still_apply_with_the_switch_open(self) -> None:
        self.put(True)
        self.node_opens()
        self.up(
            mainnet_confirm_set=True,
            mainnet_gate_source="switch",
            key_pairs={"demo": False, "testnet": False, "mainnet": False},
        )
        r = self.bare()
        self.assertEqual((r.status_code, r.json()["error"]), (409, "no_api_keys"))
        self.up(mainnet_confirm_set=True, mainnet_gate_source="switch", capabilities=[])
        r = self.bare()
        self.assertEqual((r.status_code, r.json()["error"]), (409, "node_lacks_size_check"))
        self.node_opens()
        self.assertEqual(self.bare(risk={}).status_code, 422)


class TestTheTextsOfTheNodeStatus(Switch):
    def test_the_node_list_no_longer_tells_the_owner_to_run_docker(self) -> None:
        del self.env.redis.values[self.cfg.mainnet_node_status_key]
        r = self.c.get("/api/node/status")
        self.assertEqual(r.status_code, 200, r.text)
        reason = r.json()["nodes"]["mainnet"]["reason"]
        self.assertNotIn("docker", reason)
        self.assertNotIn("profile", reason)
        self.assertIn("starts with the lab", reason)

    def test_no_owner_text_of_the_gate_flow_mentions_the_env_file_or_a_docker_command(self) -> None:
        from platform_api import settings_service

        for line in settings_service.MAINNET_GATE_STEPS:
            for word in (".env", "docker", "text editor"):
                self.assertNotIn(word, line)
