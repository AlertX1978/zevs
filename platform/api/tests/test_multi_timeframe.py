"""
Patch 2.4d-1: the multi-timeframe Bars block - registry, validation, warm-up, code generation,
backward compatibility. No network.
"""

from __future__ import annotations

import copy
import json
import os
import re
import unittest
from pathlib import Path
from typing import Any

from platform_api.compiler import compile_graph, registry, safety, timeframes

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))


def load(name: str) -> dict[str, Any]:
    return json.loads((GOLDEN / f"{name}.graph.json").read_text())


def bars_node(g: dict[str, Any]) -> dict[str, Any]:
    return next(n for n in g["nodes"] if n["type"] == "bars")


def codes(result: Any, severity: str = "error") -> list[str]:
    return [i.code for i in result.issues if i.severity == severity]


def with_bars(g: dict[str, Any], **params: Any) -> dict[str, Any]:
    g = copy.deepcopy(g)
    bars_node(g)["params"].update(params)
    return g


class TestRegistry(unittest.TestCase):
    def test_bars_has_four_timeframe_slots_and_ports(self) -> None:
        spec = registry.NODE_SPECS["bars"]
        self.assertEqual([p.name for p in spec.outputs], ["bar", "bar_2", "bar_3", "bar_4"])
        self.assertEqual(
            [p.name for p in spec.params],
            [
                "instrument_id",
                "interval",
                "interval_2",
                "interval_3",
                "interval_4",
                "trigger_interval",
            ],
        )
        self.assertEqual(spec.param("interval_2").default, "")
        self.assertEqual(spec.param("interval").default, "1-MINUTE")  # unchanged
        self.assertEqual(spec.param("interval_3").choices[0], "")
        self.assertEqual(
            set(spec.param("trigger_interval").choices) - {""}, set(registry.STRATEGY_INTERVALS)
        )


class TestSingleTimeframeUnchanged(unittest.TestCase):
    def test_golden_graphs_keep_their_hash_with_or_without_the_new_defaults(self) -> None:
        for name in ("ema_cross", "rsi_reversion", "ema_cross_5s", "vp_session"):
            with self.subTest(graph=name):
                plain = load(name)
                explicit = with_bars(
                    plain,
                    interval_2="",
                    interval_3="",
                    interval_4="",
                    trigger_interval="",
                )
                a, b = compile_graph(plain), compile_graph(explicit)
                self.assertTrue(a.ok and b.ok)
                self.assertEqual(a.graph_sha256, b.graph_sha256)
                self.assertEqual(a.code_sha256, b.code_sha256)
                self.assertNotIn("timeframes", a.info)
                self.assertNotIn("_Aggregator", a.code or "")
                self.assertNotIn("BASE_INTERVAL_NS", a.code or "")

    def test_a_trigger_equal_to_the_only_timeframe_is_the_same_graph(self) -> None:
        plain = load("ema_cross")
        trig = with_bars(plain, trigger_interval=bars_node(plain)["params"]["interval"])
        self.assertEqual(compile_graph(plain).code, compile_graph(trig).code)

    def test_every_golden_snapshot_is_the_compiler_output(self) -> None:
        for path in sorted(GOLDEN.glob("*.graph.json")):
            name = path.name.removesuffix(".graph.json")
            with self.subTest(graph=name):
                result = compile_graph(json.loads(path.read_text()))
                self.assertTrue(result.ok, codes(result))
                self.assertEqual((GOLDEN / f"{name}.py").read_text(), result.code)

    def test_single_interval_keeps_its_port_name(self) -> None:
        g = load("ema_cross")
        self.assertEqual(
            {e["source_port"] for e in g["edges"] if e["source"] == bars_node(g)["id"]}, {"bar"}
        )
        self.assertTrue(compile_graph(g).ok)


class TestCompileMultiTimeframe(unittest.TestCase):
    def setUp(self) -> None:
        self.g = load("mtf_trend_filter")
        self.result = compile_graph(self.g)

    def test_compiles_and_reports_the_timeframes(self) -> None:
        r = self.result
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        info = r.info
        self.assertEqual(info["interval"], "1-MINUTE")  # the base (shortest) series
        self.assertEqual(info["bar_type"], "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL")
        self.assertEqual(info["trigger_interval"], "1-MINUTE")
        self.assertEqual(
            [
                (t["slot"], t["port"], t["interval"], t["trigger"], t["bars_per_bar"])
                for t in info["timeframes"]
            ],
            [
                (1, "bar", "1-MINUTE", True, 1),
                (2, "bar_2", "15-MINUTE", False, 15),
                (3, "bar_3", "1-HOUR", False, 60),
            ],
        )
        # slowest block: EMA(6) of 1h bars = 360 base bars, + up to 59 base bars lost to alignment
        self.assertEqual(info["warmup_bars"], 419)
        self.assertEqual(r.compiler_version, 30)
        self.assertEqual(safety.check_source(r.code or ""), [])

    def test_one_subscription_and_the_aggregator_in_the_code(self) -> None:
        code = self.result.code or ""
        self.assertEqual(code.count("subscribe_bars("), 1)
        self.assertEqual(code.count("request_bars("), 1)
        self.assertIn("class _Aggregator", code)
        self.assertIn("TRIGGER_SLOT = 1", code)
        self.assertIn("(2, _Aggregator(900000000000, BASE_INTERVAL_NS))", code)
        self.assertIn("(3, _Aggregator(3600000000000, BASE_INTERVAL_NS))", code)

    def test_compile_is_deterministic(self) -> None:
        again = compile_graph(copy.deepcopy(self.g))
        self.assertEqual(again.code_sha256, self.result.code_sha256)

    def test_trigger_defaults_to_timeframe_one(self) -> None:
        g = with_bars(self.g, trigger_interval="")
        r = compile_graph(g)
        self.assertTrue(r.ok)
        self.assertEqual(r.info["trigger_interval"], "1-MINUTE")
        self.assertEqual(
            r.code,
            self.result.code.replace(  # only the hash line differs
                self.result.graph_sha256 or "", r.graph_sha256 or ""
            ),
        )

    def test_slower_trigger_compiles_with_the_fast_series_as_base(self) -> None:
        r = compile_graph(load("mtf_slow_trigger"))
        self.assertTrue(r.ok)
        self.assertEqual(r.info["interval"], "1-MINUTE")
        self.assertEqual(r.info["trigger_interval"], "15-MINUTE")
        self.assertIn("TRIGGER_SLOT = 2", r.code or "")
        self.assertIn("BASE_SLOT = 1", r.code or "")
        # the 1-minute filter runs in its own function, the rules in the 15-minute evaluation
        self.assertIn("def _process_tf1(", r.code or "")
        self.assertNotIn("def _process_tf2(", r.code or "")

    def test_slowest_timeframe_drives_the_warmup(self) -> None:
        g = with_bars(self.g, interval_3="4-HOUR")
        r = compile_graph(g)
        self.assertTrue(r.ok)
        self.assertEqual(r.info["warmup_bars"], 6 * 240 + 239)
        g = with_bars(self.g, interval_3="1-DAY")
        r = compile_graph(g)
        self.assertTrue(r.ok)
        self.assertEqual(r.info["warmup_bars"], 6 * 1440 + 1439)
        self.assertIn("mtf_warmup_long", codes(r, "warning"))

    def test_a_warmup_beyond_the_limit_is_refused(self) -> None:
        g = with_bars(self.g, interval_3="1-DAY")
        for n in g["nodes"]:
            if n["id"] == "s60":
                n["params"]["period"] = 200
        r = compile_graph(g)
        self.assertFalse(r.ok)
        self.assertIn("mtf_warmup_too_long", codes(r))

    def test_second_candles_with_a_minute_timeframe(self) -> None:
        r = compile_graph(load("mtf_seconds_minute"))
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        self.assertEqual(r.info["bar_type"], "BTCUSDT-LINEAR.BYBIT-5-SECOND-LAST-INTERNAL")
        self.assertTrue(r.info["second_bars"])
        self.assertIn("_first_bar_pending", r.code or "")
        self.assertNotIn("request_bars(", r.code or "")  # second candles have no history
        # EMA(6) of 1-minute bars = 72 five-second candles, + 11 lost to alignment
        self.assertEqual(r.info["warmup_bars"], 6 * 12 + 11)
        self.assertEqual(r.info["live_warmup_seconds"], (6 * 12 + 11 + 1) * 5)


class TestValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.g = load("mtf_trend_filter")

    def test_duplicate_timeframes(self) -> None:
        r = compile_graph(with_bars(self.g, interval_2="1-MINUTE"))
        self.assertFalse(r.ok)
        self.assertIn("duplicate_timeframe", codes(r))
        r = compile_graph(with_bars(self.g, interval_3="15-MINUTE"))
        self.assertIn("duplicate_timeframe", codes(r))

    def test_trigger_must_be_selected(self) -> None:
        r = compile_graph(with_bars(self.g, trigger_interval="4-HOUR"))
        self.assertFalse(r.ok)
        self.assertIn("trigger_not_selected", codes(r))
        # a single-timeframe graph cannot name a trigger it does not have either
        r = compile_graph(with_bars(load("ema_cross"), trigger_interval="5-MINUTE"))
        self.assertIn("trigger_not_selected", codes(r))

    def test_at_most_four_timeframes(self) -> None:
        ok = with_bars(self.g, interval_4="4-HOUR")
        self.assertTrue(compile_graph(ok).ok)  # four is fine
        r = compile_graph(with_bars(self.g, interval_4="4-HOUR", interval_5="1-DAY"))
        self.assertFalse(r.ok)
        self.assertIn("unknown_param", codes(r))

    def test_unknown_interval_value(self) -> None:
        r = compile_graph(with_bars(self.g, interval_2="7-MINUTE"))
        self.assertIn("bad_param", codes(r))

    def test_timeframes_must_divide_by_the_shortest(self) -> None:
        r = compile_graph(
            with_bars(
                self.g,
                interval="3-MINUTE",
                interval_2="5-MINUTE",
                interval_3="",
                trigger_interval="3-MINUTE",
            )
        )
        self.assertFalse(r.ok)
        self.assertIn("timeframe_not_multiple", codes(r))
        # 3m with 15m and 1h divides evenly
        g = with_bars(
            self.g,
            interval="3-MINUTE",
            interval_2="15-MINUTE",
            interval_3="1-HOUR",
            trigger_interval="3-MINUTE",
        )
        self.assertTrue(compile_graph(g).ok)

    def test_edge_from_an_unconfigured_slot(self) -> None:
        g = with_bars(self.g, interval_3="")
        r = compile_graph(g)
        self.assertFalse(r.ok)
        issue = next(i for i in r.issues if i.code == "unconfigured_port")
        self.assertEqual((issue.node_id, issue.port), ("src", "bar_3"))
        # slot 4 was never configured
        g = copy.deepcopy(self.g)
        g["edges"].append(
            {"source": "src", "source_port": "bar_4", "target": "px1", "target_port": "bar"}
        )
        self.assertIn("unconfigured_port", codes(compile_graph(g)))

    def test_one_timeframe_graph_cannot_use_a_second_port(self) -> None:
        g = load("ema_cross")
        g["edges"][0]["source_port"] = "bar_2"
        self.assertIn("unconfigured_port", codes(compile_graph(g)))

    def test_unused_timeframe_is_a_warning(self) -> None:
        g = copy.deepcopy(self.g)
        g["edges"] = [e for e in g["edges"] if e["source_port"] != "bar_2"]
        g["nodes"] = [n for n in g["nodes"] if n["id"] not in ("px15", "e15", "above15", "e2")]
        g["edges"] = [e for e in g["edges"] if e["target"] not in ("e2", "px15", "e15", "above15")]
        g["edges"] += [
            {"source": "e1", "source_port": "out", "target": "buy", "target_port": "when"}
        ]
        g["edges"] = [e for e in g["edges"] if not (e["target"] == "buy" and e["source"] == "e2")]
        r = compile_graph(g)
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        warn = [i for i in r.issues if i.code == "unused_timeframe"]
        self.assertEqual([(i.node_id, i.port) for i in warn], [("src", "bar_2")])

    def test_a_precise_volume_profile_must_use_the_trigger_timeframe(self) -> None:
        # Patch D44: Rolling / Session profiles work on ANY timeframe's port (see test_d44_timeframe_blocks);
        # the trade-fed Precise profile keeps its place on the trigger timeframe
        g = copy.deepcopy(self.g)
        g["nodes"].append(
            {
                "id": "vp",
                "type": "volume_profile_poc",
                "params": {"mode": "precise"},
            }
        )
        g["edges"].append(
            {"source": "src", "source_port": "bar_2", "target": "vp", "target_port": "bar"}
        )
        g["nodes"].append({"id": "gt", "type": "greater_than", "params": {}})
        g["edges"] += [
            {"source": "vp", "source_port": "poc", "target": "gt", "target_port": "a"},
            {"source": "px1", "source_port": "value", "target": "gt", "target_port": "b"},
            {"source": "gt", "source_port": "out", "target": "sell", "target_port": "when"},
        ]
        g["edges"] = [e for e in g["edges"] if not (e["target"] == "sell" and e["source"] == "dn")]
        r = compile_graph(g)
        self.assertIn("mtf_volume_profile", codes(r))
        # fed by the trigger timeframe it is fine
        for e in g["edges"]:
            if e["target"] == "vp":
                e["source_port"] = "bar"
        self.assertNotIn("mtf_volume_profile", codes(compile_graph(g)))

    def test_a_cross_on_another_timeframe_is_a_held_event_warning(self) -> None:
        g = load("mtf_slow_trigger")
        g = with_bars(g, trigger_interval="15-MINUTE")
        # make the cross run on the 1-minute series: wire the 1m price into the EMAs
        g["edges"] = [
            e if not (e["source"] == "px15") else {**e, "source": "px1"} for e in g["edges"]
        ]
        r = compile_graph(g)
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        self.assertIn("mtf_held_event", codes(r, "warning"))

    def test_a_bad_bar_type_is_refused_by_the_strategy_itself(self) -> None:
        code = compile_graph(self.g).code or ""
        self.assertIn("BASE_BAR_SUFFIX not in str(config.bar_type)", code)


class TestAggregatorRuntime(unittest.TestCase):
    """
    The embedded `_Aggregator` on hand-made bars (the independent-oracle comparison on 2,500
    fixture bars is in the backtester tests).
    """

    def setUp(self) -> None:
        scope: dict[str, Any] = {}
        exec(timeframes.AGGREGATOR_SOURCE, scope)  # the source is a constant of this repository
        self.Aggregator = scope["_Aggregator"]

    @staticmethod
    def bar(end_min: int, o: float, h: float, low: float, c: float, v: float = 1.0) -> Any:
        class B:
            pass

        b = B()
        b.ts_event = end_min * 60_000_000_000
        b.open, b.high, b.low, b.close, b.volume = o, h, low, c, v
        return b

    def test_complete_buckets_only_and_epoch_aligned(self) -> None:
        agg = self.Aggregator(5 * 60_000_000_000, 60_000_000_000)
        out = []
        # minutes closing at 3,4 (partial first bucket, dropped), then 5 closes bucket [0,5) as a
        # partial -> dropped; 6..10 is the first complete one
        for m in range(3, 16):
            out.extend((m, b) for b in agg.push(self.bar(m, m, m + 0.5, m - 0.5, m + 0.25, 2.0)))
        self.assertEqual([m for m, _ in out], [10, 15])
        first = out[0][1]
        self.assertEqual(
            (first.open, first.high, first.low, first.close, first.volume, first.ts_event),
            (6, 10.5, 5.5, 10.25, 10.0, 10 * 60_000_000_000),
        )

    def test_a_bar_is_emitted_when_its_last_base_bar_closes_not_before(self) -> None:
        agg = self.Aggregator(5 * 60_000_000_000, 60_000_000_000)
        emitted_at = [m for m in range(2, 31) if agg.push(self.bar(m, 1, 2, 0, 1))]
        self.assertEqual(emitted_at, [10, 15, 20, 25, 30])  # [0,5) was partial and dropped

    def test_a_gap_emits_the_incomplete_bucket_when_the_next_one_starts(self) -> None:
        agg = self.Aggregator(5 * 60_000_000_000, 60_000_000_000)
        for m in range(6, 10):
            self.assertEqual(agg.push(self.bar(m, 1, 2, 0, 1)), [])
        late = agg.push(self.bar(12, 1, 2, 0, 1))  # 10 and 11 are missing
        self.assertEqual(len(late), 1)
        self.assertEqual(late[0].ts_event, 10 * 60_000_000_000)

    def test_source_has_no_imports_or_forbidden_names(self) -> None:
        self.assertEqual(safety.check_source(timeframes.AGGREGATOR_SOURCE, strict_names=True), [])
        self.assertIsNone(re.search(r"^\s*(import|from)\s", timeframes.AGGREGATOR_SOURCE, re.M))


# ---- Patch D7 + 2.4d-1: persisted state blocks on a multi-timeframe graph ----------------------
class MtfRig:
    """
    One compiled module; every trigger evaluation records its block outputs and the trigger bar's
    close time (`ts`), per strategy object.
    """

    PORTS = {"ct": "value", "la": "out", "bs": "value", "od": "out"}

    def __init__(self, raw: dict[str, Any]) -> None:
        self.result = compile_graph(raw)
        assert self.result.ok, [i.to_json() for i in self.result.issues]
        code = self.result.code or ""
        probe = (
            "        PROBE.append((id(self), dict({k: v for k, v in locals().items() "
            "if k[0] == 'o' and k[1:2].isdigit() and not k.endswith('_bar')}, "
            "ts=int(bar.ts_event))))\n"
        )
        patched = code.replace("        if not trade:\n", probe + "        if not trade:\n", 1)
        patched = patched.replace("GRAPH_SHA256 =", "PROBE = []\nGRAPH_SHA256 =", 1)
        self.slots = {
            m["id"]: int(m["idx"])
            for m in re.finditer(r"# node \w+: (?P<id>\w+)\n(?:[^\n#]*\n)*?\s+o(?P<idx>\d+)_", code)
        }
        self.ns: dict[str, Any] = {}
        exec(compile(patched, "<generated>", "exec"), self.ns)  # our own generated module
        self.code = code

    def strategy(self, bar_type: str) -> Any:
        return self.ns["create_strategy"]("BTCUSDT-LINEAR.BYBIT", bar_type, {})

    def rows(self, strat: Any) -> dict[int, dict[str, Any]]:
        out = {}
        for sid, row in self.ns["PROBE"]:
            if sid == id(strat):
                out[row["ts"]] = {
                    b: row.get(f"o{self.slots[b]}_{p}") for b, p in self.PORTS.items()
                }
        return out


def state_mtf_graph(trigger: str) -> dict[str, Any]:
    from platform_api.tests.test_conditions_pack import INST, e, n, sink

    port_t, port_o = ("bar", "bar_2") if trigger == "1-MINUTE" else ("bar_2", "bar")
    nodes = [
        n(
            "src",
            "bars",
            instrument_id=INST,
            interval="1-MINUTE",
            interval_2="5-MINUTE",
            trigger_interval=trigger,
        ),
        n("pt", "price", field="close"),
        n("po", "price", field="close"),
        n("c50", "constant", value=50.0),
        n("c80", "constant", value=80.0),
        n("c55", "constant", value=55.0),
        n("g", "greater_than"),
        n("r", "greater_than"),
        n("f", "greater_than"),
        n("ev", "and"),
        n("ct", "counter"),
        n("la", "latch"),
        n("bs", "bars_since"),
        n("od", "once_per", per="day"),
    ]
    edges = [
        e("src", port_t, "pt", "bar"),
        e("src", port_o, "po", "bar"),
        e("pt", "value", "g", "a"),
        e("c50", "value", "g", "b"),
        e("pt", "value", "r", "a"),
        e("c80", "value", "r", "b"),
        e("po", "value", "f", "a"),
        e("c55", "value", "f", "b"),
        e("g", "out", "ev", "a"),
        e("f", "out", "ev", "b"),
        e("ev", "out", "ct", "event"),
        e("r", "out", "ct", "reset"),
        e("ev", "out", "la", "set"),
        e("r", "out", "la", "reset"),
        e("r", "out", "bs", "a"),
        e("ev", "out", "od", "a"),
    ]
    for blk, port in MtfRig.PORTS.items():
        a, b = sink(f"k_{blk}", blk, port, series=port == "value")
        nodes += a
        edges += b
    return {"schema_version": 1, "name": "mtf state", "nodes": nodes, "edges": edges}


class TestPersistedStateOnMultiTimeframe(unittest.TestCase):
    """
    A multi-timeframe graph with Counter / Latch / Bars since / Once per DAY: the blocks run on the
    trigger clock (they count TRIGGER bars and read the held value of the other timeframe), the
    stored `ts` is the close of the last processed TRIGGER bar, and a restart (export_state ->
    JSON -> import_state, then history + live base bars) equals an uninterrupted run.
    """

    N = 420

    def build(self, trigger: str) -> tuple[MtfRig, list, Any, dict]:
        import math
        import random

        from platform_api.tests.test_conditions_pack import MIDNIGHT, SEC, make_bars

        rng = random.Random(11)
        closes = [
            round(55.0 + 32.0 * math.sin(k / 11.0) + rng.uniform(-6.0, 6.0), 1)
            for k in range(self.N)
        ]
        bars = make_bars(closes, start_ns=MIDNIGHT - 3600 * SEC)
        rig = MtfRig(state_mtf_graph(trigger))
        full = rig.strategy(str(bars[0].bar_type))
        for bar in bars:
            full._process(bar, False)
        return rig, bars, full, rig.rows(full)

    def test_blocks_run_on_the_trigger_clock(self) -> None:
        for trigger in ("1-MINUTE", "5-MINUTE"):
            with self.subTest(trigger=trigger):
                rig, _bars, _full, want = self.build(trigger)
                self.assertEqual(rig.result.info["trigger_interval"], trigger)
                step = (300 if trigger == "5-MINUTE" else 60) * 1_000_000_000
                self.assertTrue(all(ts % step == 0 for ts in want))
                self.assertGreater(len(want), 50)
                # the foreign (non-trigger) function holds no state block
                foreign = rig.code.split("def _process_tf", 1)[1].split("def on_order_denied")[0]
                self.assertNotIn("self._c", foreign)

    def test_round_trip_equals_an_uninterrupted_run(self) -> None:
        checked = 0
        restarts = 0
        for trigger in ("1-MINUTE", "5-MINUTE"):
            rig, bars, full, want = self.build(trigger)
            bar_type = str(bars[0].bar_type)
            for lag in (0, 2, 7):
                for saved_at in range(60, self.N - 40, 3):
                    a = rig.strategy(bar_type)
                    for bar in bars[: saved_at + 1]:
                        a._process(bar, False)
                    doc = json.loads(json.dumps(a.export_state()))
                    stored_ts = doc["ts"]
                    # the stored time is the close of the last TRIGGER bar processed
                    self.assertLessEqual(stored_ts, int(bars[saved_at].ts_event))
                    if trigger == "5-MINUTE":
                        self.assertEqual(stored_ts % (300 * 1_000_000_000), 0)
                    else:
                        self.assertEqual(stored_ts, int(bars[saved_at].ts_event))
                    b = rig.strategy(bar_type)
                    self.assertTrue(b.import_state(doc))
                    restart_at = saved_at + 1 + lag
                    for bar in bars[max(0, restart_at - 40) : restart_at]:  # history overlaps
                        b._process(bar, False)
                    for bar in bars[restart_at:]:
                        b._process(bar, False)
                    for ts, row in rig.rows(b).items():
                        if ts > stored_ts:
                            self.assertEqual(row, want[ts], (trigger, saved_at, lag, ts))
                            checked += 1
                    self.assertEqual(
                        b.export_state(), full.export_state(), (trigger, saved_at, lag)
                    )
                    restarts += 1
        self.assertGreater(restarts, 200)
        self.assertGreater(checked, 5_000)

    def test_the_series_exercises_the_blocks(self) -> None:
        for trigger in ("1-MINUTE", "5-MINUTE"):
            with self.subTest(trigger=trigger):
                _rig, _bars, _full, want = self.build(trigger)
                rows = list(want.values())
                self.assertGreater(len({r["ct"] for r in rows}), 3)
                self.assertEqual({True, False}, {r["la"] for r in rows})
                self.assertGreater(len({r["bs"] for r in rows if r["bs"] is not None}), 3)
                self.assertIn(True, {r["od"] for r in rows})

    def test_the_restore_gap_follows_the_trigger_interval(self) -> None:
        for trigger, secs in (("1-MINUTE", 60), ("5-MINUTE", 300)):
            code = MtfRig(state_mtf_graph(trigger)).code
            match = re.search(r"RESTORE_MAX_GAP_NS = (\d+)", code)
            assert match is not None
            self.assertEqual(int(match.group(1)), secs * 1_000_000_000)


class TestEveryBarBlockOnEveryTimeframe(unittest.TestCase):
    """
    Review round 1: a block that takes a bar must work (or be refused with a clear message) when it is
    fed from a timeframe built by the aggregator, as the trigger and as a filter.
    """

    # a block that needs the original bars is refused on a built timeframe (vwap)
    # (Patch D44: the Kronos block and the Rolling / Session profile now work on any timeframe)
    REFUSED = {"vwap": "mtf_bar_object"}

    def graph(self, node_type: str, trigger: str) -> dict[str, Any]:
        from platform_api.tests.test_conditions_pack import INST, e, n, sink

        spec = registry.NODE_SPECS[node_type]
        nodes = [
            n(
                "src",
                "bars",
                instrument_id=INST,
                interval="1-MINUTE",
                interval_2="15-MINUTE",
                trigger_interval=trigger,
            ),
            n("x", node_type, **{p.name: p.default for p in spec.params}),
        ]
        edges = [e("src", "bar_2", "x", "bar")]
        for out in spec.outputs:
            if out.name.startswith("prev_"):
                continue  # session-only outputs of the volume profile
            a, b = sink(f"k_{out.name}", "x", out.name, series=out.type == "series")
            nodes += a
            edges += b
        # the other timeframe must be used too
        nodes += [n("p1", "price", field="close"), n("t1", "constant", value=1.0)]
        nodes += [n("g1", "greater_than"), n("l1", "log_only", message="y")]
        edges += [
            e("src", "bar", "p1", "bar"),
            e("p1", "value", "g1", "a"),
            e("t1", "value", "g1", "b"),
            e("g1", "out", "l1", "when"),
        ]
        return {"schema_version": 1, "name": "t", "nodes": nodes, "edges": edges}

    def bar_blocks(self) -> list[str]:
        return sorted(
            t
            for t, s in registry.NODE_SPECS.items()
            if any(p.type == "bar" for p in s.inputs) and t != "bars"
        )

    def test_the_list_is_not_empty_and_has_the_known_blocks(self) -> None:
        found = self.bar_blocks()
        for t in ("atr", "price", "vwap", "swings", "volume_profile_poc", "stochastic"):
            self.assertIn(t, found)

    def test_every_bar_block_runs_200_bars_from_a_built_timeframe(self) -> None:
        import math

        from platform_api.tests.test_conditions_pack import MIDNIGHT, SEC, make_bars

        closes = [round(100 + 20 * math.sin(k / 9.0) + (k % 5), 2) for k in range(400)]
        bars = make_bars(closes, start_ns=MIDNIGHT + 3600 * SEC)
        ran = 0
        for t in self.bar_blocks():
            for trigger in ("1-MINUTE", "15-MINUTE"):
                with self.subTest(block=t, trigger=trigger):
                    r = compile_graph(self.graph(t, trigger))
                    refused = self.REFUSED.get(t)
                    if refused:
                        self.assertIn(refused, codes(r), t)
                        continue
                    self.assertTrue(r.ok, [i.to_json() for i in r.issues])
                    ns: dict[str, Any] = {}
                    exec(compile(r.code or "", "<generated>", "exec"), ns)  # our own module
                    s = ns["create_strategy"]("BTCUSDT-LINEAR.BYBIT", str(bars[0].bar_type), {})
                    for bar in bars:
                        s._process(bar, False)  # must not raise
                    ran += 1
        self.assertGreaterEqual(ran, 2 * len(self.bar_blocks()) - 5)

    def test_vwap_works_on_the_shortest_timeframe(self) -> None:
        g = self.graph("vwap", "1-MINUTE")
        for e_ in g["edges"]:
            if e_["target"] == "x":
                e_["source_port"] = "bar"
        self.assertTrue(compile_graph(g).ok)

    def test_kronos_works_on_the_shortest_timeframe(self) -> None:
        g = self.graph("kronos_forecast", "1-MINUTE")
        for e_ in g["edges"]:
            if e_["target"] == "x":
                e_["source_port"] = "bar"
        r = compile_graph(g)
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        self.assertIn("self._kr_live = trade", r.code or "")

    def test_aggregated_bar_has_ts_init(self) -> None:
        scope: dict[str, Any] = {}
        exec(timeframes.AGGREGATOR_SOURCE, scope)  # the source is a constant of this repository
        b = scope["_AggBar"](1.0, 2.0, 0.5, 1.5, 3.0, 99)
        self.assertEqual((b.ts_event, b.ts_init), (99, 99))


class TestReviewFixes(unittest.TestCase):
    def test_events_are_handled_in_time_order(self) -> None:
        code = compile_graph(load("mtf_slow_trigger")).code or ""
        self.assertIn(
            "events.sort(key=lambda ev: (int(ev[1].ts_event), ev[0] == TRIGGER_SLOT))", code
        )
        self.assertEqual(code.count("self._evaluate(tf_bar, trade)"), 1)

    def test_entry_stamp_is_per_trigger_evaluation_in_multi_timeframe_only(self) -> None:
        mtf = compile_graph(load("mtf_slow_trigger")).code or ""
        self.assertIn("self._eval_ts = int(bar.ts_event)", mtf)
        self.assertIn("self._entry_ts = self._eval_ts", mtf)
        self.assertNotIn("self._entry_ts = self._last_ts", mtf)
        single = compile_graph(load("ema_cross")).code or ""
        self.assertNotIn("_eval_ts", single)
        self.assertIn("self._entry_ts = self._last_ts", single)

    def test_volume_profile_interval_is_the_trigger_timeframe(self) -> None:
        g = load("mtf_trend_filter")
        g["nodes"].append(
            {
                "id": "vp",
                "type": "volume_profile_poc",
                "params": {"mode": "rolling", "rolling_bars": 50},
            }
        )
        g["nodes"].append({"id": "gt", "type": "greater_than", "params": {}})
        g["edges"] += [
            {"source": "src", "source_port": "bar_2", "target": "vp", "target_port": "bar"},
            {"source": "vp", "source_port": "poc", "target": "gt", "target_port": "a"},
            {"source": "px1", "source_port": "value", "target": "gt", "target_port": "b"},
        ]
        g["nodes"] = [
            {**n, "params": {**n["params"], "trigger_interval": "15-MINUTE"}}
            if n["id"] == "src"
            else n
            for n in g["nodes"]
        ]
        g["nodes"].append({"id": "lg", "type": "log_only", "params": {"message": "z"}})
        g["edges"].append(
            {"source": "gt", "source_port": "out", "target": "lg", "target_port": "when"}
        )
        r = compile_graph(g)
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        self.assertIn(
            "set_instrument(float(_vp_inst.price_increment), int(_vp_inst.price_precision), 900000000000)",
            r.code or "",
        )
        single = compile_graph(load("vp_rolling")).code or ""
        self.assertIn("int(self._bar_type.spec.get_interval_ns())", single)

    def test_second_candle_base_warmup_is_stated_in_live_time(self) -> None:
        g = load("mtf_seconds_minute")
        for n in g["nodes"]:
            if n["id"] == "s1m":
                n["params"]["period"] = 200  # 200 minutes of 5 s candles = 3.3 h live
        r = compile_graph(g)
        self.assertTrue(r.ok)
        # Patch 2.4d-2: the minute timeframe is warmed from its own klines, so the live warm-up is
        # only the base series' own need; the aggregated figure is the stated fallback
        warn = next(i for i in r.issues if i.code == "mtf_native_fallback")
        self.assertIn("h of live warm-up", warn.message)
        self.assertNotIn("mtf_warmup_long", codes(r, "warning"))
        for n in g["nodes"]:
            if n["id"] == "src":
                n["params"]["interval_2"] = "1-HOUR"
        for n in g["nodes"]:
            if n["id"] == "s1m":
                n["params"]["period"] = 40  # 40 hours of aggregated fallback
        ok = compile_graph(g)
        self.assertTrue(ok.ok)
        issue = next(i for i in ok.issues if i.code == "mtf_native_fallback")
        self.assertIn("live warm-up", issue.message)
        # minute bases keep the bar-count limits
        self.assertIn(
            "mtf_warmup_long",
            codes(
                compile_graph(with_bars(load("mtf_trend_filter"), interval_3="1-DAY")), "warning"
            ),
        )


if __name__ == "__main__":
    unittest.main()
