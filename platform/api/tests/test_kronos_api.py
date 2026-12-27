"""
Patch 5.3 through the HTTP API with a STUB forecaster on a loopback port:

* Settings -> Kronos forecasts: `GET` / `PUT /api/settings/forecast` (validation, audit, CSRF, file);
* the backtest pre-flight (`POST /api/backtests/preflight`): the forecast estimate, the warning level,
  the hard cap, the forecaster-not-running error and what is allowed when everything is cached;
* `POST /api/backtests` for a Kronos strategy: the job waits in phase `forecasting`, the sandbox gets it
  (with its table) only when the forecasts exist, a re-run is a cache read, cancel and failure paths,
  the restart sweep;
* the deploy wizard's non-blocking warning when the forecaster is not reachable.
"""

from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from platform_api import catalog_ops, forecast_prep
from platform_api.backtests import BacktestService
from platform_api.db import Database
from platform_worker import fixtures, kronos_table

from .forecaster_stub import StubForecaster
from .helpers import Env, logged_in_env

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
PERIOD = {"start": "2025-10-09T00:00:00Z", "end": "2025-10-11T00:00:00Z"}


def golden_graph(name: str) -> dict:
    return json.loads((GOLDEN / f"{name}.graph.json").read_text())


class Base(unittest.TestCase):
    bars = 700
    with_stub = True

    def setUp(self) -> None:
        self.stub = StubForecaster()
        self.addCleanup(self.stub.close)
        self.env = logged_in_env(forecaster_url=self.stub.url if self.with_stub else "")
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.basic = self.create("Kronos basic", "kronos_basic")
        self.defaults = self.create("Kronos defaults", "kronos_defaults")
        self.ema = self.create("EMA", "ema_cross")
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        btc = fixtures.make_instrument()
        cat.write_instruments([btc])
        cat.write_bars(fixtures.make_bars(btc, self.bars))

    def create(self, name: str, golden: str) -> str:
        r = self.c.post(
            "/api/strategies",
            json={"name": name, "graph": golden_graph(golden)},
            headers=self.env.mh,
        )
        self.assertIn(r.status_code, (200, 201), r.text)
        return r.json()["id"]

    def body(self, sid: str, **kw: Any) -> dict:
        return {"source": "strategy", "strategy_id": sid, **PERIOD, **kw}

    def preflight(self, sid: str, **kw: Any):  # noqa: ANN201
        return self.c.post(
            "/api/backtests/preflight", json=self.body(sid, **kw), headers=self.env.mh
        )

    def submit(self, sid: str, **kw: Any):  # noqa: ANN201
        return self.c.post("/api/backtests", json=self.body(sid, **kw), headers=self.env.mh)

    def inbox(self, job_id: str) -> Path:
        return self.env.config.jobs_dir / "inbox" / f"{job_id}.json"

    def wait(self, job_id: str, until: Any, timeout: float = 30.0) -> dict:
        end = time.time() + timeout
        while time.time() < end:
            job = self.c.get(f"/api/backtests/{job_id}").json()
            if until(job):
                return job
            time.sleep(0.05)
        self.fail(f"timed out: {job}")
        return {}

    def audit_actions(self) -> list[str]:
        return [x["action"] for x in self.c.get("/api/audit").json()["entries"]]


class TestSettingsApi(Base):
    def test_get_lists_every_interval_with_its_default(self) -> None:
        r = self.c.get("/api/settings/forecast")
        self.assertEqual(r.status_code, 200, r.text)
        doc = r.json()
        self.assertEqual(len(doc["intervals"]), 15)
        self.assertEqual(doc["every_n"]["1-MINUTE"], 15)
        self.assertEqual(
            (
                doc["every_n"]["3-MINUTE"],
                doc["every_n"]["5-MINUTE"],
                doc["every_n"]["15-MINUTE"],
                doc["every_n"]["1-DAY"],
            ),
            (5, 5, 1, 1),
        )
        self.assertEqual(doc["every_n"], doc["defaults"])
        self.assertEqual(doc["custom"], [])
        self.assertEqual((doc["min"], doc["max"]), (1, 1000))
        self.assertTrue(doc["forecaster"]["reachable"])
        self.assertIn("Kronos-small", doc["forecaster"]["model"])

    def test_put_stores_audits_and_applies(self) -> None:
        r = self.c.put(
            "/api/settings/forecast",
            json={"every_n": {"1-MINUTE": 20, "5-MINUTE": 5}},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["every_n"]["1-MINUTE"], 20)
        self.assertEqual(
            r.json()["custom"], ["1-MINUTE"]
        )  # 5-MINUTE equals its default: not stored
        self.assertEqual(self.env.settings_doc()["forecast"], {"every_n": {"1-MINUTE": 20}})
        self.assertEqual(self.c.get("/api/settings/forecast").json()["every_n"]["1-MINUTE"], 20)
        self.assertIn("settings_forecast", self.audit_actions())
        entry = next(
            x
            for x in self.c.get("/api/audit").json()["entries"]
            if x["action"] == "settings_forecast"
        )
        self.assertEqual(entry["detail"]["every_n"], {"1-MINUTE": 20})
        self.assertEqual(entry["detail"]["previous_every_n"], {})
        # back to the defaults removes the section again
        self.c.put("/api/settings/forecast", json={"every_n": {}}, headers=self.env.mh)
        self.assertNotIn("forecast", self.env.settings_doc())
        self.assertEqual(self.c.get("/api/settings/forecast").json()["custom"], [])

    def test_validation(self) -> None:
        for bad in (
            {"every_n": {"7-MINUTE": 3}},
            {"every_n": {"1-MINUTE": 0}},
            {"every_n": {"1-MINUTE": 1001}},
            {"every_n": {"1-MINUTE": 2.5}},
            {"every_n": {"1-MINUTE": True}},
            {"every_n": {"1-MINUTE": "15"}},
            {"every_n": [1]},
            {"every_n": {}, "extra": 1},
            {},
        ):
            with self.subTest(bad=bad):
                r = self.c.put("/api/settings/forecast", json=bad, headers=self.env.mh)
                self.assertEqual(r.status_code, 422, (bad, r.text))
        self.assertNotIn("forecast", self.env.settings_doc())

    def test_login_and_csrf_are_required(self) -> None:
        no_csrf = self.c.put(
            "/api/settings/forecast", json={"every_n": {}}, headers={"Origin": "http://localhost"}
        )
        self.assertEqual(no_csrf.status_code, 403)
        self.c.cookies.clear()
        self.assertEqual(self.c.get("/api/settings/forecast").status_code, 401)
        self.assertEqual(
            self.c.put(
                "/api/settings/forecast", json={"every_n": {}}, headers=self.env.mh
            ).status_code,
            401,
        )

    def test_the_stored_default_reaches_the_runtime_helper(self) -> None:
        from platform_api import runtime_settings

        self.c.put(
            "/api/settings/forecast", json={"every_n": {"1-MINUTE": 33}}, headers=self.env.mh
        )
        self.assertEqual(
            runtime_settings.forecast_every_for(self.env.settings_doc(), "1-MINUTE"), 33
        )
        # the node's restart fingerprint ignores it: changing N never restarts the node
        before = runtime_settings.effective_fingerprint(self.env.settings_doc())
        self.c.put(
            "/api/settings/forecast", json={"every_n": {"1-MINUTE": 34}}, headers=self.env.mh
        )
        self.assertEqual(runtime_settings.effective_fingerprint(self.env.settings_doc()), before)


class TestSettingsWithoutForecaster(Base):
    with_stub = False

    def test_status_says_it_is_not_configured(self) -> None:
        doc = self.c.get("/api/settings/forecast").json()
        self.assertFalse(doc["forecaster"]["configured"])
        self.assertFalse(doc["forecaster"]["reachable"])


class TestNoSettingsFile(unittest.TestCase):
    def test_put_before_a_mode_is_chosen_is_a_clear_409(self) -> None:
        env = Env(init_settings=False)
        env.login()
        self.addCleanup(env.close)
        r = env.client.put(
            "/api/settings/forecast", json={"every_n": {"1-MINUTE": 20}}, headers=env.mh
        )
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(env.client.get("/api/settings/forecast").json()["every_n"]["1-MINUTE"], 15)


class TestPreflight(Base):
    def test_the_estimate(self) -> None:
        r = self.preflight(self.basic)
        self.assertEqual(r.status_code, 200, r.text)
        doc = r.json()["forecast"]
        block = doc["blocks"][0]
        self.assertEqual(
            (block["every_n"], block["every_source"], block["lookback"], block["horizon"]),
            (5, "node", 64, 10),
        )
        self.assertEqual(doc["forecasts"], block["forecasts"])
        self.assertGreater(doc["forecasts"], 50)
        self.assertEqual((doc["cached"], doc["missing"]), (0, doc["forecasts"]))
        self.assertEqual(block["seconds_each_source"], "estimated")
        self.assertAlmostEqual(
            doc["est_seconds"], doc["forecasts"] * block["seconds_each"], delta=1
        )
        self.assertEqual(doc["level"], "ok")
        self.assertTrue(doc["forecaster"]["reachable"])
        self.assertEqual(self.stub.requests, [])  # asking never computes
        self.assertEqual(self.c.get("/api/backtests").json()["backtests"], [])

    def test_the_settings_default_decides_the_count(self) -> None:
        first = self.preflight(self.defaults).json()["forecast"]
        self.assertEqual(first["blocks"][0]["every_n"], 15)
        self.assertEqual(first["blocks"][0]["every_source"], "settings")
        self.c.put(
            "/api/settings/forecast", json={"every_n": {"1-MINUTE": 30}}, headers=self.env.mh
        )
        second = self.preflight(self.defaults).json()["forecast"]
        self.assertEqual(second["blocks"][0]["every_n"], 30)
        self.assertLess(second["forecasts"], first["forecasts"])

    def test_a_plain_strategy_has_no_forecast_part(self) -> None:
        r = self.preflight(self.ema)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("forecast", r.json())

    def test_the_warning_level_asks_for_confirmation(self) -> None:
        with mock.patch.object(forecast_prep, "WARN_FORECASTS", 5):
            r = self.preflight(self.basic)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["forecast"]["level"], "warn")
        self.assertIn("kronos_many_forecasts", [w["code"] for w in r.json()["warnings"]])

    def test_the_hard_cap_refuses_with_advice(self) -> None:
        with mock.patch.object(forecast_prep, "MAX_FORECASTS", 20):
            r = self.preflight(self.basic)
            create = self.submit(self.basic)
        for resp in (r, create):
            self.assertEqual(resp.status_code, 422, resp.text)
            self.assertEqual(resp.json()["error"], "kronos_too_many_forecasts")
            self.assertIn("larger 'Every N bars'", resp.json()["message"])
            self.assertIn("forecast", resp.json())
        self.assertEqual(self.c.get("/api/backtests").json()["backtests"], [])

    def test_a_huge_period_is_refused_without_reading_the_catalog(self) -> None:
        r = self.preflight(self.basic, start="2010-01-01T00:00:00Z", end="2025-12-01T00:00:00Z")
        self.assertEqual(r.status_code, 422)
        # Patch D79: the early look can only refuse what is certain, a period above the size limit
        self.assertEqual(r.json()["error"], "kronos_backtest_too_large")

    def test_a_forecaster_that_is_off_is_a_clear_error(self) -> None:
        self.stub.close()
        r = self.preflight(self.basic)
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual(r.json()["error"], "forecaster_unavailable")
        self.assertIn("starts with the lab by itself", r.json()["message"])
        self.assertNotIn("docker", r.json()["message"])
        create = self.submit(self.basic)
        self.assertEqual(
            (create.status_code, create.json()["error"]), (503, "forecaster_unavailable")
        )
        self.assertEqual(self.c.get("/api/backtests").json()["backtests"], [])

    def test_a_forecaster_that_was_seen_and_left_still_allows_a_fully_cached_run(self) -> None:
        job = self.submit(self.basic).json()
        self.wait(job["id"], lambda j: j["phase"] == "queued" and self.inbox(j["id"]).exists())
        self.stub.close()
        again = self.preflight(self.basic)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["forecast"]["missing"], 0)
        self.assertFalse(again.json()["forecast"]["forecaster"]["reachable"])
        self.assertEqual(self.submit(self.basic).status_code, 202)

    def test_login_is_required(self) -> None:
        self.c.cookies.clear()
        self.assertEqual(self.preflight(self.basic).status_code, 401)


class TestBacktestFlow(Base):
    def test_the_job_waits_for_its_forecasts_then_goes_to_the_sandbox(self) -> None:
        self.stub.delay = 0.05
        r = self.submit(self.basic)
        self.assertEqual(r.status_code, 202, r.text)
        job = r.json()
        self.assertEqual((job["state"], job["phase"]), ("queued", "forecasting"))
        self.assertFalse(self.inbox(job["id"]).exists())  # the sandbox sees nothing yet
        self.assertIn("kronos", job["params"])
        self.assertEqual(job["params"]["kronos"]["blocks"][0]["every_n"], 5)
        self.assertIn("Kronos-small", job["params"]["kronos"]["model"])
        seen = self.wait(job["id"], lambda j: j["phase"] == "queued")
        self.assertEqual(seen["state"], "queued")
        raw = json.loads(self.inbox(job["id"]).read_text())
        table = raw["forecasts"]
        feed, every = kronos_table.parse(table)  # the sandbox accepts it
        self.assertEqual(every, {2: 5})
        self.assertEqual(feed.count, len(table["nodes"]["2"]))
        self.assertEqual(len(self.stub.requests), feed.count)
        self.assertEqual(raw["bar_type"], "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL")
        self.assertEqual(raw["kronos"]["forecasts"], feed.count)
        self.assertIn("backtest_create", self.audit_actions())
        entry = next(
            x
            for x in self.c.get("/api/audit").json()["entries"]
            if x["action"] == "backtest_create"
        )
        self.assertEqual(entry["detail"]["kronos_forecasts"], feed.count)

    def test_progress_is_reported_while_the_forecasts_are_computed(self) -> None:
        self.stub.delay = 0.1
        job = self.submit(self.basic).json()
        seen = self.wait(job["id"], lambda j: j["phase"] != "forecasting" or j["progress"] > 0)
        self.assertGreaterEqual(seen["progress"], 0.0)
        self.wait(job["id"], lambda j: j["phase"] == "queued")

    def test_a_rerun_is_a_cache_read(self) -> None:
        first = self.submit(self.basic).json()
        self.wait(first["id"], lambda j: j["phase"] == "queued")
        calls = len(self.stub.requests)
        second = self.submit(self.basic).json()
        self.wait(second["id"], lambda j: j["phase"] == "queued")
        self.assertEqual(len(self.stub.requests), calls)
        a = json.loads(self.inbox(first["id"]).read_text())["forecasts"]["nodes"]
        b = json.loads(self.inbox(second["id"]).read_text())["forecasts"]["nodes"]
        self.assertEqual(a, b)  # reproducible

    def test_a_different_seed_is_computed_again(self) -> None:
        first = self.submit(self.basic).json()
        self.wait(first["id"], lambda j: j["phase"] == "queued")
        calls = len(self.stub.requests)
        graph = golden_graph("kronos_basic")
        graph["nodes"][2]["params"]["seed"] = 8
        sid = self.c.post(
            "/api/strategies", json={"name": "seed 8", "graph": graph}, headers=self.env.mh
        ).json()["id"]
        other = self.submit(sid).json()
        self.wait(other["id"], lambda j: j["phase"] == "queued")
        self.assertGreater(len(self.stub.requests), calls)

    def test_cancel_while_forecasting(self) -> None:
        self.stub.delay = 0.3
        job = self.submit(self.basic).json()
        time.sleep(0.4)
        c = self.c.post(f"/api/backtests/{job['id']}/cancel", headers=self.env.mh)
        self.assertEqual(c.status_code, 200, c.text)
        got = self.c.get(f"/api/backtests/{job['id']}").json()
        self.assertEqual(got["state"], "cancelled")
        time.sleep(0.8)
        self.assertFalse(self.inbox(job["id"]).exists())  # it never reaches the sandbox
        self.assertEqual(self.c.get(f"/api/backtests/{job['id']}").json()["state"], "cancelled")
        n = len(self.stub.requests)
        time.sleep(0.5)
        self.assertEqual(len(self.stub.requests), n)  # and the work stopped

    def test_the_forecaster_dying_fails_the_job_with_a_clear_message(self) -> None:
        with mock.patch.object(forecast_prep, "BUSY_WAIT_S", 0.0):
            self.stub.delay = 0.02
            job = self.submit(self.basic).json()
            time.sleep(0.3)
            self.stub.close()
            done = self.wait(job["id"], lambda j: j["state"] == "failed")
        self.assertIn("stopped answering", done["error"])
        self.assertIn("cached", done["error"])
        self.assertFalse(self.inbox(job["id"]).exists())

    def test_a_plain_strategy_is_queued_at_once(self) -> None:
        job = self.submit(self.ema).json()
        self.assertEqual(job["phase"], "queued")
        self.assertTrue(self.inbox(job["id"]).exists())
        self.assertNotIn("forecasts", json.loads(self.inbox(job["id"]).read_text()))
        self.assertEqual(self.stub.requests, [])

    def test_the_job_file_stays_under_the_sandbox_limit(self) -> None:
        job = self.submit(self.basic).json()
        self.wait(job["id"], lambda j: j["phase"] == "queued")
        self.assertLess(self.inbox(job["id"]).stat().st_size, 2 * 1024 * 1024)


class TestRestartSweep(unittest.TestCase):
    def test_a_job_that_was_forecasting_is_failed_on_start(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = Database(root / "p.db")
            self.addCleanup(db.close)
            svc = BacktestService(db, root / "jobs", root)
            db.execute(
                "INSERT INTO backtests (id, source, name, code_sha256, params_json, state, phase, progress, created_at) "
                "VALUES ('a','compiled','x','h','{}','queued','forecasting',0.4,1)"
            )
            db.execute(
                "INSERT INTO backtests (id, source, name, code_sha256, params_json, state, phase, progress, created_at) "
                "VALUES ('b','compiled','x','h','{}','queued','queued',0,1)"
            )
            BacktestService(db, root / "jobs", root)
            self.assertEqual(db.one("SELECT state FROM backtests WHERE id='a'")["state"], "failed")
            self.assertIn(
                "interrupted", db.one("SELECT error FROM backtests WHERE id='a'")["error"]
            )
            self.assertEqual(db.one("SELECT state FROM backtests WHERE id='b'")["state"], "queued")
            self.assertIsNotNone(svc)


class TestDeployWarning(Base):
    def dep(self, sid: str) -> dict:
        return {
            "strategy_id": sid,
            "environment": "demo",
            "dry_run": True,
            "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
        }

    def test_no_warning_while_the_forecaster_answers(self) -> None:
        r = self.c.post("/api/deployments/sizing", json=self.dep(self.basic), headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["warnings"], [])

    def test_a_missing_forecaster_is_a_non_blocking_warning(self) -> None:
        self.stub.close()
        self.env.app.state.platform.forecasts._health = None
        r = self.c.post("/api/deployments/sizing", json=self.dep(self.basic), headers=self.env.mh)
        warn = r.json()["warnings"]
        self.assertEqual([w["code"] for w in warn], ["kronos_forecaster_unreachable"])
        self.assertEqual(warn[0]["severity"], "warning")
        self.assertIn("starts with the lab by itself", warn[0]["message"])
        self.assertNotIn("docker", warn[0]["message"])
        self.assertIn("no value", warn[0]["message"])

    def test_the_validate_only_answer_carries_it_and_still_validates(self) -> None:
        self.stub.close()
        self.env.app.state.platform.forecasts._health = None
        self.env.publish_node_status()
        self.env.set_mode("demo")
        r = self.c.post(
            "/api/deployments",
            json={**self.dep(self.basic), "validate_only": True},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["validated"])
        self.assertFalse(r.json()["written"])
        self.assertEqual(
            [w["code"] for w in r.json()["warnings"]], ["kronos_forecaster_unreachable"]
        )

    def test_a_plain_strategy_gets_no_warning(self) -> None:
        self.stub.close()
        self.env.app.state.platform.forecasts._health = None
        r = self.c.post("/api/deployments/sizing", json=self.dep(self.ema), headers=self.env.mh)
        self.assertEqual(r.json()["warnings"], [])


class TestNodeStatusSurface(unittest.TestCase):
    """
    The node reports the forecaster per deployment (`forecast`); the API shows it on the instance and as
    an alert, without touching the deployment's own state.
    """

    ROW = {
        "id": "d1",
        "instrument_count": 1,
        "instances": [{"slot": "ab", "instrument_id": "BTCUSDT-LINEAR.BYBIT"}],
    }

    def view(self, forecast: dict | None, multi: bool = False) -> dict:
        from platform_api.main import _with_node_state

        node = {"id": "d1", "state": "loaded", "error": None, "forecast": forecast}
        status = {"deployments": [node]} if multi else {"deployment": node}
        return _with_node_state(dict(self.ROW), status)

    def test_a_forecaster_problem_is_an_alert_not_an_error(self) -> None:
        for multi in (False, True):
            with self.subTest(multi=multi):
                got = self.view(
                    {"state": "unavailable", "message": "not reachable (X)", "forecasts": 0}, multi
                )
                self.assertEqual(got["instances"][0]["forecast"]["state"], "unavailable")
                self.assertEqual([a["kind"] for a in got["alerts"]], ["forecast"])
                self.assertIn(
                    "BTCUSDT: Kronos forecaster: not reachable (X)", got["alerts"][0]["text"]
                )
                self.assertEqual(got["node_state"], "loaded")
                self.assertIsNone(
                    got["node_error"]
                )  # the strategy runs; nothing trades on the block

    def test_a_healthy_or_absent_forecaster_adds_nothing(self) -> None:
        for forecast in ({"state": "ok", "message": "", "forecasts": 3}, None):
            got = self.view(forecast)
            self.assertEqual(got["alerts"], [])
            self.assertEqual(got["instances"][0]["forecast"], forecast)


class TestCacheCorruptionAfterOpen(Base):
    def test_preflight_recovers_on_the_next_request(self) -> None:
        import sqlite3

        svc = self.env.app.state.platform.forecasts
        first = svc.cache  # opened and healthy
        self.assertEqual(self.preflight(self.basic).status_code, 200)
        first.get_many = lambda keys: (_ for _ in ()).throw(
            sqlite3.DatabaseError("disk image is malformed")
        )  # type: ignore[assignment]
        r = self.preflight(self.basic)
        self.assertEqual((r.status_code, r.json()["error"]), (503, "forecast_cache_error"))
        again = self.preflight(self.basic)  # a fresh handle (open_cache) answers
        self.assertEqual(again.status_code, 200, again.text)
        self.assertIsNot(svc.cache, first)

    def test_a_preparation_that_hits_it_fails_with_a_clear_message_and_the_rerun_works(
        self,
    ) -> None:
        import sqlite3

        svc = self.env.app.state.platform.forecasts
        cache = svc.cache
        cache.put = lambda *a, **k: (_ for _ in ()).throw(sqlite3.DatabaseError("malformed"))  # type: ignore[assignment]
        job = self.submit(self.basic).json()
        done = self.wait(job["id"], lambda j: j["state"] == "failed")
        self.assertIn("forecast cache was damaged", done["error"])
        ok = self.submit(self.basic).json()
        self.wait(ok["id"], lambda j: j["phase"] == "queued")
        self.assertTrue(self.inbox(ok["id"]).exists())

    def test_a_stale_failure_does_not_close_the_fresh_handle(self) -> None:
        svc = self.env.app.state.platform.forecasts
        old = svc.cache
        svc._reset_cache(old)  # the first, real failure
        fresh = svc.cache
        self.assertIsNot(fresh, old)
        svc._reset_cache(
            old
        )  # a stale handler reports the same old handle (closed: ProgrammingError)
        svc._reset_cache(None)
        self.assertIs(svc._cache, fresh)
        self.assertEqual(fresh.count(), 0)  # still open and usable

    def test_a_cache_that_cannot_even_be_reopened_is_a_503_not_a_500(self) -> None:
        import sqlite3
        from unittest import mock

        svc = self.env.app.state.platform.forecasts
        svc._reset_cache(svc.cache)  # the next access reopens
        for error in (sqlite3.OperationalError("database or disk is full"), OSError("disk full")):
            with mock.patch.object(forecast_prep, "open_cache", side_effect=error):
                r = self.preflight(self.basic)
                self.assertEqual((r.status_code, r.json()["error"]), (503, "forecast_cache_error"))
        self.assertEqual(self.preflight(self.basic).status_code, 200)  # recovers when it can open


class TestReviewRound1(unittest.TestCase):
    def test_a_malformed_forecaster_url_does_not_stop_the_api(self) -> None:
        env = logged_in_env(forecaster_url="forecaster:8090")
        self.addCleanup(env.close)
        r = env.client.get("/api/settings/forecast")
        self.assertEqual(r.status_code, 200, r.text)
        status = r.json()["forecaster"]
        self.assertTrue(status["configured"])
        self.assertFalse(status["reachable"])
        self.assertIn("FORECASTER_URL is invalid", status["message"])
        self.assertEqual(env.client.get("/api/health").status_code, 200)

    def test_forecasts_are_refused_clearly_with_a_malformed_url(self) -> None:
        env = logged_in_env(forecaster_url="http://user:pw@forecaster:8090")
        self.addCleanup(env.close)
        svc = env.app.state.platform.forecasts
        self.assertIn("without credentials", svc._config_error)
        self.assertFalse(svc.client.configured)

    def test_the_cache_is_pruned_after_a_preparation(self) -> None:
        stub = StubForecaster()
        self.addCleanup(stub.close)
        env = logged_in_env(forecaster_url=stub.url)
        self.addCleanup(env.close)
        svc = env.app.state.platform.forecasts
        calls = []
        svc.cache.prune = lambda keep=0: calls.append(1) or 0  # type: ignore[assignment]
        cat = catalog_ops.open_catalog(env.config.catalog_dir)
        btc = fixtures.make_instrument()
        cat.write_instruments([btc])
        cat.write_bars(fixtures.make_bars(btc, 700))
        sid = env.client.post(
            "/api/strategies",
            json={"name": "k", "graph": golden_graph("kronos_basic")},
            headers=env.mh,
        ).json()["id"]
        job = env.client.post(
            "/api/backtests",
            json={"source": "strategy", "strategy_id": sid, **PERIOD},
            headers=env.mh,
        ).json()
        end = time.time() + 30
        while time.time() < end and not calls:
            time.sleep(0.05)
        self.assertTrue(calls, job)


if __name__ == "__main__":
    unittest.main()
