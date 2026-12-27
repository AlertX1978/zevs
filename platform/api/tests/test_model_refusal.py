"""
This version forecasts with the base Kronos model only: a graph that names another model is refused when it
is saved, imported, backtested or deployed. `base` (and no model at all) work as before.
"""

from __future__ import annotations

import copy
import json
import unittest

from platform_api.compiler import compile_graph, kronos

from .test_kronos_api import Base, golden_graph

OTHER = "another-model"


def with_model(value: object) -> dict:
    graph = copy.deepcopy(golden_graph("kronos_basic"))
    node = next(n for n in graph["nodes"] if n["type"] == kronos.NODE_TYPE)
    node["params"]["model"] = value
    return graph


class TestModelRefusal(Base):
    def assert_refused(self, response) -> None:  # noqa: ANN001
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn(kronos.MODEL_REFUSED_CODE, response.text)
        self.assertIn("base Kronos model only", response.text)

    def names(self) -> list[str]:
        return sorted(s["name"] for s in self.c.get("/api/strategies").json()["strategies"])

    def store_directly(self, sid: str) -> None:
        """A version that got into the database some other way than through the API."""
        db = self.env.app.state.platform.db
        graph = with_model(OTHER)
        db.add_version(sid, graph, compile_graph(graph).to_json(), None)

    def test_base_compiles_to_the_same_code_as_no_model(self) -> None:
        plain = compile_graph(golden_graph("kronos_basic"))
        base = compile_graph(with_model("base"))
        self.assertTrue(plain.ok and base.ok)
        self.assertEqual(base.code_sha256, plain.code_sha256)
        self.assertEqual(base.graph_sha256, plain.graph_sha256)

    def test_the_compiler_says_it_plainly(self) -> None:
        for value in (OTHER, 7, ["base"]):
            result = compile_graph(with_model(value))
            self.assertFalse(result.ok)
            self.assertIn(kronos.MODEL_REFUSED_CODE, [i.code for i in result.issues])

    def test_save(self) -> None:
        before = self.names()
        body = {"name": "Other model", "graph": with_model(OTHER)}
        self.assert_refused(self.c.post("/api/strategies", json=body, headers=self.env.mh))
        self.assertEqual(self.names(), before)
        url = f"/api/strategies/{self.basic}"
        version = self.c.get(url).json()["current_version"]
        body = {"name": "Renamed", "graph": with_model(OTHER)}
        self.assert_refused(self.c.put(url, json=body, headers=self.env.mh))
        after = self.c.get(url).json()
        self.assertEqual((after["current_version"], after["name"]), (version, "Kronos basic"))
        ok = self.c.put(url, json={"graph": with_model("base")}, headers=self.env.mh)
        self.assertEqual(ok.status_code, 200, ok.text)

    def test_import(self) -> None:
        exported = self.c.get(f"/api/strategies/{self.basic}/versions/1/export")
        self.assertEqual(exported.status_code, 200, exported.text)
        doc = exported.json()
        doc["graph"] = with_model(OTHER)
        before = self.names()
        self.assert_refused(
            self.c.post("/api/strategies/import", content=json.dumps(doc), headers=self.env.mh)
        )
        self.assertEqual(self.names(), before)

    def test_backtest(self) -> None:
        self.store_directly(self.basic)
        self.assert_refused(self.preflight(self.basic))
        self.assert_refused(self.submit(self.basic))
        self.assertEqual(self.c.get("/api/backtests").json()["backtests"], [])

    def test_deploy(self) -> None:
        self.store_directly(self.basic)
        self.env.publish_node_status()
        self.env.set_mode("demo")
        body = {
            "strategy_id": self.basic,
            "environment": "demo",
            "dry_run": True,
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
        }
        for validate_only in (True, False):
            self.assert_refused(
                self.c.post(
                    "/api/deployments",
                    json={**body, "validate_only": validate_only},
                    headers=self.env.mh,
                )
            )


if __name__ == "__main__":
    unittest.main()
