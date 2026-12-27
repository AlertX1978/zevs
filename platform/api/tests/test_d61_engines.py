"""
Patch D61: the two forecasting engines on the API's side.

* the pin and the cache keys in every combination of old / new API and exact / fast forecaster;
* `execute` with batches gives the same table, keys, values and cost records as one by one (same engine); the
  fall-backs (no batch route, a pool that gave up), partial failures, the "many rejected" rule, cancellation;
* an answer made by another engine than the plan's pin is never stored;
* the cache tags forecasts with their engine; the old ones count as the exact engine; the cost records of the two
  engines never meet; the estimate is the engine's own;
* the pin change is said once and shown in the Settings view; the Monitor chart forecast keeps working.
"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from platform_api import forecast_prep as fp
from platform_api import forecaster_client as fc
from platform_api.forecast_service import ForecastService

from .forecaster_stub import INFO, StubForecaster
from .test_d58_prep import FakeBacktests
from .test_kronos_prep import BAR_NS, BAR_TYPE, Base, block, make_rows

TODAYS_PIN = {
    "model": INFO["model"],
    "revision": INFO["revision"],
    "tokenizer": INFO["tokenizer"],
    "tokenizer_revision": INFO["tokenizer_revision"],
    "kronos_commit": INFO["kronos_commit"],
    "torch_version": INFO["torch_version"],
    "deterministic_algorithms": INFO["deterministic_algorithms"],
    "code_version": "5.2a-1",
}
OLD_KEYS = (
    "model",
    "revision",
    "tokenizer",
    "tokenizer_revision",
    "kronos_commit",
    "torch_version",
    "deterministic_algorithms",
)


def old_api_pin(info: dict[str, Any]) -> dict[str, Any]:
    """`model_pin` as it was on main before D61 (the seven /info fields and its own constant)."""
    return {**{k: info.get(k) for k in OLD_KEYS}, "code_version": "5.2a-1"}


def fast_info(**over: Any) -> dict[str, Any]:
    stub = StubForecaster()
    try:
        stub.fast = True
        stub.batch = True
        return {**stub.info_doc(), **over}
    finally:
        stub.close()


class FastBase(Base):
    """The base of the 5.3 tests with a stub that is the fast engine, and a plan under its pin."""

    def setUp(self) -> None:
        super().setUp()
        self.stub.fast = True
        self.stub.batch = True
        self.fast_pin = fc.model_pin(self.client.info())

    def plan(self, blocks=None, rows=None, run_first=100, pin=None):  # noqa: ANN001
        return fp.build_plan(
            series=rows or make_rows(),
            run_first=run_first,
            bar_type=BAR_TYPE,
            bar_ns=BAR_NS,
            blocks=blocks or [block()],
            pin=pin or self.fast_pin,
            cache=self.cache,
        )


# ---- the pins and the keys ---------------------------------------------------------------------------
class TestPinsAndKeys(unittest.TestCase):
    def test_an_exact_forecaster_gives_exactly_the_pin_of_before(self) -> None:
        self.assertEqual(fc.model_pin(INFO), TODAYS_PIN)
        self.assertEqual(fc.model_pin({**INFO, "engine": "exact"}), TODAYS_PIN)
        self.assertEqual(fc.model_pin(INFO), old_api_pin(INFO))

    def test_the_keys_of_an_exact_forecaster_are_today_s_keys(self) -> None:
        for lookback in (64, 128):
            b = block(lookback=lookback)
            self.assertEqual(
                fp.make_key(fc.model_pin(INFO), BAR_TYPE, b, 123, "d" * 64),
                fp.make_key(old_api_pin(INFO), BAR_TYPE, b, 123, "d" * 64),
            )

    def test_a_fast_forecaster_gives_a_pin_and_keys_no_exact_forecaster_can_make(self) -> None:
        info = fast_info()
        pin = fc.model_pin(info)
        self.assertEqual(pin["engine"], "fast")
        self.assertEqual(pin["code_version"], fc.FAST_CODE_VERSION)
        self.assertEqual(pin["fingerprint"], info["fingerprint"])
        self.assertNotEqual(pin, fc.model_pin(INFO))
        b = block()
        fast_key = fp.make_key(pin, BAR_TYPE, b, 123, "d" * 64)
        exact_key = fp.make_key(fc.model_pin(INFO), BAR_TYPE, b, 123, "d" * 64)
        self.assertNotEqual(fast_key, exact_key)

    def test_another_fingerprint_is_another_set_of_keys(self) -> None:
        a, b = fc.model_pin(fast_info()), fc.model_pin(fast_info(fingerprint="e" * 64))
        self.assertNotEqual(
            fp.make_key(a, BAR_TYPE, block(), 1, "d" * 64),
            fp.make_key(b, BAR_TYPE, block(), 1, "d" * 64),
        )
        self.assertNotEqual(fc.engine_id(a), fc.engine_id(b))

    def test_a_fast_forecaster_that_is_not_ready_has_no_pin(self) -> None:
        for bad in (
            {"ready": False, "not_ready_reason": "fingerprints differ"},
            {"fingerprint": ""},
        ):
            with self.assertRaises(fc.ForecasterError) as ctx:
                fc.model_pin(fast_info(**bad))
            self.assertEqual(ctx.exception.kind, "busy")

    def test_an_old_api_cannot_store_fast_forecasts_under_todays_keys(self) -> None:
        """The API of before D61 builds its pin from seven /info fields: against a fast forecaster it
        must get other keys than against an exact one (`kronos_commit` differs)."""
        info = fast_info()
        self.assertNotEqual(old_api_pin(info), old_api_pin(INFO))
        self.assertNotEqual(info["kronos_commit"], INFO["kronos_commit"])
        self.assertTrue(
            info["kronos_commit"].startswith(INFO["kronos_commit"])
        )  # the first 12 stay
        b = block()
        self.assertNotEqual(
            fp.make_key(old_api_pin(info), BAR_TYPE, b, 123, "d" * 64),
            fp.make_key(old_api_pin(INFO), BAR_TYPE, b, 123, "d" * 64),
        )

    def test_engine_ids_and_labels(self) -> None:
        self.assertEqual(fc.engine_id(fc.model_pin(INFO)), fp.LEGACY_ENGINE)
        self.assertEqual(fc.engine_label(fc.model_pin(INFO)), "exact")
        pin = fc.model_pin(fast_info())
        self.assertTrue(fc.engine_id(pin).startswith("fast:d61-1:"))
        self.assertEqual(fc.engine_label(pin), "fast (version d61-1)")
        self.assertEqual(fc.engine_of(None), "exact")

    def test_the_client_reads_the_engine_from_info(self) -> None:
        stub = StubForecaster()
        self.addCleanup(stub.close)
        client = fc.ForecasterClient(stub.url)
        self.assertEqual(client.health()["engine"], "exact")
        self.assertEqual(client.batch_capacity(), 0)
        stub.fast, stub.batch = True, True
        client = fc.ForecasterClient(stub.url)
        self.assertEqual(client.health()["engine"], "fast")
        self.assertEqual(client.health()["batch_workers"], 6)
        self.assertEqual(client.batch_capacity(), fc.BATCH_ITEMS)
        stub.batch_status = 409  # the pool gave up: /info says no workers
        client = fc.ForecasterClient(stub.url)
        self.assertEqual(client.batch_capacity(), 0)


# ---- batches give the same table as one by one ---------------------------------------------------------
class TestBatchesEqualSingles(FastBase):
    def run_both(self, blocks=None) -> tuple[dict[str, Any], dict[str, Any], Any, Any]:
        batch_plan = self.plan(blocks)
        table_batch = self.execute(batch_plan)
        sizes = list(self.stub.batch_sizes)
        # the same plan again on a fresh cache, asked one by one
        cache2 = fp.ForecastCache(Path(self.tmp.name) / "single.sqlite3")
        self.addCleanup(cache2.close)
        self.stub.batch = False  # no batch route: /info reports no workers
        single_client = fc.ForecasterClient(self.stub.url, timeout_s=10)
        plan2 = fp.build_plan(
            series=make_rows(),
            run_first=100,
            bar_type=BAR_TYPE,
            bar_ns=BAR_NS,
            blocks=blocks or [block()],
            pin=self.fast_pin,
            cache=cache2,
        )
        table_single = fp.execute(plan2, single_client, cache2, lambda d, t: None, lambda: False)
        self.assertEqual(sizes[0] > 1, True)
        return table_batch, table_single, self.cache, cache2

    def test_same_table_keys_values_and_cache_rows(self) -> None:
        table_batch, table_single, c1, c2 = self.run_both()
        self.assertGreater(len(table_batch["nodes"]["2"]), 5)
        self.assertEqual(table_batch["nodes"], table_single["nodes"])
        self.assertEqual(table_batch["meta"]["computed"], table_single["meta"]["computed"])
        keys1 = {
            r[0]: r[1:5]
            for r in c1._conn.execute("SELECT key, base, close, high, low FROM forecasts")
        }
        keys2 = {
            r[0]: r[1:5]
            for r in c2._conn.execute("SELECT key, base, close, high, low FROM forecasts")
        }
        self.assertEqual(keys1, keys2)
        self.assertTrue(keys1)

    def test_rows_are_tagged_with_their_engine_and_old_rows_count_as_exact(self) -> None:
        self.execute(self.plan())
        counts = self.cache.counts_by_engine()
        self.assertEqual(list(counts), [fc.engine_id(self.fast_pin)])
        self.cache.put("legacy", (1.0, 1.0, 1.0, 1.0, None), 1.0)  # no engine: stored before D61
        self.assertEqual(self.cache.counts_by_engine()[fp.LEGACY_ENGINE], 1)

    def test_batch_cost_is_recorded_under_the_fast_batch_key_only(self) -> None:
        self.execute(self.plan())
        self.assertIsNotNone(self.cache.cost("64/10/1@fast/batch"))
        self.assertIsNone(self.cache.cost("64/10/1"))
        self.assertIsNone(self.cache.cost("64/10/1@fast"))

    def test_the_requests_go_16_at_a_time(self) -> None:
        plan = self.plan()
        self.execute(plan)
        self.assertEqual(sum(self.stub.batch_sizes), len(plan.jobs))
        self.assertLessEqual(max(self.stub.batch_sizes), fc.BATCH_ITEMS)
        self.assertEqual(self.stub.requests[0].get("T"), 1.0)

    def test_no_batch_route_means_one_by_one_in_the_same_engine(self) -> None:
        self.stub.batch = False
        plan = self.plan()
        table = self.execute(plan)
        self.assertEqual(self.stub.batch_sizes, [])
        self.assertEqual(table["meta"]["computed"], len(plan.jobs))
        self.assertIsNotNone(self.cache.cost("64/10/1@fast"))
        self.assertIsNone(self.cache.cost("64/10/1@fast/batch"))

    def test_a_pool_that_gave_up_after_the_info_goes_on_one_by_one_not_retrying(self) -> None:
        self.client.batch_capacity()  # /info said "6 workers"
        self.stub.batch_status = 409  # then the pool gave up
        plan = self.plan()
        slept: list[float] = []
        table = self.execute(plan, sleep=slept.append)
        self.assertEqual(slept, [])  # no 12 x 5 s of retries
        self.assertEqual(self.stub.batch_sizes[:1], [min(fc.BATCH_ITEMS, len(plan.jobs))])
        self.assertEqual(table["meta"]["computed"], len(plan.jobs))
        self.assertEqual(self.client.batch_capacity(), 0)

    def test_an_item_that_failed_is_asked_again(self) -> None:
        plan = self.plan()
        self.stub.batch_fail_items = {42}
        slept: list[float] = []
        table = self.execute(plan, sleep=slept.append)
        self.assertEqual(table["meta"]["computed"], len(plan.jobs))
        self.assertTrue(slept)

    def test_a_rejected_window_is_skipped_but_many_are_an_error(self) -> None:
        self.stub.reject_distinct = 1
        table = self.execute(self.plan())
        self.assertEqual(table["meta"]["rejected"], 1)
        self.stub.reject_distinct = 0
        self.stub.reject = True
        cache2 = fp.ForecastCache(Path(self.tmp.name) / "r.sqlite3")
        self.addCleanup(cache2.close)
        plan = self.plan(rows=make_rows(), blocks=[block(lookback=32)])
        plan.cached.clear()
        with self.assertRaises(fp.PrepError) as ctx:
            fp.execute(
                plan, self.client, cache2, lambda d, t: None, lambda: False, sleep=lambda s: None
            )
        self.assertEqual(ctx.exception.code, "forecaster_rejected")

    def test_a_cancelled_preparation_stops_between_batches(self) -> None:
        plan = self.plan()
        calls = {"n": 0}

        def cancelled() -> bool:
            calls["n"] += 1
            return calls["n"] > 1

        with self.assertRaises(fp.PrepCancelled):
            fp.execute(plan, self.client, self.cache, lambda d, t: None, cancelled)
        self.assertLess(len(self.cache.get_many([j.key for j in plan.jobs])), len(plan.jobs))

    def test_a_busy_forecaster_is_waited_for_then_the_run_goes_on(self) -> None:
        self.stub.busy = 2
        slept: list[float] = []
        table = self.execute(self.plan(), sleep=slept.append)
        self.assertGreater(table["meta"]["computed"], 5)
        self.assertTrue(slept)


class TestAnswersOfAnotherEngineAreNeverStored(Base):
    def test_an_exact_plan_refuses_an_answer_of_a_fast_forecaster(self) -> None:
        self.stub.fast = True  # switched after the plan was made under the exact pin
        plan = self.plan()
        with self.assertRaises(fp.PrepError) as ctx:
            self.execute(plan)
        self.assertEqual(ctx.exception.code, "forecaster_changed")
        self.assertEqual(self.cache.count(), 0)

    def test_a_fast_plan_refuses_an_answer_of_an_exact_forecaster(self) -> None:
        self.stub.fast = True
        pin = fc.model_pin(self.client.info())
        self.stub.fast = False  # switched back
        plan = self.plan_with(pin)
        with self.assertRaises(fp.PrepError) as ctx:
            self.execute(plan)
        self.assertEqual(ctx.exception.code, "forecaster_changed")
        self.assertEqual(self.cache.count(), 0)

    def test_a_fast_plan_refuses_an_answer_with_another_fingerprint(self) -> None:
        self.stub.fast, self.stub.batch = True, True
        pin = fc.model_pin(self.client.info())
        self.stub.fingerprint = "9" * 64
        with self.assertRaises(fp.PrepError) as ctx:
            self.execute(self.plan_with(pin))
        self.assertEqual(ctx.exception.code, "forecaster_changed")
        self.assertEqual(self.cache.count(), 0)

    def plan_with(self, pin: dict[str, Any]) -> fp.Plan:
        return fp.build_plan(
            series=make_rows(),
            run_first=100,
            bar_type=BAR_TYPE,
            bar_ns=BAR_NS,
            blocks=[block()],
            pin=pin,
            cache=self.cache,
        )


class TestAbandonedBatch(unittest.TestCase):
    def test_setting_the_abort_flag_closes_the_connection_within_a_moment(self) -> None:
        """What the forecaster sees when a backtest is cancelled: the connection ends (it stops the work)."""
        import socket
        import threading
        import time as _time

        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        self.addCleanup(server.close)
        seen: dict[str, float] = {}

        def serve() -> None:
            conn, _ = server.accept()
            conn.settimeout(10)
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(65536)
            while True:  # read the body, then wait for the end of the connection
                try:
                    chunk = conn.recv(65536)
                except OSError:
                    break
                if not chunk:
                    seen["closed"] = _time.monotonic()
                    break
            conn.close()

        threading.Thread(target=serve, daemon=True).start()
        client = fc.ForecasterClient(f"http://127.0.0.1:{server.getsockname()[1]}", timeout_s=10)
        abort = threading.Event()
        failed: list[fc.ForecasterError] = []

        def ask() -> None:
            try:
                client.forecast_batch([(make_rows(80)[:64], 60, 10, 1, 1)], abort)
            except fc.ForecasterError as exc:
                failed.append(exc)

        worker = threading.Thread(target=ask)
        worker.start()
        _time.sleep(0.3)
        t0 = _time.monotonic()
        abort.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(failed), 1)
        deadline = _time.monotonic() + 2
        while "closed" not in seen and _time.monotonic() < deadline:
            _time.sleep(0.02)
        self.assertIn("closed", seen)
        self.assertLess(seen["closed"] - t0, 1.5)


# ---- the estimate is the engine's own ------------------------------------------------------------------
class TestEstimates(unittest.TestCase):
    def test_the_fast_benchmark_is_faster_and_the_workers_count(self) -> None:
        b = block(lookback=128, horizon=10)
        exact, source = fp.seconds_each(b, None)
        fast1, _ = fp.seconds_each(b, None, "fast", 0)
        fast6, _ = fp.seconds_each(b, None, "fast", 6)
        self.assertEqual(source, "estimated")
        self.assertLess(fast6, fast1)
        self.assertLess(fast6, exact / 3)

    def test_a_cost_measured_in_one_engine_is_not_used_for_the_other(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = fp.ForecastCache(Path(tmp) / "c.sqlite3")
            self.addCleanup(cache.close)
            b = block()
            cache.record_cost("64/10/1", 0.4)
            self.assertEqual(fp.seconds_each(b, cache), (0.4, "measured"))
            self.assertEqual(fp.seconds_each(b, cache, "fast", 6)[1], "estimated")
            cache.record_cost("64/10/1@fast/batch", 0.05, 20)
            self.assertEqual(fp.seconds_each(b, cache, "fast", 6), (0.05, "measured"))
            self.assertEqual(fp.seconds_each(b, cache, "fast", 0)[1], "estimated")
            self.assertEqual(fp.seconds_each(b, cache), (0.4, "measured"))

    def test_assess_uses_the_engine_of_the_pin_and_says_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = fp.ForecastCache(Path(tmp) / "c.sqlite3")
            self.addCleanup(cache.close)
            docs = {}
            for name, pin in (("exact", fc.model_pin(INFO)), ("fast", fc.model_pin(fast_info()))):
                plan = fp.build_plan(
                    series=make_rows(),
                    run_first=100,
                    bar_type=BAR_TYPE,
                    bar_ns=BAR_NS,
                    blocks=[block()],
                    pin=pin,
                    cache=cache,
                )
                docs[name] = fp.assess(
                    plan, cache, {"reachable": True, "message": "", "batch_workers": 6}
                )
            self.assertEqual(docs["exact"]["engine"], "exact")
            self.assertEqual(docs["exact"]["batch_workers"], 0)
            self.assertEqual(docs["fast"]["engine"], "fast")
            self.assertEqual(docs["fast"]["batch_workers"], 6)
            self.assertEqual(docs["exact"]["engine_id"], fp.LEGACY_ENGINE)
            self.assertLess(docs["fast"]["est_seconds"], docs["exact"]["est_seconds"] / 3)


# ---- the cache ----------------------------------------------------------------------------------------
class TestCache(unittest.TestCase):
    def test_an_old_cache_file_gets_the_engine_column_and_keeps_its_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite3"
            con = sqlite3.connect(path)
            con.executescript(
                "CREATE TABLE forecasts (key TEXT PRIMARY KEY, base REAL NOT NULL, close REAL NOT NULL,"
                " high REAL NOT NULL, low REAL NOT NULL, spread REAL, ms REAL, created REAL NOT NULL);"
                "INSERT INTO forecasts VALUES ('a',1,1,1,1,NULL,1,1);"
            )
            con.commit()
            con.close()
            cache = fp.ForecastCache(path)
            self.addCleanup(cache.close)
            self.assertEqual(cache.counts_by_engine(), {fp.LEGACY_ENGINE: 1})
            self.assertIn("a", cache.get_many(["a"]))
            cache.put_many([("b", (1, 1, 1, 1, None), 1.0)], "fast:x:y")
            self.assertEqual(cache.counts_by_engine(), {fp.LEGACY_ENGINE: 1, "fast:x:y": 1})

    def test_several_handles_open_an_old_cache_at_once_without_a_scare(self) -> None:
        import threading

        for round_no in range(6):  # the race is short: several fresh old files, many threads each
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "old.sqlite3"
                con = sqlite3.connect(path)
                con.executescript(
                    "CREATE TABLE forecasts (key TEXT PRIMARY KEY, base REAL NOT NULL, close REAL NOT NULL,"
                    " high REAL NOT NULL, low REAL NOT NULL, spread REAL, ms REAL, created REAL NOT NULL);"
                )
                con.executemany(
                    "INSERT INTO forecasts VALUES (?,1,1,1,1,NULL,1,1)",
                    [(f"k{i}",) for i in range(500)],
                )
                con.commit()
                con.close()
                handles: list[fp.ForecastCache] = []
                errors: list[BaseException] = []
                start = threading.Barrier(16)

                def opener() -> None:
                    try:
                        start.wait()
                        handles.append(fp.open_cache(path))
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)

                threads = [threading.Thread(target=opener) for _ in range(16)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(60)
                self.assertEqual(errors, [], round_no)
                self.assertEqual(len(handles), 16)
                self.assertEqual(handles[0].counts_by_engine(), {fp.LEGACY_ENGINE: 500})
                self.assertEqual(
                    [p.name for p in Path(tmp).iterdir() if "corrupt" in p.name], [], round_no
                )
                for h in handles:
                    h.close()

    def test_a_changed_pin_is_remembered_once_with_its_predecessor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = fp.ForecastCache(Path(tmp) / "c.sqlite3")
            self.addCleanup(cache.close)
            a, b = fc.model_pin(INFO), fc.model_pin(fast_info())
            self.assertIsNone(cache.remember_pin(a))
            self.assertEqual(cache.remember_pin(a), a)
            self.assertIsNone(cache.previous_pin())
            self.assertEqual(cache.remember_pin(b), a)
            self.assertEqual(cache.previous_pin(), a)
            self.assertEqual(cache.last_pin(), b)
            self.assertEqual(cache.remember_pin(b), b)  # not a change: the predecessor stays
            self.assertEqual(cache.previous_pin(), a)


# ---- the service: the log line and the Settings view --------------------------------------------------
class TestServiceView(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = StubForecaster()
        self.addCleanup(self.stub.close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = SimpleNamespace(
            data_dir=Path(self.tmp.name), forecaster_url="", forecaster_token="", catalog_dir=None
        )
        self.svc = ForecastService(cfg, FakeBacktests(), fc.ForecasterClient(self.stub.url))  # type: ignore[arg-type]

    def view(self) -> dict[str, Any]:
        health = self.svc.client.health()
        return asyncio.run(self.svc.engine_view(health))

    def test_the_view_names_the_engine_and_counts_the_stored_forecasts(self) -> None:
        self.svc.cache.put("old", (1.0, 1.0, 1.0, 1.0, None), 1.0)
        v = self.view()
        self.assertEqual((v["name"], v["label"], v["ready"]), ("exact", "exact", True))
        self.assertEqual(v["text"], "Forecast engine: exact")
        self.assertEqual((v["stored_current"], v["stored_other"]), (1, 0))
        self.assertIsNone(v["changed_from"])

    def test_the_switch_to_fast_is_logged_once_and_shown(self) -> None:
        self.view()
        self.svc.cache.put("old", (1.0, 1.0, 1.0, 1.0, None), 1.0)
        self.stub.fast, self.stub.batch = True, True
        with self.assertLogs("forecast", "WARNING") as logs:
            v = self.view()
        self.assertEqual(len(logs.records), 1)
        self.assertIn("exact:5.2a-1 -> fast:d61-1:", logs.output[0])
        self.assertEqual((v["name"], v["label"]), ("fast", "fast (version d61-1)"))
        self.assertEqual(v["text"], "Forecast engine: fast (version d61-1)")
        self.assertEqual((v["stored_current"], v["stored_other"]), (0, 1))
        self.assertEqual(v["stored_other_by_engine"], [{"label": fp.LEGACY_ENGINE, "count": 1}])
        self.assertEqual(v["changed_from"], "exact")
        self.assertEqual(v["batch_workers"], 6)
        with self.assertNoLogs("forecast", "WARNING"):
            self.view()  # said once

    def test_a_forecaster_that_is_not_ready_says_so(self) -> None:
        self.stub.fast, self.stub.batch = True, True
        self.view()
        self.stub.ready = False
        self.stub.down = True
        v = self.view()
        self.assertFalse(v["ready"])
        self.assertIn("not ready", v["text"])
        self.assertEqual(v["name"], "fast")  # the last pin seen

    def test_a_summary_names_the_engine(self) -> None:
        from platform_api.forecast_service import summary_json

        plan = fp.Plan([block()], BAR_TYPE, BAR_NS, fc.model_pin(fast_info()), [], [])
        doc = summary_json(plan, {"forecasts": 0, "cached": 0})
        self.assertEqual(doc["engine"], "fast")
        self.assertEqual(doc["code_version"], "d61-1")
