"""
Patch D25 - the deployment engine (single <-> multi) is a platform setting.

The settings value wins over `DEPLOYMENT_ENGINE` of the environment (only the default), the API reads
it on every use (no restart), and `PUT /api/settings/engine` switches it behind the gates: a flat
account (positions AND orders), at most one deployment (and one coin) going to the single engine,
no switch while the node has not applied the previous one, and on mainnet the password plus the word
SWITCH. Every switch is audited.
"""

from __future__ import annotations

import dataclasses
import json
import time
import unittest
from typing import Any

from platform_api import instruments_sync, manifest, runtime_settings
from platform_api.settings_service import ENGINE_CONFIRM_WORD

from .helpers import PASSWORD, logged_in_env
from .test_instruments_sync import item
from .test_multi_deployments import BTC, ETH, RISK, MultiBase


class SwitchBase(MultiBase):
    """
    A logged-in API whose environment default engine is `engine`, with a node that is flat.
    """

    def status(
        self,
        *,
        engine: str | None = None,
        positions: list[dict[str, Any]] | None = (),  # type: ignore[assignment]
        orders: int | None = 0,
        state: str = "running",
        **extra: Any,
    ) -> None:
        account = None
        if positions is not None:
            account = {
                "paper": True,
                "positions": list(positions),
                "positions_known": True,
                "balances": [],
                "updated_at": time.time(),
            }
            if orders is not None:
                account["orders_known"] = True
                account["orders_open"] = orders
        self.env.publish_node_status(
            key_pairs=self.keys,
            mainnet_confirm_set=True,
            engine=engine or self.engine,
            node={"state": state},
            account=account,
            **extra,
        )

    def switch(self, engine: str, **body: Any):
        return self.c.put(
            "/api/settings/engine", json={"engine": engine, **body}, headers=self.env.mh
        )

    def view(self) -> dict[str, Any]:
        return self.c.get("/api/settings").json()["engine"]

    def audit(self) -> list[dict[str, Any]]:
        return [
            e
            for e in self.c.get("/api/audit").json()["entries"]
            if e["action"] == "settings_engine"
        ]

    def stored(self) -> str | None:
        return runtime_settings.engine_for(self.env.settings_doc())

    def service(self):  # type: ignore[no-untyped-def]
        return self.env.app.state.platform.deployments


class TestSettingsDocument(unittest.TestCase):
    def test_the_engine_is_an_optional_validated_top_level_key(self) -> None:
        doc = runtime_settings.default_settings("epoch-0001", "")
        self.assertIsNone(runtime_settings.engine_for(runtime_settings.validate_settings(doc)))
        self.assertEqual(
            runtime_settings.validate_settings({**doc, "deployment_engine": "multi"})[
                "deployment_engine"
            ],
            "multi",
        )
        for bad in ("both", "", "MULTI", 1, ["multi"]):
            with self.assertRaises(runtime_settings.SettingsFileError):
                runtime_settings.validate_settings({**doc, "deployment_engine": bad})


class TestPrecedence(SwitchBase):
    engine = "multi"

    def test_without_a_settings_value_the_environment_default_applies(self) -> None:
        self.assertIsNone(self.stored())
        self.assertEqual(self.service().engine, "multi")
        v = self.view()
        self.assertEqual((v["selected"], v["source"], v["env_default"]), ("multi", "env", "multi"))

    def test_the_settings_value_wins_over_the_environment(self) -> None:
        self.status()
        self.assertEqual(self.switch("single").status_code, 200)
        self.assertEqual(self.service().engine, "single")  # env default is still multi
        self.assertEqual(self.service().default_engine, "multi")
        v = self.view()
        self.assertEqual(
            (v["selected"], v["source"], v["env_default"]), ("single", "settings", "multi")
        )

    def test_an_unreadable_settings_file_falls_back_to_the_environment(self) -> None:
        (self.env.config.deploy_dir / "settings.json").write_text("{not json")
        self.assertEqual(self.service().engine, "multi")

    def test_the_env_lock_makes_the_environment_win_and_the_switch_read_only(self) -> None:
        self.status()
        self.assertEqual(self.switch("single").status_code, 200)  # settings say single
        self.assertEqual(self.service().engine, "single")
        locked = dataclasses.replace(self.env.config, engine_from_env=True)
        self.env.app.state.platform.settings.cfg = locked
        self.assertEqual(self.service().engine, "multi")  # the environment now wins
        v = self.view()
        self.assertEqual((v["selected"], v["source"], v["locked"]), ("multi", "env_locked", True))
        self.assertFalse(v["can_switch"])
        r = self.switch("single")
        self.assertEqual((r.status_code, r.json()["error"]), (409, "engine_locked_by_env"))


class TestSingleToMulti(SwitchBase):
    engine = "single"

    def test_it_migrates_the_deployment_and_the_api_follows_without_a_restart(self) -> None:
        dep = self.ok(BTC)
        legacy = self.env.config.deploy_dir / "active.json"
        before = legacy.read_text()
        self.status()
        r = self.switch("multi")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(
            (body["changed"], body["engine"], body["previous"]), (True, "multi", "single")
        )
        self.assertEqual(body["deployments_moved"], [dep["id"]])
        slot_id = "GraphStrategy-" + manifest.slot_for(BTC)
        self.assertIn(slot_id, " ".join(body["notes"]))
        self.assertEqual(self.stored(), "multi")
        # migrated byte-identical, the old file kept as .migrated
        moved = self.env.config.deploy_dir / "active" / f"{dep['id']}.json"
        self.assertEqual(moved.read_text(), before)
        self.assertFalse(legacy.exists())
        self.assertTrue((self.env.config.deploy_dir / "active.json.migrated").exists())
        # the same running API object now works with the multi engine
        listing = self.listing()
        self.assertEqual(listing["engine"], "multi")
        self.assertEqual([d["id"] for d in listing["active"]], [dep["id"]])

    def test_deploying_is_refused_until_the_node_reports_the_new_engine(self) -> None:
        self.ok(BTC)
        self.status()
        self.assertEqual(self.switch("multi").status_code, 200)
        self.status(engine="single")  # the node has not restarted yet
        r = self.deploy(ETH)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "engine_mismatch"))
        self.assertIn("Deployment engine", r.json()["message"])
        self.assertEqual(self.files(), [f"{self.service().active()[0]['id']}.json"])
        self.status(engine="multi")
        self.assertEqual(self.deploy(ETH).status_code, 200)
        self.assertEqual(len(self.files()), 2)

    def test_the_card_tracks_the_switch_until_the_node_reports_the_engine(self) -> None:
        self.status()
        self.assertEqual(self.view()["phase"], "applied")
        self.switch("multi")
        self.status(engine="single")
        v = self.view()
        self.assertEqual(
            (v["selected"], v["running"], v["phase"]), ("multi", "single", "switching")
        )
        self.status(engine="multi", state="starting")
        self.assertEqual(self.view()["phase"], "switching")
        self.status(engine="multi")
        self.assertEqual(self.view()["phase"], "applied")

    def test_it_is_audited(self) -> None:
        dep = self.ok(BTC)
        self.status()
        self.switch("multi")
        (entry,) = self.audit()
        detail = entry["detail"]
        self.assertEqual((detail["from"], detail["to"]), ("single", "multi"))
        self.assertEqual(detail["deployments"], [dep["id"]])
        self.assertEqual((detail["open_positions"], detail["open_orders"]), (0, 0))
        lines = (self.env.config.deploy_dir / "audit.jsonl").read_text().splitlines()
        self.assertTrue(any(json.loads(x)["action"] == "settings_engine" for x in lines))

    def test_the_same_engine_changes_nothing(self) -> None:
        self.status()
        r = self.switch("single")
        self.assertEqual((r.status_code, r.json()["changed"]), (200, False))
        self.assertIsNone(self.stored())
        self.assertEqual(self.audit(), [])

    def test_a_bad_engine_is_rejected(self) -> None:
        self.assertEqual(self.switch("both").status_code, 422)

    def test_without_a_chosen_mode_it_asks_for_one(self) -> None:
        env = logged_in_env(engine="single", init_settings=False)
        self.addCleanup(env.close)
        env.publish_node_status(node={"state": "running"})
        r = env.client.put("/api/settings/engine", json={"engine": "multi"}, headers=env.mh)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "mode_not_chosen"))


class TestMultiToSingle(SwitchBase):
    engine = "multi"

    def test_one_deployment_goes_back_to_active_json(self) -> None:
        dep = self.ok(BTC)
        moved = self.env.config.deploy_dir / "active" / f"{dep['id']}.json"
        before = moved.read_text()
        self.status()
        r = self.switch("single")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("GraphStrategy-001", " ".join(r.json()["notes"]))
        legacy = self.env.config.deploy_dir / "active.json"
        self.assertEqual(legacy.read_text(), before)  # byte-identical
        self.assertEqual(self.files(), [])  # hidden from the multi engine ...
        self.assertTrue(moved.with_name(moved.name + ".switched").exists())  # ... but kept
        self.assertEqual(self.stored(), "single")
        listing = self.listing()
        self.assertEqual(listing["engine"], "single")
        self.assertEqual([d["id"] for d in listing["active"]], [dep["id"]])
        # the single node reads exactly this deployment
        loaded = manifest.read_manifest(self.env.config.deploy_dir)
        assert loaded is not None
        self.assertEqual(loaded[0]["deployment_id"], dep["id"])
        (entry,) = self.audit()
        self.assertEqual(entry["detail"]["retired_files"], [f"{dep['id']}.json"])

    def test_leftover_kill_requests_are_cleared_on_the_switch_to_single(self) -> None:
        dep = self.ok(BTC)
        kills = self.env.config.deploy_dir / "kill"
        manifest.write_kill_request(
            self.env.config.deploy_dir, dep["id"], "kkkkkkkk-kkkk", "2026-11-07T00:00:00Z"
        )
        self.assertEqual(len(list(kills.glob("*.json"))), 1)
        self.status()
        r = self.switch("single")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(list(kills.glob("*.json")), [])
        (entry,) = self.audit()
        self.assertEqual(entry["detail"]["cleared_kill_requests"], [dep["id"]])

    def test_kill_requests_stay_when_a_switch_is_refused(self) -> None:
        a = self.ok(BTC)
        self.ok(ETH)
        manifest.write_kill_request(
            self.env.config.deploy_dir, a["id"], "kkkkkkkk-kkkk", "2026-11-07T00:00:00Z"
        )
        self.status()
        self.assertEqual(self.switch("single").status_code, 409)
        self.assertEqual(len(list((self.env.config.deploy_dir / "kill").glob("*.json"))), 1)

    def test_no_deployment_just_switches(self) -> None:
        self.status()
        self.assertEqual(self.switch("single").status_code, 200)
        self.assertFalse((self.env.config.deploy_dir / "active.json").exists())
        self.assertEqual(self.stored(), "single")

    def test_two_deployments_are_refused_and_listed(self) -> None:
        a = self.ok(BTC)
        b = self.ok(ETH)
        self.status()
        before = self.files()
        r = self.switch("single")
        self.assertEqual(
            (r.status_code, r.json()["error"]), (409, "engine_switch_too_many_deployments")
        )
        self.assertEqual({d["id"] for d in r.json()["deployments"]}, {a["id"], b["id"]})
        self.assertEqual(self.files(), before)  # nothing moved
        self.assertFalse((self.env.config.deploy_dir / "active.json").exists())
        self.assertIsNone(self.stored())
        self.assertEqual(self.audit(), [])
        v = self.view()
        self.assertFalse(v["can_switch"])
        self.assertIn("engine_switch_too_many_deployments", [p["code"] for p in v["problems"]])
        self.assertEqual(len(v["blockers"]["active_deployments"]), 2)

    def test_a_multi_coin_deployment_cannot_run_on_the_single_engine(self) -> None:
        db = self.env.app.state.platform.db
        rows = [
            instruments_sync.parse_instrument("LINEAR", item(s)) for s in ("BTCUSDT", "ETHUSDT")
        ]
        db.instruments_apply("LINEAR", [r for r in rows if r], time.time())
        r = self.c.post(
            "/api/deployments",
            json={
                "strategy_id": self.ema,
                "instrument_ids": [BTC, ETH],
                "risk": RISK,
                "risk_by_instrument": {
                    BTC: {"max_position_qty": 0.02},
                    ETH: {"max_position_qty": 0.5},
                },
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.status()
        r = self.switch("single")
        self.assertEqual(
            (r.status_code, r.json()["error"]), (409, "engine_switch_multi_instrument")
        )
        self.assertIsNone(self.stored())

    def test_an_unusable_manifest_file_aborts_before_anything_changes(self) -> None:
        dep = self.ok(BTC)
        (self.env.config.deploy_dir / "active" / f"{dep['id']}.json").write_text("{broken")
        self.status()
        r = self.switch("single")
        self.assertEqual(
            (r.status_code, r.json()["error"]), (409, "engine_switch_manifest_unusable")
        )
        self.assertIsNone(self.stored())
        self.assertFalse((self.env.config.deploy_dir / "active.json").exists())


class TestGates(SwitchBase):
    engine = "multi"

    def refused(self, code: str, status: int = 409) -> dict[str, Any]:
        r = self.switch("single")
        self.assertEqual((r.status_code, r.json()["error"]), (status, code), r.text)
        self.assertIsNone(self.stored())
        self.assertEqual(self.audit(), [])
        return r.json()

    def test_an_open_position_blocks(self) -> None:
        self.status(positions=[{"instrument_id": BTC, "side": "LONG"}])
        body = self.refused("engine_switch_not_flat")
        self.assertEqual(body["open_positions"]["count"], 1)
        self.assertFalse(body["unknown"])
        v = self.view()
        self.assertEqual(v["blockers"]["open_positions"]["count"], 1)
        self.assertFalse(v["can_switch"])

    def test_an_open_order_blocks(self) -> None:
        self.status(orders=2)
        body = self.refused("engine_switch_not_flat")
        self.assertEqual((body["open_orders"], body["open_positions"]["count"]), (2, 0))
        self.assertIn("2 open order(s)", body["message"])

    def test_orders_the_node_does_not_report_block_too(self) -> None:
        self.status(orders=None)
        body = self.refused("engine_switch_not_flat")
        self.assertTrue(body["unknown"])
        self.assertIn("cannot be verified", body["message"])

    def test_unknown_positions_block(self) -> None:
        self.status(positions=None)
        self.assertTrue(self.refused("engine_switch_not_flat")["unknown"])

    def test_a_silent_node_blocks(self) -> None:
        del self.env.redis.values[self.env.config.node_status_key]  # no status published at all
        self.refused("node_status_unavailable", 503)

    def test_a_node_that_has_not_applied_the_previous_switch_blocks(self) -> None:
        self.status(engine="single")  # the API runs multi, the node still single
        self.refused("engine_switch_in_progress")
        self.status(state="starting")
        self.refused("engine_switch_in_progress")

    def test_flat_account_switches(self) -> None:
        self.status()
        v = self.view()
        self.assertTrue(v["can_switch"])
        self.assertEqual(v["problems"], [])
        self.assertEqual(self.switch("single").status_code, 200)


class TestMainnet(SwitchBase):
    engine = "multi"

    def setUp(self) -> None:
        super().setUp()
        self.env.set_mode("mainnet")
        self.status()

    def test_the_view_asks_for_the_password_and_the_word(self) -> None:
        v = self.view()
        self.assertTrue(v["password_required"])
        self.assertEqual(v["confirm_word"], ENGINE_CONFIRM_WORD)

    def test_it_needs_the_password(self) -> None:
        for body in ({}, {"password": "wrong", "confirm_word": "SWITCH"}):
            r = self.switch("single", **body)
            self.assertEqual((r.status_code, r.json()["error"]), (403, "invalid_password"))
        self.assertIsNone(self.stored())

    def test_it_needs_the_exact_word(self) -> None:
        for word in (None, "", "switch", "SWITCH ", "TRADE REAL MONEY ON MAINNET"):
            r = self.switch("single", password=PASSWORD, confirm_word=word)
            self.assertEqual(
                (r.status_code, r.json()["error"]),
                (403, "engine_switch_confirmation_required"),
                word,
            )
        self.assertIsNone(self.stored())
        self.assertEqual(self.audit(), [])

    def test_with_both_it_switches_and_still_obeys_the_flat_gate(self) -> None:
        good = {"password": PASSWORD, "confirm_word": "SWITCH"}
        self.status(positions=[{"instrument_id": BTC, "side": "LONG"}])
        r = self.switch("single", **good)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "engine_switch_not_flat"))
        self.status()
        self.assertEqual(self.switch("single", **good).status_code, 200)
        self.assertEqual(self.stored(), "single")
        self.assertEqual(len(self.audit()), 1)

    def test_other_modes_do_not_ask(self) -> None:
        self.env.set_mode("demo")
        v = self.view()
        self.assertEqual((v["password_required"], v["confirm_word"]), (False, None))
        self.assertEqual(self.switch("single").status_code, 200)


if __name__ == "__main__":
    unittest.main()
