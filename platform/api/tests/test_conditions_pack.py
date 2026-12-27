"""
Patch 2.4b "Conditions & state blocks": between / outside, rising / falling, changed by %, true for N
bars, latch, bars since, counter, once per bar / day.

Behaviour tests run the REAL generated strategy module: the module is compiled from a graph, a probe
line records every `o<N>_<port>` local of `_process` and the strategy is fed bars with chosen closes
and timestamps (no engine needed: `_process(bar, False)` evaluates the graph and returns before any
order logic). The recorded outputs are compared with hand-written truth tables and with a plain
Python oracle that knows nothing about the generated code.
The golden backtests (trades against an oracle) run in the backtester image:
`platform/worker/tests/test_conditions_pack.py`.
"""

from __future__ import annotations

import copy
import random
import re
import unittest
from datetime import UTC, datetime
from typing import Any

from platform_api.compiler import (
    codegen,
    compile_graph,
    conditions_pack,
    direction_pack,
    execution_pack,
    registry,
    safety,
)
from platform_api.compiler.registry import NODE_SPECS

INST = "BTCUSDT-LINEAR.BYBIT"
NEW_TYPES = (
    "between",
    "outside",
    "rising",
    "falling",
    "changed_pct",
    "true_for",
    "latch",
    "bars_since",
    "counter",
    "once_per",
)
MIDNIGHT = int(datetime(2025, 10, 10, tzinfo=UTC).timestamp()) * 1_000_000_000
SEC = 1_000_000_000


def n(node_id: str, node_type: str, **params: Any) -> dict:
    return {"id": node_id, "type": node_type, "params": params}


def e(src: str, sp: str, dst: str, dp: str) -> dict:
    return {"source": src, "source_port": sp, "target": dst, "target_port": dp}


def doc(nodes: list[dict], edges: list[dict], interval: str = "1-MINUTE") -> dict:
    base = [
        n("src", "bars", instrument_id=INST, interval=interval),
        n("px", "price", field="close"),
    ]
    return {
        "schema_version": 1,
        "name": "t",
        "nodes": base + nodes,
        "edges": [e("src", "bar", "px", "bar"), *edges],
    }


def sink(name: str, source: str, port: str, series: bool = False) -> tuple[list, list]:
    """
    A log_only action fed by `source.port` (a series goes through `> 0` first), so the block is
    part of the compiled graph. Returns (nodes, edges).
    """
    if series:
        return (
            [
                n(f"{name}_z", "constant", value=-1e9),
                n(f"{name}_g", "greater_than"),
                n(name, "log_only", message="x"),
            ],
            [
                e(source, port, f"{name}_g", "a"),
                e(f"{name}_z", "value", f"{name}_g", "b"),
                e(f"{name}_g", "out", name, "when"),
            ],
        )
    return [n(name, "log_only", message="x")], [e(source, port, name, "when")]


def compile_ok(raw: dict) -> Any:
    result = compile_graph(raw)
    assert result.ok, result.issues
    return result


# ---- the probe harness ---------------------------------------------------------------------
class Probe:
    """
    Compile `raw`, run its generated module over the bars and expose each node's outputs.
    """

    def __init__(self, raw: dict, bars: list) -> None:
        self.result = compile_ok(raw)
        code = self.result.code
        assert code.count("        if not trade:\n") == 1
        probe = (
            "        PROBE.append({k: v for k, v in locals().items() "
            "if k[0] == 'o' and k[1:2].isdigit() and not k.endswith('_bar')})\n"
        )
        patched = code.replace("        if not trade:\n", probe + "        if not trade:\n", 1)
        patched = patched.replace("GRAPH_SHA256 =", "PROBE = []\nGRAPH_SHA256 =", 1)
        self.slots = {
            m["id"]: int(m["idx"])
            for m in re.finditer(r"# node \w+: (?P<id>\w+)\n(?:[^\n#]*\n)*?\s+o(?P<idx>\d+)_", code)
        }
        namespace: dict[str, Any] = {}
        exec(compile(patched, "<generated>", "exec"), namespace)  # noqa: S102 - our own module
        bar_type = bars[0].bar_type
        strategy = namespace["create_strategy"](INST, str(bar_type), {})
        for bar in bars:
            strategy._process(bar, False)
        self.rows = namespace["PROBE"]
        assert len(self.rows) == len(bars)

    def out(self, node_id: str, port: str) -> list:
        return [row.get(f"o{self.slots[node_id]}_{port}", "<missing>") for row in self.rows]


def make_bars(
    closes: list[float | None],
    *,
    start_ns: int = MIDNIGHT + 3600 * SEC,
    step_secs: int = 60,
    interval: str = "1-MINUTE",
    source: str = "EXTERNAL",
) -> list:
    """
    One bar per close (ts_event = close time = start + (k + 1) * step, like the catalog).
    """
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    from platform_worker import fixtures

    instrument = fixtures.make_instrument()
    bar_type = BarType.from_str(f"{instrument.id}-{interval}-LAST-{source}")
    out = []
    for k, close in enumerate(closes):
        c = Price(float(close), 2)
        ts = start_ns + (k + 1) * step_secs * SEC
        out.append(Bar(bar_type, c, c, c, c, Quantity(1, instrument.size_precision), ts, ts))
    return out


def run(nodes: list[dict], edges: list[dict], closes: list[float], **bar_kw: Any) -> Probe:
    interval = bar_kw.get("interval", "1-MINUTE")
    return Probe(doc(nodes, edges, interval), make_bars(closes, **bar_kw))


def gt_bool(name: str, level: float) -> tuple[list[dict], list[dict]]:
    """
    close > level as a bool (True / False, never None).
    """
    return (
        [n(f"{name}_c", "constant", value=level), n(name, "greater_than")],
        [e("px", "value", name, "a"), e(f"{name}_c", "value", name, "b")],
    )


def block_probe(
    block: dict, closes: list[float], series: bool = True, port: str = "out", **bar_kw: Any
) -> list:
    """
    `block` fed from the close (series input `input`), its `port` output recorded.
    """
    nodes, edges = sink("a1", "b", port, series=port == "value")
    return run([block, *nodes], [e("px", "value", "b", "input"), *edges], closes, **bar_kw).out(
        "b", port
    )


# ---- tests: truth tables --------------------------------------------------------------------
class TestBetweenOutside(unittest.TestCase):
    closes = [29.0, 30.0, 30.5, 69.9, 70.0, 70.1, 50.0]

    def test_between_is_inclusive_and_outside_is_its_opposite(self) -> None:
        got = block_probe(n("b", "between", low=30, high=70), self.closes)
        self.assertEqual(got, [False, True, True, True, True, False, True])
        got = block_probe(n("b", "outside", low=30, high=70), self.closes)
        self.assertEqual(got, [True, False, False, False, False, True, False])

    def test_equal_bounds_and_negative_bounds(self) -> None:
        got = block_probe(n("b", "between", low=50, high=50), self.closes)
        self.assertEqual(got, [False, False, False, False, False, False, True])
        nodes = [n("b", "between", low=-5, high=5), n("m", "calculus", expr="close - 50")]
        sinks = sink("a1", "b", "out")
        probe = run(
            [*nodes, *sinks[0]],
            [e("m", "value", "b", "input"), *sinks[1]],
            [44.0, 45.0, 50.0, 55.0, 56.0],
        )
        self.assertEqual(probe.out("b", "out"), [False, True, True, True, False])

    def test_no_value_input_gives_no_value(self) -> None:
        # SMA(3) has no value on the first two bars
        for kind, want in (("between", True), ("outside", False)):
            nodes, edges = sink("a1", "b", "out")
            probe = run(
                [n("m", "sma", period=3), n("b", kind, low=0, high=100), *nodes],
                [e("px", "value", "m", "input"), e("m", "value", "b", "input"), *edges],
                [50.0, 50.0, 50.0, 50.0],
            )
            self.assertEqual(probe.out("b", "out"), [None, None, want, want], kind)

    def test_low_must_not_exceed_high(self) -> None:
        for kind in ("between", "outside"):
            result = compile_graph(
                doc(
                    [n("b", kind, low=71, high=70), *sink("a", "b", "out")[0]],
                    [e("px", "value", "b", "input"), *sink("a", "b", "out")[1]],
                )
            )
            self.assertFalse(result.ok, kind)
            self.assertIn("low must be <= high", result.issues[0].message)


class TestRisingFalling(unittest.TestCase):
    closes = [1.0, 2.0, 3.0, 3.0, 4.0, 5.0, 4.0, 3.0, 3.0, 2.0, 1.0]

    def test_rising_two_bars_with_a_flat_step(self) -> None:
        got = block_probe(n("b", "rising", bars=2), self.closes)
        #                 None  None  3>2>1  3>3  4>3>3  5>4>3  4>5  3>4  3>3  2>3  1>2
        self.assertEqual(
            got, [None, None, True, False, False, True, False, False, False, False, False]
        )

    def test_falling_two_bars_with_a_flat_step(self) -> None:
        got = block_probe(n("b", "falling", bars=2), self.closes)
        self.assertEqual(
            got, [None, None, False, False, False, False, False, True, False, False, True]
        )

    def test_one_bar_is_a_plain_comparison_with_the_previous_bar(self) -> None:
        got = block_probe(n("b", "rising", bars=1), self.closes)
        self.assertEqual(
            got, [None, True, True, False, True, True, False, False, False, False, False]
        )
        got = block_probe(n("b", "falling", bars=1), self.closes)
        self.assertEqual(
            got, [None, False, False, False, False, False, True, True, False, True, True]
        )

    def test_a_missing_value_inside_the_window_gives_no_value(self) -> None:
        # SMA(2): no value on bar 0; rising(2) over it needs 3 values -> first answer on bar 3
        nodes, edges = sink("a1", "b", "out")
        probe = run(
            [n("m", "sma", period=2), n("b", "rising", bars=2), *nodes],
            [e("px", "value", "m", "input"), e("m", "value", "b", "input"), *edges],
            [1.0, 3.0, 5.0, 9.0, 9.0],
        )  # sma: -, 2, 4, 7, 9
        self.assertEqual(probe.out("b", "out"), [None, None, None, True, True])


class TestChangedPct(unittest.TestCase):
    closes = [100.0, 150.0, 75.0, 150.0, 1.0, 10.0, 5.0]

    def run_dir(self, direction: str, bars: int = 1, percent: float = 50) -> list:
        block = n("b", "changed_pct", percent=percent, bars=bars, direction=direction)
        return block_probe(block, self.closes)

    def test_three_directions(self) -> None:
        # steps: +50 %, -50 %, +100 %, -99.33 %, +900 %, -50 %
        self.assertEqual(self.run_dir("up"), [None, True, False, True, False, True, False])
        self.assertEqual(self.run_dir("down"), [None, False, True, False, True, False, True])
        self.assertEqual(self.run_dir("either"), [None, True, True, True, True, True, True])

    def test_threshold_is_inclusive_and_not_reached_just_below(self) -> None:
        self.assertEqual(self.run_dir("up", percent=50.001)[1:3], [False, False])
        self.assertEqual(self.run_dir("up", percent=50)[1], True)

    def test_over_more_bars(self) -> None:
        # versus 2 bars ago: 75/100 = -25 %, 150/150 = 0 %, 1/75 = -98.7 %, 10/150 = -93.3 %, 5/1 = +400 %
        got = self.run_dir("down", bars=2, percent=25)
        self.assertEqual(got, [None, None, True, False, True, True, False])

    def test_zero_base_gives_no_value_not_a_crash(self) -> None:
        nodes, edges = sink("a1", "b", "out")
        calc = n("m", "calculus", expr="close - 100")  # 0 on the second bar
        for direction in ("up", "down", "either"):
            probe = run(
                [calc, n("b", "changed_pct", percent=1, bars=1, direction=direction), *nodes],
                [e("m", "value", "b", "input"), *edges],
                [90.0, 100.0, 110.0, 100.0, 90.0],
            )
            # values -10, 0, 10, 0, -10: the base is 0 on bars 2 and 4
            got = probe.out("b", "out")
            self.assertEqual(got[0], None, direction)
            self.assertEqual((got[2], got[4]), (None, None), direction)
            self.assertIsNotNone(got[1], direction)

    def test_negative_base_uses_its_absolute_value(self) -> None:
        # x = close - 100: -10 -> -5 is +50 % (rising towards zero), -5 -> -10 is -100 %
        nodes, edges = sink("a1", "b", "out")
        probe = run(
            [
                n("m", "calculus", expr="close - 100"),
                n("b", "changed_pct", percent=50, bars=1, direction="up"),
                *nodes,
            ],
            [e("m", "value", "b", "input"), *edges],
            [90.0, 95.0, 90.0],
        )
        self.assertEqual(probe.out("b", "out"), [None, True, False])


class TestTrueFor(unittest.TestCase):
    def test_consecutive_bars(self) -> None:
        closes = [101.0, 101.0, 99.0, 101.0, 101.0, 101.0, 101.0, 99.0]
        gnodes, gedges = gt_bool("g", 100)
        nodes, edges = sink("a1", "t", "out")
        probe = run(
            [*gnodes, n("t", "true_for", bars=3), *nodes],
            [*gedges, e("g", "out", "t", "a"), *edges],
            closes,
        )
        self.assertEqual(
            probe.out("t", "out"), [None, None, False, False, False, True, True, False]
        )

    def test_one_bar_is_the_input_itself_and_no_value_blocks(self) -> None:
        closes = [101.0, 99.0, 101.0, 101.0]
        gnodes, gedges = gt_bool("g", 100)
        nodes, edges = sink("a1", "t", "out")
        probe = run(
            [*gnodes, n("t", "true_for", bars=1), *nodes],
            [*gedges, e("g", "out", "t", "a"), *edges],
            closes,
        )
        self.assertEqual(probe.out("t", "out"), [True, False, True, True])
        # a bool that is None on the first bars (SMA(3) > 0): no value until N real values exist
        nodes, edges = sink("a1", "t", "out")
        probe = run(
            [
                n("m", "sma", period=3),
                n("z", "constant", value=0),
                n("g", "greater_than"),
                n("t", "true_for", bars=2),
                *nodes,
            ],
            [
                e("px", "value", "m", "input"),
                e("m", "value", "g", "a"),
                e("z", "value", "g", "b"),
                e("g", "out", "t", "a"),
                *edges,
            ],
            [5.0] * 6,
        )
        self.assertEqual(probe.out("t", "out"), [None, None, None, True, True, True])


class TestLatch(unittest.TestCase):
    def latch(self, closes: list[float], reset_level: float = 150, **extra: Any) -> list:
        sets, reset = gt_bool("s", 100)[0], gt_bool("r", reset_level)
        nodes, edges = sink("a1", "l", "out")
        probe = run(
            [*sets, *reset[0], n("l", "latch"), *nodes],
            [
                *gt_bool("s", 100)[1],
                *reset[1],
                e("s", "out", "l", "set"),
                e("r", "out", "l", "reset"),
                *edges,
            ],
            closes,
        )
        return probe.out("l", "out")

    def test_set_hold_reset(self) -> None:
        #             90     101    90     160=set+reset  101   90    160    90
        got = self.latch([90.0, 101.0, 90.0, 160.0, 101.0, 90.0, 160.0, 90.0])
        self.assertEqual(got, [False, True, True, False, True, True, False, False])

    def test_reset_wins_when_both_are_true(self) -> None:
        self.assertEqual(self.latch([101.0, 200.0, 200.0, 101.0]), [True, False, False, True])

    def test_no_value_reset_keeps_the_state_and_no_value_set_does_nothing(self) -> None:
        # reset = SMA(3) > 150 has no value on bars 0-1; set = close > 100 is true throughout
        nodes, edges = sink("a1", "l", "out")
        probe = run(
            [
                *gt_bool("s", 100)[0],
                n("m", "sma", period=3),
                n("c", "constant", value=150),
                n("r", "greater_than"),
                n("l", "latch"),
                *nodes,
            ],
            [
                *gt_bool("s", 100)[1],
                e("px", "value", "m", "input"),
                e("m", "value", "r", "a"),
                e("c", "value", "r", "b"),
                e("s", "out", "l", "set"),
                e("r", "out", "l", "reset"),
                *edges,
            ],
            [101.0] * 5,
        )
        # D7: a Reset with no value keeps the state (like Counter), so the Set works at once
        self.assertEqual(probe.out("l", "out"), [True, True, True, True, True])
        # set with no value (SMA based) and reset known: nothing is set
        nodes, edges = sink("a1", "l", "out")
        probe = run(
            [
                n("m", "sma", period=3),
                n("c", "constant", value=100),
                n("s", "greater_than"),
                *gt_bool("r", 1000)[0],
                n("l", "latch"),
                *nodes,
            ],
            [
                e("px", "value", "m", "input"),
                e("m", "value", "s", "a"),
                e("c", "value", "s", "b"),
                *gt_bool("r", 1000)[1],
                e("s", "out", "l", "set"),
                e("r", "out", "l", "reset"),
                *edges,
            ],
            [101.0] * 4,
        )
        self.assertEqual(probe.out("l", "out"), [False, False, True, True])


class TestBarsSince(unittest.TestCase):
    def test_none_before_the_first_true_then_counts(self) -> None:
        closes = [90.0, 90.0, 101.0, 90.0, 90.0, 101.0, 101.0, 90.0]
        gnodes, gedges = gt_bool("g", 100)
        nodes, edges = sink("a1", "s", "value", series=True)
        probe = run(
            [*gnodes, n("s", "bars_since"), *nodes],
            [*gedges, e("g", "out", "s", "a"), *edges],
            closes,
        )
        self.assertEqual(probe.out("s", "value"), [None, None, 0.0, 1.0, 2.0, 0.0, 0.0, 1.0])

    def test_an_input_without_value_gives_no_value_but_the_count_goes_on(self) -> None:
        # bool = SMA(2) > 0 has no value on bar 0; a True on bar 1, so 0, 1, 2 afterwards
        nodes, edges = sink("a1", "s", "value", series=True)
        probe = run(
            [
                n("m", "sma", period=2),
                n("z", "constant", value=0),
                n("g", "greater_than"),
                n("s", "bars_since"),
                *nodes,
            ],
            [
                e("px", "value", "m", "input"),
                e("m", "value", "g", "a"),
                e("z", "value", "g", "b"),
                e("g", "out", "s", "a"),
                *edges,
            ],
            [5.0, 5.0, 5.0],
        )
        self.assertEqual(probe.out("s", "value"), [None, 0.0, 0.0])


class TestCounter(unittest.TestCase):
    def test_count_and_reset_with_reset_winning(self) -> None:
        #  101 101 90 101 200(event+reset) 101 101
        closes = [101.0, 101.0, 90.0, 101.0, 200.0, 101.0, 101.0]
        ev, rs = gt_bool("e", 100), gt_bool("r", 150)
        nodes, edges = sink("a1", "c", "value", series=True)
        probe = run(
            [*ev[0], *rs[0], n("c", "counter"), *nodes],
            [*ev[1], *rs[1], e("e", "out", "c", "event"), e("r", "out", "c", "reset"), *edges],
            closes,
        )
        self.assertEqual(probe.out("c", "value"), [1.0, 2.0, 2.0, 3.0, 0.0, 1.0, 2.0])

    def test_reset_is_optional(self) -> None:
        ev = gt_bool("e", 100)
        nodes, edges = sink("a1", "c", "value", series=True)
        probe = run(
            [*ev[0], n("c", "counter"), *nodes],
            [*ev[1], e("e", "out", "c", "event"), *edges],
            [90.0, 101.0, 101.0, 90.0, 101.0],
        )
        self.assertEqual(probe.out("c", "value"), [0.0, 1.0, 2.0, 2.0, 3.0])


class TestOncePer(unittest.TestCase):
    def day_run(self, per: str, flags: list[bool], **bar_kw: Any) -> list:
        gnodes, gedges = gt_bool("g", 100)
        nodes, edges = sink("a1", "o", "out")
        closes = [101.0 if f else 99.0 for f in flags]
        interval = bar_kw.get("interval", "1-MINUTE")
        probe = Probe(
            doc(
                [*gnodes, n("o", "once_per", per=per), *nodes],
                [*gedges, e("g", "out", "o", "a"), *edges],
                interval,
            ),
            make_bars(closes, **bar_kw),
        )
        return probe.out("o", "out")

    def test_per_bar_is_the_identity(self) -> None:
        flags = [True, True, False, True]
        self.assertEqual(self.day_run("bar", flags), flags)

    def test_per_day_across_utc_midnight(self) -> None:
        # bars close at 23:57, 23:58, 23:59, 00:00 (still the old day: it ended there), 00:01, 00:02, ...
        start = MIDNIGHT - 4 * 60 * SEC  # first bar closes 23:57
        flags = [False, True, True, True, True, False, True, True]
        got = self.day_run("day", flags, start_ns=start)
        #                 F      first   2nd   3rd(00:00,old day)  00:01 new day  F   again  again
        self.assertEqual(got, [False, True, False, False, True, False, False, False])

    def test_second_candles_across_utc_midnight(self) -> None:
        # Patch 1.1b: 5-second INTERNAL candles; closes 23:59:50, :55, 00:00:00 (old day), :05, :10
        start = MIDNIGHT - 15 * SEC
        flags = [True, True, True, True, False, True]
        got = self.day_run(
            "day",
            flags,
            start_ns=start,
            step_secs=5,
            interval="5-SECOND",
            source="INTERNAL",
        )
        self.assertEqual(got, [True, False, False, True, False, False])
        got = self.day_run(
            "bar", flags, start_ns=start, step_secs=5, interval="5-SECOND", source="INTERNAL"
        )
        self.assertEqual(got, flags)

    def test_a_day_without_true_does_not_block_the_next(self) -> None:
        # one bar per 6 hours; closes: 00:00 (the old day), 06:00, 12:00, 18:00, 24:00 (day 0 still),
        # then day 1 at 06:00, 12:00, 18:00, 24:00, then day 2 at 06:00
        start = MIDNIGHT - 6 * 3600 * SEC
        flags = [False, False, True, True, True, False, True, True, False, True]
        got = self.day_run("day", flags, start_ns=start, step_secs=6 * 3600)
        self.assertEqual(got, [False, False, True, False, False, False, True, False, False, True])

    def test_no_value_input_gives_false(self) -> None:
        nodes, edges = sink("a1", "o", "out")
        probe = run(
            [
                n("m", "sma", period=3),
                n("z", "constant", value=0),
                n("g", "greater_than"),
                n("o", "once_per", per="day"),
                *nodes,
            ],
            [
                e("px", "value", "m", "input"),
                e("m", "value", "g", "a"),
                e("z", "value", "g", "b"),
                e("g", "out", "o", "a"),
                *edges,
            ],
            [5.0] * 5,
        )
        self.assertEqual(probe.out("o", "out"), [False, False, True, False, False])


# ---- a plain-Python oracle over a long random series --------------------------------------
def oracle(closes: list[float], ts: list[int]) -> dict[str, list]:
    """
    Every block re-implemented straight from its definition (no shared code with the generator).
    """
    count = len(closes)
    out: dict[str, list] = {}
    out["between"] = [30 <= c <= 70 for c in closes]
    out["outside"] = [c < 30 or c > 70 for c in closes]

    def window(kind: str, k: int) -> list:
        res: list = []
        for t in range(count):
            if t < k:
                res.append(None)
                continue
            xs = closes[t - k : t + 1]
            if kind == "rising":
                res.append(all(xs[i + 1] > xs[i] for i in range(k)))
            else:
                res.append(all(xs[i + 1] < xs[i] for i in range(k)))
        return res

    out["rising"] = window("rising", 3)
    out["falling"] = window("falling", 3)
    for direction in ("up", "down", "either"):
        res = []
        for t in range(count):
            if t < 5 or closes[t - 5] == 0:
                res.append(None)
                continue
            ch = (closes[t] - closes[t - 5]) / abs(closes[t - 5]) * 100.0
            res.append({"up": ch >= 1.5, "down": ch <= -1.5, "either": abs(ch) >= 1.5}[direction])
        out[f"changed_{direction}"] = res
    # up bar: no value on the first bar (close[1] does not exist yet)
    sig: list = [None] + [closes[t] > closes[t - 1] for t in range(1, count)]
    out["true_for"] = [
        None if t < 2 or None in sig[t - 2 : t + 1] else all(sig[t - 2 : t + 1])
        for t in range(count)
    ]
    reset = [c < 45 for c in closes]
    state, latch = False, []
    for t in range(count):
        if reset[t]:
            state = False
        elif sig[t]:
            state = True
        latch.append(state)
    out["latch"] = latch
    # D7: a Reset with no value keeps the state (reset = SMA(50) < 48 has no value on bars 0..48,
    # while the latch is already set by `sig` there)
    reset2: list = [None if t < 49 else sum(closes[t - 49 : t + 1]) / 50 < 48 for t in range(count)]
    state, latch2 = False, []
    for t in range(count):
        if reset2[t] is True:
            state = False
        elif sig[t]:
            state = True
        latch2.append(state)
    out["latch_none_reset"] = latch2
    # the pre-D7 rule (a Reset with no value forces False), only to prove the series tells them apart
    state, old_rule = False, []
    for t in range(count):
        if reset2[t] is None or reset2[t]:
            state = False
        elif sig[t]:
            state = True
        old_rule.append(state)
    out["latch_old_rule"] = old_rule
    out["reset2"] = reset2
    since, last = [], None
    for t in range(count):
        if sig[t] is True:
            last = t
        since.append(None if last is None else float(t - last))
    out["bars_since"] = since
    cnt, run_count = [], 0
    for t in range(count):
        if reset[t]:
            run_count = 0
        elif sig[t]:
            run_count += 1
        cnt.append(float(run_count))
    out["counter"] = cnt
    day_of = [(x - 1) // (86_400 * SEC) for x in ts]
    seen: set[int] = set()
    gate = []
    for t in range(count):
        first = sig[t] is True and day_of[t] not in seen
        if sig[t] is True:
            seen.add(day_of[t])
        gate.append(first)
    out["once_day"] = gate
    out["once_bar"] = [v is True for v in sig]
    return out


class TestOracle(unittest.TestCase):
    def test_every_block_equals_the_oracle_on_a_long_series(self) -> None:
        rng = random.Random(24)
        closes, price = [], 50.0
        for _ in range(3000):
            price = min(
                95.0, max(5.0, round(price + rng.choice((-2.0, -1.0, 0.0, 0.0, 1.0, 2.0)), 1))
            )
            closes.append(price)
        bars = make_bars(closes, start_ns=MIDNIGHT - 600 * 60 * SEC, step_secs=60)
        ts = [int(b.ts_event) for b in bars]
        nodes = [
            n("prev", "calculus", expr="close[1]"),
            n("up", "greater_than"),
            n("c45", "constant", value=45),
            n("rst", "less_than"),
            n("bt", "between", low=30, high=70),
            n("ot", "outside", low=30, high=70),
            n("ri", "rising", bars=3),
            n("fa", "falling", bars=3),
            n("cu", "changed_pct", percent=1.5, bars=5, direction="up"),
            n("cd", "changed_pct", percent=1.5, bars=5, direction="down"),
            n("ce", "changed_pct", percent=1.5, bars=5, direction="either"),
            n("tf", "true_for", bars=3),
            n("la", "latch"),
            n("m3", "sma", period=50),
            n("c40", "constant", value=48),
            n("rst2", "less_than"),
            n("la2", "latch"),
            n("bs", "bars_since"),
            n("ct", "counter"),
            n("od", "once_per", per="day"),
            n("ob", "once_per", per="bar"),
        ]
        edges = [
            e("px", "value", "prev", "a"),
            e("px", "value", "up", "a"),
            e("prev", "value", "up", "b"),
            e("px", "value", "rst", "a"),
            e("c45", "value", "rst", "b"),
        ]
        sinks: list[tuple[str, str]] = []
        for blk in ("bt", "ot", "ri", "fa", "cu", "cd", "ce"):
            edges.append(e("px", "value", blk, "input"))
        edges += [
            e("up", "out", "tf", "a"),
            e("up", "out", "la", "set"),
            e("rst", "out", "la", "reset"),
            e("px", "value", "m3", "input"),
            e("m3", "value", "rst2", "a"),
            e("c40", "value", "rst2", "b"),
            e("up", "out", "la2", "set"),
            e("rst2", "out", "la2", "reset"),
            e("up", "out", "bs", "a"),
            e("up", "out", "ct", "event"),
            e("rst", "out", "ct", "reset"),
            e("up", "out", "od", "a"),
            e("up", "out", "ob", "a"),
        ]
        for blk, port in [
            ("bt", "out"),
            ("ot", "out"),
            ("ri", "out"),
            ("fa", "out"),
            ("cu", "out"),
            ("cd", "out"),
            ("ce", "out"),
            ("tf", "out"),
            ("la", "out"),
            ("la2", "out"),
            ("od", "out"),
            ("ob", "out"),
        ]:
            sinks.append((blk, port))
        extra_nodes, extra_edges = [], []
        for blk, port in sinks:
            a, b = sink(f"k_{blk}", blk, port)
            extra_nodes += a
            extra_edges += b
        for blk in ("bs", "ct"):
            a, b = sink(f"k_{blk}", blk, "value", series=True)
            extra_nodes += a
            extra_edges += b
        probe = Probe(doc([*nodes, *extra_nodes], [*edges, *extra_edges]), bars)
        want = oracle(closes, ts)
        pairs = {
            "bt": ("between", "out"),
            "ot": ("outside", "out"),
            "ri": ("rising", "out"),
            "fa": ("falling", "out"),
            "cu": ("changed_up", "out"),
            "cd": ("changed_down", "out"),
            "ce": ("changed_either", "out"),
            "tf": ("true_for", "out"),
            "la": ("latch", "out"),
            "la2": ("latch_none_reset", "out"),
            "bs": ("bars_since", "value"),
            "ct": ("counter", "value"),
            "od": ("once_day", "out"),
            "ob": ("once_bar", "out"),
        }
        compared = 0
        for blk, (key, port) in pairs.items():
            got = probe.out(blk, port)
            self.assertEqual(got, want[key], blk)
            compared += len(got)
            # not vacuous: both outcomes occur (counters: more than a few distinct values)
            self.assertGreater(len({repr(v) for v in got}), 1, blk)
        # the no-value Reset really matters: the latch is True while its Reset has no value, and the
        # pre-D7 rule would have given a different series
        got_la2 = probe.out("la2", "out")
        self.assertTrue(any(v and r is None for v, r in zip(got_la2, want["reset2"], strict=True)))
        self.assertNotEqual(got_la2, want["latch_old_rule"])
        self.assertTrue(any(r is True for r in want["reset2"]))
        # a day boundary was really crossed (more than one UTC day in the series)
        self.assertGreater(len({(t - 1) // (86_400 * SEC) for t in ts}), 2)
        self.assertEqual(sum(1 for v in probe.out("od", "out") if v is True), 3)
        print(f"oracle: {len(pairs)} blocks, {compared} output values compared exactly")


# ---- registry / compile / validation --------------------------------------------------------
class TestRegistry(unittest.TestCase):
    def test_blocks_are_in_the_catalog_after_the_pack(self) -> None:
        types = list(NODE_SPECS)
        # Patch 2.6 appends its four blocks after these, Patch 2.4c-1 its eight after those
        after = len(direction_pack.TYPES) + len(execution_pack.TYPES)
        self.assertEqual(types[-len(NEW_TYPES) - after : -after], list(NEW_TYPES))
        for t in NEW_TYPES:
            spec = NODE_SPECS[t]
            self.assertIn(spec.category, ("condition", "logic"), t)
            self.assertTrue(spec.description)

    def test_ports_and_param_ranges(self) -> None:
        for t in NEW_TYPES:
            spec = NODE_SPECS[t]
            for port in spec.outputs:
                self.assertIsNone(port.range, (t, port.name))  # bool / counts: no price scale
            for p in spec.params:
                if p.type == "int":
                    self.assertEqual((p.min, p.max, p.ref), (1, 500, "static"), (t, p.name))
                if p.type == "float":
                    self.assertEqual(p.ref, "static")
        self.assertEqual([p.type for p in NODE_SPECS["between"].outputs], ["bool"])
        self.assertEqual([p.type for p in NODE_SPECS["bars_since"].outputs], ["series"])
        self.assertEqual([p.type for p in NODE_SPECS["counter"].outputs], ["series"])
        counter_inputs = {p.name: p.required for p in NODE_SPECS["counter"].inputs}
        self.assertEqual(counter_inputs, {"event": True, "reset": False})
        self.assertEqual([p.name for p in NODE_SPECS["latch"].inputs], ["set", "reset"])
        self.assertEqual(
            NODE_SPECS["changed_pct"].param("direction").choices, ("up", "down", "either")
        )
        self.assertEqual(NODE_SPECS["once_per"].param("per").choices, ("bar", "day"))

    def test_compiler_version_is_19(self) -> None:
        self.assertEqual(codegen.COMPILER_VERSION, 30)
        self.assertEqual(set(conditions_pack.TYPES), set(NEW_TYPES))
        self.assertTrue(set(NEW_TYPES) <= set(registry.NODE_SPECS))

    def test_every_block_compiles_with_defaults_safely_and_deterministically(self) -> None:
        for t in NEW_TYPES:
            spec = NODE_SPECS[t]
            nodes, edges = [n("b", t)], []
            for port in spec.inputs:
                if not port.required:
                    continue
                if port.type == "series":
                    edges.append(e("px", "value", "b", port.name))
                else:
                    g = gt_bool(f"g_{port.name}", 100)
                    nodes += g[0]
                    edges += [*g[1], e(f"g_{port.name}", "out", "b", port.name)]
            out = spec.outputs[0]
            a, b = sink("a1", "b", out.name, series=out.type == "series")
            raw = doc([*nodes, *a], [*edges, *b])
            first = compile_ok(raw)
            self.assertEqual(safety.check_source(first.code), [], t)
            self.assertEqual(first.code, compile_ok(copy.deepcopy(raw)).code, t)
            self.assertIn(f"# node {t}: b", first.code)
            self.assertNotIn("import deque", first.code)
            self.assertIn("compiler v30", first.code)


class TestVariables(unittest.TestCase):
    def graph_with(self, block: dict, source_port: str = "input") -> dict:
        t = block["type"]
        nodes, edges = [block], []
        for port in NODE_SPECS[t].inputs:
            if port.type == "series":
                edges.append(e("px", "value", "b", port.name))
            elif port.required:
                g = gt_bool(f"g_{port.name}", 100)
                nodes += g[0]
                edges += [*g[1], e(f"g_{port.name}", "out", "b", port.name)]
        out = NODE_SPECS[t].outputs[0]
        a, b = sink("a1", "b", out.name, series=out.type == "series")
        return doc([*nodes, *a], [*edges, *b])

    def with_var(self, block: dict, kind: str, value: float, **extra: Any) -> dict:
        raw = self.graph_with(block)
        raw["nodes"].append(n("v", "variable", name="v", kind=kind, value=value, **extra))
        return raw

    def test_every_number_parameter_accepts_a_constant_variable(self) -> None:
        for t in NEW_TYPES:
            for p in NODE_SPECS[t].params:
                if p.type == "enum":
                    continue
                with self.subTest(block=t, param=p.name):
                    block = n("b", t, **{p.name: "$v"})
                    result = compile_ok(self.with_var(block, "constant", float(p.default)))
                    if p.type == "int":
                        self.assertIn("int(self._v", result.code)
                    else:
                        self.assertIn("self._v", result.code)
                    self.assertEqual(safety.check_source(result.code), [])

    def test_variable_n_sets_the_window_and_the_warmup(self) -> None:
        block = n("b", "rising", bars="$v")
        raw = self.with_var(block, "constant", 4)
        result = compile_ok(raw)
        self.assertIn("int(self._v", result.code)
        self.assertEqual(
            result.info["warmup_bars"],
            compile_ok(self.graph_with(n("b", "rising", bars=4))).info["warmup_bars"],
        )
        # an input variable counts at its largest allowed value
        raw = self.with_var(block, "input", 4, min=1, max=40, integer=True)
        self.assertEqual(
            compile_ok(raw).info["warmup_bars"],
            compile_ok(self.graph_with(n("b", "rising", bars=40))).info["warmup_bars"],
        )
        # and the generated module really uses the variable's value
        probe = Probe(
            self.with_var(n("b", "rising", bars="$v"), "constant", 2),
            make_bars([1.0, 2.0, 3.0, 3.0]),
        )
        self.assertEqual(probe.out("b", "out"), [None, None, True, False])

    def test_dynamic_variables_and_out_of_range_values_are_refused(self) -> None:
        raw = self.graph_with(n("b", "rising", bars="$v"))
        raw["nodes"].append(n("v", "variable", name="v", kind="calculated", expr="close"))
        self.assertFalse(compile_graph(raw).ok)
        for bad in (0.0, 501.0):
            self.assertFalse(
                compile_graph(self.with_var(n("b", "rising", bars="$v"), "constant", bad)).ok
            )
        self.assertFalse(
            compile_graph(self.with_var(n("b", "changed_pct", percent="$v"), "constant", 0.0)).ok
        )

    def test_low_high_through_variables(self) -> None:
        raw = self.graph_with(n("b", "between", low="$v", high=70))
        raw["nodes"].append(n("v", "variable", name="v", kind="constant", value=80))
        result = compile_graph(raw)
        self.assertFalse(result.ok)
        self.assertIn("low must be <= high", result.issues[0].message)
        # an input variable: ok by default, re-checked in the module and for a run's input values
        raw = self.graph_with(n("b", "between", low="$v", high=70))
        raw["nodes"].append(n("v", "variable", name="v", kind="input", value=30, min=0, max=100))
        code = compile_ok(raw).code
        self.assertIn("raise ValueError('between: low must be <= high')", code)
        from platform_api.compiler.variables import check_input_combination

        self.assertIsNone(check_input_combination(raw, {"v": 40.0}))
        message = check_input_combination(raw, {"v": 90.0})
        self.assertIsNotNone(message)
        assert message is not None
        self.assertIn("low must be <= high", message)

    def test_the_bounds_of_n_and_percent_are_validated(self) -> None:
        for t, param, bad in (
            ("rising", "bars", 0),
            ("rising", "bars", 501),
            ("falling", "bars", 0),
            ("changed_pct", "bars", 501),
            ("changed_pct", "percent", 0),
            ("changed_pct", "percent", -1),
            ("true_for", "bars", 0),
            ("true_for", "bars", 501),
        ):
            with self.subTest(t=t, param=param, bad=bad):
                self.assertFalse(compile_graph(self.graph_with(n("b", t, **{param: bad}))).ok)
        for t, param, good in (
            ("rising", "bars", 1),
            ("rising", "bars", 500),
            ("true_for", "bars", 500),
        ):
            self.assertTrue(compile_graph(self.graph_with(n("b", t, **{param: good}))).ok)
        self.assertFalse(
            compile_graph(self.graph_with(n("b", "changed_pct", direction="sideways"))).ok
        )
        self.assertFalse(compile_graph(self.graph_with(n("b", "once_per", per="week"))).ok)


class TestWarmup(unittest.TestCase):
    def warmup(self, block: dict) -> int:
        raw = TestVariables().graph_with(block)
        return compile_ok(raw).info["warmup_bars"]

    def test_window_blocks_extend_the_warmup(self) -> None:
        base = self.warmup(n("b", "between"))
        for t in ("rising", "falling", "changed_pct"):
            self.assertEqual(self.warmup(n("b", t, bars=7)), base + 7, t)
        self.assertEqual(self.warmup(n("b", "true_for", bars=7)), base + 6)

    def test_window_blocks_are_not_counted_as_indicators(self) -> None:
        raw = TestVariables().graph_with(n("b", "rising", bars=3))
        result = compile_ok(raw)
        self.assertEqual(result.info["indicator_count"], 0)
        self.assertIn("self._indicators = []", result.code)

    def test_warmup_matches_the_first_answer(self) -> None:
        # the first bar with a value is bar index warmup-1 relative to the series input
        for t, bars in (("rising", 4), ("changed_pct", 4), ("true_for", 4)):
            block = n("b", t, bars=bars)
            raw = TestVariables().graph_with(block)
            probe = Probe(raw, make_bars([float(100 + (i % 3)) for i in range(12)]))
            first = next(i for i, v in enumerate(probe.out("b", "out")) if v is not None)
            base = self.warmup(n("b", "between"))
            self.assertEqual(first + 1, self.warmup(block) - base + 1, t)


if __name__ == "__main__":
    unittest.main()
