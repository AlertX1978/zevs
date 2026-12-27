"""
Patch 3.2 - the same strategy deployed several times with different input values and coins, all running at
once (multi engine): each deployment has its own manifest, state id, inputs and label; one coin still has
one deployment; the cap of 20 instances; flatten / resume keep inputs and label.
"""

from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path
from typing import Any

from platform_api import instruments_sync, manifest
from platform_api.deployments import default_label

from .test_instruments_sync import item
from .test_multi_deployments import BTC, ETH, RISK, SOL, MultiBase

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
XRP = "XRPUSDT-LINEAR.BYBIT"
SPECS = [
    {"name": "fast", "default": 8.0, "min": 2.0, "max": 50.0, "integer": True},
    {"name": "slow", "default": 21.0, "min": 3.0, "max": 200.0, "integer": True},
]


class ConcurrentBase(MultiBase):
    def setUp(self) -> None:
        super().setUp()
        db = self.env.app.state.platform.db
        rows = [
            instruments_sync.parse_instrument("LINEAR", item(s))
            for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT")
        ]
        db.instruments_apply("LINEAR", [r for r in rows if r], time.time())
        graph = json.loads((GOLDEN / "input_params.graph.json").read_text())
        self.inp = self.c.post(
            "/api/strategies", json={"name": "INP", "graph": graph}, headers=self.env.mh
        ).json()["id"]

    def dep(self, coin: str, **kw: Any):
        return self.c.post(
            "/api/deployments",
            json={
                "strategy_id": self.inp,
                "instrument_id": coin,
                "risk": {**RISK, "max_position_qty": 0.02},
                **kw,
            },
            headers=self.env.mh,
        )

    def ok_dep(self, coin: str, **kw: Any) -> dict[str, Any]:
        r = self.dep(coin, **kw)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["deployment"]


class TestSameStrategyTwice(ConcurrentBase):
    def test_two_deployments_of_one_version_with_their_own_inputs_and_coins(self) -> None:
        a = self.ok_dep(BTC, inputs={"fast": 5, "slow": 30})
        b = self.ok_dep(ETH, inputs={"fast": 12})
        self.assertEqual((a["strategy_id"], a["strategy_version"]), (b["strategy_id"], 1))
        # the values recorded are complete: what was sent plus the strategy's defaults for the rest
        self.assertEqual(a["inputs"], {"fast": 5, "qty": 0.01, "slow": 30, "stop": 1.5})
        self.assertEqual(b["inputs"], {"fast": 12, "qty": 0.01, "slow": 21, "stop": 1.5})
        self.assertEqual(len(self.listing()["active"]), 2)
        loaded = {
            e.manifest["instrument_id"]: e.manifest
            for e in manifest.read_deployments(self.env.config.deploy_dir)
        }
        self.assertEqual(loaded[BTC]["inputs"]["slow"], 30.0)
        self.assertEqual(loaded[ETH]["inputs"]["fast"], 12.0)
        self.assertEqual(loaded[ETH]["inputs"]["slow"], 21.0)
        # the very same module (one code hash) under two deployment ids
        self.assertEqual(
            loaded[BTC]["strategy"]["module_sha256"], loaded[ETH]["strategy"]["module_sha256"]
        )
        self.assertNotEqual(loaded[BTC]["deployment_id"], loaded[ETH]["deployment_id"])

    def test_each_deployment_has_its_own_state_key(self) -> None:
        # D7: the state is keyed by the deployment's state id; two deployments of the same strategy
        # and code never share one (a multi-coin one gets one per slot on top)
        a = self.ok_dep(BTC)
        b = self.ok_dep(ETH)
        multi = self.c.post(
            "/api/deployments",
            json={
                "strategy_id": self.inp,
                "instrument_ids": [SOL, XRP],
                "risk": {**RISK, "max_position_qty": 0.02},
                "risk_by_instrument": {SOL: {"max_position_qty": 1}, XRP: {"max_position_qty": 1}},
            },
            headers=self.env.mh,
        )
        self.assertEqual(multi.status_code, 200, multi.text)
        entries = manifest.expand_entries(manifest.read_deployments(self.env.config.deploy_dir))
        state_ids = [e.manifest["state_id"] for e in entries]
        self.assertEqual(len(entries), 4)
        self.assertEqual(len(set(state_ids)), 4, state_ids)
        self.assertIn(a["id"], state_ids)
        self.assertIn(b["id"], state_ids)

    def test_the_same_coin_is_still_refused_even_with_other_inputs(self) -> None:
        self.ok_dep(BTC, inputs={"fast": 5})
        r = self.dep(BTC, inputs={"fast": 9})
        self.assertEqual((r.status_code, r.json()["error"]), (409, "instrument_in_use"), r.text)
        # a dry run is no exception
        r = self.dep(BTC, inputs={"fast": 9}, dry_run=True)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "instrument_in_use"), r.text)
        self.assertEqual(len(self.listing()["active"]), 1)

    def test_every_deployment_validates_its_own_inputs(self) -> None:
        for bad in ({"fast": 99}, {"nope": 1}, {"fast": 1}, {"stop": 99}):
            r = self.dep(ETH, inputs=bad)
            self.assertEqual(r.status_code, 422, (bad, r.text))
            self.assertIn("bad_inputs", r.text, (bad, r.text))
        self.assertEqual(self.files(), [])
        self.ok_dep(BTC, inputs={"fast": 5})
        r = self.dep(ETH, inputs={"fast": 99})  # a good neighbour does not make a bad one pass
        self.assertEqual(r.json()["error"], "bad_inputs")
        self.assertEqual(len(self.files()), 1)

    def test_the_cap_of_20_instances_counts_all_deployments_of_the_strategy(self) -> None:
        self.ok_dep(BTC)
        self.assertEqual(len(self.listing()["active"]), 1)
        # fill the rest with plain manifests of one strategy: the 21st instance is refused
        svc = self.env.app.state.platform.deployments
        original = type(svc).active

        def fake(self_: Any) -> list[dict[str, Any]]:
            rows = original(self_)
            filler = {
                **rows[0],
                "id": "f" * 32,
                "instruments": ["ZZZ%dUSDT-LINEAR.BYBIT" % i for i in range(19)],
                "instrument_count": 19,
            }
            return [*rows, filler]

        type(svc).active = fake  # type: ignore[method-assign]
        self.addCleanup(setattr, type(svc), "active", original)
        r = self.dep(ETH, inputs={"fast": 7})
        self.assertEqual((r.status_code, r.json()["error"]), (409, "too_many_deployments"))


class TestDeploymentLabel(ConcurrentBase):
    def test_default_label_names_strategy_version_coins_and_changed_inputs(self) -> None:
        d = self.ok_dep(BTC, inputs={"fast": 5})
        self.assertEqual(d["label"], "INP v1 · BTCUSDT · fast=5")
        e = self.ok_dep(ETH)
        self.assertEqual(e["label"], "INP v1 · ETHUSDT · default inputs")
        raw = json.loads((self.env.config.deploy_dir / "active" / f"{d['id']}.json").read_text())
        self.assertEqual(raw["label"], d["label"])

    def test_a_given_label_is_kept_trimmed_and_listed(self) -> None:
        d = self.ok_dep(BTC, label="   fast   scalp  ")
        self.assertEqual(d["label"], "fast scalp")
        listed = {x["id"]: x["label"] for x in self.listing()["active"]}
        self.assertEqual(listed[d["id"]], "fast scalp")
        self.assertEqual(
            [r["action"] for r in self.c.get("/api/audit").json()["entries"]][:1], ["deploy"]
        )

    def test_two_deployments_may_share_a_label(self) -> None:
        a = self.ok_dep(BTC, label="same")
        b = self.ok_dep(ETH, label="same")
        self.assertEqual((a["label"], b["label"]), ("same", "same"))

    def test_bad_labels_are_refused(self) -> None:
        for bad in (
            "x" * (manifest.MAX_LABEL + 1),
            "a\x00b",
            "line\u0007bell",
            "a\u202eb",
            "a\u200bb",
            5,
        ):
            r = self.dep(BTC, label=bad)
            self.assertEqual(r.status_code, 422, (bad, r.text))
        self.assertEqual(self.files(), [])
        self.assertEqual(self.ok_dep(BTC, label="")["label"].split(" · ")[0], "INP v1")

    def test_flatten_and_resume_keep_the_label_and_inputs(self) -> None:
        self.env.set_mode("mainnet")
        phrase = manifest.MAINNET_PHRASE
        d = self.ok_dep(BTC, inputs={"fast": 5}, label="mine", confirm_phrase=phrase)
        r = self.c.post(
            f"/api/deployments/{d['id']}/resume",
            json={"confirm_phrase": phrase},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        resumed = r.json()["deployment"]
        self.assertEqual((resumed["label"], resumed["inputs"]), ("mine", d["inputs"]))
        r = self.c.post(
            f"/api/deployments/{resumed['id']}/stop",
            json={"flatten": True, "confirm_phrase": phrase},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        flat = r.json()["deployment"]
        self.assertEqual((flat["label"], flat["inputs"]), ("mine", d["inputs"]))

    def test_a_row_from_before_the_label_gets_one_on_the_fly(self) -> None:
        d = self.ok_dep(ETH, inputs={"slow": 40})
        db = self.env.app.state.platform.db
        db.execute("UPDATE deployments SET label=NULL WHERE id=?", (d["id"],))
        got = self.c.get(f"/api/deployments/{d['id']}").json()
        self.assertEqual(got["label"], "INP v1 · ETHUSDT · slow=40")

    def test_validate_only_previews_the_label(self) -> None:
        r = self.dep(ETH, inputs={"fast": 9}, validate_only=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["manifest_preview"]["label"], "INP v1 · ETHUSDT · fast=9")
        self.assertEqual(self.files(), [])


class TestDefaultLabel(unittest.TestCase):
    def test_shapes(self) -> None:
        self.assertEqual(default_label("S", 3, [BTC], None), "S v3 · BTCUSDT")
        self.assertEqual(
            default_label("S", 3, [BTC, ETH, SOL, XRP, "ADAUSDT-LINEAR.BYBIT"], {}),
            "S v3 · BTCUSDT, ETHUSDT, SOLUSDT +2",
        )
        self.assertEqual(
            default_label("S", 1, [BTC], {"fast": 8, "slow": 30.5}, SPECS),
            "S v1 · BTCUSDT · slow=30.5",
        )
        self.assertEqual(
            default_label("S", 1, [BTC], {"fast": 8, "slow": 21}, SPECS),
            "S v1 · BTCUSDT · default inputs",
        )
        many = {f"p{i}": float(i) for i in range(1, 8)}
        text = default_label("S", 1, [BTC], many)
        self.assertTrue(text.endswith("p1=1 p2=2 p3=3 p4=4 +3"), text)
        self.assertLessEqual(len(default_label("N" * 300, 1, [BTC], None)), manifest.MAX_LABEL)


if __name__ == "__main__":
    unittest.main()
