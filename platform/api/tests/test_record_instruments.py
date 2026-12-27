"""
Patch 1.2: Settings -> Market data "Recorded instruments" (`record_instruments` of
`PUT /api/settings/market-data`).

Covered: the `.env` list stays the default, the cap of 20, validation against the synchronized
registry, persistence in settings.json (and that the node's settings parser accepts it), restart
detection and the guards that already exist for a restart, saving the `.env` list again clears the
override, a removed instrument that a running deployment uses stays offered.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from platform_api import runtime_settings
from platform_api.config import parse_record_instruments

from .test_market_data_api import BTC, ETH, URL, MarketDataBase

SOL = "SOLUSDT-LINEAR.BYBIT"
DOGE = "DOGEUSDT-SPOT.BYBIT"


def listing(symbol: str, product: str = "LINEAR", status: str = "Trading") -> dict[str, Any]:
    return {
        "instrument_id": f"{symbol}-{product}.BYBIT",
        "symbol": symbol,
        "status": status,
        "base_coin": symbol.removesuffix("USDT"),
        "quote_coin": "USDT",
        "tick_size": "0.1",
        "lot_step": "0.001",
        "min_qty": "0.001",
        "max_qty": "100",
        "min_notional": 5.0,
        "max_leverage": 50.0,
        "turnover_24h": 1.0,
        "last_price": 1.0,
    }


class RecordBase(MarketDataBase):
    def make(self, **kw: Any):  # type: ignore[no-untyped-def]
        env = super().make(**kw)
        self.db = env.app.state.platform.db
        self.db.instruments_apply(
            "LINEAR", [listing("BTCUSDT"), listing("ETHUSDT"), listing("SOLUSDT")], 1.0
        )
        self.db.instruments_apply("SPOT", [listing("DOGEUSDT", "SPOT")], 1.0)
        return env

    def publish_restarted_node(self, *instruments: str) -> None:
        """
        The node status after the restart: it records exactly `instruments`.
        """
        self.env.publish_node_status(
            record_bars={
                "enabled": True,
                "second_candles": {
                    "enabled": True,
                    "intervals": {i: ["5-SECOND"] for i in instruments},
                    "retention_days": 7,
                },
            },
            mode_source="platform",
            paper=True,
        )

    def record(self, instruments: list[str], **body: Any):  # type: ignore[no-untyped-def]
        return self.put({}, record_instruments=instruments, **body)

    def stored(self) -> list[str] | None:
        return self.env.settings_doc().get("record_instruments")


class TestDefaultAndView(RecordBase):
    def test_the_env_list_is_the_default(self) -> None:
        self.make()
        doc = self.get()
        self.assertEqual(
            doc["record"],
            {
                "instruments": [BTC, ETH],
                "source": "env",
                "env_default": [BTC, ETH],
                "max": 20,
            },
        )
        self.assertIsNone(self.section())

    def test_a_custom_env_list_is_what_is_offered(self) -> None:
        env = self.make()
        st = env.app.state.platform
        st.settings.cfg = dataclasses.replace(
            st.settings.cfg,
            record_instruments=parse_record_instruments("SOLUSDT-LINEAR,DOGEUSDT-SPOT"),
        )
        env.publish_node_status(mode_source="platform", paper=True)  # no recorded series reported
        doc = self.get()
        self.assertEqual(doc["record"]["instruments"], [SOL, DOGE])
        self.assertEqual([r["instrument_id"] for r in doc["instruments"]], [SOL, DOGE])

    def test_a_document_without_the_list_keeps_working_untouched(self) -> None:
        self.make()
        self.assertEqual(self.put({BTC: ["5-SECOND"]}).status_code, 200)
        self.assertNotIn("record_instruments", self.env.settings_doc())
        self.assertEqual(self.get()["record"]["source"], "env")


class TestSaving(RecordBase):
    def test_add_an_instrument(self) -> None:
        self.make()
        r = self.record([BTC, ETH, SOL])
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual((body["changed"], body["restart_required"]), (True, True))
        self.assertEqual(body["record_instruments"], [BTC, ETH, SOL])
        self.assertEqual(self.stored(), [BTC, ETH, SOL])
        doc = self.get()
        self.assertEqual(
            (doc["record"]["source"], doc["record"]["instruments"]), ("settings", [BTC, ETH, SOL])
        )
        self.assertIn(SOL, [row["instrument_id"] for row in doc["instruments"]])
        # the node's own parser accepts what the API wrote
        loaded = runtime_settings.read_settings(self.env.config.deploy_dir)
        self.assertEqual(runtime_settings.record_instruments_for(loaded[0]), (BTC, ETH, SOL))
        # market_data keeps only its two pre-1.2 keys (an older node would reject more)
        self.assertEqual(set(self.section()), {"second_intervals", "retention_days"})
        audit = [e["detail"] for e in self.audit() if e["action"] == "settings_market_data"][-1]
        self.assertEqual(audit["record_instruments"], [BTC, ETH, SOL])
        self.assertEqual(audit["previous_record_instruments"], [BTC, ETH])

    def test_a_new_instrument_can_get_intervals_in_the_same_request(self) -> None:
        self.make()
        r = self.put({SOL: ["5-SECOND"]}, record_instruments=[BTC, SOL])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.section()["second_intervals"][SOL], ["5-SECOND"])
        self.assertEqual(self.stored(), [BTC, SOL])

    def test_other_products_are_allowed(self) -> None:
        self.make()
        self.assertEqual(self.record([BTC, DOGE]).status_code, 200)
        self.assertEqual(self.stored(), [BTC, DOGE])

    def test_remove_an_instrument(self) -> None:
        self.make()
        self.assertEqual(self.record([BTC, ETH, SOL]).status_code, 200)
        r = self.record([BTC])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.stored(), [BTC])
        self.publish_restarted_node(BTC)
        self.assertEqual([i["instrument_id"] for i in self.get()["instruments"]], [BTC])

    def test_an_unchanged_list_saves_nothing_and_restarts_nothing(self) -> None:
        self.make()
        self.record([BTC, SOL])
        r = self.record([SOL, BTC])  # same set, other order
        self.assertEqual(r.json(), {"saved": True, "changed": False, "restart_required": False})

    def test_other_settings_writes_keep_the_list(self) -> None:
        self.make()
        self.record([BTC, SOL])
        r = self.c.put(
            "/api/settings/paper",
            json={"starting_balance": 5000, "leverage": 2},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        r = self.c.post("/api/settings/paper/reset", headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.stored(), [BTC, SOL])
        self.env.set_mode("testnet")  # what a mode switch rewrites
        self.assertEqual(self.stored(), [BTC, SOL])
        self.assertEqual(self.put({BTC: ["5-SECOND"]}, retention_days=5).status_code, 200)
        self.assertEqual(self.stored(), [BTC, SOL])

    def test_omitting_the_list_keeps_the_stored_one(self) -> None:
        self.make()
        self.record([BTC, SOL])
        r = self.put({BTC: ["5-SECOND"]}, retention_days=3)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.stored(), [BTC, SOL])

    def test_saving_the_env_list_again_clears_the_override(self) -> None:
        self.make()
        self.record([BTC, SOL])
        r = self.record([ETH, BTC])  # the .env default
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["restart_required"])  # the node goes back to the .env list
        self.assertIsNone(self.stored())
        self.assertNotIn("record_instruments", self.env.settings_doc())
        self.assertEqual(self.get()["record"]["source"], "env")

    def test_the_default_list_without_an_override_is_a_noop(self) -> None:
        self.make()
        r = self.record([BTC, ETH])
        self.assertEqual(r.json()["changed"], False)
        self.assertIsNone(self.stored())

    def test_restart_detection_follows_the_node_fingerprint(self) -> None:
        self.make()
        before = runtime_settings.effective_fingerprint(self.env.settings_doc())
        self.record([BTC, SOL])
        after = runtime_settings.effective_fingerprint(self.env.settings_doc())
        self.assertNotEqual(before, after)


class TestValidation(RecordBase):
    def refused(self, instruments: list[str], code: str, **kw: Any) -> None:
        r = self.record(instruments, **kw)
        self.assertEqual((r.status_code, r.json()["error"]), (422, code), r.text)
        self.assertIsNone(self.section())  # nothing was written

    def test_cap_of_twenty(self) -> None:
        self.make()
        many = [f"S{i:02d}USDT" for i in range(21)]
        self.db.instruments_apply("LINEAR", [listing(s) for s in many], 1.0)
        ids = [f"{s}-LINEAR.BYBIT" for s in many]
        self.refused(ids, "too_many_instruments")
        r = self.record(ids[:20])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(self.stored() or []), 20)
        self.assertEqual(self.get()["record"]["max"], 20)

    def test_must_be_in_the_registry(self) -> None:
        self.make()
        self.refused([BTC, "NOPEUSDT-LINEAR.BYBIT"], "instrument_not_in_registry")

    def test_must_be_trading(self) -> None:
        self.make()
        self.db.instruments_apply(
            "LINEAR",
            [listing("BTCUSDT"), listing("ETHUSDT"), listing("XRPUSDT", status="Closed")],
            2.0,
        )
        self.refused([BTC, "XRPUSDT-LINEAR.BYBIT"], "instrument_not_trading")
        # SOLUSDT vanished from the listing: delisted
        self.refused([BTC, SOL], "instrument_not_trading")

    def test_a_delisted_instrument_that_is_already_recorded_can_stay(self) -> None:
        self.make()
        self.record([BTC, SOL])
        self.db.instruments_apply(
            "LINEAR", [listing("BTCUSDT"), listing("ETHUSDT")], 2.0
        )  # SOL delisted
        r = self.record([BTC, SOL, ETH])
        self.assertEqual(r.status_code, 200, r.text)

    def test_dated_futures_cannot_be_recorded_but_perpetuals_and_spot_can(self) -> None:
        self.make()
        fut = listing("BTCUSDH26", "INVERSE")
        fut["contract_type"] = "InverseFutures"
        perp = listing("XRPUSDT")
        perp["contract_type"] = "LinearPerpetual"
        self.db.instruments_apply("INVERSE", [fut], 2.0)
        self.db.instruments_apply(
            "LINEAR", [listing("BTCUSDT"), listing("ETHUSDT"), listing("SOLUSDT"), perp], 2.0
        )
        self.refused([BTC, "BTCUSDH26-INVERSE.BYBIT"], "instrument_not_perpetual")
        self.assertEqual(self.record([BTC, "XRPUSDT-LINEAR.BYBIT", DOGE]).status_code, 200)

    def test_overlong_items_are_a_validation_error(self) -> None:
        self.make()
        r = self.put({}, record_instruments=["A" * 61])
        self.assertEqual(r.status_code, 422)

    def test_shape_errors(self) -> None:
        self.make()
        self.refused([], "bad_record_instruments")
        self.refused([BTC, BTC], "bad_record_instruments")
        self.refused(["BTCUSDT-OPTION.BYBIT"], "bad_record_instruments")
        r = self.put({}, record_instruments="BTCUSDT-LINEAR.BYBIT")
        self.assertEqual(r.status_code, 422)
        r = self.put({}, record_instruments=[5])
        self.assertEqual(r.status_code, 422)

    def test_an_empty_registry_refuses_new_instruments_but_the_env_list_still_works(self) -> None:
        self.make()
        self.db.execute("DELETE FROM instruments")
        self.refused([BTC, SOL], "instrument_not_in_registry")
        self.assertEqual(self.record([BTC, ETH]).status_code, 200)

    def test_needs_csrf(self) -> None:
        self.make()
        r = self.c.put(
            URL,
            json={"second_intervals": {}, "record_instruments": [BTC, SOL]},
            headers={"Origin": "http://localhost"},
        )
        self.assertEqual(r.status_code, 403)
        self.assertIsNone(self.stored())


class TestRestartGuards(RecordBase):
    def test_an_active_deployment_needs_the_acknowledgement(self) -> None:
        self.make()
        self.deploy("demo")
        blocked = self.record([BTC, ETH, SOL])
        self.assertEqual(
            (blocked.status_code, blocked.json()["error"]), (409, "restart_ack_required")
        )
        self.assertIsNone(self.stored())
        ok = self.record([BTC, ETH, SOL], acknowledge_restart=True)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertTrue(ok.json()["node_restarts"])

    def test_removing_the_deployed_instrument_keeps_it_streamed(self) -> None:
        self.make()
        self.deploy("demo")
        deployed = self.c.get("/api/deployments").json()["current"]["instrument_id"]
        self.assertEqual(deployed, BTC)
        r = self.record([ETH, SOL], acknowledge_restart=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["kept_for_deployment"], [BTC])
        self.publish_restarted_node(
            BTC, ETH, SOL
        )  # the node restarted: it streams the deployment's
        rows = {row["instrument_id"]: row for row in self.get()["instruments"]}
        self.assertEqual(rows[BTC]["source"], "deployment")  # still offered and recorded
        self.assertEqual(rows[ETH]["source"], "recorded")
