"""
Patch D80 on the node: Bybit's largest market order (`risk.max_market_qty`, and `instruments[].max_market_qty` of a
multi-coin deployment) reaches the strategy as the option `max_market_qty`.

The field is optional. A manifest without it (every manifest written before D80, and any coin the registry does not know
yet) validates to the same document as before and gives the strategy the same options as before: the key is not there
at all, so a strategy module of any compiler version builds exactly as it did.

Run in the node image (never inside the live node container), the golden test needs the golden modules:
`docker run --rm --network none -v "$PWD:/repo:ro" -e GOLDEN_DIR=/repo/platform/golden -w /repo/node \
 ghcr.io/alertx1978/zevs-node:1.0.0 python -m unittest test_d80_market_max`
"""

from __future__ import annotations

import copy
import os
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any

from test_deployment_engine import BTC, ETH, SOL
from test_multi_instrument import multi
from test_platform import MODULE, make_manifest

import deployment
import manifest

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/golden"))
DEMO = "DEMOUSDT-LINEAR.BYBIT"


def risk_with(**extra: Any) -> dict[str, Any]:
    return {**make_manifest()["risk"], **extra}


class TestTheManifest(unittest.TestCase):
    def test_a_manifest_without_the_field_is_what_it_was(self) -> None:
        old = manifest.validate_manifest(make_manifest())
        self.assertEqual(
            old["risk"],
            {
                "max_order_notional": 500.0,
                "max_position_qty": 0.02,
                "max_order_submit_rate": "10/00:00:01",
            },
        )
        options = deployment.strategy_options(old)
        self.assertNotIn("max_market_qty", options)
        self.assertEqual(
            options,
            {
                "max_order_notional": 500.0,
                "max_position_qty": 0.02,
                "sizing_leverage": 1.0,
                "enable_orders": True,
                "close_positions_on_stop": False,
                "request_warmup": True,
                "flatten_only": False,
                "telemetry": deployment.telemetry_enabled("demo"),
            },
        )

    def test_the_field_is_kept_and_reaches_the_options(self) -> None:
        doc = manifest.validate_manifest(make_manifest(risk=risk_with(max_market_qty=197500)))
        self.assertEqual(doc["risk"]["max_market_qty"], 197500.0)
        self.assertEqual(deployment.strategy_options(doc)["max_market_qty"], 197500.0)

    def test_a_null_field_is_the_same_as_none(self) -> None:
        doc = manifest.validate_manifest(make_manifest(risk=risk_with(max_market_qty=None)))
        self.assertNotIn("max_market_qty", doc["risk"])
        self.assertNotIn("max_market_qty", deployment.strategy_options(doc))

    def test_nonsense_is_refused(self) -> None:
        for bad in (0, -1, float("inf"), float("nan"), True, "197500", 1e19, [1]):
            with self.subTest(value=bad), self.assertRaises(manifest.ManifestError):
                manifest.validate_manifest(make_manifest(risk=risk_with(max_market_qty=bad)))

    def test_the_module_gets_the_option_through_create_strategy(self) -> None:
        doc = manifest.validate_manifest(make_manifest(risk=risk_with(max_market_qty=150.0)))
        built = deployment.create_strategy(doc)
        self.assertEqual(built["options"]["max_market_qty"], 150.0)
        plain = deployment.create_strategy(manifest.validate_manifest(make_manifest()))
        self.assertNotIn("max_market_qty", plain["options"])
        self.assertIn("create_strategy", MODULE)

    def test_the_file_hash_of_an_old_manifest_is_untouched(self) -> None:
        # a manifest document is never rewritten by validation: the same text gives the same normalised document
        a = make_manifest()
        before = copy.deepcopy(a)
        manifest.validate_manifest(a)
        self.assertEqual(a, before)


class TestManyCoins(unittest.TestCase):
    def doc(self, figures: dict[str, float | None], top: float | None = None) -> dict[str, Any]:
        m = multi(1, (BTC, ETH, SOL))
        for entry in m["instruments"]:
            figure = figures.get(entry["instrument_id"])
            if figure is not None:
                entry["max_market_qty"] = figure
        if top is not None:
            m["risk"] = risk_with(max_market_qty=top)
        return m

    def test_each_coin_gets_its_own_figure(self) -> None:
        valid = manifest.validate_manifest(self.doc({BTC: 150.0, ETH: 2000.0}, top=150.0))
        self.assertEqual(
            [i.get("max_market_qty") for i in valid["instruments"]], [150.0, 2000.0, None]
        )
        units = {}
        for entry in manifest.expand_entries(
            [manifest.DeploymentFile(valid["deployment_id"], Path("x.json"), "sha", valid)]
        ):
            assert entry.manifest is not None
            units[entry.manifest["instrument_id"]] = entry.manifest["risk"]
        self.assertEqual(units[BTC]["max_market_qty"], 150.0)
        self.assertEqual(units[ETH]["max_market_qty"], 2000.0)
        # SOL has no figure of its own: the deployment's (BTC's) number must not leak to it
        self.assertNotIn("max_market_qty", units[SOL])

    def test_without_any_figure_the_units_are_what_they_were(self) -> None:
        valid = manifest.validate_manifest(self.doc({}))
        for entry in manifest.expand_entries(
            [manifest.DeploymentFile(valid["deployment_id"], Path("x.json"), "sha", valid)]
        ):
            assert entry.manifest is not None
            self.assertNotIn("max_market_qty", entry.manifest["risk"])
            self.assertEqual(
                set(entry.manifest["risk"]),
                {"max_order_notional", "max_position_qty", "max_order_submit_rate"},
            )

    def test_a_bad_figure_of_a_coin_is_refused(self) -> None:
        for bad in (0, -1, True, "5", 1e19):
            m = self.doc({BTC: 1.0})
            m["instruments"][1]["max_market_qty"] = bad
            with self.subTest(value=bad), self.assertRaises(manifest.ManifestError):
                manifest.validate_manifest(m)


@unittest.skipUnless(
    os.environ.get("D80_NODE_REAL") == "1" or (GOLDEN / "ema_cross.py").exists(),
    "the golden modules are not mounted",
)
class TestAGeneratedModule(unittest.TestCase):
    def build(self, **risk: Any) -> Any:
        source = (GOLDEN / "ema_cross.py").read_text()
        doc = make_manifest(source=source, dry_run=True, risk=risk_with(**risk))
        doc["strategy"]["graph_sha256"] = ""
        return deployment.create_strategy(manifest.validate_manifest(doc), require_instrument=False)

    def test_the_strategy_knows_the_figure(self) -> None:
        self.assertEqual(self.build(max_market_qty=150.0)._max_market_qty, Decimal("150.0"))

    def test_the_strategy_without_the_figure_does_not(self) -> None:
        self.assertIsNone(self.build()._max_market_qty)

    def test_a_module_of_compiler_29_ignores_the_option(self) -> None:
        source = (GOLDEN / "ema_cross.py").read_text()
        old = source.replace("COMPILER_VERSION = 30", "COMPILER_VERSION = 29").replace(
            '        "max_market_qty",\n', ""
        )
        self.assertNotEqual(old, source)
        doc = make_manifest(source=old, dry_run=True, risk=risk_with(max_market_qty=150.0))
        doc["strategy"]["graph_sha256"] = ""
        built = deployment.create_strategy(
            manifest.validate_manifest(doc), require_instrument=False
        )
        self.assertFalse(hasattr(built, "_max_market_qty") and built._max_market_qty is not None)


if __name__ == "__main__":
    unittest.main()
