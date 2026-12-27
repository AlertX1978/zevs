"""
Patch D7: the state of Counter, Latch, Bars since and Once per DAY survives a restart.

These tests run the REAL generated module (no engine): `_process(bar, False)` evaluates the graph and
returns before any order logic, exactly like the warm-up path. A "restart" is a new strategy object
that receives `import_state(json round trip of export_state())`, then the warm-up bars (old bars the
stored state has already counted plus the bars missed during the outage) and then the live bars. Its
outputs must equal an uninterrupted run. The trusted node's saver (Redis, thread, file-less) is tested
in `node/test_strategy_state.py`.
"""

from __future__ import annotations

import json
import math
import random
import re
import unittest
from typing import Any

from platform_api.compiler import compile_graph, conditions_pack
from platform_api.tests.test_conditions_pack import (
    INST,
    MIDNIGHT,
    SEC,
    e,
    gt_bool,
    make_bars,
    n,
    sink,
)

DAY_NS = 86_400 * SEC
PORTS = {"ct": "value", "la": "out", "bs": "value", "od": "out"}


def state_graph(per: str = "day", interval: str = "1-MINUTE") -> dict:
    """
    close > 50 sets / counts / gates, close > 80 resets; every block output goes to a log sink.
    """
    g_nodes, g_edges = gt_bool("g", 50)
    r_nodes, r_edges = gt_bool("r", 80)
    nodes = [
        *g_nodes,
        *r_nodes,
        n("ct", "counter"),
        n("la", "latch"),
        n("bs", "bars_since"),
        n("od", "once_per", per=per),
    ]
    edges = [
        *g_edges,
        *r_edges,
        e("g", "out", "ct", "event"),
        e("r", "out", "ct", "reset"),
        e("g", "out", "la", "set"),
        e("r", "out", "la", "reset"),
        e("r", "out", "bs", "a"),
        e("g", "out", "od", "a"),
    ]
    for blk, port in PORTS.items():
        a, b = sink(f"k_{blk}", blk, port, series=port == "value")
        nodes += a
        edges += b
    return {
        "schema_version": 1,
        "name": "state",
        "nodes": [
            n("src", "bars", instrument_id=INST, interval=interval),
            n("px", "price", field="close"),
            *nodes,
        ],
        "edges": [e("src", "bar", "px", "bar"), *edges],
    }


class Rig:
    """
    One compiled module; any number of strategy objects; per-object recorded block outputs.
    """

    def __init__(self, raw: dict) -> None:
        self.result = compile_graph(raw)
        assert self.result.ok, self.result.issues
        code = self.result.code
        probe = (
            "        PROBE.append((id(self), {k: v for k, v in locals().items() "
            "if k[0] == 'o' and k[1:2].isdigit() and not k.endswith('_bar')}))\n"
        )
        patched = code.replace("        if not trade:\n", probe + "        if not trade:\n", 1)
        patched = patched.replace("GRAPH_SHA256 =", "PROBE = []\nGRAPH_SHA256 =", 1)
        self.slots = {
            m["id"]: int(m["idx"])
            for m in re.finditer(r"# node \w+: (?P<id>\w+)\n(?:[^\n#]*\n)*?\s+o(?P<idx>\d+)_", code)
        }
        self.ns: dict[str, Any] = {}
        exec(compile(patched, "<generated>", "exec"), self.ns)  # noqa: S102 - our own module
        self.live: list[Any] = []

    def strategy(self, bar_type: str) -> Any:
        s = self.ns["create_strategy"](INST, bar_type, {})
        self.live.append(s)
        return s

    def rows(self, strat: Any) -> list[dict]:
        return [row for (i, row) in self.ns["PROBE"] if i == id(strat)]

    def out(self, strat: Any, node_id: str, port: str) -> list:
        return [r.get(f"o{self.slots[node_id]}_{port}", "<missing>") for r in self.rows(strat)]

    def outs(self, strat: Any) -> dict[str, list]:
        return {blk: self.out(strat, blk, port) for blk, port in PORTS.items()}


def feed(strat: Any, bars: list) -> None:
    for bar in bars:
        strat._process(bar, False)


def walk(count: int, seed: int = 7) -> list[float]:
    """
    A noisy wave around 55 that crosses the set level (50) and the reset level (80) many times.
    """
    rng = random.Random(seed)
    return [
        round(55.0 + 32.0 * math.sin(k / 7.0) + rng.uniform(-6.0, 6.0), 1) for k in range(count)
    ]


def saved(strat: Any) -> dict:
    """
    What the node stores: the export, through JSON.
    """
    return json.loads(json.dumps(strat.export_state()))


class TestRoundTrip(unittest.TestCase):
    N = 150

    def setUp(self) -> None:
        self.closes = walk(self.N)
        # 1-minute bars, the first closes 23:01 UTC: midnight falls inside the series (bar 59)
        self.bars = make_bars(self.closes, start_ns=MIDNIGHT - 3600 * SEC)
        self.bar_type = str(self.bars[0].bar_type)
        self.rig = Rig(state_graph())
        self.full = self.rig.strategy(self.bar_type)
        feed(self.full, self.bars)
        self.want = self.rig.outs(self.full)

    def restart(self, saved_at: int, restart_at: int, warm: int) -> tuple[dict[str, list], int]:
        """
        Run bars [0, saved_at], store the state, restart with `warm` history bars before bar
        `restart_at`, then the live bars from `restart_at`. Returns the outputs of the new object
        from bar saved_at + 1 on and the index of the first bar they belong to.
        """
        a = self.rig.strategy(self.bar_type)
        feed(a, self.bars[: saved_at + 1])
        doc = saved(a)
        b = self.rig.strategy(self.bar_type)
        self.assertTrue(b.import_state(doc))
        history = self.bars[max(0, restart_at - warm) : restart_at]
        feed(b, history)
        feed(b, self.bars[restart_at:])
        got = self.rig.outs(b)
        # the rows of the new object cover the history bars and the live bars
        first = max(0, restart_at - warm)
        skip = (
            saved_at + 1
        ) - first  # history bars not newer than the stored one: held, not compared
        return {k: v[max(0, skip) :] for k, v in got.items()}, first + max(0, skip)

    def test_split_at_every_bar_equals_the_uninterrupted_run(self) -> None:
        checked = 0
        for lag in (0, 1, 4):  # bars missed between the save and the restart
            for saved_at in range(0, self.N - 2):
                restart_at = saved_at + 1 + lag
                got, start = self.restart(saved_at, restart_at, warm=lag + 6)
                for blk in PORTS:
                    self.assertEqual(
                        got[blk], self.want[blk][start:], (blk, saved_at, lag, "split run differs")
                    )
                    checked += len(got[blk])
        print(f"persistence: {checked} output values equal the uninterrupted run")
        self.assertGreater(checked, 10_000)

    def test_the_series_exercises_every_transition(self) -> None:
        # counter resets and counts, the latch both ways, bars-since restarts, the day gate fires on
        # both sides of midnight: so the split test above is not vacuous
        self.assertGreater(len({v for v in self.want["ct"]}), 4)
        self.assertEqual({True, False}, set(self.want["la"]))
        self.assertIn(None, self.want["bs"])
        self.assertGreater(len({v for v in self.want["bs"] if v is not None}), 4)
        fired = [i for i, v in enumerate(self.want["od"]) if v is True]
        midnight_bar = 59  # the bar that closes at 00:00:00 still belongs to the old day
        self.assertEqual(len(fired), 2)
        self.assertLessEqual(fired[0], midnight_bar)
        self.assertGreater(fired[1], midnight_bar)

    def test_split_exactly_around_midnight(self) -> None:
        for saved_at in range(55, 66):
            got, start = self.restart(saved_at, saved_at + 2, warm=5)
            for blk in PORTS:
                self.assertEqual(got[blk], self.want[blk][start:], (blk, saved_at))

    def test_replayed_old_bars_are_not_counted_twice(self) -> None:
        a = self.rig.strategy(self.bar_type)
        feed(a, self.bars[:80])
        doc = saved(a)
        b = self.rig.strategy(self.bar_type)
        self.assertTrue(b.import_state(doc))
        # replay a long stretch the stored state already includes, then nothing new
        feed(b, self.bars[40:80])
        self.assertEqual(saved(b), doc)
        # and the state after a longer replay of OLD bars is still identical to the stored one
        self.assertEqual(b.export_state()["ts"], int(self.bars[79].ts_event))

    def test_export_is_json_primitives_bounded_and_keeps_the_restored_state(self) -> None:
        a = self.rig.strategy(self.bar_type)
        self.assertIsNone(a.export_state())  # nothing to save before the first bar
        feed(a, self.bars[:30])
        doc = a.export_state()
        self.assertEqual(doc["v"], 1)
        self.assertIs(type(doc["ts"]), int)
        self.assertEqual(doc["ts"], int(self.bars[29].ts_event))
        self.assertEqual(len(doc["blocks"]), 4)
        kinds = sorted(v[0] for v in doc["blocks"].values())
        self.assertEqual(kinds, ["bars_since", "counter", "latch", "once_per"])
        self.assertLess(len(json.dumps(doc)), 400)
        # restored but no bar yet: exporting returns exactly what was imported
        b = self.rig.strategy(self.bar_type)
        self.assertTrue(b.import_state(json.loads(json.dumps(doc))))
        self.assertEqual(b.export_state(), doc)


class TestRestoreRules(unittest.TestCase):
    def setUp(self) -> None:
        self.closes = [60.0, 60.0, 60.0, 70.0, 60.0, 60.0]  # all above 50: set / count / gate input
        self.bars = make_bars(self.closes, start_ns=MIDNIGHT + 10 * 3600 * SEC)
        self.bar_type = str(self.bars[0].bar_type)
        self.rig = Rig(state_graph())

    def stored(self, upto: int) -> dict:
        a = self.rig.strategy(self.bar_type)
        feed(a, self.bars[:upto])
        return saved(a)

    def test_state_is_restored_when_the_next_bar_is_contiguous(self) -> None:
        doc = self.stored(3)
        b = self.rig.strategy(self.bar_type)
        self.assertTrue(b.import_state(doc))
        feed(b, self.bars[3:4])
        self.assertEqual(self.rig.out(b, "ct", "value"), [4.0])  # 3 counted + this one
        self.assertEqual(self.rig.out(b, "la", "out"), [True])
        self.assertEqual(self.rig.out(b, "bs", "value"), [None])  # reset input never true

    def test_a_missed_bar_discards_counter_latch_and_bars_since_but_not_the_day_gate(self) -> None:
        doc = self.stored(3)
        b = self.rig.strategy(self.bar_type)
        self.assertTrue(b.import_state(doc))
        feed(b, self.bars[5:6])  # bars 3 and 4 were never seen: gap of 3 intervals
        self.assertEqual(self.rig.out(b, "ct", "value"), [1.0])  # fresh
        self.assertEqual(self.rig.out(b, "bs", "value"), [None])
        # the day gate was used by bar 0 on the same UTC day: it stays used
        self.assertEqual(self.rig.out(b, "od", "out"), [False])

    def test_a_missing_candle_after_the_stored_bar_keeps_the_state_when_history_overlaps(
        self,
    ) -> None:
        # an illiquid symbol: bar 3 never existed, right after the stored bar. The uninterrupted run saw the same gap.
        bars = self.bars[:3] + self.bars[4:]
        full = self.rig.strategy(self.bar_type)
        feed(full, bars)
        a = self.rig.strategy(self.bar_type)
        feed(a, bars[:3])  # stored at bar 2
        doc = saved(a)
        b = self.rig.strategy(self.bar_type)
        self.assertTrue(b.import_state(doc))
        feed(b, bars[1:3])  # the warm-up history overlaps the stored bar (held bars)
        feed(b, bars[3:])  # the first newer bar follows after a one-candle hole
        self.assertEqual(b.export_state(), full.export_state())
        # without overlap (history does not reach the stored bar) the same hole resets the counters
        c = self.rig.strategy(self.bar_type)
        self.assertTrue(c.import_state(doc))
        feed(c, bars[3:])
        self.assertEqual(self.rig.out(c, "ct", "value")[0], 1.0)

    def test_a_stored_day_that_is_not_today_arms_the_gate_again(self) -> None:
        doc = self.stored(3)  # gate used on day D
        later = make_bars([60.0], start_ns=MIDNIGHT + 30 * 3600 * SEC)  # a bar on day D + 1
        b = self.rig.strategy(self.bar_type)
        self.assertTrue(b.import_state(doc))
        feed(b, later)
        self.assertEqual(self.rig.out(b, "od", "out"), [True])
        # without a restore the same thing: so "stale" and "fresh" agree
        fresh = self.rig.strategy(self.bar_type)
        feed(fresh, later)
        self.assertEqual(self.rig.out(fresh, "od", "out"), [True])

    def test_a_used_gate_of_today_stays_used_after_a_restart(self) -> None:
        doc = self.stored(3)
        b = self.rig.strategy(self.bar_type)
        self.assertTrue(b.import_state(doc))
        feed(b, self.bars[3:])
        self.assertEqual(self.rig.out(b, "od", "out"), [False, False, False])
        # a fresh start (no stored state) would fire again: that is the pre-D7 behaviour
        c = self.rig.strategy(self.bar_type)
        feed(c, self.bars[3:])
        self.assertEqual(self.rig.out(c, "od", "out"), [True, False, False])

    def test_state_from_a_later_time_than_all_replayed_bars_is_held_not_recounted(self) -> None:
        doc = self.stored(5)
        b = self.rig.strategy(self.bar_type)
        self.assertTrue(b.import_state(doc))
        feed(b, self.bars[:5])  # warm-up older than the stored state
        self.assertEqual(b.export_state(), doc)
        self.assertEqual(self.rig.out(b, "ct", "value"), [5.0] * 5)  # held at the restored value

    def test_a_backtest_never_restores_anything(self) -> None:
        a = self.rig.strategy(self.bar_type)
        feed(a, self.bars)
        # no import: the stored-state guard is open (0), outputs are the plain definitions
        self.assertEqual(self.rig.out(a, "ct", "value"), [1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
        self.assertEqual(a._pst_ts, 0)

    def test_second_candles_tolerate_a_short_restart_only(self) -> None:
        rig = Rig(state_graph(interval="5-SECOND"))
        bars = make_bars(
            [60.0] * 90,
            start_ns=MIDNIGHT + 10 * 3600 * SEC,
            step_secs=5,
            interval="5-SECOND",
            source="INTERNAL",
        )
        bar_type = str(bars[0].bar_type)
        a = rig.strategy(bar_type)
        feed(a, bars[:10])
        doc = saved(a)
        # restart 30 s later (6 candles missed): within 10 candles and 2 minutes -> kept
        b = rig.strategy(bar_type)
        self.assertTrue(b.import_state(doc))
        feed(b, bars[16:17])
        self.assertEqual(rig.out(b, "ct", "value"), [11.0])
        # restart 3 minutes later (36 candles missed) -> counters start fresh
        c = rig.strategy(bar_type)
        self.assertTrue(c.import_state(doc))
        feed(c, bars[46:47])
        self.assertEqual(rig.out(c, "ct", "value"), [1.0])
        self.assertEqual(rig.result.code.count("RESTORE_MAX_GAP_NS = 120000000000"), 1)

    def test_gap_constant_follows_the_bar_interval(self) -> None:
        self.assertEqual(conditions_pack.restore_gap_ns(60, False), 60 * SEC)
        self.assertEqual(conditions_pack.restore_gap_ns(86_400, False), DAY_NS)
        self.assertEqual(conditions_pack.restore_gap_ns(5, True), 120 * SEC)
        self.assertEqual(conditions_pack.restore_gap_ns(30, True), 300 * SEC)
        self.assertIn("RESTORE_MAX_GAP_NS = 60000000000", self.rig.result.code)


class TestImportValidation(unittest.TestCase):
    def setUp(self) -> None:
        bars = make_bars(walk(20), start_ns=MIDNIGHT + 3600 * SEC)
        self.bar_type = str(bars[0].bar_type)
        self.rig = Rig(state_graph())
        a = self.rig.strategy(self.bar_type)
        feed(a, bars)
        self.good = saved(a)
        self.bars = bars

    def fresh(self) -> Any:
        return self.rig.strategy(self.bar_type)

    def mutated(self, fn: Any) -> dict:
        doc = json.loads(json.dumps(self.good))
        fn(doc)
        return doc

    def test_the_good_document_is_accepted(self) -> None:
        self.assertTrue(self.fresh().import_state(self.good))

    def test_every_malformed_document_is_rejected_without_a_change(self) -> None:
        keys = list(self.good["blocks"])
        by_kind = {v[0]: k for k, v in self.good["blocks"].items()}
        cases: dict[str, Any] = {
            "None": None,
            "list": [],
            "str": "state",
            "int": 7,
            "empty": {},
            "version 2": self.mutated(lambda d: d.update(v=2)),
            "version str": self.mutated(lambda d: d.update(v="1")),
            "version bool": self.mutated(lambda d: d.update(v=True)),
            "no ts": self.mutated(lambda d: d.pop("ts")),
            "ts float": self.mutated(lambda d: d.update(ts=1.5e18)),
            "ts bool": self.mutated(lambda d: d.update(ts=True)),
            "ts zero": self.mutated(lambda d: d.update(ts=0)),
            "ts negative": self.mutated(lambda d: d.update(ts=-5)),
            "ts huge": self.mutated(lambda d: d.update(ts=2**63)),
            "ts str": self.mutated(lambda d: d.update(ts="123")),
            "blocks list": self.mutated(lambda d: d.update(blocks=[])),
            "blocks missing": self.mutated(lambda d: d.pop("blocks")),
            "block removed": self.mutated(lambda d: d["blocks"].pop(keys[0])),
            "block added": self.mutated(lambda d: d["blocks"].update(c99=["latch", True])),
            "block renamed": self.mutated(
                lambda d: d["blocks"].update(c77=d["blocks"].pop(keys[0]))
            ),
            "wrong kind": self.mutated(lambda d: d["blocks"][keys[0]].__setitem__(0, "latch")),
            "entry too long": self.mutated(lambda d: d["blocks"][keys[0]].append(1)),
            "entry not a list": self.mutated(lambda d: d["blocks"].update({keys[0]: "x"})),
            "counter float": self.mutated(
                lambda d: d["blocks"][by_kind["counter"]].__setitem__(1, 2.0)
            ),
            "counter bool": self.mutated(
                lambda d: d["blocks"][by_kind["counter"]].__setitem__(1, True)
            ),
            "counter negative": self.mutated(
                lambda d: d["blocks"][by_kind["counter"]].__setitem__(1, -1)
            ),
            "counter huge": self.mutated(
                lambda d: d["blocks"][by_kind["counter"]].__setitem__(1, 10**13)
            ),
            "counter None": self.mutated(
                lambda d: d["blocks"][by_kind["counter"]].__setitem__(1, None)
            ),
            "counter str": self.mutated(
                lambda d: d["blocks"][by_kind["counter"]].__setitem__(1, "3")
            ),
            "latch int": self.mutated(lambda d: d["blocks"][by_kind["latch"]].__setitem__(1, 1)),
            "latch None": self.mutated(
                lambda d: d["blocks"][by_kind["latch"]].__setitem__(1, None)
            ),
            "bars_since float": self.mutated(
                lambda d: d["blocks"][by_kind["bars_since"]].__setitem__(1, 1.0)
            ),
            "bars_since negative": self.mutated(
                lambda d: d["blocks"][by_kind["bars_since"]].__setitem__(1, -2)
            ),
            "day float": self.mutated(
                lambda d: d["blocks"][by_kind["once_per"]].__setitem__(1, 20000.0)
            ),
            "day huge": self.mutated(
                lambda d: d["blocks"][by_kind["once_per"]].__setitem__(1, 10**8)
            ),
            "day str": self.mutated(
                lambda d: d["blocks"][by_kind["once_per"]].__setitem__(1, "20000")
            ),
        }
        for label, doc in cases.items():
            with self.subTest(label):
                s = self.fresh()
                self.assertFalse(s.import_state(doc))
                self.assertIsNone(s.export_state())
                self.assertEqual(s._pst_ts, 0)
                feed(s, self.bars[:1])
                # initial state: counter 0 -> 1 or 0 on the first bar, never the document's value
                self.assertLessEqual(self.rig.out(s, "ct", "value")[0], 1.0)

    def test_a_partly_valid_document_changes_nothing(self) -> None:
        doc = self.mutated(
            lambda d: d["blocks"][
                next(k for k, v in d["blocks"].items() if v[0] == "bars_since")
            ].__setitem__(1, "bad")
        )
        s = self.fresh()
        self.assertFalse(s.import_state(doc))
        self.assertIsNone(s.export_state())
        feed(s, self.bars[:1])
        # every block starts from its initial state: counter 1 after one counted bar, gate fires
        self.assertLessEqual(self.rig.out(s, "ct", "value")[0], 1.0)
        self.assertEqual(s.export_state()["ts"], int(self.bars[0].ts_event))

    def test_unknown_top_level_keys_are_refused(self) -> None:
        for extra in ({"x": 1}, {"extra": None}):
            s = self.fresh()
            self.assertFalse(s.import_state({**self.good, **extra}))
            self.assertIsNone(s.export_state())
        self.assertTrue(self.fresh().import_state(self.good))

    def test_import_is_refused_once_a_bar_was_processed_or_state_was_imported(self) -> None:
        s = self.fresh()
        feed(s, self.bars[:1])
        self.assertFalse(s.import_state(self.good))
        t = self.fresh()
        self.assertTrue(t.import_state(self.good))
        self.assertFalse(t.import_state(self.good))

    def test_graphs_without_persisted_blocks_have_no_persistence_code(self) -> None:
        plain = {
            "schema_version": 1,
            "name": "p",
            "nodes": [
                n("src", "bars", instrument_id=INST, interval="1-MINUTE"),
                n("px", "price", field="close"),
                *gt_bool("g", 50)[0],
                n("o", "once_per", per="bar"),
                n("k", "log_only", message="x"),
            ],
            "edges": [
                e("src", "bar", "px", "bar"),
                *gt_bool("g", 50)[1],
                e("g", "out", "o", "a"),
                e("o", "out", "k", "when"),
            ],
        }
        code = compile_graph(plain).code
        for token in ("export_state", "import_state", "_pst", "RESTORE_MAX_GAP_NS"):
            self.assertNotIn(token, code)

    def test_generated_code_stays_inside_the_import_allowlist_and_has_no_io(self) -> None:
        import ast

        code = self.rig.result.code
        tree = ast.parse(code)
        banned = {"open", "getattr", "setattr", "eval", "exec", "__import__", "vars", "globals"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                self.assertNotIn(node.id, banned)
            if isinstance(node, (ast.Import,)):
                self.fail("plain import")
        modules = sorted(
            {x.module for x in ast.walk(tree) if isinstance(x, ast.ImportFrom)} - {None}
        )
        self.assertEqual(
            modules,
            [
                "__future__",
                "decimal",
                "nautilus_trader.config",
                "nautilus_trader.model",
                "nautilus_trader.trading",
            ],
        )


if __name__ == "__main__":
    unittest.main()
