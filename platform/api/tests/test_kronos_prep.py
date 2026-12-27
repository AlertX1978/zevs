"""
Patch 5.3, the API's side of the Kronos block: the forecaster client, the disk cache and its keys, the
plan of a backtest's forecasts (schedule, windows, look-ahead), their execution against a STUB forecaster
on a loopback port, the pre-flight caps and the failure modes (forecaster off / dying / busy /
rejecting). Unit tests never need the real forecaster, torch or the network.
"""

from __future__ import annotations

import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from platform_api import forecast_prep as fp
from platform_api import forecaster_client as fc
from platform_api import runtime_settings
from platform_api.compiler import registry
from platform_worker import fixtures, kronos_table
from platform_worker.tests import kronos_stub

from .forecaster_stub import INFO, StubForecaster

BAR_NS = 60_000_000_000
BAR_TYPE = "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"
PIN = fc.model_pin(INFO)


def make_rows(count: int = 400) -> list[fp.Row]:
    return kronos_stub.rows_of(fixtures.make_bars(fixtures.make_instrument(), count))


def block(**kw: Any) -> fp.Block:
    base = {
        "index": 2,
        "node_id": "kr",
        "lookback": 64,
        "horizon": 10,
        "samples": 1,
        "seed": 42,
        "every": 5,
        "every_source": "node",
    }
    return fp.Block(**{**base, **kw})


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = StubForecaster()
        self.addCleanup(self.stub.close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = fp.ForecastCache(Path(self.tmp.name) / "cache.sqlite3")
        self.addCleanup(self.cache.close)
        self.client = fc.ForecasterClient(self.stub.url, timeout_s=10)

    def plan(
        self,
        blocks: list[fp.Block] | None = None,
        rows: list[fp.Row] | None = None,
        run_first: int = 100,
    ) -> fp.Plan:
        return fp.build_plan(
            series=rows or make_rows(),
            run_first=run_first,
            bar_type=BAR_TYPE,
            bar_ns=BAR_NS,
            blocks=blocks or [block()],
            pin=PIN,
            cache=self.cache,
        )

    def execute(self, plan: fp.Plan, **kw: Any) -> dict[str, Any]:
        return fp.execute(
            plan,
            self.client,
            self.cache,
            kw.pop("progress", lambda d, t: None),
            kw.pop("cancelled", lambda: False),
            sleep=kw.pop("sleep", lambda s: None),
        )


class TestClient(Base):
    def test_health_of_a_running_service(self) -> None:
        got = self.client.health()
        self.assertTrue(got["reachable"])
        self.assertEqual(got["model"], "NeoQuasar/Kronos-small@" + INFO["revision"])

    def test_health_when_the_service_is_loading_or_gone(self) -> None:
        self.stub.down = True
        self.assertFalse(self.client.health()["reachable"])
        self.stub.down = False
        port = self.stub.url.rsplit(":", 1)[1]
        self.stub.close()
        gone = fc.ForecasterClient(f"http://127.0.0.1:{port}").health(timeout=1)
        self.assertFalse(gone["reachable"])
        self.assertIn("not reachable", gone["message"])
        self.assertFalse(fc.ForecasterClient("").health()["configured"])

    def test_the_token_is_sent_and_checked(self) -> None:
        guarded = StubForecaster(token="s3cret")
        self.addCleanup(guarded.close)
        with self.assertRaises(fc.ForecasterError) as ctx:
            fc.ForecasterClient(guarded.url).info()
        self.assertEqual(ctx.exception.kind, "auth")
        self.assertEqual(fc.ForecasterClient(guarded.url, "s3cret").info()["model"], INFO["model"])
        # a healthy service whose /info refuses us is still reachable
        self.assertTrue(fc.ForecasterClient(guarded.url, "wrong").health()["reachable"])

    def test_forecast_shape_and_errors(self) -> None:
        rows = make_rows(80)[:64]
        answer = self.client.forecast(rows, 60, 10, 2, 7)
        self.assertEqual(len(answer["predicted"]), 10)
        sent = self.stub.requests[-1]
        self.assertEqual(
            (sent["interval_seconds"], sent["pred_len"], sent["sample_count"], sent["seed"]),
            (60, 10, 2, 7),
        )
        self.assertEqual(sent["candles"][0]["ts"], rows[0][0] // 10**9)  # the bar OPEN, seconds
        self.assertEqual((sent["T"], sent["top_p"], sent["top_k"]), (1.0, 0.9, 0))
        self.stub.busy = 1
        with self.assertRaises(fc.ForecasterError) as ctx:
            self.client.forecast(rows, 60, 10, 1, 7)
        self.assertEqual(ctx.exception.kind, "busy")
        self.stub.reject = True
        with self.assertRaises(fc.ForecasterError) as ctx:
            self.client.forecast(rows, 60, 10, 1, 7)
        self.assertEqual(ctx.exception.kind, "rejected")
        self.stub.reject, self.stub.bad_answer = False, True
        with self.assertRaises(fc.ForecasterError) as ctx:
            self.client.forecast(rows, 60, 10, 1, 7)
        self.assertEqual(ctx.exception.kind, "bad_response")

    def test_url_rules(self) -> None:
        for bad in ("ftp://forecaster:8090", "http://user:pw@forecaster:8090", "forecaster:8090"):
            with self.assertRaises(ValueError):
                fc.ForecasterClient(bad)

    def test_summarize(self) -> None:
        rows = make_rows(80)[:64]
        one = fc.summarize(self.client.forecast(rows, 60, 10, 1, 7))
        self.assertIsNone(one[3])
        many = fc.summarize(self.client.forecast(rows, 60, 10, 4, 7))
        self.assertGreater(many[3], 0)
        self.assertGreaterEqual(many[1], many[0] * 0.999)  # the highest high over the horizon
        for broken in (
            {},
            {"predicted": []},
            {"predicted": [{"close": float("nan"), "high": 1, "low": 1}]},
        ):
            with self.assertRaises(fc.ForecasterError):
                fc.summarize(broken)

    def test_the_cost_model_follows_the_benchmark(self) -> None:
        self.assertAlmostEqual(fc.estimate_seconds(400, 30, 1), 3.27, places=2)
        self.assertTrue(0.3 < fc.estimate_seconds(128, 10, 1) < 0.5)
        self.assertAlmostEqual(fc.estimate_seconds(400, 30, 4) / 3.27, 3.1, delta=0.2)
        self.assertAlmostEqual(fc.estimate_seconds(400, 30, 16) / 3.27, 11.5, delta=0.5)


class TestCache(Base):
    ROW = (100.0, 101.0, 102.0, 99.0, None)

    def test_put_and_get(self) -> None:
        self.cache.put("k1", self.ROW, 5.0)
        self.cache.put("k2", (1.0, 2.0, 3.0, 0.5, 0.25))
        got = self.cache.get_many(["k1", "k2", "missing"])
        self.assertEqual(got, {"k1": self.ROW, "k2": (1.0, 2.0, 3.0, 0.5, 0.25)})

    def test_the_first_result_is_kept(self) -> None:
        self.cache.put("k", self.ROW)
        self.cache.put("k", (1.0, 1.0, 1.0, 1.0, None))
        self.assertEqual(self.cache.get_many(["k"])["k"], self.ROW)

    def test_survives_a_reopen_and_prunes_the_oldest(self) -> None:
        for n in range(10):
            self.cache.put(f"k{n}", self.ROW)
        self.cache.close()
        again = fp.ForecastCache(Path(self.tmp.name) / "cache.sqlite3")
        self.addCleanup(again.close)
        self.assertEqual(again.count(), 10)
        self.assertEqual(again.prune(keep=4), 6)
        self.assertEqual(again.count(), 4)

    def test_costs_and_the_pin(self) -> None:
        self.assertIsNone(self.cache.cost("64/10/1"))
        self.cache.record_cost("64/10/1", 2.0)
        self.cache.record_cost("64/10/1", 4.0)
        self.assertAlmostEqual(self.cache.cost("64/10/1"), 3.0)
        self.assertIsNone(self.cache.last_pin())
        self.cache.remember_pin(PIN)
        self.assertEqual(self.cache.last_pin(), PIN)


class TestKeys(Base):
    def key(self, **kw: Any) -> str:
        parts = {"pin": PIN, "bar_type": BAR_TYPE, "open_ns": 5 * BAR_NS, "digest": "d", **kw}
        b = block(
            **{k: parts.pop(k) for k in ("lookback", "horizon", "samples", "seed") if k in parts}
        )
        return fp.make_key(parts["pin"], parts["bar_type"], b, parts["open_ns"], parts["digest"])

    def test_every_ingredient_changes_the_key(self) -> None:
        base = self.key()
        self.assertEqual(base, self.key())
        changes = {
            "bar type": {"bar_type": BAR_TYPE.replace("BTC", "ETH")},
            "bar time": {"open_ns": 6 * BAR_NS},
            "lookback": {"lookback": 65},
            "horizon": {"horizon": 11},
            "samples": {"samples": 2},
            "seed": {"seed": 43},
            "candles": {"digest": "e"},
            "model revision": {"pin": {**PIN, "revision": "0" * 40}},
            "tokenizer revision": {"pin": {**PIN, "tokenizer_revision": "1" * 40}},
            "kronos commit": {"pin": {**PIN, "kronos_commit": "2" * 40}},
            "torch": {"pin": {**PIN, "torch_version": "9.9"}},
            "forecaster code version": {"pin": {**PIN, "code_version": "9.9"}},
        }
        for what, change in changes.items():
            with self.subTest(what):
                self.assertNotEqual(self.key(**change), base)

    def test_the_pin_holds_the_code_version(self) -> None:
        self.assertEqual(PIN["code_version"], fc.FORECASTER_CODE_VERSION)
        self.assertEqual(PIN["revision"], INFO["revision"])

    def test_the_candles_are_part_of_the_key(self) -> None:
        rows = make_rows()
        a = self.plan(rows=rows)
        changed = list(rows)
        changed[150] = (*changed[150][:4], changed[150][4] + 1.0, changed[150][5])
        b = self.plan(rows=changed)
        keys_a = {j.open_ns: j.key for j in a.jobs}
        keys_b = {j.open_ns: j.key for j in b.jobs}
        touched = [t for t in keys_a if keys_a[t] != keys_b[t]]
        self.assertTrue(touched)  # the windows that contain the changed candle
        for t in touched:
            self.assertTrue(rows[150][0] - 64 * BAR_NS < t <= rows[150][0] + 64 * BAR_NS)
        self.assertEqual(len(keys_a), len(keys_b))


class TestPlan(Base):
    def test_the_schedule_and_the_windows(self) -> None:
        rows = make_rows()
        plan = self.plan(rows=rows)
        run = [r[0] for r in rows[100:]]
        rows_by_time = {r[0]: i for i, r in enumerate(rows)}
        expected, _ = kronos_table.schedule(run, BAR_NS, 5, lambda t: rows_by_time[t] + 1 >= 64)
        self.assertEqual([j.open_ns for j in plan.jobs], expected)
        self.assertEqual(expected[0], rows[100][0])  # the first bar of the run
        for job in plan.jobs[1:]:
            self.assertEqual((job.open_ns // BAR_NS) % 5, 0)

    def test_a_forecast_never_sees_a_later_bar(self) -> None:
        rows = make_rows()
        plan = self.plan(rows=rows)
        self.assertTrue(plan.jobs)
        for job in plan.jobs:
            window = plan.series[job.idx - 63 : job.idx + 1]
            self.assertEqual(len(window), 64)
            self.assertEqual(window[-1][0], job.open_ns)  # the newest candle is the forecast bar
            self.assertEqual(max(r[0] for r in window), job.open_ns)
            self.assertTrue(
                all(b[0] - a[0] == BAR_NS for a, b in zip(window, window[1:], strict=False))
            )
        # and what the forecaster is SENT is exactly that window: poison the future and compare
        poisoned = list(rows)
        for k in range(130, len(rows)):
            poisoned[k] = (poisoned[k][0], 1.0, 2.0, 0.5, 1.5, 9.0)
        a = self.plan(rows=rows)
        b = self.plan(rows=poisoned)
        early = [j for j in a.jobs if j.idx < 130]
        self.assertTrue(early)
        by_time = {j.open_ns: j.key for j in b.jobs}
        for job in early:
            self.assertEqual(by_time[job.open_ns], job.key)  # same candles in, same key out

    def test_too_little_history_before_the_run_skips_the_first_forecasts(self) -> None:
        plan = self.plan(run_first=10)  # only 10 bars before the run, lookback 64
        self.assertGreater(plan.skipped[2], 0)
        self.assertTrue(all(j.idx >= 63 for j in plan.jobs))

    def test_a_gap_in_the_bars_skips_every_window_that_spans_it(self) -> None:
        rows = make_rows()
        gapped = rows[:200] + rows[201:]  # one bar missing
        plan = self.plan(rows=gapped)
        hole = rows[200][0]
        for job in plan.jobs:
            window = plan.series[job.idx - 63 : job.idx + 1]
            self.assertFalse(window[0][0] < hole < window[-1][0])
        self.assertGreater(plan.skipped[2], 0)

    def test_the_cache_is_consulted(self) -> None:
        plan = self.plan()
        self.assertEqual(plan.cached, {})
        self.cache.put(plan.jobs[0].key, (1.0, 2.0, 3.0, 0.5, None))
        again = self.plan()
        self.assertEqual(list(again.cached), [plan.jobs[0].key])
        self.assertEqual(len(again.missing()), len(plan.jobs) - 1)

    def test_blocks_resolve_their_every_n(self) -> None:
        rows = [
            {
                "node_id": "a",
                "index": 2,
                "lookback": 64,
                "horizon": 10,
                "samples": 1,
                "seed": 1,
                "every_n": 0,
            },
            {
                "node_id": "b",
                "index": 5,
                "lookback": 64,
                "horizon": 10,
                "samples": 1,
                "seed": 1,
                "every_n": 7,
            },
        ]
        doc = {"forecast": {"every_n": {"1-MINUTE": 20}}}
        got = fp.resolve_blocks(rows, doc, "1-MINUTE")
        self.assertEqual([(b.every, b.every_source) for b in got], [(20, "settings"), (7, "node")])
        got = fp.resolve_blocks(rows, None, "1-MINUTE")
        self.assertEqual(got[0].every, 15)  # the built-in default of 1-MINUTE

    def test_estimate_without_reading_the_catalog(self) -> None:
        n = fp.estimate_count(0, 30 * 86400 * 10**9, BAR_NS, 15)
        self.assertEqual(n, 2881)


class TestExecute(Base):
    def test_computes_caches_and_the_second_run_asks_nothing(self) -> None:
        plan = self.plan()
        table = self.execute(plan)
        self.assertEqual(len(self.stub.requests), len(plan.jobs))
        self.assertEqual(table["meta"]["computed"], len(plan.jobs))
        self.assertEqual(self.cache.count(), len(plan.jobs))
        # the second run: a pure cache read, the same table
        before = len(self.stub.requests)
        again = self.execute(self.plan())
        self.assertEqual(len(self.stub.requests), before)
        self.assertEqual(again["meta"]["computed"], 0)
        self.assertEqual(again["nodes"], table["nodes"])
        self.assertEqual(again["every"], table["every"])

    def test_the_table_is_what_the_sandbox_accepts(self) -> None:
        table = self.execute(self.plan())
        feed, every = kronos_table.parse(json.loads(json.dumps(table)))
        self.assertEqual(every, {2: 5})
        self.assertEqual(feed.count, len(table["nodes"]["2"]))
        row = table["nodes"]["2"][0]
        self.assertEqual(len(row), 6)
        self.assertLess(row[0], row[0] + 1)

    def test_every_request_holds_the_window_that_ends_at_the_bar(self) -> None:
        plan = self.plan()
        self.execute(plan)
        for job, sent in zip(plan.jobs, self.stub.requests, strict=True):
            expected = [r[0] // 10**9 for r in plan.series[job.idx - 63 : job.idx + 1]]
            self.assertEqual([c["ts"] for c in sent["candles"]], expected)
            self.assertEqual(sent["candles"][-1]["ts"], job.open_ns // 10**9)
            self.assertEqual((sent["pred_len"], sent["sample_count"], sent["seed"]), (10, 1, 42))

    def test_the_forecast_is_deterministic_for_the_same_candles(self) -> None:
        a = self.execute(self.plan())
        other = fp.ForecastCache(Path(self.tmp.name) / "other.sqlite3")
        self.addCleanup(other.close)
        b = fp.execute(self.plan(), self.client, other, lambda d, t: None, lambda: False)
        self.assertEqual(a["nodes"], b["nodes"])

    def test_busy_answers_are_retried(self) -> None:
        self.stub.busy = 3
        sleeps: list[float] = []
        plan = self.plan()
        table = self.execute(plan, sleep=sleeps.append)
        self.assertEqual(sleeps, [fp.BUSY_WAIT_S] * 3)
        self.assertEqual(len(table["nodes"]["2"]), len(plan.jobs))

    def test_a_forecaster_that_dies_keeps_what_it_finished(self) -> None:
        plan = self.plan()
        state = {"n": 0}

        def progress(done: int, total: int) -> None:
            state["n"] = done
            if done == 3:
                self.stub.close()  # the service disappears after three forecasts

        with self.assertRaises(fp.PrepError) as ctx:
            self.execute(plan, progress=progress)
        self.assertEqual(ctx.exception.code, "forecaster_unavailable")
        self.assertEqual(ctx.exception.status, 503)
        self.assertIn("3 of", ctx.exception.message)
        self.assertIn("cached", ctx.exception.message)
        self.assertEqual(self.cache.count(), 3)

    def test_a_rerun_continues_where_it_stopped(self) -> None:
        plan = self.plan()
        cancel = {"at": 4}
        done = {"n": 0}

        def progress(d: int, t: int) -> None:
            done["n"] = d

        with self.assertRaises(fp.PrepCancelled):
            self.execute(plan, progress=progress, cancelled=lambda: done["n"] >= cancel["at"])
        finished = self.cache.count()
        self.assertEqual(finished, 4)
        requests = len(self.stub.requests)
        self.execute(self.plan())
        self.assertEqual(len(self.stub.requests) - requests, len(plan.jobs) - finished)

    def test_a_rejected_request_is_skipped_but_many_are_an_error(self) -> None:
        plan = self.plan()
        state = {"n": 0}
        orig = self.client.forecast

        def flaky(*a: Any, **kw: Any) -> Any:
            state["n"] += 1
            if state["n"] == 2:
                self.stub.reject = True
            else:
                self.stub.reject = False
            return orig(*a, **kw)

        with mock.patch.object(self.client, "forecast", flaky):
            table = self.execute(plan)
        self.assertEqual(table["meta"]["rejected"], 1)
        self.assertEqual(len(table["nodes"]["2"]), len(plan.jobs) - 1)
        self.stub.reject = True
        fresh = fp.build_plan(
            series=make_rows(),
            run_first=100,
            bar_type=BAR_TYPE,
            bar_ns=BAR_NS,
            blocks=[block()],
            pin=PIN,
            cache=None,  # nothing cached: every request goes to the (rejecting) service
        )
        empty = fp.ForecastCache(
            Path(self.tmp.name) / "empty.sqlite3"
        )  # D58: execute looks the cache up again
        self.addCleanup(empty.close)
        with self.assertRaises(fp.PrepError) as ctx:
            fp.execute(fresh, self.client, empty, lambda d, t: None, lambda: False)
        self.assertEqual(ctx.exception.code, "forecaster_rejected")

    def test_an_unusable_answer_is_an_error(self) -> None:
        self.stub.bad_answer = True
        with self.assertRaises(fp.PrepError):
            self.execute(self.plan())

    def test_the_cost_is_measured(self) -> None:
        # Patch D68: the stub's own 12.5 ms is far below a real figure, so the plausibility band does not
        # believe it; a believable 200 ms (against the 0.181 s estimate) is measured
        self.execute(self.plan())
        self.assertIsNotNone(self.cache.cost("64/10/1"))
        doc = fp.assess(self.plan(), self.cache, {"reachable": True})
        self.assertEqual(doc["blocks"][0]["seconds_each_source"], "estimated")
        orig = self.client.forecast

        def slower(*a: Any, **kw: Any) -> Any:
            out = orig(*a, **kw)
            out["elapsed_ms"] = 200.0
            return out

        self.cache._conn.execute("DELETE FROM costs")
        self.cache._conn.execute("DELETE FROM forecasts")  # so that they are computed again
        with mock.patch.object(self.client, "forecast", slower):
            self.execute(self.plan())
        doc = fp.assess(self.plan(), self.cache, {"reachable": True})
        self.assertEqual(doc["blocks"][0]["seconds_each_source"], "measured")
        self.assertAlmostEqual(doc["blocks"][0]["seconds_each"], 0.2, places=3)


class TestAssess(Base):
    def test_the_document(self) -> None:
        plan = self.plan()
        doc = fp.assess(plan, self.cache, {"reachable": True, "message": ""})
        b = doc["blocks"][0]
        self.assertEqual((b["every_n"], b["every_source"], b["lookback"]), (5, "node", 64))
        self.assertEqual(doc["forecasts"], len(plan.jobs))
        self.assertEqual((doc["cached"], doc["missing"]), (0, len(plan.jobs)))
        self.assertEqual(b["seconds_each_source"], "estimated")
        self.assertEqual(doc["level"], "ok")
        self.assertNotIn("refuse", doc)
        self.assertEqual(
            (doc["max_forecasts"], doc["max_seconds"]), (fp.MAX_FORECASTS, fp.MAX_SECONDS)
        )

    def test_the_warning_level(self) -> None:
        plan = self.plan()
        with mock.patch.object(fp, "WARN_FORECASTS", 3):
            doc = fp.assess(plan, self.cache, {"reachable": True})
        self.assertEqual(doc["level"], "warn")
        warning = fp.warning_for(doc)
        self.assertEqual(warning["code"], "kronos_many_forecasts")
        with mock.patch.object(fp, "WARN_SECONDS", 1.0):
            self.assertEqual(fp.assess(plan, self.cache, {"reachable": True})["level"], "warn")
        self.assertIsNone(fp.warning_for(fp.assess(plan, self.cache, {"reachable": True})))

    def test_the_hard_cap_refuses_with_advice(self) -> None:
        plan = self.plan()
        with mock.patch.object(fp, "MAX_FORECASTS", 10):
            doc = fp.assess(plan, self.cache, {"reachable": True})
        self.assertEqual(doc["refuse"]["code"], "kronos_too_many_forecasts")
        self.assertIn("larger 'Every N bars'", doc["refuse"]["message"])
        self.assertIn("longer bar interval", doc["refuse"]["message"])
        with mock.patch.object(fp, "MAX_SECONDS", 1.0):
            self.assertIn("refuse", fp.assess(plan, self.cache, {"reachable": True}))

    def test_a_forecaster_that_is_off_refuses_only_what_is_not_cached(self) -> None:
        plan = self.plan()
        doc = fp.assess(
            plan, self.cache, {"reachable": False, "message": "not reachable (gaierror)"}
        )
        self.assertEqual(doc["refuse"]["code"], "forecaster_unavailable")
        self.assertIn("starts with the lab by itself", doc["refuse"]["message"])
        self.assertNotIn("docker", doc["refuse"]["message"])
        self.assertIn("not reachable (gaierror)", doc["refuse"]["message"])
        self.execute(plan)  # everything cached now
        ready = fp.assess(self.plan(), self.cache, {"reachable": False, "message": "off"})
        self.assertNotIn("refuse", ready)
        self.assertEqual(ready["missing"], 0)

    def test_many_cached_forecasts_do_not_warn(self) -> None:
        plan = self.plan()
        self.execute(plan)
        with (
            mock.patch.object(fp, "WARN_FORECASTS", 3),
            mock.patch.object(fp, "WARN_SECONDS", 0.001),
        ):
            self.assertEqual(fp.assess(self.plan(), self.cache, {"reachable": True})["level"], "ok")


class TestReviewRound1(Base):
    def test_the_first_forecast_is_the_first_bar_with_a_full_window(self) -> None:
        plan = self.plan(run_first=10)  # lookback 64: the window is full from bar index 63 on
        first = plan.jobs[0]
        self.assertEqual(first.idx, 63)
        for job in plan.jobs[1:]:
            self.assertEqual((job.open_ns // BAR_NS) % 5, 0)  # then the clock-aligned schedule
        self.assertEqual(plan.skipped[2], 12)  # the scheduled bars (first + 11 aligned) before it

    def test_the_cost_is_the_services_inference_time_not_the_retry_sleeps(self) -> None:
        self.stub.busy = 3
        self.execute(self.plan(), sleep=lambda s: None)
        self.assertAlmostEqual(self.cache.cost("64/10/1"), 0.0125, places=4)  # elapsed_ms 12.5

    def test_the_cost_falls_back_to_the_successful_call_when_no_time_is_reported(self) -> None:
        orig = self.client.forecast

        def no_time(*a: Any, **kw: Any) -> Any:
            out = orig(*a, **kw)
            out.pop("elapsed_ms")
            return out

        with mock.patch.object(self.client, "forecast", no_time):
            self.execute(self.plan())
        self.assertLess(self.cache.cost("64/10/1"), 5.0)

    def test_compact_keeps_only_the_missing_windows(self) -> None:
        plan = self.plan()
        self.cache.put(plan.jobs[0].key, (1.0, 2.0, 3.0, 0.5, None))
        plan = self.plan()
        n = len(plan.series)
        plan.compact()
        self.assertEqual(plan.series, [])
        self.assertGreater(n, 100)
        self.assertEqual(len(plan.windows), len(plan.jobs) - 1)
        table = self.execute(plan)  # runs from the windows alone
        self.assertEqual(len(table["nodes"]["2"]), len(plan.jobs))

    def test_a_broken_http_answer_is_a_clean_unreachable(self) -> None:
        import http.client

        with mock.patch.object(fc._OPENER, "open", side_effect=http.client.IncompleteRead(b"x")):
            with self.assertRaises(fc.ForecasterError) as ctx:
                self.client.info()
            self.assertEqual(ctx.exception.kind, "unreachable")
            self.assertFalse(self.client.health()["reachable"])  # never raises

    def test_summarize_checks_the_horizon_and_the_spread(self) -> None:
        answer = self.client.forecast(make_rows(80)[:64], 60, 10, 2, 7)
        self.assertIsNotNone(fc.summarize(answer, 10))
        with self.assertRaises(fc.ForecasterError):
            fc.summarize(answer, 11)
        answer["quantiles"][-1]["p10"], answer["quantiles"][-1]["p90"] = 5.0, 1.0
        with self.assertRaises(fc.ForecasterError):
            fc.summarize(answer, 10)

    def test_a_corrupt_cache_file_is_set_aside_and_replaced(self) -> None:
        path = Path(self.tmp.name) / "broken.sqlite3"
        path.write_bytes(b"this is not a database" * 100)
        cache = fp.open_cache(path)
        self.addCleanup(cache.close)
        self.assertEqual(cache.count(), 0)
        cache.put("k", (1.0, 2.0, 3.0, 0.5, None))
        self.assertEqual(list(cache.get_many(["k"])), ["k"])
        moved = list(Path(self.tmp.name).glob("broken.sqlite3.corrupt-*"))
        self.assertEqual(len(moved), 1)
        self.assertTrue(moved[0].read_bytes().startswith(b"this is not"))

    def test_a_healthy_cache_opens_untouched_and_is_pruned(self) -> None:
        path = Path(self.tmp.name) / "ok.sqlite3"
        first = fp.open_cache(path)
        for n in range(6):
            first.put(f"k{n}", (1.0, 2.0, 3.0, 0.5, None))
        first.close()
        with mock.patch.object(fp, "MAX_CACHE_ROWS", 4):
            again = fp.open_cache(path)
        self.addCleanup(again.close)
        self.assertEqual(again.count(), 4)
        self.assertEqual(list(Path(self.tmp.name).glob("ok.sqlite3.corrupt-*")), [])


class TestSharedDefinitions(unittest.TestCase):
    def test_the_settings_know_every_strategy_interval(self) -> None:
        self.assertEqual(runtime_settings.FORECAST_INTERVALS, registry.STRATEGY_INTERVALS)
        self.assertEqual(
            set(runtime_settings.FORECAST_DEFAULT_EVERY), set(registry.STRATEGY_INTERVALS)
        )

    def test_the_documented_defaults(self) -> None:
        d = runtime_settings.FORECAST_DEFAULT_EVERY
        self.assertEqual(
            (d["1-MINUTE"], d["3-MINUTE"], d["5-MINUTE"], d["15-MINUTE"], d["1-DAY"]),
            (15, 5, 5, 1, 1),
        )

    def test_validation(self) -> None:
        ok = runtime_settings.validate_forecast({"every_n": {"1-MINUTE": 20, "5-MINUTE": 5}})
        self.assertEqual(
            ok, {"every_n": {"1-MINUTE": 20}}
        )  # a value equal to its default is not stored
        for bad in (
            {"every_n": {"7-MINUTE": 3}},
            {"every_n": {"1-MINUTE": 0}},
            {"every_n": {"1-MINUTE": 1001}},
            {"every_n": {"1-MINUTE": 2.5}},
            {"every_n": {"1-MINUTE": True}},
            {"every_n": []},
            {"other": {}},
            [],
        ):
            with self.subTest(bad=bad), self.assertRaises(runtime_settings.SettingsFileError):
                runtime_settings.validate_forecast(bad)

    def test_the_default_lookup(self) -> None:
        self.assertEqual(runtime_settings.forecast_every_for(None, "1-MINUTE"), 15)
        doc = {"forecast": {"every_n": {"1-MINUTE": 40}}}
        self.assertEqual(runtime_settings.forecast_every_for(doc, "1-MINUTE"), 40)
        self.assertEqual(runtime_settings.forecast_every_for(doc, "15-MINUTE"), 1)
        self.assertIsNone(runtime_settings.forecast_every_for(doc, "7-MINUTE"))


class TestNodeParity(unittest.TestCase):
    """
    The node has its own small copy of the request / answer handling (the images share no code): both must
    agree byte for byte.
    """

    def setUp(self) -> None:
        node_dir = Path("/srv/node")
        if not node_dir.exists():
            self.skipTest("node/ is not mounted")
        sys.path.insert(0, str(node_dir))
        self.addCleanup(sys.path.remove, str(node_dir))
        sys.modules.pop("kronos_feed", None)
        self.feed = importlib.import_module("kronos_feed")

    def test_the_request_body_is_identical(self) -> None:
        rows = make_rows(80)[:64]
        mine = json.loads(self.feed.request_body(rows, BAR_NS, 10, 2, 7))
        stub = StubForecaster()
        self.addCleanup(stub.close)
        fc.ForecasterClient(stub.url).forecast(rows, 60, 10, 2, 7)
        self.assertEqual(mine, stub.requests[-1])

    def test_the_summary_is_identical(self) -> None:
        stub = StubForecaster()
        self.addCleanup(stub.close)
        client = fc.ForecasterClient(stub.url)
        for samples in (1, 4):
            answer = client.forecast(make_rows(80)[:64], 60, 10, samples, 7)
            self.assertEqual(self.feed.summarize(answer), fc.summarize(answer))

    def test_the_sampling_constants_agree(self) -> None:
        self.assertEqual(self.feed.SAMPLING, fc.SAMPLING)

    def test_the_interval_names_agree(self) -> None:
        for seconds, name in self.feed.INTERVAL_NAMES.items():
            self.assertEqual(registry.interval_seconds(name), seconds)
        self.assertEqual(set(self.feed.INTERVAL_NAMES.values()), set(registry.STRATEGY_INTERVALS))


if __name__ == "__main__":
    unittest.main()
