"""
Host-side tests for `parser.py`.

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`
(standard library only; the `live_samples.json` fixture holds invented entries in the format of the node's
Redis streams, the `synthetic_*.json` fixtures follow the serde format in `crates/model`).

"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from dashboard import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def first(name: str, type_name: str | None = None, index: int = 0) -> dict:
    entries = [e for e in load(name) if type_name is None or e["fields"]["type"] == type_name]
    return entries[index]["fields"]


class TestTimestamps(unittest.TestCase):
    def test_integer_and_digit_string(self) -> None:
        self.assertEqual(parser.parse_ts_ns(1768474790819000000), 1768474790819000000)
        self.assertEqual(parser.parse_ts_ns("1768474790819000000"), 1768474790819000000)

    def test_iso_with_nanoseconds_and_offsets(self) -> None:
        self.assertEqual(
            parser.parse_ts_ns("2026-01-15T10:58:57.373772955Z"),
            1768474737_373772955,
        )
        # 8 fractional digits and +00:00, as written by the node heartbeat
        self.assertEqual(
            parser.parse_ts_ns("2026-01-15T11:05:53.41208377+00:00"),
            1768475153_412083770,
        )
        self.assertEqual(parser.parse_ts_ns("2026-01-15T12:58:57+02:00"), 1768474737_000000000)
        self.assertEqual(parser.parse_ts_ns("2026-01-15T10:58:57"), 1768474737_000000000)

    def test_invalid(self) -> None:
        for bad in (None, True, "", "yesterday", {}, []):
            with self.subTest(bad=bad):
                self.assertIsNone(parser.parse_ts_ns(bad))


class TestMoney(unittest.TestCase):
    def test_money_string(self) -> None:
        self.assertEqual(
            parser.parse_money("1525000.00 USD"),
            {"amount": "1525000.00", "currency": "USD"},
        )
        self.assertEqual(parser.parse_money("-0.5 BTC"), {"amount": "-0.5", "currency": "BTC"})

    def test_invalid(self) -> None:
        for bad in (None, "", "abc", "12", 12, {"amount": "x"}):
            with self.subTest(bad=bad):
                self.assertIsNone(parser.parse_money(bad))


class TestLiveSamples(unittest.TestCase):
    def test_every_fixture_entry_parses(self) -> None:
        kinds = []
        for entry in load("live_samples.json"):
            event = parser.parse_entry(entry["fields"])
            self.assertIsNotNone(event, entry["fields"]["topic"])
            kinds.append(event["kind"])
        self.assertEqual(
            set(kinds),
            {"quote", "trade", "mark", "index", "funding", "heartbeat"},
        )

    def test_quote(self) -> None:
        event = parser.parse_entry(first("live_samples.json", "QuoteTick"))
        self.assertEqual(event["kind"], "quote")
        self.assertEqual(event["instrument_id"], "BTCUSDT-LINEAR.BYBIT")
        self.assertEqual(event["bid"], "50042.37")
        self.assertEqual(event["ask"], "50042.47")
        self.assertIsInstance(event["ts_event"], int)
        self.assertIsNotNone(event["bid_size"])

    def test_trade(self) -> None:
        event = parser.parse_entry(first("live_samples.json", "TradeTick"))
        self.assertEqual(event["kind"], "trade")
        self.assertIn(event["side"], {"BUY", "SELL"})
        self.assertTrue(event["price"])
        self.assertTrue(event["trade_id"])

    def test_mark_and_index(self) -> None:
        mark = parser.parse_entry(first("live_samples.json", "MarkPriceUpdate"))
        index = parser.parse_entry(first("live_samples.json", "IndexPriceUpdate"))
        self.assertEqual((mark["kind"], index["kind"]), ("mark", "index"))
        self.assertEqual(mark["instrument_id"], "BTCUSDT-LINEAR.BYBIT")
        self.assertTrue(mark["value"])

    def test_funding(self) -> None:
        event = parser.parse_entry(first("live_samples.json", "FundingRateUpdate"))
        self.assertEqual(event["kind"], "funding")
        self.assertEqual(event["interval_min"], 480)
        self.assertGreater(event["next_funding_ns"], event["ts_event"])

    def test_heartbeat_has_empty_type_and_iso_payload(self) -> None:
        fields = first("live_samples.json", "")
        self.assertEqual(fields["topic"], "health:heartbeat")
        event = parser.parse_entry(fields)
        self.assertEqual(event["kind"], "heartbeat")
        self.assertGreater(event["ts_event"], 1_700_000_000_000_000_000)


class TestRejections(unittest.TestCase):
    base = {"topic": "data.quotes.BYBIT.X", "type": "QuoteTick", "encoding": "Json"}

    def test_unwanted_topic(self) -> None:
        self.assertIsNone(
            parser.parse_entry({**self.base, "topic": "data.instrument.BYBIT.X", "payload": "{}"}),
        )

    def test_non_json_encoding_and_bad_json(self) -> None:
        payload = json.dumps({"type": "QuoteTick", "instrument_id": "X.BYBIT"})
        self.assertIsNone(
            parser.parse_entry({**self.base, "payload": payload, "encoding": "MsgPack"}),
        )
        self.assertIsNone(parser.parse_entry({**self.base, "payload": "{not json"}))
        self.assertIsNone(parser.parse_entry({**self.base, "payload": "[1, 2]"}))
        self.assertIsNone(parser.parse_entry({**self.base}))

    def test_incomplete_or_unknown_payloads(self) -> None:
        self.assertIsNone(
            parser.parse_entry({**self.base, "payload": '{"instrument_id":"X.BYBIT"}'}),
        )
        self.assertIsNone(
            parser.parse_entry(
                {**self.base, "type": "Mystery", "payload": '{"instrument_id":"X"}'}
            ),
        )

    def test_heartbeat_with_garbage(self) -> None:
        self.assertIsNone(parser.parse_entry({"topic": "health:heartbeat", "payload": "nope"}))


class TestTopicSelection(unittest.TestCase):
    def test_wanted_topics(self) -> None:
        for topic in (
            "events.order.S-001",
            "events.position.S-001",
            "events.account.BYBIT-001",
            "data.quotes.BYBIT.BTCUSDT-LINEAR",
            "health:heartbeat",
        ):
            with self.subTest(topic=topic):
                self.assertTrue(parser.topic_wanted(topic))

    def test_execution_engine_fan_out_topics_are_ignored(self) -> None:
        for topic in (
            "events.order_filled.BTCUSDT-LINEAR.BYBIT",
            "events.order_fill_declined.BTCUSDT-LINEAR.BYBIT",
            "events.order_submitted.BTCUSDT-LINEAR.BYBIT",
            "events.system.X",
            "data.instrument.BYBIT.X",
        ):
            with self.subTest(topic=topic):
                self.assertFalse(parser.topic_wanted(topic))

    def test_declined_fill_is_never_parsed(self) -> None:
        fill = load("synthetic_orders.json")[3]["fields"]
        self.assertIsNotNone(parser.parse_entry(fill))
        declined = {**fill, "topic": "events.order_fill_declined.BTCUSDT-LINEAR.BYBIT"}
        self.assertIsNone(parser.parse_entry(declined))


class TestSyntheticAccountOrderPosition(unittest.TestCase):
    def test_account_state(self) -> None:
        event = parser.parse_entry(load("synthetic_account.json")[0]["fields"])
        self.assertEqual(event["kind"], "account")
        self.assertEqual(event["account_id"], "BYBIT-001")
        self.assertEqual(event["account_type"], "MARGIN")
        self.assertEqual(
            event["balances"][0],
            {
                "currency": "USDT",
                "total": "10000.00000000",
                "locked": "150.00000000",
                "free": "9850.00000000",
            },
        )
        self.assertEqual(len(event["balances"]), 2)
        self.assertEqual(event["margins"][0]["maintenance"], "75.00000000")
        self.assertTrue(event["is_reported"])

    def test_order_lifecycle_events(self) -> None:
        events = [parser.parse_entry(e["fields"]) for e in load("synthetic_orders.json")]
        self.assertTrue(all(e and e["kind"] == "order" for e in events))
        self.assertEqual(
            [e["event"] for e in events[:5]],
            ["Initialized", "Submitted", "Accepted", "Filled", "Filled"],
        )
        init, accepted, fill = events[0], events[2], events[3]
        self.assertEqual(
            (init["side"], init["order_type"], init["quantity"]),
            ("BUY", "LIMIT", "0.010"),
        )
        self.assertEqual(init["price"], "77000.00")
        self.assertEqual(accepted["venue_order_id"], "1234567890")
        self.assertEqual((fill["last_qty"], fill["last_px"]), ("0.004", "77000.00"))
        self.assertEqual(fill["commission"], {"amount": "0.06160000", "currency": "USDT"})
        self.assertEqual(events[-1]["reason"], "USER_CANCEL")

    def test_position_events(self) -> None:
        events = [parser.parse_entry(e["fields"]) for e in load("synthetic_positions.json")]
        self.assertEqual(
            [e["event"] for e in events],
            ["PositionOpened", "PositionChanged", "PositionClosed"],
        )
        opened, changed, closed = events
        self.assertEqual((opened["side"], opened["quantity"]), ("LONG", "0.004"))
        self.assertEqual(changed["unrealized_pnl"], {"amount": "1.50000000", "currency": "USDT"})
        self.assertEqual(closed["side"], "FLAT")
        self.assertEqual(closed["realized_pnl"]["amount"], "0.84994000")

    def test_tagged_enum_must_have_single_variant(self) -> None:
        self.assertIsNone(parser.parse_order_event({"Filled": {}, "Accepted": {}}))
        self.assertIsNone(parser.parse_order_event({"Filled": {"client_order_id": None}}))
        self.assertIsNone(parser.parse_position_event("PositionOpened"))

    def test_cache_fill_body_without_tag(self) -> None:
        body = {
            "client_order_id": "O-1",
            "order_side": "SELL",
            "last_qty": "1",
            "last_px": "10.5",
            "ts_event": "2026-01-15T10:58:57.373772955Z",
        }
        event = parser.parse_order_fill_body(body)
        self.assertEqual((event["event"], event["side"]), ("Filled", "SELL"))
        self.assertEqual(event["ts_event"], 1768474737_373772955)


if __name__ == "__main__":
    unittest.main()
