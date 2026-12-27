"""
Patch 5.3, the backtest side of the Kronos forecast block, on the real NautilusTrader BacktestEngine.

* The compiled Kronos goldens (`kronos_basic`, `kronos_defaults`, `kronos_mtf`) run over the deterministic
  fixture bars with a precomputed forecast table made by the STUB forecaster of `kronos_stub.py` (a pure
  function of the candles it is given) and must reproduce `expected.json`; a second run is identical.
* The schedule and the windows, observed on a real run: the strategy asks for a forecast only on the
  bars of its every-N-bars schedule, every window ENDS at the bar being processed (a forecast made at t
  never sees a bar after t), is `lookback` consecutive bars long, and `get` is asked once per bar.
* `TableFeed` returns only a forecast made on an EARLIER bar (the one-bar-later view a live run has),
  validates the untrusted table of a job and degrades with a warning: no table, a broken table.
* Hold / fresh: numbers are held for 2 x N bars, `fresh` for N, and no value after that.
* The history replay of a live start (`trade` False) makes no request per bar and ONE when it ends.
* A feed that raises changes nothing: the block just has no value.
"""

from __future__ import annotations

import ast
import json
import os
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from platform_worker import fixtures, kronos_table, runner

from .kronos_stub import BAR_NS, rows_of, table
from .test_golden_backtests import BAR_COUNT, digest, run_golden

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
NAMES = ("kronos_basic", "kronos_defaults", "kronos_mtf")
SETTINGS_DEFAULT_1M = 15  # the built-in "every N bars" of 1-MINUTE (node/runtime_settings.py)


def blocks_of(name: str) -> dict[int, dict[str, int]]:
    """
    The Kronos blocks of a golden module (its `KRONOS` constant) with the every-N-bars in force.
    """
    code = (GOLDEN / f"{name}.py").read_text()
    match = re.search(r"^KRONOS = (\{.*\})$", code, re.M)
    assert match, name
    out = {}
    for index, (lookback, horizon, samples, seed, every) in ast.literal_eval(
        match.group(1)
    ).items():
        out[index] = {
            "lookback": lookback,
            "horizon": horizon,
            "samples": samples,
            "seed": seed,
            "every": every or SETTINGS_DEFAULT_1M,
        }
    return out


def fixture_table(name: str) -> tuple[dict[str, Any], list[Any]]:
    instrument = fixtures.make_instrument()
    bars = fixtures.make_bars(instrument, BAR_COUNT)
    return table(rows_of(bars), blocks_of(name)), bars


class TestGoldens(unittest.TestCase):
    def test_goldens_match(self) -> None:
        update = os.environ.get("UPDATE_GOLDEN") == "1"
        for name in NAMES:
            with self.subTest(graph=name):
                forecasts, _ = fixture_table(name)
                result = run_golden(name, forecasts=forecasts)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["meta"]["kronos"]["used"], True)
                self.assertGreater(result["meta"]["kronos"]["forecasts"], 20)
                self.assertEqual(
                    [w for w in result["warnings"] if w["code"] == "kronos_forecasts_missing"], []
                )
                actual = digest(result)
                self.assertGreater(len(result["trades"]), 3, "the golden must actually trade")
                path = GOLDEN / f"{name}.expected.json"
                if update:
                    path.write_text(json.dumps(actual, indent=1) + "\n")
                self.assertTrue(path.exists(), f"missing {path}")
                self.assertEqual(json.loads(path.read_text()), json.loads(json.dumps(actual)))

    def test_a_rerun_is_identical(self) -> None:
        forecasts, _ = fixture_table("kronos_basic")
        first = digest(run_golden("kronos_basic", forecasts=forecasts))
        second = digest(run_golden("kronos_basic", forecasts=json.loads(json.dumps(forecasts))))
        self.assertEqual(first, second)

    def test_the_forecasts_decide_the_trades(self) -> None:
        """
        Same strategy and bars: a table that always forecasts a fall trades differently from the real
        one, and a run without forecasts does not trade at all.
        """
        forecasts, _ = fixture_table("kronos_basic")
        bearish = json.loads(json.dumps(forecasts))
        for rows in bearish["nodes"].values():
            for row in rows:
                row[2] = row[1] * 0.99  # close far below the base
                row[3], row[4] = row[1], row[2]
        base = run_golden("kronos_basic", forecasts=forecasts)
        low = run_golden("kronos_basic", forecasts=bearish)
        none = run_golden("kronos_basic")
        self.assertGreater(len(base["trades"]), 3)
        self.assertEqual(len(low["trades"]), 0)  # never above the price: it never buys
        self.assertEqual(len(none["trades"]), 0)


class TestMissingOrBrokenTable(unittest.TestCase):
    def test_no_table_warns_and_the_run_completes(self) -> None:
        result = run_golden("kronos_basic")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["trades"], [])
        warning = [w for w in result["warnings"] if w["code"] == "kronos_forecasts_missing"]
        self.assertEqual(len(warning), 1)
        self.assertFalse(result["meta"]["kronos"]["used"])

    def test_a_broken_table_warns_and_the_run_completes(self) -> None:
        forecasts, _ = fixture_table("kronos_basic")
        for broken in (
            {**forecasts, "version": 2},
            {**forecasts, "nodes": "x"},
            {**forecasts, "every": {"2": 0}},
            {
                **forecasts,
                "nodes": {"2": [[2, 1.0, 1.0, 1.0, 1.0, None], [1, 1.0, 1.0, 1.0, 1.0, None]]},
            },
            {**forecasts, "nodes": {"2": [[1, float("nan"), 1.0, 1.0, 1.0, None]]}},
            {**forecasts, "nodes": {"2": [[1, 1.0, 1.0, 1.0]]}},
        ):
            with self.subTest(table=str(broken)[:60]):
                result = run_golden("kronos_basic", forecasts=broken)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["trades"], [])
                self.assertTrue(
                    any(w["code"] == "kronos_forecasts_missing" for w in result["warnings"])
                )

    def test_a_strategy_without_kronos_blocks_is_untouched(self) -> None:
        forecasts, _ = fixture_table("kronos_basic")
        plain = run_golden("ema_cross")
        with_table = run_golden("ema_cross", forecasts=forecasts)
        self.assertEqual(digest(plain), digest(with_table))
        self.assertNotIn("kronos", with_table["meta"])


class TestTableFeed(unittest.TestCase):
    ROWS = [(100, 10.0, 11.0, 12.0, 9.0, None), (200, 10.5, 11.5, 12.5, 9.5, 0.2)]

    def feed(self) -> kronos_table.TableFeed:
        return kronos_table.TableFeed({2: list(self.ROWS)})

    def test_only_a_forecast_made_on_an_earlier_bar_is_returned(self) -> None:
        feed = self.feed()
        self.assertIsNone(feed.get(2, 100))  # made ON this bar: not yet
        self.assertIsNone(feed.get(2, 50))
        self.assertEqual(feed.get(2, 101), self.ROWS[0])
        self.assertEqual(feed.get(2, 200), self.ROWS[0])  # the one made at 200 is for later bars
        self.assertEqual(feed.get(2, 201), self.ROWS[1])
        self.assertEqual(feed.get(2, 10**18), self.ROWS[1])
        self.assertIsNone(feed.get(3, 10**18))  # unknown block

    def test_submit_and_problem_do_nothing(self) -> None:
        feed = self.feed()
        self.assertIsNone(feed.submit(2, 1, 64, 10, 1, 42, BAR_NS, []))
        self.assertIsNone(feed.problem())

    def test_the_schedule(self) -> None:
        open_times = [k * BAR_NS for k in range(7, 40)]
        fired = kronos_table.fire_bars(open_times, BAR_NS, 5)
        self.assertEqual(fired[0], 7 * BAR_NS)  # the first bar of the run
        self.assertEqual(fired[1:], [10 * BAR_NS + 5 * j * BAR_NS for j in range(6)])
        self.assertEqual(kronos_table.fire_bars(open_times[:3], BAR_NS, 1), open_times[:3])
        self.assertTrue(kronos_table.aligned(15 * BAR_NS, BAR_NS, 15))
        self.assertFalse(kronos_table.aligned(16 * BAR_NS, BAR_NS, 15))

    def test_schedule_is_the_strategys_rule(self) -> None:
        times = [k * BAR_NS for k in range(40)]
        # a full window from bar 12 on: the first forecast is the first such bar, then the aligned ones
        made, skipped = kronos_table.schedule(times, BAR_NS, 5, lambda t: t // BAR_NS >= 12)
        self.assertEqual(made[0], 12 * BAR_NS)
        self.assertEqual([t // BAR_NS for t in made[1:]], [15, 20, 25, 30, 35])
        self.assertEqual(skipped, 3)  # bars 0, 5 and 10 were scheduled but had no window
        made, skipped = kronos_table.schedule(times, BAR_NS, 5, lambda t: True)
        self.assertEqual((made[0], skipped), (0, 0))
        self.assertEqual(made, kronos_table.fire_bars(times, BAR_NS, 5))
        # a gap later: the aligned bars without a window are skipped, the schedule goes on
        made, skipped = kronos_table.schedule(times, BAR_NS, 5, lambda t: t // BAR_NS != 20)
        self.assertNotIn(20 * BAR_NS, made)
        self.assertEqual(skipped, 1)

    def test_parse_limits(self) -> None:
        good = {
            "version": 1,
            "every": {"2": 5},
            "nodes": {"2": [[1, 10.0, 11.0, 12.0, 9.0, None]]},
        }
        feed, every = kronos_table.parse(good)
        self.assertEqual(every, {2: 5})
        self.assertEqual(feed.count, 1)
        too_many = {
            **good,
            "nodes": {"2": [[k, 1.0, 1.0, 1.0, 1.0, None] for k in range(1, 20_002)]},
        }
        with self.assertRaises(ValueError):
            kronos_table.parse(too_many)
        with self.assertRaises(ValueError):
            kronos_table.parse({**good, "every": {"2": True}})
        with self.assertRaises(ValueError):
            kronos_table.parse({**good, "nodes": {"2": [[1, -1.0, 1.0, 1.0, 1.0, None]]}})


class RecordingFeed(kronos_table.TableFeed):
    """
    A TableFeed that remembers every call the strategy makes.
    """

    submits: list[tuple[Any, ...]] = []
    gets: list[tuple[int, int]] = []

    def submit(self, *args: Any) -> None:
        RecordingFeed.submits.append(args)

    def get(self, i: int, open_ns: int) -> Any:
        RecordingFeed.gets.append((i, open_ns))
        return super().get(i, open_ns)


class TestScheduleAndWindowsOnARealRun(unittest.TestCase):
    def run_recorded(
        self, name: str
    ) -> tuple[dict[int, dict[str, int]], list[tuple[Any, ...]], list[Any]]:
        forecasts, bars = fixture_table(name)
        RecordingFeed.submits, RecordingFeed.gets = [], []
        with mock.patch.object(kronos_table, "TableFeed", RecordingFeed):
            result = run_golden(name, forecasts=forecasts)
        self.assertEqual(result["status"], "completed")
        return blocks_of(name), list(RecordingFeed.submits), bars

    def test_windows_end_at_the_current_bar_and_nothing_later(self) -> None:
        blocks, submits, bars = self.run_recorded("kronos_basic")
        spec = blocks[2]
        opens = [int(b.ts_event) - BAR_NS for b in bars]
        self.assertGreater(len(submits), 20)
        for block, open_ns, lookback, horizon, samples, seed, bar_ns, window in submits:
            self.assertEqual(
                (block, lookback, horizon, samples, seed, bar_ns), (2, 64, 10, 2, 7, BAR_NS)
            )
            self.assertEqual(len(window), spec["lookback"])
            self.assertEqual(window[-1][0], open_ns)  # the newest candle IS the bar being processed
            self.assertTrue(all(w[0] <= open_ns for w in window))
            self.assertEqual(
                [w[0] for w in window], opens[opens.index(window[0][0]) :][: len(window)]
            )
            self.assertTrue(
                all(b[0] - a[0] == BAR_NS for a, b in zip(window, window[1:], strict=False))
            )

    def test_requests_follow_the_every_n_schedule(self) -> None:
        blocks, submits, bars = self.run_recorded("kronos_basic")
        every, lookback = blocks[2]["every"], blocks[2]["lookback"]
        opens = [int(b.ts_event) - BAR_NS for b in bars]
        full = opens[lookback - 1 :]  # bars with a full window
        expected = [full[0]] + [t for t in full[1:] if (t // BAR_NS) % every == 0]
        self.assertEqual([s[1] for s in submits], expected)

    def test_the_block_reads_one_forecast_per_bar_in_order(self) -> None:
        _, _, bars = self.run_recorded("kronos_basic")
        asked = [open_ns for i, open_ns in RecordingFeed.gets if i == 2]
        self.assertEqual(asked, [int(b.ts_event) - BAR_NS for b in bars])

    def test_multi_timeframe_graph_reads_the_base_series(self) -> None:
        blocks, submits, bars = self.run_recorded("kronos_mtf")
        spec = blocks[2]
        self.assertGreater(len(submits), 10)
        for _b, open_ns, _lb, _h, _s, _seed, bar_ns, window in submits:
            self.assertEqual(bar_ns, BAR_NS)  # 1-minute base bars, not the 5-minute trigger
            self.assertEqual(window[-1][0], open_ns)
            self.assertEqual(len(window), spec["lookback"])


def bar(k: int, price: float = 100.0) -> Any:
    ts = 1_700_000_000_000_000_000 + (k + 1) * BAR_NS
    return SimpleNamespace(
        ts_event=ts, open=price, high=price + 1, low=price - 1, close=price, volume=5.0
    )


def build_strategy(name: str = "kronos_basic") -> Any:
    module = runner.load_strategy_module((GOLDEN / f"{name}.py").read_text())
    return module.create_strategy("BTCUSDT-LINEAR.BYBIT", module.BAR_TYPE, {})


class TestHoldAndFresh(unittest.TestCase):
    """
    The numbers of one block over time, on the strategy object itself (no engine): forecast made on bar
    100, N = 5.
    """

    def setUp(self) -> None:
        self.strategy = build_strategy()
        made = bar(100).ts_event - BAR_NS
        self.made = made
        row = (made, 100.0, 101.0, 102.0, 99.0, 0.5)
        self.strategy.kronos_set(kronos_table.TableFeed({2: [row]}), {2: 5})

    def out(self, k: int) -> Any:
        return self.strategy._kr_out(2, bar(k), False)

    def test_not_usable_on_the_bar_it_was_made_on(self) -> None:
        self.assertIsNone(self.out(100))

    def test_fresh_for_n_bars_then_held_then_gone(self) -> None:
        for k in range(101, 106):  # age 1..5 = N
            got = self.out(k)
            self.assertEqual((got[0], got[1], got[2], got[4]), (101.0, 102.0, 99.0, 0.5), k)
            self.assertAlmostEqual(got[3], 1.0, msg=str(k))
            self.assertTrue(got[5], k)
        for k in range(106, 111):  # age 6..10 = 2N: held, no longer fresh
            got = self.out(k)
            self.assertEqual(got[0], 101.0, k)
            self.assertFalse(got[5], k)
        self.assertIsNone(self.out(111))  # older than 2N: no value
        self.assertIsNone(self.out(150))

    def test_a_single_sample_has_no_spread(self) -> None:
        strategy = build_strategy()
        made = bar(10).ts_event - BAR_NS
        strategy.kronos_set(
            kronos_table.TableFeed({2: [(made, 50.0, 55.0, 56.0, 49.0, None)]}), {2: 5}
        )
        got = strategy._kr_out(2, bar(11), False)
        self.assertIsNone(got[4])
        self.assertAlmostEqual(got[3], 10.0)  # pct against the base close

    def test_no_feed_means_no_value(self) -> None:
        strategy = build_strategy()
        self.assertIsNone(strategy._kr_out(2, bar(1), True))

    def test_a_failing_feed_never_raises(self) -> None:
        class Broken:
            def submit(self, *a: Any) -> None:
                raise RuntimeError("boom")

            def get(self, *a: Any) -> None:
                raise RuntimeError("boom")

            def problem(self) -> str | None:
                return None

        strategy = build_strategy()
        strategy.kronos_set(Broken(), {2: 5})
        for k in range(100):
            self.assertIsNone(strategy._kr_out(2, bar(k), True))
        self.assertGreaterEqual(strategy._kr_err, 100)  # counted, never raised

    def test_a_problem_text_never_raises(self) -> None:
        class Down:
            def submit(self, *a: Any) -> None:
                pass

            def get(self, *a: Any) -> None:
                return None

            def problem(self) -> str:
                return "the Kronos forecaster is not reachable"

        strategy = build_strategy()
        strategy.kronos_set(Down(), {2: 5})
        self.assertIsNone(
            strategy._kr_out(2, bar(1), True)
        )  # logging needs a registered strategy: swallowed


class TestHistoryReplay(unittest.TestCase):
    def test_history_makes_no_request_and_its_end_makes_one(self) -> None:
        strategy = build_strategy()  # lookback 64
        feed = RecordingFeed({})
        RecordingFeed.submits, RecordingFeed.gets = [], []
        strategy.kronos_set(feed, {2: 5})
        for k in range(200):  # the replayed history (trade False): fills the window only
            self.assertIsNone(strategy._kr_out(2, bar(k), False))
        self.assertEqual(RecordingFeed.submits, [])
        strategy._kr_warm_done()
        self.assertEqual(len(RecordingFeed.submits), 1)
        block, open_ns, lookback, _h, _s, _seed, bar_ns, window = RecordingFeed.submits[0]
        self.assertEqual((block, lookback, bar_ns), (2, 64, BAR_NS))
        self.assertEqual(open_ns, bar(199).ts_event - BAR_NS)  # the newest replayed bar
        self.assertEqual(window[-1][0], open_ns)
        # the first live bar does not ask again (the end of the history already did); the schedule resumes
        strategy._kr_out(2, bar(200), True)
        first_live = [s for s in RecordingFeed.submits if s[1] == bar(200).ts_event - BAR_NS]
        aligned = kronos_table.aligned(bar(200).ts_event - BAR_NS, BAR_NS, 5)
        self.assertEqual(len(first_live), 1 if aligned else 0)

    def test_a_gap_in_the_bars_blocks_the_request(self) -> None:
        strategy = build_strategy()
        feed = RecordingFeed({})
        RecordingFeed.submits, RecordingFeed.gets = [], []
        strategy.kronos_set(feed, {2: 1})
        for k in list(range(0, 30)) + list(range(31, 100)):  # bar 30 is missing
            strategy._kr_out(2, bar(k), True)
        sent = [s[1] for s in RecordingFeed.submits]
        self.assertTrue(sent)
        # no window may span the hole: the first request is 64 consecutive bars after it
        self.assertGreaterEqual(min(sent), bar(31 + 63).ts_event - BAR_NS)
        for s in RecordingFeed.submits:
            self.assertTrue(
                all(b[0] - a[0] == BAR_NS for a, b in zip(s[7], s[7][1:], strict=False))
            )


if __name__ == "__main__":
    unittest.main()
