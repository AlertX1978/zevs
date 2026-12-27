"""
Patch 4.2 + 4.3 "Strategy telemetry", the COMPILER side: what every compiled module (v25 and later) carries.

The behaviour of the emitted code is tested on the real engine in
`platform/worker/tests/test_telemetry.py`; here the generated text itself is checked, for every golden
graph: the tables, the call site, the wrappers, and that nothing a user typed reaches the module.
"""

from __future__ import annotations

import ast
import json
import os
import re
import unittest
from pathlib import Path

from platform_api.compiler import codegen, telemetry
from platform_api.compiler import compile_graph as compile_
from platform_api.compiler.graph import analyze
from platform_api.compiler.registry import NODE_SPECS

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))


def modules():  # type: ignore[no-untyped-def]
    for path in sorted(GOLDEN.glob("*.graph.json")):
        graph = json.loads(path.read_text())
        result = compile_(graph)
        assert result.ok and result.code, path.name
        yield path.name, graph, result.code


def literal(code: str, name: str):  # type: ignore[no-untyped-def]
    tree = ast.parse(code)
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == name:
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found")


class TestVersion(unittest.TestCase):
    def test_compiler_version_is_25(self) -> None:
        self.assertEqual(codegen.COMPILER_VERSION, 30)

    def test_constants_are_the_documented_caps(self) -> None:
        self.assertEqual(telemetry.MAX_BYTES, 8192)
        self.assertEqual(telemetry.MIN_GAP_NS, 100_000_000)
        self.assertEqual(telemetry.META_EVERY, 120)
        code = next(modules())[2]
        for name, value in (
            ("TELE_MAX_BYTES", 8192),
            ("TELE_MIN_GAP_NS", 100_000_000),
            ("TELE_META_EVERY", 120),
            ("TELE_MAX_EVENTS", 20),
        ):
            self.assertEqual(literal(code, name), value)


class TestAssignedLocals(unittest.TestCase):
    def test_only_unconditional_assignments_count(self) -> None:
        lines = [
            "        o1_value = float(bar.close)",
            "        o2_a = o2_b = None",
            "        o3_x, o3_y = 1, 2",
            "        if o1_value:",
            "            o4_value = 1.0",  # inside an `if`: may be unbound
            "        o5_out = o1_value == 2",
            "        o9_value = self._x = 3",
            "    o6_value = 1",  # not at the function body's indent
        ]
        self.assertEqual(
            telemetry.assigned_top_level(lines),
            {"o1_value", "o2_a", "o2_b", "o3_x", "o3_y", "o5_out", "o9_value"},
        )


class TestEveryGolden(unittest.TestCase):
    def test_tables_match_the_generated_locals_and_the_call_site(self) -> None:
        seen = 0
        largest = 0
        for name, graph, code in modules():
            with self.subTest(graph=name):
                blocks = literal(code, "TELE_BLOCKS")
                actions = literal(code, "TELE_ACTIONS")
                json.dumps([blocks, actions])  # JSON-able as published
                self.assertLessEqual(len(blocks), telemetry.MAX_BLOCKS)
                keys = [b["k"] for b in blocks]
                self.assertEqual(len(keys), len(set(keys)))
                for block in blocks:
                    index, port = block["k"].split(".")
                    # the local the value is read from is assigned at the function body's top level
                    self.assertRegex(
                        code, rf"(?m)^        (?:o\d+_\w+ = )*o{index}_{port} = ", name
                    )
                    self.assertIn(block["c"], {"ind", "cond", "var", "src"})
                    self.assertIn(block["p"], {"price", "osc"})
                    self.assertRegex(block["l"], r"^[A-Za-z0-9 _.,:;()+=/-]{0,60}$")
                    for _port, source in block["o"]:
                        self.assertIn(source, keys)
                # the call site passes one value per table row and one flag per action
                match = re.search(
                    r"self\._tele_bar\(\n(.*?)\n\s+\)\n\s+except Exception", code, re.S
                )
                assert match is not None
                call = ast.parse("f(" + match.group(1).replace("\n", " ") + ")", mode="eval")
                values, flags = call.body.args[1], call.body.args[2]  # type: ignore[attr-defined]
                self.assertEqual(len(values.keys), len(blocks))  # type: ignore[attr-defined]
                self.assertEqual(len(flags.elts), len(actions))  # type: ignore[attr-defined]
                self.assertEqual([a["x"] for a in actions], list(range(len(actions))))
                # a meta message is far below the cap for these graphs, and always cut to fit anyway
                size = len(json.dumps({"b": blocks, "a": actions}, separators=(",", ":")))
                largest = max(largest, size)
                seen += 1
        self.assertGreater(seen, 90)
        self.assertLess(largest, 2 * telemetry.MAX_BYTES)

    def test_wrappers_keep_the_helpers_parameter_lists(self) -> None:
        for name, _graph, code in modules():
            with self.subTest(graph=name):
                tree = ast.parse(code)
                cls = next(
                    n
                    for n in tree.body
                    if isinstance(n, ast.ClassDef) and n.name == "GraphStrategy"
                )
                methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
                for wrapper in ("_enter", "_start_exit"):
                    core = methods[f"{wrapper}_core"]
                    self.assertEqual(
                        [a.arg for a in methods[wrapper].args.args], [a.arg for a in core.args.args]
                    )
                    self.assertEqual(
                        [ast.dump(d) for d in methods[wrapper].args.defaults],
                        [ast.dump(d) for d in core.args.defaults],
                    )
                for other in ("_partial_close", "_reverse", "_place_rest", "_cancel_orders"):
                    self.assertEqual(other in methods, f"{other}_core" in methods, other)
                for needed in (
                    "_tele_bar",
                    "_tele_ev",
                    "_tele_fail",
                    "_tele_pub",
                    "_tele_levels",
                    "_tele_skip",
                    "_tele_denied",
                    "_tele_enter_block",
                ):
                    self.assertIn(needed, methods)

    def test_only_the_documented_imports_and_no_new_names(self) -> None:
        for name, _graph, code in modules():
            with self.subTest(graph=name):
                tree = ast.parse(code)
                roots = {
                    (n.module or "").split(".")[0]
                    for n in ast.walk(tree)
                    if isinstance(n, ast.ImportFrom)
                }
                self.assertTrue(roots <= {"__future__", "decimal", "math", "nautilus_trader"})
                banned = {"json", "os", "sys", "time", "getattr", "setattr", "locals", "globals"}
                used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
                self.assertFalse(used & banned, used & banned)

    def test_call_site_is_guarded_and_swallowed(self) -> None:
        for name, _graph, code in modules():
            with self.subTest(graph=name):
                at = code.index("if trade and self._tele_on:")
                chunk = code[at : at + 20000]
                self.assertIn("try:\n                self._tele_bar(", chunk)
                self.assertIn("except Exception:\n                self._tele_fail()", chunk)
                # after the nodes were evaluated, before the `if not trade: return` of the actions
                self.assertLess(at, code.index("        if not trade:\n            return"))

    def test_user_labels_and_names_never_reach_the_module(self) -> None:
        path = GOLDEN / "ema_cross.graph.json"
        graph = json.loads(path.read_text())
        base = compile_(graph).code
        for node in graph["nodes"]:
            node["label"] = "evil'''; import os; os.system('x') #"
        graph["name"] = "also evil"
        self.assertEqual(compile_(graph).code, base)

    def test_blocks_are_the_nodes_outputs(self) -> None:
        code = (GOLDEN / "ema_cross.py").read_text()
        graph = json.loads((GOLDEN / "ema_cross.graph.json").read_text())
        analysis = analyze(graph)
        order = [n for n in analysis.order if n in analysis.used]
        types = {n.id: n.type for n in analysis.graph.nodes}  # type: ignore[union-attr]
        blocks = literal(code, "TELE_BLOCKS")
        for block in blocks:
            index, port = block["k"].split(".")
            spec = NODE_SPECS[types[order[int(index)]]]
            self.assertIn(port, {o.name for o in spec.outputs})
            self.assertEqual(block["n"], spec.type)


if __name__ == "__main__":
    unittest.main()
