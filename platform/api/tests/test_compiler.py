"""
Compiler tests: validation (every error class), injection safety, determinism, code snapshots.

Regenerate the snapshots after an intentional compiler change with `UPDATE_GOLDEN=1`.
"""

from __future__ import annotations

import ast
import copy
import json
import os
import unittest
from pathlib import Path

from platform_api.compiler import (
    analyze,
    compile_graph,
    conditions_pack,
    direction_pack,
    execution_pack,
    indicators_pack,
    kronos,
    registry,
    safety,
)

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
INST = "BTCUSDT-LINEAR.BYBIT"


def n(node_id: str, node_type: str, **params: object) -> dict:
    return {"id": node_id, "type": node_type, "params": params}


def e(src: str, sp: str, dst: str, dp: str) -> dict:
    return {"source": src, "source_port": sp, "target": dst, "target_port": dp}


def base_graph() -> dict:
    """
    A minimal valid graph: close > constant -> log_only.
    """
    return {
        "schema_version": 1,
        "name": "t",
        "nodes": [
            n("src", "bars", instrument_id=INST, interval="1-MINUTE"),
            n("px", "price", field="close"),
            n("c", "constant", value=1.0),
            n("gt", "greater_than"),
            n("log", "log_only", message="hello"),
        ],
        "edges": [
            e("src", "bar", "px", "bar"),
            e("px", "value", "gt", "a"),
            e("c", "value", "gt", "b"),
            e("gt", "out", "log", "when"),
        ],
    }


def codes(graph: dict) -> set[str]:
    return {i.code for i in analyze(graph).errors}


class TestValidation(unittest.TestCase):
    def test_base_graph_is_valid(self) -> None:
        result = analyze(base_graph())
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        self.assertEqual(result.info["bar_type"], f"{INST}-1-MINUTE-LAST-EXTERNAL")
        self.assertFalse(result.info["places_orders"])

    def test_not_an_object(self) -> None:
        self.assertEqual(analyze([]).issues[0].code, "schema")

    def test_unknown_top_level_field(self) -> None:
        g = base_graph()
        g["extra"] = 1
        self.assertIn("schema", codes(g))

    def test_unknown_node_type(self) -> None:
        g = base_graph()
        g["nodes"].append(n("x", "teleport"))
        self.assertIn("unknown_type", codes(g))

    def test_duplicate_and_bad_ids(self) -> None:
        g = base_graph()
        g["nodes"].append(n("px", "price", field="open"))
        self.assertIn("duplicate_id", codes(g))
        g = base_graph()
        g["nodes"].append(n("1bad id", "constant", value=1))
        self.assertIn("bad_id", codes(g))
        g = base_graph()
        g["nodes"].append(n("a'; import os", "constant", value=1))
        self.assertIn("bad_id", codes(g))

    def test_unknown_and_bad_params(self) -> None:
        g = base_graph()
        g["nodes"][1]["params"]["bogus"] = 1
        self.assertIn("unknown_param", codes(g))
        for bad in (True, "20", 1.5, 1, 501, float("nan")):
            g = base_graph()
            g["nodes"].append(n("ema1", "ema", period=bad))
            self.assertIn("bad_param", codes(g), bad)
        g = base_graph()
        g["nodes"][0]["params"]["interval"] = "7-MINUTE"
        self.assertIn("bad_param", codes(g))
        g = base_graph()
        g["nodes"][0]["params"]["instrument_id"] = "BTCUSDT-PERP.BINANCE"
        self.assertIn("bad_param", codes(g))

    def test_float_param_bounds(self) -> None:
        g = base_graph()
        g["nodes"].append(n("sl", "stop_loss", percent=0))
        self.assertIn("bad_param", codes(g))
        g = base_graph()
        g["nodes"].append(n("sl", "stop_loss", percent=100))
        self.assertIn("bad_param", codes(g))

    def test_huge_numbers_are_a_validation_issue_not_a_crash(self) -> None:
        huge = 10**400
        g = base_graph()
        g["nodes"][2]["params"]["value"] = huge  # float param
        found = [i for i in analyze(g).errors if i.node_id == "c"]
        self.assertEqual([i.code for i in found], ["bad_param"])
        self.assertIn("number out of range", found[0].message)
        g = base_graph()
        g["nodes"].append(n("ema1", "ema", period=huge))  # int param
        self.assertIn("bad_param", codes(g))
        g["nodes"][-1]["params"]["period"] = -huge
        self.assertIn("bad_param", codes(g))

    def test_huge_number_in_every_numeric_param_of_every_node(self) -> None:
        for name, spec in registry.NODE_SPECS.items():
            for p in spec.params:
                if p.type not in ("int", "float"):
                    continue
                for value in (10**400, -(10**400)):
                    g = base_graph()
                    params = {k: vals[0] for k, vals in p.show_if}  # make the param active
                    g["nodes"].append(n("x1", name, **{**params, p.name: value}))
                    result = analyze(g)  # must not raise
                    bad = [
                        i
                        for i in result.errors
                        if i.node_id == "x1" and i.code == "bad_param" and p.name in i.message
                    ]
                    self.assertTrue(bad, (name, p.name))

    def test_macd_periods(self) -> None:
        g = base_graph()
        g["nodes"].append(n("m", "macd", fast_period=26, slow_period=12, signal_period=9))
        self.assertIn("bad_param", codes(g))

    def test_log_message_is_restricted(self) -> None:
        for bad in ("it's", 'say "x"', "a\nb", "x" * 81, "{braces}", "back\\slash"):
            g = base_graph()
            g["nodes"][4]["params"]["message"] = bad
            self.assertIn("bad_param", codes(g), bad)

    def test_dangling_edge_and_ports(self) -> None:
        g = base_graph()
        g["edges"].append(e("nope", "out", "log", "when"))
        self.assertIn("dangling_edge", codes(g))
        g = base_graph()
        g["edges"].append(e("px", "nope", "gt", "a"))
        self.assertIn("unknown_port", codes(g))

    def test_type_mismatch(self) -> None:
        g = base_graph()
        g["edges"][3] = e("px", "value", "log", "when")  # series into bool
        self.assertIn("type_mismatch", codes(g))

    def test_multiple_drivers(self) -> None:
        g = base_graph()
        g["nodes"].append(n("c2", "constant", value=2.0))
        g["edges"].append(e("c2", "value", "gt", "b"))
        self.assertIn("multiple_drivers", codes(g))

    def test_missing_required_input(self) -> None:
        g = base_graph()
        g["edges"].pop(2)  # gt.b unconnected
        self.assertIn("missing_input", codes(g))

    def test_cycle(self) -> None:
        g = base_graph()
        g["nodes"] += [n("a1", "and"), n("a2", "and")]
        g["edges"] += [
            e("gt", "out", "a1", "a"),
            e("a2", "out", "a1", "b"),
            e("a1", "out", "a2", "a"),
            e("gt", "out", "a2", "b"),
        ]
        self.assertIn("cycle", codes(g))

    def test_exactly_one_source(self) -> None:
        g = base_graph()
        g["nodes"].append(n("src2", "bars", instrument_id=INST, interval="5-MINUTE"))
        self.assertIn("multiple_sources", codes(g))
        g = base_graph()
        g["nodes"] = [x for x in g["nodes"] if x["id"] != "src"]
        g["edges"] = [x for x in g["edges"] if x["source"] != "src"]
        self.assertIn("no_source", codes(g))

    def test_needs_an_action(self) -> None:
        g = base_graph()
        g["nodes"] = [x for x in g["nodes"] if x["id"] != "log"]
        g["edges"] = [x for x in g["edges"] if x["target"] != "log"]
        self.assertIn("no_action", codes(g))

    def test_buy_needs_size(self) -> None:
        g = base_graph()
        g["nodes"].append(n("buy", "market_buy"))
        g["edges"].append(e("gt", "out", "buy", "when"))
        self.assertIn("missing_input", codes(g))

    def test_singleton_risk_nodes(self) -> None:
        g = base_graph()
        g["nodes"] += [n("sl1", "stop_loss", percent=1), n("sl2", "stop_loss", percent=2)]
        self.assertIn("duplicate_singleton", codes(g))

    def test_unused_node_is_a_warning(self) -> None:
        g = base_graph()
        g["nodes"].append(n("lonely", "constant", value=3))
        result = analyze(g)
        self.assertTrue(result.ok)
        self.assertIn("unused_node", {i.code for i in result.issues})

    def test_issue_ids_map_to_nodes(self) -> None:
        g = base_graph()
        g["edges"].pop(2)
        issue = next(i for i in analyze(g).errors if i.code == "missing_input")
        self.assertEqual((issue.node_id, issue.port), ("gt", "b"))

    def test_warmup_estimate(self) -> None:
        g = base_graph()
        g["nodes"] += [n("e", "ema", period=20), n("r", "rsi", period=14)]
        g["edges"] = [
            e("src", "bar", "px", "bar"),
            e("px", "value", "e", "input"),
            e("e", "value", "r", "input"),
            e("r", "value", "gt", "a"),
            e("c", "value", "gt", "b"),
            e("gt", "out", "log", "when"),
        ]
        info = analyze(g).info
        self.assertEqual(info["warmup_bars"], 1 + 19 + 14)  # ema ready at 20, rsi needs 15 inputs


class TestCompile(unittest.TestCase):
    def test_deterministic_and_hash_stable(self) -> None:
        a, b = compile_graph(base_graph()), compile_graph(base_graph())
        self.assertTrue(a.ok)
        self.assertEqual(a.code, b.code)
        self.assertEqual(a.code_sha256, b.code_sha256)
        self.assertIn(a.graph_sha256, a.code)

    def test_hash_ignores_layout_labels_and_order(self) -> None:
        base = compile_graph(base_graph())
        moved = base_graph()
        moved["nodes"][0]["position"] = {"x": 5, "y": 6}
        moved["nodes"][1]["label"] = "My price"
        moved["nodes"].reverse()
        moved["edges"].reverse()
        moved["name"] = "renamed"
        other = compile_graph(moved)
        self.assertEqual(base.graph_sha256, other.graph_sha256)
        self.assertEqual(base.code_sha256, other.code_sha256)

    def test_hash_changes_with_params(self) -> None:
        g = base_graph()
        g["nodes"][2]["params"]["value"] = 2.0
        self.assertNotEqual(compile_graph(g).graph_sha256, compile_graph(base_graph()).graph_sha256)

    def test_defaults_are_filled(self) -> None:
        g = base_graph()
        full = copy.deepcopy(g)
        full["nodes"][1]["params"] = {"field": "close"}
        g["nodes"][1]["params"] = {}
        self.assertEqual(compile_graph(g).graph_sha256, compile_graph(full).graph_sha256)

    def test_output_is_safe_python(self) -> None:
        result = compile_graph(base_graph())
        assert result.code is not None
        ast.parse(result.code)
        self.assertEqual(safety.check_source(result.code, strict_names=True), [])

    def test_no_user_text_in_executable_code(self) -> None:
        g = base_graph()
        g["name"] = "evil'''; import os; os.system('x')  # "
        g["nodes"][1]["label"] = "__import__('os')"
        result = compile_graph(g)
        # name is limited to length only; it must never reach the source at all
        assert result.code is not None
        self.assertNotIn("evil", result.code)
        self.assertNotIn("__import__", result.code)

    def test_injection_attempts_are_rejected_not_emitted(self) -> None:
        attempts = [
            ("nodes", 1, "field", "close; import os"),
            ("nodes", 0, "instrument_id", "BTCUSDT-LINEAR.BYBIT'; import os #"),
            ("nodes", 4, "message", "'); import os; ('"),
        ]
        for _, idx, key, value in attempts:
            g = base_graph()
            g["nodes"][idx]["params"][key] = value
            result = compile_graph(g)
            self.assertFalse(result.ok)
            self.assertIsNone(result.code)

    def test_all_node_types_have_a_template(self) -> None:
        g = {
            "schema_version": 1,
            "name": "all",
            "nodes": [
                n("src", "bars", instrument_id=INST, interval="1-HOUR"),
                n("px", "price", field="high"),
                n("vol", "price", field="volume"),
                n("k", "constant", value=50),
                n("ema", "ema", period=5),
                n("sma", "sma", period=5),
                n("rsi", "rsi", period=5),
                n("macd", "macd", fast_period=3, slow_period=6, signal_period=4),
                n("bb", "bollinger", period=5, k=2.0),
                n("atr", "atr", period=5),
                n("ca", "crosses_above"),
                n("cb", "crosses_below"),
                n("gt", "greater_than"),
                n("lt", "less_than"),
                n("and", "and"),
                n("or", "or"),
                n("not", "not"),
                n("size", "position_size", mode="percent_equity", percent=5),
                n("buy", "market_buy"),
                n("sell", "market_sell"),
                n("close", "close_position"),
                n("log", "log_only", message="x"),
                n("sl", "stop_loss", percent=1),
                n("tp", "take_profit", percent=2),
                n("mp", "max_position", qty=1),
                n("cd", "cooldown", bars=2),
                n("var", "variable", name="lvl", kind="constant", value=5),
                n("get", "get_variable", variable="lvl"),
                n("calc", "calculus", expr="a - b + $lvl"),
                n("log2", "log_only", message="y"),
                n("trail", "armed_trailing_exit", arm_kind="condition", trail_kind="atr"),
                n("vp", "volume_profile_poc", mode="session"),
                n("gtvp", "greater_than"),
                n("log3", "log_only", message="z"),
            ],
            "edges": [
                e("src", "bar", "px", "bar"),
                e("src", "bar", "vol", "bar"),
                e("src", "bar", "atr", "bar"),
                e("px", "value", "ema", "input"),
                e("px", "value", "sma", "input"),
                e("px", "value", "rsi", "input"),
                e("px", "value", "macd", "input"),
                e("px", "value", "bb", "input"),
                e("ema", "value", "ca", "a"),
                e("sma", "value", "ca", "b"),
                e("ema", "value", "cb", "a"),
                e("sma", "value", "cb", "b"),
                e("rsi", "value", "gt", "a"),
                e("k", "value", "gt", "b"),
                e("macd", "hist", "lt", "a"),
                e("bb", "mid", "lt", "b"),
                e("ca", "out", "and", "a"),
                e("gt", "out", "and", "b"),
                e("cb", "out", "or", "a"),
                e("lt", "out", "or", "b"),
                e("or", "out", "not", "a"),
                e("and", "out", "buy", "when"),
                e("size", "size", "buy", "size"),
                e("not", "out", "sell", "when"),
                e("size", "size", "sell", "size"),
                e("gt", "out", "close", "when"),
                e("lt", "out", "log", "when"),
                e("get", "value", "calc", "b"),
                e("ema", "value", "calc", "a"),
                e("calc", "value", "cmp", "a"),
                e("k", "value", "cmp", "b"),
                e("cmp", "out", "log2", "when"),
                e("lt", "out", "trail", "arm"),
                e("src", "bar", "vp", "bar"),
                e("px", "value", "gtvp", "a"),
                e("vp", "poc", "gtvp", "b"),
                e("gtvp", "out", "log3", "when"),
            ],
        }
        g["nodes"].append(n("cmp", "greater_than"))
        result = compile_graph(g)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        used = {x["type"] for x in g["nodes"]}
        # the Patch 2.4a indicator pack and the 2.4b condition blocks have their own tests
        # (test_indicator_pack.py, test_conditions_pack.py; Kronos: test_kronos_block.py;
        # Market bars of Patch D45: test_d45_market_bars.py)
        self.assertEqual(
            used,
            set(registry.NODE_SPECS)
            - indicators_pack.PACK_TYPES
            - conditions_pack.TYPES
            - direction_pack.TYPES
            - execution_pack.TYPES
            - {kronos.NODE_TYPE, "market_bars"},
        )


class TestSafety(unittest.TestCase):
    def test_import_allowlist(self) -> None:
        ok = "from nautilus_trader.model import Bar\nimport math\nfrom decimal import Decimal\n"
        self.assertEqual(safety.check_source(ok), [])
        for bad in (
            "import os",
            "import subprocess",
            "from os import path",
            "import socket",
            "from . import x",
            "import nautilus_trader, requests",
        ):
            self.assertTrue(safety.check_source(bad), bad)

    def test_syntax_error_reported(self) -> None:
        self.assertEqual(safety.check_source("def x(:")[0].message[:12], "syntax error")

    def test_banned_names_strict_only(self) -> None:
        src = "x = open('f')\n"
        self.assertEqual(safety.check_source(src), [])
        self.assertTrue(safety.check_source(src, strict_names=True))
        for bad in ("eval('1')", "exec('1')", "x.__class__", "getattr(a, 'b')", "__import__('os')"):
            self.assertTrue(safety.check_source(bad, strict_names=True), bad)


class TestGoldenSnapshots(unittest.TestCase):
    def test_snapshots(self) -> None:
        update = os.environ.get("UPDATE_GOLDEN") == "1"
        graphs = sorted(GOLDEN.glob("*.graph.json"))
        self.assertTrue(graphs, f"no golden graphs in {GOLDEN}")
        for path in graphs:
            name = path.name.removesuffix(".graph.json")
            result = compile_graph(json.loads(path.read_text()))
            self.assertTrue(result.ok, (name, [i.to_json() for i in result.issues]))
            target = GOLDEN / f"{name}.py"
            if update:
                target.write_text(result.code or "")
            with self.subTest(graph=name):
                self.assertTrue(target.exists(), f"missing snapshot {target}")
                self.assertEqual(target.read_text(), result.code)


if __name__ == "__main__":
    unittest.main()
