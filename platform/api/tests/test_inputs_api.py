"""
Patch 2.1: input parameters through the API (backtest request -> job -> run row; deploy request ->
manifest -> deployment row -> node options), validation (422), audit entries, flatten / resume,
the database migration and the node-side manifest guard.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from platform_api import catalog_ops, manifest
from platform_api.compiler import compile_graph
from platform_api.db import Database
from platform_worker import fixtures

from .helpers import logged_in_env

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))


def input_graph() -> dict:
    return json.loads((GOLDEN / "input_params.graph.json").read_text())


class TestBacktestInputs(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.sid = self.c.post(
            "/api/strategies", json={"name": "IN", "graph": input_graph()}, headers=self.env.mh
        ).json()["id"]
        inst = fixtures.make_instrument()
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        cat.write_instruments([inst])
        cat.write_bars(fixtures.make_bars(inst, 50))

    def request(self, **kw: object):
        body = {
            "source": "strategy",
            "strategy_id": self.sid,
            "start": "2025-10-01T00:00:00Z",
            "end": "2025-12-01T00:00:00Z",
            **kw,
        }
        return self.c.post("/api/backtests", json=body, headers=self.env.mh)

    def job(self, response) -> dict:  # noqa: ANN001
        return json.loads(
            (self.env.config.jobs_dir / "inbox" / f"{response.json()['id']}.json").read_text()
        )

    def test_version_info_declares_the_inputs(self) -> None:
        version = self.c.get(f"/api/strategies/{self.sid}/versions/1").json()
        names = {i["name"]: i for i in version["info"]["inputs"]}
        self.assertEqual(sorted(names), ["fast", "qty", "slow", "stop"])
        self.assertEqual(
            names["fast"],
            {"name": "fast", "default": 8.0, "min": 2.0, "max": 50.0, "integer": True},
        )
        self.assertEqual(names["stop"]["min"], 0.1)

    def test_defaults_are_recorded_when_nothing_is_sent(self) -> None:
        r = self.request()
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(self.job(r)["inputs"], {"fast": 8, "qty": 0.01, "slow": 21, "stop": 1.5})
        # the run row (params) records the values it ran with
        self.assertEqual(r.json()["params"]["inputs"], self.job(r)["inputs"])

    def test_values_reach_the_job_the_run_row_and_the_audit_log(self) -> None:
        r = self.request(inputs={"fast": 5, "slow": 17.0, "stop": 2.5})
        self.assertEqual(r.status_code, 202, r.text)
        expected = {"fast": 5, "qty": 0.01, "slow": 17, "stop": 2.5}
        self.assertEqual(self.job(r)["inputs"], expected)
        shown = self.c.get(f"/api/backtests/{r.json()['id']}").json()
        self.assertEqual(shown["params"]["inputs"], expected)
        entries = [
            e
            for e in self.c.get("/api/audit").json()["entries"]
            if e["action"] == "backtest_create"
        ]
        self.assertEqual(entries[0]["detail"]["inputs"], expected)

    def test_invalid_values_are_422_and_nothing_is_written(self) -> None:
        bad_values = [
            {"fast": 1},  # below the minimum
            {"fast": 51},  # above the maximum
            {"fast": 2.5},  # not a whole number
            {"stop": 0.05},
            {"stop": 11},
            {"qty": 0},
            {"qty": 0.5},
            {"nope": 1},  # unknown
            {"fast": True},
            {"fast": "5"},
            {"fast": None},
            {"fast": [5]},
            {"fast": 10**400},
            {"bad name": 1},
            {"x" * 40: 1},
        ]
        for bad in bad_values:
            r = self.request(inputs=bad)
            self.assertEqual(r.status_code, 422, (bad, r.text))
        for junk in ([1], "x", 5, True):
            self.assertEqual(self.request(inputs=junk).status_code, 422, junk)
        self.assertEqual(list((self.env.config.jobs_dir / "inbox").glob("*.json")), [])
        r = self.request(inputs={"fast": 99})
        self.assertEqual(r.json()["error"], "bad_inputs")
        self.assertIn("between 2 and 50", r.json()["message"])

    def test_nan_and_infinity_in_the_json_are_rejected(self) -> None:
        for token in ("NaN", "Infinity", "-Infinity"):
            body = (
                '{"source":"strategy","strategy_id":"%s","start":"2025-10-01T00:00:00Z",'
                '"end":"2025-12-01T00:00:00Z","inputs":{"stop":%s}}' % (self.sid, token)
            )
            headers = {**self.env.mh, "content-type": "application/json"}
            r = self.c.post("/api/backtests", content=body, headers=headers)
            self.assertIn(r.status_code, (400, 422), (token, r.text))

    def test_a_strategy_without_inputs_refuses_inputs(self) -> None:
        plain = json.loads((GOLDEN / "ema_cross.graph.json").read_text())
        sid = self.c.post(
            "/api/strategies", json={"name": "PLAIN", "graph": plain}, headers=self.env.mh
        ).json()["id"]
        self.assertEqual(self.request(strategy_id=sid).status_code, 202)
        r = self.request(strategy_id=sid, inputs={"fast": 5})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "bad_inputs")
        # and an old-style job has no "inputs" key at all
        ok = self.request(strategy_id=sid)
        self.assertNotIn("inputs", self.job(ok))

    def test_custom_code_has_no_inputs(self) -> None:
        r = self.c.post(
            "/api/backtests",
            json={
                "source": "custom",
                "code": "def create_strategy(a, b, c): ...",
                "instrument_id": "BTCUSDT-LINEAR.BYBIT",
                "interval": "1-MINUTE",
                "start": "2025-10-01T00:00:00Z",
                "end": "2025-12-01T00:00:00Z",
                "inputs": {"fast": 5},
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 422, r.text)

    def test_preflight_uses_the_requested_size(self) -> None:
        r = self.c.post(
            "/api/backtests/preflight",
            json={
                "source": "strategy",
                "strategy_id": self.sid,
                "start": "2025-10-01T00:00:00Z",
                "end": "2025-12-01T00:00:00Z",
                "inputs": {"qty": 0.0005},  # below the 0.001 lot
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([w["code"] for w in r.json()["warnings"]], ["size_below_min"])
        ok = self.c.post(
            "/api/backtests/preflight",
            json={
                "source": "strategy",
                "strategy_id": self.sid,
                "start": "2025-10-01T00:00:00Z",
                "end": "2025-12-01T00:00:00Z",
                "inputs": {"qty": "junk"},  # ignored by the pre-flight, refused by the real request
            },
            headers=self.env.mh,
        )
        self.assertEqual(ok.status_code, 200, ok.text)


class TestDeployInputs(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.sid = self.c.post(
            "/api/strategies", json={"name": "IN", "graph": input_graph()}, headers=self.env.mh
        ).json()["id"]
        self.env.publish_node_status(
            key_pairs={"demo": True, "testnet": True, "mainnet": True}, mainnet_confirm_set=True
        )

    def deploy(self, **kw: object):
        body = {
            "strategy_id": self.sid,
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            **kw,
        }
        self.env.set_mode("testnet")
        return self.c.post("/api/deployments", json=body, headers=self.env.mh)

    def active(self) -> dict:
        loaded, _ = manifest.read_manifest(self.env.config.deploy_dir)
        return loaded

    def row(self) -> dict:
        return self.env.app.state.platform.db.one(
            "SELECT * FROM deployments ORDER BY created_at DESC LIMIT 1"
        )

    def test_values_reach_manifest_row_audit_and_status(self) -> None:
        r = self.deploy(inputs={"fast": 6, "stop": 2})
        self.assertEqual(r.status_code, 200, r.text)
        expected = {"fast": 6.0, "qty": 0.01, "slow": 21.0, "stop": 2.0}
        self.assertEqual(self.active()["inputs"], expected)
        self.assertEqual(json.loads(self.row()["inputs_json"]), expected)
        self.assertEqual(r.json()["deployment"]["inputs"], expected)
        current = self.c.get("/api/deployments").json()["current"]
        self.assertEqual(current["inputs"], expected)
        audit = [e for e in self.c.get("/api/audit").json()["entries"] if e["action"] == "deploy"]
        self.assertEqual(audit[0]["detail"]["inputs"], expected)

    def test_defaults_when_nothing_is_sent(self) -> None:
        r = self.deploy()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            self.active()["inputs"], {"fast": 8.0, "qty": 0.01, "slow": 21.0, "stop": 1.5}
        )

    def test_validate_only_previews_the_inputs_and_writes_nothing(self) -> None:
        r = self.deploy(inputs={"fast": 7}, validate_only=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["manifest_preview"]["inputs"]["fast"], 7.0)
        self.assertFalse((self.env.config.deploy_dir / "active.json").exists())

    def test_invalid_values_are_422(self) -> None:
        for bad in (
            {"fast": 1},
            {"fast": 51},
            {"fast": 2.5},
            {"stop": 0},
            {"qty": 1},
            {"nope": 1},
            {"fast": True},
            {"fast": "5"},
            {"fast": 10**400},
            {"bad name": 1},
        ):
            r = self.deploy(inputs=bad)
            self.assertEqual(r.status_code, 422, (bad, r.text))
        self.assertFalse((self.env.config.deploy_dir / "active.json").exists())
        r = self.deploy(inputs={"fast": 99})
        self.assertEqual(r.json()["error"], "bad_inputs")
        rejected = [
            e
            for e in self.c.get("/api/audit").json()["entries"]
            if e["action"] == "deploy_rejected"
        ]
        self.assertTrue(rejected)

    def test_flatten_and_resume_keep_the_inputs(self) -> None:
        self.assertEqual(self.deploy(inputs={"fast": 9, "slow": 40}).status_code, 200)
        r = self.c.post("/api/deployments/stop", json={"flatten": True}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.active()["inputs"]["fast"], 9.0)
        self.assertEqual(self.active()["inputs"]["slow"], 40.0)
        current = self.c.get("/api/deployments").json()["current"]
        r = self.c.post(f"/api/deployments/{current['id']}/resume", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.active()["inputs"]["fast"], 9.0)
        self.assertEqual(json.loads(self.row()["inputs_json"])["slow"], 40.0)

    def test_a_graph_without_inputs_has_no_inputs_in_its_manifest(self) -> None:
        plain = json.loads((GOLDEN / "ema_cross.graph.json").read_text())
        self.sid = self.c.post(
            "/api/strategies", json={"name": "PLAIN", "graph": plain}, headers=self.env.mh
        ).json()["id"]
        self.assertEqual(self.deploy().status_code, 200)
        self.assertNotIn("inputs", self.active())
        self.assertIsNone(self.row()["inputs_json"])
        self.assertEqual(self.deploy(inputs={"fast": 5}).status_code, 422)

    def test_the_deployed_module_is_the_compiled_one(self) -> None:
        self.assertEqual(self.deploy().status_code, 200)
        doc = self.active()
        compiled = compile_graph(input_graph())
        self.assertEqual(doc["strategy"]["module_sha256"], compiled.code_sha256)
        self.assertEqual(doc["strategy"]["module_source"], compiled.code)


class TestManifestInputs(unittest.TestCase):
    def doc(self, **extra: object) -> dict:
        compiled = compile_graph(input_graph())
        return {
            "version": 1,
            "action": "deploy",
            "deployment_id": "dep-12345678",
            "environment": "testnet",
            "instrument_id": "BTCUSDT-LINEAR.BYBIT",
            "bar_type": "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
            "strategy": {
                "strategy_id": "s",
                "name": "n",
                "version": 1,
                "graph_sha256": compiled.graph_sha256,
                "module_sha256": compiled.code_sha256,
                "module_source": compiled.code,
                "origin": "compiled",
                "places_orders": True,
            },
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            **extra,
        }

    def test_valid_and_absent(self) -> None:
        self.assertNotIn("inputs", manifest.validate_manifest(self.doc()))
        self.assertNotIn("inputs", manifest.validate_manifest(self.doc(inputs={})))
        got = manifest.validate_manifest(self.doc(inputs={"fast": 5, "stop": 1.5}))
        self.assertEqual(got["inputs"], {"fast": 5.0, "stop": 1.5})

    def test_malformed_inputs_are_refused(self) -> None:
        for bad in (
            [1],
            "x",
            5,
            {"fast": True},
            {"fast": "5"},
            {"fast": None},
            {"fast": float("nan")},
            {"fast": float("inf")},
            {"fast": 1e13},
            {"fast": 10**400},
            {"bad name": 1},
            {"1x": 1},
            {"x" * 33: 1},
            {f"n{i}": 1 for i in range(40)},
        ):
            with self.assertRaises(manifest.ManifestError, msg=repr(bad)):
                manifest.validate_manifest(self.doc(inputs=bad))


class TestInputsMigration(unittest.TestCase):
    def test_existing_database_gets_the_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            conn = sqlite3.connect(path)
            conn.executescript(
                "CREATE TABLE deployments (id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL, "
                "strategy_version INTEGER NOT NULL, strategy_name TEXT, code_sha256 TEXT NOT NULL, "
                "environment TEXT NOT NULL, instrument_id TEXT NOT NULL, risk_json TEXT NOT NULL, "
                "dry_run INTEGER NOT NULL DEFAULT 0, places_orders INTEGER NOT NULL DEFAULT 0, "
                "manifest_sha256 TEXT, state TEXT NOT NULL, created_at REAL NOT NULL, "
                "stopped_at REAL, stop_reason TEXT);"
                "INSERT INTO deployments VALUES ('d','s',1,'n','c','demo','BTCUSDT-LINEAR.BYBIT',"
                "'{}',0,0,NULL,'stopped',1.0,NULL,NULL);"
            )
            conn.commit()
            conn.close()
            db = Database(path)
            row = db.one("SELECT * FROM deployments WHERE id='d'")
            assert row is not None
            self.assertIsNone(row["inputs_json"])
            db.close()
            Database(path).close()  # opening twice is fine (column exists)


class TestStoredInputsSurviveStricterChecks(unittest.TestCase):
    """
    Flatten and Resume publish the stored module with the stored values: a later, stricter input check
    (or a stored graph the current compiler would reject) must never make them fail.
    """

    def test_flatten_and_resume_skip_the_input_checks(self) -> None:
        env = logged_in_env()
        self.addCleanup(env.close)
        c = env.client
        sid = c.post(
            "/api/strategies", json={"name": "IN", "graph": input_graph()}, headers=env.mh
        ).json()["id"]
        env.publish_node_status(key_pairs={"demo": True, "testnet": True}, mainnet_confirm_set=True)
        env.set_mode("testnet")
        body = {
            "strategy_id": sid,
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            "inputs": {"fast": 9},
            "dry_run": False,
        }
        self.assertEqual(c.post("/api/deployments", json=body, headers=env.mh).status_code, 200)
        db = env.app.state.platform.db
        db.execute(
            "UPDATE strategy_versions SET graph_json=replace(graph_json, '\"qty\":0.02', '\"qty\":-1')"
        )
        problem = "stricter rule"
        with (
            mock.patch("platform_api.deployments.check_input_values", return_value=({}, problem)),
            mock.patch("platform_api.deployments.check_input_combination", return_value=problem),
        ):
            r = c.post("/api/deployments/stop", json={"flatten": True}, headers=env.mh)
            self.assertEqual(r.status_code, 200, r.text)
            loaded, _ = manifest.read_manifest(env.config.deploy_dir)
            self.assertTrue(loaded["flatten_only"])
            self.assertEqual(loaded["inputs"]["fast"], 9.0)
            current = c.get("/api/deployments").json()["current"]
            r = c.post(f"/api/deployments/{current['id']}/resume", json={}, headers=env.mh)
            self.assertEqual(r.status_code, 200, r.text)
            loaded, _ = manifest.read_manifest(env.config.deploy_dir)
            self.assertEqual(loaded["inputs"]["fast"], 9.0)
            # a fresh deploy still runs the checks
            fresh = c.post("/api/deployments", json=body, headers=env.mh)
            self.assertEqual(fresh.status_code, 422, fresh.text)


if __name__ == "__main__":
    unittest.main()


def macd_graph() -> dict:
    """
    MACD periods read from two input variables: each value is valid alone (2..50 and 3..200) but
    fast must stay below slow, which only the combination can show.
    """
    nid = lambda i, t, **p: {"id": i, "type": t, "params": p}  # noqa: E731
    return {
        "schema_version": 1,
        "name": "macd inputs",
        "nodes": [
            nid("src", "bars", instrument_id="BTCUSDT-LINEAR.BYBIT", interval="1-MINUTE"),
            nid("px", "price", field="close"),
            nid("vf", "variable", name="fast", kind="input", value=12, min=2, max=50, integer=True),
            nid(
                "vs", "variable", name="slow", kind="input", value=26, min=3, max=200, integer=True
            ),
            nid("m", "macd", fast_period="$fast", slow_period="$slow", signal_period=9),
            nid("k", "constant", value=0.0),
            nid("gt", "greater_than"),
            nid("size", "position_size", mode="fixed_qty", qty=0.01),
            nid("buy", "market_buy"),
            nid("mp", "max_position", qty=0.02),
        ],
        "edges": [
            {"source": "src", "source_port": "bar", "target": "px", "target_port": "bar"},
            {"source": "px", "source_port": "value", "target": "m", "target_port": "input"},
            {"source": "m", "source_port": "hist", "target": "gt", "target_port": "a"},
            {"source": "k", "source_port": "value", "target": "gt", "target_port": "b"},
            {"source": "gt", "source_port": "out", "target": "buy", "target_port": "when"},
            {"source": "size", "source_port": "size", "target": "buy", "target_port": "size"},
        ],
    }


class TestInputCombinations(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.sid = self.c.post(
            "/api/strategies", json={"name": "M", "graph": macd_graph()}, headers=self.env.mh
        ).json()["id"]
        inst = fixtures.make_instrument()
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        cat.write_instruments([inst])
        cat.write_bars(fixtures.make_bars(inst, 50))
        self.env.publish_node_status(key_pairs={"demo": True}, mainnet_confirm_set=False)

    def test_helper_applies_every_cross_parameter_rule(self) -> None:
        from platform_api.compiler.variables import check_input_combination

        self.assertIsNone(check_input_combination(macd_graph(), {"fast": 12, "slow": 26}))
        self.assertIsNone(check_input_combination(macd_graph(), {}))
        message = check_input_combination(macd_graph(), {"fast": 30, "slow": 20})
        self.assertIn("fast_period must be < slow_period", message or "")

    def test_backtest_refuses_the_combination_and_writes_nothing(self) -> None:
        body = {
            "source": "strategy",
            "strategy_id": self.sid,
            "start": "2025-10-01T00:00:00Z",
            "end": "2025-12-01T00:00:00Z",
        }
        r = self.c.post(
            "/api/backtests", json={**body, "inputs": {"fast": 30, "slow": 20}}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"], "bad_inputs")
        self.assertIn("fast_period must be < slow_period", r.json()["message"])
        self.assertEqual(list((self.env.config.jobs_dir / "inbox").glob("*.json")), [])
        self.assertEqual(self.c.get("/api/backtests").json()["backtests"], [])
        ok = self.c.post(
            "/api/backtests", json={**body, "inputs": {"fast": 10, "slow": 20}}, headers=self.env.mh
        )
        self.assertEqual(ok.status_code, 202, ok.text)

    def test_deploy_refuses_the_combination_and_writes_no_manifest_or_row(self) -> None:
        self.env.set_mode("demo")
        body = {
            "strategy_id": self.sid,
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
        }
        for validate_only in (True, False):
            r = self.c.post(
                "/api/deployments",
                json={**body, "inputs": {"fast": 30, "slow": 20}, "validate_only": validate_only},
                headers=self.env.mh,
            )
            self.assertEqual(r.status_code, 422, r.text)
            self.assertEqual(r.json()["error"], "bad_inputs")
        self.assertFalse((self.env.config.deploy_dir / "active.json").exists())
        db = self.env.app.state.platform.db
        self.assertEqual(db.all("SELECT id FROM deployments"), [])
        good = self.c.post(
            "/api/deployments",
            json={**body, "inputs": {"fast": 10, "slow": 20}},
            headers=self.env.mh,
        )
        self.assertEqual(good.status_code, 200, good.text)
