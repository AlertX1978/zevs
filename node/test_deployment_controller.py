"""
Integration tests of the multi-deployment engine on a REAL rc9 `LiveNode` (Patch 3.0): they prove that
strategies can be added to, and removed from, a node that is already running, through
`nautilus_trader.trading.Controller`, that every Strategy call happens on the event-loop thread, and
that failures stay isolated. No exchange and no network: the node is a SANDBOX node without clients, so
a probe strategy that needs no instrument stays running. They are skipped on a host without Nautilus.

Run in the node image (never inside the live node container):
`docker run --rm --network none -v "$PWD/node:/app:ro" -v "$PWD/platform/golden:/golden:ro" -w /app \
 ghcr.io/alertx1978/zevs-node:1.0.0 python -m unittest test_deployment_controller`
"""

from __future__ import annotations

import asyncio
import gc
import importlib.util
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import strategy_state
from test_deployment_engine import BTC, ETH, SOL, dep, open_gate
from test_platform import make_manifest

import manifest
import settings

HAVE_NAUTILUS = importlib.util.find_spec("nautilus_trader") is not None
if HAVE_NAUTILUS:
    import deployment_controller
    import deployment_engine
    from nautilus_trader.common import Environment
    from nautilus_trader.live import LiveExecutionEngineConfig, LiveNode, LiveNodeConfig
    from nautilus_trader.model import StrategyId, TraderId
    from nautilus_trader.trading import ImportableControllerConfig, ImportableStrategyConfig

    import deployment as platform_deployment

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/golden"))

PROBE = """
from __future__ import annotations

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model import InstrumentId, StrategyId
from nautilus_trader.trading import Strategy

COMPILER_VERSION = 24
GRAPH_SHA256 = "g" * 64
FAIL_ON_START = @FAIL@


class ProbeConfig(StrategyConfig):
    def __new__(cls, *args, **kwargs):
        slot = kwargs.get("slot")
        ids = {}
        if slot is not None:
            ids = {"strategy_id": StrategyId("GraphStrategy-" + slot), "order_id_tag": slot}
        return super().__new__(
            cls,
            external_order_instrument_ids=[InstrumentId.from_str(kwargs["instrument_id"])],
            **ids,
        )

    def __init__(self, *, instrument_id, bar_type, slot=None, **_kwargs):
        super().__init__()
        self.instrument_id = instrument_id
        self.bar_type = bar_type
        self.slot = slot


class GraphStrategy(Strategy):
    def on_start(self):
        if FAIL_ON_START:
            raise RuntimeError("probe refuses to start")
        self.log.info("probe started")

    def on_stop(self):
        self.log.info("probe stopped")


def create_strategy(instrument_id, bar_type, options):
    return GraphStrategy(ProbeConfig(instrument_id=instrument_id, bar_type=bar_type, slot=options.get("slot")))
"""


def probe_manifest(
    n: int, instrument: str, *, fail: bool = False, replaces: str | None = None
) -> dict[str, Any]:
    source = PROBE.replace("@FAIL@", "True" if fail else "False")
    extra = {"replaces": replaces} if replaces else {}
    return dep(n, instrument, source=source, dry_run=True, **extra)


def probe_multi(n: int, coins: tuple[str, ...]) -> dict[str, Any]:
    """
    A probe deployment on several coins (Patch 3.1): the first coin is the top-level instrument.
    """
    m = probe_manifest(n, coins[0])
    m["instruments"] = [
        {"instrument_id": c, "bar_type": f"{c}-1-MINUTE-LAST-EXTERNAL", "max_position_qty": 1.0}
        for c in coins
    ]
    return m


def wait_until(predicate: Any, timeout: float = 15.0) -> Any:
    async def run() -> Any:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            value = predicate()
            if value:
                return value
            await asyncio.sleep(0.05)
        raise AssertionError("timed out waiting for the controller")

    return run()


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestControllerOnARealNode(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.published: list[tuple[Any, Any, Any]] = []
        cfg = SimpleNamespace(
            paper=False,
            environment="testnet",
            product_types=("LINEAR",),
            data_product_types=("LINEAR",),
            second_instruments=(),
            trader_id="TESTER-030",
            redis_host="127.0.0.1",
            redis_port=1,
            redis_password=None,
            paper_leverage=1,
        )
        self.context = deployment_controller.Context(
            cfg=cfg,
            deploy_dir=str(self.dir),
            gate=open_gate,
            publish=lambda r, a, x: self.published.append((r, a, x)),
            poll_secs=0.1,
            require_instrument=False,  # the probe needs no instrument; one test turns it on
        )
        deployment_controller.install(self.context)
        self.addCleanup(deployment_controller.install, None)
        self.node = LiveNode.build(
            "TEST",
            LiveNodeConfig(
                trader_id=TraderId("TESTER-030"),
                environment=Environment.SANDBOX,
                exec_engine=LiveExecutionEngineConfig(reconciliation=False),
                controller=ImportableControllerConfig(
                    controller_path=deployment_controller.CONTROLLER_PATH,
                    config_path=deployment_controller.CONTROLLER_CONFIG_PATH,
                    config={"actor_id": "DEPLOYMENT_CONTROLLER-001"},
                ),
                timeout_connection_secs=0,
                timeout_reconciliation_secs=0,
                timeout_portfolio_secs=0,
                timeout_disconnection_secs=0,
                delay_post_stop_secs=0,
                timeout_shutdown_secs=0,
            ),
        )
        self.handle = self.node.handle()
        self.task = asyncio.create_task(self.node.run_async())
        self.engine: deployment_engine.Engine = await wait_until(lambda: self.context.engine)
        self.loop_thread = threading.get_ident()
        self.threads: dict[str, set[int]] = {}
        host = self.engine.host
        for name in ("build", "begin_prep", "start", "stop"):
            original = getattr(host, name)

            def wrapped(*a: Any, _n: str = name, _o: Any = original, **kw: Any) -> Any:
                self.threads.setdefault(_n, set()).add(threading.get_ident())
                return _o(*a, **kw)

            setattr(host, name, wrapped)

    async def asyncTearDown(self) -> None:
        self.handle.stop()
        await asyncio.wait_for(self.task, 30)
        self.node.dispose()
        # rc9 allows one LiveNode per thread: drop every reference so the next test can build its own
        self.node = self.handle = self.engine = self.task = self.context = None
        gc.collect()

    def item(self, n: int, instrument: str = BTC) -> Any:
        return self.engine.items.get(dep(n, instrument)["deployment_id"])

    def loaded(self, n: int, instrument: str = BTC) -> Any:
        item = self.item(n, instrument)
        return item if item is not None and item.state == deployment_engine.STATE_LOADED else None

    def loaded_key(self, key: str) -> Any:
        item = self.engine.items.get(key)
        return item if item is not None and item.state == deployment_engine.STATE_LOADED else None

    async def test_strategies_are_added_and_removed_while_the_node_runs(self) -> None:
        manifest.write_deployment(self.dir, probe_manifest(1, BTC))
        first = await wait_until(lambda: self.loaded(1))
        slot_btc = manifest.slot_for(BTC)
        self.assertEqual(first.strategy_id, f"GraphStrategy-{slot_btc}")
        self.assertTrue(first.strategy.is_running())
        self.assertEqual(str(first.strategy.config.order_id_tag), slot_btc)

        manifest.write_deployment(self.dir, probe_manifest(2, ETH))
        second = await wait_until(lambda: self.loaded(2, ETH))
        self.assertEqual(second.strategy_id, f"GraphStrategy-{manifest.slot_for(ETH)}")
        self.assertNotEqual(first.strategy_id, second.strategy_id)
        self.assertTrue(first.strategy.is_running() and second.strategy.is_running())

        # remove one: only that strategy stops and is disposed, the other keeps running
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        await wait_until(lambda: self.item(1) is None)
        self.assertTrue(first.strategy.is_disposed())
        self.assertTrue(second.strategy.is_running())

        # the same coin again (a new deployment) is added under the same stable id
        manifest.write_deployment(self.dir, probe_manifest(3, BTC))
        third = await wait_until(lambda: self.loaded(3))
        self.assertEqual(third.strategy_id, first.strategy_id)
        self.assertTrue(third.strategy.is_running())

        # published status: one record per deployment with its Nautilus strategy id
        records = {r["id"]: r for r in self.published[-1][0]}
        self.assertEqual(
            {r["nautilus_strategy_id"] for r in records.values()},
            {f"GraphStrategy-{slot_btc}", f"GraphStrategy-{manifest.slot_for(ETH)}"},
        )

    async def test_a_two_coin_deployment_runs_two_instances_and_its_removal_removes_both(
        self,
    ) -> None:
        manifest.write_deployment(self.dir, probe_multi(1, (BTC, ETH)))
        parent = dep(1)["deployment_id"]
        keys = {c: manifest.instance_key(parent, manifest.slot_for(c)) for c in (BTC, ETH)}
        btc = await wait_until(
            lambda: self.engine.items.get(keys[BTC]) and self.loaded_key(keys[BTC])
        )
        eth = await wait_until(lambda: self.loaded_key(keys[ETH]))
        # two strategies of one deployment: own id, own instrument claim, own D7 state id
        self.assertEqual(btc.strategy_id, f"GraphStrategy-{manifest.slot_for(BTC)}")
        self.assertEqual(eth.strategy_id, f"GraphStrategy-{manifest.slot_for(ETH)}")
        self.assertTrue(btc.strategy.is_running() and eth.strategy.is_running())
        self.assertNotEqual(btc.manifest["state_id"], eth.manifest["state_id"])
        self.assertEqual(btc.manifest["instrument_id"], BTC)
        self.assertEqual(eth.manifest["instrument_id"], ETH)
        records = [r for r in self.published[-1][0] if r["deployment_id"] == parent]
        self.assertEqual({r["instrument_id"] for r in records}, {BTC, ETH})
        self.assertTrue(all(r["instance"] for r in records))
        # another deployment on one of the coins is refused by the node itself, whichever order
        manifest.write_deployment(self.dir, probe_manifest(2, ETH))
        refused = await wait_until(lambda: self.item(2, ETH))
        self.assertEqual(refused.state, deployment_engine.STATE_ERROR)
        self.assertIn("already used", refused.error or "")
        self.assertTrue(eth.strategy.is_running())
        # removing the deployment removes both instances (stop, dispose) and frees both coins
        manifest.remove_deployment(self.dir, parent)
        await wait_until(
            lambda: keys[BTC] not in self.engine.items and keys[ETH] not in self.engine.items
        )
        self.assertTrue(btc.strategy.is_disposed() and eth.strategy.is_disposed())
        self.assertEqual(self.threads["stop"], {self.loop_thread})
        self.assertEqual(self.threads["start"], {self.loop_thread})

    def golden_deployment(
        self, n: int, instrument: str, golden: str, **overrides: Any
    ) -> dict[str, Any]:
        """
        A deployment of a COMPILED golden module (dry run). The sandbox node has no instruments, so
        the module's "instrument not in the cache -> stop" guard (which the Controller normally
        pre-empts with its own check) is switched off in this copy of the source.
        """
        path = GOLDEN / f"{golden}.py"
        if not path.exists():
            self.skipTest("the golden modules are not mounted")
        source = path.read_text().replace(
            "if self.cache.instrument(self._instrument_id) is None:", "if False:", 1
        )
        m = dep(n, instrument, source=source, dry_run=True, **overrides)
        m["strategy"]["graph_sha256"] = ""
        return m

    async def test_the_same_compiled_strategy_runs_twice_with_different_inputs(self) -> None:
        # Patch 3.2: ONE compiled module (one code hash), two deployments, two coins, two input sets
        first = self.golden_deployment(1, BTC, "input_params", inputs={"fast": 5, "slow": 30})
        second = self.golden_deployment(2, ETH, "input_params", inputs={"fast": 12, "stop": 3.0})
        self.assertEqual(first["strategy"]["module_sha256"], second["strategy"]["module_sha256"])
        manifest.write_deployment(self.dir, first)
        manifest.write_deployment(self.dir, second)
        a = await wait_until(lambda: self.loaded(1))
        b = await wait_until(lambda: self.loaded(2, ETH))
        # two strategies of their own: ids, instruments and each deployment's own input values
        self.assertEqual(a.strategy_id, f"GraphStrategy-{manifest.slot_for(BTC)}")
        self.assertEqual(b.strategy_id, f"GraphStrategy-{manifest.slot_for(ETH)}")
        self.assertTrue(a.strategy.is_running() and b.strategy.is_running())
        self.assertIsNot(a.strategy, b.strategy)
        # the generated module keeps the validated inputs in _v2 (fast), _v6 (slow), _v12 (stop)
        self.assertEqual((a.strategy._v2, a.strategy._v6, a.strategy._v12), (5.0, 30.0, 1.5))
        self.assertEqual((b.strategy._v2, b.strategy._v6, b.strategy._v12), (12.0, 21.0, 3.0))
        self.assertEqual(
            self.engine.items[dep(1)["deployment_id"]].manifest["inputs"],
            {"fast": 5.0, "slow": 30.0},
        )
        # the status record tells the two deployments apart by their inputs
        records = {r["deployment_id"]: r for r in self.published[-1][0]}
        self.assertEqual(records[dep(1)["deployment_id"]]["inputs"], {"fast": 5.0, "slow": 30.0})
        self.assertEqual(records[dep(2)["deployment_id"]]["inputs"], {"fast": 12.0, "stop": 3.0})
        # removing one leaves the other running and untouched; its coin is free again
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        await wait_until(lambda: dep(1)["deployment_id"] not in self.engine.items)
        self.assertTrue(a.strategy.is_disposed())
        self.assertTrue(b.strategy.is_running())
        self.assertEqual(b.strategy._v2, 12.0)
        # the same module and the same inputs again on the freed coin, next to the survivor
        third = self.golden_deployment(3, BTC, "input_params", inputs={"fast": 5, "slow": 30})
        manifest.write_deployment(self.dir, third)
        c = await wait_until(lambda: self.loaded(3))
        self.assertTrue(c.strategy.is_running() and b.strategy.is_running())
        self.assertEqual(self.threads["start"], {self.loop_thread})
        self.assertEqual(self.threads["stop"], {self.loop_thread})

    async def test_two_deployments_of_one_compiled_strategy_keep_separate_state(self) -> None:
        # D7 + Patch 3.2: a stateful compiled module deployed twice; each deployment saves under its
        # own key (its own state id), so neither can restore or overwrite the other's state
        store: dict[str, str] = {}
        with (
            mock.patch.object(
                strategy_state.redis_min, "get_text", lambda *a, **k: store.get(a[3])
            ),
            mock.patch.object(
                strategy_state.redis_min,
                "set_with_ttl",
                lambda host, port, password, key, text, ttl: store.__setitem__(key, text),
            ),
        ):
            manifest.write_deployment(self.dir, self.golden_deployment(1, BTC, "exec_max_trades"))
            manifest.write_deployment(self.dir, self.golden_deployment(2, ETH, "exec_max_trades"))
            a = await wait_until(lambda: self.loaded(1))
            b = await wait_until(lambda: self.loaded(2, ETH))
            self.assertIsNotNone(a.saver)
            self.assertIsNotNone(b.saver)
            self.assertNotEqual(a.saver.key, b.saver.key)
            self.assertTrue(a.saver.key.endswith(dep(1)["deployment_id"]))
            self.assertTrue(b.saver.key.endswith(dep(2)["deployment_id"]))
            ts = 1_700_000_000_000_000_000
            a.strategy._pst_snap = (ts, ((None, 1, -2.5, None),))
            b.strategy._pst_snap = (ts, ((None, 7, 4.0, None),))
            self.assertTrue(a.saver.save() and b.saver.save())
            self.assertEqual(set(store), {a.saver.key, b.saver.key})
            self.assertIn("-2.5", store[a.saver.key])
            self.assertIn("4.0", store[b.saver.key])
            self.assertNotIn("4.0", store[a.saver.key])
            # removing deployment 1 writes its final snapshot; deployment 2's key and strategy stay
            before = store[b.saver.key]
            manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
            await wait_until(lambda: dep(1)["deployment_id"] not in self.engine.items)
            self.assertTrue(b.strategy.is_running())
            self.assertEqual(store[b.saver.key], before)
            # the node's teardown does not stop savers: do it here (no saver thread may outlive the test)
            b.saver.stop()
            self.assertEqual(
                [t for t in threading.enumerate() if t.name == "strategy-state-saver"], []
            )

    async def test_replacing_a_deployment_swaps_the_strategy_without_touching_the_others(
        self,
    ) -> None:
        manifest.write_deployment(self.dir, probe_manifest(1, BTC))
        manifest.write_deployment(self.dir, probe_manifest(2, ETH))
        old = await wait_until(lambda: self.loaded(1))
        other = await wait_until(lambda: self.loaded(2, ETH))
        # flatten / resume: the new manifest is published first, then the old one removed
        manifest.write_deployment(
            self.dir, probe_manifest(4, BTC, replaces=dep(1)["deployment_id"])
        )
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        new = await wait_until(lambda: self.loaded(4))
        self.assertTrue(old.strategy.is_disposed())
        self.assertEqual(new.strategy_id, old.strategy_id)
        self.assertTrue(other.strategy.is_running())

    async def test_failures_are_isolated(self) -> None:
        folder = manifest.active_dir(self.dir)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "77777777-2222-3333-4444-555555555555.json").write_text("not json")
        manifest.write_deployment(self.dir, probe_manifest(1, BTC, fail=True))  # on_start raises
        manifest.write_deployment(self.dir, probe_manifest(2, ETH))
        await wait_until(lambda: self.loaded(2, ETH))
        failed = await wait_until(
            lambda: (
                (i := self.item(1)) is not None and i.state == deployment_engine.STATE_ERROR and i
            )
        )
        self.assertIn("failed to start", failed.error or "")
        self.assertEqual(
            self.engine.items["77777777-2222-3333-4444-555555555555"].state,
            deployment_engine.STATE_ERROR,
        )
        # the failed strategy was rolled back out of the node: its slot is free for a good deployment
        manifest.write_deployment(self.dir, probe_manifest(5, BTC))
        await wait_until(lambda: self.loaded(5))
        self.assertTrue(self.loaded(2, ETH).strategy.is_running())
        self.assertFalse(self.task.done())  # the node never stopped

    async def test_the_node_itself_refuses_a_second_strategy_on_a_coin(self) -> None:
        manifest.write_deployment(self.dir, probe_manifest(1, BTC))
        await wait_until(lambda: self.loaded(1))
        host = self.engine.host
        intruder = manifest.validate_manifest(probe_manifest(9, BTC))
        strategy, _saver = host.build(intruder)
        # the engine never does this (one slot, one strategy); the node's claim is the second wall
        with self.assertRaises(Exception) as ctx:
            host.start(intruder, strategy)
        self.assertTrue(
            "claim" in str(ctx.exception).lower() or "already" in str(ctx.exception).lower(),
            str(ctx.exception),
        )
        with self.assertRaises(Exception):  # rolled back: not registered any more
            host.controller.remove_strategy(StrategyId(f"GraphStrategy-{manifest.slot_for(BTC)}x"))
        self.assertTrue(self.loaded(1).strategy.is_running())

    async def test_every_strategy_and_trader_call_runs_on_the_event_loop_thread(self) -> None:
        manifest.write_deployment(self.dir, probe_manifest(1, BTC))
        await wait_until(lambda: self.loaded(1))
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        await wait_until(lambda: self.item(1) is None)
        self.assertEqual(set(self.threads), {"build", "begin_prep", "start", "stop"})
        for name, idents in self.threads.items():
            self.assertEqual(idents, {self.loop_thread}, name)

    async def test_the_compiled_strategy_takes_its_slot_id(self) -> None:
        path = GOLDEN / "ema_cross.py"
        if not path.exists():
            self.skipTest("the golden modules are not mounted")
        m = make_manifest(
            deployment_id=dep(1)["deployment_id"],
            created_at=dep(1)["created_at"],
            source=path.read_text(),
            dry_run=True,
        )
        m["strategy"]["graph_sha256"] = ""
        checked = manifest.validate_manifest(m)
        strategy = platform_deployment.create_strategy(checked, use_slot=True)
        slot = manifest.slot_for(BTC)
        self.assertEqual(str(strategy.config.strategy_id), f"GraphStrategy-{slot}")
        self.assertEqual(str(strategy.config.order_id_tag), slot)
        # without a slot (single engine, backtests) the config carries no strategy id: unchanged
        self.assertIsNone(platform_deployment.create_strategy(checked).config.strategy_id)
        # the Controller registers it under that id on the running node (not started: this node has
        # no instruments), and removes it again
        controller = self.engine.host.controller
        deployment_controller.PENDING["golden"] = strategy
        strategy_id = controller.create_strategy_from_config(
            ImportableStrategyConfig(
                strategy_path=deployment_controller.STRATEGY_PATH,
                config_path=deployment_controller.CONFIG_PATH,
                config={"token": "golden"},
            ),
            start=False,
        )
        self.assertEqual(str(strategy_id), f"GraphStrategy-{slot}")
        controller.remove_strategy(strategy_id)

    async def test_the_cleanup_pass_runs_for_each_added_instrument_before_its_strategy_starts(
        self,
    ) -> None:
        calls: list[tuple[tuple[str, ...], str | None]] = []

        def cleanup_more(instruments: Any, unchecked: Any = (), on_done: Any = None) -> int:
            item = next(i for i in self.engine.items.values() if i.instrument_id == instruments[0])
            calls.append((tuple(instruments), item.state))  # the strategy has not started yet
            return 0

        self.context.cleaner = SimpleNamespace(cleanup_more=cleanup_more)
        manifest.write_deployment(self.dir, probe_manifest(1, BTC))
        await wait_until(lambda: self.loaded(1))
        manifest.write_deployment(self.dir, probe_manifest(2, ETH))
        await wait_until(lambda: self.loaded(2, ETH))
        self.assertEqual(
            calls,
            [((BTC,), deployment_engine.STATE_LOADING), ((ETH,), deployment_engine.STATE_LOADING)],
        )

    async def test_a_conflicting_manifest_leaves_the_running_strategy_untouched(self) -> None:
        manifest.write_deployment(self.dir, probe_manifest(1, BTC))
        running = await wait_until(lambda: self.loaded(1))
        manifest.write_deployment(self.dir, probe_manifest(2, BTC))  # does not name the holder
        refused = await wait_until(
            lambda: (
                (i := self.item(2)) is not None and i.state == deployment_engine.STATE_ERROR and i
            )
        )
        self.assertIn("one deployment only", refused.error or "")
        self.assertTrue(running.strategy.is_running())
        self.assertIs(self.item(1), running)
        # one that names the holder swaps it
        manifest.write_deployment(
            self.dir, probe_manifest(3, BTC, replaces=dep(1)["deployment_id"])
        )
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        swapped = await wait_until(lambda: self.loaded(3))
        self.assertTrue(running.strategy.is_disposed())
        self.assertEqual(swapped.strategy_id, running.strategy_id)

    async def test_paper_deployments_keep_their_instrument_streamed(self) -> None:
        # the sandbox matches against live quotes: the Controller subscribes the instrument's quotes
        # (a node without data clients only logs; the call must not break the add)
        self.context.cfg.paper = True
        manifest.write_deployment(self.dir, probe_manifest(1, BTC))
        await wait_until(lambda: self.loaded(1))
        self.assertTrue(self.loaded(1).strategy.is_running())

    async def test_an_unknown_instrument_is_refused_with_a_clear_message(self) -> None:
        self.context.require_instrument = True
        manifest.write_deployment(self.dir, probe_manifest(1, SOL))
        failed = await wait_until(
            lambda: (
                (i := self.item(1, SOL)) is not None
                and i.state == deployment_engine.STATE_ERROR
                and i
            )
        )
        self.assertIn("not in the node's instrument cache", failed.error or "")


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestHostFacts(unittest.TestCase):
    """
    What the Controller's host checks before it hosts a deployment at runtime (no node needed).
    """

    def host(self, positions: list[Any], **cfg: Any) -> Any:
        base = {
            "product_types": ("LINEAR",),
            "data_product_types": ("LINEAR",),
            "second_instruments": (),
        }
        context = deployment_controller.Context(
            cfg=SimpleNamespace(**{**base, **cfg}),
            deploy_dir="/nonexistent",
            gate=open_gate,
            publish=lambda *a: None,
            risk_instruments=frozenset({BTC}),
        )
        controller = SimpleNamespace(cache=SimpleNamespace(positions_open=lambda **kw: positions))
        return deployment_controller.NodeHost(controller, context)

    def m(self, instrument: str = BTC, bar: str = "1-MINUTE-LAST-EXTERNAL") -> dict[str, Any]:
        doc = dep(1, instrument)
        doc["bar_type"] = f"{instrument}-{bar}"
        return manifest.validate_manifest(doc)

    def position(self, strategy_id: str) -> Any:
        return SimpleNamespace(strategy_id=strategy_id)

    def test_a_clean_instrument_is_hosted_without_a_restart(self) -> None:
        own = f"GraphStrategy-{manifest.slot_for(BTC)}"
        self.assertIsNone(self.host([]).node_change_reason(self.m()))
        self.assertIsNone(self.host([]).refusal_reason(self.m()))
        # the slot's own position (a redeploy on the same coin) is inherited: no restart
        self.assertIsNone(self.host([self.position(own)]).node_change_reason(self.m()))

    def test_a_foreign_position_refuses_the_deployment_instead_of_restarting_the_node(self) -> None:
        host = self.host([self.position("EXTERNAL")])
        reason = host.refusal_reason(self.m())
        self.assertIn("owned by EXTERNAL", reason or "")
        self.assertIn("close it", reason or "")
        self.assertIsNone(host.node_change_reason(self.m()))  # no restart path any more
        own = f"GraphStrategy-{manifest.slot_for(BTC)}"
        self.assertIsNone(self.host([self.position(own)]).refusal_reason(self.m()))

    def test_an_unloaded_product_or_unbuilt_second_candles_need_a_restart(self) -> None:
        spot = "BTCUSDT-SPOT.BYBIT"
        self.assertIn("SPOT product type", self.host([]).node_change_reason(self.m(spot)) or "")
        reason = self.host([]).node_change_reason(self.m(BTC, "5-SECOND-LAST-INTERNAL"))
        self.assertIn("second candles", reason or "")
        built = self.host([], second_instruments=(BTC,))
        self.assertIsNone(built.node_change_reason(self.m(BTC, "5-SECOND-LAST-INTERNAL")))

    def test_only_instruments_known_at_build_have_an_engine_level_notional_cap(self) -> None:
        host = self.host([])
        self.assertEqual(host.risk_cap(self.m(BTC)), deployment_engine.RISK_ENGINE_AND_CODE)
        self.assertEqual(host.risk_cap(self.m(ETH)), deployment_engine.RISK_CODE_ONLY)
        # a deployment that replaced a start-up one on the coin keeps the old engine cap: a larger
        # limit of its own is reported as such (the engine denies orders above the old cap)
        host.ctx.risk_caps = {BTC: 500.0}
        bigger = self.m(BTC)
        bigger["risk"]["max_order_notional"] = 900.0
        self.assertEqual(host.risk_cap(bigger), deployment_engine.RISK_ENGINE_LOWER)
        self.assertEqual(host.risk_cap(self.m(BTC)), deployment_engine.RISK_ENGINE_AND_CODE)


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestStartGuard(unittest.TestCase):
    """
    The guarded `on_start` of deployments registered before the node runs.
    """

    def setUp(self) -> None:
        platform_deployment.START_FAILURES.clear()
        self.addCleanup(platform_deployment.START_FAILURES.clear)

    def fake(self, positions: list[Any], raises: bool = False, known: bool = True) -> Any:
        calls: list[str] = []

        class Cls:
            def on_start(self) -> None:
                calls.append("original")
                if raises:
                    raise RuntimeError("boom")

        platform_deployment.guard_on_start(Cls, BTC)
        errors: list[str] = []
        obj = Cls()
        obj.strategy_id = "GraphStrategy-X"  # type: ignore[attr-defined]
        obj.cache = SimpleNamespace(  # type: ignore[attr-defined]
            positions_open=lambda **kw: positions,
            instrument=lambda _id: object() if known else None,
        )
        obj.log = SimpleNamespace(error=errors.append)  # type: ignore[attr-defined]
        return obj, calls, errors

    def test_a_foreign_position_stops_the_strategy_from_starting(self) -> None:
        obj, calls, errors = self.fake([SimpleNamespace(strategy_id="GraphStrategy-001")])
        obj.on_start()
        self.assertEqual(calls, [])
        self.assertIn("GraphStrategy-001", platform_deployment.START_FAILURES["GraphStrategy-X"])
        self.assertTrue(errors)

    def test_an_instrument_missing_from_the_cache_never_reaches_the_original_on_start(self) -> None:
        # the generated on_start calls self.stop() for it, which fails the whole node's start
        obj, calls, errors = self.fake([], known=False)
        obj.on_start()
        self.assertEqual(calls, [])
        self.assertIn(
            "not in the node's instrument cache",
            platform_deployment.START_FAILURES["GraphStrategy-X"],
        )
        self.assertTrue(errors)

    def test_an_own_position_or_none_starts_normally(self) -> None:
        obj, calls, _ = self.fake([SimpleNamespace(strategy_id="GraphStrategy-X")])
        obj.on_start()
        self.assertEqual(calls, ["original"])
        self.assertEqual(platform_deployment.START_FAILURES, {})

    def test_an_exception_in_on_start_is_recorded_not_raised(self) -> None:
        obj, calls, _ = self.fake([], raises=True)
        obj.on_start()  # must not raise: it would fail Trader.start_components for every deployment
        self.assertIn("boom", platform_deployment.START_FAILURES["GraphStrategy-X"])


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestCacheOnlyGuard(unittest.TestCase):
    """
    Patch D19: the single engine's guard checks ONLY the instrument cache.
    """

    def fake(self, *, known: bool, raises: bool = False, on_failure: Any = None) -> Any:
        calls: list[str] = []

        class Cls:
            def on_start(self) -> None:
                calls.append("original")
                if raises:
                    raise RuntimeError("boom")

        platform_deployment.guard_on_start(Cls, BTC, cache_only=True, on_failure=on_failure)
        obj = Cls()
        obj.strategy_id = "GraphStrategy-001"  # type: ignore[attr-defined]
        # a position owned by another strategy: the multi engine would refuse; the single one must not
        obj.cache = SimpleNamespace(  # type: ignore[attr-defined]
            positions_open=lambda **kw: [SimpleNamespace(strategy_id="GraphStrategy-X")],
            instrument=lambda _id: object() if known else None,
        )
        self.errors: list[str] = []
        obj.log = SimpleNamespace(error=self.errors.append)  # type: ignore[attr-defined]
        return obj, calls

    def setUp(self) -> None:
        platform_deployment.START_FAILURES.clear()
        self.addCleanup(platform_deployment.START_FAILURES.clear)

    def test_a_known_instrument_starts_as_before_whatever_positions_exist(self) -> None:
        obj, calls = self.fake(known=True)
        obj.on_start()
        self.assertEqual(calls, ["original"])
        self.assertEqual(platform_deployment.START_FAILURES, {})

    def test_an_exception_of_the_original_is_not_swallowed(self) -> None:
        obj, _ = self.fake(known=True, raises=True)
        with self.assertRaises(RuntimeError):
            obj.on_start()

    def test_an_unknown_instrument_is_refused_and_reported(self) -> None:
        reasons: list[str] = []
        obj, calls = self.fake(known=False, on_failure=reasons.append)
        obj.on_start()
        self.assertEqual(calls, [])
        self.assertEqual(len(reasons), 1)
        self.assertIn("not in the node's instrument cache", reasons[0])
        self.assertIn(BTC, reasons[0])
        self.assertEqual(platform_deployment.START_FAILURES["GraphStrategy-001"], reasons[0])
        self.assertTrue(self.errors)

    def test_a_reporting_failure_cannot_fail_the_start(self) -> None:
        def boom(_reason: str) -> None:
            raise OSError("disk full")

        obj, calls = self.fake(known=False, on_failure=boom)
        obj.on_start()  # must not raise
        self.assertEqual(calls, [])
        self.assertEqual(len(self.errors), 2)


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestSingleEngineWithAnUnknownInstrument(unittest.IsolatedAsyncioTestCase):
    """
    Patch D19: the single engine registers ONE strategy before the node runs. A compiled strategy calls
    `self.stop()` in `on_start` for a coin that is not in the cache; in the start-up path that used to
    fail `Trader.start_components` and the whole node.
    """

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

    def golden(self) -> dict[str, Any]:
        path = GOLDEN / "ema_cross.py"
        if not path.exists():
            self.skipTest("the golden modules are not mounted")
        doc = make_manifest(source=path.read_text(), dry_run=True)
        doc["strategy"]["graph_sha256"] = ""
        return doc

    async def test_without_the_guard_the_node_fails_to_start(self) -> None:
        # the bug itself (kept as a canary: if a Nautilus upgrade fixes it, the guard is redundant)
        doc = self.golden()
        node = self.build_node("TESTER-034")
        node.add_strategy(platform_deployment.create_strategy(doc))
        try:
            with self.assertRaises(Exception) as caught:
                await asyncio.wait_for(node.run_async(), 30)
            self.assertIn("Failed to start trader", str(caught.exception))
        finally:
            node.dispose()
            node = None
            gc.collect()

    async def test_the_node_survives_and_the_strategy_never_trades(self) -> None:
        doc = self.golden()
        reasons: list[str] = []
        node = self.build_node("TESTER-035")
        handle = node.handle()
        strategy = platform_deployment.create_strategy(
            doc, start_guard=True, cache_only=True, on_start_failure=reasons.append
        )
        node.add_strategy(strategy)
        task = asyncio.create_task(node.run_async())
        try:
            await wait_until(lambda: reasons)
            self.assertIn(f"{BTC} is not in the node's instrument cache", reasons[0])
            await asyncio.sleep(1.0)  # no crash afterwards either
            self.assertFalse(task.done())  # the node never went down
            self.assertEqual(
                platform_deployment.START_FAILURES[str(strategy.strategy_id)], reasons[0]
            )
            self.assertFalse(strategy.cache.orders_open())  # never traded
            self.assertEqual(len(reasons), 1)
        finally:
            handle.stop()
            await asyncio.wait_for(task, 30)
            node.dispose()
        platform_deployment.START_FAILURES.clear()
        node = handle = task = strategy = None
        gc.collect()


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestStartupDeploymentThatFailsToStart(unittest.IsolatedAsyncioTestCase):
    async def test_the_node_and_the_other_deployment_survive(self) -> None:
        platform_deployment.START_FAILURES.clear()
        self.addCleanup(platform_deployment.START_FAILURES.clear)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            manifest.write_deployment(directory, probe_manifest(1, BTC, fail=True))
            manifest.write_deployment(directory, probe_manifest(2, ETH))
            entries = manifest.read_deployments(directory)
            cfg = SimpleNamespace(
                paper=False,
                environment="testnet",
                product_types=("LINEAR",),
                data_product_types=("LINEAR",),
                second_instruments=(),
                trader_id="TESTER-032",
                redis_host="127.0.0.1",
                redis_port=1,
                redis_password=None,
                paper_leverage=1,
            )
            context = deployment_controller.Context(
                cfg=cfg,
                deploy_dir=str(directory),
                gate=open_gate,
                publish=lambda *a: None,
                poll_secs=0.1,
                require_instrument=False,
            )
            node = LiveNode.build(
                "TEST",
                LiveNodeConfig(
                    trader_id=TraderId("TESTER-032"),
                    environment=Environment.SANDBOX,
                    exec_engine=LiveExecutionEngineConfig(reconciliation=False),
                    controller=ImportableControllerConfig(
                        controller_path=deployment_controller.CONTROLLER_PATH,
                        config_path=deployment_controller.CONTROLLER_CONFIG_PATH,
                        config={"actor_id": "DEPLOYMENT_CONTROLLER-001"},
                    ),
                    timeout_connection_secs=0,
                    timeout_reconciliation_secs=0,
                    timeout_portfolio_secs=0,
                    timeout_disconnection_secs=0,
                    delay_post_stop_secs=0,
                    timeout_shutdown_secs=0,
                ),
            )
            handle = node.handle()
            startup = []
            for entry in entries:
                strategy = platform_deployment.create_strategy(
                    entry.manifest, use_slot=True, start_guard=True, require_instrument=False
                )
                node.add_strategy(strategy)
                startup.append(
                    (
                        entry,
                        deployment_engine.STATE_LOADED,
                        None,
                        strategy,
                        str(strategy.strategy_id),
                        None,
                    )
                )
            context.startup = startup
            deployment_controller.install(context)
            self.addCleanup(deployment_controller.install, None)
            task = asyncio.create_task(node.run_async())
            try:
                engine = await wait_until(lambda: context.engine)
                failed = await wait_until(
                    lambda: (
                        (i := engine.items.get(dep(1)["deployment_id"])) is not None
                        and i.state == deployment_engine.STATE_ERROR
                        and i
                    )
                )
                self.assertIn("probe refuses to start", failed.error or "")
                good = engine.items[dep(2, ETH)["deployment_id"]]
                self.assertEqual(good.state, deployment_engine.STATE_LOADED)
                self.assertTrue(good.strategy.is_running())
                self.assertFalse(task.done())  # the node never went down
            finally:
                handle.stop()
                await asyncio.wait_for(task, 30)
                node.dispose()
            node = handle = engine = task = good = failed = strategy = startup = context = None
            gc.collect()


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestStartupDeploymentWithAnUnknownInstrument(unittest.IsolatedAsyncioTestCase):
    """
    A compiled strategy calls `self.stop()` in `on_start` when its instrument is not in the cache; in the
    start-up path that used to fail the whole node's start. The guard now refuses it first.
    """

    async def test_the_node_and_the_other_deployment_survive(self) -> None:
        path = GOLDEN / "ema_cross.py"
        if not path.exists():
            self.skipTest("the golden modules are not mounted")
        platform_deployment.START_FAILURES.clear()
        self.addCleanup(platform_deployment.START_FAILURES.clear)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            real = make_manifest(
                deployment_id=dep(1)["deployment_id"],
                created_at=dep(1)["created_at"],
                source=path.read_text(),
                dry_run=True,
            )
            real["strategy"]["graph_sha256"] = ""
            manifest.write_deployment(directory, real)  # a compiled golden on a coin the node lacks
            manifest.write_deployment(directory, probe_manifest(2, ETH))  # needs no instrument
            entries = manifest.read_deployments(directory)
            cfg = SimpleNamespace(
                paper=False,
                environment="testnet",
                product_types=("LINEAR",),
                data_product_types=("LINEAR",),
                second_instruments=(),
                trader_id="TESTER-033",
                redis_host="127.0.0.1",
                redis_port=1,
                redis_password=None,
                paper_leverage=1,
            )
            context = deployment_controller.Context(
                cfg=cfg,
                deploy_dir=str(directory),
                gate=open_gate,
                publish=lambda *a: None,
                poll_secs=0.1,
                require_instrument=False,
            )
            node = LiveNode.build(
                "TEST",
                LiveNodeConfig(
                    trader_id=TraderId("TESTER-033"),
                    environment=Environment.SANDBOX,
                    exec_engine=LiveExecutionEngineConfig(reconciliation=False),
                    controller=ImportableControllerConfig(
                        controller_path=deployment_controller.CONTROLLER_PATH,
                        config_path=deployment_controller.CONTROLLER_CONFIG_PATH,
                        config={"actor_id": "DEPLOYMENT_CONTROLLER-001"},
                    ),
                    timeout_connection_secs=0,
                    timeout_reconciliation_secs=0,
                    timeout_portfolio_secs=0,
                    timeout_disconnection_secs=0,
                    delay_post_stop_secs=0,
                    timeout_shutdown_secs=0,
                ),
            )
            handle = node.handle()
            startup = []
            for entry in entries:
                strategy = platform_deployment.create_strategy(
                    entry.manifest,
                    use_slot=True,
                    start_guard=True,
                    require_instrument=entry.manifest["instrument_id"]
                    == BTC,  # the golden; the probe needs none
                )
                node.add_strategy(strategy)
                startup.append(
                    (
                        entry,
                        deployment_engine.STATE_LOADED,
                        None,
                        strategy,
                        str(strategy.strategy_id),
                        None,
                    )
                )
            context.startup = startup
            deployment_controller.install(context)
            self.addCleanup(deployment_controller.install, None)
            task = asyncio.create_task(node.run_async())
            try:
                engine = await wait_until(lambda: context.engine)
                failed = await wait_until(
                    lambda: (
                        (i := engine.items.get(dep(1)["deployment_id"])) is not None
                        and i.state == deployment_engine.STATE_ERROR
                        and i
                    )
                )
                self.assertIn("not in the node's instrument cache", failed.error or "")
                good = engine.items[dep(2, ETH)["deployment_id"]]
                self.assertEqual(good.state, deployment_engine.STATE_LOADED)
                self.assertTrue(good.strategy.is_running())
                self.assertFalse(task.done())  # the node never went down
                self.assertIsNone(failed.strategy_id)  # removed from the node
            finally:
                handle.stop()
                await asyncio.wait_for(task, 30)
                node.dispose()
            node = handle = engine = task = good = failed = strategy = startup = context = None
            gc.collect()


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestStartupPathThenController(unittest.IsolatedAsyncioTestCase):
    """
    Deployments loaded before the node runs (`LiveNode.add_strategy`, as `run_node` does) are adopted
    by the Controller and can be removed or replaced at runtime like any other.
    """

    async def test_adopt_then_remove_and_add(self) -> None:
        import run_node

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            manifest.write_deployment(directory, probe_manifest(1, BTC))
            entries = manifest.read_deployments(directory)
            cfg = SimpleNamespace(
                paper=False,
                environment="testnet",
                product_types=("LINEAR",),
                data_product_types=("LINEAR",),
                second_instruments=(),
                trader_id="TESTER-031",
                redis_host="127.0.0.1",
                redis_port=1,
                redis_password=None,
                paper_leverage=1,
                cache_backend="none",
            )
            startup = []
            for entry in entries:
                strategy = platform_deployment.create_strategy(entry.manifest, use_slot=True)
                startup.append(
                    run_node.StartupDeployment(entry, settings.GATE_LOADED, None, strategy)
                )
            published: list[Any] = []
            context = deployment_controller.Context(
                cfg=cfg,
                deploy_dir=str(directory),
                gate=open_gate,
                publish=lambda r, a, x: published.append((r, a, x)),
                poll_secs=0.1,
                require_instrument=False,
            )
            deployment_controller.install(context)
            self.addCleanup(deployment_controller.install, None)
            node = LiveNode.build(
                "TEST",
                LiveNodeConfig(
                    trader_id=TraderId("TESTER-031"),
                    environment=Environment.SANDBOX,
                    exec_engine=LiveExecutionEngineConfig(reconciliation=False),
                    controller=ImportableControllerConfig(
                        controller_path=deployment_controller.CONTROLLER_PATH,
                        config_path=deployment_controller.CONTROLLER_CONFIG_PATH,
                        config={"actor_id": "DEPLOYMENT_CONTROLLER-001"},
                    ),
                    timeout_connection_secs=0,
                    timeout_reconciliation_secs=0,
                    timeout_portfolio_secs=0,
                    timeout_disconnection_secs=0,
                    delay_post_stop_secs=0,
                    timeout_shutdown_secs=0,
                ),
            )
            handle = node.handle()
            run_node.add_multi_strategies(node, startup)  # before the node runs, with the claim
            self.assertEqual(startup[0].strategy_id, f"GraphStrategy-{manifest.slot_for(BTC)}")
            context.startup = [
                (
                    s.entry,
                    deployment_engine.STATE_LOADED,
                    None,
                    s.strategy,
                    s.strategy_id,
                    s.saver,
                )
                for s in startup
            ]
            task = asyncio.create_task(node.run_async())
            try:
                engine = await wait_until(lambda: context.engine)
                started = engine.items[dep(1)["deployment_id"]]
                self.assertEqual(started.source, "start")
                self.assertTrue(started.strategy.is_running())
                # a second coin is added at runtime next to the start-up one
                manifest.write_deployment(directory, probe_manifest(2, ETH))
                await wait_until(
                    lambda: (
                        (i := engine.items.get(dep(2, ETH)["deployment_id"]))
                        and i.state == deployment_engine.STATE_LOADED
                    )
                )
                # a runtime deployment on the start-up coin is refused by the node's own claim
                # unless the start-up strategy is removed first; the engine removes it first
                manifest.write_deployment(
                    directory, probe_manifest(3, BTC, replaces=dep(1)["deployment_id"])
                )
                manifest.remove_deployment(directory, dep(1)["deployment_id"])
                await wait_until(
                    lambda: (
                        (i := engine.items.get(dep(3)["deployment_id"]))
                        and i.state == deployment_engine.STATE_LOADED
                    )
                )
                self.assertTrue(started.strategy.is_disposed())
                self.assertEqual(
                    engine.items[dep(3)["deployment_id"]].strategy_id, started.strategy_id
                )
            finally:
                handle.stop()
                await asyncio.wait_for(task, 30)
                node.dispose()


if __name__ == "__main__":
    unittest.main()
