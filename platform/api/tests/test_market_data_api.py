"""
Settings -> Market data API (Patch 1.1a): `GET/PUT /api/settings/market-data`.

Covered: auth + CSRF + Origin, strict validation, the offered instruments, defaults for a settings
file written before the section existed, the restart guards (acknowledgement with a deployment,
password again for an order-placing testnet/mainnet one), retention-only saves that restart nothing,
the audit entry, and the live/recording status per bar type.
"""

from __future__ import annotations

import json
import time
import unittest
from typing import Any

from platform_api import runtime_settings
from platform_api.config import load_config, parse_record_instruments

from .helpers import ORIGIN, PASSWORD, SECRETS_KEY, Env
from .test_api import golden_graph
from .test_settings_api import SettingsBase

BTC = "BTCUSDT-LINEAR.BYBIT"
ETH = "ETHUSDT-LINEAR.BYBIT"
ALL = ["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"]
URL = "/api/settings/market-data"
GATE = {
    "environment": "mainnet",
    "key_pairs": {"demo": False, "testnet": True, "mainnet": True},
    "mainnet_confirm_set": True,
    "mode_source": "platform",
}


class MarketDataBase(SettingsBase):
    def make(self, **kw: Any) -> Env:
        env = super().make(**kw)
        env.publish_node_status(
            record_bars={
                "enabled": True,
                "second_candles": {
                    "enabled": True,
                    "intervals": {BTC: list(ALL), ETH: list(ALL)},
                    "retention_days": 7,
                },
            },
            mode_source="platform",
            paper=True,
        )
        return env

    def get(self) -> dict[str, Any]:
        r = self.c.get(URL)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def put(self, intervals: dict[str, list[str]] | None = None, **body: Any):
        payload = {"second_intervals": intervals if intervals is not None else {}, **body}
        return self.c.put(URL, json=payload, headers=self.env.mh)

    def section(self) -> dict[str, Any] | None:
        return self.env.settings_doc().get("market_data")

    def strategy(self) -> str:
        return self.c.post(
            "/api/strategies",
            json={"name": "EMA", "graph": golden_graph("ema_cross")},
            headers=self.env.mh,
        ).json()["id"]

    def deploy(self, mode: str) -> None:
        sid = self.strategy()
        self.env.set_mode(mode)
        self.env.publish_node_status(
            **GATE,
            paper=mode == "demo",
            record_bars={
                "enabled": True,
                "second_candles": {
                    "enabled": True,
                    "intervals": {BTC: list(ALL), ETH: list(ALL)},
                },
            },
        )
        r = self.c.post(
            "/api/deployments",
            json={
                "strategy_id": sid,
                "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)


class TestAuthAndCsrf(MarketDataBase):
    def test_needs_a_session(self) -> None:
        env = Env()
        self.addCleanup(env.close)
        self.assertEqual(env.client.get(URL, headers=ORIGIN).status_code, 401)
        self.assertEqual(
            env.client.put(URL, json={"second_intervals": {}}, headers=ORIGIN).status_code, 401
        )

    def test_put_needs_csrf_and_origin(self) -> None:
        self.make()
        body = {"second_intervals": {BTC: ["5-SECOND"]}}
        no_csrf = self.c.put(URL, json=body, headers=ORIGIN)
        bad_csrf = self.c.put(URL, json=body, headers={**ORIGIN, "X-CSRF-Token": "nope"})
        evil = self.c.put(
            URL, json=body, headers={"Origin": "http://evil.example", "X-CSRF-Token": self.env.csrf}
        )
        no_origin = self.c.put(URL, json=body, headers={"X-CSRF-Token": self.env.csrf})
        for response in (no_csrf, bad_csrf, evil, no_origin):
            self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.section())
        self.assertEqual([e for e in self.audit() if e["action"] == "settings_market_data"], [])

    def test_wrong_host_is_refused(self) -> None:
        self.make()
        r = self.c.get(URL, headers={"Host": "evil.example"})
        self.assertIn(r.status_code, (400, 403))


class TestView(MarketDataBase):
    def test_defaults_for_settings_written_before_the_section_existed(self) -> None:
        self.make()
        self.assertIsNone(self.section())
        doc = self.get()
        self.assertEqual(doc["intervals"], ALL)
        self.assertEqual(doc["live_interval"], "1-SECOND")
        self.assertEqual(doc["retention"]["days"], 7)
        self.assertEqual((doc["retention"]["min"], doc["retention"]["max"]), (1, 90))
        self.assertEqual([i["instrument_id"] for i in doc["instruments"]], [BTC, ETH])
        for row in doc["instruments"]:
            self.assertEqual(row["intervals"], ALL)
            self.assertFalse(row["explicit"])
            self.assertFalse(row["live"]["stored"])
            self.assertEqual(
                row["live"]["bar_type"], f"{row['instrument_id']}-1-SECOND-LAST-INTERNAL"
            )
            self.assertEqual([s["interval"] for s in row["series"]], ALL)
        self.assertTrue(any("never stored" in n for n in doc["notes"]))
        self.assertTrue(doc["node"]["applied"])

    def test_deployment_instrument_is_offered_once(self) -> None:
        self.make()
        self.deploy("demo")
        rows = self.get()["instruments"]
        self.assertEqual([r["instrument_id"] for r in rows].count(BTC), 1)
        deployed = self.c.get("/api/deployments").json()["current"]["instrument_id"]
        self.assertIn(deployed, [r["instrument_id"] for r in rows])

    def test_other_instruments_are_not_offered(self) -> None:
        self.make()
        r = self.put({"SOLUSDT-LINEAR.BYBIT": ["5-SECOND"]})
        self.assertEqual((r.status_code, r.json()["error"]), (422, "instrument_not_offered"))
        self.assertIsNone(self.section())

    def test_live_and_recording_status_per_bar_type(self) -> None:
        env = self.make()
        now = time.time()
        recent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 10))
        env.redis.values[env.config.recorder_status_key] = json.dumps(
            {
                "ts": now,
                "bar_types": {
                    f"{BTC}-5-SECOND-LAST-INTERNAL": {
                        "written": 42,
                        "buffered": 1,
                        "last_bar": recent,
                    }
                },
                "dropped_by_reason": {"one_second_live_only": 99},
                "second_candles": {"retention": {"last_run": now - 5, "deleted_rows_total": 12}},
            }
        )
        doc = self.get()
        btc = next(r for r in doc["instruments"] if r["instrument_id"] == BTC)
        five = next(s for s in btc["series"] if s["interval"] == "5-SECOND")
        self.assertEqual(
            (five["bars_written"], five["buffered"], five["last_bar"]), (42, 1, recent)
        )
        self.assertEqual(five["state"], "recording")
        ten = next(s for s in btc["series"] if s["interval"] == "10-SECOND")
        self.assertEqual((ten["state"], ten["bars_written"]), ("waiting", 0))
        self.assertTrue(doc["recorder"]["alive"])
        self.assertEqual(doc["recorder"]["dropped_by_reason"], {"one_second_live_only": 99})
        self.assertEqual(doc["retention"]["deleted_rows_total"], 12)

    def test_disabled_series_are_off(self) -> None:
        self.make()
        self.assertEqual(self.put({BTC: ["5-SECOND"], ETH: ALL}).status_code, 200)
        btc = next(r for r in self.get()["instruments"] if r["instrument_id"] == BTC)
        self.assertEqual(
            {s["interval"]: s["state"] for s in btc["series"]},
            {"5-SECOND": "waiting", "10-SECOND": "off", "15-SECOND": "off", "30-SECOND": "off"},
        )
        self.assertFalse(self.get()["node"]["applied"])  # the node still runs the old intervals

    def test_node_down_still_answers(self) -> None:
        self.make()
        self.env.publish_node_status(ts=time.time() - 600)
        doc = self.get()
        self.assertFalse(doc["node"]["available"])
        self.assertEqual([i["instrument_id"] for i in doc["instruments"]], [BTC, ETH])


class TestSave(MarketDataBase):
    def test_saves_per_instrument_intervals_and_retention(self) -> None:
        self.make()
        r = self.put({BTC: ["10-SECOND", "5-SECOND"], ETH: []}, retention_days=30)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["saved"] and body["changed"] and body["restart_required"])
        self.assertEqual(
            self.section(),
            {"second_intervals": {BTC: ["5-SECOND", "10-SECOND"], ETH: []}, "retention_days": 30},
        )
        doc = self.get()
        self.assertEqual(
            {r["instrument_id"]: r["intervals"] for r in doc["instruments"]},
            {
                BTC: ["5-SECOND", "10-SECOND"],
                ETH: [],
            },
        )
        self.assertEqual(doc["retention"]["days"], 30)
        self.assertEqual(self.env.settings_doc()["mode"], "demo")  # nothing else changed

    def test_the_supervisor_fingerprint_changes_only_when_the_intervals_change(self) -> None:
        self.make()
        before = runtime_settings.effective_fingerprint(self.env.settings_doc())
        self.assertTrue(self.put({BTC: ["5-SECOND"], ETH: ALL}).json()["restart_required"])
        changed = runtime_settings.effective_fingerprint(self.env.settings_doc())
        self.assertNotEqual(before, changed)
        retention_only = self.put({BTC: ["5-SECOND"], ETH: ALL}, retention_days=3)
        self.assertEqual(retention_only.status_code, 200)
        self.assertFalse(retention_only.json()["restart_required"])
        self.assertEqual(runtime_settings.effective_fingerprint(self.env.settings_doc()), changed)
        # back to the defaults: restarts again, then the fingerprint is the original one
        self.assertTrue(self.put({BTC: ALL, ETH: ALL}).json()["restart_required"])
        self.assertEqual(runtime_settings.effective_fingerprint(self.env.settings_doc()), before)

    def test_saving_the_current_configuration_is_a_no_op(self) -> None:
        self.make()
        r = self.put({BTC: ALL, ETH: ALL})
        self.assertEqual(r.json(), {"saved": True, "changed": False, "restart_required": False})
        self.assertIsNone(self.section())  # nothing was written
        self.assertEqual([e for e in self.audit() if e["action"] == "settings_market_data"], [])

    def test_retention_defaults_to_the_stored_value(self) -> None:
        self.make()
        self.put({BTC: ["5-SECOND"], ETH: ALL}, retention_days=21)
        self.put({BTC: ["15-SECOND"], ETH: ALL})  # no retention given: kept
        self.assertEqual(self.section()["retention_days"], 21)

    def test_an_offered_instrument_missing_from_the_request_gets_the_defaults(self) -> None:
        self.make()
        self.put({BTC: ["5-SECOND"]})
        self.assertEqual(self.section()["second_intervals"], {BTC: ["5-SECOND"]})
        eth = next(r for r in self.get()["instruments"] if r["instrument_id"] == ETH)
        self.assertEqual(eth["intervals"], ALL)

    def test_validation(self) -> None:
        self.make()
        cases: list[tuple[dict[str, Any], int]] = [
            ({"second_intervals": {BTC: ["1-SECOND"]}}, 422),  # live only, never storable
            ({"second_intervals": {BTC: ["60-SECOND"]}}, 422),
            ({"second_intervals": {BTC: ["1-MINUTE"]}}, 422),
            ({"second_intervals": {BTC: "5-SECOND"}}, 422),
            ({"second_intervals": {BTC: [5]}}, 422),
            ({"second_intervals": []}, 422),
            ({"second_intervals": {"BTCUSDT-OPTION.BYBIT": ["5-SECOND"]}}, 422),
            ({"second_intervals": {"not an instrument": ["5-SECOND"]}}, 422),
            ({"second_intervals": {}, "retention_days": 0}, 422),
            ({"second_intervals": {}, "retention_days": 91}, 422),
            ({"second_intervals": {}, "retention_days": 7.5}, 422),
            ({"second_intervals": {}, "retention_days": "7"}, 422),
            ({"second_intervals": {}, "retention_days": True}, 422),
            ({"second_intervals": {}, "extra": 1}, 422),
            ({}, 422),
        ]
        for body, status in cases:
            r = self.c.put(URL, json=body, headers=self.env.mh)
            self.assertEqual(r.status_code, status, (body, r.text[:200]))
        self.assertIsNone(self.section())
        for days in (1, 7, 90):
            self.assertEqual(self.put({BTC: ALL}, retention_days=days).status_code, 200)

    def test_needs_a_chosen_mode(self) -> None:
        env = Env(init_settings=False)
        self.addCleanup(env.close)
        env.login()
        env.publish_node_status(mode_source="env")
        r = env.client.put(URL, json={"second_intervals": {}}, headers=env.mh)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "mode_not_chosen"))
        self.assertEqual(env.client.get(URL).status_code, 200)  # reading works with the defaults

    def test_audit_entry_has_no_secret_and_names_the_change(self) -> None:
        self.make()
        r = self.put({BTC: ["5-SECOND"], ETH: ALL}, retention_days=14)
        self.assertEqual(r.status_code, 200)
        entries = [e for e in self.audit() if e["action"] == "settings_market_data"]
        self.assertEqual(len(entries), 1)
        detail = entries[0]["detail"]
        self.assertEqual(detail["second_intervals"][BTC], ["5-SECOND"])
        self.assertEqual(detail["retention_days"], 14)
        self.assertEqual(detail["previous_retention_days"], 7)
        self.assertTrue(detail["restart_required"])
        self.assertIsNone(detail["deployment"])
        self.assert_no_secret(entries[0], r.text)

    def test_bad_input_leaves_the_file_alone(self) -> None:
        self.make()
        before = (self.env.config.deploy_dir / runtime_settings.SETTINGS_FILE).read_text()
        self.put({BTC: ["1-SECOND"]})
        self.put({"SOLUSDT-LINEAR.BYBIT": ["5-SECOND"]})
        self.assertEqual(
            (self.env.config.deploy_dir / runtime_settings.SETTINGS_FILE).read_text(), before
        )


class TestRestartGuards(MarketDataBase):
    def test_no_deployment_needs_nothing_but_the_session(self) -> None:
        self.make()
        self.assertEqual(self.put({BTC: ["5-SECOND"]}).status_code, 200)

    def test_an_active_demo_deployment_needs_the_acknowledgement(self) -> None:
        self.make()
        self.deploy("demo")
        view = self.get()["restart"]
        self.assertEqual(view["active_deployment"]["environment"], "demo")
        self.assertFalse(view["password_required"])
        blocked = self.put({BTC: ["5-SECOND"]})
        self.assertEqual(
            (blocked.status_code, blocked.json()["error"]), (409, "restart_ack_required")
        )
        self.assertEqual(blocked.json()["active_deployment"]["environment"], "demo")
        self.assertIn("resumes automatically", blocked.json()["message"])
        self.assertIsNone(self.section())
        ok = self.put({BTC: ["5-SECOND"]}, acknowledge_restart=True)
        self.assertEqual(ok.status_code, 200, ok.text)
        audit = [e["detail"] for e in self.audit() if e["action"] == "settings_market_data"][0]
        self.assertTrue(audit["acknowledged_restart"])
        self.assertTrue(audit["deployment"])

    def test_retention_only_never_needs_an_acknowledgement(self) -> None:
        self.make()
        self.deploy("demo")
        r = self.put({BTC: ALL, ETH: ALL}, retention_days=3)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["restart_required"])

    def test_an_order_placing_real_deployment_needs_the_password_and_the_acknowledgement(
        self,
    ) -> None:
        self.make()
        self.deploy("testnet")
        self.assertTrue(self.get()["restart"]["password_required"])
        no_pw = self.put({BTC: ["5-SECOND"]}, acknowledge_restart=True)
        self.assertEqual((no_pw.status_code, no_pw.json()["error"]), (403, "invalid_password"))
        wrong = self.put({BTC: ["5-SECOND"]}, acknowledge_restart=True, password="wrong password")
        self.assertEqual((wrong.status_code, wrong.json()["error"]), (403, "invalid_password"))
        no_ack = self.put({BTC: ["5-SECOND"]}, password=PASSWORD)
        self.assertEqual(
            (no_ack.status_code, no_ack.json()["error"]), (409, "restart_ack_required")
        )
        self.assertIn("unprotected", no_ack.json()["message"])
        self.assertIsNone(self.section())
        ok = self.put({BTC: ["5-SECOND"]}, password=PASSWORD, acknowledge_restart=True)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(self.section()["second_intervals"][BTC], ["5-SECOND"])
        self.assert_no_secret(ok.text, self.audit())

    def test_wrong_passwords_are_rate_limited_and_audited(self) -> None:
        self.make()
        self.deploy("testnet")
        for _ in range(5):
            self.put({BTC: ["5-SECOND"]}, acknowledge_restart=True, password="nope nope nope")
        locked = self.put({BTC: ["5-SECOND"]}, acknowledge_restart=True, password=PASSWORD)
        self.assertEqual(locked.status_code, 429)
        self.assertTrue([e for e in self.audit() if e["action"] == "settings_reauth_failed"])

    def test_open_positions_are_reported_with_the_acknowledgement_request(self) -> None:
        self.make()
        self.deploy("testnet")
        self.env.report_positions([{"instrument_id": BTC, "side": "LONG"}], **GATE, paper=False)
        r = self.put({BTC: ["5-SECOND"]}, password=PASSWORD)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["open_positions"]["count"], 1)

    def test_retention_only_with_a_real_deployment_needs_no_password(self) -> None:
        self.make()
        self.deploy("testnet")
        r = self.put({BTC: ALL, ETH: ALL}, retention_days=2)
        self.assertEqual(r.status_code, 200, r.text)


class TestConfigParsing(unittest.TestCase):
    def test_record_instruments_from_the_environment(self) -> None:
        self.assertEqual(
            parse_record_instruments("btcusdt-linear, ETHUSDT-LINEAR.BYBIT,BTCUSDT-LINEAR"),
            (BTC, ETH),
        )
        self.assertEqual(
            parse_record_instruments("ETH-27JUN25-3000-C-OPTION.BYBIT,,junk,SOLUSDT-SPOT"),
            ("SOLUSDT-SPOT.BYBIT",),
        )
        self.assertEqual(parse_record_instruments(""), ())

    def test_default_when_unset_or_unusable(self) -> None:
        base = {
            "PLATFORM_PASSWORD": "long-enough-password",
            "PLATFORM_SECRET_KEY": "x" * 40,
            "PLATFORM_SECRETS_KEY": SECRETS_KEY,
        }
        self.assertEqual(load_config(base).record_instruments, (BTC, ETH))
        self.assertEqual(
            load_config({**base, "BYBIT_INSTRUMENTS": "SOLUSDT-LINEAR"}).record_instruments,
            ("SOLUSDT-LINEAR.BYBIT",),
        )
        self.assertEqual(
            load_config({**base, "BYBIT_INSTRUMENTS": "junk"}).record_instruments, (BTC, ETH)
        )


if __name__ == "__main__":
    unittest.main()
