"""
Patch D62a - two node services behind one API: the demo node (paper) and the mainnet node (real money).

A deployment goes to the node of its environment (its folder, its status, its engine, its limits); every
other route acts on the node the deployment belongs to; the old routes keep describing the demo node.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from platform_api import manifest, runtime_settings
from platform_api.config import Config, ConfigError, load_config
from platform_api.nodes import mainnet_settings_document, sync_mainnet_settings

from .helpers import PASSWORD, SECRETS_KEY, logged_in_env
from .test_api import golden_graph

BTC = "BTCUSDT-LINEAR.BYBIT"
ETH = "ETHUSDT-LINEAR.BYBIT"
RISK = {"max_order_notional": 500, "max_position_qty": 0.02}
PHRASE = manifest.MAINNET_PHRASE
KEYS = {"demo": False, "testnet": False, "mainnet": True}


class TwoNodes(unittest.TestCase):
    environment = "mainnet"

    def setUp(self) -> None:
        self.env = logged_in_env(engine="multi", mainnet=True, mainnet_environment=self.environment)
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.cfg = self.env.config
        self.ema = self.c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        ).json()["id"]
        self.demo()
        self.up()

    def demo(self, **extra: Any) -> None:
        """
        The demo node's status: up, multi engine, and pinned to Demo (a node recreated after Patch D62a).
        """
        fields: dict[str, Any] = {"engine": "multi", "pinned_environment": "demo", **extra}
        self.env.publish_node_status(**fields)

    def up(self, **extra: Any) -> None:
        fields: dict[str, Any] = {
            "key_pairs": {"demo": False, "testnet": True, "mainnet": True},
            "mainnet_confirm_set": True,
            **extra,
        }
        self.env.publish_mainnet_status(**fields)

    def post(self, instrument: str = BTC, environment: str | None = None, **kw: Any):
        body: dict[str, Any] = {
            "strategy_id": self.ema,
            "instrument_id": instrument,
            "risk": RISK,
            **kw,
        }
        if environment:
            body["environment"] = environment
        if environment == self.environment and "confirm_phrase" not in body:
            body["confirm_phrase"] = PHRASE
        return self.c.post("/api/deployments", json=body, headers=self.env.mh)

    def ok(
        self, instrument: str = BTC, environment: str | None = None, **kw: Any
    ) -> dict[str, Any]:
        r = self.post(instrument, environment, **kw)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["deployment"]

    def files(self, folder: Path) -> list[str]:
        active = folder / "active"
        return sorted(p.name for p in active.glob("*.json")) if active.exists() else []

    @property
    def demo_dir(self) -> Path:
        return self.cfg.deploy_dir

    @property
    def main_dir(self) -> Path:
        return self.cfg.mainnet_deploy_dir

    def stop(self, deployment_id: str, **body: Any):
        return self.c.post(f"/api/deployments/{deployment_id}/stop", json=body, headers=self.env.mh)


class TestRouting(TwoNodes):
    def test_each_deployment_goes_to_the_folder_of_its_node(self) -> None:
        demo = self.ok(BTC, "demo")
        main = self.ok(ETH, self.environment)
        self.assertEqual((demo["node"], demo["environment"]), ("demo", "demo"))
        self.assertEqual((main["node"], main["environment"]), ("mainnet", self.environment))
        self.assertEqual(self.files(self.demo_dir), [f"{demo['id']}.json"])
        self.assertEqual(self.files(self.main_dir), [f"{main['id']}.json"])
        loaded = manifest.read_deployments(self.main_dir)
        self.assertEqual([e.manifest["environment"] for e in loaded], [self.environment])
        self.assertEqual(
            [e.manifest["environment"] for e in manifest.read_deployments(self.demo_dir)], ["demo"]
        )

    def test_no_environment_means_the_demo_node_as_before(self) -> None:
        dep = self.ok(BTC)
        self.assertEqual((dep["node"], dep["environment"]), ("demo", "demo"))
        self.assertEqual(self.files(self.main_dir), [])

    def test_the_same_coin_can_run_on_both_nodes_but_not_twice_on_one(self) -> None:
        self.ok(BTC, "demo")
        self.ok(BTC, self.environment)
        r = self.post(BTC, "demo")
        self.assertEqual((r.status_code, r.json()["error"]), (409, "instrument_in_use"))
        r = self.post(BTC, self.environment)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "instrument_in_use"))
        self.assertEqual(len(self.files(self.demo_dir)), 1)
        self.assertEqual(len(self.files(self.main_dir)), 1)

    def test_the_limits_are_per_node(self) -> None:
        coins = ["BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "AVAX", "LINK", "DOT", "LTC", "BNB",
                 "TRX", "ATOM", "NEAR", "APT", "ARB", "OP", "SUI", "FIL", "AAVE"]  # fmt: skip
        for coin in coins:
            self.ok(f"{coin}USDT-LINEAR.BYBIT", "demo", dry_run=True)
        r = self.post("UNIUSDT-LINEAR.BYBIT", "demo", dry_run=True)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "too_many_deployments"))
        self.ok("UNIUSDT-LINEAR.BYBIT", self.environment)  # the other node has its own room

    def test_a_request_for_an_environment_no_node_runs_is_refused(self) -> None:
        other = "testnet" if self.environment == "mainnet" else "mainnet"
        r = self.post(BTC, other, confirm_phrase=PHRASE)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "no_node_for_environment"))
        self.assertEqual(self.files(self.demo_dir) + self.files(self.main_dir), [])

    def test_the_demo_service_never_takes_a_real_environment(self) -> None:
        service = self.env.app.state.platform.deployments
        from platform_api.deployments import DeployError, DeployRequest

        with self.assertRaises(DeployError) as caught:
            service.deploy(
                DeployRequest(
                    strategy_id=self.ema,
                    instrument_id=BTC,
                    risk=RISK,
                    environment=self.environment,
                    confirm_phrase=PHRASE,
                ),
                {"ts": __import__("time").time(), "engine": "multi", "key_pairs": KEYS},
            )
        self.assertEqual(caught.exception.code, "environment_mismatch")


class TestOneNodeDown(TwoNodes):
    def test_a_mainnet_deployment_is_refused_while_the_mainnet_node_is_absent(self) -> None:
        del self.env.redis.values[self.cfg.mainnet_node_status_key]
        r = self.post(BTC, self.environment)
        self.assertEqual((r.status_code, r.json()["error"]), (503, "node_status_unavailable"))
        self.assertIn("mainnet node", r.json()["message"])
        self.assertEqual(r.json()["node"], "mainnet")
        self.assertEqual(self.files(self.main_dir), [])
        self.assertEqual(self.post(BTC, "demo").status_code, 200)  # the demo node is not affected

    def test_a_stale_mainnet_status_counts_as_absent(self) -> None:
        self.up(ts=1.0)
        r = self.post(BTC, self.environment)
        self.assertEqual((r.status_code, r.json()["error"]), (503, "node_status_unavailable"))

    def test_a_demo_deployment_is_refused_while_the_demo_node_is_down_and_mainnet_still_works(
        self,
    ) -> None:
        del self.env.redis.values[self.cfg.node_status_key]
        r = self.post(BTC, "demo")
        self.assertEqual((r.status_code, r.json()["error"]), (503, "node_status_unavailable"))
        self.assertNotIn("mainnet", r.json()["message"])
        self.assertEqual(self.post(BTC, self.environment).status_code, 200)

    def test_stop_of_a_deployment_works_with_its_node_down(self) -> None:
        main = self.ok(BTC, self.environment)
        del self.env.redis.values[self.cfg.mainnet_node_status_key]
        self.assertEqual(self.stop(main["id"]).status_code, 200)
        self.assertEqual(self.files(self.main_dir), [])

    def test_the_status_route_says_which_node_is_down(self) -> None:
        del self.env.redis.values[self.cfg.mainnet_node_status_key]
        body = self.c.get("/api/node/status").json()
        self.assertTrue(body["available"])  # the old fields: the demo node
        self.assertTrue(body["nodes"]["demo"]["available"])
        main = body["nodes"]["mainnet"]
        self.assertFalse(main["available"])
        self.assertTrue(main["configured"])
        self.assertIn("not started", main["reason"])
        self.assertEqual(main["trader_id"], "MAINNET-001")


class TestMainnetGatesAreUnchanged(TwoNodes):
    def test_no_typed_phrase_is_needed_any_more(self) -> None:
        # Patch D63: the phrase is gone; a wrong one an old page sends is ignored
        r = self.post(BTC, self.environment, confirm_phrase="nope")
        self.assertEqual(r.status_code, 200, r.text)

    def test_keys_and_the_env_gate_are_checked_on_the_mainnet_status(self) -> None:
        self.up(key_pairs={"demo": False, "testnet": False, "mainnet": False})
        r = self.post(BTC, self.environment)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "no_api_keys"))
        self.up(mainnet_confirm_set=False)
        r = self.post(BTC, self.environment)
        self.assertEqual(
            r.json()["error"],
            "mainnet_env_gate" if self.environment == "mainnet" else r.json()["error"],
        )

    def test_a_mainnet_node_that_runs_another_engine_is_refused(self) -> None:
        self.up(engine="single")
        r = self.post(BTC, self.environment)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "engine_mismatch"))

    def test_the_demo_node_status_never_satisfies_the_mainnet_gates(self) -> None:
        self.demo(
            key_pairs={"demo": True, "testnet": True, "mainnet": True},
            mainnet_confirm_set=True,
        )
        self.up(key_pairs={"demo": False, "testnet": False, "mainnet": False})
        self.assertEqual(self.post(BTC, self.environment).json()["error"], "no_api_keys")


class TestPerNodeActions(TwoNodes):
    def test_stop_by_id_acts_on_the_node_of_the_deployment_only(self) -> None:
        demo = self.ok(BTC, "demo")
        main = self.ok(BTC, self.environment)
        self.assertEqual(self.stop(main["id"]).status_code, 200)
        self.assertEqual(self.files(self.main_dir), [])
        self.assertEqual(self.files(self.demo_dir), [f"{demo['id']}.json"])
        rows = {d["id"]: d for d in self.c.get("/api/deployments").json()["active"]}
        self.assertEqual(set(rows), {demo["id"]})

    def test_the_old_stop_without_an_id_means_the_demo_node(self) -> None:
        demo = self.ok(BTC, "demo")
        main = self.ok(BTC, self.environment)
        r = self.c.post("/api/deployments/stop", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.files(self.demo_dir), [])
        self.assertEqual(self.files(self.main_dir), [f"{main['id']}.json"])
        self.assertTrue(demo["id"])
        r = self.c.post("/api/deployments/stop", json={"node": "mainnet"}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.files(self.main_dir), [])

    def test_stop_all_stops_one_node_only(self) -> None:
        self.ok(BTC, "demo")
        self.ok(ETH, "demo")
        main = self.ok(BTC, self.environment)
        r = self.c.post("/api/deployments/stop", json={"all": True}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.files(self.demo_dir), [])
        self.assertEqual(self.files(self.main_dir), [f"{main['id']}.json"])

    def test_kill_writes_its_request_in_the_folder_of_its_node_only(self) -> None:
        demo = self.ok(BTC, "demo")
        main = self.ok(BTC, self.environment)
        self.up(deployments=[{"id": main["id"], "deployment_id": main["id"], "state": "loaded"}])
        r = self.c.post(f"/api/deployments/{main['id']}/kill", json={}, headers=self.env.mh)
        self.assertIn(r.status_code, (200, 202), r.text)
        self.assertEqual(len(manifest.list_kill_requests(self.main_dir)), 1)
        self.assertEqual(manifest.list_kill_requests(self.demo_dir), [])
        # the demo node's status knows no such deployment: a kill of the demo deployment is its own answer
        r = self.c.post(f"/api/deployments/{demo['id']}/kill", json={}, headers=self.env.mh)
        self.assertEqual(r.json()["error"], "not_on_node")
        self.assertEqual(manifest.list_kill_requests(self.demo_dir), [])

    def test_resume_publishes_in_the_folder_of_its_node(self) -> None:
        main = self.ok(BTC, self.environment)
        r = self.c.post(
            f"/api/deployments/{main['id']}/resume",
            json={"confirm_phrase": PHRASE},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["deployment"]["node"], "mainnet")
        self.assertEqual(len(self.files(self.main_dir)), 1)
        self.assertEqual(self.files(self.demo_dir), [])

    def test_the_services_never_see_each_others_rows(self) -> None:
        st = self.env.app.state.platform
        demo = self.ok(BTC, "demo")
        main = self.ok(BTC, self.environment)
        self.assertEqual([d["id"] for d in st.deployments.active()], [demo["id"]])
        self.assertEqual([d["id"] for d in st.deployments_mainnet.active()], [main["id"]])
        self.assertIsNone(st.deployments.holder_of(BTC, ignore=demo["id"]))
        from platform_api.deployments import DeployError

        with self.assertRaises(DeployError):
            st.deployments_mainnet.kill(demo["id"], {"ts": __import__("time").time()})
        with self.assertRaises(DeployError):
            st.deployments.resume(main["id"], PHRASE, {})
        self.assertEqual(
            {d["id"] for d in st.deployments.history(all_nodes=True)}, {demo["id"], main["id"]}
        )
        self.assertEqual([d["id"] for d in st.deployments.history()], [demo["id"]])


class TestListing(TwoNodes):
    def test_old_fields_describe_the_demo_node_and_nodes_carries_both(self) -> None:
        demo = self.ok(BTC, "demo")
        main = self.ok(ETH, self.environment)
        body = self.c.get("/api/deployments").json()
        self.assertEqual([d["id"] for d in body["active"]], [demo["id"]])
        self.assertEqual(body["current"]["id"], demo["id"])
        self.assertEqual([d["id"] for d in body["history"]], [demo["id"]])
        self.assertEqual(body["engine"], "multi")
        self.assertEqual({d["id"] for d in body["active_all"]}, {demo["id"], main["id"]})
        self.assertEqual({d["id"] for d in body["history_all"]}, {demo["id"], main["id"]})
        nodes = body["nodes"]
        self.assertEqual([d["id"] for d in nodes["mainnet"]["active"]], [main["id"]])
        self.assertEqual(nodes["mainnet"]["environment"], self.environment)
        self.assertEqual(nodes["mainnet"]["engine"], "multi")
        self.assertEqual([d["id"] for d in nodes["demo"]["active"]], [demo["id"]])
        self.assertEqual(self.c.get(f"/api/deployments/{main['id']}").json()["node"], "mainnet")

    def test_the_node_state_of_a_mainnet_deployment_comes_from_the_mainnet_status(self) -> None:
        main = self.ok(BTC, self.environment)
        self.demo(deployments=[{"id": main["id"], "state": "error", "error": "wrong node"}])
        self.up(deployments=[{"id": main["id"], "state": "loaded"}])
        row = self.c.get("/api/deployments").json()["nodes"]["mainnet"]["active"][0]
        self.assertEqual(row["node_state"], "loaded")


class TestBothNodesAreCovered(TwoNodes):
    def test_a_resume_is_refused_while_the_demo_node_trades_the_same_environment(self) -> None:
        main = self.ok(BTC, self.environment)
        self.demo(environment=self.environment, paper=False)
        r = self.c.post(
            f"/api/deployments/{main['id']}/resume",
            json={"confirm_phrase": PHRASE},
            headers=self.env.mh,
        )
        self.assertEqual(
            (r.status_code, r.json()["error"]), (409, "another_node_trades_this_account")
        )
        self.assertEqual(len(self.files(self.main_dir)), 1)

    def test_a_kill_is_finished_from_the_mainnet_status_alone(self) -> None:
        st = self.env.app.state.platform
        main = self.ok(BTC, self.environment)
        record = {"id": main["id"], "deployment_id": main["id"], "state": "loaded"}
        self.up(deployments=[record])
        status = json.loads(self.env.redis.values[self.cfg.mainnet_node_status_key])
        kill_id = st.deployments_mainnet.kill(main["id"], status, "test")["kill_id"]
        done = {
            **record,
            "state": "killed",
            "kill": {"kill_id": kill_id, "state": "done", "ok": True},
        }
        self.up(deployments=[done])
        self.demo()  # the demo node knows nothing about this deployment
        r = self.c.post(f"/api/deployments/{main['id']}/kill", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["state"], "done")
        self.assertEqual(self.files(self.main_dir), [])

    def kronos_deployment(self) -> dict[str, Any]:
        sid = self.c.post(
            "/api/strategies",
            json={"name": "K", "graph": golden_graph("kronos_basic")},
            headers=self.env.mh,
        ).json()["id"]
        r = self.post(BTC, self.environment, strategy_id=sid, dry_run=True)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["deployment"]

    def test_the_kronos_guard_of_the_chart_forecast_sees_the_mainnet_node(self) -> None:
        import asyncio

        from platform_api.main import _live_kronos_active

        st = self.env.app.state.platform
        dep = self.kronos_deployment()
        self.up(deployments=[{"id": dep["id"], "state": "loaded", "forecast": {"state": "ok"}}])
        self.assertTrue(asyncio.run(_live_kronos_active(st)))
        self.up(deployments=[{"id": dep["id"], "state": "loaded", "forecast": None}])
        self.assertFalse(asyncio.run(_live_kronos_active(st)))

    def test_the_mainnet_settings_exist_right_after_the_api_starts(self) -> None:
        from fastapi.testclient import TestClient

        from platform_api.main import build

        from .helpers import FakeRedis

        (self.main_dir / runtime_settings.SETTINGS_FILE).unlink()
        app = build(self.cfg, redis_client=FakeRedis())
        with TestClient(app, base_url="http://localhost"):
            loaded = runtime_settings.read_settings(self.main_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded[0]["mode"], self.environment)


class TestTheDemoNodeMustBePinned(TwoNodes):
    def test_a_fresh_unpinned_demo_node_blocks_a_mainnet_deploy_and_resume(self) -> None:
        main = self.ok(BTC, self.environment)
        self.env.publish_node_status(engine="multi")  # up, but started before the patch
        r = self.post(ETH, self.environment)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "demo_node_not_pinned"))
        self.assertIn("must be recreated once", r.json()["message"])
        self.assertNotIn("docker", r.json()["message"])
        r = self.c.post(
            f"/api/deployments/{main['id']}/resume",
            json={"confirm_phrase": PHRASE},
            headers=self.env.mh,
        )
        self.assertEqual((r.status_code, r.json()["error"]), (409, "demo_node_not_pinned"))
        self.assertEqual(len(self.files(self.main_dir)), 1)
        self.demo()
        self.assertEqual(self.post(ETH, self.environment).status_code, 200)

    def test_a_demo_node_that_is_down_never_blocks_the_mainnet_node(self) -> None:
        main = self.ok(BTC, self.environment)
        del self.env.redis.values[self.cfg.node_status_key]
        self.assertEqual(self.post(ETH, self.environment).status_code, 200)
        r = self.c.post(
            f"/api/deployments/{main['id']}/resume",
            json={"confirm_phrase": PHRASE},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.env.publish_node_status(engine="multi", ts=1.0)  # a stale status counts as down
        self.assertEqual(self.post("SOLUSDT-LINEAR.BYBIT", self.environment).status_code, 200)

    def test_the_demo_node_refuses_to_be_given_a_demo_manifest_while_it_runs_a_real_environment(
        self,
    ) -> None:
        self.demo(environment="mainnet", paper=False)
        r = self.post(BTC, "demo")
        self.assertEqual((r.status_code, r.json()["error"]), (409, "environment_mismatch"))
        self.demo(mode_source="env", environment="demo")
        r = self.post(BTC, "demo")
        self.assertEqual((r.status_code, r.json()["error"]), (409, "environment_mismatch"))
        self.assertEqual(self.files(self.demo_dir), [])
        self.demo(mode_source="platform", environment="demo", paper=True)
        self.assertEqual(self.post(BTC, "demo").status_code, 200)
        del self.env.redis.values[
            self.cfg.node_status_key
        ]  # no status: the usual 503, not this refusal
        self.assertEqual(self.post(ETH, "demo").json()["error"], "node_status_unavailable")


class TestOldModeSetting(TwoNodes):
    def put(self, mode: str, **body: Any):
        return self.c.put("/api/settings/mode", json={"mode": mode, **body}, headers=self.env.mh)

    def test_demo_is_accepted_and_changes_nothing(self) -> None:
        r = self.put("demo")
        self.assertEqual((r.status_code, r.json()["changed"]), (200, False))

    def test_testnet_and_mainnet_are_refused_with_a_message_before_any_password_question(
        self,
    ) -> None:
        for mode in ("testnet", "mainnet"):
            r = self.put(mode)  # no password, no phrase: the refusal comes first
            self.assertEqual(
                (r.status_code, r.json()["error"]), (409, "mode_moved_to_mainnet_node"), mode
            )
            self.assertIn("runs Demo (paper) only", r.json()["message"])
            self.assertIn(mode, r.json()["message"].lower())
            r = self.put(mode, password=PASSWORD, confirm_phrase=PHRASE)
            self.assertEqual(r.json()["error"], "mode_moved_to_mainnet_node")
        self.assertEqual(self.env.settings_doc()["mode"], "demo")
        self.assertEqual(self.c.get("/api/settings").json()["mode"]["demo_only"], True)

    def test_a_leftover_real_mode_can_still_be_set_back_to_demo(self) -> None:
        self.env.set_mode("testnet")
        r = self.put("demo")
        self.assertEqual((r.status_code, r.json()["changed"]), (200, True), r.text)
        self.assertEqual(self.env.settings_doc()["mode"], "demo")

    def test_a_leftover_real_mode_stops_the_mainnet_node_getting_deployments(self) -> None:
        self.env.set_mode("mainnet")
        self.env.publish_node_status(engine="multi")  # a node that was not recreated: no pin
        r = self.post(BTC, self.environment)
        self.assertEqual(
            (r.status_code, r.json()["error"]), (409, "another_node_trades_this_account")
        )
        self.demo()  # pinned: it ignores the old mode
        self.assertEqual(self.post(BTC, self.environment).status_code, 200)

    def test_a_demo_node_that_reports_the_same_real_environment_blocks_the_mainnet_node(
        self,
    ) -> None:
        self.env.publish_node_status(engine="multi", environment=self.environment, paper=False)
        r = self.post(BTC, self.environment)
        self.assertEqual(
            (r.status_code, r.json()["error"]), (409, "another_node_trades_this_account")
        )
        self.assertEqual(self.files(self.main_dir), [])


class TestSettingsMirror(TwoNodes):
    def mirror(self) -> dict[str, Any]:
        loaded = runtime_settings.read_settings(self.main_dir)
        assert loaded is not None
        return loaded[0]

    def test_the_mainnet_node_gets_its_own_small_settings_document(self) -> None:
        doc = self.mirror()
        self.assertEqual(doc["mode"], self.environment)
        self.assertEqual(doc["deployment_engine"], "multi")
        self.assertNotIn("market_data", doc)
        self.assertNotIn("record_instruments", doc)
        self.assertEqual(
            self.env.settings_doc()["mode"], "demo"
        )  # the demo document is not touched

    def test_a_demo_side_change_does_not_change_the_mainnet_document(self) -> None:
        before = self.mirror()
        self.c.post("/api/settings/paper/reset", headers=self.env.mh)
        self.c.put(
            "/api/settings/paper",
            json={"starting_balance": 5000, "leverage": 2},
            headers=self.env.mh,
        )
        after = self.mirror()
        self.assertEqual(
            after["paper"]["epoch"] == before["paper"]["epoch"], False
        )  # copied, unused
        fp = runtime_settings.effective_fingerprint
        self.assertEqual(
            fp(after, environment=self.environment), fp(before, environment=self.environment)
        )

    def test_market_data_choices_of_the_demo_side_never_reach_the_mainnet_document(self) -> None:
        st = self.env.app.state.platform
        doc = st.settings.read()
        doc["market_data"] = {"second_intervals": {BTC: ["5-SECOND"]}, "retention_days": 3}
        st.settings._write(doc)
        self.assertIn("market_data", self.env.settings_doc())
        self.assertNotIn("market_data", self.mirror())

    def test_replacing_the_key_of_its_environment_restarts_only_its_node(self) -> None:
        before = self.mirror()
        r = self.env.put_keys(self.environment, confirm_phrase=PHRASE)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["node_restarts"])
        after = self.mirror()
        self.assertEqual(
            after["key_revisions"][self.environment], before["key_revisions"][self.environment] + 1
        )
        fp = runtime_settings.effective_fingerprint
        self.assertNotEqual(
            fp(after, environment=self.environment), fp(before, environment=self.environment)
        )
        # the demo node's fingerprint does not move for a key change
        demo = self.env.settings_doc()
        self.assertEqual(
            fp(demo, environment="demo"),
            fp({**demo, "key_revisions": {"testnet": 0, "mainnet": 0}}, environment="demo"),
        )

    def test_keys_cannot_change_while_a_mainnet_order_deployment_runs(self) -> None:
        self.ok(BTC, self.environment)
        r = self.env.put_keys(self.environment, confirm_phrase=PHRASE)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "deployment_active"))

    def test_sync_writes_only_when_something_changed(self) -> None:
        main = self.env.settings_doc()
        self.assertFalse(sync_mainnet_settings(self.main_dir, main, self.environment))
        main["key_revisions"]["testnet"] += 1
        self.assertTrue(sync_mainnet_settings(self.main_dir, main, self.environment))
        with self.assertRaises(ValueError):
            mainnet_settings_document(main, "demo")

    def test_a_forecast_setting_reaches_the_mainnet_document(self) -> None:
        r = self.c.put(
            "/api/settings/forecast", json={"every_n": {"1-MINUTE": 7}}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.mirror()["forecast"]["every_n"]["1-MINUTE"], 7)


class TestTestnetVariant(TwoNodes):
    environment = "testnet"

    def test_the_second_node_can_be_set_to_testnet(self) -> None:
        main = self.ok(BTC, "testnet")
        self.assertEqual((main["node"], main["environment"]), ("mainnet", "testnet"))
        self.assertEqual(self.mirror_mode(), "testnet")
        r = self.post(ETH, "mainnet", confirm_phrase=PHRASE)
        self.assertEqual(r.json()["error"], "no_node_for_environment")

    def mirror_mode(self) -> str:
        return runtime_settings.read_settings(self.main_dir)[0]["mode"]


class TestUnconfiguredAndBroken(unittest.TestCase):
    def test_without_a_second_node_the_api_answers_as_before(self) -> None:
        env = logged_in_env(engine="multi")
        self.addCleanup(env.close)
        c = env.client
        env.publish_node_status(engine="multi")
        body = c.get("/api/deployments").json()
        self.assertFalse(body["nodes"]["mainnet"]["configured"])
        self.assertEqual(body["active_all"], [])
        status = c.get("/api/node/status").json()
        self.assertFalse(status["nodes"]["mainnet"]["configured"])
        r = c.put(
            "/api/settings/mode", json={"mode": "testnet", "password": PASSWORD}, headers=env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)  # the old one-node rules
        self.assertFalse(c.get("/api/settings").json()["mode"]["demo_only"])

    def test_a_mainnet_folder_that_cannot_be_opened_leaves_the_demo_node_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp, "file")
            blocker.write_text("x")
            from fastapi.testclient import TestClient

            from platform_api.main import build

            from .helpers import Env, FakeRedis

            second = Env(engine="multi")
            self.addCleanup(second.close)
            cfg = Config(
                **{
                    **second.config.__dict__,
                    "mainnet_deploy_dir": blocker / "deployments_mainnet",
                }
            )
            app = build(cfg, redis_client=FakeRedis())
            with TestClient(app, base_url="http://localhost") as client:
                st = app.state.platform
                self.assertIsNone(st.deployments_mainnet)
                self.assertIn("NotADirectoryError", st.mainnet_error or "")
                body = client.post(
                    "/api/auth/login",
                    json={"password": PASSWORD},
                    headers={"Origin": "http://localhost"},
                )
                self.assertEqual(body.status_code, 200)
                listing = client.get("/api/deployments").json()
                self.assertFalse(listing["nodes"]["mainnet"]["configured"])
                self.assertEqual(listing["nodes"]["mainnet"]["error"] is not None, True)

    def test_the_config_refuses_shared_trader_ids_and_folders(self) -> None:
        base = {
            "PLATFORM_PASSWORD": "p" * 14,
            "PLATFORM_SECRET_KEY": "s" * 40,
            "PLATFORM_SECRETS_KEY": SECRETS_KEY,
            "MAINNET_DEPLOY_DIR": "/deployments_mainnet",
        }
        cfg = load_config(base)
        self.assertEqual(
            (cfg.mainnet_trader_id, cfg.mainnet_environment), ("MAINNET-001", "mainnet")
        )
        self.assertEqual(cfg.mainnet_node_status_key, "trader-MAINNET-001:platform:node_status")
        self.assertIsNone(load_config({**base, "MAINNET_DEPLOY_DIR": ""}).mainnet_deploy_dir)
        for bad in (
            {"MAINNET_TRADER_ID": "TRADER-001"},
            {"MAINNET_TRADER_ID": "bad id"},
            {"MAINNET_NODE_ENVIRONMENT": "demo"},
            {"MAINNET_DEPLOY_DIR": "/deployments"},
        ):
            with self.assertRaises(ConfigError, msg=str(bad)):
                load_config({**base, **bad})

    def test_rows_from_before_the_patch_belong_to_the_demo_node(self) -> None:
        env = logged_in_env(engine="multi", mainnet=True)
        self.addCleanup(env.close)
        st = env.app.state.platform
        st.db.execute(
            "INSERT INTO deployments (id, strategy_id, strategy_version, strategy_name, code_sha256, "
            "environment, instrument_id, risk_json, state, created_at) VALUES "
            "('old-row-0001','s',1,'Old','c','demo','BTCUSDT-LINEAR.BYBIT','{}','active',1.0)"
        )
        self.assertEqual(st.deployments.get("old-row-0001")["node"], "demo")
        self.assertEqual([d["id"] for d in st.deployments.active()], ["old-row-0001"])
        self.assertEqual(st.deployments_mainnet.active(), [])


if __name__ == "__main__":
    unittest.main()
