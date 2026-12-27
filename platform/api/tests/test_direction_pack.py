"""
Patch 2.6 "Direction blocks": Direction / Filter / Enter (branch port) and Bias (bias port).

Registry and port types, the exact compile mapping, Bias at run time (through the REAL generated
module), the validator messages, the multi-timeframe clocks. The
equivalence goldens (a branch strategy against the classic AND -> Market buy / sell strategy,
trade by trade) run in the backtester image: `platform/worker/tests/test_direction_pack.py`.
"""

from __future__ import annotations

import json
import os
import re
import unittest
from pathlib import Path
from typing import Any

from platform_api.compiler import codegen, compile_graph, direction_pack, registry
from platform_api.compiler.registry import NODE_SPECS
from platform_api.tests.test_conditions_pack import run

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))


def n(node_id: str, node_type: str, **params: Any) -> dict:
    return {"id": node_id, "type": node_type, "params": params}


def e(src: str, sp: str, dst: str, dp: str) -> dict:
    return {"source": src, "source_port": sp, "target": dst, "target_port": dp}


def load(name: str) -> dict:
    return json.loads((GOLDEN / f"{name}.graph.json").read_text())


def codes(raw: dict, severity: str = "error") -> list[str]:
    return [i.code for i in compile_graph(raw).issues if i.severity == severity]


def messages(raw: dict) -> list[str]:
    return [i.message for i in compile_graph(raw).issues if i.severity == "error"]


def minimal(extra_nodes: list[dict], extra_edges: list[dict]) -> dict:
    """
    A valid shell (bars, price, EMA cross, size) plus the given blocks.
    """
    g = load("cls_nobias")
    g["nodes"] = [x for x in g["nodes"] if x["id"] not in ("buy", "sell")] + extra_nodes
    g["edges"] = [x for x in g["edges"] if x["target"] not in ("buy", "sell")] + extra_edges
    return g


def long_branch() -> tuple[list[dict], list[dict]]:
    return (
        [n("d", "direction", side="long"), n("f", "filter"), n("en", "enter")],
        [
            e("d", "branch", "f", "branch"),
            e("up", "out", "f", "when"),
            e("f", "out", "en", "branch"),
            e("size", "size", "en", "size"),
        ],
    )


class TestRegistry(unittest.TestCase):
    def test_the_two_new_port_types(self) -> None:
        cat = registry.catalog_json()
        self.assertEqual(cat["port_types"], ["bar", "series", "bool", "size", "branch", "bias"])
        self.assertIn("direction", cat["categories"])
        by_id = {x["id"]: x for x in cat["nodes"]}
        port = lambda node, side, name: next(p for p in by_id[node][side] if p["name"] == name)  # noqa: E731
        self.assertEqual(port("direction", "outputs", "branch")["type"], "branch")
        self.assertEqual(port("direction", "inputs", "bias")["type"], "bias")
        self.assertFalse(port("direction", "inputs", "bias")["required"])
        self.assertEqual(port("filter", "inputs", "branch")["type"], "branch")
        self.assertEqual(port("filter", "inputs", "when")["type"], "bool")
        self.assertEqual(port("filter", "outputs", "out")["type"], "branch")
        self.assertEqual(port("enter", "inputs", "branch")["type"], "branch")
        self.assertEqual(port("enter", "inputs", "size")["type"], "size")
        self.assertEqual(by_id["enter"]["outputs"], [])
        self.assertEqual(port("bias", "outputs", "out")["type"], "bias")
        self.assertTrue(port("bias", "inputs", "long")["required"])
        self.assertFalse(port("bias", "inputs", "short")["required"])
        json.dumps(cat)

    def test_categories_and_defaults(self) -> None:
        self.assertEqual(NODE_SPECS["enter"].category, "action")
        self.assertIn("enter", registry.ACTION_TYPES)
        for t in ("direction", "filter", "bias"):
            self.assertEqual(NODE_SPECS[t].category, "direction")
        side = NODE_SPECS["direction"].param("side")
        assert side is not None
        self.assertEqual((side.default, side.choices), ("long", ("long", "short")))
        enter = NODE_SPECS["enter"]
        self.assertEqual(
            [(p.name, p.default) for p in enter.params],
            [("close_opposite", True), ("allow_add", False)],
        )

    def test_market_buy_and_sell_take_an_optional_bias(self) -> None:
        for t in ("market_buy", "market_sell"):
            spec = NODE_SPECS[t]
            self.assertEqual([p.name for p in spec.inputs], ["when", "size", "bias"])
            bias = spec.input("bias")
            assert bias is not None
            self.assertEqual((bias.type, bias.required), ("bias", False))
        self.assertEqual([p.name for p in NODE_SPECS["close_position"].inputs], ["when"])

    def test_existing_blocks_keep_their_ports(self) -> None:
        for t, spec in NODE_SPECS.items():
            if t in direction_pack.TYPES or t in ("market_buy", "market_sell"):
                continue
            for p in (*spec.inputs, *spec.outputs):
                self.assertNotIn(p.type, ("branch", "bias"), (t, p.name))

    def test_version(self) -> None:
        self.assertEqual(codegen.COMPILER_VERSION, 30)


class TestCompileMapping(unittest.TestCase):
    def action_lines(self, name: str) -> list[str]:
        code = compile_graph(load(name)).code
        assert code
        return re.findall(r"^        if [^\n]*:\n            self\._enter\([^\n]*\)$", code, re.M)

    def test_each_branch_is_all_filters_true_then_enter(self) -> None:
        lines = self.action_lines("dir_both")
        self.assertEqual(len(lines), 2)
        long_line, short_line = lines  # en_long < en_short
        self.assertRegex(
            long_line,
            r"if o\d+_out is True and o\d+_out is True and o\d+_out is True:\n"
            r"            self\._enter\(OrderSide\.BUY, ",
        )
        self.assertRegex(
            short_line,
            r"if o\d+_out is True and o\d+_out is True:\n            self\._enter\(OrderSide\.SELL, ",
        )
        self.assertEqual(long_line.count(" and "), 2)  # three Filters
        self.assertEqual(short_line.count(" and "), 1)  # two Filters

    def test_enter_passes_its_parameters_like_market_buy(self) -> None:
        g = load("dir_long")
        next(x for x in g["nodes"] if x["id"] == "enter_long")["params"] = {
            "close_opposite": False,
            "allow_add": True,
        }
        code = compile_graph(g).code
        assert code
        self.assertIn("self._enter(OrderSide.BUY, ", code)
        self.assertRegex(code, r"self\._enter\(OrderSide\.BUY, [^\n]*, False, True, price\)")
        classic = compile_graph(load("cls_long")).code
        assert classic
        self.assertRegex(classic, r"self\._enter\(OrderSide\.BUY, [^\n]*, True, False, price\)")

    def test_bias_conditions_and_the_bias_statement(self) -> None:
        code = compile_graph(load("dir_bias")).code
        assert code
        self.assertRegex(code, r"o\d+_out = \(o\d+_out is True, o\d+_out is False\)")
        self.assertRegex(code, r"if o\d+_out is True and o(\d+)_out\[0\]:")
        self.assertRegex(code, r"if o\d+_out is True and o(\d+)_out\[1\]:")
        market = compile_graph(load("dir_mktbias")).code
        assert market
        self.assertRegex(
            market,
            r"if o\d+_out is True and o\d+_out\[0\]:\n            self\._enter\(OrderSide\.BUY",
        )
        self.assertRegex(
            market,
            r"if o\d+_out is True and o\d+_out\[1\]:\n            self\._enter\(OrderSide\.SELL",
        )

    def test_a_bias_with_a_short_input_uses_it(self) -> None:
        g = load("dir_bias")
        g["nodes"].append(n("weak", "less_than"))
        g["nodes"].append(n("lvl", "constant", value=10))
        g["edges"] += [
            e("px", "value", "weak", "a"),
            e("lvl", "value", "weak", "b"),
            e("weak", "out", "bias", "short"),
        ]
        code = compile_graph(g).code
        assert code
        self.assertRegex(code, r"o\d+_out = \(o\d+_out is True, o\d+_out is True\)")

    def test_classic_graphs_do_not_change(self) -> None:
        for name in ("ema_cross", "kitchen_sink", "mtf_trend_filter", "cls_both"):
            code = compile_graph(load(name)).code
            assert code
            enter_if = re.compile(r"^        if (.*):$\n            self\._enter\(", re.M)
            tests = enter_if.findall(code)
            self.assertTrue(tests, name)
            for test in tests:  # exactly `<when> is True`, nothing about a bias or a branch
                self.assertRegex(test, r"^o\d+_out is True$")
            self.assertIn("compiler v30", code)

    def test_places_orders_for_a_branch_strategy(self) -> None:
        result = compile_graph(load("dir_long"))
        self.assertTrue(result.info["places_orders"])
        self.assertEqual(result.info["order_action_nodes"], ["enter_long", "exit"])
        self.assertIn("PLACES_ORDERS = True", result.code or "")

    def test_deterministic(self) -> None:
        a, b = compile_graph(load("dir_bias")), compile_graph(load("dir_bias"))
        self.assertEqual((a.code, a.graph_sha256), (b.code, b.graph_sha256))

    def test_one_direction_can_feed_two_enters(self) -> None:
        nodes, edges = long_branch()
        nodes += [n("en2", "enter")]
        edges += [e("f", "out", "en2", "branch"), e("size", "size", "en2", "size")]
        result = compile_graph(minimal(nodes, edges))
        self.assertTrue(result.ok, result.issues)
        self.assertEqual((result.code or "").count("self._enter(OrderSide.BUY"), 2)

    def test_an_enter_straight_after_the_direction_always_fires(self) -> None:
        nodes = [n("d", "direction", side="short"), n("en", "enter")]
        edges = [e("d", "branch", "en", "branch"), e("size", "size", "en", "size")]
        result = compile_graph(minimal(nodes, edges))
        self.assertTrue(result.ok, result.issues)
        self.assertRegex(result.code or "", r"if True:\n            self\._enter\(OrderSide\.SELL")


class TestBiasAtRunTime(unittest.TestCase):
    """
    The real generated module: the Bias block's `(long_allowed, short_allowed)` pair per bar.
    """

    def pairs(self, closes: list[float], period: int = 3, short: bool = False) -> list:
        nodes = [
            n("e", "ema", period=period),
            n("t", "greater_than"),
            n("b", "bias"),
            n("w", "less_than"),
            n("k", "constant", value=20),
            n("d", "direction", side="long"),
            n("f", "filter"),
            n("one", "constant", value=1),
            n("always", "greater_than"),
            n("en", "enter"),
            n("sz", "position_size", mode="fixed_qty", qty=0.01),
        ]
        edges = [
            e("px", "value", "e", "input"),
            e("px", "value", "t", "a"),
            e("e", "value", "t", "b"),
            e("t", "out", "b", "long"),
            e("b", "out", "d", "bias"),
            e("d", "branch", "f", "branch"),
            e("px", "value", "always", "a"),
            e("one", "value", "always", "b"),
            e("always", "out", "f", "when"),
            e("f", "out", "en", "branch"),
            e("sz", "size", "en", "size"),
        ]
        if short:
            edges += [
                e("px", "value", "w", "a"),
                e("k", "value", "w", "b"),
                e("w", "out", "b", "short"),
            ]
        else:
            nodes = [x for x in nodes if x["id"] not in ("w", "k")]
        return run(nodes, edges, closes).out("b", "out")

    @staticmethod
    def ema_above(closes: list[float], period: int) -> list[bool | None]:
        """
        Oracle: close > EMA(period) with the Nautilus EMA (seeded with the first price, alpha =
        2 / (period + 1), a value once `period` prices were seen); None while it has no value.
        """
        alpha, value, out = 2.0 / (period + 1), 0.0, []
        for k, c in enumerate(closes):
            value = c if k == 0 else value + alpha * (c - value)
            out.append(c > value if k + 1 >= period else None)
        return out

    def test_long_only_above_and_short_only_below(self) -> None:
        closes = [10.0, 20.0, 30.0, 40.0, 5.0, 1.0, 90.0, 90.0]
        got = self.pairs(closes)
        want = [
            (False, False) if a is None else (a is True, a is False)
            for a in self.ema_above(closes, 3)
        ]
        self.assertEqual(got, want)
        self.assertEqual(got[:2], [(False, False)] * 2)  # the EMA has no value yet
        self.assertIn((True, False), got)
        self.assertIn((False, True), got)

    def test_no_value_allows_neither_direction(self) -> None:
        got = self.pairs([10.0] * 6, period=5)
        self.assertEqual(got[:4], [(False, False)] * 4)
        self.assertEqual(got[4], (False, True))  # price == EMA: not above -> the Short side

    def test_an_explicit_short_input_is_independent(self) -> None:
        closes = [100.0, 100.0, 100.0, 120.0, 100.0, 5.0]
        got = self.pairs(closes, period=2, short=True)
        above = self.ema_above(closes, 2)
        want = [
            (a is True, c < 20) if a is not None else (False, c < 20)
            for a, c in zip(above, closes, strict=True)
        ]
        self.assertEqual(got, want)
        self.assertEqual(got[-1], (False, True))
        self.assertIn((True, False), got)
        self.assertIn((False, False), got)  # independent: neither direction allowed is possible


class TestValidation(unittest.TestCase):
    def test_a_valid_branch_graph(self) -> None:
        for name in ("dir_long", "dir_both", "dir_bias", "dir_mktbias", "dir_mtf", "dir_conflict"):
            result = compile_graph(load(name))
            self.assertTrue(result.ok, (name, result.issues))
            types = {x["id"]: x["type"] for x in load(name)["nodes"]}
            for issue in result.issues:  # only leftovers of the shared shell may be unused
                self.assertNotIn(types[issue.node_id or ""], direction_pack.TYPES, (name, issue))

    def test_filter_without_a_branch(self) -> None:
        nodes = [n("f", "filter"), n("en", "enter"), n("d", "direction")]
        edges = [
            e("up", "out", "f", "when"),
            e("f", "out", "en", "branch"),
            e("size", "size", "en", "size"),
        ]
        got = messages(minimal(nodes, edges))
        self.assertTrue(
            any("Filter 'f' is not part of a branch" in m and "Direction" in m for m in got), got
        )

    def test_enter_without_a_branch(self) -> None:
        nodes = [n("en", "enter")]
        got = messages(minimal(nodes, [e("size", "size", "en", "size")]))
        self.assertEqual(
            got,
            [
                "Enter 'en' has no branch: connect its Branch input to a Direction block or to a Filter"
            ],
        )

    def test_branch_without_an_enter(self) -> None:
        nodes = [n("d", "direction"), n("f", "filter"), n("keep", "log_only", message="x")]
        edges = [
            e("d", "branch", "f", "branch"),
            e("up", "out", "f", "when"),
            e("up", "out", "keep", "when"),
        ]
        result = compile_graph(minimal(nodes, edges))
        self.assertFalse(result.ok)
        got = [(i.code, i.node_id, i.message) for i in result.issues if i.severity == "error"]
        self.assertEqual([c for c, _, _ in got], ["branch_no_enter"])
        self.assertEqual(got[0][1], "f")
        self.assertIn("never reaches an Enter block", got[0][2])

    def test_a_direction_alone(self) -> None:
        nodes = [n("d", "direction"), n("keep", "log_only", message="x")]
        result = compile_graph(minimal(nodes, [e("up", "out", "keep", "when")]))
        err = [i for i in result.issues if i.severity == "error"]
        self.assertEqual(
            [(i.code, i.node_id, i.port) for i in err], [("branch_no_enter", "d", "branch")]
        )
        self.assertIn(
            "Direction 'd' starts a branch that never reaches an Enter block", err[0].message
        )

    def test_stray_filters_in_a_ring_and_the_cycle(self) -> None:
        nodes = [n("f1", "filter"), n("f2", "filter"), n("en", "enter")]
        edges = [
            e("f1", "out", "f2", "branch"),
            e("f2", "out", "f1", "branch"),
            e("f2", "out", "en", "branch"),
            e("up", "out", "f1", "when"),
            e("up", "out", "f2", "when"),
            e("size", "size", "en", "size"),
        ]
        result = compile_graph(minimal(nodes, edges))
        self.assertFalse(result.ok)
        got = {i.code for i in result.issues if i.severity == "error"}
        self.assertIn("cycle", got)
        self.assertIn("branch_no_direction", got)

    def test_a_cycle_through_a_real_branch(self) -> None:
        nodes, edges = long_branch()
        nodes += [n("f2", "filter")]
        edges += [e("f", "out", "f2", "branch"), e("up", "out", "f2", "when")]
        # feeding f2's output back into f is refused as a second driver; a loop needs a free input
        edges += [e("f2", "out", "f", "branch")]
        self.assertIn("multiple_drivers", codes(minimal(nodes, edges)))

    def test_wrong_port_types(self) -> None:
        nodes, edges = long_branch()
        cases = {
            "branch into size": e("d", "branch", "en", "size"),
            "bool into branch": e("up", "out", "en", "branch"),
            "branch into bool": e("d", "branch", "f", "when"),
            "series into bias": e("px", "value", "d", "bias"),
            "bias into bool": e("bias", "out", "f", "when"),
        }
        for label, bad in cases.items():
            g_nodes = nodes + [n("bias", "bias")]
            g_edges = [
                x
                for x in edges
                if (x["target"], x["target_port"]) != (bad["target"], bad["target_port"])
            ]
            g_edges.append(bad)
            self.assertIn("type_mismatch", codes(minimal(g_nodes, g_edges)), label)
        msg = messages(minimal(nodes, [*edges, e("up", "out", "d", "bias")]))
        self.assertTrue(
            any(m.startswith("cannot connect bool (up.out) to bias (d.bias)") for m in msg), msg
        )

    def test_two_directions_cannot_feed_one_enter(self) -> None:
        nodes, edges = long_branch()
        nodes += [n("d2", "direction", side="short")]
        edges += [e("d2", "branch", "en", "branch")]
        result = compile_graph(minimal(nodes, edges))
        self.assertFalse(result.ok)
        multi = [i for i in result.issues if i.code == "multiple_drivers"]
        self.assertEqual(len(multi), 1)
        self.assertIn("Enter 'en': a branch input can only be fed by one block", multi[0].message)
        self.assertEqual((multi[0].node_id, multi[0].port), ("en", "branch"))

    def test_a_filter_branch_input_taken_twice(self) -> None:
        nodes, edges = long_branch()
        nodes += [n("d2", "direction", side="short")]
        edges += [e("d2", "branch", "f", "branch")]
        got = messages(minimal(nodes, edges))
        self.assertTrue(
            any("Filter 'f': a branch input can only be fed by one block" in m for m in got), got
        )

    def test_a_direction_straight_into_an_enter_warns(self) -> None:
        nodes = [n("d", "direction", side="short"), n("en", "enter")]
        edges = [e("d", "branch", "en", "branch"), e("size", "size", "en", "size")]
        result = compile_graph(minimal(nodes, edges))
        self.assertTrue(result.ok, result.issues)
        warned = [i for i in result.issues if i.code == "branch_no_filter"]
        self.assertEqual([(i.severity, i.node_id) for i in warned], [("warning", "en")])
        self.assertIn("enters on every bar", warned[0].message)
        biased = compile_graph(load("dir_bias"))  # a bias changes the wording
        g = load("dir_bias")
        g["edges"] = [x for x in g["edges"] if x["target"] != "fl1"]
        g["edges"].append(e("dir_long", "branch", "en_long", "branch"))
        g["nodes"] = [x for x in g["nodes"] if x["id"] != "fl1"]
        text = next(i.message for i in compile_graph(g).issues if i.code == "branch_no_filter")
        self.assertIn("every bar its bias allows", text)
        self.assertTrue(biased.ok)
        nodes, edges = long_branch()  # with a Filter there is no warning
        self.assertNotIn(
            "branch_no_filter", [i.code for i in compile_graph(minimal(nodes, edges)).issues]
        )

    def test_filter_dead_end_names_its_output_port(self) -> None:
        nodes = [n("d", "direction"), n("f", "filter"), n("keep", "log_only", message="x")]
        edges = [
            e("d", "branch", "f", "branch"),
            e("up", "out", "f", "when"),
            e("up", "out", "keep", "when"),
        ]
        issue = next(
            i for i in compile_graph(minimal(nodes, edges)).issues if i.code == "branch_no_enter"
        )
        self.assertEqual((issue.node_id, issue.port), ("f", "out"))

    def test_enter_needs_a_size(self) -> None:
        nodes, edges = long_branch()
        edges = [x for x in edges if x["target_port"] != "size"]
        self.assertIn("missing_input", codes(minimal(nodes, edges)))

    def test_bad_side(self) -> None:
        nodes, edges = long_branch()
        nodes[0]["params"]["side"] = "sideways"
        self.assertIn("bad_param", codes(minimal(nodes, edges)))

    def test_bias_needs_its_long_input(self) -> None:
        nodes, edges = long_branch()
        nodes += [n("b", "bias")]
        edges += [e("b", "out", "d", "bias")]
        self.assertIn("missing_input", codes(minimal(nodes, edges)))

    def test_an_unused_bias_is_a_warning(self) -> None:
        nodes, edges = long_branch()
        nodes += [n("b", "bias")]
        edges += [e("up", "out", "b", "long")]
        g = minimal(nodes, edges)
        result = compile_graph(g)
        self.assertTrue(result.ok, result.issues)
        warned = [(i.code, i.node_id) for i in result.issues if i.node_id == "b"]
        self.assertEqual(warned, [("unused_node", "b")])

    def test_issues_name_the_node_and_the_port(self) -> None:
        nodes = [n("en", "enter")]
        result = compile_graph(minimal(nodes, [e("size", "size", "en", "size")]))
        issue = next(i for i in result.issues if i.code == "missing_input")
        self.assertEqual((issue.node_id, issue.port), ("en", "branch"))

    def test_an_old_compiler_is_not_involved(self) -> None:
        # a strategy without the new blocks validates exactly as before
        for name in ("ema_cross", "kitchen_sink"):
            self.assertTrue(compile_graph(load(name)).ok, name)


class TestMultiTimeframe(unittest.TestCase):
    def test_the_branch_blocks_run_on_the_trigger_clock(self) -> None:
        from platform_api.compiler import timeframes
        from platform_api.compiler.graph import analyze

        analysis = analyze(load("dir_mtf"))
        self.assertTrue(analysis.ok, analysis.issues)
        clocks = timeframes.compute_clocks(analysis)
        trig = timeframes.trigger_slot(analysis.params["src"])
        for nid in ("dir_long", "dir_short", "fl1", "fl2", "fs1", "fs2", "en_long", "en_short"):
            self.assertEqual(clocks[nid], trig, nid)
        self.assertEqual(clocks["above15"], 2)  # the 15-minute condition keeps its own clock

    def test_a_bias_on_a_slower_timeframe_is_held_on_the_trigger(self) -> None:
        g = load("dir_mtf")
        g["nodes"] += [n("e15b", "ema", period=4), n("tr15", "greater_than"), n("bias", "bias")]
        g["edges"] += [
            e("px15", "value", "e15b", "input"),
            e("px15", "value", "tr15", "a"),
            e("e15b", "value", "tr15", "b"),
            e("tr15", "out", "bias", "long"),
            e("bias", "out", "dir_long", "bias"),
            e("bias", "out", "dir_short", "bias"),
        ]
        result = compile_graph(g)
        self.assertTrue(result.ok, result.issues)
        code = result.code or ""
        self.assertRegex(code, r"if o\d+_out is True and o\d+_out is True and o\d+_out\[0\]:")
        self.assertIn("def _process_tf2", code)


if __name__ == "__main__":
    unittest.main()
