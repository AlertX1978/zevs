"""
Patch D5: indicator value-scale ranges, validator scale warnings and the preflight price-scale check.
"""

from __future__ import annotations

import unittest

from platform_api import sizing_check
from platform_api.compiler import analyze, compile_graph, registry

INST = "BTCUSDT-LINEAR.BYBIT"


def n(node_id: str, node_type: str, **params: object) -> dict:
    return {"id": node_id, "type": node_type, "params": params}


def e(src: str, sp: str, dst: str, dp: str, eid: str | None = None) -> dict:
    edge = {"source": src, "source_port": sp, "target": dst, "target_port": dp}
    if eid:
        edge["id"] = eid
    return edge


def graph(nodes: list[dict], edges: list[dict]) -> dict:
    return {"schema_version": 1, "name": "t", "nodes": nodes, "edges": edges}


def rsi_vs(op: str, value: float, *, const_first: bool = False) -> dict:
    """
    RSI(14) <op> constant -> log_only, optionally with the constant on port A.
    """
    sa, sb = ("c", "rsi") if const_first else ("rsi", "c")
    return graph(
        [
            n("src", "bars", instrument_id=INST, interval="1-MINUTE"),
            n("px", "price", field="close"),
            n("rsi", "rsi", period=14),
            n("c", "constant", value=value),
            n("cond", op),
            n("log", "log_only", message="x"),
        ],
        [
            e("src", "bar", "px", "bar"),
            e("px", "value", "rsi", "input"),
            e(sa, "value", "cond", "a"),
            e(sb, "value", "cond", "b", "ec"),
            e("cond", "out", "log", "when"),
        ],
    )


def scale_warnings(raw: dict) -> list:
    result = analyze(raw)
    assert result.ok, [i.to_json() for i in result.issues]
    return [i for i in result.issues if i.code.startswith("scale_")]


class TestCatalogRanges(unittest.TestCase):
    def ranges(self) -> dict[tuple[str, str], dict | None]:
        out = {}
        for node in registry.catalog_json()["nodes"]:
            for port in node["outputs"]:
                out[(node["id"], port["name"])] = port.get("range")
        return out

    def test_ranges_exposed(self) -> None:
        r = self.ranges()
        self.assertEqual(r[("rsi", "value")], {"kind": "bounded", "min": 0, "max": 100})
        for key in [("ema", "value"), ("sma", "value"), ("bollinger", "upper"), ("price", "value")]:
            self.assertEqual(r[key], {"kind": "price"})
        for key in [("atr", "value"), ("macd", "macd"), ("macd", "signal"), ("macd", "hist")]:
            self.assertEqual(r[key], {"kind": "price_diff"})
        self.assertEqual(r[("constant", "value")], {"kind": "constant"})

    def test_ports_without_range_unchanged(self) -> None:
        r = self.ranges()
        self.assertNotIn(
            "range",
            next(n for n in registry.catalog_json()["nodes"] if n["id"] == "bars")["outputs"][0],
        )
        self.assertIsNone(r[("bars", "bar")])
        self.assertIsNone(r[("and", "out")])


class TestRsiScale(unittest.TestCase):
    def test_fraction_suggests_x100(self) -> None:
        got = scale_warnings(rsi_vs("less_than", 0.3))
        self.assertEqual([w.code for w in got], ["scale_mismatch"])
        w = got[0]
        self.assertEqual((w.severity, w.node_id, w.port, w.edge_id), ("warning", "cond", "b", "ec"))
        self.assertIn("did you mean 30?", w.message)

    def test_fraction_070(self) -> None:
        got = scale_warnings(rsi_vs("greater_than", 0.7))
        self.assertIn("did you mean 70?", got[0].message)

    def test_sensible_threshold_is_silent(self) -> None:
        for op in ("less_than", "greater_than", "crosses_above", "crosses_below"):
            self.assertEqual(scale_warnings(rsi_vs(op, 30)), [], op)
        self.assertEqual(scale_warnings(rsi_vs("less_than", 1.5)), [])  # outside (0,1]: plausible

    def test_out_of_range_direction_per_operator(self) -> None:
        cases = [
            # (op, constant, expected verdict word)
            ("greater_than", 150, "never"),
            ("greater_than", 100, "never"),
            ("greater_than", -5, "always"),
            ("less_than", 150, "always"),
            ("less_than", 0, "never"),
            ("less_than", -5, "never"),
            ("crosses_above", 150, "never"),
            ("crosses_above", -5, "never"),
            ("crosses_below", 150, "never"),
            ("crosses_below", 0, "never"),
        ]
        for op, c, word in cases:
            got = scale_warnings(rsi_vs(op, c))
            self.assertEqual([w.code for w in got], ["scale_out_of_range"], (op, c))
            self.assertIn(f"{word} true", got[0].message, (op, c))

    def test_boundaries_not_flagged_when_reachable(self) -> None:
        self.assertEqual(scale_warnings(rsi_vs("greater_than", 0)), [])  # RSI > 0 is possible
        self.assertEqual(scale_warnings(rsi_vs("less_than", 100)), [])
        self.assertEqual(scale_warnings(rsi_vs("crosses_above", 0)), [])
        self.assertEqual(scale_warnings(rsi_vs("crosses_below", 100)), [])

    def test_swapped_inputs_flip_direction(self) -> None:
        # 150 > RSI  ==  RSI < 150  -> always true;  150 < RSI -> never true
        got = scale_warnings(rsi_vs("greater_than", 150, const_first=True))
        self.assertIn("always true", got[0].message)
        self.assertEqual(got[0].port, "a")
        got = scale_warnings(rsi_vs("less_than", 150, const_first=True))
        self.assertIn("never true", got[0].message)
        # crosses_above(0.3, RSI) == RSI crosses below 0.3: in range, so only the suggestion
        got = scale_warnings(rsi_vs("crosses_above", 0.3, const_first=True))
        self.assertEqual([w.code for w in got], ["scale_mismatch"])
        # crosses_below(150, RSI) == RSI crosses above 150 -> never
        got = scale_warnings(rsi_vs("crosses_below", 150, const_first=True))
        self.assertIn("never true", got[0].message)

    def test_warnings_never_block_compilation(self) -> None:
        raw = rsi_vs("less_than", 0.3)
        self.assertTrue(analyze(raw).ok)
        self.assertTrue(compile_graph(raw).ok)

    def test_unused_condition_not_double_flagged(self) -> None:
        raw = rsi_vs("less_than", 0.3)
        raw["nodes"] = [x for x in raw["nodes"] if x["id"] != "log"]
        raw["edges"] = [x for x in raw["edges"] if x["target"] != "log"]
        raw["nodes"].append(n("log2", "log_only", message="y"))
        result = analyze(raw)
        self.assertEqual([i for i in result.issues if i.code.startswith("scale_")], [])

    def test_ema_of_rsi_inherits_bounded_range(self) -> None:
        raw = rsi_vs("less_than", 0.3)
        raw["nodes"].append(n("sm", "ema", period=5))
        raw["edges"] = [
            e("px", "value", "rsi", "input"),
            e("src", "bar", "px", "bar"),
            e("rsi", "value", "sm", "input"),
            e("sm", "value", "cond", "a"),
            e("c", "value", "cond", "b", "ec"),
            e("cond", "out", "log", "when"),
        ]
        got = scale_warnings(raw)
        self.assertEqual([w.code for w in got], ["scale_mismatch"])

    def test_volume_and_macd_are_not_scale_checked(self) -> None:
        raw = rsi_vs("greater_than", 5)
        raw["nodes"][1] = n("px", "price", field="volume")
        raw["nodes"][2] = n("rsi", "ema", period=5)
        self.assertEqual(analyze(raw).comparisons, [])
        macd = rsi_vs("greater_than", 5)
        macd["nodes"][2] = n("rsi", "macd")
        macd["edges"][2] = e("rsi", "macd", "cond", "a")
        result = analyze(macd)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        self.assertEqual(result.comparisons[0].kind["kind"], "price_diff")
        self.assertEqual([i for i in result.issues if i.code.startswith("scale_")], [])

    def test_bollinger_of_rsi_has_no_scale(self) -> None:
        raw = rsi_vs("greater_than", 0.3)
        raw["nodes"].append(n("bb", "bollinger", period=20, k=2.0))
        raw["edges"] = [
            e("src", "bar", "px", "bar"),
            e("px", "value", "rsi", "input"),
            e("rsi", "value", "bb", "input"),
            e("bb", "upper", "cond", "a"),
            e("c", "value", "cond", "b", "ec"),
            e("cond", "out", "log", "when"),
        ]
        result = analyze(raw)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        self.assertEqual(result.comparisons, [])

    def test_suggestion_only_when_sensible(self) -> None:
        self.assertNotIn("did you mean", scale_warnings(rsi_vs("less_than", 1.0))[0].message)
        self.assertNotIn("did you mean", scale_warnings(rsi_vs("less_than", 1e-7))[0].message)
        self.assertIn("did you mean 30?", scale_warnings(rsi_vs("less_than", 0.3))[0].message)


def two_rsi_graph() -> dict:
    """
    Two mis-scaled thresholds in one graph: BUY = RSI(11) < 0.25 AND cross-up; SELL = RSI > 0.75 OR cross-down.
    """
    return graph(
        [
            n("src", "bars", instrument_id=INST, interval="5-MINUTE"),
            n("px", "price", field="close"),
            n("rsi", "rsi", period=11),
            n("fast", "ema", period=13),
            n("slow", "sma", period=34),
            n("lo", "constant", value=0.25),
            n("hi", "constant", value=0.75),
            n("rsi_lo", "less_than"),
            n("rsi_hi", "greater_than"),
            n("up", "crosses_above"),
            n("down", "crosses_below"),
            n("buy_sig", "and"),
            n("sell_sig", "or"),
            n("size", "position_size", mode="fixed_qty", qty=0.001),
            n("buy", "market_buy"),
            n("sell", "market_sell"),
        ],
        [
            e("src", "bar", "px", "bar"),
            e("px", "value", "rsi", "input"),
            e("px", "value", "fast", "input"),
            e("px", "value", "slow", "input"),
            e("rsi", "value", "rsi_lo", "a"),
            e("lo", "value", "rsi_lo", "b"),
            e("rsi", "value", "rsi_hi", "a"),
            e("hi", "value", "rsi_hi", "b"),
            e("fast", "value", "up", "a"),
            e("slow", "value", "up", "b"),
            e("fast", "value", "down", "a"),
            e("slow", "value", "down", "b"),
            e("rsi_lo", "out", "buy_sig", "a"),
            e("up", "out", "buy_sig", "b"),
            e("rsi_hi", "out", "sell_sig", "a"),
            e("down", "out", "sell_sig", "b"),
            e("buy_sig", "out", "buy", "when"),
            e("size", "size", "buy", "size"),
            e("sell_sig", "out", "sell", "when"),
            e("size", "size", "sell", "size"),
        ],
    )


class TestUserGraph(unittest.TestCase):
    def test_exactly_two_rsi_warnings(self) -> None:
        result = analyze(two_rsi_graph())
        self.assertTrue(result.ok)
        warns = [i for i in result.issues if i.severity == "warning"]
        self.assertEqual(len(warns), 2, [w.to_json() for w in warns])
        self.assertEqual({w.code for w in warns}, {"scale_mismatch"})
        self.assertEqual({w.node_id for w in warns}, {"rsi_lo", "rsi_hi"})
        msgs = " | ".join(w.message for w in warns)
        self.assertIn("did you mean 25?", msgs)
        self.assertIn("did you mean 75?", msgs)

    def test_generated_code_independent_of_constants_scale_check(self) -> None:
        # the warnings are metadata only: compilation of the same graph is deterministic
        a, b = compile_graph(two_rsi_graph()), compile_graph(two_rsi_graph())
        self.assertTrue(a.ok)
        self.assertEqual(a.code, b.code)


def ema_vs(value: float, *, const_first: bool = False) -> dict:
    raw = rsi_vs("greater_than", value, const_first=const_first)
    raw["nodes"][2] = n("rsi", "ema", period=20)
    return raw


class TestPriceScale(unittest.TestCase):
    def inputs(self, raw: dict) -> dict:
        got = sizing_check.sizing_inputs(raw)
        assert got is not None
        return got

    def spec(self) -> dict:
        return {
            "instrument_id": INST,
            "size_increment": "0.001",
            "min_quantity": "0.001",
            "max_quantity": "100",
            "min_notional": 5.0,
        }

    def test_ema_vs_tiny_constant_warns(self) -> None:
        got = sizing_check.check_price_scale(self.inputs(ema_vs(5)), 76000.0)
        self.assertEqual([w["code"] for w in got], ["price_scale_mismatch"])
        self.assertEqual(got[0]["severity"], "warning")
        self.assertEqual(got[0]["node_id"], "cond")
        self.assertIn("EMA is compared with 5", got[0]["message"])
        self.assertIn("BTCUSDT trades ~76,000", got[0]["message"])

    def test_far_above_warns_and_boundaries_pass(self) -> None:
        self.assertEqual(
            len(sizing_check.check_price_scale(self.inputs(ema_vs(900000)), 76000.0)), 1
        )
        for ok in (7600.0, 70000.0, 760000.0):
            self.assertEqual(sizing_check.check_price_scale(self.inputs(ema_vs(ok)), 76000.0), [])

    def test_swapped_order_also_detected(self) -> None:
        got = sizing_check.check_price_scale(self.inputs(ema_vs(5, const_first=True)), 76000.0)
        self.assertEqual(len(got), 1)

    def test_no_catalog_price_skips_silently(self) -> None:
        self.assertEqual(sizing_check.check_price_scale(self.inputs(ema_vs(5)), None), [])
        self.assertEqual(sizing_check.check_price_scale(None, 76000.0), [])

    def test_rsi_comparison_is_not_a_price_comparison(self) -> None:
        self.assertEqual(self.inputs(rsi_vs("less_than", 0.3))["price_comparisons"], [])

    def test_atr_macd_skipped(self) -> None:
        raw = rsi_vs("greater_than", 0.001)
        raw["nodes"][2] = n("rsi", "atr", period=14)
        raw["edges"][1] = e("src", "bar", "rsi", "bar")
        self.assertEqual(self.inputs(raw)["price_comparisons"], [])

    def test_check_sizing_includes_it_only_with_a_definition(self) -> None:
        inputs = self.inputs(ema_vs(5))
        got = sizing_check.check_sizing(inputs, self.spec(), price=76000.0)
        self.assertIn("price_scale_mismatch", [w["code"] for w in got])
        got = sizing_check.check_sizing(inputs, None, price=76000.0)
        self.assertEqual([w["code"] for w in got], ["sizing_unchecked"])
        got = sizing_check.check_sizing(inputs, self.spec(), price=None)
        self.assertNotIn("price_scale_mismatch", [w["code"] for w in got])


if __name__ == "__main__":
    unittest.main()
