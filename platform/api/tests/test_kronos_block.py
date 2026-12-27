"""
Patch 5.3, the compiler side of the Kronos forecast block (compiler v26): the registry entry, validation,
the generated module (constants, state, methods, the per-bar snippet), the multi-timeframe rule, the
telemetry classes, safety, determinism and the palette fixture.
"""

from __future__ import annotations

import ast
import json
import os
import unittest
from pathlib import Path
from typing import Any

from platform_api.compiler import analyze, codegen, compile_graph, kronos, registry, safety

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
FIXTURE = next(
    (
        p
        for p in (
            Path(os.environ.get("NODES_FIXTURE", "/srv/web_e2e_fixtures/nodes.json")),
            Path(__file__).resolve().parents[2] / "web" / "e2e" / "fixtures" / "nodes.json",
        )
        if p.exists()
    ),
    Path("/srv/web_e2e_fixtures/nodes.json"),
)
INST = "BTCUSDT-LINEAR.BYBIT"


def n(node_id: str, node_type: str, **params: object) -> dict:
    return {"id": node_id, "type": node_type, "params": params}


def e(src: str, sp: str, dst: str, dp: str) -> dict:
    return {"source": src, "source_port": sp, "target": dst, "target_port": dp}


def golden(name: str) -> dict:
    return json.loads((GOLDEN / f"{name}.graph.json").read_text())


def graph(
    kr: dict[str, Any] | None = None, bars: dict[str, Any] | None = None, port: str = "bar"
) -> dict:
    return {
        "schema_version": 1,
        "name": "kronos",
        "nodes": [
            n("src", "bars", instrument_id=INST, interval="1-MINUTE", **(bars or {})),
            n("px", "price", field="close"),
            n("kr", "kronos_forecast", **(kr or {})),
            n("gt", "greater_than"),
            n("size", "position_size", mode="fixed_qty", qty=0.01),
            n("buy", "market_buy"),
        ],
        "edges": [
            e("src", port, "kr", "bar"),
            e("src", "bar", "px", "bar"),
            e("kr", "close", "gt", "a"),
            e("px", "value", "gt", "b"),
            e("gt", "out", "buy", "when"),
            e("size", "size", "buy", "size"),
        ],
    }


def errors(g: dict) -> list[str]:
    return [i.code for i in analyze(g).issues if i.severity == "error"]


class TestSpec(unittest.TestCase):
    def test_the_block_is_in_the_palette(self) -> None:
        spec = registry.NODE_SPECS[kronos.NODE_TYPE]
        self.assertEqual((spec.category, spec.label), ("indicator", "Kronos forecast"))
        self.assertEqual([p.name for p in spec.inputs], ["bar"])
        self.assertEqual(spec.inputs[0].type, "bar")
        self.assertEqual(
            [(p.name, p.type) for p in spec.outputs],
            [
                ("close", "series"),
                ("high", "series"),
                ("low", "series"),
                ("pct", "series"),
                ("spread", "series"),
                ("fresh", "bool"),
            ],
        )
        ranges = {p.name: (p.range or {}).get("kind") for p in spec.outputs}
        self.assertEqual(
            ranges,
            {
                "close": "price",
                "high": "price",
                "low": "price",
                "pct": None,
                "spread": "price_diff",
                "fresh": None,
            },
        )
        params = {p.name: p for p in spec.params}
        self.assertEqual(list(params), ["lookback", "horizon", "samples", "seed", "every_n"])
        self.assertEqual((params["lookback"].min, params["lookback"].max), (16, 512))
        self.assertEqual((params["every_n"].default, params["every_n"].min), (0, 0))
        self.assertIn("Settings default", params["every_n"].description)

    def test_the_palette_fixture_equals_the_catalog(self) -> None:
        if not FIXTURE.exists():
            self.skipTest("the web fixtures are not mounted")
        self.assertEqual(
            json.loads(FIXTURE.read_text()), json.loads(json.dumps(registry.catalog_json()))
        )


class TestValidation(unittest.TestCase):
    def test_the_defaults_compile(self) -> None:
        result = compile_graph(graph())
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        self.assertEqual(result.compiler_version, 30)
        row = result.info["kronos"][0]
        self.assertEqual(
            {k: row[k] for k in ("node_id", "lookback", "horizon", "samples", "seed", "every_n")},
            {
                "node_id": "kr",
                "lookback": 128,
                "horizon": 10,
                "samples": 1,
                "seed": 42,
                "every_n": 0,
            },
        )

    def test_bounds(self) -> None:
        for params in (
            {"lookback": 15},
            {"lookback": 513},
            {"horizon": 0},
            {"horizon": 257},
            {"samples": 0},
            {"samples": 17},
            {"seed": -1},
            {"seed": 2**31},
            {"every_n": -1},
            {"every_n": 1001},
            {"lookback": 128.5},
        ):
            with self.subTest(params=params):
                self.assertEqual(errors(graph(params))[:1], ["bad_param"])

    def test_lookback_plus_horizon_must_fit_the_context(self) -> None:
        self.assertEqual(errors(graph({"lookback": 500, "horizon": 13})), ["bad_param"])
        self.assertEqual(errors(graph({"lookback": 500, "horizon": 12})), [])
        message = [i.message for i in analyze(graph({"lookback": 512, "horizon": 1})).issues][0]
        self.assertIn("at most 512", message)

    def test_the_bar_input_is_required_and_typed(self) -> None:
        g = graph()
        g["edges"] = [x for x in g["edges"] if x["target"] != "kr"]
        self.assertIn("missing_input", errors(g))
        g = graph()
        g["edges"][0] = e("px", "value", "kr", "bar")  # a series into a bar port
        self.assertIn("type_mismatch", errors(g))

    def test_a_dollar_variable_is_not_accepted(self) -> None:
        g = graph({"lookback": "$n"})
        self.assertEqual(errors(g)[:1], ["bad_param"])

    def test_more_than_one_block_is_allowed(self) -> None:
        g = graph()
        g["nodes"] += [
            n("kr2", "kronos_forecast", lookback=64, horizon=5, every_n=3),
            n("lt", "less_than"),
            n("both", "and"),
        ]
        g["edges"] = [x for x in g["edges"] if x["target"] != "buy" or x["target_port"] == "size"]
        g["edges"] += [
            e("src", "bar", "kr2", "bar"),
            e("kr2", "low", "lt", "a"),
            e("px", "value", "lt", "b"),
            e("gt", "out", "both", "a"),
            e("lt", "out", "both", "b"),
            e("both", "out", "buy", "when"),
        ]
        result = compile_graph(g)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        self.assertEqual(sorted(r["node_id"] for r in result.info["kronos"]), ["kr", "kr2"])
        self.assertIn("self._kr_win = {2: [], 3: []}", result.code)

    def test_the_warm_up_covers_the_lookback(self) -> None:
        self.assertEqual(compile_graph(graph({"lookback": 200})).info["warmup_bars"], 200)
        self.assertEqual(compile_graph(graph({"lookback": 16})).info["warmup_bars"], 16)

    def test_a_multi_timeframe_block_may_read_any_timeframe(self) -> None:
        # Patch D44: it used to be refused (`mtf_bar_object`) on every port but the shortest timeframe's
        bars = {"interval_2": "5-MINUTE", "trigger_interval": "5-MINUTE"}
        for port in ("bar", "bar_2"):
            ok = compile_graph(graph(bars=bars, port=port))
            self.assertTrue(ok.ok, [i.to_json() for i in ok.issues])
            self.assertNotIn("mtf_bar_object", errors(graph(bars=bars, port=port)))
        self.assertTrue(compile_graph(golden("kronos_mtf")).ok)

    def test_an_unused_block_is_a_warning_and_emits_nothing(self) -> None:
        g = graph()
        g["nodes"].append(n("spare", "kronos_forecast"))
        g["edges"].append(e("src", "bar", "spare", "bar"))
        result = compile_graph(g)
        self.assertTrue(result.ok)
        self.assertIn("unused_node", [i.code for i in result.issues])
        self.assertEqual(len(result.info["kronos"]), 1)  # only the block that feeds an action


class TestGeneratedModule(unittest.TestCase):
    def setUp(self) -> None:
        self.result = compile_graph(golden("kronos_basic"))
        self.code = self.result.code or ""

    def test_constants_state_and_methods(self) -> None:
        self.assertIn("KRONOS = {2: (64, 10, 2, 7, 5)}", self.code)
        self.assertIn("COMPILER_VERSION = 30", self.code)
        for text in (
            "def kronos_set(self, feed, every: dict)",
            "def kronos_plan(self)",
            "def _kr_out(self, i: int, bar, live: bool)",
            "def _kr_warm_done(self)",
            "self._kr_win = {2: []}",
            "self._kr_started = {2: False}",
            "self._kr_bar_ns = int(self._bar_type.spec.get_interval_ns())",
            "self._kr_out(2, o1_bar, trade)",
            "self._kr_warm_done()",
        ):
            self.assertIn(text, self.code)

    def test_passes_the_import_allowlist_and_the_strict_scan(self) -> None:
        self.assertEqual(safety.check_source(self.code), [])
        self.assertEqual(safety.check_source(self.code, strict_names=True), [])
        tree = ast.parse(self.code)
        roots = {
            (node.module or "").split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        }
        self.assertLessEqual(roots, safety.ALLOWED_IMPORT_ROOTS)

    def test_the_module_never_talks_to_the_network_or_a_thread(self) -> None:
        for banned in (
            "urllib",
            "socket",
            "threading",
            "requests",
            "httpx",
            "Thread(",
            "subprocess",
        ):
            self.assertNotIn(banned, self.code)

    def test_deterministic_and_label_independent(self) -> None:
        again = compile_graph(golden("kronos_basic"))
        self.assertEqual(again.code_sha256, self.result.code_sha256)
        relabelled = golden("kronos_basic")
        relabelled["nodes"][2]["label"] = "My forecast"
        self.assertEqual(compile_graph(relabelled).code_sha256, self.result.code_sha256)
        changed = golden("kronos_basic")
        changed["nodes"][2]["params"]["seed"] = 8
        self.assertNotEqual(compile_graph(changed).code_sha256, self.result.code_sha256)

    def test_graphs_without_the_block_carry_none_of_it(self) -> None:
        plain = compile_graph(golden("ema_cross")).code or ""
        for text in ("KRONOS", "_kr_", "kronos_set", "kronos_plan"):
            self.assertNotIn(text, plain)
        self.assertIn("COMPILER_VERSION = 30", plain)

    def test_the_multi_timeframe_module_sets_the_live_flag(self) -> None:
        code = compile_graph(golden("kronos_mtf")).code or ""
        self.assertIn("self._kr_live = trade", code)
        self.assertIn("self._kr_out(2, o1_bar, self._kr_live)", code)
        single = compile_graph(golden("kronos_basic")).code or ""
        self.assertNotIn("self._kr_live = trade", single)

    def test_the_outputs_are_telemetry_blocks(self) -> None:
        rows = {r["k"]: r for r in _tele_blocks(self.code)}
        for port in ("close", "high", "low"):
            row = rows[f"2.{port}"]
            self.assertEqual((row["c"], row["p"], row["n"]), ("ind", "price", "kronos_forecast"))
        self.assertEqual((rows["2.spread"]["c"], rows["2.spread"]["p"]), ("ind", "osc"))
        self.assertEqual((rows["2.pct"]["c"], rows["2.pct"]["p"]), ("ind", "osc"))
        self.assertEqual((rows["2.fresh"]["c"], rows["2.fresh"]["p"]), ("cond", "osc"))
        self.assertIn("Kronos forecast (64,10) Predicted close", [r["l"] for r in rows.values()])

    def test_the_block_values_are_sent_each_bar(self) -> None:
        for port in ("close", "high", "low", "pct", "spread", "fresh"):
            self.assertIn(f"'2.{port}': o2_{port}", self.code)


def _tele_blocks(code: str) -> list[dict]:
    start = code.index("TELE_BLOCKS = (")
    end = code.index("\n)\n", start)
    return list(ast.literal_eval(code[start + len("TELE_BLOCKS = ") : end + 2]))


class TestRuntimeSettingsIntegration(unittest.TestCase):
    def test_goldens_are_registered_snapshots(self) -> None:
        for name in ("kronos_basic", "kronos_defaults", "kronos_mtf"):
            self.assertTrue((GOLDEN / f"{name}.py").exists(), name)
            self.assertTrue((GOLDEN / f"{name}.expected.json").exists(), name)
        self.assertEqual(codegen.COMPILER_VERSION, 30)


if __name__ == "__main__":
    unittest.main()
