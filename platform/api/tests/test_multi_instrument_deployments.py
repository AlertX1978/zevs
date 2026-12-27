"""
Patch 3.1 - one deployment of one strategy on N instruments (multi engine): the request, the
all-or-nothing validation (registry, free coins, mode and product), the conflict alert listing every
coin and its holder, the single-engine refusal, the per-instance status, stop / flatten / resume of the
whole deployment, the cap of 20 instances and the migration of old rows.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from platform_api import instruments_sync, manifest, sizing_check
from platform_api.db import Database
from platform_api.main import deployment_state_of

from .test_instruments_sync import item
from .test_multi_deployments import BTC, ETH, RISK, SOL, MultiBase

XRP = "XRPUSDT-LINEAR.BYBIT"
DOGE = "DOGEUSDT-LINEAR.BYBIT"
ADA = "ADAUSDT-LINEAR.BYBIT"  # never put in the registry
CAPS = {BTC: 0.02, ETH: 0.5, DOGE: 5000.0}
SLOT_A = "AKSDUSDT-LINEAR.BYBIT"  # same 5-character slot as SLOT_B
SLOT_B = "ALSDUSDT-LINEAR.BYBIT"
USDC = "BTCPERP-LINEAR.BYBIT"  # linear but USDC-margined: not allowed in the USDT paper account


class MultiInstrumentBase(MultiBase):
    def setUp(self) -> None:
        super().setUp()
        self.db = self.env.app.state.platform.db
        rows = [
            instruments_sync.parse_instrument("LINEAR", item(s))
            for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT")
        ]
        rows.append(instruments_sync.parse_instrument("LINEAR", item("BTCPERP", quote="USDC")))
        rows.append(instruments_sync.parse_instrument("LINEAR", item("LTCUSDT", status="Closed")))
        self.db.instruments_apply("LINEAR", [r for r in rows if r], time.time())

    def deploy_many(self, coins: list[str], **kw: Any):
        body: dict[str, Any] = {
            "strategy_id": self.ema,
            "instrument_ids": coins,
            "risk": RISK,
            # a position cap is in the coin's own units: one per coin
            "risk_by_instrument": {c: {"max_position_qty": CAPS.get(c, 1.0)} for c in coins},
            **kw,
        }
        return self.c.post("/api/deployments", json=body, headers=self.env.mh)

    def ok_many(self, coins: list[str], **kw: Any) -> dict[str, Any]:
        r = self.deploy_many(coins, **kw)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["deployment"]


class TestMultiInstrumentDeploy(MultiInstrumentBase):
    def test_one_deployment_one_file_n_instances(self) -> None:
        dep = self.ok_many([BTC, ETH, SOL])
        self.assertEqual(self.files(), [f"{dep['id']}.json"])
        self.assertEqual(dep["instruments"], [BTC, ETH, SOL])
        self.assertEqual(dep["instrument_count"], 3)
        self.assertEqual(dep["instrument_id"], BTC)  # the first is the top-level instrument
        self.assertEqual(
            [i["nautilus_strategy_id"] for i in dep["instances"]],
            [f"GraphStrategy-{manifest.slot_for(c)}" for c in (BTC, ETH, SOL)],
        )
        loaded = manifest.read_deployments(self.env.config.deploy_dir)
        self.assertEqual([e.manifest["instrument_id"] for e in loaded], [BTC, ETH, SOL])
        self.assertEqual(len({e.manifest["state_id"] for e in loaded}), 3)  # D7: no collision
        raw = json.loads(next(self.env.config.deploy_dir.glob("active/*.json")).read_text())
        self.assertEqual(
            [i["bar_type"] for i in raw["instruments"]],
            [f"{c}-1-MINUTE-LAST-EXTERNAL" for c in (BTC, ETH, SOL)],
        )
        audit = [e for e in self.c.get("/api/audit").json()["entries"] if e["action"] == "deploy"]
        self.assertIn(ETH, json.dumps(audit))

    def test_a_single_coin_list_is_a_plain_single_instrument_deployment(self) -> None:
        dep = self.ok_many([ETH])
        raw = json.loads(next(self.env.config.deploy_dir.glob("active/*.json")).read_text())
        self.assertNotIn("instruments", raw)  # old shape: nothing new for the node
        self.assertEqual((dep["instruments"], dep["instrument_count"]), ([ETH], 1))

    def test_every_coin_blocks_its_own_slot_for_other_deployments(self) -> None:
        self.ok_many([BTC, ETH])
        for coin in (BTC, ETH):
            r = self.deploy(coin)
            self.assertEqual((r.status_code, r.json()["error"]), (409, "instrument_in_use"), coin)
        self.assertEqual(self.deploy(SOL).status_code, 200)

    def test_stop_removes_the_file_and_frees_every_coin(self) -> None:
        dep = self.ok_many([BTC, ETH])
        r = self.c.post(f"/api/deployments/{dep['id']}/stop", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.deploy_many([BTC, ETH]).status_code, 200)

    def test_flatten_redeploys_all_instances_flatten_only(self) -> None:
        dep = self.ok_many([BTC, ETH])
        r = self.c.post(
            f"/api/deployments/{dep['id']}/stop", json={"flatten": True}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)
        new = r.json()["deployment"]
        self.assertEqual(new["instruments"], [BTC, ETH])
        self.assertTrue(new["flatten_only"])
        self.assertEqual(self.files(), [f"{new['id']}.json"])
        loaded = manifest.read_deployments(self.env.config.deploy_dir)
        self.assertEqual({e.manifest["instrument_id"] for e in loaded}, {BTC, ETH})
        # the node-side `replaces` points every new instance at the old deployment's instance
        self.assertEqual({e.manifest["replaces"].split(":")[0] for e in loaded}, {dep["id"]})
        self.assertEqual(self.c.get(f"/api/deployments/{dep['id']}").json()["state"], "superseded")

    def test_resume_keeps_all_instances_and_the_state_id(self) -> None:
        self.env.set_mode("mainnet")
        phrase = manifest.MAINNET_PHRASE
        dep = self.ok_many([BTC, ETH], confirm_phrase=phrase)
        r = self.c.post(
            f"/api/deployments/{dep['id']}/resume",
            json={"confirm_phrase": phrase},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        new = r.json()["deployment"]
        self.assertEqual(new["instruments"], [BTC, ETH])
        loaded = manifest.read_deployments(self.env.config.deploy_dir)
        self.assertEqual(
            {e.manifest["state_id"] for e in loaded},
            {f"{dep['id']}-{manifest.slot_for(c)}" for c in (BTC, ETH)},
        )
        self.assertFalse(any(e.manifest["mainnet_confirmed"] for e in loaded))  # Patch D63

    def test_mainnet_needs_no_typed_phrase_for_all_instances(self) -> None:
        self.env.set_mode("mainnet")
        r = self.deploy_many([BTC, ETH])  # Patch D63: no phrase, all instances in one request
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(r.json()["deployment"]["instruments"], [BTC, ETH])

    def test_validate_only_previews_the_instruments_and_writes_nothing(self) -> None:
        r = self.deploy_many([BTC, ETH], validate_only=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            [i["instrument_id"] for i in r.json()["manifest_preview"]["instruments"]], [BTC, ETH]
        )
        self.assertEqual(self.files(), [])


class TestAllOrNothingValidation(MultiInstrumentBase):
    def assertNothingWritten(self) -> None:
        self.assertEqual(self.files(), [])
        self.assertEqual(self.listing()["active"], [])

    def test_a_coin_missing_from_the_registry_refuses_the_request_naming_it(self) -> None:
        r = self.deploy_many([BTC, ADA, ETH])
        body = r.json()
        self.assertEqual((r.status_code, body["error"]), (422, "instrument_not_in_registry"))
        self.assertIn(ADA, body["message"])
        self.assertEqual([p["instrument_id"] for p in body["problems"]], [ADA])
        self.assertNothingWritten()

    def test_every_offending_coin_is_listed_together(self) -> None:
        r = self.deploy_many([ADA, BTC, "LTCUSDT-LINEAR.BYBIT"])
        problems = r.json()["problems"]
        self.assertEqual(
            sorted(p["instrument_id"] for p in problems), sorted([ADA, "LTCUSDT-LINEAR.BYBIT"])
        )
        self.assertNothingWritten()

    def test_a_malformed_coin_is_refused(self) -> None:
        r = self.deploy_many([BTC, "btc-usdt"])
        self.assertEqual((r.status_code, r.json()["error"]), (422, "bad_market"))
        self.assertNothingWritten()

    def test_duplicates_are_refused(self) -> None:
        r = self.deploy_many([BTC, ETH, BTC])
        self.assertEqual((r.status_code, r.json()["error"]), (422, "duplicate_instrument"))
        self.assertEqual(r.json()["duplicates"], [BTC])
        self.assertNothingWritten()

    def test_more_than_twenty_coins_are_refused(self) -> None:
        r = self.deploy_many([f"A{i:02d}USDT-LINEAR.BYBIT" for i in range(21)])
        self.assertEqual(r.status_code, 422)
        self.assertNothingWritten()

    def test_the_paper_account_refuses_a_non_usdt_coin_among_the_others(self) -> None:
        r = self.deploy_many([BTC, USDC])
        self.assertEqual((r.status_code, r.json()["error"]), (422, "paper_currency"))
        self.assertIn(USDC, r.json()["message"])
        self.assertNothingWritten()

    def test_order_placing_needs_linear_products(self) -> None:
        spot = instruments_sync.parse_instrument("SPOT", item("ETHUSDT", spot=True))
        self.db.instruments_apply("SPOT", [spot], time.time())
        r = self.deploy_many([BTC, "ETHUSDT-SPOT.BYBIT"])
        self.assertEqual((r.status_code, r.json()["error"]), (422, "product_not_supported"))
        self.assertNothingWritten()
        # a strategy that places no orders may watch a spot coin
        r = self.deploy_many([BTC, "ETHUSDT-SPOT.BYBIT"], strategy_id=self.log, risk={})
        self.assertEqual(r.status_code, 200, r.text)

    def test_instrument_id_must_be_one_of_the_list(self) -> None:
        r = self.deploy_many([BTC, ETH], instrument_id=SOL)
        self.assertEqual(r.status_code, 422)
        self.assertNothingWritten()

    def test_a_single_coin_request_is_not_checked_against_the_registry(self) -> None:
        self.assertEqual(self.deploy(ADA).status_code, 200)  # unchanged: the node decides


class TestConflictAlert(MultiInstrumentBase):
    def test_a_conflict_on_any_coin_refuses_all_and_lists_every_coin_with_its_holder(self) -> None:
        a = self.ok(ETH)
        b = self.ok_many([SOL, XRP])
        r = self.deploy_many([BTC, ETH, XRP, DOGE])
        body = r.json()
        self.assertEqual((r.status_code, body["error"]), (409, "instrument_in_use"))
        self.assertEqual(
            {c["instrument_id"]: c["holder"]["id"] for c in body["conflicts"]},
            {ETH: a["id"], XRP: b["id"]},
        )
        self.assertIn(ETH, body["message"])
        self.assertIn(XRP, body["message"])
        self.assertIn(a["id"][:8], body["message"])
        self.assertIn(b["id"][:8], body["message"])
        self.assertIn("Nothing was deployed", body["message"])
        self.assertEqual(len(self.files()), 2)  # the free coins (BTC, DOGE) were not deployed
        self.assertEqual(len(self.listing()["active"]), 2)
        # the free coins can still be deployed by themselves
        self.assertEqual(self.deploy_many([BTC, DOGE]).status_code, 200)

    def test_the_conflict_is_reported_by_validate_only_and_audited(self) -> None:
        self.ok(BTC)
        r = self.deploy_many([ETH, BTC], validate_only=True)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "instrument_in_use"))
        rejected = [
            e
            for e in self.c.get("/api/audit").json()["entries"]
            if e["action"] == "deploy_rejected"
        ]
        self.assertEqual(len(rejected), 1)

    def test_the_cap_counts_instances_across_deployments(self) -> None:
        old = manifest.MAX_ACTIVE_DEPLOYMENTS
        manifest.MAX_ACTIVE_DEPLOYMENTS = 4
        self.addCleanup(setattr, manifest, "MAX_ACTIVE_DEPLOYMENTS", old)
        self.ok_many([BTC, ETH, SOL])
        r = self.deploy_many([XRP, DOGE])
        self.assertEqual((r.status_code, r.json()["error"]), (409, "too_many_deployments"))
        self.assertEqual(self.deploy(XRP).status_code, 200)  # the fourth instance still fits


class TestSingleEngineRefusal(MultiInstrumentBase):
    engine = "single"

    def test_a_multi_coin_deploy_is_refused_with_a_clear_code(self) -> None:
        r = self.deploy_many([BTC, ETH])
        body = r.json()
        self.assertEqual(
            (r.status_code, body["error"]), (409, "multi_instrument_needs_multi_engine")
        )
        self.assertIn("DEPLOYMENT_ENGINE=multi", body["message"])
        self.assertFalse((self.env.config.deploy_dir / "active.json").exists())
        self.assertEqual(self.listing()["active"], [])

    def test_single_mode_is_unchanged_for_one_coin(self) -> None:
        self.assertEqual(self.deploy_many([ETH]).status_code, 200)
        self.assertEqual(self.deploy(BTC).status_code, 200)  # supersedes, as before
        self.assertEqual(self.listing()["active"][0]["instances"][0]["instrument_id"], BTC)


class TestPerInstanceStatus(MultiInstrumentBase):
    def report(self, dep: dict[str, Any], states: dict[str, tuple[str, str | None]]) -> None:
        records = []
        for coin, (state, error) in states.items():
            slot = manifest.slot_for(coin)
            records.append(
                {
                    "id": f"{dep['id']}:{slot}",
                    "deployment_id": dep["id"],
                    "instance": True,
                    "state": state,
                    "error": error,
                    "instrument_id": coin,
                    "risk_cap": "code-only",
                }
            )
        self.env.publish_node_status(key_pairs=self.keys, deployments=records)

    def only(self) -> dict[str, Any]:
        (row,) = self.listing()["active"]
        return row

    def test_running_when_every_instance_is_loaded(self) -> None:
        dep = self.ok_many([BTC, ETH])
        self.report(dep, {BTC: ("loaded", None), ETH: ("loaded", None)})
        row = self.only()
        self.assertEqual((row["deployment_state"], row["node_state"]), ("running", "loaded"))
        self.assertEqual([i["state"] for i in row["instances"]], ["loaded", "loaded"])
        self.assertEqual({i["risk_cap"] for i in row["instances"]}, {"code-only"})
        self.assertIsNone(row["node_error"])

    def test_degraded_when_one_instance_failed_and_the_reason_is_per_instance(self) -> None:
        dep = self.ok_many([BTC, ETH, SOL])
        self.report(
            dep,
            {
                BTC: ("loaded", None),
                ETH: ("error", "strategy failed to start: claim refused"),
                SOL: ("loaded", None),
            },
        )
        row = self.only()
        self.assertEqual((row["deployment_state"], row["node_state"]), ("degraded", "degraded"))
        by_coin = {i["instrument_id"]: i for i in row["instances"]}
        self.assertEqual(by_coin[ETH]["state"], "error")
        self.assertIn("claim refused", by_coin[ETH]["error"])
        self.assertIsNone(by_coin[BTC]["error"])
        self.assertIn(ETH, row["node_error"])

    def test_paused_and_loading_and_error_and_unreported(self) -> None:
        dep = self.ok_many([BTC, ETH])
        self.report(dep, {BTC: ("paused_restart", "x"), ETH: ("paused_restart", "x")})
        row = self.only()
        self.assertEqual(row["deployment_state"], "paused_restart")
        self.assertTrue(row["paused_restart"])
        self.report(dep, {BTC: ("loading", None), ETH: ("loaded", None)})
        self.assertEqual(self.only()["deployment_state"], "degraded")
        self.report(dep, {BTC: ("error", "a"), ETH: ("error", "b")})
        self.assertEqual(self.only()["deployment_state"], "error")
        self.env.publish_node_status(key_pairs=self.keys, deployments=[])
        row = self.only()
        self.assertIsNone(row["deployment_state"])
        self.assertEqual([i["state"] for i in row["instances"]], [None, None])

    def test_a_single_instrument_deployment_still_reports_by_its_own_id(self) -> None:
        dep = self.ok(BTC)
        self.env.publish_node_status(
            key_pairs=self.keys, deployments=[{"id": dep["id"], "state": "loaded"}]
        )
        row = self.only()
        self.assertEqual(
            (row["node_state"], row["deployment_state"], len(row["instances"])),
            ("loaded", "running", 1),
        )

    def test_deployment_state_of(self) -> None:
        self.assertEqual(deployment_state_of(["loaded", "loaded"]), "running")
        self.assertEqual(deployment_state_of(["loaded", None]), "degraded")
        self.assertEqual(deployment_state_of(["loading", "loading"]), "loading")
        self.assertEqual(deployment_state_of(["needs_restart", "needs_restart"]), "needs_restart")
        self.assertIsNone(deployment_state_of([None, None]))


class TestOldRows(MultiInstrumentBase):
    def test_a_row_without_instruments_is_a_one_coin_deployment(self) -> None:
        dep = self.ok(BTC)
        self.db.execute("UPDATE deployments SET instruments_json=NULL WHERE id=?", (dep["id"],))
        row = self.c.get(f"/api/deployments/{dep['id']}").json()
        self.assertEqual((row["instruments"], row["instrument_count"]), ([BTC], 1))
        self.assertEqual(self.listing()["active"][0]["instances"][0]["instrument_id"], BTC)

    def test_a_database_from_before_3_1_gains_the_column_and_keeps_its_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "platform.db"
            first = Database(path)
            first.execute(
                "INSERT INTO deployments (id, strategy_id, strategy_version, strategy_name, "
                "code_sha256, environment, instrument_id, risk_json, state, created_at) "
                "VALUES ('old-1', 's', 1, 'old', 'x', 'demo', ?, '{}', 'active', 1.0)",
                (BTC,),
            )
            first.close()
            raw = sqlite3.connect(str(path))
            raw.execute("ALTER TABLE deployments DROP COLUMN instruments_json")
            raw.commit()
            raw.close()
            second = Database(path)  # opening re-runs the migration
            row = second.one("SELECT * FROM deployments WHERE id='old-1'")
            self.assertIsNone(row["instruments_json"])
            second.close()
            Database(path).close()  # and it is idempotent

    def test_old_single_manifest_files_are_read_unchanged(self) -> None:
        dep = self.ok(BTC)
        entries = manifest.read_deployments(self.env.config.deploy_dir)
        self.assertEqual([e.deployment_id for e in entries], [dep["id"]])
        self.assertNotIn("instruments", entries[0].manifest)


class TestPositionCapsPerCoin(MultiInstrumentBase):
    def loaded(self) -> dict[str, Any]:
        return {
            e.manifest["instrument_id"]: e.manifest
            for e in manifest.read_deployments(self.env.config.deploy_dir)
        }

    def test_every_instance_gets_its_own_cap_and_the_row_keeps_them(self) -> None:
        dep = self.ok_many([BTC, DOGE, ETH])
        self.assertEqual(
            dep["risk_by_instrument"],
            {
                BTC: {"max_position_qty": 0.02},
                DOGE: {"max_position_qty": 5000.0},
                ETH: {"max_position_qty": 0.5},
            },
        )
        loaded = self.loaded()
        self.assertEqual(loaded[BTC]["risk"]["max_position_qty"], 0.02)
        self.assertEqual(loaded[DOGE]["risk"]["max_position_qty"], 5000.0)
        self.assertEqual(loaded[DOGE]["risk"]["max_order_notional"], RISK["max_order_notional"])
        raw = json.loads(next(self.env.config.deploy_dir.glob("active/*.json")).read_text())
        self.assertEqual(raw["risk"]["max_position_qty"], 0.02)  # the first coin's, for old readers

    def test_a_missing_cap_refuses_the_request_and_names_every_coin_without_one(self) -> None:
        r = self.deploy_many([BTC, DOGE, ETH], risk_by_instrument={BTC: {"max_position_qty": 0.02}})
        self.assertEqual((r.status_code, r.json()["error"]), (422, "position_cap_required"))
        self.assertEqual(r.json()["missing"], [DOGE, ETH])
        self.assertIn(DOGE, r.json()["message"])
        self.assertEqual(self.files(), [])
        # the shared risk.max_position_qty does not stand in for it
        r = self.deploy_many([BTC, DOGE], risk_by_instrument={})
        self.assertEqual(r.json()["error"], "position_cap_required")

    def test_dry_runs_need_them_too_but_a_log_only_strategy_does_not(self) -> None:
        r = self.deploy_many([BTC, ETH], dry_run=True, risk_by_instrument={})
        self.assertEqual(r.status_code, 422)
        r = self.deploy_many([BTC, ETH], strategy_id=self.log, risk={}, risk_by_instrument={})
        self.assertEqual(r.status_code, 200, r.text)

    def test_bad_caps_are_refused(self) -> None:
        r = self.deploy_many([BTC, ETH], risk_by_instrument={BTC: {"max_position_qty": 0}})
        self.assertEqual(r.status_code, 422)
        caps = {c: {"max_position_qty": 1} for c in (BTC, ETH, SOL)}
        r = self.deploy_many([BTC, ETH], risk_by_instrument=caps)
        self.assertEqual((r.status_code, r.json()["error"]), (422, "validation_error"))
        self.assertEqual(self.files(), [])

    def test_flatten_and_resume_carry_the_caps(self) -> None:
        dep = self.ok_many([BTC, DOGE])
        r = self.c.post(
            f"/api/deployments/{dep['id']}/stop", json={"flatten": True}, headers=self.env.mh
        )
        self.assertEqual(r.status_code, 200, r.text)
        new = r.json()["deployment"]
        self.assertEqual(new["risk_by_instrument"], dep["risk_by_instrument"])
        loaded = self.loaded()
        self.assertEqual(loaded[DOGE]["risk"]["max_position_qty"], 5000.0)
        self.assertEqual(loaded[BTC]["risk"]["max_position_qty"], 0.02)
        r = self.c.post(f"/api/deployments/{new['id']}/resume", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["deployment"]["risk_by_instrument"], dep["risk_by_instrument"])

    def test_an_old_row_in_the_first_list_form_still_reads(self) -> None:
        dep = self.ok_many([BTC, ETH])
        self.db.execute(
            "UPDATE deployments SET instruments_json=? WHERE id=?",
            (json.dumps([BTC, ETH]), dep["id"]),
        )
        row = self.c.get(f"/api/deployments/{dep['id']}").json()
        self.assertEqual((row["instruments"], row["risk_by_instrument"]), ([BTC, ETH], {}))


class TestSlotCollisions(MultiInstrumentBase):
    def test_the_fixture_coins_really_share_a_slot(self) -> None:
        self.assertEqual(manifest.slot_for(SLOT_A), manifest.slot_for(SLOT_B))

    def test_two_requested_coins_with_one_slot_are_refused_naming_both(self) -> None:
        r = self.deploy_many([BTC, SLOT_A, SLOT_B])
        body = r.json()
        self.assertEqual((r.status_code, body["error"]), (409, "slot_collision"))
        self.assertIn(SLOT_A, body["message"])
        self.assertIn(SLOT_B, body["message"])
        self.assertNotIn("already used", body["message"])
        self.assertEqual(self.files(), [])

    def test_a_coin_whose_slot_an_active_deployment_uses_is_refused_naming_both(self) -> None:
        held = self.ok(SLOT_A)
        r = self.deploy(SLOT_B)
        body = r.json()
        self.assertEqual((r.status_code, body["error"]), (409, "slot_collision"))
        self.assertIn(SLOT_A, body["message"])
        self.assertIn(SLOT_B, body["message"])
        self.assertIn(held["id"][:8], body["message"])
        self.assertEqual(len(self.files()), 1)


class TestExposure(MultiInstrumentBase):
    @staticmethod
    def rows(mode: str, notional: float | None, pct: float | None = None) -> dict[str, Any]:
        row = {"mode": mode, "effective_percent": pct, "notional": notional, "capped_by": None}
        return {"sizes": [row]}

    def test_percent_sizes_total_n_times_the_per_order_percent(self) -> None:
        per_coin = {
            c: self.rows("percent_equity", n, 20.0) for c, n in ((BTC, 1500.0), (ETH, 900.0))
        }
        exposure = sizing_check.exposure_summary(per_coin, 500.0)
        self.assertEqual(
            (exposure["instances"], exposure["per_instance_percent"], exposure["total_percent"]),
            (2, 20.0, 40.0),
        )
        self.assertEqual(exposure["total_max_order_notional"], 1000.0)
        self.assertFalse(exposure["has_fixed_qty"])

    def test_fixed_quantity_notional_is_summed_per_coin_never_extrapolated(self) -> None:
        per_coin = {
            BTC: self.rows("fixed_qty", 1200.0),
            DOGE: self.rows("fixed_qty", 30.0),
            ETH: self.rows("fixed_qty", 800.0),
        }
        exposure = sizing_check.exposure_summary(per_coin, None)
        self.assertEqual(exposure["total_notional"], 2030.0)  # not 3 x 1200
        self.assertEqual(
            [(p["instrument_id"], p["notional"]) for p in exposure["per_instrument"]],
            [(BTC, 1200.0), (DOGE, 30.0), (ETH, 800.0)],
        )
        self.assertTrue(exposure["has_fixed_qty"])
        self.assertIsNone(exposure["total_percent"])

    def test_one_unknown_price_makes_the_total_unknown(self) -> None:
        per_coin = {BTC: self.rows("fixed_qty", 1200.0), DOGE: self.rows("fixed_qty", None)}
        exposure = sizing_check.exposure_summary(per_coin, None)
        self.assertIsNone(exposure["total_notional"])
        self.assertIsNone(exposure["per_instrument"][1]["notional"])
        self.assertEqual(exposure["per_instance_notional"], 1200.0)

    def test_unknown_figures_stay_unknown(self) -> None:
        exposure = sizing_check.exposure_summary({BTC: None, ETH: None, SOL: None})
        self.assertEqual(exposure["instances"], 3)
        self.assertIsNone(exposure["total_percent"])
        self.assertIsNone(exposure["total_notional"])

    def test_the_sizing_summary_of_a_multi_request_carries_it(self) -> None:
        r = self.c.post(
            "/api/deployments/sizing",
            json={
                "strategy_id": self.ema,
                "instrument_ids": [BTC, ETH],
                "risk": RISK,
                "risk_by_instrument": {c: {"max_position_qty": 1} for c in (BTC, ETH)},
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        summary = r.json()["sizing_summary"]
        if summary is not None:  # the paper balance / catalog may be unavailable in a bare test env
            self.assertEqual(summary["exposure"]["instances"], 2)
            self.assertEqual(len(summary["exposure"]["per_instrument"]), 2)


if __name__ == "__main__":
    unittest.main()
