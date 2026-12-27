"""
Patch D62a: the Monitor backend of the mainnet node runs without a paper journal and stores nothing under
its trader id; the paper endpoints answer with an empty, truthful body.
"""

from __future__ import annotations

import asyncio
import unittest
from typing import Any

from dashboard.config import load_config
from dashboard.test_journal import HAVE_FASTAPI, FakeRedis, asgi_get

ENV = {"TRADER_ID": "MAINNET-001", "BYBIT_ENVIRONMENT": "mainnet"}


class TestConfig(unittest.TestCase):
    def test_the_journal_is_on_by_default_and_off_when_asked(self) -> None:
        self.assertTrue(load_config({}).paper_journal)
        self.assertFalse(load_config({"DASHBOARD_PAPER_JOURNAL": "false"}).paper_journal)

    def test_the_mainnet_instance_reads_its_own_keys_and_streams(self) -> None:
        cfg = load_config({**ENV, "DASHBOARD_PAPER_JOURNAL": "false"})
        self.assertEqual(cfg.node_status_key, "trader-MAINNET-001:platform:node_status")
        self.assertEqual(cfg.stream_key_prefix, "trader-MAINNET-001:stream")
        self.assertEqual(load_config({}).node_status_key, "trader-TRADER-001:platform:node_status")


@unittest.skipUnless(HAVE_FASTAPI, "needs the dashboard's dependencies")
class TestEndpoints(unittest.TestCase):
    def app(self, journal: bool = False) -> tuple[Any, FakeRedis]:
        from dashboard.app import create_app

        redis = FakeRedis()
        cfg = load_config({**ENV, "DASHBOARD_PAPER_JOURNAL": "true" if journal else "false"})
        return create_app(cfg, start_consumer=False, journal_client=redis), redis

    def get(self, app: Any, path: str) -> tuple[int, Any]:
        route, _, query = path.partition("?")
        return asyncio.run(asgi_get(app, route, query))

    def test_there_is_no_journal_object_and_nothing_is_written(self) -> None:
        app, redis = self.app()
        self.assertIsNone(app.state.dashboard.journal)
        for path in (
            "/api/paper-sessions",
            "/api/paper-sessions?ledger=runs",
            "/api/paper-sessions?earlier=positions",
            "/api/paper-sessions?earlier=fills",
            "/api/paper-sessions?earlier=totals",
        ):
            status, _ = self.get(app, path)
            self.assertEqual(status, 200, path)
        status, _ = self.get(app, "/api/paper-sessions/1790000000-abc")
        self.assertEqual(status, 404)
        self.assertEqual((redis.kv, redis.lists, redis.zsets), ({}, {}, {}))

    def test_the_answers_are_empty_and_say_it_is_not_paper(self) -> None:
        app, _ = self.app()
        _, listing = self.get(app, "/api/paper-sessions")
        self.assertEqual(listing["sessions"], [])
        _, ledger = self.get(app, "/api/paper-sessions?ledger=runs")
        self.assertEqual((ledger["runs"], ledger["stored"], ledger["paper"]), ([], 0, False))
        _, earlier = self.get(app, "/api/paper-sessions?earlier=positions")
        self.assertEqual(
            (earlier["sessions"], earlier["paper"], earlier["totals"]), ([], False, None)
        )

    def test_the_default_instance_keeps_its_journal(self) -> None:
        app, _ = self.app(journal=True)
        self.assertIsNotNone(app.state.dashboard.journal)


if __name__ == "__main__":
    unittest.main()
