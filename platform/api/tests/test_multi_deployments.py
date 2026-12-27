"""
Patch 3.0 - the multi deployment engine in the API (`DEPLOYMENT_ENGINE=multi`): several active
deployments, one manifest file each, per-id stop / flatten / resume, the one-deployment-per-coin rule
(dry runs included), the engine mismatch guard, the migration of the old single manifest and the
compatibility shim of the single-deployment endpoints.
"""

from __future__ import annotations

import json
import unittest
from typing import Any

from platform_api import manifest
from platform_api.deployments import DeploymentService

from .helpers import PASSWORD, logged_in_env
from .test_api import golden_graph

BTC = "BTCUSDT-LINEAR.BYBIT"
ETH = "ETHUSDT-LINEAR.BYBIT"
SOL = "SOLUSDT-LINEAR.BYBIT"
RISK = {"max_order_notional": 500, "max_position_qty": 0.02}


class MultiBase(unittest.TestCase):
    engine = "multi"

    def setUp(self) -> None:
        self.env = logged_in_env(engine=self.engine)
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.ema = self._strategy("EMA", "ema_cross")
        self.log = self._strategy("LOG", "log_only")
        self.keys = {"demo": True, "testnet": True, "mainnet": True}
        self.env.publish_node_status(key_pairs=self.keys, mainnet_confirm_set=True)

    def _strategy(self, name: str, golden: str) -> str:
        return self.c.post(
            "/api/strategies",
            json={"name": name, "graph": golden_graph(golden)},
            headers=self.env.mh,
        ).json()["id"]

    def deploy(self, instrument: str = BTC, **kw: Any):
        body: dict[str, Any] = {
            "strategy_id": self.ema,
            "instrument_id": instrument,
            "risk": RISK,
            **kw,
        }
        return self.c.post("/api/deployments", json=body, headers=self.env.mh)

    def ok(self, instrument: str = BTC, **kw: Any) -> dict[str, Any]:
        r = self.deploy(instrument, **kw)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["deployment"]

    def files(self) -> list[str]:
        folder = self.env.config.deploy_dir / "active"
        return sorted(p.name for p in folder.glob("*.json")) if folder.exists() else []

    def listing(self) -> dict[str, Any]:
        return self.c.get("/api/deployments").json()


class TestMultiDeployments(MultiBase):
    def test_each_deployment_is_its_own_manifest_file_with_its_slot(self) -> None:
        a = self.ok(BTC)
        b = self.ok(ETH, strategy_id=self.log, risk={})
        self.assertEqual(self.files(), sorted([f"{a['id']}.json", f"{b['id']}.json"]))
        self.assertFalse((self.env.config.deploy_dir / "active.json").exists())
        loaded = manifest.read_deployments(self.env.config.deploy_dir)
        self.assertEqual(
            {e.manifest["slot"] for e in loaded}, {manifest.slot_for(BTC), manifest.slot_for(ETH)}
        )
        self.assertEqual(a["slot"], manifest.slot_for(BTC))
        self.assertEqual(a["nautilus_strategy_id"], f"GraphStrategy-{manifest.slot_for(BTC)}")
        # D7: every deployment has its own state id
        self.assertEqual(len({e.manifest["state_id"] for e in loaded}), 2)

    def test_the_list_shows_every_active_deployment_with_what_the_node_reports(self) -> None:
        a = self.ok(BTC)
        b = self.ok(ETH)
        self.env.publish_node_status(
            key_pairs=self.keys,
            deployments=[
                {"id": a["id"], "state": "loaded"},
                {"id": b["id"], "state": "error", "error": "strategy failed to start: x"},
            ],
        )
        body = self.listing()
        self.assertEqual(body["engine"], "multi")
        self.assertEqual({d["id"] for d in body["active"]}, {a["id"], b["id"]})
        self.assertEqual(body["current"]["id"], b["id"])  # the compatibility shim: the newest
        by_id = {d["id"]: d for d in body["active"]}
        self.assertEqual(by_id[a["id"]]["node_state"], "loaded")
        self.assertEqual(by_id[b["id"]]["node_error"], "strategy failed to start: x")
        self.assertFalse(by_id[a["id"]]["paused_restart"])

    def test_a_coin_can_be_used_by_one_deployment_only(self) -> None:
        first = self.ok(BTC)
        r = self.deploy(BTC)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "instrument_in_use"))
        self.assertIn(first["id"][:8], r.json()["message"])
        self.assertEqual(r.json()["holder"]["id"], first["id"])
        self.assertEqual(len(self.files()), 1)
        # another coin is fine
        self.assertEqual(self.deploy(ETH).status_code, 200)
        self.assertEqual(len(self.files()), 2)

    def test_dry_runs_hold_a_coin_too_in_both_directions(self) -> None:
        dry = self.ok(BTC, dry_run=True)
        r = self.deploy(BTC)  # live order-placing deployment on a coin held by a dry run
        self.assertEqual((r.status_code, r.json()["error"]), (409, "instrument_in_use"))
        self.assertIn("a dry run", r.json()["message"])
        r = self.deploy(BTC, dry_run=True)
        self.assertEqual(r.status_code, 409)
        # a log-only strategy (no orders) holds the coin as well
        self.assertEqual(self.deploy(ETH, strategy_id=self.log, risk={}).status_code, 200)
        r = self.deploy(ETH, dry_run=True)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "instrument_in_use"))
        self.assertEqual(len(self.files()), 2)
        self.assertEqual(
            self.c.post(
                f"/api/deployments/{dry['id']}/stop", json={}, headers=self.env.mh
            ).status_code,
            200,
        )
        self.assertEqual(self.deploy(BTC).status_code, 200)

    def test_validate_only_reports_the_conflict_before_anything_is_written(self) -> None:
        self.ok(BTC)
        r = self.deploy(BTC, validate_only=True)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "instrument_in_use"))

    def test_a_rejected_deploy_is_audited(self) -> None:
        self.ok(BTC)
        self.deploy(BTC)
        entries = self.c.get("/api/audit").json()["entries"]
        rejected = [e for e in entries if e["action"] == "deploy_rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertIn("instrument_in_use", json.dumps(rejected[0]))

    def test_the_number_of_active_deployments_is_bounded(self) -> None:
        old = manifest.MAX_ACTIVE_DEPLOYMENTS
        manifest.MAX_ACTIVE_DEPLOYMENTS = 2
        self.addCleanup(setattr, manifest, "MAX_ACTIVE_DEPLOYMENTS", old)
        self.ok(BTC)
        self.ok(ETH)
        r = self.deploy(SOL)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "too_many_deployments"))

    def test_stop_by_id_removes_only_that_manifest(self) -> None:
        a = self.ok(BTC)
        b = self.ok(ETH)
        r = self.c.post(
            f"/api/deployments/{a['id']}/stop", json={"reason": "bye"}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["stop_id"], a["id"])
        self.assertEqual(self.files(), [f"{b['id']}.json"])
        body = self.listing()
        self.assertEqual([d["id"] for d in body["active"]], [b["id"]])
        row = self.c.get(f"/api/deployments/{a['id']}").json()
        self.assertEqual((row["state"], row["stop_reason"]), ("stopped", "bye"))
        self.assertEqual(
            self.c.post(
                f"/api/deployments/{a['id']}/stop", json={}, headers=self.env.mh
            ).status_code,
            404,
        )
        audit = [e for e in self.c.get("/api/audit").json()["entries"] if e["action"] == "stop"]
        self.assertEqual(len(audit), 1)

    def test_the_old_stop_endpoint_is_a_shim_for_exactly_one_deployment(self) -> None:
        only = self.ok(BTC)
        r = self.c.post("/api/deployments/stop", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["was_active"]["id"], only["id"])
        self.assertEqual(self.files(), [])
        # nothing active: a stop is a harmless no-op
        r = self.c.post("/api/deployments/stop", json={}, headers=self.env.mh)
        self.assertEqual((r.status_code, r.json()["was_active"]), (200, None))

    def test_the_old_stop_endpoint_refuses_to_guess_among_several(self) -> None:
        a = self.ok(BTC)
        b = self.ok(ETH)
        r = self.c.post("/api/deployments/stop", json={}, headers=self.env.mh)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "deployment_id_required"))
        self.assertEqual({x["id"] for x in r.json()["active"]}, {a["id"], b["id"]})
        self.assertEqual(len(self.files()), 2)
        r = self.c.post("/api/deployments/stop", json={"all": True}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["count"], 2)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.listing()["active"], [])

    def test_flatten_by_id_redeploys_only_that_deployment_flatten_only(self) -> None:
        a = self.ok(BTC)
        b = self.ok(ETH)
        r = self.c.post(
            f"/api/deployments/{a['id']}/stop", json={"flatten": True}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["flattening"])
        new = r.json()["deployment"]
        self.assertNotEqual(new["id"], a["id"])
        self.assertTrue(new["flatten_only"])
        self.assertEqual(new["instrument_id"], BTC)
        self.assertEqual(self.files(), sorted([f"{new['id']}.json", f"{b['id']}.json"]))
        old = self.c.get(f"/api/deployments/{a['id']}").json()
        self.assertEqual(old["state"], "superseded")
        untouched = self.c.get(f"/api/deployments/{b['id']}").json()
        self.assertEqual((untouched["state"], untouched["flatten_only"]), ("active", False))
        # the flatten-only manifest keeps the slot, hence the strategy id
        loaded = {
            e.deployment_id: e.manifest
            for e in manifest.read_deployments(self.env.config.deploy_dir)
        }
        self.assertEqual(loaded[new["id"]]["slot"], manifest.slot_for(BTC))
        self.assertTrue(loaded[new["id"]]["flatten_only"])
        # the node lets a newer manifest take an occupied coin only when it names its holder
        self.assertEqual(loaded[new["id"]]["replaces"], a["id"])
        self.assertNotIn("replaces", loaded[b["id"]])

    def test_flatten_of_a_dry_run_or_a_log_only_deployment_is_refused(self) -> None:
        dry = self.ok(BTC, dry_run=True)
        r = self.c.post(
            f"/api/deployments/{dry['id']}/stop", json={"flatten": True}, headers=self.env.mh
        )
        self.assertEqual((r.status_code, r.json()["error"]), (409, "nothing_to_flatten"))
        self.assertEqual(self.files(), [f"{dry['id']}.json"])

    def test_resume_is_per_deployment_and_only_the_resumed_one_changes(self) -> None:
        self.env.set_mode("mainnet")
        phrase = manifest.MAINNET_PHRASE
        a = self.ok(BTC, confirm_phrase=phrase)
        b = self.ok(ETH, confirm_phrase=phrase)
        self.env.publish_node_status(
            key_pairs=self.keys,
            mainnet_confirm_set=True,
            deployments=[
                {"id": a["id"], "state": "paused_restart"},
                {"id": b["id"], "state": "paused_restart"},
            ],
        )
        body = self.listing()
        self.assertTrue(all(d["paused_restart"] for d in body["active"]))
        r = self.c.post(f"/api/deployments/{a['id']}/resume", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)  # Patch D63: no phrase to resume
        new = r.json()["deployment"]
        self.assertEqual(new["instrument_id"], BTC)
        self.assertEqual(self.files(), sorted([f"{new['id']}.json", f"{b['id']}.json"]))
        # D7: the resumed deployment keeps its strategy state id
        loaded = {
            e.deployment_id: e.manifest
            for e in manifest.read_deployments(self.env.config.deploy_dir)
        }
        self.assertEqual(loaded[new["id"]]["state_id"], a["id"])
        self.assertEqual(loaded[new["id"]]["replaces"], a["id"])
        self.assertFalse(loaded[new["id"]]["mainnet_confirmed"])  # Patch D63: no longer written
        # the other deployment is still waiting (the old id can no longer be resumed)
        self.assertEqual(self.c.get(f"/api/deployments/{b['id']}").json()["state"], "active")
        r = self.c.post(
            f"/api/deployments/{a['id']}/resume",
            json={"confirm_phrase": phrase},
            headers=self.env.mh,
        )
        self.assertEqual((r.status_code, r.json()["error"]), (409, "not_active"))

    def test_the_engine_must_match_the_nodes(self) -> None:
        self.env.publish_node_status(key_pairs=self.keys, engine="single")
        r = self.deploy(BTC)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "engine_mismatch"))
        self.assertEqual(r.json()["node_engine"], "single")
        self.env.publish_node_status(key_pairs=self.keys)
        node_without_the_field = json.loads(self.env.redis.values[self.env.config.node_status_key])
        del node_without_the_field["engine"]  # a node from before Patch 3.0
        self.env.redis.values[self.env.config.node_status_key] = json.dumps(node_without_the_field)
        self.assertEqual(self.deploy(BTC).status_code, 409)
        self.assertEqual(self.files(), [])

    def test_a_mode_switch_stops_every_deployment(self) -> None:
        self.ok(BTC)
        self.ok(ETH)
        self.env.publish_node_status(key_pairs=self.keys, mode_source="platform")
        r = self.c.put("/api/settings/mode", json={"mode": "testnet"}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(r.json()["deployments_stopped"]), 2)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.listing()["active"], [])

    def test_stopping_a_strategy_deployed_on_a_coin_keeps_the_others_protected(self) -> None:
        self.ok(BTC)
        self.ok(ETH, strategy_id=self.log, risk={})
        r = self.c.delete(f"/api/strategies/{self.ema}", headers=self.env.mh)
        self.assertEqual(r.status_code, 409)  # still part of an active deployment

    def test_the_audit_trail_names_every_deployment(self) -> None:
        a = self.ok(BTC)
        b = self.ok(ETH)
        deploys = [e for e in self.c.get("/api/audit").json()["entries"] if e["action"] == "deploy"]
        text = json.dumps(deploys)
        self.assertIn(a["id"], text)
        self.assertIn(b["id"], text)


class TestStopGuards(MultiBase):
    def test_all_together_with_flatten_is_refused_in_both_engines(self) -> None:
        for engine in ("multi", "single"):
            env = logged_in_env(engine=engine)
            self.addCleanup(env.close)
            r = env.client.post(
                "/api/deployments/stop", json={"all": True, "flatten": True}, headers=env.mh
            )
            self.assertEqual((r.status_code, r.json()["error"]), (409, "invalid_stop"), engine)
            self.assertIn("flatten one deployment by id", r.json()["message"])

    def test_a_stop_warns_when_the_node_runs_another_engine_but_is_never_refused(self) -> None:
        a = self.ok(BTC)
        self.env.publish_node_status(key_pairs=self.keys, engine="single")
        r = self.c.post(f"/api/deployments/{a['id']}/stop", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(any("engine_mismatch" in w for w in r.json()["engine_warnings"]))
        self.assertEqual(self.files(), [])


class TestSingleStopReachesAMultiNode(MultiBase):
    engine = "single"

    def test_the_single_engine_stop_removes_leftover_multi_manifests_and_says_so(self) -> None:
        a = self.ok(BTC)
        # a rollback left multi-engine files behind that a multi node would keep running
        left = self.env.config.deploy_dir / "active"
        left.mkdir()
        other = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        (left / f"{other}.json").write_text("{}")
        self.env.publish_node_status(key_pairs=self.keys, engine="multi")
        r = self.c.post(f"/api/deployments/{a['id']}/stop", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        warnings = " ".join(r.json()["engine_warnings"])
        self.assertIn(f"{other}.json", warnings)
        self.assertIn("engine_mismatch", warnings)
        self.assertEqual(list(left.glob("*.json")), [])

    def test_a_clean_single_stop_has_no_engine_warnings(self) -> None:
        a = self.ok(BTC)
        r = self.c.post(f"/api/deployments/{a['id']}/stop", json={}, headers=self.env.mh)
        self.assertNotIn("engine_warnings", r.json())

    def test_a_mode_switch_also_clears_the_leftovers(self) -> None:
        self.ok(BTC)
        left = self.env.config.deploy_dir / "active"
        left.mkdir()
        (left / "cccccccc-cccc-4ccc-8ccc-cccccccccccc.json").write_text("{}")
        self.env.publish_node_status(key_pairs=self.keys, mode_source="platform")
        r = self.c.put("/api/settings/mode", json={"mode": "testnet"}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(list(left.glob("*.json")), [])


class TestMigration(unittest.TestCase):
    def test_the_old_single_manifest_becomes_a_deployment_of_the_folder(self) -> None:
        env = logged_in_env(engine="single")
        self.addCleanup(env.close)
        c = env.client
        ema = c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=env.mh,
        ).json()["id"]
        env.publish_node_status(key_pairs={"demo": True, "testnet": False, "mainnet": False})
        r = c.post(
            "/api/deployments",
            json={"strategy_id": ema, "risk": RISK},
            headers=env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        deployment = r.json()["deployment"]
        legacy = env.config.deploy_dir / "active.json"
        self.assertTrue(legacy.exists())
        before = legacy.read_text()
        # the API restarts with the multi engine on the same data
        service = DeploymentService(
            env.app.state.platform.db, env.config.deploy_dir, engine="multi"
        )
        self.assertIn("migrated", service.migration_note or "")
        # an order-placing deployment: the note warns that its strategy id changes
        self.assertIn(
            "GraphStrategy-" + manifest.slot_for(deployment["instrument_id"]),
            service.migration_note,
        )
        self.assertIn("must be flat", service.migration_note)
        self.assertFalse(legacy.exists())
        migrated = env.config.deploy_dir / "active" / f"{deployment['id']}.json"
        self.assertEqual(migrated.read_text(), before)  # byte-identical: the node's arming is kept
        self.assertEqual([d["id"] for d in service.active()], [deployment["id"]])
        self.assertEqual(service.holder_of(deployment["instrument_id"])["id"], deployment["id"])
        # a second start has nothing left to migrate
        self.assertIsNone(
            DeploymentService(
                env.app.state.platform.db, env.config.deploy_dir, engine="multi"
            ).migration_note
        )

    def test_the_single_engine_is_unchanged(self) -> None:
        env = logged_in_env()
        self.addCleanup(env.close)
        service = env.app.state.platform.deployments
        self.assertEqual((service.engine, service.migration_note), ("single", None))
        self.assertFalse((env.config.deploy_dir / "active").exists())

    def test_an_unknown_engine_is_a_configuration_error(self) -> None:
        from platform_api.config import ConfigError, load_config

        from .helpers import SECRET, SECRETS_KEY

        base = {
            "PLATFORM_PASSWORD": PASSWORD,
            "PLATFORM_SECRET_KEY": SECRET,
            "PLATFORM_SECRETS_KEY": SECRETS_KEY,
        }
        self.assertEqual(load_config(base).deployment_engine, "single")
        self.assertEqual(
            load_config({**base, "DEPLOYMENT_ENGINE": "multi"}).deployment_engine, "multi"
        )
        with self.assertRaises(ConfigError):
            load_config({**base, "DEPLOYMENT_ENGINE": "both"})


class TestSingleEngineIsStillSingle(MultiBase):
    engine = "single"

    def test_a_new_deployment_supersedes_the_old_one_as_before(self) -> None:
        first = self.ok(BTC)
        second = self.ok(ETH)
        self.assertEqual(
            self.c.get(f"/api/deployments/{first['id']}").json()["state"], "superseded"
        )
        body = self.listing()
        self.assertEqual(body["engine"], "single")
        self.assertEqual([d["id"] for d in body["active"]], [second["id"]])
        self.assertTrue((self.env.config.deploy_dir / "active.json").exists())
        self.assertEqual(self.files(), [])  # nothing in the per-deployment folder

    def test_the_same_coin_may_be_redeployed_in_the_single_engine(self) -> None:
        self.ok(BTC)
        self.assertEqual(self.deploy(BTC).status_code, 200)

    def test_a_single_engine_api_refuses_a_multi_engine_node(self) -> None:
        self.env.publish_node_status(key_pairs=self.keys, engine="multi")
        r = self.deploy(BTC)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "engine_mismatch"))


if __name__ == "__main__":
    unittest.main()
