"""
Host-side tests for Patch D43: the position history (closed positions of the running trading state):
`position_history.py`, its rows built by the state, the delivery (snapshot, updates, the read-only
`/api/positions/history` endpoint) and the nginx location.

No Redis, no network. Run from the repository root:
`python -m unittest discover -s dashboard -t . -v`.

"""

from __future__ import annotations

import asyncio
import json
import unittest
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from dashboard.config import load_config
from dashboard.position_history import (
    MAX_ROWS,
    SNAPSHOT_ROWS,
    UPDATE_ROWS,
    PositionHistory,
    return_pct,
)
from dashboard.state import DashboardState
from dashboard.telemetry import parse_telemetry
from dashboard.test_journal import (
    EPOCH1,
    EPOCH2,
    HAVE_FASTAPI,
    INST,
    RUN1,
    FakeRedis,
    Rig,
    asgi_get,
    ns,
    order,
    position,
)

LINK = "LINKUSDT-LINEAR.BYBIT"
SID = "GraphStrategy-003"
OTHER = "GraphStrategy-004"
T0 = datetime(2026, 1, 27, 9, 20, 4, tzinfo=UTC).timestamp()  # the LINK trade below
NOW = T0 + 200.0


def money(amount: str, currency: str = "USDT") -> dict[str, str]:
    return {"amount": amount, "currency": currency}


def pid(inst: str, sid: str) -> str:
    return f"{inst}-{sid}"


def fill(
    n: int,
    ts: float,
    side: str,
    qty: str,
    px: str,
    fee: str | None,
    *,
    sid: str = SID,
    inst: str = LINK,
    position_id: str | None = "auto",
) -> dict[str, Any]:
    return order(
        "Filled",
        n,
        ts,
        strategy_id=sid,
        instrument_id=inst,
        side=side,
        last_qty=qty,
        last_px=px,
        trade_id=f"T-{n}",
        position_id=pid(inst, sid) if position_id == "auto" else position_id,
        commission=money(fee) if fee is not None else None,
    )


def opened(
    ts: float,
    side: str = "SHORT",
    qty: str = "41.5",
    px: str = "12.480",
    *,
    sid: str = SID,
    inst: str = LINK,
    tag: str = "o",
    **extra: Any,
) -> dict[str, Any]:
    signed = qty if side == "LONG" else f"-{qty}"
    return position(
        "PositionOpened",
        ts,
        strategy_id=sid,
        instrument_id=inst,
        position_id=pid(inst, sid),
        side=side,
        signed_qty=signed,
        quantity=qty,
        avg_px_open=px,
        last_px=px,
        ts_opened=ns(ts),
        event_id=f"{tag}-open-{sid}-{inst}-{ts}",
        **extra,
    )


def changed(ts: float, side: str, qty: str, *, sid: str = SID, inst: str = LINK, **extra: Any):
    signed = qty if side == "LONG" else f"-{qty}"
    return position(
        "PositionChanged",
        ts,
        strategy_id=sid,
        instrument_id=inst,
        position_id=pid(inst, sid),
        side=side,
        signed_qty=signed,
        quantity=qty,
        event_id=f"chg-{sid}-{inst}-{ts}",
        **extra,
    )


def closed(
    ts: float,
    pnl: str | None,
    *,
    sid: str = SID,
    inst: str = LINK,
    tag: str = "c",
    **extra: Any,
) -> dict[str, Any]:
    return position(
        "PositionClosed",
        ts,
        strategy_id=sid,
        instrument_id=inst,
        position_id=pid(inst, sid),
        side="FLAT",
        signed_qty="0",
        quantity="0",
        realized_pnl=money(pnl) if pnl is not None else None,
        ts_closed=ns(ts),
        event_id=f"{tag}-close-{sid}-{inst}-{ts}",
        **extra,
    )


def exit_message(t: float, text: str = "stop loss (mark 1 s)", sid: str = SID) -> dict[str, Any]:
    msg = parse_telemetry(
        {
            "v": 1,
            "k": "ev",
            "s": sid,
            "i": LINK,
            "t": t,
            "bt": t - 1,
            "e": "exit",
            "r": text,
            "d": "",
            "p": 12.56,
        }
    )
    assert msg is not None
    return {"kind": "telemetry", "msg": msg}


def without_rev(row: dict[str, Any]) -> dict[str, Any]:
    """
    A row as the wire carries it, without the version number D51 adds (`rev`).
    """
    return {k: v for k, v in row.items() if k != "rev"}


def near_trade(state: DashboardState, now: float = NOW) -> None:
    """
    One short trade: SHORT 41.5 LINK at 12.480 at 09:20:04 UTC, bought back at 12.560 at
    09:22:35 UTC by its stop, realized -3.89153800 USDT including 0.57153800 USDT of fees.
    """
    t_close = T0 + 151.0
    for event in (
        fill(1, T0, "SELL", "41.5", "12.480", "0.28485600"),
        opened(T0, realized_pnl=money("-0.28485600")),
        fill(2, t_close, "BUY", "41.5", "12.560", "0.28668200"),
        closed(
            t_close,
            "-3.89153800",
            peak_quantity="41.5",
            avg_px_open="12.480",
            avg_px_close="12.560",
            last_px="12.560",
            ts_opened=ns(T0),
        ),
    ):
        state.apply(event, now=now)


def make_state(*, paper: bool = True) -> DashboardState:
    state = DashboardState(environment="demo" if paper else "testnet")
    state.set_node_info(
        "demo" if paper else "testnet", paper, EPOCH1 if paper else "testnet", now=NOW
    )
    return state


def trade(
    state: DashboardState,
    n: int,
    ts: float,
    pnl: str,
    *,
    sid: str = SID,
    inst: str = LINK,
    side: str = "LONG",
    qty: str = "10",
    tag: str = "t",
) -> None:
    """
    Open at `ts`, close 60 s later (fills for both, so the fees are attributable).
    """
    buy, sell = ("BUY", "SELL") if side == "LONG" else ("SELL", "BUY")
    state.apply(fill(n, ts, buy, qty, "3", "0.1", sid=sid, inst=inst), now=NOW)
    state.apply(opened(ts, side, qty, "3", sid=sid, inst=inst, tag=tag), now=NOW)
    state.apply(fill(n + 1000, ts + 60, sell, qty, "3.1", "0.1", sid=sid, inst=inst), now=NOW)
    state.apply(
        closed(ts + 60, pnl, sid=sid, inst=inst, tag=tag, peak_quantity=qty, avg_px_close="3.1"),
        now=NOW,
    )


class TestRows(unittest.TestCase):
    def test_the_near_trade_of_the_brief_is_one_row_with_every_figure(self) -> None:
        state = make_state()
        near_trade(state)
        (row,) = state.history.newest(10)
        self.assertEqual(row["instrument_id"], LINK)
        self.assertEqual(row["strategy_id"], SID)
        self.assertEqual(row["position_id"], pid(LINK, SID))
        self.assertEqual(row["side"], "SHORT")
        self.assertEqual(row["quantity"], "41.5")
        self.assertEqual((row["avg_px_open"], row["avg_px_close"]), ("12.480", "12.560"))
        self.assertEqual(row["ts_opened"], T0)
        self.assertEqual(row["ts_closed"], T0 + 151.0)
        self.assertEqual(row["duration_s"], 151.0)
        self.assertEqual(row["realized_pnl"], money("-3.89153800"))
        self.assertEqual(row["fees"], money("0.57153800"))
        # 3.89153800 / (41.5 * 12.480) * 100, to 4 places
        self.assertEqual(row["return_pct"], "-0.7514")
        self.assertIsNone(row["exit_reason"])
        self.assertTrue(row["id"].startswith(pid(LINK, SID) + ":"))
        # one trade, the same one the per-strategy P&L counts
        pnl = state.pnl_table(NOW)["strategies"][0]
        self.assertEqual((pnl["trades"], pnl["losses"]), (1, 1))
        self.assertEqual(pnl["currencies"]["USDT"]["realized"], "-3.8915")

    def test_numbers_stay_strings_and_the_row_is_plain_json(self) -> None:
        state = make_state()
        near_trade(state)
        (row,) = state.history.newest(1)
        json.dumps(row, allow_nan=False)
        for key in ("quantity", "avg_px_open", "avg_px_close", "return_pct"):
            self.assertIsInstance(row[key], str, key)
        for key in ("realized_pnl", "fees"):
            self.assertIsInstance(row[key]["amount"], str, key)

    def test_a_long_and_a_short_and_the_open_position_is_not_a_row(self) -> None:
        state = make_state()
        trade(state, 1, T0, "5", side="LONG")
        trade(state, 2, T0 + 100, "-3", side="SHORT")
        state.apply(opened(T0 + 300, "LONG", "1", "3", tag="open"), now=NOW)  # still open
        rows = state.history.newest(10)
        self.assertEqual([r["side"] for r in rows], ["SHORT", "LONG"])  # newest first
        self.assertEqual([r["realized_pnl"]["amount"] for r in rows], ["-3", "5"])
        self.assertEqual(len(state.positions), 1)

    def test_adds_and_partial_closes_before_the_final_close_make_one_row_of_the_peak_size(
        self,
    ) -> None:
        state = make_state()
        state.apply(fill(1, T0, "BUY", "0.05", "70000", "1", inst=INST), now=NOW)
        state.apply(opened(T0, "LONG", "0.05", "70000", inst=INST), now=NOW)
        state.apply(fill(2, T0 + 5, "BUY", "0.05", "70100", "1", inst=INST), now=NOW)
        state.apply(changed(T0 + 5, "LONG", "0.10", inst=INST, avg_px_open="70050"), now=NOW)
        state.apply(fill(3, T0 + 9, "SELL", "0.06", "70200", "1", inst=INST), now=NOW)
        state.apply(
            changed(T0 + 9, "LONG", "0.04", inst=INST, realized_pnl=money("7")),
            now=NOW,
        )  # a partial close: no row yet
        self.assertEqual(len(state.history), 0)
        state.apply(fill(4, T0 + 20, "SELL", "0.04", "70300", "1", inst=INST), now=NOW)
        state.apply(
            closed(T0 + 20, "11.5", inst=INST, avg_px_open="70050", avg_px_close="70240"), now=NOW
        )
        (row,) = state.history.newest(5)
        self.assertEqual(row["quantity"], "0.10")  # the peak, not the last 0.04 nor the first 0.05
        self.assertEqual(row["avg_px_open"], "70050")  # the position's average, as last reported
        self.assertEqual(row["realized_pnl"], money("11.5"))  # the final figure holds the partial
        self.assertEqual(row["fees"], money("4"))  # four fills, 0.10 bought and 0.10 sold
        self.assertEqual(row["duration_s"], 20.0)

    def test_the_peak_the_node_reports_wins(self) -> None:
        state = make_state()
        state.apply(opened(T0, "LONG", "2", "3", tag="a"), now=NOW)
        state.apply(closed(T0 + 9, "1", peak_quantity="7"), now=NOW)
        self.assertEqual(state.history.newest(1)[0]["quantity"], "7")

    def test_a_flip_is_a_close_followed_by_a_new_open_and_fees_stay_unknown(self) -> None:
        state = make_state()
        state.apply(fill(1, T0, "BUY", "5", "3", "0.1"), now=NOW)
        state.apply(opened(T0, "LONG", "5", "3", tag="a"), now=NOW)
        # one SELL of 10 closes the long (5) and opens a short (5): the node reports the pair
        state.apply(fill(2, T0 + 30, "SELL", "10", "3.1", "0.2"), now=NOW)
        state.apply(closed(T0 + 30, "0.5", tag="a", peak_quantity="5", avg_px_close="3.1"), now=NOW)
        state.apply(opened(T0 + 30, "SHORT", "5", "3.1", tag="b"), now=NOW)
        state.apply(fill(3, T0 + 90, "BUY", "5", "3", "0.1"), now=NOW)
        state.apply(closed(T0 + 90, "0.4", tag="b", peak_quantity="5", avg_px_close="3"), now=NOW)
        second, first = state.history.newest(5)
        self.assertEqual((first["side"], second["side"]), ("LONG", "SHORT"))
        self.assertNotEqual(first["id"], second["id"])  # the same position id, two trades
        self.assertEqual(
            (first["realized_pnl"]["amount"], second["realized_pnl"]["amount"]), ("0.5", "0.4")
        )
        self.assertIsNone(first["fees"])  # the flip fill straddles both trades: never a guess
        self.assertIsNone(second["fees"])
        self.assertEqual(second["ts_opened"], T0 + 30)
        pnl = state.pnl_table(NOW)["strategies"][0]
        self.assertEqual(pnl["trades"], 2)

    def test_two_strategies_on_one_instrument_have_their_own_rows(self) -> None:
        state = make_state()
        trade(state, 1, T0, "4", sid=SID)
        trade(state, 11, T0 + 5, "-2", sid=OTHER)
        rows, total = state.history.page(strategy_id=OTHER)
        self.assertEqual(
            (total, rows[0]["strategy_id"], rows[0]["realized_pnl"]["amount"]), (1, OTHER, "-2")
        )
        rows, total = state.history.page(instrument_id=LINK)
        self.assertEqual(total, 2)
        self.assertEqual(state.history.page(strategy_id=SID, instrument_id=INST)[1], 0)

    def test_several_instruments(self) -> None:
        state = make_state()
        trade(state, 1, T0, "4", inst=LINK)
        trade(state, 11, T0 + 5, "1", inst=INST)
        self.assertEqual({r["instrument_id"] for r in state.history.newest(5)}, {LINK, INST})
        rows, total = state.history.page(instrument_id=INST)
        self.assertEqual((total, rows[0]["instrument_id"]), (1, INST))

    def test_a_close_without_a_tracked_open_keeps_what_is_known(self) -> None:
        state = make_state()  # the dashboard started while the position was open
        state.apply(
            closed(
                T0 + 50,
                "-1.5",
                peak_quantity="20",
                avg_px_open="3",
                avg_px_close="2.9",
                ts_opened=ns(T0),
                entry="SELL",
            ),
            now=NOW,
        )
        (row,) = state.history.newest(1)
        self.assertEqual(row["side"], "SHORT")  # from the position's entry order side
        self.assertEqual(
            (row["quantity"], row["avg_px_open"], row["avg_px_close"]), ("20", "3", "2.9")
        )
        self.assertEqual(row["duration_s"], 50.0)
        self.assertIsNone(row["fees"])  # the fills were not seen: never a guess
        self.assertEqual(row["return_pct"], "-2.5000")  # -1.5 / (20 * 3) * 100

    def test_a_close_with_nothing_but_the_event_has_nulls(self) -> None:
        state = make_state()
        state.apply(
            position(
                "PositionClosed",
                T0,
                position_id="X-1",
                instrument_id=None,
                strategy_id=None,
                side="FLAT",
                event_id="bare",
            ),
            now=NOW,
        )
        (row,) = state.history.newest(1)
        for key in (
            "strategy_id",
            "side",
            "avg_px_close",
            "ts_opened",
            "duration_s",
            "realized_pnl",
            "fees",
            "return_pct",
            "exit_reason",
        ):
            self.assertIsNone(row[key], key)
        self.assertEqual(row["ts_closed"], T0)

    def test_the_cache_snapshot_never_adds_rows(self) -> None:
        state = make_state()
        state.apply(closed(T0, "1"), now=NOW, source="cache")
        self.assertEqual(len(state.history), 0)

    def test_return_pct_only_where_the_notional_is_exact(self) -> None:
        self.assertEqual(return_pct(LINK, "10", "3", money("0.3")), "1.0000")
        self.assertEqual(return_pct("SOLUSDT-SPOT.BYBIT", "10", "3", money("-0.3")), "-1.0000")
        self.assertIsNone(return_pct("BTCUSD-INVERSE.BYBIT", "10", "3", money("0.3", "BTC")))
        self.assertIsNone(
            return_pct(LINK, "10", "3", money("0.3", "BTC"))
        )  # not the quote currency
        self.assertIsNone(return_pct(LINK, "0", "3", money("0.3")))
        self.assertIsNone(return_pct(LINK, None, "3", money("0.3")))
        self.assertIsNone(return_pct(LINK, "10", "3", None))
        self.assertIsNone(return_pct(None, "10", "3", money("0.3")))


class TestFees(unittest.TestCase):
    def one(self, *events: dict[str, Any]) -> dict[str, Any]:
        state = make_state()
        for event in events:
            state.apply(event, now=NOW)
        return state.history.newest(1)[0]

    def test_a_missing_fill_makes_the_fees_unknown(self) -> None:
        row = self.one(
            opened(T0, "LONG", "5", "3"),
            fill(2, T0 + 30, "SELL", "5", "3.1", "0.1"),  # the opening fill was never seen
            closed(T0 + 30, "1"),
        )
        self.assertIsNone(row["fees"])

    def test_a_fill_without_a_commission_makes_them_unknown(self) -> None:
        row = self.one(
            fill(1, T0, "BUY", "5", "3", None),
            opened(T0, "LONG", "5", "3"),
            fill(2, T0 + 30, "SELL", "5", "3.1", "0.1"),
            closed(T0 + 30, "1"),
        )
        self.assertIsNone(row["fees"])

    def test_a_fill_without_a_position_id_makes_them_unknown(self) -> None:
        row = self.one(
            fill(1, T0, "BUY", "5", "3", "0.1", position_id=None),
            opened(T0, "LONG", "5", "3"),
            fill(2, T0 + 30, "SELL", "5", "3.1", "0.1"),
            closed(T0 + 30, "1"),
        )
        self.assertIsNone(row["fees"])

    def test_commissions_in_two_currencies_are_not_added(self) -> None:
        second = fill(2, T0 + 30, "SELL", "5", "3.1", "0.1")
        second["commission"] = money("0.1", "BTC")
        row = self.one(
            fill(1, T0, "BUY", "5", "3", "0.1"),
            opened(T0, "LONG", "5", "3"),
            second,
            closed(T0 + 30, "1"),
        )
        self.assertIsNone(row["fees"])

    def test_a_replayed_fill_is_not_counted_twice(self) -> None:
        state = make_state()
        buy = fill(1, T0, "BUY", "5", "3", "0.1")
        buy.pop("event_id")  # no event id: only the trade id tells it apart
        for event in (
            buy,
            buy,
            opened(T0, "LONG", "5", "3"),
            fill(2, T0 + 30, "SELL", "5", "3.1", "0.1"),
        ):
            state.apply(event, now=NOW)
        state.apply(closed(T0 + 30, "1"), now=NOW)
        self.assertEqual(state.history.newest(1)[0]["fees"], money("0.2"))

    def test_fees_of_one_trade_do_not_leak_into_the_next_of_the_same_position_id(self) -> None:
        state = make_state()
        trade(state, 1, T0, "1", tag="a")
        trade(state, 2, T0 + 100, "1", tag="b")
        self.assertEqual([r["fees"] for r in state.history.newest(2)], [money("0.2")] * 2)
        self.assertEqual(state._fills, {})


class TestExitReason(unittest.TestCase):
    def test_the_exit_entry_next_to_the_close_names_the_reason(self) -> None:
        state = make_state()
        state.apply(exit_message(T0 + 150.2), now=T0 + 150.5)
        near_trade(state, now=T0 + 152)
        self.assertEqual(state.history.newest(1)[0]["exit_reason"], "stop loss (mark 1 s)")

    def test_an_exit_far_from_the_close_or_of_another_strategy_does_not_match(self) -> None:
        state = make_state()
        state.apply(exit_message(T0 + 100), now=T0 + 101)  # 51 s before the close
        state.apply(exit_message(T0 + 151, sid=OTHER), now=T0 + 152)
        near_trade(state, now=T0 + 152)
        self.assertIsNone(state.history.newest(1)[0]["exit_reason"])

    def test_without_any_telemetry_it_is_none(self) -> None:
        state = make_state()
        near_trade(state)
        self.assertIsNone(state.history.newest(1)[0]["exit_reason"])

    def test_only_exit_entries_count(self) -> None:
        state = make_state()
        message = exit_message(T0 + 151)
        message["msg"]["e"] = "entry"
        state.apply(message, now=T0 + 152)
        near_trade(state, now=T0 + 152)
        self.assertIsNone(state.history.newest(1)[0]["exit_reason"])

    def test_one_exit_entry_names_one_close_only(self) -> None:
        state = make_state()
        state.apply(exit_message(T0 + 151), now=T0 + 152)
        near_trade(state, now=T0 + 152)
        trade(state, 5, T0 + 91 - 60 + 62, "1", tag="b")  # another close, 2 s after the first
        reasons = [r["exit_reason"] for r in state.history.newest(2)]
        self.assertEqual(sorted(x is None for x in reasons), [False, True])

    def test_an_exit_that_arrives_after_the_close_is_attached_and_travels_again(self) -> None:
        state = make_state()
        near_trade(state, now=T0 + 152)
        state.flush(T0 + 152, force=True)  # the row went out without a reason
        state.apply(exit_message(T0 + 150.9), now=T0 + 153)
        self.assertEqual(state.history.newest(1)[0]["exit_reason"], "stop loss (mark 1 s)")
        update = state.flush(T0 + 153)
        assert update is not None
        (sent,) = update["position_history"]["rows"]
        self.assertEqual(sent["exit_reason"], "stop loss (mark 1 s)")

    def test_the_lookup_is_bounded(self) -> None:
        state = make_state()
        for i in range(500):  # a long telemetry log, the matching entry is the oldest
            state.apply(
                exit_message(T0 + 140 + i * 0.001 if i == 0 else T0 + 400 + i), now=T0 + 900
            )
        near_trade(state, now=T0 + 900)
        self.assertIsNone(state.history.newest(1)[0]["exit_reason"])  # out of the 60 newest entries


class TestListBehaviour(unittest.TestCase):
    def test_a_repeated_close_is_one_row_with_and_without_an_event_id(self) -> None:
        state = make_state()
        state.apply(opened(T0, "LONG", "5", "3"), now=NOW)
        event = closed(T0 + 30, "1")
        state.apply(event, now=NOW)
        state.apply(event, now=NOW)  # replayed (cache and stream overlap, a re-seed)
        bare = dict(closed(T0 + 90, "2"), event_id=None)
        state.apply(bare, now=NOW)
        state.apply(dict(bare), now=NOW)
        self.assertEqual(len(state.history), 2)
        pnl = state.pnl_table(NOW)["strategies"][0]
        self.assertEqual(pnl["trades"], 2)

    def test_the_cap_drops_the_oldest_and_says_so(self) -> None:
        state = make_state()
        state.history.max_rows = 5
        for i in range(8):
            trade(state, i + 1, T0 + i * 100, str(i + 1), tag=f"t{i}")
        self.assertEqual(len(state.history), 5)
        self.assertEqual(state.history.dropped, 3)
        self.assertEqual(
            [r["realized_pnl"]["amount"] for r in state.history.newest(9)],
            ["8", "7", "6", "5", "4"],
        )
        self.assertEqual(state.history.summary()["capacity"], 5)
        # the dropped trade came back in a replay: not listed, not counted a second time
        state.history.add({"id": state.history.newest(9)[-1]["id"], "ts_closed": 1.0})
        self.assertEqual((len(state.history), state.history.dropped), (5, 3))

    def test_the_default_capacity_is_1000(self) -> None:
        self.assertEqual(MAX_ROWS, 1000)
        self.assertEqual(PositionHistory().summary()["capacity"], 1000)

    def test_rows_are_ordered_by_close_time_even_when_replayed_out_of_order(self) -> None:
        state = make_state()
        trade(state, 1, T0 + 500, "1", sid=SID, tag="a")
        trade(state, 11, T0, "2", sid=OTHER, tag="b")  # an older close arrives later
        self.assertEqual([r["strategy_id"] for r in state.history.newest(5)], [SID, OTHER])

    def test_reset_trading_clears_the_list_and_its_helpers(self) -> None:
        state = make_state()
        trade(state, 1, T0, "1")
        state.apply(
            fill(9, T0 + 200, "BUY", "5", "3", "0.1"), now=NOW
        )  # an unclosed position's fill
        state.apply(exit_message(T0 + 61), now=T0 + 62)
        generation = state.history.generation
        state.set_node_info("demo", True, "demo:pe-other-0000:" + str(RUN1 + 5000), now=NOW)
        self.assertEqual(len(state.history), 0)
        self.assertEqual((state.history.dropped, state._fills), (0, {}))
        self.assertEqual(state.history.generation, generation + 1)
        self.assertEqual(state.snapshot(NOW)["position_history"]["rows"], [])

    def test_the_figures_agree_with_the_per_strategy_pnl(self) -> None:
        state = make_state()
        results = ["12.5", "-3", "0", "7.25", "-0.5"]
        for i, pnl in enumerate(results):
            trade(state, i + 1, T0 + i * 200, pnl, sid=SID if i % 2 == 0 else OTHER, tag=f"t{i}")
        rows = state.history.newest(100)
        table = state.pnl_table(NOW)
        trades = sum(r["trades"] for r in table["strategies"])
        wins = sum(r["wins"] for r in table["strategies"])
        losses = sum(r["losses"] for r in table["strategies"])
        realized = sum(Decimal(r["currencies"]["USDT"]["realized"]) for r in table["strategies"])
        amounts = [Decimal(r["realized_pnl"]["amount"]) for r in rows]
        self.assertEqual(len(rows), trades)
        self.assertEqual(sum(1 for a in amounts if a > 0), wins)
        self.assertEqual(sum(1 for a in amounts if a < 0), losses)
        self.assertEqual(sum(amounts), realized)
        self.assertEqual(table["combined"]["trades"], len(rows))


class TestRebuild(unittest.TestCase):
    """
    A dashboard restart replays the node's streams: the order streams, the position streams and the
    telemetry stream, each its own newest entries, in that discovery order. The rows come back the same.
    """

    def build(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        orders, positions, telemetry = [], [], []
        for i in range(3):
            ts = T0 + i * 300
            sid = SID if i % 2 == 0 else OTHER
            orders.append(fill(i * 10 + 1, ts, "SELL", "10", "3", "0.1", sid=sid))
            orders.append(fill(i * 10 + 2, ts + 90, "BUY", "10", "3.1", "0.1", sid=sid))
            positions.append(opened(ts, "SHORT", "10", "3", sid=sid, tag=f"r{i}"))
            positions.append(
                closed(
                    ts + 90,
                    str(i - 1),
                    sid=sid,
                    tag=f"r{i}",
                    peak_quantity="10",
                    avg_px_close="3.1",
                )
            )
            telemetry.append(exit_message(ts + 89.8, f"exit {i}", sid=sid))
        return orders, positions, telemetry

    def test_a_replay_in_stream_order_gives_the_same_rows(self) -> None:
        orders, positions, telemetry = self.build()
        live = make_state()

        def when(event: dict[str, Any]) -> float:
            return event["msg"]["ts"] if event["kind"] == "telemetry" else event["ts_event"] / 1e9

        for event in sorted(orders + positions + telemetry, key=when):  # as it happened
            live.apply(event, now=NOW + 2000)
        replayed = make_state()
        for event in orders + positions + telemetry:  # streams, one after the other, telemetry last
            replayed.apply(event, now=NOW + 2000, seeded=True, entry_ms=int(NOW * 1000))
        self.assertEqual(len(replayed.history), 3)
        self.assertEqual(replayed.history.newest(9), live.history.newest(9))
        self.assertEqual(
            [r["exit_reason"] for r in replayed.history.newest(9)], ["exit 2", "exit 1", "exit 0"]
        )
        self.assertTrue(all(r["fees"] == money("0.2") for r in replayed.history.newest(9)))

    def test_events_older_than_the_stream_window_are_simply_absent(self) -> None:
        orders, positions, _ = self.build()
        restarted = make_state()
        for event in positions[-2:]:  # only the newest trade is still in the position stream
            restarted.apply(event, now=NOW, seeded=True, entry_ms=int(NOW * 1000))
        (row,) = restarted.history.newest(5)
        self.assertEqual(row["ts_closed"], T0 + 690)
        self.assertIsNone(row["fees"])  # its fills were not replayed
        self.assertEqual(restarted.history.dropped, 0)  # and nothing is claimed about the rest

    def test_replaying_twice_does_not_duplicate(self) -> None:
        orders, positions, telemetry = self.build()
        state = make_state()
        for _ in range(2):
            for event in orders + positions:
                state.apply(event, now=NOW, seeded=True, entry_ms=int(NOW * 1000))
        self.assertEqual(len(state.history), 3)


class TestDelivery(unittest.TestCase):
    def test_the_snapshot_carries_the_figures_and_the_newest_rows(self) -> None:
        state = make_state()
        for i in range(SNAPSHOT_ROWS + 20):
            trade(state, i + 1, T0 + i * 100, "1", tag=f"t{i}")
        block = state.snapshot(NOW)["position_history"]
        self.assertEqual(len(block["rows"]), SNAPSHOT_ROWS)
        self.assertEqual(block["total"], SNAPSHOT_ROWS + 20)
        self.assertEqual((block["dropped"], block["capacity"], block["cut"]), (0, 1000, False))
        self.assertEqual(block["generation"], state.history.generation)
        self.assertEqual(block["trading_epoch"], EPOCH1)
        stamps = [r["ts_closed"] for r in block["rows"]]
        self.assertEqual(stamps, sorted(stamps, reverse=True))
        self.assertEqual(without_rev(block["rows"][0]), state.history.newest(1)[0])
        self.assertLess(len(json.dumps(block)), 60_000)

    def test_an_update_carries_only_new_rows_once(self) -> None:
        state = make_state()
        state.flush(NOW)
        update = state.flush(NOW + 1, force=True)
        assert update is not None
        self.assertNotIn("position_history", update)  # a keepalive stays small
        near_trade(state)
        update = state.flush(NOW + 2)
        assert update is not None
        block = update["position_history"]
        self.assertEqual((block["total"], block["cut"], len(block["rows"])), (1, False, 1))
        self.assertEqual(block["rows"][0]["realized_pnl"]["amount"], "-3.89153800")
        after = state.flush(NOW + 3, force=True)
        assert after is not None
        self.assertNotIn("position_history", after)
        self.assertFalse(state.has_changes())

    def test_a_burst_is_cut_to_the_update_cap_and_says_so(self) -> None:
        state = make_state()
        for i in range(UPDATE_ROWS + 25):
            trade(state, i + 1, T0 + i * 100, "1", tag=f"t{i}")
        update = state.flush(NOW)
        assert update is not None
        block = update["position_history"]
        self.assertEqual(len(block["rows"]), UPDATE_ROWS)
        self.assertTrue(block["cut"])
        self.assertEqual(block["total"], UPDATE_ROWS + 25)
        self.assertEqual(without_rev(block["rows"][0]), state.history.newest(1)[0])

    def test_a_reset_is_delivered_as_a_fresh_snapshot_without_old_rows(self) -> None:
        state = make_state()
        near_trade(state)
        state.set_node_info("demo", True, "demo:pe-other-0000:" + str(RUN1 + 5000), now=NOW)
        self.assertTrue(state.consume_reset())
        self.assertEqual(state.snapshot(NOW)["position_history"]["rows"], [])
        update = state.flush(NOW, force=True)
        assert update is not None
        self.assertNotIn("position_history", update)

    def test_it_works_in_a_real_mode_too(self) -> None:
        state = make_state(paper=False)
        near_trade(state)
        self.assertEqual(len(state.history), 1)
        self.assertFalse(state.snapshot(NOW)["status"]["paper"])


class TestJournalSeed(unittest.TestCase):
    """
    Paper mode: after a dashboard restart the history is rebuilt from the session's journal (the whole
    session), then the stream replay adds nothing twice.
    """

    def first(self) -> tuple[FakeRedis, Rig]:
        redis = FakeRedis()
        rig = Rig(redis)
        rig.epoch(EPOCH1)
        return redis, rig

    def restart(self, redis: FakeRedis) -> Rig:
        again = Rig(redis)  # a new process: empty state, loads the live session
        again.epoch(EPOCH1)
        return again

    def trades(self, state: DashboardState) -> None:
        near_trade(state)
        trade(state, 5, T0 + 300, "4", sid=OTHER, inst=INST, side="LONG", tag="b")
        trade(state, 9, T0 + 500, "-2", sid=SID, inst=LINK, side="SHORT", tag="c")

    def test_the_rows_come_back_the_same_from_the_journal(self) -> None:
        redis, one = self.first()
        self.trades(one.state)
        one.flush()
        live = one.state.history.newest(10)
        two = self.restart(redis)
        self.assertEqual(len(two.state.history), 0)
        self.assertTrue(two.state.restore_history())
        self.assertFalse(two.state.restore_history(), "once")
        seeded = two.state.history.newest(10)
        self.assertEqual(len(seeded), 3)
        self.assertEqual(seeded, live)  # every figure, fees and the peak size included
        link = next(
            r
            for r in seeded
            if r["instrument_id"] == LINK and r["side"] == "SHORT" and r["ts_closed"] == T0 + 151
        )
        self.assertEqual(link["realized_pnl"], money("-3.89153800"))
        self.assertEqual(link["fees"], money("0.57153800"))
        self.assertEqual(link["quantity"], "41.5")
        self.assertTrue(two.state.consume_reset(), "clients get a fresh snapshot")

    def test_a_replay_beside_the_seed_adds_no_row_twice(self) -> None:
        redis, one = self.first()
        self.trades(one.state)
        one.flush()
        two = self.restart(redis)
        two.state.restore_history()
        before = two.state.history.newest(10)
        for event in (
            fill(1, T0, "SELL", "41.5", "12.480", "0.28485600"),
            opened(T0, realized_pnl=money("-0.28485600")),
            fill(2, T0 + 151, "BUY", "41.5", "12.560", "0.28668200"),
            closed(
                T0 + 151,
                "-3.89153800",
                peak_quantity="41.5",
                avg_px_open="12.480",
                avg_px_close="12.560",
                last_px="12.560",
                ts_opened=ns(T0),
            ),
        ):
            two.state.apply(event, now=NOW, seeded=True, entry_ms=int(NOW * 1000))
        self.assertEqual(len(two.state.history), 3)
        self.assertEqual(two.state.history.newest(10), before)
        self.assertEqual(two.state.history.dropped, 0)

    def test_the_replay_completes_what_the_journal_row_lacks(self) -> None:
        redis, one = self.first()
        one.state.apply(opened(T0), now=NOW)  # its fills never reached the journal
        one.state.apply(closed(T0 + 151, "-9", peak_quantity="41.5", ts_opened=ns(T0)), now=NOW)
        one.flush()
        two = self.restart(redis)
        two.state.restore_history()
        self.assertIsNone(two.state.history.newest(1)[0]["fees"])
        two.state.apply(fill(1, T0, "SELL", "41.5", "12.480", "0.5"), now=NOW)
        two.state.apply(opened(T0), now=NOW)
        two.state.apply(fill(2, T0 + 151, "BUY", "41.5", "12.560", "0.6"), now=NOW)
        two.state.apply(closed(T0 + 151, "-9", peak_quantity="41.5", ts_opened=ns(T0)), now=NOW)
        self.assertEqual(len(two.state.history), 1)
        self.assertEqual(two.state.history.newest(1)[0]["fees"], money("1.1"))

    def test_a_position_open_at_the_restart_closes_live_into_the_same_list(self) -> None:
        redis, one = self.first()
        trade(one.state, 1, T0, "3", tag="a")
        one.state.apply(fill(7, T0 + 200, "BUY", "10", "3", "0.1"), now=NOW)
        one.state.apply(opened(T0 + 200, "LONG", "10", "3", tag="open"), now=NOW)  # still open
        one.flush()
        two = self.restart(redis)
        two.state.restore_history()
        self.assertEqual(len(two.state.history), 1)
        two.state.apply(
            opened(T0 + 200, "LONG", "10", "3", tag="open"), now=NOW, seeded=True
        )  # replayed
        two.state.apply(fill(8, T0 + 260, "SELL", "10", "3.1", "0.1"), now=NOW)
        two.state.apply(
            closed(T0 + 260, "1", tag="open", peak_quantity="10", avg_px_close="3.1"), now=NOW
        )
        rows = two.state.history.newest(5)
        self.assertEqual([r["realized_pnl"]["amount"] for r in rows], ["1", "3"])
        self.assertEqual(rows[0]["side"], "LONG")
        self.assertEqual(rows[0]["quantity"], "10")

    def test_a_corrupt_or_truncated_journal_line_is_skipped(self) -> None:
        redis, one = self.first()
        self.trades(one.state)
        one.flush()
        key = next(k for k in redis.lists if ":rec:" in k)
        redis.lists[key].insert(2, "{not json")
        redis.lists[key].insert(5, '{"k":"position","eid":"x","ts":')
        redis.lists[key].append("[1, 2]")
        redis.lists[key].append('{"k":"position","event":"PositionClosed"}')  # no eid, no position
        two = self.restart(redis)
        two.state.restore_history()
        self.assertEqual(two.state.history.newest(10), one.state.history.newest(10))

    def test_more_than_1000_closes_keep_the_newest_and_count_the_rest(self) -> None:
        redis, one = self.first()
        for i in range(1100):
            trade(one.state, 10 * i + 1, T0 + i * 100, str(i), tag=f"t{i}")
        one.flush()
        self.assertFalse(one.journal.current.meta["truncated"])  # type: ignore[union-attr]
        two = self.restart(redis)
        two.state.restore_history()
        self.assertEqual(len(two.state.history), 1000)
        self.assertEqual(two.state.history.dropped, 100)
        newest = two.state.history.newest(1)[0]
        self.assertEqual(newest["realized_pnl"]["amount"], "1099")

    def test_the_block_and_the_pnl_table_agree_after_a_restart(self) -> None:
        redis, one = self.first()
        self.trades(one.state)
        trade(one.state, 21, T0 + 700, "0", sid=OTHER, inst=INST, tag="z")
        one.flush()
        two = self.restart(redis)
        two.state.restore_history()
        rows = two.state.history.newest(100)
        table = two.state.pnl_table(NOW)
        self.assertEqual(len(rows), sum(r["trades"] for r in table["strategies"]))
        amounts = [Decimal(r["realized_pnl"]["amount"]) for r in rows]
        self.assertEqual(
            sum(1 for a in amounts if a > 0), sum(r["wins"] for r in table["strategies"])
        )
        self.assertEqual(
            sum(1 for a in amounts if a < 0), sum(r["losses"] for r in table["strategies"])
        )
        realized = sum(Decimal(r["currencies"]["USDT"]["realized"]) for r in table["strategies"])
        self.assertEqual(round(sum(amounts), 4), realized)  # the table rounds to 4 places

    def test_a_new_trading_epoch_still_clears_everything(self) -> None:
        redis, one = self.first()
        self.trades(one.state)
        one.flush()
        two = self.restart(redis)
        two.state.restore_history()
        generation = two.state.history.generation
        two.epoch(EPOCH2, NOW + 90)
        self.assertEqual(len(two.state.history), 0)
        self.assertEqual(two.state.history.generation, generation + 1)
        self.assertIsNone(two.journal.take_history_seed())

    def test_a_seed_of_another_epoch_is_not_taken(self) -> None:
        redis, one = self.first()
        self.trades(one.state)
        one.flush()
        other = Rig(redis)
        other.epoch(EPOCH2, NOW + 90)  # the node already runs the next run
        self.assertFalse(other.state.restore_history())
        self.assertEqual(len(other.state.history), 0)

    def test_without_a_journal_nothing_is_seeded(self) -> None:
        state = make_state(paper=False)
        self.assertFalse(state.restore_history())
        near_trade(state)
        self.assertEqual(len(state.history), 1)

    def test_labels_of_the_session_give_the_deployment(self) -> None:
        redis, one = self.first()
        one.state.set_strategy_labels(
            {
                SID: {
                    "name": "LINK Scalper",
                    "version": 4,
                    "deployment_id": "dep-1",
                    "instrument_id": LINK,
                }
            },
            EPOCH1,
        )
        near_trade(one.state)
        one.flush()
        two = self.restart(redis)
        two.state.restore_history()
        self.assertEqual(two.state.history.newest(1)[0]["deployment_id"], "dep-1")


class TestReviewFixes(unittest.TestCase):
    """
    Review round 1: the seeded peak size, closes of the earlier run, the exit pairing, the incomplete flag.
    """

    def rig(self) -> tuple[FakeRedis, Rig]:
        redis = FakeRedis()
        rig = Rig(redis)
        rig.epoch(EPOCH1)
        return redis, rig

    def restart(self, redis: FakeRedis) -> Rig:
        again = Rig(redis)
        again.epoch(EPOCH1)
        return again

    def partial_close_events(self, with_last_fill: bool = True) -> list[dict[str, Any]]:
        events = [
            fill(1, T0, "BUY", "10", "3", "0.1"),
            opened(T0, "LONG", "10", "3"),
            fill(2, T0 + 10, "SELL", "9", "3.1", None),  # a fill without a commission
            changed(T0 + 10, "LONG", "1"),
        ]
        if with_last_fill:
            events.append(fill(3, T0 + 20, "SELL", "1", "3.1", "0.01"))
        events.append(
            closed(T0 + 20, "0.89", peak_quantity="10", avg_px_close="3.1", ts_opened=ns(T0))
        )
        return events

    def test_the_seeded_size_is_the_peak_even_when_a_fill_has_no_commission(self) -> None:
        redis, one = self.rig()
        for event in self.partial_close_events():
            one.state.apply(event, now=NOW)
        one.flush()
        live = one.state.history.newest(1)[0]
        two = self.restart(redis)
        two.state.restore_history()
        seeded = two.state.history.newest(1)[0]
        self.assertEqual((live["quantity"], seeded["quantity"]), ("10", "10"))
        self.assertEqual(seeded["return_pct"], live["return_pct"])
        self.assertIsNone(seeded["fees"])  # one fill has no commission: still never a guess

    def test_without_the_closing_fill_the_peak_comes_from_the_position_records(self) -> None:
        redis, one = self.rig()
        for event in self.partial_close_events(with_last_fill=False):
            one.state.apply(event, now=NOW)
        one.flush()
        two = self.restart(redis)
        two.state.restore_history()
        self.assertEqual(two.state.history.newest(1)[0]["quantity"], "10")

    def test_an_inexact_size_is_null_and_the_replay_completes_it(self) -> None:
        redis, one = self.rig()
        one.state.apply(fill(2, T0 + 20, "SELL", "1", "3.1", "0.01"), now=NOW)
        one.state.apply(
            closed(T0 + 20, "0.89", peak_quantity="10", avg_px_open="3", ts_opened=ns(T0)), now=NOW
        )
        one.flush()
        two = self.restart(redis)
        two.state.restore_history()
        row = two.state.history.newest(1)[0]
        self.assertIsNone(row["quantity"])  # never the last tracked size
        self.assertIsNone(row["return_pct"])
        two.state.apply(
            closed(T0 + 20, "0.89", peak_quantity="10", avg_px_open="3", ts_opened=ns(T0)),
            now=NOW,
            seeded=True,
        )
        row = two.state.history.newest(1)[0]
        self.assertEqual(row["quantity"], "10")
        self.assertEqual(row["return_pct"], "2.9667")

    def test_closes_of_the_earlier_run_are_not_rows_of_this_session(self) -> None:
        for epoch_first in (False, True):
            redis = FakeRedis()
            rig = Rig(redis)
            if epoch_first:
                rig.epoch(EPOCH1)
            old = RUN1 - 1000
            for ts, tag in ((old, "old"), (RUN1 + 100, "new")):
                trade(rig.state, int(ts) % 1000, ts, "1", tag=tag)
            if not epoch_first:
                rig.epoch(EPOCH1)
                rig.state.restore_history()  # what the consumer does every tick
            rows = rig.state.history.newest(10)
            self.assertEqual([r["ts_closed"] for r in rows], [RUN1 + 160], epoch_first)
            table = rig.state.pnl_table(NOW)
            self.assertEqual(sum(r["trades"] for r in table["strategies"]), len(rows))

    def test_exit_reasons_go_to_the_closest_trade_in_any_arrival_order(self) -> None:
        state = make_state()
        trade(state, 1, T0, "1", tag="a")  # closes at T0 + 60
        trade(state, 2, T0 + 3, "1", tag="b")  # closes at T0 + 63
        state.apply(exit_message(T0 + 63, "B: stop loss"), now=T0 + 70)
        state.apply(exit_message(T0 + 60, "A: take profit"), now=T0 + 70)
        reasons = {r["ts_closed"]: r["exit_reason"] for r in state.history.newest(5)}
        self.assertEqual(reasons, {T0 + 60: "A: take profit", T0 + 63: "B: stop loss"})
        # the same with the entries arriving in the order of the trades
        other = make_state()
        trade(other, 1, T0, "1", tag="a")
        trade(other, 2, T0 + 3, "1", tag="b")
        other.apply(exit_message(T0 + 60, "A: take profit"), now=T0 + 70)
        other.apply(exit_message(T0 + 63, "B: stop loss"), now=T0 + 70)
        self.assertEqual(
            {r["ts_closed"]: r["exit_reason"] for r in other.history.newest(5)}, reasons
        )

    def test_a_reason_is_taken_back_when_a_closer_trade_appears(self) -> None:
        state = make_state()
        trade(state, 1, T0, "1", tag="a")  # closes at T0 + 60, no telemetry yet
        state.apply(exit_message(T0 + 64, "B: signal exit"), now=T0 + 70)
        self.assertEqual(
            state.history.newest(1)[0]["exit_reason"], "B: signal exit"
        )  # the only candidate
        trade(state, 2, T0 + 4.5, "1", tag="b")  # closes at T0 + 64.5: it is the closer one
        reasons = {r["ts_closed"]: r["exit_reason"] for r in state.history.newest(5)}
        self.assertEqual(reasons, {T0 + 60: None, T0 + 64.5: "B: signal exit"})

    def test_an_exit_of_another_coin_does_not_match(self) -> None:
        state = make_state()
        trade(state, 1, T0, "1", tag="a", inst=INST)  # BTC trade of the strategy
        state.apply(exit_message(T0 + 60, "LINK exit"), now=T0 + 70)  # the entry says LINK
        self.assertIsNone(state.history.newest(1)[0]["exit_reason"])

    def test_the_pairing_is_cheap_with_many_rows_and_many_exit_messages(self) -> None:
        import time

        state = make_state()
        for i in range(400):
            state.history.add(
                {
                    "id": f"x{i}",
                    "strategy_id": SID,
                    "instrument_id": LINK,
                    "ts_closed": T0 + i * 40.0,
                    "exit_reason": None,
                }
            )
        started = time.perf_counter()
        for i in range(200):
            state.apply(exit_message(T0 + i * 40.0 + 1, f"exit {i}"), now=T0 + 20_000)
        self.assertLess(time.perf_counter() - started, 2.0)
        self.assertGreater(sum(1 for r in state.history.newest(400) if r["exit_reason"]), 40)

    def test_a_truncated_journal_marks_the_list_incomplete(self) -> None:
        redis, one = self.rig()
        near_trade(one.state)
        one.flush()
        two = self.restart(redis)
        two.journal.current.meta["truncated"] = True  # type: ignore[union-attr]
        two.state.restore_history()
        self.assertTrue(two.state.history.incomplete)
        self.assertTrue(two.state.snapshot(NOW)["position_history"]["incomplete"])
        two.epoch(EPOCH2, NOW + 90)
        self.assertFalse(two.state.history.incomplete)


class TestReviewRound2(unittest.TestCase):
    def flip_events(self, separate_fills: bool) -> list[dict[str, Any]]:
        events = [
            fill(1, T0, "BUY", "10", "3", "0.1"),
            opened(T0, "LONG", "10", "3", tag="a"),
        ]
        if separate_fills:
            events += [
                fill(2, T0 + 30, "SELL", "10", "3.1", "0.1"),
                closed(
                    T0 + 30, "1", tag="a", peak_quantity="10", avg_px_close="3.1", ts_opened=ns(T0)
                ),
                fill(3, T0 + 30, "SELL", "20", "3.1", "0.2"),
            ]
        else:  # one SELL of 30 closes the long and opens the short
            events += [
                fill(2, T0 + 30, "SELL", "30", "3.1", "0.3"),
                closed(
                    T0 + 30, "1", tag="a", peak_quantity="10", avg_px_close="3.1", ts_opened=ns(T0)
                ),
            ]
        events += [
            opened(T0 + 30, "SHORT", "20", "3.1", tag="b"),
            fill(9, T0 + 90, "BUY", "20", "3", "0.2"),
            closed(
                T0 + 90, "2", tag="b", peak_quantity="20", avg_px_close="3", ts_opened=ns(T0 + 30)
            ),
        ]
        return events

    def test_a_flip_gives_each_trade_its_own_size_after_a_restart(self) -> None:
        for separate in (False, True):
            redis = FakeRedis()
            one = Rig(redis)
            one.epoch(EPOCH1)
            for event in self.flip_events(separate):
                one.state.apply(event, now=NOW)
            one.flush()
            live = one.state.history.newest(5)
            two = Rig(redis)
            two.epoch(EPOCH1)
            two.state.restore_history()
            seeded = two.state.history.newest(5)
            self.assertEqual([r["quantity"] for r in live], ["20", "10"], separate)
            self.assertEqual([r["quantity"] for r in seeded], ["20", "10"], separate)
            self.assertEqual(
                [r["return_pct"] for r in seeded], [r["return_pct"] for r in live], separate
            )

    def test_the_nodes_peak_replaces_a_differing_seeded_size(self) -> None:
        state = make_state()
        state.history.add(
            {
                "id": "x",
                "strategy_id": SID,
                "ts_closed": T0,
                "quantity": "20",
                "return_pct": "1.5",
                "exit_reason": None,
            }
        )
        state.history.complete({"id": "x", "quantity": "10", "return_pct": "3.0"}, node_peak=True)
        row = state.history.newest(1)[0]
        self.assertEqual((row["quantity"], row["return_pct"]), ("10", "3.0"))
        state.history.complete(
            {"id": "x", "quantity": "99", "return_pct": "9"}
        )  # not the node's: filled only
        self.assertEqual(state.history.newest(1)[0]["quantity"], "10")

    def test_a_row_whose_exit_entry_left_the_lookback_keeps_its_reason(self) -> None:
        state = make_state()
        trade(state, 1, T0, "1", tag="a")  # closes at T0 + 60
        state.apply(exit_message(T0 + 60, "first exit"), now=T0 + 70)
        self.assertEqual(state.history.newest(1)[0]["exit_reason"], "first exit")
        for i in range(61):  # other log entries push it out of the newest 60
            note = exit_message(T0 + 2000 + i)
            note["msg"]["e"] = "entry"
            state.apply(note, now=T0 + 2100)
        state.apply(exit_message(T0 + 62, "unrelated exit"), now=T0 + 2100)
        self.assertEqual(state.history.newest(1)[0]["exit_reason"], "first exit")


class TestRowVersion(unittest.TestCase):
    """
    Patch D51, item 3 (dashboard side): every row on the wire carries `rev`, a number that grows each
    time the row is added or changed, so a client can keep the newer of two copies of a row.
    """

    def test_every_row_of_the_snapshot_an_update_and_a_page_carries_rev_as_its_last_key(
        self,
    ) -> None:
        state = make_state()
        trade(state, 1, T0, "1", tag="a")
        block = state.history_block()
        page = state.history_page(10, 0, strategy_id=None, instrument_id=None, now=NOW)
        update = state.flush(NOW, force=True)["position_history"]  # type: ignore[index]
        for rows in (block["rows"], page["rows"], update["rows"]):
            self.assertEqual(len(rows), 1)
            self.assertEqual(list(rows[0])[-1], "rev")
            self.assertIsInstance(rows[0]["rev"], int)
        self.assertEqual(block["rows"][0]["rev"], page["rows"][0]["rev"])
        self.assertEqual(block["rows"][0]["rev"], update["rows"][0]["rev"])
        json.dumps(block, allow_nan=False)
        self.assertNotIn("rev", state.history.newest(1)[0])  # the held rows do not carry it

    def test_a_changed_row_gets_a_larger_rev(self) -> None:
        state = make_state()
        trade(state, 1, T0, "1", tag="a")
        first = state.history_block()["rows"][0]["rev"]
        state.apply(exit_message(T0 + 60, "stop loss"), now=T0 + 61)
        second = state.history_block()["rows"][0]
        self.assertEqual(second["exit_reason"], "stop loss")
        self.assertGreater(second["rev"], first)
        trade(state, 2, T0 + 500, "2", tag="b")
        newer = {r["id"]: r["rev"] for r in state.history_block()["rows"]}
        self.assertEqual(
            sorted(newer.values())[0], second["rev"]
        )  # the unchanged row keeps its own
        self.assertGreater(max(newer.values()), second["rev"])

    def test_rev_never_goes_back_across_a_reset(self) -> None:
        state = make_state()
        trade(state, 1, T0, "1", tag="a")
        before = state.history_block()["rows"][0]["rev"]
        state.history.reset()
        trade(state, 2, T0 + 500, "2", tag="b")
        self.assertGreater(state.history_block()["rows"][0]["rev"], before)

    def test_rev_never_goes_back_across_a_reset_even_with_a_stopped_clock(self) -> None:
        from unittest import mock

        history = PositionHistory()
        with mock.patch("dashboard.position_history.time.time", return_value=1.0):
            for i in range(3):
                history.add({"id": f"a{i}", "ts_closed": T0 + i})
            before = max(r["rev"] for r in history.stamp(history.rows))
            history.reset()
            history.add({"id": "b", "ts_closed": T0})
            self.assertGreater(history.stamp(history.rows)[0]["rev"], before)

    def test_a_replay_that_completes_a_seeded_row_raises_its_rev(self) -> None:
        history = PositionHistory()
        history.add({"id": "x", "ts_closed": T0, "fees": None, "exit_reason": None})
        first = history.stamp(history.rows)[0]["rev"]
        history.complete({"id": "x", "fees": money("1")})
        (row,) = history.stamp(history.rows)
        self.assertEqual(row["fees"], money("1"))
        self.assertGreater(row["rev"], first)
        history.complete({"id": "x", "fees": money("1")})  # nothing new: the version stays
        self.assertEqual(history.stamp(history.rows)[0]["rev"], row["rev"])

    def test_a_dropped_row_takes_its_version_with_it(self) -> None:
        state = make_state()
        state.history.max_rows = 2
        for i in range(5):
            trade(state, i + 1, T0 + i * 100, str(i), tag=f"t{i}")
        self.assertEqual(len(state.history._rev), 2)


class TestExitPairMemory(unittest.TestCase):
    """
    Patch D51, item 1: a row that was paired with an exit entry keeps its reason when the entry has
    scrolled out of the lookback, even if a later trade's entry has the very same text.
    """

    def flood(self, state: DashboardState, at: float, count: int = 61) -> None:
        for i in range(
            count
        ):  # log entries that are not exits push the older ones out of the newest 60
            note = exit_message(at + i * 0.01)
            note["msg"]["e"] = "entry"
            state.apply(note, now=at + 10)

    def test_the_reviewers_probe_identical_texts_three_seconds_apart(self) -> None:
        state = make_state()
        trade(state, 1, T0, "1", tag="a")  # A closes at T0 + 60
        state.apply(exit_message(T0 + 60, "stop loss"), now=T0 + 61)
        self.flood(state, T0 + 61)  # more than 60 entries in about a second
        trade(state, 2, T0 + 3, "2", tag="b")  # B closes at T0 + 63
        state.apply(exit_message(T0 + 63, "stop loss"), now=T0 + 64)  # B's own entry
        rows = {r["realized_pnl"]["amount"]: r for r in state.history.newest(5)}
        self.assertEqual(rows["1"]["exit_reason"], "stop loss")  # A keeps its own
        self.assertEqual(rows["2"]["exit_reason"], "stop loss")  # B has its own

    def test_a_settled_row_takes_no_entry_from_the_trade_it_does_not_own(self) -> None:
        state = make_state()
        trade(state, 1, T0, "1", tag="a")
        state.apply(exit_message(T0 + 60, "stop loss"), now=T0 + 61)
        self.flood(state, T0 + 61)
        trade(state, 2, T0 + 3, "2", tag="b")  # B closes at T0 + 63, no entry of its own yet
        state.apply(exit_message(T0 + 63.5, "take profit"), now=T0 + 64)
        rows = {r["realized_pnl"]["amount"]: r for r in state.history.newest(5)}
        self.assertEqual(rows["1"]["exit_reason"], "stop loss")
        self.assertEqual(rows["2"]["exit_reason"], "take profit")

    def test_a_row_without_an_entry_is_never_given_one_it_does_not_own(self) -> None:
        state = make_state()
        trade(state, 1, T0, "1", tag="a")
        trade(state, 2, T0 + 3, "2", tag="b")  # A at T0 + 60, B at T0 + 63
        state.apply(exit_message(T0 + 63, "stop loss"), now=T0 + 64)  # closest to B
        rows = {r["realized_pnl"]["amount"]: r for r in state.history.newest(5)}
        self.assertEqual((rows["1"]["exit_reason"], rows["2"]["exit_reason"]), (None, "stop loss"))

    def test_a_settled_row_still_claims_the_entries_closest_to_it(self) -> None:
        """
        Review B1: Z closes at +100.2, A at +100.5. A's entry "tA" (at +100.0) goes to Z, the closer row,
        for now. After 61 other log entries Z's own entry "tZ" (+100.15) arrives. Z is settled (tA left
        the lookback) but still claims tZ, so A is never given it: A stays without a reason, as before D51.
        """
        state = make_state()
        trade(state, 1, T0 + 40.2, "1", tag="z")  # Z closes at T0 + 100.2
        trade(state, 2, T0 + 40.5, "2", tag="a")  # A closes at T0 + 100.5
        state.apply(exit_message(T0 + 100.0, "tA"), now=T0 + 101)
        self.flood(state, T0 + 100.3)
        state.apply(exit_message(T0 + 100.15, "tZ"), now=T0 + 112)
        rows = {r["realized_pnl"]["amount"]: r for r in state.history.newest(5)}
        self.assertEqual(rows["1"]["exit_reason"], "tA")  # Z keeps what it was given
        self.assertIsNone(rows["2"]["exit_reason"])  # never tZ, which is Z's

    def test_a_settled_row_keeps_pointing_at_its_out_of_view_entry_and_keeps_its_reason(
        self,
    ) -> None:
        state = make_state()
        trade(state, 1, T0 + 40.2, "1", tag="z")  # Z closes at T0 + 100.2
        trade(state, 2, T0 + 40.5, "2", tag="a")  # A closes at T0 + 100.5
        state.apply(exit_message(T0 + 100.0, "tA"), now=T0 + 101)  # Z takes it
        self.flood(state, T0 + 100.3)
        state.apply(exit_message(T0 + 100.15, "tZ"), now=T0 + 112)  # Z claims it, is not given it
        rows = {r["realized_pnl"]["amount"]: r for r in state.history.rows}
        z = rows["1"]
        self.assertEqual(z["exit_reason"], "tA")
        pair = state.history.exit_pair(z["id"])
        assert pair is not None
        self.assertEqual(pair[1], T0 + 100.0)  # still the entry that left the lookback, not tZ's
        for k in range(3):  # later pairings change neither the memory nor the reason
            state.apply(exit_message(T0 + 100.1 + k * 0.01, f"later {k}"), now=T0 + 113)
            self.assertEqual(z["exit_reason"], "tA", k)
            self.assertEqual(state.history.exit_pair(z["id"]), pair, k)

    def test_with_fewer_than_sixty_entries_the_reasons_are_plain_closest_first_pairing(
        self,
    ) -> None:
        import random

        rng = random.Random(5)
        for case in range(25):
            state = make_state()
            times = sorted(T0 + 100 + rng.uniform(0, 12) for _ in range(5))
            log: list[tuple[float, str]] = []
            ops = [("trade", t) for t in times] + [
                ("exit", T0 + 100 + rng.uniform(0, 12)) for _ in range(6)
            ]
            rng.shuffle(ops)
            closes: list[float] = []
            for k, (kind, t) in enumerate(ops):
                if kind == "trade":
                    trade(state, k + 1, t - 60, str(k), tag=f"c{case}-{k}")
                    closes.append(t)
                else:
                    text = f"e{k}"
                    log.append((t, text))
                    state.apply(exit_message(t, text), now=T0 + 200)
            pairs = sorted(
                (abs(c - t), c, t, text) for c in closes for t, text in log if abs(c - t) <= 5.0
            )
            want: dict[float, str] = {}
            used: set[str] = set()
            for _, c, _, text in pairs:
                if c not in want and text not in used:
                    want[c] = text
                    used.add(text)
            got = {round(r["ts_closed"], 3): r["exit_reason"] for r in state.history.rows}
            self.assertEqual(got, {round(c, 3): want.get(c) for c in closes}, case)

    def test_a_closer_trade_still_takes_an_entry_while_it_is_in_view(self) -> None:
        state = make_state()
        trade(state, 1, T0, "1", tag="a")
        state.apply(exit_message(T0 + 62, "stop loss"), now=T0 + 63)  # A, 2 s away
        self.assertEqual(state.history.newest(1)[0]["exit_reason"], "stop loss")
        trade(state, 2, T0 + 2, "2", tag="b")  # B closes at T0 + 62: closer to the same entry
        rows = {r["realized_pnl"]["amount"]: r for r in state.history.newest(5)}
        self.assertEqual((rows["1"]["exit_reason"], rows["2"]["exit_reason"]), (None, "stop loss"))

    def test_the_memory_is_bounded_by_the_rows_and_leaves_with_them(self) -> None:
        state = make_state()
        state.history.max_rows = 3
        for i in range(6):
            trade(state, i + 1, T0 + i * 100, str(i), tag=f"t{i}")
            state.apply(exit_message(T0 + i * 100 + 60, f"exit {i}"), now=T0 + i * 100 + 61)
        self.assertEqual(len(state.history), 3)
        self.assertLessEqual(len(state.history._exit_pair), 3)
        self.assertEqual({r["id"] for r in state.history.rows}, set(state.history._exit_pair))
        state.history.reset()
        self.assertEqual(state.history._exit_pair, {})


def label(dep: str | None, name: str = "LINK Scalper") -> dict[str, Any]:
    out: dict[str, Any] = {"name": name, "version": 1, "instrument_id": LINK}
    if dep is not None:
        out["deployment_id"] = dep
    return out


class TestSeededDeploymentOfAReusedStrategyId(unittest.TestCase):
    """
    Patch D51, item 2: one strategy id used by deployment A, stopped, then reused by deployment B in the
    same paper session. After a dashboard restart each seeded row belongs to the deployment that was
    running when the position closed (the one the P&L table counts the trade under).
    """

    def reused(self) -> tuple[FakeRedis, Rig]:
        redis = FakeRedis()
        one = Rig(redis)
        one.epoch(EPOCH1)
        one.state.set_strategy_labels({SID: label("dep-A")}, EPOCH1)
        trade(one.state, 1, T0, "1", tag="a")
        trade(one.state, 2, T0 + 100, "2", tag="b")
        one.state.set_strategy_labels({SID: label("dep-B")}, EPOCH1)  # A stopped, B reuses the id
        trade(one.state, 3, T0 + 200, "3", tag="c")
        trade(one.state, 4, T0 + 300, "4", tag="d")
        one.flush()
        return redis, one

    def restart(self, redis: FakeRedis) -> Rig:
        again = Rig(redis)
        again.epoch(EPOCH1)
        return again

    @staticmethod
    def by_result(state: DashboardState) -> dict[str, str | None]:
        return {r["realized_pnl"]["amount"]: r["deployment_id"] for r in state.history.newest(9)}

    def test_each_seeded_row_keeps_the_deployment_it_closed_under(self) -> None:
        redis, one = self.reused()
        live = self.by_result(one.state)
        self.assertEqual(live, {"1": "dep-A", "2": "dep-A", "3": "dep-B", "4": "dep-B"})
        two = self.restart(redis)
        two.state.restore_history()
        self.assertEqual(self.by_result(two.state), live)

    def test_the_seeded_rows_and_the_pnl_table_agree_on_the_deployments(self) -> None:
        redis, one = self.reused()
        two = self.restart(redis)
        two.state.restore_history()
        table = two.state.pnl_table(NOW)["strategies"]
        trades_by_dep = {r["deployment_id"]: r["trades"] for r in table}
        # Patch D53: the replaced deployment's row is in the ledger now, not in the live table
        for entry in two.journal.ledger.entries.values():
            trades_by_dep[entry["deployment_id"]] = entry["trades"]
        seeded: dict[str | None, int] = {}
        for dep in self.by_result(two.state).values():
            seeded[dep] = seeded.get(dep, 0) + 1
        self.assertEqual(seeded, trades_by_dep)

    def test_records_from_before_the_patch_get_a_deployment_only_when_it_is_certain(self) -> None:
        redis, one = self.reused()
        two = self.restart(redis)
        for rec in two.journal.current.history_records:  # type: ignore[union-attr]
            rec.pop("dep", None)  # written by the earlier version of the journal
        two.state.restore_history()
        # two deployments used the id: nothing says which one closed which trade
        self.assertEqual(self.by_result(two.state), {"1": None, "2": None, "3": None, "4": None})

    def test_old_records_of_a_session_with_one_deployment_keep_it(self) -> None:
        redis = FakeRedis()
        one = Rig(redis)
        one.epoch(EPOCH1)
        one.state.set_strategy_labels({SID: label("dep-A")}, EPOCH1)
        trade(one.state, 1, T0, "1", tag="a")
        one.flush()
        two = self.restart(redis)
        for rec in two.journal.current.history_records:  # type: ignore[union-attr]
            rec.pop("dep", None)
        two.state.restore_history()
        self.assertEqual(self.by_result(two.state), {"1": "dep-A"})

    def test_a_close_before_any_label_takes_the_deployment_its_segment_adopted(self) -> None:
        redis = FakeRedis()
        one = Rig(redis)
        one.epoch(EPOCH1)
        trade(one.state, 1, T0, "1", tag="a")  # the node status was not heard yet
        one.state.set_strategy_labels({SID: label("dep-B")}, EPOCH1)
        trade(one.state, 2, T0 + 100, "2", tag="b")
        one.flush()
        two = self.restart(redis)
        two.state.restore_history()
        got = self.by_result(two.state)
        self.assertEqual(got["2"], "dep-B")
        # the first trade was booked to the segment that later adopted dep-B (the P&L table counts
        # it there too), so the answer is the same one the table gives
        table = two.state.pnl_table(NOW)["strategies"]
        self.assertEqual({r["deployment_id"] for r in table}, {"dep-B"})
        self.assertEqual(got["1"], "dep-B")

    def test_malformed_stored_values_give_none_and_never_break_the_seed(self) -> None:
        from dashboard.position_history import rows_from_records

        rec = {
            "k": "position",
            "event": "PositionClosed",
            "eid": "PositionClosed:P-1:1",
            "ts": T0,
            "position_id": "P-1",
            "strategy_id": SID,
            "instrument_id": LINK,
        }
        for dep in (7, ["x"], {"a": 1}, "", None, True):
            (row,) = rows_from_records([{**rec, "dep": dep}], {}, lambda *_: None, {})
            self.assertIsNone(row["deployment_id"], repr(dep))
        for segments in (
            {"a": 5, "b": None, "c": {"sid": SID, "dep": 9}, "d": {"sid": SID, "dep": ""}},
            {"a": {"sid": SID, "dep": "dep-1"}, "b": {"sid": SID, "dep": "dep-2"}},
        ):
            (row,) = rows_from_records([rec], {}, lambda *_: None, segments)
            self.assertIsNone(row["deployment_id"])
        (row,) = rows_from_records(
            [rec], {}, lambda *_: None, {"a": {"sid": SID, "dep": "dep-1"}, "b": 4}
        )
        self.assertEqual(row["deployment_id"], "dep-1")
        (row,) = rows_from_records([{**rec, "dep": "dep-9"}], {}, lambda *_: None, {})
        self.assertEqual(row["deployment_id"], "dep-9")

    def test_a_malformed_stored_segment_table_keeps_the_restored_rows(self) -> None:
        for bad in ([1, 2], "x", 5, None):
            redis, one = self.reused()
            two = self.restart(redis)
            two.journal.current.segs.data["info"] = bad  # type: ignore[union-attr]
            for rec in two.journal.current.history_records:  # type: ignore[union-attr]
                rec.pop("dep", None)
            two.state.restore_history()  # must not raise
            self.assertEqual(
                self.by_result(two.state), {"1": None, "2": None, "3": None, "4": None}, bad
            )

    def test_a_session_with_no_label_at_all_gives_none(self) -> None:
        redis = FakeRedis()
        one = Rig(redis)
        one.epoch(EPOCH1)
        trade(one.state, 1, T0, "1", tag="a")
        one.flush()
        two = self.restart(redis)
        two.state.restore_history()
        self.assertEqual(self.by_result(two.state), {"1": None})


@unittest.skipUnless(HAVE_FASTAPI, "needs the dashboard's dependencies (run in the image)")
class TestEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        from dashboard.app import create_app

        self.app = create_app(load_config({}), start_consumer=False)
        self.state: DashboardState = self.app.state.dashboard
        self.state.set_node_info("demo", True, EPOCH1, now=NOW)
        for i in range(12):
            trade(
                self.state,
                i + 1,
                T0 + i * 100,
                str(i),
                sid=SID if i % 3 else OTHER,
                inst=LINK if i % 2 else INST,
                tag=f"t{i}",
            )

    def get(self, query: str = "", host: str = "localhost") -> tuple[int, Any]:
        return asyncio.run(asgi_get(self.app, "/api/positions/history", query, host))

    def test_newest_first_with_the_envelope(self) -> None:
        status, body = self.get()
        self.assertEqual(status, 200)
        self.assertEqual((body["total"], body["held"], body["dropped"]), (12, 12, 0))
        self.assertEqual((body["limit"], body["offset"], body["capacity"]), (100, 0, 1000))
        self.assertEqual(body["generation"], self.state.history.generation)
        self.assertEqual(body["trading_epoch"], EPOCH1)
        self.assertTrue(body["paper"])
        self.assertIn("server_time", body)
        amounts = [int(r["realized_pnl"]["amount"]) for r in body["rows"]]
        self.assertEqual(amounts, list(range(11, -1, -1)))

    def test_paging(self) -> None:
        _, first = self.get("limit=5")
        _, second = self.get("limit=5&offset=5")
        _, last = self.get("limit=5&offset=10")
        self.assertEqual([len(first["rows"]), len(second["rows"]), len(last["rows"])], [5, 5, 2])
        ids = [r["id"] for body in (first, second, last) for r in body["rows"]]
        self.assertEqual(len(set(ids)), 12)
        self.assertEqual(self.get("limit=5&offset=500")[1]["rows"], [])
        self.assertEqual(self.get("limit=500")[0], 200)

    def test_filters(self) -> None:
        _, body = self.get(f"strategy_id={OTHER}")
        self.assertEqual({r["strategy_id"] for r in body["rows"]}, {OTHER})
        self.assertEqual(body["total"], 4)
        _, body = self.get(f"instrument_id={LINK}")
        self.assertEqual({r["instrument_id"] for r in body["rows"]}, {LINK})
        _, body = self.get(f"instrument_id={LINK}&strategy_id={SID}&limit=2")
        self.assertEqual((len(body["rows"]), body["total"]), (2, 4))
        _, body = self.get("strategy_id=GraphStrategy-999")
        self.assertEqual((body["rows"], body["total"], body["held"]), ([], 0, 12))

    def test_every_bad_query_is_a_422(self) -> None:
        for query in (
            "limit=0",
            "limit=501",
            "limit=-1",
            "limit=1.5",
            "limit=abc",
            "limit=%D9%A1",  # an Arabic-Indic digit
            "limit=" + "9" * 5000,
            "offset=-1",
            "offset=10001",
            "offset=x",
            "offset=" + "9" * 5000,
            "strategy_id=a b",
            "strategy_id=" + "a" * 65,
            "strategy_id=%3Cscript%3E",
            "instrument_id=btcusdt",
            "instrument_id=BTCUSDT-LINEAR",
            "instrument_id=../../etc",
            "instrument_id=BTCUSDT-LINEAR.BYBIT%0A",
        ):
            status, body = self.get(query)
            self.assertEqual(status, 422, query)
            self.assertEqual(body["error"], "bad_request", query)

    def test_get_only_and_behind_the_host_guard(self) -> None:
        from dashboard.app import create_app

        methods = {
            route.path: sorted(route.methods or ())
            for route in create_app(load_config({}), start_consumer=False).routes
            if route.path.startswith("/api/positions")  # type: ignore[attr-defined]
        }
        self.assertEqual(methods, {"/api/positions/history": ["GET"]})
        self.assertEqual(self.get(host="evil.example")[0], 400)

    def test_the_snapshot_endpoint_has_the_block(self) -> None:
        status, body = asyncio.run(asgi_get(self.app, "/api/state"))
        self.assertEqual(status, 200)
        self.assertEqual(body["position_history"]["total"], 12)


class TestNginx(unittest.TestCase):
    CONF = Path(__file__).parents[1] / "platform/web/nginx/default.conf"

    @unittest.skipUnless(CONF.exists(), "the nginx configuration is not part of this image")
    def test_the_location_is_get_only_behind_the_login_like_the_equity_one(self) -> None:
        conf = self.CONF.read_text(encoding="utf-8")

        def block(head: str) -> list[str]:
            start = conf.index(head)
            text = conf[start : conf.index("\n    }", start)]
            return [ln.strip() for ln in text.splitlines()[1:] if ln.strip()]

        mine = block("location = /monitor/api/positions/history {")
        self.assertIn("limit_except GET { deny all; }", mine)
        self.assertIn("auth_request /_auth;", mine)
        self.assertIn("proxy_pass $dash_upstream;", mine)
        self.assertIn("set $dash_upstream http://dashboard:8080;", mine)
        # the same directives, headers and limits as the equity location
        self.assertEqual(mine, block("location = /monitor/api/equity {"))

    @unittest.skipUnless(CONF.exists(), "the nginx configuration is not part of this image")
    def test_nothing_else_under_monitor_is_open(self) -> None:
        conf = self.CONF.read_text(encoding="utf-8")
        locations = [
            line.strip()
            for line in conf.splitlines()
            if line.strip().startswith("location") and "/monitor/" in line
        ]
        self.assertEqual(
            sorted(locations),
            sorted(
                [
                    "location = /monitor/ws {",
                    "location = /monitor/api/state {",
                    "location = /monitor/api/candles {",
                    'location ~ "^/monitor/api/paper-sessions(/[0-9]{9,12}-[A-Za-z0-9_-]{1,40})?$" {',
                    "location = /monitor/api/equity {",
                    "location = /monitor/api/positions/history {",
                    'location ~ "^/monitor/api/strategies/pnl(/series)?$" {',
                    'location ~ "^/monitor/api/telemetry/(latest|log|series)$" {',
                    "location /monitor/ {",
                ]
            ),
        )
        tail = conf[conf.index("location /monitor/ {") :]
        self.assertIn("return 404;", tail[: tail.index("}")])


if __name__ == "__main__":
    unittest.main()
