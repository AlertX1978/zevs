"""
Patch D45b through the HTTP API: the backtest path of a strategy with supplementary coins (Market bars blocks).

* `POST /api/backtests` for the feeds graphs through the REAL route path down to a completed job with trades
  (the sandbox's entry point `runner.main` runs on the job file the API wrote, against the same catalog), the
  job's `feeds`, the result's other coins, and the equality with a direct runtime reference (the D45a harness's
  way of driving the module: engine, payload from `feeds_plan`, `end` past the last bar);
* the refusals: `feed_data_missing` (history at the start, the whole range, the instrument), the instrument
  override (a feed coin, another product), the size limits; each creates nothing (row counts);
* the pre-flight (`other_coins`) and the coverage check / download per coin;
* Kronos on a feed: the forecast plan reads the coin's own series, per (coin, timeframe) counts, cache keys
  shared with a single-coin strategy, the totals and their limits;
* the D45c deploy refusal is still in place; a strategy without feeds has the
  documents it always had.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from platform_api import coverage, feeds_backtest, supplementary
from platform_api import forecast_prep as fp
from platform_api.compiler import compile_graph
from platform_api.tests.d45_graphs import (
    BTC,
    ETH,
    SOL,
    XRP,
    acceptance,
    e,
    feed_ema_cond,
    golden,
    n,
    simple,
)
from platform_api.tests.forecaster_stub import INFO
from platform_api.tests.helpers import setUpModule  # noqa: F401 - the socket guard
from platform_api.tests.test_d45_market_bars import used_feed_graph
from platform_api.tests.test_kronos_api import Base
from platform_worker import feed_history, fixtures, kronos_table

NS = 1_000_000_000
MIN = 60 * NS
HOUR = 60 * MIN
START = fixtures.T0_NS // HOUR * HOUR
MAIN_MIN = 480  # minutes of the traded coin's data


def iso(ns: int) -> str:
    return coverage.iso(ns // 1_000_000)


PERIOD = {"start": iso(START), "end": iso(START + MAIN_MIN * MIN)}


GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
FIXTURE = json.loads((GOLDEN / "trace_ema_cross.fixture.json").read_text())
# what differs between two API calls for the same request (the job's identity and the module's hashes)
VOLATILE = ("job_id", "code", "code_sha256", "graph_sha256", "compiler_version")


def with_main_kronos(doc: dict[str, Any]) -> dict[str, Any]:
    """
    The acceptance graph plus a Kronos block on the TRADED coin's 1-hour candles that gates the entry.
    """
    doc["nodes"] += [
        n("kr_sol", "kronos_forecast", lookback=16, horizon=10, samples=1, seed=7, every_n=1),
        n("kr_sol_up", "greater_than"),
        n("gz", "and"),
    ]
    doc["edges"] = [
        x for x in doc["edges"] if not (x["source"] == "go_all" and x["target"] == "buy")
    ]
    doc["edges"] += [
        e("sol", "bar_2", "kr_sol", "bar"),
        e("kr_sol", "close", "kr_sol_up", "a"),
        e("px_sh", "value", "kr_sol_up", "b"),
        e("go_all", "out", "gz", "a"),
        e("kr_sol_up", "out", "gz", "b"),
        e("gz", "out", "buy", "when"),
    ]
    return doc


def probe_graph() -> dict[str, Any]:
    return copy.deepcopy(golden("feeds_probe"))


def three_coin_graph() -> dict[str, Any]:
    doc = used_feed_graph([BTC, ETH, XRP])
    doc["nodes"] += [n("sl", "stop_loss", percent=0.3), n("tp", "take_profit", percent=0.3)]
    doc["nodes"] = [
        {**x, "params": {**x["params"], "qty": 0.1}} if x["id"] == "size" else x
        for x in doc["nodes"]
    ]
    return doc


def write_series(
    cat: Any,
    symbol: str,
    count: int,
    interval: str,
    start: int,
    seed: int,
    *,
    instrument: bool = True,
) -> Any:
    inst = fixtures.make_instrument(symbol)
    if instrument:
        cat.write_instruments([inst])
    if count:
        cat.write_bars(
            fixtures.make_bars(inst, count, interval=interval, start_ns=start, seed=seed)
        )
    return inst


class FeedBase(Base):
    """
    SOL (traded), BTC, ETH and XRP in the catalog, the stub forecaster, a few strategies. (Base's own BTC
    bars are not written: the series here start on an hour boundary.)
    """

    back_min = 300  # minutes of the other coins before the first SOL bar

    def setUp(self) -> None:
        from platform_api import catalog_ops

        from .forecaster_stub import StubForecaster
        from .helpers import logged_in_env

        self.stub = StubForecaster()
        self.addCleanup(self.stub.close)
        self.env = logged_in_env(forecaster_url=self.stub.url)
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.catalog = catalog_ops.open_catalog(self.env.config.catalog_dir)
        total = MAIN_MIN + self.back_min
        back = START - self.back_min * MIN
        write_series(self.catalog, "SOLUSDT", MAIN_MIN, "1-MINUTE", START, 3)
        write_series(self.catalog, "BTCUSDT", total, "1-MINUTE", back, 5)
        write_series(self.catalog, "ETHUSDT", total // 5, "5-MINUTE", back, 9)
        self.ema = self.make("EMA", golden("ema_cross"))
        self.probe = self.make("probe", probe_graph())

    def make(self, name: str, doc: dict[str, Any]) -> str:
        r = self.c.post("/api/strategies", json={"name": name, "graph": doc}, headers=self.env.mh)
        self.assertIn(r.status_code, (200, 201), r.text)
        return str(r.json()["id"])

    def req(self, sid: str, **kw: Any) -> dict[str, Any]:
        return {"source": "strategy", "strategy_id": sid, **PERIOD, **kw}

    def post(self, sid: str, **kw: Any) -> Any:
        return self.c.post("/api/backtests", json=self.req(sid, **kw), headers=self.env.mh)

    def pre(self, sid: str, **kw: Any) -> Any:
        return self.c.post(
            "/api/backtests/preflight", json=self.req(sid, **kw), headers=self.env.mh
        )

    def rows(self) -> dict[str, int]:
        """
        How many backtest jobs and deployments exist (a refusal must create none).
        """
        out: dict[str, int] = {}
        for path in ("/api/backtests", "/api/deployments"):
            doc = self.c.get(path).json()
            lists = (
                [doc] if isinstance(doc, list) else [v for v in doc.values() if isinstance(v, list)]
            )
            out[path] = sum(len(x) for x in lists)
        return out

    def finish(self, job_id: str, **meta: Any) -> dict[str, Any]:
        """
        A stand-in for the backtester container (the API image has no pandas, which the sandbox's reports
        need): it takes the job file the API wrote and publishes a finished result next to it. The real
        sandbox runs the same job in `platform_worker/tests/test_d45b_feed_backtest.py`
        (`TestTheJobTheApiWrites`, from the pinned fixture `golden/feeds_probe.job.json`).
        """
        cfg = self.env.config
        inbox = cfg.jobs_dir / "inbox" / f"{job_id}.json"
        job = json.loads(inbox.read_text())
        result = copy.deepcopy(FIXTURE["result"])
        result["meta"] = {**result.get("meta", {}), **meta}
        (cfg.jobs_dir / "results" / f"{job_id}.json").write_text(json.dumps(result))
        inbox.unlink()
        self.wait(job_id, lambda j: j["state"] == "completed")
        return job

    def submitted(self, sid: str, **kw: Any) -> tuple[str, dict[str, Any]]:
        r = self.post(sid, **kw)
        self.assertEqual(r.status_code, 202, r.text)
        job_id = r.json()["id"]
        self.wait(job_id, lambda j: j.get("phase") != "forecasting", timeout=60)
        return job_id, json.loads(self.inbox(job_id).read_text())

    def refused(self, r: Any, status: int, code: str) -> dict[str, Any]:
        self.assertEqual(r.status_code, status, r.text)
        body = r.json()
        body = body.get("detail", body)
        self.assertEqual(body["error"], code, body)
        return body  # type: ignore[no-any-return]


def stable(result: dict[str, Any]) -> dict[str, Any]:
    doc = json.loads(json.dumps(result))
    doc["meta"].pop("elapsed_secs", None)
    doc.pop("job", None)
    return doc


class TestBacktestThroughTheRoutes(FeedBase):
    def test_the_job_carries_the_feeds_from_the_compile(self) -> None:
        r = self.post(self.probe)
        self.assertEqual(r.status_code, 202, r.text)
        job = json.loads(self.inbox(r.json()["id"]).read_text())
        self.assertEqual(
            [(f["index"], f["node_id"], f["instrument_id"], f["bar_type"]) for f in job["feeds"]],
            [
                (1, "btc", BTC, f"{BTC}-1-MINUTE-LAST-EXTERNAL"),
                (2, "eth", ETH, f"{ETH}-5-MINUTE-LAST-EXTERNAL"),
            ],
        )
        self.assertLess(len(json.dumps({k: v for k, v in job.items() if k != "code"})), 4000)
        self.assertEqual(
            r.json()["params"]["feeds"], job["feeds"]
        )  # kept with the run's parameters
        # no bar travels in the job: the sandbox reads the catalog (only names and counts)
        for feed in job["feeds"]:
            self.assertFalse([v for v in feed.values() if isinstance(v, (list, dict))])

    def test_a_running_backtest_also_holds_the_other_coins_series(self) -> None:
        r = self.post(self.probe)
        self.assertEqual(r.status_code, 202, r.text)
        svc = self.env.app.state.platform.backtests
        self.assertEqual(len(svc.active_for(f"{BTC}-1-MINUTE-LAST-EXTERNAL")), 1)
        self.assertEqual(len(svc.active_for(f"{ETH}-5-MINUTE-LAST-EXTERNAL")), 1)
        self.assertEqual(svc.active_for(f"{XRP}-1-MINUTE-LAST-EXTERNAL"), [])
        # ... so deleting one of them from the catalog is refused while the job is queued
        r = self.c.delete(f"/api/data/catalog/{ETH}-5-MINUTE-LAST-EXTERNAL", headers=self.env.mh)
        self.assertEqual(r.status_code, 409, r.text)

    def test_the_trace_columns_map_back_to_the_nodes(self) -> None:
        from platform_api import backtest_export
        from platform_worker.tests.test_d45_market_bars import node_indices

        order = backtest_export.node_order(probe_graph())
        indices = node_indices(compile_graph(probe_graph()).code or "")
        self.assertIn("sma_b1", indices)
        for node_id in (
            "sma_s",
            "sma_b1",
            "sma_b5",
            "ema_b5",
            "sma_e",
            "mix1",
            "mix2",
            "up1",
            "go",
        ):
            self.assertEqual(order[indices[node_id]], node_id)  # blocks on every coin's candles
        job_id, job = self.submitted(self.probe)
        self.assertEqual(job["trace"]["node_order"], order)

    def test_a_client_cannot_choose_the_feeds(self) -> None:
        r = self.c.post(
            "/api/backtests", json=self.req(self.probe, feeds=[{"index": 1}]), headers=self.env.mh
        )
        self.assertEqual(r.status_code, 422, r.text)

    def test_the_job_is_the_pinned_fixture_the_sandbox_test_runs(self) -> None:
        job_id, job = self.submitted(self.probe)
        for key in VOLATILE:
            job.pop(key, None)
        path = GOLDEN / "feeds_probe.job.json"
        if os.environ.get("UPDATE_GOLDEN") == "1":
            path.write_text(json.dumps(job, indent=2, sort_keys=True) + "\n")
        self.assertEqual(job, json.loads(path.read_text()))
        self.assertEqual(job["start"], PERIOD["start"])
        self.assertEqual(self.c.get(f"/api/backtests/{job_id}").json()["state"], "queued")

    def test_a_finished_job_is_served_like_any_other(self) -> None:
        job_id, _job = self.submitted(self.probe)
        self.finish(job_id, instrument_id=SOL, feeds={"coins": [{"instrument_id": BTC}]})
        result = self.c.get(f"/api/backtests/{job_id}/result").json()
        self.assertEqual(result["meta"]["feeds"]["coins"][0]["instrument_id"], BTC)
        self.assertGreater(len(self.c.get(f"/api/backtests/{job_id}/trades").json()["trades"]), 0)
        self.assertEqual(self.c.get(f"/api/backtests/{job_id}/export").status_code, 200)
        self.assertEqual(
            self.c.get(f"/api/backtests/{job_id}").json()["params"]["feeds"][1]["node_id"], "eth"
        )

    def test_three_other_coins_are_three_feeds_of_the_job(self) -> None:
        sid = self.make("three", three_coin_graph())
        for sym in ("ETHUSDT", "XRPUSDT"):
            write_series(
                self.catalog,
                sym,
                MAIN_MIN + self.back_min,
                "1-MINUTE",
                START - self.back_min * MIN,
                9,
                instrument=sym == "XRPUSDT",
            )
        _job_id, job = self.submitted(sid)
        self.assertEqual([f["instrument_id"] for f in job["feeds"]], [BTC, ETH, XRP])
        self.assertEqual([f["index"] for f in job["feeds"]], [1, 2, 3])
        # the module the job carries is the pinned golden the sandbox test runs
        self.assertEqual(job["code"], (GOLDEN / "feeds_three.py").read_text())


class TestRefusals(FeedBase):
    def assert_nothing_created(self, before: dict[str, int]) -> None:
        self.assertEqual(self.rows(), before, "a refusal creates nothing")

    def test_missing_history_at_the_start_names_the_coin_and_the_range(self) -> None:
        # BTC has only 10 minutes before the first SOL bar (the strategy needs 25 + 2)
        from platform_api import catalog_ops

        catalog_ops.delete_series(self.env.config.catalog_dir, f"{BTC}-1-MINUTE-LAST-EXTERNAL")
        write_series(
            self.catalog,
            "BTCUSDT",
            MAIN_MIN + 10,
            "1-MINUTE",
            START - 10 * MIN,
            5,
            instrument=False,
        )
        before = self.rows()
        body = self.refused(self.post(self.probe), 409, "feed_data_missing")
        self.assertEqual([f["reason"] for f in body["feeds"]], ["history"])
        feed = body["feeds"][0]
        self.assertEqual((feed["feed"], feed["node_id"], feed["instrument_id"]), (1, "btc", BTC))
        self.assertIn("BTCUSDT (Market bars block 'btc')", body["message"])
        self.assertIn("history", body["message"])
        self.assertIn(
            "press Run backtest on the Backtest page", body["message"]
        )  # the main series' hint
        self.assertTrue(feed["missing"])  # the missing range is named
        self.assertEqual((feed["needed"], feed["present"]), (25, 10))
        self.assert_nothing_created(before)

    def test_a_series_absent_for_the_whole_range(self) -> None:
        from platform_api import catalog_ops

        catalog_ops.delete_series(self.env.config.catalog_dir, f"{ETH}-5-MINUTE-LAST-EXTERNAL")
        before = self.rows()
        body = self.refused(self.post(self.probe), 409, "feed_data_missing")
        self.assertEqual(
            [(f["instrument_id"], f["reason"]) for f in body["feeds"]], [(ETH, "absent")]
        )
        self.assertIn("no 5-MINUTE bars in the catalog for the requested period", body["message"])
        self.assert_nothing_created(before)

    def test_a_series_that_ended_before_the_range_is_absent_for_it(self) -> None:
        from platform_api import catalog_ops

        catalog_ops.delete_series(self.env.config.catalog_dir, f"{BTC}-1-MINUTE-LAST-EXTERNAL")
        write_series(
            self.catalog, "BTCUSDT", 600, "1-MINUTE", START - 600 * MIN, 5, instrument=False
        )  # all of it up to the first SOL bar: the history is there, the period is not
        body = self.refused(self.post(self.probe), 409, "feed_data_missing")
        self.assertEqual(body["feeds"][0]["reason"], "range")

    def test_a_coin_with_no_instrument_in_the_catalog(self) -> None:
        graph = probe_graph()
        for node in graph["nodes"]:
            if node["id"] == "eth":
                node["params"]["instrument_id"] = "ADAUSDT-LINEAR.BYBIT"
        sid = self.make("ada", graph)
        body = self.refused(self.post(sid), 409, "feed_data_missing")
        self.assertEqual(body["feeds"][0]["reason"], "instrument")
        self.assertIn("ADAUSDT", body["message"])

    def test_every_missing_coin_is_named(self) -> None:
        from platform_api import catalog_ops

        for series_name in (f"{BTC}-1-MINUTE-LAST-EXTERNAL", f"{ETH}-5-MINUTE-LAST-EXTERNAL"):
            catalog_ops.delete_series(self.env.config.catalog_dir, series_name)
        body = self.refused(self.post(self.probe), 409, "feed_data_missing")
        self.assertEqual({f["instrument_id"] for f in body["feeds"]}, {BTC, ETH})

    def test_holes_inside_the_period_are_not_a_refusal(self) -> None:
        from platform_api import catalog_ops

        catalog_ops.delete_series(self.env.config.catalog_dir, f"{BTC}-1-MINUTE-LAST-EXTERNAL")
        bars = fixtures.make_bars(
            fixtures.make_instrument("BTCUSDT"),
            MAIN_MIN + self.back_min,
            start_ns=START - self.back_min * MIN,
            seed=5,
        )
        self.catalog.write_bars([b for k, b in enumerate(bars) if k not in (400, 401, 402)])
        r = self.post(self.probe)
        self.assertEqual(r.status_code, 202, r.text)  # a hole runs like a late bar: not refused
        # ... and the coverage check reports them (a download would fill them)
        cov = self.c.post(
            "/api/coverage/check",
            json={"purpose": "backtest", "strategy_id": self.probe, **PERIOD},
            headers=self.env.mh,
        ).json()
        btc = next(s for s in cov["series"] if s["role"] == "feed" and s["instrument_id"] == BTC)
        self.assertEqual(btc["missing_bars"], 3)
        self.assertFalse(cov["complete"])

    def test_the_instrument_override_is_the_traded_coin_only(self) -> None:
        before = self.rows()
        body = self.refused(
            self.post(self.probe, instrument_id=BTC), 422, "feed_instrument_conflict"
        )
        self.assertIn("Market bars block 'btc'", body["message"])
        body = self.refused(
            self.post(self.probe, instrument_id="SOLUSDT-SPOT.BYBIT"),
            422,
            "feed_instrument_conflict",
        )
        self.assertIn("same product type", body["message"])
        self.assert_nothing_created(before)
        # the pre-flight and the coverage check say the same
        self.refused(self.pre(self.probe, instrument_id=ETH), 422, "feed_instrument_conflict")
        r = self.c.post(
            "/api/coverage/check",
            json={"purpose": "backtest", "strategy_id": self.probe, "instrument_id": BTC, **PERIOD},
            headers=self.env.mh,
        )
        self.refused(r, 422, "feed_instrument_conflict")

    def test_another_traded_coin_is_accepted(self) -> None:
        write_series(self.catalog, "XRPUSDT", MAIN_MIN, "1-MINUTE", START, 13)
        r = self.post(self.probe, instrument_id=XRP)
        self.assertEqual(r.status_code, 202, r.text)
        job = json.loads(self.inbox(r.json()["id"]).read_text())
        self.assertEqual(job["instrument_id"], XRP)  # the override is the MAIN coin
        self.assertEqual([f["instrument_id"] for f in job["feeds"]], [BTC, ETH])

    def test_too_many_bars_is_refused_before_a_job_exists(self) -> None:
        before = self.rows()
        with mock.patch.object(feed_history, "MAX_TOTAL_BARS", 700):
            body = self.refused(self.post(self.probe), 422, "feeds_too_many_bars")
        self.assertIn("limit is 700", body["message"])
        self.assertGreater(body["bars"], 700)
        self.assert_nothing_created(before)

    def test_the_deploy_check_is_no_longer_the_temporary_refusal(self) -> None:
        # D45c replaced the D45a refusal: this environment's registry has no other coin, so that is the refusal
        self.env.publish_node_status(capabilities=["timeframe_blocks", "extra_feeds"])
        self.env.set_mode("demo")
        r = self.c.post(
            "/api/deployments",
            json={
                "strategy_id": self.probe,
                "environment": "demo",
                "dry_run": True,
                "validate_only": True,
                "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
            },
            headers=self.env.mh,
        )
        self.refused(r, 422, "feed_instrument_unavailable")
        self.assertNotEqual(r.json()["error"], supplementary.CODE)


class TestPreflightAndCoverage(FeedBase):
    def test_the_pre_flight_reports_the_other_coins(self) -> None:
        r = self.pre(self.probe)
        self.assertEqual(r.status_code, 200, r.text)
        doc = r.json()
        self.assertTrue(doc["checked"])
        other = doc["other_coins"]
        self.assertTrue(other["data_ok"])
        self.assertEqual([c["instrument_id"] for c in other["coins"]], [BTC, ETH])
        self.assertEqual(other["problems"], [])

    def test_the_pre_flight_warns_when_a_coins_data_is_missing(self) -> None:
        from platform_api import catalog_ops

        catalog_ops.delete_series(self.env.config.catalog_dir, f"{ETH}-5-MINUTE-LAST-EXTERNAL")
        doc = self.pre(self.probe).json()
        self.assertFalse(doc["other_coins"]["data_ok"])
        warning = next(w for w in doc["warnings"] if w["code"] == "feed_data_missing")
        self.assertIn("ETHUSDT (Market bars block 'eth')", warning["message"])

    def test_sizing_warnings_use_the_traded_coins_lot_and_tick(self) -> None:
        graph = probe_graph()
        for node in graph["nodes"]:
            if node["id"] == "size":
                node["params"] = {"mode": "fixed_qty", "qty": 0.0004}  # below the lot step 0.001
        sid = self.make("tiny", graph)
        warnings = self.pre(sid).json()["warnings"]
        self.assertTrue(
            any("0.001" in w["message"] or "min" in w["message"].lower() for w in warnings),
            warnings,
        )

    def test_the_coverage_document_per_coin(self) -> None:
        doc = self.c.post(
            "/api/coverage/check",
            json={"purpose": "backtest", "strategy_id": self.probe, **PERIOD},
            headers=self.env.mh,
        ).json()
        by = {(s["role"], s.get("instrument_id", SOL)): s for s in doc["series"]}
        self.assertEqual(set(by), {("base", SOL), ("feed", BTC), ("feed", ETH)})
        btc, eth = by[("feed", BTC)], by[("feed", ETH)]
        self.assertEqual(
            (btc["interval"], btc["node_id"], btc["symbol"]), ("1-MINUTE", "btc", "BTCUSDT")
        )
        self.assertEqual((eth["interval"], eth["node_id"]), ("5-MINUTE", "eth"))
        self.assertEqual(
            btc["start"], iso(START - 28 * MIN)
        )  # the history the strategy asks (25 + 2)
        self.assertEqual(btc["end"], PERIOD["end"])
        self.assertIn("BTCUSDT (Market bars block 'btc')", btc["message"])
        self.assertTrue(doc["complete"])
        self.assertEqual(doc["other_coins"], ["BTCUSDT", "ETHUSDT"])

    def test_the_coverage_document_of_a_strategy_without_feeds_is_unchanged(self) -> None:
        doc = self.c.post(
            "/api/coverage/check",
            json={"purpose": "backtest", "strategy_id": self.ema, **PERIOD},
            headers=self.env.mh,
        ).json()
        self.assertNotIn("other_coins", doc)
        self.assertEqual([s["role"] for s in doc["series"]], ["base"])
        for s in doc["series"]:
            for key in ("instrument_id", "node_id", "message"):
                self.assertNotIn(key, s)
        self.assertEqual(
            sorted(doc),
            sorted(
                [
                    "purpose",
                    "instrument_id",
                    "applicable",
                    "native_warmup",
                    "series",
                    "missing_total_bars",
                    "missing_series",
                    "estimated_requests",
                    "auto_download",
                    "auto_download_max_klines",
                    "complete",
                ]
            ),
        )

    def test_a_missing_series_is_offered_and_downloaded_per_coin(self) -> None:
        from platform_api import catalog_ops

        catalog_ops.delete_series(self.env.config.catalog_dir, f"{ETH}-5-MINUTE-LAST-EXTERNAL")
        body = {"purpose": "backtest", "strategy_id": self.probe, **PERIOD}
        doc = self.c.post("/api/coverage/check", json=body, headers=self.env.mh).json()
        eth = next(s for s in doc["series"] if s.get("instrument_id") == ETH)
        self.assertGreater(eth["missing_bars"], 0)
        self.assertTrue(doc["auto_download"])  # small: no question asked (the existing limit rule)
        started: list[Any] = []

        async def fake_run(request, catalog, base, progress, cancelled, client=None):  # type: ignore[no-untyped-def]
            started.append(request)
            return {"ETHUSDT": {"bars_fetched": 1, "bars_added": 1}}

        with mock.patch("platform_api.data_jobs.run_download", fake_run):
            r = self.c.post("/api/coverage/download", json=body, headers=self.env.mh)
            self.assertEqual(r.status_code, 202, r.text)
            jobs = r.json()["jobs"]
            self.assertEqual([j["interval"] for j in jobs], ["5-MINUTE"])
            deadline = time.time() + 5
            while time.time() < deadline and not started:
                time.sleep(0.02)
        listed = self.c.get("/api/data/jobs").json()["jobs"]
        self.assertEqual(listed[0]["params"]["symbols"], ["ETHUSDT"])  # the coin's own symbol
        self.assertEqual(listed[0]["params"]["product"], "LINEAR")
        self.assertEqual(listed[0]["params"]["interval"], "5-MINUTE")

    def test_the_download_reuses_a_running_job_of_the_other_coin(self) -> None:
        from platform_api import catalog_ops

        catalog_ops.delete_series(self.env.config.catalog_dir, f"{ETH}-5-MINUTE-LAST-EXTERNAL")
        gate = threading.Event()

        async def fake_run(request, catalog, base, progress, cancelled, client=None):  # type: ignore[no-untyped-def]
            while not gate.is_set():
                await asyncio.sleep(0.01)
            return {"ETHUSDT": {"bars_fetched": 1, "bars_added": 1}}

        body = {"purpose": "backtest", "strategy_id": self.probe, **PERIOD}
        with mock.patch("platform_api.data_jobs.run_download", fake_run):
            first = self.c.post("/api/coverage/download", json=body, headers=self.env.mh).json()
            again = self.c.post("/api/coverage/download", json=body, headers=self.env.mh).json()
            gate.set()
        self.assertFalse(first["jobs"][0]["reused"])
        self.assertTrue(again["jobs"][0]["reused"])


class TestKronosOnAFeed(FeedBase):
    back_min = 1300

    def setUp(self) -> None:
        super().setUp()
        write_series(self.catalog, "BTCUSDT", 40, "1-HOUR", START - 30 * HOUR, 21, instrument=False)
        self.accept = self.make("acceptance", acceptance())

    def test_the_plan_reads_the_coins_own_series(self) -> None:
        info = compile_graph(acceptance()).info
        rows = feeds_backtest.kronos_rows(info)
        assert rows is not None
        blocks = fp.resolve_blocks(rows, None, "1-MINUTE", SOL)
        (block,) = blocks
        self.assertEqual(
            (block.bar_type, block.bar_ns, block.instrument_id, block.feed, block.interval),
            (f"{BTC}-1-HOUR-LAST-EXTERNAL", HOUR, BTC, 1, "1-HOUR"),
        )
        self.assertEqual((block.src_bar_type, block.src_ns), (f"{BTC}-1-MINUTE-LAST-EXTERNAL", MIN))
        self.assertEqual(block.to_json()["instrument_id"], BTC)

    def test_a_backtest_prepares_forecasts_from_the_other_coins_candles(self) -> None:
        r = self.post(self.accept)
        self.assertEqual(r.status_code, 202, r.text)
        job_id = r.json()["id"]
        self.wait(job_id, lambda j: j.get("phase") != "forecasting", timeout=60)
        job = json.loads(self.inbox(job_id).read_text())
        self.assertEqual(job["feeds"][0]["history_bars"], 1079)
        table = job["forecasts"]
        (index,) = table["nodes"]
        self.assertEqual(table["meta"]["series"][index], f"{BTC}-1-HOUR-LAST-EXTERNAL")
        self.assertGreater(len(table["nodes"][index]), 5)
        for row in table["nodes"][index]:
            self.assertEqual(row[0] % HOUR, 0)  # made on an hourly candle's open
        self.assertTrue(self.stub.requests)
        window = self.stub.requests[0]
        self.assertEqual(window["interval_seconds"], 3600)
        # the candles the forecaster saw are BTC's hourly candles
        bars = fixtures.make_bars(
            fixtures.make_instrument("BTCUSDT"),
            40,
            interval="1-HOUR",
            start_ns=START - 30 * HOUR,
            seed=21,
        )
        closes = {round(float(b.close), 2) for b in bars}
        self.assertTrue(all(round(c["close"], 2) in closes for c in window["candles"]))
        self.assertEqual(table["every"], {index: 1})

    def test_a_kronos_block_on_the_coins_base_series_is_not_listed_twice(self) -> None:
        graph = acceptance()
        for edge in graph["edges"]:
            if edge["target"] == "kr":
                edge["source_port"] = "bar"  # the coin's 1-MINUTE series, not its 1-HOUR candles
        sid = self.make("kronos on the base series", graph)
        doc = self.c.post(
            "/api/coverage/check",
            json={"purpose": "backtest", "strategy_id": sid, **PERIOD},
            headers=self.env.mh,
        ).json()
        mine = [s for s in doc["series"] if s.get("instrument_id") == BTC]
        self.assertEqual([(s["role"], s["interval"]) for s in mine], [("feed", "1-MINUTE")])
        # ... and with the block on the hourly candles both series are listed
        doc = self.c.post(
            "/api/coverage/check",
            json={"purpose": "backtest", "strategy_id": self.accept, **PERIOD},
            headers=self.env.mh,
        ).json()
        roles = sorted(
            (s["role"], s["interval"]) for s in doc["series"] if s.get("instrument_id") == BTC
        )
        self.assertEqual(roles, [("feed", "1-MINUTE"), ("kronos", "1-HOUR")])
        self.assertEqual(doc["other_coins"], ["BTCUSDT"])

    def test_the_pre_flight_counts_per_coin_and_timeframe(self) -> None:
        graph = with_main_kronos(acceptance())
        sid = self.make("two kronos", graph)
        doc = self.pre(sid).json()["forecast"]
        keys = [(t.get("instrument_id", SOL), t["interval"]) for t in doc["timeframes"]]
        self.assertEqual(sorted(keys), sorted([(SOL, "1-HOUR"), (BTC, "1-HOUR")]))
        self.assertEqual(doc["forecasts"], sum(t["forecasts"] for t in doc["timeframes"]))
        feed_block = next(b for b in doc["blocks"] if b.get("feed"))
        self.assertEqual((feed_block["instrument_id"], feed_block["interval"]), (BTC, "1-HOUR"))
        main_block = next(b for b in doc["blocks"] if not b.get("feed"))
        self.assertNotIn(
            "instrument_id", main_block
        )  # the traded coin's block is described as before

    def test_the_cache_is_shared_with_a_single_coin_strategy_on_that_coin(self) -> None:
        rows = feeds_backtest.kronos_rows(compile_graph(acceptance()).info)
        assert rows is not None
        (block,) = fp.resolve_blocks(rows, None, "1-MINUTE", SOL)
        start_ns, end_ns = START, START + MAIN_MIN * MIN
        got, first, _info = fp.read_block_series(
            self.env.config.catalog_dir,
            block,
            block.src_bar_type,
            block.src_ns,
            start_ns,
            end_ns,
            16,
        )
        pin = {"model": INFO["model"], "revision": INFO["revision"]}
        multi = fp.build_plan(
            series=[],
            run_first=0,
            bar_type=f"{SOL}-1-MINUTE-LAST-EXTERNAL",
            bar_ns=MIN,
            blocks=[block],
            pin=pin,
            cache=None,
            extra={block.bar_type: (got, first)},
        )
        single_block = fp.Block(
            index=2,
            node_id="kr",
            lookback=16,
            horizon=10,
            samples=1,
            seed=42,
            every=1,
            every_source="node",
        )
        single = fp.build_plan(
            series=got,
            run_first=first,
            bar_type=block.bar_type,
            bar_ns=HOUR,
            blocks=[single_block],
            pin=pin,
            cache=None,
        )
        a = {j.open_ns: j.key for j in multi.jobs}
        b = {j.open_ns: j.key for j in single.jobs}
        shared = set(a) & set(b)
        self.assertGreaterEqual(len(shared), 5)
        for t in shared:
            self.assertEqual(a[t], b[t], t)

    def test_the_limits_apply_to_the_total_over_the_coins(self) -> None:
        graph = with_main_kronos(acceptance())
        sid = self.make("two kronos limit", graph)
        total = self.pre(sid).json()["forecast"]["forecasts"]
        with mock.patch.object(fp, "MAX_FORECASTS", total - 1):
            r = self.pre(sid)
        self.assertEqual(r.status_code, 422, r.text)
        self.assertIn("kronos_too_many_forecasts", r.text)

    def test_a_missing_hour_of_the_coin_is_rebuilt_from_its_minutes(self) -> None:
        rows = feeds_backtest.kronos_rows(compile_graph(acceptance()).info)
        assert rows is not None
        (block,) = fp.resolve_blocks(rows, None, "1-MINUTE", SOL)
        from platform_api import catalog_ops

        catalog_ops.delete_series(self.env.config.catalog_dir, block.bar_type)
        got, _first, info = fp.read_block_series(
            self.env.config.catalog_dir,
            block,
            block.src_bar_type,
            block.src_ns,
            START,
            START + 400 * MIN,
            16,
        )
        self.assertEqual(info["source"], "aggregated")  # from BTC's 1-minute series, not from SOL's
        self.assertTrue(got)

    def test_kronos_rows_of_the_traded_coin_are_left_as_they_are(self) -> None:
        info = compile_graph(golden("kronos_basic")).info
        self.assertEqual(feeds_backtest.kronos_rows(info), info["kronos"])
        self.assertIsNone(feeds_backtest.kronos_rows({}))

    def test_kronos_table_parses_in_the_sandbox(self) -> None:
        feed, every = kronos_table.parse(
            {"version": 1, "every": {"2": 1}, "nodes": {"2": [[1, 1.0, 2.0, 3.0, 1.0, None]]}}
        )
        self.assertEqual((feed.count, every), (1, {2: 1}))


class TestStrategiesWithoutFeedsAreUnchanged(FeedBase):
    def test_create_and_preflight_documents(self) -> None:
        r = self.pre(self.ema)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(sorted(r.json()), ["checked", "warnings"])
        r = self.post(self.ema)
        self.assertEqual(r.status_code, 202, r.text)
        job = json.loads(self.inbox(r.json()["id"]).read_text())
        self.assertNotIn("feeds", job)
        self.assertNotIn("feeds", r.json()["params"])

    def test_the_job_helpers_have_nothing_for_them(self) -> None:
        info = compile_graph(golden("ema_cross")).info
        self.assertEqual(feeds_backtest.job_feeds(info), [])
        self.assertIsNone(feeds_backtest.override_problem(info, BTC))
        self.assertEqual(coverage.feed_requirements(info, 0, 10), [])


del Path


class TestTheHistoryWindowIsTheSandboxs(FeedBase):
    """
    B1 of review round 1: the coverage check and the 409 check use the window the sandbox enforces. The sandbox
    cuts the history at the open of the FIRST MAIN BAR, which closes at or after the start: with main data before
    the start that is `start - main bar length`, so the window the coverage check asks to download starts earlier
    the longer the main bars are.
    """

    def graph(self, interval: str) -> dict[str, Any]:
        return simple(
            feeds={"btc": {"instrument_id": BTC, "interval": "1-MINUTE"}},
            body=feed_ema_cond(("btc", "bar"), period=200),
            main_intervals={"interval": interval},
        )

    def scenario(self, interval: str) -> tuple[str, dict[str, Any]]:
        from platform_api import catalog_ops

        sid = self.make(f"main {interval}", self.graph(interval))
        step = {"1-MINUTE": MIN, "5-MINUTE": 5 * MIN, "1-HOUR": HOUR}[interval]
        cat_dir = self.env.config.catalog_dir
        for bar_type in (f"{SOL}-{interval}-LAST-EXTERNAL", f"{BTC}-1-MINUTE-LAST-EXTERNAL"):
            try:
                catalog_ops.delete_series(cat_dir, bar_type)
            except catalog_ops.SeriesNotFound:
                pass
        sol = fixtures.make_instrument("SOLUSDT")
        # main data from well before the start: the first main bar that is loaded closes AT the start
        count = (MAIN_MIN * MIN) // step + 40
        self.catalog.write_bars(
            fixtures.make_bars(sol, count, interval=interval, start_ns=START - 40 * step, seed=3)
        )
        cov = self.c.post(
            "/api/coverage/check",
            json={"purpose": "backtest", "strategy_id": sid, **PERIOD},
            headers=self.env.mh,
        ).json()
        feed = next(s for s in cov["series"] if s["role"] == "feed")
        first = coverage.parse_iso_ms(feed["start"]) * 1_000_000
        last = coverage.parse_iso_ms(feed["end"]) * 1_000_000
        # BTC exactly where the coverage check asks for it: nothing before, nothing after
        btc = fixtures.make_instrument("BTCUSDT")
        self.catalog.write_bars(
            fixtures.make_bars(btc, (last - first) // MIN, start_ns=first, seed=5)
        )
        return sid, {"start": first, "end": last, "step": step}

    def sandbox_window(self, sid: str, interval: str) -> tuple[dict[str, Any], int]:
        """
        What the sandbox asks for: the strategy's `feeds_plan` at the open of the first loaded main bar.
        """
        from nautilus_trader.model import NautilusDataType
        from nautilus_trader.persistence import ParquetDataCatalog

        from platform_worker.sandbox import load_strategy_module

        job_code = compile_graph(self.graph(interval)).code or ""
        module = load_strategy_module(job_code)
        bar_type = f"{SOL}-{interval}-LAST-EXTERNAL"
        mains = ParquetDataCatalog(str(self.env.config.catalog_dir)).query(
            NautilusDataType.Bar,
            identifiers=[bar_type],
            start=coverage.parse_iso_ms(PERIOD["start"]) * 1_000_000,
            end=coverage.parse_iso_ms(PERIOD["end"]) * 1_000_000,
        )
        mains = sorted(mains, key=lambda b: int(b.ts_event))
        step = {"1-MINUTE": MIN, "5-MINUTE": 5 * MIN, "1-HOUR": HOUR}[interval]
        strategy = module.create_strategy(SOL, bar_type, {})
        plan = strategy.feeds_plan(int(mains[0].ts_event) - step)
        return plan, len(mains)

    def test_the_download_window_covers_the_sandbox_window_for_every_main_interval(self) -> None:
        for interval in ("1-MINUTE", "5-MINUTE", "1-HOUR"):
            with self.subTest(main=interval):
                sid, window = self.scenario(interval)
                plan, mains = self.sandbox_window(sid, interval)
                (row,) = plan["feeds"]
                self.assertGreaterEqual(
                    plan["from_ns"], window["start"]
                )  # inside what is downloaded
                self.assertEqual(row["cut_ns"] - row["bars"] * row["base_ns"], plan["from_ns"])
                # the data the coverage check asks for is enough for the sandbox: the 409 check says yes,
                # the pre-flight says yes, the route accepts, and the sandbox's own loader accepts it
                doc = self.pre(sid).json()
                self.assertTrue(doc["other_coins"]["data_ok"], doc["other_coins"])
                self.assertEqual(self.post(sid).status_code, 202)
                from platform_worker import runner

                feeds = feed_history.load(
                    feed_history.catalog_reader(str(self.env.config.catalog_dir)),
                    plan,
                    {},
                    int(plan["feeds"][0]["cut_ns"]) + mains * window["step"],
                    mains,
                )
                self.assertGreaterEqual(len(feeds[1].history), row["need"])
                del runner

    def test_one_bar_less_than_the_window_is_a_409_not_a_failed_job(self) -> None:
        sid, window = self.scenario("1-HOUR")
        from platform_api import catalog_ops

        catalog_ops.delete_series(self.env.config.catalog_dir, f"{BTC}-1-MINUTE-LAST-EXTERNAL")
        btc = fixtures.make_instrument("BTCUSDT")
        # starting one hour after the window start: the 200-bar history is short by about 60 bars of it
        self.catalog.write_bars(
            fixtures.make_bars(
                btc,
                (window["end"] - window["start"]) // MIN - 60,
                start_ns=window["start"] + 60 * MIN,
                seed=5,
            )
        )
        body = self.refused(self.post(sid), 409, "feed_data_missing")
        self.assertEqual(body["feeds"][0]["reason"], "history")

    def test_the_download_body_of_the_coverage_check_starts_at_that_window(self) -> None:
        from platform_api import catalog_ops

        sid = self.make("main 1h download", self.graph("1-HOUR"))
        catalog_ops.delete_series(self.env.config.catalog_dir, f"{BTC}-1-MINUTE-LAST-EXTERNAL")
        cov = self.c.post(
            "/api/coverage/check",
            json={"purpose": "backtest", "strategy_id": sid, **PERIOD},
            headers=self.env.mh,
        ).json()
        feed = next(s for s in cov["series"] if s["role"] == "feed")
        bodies = coverage.download_bodies(cov)
        body = next(b for b in bodies if b["symbols"] == ["BTCUSDT"])
        # the history is counted back from one MAIN bar before the start (an hour here), not from the start
        self.assertEqual(body["start"], feed["start"])
        need = compile_graph(self.graph("1-HOUR")).info["feeds"][0]["history_bars"]
        expected = coverage.parse_iso_ms(PERIOD["start"]) - 3_600_000 - (need + 2) * 60_000
        self.assertEqual(coverage.parse_iso_ms(feed["start"]), expected)


class TestTheFirstMainOpenHasNoHorizon(FeedBase):
    """
    Patch D45d, N6: the API's view of the first main bar (the sandbox's history cut) is the sandbox's for any
    distance. The first version looked only 1,000 main bars past the start and fell back to `start - bar`.
    """

    def replace_main(self, *runs: tuple[int, int]) -> int | None:
        """
        Replace SOL's 1-minute series with `(start_ns, count)` runs; returns the true first close at or after
        the period's start, read straight from the catalog the way the sandbox loads the main bars.
        """
        from nautilus_trader.model import NautilusDataType
        from nautilus_trader.persistence import ParquetDataCatalog

        from platform_api import catalog_ops

        catalog_ops.delete_series(self.env.config.catalog_dir, f"{SOL}-1-MINUTE-LAST-EXTERNAL")
        sol = fixtures.make_instrument("SOLUSDT")
        for start, count in runs:
            self.catalog.write_bars(
                fixtures.make_bars(sol, count, interval="1-MINUTE", start_ns=start, seed=3)
            )
        bars = ParquetDataCatalog(str(self.env.config.catalog_dir)).query(
            NautilusDataType.Bar,
            identifiers=[f"{SOL}-1-MINUTE-LAST-EXTERNAL"],
            start=START,
            end=START + 10_000_000 * MIN,
        )
        return min((int(b.ts_event) for b in bars), default=None)

    def first_open(self) -> int:
        return feeds_backtest.first_main_open(
            self.env.config.catalog_dir, SOL, "1-MINUTE", START // 1_000_000
        )

    def test_the_first_bar_far_beyond_a_thousand_main_bars(self) -> None:
        for after in (50, 999, 1001, 1500, 3000, 12_000):
            with self.subTest(main_bars_after_the_start=after):
                first_close = self.replace_main((START + after * MIN, 30))
                assert first_close is not None
                self.assertGreaterEqual(first_close, START + after * MIN)
                self.assertEqual(self.first_open(), first_close // 1_000_000 - 60_000)

    def test_a_hole_inside_the_series_longer_than_the_old_horizon(self) -> None:
        first_close = self.replace_main((START - 300 * MIN, 100), (START + 4500 * MIN, 50))
        assert first_close is not None
        self.assertGreater(first_close, START + 4500 * MIN)
        self.assertEqual(self.first_open(), first_close // 1_000_000 - 60_000)

    def test_data_that_starts_before_the_start_is_found_at_the_start(self) -> None:
        first_close = self.replace_main((START - 500 * MIN, 2000))
        assert first_close is not None
        self.assertLess(first_close - START, 2 * MIN)
        self.assertEqual(self.first_open(), first_close // 1_000_000 - 60_000)

    def test_a_first_bar_after_the_period_ends_is_not_a_main_bar_of_the_run(self) -> None:
        first_close = self.replace_main((START + 3000 * MIN, 30))
        assert first_close is not None
        end = (START + 2000 * MIN) // 1_000_000
        start = START // 1_000_000
        cat = self.env.config.catalog_dir
        self.assertEqual(
            feeds_backtest.first_main_open(cat, SOL, "1-MINUTE", start, end), start - 60_000
        )
        # an end after the first bar finds it, as without an end
        late_end = (START + 4000 * MIN) // 1_000_000
        self.assertEqual(
            feeds_backtest.first_main_open(cat, SOL, "1-MINUTE", start, late_end),
            first_close // 1_000_000 - 60_000,
        )

    def test_the_search_windows_are_capped_and_stay_inside_the_end(self) -> None:
        from nautilus_trader.persistence import ParquetDataCatalog

        from platform_api import catalog_ops, gaps

        catalog_ops.delete_series(self.env.config.catalog_dir, f"{SOL}-1-MINUTE-LAST-EXTERNAL")
        sol = fixtures.make_instrument("SOLUSDT")
        bars = fixtures.make_bars(
            sol, 9400, interval="1-MINUTE", start_ns=START - 300 * MIN, seed=3
        )
        # ONE file with a hole of 9,000 bars inside it (separate files would be jumped over, not searched)
        kept = [b for b in bars if not START <= int(b.ts_event) < START + 9000 * MIN]
        self.catalog.write_bars(kept)
        first_close = min(int(b.ts_event) for b in kept if int(b.ts_event) >= START)
        seen: list[tuple[int, int]] = []
        real = ParquetDataCatalog.query

        def spy(self_: Any, *a: Any, **kw: Any) -> Any:
            seen.append((kw["start"], kw["end"]))
            return real(self_, *a, **kw)

        window = 10 * MIN
        bar_type = f"{SOL}-1-MINUTE-LAST-EXTERNAL"
        with mock.patch.object(ParquetDataCatalog, "query", spy):
            found = gaps.first_stored_close(self.env.config.catalog_dir, bar_type, START, window)
        self.assertEqual(found, first_close)
        self.assertGreater(len(seen), 3)
        self.assertLessEqual(
            max(b - a for a, b in seen), 64 * window
        )  # capped, not doubling for ever
        seen.clear()
        with mock.patch.object(ParquetDataCatalog, "query", spy):
            none = gaps.first_stored_close(
                self.env.config.catalog_dir, bar_type, START, window, START + 5000 * MIN
            )
        self.assertIsNone(none)  # the first bar is after the end
        self.assertLessEqual(max(b for _, b in seen), START + 5000 * MIN)

    def test_no_stored_close_at_or_after_the_start_is_the_earliest_possible(self) -> None:
        self.assertIsNone(self.replace_main((START - 500 * MIN, 400)))  # all of it before the start
        self.assertEqual(self.first_open(), START // 1_000_000 - 60_000)

    def test_no_series_and_no_catalog_are_the_earliest_possible_too(self) -> None:
        from platform_api import catalog_ops

        catalog_ops.delete_series(self.env.config.catalog_dir, f"{SOL}-1-MINUTE-LAST-EXTERNAL")
        self.assertEqual(self.first_open(), START // 1_000_000 - 60_000)
        self.assertEqual(
            feeds_backtest.first_main_open(
                self.env.config.catalog_dir / "nowhere", SOL, "1-MINUTE", START // 1_000_000
            ),
            START // 1_000_000 - 60_000,
        )

    def test_the_history_window_follows_a_late_first_main_bar(self) -> None:
        """
        With the traded coin's data starting 2,000 bars after the requested start, the history the 409 check
        needs ends before THAT bar, not before the start: BTC data that stops at the start is refused,
        BTC data that reaches the first main bar is accepted (the old horizon accepted the first and refused
        the second).
        """
        from platform_api import catalog_ops

        self.replace_main((START + 2000 * MIN, 30))
        info = compile_graph(probe_graph()).info
        cat_dir = self.env.config.catalog_dir
        for bar_type in (f"{BTC}-1-MINUTE-LAST-EXTERNAL", f"{ETH}-5-MINUTE-LAST-EXTERNAL"):
            catalog_ops.delete_series(cat_dir, bar_type)
        btc, eth = fixtures.make_instrument("BTCUSDT"), fixtures.make_instrument("ETHUSDT")
        # both coins stop at the requested start (2,000 bars before the first main bar): history missing
        self.catalog.write_bars(fixtures.make_bars(btc, 400, start_ns=START - 300 * MIN, seed=5))
        self.catalog.write_bars(
            fixtures.make_bars(eth, 80, interval="5-MINUTE", start_ns=START - 300 * MIN, seed=9)
        )
        problems = feeds_backtest.data_problems(
            cat_dir,
            info,
            START // 1_000_000,
            (START + 2100 * MIN) // 1_000_000,
            int(time.time() * 1000),
            instrument_id=SOL,
            interval="1-MINUTE",
        )
        self.assertTrue(problems, "the coins' history before the first main bar is missing")
        # extend both coins up to the first main bar: nothing is missing before it
        catalog_ops.delete_series(cat_dir, f"{BTC}-1-MINUTE-LAST-EXTERNAL")
        catalog_ops.delete_series(cat_dir, f"{ETH}-5-MINUTE-LAST-EXTERNAL")
        self.catalog.write_bars(fixtures.make_bars(btc, 2500, start_ns=START - 300 * MIN, seed=5))
        self.catalog.write_bars(
            fixtures.make_bars(eth, 500, interval="5-MINUTE", start_ns=START - 300 * MIN, seed=9)
        )
        problems = feeds_backtest.data_problems(
            cat_dir,
            info,
            START // 1_000_000,
            (START + 2100 * MIN) // 1_000_000,
            int(time.time() * 1000),
            instrument_id=SOL,
            interval="1-MINUTE",
        )
        self.assertEqual(problems, [])


class TestDelistedSentences(FeedBase):
    def said(self, eth: tuple[int, int] | None) -> tuple[str, str]:
        """
        (reason, message) for ETH when Bybit no longer lists it and it has `eth` = (first, count) stored.
        """
        from platform_api import catalog_ops

        cat_dir = self.env.config.catalog_dir
        catalog_ops.delete_series(cat_dir, f"{ETH}-5-MINUTE-LAST-EXTERNAL")
        if eth:
            self.catalog.write_bars(
                fixtures.make_bars(
                    fixtures.make_instrument("ETHUSDT"),
                    eth[1],
                    interval="5-MINUTE",
                    start_ns=eth[0],
                    seed=9,
                )
            )
        problems = feeds_backtest.data_problems(
            cat_dir,
            compile_graph(probe_graph()).info,
            START // 1_000_000,
            (START + 2000 * MIN) // 1_000_000,
            int(time.time() * 1000),
            instrument_id=SOL,
            interval="1-MINUTE",
            delisted={ETH},
        )
        (mine,) = [p for p in problems if p["instrument_id"] == ETH]
        return mine["reason"], mine["message"]

    def test_the_sentence_says_how_much_of_the_history_is_stored(self) -> None:
        part = (
            "Bybit no longer lists ETHUSDT and only a part of its history is stored: "
            "choose another coin in the block or a later start"
        )
        ended = (
            "Bybit no longer lists ETHUSDT and its stored candles end before this period: "
            "choose another coin in the block or an earlier period"
        )
        none = (
            "Bybit no longer lists ETHUSDT and its history is not stored: "
            "choose another coin in the block"
        )
        for eth, reason, sentence in (
            ((START - 2000 * MIN, 400), "range", ended),  # history only, nothing of the run
            ((START - 10 * MIN, 500), "history", part),  # the run, too little before it
            (None, "absent", none),
        ):
            with self.subTest(reason=reason):
                got = self.said(eth)
                self.assertEqual(got[0], reason)
                self.assertIn(sentence, got[1])


class TestEdgeWarningsAndTheSmallerCap(FeedBase):
    def test_the_pre_flight_warns_when_a_series_stops_before_the_end(self) -> None:
        from platform_api import catalog_ops

        catalog_ops.delete_series(self.env.config.catalog_dir, f"{BTC}-1-MINUTE-LAST-EXTERNAL")
        btc = fixtures.make_instrument("BTCUSDT")
        self.catalog.write_bars(
            fixtures.make_bars(
                btc, self.back_min + 200, start_ns=START - self.back_min * MIN, seed=5
            )
        )
        doc = self.pre(self.probe).json()
        self.assertTrue(doc["other_coins"]["data_ok"])
        edge = [w for w in doc["warnings"] if w["code"] == "feed_series_edges"]
        self.assertEqual(len(edge), 1, doc["warnings"])
        self.assertIn("series stops", edge[0]["message"])
        self.assertIn("BTCUSDT (Market bars block 'btc')", edge[0]["message"])
        self.assertIn("280 bar(s) before the end", edge[0]["message"])

    def test_the_pre_flight_warns_when_a_series_starts_after_the_start(self) -> None:
        from platform_api import catalog_ops

        catalog_ops.delete_series(self.env.config.catalog_dir, f"{BTC}-1-MINUTE-LAST-EXTERNAL")
        btc = fixtures.make_instrument("BTCUSDT")
        self.catalog.write_bars(
            fixtures.make_bars(btc, self.back_min, start_ns=START - self.back_min * MIN, seed=5)
        )  # the history is there ...
        self.catalog.write_bars(
            fixtures.make_bars(btc, MAIN_MIN - 100, start_ns=START + 100 * MIN, seed=6)
        )  # ... then nothing for the first 100 minutes of the period
        doc = self.pre(self.probe).json()
        self.assertTrue(doc["other_coins"]["data_ok"])
        edge = [w for w in doc["warnings"] if w["code"] == "feed_series_edges"]
        self.assertEqual(len(edge), 1, doc["warnings"])
        self.assertIn("starts 100 bar(s) after the start", edge[0]["message"])

    def test_the_apis_bar_count_is_never_below_the_sandboxs_at_the_cap(self) -> None:
        """
        A 1-MINUTE feed under a 1-HOUR main bar: the sandbox cuts its history up to one main bar before the
        start, so it counts up to 61 more feed bars than a count from the start. Every run the API accepts
        passes the sandbox's `check_caps`; the first run the API refuses is refused by the sandbox with the
        same total.
        """
        import re

        need = 1000
        info = {
            "feeds": [
                {
                    "index": 1,
                    "node_id": "f1",
                    "instrument_id": "C1USDT-LINEAR.BYBIT",
                    "bar_type": "C1USDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
                    "base_ns": MIN,
                    "base_interval": "1-MINUTE",
                    "history_bars": need,
                }
            ]
        }
        start = 0
        hour_ms = 3_600_000
        first_refused = None
        for hours in range(
            12_500, 13_700
        ):  # about 750,000 to 820,000 minutes: the boundary is in here
            end = start + hours * hour_ms
            api = feeds_backtest.bars_problem(info, "1-HOUR", start, end)
            main_ms = hour_ms
            cut_ns = (start - main_ms) // 60_000 * 60_000 * 1_000_000  # the earliest sandbox cut
            plan = {
                "feeds": [
                    {
                        "feed": 1,
                        "instrument_id": info["feeds"][0]["instrument_id"],
                        "bar_type": info["feeds"][0]["bar_type"],
                        "base_ns": MIN,
                    }
                ],
                "from_ns": cut_ns - (need + coverage.FEED_HISTORY_MARGIN) * MIN,
            }
            main_bars = (end - start) // main_ms + 1
            try:
                feed_history.check_caps(plan, plan["from_ns"], end * 1_000_000, main_bars)
                sandbox = None
            except feed_history.FeedError as exc:
                sandbox = str(exc)
            if api is None:
                self.assertIsNone(
                    sandbox, f"accepted by the API, refused by the sandbox at {hours} h"
                )
            elif first_refused is None:
                first_refused = hours
                self.assertIsNotNone(sandbox)
                total = re.search(r"about ([\d,]+) bars", sandbox or "")
                self.assertIn(total.group(1) if total else "?", api["message"])
        self.assertIsNotNone(first_refused)

    def test_the_apis_bar_count_is_never_below_the_sandboxs_for_several_feeds(self) -> None:
        """
        Several other coins with mixed bases (also one slower than the main bar), every start offset inside one
        main bar, periods around the cap: a run the API accepts passes the sandbox's `check_caps`, which counts
        each series from its own reach (review round 1, B3).
        """
        shapes = [  # (main interval, main seconds, [(base seconds, history bars)])
            ("5-MINUTE", 300, [(60, 1000), (60, 500)]),
            ("5-MINUTE", 300, [(3600, 300), (60, 100)]),
            ("15-MINUTE", 900, [(60, 3000), (3600, 400)]),
            ("1-MINUTE", 60, [(14400, 200), (60, 50), (300, 20)]),
        ]
        checked = 0
        for interval, main_s, coins in shapes:
            names = {60: "1-MINUTE", 300: "5-MINUTE", 3600: "1-HOUR", 14400: "4-HOUR"}
            info = {
                "feeds": [
                    {
                        "index": k + 1,
                        "node_id": f"f{k}",
                        "instrument_id": f"C{k}USDT-LINEAR.BYBIT",
                        "bar_type": f"C{k}USDT-LINEAR.BYBIT-{names[s]}-LAST-EXTERNAL",
                        "base_ns": s * 10**9,
                        "base_interval": names[s],
                        "history_bars": h,
                    }
                    for k, (s, h) in enumerate(coins)
                ]
            }
            per_hour = 3600 / main_s + sum(3600 / s for s, _h in coins)
            centre = int(feed_history.MAX_TOTAL_BARS / per_hour)
            main_ms = main_s * 1000
            for hours in range(int(centre * 0.9), int(centre * 1.1), max(1, centre // 60)):
                for off_ms in sorted(
                    {0, 60_000 % main_ms, main_ms // 2 // 60_000 * 60_000, main_ms - 60_000}
                ):
                    start = off_ms
                    end = start + hours * 3_600_000
                    if feeds_backtest.bars_problem(info, interval, start, end) is not None:
                        continue
                    first_open = (
                        start * 1_000_000
                    )  # the first main bar opens at the start (or later)
                    rows = []
                    for f in info["feeds"]:
                        base = int(f["base_ns"])
                        bars = int(f["history_bars"]) + coverage.FEED_HISTORY_MARGIN
                        cut = first_open // base * base
                        rows.append(
                            {
                                "feed": f["index"],
                                "instrument_id": f["instrument_id"],
                                "bar_type": f["bar_type"],
                                "base_ns": base,
                                "cut_ns": cut,
                                "bars": bars,
                            }
                        )
                    plan = {
                        "feeds": rows,
                        "from_ns": min(r["cut_ns"] - r["bars"] * r["base_ns"] for r in rows),
                    }
                    main_bars = (end - start) // main_ms + 1
                    try:
                        feed_history.check_caps(plan, plan["from_ns"], end * 1_000_000, main_bars)
                    except feed_history.FeedError as exc:
                        self.fail(
                            f"accepted by the API, refused by the sandbox: {interval} {coins} {hours} h {off_ms}: {exc}"
                        )
                    checked += 1
        self.assertGreater(checked, 50)

    def test_a_complete_series_has_no_edge_warning(self) -> None:
        doc = self.pre(self.probe).json()
        self.assertEqual([w for w in doc["warnings"] if w["code"] == "feed_series_edges"], [])

    def test_the_new_cap_is_said_with_honest_numbers(self) -> None:
        # 3 other coins for 150 days of 1-minute bars: 4 x 216,000 = 864,000 > 800,000
        info = {
            "feeds": [
                {
                    "index": k,
                    "node_id": f"f{k}",
                    "instrument_id": f"C{k}USDT-LINEAR.BYBIT",
                    "base_ns": MIN,
                    "base_interval": "1-MINUTE",
                    "history_bars": 1000,
                }
                for k in (1, 2, 3)
            ]
        }
        day = 24 * 3600 * 1000
        self.assertIsNone(feeds_backtest.bars_problem(info, "1-MINUTE", 0, 130 * day))
        over = feeds_backtest.bars_problem(info, "1-MINUTE", 0, 150 * day)
        assert over is not None
        self.assertIn("limit is 800,000", over["message"])
        self.assertIn("about 200,000 bars each, about 138 days", over["message"])
        one = {"feeds": info["feeds"][:1]}
        self.assertIsNone(feeds_backtest.bars_problem(one, "1-MINUTE", 0, 270 * day))
        self.assertIsNotNone(feeds_backtest.bars_problem(one, "1-MINUTE", 0, 300 * day))


if __name__ == "__main__":
    unittest.main()
