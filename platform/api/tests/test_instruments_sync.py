"""
Patch 1.2: the synchronized instrument registry.

Covered: the additive/idempotent table migration (old databases keep working), the sync against a
MOCKED Bybit (paging, merge, status changes, delisting marked and never deleted, revival, failure keeps
the old data, empty listing, ticker failure, rate-limit backoff), the 6 h scheduler, the "Sync now"
endpoint (session + CSRF + cooldown), the search/filter API, favourites, the backward compatible
`GET /api/data/instruments`, and the pre-run checks using synced limits.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import httpx

from platform_api import catalog_ops, instruments_sync
from platform_api.db import Database

from .helpers import ORIGIN, Env, logged_in_env
from .test_sizing import golden_graph


def item(
    symbol: str,
    *,
    status: str = "Trading",
    base: str | None = None,
    quote: str = "USDT",
    spot: bool = False,
    lot: str = "0.001",
    leverage: str = "100.00",
) -> dict[str, Any]:
    base = base if base is not None else symbol.removesuffix(quote)
    if spot:
        return {
            "symbol": symbol,
            "baseCoin": base,
            "quoteCoin": quote,
            "status": status,
            "lotSizeFilter": {
                "basePrecision": lot,
                "minOrderQty": lot,
                "maxOrderQty": "500",
                "minOrderAmt": "1",
            },
            "priceFilter": {"tickSize": "0.01"},
        }
    return {
        "symbol": symbol,
        "baseCoin": base,
        "quoteCoin": quote,
        "status": status,
        "leverageFilter": {"minLeverage": "1", "maxLeverage": leverage, "leverageStep": "0.01"},
        "priceFilter": {"tickSize": "0.10"},
        "lotSizeFilter": {
            "minOrderQty": lot,
            "maxOrderQty": "1000",
            "qtyStep": lot,
            "minNotionalValue": "5",
        },
    }


class FakeBybit:
    """
    A mocked Bybit public API: paged `instruments-info`, `tickers`, scripted failures.
    """

    def __init__(self, page_size: int = 2) -> None:
        self.page_size = page_size
        self.listings: dict[str, list[dict[str, Any]]] = {
            "linear": [item("BTCUSDT"), item("ETHUSDT"), item("SOLUSDT", lot="0.1")],
            "inverse": [item("BTCUSD", quote="USD", lot="1")],
            "spot": [item("BTCUSDT", spot=True), item("DOGEUSDT", spot=True, lot="1")],
        }
        self.turnover: dict[str, dict[str, tuple[str, str]]] = {
            "linear": {"BTCUSDT": ("9000000", "70000"), "ETHUSDT": ("500000", "3500")},
            "inverse": {"BTCUSD": ("100", "70010")},
            "spot": {"BTCUSDT": ("800", "70001")},
        }
        self.script: dict[str, list[Any]] = {}  # "path:category" -> responses to return first
        self.requests: list[tuple[str, str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        category = request.url.params.get("category", "")
        cursor = request.url.params.get("cursor", "")
        self.requests.append((path, category, cursor))
        queued = self.script.get(f"{path}:{category}")
        if queued:
            step = queued.pop(0)
            if isinstance(step, httpx.Response):
                return step
            if step is not None:
                return httpx.Response(200, json=step)
        if path.endswith("/instruments-info"):
            rows = self.listings.get(category, [])
            start = int(cursor or 0)
            chunk = rows[start : start + self.page_size]
            more = start + self.page_size < len(rows)
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "result": {
                        "category": category,
                        "list": chunk,
                        "nextPageCursor": str(start + self.page_size) if more else "",
                    },
                },
            )
        if path.endswith("/tickers"):
            tickers = [
                {"symbol": s, "turnover24h": t, "lastPrice": p}
                for s, (t, p) in self.turnover.get(category, {}).items()
            ]
            return httpx.Response(200, json={"retCode": 0, "result": {"list": tickers}})
        return httpx.Response(404)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


class FastSleep:
    """
    Replaces `asyncio.sleep` so backoff tests take no time; records the requested delays.
    """

    def __init__(self) -> None:
        self.delays: list[float] = []
        self._real = asyncio.sleep

    async def __call__(self, delay: float, *a: Any, **k: Any) -> None:
        self.delays.append(delay)
        await self._real(0)


def row_of(db: Database, instrument_id: str) -> dict[str, Any]:
    row = db.instrument_get(instrument_id)
    assert row is not None, instrument_id
    return row


class TestMigration(unittest.TestCase):
    def test_creating_the_table_is_idempotent_and_keeps_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "platform.db"
            first = Database(path)
            first.create_strategy("kept")
            first.instruments_apply(
                "LINEAR", [instruments_sync.parse_instrument("LINEAR", item("BTCUSDT"))], 1.0
            )
            first.close()
            second = Database(path)  # opening again re-runs the migration
            second.close()
            third = Database(path)
            self.assertEqual(len(third.list_strategies()), 1)
            self.assertEqual(third.instruments_summary()["total"], 1)
            third.close()

    def test_an_old_database_without_the_table_gains_it_and_keeps_working(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "platform.db"
            old = sqlite3.connect(path)
            old.executescript(
                "CREATE TABLE strategies (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
                "created_at REAL NOT NULL, updated_at REAL NOT NULL, "
                "current_version INTEGER NOT NULL DEFAULT 0, deleted INTEGER NOT NULL DEFAULT 0);"
                "INSERT INTO strategies VALUES ('s1','old strategy',1,1,0,0);"
            )
            old.commit()
            old.close()
            db = Database(path)
            self.assertEqual([s["name"] for s in db.list_strategies()], ["old strategy"])
            self.assertEqual(db.instruments_summary(), {"total": 0, "trading": 0, "delisted": 0})
            columns = {r["name"] for r in db.all("PRAGMA table_info(instruments)")}
            self.assertTrue({"instrument_id", "turnover_24h", "delisted", "synced_at"} <= columns)
            db.close()


class SyncBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "platform.db")
        self.addCleanup(self.db.close)
        self.bybit = FakeBybit()
        self.client = httpx.AsyncClient(
            base_url="https://bybit.test", transport=self.bybit.transport()
        )
        self.registry = instruments_sync.InstrumentRegistry(self.db, self.client)
        self.sleep = FastSleep()
        patch = mock.patch.object(asyncio, "sleep", self.sleep)
        patch.start()
        self.addCleanup(patch.stop)

    async def asyncTearDown(self) -> None:
        await self.client.aclose()


class TestSync(SyncBase):
    async def test_pages_merge_and_store_the_limits(self) -> None:
        status = await self.registry.sync()
        self.assertTrue(status["ok"])
        self.assertEqual(status["total"], 6)
        linear_pages = [
            r for r in self.bybit.requests if r[:2] == ("/v5/market/instruments-info", "linear")
        ]
        self.assertEqual([r[2] for r in linear_pages], ["", "2"])  # 3 rows, 2 per page
        btc = row_of(self.db, "BTCUSDT-LINEAR.BYBIT")
        self.assertEqual(
            (
                btc["tick_size"],
                btc["lot_step"],
                btc["min_qty"],
                btc["max_qty"],
                btc["min_notional"],
            ),
            ("0.10", "0.001", "0.001", "1000", 5.0),
        )
        self.assertEqual(
            (btc["max_leverage"], btc["turnover_24h"], btc["last_price"]),
            (100.0, 9000000.0, 70000.0),
        )
        self.assertEqual(
            (btc["base_coin"], btc["quote_coin"], btc["status"], btc["delisted"]),
            ("BTC", "USDT", "Trading", 0),
        )
        sol = row_of(self.db, "SOLUSDT-LINEAR.BYBIT")
        self.assertEqual(sol["turnover_24h"], 0)  # no ticker: starts at 0
        spot = row_of(
            self.db, "DOGEUSDT-SPOT.BYBIT"
        )  # spot: basePrecision is the step, minOrderAmt
        self.assertEqual(
            (spot["lot_step"], spot["min_notional"], spot["max_leverage"]), ("1", 1.0, None)
        )
        inverse = row_of(self.db, "BTCUSD-INVERSE.BYBIT")
        self.assertEqual(inverse["quote_coin"], "USD")
        self.assertEqual(status["products"]["LINEAR"]["added"], 3)
        self.assertIsNotNone(status["last_ok"])

    async def test_hyphenated_dated_futures_are_skipped(self) -> None:
        self.bybit.listings["linear"].append(item("BTCUSDT-27MAR26"))
        await self.registry.sync()
        self.assertIsNone(self.db.instrument_get("BTCUSDT-27MAR26-LINEAR.BYBIT"))
        self.assertEqual(self.db.instruments_summary()["total"], 6)

    async def test_second_sync_updates_status_and_limits_and_keeps_first_seen(self) -> None:
        await self.registry.sync()
        first_seen = row_of(self.db, "ETHUSDT-LINEAR.BYBIT")["first_seen"]
        self.bybit.listings["linear"][1] = item(
            "ETHUSDT", status="PreLaunch", lot="0.01", leverage="50"
        )
        self.bybit.turnover["linear"]["ETHUSDT"] = ("777", "3600")
        time.sleep(0.01)
        status = await self.registry.sync()
        eth = row_of(self.db, "ETHUSDT-LINEAR.BYBIT")
        self.assertEqual(
            (eth["status"], eth["lot_step"], eth["max_leverage"]), ("PreLaunch", "0.01", 50.0)
        )
        self.assertEqual((eth["turnover_24h"], eth["last_price"]), (777.0, 3600.0))
        self.assertEqual(eth["first_seen"], first_seen)
        self.assertEqual(status["products"]["LINEAR"]["updated"], 1)
        self.assertEqual(status["products"]["LINEAR"]["unchanged"], 2)

    async def test_a_vanished_instrument_is_marked_delisted_not_deleted_and_can_return(
        self,
    ) -> None:
        await self.registry.sync()
        gone = self.bybit.listings["linear"].pop(2)  # SOLUSDT
        status = await self.registry.sync()
        sol = row_of(self.db, "SOLUSDT-LINEAR.BYBIT")
        self.assertEqual((sol["delisted"], sol["status"]), (1, "Delisted"))
        self.assertEqual(sol["lot_step"], "0.1")  # the old limits are kept
        self.assertEqual(status["products"]["LINEAR"]["delisted"], 1)
        self.assertEqual(status["delisted"], 1)
        self.assertEqual(row_of(self.db, "BTCUSDT-LINEAR.BYBIT")["delisted"], 0)
        # other products are not touched by a LINEAR delisting (same symbol in SPOT stays)
        self.assertEqual(row_of(self.db, "BTCUSDT-SPOT.BYBIT")["delisted"], 0)
        again = await self.registry.sync()  # stays marked, counted once
        self.assertEqual(again["products"]["LINEAR"]["delisted"], 0)
        self.bybit.listings["linear"].append(gone)  # listed again
        back = await self.registry.sync()
        self.assertEqual(back["products"]["LINEAR"]["revived"], 1)
        self.assertEqual(row_of(self.db, "SOLUSDT-LINEAR.BYBIT")["delisted"], 0)
        self.assertEqual(row_of(self.db, "SOLUSDT-LINEAR.BYBIT")["status"], "Trading")

    async def test_a_failing_product_keeps_its_old_rows_while_the_others_merge(self) -> None:
        await self.registry.sync()
        ok_at = self.registry.status()["last_ok"]
        self.bybit.listings["linear"].pop(0)  # BTCUSDT would be delisted ...
        self.bybit.listings["spot"].append(item("XRPUSDT", spot=True))
        self.bybit.script["/v5/market/instruments-info:linear"] = [httpx.Response(500)] * 20
        status = await self.registry.sync()
        self.assertFalse(status["ok"])
        self.assertFalse(status["products"]["LINEAR"]["ok"])
        self.assertIn("kept failing", status["products"]["LINEAR"]["error"])
        self.assertEqual(row_of(self.db, "BTCUSDT-LINEAR.BYBIT")["delisted"], 0)  # ... but was kept
        self.assertTrue(status["products"]["SPOT"]["ok"])
        self.assertIsNotNone(self.db.instrument_get("XRPUSDT-SPOT.BYBIT"))
        self.assertEqual(status["last_ok"], ok_at)  # the last COMPLETE success is unchanged

    async def test_an_empty_listing_is_a_failure_and_delists_nothing(self) -> None:
        await self.registry.sync()
        self.bybit.listings["inverse"] = []
        status = await self.registry.sync()
        self.assertFalse(status["products"]["INVERSE"]["ok"])
        self.assertEqual(row_of(self.db, "BTCUSD-INVERSE.BYBIT")["delisted"], 0)

    async def test_a_malformed_response_is_a_failure(self) -> None:
        await self.registry.sync()
        self.bybit.script["/v5/market/instruments-info:spot"] = [{"retCode": 0}]  # no "result"
        status = await self.registry.sync()
        self.assertFalse(status["products"]["SPOT"]["ok"])
        self.assertEqual(self.db.instruments_summary()["delisted"], 0)

    async def test_tickers_failing_keeps_the_stored_turnover(self) -> None:
        await self.registry.sync()
        self.bybit.script["/v5/market/tickers:linear"] = [httpx.Response(500)] * 20
        self.bybit.listings["linear"][0] = item("BTCUSDT", lot="0.002")
        status = await self.registry.sync()
        self.assertTrue(status["products"]["LINEAR"]["ok"])
        self.assertIn("turnover not refreshed", status["products"]["LINEAR"]["warning"])
        btc = row_of(self.db, "BTCUSDT-LINEAR.BYBIT")
        self.assertEqual(
            (btc["lot_step"], btc["turnover_24h"], btc["last_price"]), ("0.002", 9000000.0, 70000.0)
        )

    async def test_rate_limits_back_off_and_recover(self) -> None:
        limited = httpx.Response(429, headers={"Retry-After": "3"})
        coded = {"retCode": 10006, "retMsg": "Too many visits"}
        self.bybit.script["/v5/market/instruments-info:linear"] = [limited, coded]
        status = await self.registry.sync()
        self.assertTrue(status["products"]["LINEAR"]["ok"])
        waits = [d for d in self.sleep.delays if d >= 1]
        self.assertGreaterEqual(len(waits), 2)
        self.assertEqual(waits[0], 3)  # Retry-After honoured
        self.assertGreaterEqual(waits[1], 2)  # then exponential backoff
        self.assertEqual(self.db.instruments_summary()["total"], 6)

    async def test_a_sync_never_runs_twice_at_once(self) -> None:
        gate = asyncio.Event()
        real = self.registry._sync_product

        async def slow(product: str) -> dict[str, Any]:
            await gate.wait()
            return await real(product)

        self.registry._sync_product = slow  # type: ignore[method-assign]
        first = asyncio.create_task(self.registry.sync())
        await asyncio.sleep(0)
        self.assertTrue(self.registry.running)
        during = await self.registry.sync()  # returns the running status, starts nothing
        self.assertTrue(during["running"])
        gate.set()
        done = await first
        self.assertFalse(done["running"])
        self.assertEqual(done["total"], 6)


class TestRobustness(SyncBase):
    async def test_a_garbled_entry_fails_only_its_product_and_the_status_is_finalised(self) -> None:
        await self.registry.sync()
        self.bybit.listings["linear"].append("not a dict")  # type: ignore[arg-type]
        self.bybit.listings["spot"].append(item("XRPUSDT", spot=True))
        status = await self.registry.sync()
        # a non-dict entry is skipped, it does not abort anything
        self.assertTrue(status["ok"])
        self.assertIsNotNone(self.db.instrument_get("XRPUSDT-SPOT.BYBIT"))
        self.bybit.script["/v5/market/instruments-info:inverse"] = [
            {"retCode": 0, "result": {"list": "garbage", "nextPageCursor": ""}}
        ]
        self.bybit.listings["spot"].append(item("ADAUSDT", spot=True))
        status = await self.registry.sync()
        self.assertFalse(status["ok"])
        self.assertFalse(status["products"]["INVERSE"]["ok"])
        self.assertTrue(status["products"]["SPOT"]["ok"])  # the others still merged
        self.assertIsNotNone(self.db.instrument_get("ADAUSDT-SPOT.BYBIT"))
        self.assertIsNotNone(status["last_finished"])
        self.assertFalse(status["running"])

    async def test_an_unexpected_exception_still_finalises_the_status(self) -> None:
        async def boom(product: str) -> dict[str, Any]:
            raise RuntimeError("boom")

        self.registry._sync_product = boom  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            await self.registry.sync()
        status = self.registry.status()
        self.assertFalse(status["running"])
        self.assertIsNotNone(status["last_finished"])
        self.assertFalse(status["ok"])

    async def test_malformed_field_values_are_not_stored(self) -> None:
        bad = item("BTCUSDT", base="x" * 5000)
        bad["priceFilter"]["tickSize"] = "abc"
        bad["lotSizeFilter"]["qtyStep"] = "{'x': 1}"
        bad["lotSizeFilter"]["minOrderQty"] = "-1"
        bad["lotSizeFilter"]["maxOrderQty"] = "1e999"
        bad["lotSizeFilter"]["minNotionalValue"] = "nan"
        bad["leverageFilter"]["maxLeverage"] = "-5"
        bad["status"] = "Tra ding!" * 10
        bad["contractType"] = ["x"]
        self.bybit.listings["linear"] = [bad]
        await self.registry.sync()
        row = row_of(self.db, "BTCUSDT-LINEAR.BYBIT")
        self.assertEqual(
            (row["tick_size"], row["lot_step"], row["min_qty"], row["max_qty"]), (None,) * 4
        )
        self.assertEqual((row["min_notional"], row["max_leverage"]), (None, None))
        self.assertEqual(
            (row["base_coin"], row["status"], row["contract_type"]), ("", "Unknown", None)
        )
        sane = instruments_sync.parse_instrument("LINEAR", item("ETHUSDT"))
        assert sane is not None
        self.assertEqual(
            (sane["tick_size"], sane["lot_step"], sane["status"]), ("0.10", "0.001", "Trading")
        )
        self.assertEqual(instruments_sync.parse_instrument("LINEAR", {"symbol": ["x"]}), None)

    async def test_a_listing_that_shrinks_a_lot_is_not_applied(self) -> None:
        full = [item(f"S{i:02d}USDT") for i in range(20)]
        self.bybit.listings["linear"] = full
        await self.registry.sync()
        self.assertEqual(self.db.instruments_summary()["trading"], 20 + 1 + 2)  # + inverse, spot
        self.bybit.listings["linear"] = full[:5]  # a truncated answer
        status = await self.registry.sync()
        self.assertFalse(status["products"]["LINEAR"]["ok"])
        self.assertIn("not applied", status["products"]["LINEAR"]["error"])
        self.assertEqual(self.db.instruments_summary()["delisted"], 0)
        self.bybit.listings["linear"] = full[:15]  # a normal shrink is fine
        status = await self.registry.sync()
        self.assertTrue(status["products"]["LINEAR"]["ok"])
        self.assertEqual(status["products"]["LINEAR"]["delisted"], 5)

    async def test_the_contract_type_is_stored(self) -> None:
        fut = item("BTCUSDH26", quote="USD")
        fut["contractType"] = "InverseFutures"
        perp = item("BTCUSD", quote="USD")
        perp["contractType"] = "InversePerpetual"
        self.bybit.listings["inverse"] = [perp, fut]
        await self.registry.sync()
        self.assertEqual(
            row_of(self.db, "BTCUSDH26-INVERSE.BYBIT")["contract_type"], "InverseFutures"
        )
        self.assertEqual(
            row_of(self.db, "BTCUSD-INVERSE.BYBIT")["contract_type"], "InversePerpetual"
        )
        self.assertIsNone(row_of(self.db, "BTCUSDT-SPOT.BYBIT")["contract_type"])


class TestScheduler(unittest.IsolatedAsyncioTestCase):
    async def test_first_sync_is_immediate_then_every_interval_or_retry_after_a_failure(
        self,
    ) -> None:
        outcomes = [True, False, True]
        delays: list[float] = []

        class Stub:
            calls = 0

            async def sync(self) -> dict[str, Any]:
                ok = outcomes[self.calls]
                self.calls += 1
                return {"ok": ok}

        stub = Stub()

        async def sleep(delay: float) -> None:
            delays.append(delay)
            if len(delays) == 3:
                raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await instruments_sync.run_scheduler(stub, sleep=sleep)  # type: ignore[arg-type]
        self.assertEqual(stub.calls, 3)  # synced before the first sleep
        self.assertEqual(
            delays,
            [
                instruments_sync.SYNC_INTERVAL_SECS,
                instruments_sync.RETRY_SECS,
                instruments_sync.SYNC_INTERVAL_SECS,
            ],
        )
        self.assertEqual(instruments_sync.SYNC_INTERVAL_SECS, 6 * 3600)

    async def test_a_crashing_sync_does_not_stop_the_scheduler(self) -> None:
        calls = 0

        class Stub:
            async def sync(self) -> dict[str, Any]:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise RuntimeError("boom")
                return {"ok": True}

        delays: list[float] = []

        async def sleep(delay: float) -> None:
            delays.append(delay)
            if len(delays) == 2:
                raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await instruments_sync.run_scheduler(Stub(), sleep=sleep)  # type: ignore[arg-type]
        self.assertEqual(delays, [instruments_sync.RETRY_SECS, instruments_sync.SYNC_INTERVAL_SECS])


class ApiBase(unittest.TestCase):
    def make(self, bybit: FakeBybit | None = None, **kw: Any) -> Env:
        self.bybit = bybit or FakeBybit()
        env = logged_in_env(public_transport=self.bybit.transport(), **kw)
        self.addCleanup(env.close)
        self.env = env
        self.c = env.client
        patch = mock.patch.object(instruments_sync, "COOLDOWN_SECS", 0)
        patch.start()
        self.addCleanup(patch.stop)
        return env

    def sync(self) -> dict[str, Any]:
        r = self.c.post("/api/instruments/sync", headers=self.env.mh)
        self.assertEqual(r.status_code, 202, r.text)
        return self.wait_sync()

    def wait_sync(self) -> dict[str, Any]:
        for _ in range(200):
            status = self.c.get("/api/instruments/sync").json()
            if not status["running"] and status["last_finished"]:
                return status
            time.sleep(0.02)
        self.fail("the sync did not finish")

    def ids(self, **params: Any) -> list[str]:
        r = self.c.get("/api/instruments", params=params)
        self.assertEqual(r.status_code, 200, r.text)
        return [i["instrument_id"] for i in r.json()["instruments"]]


class TestSyncNow(ApiBase):
    def test_needs_a_session_and_csrf(self) -> None:
        env = self.make()
        self.assertEqual(self.c.post("/api/instruments/sync", headers=ORIGIN).status_code, 403)
        self.assertEqual(
            self.c.post(
                "/api/instruments/sync", headers={**ORIGIN, "X-CSRF-Token": "nope"}
            ).status_code,
            403,
        )
        evil = {"Origin": "http://evil.example", "X-CSRF-Token": env.csrf}
        self.assertEqual(self.c.post("/api/instruments/sync", headers=evil).status_code, 403)
        self.assertEqual(
            self.c.post("/api/instruments/sync", headers={"X-CSRF-Token": env.csrf}).status_code,
            403,
        )
        self.assertEqual(self.bybit.requests, [])  # nothing reached Bybit
        anon = Env()
        self.addCleanup(anon.close)
        self.assertEqual(anon.client.post("/api/instruments/sync", headers=ORIGIN).status_code, 401)
        self.assertEqual(anon.client.get("/api/instruments").status_code, 401)
        self.assertEqual(anon.client.get("/api/instruments/sync").status_code, 401)

    def test_sync_now_fills_the_registry_and_is_audited(self) -> None:
        self.make()
        self.assertEqual(self.c.get("/api/instruments").json()["total"], 0)
        status = self.sync()
        self.assertTrue(status["ok"])
        self.assertEqual(status["total"], 6)
        self.assertEqual(self.c.get("/api/instruments").json()["total"], 6)
        audit = self.c.get("/api/audit?limit=50").json()["entries"]
        self.assertIn("instruments_sync", [e["action"] for e in audit])

    def test_cooldown_and_running_are_refused(self) -> None:
        self.make()
        with mock.patch.object(instruments_sync, "COOLDOWN_SECS", 600):
            self.sync()
            r = self.c.post("/api/instruments/sync", headers=self.env.mh)
            self.assertEqual(r.status_code, 429)
            self.assertEqual(r.json()["error"], "sync_cooldown")
            self.assertIn("Retry-After", r.headers)
        registry = self.env.app.state.platform.instruments
        registry.running = True
        r = self.c.post("/api/instruments/sync", headers=self.env.mh)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "sync_running"))
        registry.running = False

    def test_a_failed_manual_sync_is_reported_and_keeps_the_data(self) -> None:
        self.make()
        self.sync()
        for category in ("linear", "inverse", "spot"):
            self.bybit.script[f"/v5/market/instruments-info:{category}"] = [
                httpx.Response(503)
            ] * 20
        with mock.patch.object(asyncio, "sleep", FastSleep()):
            status = self.sync()
        self.assertFalse(status["ok"])
        self.assertEqual(status["total"], 6)
        self.assertEqual(status["delisted"], 0)
        self.assertTrue(status["last_ok"])

    def test_the_server_syncs_at_start_when_enabled(self) -> None:
        self.make(instrument_sync=True)
        status = self.wait_sync()
        self.assertTrue(status["ok"])
        self.assertEqual(status["total"], 6)


class TestPickerApi(ApiBase):
    def setUp(self) -> None:
        self.make()
        self.sync()

    def test_default_order_is_by_turnover(self) -> None:
        self.assertEqual(
            self.ids(product="LINEAR"),
            ["BTCUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT", "SOLUSDT-LINEAR.BYBIT"],
        )
        self.assertEqual(self.ids(product="LINEAR", sort="symbol")[0], "BTCUSDT-LINEAR.BYBIT")

    def test_filters(self) -> None:
        self.assertEqual(len(self.ids()), 6)
        self.assertEqual(self.ids(product="spot"), ["BTCUSDT-SPOT.BYBIT", "DOGEUSDT-SPOT.BYBIT"])
        self.assertEqual(self.ids(quote="USD"), ["BTCUSD-INVERSE.BYBIT"])
        self.assertEqual(
            self.ids(product="LINEAR", min_turnover=1_000_000), ["BTCUSDT-LINEAR.BYBIT"]
        )
        self.assertEqual(
            self.ids(product="LINEAR", min_turnover=1000),
            ["BTCUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"],
        )
        self.assertEqual(self.ids(q="eth"), ["ETHUSDT-LINEAR.BYBIT"])
        self.assertEqual(self.ids(q="doge"), ["DOGEUSDT-SPOT.BYBIT"])
        self.assertEqual(self.ids(q="%"), [])  # no wildcard injection
        self.assertEqual(
            self.ids(status="Trading", product="SPOT"),
            ["BTCUSDT-SPOT.BYBIT", "DOGEUSDT-SPOT.BYBIT"],
        )
        self.assertEqual(self.ids(status="PreLaunch"), [])
        quotes = self.c.get("/api/instruments").json()["quote_coins"]
        self.assertEqual(quotes, ["USD", "USDT"])
        self.assertEqual(
            self.c.get("/api/instruments", params={"product": "SPOT"}).json()["quote_coins"],
            ["USDT"],
        )

    def test_delisted_are_only_listed_by_the_delisted_status(self) -> None:
        self.bybit.listings["linear"].pop(2)
        self.sync()
        self.assertNotIn("SOLUSDT-LINEAR.BYBIT", self.ids(status="Trading"))
        self.assertEqual(self.ids(status="Delisted"), ["SOLUSDT-LINEAR.BYBIT"])
        self.assertIn("SOLUSDT-LINEAR.BYBIT", self.ids())  # no status filter: everything
        row = self.c.get("/api/instruments/SOLUSDT-LINEAR.BYBIT").json()
        self.assertTrue(row["delisted"])
        self.assertEqual(row["lot_step"], "0.1")

    def test_paging(self) -> None:
        page = self.c.get(
            "/api/instruments", params={"limit": 2, "offset": 2, "sort": "symbol"}
        ).json()
        self.assertEqual((page["total"], len(page["instruments"])), (6, 2))
        self.assertEqual(page["offset"], 2)

    def test_bad_parameters(self) -> None:
        for params in (
            {"product": "OPTION"},
            {"sort": "x"},
            {"limit": 0},
            {"limit": 5000},
            {"offset": -1},
        ):
            self.assertEqual(self.c.get("/api/instruments", params=params).status_code, 422, params)
        self.assertEqual(
            self.c.get("/api/instruments", params={"min_turnover": -1}).status_code, 422
        )

    def test_one_instrument(self) -> None:
        r = self.c.get("/api/instruments/BTCUSDT-LINEAR.BYBIT")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(
            (body["tick_size"], body["max_leverage"], body["turnover_24h"]),
            ("0.10", 100.0, 9000000.0),
        )
        self.assertNotIn("first_seen", body)
        self.assertEqual(self.c.get("/api/instruments/NOPEUSDT-LINEAR.BYBIT").status_code, 404)
        self.assertEqual(self.c.get("/api/instruments/btc").status_code, 422)

    def test_favourites(self) -> None:
        mh = self.env.mh
        url = "/api/instruments/favorites"
        body = {"instrument_id": "ETHUSDT-LINEAR.BYBIT", "favorite": True}
        self.assertEqual(self.c.put(url, json=body, headers=ORIGIN).status_code, 403)
        r = self.c.put(url, json=body, headers=mh)
        self.assertEqual(r.json(), {"favorites": ["ETHUSDT-LINEAR.BYBIT"]})
        self.c.put(url, json={**body, "favorite": True}, headers=mh)  # idempotent
        self.assertEqual(self.ids(favorites="true"), ["ETHUSDT-LINEAR.BYBIT"])
        listed = self.c.get("/api/instruments", params={"product": "LINEAR"}).json()["instruments"]
        self.assertEqual(
            {i["instrument_id"]: i["favorite"] for i in listed}["ETHUSDT-LINEAR.BYBIT"], True
        )
        self.assertEqual(
            {i["instrument_id"]: i["favorite"] for i in listed}["BTCUSDT-LINEAR.BYBIT"], False
        )
        self.c.put(url, json={**body, "favorite": False}, headers=mh)
        self.assertEqual(self.ids(favorites="true"), [])
        bad = self.c.put(url, json={"instrument_id": "nope", "favorite": True}, headers=mh)
        self.assertEqual(bad.status_code, 422)
        extra = self.c.put(url, json={**body, "x": 1}, headers=mh)
        self.assertEqual(extra.status_code, 422)

    def test_favourites_are_capped(self) -> None:
        for i in range(instruments_sync.MAX_FAVORITES):
            instruments_sync.set_favorite(
                self.env.app.state.platform.db, f"S{i:04d}USDT-LINEAR.BYBIT", True
            )
        r = self.c.put(
            "/api/instruments/favorites",
            json={"instrument_id": "ZZZZUSDT-LINEAR.BYBIT", "favorite": True},
            headers=self.env.mh,
        )
        self.assertEqual((r.status_code, r.json()["error"]), (422, "too_many_favorites"))


class TestDataInstrumentsCompat(ApiBase):
    def test_served_from_the_registry_in_the_old_shape(self) -> None:
        self.make()
        self.sync()
        self.bybit.requests.clear()
        r = self.c.get("/api/data/instruments", params={"product": "LINEAR"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["product"], "LINEAR")
        self.assertEqual(
            r.json()["instruments"][0],
            {
                "symbol": "BTCUSDT",
                "base": "BTC",
                "quote": "USDT",
                "instrument_id": "BTCUSDT-LINEAR.BYBIT",
            },
        )
        self.assertEqual(
            [i["symbol"] for i in r.json()["instruments"]], ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
        )
        found = self.c.get("/api/data/instruments", params={"product": "linear", "q": "eth"}).json()
        self.assertEqual([i["symbol"] for i in found["instruments"]], ["ETHUSDT"])
        self.assertEqual(
            self.c.get("/api/data/instruments", params={"product": "X"}).status_code, 422
        )
        self.assertEqual(self.bybit.requests, [])  # no Bybit call: it is the registry
        # trading instruments only, as before
        self.bybit.listings["linear"][2] = item("SOLUSDT", status="Closed")
        self.sync()
        syms = [
            i["symbol"]
            for i in self.c.get("/api/data/instruments", params={"product": "LINEAR"}).json()[
                "instruments"
            ]
        ]
        self.assertEqual(syms, ["BTCUSDT", "ETHUSDT"])

    def test_falls_back_to_the_live_list_while_the_registry_is_empty(self) -> None:
        self.make()
        r = self.c.get("/api/data/instruments", params={"product": "LINEAR", "q": "BTC"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([i["symbol"] for i in r.json()["instruments"]], ["BTCUSDT"])
        self.assertTrue(self.bybit.requests)  # fetched live (and cached in memory)


class TestPreRunChecksUseSyncedLimits(ApiBase):
    def setUp(self) -> None:
        from platform_worker import fixtures

        self.make()
        # a catalog with BTCUSDT only (written from the main thread like test_sizing does)
        self.cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        btc = fixtures.make_instrument()
        self.cat.write_instruments([btc])
        self.cat.write_bars(fixtures.make_bars(btc, 50))
        self.sol_sid = self.c.post(
            "/api/strategies",
            json={"name": "SOL", "graph": golden_graph("sol_min_lot")},
            headers=self.env.mh,
        ).json()["id"]

    def body(self, **kw: Any) -> dict[str, Any]:
        return {
            "source": "strategy",
            "strategy_id": self.sol_sid,
            "start": "2025-10-01T00:00:00Z",
            "end": "2025-12-01T00:00:00Z",
            "instrument_id": "SOLUSDT-LINEAR.BYBIT",
            **kw,
        }

    def codes(self) -> list[str]:
        r = self.c.post("/api/backtests/preflight", json=self.body(), headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        return [w["code"] for w in r.json()["warnings"]]

    def test_an_instrument_without_catalog_data_is_checked_with_the_synced_limits(self) -> None:
        self.assertEqual(self.codes(), ["sizing_unchecked"])  # empty registry, empty catalog
        self.sync()  # SOLUSDT: lot step 0.1, min qty 0.1 -> the graph's 0.02 position cap is below it
        self.assertEqual(self.codes(), ["max_position_below_lot"])

    def test_the_catalog_still_wins_when_it_has_the_instrument(self) -> None:
        from platform_worker import fixtures

        self.sync()
        sol = fixtures.make_instrument("SOLUSDT", size_increment="0.001")
        self.cat.write_instruments([sol])
        self.cat.write_bars(fixtures.make_bars(sol, 50))
        # catalog lot 0.001 (the registry says 0.1): 0.02 is fine, so no warning
        self.assertEqual(self.codes(), [])

    def test_spec_from_row(self) -> None:
        self.assertIsNone(instruments_sync.spec_from_row(None))
        self.assertIsNone(instruments_sync.spec_from_row({"lot_step": None}))
        db = self.env.app.state.platform.db
        self.sync()
        spec, price = instruments_sync.spec_from_row(db.instrument_get("BTCUSDT-LINEAR.BYBIT"))  # type: ignore[misc]
        self.assertEqual(
            (
                spec["size_increment"],
                spec["price_precision"],
                spec["size_precision"],
                spec["min_notional"],
            ),
            ("0.001", 1, 3, 5.0),
        )
        self.assertEqual((price, spec["source"]), (70000.0, "registry"))
        json.dumps(spec)  # plain JSON values


if __name__ == "__main__":
    unittest.main()
