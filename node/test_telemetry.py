"""
Patch 4.2 + 4.3 on the node: the `STRATEGY_TELEMETRY` switch and a compiled golden publishing its
telemetry on a REAL rc9 `LiveNode` (SANDBOX, in-process message bus, no network).

* `telemetry_enabled` / `strategy_options`: unset = ON in Demo (paper) and OFF on testnet / mainnet,
  `true` / `false` override for every environment, junk is ignored.
* A golden strategy built the node's way (`deployment.create_strategy`, guarded imports, the options
  `strategy_options` makes) publishes `meta` + one `bar` message per processed bar with
  `publish_signal`, a second strategy on the same bus receives them (`subscribe_signal`); the rate cap
  (a bar message at most every 100 ms of clock time) drops a burst and counts it.
* OFF (mainnet default, `false`): nothing is published, the strategy has no emission to run.
* A module compiled before v25 ignores the `telemetry` option (its `create_strategy` filters it out).

The Redis side (the bus streaming `data.Signal<Name>` to a stream the dashboard reads) was checked
against a real Redis; `dashboard/fixtures/live_telemetry.json` holds what it returned.

Run in the node image (never inside the live node container):
`docker run --rm --network none -v "$PWD:/repo:ro" -e GOLDEN_DIR=/repo/platform/golden -w /repo/node \
 ghcr.io/alertx1978/zevs-node:1.0.0 python -m unittest test_telemetry`
"""

from __future__ import annotations

import asyncio
import gc
import importlib.util
import json
import os
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from test_deployment_controller import wait_until
from test_platform import make_manifest

import deployment as platform_deployment

HAVE_NAUTILUS = importlib.util.find_spec("nautilus_trader") is not None
GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/golden"))

if HAVE_NAUTILUS:
    from nautilus_trader.common import Environment
    from nautilus_trader.config import StrategyConfig
    from nautilus_trader.live import LiveExecutionEngineConfig, LiveNode, LiveNodeConfig
    from nautilus_trader.model import Bar, BarType, Price, Quantity, TraderId
    from nautilus_trader.trading import Strategy

    class ListenerConfig(StrategyConfig):
        pass

    class Listener(Strategy):
        """
        Another strategy on the same message bus: it receives the telemetry signals.
        """

        def __init__(self, config: Any) -> None:
            super().__init__(config)
            self.got: list[tuple[str, str]] = []

        def on_start(self) -> None:
            self.subscribe_signal("tlm")

        def on_signal(self, signal: Any) -> None:
            self.got.append((signal.name, signal.value))


class TestSwitch(unittest.TestCase):
    def test_default_is_on_in_demo_only(self) -> None:
        self.assertTrue(platform_deployment.telemetry_enabled("demo", {}))
        self.assertFalse(platform_deployment.telemetry_enabled("testnet", {}))
        self.assertFalse(platform_deployment.telemetry_enabled("mainnet", {}))
        self.assertFalse(platform_deployment.telemetry_enabled(None, {}))
        self.assertTrue(platform_deployment.telemetry_enabled("demo", {"STRATEGY_TELEMETRY": ""}))

    def test_explicit_values_override_every_environment(self) -> None:
        for value in ("true", "TRUE", " 1 ", "yes", "on"):
            for environment in ("demo", "testnet", "mainnet"):
                env = {"STRATEGY_TELEMETRY": value}
                self.assertTrue(platform_deployment.telemetry_enabled(environment, env), value)
        for value in ("false", "0", "no", "OFF"):
            for environment in ("demo", "testnet", "mainnet"):
                env = {"STRATEGY_TELEMETRY": value}
                self.assertFalse(platform_deployment.telemetry_enabled(environment, env), value)

    def test_junk_falls_back_to_the_default(self) -> None:
        env = {"STRATEGY_TELEMETRY": "maybe"}
        self.assertTrue(platform_deployment.telemetry_enabled("demo", env))
        self.assertFalse(platform_deployment.telemetry_enabled("mainnet", env))

    def test_the_process_environment_is_used_by_default(self) -> None:
        with mock.patch.dict(os.environ, {"STRATEGY_TELEMETRY": "true"}):
            self.assertTrue(platform_deployment.telemetry_enabled("mainnet"))
        with mock.patch.dict(os.environ, {"STRATEGY_TELEMETRY": "false"}):
            self.assertFalse(platform_deployment.telemetry_enabled("demo"))

    def test_the_supervisor_hands_the_switch_to_the_node_process(self) -> None:
        import supervisor

        # the child's environment is an allowlist; `STRATEGY_` is one of its prefixes (compose passes the variable on)
        self.assertTrue("STRATEGY_TELEMETRY".startswith(supervisor.CHILD_ENV_PREFIXES))

    def test_strategy_options_carry_it(self) -> None:
        for environment, expected in (("demo", True), ("testnet", False), ("mainnet", False)):
            doc = make_manifest(environment=environment)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("STRATEGY_TELEMETRY", None)
                self.assertIs(platform_deployment.strategy_options(doc)["telemetry"], expected)
        doc = make_manifest(environment="mainnet")
        with mock.patch.dict(os.environ, {"STRATEGY_TELEMETRY": "true"}):
            self.assertTrue(platform_deployment.strategy_options(doc)["telemetry"])


def bar_of(doc: dict[str, Any], k: int) -> Any:
    ts = 1_700_000_000_000_000_000 + (k + 1) * 60_000_000_000
    return Bar(
        BarType.from_str(doc["bar_type"]),
        Price(100, 2),
        Price(110, 2),
        Price(90, 2),
        Price(100 + (k % 7), 2),
        Quantity(10, 3),
        ts,
        ts,
    )


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestOnARealNode(unittest.IsolatedAsyncioTestCase):
    def golden(self, environment: str, *, source: str | None = None) -> dict[str, Any]:
        path = GOLDEN / "ema_cross.py"
        if not path.exists():
            self.skipTest("the golden modules are not mounted")
        doc = make_manifest(
            source=source or path.read_text(), dry_run=True, environment=environment
        )
        doc["strategy"]["graph_sha256"] = ""
        return doc

    def build_node(self, tag: str) -> Any:
        return LiveNode.build(
            "TEST",
            LiveNodeConfig(
                trader_id=TraderId(tag),
                environment=Environment.SANDBOX,
                exec_engine=LiveExecutionEngineConfig(reconciliation=False),
                timeout_connection_secs=0,
                timeout_reconciliation_secs=0,
                timeout_portfolio_secs=0,
                timeout_disconnection_secs=0,
                delay_post_stop_secs=0,
                timeout_shutdown_secs=0,
            ),
        )

    async def run_bars(
        self, doc: dict[str, Any], tag: str, bars: int, gap: float, env: dict[str, str]
    ) -> tuple[Any, list[tuple[str, str]]]:
        """
        Build the strategy the node's way, run it on a real node next to a listener and feed it
        `bars` closed bars from the loop thread, `gap` seconds apart.
        """
        reasons: list[str] = []
        node = self.build_node(tag)
        with mock.patch.dict(os.environ, env):
            os.environ.pop("STRATEGY_TELEMETRY", None) if "STRATEGY_TELEMETRY" not in env else None
            strategy = platform_deployment.create_strategy(
                doc, start_guard=True, cache_only=True, on_start_failure=reasons.append
            )
        listener = Listener(ListenerConfig())
        node.add_strategy(listener)
        node.add_strategy(strategy)
        handle = node.handle()
        task = asyncio.create_task(node.run_async())
        try:
            await wait_until(lambda: reasons)  # no instrument in a SANDBOX node: the guard refuses
            for k in range(bars):
                strategy._process(bar_of(doc, k), True)
                await asyncio.sleep(gap)
            await asyncio.sleep(0.3)
        finally:
            handle.stop()
            await asyncio.wait_for(task, 30)
            node.dispose()
        platform_deployment.START_FAILURES.clear()
        got = list(listener.got)
        gc.collect()
        return strategy, got

    async def test_demo_publishes_meta_and_one_message_per_bar(self) -> None:
        strategy, got = await self.run_bars(self.golden("demo"), "TESTER-070", 10, 0.13, {})
        self.assertTrue(strategy._tele_on)
        self.assertEqual({name for name, _ in got}, {"tlm"})
        messages = [json.loads(text) for _, text in got]
        self.assertEqual([m["k"] for m in messages].count("meta"), 1)
        bars = [m for m in messages if m["k"] == "bar"]
        self.assertEqual(len(bars), 10)
        self.assertEqual([m["n"] for m in bars], list(range(1, 11)))
        self.assertTrue(all(m["s"] == "GraphStrategy-001" for m in bars))
        self.assertEqual(bars[0]["t"], 1_700_000_060)
        self.assertEqual(set(bars[0]["x"]), {"2.value", "3.value", "4.value", "5.out", "7.out"})
        self.assertEqual(strategy._tele_err, 0)
        self.assertTrue(all(len(text) < 8192 and text.isascii() for _, text in got))

    async def test_a_burst_is_rate_capped_and_counted(self) -> None:
        strategy, got = await self.run_bars(self.golden("demo"), "TESTER-071", 30, 0.0, {})
        bars = [json.loads(t) for _, t in got if json.loads(t)["k"] == "bar"]
        self.assertGreaterEqual(len(bars), 1)
        self.assertLess(len(bars), 30)  # 30 bars in a few milliseconds: the 100 ms cap dropped most
        self.assertEqual(strategy._tele_drop + len(bars), 30)

    async def test_mainnet_default_is_off(self) -> None:
        strategy, got = await self.run_bars(self.golden("mainnet"), "TESTER-072", 5, 0.12, {})
        self.assertFalse(strategy._tele_on)
        self.assertEqual(got, [])

    async def test_mainnet_can_be_switched_on_and_demo_off(self) -> None:
        strategy, got = await self.run_bars(
            self.golden("mainnet"), "TESTER-073", 4, 0.12, {"STRATEGY_TELEMETRY": "true"}
        )
        self.assertTrue(strategy._tele_on)
        self.assertEqual(len([1 for _, t in got if json.loads(t)["k"] == "bar"]), 4)
        strategy, got = await self.run_bars(
            self.golden("demo"), "TESTER-074", 4, 0.12, {"STRATEGY_TELEMETRY": "false"}
        )
        self.assertFalse(strategy._tele_on)
        self.assertEqual(got, [])

    async def test_a_module_from_before_v25_ignores_the_option(self) -> None:
        path = GOLDEN / "ema_cross.py"
        if not path.exists():
            self.skipTest("the golden modules are not mounted")
        old = (
            path.read_text()
            .replace('        "telemetry",\n', "")
            .replace("COMPILER_VERSION = 25", "COMPILER_VERSION = 24")
        )
        self.assertNotIn('"telemetry"', old)
        doc = self.golden("demo", source=old)
        self.assertTrue(platform_deployment.strategy_options(doc)["telemetry"])
        strategy = platform_deployment.create_strategy(doc)  # builds: the unknown option is dropped
        self.assertFalse(strategy._tele_on)  # the option never reached the config


if __name__ == "__main__":
    unittest.main()
