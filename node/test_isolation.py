"""
Host-side tests (no Nautilus needed) of Patch 3.3, isolation and risk for several deployments: the handler
watchdog, the per-deployment order budget, the guard that wraps a strategy, the planning of chunked
closes and the engine's kill switch, budget shares and watchdog (with a fake host standing in for the
node's Controller). The real-node tests are in `test_deployment_controller.py`.

Run from the `node/` directory with `python -m unittest -v test_isolation`.
"""

from __future__ import annotations

import logging
import tempfile
import threading
import time
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any

import deployment_engine as engine_mod
import isolation
import startup_cleanup
from test_deployment_engine import BTC, ETH, SOL, FakeHost, FakeStrategy, dep, open_gate

import manifest
import settings

KILL_ID = "kill-0001-aaaa"


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, secs: float) -> None:
        self.now += secs


class TestConfig(unittest.TestCase):
    def test_defaults_and_the_environment(self) -> None:
        config = isolation.IsolationConfig.from_env({})
        self.assertEqual(
            (config.node_order_rate, config.p99_ms, config.call_ms, config.auto_pause),
            (20.0, 200.0, 2000.0, False),
        )
        config = isolation.IsolationConfig.from_env(
            {
                "NODE_ORDER_RATE": "40",
                "NODE_WATCHDOG_P99_MS": "150",
                "NODE_WATCHDOG_CALL_MS": "1000",
                "NODE_WATCHDOG_AUTO_PAUSE": "true",
            }
        )
        self.assertEqual(
            (config.node_order_rate, config.p99_ms, config.call_ms, config.auto_pause),
            (40.0, 150.0, 1000.0, True),
        )

    def test_auto_pause_is_off_unless_asked_for(self) -> None:
        for value in ("", "0", "no", "false", "garbage"):
            self.assertFalse(
                isolation.IsolationConfig.from_env({"NODE_WATCHDOG_AUTO_PAUSE": value}).auto_pause
            )

    def test_bad_numbers_fall_back_to_the_defaults(self) -> None:
        with self.assertLogs("isolation", "WARNING"):
            config = isolation.IsolationConfig.from_env(
                {
                    "NODE_ORDER_RATE": "fast",
                    "NODE_WATCHDOG_P99_MS": "-3",
                    "NODE_WATCHDOG_CALL_MS": "nan",
                }
            )
        self.assertEqual(
            (config.node_order_rate, config.p99_ms, config.call_ms), (20.0, 200.0, 2000.0)
        )

    def test_the_node_submit_rate_is_never_below_a_start_up_deployments_rate(self) -> None:
        config = isolation.IsolationConfig(node_order_rate=20)
        self.assertEqual(isolation.node_submit_rate(config, []), "20/00:00:01")
        self.assertEqual(isolation.node_submit_rate(config, ["10/00:00:01"]), "20/00:00:01")
        self.assertEqual(
            isolation.node_submit_rate(config, ["50/00:00:01", "10/00:00:01"]), "50/00:00:01"
        )
        self.assertEqual(isolation.node_submit_rate(config, ["600/00:01:00"]), "20/00:00:01")
        self.assertEqual(isolation.node_submit_rate(config, ["bad"]), "20/00:00:01")
        self.assertEqual(isolation.rate_per_second("30/00:00:02"), 15.0)


class TestHandlerWatch(unittest.TestCase):
    def watch(self, clock: Clock, **kw: Any) -> isolation.HandlerWatch:
        kw.setdefault("busy_share", 10.0)  # the share-of-window alert has its own tests
        return isolation.HandlerWatch(clock=clock, **kw)

    def test_p50_p99_and_max_over_the_window(self) -> None:
        clock = Clock()
        watch = self.watch(clock)
        for ms in range(1, 101):  # 1..100 ms
            watch.record("on_bar", float(ms))
        snap = watch.snapshot()
        self.assertEqual(
            (snap["calls"], snap["p50_ms"], snap["p99_ms"], snap["max_ms"]),
            (100, 50.0, 99.0, 100.0),
        )
        self.assertIsNone(snap["alert"])
        self.assertEqual(snap["worst_handler"], "on_bar")

    def test_old_calls_leave_the_window(self) -> None:
        clock = Clock()
        watch = self.watch(clock, window_secs=60)
        watch.record("on_bar", 500.0)
        clock.advance(61)
        watch.record("on_bar", 1.0)
        snap = watch.snapshot()
        self.assertEqual((snap["calls"], snap["max_ms"]), (1, 1.0))
        self.assertEqual(snap["max_ever_ms"], 500.0)  # the lifetime maximum is kept

    def test_a_p99_over_the_limit_alerts_only_with_enough_calls(self) -> None:
        clock = Clock()
        watch = self.watch(clock, p99_ms=200, call_ms=2000)
        for _ in range(isolation.MIN_SAMPLES - 1):
            watch.record("on_quote", 300.0)
        self.assertIsNone(watch.snapshot()["alert"])  # too few calls to judge a p99
        watch.record("on_quote", 300.0)
        alert = watch.snapshot()["alert"]
        self.assertIn("p99 handler time 300 ms", alert)
        self.assertIn("on_quote", alert)
        # the alert clears when the slow calls leave the window
        clock.advance(61)
        self.assertIsNone(watch.snapshot()["alert"])

    def test_one_call_over_the_limit_alerts_and_the_alert_stays_for_five_minutes(self) -> None:
        clock = Clock()
        watch = self.watch(clock, p99_ms=200, call_ms=2000)
        watch.record("on_bar", 2500.0)
        alert = watch.snapshot()["alert"]
        self.assertIn("on_bar took 2500 ms in one call", alert)
        clock.advance(200)
        watch.record("on_bar", 1.0)
        self.assertIn("took 2500 ms", watch.snapshot()["alert"])
        clock.advance(101)
        self.assertIsNone(watch.snapshot()["alert"])
        self.assertEqual(watch.snapshot()["slow_calls"], 1)

    def test_a_fast_handler_is_never_flagged(self) -> None:
        clock = Clock()
        watch = self.watch(clock)
        for _ in range(500):
            watch.record("on_bar", 0.2)
        self.assertIsNone(watch.snapshot()["alert"])


class TestBusyShare(unittest.TestCase):
    def test_a_slow_handler_with_few_calls_is_flagged_by_the_share_of_the_window(self) -> None:
        clock = Clock()
        watch = isolation.HandlerWatch(clock=clock)
        for _ in range(3):  # 3 calls of 2 s inside 10 s: too few for a p99, but 60 % of the loop
            clock.advance(1.0)
            watch.record("_on_probe_alert", 1900.0)
            clock.advance(1.0)
        snap = watch.snapshot()
        self.assertGreater(snap["busy_share"], 0.5)
        self.assertIn("handlers used", snap["alert"] or "")
        self.assertIn("_on_probe_alert", snap["alert"])

    def test_a_busy_share_below_the_limit_or_old_calls_do_not_alert(self) -> None:
        clock = Clock()
        watch = isolation.HandlerWatch(clock=clock)
        for _ in range(100):
            watch.record("on_bar", 10.0)  # 1 s of 10 s
        self.assertAlmostEqual(watch.snapshot()["busy_share"], 0.1, places=2)
        self.assertIsNone(watch.snapshot()["alert"])
        watch.record("on_bar", 6000.0)
        clock.advance(
            11.0
        )  # the long call left the 10 s window (the single-call alert is another rule)
        self.assertEqual(watch.snapshot()["busy_share"], 0.0)

    def test_the_single_call_alert_comes_first(self) -> None:
        clock = Clock()
        watch = isolation.HandlerWatch(clock=clock, call_ms=2000)
        watch.record("on_bar", 9000.0)
        self.assertIn("in one call", watch.snapshot()["alert"])


class TestMinimumQuantity(unittest.TestCase):
    D = Decimal

    def plan(self, remaining: str, cap: float, min_qty: str, pending: str = "0") -> Any:
        return isolation.plan_close(
            self.D(remaining), self.D(pending), 100.0, cap, self.D("0.1"), min_qty=self.D(min_qty)
        )

    def test_a_small_last_chunk_is_merged_when_it_stays_within_the_cap_rule(self) -> None:
        # chunk 20 (cap 2100 at 100 -> 19.9), remaining 20.2 -> 19.9 + 0.3, min 0.5: merge would be 20.2 > 19.9
        chunks, unsent = self.plan("10.2", 2100.0, "0.5")  # chunk 19.9: one chunk of 10.2
        self.assertEqual((chunks, unsent), ([self.D("10.2")], self.D(0)))
        chunks, unsent = self.plan(
            "20.1", 1100.0, "0.5"
        )  # chunk 10.4: 10.4 + 9.7 -> fine, no small tail
        self.assertEqual(unsent, self.D(0))
        self.assertEqual(sum(chunks), self.D("20.1"))

    def test_a_small_tail_is_rebalanced_so_that_every_chunk_reaches_the_minimum(self) -> None:
        # chunk 9.5 (cap 1000): 9.5 + 9.5 + 0.2 with min 0.5 -> 9.5 + 9.2 + 0.5... the previous gives up the difference
        chunks, unsent = self.plan("19.2", 1000.0, "0.5")
        self.assertEqual(unsent, self.D(0))
        self.assertEqual(sum(chunks), self.D("19.2"))
        self.assertTrue(all(c >= self.D("0.5") for c in chunks))
        self.assertTrue(all(c <= self.D("9.5") for c in chunks))

    def test_a_remainder_below_the_minimum_with_nothing_to_rebalance_is_reported_not_sent(
        self,
    ) -> None:
        chunks, unsent = self.plan("0.3", 1000.0, "0.5")
        self.assertEqual((chunks, unsent), ([], self.D("0.3")))
        # a tail left after a pending order covered most of the position
        chunks, unsent = self.plan("10", 1000.0, "0.5", pending="9.8")
        self.assertEqual((chunks, unsent), ([], self.D("0.2")))

    def test_without_a_minimum_nothing_changes(self) -> None:
        self.assertEqual(
            isolation.plan_close_chunks(self.D("19.2"), self.D(0), 100.0, 1000.0, self.D("0.1")),
            [self.D("9.5"), self.D("9.5"), self.D("0.2")],
        )


class TestOrderBudget(unittest.TestCase):
    def test_the_rate_is_the_smaller_of_the_own_rate_and_the_share(self) -> None:
        budget = isolation.OrderBudget(own_rate=10, node_rate=20)
        self.assertEqual(budget.rate, 10.0)  # alone: its own 10/s
        budget.set_share(4)
        self.assertEqual((budget.share, budget.rate), (5.0, 5.0))
        budget.set_share(40)  # never below one new order per second
        self.assertEqual(budget.rate, 1.0)
        budget.set_share(1)
        self.assertEqual(budget.rate, 10.0)

    def test_entries_beyond_the_bucket_are_dropped_and_refill_over_time(self) -> None:
        clock = Clock()
        budget = isolation.OrderBudget(own_rate=2, node_rate=20, clock=clock)
        self.assertEqual(budget.capacity, 3.0)
        self.assertEqual([budget.allow(False) for _ in range(5)], [True, True, True, False, False])
        self.assertEqual((budget.submitted, budget.dropped), (3, 2))
        clock.advance(1.0)  # 2 orders per second come back
        self.assertEqual([budget.allow(False) for _ in range(3)], [True, True, False])

    def test_exits_are_never_dropped(self) -> None:
        clock = Clock()
        budget = isolation.OrderBudget(own_rate=1, node_rate=1, clock=clock)
        for _ in range(3):
            budget.allow(False)
        self.assertFalse(budget.allow(False))
        self.assertTrue(all(budget.allow(True) for _ in range(50)))
        self.assertEqual((budget.exits, budget.dropped), (50, 1))

    def test_the_snapshot_alerts_on_recent_drops(self) -> None:
        clock = Clock()
        budget = isolation.OrderBudget(own_rate=1, node_rate=1, clock=clock)
        for _ in range(5):
            budget.allow(False)
        snap = budget.snapshot()
        self.assertEqual(snap["dropped_recent"], 2)
        self.assertIn("exceeded its budget of 1.0 orders per second", snap["alert"])
        clock.advance(isolation.DROP_ALERT_SECS + 1)
        self.assertIsNone(budget.snapshot()["alert"])
        self.assertEqual(budget.snapshot()["dropped"], 2)  # the total stays

    def test_a_runaway_deployment_does_not_use_the_budget_of_another(self) -> None:
        clock = Clock()
        runaway = isolation.OrderBudget(5, 20, clock=clock)
        quiet = isolation.OrderBudget(5, 20, clock=clock)
        for budget in (runaway, quiet):
            budget.set_share(4)
        for _ in range(1000):
            runaway.allow(False)
        self.assertEqual(runaway.submitted, 5)  # one second of its own 5/s, nothing more
        self.assertTrue(all(quiet.allow(False) for _ in range(5)))


class FakeBase:
    """
    Stands in for rc9's Strategy: the methods the guard routes (`submit_order`, `submit_order_list`).
    """

    def __init__(self) -> None:
        self.sent: list[Any] = []

    def submit_order(self, order: Any, *args: Any, **kwargs: Any) -> str:
        self.sent.append(order)
        return "sent"

    def submit_order_list(self, order_list: Any, *args: Any, **kwargs: Any) -> str:
        self.sent.append(order_list)
        return "sent-list"


class Order:
    def __init__(self, reduce_only: bool = False) -> None:
        self.is_reduce_only = reduce_only


class OrderList:
    def __init__(self, *orders: Order) -> None:
        self.orders = list(orders)


def make_class() -> type:
    class Strategy(FakeBase):
        def on_start(self) -> str:
            return "start"

        def on_bar(self, bar: Any) -> str:
            return f"bar {bar}"

        def _on_alert(self, event: Any) -> str:
            return "alert"

        def helper(self) -> str:
            return "plain"

    return Strategy


class TestGuardAndInstall(unittest.TestCase):
    def guard(self, clock: Clock | None = None, **kw: Any) -> isolation.Guard:
        config = isolation.IsolationConfig(node_order_rate=20, **kw)
        return isolation.new_guard(
            "dep", "10/00:00:01", config, clock=clock or Clock(), log_error=lambda t: None
        )

    def test_handlers_are_timed_and_lifecycle_callbacks_are_not(self) -> None:
        cls = make_class()
        strategy = cls()
        guard = self.guard()
        self.assertTrue(isolation.install(strategy, guard))
        self.assertEqual(strategy.on_bar(7), "bar 7")
        self.assertEqual(strategy._on_alert(None), "alert")
        self.assertEqual(strategy.on_start(), "start")
        self.assertEqual(strategy.helper(), "plain")
        names = [name for _, _, name in guard.watch._samples]
        self.assertEqual(names, ["on_bar", "_on_alert"])
        self.assertIs(strategy._isolation, guard)

    def test_a_raising_handler_is_still_timed_and_still_raises(self) -> None:
        cls = make_class()

        def on_quote(self: Any, quote: Any) -> None:
            raise ValueError("boom")

        cls.on_quote = on_quote  # type: ignore[attr-defined]
        strategy = cls()
        guard = self.guard()
        isolation.install(strategy, guard)
        with self.assertRaises(ValueError):
            strategy.on_quote(None)
        self.assertEqual(guard.watch.calls_total, 1)

    def test_installing_twice_does_not_wrap_twice(self) -> None:
        cls = make_class()
        strategy = cls()
        guard = self.guard()
        self.assertTrue(isolation.install(strategy, guard))
        self.assertFalse(isolation.install(strategy, guard))
        strategy.on_bar(1)
        self.assertEqual(guard.watch.calls_total, 1)

    def test_two_deployments_have_their_own_class_and_their_own_numbers(self) -> None:
        a, b = make_class()(), make_class()()
        guard_a, guard_b = self.guard(), self.guard()
        isolation.install(a, guard_a)
        isolation.install(b, guard_b)
        a.on_bar(1)
        a.on_bar(2)
        b.on_bar(3)
        self.assertEqual((guard_a.watch.calls_total, guard_b.watch.calls_total), (2, 1))

    def test_orders_pass_until_the_budget_is_empty_and_exits_always_pass(self) -> None:
        clock = Clock()
        strategy = make_class()()
        guard = self.guard(clock)
        isolation.install(strategy, guard)
        capacity = int(guard.budget.capacity)
        results = [strategy.submit_order(Order()) for _ in range(capacity + 4)]
        self.assertEqual(results.count("sent"), capacity)
        self.assertEqual(results.count(None), 4)
        self.assertEqual(strategy.submit_order(Order(reduce_only=True)), "sent")
        self.assertEqual(len(strategy.sent), capacity + 1)
        self.assertEqual(guard.budget.dropped, 4)

    def test_an_order_list_counts_as_an_entry_unless_every_order_reduces(self) -> None:
        strategy = make_class()()
        guard = self.guard()
        isolation.install(strategy, guard)
        self.assertEqual(
            strategy.submit_order_list(OrderList(Order(True), Order(True))), "sent-list"
        )
        self.assertEqual(guard.budget.exits, 1)
        self.assertEqual(
            strategy.submit_order_list(OrderList(Order(True), Order(False))), "sent-list"
        )
        self.assertEqual(guard.budget.submitted, 1)

    def test_kill_mode_refuses_entries_and_keeps_exits(self) -> None:
        strategy = make_class()()
        guard = self.guard()
        isolation.install(strategy, guard)
        guard.killing = True
        self.assertIsNone(strategy.submit_order(Order()))
        self.assertEqual(strategy.submit_order(Order(reduce_only=True)), "sent")
        self.assertEqual(guard.status()[1]["blocked"], "kill")

    def test_a_pause_refuses_entries_and_keeps_exits(self) -> None:
        strategy = make_class()()
        guard = self.guard()
        isolation.install(strategy, guard)
        self.assertTrue(guard.pause("slow"))
        self.assertFalse(guard.pause("slower"))  # already paused
        self.assertIsNone(strategy.submit_order(Order()))
        self.assertEqual(strategy.submit_order(Order(True)), "sent")
        self.assertEqual(guard.status()[0]["paused"], "slow")

    def test_a_dropped_order_is_logged_at_most_once_every_few_seconds(self) -> None:
        clock = Clock()
        seen: list[str] = []
        config = isolation.IsolationConfig()
        guard = isolation.new_guard("dep", "1/00:00:01", config, clock=clock, log_error=seen.append)
        guard.killing = True
        for _ in range(100):
            guard.admit(False)
        self.assertEqual(len(seen), 1)
        clock.advance(isolation.LOG_EVERY_SECS + 0.1)
        guard.admit(False)
        self.assertEqual(len(seen), 2)

    def test_the_status_has_the_numbers_the_ui_shows(self) -> None:
        guard = self.guard()
        watchdog, budget = guard.status()
        for key in (
            "p50_ms",
            "p99_ms",
            "max_ms",
            "alert",
            "calls",
            "slow_calls",
            "paused",
            "auto_pause",
        ):
            self.assertIn(key, watchdog)
        for key in (
            "rate_per_sec",
            "own_rate_per_sec",
            "share_per_sec",
            "submitted",
            "dropped",
            "alert",
        ):
            self.assertIn(key, budget)
        self.assertTrue(guard.status()[0]["auto_pause"] is False)


class TestKillChunks(unittest.TestCase):
    D = Decimal

    def test_without_a_cap_one_order_closes_everything(self) -> None:
        self.assertEqual(
            isolation.plan_close_chunks(self.D("3"), self.D(0), 100.0, None, self.D("0.001")),
            [self.D("3")],
        )

    def test_the_cap_splits_into_chunks_of_at_most_95_percent(self) -> None:
        # cap 1000 at price 100 -> 9.5 per chunk
        chunks = isolation.plan_close_chunks(self.D("25"), self.D(0), 100.0, 1000.0, self.D("0.1"))
        self.assertEqual(chunks, [self.D("9.5"), self.D("9.5"), self.D("6.0")])
        self.assertEqual(sum(chunks), self.D("25.0"))

    def test_what_is_already_pending_is_not_sent_again(self) -> None:
        chunks = isolation.plan_close_chunks(
            self.D("25"), self.D("19"), 100.0, 1000.0, self.D("0.1")
        )
        self.assertEqual(chunks, [self.D("6")])
        self.assertEqual(
            isolation.plan_close_chunks(self.D("5"), self.D("5"), 100.0, 1000.0, self.D("0.1")), []
        )

    def test_at_most_five_chunks_per_call(self) -> None:
        chunks = isolation.plan_close_chunks(
            self.D("1000"), self.D(0), 100.0, 1000.0, self.D("0.1")
        )
        self.assertEqual(len(chunks), isolation.KILL_CHUNKS_PER_TICK)

    def test_a_cap_below_one_lot_sends_nothing(self) -> None:
        self.assertEqual(
            isolation.plan_close_chunks(self.D("1"), self.D(0), 100.0, 5.0, self.D("1")), []
        )


class GuardedStrategy(FakeStrategy):
    """
    A fake strategy carrying the isolation guard the node attaches.
    """

    def __init__(self, owner: int, guard: isolation.Guard | None) -> None:
        super().__init__(owner)
        self._isolation = guard


class KillHost(FakeHost):
    def __init__(self, clock: Clock, config: isolation.IsolationConfig) -> None:
        super().__init__()
        self.clock = clock
        self.config = config
        self.inspect: dict[str, int] = {"orders_open": 0, "positions_open": 0}
        self.polls: list[dict[str, Any]] = []
        self.removed_calls: list[tuple[str, bool]] = []
        self.cancels = 0
        self.fail_begin = False
        self.fail_retry = False
        self.retries: list[str] = []

    def build(self, m: dict[str, Any]) -> tuple[Any, Any]:
        strategy, saver = super().build(m)
        guard = isolation.new_guard(
            m["deployment_id"], m["risk"]["max_order_submit_rate"], self.config, clock=self.clock
        )
        wrapped = GuardedStrategy(0, guard)
        self.strategies[m["deployment_id"]] = wrapped
        del strategy
        return wrapped, saver

    def kill_inspect(self, m: dict[str, Any], strategy_id: str) -> dict[str, int]:
        self.calls.append(("inspect", strategy_id))
        return dict(self.inspect)

    def kill_begin(self, m: dict[str, Any], strategy_id: str, strategy: Any) -> dict[str, Any]:
        self.calls.append(("kill_begin", strategy_id))
        if self.fail_begin:
            raise RuntimeError("exit refused")
        return {
            "steps": [{"step": "disable_new_orders", "ok": True, "detail": "x"}],
            "before": dict(self.inspect),
            "settled": not any(self.inspect.values()),
        }

    def kill_poll(self, m: dict[str, Any], strategy_id: str, strategy: Any) -> dict[str, Any]:
        self.calls.append(("kill_poll", strategy_id))
        if self.polls:
            return self.polls.pop(0)
        return {"done": True, "orders_open": 0, "positions_open": 0}

    def kill_retry(self, m: dict[str, Any], strategy_id: str, strategy: Any) -> None:
        self.retries.append(strategy_id)
        if self.fail_retry:
            raise RuntimeError("retry refused")

    def removed(self, m: dict[str, Any], replaced: bool) -> dict[str, Any]:
        self.removed_calls.append((m["instrument_id"], replaced))
        return {"cleanup_cancels": self.cancels}


class KillCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.clock = Clock()
        self.config = isolation.IsolationConfig(node_order_rate=20, p99_ms=50, call_ms=100)
        self.host = KillHost(self.clock, self.config)
        self.engine = engine_mod.Engine(
            self.dir,
            self.host,
            open_gate,
            min_readd_secs=0,
            mono=self.clock,
            kill_timeout=30,
        )

    def put(self, m: dict[str, Any]) -> None:
        manifest.write_deployment(self.dir, m)

    def tick(self, times: int = 1, advance: float = 1.0) -> None:
        for _ in range(times):
            self.clock.advance(advance)
            self.engine.tick()

    def item(self, n: int, instrument: str = BTC) -> engine_mod.Item:
        return self.engine.items[dep(n, instrument)["deployment_id"]]

    def kill(self, n: int, kill_id: str = KILL_ID) -> None:
        manifest.write_kill_request(
            self.dir, dep(n)["deployment_id"], kill_id, "2026-11-06T10:00:00Z", "test"
        )

    def start_two(self) -> None:
        self.put(dep(1, BTC))
        self.put(dep(2, ETH))
        self.tick(2)
        self.assertEqual(self.item(1).state, engine_mod.STATE_LOADED)
        self.assertEqual(self.item(2, ETH).state, engine_mod.STATE_LOADED)

    def record(self, n: int, instrument: str = BTC) -> dict[str, Any]:
        return next(
            r for r in self.engine.records() if r["id"] == dep(n, instrument)["deployment_id"]
        )


class TestKillSwitch(KillCase):
    def test_a_kill_with_open_orders_and_a_position_reports_every_step(self) -> None:
        self.start_two()
        self.host.inspect = {"orders_open": 2, "positions_open": 1}
        self.host.polls = [{"done": False, "orders_open": 0, "positions_open": 1}]
        self.host.cancels = 3
        self.kill(1)
        self.tick()  # begin: the new orders are off, the exit starts
        guard = self.item(1).guard
        self.assertTrue(guard.killing)
        self.assertEqual(self.item(1).state, engine_mod.STATE_LOADED)
        self.assertEqual(self.record(1)["kill"]["state"], "running")
        self.tick()  # still closing the position
        self.assertEqual(self.item(1).state, engine_mod.STATE_LOADED)
        self.tick()  # done: removed
        item = self.item(1)
        self.assertEqual(item.state, engine_mod.STATE_KILLED)
        self.assertIsNone(item.strategy_id)
        report = self.record(1)["kill"]
        self.assertEqual(report["state"], "done")
        self.assertTrue(report["ok"], report)
        self.assertEqual(
            (report["orders_cancelled"], report["positions_closed"], report["errors"]), (2, 1, [])
        )
        steps = {s["step"]: s for s in report["steps"]}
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
        self.assertEqual(
            (steps["cancel_orders"]["opened"], steps["cancel_orders"]["cancelled"]), (2, 2)
        )
        self.assertEqual(
            (steps["close_positions"]["opened"], steps["close_positions"]["closed"]), (1, 1)
        )
        self.assertEqual(steps["cleanup_orders"]["cancel_requests"], 3)
        self.assertEqual(self.host.removed_calls, [(BTC, False)])
        self.assertEqual(self.record(1)["state"], "killed")
        self.assertFalse(self.record(1)["orders_enabled"])

    def test_the_other_deployment_keeps_running_untouched(self) -> None:
        self.start_two()
        other = self.item(2, ETH)
        strategy = other.strategy
        self.host.calls.clear()
        self.host.inspect = {"orders_open": 0, "positions_open": 0}
        self.kill(1)
        self.tick(3)
        self.assertEqual(self.item(1).state, engine_mod.STATE_KILLED)
        self.assertIs(self.item(2, ETH), other)
        self.assertEqual(other.state, engine_mod.STATE_LOADED)
        self.assertIs(other.strategy, strategy)
        self.assertFalse(other.guard.killing)
        self.assertNotIn(("stop", other.strategy_id), self.host.calls)
        self.assertEqual(
            [c for c in self.host.calls if c[0] == "stop"],
            [("stop", "GraphStrategy-" + manifest.slot_for(BTC))],
        )

    def test_nothing_to_exit_finishes_in_one_tick(self) -> None:
        self.start_two()
        self.kill(1)
        self.tick()
        self.assertEqual(self.item(1).state, engine_mod.STATE_KILLED)
        report = self.record(1)["kill"]
        self.assertTrue(report["ok"])
        self.assertEqual((report["orders_cancelled"], report["positions_closed"]), (0, 0))

    def test_a_killed_deployment_keeps_its_coin_until_its_manifest_is_removed(self) -> None:
        self.start_two()
        self.kill(1)
        self.tick(2)
        self.put(dep(3, BTC))  # another deployment on the killed coin
        self.tick(2)
        self.assertEqual(self.item(3).state, engine_mod.STATE_ERROR)
        self.assertIn("one deployment only", self.item(3).error or "")
        # the API removes the manifest after it read the report: the item goes, the coin is free
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        manifest.remove_deployment(self.dir, dep(3)["deployment_id"])
        self.tick(2)
        self.assertNotIn(dep(1)["deployment_id"], self.engine.items)
        self.put(dep(4, BTC))
        self.tick(3)
        self.assertEqual(self.item(4).state, engine_mod.STATE_LOADED)

    def test_the_same_request_is_not_run_twice(self) -> None:
        self.start_two()
        self.kill(1)
        self.tick(3)
        self.host.calls.clear()
        self.tick(5)  # the request file is still there: nothing happens again
        self.assertEqual([c[0] for c in self.host.calls if c[0] in ("kill_begin", "stop")], [])

    def test_an_exit_that_does_not_finish_goes_incomplete_keeps_the_strategy_and_retries(
        self,
    ) -> None:
        self.start_two()
        self.host.inspect = {"orders_open": 0, "positions_open": 2}
        self.host.polls = [{"done": False, "orders_open": 0, "positions_open": 2}] * 80
        self.kill(1)
        self.tick(1)
        self.tick(20, advance=1.0)
        self.assertEqual(self.item(1).state, engine_mod.STATE_LOADED)  # 21 s: still waiting
        self.tick(12, advance=1.0)
        item = self.item(1)
        # 33 s: NOT removed - the position would have no strategy at all
        self.assertEqual(item.state, engine_mod.STATE_KILL_INCOMPLETE)
        self.assertIsNotNone(item.strategy_id)
        self.assertTrue(item.guard.killing)
        report = item.kill
        self.assertEqual((report["state"], report["ok"]), ("incomplete", False))
        self.assertEqual(report["positions_remaining"], 2)
        self.assertTrue(any("did not finish within 30 s" in e for e in report["errors"]))
        self.assertIn("KILL INCOMPLETE: 2 position(s)", item.error or "")
        self.assertIn(BTC, report["alert"])
        self.assertNotIn(("stop", item.strategy_id), self.host.calls)
        self.assertEqual(self.record(1)["state"], "kill_incomplete")
        self.assertFalse(self.record(1)["orders_enabled"])
        # the coin stays taken
        self.put(dep(3, BTC))
        self.tick(2)
        self.assertEqual(self.item(3).state, engine_mod.STATE_ERROR)
        # the exit is issued again every 10 s
        retries = len(self.host.retries)
        self.tick(25, advance=1.0)
        self.assertGreaterEqual(len(self.host.retries) - retries, 2)
        # the position goes flat later: the kill finishes (remove + D16 pass) and reports done
        self.host.polls = []
        self.tick(2)
        self.assertEqual(item.state, engine_mod.STATE_KILLED)
        self.assertEqual(item.kill["state"], "done")
        self.assertIn(("stop", "GraphStrategy-" + manifest.slot_for(BTC)), self.host.calls)
        self.assertEqual(self.host.removed_calls, [(BTC, False)])

    def test_the_retries_are_bounded(self) -> None:
        self.start_two()
        self.host.inspect = {"orders_open": 0, "positions_open": 1}
        self.host.polls = [{"done": False, "orders_open": 0, "positions_open": 1}] * 5000
        self.kill(1)
        self.tick(1)
        self.tick(engine_mod.KILL_MAX_RETRIES * 12 + 60, advance=1.0)
        self.assertEqual(len(self.host.retries), engine_mod.KILL_MAX_RETRIES)
        item = self.item(1)
        self.assertEqual(item.state, engine_mod.STATE_KILL_INCOMPLETE)
        self.assertTrue(any("retries used" in e for e in item.kill["errors"]))

    def test_stopping_an_incomplete_kill_removes_the_strategy_and_keeps_the_warning_in_the_report(
        self,
    ) -> None:
        self.start_two()
        self.host.inspect = {"orders_open": 0, "positions_open": 1}
        self.host.polls = [{"done": False, "orders_open": 0, "positions_open": 1}] * 200
        self.kill(1)
        self.tick(1)
        self.tick(32, advance=1.0)
        item = self.item(1)
        self.assertEqual(item.state, engine_mod.STATE_KILL_INCOMPLETE)
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])  # the user's Stop
        self.tick(2)
        self.assertNotIn(dep(1)["deployment_id"], self.engine.items)
        self.assertIn(("stop", "GraphStrategy-" + manifest.slot_for(BTC)), self.host.calls)
        self.assertEqual(self.host.removed_calls, [(BTC, False)])
        self.assertEqual(self.item(2, ETH).state, engine_mod.STATE_LOADED)

    def test_a_retry_that_raises_is_a_note_and_the_next_retry_still_comes(self) -> None:
        self.start_two()
        self.host.inspect = {"orders_open": 0, "positions_open": 1}
        self.host.polls = [{"done": False, "orders_open": 0, "positions_open": 1}] * 200
        self.host.fail_retry = True
        self.kill(1)
        self.tick(1)
        with self.assertLogs("deployment_engine", "ERROR"):
            self.tick(45, advance=1.0)
        self.assertGreaterEqual(len(self.host.retries), 2)
        self.assertTrue(any("retry 1 failed" in e for e in self.item(1).kill["errors"]))

    def test_a_failing_exit_start_is_reported_and_the_kill_finishes_once_the_exit_works(
        self,
    ) -> None:
        self.start_two()
        self.host.inspect = {"orders_open": 1, "positions_open": 0}
        self.host.fail_begin = True
        self.kill(1)
        with self.assertLogs("deployment_engine", "ERROR"):
            self.tick(1)
        self.assertEqual(self.item(1).state, engine_mod.STATE_KILL_INCOMPLETE)  # not removed yet
        self.tick(2)  # the poll finds nothing left
        item = self.item(1)
        self.assertEqual(item.state, engine_mod.STATE_KILLED)
        self.assertTrue(any("exit refused" in e for e in item.kill["errors"]))
        self.assertFalse(item.kill["ok"])

    def test_a_removal_that_fails_leaves_the_deployment_stuck_in_error(self) -> None:
        self.start_two()
        self.host.fail_stop = {BTC}
        self.kill(1)
        with self.assertLogs("deployment_engine", "ERROR"):
            self.tick(2)
        item = self.item(1)
        self.assertEqual(item.state, engine_mod.STATE_ERROR)
        self.assertTrue(item.stuck)
        self.assertFalse(item.kill["ok"])
        self.assertIn("restart the node", item.kill["errors"][0])
        self.assertEqual(self.item(2, ETH).state, engine_mod.STATE_LOADED)

    def test_a_paused_deployment_has_no_strategy_to_kill_and_says_so(self) -> None:
        paused = engine_mod.Engine(
            self.dir,
            self.host,
            lambda m, armed: (settings.GATE_PAUSED, "paused after a restart"),
            mono=self.clock,
        )
        self.put(dep(1, BTC))
        paused.tick()
        item = paused.items[dep(1)["deployment_id"]]
        self.assertEqual(item.state, engine_mod.STATE_PAUSED)
        self.host.inspect = {"orders_open": 1, "positions_open": 1}
        self.kill(1)
        paused.tick()
        # nothing could be done for its position: INCOMPLETE, still listed, never "done"
        self.assertEqual(item.state, engine_mod.STATE_PAUSED)
        report = item.kill
        self.assertEqual(report["state"], "incomplete")
        self.assertIn("KILL INCOMPLETE", report["alert"])
        self.assertTrue(report["alert"].endswith("close them on Bybit, then Stop this deployment"))
        self.assertTrue(any(e.endswith("then Stop this deployment") for e in report["errors"]))
        self.assertFalse(report["ok"])
        self.assertTrue(any("no running strategy" in e for e in report["errors"]))
        self.assertEqual(report["positions_remaining"], 1)
        self.assertNotIn("kill_begin", [c[0] for c in self.host.calls])

    def test_a_kill_that_arrives_while_the_strategy_loads_waits_for_it_and_blocks_entries(
        self,
    ) -> None:
        self.host.prep_ready = False
        self.host.inspect = {"orders_open": 1, "positions_open": 0}
        self.put(dep(1, BTC))
        self.tick()
        item = self.item(1)
        self.assertEqual(item.state, engine_mod.STATE_LOADING)
        self.kill(1)
        self.tick()
        self.assertTrue(item.guard.killing)  # no entry can leave once it starts
        self.assertIsNotNone(item.kill_pending)
        self.host.preps[dep(1)["deployment_id"]].ready = True
        self.tick()  # loads, then the pending kill starts
        self.assertEqual(item.state, engine_mod.STATE_LOADED)
        self.assertIsNotNone(item.kill_job)
        self.tick(2)
        self.assertEqual(item.state, engine_mod.STATE_KILLED)

    def test_a_removal_runs_the_post_removal_pass_and_a_replacement_does_not_cancel(self) -> None:
        self.start_two()
        manifest.remove_deployment(self.dir, dep(2, ETH)["deployment_id"])
        self.tick()
        self.assertEqual(self.host.removed_calls, [(ETH, False)])
        # a replacement (flatten / resume): the new manifest names the old one
        self.host.removed_calls.clear()
        self.put(dep(5, BTC, replaces=dep(1)["deployment_id"]))
        self.tick()  # both files are present: the old one is replaced
        self.assertEqual(self.host.removed_calls, [(BTC, True)])
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        self.tick(3)
        self.assertEqual(self.item(5).state, engine_mod.STATE_LOADED)

    def test_no_kill_runs_while_the_controller_has_not_settled(self) -> None:
        # the Controller starts before the strategies registered at start-up; the first tick must not
        # remove one of them (the trader would then fail to start the rest)
        self.start_two()
        self.engine.hold_kills = True
        self.kill(1)
        self.tick(3)
        self.assertEqual(self.item(1).state, engine_mod.STATE_LOADED)
        self.assertIsNone(self.item(1).kill)
        self.engine.hold_kills = False
        self.tick(2)
        self.assertEqual(self.item(1).state, engine_mod.STATE_KILLED)

    def test_a_failing_post_removal_pass_is_logged_not_fatal(self) -> None:
        self.start_two()

        def boom(m: dict[str, Any], replaced: bool) -> dict[str, Any]:
            raise RuntimeError("cleaner broke")

        self.host.removed = boom  # type: ignore[method-assign]
        manifest.remove_deployment(self.dir, dep(2, ETH)["deployment_id"])
        with self.assertLogs("deployment_engine", "ERROR"):
            self.tick()
        self.assertNotIn(dep(2, ETH)["deployment_id"], self.engine.items)


class TestBudgetAndWatchdogInTheEngine(KillCase):
    def test_the_node_rate_is_shared_by_the_order_placing_deployments(self) -> None:
        self.put(dep(1, BTC))
        self.tick(2)
        self.assertEqual(self.item(1).guard.budget.share, 20.0)
        self.assertEqual(self.record(1)["order_budget"]["rate_per_sec"], 10.0)  # its own 10/s
        self.put(dep(2, ETH))
        self.put(dep(3, SOL))
        self.put(dep(4, "XRPUSDT-LINEAR.BYBIT"))
        self.tick(3)
        for n, coin in ((1, BTC), (2, ETH), (3, SOL), (4, "XRPUSDT-LINEAR.BYBIT")):
            self.assertEqual(self.item(n, coin).guard.budget.share, 5.0)
            self.assertEqual(self.record(n, coin)["order_budget"]["rate_per_sec"], 5.0)
        manifest.remove_deployment(self.dir, dep(4, "XRPUSDT-LINEAR.BYBIT")["deployment_id"])
        self.tick(2)
        self.assertEqual(self.item(1).guard.budget.share, 20.0 / 3)

    def test_dry_runs_and_killed_deployments_do_not_take_a_share(self) -> None:
        self.put(dep(1, BTC))
        self.put(dep(2, ETH, dry_run=True))
        self.tick(3)
        self.assertEqual(self.item(1).guard.budget.share, 20.0)
        self.put(dep(3, SOL))
        self.tick(2)
        self.assertEqual(self.item(1).guard.budget.share, 10.0)
        self.kill(3)
        self.tick(3)
        self.assertEqual(self.item(3, SOL).state, engine_mod.STATE_KILLED)
        self.assertEqual(self.item(1).guard.budget.share, 20.0)

    def test_the_record_has_the_watchdog_budget_and_risk_note(self) -> None:
        self.put(dep(1, BTC))
        self.put(dep(2, ETH, dry_run=True))
        self.tick(3)
        record = self.record(1)
        self.assertEqual(record["risk_cap"], engine_mod.RISK_CODE_ONLY)
        self.assertIn("order check", record["risk_cap_note"])  # Patch D63: the node's own check
        self.assertEqual(record["watchdog"]["calls"], 0)
        self.assertIsNone(record["kill"])
        dry = self.record(2, ETH)
        self.assertIsNone(dry["order_budget"])  # a dry run places no orders
        self.assertIsNone(dry["risk_cap_note"])
        self.assertIsNotNone(dry["watchdog"])  # but its handlers are timed

    def test_a_slow_deployment_is_flagged_and_the_other_is_not(self) -> None:
        self.start_two()
        slow, fine = self.item(1).guard, self.item(2, ETH).guard
        slow.watch.record("on_bar", 3000.0)  # one call over the 100 ms limit of this test
        for _ in range(50):
            fine.watch.record("on_bar", 1.0)
        with self.assertLogs("deployment_engine", "ERROR") as logs:
            self.tick(1, advance=engine_mod.STATS_EVERY_SECS + 1)
        self.assertIn("on_bar took 3000 ms", self.record(1)["watchdog"]["alert"])
        self.assertIsNone(self.record(2, ETH)["watchdog"]["alert"])
        self.assertTrue(any("on_bar took 3000 ms" in line for line in logs.output))
        # not paused: the setting is off by default
        self.assertIsNone(slow.paused)

    def test_auto_pause_stops_new_orders_only_when_the_setting_is_on(self) -> None:
        self.host.config = isolation.IsolationConfig(
            node_order_rate=20, p99_ms=50, call_ms=100, auto_pause=True
        )
        self.start_two()
        slow, fine = self.item(1).guard, self.item(2, ETH).guard
        slow.watch.record("on_bar", 3000.0)
        with self.assertLogs("deployment_engine", "ERROR") as logs:
            self.tick(1, advance=engine_mod.STATS_EVERY_SECS + 1)
        self.assertIn("on_bar took 3000 ms", slow.paused or "")
        self.assertIsNone(fine.paused)
        self.assertTrue(
            any("NEW orders paused" in line and "untouched" in line for line in logs.output)
        )
        self.assertFalse(slow.admit(False))
        self.assertTrue(slow.admit(True))  # exits still pass: positions are never closed or blocked
        # the deployment itself is still loaded and running
        self.assertEqual(self.item(1).state, engine_mod.STATE_LOADED)
        self.assertEqual(self.record(1)["watchdog"]["paused"], slow.paused)

    def test_the_numbers_are_republished_every_few_seconds(self) -> None:
        self.start_two()
        before = len(self.host.published)
        self.tick(1, advance=0.5)
        self.assertEqual(len(self.host.published), before)  # nothing changed, nothing published
        self.tick(1, advance=engine_mod.STATS_EVERY_SECS)
        self.assertEqual(len(self.host.published), before + 1)

    def test_a_budget_alert_is_in_the_record(self) -> None:
        self.start_two()
        guard = self.item(1).guard
        for _ in range(int(guard.budget.capacity) + 5):
            guard.admit(False)
        self.assertIn("exceeded its budget", self.record(1)["order_budget"]["alert"])
        self.assertIsNone(self.record(2, ETH)["order_budget"]["alert"])


class TestKillRequestFiles(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        logging.getLogger("isolation").setLevel(logging.ERROR)

    def test_write_read_list_remove(self) -> None:
        d = dep(1)["deployment_id"]
        doc = manifest.write_kill_request(self.dir, d, KILL_ID, "2026-11-06T10:00:00Z", "why")
        self.assertEqual(doc["deployment_id"], d)
        self.assertEqual(manifest.read_kill_request(self.dir, d), doc)
        self.assertEqual(manifest.list_kill_requests(self.dir), [doc])
        self.assertTrue(manifest.remove_kill_request(self.dir, d))
        self.assertFalse(manifest.remove_kill_request(self.dir, d))
        self.assertEqual(manifest.list_kill_requests(self.dir), [])

    def test_a_second_request_keeps_the_first_kill_id(self) -> None:
        d = dep(1)["deployment_id"]
        first = manifest.write_kill_request(self.dir, d, KILL_ID, "2026-11-06T10:00:00Z")
        second = manifest.write_kill_request(self.dir, d, "kill-0002-bbbb", "2026-11-06T10:00:05Z")
        self.assertEqual(second["kill_id"], first["kill_id"])

    def test_bad_ids_and_files_are_refused_or_ignored(self) -> None:
        with self.assertRaises(manifest.ManifestError):
            manifest.kill_path(self.dir, "../etc/passwd")
        with self.assertRaises(manifest.ManifestError):
            manifest.write_kill_request(self.dir, dep(1)["deployment_id"], "x", "now")
        folder = manifest.kill_dir(self.dir)
        folder.mkdir(parents=True)
        (folder / f"{dep(1)['deployment_id']}.json").write_text("not json")
        (folder / f"{dep(2)['deployment_id']}.json").write_text(
            '{"deployment_id": "other", "kill_id": "kill-0001-aaaa"}'
        )
        (folder / "notes.txt").write_text("x")
        self.assertEqual(manifest.list_kill_requests(self.dir), [])


class TestSingleMemoryWriter(unittest.TestCase):
    """
    Patch 3.3 (open item of the 3.0 review): the D16 memory is written by ONE thread, newest list last.
    """

    def memory(self, writes: list[tuple[int, str]], delay: float = 0.0, **kw: Any) -> Any:
        store: dict[str, str] = {}
        active = {"now": 0, "max": 0}
        guard = threading.Lock()

        def write(key: str, value: str) -> None:
            with guard:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            try:
                if delay:
                    time.sleep(delay)
                writes.append((threading.get_ident(), value))
                store[key] = value
            finally:
                with guard:
                    active["now"] -= 1

        memory = startup_cleanup.Memory("T-1", "paper", read=store.get, write=write, cap=30, **kw)
        memory.store_view = store  # type: ignore[attr-defined]
        memory.active = active  # type: ignore[attr-defined]
        return memory

    def test_many_threads_remembering_at_once_use_one_writer_and_end_with_the_newest_list(
        self,
    ) -> None:
        writes: list[tuple[int, str]] = []
        memory = self.memory(writes, delay=0.002)
        names = [f"C{i}USDT-LINEAR.BYBIT" for i in range(24)]
        threads = [threading.Thread(target=lambda n=n: memory.remember(n)) for n in names]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(memory._request(wait=True))  # flush
        self.assertEqual(len({ident for ident, _ in writes}), 1)  # one thread did all the writing
        self.assertEqual(memory.active["max"], 1)  # and never two writes at once
        stored = memory.store_view[startup_cleanup.last_instrument_key("T-1", "paper")]
        self.assertEqual(stored.split(","), memory.known)  # the last write is the newest list
        self.assertEqual(set(memory.known), set(names))
        self.assertLess(len(writes), len(names) + 1)  # bursts are coalesced

    def test_remember_does_not_wait_for_redis(self) -> None:
        writes: list[tuple[int, str]] = []
        memory = self.memory(writes, delay=0.4)
        started = time.monotonic()
        memory.remember(BTC)
        memory.remember(ETH)
        self.assertLess(time.monotonic() - started, 0.2)  # the event loop is never held up
        self.assertTrue(memory._request(wait=True))
        self.assertEqual(memory.known, [ETH, BTC])
        self.assertEqual(writes[-1][1], f"{ETH},{BTC}")

    def test_a_pass_completing_later_keeps_what_was_remembered_since_the_start(self) -> None:
        writes: list[tuple[int, str]] = []
        memory = self.memory(writes)
        memory.store([BTC])  # the start-up list
        stored = memory.load()
        memory.remember(ETH)  # a deployment added while the node runs
        done = memory.completion(None, stored)
        self.assertTrue(done({BTC}))  # the start-up pass checked BTC
        # before 3.3 this wrote [] (the list read at the start minus BTC) and forgot ETH
        self.assertEqual(memory.load(), [ETH])

    def test_the_writer_thread_ends_when_idle_and_a_new_one_starts_on_demand(self) -> None:
        writes: list[tuple[int, str]] = []
        memory = self.memory(writes)
        memory.remember(BTC)
        self.assertTrue(memory._request(wait=True))
        deadline = time.monotonic() + 5
        while memory._thread is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNone(memory._thread)
        memory.remember(ETH)
        self.assertTrue(memory._request(wait=True))
        self.assertEqual(memory.load(), [ETH, BTC])
        self.assertEqual(
            len({t.name for t in threading.enumerate() if t.name == "cleanup-memory"}),
            1 if memory._thread else 0,
        )

    def test_a_failing_write_is_a_warning_and_the_next_write_still_happens(self) -> None:
        calls = {"n": 0}
        store: dict[str, str] = {}

        def write(key: str, value: str) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("redis down")
            store[key] = value

        memory = startup_cleanup.Memory("T-1", "paper", read=store.get, write=write, cap=30)
        memory.known = [BTC]
        with self.assertLogs("startup_cleanup", "WARNING"):
            self.assertFalse(memory._request(wait=True))
        memory.remember(ETH)
        self.assertTrue(memory._request(wait=True))
        self.assertEqual(memory.load(), [ETH, BTC])


if __name__ == "__main__":
    unittest.main()
