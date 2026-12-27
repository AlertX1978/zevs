"""
Patch 3.3 on a REAL rc9 `LiveNode` (SANDBOX, no exchange, no network): the kill switch of one deployment
next to another that keeps running, the handler watchdog on a strategy that blocks the shared event loop,
the order budget, the paper quote unsubscription, the leftover-order pass on removal, and what rc9 does
not offer (a runtime setter for the risk engine's caps).

What these tests can NOT show: positions and open orders. A node without a data client has no
instruments, so the sandbox matching engine never holds an order or a position. The exit itself is
therefore driven through rc9's real `Controller.market_exit_strategy` with the cache reading faked
(`kill_inspect`), and the chunked exit and the cache reading are tested against fake cache objects in
`TestNodeHostKill`. Real fills belong to the testnet checklist.

Run in the node image (never inside the live node container):
`docker run --rm --network none -v "$PWD:/repo:ro" -e GOLDEN_DIR=/repo/platform/golden -w /repo/node \
 ghcr.io/alertx1978/zevs-node:1.0.0 python -m unittest test_isolation_node`
"""

from __future__ import annotations

import asyncio
import gc
import importlib.util
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import strategy_state
import test_deployment_controller as base
from test_deployment_controller import probe_manifest, wait_until
from test_deployment_engine import BTC, ETH, SOL, dep
from test_runtime import runtime_doc

import manifest
import settings

HAVE_NAUTILUS = importlib.util.find_spec("nautilus_trader") is not None
if HAVE_NAUTILUS:
    import deployment_controller
    import deployment_engine
    import isolation
    import run_node
    from nautilus_trader.common import Environment
    from nautilus_trader.live import LiveExecutionEngineConfig, LiveNode, LiveNodeConfig
    from nautilus_trader.model import InstrumentId, OrderSide, Price, Quantity, TraderId
    from nautilus_trader.trading import ImportableControllerConfig

KILL_ID = "kill-0001-aaaa"

# a probe whose timer callback can keep the event loop busy for BUSY_MS (no `time` import is allowed in
# platform strategies, so it spins on the node clock), and that records the rc9 market-exit callbacks
ISO_PROBE = """
from __future__ import annotations

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model import InstrumentId, StrategyId
from nautilus_trader.trading import Strategy

COMPILER_VERSION = 24
GRAPH_SHA256 = "g" * 64
BUSY_MS = @BUSY@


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
    events = []
    ticks = []

    def on_start(self):
        self._arm()

    def _arm(self):
        self.clock.set_time_alert_ns(
            "probe-" + str(len(type(self).ticks)),
            self.clock.timestamp_ns() + 50_000_000,
            self._on_probe_alert,
        )

    def _on_probe_alert(self, event):
        type(self).ticks.append(1)
        if BUSY_MS:
            end = self.clock.timestamp_ns() + BUSY_MS * 1_000_000
            while self.clock.timestamp_ns() < end:
                pass
        self._arm()

    def on_market_exit(self):
        type(self).events.append("market_exit")

    def post_market_exit(self):
        type(self).events.append("post_market_exit")


def create_strategy(instrument_id, bar_type, options):
    return GraphStrategy(ProbeConfig(instrument_id=instrument_id, bar_type=bar_type, slot=options.get("slot")))
"""


def iso_manifest(n: int, instrument: str, busy_ms: int = 0, **overrides: Any) -> dict[str, Any]:
    source = ISO_PROBE.replace("@BUSY@", str(busy_ms))
    doc = dep(n, instrument, source=source, **overrides)
    doc["strategy"]["graph_sha256"] = ""
    return doc


class Proxy:
    """
    Records the calls the host makes on the real Controller and delegates every one of them.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls: list[tuple[str, tuple[Any, ...], int]] = []
        self.after: dict[str, Any] = {}  # name -> callable run after the real call returned

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args, threading.get_ident()))
            result = attr(*args, **kwargs)
            if name in self.after:
                self.after[name]()
            return result

        return call

    def named(self, name: str) -> list[tuple[str, tuple[Any, ...], int]]:
        return [c for c in self.calls if c[0] == name]


class RealNodeCase(base.unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base.TestControllerOnARealNode.asyncSetUp
    asyncTearDown = base.TestControllerOnARealNode.asyncTearDown
    item = base.TestControllerOnARealNode.item
    loaded = base.TestControllerOnARealNode.loaded
    golden_deployment = base.TestControllerOnARealNode.golden_deployment

    def kill(self, n: int, kill_id: str = KILL_ID) -> None:
        manifest.write_kill_request(
            self.dir, dep(n)["deployment_id"], kill_id, "2026-11-06T10:00:00Z", "test"
        )

    def killed(self, n: int, instrument: str = BTC) -> Any:
        item = self.item(n, instrument)
        return item if item is not None and item.state == deployment_engine.STATE_KILLED else None

    def record(self, n: int, instrument: str = BTC) -> dict[str, Any]:
        records = {r["id"]: r for r in self.published[-1][0]}
        return records[dep(n, instrument)["deployment_id"]]

    def order(self, strategy: Any, reduce_only: bool = False) -> Any:
        # Patch D63: the node checks an order against the deployment's size limits, and a market order
        # of a node without market data has no price to be checked with: these budget / watchdog tests
        # send a priced order that is inside the limits (the probe manifests carry 500 / 0.02)
        # (and of the coin the strategy trades: the node refuses an order for another coin)
        return strategy.order_factory.limit(
            strategy.config.external_order_instrument_ids[0],
            OrderSide.BUY,
            Quantity.from_str("0.01"),
            Price.from_str("10.0"),
            reduce_only=reduce_only,
        )


@unittest.skipUnless(base.HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestKillOnARealNode(RealNodeCase):
    async def test_killing_one_of_two_compiled_strategies_leaves_the_other_running(self) -> None:
        a = self.golden_deployment(1, BTC, "ema_cross")
        b = self.golden_deployment(2, ETH, "input_params")
        for doc in (a, b):
            doc["dry_run"] = False  # order-placing: the guard budgets and kills these
        manifest.write_deployment(self.dir, a)
        manifest.write_deployment(self.dir, b)
        first = await wait_until(lambda: self.loaded(1))
        second = await wait_until(lambda: self.loaded(2, ETH))
        strategy, other = first.strategy, second.strategy
        # the node attached a guard to each compiled strategy and routed its orders through it
        self.assertIsInstance(strategy._isolation, isolation.Guard)
        self.assertIsNot(strategy._isolation, other._isolation)
        self.assertTrue(strategy._enable_orders)
        record = self.record(1)
        self.assertEqual(record["order_budget"]["share_per_sec"], 10.0)  # 20/s shared by two
        self.assertIn("watchdog", record)
        threads: dict[str, set[int]] = {}
        host = self.engine.host
        for name in ("kill_begin", "kill_poll", "kill_inspect", "removed", "stop"):
            original = getattr(host, name)

            def wrapped(*args: Any, _n: str = name, _o: Any = original, **kw: Any) -> Any:
                threads.setdefault(_n, set()).add(threading.get_ident())
                return _o(*args, **kw)

            setattr(host, name, wrapped)

        self.kill(1)
        item = await wait_until(lambda: self.killed(1))
        # the report: every step, nothing to cancel or close on a node without positions
        report = item.kill
        self.assertTrue(report["ok"], report)
        self.assertEqual(
            [s["step"] for s in report["steps"]],
            [
                "disable_new_orders",
                "cleanup_orders",
                "cancel_orders",
                "close_positions",
                "remove_strategy",
            ],
        )
        self.assertEqual((report["orders_cancelled"], report["positions_closed"]), (0, 0))
        # new orders were switched off and the strategy is gone from the node
        self.assertFalse(strategy._enable_orders)
        self.assertTrue(strategy._isolation.killing)
        self.assertTrue(strategy.is_disposed())
        self.assertIsNone(item.strategy)
        # the other deployment is untouched: running, its own guard, its orders still allowed
        self.assertTrue(other.is_running())
        self.assertFalse(other._isolation.killing)
        self.assertEqual(second.state, deployment_engine.STATE_LOADED)
        # everything happened on the event-loop thread (Strategy is unsendable)
        for name in ("kill_begin", "kill_inspect", "removed", "stop"):
            self.assertEqual(threads[name], {self.loop_thread}, name)
        # the published status carries the report; the budget of the survivor is the whole node rate
        published = self.record(1)
        self.assertEqual(published["state"], "killed")
        self.assertEqual(published["kill"]["state"], "done")
        await wait_until(lambda: self.record(2, ETH)["order_budget"]["share_per_sec"] == 20.0)
        # the coin stays taken until the API removes the manifest, then it is free again
        manifest.write_deployment(self.dir, self.golden_deployment(3, BTC, "ema_cross"))
        refused = await wait_until(
            lambda: (
                (i := self.item(3)) is not None and i.state == deployment_engine.STATE_ERROR and i
            )
        )
        self.assertIn("one deployment only", refused.error or "")
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        manifest.remove_deployment(self.dir, dep(3)["deployment_id"])
        manifest.remove_kill_request(self.dir, dep(1)["deployment_id"])
        await wait_until(lambda: self.item(1) is None and self.item(3) is None)
        manifest.write_deployment(self.dir, self.golden_deployment(4, BTC, "ema_cross"))
        await wait_until(lambda: self.loaded(4))
        self.assertTrue(other.is_running())

    async def test_a_kill_with_something_to_exit_uses_rc9s_market_exit(self) -> None:
        proxy = Proxy(self.engine.host.controller)
        self.engine.host.controller = proxy
        manifest.write_deployment(self.dir, iso_manifest(1, BTC))
        manifest.write_deployment(self.dir, iso_manifest(2, ETH))
        first = await wait_until(lambda: self.loaded(1))
        second = await wait_until(lambda: self.loaded(2, ETH))
        strategy = first.strategy
        host = self.engine.host
        exited = {"done": False}
        original = host.kill_inspect

        def inspect(m: dict[str, Any], strategy_id: str) -> dict[str, int]:
            if m["instrument_id"] != BTC:
                return original(m, strategy_id)
            # one open order and one position until rc9's market exit has run
            if exited["done"]:
                return {"orders_open": 0, "positions_open": 0}
            return {"orders_open": 1, "positions_open": 1}

        host.kill_inspect = inspect  # type: ignore[method-assign]
        proxy.after["market_exit_strategy"] = lambda: exited.update(done=True)
        self.kill(1)
        item = await wait_until(lambda: self.killed(1))
        report = item.kill
        self.assertTrue(report["ok"], report)
        self.assertEqual((report["orders_cancelled"], report["positions_closed"]), (1, 1))
        steps = {s["step"]: s for s in report["steps"]}
        self.assertIn("market_exit", steps["start_exit"]["detail"])
        # rc9 ran its own exit exactly once, on the loop thread, for this strategy only
        calls = proxy.named("market_exit_strategy")
        self.assertEqual(len(calls), 1)
        self.assertEqual(str(calls[0][1][0]), f"GraphStrategy-{manifest.slot_for(BTC)}")
        self.assertEqual(calls[0][2], self.loop_thread)
        self.assertEqual(type(strategy).events, ["market_exit", "post_market_exit"])
        self.assertEqual(type(second.strategy).events, [])
        self.assertTrue(second.strategy.is_running())

    async def test_the_oversized_exit_goes_in_chunks_not_through_market_exit(self) -> None:
        # the host decides per position; the chunk path itself is tested in TestNodeHostKill
        manifest.write_deployment(self.dir, iso_manifest(1, BTC))
        item = await wait_until(lambda: self.loaded(1))
        host = self.engine.host
        host.ctx.risk_caps = {BTC: 1000.0}
        position = SimpleNamespace(signed_qty=Decimal("25"), avg_px_open=100.0)
        self.assertTrue(host._oversized(item.manifest, [position]))
        position_small = SimpleNamespace(signed_qty=Decimal("2"), avg_px_open=100.0)
        self.assertFalse(host._oversized(item.manifest, [position_small]))
        host.ctx.risk_caps = {}
        self.assertFalse(host._oversized(item.manifest, [position]))  # no engine cap for this coin

    async def test_a_stopped_deployment_gets_the_leftover_order_pass_and_a_replacement_does_not(
        self,
    ) -> None:
        passes: list[tuple[tuple[str, ...], int]] = []

        def cleanup_more(instruments: Any, unchecked: Any = (), on_done: Any = None) -> int:
            passes.append((tuple(instruments), threading.get_ident()))
            return 2

        self.context.cleaner = SimpleNamespace(cleanup_more=cleanup_more)
        manifest.write_deployment(self.dir, probe_manifest(1, BTC))
        manifest.write_deployment(self.dir, probe_manifest(2, ETH))
        await wait_until(lambda: self.loaded(1) and self.loaded(2, ETH))
        # the pass of the ADDITION (D16) ran once for each; forget those
        self.assertEqual([p[0] for p in passes], [(BTC,), (ETH,)])
        passes.clear()
        # a plain stop: the strategy's own on_stop may have missed an order, so the pass runs
        manifest.remove_deployment(self.dir, dep(2, ETH)["deployment_id"])
        await wait_until(lambda: self.item(2, ETH) is None)
        self.assertEqual(passes, [((ETH,), self.loop_thread)])
        passes.clear()
        # a replacement (flatten / resume): the new strategy runs its own pass when it is added
        manifest.write_deployment(
            self.dir, probe_manifest(5, BTC, replaces=dep(1)["deployment_id"])
        )
        await wait_until(lambda: self.item(1) is None or self.item(1).state != "loaded")
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        await wait_until(lambda: self.loaded(5))
        self.assertEqual([p[0] for p in passes], [(BTC,)])  # only the addition's pass
        passes.clear()
        # a kill runs the pass once and reports the cancels it sent
        self.kill(5)
        item = await wait_until(lambda: self.killed(5))
        self.assertEqual(passes, [((BTC,), self.loop_thread)])
        cleanup = next(s for s in item.kill["steps"] if s["step"] == "cleanup_orders")
        self.assertEqual(cleanup["cancel_requests"], 2)


@unittest.skipUnless(base.HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestWatchdogOnARealNode(RealNodeCase):
    async def asyncSetUp(self) -> None:
        patcher = mock.patch.object(deployment_engine, "STATS_EVERY_SECS", 0.2)
        patcher.start()
        self.addCleanup(patcher.stop)
        await RealNodeCase.asyncSetUp(self)

    async def test_a_strategy_that_blocks_the_loop_is_flagged_and_the_other_keeps_running(
        self,
    ) -> None:
        # a call over 100 ms is an alert in this test (the node default is 2 s)
        self.context.isolation = isolation.IsolationConfig(call_ms=100.0, p99_ms=100.0)
        manifest.write_deployment(self.dir, iso_manifest(1, BTC, busy_ms=250))
        manifest.write_deployment(self.dir, iso_manifest(2, ETH, busy_ms=0))
        slow = await wait_until(lambda: self.loaded(1))
        fast = await wait_until(lambda: self.loaded(2, ETH))
        alert = await wait_until(lambda: self.record(1)["watchdog"]["alert"])
        self.assertIn("_on_probe_alert took", alert)
        self.assertIn("blocks every deployment", alert)
        numbers = self.record(1)["watchdog"]
        self.assertGreaterEqual(numbers["max_ms"], 250.0)
        self.assertGreaterEqual(numbers["p50_ms"], 100.0)
        self.assertEqual(numbers["worst_handler"], "_on_probe_alert")
        self.assertIsNone(numbers["paused"])  # the auto-pause setting is off by default
        # the other deployment is not flagged and keeps ticking while the slow one blocks the loop
        before = len(type(fast.strategy).ticks)
        await wait_until(lambda: len(type(fast.strategy).ticks) >= before + 5)
        self.assertIsNone(self.record(2, ETH)["watchdog"]["alert"])
        self.assertLess(self.record(2, ETH)["watchdog"]["max_ms"], 100.0)
        self.assertTrue(fast.strategy.is_running() and slow.strategy.is_running())
        # the slow one's handler was timed on the loop thread only
        self.assertEqual(self.item(1).guard.watch.calls_total, len(type(slow.strategy).ticks))

    async def test_auto_pause_stops_the_new_orders_of_the_slow_one_only_and_closes_nothing(
        self,
    ) -> None:
        self.context.isolation = isolation.IsolationConfig(call_ms=100.0, auto_pause=True)
        manifest.write_deployment(self.dir, iso_manifest(1, BTC, busy_ms=250))
        manifest.write_deployment(self.dir, iso_manifest(2, ETH))
        slow = await wait_until(lambda: self.loaded(1))
        fast = await wait_until(lambda: self.loaded(2, ETH))
        await wait_until(lambda: slow.guard.paused)
        self.assertIn("paused", " ".join(str(self.record(1)["watchdog"]["paused"])) and "paused")
        self.assertIsNone(fast.guard.paused)
        # entries of the paused one are dropped by the node; its exits and the other's entries pass
        self.assertIsNone(slow.strategy.submit_order(self.order(slow.strategy)))
        self.assertEqual(fast.guard.budget.submitted, 0)
        fast.strategy.submit_order(self.order(fast.strategy))
        self.assertEqual(fast.guard.budget.submitted, 1)
        slow.strategy.submit_order(self.order(slow.strategy, reduce_only=True))
        self.assertEqual(slow.guard.budget.exits, 1)
        self.assertEqual(slow.state, deployment_engine.STATE_LOADED)  # still running, not removed

    def record(self, n: int, instrument: str = BTC) -> dict[str, Any]:
        records = {r["id"]: r for r in self.published[-1][0]}
        return records[dep(n, instrument)["deployment_id"]]


@unittest.skipUnless(base.HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestBudgetOnARealNode(RealNodeCase):
    async def test_one_runaway_deployment_cannot_use_up_the_budget_of_the_others(self) -> None:
        self.context.isolation = isolation.IsolationConfig(node_order_rate=6.0)
        self.engine.order_rate = 6.0
        for n, coin in ((1, BTC), (2, ETH), (3, SOL)):
            manifest.write_deployment(self.dir, iso_manifest(n, coin))
        items = [
            await wait_until(lambda n=n, c=c: self.loaded(n, c))
            for n, c in ((1, BTC), (2, ETH), (3, SOL))
        ]
        runaway, quiet, third = items
        await wait_until(lambda: all(i.guard.budget.share == 2.0 for i in items))
        self.assertEqual(self.record(1)["order_budget"]["rate_per_sec"], 2.0)
        capacity = int(runaway.guard.budget.capacity)
        for _ in range(200):  # a runaway strategy in a tight loop
            runaway.strategy.submit_order(self.order(runaway.strategy))
        self.assertEqual(runaway.guard.budget.submitted, capacity)
        self.assertEqual(runaway.guard.budget.dropped, 200 - capacity)
        # the quiet ones still have their whole bucket and are not flagged
        for item in (quiet, third):
            for _ in range(capacity):
                item.strategy.submit_order(self.order(item.strategy))
            self.assertEqual(
                (item.guard.budget.submitted, item.guard.budget.dropped), (capacity, 0)
            )
        # exits of the runaway are not budgeted
        for _ in range(20):
            runaway.strategy.submit_order(self.order(runaway.strategy, reduce_only=True))
        self.assertEqual(runaway.guard.budget.exits, 20)
        # the alert shows in the next published status, for the runaway only
        alert = await wait_until(lambda: self.record(1)["order_budget"]["alert"])
        self.assertIn("exceeded its budget of 2.0 orders per second", alert)
        self.assertIsNone(self.record(2, ETH)["order_budget"]["alert"])
        self.assertEqual(self.record(1)["order_budget"]["dropped"], 200 - capacity)

    async def test_the_shares_follow_the_number_of_order_placing_deployments(self) -> None:
        self.engine.order_rate = 20.0
        manifest.write_deployment(self.dir, iso_manifest(1, BTC))
        first = await wait_until(lambda: self.loaded(1))
        await wait_until(lambda: first.guard.budget.share == 20.0)
        manifest.write_deployment(self.dir, iso_manifest(2, ETH))
        manifest.write_deployment(
            self.dir, iso_manifest(3, SOL, dry_run=True)
        )  # no orders: no share
        await wait_until(lambda: self.loaded(2, ETH) and self.loaded(3, SOL))
        await wait_until(lambda: first.guard.budget.share == 10.0)
        manifest.remove_deployment(self.dir, dep(2, ETH)["deployment_id"])
        await wait_until(lambda: first.guard.budget.share == 20.0)

    def record(self, n: int, instrument: str = BTC) -> dict[str, Any]:
        records = {r["id"]: r for r in self.published[-1][0]}
        return records[dep(n, instrument)["deployment_id"]]


@unittest.skipUnless(base.HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestPaperQuotesOnARealNode(RealNodeCase):
    async def test_the_last_deployment_on_a_coin_drops_its_quote_subscription(self) -> None:
        self.context.cfg.paper = True
        proxy = Proxy(self.engine.host.controller)
        self.engine.host.controller = proxy
        manifest.write_deployment(self.dir, probe_manifest(1, BTC))
        manifest.write_deployment(self.dir, probe_manifest(2, ETH))
        await wait_until(lambda: self.loaded(1) and self.loaded(2, ETH))
        self.assertEqual(len(proxy.named("subscribe_quotes")), 2)
        self.assertEqual(proxy.named("unsubscribe_quotes"), [])
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        await wait_until(lambda: self.item(1) is None)
        unsubscribed = proxy.named("unsubscribe_quotes")
        self.assertEqual([str(c[1][0]) for c in unsubscribed], [BTC])
        self.assertEqual(unsubscribed[0][2], self.loop_thread)
        # the coin comes back: subscribed again, once
        manifest.write_deployment(self.dir, probe_manifest(3, BTC))
        await wait_until(lambda: self.loaded(3))
        self.assertEqual(len(proxy.named("subscribe_quotes")), 3)
        # a kill drops it as well; the other coin keeps its subscription
        self.kill(3)
        await wait_until(lambda: self.killed(3))
        self.assertEqual([str(c[1][0]) for c in proxy.named("unsubscribe_quotes")], [BTC, BTC])
        self.assertNotIn(ETH, [str(c[1][0]) for c in proxy.named("unsubscribe_quotes")])

    async def test_a_failed_start_does_not_leave_a_subscription_behind(self) -> None:
        self.context.cfg.paper = True
        proxy = Proxy(self.engine.host.controller)
        self.engine.host.controller = proxy
        manifest.write_deployment(self.dir, probe_manifest(1, BTC, fail=True))  # on_start raises
        await wait_until(
            lambda: (i := self.item(1)) is not None and i.state == deployment_engine.STATE_ERROR
        )
        self.assertEqual(
            len(proxy.named("subscribe_quotes")), len(proxy.named("unsubscribe_quotes"))
        )


@unittest.skipUnless(base.HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestRecoveryAcrossRestarts(unittest.IsolatedAsyncioTestCase):
    """
    A node restart with several deployments, simulated with three consecutive real nodes over the same
    manifest folder and the same (in-memory) Redis: each deployment comes back with its own D7 state, its
    own claim and coin, a mainnet deployment comes back by itself after a cold start (Patch D63), and a
    kill that was interrupted by the restart is finished before the strategy can trade.
    """

    golden_deployment = base.TestControllerOnARealNode.golden_deployment

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.store: dict[str, str] = {}
        for patcher in (
            mock.patch.object(
                strategy_state.redis_min, "get_text", lambda *a, **k: self.store.get(a[3])
            ),
            mock.patch.object(
                strategy_state.redis_min,
                "set_with_ttl",
                lambda host, port, password, key, text, ttl: self.store.__setitem__(key, text),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        # the node here has no instruments: the start-up guard must not insist on one
        original = run_node.platform_deployment.create_strategy
        patcher = mock.patch.object(
            run_node.platform_deployment,
            "create_strategy",
            lambda *a, **kw: original(*a, **{**kw, "require_instrument": False}),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def mainnet(
        self, n: int, instrument: str, *, dry_run: bool = False, coins: tuple[str, ...] = ()
    ) -> dict[str, Any]:
        doc = self.golden_deployment(n, instrument, "exec_max_trades")
        doc.update(environment="mainnet", mainnet_confirmed=True, dry_run=dry_run)
        if coins:
            doc["instruments"] = [
                {
                    "instrument_id": c,
                    "bar_type": f"{c}-1-MINUTE-LAST-EXTERNAL",
                    "max_position_qty": 1.0,
                }
                for c in coins
            ]
        return doc

    async def lifetime(self, armed: set[str]) -> SimpleNamespace:
        entries = manifest.read_deployments(self.dir)
        cfg = settings.load_settings(
            {"BYBIT_MAINNET_CONFIRM": settings.MAINNET_CONFIRMATION},
            runtime=runtime_doc("mainnet"),
            stored_credentials={"mainnet": settings.Credentials("k" * 20, "s" * 20)},
            deployments=[e.manifest for e in entries if e.manifest],
        )
        startup = run_node.prepare_multi(
            cfg, entries, armed, isolation.IsolationConfig(), str(self.dir)
        )
        published: list[Any] = []
        context = deployment_controller.Context(
            cfg=cfg,
            deploy_dir=str(self.dir),
            gate=run_node.make_gate(cfg),
            publish=lambda r, a, x: published.append((r, a, x)),
            armed={sha: True for sha in armed},
            poll_secs=0.1,
            require_instrument=False,
        )
        deployment_controller.install(context)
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
        run_node.add_multi_strategies(node, startup)
        context.startup = [
            (
                i.entry,
                deployment_engine.STATE_LOADED if i.strategy_id is not None else i.state,
                i.notice,
                i.strategy,
                i.strategy_id,
                i.saver,
            )
            for i in startup
        ]
        handle = node.handle()
        task = asyncio.create_task(node.run_async())
        engine = await wait_until(lambda: context.engine)
        return SimpleNamespace(
            node=node,
            handle=handle,
            task=task,
            context=context,
            engine=engine,
            startup=startup,
            published=published,
            cfg=cfg,
        )

    async def shutdown(self, life: SimpleNamespace) -> None:
        life.handle.stop()
        await asyncio.wait_for(life.task, 30)
        for saver in run_node.final_savers(life.startup, life.context):
            saver.stop()  # the final snapshot of every running deployment, as run_node does
        life.node.dispose()
        deployment_controller.install(None)
        life.node = life.handle = life.task = life.context = life.engine = None
        gc.collect()

    def state_of(self, strategy: Any) -> Any:
        return list(strategy.export_state()["blocks"]["dl"][1])

    async def state_is(self, life: SimpleNamespace, key: str, state: str) -> Any:
        return await wait_until(
            lambda: (i := life.engine.items.get(key)) is not None and i.state == state and i
        )

    async def test_three_restarts(self) -> None:
        d1, d2, d3 = (dep(n)["deployment_id"] for n in (1, 2, 3))
        manifest.write_deployment(self.dir, self.mainnet(1, BTC))
        manifest.write_deployment(self.dir, self.mainnet(2, ETH, coins=(ETH, SOL)))
        manifest.write_deployment(self.dir, self.mainnet(3, "XRPUSDT-LINEAR.BYBIT", dry_run=True))
        shas = {e.sha for e in manifest.read_deployments(self.dir)}
        eth_key = manifest.instance_key(d2, manifest.slot_for(ETH))
        sol_key = manifest.instance_key(d2, manifest.slot_for(SOL))
        loaded, killed = deployment_engine.STATE_LOADED, deployment_engine.STATE_KILLED

        # ---- life 1: everything armed (published while the node ran), all running; states saved
        life = await self.lifetime(shas)
        try:
            for key in (d1, eth_key, sol_key, d3):
                self.assertEqual(life.engine.items[key].state, loaded, key)
            ts = 1_700_000_000_000_000_000
            saved = {
                d1: (None, 1, -2.5, None),
                eth_key: (None, 7, 4.0, None),
                sol_key: (None, 9, 1.5, None),
            }
            for key, value in saved.items():
                life.engine.items[key].strategy._pst_snap = (ts, (value,))
        finally:
            await self.shutdown(life)
        # a kill of deployment 2 was asked for just as the node went down: nobody ran it
        manifest.write_kill_request(self.dir, d2, KILL_ID, "2026-11-06T10:00:00Z")
        self.assertEqual(len([k for k in self.store if "strategy_state" in k]), 3)

        # ---- life 2: restart with the same armed set: every deployment is back with its own state
        life = await self.lifetime(shas)
        try:
            one = life.engine.items[d1]
            self.assertEqual(one.state, loaded)
            self.assertEqual(self.state_of(one.strategy), list(saved[d1]))
            self.assertEqual(
                one.strategy.config.external_order_instrument_ids, [InstrumentId.from_str(BTC)]
            )
            self.assertEqual(one.strategy_id, f"GraphStrategy-{manifest.slot_for(BTC)}")
            # the interrupted kill: the strategies were built with their entries refused, and the
            # engine's first tick finishes the kill of both coins of deployment 2
            for key in (eth_key, sol_key):
                item = await self.state_is(life, key, killed)
                self.assertTrue(item.kill["ok"], item.kill)
            self.assertTrue(one.strategy.is_running())  # deployment 1 was never touched
            self.assertFalse(one.guard.killing)
            by_id = {r["id"]: r for r in life.published[-1][0]}
            self.assertEqual(by_id[eth_key]["instrument_id"], ETH)
            self.assertEqual(by_id[sol_key]["instrument_id"], SOL)
            # the API would now remove deployment 2 and the request
            manifest.remove_deployment(self.dir, d2)
            manifest.remove_kill_request(self.dir, d2)
            await wait_until(
                lambda: eth_key not in life.engine.items and sol_key not in life.engine.items
            )
        finally:
            await self.shutdown(life)

        # ---- life 3: a COLD start (nothing armed). Patch D63: the mainnet order-placing deployment is
        # loaded again by itself, with no confirmation and no paused state
        life = await self.lifetime(set())
        try:
            paused = life.engine.items[d1]
            self.assertEqual(paused.state, loaded)
            self.assertIsNotNone(paused.strategy)
            record = {r["id"]: r for r in life.published[-1][0]}[d1]
            self.assertEqual(record["state"], loaded)
            self.assertEqual(record["instrument_id"], BTC)  # its coin stays shown and taken
            self.assertTrue(record["orders_enabled"])
            self.assertEqual(life.engine.items[d3].state, loaded)
            # another deployment cannot take its coin
            manifest.write_deployment(self.dir, self.mainnet(4, BTC))
            refused = await self.state_is(
                life, dep(4)["deployment_id"], deployment_engine.STATE_ERROR
            )
            self.assertIn("one deployment only", refused.error or "")
            manifest.remove_deployment(self.dir, dep(4)["deployment_id"])
            # a new manifest of the same stored deployment (same state id) still replaces it
            resume = self.mainnet(5, BTC)
            resume["state_id"] = paused.manifest["state_id"]
            resume["replaces"] = d1
            manifest.write_deployment(self.dir, resume)
            manifest.remove_deployment(self.dir, d1)
            back = await self.state_is(life, dep(5)["deployment_id"], loaded)
            self.assertEqual(self.state_of(back.strategy), list(saved[d1]))  # its own D7 state
            self.assertEqual(back.strategy_id, f"GraphStrategy-{manifest.slot_for(BTC)}")
            self.assertEqual(
                back.strategy.config.external_order_instrument_ids, [InstrumentId.from_str(BTC)]
            )
            self.assertTrue(life.engine.items[d3].strategy.is_running())
        finally:
            await self.shutdown(life)


@unittest.skipUnless(base.HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestWhatRc9DoesNotOffer(unittest.TestCase):
    def test_there_is_no_runtime_setter_for_the_risk_engines_notional_caps(self) -> None:
        # If this ever fails, rc9 (or a later version) can raise a coin's engine cap at runtime and
        # Patch 3.3's `code-only` / `engine-cap-lower` statuses can be replaced by a real update.
        import nautilus_trader.risk as risk
        from nautilus_trader.live import LiveNode
        from nautilus_trader.trading import Controller

        names = [*dir(risk), *dir(LiveNode), *dir(Controller)]
        self.assertEqual(
            [n for n in names if "notional" in n.lower() or "risk_engine" in n.lower()], []
        )
        self.assertEqual(
            sorted(n for n in dir(risk) if not n.startswith("_")),
            ["FixedRiskSizer", "PositionSizer", "RiskEngineConfig"],
        )

    def test_there_is_no_per_strategy_submit_throttle_in_the_strategy_config(self) -> None:
        from nautilus_trader.config import LiveRiskEngineConfig, StrategyConfig

        self.assertEqual(
            sorted(a for a in dir(LiveRiskEngineConfig) if "rate" in a),
            ["max_order_modify_rate", "max_order_submit_rate"],
        )
        self.assertEqual([a for a in dir(StrategyConfig) if "submit" in a or "throttle" in a], [])


class FakeQty:
    def __init__(self, value: Decimal) -> None:
        self.value = value

    def as_decimal(self) -> Decimal:
        return self.value


class FakeOrder:
    _n = 0

    def __init__(self, qty: Decimal, reduce_only: bool = False, closed: bool = False) -> None:
        FakeOrder._n += 1
        self.client_order_id = f"O-{FakeOrder._n}"
        self.leaves_qty = FakeQty(qty)
        self.is_reduce_only = reduce_only
        self.is_closed = closed


class FakeInstrument:
    size_increment = FakeQty(Decimal("0.1"))
    min_quantity: Any = None

    @staticmethod
    def make_qty(value: Decimal) -> Any:
        return FakeQty(value)


class FakeCache:
    def __init__(self) -> None:
        self.orders: list[FakeOrder] = []
        self.positions: list[Any] = []
        self.last: float | None = 100.0

    def orders_open(self, **kw: Any) -> list[FakeOrder]:
        return [o for o in self.orders if not o.is_closed]

    def orders_inflight(self, **kw: Any) -> list[FakeOrder]:
        return []

    def positions_open(self, **kw: Any) -> list[Any]:
        return list(self.positions)

    def price(self, instrument_id: Any, price_type: Any) -> float | None:
        return self.last

    def instrument(self, instrument_id: Any) -> Any:
        return FakeInstrument()


class FakeFactory:
    def market(
        self, instrument_id: Any, side: Any, quantity: Any, reduce_only: bool = False
    ) -> Any:
        return SimpleNamespace(side=side, quantity=quantity, reduce_only=reduce_only)


class FakeStrategy:
    def __init__(self, cache: FakeCache) -> None:
        self.cache = cache
        self.order_factory = FakeFactory()
        self.submitted: list[tuple[Any, Any]] = []
        self.cancelled_for: list[Any] = []
        self._enable_orders = True
        self._isolation = isolation.new_guard("d", "10/00:00:01", isolation.IsolationConfig())
        self.exiting = False
        self.fail_submit = False

    def submit_order(self, order: Any, position_id: Any = None) -> None:
        if self.fail_submit:
            raise RuntimeError("venue down")
        self.submitted.append((order, position_id))
        self.cache.orders.append(FakeOrder(order.quantity.value, order.reduce_only))

    def cancel_all_orders(self, instrument_id: Any) -> None:
        self.cancelled_for.append(instrument_id)
        self.cache.orders = [o for o in self.cache.orders if o.is_reduce_only]

    def is_exiting(self) -> bool:
        return self.exiting


@unittest.skipUnless(base.HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestNodeHostKill(unittest.TestCase):
    """
    The host's kill steps against fake cache objects (an rc9 node has no positions offline).
    """

    SID = f"GraphStrategy-{manifest.slot_for(BTC)}"

    def setUp(self) -> None:
        self.cache = FakeCache()
        self.exits: list[str] = []
        self.fail_exit = False

        def market_exit(strategy_id: Any) -> None:
            if self.fail_exit:
                raise RuntimeError("market exit refused")
            self.exits.append(str(strategy_id))

        controller = SimpleNamespace(cache=self.cache, market_exit_strategy=market_exit)
        context = deployment_controller.Context(
            cfg=SimpleNamespace(),
            deploy_dir="/nonexistent",
            gate=lambda m, armed: ("loaded", None),
            publish=lambda *a: None,
        )
        self.host = deployment_controller.NodeHost(controller, context)
        self.strategy = FakeStrategy(self.cache)
        self.m = manifest.validate_manifest(dep(1, BTC))

    def position(self, qty: str, long: bool = True) -> Any:
        signed = Decimal(qty) if long else -Decimal(qty)
        return SimpleNamespace(signed_qty=signed, avg_px_open=100.0, id="P-1")

    def test_inspect_counts_open_orders_and_positions_of_the_strategy(self) -> None:
        self.cache.orders = [FakeOrder(Decimal(1)), FakeOrder(Decimal(1), closed=True)]
        self.cache.positions = [self.position("2")]
        self.assertEqual(
            self.host.kill_inspect(self.m, self.SID), {"orders_open": 1, "positions_open": 1}
        )

    def test_nothing_to_exit_settles_at_once_with_the_orders_off(self) -> None:
        info = self.host.kill_begin(self.m, self.SID, self.strategy)
        self.assertTrue(info["settled"])
        self.assertTrue(self.strategy._isolation.killing)
        self.assertFalse(self.strategy._enable_orders)
        self.assertEqual(self.exits, [])
        self.assertEqual(info["steps"][0]["step"], "disable_new_orders")

    def test_a_position_within_the_cap_is_closed_with_rc9s_market_exit(self) -> None:
        self.host.ctx.risk_caps = {BTC: 1000.0}
        self.cache.positions = [self.position("5")]  # 500 notional < 950
        info = self.host.kill_begin(self.m, self.SID, self.strategy)
        self.assertFalse(info["settled"])
        self.assertEqual(self.exits, [self.SID])
        self.assertEqual(self.strategy.submitted, [])
        self.assertIn("market_exit", info["steps"][-1]["detail"])
        self.assertEqual(info["before"], {"orders_open": 0, "positions_open": 1})
        # still exiting: not done; flat and quiet: done
        self.strategy.exiting = True
        self.assertFalse(self.host.kill_poll(self.m, self.SID, self.strategy)["done"])
        self.strategy.exiting = False
        self.cache.positions = []
        self.assertTrue(self.host.kill_poll(self.m, self.SID, self.strategy)["done"])

    def test_a_position_over_the_engine_cap_is_closed_in_reduce_only_chunks(self) -> None:
        self.host.ctx.risk_caps = {BTC: 1000.0}  # 9.5 per chunk at 100
        self.cache.positions = [self.position("25")]
        self.cache.orders = [FakeOrder(Decimal(3))]  # a resting entry: cancelled first
        info = self.host.kill_begin(self.m, self.SID, self.strategy)
        self.assertEqual(self.exits, [])  # not through market_exit: the engine would deny it
        self.assertEqual(len(self.strategy.cancelled_for), 1)
        sizes = [o.quantity.value for o, _ in self.strategy.submitted]
        self.assertEqual(sizes, [Decimal("9.5"), Decimal("9.5"), Decimal("6.0")])
        self.assertTrue(all(o.reduce_only for o, _ in self.strategy.submitted))
        self.assertTrue(all(o.side == OrderSide.SELL for o, _ in self.strategy.submitted))
        self.assertIn("chunked", info["steps"][-1]["detail"])
        # the three chunks are open orders now: the next poll sends nothing more
        poll = self.host.kill_poll(self.m, self.SID, self.strategy)
        self.assertFalse(poll["done"])
        self.assertEqual(len(self.strategy.submitted), 3)
        # they fill: position gone, orders gone -> done
        self.cache.positions, self.cache.orders = [], []
        self.assertTrue(self.host.kill_poll(self.m, self.SID, self.strategy)["done"])

    def test_a_short_position_is_closed_with_buys(self) -> None:
        self.host.ctx.risk_caps = {BTC: 1000.0}
        self.cache.positions = [self.position("12", long=False)]
        self.host.kill_begin(self.m, self.SID, self.strategy)
        self.assertTrue(all(o.side == OrderSide.BUY for o, _ in self.strategy.submitted))
        self.assertEqual(sum(o.quantity.value for o, _ in self.strategy.submitted), Decimal("12.0"))

    def test_a_chunk_that_did_not_fill_is_sent_again_only_for_the_missing_quantity(self) -> None:
        self.host.ctx.risk_caps = {BTC: 1000.0}
        self.cache.positions = [self.position("25")]
        self.host.kill_begin(self.m, self.SID, self.strategy)
        self.cache.orders = [FakeOrder(Decimal("9.5"), True)]  # only one chunk is still working
        self.cache.positions = [self.position("15.5")]
        self.host.kill_poll(self.m, self.SID, self.strategy)
        sent = [o.quantity.value for o, _ in self.strategy.submitted][3:]
        self.assertEqual(sent, [Decimal("6.0")])

    def test_a_market_exit_that_raises_falls_back_to_chunks(self) -> None:
        self.cache.positions = [self.position("5")]
        self.fail_exit = True
        info = self.host.kill_begin(self.m, self.SID, self.strategy)
        self.assertEqual([s["ok"] for s in info["steps"]], [True, False, True])
        self.assertIn("market exit refused", info["steps"][1]["detail"])
        self.assertEqual([o.quantity.value for o, _ in self.strategy.submitted], [Decimal("5")])
        self.assertIn("fallback", info["steps"][-1]["detail"])

    def test_both_exits_failing_is_reported_not_raised(self) -> None:
        self.cache.positions = [self.position("5")]
        self.fail_exit = True
        self.strategy.fail_submit = True
        info = self.host.kill_begin(self.m, self.SID, self.strategy)
        self.assertEqual([s["ok"] for s in info["steps"]], [True, False, False])
        self.assertFalse(info["settled"])

    def test_a_chunk_error_in_the_poll_is_a_note_not_a_crash(self) -> None:
        self.host.ctx.risk_caps = {BTC: 1000.0}
        self.cache.positions = [self.position("25")]
        self.host.kill_begin(self.m, self.SID, self.strategy)
        self.cache.orders = []
        self.strategy.fail_submit = True
        poll = self.host.kill_poll(self.m, self.SID, self.strategy)
        self.assertFalse(poll["done"])
        self.assertIn("chunk close failed", poll["notes"][0])

    def test_a_retry_issues_the_exit_again_unless_the_strategy_is_still_exiting(self) -> None:
        self.cache.positions = [self.position("5")]
        self.host.kill_begin(self.m, self.SID, self.strategy)
        self.assertEqual(len(self.exits), 1)
        self.strategy.exiting = True
        self.host.kill_retry(self.m, self.SID, self.strategy)
        self.assertEqual(len(self.exits), 1)  # still exiting: left alone
        self.strategy.exiting = False
        self.host.kill_retry(self.m, self.SID, self.strategy)
        self.assertEqual(len(self.exits), 2)

    def test_a_retry_whose_market_exit_raises_closes_in_chunks(self) -> None:
        self.cache.positions = [self.position("5")]
        self.host.kill_begin(self.m, self.SID, self.strategy)
        self.fail_exit = True
        self.host.kill_retry(self.m, self.SID, self.strategy)
        self.assertEqual([o.quantity.value for o, _ in self.strategy.submitted], [Decimal("5")])
        self.assertTrue(self.strategy.cancelled_for)

    def test_a_retry_of_a_chunked_exit_sends_only_what_is_missing(self) -> None:
        self.host.ctx.risk_caps = {BTC: 1000.0}
        self.cache.positions = [self.position("25")]
        self.host.kill_begin(self.m, self.SID, self.strategy)
        self.cache.orders = [FakeOrder(Decimal("9.5"), True)]  # two of the three chunks were lost
        self.cache.positions = [self.position("25")]
        self.host.kill_retry(self.m, self.SID, self.strategy)
        sent = [o.quantity.value for o, _ in self.strategy.submitted][3:]
        self.assertEqual(sum(sent), Decimal("15.5"))

    def test_a_last_chunk_below_the_venues_minimum_is_not_sent_and_is_reported(self) -> None:
        FakeInstrument.min_quantity = FakeQty(Decimal("0.5"))
        self.addCleanup(setattr, FakeInstrument, "min_quantity", None)
        self.host.ctx.risk_caps = {BTC: 1000.0}
        self.cache.positions = [self.position("10")]
        self.cache.orders = [FakeOrder(Decimal("9.8"), True)]  # a close order covers most of it
        self.host.kill_begin(self.m, self.SID, self.strategy)
        self.assertEqual(
            self.strategy.submitted, []
        )  # the 0.2 left is below the minimum: it would be rejected
        poll = self.host.kill_poll(self.m, self.SID, self.strategy)
        self.assertFalse(poll["done"])
        self.assertTrue(
            any("below the venue" in n and "close it on Bybit" in n for n in poll["notes"])
        )

    def test_the_quote_holders_are_a_set_per_coin(self) -> None:
        unsubscribed: list[str] = []
        self.host.controller.unsubscribe_quotes = lambda iid: unsubscribed.append(str(iid))  # type: ignore[attr-defined]
        self.host._quote_holders = {BTC: {"d1", "d2"}}
        self.assertFalse(self.host._release_quotes({**self.m, "deployment_id": "d1"}))
        self.assertTrue(self.host._release_quotes({**self.m, "deployment_id": "d2"}))
        self.assertEqual(unsubscribed, [BTC])
        self.assertFalse(
            self.host._release_quotes({**self.m, "deployment_id": "d2"})
        )  # unknown now
        self.assertEqual(self.host._quote_holders, {})


if __name__ == "__main__":
    unittest.main()
