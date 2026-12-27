"""
Patch D63, the node side of the gates: what was cut (a mainnet deployment loads by itself, after a
restart too, with no typed confirmation) and what must still refuse.

Run: `docker run --rm --network none -v "$PWD:/repo:ro" -e GOLDEN_DIR=/repo/platform/golden \
 -w /repo/node ghcr.io/alertx1978/zevs-node:1.0.0 python -m unittest test_d63_gates`
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

import test_deployment_controller as base
from test_deployment_controller import probe_manifest
from test_deployment_engine import BTC, ETH, dep
from test_platform import make_manifest
from test_runtime import creds, runtime_doc

import manifest
import node_status
import settings

if base.HAVE_NAUTILUS:
    import run_node

KEYS = creds("mainnet")
GATE = {"BYBIT_MAINNET_CONFIRM": settings.MAINNET_CONFIRMATION}


def mainnet_cfg(env: dict[str, str], stored: dict[str, Any] | None = KEYS, **kw: Any) -> Any:
    return settings.load_settings(
        env, runtime=runtime_doc("mainnet"), stored_credentials=stored, **kw
    )


class TestCut(unittest.TestCase):
    """
    Removed gates: a mainnet deployment needs no typed confirmation and no re-arming.
    """

    def test_a_mainnet_manifest_without_the_confirmation_flag_is_valid(self) -> None:
        doc = manifest.validate_manifest(make_manifest(environment="mainnet"))
        self.assertEqual(doc["environment"], "mainnet")
        self.assertTrue(doc["strategy"]["places_orders"])

    def test_the_gate_loads_a_mainnet_orders_deployment_whatever_armed_says(self) -> None:
        live = dep(1, environment="mainnet")
        self.assertTrue(live["strategy"]["places_orders"] and not live["dry_run"])
        for armed in (True, False):
            state, notice = settings.gate_deployment(
                live, environment="mainnet", credentials_present=True, paper=False, armed=armed
            )
            self.assertEqual((state, notice), (settings.GATE_LOADED, None))
        state, _ = settings.gate_deployment(  # armed is optional now
            live, environment="mainnet", credentials_present=True, paper=False
        )
        self.assertEqual(state, settings.GATE_LOADED)

    def test_the_paused_state_is_never_returned(self) -> None:
        for env in ("demo", "testnet", "mainnet"):
            for armed in (True, False):
                for dry in (True, False):
                    state, _ = settings.gate_deployment(
                        dep(1, environment=env, dry_run=dry),
                        environment=env,
                        credentials_present=True,
                        paper=env == "demo",
                        armed=armed,
                    )
                    self.assertNotEqual(state, settings.GATE_PAUSED)

    def test_a_single_engine_cold_start_loads_a_mainnet_deployment(self) -> None:
        doc = manifest.validate_manifest(make_manifest(environment="mainnet"))
        cfg = mainnet_cfg(GATE, deployment=doc)  # no `armed`
        self.assertTrue(cfg.deployment_active and cfg.orders_enabled)
        self.assertFalse(cfg.deployment_paused)


@unittest.skipUnless(base.HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestRestartOfTheMainnetNode(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def mainnet(self, n: int, coin: str) -> dict[str, Any]:
        doc = probe_manifest(n, coin)
        doc.update(environment="mainnet", dry_run=False)
        return doc

    def start(self, *docs: dict[str, Any]) -> dict[str, Any]:
        for doc in docs:
            manifest.write_deployment(self.dir, doc)
        entries = manifest.read_deployments(self.dir)
        cfg = mainnet_cfg(GATE, deployments=[e.manifest for e in entries if e.manifest])
        # a cold start: nothing is armed, as after a crash or a container restart
        started = run_node.prepare_multi(cfg, entries, set(), deploy_dir=str(self.dir))
        return {i.entry.deployment_id: i for i in started}

    def test_every_mainnet_deployment_runs_again_by_itself_after_a_cold_start(self) -> None:
        started = self.start(self.mainnet(1, BTC), self.mainnet(2, ETH))
        for key, item in started.items():
            self.assertEqual(item.state, settings.GATE_LOADED, key)
            self.assertIsNotNone(item.strategy)
            self.assertFalse(item.strategy._isolation.killing)

    def test_a_deployment_the_owner_stopped_stays_stopped(self) -> None:
        # a stop removes the manifest file: a node that starts later finds nothing to run
        manifest.write_deployment(self.dir, self.mainnet(1, BTC))
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        self.assertEqual(self.start(), {})

    def test_a_deployment_the_kill_switch_stopped_stays_stopped(self) -> None:
        # the node went down in the middle of a kill: the strategy is built with its entries refused
        # (the engine's first tick finishes the kill, see test_isolation_node), never free to trade
        doc = self.mainnet(1, BTC)
        manifest.write_deployment(self.dir, doc)
        manifest.write_kill_request(
            self.dir, doc["deployment_id"], "kill-0001-aaaa", "2026-11-06T10:00:00Z", "test"
        )
        started = self.start()
        item = started[doc["deployment_id"]]
        self.assertTrue(item.strategy._isolation.killing)


class TestSizeCheckCapability(unittest.TestCase):
    """
    B3: the node says it has its own size check, and only when it can (the multi engine).
    """

    def status(self, engine: str | None, env: dict[str, str] | None = None) -> list[str]:
        child = {"engine": engine} if engine else None
        return node_status.build_status(env or {}, child, {"state": "running"}, now=1.0)[
            "capabilities"
        ]

    def test_a_multi_engine_node_lists_order_limits(self) -> None:
        self.assertIn("order_limits", self.status("multi"))
        self.assertIn("order_limits", self.status(None, {"DEPLOYMENT_ENGINE": "multi"}))

    def test_a_single_engine_node_does_not(self) -> None:
        self.assertNotIn("order_limits", self.status("single"))
        self.assertNotIn("order_limits", self.status(None))
        self.assertEqual(self.status("single"), ["timeframe_blocks", "extra_feeds"])


class TestSingleEngineOnARealNode(unittest.TestCase):
    """
    N7: a node pinned to a real environment never runs an order-placing strategy on the single engine
    (it has no size check there), whatever the arming says.
    """

    def load(self, pin: str, **doc: Any) -> Any:
        manifest_doc = manifest.validate_manifest(make_manifest(environment=pin, **doc))
        env = {"NODE_ENVIRONMENT": pin, **(GATE if pin == "mainnet" else {})}
        return settings.load_settings(
            env,
            runtime=runtime_doc(pin),
            stored_credentials=creds(pin),
            deployment=manifest_doc,
        )

    def test_a_pinned_real_node_refuses_an_order_manifest_on_the_single_engine(self) -> None:
        for pin in ("mainnet", "testnet"):
            cfg = self.load(pin)
            self.assertFalse(cfg.deployment_active, pin)
            self.assertFalse(cfg.orders_enabled, pin)
            self.assertIn("multi engine only", cfg.deployment_notice or "", pin)

    def test_a_dry_run_and_the_paper_node_are_not_affected(self) -> None:
        self.assertTrue(self.load("mainnet", dry_run=True).deployment_active)
        paper = settings.load_settings(
            {"NODE_ENVIRONMENT": "demo"},
            runtime=runtime_doc("demo"),
            deployment=manifest.validate_manifest(make_manifest(environment="demo")),
        )
        self.assertTrue(paper.deployment_active)


class TestKept(unittest.TestCase):
    """
    What must still refuse after the cuts.
    """

    def test_mainnet_without_the_env_line_runs_data_only_and_never_uses_the_keys(self) -> None:
        cfg = mainnet_cfg({})  # keys saved, BYBIT_MAINNET_CONFIRM missing
        self.assertIsNone(cfg.credentials)
        self.assertIn("BYBIT_MAINNET_CONFIRM is not set", cfg.mode_notice or "")
        self.assertIn("data-only", cfg.mode_notice or "")
        wrong = mainnet_cfg({"BYBIT_MAINNET_CONFIRM": "yes"})
        self.assertIsNone(wrong.credentials)
        with_line = mainnet_cfg(GATE)
        self.assertIsNotNone(with_line.credentials)

    def test_with_the_env_line_but_no_keys_an_orders_deployment_is_not_loaded(self) -> None:
        state, notice = settings.gate_deployment(
            dep(1, environment="mainnet"),
            environment="mainnet",
            credentials_present=False,
            paper=False,
        )
        self.assertEqual(state, settings.GATE_ERROR)
        self.assertIn("no API keys for MAINNET", notice or "")

    def test_a_deployment_of_another_environment_is_not_loaded(self) -> None:
        state, notice = settings.gate_deployment(
            dep(1, environment="mainnet"),
            environment="demo",
            credentials_present=True,
            paper=True,
        )
        self.assertEqual(state, settings.GATE_ERROR)
        self.assertIn("deployment targets MAINNET", notice or "")

    def test_the_multi_engine_needs_the_platform_settings(self) -> None:
        state, _ = settings.gate_deployment(
            dep(1, environment="mainnet"),
            environment="mainnet",
            credentials_present=True,
            paper=False,
            platform_mode=False,
        )
        self.assertEqual(state, settings.GATE_ERROR)

    def test_an_orders_manifest_must_carry_both_size_limits_also_on_mainnet(self) -> None:
        for field in ("max_order_notional", "max_position_qty"):
            doc = make_manifest(environment="mainnet")
            doc["risk"][field] = None
            with self.assertRaises(manifest.ManifestError, msg=field):
                manifest.validate_manifest(doc)

    def test_the_code_hash_is_checked_for_a_mainnet_manifest(self) -> None:
        doc = make_manifest(environment="mainnet")
        doc["strategy"]["module_source"] += "\n# changed after the hash was taken\n"
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_manifest(doc)


if __name__ == "__main__":
    unittest.main()
