"""
Patch D45b: the backtest sandbox with supplementary coins (Market bars blocks): `runner.execute` on a job of a
strategy that reads other coins, with the data in a real Parquet catalog.

* loading: the other coins' data-only instruments, the history handed over through `feeds_set` (built from
  `feeds_plan(first bar's open)`), the in-range bars through `add_data`; one, two feeds (the three-feed job is
  in the API suite, which has the compiler); the first evaluations equal an uninterrupted run, at several
  start offsets (values of the windowed blocks);
* `end` past the last bar: the last main bar is evaluated although the feed bar of its instant is missing;
* both `add_data` orders give the same result document; the same job twice gives the same result;
* the job errors (missing instrument, a series with no bar in the range, too little or bad history, a refused
  start, a job that disagrees with the module) name the coin and are never an empty or cold result;
* the caps; the result document (`meta.feeds`, the gap warning); the block trace.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from platform_worker import feed_history, fixtures, kronos_table, memory_guard, runner
from platform_worker.sandbox import load_strategy_module

from .test_d45_market_bars import (
    HOUR,
    MIN,
    START,
    close_to,
    code_of,
    expected_probe,
    make_inst,
    node_indices,
    probe_ports,
    series,
)
from .test_golden_backtests import GOLDEN

SOL_ID = "SOLUSDT-LINEAR.BYBIT"
SOL_TYPE = f"{SOL_ID}-1-MINUTE-LAST-EXTERNAL"
N = 400  # SOL minutes of a job
BTC_BACK = 300  # minutes of BTC / ETH data before the first SOL bar


def write_catalog(path: str, *, instruments: list[Any], bars: list[list[Any]]) -> None:
    from nautilus_trader.persistence import ParquetDataCatalog

    Path(path).mkdir(parents=True, exist_ok=True)
    catalog = ParquetDataCatalog(path)
    catalog.write_instruments(instruments)
    for chunk in bars:
        if chunk:
            catalog.write_bars(chunk)


class Market:
    """
    SOL (traded), BTC 1-minute and ETH 5-minute (the `feeds_probe` golden's coins) on one time axis.
    """

    def __init__(self, n: int = N, back: int = BTC_BACK, start: int = START) -> None:
        self.sol = make_inst("SOLUSDT", "0.01")
        self.btc = make_inst("BTCUSDT")
        self.eth = make_inst("ETHUSDT")
        self.start = start
        self.n = n
        self.main = series(self.sol, n, "1-MINUTE", 3, start)
        self.btc_bars = series(self.btc, n + back, "1-MINUTE", 5, start - back * MIN)
        self.eth_bars = series(self.eth, (n + back) // 5, "5-MINUTE", 9, start - back * MIN)

    def catalog(self, path: str, **over: Any) -> None:
        write_catalog(
            path,
            instruments=over.get("instruments", [self.sol, self.btc, self.eth]),
            bars=[
                over.get("main", self.main),
                over.get("btc", self.btc_bars),
                over.get("eth", self.eth_bars),
            ],
        )


def job_for(
    golden: str = "feeds_probe", *, start: int | None = None, end: str | None = None, **extra: Any
) -> dict[str, Any]:
    first = START if start is None else start
    code = code_of(golden)
    # the job names the strategy's other coins like the API does (from the compile; here from the module)
    listed = [
        {"index": f[0], "instrument_id": f[1], "bar_type": f[2]}
        for f in load_strategy_module(code).FEEDS
    ]
    return {
        "job_id": "d45b",
        "code": code,
        "feeds": listed,
        "code_origin": "compiled",
        "instrument_id": SOL_ID,
        "bar_type": SOL_TYPE,
        "start": _iso(first),
        "end": end or "2030-01-01T00:00:00Z",
        "starting_balance": 10000,
        "options": {"level_exits": True},
        **extra,
    }


def _iso(ns: int) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ns / 1e9, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_job(catalog: str, job: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
    return runner.execute(job or job_for(), lambda *_: None, catalog_path=catalog, **kw)


def stable(result: dict[str, Any]) -> dict[str, Any]:
    """
    The result without what legitimately differs between two identical runs (the clock, the order counters).
    """
    doc = json.loads(json.dumps(result))
    doc["meta"].pop("elapsed_secs", None)
    feeds = doc["meta"].get("feeds")
    if feeds:
        feeds.pop(
            "deferred", None
        )  # how often a main bar had to wait depends on the add_data order
    return doc


class Spy:
    """
    Records the held values of the probe blocks at every trade evaluation of a job run through `runner.execute`.
    """

    def __init__(self, golden: str = "feeds_probe") -> None:
        self.code = code_of(golden)
        index = node_indices(self.code)
        self.attrs = [f"_f{index[nid]}_{port}" for nid, port in probe_ports()]
        self.evals: list[tuple[int, list[Any]]] = []

    def __enter__(self) -> Spy:
        real = runner.load_strategy_module

        def load(code: str) -> Any:
            module = real(code)
            cls = module.GraphStrategy
            original = cls._evaluate
            spy = self

            def evaluate(this: Any, bar: Any, trade: bool) -> None:
                if trade:
                    spy.evals.append(
                        (int(bar.ts_event), [getattr(this, a, "MISSING") for a in spy.attrs])
                    )
                original(this, bar, trade)

            cls._evaluate = evaluate
            return module

        self._patch = mock.patch.object(runner, "load_strategy_module", load)
        self._patch.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._patch.stop()


class TestLoadingAndTheResultDocument(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = Market()
        self.m.catalog(self.tmp.name)

    def test_two_feeds_load_and_the_result_is_the_traded_coins(self) -> None:
        result = run_job(self.tmp.name)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["meta"]["instrument_id"], SOL_ID)
        self.assertEqual(result["summary"]["bars"], N)
        self.assertGreater(result["summary"]["trades"], 0)
        self.assertEqual(len(result["bars"]), N)  # the chart candles are SOL's
        # every trade and every order is on the traded coin (the data-only instruments have none)
        for order in result["orders"]:
            self.assertTrue(order["id"])
        feeds = result["meta"]["feeds"]
        coins = {c["instrument_id"]: c for c in feeds["coins"]}
        self.assertEqual(set(coins), {"BTCUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"})
        self.assertEqual(coins["BTCUSDT-LINEAR.BYBIT"]["bars"], N)
        self.assertEqual(coins["ETHUSDT-LINEAR.BYBIT"]["bars"], N // 5)
        self.assertEqual(coins["BTCUSDT-LINEAR.BYBIT"]["history_bars"], 27)  # need 25 + margin 2
        self.assertEqual(coins["ETHUSDT-LINEAR.BYBIT"]["history_bars"], 7)
        self.assertEqual(
            (feeds["holes"], feeds["late"], feeds["timeouts"], feeds["ignored"]), (0, 0, 0, 0)
        )
        self.assertEqual(result["warnings"], [])

    def test_the_phases_never_step_back(self) -> None:
        # the web's stepper reads the phases in this order (review round 1, B4.1)
        seen: list[str] = []
        result = runner.execute(
            job_for(), lambda phase, _f: seen.append(phase), catalog_path=self.tmp.name
        )
        self.assertEqual(result["status"], "completed")
        names = [p for i, p in enumerate(seen) if i == 0 or p != seen[i - 1]]
        self.assertEqual(
            names,
            ["validating", "loading_data", "loading_other_coins", "running", "reporting"],
        )

    def test_one_feed_the_acceptance_graph(self) -> None:
        # SOL 1-MINUTE + 1-HOUR, BTC 1-MINUTE + 1-HOUR; the strategy needs 1,079 BTC minutes before the start
        m = Market(n=300, back=1200)
        with tempfile.TemporaryDirectory() as tmp:
            m.catalog(tmp)
            result = run_job(tmp, job_for("feeds_acceptance"))
        feeds = result["meta"]["feeds"]
        self.assertEqual([c["instrument_id"] for c in feeds["coins"]], ["BTCUSDT-LINEAR.BYBIT"])
        self.assertEqual(feeds["coins"][0]["history_bars"], 1081)
        # the Kronos block of the graph had no forecast table in this job: said, not silent
        self.assertIn("kronos_forecasts_missing", [w["code"] for w in result["warnings"]])

    def test_the_payload_comes_strictly_from_the_plan_of_the_first_bar(self) -> None:
        seen: list[tuple[int, dict[str, Any]]] = []
        real = feed_history.load

        def spy(reader: Any, plan: dict[str, Any], names: Any, last: int, main: int) -> Any:
            seen.append((last, plan))
            return real(reader, plan, names, last, main)

        with mock.patch.object(feed_history, "load", spy):
            run_job(self.tmp.name)
        last, plan = seen[0]
        first_open = int(self.m.main[0].ts_event) - MIN
        self.assertEqual(last, int(self.m.main[-1].ts_event))
        rows = {f["feed"]: f for f in plan["feeds"]}
        self.assertEqual(rows[1]["cut_ns"], first_open // rows[1]["base_ns"] * rows[1]["base_ns"])
        self.assertEqual(rows[2]["cut_ns"], first_open // rows[2]["base_ns"] * rows[2]["base_ns"])

    def test_the_job_file_does_not_carry_bars(self) -> None:
        job = job_for(
            feeds=[
                {
                    "index": 1,
                    "node_id": "btc",
                    "instrument_id": "BTCUSDT-LINEAR.BYBIT",
                    "bar_type": "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
                },
                {
                    "index": 2,
                    "node_id": "eth",
                    "instrument_id": "ETHUSDT-LINEAR.BYBIT",
                    "bar_type": "ETHUSDT-LINEAR.BYBIT-5-MINUTE-LAST-EXTERNAL",
                },
            ]
        )
        # the job holds the code and a few hundred bytes of names: the sandbox reads the bars itself
        self.assertLess(len(json.dumps({k: v for k, v in job.items() if k != "code"})), 2000)
        result = run_job(self.tmp.name, job)
        names = {c["node_id"] for c in result["meta"]["feeds"]["coins"]}
        self.assertEqual(names, {"btc", "eth"})

    def test_a_trace_is_recorded_and_the_feed_blocks_do_not_break_it(self) -> None:
        job = job_for(trace={"snapshot_bars": 3, "full": False, "cap_rows": 5000})
        result = run_job(self.tmp.name, job)
        trace = result["_trace"]
        self.assertIsNotNone(trace)
        self.assertGreater(len(trace["columns"]), 5)
        self.assertGreater(len(trace["snapshots"]), 0)
        index = node_indices(code_of("feeds_probe"))
        self.assertIn(f"o{index['sma_b1']}_value", trace["columns"])  # a block on BTC's candles
        self.assertIn(f"o{index['sma_e']}_value", trace["columns"])  # a block on ETH's candles
        untraced = run_job(self.tmp.name)
        self.assertEqual(
            [t["pnl"] for t in untraced["trades"]], [t["pnl"] for t in result["trades"]]
        )

    def test_determinism_the_same_job_twice_gives_the_same_result(self) -> None:
        a = stable(run_job(self.tmp.name))
        b = stable(run_job(self.tmp.name))
        self.assertEqual(a, b)

    def test_both_add_data_orders_give_the_same_result_document(self) -> None:
        a = run_job(self.tmp.name, feeds_first=False)
        b = run_job(self.tmp.name, feeds_first=True)
        self.assertEqual(stable(a), stable(b))
        # what differs is only how often a main bar had to wait (the main series came first in one run)
        self.assertGreater(a["meta"]["feeds"]["deferred"], b["meta"]["feeds"]["deferred"])
        self.assertEqual(b["meta"]["feeds"]["timeouts"], 0)
        self.assertEqual(a["meta"]["feeds"]["timeouts"], 0)


class TestTheFirstEvaluationsEqualAnUninterruptedRun(unittest.TestCase):
    """
    A job starting at minute k has its feeds' windows warmed from the history the runner loaded: the held values
    at its first evaluations are those of a run that went through the same minutes without interruption.
    """

    TOTAL = 700

    def test_at_several_start_offsets(self) -> None:
        m = Market(n=self.TOTAL, back=60)
        reference: dict[int, list[Any]] = {}
        with tempfile.TemporaryDirectory() as tmp:
            m.catalog(tmp)
            with Spy() as spy:
                run_job(tmp, job_for(start=m.start))
            reference = dict(spy.evals)
        self.assertEqual(len(reference), self.TOTAL)
        compared = 0
        for offset in (90, 91, 93, 97, 120, 151, 233, 407):  # inside and across 5-minute candles
            with tempfile.TemporaryDirectory() as tmp:
                m.catalog(tmp, main=m.main[offset:])
                with Spy() as spy:
                    run_job(tmp, job_for(start=m.start + offset * MIN))
            self.assertEqual(len(spy.evals), self.TOTAL - offset)
            for ts, vals in spy.evals[:30]:
                want = reference[ts]
                for k, (got, exp) in enumerate(zip(vals[:3], want[:3], strict=True)):
                    self.assertTrue(
                        close_to(got, exp), f"offset {offset} value {k} at {ts}: {got} != {exp}"
                    )
                self.assertEqual(vals[3] is None, want[3] is None, (offset, ts))
                compared += 1
        self.assertGreater(compared, 200)

    def test_the_values_are_the_feeds_own_candles(self) -> None:
        m = Market(n=300, back=200)
        with tempfile.TemporaryDirectory() as tmp:
            m.catalog(tmp)
            with Spy() as spy:
                run_job(tmp)
        self.assertEqual(len(spy.evals), 300)
        for ts, vals in spy.evals:
            want = expected_probe(m.btc_bars, m.eth_bars, ts)
            for k in range(3):
                self.assertTrue(close_to(vals[k], want[k]), f"value {k} at {ts}")


class TestTheEndOfTheRun(unittest.TestCase):
    def test_the_last_main_bar_is_evaluated_when_the_feed_bar_of_its_instant_is_missing(
        self,
    ) -> None:
        m = Market(n=120, back=100)
        with tempfile.TemporaryDirectory() as tmp:
            # BTC stops one bar before the last SOL bar: the last SOL bar waits for a BTC bar that never comes
            m.catalog(tmp, btc=m.btc_bars[:-1], eth=m.eth_bars)
            with Spy() as spy:
                result = run_job(tmp)
        self.assertEqual(len(spy.evals), 120)  # every main bar, the kept last one included
        self.assertEqual(spy.evals[-1][0], int(m.main[-1].ts_event))
        self.assertEqual(result["summary"]["bars"], 120)
        self.assertGreaterEqual(result["meta"]["feeds"]["timeouts"], 1)

    def test_the_engine_is_run_past_the_last_bar_by_the_sync_wait(self) -> None:
        m = Market(n=60, back=100)
        runs: list[dict[str, Any]] = []
        from nautilus_trader.backtest import BacktestEngine

        real = BacktestEngine.run

        def run(self: Any, *args: Any, **kwargs: Any) -> Any:
            runs.append(kwargs)
            return real(self, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            m.catalog(tmp)
            with mock.patch.object(BacktestEngine, "run", run):
                run_job(tmp)
        self.assertEqual(len(runs), 1)
        module = load_strategy_module(code_of("feeds_probe"))
        self.assertEqual(runs[0]["end"], int(m.main[-1].ts_init) + int(module.FEED_SYNC_WAIT_NS))

    def test_a_job_without_feeds_is_run_as_before(self) -> None:
        from nautilus_trader.backtest import BacktestEngine

        runs: list[dict[str, Any]] = []
        real = BacktestEngine.run

        def run(self: Any, *args: Any, **kwargs: Any) -> Any:
            runs.append(kwargs)
            return real(self, *args, **kwargs)

        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 300)
        job = {
            "job_id": "x",
            "code": (
                Path(__import__("os").environ.get("GOLDEN_DIR", "/srv/golden")) / "ema_cross.py"
            ).read_text(),
            "instrument_id": str(instrument.id),
            "bar_type": str(bars[0].bar_type),
            "starting_balance": 10000,
        }
        with mock.patch.object(BacktestEngine, "run", run):
            result = runner.execute(job, lambda *_: None, instrument=instrument, bars=bars)
        self.assertEqual(runs, [{}])
        self.assertNotIn("feeds", result["meta"])


class TestJobErrors(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = Market(n=200, back=100)

    def fails(self, text: str, **over: Any) -> str:
        self.m.catalog(self.tmp.name, **over)
        with self.assertRaises(runner.JobError) as ctx:
            run_job(self.tmp.name)
        message = str(ctx.exception)
        self.assertIn(text, message)
        return message

    def test_a_missing_instrument_names_the_coin(self) -> None:
        message = self.fails("ETHUSDT", instruments=[self.m.sol, self.m.btc])
        self.assertIn("not in the data catalog", message)
        self.assertIn("download", message)

    def test_a_series_with_no_bar_in_the_range_names_the_coin(self) -> None:
        old = series(
            self.m.btc, 50, "1-MINUTE", 5, self.m.start - 5000 * MIN
        )  # long before the period
        message = self.fails("BTCUSDT", btc=old)
        self.assertIn("no 1-MINUTE bars", message)

    def test_too_little_history_is_a_job_error_not_a_cold_run(self) -> None:
        short = series(
            self.m.btc, 200 + 10, "1-MINUTE", 5, self.m.start - 10 * MIN
        )  # 10 of 25 minutes
        message = self.fails("BTCUSDT", btc=short)
        self.assertIn("10 of the 25 bars of history", message)

    def test_a_hole_in_the_history_counts_against_it(self) -> None:
        bars = [
            b for k, b in enumerate(self.m.btc_bars) if k not in (90, 91, 92)
        ]  # inside the 27-bar window
        self.fails("of the 25 bars of history", btc=bars)

    def test_a_history_row_off_the_grid_is_a_job_error(self) -> None:
        from nautilus_trader.model import Bar

        bars = list(self.m.btc_bars)
        k = next(i for i, b in enumerate(bars) if int(b.ts_event) == self.m.start - 5 * MIN)
        b = bars[k]
        bars[k] = Bar(
            b.bar_type,
            b.open,
            b.high,
            b.low,
            b.close,
            b.volume,
            int(b.ts_event) + 30_000_000_000,
            int(b.ts_event) + 30_000_000_000,
        )
        message = self.fails("BTCUSDT", btc=bars)
        self.assertIn("not on the 60-second bar grid", message)

    def test_a_history_row_that_cannot_become_a_bar_is_a_job_error(self) -> None:
        m = self.m
        self.m.catalog(self.tmp.name)

        def reader(iid: str, bar_type: str, a: int, b: int) -> Any:
            instrument = {str(m.sol.id): m.sol, str(m.btc.id): m.btc, str(m.eth.id): m.eth}[iid]
            bars = [
                x
                for x in (m.btc_bars + m.eth_bars)
                if str(x.bar_type) == bar_type and a <= int(x.ts_event) <= b
            ]
            if bar_type.startswith("BTC"):
                bars = [_Broken(x) if int(x.ts_event) == m.start else x for x in bars]
            return instrument, bars

        with self.assertRaises(runner.JobError) as ctx:
            run_job(self.tmp.name, feed_reader=reader)
        self.assertIn("cannot be turned into a bar", str(ctx.exception))
        self.assertIn("BTCUSDT", str(ctx.exception))

    def test_the_job_must_agree_with_the_module_about_the_other_coins(self) -> None:
        self.m.catalog(self.tmp.name)
        wrong = [
            {
                "index": 1,
                "node_id": "btc",
                "instrument_id": "XRPUSDT-LINEAR.BYBIT",
                "bar_type": "XRPUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
            },
            {
                "index": 2,
                "node_id": "eth",
                "instrument_id": "ETHUSDT-LINEAR.BYBIT",
                "bar_type": "ETHUSDT-LINEAR.BYBIT-5-MINUTE-LAST-EXTERNAL",
            },
        ]
        with self.assertRaises(runner.JobError) as ctx:
            run_job(self.tmp.name, job_for(feeds=wrong))
        self.assertIn("compile the strategy again", str(ctx.exception))
        with self.assertRaises(runner.JobError):
            run_job(self.tmp.name, job_for(feeds=wrong[1:]))  # one coin missing from the job

    def test_a_refused_start_is_a_job_error(self) -> None:
        strategy = mock.Mock()
        strategy._fd_refused = True
        strategy._bar_count = 0
        with self.assertRaises(runner.JobError) as ctx:
            runner._check_feed_start(strategy, {}, 100)
        self.assertIn("refused to start", str(ctx.exception))
        strategy._fd_refused = False
        with self.assertRaises(runner.JobError) as ctx:
            runner._check_feed_start(strategy, {}, 100)
        self.assertIn("evaluated no bar", str(ctx.exception))
        strategy._bar_count = 5
        runner._check_feed_start(strategy, {}, 100)  # a healthy run passes

    def test_a_feed_instrument_missing_in_the_engine_is_a_job_error(self) -> None:
        engine = mock.Mock()
        engine.cache.instrument.return_value = None
        plan = {"feeds": [{"feed": 2, "instrument_id": "ETHUSDT-LINEAR.BYBIT"}]}
        with self.assertRaises(runner.JobError) as ctx:
            runner._check_feed_instruments(engine, {}, plan, {2: "eth"})
        self.assertIn("ETHUSDT (Market bars block 'eth')", str(ctx.exception))

    def test_the_traded_coins_own_missing_data_is_unchanged(self) -> None:
        self.m.catalog(self.tmp.name, main=[])
        with self.assertRaises(runner.JobError) as ctx:
            run_job(self.tmp.name)
        self.assertIn("no", str(ctx.exception))


class _Broken:
    """
    A bar the instrument cannot turn into a price (a NaN open).
    """

    def __init__(self, bar: Any) -> None:
        self._bar = bar
        self.open = float("nan")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._bar, name)


class TestCaps(unittest.TestCase):
    YEAR_MS = 365 * 24 * 3600

    def plan(self, feeds: int, base_s: int = 60) -> dict[str, Any]:
        return {
            "feeds": [
                {
                    "feed": k + 1,
                    "instrument_id": f"COIN{k}USDT-LINEAR.BYBIT",
                    "bar_type": f"COIN{k}USDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
                    "base_ns": base_s * 10**9,
                }
                for k in range(feeds)
            ],
            "from_ns": 0,
        }

    DAY = 86400

    def test_three_other_coins_for_130_days_of_one_minute_bars_fit(self) -> None:
        span = (
            130 * self.DAY * 10**9
        )  # 4 x 187,200 = 748,800 bars: under the 800,000 measured to fit
        feed_history.check_caps(self.plan(3), 0, span, 130 * 1440)

    def test_three_other_coins_for_150_days_are_refused_with_the_honest_numbers(self) -> None:
        span = 150 * self.DAY * 10**9
        with self.assertRaises(feed_history.FeedError) as ctx:
            feed_history.check_caps(self.plan(3), 0, span, 150 * 1440)
        text = str(ctx.exception)
        self.assertIn("limit is 800,000", text)
        self.assertIn("with 4 coins in all that is about 200,000 bars each, about 138 days", text)

    def test_one_other_coin_fits_270_days_and_not_300(self) -> None:
        feed_history.check_caps(self.plan(1), 0, 270 * self.DAY * 10**9, 270 * 1440)
        with self.assertRaises(feed_history.FeedError) as ctx:
            feed_history.check_caps(self.plan(1), 0, 300 * self.DAY * 10**9, 300 * 1440)
        self.assertIn("about 400,000 bars each, about 277 days", str(ctx.exception))

    def test_one_series_is_limited_on_its_own(self) -> None:
        span = 700 * self.DAY * 10**9  # 1.0 million 1-minute bars of one coin
        with self.assertRaises(feed_history.FeedError) as ctx:
            feed_history.check_caps(self.plan(1), 0, span, 100)
        self.assertIn("COIN0USDT", str(ctx.exception))
        self.assertIn("one series is limited to 800,000", str(ctx.exception))

    def test_the_cap_is_applied_before_anything_is_read(self) -> None:
        reads: list[str] = []

        def reader(*args: Any) -> Any:
            reads.append(args[0])
            return None, []

        plan = self.plan(3)
        plan["from_ns"] = 0
        for row in plan["feeds"]:
            row.update(cut_ns=0, bars=10, need=8)
        with self.assertRaises(feed_history.FeedError):
            feed_history.load(reader, plan, {}, 3 * self.YEAR_MS * 10**9, 100)
        self.assertEqual(reads, [])

    def test_at_most_three_other_coins(self) -> None:
        with self.assertRaises(feed_history.FeedError):
            feed_history.check_caps(self.plan(4), 0, 10**9, 10)

    def test_a_run_over_the_total_cap_is_a_job_error(self) -> None:
        m = Market(n=100, back=100)
        with tempfile.TemporaryDirectory() as tmp:
            m.catalog(tmp)
            with mock.patch.object(feed_history, "MAX_TOTAL_BARS", 150):
                with self.assertRaises(runner.JobError) as ctx:
                    run_job(tmp)
        self.assertIn("limit is 150", str(ctx.exception))


class TestGapsInTheOtherCoinsData(unittest.TestCase):
    def test_holes_are_counted_warned_and_waited_for(self) -> None:
        m = Market(n=200, back=100)
        holed = [b for k, b in enumerate(m.btc_bars) if k not in (150, 180)]  # inside the period
        with tempfile.TemporaryDirectory() as tmp:
            m.catalog(tmp, btc=holed)
            result = run_job(tmp)
        feeds = result["meta"]["feeds"]
        btc = next(c for c in feeds["coins"] if c["instrument_id"].startswith("BTC"))
        self.assertEqual(btc["holes"], 2)
        self.assertEqual(feeds["holes"], 2)
        self.assertEqual(
            feeds["timeouts"], 2
        )  # the main bar of each hole waited, then went on without it
        self.assertEqual(result["summary"]["bars"], 200)  # every main bar was still evaluated
        warning = next(w for w in result["warnings"] if w["code"] == "supplementary_coin_gaps")
        self.assertIn("BTCUSDT: 2 bar(s) missing", warning["message"])

    def test_a_hole_run_is_deterministic(self) -> None:
        m = Market(n=150, back=100)
        holed = [b for k, b in enumerate(m.btc_bars) if k not in (140,)]
        with tempfile.TemporaryDirectory() as tmp:
            m.catalog(tmp, btc=holed)
            a = stable(run_job(tmp))
            b = stable(run_job(tmp, feeds_first=True))
        self.assertEqual(a, b)


class Reference:
    """
    The independent reference of a job: the D45a way of driving the module (the engine of that harness, a
    payload cut from the raw bars with `feeds_plan`, `end` past the last bar), then the runner's own report of
    the engine. It shares with the runner's loading path nothing but the report.
    """

    def __init__(
        self, code: str, sol: Any, main: list[Any], feeds: list[tuple[Any, list[Any]]]
    ) -> None:
        self.code, self.sol, self.main, self.feeds = code, sol, main, feeds

    def run(self, table: dict[str, Any] | None = None) -> dict[str, Any]:
        from .test_d45_market_bars import build_engine

        module = load_strategy_module(self.code)
        strategy = module.create_strategy(
            SOL_ID,
            str(self.main[0].bar_type),
            {"close_positions_on_stop": True, "sizing_leverage": 1.0, "level_exits": True},
        )
        plan = strategy.feeds_plan(int(self.main[0].ts_event) - MIN)
        by_id = {str(inst.id): bars for inst, bars in self.feeds}
        payload: dict[int, Any] = {}
        data: list[list[Any]] = []
        for row in plan["feeds"]:
            bars = by_id[row["instrument_id"]]
            low = row["cut_ns"] - row["bars"] * row["base_ns"]
            payload[row["feed"]] = {
                "cut_ns": row["cut_ns"],
                "bars": [
                    [
                        int(b.ts_event),
                        float(b.open),
                        float(b.high),
                        float(b.low),
                        float(b.close),
                        float(b.volume),
                    ]
                    for b in bars
                    if low < int(b.ts_event) <= row["cut_ns"]
                ],
            }
            data.append([b for b in bars if int(b.ts_event) > row["cut_ns"]])
        strategy.feeds_set({"feeds": payload})
        if table is not None:
            kronos_table.attach(strategy, table)
        engine = build_engine([self.sol, *(inst for inst, _ in self.feeds)])
        for chunk in data:
            engine.add_data(chunk)
        engine.add_data(self.main)
        engine.add_strategy(strategy)
        engine.run(end=int(self.main[-1].ts_init) + int(module.FEED_SYNC_WAIT_NS))
        job = {"starting_balance": 10000, "leverage": 1.0, "code_origin": "compiled"}
        result = runner.collect_result(engine, self.sol, self.main, job, time.time(), strategy)
        engine.dispose()
        return result


COMPARED = (
    "summary",
    "trades",
    "orders",
    "equity",
    "markers",
    "by_side",
    "margin",
    "bars",
    "nautilus",
)


def hour_rows(minutes: list[Any]) -> list[tuple[int, float, float, float, float, float]]:
    """
    The complete 1-hour candles `(open_ns, o, h, l, c, v)` of 1-minute bars (an independent aggregation).
    """
    out = []
    by_hour: dict[int, list[Any]] = {}
    for b in minutes:
        by_hour.setdefault((int(b.ts_event) - MIN) // HOUR * HOUR, []).append(b)
    for open_ns in sorted(by_hour):
        group = by_hour[open_ns]
        if len(group) != 60:
            continue
        out.append(
            (
                open_ns,
                float(group[0].open),
                max(float(b.high) for b in group),
                min(float(b.low) for b in group),
                float(group[-1].close),
                sum(float(b.volume) for b in group),
            )
        )
    return out


class TestTheSandboxEqualsADirectRuntimeReference(unittest.TestCase):
    def check(self, got: dict[str, Any], want: dict[str, Any]) -> None:
        for key in COMPARED:
            self.assertEqual(got[key], want[key], key)

    def test_the_two_coin_probe_graph(self) -> None:
        m = Market(n=480, back=300)
        with tempfile.TemporaryDirectory() as tmp:
            m.catalog(tmp)
            got = run_job(tmp)
        ref = Reference(
            code_of("feeds_probe"), m.sol, m.main, [(m.btc, m.btc_bars), (m.eth, m.eth_bars)]
        ).run()
        self.assertGreater(got["summary"]["trades"], 0)
        self.check(got, ref)

    def test_the_three_coin_graph(self) -> None:
        sol, btc, eth, xrp = (make_inst(s) for s in ("SOLUSDT", "BTCUSDT", "ETHUSDT", "XRPUSDT"))
        back, n = 200, 480
        main = series(sol, n, "1-MINUTE", 3, START)
        feeds = [
            (btc, series(btc, n + back, "1-MINUTE", 5, START - back * MIN)),
            (eth, series(eth, n + back, "1-MINUTE", 9, START - back * MIN)),
            (xrp, series(xrp, n + back, "1-MINUTE", 11, START - back * MIN)),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            write_catalog(
                tmp, instruments=[sol, btc, eth, xrp], bars=[main, *(bars for _, bars in feeds)]
            )
            got = run_job(tmp, job_for("feeds_three"))
        coins = got["meta"]["feeds"]["coins"]
        self.assertEqual([c["feed"] for c in coins], [1, 2, 3])
        self.assertEqual([c["bars"] for c in coins], [n, n, n])
        self.assertGreater(got["summary"]["trades"], 0)
        self.check(got, Reference(code_of("feeds_three"), sol, main, feeds).run())

    def test_the_acceptance_graph_with_a_kronos_table_on_the_other_coins_hours(self) -> None:
        from .kronos_stub import table

        sol, btc = make_inst("SOLUSDT"), make_inst("BTCUSDT")
        back, n = 1300, 300
        main = series(sol, n, "1-MINUTE", 3, START)
        minutes = series(btc, n + back, "1-MINUTE", 5, START - back * MIN)
        module = load_strategy_module(code_of("feeds_acceptance"))
        ((index, block),) = module.KRONOS.items()
        lookback, horizon, samples, _seed, every = block
        hours = hour_rows(minutes)
        run_first = next(k for k, r in enumerate(hours) if r[0] + HOUR >= START)
        forecasts = table(
            hours,
            {index: {"lookback": lookback, "horizon": horizon, "samples": samples, "every": every}},
            bar_ns=HOUR,
            run_first=run_first,
        )
        self.assertGreater(len(forecasts["nodes"][str(index)]), 4)
        with tempfile.TemporaryDirectory() as tmp:
            write_catalog(tmp, instruments=[sol, btc], bars=[main, minutes])
            got = run_job(tmp, job_for("feeds_acceptance", forecasts=forecasts))
        self.assertTrue(got["meta"]["kronos"]["used"])
        self.assertEqual(got["warnings"], [])
        ref = Reference(code_of("feeds_acceptance"), sol, main, [(btc, minutes)]).run(forecasts)
        self.check(got, ref)


class TestTheJobTheApiWrites(unittest.TestCase):
    """
    `golden/feeds_probe.job.json` is the job file `POST /api/backtests` writes for the probe strategy (the API
    suite pins it); here the sandbox's own entry point runs it against a catalog, files in and files out.
    """

    def run_cli(self, catalog_over: dict[str, Any]) -> tuple[int, dict[str, Any], bool]:
        import hashlib

        job = json.loads((GOLDEN / "feeds_probe.job.json").read_text())
        code = code_of("feeds_probe")
        job.update(
            job_id="from-the-api", code=code, code_sha256=hashlib.sha256(code.encode()).hexdigest()
        )
        m = Market(n=480, back=300)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m.catalog(str(root / "catalog"), **catalog_over)
            (root / "job.json").write_text(json.dumps(job))
            rc = runner.main(
                [
                    "runner",
                    str(root / "job.json"),
                    str(root / "result.json"),
                    str(root / "status.json"),
                    str(root / "catalog"),
                ]
            )
            result = json.loads((root / "result.json").read_text())
            return rc, result, (root / "trace.json").exists()

    def test_the_cli_entry_runs_it_and_writes_a_completed_result(self) -> None:
        rc, result, traced = self.run_cli({})
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["status"], "completed")
        self.assertGreater(result["summary"]["trades"], 0)
        self.assertEqual(result["summary"]["bars"], 480)
        self.assertEqual([c["node_id"] for c in result["meta"]["feeds"]["coins"]], ["btc", "eth"])
        self.assertTrue(traced)  # the API's job asks for the block trace

    def test_a_job_whose_coin_has_no_data_fails_with_the_message_in_the_result_file(self) -> None:
        rc, result, _traced = self.run_cli({"eth": [], "btc": []})
        self.assertEqual(rc, 1)
        self.assertEqual((result["status"], result["kind"]), ("failed", "job"))
        self.assertIn("BTCUSDT (Market bars block 'btc')", result["error"])


class TestGapsAtTheStartAndEndOfThePeriod(unittest.TestCase):
    """
    Bars missing before a coin's first bar or after its last bar are NOT isolated holes: the run was evaluated on
    absent / frozen values there, and the counters and the warning must say so.
    """

    def run_with(self, keep: Any, n: int = 300) -> dict[str, Any]:
        m = Market(n=n, back=100)
        with tempfile.TemporaryDirectory() as tmp:
            m.catalog(tmp, btc=[b for k, b in enumerate(m.btc_bars) if keep(k)])
            return run_job(tmp)

    def btc(self, result: dict[str, Any]) -> dict[str, Any]:
        return next(
            c for c in result["meta"]["feeds"]["coins"] if c["instrument_id"].startswith("BTC")
        )

    def warning(self, result: dict[str, Any]) -> str:
        return next(w for w in result["warnings"] if w["code"] == "supplementary_coin_gaps")[
            "message"
        ]

    def test_data_that_ends_early_is_counted_and_said(self) -> None:
        result = self.run_with(lambda k: k < 100 + 150)  # BTC stops halfway through the 300 minutes
        c = self.btc(result)
        self.assertEqual((c["bars"], c["holes"], c["missing_after_last"]), (150, 150, 150))
        self.assertEqual(c["missing_before_first"], 0)
        text = self.warning(result)
        self.assertIn("BTCUSDT: no bar for the last 150 bar(s) of the period", text)
        self.assertNotIn("no bar was missing", text)
        self.assertGreaterEqual(result["meta"]["feeds"]["timeouts"], 150)
        self.assertEqual(result["summary"]["bars"], 300)

    def test_data_that_starts_late_is_counted_and_said(self) -> None:
        result = self.run_with(
            lambda k: k < 100 or k >= 100 + 40
        )  # no BTC for the first 40 minutes
        c = self.btc(result)
        self.assertEqual(
            (c["holes"], c["missing_before_first"], c["missing_after_last"]), (40, 40, 0)
        )
        self.assertIn("no bar for the first 40 bar(s) of the period", self.warning(result))

    def test_the_last_bar_missing_is_one_missing_bar_at_the_end(self) -> None:
        result = self.run_with(lambda k: k != 100 + 299)
        c = self.btc(result)
        self.assertEqual(
            (c["holes"], c["missing_after_last"], c["missing_before_first"]), (1, 1, 0)
        )
        self.assertIn("no bar for the last 1 bar(s)", self.warning(result))
        self.assertEqual(result["meta"]["feeds"]["timeouts"], 1)

    def test_holes_in_the_middle_keep_their_own_wording(self) -> None:
        result = self.run_with(lambda k: k not in (150, 151, 152))
        c = self.btc(result)
        self.assertEqual(
            (c["holes"], c["missing_before_first"], c["missing_after_last"]), (3, 0, 0)
        )
        self.assertIn("BTCUSDT: 3 bar(s) missing inside the period", self.warning(result))

    def test_the_text_never_says_nothing_was_missing_when_a_wait_ran_out(self) -> None:
        doc = {
            "coins": [{"instrument_id": "BTCUSDT-LINEAR.BYBIT", "holes": 0, "late": 0}],
            "holes": 0,
            "late": 0,
            "timeouts": 2,
        }
        (warning,) = feed_history.warnings_for(doc)
        self.assertNotIn("no bar was missing", warning["message"])
        self.assertIn("arrived after their wait ran out", warning["message"])


class TestOneRuleForDuplicatesAndTheJobsList(unittest.TestCase):
    def test_a_duplicate_close_the_last_stored_bar_wins_in_the_history_and_the_data(self) -> None:
        from nautilus_trader.model import Bar

        m = Market(n=60, back=100)
        plan = {
            "from_ns": m.start - 27 * MIN,
            "feeds": [
                {
                    "feed": 1,
                    "instrument_id": str(m.btc.id),
                    "bar_type": str(m.btc_bars[0].bar_type),
                    "base_ns": MIN,
                    "bars": 27,
                    "need": 25,
                    "cut_ns": m.start,
                }
            ],
        }

        def twin(bar: Any) -> Any:
            return Bar(
                bar.bar_type,
                bar.open,
                bar.high,
                bar.low,
                bar.open,
                bar.volume,
                bar.ts_event,
                bar.ts_init,
            )

        history_bar = next(b for b in m.btc_bars if int(b.ts_event) == m.start - 3 * MIN)
        data_bar = next(b for b in m.btc_bars if int(b.ts_event) == m.start + 5 * MIN)
        # a stable sort keeps the stored order: each twin comes LAST
        bars = sorted(
            [*m.btc_bars, twin(history_bar), twin(data_bar)], key=lambda b: int(b.ts_event)
        )

        def reader(*_: Any) -> Any:
            return m.btc, list(bars)

        data = feed_history.load(reader, plan, {}, int(m.main[-1].ts_event), 60)[1]
        row = next(r for r in data.history if r[0] == int(history_bar.ts_event))
        self.assertEqual(
            row[4], float(history_bar.open)
        )  # the twin (close = open) won in the history
        kept = next(b for b in data.bars if int(b.ts_event) == int(data_bar.ts_event))
        self.assertEqual(float(kept.close), float(data_bar.open))  # ... and in the data
        self.assertEqual(data.count, 60)

    def test_the_mismatch_names_the_bar_types(self) -> None:
        plan = {
            "feeds": [
                {
                    "feed": 1,
                    "instrument_id": "BTCUSDT-LINEAR.BYBIT",
                    "bar_type": "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
                }
            ]
        }
        job_feeds = [
            {
                "index": 1,
                "instrument_id": "BTCUSDT-LINEAR.BYBIT",
                "bar_type": "BTCUSDT-LINEAR.BYBIT-5-MINUTE-LAST-EXTERNAL",
            }
        ]
        with self.assertRaises(feed_history.FeedError) as ctx:
            feed_history.check_job_feeds(plan, job_feeds)
        text = str(ctx.exception)
        self.assertIn("BTCUSDT-LINEAR.BYBIT-5-MINUTE-LAST-EXTERNAL", text)
        self.assertIn("BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL", text)

    def test_a_job_without_a_feeds_key_fails_for_a_module_that_has_feeds(self) -> None:
        m = Market(n=60, back=100)
        job = job_for()
        del job["feeds"]
        with tempfile.TemporaryDirectory() as tmp:
            m.catalog(tmp)
            with self.assertRaises(runner.JobError) as ctx:
                run_job(tmp, job)
        self.assertIn("no list of the strategy's other coins", str(ctx.exception))


MEMORY_SCRIPT = r"""
import json, os, resource, sys
from platform_worker import fixtures, runner
from platform_worker.sandbox import load_strategy_module
MIN, HOUR = 60 * 10**9, 3600 * 10**9
START = fixtures.T0_NS // HOUR * HOUR
golden, n, back, tmp = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
code = open(os.path.join(os.environ.get("GOLDEN_DIR", "/srv/golden"), golden + ".py")).read()
module = load_strategy_module(code)
names = ["SOLUSDT"] + [f[1].split("-")[0] for f in module.FEEDS]
from nautilus_trader.persistence import ParquetDataCatalog
cat = ParquetDataCatalog(tmp)
for k, symbol in enumerate(names):
    inst = fixtures.make_instrument(symbol)
    cat.write_instruments([inst])
    lead = 0 if k == 0 else back
    cat.write_bars(fixtures.make_bars(inst, n + lead, start_ns=START - lead * MIN, seed=3 + 2 * k))
resource.setrlimit(resource.RLIMIT_AS, (3800 * 1024 * 1024,) * 2)  # the worker's own limit for a job
job = {"job_id": "m", "code": code, "code_origin": "compiled", "instrument_id": "SOLUSDT-LINEAR.BYBIT",
       "bar_type": "SOLUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL", "start": "2025-10-01T00:00:00Z",
       "end": "2030-01-01T00:00:00Z", "starting_balance": 10000, "options": {"level_exits": True},
       "feeds": [{"index": f[0], "instrument_id": f[1], "bar_type": f[2]} for f in module.FEEDS],
       "trace": {"snapshot_bars": 5, "full": False, "cap_rows": 200000}}
result = runner.execute(job, lambda *_: None, catalog_path=tmp)
status = dict(l.split(":", 1) for l in open("/proc/self/status") if l.startswith(("VmPeak", "VmHWM")))
print("RESULT " + json.dumps({"status": result["status"], "bars": result["summary"]["bars"],
      "peak_virtual_mb": int(status["VmPeak"].split()[0]) // 1024}))
"""


class TestTheCapsFitTheWorkersMemoryLimit(unittest.TestCase):
    """
    The caps were MEASURED: a job at the cap, trace on, runs to completion under the worker's own RLIMIT_AS
    (3800 MB) in a fresh process (the catalog is written in that process before the limit is set). A
    failure here means the caps in `feed_history` no longer fit the engine's memory use.
    """

    def run_at_the_cap(self, golden: str, per_series: int, back: int) -> dict[str, Any]:
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            done = subprocess.run(
                [sys.executable, "-c", MEMORY_SCRIPT, golden, str(per_series), str(back), tmp],
                capture_output=True,
                text=True,
                timeout=900,
                # the worker's child environment (worker.py `_child_env`): one BLAS thread and, Patch D46,
                # the allocator settings that keep the address space close to what the engine really uses
                env={
                    **os.environ,
                    "OPENBLAS_NUM_THREADS": "1",
                    "OMP_NUM_THREADS": "1",
                    **memory_guard.child_environment(),
                },
            )
        self.assertEqual(done.returncode, 0, (done.stdout + done.stderr)[-800:])
        line = next(x for x in done.stdout.splitlines() if x.startswith("RESULT "))
        return json.loads(line[len("RESULT ") :])  # type: ignore[no-any-return]

    def test_one_other_coin_with_the_hour_blocks_at_the_cap(self) -> None:
        per = (feed_history.MAX_TOTAL_BARS - 4000) // 2  # (the history before the start counts too)
        doc = self.run_at_the_cap("feeds_acceptance", per, 1200)
        self.assertEqual((doc["status"], doc["bars"]), ("completed", per))
        self.assertLess(doc["peak_virtual_mb"], 3800)

    def test_three_other_coins_at_the_cap(self) -> None:
        per = (feed_history.MAX_TOTAL_BARS - 4000) // 4
        doc = self.run_at_the_cap("feeds_three", per, 200)
        self.assertEqual((doc["status"], doc["bars"]), ("completed", per))
        self.assertLess(doc["peak_virtual_mb"], 3800)


if __name__ == "__main__":
    unittest.main()
