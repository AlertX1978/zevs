"""
Host-side tests for Patch DB1 round 2: malformed input and the position history (Patch D43).

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`.
No Redis and no network. The endpoint tests need FastAPI (the runtime image has it) and are skipped
without it.
"""

from __future__ import annotations

import asyncio
import json
import math
import unittest
from typing import Any

from dashboard import journal, parser
from dashboard.config import load_config
from dashboard.position_history import return_pct, rows_from_records, seed_record_ok
from dashboard.state import DashboardState
from dashboard.test_journal import (
    EPOCH1,
    HAVE_FASTAPI,
    RUN1,
    TRADER,
    FakeRedis,
    Rig,
    asgi_get,
    ns,
)
from dashboard.test_malformed_input import (
    NUMBER_LITERALS,
    NUMBER_STRINGS,
    assert_clean,
    fields,
    poison,
    values,
    with_literal,
)
from dashboard.test_position_history import (
    LINK,
    NOW,
    SID,
    T0,
    closed,
    fill,
    opened,
)

LONE = "\\ud800"
POSITION_TOPIC = "events.position.S-001"


def position_body(**extra: Any) -> dict[str, Any]:
    return {
        "position_id": "P-1",
        "strategy_id": "S-001",
        "instrument_id": LINK,
        "side": "FLAT",
        "signed_qty": "0",
        "quantity": "0",
        "peak_quantity": "10",
        "entry": "SELL",
        "avg_px_open": "3.0",
        "avg_px_close": "3.1",
        "realized_pnl": "1 USDT",
        "ts_opened": 1,
        "ts_closed": 2,
        "ts_event": 3,
        **extra,
    }


def closed_state() -> DashboardState:
    """
    A state with one closed position in its history (a short, with fills and a fee).
    """
    state = DashboardState(environment="demo")
    for event in (
        opened(T0),
        fill(1, T0, "SELL", "41.5", "12.480", "0.1"),
        fill(2, T0 + 60, "BUY", "41.5", "12.560", "0.1"),
        closed(T0 + 60, "-8.2"),
    ):
        state.apply(event, now=T0 + 61)
    assert len(state.history) == 1
    return state


class TestPositionEventFields(unittest.TestCase):
    NEW_NUMBERS = (
        "peak_quantity",
        "ts_closed",
    )  # the D43 fields; the old ones are covered elsewhere

    def parse(self, text: str) -> dict[str, Any] | None:
        return parser.parse_entry(fields(POSITION_TOPIC, "PositionEvent", text))

    def test_every_numeric_field_is_null_when_not_a_number(self) -> None:
        for name in ("peak_quantity", "ts_closed", "avg_px_close", "ts_opened"):
            literals = [json.dumps(s) for s in NUMBER_STRINGS] + list(NUMBER_LITERALS)
            if name.startswith("ts_"):
                literals += [str(10**30), "1e30"]
            for literal in literals:
                with self.subTest(field=name, literal=literal):
                    body = {"PositionClosed": position_body()}
                    event = self.parse(with_literal(body, ("PositionClosed", name), literal))
                    assert event is not None
                    self.assertIsNone(event[name])
                    assert_clean(self, event)

    def test_text_fields_with_a_lone_surrogate_reject_the_entry(self) -> None:
        for name in (
            "entry",
            "strategy_id",
            "position_id",
            "instrument_id",
            "event_id",
            "currency",
        ):
            body = json.dumps({"PositionClosed": position_body()}).replace(
                f'"{name}": "', f'"{name}": "x{LONE}'
            )
            if name not in body:
                continue
            with self.subTest(field=name):
                self.assertIsNone(self.parse(body))

    def test_valid_values_are_unchanged(self) -> None:
        event = self.parse(json.dumps({"PositionClosed": position_body()}))
        assert event is not None
        self.assertEqual((event["peak_quantity"], event["entry"]), ("10", "SELL"))
        self.assertEqual((event["ts_closed"], event["ts_event"]), (2, 3))


class TestDerivedValues(unittest.TestCase):
    def test_return_pct_of_two_valid_numbers_that_do_not_round(self) -> None:
        pnl = {"amount": "1e300", "currency": "USDT"}
        self.assertIsNone(return_pct("BTCUSDT-LINEAR.BYBIT", "1e-900", "1", pnl))
        self.assertIsNone(return_pct("BTCUSDT-LINEAR.BYBIT", "1e-300", "1e-300", pnl))
        self.assertEqual(
            return_pct("BTCUSDT-LINEAR.BYBIT", "2", "100", {"amount": "10", "currency": "USDT"}),
            "5.0000",
        )

    def test_fees_beyond_a_float_are_not_shown(self) -> None:
        big = "1.7e308"
        fills = [
            {"k": "fill", "eid": "f1", "position_id": "P", "ts": 10.0, "side": "BUY", "qty": "1",
             "fee": {"amount": big, "currency": "USDT"}},
            {"k": "fill", "eid": "f2", "position_id": "P", "ts": 20.0, "side": "SELL", "qty": "1",
             "fee": {"amount": big, "currency": "USDT"}},
        ]  # fmt: skip
        close = {
            "k": "position", "event": "PositionClosed", "eid": "PositionClosed:P:1", "ts": 20.0,
            "position_id": "P", "instrument_id": LINK, "strategy_id": SID, "ts_opened": ns(10.0),
            "realized_pnl": {"amount": "1", "currency": "USDT"},
        }  # fmt: skip
        (row,) = rows_from_records([*fills, close], {}, lambda *_: None)
        self.assertIsNone(row["fees"])
        self.assertEqual(row["quantity"], "1")

    def test_fees_of_the_live_state_beyond_a_float_are_not_shown(self) -> None:
        state = DashboardState(environment="demo")
        for event in (
            opened(T0),
            fill(1, T0, "SELL", "41.5", "12.480", "1.7e308"),
            fill(2, T0 + 60, "BUY", "41.5", "12.560", "1.7e308"),
            closed(T0 + 60, "-8.2"),
        ):
            state.apply(event, now=T0 + 61)
        self.assertEqual(len(state.history), 1)
        self.assertIsNone(state.history.rows[0]["fees"])

    def test_a_step_of_the_history_that_raises_costs_that_step_only(self) -> None:
        state = DashboardState(environment="demo")
        state._record_closed = lambda *_a: 1 / 0  # type: ignore[method-assign,assignment]
        for event in (
            opened(T0),
            fill(1, T0, "SELL", "41.5", "12.480", "0.1"),
            fill(2, T0 + 60, "BUY", "41.5", "12.560", "0.1"),
        ):
            state.apply(event, now=T0 + 61)
        with self.assertLogs("dashboard.state", "ERROR"):
            state.apply(closed(T0 + 60, "-8.2"), now=T0 + 61)
        self.assertEqual(len(state.history), 0)
        self.assertEqual(state.positions, {})  # the close itself was applied
        self.assertEqual(state.events[-1]["event"], "PositionClosed")  # and logged
        self.assertEqual(state.pnl.stats[next(iter(state.pnl.stats))]["trades"], 1)

        state._track_fill = lambda *_a: 1 / 0  # type: ignore[method-assign,assignment]
        state.apply(fill(3, T0 + 90, "SELL", "1", "3", "0.1"), now=T0 + 91)
        self.assertEqual(state.orders[next(reversed(state.orders))]["status"], "FILLED")
        # both failures are counted; only the first is logged (once a minute)
        self.assertEqual(state.history_step_failures, 2)

    def test_a_pairing_that_raises_does_not_stop_the_telemetry(self) -> None:
        state = DashboardState()
        state._pair_exits = lambda *_a: 1 / 0  # type: ignore[method-assign,assignment]
        message = parser.parse_entry(
            fields(
                "data.SignalTlmab12",
                "Signal",
                {
                    "payload": {
                        "name": "tlmab12",
                        "value": json.dumps(
                            {"v": 1, "k": "ev", "s": SID, "t": NOW, "e": "exit", "r": "stop"}
                        ),
                    }
                },
            )
        )
        assert message is not None
        with self.assertLogs("dashboard.state", "ERROR"):
            state.apply(message, now=NOW)
        self.assertEqual(state.telemetry.summary()["strategies"], 1)


class TestSeedFromTheJournal(unittest.TestCase):
    def test_which_stored_records_may_seed(self) -> None:
        good = {"k": "fill", "eid": "a", "ts": 1.5, "ts_opened": ns(1.0), "qty": "1"}
        self.assertTrue(seed_record_ok(good))
        for bad in (
            {**good, "ts": 1e308 * 10},
            {**good, "ts": 10**400},
            {**good, "ts_opened": 10**30},
            {**good, "strategy_id": "S\ud800"},
            {**good, "nested": {"k\ud800": 1}},
        ):
            with self.subTest(bad=repr(bad)[:50]):
                self.assertFalse(seed_record_ok(bad))
        # a time that is no number at all is left to the existing handling, as before this patch
        for other in ("x", None, True, [1]):
            with self.subTest(other=other):
                self.assertTrue(seed_record_ok({**good, "ts": other}))

    def test_a_stored_session_with_a_lone_surrogate_is_cleaned_not_refused(self) -> None:
        redis = FakeRedis()
        first = Rig(redis)
        first.epoch(EPOCH1, RUN1 + 10)
        first.trade_day(now=RUN1 + 100)
        first.flush()
        key = f"{TRADER}:dashboard:paper_journal:"
        meta = json.loads(redis.kv[f"{key}current"])
        sid = meta["sid"]
        meta["strategy_labels"] = {"EMA\ud800-001": {"name": "Name\ud800", "version": 1}}
        redis.kv[f"{key}current"] = json.dumps(
            meta
        )  # written as `\ud800` escapes, as the old code did
        redis.kv[f"{key}spnl:{sid}"] = json.dumps(
            {
                "v": journal.SCHEMA,
                "currency": "USDT",
                "series": {"EMA\ud800-001": [[RUN1 + 50.0, 0.0], [RUN1 + 80.0, 1.5]]},
            }
        )
        with self.assertLogs("dashboard.journal", "WARNING"):
            second = Rig(redis)  # loads the stored session
        self.assertIn(f"{key}current", redis.kv)  # the live session was not refused or deleted
        second.epoch(EPOCH1, RUN1 + 110)
        second.state.restore_strategy_pnl()
        second.state.sample_strategy_pnl(RUN1 + 120)
        for name, doc in (
            ("snapshot", second.state.snapshot(RUN1 + 130)),
            ("pnl_table", second.state.pnl_table(RUN1 + 130)),
            ("pnl_series", second.state.pnl_series()),
        ):
            with self.subTest(doc=name):
                assert_clean(self, doc)
                json.dumps(doc, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.assertIn("EMA?-001", second.state.pnl_series()["series"])

    def test_adopt_keeps_the_good_records_and_drops_the_poisoned_ones(self) -> None:
        close = {"k": "position", "event": "PositionClosed", "eid": "c1", "ts": 5.0}
        poisoned = {**close, "eid": "c2", "strategy_id": "S\ud800"}
        infinite = {**close, "eid": "c3", "ts": 10**400}
        session = journal.Session({})
        journal.PaperJournal._adopt_records(session, [close, poisoned, infinite])
        self.assertEqual([r["eid"] for r in session.history_records], ["c1"])

    def test_rows_of_a_session_stored_with_numbers_the_parser_now_refuses(self) -> None:
        records = [
            {"k": "position", "event": "PositionClosed", "eid": "c", "position_id": "P",
             "ts": 1.0e9, "realized_pnl": {"amount": "1e400", "currency": "USDT"},
             "ts_opened": ns(1.0e9 - 5), "instrument_id": LINK, "avg_px_open": "1e400"},
        ]  # fmt: skip
        (row,) = rows_from_records(records, {}, lambda *_: None)
        self.assertIsNone(row["return_pct"])
        self.assertEqual(row["duration_s"], 5.0)
        for leaf in values(row):
            if isinstance(leaf, float):
                self.assertTrue(math.isfinite(leaf))


def ws_messages(app: Any) -> list[dict[str, Any]]:
    """
    Drive the real `/ws` endpoint through raw ASGI (no threads, no test client teardown): connect,
    read the first message, disconnect.
    """

    async def run() -> list[dict[str, Any]]:
        inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        sent: list[dict[str, Any]] = []
        await inbox.put({"type": "websocket.connect"})

        async def receive() -> dict[str, Any]:
            return await inbox.get()

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)
            if message["type"] == "websocket.send":
                await inbox.put({"type": "websocket.disconnect", "code": 1000})

        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "path": "/ws",
            "raw_path": b"/ws",
            "root_path": "",
            "query_string": b"",
            "headers": [(b"host", b"localhost")],
            "client": ("127.0.0.1", 50000),
            "server": ("localhost", 80),
            "subprotocols": [],
        }
        await asyncio.wait_for(app(scope, receive, send), 10)
        return sent

    return asyncio.run(run())


def poison_history(state: DashboardState) -> None:
    """
    Rows whose values the parser and the state never produce (an older journal, a bug): a lone
    surrogate in text, non-finite numbers.
    """
    inf, nan = float("inf"), float("nan")
    for i, fields_ in enumerate(
        (
            {"duration_s": inf, "return_pct": "1e400", "exit_reason": "stop\ud800"},
            {"strategy_id": "S\ud800", "instrument_id": f"X\ud800{LINK}", "ts_opened": nan},
            {"fees": {"amount": "1e400", "currency": "USDT\ud800"}, "quantity": inf},
        )
    ):
        row = {
            "id": f"bad{i}\ud800:{i}",
            "position_id": "P",
            "instrument_id": LINK,
            "strategy_id": SID,
            "deployment_id": None,
            "side": "LONG",
            "quantity": "1",
            "avg_px_open": "1",
            "avg_px_close": "2",
            "ts_opened": T0,
            "ts_closed": T0 + 100 + i,
            "duration_s": 1.0,
            "realized_pnl": {"amount": "1", "currency": "USDT"},
            "fees": None,
            "return_pct": None,
            "exit_reason": None,
            **fields_,
        }
        state.history.add(row)


@unittest.skipUnless(HAVE_FASTAPI, "needs the dashboard's dependencies (run in the image)")
class TestPoisonedHistoryStillAnswers(unittest.TestCase):
    def app(self) -> Any:
        from dashboard.app import create_app

        app = create_app(
            load_config({"TRADER_ID": "TRADER-001"}),
            start_consumer=False,
            journal_client=FakeRedis(),
        )
        poison_history(app.state.dashboard)
        return app

    def test_the_history_endpoint(self) -> None:
        app = self.app()
        status, body = asyncio.run(asgi_get(app, "/api/positions/history"))
        self.assertEqual(status, 200)
        self.assertEqual(body["total"], 3)
        assert_clean(self, body)
        self.assertTrue(any(r["duration_s"] is None for r in body["rows"]))

    def test_the_state_snapshot_block(self) -> None:
        app = self.app()
        status, body = asyncio.run(asgi_get(app, "/api/state"))
        self.assertEqual(status, 200)
        self.assertEqual(len(body["position_history"]["rows"]), 3)
        assert_clean(self, body)

    def test_the_websocket_endpoint_snapshot_and_update(self) -> None:
        from dashboard.app import dumps

        app = self.app()
        poison(app.state.dashboard)  # the market data, equity and instrument keys as well
        (message,) = [m for m in ws_messages(app) if m["type"] == "websocket.send"]
        first = json.loads(message["text"])
        self.assertEqual(first["type"], "snapshot")
        self.assertEqual(len(first["position_history"]["rows"]), 3)
        state: DashboardState = app.state.dashboard
        poison_history(state)  # rows with other ids are new: they travel in the next update
        state.history.add(
            {**state.history.rows[0], "id": "late", "ts_closed": T0 + 500, "duration_s": math.inf}
        )
        update = state.flush(NOW, force=True)
        assert update is not None
        text = dumps(update)
        self.assertIn("position_history", json.loads(text))
        assert_clean(self, json.loads(text))

    def test_valid_rows_are_served_unchanged(self) -> None:
        row = closed_state().history.rows[0]
        self.assertEqual(row["fees"], {"amount": "0.2", "currency": "USDT"})
        self.assertEqual(row["quantity"], "41.5")
        self.assertEqual(row["duration_s"], 60.0)
        self.assertEqual(row["return_pct"], "-0.0003")  # -8.2 against 41.5 * the helper's 70000


if __name__ == "__main__":
    unittest.main()
