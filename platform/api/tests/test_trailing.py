"""
Patch 2.3: the Armed Trailing Exit risk block in the compiler (registry, validation, code
generation), the pre-run tick warning (D2/D5 pre-flight).

The behaviour of the generated code is tested in the backtester image
(`platform/worker/tests/test_trailing_exit.py`: oracle goldens, hand-calculated series, properties).
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from typing import Any

from platform_api import catalog_ops, sizing_check
from platform_api.compiler import compile_graph, execution_pack, registry
from platform_api.compiler import graph as graphlib
from platform_api.compiler.codegen import COMPILER_VERSION

from .helpers import logged_in_env

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))


def golden(name: str = "ema_cross") -> dict[str, Any]:
    return json.loads((GOLDEN / f"{name}.graph.json").read_text())


def with_trail(name: str = "ema_cross", **params: Any) -> dict[str, Any]:
    g = golden(name)
    g["nodes"].append({"id": "trail", "type": "armed_trailing_exit", "params": params})
    return g


def codes(issues: list[graphlib.Issue], severity: str | None = None) -> list[str]:
    return [i.code for i in issues if severity is None or i.severity == severity]


def errors(raw: Any) -> list[str]:
    return [f"{i.code}: {i.message}" for i in graphlib.analyze(raw).errors]


def variable(name: str, kind: str = "constant", **params: Any) -> dict[str, Any]:
    return {"id": f"v_{name}", "type": "variable", "params": {"name": name, "kind": kind, **params}}


class TestRegistry(unittest.TestCase):
    def test_the_block_is_a_singleton_risk_guard_with_one_optional_signal(self) -> None:
        spec = registry.NODE_SPECS["armed_trailing_exit"]
        self.assertEqual((spec.category, spec.singleton), ("risk", True))
        self.assertEqual(
            [(p.name, p.type, p.required) for p in spec.inputs], [("arm", "bool", False)]
        )
        self.assertEqual(spec.outputs, ())
        # (Patches 2.4a / 2.4b append the indicator pack and the condition blocks after it: the last
        # risk block is the guard)
        guards = [
            n
            for n in registry.catalog_json()["nodes"]
            if n["category"] == "risk" and n["id"] not in execution_pack.TYPES  # Patch 2.4c-1
        ]
        self.assertEqual(guards[-1]["id"], "armed_trailing_exit")

    def test_parameter_defaults_are_valid_and_inactive_ones_are_hidden(self) -> None:
        spec = registry.NODE_SPECS["armed_trailing_exit"]
        a = graphlib.analyze(with_trail())
        self.assertTrue(a.ok, a.issues)
        params = a.params["trail"]
        self.assertEqual(set(params), {p.name for p in spec.params})
        shown = {
            p.name for p in spec.params if p.active({p2.name: p2.default for p2 in spec.params})
        }
        self.assertEqual(
            shown,
            {
                "arm_kind",
                "arm_profit_pct",
                "trail_kind",
                "trail_percent",
                "tighten_1_profit",
                "tighten_1_trail",
                "tighten_2_profit",
                "tighten_2_trail",
                "exit_percent",
            },
        )

    def test_inactive_parameters_do_not_change_the_graph_hash(self) -> None:
        a = compile_graph(with_trail(arm_kind="profit_pct", arm_level=123.0, atr_mult=7.0))
        b = compile_graph(with_trail(arm_kind="profit_pct"))
        self.assertTrue(a.ok and b.ok)
        self.assertEqual(a.graph_sha256, b.graph_sha256)
        self.assertEqual(a.code_sha256, b.code_sha256)


class TestValidation(unittest.TestCase):
    def test_two_trailing_blocks_are_rejected(self) -> None:
        g = with_trail()
        g["nodes"].append({"id": "trail2", "type": "armed_trailing_exit", "params": {}})
        got = graphlib.analyze(g)
        self.assertEqual(codes(got.errors), ["duplicate_singleton"])
        self.assertEqual(got.errors[0].node_id, "trail2")

    def test_bad_parameters_are_rejected_with_the_node(self) -> None:
        cases = {
            "arm_kind": "sometimes",
            "trail_kind": "tick",
            "arm_profit_pct": 0,
            "trail_percent": 100,
            "exit_percent": 0.5,
            "tighten_1_profit": -1,
        }
        for name, value in cases.items():
            params = {name: value}
            if name == "arm_profit_pct":
                params["arm_kind"] = "profit_pct"
            got = graphlib.analyze(with_trail(**params))
            self.assertTrue(got.errors, (name, value))
            self.assertTrue(all(i.node_id == "trail" for i in got.errors), got.errors)
            self.assertIn(name, got.errors[0].message)
        for name, value in (
            ("exit_percent", 100.5),
            ("trail_percent", 0.001),
            ("trail_percent", float("nan")),
            ("atr_period", 1),
            ("atr_mult", 51),
            ("tighten_2_trail", -0.1),
            ("trail_percent", True),
            ("nope", 1),
        ):
            params = {"trail_kind": "atr"} if name.startswith("atr") else {}
            self.assertTrue(errors(with_trail(**{**params, name: value})), (name, value))

    def test_the_condition_kind_needs_a_wired_signal(self) -> None:
        got = errors(with_trail(arm_kind="condition"))
        self.assertEqual(len(got), 1)
        self.assertIn("missing_input", got[0])
        wired = with_trail(arm_kind="condition")
        wired["edges"].append(
            {"source": "up", "source_port": "out", "target": "trail", "target_port": "arm"}
        )
        a = graphlib.analyze(wired)
        self.assertTrue(a.ok, a.issues)
        # wiring it with another kind is allowed but flagged: the signal is ignored
        other = with_trail(arm_kind="profit_pct")
        other["edges"].append(
            {"source": "up", "source_port": "out", "target": "trail", "target_port": "arm"}
        )
        b = graphlib.analyze(other)
        self.assertTrue(b.ok)
        self.assertEqual(codes(b.issues, "warning"), ["unused_input"])
        # a series cannot drive the bool input
        bad = with_trail(arm_kind="condition")
        bad["edges"].append(
            {"source": "fast", "source_port": "value", "target": "trail", "target_port": "arm"}
        )
        self.assertIn("type_mismatch", codes(graphlib.analyze(bad).errors))

    def test_the_variable_kind_needs_a_variable(self) -> None:
        self.assertIn("arm_variable", errors(with_trail(arm_kind="variable"))[0])
        g = with_trail(arm_kind="variable", arm_variable="$flag")
        self.assertIn("unknown variable $flag", errors(g)[0])
        g["nodes"].append(variable("flag", "calculated", expr="max(0, close - open)"))
        a = graphlib.analyze(g)
        self.assertTrue(a.ok, a.issues)
        self.assertEqual(a.refs[("trail", "arm_variable")], "flag")

    def test_dynamic_arm_level_accepts_any_variable_but_distances_must_be_fixed(self) -> None:
        g = with_trail(arm_kind="price_level", arm_level="$lvl")
        g["nodes"].append(variable("lvl", "calculated", expr="entry_price * 1.01"))
        self.assertTrue(graphlib.analyze(g).ok)
        # a distance is fixed when the strategy starts: constant or input only
        g = with_trail(trail_percent="$d")
        g["nodes"].append(variable("d", "calculated", expr="close / 1000"))
        got = errors(g)
        self.assertEqual(len(got), 1)
        self.assertIn("var_not_static", got[0])

    def test_variable_distance_bounds(self) -> None:
        # a constant outside the parameter range is an error, an input is narrowed to it
        g = with_trail(trail_percent="$d")
        g["nodes"].append(variable("d", value=150.0))
        self.assertIn("var_range", errors(g)[0])
        g = with_trail(trail_percent="$d")
        g["nodes"].append(variable("d", value=0.0))
        self.assertIn("var_range", errors(g)[0])
        g = with_trail(trail_percent="$d")
        g["nodes"].append(variable("d", "input", value=0.5, min=0.0, max=1000.0))
        a = graphlib.analyze(g)
        self.assertTrue(a.ok, a.issues)
        (declared,) = a.info["inputs"]
        self.assertEqual((declared["min"], declared["max"]), (0.01, 99.0))
        # an input default outside the narrowed range is an error
        g = with_trail(trail_percent="$d")
        g["nodes"].append(variable("d", "input", value=120.0, min=0.0, max=1000.0))
        self.assertIn("var_range", errors(g)[0])
        # ATR period: whole number 2..200
        g = with_trail(trail_kind="atr", atr_period="$n")
        g["nodes"].append(variable("n", "input", value=14, min=-5, max=500))
        a = graphlib.analyze(g)
        (declared,) = a.info["inputs"]
        self.assertEqual(
            (declared["min"], declared["max"], declared["integer"]), (2.0, 200.0, True)
        )

    def test_tightening_steps_must_narrow_and_rise(self) -> None:
        ok = {"trail_percent": 1.0, "tighten_1_profit": 3.0, "tighten_1_trail": 0.5}
        self.assertTrue(graphlib.analyze(with_trail(**ok)).ok)
        cases = [
            {**ok, "tighten_1_trail": 1.0},  # not narrower
            {**ok, "tighten_1_trail": 2.0},
            {**ok, "tighten_1_trail": 0.0},  # a step needs a distance
            {**ok, "tighten_2_profit": 3.0, "tighten_2_trail": 0.2},  # step 2 not above step 1
            {**ok, "tighten_2_profit": 5.0, "tighten_2_trail": 0.5},  # not narrower than step 1
            {**ok, "tighten_2_profit": 5.0, "tighten_2_trail": 0.0},
        ]
        for params in cases:
            got = errors(with_trail(**params))
            self.assertTrue(got, params)
            self.assertTrue(all(g.startswith("bad_param") for g in got), got)
        two = {**ok, "tighten_2_profit": 5.0, "tighten_2_trail": 0.2}
        self.assertTrue(graphlib.analyze(with_trail(**two)).ok)
        # the same rules apply in the unit of each distance kind
        self.assertTrue(
            errors(
                with_trail(
                    trail_kind="absolute",
                    trail_absolute=50.0,
                    tighten_1_profit=1,
                    tighten_1_trail=60.0,
                )
            )
        )
        self.assertTrue(
            graphlib.analyze(
                with_trail(trail_kind="atr", atr_mult=3.0, tighten_1_profit=1, tighten_1_trail=1.5)
            ).ok
        )
        # a step with profit 0 is off and its distance is ignored
        self.assertTrue(graphlib.analyze(with_trail(tighten_1_profit=0, tighten_1_trail=50.0)).ok)

    def test_tightening_through_variables_is_checked_too(self) -> None:
        g = with_trail(trail_percent="$d", tighten_1_profit=2.0, tighten_1_trail=0.4)
        g["nodes"].append(variable("d", value=0.3))  # the base is now narrower than the step
        got = errors(g)
        self.assertEqual(len(got), 1)
        self.assertIn("must be narrower", got[0])
        g["nodes"][-1]["params"]["value"] = 0.9
        self.assertTrue(graphlib.analyze(g).ok)

    def test_partial_exit_without_a_stop_loss_is_flagged(self) -> None:
        a = graphlib.analyze(with_trail(exit_percent=50.0))
        self.assertTrue(a.ok)
        self.assertEqual(codes(a.issues, "warning"), ["partial_trail_unprotected"])
        g = with_trail(exit_percent=50.0)
        g["nodes"].append({"id": "sl", "type": "stop_loss", "params": {"percent": 2.0}})
        self.assertEqual(codes(graphlib.analyze(g).issues, "warning"), [])
        self.assertEqual(codes(graphlib.analyze(with_trail()).issues), [])

    def test_a_node_that_fails_its_parameter_checks_is_not_checked_twice(self) -> None:
        got = graphlib.analyze(with_trail(trail_percent=-1, tighten_1_profit=1, tighten_1_trail=2))
        self.assertEqual(codes(got.errors), ["bad_param"])


class TestCodegen(unittest.TestCase):
    def test_compiler_version(self) -> None:
        self.assertEqual(COMPILER_VERSION, 30)
        code = compile_graph(with_trail()).code or ""
        self.assertIn("COMPILER_VERSION = 30", code)
        self.assertIn("compiler v30", code)

    def test_graphs_without_the_block_get_no_trailing_code(self) -> None:
        checked = 0
        for path in sorted(GOLDEN.glob("*.graph.json")):
            if (
                path.name.startswith(("trail_", "rest_trail"))
                or path.name == "exec_partial.graph.json"
            ):
                continue  # (Patch 2.4c-1: Partial close % shares the trailing exit's partial exit path)
            code = compile_graph(json.loads(path.read_text())).code or ""
            for text in ("_trail", "trail_", "_exit_keep", "keep=", "Armed trailing"):
                self.assertNotIn(text, code, (path.name, text))
            self.assertIn("self._check_stops(bar)", code)
            self.assertIn("def _check_stops(self, bar: Bar) -> None:", code)
            self.assertIn("def _close(self, reason: str, price: float, limit", code)
            checked += 1
        self.assertGreaterEqual(checked, 12)

    def test_goldens_compile_to_their_snapshots(self) -> None:
        for path in sorted(GOLDEN.glob("trail_*.graph.json")):
            result = compile_graph(json.loads(path.read_text()))
            self.assertTrue(result.ok, (path.name, [i.to_json() for i in result.issues]))
            self.assertEqual(result.code, path.with_suffix("").with_suffix(".py").read_text())

    def test_every_kind_compiles_and_is_deterministic(self) -> None:
        kinds: list[dict[str, Any]] = []
        for arm in ({}, {"arm_kind": "price_level", "arm_level": 100.5}):
            for dist in (
                {},
                {"trail_kind": "absolute", "trail_absolute": 25.0},
                {"trail_kind": "atr", "atr_period": 10, "atr_mult": 2.5},
            ):
                kinds.append({**arm, **dist})
        for params in kinds:
            first, second = compile_graph(with_trail(**params)), compile_graph(with_trail(**params))
            self.assertTrue(first.ok, (params, [i.to_json() for i in first.issues]))
            self.assertEqual(first.code, second.code)
            assert first.code is not None
            compile(first.code, "<trail>", "exec")
        atr = compile_graph(with_trail(trail_kind="atr", atr_period=10)).code or ""
        self.assertIn("AverageTrueRange(10)", atr)
        self.assertIn("self._trail_atr.update_raw(", atr)
        self.assertNotIn("AverageTrueRange", compile_graph(with_trail()).code or "")

    def test_the_state_is_exposed_as_strategy_attributes(self) -> None:
        code = compile_graph(with_trail()).code or ""
        for attr in (
            "self.trail_armed",
            "self.trail_level",
            "self.trail_extreme",
            "self.trail_spent",
        ):
            self.assertIn(attr, code)

    def test_parameters_reach_the_code_as_validated_literals_or_variable_attributes(self) -> None:
        g = with_trail(
            trail_percent="$d", tighten_1_profit=2.0, tighten_1_trail=0.25, exit_percent=60.0
        )
        g["nodes"].append(variable("d", "input", value=0.5, min=0.3, max=1.0))
        result = compile_graph(g)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        code = result.code or ""
        self.assertRegex(code, r"self\._trail_value = self\._v\d+\n")
        self.assertIn("self._trail_steps = ((2.0, 0.25), (0.0, 0.0))", code)
        self.assertIn("self._trail_exit_pct = 60.0", code)
        # the input is declared for the Backtest form and Deploy wizard with the narrowed bounds
        self.assertEqual(
            [(i["name"], i["min"], i["max"]) for i in result.info["inputs"]], [("d", 0.3, 1.0)]
        )

    def test_the_arm_signal_and_arm_variables_are_passed_to_check_stops(self) -> None:
        g = with_trail(arm_kind="condition")
        g["edges"].append(
            {"source": "up", "source_port": "out", "target": "trail", "target_port": "arm"}
        )
        code = compile_graph(g).code or ""
        self.assertRegex(code, r"self\._check_stops\(bar, o\d+_out, None, None\)")
        g = with_trail(arm_kind="variable", arm_variable="$flag")
        g["nodes"].append(variable("flag", "calculated", expr="max(0, close - open)"))
        code = compile_graph(g).code or ""
        self.assertRegex(code, r"self\._check_stops\(bar, None, None, o\d+_value\)")
        g = with_trail(arm_kind="price_level", arm_level=101.25)
        self.assertIn("self._check_stops(bar, None, 101.25, None)", compile_graph(g).code or "")

    def test_user_text_never_reaches_the_code(self) -> None:
        g = with_trail(arm_kind="variable", arm_variable="$zzz_flag_name")
        g["nodes"].append(variable("zzz_flag_name", "calculated", expr="max(0, close - open)"))
        g["nodes"][-1]["id"] = "v1"  # node ids are written into comments, names and labels never
        g["nodes"][-1]["label"] = "SECRET label text"
        g["nodes"][0]["label"] = "another label"
        code = compile_graph(g).code or ""
        for text in ("zzz_flag_name", "SECRET", "another label"):
            self.assertNotIn(text, code)

    def test_warmup_counts_the_trailing_atr(self) -> None:
        plain = compile_graph(with_trail()).info["warmup_bars"]
        atr = compile_graph(with_trail(trail_kind="atr", atr_period=100)).info["warmup_bars"]
        self.assertEqual(plain, 31)
        self.assertEqual(atr, 100)  # an ATR(100) needs more history than the EMA(30) cross
        g = with_trail(trail_kind="atr", atr_period="$n")
        g["nodes"].append(variable("n", "input", value=14, min=2, max=150))
        self.assertEqual(compile_graph(g).info["warmup_bars"], 150)  # largest allowed value

    def test_a_graph_with_only_log_actions_still_compiles(self) -> None:
        g = with_trail()
        g["nodes"] = [n for n in g["nodes"] if n["type"] not in ("market_buy", "market_sell")]
        g["edges"] = [e for e in g["edges"] if e["target"] not in ("buy", "sell")]
        g["nodes"].append({"id": "lg", "type": "log_only", "params": {"message": "x"}})
        g["edges"].append(
            {"source": "up", "source_port": "out", "target": "lg", "target_port": "when"}
        )
        self.assertTrue(compile_graph(g).ok)


def spec(**kw: object) -> dict[str, Any]:
    base = {
        "instrument_id": "BTCUSDT-LINEAR.BYBIT",
        "size_increment": "0.001",
        "min_quantity": "0.001",
        "max_quantity": "1500",
        "min_notional": 5.0,
        "price_precision": 2,
        "price_increment": "0.10",
        "size_precision": 3,
        "multiplier": 1.0,
    }
    return {**base, **kw}


def trail_inputs(kind: str, *distances: float) -> dict[str, Any]:
    return {
        "sizes": [],
        "max_position": None,
        "instrument_id": "BTCUSDT-LINEAR.BYBIT",
        "interval": "1-MINUTE",
        "places_orders": True,
        "trail": {"node_id": "trail", "kind": kind, "distances": list(distances)},
    }


class TestPreflightWarning(unittest.TestCase):
    def check(self, inputs: dict[str, Any], sp: dict[str, Any] | None, price: float | None = None):
        return sizing_check.check_sizing(inputs, sp, price=price)

    def test_an_absolute_distance_below_one_tick_warns(self) -> None:
        got = self.check(trail_inputs("absolute", 0.05), spec())
        self.assertEqual([w["code"] for w in got], ["trail_below_tick"])
        self.assertEqual((got[0]["severity"], got[0]["node_id"]), ("warning", "trail"))
        self.assertIn("one tick of BTCUSDT (0.1)", got[0]["message"])
        self.assertEqual(self.check(trail_inputs("absolute", 0.1), spec()), [])  # exactly one tick
        self.assertEqual(self.check(trail_inputs("absolute", 5.0), spec()), [])

    def test_a_percent_distance_is_measured_at_the_latest_price(self) -> None:
        # 0.05 % of 100 = 0.05 < tick 0.1; the same % at 60,000 is 30 ticks
        self.assertEqual(
            [w["code"] for w in self.check(trail_inputs("percent", 0.05), spec(), 100.0)],
            ["trail_below_tick"],
        )
        self.assertEqual(self.check(trail_inputs("percent", 0.05), spec(), 60000.0), [])
        self.assertEqual(
            self.check(trail_inputs("percent", 0.05), spec()), []
        )  # no price: unchecked

    def test_the_tightest_step_counts(self) -> None:
        got = self.check(trail_inputs("absolute", 5.0, 2.0, 0.04), spec())
        self.assertEqual([w["code"] for w in got], ["trail_below_tick"])
        self.assertIn("0.04", got[0]["message"])

    def test_an_absolute_distance_not_below_the_price_warns(self) -> None:
        got = self.check(trail_inputs("absolute", 500.0), spec(), 100.0)
        self.assertEqual([w["code"] for w in got], ["trail_beyond_price"])
        self.assertEqual(self.check(trail_inputs("absolute", 50.0), spec(), 100.0), [])

    def test_the_adoption_warning_is_part_of_trailing_graphs_only(self) -> None:
        code = compile_graph(with_trail()).code or ""
        self.assertIn("Armed trailing exit: state is not persisted", code)
        self.assertIn("trigger (profit_pct)", code)

    def test_atr_distances_cannot_be_judged_before_the_run(self) -> None:
        self.assertEqual(self.check(trail_inputs("atr", 0.1), spec()), [])

    def test_the_tick_falls_back_to_the_price_precision(self) -> None:
        old = spec(price_precision=2)
        del old["price_increment"]
        self.assertEqual(
            [w["code"] for w in self.check(trail_inputs("absolute", 0.005), old)],
            ["trail_below_tick"],
        )
        self.assertEqual(self.check(trail_inputs("absolute", 0.01), old), [])
        self.assertEqual(
            self.check(trail_inputs("absolute", 0.01), spec(price_increment="0.5")) != [], True
        )

    def test_no_block_no_warning_and_no_instrument_no_warning(self) -> None:
        plain = trail_inputs("absolute", 0.05)
        plain["trail"] = None
        self.assertEqual(self.check(plain, spec()), [])
        self.assertEqual(
            [w["code"] for w in self.check(trail_inputs("absolute", 0.05), None)],
            ["sizing_unchecked"],
        )
        self.assertEqual(sizing_check.check_trail_distance(None, spec(), 1.0), [])

    def test_sizing_inputs_reads_the_block(self) -> None:
        got = sizing_check.sizing_inputs(
            with_trail(
                trail_kind="absolute", trail_absolute=0.05, tighten_1_profit=2, tighten_1_trail=0.02
            )
        )
        assert got is not None
        self.assertEqual(
            got["trail"], {"node_id": "trail", "kind": "absolute", "distances": [0.05, 0.02]}
        )
        self.assertIsNone(sizing_check.sizing_inputs(golden())["trail"])
        # an input variable uses the value of the request when given, else its default
        g = with_trail(trail_kind="absolute", trail_absolute="$d")
        g["nodes"].append(variable("d", "input", value=5.0, min=0.01, max=100.0))
        self.assertEqual(sizing_check.sizing_inputs(g)["trail"]["distances"], [5.0])  # type: ignore[index]
        self.assertEqual(sizing_check.sizing_inputs(g, {"d": 0.02})["trail"]["distances"], [0.02])  # type: ignore[index]


class TestPreflightEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        from platform_worker import fixtures

        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.sid = self.c.post(
            "/api/strategies",
            json={
                "name": "trail",
                "graph": with_trail(trail_kind="absolute", trail_absolute=0.05),
            },
            headers=self.env.mh,
        ).json()["id"]
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        btc = fixtures.make_instrument()
        cat.write_instruments([btc])
        cat.write_bars(fixtures.make_bars(btc, 50))

    def test_preflight_and_backtest_warn_about_a_trail_below_one_tick(self) -> None:
        body = {
            "source": "strategy",
            "strategy_id": self.sid,
            "start": "2025-10-01T00:00:00Z",
            "end": "2025-12-01T00:00:00Z",
        }
        r = self.c.post("/api/backtests/preflight", json=body, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([w["code"] for w in r.json()["warnings"]], ["trail_below_tick"])
        r = self.c.post("/api/backtests", json=body, headers=self.env.mh)
        self.assertEqual(r.status_code, 202, r.text)  # a warning never blocks
        self.assertEqual(
            [w["code"] for w in r.json()["warnings"]], ["trail_below_tick", "candle_holes"]
        )

    def test_the_deploy_check_has_the_same_warning(self) -> None:
        self.env.publish_node_status()
        self.env.set_mode("demo")
        body = {
            "strategy_id": self.sid,
            "environment": "demo",
            "instrument_id": "BTCUSDT-LINEAR.BYBIT",
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            "validate_only": True,
            "dry_run": True,
        }
        r = self.c.post("/api/deployments", json=body, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("trail_below_tick", [w["code"] for w in r.json()["sizing_warnings"]])

    def test_compile_endpoint_returns_the_new_block_issues(self) -> None:
        g = with_trail(arm_kind="condition")
        r = self.c.post("/api/compile", json={"graph": g}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertFalse(body["ok"])
        self.assertEqual(
            [(e["code"], e["node_id"], e["port"]) for e in body["errors"]],
            [("missing_input", "trail", "arm")],
        )
        g["nodes"].append({"id": "t2", "type": "armed_trailing_exit", "params": {}})
        body = self.c.post("/api/compile", json={"graph": g}, headers=self.env.mh).json()
        self.assertIn("duplicate_singleton", [e["code"] for e in body["errors"]])

    def test_the_node_catalog_lists_the_block(self) -> None:
        nodes = self.c.get("/api/nodes").json()["nodes"]
        (block,) = [n for n in nodes if n["id"] == "armed_trailing_exit"]
        self.assertTrue(block["singleton"])
        self.assertEqual([i["name"] for i in block["inputs"]], ["arm"])
        by_name = {p["name"]: p for p in block["params"]}
        self.assertEqual(
            by_name["arm_kind"]["choices"], ["profit_pct", "price_level", "condition", "variable"]
        )
        self.assertEqual(
            by_name["trail_kind"]["choices"], ["percent", "absolute", "atr", "profit_steps"]
        )
        self.assertEqual(by_name["arm_level"]["ref"], "dynamic")
        self.assertEqual(by_name["trail_percent"]["ref"], "static")
        self.assertEqual(by_name["trail_percent"]["show_if"], {"trail_kind": ["percent"]})


if __name__ == "__main__":
    unittest.main()
