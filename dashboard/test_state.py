"""
Host-side tests for `state.py` (reducer) and `snapshot.py` (cache replay).

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`
(standard library only).

"""

from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from typing import Any

from dashboard import parser, snapshot
from dashboard.state import DashboardState

FIXTURES = Path(__file__).parent / "fixtures"
NOW = 1768474900.0


def load_events(name: str) -> list[dict[str, Any]]:
    entries = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    events = [parser.parse_entry(e["fields"]) for e in entries]
    assert all(e is not None for e in events), name
    return events


def quote(bid: str, ask: str, ts: float, instrument: str = "BTCUSDT-LINEAR.BYBIT") -> dict:
    return {
        "kind": "quote",
        "instrument_id": instrument,
        "bid": bid,
        "ask": ask,
        "bid_size": "1",
        "ask_size": "2",
        "ts_event": int(ts * 1e9),
    }


class TestMarketData(unittest.TestCase):
    def test_live_samples_populate_both_instruments(self) -> None:
        state = DashboardState()
        for event in load_events("live_samples.json"):
            state.apply(event, now=NOW)
        snap = state.snapshot(NOW)
        self.assertEqual(
            sorted(snap["instruments"]),
            ["BTCUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"],
        )
        btc = snap["instruments"]["BTCUSDT-LINEAR.BYBIT"]
        self.assertIsNotNone(btc["quote"])
        self.assertIsNotNone(btc["trade"])
        self.assertIsNotNone(btc["mark"])
        self.assertIsNotNone(btc["index"])
        self.assertEqual(btc["funding"]["interval_min"], 480)
        self.assertEqual(btc["spread"], "0.10")
        self.assertGreater(btc["spread_bps"], 0)
        self.assertTrue(btc["history"])
        json.dumps(snap, allow_nan=False)  # the whole snapshot must be JSON serializable

    def test_heartbeat_updates_node_liveness_only(self) -> None:
        state = DashboardState()
        self.assertIsNone(state.node_age(NOW))
        self.assertTrue(state.status(NOW)["node_stale"])
        state.apply({"kind": "heartbeat", "ts_event": 1}, now=NOW)
        self.assertEqual(state.node_age(NOW + 3), 3.0)
        status = state.status(NOW + 3)
        self.assertFalse(status["node_stale"])
        self.assertEqual(status["heartbeat_age_s"], 3.0)
        self.assertTrue(state.status(NOW + 11)["node_stale"])
        self.assertEqual(state.instruments, {})

    def test_seeded_events_use_the_entry_time_for_node_liveness(self) -> None:
        state = DashboardState()
        state.apply(
            {"kind": "heartbeat", "ts_event": 1},
            now=NOW,
            seeded=True,
            entry_ms=int((NOW - 30) * 1000),
        )
        self.assertAlmostEqual(state.node_age(NOW), 30.0)
        self.assertTrue(state.status(NOW)["node_stale"])

    def test_history_buckets_by_second_and_ignores_older(self) -> None:
        state = DashboardState()
        state.apply(quote("100", "102", 1000.1), now=NOW)  # mid 101
        state.apply(quote("110", "112", 1000.9), now=NOW)  # same bucket: replaced (mid 111)
        state.apply(quote("120", "122", 1001.2), now=NOW)  # new bucket (mid 121)
        state.apply(quote("90", "92", 999.5), now=NOW)  # older bucket: ignored
        history = state.snapshot(NOW)["instruments"]["BTCUSDT-LINEAR.BYBIT"]["history"]
        self.assertEqual(history, [[1000, 111.0], [1001, 121.0]])

    def test_history_is_bounded(self) -> None:
        state = DashboardState(history_seconds=60)
        for i in range(200):
            state.apply(quote("100", "102", 1000 + i), now=NOW)
        history = state.snapshot(NOW)["instruments"]["BTCUSDT-LINEAR.BYBIT"]["history"]
        self.assertEqual(len(history), 60)
        self.assertEqual(history[-1][0], 1199)

    def test_instrument_count_is_capped(self) -> None:
        state = DashboardState(max_instruments=2)
        for name in ("A", "B", "C"):
            state.apply(quote("1", "2", 1000, instrument=f"{name}.BYBIT"), now=NOW)
        self.assertEqual(sorted(state.instruments), ["A.BYBIT", "B.BYBIT"])

    def test_flush_batches_only_changes_and_history_points(self) -> None:
        state = DashboardState()
        state.apply(quote("100", "102", 1000.1), now=NOW)
        first = state.flush(NOW)
        self.assertEqual(first["seq"], 1)
        self.assertEqual(first["instruments"]["BTCUSDT-LINEAR.BYBIT"]["points"], [[1000, 101.0]])
        self.assertIsNone(state.flush(NOW))  # nothing changed
        self.assertIsNotNone(state.flush(NOW, force=True))  # keepalive

        state.apply(quote("100", "104", 1000.5), now=NOW)  # same bucket
        state.apply(quote("100", "106", 1001.5), now=NOW)  # next bucket
        second = state.flush(NOW)
        self.assertEqual(
            second["instruments"]["BTCUSDT-LINEAR.BYBIT"]["points"],
            [[1000, 102.0], [1001, 103.0]],
        )
        self.assertEqual(second["accounts"], [])
        self.assertEqual(second["events"], [])

    def test_funding_next_time_in_seconds(self) -> None:
        state = DashboardState()
        for event in load_events("live_samples.json"):
            state.apply(event, now=NOW)
        funding = state.snapshot(NOW)["instruments"]["BTCUSDT-LINEAR.BYBIT"]["funding"]
        self.assertGreater(funding["next_funding_ts"], 1_700_000_000)
        self.assertEqual(funding["next_funding_ts"] % 3600, 0)


class TestAccountsAndMode(unittest.TestCase):
    def test_account_switches_mode_and_is_reported_in_snapshot(self) -> None:
        state = DashboardState(environment="testnet")
        self.assertEqual(state.snapshot(NOW)["status"]["mode"], "DATA-ONLY")
        self.assertEqual(state.snapshot(NOW)["status"]["environment"], "testnet")
        state.apply(load_events("synthetic_account.json")[0], now=NOW)
        snap = state.snapshot(NOW)
        self.assertEqual(snap["status"]["mode"], "DATA+ACCOUNT")
        self.assertEqual(snap["accounts"][0]["balances"][0]["free"], "9850.00000000")
        self.assertEqual(snap["accounts"][0]["source"], "stream")
        update = state.flush(NOW)
        self.assertEqual(update["accounts"][0]["account_id"], "BYBIT-001")

    def test_older_cache_account_does_not_replace_stream_account(self) -> None:
        state = DashboardState()
        stream = load_events("synthetic_account.json")[0]
        state.apply(stream, now=NOW)
        cached = {**stream, "balances": [], "ts_event": stream["ts_event"] - 5}
        state.apply(cached, now=NOW, source="cache")
        self.assertEqual(len(state.accounts["BYBIT-001"]["balances"]), 2)


class TestOrders(unittest.TestCase):
    def test_order_lifecycle_to_filled_with_average_price(self) -> None:
        state = DashboardState()
        events = load_events("synthetic_orders.json")
        statuses = []
        for event in events[:5]:
            state.apply(event, now=NOW)
            statuses.append(state.orders["O-20261103-0001"]["status"])
        self.assertEqual(
            statuses,
            ["INITIALIZED", "SUBMITTED", "ACCEPTED", "PARTIALLY_FILLED", "FILLED"],
        )
        order = state.orders["O-20261103-0001"]
        self.assertEqual(order["filled_qty"], "0.010")
        # (0.004 * 77000 + 0.006 * 76999) / 0.010
        self.assertEqual(order["avg_px"], "76999.40")
        self.assertEqual(order["venue_order_id"], "1234567890")

    def test_cancel_records_reason_and_closes(self) -> None:
        state = DashboardState()
        for event in load_events("synthetic_orders.json")[5:]:
            state.apply(event, now=NOW)
        order = state.orders["O-20261103-0002"]
        self.assertEqual((order["status"], order["reason"]), ("CANCELED", "USER_CANCEL"))

    def test_open_orders_sort_before_closed(self) -> None:
        state = DashboardState()
        for event in load_events("synthetic_orders.json")[:7]:  # order 2 left ACCEPTED
            state.apply(event, now=NOW)
        ordered = state.snapshot(NOW)["orders"]
        self.assertEqual(ordered[0]["client_order_id"], "O-20261103-0002")
        self.assertEqual(ordered[0]["status"], "ACCEPTED")
        self.assertEqual(ordered[1]["status"], "FILLED")

    def test_duplicate_event_ids_are_ignored(self) -> None:
        state = DashboardState()
        events = load_events("synthetic_orders.json")[:5]
        for event in [*events, *events]:
            state.apply(event, now=NOW)
        self.assertEqual(state.orders["O-20261103-0001"]["filled_qty"], "0.010")
        self.assertEqual(len([e for e in state.events if e["kind"] == "fill"]), 2)

    def test_status_never_regresses(self) -> None:
        state = DashboardState()
        accepted = load_events("synthetic_orders.json")[2]
        state.apply(accepted, now=NOW)
        late_submitted = {**load_events("synthetic_orders.json")[1], "event_id": "other-id"}
        state.apply(late_submitted, now=NOW)
        self.assertEqual(state.orders["O-20261103-0001"]["status"], "ACCEPTED")

    def test_pending_cancel_rejected_reverts(self) -> None:
        state = DashboardState()
        events = load_events("synthetic_orders.json")
        for event in events[:3]:
            state.apply(event, now=NOW)
        state.apply({**events[2], "event": "PendingCancel", "event_id": "p1"}, now=NOW)
        self.assertEqual(state.orders["O-20261103-0001"]["status"], "PENDING_CANCEL")
        state.apply({**events[2], "event": "CancelRejected", "event_id": "p2"}, now=NOW)
        self.assertEqual(state.orders["O-20261103-0001"]["status"], "ACCEPTED")

    def test_closed_orders_are_evicted(self) -> None:
        state = DashboardState(max_closed_orders=2)
        base = load_events("synthetic_orders.json")[5]  # an Initialized event
        for i in range(5):
            cid = f"C-{i}"
            state.apply({**base, "client_order_id": cid, "event_id": f"i{i}"}, now=NOW)
            state.apply(
                {**base, "event": "Canceled", "client_order_id": cid, "event_id": f"c{i}"},
                now=NOW,
            )
        self.assertEqual(sorted(state.orders), ["C-3", "C-4"])
        update = state.flush(NOW)
        self.assertEqual(update["removed"]["orders"], ["C-0", "C-1", "C-2"])
        self.assertEqual([o["client_order_id"] for o in update["orders"]], ["C-3", "C-4"])

    def test_event_log_and_cache_source_does_not_log(self) -> None:
        state = DashboardState()
        events = load_events("synthetic_orders.json")
        state.apply(events[0], now=NOW, source="cache")
        self.assertEqual(len(state.events), 0)
        self.assertIsNone(state.last_msg_ts)  # cache replay is not node activity
        state.apply(events[2], now=NOW)
        self.assertEqual([e["event"] for e in state.events], ["Accepted"])
        snap = state.snapshot(NOW)
        self.assertEqual(snap["events"][0]["order_id"], "O-20261103-0001")

    def test_fill_without_initialized_creates_stub(self) -> None:
        state = DashboardState()
        state.apply(load_events("synthetic_orders.json")[3], now=NOW)
        order = state.orders["O-20261103-0001"]
        self.assertEqual(order["filled_qty"], "0.004")
        self.assertEqual(
            order["status"], "PARTIALLY_FILLED"
        )  # total quantity unknown without Initialized


class TestOrderBounds(unittest.TestCase):
    def test_fill_before_initialized_ends_filled_and_is_evictable(self) -> None:
        state = DashboardState()
        events = load_events("synthetic_orders.json")
        state.apply(events[3], now=NOW)  # Filled 0.004 (no quantity known yet)
        state.apply(events[4], now=NOW)  # Filled 0.006
        self.assertEqual(state.orders["O-20261103-0001"]["status"], "PARTIALLY_FILLED")
        state.apply(events[0], now=NOW)  # Initialized, quantity 0.010
        order = state.orders["O-20261103-0001"]
        self.assertEqual(order["quantity"], "0.010")
        self.assertEqual(order["status"], "FILLED")
        self.assertIn("O-20261103-0001", state._closed_order_ids)

    def test_order_map_is_hard_capped(self) -> None:
        state = DashboardState(max_orders=500)
        base = load_events("synthetic_orders.json")[0]
        for i in range(600):
            state.apply(
                {
                    **base,
                    "client_order_id": f"O-{i:04d}",
                    "event_id": f"e{i}",
                    "ts_event": (i + 1) * 10**9,
                },
                now=NOW,
            )
        self.assertEqual(len(state.orders), 500)
        removed = state.flush(NOW)["removed"]["orders"]
        self.assertEqual(removed, [f"O-{i:04d}" for i in range(100)])
        self.assertNotIn("O-0000", state.orders)
        self.assertIn("O-0599", state.orders)

    def test_cap_prefers_closed_orders(self) -> None:
        state = DashboardState(max_orders=2)
        base = load_events("synthetic_orders.json")[0]
        for i, name in enumerate(("Initialized", "Canceled", "Initialized")):
            cid = f"O-{i}"
            state.apply(
                {**base, "client_order_id": cid, "event_id": f"a{i}", "ts_event": (i + 1) * 10**9},
                now=NOW,
            )
            if name == "Canceled":
                state.apply(
                    {
                        **base,
                        "event": "Canceled",
                        "client_order_id": cid,
                        "event_id": f"b{i}",
                        "ts_event": (i + 1) * 10**9,
                    },
                    now=NOW,
                )
        self.assertEqual(sorted(state.orders), ["O-0", "O-2"])  # O-1 was the closed one


class TestPositions(unittest.TestCase):
    def setUp(self) -> None:
        self.events = load_events("synthetic_positions.json")
        self.pid = "BTCUSDT-LINEAR.BYBIT-S-001"

    def test_open_change_close(self) -> None:
        state = DashboardState()
        state.apply(self.events[0], now=NOW)
        self.assertEqual(state.positions[self.pid]["side"], "LONG")
        state.apply(self.events[1], now=NOW)
        self.assertEqual(state.positions[self.pid]["quantity"], "0.010")
        self.assertEqual(state.positions[self.pid]["avg_px_open"], "76999.4")
        state.apply(self.events[2], now=NOW)
        self.assertNotIn(self.pid, state.positions)
        update = state.flush(NOW)
        self.assertEqual(update["removed"]["positions"], [self.pid])
        self.assertEqual(update["positions"], [])
        self.assertEqual(
            [e["event"] for e in state.events],
            ["PositionOpened", "PositionChanged", "PositionClosed"],
        )
        self.assertIn("realized 0.84994000", state.events[-1]["detail"])

    def test_position_adjusted_never_creates_a_position(self) -> None:
        state = DashboardState()
        adjusted = {
            "kind": "position",
            "event": "PositionAdjusted",
            "position_id": self.pid,
            "instrument_id": "BTCUSDT-LINEAR.BYBIT",
            "side": None,
            "quantity": None,
            "event_id": "adj-1",
            "ts_event": 5 * 10**9,
        }
        state.apply(adjusted, now=NOW)
        self.assertEqual(state.positions, {})
        self.assertEqual([e["event"] for e in state.events], ["PositionAdjusted"])
        state.apply(self.events[1], now=NOW)
        state.apply({**adjusted, "event_id": "adj-2", "ts_event": 9 * 10**9}, now=NOW)
        position = state.positions[self.pid]
        self.assertEqual((position["side"], position["quantity"]), ("LONG", "0.010"))
        self.assertEqual(position["updated"], 9.0)

    def test_unrealized_pnl_follows_mark_for_linear_contracts(self) -> None:
        state = DashboardState()
        state.apply(self.events[1], now=NOW)  # long 0.010 @ 76999.4
        before = state.snapshot(NOW)["positions"][0]["unrealized_pnl"]
        self.assertEqual(before["source"], "event")  # no market data yet
        state.apply(
            {"kind": "mark", "instrument_id": "BTCUSDT-LINEAR.BYBIT", "value": "77099.4"}, now=NOW
        )
        pnl = state.snapshot(NOW)["positions"][0]["unrealized_pnl"]
        self.assertEqual(pnl, {"amount": "1.0000", "currency": "USDT", "source": "mark"})
        state.flush(NOW)
        state.apply(
            {"kind": "mark", "instrument_id": "BTCUSDT-LINEAR.BYBIT", "value": "76899.4"}, now=NOW
        )
        update = state.flush(NOW)
        self.assertEqual(update["positions"][0]["unrealized_pnl"]["amount"], "-1.0000")

    def test_short_position_pnl_sign(self) -> None:
        state = DashboardState()
        short = {**self.events[1], "side": "SHORT", "signed_qty": "-0.010"}
        state.apply(short, now=NOW)
        state.apply(quote("76899.3", "76899.5", NOW), now=NOW)  # mid 76899.4
        pnl = state.snapshot(NOW)["positions"][0]["unrealized_pnl"]
        self.assertEqual(pnl["amount"], "1.0000")
        self.assertEqual(pnl["source"], "mid")

    def test_non_linear_instrument_uses_reported_pnl(self) -> None:
        state = DashboardState()
        spot = {**self.events[1], "instrument_id": "BTCUSDT-SPOT.BYBIT"}
        state.apply(spot, now=NOW)
        state.apply(
            {"kind": "mark", "instrument_id": "BTCUSDT-SPOT.BYBIT", "value": "80000"},
            now=NOW,
        )
        pnl = state.snapshot(NOW)["positions"][0]["unrealized_pnl"]
        self.assertEqual(pnl["source"], "event")


class TestCacheReplay(unittest.TestCase):
    @staticmethod
    def fill(side: str, qty: str, px: str) -> dict[str, Any]:
        return {
            "kind": "order",
            "event": "Filled",
            "side": side,
            "last_qty": qty,
            "last_px": px,
            "instrument_id": "BTCUSDT-LINEAR.BYBIT",
            "strategy_id": "S-001",
            "account_id": "BYBIT-001",
            "currency": "USDT",
            "ts_event": 1,
        }

    def test_adds_average_in_price(self) -> None:
        pos = snapshot.replay_position(
            "P-1",
            [self.fill("BUY", "1", "100"), self.fill("BUY", "3", "200")],
        )
        self.assertEqual((pos["side"], pos["quantity"], pos["avg_px_open"]), ("LONG", "4", "175"))
        self.assertEqual(pos["currency"], "USDT")

    def test_reduce_keeps_average_and_cross_resets_it(self) -> None:
        reduced = snapshot.replay_position(
            "P-1",
            [self.fill("BUY", "4", "100"), self.fill("SELL", "1", "130")],
        )
        self.assertEqual((reduced["quantity"], reduced["avg_px_open"]), ("3", "100"))
        crossed = snapshot.replay_position(
            "P-1",
            [self.fill("BUY", "1", "100"), self.fill("SELL", "3", "150")],
        )
        self.assertEqual(
            (crossed["side"], crossed["quantity"], crossed["avg_px_open"]), ("SHORT", "2", "150")
        )

    def test_flat_or_empty_is_none(self) -> None:
        self.assertIsNone(snapshot.replay_position("P", []))
        self.assertIsNone(
            snapshot.replay_position(
                "P", [self.fill("BUY", "1", "1"), self.fill("SELL", "1", "2")]
            ),
        )

    def test_decode_json(self) -> None:
        self.assertEqual(snapshot.decode_json(b'{"a": 1}'), {"a": 1})
        self.assertIsNone(snapshot.decode_json(b"\x82\xa1a\x01"))  # MessagePack bytes
        self.assertIsNone(snapshot.decode_json(None))


class FakeRedis:
    """
    Minimal async stand-in for the redis-py calls used by `load_cache_snapshot`.
    """

    def __init__(self, lists: dict[str, list[bytes]], sets: dict[str, set[bytes]]) -> None:
        self.lists = lists
        self.sets = sets

    async def scan_iter(self, match: str, count: int = 0):  # noqa: ARG002
        prefix = match.rstrip("*")
        for key in sorted(self.lists):
            if key.startswith(prefix):
                yield key.encode()

    async def lrange(self, key: str, start: int, stop: int) -> list[bytes]:
        items = self.lists.get(key, [])
        stop = len(items) - 1 if stop == -1 else stop
        start = len(items) + start if start < 0 else start
        return items[start : stop + 1]

    async def smembers(self, key: str) -> set[bytes]:
        return self.sets.get(key, set())


class TestCacheLoader(unittest.TestCase):
    def test_loads_accounts_orders_and_positions(self) -> None:
        account = json.loads(
            json.loads((FIXTURES / "synthetic_account.json").read_text())[0]["fields"]["payload"],
        )
        stale_account = {**account, "balances": []}
        order_events = [
            e["fields"]["payload"]
            for e in json.loads((FIXTURES / "synthetic_orders.json").read_text())[:3]
        ]
        fills = [
            json.dumps(
                {
                    "client_order_id": "O-1",
                    "order_side": "BUY",
                    "last_qty": "2",
                    "last_px": "100.5",
                    "instrument_id": "BTCUSDT-LINEAR.BYBIT",
                    "currency": "USDT",
                    "ts_event": "2026-01-15T10:58:57.373772Z",
                },
            ).encode(),
        ]
        t = "trader-TRADER-001"
        redis = FakeRedis(
            lists={
                f"{t}:accounts:BYBIT-001": [
                    json.dumps(stale_account).encode(),
                    json.dumps(account).encode(),
                ],
                f"{t}:accounts:BROKEN": [b"\x82\xa1a\x01"],
                f"{t}:orders:O-20261103-0001": [p.encode() for p in order_events],
                f"{t}:positions:P-1": fills,
            },
            sets={
                f"{t}:index:orders_open": {b"O-20261103-0001"},
                f"{t}:index:positions_open": {b"P-1"},
            },
        )
        state = DashboardState()
        counts = asyncio.run(
            snapshot.load_cache_snapshot(
                redis,
                t,
                lambda event: state.apply(event, now=NOW, source="cache"),
            ),
        )
        self.assertEqual((counts["accounts"], counts["orders"], counts["positions"]), (1, 1, 1))
        self.assertEqual(counts["skipped"], 1)
        self.assertEqual(state.accounts["BYBIT-001"]["source"], "cache")
        self.assertEqual(len(state.accounts["BYBIT-001"]["balances"]), 2)
        self.assertEqual(state.orders["O-20261103-0001"]["status"], "ACCEPTED")
        self.assertEqual(state.positions["P-1"]["avg_px_open"], "100.5")
        self.assertEqual(len(state.events), 0)  # cache replay never writes the event log

    def test_empty_cache_is_fine(self) -> None:
        state = DashboardState()
        counts = asyncio.run(
            snapshot.load_cache_snapshot(
                FakeRedis({}, {}),
                "trader-X",
                lambda event: state.apply(event, now=NOW, source="cache"),
            ),
        )
        self.assertEqual(counts, {"accounts": 0, "orders": 0, "positions": 0, "skipped": 0})
        self.assertEqual(state.snapshot(NOW)["status"]["mode"], "DATA-ONLY")


if __name__ == "__main__":
    unittest.main()
