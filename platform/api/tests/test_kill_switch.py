"""
Patch 3.3 - the kill switch and the isolation numbers in the API (multi engine): the endpoint, the
request file the node reads, the node's report, mainnet without arming or phrase, every error, the
finalisation when nobody waited, and the watchdog / budget / risk-cap fields of the deployment list.
"""

from __future__ import annotations

import json
import time
import unittest
from typing import Any
from unittest import mock

from platform_api import deployments as deployments_mod
from platform_api import main as main_mod
from platform_api import manifest
from platform_api.main import deployment_state_of

from .test_multi_deployments import BTC, ETH, SOL, MultiBase
from .test_multi_instrument_deployments import MultiInstrumentBase

KILL_ID = "kill-test-0001"


def node_kill(**overrides: Any) -> dict[str, Any]:
    """
    What the node reports for an instance whose kill is finished.
    """
    return {
        "kill_id": KILL_ID,
        "state": "done",
        "ok": True,
        "requested_at": "2026-11-06T10:00:00Z",
        "finished_at": time.time(),
        "steps": [
            {"step": "disable_new_orders", "ok": True, "detail": "x"},
            {"step": "cancel_orders", "ok": True, "opened": 2, "cancelled": 2, "remaining": 0},
            {"step": "close_positions", "ok": True, "opened": 1, "closed": 1, "remaining": 0},
            {"step": "remove_strategy", "ok": True},
        ],
        "orders_cancelled": 2,
        "orders_remaining": 0,
        "positions_closed": 1,
        "positions_remaining": 0,
        "errors": [],
        **overrides,
    }


class KillBase(MultiBase):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.multiple(main_mod, KILL_WAIT_SECS=0.4, KILL_POLL_SECS=0.05)
        patcher.start()
        self.addCleanup(patcher.stop)

    def records(self, *deployments: dict[str, Any], kill: dict[str, Any] | None = None) -> list:
        out = []
        for d in deployments:
            out.append(
                {
                    "id": d["id"],
                    "deployment_id": d["id"],
                    "instrument_id": d["instrument_id"],
                    "slot": d["slot"],
                    "nautilus_strategy_id": d["nautilus_strategy_id"],
                    "state": "killed" if kill else "loaded",
                    "kill": kill,
                }
            )
        return out

    def publish(
        self, *deployments: dict[str, Any], kill: dict[str, Any] | None = None, **kw: Any
    ) -> None:
        fields: dict[str, Any] = {
            "key_pairs": self.keys,
            "mainnet_confirm_set": True,
            "deployments": self.records(*deployments, kill=kill),
        }
        fields.update(kw)
        self.env.publish_node_status(**fields)

    def kill(self, deployment_id: str, **body: Any) -> Any:
        with mock.patch.object(deployments_mod, "new_id", lambda: KILL_ID):
            return self.c.post(
                f"/api/deployments/{deployment_id}/kill", json=body, headers=self.env.mh
            )

    def kill_dir(self) -> Any:
        return self.env.config.deploy_dir / "kill"


class TestKillEndpoint(KillBase):
    def test_a_finished_kill_returns_the_report_and_stops_only_that_deployment(self) -> None:
        a, b = self.ok(BTC), self.ok(ETH)
        self.publish(a, b)
        # the node answers while the endpoint waits: here the answer is there from the start
        self.env.publish_node_status(
            key_pairs=self.keys,
            mainnet_confirm_set=True,
            deployments=[*self.records(a, kill=node_kill()), *self.records(b)],
        )
        r = self.kill(a["id"], reason="runaway")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["state"], "done")
        self.assertTrue(body["ok"])
        self.assertEqual(
            (body["orders_cancelled"], body["positions_closed"], body["positions_remaining"]),
            (2, 1, 0),
        )
        self.assertEqual(body["instances"][0]["instrument_id"], BTC)
        self.assertEqual(
            [s["step"] for s in body["instances"][0]["steps"]],
            ["disable_new_orders", "cancel_orders", "close_positions", "remove_strategy"],
        )
        # its row is stopped, its manifest and the request are gone, the other deployment is untouched
        row = self.c.get(f"/api/deployments/{a['id']}").json()
        self.assertEqual((row["state"], row["stop_reason"]), ("stopped", "killed (emergency stop)"))
        self.assertEqual(self.files(), [f"{b['id']}.json"])
        self.assertEqual(list(self.kill_dir().glob("*.json")), [])
        self.assertEqual([d["id"] for d in self.listing()["active"]], [b["id"]])
        # the audit log has the request and the report
        actions = {e["action"]: e for e in self.c.get("/api/audit").json()["entries"]}
        self.assertEqual(actions["kill_requested"]["detail"]["reason"], "runaway")
        self.assertEqual(actions["kill"]["detail"]["positions_closed"], 1)

    def test_the_request_file_is_what_the_node_reads(self) -> None:
        a = self.ok(BTC)
        self.publish(a)
        r = self.kill(a["id"])
        self.assertEqual(r.status_code, 202)  # the node has not answered
        request = manifest.read_kill_request(self.env.config.deploy_dir, a["id"])
        self.assertEqual(request["kill_id"], KILL_ID)
        self.assertEqual(request["deployment_id"], a["id"])
        # the deployment is still active and its manifest is still there until the node reports
        self.assertEqual(self.c.get(f"/api/deployments/{a['id']}").json()["state"], "active")
        self.assertEqual(self.files(), [f"{a['id']}.json"])

    def test_a_kill_the_node_has_not_finished_answers_202_and_the_progress(self) -> None:
        a = self.ok(BTC)
        self.publish(a)
        r = self.kill(a["id"])
        self.assertEqual(r.status_code, 202)
        body = r.json()
        self.assertEqual((body["state"], body["kill_id"]), ("pending", KILL_ID))
        self.assertEqual(body["instances"][0]["instrument_id"], BTC)
        status = self.c.get(f"/api/deployments/{a['id']}/kill").json()
        self.assertEqual(status["state"], "pending")
        # the node finishes later; asking again (or listing) finalises it exactly once
        self.publish(a, kill=node_kill())
        status = self.c.get(f"/api/deployments/{a['id']}/kill").json()
        self.assertEqual((status["state"], status["kill_id"]), ("done", KILL_ID))
        again = self.c.get(f"/api/deployments/{a['id']}/kill").json()
        self.assertEqual(again["state"], "done")  # now read from the audit log
        self.assertEqual(again["positions_closed"], 1)
        self.assertEqual(
            len([e for e in self.c.get("/api/audit").json()["entries"] if e["action"] == "kill"]), 1
        )

    def test_listing_the_deployments_finalises_a_kill_nobody_waited_for(self) -> None:
        a, b = self.ok(BTC), self.ok(ETH)
        self.publish(a, b)
        self.assertEqual(self.kill(a["id"]).status_code, 202)
        self.env.publish_node_status(
            key_pairs=self.keys,
            mainnet_confirm_set=True,
            deployments=[*self.records(a, kill=node_kill()), *self.records(b)],
        )
        body = self.listing()
        self.assertEqual([d["id"] for d in body["active"]], [b["id"]])
        self.assertEqual(self.files(), [f"{b['id']}.json"])
        self.assertEqual(self.c.get(f"/api/deployments/{a['id']}").json()["state"], "stopped")

    def test_a_second_request_keeps_the_first_kill(self) -> None:
        a = self.ok(BTC)
        self.publish(a)
        self.kill(a["id"])
        with mock.patch.object(deployments_mod, "new_id", lambda: "kill-test-0002"):
            r = self.c.post(f"/api/deployments/{a['id']}/kill", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.json()["kill_id"], KILL_ID)
        self.assertEqual(
            len(
                [
                    e
                    for e in self.c.get("/api/audit").json()["entries"]
                    if e["action"] == "kill_requested"
                ]
            ),
            1,
        )

    def test_errors_in_the_report_are_returned_and_the_deployment_is_still_stopped(self) -> None:
        a = self.ok(BTC)
        self.publish(a)
        self.publish(
            a,
            kill=node_kill(
                ok=False,
                positions_remaining=1,
                errors=["1 position(s) still open after the kill: close them"],
            ),
        )
        r = self.kill(a["id"])
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["positions_remaining"], 1)
        self.assertIn("still open", body["errors"][0])
        self.assertEqual(self.c.get(f"/api/deployments/{a['id']}").json()["state"], "stopped")

    def test_a_kill_of_an_older_request_is_not_mistaken_for_the_current_one(self) -> None:
        a = self.ok(BTC)
        self.publish(a, kill=node_kill(kill_id="kill-old-0000"))
        r = self.kill(a["id"])
        self.assertEqual(r.status_code, 202)  # the report belongs to another kill
        self.assertEqual(self.c.get(f"/api/deployments/{a['id']}").json()["state"], "active")


class TestKillTwoCoins(MultiInstrumentBase, KillBase):
    def test_a_two_coin_deployment_is_done_only_when_every_instance_is(self) -> None:
        a = self.ok_many([BTC, ETH])
        inst = a["instances"]
        records = [
            {
                "id": f"{a['id']}:{i['slot']}",
                "deployment_id": a["id"],
                "instrument_id": i["instrument_id"],
                "slot": i["slot"],
                "nautilus_strategy_id": i["nautilus_strategy_id"],
                "state": "loaded",
                "kill": None,
            }
            for i in inst
        ]
        self.env.publish_node_status(
            key_pairs=self.keys, mainnet_confirm_set=True, deployments=records
        )
        self.assertEqual(self.kill(a["id"]).status_code, 202)
        records[0] = {**records[0], "state": "killed", "kill": node_kill()}
        self.env.publish_node_status(
            key_pairs=self.keys, mainnet_confirm_set=True, deployments=records
        )
        self.assertEqual(self.c.get(f"/api/deployments/{a['id']}/kill").json()["state"], "pending")
        records[1] = {**records[1], "state": "killed", "kill": node_kill(positions_closed=3)}
        self.env.publish_node_status(
            key_pairs=self.keys, mainnet_confirm_set=True, deployments=records
        )
        body = self.c.get(f"/api/deployments/{a['id']}/kill").json()
        self.assertEqual(body["state"], "done")
        self.assertEqual((body["positions_closed"], len(body["instances"])), (4, 2))


class TestKillOnMainnet(KillBase):
    def test_mainnet_needs_neither_phrase_nor_arming(self) -> None:
        self.env.set_mode("mainnet")
        a = self.ok(BTC, confirm_phrase=manifest.MAINNET_PHRASE)
        self.publish(a, mainnet_confirm_set=False)  # not even the node's confirmation is checked
        r = self.kill(a["id"])  # no confirm_phrase in the body
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(r.json()["state"], "pending")
        self.publish(a, kill=node_kill())
        self.assertEqual(self.c.get(f"/api/deployments/{a['id']}/kill").json()["state"], "done")

    def test_a_deployment_waiting_for_its_resume_can_still_be_killed(self) -> None:
        self.env.set_mode("mainnet")
        a = self.ok(BTC, confirm_phrase=manifest.MAINNET_PHRASE)
        records = self.records(a)
        records[0]["state"] = "paused_restart"
        self.env.publish_node_status(
            key_pairs=self.keys, mainnet_confirm_set=True, deployments=records
        )
        self.assertEqual(self.kill(a["id"]).status_code, 202)

    def test_the_body_cannot_carry_other_fields(self) -> None:
        a = self.ok(BTC)
        self.publish(a)
        r = self.c.post(
            f"/api/deployments/{a['id']}/kill", json={"confirm_phrase": "x"}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 422)


class TestKillErrors(KillBase):
    def test_an_unknown_or_stopped_deployment_is_404(self) -> None:
        r = self.kill("00000000-0000-0000-0000-000000000000")
        self.assertEqual((r.status_code, r.json()["error"]), (404, "not_active"))
        a = self.ok(BTC)
        self.c.post(f"/api/deployments/{a['id']}/stop", json={}, headers=self.env.mh)
        r = self.kill(a["id"])
        self.assertEqual((r.status_code, r.json()["error"]), (404, "not_active"))
        self.assertEqual(
            self.c.get("/api/deployments/00000000-0000-0000-0000-000000000000/kill").status_code,
            404,
        )

    def test_a_silent_node_cannot_kill_and_nothing_is_written(self) -> None:
        a = self.ok(BTC)
        self.env.publish_node_status(
            key_pairs=self.keys, ts=time.time() - 120, deployments=self.records(a)
        )
        r = self.kill(a["id"])
        self.assertEqual((r.status_code, r.json()["error"]), (503, "node_unavailable"))
        self.assertIn("close it on Bybit", r.json()["message"])
        self.assertFalse(self.kill_dir().exists() and list(self.kill_dir().glob("*.json")))
        self.assertEqual(self.c.get(f"/api/deployments/{a['id']}").json()["state"], "active")

    def test_a_node_without_the_deployment_cannot_kill_it(self) -> None:
        a = self.ok(BTC)
        self.publish()  # the node reports no deployments yet
        r = self.kill(a["id"])
        self.assertEqual((r.status_code, r.json()["error"]), (409, "not_on_node"))

    def test_a_node_on_the_single_engine_cannot_kill_one_deployment(self) -> None:
        a = self.ok(BTC)
        self.publish(a, engine="single")
        r = self.kill(a["id"])
        self.assertEqual((r.status_code, r.json()["error"]), (409, "engine_mismatch"))

    def test_the_kill_session_needs_a_login_and_the_csrf_header(self) -> None:
        a = self.ok(BTC)
        self.publish(a)
        self.assertEqual(self.c.post(f"/api/deployments/{a['id']}/kill", json={}).status_code, 403)
        self.env.client.cookies.clear()
        self.assertEqual(
            self.c.post(
                f"/api/deployments/{a['id']}/kill", json={}, headers=self.env.mh
            ).status_code,
            401,
        )

    def test_the_status_of_a_deployment_never_killed_is_none(self) -> None:
        a = self.ok(BTC)
        self.assertEqual(self.c.get(f"/api/deployments/{a['id']}/kill").json(), {"state": "none"})


class TestExitsOfAnotherVersionsStrategy(KillBase):
    """A stored strategy that names a model this version lacks: no new deploy, but every exit works."""

    def spoil(self, deployment: dict[str, Any]) -> None:
        db = self.env.app.state.platform.db
        row = db.get_version(deployment["strategy_id"], deployment["strategy_version"])
        graph = json.loads(row["graph_json"])
        graph["nodes"].append(
            {"id": "k", "type": "kronos_forecast", "params": {"model": "another-model"}}
        )
        db.execute(
            "UPDATE strategy_versions SET graph_json = ? WHERE strategy_id = ? AND version = ?",
            (json.dumps(graph), deployment["strategy_id"], deployment["strategy_version"]),
        )

    def test_the_kill_switch_still_works(self) -> None:
        a = self.ok(BTC)
        self.spoil(a)
        self.publish(a)
        r = self.kill(a["id"])
        self.assertEqual(r.status_code, 202, r.text)

    def test_stop_and_flatten_still_work(self) -> None:
        a, b = self.ok(BTC), self.ok(ETH)
        self.spoil(a)
        self.spoil(b)
        self.publish(a, b)
        stop = f"/api/deployments/{a['id']}/stop"
        r = self.c.post(stop, json={"flatten": True}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        r = self.c.post(f"/api/deployments/{b['id']}/stop", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)


class TestSingleEngineKill(KillBase):
    engine = "single"

    def test_the_single_engine_refuses_the_kill_and_points_to_stop_and_flatten(self) -> None:
        d = self.ok(BTC)
        r = self.kill(d["id"])
        self.assertEqual((r.status_code, r.json()["error"]), (409, "kill_needs_multi_engine"))
        self.assertIn("stop or flatten", r.json()["message"])
        self.assertEqual(self.c.get(f"/api/deployments/{d['id']}").json()["state"], "active")


class TestIsolationFieldsInTheList(KillBase):
    def test_the_list_carries_the_budget_the_watchdog_the_risk_note_and_the_alerts(self) -> None:
        a, b = self.ok(BTC), self.ok(ETH)
        records = self.records(a, b)
        records[0].update(
            risk_cap="code-only",
            risk_cap_note="no engine cap for this coin",
            watchdog={
                "p50_ms": 1.0,
                "p99_ms": 250.0,
                "max_ms": 2400.0,
                "alert": "p99 handler time 250 ms",
                "calls": 90,
            },
            order_budget={"rate_per_sec": 5.0, "share_per_sec": 5.0, "dropped": 0, "alert": None},
        )
        records[1].update(
            risk_cap="engine+code",
            watchdog={"p50_ms": 0.2, "p99_ms": 1.0, "max_ms": 3.0, "alert": None, "calls": 90},
            order_budget={"rate_per_sec": 5.0, "alert": "4 new order(s) dropped"},
        )
        self.env.publish_node_status(
            key_pairs=self.keys, mainnet_confirm_set=True, deployments=records
        )
        by_id = {d["id"]: d for d in self.listing()["active"]}
        first = by_id[a["id"]]["instances"][0]
        self.assertEqual(first["risk_cap"], "code-only")
        self.assertEqual(first["risk_cap_note"], "no engine cap for this coin")
        self.assertEqual(first["watchdog"]["p99_ms"], 250.0)
        self.assertEqual(first["order_budget"]["rate_per_sec"], 5.0)
        self.assertEqual(
            [(x["kind"], x["instrument_id"]) for x in by_id[a["id"]]["alerts"]], [("watchdog", BTC)]
        )
        self.assertIn("p99 handler time", by_id[a["id"]]["alerts"][0]["text"])
        self.assertEqual(
            [(x["kind"], x["instrument_id"]) for x in by_id[b["id"]]["alerts"]],
            [("order_budget", ETH)],
        )

    def test_an_older_node_without_the_fields_gives_nulls_and_no_alerts(self) -> None:
        a = self.ok(BTC)
        self.env.publish_node_status(
            key_pairs=self.keys, deployments=[{"id": a["id"], "state": "loaded"}]
        )
        row = self.listing()["active"][0]
        inst = row["instances"][0]
        self.assertEqual((inst["watchdog"], inst["order_budget"], inst["kill"]), (None, None, None))
        self.assertEqual(row["alerts"], [])


INCOMPLETE = {
    "state": "incomplete",
    "ok": False,
    "positions_remaining": 1,
    "orders_remaining": 0,
    "errors": ["the exit did not finish within 30 s (1 position(s), 0 order(s) still open)"],
    "alert": "KILL INCOMPLETE: 1 position(s) and 0 order(s) of BTCUSDT-LINEAR.BYBIT still open (GraphStrategy-X): close them on Bybit, then Stop this deployment",
}


class TestIncompleteKill(KillBase):
    def incomplete(self, a: dict[str, Any]) -> None:
        records = self.records(a, kill=node_kill(**INCOMPLETE))
        records[0]["state"] = "kill_incomplete"
        self.env.publish_node_status(
            key_pairs=self.keys, mainnet_confirm_set=True, deployments=records
        )

    def test_an_incomplete_kill_is_not_finalised_and_stays_visible(self) -> None:
        a, b = self.ok(BTC), self.ok(ETH)
        self.publish(a, b)
        self.assertEqual(self.kill(a["id"]).status_code, 202)
        self.incomplete(a)
        r = self.c.get(f"/api/deployments/{a['id']}/kill")
        self.assertEqual(
            (r.json()["state"], r.json()["ok"], r.json()["positions_remaining"]),
            ("incomplete", False, 1),
        )
        body = self.listing()  # the list must NOT finalise it
        row = next(d for d in body["active"] if d["id"] == a["id"])
        self.assertEqual(row["state"], "active")
        self.assertEqual(row["deployment_state"], "kill_incomplete")
        self.assertEqual([x["kind"] for x in row["alerts"]], ["kill_incomplete"])
        self.assertIn("KILL INCOMPLETE", row["alerts"][0]["text"])
        self.assertEqual(self.files(), sorted([f"{a['id']}.json", f"{b['id']}.json"]))
        self.assertIsNotNone(manifest.read_kill_request(self.env.config.deploy_dir, a["id"]))
        self.assertEqual(self.deploy(BTC).status_code, 409)  # its coin stays taken

    def test_the_kill_endpoint_answers_at_once_with_an_incomplete_report(self) -> None:
        a = self.ok(BTC)
        self.incomplete(a)
        r = self.kill(a["id"])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["state"], "incomplete")
        self.assertEqual(self.c.get(f"/api/deployments/{a['id']}").json()["state"], "active")

    def test_stop_finalises_an_incomplete_kill_and_audits_what_stayed_open(self) -> None:
        a = self.ok(BTC)
        self.publish(a)
        self.kill(a["id"])
        self.incomplete(a)
        r = self.c.post(f"/api/deployments/{a['id']}/stop", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.files(), [])
        self.assertIsNone(manifest.read_kill_request(self.env.config.deploy_dir, a["id"]))
        entries = [e for e in self.c.get("/api/audit").json()["entries"] if e["action"] == "kill"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["detail"]["state"], "incomplete")
        self.assertEqual(entries[0]["detail"]["positions_remaining"], 1)


class TestIncompleteAlertFallback(KillBase):
    def test_an_alert_without_text_from_the_node_still_says_to_stop_the_deployment(self) -> None:
        a = self.ok(BTC)
        records = self.records(
            a, kill=node_kill(state="incomplete", ok=False, positions_remaining=1)
        )
        self.env.publish_node_status(
            key_pairs=self.keys, mainnet_confirm_set=True, deployments=records
        )
        row = self.listing()["active"][0]
        self.assertTrue(
            row["alerts"][0]["text"].endswith("close them on Bybit, then Stop this deployment")
        )


class TestKilledState(unittest.TestCase):
    def test_an_incomplete_kill_has_its_own_overall_state(self) -> None:
        self.assertEqual(deployment_state_of(["kill_incomplete"]), "kill_incomplete")
        self.assertEqual(deployment_state_of(["loaded", "kill_incomplete"]), "kill_incomplete")

    def test_a_killed_deployment_waiting_to_be_finalised_has_its_own_overall_state(self) -> None:
        self.assertEqual(deployment_state_of(["killed"]), "killed")
        self.assertEqual(deployment_state_of(["killed", "killed"]), "killed")
        self.assertEqual(deployment_state_of(["killed", "loaded"]), "degraded")
        self.assertEqual(deployment_state_of(["loaded"]), "running")


class TestKillRequestsInTheService(KillBase):
    def test_a_stale_request_for_a_deployment_that_is_gone_is_cleaned_up(self) -> None:
        a = self.ok(BTC)
        self.publish(a)
        self.kill(a["id"])
        self.c.post(f"/api/deployments/{a['id']}/stop", json={}, headers=self.env.mh)
        self.assertIsNone(
            manifest.read_kill_request(self.env.config.deploy_dir, a["id"])
        )  # Stop removed it
        manifest.write_kill_request(self.env.config.deploy_dir, a["id"], "kill-late-0001", "now")
        self.assertIsNotNone(manifest.read_kill_request(self.env.config.deploy_dir, a["id"]))
        self.listing()  # finalize_kills drops a request for a deployment that is no longer active
        self.assertIsNone(manifest.read_kill_request(self.env.config.deploy_dir, a["id"]))

    def test_other_coins_keep_running_after_a_kill_and_the_coin_can_be_used_again(self) -> None:
        a, b = self.ok(BTC), self.ok(ETH)
        self.publish(a, b)
        self.kill(a["id"])
        self.env.publish_node_status(
            key_pairs=self.keys,
            mainnet_confirm_set=True,
            deployments=[*self.records(a, kill=node_kill()), *self.records(b)],
        )
        self.listing()
        self.assertEqual(self.deploy(BTC).status_code, 200)  # the killed deployment's coin is free
        self.assertEqual(self.deploy(ETH).status_code, 409)  # the running one's is not
        self.assertEqual(self.deploy(SOL).status_code, 200)
