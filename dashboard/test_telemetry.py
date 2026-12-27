"""
Tests for the strategy telemetry (Patch 4.2 + 4.3): the parser, the bounded in-memory book, the
state integration, the stream discovery rules and the read-only `/api/telemetry/*` endpoints.

`fixtures/live_telemetry.json` holds REAL stream entries: a compiled strategy (compiler v25, the
`trail_with_stops` golden over the fixture bars, slot `ab12`) published its telemetry with
`publish_signal` on a real rc9 `LiveNode` whose message bus streams into a real Redis; the entries are
what `XRANGE trader-TRADER-001:stream:data.SignalTlmab12` returned.

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`

"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any

from dashboard import consumer, parser, telemetry
from dashboard.config import load_config
from dashboard.state import DashboardState
from dashboard.telemetry import TelemetryBook, parse_telemetry

FIXTURES = Path(__file__).parent / "fixtures"
SID = "GraphStrategy-ab12"
NOW = 1_800_000_000.0


def entries() -> list[dict[str, Any]]:
    return json.loads((FIXTURES / "live_telemetry.json").read_text(encoding="utf-8"))


def parsed() -> list[dict[str, Any]]:
    out = []
    for entry in entries():
        event = parser.parse_entry(entry["fields"])
        assert event is not None, entry["id"]
        out.append(event["msg"])
    return out


def meta(rows: int = 3, strategy: str = SID) -> dict[str, Any]:
    blocks = [
        {"k": f"{i}.value", "c": "ind", "l": f"EMA ({i})", "n": "ema", "p": "price", "o": []}
        for i in range(rows)
    ]
    blocks.append(
        {
            "k": "9.out",
            "c": "cond",
            "l": "Crosses above",
            "n": "crosses_above",
            "p": "osc",
            "o": [["a", "0.value"], ["b", "1.value"]],
        }
    )
    return {
        "v": 1,
        "k": "meta",
        "s": strategy,
        "i": "BTCUSDT-LINEAR.BYBIT",
        "m": "abcd1234",
        "cv": 25,
        "bs": 60,
        "b": blocks,
        "a": [{"x": 0, "n": "market_buy", "l": "Market buy", "o": [["when", "9.out"]]}],
    }


def bar(t: float, cond: Any = False, fired: list[int] | None = None, strategy: str = SID) -> dict:
    return {
        "v": 1,
        "k": "bar",
        "s": strategy,
        "i": "BTCUSDT-LINEAR.BYBIT",
        "m": "abcd1234",
        "t": t,
        "n": int(t) // 60,
        "c": 100.0 + t % 7,
        "x": {"0.value": 100.0 + t % 5, "1.value": 99.5, "2.value": 98.0, "9.out": cond},
        "g": fired or [],
        "p": None,
        "l": None,
        "q": [0, 0, 0],
    }


def event(t: float, kind: str = "entry", text: str = "BUY order submitted", strategy: str = SID):
    return {
        "v": 1,
        "k": "ev",
        "s": strategy,
        "i": "BTCUSDT-LINEAR.BYBIT",
        "t": t,
        "bt": t - 1,
        "e": kind,
        "r": text,
        "d": "",
        "p": 100.5,
    }


def apply(book: TelemetryBook, *messages: dict[str, Any], now: float = NOW) -> None:
    for message in messages:
        parsed_message = parse_telemetry(message)
        assert parsed_message is not None, message
        book.apply(parsed_message, now)


class TestTopicAndParser(unittest.TestCase):
    def test_topic_wanted(self) -> None:
        for topic in ("data.SignalTlmab12", "data.SignalTlm", "data.signaltlmab12"):
            self.assertTrue(parser.topic_wanted(topic), topic)
            self.assertTrue(telemetry.telemetry_topic(topic), topic)
        for topic in ("data.SignalOther", "data.Signal", "events.order.X", "data.bars.x"):
            self.assertFalse(telemetry.telemetry_topic(topic), topic)
        self.assertFalse(parser.topic_wanted("data.SignalOther"))

    def test_real_entries_parse(self) -> None:
        items = parsed()
        self.assertEqual(len(items), 41)
        kinds = {m["t"] for m in items}
        self.assertEqual(kinds, {"meta", "bar", "ev"})
        first = items[0]
        self.assertEqual(first["s"], SID)
        self.assertEqual(first["cv"], 25)
        self.assertTrue(any(b["l"] == "EMA (8)" for b in first["b"]))
        bars = [m for m in items if m["t"] == "bar"]
        self.assertTrue(all(isinstance(m["x"], dict) and m["q"][0] == 0 for m in bars))
        events = [m for m in items if m["t"] == "ev"]
        self.assertGreater(len(events), 0)

    def test_parse_entry_is_none_for_garbage(self) -> None:
        good = entries()[3]["fields"]
        self.assertIsNotNone(parser.parse_entry(good))
        for payload in (
            "not json",
            "[]",
            json.dumps({"type": "Signal"}),
            json.dumps({"payload": {"name": "other", "value": "{}"}}),
            json.dumps({"payload": {"name": "tlmab12", "value": "nope"}}),
            json.dumps({"payload": {"name": "tlmab12", "value": json.dumps({"v": 2})}}),
            json.dumps(
                {
                    "payload": {
                        "name": "tlmab12",
                        "value": json.dumps({"v": 1, "k": "bar", "s": "x y"}),
                    }
                }
            ),
        ):
            self.assertIsNone(parser.parse_entry({**good, "payload": payload}), payload)
        self.assertIsNone(parser.parse_entry({**good, "encoding": "MsgPack"}))
        self.assertIsNone(parser.parse_entry({**good, "topic": "data.SignalOther"}))

    def test_values_are_bounded_and_sanitised(self) -> None:
        huge = bar(NOW)
        huge["x"] = {f"{i}.value": float(i) for i in range(500)}
        huge["x"]["1.value"] = float("nan")
        huge["x"]["bad key"] = 1
        message = parse_telemetry(json.dumps(huge, allow_nan=True))
        assert message is not None
        self.assertLessEqual(len(message["x"]), telemetry.MAX_VALUES)
        self.assertIsNone(message["x"]["1.value"])
        self.assertNotIn("bad key", message["x"])
        blocks = meta(rows=300)
        self.assertLessEqual(len(parse_telemetry(blocks)["b"]), telemetry.MAX_BLOCKS)  # type: ignore[index]
        long_event = event(NOW)
        long_event["d"] = "x" * 5000
        self.assertEqual(len(parse_telemetry(long_event)["d"]), telemetry.MAX_TEXT)  # type: ignore[index]
        self.assertIsNone(parse_telemetry(event(NOW, kind="rm -rf")))
        self.assertIsNone(parse_telemetry("x" * (telemetry.MAX_MESSAGE_CHARS + 1)))
        self.assertIsNone(parse_telemetry({"v": 1, "k": "bar", "s": SID, "t": "now"}))
        position = bar(NOW)
        position["p"] = ["LONG", "0.010", 100.0]
        position["l"] = {"sl": 99.0, "tp": None, "tr": 99.5, "ta": True, "junk": 1}
        message = parse_telemetry(position)
        assert message is not None
        self.assertEqual(message["p"], ["LONG", "0.010", 100.0])
        self.assertEqual(message["l"], {"sl": 99.0, "tp": None, "tr": 99.5, "ta": True})


class TestBook(unittest.TestCase):
    def test_real_stream_replay(self) -> None:
        book = TelemetryBook(hours=6)
        stamps = [m["ts"] for m in parsed() if m["t"] == "bar"]
        now = max(stamps) + 5
        for message in parsed():
            book.apply(message, now)
        latest = book.latest(SID, now=now)
        self.assertEqual(latest["strategy_id"], SID)
        self.assertEqual(latest["instrument_id"], "BTCUSDT-LINEAR.BYBIT")
        self.assertEqual(latest["bars"], len([m for m in parsed() if m["t"] == "bar"]))
        self.assertAlmostEqual(latest["age_s"], 0, places=6)
        self.assertEqual(latest["meta"]["cv"], 25)
        self.assertTrue(latest["bar"]["x"])
        self.assertGreater(len(latest["recent"]), 0)
        log = book.log(None, now=now)
        self.assertEqual(log, sorted(log, key=lambda e: (e["ts"], e["s"], e["n"])))
        kinds = {e["kind"] for e in log}
        self.assertIn("entry", kinds)
        self.assertTrue(kinds <= telemetry.LOG_KINDS)
        # the EMAs are drawn as series, the conditions are not
        meta_keys = {b["k"]: b for b in latest["meta"]["b"]}
        series = book.series(SID, [k for k, b in meta_keys.items() if b["c"] == "ind"])
        self.assertTrue(series)
        for points in series.values():
            self.assertEqual([p[0] for p in points], sorted({p[0] for p in points}))
        self.assertEqual(
            book.series(SID, [k for k, b in meta_keys.items() if b["c"] == "cond"]), {}
        )

    def test_condition_flips_and_signals_are_logged_with_the_values(self) -> None:
        book = TelemetryBook()
        apply(book, meta())
        apply(book, bar(NOW - 300, False), bar(NOW - 240, False), bar(NOW - 180, True, [0]))
        apply(book, bar(NOW - 120, False))
        log = book.log(SID, now=NOW)
        self.assertEqual([e["kind"] for e in log], ["signal", "flip", "flip"])
        # ordered by time; the first flip (false -> true) and the signal are at the same bar
        flip = next(e for e in log if e["kind"] == "flip" and "false -> true" in e["text"])
        self.assertIn("a EMA (0) = ", flip["detail"])
        signal = next(e for e in log if e["kind"] == "signal")
        self.assertIn("Market buy", signal["text"])
        self.assertIn("b EMA (1) = 99.5", signal["detail"])
        self.assertEqual(book.log(SID, kinds=frozenset({"flip"}), now=NOW)[0]["kind"], "flip")
        self.assertEqual(len(book.log(SID, since=NOW - 150, now=NOW)), 1)  # only the last flip
        self.assertEqual(len(book.log(SID, limit=2, now=NOW)), 2)

    def test_events_become_log_entries(self) -> None:
        book = TelemetryBook()
        apply(
            book,
            event(NOW - 10, "skip", "max_position_reached"),
            event(NOW - 5, "exit", "stop loss"),
        )
        log = book.log(SID, now=NOW)
        self.assertEqual(
            [(e["kind"], e["text"]) for e in log],
            [("skip", "max_position_reached"), ("exit", "stop loss")],
        )
        self.assertTrue(all(e["s"] == SID and e["i"] == "BTCUSDT-LINEAR.BYBIT" for e in log))
        self.assertEqual(log[1]["price"], 100.5)

    def test_history_horizon(self) -> None:
        book = TelemetryBook(hours=1)
        apply(book, event(NOW - 4000, "entry"))  # older than an hour: not kept at all
        apply(book, event(NOW - 3000, "entry"), event(NOW - 10, "exit", "x"))
        self.assertEqual(len(book.log(SID, now=NOW)), 2)
        self.assertEqual(
            len(book.log(SID, now=NOW + 3500)), 1
        )  # the first has aged out of the window
        apply(book, event(NOW + 3500, "exit", "y"), now=NOW + 3500)
        self.assertEqual([e["text"] for e in book.log(SID, now=NOW + 3500)], ["x", "y"])

    def test_unknown_strategy_and_summary(self) -> None:
        book = TelemetryBook()
        self.assertEqual(book.latest("nope", now=NOW), {})
        self.assertEqual(book.log("nope", now=NOW), [])
        self.assertEqual(book.series("nope", ["0.value"]), {})
        apply(book, meta(), bar(NOW - 60), now=NOW - 60)
        summary = book.latest(None, now=NOW)
        self.assertEqual(len(summary["strategies"]), 1)
        self.assertNotIn("meta", summary["strategies"][0])
        self.assertNotIn("x", summary["strategies"][0]["bar"])
        self.assertEqual(summary["strategies"][0]["age_s"], 60)

    def test_clear(self) -> None:
        book = TelemetryBook()
        apply(book, meta(), bar(NOW))
        book.clear()
        self.assertEqual(book.latest(None, now=NOW)["strategies"], [])


class TestBounds(unittest.TestCase):
    def test_log_and_series_stay_bounded(self) -> None:
        book = TelemetryBook(hours=48)
        apply(book, meta())
        for i in range(telemetry.LOG_MAX * 3):
            t = NOW - 100_000 + i * 20
            apply(book, bar(t, bool(i % 2)), event(t + 1, "skip", "x"), now=NOW)
        strategy = book.strategies[SID]
        self.assertLessEqual(len(strategy.log), telemetry.LOG_MAX)
        self.assertLessEqual(len(strategy.series), telemetry.SERIES_KEYS)
        self.assertTrue(all(len(p) <= telemetry.SERIES_POINTS for p in strategy.series.values()))
        self.assertLessEqual(len(book.log(SID, limit=500, now=NOW)), 500)

    def test_many_strategies_do_not_grow_the_book(self) -> None:
        book = TelemetryBook()
        total = telemetry.MAX_STRATEGIES + 15
        for i in range(total):
            sid = f"GraphStrategy-s{i:03d}"
            now = NOW + i
            apply(
                book,
                meta(strategy=sid),
                bar(NOW - 60, strategy=sid),
                event(NOW - 5, strategy=sid),
                now=now,
            )
        # the strategies that were silent longest made room: the 24 most recent are kept
        self.assertEqual(len(book.strategies), telemetry.MAX_STRATEGIES)
        self.assertEqual(book.evicted, 15)
        self.assertEqual(book.dropped, 0)
        self.assertEqual(
            sorted(book.strategies), [f"GraphStrategy-s{i:03d}" for i in range(15, total)]
        )
        before = book.summary()
        for i in range(500):  # more messages of the known strategies: no new rows, bounded growth
            sid = f"GraphStrategy-s{15 + i % telemetry.MAX_STRATEGIES:03d}"
            apply(
                book,
                bar(NOW - 50 + i, strategy=sid),
                event(NOW - 4 + i, strategy=sid),
                now=NOW + 100,
            )
        after = book.summary()
        self.assertEqual(after["strategies"], before["strategies"])
        self.assertEqual(after["evicted"], 15)
        worst = telemetry.MAX_STRATEGIES * (
            telemetry.LOG_MAX + telemetry.SERIES_KEYS * telemetry.SERIES_POINTS
        )
        self.assertLessEqual(after["log_entries"] + after["series_points"], worst)

    def test_a_redeploy_with_another_graph_starts_clean(self) -> None:
        book = TelemetryBook()
        apply(book, meta(), bar(NOW - 120, False), bar(NOW - 60, True))
        strategy = book.strategies[SID]
        self.assertTrue(strategy.series)
        self.assertTrue(strategy.last_conds)
        other = meta()
        other["m"] = "ffff0000"
        apply(book, other)
        self.assertEqual(strategy.series, {})
        self.assertEqual(strategy.last_conds, {})
        self.assertEqual(strategy.meta["m"], "ffff0000")  # type: ignore[index]
        # a bar of the new graph that arrives before its table also resets, and waits for the table
        apply(book, bar(NOW, True))
        newer = bar(NOW + 60, True)
        newer["m"] = "11112222"
        apply(book, newer)
        self.assertIsNone(strategy.meta)
        self.assertEqual(strategy.series, {})
        apply(book, bar(NOW + 120, True))  # an old-graph bar: no table, nothing stored
        self.assertEqual(strategy.series, {})

    def test_only_indicators_get_a_series(self) -> None:
        book = TelemetryBook()
        apply(book, meta(), bar(NOW - 60, False))
        self.assertEqual(sorted(book.strategies[SID].series), ["0.value", "1.value", "2.value"])
        other = TelemetryBook()
        apply(other, bar(NOW - 60, False))  # no table: nothing known to draw
        self.assertEqual(other.strategies[SID].series, {})

    def test_a_strategy_with_a_huge_block_table_stays_small(self) -> None:
        book = TelemetryBook()
        apply(book, meta(rows=400))
        self.assertLessEqual(len(book.strategies[SID].meta["b"]), telemetry.MAX_BLOCKS)  # type: ignore[index]


class TestStateAndConsumer(unittest.TestCase):
    def test_state_applies_and_resets(self) -> None:
        state = DashboardState()
        for entry in entries():
            event_ = parser.parse_entry(entry["fields"])
            assert event_ is not None
            state.apply(event_, now=NOW, seeded=True, entry_ms=int(entry["id"].split("-")[0]))
        self.assertEqual(state.telemetry.summary()["strategies"], 1)
        self.assertNotIn("telemetry", state.snapshot(NOW))  # never part of the WebSocket payload
        state.set_node_info("demo", True, "epoch-1")
        state.set_node_info(
            "demo", True, "epoch-2"
        )  # a paper restart: the old run's telemetry goes
        self.assertEqual(state.telemetry.summary()["strategies"], 0)

    def test_stream_is_discovered_and_seeded_deeply(self) -> None:
        self.assertEqual(consumer.seed_count("data.SignalTlmab12"), consumer.SEED_TELEMETRY)
        self.assertEqual(consumer.seed_count("data.SignalOther"), consumer.SEED_LATEST)
        self.assertEqual(consumer.stream_priority("data.SignalTlmab12", "k")[0], 2)

    def test_config_hours(self) -> None:
        self.assertEqual(load_config({}).telemetry_hours, 6.0)
        self.assertEqual(load_config({"DASHBOARD_TELEMETRY_HOURS": "12"}).telemetry_hours, 12.0)
        self.assertEqual(load_config({"DASHBOARD_TELEMETRY_HOURS": "999"}).telemetry_hours, 48.0)


try:
    from fastapi.testclient import TestClient

    from dashboard.app import create_app

    HAVE_WEB = True
except (
    ImportError,
    RuntimeError,
):  # no FastAPI, or no httpx2 for its test client (the runtime image)
    HAVE_WEB = False


@unittest.skipUnless(HAVE_WEB, "fastapi is not installed")
class TestEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        self.app = create_app(load_config({}), start_consumer=False)
        self.state: DashboardState = self.app.state.dashboard
        import time

        now = time.time()
        book = self.state.telemetry
        apply(book, meta(), now=now)
        apply(book, bar(now - 180, False), bar(now - 120, True, [0]), bar(now - 60, False), now=now)
        apply(book, event(now - 100, "entry"), event(now - 50, "skip", "cooldown"), now=now)
        self.now = now
        self.client = TestClient(self.app, base_url="http://localhost")

    def get(self, path: str, query: str = "") -> tuple[int, Any]:
        response = self.client.get(path + (f"?{query}" if query else ""))
        return response.status_code, response.json()

    def test_latest(self) -> None:
        status, body = self.get("/api/telemetry/latest", f"strategy_id={SID}")
        self.assertEqual(status, 200)
        self.assertEqual(body["strategy_id"], SID)
        self.assertEqual(body["meta"]["m"], "abcd1234")
        self.assertEqual(set(body["bar"]["x"]), {"0.value", "1.value", "2.value", "9.out"})
        self.assertGreater(len(body["recent"]), 0)
        status, body = self.get("/api/telemetry/latest")
        self.assertEqual(status, 200)
        self.assertEqual([s["strategy_id"] for s in body["strategies"]], [SID])
        self.assertEqual(
            self.get("/api/telemetry/latest", "strategy_id=GraphStrategy-zz")[1]["hours"], 6.0
        )
        self.assertEqual(self.get("/api/telemetry/latest", "strategy_id=bad id!")[0], 422)

    def test_log(self) -> None:
        status, body = self.get("/api/telemetry/log", f"strategy_id={SID}")
        self.assertEqual(status, 200)
        self.assertEqual(body["hours"], 6.0)
        kinds = [e["kind"] for e in body["entries"]]
        self.assertEqual(kinds.count("entry"), 1)
        self.assertEqual(kinds.count("skip"), 1)
        self.assertEqual(body["entries"], sorted(body["entries"], key=lambda e: (e["ts"], e["n"])))
        only = self.get("/api/telemetry/log", "kind=entry,skip")[1]["entries"]
        self.assertEqual({e["kind"] for e in only}, {"entry", "skip"})
        since = self.get("/api/telemetry/log", f"since={self.now - 75}")[1]["entries"]
        self.assertTrue(all(e["ts"] > self.now - 75 for e in since))
        self.assertEqual(len(self.get("/api/telemetry/log", "limit=1")[1]["entries"]), 1)
        self.assertEqual(
            self.get("/api/telemetry/log", "strategy_id=GraphStrategy-zz")[1]["entries"], []
        )
        for query in (
            "limit=0",
            "limit=501",
            "limit=x",
            "since=abc",
            "since=nan",
            "kind=bogus",
            "kind=,",
            "strategy_id=a b",
        ):
            self.assertEqual(self.get("/api/telemetry/log", query)[0], 422, query)

    def test_series(self) -> None:
        status, body = self.get(
            "/api/telemetry/series", f"strategy_id={SID}&key=0.value,1.value,9.out,7.zzz"
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            set(body["series"]), {"0.value", "1.value"}
        )  # a condition / unknown key has none
        self.assertEqual(len(body["series"]["0.value"]), 3)
        newer = self.get(
            "/api/telemetry/series", f"strategy_id={SID}&key=0.value&since={self.now - 100}"
        )[1]
        self.assertEqual(len(newer["series"]["0.value"]), 1)
        self.assertEqual(
            self.get("/api/telemetry/series", f"strategy_id={SID}&key=0.value&since=nan")[0], 422
        )
        self.assertEqual(self.get("/api/telemetry/log", "limit=" + "9" * 5000)[0], 422)
        for query in (
            "key=0.value",
            f"strategy_id={SID}",
            f"strategy_id={SID}&key=bad",
            f"strategy_id={SID}&key=" + ",".join(f"{i}.value" for i in range(9)),
            f"strategy_id={SID}&key=0.value&since=x",
        ):
            self.assertEqual(self.get("/api/telemetry/series", query)[0], 422, query)

    def test_read_only_and_host_guard(self) -> None:
        for path in ("latest", "log", "series"):
            self.assertEqual(self.client.post(f"/api/telemetry/{path}").status_code, 405)
            self.assertEqual(self.client.delete(f"/api/telemetry/{path}").status_code, 405)
        evil = TestClient(self.app, base_url="http://evil.example")
        self.assertEqual(evil.get("/api/telemetry/latest").status_code, 400)

    def test_nginx_exposes_the_three_reads_get_only_behind_the_login(self) -> None:
        conf = (Path(__file__).parents[1] / "platform/web/nginx/default.conf").read_text(
            encoding="utf-8"
        )
        start = conf.index("^/monitor/api/telemetry/")
        block = conf[start : conf.index("\n    }", start)]
        self.assertIn("(latest|log|series)", block)
        self.assertIn("limit_except GET { deny all; }", block)
        self.assertIn("auth_request /_auth;", block)
        self.assertIn("http://dashboard:8080", block)


if __name__ == "__main__":
    unittest.main()
