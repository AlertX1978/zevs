"""
Patch D4: leverage that sizes positions ("% of equity" becomes % of equity x leverage).

Covers the compiler (version, config, label), the deploy wizard's `sizing_leverage` (validation,
default, stored on the deployment row, audited, manifest), the paper rule, the sizing preview used
by the confirm dialog, the percent-of-equity pre-flight arithmetic and the SQLite migration.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

from platform_api import catalog_ops, manifest, sizing_check
from platform_api.compiler import compile_graph
from platform_api.compiler.codegen import COMPILER_VERSION
from platform_api.compiler.registry import NODE_SPECS
from platform_api.db import Database
from platform_worker import fixtures

from .helpers import logged_in_env

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))


def golden_graph(name: str) -> dict:
    return json.loads((GOLDEN / f"{name}.graph.json").read_text())


def percent_graph(percent: float = 1.0) -> dict:
    graph = golden_graph("ema_cross")
    for node in graph["nodes"]:
        if node["type"] == "position_size":
            node["params"] = {"mode": "percent_equity", "percent": percent}
    return graph


class TestCompilerV7(unittest.TestCase):
    def test_version_and_plumbing_only_in_the_module(self) -> None:
        self.assertEqual(COMPILER_VERSION, 30)
        code = compile_graph(percent_graph()).code
        self.assertIsNotNone(code)
        assert code is not None
        self.assertIn("COMPILER_VERSION = 30", code)
        self.assertIn("sizing_leverage: float = 1.0", code)
        self.assertIn('"sizing_leverage",', code)
        self.assertIn("equity * value / 100.0 * self._leverage / price", code)
        # nothing imported beyond the existing allowlist
        imports = sorted(re.findall(r"^(?:from|import) [\w.]+", code, re.M))
        self.assertEqual(
            imports,
            sorted(
                [
                    "from __future__",
                    "from decimal",
                    "from nautilus_trader.config",
                    "from nautilus_trader.indicators",
                    "from nautilus_trader.model",
                    "from nautilus_trader.trading",
                ]
            ),
        )

    def test_compile_is_deterministic(self) -> None:
        a, b = compile_graph(percent_graph(2.5)), compile_graph(percent_graph(2.5))
        self.assertEqual(a.code_sha256, b.code_sha256)

    def test_builder_label_mentions_leverage(self) -> None:
        params = {p.name: p for p in NODE_SPECS["position_size"].params}
        self.assertEqual(params["percent"].label, "Percent of equity (× leverage)")


class TestSizingMath(unittest.TestCase):
    spec = {
        "instrument_id": "BTCUSDT-LINEAR.BYBIT",
        "size_increment": "0.001",
        "min_quantity": "0.001",
        "max_quantity": "1500.0",
        "min_notional": 5.0,
        "margin_init": 0.1,
    }

    def inputs(self, sizes: list[dict], max_position: float | None = None) -> dict:
        return {
            "sizes": sizes,
            "max_position": max_position,
            "instrument_id": "BTCUSDT-LINEAR.BYBIT",
            "interval": "1-MINUTE",
            "places_orders": True,
        }

    def test_percent_preflight_scales_with_leverage(self) -> None:
        pct = self.inputs([{"mode": "percent_equity", "value": 0.1}])
        # 0.1 % of 50000 at 60000 = 0.00083 BTC (below the 0.001 lot) at 1x, 0.0083 BTC at 10x
        small = sizing_check.check_sizing(
            pct, self.spec, price=60000.0, starting_balance=50000.0, leverage=1.0
        )
        self.assertEqual([w["code"] for w in small], ["percent_equity_too_small"])
        big = sizing_check.check_sizing(
            pct, self.spec, price=60000.0, starting_balance=50000.0, leverage=10.0
        )
        self.assertEqual(big, [])  # 50000 * 0.1% * 10 / 60000 = 0.0083 BTC

    def test_one_x_message_is_unchanged(self) -> None:
        pct = self.inputs([{"mode": "percent_equity", "value": 0.001}])
        got = sizing_check.check_sizing(pct, self.spec, price=60000.0, starting_balance=1000.0)
        self.assertIn("0.001% of equity (1000 / ~60000)", got[0]["message"])
        got10 = sizing_check.check_sizing(
            pct, self.spec, price=60000.0, starting_balance=1000.0, leverage=2.0
        )
        self.assertIn("0.001% of equity x 2 (1000 / ~60000)", got10[0]["message"])

    def test_fixed_qty_ignores_leverage(self) -> None:
        fixed = self.inputs([{"mode": "fixed_qty", "value": 0.01}])
        one = sizing_check.leverage_summary(fixed, self.spec, leverage=1.0, price=60000.0)
        ten = sizing_check.leverage_summary(fixed, self.spec, leverage=10.0, price=60000.0)
        assert one and ten
        self.assertEqual(one["sizes"][0]["quantity"], ten["sizes"][0]["quantity"])
        self.assertIsNone(ten["sizes"][0]["effective_percent"])

    def test_summary_effective_percent_quantity_margin_and_caps(self) -> None:
        pct = self.inputs([{"mode": "percent_equity", "value": 1.0}])
        s1 = sizing_check.leverage_summary(
            pct, self.spec, leverage=1.0, price=60000.0, balance=10000.0
        )
        s10 = sizing_check.leverage_summary(
            pct, self.spec, leverage=10.0, price=60000.0, balance=10000.0
        )
        assert s1 and s10
        self.assertAlmostEqual(s1["sizes"][0]["quantity"], 10000 * 0.01 / 60000)
        self.assertAlmostEqual(s10["sizes"][0]["quantity"], 10 * s1["sizes"][0]["quantity"])
        self.assertEqual(s10["sizes"][0]["effective_percent"], 10.0)
        self.assertAlmostEqual(s10["sizes"][0]["notional"], 1000.0)
        self.assertAlmostEqual(s10["sizes"][0]["margin"], 1000.0 / 10 * 0.1)
        capped = sizing_check.leverage_summary(
            pct,
            self.spec,
            leverage=10.0,
            price=60000.0,
            balance=10000.0,
            max_order_notional=500.0,
            max_position_qty=0.5,
        )
        assert capped
        self.assertEqual(capped["sizes"][0]["capped_by"], "max_order_notional")
        self.assertAlmostEqual(capped["sizes"][0]["notional"], 0.97 * 500.0)
        pos = sizing_check.leverage_summary(
            pct,
            self.spec,
            leverage=10.0,
            price=60000.0,
            balance=10000.0,
            max_position_qty=0.001,
        )
        assert pos
        self.assertEqual(pos["sizes"][0]["capped_by"], "max_position")
        self.assertAlmostEqual(pos["sizes"][0]["quantity"], 0.001)

    def test_summary_without_balance_gives_percentages_only(self) -> None:
        pct = self.inputs([{"mode": "percent_equity", "value": 2.0}])
        got = sizing_check.leverage_summary(pct, self.spec, leverage=5.0, price=60000.0)
        assert got
        self.assertEqual(got["sizes"][0]["effective_percent"], 10.0)
        self.assertIsNone(got["sizes"][0]["quantity"])
        self.assertIsNone(sizing_check.leverage_summary(self.inputs([]), self.spec, leverage=2.0))


class TestDeployWizardLeverage(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.sid = self.c.post(
            "/api/strategies",
            json={"name": "PCT", "graph": percent_graph(1.0)},
            headers=self.env.mh,
        ).json()["id"]
        self.keys = {"demo": True, "testnet": True, "mainnet": True}
        self.env.publish_node_status(key_pairs=self.keys, mainnet_confirm_set=True)

    def deploy(self, environment: str = "testnet", **kw: object):
        body = {
            "strategy_id": self.sid,
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            **kw,
        }
        self.env.set_mode(environment)
        return self.c.post("/api/deployments", json=body, headers=self.env.mh)

    def active(self) -> dict:
        loaded, _ = manifest.read_manifest(self.env.config.deploy_dir)
        return loaded

    def row(self) -> dict:
        db = self.env.app.state.platform.db
        return db.one("SELECT * FROM deployments ORDER BY created_at DESC LIMIT 1") or {}

    def test_default_is_one_x_and_is_stored_and_audited(self) -> None:
        r = self.deploy()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.active()["sizing_leverage"], 1.0)
        self.assertEqual(self.row()["sizing_leverage"], 1.0)
        self.assertEqual(r.json()["deployment"]["sizing_leverage"], 1.0)
        audit = [e for e in self.c.get("/api/audit").json()["entries"] if e["action"] == "deploy"]
        self.assertEqual(audit[0]["detail"]["sizing_leverage"], 1.0)

    def test_testnet_leverage_reaches_manifest_row_audit_and_status(self) -> None:
        r = self.deploy(sizing_leverage=7.5)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.active()["sizing_leverage"], 7.5)
        self.assertEqual(self.row()["sizing_leverage"], 7.5)
        current = self.c.get("/api/deployments").json()["current"]
        self.assertEqual(current["sizing_leverage"], 7.5)
        audit = [e for e in self.c.get("/api/audit").json()["entries"] if e["action"] == "deploy"]
        self.assertEqual(audit[0]["detail"]["sizing_leverage"], 7.5)

    def test_validation_bounds(self) -> None:
        for bad in (0, 0.99, -1, 100.5, 1000, "abc", None, True, "5"):
            r = self.deploy(sizing_leverage=bad)
            self.assertEqual(r.status_code, 422, (bad, r.text))
        for good in (1, 1.0, 100, 100.0, 2.25):
            r = self.deploy(sizing_leverage=good)
            self.assertEqual(r.status_code, 200, (good, r.text))

    def test_mainnet_leverage_needs_no_phrase(self) -> None:
        # Patch D63: no typed phrase for a mainnet deployment (one given is ignored)
        r = self.deploy("mainnet", sizing_leverage=10)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.active()["sizing_leverage"], 10.0)

    def test_validate_only_previews_leverage_and_writes_nothing(self) -> None:
        r = self.deploy(sizing_leverage=4, validate_only=True)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["manifest_preview"]["sizing_leverage"], 4.0)
        self.assertFalse((self.env.config.deploy_dir / "active.json").exists())
        summary = body["sizing_summary"]
        self.assertEqual(summary["leverage"], 4.0)
        self.assertEqual(summary["sizes"][0]["effective_percent"], 4.0)

    def test_paper_uses_the_settings_leverage(self) -> None:
        doc = self.env.settings_doc()
        doc["paper"]["leverage"] = 3
        manifest_lib_write(self.env, doc)
        r = self.deploy("demo")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.active()["sizing_leverage"], 3.0)
        self.assertEqual(self.row()["sizing_leverage"], 3.0)
        # an explicit value that is not the paper leverage is refused, 1 / the paper value are fine
        bad = self.deploy("demo", sizing_leverage=8)
        self.assertEqual((bad.status_code, bad.json()["error"]), (422, "sizing_leverage_paper"))
        self.assertEqual(self.deploy("demo", sizing_leverage=3).status_code, 200)

    def test_flatten_and_resume_keep_the_leverage(self) -> None:
        self.assertEqual(self.deploy(sizing_leverage=6).status_code, 200)
        r = self.c.post("/api/deployments/stop", json={"flatten": True}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.active()["sizing_leverage"], 6.0)
        self.assertTrue(self.active()["flatten_only"])

    def test_paper_flatten_and_resume_survive_a_paper_leverage_edit(self) -> None:
        doc = self.env.settings_doc()
        doc["paper"]["leverage"] = 5
        manifest_lib_write(self.env, doc)
        self.assertEqual(self.deploy("demo").status_code, 200)
        self.assertEqual(self.active()["sizing_leverage"], 5.0)
        doc = self.env.settings_doc()
        doc["paper"]["leverage"] = 3  # edited in Settings; the stored row still says 5
        manifest_lib_write(self.env, doc)
        r = self.c.post("/api/deployments/stop", json={"flatten": True}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.active()["sizing_leverage"], 3.0)
        self.assertTrue(self.active()["flatten_only"])
        current = self.c.get("/api/deployments").json()["current"]
        r = self.c.post(f"/api/deployments/{current['id']}/resume", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.active()["sizing_leverage"], 3.0)

    def test_sizing_endpoint_returns_the_summary(self) -> None:
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        btc = fixtures.make_instrument()
        cat.write_instruments([btc])
        cat.write_bars(fixtures.make_bars(btc, 50))
        body = {
            "strategy_id": self.sid,
            "sizing_leverage": 5,
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
        }
        self.env.set_mode("testnet")
        r = self.c.post("/api/deployments/sizing", json=body, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        summary = r.json()["sizing_summary"]
        self.assertEqual(summary["leverage"], 5.0)
        self.assertEqual(summary["sizes"][0]["effective_percent"], 5.0)
        self.assertFalse(summary["paper"])
        self.assertIsNone(summary["balance"])
        # paper: the settings leverage and balance, amounts included
        self.env.set_mode("demo")
        body.pop("sizing_leverage")
        r = self.c.post("/api/deployments/sizing", json=body, headers=self.env.mh)
        summary = r.json()["sizing_summary"]
        self.assertTrue(summary["paper"])
        self.assertEqual(summary["leverage"], 1.0)
        self.assertEqual(summary["balance"], 10000.0)
        self.assertIsNotNone(summary["sizes"][0]["notional"])


def manifest_lib_write(env, doc: dict) -> None:  # noqa: ANN001
    from platform_api import runtime_settings

    runtime_settings.write_settings(env.config.deploy_dir, doc)


class TestMigration(unittest.TestCase):
    def test_existing_database_gets_the_column_with_default_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "platform.db"
            first = Database(path)
            first.close()
            conn = sqlite3.connect(str(path))
            conn.execute("ALTER TABLE deployments DROP COLUMN sizing_leverage")
            conn.execute(
                "INSERT INTO deployments (id, strategy_id, strategy_version, strategy_name, "
                "code_sha256, environment, instrument_id, risk_json, dry_run, places_orders, "
                "manifest_sha256, state, created_at) VALUES "
                "('old','s',1,'n','h','demo','BTCUSDT-LINEAR.BYBIT','{}',0,1,'m','stopped',1)"
            )
            conn.commit()
            conn.close()
            db = Database(path)
            self.addCleanup(db.close)
            row = db.one("SELECT sizing_leverage FROM deployments WHERE id='old'")
            self.assertEqual(row["sizing_leverage"], 1.0)
            Database(path).close()  # a second open is a no-op


class TestManifestLibrary(unittest.TestCase):
    def test_limits(self) -> None:
        self.assertEqual(manifest.MAX_SIZING_LEVERAGE, 100.0)


if __name__ == "__main__":
    unittest.main()
