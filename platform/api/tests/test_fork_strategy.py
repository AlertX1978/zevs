"""
A strategy with a trained model (a fork) that another version of Zevs compiled and deployed: this version
cannot compile it, and does it no harm. What is stored stays, the deployment is shown, runs on, is stopped
and closed, and saving the settings keeps the keys this version does not know.
"""

from __future__ import annotations

import copy
import hashlib
import json
import unittest

from platform_api import runtime_settings
from platform_api.compiler import kronos

from .helpers import setUpModule  # noqa: F401 - the socket guard
from .test_engine_switch import SwitchBase
from .test_multi_deployments import BTC, MultiBase

REF = "fk-1a2b3c4d:9f3c2a7b1e4d5a60"


class ForkBase(MultiBase):
    def setUp(self) -> None:
        super().setUp()
        self.db = self.env.app.state.platform.db

    def make_it_a_fork(self, sid: str) -> dict:
        """What the other version stored: its own module and a graph that names a fork."""
        row = self.db.get_version(sid, 1)
        graph = json.loads(row["graph_json"])
        graph["nodes"].append(
            {
                "id": "k9",
                "type": kronos.NODE_TYPE,
                "position": {"x": 0, "y": 0},
                "params": {"model": REF},
            }
        )
        code = row["code"] + "# made with a fork\n"
        sha = hashlib.sha256(code.encode()).hexdigest()
        self.db.execute(
            "UPDATE strategy_versions SET graph_json=?, code=?, code_sha256=?, compile_ok=1 "
            "WHERE strategy_id=? AND version=1",
            (json.dumps(graph), code, sha, sid),
        )
        self.db.execute("UPDATE deployments SET code_sha256=? WHERE strategy_id=?", (sha, sid))
        return dict(self.db.get_version(sid, 1))

    def compile(self, sid: str, **body: object):  # noqa: ANN202
        return self.c.post(f"/api/strategies/{sid}/compile", json=body, headers=self.env.mh)


class TestCompilingAForkVersion(ForkBase):
    def test_the_refusal_is_answered_and_never_stored(self) -> None:
        for body in ({}, {"as_new_version": True}):
            with self.subTest(body=body):
                before = self.make_it_a_fork(self.ema)
                r = self.compile(self.ema, **body)
                self.assertEqual(r.status_code, 200, r.text)
                doc = r.json()
                self.assertEqual((doc["ok"], doc["persisted"], doc["version"]), (False, False, 1))
                self.assertIn(kronos.MODEL_REFUSED_CODE, r.text)
                self.assertEqual(dict(self.db.get_version(self.ema, 1)), before)
                self.assertIsNone(self.db.get_version(self.ema, 2))


class TestARunningForkStrategy(ForkBase):
    def test_it_is_shown_stopped_and_closed(self) -> None:
        running = self.ok(BTC)
        stored = self.make_it_a_fork(self.ema)
        self.assertEqual([d["id"] for d in self.listing()["active"]], [running["id"]])
        self.assertEqual(self.c.get(f"/api/strategies/{self.ema}").status_code, 200)
        closed = self.c.post(
            f"/api/deployments/{running['id']}/stop", json={"flatten": True}, headers=self.env.mh
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        new = closed.json()["deployment"]
        self.assertTrue(new["flatten_only"])
        manifest = json.loads(
            (self.env.config.deploy_dir / "active" / f"{new['id']}.json").read_text()
        )
        self.assertEqual(manifest["strategy"]["module_source"], stored["code"])
        stopped = self.c.post(f"/api/deployments/{new['id']}/stop", json={}, headers=self.env.mh)
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertEqual(self.files(), [])

    def test_a_new_start_is_refused(self) -> None:
        self.make_it_a_fork(self.ema)
        r = self.deploy(BTC)
        self.assertEqual((r.status_code, r.json()["error"]), (422, kronos.MODEL_REFUSED_CODE))

    def test_a_refused_fork_is_said_at_the_deployment(self) -> None:
        running = self.ok(BTC)
        said = "model fk-1a2b3c4d is not available (there is not enough memory in the forecaster to load it)"
        self.env.publish_node_status(
            key_pairs=self.keys,
            deployments=[
                {
                    "id": running["id"],
                    "instrument_id": BTC,
                    "state": "loaded",
                    "forecast": {"state": "unavailable", "message": said},
                }
            ],
        )
        shown = next(d for d in self.listing()["active"] if d["id"] == running["id"])
        text = " ".join(a["text"] for a in shown["alerts"])
        self.assertIn(said, text)
        # the block may still be using its last forecast: the alert must not deny that
        self.assertNotIn("has no value until it is back", text)
        self.assertIn("has at most its last forecast, and none once that is too old", text)


class TestSwitchingToSingle(SwitchBase):
    engine = "multi"

    def test_a_deployed_fork_keeps_the_engine_multi(self) -> None:
        self.db = self.env.app.state.platform.db
        running = self.ok(BTC)
        ForkBase.make_it_a_fork(self, self.ema)
        self.status()
        r = self.switch("single")
        self.assertEqual((r.status_code, r.json()["error"]), (409, "engine_switch_trained_model"))
        self.assertIn(
            "This strategy uses a model you trained. It needs the deployment engine Multi. "
            "Stop it first, then switch",
            r.json()["message"],
        )
        self.assertEqual([d["id"] for d in r.json()["deployments"]], [running["id"]])
        self.assertIsNone(self.stored())
        view = self.view()
        self.assertFalse(view["can_switch"])
        self.assertEqual([p["code"] for p in view["problems"]], ["engine_switch_trained_model"])
        self.c.post(f"/api/deployments/{running['id']}/stop", json={}, headers=self.env.mh)
        self.assertEqual(self.switch("single").status_code, 200)


class TestSettingsOfAnotherVersionStay(ForkBase):
    def stored(self) -> dict:
        return json.loads(runtime_settings.settings_path(self.env.config.deploy_dir).read_text())

    def test_the_number_of_forks_and_unknown_keys_survive_a_save(self) -> None:
        path = runtime_settings.settings_path(self.env.config.deploy_dir)
        self.env.set_mode("demo")
        doc = self.stored()
        doc.update({"kronos_forks_in_memory": 3, "a_later_key": {"x": [1, 2]}})
        path.write_text(json.dumps(doc))
        other = copy.deepcopy(self.env.settings_doc())
        other["mode"] = "testnet"
        runtime_settings.write_settings(self.env.config.deploy_dir, other)
        saved = self.stored()
        self.assertEqual(saved["mode"], "testnet")
        self.assertEqual(saved["kronos_forks_in_memory"], 3)
        self.assertEqual(saved["a_later_key"], {"x": [1, 2]})
        # and through the API, as the Settings screen saves
        r = self.c.put(
            "/api/settings/forecast", json={"every_n": {"1-MINUTE": 30}}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)
        saved = self.stored()
        self.assertEqual(
            (saved["kronos_forks_in_memory"], saved["a_later_key"]), (3, {"x": [1, 2]})
        )

    def test_a_key_this_version_removes_stays_removed(self) -> None:
        self.env.set_mode("demo")
        with_engine = {**self.env.settings_doc(), "deployment_engine": "multi"}
        runtime_settings.write_settings(self.env.config.deploy_dir, with_engine)
        without = dict(with_engine)
        del without["deployment_engine"]
        runtime_settings.write_settings(self.env.config.deploy_dir, without)
        self.assertNotIn("deployment_engine", self.stored())

    def test_a_damaged_file_never_stops_a_save(self) -> None:
        self.env.set_mode("demo")
        doc = self.env.settings_doc()
        path = runtime_settings.settings_path(self.env.config.deploy_dir)
        for damaged in ("", "[1]", "{not json"):
            path.write_text(damaged)
            runtime_settings.write_settings(self.env.config.deploy_dir, doc)
            self.assertEqual(self.stored()["mode"], "demo")


if __name__ == "__main__":
    unittest.main()
