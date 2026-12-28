"""
Patch D2: pre-flight order-size check (module + backtest/deployment/instrument endpoints).
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

from platform_api import catalog_ops, sizing_check

from .helpers import logged_in_env

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))


def golden_graph(name: str) -> dict:
    return json.loads((GOLDEN / f"{name}.graph.json").read_text())


def spec(**kw: object) -> dict:
    base = {
        "instrument_id": "SOLUSDT-LINEAR.BYBIT",
        "size_increment": "0.1",
        "min_quantity": "0.1",
        "max_quantity": "1500.0",
        "min_notional": 5.0,
        "price_precision": 2,
        "size_precision": 1,
        "multiplier": 1.0,
    }
    return {**base, **kw}


def inputs(sizes: list[dict], max_position: float | None = None) -> dict:
    return {
        "sizes": sizes,
        "max_position": max_position,
        "instrument_id": "SOLUSDT-LINEAR.BYBIT",
        "interval": "1-MINUTE",
        "places_orders": True,
    }


def codes(warnings: list[dict]) -> list[str]:
    return [w["code"] for w in warnings]


class TestCheckSizing(unittest.TestCase):
    def test_max_position_below_lot_is_the_headline(self) -> None:
        got = sizing_check.check_sizing(
            inputs([{"mode": "fixed_qty", "value": 0.02}], 0.02), spec(), price=150.0
        )
        self.assertEqual(codes(got), ["max_position_below_lot"])
        self.assertIn("0.02", got[0]["message"])
        self.assertIn("raise Max position to at least 0.1", got[0]["suggestion"])

    def test_fixed_qty_below_min(self) -> None:
        got = sizing_check.check_sizing(inputs([{"mode": "fixed_qty", "value": 0.05}]), spec())
        self.assertEqual(codes(got), ["size_below_min"])
        self.assertIn("at least 0.1", got[0]["suggestion"])

    def test_percent_equity_too_small(self) -> None:
        got = sizing_check.check_sizing(
            inputs([{"mode": "percent_equity", "value": 1.0}]),
            spec(),
            price=150.0,
            starting_balance=100.0,
        )  # 1 USDT / 150 = 0.0067 SOL
        self.assertEqual(codes(got), ["percent_equity_too_small"])

    def test_percent_equity_ok(self) -> None:
        got = sizing_check.check_sizing(
            inputs([{"mode": "percent_equity", "value": 10.0}]),
            spec(),
            price=150.0,
            starting_balance=10000.0,
        )
        self.assertEqual(got, [])

    def test_below_min_notional(self) -> None:
        got = sizing_check.check_sizing(
            inputs([{"mode": "fixed_qty", "value": 0.1}]),
            spec(min_notional=50.0),
            price=150.0,
        )  # 0.1 * 150 = 15 < 50
        self.assertEqual(codes(got), ["below_min_notional"])

    def test_max_order_notional_option(self) -> None:
        got = sizing_check.check_sizing(
            inputs([{"mode": "fixed_qty", "value": 1.0}]),
            spec(),
            price=150.0,
            max_order_notional=10.0,
        )  # 0.97 * 10 / 150 = 0.064 < 0.1
        self.assertEqual(codes(got), ["max_order_notional_too_low"])

    def test_max_position_option_overrides_a_larger_graph_value(self) -> None:
        got = sizing_check.check_sizing(
            inputs([{"mode": "fixed_qty", "value": 1.0}], 5.0), spec(), max_position_qty=0.05
        )
        self.assertEqual(codes(got), ["max_position_below_lot"])

    def test_unaffordable_margin(self) -> None:
        got = sizing_check.check_sizing(
            inputs([{"mode": "fixed_qty", "value": 100.0}]),
            spec(),
            price=150.0,
            starting_balance=1000.0,
            leverage=1.0,
        )  # 15000 notional at 1x with 1000
        self.assertEqual(codes(got), ["margin_unaffordable"])

    def test_margin_uses_margin_init(self) -> None:
        def margin(qty: float, lev: float) -> list[str]:
            return codes(
                sizing_check.check_sizing(
                    inputs([{"mode": "fixed_qty", "value": qty}]),
                    spec(
                        instrument_id="BTCUSDT-LINEAR.BYBIT",
                        size_increment="0.001",
                        min_quantity="0.001",
                        margin_init=0.1,
                    ),
                    price=60000.0,
                    starting_balance=1000.0,
                    leverage=lev,
                )
            )

        self.assertEqual(margin(0.15, 1.0), [])
        self.assertEqual(margin(0.18, 1.0), ["margin_unaffordable"])
        self.assertEqual(margin(1.0, 10.0), [])
        self.assertEqual(margin(2.0, 10.0), ["margin_unaffordable"])

    def test_exit_chunk_cap_is_checked(self) -> None:
        got = sizing_check.check_sizing(
            inputs([{"mode": "fixed_qty", "value": 0.01}]),
            spec(size_increment="0.001", min_quantity="0.001"),
            price=60000.0,
            max_order_notional=70.0,
        )
        self.assertEqual(codes(got), ["max_order_notional_too_low"])
        self.assertIn("exit chunk", got[0]["message"])

    def test_healthy_sizes_give_no_warnings(self) -> None:
        got = sizing_check.check_sizing(
            inputs([{"mode": "fixed_qty", "value": 1.0}], 5.0),
            spec(),
            price=150.0,
            starting_balance=10000.0,
        )
        self.assertEqual(got, [])

    def test_unknown_instrument(self) -> None:
        got = sizing_check.check_sizing(inputs([{"mode": "fixed_qty", "value": 1.0}]), None)
        self.assertEqual(codes(got), ["sizing_unchecked"])
        self.assertEqual(
            got[0]["message"], "could not check sizes: instrument definition not in catalog"
        )

    def test_no_sizes_means_nothing_to_check(self) -> None:
        self.assertEqual(sizing_check.check_sizing(inputs([]), spec()), [])

    def test_percent_without_a_price_degrades_to_a_notice(self) -> None:
        got = sizing_check.check_sizing(
            inputs([{"mode": "percent_equity", "value": 5.0}]), spec(), starting_balance=1000.0
        )
        self.assertEqual(codes(got), ["price_unknown"])

    def test_sizing_inputs_from_a_golden_graph(self) -> None:
        got = sizing_check.sizing_inputs(golden_graph("sol_min_lot"))
        assert got is not None
        self.assertEqual(got["sizes"], [{"mode": "fixed_qty", "value": 0.02}])
        self.assertEqual(got["max_position"], 0.02)
        self.assertEqual(got["instrument_id"], "SOLUSDT-LINEAR.BYBIT")
        self.assertIsNone(sizing_check.sizing_inputs({"nodes": "bad"}))


class TestSizingEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        from platform_worker import fixtures

        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.sol_sid = self.c.post(
            "/api/strategies",
            json={"name": "SOL", "graph": golden_graph("sol_min_lot")},
            headers=self.env.mh,
        ).json()["id"]
        self.ema_sid = self.c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        ).json()["id"]
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        btc = fixtures.make_instrument()
        sol = fixtures.make_instrument("SOLUSDT", size_increment="0.1", max_quantity="1500.0")
        cat.write_instruments([btc, sol])
        cat.write_bars(fixtures.make_bars(btc, 50))
        cat.write_bars(fixtures.make_bars(sol, 50))

    def app_db(self):  # noqa: ANN201
        return self.env.app.state.platform.db

    def body(self, sid: str, **kw: object) -> dict:
        return {
            "source": "strategy",
            "strategy_id": sid,
            "start": "2025-10-01T00:00:00Z",
            "end": "2025-12-01T00:00:00Z",
            **kw,
        }

    def test_preflight_warns_and_writes_nothing(self) -> None:
        r = self.c.post(
            "/api/backtests/preflight", json=self.body(self.sol_sid), headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(codes(r.json()["warnings"]), ["max_position_below_lot"])
        self.assertEqual(self.c.get("/api/backtests").json()["backtests"], [])

    def test_preflight_clean_strategy(self) -> None:
        r = self.c.post(
            "/api/backtests/preflight", json=self.body(self.ema_sid), headers=self.env.mh
        )
        self.assertEqual(r.json()["warnings"], [])

    def test_preflight_requires_csrf_and_login(self) -> None:
        r = self.c.post(
            "/api/backtests/preflight",
            json=self.body(self.sol_sid),
            headers={"Origin": "http://localhost"},
        )
        self.assertEqual(r.status_code, 403)
        self.c.cookies.clear()
        r = self.c.post(
            "/api/backtests/preflight", json=self.body(self.sol_sid), headers=self.env.mh
        )
        self.assertEqual(r.status_code, 401)

    def test_preflight_unknown_instrument_is_a_warning_not_an_error(self) -> None:
        r = self.c.post(
            "/api/backtests/preflight",
            json=self.body(self.ema_sid, instrument_id="ETHUSDT-LINEAR.BYBIT"),
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(codes(r.json()["warnings"]), ["sizing_unchecked"])

    def test_create_backtest_is_not_blocked_and_carries_warnings(self) -> None:
        r = self.c.post("/api/backtests", json=self.body(self.sol_sid), headers=self.env.mh)
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(r.json()["state"], "queued")
        # (the catalog holds only a few candles of the period, which the answer says too)
        self.assertEqual(codes(r.json()["warnings"]), ["max_position_below_lot", "candle_holes"])
        clean = self.c.post("/api/backtests", json=self.body(self.ema_sid), headers=self.env.mh)
        self.assertEqual(codes(clean.json()["warnings"]), ["candle_holes"])
        # the stored job does not carry the transient warnings
        got = self.c.get(f"/api/backtests/{r.json()['id']}").json()
        self.assertNotIn("warnings", got)

    def test_instrument_endpoint(self) -> None:
        r = self.c.get("/api/data/instruments/SOLUSDT-LINEAR.BYBIT")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["size_increment"], "0.1")
        self.assertEqual(body["min_quantity"], "0.1")
        self.assertIn("min_notional", body)
        self.assertIn("price_precision", body)
        self.assertEqual(self.c.get("/api/data/instruments/XRPUSDT-LINEAR.BYBIT").status_code, 404)
        self.assertEqual(self.c.get("/api/data/instruments/not-an-id").status_code, 422)
        self.c.cookies.clear()
        self.assertEqual(self.c.get("/api/data/instruments/SOLUSDT-LINEAR.BYBIT").status_code, 401)

    def test_deployment_sizing_endpoint_has_no_gates_and_no_audit(self) -> None:
        before = len(self.c.get("/api/audit").json()["entries"])
        body = {
            "strategy_id": self.sol_sid,
            "instrument_id": "SOLUSDT-LINEAR.BYBIT",
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
        }
        r = self.c.post("/api/deployments/sizing", json=body, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("max_position_below_lot", codes(r.json()["sizing_warnings"]))
        self.assertEqual(len(self.c.get("/api/audit").json()["entries"]), before)
        no_csrf = self.c.post(
            "/api/deployments/sizing", json=body, headers={"Origin": "http://localhost"}
        )
        self.assertEqual(no_csrf.status_code, 403)

    def test_hash_mismatch_of_a_deployed_version_offers_a_new_version(self) -> None:
        self.env.publish_node_status()
        self.env.set_mode("demo")
        dep = {
            "strategy_id": self.ema_sid,
            "environment": "demo",
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            "dry_run": True,
        }
        self.assertEqual(
            self.c.post("/api/deployments", json=dep, headers=self.env.mh).status_code, 200
        )
        db = self.app_db()
        # pretend v1 was compiled by an older compiler
        db.execute(
            "UPDATE strategy_versions SET code_sha256=?, compiler_version=4 WHERE strategy_id=? AND version=1",
            ("0" * 64, self.ema_sid),
        )
        r = self.c.post("/api/deployments", json=dep, headers=self.env.mh)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "hash_mismatch"))
        self.assertEqual(r.json()["stored_compiler_version"], 4)
        self.assertEqual(r.json()["remedy"], "new_version")
        self.assertTrue(r.json()["deployed_before"])
        # plain recompile refuses to touch a deployed version
        plain = self.c.post(
            f"/api/strategies/{self.ema_sid}/compile", json={"version": 1}, headers=self.env.mh
        )
        self.assertFalse(plain.json()["persisted"])
        # explicit recompile as a new version
        r = self.c.post(
            f"/api/strategies/{self.ema_sid}/compile",
            json={"version": 1, "as_new_version": True},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["created"])
        self.assertEqual(r.json()["version"], 2)
        old = db.get_version(self.ema_sid, 1)
        self.assertEqual(old["code_sha256"], "0" * 64)  # deployed row untouched
        actions = [e["action"] for e in self.c.get("/api/audit").json()["entries"]]
        self.assertIn("strategy_recompile", actions)
        # idempotent
        again = self.c.post(
            f"/api/strategies/{self.ema_sid}/compile",
            json={"version": 1, "as_new_version": True},
            headers=self.env.mh,
        )
        self.assertFalse(again.json()["created"])
        self.assertEqual(again.json()["version"], 2)
        # never chained into a deploy: only an explicit request deploys v2
        self.assertEqual(self.c.get("/api/deployments").json()["current"]["strategy_version"], 1)
        dep["version"] = 2
        self.assertEqual(
            self.c.post("/api/deployments", json=dep, headers=self.env.mh).status_code, 200
        )

    def test_deploy_validate_has_sizing_warnings(self) -> None:
        self.env.publish_node_status()
        self.env.set_mode("demo")
        body = {
            "strategy_id": self.sol_sid,
            "environment": "demo",
            "instrument_id": "SOLUSDT-LINEAR.BYBIT",
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            "validate_only": True,
            "dry_run": True,
        }
        r = self.c.post("/api/deployments", json=body, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["validated"])
        self.assertIn("max_position_below_lot", codes(r.json()["sizing_warnings"]))
        # a real (non validate-only) deploy response is unchanged
        body.pop("validate_only")
        r = self.c.post("/api/deployments", json=body, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("sizing_warnings", r.json())


if __name__ == "__main__":
    unittest.main()
