"""
Patch D45a (compiler v28): supplementary coins, the `market_bars` block.

Compile side: the block and its limits, the clocks, what always means the traded coin, `info`, the warm-up
figures (pinned), the warnings, the temporary refusals of the paths that would run such a strategy (the
backtest / deploy stages D45b and D45c replace them), the new goldens and the compatibility of the
old ones. The generated runtime is driven by `platform/worker/tests/test_d45_market_bars.py`.
"""

from __future__ import annotations

import copy
import json
import re
import unittest
from typing import Any

from platform_api import supplementary
from platform_api.compiler import analyze, codegen, compile_graph, registry, timeframes
from platform_api.compiler import graph as graphlib

from .d45_graphs import (
    BTC,
    DOGE,
    ETH,
    GOLDEN,
    SOL,
    XRP,
    acceptance,
    e,
    feed_ema_cond,
    golden,
    graph,
    n,
    simple,
    tail,
    two_feeds,
)
from .test_kronos_api import Base

FEED_1M = {"instrument_id": BTC, "interval": "1-MINUTE"}
FEED_1M_1H = {"instrument_id": BTC, "interval": "1-MINUTE", "interval_2": "1-HOUR"}


def errors(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [i.to_json() for i in compile_graph(doc).issues if i.severity == "error"]


def codes(doc: dict[str, Any], severity: str = "error") -> list[str]:
    return [i.code for i in compile_graph(doc).issues if i.severity == severity]


def ok(doc: dict[str, Any]) -> Any:
    result = compile_graph(doc)
    assert result.ok, [i.to_json() for i in result.issues]
    return result


def one_feed(port: str = "bar", feed: dict[str, Any] | None = None, **main: Any) -> dict[str, Any]:
    nodes, edges = feed_ema_cond(("btc", port))
    return simple(
        feeds={"btc": feed or FEED_1M_1H}, body=(nodes, edges), main_intervals=main or None
    )


def used_feed_graph(coins: list[str]) -> dict[str, Any]:
    """
    A graph that uses one Market bars block per coin (an EMA condition each, all and-ed).
    """
    feeds = {f"f{k}": {"instrument_id": c, "interval": "1-MINUTE"} for k, c in enumerate(coins)}
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    last = None
    for k in range(len(coins)):
        nodes += [
            n(f"px{k}", "price", field="close"),
            n(f"ma{k}", "ema", period=3),
            n(f"c{k}", "greater_than"),
        ]
        edges += [
            e(f"f{k}", "bar", f"px{k}", "bar"),
            e(f"px{k}", "value", f"ma{k}", "input"),
            e(f"px{k}", "value", f"c{k}", "a"),
            e(f"ma{k}", "value", f"c{k}", "b"),
        ]
        if last is None:
            last = f"c{k}"
        else:
            nodes.append(n(f"and{k}", "and"))
            edges += [e(last, "out", f"and{k}", "a"), e(f"c{k}", "out", f"and{k}", "b")]
            last = f"and{k}"
    assert last is not None
    return simple(feeds=feeds, body=(nodes, edges), when=(last, "out"))


class TestTheBlock(unittest.TestCase):
    def test_it_is_in_the_catalog(self) -> None:
        spec = registry.NODE_SPECS["market_bars"]
        doc = spec.to_json()
        self.assertEqual(doc["label"], "Market bars (other coin)")
        self.assertEqual(doc["category"], registry.NODE_SPECS["bars"].category)
        self.assertFalse(doc["singleton"])
        self.assertEqual([p["name"] for p in doc["outputs"]], ["bar", "bar_2", "bar_3", "bar_4"])
        self.assertEqual(doc["inputs"], [])
        names = [p["name"] for p in doc["params"]]
        self.assertEqual(
            names, ["instrument_id", "interval", "interval_2", "interval_3", "interval_4"]
        )
        self.assertNotIn("trigger_interval", names)
        # the same interval lists as the Bars block, without the second-based ones
        main = registry.NODE_SPECS["bars"].param("interval_2")
        feed = spec.param("interval_2")
        assert main is not None and feed is not None
        self.assertEqual(feed.choices, ("", *registry.INTERVALS))
        self.assertTrue(set(feed.choices) < set(main.choices))
        self.assertIn("bars", [s.type for s in registry.NODE_SPECS.values() if s.singleton])

    def test_the_acceptance_graph_and_the_two_feed_graph_compile(self) -> None:
        for doc in (acceptance(), two_feeds()):
            result = compile_graph(doc)
            self.assertTrue(result.ok, [i.to_json() for i in result.issues])
            self.assertEqual(result.compiler_version, 30)
            self.assertEqual(result.info["needs_node"], ["extra_feeds"])
            self.assertEqual(result.info["instrument_id"], SOL)  # the traded coin's, as always
            self.assertEqual(
                result.info["bar_type"], f"{SOL}-{result.info['interval']}-LAST-EXTERNAL"
            )

    def test_a_fourth_used_block_is_an_error_and_three_are_fine(self) -> None:
        self.assertEqual(errors(used_feed_graph([BTC, ETH, XRP])), [])
        errs = errors(used_feed_graph([BTC, ETH, XRP, DOGE]))
        self.assertEqual([x["code"] for x in errs], ["too_many_feeds"])
        self.assertEqual(errs[0]["node_id"], "f3")
        self.assertIn("at most 3", errs[0]["message"])

    def test_an_unused_fourth_block_costs_nothing(self) -> None:
        doc = used_feed_graph([BTC, ETH, XRP])
        doc["nodes"].append(n("spare", "market_bars", instrument_id=DOGE, interval="1-MINUTE"))
        result = compile_graph(doc)
        self.assertTrue(result.ok)
        warn = [i for i in result.issues if i.code == "unused_node" and i.node_id == "spare"]
        self.assertEqual(len(warn), 1)
        self.assertEqual(len(result.info["feeds"]), 3)

    def test_the_traded_coin_cannot_be_a_feed(self) -> None:
        errs = errors(one_feed(feed={"instrument_id": SOL, "interval": "1-MINUTE"}))
        self.assertEqual([x["code"] for x in errs], ["feed_same_coin"])
        self.assertIn(SOL, errs[0]["message"])

    def test_two_feeds_cannot_read_the_same_coin(self) -> None:
        doc = used_feed_graph([BTC, ETH])
        for node in doc["nodes"]:
            if node["id"] == "f1":
                node["params"]["instrument_id"] = BTC
        errs = errors(doc)
        self.assertEqual([x["code"] for x in errs], ["feed_duplicate_coin"])
        self.assertEqual(errs[0]["node_id"], "f1")

    def test_the_product_must_match_the_traded_coin(self) -> None:
        errs = errors(
            one_feed(feed={"instrument_id": "BTCUSDT-SPOT.BYBIT", "interval": "1-MINUTE"})
        )
        self.assertEqual([x["code"] for x in errs], ["feed_product_mismatch"])
        self.assertIn("same product type", errs[0]["message"])
        self.assertIn("LINEAR", errs[0]["message"])

    def test_no_second_based_timeframes_on_a_feed(self) -> None:
        for param in ("interval", "interval_2"):
            feed = {**FEED_1M, param: "5-SECOND"}
            errs = errors(one_feed(feed=feed))
            self.assertTrue(errs, param)
            self.assertIn("not available on a Market bars block", errs[0]["message"])
            self.assertIn("1-MINUTE or longer", errs[0]["message"])

    def test_the_timeframe_rules_of_the_bars_block_apply(self) -> None:
        dup = errors(one_feed(feed={**FEED_1M, "interval_2": "1-MINUTE"}))
        self.assertEqual([x["code"] for x in dup], ["duplicate_timeframe"])
        self.assertIn("market_bars", dup[0]["message"])
        odd = errors(one_feed(feed={**FEED_1M, "interval": "3-MINUTE", "interval_2": "5-MINUTE"}))
        self.assertEqual([x["code"] for x in odd], ["timeframe_not_multiple"])
        gap = errors(one_feed("bar_3", feed=FEED_1M_1H))
        self.assertEqual(gap[0]["code"], "unconfigured_port")

    def test_still_exactly_one_bars_block(self) -> None:
        doc = one_feed()
        doc["nodes"].append(n("sol2", "bars", instrument_id=ETH, interval="1-MINUTE"))
        self.assertIn("multiple_sources", [x["code"] for x in errors(doc)])
        doc = one_feed()
        doc["nodes"] = [x for x in doc["nodes"] if x["type"] != "bars"]
        self.assertIn("no_source", [x["code"] for x in errors(doc)])
        self.assertEqual(registry.NODE_SPECS["bars"].singleton, True)

    def test_the_precise_profile_cannot_read_another_coin(self) -> None:
        nodes = [
            n("poc", "volume_profile_poc", mode="precise", rolling_bars=5, bin_ticks=10),
            n("px", "price", field="close"),
            n("go", "greater_than"),
        ]
        edges = [
            e("btc", "bar", "poc", "bar"),
            e("btc", "bar", "px", "bar"),
            e("px", "value", "go", "a"),
            e("poc", "poc", "go", "b"),
        ]
        errs = errors(simple(feeds={"btc": FEED_1M}, body=(nodes, edges)))
        self.assertEqual([x["code"] for x in errs], ["mtf_volume_profile"])
        self.assertIn("Precise", errs[0]["message"])
        self.assertIn("Rolling", errs[0]["message"])

    def test_vwap_works_on_the_base_port_and_keeps_its_refusal_on_a_built_timeframe(self) -> None:
        def vwap(port: str) -> dict[str, Any]:
            nodes = [n("vw", "vwap"), n("px", "price", field="close"), n("go", "greater_than")]
            edges = [
                e("btc", port, "vw", "bar"),
                e("btc", port, "px", "bar"),
                e("px", "value", "go", "a"),
                e("vw", "value", "go", "b"),
            ]
            return simple(feeds={"btc": FEED_1M_1H}, body=(nodes, edges))

        self.assertEqual(errors(vwap("bar")), [])
        errs = errors(vwap("bar_2"))
        self.assertEqual([x["code"] for x in errs], ["mtf_bar_object"])
        self.assertIn("shortest timeframe", errs[0]["message"])

    def test_an_unused_block_is_a_warning_and_leaves_the_module_alone(self) -> None:
        plain = simple(
            body=(
                [
                    n("px", "price", field="close"),
                    n("go", "greater_than"),
                    n("c", "constant", value=1),
                ],
                [
                    e("sol", "bar", "px", "bar"),
                    e("px", "value", "go", "a"),
                    e("c", "value", "go", "b"),
                ],
            )
        )
        with_spare = copy.deepcopy(plain)
        with_spare["nodes"].append(n("spare", "market_bars", instrument_id=BTC, interval="1-HOUR"))
        a, b = ok(plain), ok(with_spare)
        self.assertIn("unused_node", codes(with_spare, "warning"))
        self.assertEqual(b.info.get("feeds"), None)
        self.assertNotIn("needs_node", b.info)

        def strip(code: str) -> str:
            return "\n".join(
                ln
                for ln in code.split("\n")
                if "graph_sha256" not in ln and "GRAPH_SHA256" not in ln
            )

        self.assertEqual(strip(a.code or ""), strip(b.code or ""))  # costs nothing at runtime


class TestClocks(unittest.TestCase):
    def clocks(self, doc: dict[str, Any]) -> dict[str, int]:
        a = analyze(doc)
        self.assertTrue(a.ok, [i.to_json() for i in a.issues])
        return timeframes.compute_clocks(a)

    def test_the_feed_clocks_are_ten_times_the_feed_plus_the_slot(self) -> None:
        c = self.clocks(acceptance())
        self.assertEqual((c["px_bm"], c["ema_bm"], c["rsi_bm"]), (11, 11, 11))
        self.assertEqual((c["px_bh"], c["ema_bh"], c["rsi_bh"], c["btc_up_h"]), (12, 12, 12, 12))
        self.assertEqual((c["px_s"], c["ema_s"], c["cross_up"]), (1, 1, 1))  # the main clocks stay
        self.assertEqual((c["px_sh"], c["ema_sh"]), (2, 2))
        c2 = self.clocks(two_feeds())
        self.assertEqual((c2["px_b"], c2["px_e"], c2["px_e2"], c2["ema_e2"]), (11, 21, 22, 22))

    def test_a_block_fed_by_one_feed_timeframe_runs_when_that_candle_closes(self) -> None:
        c = self.clocks(one_feed("bar_2"))
        self.assertEqual({c["px"], c["ma"], c["go"]}, {12})

    def test_a_block_that_mixes_feeds_or_a_feed_and_the_traded_coin_runs_on_the_trigger(
        self,
    ) -> None:
        a = acceptance()
        c = self.clocks(a)
        for nid in ("g1", "g2", "g3", "g4", "go", "gx", "go_all", "rsi_gate", "kr_up", "poc_above"):
            self.assertIn(c[nid], (1, 12), nid)
        self.assertEqual(c["g1"], 1)  # a 1-MINUTE candle and a 1-HOUR candle of the same coin
        self.assertEqual(c["go"], 1)  # SOL's cross and BTC's trend
        self.assertEqual(c["go_all"], 1)
        self.assertEqual(c["buy"], 1)
        two = self.clocks(two_feeds())
        self.assertEqual(two["go"], 1)  # SOL x BTC
        self.assertEqual(two["go3"], 1)

    def test_feeds_are_numbered_by_node_id_and_only_used_ones_count(self) -> None:
        doc = used_feed_graph([ETH, BTC])  # f0 = ETH, f1 = BTC
        a = analyze(doc)
        self.assertEqual([(f.index, f.node_id) for f in a.feeds], [(1, "f0"), (2, "f1")])
        c = timeframes.compute_clocks(a)
        self.assertEqual((c["px0"], c["px1"]), (11, 21))
        doc["nodes"].insert(
            0, n("a_unused", "market_bars", instrument_id=DOGE, interval="1-MINUTE")
        )
        a2 = analyze(doc)  # an unused block takes no number, the others keep theirs
        self.assertEqual([(f.index, f.node_id) for f in a2.feeds], [(1, "f0"), (2, "f1")])

    def test_kronos_on_a_slow_feed_timeframe_runs_on_the_trigger_clock(self) -> None:
        nodes = [
            n("kr", "kronos_forecast", lookback=16, horizon=4, samples=1, seed=1, every_n=1),
            n("px", "price", field="close"),
            n("go", "greater_than"),
        ]
        edges = [
            e("btc", "bar_2", "kr", "bar"),
            e("btc", "bar_2", "px", "bar"),
            e("kr", "close", "go", "a"),
            e("px", "value", "go", "b"),
        ]
        a = analyze(simple(feeds={"btc": FEED_1M_1H}, body=(nodes, edges)))
        self.assertTrue(a.ok, [i.to_json() for i in a.issues])
        c = timeframes.compute_clocks(a)
        self.assertEqual(
            c["kr"], 1
        )  # slower than the 1-MINUTE trigger: looked up on the trigger clock
        self.assertEqual(c["px"], 12)
        # a feed timeframe that is NOT slower than the trigger keeps the block on its own clock
        a2 = analyze(
            simple(
                feeds={"btc": {"instrument_id": BTC, "interval": "5-MINUTE"}},
                main_intervals={"interval": "5-MINUTE"},
                body=(
                    [*nodes[:1], *nodes[1:]],
                    [e("btc", "bar", "kr", "bar"), e("btc", "bar", "px", "bar"), *edges[2:]],
                ),
            )
        )
        self.assertTrue(a2.ok, [i.to_json() for i in a2.issues])
        self.assertEqual(timeframes.compute_clocks(a2)["kr"], 11)

    def test_the_generated_module_has_one_function_per_feed_clock(self) -> None:
        code = ok(acceptance()).code or ""
        for clock in (11, 12):
            self.assertIn(f"def _process_tf{clock}(self, bar)", code)
        self.assertIn("def _feed_tf(self, clock: int, bar)", code)


class TestWhatAlwaysMeansTheTradedCoin(unittest.TestCase):
    def function(self, code: str, name: str) -> str:
        m = re.search(rf"    def {name}\(.*?(?=\n    def )", code, re.S)
        assert m, name
        return m.group(0)

    def test_a_price_block_wired_to_a_feed_port_reads_that_coins_bar(self) -> None:
        code = ok(one_feed("bar_2")).code or ""
        self.assertIn("float(bar.close)", self.function(code, "_process_tf12"))
        self.assertNotIn(
            "float(bar.close)\n        o", self.function(code, "_evaluate").split("price =")[0]
        )
        # and on the main Bars block it is the main coin's bar, in the function of that block's clock
        main = simple(
            main_intervals={"interval": "1-MINUTE", "interval_2": "1-HOUR"},
            body=feed_ema_cond(("sol", "bar_2")),
        )
        self.assertIn("float(bar.close)", self.function(ok(main).code or "", "_process_tf2"))

    def test_a_feed_bar_never_reaches_the_evaluation_or_the_traded_coin_state(self) -> None:
        code = ok(acceptance()).code or ""
        feed_fns = [self.function(code, f"_process_tf{c}") for c in (11, 12)]
        for body in feed_fns:
            for forbidden in (
                "_last_ts",
                "_last_close",
                "_bar_count",
                "_cooldown_left",
                "_entry_ts",
                "_eval_ts",
                "_enter(",
                "_start_exit",
                "_check_stops",
                "self._exit_",
            ):
                self.assertNotIn(forbidden, body)
        feed_machinery = "\n".join(
            self.function(code, name)
            for name in ("_feed_in", "_feed_live", "_feed_process", "_feed_tf", "_feeds_replay")
        )
        for forbidden in ("_last_ts", "_last_close", "_bar_count", "_cooldown_left", "_entry_ts"):
            self.assertNotIn(forbidden, feed_machinery)

    def test_a_calculus_on_feed_inputs_with_a_price_builtin_runs_on_the_trigger_with_a_warning(
        self,
    ) -> None:
        nodes = [
            n("px", "price", field="close"),
            n("calc", "calculus", expr="a - close"),
            n("c0", "constant", value=0),
            n("go", "greater_than"),
        ]
        edges = [
            e("btc", "bar", "px", "bar"),
            e("px", "value", "calc", "a"),
            e("calc", "value", "go", "a"),
            e("c0", "value", "go", "b"),
        ]
        doc = simple(feeds={"btc": FEED_1M}, body=(nodes, edges))
        result = compile_graph(doc)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        warn = [i for i in result.issues if i.code == "feed_builtin_means_traded_coin"]
        self.assertEqual([w.node_id for w in warn], ["calc"])
        self.assertIn("TRADED coin", warn[0].message)
        self.assertIn("Price field", warn[0].message)
        a = analyze(doc)
        self.assertEqual(timeframes.compute_clocks(a)["calc"], 1)
        # no warning when the built-in is used next to the traded coin's own input
        nodes2 = [n("pxs", "price", field="close"), *nodes[1:]]
        edges2 = [e("sol", "bar", "pxs", "bar"), e("pxs", "value", "calc", "a"), *edges[2:]]
        self.assertNotIn(
            "feed_builtin_means_traded_coin",
            codes(simple(feeds={"btc": FEED_1M}, body=(nodes2, edges2)), "warning"),
        )

    def test_comparing_price_scale_values_of_different_coins_warns(self) -> None:
        nodes = [
            n("ps", "price", field="close"),
            n("pb", "price", field="close"),
            n("go", "greater_than"),
        ]
        edges = [
            e("sol", "bar", "ps", "bar"),
            e("btc", "bar", "pb", "bar"),
            e("ps", "value", "go", "a"),
            e("pb", "value", "go", "b"),
        ]
        warn = [
            i
            for i in compile_graph(simple(feeds={"btc": FEED_1M}, body=(nodes, edges))).issues
            if i.code == "mixed_coin_prices"
        ]
        self.assertEqual([w.node_id for w in warn], ["go"])
        self.assertIn(BTC, warn[0].message)
        self.assertIn(SOL, warn[0].message)

    def test_an_indicator_without_a_price_scale_or_the_same_coin_does_not_warn(self) -> None:
        # RSI of BTC against a constant, and EMA against price of the SAME coin
        self.assertNotIn("mixed_coin_prices", codes(acceptance(), "warning"))
        self.assertNotIn("mixed_coin_prices", codes(two_feeds(), "warning"))

    def test_a_plain_calculus_of_one_coins_price_still_compares_as_that_coins_price(self) -> None:
        def graph_with(expr: str) -> dict[str, Any]:
            nodes = [
                n("ps", "price", field="close"),
                n("pb", "price", field="close"),
                n("calc", "calculus", expr=expr),
                n("go", "greater_than"),
            ]
            edges = [
                e("sol", "bar", "ps", "bar"),
                e("btc", "bar", "pb", "bar"),
                e("pb", "value", "calc", "a"),
                e("calc", "value", "go", "a"),
                e("ps", "value", "go", "b"),
            ]
            return simple(feeds={"btc": FEED_1M}, body=(nodes, edges))

        warned = [
            i for i in compile_graph(graph_with("a * 2")).issues if i.code == "mixed_coin_prices"
        ]
        self.assertEqual([w.node_id for w in warned], ["go"])
        # a percentage / ratio / log is another unit: comparable across coins, no warning
        for expr in ("(a - a[1]) / a[1] * 100", "log(a)"):
            self.assertNotIn("mixed_coin_prices", codes(graph_with(expr), "warning"), expr)

    def test_a_calculus_that_mixes_coins_warns(self) -> None:
        nodes = [
            n("ps", "price", field="close"),
            n("pb", "price", field="close"),
            n(
                "calc", "calculus", expr="a - b"
            ),  # D45d: was `a / b`, a ratio of two coins, which no longer warns
            n("c0", "constant", value=1),
            n("go", "greater_than"),
        ]
        edges = [
            e("sol", "bar", "ps", "bar"),
            e("btc", "bar", "pb", "bar"),
            e("ps", "value", "calc", "a"),
            e("pb", "value", "calc", "b"),
            e("calc", "value", "go", "a"),
            e("c0", "value", "go", "b"),
        ]
        self.assertIn(
            "mixed_coin_prices",
            codes(simple(feeds={"btc": FEED_1M}, body=(nodes, edges)), "warning"),
        )


class TestARatioOfTwoCoinsIsNotMixing(unittest.TestCase):
    """
    Patch D45d, N4: a quotient of two coins' prices (relative strength) is a legitimate cross-coin value.
    The scale rule: `graph.calculus_scale` (a value carries the coins of its raw price scale, or is a known
    cross-coin ratio, or has no known scale and never warns).
    """

    def build(
        self,
        expr: str,
        tail_nodes: list[dict[str, Any]],
        tail_edges: list[dict[str, Any]],
        when: tuple[str, str] = ("go", "out"),
    ) -> dict[str, Any]:
        nodes = [
            n("ps", "price", field="close"),
            n("pb", "price", field="close"),
            n("calc", "calculus", expr=expr),
            n("c0", "constant", value=1),
            n("go", "greater_than"),
            *tail_nodes,
        ]
        edges = [
            e("sol", "bar", "ps", "bar"),
            e("btc", "bar", "pb", "bar"),
            e("ps", "value", "calc", "a"),
            e("pb", "value", "calc", "b"),
            *(
                []
                if when[0] == "go"
                else [e("c0", "value", "go", "a"), e("c0", "value", "go", "b")]
            ),
            *tail_edges,
        ]
        return simple(feeds={"btc": FEED_1M}, body=(nodes, edges), when=when)

    def warned(self, doc: dict[str, Any]) -> list[str]:
        result = compile_graph(doc)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        return [str(i.node_id) for i in result.issues if i.code == "mixed_coin_prices"]

    def compare_calc_with(self, expr: str, other: str) -> list[str]:
        """
        `go` compares the Calculus `expr` (A) with `other`: "const", "ema_of_calc", "sol_close", "btc_close".
        """
        nodes: list[dict[str, Any]] = []
        edges = [e("calc", "value", "go", "a")]
        if other == "const":
            edges.append(e("c0", "value", "go", "b"))
        elif other == "ema_of_calc":
            nodes.append(n("ma", "ema", period=3))
            edges += [e("calc", "value", "ma", "input"), e("ma", "value", "go", "b")]
        elif other == "sol_close":
            edges.append(e("ps", "value", "go", "b"))
        elif other == "btc_close":
            edges.append(e("pb", "value", "go", "b"))
        return self.warned(self.build(expr, nodes, edges))

    def test_a_ratio_of_two_coins_does_not_warn_in_the_calculus_itself(self) -> None:
        for expr in (
            "a / b",
            "b / a",
            "(a / b) * 100",
            "a / b - 1",
            "(a - b) / b",
            "round(a / b, 2)",
        ):
            expected = ["calc"] if expr == "(a - b) / b" else []  # a - b joins two raw prices
            self.assertEqual(self.compare_calc_with(expr, "const"), expected, expr)

    def test_a_ratio_against_a_number_or_an_average_of_the_same_ratio_does_not_warn(self) -> None:
        for expr in ("a / b", "100 * a / b"):
            self.assertEqual(self.compare_calc_with(expr, "const"), [], expr)
            self.assertEqual(self.compare_calc_with(expr, "ema_of_calc"), [], expr)

    def test_a_ratio_against_a_raw_price_still_warns(self) -> None:
        for other in ("sol_close", "btc_close"):
            self.assertEqual(self.compare_calc_with("a / b", other), ["go"], other)
        result = compile_graph(
            self.build("a / b", [], [e("calc", "value", "go", "a"), e("ps", "value", "go", "b")])
        )
        (warn,) = [i for i in result.issues if i.code == "mixed_coin_prices"]
        self.assertIn("ratio", warn.message)

    def test_an_average_of_the_ratio_against_a_raw_price_warns_too(self) -> None:
        nodes = [n("ma", "ema", period=3)]
        edges = [
            e("calc", "value", "ma", "input"),
            e("ma", "value", "go", "a"),
            e("ps", "value", "go", "b"),
        ]
        self.assertEqual(self.warned(self.build("a / b", nodes, edges)), ["go"])

    def test_adding_a_ratio_to_a_raw_price_in_one_expression_warns(self) -> None:
        nodes = [n("calc2", "calculus", expr="a + b")]
        edges = [
            e("calc", "value", "calc2", "a"),
            e("ps", "value", "calc2", "b"),
            e("calc2", "value", "go", "a"),
            e("c0", "value", "go", "b"),
        ]
        self.assertEqual(self.warned(self.build("a / b", nodes, edges)), ["calc2"])

    def test_raw_prices_of_different_coins_still_warn_for_every_operation(self) -> None:
        for expr in ("a - b", "a + b", "min(a, b)", "max(a, b)", "a * b", "a - b / 2"):
            edges = [e("calc", "value", "go", "a"), e("c0", "value", "go", "b")]
            self.assertIn("calc", self.warned(self.build(expr, [], edges)), expr)
        # a comparison inside the expression
        nodes = [n("and1", "and")]
        edges = [e("calc", "out", "and1", "a"), e("calc", "out", "and1", "b")]
        self.assertIn("calc", self.warned(self.build("a > b", nodes, edges, when=("and1", "out"))))

    def test_comparison_and_crossing_blocks_of_raw_prices_still_warn(self) -> None:
        for kind in ("greater_than", "less_than", "crosses_above", "crosses_below"):
            nodes = [n("x", kind)]
            edges = [e("ps", "value", "x", "a"), e("pb", "value", "x", "b")]
            doc = self.build("a / b", nodes, edges, when=("x", "out"))
            self.assertEqual(self.warned(doc), ["x"], kind)

    def test_one_coins_own_percentage_and_log_are_unknown_and_never_warn(self) -> None:
        for expr in ("(a - a[1]) / a[1] * 100", "log(a)", "log(a) - log(b)", "sqrt(a)"):
            for other in ("sol_close", "const"):
                self.assertEqual(self.compare_calc_with(expr, other), [], (expr, other))

    def three_coins(self, expr: str, other: str, variable: bool = False) -> list[str]:
        """
        SOL traded, BTC and ETH read: `go` compares the Calculus `expr` (a = SOL close, b = BTC close) with the
        raw close of `other` ("btc" or "eth").
        """
        nodes = [
            n("ps", "price", field="close"),
            n("pb", "price", field="close"),
            n("pe", "price", field="close"),
            n("calc", "calculus", expr=expr),
            n("go", "greater_than"),
        ]
        if variable:
            nodes.append(n("v", "variable", name="v", kind="constant", value=2))
        edges = [
            e("sol", "bar", "ps", "bar"),
            e("btc", "bar", "pb", "bar"),
            e("eth", "bar", "pe", "bar"),
            e("ps", "value", "calc", "a"),
            e("pb", "value", "calc", "b"),
            e("calc", "value", "go", "a"),
            e("pb" if other == "btc" else "pe", "value", "go", "b"),
        ]
        doc = simple(
            feeds={"btc": FEED_1M, "eth": {"instrument_id": ETH, "interval": "1-MINUTE"}},
            body=(nodes, edges),
        )
        return self.warned(doc)

    def test_a_ratio_times_its_divisor_is_a_price_again_and_warns_against_another_coin(
        self,
    ) -> None:
        # (SOL / BTC) * BTC is SOL's scale: against ETH's raw close it is a mix of two coins
        self.assertNotEqual(self.three_coins("(a / b) * b", "eth"), [])
        # a price over a literal keeps its scale: SOL / 2 against BTC's raw close is a mix
        self.assertEqual(self.three_coins("a / 2", "btc"), ["go"])
        self.assertEqual(self.three_coins("a / -2", "btc"), ["go"])
        # a price over a variable (unknown scale) has none: no warning
        self.assertEqual(self.three_coins("a / $v", "btc", variable=True), [])
        # a plain ratio against a raw price still warns, against a number it does not (unchanged)
        self.assertEqual(self.three_coins("a / b", "btc"), ["go"])

    def test_the_scale_rule_directly(self) -> None:
        from platform_api.compiler import expr as exprlib

        sol, btc, none = frozenset({"SOL"}), frozenset({"BTC"}), frozenset()

        def scale_of(text: str) -> Any:
            mixes: list[Any] = []
            tree = exprlib.parse(text).tree

            def symbol(kind: str, name: str) -> Any:
                if kind == "input":
                    return (sol, False) if name == "a" else (btc, False)
                return (none, False)

            return graphlib.calculus_scale(tree, symbol, mixes), mixes

        self.assertEqual(scale_of("a / b"), ((none, True), []))
        self.assertEqual(scale_of("a / 2"), ((sol, False), []))
        self.assertEqual(scale_of("a / -2"), ((sol, False), []))
        self.assertEqual(scale_of("a / $v"), ((none, False), []))
        self.assertEqual(scale_of("(a / b) * b"), ((btc, False), []))
        self.assertEqual(scale_of("2 / a"), ((none, False), []))
        self.assertEqual(scale_of("a / a[1]"), ((none, False), []))
        self.assertEqual(scale_of("a / b * 100"), ((none, True), []))
        self.assertEqual(scale_of("a / b + 1"), ((none, True), []))
        self.assertEqual(scale_of("a - 1"), ((sol, False), []))
        self.assertEqual(scale_of("a + b")[0][0], sol | btc)
        self.assertEqual(scale_of("a + b")[1], [("coins", sol | btc)])
        self.assertEqual(scale_of("a / b + a")[1], [("ratio", sol)])
        self.assertEqual(scale_of("a / b + $x"), ((none, True), []))

    # ---- Patch D47: an expression of literals only is a number, whatever its form
    def test_a_divisor_that_is_a_constant_expression_is_a_number_too(self) -> None:
        for expr in (
            "a / (1 + 1)",
            "a / (3 - 1)",
            "a / (2 * 1)",
            "a / (4 / 2)",
            "a / -(1 + 1)",
            "a / abs(-2)",
            "a / max(1, 2)",
            "(a / (1 + 1)) * 3",
            "a / ((1 + 1) * (2 - 1))",
        ):
            self.assertEqual(
                self.three_coins(expr, "btc"), ["go"], expr
            )  # SOL's scale against BTC's price
            self.assertEqual(self.three_coins(expr, "eth"), ["go"], expr)

    def test_a_constant_expression_as_multiplier_keeps_the_scale_too(self) -> None:
        for expr in ("a * (1 + 1)", "(1 + 1) * a", "a * (3 - 1) / 2"):
            self.assertEqual(self.three_coins(expr, "btc"), ["go"], expr)

    def test_a_constant_divisor_does_not_warn_against_the_same_coin_or_a_number(self) -> None:
        for expr in ("a / (1 + 1)", "a / (3 - 1)", "a * (1 + 1)"):
            self.assertEqual(self.compare_calc_with(expr, "sol_close"), [], expr)  # SOL against SOL
            self.assertEqual(self.compare_calc_with(expr, "const"), [], expr)

    def test_a_divisor_that_is_not_a_constant_still_has_no_scale_and_a_ratio_is_still_a_ratio(
        self,
    ) -> None:
        # a variable or a price in the divisor: unknown scale (no warning), or a ratio (a ratio against a price warns)
        self.assertEqual(self.three_coins("a / (1 + $v)", "btc", variable=True), [])
        self.assertEqual(self.three_coins("a / ($v + 1)", "btc", variable=True), [])
        self.assertEqual(
            self.three_coins("a / (b + 1)", "eth"), ["go"]
        )  # a ratio against a raw price
        self.assertEqual(
            self.compare_calc_with("a / (b + 1)", "const"), []
        )  # a ratio against a number
        self.assertEqual(self.compare_calc_with("a / b", "const"), [])
        self.assertEqual(self.compare_calc_with("a / (1 + 1)", "btc_close"), ["go"])

    def test_the_scale_rule_for_constant_expressions_directly(self) -> None:
        from platform_api.compiler import expr as exprlib

        sol, btc, none = frozenset({"SOL"}), frozenset({"BTC"}), frozenset()

        def scale_of(text: str) -> Any:
            mixes: list[Any] = []
            tree = exprlib.parse(text).tree

            def symbol(kind: str, name: str) -> Any:
                if kind == "input":
                    return (sol, False) if name == "a" else (btc, False)
                return (none, False)

            return graphlib.calculus_scale(tree, symbol, mixes), mixes

        for text in ("a / (1 + 1)", "a / (3 - 1)", "a / -(1 + 1)", "a / abs(-2)", "a * (1 + 1)"):
            self.assertEqual(scale_of(text), ((sol, False), []), text)
        for text in ("a / $v", "a / (1 + $v)", "a / (1 + a)", "2 / a"):
            self.assertEqual(scale_of(text)[0][0], none, text)
        self.assertEqual(scale_of("a / b"), ((none, True), []))
        self.assertEqual(scale_of("a / (1 + 1) + b")[1], [("coins", sol | btc)])


class TestBlocksOnFeedPorts(unittest.TestCase):
    def test_kronos_rows_carry_the_feed_series(self) -> None:
        info = ok(acceptance()).info
        (row,) = info["kronos"]
        self.assertEqual(row["instrument_id"], BTC)
        self.assertEqual(row["bar_type"], f"{BTC}-1-HOUR-LAST-EXTERNAL")
        self.assertEqual((row["slot"], row["feed"], row["interval"]), (12, 1, "1-HOUR"))
        self.assertEqual(row["bar_ns"], 3_600_000_000_000)
        self.assertEqual(row["trigger_ns"], 60_000_000_000)
        self.assertFalse(row["base"])
        self.assertTrue(row["late"])  # 1 hour is slower than the 1-MINUTE trigger
        code = ok(acceptance()).code or ""
        self.assertIn("KRONOS_TF = {", code)
        self.assertRegex(
            code, rf"KRONOS_SRC = \{{\d+: \('{BTC}', '{BTC}-1-HOUR-LAST-EXTERNAL'\)\}}"
        )
        self.assertIn('"sources": dict(KRONOS_SRC)', code)
        self.assertIn("self._kr_push(", code)

    def test_the_rolling_profile_uses_the_other_coins_tick_and_its_own_candle(self) -> None:
        code = ok(acceptance()).code or ""
        self.assertIn("_vp_inst1 = self.cache.instrument(self._fd_ids[1])", code)
        self.assertRegex(code, r"set_instrument\(float\(_vp_inst1\.price_increment\)")
        self.assertIn("3600000000000)", code)  # the 1-hour candle length of the profile
        self.assertNotIn("def vol_plan", code)  # a feed profile is never pre-warmed from klines

    def test_indicators_conditions_and_math_work_on_feed_ports(self) -> None:
        nodes = [
            n("px", "price", field="close"),
            n("sm", "sma", period=5),
            n("rs", "rsi", period=5),
            n("c50", "constant", value=50),
            n("calc", "calculus", expr="a - b"),
            n("c0", "constant", value=0),
            n("up", "greater_than"),
            n("go", "and"),
            n("hi", "greater_than"),
        ]
        edges = [
            e("btc", "bar_2", "px", "bar"),
            e("px", "value", "sm", "input"),
            e("px", "value", "rs", "input"),
            e("px", "value", "calc", "a"),
            e("sm", "value", "calc", "b"),
            e("calc", "value", "up", "a"),
            e("c0", "value", "up", "b"),
            e("rs", "value", "hi", "a"),
            e("c50", "value", "hi", "b"),
            e("up", "out", "go", "a"),
            e("hi", "out", "go", "b"),
        ]
        result = ok(simple(feeds={"btc": FEED_1M_1H}, body=(nodes, edges)))
        done = re.findall(r"# node (\w+):", result.code or "")
        for kind in ("sma", "rsi", "calculus", "greater_than", "and"):
            self.assertIn(kind, done)

    def test_a_price_block_on_a_feed_port_with_a_different_input_still_orders_one_block_per_clock(
        self,
    ) -> None:
        # two ports of the same feed: each block lives in the function of ITS clock
        nodes = [
            n("p1", "price", field="close"),
            n("p2", "price", field="close"),
            n("go", "greater_than"),
        ]
        edges = [
            e("btc", "bar", "p1", "bar"),
            e("btc", "bar_2", "p2", "bar"),
            e("p1", "value", "go", "a"),
            e("p2", "value", "go", "b"),
        ]
        c = timeframes.compute_clocks(
            analyze(simple(feeds={"btc": FEED_1M_1H}, body=(nodes, edges)))
        )
        self.assertEqual((c["p1"], c["p2"], c["go"]), (11, 12, 1))


class TestInfoAndFigures(unittest.TestCase):
    def test_info_feeds_of_the_acceptance_graph(self) -> None:
        info = ok(acceptance()).info
        (feed,) = info["feeds"]
        self.assertEqual(feed["node_id"], "btc")
        self.assertEqual(feed["instrument_id"], BTC)
        self.assertEqual(feed["base_interval"], "1-MINUTE")
        self.assertEqual(feed["bar_type"], f"{BTC}-1-MINUTE-LAST-EXTERNAL")
        self.assertEqual(
            [
                (t["slot"], t["clock"], t["port"], t["interval"], t["bars_per_bar"])
                for t in feed["timeframes"]
            ],
            [(1, 11, "bar", "1-MINUTE", 1), (2, 12, "bar_2", "1-HOUR", 60)],
        )
        self.assertEqual(info["needs_node"], ["extra_feeds"])
        self.assertEqual(
            [(t["slot"], t["interval"]) for t in info["timeframes"]],
            [(1, "1-MINUTE"), (2, "1-HOUR")],
        )

    def test_the_warm_up_figures_of_the_acceptance_graph_are_pinned(self) -> None:
        """
        The slowest chain is the Kronos window: 16 one-hour candles = 960 one-minute bars (the first candle
        takes 60), plus the partial hour a history that starts inside one loses (the longest ratio - 1 = 59):
        1,019 traded-coin bars. One time span for every history: 1,019 minutes; the BTC feed covers it in ITS
        bars (1,019) plus the partial-candle margin of its slowest used timeframe (60): 1,079.
        """
        info = ok(acceptance()).info
        self.assertEqual(info["warmup_bars"], 1019)
        feed = info["feeds"][0]
        self.assertEqual(feed["span_ns"], 1019 * 60 * 1_000_000_000)
        self.assertEqual(feed["history_bars"], 1019 + 60)
        self.assertEqual(
            info["native_warmup"]["slots"], []
        )  # no native seeding with supplementary coins

    def test_the_figures_of_the_two_feed_graph_are_pinned(self) -> None:
        info = ok(two_feeds()).info
        # SMA 10 on 5-minute candles = 10 bars; the ETH 1-hour EMA 5 = 5 x 12 five-minute bars + ratio
        self.assertEqual(info["warmup_bars"], 60)
        by = {f["node_id"]: f for f in info["feeds"]}
        self.assertEqual(by["btc"]["history_bars"], 60 + 1)
        # ETH: 15-minute base, 1-hour timeframe (ratio 4): 60 five-minute bars = 20 fifteen-minute bars + 4
        self.assertEqual(by["eth"]["history_bars"], 20 + 4)
        self.assertEqual([f["index"] for f in info["feeds"]], [1, 2])

    def test_a_feed_that_needs_too_much_history_is_an_error_and_a_long_one_a_warning(self) -> None:
        def deep(period: int) -> dict[str, Any]:
            nodes, edges = feed_ema_cond(("btc", "bar_2"), period)
            return simple(feeds={"btc": FEED_1M_1H}, body=(nodes, edges))

        long_run = deep(200)  # 200 hours = 12,000 minutes: slow to start, accepted
        self.assertIn("mtf_warmup_long", codes(long_run, "warning"))
        self.assertTrue(compile_graph(long_run).ok)
        too_much = deep(500)  # 500 hours = 30,000 minutes + ... still below 100,000
        self.assertTrue(compile_graph(too_much).ok)
        daily = simple(
            feeds={"btc": {"instrument_id": BTC, "interval": "1-MINUTE", "interval_2": "1-DAY"}},
            body=feed_ema_cond(("btc", "bar_2"), 100),
        )
        errs = errors(daily)  # 100 days of one-minute bars
        self.assertTrue(errs)
        self.assertEqual(errs[0]["code"], "mtf_warmup_too_long")

    def test_a_graph_without_a_feed_has_no_feed_keys(self) -> None:
        info = ok(golden("ema_cross")).info
        for key in ("feeds",):
            self.assertNotIn(key, info)
        self.assertNotIn("needs_node", info)
        code = ok(golden("kronos_tf")).code or ""
        for text in ("FEEDS", "_fd_", "_feed_in", "_feed_process", "feeds_plan", "KRONOS_SRC"):
            self.assertNotIn(text, code)


class TestSecondCandlesOnTheMainCoin(unittest.TestCase):
    """
    A traded coin on second candles has no history request (no `on_historical_bars`), so the feeds' history
    must not wait for it; the same-instant wait is a quarter of its short bar.
    """

    def doc(self, interval: str) -> dict[str, Any]:
        nodes, edges = feed_ema_cond(("btc", "bar"))
        return simple(
            feeds={"btc": FEED_1M}, body=(nodes, edges), main_intervals={"interval": interval}
        )

    def test_the_history_deadline_and_the_flatten_guard_are_in_the_module(self) -> None:
        minute = ok(self.doc("1-MINUTE")).code or ""
        seconds = ok(self.doc("5-SECOND")).code or ""
        self.assertIn("FEED_HISTORY_WAIT_NS = 180000000000", minute)  # max(60 s, 3 x 1 minute)
        self.assertIn("FEED_HISTORY_WAIT_NS = 60000000000", seconds)  # max(60 s, 3 x 5 s)
        code = ok(acceptance()).code or ""
        at = code.index("_vp_inst1 = self.cache.instrument")
        self.assertIn(
            "if not self._fd_skip:", code[at - 80 : at]
        )  # a flatten-only start never asks for it
        self.assertIn("if self._fd_refused:", code)
        self.assertIn("def _on_history_deadline", code)
        self.assertNotIn("_fd_refused", ok(golden("kronos_tf")).code or "")

    def test_the_module_says_whether_the_main_history_is_requested(self) -> None:
        minute = ok(self.doc("1-MINUTE")).code or ""
        seconds = ok(self.doc("5-SECOND")).code or ""
        self.assertIn("FEED_MAIN_HISTORY = True", minute)
        self.assertIn("FEED_MAIN_HISTORY = False", seconds)
        self.assertIn("FEED_SYNC_WAIT_NS = 2000000000", minute)
        self.assertIn("FEED_SYNC_WAIT_NS = 1250000000", seconds)  # 5 s / 4


class TestOldModulesAreUnchanged(unittest.TestCase):
    def test_every_old_golden_is_what_the_compiler_makes_and_has_no_feed_text(self) -> None:
        count = 0
        for path in sorted(GOLDEN.glob("*.graph.json")):
            name = path.name[: -len(".graph.json")]
            if name.startswith("feeds_"):
                continue
            result = compile_graph(json.loads(path.read_text()))
            self.assertTrue(result.ok, name)
            self.assertEqual(result.code, (GOLDEN / f"{name}.py").read_text(), name)
            for text in ("FEEDS", "_fd_", "feeds_plan", "_main_in", "market_bars"):
                self.assertNotIn(text, result.code or "", name)
            count += 1
        self.assertGreaterEqual(count, 98)

    def test_the_new_goldens_are_what_the_compiler_makes(self) -> None:
        for name in ("feeds_acceptance", "feeds_two", "feeds_probe", "feeds_volume"):
            result = ok(golden(name))
            self.assertEqual(result.code, (GOLDEN / f"{name}.py").read_text(), name)
            self.assertIn("compiler v30", result.code or "")
            self.assertIn("COMPILER_VERSION = 30", result.code or "")

    def test_the_module_of_a_graph_with_feeds_passes_the_import_guard(self) -> None:
        from platform_api.compiler import safety

        for name in ("feeds_acceptance", "feeds_two", "feeds_probe", "feeds_volume"):
            self.assertEqual(safety.check_source(ok(golden(name)).code or ""), [])


class TestTemporaryRefusals(Base):
    """
    Stage D45a refused every path that would run a strategy with another coin's bars with one code; D45b
    replaced the backtest side (these tests now pin that the temporary refusal is gone); the deploy check
    stays refused until D45c. Saving, compiling, exporting and importing keep working.
    """

    def feed_strategy(self) -> str:
        doc = one_feed("bar", feed={"instrument_id": ETH, "interval": "1-MINUTE"})
        for node in doc["nodes"]:
            if node["type"] == "bars":
                node["params"]["instrument_id"] = BTC
        r = self.c.post(
            "/api/strategies", json={"name": "feeds", "graph": doc}, headers=self.env.mh
        )
        self.assertIn(r.status_code, (200, 201), r.text)
        self.before = self.rows()
        return r.json()["id"]

    def rows(self) -> dict[str, int]:
        """
        How many backtest jobs and deployments exist (a refusal must create none).
        """
        out: dict[str, int] = {}
        for path in ("/api/backtests", "/api/deployments"):
            doc = self.c.get(path).json()
            lists = (
                [doc] if isinstance(doc, list) else [v for v in doc.values() if isinstance(v, list)]
            )
            out[path] = sum(len(x) for x in lists)
        return out

    def assert_refused(self, r: Any) -> None:
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(self.rows(), self.before, "a refusal creates nothing")
        body = r.json()
        body = body.get("detail", body)
        self.assertEqual(body["error"], supplementary.CODE)
        self.assertEqual(body["error"], "feeds_not_supported_yet")
        self.assertIn("supplementary coins are not available in this build yet", body["message"])

    def test_save_compile_export_and_import_work(self) -> None:
        sid = self.feed_strategy()
        v = self.c.get(f"/api/strategies/{sid}").json()
        self.assertTrue(v["versions"][0]["compile_ok"] if "versions" in v else True)
        r = self.c.post(f"/api/strategies/{sid}/compile", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(r.json()["info"]["needs_node"], ["extra_feeds"])
        exported = self.c.get(f"/api/strategies/{sid}/versions/1/export")
        self.assertEqual(exported.status_code, 200, exported.text)

    def test_backtest_create_is_no_longer_the_temporary_refusal(self) -> None:
        # D45b: the refusal is the real one: the other coin's data is not in this catalog
        sid = self.feed_strategy()
        r = self.submit(sid)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(self.rows(), self.before, "a refusal creates nothing")
        body = r.json()
        self.assertEqual(body["error"], "feed_data_missing")
        self.assertIn("ETHUSDT", body["message"])

    def test_the_pre_flight_is_no_longer_the_temporary_refusal(self) -> None:
        sid = self.feed_strategy()
        r = self.preflight(sid)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["other_coins"]["data_ok"])
        self.assertIn("feed_data_missing", [w["code"] for w in r.json()["warnings"]])

    def test_the_coverage_check_covers_the_other_coin(self) -> None:
        sid = self.feed_strategy()
        r = self.c.post(
            "/api/coverage/check",
            json={
                "strategy_id": sid,
                "purpose": "backtest",
                "start": "2025-10-09T08:00:00Z",
                "end": "2025-10-09T12:00:00Z",
            },
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        feed = next(s for s in r.json()["series"] if s["role"] == "feed")
        self.assertEqual(feed["instrument_id"], ETH)

    def test_the_deploy_check_is_no_longer_the_temporary_refusal(self) -> None:
        # D45c: the D45a refusal is gone: the node's capability and the registry decide (this test
        # environment's registry is empty, so the other coin is the next refusal; the acceptance and every
        # other refusal are pinned in `test_d45c_deploy.py`)
        sid = self.feed_strategy()
        body = {
            "strategy_id": sid,
            "environment": "demo",
            "dry_run": True,
            "validate_only": True,
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
        }
        self.env.set_mode("demo")
        self.env.publish_node_status(capabilities=["timeframe_blocks", "extra_feeds"])
        r = self.c.post("/api/deployments", json=body, headers=self.env.mh)
        err = r.json().get("detail", r.json())
        self.assertNotEqual(err["error"], supplementary.CODE)
        self.assertEqual((r.status_code, err["error"]), (422, "feed_instrument_unavailable"))
        self.assertEqual(self.rows(), self.before, "a refusal creates nothing")
        self.env.publish_node_status()  # a node without the capability: the restart message
        r = self.c.post("/api/deployments", json=body, headers=self.env.mh)
        self.assertEqual(r.status_code, 422, r.text)  # the registry is checked first

    def test_a_strategy_without_feeds_is_not_refused(self) -> None:
        r = self.preflight(self.ema)
        self.assertEqual(r.status_code, 200, r.text)

    def test_the_helpers(self) -> None:
        self.assertFalse(supplementary.uses_feeds({}))
        self.assertFalse(supplementary.uses_feeds(None))
        self.assertTrue(supplementary.uses_feeds({"feeds": [{"index": 1}]}))


class TestCatalogEndpoint(Base):
    def test_the_palette_endpoint_lists_the_block(self) -> None:
        r = self.c.get("/api/nodes")
        self.assertEqual(r.status_code, 200, r.text)
        doc = r.json()
        nodes = doc["nodes"] if isinstance(doc, dict) and "nodes" in doc else doc
        by = {x["id"]: x for x in nodes}
        self.assertIn("market_bars", by)
        self.assertEqual(by["market_bars"]["label"], "Market bars (other coin)")
        self.assertIn("bars", by)

    def test_the_limits_the_web_shows_come_from_the_api(self) -> None:
        """
        Patch D45d, N7: one authority for the block limit and the live history limit. They ride on the route's
        answer, never in `catalog_json()` (the web's e2e fixture).
        """
        doc = self.c.get("/api/nodes").json()
        self.assertEqual(
            doc["limits"],
            {
                "max_market_bars": timeframes.MAX_FEEDS,
                "live_feed_history_limit": supplementary.MAX_FEED_HISTORY_BARS,
            },
        )
        self.assertEqual(
            (doc["limits"]["max_market_bars"], doc["limits"]["live_feed_history_limit"]), (3, 10000)
        )
        rest = {k: v for k, v in doc.items() if k != "limits"}
        self.assertEqual(rest, json.loads(json.dumps(registry.catalog_json())))
        self.assertNotIn("limits", registry.catalog_json())


class TestTailHelperIsSane(unittest.TestCase):
    def test_tail(self) -> None:
        nodes, edges = tail(("x", "out"))
        self.assertEqual([x["id"] for x in nodes], ["size", "buy"])
        self.assertEqual(len(edges), 2)
        self.assertEqual(graph(nodes, edges)["schema_version"], 1)
        self.assertEqual(codegen.COMPILER_VERSION, 30)
        self.assertTrue(graphlib.MTF_WARMUP_ERROR_BARS > graphlib.MTF_WARMUP_WARN_BARS)


if __name__ == "__main__":
    unittest.main()
