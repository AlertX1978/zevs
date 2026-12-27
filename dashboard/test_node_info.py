"""
Host-side tests for the mode / trading-epoch handling of the dashboard: the node's active mode comes
from its published status, and a changed `trading_epoch` (paper restart or reset, mode switch) clears
the account/order/position state so no ghost positions of the previous account stay on screen.

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`.

"""

from __future__ import annotations

import asyncio
import json
import unittest
from typing import Any

from dashboard.config import load_config
from dashboard.consumer import StreamConsumer
from dashboard.state import DashboardState

NOW = 1768474900.0
PID = "BTCUSDT-LINEAR.BYBIT-GraphStrategy-000"


def account(account_id: str = "BYBIT-PAPER-001") -> dict[str, Any]:
    return {
        "kind": "account",
        "account_id": account_id,
        "account_type": "MARGIN",
        "base_currency": "USDT",
        "balances": [{"currency": "USDT", "total": "10000", "locked": "0", "free": "10000"}],
        "margins": [],
        "is_reported": False,
        "ts_event": 10**9,
    }


def position_open() -> dict[str, Any]:
    return {
        "kind": "position",
        "event": "PositionOpened",
        "position_id": PID,
        "instrument_id": "BTCUSDT-LINEAR.BYBIT",
        "side": "LONG",
        "signed_qty": "0.05",
        "quantity": "0.05",
        "avg_px_open": "70000",
        "event_id": "p-1",
        "ts_event": 2 * 10**9,
    }


def order_event() -> dict[str, Any]:
    return {
        "kind": "order",
        "event": "Initialized",
        "client_order_id": "O-1",
        "instrument_id": "BTCUSDT-LINEAR.BYBIT",
        "side": "BUY",
        "order_type": "MARKET",
        "quantity": "0.05",
        "event_id": "o-1",
        "ts_event": 10**9,
    }


class TestNodeInfo(unittest.TestCase):
    def filled_state(self) -> DashboardState:
        state = DashboardState(environment="demo")
        state.apply(account(), now=NOW)
        state.apply(order_event(), now=NOW)
        state.apply(position_open(), now=NOW)
        state.apply(
            {
                "kind": "quote",
                "instrument_id": "BTCUSDT-LINEAR.BYBIT",
                "bid": "1",
                "ask": "2",
                "ts_event": 1,
            },
            now=NOW,
        )
        state.flush(NOW)
        return state

    def test_mode_and_paper_flag_follow_the_node_status(self) -> None:
        state = DashboardState(environment="demo")
        self.assertFalse(state.status(NOW)["paper"])
        self.assertFalse(state.set_node_info("demo", True, "demo:e1:1"))
        status = state.status(NOW)
        self.assertEqual((status["environment"], status["paper"]), ("demo", True))
        state.set_node_info("testnet", False, "testnet")
        status = state.status(NOW)
        self.assertEqual((status["environment"], status["paper"]), ("testnet", False))
        self.assertTrue(state.flush(NOW)["status"]["environment"] == "testnet")

    def test_first_epoch_is_adopted_without_clearing_what_was_just_loaded(self) -> None:
        state = self.filled_state()
        self.assertFalse(state.set_node_info("testnet", False, "testnet"))
        self.assertEqual(len(state.accounts), 1)
        self.assertEqual(len(state.positions), 1)

    def test_epoch_change_clears_trading_state_but_keeps_market_data(self) -> None:
        state = self.filled_state()
        state.set_node_info("demo", True, "demo:e1:100")
        self.assertTrue(state.set_node_info("demo", True, "demo:e1:200"))  # paper restart
        self.assertEqual((state.accounts, state.positions, state.orders), ({}, {}, {}))
        self.assertEqual(len(state.events), 0)
        self.assertIn("BTCUSDT-LINEAR.BYBIT", state.instruments)
        self.assertTrue(state.consume_reset())
        self.assertFalse(state.consume_reset())
        snapshot = state.snapshot(NOW)
        self.assertEqual(
            (snapshot["accounts"], snapshot["positions"], snapshot["orders"]), ([], [], [])
        )
        # the same ids may legitimately come back after the reset (a new account re-using them)
        state.apply({**position_open(), "ts_event": 300 * 10**9}, now=NOW)  # after the run began
        self.assertIn(PID, state.positions)

    def test_same_epoch_changes_nothing(self) -> None:
        state = self.filled_state()
        state.set_node_info("testnet", False, "testnet")
        self.assertFalse(state.set_node_info("testnet", False, "testnet"))
        self.assertEqual(len(state.positions), 1)

    def test_switching_mode_resets(self) -> None:
        state = self.filled_state()
        state.set_node_info("demo", True, "demo:e1:100")
        self.assertTrue(state.set_node_info("testnet", False, "testnet"))
        self.assertEqual(state.accounts, {})

    def test_unknown_values_are_ignored(self) -> None:
        state = DashboardState(environment="demo")
        state.set_node_info(None, False, None)
        self.assertEqual(state.status(NOW)["environment"], "demo")


class FakeRedis:
    def __init__(self, value: Any) -> None:
        self.value = value

    async def get(self, key: str) -> Any:
        self.key = key
        return self.value


class TestConsumerStatusPoll(unittest.TestCase):
    def consumer(self) -> StreamConsumer:
        cfg = load_config({"TRADER_ID": "TRADER-001"})
        return StreamConsumer(cfg, DashboardState(environment="demo"))

    def poll(self, consumer: StreamConsumer, value: Any) -> FakeRedis:
        client = FakeRedis(value)
        asyncio.run(consumer._poll_node_status(client))
        return client

    def status(self, **over: Any) -> str:
        return json.dumps(
            {"environment": "demo", "paper": True, "trading_epoch": "demo:e1:1", **over}
        )

    def test_reads_the_supervisors_status_key(self) -> None:
        consumer = self.consumer()
        client = self.poll(consumer, self.status())
        self.assertEqual(client.key, "trader-TRADER-001:platform:node_status")
        self.assertTrue(consumer.state.status(NOW)["paper"])
        self.assertEqual(consumer.state.trading_epoch, "demo:e1:1")

    def test_bad_payloads_are_ignored(self) -> None:
        consumer = self.consumer()
        for bad in (
            None,
            "",
            "{not json",
            "[1, 2]",
            json.dumps({"environment": "bybit", "paper": "yes"}),
        ):
            self.poll(consumer, bad)
        self.assertEqual(consumer.state.status(NOW)["environment"], "demo")

    def test_an_epoch_change_makes_the_event_streams_be_followed_from_scratch(self) -> None:
        consumer = self.consumer()
        prefix = consumer.cfg.stream_key_prefix
        self.poll(consumer, self.status())
        consumer.last_ids = {
            f"{prefix}:events.account.BYBIT-PAPER-001": "5-0",
            f"{prefix}:events.position.GraphStrategy-000": "6-0",
            f"{prefix}:data.quotes.BYBIT.BTCUSDT-LINEAR": "7-0",
        }
        self.poll(consumer, self.status(trading_epoch="demo:e1:2"))
        self.assertEqual(list(consumer.last_ids), [f"{prefix}:data.quotes.BYBIT.BTCUSDT-LINEAR"])


if __name__ == "__main__":
    unittest.main()
