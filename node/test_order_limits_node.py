"""
Patch D63 on a REAL rc9 `LiveNode` with the SANDBOX (paper) execution client, no data client, no network:
the size limits of a deployment are enforced by the node, for a deployment added while the node runs
(no restart) and for one loaded at start, and the strategy itself checks nothing.

What this can NOT show: a position or an open order. A node without a data client has no instruments, so
the sandbox matching engine never holds an order. The position limit is therefore proved here with an
order that alone is larger than the limit (a real rc9 order object, the real cache read, a real
refusal), and the accumulation of position and open orders is proved in `test_order_limits.py` with a
fake view of the cache. Real fills belong to the testnet checklist.

Run in the node image (never inside the live node container):
`docker run --rm --network none -v "$PWD:/repo:ro" -e GOLDEN_DIR=/repo/platform/golden \
 -w /repo/node ghcr.io/alertx1978/zevs-node:1.0.0 python -m unittest test_order_limits_node`
"""

from __future__ import annotations

import asyncio
import gc
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import test_deployment_controller as base
from test_deployment_controller import wait_until
from test_deployment_engine import BTC, ETH, dep
from test_isolation_node import iso_manifest
from test_runtime import runtime_doc

import manifest
import settings

if base.HAVE_NAUTILUS:
    import deployment_controller
    import deployment_engine
    import isolation
    import run_node
    from nautilus_trader.adapters.sandbox import SandboxExecutionClientFactory
    from nautilus_trader.common import Environment
    from nautilus_trader.live import LiveNode
    from nautilus_trader.model import (
        AggregationSource,
        ClientOrderId,
        InstrumentId,
        OrderSide,
        Price,
        Quantity,
        TraderId,
    )
    from nautilus_trader.trading import ImportableControllerConfig


def sized(n: int, instrument: str = BTC, **limits: Any) -> dict[str, Any]:
    """
    A deployment of the probe strategy (no checks of its own) that places orders, with its size limits.
    """
    doc = iso_manifest(n, instrument, dry_run=False)
    doc["risk"] = {**doc["risk"], **limits}
    return doc


@unittest.skipUnless(base.HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestOnASandboxNode(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.published: list[tuple[Any, Any, Any]] = []
        cfg = SimpleNamespace(
            paper=True,
            environment="demo",
            product_types=("LINEAR",),
            data_product_types=("LINEAR",),
            second_instruments=(),
            trader_id="TESTER-040",
            redis_host="127.0.0.1",
            redis_port=1,
            redis_password=None,
            paper_leverage=1,
            paper_starting_balance=10_000.0,
            account_id="BYBIT-001",
        )
        self.context = deployment_controller.Context(
            cfg=cfg,
            deploy_dir=str(self.dir),
            gate=base.open_gate,
            publish=lambda r, a, x: self.published.append((r, a, x)),
            poll_secs=0.1,
            require_instrument=False,
        )
        deployment_controller.install(self.context)
        self.addCleanup(deployment_controller.install, None)
        # the node of the paper path: the sandbox execution client and the multi engine's risk engine
        # (its caps only for coins known at start: none here, so a deployment added later has no
        # engine cap, which is what the node's own check is for)
        self.node = (
            LiveNode.builder("TEST", TraderId("TESTER-040"), Environment.SANDBOX)
            .with_reconciliation(reconciliation=False)
            .add_simulated_exec_client(
                run_node.BYBIT,
                SandboxExecutionClientFactory(),
                run_node.build_sandbox_config(cfg),
            )
            .with_risk_engine_config(
                run_node.multi_risk_engine_config([], isolation.IsolationConfig())
            )
            .with_controller(
                ImportableControllerConfig(
                    controller_path=deployment_controller.CONTROLLER_PATH,
                    config_path=deployment_controller.CONTROLLER_CONFIG_PATH,
                    config={"actor_id": "DEPLOYMENT_CONTROLLER-001"},
                )
            )
            .with_timeout_connection(0)
            .with_timeout_reconciliation(0)
            .with_timeout_portfolio(0)
            .with_timeout_disconnection_secs(0)
            .with_delay_post_stop_secs(0)
            .with_delay_shutdown_secs(0)
            .build()
        )
        self.handle = self.node.handle()
        self.task = asyncio.create_task(self.node.run_async())
        self.engine: deployment_engine.Engine = await wait_until(lambda: self.context.engine)

    async def asyncTearDown(self) -> None:
        self.handle.stop()
        await asyncio.wait_for(self.task, 30)
        self.node.dispose()
        self.node = self.handle = self.engine = self.task = self.context = None
        gc.collect()

    def loaded(self, n: int, instrument: str = BTC) -> Any:
        item = self.engine.items.get(dep(n, instrument)["deployment_id"])
        return item if item is not None and item.state == deployment_engine.STATE_LOADED else None

    def record(self, n: int, instrument: str = BTC) -> dict[str, Any]:
        records = {r["id"]: r for r in self.published[-1][0]}
        return records[dep(n, instrument)["deployment_id"]]

    @staticmethod
    def limit_order(strategy: Any, qty: str, price: str, reduce_only: bool = False) -> Any:
        return strategy.order_factory.limit(
            InstrumentId.from_str(BTC),
            OrderSide.BUY,
            Quantity.from_str(qty),
            Price.from_str(price),
            reduce_only=reduce_only,
        )

    async def test_a_deployment_added_while_the_node_runs_is_limited_by_the_node(self) -> None:
        # nothing was known at start: the node has no engine cap for any coin, and (checked below) the
        # strategy has no check of its own: every refusal here is the node's
        manifest.write_deployment(
            self.dir, sized(1, BTC, max_order_notional=500.0, max_position_qty=0.02)
        )
        item = await wait_until(lambda: self.loaded(1))
        self.assertEqual(self.context.risk_caps, {})
        self.assertEqual(item.risk_cap, deployment_engine.RISK_CODE_ONLY)
        self.assertNotIn("max_position", type(item.strategy).__dict__)  # the probe checks nothing
        logged: list[str] = []
        item.guard._log_error = logged.append  # what the node says, captured

        # the reader of the node's cache works on the real rc9 cache (an empty one here)
        view = deployment_controller.StrategyCacheView(item.strategy)
        self.assertEqual((view.net_position(BTC), view.pending_entries(BTC)), (0, (0, 0)))
        self.assertIsNone(view.price(BTC, 1))
        iid = InstrumentId.from_str(BTC)
        self.assertEqual(
            item.strategy.cache.bar_types(AggregationSource.EXTERNAL, instrument_id=iid), []
        )

        # inside both limits: passes the node's check (the sandbox then has no instrument to fill it)
        item.strategy.submit_order(self.limit_order(item.strategy, "0.01", "10"))
        self.assertEqual((item.guard.limits.passed, sum(item.guard.limits.denied.values())), (1, 0))
        self.assertEqual(logged, [])

        # a per-order notional above the limit: 0.02 x 100000 = 2000 > 500
        self.assertIsNone(
            item.strategy.submit_order(self.limit_order(item.strategy, "0.02", "100000"))
        )
        self.assertEqual(item.guard.limits.denied["notional"], 1)
        self.assertIn("above the per-order limit of 500", logged[-1])
        self.assertIn("order refused by the node", logged[-1])

        # a position above the limit (the order is small in value): 0.03 > 0.02
        self.assertIsNone(item.strategy.submit_order(self.limit_order(item.strategy, "0.03", "10")))
        self.assertEqual(item.guard.limits.denied["position"], 1)
        self.assertIn("above the position limit of 0.02", logged[-1])

        # a market order has no price on a node without market data: refused, not passed
        market = item.strategy.order_factory.market(
            InstrumentId.from_str(BTC), OrderSide.BUY, Quantity.from_str("0.01")
        )
        self.assertIsNone(item.strategy.submit_order(market))
        self.assertEqual(item.guard.limits.denied["price_unknown"], 1)

        # N13: the refusals are not just a `None` (the base method returns None too): nothing of the
        # refused orders reached the node's cache either
        orders = item.strategy.cache.orders()
        self.assertEqual([(str(o.quantity), str(o.price)) for o in orders], [("0.01", "10")])

        # an exit is never refused, whatever its size
        item.strategy.submit_order(self.limit_order(item.strategy, "5", "1", reduce_only=True))
        self.assertEqual(item.guard.limits.exits, 1)

        # the status the platform shows: counts, the alert, the limits that apply
        record = await wait_until(
            lambda: (r := self.record(1)["order_limits"]) and r["denied_total"] == 3 and r
        )
        self.assertEqual(
            (record["enforced_by"], record["max_order_notional"], record["max_position_qty"]),
            ("node", 500.0, 0.02),
        )
        self.assertEqual(
            (
                record["checked"],
                record["passed"],
                record["denied_notional"],
                record["denied_position"],
                record["denied_price_unknown"],
            ),
            (5, 2, 1, 1, 1),
        )
        self.assertIn("3 order(s) refused by the node", record["alert"])
        self.assertIn("refused", record["last_denied"]["reason"])

    async def test_the_real_modify_order_signature_is_not_refused(self) -> None:
        # B1: rc9 `modify_order(client_order_id, quantity=None, price=None, trigger_price=None, ...)`
        # takes an id (the generated code moves its protective stops this way), never an order object
        manifest.write_deployment(
            self.dir, sized(1, BTC, max_order_notional=500.0, max_position_qty=0.02)
        )
        item = await wait_until(lambda: self.loaded(1))
        logged: list[str] = []
        item.guard._log_error = logged.append
        before = item.guard.limits.snapshot()
        oid = ClientOrderId("O-20261121-000000-040-AAAAA-1")
        for change in (
            {"trigger_price": Price.from_str("99.5")},
            {"price": Price.from_str("99.5")},
        ):
            # the guard lets it through: rc9's own method answers (it does not know the order)
            with self.assertRaisesRegex(RuntimeError, "order not found in cache"):
                item.strategy.modify_order(oid, **change)
        after = item.guard.limits.snapshot()
        self.assertEqual(after["denied_total"], 0)
        self.assertEqual(logged, [])
        self.assertEqual(after["checked"], before["checked"])  # an id the cache does not know

    async def test_a_deployment_without_limits_and_a_dry_run_get_no_size_check(self) -> None:
        manifest.write_deployment(self.dir, iso_manifest(1, BTC, dry_run=True))
        item = await wait_until(lambda: self.loaded(1))
        self.assertIsNone(item.guard.limits)
        self.assertIsNone(self.record(1).get("order_limits"))

    async def test_two_deployments_have_their_own_limits(self) -> None:
        manifest.write_deployment(
            self.dir, sized(1, BTC, max_order_notional=500.0, max_position_qty=1.0)
        )
        manifest.write_deployment(
            self.dir, sized(2, ETH, max_order_notional=5000.0, max_position_qty=1.0)
        )
        first = await wait_until(lambda: self.loaded(1))
        second = await wait_until(lambda: self.loaded(2, ETH))

        def order(item: Any, coin: str) -> Any:
            return item.strategy.order_factory.limit(
                InstrumentId.from_str(coin),
                OrderSide.BUY,
                Quantity.from_str("1"),
                Price.from_str("1000"),
            )

        self.assertIsNone(first.strategy.submit_order(order(first, BTC)))  # 1000 > 500
        second.strategy.submit_order(order(second, ETH))  # 1000 <= 5000
        self.assertEqual(first.guard.limits.denied["notional"], 1)
        self.assertEqual(sum(second.guard.limits.denied.values()), 0)
        self.assertEqual(second.guard.limits.passed, 1)


@unittest.skipUnless(base.HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestAtStart(unittest.TestCase):
    """
    A deployment loaded when the node starts gets the same limits (`prepare_multi` -> `attach_guard`).
    """

    def test_the_limits_of_a_start_up_deployment_are_enforced_by_the_node_too(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest.write_deployment(
                tmp, sized(1, BTC, max_order_notional=250.0, max_position_qty=0.5)
            )
            entries = manifest.read_deployments(tmp)
            cfg = settings.load_settings(
                {},
                runtime=runtime_doc("demo"),
                deployments=[e.manifest for e in entries if e.manifest],
            )
            startup = run_node.prepare_multi(cfg, entries, set())
        strategy = startup[0].strategy
        guard = strategy._isolation
        self.assertEqual(
            (str(guard.limits.max_order_notional), str(guard.limits.max_position_qty)),
            ("250.0", "0.5"),
        )
        # the strategy is not registered with a node here, so the order is a stand-in with the real
        # quantity and price objects: a refused order never reaches the base class
        order = SimpleNamespace(
            instrument_id=InstrumentId.from_str(BTC),
            side=OrderSide.BUY,
            quantity=Quantity.from_str("1"),
            price=Price.from_str("1000"),
            is_reduce_only=False,
        )
        # (and its cache is not there either: an empty one stands in, the order has its own price)
        guard.view_of = lambda _strategy: SimpleNamespace(
            net_position=lambda _coin: Decimal(0),
            pending_entries=lambda _coin: (Decimal(0), Decimal(0)),
            price=lambda _coin, _side: None,
        )
        refused = strategy.submit_order(order)
        self.assertIsNone(refused)
        self.assertEqual(guard.limits.denied["notional"], 1)


if __name__ == "__main__":
    unittest.main()
