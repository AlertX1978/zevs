"""
Variables and Calculus in the compiler (Patch 2.1 + 2.2): name resolution, circular references,
unknown names, type mismatches, ranges of constants / inputs read by parameters, input parameter
metadata and validation, scale warnings for expressions, safe generated code and determinism.
"""

from __future__ import annotations

import ast
import copy
import importlib.util
import json
import unittest
from pathlib import Path

from platform_api.compiler import analyze, compile_graph, safety
from platform_api.compiler.variables import check_input_values

INST = "BTCUSDT-LINEAR.BYBIT"


def n(node_id: str, node_type: str, **params: object) -> dict:
    return {"id": node_id, "type": node_type, "params": params}


def e(src: str, sp: str, dst: str, dp: str) -> dict:
    return {"source": src, "source_port": sp, "target": dst, "target_port": dp}


def var(node_id: str, name: str, kind: str = "constant", **params: object) -> dict:
    return n(node_id, "variable", name=name, kind=kind, **params)


def graph(
    extra_nodes: list[dict], extra_edges: list[dict] | None = None, base: str = "cross"
) -> dict:
    """
    EMA cross strategy (periods 10/30, fixed size) plus `extra_nodes` / `extra_edges`.
    """
    nodes = [
        n("src", "bars", instrument_id=INST, interval="1-MINUTE"),
        n("px", "price", field="close"),
        n("fast", "ema", period=10),
        n("slow", "ema", period=30),
        n("up", "crosses_above"),
        n("size", "position_size", mode="fixed_qty", qty=0.01),
        n("buy", "market_buy"),
        n("mp", "max_position", qty=0.02),
    ]
    edges = [
        e("src", "bar", "px", "bar"),
        e("px", "value", "fast", "input"),
        e("px", "value", "slow", "input"),
        e("fast", "value", "up", "a"),
        e("slow", "value", "up", "b"),
        e("up", "out", "buy", "when"),
        e("size", "size", "buy", "size"),
    ]
    return {
        "schema_version": 1,
        "name": "v",
        "nodes": nodes + extra_nodes,
        "edges": edges + (extra_edges or []),
    }


def with_replaced(g: dict, node_id: str, **params: object) -> dict:
    g = copy.deepcopy(g)
    node = next(x for x in g["nodes"] if x["id"] == node_id)
    node["params"].update(params)
    return g


def codes(g: dict) -> set[str]:
    return {i.code for i in analyze(g).errors}


def warning_codes(g: dict) -> set[str]:
    return {i.code for i in analyze(g).issues if i.severity == "warning"}


def messages(g: dict, code: str) -> list[str]:
    return [i.message for i in analyze(g).errors if i.code == code]


def calculus_graph(expr: str, **extra: object) -> dict:
    """
    fast/slow EMAs feed a Calculus (a, b); its Number output drives a greater_than against 0.
    """
    g = graph([])
    g["nodes"] = [x for x in g["nodes"] if x["id"] not in ("up",)]
    g["edges"] = [x for x in g["edges"] if x["target"] != "up" and x["source"] != "up"]
    g["nodes"] += [
        n("calc", "calculus", expr=expr),
        n("zero", "constant", value=0.0),
        n("gt", "greater_than"),
    ]
    g["edges"] += [
        e("fast", "value", "calc", "a"),
        e("slow", "value", "calc", "b"),
        e("calc", "value", "gt", "a"),
        e("zero", "value", "gt", "b"),
        e("gt", "out", "buy", "when"),
    ]
    return g


class TestReferences(unittest.TestCase):
    def test_param_accepts_a_constant_variable(self) -> None:
        g = with_replaced(graph([var("v", "len", value=12)]), "fast", period="$len")
        result = compile_graph(g)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        assert result.code is not None
        self.assertIn("ExponentialMovingAverage(int(self._v", result.code)
        self.assertNotIn("period", result.code.split("class GraphStrategy(Strategy)")[1][:200])

    def test_unknown_variable_everywhere(self) -> None:
        g = with_replaced(graph([]), "fast", period="$nope")
        self.assertIn("unknown_variable", codes(g))
        self.assertIn("$nope", messages(g, "unknown_variable")[0])
        g = calculus_graph("a - $missing")
        self.assertIn("unknown_variable", codes(g))
        g = graph([n("gv", "get_variable", variable="missing"), n("gt", "greater_than")])
        self.assertIn("unknown_variable", codes(g))

    def test_ref_syntax_is_checked_before_resolution(self) -> None:
        for bad in ("$", "$1x", "$a b", "$a.b", "x", "$ a", "$" + "a" * 40):
            self.assertIn("bad_param", codes(with_replaced(graph([]), "fast", period=bad)), bad)

    def test_reference_on_a_non_reference_parameter_is_rejected(self) -> None:
        g = with_replaced(graph([var("v", "x", value=1)]), "src", interval="$x")
        self.assertIn("bad_param", codes(g))
        g = with_replaced(graph([var("v", "x", value=1)]), "buy", allow_add="$x")
        self.assertIn("bad_param", codes(g))

    def test_duplicate_reserved_and_bad_names(self) -> None:
        g = graph([var("v1", "len", value=12), var("v2", "LEN", value=13)])
        self.assertIn("duplicate_variable", codes(g))
        g = graph([var("v1", "len", value=12), var("v2", "len", value=13)])
        self.assertIn("duplicate_variable", codes(g))
        for reserved in ("close", "open", "a", "c", "abs", "position_qty", "entry_price", "pow"):
            self.assertIn("bad_param", codes(graph([var("v", reserved, value=1)])), reserved)
        for bad in ("", "1x", "a b", "x-y", "x.y", "x" * 33, "é", "x;y", "x'y"):
            self.assertIn("bad_param", codes(graph([var("v", bad, value=1)])), repr(bad))

    def test_static_parameter_needs_a_constant_or_input(self) -> None:
        g = with_replaced(
            graph([var("v", "len", "calculated", expr="close")]), "fast", period="$len"
        )
        self.assertIn("var_not_static", codes(g))
        g = with_replaced(
            graph([var("v", "len", "state", state="entry_count")]), "fast", period="$len"
        )
        self.assertIn("var_not_static", codes(g))
        # the Constant node's value is re-read every bar, so any kind works there
        g = calculus_graph("a - b")
        g["nodes"] = [x for x in g["nodes"] if x["id"] != "zero"]
        g["nodes"] += [
            var("v", "level", "calculated", expr="close * 0.99"),
            n("zero", "constant", value="$level"),
        ]
        result = compile_graph(g)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])

    def test_constant_variable_must_fit_the_parameter(self) -> None:
        g = with_replaced(graph([var("v", "len", value=1)]), "fast", period="$len")  # period >= 2
        self.assertIn("var_range", codes(g))
        g = with_replaced(graph([var("v", "len", value=12.5)]), "fast", period="$len")
        self.assertIn("var_range", codes(g))
        self.assertIn("whole number", messages(g, "var_range")[0])
        g = with_replaced(graph([var("v", "len", value=501)]), "fast", period="$len")
        self.assertIn("var_range", codes(g))
        g = with_replaced(graph([var("v", "q", value=0)]), "size", qty="$q")
        self.assertIn("var_range", codes(g))

    def test_inactive_size_field_is_not_range_checked(self) -> None:
        # percent_equity mode ignores qty, so qty = $q with an out-of-range q is harmless
        g = graph([var("v", "q", value=0)])
        g = with_replaced(g, "size", mode="percent_equity", percent=5, qty="$q")
        self.assertTrue(compile_graph(g).ok)

    def test_input_variable_bounds_combine_with_the_parameter_range(self) -> None:
        g = with_replaced(
            graph([var("v", "len", "input", value=20, min=0, max=1000, integer=False)]),
            "fast",
            period="$len",
        )
        result = compile_graph(g)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        (spec,) = result.info["inputs"]
        # the EMA period allows 2..500 and whole numbers only
        self.assertEqual(
            spec, {"name": "len", "default": 20.0, "min": 2.0, "max": 500.0, "integer": True}
        )
        # a default outside the combined range is a compile error
        g = with_replaced(
            graph([var("v", "len", "input", value=1, min=0, max=100)]), "fast", period="$len"
        )
        self.assertIn("var_range", codes(g))
        g = with_replaced(
            graph([var("v", "len", "input", value=20, min=0, max=100)]), "fast", period="$len"
        )
        g = with_replaced(g, "slow", period="$len")  # two consumers narrow the same input
        self.assertTrue(compile_graph(g).ok)
        # declared bounds wrong way round / default outside them
        self.assertIn("bad_param", codes(graph([var("v", "x", "input", value=1, min=5, max=2)])))
        self.assertIn("bad_param", codes(graph([var("v", "x", "input", value=9, min=0, max=5)])))
        self.assertIn(
            "bad_param",
            codes(graph([var("v", "x", "input", value=1.5, min=0, max=5, integer=True)])),
        )

    def test_unused_variable_is_a_warning_and_not_an_input(self) -> None:
        g = graph([var("v", "len", "input", value=20, min=2, max=50)])
        result = compile_graph(g)
        self.assertTrue(result.ok)
        self.assertIn("unused_node", {i.code for i in result.issues})
        self.assertNotIn("inputs", result.info)

    def test_variable_used_only_by_a_risk_guard_is_used(self) -> None:
        g = graph([var("v", "stop", "input", value=2, min=0.5, max=5)])
        g["nodes"].append(n("sl", "stop_loss", percent="$stop"))
        result = compile_graph(g)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        self.assertEqual([i["name"] for i in result.info["inputs"]], ["stop"])
        assert result.code is not None
        self.assertIn("self._sl_pct = self._v", result.code)
        self.assertIn("GRAPH_STOP_LOSS_PCT = None", result.code)

    def test_macd_periods_from_variables(self) -> None:
        g = graph([])
        g["nodes"] += [
            n("m", "macd", fast_period="$f", slow_period=26, signal_period=9),
            var("vf", "f", value=30),
            n("zero", "constant", value=0.0),
            n("gt", "greater_than"),
        ]
        g["edges"] += [
            e("px", "value", "m", "input"),
            e("m", "hist", "gt", "a"),
            e("zero", "value", "gt", "b"),
        ]
        g["edges"].append(e("gt", "out", "buy2", "when"))
        g["nodes"].append(n("buy2", "market_buy"))
        g["edges"].append(e("size", "size", "buy2", "size"))
        self.assertIn("bad_param", codes(g))  # fast 30 >= slow 26
        g = with_replaced(g, "vf", value=12)
        self.assertTrue(compile_graph(g).ok)


class TestCycles(unittest.TestCase):
    def test_self_reference(self) -> None:
        g = graph([var("a", "x", "calculated", expr="$x + 1")])
        self.assertIn("var_cycle", codes(g))
        # also through a lookback: still circular
        g = graph([var("a", "x", "calculated", expr="$x[1] + 1")])
        self.assertIn("var_cycle", codes(g))

    def test_two_and_three_cycles(self) -> None:
        g = graph(
            [
                var("a", "x", "calculated", expr="$y + 1"),
                var("b", "y", "calculated", expr="$x * 2"),
            ]
        )
        found = analyze(g).errors
        self.assertEqual([i.code for i in found], ["var_cycle"])
        self.assertIn("$x -> $y -> $x", found[0].message)
        self.assertEqual(found[0].node_id, "a")
        g = graph(
            [
                var("a", "x", "calculated", expr="$y"),
                var("b", "y", "calculated", expr="$z"),
                var("c", "z", "calculated", expr="close + $x"),
            ]
        )
        self.assertEqual(codes(g), {"var_cycle"})

    def test_chains_and_diamonds_are_fine(self) -> None:
        g = graph(
            [
                var("a", "x", "calculated", expr="close * 2"),
                var("b", "y", "calculated", expr="$x + 1"),
                var("c", "z", "calculated", expr="$x - 1"),
                var("d", "w", "calculated", expr="$y * $z"),
            ]
        )
        g["nodes"].append(n("t", "constant", value="$w"))
        g["nodes"].append(n("gt", "greater_than"))
        g["edges"] += [e("px", "value", "gt", "a"), e("t", "value", "gt", "b")]
        g["nodes"].append(n("buy2", "market_buy"))
        g["edges"] += [e("gt", "out", "buy2", "when"), e("size", "size", "buy2", "size")]
        result = compile_graph(g)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        assert result.code is not None
        # dependencies are evaluated before the variables that read them
        body = result.code
        order = [body.index(f"# node variable: {nid}") for nid in ("a", "b", "c", "d")]
        self.assertLess(order[0], order[1])
        self.assertLess(order[0], order[2])
        self.assertLess(order[1], order[3])
        self.assertLess(order[2], order[3])

    def test_no_cycle_error_is_duplicated_as_a_graph_cycle(self) -> None:
        g = graph([var("a", "x", "calculated", expr="$x")])
        self.assertNotIn("cycle", codes(g))


class TestCalculus(unittest.TestCase):
    def test_compiles_and_wires(self) -> None:
        result = compile_graph(calculus_graph("(a - b) / close * 100"))
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        assert result.code is not None
        self.assertIn("_x_mul(_x_div(_x_sub(", result.code)

    def test_missing_and_unused_inputs(self) -> None:
        g = calculus_graph("a - b")
        g["edges"] = [
            x for x in g["edges"] if not (x["target"] == "calc" and x["target_port"] == "b")
        ]
        found = analyze(g).errors
        self.assertEqual([(i.code, i.port) for i in found], [("missing_input", "b")])
        g = calculus_graph("a * 2")
        self.assertIn("unused_input", warning_codes(g))
        self.assertTrue(compile_graph(g).ok)
        # no wired input at all is fine for a formula over built-ins and variables
        g = calculus_graph("close - open")
        g["edges"] = [x for x in g["edges"] if x["target"] != "calc"]
        self.assertTrue(compile_graph(g).ok)

    def test_output_port_must_match_the_expression_type(self) -> None:
        g = calculus_graph("a - b")
        g["edges"] = [x for x in g["edges"] if x["source"] not in ("calc", "gt", "zero")]
        g["nodes"] = [x for x in g["nodes"] if x["id"] not in ("gt", "zero")]
        g["edges"].append(e("calc", "out", "buy", "when"))  # a number on the signal port
        self.assertEqual(codes(g), {"expr_type"})
        g = calculus_graph("a > b")  # a signal on the number port
        self.assertEqual(codes(g), {"expr_type"})
        # the matching ports work
        g = calculus_graph("a > b")
        g["edges"] = [x for x in g["edges"] if "gt" not in (x["target"], x["source"])]
        g["edges"] = [x for x in g["edges"] if x["source"] != "zero"]
        g["nodes"] = [x for x in g["nodes"] if x["id"] not in ("gt", "zero")]
        g["edges"].append(e("calc", "out", "buy", "when"))
        result = compile_graph(g)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])

    def test_series_and_bool_type_mismatches_use_the_port_types(self) -> None:
        g = calculus_graph("a > b")
        g["edges"] = [x for x in g["edges"] if x["source"] != "calc"]
        g["edges"].append(e("calc", "out", "gt", "a"))  # bool into a series input
        self.assertIn("type_mismatch", codes(g))
        g = calculus_graph("a - b")
        g["edges"] = [x for x in g["edges"] if x["source"] != "calc"]
        g["edges"].append(e("calc", "value", "buy", "when"))  # series into a bool input
        self.assertIn("type_mismatch", codes(g))

    def test_expression_errors_are_issues_not_exceptions(self) -> None:
        for bad in ("", "a +", "a.b", "__import__('os')", "a b", "foo(1)", "(" * 50, "a" * 400):
            g = calculus_graph(bad)
            found = analyze(g).errors
            self.assertTrue(found, bad)
            self.assertEqual({i.code for i in found}, {"bad_expr"}, bad)
            self.assertEqual(found[0].node_id, "calc")
            self.assertEqual(found[0].port, "expr")
            self.assertFalse(compile_graph(g).ok)
        g = calculus_graph(5)  # not even text
        self.assertIn("bad_expr", codes(g))

    def test_bad_expression_in_a_calculated_variable(self) -> None:
        g = graph([var("v", "x", "calculated", expr="close +")])
        self.assertIn("bad_expr", codes(g))
        g = graph([var("v", "x", "calculated", expr="a - b")])  # a, b exist only in Calculus
        self.assertIn("bad_expr", codes(g))
        g = graph([var("v", "x", "calculated", expr="close > open")])
        self.assertIn("expr_type", codes(g))

    def test_inactive_parameters_are_ignored(self) -> None:
        # a constant variable keeps whatever stale text its hidden fields hold
        g = graph([var("v", "len", value=12, expr="((((", min=99, max=1, integer=True)])
        g = with_replaced(g, "fast", period="$len")
        self.assertTrue(compile_graph(g).ok)
        other = with_replaced(g, "v", expr="close", min=-1e12, max=1e12, integer=False)
        self.assertEqual(compile_graph(g).graph_sha256, compile_graph(other).graph_sha256)

    def test_get_variable(self) -> None:
        g = graph([var("v", "lvl", value=1.0)])
        g["nodes"] += [n("gv", "get_variable", variable="lvl"), n("gt", "greater_than")]
        g["edges"] += [e("px", "value", "gt", "a"), e("gv", "value", "gt", "b")]
        g["nodes"].append(n("buy2", "market_buy"))
        g["edges"] += [e("gt", "out", "buy2", "when"), e("size", "size", "buy2", "size")]
        result = compile_graph(g)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        self.assertIn("gv", result.code or "")


class TestScaleWarnings(unittest.TestCase):
    """
    Patch D5 extends to expressions: RSI is 0-100, not 0-1.
    """

    def rsi_calc(self, expr: str, level: float | None = None) -> dict:
        g = graph([])
        g["nodes"] = [x for x in g["nodes"] if x["id"] not in ("up", "fast", "slow")]
        g["edges"] = [
            x
            for x in g["edges"]
            if x["target"] not in ("up", "fast", "slow") and x["source"] != "up"
        ]
        g["nodes"] += [n("rsi", "rsi", period=14), n("calc", "calculus", expr=expr)]
        g["edges"] += [
            e("px", "value", "rsi", "input"),
            e("rsi", "value", "calc", "a"),
            e("calc", "out", "buy", "when"),
        ]
        if level is not None:
            g["nodes"].append(var("lv", "level", value=level))
        return g

    def scale_codes(self, g: dict) -> set[str]:
        return {i.code for i in analyze(g).issues if i.code.startswith("scale_")}

    def test_inline_comparison_with_a_literal(self) -> None:
        self.assertEqual(self.scale_codes(self.rsi_calc("a < 0.3")), {"scale_mismatch"})
        self.assertEqual(self.scale_codes(self.rsi_calc("a > 150")), {"scale_out_of_range"})
        self.assertEqual(self.scale_codes(self.rsi_calc("0.7 < a")), {"scale_mismatch"})
        self.assertEqual(self.scale_codes(self.rsi_calc("a < 30")), set())
        self.assertEqual(self.scale_codes(self.rsi_calc("a > 70")), set())

    def test_inline_comparison_with_a_variable(self) -> None:
        self.assertEqual(self.scale_codes(self.rsi_calc("a < $level", 0.3)), {"scale_mismatch"})
        self.assertEqual(self.scale_codes(self.rsi_calc("a < $level", 30)), set())

    def test_variable_threshold_in_a_constant_node(self) -> None:
        g = graph([])
        g["nodes"] = [x for x in g["nodes"] if x["id"] not in ("up", "fast", "slow")]
        g["edges"] = [
            x
            for x in g["edges"]
            if x["target"] not in ("up", "fast", "slow") and x["source"] != "up"
        ]
        g["nodes"] += [
            n("rsi", "rsi", period=14),
            var("lv", "oversold", value=0.3),
            n("k", "constant", value="$oversold"),
            n("lt", "less_than"),
        ]
        g["edges"] += [
            e("px", "value", "rsi", "input"),
            e("rsi", "value", "lt", "a"),
            e("k", "value", "lt", "b"),
            e("lt", "out", "buy", "when"),
        ]
        self.assertEqual(self.scale_codes(g), {"scale_mismatch"})
        self.assertEqual(self.scale_codes(with_replaced(g, "lv", value=30)), set())

    def test_a_calculus_that_passes_an_input_through_keeps_its_scale(self) -> None:
        g = self.rsi_calc("a")
        g["nodes"] += [n("k", "constant", value=0.3), n("lt", "less_than")]
        g["edges"] = [x for x in g["edges"] if x["source"] != "calc"]
        g["edges"] += [
            e("calc", "value", "lt", "a"),
            e("k", "value", "lt", "b"),
            e("lt", "out", "buy", "when"),
        ]
        self.assertEqual(self.scale_codes(g), {"scale_mismatch"})


class TestInputValues(unittest.TestCase):
    DECLARED = [
        {"name": "fast", "default": 8.0, "min": 2.0, "max": 50.0, "integer": True},
        {"name": "stop", "default": 1.5, "min": 0.1, "max": 10.0, "integer": False},
    ]

    def ok(self, given: object) -> dict:
        values, problem = check_input_values(self.DECLARED, given)
        self.assertIsNone(problem, given)
        return values

    def bad(self, given: object) -> str:
        values, problem = check_input_values(self.DECLARED, given)
        self.assertEqual(values, {})
        assert problem is not None
        return problem

    def test_defaults_and_overrides(self) -> None:
        self.assertEqual(self.ok(None), {"fast": 8, "stop": 1.5})
        self.assertEqual(self.ok({}), {"fast": 8, "stop": 1.5})
        self.assertEqual(self.ok({"fast": 12}), {"fast": 12, "stop": 1.5})
        self.assertEqual(self.ok({"fast": 12.0, "stop": 3}), {"fast": 12, "stop": 3})

    def test_rejections(self) -> None:
        self.assertIn("unknown", self.bad({"nope": 1}))
        self.assertIn("between", self.bad({"fast": 1}))
        self.assertIn("between", self.bad({"fast": 51}))
        self.assertIn("whole", self.bad({"fast": 2.5}))
        self.assertIn("between", self.bad({"stop": 0.05}))
        for junk in (
            True,
            False,
            "5",
            None,
            [5],
            {"x": 1},
            float("nan"),
            float("inf"),
            -float("inf"),
        ):
            self.bad({"fast": junk})
        self.bad({"stop": 10**400})  # too large for a float
        self.bad([1, 2])
        self.bad("fast=1")
        self.bad(5)


class TestSafetyAndDeterminism(unittest.TestCase):
    def full_graph(self) -> dict:
        g = graph(
            [
                var("vl", "len", "input", value=12, min=2, max=60, integer=True),
                var("vs", "slowlen", value=30),
                var("vt", "thr", "calculated", expr="max(0.05, (high - low) / close * 100)"),
                var("vb", "since", "state", state="bars_since_entry"),
                var("vp", "px0", "state", state="entry_price"),
                var("vc", "cnt", "state", state="entry_count"),
                n(
                    "spread",
                    "calculus",
                    expr="(a - b) / close * 100 + sqrt(abs($thr)) + log(1 + $cnt) + exp(0) - pow(2, 3)",
                ),
                n("sig", "calculus", expr="a > $thr and 1" if False else "a > $thr"),
                n(
                    "sg",
                    "calculus",
                    expr="close[1] < position_qty + entry_price - $px0 + round($since, 2)",
                ),
                n("also", "and"),
            ]
        )
        g = with_replaced(g, "fast", period="$len")
        g = with_replaced(g, "slow", period="$slowlen")
        g["edges"] += [
            e("fast", "value", "spread", "a"),
            e("slow", "value", "spread", "b"),
            e("spread", "value", "sig", "a"),
        ]
        g["edges"] = [x for x in g["edges"] if x["target"] != "buy" or x["target_port"] != "when"]
        g["edges"] += [
            e("up", "out", "also", "a"),
            e("sig", "out", "also", "b"),
            e("also", "out", "buy", "when"),
            e("sg", "out", "close_it", "when"),
        ]
        g["nodes"].append(n("close_it", "close_position"))
        return g

    def test_everything_compiles_to_safe_code(self) -> None:
        result = compile_graph(self.full_graph())
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        assert result.code is not None
        ast.parse(result.code)
        self.assertEqual(safety.check_source(result.code, strict_names=True), [])
        self.assertIn("from math import exp, log, sqrt", result.code)
        self.assertIn("_x_prev(self._h", result.code)
        self.assertIn("self._entry_px()", result.code)
        for name in ("spread", "also"):  # node ids appear only in comments
            self.assertNotIn(f"'{name}'", result.code)

    def test_deterministic(self) -> None:
        a, b = compile_graph(self.full_graph()), compile_graph(self.full_graph())
        self.assertEqual(a.code, b.code)
        self.assertEqual(a.code_sha256, b.code_sha256)
        shuffled = self.full_graph()
        shuffled["nodes"].reverse()
        shuffled["edges"].reverse()
        c = compile_graph(shuffled)
        self.assertEqual(a.graph_sha256, c.graph_sha256)
        self.assertEqual(a.code, c.code)

    def test_graph_hash_distinguishes_a_reference_from_its_value(self) -> None:
        literal = graph([])
        reference = with_replaced(graph([var("v", "len", value=10)]), "fast", period="$len")
        self.assertNotEqual(
            compile_graph(literal).graph_sha256, compile_graph(reference).graph_sha256
        )
        edited = with_replaced(reference, "v", value=11)
        self.assertNotEqual(
            compile_graph(reference).graph_sha256, compile_graph(edited).graph_sha256
        )

    def test_user_text_never_reaches_the_code(self) -> None:
        g = self.full_graph()
        g = with_replaced(g, "vt", name="zzname")
        g = with_replaced(g, "sig", expr="a > $zzname")
        g = with_replaced(g, "spread", expr="(a - b) / close * 100 + $zzname * 31337")
        g["nodes"][0]["label"] = "ZZLABEL'''; import os"
        g["name"] = "ZZSTRATEGY"
        result = compile_graph(g)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        assert result.code is not None
        for marker in ("zzname", "ZZLABEL", "ZZSTRATEGY", "import os"):
            self.assertNotIn(marker, result.code)
        self.assertIn("31337.0", result.code)  # numbers are emitted as validated float literals
        # the only user-chosen names that appear are the validated names of INPUT parameters
        self.assertIn("INPUT_SPECS", result.code)
        self.assertIn("('len', 12.0, 2.0, 60.0, True)", result.code)

    def test_injection_attempts_are_rejected(self) -> None:
        attempts = [
            ("spread", "expr", "__import__('os').system('x')"),
            ("spread", "expr", "a); import os; (b"),
            ("spread", "expr", "a\nimport os"),
            ("vl", "name", "x'); import os; ('"),
            ("vl", "name", "len\nimport os"),
            ("vl", "name", "__import__"),
            ("vt", "expr", "close; import os"),
            ("fast", "period", "$len; import os"),
            ("fast", "period", "$len\n"),
            ("fast", "period", "${len}"),
        ]
        for node_id, key, value in attempts:
            g = with_replaced(self.full_graph(), node_id, **{key: value})
            result = compile_graph(g)
            self.assertFalse(result.ok, (node_id, key, value))
            self.assertIsNone(result.code)

    def test_compiled_code_passes_the_nodes_import_guard(self) -> None:
        path = Path(__file__).resolve().parents[3] / "node" / "deployment.py"
        candidates = [path, Path("/srv/node/deployment.py")]
        found = next((p for p in candidates if p.is_file()), None)
        if found is None:
            self.skipTest("node/deployment.py is not available in this image")
        spec = importlib.util.spec_from_file_location("node_deployment_under_test", found)
        assert spec is not None and spec.loader is not None
        import sys

        sys.path.insert(0, str(found.parent))
        try:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        finally:
            sys.path.remove(str(found.parent))
        result = compile_graph(self.full_graph())
        assert result.code is not None
        module.check_imports(result.code)  # raises DeploymentError otherwise

    def test_info_lists_inputs_sorted_with_effective_bounds(self) -> None:
        result = compile_graph(self.full_graph())
        self.assertEqual(
            result.info["inputs"],
            [{"name": "len", "default": 12.0, "min": 2.0, "max": 60.0, "integer": True}],
        )
        json.dumps(result.info)

    def test_warmup_counts_lookback_and_the_largest_input_period(self) -> None:
        g = with_replaced(
            graph([var("v", "len", "input", value=12, min=2, max=60, integer=True)]),
            "fast",
            period="$len",
        )
        info = compile_graph(g).info
        self.assertEqual(info["warmup_bars"], 61)  # EMA(60) at its largest, then crosses_above
        self.assertIsInstance(info["warmup_bars"], int)
        g = calculus_graph("a - b[3]")
        self.assertEqual(compile_graph(g).info["warmup_bars"], 33)  # EMA(30) + 3 bars of lookback

    def test_old_graphs_compile_with_no_new_code(self) -> None:
        result = compile_graph(graph([]))
        assert result.code is not None
        for marker in ("_x_", "INPUT_SPECS", "from math", "_s0", "_entry_px", "self._h"):
            self.assertNotIn(marker, result.code)


class TestHugeNumbers(unittest.TestCase):
    """
    D6: an integer with hundreds of digits is a validation message, never an OverflowError.
    """

    HUGE = 10**400

    def assert_out_of_range(self, g: dict) -> None:
        found = [i for i in analyze(g).errors if i.code == "bad_param"]
        self.assertTrue(found)
        self.assertTrue(any("number out of range" in i.message for i in found), found)

    def test_variable_default_min_max(self) -> None:
        for key in ("value", "min", "max"):
            params = {"value": 1, "min": 0, "max": 10, key: self.HUGE}
            self.assert_out_of_range(graph([var("v", "lvl", "input", **params)]))
            params[key] = -self.HUGE
            self.assert_out_of_range(graph([var("v", "lvl", "input", **params)]))

    def test_constant_variable(self) -> None:
        self.assert_out_of_range(graph([var("v", "k", "constant", value=self.HUGE)]))

    def bad_expr_messages(self, text: str) -> list[str]:
        found = [i for i in analyze(calculus_graph(text)).errors if i.code == "bad_expr"]
        self.assertTrue(found, text)  # an error, not an exception
        return [i.message for i in found]

    def test_calculus_literal_over_cap(self) -> None:
        # 400 characters: stopped by the 300-character cap before any number is read
        digits = "9" * 400
        for text in (f"a + {digits}", f"a * {digits}.5", f"a > {digits}"):
            for msg in self.bad_expr_messages(text):
                self.assertIn("too long", msg, text)

    def test_calculus_literal_out_of_range(self) -> None:
        # under the cap: a literal past 1e12 is refused by the number check
        for text in (
            "a > 1e400",
            "a + 1e400",
            "a * 1e13",
            "a > " + "9" * 290,
            "a + " + "9" * 290 + ".5",
        ):
            msgs = self.bad_expr_messages(text)
            self.assertTrue(any("out of range (max 1e+12)" in m for m in msgs), (text, msgs))

    def test_huge_input_value_is_refused(self) -> None:
        declared = [{"name": "lvl", "default": 1.0, "min": 0.0, "max": 10.0, "integer": False}]
        values, problem = check_input_values(declared, {"lvl": self.HUGE})
        self.assertEqual(values, {})
        self.assertIn("out of range", problem or "")


if __name__ == "__main__":
    unittest.main()
