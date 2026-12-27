"""
Patch 2.3b "Profit-scaled trail distance": `trail_kind = profit_steps` on the Armed Trailing Exit.

distance % = start_distance + floor((best profit % - start_profit %) / profit_step %) x
distance_step %, kept between min and max; below the start profit it is the start distance. The
best profit is the best price since arming against the entry, so the distance never shrinks back
when price retreats, and the trail level only ever moves in the trade's favour.

The generated code runs on the fake strategy of `test_live_exits.py` (a manual clock and plain
numbers); the backtest side is tested in the backtester image (`test_trailing_exit.py`).
"""

from __future__ import annotations

import json
import unittest
from typing import Any

from platform_api import sizing_check
from platform_api.compiler import compile_graph, registry
from platform_api.compiler import graph as graphlib

from .test_live_exits import GOLDEN, Rig, fresh_feed, graph
from .test_trailing import errors, variable, with_trail

# the block's default steps: 0.5 % at 1 % profit, +0.1 % for every +0.2 % profit, up to 2 % at 4 %
USER = {
    "trail_kind": "profit_steps",
    "ps_start_profit": 1.0,
    "ps_start_distance": 0.5,
    "ps_profit_step": 0.2,
    "ps_distance_step": 0.1,
    "ps_max_distance": 2.0,
}
TIGHTEN = {
    "trail_kind": "profit_steps",
    "ps_start_profit": 1.0,
    "ps_start_distance": 2.0,
    "ps_profit_step": 0.5,
    "ps_distance_step": -0.25,
    "ps_min_distance": 0.5,
    "ps_max_distance": 2.0,
}


def trail_params(**kw: Any) -> dict[str, Any]:
    return {"arm_kind": "profit_pct", "arm_profit_pct": 1.0, **USER, **kw}


def distance_pct(rig: Rig, profit: float, side: int = 1, entry: float = 100.0) -> float:
    """
    The distance (% of the best price) the generated code uses when the best profit is `profit` %.
    """
    extreme = entry * (1.0 + side * profit / 100.0)
    dist = rig.strategy._trail_distance(extreme, side, entry)
    assert dist is not None
    return dist / extreme * 100.0


class TestSchedule(unittest.TestCase):
    def rig(self, **kw: Any) -> Rig:
        rig = Rig(graph(trail=trail_params(**kw)))
        rig.position(1, 100.0)
        return rig

    def test_the_users_example_at_every_step_boundary(self) -> None:
        rig = self.rig()
        for k in range(16):  # 1.0, 1.2, ... 4.0
            profit = round(1.0 + 0.2 * k, 10)
            self.assertAlmostEqual(distance_pct(rig, profit), 0.5 + 0.1 * k, places=7, msg=profit)
        self.assertAlmostEqual(distance_pct(rig, 1.2), 0.6, places=7)
        self.assertAlmostEqual(distance_pct(rig, 1.4), 0.7, places=7)
        self.assertAlmostEqual(distance_pct(rig, 4.0), 2.0, places=7)

    def test_just_below_a_boundary_is_the_previous_step(self) -> None:
        rig = self.rig()
        for k in range(1, 16):
            profit = 1.0 + 0.2 * k - 0.01
            self.assertAlmostEqual(distance_pct(rig, profit), 0.5 + 0.1 * (k - 1), places=7)
        self.assertAlmostEqual(distance_pct(rig, 1.19), 0.5, places=7)
        self.assertAlmostEqual(distance_pct(rig, 1.39), 0.6, places=7)

    def test_below_the_start_profit_it_is_the_start_distance(self) -> None:
        rig = self.rig()
        for profit in (0.0, 0.3, 0.99, -2.0):
            self.assertAlmostEqual(distance_pct(rig, profit), 0.5, places=7)

    def test_above_the_max_it_is_clamped(self) -> None:
        rig = self.rig()
        for profit in (4.2, 5.0, 50.0):
            self.assertAlmostEqual(distance_pct(rig, profit), 2.0, places=7)

    def test_a_negative_step_tightens_down_to_the_min(self) -> None:
        rig = self.rig(**TIGHTEN)
        expected = {0.5: 2.0, 1.0: 2.0, 1.49: 2.0, 1.5: 1.75, 2.0: 1.5, 2.5: 1.25, 3.0: 1.0}
        for profit, want in expected.items():
            self.assertAlmostEqual(distance_pct(rig, profit), want, places=7, msg=profit)
        for profit in (4.0, 4.5, 9.0, 80.0):  # 0.5 is reached at 4.0 and clamped there
            self.assertAlmostEqual(distance_pct(rig, profit), 0.5, places=7, msg=profit)

    def test_a_short_uses_the_profit_of_the_short(self) -> None:
        rig = Rig(graph(trail=trail_params()))
        rig.position(-1, 100.0)
        for profit, want in {0.5: 0.5, 1.0: 0.5, 1.2: 0.6, 2.0: 1.0, 4.0: 2.0, 9.0: 2.0}.items():
            self.assertAlmostEqual(distance_pct(rig, profit, side=-1), want, places=7)

    def test_a_zero_step_is_a_fixed_distance(self) -> None:
        rig = self.rig(ps_distance_step=0.0)
        for profit in (0.0, 1.0, 3.0, 40.0):
            self.assertAlmostEqual(distance_pct(rig, profit), 0.5, places=7)

    def test_variables_feed_the_schedule(self) -> None:
        g = graph(
            trail=trail_params(ps_distance_step="$ds"),
            extra=[variable("ds", "input", value=0.2, min=0.0, max=5.0)],
        )
        rig = Rig(g)
        rig.position(1, 100.0)
        self.assertAlmostEqual(distance_pct(rig, 1.4), 0.9, places=7)  # 0.5 + 2 x 0.2


class TestValidation(unittest.TestCase):
    def test_the_users_example_and_the_defaults_are_valid(self) -> None:
        self.assertTrue(graphlib.analyze(with_trail(**USER)).ok)
        self.assertTrue(graphlib.analyze(with_trail(trail_kind="profit_steps")).ok)  # defaults
        self.assertTrue(graphlib.analyze(with_trail(**TIGHTEN)).ok)

    def test_bad_values_are_clear_errors_never_exceptions(self) -> None:
        cases = {
            "ps_profit_step": {"ps_profit_step": 0.0},
            "ps_start_distance": {"ps_start_distance": 0.0},
            "ps_start_profit": {"ps_start_profit": -1.0},
            "ps_max_distance": {"ps_max_distance": 0.3},  # below the start, positive step
            "ps_min_distance": {**TIGHTEN, "ps_min_distance": 2.5},  # above the start, negative
            "must not be above": {"ps_min_distance": 3.0, "ps_max_distance": 2.5},
        }
        for needle, extra in cases.items():
            got = errors(with_trail(**{**USER, **extra}))
            self.assertTrue(got, extra)
            self.assertTrue(any(needle in e for e in got), (needle, got))
            self.assertTrue(all(e.startswith("bad_param") for e in got), got)

    def test_garbage_is_a_bad_param_not_a_500(self) -> None:
        for key in ("ps_start_profit", "ps_start_distance", "ps_profit_step", "ps_distance_step"):
            for bad in ("abc", None, True, float("nan"), 1e400, [1], {"a": 1}):
                got = graphlib.analyze(with_trail(**{**USER, key: bad}))
                self.assertFalse(got.ok, (key, bad))
                self.assertTrue(all(i.code == "bad_param" for i in got.errors), (key, bad))

    def test_it_cannot_be_combined_with_the_tightening_steps(self) -> None:
        got = errors(with_trail(**USER, tighten_1_profit=3.0, tighten_1_trail=0.3))
        self.assertEqual(len(got), 1)
        self.assertIn("cannot be combined", got[0])
        self.assertIn("tighten_1_profit", got[0])
        got = errors(with_trail(**USER, tighten_2_profit=3.0))
        self.assertTrue(any("tighten_2_profit" in e for e in got), got)
        self.assertTrue(
            graphlib.analyze(with_trail(**USER, tighten_1_profit=0, tighten_2_profit=0)).ok
        )

    def test_the_tightening_steps_alone_still_work_as_before(self) -> None:
        ok = {"trail_percent": 1.0, "tighten_1_profit": 3.0, "tighten_1_trail": 0.5}
        self.assertTrue(graphlib.analyze(with_trail(**ok)).ok)
        self.assertTrue(errors(with_trail(**{**ok, "tighten_1_trail": 1.0})))
        # profit_steps parameters of another kind are ignored (and hidden)
        self.assertTrue(graphlib.analyze(with_trail(**ok, ps_profit_step=0.0)).ok)

    def test_variables_are_checked_after_they_are_resolved(self) -> None:
        g = with_trail(**{**USER, "ps_max_distance": "$mx"})
        g["nodes"].append(variable("mx", "input", value=0.3, min=0.0, max=50.0))
        got = errors(g)
        self.assertTrue(got)
        self.assertTrue(all("ps_max_distance" in e for e in got), got)
        g["nodes"][-1]["params"]["value"] = 3.0
        self.assertTrue(graphlib.analyze(g).ok)
        g = with_trail(**{**USER, "ps_profit_step": "$st"})
        g["nodes"].append(variable("st", "input", value=0.4, min=0.0, max=5000.0))
        a = graphlib.analyze(g)
        self.assertTrue(a.ok, a.issues)
        (declared,) = a.info["inputs"]
        self.assertEqual((declared["min"], declared["max"]), (0.01, 1000.0))

    def test_a_calculated_variable_is_refused_where_the_value_is_fixed_at_start(self) -> None:
        g = with_trail(**{**USER, "ps_max_distance": "$calc"})
        g["nodes"].append(variable("calc", "calculated", expr="1 + 1"))
        self.assertTrue(any(e.startswith("var_not_static") for e in errors(g)))

    def test_the_registry_explains_it_and_hides_the_fields_of_other_kinds(self) -> None:
        spec = registry.NODE_SPECS["armed_trailing_exit"]
        kind = next(p for p in spec.params if p.name == "trail_kind")
        self.assertIn("profit_steps", kind.choices)
        text = json.dumps(registry.catalog_json())
        for phrase in ("0.5 % at 1 %", "0.6 % at 1.2 %", "up to 2 % at 4 %", "never moves back"):
            self.assertIn(phrase, text)
        self.assertNotIn("UTC day", text.split('"armed_trailing_exit"')[1].split('"id"')[0])
        ps = [p for p in spec.params if p.name.startswith("ps_")]
        self.assertEqual(len(ps), 6)
        current = {p.name: p.default for p in spec.params}
        self.assertFalse(any(p.active(current) for p in ps))
        current["trail_kind"] = "profit_steps"
        self.assertTrue(all(p.active(current) for p in ps))
        by_name = {p.name: p for p in spec.params}
        self.assertFalse(by_name["trail_percent"].active(current))
        self.assertFalse(by_name["atr_mult"].active(current))


class TestCodegen(unittest.TestCase):
    def code(self, **kw: Any) -> str:
        result = compile_graph(with_trail(**kw))
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        assert result.code is not None
        compile(result.code, "<trail>", "exec")
        return result.code

    def test_only_a_profit_steps_graph_gets_the_new_code(self) -> None:
        new = self.code(**USER)
        self.assertIn("self._trail_ps = (1.0, 0.5, 0.2, 0.1, 0.01, 2.0)", new)
        self.assertNotIn("self._trail_steps", new)
        self.assertNotIn("self._trail_value", new)
        for kw in ({}, {"trail_kind": "absolute"}, {"trail_kind": "atr"}):
            old = self.code(**kw)
            self.assertNotIn("_trail_ps", old)
            self.assertNotIn("profit_steps", old)
            self.assertIn("self._trail_steps", old)

    def test_a_trailing_graph_keeps_its_hash_and_code(self) -> None:
        a = compile_graph(with_trail())
        b = compile_graph(with_trail(ps_max_distance=9.0, ps_profit_step=3.0))  # unused here
        self.assertEqual(a.graph_sha256, b.graph_sha256)
        self.assertEqual(a.code_sha256, b.code_sha256)
        c = compile_graph(with_trail(**USER))
        self.assertNotEqual(a.graph_sha256, c.graph_sha256)
        d = compile_graph(with_trail(**{**USER, "ps_max_distance": 3.0}))
        self.assertNotEqual(c.graph_sha256, d.graph_sha256)

    def test_the_older_trail_goldens_get_none_of_the_new_code(self) -> None:
        seen = 0
        for path in sorted(GOLDEN.glob("trail_*.graph.json")):
            code = compile_graph(json.loads(path.read_text())).code or ""
            if "profit_steps" in path.read_text():
                self.assertIn("_trail_ps", code, path.name)
            else:
                self.assertNotIn("_trail_ps", code, path.name)
                seen += 1
        self.assertGreaterEqual(seen, 10)

    def test_variables_reach_the_code_as_attributes(self) -> None:
        g = with_trail(**{**USER, "ps_distance_step": "$ds"})
        g["nodes"].append(variable("ds", "input", value=0.1, min=0.0, max=1.0))
        result = compile_graph(g)
        self.assertTrue(result.ok, result.issues)
        self.assertIn("self._trail_ps = (1.0, 0.5, 0.2, self.", result.code or "")

    def test_deterministic(self) -> None:
        self.assertEqual(self.code(**USER), self.code(**USER))

    def test_it_compiles_next_to_the_other_exit_blocks(self) -> None:
        for extra in (
            [{"id": "be", "type": "break_even_stop", "params": {}}],
            [{"id": "sl", "type": "stop_loss", "params": {"percent": 2.0}}],
            [{"id": "tp", "type": "take_profit", "params": {"percent": 9.0}}],
        ):
            g = with_trail(**USER, exit_percent=50.0)
            g["nodes"] += extra
            result = compile_graph(g)
            self.assertTrue(result.ok, [i.to_json() for i in result.issues])


class TestSizingWarning(unittest.TestCase):
    def spec(self) -> dict[str, Any]:
        return {"instrument_id": "BTCUSDT-LINEAR.BYBIT", "price_increment": "0.1"}

    def inputs(self, **kw: Any) -> dict[str, Any]:
        a = graphlib.analyze(with_trail(**kw))
        self.assertTrue(a.ok, a.issues)
        from platform_api import sizing_check as sc

        number = lambda nid, name: a.params[nid][name]  # noqa: E731
        return {"trail": sc._trail_inputs("trail", a.params["trail"], number)}

    def test_the_smallest_distance_is_judged_against_a_tick(self) -> None:
        # 0.01 % of 50 000 = 5 price units: no warning; the tightening floor 0.0001 % would warn
        ok = self.inputs(**TIGHTEN)
        self.assertEqual(sizing_check.check_trail_distance(ok, self.spec(), 50_000.0), [])
        tiny = self.inputs(**{**TIGHTEN, "ps_min_distance": 0.01, "ps_start_distance": 0.5})
        self.assertEqual(sizing_check.check_trail_distance(tiny, self.spec(), 50_000.0), [])
        warn = sizing_check.check_trail_distance(tiny, self.spec(), 20.0)  # 0.01 % of 20 = 0.002
        self.assertEqual([w["code"] for w in warn], ["trail_below_tick"])


class TestMarkPath(unittest.TestCase):
    """
    The live 1-second mark path: arm at 1 %, rising profit widens the distance, the level only rises.
    """

    def test_arms_at_one_percent_and_widens_while_the_level_never_moves_back(self) -> None:
        rig = Rig(graph(trail=trail_params()))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(100.9)
        rig.tick()
        self.assertFalse(rig.strategy.trail_armed)
        rig.mark(101.0)
        rig.tick()
        self.assertTrue(rig.strategy.trail_armed)
        self.assertAlmostEqual(rig.strategy.trail_level, 101.0 * (1 - 0.005))  # 0.5 % at 1 %
        previous = rig.strategy.trail_level
        distances: list[float] = []
        for px in (101.2, 101.4, 102.0, 103.0, 104.0, 105.0, 104.0, 105.5):
            rig.mark(px)
            rig.tick()
            level, best = rig.strategy.trail_level, rig.strategy.trail_extreme
            self.assertGreaterEqual(level, previous)  # never moves back
            previous = level
            distances.append((best - level) / best * 100.0)
        self.assertEqual(rig.exits(), [])
        self.assertAlmostEqual(rig.strategy.trail_extreme, 105.5)
        # 5.5 % profit: the distance is clamped at the 2 % maximum
        self.assertAlmostEqual(rig.strategy.trail_level, 105.5 * 0.98, places=7)
        self.assertGreater(distances[-1], distances[0])  # wider than at the first step
        rig.mark(103.5)  # 105.5 x 0.98 = 103.39: still above the level
        rig.tick()
        self.assertEqual(rig.exits(), [])
        rig.mark(103.3)  # below the level: the exit
        rig.tick()
        self.assertEqual(rig.exits(), ["trailing stop (mark 1 s)"])

    def test_a_widening_that_would_lower_the_level_leaves_it_where_it_was(self) -> None:
        # +1 % distance per +0.2 % profit: the first step widens a lot
        rig = Rig(graph(trail=trail_params(ps_distance_step=1.0, ps_max_distance=5.0)))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(101.0)
        rig.tick()
        armed_level = rig.strategy.trail_level
        self.assertAlmostEqual(armed_level, 101.0 * 0.995)
        rig.mark(101.2)  # profit 1.2 %: the distance would be 1.5 %, candidate 99.68 < 100.495
        rig.tick()
        self.assertAlmostEqual(rig.strategy.trail_extreme, 101.2)
        self.assertEqual(rig.strategy.trail_level, armed_level)
        rig.mark(100.6)  # above the held level: no exit
        rig.tick()
        self.assertEqual(rig.exits(), [])
        rig.mark(100.4)  # below the held level
        rig.tick()
        self.assertEqual(rig.exits(), ["trailing stop (mark 1 s)"])

    def test_the_distance_does_not_shrink_back_when_price_retreats(self) -> None:
        rig = Rig(graph(trail=trail_params()))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        for px in (101.0, 104.0):  # best profit 4 %: distance 2 %
            rig.mark(px)
            rig.tick()
        level = rig.strategy.trail_level
        self.assertAlmostEqual(level, 104.0 * 0.98)
        for px in (103.0, 102.5, 102.2):  # price retreats; the best (104) and the level stay
            rig.mark(px)
            rig.tick()
            self.assertAlmostEqual(rig.strategy.trail_extreme, 104.0)
            self.assertEqual(rig.strategy.trail_level, level)
        self.assertEqual(rig.exits(), [])

    def test_a_spike_before_arming_counts_as_profit_since_entry(self) -> None:
        # +3 % high, close +0.9 %: no arming; arms at a +1.0 % close. The best profit since ENTRY
        # is 3 % -> 0.5 + 10 x 0.1 = 1.5 % (not the 0.5 % of the arming close)
        rig = Rig(graph(trail=trail_params()))
        rig.position(1, 100.0)
        rig.bar(103.0, 100.5, 100.9)
        self.assertFalse(rig.strategy.trail_armed)
        rig.bar(101.2, 100.9, 101.0)
        self.assertTrue(rig.strategy.trail_armed)
        self.assertAlmostEqual(rig.strategy.trail_level, 101.0 * (1 - 0.015))
        self.assertAlmostEqual(rig.strategy.trail_extreme, 101.0)  # the level trails since arming
        # without the spike the distance is the start distance
        calm = Rig(graph(trail=trail_params()))
        calm.position(1, 100.0)
        calm.bar(101.0, 100.5, 100.9)
        calm.bar(101.0, 100.9, 101.0)
        self.assertAlmostEqual(calm.strategy.trail_level, 101.0 * (1 - 0.005))

    def test_a_spike_before_arming_short(self) -> None:
        rig = Rig(graph(trail=trail_params()))
        rig.position(-1, 100.0)
        rig.bar(99.5, 97.0, 99.1)
        self.assertFalse(rig.strategy.trail_armed)
        rig.bar(99.2, 98.8, 99.0)
        self.assertTrue(rig.strategy.trail_armed)
        self.assertAlmostEqual(rig.strategy.trail_level, 99.0 * (1 + 0.015))

    def test_the_mark_price_before_arming_counts_too(self) -> None:
        # a signal trigger arms on the bar close only; the marks before it are the best since entry
        rig = Rig(graph(trail=trail_params(arm_kind="condition"), signal=True))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        for px in (101.5, 103.0, 101.0):
            rig.mark(px)
            rig.tick()
        self.assertFalse(rig.strategy.trail_armed)
        rig.bar(101.2, 100.8, 101.0, True, None, None)  # the live mark owns the exits: mode 2
        self.assertTrue(rig.strategy.trail_armed)
        self.assertAlmostEqual(rig.strategy.trail_level, 101.0 * (1 - 0.015))
        # a new position starts again from nothing
        rig.box.positions = []
        rig.tick()
        rig.position(1, 100.0, opened=2)
        rig.mark(100.5)
        rig.tick()
        rig.bar(100.6, 100.4, 100.5, True, None, None)
        self.assertAlmostEqual(rig.strategy.trail_level, 100.5 * (1 - 0.005))

    def test_a_short(self) -> None:
        rig = Rig(graph(trail=trail_params()))
        rig.position(-1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(99.0)  # 1 % in profit: armed, 0.5 % distance
        rig.tick()
        self.assertTrue(rig.strategy.trail_armed)
        self.assertAlmostEqual(rig.strategy.trail_level, 99.0 * 1.005)
        previous = rig.strategy.trail_level
        for px in (98.8, 98.0, 96.0, 97.0):
            rig.mark(px)
            rig.tick()
            self.assertLessEqual(rig.strategy.trail_level, previous)  # a short's level only falls
            previous = rig.strategy.trail_level
        self.assertAlmostEqual(rig.strategy.trail_level, 96.0 * 1.02, places=7)
        rig.mark(98.1)  # above the level 97.92
        rig.tick()
        self.assertEqual(rig.exits(), ["trailing stop (mark 1 s)"])

    def test_the_bar_close_fallback_uses_the_same_schedule(self) -> None:
        rig = Rig(graph(trail=trail_params()))
        rig.position(1, 100.0)
        rig.bar(101.0, 100.0, 101.0)  # armed at the close (1 %)
        self.assertTrue(rig.strategy.trail_armed)
        self.assertAlmostEqual(rig.strategy.trail_level, 101.0 * 0.995)
        rig.bar(104.0, 102.5, 103.0)  # best 104 -> 4 % profit -> 2 % distance
        self.assertAlmostEqual(rig.strategy.trail_level, 104.0 * 0.98, places=7)
        rig.bar(103.5, 101.9, 102.0)  # the low 101.9 is below the level 101.92: exits
        self.assertEqual(len(rig.exits()), 1)

    def test_a_fixed_stop_loss_closer_than_the_trail_wins(self) -> None:
        rig = Rig(graph(sl=0.3, trail=trail_params(arm_profit_pct=0.5, ps_start_profit=0.5)))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        rig.mark(100.6)  # armed: level 100.6 x 0.995 = 100.097; the stop loss is at 99.7
        rig.tick()
        self.assertTrue(rig.strategy.trail_armed)
        rig.mark(100.0)  # below the trail level
        rig.tick()
        self.assertEqual(rig.exits(), ["trailing stop (mark 1 s)"])

    def test_a_partial_exit_fires_once_and_a_dry_run_never_raises(self) -> None:
        rig = Rig(graph(trail=trail_params(exit_percent=50.0), sl=3.0))
        rig.position(1, 100.0)
        fresh_feed(rig, 100.0)
        for px in (101.0, 103.0, 102.0, 100.9, 100.0):
            rig.mark(px)
            rig.tick()
        self.assertEqual(len(rig.exits()), 1)
        dry = Rig(graph(trail=trail_params()), enable_orders=False)
        dry.position(1, 100.0)
        fresh_feed(dry, 100.0)
        for px in (101.0, 103.0, 100.0):
            dry.mark(px)
            dry.tick()
        self.assertTrue(dry.strategy.trail_armed)


if __name__ == "__main__":
    unittest.main()
