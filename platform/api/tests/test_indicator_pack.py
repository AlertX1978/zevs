"""
Patch 2.4a "Indicator pack": 18 blocks wrapping NautilusTrader v2 native indicators.

Covers the registry entries (ports, params, D5 ranges), a compile test per block, `$name` parameters,
the warm-up estimate against the raw Nautilus indicators (bars until `initialized`), the cross-
parameter rule of the AMA, D5 scale warnings, the node import guard.
The value tests (generated strategy vs the raw indicators on a fixed bar fixture) and the golden
backtests run in the backtester image: `platform/worker/tests/test_indicator_pack.py`.
"""

from __future__ import annotations

import importlib.util
import json
import random
import re
import sys
import unittest
from pathlib import Path
from typing import Any

from nautilus_trader import indicators as nt

from platform_api.compiler import (
    analyze,
    codegen,
    compile_graph,
    indicators_pack,
    registry,
    safety,
)
from platform_api.compiler.registry import NODE_SPECS

INST = "BTCUSDT-LINEAR.BYBIT"


def n(node_id: str, node_type: str, **params: Any) -> dict:
    return {"id": node_id, "type": node_type, "params": params}


def e(src: str, sp: str, dst: str, dp: str) -> dict:
    return {"source": src, "source_port": sp, "target": dst, "target_port": dp}


def graph(nodes: list[dict], edges: list[dict]) -> dict:
    return {"schema_version": 1, "name": "t", "nodes": nodes, "edges": edges}


# ---- raw Nautilus indicators: an independent construction + feed per block ----------------------
def _hlc(i: Any, b: tuple) -> None:
    i.update_raw(b[1], b[2], b[3])


def _hl(i: Any, b: tuple) -> None:
    i.update_raw(b[1], b[2])


def _close(i: Any, b: tuple) -> None:
    i.update_raw(b[3])


# type -> (construct(params), feed(indicator, bar), [(output port, attribute)])
RAW: dict[str, tuple[Any, Any, list[tuple[str, str]]]] = {
    "stochastic": (
        lambda p: nt.Stochastics(p["period_k"], p["period_d"], p["slowing"]),
        _hlc,
        [("k", "value_k"), ("d", "value_d")],
    ),
    "cci": (
        lambda p: nt.CommodityChannelIndex(p["period"], p["scalar"]),
        _hlc,
        [("value", "value")],
    ),
    "roc": (lambda p: nt.RateOfChange(p["period"]), _close, [("value", "value")]),
    "aroon": (
        lambda p: nt.AroonOscillator(p["period"]),
        _hl,
        [("up", "aroon_up"), ("down", "aroon_down"), ("osc", "value")],
    ),
    "directional_movement": (
        lambda p: nt.DirectionalMovement(p["period"]),
        _hl,
        [("pos", "pos"), ("neg", "neg")],
    ),
    "keltner": (
        lambda p: nt.KeltnerChannel(p["period"], p["k"]),
        _hlc,
        [("upper", "upper"), ("middle", "middle"), ("lower", "lower")],
    ),
    "donchian": (
        lambda p: nt.DonchianChannel(p["period"]),
        _hl,
        [("upper", "upper"), ("middle", "middle"), ("lower", "lower")],
    ),
    "highest": (lambda p: nt.DonchianChannel(p["period"]), _hl, [("value", "upper")]),
    "lowest": (lambda p: nt.DonchianChannel(p["period"]), _hl, [("value", "lower")]),
    "vwap": (
        lambda p: nt.VolumeWeightedAveragePrice(),
        lambda i, b: i.update_raw((b[1] + b[2] + b[3]) / 3.0, b[4]),
        [("value", "value")],
    ),
    "obv": (
        lambda p: nt.OnBalanceVolume(),
        lambda i, b: i.update_raw(b[3], b[4]),
        [("value", "value")],
    ),
    "wma": (lambda p: nt.WeightedMovingAverage(p["period"]), _close, [("value", "value")]),
    "hma": (lambda p: nt.HullMovingAverage(p["period"]), _close, [("value", "value")]),
    "dema": (
        lambda p: nt.DoubleExponentialMovingAverage(p["period"]),
        _close,
        [("value", "value")],
    ),
    "ama": (
        lambda p: nt.AdaptiveMovingAverage(p["er_period"], p["fast_period"], p["slow_period"]),
        _close,
        [("value", "value")],
    ),
    "zscore": (lambda p: nt.ZScore(p["period"]), _close, [("value", "value")]),
    "efficiency_ratio": (lambda p: nt.EfficiencyRatio(p["period"]), _close, [("value", "value")]),
    "swings": (
        lambda p: nt.Swings(p["period"]),
        lambda i, b: i.update_raw(b[1], b[2], float(b[5])),
        [("high", "high_price"), ("low", "low_price")],
    ),
}

EXPECTED_TYPES = set(RAW)
# the Nautilus class each block wraps
EXPECTED_CLASS = {
    "stochastic": "Stochastics",
    "cci": "CommodityChannelIndex",
    "roc": "RateOfChange",
    "aroon": "AroonOscillator",
    "directional_movement": "DirectionalMovement",
    "keltner": "KeltnerChannel",
    "donchian": "DonchianChannel",
    "highest": "DonchianChannel",
    "lowest": "DonchianChannel",
    "vwap": "VolumeWeightedAveragePrice",
    "obv": "OnBalanceVolume",
    "wma": "WeightedMovingAverage",
    "hma": "HullMovingAverage",
    "dema": "DoubleExponentialMovingAverage",
    "ama": "AdaptiveMovingAverage",
    "zscore": "ZScore",
    "efficiency_ratio": "EfficiencyRatio",
    "swings": "Swings",
}
# D5 value scales per output port (None = unknown / unbounded)
PCT = {"kind": "bounded", "min": 0, "max": 100}
EXPECTED_RANGES: dict[tuple[str, str], dict | None] = {
    ("stochastic", "k"): PCT,
    ("stochastic", "d"): PCT,
    ("cci", "value"): None,
    ("roc", "value"): None,
    ("aroon", "up"): PCT,
    ("aroon", "down"): PCT,
    ("aroon", "osc"): {"kind": "bounded", "min": -100, "max": 100},
    ("directional_movement", "pos"): {"kind": "price_diff"},
    ("directional_movement", "neg"): {"kind": "price_diff"},
    ("keltner", "upper"): {"kind": "price"},
    ("keltner", "middle"): {"kind": "price"},
    ("keltner", "lower"): {"kind": "price"},
    ("donchian", "upper"): {"kind": "price"},
    ("donchian", "middle"): {"kind": "price"},
    ("donchian", "lower"): {"kind": "price"},
    ("highest", "value"): {"kind": "price"},
    ("lowest", "value"): {"kind": "price"},
    ("vwap", "value"): {"kind": "price"},
    ("obv", "value"): None,
    ("wma", "value"): {"kind": "price"},
    ("hma", "value"): {"kind": "price"},
    ("dema", "value"): {"kind": "price"},
    ("ama", "value"): {"kind": "price"},
    ("zscore", "value"): None,
    ("efficiency_ratio", "value"): {"kind": "bounded", "min": 0, "max": 1},
    ("swings", "high"): {"kind": "price"},
    ("swings", "low"): {"kind": "price"},
}


def fixture_bars(count: int = 400, seed: int = 11) -> list[tuple]:
    """
    (open, high, low, close, volume, ts_init) random-walk bars.
    """
    rng = random.Random(seed)
    bars, price = [], 100.0
    for k in range(count):
        o = price
        c = o + rng.uniform(-2.0, 2.0)
        h = max(o, c) + rng.uniform(0.0, 1.0)
        low = min(o, c) - rng.uniform(0.0, 1.0)
        bars.append((o, h, low, c, rng.uniform(10.0, 100.0), (k + 1) * 60_000_000_000))
        price = c
    return bars


def init_bars(ptype: str, params: dict[str, Any], bars: list[tuple]) -> int | None:
    """
    How many bars the raw Nautilus indicator needs until `initialized` (None: never in `bars`).
    """
    construct, feed, _ = RAW[ptype]
    ind = construct(params)
    for k, bar in enumerate(bars):
        feed(ind, bar)
        if ind.initialized:
            return k + 1
    return None


def defaults(ptype: str) -> dict[str, Any]:
    return {p.name: p.default for p in NODE_SPECS[ptype].params}


def block_graph(ptype: str, params: dict[str, Any] | None = None, **extra: Any) -> dict:
    """
    `bars` [-> price] -> block, the block's first output compared with the close, -> log_only.
    """
    spec = NODE_SPECS[ptype]
    nodes = [
        n("src", "bars", instrument_id=INST, interval="1-MINUTE"),
        n("px", "price", field="close"),
        n("blk", ptype, **(params or {})),
        n("cmp", "greater_than"),
        n("log", "log_only", message="x"),
    ]
    edges = [e("src", "bar", "px", "bar")]
    edges.append(
        e("src", "bar", "blk", "bar")
        if spec.inputs[0].type == "bar"
        else e("px", "value", "blk", "input")
    )
    edges += [
        e("blk", spec.outputs[0].name, "cmp", "a"),
        e("px", "value", "cmp", "b"),
        e("cmp", "out", "log", "when"),
    ]
    g = graph(nodes, edges)
    g.update(extra)
    return g


def attr_index(code: str) -> int:
    """
    The `self._i<N>` slot of the (only) indicator in a generated module.
    """
    found = re.findall(r"self\._i(\d+) = [A-Z]\w+\(", code)
    assert len(found) == 1, found
    return int(found[0])


def compile_ok(raw: dict) -> Any:
    result = compile_graph(raw)
    assert result.ok, [i.to_json() for i in result.issues]
    return result


class TestRegistry(unittest.TestCase):
    def test_exactly_the_approved_blocks_are_registered(self) -> None:
        # Patch 2.4a+ added "adx" (tested in test_adx_vwap_reset.py); the 18 of 2.4a are unchanged
        self.assertEqual(set(indicators_pack.PACK_TYPES), EXPECTED_TYPES | {"adx"})
        self.assertEqual(len(EXPECTED_TYPES), 18)
        for ptype in EXPECTED_TYPES:
            self.assertIn(ptype, NODE_SPECS)
            self.assertEqual(NODE_SPECS[ptype].category, "indicator")
            self.assertFalse(NODE_SPECS[ptype].singleton)
            self.assertEqual(indicators_pack.CLASSES[ptype], EXPECTED_CLASS[ptype])

    def test_the_six_original_indicators_are_unchanged_and_come_first(self) -> None:
        types = list(NODE_SPECS)
        for first, second in zip(
            ("ema", "sma", "rsi", "macd", "bollinger", "atr"), types[types.index("ema") :]
        ):
            self.assertEqual(first, second)
        self.assertEqual(NODE_SPECS["ema"].params[0].default, 20)
        self.assertEqual([p.name for p in NODE_SPECS["macd"].outputs], ["macd", "signal", "hist"])

    def test_every_nautilus_class_exists_in_the_installed_package(self) -> None:
        for cls in set(indicators_pack.CLASSES.values()):
            self.assertTrue(hasattr(nt, cls), cls)

    def test_ports_and_d5_ranges(self) -> None:
        for (ptype, port), expected in EXPECTED_RANGES.items():
            out = NODE_SPECS[ptype].output(port)
            self.assertIsNotNone(out, (ptype, port))
            assert out is not None
            self.assertEqual(out.type, "series")
            self.assertEqual(out.range, expected, (ptype, port))
        # every output is covered by the table, and every output of a block reads a real attribute
        for ptype in EXPECTED_TYPES:
            ports = [p.name for p in NODE_SPECS[ptype].outputs]
            self.assertEqual(ports, [pt for pt, _ in RAW[ptype][2]], ptype)
        bar_in = {"stochastic", "cci", "aroon", "directional_movement", "keltner", "donchian"}
        bar_in |= {"highest", "lowest", "vwap", "obv", "swings"}
        for ptype in EXPECTED_TYPES:
            ins = NODE_SPECS[ptype].inputs
            self.assertEqual(len(ins), 1, ptype)
            self.assertEqual(ins[0].type, "bar" if ptype in bar_in else "series", ptype)
            self.assertEqual(ins[0].name, "bar" if ptype in bar_in else "input", ptype)

    def test_params_have_defaults_ranges_and_static_variable_refs(self) -> None:
        for ptype in EXPECTED_TYPES:
            for p in NODE_SPECS[ptype].params:
                if p.type == "enum":  # the window of Highest / Lowest
                    self.assertIn(p.default, p.choices)
                    continue
                self.assertEqual(p.ref, "static", (ptype, p.name))  # $name works (Patch 2.1)
                self.assertIsNotNone(p.min, (ptype, p.name))
                self.assertIsNotNone(p.max, (ptype, p.name))
                assert p.min is not None and p.max is not None
                self.assertTrue(p.min <= p.default <= p.max, (ptype, p.name))
        self.assertEqual([p.name for p in NODE_SPECS["vwap"].params], ["reset"])  # Patch 2.4a+
        self.assertEqual(NODE_SPECS["obv"].params, ())
        self.assertEqual(
            [p.name for p in NODE_SPECS["stochastic"].params], ["period_k", "period_d", "slowing"]
        )

    def test_catalog_json_serves_the_blocks(self) -> None:
        cat = registry.catalog_json()
        by_id = {x["id"]: x for x in cat["nodes"]}
        for ptype in EXPECTED_TYPES:
            self.assertEqual(by_id[ptype]["category"], "indicator")
        self.assertEqual(by_id["aroon"]["outputs"][2]["range"]["min"], -100)
        self.assertEqual(by_id["efficiency_ratio"]["outputs"][0]["range"]["max"], 1)
        json.dumps(cat)


class TestCompile(unittest.TestCase):
    def test_each_block_compiles_with_defaults(self) -> None:
        for ptype in sorted(EXPECTED_TYPES):
            with self.subTest(block=ptype):
                result = compile_ok(block_graph(ptype))
                code = result.code
                cls = EXPECTED_CLASS[ptype]
                self.assertIn(f"    {cls},\n", code)  # the import list
                self.assertIn(f"= {cls}(", code)
                self.assertEqual(safety.check_source(code), [])
                self.assertIn(f"COMPILER_VERSION = {codegen.COMPILER_VERSION}", code)
                self.assertEqual(compile_ok(block_graph(ptype)).code_sha256, result.code_sha256)

    def test_constructor_arguments(self) -> None:
        expect = {
            "stochastic": "Stochastics(14, 3, 1)",
            "cci": "CommodityChannelIndex(20, 0.015)",
            "roc": "RateOfChange(10)",
            "aroon": "AroonOscillator(14)",
            "directional_movement": "DirectionalMovement(14)",
            "keltner": "KeltnerChannel(20, 2.0)",
            "donchian": "DonchianChannel(20)",
            "vwap": "VolumeWeightedAveragePrice()",
            "obv": "OnBalanceVolume()",
            "wma": "WeightedMovingAverage(20)",
            "hma": "HullMovingAverage(20)",
            "dema": "DoubleExponentialMovingAverage(20)",
            "ama": "AdaptiveMovingAverage(10, 2, 30)",
            "zscore": "ZScore(20)",
            "efficiency_ratio": "EfficiencyRatio(10)",
            "swings": "Swings(10)",
        }
        for ptype, text in expect.items():
            self.assertIn(f"= {text}\n", compile_ok(block_graph(ptype)).code, ptype)

    def test_highest_and_lowest_are_the_donchian_channel(self) -> None:
        hi = compile_ok(block_graph("highest", {"period": 7, "window": "including_current"})).code
        lo = compile_ok(block_graph("lowest", {"period": 7, "window": "including_current"})).code
        self.assertIn("= DonchianChannel(7)\n", hi)
        self.assertIn(f"float(self._i{attr_index(hi)}.upper)", hi)
        self.assertIn("= DonchianChannel(7)\n", lo)
        self.assertIn(f"float(self._i{attr_index(lo)}.lower)", lo)

    def test_previous_window_is_a_one_slot_lag_of_the_donchian_line(self) -> None:
        # Patch 2.4a review: `close > highest` must be able to fire, so the default window is the
        # N bars BEFORE the current bar (no indicator math: the Donchian value is delayed one bar)
        for ptype, attr in (("highest", "upper"), ("lowest", "lower")):
            code = compile_ok(block_graph(ptype, {"period": 7})).code
            k = attr_index(code)
            self.assertIn(f"self._l{k}: float | None = None", code)
            self.assertIn(f"= self._l{k}" + chr(10), code)
            self.assertIn(f"self._l{k} = float(self._i{k}.{attr}) if self._i{k}.initialized", code)
            same = compile_ok(block_graph(ptype, {"period": 7, "window": "including_current"})).code
            self.assertNotIn(f"self._l{k}", same)
        self.assertEqual(NODE_SPECS["highest"].param("window").default, "previous")
        self.assertEqual(compile_ok(block_graph("highest", {"period": 20})).info["warmup_bars"], 21)
        self.assertEqual(
            compile_ok(block_graph("highest", {"period": 20, "window": "including_current"})).info[
                "warmup_bars"
            ],
            20,
        )
        self.assertFalse(compile_graph(block_graph("highest", {"window": "next"})).ok)
        # donchian's description tells the same-bar story
        self.assertIn("never true", NODE_SPECS["donchian"].description)
        self.assertIn("never true", NODE_SPECS["highest"].description)

    def test_descriptions_state_the_traps(self) -> None:
        d = {t: NODE_SPECS[t].description for t in EXPECTED_TYPES}
        self.assertIn("not a session / daily VWAP", d["vwap"])
        self.assertIn("differ from a backtest", d["vwap"])
        self.assertIn("never with a constant", d["obv"])
        self.assertIn("+DI > -DI", d["directional_movement"])
        self.assertIn("actions of the strategy are blocked", d["swings"])

    def test_every_block_in_one_graph(self) -> None:
        # a graph with all 18 blocks (the golden `pack_all`) compiles and imports each class once
        golden = Path(__file__).resolve().parents[2] / "golden"
        if not golden.is_dir():
            golden = Path("/srv/golden")
        raw = json.loads((golden / "pack_all.graph.json").read_text())
        types = {x["type"] for x in raw["nodes"]}
        self.assertTrue(EXPECTED_TYPES <= types)
        code = compile_ok(raw).code
        for cls in set(EXPECTED_CLASS.values()):
            self.assertEqual(code.count(f"    {cls},\n"), 1, cls)

    def test_history_x_k_works_on_pack_outputs(self) -> None:
        # Patch 2.1/2.2 lookback on a channel line: close > highest[1]
        raw = block_graph("highest", {"period": 5, "window": "including_current"})
        raw["nodes"] = [x for x in raw["nodes"] if x["id"] != "cmp"] + [
            n("cmp", "calculus", expr="close > a[1]")
        ]
        raw["edges"] = [x for x in raw["edges"] if x["target"] != "cmp"] + [
            e("blk", "value", "cmp", "a")
        ]
        raw["edges"].append(e("cmp", "out", "log", "when"))
        raw["edges"] = [
            x for x in raw["edges"] if not (x["source"] == "cmp" and x["target"] == "log")
        ] + [e("cmp", "out", "log", "when")]
        result = compile_ok(raw)
        self.assertIn("self._h2_0", result.code)  # the one-bar history of the Highest output
        # Highest(5) ready after 5 bars, x[1] needs one more
        self.assertEqual(result.info["warmup_bars"], 6)

    def test_param_range_errors(self) -> None:
        bad = {
            "stochastic": {"period_k": 1},
            "cci": {"scalar": 0.0},
            "keltner": {"k": 0.0},
            "donchian": {"period": 1},
            "hma": {"period": 501},
            "ama": {"slow_period": 1},
            "zscore": {"period": 1.5},
            "efficiency_ratio": {"period": 0},
            "swings": {"period": 1},
        }
        for ptype, params in bad.items():
            with self.subTest(block=ptype):
                result = compile_graph(block_graph(ptype, params))
                self.assertFalse(result.ok)
                self.assertTrue(
                    any(i.severity == "error" and i.node_id == "blk" for i in result.issues)
                )

    def test_missing_input_is_reported(self) -> None:
        raw = block_graph("stochastic")
        raw["edges"] = [x for x in raw["edges"] if x["target"] != "blk"]
        result = compile_graph(raw)
        self.assertFalse(result.ok)
        self.assertIn("missing_input", [i.code for i in result.issues])

    def test_a_series_cannot_feed_a_bar_input_and_vice_versa(self) -> None:
        raw = block_graph("stochastic")
        raw["edges"] = [x for x in raw["edges"] if x["target"] != "blk"] + [
            e("px", "value", "blk", "bar")
        ]
        self.assertFalse(compile_graph(raw).ok)
        raw = block_graph("wma")
        raw["edges"] = [x for x in raw["edges"] if x["target"] != "blk"] + [
            e("src", "bar", "blk", "input")
        ]
        self.assertFalse(compile_graph(raw).ok)


class TestWarmup(unittest.TestCase):
    """
    WARMUP_BARS must cover the raw indicator: bars until it reports `initialized`.
    """

    BARS = fixture_bars(400)

    def check(self, ptype: str, params: dict[str, Any]) -> None:
        full = {**defaults(ptype), **params}
        need = init_bars(ptype, full, self.BARS)
        self.assertIsNotNone(need, (ptype, full))
        assert need is not None
        info = compile_ok(block_graph(ptype, params)).info
        # the comparison node adds nothing, so the estimate is exactly the indicator's own; the
        # 'previous' window of Highest / Lowest adds one bar (the one-slot lag)
        if full.get("window") == "previous":
            need += 1
        if ptype == "swings":
            self.assertGreaterEqual(info["warmup_bars"], need, (ptype, full))  # data dependent
        else:
            self.assertEqual(info["warmup_bars"], need, (ptype, full))

    def test_defaults(self) -> None:
        for ptype in sorted(EXPECTED_TYPES):
            with self.subTest(block=ptype):
                self.check(ptype, {})

    def test_every_period_of_every_block(self) -> None:
        for ptype in sorted(EXPECTED_TYPES):
            for p in NODE_SPECS[ptype].params:
                if p.type != "int":
                    continue
                for value in sorted({p.min, 3, 5, 8, 13, 21, 34, 50, 77}):
                    if value is None or not p.min <= value <= p.max:
                        continue
                    params: dict[str, Any] = {p.name: int(value)}
                    if ptype == "ama" and p.name == "fast_period":
                        params["slow_period"] = 120
                    if ptype == "ama" and p.name == "slow_period":
                        params["fast_period"] = 1
                    if ptype == "swings" and value >= 77:
                        continue  # a swing may need more than the 400 fixture bars
                    with self.subTest(block=ptype, **params):
                        self.check(ptype, params)

    def test_hma_estimate_for_every_period(self) -> None:
        for period in range(2, 201):
            info = compile_ok(block_graph("hma", {"period": period})).info
            self.assertEqual(
                info["warmup_bars"], init_bars("hma", {"period": period}, self.BARS), period
            )

    def test_longest_new_indicator_sets_warmup_bars(self) -> None:
        raw = block_graph("dema", {"period": 40})  # 79 bars
        raw["nodes"].append(n("s", "stochastic"))
        raw["nodes"].append(n("c2", "greater_than"))
        raw["nodes"].append(n("log2", "log_only", message="y"))
        raw["edges"] += [
            e("src", "bar", "s", "bar"),
            e("s", "k", "c2", "a"),
            e("px", "value", "c2", "b"),
            e("c2", "out", "log2", "when"),
        ]
        result = compile_ok(raw)
        self.assertEqual(result.info["warmup_bars"], 79)
        self.assertIn("WARMUP_BARS = 79\n", result.code)

    def test_input_variable_periods_count_at_their_largest_value(self) -> None:
        raw = block_graph("wma", {"period": "$len"})
        raw["nodes"].append(
            n("v", "variable", name="len", kind="input", value=10, min=2, max=60, integer=True)
        )
        self.assertEqual(compile_ok(raw).info["warmup_bars"], 60)

    def test_no_signal_before_initialized(self) -> None:
        # the strategy gates every action on `all(ind.initialized ...)` and the pack's indicators
        # are part of that list
        code = compile_ok(block_graph("stochastic", {"period_k": 20})).code
        self.assertIn("if not all(ind.initialized for ind in self._indicators):", code)
        self.assertIn(f"self._indicators = [self._i{attr_index(code)}]", code)
        for ptype in sorted(EXPECTED_TYPES):
            code = compile_ok(block_graph(ptype)).code
            self.assertIn("self._indicators = [self._i", code, ptype)
            self.assertIn(".initialized", code)


class TestVariables(unittest.TestCase):
    """
    Patch 2.1: every number parameter accepts a `$name` of a constant / input variable.
    """

    def with_variable(self, ptype: str, pname: str, value: float, kind: str = "constant") -> dict:
        raw = block_graph(ptype, {pname: "$v"})
        extra = {"min": 0.0001, "max": 1000.0} if kind == "input" else {}
        raw["nodes"].append(n("v", "variable", name="v", kind=kind, value=value, **extra))
        return raw

    def test_every_numeric_parameter_accepts_a_variable(self) -> None:
        for ptype in sorted(EXPECTED_TYPES):
            for p in NODE_SPECS[ptype].params:
                if p.type == "enum":
                    continue
                with self.subTest(block=ptype, param=p.name):
                    value = float(p.default)
                    if ptype == "ama" and p.name == "slow_period":
                        value = 40.0
                    raw = self.with_variable(ptype, p.name, value)
                    result = compile_ok(raw)
                    # the value is the same as the literal default, so the estimate is too
                    plain = compile_ok(
                        block_graph(
                            ptype,
                            {
                                p.name: p.default
                                if ptype != "ama" or p.name != "slow_period"
                                else 40
                            },
                        )
                    )
                    self.assertEqual(result.info["warmup_bars"], plain.info["warmup_bars"])
                    if p.type == "int":
                        self.assertIn("int(self._v", result.code)
                    else:
                        self.assertIn("self._v", result.code)
                    self.assertEqual(safety.check_source(result.code), [])

    def test_a_dynamic_variable_is_refused_for_a_static_parameter(self) -> None:
        raw = block_graph("stochastic", {"period_k": "$v"})
        raw["nodes"].append(n("v", "variable", name="v", kind="calculated", expr="close"))
        result = compile_graph(raw)
        self.assertFalse(result.ok)

    def test_variable_out_of_range_is_refused(self) -> None:
        self.assertFalse(compile_graph(self.with_variable("zscore", "period", 1.0)).ok)
        self.assertFalse(compile_graph(self.with_variable("keltner", "k", 11.0)).ok)

    def test_ama_fast_must_be_below_slow(self) -> None:
        self.assertFalse(
            compile_graph(block_graph("ama", {"fast_period": 30, "slow_period": 30})).ok
        )
        self.assertFalse(
            compile_graph(block_graph("ama", {"fast_period": 40, "slow_period": 30})).ok
        )
        self.assertTrue(
            compile_graph(block_graph("ama", {"fast_period": 29, "slow_period": 30})).ok
        )
        # through a variable
        raw = self.with_variable("ama", "fast_period", 50.0)  # slow stays 30
        result = compile_graph(raw)
        self.assertFalse(result.ok)
        self.assertIn("fast_period must be < slow_period", result.issues[0].message)
        # an input variable whose runtime value breaks the rule is re-checked in the module
        raw = self.with_variable("ama", "fast_period", 2.0, kind="input")
        code = compile_ok(raw).code
        self.assertIn("raise ValueError('ama: fast_period must be < slow_period')", code)

    def test_input_combination_is_rechecked(self) -> None:
        from platform_api.compiler.variables import check_input_combination

        raw = self.with_variable("ama", "fast_period", 2.0, kind="input")
        self.assertIsNone(check_input_combination(raw, {"v": 10.0}))
        message = check_input_combination(raw, {"v": 35.0})
        self.assertIsNotNone(message)
        assert message is not None
        self.assertIn("fast_period must be < slow_period", message)


class TestScale(unittest.TestCase):
    """
    Patch D5 for the pack: bounded outputs get threshold warnings, MAs follow their input.
    """

    def compared(self, ptype: str, port: str, op: str, value: float, **params: Any) -> list:
        raw = block_graph(ptype, params)
        spec = NODE_SPECS[ptype]
        raw["nodes"] = [x for x in raw["nodes"] if x["id"] not in ("cmp", "px")] + [
            n("px", "price", field="close"),
            n("c", "constant", value=value),
            n("cmp", op),
        ]
        raw["edges"] = [x for x in raw["edges"] if x["target"] not in ("cmp", "log")] + [
            e("blk", port, "cmp", "a"),
            e("c", "value", "cmp", "b"),
            e("cmp", "out", "log", "when"),
        ]
        if spec.inputs[0].type != "bar":
            self.assertIn(e("px", "value", "blk", "input"), raw["edges"])
        result = analyze(raw)
        self.assertTrue(result.ok, [i.to_json() for i in result.issues])
        return [i for i in result.issues if i.code.startswith("scale_")]

    def test_stochastic_fraction_is_flagged(self) -> None:
        got = self.compared("stochastic", "k", "less_than", 0.2)
        self.assertEqual([w.code for w in got], ["scale_mismatch"])
        self.assertIn("did you mean 20?", got[0].message)
        self.assertEqual(self.compared("stochastic", "d", "greater_than", 80), [])

    def test_warning_names_the_block_label(self) -> None:
        raw = block_graph("stochastic")
        raw["nodes"] = [x for x in raw["nodes"] if x["id"] != "cmp"] + [
            n("c", "constant", value=0.2),
            n("cmp", "less_than"),
        ]
        raw["edges"] = [x for x in raw["edges"] if x["target"] not in ("cmp", "log")] + [
            e("blk", "k", "cmp", "a"),
            e("c", "value", "cmp", "b"),
            e("cmp", "out", "log", "when"),
        ]
        got = [i for i in analyze(raw).issues if i.code.startswith("scale_")]
        self.assertIn("Stochastic is 0-100", got[0].message)
        self.assertNotIn("STOCHASTIC", got[0].message)

    def test_aroon_ranges(self) -> None:
        self.assertEqual(self.compared("aroon", "up", "greater_than", 70), [])
        self.assertEqual(self.compared("aroon", "osc", "less_than", -50), [])  # -100..100
        got = self.compared("aroon", "osc", "greater_than", 150)
        self.assertEqual([w.code for w in got], ["scale_out_of_range"])
        got = self.compared("aroon", "up", "less_than", -5)
        self.assertEqual([w.code for w in got], ["scale_out_of_range"])

    def test_efficiency_ratio_is_zero_to_one(self) -> None:
        self.assertEqual(self.compared("efficiency_ratio", "value", "greater_than", 0.3), [])
        got = self.compared("efficiency_ratio", "value", "greater_than", 30)
        self.assertEqual([w.code for w in got], ["scale_out_of_range"])
        self.assertIn("never true", got[0].message)

    def test_unbounded_outputs_have_no_scale(self) -> None:
        for ptype, port in (
            ("cci", "value"),
            ("roc", "value"),
            ("zscore", "value"),
            ("obv", "value"),
        ):
            self.assertEqual(self.compared(ptype, port, "greater_than", 150), [], ptype)

    def test_price_outputs_are_price_scaled(self) -> None:
        for ptype, port in (("vwap", "value"), ("keltner", "upper"), ("highest", "value")):
            raw = block_graph(ptype)
            result = analyze(raw)
            self.assertEqual(result.comparisons, [])  # compared with a price series, not a constant
        got = self.compared("donchian", "upper", "greater_than", 5)
        self.assertEqual(got, [])  # the sizing pre-flight (price_comparisons) judges price scale
        raw = block_graph("keltner")
        raw["nodes"] = [x for x in raw["nodes"] if x["id"] != "px"] + [
            n("px", "price", field="close")
        ]
        res = analyze(self._const(raw, "keltner", "upper", 5))
        self.assertEqual(res.comparisons[0].kind, {"kind": "price"})

    def _const(self, raw: dict, ptype: str, port: str, value: float) -> dict:
        raw["nodes"] = [x for x in raw["nodes"] if x["id"] != "cmp"] + [
            n("c", "constant", value=value),
            n("cmp", "greater_than"),
        ]
        raw["edges"] = [x for x in raw["edges"] if x["target"] not in ("cmp", "log")] + [
            e("blk", port, "cmp", "a"),
            e("c", "value", "cmp", "b"),
            e("cmp", "out", "log", "when"),
        ]
        return raw

    def test_moving_averages_follow_their_input_scale(self) -> None:
        for ptype in ("wma", "hma", "dema", "ama"):
            raw = block_graph(ptype)
            # RSI -> block -> compared with 0.3: WMA / AMA of an RSI are still 0-100; HMA / DEMA
            # overshoot a bounded input (HMA(9) of RSI(14) reaches -12..112), so no scale warning
            raw["nodes"] += [n("rsi", "rsi", period=14), n("c", "constant", value=0.3)]
            raw["edges"] = [
                e("src", "bar", "px", "bar"),
                e("px", "value", "rsi", "input"),
                e("rsi", "value", "blk", "input"),
                e("blk", "value", "cmp", "a"),
                e("c", "value", "cmp", "b"),
                e("cmp", "out", "log", "when"),
            ]
            raw["nodes"] = [x for x in raw["nodes"] if x["type"] != "bars"] + [
                n("src", "bars", instrument_id=INST, interval="1-MINUTE")
            ]
            result = analyze(raw)
            self.assertTrue(result.ok, (ptype, [i.to_json() for i in result.issues]))
            codes = [i.code for i in result.issues if i.code.startswith("scale_")]
            self.assertEqual(codes, ["scale_mismatch"] if ptype in ("wma", "ama") else [], ptype)
            if ptype in ("wma", "ama"):
                warn = next(i for i in result.issues if i.code.startswith("scale_"))
                self.assertIn(NODE_SPECS[ptype].label, warn.message)  # the label, not WMA/AMA caps
            # and of the close it is price-scaled
            raw2 = block_graph(ptype)
            self.assertEqual(analyze(raw2).comparisons, [], ptype)


class TestNodeGuard(unittest.TestCase):
    def test_compiled_code_passes_the_nodes_import_guard(self) -> None:
        path = Path(__file__).resolve().parents[3] / "node" / "deployment.py"
        found = next((p for p in (path, Path("/srv/node/deployment.py")) if p.is_file()), None)
        if found is None:
            self.skipTest("node/deployment.py is not available in this image")
        spec = importlib.util.spec_from_file_location("node_deployment_under_test", found)
        assert spec is not None and spec.loader is not None
        sys.path.insert(0, str(found.parent))
        try:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        finally:
            sys.path.remove(str(found.parent))
        for ptype in sorted(EXPECTED_TYPES):
            module.check_imports(compile_ok(block_graph(ptype)).code)  # raises otherwise
        allowed = module.ALLOWED_IMPORTS["nautilus_trader.indicators"]
        self.assertTrue(set(indicators_pack.CLASSES.values()) <= allowed)


if __name__ == "__main__":
    unittest.main()
