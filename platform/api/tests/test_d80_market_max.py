"""
Patch D80: Bybit's largest MARKET order (`maxMktOrderQty`, lower than `maxOrderQty`) is stored in the instrument registry
and travels to the strategy: into a backtest job file, into a deployment manifest, and into the size check.

Everything is optional. A registry row from before D80 has no figure until the next sync; a job file, a manifest and a
size check without it are exactly what they were.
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

from platform_api import instruments_sync, manifest, sizing_check
from platform_api.backtests import BacktestRequest, BacktestService
from platform_api.db import Database

from .test_instruments_sync import ApiBase, FakeBybit, SyncBase, item, row_of
from .test_multi_deployments import BTC, ETH, RISK, SOL
from .test_multi_instrument_deployments import MultiInstrumentBase

DEMO = "DEMOUSDT-LINEAR.BYBIT"


def with_market(symbol: str, figure: str | None, **kw: Any) -> dict[str, Any]:
    raw = item(symbol, **kw)
    if figure is not None:
        raw["lotSizeFilter"]["maxMktOrderQty"] = figure
    return raw


class TestParsing(unittest.TestCase):
    def test_the_figure_is_stored_as_text_next_to_the_maximum(self) -> None:
        row = instruments_sync.parse_instrument("LINEAR", with_market("DEMOUSDT", "197500"))
        assert row is not None
        self.assertEqual((row["max_qty"], row["max_mkt_qty"]), ("1000", "197500"))

    def test_a_missing_or_garbled_figure_is_none(self) -> None:
        for raw in (None, "", "abc", "1e5", "-5", "197500; drop", 5.5, True, [1]):
            with self.subTest(value=raw):
                entry = with_market("DEMOUSDT", None)
                if raw is not None:
                    entry["lotSizeFilter"]["maxMktOrderQty"] = raw
                row = instruments_sync.parse_instrument("LINEAR", entry)
                assert row is not None
                if raw == 5.5:
                    self.assertEqual(
                        row["max_mkt_qty"], "5.5"
                    )  # a number Bybit sends as one is text too
                else:
                    self.assertIsNone(row["max_mkt_qty"])

    def test_spot_has_none(self) -> None:
        row = instruments_sync.parse_instrument("SPOT", item("DOGEUSDT", spot=True))
        assert row is not None
        self.assertIsNone(row["max_mkt_qty"])

    def test_the_helper_gives_a_positive_number_or_none(self) -> None:
        self.assertEqual(instruments_sync.market_max_qty({"max_mkt_qty": "197500"}), 197500.0)
        self.assertEqual(instruments_sync.market_max_qty({"max_mkt_qty": "0.5"}), 0.5)
        for row in (
            None,
            {},
            {"max_mkt_qty": None},
            {"max_mkt_qty": "0"},
            {"max_mkt_qty": ""},
            {"max_mkt_qty": "x"},
        ):
            with self.subTest(row=row):
                self.assertIsNone(instruments_sync.market_max_qty(row))


class TestTheRegistry(SyncBase):
    async def test_a_sync_stores_it_and_the_api_row_returns_it(self) -> None:
        self.bybit.listings["linear"] = [
            with_market("BTCUSDT", "150"),
            with_market("DEMOUSDT", "197500", lot="1"),
            item("ETHUSDT"),  # Bybit sent none
        ]
        await self.registry.sync()
        self.assertEqual(row_of(self.db, BTC)["max_mkt_qty"], "150")
        self.assertEqual(row_of(self.db, DEMO)["max_mkt_qty"], "197500")
        self.assertIsNone(row_of(self.db, ETH)["max_mkt_qty"])
        public = instruments_sync.public_row(row_of(self.db, DEMO))
        self.assertEqual((public["max_qty"], public["max_mkt_qty"]), ("1000", "197500"))
        spec, _price = instruments_sync.spec_from_row(row_of(self.db, DEMO))  # type: ignore[misc]
        self.assertEqual((spec["max_quantity"], spec["max_market_quantity"]), ("1000", "197500"))
        none_spec, _ = instruments_sync.spec_from_row(row_of(self.db, ETH))  # type: ignore[misc]
        self.assertIsNone(none_spec["max_market_quantity"])

    async def test_a_second_sync_fills_a_row_that_had_none_and_counts_it_as_updated(self) -> None:
        self.bybit.listings["linear"] = [item("BTCUSDT")]
        await self.registry.sync()
        self.assertIsNone(row_of(self.db, BTC)["max_mkt_qty"])
        self.bybit.listings["linear"] = [with_market("BTCUSDT", "150")]
        status = await self.registry.sync()
        self.assertEqual(row_of(self.db, BTC)["max_mkt_qty"], "150")
        self.assertEqual(status["products"]["LINEAR"]["updated"], 1)
        again = await self.registry.sync()  # nothing new: unchanged
        self.assertEqual(again["products"]["LINEAR"]["updated"], 0)

    async def test_a_figure_that_goes_away_is_not_kept(self) -> None:
        self.bybit.listings["linear"] = [with_market("BTCUSDT", "150")]
        await self.registry.sync()
        self.bybit.listings["linear"] = [item("BTCUSDT")]
        await self.registry.sync()
        self.assertIsNone(
            row_of(self.db, BTC)["max_mkt_qty"]
        )  # a stale cap would be wrong, none means unknown


class TestOldDatabase(unittest.TestCase):
    OLD = (
        "CREATE TABLE instruments (instrument_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, product TEXT NOT NULL, "
        "status TEXT NOT NULL, base_coin TEXT NOT NULL DEFAULT '', quote_coin TEXT NOT NULL DEFAULT '', "
        "contract_type TEXT, tick_size TEXT, lot_step TEXT, min_qty TEXT, max_qty TEXT, min_notional REAL, "
        "max_leverage REAL, last_price REAL, turnover_24h REAL NOT NULL DEFAULT 0, delisted INTEGER NOT NULL "
        "DEFAULT 0, first_seen REAL NOT NULL, last_seen REAL NOT NULL, synced_at REAL NOT NULL);"
        "INSERT INTO instruments (instrument_id, symbol, product, status, lot_step, min_qty, max_qty, "
        "first_seen, last_seen, synced_at) VALUES ('DEMOUSDT-LINEAR.BYBIT','DEMOUSDT','LINEAR','Trading','1','1',"
        "'500000',1,1,1);"
    )

    def test_the_column_is_added_the_row_is_kept_and_it_is_safe_to_repeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "platform.db"
            old = sqlite3.connect(path)
            old.executescript(self.OLD)
            old.commit()
            old.close()
            for _ in range(3):  # opening again runs the migration again
                db = Database(path)
                columns = {r["name"] for r in db.all("PRAGMA table_info(instruments)")}
                self.assertIn("max_mkt_qty", columns)
                row = db.instrument_get(DEMO)
                assert row is not None
                self.assertEqual((row["max_qty"], row["max_mkt_qty"]), ("500000", None))
                self.assertIsNone(instruments_sync.market_max_qty(row))
                spec, _ = instruments_sync.spec_from_row(
                    {
                        **row,
                        "quote_coin": "USDT",
                        "tick_size": "0.1",
                        "base_coin": "DEMO",
                        "last_price": 1.0,
                    }
                )  # type: ignore[misc]
                self.assertIsNone(spec["max_market_quantity"])
                db.close()

    def test_a_sync_after_the_migration_fills_it_and_changes_nothing_else(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "platform.db"
            old = sqlite3.connect(path)
            old.executescript(self.OLD)
            old.commit()
            old.close()
            db = Database(path)
            self.addCleanup(db.close)
            before = db.instrument_get(DEMO)
            assert before is not None
            fresh = instruments_sync.parse_instrument(
                "LINEAR", with_market("DEMOUSDT", "197500", lot="1")
            )
            assert fresh is not None
            db.instruments_apply("LINEAR", [fresh], time.time())
            after = db.instrument_get(DEMO)
            assert after is not None
            self.assertEqual(after["max_mkt_qty"], "197500")
            self.assertEqual(after["first_seen"], before["first_seen"])  # the same row, updated


class TestTheBacktestJob(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = Database(root / "p.db")
        self.addCleanup(self.db.close)
        self.svc = BacktestService(self.db, root / "jobs", root)
        self.inbox = root / "jobs" / "inbox"

    def submit(self, origin: str = "compiled", instrument: str = DEMO) -> dict[str, Any]:
        req = BacktestRequest(
            source="strategy",
            strategy_id="s1",
            start="2025-10-01T00:00:00Z",
            end="2025-10-02T00:00:00Z",
        )
        job = self.svc.submit(
            req,
            code="x = 1\n",
            code_sha256="h" * 64,
            instrument_id=instrument,
            interval="1-MINUTE",
            origin=origin,
            name="t",
            strategy_id="s1",
            strategy_version=1,
        )
        return json.loads((self.inbox / f"{job['id']}.json").read_text())

    def store(self, figure: str | None) -> None:
        row = instruments_sync.parse_instrument("LINEAR", with_market("DEMOUSDT", figure, lot="1"))
        assert row is not None
        self.db.instruments_apply("LINEAR", [row], time.time())

    def test_the_job_file_carries_the_figure_when_the_registry_has_it(self) -> None:
        self.store("197500")
        job = self.submit()
        self.assertEqual(job["market_max_qty"], 197500.0)
        stored = json.loads(self.db.one("SELECT params_json FROM backtests")["params_json"])  # type: ignore[index]
        self.assertEqual(stored["market_max_qty"], 197500.0)  # the run records what it used
        self.assertNotIn("code", stored)

    def test_a_job_file_without_it_is_what_it_was(self) -> None:
        for figure in (None,):
            self.store(figure)
        job = self.submit()
        self.assertNotIn("market_max_qty", job)
        self.assertEqual(job["options"], {})
        # an instrument the registry does not have at all
        self.assertNotIn("market_max_qty", self.submit(instrument="BTCUSDT-LINEAR.BYBIT"))

    def test_custom_code_never_gets_it(self) -> None:
        self.store("197500")
        self.assertNotIn("market_max_qty", self.submit(origin="custom"))

    def test_the_users_options_are_not_the_place_for_it(self) -> None:
        with self.assertRaises(Exception):
            BacktestRequest(
                source="strategy",
                strategy_id="s1",
                start="2025-10-01T00:00:00Z",
                end="2025-10-02T00:00:00Z",
                options={"max_market_qty": 5},  # type: ignore[arg-type]
            )


class TestTheDeployManifest(MultiInstrumentBase):
    def setUp(self) -> None:
        super().setUp()
        rows = [
            instruments_sync.parse_instrument("LINEAR", with_market("BTCUSDT", "150")),
            instruments_sync.parse_instrument("LINEAR", with_market("ETHUSDT", "2000")),
            *(
                instruments_sync.parse_instrument(
                    "LINEAR", item(s)
                )  # a sync that listed these without a figure
                for s in ("SOLUSDT", "XRPUSDT", "DOGEUSDT")
            ),
        ]
        self.db.instruments_apply("LINEAR", [r for r in rows if r], time.time())

    def raw(self) -> dict[str, Any]:
        return json.loads(next(self.env.config.deploy_dir.glob("active/*.json")).read_text())

    def test_a_single_coin_manifest_has_the_figure_in_its_risk(self) -> None:
        self.ok(BTC)
        raw = self.raw()
        self.assertEqual(raw["risk"]["max_market_qty"], 150.0)
        # and the node's own validation (the manifest module is shared) keeps it
        loaded = manifest.read_deployments(self.env.config.deploy_dir)
        self.assertEqual(loaded[0].manifest["risk"]["max_market_qty"], 150.0)

    def test_a_coin_the_registry_has_no_figure_for_gets_none(self) -> None:
        self.ok(SOL)
        self.assertNotIn("max_market_qty", self.raw()["risk"])
        self.assertEqual(
            set(self.raw()["risk"]),
            {"max_order_notional", "max_position_qty", "max_order_submit_rate"},
        )

    def test_many_coins_each_have_their_own(self) -> None:
        self.ok_many([BTC, ETH, SOL])
        raw = self.raw()
        self.assertEqual(
            [i.get("max_market_qty") for i in raw["instruments"]], [150.0, 2000.0, None]
        )
        self.assertEqual(
            raw["risk"]["max_market_qty"], 150.0
        )  # the first coin's, as the top level is
        by_coin = {
            e.manifest["instrument_id"]: e.manifest["risk"]
            for e in manifest.read_deployments(self.env.config.deploy_dir)
        }
        self.assertEqual(by_coin[BTC]["max_market_qty"], 150.0)
        self.assertEqual(by_coin[ETH]["max_market_qty"], 2000.0)
        self.assertNotIn("max_market_qty", by_coin[SOL])

    def test_the_stored_row_is_what_the_user_asked_for_and_a_resume_still_works(self) -> None:
        dep = self.ok(BTC)
        row = self.db.one("SELECT risk_json FROM deployments WHERE id=?", (dep["id"],))
        assert row is not None
        stored = json.loads(row["risk_json"])
        self.assertNotIn(
            "max_market_qty", stored
        )  # RiskLimits forbids unknown keys: a resume reads this row
        self.assertEqual(stored["max_position_qty"], RISK["max_position_qty"])
        # a resume builds its request from the stored row and publishes a new manifest with a fresh figure
        r = self.c.post(f"/api/deployments/{dep['id']}/resume", json={}, headers=self.env.mh)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.raw()["risk"]["max_market_qty"], 150.0)

    def test_the_stored_coin_list_has_no_market_figure(self) -> None:
        dep = self.ok_many([BTC, ETH])
        row = self.db.one("SELECT instruments_json FROM deployments WHERE id=?", (dep["id"],))
        assert row is not None
        self.assertEqual(
            {k for i in json.loads(row["instruments_json"]) for k in i},
            {"instrument_id", "max_position_qty"},
        )


class TestTheSizeCheck(unittest.TestCase):
    """
    An entry is a market order: the size check cuts it at the market maximum, as the strategy does.
    """

    SPEC = {
        "instrument_id": DEMO,
        "size_increment": "1",
        "min_quantity": "1",
        "max_quantity": "500000",
        "min_notional": 5.0,
        "margin_init": 0.1,
    }

    def inputs(self, qty: float) -> dict[str, Any]:
        return {"sizes": [{"mode": "fixed_qty", "value": qty}], "max_position": None}

    def codes(self, spec: dict[str, Any], qty: float, **kw: Any) -> list[str]:
        out = sizing_check.check_sizing(
            self.inputs(qty), spec, price=1.0, starting_balance=10_000.0, leverage=1.0, **kw
        )
        return [w["code"] for w in out]

    def test_a_size_below_the_minimum_after_the_market_cut_is_named(self) -> None:
        spec = {**self.SPEC, "min_quantity": "250000", "max_market_quantity": "197500"}
        got = sizing_check.check_sizing(
            self.inputs(1_250_000), spec, price=1.0, starting_balance=10_000.0, leverage=1.0
        )
        codes = [w["code"] for w in got]
        self.assertEqual(codes, ["instrument_max_qty"])
        self.assertIn("largest market order 197500", got[0]["message"])

    def test_without_the_figure_the_answer_is_what_it_was(self) -> None:
        spec = {**self.SPEC, "min_quantity": "750000"}
        got = sizing_check.check_sizing(
            self.inputs(1_250_000), spec, price=1.0, starting_balance=10_000.0, leverage=1.0
        )
        self.assertEqual([w["code"] for w in got], ["instrument_max_qty"])
        self.assertIn("The instrument max quantity 500000 is below", got[0]["message"])

    def test_a_market_maximum_above_the_instruments_changes_nothing(self) -> None:
        spec = {**self.SPEC, "min_quantity": "750000", "max_market_quantity": "2250000"}
        got = sizing_check.check_sizing(
            self.inputs(1_250_000), spec, price=1.0, starting_balance=10_000.0, leverage=1.0
        )
        self.assertIn("The instrument max quantity 500000 is below", got[0]["message"])

    def test_a_normal_size_has_no_warning_with_or_without_the_figure(self) -> None:
        self.assertEqual(self.codes(self.SPEC, 50_000), [])
        self.assertEqual(self.codes({**self.SPEC, "max_market_quantity": "197500"}, 50_000), [])


class TestPreRunSpecUsesTheRegistryFigure(ApiBase):
    """
    `_read_spec` (the pre-flight and deploy checks): the catalog's instrument has no market maximum, the registry does.
    """

    def spec(self, instrument: str) -> dict[str, Any] | None:
        from platform_api import main

        state = self.env.app.state.platform
        found, _price = asyncio.run(main._read_spec(state, instrument, None))
        return found

    def test_a_catalog_instrument_gets_the_figure_from_the_registry(self) -> None:
        from platform_api import catalog_ops
        from platform_worker import fixtures

        bybit = FakeBybit()
        bybit.listings["linear"] = [with_market("BTCUSDT", "150"), item("ETHUSDT")]
        self.make(bybit)
        catalog = catalog_ops.open_catalog(self.env.config.catalog_dir)
        catalog.write_instruments([fixtures.make_instrument()])
        self.sync()
        spec = self.spec(BTC)
        assert spec is not None
        self.assertEqual(spec["max_quantity"], "1500.000")  # the catalog's own instrument
        self.assertEqual(spec["max_market_quantity"], "150")  # the registry's figure joined it

    def test_a_registry_without_the_figure_leaves_the_spec_as_it_was(self) -> None:
        from platform_api import catalog_ops
        from platform_worker import fixtures

        self.make()
        catalog = catalog_ops.open_catalog(self.env.config.catalog_dir)
        catalog.write_instruments([fixtures.make_instrument()])
        self.sync()
        spec = self.spec(BTC)
        assert spec is not None
        self.assertNotIn("max_market_quantity", spec)

    def test_an_instrument_only_the_registry_knows(self) -> None:
        bybit = FakeBybit()
        bybit.listings["linear"] = [with_market("ETHUSDT", "2000")]
        self.make(bybit)
        self.sync()
        spec = self.spec(ETH)
        assert spec is not None
        self.assertEqual(spec["max_market_quantity"], "2000")


if __name__ == "__main__":
    unittest.main()
