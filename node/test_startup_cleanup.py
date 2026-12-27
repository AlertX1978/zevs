"""
Tests of the start-up order cleanup (Patch D16: `startup_cleanup.py`, `startup_cleaner.py` and its
registration in `run_node.py`). No Bybit, no network: the cache, the cancel path and the log are
fakes, Redis is a dictionary, and the integration test uses NautilusTrader's own BacktestEngine
(skipped on a host without Nautilus).

Run in the node image (never inside the live node container):
`docker run --rm --network none -v "$PWD/node:/app:ro" -w /app ghcr.io/alertx1978/zevs-node:1.0.0 python -m unittest test_startup_cleanup`

"""

from __future__ import annotations

import importlib.util
import threading
import time
import unittest
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any
from unittest import mock

import startup_cleanup
from test_platform import make_manifest
from test_runtime import creds, runtime_doc

import manifest
import settings

HAVE_NAUTILUS = importlib.util.find_spec("nautilus_trader") is not None
if HAVE_NAUTILUS:
    import run_node
    import startup_cleaner

BTC = "BTCUSDT-LINEAR.BYBIT"
ETH = "ETHUSDT-LINEAR.BYBIT"


@dataclass
class FakeOrder:
    client_order_id: str
    instrument: str = BTC
    side: str = "OrderSide.BUY"
    leaves_qty: str = "0.010"
    price: str | None = "60000.0"
    is_reduce_only: bool = False
    is_closed: bool = False
    is_pending_cancel: bool = False
    filled_qty: str = "0"

    @property
    def has_price(self) -> bool:
        return self.price is not None

    @property
    def side_text(self) -> str:
        return self.side


class FakeCache:
    def __init__(self, open_orders: list[FakeOrder], inflight: list[FakeOrder] | None = None):
        self.open_orders = open_orders
        self.inflight = inflight or []
        self.history: list[FakeOrder] = []  # closed orders still known to the cache
        self.calls = 0

    def orders_open(self, instrument_id: str) -> list[FakeOrder]:
        self.calls += 1
        return [o for o in self.open_orders if o.instrument == instrument_id]

    def orders_inflight(self, instrument_id: str) -> list[FakeOrder]:
        return [o for o in self.inflight if o.instrument == instrument_id]

    def order(self, client_order_id: str) -> FakeOrder | None:
        for o in (*self.open_orders, *self.inflight, *self.history):
            if o.client_order_id == client_order_id:
                return o
        return None


class FakeLog:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def info(self, text: str) -> None:
        self.lines.append(("INFO", text))

    def warning(self, text: str) -> None:
        self.lines.append(("WARNING", text))

    def of(self, level: str) -> list[str]:
        return [t for lv, t in self.lines if lv == level]


def run_cleanup(
    cache: FakeCache,
    instruments: tuple[str, ...] = (BTC,),
    cancel: Any = None,
    unchecked: tuple[str, ...] = (),
) -> tuple[startup_cleanup.Cleanup, FakeLog, list[str], int]:
    log, cancelled = FakeLog(), []

    def default_cancel(order: FakeOrder) -> None:
        cancelled.append(order.client_order_id)

    cleanup = startup_cleanup.Cleanup(
        cache=cache,
        cancel=cancel or default_cancel,
        log=log,
        instruments=instruments,
        unchecked=unchecked,
    )
    return cleanup, log, cancelled, cleanup.run()


class TestCleanupRule(unittest.TestCase):
    def test_reduce_only_is_kept_and_entry_orders_are_cancelled(self) -> None:
        entry_buy = FakeOrder("E1", side="OrderSide.BUY", price="59000.5")
        entry_sell = FakeOrder("E2", side="OrderSide.SELL", price="61000.0")
        stop = FakeOrder("X1", side="OrderSide.SELL", price="58000.0", is_reduce_only=True)
        _, log, cancelled, sent = run_cleanup(FakeCache([entry_buy, stop, entry_sell]))
        self.assertEqual(sent, 2)
        self.assertEqual(sorted(cancelled), ["E1", "E2"])
        self.assertNotIn("X1", cancelled)
        (warning,) = log.of("WARNING")
        self.assertIn("cancelled 2 open non-reduce-only order(s) on " + BTC, warning)
        self.assertIn("also manual ones on this instrument", warning)
        self.assertIn("BUY 0.010 @ 59000.5", warning)
        self.assertIn("SELL 0.010 @ 61000.0", warning)
        self.assertTrue(any("kept 1 reduce-only" in t for t in log.of("INFO")))

    def test_in_flight_orders_are_cancelled_but_closed_and_pending_cancel_are_not(self) -> None:
        cache = FakeCache(
            [FakeOrder("A"), FakeOrder("DONE", is_closed=True)],
            inflight=[FakeOrder("B"), FakeOrder("PC", is_pending_cancel=True), FakeOrder("A")],
        )
        _, _, cancelled, sent = run_cleanup(cache)
        self.assertEqual(sorted(cancelled), ["A", "B"])  # "A" is open AND listed in flight: once
        self.assertEqual(sent, 2)

    def test_a_different_instrument_is_untouched(self) -> None:
        other = FakeOrder("ETH1", instrument=ETH)
        _, log, cancelled, sent = run_cleanup(FakeCache([other]))
        self.assertEqual((sent, cancelled), (0, []))
        self.assertEqual(log.of("INFO"), [startup_cleanup.NO_ORDERS_LINE])
        self.assertEqual(log.of("WARNING"), [])

    def test_nothing_open_logs_the_single_info_line(self) -> None:
        _, log, cancelled, sent = run_cleanup(FakeCache([]))
        self.assertEqual(sent, 0)
        self.assertEqual(cancelled, [])
        self.assertEqual(log.lines, [("INFO", "Start-up order cleanup: no open entry orders")])

    def test_only_reduce_only_orders_count_as_nothing_to_cancel(self) -> None:
        stop = FakeOrder("X1", is_reduce_only=True)
        _, log, cancelled, sent = run_cleanup(FakeCache([stop]))
        self.assertEqual((sent, cancelled), (0, []))
        self.assertIn(startup_cleanup.NO_ORDERS_LINE, log.of("INFO"))

    def test_current_and_previous_instrument_are_both_cleaned(self) -> None:
        cache = FakeCache([FakeOrder("B1"), FakeOrder("E1", instrument=ETH)])
        _, log, cancelled, sent = run_cleanup(cache, tuple(startup_cleanup.merge(BTC, [ETH])))
        self.assertEqual(sorted(cancelled), ["B1", "E1"])
        self.assertEqual(len(log.of("WARNING")), 2)
        self.assertEqual(sent, 2)

    def test_a_cancel_failure_is_logged_and_not_fatal(self) -> None:
        cache = FakeCache([FakeOrder("BAD"), FakeOrder("OK")])
        seen: list[str] = []

        def cancel(order: FakeOrder) -> None:
            if order.client_order_id == "BAD":
                raise RuntimeError("venue said no")
            seen.append(order.client_order_id)

        _, log, _, sent = run_cleanup(cache, cancel=cancel)
        self.assertEqual((sent, seen), (1, ["OK"]))
        warnings = log.of("WARNING")
        self.assertTrue(any("cancel of BAD failed: venue said no" in t for t in warnings))
        self.assertTrue(any("cancelled 1 open" in t for t in warnings))
        self.assertNotIn(startup_cleanup.NO_ORDERS_LINE, log.of("INFO"))

    def test_a_failing_listing_is_logged_and_the_other_instrument_is_still_cleaned(self) -> None:
        class BrokenCache(FakeCache):
            def orders_open(self, instrument_id: str) -> list[FakeOrder]:
                if instrument_id == BTC:
                    raise RuntimeError("cache offline")
                return super().orders_open(instrument_id)

        _, log, cancelled, sent = run_cleanup(
            BrokenCache([FakeOrder("E1", instrument=ETH)]), (BTC, ETH)
        )
        self.assertEqual((sent, cancelled), (1, ["E1"]))
        self.assertTrue(any("cannot list orders of " + BTC in t for t in log.of("WARNING")))

    def test_long_lists_are_truncated_and_carry_no_secrets(self) -> None:
        orders = [FakeOrder(f"O{i}", price=f"{50000 + i}.0") for i in range(14)]
        _, log, _, sent = run_cleanup(FakeCache(orders))
        self.assertEqual(sent, 14)
        (warning,) = log.of("WARNING")
        self.assertIn("and 4 more", warning)
        self.assertNotIn("O13", warning)  # client order ids are not even printed


class TestVerifyIsBoundedAndNeverBlocks(unittest.TestCase):
    def test_run_never_sleeps_or_waits(self) -> None:
        with mock.patch("time.sleep", side_effect=AssertionError("must not wait")):
            _, _, _, sent = run_cleanup(FakeCache([FakeOrder("E1")]))
        self.assertEqual(sent, 1)

    def test_the_check_runs_ten_seconds_later(self) -> None:
        self.assertEqual(startup_cleanup.VERIFY_AFTER_SECS, 10.0)

    def test_verify_warns_about_an_order_still_open(self) -> None:
        stuck, gone = FakeOrder("STUCK"), FakeOrder("GONE")
        cache = FakeCache([stuck, gone])
        cleanup, log, _, _ = run_cleanup(cache)
        cache.open_orders = [stuck]  # the venue confirmed one cancel only
        cache.history = [replace(gone, is_closed=True)]
        self.assertEqual(cleanup.verify(), 1)
        self.assertTrue(any("1 of 2 order(s) still open 10 s" in t for t in log.of("WARNING")))

    def test_verify_tells_a_fill_from_a_cancel(self) -> None:
        cache = FakeCache([FakeOrder("FILLED"), FakeOrder("PART"), FakeOrder("OK")])
        cleanup, log, _, _ = run_cleanup(cache)
        cache.history = [
            FakeOrder("FILLED", is_closed=True, filled_qty="0.010", leaves_qty="0"),
            FakeOrder("PART", is_closed=True, filled_qty="0.004"),  # filled, then cancelled
            FakeOrder("OK", is_closed=True),
        ]
        cache.open_orders = []
        self.assertEqual(cleanup.verify(), 2)
        fills = [t for t in log.of("WARNING") if "FILLED before the cancel" in t]
        self.assertEqual(len(fills), 2)
        self.assertIn("a position may be open without a strategy managing it", fills[0])
        self.assertFalse(any("confirmed by the venue" in t for t in log.of("INFO")))

    def test_verify_message_uses_the_configured_delay(self) -> None:
        cache = FakeCache([FakeOrder("E1")])
        log = FakeLog()
        cleanup = startup_cleanup.Cleanup(
            cache=cache, cancel=lambda o: None, log=log, instruments=(BTC,), verify_secs=3
        )
        cleanup.run()
        cleanup.verify()
        self.assertTrue(any("still open 3 s after" in t for t in log.of("WARNING")))

    def test_verify_confirms_when_everything_is_gone(self) -> None:
        cache = FakeCache([FakeOrder("E1")])
        cleanup, log, _, _ = run_cleanup(cache)
        cache.history = [replace(cache.open_orders[0], is_closed=True)]
        cache.open_orders = []
        self.assertEqual(cleanup.verify(), 0)
        self.assertTrue(any("all 1 cancel(s) confirmed" in t for t in log.of("INFO")))

    def test_verify_without_cancels_and_with_a_broken_cache_never_raises(self) -> None:
        cleanup, _, _, _ = run_cleanup(FakeCache([]))
        self.assertEqual(cleanup.verify(), 0)
        cache = FakeCache([FakeOrder("E1")])
        cleanup, log, _, _ = run_cleanup(cache)
        cache.order = mock.Mock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]
        self.assertEqual(cleanup.verify(), 0)
        self.assertTrue(any("cannot verify" in t for t in log.of("WARNING")))


class TestRememberedInstruments(unittest.TestCase):
    def memory(self, store: dict[str, str], scope: str = "mainnet") -> startup_cleanup.Memory:
        return startup_cleanup.Memory("T-1", scope, read=store.get, write=store.__setitem__)

    def test_a_failed_start_keeps_the_old_instrument(self) -> None:
        store: dict[str, str] = {}
        self.memory(store).store([BTC])  # run 1 left an order on BTC
        memory = self.memory(store)
        stored = memory.load()
        targets = startup_cleanup.merge(ETH, stored)  # redeploy on ETH
        memory.store(targets)  # written before the run; the callback never runs (failed start)
        self.assertEqual(self.memory(store).load(), [ETH, BTC])

    def test_a_successful_pass_drops_the_checked_instrument(self) -> None:
        store: dict[str, str] = {}
        memory = self.memory(store)
        memory.store([BTC])
        stored = memory.load()
        memory.store(startup_cleanup.merge(ETH, stored))
        done = memory.completion(ETH, stored)
        self.assertTrue(done({ETH, BTC}))
        self.assertEqual(self.memory(store).load(), [ETH])

    def test_an_instrument_that_was_not_checked_stays(self) -> None:
        store: dict[str, str] = {}
        memory = self.memory(store)
        memory.store([BTC])
        stored = memory.load()
        memory.completion(None, stored)(set())  # no deployment, BTC could not be checked
        self.assertEqual(self.memory(store).load(), [BTC])

    def test_no_deployment_and_everything_checked_leaves_an_empty_list(self) -> None:
        store: dict[str, str] = {}
        memory = self.memory(store)
        memory.store([BTC])
        memory.completion(None, memory.load())({BTC})
        self.assertEqual(self.memory(store).load(), [])

    def test_the_list_is_capped_at_four_and_deduplicated(self) -> None:
        names = [f"S{i}USDT-LINEAR.BYBIT" for i in range(6)]
        self.assertEqual(startup_cleanup.merge(names[0], names[1:]), names[:4])
        self.assertEqual(startup_cleanup.merge(BTC, [BTC, ETH, BTC]), [BTC, ETH])
        store: dict[str, str] = {}
        self.memory(store).store(names)
        self.assertEqual(self.memory(store).load(), names[:4])

    def test_the_old_single_value_format_is_read(self) -> None:
        store = {startup_cleanup.last_instrument_key("T-1", "mainnet"): BTC}
        self.assertEqual(self.memory(store).load(), [BTC])
        self.assertEqual(startup_cleanup.parse_remembered(f" {BTC} , {ETH},,"), [BTC, ETH])
        self.assertEqual(startup_cleanup.parse_remembered(""), [])

    def test_scopes_do_not_mix(self) -> None:
        store: dict[str, str] = {}
        self.memory(store, "paper").store([BTC])
        self.assertEqual(self.memory(store, "mainnet").load(), [])

    def test_a_cap_drop_is_warned_about(self) -> None:
        names = [f"S{i}USDT-LINEAR.BYBIT" for i in range(5)]
        with self.assertLogs("startup_cleanup", "WARNING") as logs:
            out = startup_cleanup.merge(names[0], names[1:], warn=True)
        self.assertEqual(out, names[:4])
        self.assertIn(names[4], logs.output[0])

    def test_a_raising_callback_is_logged_by_the_stdlib_logger(self) -> None:
        ran: list[set[str]] = []

        def boom(checked: set[str]) -> None:
            ran.append(checked)
            raise OSError("redis down")

        thread = threading.Thread(target=startup_cleanup.run_callback, args=(boom, {BTC}))
        with self.assertLogs("startup_cleanup", "WARNING") as logs:
            thread.start()
            thread.join(5)
        self.assertEqual(ran, [{BTC}])
        self.assertIn("could not record the pass: redis down", logs.output[0])

    def test_a_redis_error_is_only_a_warning(self) -> None:
        def boom(*_a: object) -> Any:
            raise OSError("redis down")

        memory = startup_cleanup.Memory("T-1", "testnet", read=boom, write=boom)
        with self.assertLogs("startup_cleanup", "WARNING"):
            self.assertEqual(memory.load(), [])
            self.assertFalse(memory.store([BTC]))
            self.assertFalse(memory.completion(BTC, [ETH])(set()))

    def test_unloaded_product_types_are_found(self) -> None:
        out = startup_cleanup.unloaded_instruments(
            (BTC, "BTC-USDT-SPOT.BYBIT"), ("LINEAR",), settings.instrument_product
        )
        self.assertEqual(out, ("BTC-USDT-SPOT.BYBIT",))
        self.assertEqual(
            startup_cleanup.unloaded_instruments(
                ("junk",), ("LINEAR",), settings.instrument_product
            ),
            ("junk",),
        )

    def test_an_unchecked_instrument_warns_and_blocks_the_all_clear_line(self) -> None:
        spot = "BTCUSDT-SPOT.BYBIT"
        cleanup, log, _, sent = run_cleanup(FakeCache([]), (BTC, spot), unchecked=(spot,))
        self.assertEqual(sent, 0)
        warnings = log.of("WARNING")
        self.assertTrue(any("cannot check " + spot in t and "by hand" in t for t in warnings))
        self.assertNotIn(startup_cleanup.NO_ORDERS_LINE, log.of("INFO"))
        self.assertEqual(cleanup.checked, {BTC})  # the other one was checked

    def test_a_cancel_failure_or_listing_failure_is_not_checked(self) -> None:
        def cancel(order: FakeOrder) -> None:
            raise RuntimeError("no")

        cleanup, _, _, _ = run_cleanup(FakeCache([FakeOrder("E1")]), cancel=cancel)
        self.assertEqual(cleanup.checked, set())
        cleanup, _, _, _ = run_cleanup(FakeCache([FakeOrder("E1")]))
        self.assertEqual(cleanup.checked, {BTC})


class FakeNode:
    def __init__(self) -> None:
        self.strategies: list[Any] = []

    def add_strategy(self, strategy: Any) -> None:
        self.strategies.append(strategy)


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestRegistration(unittest.TestCase):
    def test_mainnet_deployment_at_a_cold_start_is_active_and_the_cleanup_is_registered(
        self,
    ) -> None:
        keys = {
            "BYBIT_API_KEY": "mkey-0000000000",
            "BYBIT_API_SECRET": "msec",
            "BYBIT_MAINNET_CONFIRM": settings.MAINNET_CONFIRMATION,
        }
        doc = manifest.validate_manifest(
            make_manifest(environment="mainnet", mainnet_confirmed=True)
        )
        cfg = settings.load_settings(keys, deployment=doc, armed=False)
        self.assertFalse(cfg.deployment_paused)  # Patch D63: loaded again by itself
        self.assertTrue(cfg.deployment_active)
        targets = tuple(startup_cleanup.merge(cfg.deployment["instrument_id"], []))
        self.assertEqual(targets, (BTC,))
        node = FakeNode()
        run_node.add_platform_strategy(node, cfg, None)
        run_node.add_startup_cleanup(node, cfg, targets)
        self.assertEqual(len(node.strategies), 1)
        self.assertIsInstance(node.strategies[0], startup_cleaner.StartupCleaner)

    def test_cleanup_is_registered_before_the_platform_strategy(self) -> None:
        import inspect

        source = inspect.getsource(run_node.build_node)
        # (Patch 3.0: the call is `cleaner = add_startup_cleanup(` and the multi engine registers its
        # start-up strategies with `add_multi_strategies`, also after the cleanup)
        cleanup = source.index("add_startup_cleanup(")
        self.assertLess(cleanup, source.index("add_platform_strategy(node"))
        self.assertLess(cleanup, source.index("add_multi_strategies(node"))

    def test_no_deployment_and_a_previous_instrument_is_still_cleaned(self) -> None:
        cfg = settings.load_settings({}, runtime=runtime_doc("testnet"), stored_credentials=creds())
        self.assertIsNone(cfg.deployment)
        targets = tuple(startup_cleanup.merge(None, [ETH]))
        node = FakeNode()
        run_node.add_startup_cleanup(node, cfg, targets)
        self.assertEqual(node.strategies[0]._instruments, (ETH,))

    def test_no_instruments_registers_nothing(self) -> None:
        cfg = settings.load_settings({}, runtime=runtime_doc("testnet"), stored_credentials=creds())
        node = FakeNode()
        run_node.add_startup_cleanup(node, cfg, ())
        self.assertEqual(node.strategies, [])

    def test_unloaded_product_type_is_handed_to_the_cleaner(self) -> None:
        cfg = settings.load_settings({}, runtime=runtime_doc("testnet"), stored_credentials=creds())
        spot = "BTCUSDT-SPOT.BYBIT"
        self.assertNotIn("SPOT", cfg.product_types)
        node = FakeNode()
        run_node.add_startup_cleanup(node, cfg, (BTC, spot))
        self.assertEqual(node.strategies[0]._unchecked, (spot,))

    def test_banner_says_no_new_orders(self) -> None:
        cfg = settings.load_settings({}, runtime=runtime_doc("testnet"), stored_credentials=creds())
        self.assertIn("no new orders", run_node.node_mode(cfg))

    def test_data_only_node_has_nothing_to_clean(self) -> None:
        cfg = settings.load_settings({}, runtime=runtime_doc("testnet"))  # no API keys
        self.assertFalse(cfg.has_exec_client)
        node = FakeNode()
        run_node.add_startup_cleanup(node, cfg, (BTC,))
        self.assertEqual(node.strategies, [])

    def test_paper_mode_registers_and_is_a_harmless_no_op(self) -> None:
        cfg = settings.load_settings({}, runtime=runtime_doc("demo"))
        self.assertTrue(cfg.paper)
        node = FakeNode()
        run_node.add_startup_cleanup(node, cfg, (BTC,))
        self.assertEqual(len(node.strategies), 1)
        # the in-memory sandbox cache holds no order: one INFO line, no cancel request
        _, log, cancelled, sent = run_cleanup(FakeCache([]))
        self.assertEqual((sent, cancelled), (0, []))
        self.assertEqual(log.of("WARNING"), [])

    def test_strategy_id_cannot_collide_with_a_platform_strategy(self) -> None:
        config = startup_cleaner.StartupCleanerConfig(instruments=(BTC,))
        self.assertEqual(str(config.strategy_id), "STARTUP_CLEANUP-D16")
        self.assertFalse(
            str(config.strategy_id).endswith("-001")
        )  # the default tag of other strategies


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestEngineIntegration(unittest.TestCase):
    """
    The cancel request reaches a real execution engine: a strategy that does not own the orders
    cancels them through the cleanup, a default-tag strategy runs alongside without a conflict.
    """

    def build(self) -> tuple[Any, Any]:
        from nautilus_trader.backtest import BacktestEngine
        from nautilus_trader.common import LoggerConfig, LogLevel
        from nautilus_trader.config import BacktestEngineConfig
        from nautilus_trader.execution import MakerTakerFeeModel
        from nautilus_trader.model import (
            AccountType,
            Bar,
            BarType,
            CryptoPerpetual,
            Currency,
            InstrumentId,
            Money,
            OmsType,
            Price,
            Quantity,
            Symbol,
            TraderId,
            Venue,
        )

        btc, usdt = Currency.from_str("BTC"), Currency.from_str("USDT")
        instrument = CryptoPerpetual(
            instrument_id=InstrumentId.from_str(BTC),
            raw_symbol=Symbol("BTCUSDT"),
            base_currency=btc,
            quote_currency=usdt,
            settlement_currency=usdt,
            is_inverse=False,
            price_precision=2,
            size_precision=3,
            price_increment=Price.from_str("0.10"),
            size_increment=Quantity.from_str("0.001"),
            ts_event=0,
            ts_init=0,
            multiplier=Quantity.from_int(1),
            lot_size=Quantity.from_str("0.001"),
            max_quantity=Quantity.from_str("1500.000"),
            min_quantity=Quantity.from_str("0.001"),
            min_notional=Money.from_str("5.00000000 USDT"),
            max_price=Price.from_str("1999999.80"),
            min_price=Price.from_str("0.10"),
            margin_init=Decimal("0.1"),
            margin_maint=Decimal("0.1"),
        )
        bar_type = BarType.from_str(f"{BTC}-1-MINUTE-LAST-EXTERNAL")
        t0, step = 1_760_000_000_000_000_000, 60_000_000_000
        bars = [
            Bar(
                bar_type,
                Price.from_str("60000.0"),
                Price.from_str("60010.0"),
                Price.from_str("59990.0"),
                Price.from_str("60000.0"),
                Quantity.from_str("1.000"),
                t0 + (k + 1) * step,
                t0 + (k + 1) * step,
            )
            for k in range(12)
        ]
        engine = BacktestEngine(
            BacktestEngineConfig(
                trader_id=TraderId.from_str("BACKTESTER-001"),
                logging=LoggerConfig(stdout_level=LogLevel.ERROR, is_colored=False),
            )
        )
        engine.add_venue(
            venue=Venue("BYBIT"),
            oms_type=OmsType.NETTING,
            account_type=AccountType.MARGIN,
            starting_balances=[Money.from_decimal(Decimal(10000), usdt)],
            base_currency=usdt,
            default_leverage=Decimal(1),
            fee_model=MakerTakerFeeModel(
                maker_rate=Decimal("0.0002"), taker_rate=Decimal("0.00055")
            ),
        )
        engine.add_instrument(instrument)
        engine.add_data(bars)
        return engine, (instrument, bar_type)

    def test_cancel_reaches_the_engine_and_the_check_runs(self) -> None:
        from nautilus_trader.config import StrategyConfig
        from nautilus_trader.model import OrderSide, Price, Quantity, StrategyId
        from nautilus_trader.trading import Strategy

        engine, (instrument, bar_type) = self.build()

        class Placer(Strategy):
            """
            Owns the orders (another strategy id than the cleanup, like an earlier run's orders).
            """

            def __init__(self) -> None:
                super().__init__(StrategyConfig(strategy_id=StrategyId("PLACER-002")))
                self.n = 0

            def on_start(self) -> None:
                self.subscribe_bars(bar_type)

            def on_bar(self, bar: Any) -> None:
                self.n += 1
                if self.n == 1:
                    for px in ("50000.0", "49000.0"):
                        self.submit_order(
                            self.order_factory.limit(
                                instrument.id,
                                OrderSide.BUY,
                                Quantity.from_str("0.010"),
                                Price.from_str(px),
                            )
                        )

        class Bystander(Strategy):
            """
            A strategy with the DEFAULT id/tag (like a generated platform strategy).
            """

            def on_start(self) -> None:
                self.subscribe_bars(bar_type)

        class Cleaner(startup_cleaner.StartupCleaner):
            def __init__(self) -> None:
                super().__init__(
                    startup_cleaner.StartupCleanerConfig(instruments=(BTC,), on_done=done.append)
                )
                self.n = 0
                self.sent = -1

            def on_start(self) -> None:  # the engine has no orders at start: run it on bar 3
                self.subscribe_bars(bar_type)

            def on_bar(self, bar: Any) -> None:
                self.n += 1
                if self.n == 3:
                    self.sent = self.cleanup()

        done: list[set[str]] = []
        cleaner = Cleaner()
        verified: list[int] = []
        real_verify = startup_cleanup.Cleanup.verify

        def spy(self_: startup_cleanup.Cleanup) -> int:
            left = real_verify(self_)
            verified.append(left)
            return left

        engine.add_strategy(Placer())
        engine.add_strategy(Bystander())
        engine.add_strategy(cleaner)
        with mock.patch.object(startup_cleanup.Cleanup, "verify", spy):
            engine.run()
        orders = engine.cache.orders()
        self.assertEqual(cleaner.sent, 2)
        self.assertEqual(len(orders), 2)
        self.assertTrue(
            all("CANCELED" in str(o.status) for o in orders), [o.status for o in orders]
        )
        time.sleep(0.2)  # the callback runs in a daemon thread
        self.assertEqual(done, [{BTC}])
        self.assertEqual(verified, [0])  # the 10 s check ran and found nothing left

    def test_cleanup_more_cancels_for_an_instrument_added_later_and_its_check_runs(self) -> None:
        # Patch 3.0: the multi engine runs one more pass per deployment it adds while the node runs
        from nautilus_trader.config import StrategyConfig
        from nautilus_trader.model import OrderSide, Price, Quantity, StrategyId
        from nautilus_trader.trading import Strategy

        engine, (instrument, bar_type) = self.build()

        class Placer(Strategy):
            def __init__(self) -> None:
                super().__init__(StrategyConfig(strategy_id=StrategyId("PLACER-002")))
                self.n = 0

            def on_start(self) -> None:
                self.subscribe_bars(bar_type)

            def on_bar(self, bar: Any) -> None:
                self.n += 1
                if self.n == 1:
                    self.submit_order(
                        self.order_factory.limit(
                            instrument.id,
                            OrderSide.BUY,
                            Quantity.from_str("0.010"),
                            Price.from_str("50000.0"),
                        )
                    )

        done: list[set[str]] = []

        class Cleaner(startup_cleaner.StartupCleaner):
            def __init__(self) -> None:
                super().__init__(startup_cleaner.StartupCleanerConfig(instruments=()))
                self.n = 0
                self.sent = -1

            def on_start(self) -> None:
                self.subscribe_bars(bar_type)

            def on_bar(self, bar: Any) -> None:
                self.n += 1
                if self.n == 3:
                    self.sent = self.cleanup_more((BTC,), on_done=done.append)

        cleaner = Cleaner()
        verified: list[int] = []
        real_verify = startup_cleanup.Cleanup.verify

        def spy(self_: startup_cleanup.Cleanup) -> int:
            left = real_verify(self_)
            verified.append(left)
            return left

        engine.add_strategy(Placer())
        engine.add_strategy(cleaner)
        with mock.patch.object(startup_cleanup.Cleanup, "verify", spy):
            engine.run()
        orders = engine.cache.orders()
        self.assertEqual(cleaner.sent, 1)
        self.assertEqual([str(o.status) for o in orders], ["CANCELED"])
        time.sleep(0.2)
        self.assertEqual(done, [{BTC}])
        self.assertEqual(verified, [0])  # the timer of the extra pass fired and found nothing left


if __name__ == "__main__":
    unittest.main()
