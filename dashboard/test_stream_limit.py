"""
Host-side tests for how the consumer follows streams (Patch D55): an event stream that appears when
every place is taken, what is reported, the log that is written once, and the events a late
stream still holds (applied once, also when only the closing ones are left).

No Redis, no network: `FakeStreams` answers the four commands the consumer sends for discovery
and reading. The rules themselves are in `test_streams.py`.

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`.

"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import unittest
from collections.abc import AsyncIterator
from typing import Any
from unittest import mock

from dashboard import consumer
from dashboard.config import load_config
from dashboard.state import DashboardState
from dashboard.test_journal import EPOCH1, EPOCH2, NOW, RUN1, TRADER, FakeRedisValue
from dashboard.test_ledger import entries, label, labelled, make_rig

PREFIX = f"{TRADER}:stream:"
ETH = "ETHUSDT-LINEAR.BYBIT"
ZEC = "ZECUSDT-LINEAR.BYBIT"
INTERVALS = ("1-SECOND", "5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND", "1-MINUTE")
HAVE_NEW = hasattr(consumer, "CLASS_LIMITS")  # False on the code before the patch


def cfg_with(**over: Any) -> Any:
    cfg = load_config({"TRADER_ID": "TRADER-001"})
    return dataclasses.replace(cfg, **over) if over else cfg


def wire(topic: str, type_name: str, payload: Any) -> dict[str, str]:
    return {"topic": topic, "type": type_name, "payload": json.dumps(payload), "encoding": "Json"}


def entry_id(ts: float, n: int = 0) -> str:
    return f"{int(ts * 1000)}-{n}"


class FakeStreams:
    """
    The streams of the node in memory: `scan_iter`, `xrevrange` and `xread` as the consumer uses them.
    """

    def __init__(self) -> None:
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.scans = 0
        self.read_counts: list[int] = []

    def create(self, topic: str) -> None:
        self.streams.setdefault(PREFIX + topic, [])

    def add(self, topic: str, ts: float, fields: dict[str, str], n: int = 0) -> None:
        entry = {**fields, "topic": topic}  # the node writes the topic into every entry
        self.streams.setdefault(PREFIX + topic, []).append((entry_id(ts, n), entry))

    def remove(self, topic: str) -> None:
        del self.streams[PREFIX + topic]

    async def scan_iter(self, match: str, count: int = 10) -> AsyncIterator[str]:
        self.scans += 1
        for key in list(self.streams):
            if key.startswith(match.rstrip("*")):
                yield key

    async def xrevrange(self, key: str, count: int) -> list[tuple[str, dict[str, str]]]:
        return list(reversed(self.streams.get(key, [])))[:count]

    async def xread(self, streams: dict[str, str], count: int, block: int) -> list[Any]:
        self.read_counts.append(count)

        def after(a: str, b: str) -> bool:
            return tuple(map(int, a.split("-"))) > tuple(map(int, b.split("-")))

        out = []
        for key, last in streams.items():
            fresh = [e for e in self.streams.get(key, []) if after(e[0], last)]
            if fresh:
                out.append([key, fresh[:count]])
        return out


# ------------------------------------------------------------------------------------ entries


def quote(inst: str, ts: float) -> dict[str, str]:
    return wire(
        "q",
        "QuoteTick",
        {
            "type": "QuoteTick",
            "instrument_id": inst,
            "bid_price": "100.0",
            "ask_price": "100.5",
            "bid_size": "1",
            "ask_size": "2",
            "ts_event": int(ts * 1e9),
        },
    )


def bar(inst: str, interval: str, ts: float) -> dict[str, str]:
    source = "EXTERNAL" if interval == "1-MINUTE" else "INTERNAL"
    body = {
        "type": "Bar",
        "bar_type": f"{inst}-{interval}-LAST-{source}",
        "open": "100",
        "high": "101",
        "low": "99",
        "close": "100.5",
        "volume": "3",
        "ts_event": int(ts * 1e9),
        "ts_init": int(ts * 1e9),
    }
    return wire("b", "Bar", body)


def ns(ts: float) -> int:
    return int(ts * 1e9)


class Trade:
    """
    One round trip of one strategy as the node writes it: two orders with a fill each on the order
    stream, a position opened and closed on the position stream. Every part can be left out
    (a trimmed stream).
    """

    def __init__(self, sid: str, n: int, ts: float, inst: str = ETH, pnl: str = "1.5") -> None:
        self.sid, self.inst, self.n, self.ts, self.pnl = sid, inst, n, ts, pnl
        self.pid = f"{inst}-{sid}"
        self.order_topic = f"events.order.{sid}"
        self.position_topic = f"events.position.{sid}"

    def _order(self, kind: str, k: int, ts: float, side: str, **extra: Any) -> dict[str, Any]:
        body = {
            "trader_id": "TRADER-001",
            "strategy_id": self.sid,
            "instrument_id": self.inst,
            "client_order_id": f"O-{self.sid}-{self.n}-{k}",
            "order_side": side,
            "order_type": "MARKET",
            "quantity": "2",
            "event_id": f"ev-{self.sid}-{self.n}-{k}-{kind}",
            "ts_event": ns(ts),
            "ts_init": ns(ts),
            **extra,
        }
        return {kind: body}

    def _fill(self, k: int, ts: float, side: str) -> dict[str, Any]:
        return self._order(
            "Filled",
            k,
            ts,
            side,
            trade_id=f"T-{self.sid}-{self.n}-{k}",
            last_qty="2",
            last_px="100",
            currency="USDT",
            position_id=self.pid,
            commission="0.05 USDT",
            account_id="BYBIT-PAPER-001",
        )

    def order_entries(self, *, opening: bool = True, closing: bool = True) -> list[Any]:
        out: list[tuple[float, dict[str, Any]]] = []
        if opening:
            out += [
                (self.ts, self._order("Initialized", 1, self.ts, "BUY")),
                (self.ts + 1, self._fill(1, self.ts + 1, "BUY")),
            ]
        if closing:
            out += [
                (self.ts + 9, self._order("Initialized", 2, self.ts + 9, "SELL")),
                (self.ts + 10, self._fill(2, self.ts + 10, "SELL")),
            ]
        return [
            (ts, wire(self.order_topic, "OrderEventAny", body), self.order_topic)
            for ts, body in out
        ]

    def position_entries(self, *, opening: bool = True, closing: bool = True) -> list[Any]:
        base = {
            "trader_id": "TRADER-001",
            "strategy_id": self.sid,
            "instrument_id": self.inst,
            "position_id": self.pid,
            "account_id": "BYBIT-PAPER-001",
            "opening_order_id": f"O-{self.sid}-{self.n}-1",
            "entry": "BUY",
            "currency": "USDT",
            "peak_quantity": "2",
            "avg_px_open": "100",
            "ts_init": ns(self.ts),
        }
        out: list[tuple[float, dict[str, Any]]] = []
        if opening:
            opened = {
                **base,
                "side": "LONG",
                "signed_qty": "2",
                "quantity": "2",
                "last_qty": "2",
                "last_px": "100",
                "realized_pnl": "-0.05 USDT",
                "event_id": f"ev-{self.sid}-{self.n}-popen",
                "ts_event": ns(self.ts + 1),
            }
            out.append((self.ts + 1, {"PositionOpened": opened}))
        if closing:
            closed = {
                **base,
                "closing_order_id": f"O-{self.sid}-{self.n}-2",
                "side": "FLAT",
                "signed_qty": "0",
                "quantity": "0",
                "last_qty": "2",
                "last_px": "101",
                "avg_px_close": "101",
                "realized_pnl": f"{self.pnl} USDT",
                "unrealized_pnl": "0 USDT",
                "event_id": f"ev-{self.sid}-{self.n}-pclose",
                "ts_opened": ns(self.ts + 1),
                "ts_closed": ns(self.ts + 10),
                "ts_event": ns(self.ts + 10),
            }
            out.append((self.ts + 10, {"PositionClosed": closed}))
        return [
            (ts, wire(self.position_topic, "PositionEvent", body), self.position_topic)
            for ts, body in out
        ]

    def put(self, streams: FakeStreams, **parts: bool) -> None:
        order_parts = {k: v for k, v in parts.items() if k in ("opening", "closing")}
        for ts, fields, topic in self.order_entries(**order_parts):
            streams.add(topic, ts, fields)
        for ts, fields, topic in self.position_entries(**order_parts):
            streams.add(topic, ts, fields)


def lab_world(streams: FakeStreams, *, coins: int = 15, strategies: int = 12) -> list[str]:
    """
    The streams of a lab like the live one (about 220 wanted ones, plus bars of a strategy that the
    dashboard does not want), every price and candle stream holding one entry.
    """
    topics = ["health:heartbeat", "events.account.BYBIT-PAPER-001"]
    t0 = RUN1 + 5
    wanted = []
    for i in range(coins):
        inst = f"COIN{i}USDT-LINEAR.BYBIT"
        symbol = f"BYBIT.COIN{i}USDT-LINEAR"
        for kind in ("quotes", "trades", "mark_prices", "index_prices", "funding_rates"):
            topic = f"data.{kind}.{symbol}"
            wanted.append(topic)
            streams.add(topic, t0, quote(inst, t0))
        for interval in INTERVALS:
            topic = f"data.bars.{inst}-{interval}-LAST-{'EXTERNAL' if interval == '1-MINUTE' else 'INTERNAL'}"
            wanted.append(topic)
            streams.add(topic, t0, bar(inst, interval, t0))
        streams.create(f"data.bars.{inst}-5-MINUTE-LAST-EXTERNAL")  # not wanted
    for topic in topics:
        wanted.append(topic)
        streams.create(topic)
    for n in range(strategies):
        for kind in ("events.order", "events.position", "data.SignalTlmab"):
            topic = f"{kind}.GraphStrategy-{n:03d}" if "events" in kind else f"{kind}{n:02d}"
            wanted.append(topic)
            streams.create(topic)
    return wanted


class FakeClock:
    """
    Stands in for the `time` module of the consumer: time moves only when the test says so.
    """

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def new_consumer(state: DashboardState | None = None, **cfg_over: Any) -> consumer.StreamConsumer:
    return consumer.StreamConsumer(
        cfg_with(**cfg_over), state or DashboardState(environment="demo")
    )


def discover(cons: consumer.StreamConsumer, streams: FakeStreams) -> None:
    run(cons._discover(streams))


def event_keys(cons: consumer.StreamConsumer) -> list[str]:
    return sorted(k for k in cons.last_ids if k[len(PREFIX) :].startswith("events."))


class TestDiscovery(unittest.TestCase):
    def test_a_lab_of_more_than_200_streams_is_followed_whole(self) -> None:
        streams = FakeStreams()
        wanted = lab_world(streams)
        self.assertGreater(len(wanted), 200)
        cons = new_consumer()
        discover(cons, streams)
        self.assertEqual(len(cons.last_ids), len(wanted))
        self.assertEqual(cons.state.stream_count, len(wanted))
        self.assertIsNone(cons.state.status(1.0)["streams_note"])
        self.assertEqual(cons.ignored, {})
        self.assertEqual(cons.state.stream_report.unused, 0)

    def test_the_live_defect_an_event_stream_that_appears_late_is_followed(self) -> None:
        # every place is taken by the data streams; then a strategy places its first order
        streams = FakeStreams()
        wanted = lab_world(streams)
        cons = new_consumer(max_streams=len(wanted))
        discover(cons, streams)
        self.assertEqual(len(cons.last_ids), len(wanted))
        trade = Trade("GraphStrategy-eth", 1, RUN1 + 20)
        trade.put(streams)
        discover(cons, streams)
        self.assertIn(PREFIX + trade.order_topic, cons.last_ids)
        self.assertIn(PREFIX + trade.position_topic, cons.last_ids)
        self.assertEqual(len(cons.last_ids), len(wanted))  # the limit still holds
        # two candle streams gave up their place, and the Monitor is told
        self.assertEqual(cons.streams_dropped, 2)
        self.assertEqual(sorted(cons.ignored.values()), ["candles", "candles"])
        note = cons.state.status(1.0)["streams_note"]
        self.assertEqual(note["ignored"]["candles"], 2)
        self.assertEqual(note["ignored"]["events"], 0)
        self.assertEqual(len(note["candles_off"]), 2)
        # the trade of the late strategy is in the state
        self.assertEqual(len(cons.state.history), 1)
        self.assertEqual(len([o for o in cons.state.orders.values() if o["status"] == "FILLED"]), 2)
        self.assertEqual(cons.rejected_errors, 0)

    def test_a_dropped_candle_series_keeps_its_candles_and_is_followed_again_when_a_place_frees(
        self,
    ) -> None:
        streams = FakeStreams()
        wanted = lab_world(streams)
        cons = new_consumer(max_streams=len(wanted))
        discover(cons, streams)
        trade = Trade("GraphStrategy-eth", 1, RUN1 + 20)
        trade.put(streams)
        discover(cons, streams)
        (first, second) = sorted(cons.ignored)
        series = sorted((inst, interval) for inst, interval in cons.state.stream_report.candles_off)
        self.assertEqual(len(series), 2)
        inst, interval = series[0]
        # what the stream delivered before it was let go is still served: it stays, it is not erased
        self.assertEqual(len(cons.state.candle_history(inst, interval)), 1)
        # the strategy stream goes away (a node reset): both places come back, no duplicate candle
        streams.remove(trade.order_topic)
        streams.remove(trade.position_topic)
        discover(cons, streams)
        self.assertEqual(cons.ignored, {})
        self.assertIn(first, cons.last_ids)
        self.assertIn(second, cons.last_ids)
        self.assertEqual(len(cons.state.candle_history(inst, interval)), 1)
        self.assertIsNone(cons.state.status(1.0)["streams_note"])

    def test_the_candles_given_up_are_those_of_coins_nobody_trades(self) -> None:
        streams = FakeStreams()
        wanted = lab_world(streams)
        cons = new_consumer(max_streams=len(wanted))
        # COIN0 is traded: a deployed strategy
        cons.state.set_strategy_labels(
            {
                "GraphStrategy-000": {
                    "name": "x",
                    "version": 1,
                    "instrument_id": "COIN0USDT-LINEAR.BYBIT",
                }
            }
        )
        discover(cons, streams)
        for n in range(1, 8):
            Trade(f"GraphStrategy-new{n}", n, RUN1 + 20 * n).put(streams)
        discover(cons, streams)
        gone = [k[len(PREFIX) :] for k in cons.ignored]
        self.assertEqual(len(gone), 14)  # 7 strategies, 2 streams each
        self.assertTrue(all(g.startswith("data.bars.") for g in gone))
        self.assertTrue(all("COIN0USDT" not in g for g in gone))
        self.assertTrue(
            all(g.endswith(("5-SECOND-LAST-INTERNAL", "10-SECOND-LAST-INTERNAL")) for g in gone)
        )

    def test_candle_streams_of_a_coin_with_no_price_stream_are_left_alone(self) -> None:
        streams = FakeStreams()
        lab_world(streams, coins=1, strategies=0)
        orphan = "data.bars.NOCARDUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"
        streams.add(orphan, RUN1, bar("NOCARDUSDT-LINEAR.BYBIT", "1-MINUTE", RUN1))
        cons = new_consumer()
        discover(cons, streams)
        self.assertNotIn(PREFIX + orphan, cons.last_ids)
        self.assertNotIn("NOCARDUSDT-LINEAR.BYBIT", cons.state.candles)
        self.assertEqual(cons.state.stream_report.unused, 1)
        self.assertEqual(cons.ignored, {})
        self.assertIsNone(cons.state.status(1.0)["streams_note"])  # nothing is lost

    def test_a_stream_that_leaves_redis_frees_its_place(self) -> None:
        streams = FakeStreams()
        lab_world(streams, coins=1, strategies=1)
        cons = new_consumer()
        discover(cons, streams)
        before = len(cons.last_ids)
        streams.remove("events.order.GraphStrategy-000")
        discover(cons, streams)
        self.assertEqual(len(cons.last_ids), before - 1)

    def test_a_full_total_ignores_an_event_stream_and_says_so_plainly(self) -> None:
        streams = FakeStreams()
        streams.create("health:heartbeat")
        streams.create("events.account.BYBIT-PAPER-001")
        for n in range(3):
            streams.create(f"events.order.GraphStrategy-{n:03d}")
        cons = new_consumer(max_streams=4)  # the heartbeat, the account and two order streams
        discover(cons, streams)
        self.assertEqual(len(event_keys(cons)), 3)
        self.assertEqual(list(cons.ignored.values()), ["events"])
        note = cons.state.status(1.0)["streams_note"]
        self.assertEqual(note["ignored"]["events"], 1)
        self.assertTrue(note["names"][0].startswith("events.order.GraphStrategy-"))
        body = cons.state.stream_report.health()
        self.assertEqual(body["streams_ignored"]["events"], 1)

    def test_more_event_and_telemetry_streams_than_their_shares_are_followed(self) -> None:
        # the streams of 75 strategy ids and 55 telemetry streams stay in Redis for a long time
        streams = FakeStreams()
        streams.create("health:heartbeat")
        for n in range(75):
            streams.create(f"events.order.GraphStrategy-{n:05d}")
            streams.create(f"events.position.GraphStrategy-{n:05d}")
        for n in range(55):
            streams.create(f"data.SignalTlm{n:04d}")
        cons = new_consumer()
        discover(cons, streams)
        self.assertEqual(len(cons.last_ids), 1 + 150 + 55)
        self.assertEqual(cons.ignored, {})
        self.assertIsNone(cons.state.status(1.0)["streams_note"])

    def test_a_node_reset_follows_the_event_streams_again(self) -> None:
        streams = FakeStreams()
        lab_world(streams, coins=1, strategies=2)
        state = DashboardState(environment="demo")
        cons = new_consumer(state)
        state.trading_epoch = EPOCH1
        discover(cons, streams)
        self.assertEqual(len(event_keys(cons)), 5)
        doc = json.dumps({"environment": "demo", "paper": True, "trading_epoch": EPOCH2})
        run(cons._poll_node_status(FakeRedisValue(doc)))
        self.assertEqual(event_keys(cons), [])
        discover(cons, streams)
        self.assertEqual(len(event_keys(cons)), 5)
        self.assertEqual(cons.ignored, {})

    def test_the_seed_depth_of_an_event_stream_holds_what_the_node_keeps(self) -> None:
        self.assertEqual(consumer.seed_count("events.order.S-1"), consumer.SEED_EVENTS)
        self.assertGreaterEqual(consumer.SEED_EVENTS, 1000)


class TestReadRound(unittest.TestCase):
    def test_the_entries_asked_per_stream_shrink_as_the_streams_grow(self) -> None:
        # the same answer size as with the old 200 streams (about 100,000 entries) at most
        counts = {}
        for n in (50, 200, 218, 640):
            streams = FakeStreams()
            for i in range(n):
                streams.create(f"data.quotes.BYBIT.C{i}USDT-LINEAR")
            cons = new_consumer(max_streams=1000)
            with mock.patch.object(
                consumer, "CLASS_LIMITS", {**consumer.CLASS_LIMITS, "prices": 1000}
            ):
                discover(cons, streams)
            self.assertEqual(len(cons.last_ids), n)
            run(cons._read(streams))
            counts[n] = streams.read_counts[-1]
        self.assertEqual(counts[50], consumer.XREAD_COUNT)
        self.assertEqual(counts[200], consumer.XREAD_COUNT)  # as before at the old limit
        self.assertLess(counts[640], counts[218])
        self.assertLessEqual(counts[640] * 640, consumer.XREAD_BURST)
        self.assertGreaterEqual(counts[640], 50)


class TestLogging(unittest.TestCase):
    def crowded(self, orders: int = 6) -> tuple[consumer.StreamConsumer, FakeStreams]:
        """
        The heartbeat, the account and `orders` order streams with room for the first two of them.
        """
        streams = FakeStreams()
        streams.create("health:heartbeat")
        streams.create("events.account.BYBIT-PAPER-001")
        for n in range(orders):
            streams.create(f"events.order.GraphStrategy-{n:03d}")
        return new_consumer(max_streams=4), streams

    def test_an_ignored_stream_is_named_once_and_then_summarised_now_and_then(self) -> None:
        cons, streams = self.crowded()
        clock = FakeClock()
        with (
            mock.patch.object(consumer, "time", clock),
            self.assertLogs("dashboard.consumer", "WARNING") as logs,
        ):
            for _ in range(125):  # a little over ten minutes of discovery passes, 5 s apart
                discover(cons, streams)
                clock.now += 5.0
        lines = [r.getMessage() for r in logs.records]
        # 4 streams are ignored: named once each, and one summary after the interval, nothing else
        named = [x for x in lines if "not following" in x]
        summary = [x for x in lines if "still reached" in x]
        self.assertEqual(len(named), 4, lines)
        self.assertEqual(len(summary), 1, lines)
        self.assertIn("4 streams", summary[0])
        self.assertIn("events 4", summary[0])
        self.assertEqual(len(lines), 5)
        # the line names the bound that was hit: the total
        self.assertIn("(4 streams in all)", named[0])
        self.assertNotIn("of each kind", named[0])

    def test_the_old_message_every_five_seconds_is_gone(self) -> None:
        cons, streams = self.crowded()
        with self.assertLogs("dashboard.consumer", "WARNING") as logs:
            for _ in range(50):
                discover(cons, streams)
        self.assertLessEqual(len(logs.records), 4)

    def test_a_stream_that_is_followed_after_all_is_reported_as_no_longer_ignored(self) -> None:
        cons, streams = self.crowded()
        discover(cons, streams)
        self.assertEqual(len(cons.ignored), 4)
        cons.cfg = cfg_with()  # the limit is back to normal
        with self.assertLogs("dashboard.consumer", "INFO") as logs:
            discover(cons, streams)
        self.assertEqual(cons.ignored, {})
        self.assertEqual(len([r for r in logs.records if "no longer ignored" in r.getMessage()]), 4)

    def test_a_flood_of_new_ignored_streams_is_one_line_after_the_first_ten(self) -> None:
        cons, streams = self.crowded(orders=40)
        with self.assertLogs("dashboard.consumer", "WARNING") as logs:
            discover(cons, streams)
        self.assertEqual(len(logs.records), consumer.IGNORED_LOG_FIRST + 1)
        self.assertEqual(len(cons.state.stream_report.names), 10)  # bounded


def snapshot_figures(state: DashboardState) -> dict[str, Any]:
    """
    What the Monitor's blocks show of the trades (without anything that depends on the clock).
    """
    table = state.pnl_table(NOW + 5000)
    return {
        "orders": sorted(
            (o["client_order_id"], o["status"], o["filled_qty"], o["avg_px"])
            for o in state.orders.values()
        ),
        "history": [
            {k: v for k, v in row.items() if k not in ("stamp", "seq", "rev")}
            for row in state.history.stamp(state.history.newest(100))
        ],
        "positions": sorted(state.positions),
        "pnl": {
            "strategies": [
                {k: v for k, v in r.items() if k not in ("first_seen", "last_seen", "since")}
                for r in table["strategies"]
            ],
            "session": table["session"],
        },
        "events": sorted((e["event"], e["order_id"], e["strategy_id"]) for e in state.events),
    }


def ledger_figures(rig: Any) -> list[tuple[Any, ...]]:
    return sorted(
        (
            e["strategy_id"],
            e["fills"],
            e["trades"],
            e["wins"],
            json.dumps(e["currencies"], sort_keys=True),
        )
        for e in entries(rig)
    )


def follow_in_time(
    streams: FakeStreams, trades: list[Trade], prepare: Any = None
) -> tuple[Any, consumer.StreamConsumer]:
    """
    The streams exist (empty) when the dashboard starts; the entries arrive as they are written.
    """
    rig = make_rig()
    if prepare is not None:
        prepare(rig)
    cons = consumer.StreamConsumer(cfg_with(), rig.state)
    for trade in trades:
        streams.create(trade.order_topic)
        streams.create(trade.position_topic)
    discover(cons, streams)
    merged: list[tuple[float, str, dict[str, str]]] = []
    for trade in trades:
        for ts, fields, topic in [*trade.order_entries(), *trade.position_entries()]:
            merged.append((ts, topic, fields))
    for ts, topic, fields in sorted(merged, key=lambda x: x[0]):
        streams.add(topic, ts, fields)
        run(cons._read(streams))
    return rig, cons


def follow_late(streams: FakeStreams, prepare: Any = None) -> tuple[Any, consumer.StreamConsumer]:
    """
    The dashboard starts (or gets the place) after the node wrote everything: the entries still in the
    streams are read when the stream is first followed.
    """
    rig = make_rig()
    if prepare is not None:
        prepare(rig)
    cons = consumer.StreamConsumer(cfg_with(), rig.state)
    discover(cons, streams)
    return rig, cons


class TestLateEvents(unittest.TestCase):
    SIDS = ("GraphStrategy-eth", "GraphStrategy-zec")

    def labels(self, rig: Any) -> None:
        labelled(
            rig,
            {
                self.SIDS[0]: label("dep-eth", "ETH Trend", 3, ETH),
                self.SIDS[1]: label("dep-zec", "ZEC Trend", 5, ZEC),
            },
            NOW,
        )

    def trades(self) -> list[Trade]:
        return [
            Trade(self.SIDS[0], 1, RUN1 + 20, ETH, "1.5"),
            Trade(self.SIDS[1], 1, RUN1 + 40, ZEC, "-0.7"),
            Trade(self.SIDS[0], 2, RUN1 + 80, ETH, "2.25"),
        ]

    def stop_both(self, rig: Any) -> None:
        labelled(rig, {}, NOW + 100)
        labelled(rig, {}, NOW + 130)

    def test_followed_in_time_or_late_the_figures_are_the_same(self) -> None:
        trades = self.trades()
        timely = FakeStreams()
        rig_a, cons_a = follow_in_time(timely, trades)
        late = FakeStreams()
        for trade in trades:
            trade.put(late)
        rig_b, cons_b = follow_late(late)
        for rig in (rig_a, rig_b):
            rig.flush()
        a, b = snapshot_figures(rig_a.state), snapshot_figures(rig_b.state)
        self.assertEqual(len(a["history"]), 3)
        self.assertEqual(a["history"], b["history"])
        self.assertEqual(a["orders"], b["orders"])
        self.assertEqual(a["pnl"], b["pnl"])
        self.assertEqual(a["events"], b["events"])
        self.assertEqual(
            [r["fees"] for r in a["history"]], [{"amount": "0.10", "currency": "USDT"}] * 3
        )
        # the journal got the same records, once each
        sid_a = rig_a.journal.current.meta["sid"]
        sid_b = rig_b.journal.current.meta["sid"]
        self.assertEqual(
            sorted(json.dumps(r, sort_keys=True) for r in rig_a.records(sid_a)),
            sorted(json.dumps(r, sort_keys=True) for r in rig_b.records(sid_b)),
        )

    def test_the_ledger_has_the_trades_of_a_stream_that_was_followed_late(self) -> None:
        trades = self.trades()
        late = FakeStreams()
        for trade in trades:
            trade.put(late)
        rig, cons = follow_late(late, self.labels)
        self.stop_both(rig)
        timely = FakeStreams()
        rig_a, _ = follow_in_time(timely, trades, self.labels)
        self.stop_both(rig_a)
        self.assertEqual(ledger_figures(rig), ledger_figures(rig_a))
        by_sid = {row[0]: row for row in ledger_figures(rig)}
        self.assertEqual(by_sid[self.SIDS[0]][1:3], (4, 2))  # 4 fills, 2 trades
        self.assertEqual(by_sid[self.SIDS[1]][1:3], (2, 1))

    def test_a_restart_over_the_same_entries_counts_nothing_twice(self) -> None:
        trades = self.trades()
        streams = FakeStreams()
        for trade in trades:
            trade.put(streams)
        rig, cons = follow_late(streams, self.labels)
        rig.flush()
        once = snapshot_figures(rig.state)
        sid = rig.journal.current.meta["sid"]
        records = [json.dumps(r, sort_keys=True) for r in rig.records(sid)]
        # the same streams are read again (a second consumer on the same state, a reset of the
        # followed streams, a stream that is followed anew): every event id is known
        again = consumer.StreamConsumer(cfg_with(), rig.state)
        discover(again, streams)
        cons.last_ids.clear()
        discover(cons, streams)
        rig.flush()
        self.assertEqual(snapshot_figures(rig.state), once)
        self.assertEqual([json.dumps(r, sort_keys=True) for r in rig.records(sid)], records)
        self.stop_both(rig)
        self.assertEqual(sum(row[2] for row in ledger_figures(rig)), 3)
        self.assertEqual(rig.state.history_step_failures, 0)
        self.assertEqual((cons.rejected_errors, again.rejected_errors), (0, 0))

    def test_only_the_closing_events_left_build_a_row_and_raise_nothing(self) -> None:
        # the node trimmed the opening events: the order stream holds the closing order only, the
        # position stream the close
        streams = FakeStreams()
        trade = Trade(self.SIDS[0], 1, RUN1 + 20, ETH, "3.5")
        trade.put(streams, opening=False)
        rig, cons = follow_late(streams)
        self.assertEqual(cons.rejected_errors, 0)
        self.assertEqual(rig.state.history_step_failures, 0)
        (row,) = rig.state.history.stamp(rig.state.history.newest(10))
        self.assertEqual(row["instrument_id"], ETH)
        self.assertEqual(row["strategy_id"], self.SIDS[0])
        self.assertEqual(row["side"], "LONG")  # from the entry order side of the close
        self.assertEqual(row["realized_pnl"], {"amount": "3.5", "currency": "USDT"})
        self.assertEqual(row["quantity"], "2")
        self.assertEqual(row["avg_px_open"], "100")
        self.assertEqual(row["avg_px_close"], "101")
        # the remaining fill is only the closing one: the fees of the whole trade are not certain
        self.assertIsNone(row["fees"])
        table = rig.state.pnl_table(NOW + 5000)
        (pnl_row,) = table["strategies"]
        self.assertEqual(pnl_row["trades"], 1)
        self.assertEqual(table["session"]["currencies"]["USDT"]["realized"], "3.5000")

    def test_only_a_close_without_any_order_stream_is_applied_once(self) -> None:
        streams = FakeStreams()
        trade = Trade(self.SIDS[0], 1, RUN1 + 20, ETH, "3.5")
        for ts, fields, topic in trade.position_entries(opening=False):
            streams.add(topic, ts, fields)
        rig, cons = follow_late(streams)
        discover(cons, streams)
        cons.last_ids.clear()
        discover(cons, streams)  # followed anew: the close is known
        self.assertEqual(len(rig.state.history), 1)
        self.assertEqual(rig.state.pnl_table(NOW + 5000)["session"]["trades"], 1)
        self.assertEqual((cons.rejected_errors, rig.state.history_step_failures), (0, 0))

    def test_a_close_that_arrives_before_its_orders_gets_the_fees_that_are_certain(self) -> None:
        # only the position stream was followed first; the order stream joins later
        streams = FakeStreams()
        trade = Trade(self.SIDS[0], 1, RUN1 + 20, ETH, "1.5")
        trade.put(streams)
        rig = make_rig()
        cons = consumer.StreamConsumer(cfg_with(), rig.state)
        key = PREFIX + trade.position_topic
        run(cons._seed(streams, key, trade.position_topic))
        (early,) = rig.state.history.stamp(rig.state.history.newest(10))
        self.assertIsNone(early["fees"])
        run(cons._seed(streams, PREFIX + trade.order_topic, trade.order_topic))
        self.assertEqual(len(rig.state.history), 1)  # still one row
        self.assertEqual((cons.rejected_errors, rig.state.history_step_failures), (0, 0))
        self.assertEqual(len([o for o in rig.state.orders.values() if o["status"] == "FILLED"]), 2)

    def test_the_old_events_of_a_strategy_are_not_lost_to_the_seed_depth(self) -> None:
        streams = FakeStreams()
        trades = [Trade(self.SIDS[0], n, RUN1 + 20 + 20 * n, ETH, "1") for n in range(1, 120)]
        for trade in trades:
            trade.put(streams)
        rig, cons = follow_late(streams)
        # 119 trades, 4 order entries each: more than the 200 the seed once read
        self.assertEqual(len(rig.state.history), 119)
        self.assertEqual(rig.state.pnl_table(NOW + 99999)["session"]["trades"], 119)


if __name__ == "__main__":
    unittest.main()
