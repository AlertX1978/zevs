"""
Tests for the Monitor candle streams (Patch 1.1c): the parser, the bounded per-interval buffers
in the state, the discovery rules of the consumer and the `/api/candles` endpoint.

`fixtures/live_candles.json` holds invented entries in the format of the node's
`data.bars.*` Redis streams: 1-second, 5/10/15/30-second and 1-minute candles of BTCUSDT-LINEAR,
plus 5-second and 1-minute candles of ETHUSDT-LINEAR.

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`

"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any

from dashboard import consumer, parser
from dashboard.config import CANDLE_INTERVALS, load_config
from dashboard.state import DashboardState

FIXTURES = Path(__file__).parent / "fixtures"
BTC = "BTCUSDT-LINEAR.BYBIT"
ETH = "ETHUSDT-LINEAR.BYBIT"
PREFIX = "trader-TRADER-001:stream:"


def load() -> list[dict[str, Any]]:
    return json.loads((FIXTURES / "live_candles.json").read_text(encoding="utf-8"))


def series(stream_suffix: str) -> list[dict[str, Any]]:
    return [e for e in load() if e["stream"].endswith(stream_suffix)]


def bar(
    t: int, interval: str = "5-SECOND", instrument: str = BTC, price: float = 100.0
) -> dict[str, Any]:
    """
    A parsed bar event whose candle opens at `t`.
    """
    return {
        "kind": "bar",
        "instrument_id": instrument,
        "interval": interval,
        "open_s": t,
        "open": price,
        "high": price + 1,
        "low": price - 1,
        "close": price + 0.5,
        "volume": 2.0,
        "ts_event": (t + 5) * 1_000_000_000,
    }


class TestParseRealCandles(unittest.TestCase):
    def test_every_fixture_entry_parses(self) -> None:
        entries = load()
        self.assertEqual(len(entries), 32)
        for entry in entries:
            with self.subTest(id=entry["id"], stream=entry["stream"]):
                event = parser.parse_entry(entry["fields"])
                self.assertIsNotNone(event)
                assert event is not None
                self.assertEqual(event["kind"], "bar")
                self.assertLessEqual(event["low"], min(event["open"], event["close"]))
                self.assertGreaterEqual(event["high"], max(event["open"], event["close"]))
                self.assertGreaterEqual(event["volume"], 0)

    def test_all_six_intervals_are_covered_by_the_capture(self) -> None:
        seen = {parser.parse_entry(e["fields"])["interval"] for e in load()}  # type: ignore[index]
        self.assertEqual(seen, set(CANDLE_INTERVALS))

    def test_open_time_is_close_time_minus_the_interval(self) -> None:
        # ts_event is the CLOSE of the candle (same convention as the recorder and the backtester)
        entry = series("data.bars.BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL")[0]
        event = parser.parse_entry(entry["fields"])
        assert event is not None
        self.assertEqual(event["ts_event"], 1768577760000000000)
        self.assertEqual(event["open_s"], 1768577700)
        self.assertEqual(event["interval"], "1-MINUTE")
        self.assertEqual(event["instrument_id"], BTC)
        self.assertEqual(
            (event["open"], event["close"], event["volume"]), (50000.0, 50033.9, 7.002)
        )

    def test_one_second_candle(self) -> None:
        entry = series("data.bars.BTCUSDT-LINEAR.BYBIT-1-SECOND-LAST-INTERNAL")[-1]
        event = parser.parse_entry(entry["fields"])
        assert event is not None
        self.assertEqual(event["interval"], "1-SECOND")
        self.assertEqual(event["open_s"], event["ts_event"] // 1_000_000_000 - 1)

    def test_consecutive_candles_are_contiguous(self) -> None:
        for suffix, step in (
            ("BTCUSDT-LINEAR.BYBIT-5-SECOND-LAST-INTERNAL", 5),
            ("BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL", 60),
        ):
            times = [parser.parse_entry(e["fields"])["open_s"] for e in series(suffix)]  # type: ignore[index]
            self.assertEqual([b - a for a, b in zip(times, times[1:], strict=False)], [step] * 3)


class TestParseRejections(unittest.TestCase):
    def fields(self, **changes: Any) -> dict[str, str]:
        base = dict(series("BTCUSDT-LINEAR.BYBIT-5-SECOND-LAST-INTERNAL")[0]["fields"])
        payload = json.loads(base["payload"])
        payload.update(changes.pop("payload", {}))
        base["payload"] = json.dumps(payload)
        base.update(changes)
        return base

    def test_baseline_parses(self) -> None:
        self.assertIsNotNone(parser.parse_entry(self.fields()))

    def test_bad_values_are_dropped(self) -> None:
        for name, change in {
            "nan": {"close": "NaN"},
            "missing open": {"open": None},
            "inverted range": {"high": "1.00", "low": "2.00"},
            "negative volume": {"volume": "-1"},
            "zero price": {"low": "0"},
            "no time": {"ts_event": None},
            "text": {"high": "abc"},
            "overflow open": {"open": "1e400"},
            "overflow high": {"high": "1e400"},
            "overflow volume": {"volume": "1e400"},
        }.items():
            with self.subTest(name):
                self.assertIsNone(parser.parse_entry(self.fields(payload=change)))

    def test_bar_type_must_match_the_topic(self) -> None:
        other = "ETHUSDT-LINEAR.BYBIT-5-SECOND-LAST-INTERNAL"
        self.assertIsNone(parser.parse_entry(self.fields(payload={"bar_type": other})))

    def test_unsupported_series_are_not_wanted(self) -> None:
        for bar_type in (
            f"{BTC}-5-MINUTE-LAST-EXTERNAL",  # a strategy's own interval
            f"{BTC}-1-MINUTE-LAST-INTERNAL",  # wrong source for the interval
            f"{BTC}-7-SECOND-LAST-INTERNAL",
            f"{BTC}-5-SECOND-LAST-EXTERNAL",
            f"{BTC}-5-SECOND-BID-INTERNAL",
            "BTCUSDT-OPTION.BYBIT-5-SECOND-LAST-INTERNAL",
            f"../{BTC}-5-SECOND-LAST-INTERNAL",
        ):
            with self.subTest(bar_type):
                self.assertFalse(parser.topic_wanted(f"data.bars.{bar_type}"))
        self.assertTrue(parser.topic_wanted(f"data.bars.{BTC}-30-SECOND-LAST-INTERNAL"))

    def test_other_payload_kinds_still_parse(self) -> None:
        quotes = json.loads((FIXTURES / "live_samples.json").read_text(encoding="utf-8"))
        first = next(e for e in quotes if e["fields"]["type"] == "QuoteTick")
        self.assertEqual(parser.parse_entry(first["fields"])["kind"], "quote")  # type: ignore[index]

    def test_garbage_never_raises(self) -> None:
        topic = f"data.bars.{BTC}-5-SECOND-LAST-INTERNAL"
        for payload in ("", "null", "[1]", "{", '{"bar_type": 5}', '"x"'):
            with self.subTest(payload):
                fields = {"topic": topic, "type": "Bar", "payload": payload, "encoding": "Json"}
                self.assertIsNone(parser.parse_entry(fields))


class TestCandleBuffers(unittest.TestCase):
    def state(self, **kw: Any) -> DashboardState:
        return DashboardState(**kw)

    def feed_real(self, state: DashboardState, *, seeded: bool = True) -> None:
        for entry in load():
            event = parser.parse_entry(entry["fields"])
            assert event is not None
            state.apply(event, now=2_000_000_000.0, seeded=seeded)

    def test_real_candles_fill_separate_series(self) -> None:
        state = self.state()
        self.feed_real(state)
        self.assertEqual(set(state.candles), {BTC, ETH})
        self.assertEqual(set(state.candles[BTC]), set(CANDLE_INTERVALS))
        self.assertEqual(set(state.candles[ETH]), {"5-SECOND", "1-MINUTE"})
        for by_interval in state.candles.values():
            for interval, buffer in by_interval.items():
                self.assertEqual(len(buffer), 4, interval)
        five = state.candle_history(BTC, "5-SECOND")
        self.assertEqual(len(five), 4)
        self.assertEqual([c[0] for c in five], sorted(c[0] for c in five))
        self.assertTrue(all(len(c) == 6 for c in five))
        # a series never contains the candles of another interval or instrument
        self.assertEqual({c[0] % 5 for c in five}, {0})
        self.assertTrue(all(c[0] % 60 == 0 for c in state.candle_history(BTC, "1-MINUTE")))

    def test_candles_never_create_a_monitor_card(self) -> None:
        state = self.state()
        self.feed_real(state)
        self.assertEqual(state.instruments, {})
        self.assertEqual(state.snapshot(2.0)["instruments"], {})

    def test_one_second_series_is_live_in_memory_only(self) -> None:
        state = self.state()
        self.feed_real(state)
        self.assertEqual(len(state.candle_history(BTC, "1-SECOND")), 4)
        # nothing writes candles anywhere: the state has no persistence hooks
        self.assertFalse(any(hasattr(state, n) for n in ("save", "persist", "store", "write")))

    def test_buffer_is_bounded_and_evicts_the_oldest(self) -> None:
        state = self.state(candle_buffer=10)
        for i in range(25):
            state.apply(bar(1000 + 5 * i), now=2_000_000_000.0)
        history = state.candle_history(BTC, "5-SECOND")
        self.assertEqual(len(history), 10)
        self.assertEqual(history[0][0], 1000 + 5 * 15)
        self.assertEqual(history[-1][0], 1000 + 5 * 24)

    def test_intervals_have_independent_buffers(self) -> None:
        state = self.state(candle_buffer=10)
        for i in range(25):
            state.apply(bar(1000 + 5 * i, "5-SECOND"), now=2_000_000_000.0)
        state.apply(bar(1000, "10-SECOND"), now=2_000_000_000.0)
        self.assertEqual(len(state.candle_history(BTC, "5-SECOND")), 10)
        self.assertEqual(len(state.candle_history(BTC, "10-SECOND")), 1)
        self.assertEqual(state.candle_history(BTC, "30-SECOND"), [])

    def test_limit_returns_the_newest(self) -> None:
        state = self.state()
        for i in range(30):
            state.apply(bar(1000 + 5 * i), now=2_000_000_000.0)
        last = state.candle_history(BTC, "5-SECOND", 3)
        self.assertEqual([c[0] for c in last], [1135, 1140, 1145])

    def test_same_open_time_replaces_in_place(self) -> None:
        state = self.state()
        state.apply(bar(1000, price=100), now=2_000_000_000.0)
        state.apply(bar(1005, price=101), now=2_000_000_000.0)
        state.apply(bar(1005, price=105), now=2_000_000_000.0)  # re-delivered / corrected candle
        history = state.candle_history(BTC, "5-SECOND")
        self.assertEqual([c[0] for c in history], [1000, 1005])
        self.assertEqual(history[-1][1], 105)

    def test_out_of_order_candles_are_ignored_unless_a_replacement(self) -> None:
        state = self.state()
        for t in (1000, 1005, 1010):
            state.apply(bar(t), now=2_000_000_000.0)
        state.apply(bar(990), now=2_000_000_000.0)  # older than everything: dropped
        state.apply(bar(1002), now=2_000_000_000.0)  # between two candles: dropped
        state.apply(bar(1005, price=200), now=2_000_000_000.0)  # replaces the middle one
        history = state.candle_history(BTC, "5-SECOND")
        self.assertEqual([c[0] for c in history], [1000, 1005, 1010])
        self.assertEqual(history[1][1], 200)

    def test_instrument_count_is_bounded(self) -> None:
        state = self.state(max_instruments=2)
        for name in ("AAAUSDT", "BBBUSDT", "CCCUSDT"):
            state.apply(bar(1000, instrument=f"{name}-LINEAR.BYBIT"), now=2_000_000_000.0)
        self.assertEqual(len(state.candles), 2)
        self.assertEqual(state.candle_history("CCCUSDT-LINEAR.BYBIT", "5-SECOND"), [])

    def test_live_candles_are_queued_once_for_the_next_flush(self) -> None:
        state = self.state()
        state.flush(1.0, force=True)
        state.apply(bar(1000), now=2_000_000_000.0)
        state.apply(bar(1005, "1-SECOND"), now=2_000_000_000.0)
        self.assertTrue(state.has_changes())
        update = state.flush(2.0)
        assert update is not None
        pending = update["candles"]
        self.assertEqual([c[0] for c in pending[BTC]["5-SECOND"]], [1000])
        self.assertEqual([c[0] for c in pending[BTC]["1-SECOND"]], [1005])
        again = state.flush(3.0, force=True)
        assert again is not None
        self.assertEqual(again["candles"], {})
        json.dumps(update)  # serialisable as is

    def test_seeded_history_is_not_queued(self) -> None:
        state = self.state()
        state.flush(1.0, force=True)
        self.feed_real(state, seeded=True)
        update = state.flush(2.0, force=True)
        assert update is not None
        self.assertEqual(update["candles"], {})
        self.assertEqual(len(state.candle_history(BTC, "5-SECOND")), 4)

    def test_pending_queue_is_bounded_when_no_flush_happens(self) -> None:
        state = self.state(candle_buffer=10)
        for i in range(100):
            state.apply(bar(1000 + 5 * i), now=2_000_000_000.0)
        self.assertEqual(len(state._new_candles[BTC]["5-SECOND"]), 10)

    def test_future_dated_candle_is_rejected_and_real_ones_still_append(self) -> None:
        state = self.state()
        state.apply(bar(10**30), now=1000.0)
        self.assertEqual(state.candle_history(BTC, "5-SECOND"), [])
        state.apply(bar(990), now=1000.0)
        state.apply(bar(995), now=1000.0)
        self.assertEqual([c[0] for c in state.candle_history(BTC, "5-SECOND")], [990, 995])

    def test_config_buffer_is_clamped(self) -> None:
        self.assertEqual(load_config({"DASHBOARD_CANDLE_BUFFER": "999999"}).candle_buffer, 5000)

    def test_trading_reset_keeps_candles(self) -> None:
        state = self.state()
        state.apply(bar(1000), now=2_000_000_000.0)
        state.reset_trading()
        self.assertEqual(len(state.candle_history(BTC, "5-SECOND")), 1)

    def test_candles_count_as_node_activity(self) -> None:
        state = self.state()
        state.apply(bar(1000), now=50.0)
        self.assertEqual(state.node_age(51.0), 1.0)


class FakeStream:
    """
    A tiny stand-in for the Redis client: what `_seed` reads.
    """

    def __init__(self, entries: list[tuple[str, dict[str, str]]]) -> None:
        self.entries = entries
        self.counts: list[int] = []

    async def xrevrange(self, key: str, count: int) -> list[tuple[str, dict[str, str]]]:
        self.counts.append(count)
        return list(reversed(self.entries))[:count]


class TestConsumerRules(unittest.IsolatedAsyncioTestCase):
    def test_seed_count_for_candle_streams(self) -> None:
        topic = f"data.bars.{BTC}-1-SECOND-LAST-INTERNAL"
        self.assertEqual(consumer.seed_count(topic), 1500)
        self.assertEqual(consumer.seed_count(topic, 300), 300)
        self.assertEqual(consumer.seed_count(f"data.quotes.{BTC}"), consumer.SEED_QUOTES)

    def test_candles_are_discovered_after_prices_and_events(self) -> None:
        topics = [
            f"data.bars.{BTC}-5-SECOND-LAST-INTERNAL",
            f"data.quotes.BYBIT.{BTC}",
            f"events.order.{BTC}",
            "health:heartbeat",
        ]
        ordered = sorted(topics, key=lambda t: consumer.stream_priority(t, t))
        self.assertEqual(ordered[0], "health:heartbeat")
        self.assertEqual(ordered[-1], topics[0])

    def test_config_candle_buffer(self) -> None:
        self.assertEqual(load_config({}).candle_buffer, 1500)
        self.assertEqual(load_config({"DASHBOARD_CANDLE_BUFFER": "200"}).candle_buffer, 200)

    async def test_seed_fills_the_buffer_and_queues_nothing(self) -> None:
        entries = [
            (e["id"], e["fields"]) for e in series("BTCUSDT-LINEAR.BYBIT-5-SECOND-LAST-INTERNAL")
        ]
        cfg = load_config({"DASHBOARD_CANDLE_BUFFER": "10"})
        state = DashboardState(candle_buffer=3)
        cons = consumer.StreamConsumer(cfg, state)
        fake = FakeStream(entries)
        key = PREFIX + f"data.bars.{BTC}-5-SECOND-LAST-INTERNAL"
        await cons._seed(fake, key, key[len(PREFIX) :])
        self.assertEqual(fake.counts, [10])
        self.assertEqual(len(state.candle_history(BTC, "5-SECOND")), 3)  # the buffer bound wins
        self.assertEqual(state._new_candles, {})
        self.assertEqual(cons.last_ids[key], entries[-1][0])


try:
    from fastapi.testclient import TestClient

    from dashboard.app import create_app

    HAVE_APP = True
except (
    ImportError,
    RuntimeError,
):  # no web stack or no httpx (the runtime image): the host run covers it
    HAVE_APP = False


@unittest.skipUnless(HAVE_APP, "fastapi/redis not installed")
class TestCandlesEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        self.app = create_app(load_config({"DASHBOARD_CANDLE_BUFFER": "50"}), start_consumer=False)
        state: DashboardState = self.app.state.dashboard
        for entry in load():
            event = parser.parse_entry(entry["fields"])
            assert event is not None
            state.apply(event, now=2_000_000_000.0, seeded=True)
        self.client = TestClient(self.app, base_url="http://localhost")
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def get(self, **params: str) -> Any:
        return self.client.get("/api/candles", params=params)

    def test_returns_the_buffer(self) -> None:
        r = self.get(instrument_id=BTC, interval="5-SECOND")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual((body["instrument_id"], body["interval"]), (BTC, "5-SECOND"))
        self.assertEqual(len(body["candles"]), 4)
        self.assertEqual(len(body["candles"][0]), 6)

    def test_every_interval_including_live_one_second(self) -> None:
        for interval in CANDLE_INTERVALS:
            with self.subTest(interval):
                body = self.get(instrument_id=BTC, interval=interval).json()
                self.assertEqual(len(body["candles"]), 4)

    def test_limit(self) -> None:
        r = self.get(instrument_id=BTC, interval="5-SECOND", limit="2")
        self.assertEqual(len(r.json()["candles"]), 2)

    def test_unknown_series_is_empty(self) -> None:
        r = self.get(instrument_id="SOLUSDT-LINEAR.BYBIT", interval="5-SECOND")
        self.assertEqual((r.status_code, r.json()["candles"]), (200, []))

    def test_bad_input_is_422(self) -> None:
        for params in (
            {},
            {"instrument_id": BTC},
            {"instrument_id": BTC, "interval": "2-SECOND"},
            {"instrument_id": BTC, "interval": "5-MINUTE"},
            {"instrument_id": "btcusdt", "interval": "5-SECOND"},
            {"instrument_id": "../etc", "interval": "5-SECOND"},
            {"instrument_id": BTC, "interval": "5-SECOND", "limit": "0"},
            {"instrument_id": BTC, "interval": "5-SECOND", "limit": "51"},
            {"instrument_id": BTC, "interval": "5-SECOND", "limit": "-1"},
            {"instrument_id": BTC, "interval": "5-SECOND", "limit": "abc"},
        ):
            with self.subTest(params):
                r = self.get(**params)
                self.assertEqual(r.status_code, 422)
                self.assertEqual(r.json()["error"], "bad_request")

    def test_read_only_and_host_guarded(self) -> None:
        self.assertEqual(self.client.post("/api/candles").status_code, 405)
        bad = self.client.get(
            "/api/candles",
            params={"instrument_id": BTC, "interval": "5-SECOND"},
            headers={"Host": "evil.example"},
        )
        self.assertEqual(bad.status_code, 400)

    def test_snapshot_stays_light(self) -> None:
        snap = self.client.get("/api/state").json()
        self.assertNotIn("candles", snap)


if __name__ == "__main__":
    unittest.main()
