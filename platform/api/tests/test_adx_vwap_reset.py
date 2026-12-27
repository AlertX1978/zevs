"""
Patch 2.4a+ : the ADX block and the VWAP `reset` option.

* registry / compile / `$name` / warm-up / D5 ranges / back-compat of a graph saved without `reset`
  ;
* values: the generated strategy runs in the real BacktestEngine and every output on every bar is
  compared with the plain-Python 80-digit `Decimal` oracles of `platform_worker/tests/adx_oracle.py`
  (textbook Wilder ADX; per-UTC-day VWAP).
"""

from __future__ import annotations

import json
import re
import unittest
from decimal import Decimal
from fractions import Fraction
from typing import Any

from nautilus_trader import indicators as nt

from platform_api.compiler import (
    analyze,
    compile_graph,
    graph,
    indicators_pack,
    registry,
    safety,
)
from platform_api.compiler.registry import NODE_SPECS
from platform_worker import fixtures, runner
from platform_worker.tests import adx_oracle as oracle

INST = "BTCUSDT-LINEAR.BYBIT"
DAY = oracle.DAY_NS
# |native float - exact rational| bound for a 0..100 value: float noise is ~1e-13..1e-9 at period 2 and high prices, bound 1e-8
ADX_TOL = 1e-8
VWAP_REL_TOL = 1e-12


def n(node_id: str, node_type: str, **params: Any) -> dict:
    return {"id": node_id, "type": node_type, "params": params}


def e(src: str, sp: str, dst: str, dp: str) -> dict:
    return {"source": src, "source_port": sp, "target": dst, "target_port": dp}


def probe_graph(blocks: list[dict], interval: str = "1-MINUTE") -> dict:
    """
    bars -> every block; every output of every block is compared with the close and logged, so the
    compiler keeps all of them.
    """
    nodes = [
        n("src", "bars", instrument_id=INST, interval=interval),
        n("px", "price", field="close"),
    ]
    edges = [e("src", "bar", "px", "bar")]
    for b in blocks:
        nodes.append(b)
        edges.append(e("src", "bar", b["id"], "bar"))
        for out in NODE_SPECS[b["type"]].outputs:
            c, lg = f"c_{b['id']}_{out.name}", f"l_{b['id']}_{out.name}"
            nodes += [n(c, "greater_than"), n(lg, "log_only", message="x")]
            edges += [
                e(b["id"], out.name, c, "a"),
                e("px", "value", c, "b"),
                e(c, "out", lg, "when"),
            ]
    return {"schema_version": 1, "name": "t", "nodes": nodes, "edges": edges}


def compile_ok(raw: dict) -> Any:
    result = compile_graph(raw)
    assert result.ok, [i.to_json() for i in result.issues]
    return result


def run_probe(raw: dict, bars: list, instrument: Any) -> tuple[list[dict], dict[str, int]]:
    """
    Run the generated module over `bars`; returns the `o<N>_<port>` locals of every bar and the
    slot number of each node id.
    """
    code = compile_ok(raw).code
    slots = {
        m["id"]: int(m["idx"])
        for m in re.finditer(r"# node \w+: (?P<id>\w+)\n\s+o(?P<idx>\d+)_", code)
    }
    probe = (
        "        PROBE.append({k: v for k, v in locals().items() "
        "if k[0] == 'o' and k[1:2].isdigit() and not k.endswith('_bar')})\n"
    )
    assert code.count("        if not trade:\n") == 1
    patched = code.replace("        if not trade:\n", probe + "        if not trade:\n", 1)
    patched = patched.replace("GRAPH_SHA256 =", "PROBE = []\nGRAPH_SHA256 =", 1)
    namespace: dict[str, Any] = {}
    exec(compile(patched, "<generated>", "exec"), namespace)  # noqa: S102 - our own module
    engine_bars, bar_type = runner.as_external(bars)
    job = {"instrument_id": str(instrument.id), "starting_balance": 10000}
    engine = runner.build_engine(instrument, engine_bars, job)
    engine.add_strategy(
        namespace["create_strategy"](str(instrument.id), bar_type or str(bars[0].bar_type), {})
    )
    engine.run()
    engine.dispose()
    return namespace["PROBE"], slots


def hlc(bars: list) -> list[tuple[Decimal, Decimal, Decimal]]:
    return [(oracle.frac(b.high), oracle.frac(b.low), oracle.frac(b.close)) for b in bars]


def direct_adx(period: int):
    """
    The generated ADX code (init + per-bar lines) run on bare bar objects with the real native
    WilderMovingAverage: returns f(bar) -> (adx, +di, -di).
    """
    from types import SimpleNamespace

    init = indicators_pack.init_lines(
        "adx",
        0,
        lambda _nid, _name, _int: str(period),
        "a",
        lambda _n, _k: False,
        {"period": period},
    )
    upd = indicators_pack.update_lines("adx", 0, lambda _port: "bar", {"period": period})
    src = "def init(self):\n" + "".join(f"    {'    ' * i}{t}\n" for i, t in init)
    src += "def step(self, bar):\n" + "".join(f"    {'    ' * i}{t}\n" for i, t in upd)
    src += "    return o0_adx, o0_plus_di, o0_minus_di\n"
    ns: dict[str, Any] = {"WilderMovingAverage": nt.WilderMovingAverage}
    exec(src, ns)  # noqa: S102 - our own templates
    me = SimpleNamespace()
    ns["init"](me)
    return lambda bar: ns["step"](me, bar)


def hlcv(bars: list) -> list[tuple[int, Decimal, Decimal, Decimal, Decimal]]:
    return [
        (
            int(b.ts_event),
            oracle.frac(b.high),
            oracle.frac(b.low),
            oracle.frac(b.close),
            oracle.frac(b.volume),
        )
        for b in bars
    ]


def custom_bars(instrument: Any, rows: list[tuple], start_ns: int) -> list:
    """
    rows = (high, low, close, volume) in 1-minute steps; open = close of the bar before.
    """
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    bar_type = BarType.from_str(f"{instrument.id}-1-MINUTE-LAST-EXTERNAL")
    out, prev = [], rows[0][2]
    for k, (h, low, c, v) in enumerate(rows):
        prev = min(max(prev, low), h)  # the open must lie inside the bar
        ts = start_ns + (k + 1) * 60_000_000_000
        out.append(
            Bar(
                bar_type,
                Price(prev, 2),
                Price(h, 2),
                Price(low, 2),
                Price(c, 2),
                Quantity(v, instrument.size_precision),
                ts,
                ts,
            )
        )
        prev = c
    return out


class TestRegistry(unittest.TestCase):
    def test_adx_block(self) -> None:
        spec = NODE_SPECS["adx"]
        self.assertIn("adx", indicators_pack.PACK_TYPES)
        self.assertEqual(spec.category, "indicator")
        self.assertEqual([p.name for p in spec.outputs], ["adx", "plus_di", "minus_di"])
        for p in spec.outputs:  # Patch D5: all three are 0-100
            self.assertEqual(p.range, {"kind": "bounded", "min": 0, "max": 100})
        self.assertEqual([(i.name, i.type) for i in spec.inputs], [("bar", "bar")])
        (period,) = spec.params
        self.assertEqual(
            (period.name, period.default, period.min, period.max, period.ref),
            ("period", 14, 2, 500, "static"),
        )
        self.assertEqual(indicators_pack.CLASSES["adx"], "WilderMovingAverage")
        for text in ("trend strength", "2 x period", "stop loss / take profit still run"):
            self.assertIn(text, spec.description)

    def test_vwap_reset_parameter(self) -> None:
        (reset,) = NODE_SPECS["vwap"].params
        self.assertEqual(
            (reset.name, reset.type, reset.choices), ("reset", "enum", ("day", "none"))
        )
        self.assertEqual(reset.default, "day")  # a newly added block
        self.assertEqual(reset.absent, "none")  # a saved graph without the parameter
        self.assertEqual(reset.when_absent(), "none")
        cat = {x["id"]: x for x in registry.catalog_json()["nodes"]}
        js = cat["vwap"]["params"][0]
        self.assertEqual((js["default"], js["absent"]), ("day", "none"))
        # no other parameter of the catalog carries `absent`
        others = [
            (x["id"], p["name"])
            for x in cat.values()
            for p in x["params"]
            if "absent" in p and (x["id"], p["name"]) != ("vwap", "reset")
        ]
        self.assertEqual(others, [])
        self.assertIn("UTC midnight", NODE_SPECS["vwap"].description)
        self.assertIn("before the option existed", NODE_SPECS["vwap"].description)


class TestCompile(unittest.TestCase):
    def test_adx_compiles_with_one_native_class(self) -> None:
        result = compile_ok(probe_graph([n("a", "adx")]))
        code = result.code
        self.assertEqual(code.count("    WilderMovingAverage,\n"), 1)
        self.assertNotIn("DirectionalMovement", code)  # four Wilder averages, no native DM
        self.assertEqual(len(re.findall(r"= WilderMovingAverage\(14\)", code)), 4)
        self.assertEqual(safety.check_source(code), [])
        self.assertEqual(result.info["warmup_bars"], 28)
        self.assertEqual(compile_ok(probe_graph([n("a", "adx")])).code_sha256, result.code_sha256)
        # the ADX average is the only entry of the readiness gate (it initialises last)
        self.assertEqual(len(re.findall(r"self\._indicators = \[self\._i\d+\]", code)), 1)

    def test_adx_and_directional_movement_blocks_side_by_side(self) -> None:
        raw = probe_graph([n("a", "adx"), n("d", "directional_movement")])
        code = compile_ok(raw).code
        self.assertEqual(code.count("    DirectionalMovement,\n"), 1)
        self.assertEqual(code.count("    WilderMovingAverage,\n"), 1)

    def test_warmup_is_two_periods(self) -> None:
        for period in (2, 3, 14, 50, 500):
            info = compile_ok(probe_graph([n("a", "adx", period=period)])).info
            self.assertEqual(info["warmup_bars"], 2 * period, period)

    def test_period_accepts_a_static_variable(self) -> None:
        raw = probe_graph([n("a", "adx", period="$p")])
        raw["nodes"].append(n("v", "variable", name="p", kind="input", value=10, min=2, max=40))
        result = compile_ok(raw)
        self.assertEqual(result.code.count("WilderMovingAverage(int("), 4)
        self.assertEqual(result.info["warmup_bars"], 80)  # the largest allowed value counts

    def test_param_range_errors(self) -> None:
        for bad in (1, 501, 2.5, "x", True):
            self.assertFalse(compile_graph(probe_graph([n("a", "adx", period=bad)])).ok, bad)

    def test_d5_scale_warnings_for_adx(self) -> None:
        def vs(port: str, value: float) -> list[str]:
            raw = {
                "schema_version": 1,
                "name": "t",
                "nodes": [
                    n("src", "bars", instrument_id=INST, interval="1-MINUTE"),
                    n("a", "adx"),
                    n("c", "constant", value=value),
                    n("cond", "greater_than"),
                    n("log", "log_only", message="x"),
                ],
                "edges": [
                    e("src", "bar", "a", "bar"),
                    e("a", port, "cond", "a"),
                    e("c", "value", "cond", "b"),
                    e("cond", "out", "log", "when"),
                ],
            }
            return [i.code for i in analyze(raw).issues if i.code.startswith("scale_")]

        for port in ("adx", "plus_di", "minus_di"):
            self.assertEqual(vs(port, 25), [], port)  # the usual trend threshold: fine
            self.assertEqual(vs(port, 150), ["scale_out_of_range"], port)  # never true: 0-100

    def test_vwap_day_code(self) -> None:
        code = compile_ok(probe_graph([n("v", "vwap", reset="day")])).code
        self.assertIn(f"_vd = (o0_bar.ts_event - 1) // {DAY}", code)
        self.assertIn(".reset()", code)
        self.assertRegex(code, r"self\._vd\d+: int \| None = None")
        none = compile_ok(probe_graph([n("v", "vwap", reset="none")])).code
        self.assertNotIn("_vd", none)
        self.assertNotIn(".reset()", none)

    def test_vwap_reset_enum_is_validated(self) -> None:
        for bad in ("week", "", 1, None, True):
            self.assertFalse(compile_graph(probe_graph([n("v", "vwap", reset=bad)])).ok, bad)

    def test_history_bars_reach_back_to_midnight_and_are_bounded(self) -> None:
        def warm(interval: str, **p: Any) -> int:
            raw = probe_graph([n("v", "vwap", **p)], interval=interval)
            return compile_ok(raw).info["warmup_bars"]

        self.assertEqual(warm("1-MINUTE", reset="day"), 1440)  # the bound
        self.assertEqual(warm("5-MINUTE", reset="day"), 288)
        self.assertEqual(warm("1-HOUR", reset="day"), 24)
        self.assertEqual(warm("1-MINUTE", reset="none"), 1)
        self.assertEqual(warm("1-MINUTE"), 1)  # no parameter: none
        self.assertEqual(warm("5-SECOND", reset="day"), 1)  # no history for second candles
        self.assertEqual(indicators_pack.history_bars([("vwap", {"reset": "day"})], 1), 1)
        self.assertEqual(indicators_pack.history_bars([("vwap", {"reset": "day"})], 86_400), 1)
        self.assertEqual(indicators_pack.history_bars([("ema", {})], 60), 1)
        # the daily VWAP does not lower what other blocks need, and is bounded
        raw = probe_graph([n("v", "vwap", reset="day"), n("a", "adx", period=500)])
        self.assertEqual(compile_ok(raw).info["warmup_bars"], 1440)


class TestBackwardCompatibility(unittest.TestCase):
    def test_graph_without_reset_means_none_and_keeps_its_code_and_hash(self) -> None:
        a = compile_ok(probe_graph([n("v", "vwap")]))
        b = compile_ok(probe_graph([n("v", "vwap", reset="none")]))
        c = compile_ok(probe_graph([n("v", "vwap", reset="day")]))
        self.assertEqual(a.code, b.code)
        self.assertEqual(a.graph_sha256, b.graph_sha256)
        self.assertNotEqual(a.graph_sha256, c.graph_sha256)
        self.assertIn("handle_bar", a.code)
        self.assertNotIn("_vd", a.code)

    def test_the_hash_of_a_saved_graph_does_not_contain_the_new_parameter(self) -> None:
        canon = graph.canonical_graph(analyze(probe_graph([n("v", "vwap")])))
        self.assertNotIn("reset", json.dumps(canon))
        canon = graph.canonical_graph(analyze(probe_graph([n("v", "vwap", reset="day")])))
        self.assertIn('"reset": "day"', json.dumps(canon))

    def test_analysis_fills_none_for_a_missing_parameter(self) -> None:
        self.assertEqual(analyze(probe_graph([n("v", "vwap")])).params["v"], {"reset": "none"})


class TestHandChecked(unittest.TestCase):
    """
    Period 2, six bars, worked by hand:
    +DM 1,1,0,2,0  -DM 0,0,1,0,0  TR 2,2,2,4,2. The oracle and the generated strategy must give it.
    """

    def test_oracle_equals_the_hand_values(self) -> None:
        bars = [tuple(Decimal(x) for x in b) for b in oracle.HAND_BARS]
        got = oracle.wilder_adx(bars, 2)
        self.assertEqual(len(got), len(oracle.HAND_EXPECTED))
        for g, w in zip(got, oracle.HAND_EXPECTED, strict=True):
            if w is None:
                self.assertIsNone(g)
                continue
            for a, b in zip(g, w, strict=True):
                self.assertLess(abs(Fraction(a) - b), Fraction(1, 10**40))

    def test_generated_strategy_equals_the_hand_values(self) -> None:
        instrument = fixtures.make_instrument()
        rows = [(h, low, c, 1) for h, low, c in oracle.HAND_BARS]
        bars = custom_bars(instrument, rows, fixtures.T0_NS)
        probe, slots = run_probe(probe_graph([n("a", "adx", period=2)]), bars, instrument)
        s = slots["a"]
        for i, want in enumerate(oracle.HAND_EXPECTED):
            got = tuple(probe[i][f"o{s}_{p}"] for p in ("adx", "plus_di", "minus_di"))
            if want is None:
                self.assertEqual(got, (None, None, None), i)
            else:
                for g, w in zip(got, want, strict=True):
                    self.assertAlmostEqual(g, float(w), places=12, msg=(i, got, want))


class TestAdxAgainstOracle(unittest.TestCase):
    def check(self, bars: list, instrument: Any, period: int) -> tuple[int, float]:
        probe, slots = run_probe(probe_graph([n("a", "adx", period=period)]), bars, instrument)
        self.assertEqual(len(probe), len(bars))
        want = oracle.wilder_adx(hlc(bars), period)  # the PURE textbook: exact ties
        s = slots["a"]
        first = next(i for i, w in enumerate(want) if w is not None)
        self.assertEqual(first, 2 * period - 1)  # the warm-up is exactly 2 x period bars
        worst, compared = 0.0, 0
        for i, w in enumerate(want):
            got = tuple(probe[i][f"o{s}_{p}"] for p in ("adx", "plus_di", "minus_di"))
            if w is None:
                self.assertEqual(got, (None, None, None), (period, i))
                continue
            for g, x in zip(got, w, strict=True):
                self.assertIsNotNone(g, (period, i))
                self.assertTrue(0.0 <= g <= 100.0, (period, i, g))  # the D5 range
                worst = max(worst, abs(g - float(x)))
                compared += 1
        self.assertLess(worst, ADX_TOL, period)
        return compared, worst

    def test_fixture_bars_four_periods_and_seeds(self) -> None:
        instrument = fixtures.make_instrument()
        total, worst, bar_total = 0, 0.0, 0
        for seed, count, period in ((7, 2500, 14), (7, 2500, 5), (21, 2200, 3), (99, 2100, 50)):
            bars = fixtures.make_bars(instrument, count, seed=seed)
            c, w = self.check(bars, instrument, period)
            total, worst, bar_total = total + c, max(worst, w), bar_total + count
        self.assertGreater(total, 3 * 8000)
        print(
            f"ADX vs Decimal oracle: {bar_total} bars, {total} values, "
            f"max |error| {worst:.3e} (bound {ADX_TOL})"
        )

    def test_pure_textbook_on_a_binary_exact_grid_with_many_exact_ties(self) -> None:
        # prices in quarters: binary floats hold them exactly, so a tie (up == down) is a tie in
        # Nautilus too and the PURE textbook oracle (exact comparisons) must match
        import random

        rng = random.Random(5)
        instrument = fixtures.make_instrument()
        price, rows, ties = 1000.0, [], 0
        for _ in range(2200):
            c = price + rng.choice((-0.5, -0.25, 0.0, 0.25, 0.5))
            h = max(price, c) + rng.choice((0.0, 0.25, 0.5))
            low = min(price, c) - rng.choice((0.0, 0.25, 0.5))
            rows.append((h, low, c, 1 + rng.randrange(5)))
            price = c
        for a, b in zip(rows, rows[1:], strict=False):
            ties += (b[0] - a[0]) == (a[1] - b[1]) and b[0] != a[0]
        self.assertGreater(ties, 50)  # plenty of exact up == down ties
        bars = custom_bars(instrument, rows, fixtures.T0_NS)
        for period in (14, 4):
            self.check(bars, instrument, period)

    def test_btc_like_tick_grid_with_many_exact_ties(self) -> None:
        # ~60,000 with a 0.1 tick and narrow ranges: exact up == down ties are common and the
        # float differences of the prices are NOT exact ties (this is where the native
        # DirectionalMovement was off by up to 6 points); the pure textbook must match
        import random

        rng = random.Random(11)
        instrument = fixtures.make_instrument()
        price, rows = 60000.0, []
        for _ in range(3000):
            c = round(price + 0.1 * rng.randint(-30, 30), 1)
            h = round(max(price, c) + 0.1 * rng.randint(0, 20), 1)
            low = round(min(price, c) - 0.1 * rng.randint(0, 20), 1)
            rows.append((h, low, c, 1 + rng.randrange(5)))
            price = c
        d = oracle.frac
        ties = sum(
            1
            for a, b in zip(rows, rows[1:], strict=False)
            if d(b[0]) - d(a[0]) == d(a[1]) - d(b[1]) and d(b[0]) != d(a[0])
        )
        self.assertGreater(ties, 15)
        bars = custom_bars(instrument, rows, fixtures.T0_NS)
        for period in (14, 2):
            self.check(bars, instrument, period)
        print(f"BTC-like 0.1 tick: {ties} exact ties in 3000 bars, periods 14 and 2 match")

    def test_low_price_seven_decimals_on_plain_float_bars(self) -> None:
        # the generated feed reads only float .high/.low/.close (also true of a higher-timeframe
        # bar object), so it runs here on bare objects: 7-decimal prices around 0.05
        import random
        from types import SimpleNamespace

        rng = random.Random(3)
        price, rows = 0.05, []
        for _ in range(1500):
            c = round(price + 1e-7 * rng.randint(-40, 40), 7)
            h = round(max(price, c) + 1e-7 * rng.randint(0, 20), 7)
            low = round(min(price, c) - 1e-7 * rng.randint(0, 20), 7)
            rows.append((h, low, c))
            price = c
        dec = [tuple(Decimal(str(x)) for x in r) for r in rows]
        for period in (14, 2):
            run = direct_adx(period)
            want = oracle.wilder_adx(dec, period)
            worst = 0.0
            for (h, low, c), w in zip(rows, want, strict=True):
                got = run(SimpleNamespace(high=h, low=low, close=c))
                if w is None:
                    self.assertEqual(got, (None, None, None))
                    continue
                worst = max(worst, *(abs(g - float(x)) for g, x in zip(got, w, strict=True)))
            self.assertLess(worst, ADX_TOL, period)

    def test_flat_market_and_extremes(self) -> None:
        # 40 flat bars (every denominator is 0: DI, DX and ADX are 0), then a spike and a trend
        instrument = fixtures.make_instrument()
        rows = [(100.0, 100.0, 100.0, 5)] * 40
        rows += [(130.0, 99.0, 125.0, 5), (131.0, 120.0, 121.0, 0)]
        price = 121.0
        for k in range(120):  # a one-way trend, then a reversal (ADX / DI near their bounds)
            price += 1.5 if k < 70 else -2.0
            rows.append((price + 0.5, price - 0.5, price, 3 + k % 4))
        bars = custom_bars(instrument, rows, fixtures.T0_NS)
        self.check(bars, instrument, 14)
        self.check(bars, instrument, 2)


class TestVwapAgainstOracle(unittest.TestCase):
    @staticmethod
    def values(probe: list[dict], slots: dict, nid: str) -> list:
        return [p[f"o{slots[nid]}_value"] for p in probe]

    def close(self, got: float | None, want: Decimal | None, ctx: Any) -> None:
        if want is None:
            self.assertIsNone(got, ctx)
        else:
            self.assertIsNotNone(got, ctx)
            self.assertLessEqual(abs(got - float(want)), VWAP_REL_TOL * abs(float(want)), ctx)

    def test_three_utc_days_with_a_bar_closing_exactly_at_midnight(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 2500)
        midnights = [i for i, b in enumerate(bars) if int(b.ts_event) % DAY == 0]
        self.assertEqual(len(midnights), 2)  # 3 UTC days: 2 bars close exactly at 00:00
        probe, slots = run_probe(
            probe_graph(
                [n("d", "vwap", reset="day"), n("c", "vwap", reset="none"), n("o", "vwap")]
            ),
            bars,
            instrument,
        )
        data = hlcv(bars)
        day_want, cum_want = oracle.daily_vwap(data), oracle.cumulative_vwap(data)
        d, c, o = (self.values(probe, slots, k) for k in "dco")
        for i in range(len(bars)):
            self.close(d[i], day_want[i], ("day", i))
            self.close(c[i], cum_want[i], ("none", i))
            self.close(o[i], cum_want[i], ("legacy", i))
        # the bar closing exactly at 00:00 is still in the old day (the oracle says so too); the
        # next bar starts the new day with its own typical price
        for m in midnights:
            nxt = data[m + 1]
            self.assertAlmostEqual(d[m + 1], float((nxt[1] + nxt[2] + nxt[3]) / 3), places=6)
        self.assertEqual(d[: midnights[0] + 1], c[: midnights[0] + 1])  # same until the 1st reset
        self.assertNotEqual(d[midnights[0] + 40], c[midnights[0] + 40])
        self.assertEqual(c, o)  # a graph without the parameter == reset none
        print(f"VWAP day/none/legacy vs oracle: {3 * len(bars)} values over 3 UTC days")

    def test_zero_volume_first_bar_of_a_day(self) -> None:
        instrument = fixtures.make_instrument()
        # start 3 bars before midnight; the first bar of the new day has volume 0
        start = (fixtures.T0_NS // DAY + 1) * DAY - 3 * 60_000_000_000
        rows = [(101.0, 99.0, 100.0, 4), (102.0, 100.0, 101.0, 2), (103.0, 101.0, 102.0, 3)]
        rows += [(104.0, 102.0, 103.0, 0), (105.0, 103.0, 104.0, 5), (106.0, 104.0, 105.0, 1)]
        bars = custom_bars(instrument, rows, start)
        self.assertEqual(int(bars[2].ts_event) % DAY, 0)  # the third bar closes at 00:00
        probe, slots = run_probe(probe_graph([n("d", "vwap", reset="day")]), bars, instrument)
        got = self.values(probe, slots, "d")
        want = oracle.daily_vwap(hlcv(bars))
        self.assertIsNone(want[3])
        self.assertIsNone(got[3])  # no volume yet today: no value
        for i, w in enumerate(want):
            self.close(got[i], w, i)

    def test_hourly_and_five_minute_bars_over_many_days(self) -> None:
        instrument = fixtures.make_instrument()
        for interval, count in (("1-HOUR", 130), ("5-MINUTE", 1500)):
            bars = fixtures.make_bars(instrument, count, interval=interval)
            probe, slots = run_probe(
                probe_graph([n("d", "vwap", reset="day")], interval=interval), bars, instrument
            )
            want = oracle.daily_vwap(hlcv(bars))
            got = self.values(probe, slots, "d")
            for i, w in enumerate(want):
                self.close(got[i], w, (interval, i))
            self.assertGreaterEqual(len({(int(b.ts_event) - 1) // DAY for b in bars}), 4)

    def test_a_restart_with_the_history_window_rebuilds_the_same_value(self) -> None:
        # live: warm-up loads WARMUP_BARS + 5 bars. With reset=day that reaches back to midnight, so
        # a strategy that (re)starts at any bar j has the same VWAP as the one that ran all along.
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 2500)
        graph_day = probe_graph([n("d", "vwap", reset="day")])
        graph_none = probe_graph([n("d", "vwap", reset="none")])
        window = compile_ok(graph_day).info["warmup_bars"] + 5
        self.assertEqual(window, 1445)
        full, slots = run_probe(graph_day, bars, instrument)
        full_none, _ = run_probe(graph_none, bars, instrument)
        key = f"o{slots['d']}_value"
        differs = 0
        picks = (1500, 1980, 2345, 2346, 2347, 2400, 2499)
        for j in picks:
            part, _ = run_probe(graph_day, bars[j - window + 1 : j + 1], instrument)
            self.assertEqual(part[-1][key], full[j][key], j)
            # reset=none is NOT restart-safe (documented): the same slice gives another value
            part_none, _ = run_probe(graph_none, bars[j - window + 1 : j + 1], instrument)
            differs += part_none[-1][key] != full_none[j][key]
        self.assertGreaterEqual(differs, len(picks) - 2)


if __name__ == "__main__":
    unittest.main()


class TestMultiTimeframe(unittest.TestCase):
    """
    Patch 2.4d-1 interplay: base 1-minute series + a 15-minute timeframe.
    """

    @staticmethod
    def mtf(block: dict, port: str, trigger: str = "15-MINUTE", base: str = "1-MINUTE") -> dict:
        from platform_api.tests.test_conditions_pack import sink

        nodes = [
            n(
                "src",
                "bars",
                instrument_id=INST,
                interval=base,
                interval_2="15-MINUTE",
                trigger_interval=trigger,
            ),
            block,
            n("p1", "price", field="close"),
            n("t1", "constant", value=1.0),
            n("g1", "greater_than"),
            n("l1", "log_only", message="y"),
        ]
        edges = [
            e("src", port, block["id"], "bar"),
            e("src", "bar", "p1", "bar"),
            e("p1", "value", "g1", "a"),
            e("t1", "value", "g1", "b"),
            e("g1", "out", "l1", "when"),
        ]
        for out in NODE_SPECS[block["type"]].outputs:
            a, b = sink(f"k_{out.name}", block["id"], out.name, series=True)
            nodes += a
            edges += b
        return {"schema_version": 1, "name": "t", "nodes": nodes, "edges": edges}

    def test_daily_vwap_on_the_base_port_loads_a_day_of_base_bars(self) -> None:
        for trigger in ("15-MINUTE", "1-MINUTE"):
            result = compile_ok(self.mtf(n("v", "vwap", reset="day"), "bar", trigger))
            self.assertGreaterEqual(result.info["warmup_bars"], 1440, trigger)
            self.assertIn(f"// {DAY}", result.code)
            # the day comes from the BASE bar's ts_event
            self.assertRegex(result.code, r"_vd = \(o\d+_bar\.ts_event - 1\)")
        no = compile_ok(self.mtf(n("v", "vwap", reset="none"), "bar"))
        self.assertLess(no.info["warmup_bars"], 1440)

    def test_second_candle_base_gets_no_extra_history(self) -> None:
        raw = probe_graph([n("v", "vwap", reset="day")], interval="5-SECOND")
        self.assertEqual(compile_ok(raw).info["warmup_bars"], 1)

    def test_daily_vwap_on_a_higher_timeframe_port_is_refused(self) -> None:
        result = compile_graph(self.mtf(n("v", "vwap", reset="day"), "bar_2"))
        self.assertIn("mtf_bar_object", [i.code for i in result.issues])
        self.assertFalse(result.ok)

    def test_adx_on_the_15_minute_port(self) -> None:
        import math

        from platform_api.tests.test_conditions_pack import MIDNIGHT, SEC

        for trigger in ("1-MINUTE", "15-MINUTE"):
            result = compile_ok(self.mtf(n("a", "adx", period=3), "bar_2", trigger))
            self.assertNotIn("mtf_bar_object", [i.code for i in result.issues])
            self.assertGreaterEqual(result.info["warmup_bars"], 2 * 3 * 15, trigger)
            ns: dict[str, Any] = {}
            exec(compile(result.code, "<generated>", "exec"), ns)  # noqa: S102 - our own module
            from nautilus_trader.model import Bar, BarType, Price, Quantity

            from platform_worker import fixtures

            instrument = fixtures.make_instrument()
            bar_type = BarType.from_str(f"{instrument.id}-1-MINUTE-LAST-EXTERNAL")
            start = MIDNIGHT + 3600 * SEC
            bars = []
            for k in range(600):
                c = 100 + 20 * math.sin(k / 7.0) + (k % 5)
                ts = start + (k + 1) * 60 * SEC
                bars.append(
                    Bar(
                        bar_type,
                        Price(c, 2),
                        Price(c + 1 + k % 3, 2),
                        Price(c - 1 - k % 4, 2),
                        Price(c, 2),
                        Quantity(1, instrument.size_precision),
                        ts,
                        ts,
                    )
                )
            s = ns["create_strategy"]("BTCUSDT-LINEAR.BYBIT", str(bars[0].bar_type), {})
            attr = re.search(r"self\.(_c\d+): tuple", result.code)[1]
            seen, ready_at = [], None
            for k, bar in enumerate(bars):
                s._process(bar, False)  # must not raise
                state = getattr(s, attr)
                if state is not None and (not seen or seen[-1][1] != state):
                    seen.append((k, state))
                if ready_at is None and all(i.initialized for i in s._indicators):
                    ready_at = k + 1
            # one update per CLOSED 15-minute bar (not one per minute)
            closed = (600 - 1) // 15 + 1
            self.assertLessEqual(len(seen), closed + 1, trigger)
            self.assertGreaterEqual(len(seen), closed - 2, trigger)
            self.assertGreaterEqual(ready_at, 2 * 3 * 15, (trigger, ready_at))
