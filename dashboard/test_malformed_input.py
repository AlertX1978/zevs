"""
Host-side tests for Patch DB1: malformed input must not break the Monitor.

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`
(standard library only; the endpoint tests need FastAPI's test client and are skipped without it).
No Redis and no network: the consumer is fed through `_handle` / `_seed` / `_follow` with fakes.

The rules under test:

* a message that cannot be parsed or applied is rejected and counted (`StreamConsumer.dropped`, the
  snapshot's `skipped`), the next message is processed, and the Redis session is never dropped for it;
* a number that is not finite, or infinite as a float, is "dropped" (entry rejected) where the field
  is required and "null" where it is optional; a lone surrogate rejects the whole message;
* whatever still reaches memory degrades one value in a response, never the whole route.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
import unittest
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from dashboard import consumer, journal, parser, safe, snapshot
from dashboard.config import load_config
from dashboard.equity import EquityTracker
from dashboard.state import DashboardState, _fmt
from dashboard.strategy_pnl import PnlCurve
from dashboard.telemetry import parse_telemetry
from dashboard.test_journal import EPOCH1, RUN1, FakeRedis, Rig

NOW = 1768474900.0
PREFIX = "trader-TRADER-001:stream:"
BTC = "BTCUSDT-LINEAR.BYBIT"
BAR_TYPE = f"{BTC}-5-SECOND-LAST-INTERNAL"
LONE = "\\ud800"  # the JSON escape of a lone surrogate, as it appears in a payload text
NUMBER_LITERALS = ("1e400", "-1e400", "NaN", "Infinity", "-Infinity")  # unquoted, as JSON text
NUMBER_STRINGS = ("1e400", "-1e400", "NaN", "Infinity", "9" * 400, "1e9999999999", "1e-999999999")

try:
    from fastapi.testclient import TestClient

    from dashboard.app import create_app, dumps

    HAVE_WEB = True
except (ImportError, RuntimeError):  # no FastAPI, or no httpx for its test client
    HAVE_WEB = False


def fields(topic: str, type_name: str, payload: Any) -> dict[str, str]:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return {"topic": topic, "type": type_name, "payload": text, "encoding": "Json"}


def quote_body(**extra: Any) -> dict[str, Any]:
    return {
        "type": "QuoteTick",
        "instrument_id": BTC,
        "bid_price": "100.0",
        "ask_price": "100.5",
        "bid_size": "1",
        "ask_size": "2",
        "ts_event": int(NOW * 1e9),
        **extra,
    }


def quote_fields(
    bid: Any = "100.0", ask: Any = "100.5", ts: float = NOW, **extra: Any
) -> dict[str, str]:
    body = quote_body(bid_price=bid, ask_price=ask, ts_event=int(ts * 1e9), **extra)
    return fields("data.quotes.BYBIT.BTCUSDT-LINEAR", "QuoteTick", body)


def telemetry_fields(message: Any) -> dict[str, str]:
    value = message if isinstance(message, str) else json.dumps(message)
    return fields("data.SignalTlmab12", "Signal", {"payload": {"name": "tlmab12", "value": value}})


def new_consumer(state: DashboardState | None = None) -> consumer.StreamConsumer:
    cfg = load_config({"TRADER_ID": "TRADER-001"})
    return consumer.StreamConsumer(cfg, state or DashboardState())


def with_literal(body: Any, path: tuple[Any, ...], literal: str) -> str:
    """
    JSON text of `body` where the value at `path` is the bare JSON text `literal` (not a string).
    """
    marker = "@@MARK@@"
    node = body
    for step in path[:-1]:
        node = node[step]
    node[path[-1]] = marker
    return json.dumps(body).replace(f'"{marker}"', literal)


def values(node: Any) -> list[Any]:
    """
    Every leaf of a nested event.
    """
    if isinstance(node, dict):
        return [leaf for v in node.values() for leaf in values(v)]
    if isinstance(node, (list, tuple)):
        return [leaf for v in node for leaf in values(v)]
    return [node]


def assert_clean(test: unittest.TestCase, event: Any) -> None:
    for leaf in values(event):
        if isinstance(leaf, float):
            test.assertTrue(math.isfinite(leaf), leaf)
        if isinstance(leaf, str):
            leaf.encode("utf-8")  # raises on a lone surrogate


class FakeStream:
    """
    What `_seed` reads: the newest entries first, like `XREVRANGE`.
    """

    def __init__(self, entries: list[tuple[str, dict[str, str]]]) -> None:
        self.entries = entries

    async def xrevrange(self, key: str, count: int) -> list[tuple[str, dict[str, str]]]:
        return list(reversed(self.entries))[:count]


class FakeFollowed:
    """
    A client for `_follow`: nothing to discover, one `XREAD` answer, then the loop is cancelled.
    """

    def __init__(self, key: str, entries: list[tuple[str, dict[str, str]]]) -> None:
        self.key, self.entries, self.reads = key, entries, 0

    async def get(self, key: str) -> None:
        return None

    async def scan_iter(self, match: str, count: int) -> Any:
        yield self.key

    async def xread(self, streams: dict[str, str], count: int, block: int) -> Any:
        self.reads += 1
        if self.reads > 1:
            raise asyncio.CancelledError
        return [(self.key, self.entries)]


class FakeValue:
    """
    A client whose every GET answers one value.
    """

    def __init__(self, value: str | None) -> None:
        self.value = value

    async def get(self, key: str) -> str | None:
        return self.value


class FakeCache:
    """
    The Redis cache keys of `load_cache_snapshot`.
    """

    def __init__(self, lists: dict[str, list[bytes]], sets: dict[str, set[bytes]]) -> None:
        self.lists, self.sets = lists, sets

    async def scan_iter(self, match: str, count: int) -> Any:
        prefix = match.rstrip("*")
        for key in sorted(self.lists):
            if key.startswith(prefix):
                yield key.encode()

    async def lrange(self, key: Any, start: int, stop: int) -> list[bytes]:
        key = key.decode() if isinstance(key, bytes) else key
        items = self.lists.get(key, [])
        return items[-1:] if start == -1 else items

    async def smembers(self, key: str) -> set[bytes]:
        return self.sets.get(key, set())


# ----------------------------------------------------------------------------- bug 1: telemetry


class TestTelemetryDoesNotDropTheSession(unittest.TestCase):
    BAD_G = {"v": 1, "k": "bar", "s": "X", "t": 1, "g": 5}

    def test_the_reported_message_is_rejected_not_raised(self) -> None:
        self.assertIsNone(parser.parse_entry(telemetry_fields(self.BAD_G)))
        self.assertIsNone(parse_telemetry(self.BAD_G))

    def test_wrong_typed_telemetry_fields_are_rejected(self) -> None:
        bad = [
            {"v": 1, "k": "bar", "s": "X", "t": 1, "q": 5},
            {"v": 1, "k": "bar", "s": "X", "t": 1, "q": {"a": 1}},
            {"v": 1, "k": "bar", "s": "X", "t": 1, "g": 1.5},
            {"v": 1, "k": "bar", "s": "X", "t": 10**400},
            {"v": 1, "k": "meta", "s": "X", "b": [{"k": "0.value", "o": 5}]},
            {"v": 1, "k": "meta", "s": "X", "b": [{"k": "0.value", "c": ["ind"]}]},
            {"v": 1, "k": "meta", "s": "X", "a": [{"o": 5}]},
            {"v": 1, "k": "ev", "s": "X", "t": 1, "e": ["entry"]},
            {"v": 1, "k": "ev", "s": "X", "t": 1, "e": {}},
        ]
        for message in bad:
            with self.subTest(message=message):
                self.assertIsNone(parser.parse_entry(telemetry_fields(message)))

    def test_a_number_beyond_a_float_is_a_null_value(self) -> None:
        message = {
            "v": 1,
            "k": "bar",
            "s": "X",
            "t": 1,
            "c": 10**400,
            "p": ["LONG", "x", 10**400],
            "x": {"0.value": 10**400, "1.value": 2.5},
            "l": {"sl": 10**400},
        }
        bar = parse_telemetry(message)
        assert bar is not None
        self.assertIsNone(bar["c"])
        self.assertEqual(bar["p"], ["LONG", "x", None])
        self.assertEqual(bar["x"], {"0.value": None, "1.value": 2.5})
        self.assertEqual(bar["l"], {"sl": None})

    def test_telemetry_with_bare_literals_keeps_the_existing_rule(self) -> None:
        text = '{"v":1,"k":"bar","s":"X","t":1,"c":NaN,"x":{"0.value":Infinity}}'
        bar = parse_telemetry(text)
        assert bar is not None
        self.assertIsNone(bar["c"])
        self.assertEqual(bar["x"], {"0.value": None})

    def test_handle_counts_the_bad_entry_and_goes_on(self) -> None:
        cons = new_consumer()
        cons._handle(telemetry_fields(self.BAD_G), "1-0", seeded=False)
        cons._handle(quote_fields(), "2-0", seeded=False)
        self.assertEqual(cons.dropped, 1)
        self.assertIn(BTC, cons.state.instruments)

    def test_handle_survives_a_parser_that_raises(self) -> None:
        cons = new_consumer()
        original = consumer.parse_entry
        consumer.parse_entry = lambda _f: (_ for _ in ()).throw(TypeError("boom"))  # type: ignore[assignment]
        try:
            with self.assertLogs("dashboard.consumer", "ERROR"):
                cons._handle(quote_fields(), "1-0", seeded=False)
        finally:
            consumer.parse_entry = original  # type: ignore[assignment]
        self.assertEqual((cons.dropped, cons.rejected_errors), (1, 1))

    def test_handle_survives_a_reducer_that_raises(self) -> None:
        cons = new_consumer()

        def boom(*_a: Any, **_k: Any) -> None:
            raise OverflowError("boom")

        cons.state.apply = boom  # type: ignore[method-assign]
        with self.assertLogs("dashboard.consumer", "ERROR"):
            cons._handle(quote_fields(), "1-0", seeded=False)
        self.assertEqual(cons.dropped, 1)

    def test_the_log_of_a_flood_is_bounded(self) -> None:
        cons = new_consumer()
        cons.state.apply = lambda *_a, **_k: 1 / 0  # type: ignore[method-assign,assignment]
        with self.assertLogs("dashboard.consumer", "ERROR") as logs:
            for i in range(2500):
                cons._handle(quote_fields(), f"{i}-0", seeded=False)
        self.assertEqual(cons.dropped, 2500)
        self.assertEqual(len(logs.records), 22)  # the first 20, then every 1000th

    def good_event(self, text: str) -> dict[str, Any]:
        return {"v": 1, "k": "ev", "s": "X", "t": time.time(), "e": "entry", "r": text}

    def entries(self) -> list[tuple[str, dict[str, str]]]:
        return [
            ("1-0", telemetry_fields(self.good_event("first"))),
            ("2-0", telemetry_fields(self.BAD_G)),
            ("3-0", telemetry_fields(self.good_event("middle"))),
            (
                "4-0",
                telemetry_fields(f'{{"v":1,"k":"ev","s":"X","t":1,"e":"entry","d":"a{LONE}"}}'),
            ),
            ("5-0", telemetry_fields(self.good_event("newest"))),
        ]

    def test_a_bad_entry_does_not_cost_the_seed_the_entries_after_it(self) -> None:
        cons = new_consumer()
        key = PREFIX + "data.SignalTlmab12"
        asyncio.run(cons._seed(FakeStream(self.entries()), key, "data.SignalTlmab12"))
        self.assertEqual(cons.last_ids[key], "5-0")
        self.assertEqual(cons.dropped, 2)
        log = cons.state.telemetry.log("X", now=time.time())
        self.assertEqual([e["text"] for e in log], ["first", "middle", "newest"])

    def test_the_followed_stream_survives_bad_entries(self) -> None:
        cons = new_consumer()
        key = PREFIX + "data.SignalTlmab12"
        cons.last_ids[key] = "0-0"
        client = FakeFollowed(key, self.entries())
        with self.assertRaises(
            asyncio.CancelledError
        ):  # the fake ends the loop; nothing else raised
            asyncio.run(cons._follow(client))
        self.assertEqual(cons.last_ids[key], "5-0")
        self.assertEqual(cons.dropped, 2)
        self.assertEqual(cons.state.messages, 3)

    def test_the_node_status_poll_cannot_end_the_session(self) -> None:
        cons = new_consumer()

        async def boom(_client: Any) -> bool:
            raise ValueError("boom")

        cons._poll_node_status = boom  # type: ignore[method-assign]
        due = {"status": 0.0, "journal": 1e18}
        with self.assertLogs("dashboard.consumer", "WARNING"):
            asyncio.run(cons._housekeeping(FakeValue(None), due))
        self.assertGreater(due["status"], 0.0)


# ----------------------------------------------------------------------- bug 2: non-finite numbers


def event_cases() -> list[tuple[str, str, str, dict[str, Any], tuple[Any, ...], Any]]:
    """
    `(label, topic, type, body, path of the numeric field, how to read it in the event)`.
    The reader is `None` for a required field (the entry is dropped), else a function returning
    the field's value in the parsed event (it must be null).
    """
    order = {
        "strategy_id": "S-001",
        "instrument_id": BTC,
        "client_order_id": "O-1",
        "order_side": "BUY",
        "quantity": "1",
        "price": "2",
        "trigger_price": "3",
        "last_qty": "4",
        "last_px": "5",
        "commission": "0.5 USDT",
        "ts_event": 1,
    }
    position = {
        "position_id": "P-1",
        "side": "LONG",
        "signed_qty": "1",
        "quantity": "1",
        "avg_px_open": "2",
        "avg_px_close": "3",
        "last_px": "4",
        "realized_pnl": "5 USDT",
        "unrealized_pnl": "6 USDT",
        "ts_opened": 1,
        "ts_event": 2,
    }
    cases: list[tuple[str, str, str, dict[str, Any], tuple[Any, ...], Any]] = []

    def add(label: str, topic: str, type_name: str, body: Any, path: tuple[Any, ...], read: Any):
        cases.append((label, topic, type_name, body, path, read))

    quote = "data.quotes.BYBIT.BTCUSDT-LINEAR"
    add("quote bid", quote, "QuoteTick", quote_body(), ("bid_price",), None)
    add("quote ask", quote, "QuoteTick", quote_body(), ("ask_price",), None)
    add("quote bid_size", quote, "QuoteTick", quote_body(), ("bid_size",), lambda e: e["bid_size"])
    add("quote ask_size", quote, "QuoteTick", quote_body(), ("ask_size",), lambda e: e["ask_size"])
    add("quote ts", quote, "QuoteTick", quote_body(), ("ts_event",), lambda e: e["ts_event"])
    trade = {"instrument_id": BTC, "price": "1", "size": "2", "aggressor_side": "BUY"}
    topic = "data.trades.BYBIT.BTCUSDT-LINEAR"
    add("trade price", topic, "TradeTick", dict(trade), ("price",), None)
    add("trade size", topic, "TradeTick", dict(trade), ("size",), lambda e: e["size"])
    for kind, name in (("mark_prices", "MarkPriceUpdate"), ("index_prices", "IndexPriceUpdate")):
        body = {"instrument_id": BTC, "value": "1", "ts_event": 1}
        add(f"{name} value", f"data.{kind}.BYBIT.X", name, body, ("value",), None)
    funding = {"instrument_id": BTC, "rate": "0.0001", "interval": 480, "next_funding_ns": 1}
    topic = "data.funding_rates.BYBIT.BTCUSDT-LINEAR"
    add("funding rate", topic, "FundingRateUpdate", dict(funding), ("rate",), None)
    add("funding interval", topic, "FundingRateUpdate", dict(funding), ("interval",),
        lambda e: e["interval_min"])  # fmt: skip
    add("funding next", topic, "FundingRateUpdate", dict(funding), ("next_funding_ns",),
        lambda e: e["next_funding_ns"])  # fmt: skip
    bar = {"bar_type": BAR_TYPE, "open": "1", "high": "2", "low": "1", "close": "2", "volume": "3"}
    bar["ts_event"] = 1768474800000000000  # type: ignore[assignment]
    for name in ("open", "high", "low", "close", "volume", "ts_event"):
        add(f"bar {name}", f"data.bars.{BAR_TYPE}", "Bar", dict(bar), (name,), None)
    for name in (
        "quantity",
        "price",
        "trigger_price",
        "last_qty",
        "last_px",
        "commission",
        "ts_event",
    ):
        add(f"order {name}", "events.order.S-001", "OrderEventAny", {"Filled": dict(order)},
            ("Filled", name), lambda e, n=name: e[{"commission": "commission"}.get(n, n)])  # fmt: skip
    for name in (
        "signed_qty", "quantity", "avg_px_open", "avg_px_close", "last_px", "realized_pnl",
        "unrealized_pnl", "ts_opened", "ts_event",
    ):  # fmt: skip
        add(f"position {name}", "events.position.S-001", "PositionEvent",
            {"PositionChanged": dict(position)}, ("PositionChanged", name),
            lambda e, n=name: e[n])  # fmt: skip
    return cases


class TestNonFiniteNumbers(unittest.TestCase):
    def test_a_string_that_is_infinite_as_a_float_is_not_a_price(self) -> None:
        for bad in ("1e400", "-1e400", "9" * 400):
            with self.subTest(bad=bad):
                self.assertIsNone(parser.parse_entry(quote_fields(bid=bad)))

    def test_absurd_exponents_are_not_numbers(self) -> None:
        # formatting 1e9999999999 or 1e-999999999 without an exponent would need gigabytes
        for bad in ("1e9999999999", "1e-999999999", "0E-999999999", "0E+999999999"):
            with self.subTest(bad=bad):
                self.assertIsNone(parser.parse_entry(quote_fields(bid=bad)))

    def test_the_edges_of_the_valid_range_still_parse(self) -> None:
        for good in ("1.7976931348623157e308", "1e-300", "0.00000000000000000001", "0", "-5"):
            with self.subTest(good=good):
                self.assertIsNotNone(parser.parse_entry(quote_fields(bid=good)))

    def test_every_numeric_field_of_every_message_kind(self) -> None:
        for label, topic, type_name, body, path, read in event_cases():
            literals = [("string", json.dumps(s)) for s in NUMBER_STRINGS]
            literals += [("literal", s) for s in NUMBER_LITERALS]
            if "ts_event" in path or path[-1] in {"next_funding_ns", "ts_opened"}:
                literals += [("int", str(10**30)), ("float", "1e30")]
            for how, literal in literals:
                with self.subTest(field=label, how=how, literal=literal):
                    text = with_literal(json.loads(json.dumps(body)), path, literal)
                    event = parser.parse_entry(fields(topic, type_name, text))
                    if read is None:
                        self.assertIsNone(event)  # a required field: the entry is dropped
                    else:
                        assert event is not None
                        self.assertIsNone(read(event))  # an optional field: null
                        assert_clean(self, event)

    def test_money_values_in_accounts(self) -> None:
        for bad in NUMBER_STRINGS:
            money = f"{bad} USDT"
            body = {
                "account_id": "A-1",
                "balances": [
                    {"currency": "USDT", "total": money, "locked": "1 USDT", "free": "1 USDT"},
                    {"currency": "BTC", "total": "1 BTC", "locked": money, "free": money},
                ],
                "margins": [{"initial": money, "maintenance": "1 USDT", "currency": "USDT"}],
                "ts_event": 1,
            }
            with self.subTest(bad=bad):
                event = parser.parse_entry(fields("events.account.A-1", "AccountState", body))
                assert event is not None
                self.assertEqual(
                    [b["currency"] for b in event["balances"]], ["BTC"]
                )  # a total must hold
                self.assertEqual(event["balances"][0]["locked"], "0")  # an optional one defaults
                self.assertEqual(event["margins"], [])
                assert_clean(self, event)

    def test_dict_money_and_unquoted_amounts_in_accounts(self) -> None:
        for literal in NUMBER_LITERALS:
            body = {
                "account_id": "A-1",
                "balances": [{"currency": "USDT", "total": {"amount": "@@", "currency": "USDT"}}],
            }
            text = with_literal(body, ("balances", 0, "total", "amount"), literal)
            event = parser.parse_entry(fields("events.account.A-1", "AccountState", text))
            assert event is not None
            self.assertEqual(event["balances"], [])

    def test_timestamps(self) -> None:
        bad = (float("inf"), float("-inf"), float("nan"), 10**30, "9" * 30, "²", "1e400", "٣" * 30)
        for value in bad:
            with self.subTest(value=value):
                self.assertIsNone(parser.parse_ts_ns(value))
        # only ASCII digits count (Arabic-Indic and full-width digits do not)
        for value in ("١٢٣", "１２３", "١٧٩٣٧٢١٩٥٤"):
            with self.subTest(value=value):
                self.assertIsNone(parser.parse_ts_ns(value))
        self.assertEqual(parser.parse_ts_ns("123"), 123)
        for value in ("0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"):
            with self.subTest(value=value):
                parser.parse_ts_ns(value)  # must not raise (it may be a time or None)
        self.assertEqual(parser.parse_ts_ns(1.7684747908e18), int(1.7684747908e18))

    def test_a_heartbeat_with_a_bad_timestamp_is_dropped_not_raised(self) -> None:
        for payload in ('"²"', "9" * 5000, '"1e400"', "Infinity", "NaN"):
            with self.subTest(payload=payload[:10]):
                entry = {"topic": "health:heartbeat", "type": "", "payload": payload}
                self.assertIsNone(parser.parse_entry(entry))

    def test_deeply_nested_json_is_rejected(self) -> None:
        for text in ("[" * 100_000, '{"a":' * 100_000):
            with self.subTest(text=text[:6]):
                self.assertIsNone(parser.parse_entry(fields("data.quotes.X", "QuoteTick", text)))
                self.assertIsNone(snapshot.decode_json(text))
                self.assertIsNone(parse_telemetry(text))

    def test_integers_beyond_a_float_in_other_fields(self) -> None:
        body = quote_body(bid_price=10**400)
        self.assertIsNone(parser.parse_entry(fields("data.quotes.X", "QuoteTick", body)))
        funding = {"instrument_id": BTC, "rate": "0.0001", "interval": 10**400}
        event = parser.parse_entry(fields("data.funding_rates.X", "FundingRateUpdate", funding))
        assert event is not None
        self.assertIsNone(event["interval_min"])

    def test_valid_messages_are_unchanged(self) -> None:
        event = parser.parse_entry(quote_fields(bid="61210.20", ask="61210.30"))
        assert event is not None
        self.assertEqual((event["bid"], event["ask"]), ("61210.20", "61210.30"))
        self.assertEqual(event["ts_event"], int(NOW * 1e9))


# --------------------------------------------------------------------------- bug 3: lone surrogate


def surrogate_cases() -> list[tuple[str, str, str, str]]:
    quote = f'{{"type":"QuoteTick","instrument_id":"BTC{LONE}-LINEAR.BYBIT","bid_price":"1","ask_price":"2"}}'
    return [
        ("quote instrument", "data.quotes.X", "QuoteTick", quote),
        (
            "trade id",
            "data.trades.X",
            "TradeTick",
            f'{{"instrument_id":"{BTC}","price":"1","trade_id":"a{LONE}"}}',
        ),
        (
            "order client id",
            "events.order.S-001",
            "OrderEventAny",
            f'{{"Accepted":{{"client_order_id":"O{LONE}","ts_event":1}}}}',
        ),
        (
            "order strategy id",
            "events.order.S-001",
            "OrderEventAny",
            f'{{"Accepted":{{"client_order_id":"O-1","strategy_id":"S{LONE}"}}}}',
        ),
        (
            "order variant name",
            "events.order.S-001",
            "OrderEventAny",
            f'{{"Acc{LONE}":{{"client_order_id":"O-1"}}}}',
        ),
        (
            "unknown key",
            "events.order.S-001",
            "OrderEventAny",
            f'{{"Accepted":{{"client_order_id":"O-1","x{LONE}":1}}}}',
        ),
        (
            "position id",
            "events.position.S-001",
            "PositionEvent",
            f'{{"PositionOpened":{{"position_id":"P{LONE}","side":"LONG"}}}}',
        ),
        (
            "account currency",
            "events.account.A-1",
            "AccountState",
            f'{{"account_id":"A-1","balances":[{{"currency":"US{LONE}","total":"1 USDT"}}]}}',
        ),
        (
            "bar type",
            f"data.bars.{BAR_TYPE}",
            "Bar",
            f'{{"bar_type":"{BAR_TYPE}{LONE}","open":"1","high":"1","low":"1","close":"1"}}',
        ),
    ]


class TestLoneSurrogate(unittest.TestCase):
    def test_a_lone_surrogate_in_the_instrument_id_rejects_the_message(self) -> None:
        text = surrogate_cases()[0][3]
        self.assertIsNone(parser.parse_entry(fields("data.quotes.X", "QuoteTick", text)))

    def test_every_message_kind(self) -> None:
        for label, topic, type_name, text in surrogate_cases():
            with self.subTest(case=label):
                self.assertIsNone(parser.parse_entry(fields(topic, type_name, text)))

    def test_the_text_of_the_json_does_not_matter_only_what_it_decodes_to(self) -> None:
        for escape in ("\\ud800", "\\uD800", "\\udfff", "\\udbff\\udbff", "\\ude00\\ud83d"):
            with self.subTest(escape=escape):
                text = quote_fields()["payload"].replace(BTC, f"B{escape}")
                self.assertIsNone(parser.parse_entry(fields("data.quotes.X", "QuoteTick", text)))

    def test_valid_pairs_and_non_ascii_text_are_not_surrogate_problems(self) -> None:
        for text in ("\\ud83d\\ude00", "\\u00e9", "é", "\U0001f600", "\\\\ud800"):
            with self.subTest(text=text):
                body = f'{{"instrument_id":"{BTC}","price":"1","trade_id":"{text}"}}'
                event = parser.parse_entry(fields("data.trades.X", "TradeTick", body))
                assert event is not None
                assert_clean(self, event)

    def test_a_raw_lone_surrogate_character_is_rejected_too(self) -> None:
        body = f'{{"instrument_id":"{BTC}","price":"1","trade_id":"a\ud800"}}'
        self.assertIsNone(parser.parse_entry(fields("data.trades.X", "TradeTick", body)))

    def test_telemetry_text_inside_the_signal(self) -> None:
        for key in ("i", "d", "r", "s"):
            message = f'{{"v":1,"k":"ev","s":"X","t":1,"e":"entry","{key}":"a{LONE}"}}'
            with self.subTest(key=key):
                self.assertIsNone(parse_telemetry(message))
                self.assertIsNone(parser.parse_entry(telemetry_fields(message)))
        meta = f'{{"v":1,"k":"meta","s":"X","b":[{{"k":"0.value","l":"a{LONE}"}}]}}'
        self.assertIsNone(parse_telemetry(meta))

    def test_the_cache_snapshot(self) -> None:
        self.assertIsNone(snapshot.decode_json(f'{{"a":"x{LONE}"}}'))
        self.assertIsNone(snapshot.decode_json(f'{{"a":"x{LONE}"}}'.encode()))
        self.assertEqual(snapshot.decode_json('{"a":"\\ud83d\\ude00"}'), {"a": "\U0001f600"})
        trader = "trader-T"
        good = json.dumps({"account_id": "A-1", "balances": [], "ts_event": 1}).encode()
        bad = json.dumps({"account_id": "A-2"}).encode().replace(b'"A-2"', f'"A{LONE}"'.encode())
        cache = FakeCache({f"{trader}:accounts:A-1": [good], f"{trader}:accounts:A-2": [bad]}, {})
        seen: list[str] = []
        counts = asyncio.run(
            snapshot.load_cache_snapshot(cache, trader, lambda e: seen.append(e["account_id"]))
        )
        self.assertEqual(seen, ["A-1"])
        self.assertEqual((counts["accounts"], counts["skipped"]), (1, 1))

    def test_the_node_status_document(self) -> None:
        cons = new_consumer(DashboardState(environment="demo"))
        multi = {
            "engine": "multi",
            "environment": "demo",
            "paper": True,
            "trading_epoch": "demo:1:2",
            "deployments": [
                {
                    "state": "loaded",
                    "nautilus_strategy_id": "GraphStrategy-a1",
                    "strategy_name": "Name\ud800",  # json.dumps writes it as a \ud800 escape
                }
            ],
        }
        self.assertFalse(asyncio.run(cons._poll_node_status(FakeValue(json.dumps(multi)))))
        self.assertEqual(cons.state.strategy_labels, {})
        self.assertIsNone(cons.state.trading_epoch)  # the whole document was refused
        multi["deployments"][0]["strategy_name"] = "Fine"  # type: ignore[index]
        asyncio.run(cons._poll_node_status(FakeValue(json.dumps(multi))))
        self.assertEqual(list(cons.state.strategy_labels), ["GraphStrategy-a1"])

    def test_the_paper_account_document(self) -> None:
        cons = new_consumer(DashboardState(journal=journal.PaperJournal()))
        doc = f'{{"paper":true,"epoch":"x","positions":[{{"instrument_id":"A{LONE}"}}]}}'
        asyncio.run(cons._poll_paper_report(FakeValue(doc)))  # refused, not raised
        self.assertIsNone(cons.state.journal.current)  # type: ignore[union-attr]


class TestNodeStatusNumbers(unittest.TestCase):
    def test_a_child_start_that_is_not_a_time(self) -> None:
        for literal in ("NaN", "Infinity", "-Infinity", "1e400", "1" + "0" * 400):
            with self.subTest(literal=literal):
                text = '{"environment":"demo","trading_epoch":"e1","supervisor":{"child_started_at":%s}}'
                cons = new_consumer(
                    DashboardState(environment="demo", journal=journal.PaperJournal())
                )
                asyncio.run(cons._poll_node_status(FakeValue(text % literal)))
                self.assertEqual(cons.state.trading_epoch, "e1")  # read as "no start time"

    def test_a_run_id_that_is_not_a_number(self) -> None:
        for run_id in ("²", "9" * 400, "٣" * 5):
            with self.subTest(run_id=run_id):
                cons = new_consumer(
                    DashboardState(environment="demo", journal=journal.PaperJournal())
                )
                cons.state.trading_epoch = "demo:1:1"
                doc = {"environment": "demo", "paper": True, "trading_epoch": f"demo:1:{run_id}"}
                asyncio.run(cons._poll_node_status(FakeValue(json.dumps(doc))))
                self.assertEqual(cons.state.trading_epoch, f"demo:1:{run_id}")

    def test_the_paper_report_time(self) -> None:
        for value in (float("inf"), float("nan"), 10**400, True, "1e400", None):
            with self.subTest(value=value):
                report = journal.trim_report({"paper": True, "epoch": "e", "updated_at": value})
                assert report is not None
                self.assertIsNone(report["updated_at"])
        report = journal.trim_report({"paper": True, "epoch": "e", "updated_at": 1.5e9})
        assert report is not None
        self.assertEqual(report["updated_at"], 1.5e9)

    def test_the_journal_still_stores_after_a_report_with_a_bad_time(self) -> None:
        for bad in (float("inf"), float("nan"), 10**400):
            with self.subTest(bad=bad):
                rig = Rig(FakeRedis())
                rig.epoch(EPOCH1, RUN1 + 10)
                rig.trade_day(now=RUN1 + 100)
                doc = {"paper": True, "epoch": "pe-aaaa-bbbb", "updated_at": bad, "balance": "1"}
                rig.journal.note_report(doc, RUN1 + 100)
                rig.flush()  # json.dumps(..., allow_nan=False) of the live meta must not raise
                current = rig.current()
                assert current is not None
                self.assertEqual(current["paper_epoch"], "pe-aaaa-bbbb")

    def test_the_paper_report_document_with_bare_literals(self) -> None:
        cons = new_consumer(DashboardState(journal=journal.PaperJournal()))
        doc = '{"paper":true,"epoch":"x","updated_at":Infinity,"balance":NaN}'
        asyncio.run(cons._poll_paper_report(FakeValue(doc)))  # must not raise


# ----------------------------------------------------------------------- the cache snapshot rules


class TestCacheSnapshotKeepsGoing(unittest.TestCase):
    TRADER = "trader-T"

    def load(self, cache: FakeCache, apply: Callable[[dict[str, Any]], None]) -> dict[str, int]:
        return asyncio.run(snapshot.load_cache_snapshot(cache, self.TRADER, apply))

    def account(self, name: str) -> bytes:
        return json.dumps({"account_id": name, "balances": [], "ts_event": 1}).encode()

    def test_one_account_the_state_cannot_take_does_not_stop_the_others(self) -> None:
        cache = FakeCache(
            {f"{self.TRADER}:accounts:{n}": [self.account(n)] for n in ("A-1", "A-2", "A-3")}, {}
        )
        seen: list[str] = []

        def apply(event: dict[str, Any]) -> None:
            if event["account_id"] == "A-2":
                raise OverflowError("boom")
            seen.append(event["account_id"])

        with self.assertLogs("dashboard.snapshot", "WARNING"):
            counts = self.load(cache, apply)
        self.assertEqual(seen, ["A-1", "A-3"])
        self.assertEqual((counts["accounts"], counts["skipped"]), (2, 1))

    def test_one_bad_event_of_an_order_does_not_cost_it_the_others(self) -> None:
        init = {"Initialized": {"client_order_id": "O-1", "quantity": "1", "ts_event": 1}}
        accepted = {"Accepted": {"client_order_id": "O-1", "ts_event": 2}}
        canceled = {"Canceled": {"client_order_id": "O-1", "ts_event": 3}}
        raws = [json.dumps(x).encode() for x in (init, accepted, canceled)]
        raws.insert(1, b"\xff not json")
        cache = FakeCache(
            {f"{self.TRADER}:orders:O-1": raws}, {f"{self.TRADER}:index:orders_open": {b"O-1"}}
        )
        seen: list[str] = []

        def apply(event: dict[str, Any]) -> None:
            if event["event"] == "Accepted":
                raise OverflowError("boom")
            seen.append(event["event"])

        with self.assertLogs("dashboard.snapshot", "WARNING"):
            counts = self.load(cache, apply)
        self.assertEqual(seen, ["Initialized", "Canceled"])  # the others of the order are kept
        self.assertEqual(counts["orders"], 1)

    def test_one_position_the_state_cannot_take(self) -> None:
        fill = {
            "client_order_id": "O-1",
            "order_side": "BUY",
            "last_qty": "1",
            "last_px": "2",
            "instrument_id": BTC,
        }
        cache = FakeCache(
            {f"{self.TRADER}:positions:P-{n}": [json.dumps(fill).encode()] for n in (1, 2)},
            {f"{self.TRADER}:index:positions_open": {b"P-1", b"P-2"}},
        )
        seen: list[str] = []

        def apply(event: dict[str, Any]) -> None:
            if event["position_id"] == "P-1":
                raise ValueError("boom")
            seen.append(event["position_id"])

        with self.assertLogs("dashboard.snapshot", "WARNING"):
            counts = self.load(cache, apply)
        self.assertEqual((seen, counts["positions"], counts["skipped"]), (["P-2"], 1, 1))

    def test_non_finite_numbers_in_cached_values(self) -> None:
        bad = b'{"account_id":"A-1","balances":[{"currency":"USDT","total":"1e400 USDT"}]}'
        cache = FakeCache({f"{self.TRADER}:accounts:A-1": [bad]}, {})
        seen: list[dict[str, Any]] = []
        self.load(cache, seen.append)
        self.assertEqual(seen[0]["balances"], [])


# ----------------------------------------------------------- defence in depth: the way out (D)


def poison(state: DashboardState) -> None:
    """
    Put into memory, behind the parser's back, what the parser now refuses.
    """
    inst = state._instrument(BTC)
    assert inst is not None
    inst.history.append((int(NOW), float("inf")))
    inst.history.append((int(NOW) + 1, float("nan")))
    bad = state._instrument(f"BAD{chr(0xD800)}-LINEAR.BYBIT")
    assert bad is not None
    bad.quote = {"bid": "1", "ask": "2", "bid_size": None, "ask_size": None, "ts": float("-inf")}
    state.equity.points.append([NOW, float("inf"), float("nan")])
    state.equity.peak = Decimal("1")


class TestStateRenderingsAreNotHostages(unittest.TestCase):
    def test_a_bad_value_costs_one_value(self) -> None:
        state = DashboardState()
        poison(state)
        with self.assertRaises((ValueError, UnicodeEncodeError)):
            json.dumps(state.snapshot(NOW), allow_nan=False, ensure_ascii=False).encode()
        clean = safe.scrub(state.snapshot(NOW))
        json.dumps(clean, allow_nan=False, ensure_ascii=False).encode()
        points = clean["instruments"][BTC]["history"]
        self.assertEqual(points, [[int(NOW), None], [int(NOW) + 1, None]])
        self.assertIn("BAD?-LINEAR.BYBIT", clean["instruments"])

    def test_scrub_changes_only_what_is_bad(self) -> None:
        good = {"a": [1, 2.5, "x", None, True, {"b": ("c", 1)}], "d": "é\U0001f600"}
        self.assertEqual(
            safe.scrub(good), {**good, "a": [1, 2.5, "x", None, True, {"b": ["c", 1]}]}
        )
        self.assertEqual(safe.scrub(float("nan")), None)
        self.assertEqual(safe.scrub({"k\ud800": ["\ud800"]}), {"k?": ["?"]})

    def test_scrub_never_turns_one_failure_into_another(self) -> None:
        before = safe.STATS["scrubbed_values"]
        self.assertEqual(safe.scrub({float("nan"): 1, "a": 2}), {"nan": 1, "a": 2})
        cycle: dict[str, Any] = {"x": float("inf")}
        cycle["self"] = cycle
        clean = safe.scrub(cycle)  # the cycle ends at the depth limit
        self.assertIsNone(clean["x"])
        deep: Any = float("inf")
        for _ in range(5000):
            deep = [deep]
        text = safe.dumps_compact({"deep": deep, "bad": float("nan")})
        self.assertIn('"bad":null', text)
        self.assertGreater(safe.STATS["scrubbed_values"], before + 3)  # what it replaced is counted

    def test_replace_lone_surrogates_touches_text_only(self) -> None:
        doc = {"k\ud800": ["a\ud800", 1, 2.5, None, {"é": "\U0001f600"}], "n": 10**30}
        self.assertEqual(
            safe.replace_lone_surrogates(doc),
            {"k?": ["a?", 1, 2.5, None, {"é": "\U0001f600"}], "n": 10**30},
        )
        self.assertIs(safe.replace_lone_surrogates("plain"), "plain")

    def test_the_failure_is_counted_and_logged(self) -> None:
        before = dict(safe.STATS)
        safe._last_logged = float("-inf")
        with self.assertLogs("dashboard.safe", "ERROR"):
            text = safe.dumps_compact({"a": float("inf"), "b": 1})
        self.assertEqual(text, '{"a":null,"b":1}')
        self.assertEqual(safe.STATS["render_failures"], before["render_failures"] + 1)
        self.assertEqual(safe.STATS["scrubbed_values"], before["scrubbed_values"] + 1)

    def test_huge_finite_values_do_not_break_the_snapshot(self) -> None:
        state = DashboardState()
        for message in (
            ("events.position.S-001", "PositionEvent", {"PositionOpened": {
                "position_id": "P-1", "instrument_id": BTC, "side": "LONG", "currency": "USDT",
                "signed_qty": "1", "quantity": "1", "avg_px_open": "1", "ts_event": 1}}),
            ("data.mark_prices.BYBIT.X", "MarkPriceUpdate",
             {"instrument_id": BTC, "value": "1e300", "ts_event": 2}),
        ):  # fmt: skip
            event = parser.parse_entry(fields(*message))
            assert event is not None
            state.apply(event, now=NOW)
        view = state.snapshot(NOW)["positions"][0]
        self.assertEqual(view["unrealized_pnl"]["currency"], "USDT")
        self.assertEqual(_fmt(Decimal("1e300"), 4), format(Decimal("1e300"), "f"))

    def test_a_sum_beyond_a_float_is_not_an_equity_point(self) -> None:
        tracker = EquityTracker()
        self.assertIsNone(tracker.add(NOW, Decimal("1e400"), "USDT"))
        self.assertIsNone(tracker.add(NOW + 1, Decimal("1.7e308") * 2, "USDT"))
        self.assertEqual(list(tracker.points), [])
        self.assertIsNotNone(tracker.add(NOW + 2, Decimal("5"), "USDT"))

    def test_a_value_beyond_rounding_is_not_a_pnl_point(self) -> None:
        curve = PnlCurve()
        self.assertIsNone(curve.add(NOW, Decimal("1e300")))
        self.assertIsNone(curve.add(NOW, Decimal("1e400")))
        self.assertEqual(curve.series(), [])
        self.assertEqual(curve.add(NOW, Decimal("2.5")), [NOW, 2.5])


@unittest.skipUnless(HAVE_WEB, "fastapi test client is not installed")
class TestEndpointsSurvive(unittest.TestCase):
    def rig(self) -> tuple[Any, consumer.StreamConsumer, Any]:
        app = create_app(
            load_config({"TRADER_ID": "TRADER-001"}),
            start_consumer=False,
            journal_client=FakeRedis(),  # the paper session routes never reach a real Redis
        )
        state = app.state.dashboard
        client = TestClient(app, base_url="http://localhost")
        return app, new_consumer(state), client

    def test_infinite_quote_does_not_break_api_state(self) -> None:
        _, cons, client = self.rig()
        cons._handle(quote_fields(bid="1e400"), "1-0", seeded=False)
        cons._handle(quote_fields(ts=NOW + 5), "2-0", seeded=False)
        self.assertEqual(client.get("/api/state").status_code, 200)
        self.assertEqual(cons.dropped, 1)

    def test_lone_surrogate_does_not_break_api_state(self) -> None:
        _, cons, client = self.rig()
        text = surrogate_cases()[0][3] + ""
        cons._handle(fields("data.quotes.X", "QuoteTick", text), "1-0", seeded=False)
        cons._handle(quote_fields(), "2-0", seeded=False)
        self.assertEqual(client.get("/api/state").status_code, 200)
        self.assertEqual(cons.dropped, 1)

    def test_poisoned_memory_still_answers_every_route(self) -> None:
        app, _, client = self.rig()
        state: DashboardState = app.state.dashboard
        poison(state)
        state.telemetry.apply(
            {"t": "ev", "s": "X", "i": "a\ud800", "ts": NOW, "bt": NOW, "e": "entry",
             "r": "", "d": "", "p": float("inf")}, NOW)  # fmt: skip
        state.pnl.currency = "USDT"
        curve = state.pnl.curve("S-1")
        assert curve is not None
        curve.points.append([NOW, float("inf")])
        before = safe.STATS["render_failures"]
        safe._last_logged = float("-inf")
        paths = [
            "/api/state",
            "/api/equity",
            "/api/strategies/pnl",
            "/api/strategies/pnl/series",
            "/api/telemetry/latest",
            "/api/telemetry/log",
            f"/api/candles?instrument_id={BTC}&interval=5-SECOND",
            "/api/paper-sessions",
        ]
        for path in paths:
            with self.subTest(path=path):
                response = client.get(path)
                self.assertIn(response.status_code, (200, 503), path)
                response.json()
        self.assertGreater(safe.STATS["render_failures"], before)
        body = client.get("/api/state").json()
        self.assertEqual(body["instruments"][BTC]["history"][0][1], None)

    def test_a_response_with_a_bad_float_key_is_still_answered(self) -> None:
        from dashboard.safe_response import SafeJSONResponse

        body = SafeJSONResponse({float("nan"): 1, "a": float("inf")}).body
        self.assertEqual(json.loads(body), {"nan": 1, "a": None})

    def test_every_route_answers_through_the_safe_response_class(self) -> None:
        import pathlib

        from dashboard.safe_response import SafeJSONResponse

        app, _, _ = self.rig()
        self.assertIs(app.router.default_response_class, SafeJSONResponse)
        for path in pathlib.Path(__file__).parent.glob("*.py"):
            if path.name.startswith("test_") or path.name == "safe_response.py":
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith("from fastapi.responses import"):
                    with self.subTest(file=path.name):
                        self.assertNotIn("JSONResponse", line.replace("SafeJSONResponse", ""))

    def test_healthz_reports_what_was_refused(self) -> None:
        _, cons, client = self.rig()
        body = client.get("/healthz").json()
        for key in ("status", "redis_connected", "streams", "node_age_s", "node_stale", "clients"):
            self.assertIn(key, body)  # the existing keys stay
        for key in ("dropped", "rejected_errors", "history_step_failures", "render_failures"):
            self.assertIn(key, body)
        self.assertIn("scrubbed_values", body)

    def test_the_websocket_broadcast_survives(self) -> None:
        app, _, client = self.rig()
        state: DashboardState = app.state.dashboard
        poison(state)
        # the first message of /ws and every broadcast of the flusher are `dumps(...)` of these
        # (the endpoint itself is not driven here: the test client's socket teardown is flaky)
        first = json.loads(dumps(state.snapshot(NOW)))
        self.assertEqual(first["type"], "snapshot")
        self.assertIsNone(first["instruments"][BTC]["history"][0][1])
        self.assertEqual(dumps({"a": float("nan")}), '{"a":null}')
        update = state.flush(NOW, force=True)
        assert update is not None
        json.loads(dumps(update))


def resp(value: Any) -> bytes:
    """
    RESP2 encoding of a nested reply: list -> array, bytes -> bulk string, str -> simple string.
    """
    if isinstance(value, list):
        return b"*%d\r\n" % len(value) + b"".join(resp(v) for v in value)
    if isinstance(value, bytes):
        return b"$%d\r\n" % len(value) + value + b"\r\n"
    return b"+%s\r\n" % str(value).encode()


class FakeRespServer:
    """
    A loopback Redis stand-in speaking RESP2: answers `XREVRANGE` with canned entries, everything
    else with `+OK`. It lets the REAL redis-py client (decoding included) read bytes we choose.
    """

    def __init__(self, entries: list[Any]) -> None:
        self.entries = entries
        self.server: asyncio.Server | None = None

    async def __aenter__(self) -> int:
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def __aexit__(self, *_exc: Any) -> None:
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                header = await reader.readline()
                if not header:
                    return
                args = []
                for _ in range(int(header[1:])):
                    size = int((await reader.readline())[1:])
                    args.append((await reader.readexactly(size + 2))[:-2])
                if args[0].upper() == b"XREVRANGE":
                    writer.write(resp(self.entries))
                else:
                    writer.write(b"+OK\r\n")
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            return
        finally:
            writer.close()


class TestInvalidUtf8OnTheWire(unittest.IsolatedAsyncioTestCase):
    """
    One entry holding bytes that are not UTF-8 must not end the session: redis-py raised
    `UnicodeDecodeError` while reading it, and the entry stays in the stream for every reconnect.
    """

    TOPIC = "data.quotes.BYBIT.BTCUSDT-LINEAR"

    def entry(self, entry_id: bytes, payload: bytes) -> list[Any]:
        fields = {b"topic": self.TOPIC.encode(), b"type": b"QuoteTick", b"payload": payload}
        return [entry_id, [x for kv in fields.items() for x in kv] + [b"encoding", b"Json"]]

    def quote(self, instrument: bytes, ts: int) -> bytes:
        return (
            b'{"type":"QuoteTick","instrument_id":"%s","bid_price":"1","ask_price":"2","ts_event":%d}'
            % (instrument, ts * 10**9)
        )

    async def test_the_session_survives_and_the_other_entries_are_applied(self) -> None:
        # newest first, as XREVRANGE answers
        entries = [
            self.entry(b"4-0", self.quote(b"ETHUSDT-LINEAR.BYBIT", 1_768_474_904)),
            self.entry(b"3-0", b'{"type":"QuoteTick","instrument_id":\xff\xfe,"bid_price":"1"}'),
            self.entry(b"2-0", self.quote(b"SOL\xff\xfeUSDT-LINEAR.BYBIT", 1_768_474_902)),
            self.entry(b"1-0", self.quote(b"BTCUSDT-LINEAR.BYBIT", 1_768_474_901)),
        ]
        async with FakeRespServer(entries) as port:
            cfg = load_config({"TRADER_ID": "TRADER-001", "REDIS_HOST": "127.0.0.1"})
            cfg = cfg.__class__(**{**cfg.__dict__, "redis_port": port})
            cons = consumer.StreamConsumer(cfg, DashboardState())
            client = cons._client(decode=True)
            try:
                await cons._seed(client, PREFIX + self.TOPIC, self.TOPIC)
            finally:
                await client.aclose()
        self.assertEqual(cons.last_ids[PREFIX + self.TOPIC], "4-0")
        self.assertEqual(cons.state.messages, 3)  # the unparseable one is dropped and counted
        self.assertEqual(cons.dropped, 1)
        self.assertEqual(
            sorted(cons.state.instruments),
            ["BTCUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT", "SOL��USDT-LINEAR.BYBIT"],
        )

    async def test_valid_utf8_is_read_exactly_as_before(self) -> None:
        text = "é\U0001f600 ü 日本"
        entries = [self.entry(b"1-0", self.quote(f"B{text}".encode(), 1_768_474_901))]
        results = {}
        for label, errors in (("old", "strict"), ("new", "replace")):
            async with FakeRespServer(entries) as port:
                import redis.asyncio as redis

                client = redis.Redis(
                    host="127.0.0.1", port=port, decode_responses=True, encoding_errors=errors
                )
                try:
                    results[label] = await client.xrevrange("k", count=5)
                finally:
                    await client.aclose()
        self.assertEqual(results["old"], results["new"])
        self.assertIn(text, results["new"][0][1]["payload"])

    async def test_without_the_setting_the_read_raises(self) -> None:
        import redis.asyncio as redis

        entries = [self.entry(b"1-0", self.quote(b"A\xffB", 1))]
        async with FakeRespServer(entries) as port:
            client = redis.Redis(host="127.0.0.1", port=port, decode_responses=True)
            try:
                with self.assertRaises(UnicodeDecodeError):
                    await client.xrevrange("k", count=5)
            finally:
                await client.aclose()


if __name__ == "__main__":
    unittest.main()
