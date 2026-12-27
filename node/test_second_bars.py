"""
Tests of the second-candle configuration (Patch 1.1a): the `market_data` section of the runtime
settings (validation, defaults, backward compatibility, supervisor change detection), the node
settings derived from it, and (with Nautilus installed) the bar plan handed to the in-node actor.

Run on a host with `cd node && python -m unittest -v test_second_bars`; the `RunNode` class needs the
NautilusTrader image (skipped otherwise):
`docker run --rm -v "$PWD/node:/app:ro" -w /app ghcr.io/alertx1978/zevs-node:1.0.0 python -m unittest test_second_bars`

"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from test_runtime import runtime_doc

import runtime_settings as rs
import settings

BTC = "BTCUSDT-LINEAR.BYBIT"
ETH = "ETHUSDT-LINEAR.BYBIT"
ALL = ["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"]
HAVE_NAUTILUS = importlib.util.find_spec("nautilus_trader") is not None
if HAVE_NAUTILUS:
    import run_node


def with_market_data(mode: str = "demo", **section: Any) -> dict[str, Any]:
    doc = runtime_doc(mode)
    doc["market_data"] = section
    return rs.validate_settings(doc)


def load(runtime: dict[str, Any] | None = None, **env: str) -> settings.Settings:
    return settings.load_settings({"RECORD_BARS": "true", **env}, runtime=runtime)


class TestMarketDataSection(unittest.TestCase):
    def test_a_document_without_the_section_is_unchanged(self) -> None:
        doc = runtime_doc("demo")
        self.assertNotIn("market_data", doc)
        legacy = json.loads(json.dumps(doc))
        self.assertEqual(rs.validate_settings(legacy), doc)
        self.assertEqual(rs.second_intervals_for(None, BTC), tuple(ALL))
        self.assertEqual(rs.retention_days_for(None), 7)

    def test_null_section_counts_as_absent(self) -> None:
        doc = runtime_doc("demo")
        doc["market_data"] = None
        self.assertNotIn("market_data", rs.validate_settings(doc))

    def test_normalisation_orders_intervals_and_instruments(self) -> None:
        clean = rs.validate_market_data(
            {
                "second_intervals": {ETH: ["30-SECOND", "5-SECOND", "5-SECOND"], BTC: []},
                "retention_days": 3,
            }
        )
        self.assertEqual(
            clean,
            {"second_intervals": {BTC: [], ETH: ["5-SECOND", "30-SECOND"]}, "retention_days": 3},
        )
        self.assertEqual(rs.validate_market_data({}), {"second_intervals": {}, "retention_days": 7})

    def test_lookup_defaults_for_unlisted_instruments(self) -> None:
        md = rs.validate_market_data({"second_intervals": {BTC: ["10-SECOND"]}})
        self.assertEqual(rs.second_intervals_for(md, BTC), ("10-SECOND",))
        self.assertEqual(rs.second_intervals_for(md, ETH), tuple(ALL))  # not listed: all four
        off = rs.validate_market_data({"second_intervals": {BTC: []}})
        self.assertEqual(rs.second_intervals_for(off, BTC), ())  # explicitly none

    def test_strict_validation(self) -> None:
        bad: list[Any] = [
            "text",
            {"unknown": 1},
            {"second_intervals": []},
            {"second_intervals": {"BTCUSDT-OPTION.BYBIT": ["5-SECOND"]}},
            {"second_intervals": {"btcusdt-linear.bybit": ["5-SECOND"]}},
            {"second_intervals": {"BTCUSDT-LINEAR.BINANCE": ["5-SECOND"]}},
            {"second_intervals": {"BTCUSDT": ["5-SECOND"]}},
            {"second_intervals": {BTC: "5-SECOND"}},
            {"second_intervals": {BTC: ["1-SECOND"]}},  # live only, never configurable
            {"second_intervals": {BTC: ["60-SECOND"]}},
            {"second_intervals": {BTC: ["1-MINUTE"]}},
            {"second_intervals": {BTC: [5]}},
            {"retention_days": 0},
            {"retention_days": 91},
            {"retention_days": True},
            {"retention_days": 7.5},
            {"retention_days": "7"},
            {"second_intervals": {f"S{i}USDT-LINEAR.BYBIT": [] for i in range(65)}},
        ]
        for raw in bad:
            with self.assertRaises(rs.SettingsFileError, msg=repr(raw)[:80]):
                rs.validate_market_data(raw)
        for good in (1, 7, 90):
            self.assertEqual(
                rs.validate_market_data({"retention_days": good})["retention_days"], good
            )
        for product in ("SPOT", "LINEAR", "INVERSE"):
            rs.validate_market_data({"second_intervals": {f"BTCUSD-{product}.BYBIT": ["5-SECOND"]}})

    def test_invalid_section_invalidates_the_document(self) -> None:
        doc = runtime_doc("demo")
        doc["market_data"] = {"second_intervals": {BTC: ["1-SECOND"]}}
        with self.assertRaises(rs.SettingsFileError):
            rs.validate_settings(doc)

    def test_roundtrip_on_disk_and_old_readers_ignore_the_section(self) -> None:
        doc = with_market_data(second_intervals={BTC: ["5-SECOND"]}, retention_days=14)
        with tempfile.TemporaryDirectory() as tmp:
            rs.write_settings(tmp, doc)
            loaded = rs.read_settings(tmp)
            assert loaded is not None
            self.assertEqual(loaded[0]["market_data"], doc["market_data"])
            raw = json.loads(Path(tmp, rs.SETTINGS_FILE).read_text())
            self.assertEqual(raw["market_data"]["retention_days"], 14)
            # what the pre-patch validator did with this file: it rebuilt the document from the
            # keys it knows, so an unknown section is dropped and everything else survives
            raw.pop("market_data")
            self.assertEqual(rs.validate_settings(raw), runtime_doc("demo"))


class TestFingerprint(unittest.TestCase):
    def old_fingerprint(self, doc: dict[str, Any]) -> str:
        parts: dict[str, Any] = {"mode": doc["mode"]}
        if doc["mode"] == "demo":
            parts["epoch"] = doc["paper"]["epoch"]
        else:
            parts["key_revision"] = doc["key_revisions"][doc["mode"]]
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()

    def test_existing_documents_keep_their_fingerprint(self) -> None:
        for mode in ("demo", "testnet", "mainnet"):
            doc = runtime_doc(mode)
            self.assertEqual(rs.effective_fingerprint(doc), self.old_fingerprint(doc))

    def test_defaults_spelled_out_do_not_restart(self) -> None:
        base = runtime_doc("demo")
        spelled = with_market_data(second_intervals={BTC: ALL, ETH: ALL}, retention_days=7)
        self.assertEqual(rs.effective_fingerprint(base), rs.effective_fingerprint(spelled))

    def test_interval_change_restarts_retention_change_does_not(self) -> None:
        fp = rs.effective_fingerprint
        base = fp(runtime_doc("demo"))
        only_btc_5 = with_market_data(second_intervals={BTC: ["5-SECOND"]})
        self.assertNotEqual(base, fp(only_btc_5))
        retention = with_market_data(second_intervals={BTC: ["5-SECOND"]}, retention_days=30)
        self.assertEqual(fp(only_btc_5), fp(retention))
        self.assertNotEqual(
            fp(only_btc_5), fp(with_market_data(second_intervals={BTC: ["5-SECOND", "10-SECOND"]}))
        )
        self.assertNotEqual(fp(only_btc_5), fp(with_market_data(second_intervals={BTC: []})))
        # an instrument back at the defaults is the same as not listed
        self.assertEqual(base, fp(with_market_data(second_intervals={BTC: ALL})))

    def test_supervisor_sees_the_change_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rs.write_settings(tmp, runtime_doc("demo"))
            before = rs.read_fingerprint(tmp)
            rs.write_settings(tmp, with_market_data(second_intervals={ETH: ["30-SECOND"]}))
            changed = rs.read_fingerprint(tmp)
            self.assertNotEqual(before, changed)
            rs.write_settings(
                tmp, with_market_data(second_intervals={ETH: ["30-SECOND"]}, retention_days=2)
            )
            self.assertEqual(rs.read_fingerprint(tmp), changed)


class TestNodeSettings(unittest.TestCase):
    def test_defaults_give_all_four_intervals_for_the_recorded_instruments(self) -> None:
        cfg = load(runtime_doc("demo"))
        self.assertEqual(cfg.second_instruments, (BTC, ETH))
        self.assertEqual(
            cfg.live_second_bar_types,
            (f"{BTC}-1-SECOND-LAST-INTERNAL", f"{ETH}-1-SECOND-LAST-INTERNAL"),
        )
        self.assertEqual(len(cfg.second_bar_types), 8)
        self.assertIn(f"{BTC}-5-SECOND-LAST-INTERNAL", cfg.second_bar_types)
        self.assertIn(f"{ETH}-30-SECOND-LAST-INTERNAL", cfg.second_bar_types)
        self.assertNotIn("1-SECOND", "".join(cfg.second_bar_types))  # live readings are not stored
        # the existing 1-minute recording is untouched
        self.assertEqual(
            cfg.record_bar_types,
            (f"{BTC}-1-MINUTE-LAST-EXTERNAL", f"{ETH}-1-MINUTE-LAST-EXTERNAL"),
        )

    def test_per_instrument_configuration(self) -> None:
        cfg = load(
            with_market_data(second_intervals={BTC: ["5-SECOND", "15-SECOND"], ETH: []}),
        )
        self.assertEqual(
            cfg.second_bar_types,
            (f"{BTC}-5-SECOND-LAST-INTERNAL", f"{BTC}-15-SECOND-LAST-INTERNAL"),
        )
        # live readings stay on for an instrument whose stored candles are all off
        self.assertEqual(len(cfg.live_second_bar_types), 2)

    def test_off_switches(self) -> None:
        for cfg in (
            settings.load_settings({}, runtime=runtime_doc("demo")),  # RECORD_BARS unset
            load(runtime_doc("demo"), RECORD_SECOND_BARS="false"),
        ):
            self.assertEqual(cfg.second_instruments, ())
            self.assertEqual(cfg.second_bar_types, ())
            self.assertEqual(cfg.live_second_bar_types, ())

    def test_legacy_mode_without_settings_uses_the_defaults(self) -> None:
        cfg = load(None)
        self.assertEqual(len(cfg.second_bar_types), 8)
        self.assertIsNone(cfg.market_data)

    def test_only_recordable_products_and_the_deployed_instrument(self) -> None:
        cfg = load(
            runtime_doc("demo"),
            BYBIT_PRODUCT_TYPES="LINEAR,OPTION",
            BYBIT_INSTRUMENTS=f"{BTC},ETH-27JUN25-3000-C-OPTION.BYBIT",
        )
        self.assertEqual(cfg.second_instruments, (BTC,))
        deployment = {
            "action": "deploy",
            "environment": "testnet",
            "instrument_id": "SOLUSDT-LINEAR.BYBIT",
            "strategy": {"places_orders": False},
            "dry_run": True,
        }
        testnet = settings.load_settings(
            {"RECORD_BARS": "true"},
            deployment=deployment,
            runtime=runtime_doc("testnet"),
        )
        self.assertEqual(testnet.second_instruments, (BTC, ETH, "SOLUSDT-LINEAR.BYBIT"))
        paper = copy.deepcopy(deployment)
        paper["environment"] = "demo"
        demo = settings.load_settings(
            {"RECORD_BARS": "true"}, deployment=paper, runtime=runtime_doc("demo")
        )
        self.assertEqual(demo.second_instruments, (BTC, ETH, "SOLUSDT-LINEAR.BYBIT"))
        self.assertEqual(len(demo.second_instruments), len(set(demo.second_instruments)))

    def test_bad_flag_is_rejected_like_other_flags(self) -> None:
        with self.assertRaises(settings.SettingsError):
            load(runtime_doc("demo"), RECORD_SECOND_BARS="maybe")


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestRunNode(unittest.TestCase):
    def test_plan_has_the_live_bar_and_only_the_enabled_candles(self) -> None:
        cfg = load(with_market_data(second_intervals={BTC: ["10-SECOND"], ETH: ALL}))
        plan = run_node.build_second_bars_plan(cfg)
        self.assertEqual(
            plan[BTC], [f"{BTC}-1-SECOND-LAST-INTERNAL", f"{BTC}-10-SECOND-LAST-INTERNAL"]
        )
        self.assertEqual(len(plan[ETH]), 5)
        self.assertEqual(plan[ETH][0], f"{ETH}-1-SECOND-LAST-INTERNAL")
        from nautilus_trader.model import BarType

        for types in plan.values():
            for text in types:
                self.assertEqual(str(BarType.from_str(text)), text)

    def test_no_plan_when_recording_is_off(self) -> None:
        cfg = settings.load_settings({}, runtime=runtime_doc("demo"))
        self.assertEqual(run_node.build_second_bars_plan(cfg), {})

    def test_child_status_reports_the_second_candles(self) -> None:
        cfg = load(with_market_data(second_intervals={BTC: ["5-SECOND"]}, retention_days=3))
        status = run_node.child_status(cfg, None, "running", 0.0)
        second = status["record_bars"]["second_candles"]
        self.assertTrue(second["enabled"])
        self.assertTrue(second["feature_enabled"])  # Patch 1.1b: RECORD_SECOND_BARS itself
        self.assertEqual(second["intervals"][BTC], ["5-SECOND"])
        self.assertEqual(second["intervals"][ETH], ALL)
        self.assertEqual(second["retention_days"], 3)
        self.assertTrue(second["configured"])
        self.assertEqual(status["record_bars"]["bar_types"], list(cfg.record_bar_types))

    def test_child_status_reports_the_second_candle_switch(self) -> None:
        off = load(runtime_doc("demo"), RECORD_SECOND_BARS="false")
        second = run_node.child_status(off, None, "running", 0.0)["record_bars"]["second_candles"]
        self.assertFalse(second["feature_enabled"])
        self.assertFalse(second["enabled"])

    def test_node_skips_the_partial_first_candle_engine_wide(self) -> None:
        import inspect

        config = run_node.build_data_engine_config()
        self.assertTrue(config.time_bars_skip_first_non_full_bar)
        source = inspect.getsource(run_node.build_node)
        self.assertIn("with_data_engine_config(build_data_engine_config())", source)
        self.assertLess(
            source.index("with_data_engine_config"), source.index("node = builder.build()")
        )

    def test_banner_line(self) -> None:
        cfg = load(runtime_doc("demo"))
        text = run_node.describe_second_bars(cfg)
        self.assertIn("BTCUSDT-LINEAR: 1-SECOND live, 5-SECOND stored", text)
        self.assertEqual(
            run_node.describe_second_bars(load(runtime_doc("demo"), RECORD_SECOND_BARS="false")),
            "off (RECORD_SECOND_BARS=false)",
        )

    def test_actor_config_roundtrip(self) -> None:
        from second_bars import SecondBars, SecondBarsConfig

        plan = {BTC: [f"{BTC}-1-SECOND-LAST-INTERNAL"]}
        config = SecondBarsConfig(client_id="BYBIT", plan=plan)
        self.assertEqual(config.plan, plan)
        self.assertIsNotNone(SecondBars(config))


if __name__ == "__main__":
    unittest.main()
