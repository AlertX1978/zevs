"""
Patch D48: the open reviewer notes of Patch D46.

* the trades of one run come in the same order in every process, also when several of them open and close at the
  same instant (the engine's snapshots come in another order in each process and a position id is a new random
  value in each);
* a child that dies on ONE allocation that does not fit ends as a job error that names the phase, never as
  "exited with code -6 without a valid result";
* a trace that cannot be written (and a report of that failure that cannot be written either) costs only the trace;
* `engine.get_result()` is asked once.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import random
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from platform_worker import fixtures, memory_guard, report_rows, runner, worker

from . import test_d46_memory as d46

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))

# several open + close cycles inside one bar: trades that share their open AND their close time
TIES_OVERLAY = """

_Compiled = GraphStrategy
CYCLES = 4


class GraphStrategy(_Compiled):
    def on_start(self):
        super().on_start()
        self._dn = 0

    def on_bar(self, bar):
        super().on_bar(bar)
        self._dn += 1
        if self._dn % 3:
            return
        instrument = self.cache.instrument(self._instrument_id)
        for c in range(CYCLES):
            side = OrderSide.BUY if (self._dn + c) % 2 == 0 else OrderSide.SELL
            self.submit_order(
                self.order_factory.market(self._instrument_id, side, instrument.make_qty(0.001 * (c + 1)))
            )
            self.close_all_positions(self._instrument_id)
"""

# flips: one order closes the position and opens the other side, so a trade is closed by the order that opens the
# next one, all at one instant (the counter of the order ids crosses 9 to 10, 99 to 100 inside such a chain)
FLIPS_OVERLAY = TIES_OVERLAY.replace(
    """        for c in range(CYCLES):
            side = OrderSide.BUY if (self._dn + c) % 2 == 0 else OrderSide.SELL
            self.submit_order(
                self.order_factory.market(self._instrument_id, side, instrument.make_qty(0.001 * (c + 1)))
            )
            self.close_all_positions(self._instrument_id)""",
    """        self.close_all_positions(self._instrument_id)
        for c in range(CYCLES):
            side = OrderSide.BUY if (self._dn + c) % 2 == 0 else OrderSide.SELL
            qty = 0.001 if c == 0 else 0.002
            self.submit_order(self.order_factory.market(self._instrument_id, side, instrument.make_qty(qty)))""",
)

# the same job in a fresh process: prints the result (and the trace) as sorted JSON
RUN_TIES = """
import json, sys
from platform_worker import runner
from platform_worker.tests import test_d48_notes as t

job, inst, bars = t.ties_job()
res = runner.execute(job, lambda *_: None, instrument=inst, bars=bars)
res["meta"].pop("elapsed_secs", None)
sys.stdout.write(json.dumps(res, sort_keys=True))
"""


def oid(n: int) -> str:
    """
    A client order id as the engine makes them: clock, trader, strategy, then a counter that only grows.
    """
    return f"O-20240101-000000-001-000-{n}"


def seq_of(order_id: str) -> int:
    return int(order_id.rsplit("-", 1)[1])


def ties_job(overlay: str = TIES_OVERLAY) -> tuple[dict[str, Any], Any, Any]:
    inst = fixtures.make_instrument()
    bars = fixtures.make_bars(inst, 900)
    job = {
        "job_id": "d48-ties",
        "code": (GOLDEN / "ema_cross.py").read_text() + overlay,
        "code_origin": "compiled",
        "instrument_id": str(inst.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": 1000000,
        "options": {"level_exits": True},
        "trace": {"snapshot_bars": 5, "full": True, "cap_rows": 200000},
    }
    return job, inst, bars


def fake_position(
    position_id: str,
    opened: int,
    closed: int | None,
    open_oid: str,
    close_oid: str | None,
    qty: float,
) -> Any:
    """
    The `to_dict()` of a position (or snapshot) with the fields `position_trades` reads.
    """
    row = {
        "position_id": position_id,
        "ts_opened": opened,
        "ts_closed": closed,
        "opening_order_id": open_oid,
        "closing_order_id": close_oid,
        "entry": "BUY",
        "side": "FLAT" if closed else "LONG",
        "quantity": qty,
        "peak_qty": qty,
        "avg_px_open": 100.0,
        "avg_px_close": 101.0,
        "realized_pnl": f"{qty} USDT",
        "realized_return": 0.01,
        "commissions": [f"{qty / 10} USDT"],
        "duration_ns": (closed - opened) if closed else 0,
    }
    return SimpleNamespace(to_dict=lambda: dict(row))


class TestTradesComeInOneOrderInEveryProcess(unittest.TestCase):
    def test_trades_that_open_and_close_together_are_ordered_by_their_order_ids(self) -> None:
        # five trades at the same instants, and two others before and after them
        base = [
            ("a", 10, 20, oid(1), oid(2), 1.0),
            ("b", 30, 40, oid(3), oid(4), 2.0),
            ("c", 30, 40, oid(5), oid(6), 3.0),
            ("d", 30, 40, oid(7), oid(8), 4.0),
            ("e", 30, 40, oid(9), oid(10), 5.0),
            ("f", 30, 40, oid(91), oid(92), 6.0),
            ("g", 50, 60, oid(93), oid(94), 7.0),
        ]
        seen = set()
        rng = random.Random(7)
        for _ in range(12):
            rows = list(base)
            rng.shuffle(rows)
            # the position id is new in every process: a random value each time
            fresh = [
                fake_position(f"P-{rng.random()}", o, c, oo, co, q) for _p, o, c, oo, co, q in rows
            ]
            trades, open_row = report_rows.position_trades(fresh[:3], fresh[3:])
            self.assertIsNone(open_row)
            seen.add(json.dumps(trades, sort_keys=True))
        self.assertEqual(len(seen), 1)
        trades = json.loads(seen.pop())
        self.assertEqual([t["qty"] for t in trades], [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0])

    def test_a_flip_chain_at_one_instant_is_listed_in_the_order_the_orders_were_made(self) -> None:
        # the counters cross 9 to 10: as strings "-10" would come before "-9"
        chain = [
            ("p1", 30, 40, oid(9), oid(10), 1.0),  # trade A: opened by 9, closed by 10
            ("p2", 30, 40, oid(10), oid(12), 2.0),  # trade B: opened by 10 (the flip), closed by 12
            ("p3", 30, 40, oid(11), oid(13), 3.0),
            ("p4", 30, 40, oid(12), oid(14), 4.0),
        ]
        rng = random.Random(3)
        for _ in range(12):
            rows = list(chain)
            rng.shuffle(rows)
            fresh = [
                fake_position(f"P-{rng.random()}", o, c, a, b, q) for _p, o, c, a, b, q in rows
            ]
            trades, _open = report_rows.position_trades(fresh, [])
            self.assertEqual([t["qty"] for t in trades], [1.0, 2.0, 3.0, 4.0])

    def test_an_order_id_without_a_trailing_number_sorts_first_then_the_string_decides(
        self,
    ) -> None:
        # the counter of such an id is -1 (before order 0); between two of them (same closing counter) the id
        # strings decide
        rows = [
            ("p1", 30, 40, oid(5), oid(6), 4.0),
            ("p2", 30, 40, oid(0), oid(1), 3.0),
            ("p3", 30, 40, "O-custom-b", oid(2), 2.0),
            ("p4", 30, 40, "O-custom-a", oid(2), 1.0),
        ]
        rng = random.Random(5)
        for _ in range(12):
            shuffled = list(rows)
            rng.shuffle(shuffled)
            fresh = [
                fake_position(f"P-{rng.random()}", o, c, a, b, q) for _p, o, c, a, b, q in shuffled
            ]
            trades, _open = report_rows.position_trades(fresh, [])
            self.assertEqual([t["qty"] for t in trades], [1.0, 2.0, 3.0, 4.0])

    def test_in_every_tie_run_of_a_real_flip_job_the_opening_counters_increase(self) -> None:
        job, inst, bars = ties_job(FLIPS_OVERLAY)
        result = runner.execute(job, lambda *_: None, instrument=inst, bars=bars)
        links = {x["trade_id"]: x for x in result["_trace"]["links"]}
        trades = result["trades"]
        runs = 0
        crossed = False
        start = 0
        while start < len(trades):
            end = start + 1
            key = (trades[start]["entry_time"], trades[start]["exit_time"])
            while (
                end < len(trades) and (trades[end]["entry_time"], trades[end]["exit_time"]) == key
            ):
                end += 1
            seqs = [seq_of(links[t["id"]]["entry_order_id"]) for t in trades[start:end]]
            if len(seqs) > 1:
                runs += 1
                self.assertEqual(seqs, sorted(seqs), f"tie run at {key}")
                crossed = crossed or len(str(min(seqs))) != len(str(max(seqs)))
            start = end
        self.assertGreater(runs, 100)
        self.assertTrue(crossed, "a run must cross a power of ten (9 to 10, 99 to 100)")
        # and the counters reach well past 9 in the job
        self.assertGreater(max(seq_of(x["entry_order_id"]) for x in links.values()), 99)

    def test_trades_that_do_not_tie_keep_the_reports_order(self) -> None:
        # opened / closed decide first, whatever the order ids say
        rows = [
            fake_position("p1", 30, 40, "O-1", "O-2", 3.0),
            fake_position("p2", 10, 90, "O-9", "O-8", 1.0),
            fake_position("p3", 10, 20, "O-5", "O-6", 2.0),
        ]
        trades, _ = report_rows.position_trades(rows, [])
        self.assertEqual([t["qty"] for t in trades], [2.0, 1.0, 3.0])

    def test_a_job_with_many_ties_is_the_same_in_every_process(self) -> None:
        docs = []
        env = {**os.environ, "OPENBLAS_NUM_THREADS": "1"}
        for _ in range(3):
            done = subprocess.run(
                [sys.executable, "-c", RUN_TIES],
                capture_output=True,
                text=True,
                env=env,
                timeout=300,
            )
            self.assertEqual(done.returncode, 0, done.stderr[-800:])
            docs.append(done.stdout)
        first = json.loads(docs[0])
        keys = [(t["entry_time"], t["exit_time"]) for t in first["trades"]]
        self.assertGreater(len(keys) - len(set(keys)), 100, "the job must have many tied trades")
        self.assertIsNotNone(first["_trace"])
        self.assertTrue(first["_trace"]["links"])
        # the result, its markers and the trace links: the same bytes in every process, no normalising
        self.assertEqual(docs[0], docs[1])
        self.assertEqual(docs[0], docs[2])


class TestOneAllocationThatDoesNotFit(unittest.TestCase):
    setUp = d46.TestTheWorkerAndTheMemory.setUp
    run_evil = d46.TestTheWorkerAndTheMemory.run_evil

    def check(self, result: dict[str, Any]) -> None:
        self.assertEqual((result["status"], result["kind"]), ("failed", "job"))
        self.assertTrue(
            result["error"].startswith(
                "out of memory: this backtest has too many bars, trades or orders for this backtester; "
                "it ran out of memory while "
            ),
            result["error"],
        )
        self.assertNotIn("exited with code", result["error"])
        self.assertNotIn("without a valid result", result["error"])

    def test_one_allocation_that_fails_in_the_child_names_the_phase(self) -> None:
        # a real allocation of 400 MB with 200 MB of room: far below the worker's ceiling, so only the
        # allocation itself ends the child
        state, result = self.run_evil("job-one-big-0001", evil="one_big_allocation", alloc_mb=400)
        self.assertEqual(state, "failed")
        self.check(result)
        self.assertIn("while running the strategy", result["error"])
        self.assertIn("MemoryError", result["log_tail"])

    @unittest.skipUnless(
        os.path.exists("/proc/self/status"), "needs /proc to read the address space of the child"
    )
    def test_the_real_engine_aborts_on_one_allocation_and_the_worker_names_the_phase(self) -> None:
        # The traded coin's bars are made first; then the address space is limited to 40 MB above what the child
        # uses, and the engine is asked to take 1.5M bars: ONE vector that cannot grow. The allocator of the engine
        # (with the worker's settings) aborts the process: exit -6, "memory allocation of N bytes failed".
        child = """
import resource
from platform_worker import fixtures, runner

inst = fixtures.make_instrument()
bars = fixtures.make_bars(inst, 1500000)
size_kb = next(int(x.split()[1]) for x in open("/proc/self/status") if x.startswith("VmSize:"))
cap = size_kb * 1024 + 40 * 1024 * 1024
resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
runner.build_engine(inst, bars, {"starting_balance": 10000, "options": {}})
"""
        work = Path(self.tmp.name) / "abort"
        work.mkdir()
        (work / "status.json").write_text(json.dumps({"phase": "running", "progress": 0.25}))
        env = {**os.environ, **memory_guard.child_environment(), "OPENBLAS_NUM_THREADS": "1"}
        with (work / "child.log").open("w") as log:
            done = subprocess.run(
                [sys.executable, "-c", child], stdout=log, stderr=log, env=env, timeout=300
            )
        log_text = (work / "child.log").read_text()
        self.assertEqual(done.returncode, -6, log_text[-800:])
        self.assertIn("memory allocation of", log_text)
        result = worker._no_result_document(work, done.returncode)
        self.check(result)
        self.assertIn("while running the strategy", result["error"])


class TestAFailedTraceWriteOnlyDropsTheTrace(unittest.TestCase):
    setUp = d46.TestMainMakesJobErrors.setUp
    main = d46.TestMainMakesJobErrors.main

    def run_main(self, *patches: Any) -> tuple[int, dict[str, Any]]:
        real = runner._write_json_atomic

        def write(path: Path, payload: dict[str, Any]) -> None:
            if path.name == "trace.json":
                # what the real writer leaves behind when it dies half way
                path.with_name("trace.json.tmp").write_text("{")
                raise MemoryError
            real(path, payload)

        done = {"status": "completed", "summary": {}, "_trace": {"version": 1}}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(runner, "execute", lambda *_a, **_k: done))
            stack.enter_context(mock.patch.object(runner, "_write_json_atomic", write))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            for patch in patches:
                stack.enter_context(patch)
            return self.main()

    def assert_only_the_trace_is_gone(self, code: int, doc: dict[str, Any]) -> None:
        self.assertEqual((code, doc), (0, {"status": "completed", "summary": {}}))
        self.assertFalse(self.paths[1].with_name("trace.json").exists())
        self.assertFalse(self.paths[1].with_name("trace.json.tmp").exists())

    def test_the_trace_write_runs_out_of_memory(self) -> None:
        self.assert_only_the_trace_is_gone(*self.run_main())

    def test_the_report_of_that_failure_runs_out_of_memory_too(self) -> None:
        with mock.patch.object(runner.traceback, "print_exc", side_effect=MemoryError):
            self.assert_only_the_trace_is_gone(*self.run_main())

    def test_the_log_line_runs_out_of_memory_too(self) -> None:
        with mock.patch.object(runner, "print", side_effect=MemoryError, create=True):
            self.assert_only_the_trace_is_gone(*self.run_main())

    def test_the_report_and_the_clean_up_fail_too(self) -> None:
        with (
            mock.patch.object(runner.traceback, "print_exc", side_effect=MemoryError),
            mock.patch.object(Path, "unlink", side_effect=MemoryError),
        ):
            code, doc = self.run_main()
        self.assertEqual((code, doc), (0, {"status": "completed", "summary": {}}))

    def test_building_a_path_runs_out_of_memory_while_the_failure_is_handled(self) -> None:
        # the first path made after the trace write has failed raises MemoryError (once: the result needs paths too)
        real_with_name = Path.with_name
        state = {"armed": False, "raised": 0}
        real_write = runner._write_json_atomic

        def write(path: Path, payload: dict[str, Any]) -> None:
            if path.name == "trace.json":
                state["armed"] = True
                raise MemoryError
            real_write(path, payload)

        def with_name(self: Path, name: str) -> Path:
            if state["armed"] and not state["raised"]:
                state["raised"] += 1
                raise MemoryError
            return real_with_name(self, name)

        done = {"status": "completed", "summary": {}, "_trace": {"version": 1}}
        with (
            mock.patch.object(runner, "execute", lambda *_a, **_k: done),
            mock.patch.object(runner, "_write_json_atomic", write),
            mock.patch.object(Path, "with_name", with_name),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code, doc = self.main()
        self.assertEqual(state["raised"], 1)
        self.assertEqual((code, doc), (0, {"status": "completed", "summary": {}}))
        self.assertFalse(self.paths[1].with_name("trace.json").exists())

    def test_another_error_while_the_trace_is_written_is_passed_over_as_before(self) -> None:
        real = runner._write_json_atomic

        def write(path: Path, payload: dict[str, Any]) -> None:
            if path.name == "trace.json":
                raise OSError("disk full")
            real(path, payload)

        done = {"status": "completed", "summary": {}, "_trace": {"version": 1}}
        with (
            mock.patch.object(runner, "execute", lambda *_a, **_k: done),
            mock.patch.object(runner, "_write_json_atomic", write),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code, doc = self.main()
        self.assertEqual((code, doc), (0, {"status": "completed", "summary": {}}))


class TestTheEngineResultIsAskedOnce(unittest.TestCase):
    class Counting:
        """
        The engine with a count of `get_result()` calls (everything else is the real engine's).
        """

        def __init__(self, engine: Any) -> None:
            self.__dict__["_engine"] = engine
            self.__dict__["calls"] = 0

        def get_result(self) -> Any:
            self.__dict__["calls"] += 1
            return self._engine.get_result()

        def __getattr__(self, name: str) -> Any:
            return getattr(self._engine, name)

    def execute(self, built: list[Any]) -> dict[str, Any]:
        real = runner.build_engine

        def build(*args: Any, **kwargs: Any) -> Any:
            engine = self.Counting(real(*args, **kwargs))
            built.append(engine)
            return engine

        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 1500)
        job = {
            "job_id": "d48-once",
            "code": (GOLDEN / "ema_cross.py").read_text(),
            "code_origin": "compiled",
            "instrument_id": str(instrument.id),
            "bar_type": str(bars[0].bar_type),
            "starting_balance": 10000,
            "options": {"level_exits": True},
        }
        with mock.patch.object(runner, "build_engine", build):
            result = runner.execute(job, lambda *_: None, instrument=instrument, bars=bars)
        result["meta"].pop("elapsed_secs", None)
        return result

    def test_a_run_asks_for_the_result_once_and_the_document_is_the_same(self) -> None:
        built: list[Any] = []
        counted = self.execute(built)
        self.assertGreater(counted["summary"]["trades"], 0)
        self.assertEqual(built[0].calls, 1)
        self.assertEqual(counted["nautilus"]["total_orders"], counted["summary"]["orders"])
        # asked twice (collect_result on its own, as the older tests call it): the same document
        engine, instrument, bars = d46.run_engine((GOLDEN / "ema_cross.py").read_text(), 1500)
        job = {"starting_balance": 10000}
        alone = runner.collect_result(engine, instrument, bars, job, 0.0)
        shared = runner.collect_result(
            engine, instrument, bars, job, 0.0, engine_result=engine.get_result()
        )
        for doc in (alone, shared):
            doc["meta"].pop("elapsed_secs", None)
        self.assertEqual(json.dumps(alone, sort_keys=True), json.dumps(shared, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
