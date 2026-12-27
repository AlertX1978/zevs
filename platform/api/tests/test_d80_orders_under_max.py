"""
Patch D80: every order a strategy sends is under the largest order quantity that applies to its type.

The reproduction (`TestTheReproduction`): a made-up instrument (lot 1, maximum 500,000) and a strategy that scales
in until the position is 750,000. Before D80 the close was ONE reduce-only market order of the whole position, the
risk engine denied it (QUANTITY_EXCEEDS_MAXIMUM) on every bar, and the position stayed open.

The tests compile real graphs with the real compiler and run them in the real backtest engine (no result document:
the API image has no pandas; the worker tests read the result document, `platform/worker/tests/test_d80_warnings.py`).
"""

from __future__ import annotations

import unittest

from platform_worker import fixtures

from . import d80_rig as rig

MAX = 500_000
MKT = 197_500


def sells(run: rig.Run, *, reduce_only: bool = True) -> list[tuple]:
    return sorted(
        (o for o in run.orders if o[0] == "SELL" and o[3] == reduce_only), key=lambda o: o[5]
    )


def buys(run: rig.Run, *, reduce_only: bool = False) -> list[tuple]:
    return sorted(
        (o for o in run.orders if o[0] == "BUY" and o[3] == reduce_only), key=lambda o: o[5]
    )


def exit_cluster(run: rig.Run) -> tuple[int, list[tuple]]:
    """
    The time of the first closing MARKET order and every closing MARKET order within the next 10 seconds (one exit).
    """
    closing = sorted(
        (o for o in run.orders if o[3] and o[2] == "MARKET" and o[0] == "SELL"), key=lambda o: o[5]
    )
    first = closing[0][5]
    return first, [o for o in closing if o[5] <= first + 10_000_000_000]


def flat_bars(instrument, rows: list[tuple[float, float, float, float]], lead: int = 4) -> list:
    """
    `lead` quiet bars at 100.0 (the strategy scales in on them), then the given rows.
    """
    quiet = [(100.0, 100.2, 99.8, 100.0)] * lead
    return rig.hand_bars(instrument, quiet + rows)


class TestTheReproduction(unittest.TestCase):
    def test_a_position_above_the_maximum_closes_completely_and_nothing_is_denied(self) -> None:
        code = rig.compile_code(rig.scale_in_graph(entry_when="ema"))
        run = rig.run(code, count=900)
        self.assertGreater(run.closed, 0)
        bought = sum(q for _s, q, _k, _ro, st, _t in buys(run) if st == "FILLED")
        self.assertGreater(bought, MAX)
        self.assertEqual(run.denied, [])
        self.assertLessEqual(run.biggest(reduce_only=True), MAX)
        self.assertEqual(run.open_qty(), 0)

    def test_the_position_really_was_above_the_maximum(self) -> None:
        code = rig.compile_code(rig.scale_in_graph(entry_when="ema"))
        run = rig.run(code, count=900)
        first_close = min(o[5] for o in sells(run))
        before = sum(o[1] for o in buys(run) if o[5] < first_close and o[4] == "FILLED")
        self.assertEqual(before % 150_000, 0)
        self.assertGreater(before, MAX)

    def test_a_short_position_closes_the_same_way(self) -> None:
        code = rig.compile_code(rig.scale_in_graph(entry_when="ema", side="sell"))
        run = rig.run(code, count=900)
        self.assertGreater(run.closed, 0)
        self.assertEqual(run.denied, [])
        self.assertEqual(run.open_qty(), 0)
        closing = [o for o in run.orders if o[0] == "BUY" and o[3]]
        self.assertTrue(closing)
        self.assertLessEqual(max(o[1] for o in closing), MAX)

    def test_a_position_at_the_maximum_still_closes_with_one_order(self) -> None:
        # exactly at the limit: no chunking, close_all_positions exactly as before
        code = rig.compile_code(
            rig.scale_in_graph(entry_when="ema", size=500_000, max_position=500_000)
        )
        run = rig.run(code, count=900)
        self.assertEqual(run.denied, [])
        self.assertEqual({o[1] for o in sells(run)}, {500_000})
        self.assertEqual(run.open_qty(), 0)


class TestOrderValueCap(unittest.TestCase):
    """
    An order value cap whose chunk (95 % of the cap at the price) is above the largest order: the chunk is cut to the
    largest order.
    """

    CAP = 5e10  # 95 % of it at 60,000 is a chunk of about 790,000 DEMO: above the maximum

    def test_chunks_are_under_the_maximum(self) -> None:
        code = rig.compile_code(rig.scale_in_graph(entry_when="ema"))
        run = rig.run(code, count=900, options={"max_order_notional": self.CAP})
        self.assertGreater(run.closed, 0)
        self.assertEqual(run.denied, [])
        self.assertLessEqual(run.biggest(reduce_only=True), MAX)
        self.assertEqual(run.open_qty(), 0)

    def test_the_five_chunk_rule_counts_with_the_smaller_chunk(self) -> None:
        # entries of 500,000 up to 5,000,000; a full exit must fit in 5 chunks of 500,000 (not of 632,500)
        code = rig.compile_code(
            rig.scale_in_graph(entry_when="ema", size=500_000, max_position=5_000_000)
        )
        run = rig.run(code, count=900, options={"max_order_notional": 3e10})
        self.assertEqual(run.denied, [])
        self.assertEqual(run.open_qty(), 0)
        entries = buys(run)
        peak = 0
        held = 0
        events = sorted(
            [(o[5], o[1], 1) for o in entries if o[4] == "FILLED"]
            + [(o[5], o[1], -1) for o in sells(run) if o[4] == "FILLED"]
        )
        for _t, qty, sign in events:
            held += sign * qty
            peak = max(peak, held)
        self.assertLessEqual(peak, 5 * MAX)
        # the whole exit goes out in one bar: at most 5 closing orders share a time stamp
        times = [o[5] for o in sells(run)]
        self.assertLessEqual(max(times.count(t) for t in set(times)), 5)

    def test_without_a_maximum_in_the_way_the_cap_works_as_before(self) -> None:
        # a cap whose chunk (95 % of 4e9 at about 60,000 = about 63,000) is under the maximum: closing orders are
        # chunks of that size (not the 250,000 of the entries), nothing is denied
        code = rig.compile_code(
            rig.scale_in_graph(entry_when="ema", size=250_000, max_position=750_000)
        )
        run = rig.run(code, count=900, options={"max_order_notional": 4e9})
        self.assertEqual(run.denied, [])
        closing = {o[1] for o in sells(run) if o[4] == "FILLED"}
        self.assertTrue(closing)
        self.assertLessEqual(max(closing), 75_000)  # the cap's chunk, not the largest order
        self.assertLess(max(closing), MAX)
        self.assertEqual(run.open_qty(), 0)


class TestMarketMaximum(unittest.TestCase):
    """
    Bybit's largest MARKET order (197,500 for DEMO) is lower than its largest order (500,000).
    """

    def test_no_market_order_is_above_the_market_maximum(self) -> None:
        code = rig.compile_code(rig.scale_in_graph(entry_when="ema"))
        run = rig.run(code, count=900, options={"max_market_qty": MKT})
        self.assertGreater(run.closed, 0)
        self.assertEqual(run.denied, [])
        self.assertLessEqual(run.biggest(market=True), MKT)
        self.assertEqual(run.open_qty(), 0)
        entries = {o[1] for o in buys(run)}
        self.assertEqual(max(entries), MKT)  # the entry of 300,000 is cut to 197,500

    def test_without_the_figure_the_same_strategy_sends_bigger_orders(self) -> None:
        code = rig.compile_code(rig.scale_in_graph(entry_when="ema"))
        run = rig.run(code, count=900)
        self.assertEqual(run.biggest(market=True, reduce_only=False), 300_000)

    def test_a_position_between_the_two_maxima_closes_in_chunks(self) -> None:
        # 375,000 is under the instrument's 500,000 but over the market maximum
        code = rig.compile_code(
            rig.scale_in_graph(entry_when="ema", size=375_000, max_position=375_000)
        )
        plain = rig.run(code, count=900)
        self.assertEqual({o[1] for o in sells(plain)}, {375_000})  # as before: one order
        run = rig.run(code, count=900, options={"max_market_qty": MKT})
        self.assertEqual(run.denied, [])
        self.assertLessEqual(run.biggest(reduce_only=True), MKT)
        self.assertEqual(run.open_qty(), 0)

    def test_a_limit_entry_may_use_the_instruments_maximum(self) -> None:
        nodes = [
            rig.n("src", "bars", instrument_id=rig.INST, interval=rig.BAR),
            rig.n("sig", "calculus", expr="close < open"),
            rig.n("size", "position_size", mode="fixed_qty", qty=375_000),
            rig.n("re", "limit_entry", side="buy", offset_pct=0.04, post_only=True, expire_bars=4),
        ]
        edges = [rig.e("sig", "out", "re", "when"), rig.e("size", "size", "re", "size")]
        code = rig.compile_code(
            {"schema_version": 1, "name": "d80 limit", "nodes": nodes, "edges": edges}
        )
        run = rig.run(code, count=300, options={"max_market_qty": MKT})
        limit_orders = [o for o in run.orders if o[2] == "LIMIT"]
        self.assertTrue(limit_orders)
        self.assertEqual({o[1] for o in limit_orders}, {375_000})
        self.assertEqual(run.denied, [])

    def test_a_stop_entry_is_a_market_order_and_is_cut(self) -> None:
        nodes = [
            rig.n("src", "bars", instrument_id=rig.INST, interval=rig.BAR),
            rig.n("sig", "calculus", expr="close > open"),
            rig.n("size", "position_size", mode="fixed_qty", qty=375_000),
            rig.n("re", "stop_entry", side="buy", offset_pct=0.05, expire_bars=3),
        ]
        edges = [rig.e("sig", "out", "re", "when"), rig.e("size", "size", "re", "size")]
        code = rig.compile_code(
            {"schema_version": 1, "name": "d80 stop", "nodes": nodes, "edges": edges}
        )
        run = rig.run(code, count=300, options={"max_market_qty": MKT})
        stops = [o for o in run.orders if o[2] == "STOP_MARKET" and not o[3]]
        self.assertTrue(stops)
        self.assertEqual({o[1] for o in stops}, {MKT})
        self.assertEqual(run.denied, [])
        plain = rig.run(code, count=300)
        self.assertEqual(
            {o[1] for o in plain.orders if o[2] == "STOP_MARKET" and not o[3]}, {375_000}
        )

    def test_the_skip_reason_names_the_market_order(self) -> None:
        instrument = rig.demo(
            min_quantity="250000"
        )  # smaller than the smallest order: every entry is skipped
        code = rig.compile_code(rig.scale_in_graph(entry_when="ema"))
        run = rig.run(code, instrument=instrument, count=300, options={"max_market_qty": MKT})
        self.assertEqual(run.orders, [])
        stats = run.strategy.skip_stats
        self.assertEqual(set(stats), {"instrument_max_qty"})
        self.assertIn("max market order quantity 197500", stats["instrument_max_qty"]["detail"])
        plain = rig.run(code, instrument=instrument, count=300)
        self.assertNotIn(
            "market order",
            plain.strategy.skip_stats.get("instrument_max_qty", {}).get("detail", ""),
        )

    def test_a_figure_that_makes_no_sense_is_ignored(self) -> None:
        code = rig.compile_code(rig.scale_in_graph(entry_when="ema"))
        base = rig.run(code, count=300)
        for bad in (0, -5, float("nan"), True, "197500", None, float("inf")):
            with self.subTest(value=bad):
                run = rig.run(code, count=300, options={"max_market_qty": bad})
                self.assertEqual(run.orders, base.orders)

    def test_a_market_maximum_above_the_instruments_changes_nothing(self) -> None:
        code = rig.compile_code(rig.scale_in_graph(entry_when="ema"))
        base = rig.run(code, count=300)
        run = rig.run(code, count=300, options={"max_market_qty": 12_500_000})
        self.assertEqual(run.orders, base.orders)

    def test_an_instrument_without_a_maximum_uses_the_market_maximum(self) -> None:
        code = rig.compile_code(rig.scale_in_graph(entry_when="ema"))
        run = rig.run(
            code,
            count=300,
            options={"max_market_qty": MKT},
            instrument=rig.demo(max_quantity="22500000"),
        )
        self.assertLessEqual(run.biggest(market=True), MKT)


class TestStopsAndTargets(unittest.TestCase):
    """
    A stop loss, a take profit and a trailing exit still close a position above the maximum: the level orders do not
    rest (one order cannot be that big, and chunks cannot rest side by side), and the bar-close check or the live
    mark price closes it in chunks.
    """

    def graph(self, **extra) -> dict:
        nodes, edges = [], []
        if extra.get("sl"):
            nodes.append(rig.n("sl", "stop_loss", percent=extra["sl"]))
        if extra.get("tp"):
            nodes.append(rig.n("tp", "take_profit", percent=extra["tp"]))
        if extra.get("trail"):
            nodes.append(
                rig.n(
                    "trail",
                    "armed_trailing_exit",
                    arm_kind="profit_pct",
                    arm_profit_pct=0.25,
                    trail_kind="percent",
                    trail_percent=0.15,
                )
            )
        return rig.scale_in_graph(
            size=extra.get("size", 300_000),
            max_position=extra.get("max_position", 750_000),
            extra_nodes=nodes,
            extra_edges=edges,
        )

    def exit_sells(self, run: rig.Run) -> list[tuple]:
        return sells(run)

    def check_exit(self, run: rig.Run, expected_qty: int, price_bar: int) -> None:
        self.assertEqual(run.denied, [])
        first_time, first_exit = exit_cluster(run)
        self.assertEqual(sum(o[1] for o in first_exit), expected_qty)
        self.assertTrue(all(o[1] <= MAX for o in first_exit))
        # at the close of the bar that hit the level (a chunked market exit), not a resting level order
        self.assertEqual(first_time, fixtures.T0_NS + (price_bar + 1) * fixtures.BAR_NS)
        # the level orders of the early, smaller positions rested; none that was filled is a stop
        self.assertEqual({o[2] for o in sells(run) if o[4] == "FILLED"}, {"MARKET"})

    def test_stop_loss(self) -> None:
        instrument = rig.demo()
        bars = flat_bars(instrument, [(100.0, 100.0, 97.0, 98.0), (98.0, 98.2, 97.8, 98.0)])
        run = rig.run(rig.compile_code(self.graph(sl=1.0)), instrument=instrument, bars=bars)
        self.check_exit(run, 750_000, 4)

    def test_take_profit(self) -> None:
        instrument = rig.demo()
        bars = flat_bars(instrument, [(100.0, 103.0, 100.0, 102.0), (102.0, 102.2, 101.8, 102.0)])
        run = rig.run(rig.compile_code(self.graph(tp=2.0)), instrument=instrument, bars=bars)
        self.check_exit(run, 750_000, 4)

    def test_trailing_exit(self) -> None:
        instrument = rig.demo()
        bars = flat_bars(
            instrument,
            [
                (100.0, 101.0, 100.0, 101.0),
                (101.0, 101.0, 100.5, 100.6),
                (100.6, 100.8, 100.4, 100.6),
            ],
        )
        run = rig.run(rig.compile_code(self.graph(trail=True)), instrument=instrument, bars=bars)
        self.check_exit(run, 750_000, 5)

    def test_the_same_exits_with_the_live_exit_path_off_and_on(self) -> None:
        # level_exits False is the live path without a mark price: the bar-close check
        instrument = rig.demo()
        bars = flat_bars(instrument, [(100.0, 100.0, 97.0, 98.0), (98.0, 98.2, 97.8, 98.0)])
        run = rig.run(
            rig.compile_code(self.graph(sl=1.0)),
            instrument=instrument,
            bars=bars,
            options={"level_exits": False},
        )
        self.check_exit(run, 750_000, 4)

    def test_stop_loss_on_the_mark_price_in_the_middle_of_a_bar(self) -> None:
        instrument = rig.demo()
        bars = flat_bars(instrument, [(100.0, 100.2, 99.8, 100.0)] * 4)
        from nautilus_trader.model import MarkPriceUpdate, Price

        drop_at = fixtures.T0_NS + 8 * fixtures.BAR_NS + 20_000_000_000
        marks = []
        t = fixtures.T0_NS + 6 * fixtures.BAR_NS
        while t < fixtures.T0_NS + 11 * fixtures.BAR_NS:
            px = 97.0 if drop_at <= t < drop_at + 3_000_000_000 else 100.0
            marks.append(MarkPriceUpdate(instrument.id, Price(px, 2), t, t))
            t += 500_000_000
        run = rig.run(
            rig.compile_code(self.graph(sl=1.0)),
            instrument=instrument,
            bars=bars,
            options={"level_exits": False},
            marks=marks,
            extra=rig.PROBE,
        )
        self.assertEqual(run.denied, [])
        reasons = [c[1] for c in run.strategy.calls]
        self.assertIn("stop loss (mark 1 s)", reasons)
        first_time = sells(run)[0][5]
        offset = (first_time - fixtures.T0_NS) % fixtures.BAR_NS
        self.assertTrue(
            20_000_000_000 <= offset <= 22_000_000_000, offset
        )  # 20 s into a bar, not a bar close
        first_exit = [o for o in sells(run) if o[5] == first_time]
        self.assertTrue(all(o[1] <= MAX for o in first_exit))
        self.assertEqual(
            sum(o[1] for o in sells(run) if o[5] <= first_time + 5_000_000_000), 750_000
        )

    def test_a_position_under_the_maximum_still_rests_its_level_orders(self) -> None:
        instrument = rig.demo()
        bars = flat_bars(instrument, [(100.0, 100.0, 97.0, 98.0), (98.0, 98.2, 97.8, 98.0)])
        graph = self.graph(sl=1.0, size=375_000, max_position=375_000)
        run = rig.run(rig.compile_code(graph), instrument=instrument, bars=bars)
        self.assertIn("STOP_MARKET", run.kinds())
        self.assertEqual(run.denied, [])
        filled = [o for o in sells(run) if o[4] == "FILLED"]
        self.assertEqual(filled[0][2], "STOP_MARKET")  # fills at the level, as before D80

    def test_a_position_over_the_market_maximum_does_not_rest_a_stop(self) -> None:
        instrument = rig.demo()
        bars = flat_bars(instrument, [(100.0, 100.0, 97.0, 98.0), (98.0, 98.2, 97.8, 98.0)])
        graph = self.graph(sl=1.0, size=375_000, max_position=375_000)
        run = rig.run(
            rig.compile_code(graph),
            instrument=instrument,
            bars=bars,
            options={"max_market_qty": MKT},
        )
        self.assertEqual(run.denied, [])
        first_time, first_exit = exit_cluster(run)
        self.assertEqual(first_time, fixtures.T0_NS + 5 * fixtures.BAR_NS)
        self.assertEqual(sum(o[1] for o in first_exit), 375_000)
        self.assertTrue(all(o[1] <= MKT for o in first_exit))
        self.assertEqual(len(first_exit), 2)  # 197,500 and 177,500

    def test_no_level_order_over_the_maximum_is_sent_so_none_is_denied(self) -> None:
        # the level order of 750,000 would have been denied at submit (base); now none is sent
        instrument = rig.demo()
        bars = flat_bars(instrument, [(100.0, 100.0, 97.0, 98.0), (98.0, 98.2, 97.8, 98.0)])
        run = rig.run(rig.compile_code(self.graph(sl=1.0)), instrument=instrument, bars=bars)
        self.assertEqual([r for r in run.denied if "QUANTITY_EXCEEDS_MAXIMUM" in r], [])


class TestFlattenAndReverse(unittest.TestCase):
    def test_flatten_only_closes_a_big_position_in_chunks(self) -> None:
        code = rig.compile_code(
            rig.scale_in_graph()
        )  # "always buy" up to 750,000: never closes by itself
        instrument = rig.demo()
        bars = rig.hand_bars(instrument, [(100.0, 100.2, 99.8, 100.0)] * 14)
        run = rig.run(
            code, instrument=instrument, bars=bars, extra=rig.PROBE, options={"flatten_bar": 8}
        )
        self.assertEqual(run.denied, [])
        self.assertEqual(run.open_qty(), 0)
        self.assertIn("flatten (stop requested)", [c[1] for c in run.strategy.calls])
        self.assertLessEqual(run.biggest(reduce_only=True), MAX)
        # flatten-only enters nothing afterwards
        flat_time = sells(run)[0][5]
        self.assertEqual([o for o in buys(run) if o[5] > flat_time], [])

    def test_flatten_only_with_the_market_maximum(self) -> None:
        code = rig.compile_code(rig.scale_in_graph())
        instrument = rig.demo()
        bars = rig.hand_bars(instrument, [(100.0, 100.2, 99.8, 100.0)] * 14)
        run = rig.run(
            code,
            instrument=instrument,
            bars=bars,
            extra=rig.PROBE,
            options={"flatten_bar": 8, "max_market_qty": MKT},
        )
        self.assertEqual(run.denied, [])
        self.assertEqual(run.open_qty(), 0)
        self.assertLessEqual(run.biggest(reduce_only=True), MKT)

    def test_the_reverse_path_closes_a_big_position_before_entering_the_other_way(self) -> None:
        code = rig.compile_code(rig.scale_in_graph(entry_when="ema", reverse=True))
        run = rig.run(code, count=900)
        self.assertEqual(run.denied, [])
        self.assertLessEqual(run.biggest(reduce_only=True), MAX)
        # the other side was entered: sells that are not reduce-only
        self.assertTrue(sells(run, reduce_only=False))
        # and no order of either side is over the maximum
        self.assertLessEqual(run.biggest(market=True), MAX)

    def test_the_reverse_path_with_the_market_maximum(self) -> None:
        code = rig.compile_code(rig.scale_in_graph(entry_when="ema", reverse=True))
        run = rig.run(code, count=900, options={"max_market_qty": MKT})
        self.assertEqual(run.denied, [])
        self.assertLessEqual(run.biggest(market=True), MKT)

    def test_a_position_over_five_chunks_closes_over_the_following_seconds(self) -> None:
        # no order value cap: no five-chunk rule on entries. 1,500,000 in chunks of 197,500 is 8 orders: 5 in the first
        # bar, the rest one second later
        code = rig.compile_code(
            rig.scale_in_graph(entry_when="ema", size=197_500, max_position=1_500_000)
        )
        run = rig.run(code, count=900, options={"max_market_qty": MKT})
        self.assertEqual(run.denied, [])
        self.assertEqual(run.open_qty(), 0)
        first, cluster = exit_cluster(run)
        held = sum(o[1] for o in buys(run) if o[5] < first and o[4] == "FILLED")
        self.assertEqual(held, 1_500_000)
        self.assertEqual(sum(o[1] for o in cluster), 1_500_000)
        at_first = [o for o in cluster if o[5] == first]
        self.assertEqual(len(at_first), 5)
        self.assertEqual(len(cluster) - len(at_first), 3)  # the rest, one second later

    def test_a_partial_close_over_the_maximum_goes_in_chunks(self) -> None:
        nodes = [
            rig.n("up_bar", "calculus", expr="close > open"),
            rig.n("pc", "partial_close", percent=90.0),
        ]
        edges = [rig.e("up_bar", "out", "pc", "when")]
        graph = rig.scale_in_graph(extra_nodes=nodes, extra_edges=edges)
        code = rig.compile_code(graph)
        instrument = rig.demo()
        rows = [(100.0, 100.2, 99.8, 100.0)] * 5 + [(100.0, 100.5, 99.9, 100.4)]
        run = rig.run(code, instrument=instrument, bars=rig.hand_bars(instrument, rows))
        self.assertEqual(run.denied, [])
        self.assertLessEqual(run.biggest(reduce_only=True), MAX)
        closing = sum(o[1] for o in sells(run) if o[4] == "FILLED")
        self.assertGreaterEqual(closing, 675_000)


if __name__ == "__main__":
    unittest.main()
