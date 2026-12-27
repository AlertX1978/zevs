"""
Host-side tests (no Nautilus needed) for the platform integration of the node: settings overrides
from a deployment manifest, manifest verification, module loading guards, node status and the
supervisor's restart logic.

Run from the `node/` directory with `python -m unittest -v test_platform`.

"""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from typing import Any

import deployment
import manifest
import node_status
import runtime_settings
import settings
import supervisor

NL = chr(10)
MODULE = textwrap.dedent(
    """
    GRAPH_SHA256 = "g" * 64

    def create_strategy(instrument_id, bar_type, options):
        return {"instrument_id": instrument_id, "bar_type": bar_type, "options": options}
    """
)


def make_manifest(**overrides: Any) -> dict[str, Any]:
    source = overrides.pop("source", MODULE)
    base: dict[str, Any] = {
        "version": 1,
        "action": "deploy",
        "deployment_id": "11111111-2222-3333-4444-555555555555",
        "created_at": "2026-11-03T00:00:00Z",
        "requested_by": "test",
        "environment": "demo",
        "instrument_id": "BTCUSDT-LINEAR.BYBIT",
        "bar_type": "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
        "dry_run": False,
        "mainnet_confirmed": False,
        "strategy": {
            "strategy_id": "s1",
            "name": "Test",
            "version": 1,
            "graph_sha256": "g" * 64,
            "module_sha256": manifest.sha256_text(source),
            "module_source": source,
            "origin": "compiled",
            "places_orders": True,
        },
        "risk": {
            "max_order_notional": 500.0,
            "max_position_qty": 0.02,
            "max_order_submit_rate": "10/00:00:01",
        },
    }
    base.update(overrides)
    return base


def stop_manifest() -> dict[str, Any]:
    return {
        "version": 1,
        "action": "stop",
        "deployment_id": "99999999-2222-3333-4444-555555555555",
        "reason": "test",
    }


class TestManifest(unittest.TestCase):
    def test_roundtrip_and_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(manifest.read_manifest(tmp))
            sha = manifest.write_manifest(tmp, make_manifest())
            loaded, file_sha = manifest.read_manifest(tmp)  # type: ignore[misc]
            self.assertEqual(sha, file_sha)
            self.assertEqual(loaded["strategy"]["module_source"], MODULE)
            self.assertEqual(manifest.manifest_fingerprint(tmp), sha)

    def test_tampered_source_is_rejected(self) -> None:
        bad = make_manifest()
        bad["strategy"]["module_source"] += "\nimport os\n"
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_manifest(bad)

    def test_only_compiled_origin(self) -> None:
        bad = make_manifest()
        bad["strategy"]["origin"] = "custom"
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_manifest(bad)

    def test_risk_limits_required_for_order_strategies(self) -> None:
        bad = make_manifest()
        bad["risk"]["max_order_notional"] = None
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_manifest(bad)
        for value in (0, -1, float("inf"), True, "10"):
            bad = make_manifest()
            bad["risk"]["max_position_qty"] = value
            with self.assertRaises(manifest.ManifestError, msg=repr(value)):
                manifest.validate_manifest(bad)

    def test_non_order_strategy_may_omit_limits(self) -> None:
        m = make_manifest()
        m["strategy"]["places_orders"] = False
        m["risk"] = {"max_order_notional": None, "max_position_qty": None}
        manifest.validate_manifest(m)

    def test_mainnet_needs_no_confirmation_flag(self) -> None:
        # Patch D63: the typed confirmation is gone; the flag is read and ignored
        manifest.validate_manifest(make_manifest(environment="mainnet"))
        manifest.validate_manifest(make_manifest(environment="mainnet", mainnet_confirmed=True))

    def test_bad_fields(self) -> None:
        for field, value in (
            ("environment", "prod"),
            ("instrument_id", "BTCUSDT-PERP.BINANCE"),
            ("action", "explode"),
            ("version", 2),
            ("deployment_id", "../etc"),
            ("bar_type", "ETHUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"),
        ):
            with self.assertRaises(manifest.ManifestError, msg=field):
                manifest.validate_manifest(make_manifest(**{field: value}))

    def test_submit_rate_must_allow_chunked_exits(self) -> None:
        for slow in ("1/00:00:01", "9/00:00:01", "50/00:00:10", "5/00:00:01"):
            bad = make_manifest()
            bad["risk"]["max_order_submit_rate"] = slow
            with self.assertRaises(manifest.ManifestError, msg=slow):
                manifest.validate_manifest(bad)
        for fine in ("10/00:00:01", "100/00:00:01", "600/00:01:00"):
            ok = make_manifest()
            ok["risk"]["max_order_submit_rate"] = fine
            manifest.validate_manifest(ok)
        self.assertEqual(manifest.submit_rate_per_second("600/00:01:00"), 10.0)

    def test_stop_manifest(self) -> None:
        out = manifest.validate_manifest(stop_manifest())
        self.assertEqual(out["action"], "stop")

    def test_corrupt_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "active.json").write_text("{nope")
            with self.assertRaises(manifest.ManifestError):
                manifest.read_manifest(tmp)


class TestSettingsWithDeployment(unittest.TestCase):
    def load(self, deployment_doc: dict | None = None, **env: str) -> settings.Settings:
        validated = manifest.validate_manifest(deployment_doc) if deployment_doc else None
        return settings.load_settings(env, deployment=validated, armed=True)

    def test_no_manifest_is_the_old_behaviour(self) -> None:
        s = self.load()
        self.assertFalse(s.deployment_active)
        self.assertFalse(s.orders_enabled)
        self.assertEqual(s.environment, "demo")

    def test_manifest_overrides_environment_but_not_keys(self) -> None:
        env = {
            "BYBIT_ENVIRONMENT": "demo",
            "BYBIT_TESTNET_API_KEY": "tkey-000000000",
            "BYBIT_TESTNET_API_SECRET": "tsec",
        }
        s = self.load(make_manifest(environment="testnet"), **env)
        self.assertEqual(s.environment, "testnet")
        self.assertIsNotNone(s.credentials)
        self.assertTrue(s.orders_enabled)

    def test_order_strategy_without_keys_is_not_activated(self) -> None:
        s = self.load(make_manifest())
        self.assertFalse(s.deployment_active)
        self.assertIn("BYBIT_DEMO_API_KEY", s.deployment_notice or "")
        self.assertFalse(s.orders_enabled)

    def test_dry_run_and_log_only_activate_without_keys(self) -> None:
        dry = self.load(make_manifest(dry_run=True))
        self.assertTrue(dry.deployment_active)
        self.assertFalse(dry.orders_enabled)
        m = make_manifest()
        m["strategy"]["places_orders"] = False
        quiet = self.load(m)
        self.assertTrue(quiet.deployment_active)
        self.assertFalse(quiet.orders_enabled)

    def test_mainnet_gate_is_unchanged(self) -> None:
        keys = {"BYBIT_API_KEY": "mkey-0000000000", "BYBIT_API_SECRET": "msec"}
        doc = make_manifest(environment="mainnet", mainnet_confirmed=True)
        ok = self.load(doc, **keys, BYBIT_MAINNET_CONFIRM=settings.MAINNET_CONFIRMATION)
        self.assertTrue(ok.is_mainnet)
        self.assertTrue(ok.orders_enabled)
        # without a manifest the original gate still raises
        with self.assertRaises(settings.SettingsError):
            settings.load_settings({**keys, "BYBIT_ENVIRONMENT": "mainnet"})

    def test_mainnet_manifest_without_env_confirmation_is_refused_not_a_crash_loop(self) -> None:
        keys = {"BYBIT_API_KEY": "mkey-0000000000", "BYBIT_API_SECRET": "msec"}
        doc = make_manifest(environment="mainnet", mainnet_confirmed=True)
        s = self.load(doc, **keys)  # keys present but BYBIT_MAINNET_CONFIRM missing in the env
        self.assertFalse(s.deployment_active)
        self.assertFalse(s.orders_enabled)
        self.assertEqual(s.environment, "demo")  # falls back to the .env environment
        self.assertIn("BYBIT_MAINNET_CONFIRM", s.deployment_notice or "")
        # ... and if the .env itself selects mainnet the original hard gate still raises
        with self.assertRaises(settings.SettingsError):
            self.load(doc, BYBIT_ENVIRONMENT="mainnet", **keys)

    def test_mainnet_orders_manifest_is_loaded_at_a_cold_start(self) -> None:
        keys = {
            "BYBIT_API_KEY": "mkey-0000000000",
            "BYBIT_API_SECRET": "msec",
            "BYBIT_MAINNET_CONFIRM": settings.MAINNET_CONFIRMATION,
        }
        doc = manifest.validate_manifest(
            make_manifest(environment="mainnet", mainnet_confirmed=True)
        )
        cold = settings.load_settings(keys, deployment=doc, armed=False)
        # Patch D63: a cold start loads it by itself (no pause, no confirmation)
        self.assertTrue(cold.deployment_active)
        self.assertTrue(cold.orders_enabled)
        self.assertFalse(cold.deployment_paused)
        self.assertNotIn("PAUSED", cold.deployment_notice or "")
        armed = settings.load_settings(keys, deployment=doc, armed=True)
        self.assertTrue(armed.orders_enabled)
        self.assertFalse(armed.deployment_paused)

    def test_armed_is_ignored_since_d63(self) -> None:
        keys = {
            "BYBIT_API_KEY": "mkey-0000000000",
            "BYBIT_API_SECRET": "msec",
            "BYBIT_MAINNET_CONFIRM": settings.MAINNET_CONFIRMATION,
        }
        doc = manifest.validate_manifest(
            make_manifest(environment="mainnet", mainnet_confirmed=True)
        )
        default = settings.load_settings(keys, deployment=doc)  # no armed argument
        self.assertFalse(default.deployment_paused)
        self.assertTrue(default.orders_enabled)

    def test_cold_start_pause_only_applies_to_mainnet_orders(self) -> None:
        keys = {"BYBIT_DEMO_API_KEY": "dkey-0000000000", "BYBIT_DEMO_API_SECRET": "dsec"}
        demo = settings.load_settings(
            keys, deployment=manifest.validate_manifest(make_manifest()), armed=False
        )
        self.assertTrue(demo.orders_enabled)  # demo/testnet resume by themselves
        main_keys = {
            "BYBIT_API_KEY": "mkey-0000000000",
            "BYBIT_API_SECRET": "msec",
            "BYBIT_MAINNET_CONFIRM": settings.MAINNET_CONFIRMATION,
        }
        dry = manifest.validate_manifest(
            make_manifest(environment="mainnet", mainnet_confirmed=True, dry_run=True)
        )
        self.assertTrue(
            settings.load_settings(main_keys, deployment=dry, armed=False).deployment_active
        )

    def test_manifest_cannot_set_the_mainnet_confirmation(self) -> None:
        doc = make_manifest(environment="mainnet", mainnet_confirmed=True)
        doc["BYBIT_MAINNET_CONFIRM"] = settings.MAINNET_CONFIRMATION  # ignored extra field
        keys = {"BYBIT_API_KEY": "mkey-0000000000", "BYBIT_API_SECRET": "msec"}
        loaded = self.load(doc, **keys)
        self.assertFalse(loaded.deployment_active)  # refused: only the real .env can confirm
        self.assertIn("BYBIT_MAINNET_CONFIRM", loaded.deployment_notice or "")

    def test_deployment_product_type_is_added(self) -> None:
        doc = make_manifest(
            instrument_id="ETHUSDT-SPOT.BYBIT",
            bar_type="ETHUSDT-SPOT.BYBIT-1-MINUTE-LAST-EXTERNAL",
            dry_run=True,
        )
        s = self.load(doc, BYBIT_PRODUCT_TYPES="LINEAR")
        self.assertEqual(s.product_types, ("LINEAR", "SPOT"))

    def test_stop_manifest_means_no_strategy(self) -> None:
        s = self.load(stop_manifest())
        self.assertFalse(s.deployment_active)
        self.assertIsNone(s.deployment)


class TestRecordBars(unittest.TestCase):
    def test_defaults_off(self) -> None:
        s = settings.load_settings({})
        self.assertFalse(s.record_bars)
        self.assertEqual(s.record_bar_types, ())

    def test_enabled_builds_bar_types_for_streamable_products(self) -> None:
        s = settings.load_settings(
            {
                "RECORD_BARS": "true",
                "BYBIT_PRODUCT_TYPES": "LINEAR,SPOT,OPTION",
                "BYBIT_INSTRUMENTS": "BTCUSDT-LINEAR,ETHUSDT-SPOT,BTC-27JUN25-100000-C-OPTION",
            }
        )
        self.assertEqual(
            s.record_bar_types,
            (
                "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
                "ETHUSDT-SPOT.BYBIT-1-MINUTE-LAST-EXTERNAL",
            ),
        )

    def test_spec_validation(self) -> None:
        for good, expected in (
            ("5-minute-last", "5-MINUTE-LAST"),
            ("4-HOUR-LAST", "4-HOUR-LAST"),
            ("1-DAY-LAST", "1-DAY-LAST"),
        ):
            self.assertEqual(settings.parse_record_bar_spec(good), expected)
        for bad in ("7-MINUTE-LAST", "1-MINUTE-MID", "1-WEEK-LAST", "MINUTE", "x-MINUTE-LAST"):
            with self.assertRaises(settings.SettingsError, msg=bad):
                settings.parse_record_bar_spec(bad)

    def test_msgbus_filter_does_not_exclude_bars(self) -> None:
        self.assertNotIn("Bar", settings.MSGBUS_EXCLUDED_TYPES)
        self.assertFalse(any("Bar" == t for t in settings.MSGBUS_EXCLUDED_TYPES))


class TestDeploymentLoader(unittest.TestCase):
    def test_creates_strategy_with_options(self) -> None:
        doc = manifest.validate_manifest(make_manifest())
        out = deployment.create_strategy(doc)
        self.assertEqual(out["bar_type"], doc["bar_type"])
        self.assertEqual(out["options"]["max_position_qty"], 0.02)
        self.assertTrue(out["options"]["enable_orders"])
        self.assertTrue(out["options"]["request_warmup"])
        self.assertFalse(out["options"]["close_positions_on_stop"])

    def test_sizing_leverage_defaults_to_one_and_comes_from_the_manifest(self) -> None:
        # Patch D4: an old manifest without the field sizes at 1x
        doc = manifest.validate_manifest(make_manifest())
        self.assertEqual(doc["sizing_leverage"], 1.0)
        self.assertEqual(deployment.create_strategy(doc)["options"]["sizing_leverage"], 1.0)
        doc = manifest.validate_manifest(make_manifest(sizing_leverage=7))
        self.assertEqual(deployment.create_strategy(doc)["options"]["sizing_leverage"], 7.0)

    def test_paper_leverage_overrides_the_manifest_value(self) -> None:
        # paper trading sizes with exactly the leverage of the simulated account
        doc = manifest.validate_manifest(make_manifest(sizing_leverage=7))
        out = deployment.create_strategy(doc, paper_leverage=3)
        self.assertEqual(out["options"]["sizing_leverage"], 3.0)
        self.assertEqual(deployment.strategy_options(doc, 3)["sizing_leverage"], 3.0)

    def test_sizing_leverage_is_validated_in_the_manifest(self) -> None:
        for bad in (0, 0.5, -2, 100.5, float("nan"), float("inf"), True, "5", None):
            with self.assertRaises(manifest.ManifestError, msg=repr(bad)):
                manifest.validate_manifest(make_manifest(sizing_leverage=bad))
        for good in (1, 1.0, 2.5, 100):
            doc = manifest.validate_manifest(make_manifest(sizing_leverage=good))
            self.assertEqual(doc["sizing_leverage"], float(good))

    def test_dry_run_disables_orders_in_options(self) -> None:
        doc = manifest.validate_manifest(make_manifest(dry_run=True))
        self.assertFalse(deployment.create_strategy(doc)["options"]["enable_orders"])

    def test_forbidden_imports_are_refused(self) -> None:
        for body in ("import os", "import subprocess", "from os import path", "import socket"):
            source = body + "\ndef create_strategy(a, b, c): ...\n"
            doc = manifest.validate_manifest(make_manifest(source=source))
            with self.assertRaises(deployment.DeploymentError, msg=body):
                deployment.create_strategy(doc)

    def test_runtime_import_guard_and_removed_builtins(self) -> None:
        source = "def create_strategy(a, b, c):\n    import os\n    return os\n"
        doc = manifest.validate_manifest(make_manifest(source=source))
        # the AST check already rejects it; also prove the runtime guard on a dynamic import
        source2 = "def create_strategy(a, b, c):\n    return __import__('os')\n"
        doc2 = manifest.validate_manifest(make_manifest(source=source2))
        with self.assertRaises(deployment.DeploymentError):
            deployment.load_module(doc2["strategy"]["module_source"])
        with self.assertRaises(ImportError):
            deployment._guarded_import("os")
        with self.assertRaises(deployment.DeploymentError):
            deployment.create_strategy(doc)
        # `open` is also statically banned now: the loader refuses such a module up front
        source3 = "def create_strategy(a, b, c):\n    return open('/etc/passwd')\n"
        with self.assertRaises(deployment.DeploymentError):
            deployment.load_module(source3)

    def test_only_the_templates_exact_imports_are_allowed(self) -> None:
        good = (
            "from __future__ import annotations\n"
            "from decimal import Decimal\n"
            "from nautilus_trader.model import Bar, OrderSide, PriceType\n"
            "def create_strategy(a, b, c): ...\n"
        )
        deployment.check_imports(good)
        for body in (
            "import decimal",  # plain import
            "from nautilus_trader.core import nautilus_pyo3",  # unlisted module
            "from nautilus_trader.model import Position",  # unlisted name
            "from nautilus_trader.common import Logger",
            "from math import sin",  # Patch 2.2 allows exactly exp, log and sqrt from math
            "from collections import deque",
            "from . import x",
        ):
            with self.assertRaises(deployment.DeploymentError, msg=body):
                deployment.check_imports(body + "\n")

    def test_every_compiled_golden_module_passes_the_node_side_check(self) -> None:
        golden = Path(__file__).resolve().parent.parent / "platform" / "golden"
        sources = sorted(golden.glob("*.py"))
        if not sources:
            self.skipTest("platform/golden not available")
        for path in sources:
            with self.subTest(module=path.name):
                deployment.check_imports(path.read_text())

    def test_banned_names_and_attributes_are_rejected(self) -> None:
        for body in (
            "x = getattr(a, 'b')",
            "x = eval('1')",
            "x = open('f')",
            "x = a.__class__",
            "x = a.__dict__",
            "exec('1')",
            "x = vars(a)",
        ):
            with self.assertRaises(deployment.DeploymentError, msg=body):
                deployment.check_imports(body + "\n")

    def test_inputs_reach_the_strategy_options(self) -> None:
        # Patch 2.1: input parameters travel in the manifest and are handed to create_strategy()
        plain = manifest.validate_manifest(make_manifest())
        self.assertNotIn("inputs", plain)
        self.assertNotIn("inputs", deployment.create_strategy(plain)["options"])
        doc = manifest.validate_manifest(make_manifest(inputs={"fast": 5, "stop": 1.5}))
        self.assertEqual(doc["inputs"], {"fast": 5.0, "stop": 1.5})
        out = deployment.create_strategy(doc)
        self.assertEqual(out["options"]["inputs"], {"fast": 5.0, "stop": 1.5})
        self.assertIsNot(
            out["options"]["inputs"], doc["inputs"]
        )  # a copy, never the manifest's dict

    def test_inputs_are_validated_in_the_manifest(self) -> None:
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
            {5: 1},
            {f"n{i}": 1 for i in range(manifest.MAX_INPUTS + 1)},
        ):
            with self.assertRaises(manifest.ManifestError, msg=repr(bad)):
                manifest.validate_manifest(make_manifest(inputs=bad))
        for good in ({}, None, {"a": 0}, {"a_1": -3.5, "B": 1e12}):
            manifest.validate_manifest(make_manifest(inputs=good))

    def test_the_deployment_label_is_cleaned_and_bounded(self) -> None:
        # Patch 3.2: an optional display name; whitespace is collapsed, control characters refused
        self.assertNotIn("label", manifest.validate_manifest(make_manifest()))
        self.assertNotIn("label", manifest.validate_manifest(make_manifest(label="   ")))
        doc = manifest.validate_manifest(make_manifest(label="  SOL ·  fast=5 "))
        self.assertEqual(doc["label"], "SOL · fast=5")
        manifest.validate_manifest(make_manifest(label="x" * manifest.MAX_LABEL))
        for bad in (
            "x" * (manifest.MAX_LABEL + 1),
            "a\x00b",
            "a\x07b",
            "a\u202eb",  # right-to-left override
            "a\u200bb",  # zero-width space
            "a\u2066b",  # bidi isolate
            5,
            ["a"],
        ):
            with self.assertRaises(manifest.ManifestError, msg=repr(bad)):
                manifest.validate_manifest(make_manifest(label=bad))

    def test_the_expression_helper_imports_are_allowed_and_nothing_else_from_math(self) -> None:
        # Patch 2.2: Calculus helpers use exactly `from math import exp, log, sqrt`
        deployment.check_imports(
            "from math import exp, log, sqrt" + NL + "def create_strategy(a, b, c): ..." + NL
        )
        deployment.check_imports("from math import sqrt" + NL)
        for bad in (
            "import math",
            "from math import sin",
            "from math import *",
            "from math import exp, pow",
            "from os import path",
            "from collections import deque",
        ):
            with self.assertRaises(deployment.DeploymentError, msg=bad):
                deployment.check_imports(bad + NL)

    def test_the_indicator_pack_classes_are_allowed_and_other_indicators_are_not(self) -> None:
        # Patch 2.4a: the 16 Nautilus classes of the indicator pack (plus the original six)
        pack = (
            "AdaptiveMovingAverage, AroonOscillator, CommodityChannelIndex, DirectionalMovement, "
            "DonchianChannel, DoubleExponentialMovingAverage, EfficiencyRatio, HullMovingAverage, "
            "KeltnerChannel, OnBalanceVolume, RateOfChange, Stochastics, Swings, "
            "VolumeWeightedAveragePrice, WeightedMovingAverage, ZScore"
        )
        pack += ", WilderMovingAverage"  # Patch 2.4a+: the ADX block
        deployment.check_imports(f"from nautilus_trader.indicators import {pack}" + NL)
        for bad in (
            "from nautilus_trader.indicators import IchimokuCloud",
            "from nautilus_trader.indicators import Pressure",
            "from nautilus_trader.indicators import AdaptiveMovingAverage, KlingerVolumeOscillator",
        ):
            with self.assertRaises(deployment.DeploymentError, msg=bad):
                deployment.check_imports(bad + NL)

    def test_flatten_only_reaches_the_strategy_options(self) -> None:
        doc = manifest.validate_manifest(make_manifest(flatten_only=True))
        self.assertTrue(deployment.create_strategy(doc)["options"]["flatten_only"])
        plain = manifest.validate_manifest(make_manifest())
        self.assertFalse(deployment.create_strategy(plain)["options"]["flatten_only"])

    def test_graph_hash_binding(self) -> None:
        doc = manifest.validate_manifest(make_manifest())
        doc["strategy"]["graph_sha256"] = "x" * 64
        with self.assertRaises(deployment.DeploymentError):
            deployment.create_strategy(doc)

    def test_read_deployment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(deployment.read_deployment(tmp), (None, None, None))
            sha = manifest.write_manifest(tmp, make_manifest())
            doc, error, file_sha = deployment.read_deployment(tmp)
            self.assertIsNone(error)
            self.assertEqual(file_sha, sha)
            self.assertEqual(doc["environment"], "demo")
            Path(tmp, "active.json").write_text("garbage")
            doc, error, _ = deployment.read_deployment(tmp)
            self.assertIsNone(doc)
            self.assertIn("invalid deployment manifest", error or "")

    def test_describe_status(self) -> None:
        doc = manifest.validate_manifest(make_manifest(dry_run=True))
        cfg = settings.load_settings({}, deployment=doc)
        status = deployment.describe_status(doc, cfg)
        self.assertEqual(
            (status["state"], status["orders_enabled"], status["dry_run"]), ("loaded", False, True)
        )
        no_keys = settings.load_settings({}, deployment=manifest.validate_manifest(make_manifest()))
        err = deployment.describe_status(no_keys.deployment, no_keys)
        self.assertEqual(err["state"], "error")
        self.assertEqual(
            deployment.describe_status(None, settings.load_settings({}))["state"], "none"
        )
        stop = manifest.validate_manifest(stop_manifest())
        self.assertEqual(
            deployment.describe_status(stop, settings.load_settings({}))["state"], "stopped"
        )


class TestNodeStatus(unittest.TestCase):
    def test_key_pairs_are_booleans_never_values(self) -> None:
        env = {
            "BYBIT_DEMO_API_KEY": "k" * 20,
            "BYBIT_DEMO_API_SECRET": "s" * 20,
            "BYBIT_TESTNET_API_KEY": "only-half",
        }
        pairs = node_status.key_pairs_present(env)
        self.assertEqual(pairs, {"demo": True, "testnet": False, "mainnet": False})
        doc = node_status.build_status(env, None, {"state": "running"}, now=1.0)
        dumped = json.dumps(doc)
        self.assertNotIn("k" * 20, dumped)
        self.assertNotIn("s" * 20, dumped)
        self.assertNotIn("only-half", dumped)

    def test_the_status_publishes_what_the_node_can_run(self) -> None:
        # Patch D44: the platform refuses a strategy that needs a feature the node does not list; a node
        # started before the patch publishes none (and the platform treats that as "cannot")
        doc = node_status.build_status({}, None, {"state": "running"}, now=1.0)
        self.assertEqual(doc["capabilities"], ["timeframe_blocks", "extra_feeds"])
        self.assertEqual(list(node_status.CAPABILITIES), ["timeframe_blocks", "extra_feeds"])

    def test_mainnet_confirm_flag(self) -> None:
        self.assertFalse(node_status.mainnet_confirm_set({}))
        self.assertFalse(node_status.mainnet_confirm_set({"BYBIT_MAINNET_CONFIRM": "yes"}))
        self.assertTrue(
            node_status.mainnet_confirm_set({"BYBIT_MAINNET_CONFIRM": "I_UNDERSTAND_REAL_FUNDS"})
        )

    def test_child_status_file_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp, "child.json"))
            self.assertIsNone(node_status.read_child_status(path))
            node_status.write_child_status({"state": "running", "environment": "testnet"}, path)
            doc = node_status.build_status({}, node_status.read_child_status(path), {})
            self.assertEqual((doc["node"]["state"], doc["environment"]), ("running", "testnet"))

    def test_status_key(self) -> None:
        self.assertEqual(
            node_status.status_key("TRADER-001"), "trader-TRADER-001:platform:node_status"
        )


CHILD = textwrap.dedent(
    """
    import signal, sys, time, os
    mode = sys.argv[1]
    marker = sys.argv[2]
    open(marker, "a").write("start armed=" + os.environ.get("PLATFORM_ARMED_MANIFEST_SHA256", "?") + "\\n")
    open(marker, "a").write("manifests=" + os.environ.get("PLATFORM_ARMED_MANIFESTS", "?") + "\\n")
    if mode == "exit3":
        sys.exit(3)
    if mode == "ignore_term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    else:
        def handler(*_):
            open(marker, "a").write("term\\n")
            sys.exit(0)
        signal.signal(signal.SIGTERM, handler)
    while True:
        time.sleep(0.05)
    """
)


@unittest.skipUnless(os.name == "posix", "signal semantics: run in the Linux container")
class TestSupervisor(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name, "deploy")
        self.dir.mkdir()
        self.marker = Path(self.tmp.name, "marker")
        self.script = Path(self.tmp.name, "child.py")
        self.script.write_text(CHILD)
        self.old_poll = supervisor.POLL_SECS
        supervisor.POLL_SECS = 0.05
        self.addCleanup(setattr, supervisor, "POLL_SECS", self.old_poll)

    def make(self, mode: str = "ok", stop_timeout: float = 5.0) -> supervisor.Supervisor:
        old = supervisor.STOP_TIMEOUT_SECS
        supervisor.STOP_TIMEOUT_SECS = stop_timeout
        self.addCleanup(setattr, supervisor, "STOP_TIMEOUT_SECS", old)
        return supervisor.Supervisor(
            [sys.executable, str(self.script), mode, str(self.marker)],
            str(self.dir),
            env={
                **os.environ,
                "NODE_CHILD_STATUS_FILE": str(Path(self.tmp.name, "child.json")),
                "NODE_ACCOUNT_STATUS_FILE": str(Path(self.tmp.name, "account.json")),
            },
            publish=False,
        )

    def starts(self) -> int:
        try:
            return self.marker.read_text().count("start")
        except OSError:
            return 0

    def run_in_thread(self, sup: supervisor.Supervisor) -> tuple[Any, list[int]]:
        import threading

        result: list[int] = []

        def target() -> None:
            sup.start_child()
            while True:
                code = sup.tick()
                if code is not None:
                    result.append(code)
                    return
                time.sleep(0.05)

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread, result

    def wait_for(self, predicate: Any, timeout: float = 10.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail("timed out")

    def test_restarts_child_gracefully_when_manifest_changes(self) -> None:
        sup = self.make()
        thread, _ = self.run_in_thread(sup)
        self.wait_for(lambda: self.starts() == 1)
        manifest.write_manifest(self.dir, make_manifest())
        self.wait_for(lambda: self.starts() == 2)
        self.assertIn("term", self.marker.read_text())  # stopped via SIGTERM, not killed
        self.assertEqual(sup.restarts, 1)
        manifest.write_manifest(self.dir, stop_manifest())
        self.wait_for(lambda: self.starts() == 3)
        sup.terminating = True
        thread.join(10)

    def test_cold_start_manifest_is_not_armed_but_a_live_change_is(self) -> None:
        manifest.write_manifest(self.dir, make_manifest())  # present BEFORE the supervisor starts
        sup = self.make()
        thread, _ = self.run_in_thread(sup)
        self.wait_for(lambda: self.starts() == 1)
        self.assertIn("armed=\n", self.marker.read_text())  # cold start: nothing armed
        sha = manifest.write_manifest(
            self.dir, make_manifest(deployment_id="22222222-2222-3333-4444-555555555555")
        )
        self.wait_for(lambda: self.starts() == 2)
        self.assertIn(f"armed={sha}", self.marker.read_text())  # observed while running: armed
        sup.terminating = True
        thread.join(10)

    # ---- Patch 3.0: the multi deployment engine ------------------------------------------------
    def make_multi(self) -> supervisor.Supervisor:
        sup = self.make()
        sup.env["DEPLOYMENT_ENGINE"] = "multi"
        sup.engine = "multi"
        return sup

    def child_status(self, **fields: Any) -> None:
        node_status.write_child_status(
            {"state": "running", **fields}, str(Path(self.tmp.name, "child.json"))
        )

    def test_multi_engine_does_not_restart_the_node_for_manifest_changes(self) -> None:
        sup = self.make_multi()
        thread, _ = self.run_in_thread(sup)
        self.wait_for(lambda: self.starts() == 1)
        manifest.write_deployment(self.dir, make_manifest())
        manifest.write_deployment(
            self.dir,
            make_manifest(
                deployment_id="22222222-2222-3333-4444-555555555555",
                instrument_id="ETHUSDT-LINEAR.BYBIT",
                bar_type="ETHUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
            ),
        )
        manifest.remove_deployment(self.dir, make_manifest()["deployment_id"])
        time.sleep(0.6)
        self.assertEqual(self.starts(), 1)
        self.assertEqual(sup.restarts, 0)
        sup.terminating = True
        thread.join(10)

    def test_multi_engine_restarts_when_the_node_asks_and_keeps_its_armed_manifests(self) -> None:
        sup = self.make_multi()
        thread, _ = self.run_in_thread(sup)
        self.wait_for(lambda: self.starts() == 1)
        self.child_status(
            armed_manifests=["aaa", "bbb"],
            restart_needed={"reason": "SPOT is not loaded", "manifests": ["bbb"]},
        )
        self.wait_for(lambda: self.starts() == 2)
        self.assertIn("manifests=aaa,bbb", self.marker.read_text())
        self.assertIn("SPOT is not loaded", sup.last_restart_reason or "")
        # the request was answered: the new node starts clean (its status file was removed)
        time.sleep(0.4)
        self.assertEqual(self.starts(), 2)
        sup.terminating = True
        thread.join(10)

    def test_multi_engine_restarts_for_a_platform_settings_change_and_keeps_armed(self) -> None:
        sup = self.make_multi()
        thread, _ = self.run_in_thread(sup)
        self.wait_for(lambda: self.starts() == 1)
        self.child_status(armed_manifests=["ccc"])
        doc = runtime_settings.default_settings("a" * 12, "2026-11-04T00:00:00Z")
        runtime_settings.write_settings(self.dir, doc)
        self.wait_for(lambda: self.starts() == 2)
        self.assertIn("manifests=ccc", self.marker.read_text())
        self.assertEqual(sup.last_restart_reason, "platform settings changed")
        sup.terminating = True
        thread.join(10)

    def test_multi_engine_status_reports_the_engine(self) -> None:
        sup = self.make_multi()
        doc = sup.status_document()
        self.assertEqual(doc["engine"], "multi")
        self.assertEqual(doc["deployments"], [])

    def test_injected_status_file_is_the_only_one_touched(self) -> None:
        a, b = Path(self.tmp.name, "a.json"), Path(self.tmp.name, "b.json")
        a.write_text("{}")
        b.write_text("{}")
        old = node_status.CHILD_STATUS_FILE
        node_status.CHILD_STATUS_FILE = str(b)  # the "live node" default
        self.addCleanup(setattr, node_status, "CHILD_STATUS_FILE", old)
        sup = supervisor.Supervisor(
            [sys.executable, str(self.script), "ok", str(self.marker)],
            str(self.dir),
            env={
                **os.environ,
                "NODE_CHILD_STATUS_FILE": str(a),
                "NODE_ACCOUNT_STATUS_FILE": str(Path(self.tmp.name, "account.json")),
            },
            publish=False,
        )
        sup.start_child()
        self.addCleanup(sup.stop_child)
        self.assertFalse(a.exists())
        self.assertTrue(b.exists())

    def test_unresponsive_child_is_killed_after_the_timeout(self) -> None:
        sup = self.make("ignore_term", stop_timeout=0.5)
        sup.start_child()
        self.wait_for(lambda: self.starts() == 1)
        t0 = time.time()
        code = sup.stop_child()
        self.assertLess(time.time() - t0, 5)
        self.assertEqual(code, -signal.SIGKILL)

    def test_child_exit_code_is_propagated(self) -> None:
        sup = self.make("exit3")
        signal_calls: list[int] = []
        orig = signal.signal
        signal.signal = lambda *a, **k: signal_calls.append(a[0])  # type: ignore[assignment]
        try:
            self.assertEqual(sup.run(), 3)
        finally:
            signal.signal = orig  # type: ignore[assignment]

    def test_status_document_has_supervisor_section(self) -> None:
        sup = self.make()
        sup.start_child()
        self.addCleanup(sup.stop_child)
        doc = sup.status_document()
        self.assertEqual(doc["supervisor"]["restarts"], 0)
        self.assertIsNotNone(doc["supervisor"]["child_pid"])
        self.assertIn("key_pairs", doc)


if __name__ == "__main__":
    unittest.main()
