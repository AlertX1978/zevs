"""
Patch D63: the node's own size check (`order_limits`, installed by `isolation.install`), tested without
the trading image where possible and on the real rc9 classes where the image is there.

The real-node part (a sandbox node, a deployment added while it runs) is in `test_order_limits_node.py`.

Run: `docker run --rm --network none -v "$PWD:/repo:ro" -e GOLDEN_DIR=/repo/platform/golden \
 -w /repo/node ghcr.io/alertx1978/zevs-node:1.0.0 python -m unittest test_order_limits`
"""

from __future__ import annotations

import unittest
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import isolation
import order_limits
from order_limits import OrderFacts, OrderLimits

BTC = "BTCUSDT-LINEAR.BYBIT"
D = Decimal


class FakeView:
    """
    What the node's cache would say: a position, open entry orders and a price.
    """

    def __init__(
        self,
        position: str = "0",
        pending: str = "0",
        price: str | None = "100",
        sells: str = "0",
    ) -> None:
        self.position = D(position)
        self.pending = D(pending)  # open entry BUYS
        self.sells = D(sells)  # open entry SELLS
        self.last = None if price is None else D(price)
        self.reads = 0

    def net_position(self, instrument_id: str) -> Decimal:
        self.reads += 1
        return self.position

    def pending_entries(self, instrument_id: str) -> tuple[Decimal, Decimal]:
        self.reads += 1
        return self.pending, self.sells

    def price(self, instrument_id: str, side: int) -> Decimal | None:
        self.reads += 1
        return self.last


def facts(
    qty: str,
    side: int = 1,
    price: str | None = None,
    reduce_only: bool = False,
    leaves: str = "0",
) -> OrderFacts:
    return OrderFacts(
        BTC, side, D(qty), None if price is None else D(price), reduce_only, D(leaves)
    )


def limits(notional: str | None = "1000", position: str | None = "1") -> OrderLimits:
    return OrderLimits(
        BTC,
        None if notional is None else D(notional),
        None if position is None else D(position),
        clock=lambda: 0.0,
        wall=lambda: 1_700_000_000.0,
    )


class TestPerOrderLimit(unittest.TestCase):
    def test_an_order_at_the_limit_passes_and_one_above_it_is_refused(self) -> None:
        lim, view = limits(position=None), FakeView(price="100")
        self.assertTrue(lim.check([facts("10")], view).ok)  # 1000 = the limit
        verdict = lim.check([facts("10.01")], view)  # 1001
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.reason, order_limits.REASON_NOTIONAL)
        self.assertIn("above the per-order limit of 1000", verdict.text or "")
        self.assertEqual(lim.denied[order_limits.REASON_NOTIONAL], 1)

    def test_the_orders_own_price_wins_over_the_market_price(self) -> None:
        lim = limits()
        view = FakeView(price="1")
        self.assertFalse(lim.check([facts("1", price="2000")], view).ok)  # a limit order at 2000
        self.assertTrue(lim.check([facts("1", price="999")], view).ok)

    def test_a_sell_uses_the_view_price_for_its_side(self) -> None:
        seen: list[int] = []

        class V(FakeView):
            def price(self, instrument_id: str, side: int) -> Decimal | None:
                seen.append(side)
                return D("100")

        lim = limits()
        lim.check([facts("1", side=1)], V())
        lim.check([facts("1", side=-1)], V())
        self.assertEqual(seen, [1, -1])

    def test_an_order_whose_price_is_not_known_is_refused_not_passed(self) -> None:
        lim = limits()
        verdict = lim.check([facts("0.001")], FakeView(price=None))
        self.assertEqual(verdict.reason, order_limits.REASON_PRICE_UNKNOWN)
        self.assertIn("no price is known", verdict.text or "")
        self.assertEqual(lim.snapshot()["denied_price_unknown"], 1)

    def test_no_per_order_limit_means_no_price_is_needed(self) -> None:
        lim = limits(notional=None, position="1")
        self.assertTrue(lim.check([facts("0.5")], FakeView(price=None)).ok)


class TestPositionLimit(unittest.TestCase):
    def test_the_position_may_reach_the_limit_but_not_pass_it(self) -> None:
        lim = limits(notional=None, position="1")
        view = FakeView(position="0.6")
        self.assertTrue(lim.check([facts("0.4")], view).ok)  # 1.0
        verdict = lim.check([facts("0.41")], view)  # 1.01
        self.assertEqual(verdict.reason, order_limits.REASON_POSITION)
        self.assertIn("above the position limit of 1", verdict.text or "")

    def test_open_entry_orders_count_as_position(self) -> None:
        lim = limits(notional=None, position="1")
        self.assertFalse(lim.check([facts("0.3")], FakeView(position="0.5", pending="0.3")).ok)
        self.assertTrue(lim.check([facts("0.2")], FakeView(position="0.5", pending="0.3")).ok)

    def test_a_short_position_is_limited_the_same_way(self) -> None:
        lim = limits(notional=None, position="1")
        self.assertFalse(lim.check([facts("0.5", side=-1)], FakeView(position="-0.6")).ok)
        self.assertTrue(lim.check([facts("0.4", side=-1)], FakeView(position="-0.6")).ok)

    def test_an_order_toward_zero_is_never_refused_even_when_the_position_is_over_the_limit(
        self,
    ) -> None:
        lim = limits(notional=None, position="1")
        over = FakeView(position="1.5")  # the limit was lowered after the position was opened
        self.assertTrue(lim.check([facts("0.2", side=-1)], over).ok)
        self.assertFalse(lim.check([facts("0.01", side=1)], over).ok)  # further away: refused

    def test_an_order_that_flips_the_position_is_judged_by_where_it_ends(self) -> None:
        lim = limits(notional=None, position="1")
        self.assertTrue(lim.check([facts("1.5", side=-1)], FakeView(position="0.5")).ok)  # -1.0
        self.assertFalse(lim.check([facts("1.6", side=-1)], FakeView(position="0.5")).ok)  # -1.1

    def test_a_position_of_another_strategy_on_the_coin_counts_the_stricter_way(self) -> None:
        # the view is the coin's position on the node, not one strategy's: what the generated code reads
        lim = limits(notional=None, position="1")
        self.assertFalse(lim.check([facts("0.5")], FakeView(position="0.9")).ok)

    def test_an_order_list_is_judged_as_a_whole_in_order(self) -> None:
        lim = limits(notional=None, position="1")
        view = FakeView(position="0")
        self.assertTrue(lim.check([facts("0.5"), facts("0.5")], view).ok)
        bad = lim.check([facts("0.6"), facts("0.6")], view)
        self.assertEqual(bad.reason, order_limits.REASON_POSITION)

    def test_a_modify_does_not_count_its_own_open_quantity_twice(self) -> None:
        lim = limits(notional=None, position="1")
        view = FakeView(position="0.5", pending="0.5")  # an open buy of 0.5
        # the same order made 0.4 larger would be 0.9 open: 1.4 in all, over; to 0.5 it is the same
        self.assertTrue(lim.check([facts("0.5", leaves="0.5")], view).ok)
        self.assertFalse(lim.check([facts("0.6", leaves="0.5")], view).ok)


class TestRoundTwoRules(unittest.TestCase):
    def test_open_buys_and_open_sells_are_not_netted_against_each_other(self) -> None:
        # N1: a pending buy of 0.02 and a pending sell of 0.02 can both fill
        lim = limits(notional=None, position="0.02")
        view = FakeView(position="0", pending="0.02", sells="0.02")
        self.assertFalse(lim.check([facts("0.02")], view).ok)  # 0.04 if the old buy fills too
        self.assertFalse(lim.check([facts("0.02", side=-1)], view).ok)
        self.assertTrue(lim.check([facts("0.02")], FakeView(sells="0.02")).ok)  # only sells open

    def test_a_flip_through_zero_over_a_lowered_limit_is_refused(self) -> None:
        # N2: +0.03 with a limit of 0.02: a sell of 0.06 would end at -0.03
        lim = limits(notional=None, position="0.02")
        verdict = lim.check([facts("0.06", side=-1)], FakeView(position="0.03"))
        self.assertEqual(verdict.reason, order_limits.REASON_POSITION)
        self.assertTrue(
            lim.check([facts("0.01", side=-1)], FakeView(position="0.03")).ok
        )  # toward 0
        self.assertTrue(lim.check([facts("0.05", side=-1)], FakeView(position="0.03")).ok)  # -0.02

    def test_a_priced_order_is_judged_at_the_higher_of_its_price_and_the_market(self) -> None:
        # N3: a sell limit at 1 with the market at 60000 fills near 60000
        lim = limits(notional="500", position=None)
        view = FakeView(price="60000")
        verdict = lim.check([facts("0.02", side=-1, price="1")], view)
        self.assertEqual(verdict.reason, order_limits.REASON_NOTIONAL)
        self.assertTrue(lim.check([facts("0.005", side=-1, price="1")], view).ok)  # 300
        # no market price known: the order's own price is all there is
        self.assertTrue(lim.check([facts("0.02", price="1")], FakeView(price=None)).ok)

    def test_a_buy_limit_is_judged_at_its_own_price_and_other_priced_orders_at_the_higher(
        self,
    ) -> None:
        lim = limits(notional="500", position=None)
        # a passive buy limit under the market costs at most its own price (and its re-price after the
        # market rose is not refused)
        passive = OrderFacts(BTC, 1, D("0.01"), D("40000"), False, D("0.01"), True)  # 400
        self.assertTrue(lim.check([passive], FakeView(price="60000")).ok)  # not 600 at the market
        self.assertFalse(
            lim.check(
                [OrderFacts(BTC, 1, D("0.01"), D("60000"), False, D(0), True)], FakeView(price="1")
            ).ok
        )  # 1200 at its own price
        # a sell limit far below the market is judged at the market
        sell = OrderFacts(BTC, -1, D("0.02"), D("1"), False, D(0), True)
        self.assertEqual(
            lim.check([sell], FakeView(price="60000")).reason, order_limits.REASON_NOTIONAL
        )
        # a buy stop above the market uses the higher value (a stop is not a plain limit)
        stop = OrderFacts(BTC, 1, D("0.01"), D("70000"), False, D(0), False)
        self.assertEqual(
            lim.check([stop], FakeView(price="60000")).reason, order_limits.REASON_NOTIONAL
        )
        stop_below = OrderFacts(
            BTC, 1, D("0.01"), D("1"), False, D(0), False
        )  # triggers near the market
        self.assertEqual(
            lim.check([stop_below], FakeView(price="60000")).reason, order_limits.REASON_NOTIONAL
        )

    def test_a_plain_limit_is_told_from_a_stop_by_the_order_object(self) -> None:
        limit = SimpleNamespace(
            instrument_id=BTC, side="BUY", quantity=D("1"), price=D("5"), is_reduce_only=False
        )
        self.assertTrue(order_limits.facts_of(limit).plain_limit)
        stop = SimpleNamespace(
            instrument_id=BTC,
            side="BUY",
            quantity=D("1"),
            price=None,
            trigger_price=D("5"),
            is_reduce_only=False,
        )
        self.assertFalse(order_limits.facts_of(stop).plain_limit)
        typed = SimpleNamespace(
            instrument_id=BTC,
            side="BUY",
            quantity=D("1"),
            price=D("5"),
            is_reduce_only=False,
            order_type=SimpleNamespace(name="STOP_LIMIT"),
        )
        self.assertFalse(order_limits.facts_of(typed).plain_limit)

    def test_an_order_for_another_coin_is_refused_with_its_own_reason(self) -> None:
        # N4
        lim = limits()
        other = OrderFacts("ETHUSDT-LINEAR.BYBIT", 1, D("0.001"), D("1"), False)
        verdict = lim.check([other], FakeView())
        self.assertEqual(verdict.reason, order_limits.REASON_OTHER)
        self.assertIn("trades BTCUSDT-LINEAR.BYBIT, not ETHUSDT-LINEAR.BYBIT", verdict.text or "")
        self.assertEqual(lim.snapshot()["denied_other_instrument"], 1)
        self.assertEqual(lim.snapshot()["denied_total"], 1)


class TestExitsAndEdges(unittest.TestCase):
    def test_a_reduce_only_order_is_never_refused_and_reads_nothing(self) -> None:
        lim, view = limits("1", "0.001"), FakeView(position="5", price=None)
        self.assertTrue(lim.check([facts("100", side=-1, reduce_only=True)], view).ok)
        self.assertEqual(view.reads, 0)
        self.assertEqual(lim.snapshot()["exit_orders"], 1)

    def test_nothing_is_read_for_a_limit_that_is_not_set(self) -> None:
        lim, view = limits(notional=None, position=None), FakeView()
        self.assertTrue(lim.check([facts("5")], view).ok)
        self.assertEqual(view.reads, 0)

    def test_from_manifest(self) -> None:
        base: dict[str, Any] = {
            "instrument_id": BTC,
            "dry_run": False,
            "strategy": {"places_orders": True},
            "risk": {"max_order_notional": 500.0, "max_position_qty": 0.02},
        }
        lim = OrderLimits.from_manifest(base)
        assert lim is not None
        self.assertEqual((lim.max_order_notional, lim.max_position_qty), (D("500.0"), D("0.02")))
        self.assertIsNone(OrderLimits.from_manifest({**base, "dry_run": True}))
        self.assertIsNone(OrderLimits.from_manifest({**base, "strategy": {"places_orders": False}}))
        self.assertIsNone(
            OrderLimits.from_manifest(
                {**base, "risk": {"max_order_notional": None, "max_position_qty": None}}
            )
        )
        only = OrderLimits.from_manifest({**base, "risk": {"max_position_qty": 0.5}})
        assert only is not None
        self.assertIsNone(only.max_order_notional)

    def test_the_status_counts_and_the_alert_lasts_a_minute(self) -> None:
        now = [0.0]
        lim = OrderLimits(
            BTC, D("1000"), D("1"), clock=lambda: now[0], wall=lambda: 1_700_000_000.0
        )
        lim.check([facts("1")], FakeView())  # passes
        lim.check([facts("100")], FakeView(price="100"))  # 10000: refused
        snap = lim.snapshot()
        self.assertEqual(
            (snap["checked"], snap["passed"], snap["denied_notional"], snap["denied_total"]),
            (2, 1, 1, 1),
        )
        self.assertEqual(snap["enforced_by"], "node")
        self.assertEqual((snap["max_order_notional"], snap["max_position_qty"]), (1000.0, 1.0))
        self.assertIn("1 order(s) refused by the node", snap["alert"])
        self.assertEqual(snap["last_denied"]["at"], "2023-11-14T22:13:20Z")
        now[0] = 61.0
        self.assertIsNone(lim.snapshot()["alert"])  # the alert ends, the count stays
        self.assertEqual(lim.snapshot()["denied_notional"], 1)

    def test_facts_are_read_from_an_order_object(self) -> None:
        order = SimpleNamespace(
            instrument_id=BTC,
            side=SimpleNamespace(name="BUY"),
            quantity=SimpleNamespace(as_decimal=lambda: D("0.25")),
            price=SimpleNamespace(as_decimal=lambda: D("40000")),
            is_reduce_only=False,
        )
        got = order_limits.facts_of(order)
        self.assertEqual(
            (got.side, got.quantity, got.price, got.reduce_only), (1, D("0.25"), D("40000"), False)
        )
        market = SimpleNamespace(
            instrument_id=BTC,
            side="SELL",
            quantity=D("2"),
            is_reduce_only=True,
        )
        got = order_limits.facts_of(market)
        self.assertEqual((got.side, got.price, got.reduce_only), (-1, None, True))
        for broken in (SimpleNamespace(), SimpleNamespace(side="BUY", quantity=D("0"))):
            with self.assertRaises(ValueError):
                order_limits.facts_of(broken)


# ---- the guard around a strategy ---------------------------------------------------------------
class BaseStrategy:
    """
    The rc9 `Strategy` as far as the guard cares: three submit-like methods.
    """

    def __init__(self) -> None:
        self.orders: dict[str, Any] = {}  # what the cache knows, by client order id
        self.cache = SimpleNamespace(order=lambda cid: self.orders.get(cid))
        self.modified: list[tuple[Any, ...]] = []

    def submit_order(self, order: Any, position_id: Any = None, **kwargs: Any) -> str:
        return "submitted"

    def submit_order_list(self, order_list: Any, **kwargs: Any) -> str:
        return "list submitted"

    def modify_order(
        self,
        client_order_id: Any,
        quantity: Any = None,
        price: Any = None,
        trigger_price: Any = None,
        client_id: Any = None,
        params: Any = None,
    ) -> str:
        # the real rc9 signature (`Strategy.modify_order`): an id, never an order object
        self.modified.append((client_order_id, quantity, price, trigger_price))
        return "modified"


def order(qty: str, side: str = "BUY", price: str | None = None, reduce_only: bool = False) -> Any:
    return SimpleNamespace(
        instrument_id=BTC,
        side=side,
        quantity=D(qty),
        price=None if price is None else D(price),
        is_reduce_only=reduce_only,
        leaves_qty=D(qty),
        filled_qty=D("0"),
    )


def guarded(view: FakeView, **lim: str | None) -> tuple[Any, isolation.Guard, list[str]]:
    """
    A fresh strategy class with its own guard, the way `deployment_controller.attach_guard` does it.
    """

    class Strategy(BaseStrategy):
        pass

    logged: list[str] = []
    guard = isolation.new_guard(
        "d1",
        "10/00:00:01",
        isolation.IsolationConfig(),
        log_error=logged.append,
        limits=limits(**lim),
        view_of=lambda strategy: view,
    )
    strategy = Strategy()
    isolation.install(strategy, guard)
    return strategy, guard, logged


class TestTheGuardAroundAStrategy(unittest.TestCase):
    def test_an_order_above_a_limit_never_reaches_the_base_class(self) -> None:
        strategy, guard, logged = guarded(FakeView(price="100"))
        self.assertEqual(strategy.submit_order(order("1")), "submitted")
        self.assertIsNone(strategy.submit_order(order("100")))  # 10000 > 1000
        self.assertIsNone(strategy.submit_order(order("1.5")))  # position 1.5 > 1
        self.assertEqual(sum(guard.limits.denied.values()), 2)
        self.assertEqual(len(logged), 2)
        self.assertIn("order refused by the node", logged[0])
        self.assertIn("position limit", logged[1])

    def test_a_list_and_a_modify_are_checked_too(self) -> None:
        strategy, guard, _ = guarded(FakeView(price="100"))
        ok = SimpleNamespace(orders=[order("0.3"), order("0.3")])
        bad = SimpleNamespace(orders=[order("0.6"), order("0.6")])  # 1.2 > 1
        self.assertEqual(strategy.submit_order_list(ok), "list submitted")
        self.assertIsNone(strategy.submit_order_list(bad))
        strategy.orders["O-1"] = order("0.3", price="50")
        self.assertEqual(strategy.modify_order("O-1", quantity=D("0.4")), "modified")
        self.assertIsNone(strategy.modify_order("O-1", quantity=D("2")))  # larger than the limit
        self.assertIsNone(strategy.modify_order("O-1", price=D("5000")))  # 0.3 x 5000 > 1000
        self.assertEqual(strategy.modify_order("O-1"), "modified")  # nothing about size or price

    def test_a_trigger_move_of_a_reduce_only_stop_passes_and_counts_as_an_exit(self) -> None:
        # B1: the generated code moves its protective stops with `modify_order(client_order_id, ...)`
        strategy, guard, logged = guarded(FakeView(position="0.9", price=None))
        strategy.orders["S-1"] = order("0.9", "SELL", reduce_only=True)
        self.assertEqual(strategy.modify_order("S-1", trigger_price=D("99.5")), "modified")
        self.assertEqual(strategy.modified, [("S-1", None, None, D("99.5"))])
        snap = guard.limits.snapshot()
        self.assertEqual((snap["exit_orders"], snap["denied_total"], logged), (1, 0, []))

    def test_a_reduce_only_stop_moves_even_while_the_deployment_is_killed_or_over_budget(
        self,
    ) -> None:
        strategy, guard, _ = guarded(FakeView(position="0.9", price=None))
        strategy.orders["S-1"] = order("0.9", "SELL", reduce_only=True)
        strategy.orders["E-1"] = order("0.1", "BUY", price="99")
        guard.killing = True
        self.assertEqual(
            strategy.modify_order("S-1", trigger_price=D("99.5")), "modified"
        )  # an exit
        self.assertIsNone(strategy.modify_order("E-1", price=D("98")))  # an entry: no new orders
        guard.killing = False
        guard.budget._tokens = 0.0  # the order budget is used up
        self.assertEqual(strategy.modify_order("S-1", trigger_price=D("99.6")), "modified")

    def test_a_resting_buy_limit_can_be_repriced_after_the_market_rose(self) -> None:
        strategy, guard, _ = guarded(
            FakeView(pending="0.01", price="60000"), notional="500", position=None
        )
        strategy.orders["E-9"] = order("0.01", "BUY", price="40000")
        self.assertEqual(strategy.modify_order("E-9", price=D("41000")), "modified")  # 410, not 600
        self.assertEqual(sum(guard.limits.denied.values()), 0)
        self.assertIsNone(strategy.modify_order("E-9", price=D("120000")))  # 1200 at its own price

    def test_a_price_only_reprice_of_an_entry_does_not_count_its_open_quantity_twice(self) -> None:
        # the entry's 1.0 is open (it fills the position limit of 1) and is already in `pending_entries`
        strategy, guard, _ = guarded(FakeView(pending="1", price="100"))
        strategy.orders["E-1"] = order("1", "BUY", price="99")
        self.assertEqual(strategy.modify_order("E-1", price=D("99.5")), "modified")
        self.assertEqual(sum(guard.limits.denied.values()), 0)
        self.assertIsNone(
            strategy.modify_order("E-1", quantity=D("1.5"))
        )  # a quantity above the limit
        self.assertEqual(guard.limits.denied[order_limits.REASON_POSITION], 1)

    def test_a_partly_filled_entry_is_changed_by_what_is_left_of_it(self) -> None:
        strategy, guard, _ = guarded(FakeView(position="0.4", pending="0.6", price="100"))
        partly = order("1", "BUY", price="99")
        partly.leaves_qty, partly.filled_qty = D("0.6"), D("0.4")  # 0.4 of it is the position
        strategy.orders["E-2"] = partly
        self.assertEqual(
            strategy.modify_order("E-2", quantity=D("1")), "modified"
        )  # unchanged total
        self.assertIsNone(strategy.modify_order("E-2", quantity=D("1.1")))  # 1.1 in all > 1

    def test_a_modify_of_an_id_the_cache_does_not_know_goes_to_the_base_method(self) -> None:
        strategy, guard, _ = guarded(FakeView(price="100"))
        self.assertEqual(strategy.modify_order("nope", quantity=D("500")), "modified")
        self.assertEqual(guard.limits.checked, 0)

    def test_a_cache_that_cannot_be_read_refuses_a_modify_it_cannot_classify(self) -> None:
        strategy, guard, _ = guarded(FakeView())

        def broken(cid: Any) -> Any:
            raise RuntimeError("cache gone")

        strategy.cache = SimpleNamespace(order=broken)
        self.assertIsNone(strategy.modify_order("E-1", price=D("1")))
        self.assertEqual(guard.limits.snapshot()["denied_unreadable"], 1)

    def test_a_mainnet_manifest_has_limits(self) -> None:
        lim = OrderLimits.from_manifest(
            {
                "environment": "mainnet",
                "instrument_id": BTC,
                "dry_run": False,
                "strategy": {"places_orders": True},
                "risk": {"max_order_notional": 500.0, "max_position_qty": 0.02},
            }
        )
        self.assertIsNotNone(lim)

    def test_exits_pass_and_are_counted(self) -> None:
        strategy, guard, _ = guarded(FakeView(position="5", price=None))
        self.assertEqual(strategy.submit_order(order("50", "SELL", reduce_only=True)), "submitted")
        self.assertEqual(guard.limits.snapshot()["exit_orders"], 1)

    def test_an_unreadable_order_is_refused_not_passed(self) -> None:
        strategy, guard, logged = guarded(FakeView())
        self.assertIsNone(strategy.submit_order(SimpleNamespace(side="BUY")))
        self.assertEqual(guard.limits.snapshot()["denied_unreadable"], 1)
        self.assertIn("could not be checked", logged[0])

    def test_a_cache_that_cannot_be_read_refuses_the_order_and_raises_nothing(self) -> None:
        class Broken(FakeView):
            def net_position(self, instrument_id: str) -> Decimal:
                raise RuntimeError("cache gone")

        strategy, guard, logged = guarded(Broken())
        self.assertIsNone(strategy.submit_order(order("0.1")))
        self.assertEqual(guard.limits.snapshot()["denied_unreadable"], 1)
        self.assertIn("cache gone", logged[0])

    def test_limits_without_a_reader_of_the_cache_refuse_instead_of_passing(self) -> None:
        class Strategy(BaseStrategy):
            pass

        guard = isolation.new_guard(
            "d3", "10/00:00:01", isolation.IsolationConfig(), limits=limits(notional=None)
        )
        strategy = Strategy()
        isolation.install(strategy, guard)
        self.assertIsNone(strategy.submit_order(order("0.1")))
        self.assertEqual(guard.limits.snapshot()["denied_unreadable"], 1)
        self.assertEqual(strategy.submit_order(order("0.1", reduce_only=True)), "submitted")

    def test_without_limits_the_guard_behaves_as_before_the_patch(self) -> None:
        class Strategy(BaseStrategy):
            pass

        guard = isolation.new_guard("d2", "10/00:00:01", isolation.IsolationConfig())
        strategy = Strategy()
        isolation.install(strategy, guard)
        self.assertEqual(strategy.submit_order(order("100000")), "submitted")
        self.assertEqual(strategy.modify_order("O-1", quantity=D("9")), "modified")

    def test_a_kill_is_still_decided_before_the_size_check(self) -> None:
        strategy, guard, logged = guarded(FakeView())
        guard.killing = True
        self.assertIsNone(strategy.submit_order(order("0.1")))
        self.assertIn("being killed", logged[0])
        self.assertEqual(guard.limits.checked, 0)

    def test_a_refused_order_does_not_use_up_the_order_budget(self) -> None:
        strategy, guard, _ = guarded(FakeView(price="100"))
        for _ in range(50):
            strategy.submit_order(order("100"))  # all refused by size
        self.assertEqual(guard.budget.submitted, 0)
        self.assertEqual(guard.budget.dropped, 0)
        self.assertEqual(strategy.submit_order(order("0.1")), "submitted")
        self.assertEqual(guard.budget.submitted, 1)

    def test_the_log_line_for_one_reason_is_rate_limited(self) -> None:
        strategy, guard, logged = guarded(FakeView(price="100"))
        for _ in range(20):
            strategy.submit_order(order("100"))
        self.assertEqual(len(logged), 1)  # one line, not twenty; the count says how many
        self.assertEqual(guard.limits.denied[order_limits.REASON_NOTIONAL], 20)


class FakeOrder:
    def __init__(
        self, cid: str, side: Any, leaves: str, reduce_only: bool = False, closed: bool = False
    ) -> None:
        self.client_order_id = cid
        self.side = side
        self.leaves_qty = SimpleNamespace(as_decimal=lambda: D(leaves))
        self.is_reduce_only = reduce_only
        self.is_closed = closed


class Num:
    """
    A price or quantity object as the cache returns it: `float()` and `as_decimal()`.
    """

    def __init__(self, text: str) -> None:
        self.text = text

    def __float__(self) -> float:
        return float(self.text)

    def as_decimal(self) -> Decimal:
        return D(self.text)


class TestTheCacheReader(unittest.TestCase):
    """
    B2: `StrategyCacheView` reads positions, open orders and prices from the cache. Exact Decimals.
    """

    def setUp(self) -> None:
        try:
            import deployment_controller
            from nautilus_trader.model import AggregationSource, OrderSide, PriceType
        except ImportError:
            self.skipTest("needs the NautilusTrader image")
        self.dc, self.side, self.pt, self.src = (
            deployment_controller,
            OrderSide,
            PriceType,
            AggregationSource,
        )

    def view(self, **cache: Any) -> Any:
        return self.dc.StrategyCacheView(SimpleNamespace(cache=SimpleNamespace(**cache)))

    def test_the_position_is_the_sum_of_the_signed_open_positions(self) -> None:
        pos = lambda q: SimpleNamespace(signed_qty=q)  # noqa: E731
        seen: list[Any] = []

        def positions_open(**kw: Any) -> list[Any]:
            seen.append(kw)
            return [pos(0.01), pos(-0.004)]

        self.assertEqual(self.view(positions_open=positions_open).net_position(BTC), D("0.006"))
        self.assertEqual(list(seen[0]), ["instrument_id"])  # the coin, every strategy
        self.assertEqual(
            self.view(positions_open=lambda **kw: [pos(-0.5)]).net_position(BTC), D("-0.5")
        )
        self.assertEqual(self.view(positions_open=lambda **kw: []).net_position(BTC), D("0"))

    def test_open_entry_orders_are_counted_once_by_side_and_leaves(self) -> None:
        buy, sell = self.side.BUY, self.side.SELL
        partly = FakeOrder("A", buy, "0.3")  # a buy of 0.5 of which 0.2 filled: 0.3 is left
        in_both = [partly, FakeOrder("B", sell, "0.2")]
        view = self.view(
            orders_open=lambda **kw: [
                *in_both,
                FakeOrder("X", sell, "9", reduce_only=True),
                FakeOrder("C", buy, "7", closed=True),
            ],
            orders_inflight=lambda **kw: [partly, FakeOrder("D", buy, "0.1")],
        )
        self.assertEqual(view.pending_entries(BTC), (D("0.4"), D("0.2")))
        none = self.view(orders_open=lambda **kw: [], orders_inflight=lambda **kw: [])
        self.assertEqual(none.pending_entries(BTC), (D("0"), D("0")))

    def test_the_price_is_the_side_then_the_mid_then_the_last_then_the_bar_close(self) -> None:
        def by_type(table: dict[Any, Any]) -> Any:
            return lambda iid, price_type: table.get(price_type)

        none_bars = {"bar_types": lambda *a, **kw: [], "bar": lambda bt: None}
        pt = self.pt
        both = self.view(price=by_type({pt.ASK: Num("101"), pt.MID: Num("100.5")}), **none_bars)
        self.assertEqual(both.price(BTC, 1), D("101"))  # a buy: the ask
        self.assertEqual(both.price(BTC, -1), D("100.5"))  # a sell: no bid, so the mid
        last = self.view(price=by_type({pt.LAST: Num("99.9")}), **none_bars)
        self.assertEqual(last.price(BTC, 1), D("99.9"))
        bars = self.view(
            price=by_type({}),
            bar_types=lambda source, **kw: ["BT"] if source == self.src.EXTERNAL else [],
            bar=lambda bt: SimpleNamespace(close=Num("98.25")) if bt == "BT" else None,
        )
        self.assertEqual(bars.price(BTC, 1), D("98.25"))
        nothing = self.view(price=by_type({}), **none_bars)
        self.assertIsNone(nothing.price(BTC, 1))


class TestTheLimitsOfADeployment(unittest.TestCase):
    """
    `attach_guard` gives every deployment its limits, at start and when added later.
    """

    def test_attach_guard_reads_the_limits_of_the_manifest(self) -> None:
        try:
            import deployment_controller
        except ImportError:  # no NautilusTrader here
            self.skipTest("needs the NautilusTrader image")

        class Strategy(BaseStrategy):
            def __init__(self) -> None:
                self.log = SimpleNamespace(error=lambda text: None)

        manifest = {
            "deployment_id": "d" * 8,
            "instrument_id": BTC,
            "dry_run": False,
            "strategy": {"places_orders": True},
            "risk": {
                "max_order_notional": 250.0,
                "max_position_qty": 0.5,
                "max_order_submit_rate": "10/00:00:01",
            },
        }
        strategy = Strategy()
        guard = deployment_controller.attach_guard(strategy, manifest, isolation.IsolationConfig())
        self.assertEqual(
            (guard.limits.max_order_notional, guard.limits.max_position_qty), (D("250.0"), D("0.5"))
        )
        self.assertIs(guard.view_of, deployment_controller.StrategyCacheView)
        # B2: a MAINNET order-placing manifest gets the same check (the limits do not depend on the environment)
        live = {**manifest, "environment": "mainnet"}
        mainnet = deployment_controller.attach_guard(Strategy(), live, isolation.IsolationConfig())
        self.assertEqual(
            (mainnet.limits.max_order_notional, mainnet.limits.max_position_qty),
            (D("250.0"), D("0.5")),
        )
        self.assertIs(mainnet.view_of, deployment_controller.StrategyCacheView)
        # a dry run or a limit-free manifest gets no size check
        dry = {**manifest, "dry_run": True}
        again = deployment_controller.attach_guard(Strategy(), dry, isolation.IsolationConfig())
        self.assertIsNone(again.limits)


if __name__ == "__main__":
    unittest.main()
