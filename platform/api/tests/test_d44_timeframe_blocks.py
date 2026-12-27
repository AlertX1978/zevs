"""
Patch D44: Kronos forecast and Volume Profile POC blocks on ANY timeframe of the Bars block (compiler
v27): what compiles, the info rows, the generated runtime (own candles, own schedule, the usable-time rule,
held values, warm-up seeding), no look-ahead, the equality of the backtest table and the live feed, and
that a graph without the new capability is exactly what it was.
"""

from __future__ import annotations

import json
import os
import re
import unittest
from pathlib import Path
from typing import Any

from platform_api.compiler import compile_graph
from platform_api.tests.d44_graphs import COIN, acceptance_graph, e, kr_params, n
from platform_api.tests.d44_rig import (
    HOUR,
    MIDNIGHT,
    MIN,
    InstantFeed,
    Rig,
    candle,
    minute_bars,
)

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))


def codes(result: Any, severity: str | None = None) -> list[str]:
    return [i.code for i in result.issues if severity is None or i.severity == severity]


def kronos_rows(result: Any) -> dict[str, dict[str, Any]]:
    return {r["node_id"]: r for r in result.info["kronos"]}


class TestAcceptanceGraph(unittest.TestCase):
    """
    The example strategy: two Kronos blocks (1-HOUR on bar_2, 1-MINUTE on bar) and a
    rolling POC on bar_2, all feeding actions, trigger = 1-MINUTE.
    """

    def test_it_compiles(self) -> None:
        r = compile_graph(acceptance_graph())
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        self.assertNotIn("mtf_bar_object", codes(r))
        self.assertNotIn("mtf_volume_profile", codes(r))

    def test_the_info_rows_name_the_series_of_every_block(self) -> None:
        rows = kronos_rows(compile_graph(acceptance_graph()))
        slow, fast = rows["kr_h"], rows["kr_m"]
        self.assertEqual(
            (slow["slot"], slow["interval"], slow["bar_ns"], slow["base"], slow["late"]),
            (2, "1-HOUR", HOUR, False, True),
        )
        self.assertEqual(slow["bar_type"], f"{COIN}-1-HOUR-LAST-EXTERNAL")
        self.assertEqual(slow["trigger_ns"], MIN)
        self.assertEqual(
            (fast["slot"], fast["interval"], fast["bar_ns"], fast["base"], fast["late"]),
            (1, "1-MINUTE", MIN, True, False),
        )
        for key in ("node_id", "index", "lookback", "horizon", "samples", "seed", "every_n"):
            self.assertIn(key, slow)  # every older key is kept

    def test_the_native_warm_up_seeds_the_one_hour_timeframe(self) -> None:
        info = compile_graph(acceptance_graph()).info
        nw = info["native_warmup"]
        self.assertTrue(nw["enabled"])
        self.assertEqual(
            [(s["slot"], s["interval"], s["bars"]) for s in nw["slots"]], [(2, "1-HOUR", 96)]
        )
        self.assertEqual(nw["base_bars"], 96)  # the 1-minute Kronos block's own window

    def test_the_poc_counts_its_own_candles_for_the_warm_up(self) -> None:
        g = acceptance_graph(kr_slow={"lookback": 16}, poc={"rolling_bars": 300})
        slots = compile_graph(g).info["native_warmup"]["slots"]
        self.assertEqual([(s["slot"], s["bars"]) for s in slots], [(2, 300)])

    def test_the_module_needs_the_new_node(self) -> None:
        self.assertEqual(compile_graph(acceptance_graph()).info["needs_node"], ["timeframe_blocks"])

    def test_a_trigger_of_one_hour_makes_the_one_minute_block_a_faster_base_block(self) -> None:
        r = compile_graph(acceptance_graph(trigger="1-HOUR"))
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        rows = kronos_rows(r)
        self.assertFalse(rows["kr_h"]["late"])  # on the trigger: its own clock
        self.assertTrue(rows["kr_h"]["base"] is False)
        self.assertTrue(rows["kr_m"]["base"])


class TestEverySlot(unittest.TestCase):
    def graph(self, slot: int, trigger: str = "") -> dict[str, Any]:
        bars = {
            "interval": "1-MINUTE",
            "interval_2": "5-MINUTE",
            "interval_3": "15-MINUTE",
            "interval_4": "1-HOUR",
        }
        port = ("bar", "bar_2", "bar_3", "bar_4")[slot - 1]
        g = acceptance_graph(
            interval="1-MINUTE",
            interval_2="5-MINUTE",
            trigger=trigger,
            kr_slow_port=port,
            poc_port=port,
            extra_bars={"interval_3": "15-MINUTE", "interval_4": "1-HOUR"},
        )
        assert bars  # documentation of the layout
        return g

    def test_kronos_and_poc_compile_on_every_slot(self) -> None:
        for slot in (1, 2, 3, 4):
            with self.subTest(slot=slot):
                r = compile_graph(self.graph(slot))
                self.assertTrue(r.ok, [i.to_json() for i in r.issues])
                row = kronos_rows(r)["kr_h"]
                self.assertEqual(row["slot"], slot)
                self.assertEqual(row["base"], slot == 1)
                self.assertEqual(
                    r.info.get("needs_node"), None if slot == 1 else ["timeframe_blocks"]
                )

    def test_on_a_trigger_that_is_not_the_base(self) -> None:
        for trig in ("5-MINUTE", "15-MINUTE", "1-HOUR"):
            with self.subTest(trigger=trig):
                r = compile_graph(self.graph(2, trig))
                self.assertTrue(r.ok, [i.to_json() for i in r.issues])
                row = kronos_rows(r)["kr_h"]
                self.assertEqual(row["late"], trig == "5-MINUTE" and False)  # 5m is the block's own
        # a block on the 1-HOUR port under a 5-MINUTE trigger is slower than the trigger
        g = self.graph(4, "5-MINUTE")
        self.assertTrue(kronos_rows(compile_graph(g))["kr_h"]["late"])

    def test_three_kronos_blocks_on_three_timeframes(self) -> None:
        g = acceptance_graph(extra_bars={"interval_3": "15-MINUTE"})
        g["nodes"] += [
            n("kr_q", "kronos_forecast", **kr_params(lookback=32)),
            n("gt_k", "greater_than"),
        ]
        g["edges"] = [
            x for x in g["edges"] if not (x["target"] == "sell" and x["source"] == "not_h")
        ]
        g["edges"] += [
            e("src", "bar_3", "kr_q", "bar"),
            e("kr_q", "close", "gt_k", "a"),
            e("px", "value", "gt_k", "b"),
            e("gt_k", "out", "sell", "when"),
        ]
        r = compile_graph(g)
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        self.assertEqual(sorted(x["slot"] for x in r.info["kronos"]), [1, 2, 3])

    def test_several_pocs_on_different_timeframes(self) -> None:
        g = acceptance_graph()
        g["nodes"].append(
            n("poc1", "volume_profile_poc", mode="session", session="day", bin_ticks=10)
        )
        g["nodes"].append(n("gt_q", "greater_than"))
        g["edges"] += [
            e("src", "bar", "poc1", "bar"),
            e("poc1", "vah", "gt_q", "a"),
            e("px", "value", "gt_q", "b"),
            e("gt_q", "out", "sell", "when"),
        ]
        g["edges"] = [
            x for x in g["edges"] if not (x["target"] == "sell" and x["source"] == "not_h")
        ]
        r = compile_graph(g)
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        self.assertIn("_vp5", r.code)
        self.assertEqual(len(re.findall(r"= _VolumeProfile\(", r.code or "")), 2)

    def test_session_poc_on_a_slow_timeframe(self) -> None:
        g = acceptance_graph(poc={"mode": "session", "session": "day"})
        r = compile_graph(g)
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        # the session of a 1-hour profile is 24 of ITS candles
        self.assertEqual(
            [(s["slot"], s["bars"]) for s in r.info["native_warmup"]["slots"]], [(2, 96)]
        )

    def test_the_remaining_refusals_are_unchanged(self) -> None:
        # VWAP needs the original bars: shortest timeframe only
        g = acceptance_graph()
        g["nodes"].append(n("vw", "vwap"))
        g["edges"] += [
            e("src", "bar_2", "vw", "bar"),
            e("vw", "value", "gt_p", "b"),
        ]
        g["edges"] = [x for x in g["edges"] if not (x["target"] == "gt_p" and x["source"] == "px")]
        self.assertIn("mtf_bar_object", codes(compile_graph(g), "error"))
        # a Precise profile is built from live trades: trigger timeframe only
        g = acceptance_graph(poc={"mode": "precise"})
        self.assertIn("mtf_volume_profile", codes(compile_graph(g), "error"))
        self.assertTrue(compile_graph(acceptance_graph(poc={"mode": "precise"}, poc_port="bar")).ok)


class TestOldGraphsAreUntouched(unittest.TestCase):
    def test_a_single_timeframe_kronos_module_has_no_new_text(self) -> None:
        g = json.loads((GOLDEN / "kronos_basic.graph.json").read_text())
        r = compile_graph(g)
        self.assertTrue(r.ok)
        for text in ("KRONOS_TF", "_kr_push", "_kr_late", '"series"', "NATIVE_BASE_BARS_OTHER"):
            self.assertNotIn(text, r.code or "")
        self.assertNotIn("needs_node", r.info)
        self.assertTrue(all(row["base"] for row in r.info["kronos"]))
        self.assertEqual(
            r.code, (GOLDEN / "kronos_basic.py").read_text(), "the golden module changed"
        )

    def test_a_base_series_block_in_a_multi_timeframe_graph_is_an_old_style_module(self) -> None:
        g = json.loads((GOLDEN / "kronos_mtf.graph.json").read_text())
        r = compile_graph(g)
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        self.assertNotIn("KRONOS_TF", r.code or "")
        self.assertNotIn("needs_node", r.info)
        self.assertEqual(r.code, (GOLDEN / "kronos_mtf.py").read_text())

    def test_the_old_node_contract_still_holds_for_an_old_style_module(self) -> None:
        # what node/kronos_feed.attach of the Patch 5.3 node reads from a module (frozen here)
        for name in ("kronos_basic", "kronos_defaults", "kronos_mtf"):
            r = compile_graph(json.loads((GOLDEN / f"{name}.graph.json").read_text()))
            ns: dict[str, Any] = {}
            exec(compile(r.code or "", "<generated>", "exec"), ns)  # our own generated module
            s = ns["create_strategy"](COIN, "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL", {})
            plan = s.kronos_plan()
            self.assertEqual(sorted(plan), ["bar_ns", "blocks"], name)
            for spec in plan["blocks"].values():
                self.assertEqual(len(spec), 5)
            self.assertIsInstance(plan["bar_ns"], int)
            feed = InstantFeed()
            s.kronos_set(feed, {int(i): 1 for i in plan["blocks"]})
            self.assertTrue(callable(s._kr_warm_done))

    def test_a_graph_with_pre_warmed_volume_blocks_and_no_new_block_seeds_nothing(self) -> None:
        # a Kronos block on the base series, a profile on the TRIGGER timeframe (pre-warmed from klines)
        # and a 1-hour price block: the 1-hour timeframe keeps the aggregated warm-up, as before
        g = {
            "schema_version": 1,
            "name": "old style",
            "nodes": [
                n("src", "bars", instrument_id=COIN, interval="1-MINUTE", interval_2="1-HOUR"),
                n("px", "price", field="close"),
                n("pxh", "price", field="close"),
                n("kr", "kronos_forecast", **kr_params()),
                n("poc", "volume_profile_poc", mode="rolling", rolling_bars=50, bin_ticks=10),
                n("a", "greater_than"),
                n("b", "greater_than"),
                n("c", "greater_than"),
                n("ab", "and"),
                n("abc", "and"),
                n("size", "position_size", mode="fixed_qty", qty=1),
                n("buy", "market_buy"),
            ],
            "edges": [
                e("src", "bar", "px", "bar"),
                e("src", "bar_2", "pxh", "bar"),
                e("src", "bar", "kr", "bar"),
                e("src", "bar", "poc", "bar"),
                e("kr", "close", "a", "a"),
                e("px", "value", "a", "b"),
                e("poc", "poc", "b", "a"),
                e("px", "value", "b", "b"),
                e("pxh", "value", "c", "a"),
                e("px", "value", "c", "b"),
                e("a", "out", "ab", "a"),
                e("b", "out", "ab", "b"),
                e("ab", "out", "abc", "a"),
                e("c", "out", "abc", "b"),
                e("abc", "out", "buy", "when"),
                e("size", "size", "buy", "size"),
            ],
        }
        r = compile_graph(g)
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        nw = r.info["native_warmup"]
        self.assertFalse(nw["enabled"])  # the kline pre-warm owns the history, as before
        self.assertEqual(nw["slots"], [])
        self.assertNotIn("needs_node", r.info)
        self.assertNotIn("NATIVE_BASE_BARS", r.code or "")


class TestVolumeBlocksNextToSlowBlocks(unittest.TestCase):
    """
    The kline pre-warm (VWAP / OBV / a profile on the trigger) and the native seeds of a slow block in one
    graph: the seeds are used for the slow timeframe only.
    """

    def graph(self) -> dict[str, Any]:
        g = acceptance_graph()
        g["nodes"].append(n("obv", "obv"))
        g["nodes"].append(n("gt_o", "greater_than"))
        g["edges"] += [
            e("src", "bar", "obv", "bar"),
            e("obv", "value", "gt_o", "a"),
            e("px", "value", "gt_o", "b"),
            e("gt_o", "out", "sell", "when"),
        ]
        g["edges"] = [
            x for x in g["edges"] if not (x["target"] == "sell" and x["source"] == "not_h")
        ]
        return g

    def test_it_compiles_with_both_warm_ups(self) -> None:
        r = compile_graph(self.graph())
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        nw = r.info["native_warmup"]
        self.assertTrue(nw["enabled"])
        self.assertEqual([s["slot"] for s in nw["slots"]], [2])
        self.assertIn("base_bars_other", nw)
        code = r.code or ""
        self.assertIn("def vol_plan(", code)
        self.assertIn("def native_plan(", code)
        self.assertEqual(code.count("def _warm_bars("), 1)  # ONE merged method
        self.assertIn("NATIVE_BASE_BARS_OTHER", code)
        ns: dict[str, Any] = {}
        exec(compile(code, "<generated>", "exec"), ns)  # our own generated module

    def test_the_slow_profile_is_not_gated_by_the_pre_warm_cut_over(self) -> None:
        code = compile_graph(self.graph()).code or ""
        self.assertNotIn("if o1_bar_2.ts_event > self._vol_cut", code)
        profile_line = next(x for x in code.splitlines() if "self._vp5.add_bar(" in x)
        gate_before = code[: code.index(profile_line)].rsplit("\n", 2)[-2]
        self.assertNotIn("_vol_cut", gate_before)


class TestOwnCandlesAndSchedule(unittest.TestCase):
    def rig(self, **over: Any) -> tuple[Rig, Any, InstantFeed]:
        g = acceptance_graph(
            kr_slow={"lookback": 16, "every_n": over.get("n", 1)},
            kr_base={"lookback": 16, "every_n": 5},
            poc={"rolling_bars": 5},
        )
        rig = Rig(g, live=True)
        feed = InstantFeed()
        s = rig.strategy(feed)
        s._vp5.set_instrument(0.01, 2, HOUR)
        return rig, s, feed

    def test_each_block_sees_exactly_its_own_timeframes_candles(self) -> None:
        rig, s, feed = self.rig()
        rig.run(s, minute_bars(0, 30 * 60), live_from=20 * 60 + 10)
        ih, im = rig.index_of("kr_h"), rig.index_of("kr_m")
        hourly = [x for x in feed.log if x[0] == ih]
        minutely = [x for x in feed.log if x[0] == im]
        self.assertTrue(hourly and minutely)
        for _b, open_ns, bar_ns, rows in hourly:
            self.assertEqual(bar_ns, HOUR)
            self.assertEqual(len(rows), 16)
            self.assertEqual(rows[-1][0], open_ns)
            self.assertTrue(all(rows[k][0] - rows[k - 1][0] == HOUR for k in range(1, 16)))
            # the candle IS the hour: open of its first minute, close of its last, extremes, volume sum
            first = (rows[-1][0] - MIDNIGHT) // MIN
            mins = [candle(first + j) for j in range(60)]
            self.assertEqual(rows[-1][1], mins[0][0])
            self.assertEqual(rows[-1][4], mins[-1][3])
            self.assertEqual(rows[-1][2], max(m[1] for m in mins))
            self.assertEqual(rows[-1][3], min(m[2] for m in mins))
            self.assertAlmostEqual(rows[-1][5], sum(m[4] for m in mins))
        for _b, open_ns, bar_ns, rows in minutely:
            self.assertEqual(bar_ns, MIN)
            self.assertEqual(rows[-1][0], open_ns)

    def test_the_schedule_runs_on_each_blocks_own_clock(self) -> None:
        for every in (1, 3):
            with self.subTest(every=every):
                rig, s, feed = self.rig(n=every)
                rig.run(s, minute_bars(0, 40 * 60), live_from=20 * 60 + 10)
                ih = rig.index_of("kr_h")
                opens = [(o - MIDNIGHT) // HOUR for b, o, *_ in feed.log if b == ih]
                # the first one is the history replay's last closed hour; then every N-th hour
                self.assertEqual(opens[0], 19)
                self.assertEqual([x for x in opens[1:] if x % every], [])
                self.assertEqual(opens[1:], [x for x in range(20, 40) if x % every == 0])
                im = rig.index_of("kr_m")
                mins = [(o - MIDNIGHT) // MIN for b, o, *_ in feed.log if b == im]
                self.assertEqual(
                    mins[1:], [x for x in range(20 * 60 + 10, 40 * 60 - 1) if x % 5 == 0]
                )

    def test_the_worked_example_one_minute_trigger_one_hour_block(self) -> None:
        rig, s, feed = self.rig()
        rig.run(s, minute_bars(0, 30 * 60), live_from=20 * 60 + 10)
        rows = rig.rows(s)
        ih = rig.index_of("kr_h")
        made_at_21 = next(r for r in feed.rows[ih] if (r[0] - MIDNIGHT) // HOUR == 20)

        def at(minute: int) -> Any:  # the evaluation of the trigger bar CLOSING at `minute`
            return rows[MIDNIGHT + minute * MIN][f"o{ih}_close"]

        # made at 21:00:00 (the close of the 20:00 hour): NOT usable at the 21:00 evaluation (its trigger
        # bar closes 21:00 and opened 20:59), usable from the 21:01 evaluation (the bar opened at 21:00)
        self.assertNotEqual(at(21 * 60), made_at_21[2])
        self.assertEqual(at(21 * 60 + 1), made_at_21[2])
        self.assertEqual(at(22 * 60), made_at_21[2])  # held to the end of the hour
        self.assertNotEqual(at(22 * 60 + 1), made_at_21[2])  # replaced by the 22:00 forecast

    def test_a_value_never_depends_on_a_candle_that_closed_after_the_evaluation(self) -> None:
        # run the same stream cut right after an evaluation: that evaluation is unchanged by what follows
        rig, s, feed = self.rig()
        stream = minute_bars(0, 26 * 60)
        rig.run(s, stream, live_from=20 * 60 + 10)
        full = rig.rows(s)
        cut_rig, cs, _cf = self.rig()
        cut_rig.run(cs, stream[: 22 * 60 + 5], live_from=20 * 60 + 10)
        short = cut_rig.rows(cs)
        for ts, row in short.items():
            for key in row:
                self.assertEqual(row[key], full[ts][key], (ts, key))

    def test_hold_and_fresh_count_the_blocks_own_candles(self) -> None:
        rig, s, feed = self.rig(n=1)
        ih = rig.index_of("kr_h")
        rig.run(s, minute_bars(0, 24 * 60), live_from=20 * 60 + 10)
        rows = rig.rows(s)
        # a forecaster that stops: nothing new arrives from 21:00; fresh for 1 hour, held for 2, then gone
        stale = InstantFeed()
        stale.rows[ih] = [r for r in feed.rows[ih] if (r[0] - MIDNIGHT) // HOUR <= 19]
        stale.submit = lambda *a: None  # type: ignore[method-assign]
        rig2, s2, _f = self.rig(n=1)
        s2.kronos_set(stale, {})
        rig2.run(s2, minute_bars(0, 24 * 60))
        r2 = rig2.rows(s2)

        def state(minute: int) -> tuple[Any, Any]:
            row = r2[MIDNIGHT + minute * MIN]
            return row[f"o{ih}_close"], row[f"o{ih}_fresh"]

        self.assertTrue(state(20 * 60 + 1)[1])  # made on hour 19: age 1 hour: fresh
        self.assertIsNotNone(state(21 * 60 + 1)[0])  # age 2: held
        self.assertFalse(state(21 * 60 + 1)[1])
        self.assertIsNone(state(22 * 60 + 1)[0])  # age 3 > 2 x N: gone
        self.assertTrue(rows)  # (the first rig ran too)

    def test_a_gap_in_the_base_bars_stops_the_slow_requests_until_the_window_is_whole(self) -> None:
        rig, s, feed = self.rig()
        bars = minute_bars(0, 26 * 60)
        del bars[21 * 60 + 5 : 21 * 60 + 25]  # twenty minutes missing in hour 21
        rig.run(s, bars, live_from=20 * 60 + 10)
        ih = rig.index_of("kr_h")
        # the bucket missing its last base bars is still emitted when the next begins: hour 21 is a
        # (partial) candle, and every request is a window of CONSECUTIVE hours
        for _b, _o, bar_ns, rows in [x for x in feed.log if x[0] == ih]:
            self.assertTrue(all(rows[k][0] - rows[k - 1][0] == bar_ns for k in range(1, len(rows))))

    def test_the_first_partial_bucket_is_dropped(self) -> None:
        rig, s, feed = self.rig()
        # a run that starts at 10:30: the 10:00 hour is incomplete and is never a candle
        rig.run(s, minute_bars(10 * 60 + 30, 4 * 60), live_from=None)
        ih = rig.index_of("kr_h")
        win = s._kr_win[ih]
        self.assertTrue(win)
        self.assertNotIn(MIDNIGHT + 10 * HOUR, [r[0] for r in win])
        self.assertEqual(win[0][0], MIDNIGHT + 11 * HOUR)


class TestPocOnASlowTimeframe(unittest.TestCase):
    def test_it_equals_a_single_timeframe_strategy_on_that_timeframe_over_the_same_candles(
        self,
    ) -> None:
        # the slow profile of the multi-timeframe strategy vs a 1-HOUR-only strategy fed the same candles
        slow = acceptance_graph(poc={"rolling_bars": 6})
        rig = Rig(slow)
        s = rig.strategy()
        s._vp5.set_instrument(0.01, 2, HOUR)
        stream = minute_bars(0, 24 * 60)
        rig.run(s, stream)
        # the single timeframe strategy: 1-HOUR bars
        single = {
            "schema_version": 1,
            "name": "one hour",
            "nodes": [
                n("src", "bars", instrument_id=COIN, interval="1-HOUR"),
                n("px", "price", field="close"),
                n(
                    "poc",
                    "volume_profile_poc",
                    mode="rolling",
                    rolling_bars=6,
                    bin_ticks=25,
                    value_area_pct=68,
                ),
                n("gt", "greater_than"),
                n("size", "position_size", mode="fixed_qty", qty=1),
                n("buy", "market_buy"),
            ],
            "edges": [
                e("src", "bar", "px", "bar"),
                e("src", "bar", "poc", "bar"),
                e("poc", "poc", "gt", "a"),
                e("px", "value", "gt", "b"),
                e("gt", "out", "buy", "when"),
                e("size", "size", "buy", "size"),
            ],
        }
        rig1 = Rig(single)
        s1 = rig1.strategy()
        s1._vp5.set_instrument(0.01, 2, HOUR) if hasattr(s1, "_vp5") else None
        vp = next(a for a in dir(s1) if re.fullmatch(r"_vp\d+", a))
        getattr(s1, vp).set_instrument(0.01, 2, HOUR)
        poc1 = f"o{vp[3:]}_poc"
        from nautilus_trader.model import Bar, BarType, Price, Quantity

        bt = BarType.from_str("BTCUSDT-LINEAR.BYBIT-1-HOUR-LAST-EXTERNAL")
        hours = []
        for h in range(24):
            mins = [candle(h * 60 + j) for j in range(60)]
            ts = MIDNIGHT + (h + 1) * HOUR
            hours.append(
                Bar(
                    bt,
                    Price(mins[0][0], 2),
                    Price(max(m[1] for m in mins), 2),
                    Price(min(m[2] for m in mins), 2),
                    Price(mins[-1][3], 2),
                    Quantity(sum(m[4] for m in mins), 3),
                    ts,
                    ts,
                )
            )
        for bar in hours:
            s1._process(bar, False)
        one = {ts: row[poc1] for ts, row in rig1.rows(s1).items()}
        slow_rows = rig.rows(s)
        poc_slow = f"o{rig.index_of('poc')}_poc"
        compared = 0
        for ts, value in one.items():
            if value is None:
                continue
            # the trigger evaluation at the hour's close sees the profile that includes that hour
            self.assertEqual(slow_rows[ts][poc_slow], value, ts)
            compared += 1
        self.assertGreaterEqual(compared, 15)


class TestSeedingTheHistory(unittest.TestCase):
    def payload(self, hours: int, cut: int) -> dict[str, Any]:
        rows = []
        for h in range(cut - hours, cut):
            mins = [candle(h * 60 + j) for j in range(60)]
            rows.append(
                (
                    MIDNIGHT + (h + 1) * HOUR,
                    mins[0][0],
                    max(m[1] for m in mins),
                    min(m[2] for m in mins),
                    mins[-1][3],
                    sum(m[4] for m in mins),
                )
            )
        return {"slots": {2: {"cut_ns": MIDNIGHT + cut * HOUR, "bars": rows}}, "base": []}

    def test_native_candles_seed_the_slow_window_and_the_slow_profile(self) -> None:
        g = acceptance_graph(kr_slow={"lookback": 16, "every_n": 1}, poc={"rolling_bars": 5})
        rig = Rig(g, live=True)
        feed = InstantFeed()
        s = rig.strategy(feed)
        s._vp5.set_instrument(0.01, 2, HOUR)
        plan = s.native_plan(MIDNIGHT + 20 * HOUR + 10 * MIN)
        slot = plan["slots"][0]
        self.assertEqual((slot["slot"], slot["need"], slot["step_ns"]), (2, 16, HOUR))
        self.assertEqual(slot["cut_ns"], MIDNIGHT + 20 * HOUR)
        s.native_set(self.payload(slot["bars"], 20))
        s._native_prepare()
        self.assertTrue(s._native)
        base = minute_bars(20 * 60 - 20, 30)  # the base history after / around the cut
        s._warm_feed(base)
        ih = rig.index_of("kr_h")
        win = s._kr_win[ih]
        self.assertEqual(len(win), 16)
        self.assertEqual(win[-1][0], MIDNIGHT + 19 * HOUR)  # the last native candle
        self.assertTrue(all(win[k][0] - win[k - 1][0] == HOUR for k in range(1, 16)))
        # the POC window holds 5 real candles at the start: a value from the first evaluation
        self.assertIsNotNone(s._vp5.result(100.0))
        s._kr_warm_done()
        self.assertEqual([x[1] for x in feed.log if x[0] == ih], [MIDNIGHT + 19 * HOUR])

    def test_the_seeds_work_next_to_the_pre_warmed_volume_blocks(self) -> None:
        g = TestVolumeBlocksNextToSlowBlocks().graph()
        g["nodes"] = [
            dict(x, params={**x["params"], "lookback": 16, "every_n": 1})
            if x["id"] == "kr_h"
            else x
            for x in g["nodes"]
        ]
        rig = Rig(g, live=True)
        s = rig.strategy(InstantFeed())
        plan = s.native_plan(MIDNIGHT + 20 * HOUR + 10 * MIN)
        s.native_set(self.payload(plan["slots"][0]["bars"], 20))
        s._native_prepare()
        self.assertTrue(s._native)
        # one merged history request (see `_warm_bars` in the generated module)
        self.assertEqual((rig.code).count("def _warm_bars("), 1)


class TestEqualsASingleTimeframeStrategy(unittest.TestCase):
    def test_the_requests_for_a_slow_slot_equal_those_of_a_one_hour_strategy(self) -> None:
        from platform_api.tests.d44_rig import hour_bars

        slow = Rig(
            acceptance_graph(
                kr_slow={"lookback": 16, "every_n": 3}, kr_base={"lookback": 16, "every_n": 5}
            ),
            live=True,
        )
        mtf_feed = InstantFeed()
        s = slow.strategy(mtf_feed)
        slow.run(s, minute_bars(0, 40 * 60), live_from=22 * 60 + 5)
        ih = slow.index_of("kr_h")
        # a plain 1-HOUR strategy with the same block settings, fed the same hours
        single = {
            "schema_version": 1,
            "name": "one hour",
            "nodes": [
                n("src", "bars", instrument_id=COIN, interval="1-HOUR"),
                n("px", "price", field="close"),
                n("kr", "kronos_forecast", **kr_params(lookback=16, every_n=3)),
                n("gt", "greater_than"),
                n("size", "position_size", mode="fixed_qty", qty=1),
                n("buy", "market_buy"),
            ],
            "edges": [
                e("src", "bar", "px", "bar"),
                e("src", "bar", "kr", "bar"),
                e("kr", "close", "gt", "a"),
                e("px", "value", "gt", "b"),
                e("gt", "out", "buy", "when"),
                e("size", "size", "buy", "size"),
            ],
        }
        one = Rig(single, live=True)
        one_feed = InstantFeed()
        s1 = one.strategy(one_feed, bar_type="BTCUSDT-LINEAR.BYBIT-1-HOUR-LAST-EXTERNAL")
        hours = hour_bars(0, 40)
        one.run(s1, hours, live_from=22)
        mine = {o: w for b, o, _n, w in mtf_feed.log if b == ih}
        theirs = {o: w for _b, o, _n, w in one_feed.log}
        shared = sorted(set(mine) & set(theirs))
        self.assertGreaterEqual(len(shared), 7)
        for t in shared:  # the same windows (hence the same cache keys of the API / hub)
            self.assertEqual([tuple(r) for r in mine[t]], [tuple(r) for r in theirs[t]], t)

    def test_a_block_faster_than_the_trigger_keeps_the_old_rule(self) -> None:
        # trigger 1-HOUR, a block on the 1-minute base series: looked up when its own candle closes, so
        # at the hour evaluation it holds the forecast made on the candle BEFORE the closing one
        g = acceptance_graph(trigger="1-HOUR", kr_base={"lookback": 16, "every_n": 1})
        # a trigger-clock block that reads the 1-minute forecast next to a 1-hour price: it reads the HELD value
        g["nodes"] += [n("pxh", "price", field="close"), n("gt_x", "greater_than")]
        g["edges"] = [
            x for x in g["edges"] if not (x["target"] == "sell" and x["source"] == "not_h")
        ]
        g["edges"] += [
            e("src", "bar_2", "pxh", "bar"),
            e("kr_m", "close", "gt_x", "a"),
            e("pxh", "value", "gt_x", "b"),
            e("gt_x", "out", "sell", "when"),
        ]
        rig = Rig(g, live=True)
        feed = InstantFeed()
        s = rig.strategy(feed)
        rig.run(s, minute_bars(0, 30 * 60), live_from=20 * 60 + 10)
        im = rig.index_of("kr_m")
        rows = rig.rows(s)
        evals = [ts for ts in rows if ts > MIDNIGHT + 21 * HOUR and ts % HOUR == 0][:3]
        self.assertTrue(evals)
        for ts in evals:
            made = (
                ts - 2 * MIN
            )  # opened two minutes before the evaluation (the candle before the last)
            want = next(r for r in feed.rows[im] if r[0] == made)
            self.assertEqual(rows[ts][f"o{im}_close"], want[2], ts)


class TestWarmupFigures(unittest.TestCase):
    """
    Review round 1 (B1, B2): the native figures count every timeframe in ONE unit and the acceptance
    graph carries no misleading warm-up warning.
    """

    HELD = {"extra_bars": {"interval_3": "4-HOUR", "trigger_interval": "1-HOUR"}}

    def compiled(self, **kw: Any) -> Any:
        r = compile_graph(acceptance_graph(**kw))
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        return r

    def test_a_held_back_timeframe_is_not_multiplied_by_its_ratio_twice(self) -> None:
        r = self.compiled(
            **self.HELD, poc_port="bar_2", kr_slow_port="bar_3", kr_base={"lookback": 128}
        )
        nw = r.info["native_warmup"]
        self.assertEqual(
            nw["base_bars"], 60 * 60 + 59
        )  # the 60 hourly candles once + a partial one
        self.assertEqual(nw["base_bars_other"], 128)
        self.assertEqual([(s["slot"], s["bars"]) for s in nw["slots"]], [(3, 96)])
        self.assertLessEqual(nw["base_bars"], r.info["warmup_bars"])
        self.assertIn("NATIVE_BASE_BARS = 3659", r.code or "")

    def test_a_profile_on_the_trigger_counts_its_own_candles_in_base_bars(self) -> None:
        r = self.compiled(
            extra_bars={"interval_3": "15-MINUTE", "trigger_interval": "15-MINUTE"},
            poc_port="bar_3",
        )
        self.assertEqual(r.info["native_warmup"]["base_bars"], 60 * 15 + 14)
        self.assertLessEqual(r.info["native_warmup"]["base_bars"], r.info["warmup_bars"])

    def test_an_unseeded_graph_has_no_inflated_figure(self) -> None:
        r = self.compiled(trigger="1-HOUR")
        self.assertFalse(r.info["native_warmup"]["enabled"])
        self.assertLessEqual(r.info["native_warmup"]["base_bars"], r.info["warmup_bars"])

    def test_a_slower_kronos_lookback_does_not_leak_into_the_trigger_slot(self) -> None:
        r = self.compiled(**self.HELD, poc_port="bar", kr_slow_port="bar_3")
        got = [(s["slot"], s["bars"]) for s in r.info["native_warmup"]["slots"]]
        self.assertEqual(got, [(2, 1), (3, 96)])

    def test_the_acceptance_graph_has_no_misleading_warm_up_warning(self) -> None:
        r = compile_graph(acceptance_graph())
        got = [i.code for i in r.issues]
        self.assertNotIn("mtf_warmup_long", got)
        self.assertNotIn("mtf_warmup_too_long", got)
        fallback = next(i for i in r.issues if i.code == "mtf_native_fallback")
        self.assertIn("falls back", fallback.message)

    def test_a_long_lookback_is_judged_on_the_native_figure(self) -> None:
        # 4-hour candles x 400 is far more than 90,000 base bars aggregated, but 400 klines natively
        r = self.compiled(
            interval_2="4-HOUR", kr_slow={"lookback": 400, "horizon": 10}, poc={"rolling_bars": 50}
        )
        self.assertGreater(r.info["warmup_bars"], 90_000)
        self.assertNotIn("mtf_warmup_too_long", [i.code for i in r.issues])


class TestRound2(unittest.TestCase):
    """
    Review round 2: the partial-candle margin of an unseeded timeframe, and the bounded fallback.
    """

    def graph(self) -> dict[str, Any]:
        g = acceptance_graph(extra_bars={"interval_3": "15-MINUTE"})
        g["nodes"] += [
            n("obv", "obv"),
            n("pe", "price", field="close"),
            n("ema", "ema", period=40),
            n("gt_o", "greater_than"),
            n("gt_e", "greater_than"),
            n("both_e", "and"),
        ]
        g["edges"] = [
            x for x in g["edges"] if not (x["target"] == "sell" and x["source"] == "not_h")
        ]
        g["edges"] += [
            e("src", "bar_3", "obv", "bar"),
            e("src", "bar_3", "pe", "bar"),
            e("pe", "value", "ema", "input"),
            e("obv", "value", "gt_o", "a"),
            e("px", "value", "gt_o", "b"),
            e("ema", "value", "gt_e", "a"),
            e("px", "value", "gt_e", "b"),
            e("gt_o", "out", "both_e", "a"),
            e("gt_e", "out", "both_e", "b"),
            e("both_e", "out", "sell", "when"),
        ]
        return g

    def test_the_history_that_is_asked_for_is_enough_at_every_offset_in_the_bucket(self) -> None:
        r = compile_graph(self.graph())
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])
        nw = r.info["native_warmup"]
        self.assertNotIn(
            3, [s["slot"] for s in nw["slots"]]
        )  # the pre-warmed OBV holds slot 3 back
        # 40 candles of 15 minutes, plus the partial candle a start inside one candle loses
        self.assertEqual(nw["base_bars"], 40 * 15 + 15 - 1)
        asked = nw["base_bars"] + 5
        rig = Rig(self.graph())
        ema = f"o{rig.index_of('ema')}_value"
        stream = minute_bars(0, 40 * 60)
        for offset in (1, 7, 14, 15, 16, 29):
            start = 20 * 60 + offset
            runs = {}
            for name, history in (("asked", asked), ("long", 1190)):
                s = rig.strategy()
                for bar in stream[start - history : start + 60]:
                    s._process(bar, False)
                runs[name] = {
                    ts: row[ema] for ts, row in rig.rows(s).items() if ts > MIDNIGHT + start * MIN
                }
            # (an EMA keeps a memory, so the numbers differ slightly; what must not differ is WHEN it has one)
            self.assertEqual(
                {t: v is None for t, v in runs["asked"].items()},
                {t: v is None for t, v in runs["long"].items()},
                offset,
            )
            self.assertTrue(all(v is not None for v in runs["long"].values()), offset)

    def test_the_fallback_history_request_is_capped_at_the_old_limit(self) -> None:
        from platform_api.compiler.graph import MTF_WARMUP_ERROR_BARS

        g = acceptance_graph(interval_2="1-DAY", kr_slow={"lookback": 500})
        r = compile_graph(g)
        self.assertTrue(r.ok, [i.to_json() for i in r.issues])  # long lookbacks stay accepted
        self.assertGreater(r.info["warmup_bars"], 700_000)
        code = r.code or ""
        self.assertIn(f"WARMUP_BARS = {MTF_WARMUP_ERROR_BARS}", code)
        self.assertIn(f"WARMUP_FULL_BARS = {r.info['warmup_bars']}", code)
        ns: dict[str, Any] = {}
        exec(compile(code, "<generated>", "exec"), ns)  # our own generated module
        s = ns["create_strategy"](COIN, "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL", {})
        self.assertLessEqual(
            s._warm_bars(), MTF_WARMUP_ERROR_BARS + 5
        )  # what `request_bars` is asked
        fallback = next(i for i in r.issues if i.code == "mtf_native_fallback")
        self.assertIn("capped", fallback.message)
        self.assertIn("days", fallback.message)
        self.assertIn("without a value", fallback.message)

    def test_a_capped_start_has_no_value_until_the_windows_fill_and_never_raises(self) -> None:
        g = acceptance_graph(interval_2="1-HOUR", kr_slow={"lookback": 16, "every_n": 1})
        rig = Rig(g)
        feed = InstantFeed()
        s = rig.strategy(feed)
        ih = rig.index_of("kr_h")
        rig.run(
            s, minute_bars(0, 18 * 60)
        )  # fewer than 16 whole hours: nothing to forecast from yet
        rows = rig.rows(s)
        self.assertTrue(rows)
        self.assertTrue(all(r[f"o{ih}_close"] is None for r in rows.values()))
        self.assertEqual(s._kr_err, 0)

    def test_a_graph_within_the_limit_is_not_capped(self) -> None:
        code = compile_graph(acceptance_graph()).code or ""
        self.assertNotIn("WARMUP_FULL_BARS", code)


if __name__ == "__main__":
    unittest.main()
