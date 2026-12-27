"""
Patch D44, the backtest path of a Kronos block on another timeframe: where its candles come from (the
timeframe's own catalog series, else the base series aggregated with the runtime's aggregator), the plan
with two series, the per-timeframe pre-flight, the cache keys shared with a single-timeframe strategy,
the job table, the usable-time rule in the table lookup and the equality of the backtest table with the
live feed.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from platform_api import forecast_prep as fp
from platform_api import forecaster_client as fc
from platform_api.compiler import compile_graph
from platform_api.tests.d44_graphs import acceptance_graph
from platform_api.tests.d44_rig import (
    HOUR,
    MIDNIGHT,
    MIN,
    InstantFeed,
    Rig,
    hour_bars,
    minute_bars,
)
from platform_api.tests.forecaster_stub import INFO
from platform_worker import fixtures, kronos_table

PIN = fc.model_pin(INFO)
INST = "BTCUSDT-LINEAR.BYBIT"
BASE_TYPE = f"{INST}-1-MINUTE-LAST-EXTERNAL"
HOUR_TYPE = f"{INST}-1-HOUR-LAST-EXTERNAL"


def write_catalog(path: str, *series: list[Any]) -> None:
    from nautilus_trader.persistence import ParquetDataCatalog

    Path(path).mkdir(parents=True, exist_ok=True)
    catalog = ParquetDataCatalog(path)
    catalog.write_instruments([fixtures.make_instrument()])
    for bars in series:
        catalog.write_bars(bars)


def blocks_of(**over: Any) -> list[fp.Block]:
    g = acceptance_graph(
        kr_slow={"lookback": 16, "every_n": 1, **over.get("slow", {})},
        kr_base={"lookback": 16, "every_n": 5},
    )
    info = compile_graph(g).info
    return fp.resolve_blocks(info["kronos"], None, "1-MINUTE", INST)


class TestBlocksResolve(unittest.TestCase):
    def test_a_block_on_another_timeframe_reads_its_own_series(self) -> None:
        slow, fast = sorted(blocks_of(), key=lambda b: b.bar_ns == 0)
        self.assertEqual(
            (slow.interval, slow.bar_type, slow.bar_ns, slow.base),
            ("1-HOUR", HOUR_TYPE, HOUR, False),
        )
        self.assertEqual((fast.bar_type, fast.bar_ns, fast.base), ("", 0, True))
        self.assertIn("1-HOUR", slow.to_json()["interval"])
        self.assertNotIn("interval", fast.to_json())  # a base block is described as before

    def test_the_settings_default_is_the_blocks_own_interval(self) -> None:
        g = acceptance_graph(
            kr_slow={"lookback": 16, "every_n": 0}, kr_base={"lookback": 16, "every_n": 0}
        )
        rows = compile_graph(g).info["kronos"]
        doc = {"forecast": {"every_n": {"1-MINUTE": 15, "1-HOUR": 2}}}
        with mock.patch.object(
            fp, "kronos_table_default", lambda d, i: {"1-MINUTE": 15, "1-HOUR": 2}[i]
        ):
            by = {b.node_id: b for b in fp.resolve_blocks(rows, doc, "1-MINUTE", INST)}
        self.assertEqual((by["kr_h"].every, by["kr_m"].every), (2, 15))
        self.assertEqual(by["kr_h"].every_source, "settings")


class TestSeriesFromTheCatalog(unittest.TestCase):
    START = MIDNIGHT + 20 * HOUR + 10 * MIN
    END = MIDNIGHT + 30 * HOUR

    def read(self, catalog: str, **kw: Any) -> tuple[list[fp.Row], int, dict[str, Any]]:
        slow = next(b for b in blocks_of() if b.bar_type)
        return fp.read_block_series(catalog, slow, BASE_TYPE, MIN, self.START, self.END, 16)

    def test_the_timeframes_own_candles_come_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_catalog(tmp, hour_bars(0, 30), minute_bars(0, 30 * 60))
            rows, first, info = self.read(tmp)
            self.assertEqual(info["source"], "catalog")
            self.assertEqual(info["from_base"], 0)
            # the first scheduled candle is the last one that closed at or before the start (20:00)
            self.assertEqual(rows[first][0] + HOUR, MIDNIGHT + 20 * HOUR)
            self.assertEqual(
                rows[0][0], MIDNIGHT + (20 - 16) * HOUR
            )  # the 16 candles of the window
            self.assertTrue(all(rows[k][0] - rows[k - 1][0] == HOUR for k in range(1, len(rows))))

    def test_what_the_series_lacks_is_aggregated_from_the_base_series(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            only_some = [b for k, b in enumerate(hour_bars(0, 30)) if k not in (12, 13)]
            write_catalog(tmp, only_some, minute_bars(0, 30 * 60))
            rows, _first, info = self.read(tmp)
            self.assertEqual(info["source"], "mixed")
            self.assertEqual(info["from_base"], 2)
            built = {r[0]: r for r in rows}[MIDNIGHT + 12 * HOUR]
            real = hour_bars(12, 1)[0]
            self.assertEqual((built[1], built[4]), (float(real.open), float(real.close)))
            self.assertEqual(built[2], float(real.high))
            self.assertAlmostEqual(built[5], float(real.volume))

    def test_a_few_holes_read_only_the_base_bars_around_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            holes = {8, 9, 14, 21}
            write_catalog(
                tmp,
                [b for k, b in enumerate(hour_bars(0, 30)) if k not in holes],
                minute_bars(0, 30 * 60),
            )
            calls: list[tuple[str, int, int]] = []
            real = fp._read_rows

            def counting(catalog_dir: Any, bar_type: str, bar_ns: int, lo: Any, end: Any) -> Any:
                calls.append((bar_type, lo, end))
                return real(catalog_dir, bar_type, bar_ns, lo, end)

            with mock.patch.object(fp, "_read_rows", counting):
                rows, _first, info = self.read(tmp)
            base_reads = [c for c in calls if c[0] == BASE_TYPE]
            self.assertEqual(
                len(base_reads), 3
            )  # 8-9, 14 and 21 (15 hours of 1-minute bars in all)
            self.assertLessEqual(sum(c[2] - c[1] for c in base_reads), 5 * HOUR + 3 * MIN)
            self.assertEqual(info["from_base"], 4)
            built = {r[0]: r for r in rows}
            for h in holes:
                real_bar = hour_bars(h, 1)[0]
                self.assertEqual(built[MIDNIGHT + h * HOUR][4], float(real_bar.close), h)
                self.assertAlmostEqual(built[MIDNIGHT + h * HOUR][5], float(real_bar.volume))

    def test_without_the_series_everything_is_aggregated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_catalog(tmp, minute_bars(0, 30 * 60))
            rows, first, info = self.read(tmp)
            self.assertEqual(info["source"], "aggregated")
            self.assertTrue(rows)
            self.assertEqual(rows[first][0] + HOUR, MIDNIGHT + 20 * HOUR)

    def test_nothing_at_all_gives_no_forecasts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_catalog(tmp)
            rows, first, info = self.read(tmp)
            self.assertEqual((rows, first, info["source"]), ([], 0, "none"))

    def test_aggregation_is_the_runtimes_own(self) -> None:
        # the same candles the generated module builds (first partial bucket dropped, epoch aligned)
        base = fp.aggregate_rows(
            [(MIDNIGHT + k * MIN, *c) for k, c in ((k, (0, 0, 0, 0, 0)) for k in range(30, 200))],
            MIN,
            HOUR,
        )
        self.assertEqual([(r[0] - MIDNIGHT) // HOUR for r in base], [1, 2])


class TestPlanWithTwoSeries(unittest.TestCase):
    START = MIDNIGHT + 20 * HOUR + 10 * MIN
    END = MIDNIGHT + 36 * HOUR

    def plan(self, tmp: str, blocks: list[fp.Block] | None = None) -> fp.Plan:
        write_catalog(tmp, hour_bars(0, 40), minute_bars(0, 40 * 60))
        blocks = blocks or blocks_of()
        base_rows, run_first = fp.read_series(tmp, BASE_TYPE, MIN, self.START, self.END, 16)
        slow = next(b for b in blocks if b.bar_type)
        rows, first, info = fp.read_block_series(
            tmp, slow, BASE_TYPE, MIN, self.START, self.END, 16
        )
        plan = fp.build_plan(
            series=base_rows,
            run_first=run_first,
            bar_type=BASE_TYPE,
            bar_ns=MIN,
            blocks=blocks,
            pin=PIN,
            cache=None,
            extra={HOUR_TYPE: (rows, first)},
        )
        plan.series_info = {HOUR_TYPE: info}
        return plan

    def test_counts_windows_and_the_first_forecast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = self.plan(tmp)
            slow_pos = next(i for i, b in enumerate(plan.blocks) if b.bar_type)
            slow = [j for j in plan.jobs if j.block == slow_pos]
            self.assertTrue(all(j.series == HOUR_TYPE for j in slow))
            # one forecast per closed hour from the last one before the start (20:00) to 36:00
            self.assertEqual([(j.open_ns - MIDNIGHT) // HOUR for j in slow], list(range(19, 36)))
            for j in slow:
                window = plan.rows_of(j)[j.idx - 15 : j.idx + 1]
                self.assertEqual(len(window), 16)
                self.assertEqual(window[-1][0], j.open_ns)  # the window ends at the candle
            base = [j for j in plan.jobs if j.block != slow_pos]
            self.assertTrue(all(j.series == "" for j in base))

    def test_the_pre_flight_counts_per_timeframe_and_in_total(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = self.plan(tmp)
            doc = fp.assess(plan, None, {"reachable": True})
            by = {t["interval"]: t for t in doc["timeframes"]}
            self.assertEqual(set(by), {"1-HOUR", "1-MINUTE"})
            self.assertEqual(by["1-HOUR"]["forecasts"], 17)
            self.assertEqual(by["1-HOUR"]["candles"]["source"], "catalog")
            self.assertEqual(
                doc["forecasts"], by["1-HOUR"]["forecasts"] + by["1-MINUTE"]["forecasts"]
            )
            self.assertEqual(doc["missing"], doc["forecasts"])

    def test_the_limits_apply_to_the_total(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = self.plan(tmp)
            total = len(plan.jobs)
            with mock.patch.object(fp, "MAX_FORECASTS", total - 1):
                doc = fp.assess(plan, None, {"reachable": True})
            self.assertEqual(doc["refuse"]["code"], "kronos_too_many_forecasts")
            with mock.patch.object(fp, "WARN_FORECASTS", total - 1):
                self.assertEqual(fp.assess(plan, None, {"reachable": True})["level"], "warn")

    def test_a_one_hour_block_shares_its_cache_with_a_single_timeframe_strategy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = self.plan(tmp)
            slow_pos = next(i for i, b in enumerate(plan.blocks) if b.bar_type)
            mtf = {j.open_ns: j.key for j in plan.jobs if j.block == slow_pos}
            # a plain 1-HOUR strategy with the same block settings over the same hourly candles
            rows, _first, _info = fp.read_block_series(
                tmp, plan.blocks[slow_pos], BASE_TYPE, MIN, self.START, self.END, 16
            )
            single_block = fp.Block(
                index=2,
                node_id="kr",
                lookback=16,
                horizon=6,
                samples=1,
                seed=11,
                every=1,
                every_source="node",
            )
            single = fp.build_plan(
                series=rows,
                run_first=0,
                bar_type=HOUR_TYPE,
                bar_ns=HOUR,
                blocks=[single_block],
                pin=PIN,
                cache=None,
            )
            keys = {j.open_ns: j.key for j in single.jobs}
            shared = set(mtf) & set(keys)
            self.assertGreaterEqual(len(shared), 10)
            for t in shared:
                self.assertEqual(mtf[t], keys[t], t)

    def test_the_job_table_has_the_old_shape_and_the_sandbox_accepts_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = self.plan(tmp)
            for j in plan.jobs:
                plan.cached[j.key] = (100.0, 101.0, 102.0, 99.0, None)
            table = fp.table_of(plan)
            self.assertEqual(set(table), {"version", "every", "nodes", "meta"})
            self.assertEqual(
                table["meta"]["series"][str(next(b.index for b in plan.blocks if b.bar_type))],
                HOUR_TYPE,
            )
            feed, every = kronos_table.parse(table)
            self.assertEqual(sorted(every.values()), [1, 5])
            self.assertEqual(feed.count, len(plan.jobs))
            import json

            self.assertLess(len(json.dumps(table)), 2 * 1024 * 1024)

    def test_execute_asks_the_forecaster_for_the_blocks_own_candle_length(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = self.plan(tmp)
            plan.compact()
            seen: list[int] = []

            class Client:
                def forecast(
                    self, window: Any, interval_s: int, horizon: int, samples: int, seed: int
                ) -> Any:
                    seen.append(interval_s)
                    steps = [{"open": 1, "high": 2, "low": 1, "close": 1.5} for _ in range(horizon)]
                    return {"predicted": steps, "elapsed_ms": 1}

            cache = fp.ForecastCache(Path(tmp) / "c.sqlite3")
            self.addCleanup(cache.close)
            fp.execute(plan, Client(), cache, lambda *_: None, lambda: False)  # type: ignore[arg-type]
            self.assertEqual(set(seen), {60, 3600})


class TestBacktestEqualsLive(unittest.TestCase):
    """
    The same candles through the generated module with a table (backtest) and through it with an instant
    forecaster (live): the same block outputs at every trigger evaluation.
    """

    def test_the_slow_block_and_the_slow_profile_agree_at_every_evaluation(self) -> None:
        start = 20 * 60 + 10  # candle number of the first run bar
        stream = minute_bars(0, 30 * 60)
        graph = acceptance_graph(
            kr_slow={"lookback": 16, "every_n": 3},
            kr_base={"lookback": 16, "every_n": 5},
            poc={"rolling_bars": 5},
        )
        live_rig = Rig(graph, live=True)
        feed = InstantFeed()
        live = live_rig.strategy(feed)
        live._vp5.set_instrument(0.01, 2, HOUR)
        live_rig.run(live, stream, live_from=start)
        ih = live_rig.index_of("kr_h")

        with tempfile.TemporaryDirectory() as tmp:
            write_catalog(tmp, hour_bars(0, 30), stream)
            blocks = blocks_of(slow={"every_n": 3})
            slow_block = next(b for b in blocks if b.bar_type)
            start_ns = MIDNIGHT + start * MIN
            rows, first, _info = fp.read_block_series(
                tmp, slow_block, BASE_TYPE, MIN, start_ns, MIDNIGHT + 30 * HOUR, 16
            )
        open_times = [r[0] for r in rows[first:]]
        index_of = {t: first + k for k, t in enumerate(open_times)}
        made, _skipped = kronos_table.schedule(
            open_times,
            HOUR,
            3,
            lambda t: (
                index_of[t] >= 15 and fp.contiguous(rows[index_of[t] - 15 : index_of[t] + 1], HOUR)
            ),
        )
        # the backtest asks for exactly the candles the live strategy asked for
        self.assertEqual(made, [o for b, o, *_ in feed.log if b == ih])
        table_rows = []
        for t in made:
            window = rows[index_of[t] - 15 : index_of[t] + 1]
            table_rows.append((t, *InstantFeed.forecast(window, 6)))
            live_window = next(w for b, o, _n, w in feed.log if b == ih and o == t)
            self.assertEqual([tuple(x) for x in live_window], [tuple(x) for x in window], t)
        back_rig = Rig(graph, live=False)
        back = back_rig.strategy(kronos_table.TableFeed({ih: table_rows}), {})
        back._vp5.set_instrument(0.01, 2, HOUR)
        back_rig.run(back, stream)
        a, b = live_rig.rows(live), back_rig.rows(back)
        poc = f"o{live_rig.index_of('poc')}_poc"
        compared = 0
        for ts, row in a.items():
            if ts <= start_ns + MIN:
                continue
            for key in (
                f"o{ih}_close",
                f"o{ih}_high",
                f"o{ih}_low",
                f"o{ih}_pct",
                f"o{ih}_fresh",
                poc,
            ):
                self.assertEqual(row[key], b[ts][key], (ts, key))
            compared += 1
        self.assertGreater(compared, 500)


class TestSeededBacktestEqualsSeededLive(unittest.TestCase):
    """
    Review round 1: the same comparison with the history seeded from native 1-hour candles (what both a
    live start and the backtest runner do) and the table built by `build_plan` from the catalog.
    """

    START = 20 * 60 + 10

    def payload(self, cut: int, count: int) -> dict[str, Any]:
        rows = []
        for bar in hour_bars(cut - count, count):
            rows.append(
                (
                    int(bar.ts_event),
                    float(bar.open),
                    float(bar.high),
                    float(bar.low),
                    float(bar.close),
                    float(bar.volume),
                )
            )
        return {"slots": {2: {"cut_ns": MIDNIGHT + cut * HOUR, "bars": rows}}, "base": []}

    def seeded(self, strategy: Any, stream: list[Any]) -> None:
        strategy._vp5.set_instrument(0.01, 2, HOUR)
        plan = strategy.native_plan(MIDNIGHT + self.START * MIN)
        slot = plan["slots"][0]
        strategy.native_set(self.payload((slot["cut_ns"] - MIDNIGHT) // HOUR, slot["bars"]))
        strategy._native_prepare()
        assert strategy._native
        strategy._warm_feed(stream[: self.START])

    def test_the_table_of_build_plan_equals_the_live_feed(self) -> None:
        stream = minute_bars(0, 30 * 60)
        graph = acceptance_graph(
            kr_slow={"lookback": 16, "every_n": 2},
            kr_base={"lookback": 16, "every_n": 5},
            poc={"rolling_bars": 5},
        )
        live_rig = Rig(graph, live=True)
        feed = InstantFeed()
        live = live_rig.strategy(feed)
        self.seeded(live, stream)
        live_rig.ns["LIVE"][0] = True
        live._kr_warm_done()
        for bar in stream[self.START :]:
            live._process(bar, False)
        ih = live_rig.index_of("kr_h")

        start_ns = MIDNIGHT + self.START * MIN
        end_ns = MIDNIGHT + 30 * HOUR
        with tempfile.TemporaryDirectory() as tmp:
            write_catalog(tmp, hour_bars(0, 30), stream)
            blocks = blocks_of(slow={"every_n": 2})
            base_rows, run_first = fp.read_series(tmp, BASE_TYPE, MIN, start_ns, end_ns, 16)
            slow = next(b for b in blocks if b.bar_type)
            rows, first, _info = fp.read_block_series(
                tmp, slow, BASE_TYPE, MIN, start_ns, end_ns, 16
            )
        plan = fp.build_plan(
            series=base_rows,
            run_first=run_first,
            bar_type=BASE_TYPE,
            bar_ns=MIN,
            blocks=blocks,
            pin=PIN,
            cache=None,
            extra={HOUR_TYPE: (rows, first)},
        )
        for job in plan.jobs:
            window = plan.rows_of(job)[job.idx - 15 : job.idx + 1]
            plan.cached[job.key] = InstantFeed.forecast(window, plan.blocks[job.block].horizon)
        table = fp.table_of(plan)
        table_feed, every = kronos_table.parse(table)
        # the requests the live strategy made are the rows of the table, one for one
        self.assertEqual(
            [r[0] for r in table["nodes"][str(ih)]], [o for b, o, *_ in feed.log if b == ih]
        )
        back_rig = Rig(graph, live=False)
        back = back_rig.strategy(table_feed, {int(k): v for k, v in every.items()})
        self.seeded(back, stream)
        for bar in stream[self.START :]:
            back._process(bar, False)
        a, b = live_rig.rows(live), back_rig.rows(back)
        poc = f"o{live_rig.index_of('poc')}_poc"
        compared = 0
        for ts, row in a.items():
            if ts <= start_ns:
                continue
            for key in (f"o{ih}_close", f"o{ih}_high", f"o{ih}_low", f"o{ih}_fresh", poc):
                self.assertEqual(row[key], b[ts][key], (ts, key))
            compared += 1
        self.assertGreater(compared, 500)


if __name__ == "__main__":
    unittest.main()
