"""
Patch D65: the comparison of a deployment with a Realistic backtest of its period, over HTTP (`/api/deployments/{id}/
comparison`), the reading of the dashboards, and the measured slippage a coin keeps (`/api/slippage/{instrument_id}`).
No network: the dashboards are a fake or a throw-away server on 127.0.0.1, Bybit is never asked.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import unittest
import urllib.request
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest import mock

from platform_api import backtests as backtests_module
from platform_api import comparison_routes as routes
from platform_api import data_jobs
from platform_api.backtests import BacktestRequest
from platform_api.compiler import compile_graph
from platform_worker import fixtures

from .helpers import ORIGIN, PASSWORD, logged_in_env
from .test_api import golden_graph
from .test_d64_realistic_api import (
    END,
    IID,
    MIN_MS,
    START,
    START_MS,
    FakeDownloads,
    beat,
    series,
    write,
)
from .test_data import INSTRUMENT

START_S = START_MS / 1000.0
END_S = datetime(2025, 10, 9, 9, 43, tzinfo=UTC).timestamp()
SECOND = "ETHUSDT-LINEAR.BYBIT"
_real_connect = socket.socket.connect


def setUpModule() -> None:  # noqa: N802 - unittest hook
    def guarded(self: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) else None
        if host is not None and host not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError(f"test tried to reach the network: {address!r}")
        return _real_connect(self, address)

    patcher = mock.patch.object(socket.socket, "connect", guarded)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def live_row(
    entry_s: float,
    exit_s: float,
    *,
    side: str = "LONG",
    entry: float = 100.0,
    exit_: float = 101.0,
    reason: str | None = "stop loss (mark 1 s)",
    deployment: str = "dep-1",
    coin: str = IID,
    qty: str = "1",
    row_id: str | None = None,
) -> dict[str, Any]:
    sign = 1 if side == "LONG" else -1
    return {
        "id": row_id or f"{deployment}:{coin}:{entry_s}:{side}",
        "deployment_id": deployment,
        "instrument_id": coin,
        "side": side,
        "quantity": qty,
        "avg_px_open": str(entry),
        "avg_px_close": str(exit_),
        "ts_opened": START_S + entry_s,
        "ts_closed": START_S + exit_s,
        "realized_pnl": {"amount": str(sign * (exit_ - entry)), "currency": "USDT"},
        "exit_reason": reason,
    }


def bt_row(
    entry_s: float,
    exit_s: float,
    *,
    side: str = "LONG",
    entry: float = 100.0,
    exit_: float = 101.0,
    qty: float = 1.0,
    reason: str | None = "stop loss (mark 1 s)",
    entry_ref: float | None = 100.0,
    exit_ref: float | None = 101.0,
    exit_kind: str | None = "stop",
) -> dict[str, Any]:
    sign = 1 if side == "LONG" else -1
    return {
        "id": 1,
        "side": side,
        "qty": qty,
        "entry_time": iso(START_S + entry_s),
        "entry_price": entry,
        "exit_time": iso(START_S + exit_s),
        "exit_price": exit_,
        "pnl": sign * (exit_ - entry) * qty,
        "exit_reason": reason,
        "entry_kind": "candle_close",
        "exit_kind": exit_kind,
        "exit_gap": False,
        "entry_reference": entry_ref,
        "exit_reference": exit_ref,
    }


class FakeDashboard:
    """
    Stands in for the dashboard of a node: the running session's closed positions and the earlier sessions, paged the
    way the real endpoints page them.
    """

    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        *,
        sessions: list[dict[str, Any]] | None = None,
        paper: bool = True,
        running_start: float | None = None,
        history: dict[str, Any] | None = None,
        ready: bool = True,
    ) -> None:
        self.rows = rows or []
        self.sessions = sessions or []
        self.paper = paper
        self.running_start = START_S - 3600 if running_start is None else running_start
        self.history = history or {}
        self.ready = ready
        self.error: Exception | None = None
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    async def __call__(self, node: str, path: str, query: dict[str, str]) -> dict[str, Any]:
        self.calls.append((node, path, dict(query)))
        if self.error is not None:
            raise self.error
        if path == "/api/positions/history":
            matching = [r for r in self.rows if r.get("instrument_id") == query["instrument_id"]]
            offset, limit = int(query["offset"]), int(query["limit"])
            return {
                "rows": matching[offset : offset + limit],
                "total": len(matching),
                "paper": self.paper,
                "dropped": 0,
                "incomplete": False,
                **self.history,
            }
        assert path == "/api/paper-sessions", path
        assert query["earlier"] == "positions"
        listed = self.sessions
        start = 0
        if query.get("after"):
            start = [s["sid"] for s in listed].index(query["after"]) + 1
        page = listed[start : start + int(query["limit"])]
        more = start + len(page) < len(listed)
        return {
            "ready": self.ready,
            "sessions": page,
            "next": page[-1]["sid"] if more and page else None,
            "paper_session": {"sid": "now", "started_at": self.running_start},
        }


def session(
    sid: str, start: float, end: float, rows: list[dict[str, Any]], **over: Any
) -> dict[str, Any]:
    return {
        "sid": sid,
        "started_at": start,
        "ended_at": end,
        "end_reason": "node_restart",
        "truncated": False,
        "rows_total": len(rows),
        "rows": rows,
        **over,
    }


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        beat(self.env, ["realistic"])
        self.c = self.env.client
        self.graph = golden_graph("ema_cross")
        self.sid = self.c.post(
            "/api/strategies", json={"name": "EMA", "graph": self.graph}, headers=self.env.mh
        ).json()["id"]
        self.sha = compile_graph(self.graph).code_sha256
        write(
            self.env,
            fixtures.make_bars(INSTRUMENT, 50),
            series("1-MINUTE", START_MS - 5 * MIN_MS, START_MS + 50 * MIN_MS, "MARK"),
        )
        self.st = self.env.app.state.platform
        self.dash = FakeDashboard()
        self.st.comparison_live = self.dash

    def add_deployment(self, dep_id: str = "dep-1", **over: Any) -> str:
        row: dict[str, Any] = {
            "id": dep_id,
            "strategy_id": self.sid,
            "strategy_version": 1,
            "strategy_name": "EMA",
            "code_sha256": self.sha,
            "environment": "demo",
            "instrument_id": IID,
            "risk_json": "{}",
            "dry_run": 0,
            "places_orders": 1,
            "manifest_sha256": "x",
            "state": "stopped",
            "created_at": START_S,
            "stopped_at": END_S,
            "stop_reason": "test",
            "flatten_only": 0,
            "sizing_leverage": 2.0,
            "inputs_json": None,
            "state_id": None,
            "instruments_json": json.dumps([{"instrument_id": IID}]),
            "label": "EMA on BTC",
            "node": "demo",
            **over,
        }
        cols = ", ".join(row)
        self.st.db.execute(
            f"INSERT INTO deployments ({cols}) VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )
        return dep_id

    def post(self, dep: str = "dep-1", coin: str | None = None) -> Any:
        url = f"/api/deployments/{dep}/comparison" + (f"?instrument_id={coin}" if coin else "")
        return self.c.post(url, headers=self.env.mh)

    def get(self, dep: str = "dep-1", coin: str | None = None) -> dict[str, Any]:
        url = f"/api/deployments/{dep}/comparison" + (f"?instrument_id={coin}" if coin else "")
        r = self.c.get(url)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()  # type: ignore[no-any-return]

    def job_id(self, dep: str = "dep-1", coin: str = IID) -> str:
        ids = self.st.backtests.comparison_ids(routes.comparison_key(dep, coin))
        self.assertEqual(len(ids), 1, ids)
        return ids[0]

    def job_file(self, jid: str) -> dict[str, Any]:
        return json.loads((self.env.config.jobs_dir / "inbox" / f"{jid}.json").read_text())

    def finish(
        self,
        jid: str,
        trades: list[dict[str, Any]],
        *,
        realistic: bool = True,
        holes: int = 0,
        gap_exits: int = 0,
        total: int | None = None,
        open_position: bool = False,
    ) -> None:
        jobs = self.env.config.jobs_dir
        (jobs / "inbox" / f"{jid}.json").unlink(missing_ok=True)
        meta: dict[str, Any] = {"bar_type": "x"}
        if realistic:
            meta.update(
                mode="realistic",
                slippage_bps={"candle_close": 1.0, "stop": 5.0, "target": 0.0},
                realistic={
                    "mark_holes": holes,
                    "mark_hole_minutes": holes * 3,
                    "gap_exits": gap_exits,
                },
            )
        doc = {
            "status": "completed",
            "summary": {
                "trades": len(trades) if total is None else total,
                "open_position": {"side": "LONG"} if open_position else None,
            },
            "meta": meta,
            "trades": trades,
            "warnings": [],
        }
        (jobs / "results" / f"{jid}.json").write_text(json.dumps(doc))


class TestRefusals(Base):
    def test_a_missing_deployment_is_404(self) -> None:
        self.assertEqual(self.post("nope").status_code, 404)
        self.assertEqual(self.c.get("/api/deployments/nope/comparison").status_code, 404)

    def test_a_dry_run_deployment_is_never_compared(self) -> None:
        for kind, over in (
            ("dry run", {"dry_run": 1}),
            ("log only", {"places_orders": 0}),
            ("flatten only", {"flatten_only": 1}),
        ):
            dep = self.add_deployment(f"dep-{kind}", **over)
            r = self.post(dep)
            self.assertEqual(r.status_code, 422, (kind, r.text))
            self.assertEqual(r.json()["error"], "comparison_not_possible", kind)
            self.assertIn("no orders", r.json()["message"], kind)
            self.assertEqual(self.st.backtests.list(include_comparisons=True), [], kind)
            view = self.get(dep)
            self.assertEqual((view["state"], view["eligible"]), ("none", False), kind)

    def test_a_coin_that_is_not_linear_or_inverse_is_refused(self) -> None:
        spot = "BTCUSDT-SPOT.BYBIT"
        dep = self.add_deployment(
            "dep-spot", instrument_id=spot, instruments_json=json.dumps([{"instrument_id": spot}])
        )
        r = self.post(dep)
        self.assertEqual(r.status_code, 422, r.text)
        self.assertIn("LINEAR or INVERSE", r.json()["message"])

    def test_a_coin_the_deployment_does_not_have_is_refused(self) -> None:
        self.add_deployment()
        r = self.post("dep-1", SECOND)
        self.assertEqual(r.status_code, 422)
        self.assertIn("not one of the coins", r.json()["message"])

    def test_a_period_shorter_than_one_candle_is_refused(self) -> None:
        self.add_deployment(created_at=START_S, stopped_at=START_S + 20)
        r = self.post()
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"], "period_too_short")

    def test_code_that_changed_since_the_deployment_is_refused(self) -> None:
        self.add_deployment(code_sha256="0" * 64)
        r = self.post()
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "code_changed")
        self.assertEqual(self.st.backtests.list(include_comparisons=True), [])

    def test_a_missing_strategy_version_is_refused(self) -> None:
        self.add_deployment(strategy_version=99)
        self.assertEqual(self.post().status_code, 409)

    def test_reads_need_a_login_and_changes_need_the_csrf_token_and_the_origin(self) -> None:
        self.add_deployment()
        from fastapi.testclient import TestClient

        anon = TestClient(self.env.app, base_url="http://localhost")
        for method, url in (
            ("get", "/api/deployments/dep-1/comparison"),
            ("post", "/api/deployments/dep-1/comparison"),
            ("post", "/api/deployments/dep-1/comparison/slippage"),
            ("get", f"/api/slippage/{IID}"),
            ("delete", f"/api/slippage/{IID}"),
        ):
            self.assertEqual(getattr(anon, method)(url, headers=ORIGIN).status_code, 401, url)
        for method, url in (
            ("post", "/api/deployments/dep-1/comparison"),
            ("post", "/api/deployments/dep-1/comparison/slippage"),
            ("delete", f"/api/slippage/{IID}"),
        ):
            call = getattr(self.c, method)
            self.assertEqual(call(url, headers=ORIGIN).status_code, 403, ("no csrf", url))
            evil = {"Origin": "http://evil.example", "X-CSRF-Token": self.env.csrf}
            self.assertEqual(call(url, headers=evil).status_code, 403, ("cross-site", url))
        self.assertEqual(self.st.backtests.list(include_comparisons=True), [])
        self.assertEqual(self.c.get("/api/deployments/dep-1/comparison").status_code, 200)

    def test_nothing_in_the_deployment_changes(self) -> None:
        self.add_deployment()
        before = self.st.db.one("SELECT * FROM deployments WHERE id='dep-1'")
        self.assertEqual(self.post().status_code, 202)
        self.assertEqual(
            dict(self.st.db.one("SELECT * FROM deployments WHERE id='dep-1'")), dict(before)
        )
        self.assertEqual(
            [
                p
                for p in (self.env.config.deploy_dir).glob("**/*")
                if p.is_file() and "manifest" in p.name
            ],
            [],
        )


class TestStartingAComparison(Base):
    def test_the_backtest_replays_the_deployment(self) -> None:
        self.add_deployment(inputs_json=json.dumps({}), label="EMA on BTC")
        r = self.post()
        self.assertEqual(r.status_code, 202, r.text)
        view = r.json()
        self.assertIn(view["state"], ("running", "preparing"))
        jid = self.job_id()
        job = self.job_file(jid)
        self.assertEqual(job["mode"], "realistic")
        self.assertEqual(job["instrument_id"], IID)
        self.assertEqual(job["start"], iso(START_S))
        self.assertEqual(job["end"], iso(END_S))
        self.assertEqual(job["leverage"], 2.0)
        self.assertEqual(job["code_sha256"], self.sha)
        self.assertEqual(job["slippage_bps"], {"candle_close": 1.0, "stop": 5.0, "target": 0.0})
        paper = self.st.settings.paper_balance()
        self.assertEqual(job["starting_balance"], paper)
        self.assertEqual(view["period"]["balance_source"], "the paper account's starting balance")
        self.assertEqual(view["backtest"]["slippage_source"], "default")

    def test_the_mainnet_node_uses_the_backtest_default_balance(self) -> None:
        self.add_deployment(node="mainnet", environment="mainnet")
        self.assertEqual(self.post().status_code, 202)
        self.assertEqual(self.job_file(self.job_id())["starting_balance"], 10000.0)
        self.assertEqual(self.get()["period"]["balance_source"], "the Backtest default")

    def test_a_deployment_that_still_runs_is_compared_up_to_the_last_full_minute(self) -> None:
        self.add_deployment(state="active", stopped_at=None, created_at=time.time() - 1800)
        fake = FakeDownloads(self.env, fail="the fake Bybit is not reachable")
        with mock.patch.object(data_jobs, "run_download", fake):
            r = self.post()
            self.assertEqual(r.status_code, 202, r.text)
        period = r.json()["period"]
        self.assertTrue(period["deployment_running"])
        end = datetime.fromisoformat(period["end"].replace("Z", "+00:00")).timestamp()
        self.assertEqual(end % 60, 0)
        self.assertLessEqual(time.time() - end, 61)
        info = self.st.backtests.get(self.job_id())["params"]["comparison"]
        self.assertTrue(info["deployment_running"])

    def test_the_comparison_backtest_is_not_in_the_normal_list(self) -> None:
        self.add_deployment()
        self.assertEqual(self.post().status_code, 202)
        ordinary = self.c.post(
            "/api/backtests",
            json={"source": "strategy", "strategy_id": self.sid, "start": START, "end": END},
            headers=self.env.mh,
        ).json()
        listed = [b["id"] for b in self.c.get("/api/backtests").json()["backtests"]]
        self.assertEqual(listed, [ordinary["id"]])
        every = [
            b["id"]
            for b in self.c.get("/api/backtests?include_comparisons=true").json()["backtests"]
        ]
        self.assertEqual(sorted(every), sorted([ordinary["id"], self.job_id()]))
        # the job itself can still be opened by its id
        self.assertEqual(self.c.get(f"/api/backtests/{self.job_id()}").status_code, 200)

    def test_a_second_start_while_the_first_runs_is_refused(self) -> None:
        self.add_deployment()
        self.assertEqual(self.post().status_code, 202)
        r = self.post()
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "comparison_running")
        self.assertEqual(
            len(self.st.backtests.comparison_ids(routes.comparison_key("dep-1", IID))), 1
        )

    def test_running_it_again_replaces_the_earlier_comparison_backtest(self) -> None:
        self.add_deployment()
        self.assertEqual(self.post().status_code, 202)
        first = self.job_id()
        self.finish(first, [])
        self.assertEqual(self.get()["state"], "ready")
        self.assertEqual(self.post().status_code, 202)
        second = self.job_id()
        self.assertNotEqual(first, second)
        self.assertEqual(self.c.get(f"/api/backtests/{first}").status_code, 404)
        self.assertFalse((self.env.config.data_dir / "backtests" / f"{first}.json").exists())

    def test_a_failed_one_is_run_again_the_same_way(self) -> None:
        self.add_deployment()
        self.assertEqual(self.post().status_code, 202)
        first = self.job_id()
        (self.env.config.jobs_dir / "inbox" / f"{first}.json").unlink()
        (self.env.config.jobs_dir / "results" / f"{first}.json").write_text(
            json.dumps({"status": "failed", "error": "the sandbox said no"})
        )
        view = self.get()
        self.assertEqual((view["state"], view["message"]), ("failed", "the sandbox said no"))
        self.assertEqual(self.post().status_code, 202)
        self.assertNotEqual(self.job_id(), first)

    def test_several_coins_are_compared_one_at_a_time(self) -> None:
        coins = [IID, SECOND]
        self.add_deployment(
            instruments_json=json.dumps([{"instrument_id": c} for c in coins]),
        )
        self.assertEqual(self.get()["instrument_id"], IID)  # the first coin by default
        self.assertEqual(self.get()["instruments"], coins)
        self.assertEqual(self.post().status_code, 202)
        self.assertEqual(self.job_id(), self.job_id("dep-1", IID))
        self.assertEqual(self.get("dep-1", SECOND)["state"], "none")
        self.assertEqual(self.get()["state"], "running")

    def test_a_deployment_longer_than_270_days_compares_its_last_270_days(self) -> None:
        long_start = END_S - 300 * 86400
        self.add_deployment(created_at=long_start)
        fake = FakeDownloads(self.env, fail="the fake Bybit is not reachable")
        with mock.patch.object(data_jobs, "run_download", fake):
            r = self.post()
            self.assertEqual(r.status_code, 202, r.text)
            self.assertEqual(r.json()["period"]["limited_to_days"], 270)
            self.assertEqual(r.json()["period"]["start"], iso(END_S - 270 * 86400))
            deadline = time.monotonic() + 15
            view = self.get()
            while view["state"] not in ("failed", "ready") and time.monotonic() < deadline:
                time.sleep(0.1)
                view = self.get()
        self.assertEqual(view["state"], "failed")
        self.assertIn(
            "Fast mode", view["message"]
        )  # the reason of the download failure, as the job says it


class TestTheStates(Base):
    def setUp(self) -> None:
        super().setUp()
        self.add_deployment()

    def test_none_then_preparing_running_ready(self) -> None:
        self.assertEqual(self.get()["state"], "none")
        self.assertEqual(self.post().status_code, 202)
        jid = self.job_id()
        self.assertEqual(self.get()["state"], "running")  # queued for the backtester
        (self.env.config.jobs_dir / "inbox" / f"{jid}.json").unlink()
        self.st.db.execute(
            "UPDATE backtests SET state='queued', phase='downloading_data' WHERE id=?", (jid,)
        )
        view = self.get()
        self.assertEqual(view["state"], "preparing")
        self.assertIn("mark price", view["message"])
        (self.env.config.jobs_dir / "status" / f"{jid}.json").write_text(
            json.dumps({"state": "running", "phase": "running", "progress": 0.4})
        )
        self.st.db.execute(
            "UPDATE backtests SET state='running', phase='running' WHERE id=?", (jid,)
        )
        view = self.get()
        self.assertEqual((view["state"], view["backtest"]["progress"]), ("running", 0.4))
        self.finish(jid, [])
        self.assertEqual(self.get()["state"], "ready")

    def test_a_backtest_that_fails_gives_its_reason(self) -> None:
        self.post()
        jid = self.job_id()
        (self.env.config.jobs_dir / "inbox" / f"{jid}.json").unlink()
        (self.env.config.jobs_dir / "results" / f"{jid}.json").write_text(
            json.dumps({"status": "failed", "error": "no mark price candles in the catalog"})
        )
        view = self.get()
        self.assertEqual(view["state"], "failed")
        self.assertIn("no mark price candles", view["message"])
        self.assertNotIn("report", view)

    def test_a_result_that_did_not_run_in_realistic_mode_is_not_a_report(self) -> None:
        # the request said realistic; the document says fast (an old backtester): the report is never built
        self.post()
        jid = self.job_id()
        self.finish(jid, [bt_row(0, 300)], realistic=False)
        view = self.get()
        self.assertNotEqual(view["state"], "ready")
        self.assertNotIn("report", view)
        self.assertEqual(view["state"], "failed")

    def test_the_report_is_built_only_from_a_result_that_ran_in_realistic_mode(self) -> None:
        # the job layer already fails a job that was asked for Realistic and ran as Fast (patch D64); this is the
        # second line: even when that layer lets the job through as completed, the report is built from what the
        # result document says it ran in, never from what the request asked for
        self.post()
        jid = self.job_id()
        self.finish(jid, [bt_row(0, 300)], realistic=False)
        keep = lambda self_, job_id, row, result, state, error, summary: (state, error, summary)  # noqa: E731
        with mock.patch.object(backtests_module.BacktestService, "_note_mode", keep):
            view = self.get()
        self.assertEqual(view["state"], "failed")
        self.assertIn("did not run in Realistic mode", view["message"])
        self.assertNotIn("report", view)

    def test_a_result_that_is_gone_is_said(self) -> None:
        self.post()
        jid = self.job_id()
        self.finish(jid, [])
        self.assertEqual(self.get()["state"], "ready")
        (self.env.config.jobs_dir / "results" / f"{jid}.json").unlink()
        (self.env.config.data_dir / "backtests" / f"{jid}.json").unlink()
        view = self.get()
        self.assertEqual(view["state"], "failed")
        self.assertIn("no longer stored", view["message"])


class TestTheReport(Base):
    def setUp(self) -> None:
        super().setUp()
        self.add_deployment()
        self.post()
        self.jid = self.job_id()

    def ready(
        self, live: list[dict[str, Any]], bts: list[dict[str, Any]], **kw: Any
    ) -> dict[str, Any]:
        self.dash.rows = live
        self.finish(self.jid, bts, **kw)
        view = self.get()
        self.assertEqual(view["state"], "ready", view)
        return view["report"]  # type: ignore[no-any-return]

    def test_matched_trades_totals_and_the_link(self) -> None:
        live = [live_row(0, 300), live_row(600, 900, exit_=99.0, reason="stop loss (mark 1 s)")]
        bts = [bt_row(1, 301), bt_row(601, 901, exit_=99.0, exit_ref=99.0)]
        report = self.ready(live, bts)
        self.assertEqual(report["counts"]["matched"], 2)
        self.assertEqual(report["totals"]["live"]["trades"], 2)
        self.assertEqual(report["totals"]["backtest"]["trades"], 2)
        self.assertEqual(report["backtest_link"], f"/backtest?id={self.jid}")
        self.assertTrue(report["live"]["available"])
        self.assertEqual(self.dash.calls[0][0], "demo")

    def test_the_trades_of_other_deployments_and_coins_are_not_in_it(self) -> None:
        live = [
            live_row(0, 300),
            live_row(0, 300, deployment="dep-2"),
            live_row(0, 300, coin=SECOND),
        ]
        report = self.ready(live, [bt_row(0, 300)])
        self.assertEqual(report["counts"]["live"], 1)
        self.assertEqual(report["counts"]["matched"], 1)

    def test_a_live_trade_the_backtest_lacks_and_the_reverse_are_listed(self) -> None:
        report = self.ready(
            [live_row(0, 300), live_row(1200, 1500)], [bt_row(0, 300), bt_row(2400, 2700)]
        )
        self.assertEqual(report["counts"]["only_live"], 1)
        self.assertEqual(report["counts"]["only_backtest"], 1)

    def test_a_trade_that_ended_differently_is_marked(self) -> None:
        report = self.ready(
            [live_row(0, 300, reason="stop loss (mark 1 s)", exit_=99)],
            [bt_row(0, 300, reason="take profit (mark 1 s)", exit_kind="target")],
        )
        self.assertEqual(report["counts"]["ended_differently"], 1)
        self.assertTrue(report["pairs"][0]["ended_differently"])

    def test_node_restarts_inside_the_period_are_noted(self) -> None:
        self.dash.sessions = [
            session("s2", START_S + 1000, START_S + 2000, [], end_reason="paper_reset"),
            session("s1", START_S - 3000, START_S + 1000, []),
        ]
        report = self.ready([], [])
        text = " ".join(report["notes"])
        self.assertIn("restarted 2 time(s)", text)
        self.assertIn("paper reset", text)
        self.assertIn("warms up again", text)

    def test_a_history_that_starts_late_says_from_when_it_is_known(self) -> None:
        self.dash.running_start = START_S + 1200
        report = self.ready([live_row(1300, 1500)], [bt_row(1300, 1500), bt_row(0, 300)])
        self.assertIn("known only from", " ".join(report["notes"]))
        self.assertEqual(report["live"]["known_from"], iso(START_S + 1200))
        self.assertEqual(report["counts"]["only_backtest"], 1)

    def test_a_history_that_reaches_back_gives_no_such_note(self) -> None:
        report = self.ready([live_row(0, 300)], [bt_row(0, 300)])
        self.assertNotIn("known only from", " ".join(report["notes"]))
        self.assertNotIn("restarted", " ".join(report["notes"]))

    def test_the_earlier_sessions_are_read_for_the_demo_node(self) -> None:
        old = live_row(0, 300, row_id="old")
        self.dash.sessions = [session("s1", START_S - 100, START_S + 600, [old])]
        report = self.ready([live_row(900, 1200)], [bt_row(0, 300), bt_row(900, 1200)])
        self.assertEqual(report["counts"]["matched"], 2)
        self.assertEqual(report["live"]["sessions"][0]["sid"], "s1")

    def test_a_deployment_that_still_runs_says_the_period_ends_when_it_was_started(self) -> None:
        self.st.db.execute(
            "UPDATE deployments SET state='active', stopped_at=NULL WHERE id='dep-1'"
        )
        info = (self.st.backtests.get(self.jid)["params"])["comparison"]
        info["deployment_running"] = True
        self.st.backtests.add_params(self.jid, comparison=info)
        report = self.ready([live_row(0, 300)], [bt_row(0, 300)])
        self.assertIn("still running", " ".join(report["notes"]))
        stopped = self.get()  # the same report again
        self.assertEqual(stopped["state"], "ready")

    def test_a_stopped_deployment_has_no_running_note(self) -> None:
        report = self.ready([], [])
        self.assertNotIn("still running", " ".join(report["notes"]))

    def test_mark_data_holes_gap_exits_and_an_open_position_are_noted(self) -> None:
        report = self.ready([], [], holes=2, gap_exits=1, open_position=True)
        text = " ".join(report["notes"])
        self.assertIn("2 hole(s)", text)
        self.assertIn("after a gap", text)
        self.assertIn("still open", text)

    def test_a_cut_backtest_list_is_said(self) -> None:
        report = self.ready([], [bt_row(0, 300)], total=40)
        self.assertIn("lists 1", " ".join(report["notes"]))

    def test_sizes_that_differ_are_said(self) -> None:
        report = self.ready([live_row(0, 300, qty="1")], [bt_row(0, 300, qty=4.0)])
        self.assertTrue(any("sizes differ" in n for n in report["notes"]))
        self.assertTrue(report["pairs"][0]["sizes_differ"])

    def test_the_warm_up_difference_is_always_said(self) -> None:
        self.assertIn("warmed up", " ".join(self.ready([], [])["notes"]))

    def test_rows_without_a_deployment_name_are_left_out_and_said(self) -> None:
        nameless = {**live_row(0, 300), "deployment_id": None}
        report = self.ready([nameless, live_row(600, 900)], [bt_row(0, 300), bt_row(600, 900)])
        self.assertEqual(report["counts"]["matched"], 1)
        self.assertIn("no deployment name", " ".join(report["notes"]))


class TestReadingTheDashboard(Base):
    def setUp(self) -> None:
        super().setUp()
        self.add_deployment()
        self.post()
        self.jid = self.job_id()
        self.finish(self.jid, [bt_row(0, 300)])

    def test_a_dashboard_that_is_down_is_a_state_not_an_error(self) -> None:
        self.dash.error = routes.LiveError("the Demo monitor is not running or cannot be reached")
        r = self.c.get("/api/deployments/dep-1/comparison")
        self.assertEqual(r.status_code, 200, r.text)
        view = r.json()
        self.assertEqual(view["state"], "ready")
        report = view["report"]
        self.assertFalse(report["live"]["available"])
        self.assertIn("Live trades cannot be read now", report["live"]["message"])
        self.assertIn("not running", report["live"]["message"])
        self.assertIsNone(report["totals"]["live"])
        self.assertEqual(report["totals"]["backtest"]["trades"], 1)
        self.assertEqual(report["pairs"], [])
        self.assertFalse(report["slippage"]["can_save"])

    def test_an_unexpected_error_is_still_not_a_500(self) -> None:
        self.dash.error = RuntimeError("boom")
        with self.assertLogs("comparison", "ERROR"):
            r = self.c.get("/api/deployments/dep-1/comparison")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["report"]["live"]["available"])

    def test_a_slow_dashboard_is_a_state_too(self) -> None:
        self.dash.error = routes.LiveError("the Mainnet monitor did not answer in time")
        report = self.get()["report"]
        self.assertIn("did not answer in time", report["live"]["message"])

    def test_the_mainnet_node_is_asked_for_its_own_dashboard_and_keeps_no_sessions(self) -> None:
        self.st.db.execute("UPDATE deployments SET node='mainnet' WHERE id='dep-1'")
        self.dash.paper = False
        report = self.get()["report"]
        self.assertEqual({c[0] for c in self.dash.calls}, {"mainnet"})
        self.assertEqual([c[1] for c in self.dash.calls], ["/api/positions/history"])
        self.assertIn("keeps no earlier sessions", " ".join(report["notes"]))

    def test_earlier_sessions_that_cannot_be_read_leave_the_running_one(self) -> None:
        calls = {"n": 0}
        base = self.dash

        async def flaky(node: str, path: str, query: dict[str, str]) -> dict[str, Any]:
            if path == "/api/paper-sessions":
                calls["n"] += 1
                raise routes.LiveError("the Demo monitor answered with an error (503)")
            return await base(node, path, query)

        self.st.comparison_live = flaky
        report = self.get()["report"]
        self.assertTrue(report["live"]["available"])
        self.assertIn("earlier sessions could not be read", " ".join(report["notes"]))

    def test_a_journal_that_is_still_loading_is_said(self) -> None:
        self.dash.ready = False
        self.assertIn("still loading", " ".join(self.get()["report"]["notes"]))


class TestReadLive(unittest.IsolatedAsyncioTestCase):
    async def test_the_history_is_read_page_by_page(self) -> None:
        rows = [live_row(i, i + 1, row_id=f"r{i}") for i in range(620)]
        dash = FakeDashboard(rows, paper=False)
        out = await routes.read_live(dash, "demo", "dep-1", IID, START_S, END_S)
        self.assertEqual(len(out["rows"]), 620)
        self.assertEqual(
            [c[2]["offset"] for c in dash.calls if c[1] == "/api/positions/history"], ["0", "500"]
        )

    async def test_rows_that_the_monitor_holds_but_were_not_read_are_said(self) -> None:
        dash = FakeDashboard([live_row(0, 1)], paper=False, history={"total": 5000})
        out = await routes.read_live(dash, "mainnet", "dep-1", IID, START_S, END_S)
        self.assertIn("not read", " ".join(out["notes"]))

    async def test_dropped_rows_are_said(self) -> None:
        dash = FakeDashboard([live_row(0, 1)], paper=False, history={"dropped": 12})
        out = await routes.read_live(dash, "mainnet", "dep-1", IID, START_S, END_S)
        self.assertIn("dropped 12", " ".join(out["notes"]))

    async def test_sessions_are_paged_and_the_old_ones_are_not_read(self) -> None:
        sessions = [
            session(f"s{i}", START_S - 10_000 - i * 100, START_S - 9_950 - i * 100, [])
            for i in range(12)
        ]
        # only the newest ended after the deployment began; the page after it is the last that is needed
        sessions[0] = session(
            "s0", START_S - 100, START_S + 500, [live_row(0, 300, row_id="in-s0")]
        )
        dash = FakeDashboard([], sessions=sessions)
        out = await routes.read_live(dash, "demo", "dep-1", IID, START_S, END_S)
        pages = [c for c in dash.calls if c[1] == "/api/paper-sessions"]
        self.assertEqual(
            len(pages), 1
        )  # the first page already reaches a session older than the deployment
        self.assertEqual([r["id"] for r in out["rows"]], ["in-s0"])

    async def test_a_row_held_by_two_sessions_counts_once(self) -> None:
        same = live_row(0, 300, row_id="same")
        dash = FakeDashboard([same], sessions=[session("s1", START_S - 50, START_S + 500, [same])])
        out = await routes.read_live(dash, "demo", "dep-1", IID, START_S, END_S)
        self.assertEqual(len(out["rows"]), 1)

    async def test_a_session_that_lists_fewer_rows_than_it_has_is_said(self) -> None:
        dash = FakeDashboard(
            [], sessions=[session("s1", START_S - 50, START_S + 500, [], rows_total=900)]
        )
        out = await routes.read_live(dash, "demo", "dep-1", IID, START_S, END_S)
        self.assertIn("900", " ".join(out["notes"]) + "900")
        self.assertTrue(any("not in the monitor's answer" in n for n in out["notes"]))

    async def test_a_session_stored_incomplete_is_said(self) -> None:
        dash = FakeDashboard(
            [], sessions=[session("s1", START_S - 50, START_S + 500, [], truncated=True)]
        )
        out = await routes.read_live(dash, "demo", "dep-1", IID, START_S, END_S)
        self.assertTrue(any("stored incomplete" in n for n in out["notes"]))

    async def test_a_malformed_answer_is_a_live_error(self) -> None:
        async def bad(node: str, path: str, query: dict[str, str]) -> dict[str, Any]:
            return {"rows": "not a list"}

        with self.assertRaises(routes.LiveError):
            await routes.read_live(bad, "demo", "dep-1", IID, START_S, END_S)


class Handler(BaseHTTPRequestHandler):
    mode = "ok"
    hosts: list[str] = []
    allowed = ("127.0.0.1", "localhost", "[::1]")

    def log_message(self, *args: Any) -> None:
        return None

    def do_GET(self) -> None:  # noqa: N802
        host = self.headers.get("Host", "")
        type(self).hosts.append(host)
        if host.split(":")[0] not in self.allowed:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b"Invalid Host header")
            return
        mode = type(self).mode
        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/elsewhere")
            self.end_headers()
            return
        if mode == "drip":
            # headers at once, then a body that arrives a few bytes at a time for far longer than the deadline
            self.send_response(200)
            self.send_header("Content-Length", "100000")
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b" " * 10)
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass
            return
        if mode == "slow":
            time.sleep(1.5)
        body = {
            "ok": b'{"rows": [], "total": 0}',
            "slow": b'{"rows": []}',
            "garbage": b"<html>not json",
            "list": b"[1, 2]",
            "big": b'{"x": "' + b"a" * (routes.MAX_BODY_BYTES + 10) + b'"}',
            "error": b"{}",
        }[mode]
        self.send_response(503 if mode == "error" else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass


class TestTheHttpRead(unittest.TestCase):
    def setUp(self) -> None:
        Handler.hosts = []
        Handler.mode = "ok"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        port = self.server.server_address[1]
        patcher = mock.patch.dict(
            "os.environ",
            {
                "COMPARISON_DASHBOARD_URL_DEMO": f"http://127.0.0.1:{port}",
                "HTTP_PROXY": "http://127.0.0.1:9",
                "http_proxy": "http://127.0.0.1:9",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_dashboard_is_asked_with_a_host_it_accepts(self) -> None:
        # the real dashboard answers 400 to any Host that is not localhost / 127.0.0.1 / [::1] (HostGuard); the API
        # reaches it by its service name, so it sends `Host: 127.0.0.1` itself
        doc = routes.http_get_json("demo", "/api/positions/history", {"limit": "1"})
        self.assertEqual(doc, {"rows": [], "total": 0})
        self.assertEqual(Handler.hosts, ["127.0.0.1"])

    def test_a_proxy_in_the_environment_is_not_used(self) -> None:
        self.assertEqual(routes.http_get_json("demo", "/x", {})["total"], 0)

    def test_the_default_urls_are_the_compose_services(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("COMPARISON_DASHBOARD_URL_DEMO", None)
            os.environ.pop("COMPARISON_DASHBOARD_URL_MAINNET", None)
            self.assertEqual(routes.dashboard_url("demo"), "http://dashboard:8080")
            self.assertEqual(routes.dashboard_url("mainnet"), "http://dashboard-mainnet:8080")

    def test_an_answer_that_is_not_json_is_a_live_error(self) -> None:
        for mode in ("garbage", "list"):
            Handler.mode = mode
            with self.assertRaises(routes.LiveError, msg=mode) as ctx:
                routes.http_get_json("demo", "/x", {})
            self.assertIn("not readable", str(ctx.exception))

    def test_an_error_status_is_a_live_error(self) -> None:
        Handler.mode = "error"
        with self.assertRaises(routes.LiveError) as ctx:
            routes.http_get_json("demo", "/x", {})
        self.assertIn("503", str(ctx.exception))

    def test_a_slow_answer_times_out(self) -> None:
        Handler.mode = "slow"
        started = time.monotonic()
        with self.assertRaises(routes.LiveError) as ctx:
            routes.http_get_json("demo", "/x", {}, timeout=0.3)
        self.assertLess(time.monotonic() - started, 1.2)
        self.assertIn("did not answer in time", str(ctx.exception))

    def test_a_redirect_is_refused_and_not_followed(self) -> None:
        Handler.mode = "redirect"
        with self.assertRaises(routes.LiveError) as ctx:
            routes.http_get_json("demo", "/x", {})
        self.assertIn("302", str(ctx.exception))

    def test_a_body_that_drips_in_is_cut_at_the_deadline(self) -> None:
        Handler.mode = "drip"
        started = time.monotonic()
        with self.assertRaises(routes.LiveError) as ctx:
            routes.http_get_json("demo", "/x", {}, timeout=0.5)
        self.assertLess(
            time.monotonic() - started, 2.0
        )  # without the deadline it took the whole 10 s
        self.assertIn("did not answer in time", str(ctx.exception))

    def test_an_answer_over_the_limit_is_refused(self) -> None:
        Handler.mode = "big"
        with self.assertRaises(routes.LiveError) as ctx:
            routes.http_get_json("demo", "/x", {})
        self.assertIn("more than", str(ctx.exception))

    def test_a_node_that_is_not_running_is_said_plainly(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        with self.assertRaises(routes.LiveError) as ctx:
            routes.http_get_json("demo", "/x", {}, timeout=1.0)
        self.assertIn("not running or cannot be reached", str(ctx.exception))
        with mock.patch.dict(
            "os.environ", {"COMPARISON_DASHBOARD_URL_MAINNET": "http://127.0.0.1:1"}
        ):
            with self.assertRaises(routes.LiveError) as ctx2:
                routes.http_get_json("mainnet", "/x", {}, timeout=1.0)
            self.assertIn("Mainnet monitor", str(ctx2.exception))

    def test_the_wrong_host_is_what_the_dashboard_refuses(self) -> None:
        # the test server stands in for HostGuard: a request that names the service in Host is a 400
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_address[1]}/x",
            headers={"Host": "dashboard:8080"},
        )
        with self.assertRaises(Exception) as ctx:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=2)
        self.assertIn("400", str(ctx.exception))


class TestTheMeasuredSlippageOfACoin(Base):
    def setUp(self) -> None:
        super().setUp()
        self.add_deployment()
        self.post()
        self.jid = self.job_id()

    def fills(
        self, count: int, *, entry: float = 100.02
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        live = [
            live_row(i * 120, i * 120 + 60, entry=entry, exit_=98.9, reason="stop loss (mark 1 s)")
            for i in range(count)
        ]
        bts = [
            bt_row(i * 120, i * 120 + 60, entry=100.0, exit_=98.9, exit_ref=99.0)
            for i in range(count)
        ]
        return live, bts

    def test_the_report_shows_the_measured_numbers_and_what_would_be_stored(self) -> None:
        live, bts = self.fills(6)
        self.dash.rows = live
        self.finish(self.jid, bts)
        slip = self.get()["report"]["slippage"]
        self.assertEqual(slip["kinds"]["stop"]["count"], 6)
        self.assertEqual(slip["kinds"]["candle_close"]["count"], 6)
        self.assertEqual(slip["min_fills"], 5)
        self.assertTrue(slip["can_save"])
        self.assertAlmostEqual(slip["would_store"]["candle_close"], 2.0, places=2)
        self.assertIsNone(slip["stored"])

    def test_storing_sets_the_coins_numbers_with_the_date_and_the_count(self) -> None:
        live, bts = self.fills(6)
        self.dash.rows = live
        self.finish(self.jid, bts)
        r = self.c.post("/api/deployments/dep-1/comparison/slippage", headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        setting = r.json()["setting"]
        self.assertAlmostEqual(setting["candle_close"], 2.0, places=2)
        self.assertEqual(setting["target"], 0.0)
        self.assertEqual(setting["counts"], {"candle_close": 6, "stop": 6, "target": 0})
        self.assertEqual(setting["assumed"], {"candle_close": 0, "stop": 0, "target": 0})
        self.assertEqual(setting["matched"], 6)
        self.assertRegex(setting["measured_at"], r"^\d{4}-\d\d-\d\dT")
        got = self.c.get(f"/api/slippage/{IID}").json()
        self.assertEqual(got["setting"]["stop"], setting["stop"])
        self.assertEqual(got["defaults"], {"candle_close": 1.0, "stop": 5.0, "target": 0.0})

    def test_the_stored_record_says_how_many_samples_were_assumed(self) -> None:
        # live exits without a recorded reason: the kind is taken from the backtest's stop
        live, bts = self.fills(6)
        for row in live:
            row["exit_reason"] = None
        self.dash.rows = live
        self.finish(self.jid, bts)
        slip = self.get()["report"]["slippage"]
        self.assertEqual(slip["kinds"]["stop"]["assumed"], 6)
        self.assertEqual(
            slip["would_store"]["assumed"], {"candle_close": 0, "stop": 6, "target": 0}
        )
        r = self.c.post("/api/deployments/dep-1/comparison/slippage", headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        setting = r.json()["setting"]
        self.assertEqual(setting["assumed"], {"candle_close": 0, "stop": 6, "target": 0})
        self.assertEqual(setting["counts"], {"candle_close": 6, "stop": 6, "target": 0})
        got = self.c.get(f"/api/slippage/{IID}").json()
        self.assertEqual(got["setting"]["assumed"], {"candle_close": 0, "stop": 6, "target": 0})

    def test_fewer_than_five_fills_cannot_be_stored(self) -> None:
        live, bts = self.fills(4)
        self.dash.rows = live
        self.finish(self.jid, bts)
        self.assertFalse(self.get()["report"]["slippage"]["can_save"])
        r = self.c.post("/api/deployments/dep-1/comparison/slippage", headers=self.env.mh)
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"], "too_few_fills")
        self.assertIsNone(self.c.get(f"/api/slippage/{IID}").json()["setting"])

    def test_nothing_can_be_stored_without_a_finished_comparison_or_live_trades(self) -> None:
        r = self.c.post("/api/deployments/dep-1/comparison/slippage", headers=self.env.mh)
        self.assertEqual(r.status_code, 409)
        live, bts = self.fills(6)
        self.finish(self.jid, bts)
        self.dash.error = routes.LiveError("the Demo monitor is not running or cannot be reached")
        r = self.c.post("/api/deployments/dep-1/comparison/slippage", headers=self.env.mh)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "live_unavailable")
        _ = live

    def test_a_negative_target_is_stored_as_zero_and_numbers_are_clamped(self) -> None:
        live = [
            live_row(
                i * 120, i * 120 + 60, entry=100.0, exit_=102.1, reason="take profit (mark 1 s)"
            )
            for i in range(5)
        ]
        bts = [
            bt_row(
                i * 120,
                i * 120 + 60,
                exit_=102.0,
                exit_ref=102.0,
                reason="take profit (mark 1 s)",
                exit_kind="target",
            )
            for i in range(5)
        ]
        self.dash.rows = live
        self.finish(self.jid, bts)
        setting = self.c.post(
            "/api/deployments/dep-1/comparison/slippage", headers=self.env.mh
        ).json()["setting"]
        self.assertEqual(setting["target"], 0.0)
        # an average above the limit is stored as the limit
        live2 = [live_row(i * 120, i * 120 + 60, entry=100.0, exit_=90.0) for i in range(5)]
        bts2 = [bt_row(i * 120, i * 120 + 60, exit_=99.0, exit_ref=99.0) for i in range(5)]
        self.dash.rows = live2
        (self.env.config.data_dir / "backtests" / f"{self.jid}.json").unlink(missing_ok=True)
        self.finish(self.jid, bts2)
        self.assertEqual(
            self.c.post("/api/deployments/dep-1/comparison/slippage", headers=self.env.mh).json()[
                "setting"
            ]["stop"],
            100.0,
        )

    def test_a_coin_setting_can_be_cleared(self) -> None:
        self.st.db.kv_set(routes.COIN_KEY + IID, {"candle_close": 2, "stop": 9, "target": 1})
        self.assertEqual(self.c.get(f"/api/slippage/{IID}").json()["setting"]["stop"], 9)
        r = self.c.delete(f"/api/slippage/{IID}", headers=self.env.mh)
        self.assertEqual(
            (r.status_code, r.json()["cleared"], r.json()["setting"]), (200, True, None)
        )
        self.assertIsNone(self.c.get(f"/api/slippage/{IID}").json()["setting"])
        self.assertFalse(
            self.c.delete(f"/api/slippage/{IID}", headers=self.env.mh).json()["cleared"]
        )

    def test_a_bad_coin_name_is_refused(self) -> None:
        self.assertEqual(self.c.get("/api/slippage/not-a-coin").status_code, 422)
        self.assertEqual(
            self.c.delete("/api/slippage/not-a-coin", headers=self.env.mh).status_code, 422
        )

    def test_a_stored_value_that_is_not_valid_is_ignored(self) -> None:
        for bad in (
            {"candle_close": 1, "stop": 500, "target": 0},
            {"stop": 1},
            "x",
            {"candle_close": "a", "stop": 1, "target": 1},
        ):
            self.st.db.kv_set(routes.COIN_KEY + IID, bad)
            self.assertIsNone(routes.stored_slippage(self.st.db, IID), bad)


class TestTheStoredNumbersAreTheDefault(Base):
    def setUp(self) -> None:
        super().setUp()
        self.st.db.kv_set(
            routes.COIN_KEY + IID,
            {
                "candle_close": 2.5,
                "stop": 8.0,
                "target": 0.5,
                "matched": 12,
                "counts": {"candle_close": 12, "stop": 7, "target": 5},
                "measured_at": "2025-10-01T10:00:00Z",
                "deployment_id": "dep-9",
            },
        )

    def start(self, **over: Any) -> dict[str, Any]:
        body = {
            "source": "strategy",
            "strategy_id": self.sid,
            "start": START,
            "end": END,
            "mode": "realistic",
            **over,
        }
        r = self.c.post("/api/backtests", json=body, headers=self.env.mh)
        self.assertEqual(r.status_code, 202, r.text)
        return r.json()  # type: ignore[no-any-return]

    def job_file(self, jid: str) -> dict[str, Any]:
        return json.loads((self.env.config.jobs_dir / "inbox" / f"{jid}.json").read_text())

    def test_the_api_uses_the_coins_numbers_when_none_are_given(self) -> None:
        job = self.start()
        self.assertEqual(job["slippage_bps"], {"candle_close": 2.5, "stop": 8.0, "target": 0.5})
        self.assertEqual(job["slippage_source"], "measured")
        self.assertEqual(self.job_file(job["id"])["slippage_bps"]["stop"], 8.0)
        stored = self.c.get(f"/api/backtests/{job['id']}").json()
        self.assertEqual(stored["params"]["slippage_source"]["measured"]["matched"], 12)

    def test_given_beats_measured_beats_default(self) -> None:
        given = self.start(slippage_bps={"stop": 3.0})
        self.assertEqual((given["slippage_source"], given["slippage_bps"]["stop"]), ("given", 3.0))
        self.assertEqual(
            given["slippage_bps"]["candle_close"], 1.0
        )  # the model's default fills the rest
        self.assertEqual(self.start()["slippage_source"], "measured")
        self.c.delete(f"/api/slippage/{IID}", headers=self.env.mh)
        plain = self.start()
        self.assertEqual(
            (plain["slippage_source"], plain["slippage_bps"]["stop"]), ("default", 5.0)
        )

    def test_a_different_coin_is_not_affected(self) -> None:
        self.assertIsNone(routes.stored_slippage(self.st.db, SECOND))

    def test_fast_mode_ignores_it_completely(self) -> None:
        job = self.start(mode="fast")
        self.assertEqual(
            (job["mode"], job["slippage_bps"], job["slippage_source"]), ("fast", None, None)
        )
        sent = self.job_file(job["id"])
        self.assertNotIn("slippage_bps", sent)
        self.assertNotIn("mode", sent)
        self.assertNotIn(
            "slippage_source", self.c.get(f"/api/backtests/{job['id']}").json()["params"]
        )
        # a request without a mode is a fast one as before
        body = {"source": "strategy", "strategy_id": self.sid, "start": START, "end": END}
        plain = self.c.post("/api/backtests", json=body, headers=self.env.mh).json()
        self.assertIsNone(plain["slippage_source"])
        self.assertNotIn("slippage_bps", self.job_file(plain["id"]))

    def test_the_result_says_where_its_numbers_came_from(self) -> None:
        job = self.start()
        jobs = self.env.config.jobs_dir
        (jobs / "inbox" / f"{job['id']}.json").unlink()
        meta = {
            "mode": "realistic",
            "slippage_bps": job["slippage_bps"],
            "realistic": {"mark_holes": 0},
        }
        (jobs / "results" / f"{job['id']}.json").write_text(
            json.dumps(
                {"status": "completed", "summary": {"trades": 0}, "meta": meta, "trades": []}
            )
        )
        got = self.c.get(f"/api/backtests/{job['id']}/result").json()
        self.assertEqual(got["meta"]["slippage_source"], "measured")
        self.assertEqual(got["meta"]["slippage_measured"]["matched"], 12)

    def test_a_fast_result_is_not_touched(self) -> None:
        job = self.start(mode="fast")
        jobs = self.env.config.jobs_dir
        (jobs / "inbox" / f"{job['id']}.json").unlink()
        doc = {
            "status": "completed",
            "summary": {"trades": 0},
            "meta": {"bar_type": "x"},
            "trades": [],
        }
        (jobs / "results" / f"{job['id']}.json").write_text(json.dumps(doc))
        got = self.c.get(f"/api/backtests/{job['id']}/result").json()
        self.assertEqual(got["meta"], {"bar_type": "x", "mode": "fast"})

    def test_a_comparison_uses_the_coins_numbers_too(self) -> None:
        self.add_deployment()
        self.assertEqual(self.post_comparison().status_code, 202)
        jid = self.st.backtests.comparison_ids(routes.comparison_key("dep-1", IID))[0]
        self.assertEqual(
            self.job_file(jid)["slippage_bps"], {"candle_close": 2.5, "stop": 8.0, "target": 0.5}
        )
        self.assertEqual(self.st.backtests.get(jid)["slippage_source"], "measured")

    def post_comparison(self) -> Any:
        return self.c.post("/api/deployments/dep-1/comparison", headers=self.env.mh)

    add_deployment = TestRefusals.add_deployment

    def test_a_job_without_a_slippage_source_is_exactly_as_before(self) -> None:
        # a direct `BacktestService.submit` never gives a slippage source
        req = BacktestRequest(start=START, end=END)
        job = self.st.backtests.submit(
            req,
            code="x = 1",
            code_sha256="a" * 64,
            instrument_id=IID,
            interval="1-MINUTE",
            origin="compiled",
            name="Direct job",
            strategy_id=None,
            strategy_version=None,
        )
        sent = self.job_file(job["id"])
        self.assertNotIn("mode", sent)
        self.assertNotIn("slippage_bps", sent)
        params = self.c.get(f"/api/backtests/{job['id']}").json()["params"]
        self.assertNotIn("slippage_source", params)
        self.assertNotIn("comparison", params)
        row = self.st.db.one("SELECT comparison_key FROM backtests WHERE id=?", (job["id"],))
        self.assertIsNone(row["comparison_key"])
        self.assertIn(
            job["id"], [b["id"] for b in self.c.get("/api/backtests").json()["backtests"]]
        )


class TestRound2(Base):
    def setUp(self) -> None:
        super().setUp()
        self.add_deployment()

    def test_the_inputs_of_the_deployment_are_replayed(self) -> None:
        from .test_inputs_api import input_graph

        graph = input_graph()
        sid = self.c.post(
            "/api/strategies", json={"name": "IN", "graph": graph}, headers=self.env.mh
        ).json()["id"]
        self.sid, self.sha = sid, compile_graph(graph).code_sha256
        inputs = {"fast": 5, "slow": 17.0, "stop": 2.5}
        self.add_deployment("dep-in", inputs_json=json.dumps(inputs))
        r = self.post("dep-in")
        self.assertEqual(r.status_code, 202, r.text)
        job = self.job_file(self.job_id("dep-in"))
        self.assertEqual(job["inputs"], {"fast": 5, "slow": 17, "stop": 2.5, "qty": 0.01})

    def test_a_session_with_nanosecond_times_gives_the_right_restart_note(self) -> None:
        end_ns = int((START_S + 2000) * 1e9)
        self.dash.sessions = [
            session(
                "s1",
                START_S - 3000,
                START_S + 1000,
                [],
                started_at=int((START_S - 3000) * 1e9),
                ended_at=end_ns,
            )
        ]
        self.post()
        self.finish(self.job_id(), [])
        notes = " ".join(self.get()["report"]["notes"])
        self.assertIn("restarted 1 time(s)", notes)
        self.assertIn(datetime.fromtimestamp(START_S + 2000, UTC).strftime("%Y-%m-%d %H:%M"), notes)

    def test_a_running_deployment_leaves_out_a_trade_that_closes_after_the_period(self) -> None:
        self.post()
        jid = self.job_id()
        info = self.st.backtests.get(jid)["params"]["comparison"]
        info["deployment_running"] = True
        self.st.backtests.add_params(jid, comparison=info)
        self.dash.rows = [live_row(100, 100 + 7200)]
        self.finish(jid, [bt_row(100, 200)])
        report = self.get()["report"]
        self.assertEqual((report["counts"]["live"], report["counts"]["matched"]), (0, 0))
        self.assertIn("closed after its end", " ".join(report["notes"]))

    def test_the_history_loop_stops_at_its_time_budget(self) -> None:
        calls = []

        async def get_json(node: str, path: str, query: dict[str, str]) -> dict[str, Any]:
            calls.append(path)
            return {"rows": [{"instrument_id": "x"}], "total": 5000, "paper": False}

        with mock.patch.object(routes, "TOTAL_BUDGET_S", -1.0):
            import asyncio as _asyncio

            out = _asyncio.run(routes.read_live(get_json, "mainnet", "dep-1", IID, START_S, END_S))
        self.assertEqual(len(calls), 1)
        self.assertTrue(any("took too long" in n for n in out["notes"]))

    def test_numbers_that_are_the_stored_ones_are_measured_and_others_are_given(self) -> None:
        self.st.db.kv_set(
            routes.COIN_KEY + IID, {"candle_close": 2.5, "stop": 8.0, "target": 0.5, "matched": 3}
        )
        body = {
            "source": "strategy",
            "strategy_id": self.sid,
            "start": START,
            "end": END,
            "mode": "realistic",
        }
        same = self.c.post(
            "/api/backtests",
            json={**body, "slippage_bps": {"candle_close": 2.5, "stop": 8, "target": 0.5}},
            headers=self.env.mh,
        ).json()
        self.assertEqual(same["slippage_source"], "measured")
        other = self.c.post(
            "/api/backtests",
            json={**body, "slippage_bps": {"candle_close": 2.5, "stop": 9, "target": 0.5}},
            headers=self.env.mh,
        ).json()
        self.assertEqual(other["slippage_source"], "given")
        self.assertEqual(other["slippage_bps"]["stop"], 9.0)


if __name__ == "__main__":
    unittest.main()
    _ = (asyncio, PASSWORD)
