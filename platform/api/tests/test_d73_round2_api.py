"""
Patch D73, round 2 (review finding B1): a SAVED "recording off" must not starve a second-candle strategy.

* the deploy check also looks at what the Settings screen has saved (it is what the node uses at its next start, and
  a deployment can be what restarts the node): `422 second_candles_switched_off_in_settings`;
* the other way round (saved on, the node still off) the refusal says it is saved and waits for the next start;
* saving "off" while a second-candle strategy is deployed is refused: `409 recording_in_use`;
* the mainnet node is not part of it (it never reads the saved section).
"""

from __future__ import annotations

from typing import Any

from platform_api import runtime_settings

from .test_second_intervals import IID, RISK, Base

PUT = "/api/settings/market-data/recording"


class Round2(Base):
    def status(
        self, *, enabled: bool = True, feature: bool = True, env_default: Any = None
    ) -> None:
        record: dict[str, Any] = {
            "enabled": enabled,
            "bar_spec": "1-MINUTE-LAST",
            "second_candles": {
                "enabled": enabled,
                "feature_enabled": feature,
                "intervals": {IID: ["5-SECOND"]},
            },
        }
        if env_default is not None:
            record["env_default"] = env_default
        self.env.publish_node_status(record_bars=record, mode_source="platform", paper=True)

    def save_raw(self, **section: Any) -> None:
        """Write the saved section straight into the settings file (what a save would have left there)."""
        doc = self.env.settings_doc()
        doc["recording"] = section
        runtime_settings.write_settings(self.env.config.deploy_dir, doc)

    def deploy(self, sid: str | None = None, *, validate_only: bool = True, **kw: Any):
        body = {
            "strategy_id": sid or self.sid,
            "environment": "demo",
            "risk": RISK,
            "dry_run": True,
            "validate_only": validate_only,
            **kw,
        }
        return self.c.post("/api/deployments", json=body, headers=self.env.mh)

    def put(self, body: dict[str, Any]):
        return self.c.put(PUT, json=body, headers=self.env.mh)

    def stored(self) -> dict[str, Any]:
        return self.env.settings_doc().get("recording") or {}


class TestTheDeployCheckLooksAtWhatIsSaved(Round2):
    def test_a_saved_off_with_the_node_still_recording_refuses_a_second_candle_deploy(self) -> None:
        self.status(enabled=True)
        self.save_raw(enabled=False)
        r = self.deploy()
        self.assertEqual(
            (r.status_code, r.json()["error"]), (422, "second_candles_switched_off_in_settings")
        )
        message = r.json()["message"]
        self.assertIn("switched off in Settings (Market data, Recording)", message)
        self.assertIn("when the node next starts", message)
        self.assertIn("this deployment can restart the node", message)
        self.assertNotIn(".env", message)
        self.assertNotIn("docker", message)

    def test_a_saved_second_candles_off_refuses_too(self) -> None:
        self.status(enabled=True)
        self.save_raw(second_bars=False)
        r = self.deploy()
        self.assertEqual(r.json()["error"], "second_candles_switched_off_in_settings")

    def test_a_minute_strategy_is_not_touched(self) -> None:
        self.status(enabled=True)
        self.save_raw(enabled=False)
        self.assertEqual(self.deploy(self.minute_sid).status_code, 200)

    def test_saved_on_and_the_node_recording_passes(self) -> None:
        self.status(enabled=True)
        self.save_raw(enabled=True, bar_spec="5-MINUTE-LAST")
        self.assertEqual(self.deploy().status_code, 200)

    def test_a_default_off_that_was_never_saved_is_the_old_check(self) -> None:
        # nothing is saved: the running node decides, with the old text
        self.status(enabled=False)
        r = self.deploy()
        self.assertEqual((r.status_code, r.json()["error"]), (422, "second_candles_not_recorded"))
        self.assertNotIn("switched on in Settings and applies", r.json()["message"])
        self.assertIn("Switch it on in Settings (Market data, Recording)", r.json()["message"])

    def test_saved_on_while_the_node_runs_off_says_it_is_saved_and_waits(self) -> None:
        self.status(enabled=False)
        self.save_raw(enabled=True)
        r = self.deploy()
        self.assertEqual((r.status_code, r.json()["error"]), (422, "second_candles_not_recorded"))
        self.assertIn("bar recording is switched off on the node", r.json()["message"])
        self.assertIn(
            "It is switched on in Settings and applies when the node next starts.",
            r.json()["message"],
        )
        self.assertNotIn("Switch it on in Settings", r.json()["message"])

    def test_the_env_defaults_the_node_published_are_used_for_unsaved_keys(self) -> None:
        env = {"enabled": True, "bar_spec": "1-MINUTE-LAST", "second_bars": True}
        self.status(enabled=True, env_default=env)
        self.save_raw(bar_spec="5-MINUTE-LAST")  # only the size is saved: recording stays on
        self.assertEqual(self.deploy().status_code, 200)

    def test_a_flatten_is_never_refused_and_a_resume_runs_the_check(self) -> None:
        self.status(enabled=True)
        dep = self.deploy(validate_only=False, dry_run=False)
        self.assertEqual(dep.status_code, 200, dep.text)
        first = dep.json()["deployment"]
        self.save_raw(enabled=False)  # as if it had been left in the file
        # resume publishes the stored strategy again: it looks at the saved value like a new deploy
        r = self.c.post(f"/api/deployments/{first['id']}/resume", json={}, headers=self.env.mh)
        self.assertEqual(
            (r.status_code, r.json()["error"]), (422, "second_candles_switched_off_in_settings")
        )
        # an emergency flatten is never refused by recording
        r = self.c.post(
            f"/api/deployments/{first['id']}/stop", json={"flatten": True}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)

    def test_a_redeploy_is_a_fresh_deploy_and_is_checked_the_same_way(self) -> None:
        self.status(enabled=True)
        first = self.deploy(validate_only=False)
        self.assertEqual(first.status_code, 200, first.text)
        self.c.post(
            f"/api/deployments/{first.json()['deployment']['id']}/stop",
            json={},
            headers=self.env.mh,
        )
        self.save_raw(enabled=False)
        again = self.deploy(validate_only=False)
        self.assertEqual(again.json()["error"], "second_candles_switched_off_in_settings")

    def test_the_mainnet_node_does_not_read_the_saved_section(self) -> None:
        from .helpers import logged_in_env

        env = logged_in_env(engine="multi", mainnet=True, mainnet_environment="mainnet")
        self.addCleanup(env.close)
        platform = env.app.state.platform
        self.assertIsNotNone(platform.deployments.recording_saved)  # the demo service is wired
        self.assertIsNotNone(platform.deployments_mainnet)
        self.assertIsNone(platform.deployments_mainnet.recording_saved)  # the mainnet one is not


class TestSavingOffWhileASecondCandleStrategyRuns(Round2):
    def deployed(self, sid: str | None = None) -> dict[str, Any]:
        self.status(enabled=True)
        r = self.deploy(sid, validate_only=False)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["deployment"]

    def test_switching_recording_off_is_refused_with_a_plain_sentence(self) -> None:
        dep = self.deployed()
        before = (self.env.config.deploy_dir / runtime_settings.SETTINGS_FILE).read_bytes()
        r = self.put({"enabled": False})
        self.assertEqual((r.status_code, r.json()["error"]), (409, "recording_in_use"))
        message = r.json()["message"]
        self.assertIn("A deployed strategy uses second candles (Seconds, ", message)
        self.assertIn(dep["id"][:8], message)
        self.assertIn(
            "Switching recording off would stop its candles at the node's next start.", message
        )
        self.assertTrue(message.endswith("Stop it first. Nothing was changed."))
        self.assertEqual(
            (self.env.config.deploy_dir / runtime_settings.SETTINGS_FILE).read_bytes(), before
        )
        self.assertEqual(self.audit(), [])

    def test_switching_second_candles_off_is_refused_too(self) -> None:
        self.deployed()
        r = self.put({"second_bars": False})
        self.assertEqual((r.status_code, r.json()["error"]), (409, "recording_in_use"))
        self.assertEqual(self.stored(), {})

    def test_turning_it_on_or_changing_the_size_stays_allowed(self) -> None:
        self.deployed()
        self.assertEqual(self.put({"enabled": True}).status_code, 200)
        self.assertEqual(self.put({"bar_spec": "5-MINUTE-LAST"}).status_code, 200)
        self.assertEqual(self.put({"second_bars": True}).status_code, 200)
        self.assertEqual(self.stored()["bar_spec"], "5-MINUTE-LAST")

    def test_off_is_allowed_with_only_minute_strategies_deployed(self) -> None:
        self.deployed(self.minute_sid)
        self.assertEqual(self.put({"enabled": False}).status_code, 200)
        self.assertEqual(self.stored(), {"enabled": False})

    def test_off_is_allowed_with_nothing_deployed(self) -> None:
        self.assertEqual(self.put({"enabled": False}).status_code, 200)

    def test_off_is_allowed_again_after_the_deployment_is_stopped(self) -> None:
        dep = self.deployed()
        self.assertEqual(self.put({"enabled": False}).status_code, 409)
        stop = self.c.post(f"/api/deployments/{dep['id']}/stop", json={}, headers=self.env.mh)
        self.assertEqual(stop.status_code, 200, stop.text)
        self.assertEqual(self.put({"enabled": False}).status_code, 200)

    def test_an_already_saved_off_is_not_a_new_change(self) -> None:
        self.save_raw(enabled=False)
        self.status(enabled=True)
        # nothing second-candle is deployed here: the same value again is just idempotent
        r = self.put({"enabled": False})
        self.assertEqual((r.status_code, r.json()["changed"]), (200, False))

    def test_reset_to_the_default_is_not_blocked(self) -> None:
        self.save_raw(enabled=False)
        self.assertEqual(self.put({"reset": True}).status_code, 200)

    def audit(self) -> list[dict[str, Any]]:
        rows = self.env.app.state.platform.db.list_audit(500)
        return [r for r in rows if r["action"] == "settings_recording"]
