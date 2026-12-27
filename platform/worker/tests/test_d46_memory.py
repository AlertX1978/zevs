"""
Patch D46: the backtester's memory.

* the rows of a result built from the engine's cache (`report_rows`) equal what the engine's own pandas reports
  gave (the code of Patch D45 is kept here, as `legacy_*`), on real engine runs: long and short, flips, partial
  closes, cancelled orders, many fills a trade, one trade, no trade, a position still open at the end, and
  states that share a timestamp;
* `BarSeries.chart` and `downsample_curve` equal the dict-per-bar versions they replace;
* the limits: the number of trades the result can carry, the memory the result needs against what is left, the
  messages; a run over a limit is a job error before the result is built; a `MemoryError` anywhere in `runner.main`
  is a job error with the same kind of message; the worker ends a job that is about to use up its address space and
  turns an abort or an oversize result into a job error;
* the slow tests (D46_MEMORY_TESTS=1) run the reproduction of the report through `worker.process_job` under the
  worker's real limit.
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from platform_worker import fixtures, memory_guard, memory_probe, report_rows, runner, worker
from platform_worker import results as R
from platform_worker.bar_series import BarSeries
from platform_worker.sandbox import load_strategy_module

from . import test_sandbox_and_worker as base

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
DENSE = memory_probe.DENSE_CODE


# ---- the code of Patch D45 (the pandas reports), kept as the reference ------------------------------
def legacy_rows(frame: Any) -> list[dict[str, Any]]:
    if frame is None or len(frame) == 0:
        return []
    return frame.reset_index().to_dict("records")


def legacy_fills(engine: Any) -> list[dict[str, Any]]:
    return sorted(
        (
            {
                "ts": R.ts_ns(r["ts_event"]),
                "side": str(r["order_side"]),
                "qty": float(r["last_qty"]),
                "px": float(r["last_px"]),
                "fee": R.money_amount(r.get("commission")),
                "order_id": str(r["client_order_id"]),
            }
            for r in legacy_rows(engine.generate_fills_report())
        ),
        key=lambda f: f["ts"],
    )


def legacy_account(
    engine: Any, venue: Any
) -> tuple[list[tuple[int, float]], list[tuple[float, float]]]:
    account = engine.generate_account_report(venue)
    steps: list[tuple[int, float]] = []
    margins: list[tuple[float, float]] = []
    if account is not None and len(account):
        for ts, row in account.iterrows():
            steps.append((R.ts_ns(ts), float(row["total"])))
            margins.append((float(row["locked"]), float(row["free"])))
    return steps, margins


def legacy_trades(engine: Any) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    trades: list[dict[str, Any]] = []
    open_row: dict[str, Any] | None = None
    seen: set[tuple[str, str]] = set()
    for r in legacy_rows(engine.generate_positions_report()):
        closed = r.get("ts_closed") is not None and str(r.get("ts_closed")) not in ("NaT", "None")
        key = (str(r.get("opening_order_id")), str(r.get("closing_order_id")))
        if closed:
            if key in seen:
                continue
            seen.add(key)
            entry_ns = R.ts_ns(r["ts_opened"])
            exit_ns = R.ts_ns(r["ts_closed"])
            trades.append(
                {
                    "id": len(trades) + 1,
                    "side": "LONG" if str(r["entry"]) == "BUY" else "SHORT",
                    "qty": float(r["peak_qty"]),
                    "entry_time": R.iso(entry_ns),
                    "entry_price": float(r["avg_px_open"]),
                    "exit_time": R.iso(exit_ns),
                    "exit_price": float(r["avg_px_close"]),
                    "pnl": R.money_amount(r["realized_pnl"]),
                    "return_pct": R.clean_number(float(r["realized_return"]) * 100.0),
                    "fees": R.money_list_total(r.get("commissions")),
                    "duration_s": int(r["duration_ns"]) / 1e9,
                    "_entry_ns": entry_ns,
                    "_exit_ns": exit_ns,
                    "_open_oid": runner._order_id(r.get("opening_order_id")),
                    "_close_oid": runner._order_id(r.get("closing_order_id")),
                },
            )
        elif str(r.get("side")) not in ("FLAT", "NO_POSITION_SIDE"):
            open_row = {
                "side": str(r["side"]),
                "qty": float(r["quantity"]),
                "ts_opened": R.ts_ns(r["ts_opened"]),
                "avg_px_open": float(r["avg_px_open"]),
            }
    return trades, open_row


def legacy_orders(engine: Any) -> list[dict[str, Any]]:
    orders = [
        {
            "id": str(r["client_order_id"]),
            "time": R.iso(
                R.ts_ns(
                    r["ts_last"]
                    if str(r["status"]) == "FILLED" and r.get("ts_last")
                    else r["ts_init"]
                )
            ),
            "side": str(r["side"]),
            "type": str(r["type"]),
            "qty": float(r["quantity"]),
            "filled_qty": float(r["filled_qty"]),
            "avg_price": R.clean_number(r.get("avg_px")),
            "status": str(r["status"]),
            "reduce_only": bool(r.get("is_reduce_only")),
            "fees": R.money_list_total(r.get("commissions")),
        }
        for r in legacy_rows(engine.generate_orders_report())
    ]
    orders.sort(key=lambda o: o["time"] or "")
    return orders


def run_engine(code: str, bars_n: int = 2500, **options: Any) -> tuple[Any, Any, list[Any]]:
    """
    A strategy module on fixture bars through a real BacktestEngine (not `runner.execute`: the engine is what
    the row builders and the reports are compared on).
    """
    instrument = fixtures.make_instrument()
    bars = fixtures.make_bars(instrument, bars_n)
    job = {"starting_balance": 10000, "options": {}}
    strategy = load_strategy_module(code).create_strategy(
        str(instrument.id),
        str(bars[0].bar_type),
        {"close_positions_on_stop": True, "level_exits": True, **options},
    )
    engine = runner.build_engine(instrument, bars, job)
    engine.add_strategy(strategy)
    engine.run()
    return engine, instrument, bars


def golden(name: str) -> str:
    return (GOLDEN / f"{name}.py").read_text()


SCENARIOS: dict[str, tuple[str, int, dict[str, Any]]] = {
    "long and short (ema cross)": (golden("ema_cross"), 4000, {}),
    "partial closes": (golden("exec_partial"), 2500, {}),
    "reversals (flips)": (golden("exec_reverse"), 2500, {}),
    "resting orders that are replaced and cancelled": (golden("rest_flip"), 2500, {}),
    "post-only orders": (golden("rest_post_only"), 2500, {}),
    "many fills a trade (chunked exits)": (golden("capped_exits"), 2500, {}),
    "no trade at all": (golden("log_only"), 600, {}),
    "one trade, then a position left open": (DENSE.format(period=50), 160, {}),
    "a position that is never closed": (DENSE.format(period=50), 60, {}),
    "exactly one trade": (DENSE.format(period=30), 70, {}),
}


class TestRowsEqualTheEnginesReports(unittest.TestCase):
    def check(self, name: str) -> None:
        code, n, options = SCENARIOS[name]
        engine, instrument, _bars = run_engine(code, n, **options)
        try:
            venue = instrument.id.venue
            self.assertEqual(
                report_rows.fill_rows(engine.cache.orders()), legacy_fills(engine), name
            )
            self.assertEqual(
                report_rows.account_steps(engine.portfolio.account(venue)),
                legacy_account(engine, venue),
                name,
            )
            self.assertEqual(
                report_rows.position_trades(
                    engine.cache.positions(), engine.cache.position_snapshots()
                ),
                legacy_trades(engine),
                name,
            )
            expected = legacy_orders(engine)
            for limit in (0, 5, 5000):
                rows, total = report_rows.order_table(engine.cache.orders(), limit)
                self.assertEqual((rows, total), (expected[:limit], len(expected)), (name, limit))
        finally:
            engine.dispose()

    def test_every_scenario(self) -> None:
        for name in SCENARIOS:
            with self.subTest(scenario=name):
                self.check(name)

    def test_the_scenarios_cover_what_they_claim(self) -> None:
        seen: dict[str, Any] = {}
        for name in ("reversals (flips)", "partial closes", "a position that is never closed"):
            engine, instrument, _ = run_engine(*(SCENARIOS[name][0], SCENARIOS[name][1]))
            trades, open_row = report_rows.position_trades(
                engine.cache.positions(), engine.cache.position_snapshots()
            )
            fills = report_rows.fill_rows(engine.cache.orders())
            seen[name] = (trades, open_row, fills)
            engine.dispose()
        flips, partial, never = (
            seen["reversals (flips)"],
            seen["partial closes"],
            seen["a position that is never closed"],
        )
        self.assertGreater(len(flips[0]), 5)
        self.assertEqual({t["side"] for t in flips[0]}, {"LONG", "SHORT"})
        self.assertGreater(len(partial[2]), len(partial[0]) * 2)  # more fills than two a trade
        self.assertEqual(never[0], [])
        self.assertIsNotNone(never[1])  # a position, no closed trade

    def test_states_that_share_a_timestamp_keep_the_events_order(self) -> None:
        stamp = 1_760_000_000_000_000_000

        def state(total: float, ts: int = stamp) -> Any:
            return SimpleNamespace(
                to_dict=lambda: {
                    "ts_event": ts,
                    "balances": [{"total": str(total), "locked": "0.0", "free": str(total)}],
                }
            )

        account = SimpleNamespace(
            events=[state(10.0), state(12.0), state(11.0), state(9.0, stamp - 5)]
        )
        steps, margins = report_rows.account_steps(account)
        self.assertEqual(steps, [(stamp - 5, 9.0), (stamp, 10.0), (stamp, 12.0), (stamp, 11.0)])
        self.assertEqual(margins, [(0.0, 9.0), (0.0, 10.0), (0.0, 12.0), (0.0, 11.0)])
        self.assertEqual(report_rows.account_steps(None), ([], []))
        self.assertEqual(report_rows.account_steps(SimpleNamespace(events=[])), ([], []))

    def test_the_report_functions_are_not_called(self) -> None:
        """
        The point of the patch: collect_result no longer builds the engine's pandas reports.
        """
        engine, instrument, bars = run_engine(golden("ema_cross"), 1500)
        calls: list[str] = []
        real = {
            name: getattr(engine, name)
            for name in (
                "generate_fills_report",
                "generate_positions_report",
                "generate_orders_report",
                "generate_account_report",
            )
        }
        spy = SimpleNamespace(
            cache=engine.cache,
            portfolio=engine.portfolio,
            get_result=engine.get_result,
            **{name: (lambda *a, _n=name, **k: calls.append(_n)) for name in real},
        )
        job = {"starting_balance": 10000}
        result = runner.collect_result(spy, instrument, bars, job, time.time())
        engine.dispose()
        self.assertEqual(calls, [])
        self.assertGreater(result["summary"]["trades"], 0)


class TestBarSeriesAndCurves(unittest.TestCase):
    def test_the_chart_equals_the_dict_per_bar_version(self) -> None:
        instrument = fixtures.make_instrument()
        for n in (1, 7, 1500, 1501, 4000, 7777):
            bars = fixtures.make_bars(instrument, n, seed=n)
            series = BarSeries.from_bars(bars)
            pp, sp, secs = instrument.price_precision, instrument.size_precision, 60
            old = [
                {
                    "t": int(b.ts_event) // R.NS_PER_SEC - secs,
                    "o": round(float(b.open), pp),
                    "h": round(float(b.high), pp),
                    "l": round(float(b.low), pp),
                    "c": round(float(b.close), pp),
                    "v": round(float(b.volume), sp),
                }
                for b in bars
            ]
            for max_points in (1500, 50, 1, 0):
                with self.subTest(bars=n, max_points=max_points):
                    self.assertEqual(
                        series.chart(secs, pp, sp, max_points),
                        R.downsample_bars(old, max_points),
                    )
            self.assertEqual(len(series), n)
            self.assertEqual(series.ts[-1], int(bars[-1].ts_event))
            self.assertEqual(str(series.bar_type), str(bars[0].bar_type))

    def test_the_curve_equals_the_dict_per_point_version(self) -> None:
        for n in (1, 2, 40, 1500, 1501, 9999):
            curve = [(1_000_000_000 * (i + 1), 100.0 + math.sin(i) * 3) for i in range(n)]
            old = [{"t": ts // R.NS_PER_SEC, "v": v} for ts, v in curve]
            for max_points in (1500, 50, 2, 1, 0):
                with self.subTest(points=n, max_points=max_points):
                    self.assertEqual(
                        R.downsample_curve(curve, max_points), R.downsample_series(old, max_points)
                    )

    def test_an_empty_series(self) -> None:
        self.assertEqual(len(BarSeries.from_bars([])), 0)

    def test_a_bar_costs_48_bytes(self) -> None:
        series = BarSeries.from_bars(fixtures.make_bars(fixtures.make_instrument(), 1000))
        size = sum(
            a.itemsize * len(a)
            for a in (series.ts, series.open, series.high, series.low, series.close, series.volume)
        )
        self.assertEqual(size, 48 * 1000)


class TestTheLimits(unittest.TestCase):
    def test_the_trades_the_result_can_carry(self) -> None:
        memory_guard.report_budget(
            orders=2 * memory_guard.MAX_TRADES, positions=memory_guard.MAX_TRADES, bars=1, limit=0
        )
        with self.assertRaises(memory_guard.MemoryExhausted) as ctx:
            memory_guard.report_budget(
                orders=1, positions=memory_guard.MAX_TRADES + 1, bars=1, limit=0
            )
        self.assertEqual(
            str(ctx.exception),
            "too many trades: this backtest made 100,001, more than the 100,000 this backtester can report. "
            "Shorten the period, use a longer bar interval, or make the strategy trade less often.",
        )

    def test_the_memory_the_result_needs_against_what_is_left(self) -> None:
        limit = 3800
        ceiling = memory_guard.ceiling_mb(limit)
        self.assertEqual(ceiling, 3800 - 380)
        need = lambda orders, bars: int(  # noqa: E731
            (orders * memory_guard.REPORT_KB_PER_ORDER + bars * memory_guard.REPORT_KB_PER_BAR)
            * memory_guard.REPORT_SAFETY
            / 1024
        )
        orders = 200_000
        # exactly what fits passes, one MB less does not
        memory_guard.report_budget(
            orders=orders,
            positions=90_000,
            bars=400_000,
            vm_mb=ceiling - need(orders, 400_000),
            limit=limit,
        )
        with self.assertRaises(memory_guard.MemoryExhausted) as ctx:
            memory_guard.report_budget(
                orders=orders,
                positions=90_000,
                bars=400_000,
                vm_mb=ceiling - need(orders, 400_000) + 1,
                limit=limit,
            )
        message = str(ctx.exception)
        self.assertIn("90,000 trades and 200,000 orders", message)
        self.assertIn(f"needs about {need(orders, 400_000)} MB and only", message)
        self.assertIn("of the 3800 MB this backtester has are left", message)
        self.assertTrue(message.endswith("make the strategy trade less often."))
        # a job past the ceiling has nothing left, never a negative number
        with self.assertRaises(memory_guard.MemoryExhausted) as ctx:
            memory_guard.report_budget(orders=10, positions=5, bars=100, vm_mb=3700, limit=limit)
        self.assertIn("only 0 MB", str(ctx.exception))

    def test_the_block_trace_costs_memory_per_bar(self) -> None:
        kwargs: dict[str, Any] = {"orders": 10, "positions": 5, "bars": 1_500_000, "limit": 3800}
        memory_guard.report_budget(vm_mb=2500, **kwargs)  # about 250 MB: fits
        memory_guard.report_budget(vm_mb=3000, orders=10, positions=5, bars=1000, limit=3800)
        with self.assertRaises(
            memory_guard.MemoryExhausted
        ):  # (3420 - 3000 = 420 left; 1.5M bars traced: 470)
            memory_guard.report_budget(vm_mb=3000, traced=True, **kwargs)
        memory_guard.report_budget(
            vm_mb=3000, traced=False, **kwargs
        )  # (an untraced run needs 258)

    def test_a_small_limit_keeps_a_proportional_margin(self) -> None:
        self.assertEqual(memory_guard.ceiling_mb(600), 540)  # a tenth, not the 380 MB
        self.assertEqual(memory_guard.ceiling_mb(3800), 3420)

    def test_the_out_of_memory_message(self) -> None:
        self.assertEqual(
            memory_guard.out_of_memory_message("running", 3500, 3800),
            "out of memory: this backtest has too many bars, trades or orders for this backtester; it ran "
            "out of memory while running the strategy (3500 of 3800 MB used). Shorten the period, use a "
            "longer bar interval, or make the strategy trade less often.",
        )
        self.assertIn("while loading the bars", memory_guard.out_of_memory_message("loading_data"))
        self.assertIn("while building the result", memory_guard.out_of_memory_message("reporting"))
        self.assertNotIn("MemoryError", memory_guard.out_of_memory_message("running", 1, 2))

    def test_the_address_space_of_a_process(self) -> None:
        mine = memory_guard.vm_size_mb()
        self.assertGreater(mine, 10)
        self.assertAlmostEqual(memory_guard.vm_size_mb(os.getpid()), mine, delta=20)
        self.assertEqual(memory_guard.vm_size_mb(2**30), 0)  # no such process

    def test_the_child_gets_the_allocator_settings(self) -> None:
        env = worker._child_env(Path("/tmp/x"))
        self.assertEqual(env["MIMALLOC_ARENA_RESERVE"], "64MiB")
        self.assertEqual(env["MALLOC_ARENA_MAX"], "1")
        self.assertEqual(env["OPENBLAS_NUM_THREADS"], "1")  # what was there stays

    @unittest.skipUnless(os.path.exists("/proc/self/smaps"), "needs /proc/self/smaps (Linux)")
    def test_the_allocator_settings_take_effect_in_the_engine(self) -> None:
        """
        The limits (the worker's ceiling, the check after the run) count address space, and they assume the
        engine's bundled mimalloc honours MIMALLOC_ARENA_RESERVE: a process with the child's environment
        reserves about 64 MB for its heap after the imports, one without it about 1 GB.
        """
        probe = chr(10).join(
            [
                "import pandas, nautilus_trader.model, nautilus_trader.backtest",
                "vm = mim = 0",
                "for line in open('/proc/self/status'):",
                "    if line.startswith('VmSize:'): vm = int(line.split()[1]) // 1024",
                "name = ''",
                "for line in open('/proc/self/smaps'):",
                "    parts = line.split()",
                "    if '-' in parts[0] and not parts[0].endswith(':'): name = line",
                "    elif parts[0] == 'Size:' and 'mimalloc' in name: mim += int(parts[1]) // 1024",
                "print('SIZES', vm, mim)",
            ]
        )
        self.assertTrue(memory_guard.MEMORY_ENV)
        with tempfile.TemporaryDirectory() as tmp:
            with_env = worker._child_env(Path(tmp))
        without = {k: v for k, v in with_env.items() if k not in memory_guard.MEMORY_ENV}

        def sizes(env: dict[str, str]) -> tuple[int, int]:
            done = subprocess.run(
                [sys.executable, "-c", probe], env=env, capture_output=True, text=True, timeout=120
            )
            line = next(x for x in done.stdout.splitlines() if x.startswith("SIZES "))
            vm, mim = line.split()[1:]
            return int(vm), int(mim)

        vm_on, mim_on = sizes(with_env)
        vm_off, mim_off = sizes(without)
        self.assertLessEqual(mim_on, 128, (vm_on, mim_on))
        self.assertGreaterEqual(mim_off, 512, (vm_off, mim_off))
        self.assertGreaterEqual(vm_off - vm_on, 500, ((vm_on, mim_on), (vm_off, mim_off)))


class TestARunOverTheLimit(unittest.TestCase):
    """
    A real run (the dense strategy, 490 bars: 27 trades and no position left), the limits lowered.
    """

    def job(self) -> dict[str, Any]:
        return {
            "job_id": "d46-limit",
            "code": DENSE.format(period=9),
            "code_origin": "free",
            "instrument_id": "BTCUSDT-LINEAR.BYBIT",
            "bar_type": "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
            "starting_balance": 10000,
            "options": {},
        }

    def execute(self) -> dict[str, Any]:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 490)
        return runner.execute(self.job(), lambda *_: None, instrument=instrument, bars=bars)

    def test_it_completes_within_the_limits(self) -> None:
        self.assertEqual(self.execute()["summary"]["trades"], 27)

    def test_too_many_trades_is_a_job_error_before_the_result_is_built(self) -> None:
        with (
            mock.patch.object(memory_guard, "MAX_TRADES", 26),
            mock.patch.object(report_rows, "fill_rows", side_effect=AssertionError("built")),
            self.assertRaises(runner.JobError) as ctx,
        ):
            self.execute()
        self.assertEqual(
            str(ctx.exception),
            "too many trades: this backtest made 27, more than the 26 this backtester can report. "
            "Shorten the period, use a longer bar interval, or make the strategy trade less often.",
        )

    def test_not_enough_memory_left_is_a_job_error_that_says_how_much(self) -> None:
        with (
            mock.patch.object(memory_guard, "limit_mb", return_value=3800),
            mock.patch.object(memory_guard, "vm_size_mb", return_value=3418),
            mock.patch.object(memory_guard, "REPORT_KB_PER_ORDER", 100.0),  # 54 orders need 6 MB
            self.assertRaises(runner.JobError) as ctx,
        ):
            self.execute()
        self.assertIn("27 trades and 54 orders", str(ctx.exception))
        self.assertIn(
            "needs about 6 MB and only 2 MB of the 3800 MB this backtester has are left",
            str(ctx.exception),
        )


class TestMainMakesJobErrors(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.paths = [
            root / "job.json",
            root / "result.json",
            root / "status.json",
            root / "catalog",
        ]
        self.paths[0].write_text(json.dumps({"job_id": "d46-main"}))

    def main(self) -> tuple[int, dict[str, Any]]:
        code = runner.main(["runner", *map(str, self.paths)])
        return code, json.loads(self.paths[1].read_text())

    def test_a_memory_error_in_the_run_is_a_job_error(self) -> None:
        def boom(job: Any, progress: Any, **_k: Any) -> Any:
            progress("running", 0.25)
            raise MemoryError

        with mock.patch.object(runner, "execute", boom):
            code, doc = self.main()
        self.assertEqual((code, doc["status"], doc["kind"]), (1, "failed", "job"))
        self.assertIn("ran out of memory while running the strategy", doc["error"])
        self.assertNotIn("MemoryError", doc["error"])
        self.assertTrue(doc["error"].endswith("make the strategy trade less often."))

    def test_a_memory_error_while_the_result_is_written_is_a_job_error(self) -> None:
        real = runner._write_json_atomic

        def write(path: Path, payload: dict[str, Any]) -> None:
            if payload.get("status") == "completed":
                raise MemoryError
            real(path, payload)

        with (
            mock.patch.object(
                runner, "execute", lambda *_a, **_k: {"status": "completed", "summary": {}}
            ),
            mock.patch.object(runner, "_write_json_atomic", write),
        ):
            code, doc = self.main()
        self.assertEqual((code, doc["kind"]), (1, "job"))
        self.assertIn("while building the result", doc["error"])

    def test_a_memory_error_while_the_trace_is_written_only_drops_the_trace(self) -> None:
        real = runner._write_json_atomic

        def write(path: Path, payload: dict[str, Any]) -> None:
            if path.name == "trace.json":
                raise MemoryError
            real(path, payload)

        done = {"status": "completed", "summary": {}, "_trace": {"version": 1}}
        with (
            mock.patch.object(runner, "execute", lambda *_a, **_k: done),
            mock.patch.object(runner, "_write_json_atomic", write),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code, doc = self.main()
        self.assertEqual((code, doc), (0, {"status": "completed", "summary": {}}))
        self.assertFalse(self.paths[1].with_name("trace.json").exists())

    def test_another_error_stays_a_runtime_error(self) -> None:
        with (
            mock.patch.object(runner, "execute", side_effect=ZeroDivisionError("x")),
            contextlib.redirect_stderr(io.StringIO()),  # (main prints the traceback)
        ):
            code, doc = self.main()
        self.assertEqual((code, doc["kind"], doc["error"]), (1, "runtime", "ZeroDivisionError: x"))


class TestTheWorkerAndTheMemory(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root, self.work, self.catalog = base / "jobs", base / "work", base / "catalog"
        worker.ensure_dirs(self.root)
        self.catalog.mkdir()
        if os.geteuid() == 0:
            os.chmod(base, 0o755)
            os.chmod(self.catalog, 0o755)
        for name, value in (("RUNNER_MODULE", "platform_worker.tests.evil_runner"),):
            old = getattr(worker, name)
            setattr(worker, name, value)
            self.addCleanup(setattr, worker, name, old)

    def run_evil(self, job_id: str, **extra: Any) -> tuple[str, dict[str, Any]]:
        job = {"job_id": job_id, "kind": "backtest", "code": "x", **extra}
        path = self.root / "inbox" / f"{job_id}.json"
        path.write_text(json.dumps(job))
        state = worker.process_job(path, self.root, self.catalog, self.work)
        return state, json.loads((self.root / "results" / f"{job_id}.json").read_text())

    def test_a_job_that_is_about_to_use_up_its_address_space_is_ended_with_a_job_error(
        self,
    ) -> None:
        old = worker.MEMORY_LIMIT_MB
        worker.MEMORY_LIMIT_MB = 600  # the ceiling is 540 MB
        self.addCleanup(setattr, worker, "MEMORY_LIMIT_MB", old)
        started = time.time()
        state, result = self.run_evil("job-eat-memory-1", evil="eat_memory", eat_mb=560)
        self.assertLess(time.time() - started, 30)  # not the 60 s the child sleeps
        self.assertEqual(state, "failed")
        self.assertEqual((result["status"], result["kind"]), ("failed", "job"))
        self.assertRegex(
            result["error"],
            r"^out of memory: this backtest has too many bars, trades or orders for this backtester; it "
            r"ran out of memory while running the strategy \(\d+ of 600 MB used\)\. Shorten the period, ",
        )

    def test_a_job_below_the_ceiling_is_left_alone(self) -> None:
        old = worker.MEMORY_LIMIT_MB
        worker.MEMORY_LIMIT_MB = 600
        self.addCleanup(setattr, worker, "MEMORY_LIMIT_MB", old)
        state, result = self.run_evil("job-small-mem-001")
        self.assertEqual((state, result["status"]), ("completed", "completed"))

    def test_an_abort_in_the_engine_is_a_job_error_with_the_phase(self) -> None:
        state, result = self.run_evil("job-abort-0001", evil="alloc_abort")
        self.assertEqual(state, "failed")
        self.assertEqual(result["kind"], "job")
        self.assertIn("ran out of memory while building the result", result["error"])
        self.assertIn("memory allocation of 134217728 bytes failed", result["log_tail"])

    def test_an_exit_without_a_result_keeps_the_plain_message(self) -> None:
        state, result = self.run_evil("job-no-result-1", evil="exit_without_result")
        self.assertEqual(state, "failed")
        self.assertEqual(
            result["error"], "backtest process exited with code 3 without a valid result"
        )
        self.assertNotIn("kind", result)

    def test_a_result_too_large_to_publish_says_so(self) -> None:
        old = worker.MAX_RESULT_BYTES
        worker.MAX_RESULT_BYTES = 1024 * 1024
        self.addCleanup(setattr, worker, "MAX_RESULT_BYTES", old)
        state, result = self.run_evil("job-big-result-1", evil="oversize_result")
        self.assertEqual((state, result["kind"]), ("failed", "job"))
        self.assertIn(
            "the result of this backtest is 4 MB, more than the 1 MB this backtester publishes",
            result["error"],
        )
        self.assertIn("too many trades", result["error"])

    def test_the_no_result_document_for_each_exit(self) -> None:
        work = Path(self.tmp.name) / "w"
        work.mkdir()
        (work / "status.json").write_text(json.dumps({"phase": "loading_data"}))
        (work / "child.log").write_text("thread panicked\nmemory allocation of 5 bytes failed\n")
        doc = worker._no_result_document(work, -6)
        self.assertEqual(doc["kind"], "job")
        self.assertIn("while loading the bars", doc["error"])
        (work / "child.log").write_text("Traceback ...\nMemoryError\n")
        self.assertEqual(worker._no_result_document(work, 1)["kind"], "job")
        (work / "child.log").write_text("something else\n")
        self.assertEqual(
            worker._no_result_document(work, -9)["error"],
            "backtest process exited with code -9 without a valid result (killed: out of memory or a resource limit)",
        )
        (work / "child.log").write_text("memory allocation of 5 bytes failed\n")
        self.assertNotIn(
            "kind", worker._no_result_document(work, 0)
        )  # a clean exit is not an abort


@unittest.skipUnless(os.geteuid() == 0, "needs root + SETUID/SETGID/CHOWN/KILL capabilities")
class TestTheWatchWorksWithPrivilegeSeparation(unittest.TestCase):
    """
    The worker looks at the address space of a child that runs as another user (uid 10002) with no capability:
    the same set-up as `test_sandbox_and_worker.TestPrivilegeSeparation` (the production container).
    """

    setUp = base.TestPrivilegeSeparation.setUp
    run_with = base.TestPrivilegeSeparation.run_with

    def test_a_job_of_another_user_is_ended_too(self) -> None:
        old = worker.MEMORY_LIMIT_MB
        worker.MEMORY_LIMIT_MB = 600
        self.addCleanup(setattr, worker, "MEMORY_LIMIT_MB", old)
        started = time.time()
        state, result = self.run_with(
            "platform_worker.tests.evil_runner", "job-priv-mem-01", evil="eat_memory", eat_mb=560
        )
        self.assertLess(time.time() - started, 30)
        self.assertEqual((state, result["kind"]), ("failed", "job"))
        self.assertIn("out of memory: this backtest has too many bars", result["error"])
        self.assertRegex(result["error"], r"\(\d+ of 600 MB used\)")


@unittest.skipUnless(os.environ.get("D46_MEMORY_TESTS") == "1", "slow: set D46_MEMORY_TESTS=1")
class TestTheReproduction(unittest.TestCase):
    """
    The report of the D45b review, through `worker.process_job` under the worker's real limit (3800 MB) in a
    child of its own, up to 3 minutes each. Run it in the backtester service's container limits: the engine
    sizes its thread pools from the CPUs it is given, and every thread costs address space (24 CPUs visible
    instead of the service's 2 added 600 MB to the 1.5M-bar run): `docker run --rm --network none --cpus 2
    --memory 4g --memory-swap 4g --pids-limit 256 -e D46_MEMORY_TESTS=1 ... backtester python -m unittest
    platform_worker.tests.test_d46_memory.TestTheReproduction`.
    """

    def probe(self, *args: str) -> dict[str, Any]:
        done = subprocess.run(
            [sys.executable, "-m", "platform_worker.memory_probe", *args],
            capture_output=True,
            text=True,
            timeout=900,
            # the probe's catalog is private to the process that writes it: no user switch (the worker's own
            # child, its limits and its checks are the same)
            env={
                k: v for k, v in os.environ.items() if k not in ("WORKER_UID", "JOB_UID", "JOB_GID")
            },
        )
        line = next(x for x in done.stdout.splitlines() if x.startswith("PROBE "))
        return json.loads(line[len("PROBE ") :])  # type: ignore[no-any-return]

    def test_a_trade_dense_run_over_390k_bars_completes_with_room_to_spare(self) -> None:
        doc = self.probe("--bars", "390000", "--period", "9")
        self.assertEqual(
            (doc["status"], doc.get("trades"), doc.get("bars")),
            ("completed", 21666, 390000),
            doc.get("error"),
        )
        self.assertLess(doc["peak_virtual_mb"], 3800 - 1000)

    def test_a_trade_dense_run_with_the_trace_on_and_one_other_coin(self) -> None:
        doc = self.probe(
            "--bars",
            "796000",
            "--period",
            "9",
            "--strategy",
            "golden:feeds_acceptance",
            "--trace",
            "full",
        )
        self.assertEqual(doc["status"], "completed")
        self.assertGreater(doc["trades"], 20_000)
        self.assertLess(doc["peak_virtual_mb"], 3800 - 400)

    def test_an_over_trading_run_ends_as_a_job_error_never_an_abort(self) -> None:
        doc = self.probe("--bars", "400000", "--period", "1")  # 200,000 trades
        self.assertEqual((doc["status"], doc["kind"]), ("failed", "job"))
        self.assertIn("this backtest", doc["error"])
        self.assertNotIn("MemoryError", doc["error"])
        self.assertLess(doc["peak_virtual_mb"], 3800)

    def test_the_cap_on_bars_completes_for_an_ordinary_strategy(self) -> None:
        doc = self.probe(
            "--bars",
            str(runner.MAX_BARS),
            "--period",
            "360",
            "--strategy",
            "golden:pack_all",
            "--trace",
            "full",
        )
        self.assertEqual(
            (doc["status"], doc.get("bars")), ("completed", runner.MAX_BARS), doc.get("error")
        )
        self.assertLess(doc["peak_virtual_mb"], 3800 - 700)


if __name__ == "__main__":
    unittest.main()
