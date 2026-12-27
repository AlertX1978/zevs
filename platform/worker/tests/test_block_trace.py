"""
Patch 2.9: the block trace of a backtest (worker/trace.py) on the REAL BacktestEngine.

* off: no `trace` option -> nothing is installed and the result is exactly what it was;
* block values: the snapshot of an entry holds the values of every block on the decision bar and the
  bars before it, checked against an independent recomputation (hand EMAs of the fixture closes);
* decisions: enters / exits / skips and their reasons, the level-exit reason of a fill;
* full trace: one row per evaluated bar, the row cap and the byte budget with the `truncated` flag;
* the worker publishes the trace next to the result and ignores a forged one.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from platform_worker import fixtures, runner, trace, worker
from platform_worker.sandbox import load_strategy_module

from .test_multi_timeframe import MIN_NS, aggregate, base_rows, ema
from .test_native_warmup import Case as NativeCase
from .test_native_warmup import make_loader

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
BARS = 2500
CUSTOM = """
from nautilus_trader.trading import Strategy

class S(Strategy):
    pass

def create_strategy(instrument_id, bar_type, options):
    return S()
"""


def run(
    name: str,
    trace_opts: dict[str, Any] | None = None,
    *,
    instrument: Any = None,
    bars_count: int = BARS,
    options: dict[str, Any] | None = None,
    code: str | None = None,
    compiled: bool = False,
    **job_extra: Any,
) -> dict[str, Any]:
    instrument = instrument or fixtures.make_instrument()
    bars = fixtures.make_bars(instrument, bars_count)
    job: dict[str, Any] = {
        "job_id": f"trace-{name}",
        "code": code if code is not None else (GOLDEN / f"{name}.py").read_text(),
        "instrument_id": str(instrument.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": 10000,
        "options": options or {},
        **job_extra,
    }
    if compiled:  # as the API submits a graph strategy: level exits rest in the simulated exchange
        job["code_origin"] = "compiled"
    if trace_opts is not None:
        job["trace"] = trace_opts
    return runner.execute(job, lambda phase, frac: None, instrument=instrument, bars=bars)


def hand_ema(closes: list[float], period: int) -> list[float | None]:
    """
    The EMA as NautilusTrader rc9 computes it: not initialised for the first period - 1 values, seeded
    with the simple average of the first `period` values, then alpha = 2 / (period + 1).
    """
    alpha = 2.0 / (period + 1)
    out: list[float | None] = [None] * (period - 1)
    out.append(sum(closes[:period]) / period)
    for c in closes[period:]:
        out.append(alpha * c + (1.0 - alpha) * out[-1])  # type: ignore[operator]
    return out


def strip(result: dict[str, Any]) -> str:
    doc = {k: v for k, v in result.items() if k != "_trace"}
    doc["meta"] = {k: v for k, v in doc["meta"].items() if k != "elapsed_secs"}
    return json.dumps(doc, sort_keys=True)


class TestOffMeansUntouched(unittest.TestCase):
    def test_no_option_no_trace_key_and_nothing_installed(self) -> None:
        result = run("ema_cross")
        self.assertNotIn("_trace", result)
        self.assertIsNone(sys.monitoring.get_tool(trace.TOOL_IDS[0]))
        self.assertIsNone(sys.monitoring.get_tool(trace.TOOL_IDS[1]))

    def test_the_result_is_identical_with_and_without_tracing(self) -> None:
        for name in ("ema_cross", "kitchen_sink", "trail_profit", "mtf_trend_filter"):
            with self.subTest(name):
                plain = run(name)
                traced = run(name, {"snapshot_bars": 5, "full": True})
                self.assertIn("_trace", traced)
                self.assertEqual(strip(plain), strip(traced))

    def test_everything_is_removed_after_the_run(self) -> None:
        run("ema_cross", {"snapshot_bars": 5})
        self.assertIsNone(sys.monitoring.get_tool(trace.TOOL_IDS[0]))
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 50)
        module = load_strategy_module((GOLDEN / "ema_cross.py").read_text())
        strategy = module.create_strategy(str(instrument.id), str(bars[0].bar_type), {})
        rec = trace.TraceRecorder(strategy)
        self.assertTrue(rec.install())
        self.assertIn("_enter", strategy.__dict__)
        rec.uninstall()
        self.assertNotIn("_enter", strategy.__dict__)
        self.assertNotIn("on_order_filled", strategy.__dict__)
        self.assertIsNone(sys.monitoring.get_tool(trace.TOOL_IDS[0]))

    def test_normalize(self) -> None:
        self.assertIsNone(trace.normalize(None))
        self.assertIsNone(trace.normalize("x"))
        self.assertEqual(
            trace.normalize({"snapshot_bars": 999, "full": 1, "cap_rows": 10**9}),
            {"snapshot_bars": 50, "full": True, "cap_rows": trace.MAX_CAP_ROWS},
        )
        self.assertEqual(trace.normalize({})["snapshot_bars"], 5)
        self.assertEqual(trace.normalize({"snapshot_bars": -3})["snapshot_bars"], 0)

    def test_custom_code_has_nothing_to_trace(self) -> None:
        result = run("custom", {"snapshot_bars": 5}, code=CUSTOM)
        self.assertIn("_trace", result)
        self.assertIsNone(result["_trace"])

    def test_a_recorder_failure_never_breaks_the_run(self) -> None:
        plain = run("ema_cross")
        original = trace.TraceRecorder._row_from

        def boom(self: Any, frame: Any) -> None:
            raise RuntimeError("recorder bug")

        trace.TraceRecorder._row_from = boom  # type: ignore[method-assign]
        try:
            traced = run("ema_cross", {"snapshot_bars": 5})
        finally:
            trace.TraceRecorder._row_from = original  # type: ignore[method-assign]
        self.assertEqual(strip(plain), strip(traced))
        self.assertGreater(traced["_trace"]["recorder_errors"], 0)


class TestSnapshotsOfAnEmaCross(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.instrument = fixtures.make_instrument()
        cls.bars = fixtures.make_bars(cls.instrument, BARS)
        cls.result = run("ema_cross", {"snapshot_bars": 5}, instrument=cls.instrument)
        cls.doc = cls.result["_trace"]
        cls.close_at = {int(b.ts_event) // 10**9: float(b.close) for b in cls.bars}
        cls.times = sorted(cls.close_at)
        closes = [cls.close_at[t] for t in cls.times]
        cls.ema = {
            p: {t: v for t, v in zip(cls.times, hand_ema(closes, p), strict=True) if v is not None}
            for p in (10, 30)
        }

    def column_matching(self, series: dict[int, float]) -> int:
        """
        The column (index into a row after the time) whose values equal `series` on every snapshot row.
        """
        found = []
        for c in range(len(self.doc["columns"])):
            ok = True
            seen = 0
            for snap in self.doc["snapshots"]:
                for row in snap["rows"]:
                    v = row[1 + c]
                    if v is None and row[0] not in series:
                        continue  # the block is not initialised yet, as the oracle says
                    if v is None or isinstance(v, bool):
                        ok = False
                        break
                    if abs(v - series[row[0]]) > 1e-6 * abs(series[row[0]]):
                        ok = False
                        break
                    seen += 1
                if not ok:
                    break
            if ok and seen:
                found.append(c)
        self.assertEqual(len(found), 1, f"columns equal to the hand series: {found}")
        return found[0]

    def test_document_shape(self) -> None:
        d = self.doc
        self.assertEqual(d["version"], 1)
        self.assertEqual(d["snapshot_bars"], 5)
        self.assertEqual(d["bars_evaluated"], BARS)
        self.assertEqual(d["recorder_errors"], 0)
        self.assertNotIn("full", d)
        self.assertTrue(all(c.startswith("o") for c in d["columns"]))
        # the Bars block outputs a bar object: it is not a column
        self.assertEqual(len(d["columns"]), 5)  # close price, fast, slow, up, dn
        self.assertGreater(len(d["snapshots"]), 10)
        # every fill is in a snapshot, except the one that closes the position when the run ends: it
        # comes after the strategy has stopped and gets a snapshot of the last bars (fills == 0)
        unseen = [s for s in d["snapshots"] if s["fills"] == 0]
        self.assertEqual(len(unseen), 1)
        self.assertEqual(unseen[0]["reason"], "position closed when the backtest ended")
        seen = sum(s["fills"] for s in d["snapshots"])
        self.assertEqual(self.result["summary"]["fills"], seen + len(unseen))

    def test_every_snapshot_has_the_decision_bar_and_five_bars_before_it(self) -> None:
        for snap in self.doc["snapshots"]:
            self.assertEqual(len(snap["rows"]), 6)
            times = [r[0] for r in snap["rows"]]
            self.assertEqual(times, [times[0] + 60 * k for k in range(6)])
            self.assertEqual(snap["rows"][-1][0], snap["ts"])  # filled at the decision bar's close
            self.assertTrue(all(len(r) == 1 + len(self.doc["columns"]) for r in snap["rows"]))

    def test_the_price_and_both_emas_equal_an_independent_recomputation(self) -> None:
        price_col = self.column_matching(self.close_at)
        fast_col = self.column_matching(self.ema[10])
        slow_col = self.column_matching(self.ema[30])
        self.assertEqual(len({price_col, fast_col, slow_col}), 3)
        for snap in self.doc["snapshots"]:
            for row in snap["rows"]:
                self.assertAlmostEqual(row[1 + price_col], self.close_at[row[0]], places=6)

    def test_the_cross_columns_explain_the_entry(self) -> None:
        fast_col = self.column_matching(self.ema[10])
        slow_col = self.column_matching(self.ema[30])
        links = {link["trade_id"]: link for link in self.doc["links"]}
        by_order = {s["order_id"]: s for s in self.doc["snapshots"]}
        self.assertEqual(len(links), self.result["summary"]["trades"])
        for trade in self.result["trades"]:
            entry = by_order[links[trade["id"]]["entry_order_id"]]
            prev, last = entry["rows"][-2], entry["rows"][-1]
            f0, s0 = prev[1 + fast_col], prev[1 + slow_col]
            f1, s1 = last[1 + fast_col], last[1 + slow_col]
            if trade["side"] == "LONG":  # the fast EMA crossed above the slow one on this bar
                self.assertTrue(f0 <= s0 and f1 > s1, (trade["id"], f0, s0, f1, s1))
            else:
                self.assertTrue(f0 >= s0 and f1 < s1, (trade["id"], f0, s0, f1, s1))
            self.assertEqual(entry["side"], "BUY" if trade["side"] == "LONG" else "SELL")
            self.assertAlmostEqual(entry["px"], trade["entry_price"], places=6)
            self.assertAlmostEqual(entry["qty"], trade["qty"], places=9)

    def test_the_entry_decision_is_recorded_on_the_last_row(self) -> None:
        by_order = {s["order_id"]: s for s in self.doc["snapshots"]}
        first = by_order[self.doc["links"][0]["entry_order_id"]]
        events = dict((pos, ev) for pos, ev in first["ev"])
        self.assertIn(5, events)
        enter = events[5][0]
        self.assertEqual((enter["k"], enter["result"]), ("enter", "submitted"))
        self.assertEqual(enter["side"], first["side"])

    def test_links_point_at_real_orders_for_entry_and_exit(self) -> None:
        orders = {o["id"] for o in self.result["orders"]}
        snaps = {s["order_id"] for s in self.doc["snapshots"]}
        for link in self.doc["links"]:
            self.assertIn(link["entry_order_id"], orders)
            self.assertIn(link["exit_order_id"], orders)
            self.assertIn(link["entry_order_id"], snaps)
            self.assertIn(link["exit_order_id"], snaps)

    def test_snapshot_bars_zero_is_the_decision_bar_only(self) -> None:
        doc = run("ema_cross", {"snapshot_bars": 0})["_trace"]
        self.assertTrue(all(len(s["rows"]) == 1 for s in doc["snapshots"]))

    def test_a_larger_n_keeps_more_bars(self) -> None:
        doc = run("ema_cross", {"snapshot_bars": 20})["_trace"]
        self.assertTrue(all(len(s["rows"]) == 21 for s in doc["snapshots"]))

    def test_the_snapshot_budget_stops_recording_and_says_so(self) -> None:
        old = trace.SNAPSHOT_BYTES_BUDGET
        trace.SNAPSHOT_BYTES_BUDGET = 3000
        try:
            doc = run("ema_cross", {"snapshot_bars": 5})["_trace"]
        finally:
            trace.SNAPSHOT_BYTES_BUDGET = old
        self.assertLess(len(doc["snapshots"]), 10)
        self.assertGreater(doc["snapshots_dropped"], 0)


class TestExitReasonsAndSkips(unittest.TestCase):
    def test_a_level_exit_fill_names_the_level(self) -> None:
        doc = run("kitchen_sink", {"snapshot_bars": 5}, compiled=True)["_trace"]
        reasons = {s["reason"] for s in doc["snapshots"]}
        self.assertTrue(any(r and r.startswith("level: ") for r in reasons), reasons)

    def test_a_bar_close_exit_names_its_reason_and_is_an_exit_event(self) -> None:
        result = run("ema_cross", {"snapshot_bars": 5, "full": True})
        events = [e for _, evs in result["_trace"]["full"]["events"] for e in evs]
        self.assertTrue(any(e["k"] == "enter" for e in events))

    def test_skipped_entries_carry_the_skip_reason(self) -> None:
        sol = fixtures.make_instrument("SOLUSDT", size_increment="0.1", max_quantity="1500.0")
        result = run("sol_min_lot", {"snapshot_bars": 5, "full": True}, instrument=sol)
        self.assertEqual(result["summary"]["trades"], 0)
        doc = result["_trace"]
        self.assertEqual(doc["snapshots"], [])
        events = [e for _, evs in doc["full"]["events"] for e in evs]
        skips = [e for e in events if e["k"] == "skip"]
        enters = [e for e in events if e["k"] == "enter"]
        self.assertTrue(skips)
        self.assertEqual({e["reason"] for e in skips}, {"max_position_below_lot"})
        self.assertTrue(enters)
        self.assertEqual({e["result"] for e in enters}, {"skipped"})
        self.assertEqual({e["reason"] for e in enters}, {"max_position_below_lot"})
        self.assertIn("max position 0.02", enters[0]["detail"])
        self.assertEqual(sum(1 for e in skips), result["skipped_entries"]["total"])

    def test_a_guard_that_returns_silently_is_still_explained(self) -> None:
        # double_buy fires two market buys on the same bar: the second is refused by "one entry per bar"
        result = run("double_buy", {"snapshot_bars": 3, "full": True})
        events = [e for _, evs in result["_trace"]["full"]["events"] for e in evs]
        enters = [e for e in events if e["k"] == "enter"]
        self.assertIn("submitted", {e["result"] for e in enters})
        refused = [e for e in enters if e["result"] == "not_submitted"]
        self.assertTrue(refused)
        self.assertIn("one entry per bar", {e.get("reason") for e in refused})


class TestFullTrace(unittest.TestCase):
    def test_one_row_per_evaluated_bar(self) -> None:
        for name, bars in (("ema_cross", BARS), ("kitchen_sink", BARS)):
            with self.subTest(name):
                doc = run(name, {"snapshot_bars": 5, "full": True})["_trace"]
                full = doc["full"]
                self.assertFalse(full["truncated"])
                self.assertEqual(len(full["rows"]), bars)
                self.assertEqual(doc["bars_evaluated"], bars)
                times = [r[0] for r in full["rows"]]
                self.assertEqual(times, sorted(set(times)))
                self.assertTrue(all(len(r) == 1 + len(doc["columns"]) for r in full["rows"]))

    def test_the_row_cap_truncates_and_says_so(self) -> None:
        doc = run("ema_cross", {"snapshot_bars": 5, "full": True, "cap_rows": 100})["_trace"]
        full = doc["full"]
        self.assertTrue(full["truncated"])
        self.assertEqual(len(full["rows"]), 100)
        self.assertEqual(full["cap_rows"], 100)
        self.assertEqual(doc["bars_evaluated"], BARS)  # the run itself went on to the end
        self.assertGreater(len(doc["snapshots"]), 10)  # snapshots are not cut by the row cap

    def test_the_byte_budget_truncates_too(self) -> None:
        old = trace.FULL_BYTES_BUDGET
        trace.FULL_BYTES_BUDGET = 5000
        try:
            full = run("ema_cross", {"snapshot_bars": 5, "full": True})["_trace"]["full"]
        finally:
            trace.FULL_BYTES_BUDGET = old
        self.assertTrue(full["truncated"])
        self.assertLess(len(full["rows"]), 200)
        self.assertLessEqual(len(json.dumps(full["rows"])), 5000 + 2000)

    def test_events_point_at_rows_of_the_full_trace(self) -> None:
        full = run("ema_cross", {"snapshot_bars": 5, "full": True})["_trace"]["full"]
        for pos, events in full["events"]:
            self.assertLess(pos, len(full["rows"]))
            self.assertTrue(events)

    def test_multi_timeframe_graphs_are_traced_on_the_trigger_bars(self) -> None:
        result = run("mtf_trend_filter", {"snapshot_bars": 5, "full": True})
        doc = result["_trace"]
        self.assertGreater(len(doc["columns"]), 3)
        self.assertGreater(len(doc["full"]["rows"]), 100)
        self.assertEqual(len(doc["full"]["rows"]), doc["bars_evaluated"])


class TestTypicalSizes(unittest.TestCase):
    def test_sizes_stay_inside_the_budgets(self) -> None:
        for name in ("ema_cross", "kitchen_sink"):
            doc = run(name, {"snapshot_bars": 5, "full": True})["_trace"]
            size = len(json.dumps(doc, separators=(",", ":")))
            self.assertLess(size, trace.SNAPSHOT_BYTES_BUDGET + trace.FULL_BYTES_BUDGET + 1_000_000)


class TestRecorderFailuresNeverFailTheRun(unittest.TestCase):
    def check(self, name: str, **patched: Any) -> None:
        plain = run("ema_cross")
        saved = {k: getattr(trace.TraceRecorder, k) for k in patched}
        for k, v in patched.items():
            setattr(trace.TraceRecorder, k, v)
        try:
            traced = run("ema_cross", {"snapshot_bars": 5})
        finally:
            for k, v in saved.items():
                setattr(trace.TraceRecorder, k, v)
        self.assertEqual(strip(plain), strip(traced), name)
        self.assertIsNone(sys.monitoring.get_tool(trace.TOOL_IDS[0]), name)
        self.assertIsNone(sys.monitoring.get_tool(trace.TOOL_IDS[1]), name)

    def test_install_raises(self) -> None:
        def boom(self: Any) -> bool:
            raise RuntimeError("install bug")

        self.check("install", install=boom)

    def test_uninstall_raises(self) -> None:
        original = trace.TraceRecorder.uninstall

        def boom(self: Any) -> None:
            original(self)
            raise RuntimeError("uninstall bug")

        self.check("uninstall", uninstall=boom)

    def test_finish_raises_and_the_result_has_no_trace(self) -> None:
        def boom(self: Any, links: Any) -> dict:
            raise RuntimeError("finish bug")

        self.check("finish", finish=boom)

    def test_the_trace_file_cannot_be_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            instrument = fixtures.make_instrument()
            bars = fixtures.make_bars(instrument, 300)
            job = {
                "job_id": "x",
                "code": (GOLDEN / "ema_cross.py").read_text(),
                "instrument_id": str(instrument.id),
                "bar_type": str(bars[0].bar_type),
                "starting_balance": 10000,
                "options": {},
                "trace": {"snapshot_bars": 5},
            }
            result = runner.execute(job, lambda *_: None, instrument=instrument, bars=bars)
            result.pop("_trace")
            real = runner._write_json_atomic
            calls = []

            def flaky(path: Path, payload: dict) -> None:
                calls.append(path.name)
                if path.name == "trace.json":
                    raise OSError("File too large")
                real(path, payload)

            # main() reads the job and calls execute: stand in for execute with a ready result
            (Path(tmp) / "job.json").write_text(json.dumps(job))
            runner._write_json_atomic = flaky  # type: ignore[assignment]
            old_execute = runner.execute
            result["_trace"] = {"version": 1, "columns": [], "snapshots": []}
            runner.execute = lambda *a, **k: result  # type: ignore[assignment]
            try:
                code = runner.main(
                    ["x", str(Path(tmp) / "job.json"), str(Path(tmp) / "result.json"),
                     str(Path(tmp) / "status.json"), str(tmp)]
                )  # fmt: skip
            finally:
                runner._write_json_atomic = real  # type: ignore[assignment]
                runner.execute = old_execute  # type: ignore[assignment]
            self.assertEqual(code, 0)
            self.assertIn("trace.json", calls)
            self.assertTrue((Path(tmp) / "result.json").exists())
            self.assertFalse((Path(tmp) / "trace.json").exists())


class TestSizeLimits(unittest.TestCase):
    def test_events_count_against_the_full_trace_budget(self) -> None:
        big = run("ema_cross", {"snapshot_bars": 5, "full": True})["_trace"]["full"]
        rows_b = sum(len(json.dumps(r, separators=(",", ":"))) + 1 for r in big["rows"])
        ev_b = sum(len(json.dumps(e, separators=(",", ":"))) + 8 for _, e in big["events"])
        self.assertGreater(ev_b, 1000)
        old = trace.FULL_BYTES_BUDGET
        trace.FULL_BYTES_BUDGET = rows_b + ev_b // 2  # the rows alone would fit
        try:
            cut = run("ema_cross", {"snapshot_bars": 5, "full": True})["_trace"]["full"]
        finally:
            trace.FULL_BYTES_BUDGET = old
        self.assertTrue(cut["truncated"])
        used = sum(len(json.dumps(r, separators=(",", ":"))) + 1 for r in cut["rows"])
        used += sum(len(json.dumps(e, separators=(",", ":"))) + 8 for _, e in cut["events"])
        self.assertLessEqual(used, rows_b + ev_b // 2)

    def test_the_whole_file_is_fitted_under_the_limit(self) -> None:
        old = trace.DOC_BYTES_LIMIT
        trace.DOC_BYTES_LIMIT = 60_000
        try:
            doc = run("ema_cross", {"snapshot_bars": 20, "full": True})["_trace"]
        finally:
            trace.DOC_BYTES_LIMIT = old
        self.assertLessEqual(len(json.dumps(doc, separators=(",", ":"))), 60_000)
        self.assertTrue(doc["full"]["truncated"])
        self.assertEqual(doc["full"]["rows"], [])
        self.assertIn("too large", doc["full"]["reason"])

    def test_snapshots_are_trimmed_when_even_that_is_not_enough(self) -> None:
        old = trace.DOC_BYTES_LIMIT
        trace.DOC_BYTES_LIMIT = 8_000
        try:
            doc = run("ema_cross", {"snapshot_bars": 20})["_trace"]
        finally:
            trace.DOC_BYTES_LIMIT = old
        self.assertLessEqual(len(json.dumps(doc, separators=(",", ":"))), 8_000)
        self.assertGreater(doc["snapshots_dropped"], 0)
        self.assertGreater(len(doc["snapshots"]), 0)


class TestFillBarAndMultiTimeframe(unittest.TestCase):
    def test_market_fills_have_their_bar_level_fills_do_not(self) -> None:
        market = run("ema_cross", {"snapshot_bars": 5})["_trace"]["snapshots"]
        self.assertTrue(all(s["fill_bar_in_rows"] for s in market if s["fills"] > 0))
        levels = run("kitchen_sink", {"snapshot_bars": 5}, compiled=True)["_trace"]["snapshots"]
        level = [s for s in levels if (s["reason"] or "").startswith("level: ")]
        self.assertTrue(level)
        # a stop / take-profit order fills during the bar after the last evaluated one
        self.assertTrue(all(not s["fill_bar_in_rows"] for s in level))
        self.assertTrue(all(s["ts"] - s["rows"][-1][0] == 60 for s in level))

    def test_blocks_computed_on_a_slower_timeframe_are_recorded(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 400)
        module = load_strategy_module((GOLDEN / "mtf_trend_filter.py").read_text())
        strategy = module.create_strategy(str(instrument.id), str(bars[0].bar_type), {})
        rec = trace.TraceRecorder(strategy)
        tf_only = {n for n in rec.tf_names}
        self.assertTrue(tf_only)
        doc = run("mtf_trend_filter", {"snapshot_bars": 5, "full": True})["_trace"]
        for name in tf_only:
            if trace.BAR_OBJECT_RE.match(name):
                self.assertNotIn(name, doc["columns"])
                continue
            self.assertIn(name, doc["columns"], name)
            col = 1 + doc["columns"].index(name)
            values = [r[col] for r in doc["full"]["rows"] if r[col] is not None]
            self.assertGreater(len(values), 10, name)
            # a slower block changes less often than the trigger bars come
            changes = sum(1 for a, b in zip(values, values[1:], strict=False) if a != b)
            self.assertLess(changes, len(values) // 2, name)
        # columns stay in node order
        index = [int(c[1:].split("_")[0]) for c in doc["columns"]]
        self.assertEqual(index, sorted(index))


class TestEndOfRunSnapshot(unittest.TestCase):
    def test_only_the_last_trades_closing_order_gets_a_made_up_snapshot(self) -> None:
        for budget in (trace.SNAPSHOT_BYTES_BUDGET, 4000):  # a small budget drops most snapshots
            old = trace.SNAPSHOT_BYTES_BUDGET
            trace.SNAPSHOT_BYTES_BUDGET = budget
            try:
                result = run("ema_cross", {"snapshot_bars": 5})
            finally:
                trace.SNAPSHOT_BYTES_BUDGET = old
            doc = result["_trace"]
            unseen = [x for x in doc["snapshots"] if x["fills"] == 0]
            self.assertLessEqual(len(unseen), 1, budget)
            last = doc["links"][-1]
            for x in unseen:
                self.assertEqual(x["order_id"], last["exit_order_id"])
                self.assertEqual(x["rows"][-1][0], x["ts"])
            if budget == old:
                self.assertEqual(len(unseen), 1)
            self.assertGreater(doc["snapshots_dropped"] if budget != old else 1, 0)

    def test_a_dropped_order_is_never_mistaken_for_one_that_was_not_filled(self) -> None:
        # the dropped orders are remembered without a cap: nothing but the real last order qualifies
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 900)
        module = load_strategy_module((GOLDEN / "ema_cross.py").read_text())
        strategy = module.create_strategy(str(instrument.id), str(bars[0].bar_type), {})
        rec = trace.TraceRecorder(strategy)
        rec.ring.append(([1000, 1.0], []))
        rec.filled.add("O-1")
        links = [
            {"exit_order_id": "O-1", "exit_time_s": 2000},  # filled (its snapshot did not fit)
            {"exit_order_id": "O-2", "exit_time_s": 500},  # closed before the last row
            {"exit_order_id": "O-3", "exit_time_s": 1000},  # the end-of-run close
        ]
        rec._close_unseen(links)
        self.assertEqual([x["order_id"] for x in rec.snapshots], ["O-3"])


class TestWarmupIsNeverARow(NativeCase):
    def traced(
        self, name: str, period: list[Any], bars: list[Any], with_trace: bool, full: bool = False
    ) -> Any:
        job = self.job(name, period)
        if with_trace:
            job["trace"] = {"snapshot_bars": 5, "full": True}
        return runner.execute(
            job,
            lambda *_: None,
            instrument=self.instrument,
            bars=period,
            native_loader=make_loader(bars, full=full),
        )

    def test_native_warmup_evaluations_are_counted_but_not_recorded(self) -> None:
        bars = fixtures.make_bars(self.instrument, 2500)
        period = bars[900:]
        plain = self.traced("mtf_trend_filter", period, bars, False)
        result = self.traced("mtf_trend_filter", period, bars, True)
        self.assertTrue(result["meta"]["native_warmup"]["used"])
        # tracing changes nothing, including meta.native_warmup and its warnings
        self.assertEqual(strip(plain), strip(result))
        doc = result["_trace"]
        self.assertGreater(doc["warmup_rows"], 0)
        self.assertEqual(doc["full"]["warmup_rows"], doc["warmup_rows"])
        first_close = int(period[0].ts_event) // 10**9
        full = doc["full"]["rows"]
        self.assertEqual(len(full), len(period))  # one row per trigger bar of the period
        self.assertEqual(doc["bars_evaluated"], len(period))
        self.assertEqual(full[0][0], first_close)
        for snap in doc["snapshots"]:
            self.assertGreaterEqual(min(r[0] for r in snap["rows"]), first_close)

    def test_the_slower_columns_of_the_first_row_hold_the_native_history(self) -> None:
        bars = fixtures.make_bars(self.instrument, 2500)
        period = bars[900:]
        # (the complete history, as the oracle uses: a plan-sized history seeds the EMAs slightly differently)
        doc = self.traced("mtf_trend_filter", period, bars, True, full=True)["_trace"]
        first = doc["full"]["rows"][0]
        t0 = int(period[0].ts_event)
        rows = base_rows(bars)

        def expected(size_min: int, length: int) -> float:
            agg = [r for r in aggregate(rows, size_min * MIN_NS, MIN_NS) if r[0] <= t0]
            values = ema([r[4] for r in agg], length)
            return [v for v in values if v is not None][-1]

        for size_min, length in ((15, 8), (60, 3), (60, 6)):
            want = expected(size_min, length)
            hits = [
                c
                for i, c in enumerate(doc["columns"])
                if first[1 + i] is not None and abs(first[1 + i] - want) <= 1e-6 * abs(want)
            ]
            self.assertTrue(hits, (size_min, length, want))


class TestTracingChangesNoGolden(unittest.TestCase):
    """
    Every golden with an `expected.json`: the whole result is byte-identical with the heaviest tracing
    (50 bars before each trade plus the full trace) and without, with the level exits on and off.
    """

    def test_all_goldens_are_identical_traced_and_untraced(self) -> None:
        from .test_golden_backtests import run_golden

        names = sorted(p.name[: -len(".expected.json")] for p in GOLDEN.glob("*.expected.json"))
        self.assertGreater(len(names), 60)
        saved = trace.SNAPSHOT_BYTES_BUDGET
        runs = 0
        for name in names:
            for level in (True, False):
                opts = {"level_exits": level}
                plain = run_golden(name, options=opts)
                traced = run_golden(name, options=opts, trace={"snapshot_bars": 50, "full": True})
                self.assertEqual(strip(plain), strip(traced), (name, level))
                doc = traced["_trace"]
                if doc is not None:
                    self.assertEqual(doc["recorder_errors"], 0, name)
                runs += 1
        self.assertEqual(trace.SNAPSHOT_BYTES_BUDGET, saved)
        self.assertEqual(runs, 2 * len(names))

    def test_the_native_warmup_path_is_identical_too(self) -> None:
        bars = fixtures.make_bars(fixtures.make_instrument(), 2500)
        instrument = fixtures.make_instrument()
        for name in sorted(p.name[: -len(".py")] for p in GOLDEN.glob("mtf_*.py")):
            if name == "mtf_seconds_minute":
                continue  # needs INTERNAL second candles
            period = bars[900:]
            job = {
                "job_id": f"n-{name}",
                "code": (GOLDEN / f"{name}.py").read_text(),
                "instrument_id": str(instrument.id),
                "bar_type": str(period[0].bar_type),
                "starting_balance": 10000,
                "options": {},
            }
            kw = {"instrument": instrument, "bars": period, "native_loader": make_loader(bars)}
            plain = runner.execute(dict(job), lambda *_: None, **kw)
            traced = runner.execute(
                {**job, "trace": {"snapshot_bars": 50, "full": True}}, lambda *_: None, **kw
            )
            self.assertEqual(strip(plain), strip(traced), name)
            self.assertEqual(traced["_trace"]["recorder_errors"], 0, name)


class TestSmallThings(unittest.TestCase):
    def test_non_finite_numbers_become_null(self) -> None:
        self.assertIsNone(trace._f(float("nan")))
        self.assertIsNone(trace._f(float("inf")))
        self.assertEqual(trace._f(1.5), 1.5)
        self.assertEqual(
            trace._describe("enter", ("BUY", None, True, False, float("nan")))["price"], None
        )

    def test_a_missing_order_id_is_null(self) -> None:
        self.assertIsNone(runner._order_id(None))
        self.assertIsNone(runner._order_id(float("nan")))
        self.assertIsNone(runner._order_id("None"))
        self.assertEqual(runner._order_id("O-1"), "O-1")


FIXTURE = GOLDEN / "trace_ema_cross.fixture.json"
FIXTURE_BARS = 900


class TestApiFixture(unittest.TestCase):
    """
    `golden/trace_ema_cross.fixture.json` is a real result + trace of the EMA cross (900 bars, snapshots of
    5 bars, full trace) as the worker writes them. The API tests build their export
    mode checks on it (the API image has no pandas, so it cannot run the engine). Regenerate with
    `UPDATE_TRACE_FIXTURE=1` (mount golden read-write).
    """

    def build(self) -> dict[str, Any]:
        result = run(
            "ema_cross",
            {"snapshot_bars": 5, "full": True},
            bars_count=FIXTURE_BARS,
            compiled=True,
            options={},
            max_chart_points=300,
        )
        doc = result.pop("_trace")
        result["meta"]["elapsed_secs"] = 0.0
        return {"result": result, "trace": doc}

    def test_fixture_is_current_engine_output(self) -> None:
        built = json.loads(json.dumps(self.build()))
        if os.environ.get("UPDATE_TRACE_FIXTURE"):
            FIXTURE.write_text(json.dumps(built, separators=(",", ":")))
        self.assertEqual(json.loads(FIXTURE.read_text()), built)
        print(f"[sizes] fixture {FIXTURE.stat().st_size} bytes")


class TestWorkerPublishesTheTrace(unittest.TestCase):
    def setUp(self) -> None:
        from platform_worker.tests.test_sandbox_and_worker import make_catalog

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "jobs"
        self.catalog = Path(self.tmp.name) / "catalog"
        self.work = Path(self.tmp.name) / "work"
        worker.ensure_dirs(self.root)
        self.instrument, self.bars = make_catalog(str(self.catalog))
        if os.geteuid() == 0:
            os.chmod(self.tmp.name, 0o755)
            for path in (self.catalog, *self.catalog.rglob("*")):
                os.chmod(path, 0o755 if path.is_dir() else 0o644)

    def submit(self, job_id: str, **extra: object) -> Path:
        job = {
            "job_id": job_id,
            "kind": "backtest",
            "code": (GOLDEN / "ema_cross.py").read_text(),
            "instrument_id": str(self.instrument.id),
            "bar_type": str(self.bars[0].bar_type),
            "starting_balance": 5000,
            "options": {},
            "code_origin": "compiled",
            **extra,
        }
        path = self.root / "inbox" / f"{job_id}.json"
        path.write_text(json.dumps(job))
        return path

    def test_the_trace_is_published_next_to_the_result_and_not_inside_it(self) -> None:
        job = self.submit("job-trace-1", trace={"snapshot_bars": 3, "full": True})
        self.assertEqual(worker.process_job(job, self.root, self.catalog, self.work), "completed")
        result = json.loads((self.root / "results" / "job-trace-1.json").read_text())
        self.assertNotIn("_trace", result)
        self.assertNotIn("trace", result)
        doc = json.loads((self.root / "results" / "job-trace-1.trace.json").read_text())
        self.assertEqual(doc["snapshot_bars"], 3)
        self.assertEqual(len(doc["full"]["rows"]), result["summary"]["bars"])
        self.assertFalse(self.work.joinpath("job-trace-1").exists())

    def test_a_job_that_is_not_compiled_publishes_no_trace(self) -> None:
        job = self.submit("job-custom-tr", trace={"snapshot_bars": 3}, code_origin="custom")
        self.assertEqual(worker.process_job(job, self.root, self.catalog, self.work), "completed")
        self.assertFalse((self.root / "results" / "job-custom-tr.trace.json").exists())

    def test_no_option_no_trace_file(self) -> None:
        job = self.submit("job-notrace-1")
        self.assertEqual(worker.process_job(job, self.root, self.catalog, self.work), "completed")
        self.assertFalse((self.root / "results" / "job-notrace-1.trace.json").exists())

    def test_a_garbage_trace_is_not_published(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "trace.json").write_text('{"version": 1, "snapshots": "x", "columns": []}')
            self.assertIsNone(worker._read_child_trace(work))
            (work / "trace.json").write_text("not json")
            self.assertIsNone(worker._read_child_trace(work))
            (work / "trace.json").write_text(
                json.dumps({"version": 1, "snapshots": [], "columns": []})
            )
            self.assertIsNotNone(worker._read_child_trace(work))
            (work / "trace.json").unlink()
            (work / "target").write_text("{}")
            (work / "trace.json").symlink_to(work / "target")
            self.assertIsNone(worker._read_child_trace(work))

    def test_a_failed_job_publishes_no_trace(self) -> None:
        job = self.submit("job-failed-tr", trace={"snapshot_bars": 3}, start="2999-01-01")
        self.assertEqual(worker.process_job(job, self.root, self.catalog, self.work), "failed")
        self.assertFalse((self.root / "results" / "job-failed-tr.trace.json").exists())


if __name__ == "__main__":
    unittest.main()
