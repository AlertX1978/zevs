"""
Patch 2.4c-2 "Execution blocks, part 2": Limit entry and Stop / breakout entry in the REAL
NautilusTrader backtest engine.

* Goldens: every new fixture graph (`rest_*`) must reproduce its recorded trades exactly. They are
  kept out of `test_golden_backtests.NAMES` so that file (and every older `expected.json`) is
  untouched; `UPDATE_GOLDEN=1` writes only the `rest_*` expectations.
* Hand-calculated fixtures (hand-made bars, tick 0.1, quantity 0.1): the limit price and its tick
  rounding, a fill AT the limit, the expiry bar, a stop-market fill at the trigger and at the open
  when a bar gaps through it, the post-only rejection, replace (modify), a flip with Close opposite
  first, the daily loss guard cancelling a resting add-on, and the fill bar's range not stopping
  a position out.
* Oracles written in this file, sharing no code with the generated strategy: over the 2500-bar
  fixture every resting entry is priced from its signal bar's close and fills at the limit /
  trigger (or the open when a bar gaps through the trigger).
"""

from __future__ import annotations

import json
import os
import unittest
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

from platform_worker import fixtures

from .test_execution_pack import run_long
from .test_golden_backtests import GOLDEN, digest, run_golden
from .test_trailing_exit import orders_of, run_fixture

LEVEL = {"level_exits": True}
REST_NAMES = (
    "rest_limit",
    "rest_limit_short",
    "rest_stop",
    "rest_stop_short",
    "rest_post_only",
    "rest_replace",
    "rest_guard",
    "rest_flip",
    "rest_mtf",
    "rest_trail",
)
TICK = Decimal("0.1")

# records the orders the strategy submits, the order events (with the bar they happen on) and the
# reasons a resting entry is cancelled; `NOHOOK` switches the "an exit order filled" cancel off so
# the daily loss guard's own cancel can be seen
REC = """

NOHOOK = @@NOHOOK@@


class _Rec(GraphStrategy):
    def __init__(self, config):
        super().__init__(config)
        self.ev = []
        self.sub = []
        self.lv_seen = []

    def _note(self, kind, event):
        self.ev.append((kind, int(self.clock.timestamp_ns()), str(event.client_order_id)))

    def submit_order(self, order, position_id=None, client_id=None, params=None):
        self.sub.append(
            (
                str(order.client_order_id),
                int(self.clock.timestamp_ns()),
                str(order.order_type),
                str(order.side),
                str(getattr(order, "price", None)) if hasattr(order, "price") else None,
                str(getattr(order, "trigger_price", None))
                if hasattr(order, "trigger_price")
                else None,
                bool(getattr(order, "is_post_only", False)),
                bool(order.is_reduce_only),
            )
        )
        super().submit_order(order, position_id, client_id, params)

    def on_order_canceled(self, event):
        self._note("canceled", event)
        super().on_order_canceled(event)

    def on_order_filled(self, event):
        self._note("filled", event)
        super().on_order_filled(event)

    def on_order_rejected(self, event):
        self._note("rejected", event)
        super().on_order_rejected(event)

    def _rest_cancel(self, reason):
        cur = self._rest_cur()
        if cur is not None and not self._rest_busy(cur[0]):
            self.ev.append(("cancel-reason", int(self.clock.timestamp_ns()), reason))
        super()._rest_cancel(reason)

    def _rest_filled(self, event):
        if NOHOOK and str(event.client_order_id) in self._lv:
            return
        super()._rest_filled(event)

    def _level_sync(self):
        super()._level_sync()
        self.lv_seen.append(sorted(self._lv))


def create_strategy(instrument_id, bar_type, options):
    allowed = (
        "max_order_notional",
        "max_position_qty",
        "enable_orders",
        "level_exits",
        "close_positions_on_stop",
    )
    kwargs = {k: options[k] for k in allowed if k in options}
    return _Rec(GraphStrategyConfig(instrument_id=instrument_id, bar_type=bar_type, **kwargs))
"""


def rec(nohook: bool = False) -> str:
    return REC.replace("@@NOHOOK@@", repr(nohook))


def bar_of(ns: int) -> int:
    """
    The index of the hand-made bar that closes at `ns`.
    """
    return (ns - fixtures.T0_NS) // fixtures.BAR_NS - 1


def run_rows(
    name: str,
    rows: list,
    *,
    nohook: bool = False,
    patch: tuple[str, str] | None = None,
    options: dict | None = None,
):
    """
    A golden graph over hand-made bars with the recorder. `patch` replaces a text of the module.
    """
    import tempfile
    from pathlib import Path

    from platform_worker.tests import test_trailing_exit as tt

    saved = tt.GOLDEN
    tmp = None
    try:
        if patch is not None:
            code = (GOLDEN / f"{name}.py").read_text()
            assert patch[0] in code, patch
            tmp = tempfile.TemporaryDirectory()
            (Path(tmp.name) / f"{name}.py").write_text(code.replace(*patch))
            tt.GOLDEN = Path(tmp.name)
        result, strategy = run_fixture(
            name, rows, extra=rec(nohook), options={**LEVEL, **(options or {})}
        )
    finally:
        tt.GOLDEN = saved
        if tmp is not None:
            tmp.cleanup()
    assert result["status"] == "completed", result.get("error")
    assert [o for o in result["orders"] if o["status"] == "DENIED"] == []
    return result, strategy


def fills_of(result: dict) -> list[tuple]:
    """
    (side, quantity, price, reduce-only) of every filled order, by fill time.
    """
    return orders_of(result)


def events(strategy: Any, kind: str) -> list[tuple[int, str]]:
    """
    (bar index, short order id) of every order event of `kind`.
    """
    return [(bar_of(ns), cid.rsplit("-", 1)[-1]) for k, ns, cid in strategy.ev if k == kind]


def reasons(strategy: Any) -> list[tuple[int, str]]:
    return [(bar_of(ns), text) for k, ns, text in strategy.ev if k == "cancel-reason"]


def submitted(strategy: Any, *, entries: bool = True) -> list[tuple]:
    """
    (bar index, type, side, price, trigger, post-only) of every submitted order.
    """

    def num(text: str | None) -> float | None:
        return None if text in (None, "None") else float(text)

    return [
        (bar_of(s[1]), s[2], s[3], num(s[4]), num(s[5]), s[6])
        for s in strategy.sub
        if (not s[7]) == entries
    ]


def floor_tick(value: float) -> float:
    return float((Decimal(repr(value)) / TICK).to_integral_value(ROUND_FLOOR) * TICK)


def ceil_tick(value: float) -> float:
    return float((Decimal(repr(value)) / TICK).to_integral_value(ROUND_CEILING) * TICK)


# =============================================================================================
class TestRestingGoldens(unittest.TestCase):
    def test_goldens_match(self) -> None:
        update = os.environ.get("UPDATE_GOLDEN") == "1"
        for name in REST_NAMES:
            with self.subTest(graph=name):
                result = run_golden(name)
                self.assertEqual(result["status"], "completed", result.get("error"))
                actual = digest(result)
                path = GOLDEN / f"{name}.expected.json"
                if update:
                    path.write_text(json.dumps(actual, indent=1) + "\n")
                self.assertTrue(path.exists(), f"missing {path}")
                self.assertEqual(json.loads(path.read_text()), json.loads(json.dumps(actual)))

    def test_every_golden_does_trade_and_nothing_is_denied(self) -> None:
        for name in REST_NAMES:
            result = run_golden(name)
            self.assertGreater(result["summary"]["trades"], 0, name)
            self.assertEqual([o for o in result["orders"] if o["status"] == "DENIED"], [], name)

    def test_the_runs_are_deterministic(self) -> None:
        for name in ("rest_limit", "rest_stop", "rest_flip"):
            self.assertEqual(digest(run_golden(name)), digest(run_golden(name)), name)

    def test_a_dry_run_places_no_order(self) -> None:
        result = run_golden("rest_limit", options={"enable_orders": False})
        self.assertEqual(result["orders"], [])
        self.assertEqual(result["summary"]["trades"], 0)


# =============================================================================================
# limit entry (rest_limit: buy 0.04 % below a down bar, cancel after 4 bars, SL 0.3 %, TP 0.5 %)
LIMIT_ROWS = [
    (100.5, 100.6, 99.9, 100.0),  # 0 down bar: limit buy 99.96 -> 99.9 (rounded DOWN to the tick)
    (100.0, 100.3, 99.95, 100.2),  # 1 low 99.95 stays above 99.9: no fill
    (100.2, 100.4, 100.0, 100.1),  # 2 a down bar: the signal is ignored, an order rests
    (100.1, 100.3, 100.0, 100.2),  # 3
    (100.2, 100.3, 100.0, 100.1),  # 4 four bars after bar 0: expired (cancel); a down bar, ignored
    (100.1, 100.2, 99.0, 99.5),  # 5 low 99.0 would have filled 99.9, but it is gone; down bar: new
    #                                order 99.5 x (1 - 0.04 %) = 99.4602 -> 99.4
    (99.5, 99.8, 99.3, 99.6),  # 6 low 99.3 <= 99.4: fills AT 99.4. SL 99.1018 -> 99.2 (up),
    #                                TP 99.897 -> 99.9 (up). The low 99.3 stays above the stop
    (99.6, 100.0, 99.5, 99.9),  # 7 high 100.0 >= 99.9: the target fills at 99.9
    (99.9, 100.0, 99.7, 99.8),  # 8 down bar: a new order 99.8 x 0.9996 = 99.76 -> 99.7 rests
]


class TestLimitEntry(unittest.TestCase):
    def setUp(self) -> None:
        self.result, self.strategy = run_rows("rest_limit", LIMIT_ROWS)

    def test_the_fills_are_at_the_limit_price_and_the_target(self) -> None:
        self.assertEqual(
            fills_of(self.result),
            [("BUY", 0.1, 99.4, False), ("SELL", 0.1, 99.9, True)],
        )

    def test_the_prices_are_rounded_down_to_the_tick(self) -> None:
        got = submitted(self.strategy)
        self.assertEqual(
            [(b, t, s, p) for b, t, s, p, _trig, _post in got],
            [
                (0, "LIMIT", "BUY", 99.9),
                (5, "LIMIT", "BUY", 99.4),
                (8, "LIMIT", "BUY", 99.7),
            ],
        )
        self.assertTrue(all(post for *_x, post in got))  # post-only by default

    def test_cancelled_at_the_close_of_the_fourth_bar_and_replaced_the_bar_after(self) -> None:
        self.assertEqual(events(self.strategy, "canceled")[0][0], 4)
        self.assertIn((4, "expired: 4 bar(s) without a fill"), reasons(self.strategy))
        # the signal of bar 4 was ignored (the cancel was on its way): the next order is bar 5's
        self.assertEqual([s[0] for s in submitted(self.strategy)], [0, 5, 8])

    def test_the_fill_bars_low_is_after_the_fill_so_it_stops_the_position_out(self) -> None:
        # a buy limit fills on the way DOWN: a bar low of 99.0 (below the stop 99.2) can only come
        # after the fill, so the position is stopped out on that bar (the bar-close safety net,
        # at the close 99.6) and is not left to win the target of the next bar
        rows = [*LIMIT_ROWS[:6], (99.5, 99.8, 99.0, 99.6), *LIMIT_ROWS[7:]]
        result, _ = run_rows("rest_limit", rows)
        self.assertEqual(fills_of(result), [("BUY", 0.1, 99.4, False), ("SELL", 0.1, 99.6, True)])

    def test_a_high_before_the_fill_does_not_take_profit_on_the_fill_bar(self) -> None:
        rows = [
            (100.5, 100.6, 99.9, 100.0),  # 0 down bar: limit buy 99.9
            (100.3, 100.5, 99.8, 99.95),  # 1 opens above, high 100.5 >= the target 100.4 BEFORE
            #                                the fill (the price falls to 99.8 and fills 99.9 on the way)
            (99.95, 100.0, 99.9, 99.95),  # 2
        ]
        result, strategy = run_rows("rest_limit", rows)
        self.assertEqual([b for b, _ in events(strategy, "filled")], [1])  # nothing else filled
        self.assertEqual(fills_of(result)[0], ("BUY", 0.1, 99.9, False))
        self.assertNotIn(("SELL", 0.1, 100.4, True), fills_of(result))

    def test_the_level_orders_belong_to_the_position_not_to_the_entry(self) -> None:
        entry_ids = {s[0] for s in self.strategy.sub if not s[7]}
        for seen in self.strategy.lv_seen:
            self.assertFalse(entry_ids & set(seen), seen)
        exits = [s for s in self.strategy.sub if s[7]]
        self.assertEqual(sorted(s[2] for s in exits), ["MARKET_IF_TOUCHED", "STOP_MARKET"])
        self.assertTrue(all(s[3] == "SELL" for s in exits))
        self.assertEqual({bar_of(s[1]) for s in exits}, {6})  # placed when the entry filled

    def test_an_unfilled_order_is_cancelled_when_the_run_stops(self) -> None:
        statuses = [(o["type"], o["status"]) for o in self.result["orders"] if o["type"] == "LIMIT"]
        self.assertEqual(statuses.count(("LIMIT", "FILLED")), 1)
        self.assertEqual(statuses.count(("LIMIT", "CANCELED")), 2)  # expired + stopped

    def test_the_stop_after_the_fill_exits_at_its_level(self) -> None:
        rows = [*LIMIT_ROWS[:7], (99.6, 99.7, 99.0, 99.1), (99.1, 99.3, 99.0, 99.2)]
        result, _ = run_rows("rest_limit", rows)
        self.assertEqual(
            fills_of(result), [("BUY", 0.1, 99.4, False), ("SELL", 0.1, 99.2, True)]
        )  # the stop 99.2 (rounded up), not the bar's close


# =============================================================================================
# stop / breakout entry (rest_stop: buy 0.05 % above an up bar, cancel after 3 bars, SL 0.3 %, TP 0.5 %)
class TestStopEntry(unittest.TestCase):
    def test_a_breakout_fills_at_the_trigger(self) -> None:
        rows = [
            (
                100.0,
                100.6,
                99.9,
                100.4,
            ),  # 0 up bar: trigger 100.4 x 1.0005 = 100.4502 -> 100.5 (up)
            (100.4, 100.45, 100.2, 100.3),  # 1 high 100.45 < 100.5
            (100.3, 100.8, 100.2, 100.7),  # 2 high 100.8 >= 100.5: fills AT 100.5
            (100.7, 101.2, 100.6, 101.0),  # 3 TP 100.5 x 1.005 = 101.0025 -> 101.1: fills there
            (101.0, 101.1, 100.9, 100.95),
        ]
        result, strategy = run_rows("rest_stop", rows)
        self.assertEqual(fills_of(result), [("BUY", 0.1, 100.5, False), ("SELL", 0.1, 101.1, True)])
        self.assertEqual(
            [(b, t, s, p, trig) for b, t, s, p, trig, _ in submitted(strategy)],
            [(0, "STOP_MARKET", "BUY", None, 100.5)],
        )

    def test_a_gap_through_the_trigger_fills_at_the_open(self) -> None:
        rows = [
            (100.0, 100.6, 99.9, 100.4),  # 0 trigger 100.5
            (101.0, 101.3, 100.9, 101.2),  # 1 GAP: opens at 101.0, above the trigger
            (101.2, 101.8, 101.0, 101.7),  # 2 TP 101 x 1.005 = 101.505 -> 101.6
            (101.7, 101.8, 101.6, 101.65),
        ]
        result, _ = run_rows("rest_stop", rows)
        self.assertEqual(fills_of(result), [("BUY", 0.1, 101.0, False), ("SELL", 0.1, 101.6, True)])

    def test_a_short_breakout_and_a_gap_down(self) -> None:
        rows = [
            (
                100.0,
                100.1,
                99.4,
                99.6,
            ),  # 0 down bar: trigger 99.6 x 0.9995 = 99.5502 -> 99.5 (down)
            (99.0, 99.2, 98.7, 98.8),  # 1 GAP down: opens at 99.0, below the trigger: fills at 99.0
            (98.8, 98.9, 98.0, 98.1),  # 2 TP 99.0 x 0.995 = 98.505 -> 98.5 (down)
            (98.1, 98.2, 98.0, 98.1),
        ]
        result, _ = run_rows("rest_stop_short", rows)
        self.assertEqual(fills_of(result), [("SELL", 0.1, 99.0, False), ("BUY", 0.1, 98.5, True)])

    def test_a_short_breakout_inside_the_bar_fills_at_the_trigger(self) -> None:
        rows = [
            (100.0, 100.1, 99.4, 99.6),  # 0 trigger 99.5
            (99.6, 99.7, 99.3, 99.4),  # 1 low 99.3 <= 99.5, the open is above: fills AT 99.5
            (99.4, 99.5, 98.5, 98.9),  # 2 TP 99.5 x 0.995 = 99.0025 -> 99.0 (down): fills there
            (98.9, 99.0, 98.8, 98.9),
        ]
        result, _ = run_rows("rest_stop_short", rows)
        self.assertEqual(fills_of(result), [("SELL", 0.1, 99.5, False), ("BUY", 0.1, 99.0, True)])

    def test_the_stop_loss_after_a_breakout(self) -> None:
        rows = [
            (100.0, 100.6, 99.9, 100.4),
            (100.4, 100.8, 100.2, 100.7),  # 1 fills AT 100.5; SL 100.5 x 0.997 = 100.1985 -> 100.2
            (100.7, 100.8, 100.0, 100.1),  # 2 low 100.0 <= 100.2: the stop fills AT 100.2
            (100.1, 100.2, 100.0, 100.1),
        ]
        result, _ = run_rows("rest_stop", rows)
        self.assertEqual(fills_of(result), [("BUY", 0.1, 100.5, False), ("SELL", 0.1, 100.2, True)])

    def test_the_entry_order_is_a_non_reduce_only_stop_market_beside_the_level_orders(self) -> None:
        rows = [
            (100.0, 100.6, 99.9, 100.4),
            (100.4, 100.8, 100.2, 100.7),
            (100.7, 101.2, 100.6, 101.0),
            (101.0, 101.1, 100.9, 100.95),
        ]
        result, strategy = run_rows("rest_stop", rows)
        entry = [s for s in strategy.sub if not s[7]]
        levels = [s for s in strategy.sub if s[7]]
        self.assertTrue(all(s[2] == "STOP_MARKET" for s in entry))
        self.assertEqual(sorted(s[2] for s in levels), ["MARKET_IF_TOUCHED", "STOP_MARKET"])
        for seen in strategy.lv_seen:
            self.assertFalse({s[0] for s in entry} & set(seen))


# =============================================================================================
class TestPostOnly(unittest.TestCase):
    def test_a_crossing_post_only_order_is_rejected_and_not_retried_on_the_bar(self) -> None:
        rows = [
            (100.5, 100.6, 99.9, 100.0),  # 0 down bar: post-only buy AT the close (offset 0)
            (100.0, 100.1, 99.8, 99.9),  # 1 down bar
            (99.9, 100.0, 99.5, 99.6),  # 2 down bar
            (99.6, 99.8, 99.4, 99.7),  # 3 up
            (99.7, 99.9, 99.6, 99.8),  # 4 up
        ]
        result, strategy = run_rows("rest_post_only", rows)
        self.assertEqual([o["status"] for o in result["orders"]], ["REJECTED"] * 3)
        self.assertEqual(fills_of(result), [])
        # one order per bar, each rejected on its own bar, none re-sent within it
        self.assertEqual([s[0] for s in submitted(strategy)], [0, 1, 2])
        self.assertEqual([b for b, _ in events(strategy, "rejected")], [0, 1, 2])
        self.assertEqual(strategy.skip_stats["rest_rejected"]["count"], 3)

    def test_the_golden_run_mixes_rejected_and_filled_orders(self) -> None:
        result = run_golden("rest_post_only")
        statuses = {o["status"] for o in result["orders"] if o["type"] == "LIMIT"}
        self.assertIn("REJECTED", statuses)

    def test_without_post_only_the_same_order_fills_as_a_taker(self) -> None:
        rows = [
            (100.5, 100.6, 99.9, 100.0),  # 0 down bar: a plain limit buy AT the close
            (100.0, 100.1, 99.8, 99.9),
            (99.9, 100.0, 99.5, 99.6),
            (99.6, 99.8, 99.4, 99.7),
        ]
        patch = (
            "                None,\n                True,\n                3,\n",
            "                None,\n                False,\n                3,\n",
        )
        result, strategy = run_rows("rest_post_only", rows, patch=patch)
        limits = [o["status"] for o in result["orders"] if o["type"] == "LIMIT"]
        self.assertNotIn("REJECTED", limits)
        self.assertIn("FILLED", limits)
        self.assertFalse(any(post for *_x, post in submitted(strategy)))
        self.assertEqual(strategy.skip_stats.get("rest_rejected"), None)


# =============================================================================================
class TestReplace(unittest.TestCase):
    def test_the_order_is_moved_with_modify_and_fills_at_the_new_price(self) -> None:
        rows = [
            (100.2, 100.3, 99.95, 100.0),  # 0 down bar: limit 100.0 x 0.999 = 99.9 rests
            (101.0, 101.1, 100.4, 100.5),  # 1 down bar, price above the order: re-priced to 100.3
            (100.5, 100.6, 100.2, 100.4),  # 2 low 100.2 <= 100.3 (but > 99.9): fills AT 100.3
            (100.4, 101.0, 100.3, 100.95),  # 3 TP 100.3 x 1.005 = 100.8015 -> 100.9
        ]
        result, strategy = run_rows("rest_replace", rows)
        self.assertEqual(fills_of(result), [("BUY", 0.1, 100.3, False), ("SELL", 0.1, 100.9, True)])
        # ONE order was ever sent: it was modified, not replaced by a new one
        self.assertEqual(len(submitted(strategy)), 1)
        self.assertEqual(len([o for o in result["orders"] if o["type"] == "LIMIT"]), 1)

    def test_without_the_move_the_old_price_would_not_have_filled(self) -> None:
        # the same bars with 'ignore': the order stays at 99.9 and nothing fills
        rows = [
            (100.2, 100.3, 99.95, 100.0),
            (101.0, 101.1, 100.4, 100.5),
            (100.5, 100.6, 100.2, 100.4),
            (100.4, 101.0, 100.3, 100.95),
        ]
        patch = (
            "                3,\n                True,\n                2,\n",
            "                3,\n                False,\n                2,\n",
        )
        result, strategy = run_rows("rest_replace", rows, patch=patch)
        self.assertEqual(fills_of(result), [])


# =============================================================================================
class TestFlip(unittest.TestCase):
    def test_close_opposite_closes_at_market_and_rests_the_new_order(self) -> None:
        rows = [
            (100.2, 100.3, 99.95, 100.0),  # 0 down: buy limit 99.96 -> 99.9
            (
                100.0,
                100.1,
                99.5,
                99.8,
            ),  # 1 fills AT 99.9; SL 0.6 % = 99.3006 -> 99.4; a down bar: ignored
            (
                99.8,
                100.5,
                99.8,
                100.4,
            ),  # 2 up bar: sell limit with Close opposite: the long is CLOSED
            #                                AT MARKET (100.4) now, the sell rests at 100.4 x 1.0004 -> 100.5
            (100.4, 100.7, 100.3, 100.6),  # 3 high 100.7 >= 100.5: the short fills AT 100.5
            (
                100.6,
                101.2,
                100.5,
                101.0,
            ),  # 4 SL 100.5 x 1.006 = 101.103 -> 101.1 (down): buy stop fills
            (101.0, 101.1, 100.6, 100.8),  # 5 down bar: buy limit 100.76 -> 100.7
            (100.8, 100.9, 100.2, 100.3),  # 6 fills AT 100.7
        ]
        result, strategy = run_rows("rest_flip", rows)
        fills = fills_of(result)
        self.assertEqual(fills[0], ("BUY", 0.1, 99.9, False))
        self.assertEqual(fills[1], ("SELL", 0.1, 100.4, True))  # the position closed at market
        self.assertEqual(fills[2], ("SELL", 0.1, 100.5, False))  # then the resting short
        self.assertEqual(fills[3], ("BUY", 0.1, 101.1, True))  # its stop loss
        self.assertEqual(fills[4], ("BUY", 0.1, 100.7, False))
        # the resting order was sent on bar 2, the bar of the market close (a `close_all` order)
        sent = [(b, t) for b, t, *_ in submitted(strategy)]
        self.assertEqual(sent[1], (2, "LIMIT"))
        self.assertEqual([b for b, _ in events(strategy, "filled")][:3], [1, 2, 3])


# =============================================================================================
GUARD_ROWS = [
    (100.2, 100.3, 99.95, 100.0),  # 0 down bar, flat: market buy at the close 100.0. SL 99.7
    (
        100.0,
        100.2,
        99.8,
        99.9,
    ),  # 1 down bar: the add-on limit rests 1 % below: 99.9 x 0.99 = 98.901 -> 98.9
    (
        99.9,
        99.95,
        99.5,
        99.6,
    ),  # 2 low 99.5 <= 99.7: the stop fills AT 99.7 (a loss of 0.03 >= 0.02)
    (99.6, 99.7, 98.0, 98.2),  # 3 low 98.0 <= 98.9: the add-on would fill here if it still rested
    (98.2, 98.3, 98.0, 98.1),  # 4 a down bar: no entry any more today
]
GUARD_PATCH = ("self._dl_amount = 15.0", "self._dl_amount = 0.02")


class TestDailyLossGuard(unittest.TestCase):
    def check(self, result: dict, strategy: Any) -> None:
        self.assertEqual(
            fills_of(result),
            [("BUY", 0.1, 100.0, False), ("SELL", 0.1, 99.7, True)],
        )
        # the add-on never filled, although bar 3 went through its price
        adds = [o for o in result["orders"] if o["type"] == "LIMIT"]
        self.assertEqual([o["status"] for o in adds], ["CANCELED"])
        self.assertEqual(events(strategy, "canceled")[0][0], 2)  # cancelled on the stop-out bar
        # and no entry followed on bars 3 / 4 (the guard blocks them)
        self.assertEqual([s[0] for s in submitted(strategy)], [0, 1])
        self.assertIn("daily_loss_limit", strategy.skip_stats)

    def test_a_stop_out_cancels_the_resting_add_on_and_the_guard_blocks_the_day(self) -> None:
        result, strategy = run_rows("rest_guard", GUARD_ROWS, patch=GUARD_PATCH)
        self.check(result, strategy)
        self.assertEqual(reasons(strategy), [(2, "an exit order filled")])

    def test_the_guard_cancels_on_its_own_when_the_exit_hook_is_off(self) -> None:
        result, strategy = run_rows("rest_guard", GUARD_ROWS, patch=GUARD_PATCH, nohook=True)
        self.check(result, strategy)
        self.assertEqual(reasons(strategy), [(2, "the daily loss limit is reached")])

    def test_without_the_cancel_the_add_on_would_have_filled(self) -> None:
        # the same rows with the day guard and the cancel both off: the add-on fills on bar 3
        code = (GOLDEN / "rest_guard.py").read_text()
        self.assertIn("self._dl_amount = 15.0", code)
        result, strategy = run_rows(
            "rest_guard",
            GUARD_ROWS,
            patch=GUARD_PATCH,
            nohook=True,
            options={"close_positions_on_stop": True},
        )
        self.assertEqual(len([f for f in fills_of(result) if not f[3]]), 1)


# =============================================================================================
class TestAgainstAnOracle(unittest.TestCase):
    """
    Over the 2500-bar fixture, from the order records and the bars only: every resting entry is
    priced from the close of the bar it was placed on and fills at its limit / trigger.
    """

    def run_with_record(self, name: str):
        result, strategy, bars = run_long(name, extra=rec())
        by_close = {int(b.ts_event): b for b in bars}
        return result, strategy, by_close

    def filled_entries(self, result: dict, strategy: Any) -> list[tuple[Any, ...]]:
        filled = {cid.rsplit("-", 1)[-1] for k, _ns, cid in strategy.ev if k == "filled"}
        out = []
        for s in strategy.sub:
            if s[7]:
                continue
            if s[0].rsplit("-", 1)[-1] in filled:
                out.append(s)
        return out

    def test_limit_buys_fill_at_the_computed_limit(self) -> None:
        result, strategy, bars = self.run_with_record("rest_limit")
        fills = {o["id"]: o for o in result["orders"] if o["status"] == "FILLED"}
        checked = 0
        for s in strategy.sub:
            if s[7] or s[0] not in fills:
                continue
            close = float(bars[s[1]].close)
            want = floor_tick(close * (1 - 0.0004))
            self.assertEqual(float(s[4]), want, s)
            self.assertAlmostEqual(fills[s[0]]["avg_price"], want, places=6, msg=s)
            checked += 1
        self.assertGreater(checked, 20)

    def test_limit_sells_fill_at_the_computed_limit(self) -> None:
        result, strategy, bars = self.run_with_record("rest_limit_short")
        fills = {o["id"]: o for o in result["orders"] if o["status"] == "FILLED"}
        checked = 0
        for s in strategy.sub:
            if s[7] or s[0] not in fills:
                continue
            want = ceil_tick(float(bars[s[1]].close) * (1 + 0.0004))
            self.assertEqual(float(s[4]), want, s)
            self.assertAlmostEqual(fills[s[0]]["avg_price"], want, places=6, msg=s)
            checked += 1
        self.assertGreater(checked, 20)

    def test_stop_buys_fill_at_the_trigger_or_the_open(self) -> None:
        result, strategy, bars = self.run_with_record("rest_stop")
        fills = {o["id"]: o for o in result["orders"] if o["status"] == "FILLED"}
        times = {cid: ns for k, ns, cid in strategy.ev if k == "filled"}
        gaps = checked = 0
        for s in strategy.sub:
            if s[7] or s[0] not in fills:
                continue
            want = ceil_tick(float(bars[s[1]].close) * (1 + 0.0005))
            self.assertEqual(float(s[5]), want, s)
            fill_bar = bars[times[s[0]]]
            expected = max(want, float(fill_bar.open))
            self.assertAlmostEqual(fills[s[0]]["avg_price"], expected, places=6, msg=s)
            self.assertGreaterEqual(float(fill_bar.high), want)
            gaps += float(fill_bar.open) > want
            checked += 1
        self.assertGreater(checked, 20)

    def test_stop_sells_fill_at_the_trigger_or_the_open(self) -> None:
        result, strategy, bars = self.run_with_record("rest_stop_short")
        fills = {o["id"]: o for o in result["orders"] if o["status"] == "FILLED"}
        times = {cid: ns for k, ns, cid in strategy.ev if k == "filled"}
        checked = 0
        for s in strategy.sub:
            if s[7] or s[0] not in fills:
                continue
            want = floor_tick(float(bars[s[1]].close) * (1 - 0.0005))
            self.assertEqual(float(s[5]), want, s)
            fill_bar = bars[times[s[0]]]
            self.assertAlmostEqual(
                fills[s[0]]["avg_price"], min(want, float(fill_bar.open)), places=6, msg=s
            )
            checked += 1
        self.assertGreater(checked, 20)

    def test_at_most_one_entry_order_lives_at_a_time(self) -> None:
        for name in ("rest_limit", "rest_stop", "rest_replace", "rest_flip"):
            result, strategy, _bars = self.run_with_record(name)
            ended = {
                cid: ns for k, ns, cid in strategy.ev if k in ("canceled", "filled", "rejected")
            }
            entries = [s for s in strategy.sub if not s[7] and s[2] in ("LIMIT", "STOP_MARKET")]
            entries.sort(key=lambda s: s[1])
            for earlier, later in zip(entries, entries[1:], strict=False):
                end = ended.get(earlier[0])
                self.assertIsNotNone(end, (name, earlier))
                self.assertLessEqual(end, later[1], (name, earlier, later))

    def test_every_expired_order_lived_exactly_the_configured_bars(self) -> None:
        result, strategy, _ = self.run_with_record("rest_limit")
        created = {s[0]: s[1] for s in strategy.sub if not s[7]}
        filled = {cid for k, _ns, cid in strategy.ev if k == "filled"}
        spans = [
            (ns - created[cid]) // fixtures.BAR_NS
            for k, ns, cid in strategy.ev
            if k == "canceled" and cid in created and cid not in filled
        ]
        self.assertGreater(len(spans), 20)
        # 4 bars; the last order of the run is cancelled by the stop of the engine instead
        self.assertEqual(sorted(set(spans))[:1], [4])
        self.assertLessEqual(len(set(spans)), 2)


# =============================================================================================
class TestMultiTimeframe(unittest.TestCase):
    def test_expiry_counts_bars_of_the_trigger_timeframe(self) -> None:
        result, strategy, _ = run_long("rest_mtf", extra=rec())
        created = {s[0]: s[1] for s in strategy.sub if not s[7]}
        filled = {cid for k, _ns, cid in strategy.ev if k == "filled"}
        spans = {
            (ns - created[cid]) // fixtures.BAR_NS
            for k, ns, cid in strategy.ev
            if k == "canceled" and cid in created and cid not in filled
        }
        self.assertTrue(spans)
        self.assertEqual(min(spans), 30)  # 2 trigger bars of 15 minutes
        self.assertEqual(len(created), len(created))
        self.assertEqual(
            [o for o in result["orders"] if o["status"] == "DENIED"],
            [],
        )


# =============================================================================================
class TestRestartRule(unittest.TestCase):
    def test_orders_found_resting_at_start_are_cancelled_and_exit_orders_are_not(self) -> None:
        extra = '''

class _Start(GraphStrategy):
    """Rests a far-away limit entry and a far-away reduce-only order, then 'restarts'."""

    def cancel_order(self, client_order_id, client_id=None, params=None):
        self.cancels = getattr(self, "cancels", []) + [str(client_order_id)]
        super().cancel_order(client_order_id, client_id, params)

    def on_bar(self, bar):
        if self._bar_count == 20:
            instrument = self.cache.instrument(self._instrument_id)
            self.resting_ids = []
            for reduce_only, side in ((False, OrderSide.BUY), (True, OrderSide.SELL)):
                order = self.order_factory.limit(
                    self._instrument_id,
                    side,
                    instrument.make_qty(0.1),
                    instrument.make_price(1000.0 if side == OrderSide.BUY else 99999.0),
                    reduce_only=reduce_only,
                )
                self.submit_order(order)
                self.resting_ids.append(str(order.client_order_id))
        if self._bar_count == 30:
            self._rest_on_start()
        super().on_bar(bar)


def create_strategy(instrument_id, bar_type, options):
    allowed = ("max_order_notional", "max_position_qty", "enable_orders", "level_exits", "close_positions_on_stop")
    kwargs = {k: options[k] for k in allowed if k in options}
    return _Start(GraphStrategyConfig(instrument_id=instrument_id, bar_type=bar_type, **kwargs))
'''
        result, strategy, _ = run_long("rest_limit", extra=extra)
        self.assertEqual(result["status"], "completed", result.get("error"))
        entry_id, exit_id = strategy.resting_ids
        self.assertIn(entry_id, strategy.cancels)
        self.assertNotIn(exit_id, strategy.cancels)  # reduce-only: not an entry, not ours to cancel
        by_id = {o["id"]: o for o in result["orders"]}
        self.assertEqual(by_id[entry_id]["status"], "CANCELED")


if __name__ == "__main__":
    unittest.main()
