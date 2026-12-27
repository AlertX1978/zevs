"""
Patch D65: what a Realistic result says about each trade, so a live trade can be compared with it.

Every trade row of a Realistic result carries `exit_reason` (as the strategy gave it), `entry_kind` / `exit_kind`
(`candle_close`, `stop` or `target`), `exit_gap` (a stop exit priced from the mark after a gap) and the price each
fill was priced from before the slippage (`entry_reference`, `exit_reference`). A Fast result has none of them.
"""

from __future__ import annotations

import time
import unittest
from types import SimpleNamespace

from platform_worker import fixtures, realistic, runner

from .test_d64_realistic import (
    EXIT_GOLDENS,
    FIVE,
    GOLDEN,
    QUIET_MARKS,
    job_of,
    mark_rows,
    reader_of,
    run_hand,
    with_marks,
)

NEW_KEYS = {
    "exit_reason",
    "entry_kind",
    "exit_kind",
    "exit_gap",
    "entry_reference",
    "exit_reference",
    "exit_level_found",
    "exit_mixed",
}


class TestTheTradeFieldsOfARealisticResult(unittest.TestCase):
    def test_a_stop_exit_says_what_it_was_priced_from(self) -> None:
        marks = mark_rows(with_marks(QUIET_MARKS, {12: (60000.0, 60010.0, 59380.0, 59500.0)}))
        result = run_hand("lvl_long", FIVE, marks)
        trade = result["trades"][0]
        self.assertEqual(trade["entry_kind"], "candle_close")
        self.assertEqual(trade["entry_reference"], 60000.0)  # the candle close, before the 1 bp
        self.assertEqual(trade["entry_price"], 60006.0)
        self.assertEqual(trade["exit_kind"], "stop")
        self.assertTrue(trade["exit_reason"].startswith("stop loss"), trade["exit_reason"])
        self.assertEqual(
            trade["exit_reference"], 59405.9
        )  # the level the mark crossed, before the 5 bp
        self.assertEqual(trade["exit_price"], 59376.1)
        self.assertFalse(trade["exit_gap"])

    def test_a_take_profit_exit_is_a_target(self) -> None:
        marks = mark_rows(with_marks(QUIET_MARKS, {12: (60000.0, 61260.0, 59990.0, 61200.0)}))
        trade = run_hand("lvl_long", FIVE, marks)["trades"][0]
        self.assertEqual(trade["exit_kind"], "target")
        self.assertTrue(trade["exit_reason"].startswith("take profit"))
        self.assertEqual(trade["exit_reference"], 61206.2)

    def test_a_short_has_its_own_references(self) -> None:
        marks = mark_rows(with_marks(QUIET_MARKS, {12: (60000.0, 60700.0, 59990.0, 60500.0)}))
        trade = run_hand("lvl_short", FIVE, marks)["trades"][0]
        self.assertEqual(trade["side"], "SHORT")
        self.assertEqual(trade["entry_reference"], 60000.0)
        self.assertEqual(trade["entry_price"], 59994.0)  # sold 1 bp under the reference
        self.assertEqual(trade["exit_kind"], "stop")
        self.assertEqual(trade["exit_reference"], 60594.0)
        self.assertGreater(trade["exit_price"], trade["exit_reference"])  # bought above it

    def test_a_gap_exit_is_flagged_and_its_reference_is_the_mark(self) -> None:
        all_low = mark_rows([(59300.0, 59300.0, 59300.0, 59300.0)] * 25)
        trade = run_hand("lvl_long", FIVE, all_low)["trades"][0]
        self.assertTrue(trade["exit_gap"])
        self.assertEqual(trade["exit_kind"], "stop")
        self.assertEqual(trade["exit_reference"], 59300.0)
        shown = mark_rows(with_marks(QUIET_MARKS, {12: (60000.0, 60010.0, 59300.0, 59300.0)}))
        seen = run_hand("lvl_long", FIVE, shown)["trades"][0]
        self.assertFalse(seen["exit_gap"])

    def test_an_exit_at_the_end_of_the_run_is_a_candle_close_without_a_stop_reason(self) -> None:
        trade = run_hand("lvl_long", FIVE, mark_rows(QUIET_MARKS))["trades"][0]
        self.assertEqual(trade["exit_kind"], "candle_close")
        self.assertEqual(trade["exit_reference"], 60000.0)
        self.assertFalse(str(trade["exit_reason"] or "").startswith(("stop loss", "take profit")))

    def test_a_fast_result_has_none_of_the_new_fields(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 600)
        job = job_of("lvl_long", instrument, bars)
        job.pop("mode")
        result = runner.execute(job, lambda *_: None, instrument=instrument, bars=bars)
        self.assertGreater(len(result["trades"]), 0)
        for trade in result["trades"]:
            self.assertFalse(NEW_KEYS & set(trade), trade)


class TestATradeOfSeveralOrders(unittest.TestCase):
    def test_the_references_of_chunked_entries_and_exits_are_the_size_weighted_average(
        self,
    ) -> None:
        # `capped_exits` enters and leaves in chunks (an order-notional cap), a candle apart: the average fill price
        # of the entry is the weighted average of the chunks' prices, so the reference must be their average too (a
        # first-chunk-only reference would be dozens of ticks off after a move)
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 1500)
        marks = mark_rows(
            [(float(b.open), float(b.high), float(b.low), float(b.close)) for b in bars]
        )
        result = runner.execute(
            job_of("capped_exits", instrument, bars),
            lambda *_: None,
            instrument=instrument,
            bars=bars,
            mark_reader=reader_of(marks),
        )
        chunked = 0
        for trade in result["trades"]:
            sign = 1 if trade["side"] == "LONG" else -1
            if trade["entry_kind"] == "candle_close":
                want = trade["entry_reference"] * (
                    1 + sign * 1e-4
                )  # the default 1 bp against the order
                self.assertLess(abs(trade["entry_price"] - want), 0.15, trade)
                orders_in = [
                    o
                    for o in result["orders"]
                    if not o["reduce_only"]
                    and trade["entry_time"] <= o["time"] <= trade["exit_time"]
                    and o["side"] == ("BUY" if sign == 1 else "SELL")
                ]
                chunked += len(orders_in) > 2
            if trade["exit_kind"] == "candle_close":
                want = trade["exit_reference"] * (1 - sign * 1e-4)
                self.assertLess(abs(trade["exit_price"] - want), 0.15, trade)
        self.assertGreater(chunked, 5)


SEC = 1_000_000_000


def fill(
    oid: str,
    ts_s: float,
    buy: bool,
    reduce: bool,
    ref: float,
    qty: float = 1.0,
    kind=None,
    reason=None,
    level=True,
):
    return {
        "oid": oid,
        "ts": int(ts_s * SEC),
        "buy": buy,
        "reduce": reduce,
        "reference": ref,
        "qty": qty,
        "kind": kind or ("candle_close" if not reduce else "stop"),
        "reason": reason,
        "gap": False,
        "level": level,
    }


def trade(side: str, open_id: str, close_id: str, entry_s: float, exit_s: float) -> dict:
    return {
        "side": side,
        "_open_oid": open_id,
        "_close_oid": close_id,
        "_entry_ns": int(entry_s * SEC),
        "_exit_ns": int(exit_s * SEC),
    }


def annotate(fills: list[dict], trades: list[dict]) -> list[dict]:
    fake = SimpleNamespace(fill_model=SimpleNamespace(fills={f["oid"]: f for f in fills}))
    realistic.Context.annotate(fake, trades)  # type: ignore[arg-type]
    return trades


class TestTheOrdersOfOneTrade(unittest.TestCase):
    def test_a_stop_and_a_new_entry_on_the_same_candle_close_stay_apart(self) -> None:
        # a long is stopped at t+59.5 s and the strategy enters again at t+60 s: neither trade takes the other's fill
        fills = [
            fill("o1", 0.0, True, False, 100.0),
            fill("c1", 59.5, False, True, 99.0, reason="stop loss (mark 1 s)"),
            fill("o2", 60.0, True, False, 100.5),
            fill("c2", 120.0, False, True, 101.0, kind="candle_close"),
        ]
        one, two = annotate(
            fills, [trade("LONG", "o1", "c1", 0, 59.5), trade("LONG", "o2", "c2", 60, 120)]
        )
        self.assertEqual((one["entry_reference"], one["exit_reference"]), (100.0, 99.0))
        self.assertEqual((two["entry_reference"], two["exit_reference"]), (100.5, 101.0))

    def test_the_chunks_of_a_trade_are_averaged_by_size(self) -> None:
        fills = [
            fill("o1", 0.0, True, False, 100.0, qty=1.0),
            fill("o1b", 60.0, True, False, 102.0, qty=3.0),
            fill("c1", 120.0, False, True, 110.0, qty=4.0, reason="stop loss (mark 1 s)"),
            fill("o2", 120.0, True, False, 200.0),
            fill("c2", 180.0, False, True, 201.0),
        ]
        t, _other = annotate(
            fills, [trade("LONG", "o1", "c1", 0, 120), trade("LONG", "o2", "c2", 120, 180)]
        )
        self.assertEqual(t["entry_reference"], 101.5)
        self.assertEqual(t["exit_reference"], 110.0)

    def test_a_partial_take_profit_then_a_stop_is_a_mixed_exit(self) -> None:
        fills = [
            fill("o1", 0.0, True, False, 100.0, qty=2.0),
            fill(
                "p1",
                30.0,
                False,
                True,
                102.0,
                qty=1.0,
                kind="target",
                reason="take profit (mark 1 s)",
            ),
            fill(
                "c1", 60.0, False, True, 99.0, qty=1.0, kind="stop", reason="stop loss (mark 1 s)"
            ),
        ]
        (t,) = annotate(fills, [trade("LONG", "o1", "c1", 0, 60)])
        self.assertTrue(t["exit_mixed"])
        self.assertEqual(t["exit_kind"], "stop")
        self.assertEqual(t["exit_reference"], 100.5)

    def test_two_exit_orders_of_one_kind_with_different_reasons_are_mixed(self) -> None:
        fills = [
            fill("o1", 0.0, True, False, 100.0, qty=2.0),
            fill(
                "p1", 30.0, False, True, 101.0, qty=1.0, kind="candle_close", reason="partial exit"
            ),
            fill("c1", 60.0, False, True, 102.0, qty=1.0, kind="candle_close", reason="reverse"),
        ]
        (t,) = annotate(fills, [trade("LONG", "o1", "c1", 0, 60)])
        self.assertTrue(t["exit_mixed"])

    def test_chunks_of_one_stop_are_not_mixed(self) -> None:
        fills = [
            fill("o1", 0.0, True, False, 100.0, qty=2.0),
            fill("p1", 60.0, False, True, 99.0, qty=1.0, reason="stop loss (mark 1 s)"),
            fill("c1", 61.0, False, True, 99.0, qty=1.0, reason="stop loss (mark 1 s)"),
        ]
        (t,) = annotate(fills, [trade("LONG", "o1", "c1", 0, 61)])
        self.assertFalse(t["exit_mixed"])

    def test_an_exit_without_a_level_says_so(self) -> None:
        fills = [
            fill("o1", 0.0, True, False, 100.0),
            fill("c1", 60.0, False, True, 99.0, reason="stop loss (mark 1 s)", level=False),
        ]
        (t,) = annotate(fills, [trade("LONG", "o1", "c1", 0, 60)])
        self.assertFalse(t["exit_level_found"])
        self.assertTrue(
            annotate(
                fills[:1] + [fill("c1", 60.0, False, True, 99.0)],
                [trade("LONG", "o1", "c1", 0, 60)],
            )[0]["exit_level_found"]
        )

    def test_the_cost_grows_about_linearly_with_the_number_of_trades(self) -> None:
        count = 20_000
        fills, trades = [], []
        for i in range(count):
            base = i * 100.0
            fills += [
                fill(f"o{i}", base, True, False, 100.0),
                fill(f"c{i}", base + 50, False, True, 101.0),
            ]
            trades.append(trade("LONG", f"o{i}", f"c{i}", base, base + 50))
        started = time.monotonic()
        annotate(fills, trades)
        elapsed = time.monotonic() - started
        self.assertLess(
            elapsed, 5.0, f"{count} trades took {elapsed:.1f} s"
        )  # the O(n^2) version took far longer
        self.assertEqual(trades[-1]["exit_reference"], 101.0)


class TestEveryGoldenWithExitsHasTheFields(unittest.TestCase):
    def test_every_trade_of_every_golden_with_exits_carries_them(self) -> None:
        seen = {"stop": 0, "target": 0, "candle_close": 0}
        for name in EXIT_GOLDENS:
            instrument = fixtures.make_instrument()
            bars = fixtures.make_bars(instrument, 1500)
            marks = mark_rows(
                [(float(b.open), float(b.high), float(b.low), float(b.close)) for b in bars]
            )
            result = runner.execute(
                job_of(name, instrument, bars),
                lambda *_: None,
                instrument=instrument,
                bars=bars,
                mark_reader=reader_of(marks),
            )
            self.assertEqual(result["status"], "completed", name)
            for trade in result["trades"]:
                self.assertTrue(NEW_KEYS <= set(trade), (name, trade))
                # a fill that was not a market order has no kind and no reference (D69: a resting limit order
                # is `limit`, with the limit price as its reference)
                if trade["entry_kind"] is None:
                    self.assertIsNone(trade["entry_reference"], name)
                else:
                    # D66: a triggered resting stop entry (only a strategy with a Stop entry block has one) is a
                    # `stop_entry`; every other priced entry is a candle close, as before
                    has_stop_entry = (
                        "_place_rest(\n                'stop',"
                        in (GOLDEN / f"{name}.py").read_text()
                    )
                    allowed = (
                        ("candle_close", "stop_entry", "limit")
                        if has_stop_entry
                        else ("candle_close", "limit")
                    )
                    self.assertIn(trade["entry_kind"], allowed, name)
                    self.assertGreater(trade["entry_reference"], 0, name)
                    long = trade["side"] == "LONG"
                    # a fill is never in the order's favour: a buy at or above its reference, a sell at or below
                    ok = (
                        trade["entry_price"] >= trade["entry_reference"] - 1e-6
                        if long
                        else trade["entry_price"] <= trade["entry_reference"] + 1e-6
                    )
                    self.assertTrue(ok, (name, trade))
                if trade["exit_kind"] is None:
                    self.assertIsNone(trade["exit_reference"], name)
                    continue
                self.assertIn(trade["exit_kind"], ("stop", "target", "candle_close", "limit"), name)
                self.assertGreater(trade["exit_reference"], 0, name)
                seen[trade["exit_kind"]] = seen.get(trade["exit_kind"], 0) + 1
                long = trade["side"] == "LONG"
                ok = (
                    trade["exit_price"] <= trade["exit_reference"] + 1e-6
                    if long
                    else trade["exit_price"] >= trade["exit_reference"] - 1e-6
                )
                self.assertTrue(ok, (name, trade))
                if trade["exit_kind"] in ("stop", "target"):
                    self.assertIn(
                        trade["exit_reason"].split(" (")[0],
                        ("stop loss", "take profit", "trailing stop", "break-even stop"),
                        name,
                    )
                    self.assertEqual(
                        trade["exit_kind"],
                        "target" if trade["exit_reason"].startswith("take profit") else "stop",
                        name,
                    )
        self.assertGreater(seen["stop"], 0)
        self.assertGreater(seen["target"], 0)


if __name__ == "__main__":
    unittest.main()
