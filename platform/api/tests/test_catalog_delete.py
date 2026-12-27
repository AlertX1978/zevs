"""
Patch D9: `DELETE /api/data/catalog/{bar_type}` deletes one bar series from a real temp catalog
written with real Nautilus bars; the other series and the instrument definitions stay.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import time
import unittest
from typing import Any
from unittest import mock

from nautilus_trader.model import NautilusDataType

from platform_api import catalog_ops, downloader
from platform_worker import fixtures

from .helpers import ORIGIN, FakeRedis, logged_in_env

BTC = fixtures.make_instrument("BTCUSDT")
ETH = fixtures.make_instrument("ETHUSDT")
BT_1M = "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"
BT_5M = "BTCUSDT-LINEAR.BYBIT-5-MINUTE-LAST-EXTERNAL"
BT_5S = "BTCUSDT-LINEAR.BYBIT-5-SECOND-LAST-INTERNAL"
BT_ETH = "ETHUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"
COUNTS = {BT_1M: 120, BT_5M: 40, BT_5S: 60, BT_ETH: 90}


class TestCatalogDelete(unittest.TestCase):
    def setUp(self) -> None:
        self.redis = FakeRedis()
        self.env = logged_in_env(redis=self.redis)
        self.addCleanup(self.env.close)
        self.c = self.env.client
        self.db = self.env.app.state.platform.db
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        cat.write_instruments([BTC, ETH])
        cat.write_bars(fixtures.make_bars(BTC, 120))
        cat.write_bars(fixtures.make_bars(BTC, 40, interval="5-MINUTE"))
        cat.write_bars(fixtures.make_bars(BTC, 60, interval="5-SECOND", source="INTERNAL"))
        cat.write_bars(fixtures.make_bars(ETH, 90))
        catalog_ops._COUNT_CACHE.clear()

    def delete(self, bar_type: str, body: dict | None = None, headers: dict | None = None) -> Any:
        return self.c.request(
            "DELETE",
            f"/api/data/catalog/{bar_type}",
            json=body,
            headers=self.env.mh if headers is None else headers,
        )

    def listing(self) -> dict[str, int]:
        data = self.c.get("/api/data/catalog").json()
        return {b["bar_type"]: b["rows"] for b in data["bar_types"]}

    def instruments(self) -> set[str]:
        return {i["instrument_id"] for i in self.c.get("/api/data/catalog").json()["instruments"]}

    def test_listing_baseline(self) -> None:
        self.assertEqual(self.listing(), COUNTS)

    def test_delete_removes_exactly_that_series(self) -> None:
        r = self.delete(BT_1M)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"deleted": BT_1M, "rows": 120})
        expected = {k: v for k, v in COUNTS.items() if k != BT_1M}
        self.assertEqual(self.listing(), expected)
        # the instrument definitions are kept
        self.assertEqual(self.instruments(), {"BTCUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"})
        # the other series are intact on disk, not only in the listing
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        for bt, count in expected.items():
            self.assertEqual(len(cat.query(NautilusDataType.Bar, identifiers=[bt])), count)
        # a second delete of the same series: it is gone
        self.assertEqual(self.delete(BT_1M).status_code, 404)

    def test_deleted_series_can_be_written_again(self) -> None:
        self.assertEqual(self.delete(BT_5M).status_code, 200)
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        with catalog_ops.write_lock(self.env.config.catalog_dir):
            added = catalog_ops.merge_bars(
                self.env.config.catalog_dir,
                cat,
                BT_5M,
                fixtures.make_bars(BTC, 10, interval="5-MINUTE"),
            )
        self.assertEqual(added, 10)
        self.assertEqual(self.listing()[BT_5M], 10)

    def test_count_cache_is_invalidated(self) -> None:
        self.listing()
        self.assertIn(BT_1M, catalog_ops._COUNT_CACHE)
        self.assertEqual(self.delete(BT_1M).status_code, 200)
        self.assertNotIn(BT_1M, catalog_ops._COUNT_CACHE)
        self.assertIn(BT_5M, catalog_ops._COUNT_CACHE)  # others keep their cached count

    def test_auth_and_csrf(self) -> None:
        anon = self.c.__class__(self.env.app, base_url="http://localhost")
        r = anon.request("DELETE", f"/api/data/catalog/{BT_1M}", headers=ORIGIN)
        self.assertEqual(r.status_code, 401)
        no_csrf = self.delete(BT_1M, headers=ORIGIN)
        self.assertIn(no_csrf.status_code, (401, 403))
        bad_origin = self.delete(
            BT_1M, headers={"Origin": "http://evil.example", "X-CSRF-Token": self.env.csrf}
        )
        self.assertEqual(bad_origin.status_code, 403)
        self.assertEqual(self.listing(), COUNTS)

    def test_unknown_and_invalid_bar_types(self) -> None:
        unknown = self.delete("SOLUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL")
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(unknown.json()["error"], "not_found")
        self.assertEqual(self.delete("not a bar type!").status_code, 422)
        self.assertEqual(self.delete("x" * 300).status_code, 422)
        self.assertEqual(self.listing(), COUNTS)

    def test_path_traversal_is_refused(self) -> None:
        for raw in (
            "..",
            "../catalog",
            "..%2F..%2Fdata",
            "%2e%2e%2f%2e%2e%2fetc%2fpasswd",
            "..%5C..%5Cwindows",
            "data%2Fbar%2FBTCUSDT",
            "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL%2F..",
            "%00",
        ):
            r = self.c.delete(f"/api/data/catalog/{raw}", headers=self.env.mh)
            self.assertIn(r.status_code, (404, 405, 422), raw)
        self.assertEqual(self.listing(), COUNTS)
        self.assertTrue((self.env.config.catalog_dir / "data").is_dir())

    def test_lock_busy_gives_409_and_deletes_nothing(self) -> None:
        holder = (self.env.config.catalog_dir / ".write.lock").open("a")
        fcntl.flock(holder, fcntl.LOCK_EX)
        self.addCleanup(holder.close)

        @contextlib.contextmanager
        def no_wait(*_a: Any, **_k: Any) -> Any:
            yield  # the listing's shared lock would otherwise wait 30 s behind the held lock

        started = time.monotonic()
        with (
            mock.patch("platform_api.main.CATALOG_DELETE_LOCK_SECS", 0.5),
            mock.patch.object(catalog_ops, "read_lock", no_wait),
        ):
            r = self.delete(BT_1M)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "catalog_busy")
        fcntl.flock(holder, fcntl.LOCK_UN)
        self.assertEqual(self.listing(), COUNTS)
        self.assertEqual(self.delete(BT_1M).status_code, 200)  # works once the lock is free

    def add_download(self, job_id: str, state: str, symbols: list[str]) -> None:
        self.db.execute(
            "INSERT INTO data_jobs (id, params_json, state, progress, message, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                job_id,
                json.dumps({"symbols": symbols, "product": "LINEAR", "interval": "1-MINUTE"}),
                state,
                0.0,
                state,
                time.time(),
            ),
        )

    def test_running_download_gives_409(self) -> None:
        self.add_download("job1", "queued", ["btcusdt", "SOLUSDT"])
        r = self.delete(BT_1M)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "download_running")
        self.db.execute("UPDATE data_jobs SET state='running' WHERE id='job1'")
        self.assertEqual(self.delete(BT_1M).status_code, 409)
        # other intervals and other symbols are not blocked by it
        self.assertEqual(self.delete(BT_5M).status_code, 200)
        self.assertEqual(self.delete(BT_ETH).status_code, 200)
        self.assertEqual(set(self.listing()), {BT_1M, BT_5S})

    def test_finished_download_does_not_block(self) -> None:
        self.add_download("job2", "completed", ["BTCUSDT"])
        self.add_download("job3", "failed", ["BTCUSDT"])
        self.assertEqual(self.delete(BT_1M).status_code, 200)

    def add_backtest(self, job_id: str, state: str, bar_type: str) -> None:
        self.db.execute(
            "INSERT INTO backtests (id, source, code_sha256, params_json, state, phase, progress,"
            " created_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                job_id,
                "compiled",
                "0" * 64,
                json.dumps({"bar_type": bar_type}),
                state,
                state,
                0.0,
                time.time(),
            ),
        )

    def test_running_backtest_gives_409(self) -> None:
        self.add_backtest("bt1", "running", BT_1M)
        self.add_backtest("bt2", "queued", BT_5M)
        self.add_backtest("bt3", "completed", BT_ETH)
        for bar_type in (BT_1M, BT_5M):
            r = self.delete(bar_type)
            self.assertEqual(r.status_code, 409, r.text)
            self.assertEqual(r.json()["error"], "backtest_running")
        # a finished run does not block, nor does a run on another series
        self.assertEqual(self.delete(BT_ETH).status_code, 200)
        self.assertEqual(self.delete(BT_5S, {"confirm_recorded": True}).status_code, 200)
        self.assertEqual(set(self.listing()), {BT_1M, BT_5M})

    def test_recorded_series_needs_confirmation(self) -> None:
        r = self.delete(BT_5S)
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "confirm_recorded_required")
        self.assertEqual(self.delete(BT_5S, {"confirm_recorded": False}).status_code, 422)
        self.assertEqual(self.listing(), COUNTS)
        ok = self.delete(BT_5S, {"confirm_recorded": True})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json(), {"deleted": BT_5S, "rows": 60})
        self.assertNotIn(BT_5S, self.listing())

    def test_series_the_recorder_is_writing_needs_confirmation(self) -> None:
        self.redis.values[self.env.config.recorder_status_key] = json.dumps(
            {"bar_types": {BT_1M: {"written": 5, "buffered": 0}}}
        )
        self.assertEqual(self.delete(BT_1M).status_code, 422)
        self.assertEqual(self.delete(BT_5M).status_code, 200)  # not recorded: no confirmation
        self.assertEqual(self.delete(BT_1M, {"confirm_recorded": True}).status_code, 200)

    def test_unknown_body_field_is_rejected(self) -> None:
        self.assertEqual(self.delete(BT_1M, {"force": True}).status_code, 422)
        self.assertEqual(self.listing(), COUNTS)

    def test_audit_entry(self) -> None:
        self.assertEqual(self.delete(BT_5M).status_code, 200)
        self.assertEqual(self.delete(BT_5S, {"confirm_recorded": True}).status_code, 200)
        entries = [a for a in self.db.list_audit() if a["action"] == "catalog_delete"]
        self.assertEqual(len(entries), 2)
        by_bt = {e["detail"]["bar_type"]: e["detail"] for e in entries}
        self.assertEqual(by_bt[BT_5M]["rows"], 40)
        self.assertFalse(by_bt[BT_5M]["recorded"])
        self.assertEqual(by_bt[BT_5S]["rows"], 60)
        self.assertTrue(by_bt[BT_5S]["recorded"])
        # refused deletes are not audited as deletions
        missing = "SOLUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"
        self.assertEqual(self.delete(missing).status_code, 404)
        self.assertEqual(
            len([a for a in self.db.list_audit() if a["action"] == "catalog_delete"]), 2
        )

    def test_pending_recovery_cannot_bring_deleted_bars_back(self) -> None:
        root = self.env.config.catalog_dir
        recovery = catalog_ops.open_catalog(root / ".recovery" / "merge-1-test")
        recovery.write_bars(fixtures.make_bars(BTC, 100))
        self.assertEqual(self.delete(BT_1M).status_code, 200)
        self.assertNotIn(BT_1M, self.listing())
        downloader.write_symbol(root, BTC, BT_1M, fixtures.make_bars(BTC, 1))
        self.assertEqual(self.listing()[BT_1M], 1)

    def test_confirm_recorded_must_be_a_real_boolean(self) -> None:
        for value in ("yes", 1, "1", "on", "true"):
            r = self.delete(BT_5S, {"confirm_recorded": value})
            self.assertEqual(r.status_code, 422, value)
        self.assertEqual(self.listing(), COUNTS)

    def test_similar_identifiers_do_not_cross_delete(self) -> None:
        ethbtc = fixtures.make_instrument("ETHBTCUSDT")
        bt_long = "ETHBTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        cat.write_instruments([ethbtc])
        cat.write_bars(fixtures.make_bars(ethbtc, 70))
        self.assertEqual(self.listing()[bt_long], 70)
        self.assertEqual(self.delete(BT_1M).json()["rows"], 120)
        disk = catalog_ops.open_catalog(self.env.config.catalog_dir)
        self.assertEqual(len(disk.query(NautilusDataType.Bar, identifiers=[bt_long])), 70)
        self.assertEqual(self.listing()[bt_long], 70)
        # and the other way round, with BTC written again
        disk.write_bars(fixtures.make_bars(BTC, 30))
        self.assertEqual(self.delete(bt_long).json()["rows"], 70)
        self.assertEqual(len(disk.query(NautilusDataType.Bar, identifiers=[BT_1M])), 30)
        self.assertEqual(self.listing()[BT_1M], 30)

    def test_job_created_while_waiting_for_the_lock_is_caught(self) -> None:
        calls = {"n": 0}
        real = self.env.app.state.platform.data_jobs.active_for

        def late(bar_type: str) -> list[str]:
            calls["n"] += 1
            return [] if calls["n"] == 1 else ["late-job"]

        self.assertEqual(real(BT_1M), [])
        with mock.patch.object(self.env.app.state.platform.data_jobs, "active_for", late):
            r = self.delete(BT_1M)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "download_running")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(self.listing(), COUNTS)


if __name__ == "__main__":
    unittest.main()
