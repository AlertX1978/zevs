"""
Patch D68: the measured cost of a forecast is a running mean that stays between the samples, and a stored
figure that cannot be believed is ignored and replaced.

On main the batch route (D61) folded thousands of forecasts at once with a weight of count / 200, which
flipped and multiplied the mean on every large preparation (an absurd figure per forecast is possible, and then every
backtest that needs new forecasts is refused).
"""

from __future__ import annotations

import math
import random
import tempfile
import unittest
from pathlib import Path
from typing import Any

from platform_api import forecast_prep as fp
from platform_api import forecaster_client as fc

from .test_d61_engines import fast_info
from .test_kronos_prep import BAR_NS, BAR_TYPE, block

CONFIG = "128/10/1@fast/batch"
# SQLite turns a NaN into NULL (refused by the column), so a stored NaN cannot exist: `usable_cost` covers it
BAD_VALUES = [1.5e30, -5.0, 0.0, math.inf, -math.inf, 3601.0]


class CostCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = fp.ForecastCache(Path(self.tmp.name) / "cache.sqlite3")
        self.addCleanup(self.cache.close)

    def stored(self, config: str = CONFIG) -> tuple[int, float] | None:
        row = self.cache._conn.execute(
            "SELECT n, mean FROM costs WHERE config=?", (config,)
        ).fetchone()
        return (int(row[0]), float(row[1])) if row else None

    def put_raw(self, mean: float, n: int = 200, config: str = CONFIG) -> None:
        self.cache._conn.execute(
            "INSERT INTO costs (config, n, mean) VALUES (?,?,?) "
            "ON CONFLICT(config) DO UPDATE SET n=excluded.n, mean=excluded.mean",
            (config, n, mean),
        )


class TestRunningMean(CostCase):
    def test_the_reported_sequence_stays_between_the_samples(self) -> None:
        samples = [0.04, 0.06, 0.05, 0.045, 0.055, 0.06, 0.04]
        for i, sec in enumerate(samples):
            self.cache.record_cost(CONFIG, sec, 3000)
            mean = self.cache.cost(CONFIG)
            assert mean is not None
            self.assertGreaterEqual(mean, min(samples[: i + 1]) - 1e-12)
            self.assertLessEqual(mean, max(samples[: i + 1]) + 1e-12)
        self.assertAlmostEqual(self.cache.cost(CONFIG) or 0.0, samples[-1])

    def test_a_batch_of_200_or_more_replaces_the_mean(self) -> None:
        for count in (200, 201, 3000):
            self.cache.record_cost(CONFIG, 0.5, 1)
            self.cache.record_cost(CONFIG, 0.07, count)
            self.assertAlmostEqual(self.cache.cost(CONFIG) or 0.0, 0.07)
            self.assertEqual(self.stored(), (200, self.stored()[1]))  # type: ignore[index]

    def test_mixed_counts_give_the_weighted_mean(self) -> None:
        self.cache.record_cost(CONFIG, 1.0, 1)  # n=1, mean=1
        self.cache.record_cost(CONFIG, 2.0, 1)  # n=2, mean=1.5
        self.assertAlmostEqual(self.cache.cost(CONFIG) or 0.0, 1.5)
        self.cache.record_cost(CONFIG, 3.0, 50)  # n=52, weight 50/52
        self.assertAlmostEqual(self.cache.cost(CONFIG) or 0.0, 1.5 + 1.5 * 50 / 52)
        self.assertEqual(self.stored()[0], 52)  # type: ignore[index]
        self.cache.record_cost(CONFIG, 9.0, 3000)
        self.assertAlmostEqual(self.cache.cost(CONFIG) or 0.0, 9.0)

    def test_a_count_of_zero_or_less_counts_as_one(self) -> None:
        for count in (0, -7):
            self.cache.record_cost("a", 1.0, 1)
            self.cache.record_cost("a", 3.0, count)
            self.assertAlmostEqual(self.cache.cost("a") or 0.0, 2.0)
            self.cache._conn.execute("DELETE FROM costs")

    def test_random_sequences_stay_inside_the_samples(self) -> None:
        rng = random.Random(68)
        for _ in range(300):
            self.cache._conn.execute("DELETE FROM costs")
            seen: list[float] = []
            for _ in range(rng.randint(1, 25)):
                sec = rng.uniform(0.001, 5.0)
                count = rng.choice([1, 1, 2, 7, 50, 199, 200, 201, 1000, 3000, 0, -3])
                self.cache.record_cost(CONFIG, sec, count)
                seen.append(sec)
                mean = self.cache.cost(CONFIG)
                assert mean is not None
                self.assertGreaterEqual(mean, min(seen) - 1e-9)
                self.assertLessEqual(mean, max(seen) + 1e-9)


class TestBadStoredValues(CostCase):
    def test_usable_cost_refuses_nan_and_the_other_bad_values(self) -> None:
        for bad in (*BAD_VALUES, math.nan, None, "x"):
            self.assertFalse(fp.usable_cost(bad))
        for good in (1e-6, 0.05, 3600.0):
            self.assertTrue(fp.usable_cost(good))

    def test_cost_gives_none_for_a_value_that_cannot_be_believed(self) -> None:
        for bad in BAD_VALUES:
            with self.subTest(bad=bad):
                self.put_raw(bad)
                self.assertIsNone(self.cache.cost(CONFIG))

    def test_a_good_value_up_to_the_limit_is_kept(self) -> None:
        self.put_raw(fp.MAX_COST_SECONDS)
        self.assertEqual(self.cache.cost(CONFIG), fp.MAX_COST_SECONDS)
        self.put_raw(0.05)
        self.assertEqual(self.cache.cost(CONFIG), 0.05)

    def test_seconds_each_falls_back_to_the_estimate(self) -> None:
        blk = block(lookback=128, horizon=10, samples=1)
        for bad in BAD_VALUES:
            with self.subTest(bad=bad):
                self.put_raw(bad)
                each, source = fp.seconds_each(blk, self.cache, "fast", 6)
                self.assertEqual(source, "estimated")
                self.assertTrue(math.isfinite(each) and 0 < each < 10)
        self.put_raw(0.05)
        self.assertEqual(fp.seconds_each(blk, self.cache, "fast", 6), (0.05, "measured"))

    def test_a_run_that_needs_thousands_of_forecasts_is_allowed_and_quotes_a_sane_time(
        self,
    ) -> None:
        blk = block(lookback=128, horizon=10, samples=1)
        jobs = [fp.Job(f"k{i}", 0, i, i * BAR_NS) for i in range(3000)]
        plan = fp.Plan([blk], BAR_TYPE, BAR_NS, fc.model_pin(fast_info()), [], jobs)
        forecaster: dict[str, Any] = {"reachable": True, "engine": "fast", "batch_workers": 6}
        for bad in BAD_VALUES:
            with self.subTest(bad=bad):
                self.put_raw(bad)
                doc = fp.assess(plan, self.cache, forecaster)
                self.assertNotIn("refuse", doc)
                self.assertEqual(doc["blocks"][0]["seconds_each_source"], "estimated")
                self.assertTrue(math.isfinite(doc["est_seconds"]))

    def test_the_next_record_replaces_a_bad_value_with_the_new_sample(self) -> None:
        for bad in BAD_VALUES:
            with self.subTest(bad=bad):
                self.put_raw(bad, n=200)
                self.cache.record_cost(CONFIG, 0.05, 3000)
                self.assertEqual(self.stored(), (200, 0.05))
                self.put_raw(bad, n=200)
                self.cache.record_cost(CONFIG, 0.06, 30)
                self.assertEqual(self.stored(), (30, 0.06))
                self.assertEqual(self.cache.cost(CONFIG), 0.06)

    def test_the_hours_in_a_refusal_are_never_absurd(self) -> None:
        self.assertEqual(fp.fmt_duration(math.inf), "an unknown time")
        self.assertEqual(fp.fmt_duration(math.nan), "an unknown time")
        refuse = fp.refusal(10, 7 * 3600.0, [block()], BAR_NS)
        assert refuse is not None
        self.assertIn("7.0 h", refuse["message"])


class TestBadInputs(CostCase):
    def test_a_seconds_value_that_is_not_a_time_changes_nothing(self) -> None:
        self.cache.record_cost(CONFIG, 0.05, 10)
        before = self.stored()
        for bad in (math.nan, math.inf, -math.inf, 0.0, -1.0, fp.MAX_COST_SECONDS + 1):
            self.cache.record_cost(CONFIG, bad, 3000)
            self.assertEqual(self.stored(), before)
        self.cache.record_cost("other", math.nan, 5)
        self.assertIsNone(self.stored("other"))


class TestPurgeOnOpen(CostCase):
    def test_the_batch_rows_are_dropped_once_and_the_others_stay(self) -> None:
        path = Path(self.tmp.name) / "again.sqlite3"
        first = fp.ForecastCache(path)
        first._conn.execute("INSERT INTO costs VALUES ('128/10/1@fast/batch', 200, 452.9)")
        first._conn.execute("INSERT INTO costs VALUES ('128/10/1@fast', 5, 0.3)")
        first._conn.execute("INSERT INTO costs VALUES ('128/10/1', 5, 0.38)")
        first._conn.execute("DELETE FROM meta WHERE k='costs_reset'")  # as a file from before D68
        first.close()
        second = fp.ForecastCache(path)
        self.addCleanup(second.close)
        self.assertIsNone(second.cost("128/10/1@fast/batch"))
        self.assertEqual(second.cost("128/10/1@fast"), 0.3)
        self.assertEqual(second.cost("128/10/1"), 0.38)
        row = second._conn.execute("SELECT v FROM meta WHERE k='costs_reset'").fetchone()
        self.assertEqual(row[0], "d68")
        second.record_cost("128/10/1@fast/batch", 0.05, 3000)
        second.close()
        third = fp.ForecastCache(path)
        self.addCleanup(third.close)
        self.assertEqual(third.cost("128/10/1@fast/batch"), 0.05)  # not purged a second time


class TestPlausibleBand(CostCase):
    def jobs_plan(self, count: int = 3000) -> fp.Plan:
        blk = block(lookback=128, horizon=10, samples=1)
        jobs = [fp.Job(f"k{i}", 0, i, i * BAR_NS) for i in range(count)]
        return fp.Plan([blk], BAR_TYPE, BAR_NS, fc.model_pin(fast_info()), [], jobs)

    def test_a_wrong_figure_that_looks_fine_is_not_believed(self) -> None:
        forecaster: dict[str, Any] = {"reachable": True, "engine": "fast", "batch_workers": 6}
        for wrong in (452.9, 22.0, 5.0, 3.0, 1e-9):
            with self.subTest(wrong=wrong):
                self.put_raw(wrong)
                doc = fp.assess(self.jobs_plan(), self.cache, forecaster)
                self.assertNotIn("refuse", doc)
                self.assertEqual(doc["blocks"][0]["seconds_each_source"], "estimated")
                self.assertTrue(math.isfinite(doc["est_seconds"]))
                # the ignored figure is shown, not lost
                self.assertEqual(doc["blocks"][0]["seconds_measured_ignored"], wrong)

    def test_one_second_is_believed_and_the_run_is_not_refused(self) -> None:
        forecaster: dict[str, Any] = {"reachable": True, "engine": "fast", "batch_workers": 6}
        self.put_raw(1.0)
        doc = fp.assess(self.jobs_plan(), self.cache, forecaster)
        self.assertNotIn("refuse", doc)
        self.assertEqual(doc["blocks"][0]["seconds_each_source"], "measured")
        self.assertNotIn("seconds_measured_ignored", doc["blocks"][0])

    def test_a_heavy_sixteen_sample_figure_is_believed(self) -> None:
        heavy = block(lookback=480, horizon=24, samples=16)
        self.put_raw(30.0, config="480/24/16@fast/batch")
        self.assertEqual(fp.seconds_each(heavy, self.cache, "fast", 6), (30.0, "measured"))
        jobs = [fp.Job(f"k{i}", 0, i, i * BAR_NS) for i in range(5000)]
        plan = fp.Plan([heavy], BAR_TYPE, BAR_NS, fc.model_pin(fast_info()), [], jobs)
        forecaster: dict[str, Any] = {"reachable": True, "engine": "fast", "batch_workers": 6}
        doc = fp.assess(plan, self.cache, forecaster)
        self.assertEqual(doc["refuse"]["code"], "kronos_too_many_forecasts")

    def test_a_real_figure_is_still_measured(self) -> None:
        self.put_raw(0.05)
        forecaster: dict[str, Any] = {"reachable": True, "engine": "fast", "batch_workers": 6}
        doc = fp.assess(self.jobs_plan(), self.cache, forecaster)
        self.assertEqual(doc["blocks"][0]["seconds_each_source"], "measured")
        self.assertEqual(doc["blocks"][0]["seconds_each"], 0.05)

    def test_the_band_holds_on_both_sides(self) -> None:
        blk = block(lookback=128, horizon=10, samples=1)
        est = fp.seconds_each(blk, None, "fast", 6)[0]
        for value, source in (
            (est * 29.0, "measured"),
            (est / 9.0, "measured"),
            (est * 31.0, "estimated"),
            (est / 11.0, "estimated"),
        ):
            self.put_raw(value)
            self.assertEqual(fp.seconds_each(blk, self.cache, "fast", 6)[1], source)


class TestBatchCaller(CostCase):
    def test_each_block_records_its_own_share_round_after_round(self) -> None:
        block_a = block(lookback=128, horizon=10, samples=1)
        block_b = block(lookback=512, horizon=30, samples=4)
        plan_jobs = [fp.Job(f"a{i}", 0, i, i) for i in range(4000)] + [
            fp.Job(f"b{i}", 1, i, i) for i in range(369)
        ]
        plan = fp.Plan(
            [block_a, block_b], BAR_TYPE, BAR_NS, fc.model_pin(fast_info()), [], plan_jobs
        )
        wa = fc.estimate_seconds(128, 10, 1, "fast")
        wb = fc.estimate_seconds(512, 30, 4, "fast")
        wall = 0.2 * (4000 * wa + 369 * wb)
        for _ in range(5):
            fp._record_batch_cost(plan, self.cache, wall, plan_jobs)
            self.assertAlmostEqual(
                self.cache.cost(fp.cost_config(block_a, "fast", 1)) or 0.0, 0.2 * wa
            )
            self.assertAlmostEqual(
                self.cache.cost(fp.cost_config(block_b, "fast", 1)) or 0.0, 0.2 * wb
            )
        fp._record_batch_cost(plan, self.cache, wall * 2, plan_jobs)  # the machine got slower
        for blk, w in ((block_a, wa), (block_b, wb)):
            mean = self.cache.cost(fp.cost_config(blk, "fast", 1)) or 0.0
            self.assertGreaterEqual(mean, 0.2 * w - 1e-9)
            self.assertLessEqual(mean, 0.4 * w + 1e-9)

    def test_a_block_counts_only_its_own_forecasts(self) -> None:
        block_a = block(lookback=128, horizon=10, samples=1)
        block_b = block(lookback=512, horizon=30, samples=4)
        jobs = [fp.Job("a", 0, 0, 0), fp.Job("b", 1, 0, 0)]
        plan = fp.Plan([block_a, block_b], BAR_TYPE, BAR_NS, fc.model_pin(fast_info()), [], jobs)
        fp._record_batch_cost(plan, self.cache, 1.0, jobs)
        self.assertEqual(self.stored(fp.cost_config(block_a, "fast", 1))[0], 1)  # type: ignore[index]
        self.assertEqual(self.stored(fp.cost_config(block_b, "fast", 1))[0], 1)  # type: ignore[index]


class TestHandEditedCount(CostCase):
    def test_a_count_column_that_is_text_does_not_fail_a_record(self) -> None:
        for bad in ("abc", "inf", ""):
            with self.subTest(bad=bad):
                self.put_raw(0.05, n=bad)  # type: ignore[arg-type]
                self.cache.record_cost(CONFIG, 0.06, 10)
                self.assertEqual(self.stored()[0], 10)  # type: ignore[index]


if __name__ == "__main__":
    unittest.main()
