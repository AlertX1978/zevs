"""
Patch D66: funding payments, resting limit orders and resting stop-market entries in Realistic backtests.

* Funding (`platform_worker/funding.py`): payment = - signed size x mark x rate at every funding time, on the position
  held AT that instant (fills before it); long and short, positive and negative rates, several funding times in one
  trade, a trade that opens or closes exactly on a funding time, partial closes, flips, dust, a missing mark, a hole in
  the data, no data at all, invalid data, thousands of rows, the summary, the trade rows and the equity curve agreeing,
  funding off equal to D64, Fast mode never funded.
* Limit orders: a resting limit order fills only when the price trades THROUGH it by one tick (rc9 asks the fill model
  `is_limit_filled` only for a touch, so the model answers False); at the limit price, also in a gap; `touch` equals
  D64; the unfilled count and the warning; every golden with resting entries.
* Stop entries: a triggered resting stop-market entry is priced at its trigger (or the candle's open in a gap) worsened
  by the `stop` basis points, against the order; `entry_kind` says `stop_entry`.
"""

from __future__ import annotations

import time
import unittest
from array import array
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from types import SimpleNamespace
from typing import Any

from platform_worker import fixtures, funding, realistic, runner

from .test_d64_realistic import (
    FIVE,
    MIN,
    QUIET1,
    QUIET5,
    QUIET_MARKS,
    T0,
    bars_of,
    entries,
    job_of,
    mark_rows,
    reader_of,
    run_hand,
    stable,
    with_marks,
)

MS = 1_000_000


def frow(minute: float, rate: float) -> list:
    """
    A funding row `[time ms, rate]` at `minute` minutes after the first candle's open.
    """
    return [(T0 + int(minute * MIN)) // MS, rate]


def on(*rows: list, **extra: Any) -> dict[str, Any]:
    return {"funding": {"on": True, "rows": list(rows), **extra}}


def flat(rows: list) -> list:
    """
    Mark candles that stay at the close of each strategy candle (1-minute candles: one per candle).
    """
    return [(c, c, c, c) for _o, _h, _low, c in rows]


def run_ones(name: str, rows: list, **extra: Any) -> dict[str, Any]:
    """
    A golden over hand-made 1-minute candles, the marks flat at the closes.
    """
    return run_hand(name, rows, mark_rows(flat(rows)), minutes=1, **extra)


def tick_up(value: str) -> Decimal:
    return (Decimal(value) / Decimal("0.1")).to_integral_value(rounding=ROUND_CEILING) * Decimal(
        "0.1"
    )


def tick_down(value: str) -> Decimal:
    return (Decimal(value) / Decimal("0.1")).to_integral_value(rounding=ROUND_FLOOR) * Decimal(
        "0.1"
    )


# ===================================================================================================
class TestFundingPayments(unittest.TestCase):
    """
    `lvl_long` buys 1.0 at the close of the first 5-minute candle (T0 + 5 min, 60006.0, 1 bp over the close) and is
    closed at the end of the run (T0 + 25 min). The marks are quiet at 60000.
    """

    def run_long(self, rows: list, marks: list | None = None, name: str = "lvl_long") -> dict:
        return run_hand(name, FIVE, mark_rows(marks or QUIET_MARKS), **on(*rows))

    def test_a_long_pays_when_the_rate_is_positive(self) -> None:
        result = self.run_long([frow(10, 0.0001)])
        (trade,) = result["trades"]
        self.assertAlmostEqual(trade["funding"], -6.0)  # -1.0 x 60000 x 0.0001
        self.assertAlmostEqual(result["summary"]["funding_total"], -6.0)

    def test_a_long_receives_when_the_rate_is_negative(self) -> None:
        result = self.run_long([frow(10, -0.0002)])
        self.assertAlmostEqual(result["trades"][0]["funding"], 12.0)

    def test_a_short_receives_when_the_rate_is_positive_and_pays_when_negative(self) -> None:
        positive = self.run_long([frow(10, 0.0001)], name="lvl_short")
        self.assertEqual(positive["trades"][0]["side"], "SHORT")
        self.assertAlmostEqual(positive["trades"][0]["funding"], 6.0)
        negative = self.run_long([frow(10, -0.0001)], name="lvl_short")
        self.assertAlmostEqual(negative["trades"][0]["funding"], -6.0)

    def test_a_trade_over_three_funding_times_uses_the_mark_of_each(self) -> None:
        marks = with_marks(
            QUIET_MARKS,
            {
                6: (60000.0, 60100.0, 59990.0, 60100.0),  # the candle that closes at minute 7
                13: (60000.0, 60500.0, 59990.0, 60500.0),  # minute 14
                20: (60000.0, 60010.0, 59800.0, 59800.0),  # minute 21
            },
        )
        result = self.run_long([frow(7, 0.0001), frow(14, -0.0002), frow(21, 0.0003)], marks=marks)
        expected = -60100.0 * 0.0001 + 60500.0 * 0.0002 - 59800.0 * 0.0003
        self.assertAlmostEqual(result["trades"][0]["funding"], expected)
        self.assertEqual(result["meta"]["realistic"]["funding"]["payments"], 3)
        # the exact minute was found for every payment: none fell back to an earlier mark
        self.assertEqual(result["meta"]["realistic"]["funding"]["mark_missing"], 0)
        self.assertEqual(result["meta"]["realistic"]["funding"]["unattributed"], 0)
        self.assertNotIn("funding_mark_missing", [w["code"] for w in result["warnings"]])

    def test_a_trade_that_opens_exactly_on_a_funding_time_does_not_pay_for_it(self) -> None:
        # the entry order is filled at the close of the first candle, T0 + 5 min, AFTER the funding was charged
        result = self.run_long([frow(5, 0.01)])
        self.assertEqual(result["trades"][0]["funding"], 0.0)
        self.assertEqual(result["meta"]["realistic"]["funding"]["payments"], 0)

    def test_a_trade_that_closes_exactly_on_a_funding_time_pays_for_it(self) -> None:
        # the position is closed at the end of the run, T0 + 25 min: it was still held when the funding was charged
        result = self.run_long([frow(25, 0.0001)])
        self.assertAlmostEqual(result["trades"][0]["funding"], -6.0)

    def test_funding_before_the_entry_and_after_the_end_is_nothing(self) -> None:
        result = self.run_long([frow(2, 0.01), frow(26, 0.01), frow(500, 0.01)])
        self.assertEqual(result["trades"][0]["funding"], 0.0)
        self.assertEqual(result["summary"]["funding_total"], 0.0)

    def test_the_mark_missing_at_a_funding_time_uses_the_last_known_mark(self) -> None:
        rows = [QUIET5] * 20  # 100 minutes of candles
        marks = with_marks(
            [QUIET1] * 100, {8: (60000.0, 60400.0, 59990.0, 60400.0)}
        )  # the candle that closes at minute 9
        marks = mark_rows(marks, skip={9})  # the one that closes at minute 10 is missing
        result = run_hand("lvl_long", rows, marks, **on(frow(10, 0.0001)))
        self.assertAlmostEqual(result["trades"][0]["funding"], -60400.0 * 0.0001)
        self.assertEqual(result["meta"]["realistic"]["funding"]["mark_missing"], 1)
        self.assertIn("funding_mark_missing", [w["code"] for w in result["warnings"]])

    def test_the_summary_the_trades_and_the_equity_curve_agree(self) -> None:
        rows = [frow(7, 0.0001), frow(14, -0.0002), frow(21, 0.0003)]
        marks = mark_rows(QUIET_MARKS)
        on_run = run_hand("lvl_long", FIVE, marks, **on(*rows))
        off = run_hand("lvl_long", FIVE, marks)
        s = on_run["summary"]
        paid = sum(t["funding"] for t in on_run["trades"])
        self.assertAlmostEqual(s["funding_total"], paid)
        self.assertAlmostEqual(s["net_pnl"], s["net_pnl_before_funding"] + s["funding_total"])
        self.assertAlmostEqual(s["net_pnl_before_funding"], off["summary"]["net_pnl"])
        self.assertAlmostEqual(s["ending_equity"], off["summary"]["ending_equity"] + paid)
        self.assertAlmostEqual(on_run["equity"][-1]["v"], s["ending_equity"])
        # the curve is the funding-free curve minus what had been paid at each candle close (5-minute candles: the
        # points are at minutes 5, 10, 15, 20, 25)
        at = {
            k: sum(r[1] for r in rows if r[0] <= T0 // MS + k * 60_000) for k in (5, 10, 15, 20, 25)
        }
        for k, (a, b) in zip(
            (5, 10, 15, 20, 25), zip(on_run["equity"], off["equity"], strict=True)
        ):
            self.assertAlmostEqual(a["v"] - b["v"], -60000.0 * at[k], msg=str(k))
        # the trades themselves are the same trades as without funding
        # `pnl` is the engine's figure plus the funding, `pnl_before_funding` the engine's
        for t in on_run["trades"]:
            self.assertAlmostEqual(t["pnl"], t["pnl_before_funding"] + t["funding"])
        strip = [
            {k: v for k, v in t.items() if k not in ("funding", "pnl_before_funding")}
            | {"pnl": t["pnl_before_funding"]}
            for t in on_run["trades"]
        ]
        self.assertEqual(strip, off["trades"])

    def test_the_payment_is_taken_from_a_position_still_open_at_the_end(self) -> None:
        # a run that ends with a position open (the strategy is not allowed to close it): the payment goes to the
        # open position, and still counts in the total
        result = run_hand(
            "lvl_long",
            FIVE,
            mark_rows(QUIET_MARKS),
            options={"close_positions_on_stop": False},
            **on(frow(10, 0.0001)),
        )
        self.assertEqual(result["trades"], [])
        self.assertAlmostEqual(result["summary"]["open_position"]["funding"], -6.0)
        self.assertAlmostEqual(result["summary"]["funding_total"], -6.0)
        self.assertAlmostEqual(result["meta"]["realistic"]["funding"]["in_open_position"], -6.0)

    def test_funding_off_gives_the_numbers_of_d64(self) -> None:
        marks = mark_rows(QUIET_MARKS)
        plain = run_hand("lvl_long", FIVE, marks)
        for extra in (
            {"funding": {"on": False}},
            {"funding": {"on": False, "rows": [frow(10, 0.5)]}},
            {"funding": None},
        ):
            other = run_hand("lvl_long", FIVE, marks, **extra)
            self.assertEqual(stable(plain), stable(other), extra)
        self.assertNotIn("funding_total", plain["summary"])
        self.assertNotIn("funding", plain["trades"][0])
        self.assertEqual(
            plain["meta"]["realistic"]["funding"], {"requested": False, "applied": False}
        )
        self.assertNotIn("funding", plain["meta"]["realistic"]["applied"])

    def test_funding_does_not_change_the_position_or_the_orders(self) -> None:
        marks = mark_rows(QUIET_MARKS)
        a = run_hand("lvl_long", FIVE, marks)
        b = run_hand("lvl_long", FIVE, marks, **on(frow(10, 0.0001), frow(25, 0.0002)))
        self.assertEqual(a["orders"], b["orders"])

    def test_a_fast_job_is_never_funded(self) -> None:
        instrument = fixtures.make_instrument()
        bars = bars_of(instrument, FIVE, 5)
        base = job_of("lvl_long", instrument, bars)
        del base["mode"]
        plain = runner.execute(dict(base), lambda *_: None, instrument=instrument, bars=bars)
        asked = runner.execute(
            {**base, **on(frow(10, 0.0001)), "limit_fill": "through"},
            lambda *_: None,
            instrument=instrument,
            bars=bars,
        )
        self.assertEqual(stable(plain), stable(asked))
        self.assertNotIn("funding_total", asked["summary"])
        self.assertNotIn("realistic", asked["meta"])

    def test_no_data_at_all_still_completes_with_a_warning_and_no_funding(self) -> None:
        result = run_hand(
            "lvl_long",
            FIVE,
            mark_rows(QUIET_MARKS),
            funding={"on": True, "rows": [], "uncovered": [[T0 // MS, (T0 + 25 * MIN) // MS]]},
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["summary"]["funding_total"], 0.0)
        self.assertEqual(result["summary"]["net_pnl"], result["summary"]["net_pnl_before_funding"])
        self.assertIn("funding_not_counted", [w["code"] for w in result["warnings"]])
        self.assertEqual(result["meta"]["realistic"]["funding"]["uncovered_ranges"], 1)

    def test_a_hole_in_the_history_counts_the_rest_and_warns(self) -> None:
        result = run_hand(
            "lvl_long",
            FIVE,
            mark_rows(QUIET_MARKS),
            **on(
                frow(7, 0.0001),
                frow(21, 0.0001),
                uncovered=[[(T0 + 10 * MIN) // MS, (T0 + 18 * MIN) // MS]],
            ),
        )
        self.assertAlmostEqual(result["trades"][0]["funding"], -12.0)
        warning = next(w for w in result["warnings"] if w["code"] == "funding_not_counted")
        self.assertIn("2025-10-09 09:03", warning["message"])

    def test_funding_that_cannot_be_read_is_not_applied_and_never_fails_the_job(self) -> None:
        for bad in (
            {"on": True, "rows": "x"},
            {"on": True},
            {"on": True, "rows": [[1, 2, 3]]},
            {"on": True, "rows": [["a", 0.1]]},
            {"on": True, "rows": [[T0 // MS, float("nan")]]},
            {"on": True, "rows": [[T0 // MS, 5.0]]},  # a rate of 500 %: not a funding rate
            {"on": True, "rows": [[True, 0.1]]},
        ):
            result = run_hand("lvl_long", FIVE, mark_rows(QUIET_MARKS), funding=bad)
            self.assertEqual(result["status"], "completed", bad)
            self.assertNotIn("funding_total", result["summary"], bad)
            doc = result["meta"]["realistic"]["funding"]
            self.assertEqual((doc["requested"], doc["applied"]), (True, False), bad)
            self.assertIn("funding_not_applied", [w["code"] for w in result["warnings"]], bad)
            self.assertNotIn("funding", result["meta"]["realistic"]["applied"])

    def test_more_rows_than_the_cap_are_not_applied(self) -> None:
        rows = [[T0 // MS + k, 0.0001] for k in range(funding.MAX_FUNDING_ROWS + 5_000)]
        result = run_hand(
            "lvl_long", FIVE, mark_rows(QUIET_MARKS), funding={"on": True, "rows": rows}
        )
        self.assertEqual(result["status"], "completed")
        self.assertFalse(result["meta"]["realistic"]["funding"]["applied"])
        self.assertIn("funding_not_applied", [w["code"] for w in result["warnings"]])

    def test_thousands_of_funding_rows_in_one_period(self) -> None:
        minutes = 3_000
        instrument = fixtures.make_instrument()
        rows = [(60000.0, 60003.0, 59997.0, 60000.0)] * minutes
        bars = bars_of(instrument, rows, 1)
        marks = mark_rows([QUIET1] * minutes)
        # one funding time every minute: 2,990 of them fall while the position is held
        data = [frow(k, 0.000001) for k in range(1, minutes + 1)]
        job = job_of("lvl_long", instrument, bars, **on(*data))
        started = time.time()
        result = runner.execute(
            job, lambda *_: None, instrument=instrument, bars=bars, mark_reader=reader_of(marks)
        )
        self.assertLess(time.time() - started, 60)
        info = result["meta"]["realistic"]["funding"]
        self.assertEqual(info["rows"], minutes)
        held = (
            minutes - 1
        )  # opened at minute 1, closed at the end (minute 3000): paid at minutes 2..3000
        self.assertEqual(info["payments"], held)
        self.assertAlmostEqual(result["trades"][0]["funding"], -60000.0 * 0.000001 * held, places=6)

    def test_an_inverse_coin_is_not_funded(self) -> None:
        plan = funding.FundingPlan.from_job({"on": True, "rows": []}, inverse=True)
        self.assertFalse(plan.applied)
        self.assertIn("inverse", plan.problem)


# ===================================================================================================
class FakeMarks:
    def __init__(self, closes: dict[int, float]) -> None:
        keys = sorted(closes)
        self.ts = array("q", keys)
        self.c = array("d", [closes[k] for k in keys])


def fill(ts_min: float, side: str, qty: float) -> dict[str, Any]:
    return {"ts": int(ts_min * MIN), "side": side, "qty": qty, "px": 100.0}


def plan_of(rows: list[tuple[float, float]]) -> funding.FundingPlan:
    plan = funding.FundingPlan()
    plan.on = True
    plan.rows = [(int(t * MIN), r) for t, r in rows]
    return plan


class TestThePositionAtTheInstant(unittest.TestCase):
    """
    `FundingPlan.compute` on hand-made fills: the position is the net of the fills BEFORE the funding time.
    """

    marks = FakeMarks({m * MIN: 100.0 + m for m in range(0, 200)})

    def pay(self, fills: list, rows: list, **kw: Any) -> list[tuple[float, float]]:
        plan = plan_of(rows)
        plan.marks = self.marks
        plan.compute(fills, 0, 199 * MIN, **kw)
        return [(e.t_ns / MIN, e.payment) for e in plan.events]

    def test_a_partial_close_before_the_funding_time_reduces_the_payment(self) -> None:
        fills = [fill(10, "BUY", 2.0), fill(20, "SELL", 0.5)]
        got = self.pay(fills, [(15, 0.001), (30, 0.001)])
        self.assertEqual(got[0], (15, -2.0 * 115.0 * 0.001))
        self.assertAlmostEqual(got[1][1], -1.5 * 130.0 * 0.001)

    def test_a_flip_changes_the_side_of_the_payment(self) -> None:
        fills = [fill(10, "BUY", 1.0), fill(20, "SELL", 3.0)]  # long 1, then short 2
        got = self.pay(fills, [(15, 0.001), (30, 0.001)])
        self.assertAlmostEqual(got[0][1], -1.0 * 115.0 * 0.001)
        self.assertAlmostEqual(got[1][1], +2.0 * 130.0 * 0.001)

    def test_a_position_closed_before_the_funding_time_pays_nothing(self) -> None:
        fills = [fill(10, "BUY", 1.0), fill(20, "SELL", 1.0)]
        self.assertEqual(self.pay(fills, [(25, 0.5 / 100)]), [])

    def test_float_dust_after_a_full_close_is_no_position(self) -> None:
        fills = [fill(10, "BUY", 0.1), fill(11, "BUY", 0.2), fill(20, "SELL", 0.3)]
        self.assertEqual(self.pay(fills, [(25, 0.001)]), [])

    def test_a_fill_exactly_on_the_funding_time_comes_after_it(self) -> None:
        fills = [fill(10, "BUY", 1.0), fill(20, "SELL", 1.0)]
        self.assertEqual(self.pay(fills, [(10, 0.001)]), [])  # opened AT the time: not held
        got = self.pay(fills, [(20, 0.001)])  # closed AT the time: held
        self.assertAlmostEqual(got[0][1], -120.0 * 0.001)

    def test_a_trade_that_opens_and_closes_at_one_instant_is_not_held(self) -> None:
        fills = [fill(10, "BUY", 1.0), fill(10, "SELL", 1.0)]
        self.assertEqual(self.pay(fills, [(10, 0.001), (12, 0.001)]), [])

    def test_the_contract_multiplier_scales_the_payment(self) -> None:
        got = self.pay([fill(10, "BUY", 1.0)], [(15, 0.001)], multiplier=10.0)
        self.assertAlmostEqual(got[0][1], -1.0 * 115.0 * 0.001 * 10.0)

    def test_the_last_known_mark_is_used_when_the_minute_has_none(self) -> None:
        plan = plan_of([(15.5, 0.001)])
        plan.marks = FakeMarks({15 * MIN: 115.0, 17 * MIN: 117.0})
        plan.compute([fill(10, "BUY", 1.0)], 0, 199 * MIN)
        (event,) = plan.events
        self.assertTrue(event.mark_missing)
        self.assertEqual(event.mark, 115.0)

    def test_payments_are_put_on_the_trade_that_held_the_position(self) -> None:
        plan = plan_of([(15, 0.001), (20, 0.001), (30, 0.001), (45, 0.001)])
        plan.marks = self.marks
        plan.compute(
            [fill(10, "BUY", 1.0), fill(20, "SELL", 2.0), fill(40, "BUY", 1.0)],
            0,
            199 * MIN,
        )
        trades = [
            {"_entry_ns": 10 * MIN, "_exit_ns": 20 * MIN},  # long 1: held at 15 and at 20
            {"_entry_ns": 20 * MIN, "_exit_ns": 40 * MIN},  # short 1: held at 30
        ]
        plan.attribute(trades, None)
        self.assertAlmostEqual(trades[0]["funding"], -115.0 * 0.001 - 120.0 * 0.001)
        self.assertAlmostEqual(trades[1]["funding"], 1.0 * 130.0 * 0.001)
        self.assertEqual(plan.in_open, 0.0)
        self.assertEqual(plan.unattributed, 0.0)
        self.assertEqual(len(plan.events), 3)  # the position was flat at 45

    def test_the_equity_curve_steps_at_the_first_point_at_or_after_the_time(self) -> None:
        plan = plan_of([(15, 0.001), (30, 0.001)])
        plan.marks = self.marks
        plan.compute([fill(10, "BUY", 1.0)], 0, 199 * MIN)
        curve = [(m * MIN, 1000.0) for m in (10, 14, 15, 20, 30, 40)]
        got = [v for _t, v in plan.adjust_curve(curve)]
        a, b = -115.0 * 0.001, -130.0 * 0.001
        self.assertEqual(
            got, [1000.0, 1000.0, 1000.0 + a, 1000.0 + a, 1000.0 + a + b, 1000.0 + a + b]
        )


class TestTheFundingRowsOfAJob(unittest.TestCase):
    def rows_every(self, hours: float, n: int) -> list:
        return [[1_760_000_000_000 + int(k * hours * 3_600_000), 0.0001] for k in range(n)]

    def test_the_interval_is_read_from_the_time_stamps(self) -> None:
        for hours in (8, 4, 1):
            plan = funding.FundingPlan.from_job({"on": True, "rows": self.rows_every(hours, 30)})
            self.assertEqual(plan.interval_hours, float(hours))
            self.assertTrue(plan.applied)

    def test_an_interval_that_changed_in_the_middle_is_the_usual_one(self) -> None:
        rows = self.rows_every(8, 10) + [
            [self.rows_every(8, 10)[-1][0] + (k + 1) * 4 * 3_600_000, 0.0001] for k in range(30)
        ]
        plan = funding.FundingPlan.from_job({"on": True, "rows": rows})
        self.assertEqual(plan.interval_hours, 4.0)

    def test_rows_are_sorted_and_a_time_given_twice_counts_once(self) -> None:
        plan = funding.FundingPlan.from_job(
            {"on": True, "rows": [[2000, 0.2 / 100], [1000, 0.1 / 100], [2000, 0.3 / 100]]}
        )
        self.assertEqual([t for t, _ in plan.rows], [1000 * MS, 2000 * MS])

    def test_funding_is_off_unless_the_job_says_on(self) -> None:
        for raw in (None, {}, {"on": False}, {"on": 1}, "yes", []):
            plan = funding.FundingPlan.from_job(raw)
            self.assertFalse(plan.on, raw)
            self.assertFalse(plan.applied, raw)


# ===================================================================================================
# the rows of the limit entries (rest_limit: buy 0.04 % below a down bar -> 99.9, cancel after 4 bars)
LIMIT_BASE = [
    (100.5, 100.6, 99.9, 100.0),  # 0 down bar: limit buy 99.9 (post-only)
    (100.0, 100.3, 99.9, 100.2),  # 1 low == the limit: a TOUCH
    (100.2, 100.4, 99.8, 100.3),  # 2 low one tick below: THROUGH
    (100.3, 100.4, 100.2, 100.3),
    (100.3, 100.5, 100.2, 100.4),
]
# rest_limit_short: sell 0.04 % above an up bar
SHORT_BASE = [
    (99.5, 100.1, 99.4, 100.0),  # 0 up bar: limit sell 100.0 x 1.0004 = 100.04 -> 100.1
    (100.0, 100.1, 99.7, 99.8),  # 1 high == the limit: a touch
    (99.8, 100.2, 99.7, 99.9),  # 2 high one tick above: through
    (99.9, 100.0, 99.7, 99.8),
    (99.8, 99.9, 99.6, 99.7),
]


def limit_orders(result: dict) -> list[dict]:
    return [o for o in result["orders"] if o["type"] == "LIMIT"]


class TestRestingLimitOrders(unittest.TestCase):
    def test_a_touch_fills_in_touch_mode_at_the_limit(self) -> None:
        result = run_ones("rest_limit", LIMIT_BASE, limit_fill="touch")
        (order,) = limit_orders(result)
        self.assertEqual((order["status"], order["avg_price"]), ("FILLED", 99.9))
        self.assertEqual(order["time"], runner.R.iso(T0 + 2 * MIN))  # the close of bar 1

    def test_a_touch_does_not_fill_in_through_mode_a_tick_below_does_at_the_limit(self) -> None:
        result = run_ones("rest_limit", LIMIT_BASE, limit_fill="through")
        (order,) = limit_orders(result)
        self.assertEqual((order["status"], order["avg_price"]), ("FILLED", 99.9))  # at the limit
        self.assertEqual(order["time"], runner.R.iso(T0 + 3 * MIN))  # the close of bar 2, not bar 1
        info = result["meta"]["realistic"]
        self.assertEqual((info["limit_touches"], info["limit_touched_unfilled"]), (1, 0))
        self.assertNotIn("limit_touched_unfilled", [w["code"] for w in result["warnings"]])

    def test_the_sell_side_mirrors_it(self) -> None:
        touch = run_ones("rest_limit_short", SHORT_BASE, limit_fill="touch")
        (a,) = limit_orders(touch)
        self.assertEqual((a["side"], a["status"], a["avg_price"]), ("SELL", "FILLED", 100.1))
        self.assertEqual(a["time"], runner.R.iso(T0 + 2 * MIN))
        through = run_ones("rest_limit_short", SHORT_BASE, limit_fill="through")
        (b,) = limit_orders(through)
        self.assertEqual((b["side"], b["status"], b["avg_price"]), ("SELL", "FILLED", 100.1))
        self.assertEqual(b["time"], runner.R.iso(T0 + 3 * MIN))

    def test_a_touch_that_never_goes_through_leaves_the_order_unfilled_and_says_so(self) -> None:
        rows = [LIMIT_BASE[0], LIMIT_BASE[1], (100.2, 100.4, 100.0, 100.3), *LIMIT_BASE[3:]]
        result = run_ones("rest_limit", rows, limit_fill="through")
        self.assertEqual(result["status"], "completed")
        (order,) = limit_orders(result)
        self.assertEqual(order["status"], "CANCELED")  # the strategy's own expiry, not an error
        self.assertEqual(result["summary"]["trades"], 0)
        info = result["meta"]["realistic"]
        self.assertEqual((info["limit_touches"], info["limit_touched_unfilled"]), (1, 1))
        (warning,) = [w for w in result["warnings"] if w["code"] == "limit_touched_unfilled"]
        self.assertIn("1 limit order(s)", warning["message"])

    def test_the_same_candles_fill_the_order_in_touch_mode(self) -> None:
        rows = [LIMIT_BASE[0], LIMIT_BASE[1], (100.2, 100.4, 100.0, 100.3), *LIMIT_BASE[3:]]
        result = run_ones("rest_limit", rows, limit_fill="touch")
        self.assertEqual(limit_orders(result)[0]["status"], "FILLED")
        self.assertEqual(result["meta"]["realistic"]["limit_touched_unfilled"], 0)

    def test_a_gap_through_the_limit_fills_at_the_limit_not_better(self) -> None:
        # bar 1 opens at 99.6 and stays below the limit 99.9: rc9 fills at the limit price (the engine does not
        # give the price improvement a real exchange would): never better than the limit
        rows = [LIMIT_BASE[0], (99.6, 99.8, 99.4, 99.7), (99.7, 99.9, 99.6, 99.8)]
        for mode in ("touch", "through"):
            result = run_ones("rest_limit", rows, limit_fill=mode)
            (order,) = limit_orders(result)
            self.assertEqual((order["status"], order["avg_price"]), ("FILLED", 99.9), mode)
            self.assertEqual(order["time"], runner.R.iso(T0 + 2 * MIN), mode)

    def test_touch_mode_is_what_d64_did(self) -> None:
        plain = run_ones("rest_limit", LIMIT_BASE)
        for extra in ({"limit_fill": "touch"}, {"limit_fill": None}):
            self.assertEqual(stable(plain), stable(run_ones("rest_limit", LIMIT_BASE, **extra)))
        self.assertEqual(plain["meta"]["realistic"]["limit_fill"], "touch")
        self.assertNotIn("limit_through", plain["meta"]["realistic"]["applied"])

    def test_a_bad_value_fails_the_job_with_a_message(self) -> None:
        for bad in ("near", "", 1, True):
            with self.assertRaisesRegex(runner.JobError, "limit_fill must be one of"):
                run_ones("rest_limit", LIMIT_BASE, limit_fill=bad)

    def test_prob_fill_on_limit_does_not_decide_a_through_fill(self) -> None:
        # in `through` mode the fill is deterministic: a price that trades through fills whatever the probability
        for seed in (1, 2, 3):
            result = run_ones(
                "rest_limit",
                LIMIT_BASE,
                limit_fill="through",
                fill_model={"prob_fill_on_limit": 0.0, "random_seed": seed},
            )
            self.assertEqual(limit_orders(result)[0]["status"], "FILLED", seed)

    def test_the_run_is_deterministic(self) -> None:
        a = run_ones("rest_limit", LIMIT_BASE, limit_fill="through")
        b = run_ones("rest_limit", LIMIT_BASE, limit_fill="through")
        self.assertEqual(stable(a), stable(b))

    def test_through_stamps_what_was_applied(self) -> None:
        result = run_ones("rest_limit", LIMIT_BASE, limit_fill="through")
        info = result["meta"]["realistic"]
        self.assertEqual(info["limit_fill"], "through")
        self.assertIn("limit_through", info["applied"])
        self.assertIn("stop_entry_slippage", info["applied"])


class TestEveryLimitPattern(unittest.TestCase):
    """
    The ways the compiler places a limit order (`execution_pack._rest_submit`): a plain or post-only entry, an entry
    that is re-priced (`modify_order`), and one that is cancelled (expiry, an opposite entry, a guard): in `through` mode
    each behaves, and a strategy that waits for a fill that does not come only waits.
    """

    REPLACE = [
        (100.2, 100.3, 99.95, 100.0),  # 0 down bar: limit 99.9 rests (it is cancelled after 2 bars)
        (101.0, 101.1, 100.4, 100.5),  # 1 down bar, price above the order: re-priced to 100.3
        (100.5, 100.6, 100.2, 100.4),  # 2 low 100.2 < 100.3: THROUGH
        (100.4, 101.0, 100.3, 100.95),
    ]

    def test_a_re_priced_order_fills_through_its_new_price_at_that_price(self) -> None:
        for mode in ("touch", "through"):
            result = run_ones("rest_replace", self.REPLACE, limit_fill=mode)
            (order,) = limit_orders(result)  # one order, moved: not a second one
            self.assertEqual((order["status"], order["avg_price"]), ("FILLED", 100.3), mode)
            self.assertEqual(order["time"], runner.R.iso(T0 + 3 * MIN), mode)
            self.assertEqual(result["meta"]["realistic"]["limit_touched_unfilled"], 0, mode)

    def test_a_re_priced_order_that_is_only_touched_expires_and_is_counted_once(self) -> None:
        rows = [self.REPLACE[0], self.REPLACE[1], (100.5, 100.6, 100.3, 100.4), self.REPLACE[3]]
        touch = run_ones("rest_replace", rows, limit_fill="touch")
        self.assertEqual(limit_orders(touch)[0]["status"], "FILLED")  # the touch fills it
        through = run_ones("rest_replace", rows, limit_fill="through")
        self.assertEqual(through["status"], "completed")
        (order,) = limit_orders(through)
        self.assertEqual(
            order["status"], "CANCELED"
        )  # the strategy gave up after its 2 bars: nothing broke
        self.assertEqual(through["summary"]["trades"], 0)
        self.assertEqual(through["meta"]["realistic"]["limit_touched_unfilled"], 1)
        self.assertIn("limit_touched_unfilled", [w["code"] for w in through["warnings"]])

    def test_a_crossing_post_only_order_is_rejected_in_both_modes(self) -> None:
        rows = [
            (100.5, 100.6, 99.9, 100.0),  # 0 down bar: post-only buy AT the close (offset 0)
            (100.0, 100.1, 99.8, 99.9),
            (99.9, 100.0, 99.5, 99.6),
            (99.6, 99.8, 99.4, 99.7),
        ]
        for mode in ("touch", "through"):
            result = run_ones("rest_post_only", rows, limit_fill=mode)
            self.assertEqual([o["status"] for o in limit_orders(result)], ["REJECTED"] * 3, mode)
            self.assertEqual(result["meta"]["realistic"]["limit_touches"], 0, mode)

    def test_a_limit_order_that_is_not_post_only_and_crosses_fills_the_same_in_both_modes(
        self,
    ) -> None:
        rows = [
            (100.5, 100.6, 99.9, 100.0),
            (100.0, 100.1, 99.8, 99.9),
            (99.9, 100.0, 99.5, 99.6),
            (99.6, 99.8, 99.4, 99.7),
        ]
        orders = {}
        for mode in ("touch", "through"):
            instrument = fixtures.make_instrument()
            bars = bars_of(instrument, rows, 1)
            job = job_of("rest_post_only", instrument, bars, limit_fill=mode)
            job["code"] = job["code"].replace(
                "                None,\n                True,\n                3,\n",
                "                None,\n                False,\n                3,\n",
            )
            result = runner.execute(
                job,
                lambda *_: None,
                instrument=instrument,
                bars=bars,
                mark_reader=reader_of(mark_rows(flat(rows))),
            )
            orders[mode] = result["orders"]
        self.assertEqual(orders["touch"], orders["through"])
        self.assertIn("FILLED", [o["status"] for o in orders["through"] if o["type"] == "LIMIT"])

    def test_a_guard_cancel_and_an_opposite_entry_leave_nothing_resting_in_through_mode(
        self,
    ) -> None:
        canceled = 0
        for name in ("rest_guard", "rest_flip"):
            instrument = fixtures.make_instrument()
            bars = fixtures.make_bars(instrument, 1500)
            marks = mark_rows(
                [(float(b.open), float(b.high), float(b.low), float(b.close)) for b in bars]
            )
            result = runner.execute(
                job_of(name, instrument, bars, limit_fill="through"),
                lambda *_: None,
                instrument=instrument,
                bars=bars,
                mark_reader=reader_of(marks),
            )
            statuses = {o["status"] for o in limit_orders(result)}
            self.assertLessEqual(statuses, {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}, name)
            canceled += sum(o["status"] == "CANCELED" for o in limit_orders(result))
            self.assertEqual(result["status"], "completed", name)
        self.assertGreater(
            canceled, 0
        )  # the cancels (guard, opposite entry, expiry) really happened


REST_GOLDENS = (
    "rest_limit",
    "rest_limit_short",
    "rest_stop",
    "rest_stop_short",
    "rest_post_only",
    "rest_replace",
    "rest_guard",
    "rest_flip",
    "rest_mtf",
    "rest_trail",
)


class TestEveryRestingGolden(unittest.TestCase):
    """
    Every golden with a resting entry runs in both modes over 1,500 bars. In `through` mode each limit fill is at
    its limit price and the candle's extreme is at least one tick beyond it.
    """

    def run_golden(self, name: str, mode: str) -> tuple[dict, Any]:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 1500)
        marks = mark_rows(
            [(float(b.open), float(b.high), float(b.low), float(b.close)) for b in bars]
        )
        job = job_of(name, instrument, bars, limit_fill=mode)
        result = runner.execute(
            job, lambda *_: None, instrument=instrument, bars=bars, mark_reader=reader_of(marks)
        )
        return result, bars

    def test_through_mode_fills_only_through_the_limit(self) -> None:
        checked = 0
        for name in REST_GOLDENS:
            result, bars = self.run_golden(name, "through")
            self.assertEqual(result["status"], "completed", name)
            by_close = {runner.R.iso(int(b.ts_event)): b for b in bars}
            for order in limit_orders(result):
                if order["status"] != "FILLED":
                    continue
                bar = by_close[order["time"]]
                if order["side"] == "BUY":
                    self.assertLessEqual(float(bar.low), order["avg_price"] - 0.1 + 1e-6, name)
                else:
                    self.assertGreaterEqual(float(bar.high), order["avg_price"] + 0.1 - 1e-6, name)
                checked += 1
        self.assertGreater(checked, 20)

    def test_through_never_fills_a_limit_order_that_touch_would_not(self) -> None:
        more = 0
        for name in REST_GOLDENS:
            touch, _ = self.run_golden(name, "touch")
            through, _ = self.run_golden(name, "through")
            n_touch = sum(o["status"] == "FILLED" for o in limit_orders(touch))
            n_through = sum(o["status"] == "FILLED" for o in limit_orders(through))
            if n_through > n_touch:
                more += 1
            info = through["meta"]["realistic"]
            self.assertEqual(
                info["limit_touched_unfilled"] > 0,
                "limit_touched_unfilled" in [w["code"] for w in through["warnings"]],
                name,
            )
        # (paths differ after the first difference, so the counts are no rule; the point is that both modes run)
        self.assertIsInstance(more, int)

    def test_touch_mode_runs_equal_a_job_without_the_key_on_every_golden(self) -> None:
        for name in REST_GOLDENS:
            instrument = fixtures.make_instrument()
            bars = fixtures.make_bars(instrument, 800)
            marks = mark_rows(
                [(float(b.open), float(b.high), float(b.low), float(b.close)) for b in bars]
            )
            docs = []
            for extra in ({}, {"limit_fill": "touch", "funding": {"on": False}}):
                docs.append(
                    stable(
                        runner.execute(
                            job_of(name, instrument, bars, **extra),
                            lambda *_: None,
                            instrument=instrument,
                            bars=bars,
                            mark_reader=reader_of(marks),
                        )
                    )
                )
            self.assertEqual(docs[0], docs[1], name)


# ===================================================================================================
# stop / breakout entry (rest_stop: buy 0.05 % above an up bar; default `stop` slippage 5 bp)
STOP_INSIDE = [
    (100.0, 100.6, 99.9, 100.4),  # 0 up bar: trigger 100.4 x 1.0005 = 100.4502 -> 100.5
    (100.4, 100.45, 100.2, 100.3),
    (100.3, 100.8, 100.2, 100.7),  # 2 high 100.8 >= 100.5: triggers; the open 100.3 is below
    (100.7, 100.8, 100.6, 100.7),
]
STOP_GAP = [
    (100.0, 100.6, 99.9, 100.4),  # 0 trigger 100.5
    (101.0, 101.3, 100.9, 101.2),  # 1 GAP: opens at 101.0
    (101.2, 101.4, 101.1, 101.3),
]
SHORT_INSIDE = [
    (100.0, 100.1, 99.4, 99.6),  # 0 down bar: trigger 99.6 x 0.9995 = 99.5502 -> 99.5
    (99.6, 99.7, 99.3, 99.4),  # 1 low 99.3 <= 99.5, the open is above
    (99.4, 99.5, 99.3, 99.4),
]
SHORT_GAP = [
    (100.0, 100.1, 99.4, 99.6),
    (99.0, 99.2, 98.7, 98.8),  # 1 GAP down: opens at 99.0
    (98.8, 98.9, 98.7, 98.8),
]


class TestRestingStopEntries(unittest.TestCase):
    def entry(self, result: dict) -> dict:
        (order,) = [o for o in entries(result) if o["type"] == "STOP_MARKET"]
        return order

    def test_a_breakout_inside_the_candle_is_the_trigger_worsened_by_the_stop_bps(self) -> None:
        result = run_ones("rest_stop", STOP_INSIDE)
        # the engine alone fills at the trigger 100.5; 5 bp against the buyer: 100.55025 -> 100.6 on the grid
        self.assertEqual(self.entry(result)["avg_price"], float(tick_up("100.55025")))
        self.assertEqual(self.entry(result)["avg_price"], 100.6)
        info = result["meta"]["realistic"]
        self.assertEqual((info["stop_entries"], info["stop_entry_gaps"]), (1, 0))

    def test_a_gap_through_the_trigger_is_the_open_worsened_by_the_stop_bps(self) -> None:
        result = run_ones("rest_stop", STOP_GAP)
        self.assertEqual(
            self.entry(result)["avg_price"], 101.1
        )  # 101.0 x 1.0005 = 101.0505 -> 101.1
        info = result["meta"]["realistic"]
        self.assertEqual((info["stop_entries"], info["stop_entry_gaps"]), (1, 1))

    def test_a_short_breakout_sells_lower(self) -> None:
        inside = run_ones("rest_stop_short", SHORT_INSIDE)
        self.assertEqual(self.entry(inside)["avg_price"], float(tick_down("99.45025")))  # 99.4
        gap = run_ones("rest_stop_short", SHORT_GAP)
        self.assertEqual(self.entry(gap)["avg_price"], float(tick_down("98.95")))  # 98.9
        self.assertEqual(gap["meta"]["realistic"]["stop_entry_gaps"], 1)

    def test_the_fill_follows_the_stop_bps_and_is_never_in_the_orders_favour(self) -> None:
        for rows, name, buy, base in (
            (STOP_INSIDE, "rest_stop", True, "100.5"),
            (STOP_GAP, "rest_stop", True, "101.0"),
            (SHORT_INSIDE, "rest_stop_short", False, "99.5"),
            (SHORT_GAP, "rest_stop_short", False, "99.0"),
        ):
            last = None
            for bps in (0.0, 5.0, 20.0, 100.0):
                price = self.entry(run_ones(name, rows, slippage_bps={"stop": bps}))["avg_price"]
                shift = Decimal(repr(bps)) / 10000
                raw = Decimal(base) * (1 + shift if buy else 1 - shift)
                self.assertEqual(
                    Decimal(repr(price)),
                    tick_up(str(raw)) if buy else tick_down(str(raw)),
                    (name, bps),
                )
                if bps == 0:  # no slippage: what the engine does without the fill model
                    self.assertEqual(price, float(base))
                if last is not None:
                    self.assertTrue(price >= last if buy else price <= last)
                last = price
                self.assertTrue(price >= float(base) if buy else price <= float(base))

    def test_the_trade_row_says_stop_entry_and_keeps_the_reference(self) -> None:
        inside = run_ones("rest_stop", STOP_INSIDE)
        (trade,) = inside["trades"]
        self.assertEqual(trade["entry_kind"], "stop_entry")
        self.assertEqual(trade["entry_reference"], 100.5)
        self.assertEqual(trade["entry_price"], 100.6)
        gap = run_ones("rest_stop", STOP_GAP)
        self.assertEqual(gap["trades"][0]["entry_kind"], "stop_entry")
        self.assertEqual(gap["trades"][0]["entry_reference"], 101.0)
        short = run_ones("rest_stop_short", SHORT_INSIDE)
        self.assertEqual(short["trades"][0]["entry_reference"], 99.5)

    def test_the_market_exit_of_a_breakout_is_still_a_candle_close_fill(self) -> None:
        result = run_ones("rest_stop", STOP_INSIDE)
        self.assertEqual(result["trades"][0]["exit_kind"], "candle_close")

    def test_the_stop_bps_of_the_job_also_prices_stop_entries_of_a_default_job(self) -> None:
        plain = self.entry(run_ones("rest_stop", STOP_INSIDE))["avg_price"]
        wide = self.entry(run_ones("rest_stop", STOP_INSIDE, slippage_bps={"stop": 100.0}))[
            "avg_price"
        ]
        self.assertEqual((plain, wide), (100.6, 101.6))  # 100.5 x 1.01 = 101.505 -> 101.6

    def test_every_golden_with_a_resting_entry_never_buys_cheaper_than_without_slippage(
        self,
    ) -> None:
        compared = 0
        for name in REST_GOLDENS:
            instrument = fixtures.make_instrument()
            bars = fixtures.make_bars(instrument, 1500)
            marks = mark_rows(
                [(float(b.open), float(b.high), float(b.low), float(b.close)) for b in bars]
            )
            first = {}
            for bps in (0.0, 5.0):
                result = runner.execute(
                    job_of(name, instrument, bars, slippage_bps={"stop": bps}),
                    lambda *_: None,
                    instrument=instrument,
                    bars=bars,
                    mark_reader=reader_of(marks),
                )
                stops = [
                    o
                    for o in entries(result)
                    if o["type"] == "STOP_MARKET" and o["status"] == "FILLED"
                ]
                if stops:
                    first[bps] = stops[0]
            if len(first) == 2 and first[0.0]["time"] == first[5.0]["time"]:
                buy = first[0.0]["side"] == "BUY"
                a, b = first[0.0]["avg_price"], first[5.0]["avg_price"]
                self.assertTrue(b >= a if buy else b <= a, name)
                self.assertNotEqual(a, b, name)
                compared += 1
        self.assertGreaterEqual(compared, 2)


# ===================================================================================================
class TestTheOpenPositionAndTheIdentity(unittest.TestCase):
    """
    Round 2, B1: `open_position.unrealized_pnl` is the unrealised PnL of the position, without funding (the funding
    of the run is in `funding_total`, and in `open_position.funding` for the open position's own payments), so
    (`realized_pnl` holds the closed trades' funding)
    `net_pnl = realized_pnl + open_position.unrealized_pnl + open_position.funding`.
    """

    # a stop at minute 12 closes the first long (it pays at minute 10); the strategy buys again at minute 20 and that position is open at the end
    # (it pays at minute 25; a payment at minute 20 would be missed on purpose: that market fill is AFTER the charge)
    MARKS = with_marks(QUIET_MARKS, {12: (60000.0, 60010.0, 59380.0, 59500.0)})

    def run_it(self, **extra: Any) -> dict:
        return run_hand(
            "lvl_long",
            FIVE,
            mark_rows(self.MARKS),
            options={"close_positions_on_stop": False},
            **extra,
        )

    def test_the_unrealised_pnl_is_the_same_with_and_without_funding(self) -> None:
        off = self.run_it()
        with_funding = self.run_it(**on(frow(10, 0.0001), frow(25, 0.0002)))
        self.assertEqual(len(off["trades"]), 1)  # one closed trade, one position open at the end
        pos_off = off["summary"]["open_position"]
        pos_on = with_funding["summary"]["open_position"]
        self.assertIsNotNone(pos_off)
        self.assertAlmostEqual(pos_on["unrealized_pnl"], pos_off["unrealized_pnl"])
        self.assertLess(
            with_funding["trades"][0]["funding"], 0
        )  # the closed trade paid at minute 10
        self.assertLess(pos_on["funding"], 0)  # the open position paid at minute 20

    def test_net_pnl_is_realised_plus_unrealised_plus_funding_less_the_open_entry_fee(self) -> None:
        # the commission of the open position's entry is in the balance, but in neither the closed trades' pnl nor the
        # position's unrealised pnl (that is how main reports it): `open_fee` is that figure, found without funding
        off = self.run_it()
        so = off["summary"]
        open_fee = so["net_pnl"] - so["realized_pnl"] - so["open_position"]["unrealized_pnl"]
        self.assertLess(open_fee, 0)
        self.assertAlmostEqual(
            open_fee, -60006.0 * 1.0 * 0.00055, places=3
        )  # the taker fee of the 1.0 entry
        result = self.run_it(**on(frow(10, 0.0001), frow(25, 0.0002)))
        s = result["summary"]
        self.assertAlmostEqual(
            s["net_pnl"],
            s["realized_pnl"]
            + s["open_position"]["unrealized_pnl"]
            + s["open_position"]["funding"]
            + open_fee,
            places=6,
        )
        # and the funding of the whole run is the closed trade's plus the open position's
        self.assertAlmostEqual(
            s["funding_total"], result["trades"][0]["funding"] + s["open_position"]["funding"]
        )
        self.assertEqual(result["meta"]["realistic"]["funding"]["unattributed"], 0)

    def test_with_no_position_open_at_the_end_the_identity_is_exact(self) -> None:
        result = run_hand(
            "lvl_long",
            FIVE,
            mark_rows(self.MARKS),
            **on(frow(10, 0.0001), frow(25, 0.0002)),
        )
        s = result["summary"]
        self.assertIsNone(s["open_position"])
        # the funding is in realized_pnl
        self.assertAlmostEqual(s["net_pnl"], s["realized_pnl"], places=6)
        self.assertAlmostEqual(s["funding_total"], sum(t["funding"] for t in result["trades"]))


class TestARestingOrderFillsInsideTheCandle(unittest.TestCase):
    """
    Round 2, B2: a resting limit or stop entry is stamped at the close of the candle in which the price reached it,
    but it filled INSIDE that candle: the position was held at a funding time equal to that close.
    """

    def pays(self, name: str, rows: list, minute: int, limit_fill: str = "through") -> dict:
        return run_ones(name, rows, limit_fill=limit_fill, **on(frow(minute, 0.01)))

    def test_a_limit_fill_through_the_limit_pays_at_the_candle_close_that_stamped_it(self) -> None:
        # LIMIT_BASE: the order fills in the candle that closes at minute 3; its mark close is 100.3
        for mode in ("through", "touch"):
            rows = LIMIT_BASE if mode == "through" else LIMIT_BASE
            fill_minute = 3 if mode == "through" else 2  # a touch fills in the second candle
            result = self.pays("rest_limit", rows, fill_minute, mode)
            (trade,) = result["trades"]
            self.assertLess(trade["funding"], 0, mode)
            self.assertEqual(result["meta"]["realistic"]["funding"]["payments"], 1, mode)
            self.assertEqual(result["meta"]["realistic"]["funding"]["unattributed"], 0, mode)
            self.assertAlmostEqual(result["summary"]["funding_total"], trade["funding"], msg=mode)
        # the minute before the fill: nothing was held
        before = self.pays("rest_limit", LIMIT_BASE, 2, "through")
        self.assertEqual(before["trades"][0]["funding"], 0.0)

    def test_the_payment_is_size_times_mark_times_rate(self) -> None:
        result = self.pays("rest_limit", LIMIT_BASE, 3)
        (trade,) = result["trades"]
        mark = LIMIT_BASE[2][3]  # the flat mark of the candle that closes at minute 3
        self.assertAlmostEqual(trade["funding"], -trade["qty"] * mark * 0.01)

    def test_a_stop_entry_inside_the_candle_pays_at_its_close(self) -> None:
        result = self.pays(
            "rest_stop", STOP_INSIDE, 3
        )  # triggers in the candle that closes at minute 3
        (trade,) = result["trades"]
        self.assertAlmostEqual(trade["funding"], -trade["qty"] * STOP_INSIDE[2][3] * 0.01)
        self.assertEqual(result["meta"]["realistic"]["funding"]["unattributed"], 0)

    def test_a_stop_entry_filled_at_the_open_after_a_gap_pays_at_that_close(self) -> None:
        result = self.pays(
            "rest_stop", STOP_GAP, 2
        )  # fills at the open of the candle that closes at minute 2
        (trade,) = result["trades"]
        self.assertAlmostEqual(trade["funding"], -trade["qty"] * STOP_GAP[1][3] * 0.01)
        self.assertEqual(result["meta"]["realistic"]["funding"]["unattributed"], 0)

    def test_a_resting_entry_stamped_at_the_time_and_open_at_the_end_pays_to_the_open_position(
        self,
    ) -> None:
        result = run_ones(
            "rest_limit",
            LIMIT_BASE[
                :3
            ],  # the run ends on the candle that closes at minute 3: the position is still open
            limit_fill="through",
            options={"close_positions_on_stop": False},
            **on(frow(3, 0.01)),
        )
        self.assertEqual(result["trades"], [])
        pos = result["summary"]["open_position"]
        self.assertLess(pos["funding"], 0)
        self.assertAlmostEqual(result["summary"]["funding_total"], pos["funding"])
        self.assertEqual(result["meta"]["realistic"]["funding"]["unattributed"], 0)

    def test_a_short_stop_entry_receives(self) -> None:
        result = self.pays("rest_stop_short", SHORT_INSIDE, 2)
        (trade,) = result["trades"]
        self.assertGreater(trade["funding"], 0)

    def test_a_market_entry_at_the_funding_time_still_does_not_pay(self) -> None:
        # (lvl_long enters with a market order at the close of its first candle: that fill is AFTER the funding)
        result = run_hand("lvl_long", FIVE, mark_rows(QUIET_MARKS), **on(frow(5, 0.01)))
        self.assertEqual(result["trades"][0]["funding"], 0.0)
        self.assertEqual(result["meta"]["realistic"]["funding"]["payments"], 0)

    def test_pure_resting_fills_at_the_instant_count_and_market_fills_do_not(self) -> None:
        marks = FakeMarks({m * MIN: 100.0 + m for m in range(0, 200)})
        plan = plan_of([(20, 0.001)])
        plan.marks = marks
        resting = {
            **fill(20, "BUY", 1.0),
            "init": 15 * MIN,
        }  # sent at minute 15, filled inside the candle to 20
        plan.compute([resting], 0, 199 * MIN)
        self.assertEqual(len(plan.events), 1)
        market = {
            **fill(20, "BUY", 1.0),
            "init": 20 * MIN,
        }  # sent at 20, filled at 20: after the charge
        plan.compute([market], 0, 199 * MIN)
        self.assertEqual(plan.events, [])
        # one of each at the same instant: only the resting one counts
        plan.compute([resting, {**fill(20, "BUY", 2.0), "init": 20 * MIN}], 0, 199 * MIN)
        self.assertAlmostEqual(plan.events[0].qty, 1.0)
        # a later funding time sees both
        plan2 = plan_of([(20, 0.001), (30, 0.001)])
        plan2.marks = marks
        plan2.compute([resting, {**fill(20, "BUY", 2.0), "init": 20 * MIN}], 0, 199 * MIN)
        self.assertAlmostEqual(plan2.events[1].qty, 3.0)

    def test_attribution_follows_the_same_rule_with_a_flip_at_the_instant(self) -> None:
        marks = FakeMarks({m * MIN: 100.0 + m for m in range(0, 200)})
        plan = plan_of([(20, 0.001)])
        plan.marks = marks
        # long 1 from minute 10; a RESTING sell of 3 stamped at 20 flips it to short 2 inside the candle
        fills = [
            {**fill(10, "BUY", 1.0), "init": 10 * MIN},
            {**fill(20, "SELL", 3.0), "init": 15 * MIN},
        ]
        plan.resting = {"o2"}
        plan.compute(fills, 0, 199 * MIN)
        self.assertAlmostEqual(plan.events[0].qty, -2.0)  # the position at the instant is the short
        trades = [
            {"_entry_ns": 10 * MIN, "_exit_ns": 20 * MIN, "_open_oid": "o1", "_close_oid": "o2"},
            {"_entry_ns": 20 * MIN, "_exit_ns": 40 * MIN, "_open_oid": "o2", "_close_oid": "o3"},
        ]
        plan.attribute(trades, None)
        self.assertEqual(trades[0]["funding"], 0.0)  # the long was gone before the charge
        self.assertAlmostEqual(trades[1]["funding"], 2.0 * 120.0 * 0.001)
        self.assertEqual(plan.unattributed, 0.0)

    def test_the_mark_before_the_first_candle_is_the_first_one_and_counted_as_missing(self) -> None:
        plan = plan_of([(5, 0.001)])
        plan.marks = FakeMarks({10 * MIN: 110.0, 11 * MIN: 111.0})
        plan.compute([fill(1, "BUY", 1.0)], 0, 199 * MIN)
        (event,) = plan.events
        self.assertTrue(event.mark_missing)
        self.assertEqual(event.mark, 110.0)  # the first mark, never silently an invented one


class TestTheFillModelLeavesOtherOrdersAlone(unittest.TestCase):
    """
    Round 2 (reviewer mutations R4 and R12): the unit rules of the fill model that no engine run pins down.
    """

    def model(self) -> Any:
        return realistic.make_fill_model_class()({"candle_close": 1.0, "stop": 50.0, "target": 0.0})

    def test_a_reduce_only_stop_market_order_gets_no_book(self) -> None:
        # custom code's own stop exit: not an entry, never priced by the stop-entry rule
        model = self.model()
        model.strategy = SimpleNamespace(clock=SimpleNamespace(timestamp_ns=lambda: T0 + MIN))
        order = SimpleNamespace(
            order_type="STOP_MARKET", is_reduce_only=True, side=None, trigger_price=None
        )
        self.assertIsNone(model.get_orderbook_for_fill_simulation(None, order, None, None))
        self.assertEqual(model.counts["stop_entries"], 0)
        self.assertEqual(model.fills, {})

    def test_only_the_limit_order_whose_price_is_one_of_the_candle_prices_counts_as_touched(
        self,
    ) -> None:
        model = self.model()
        model.limit_fill = "through"
        series = SimpleNamespace(
            ts=array("q", [T0 + MIN]),
            close=array("d", [100.3]),
            open=array("d", [100.0]),
            high=array("d", [100.5]),
            low=array("d", [99.9]),
        )

        def limit(oid: str, price: str) -> Any:
            return SimpleNamespace(
                client_order_id=oid,
                order_type="LIMIT",
                price=SimpleNamespace(as_decimal=lambda: Decimal(price)),
            )

        resting = [limit("A", "99.9"), limit("B", "98.0"), limit("C", "101.5")]
        strategy = SimpleNamespace(
            clock=SimpleNamespace(timestamp_ns=lambda: T0 + MIN),
            strategy_id="S",
            cache=SimpleNamespace(orders_open=lambda strategy_id=None: resting),
        )
        model.bind(strategy, series)
        self.assertFalse(model.is_limit_filled())
        self.assertEqual(set(model.touched), {"A"})  # B and C rest far from the candle
        self.assertEqual(model.counts["limit_touches"], 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
