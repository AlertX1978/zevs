"""
Tests of the recorded-instruments list (Patch 1.2): `record_instruments` (top-level key) of the runtime
settings (validation, cap of 20, supervisor change detection) and how the node settings subscribe to
it, with `BYBIT_INSTRUMENTS` of the `.env` staying the default.

Run with `cd node && python -m unittest -v test_record_instruments`.

"""

from __future__ import annotations

import copy
import unittest
from typing import Any

from test_runtime import creds, runtime_doc

import runtime_settings as rs
import settings

BTC = "BTCUSDT-LINEAR.BYBIT"
ETH = "ETHUSDT-LINEAR.BYBIT"
SOL = "SOLUSDT-LINEAR.BYBIT"
DOGE_SPOT = "DOGEUSDT-SPOT.BYBIT"


def with_list(mode: str = "demo", instruments: Any = None, **section: Any) -> dict[str, Any]:
    doc = runtime_doc(mode)
    if section:
        doc["market_data"] = section
    if instruments is not None:
        doc["record_instruments"] = instruments
    return rs.validate_settings(doc)


def load(runtime: dict[str, Any] | None, **env: str) -> settings.Settings:
    return settings.load_settings({"RECORD_BARS": "true", **env}, runtime=runtime)


def deployment(instrument: str, environment: str = "testnet") -> dict[str, Any]:
    return {
        "action": "deploy",
        "environment": environment,
        "instrument_id": instrument,
        "strategy": {"places_orders": False},
        "dry_run": True,
    }


class TestSection(unittest.TestCase):
    def test_absent_list_leaves_everything_as_before(self) -> None:
        self.assertEqual(rs.validate_market_data({}), {"second_intervals": {}, "retention_days": 7})
        self.assertIsNone(rs.record_instruments_for(None))
        self.assertIsNone(rs.record_instruments_for({"mode": "demo"}))
        doc = runtime_doc("demo")
        self.assertNotIn("market_data", doc)

    def test_list_is_validated_sorted_and_stored(self) -> None:
        clean = rs.validate_record_instruments([SOL, BTC, DOGE_SPOT])
        self.assertEqual(clean, [BTC, DOGE_SPOT, SOL])
        doc = with_list(instruments=[SOL, BTC, DOGE_SPOT])
        self.assertEqual(rs.record_instruments_for(doc), (BTC, DOGE_SPOT, SOL))
        # market_data keeps exactly its two pre-1.2 keys: an older validator would reject more
        self.assertNotIn("market_data", doc)
        self.assertEqual(rs.MARKET_DATA_KEYS, {"second_intervals", "retention_days"})
        with self.assertRaises(rs.SettingsFileError):
            rs.validate_market_data({"record_instruments": [BTC]})

    def test_cap_of_twenty(self) -> None:
        twenty = [f"S{i}USDT-LINEAR.BYBIT" for i in range(20)]
        self.assertEqual(len(rs.validate_record_instruments(twenty)), 20)
        with self.assertRaises(rs.SettingsFileError):
            rs.validate_record_instruments([*twenty, "XUSDT-LINEAR.BYBIT"])

    def test_bad_lists_are_rejected(self) -> None:
        for bad in (
            [],
            BTC,
            [BTC, BTC],
            ["BTCUSDT-OPTION.BYBIT"],
            ["btcusdt-linear.bybit"],
            ["BTCUSDT-LINEAR.BINANCE"],
            ["BTCUSDT"],
            [5],
            {BTC: 1},
        ):
            with self.subTest(bad=bad), self.assertRaises(rs.SettingsFileError):
                rs.validate_record_instruments(bad)

    def test_round_trip_through_the_whole_document(self) -> None:
        doc = with_list(instruments=[ETH, BTC], second_intervals={BTC: ["5-SECOND"]})
        self.assertEqual(rs.validate_settings(copy.deepcopy(doc)), doc)
        self.assertEqual(doc["record_instruments"], [BTC, ETH])
        self.assertEqual(set(doc["market_data"]), {"second_intervals", "retention_days"})
        # a document written by the other writers (mode, keys, paper reset) keeps the list
        again = copy.deepcopy(doc)
        again["mode"] = "testnet"
        self.assertEqual(rs.validate_settings(again)["record_instruments"], [BTC, ETH])


class TestFingerprint(unittest.TestCase):
    def fp(self, doc: dict[str, Any]) -> str | None:
        return rs.effective_fingerprint(doc)

    def test_documents_without_the_list_keep_their_fingerprint(self) -> None:
        plain = runtime_doc("demo")
        self.assertEqual(self.fp(plain), self.fp(with_list(instruments=None)))

    def test_removing_the_key_gives_the_fingerprint_an_old_node_sees(self) -> None:
        doc = with_list(instruments=[BTC, SOL], second_intervals={BTC: ["5-SECOND"]})
        stripped = {k: v for k, v in doc.items() if k != "record_instruments"}
        never = with_list(second_intervals={BTC: ["5-SECOND"]})
        self.assertEqual(self.fp(stripped), self.fp(never))
        self.assertNotEqual(self.fp(doc), self.fp(never))

    def test_changing_the_list_restarts_the_node_but_its_order_does_not(self) -> None:
        base = self.fp(runtime_doc("demo"))
        a = self.fp(with_list(instruments=[BTC, ETH]))
        self.assertNotEqual(a, base)
        self.assertEqual(a, self.fp(with_list(instruments=[ETH, BTC])))
        self.assertNotEqual(a, self.fp(with_list(instruments=[BTC, ETH, SOL])))

    def test_retention_still_does_not_restart(self) -> None:
        self.assertEqual(
            self.fp(with_list(instruments=[BTC], retention_days=3)),
            self.fp(with_list(instruments=[BTC], retention_days=30)),
        )


class TestNodeSubscribes(unittest.TestCase):
    def test_env_default_without_a_list(self) -> None:
        for runtime in (None, runtime_doc("demo")):
            cfg = load(runtime)
            self.assertEqual(cfg.instruments, (BTC, ETH))
        cfg = load(runtime_doc("demo"), BYBIT_INSTRUMENTS=f"{SOL},{BTC}")
        self.assertEqual(cfg.instruments, (SOL, BTC))

    def test_the_settings_list_replaces_the_env_list(self) -> None:
        cfg = load(with_list(instruments=[SOL, BTC]), BYBIT_INSTRUMENTS=f"{ETH}")
        self.assertEqual(cfg.instruments, (BTC, SOL))
        self.assertEqual(cfg.record_instruments, (BTC, SOL))
        self.assertEqual(
            cfg.record_bar_types, (f"{BTC}-1-MINUTE-LAST-EXTERNAL", f"{SOL}-1-MINUTE-LAST-EXTERNAL")
        )
        self.assertEqual(cfg.second_instruments, (BTC, SOL))
        self.assertEqual(len(cfg.second_bar_types), 8)

    def test_other_products_widen_the_data_client_only(self) -> None:
        cfg = load(with_list(instruments=[BTC, DOGE_SPOT]), BYBIT_PRODUCT_TYPES="LINEAR")
        self.assertEqual(cfg.product_types, ("LINEAR",))  # what the execution client uses
        self.assertEqual(cfg.data_product_types, ("LINEAR", "SPOT"))
        self.assertIn(DOGE_SPOT, cfg.instruments)

    def test_real_account_scope_is_not_widened_by_recording(self) -> None:
        cfg = settings.load_settings(
            {"RECORD_BARS": "true"},
            runtime=with_list("testnet", instruments=[BTC, DOGE_SPOT]),
            stored_credentials=creds("testnet"),
        )
        self.assertTrue(cfg.has_exec_client)
        self.assertEqual(cfg.product_types, ("LINEAR",))
        self.assertIn("SPOT", cfg.data_product_types)
        plain = settings.load_settings({}, runtime=runtime_doc("demo"))
        self.assertEqual(plain.data_product_types, plain.product_types)

    def test_a_deployed_instrument_stays_streamed_when_it_is_not_in_the_list(self) -> None:
        for mode in ("demo", "testnet"):
            cfg = settings.load_settings(
                {"RECORD_BARS": "true"},
                deployment=deployment(ETH, mode),
                runtime=with_list(mode, instruments=[BTC]),
            )
            self.assertEqual(cfg.instruments, (BTC, ETH), mode)
            self.assertEqual(cfg.second_instruments, (BTC, ETH), mode)

    def test_without_a_list_the_testnet_behaviour_is_unchanged(self) -> None:
        cfg = settings.load_settings(
            {"RECORD_BARS": "true"},
            deployment=deployment(SOL),
            runtime=runtime_doc("testnet"),
        )
        self.assertEqual(cfg.instruments, (BTC, ETH))  # as before Patch 1.2
        self.assertEqual(cfg.second_instruments, (BTC, ETH, SOL))


if __name__ == "__main__":
    unittest.main()
