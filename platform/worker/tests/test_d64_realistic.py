"""
Patch D64: the realistic backtest mode (`platform_worker/realistic.py`, wired in `runner.execute`).

* the mark price: four `MarkPriceUpdate`s a minute (the extreme nearer to the open first, the close on the minute
  boundary), added before the candles, on the price grid, in chunks; the holes of the mark data;
* exits: a LAST candle through a level gives no exit, a mark through it does ("(mark 1 s)"); stop loss and take
  profit fills are the LEVEL worsened by `stop` / `target` bp, entries the candle close worsened by `candle_close` bp,
  long and short, both levels in one minute, a hole in the marks and the candle fallback, the newest mark fresh at
  every candle close (5-minute and 1-hour strategies), the same job twice;
* every golden with exits runs in realistic mode and `_lv_wanted` gives the level of every exit decided on the mark,
  one the mark really crossed and that matches what the strategy itself compares against;
* the guards (slippage, product, period, no mark data) and the fast mode being untouched;
* feeds, Kronos, a multi-timeframe warm-up, second candles, partial closes, flips, chunked exits, the block trace and
  the memory guard in realistic mode, with the mark candles in a real Parquet catalog.
"""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any
from unittest import mock

from platform_worker import fixtures, memory_guard, realistic, runner
from platform_worker.bar_series import BarSeries
from platform_worker.sandbox import load_strategy_module

from .test_golden_backtests import GOLDEN

MIN = 60_000_000_000
T0 = fixtures.T0_NS
QUIET5 = (
    60000.0,
    60006.0,
    59994.0,
    60000.0,
)  # a quiet LAST candle (levels of a 60006 entry: 59406 / 61206.2)
QUIET1 = (60000.0, 60003.0, 59997.0, 60000.0)  # a quiet MARK candle


def D(value: Any) -> Decimal:
    return Decimal(repr(value))


def worse(level: str, bps: str, buy: bool) -> Decimal:
    """
    The hand rule: the level moved `bps` against the order, then to the 0.1 grid against the order.
    """
    price = D(float(level)) * (1 + (1 if buy else -1) * Decimal(bps) / 10000)
    return (price / Decimal("0.1")).to_integral_value(
        rounding=ROUND_CEILING if buy else ROUND_FLOOR
    ) * Decimal("0.1")


def bars_of(instrument: Any, rows: list, minutes: int, *, price_type: str = "LAST") -> list:
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    interval = {1: "1-MINUTE", 5: "5-MINUTE", 60: "1-HOUR"}[minutes]
    bar_type = BarType.from_str(f"{instrument.id}-{interval}-{price_type}-EXTERNAL")
    out = []
    for k, (o, h, low, c) in enumerate(rows):
        ts = T0 + (k + 1) * minutes * MIN
        out.append(
            Bar(
                bar_type,
                Price(o, 2),
                Price(h, 2),
                Price(low, 2),
                Price(c, 2),
                Quantity(10, instrument.size_precision),
                ts,
                ts,
            )
        )
    return out


def mark_rows(rows: list, skip: set[int] | None = None, first: int = T0) -> list[tuple]:
    """
    Mark candle rows `(close ns, o, h, l, c)` of 1-minute candles that follow each other from `first`.
    """
    return [(first + (k + 1) * MIN, *row) for k, row in enumerate(rows) if k not in (skip or set())]


def reader_of(rows: list[tuple]):
    return lambda a, b: [r for r in rows if a <= r[0] <= b]


def job_of(name: str, instrument: Any, bars: list, **extra: Any) -> dict[str, Any]:
    return {
        "job_id": f"d64-{name}",
        "code": (GOLDEN / f"{name}.py").read_text(),
        "code_origin": "compiled",
        "instrument_id": str(instrument.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": 100000,
        "mode": "realistic",
        **extra,
    }


def run_hand(
    name: str,
    last_rows: list,
    marks: list[tuple],
    *,
    minutes: int = 5,
    code_extra: str = "",
    **extra: Any,
) -> dict[str, Any]:
    instrument = fixtures.make_instrument()
    bars = bars_of(instrument, last_rows, minutes)
    job = job_of(name, instrument, bars, **extra)
    job["code"] += code_extra
    return runner.execute(
        job, lambda *_: None, instrument=instrument, bars=bars, mark_reader=reader_of(marks)
    )


def iso_of(ns: int) -> str:
    return runner.R.iso(ns)


def exits(result: dict) -> list[dict]:
    return [o for o in result["orders"] if o["reduce_only"]]


def entries(result: dict) -> list[dict]:
    return [o for o in result["orders"] if not o["reduce_only"]]


def stable(result: dict) -> str:
    doc = json.loads(json.dumps(result))
    doc["meta"].pop("elapsed_secs", None)
    return json.dumps(doc, sort_keys=True)


def with_marks(rows: list, override: dict[int, tuple]) -> list:
    out = list(rows)
    for k, row in override.items():
        out[k] = row
    return out


FIVE = [QUIET5] * 5  # five 5-minute candles = 25 minutes of marks
QUIET_MARKS = [QUIET1] * 25


class TestTheMarkPrices(unittest.TestCase):
    """
    The mark price the engine is given.
    """

    def setUp(self) -> None:
        self.instrument = fixtures.make_instrument()

    def series(self, rows: list[tuple]) -> realistic.MarkSeries:
        return realistic.load_marks(reader_of(rows), T0, T0 + 10_000 * MIN)

    def test_four_marks_a_minute_the_nearer_extreme_first(self) -> None:
        rows = mark_rows(
            [
                (100.0, 100.4, 98.0, 99.0),  # low is farther than high: high first, then low
                (100.0, 103.0, 99.8, 101.0),  # high is farther than low: low first
            ]
        )
        chunks = list(realistic.mark_chunks(self.series(rows), self.instrument))
        got = [(m.ts_event - T0, float(m.value)) for chunk in chunks for m in chunk]
        s = 1_000_000_000
        self.assertEqual(
            got,
            [
                (15 * s, 100.4),
                (30 * s, 98.0),
                (45 * s, 99.0),
                (60 * s, 99.0),
                (75 * s, 99.8),
                (90 * s, 103.0),
                (105 * s, 101.0),
                (120 * s, 101.0),
            ],
        )

    def test_the_close_is_stamped_exactly_on_the_minute_boundary_which_is_the_candle_close(
        self,
    ) -> None:
        rows = mark_rows([QUIET1] * 10)
        stamps = [
            m.ts_event for c in realistic.mark_chunks(self.series(rows), self.instrument) for m in c
        ]
        for k in range(1, 11):
            self.assertIn(T0 + k * MIN, stamps)

    def test_prices_are_on_the_grid_of_the_instrument(self) -> None:
        rows = mark_rows([(100.04, 100.46, 99.93, 100.07)])
        marks = [m for c in realistic.mark_chunks(self.series(rows), self.instrument) for m in c]
        for m in marks:
            self.assertEqual(Decimal(str(m.value)) % Decimal("0.1"), 0, m.value)

    def test_chunks_are_not_bigger_than_asked_and_keep_the_order(self) -> None:
        rows = mark_rows([QUIET1] * 30)
        series = self.series(rows)
        chunks = list(realistic.mark_chunks(series, self.instrument, chunk=50))
        self.assertGreater(len(chunks), 1)
        self.assertEqual(sum(len(c) for c in chunks), 30 * realistic.MARKS_PER_MINUTE)
        stamps = [m.ts_event for c in chunks for m in c]
        self.assertEqual(stamps, sorted(stamps))

    def test_off_grid_repeated_and_outside_candles_are_dropped(self) -> None:
        good = mark_rows([QUIET1] * 3)
        rows = [*good, good[1], (good[0][0] + 7, *good[0][1:]), (T0, *QUIET1)]
        series = realistic.load_marks(reader_of(rows), T0, T0 + 3 * MIN)
        self.assertEqual(len(series), 3)

    def test_holes_are_counted_as_runs_of_minutes(self) -> None:
        rows = mark_rows([QUIET1] * 20, skip={3, 4, 5, 12})
        holes = realistic.holes_of(self.series(rows), T0, T0 + 20 * MIN)
        self.assertEqual(
            [(a, b, n) for a, b, n in holes],
            [(T0 + 4 * MIN, T0 + 6 * MIN, 3), (T0 + 13 * MIN, T0 + 13 * MIN, 1)],
        )
        self.assertEqual(
            realistic.holes_of(self.series(mark_rows([QUIET1] * 20)), T0, T0 + 20 * MIN), []
        )

    def test_a_missing_tail_is_a_hole_too(self) -> None:
        holes = realistic.holes_of(self.series(mark_rows([QUIET1] * 15)), T0, T0 + 20 * MIN)
        self.assertEqual(sum(h[2] for h in holes), 5)


class TestTheGuards(unittest.TestCase):
    def test_slippage_defaults_and_limits(self) -> None:
        self.assertEqual(
            realistic.normalize_slippage(None), {"candle_close": 1.0, "stop": 5.0, "target": 0.0}
        )
        self.assertEqual(
            realistic.normalize_slippage({"stop": 7})["stop"], 7.0, "a part of the fields is fine"
        )
        for bad in (
            {"stop": -1},
            {"target": -0.01},
            {"candle_close": 100.5},
            {"stop": "5"},
            {"stop": True},
            {"stop": float("nan")},
            {"slow": 1},
            [1, 2],
        ):
            with self.assertRaises(realistic.RealisticError, msg=bad):
                realistic.normalize_slippage(bad)

    def test_a_period_that_is_too_long_names_the_longest_one(self) -> None:
        self.assertIsNone(realistic.period_problem(T0, T0 + 270 * 86_400 * 1_000_000_000))
        message = realistic.period_problem(T0, T0 + 300 * 86_400 * 1_000_000_000)
        self.assertIn("270 days", message)
        self.assertIn("Fast mode", message)

    def run_job(self, **extra: Any) -> dict:
        return run_hand("lvl_long", FIVE, mark_rows(QUIET_MARKS), **extra)

    def test_a_job_with_bad_slippage_or_mode_is_a_job_error(self) -> None:
        with self.assertRaisesRegex(runner.JobError, "between 0 and 100"):
            self.run_job(slippage_bps={"stop": 101})
        with self.assertRaisesRegex(runner.JobError, "mode must be"):
            self.run_job(mode="fancy")

    def test_a_coin_without_a_mark_price_is_refused(self) -> None:
        instrument = fixtures.make_instrument()
        bars = bars_of(instrument, FIVE, 5)
        job = job_of("lvl_long", instrument, bars, instrument_id="BTCUSDT-SPOT.BYBIT")
        with self.assertRaisesRegex(runner.JobError, "LINEAR or INVERSE"):
            runner.execute(job, lambda *_: None, instrument=instrument, bars=bars)

    def test_the_limit_is_exactly_270_days_counted_from_the_first_candle_close(self) -> None:
        day = 86_400 * 1_000_000_000
        self.assertIsNone(realistic.period_problem(T0, T0 + 270 * day))
        message = realistic.period_problem(T0, T0 + 270 * day + MIN)
        self.assertIn("271 days", message)  # (never "270 days; ... at most 270 days")
        self.assertIn("at most 270 days", message)
        # the job: a first candle that closes at the start and a last one 270 days later is not too long
        instrument = fixtures.make_instrument()
        bars = bars_of(instrument, [QUIET5] * 2, 5)
        from nautilus_trader.model import Bar

        last = bars[-1]
        end = int(bars[0].ts_event) + 270 * day
        bars[-1] = Bar(
            last.bar_type, last.open, last.high, last.low, last.close, last.volume, end, end
        )
        with self.assertRaisesRegex(
            runner.JobError, "no mark price candles"
        ):  # not the period error
            runner.execute(
                job_of("lvl_long", instrument, bars),
                lambda *_: None,
                instrument=instrument,
                bars=bars,
                mark_reader=lambda a, b: [],
            )

    def test_a_period_over_the_limit_fails_before_anything_is_read(self) -> None:
        instrument = fixtures.make_instrument()
        rows = [QUIET5] * 3
        bars = bars_of(instrument, rows, 5)
        # stretch the period: the last candle closes 300 days later
        from nautilus_trader.model import Bar

        last = bars[-1]
        late = Bar(
            last.bar_type,
            last.open,
            last.high,
            last.low,
            last.close,
            last.volume,
            T0 + 300 * 86_400 * 1_000_000_000,
            T0 + 300 * 86_400 * 1_000_000_000,
        )
        bars[-1] = late
        reader = mock.Mock(return_value=[])
        with self.assertRaisesRegex(runner.JobError, "at most 270 days"):
            runner.execute(
                job_of("lvl_long", instrument, bars),
                lambda *_: None,
                instrument=instrument,
                bars=bars,
                mark_reader=reader,
            )
        reader.assert_not_called()

    def test_no_mark_candles_at_all_is_a_job_error_that_says_what_to_do(self) -> None:
        with self.assertRaisesRegex(runner.JobError, "download the mark data"):
            run_hand("lvl_long", FIVE, [])


class TestExitsOnTheMarkPrice(unittest.TestCase):
    def test_a_last_candle_through_both_levels_with_a_quiet_mark_gives_no_exit(self) -> None:
        last = list(FIVE)
        last[2] = (60000.0, 61300.0, 59300.0, 60000.0)
        result = run_hand("lvl_long", last, mark_rows(QUIET_MARKS))
        self.assertEqual(result["meta"]["realistic"]["exits_on_mark"], 0)
        self.assertEqual(len(entries(result)), 1)
        # the only exit is the close of the position at the end of the run, at the last candle close
        (final,) = exits(result)
        self.assertEqual(final["time"], iso_of(T0 + 25 * MIN))

    def test_a_mark_through_the_stop_exits_at_the_level_worsened_by_the_stop_bps(self) -> None:
        marks = mark_rows(with_marks(QUIET_MARKS, {12: (60000.0, 60010.0, 59380.0, 59500.0)}))
        result = run_hand("lvl_long", FIVE, marks)
        (buy, *_), (sell, *_rest) = (entries(result), exits(result))
        self.assertEqual(buy["avg_price"], float(worse("60000.0", "1", True)))  # 60006.0
        # stop level of a 60006.0 long: 59405.94. The strategy rounds it UP to 59406.0, but a mark triggers at or
        # below 59405.94, so the reference is its floor on the grid, 59405.9 (D64 round 2)
        self.assertEqual(sell["avg_price"], float(worse("59405.9", "5", False)))  # 59376.1
        self.assertEqual(sell["avg_price"], 59376.1)
        self.assertEqual(
            sell["time"], iso_of(T0 + 12 * MIN + 30 * 1_000_000_000)
        )  # not a candle close
        self.assertEqual(result["meta"]["realistic"]["exits_on_mark"], 1)
        self.assertEqual(result["warnings"], [])

    def test_the_stop_fill_follows_the_stop_bps(self) -> None:
        marks = mark_rows(with_marks(QUIET_MARKS, {12: (60000.0, 60010.0, 59380.0, 59500.0)}))
        for bps in ("0", "20", "100"):
            result = run_hand("lvl_long", FIVE, marks, slippage_bps={"stop": float(bps)})
            self.assertEqual(
                exits(result)[0]["avg_price"], float(worse("59405.9", bps, False)), bps
            )

    def test_a_mark_through_the_take_profit_exits_at_the_level_worsened_by_the_target_bps(
        self,
    ) -> None:
        marks = mark_rows(with_marks(QUIET_MARKS, {12: (60000.0, 61260.0, 59990.0, 61200.0)}))
        by_default = run_hand("lvl_long", FIVE, marks)
        # take profit level of a 60006.0 long: 61206.12, rounded UP to 61206.2; target 0: no slippage
        self.assertEqual(exits(by_default)[0]["avg_price"], 61206.2)
        with_target = run_hand("lvl_long", FIVE, marks, slippage_bps={"target": 2.0})
        self.assertEqual(exits(with_target)[0]["avg_price"], float(worse("61206.2", "2", False)))
        self.assertEqual(exits(with_target)[0]["avg_price"], 61193.9)

    def test_a_short_pays_more_on_the_way_out_and_gets_less_on_the_way_in(self) -> None:
        stop = mark_rows(with_marks(QUIET_MARKS, {12: (60000.0, 60700.0, 59990.0, 60500.0)}))
        result = run_hand("lvl_short", FIVE, stop)
        self.assertEqual(entries(result)[0]["avg_price"], 59994.0)  # sold 1 bp under the close
        # stop of a 59994.0 short: 60593.94; a short's mark triggers at or above it, so the reference is its
        # ceiling on the grid, 60594.0 (the strategy's own level rounds down to 60593.9); bought 5 bp above it
        self.assertEqual(exits(result)[0]["avg_price"], float(worse("60594.0", "5", True)))
        self.assertEqual(exits(result)[0]["avg_price"], 60624.3)
        take = mark_rows(with_marks(QUIET_MARKS, {12: (60000.0, 60010.0, 58700.0, 58900.0)}))
        result = run_hand("lvl_short", FIVE, take, slippage_bps={"target": 3.0})
        # take profit of a 59994.0 short: 58794.12 -> 58794.1; bought 3 bp above it
        self.assertEqual(exits(result)[0]["avg_price"], float(worse("58794.1", "3", True)))

    def test_entries_are_the_candle_close_worsened_by_the_candle_close_bps(self) -> None:
        for bps in ("0", "7", "50"):
            long = run_hand(
                "lvl_long", FIVE, mark_rows(QUIET_MARKS), slippage_bps={"candle_close": float(bps)}
            )
            self.assertEqual(entries(long)[0]["avg_price"], float(worse("60000.0", bps, True)))
            short = run_hand(
                "lvl_short", FIVE, mark_rows(QUIET_MARKS), slippage_bps={"candle_close": float(bps)}
            )
            self.assertEqual(entries(short)[0]["avg_price"], float(worse("60000.0", bps, False)))

    def test_both_levels_inside_one_minute_the_nearer_extreme_decides(self) -> None:
        # open 61000: the high (61300) is nearer than the low (59300): the take profit comes first
        take_first = mark_rows(with_marks(QUIET_MARKS, {12: (61000.0, 61300.0, 59300.0, 60000.0)}))
        result = run_hand("lvl_long", FIVE, take_first)
        self.assertEqual(exits(result)[0]["avg_price"], 61206.2)
        self.assertEqual(result["meta"]["realistic"]["exits_on_mark"], 1)
        # open 60000: the low is nearer than the high: the stop loss comes first
        stop_first = mark_rows(with_marks(QUIET_MARKS, {12: (60000.0, 61300.0, 59300.0, 60000.0)}))
        result = run_hand("lvl_long", FIVE, stop_first)
        self.assertEqual(exits(result)[0]["avg_price"], 59376.1)

    def test_a_stop_decided_on_a_mark_already_far_beyond_it_is_filled_at_that_mark(self) -> None:
        # D64 round 2 (B2). Every mark at 59300: the stop (59405.9) was crossed before the position existed, no
        # earlier mark shows the crossing. Fast mode fills a gapped stop at the open; so does this.
        all_low = mark_rows([(59300.0, 59300.0, 59300.0, 59300.0)] * 25)
        result = run_hand("lvl_long", FIVE, all_low)
        (stop, *_) = exits(result)
        self.assertEqual(
            stop["avg_price"], float(worse("59300.0", "5", False))
        )  # 59270.3, not 59376.1
        self.assertGreaterEqual(result["meta"]["realistic"]["gap_exits"], 1)
        self.assertIn("stop_gap_exits", [w["code"] for w in result["warnings"]])
        # the same exit with a crossing the marks do show keeps the level (the other tests of this class)
        shown = mark_rows(with_marks(QUIET_MARKS, {12: (60000.0, 60010.0, 59300.0, 59300.0)}))
        again = run_hand("lvl_long", FIVE, shown)
        self.assertEqual(exits(again)[0]["avg_price"], 59376.1)
        self.assertEqual(again["meta"]["realistic"]["gap_exits"], 0)
        self.assertNotIn("stop_gap_exits", [w["code"] for w in again["warnings"]])

    def test_the_first_mark_after_a_hole_far_below_the_stop_is_the_fill(self) -> None:
        last = [QUIET5] * 100  # 500 minutes: seven missing minutes are 1.4 %
        rows = [QUIET1] * 7 + [None] * 7 + [(58000.0, 58000.0, 58000.0, 58000.0)] * 486
        marks = [(T0 + (k + 1) * MIN, *row) for k, row in enumerate(rows) if row is not None]
        result = run_hand("lvl_long", last, marks)
        (stop, *_) = exits(result)
        self.assertEqual(stop["avg_price"], float(worse("58000.0", "5", False)))  # 57971.0
        self.assertGreaterEqual(result["meta"]["realistic"]["gap_exits"], 1)
        self.assertIn("stop_gap_exits", [w["code"] for w in result["warnings"]])

    def test_a_short_in_a_gap_pays_the_mark_when_it_is_above_the_stop(self) -> None:
        all_high = mark_rows([(60700.0, 60700.0, 60700.0, 60700.0)] * 25)
        result = run_hand("lvl_short", FIVE, all_high)
        (stop, *_) = exits(result)
        self.assertEqual(stop["avg_price"], float(worse("60700.0", "5", True)))  # 60730.4
        self.assertGreaterEqual(result["meta"]["realistic"]["gap_exits"], 1)

    def test_a_take_profit_in_a_gap_keeps_its_level(self) -> None:
        all_high = mark_rows([(62000.0, 62000.0, 62000.0, 62000.0)] * 25)
        result = run_hand("lvl_long", FIVE, all_high)
        (take, *_) = exits(result)
        self.assertEqual(take["avg_price"], 61206.2)  # the level (conservative), not the mark
        self.assertEqual(result["meta"]["realistic"]["gap_exits"], 0)

    def test_the_previous_mark_is_the_one_before_in_time(self) -> None:
        # unit test of the lookup the gap rule stands on
        instrument = fixtures.make_instrument()
        model = realistic.make_fill_model_class()({"candle_close": 1.0, "stop": 5.0, "target": 0.0})
        series = realistic.load_marks(
            reader_of(mark_rows([(100.0, 103.0, 99.0, 101.0)] * 2 + [None] * 0)), T0, T0 + 10 * MIN
        )
        model.marks, model.inc = series, instrument.price_increment.as_decimal()
        s = 1_000_000_000
        # candle 1: open T0, path (99 first, 103, 101, 101)? 103-100 > 100-99: low first
        self.assertEqual(model._previous_mark(T0 + 30 * s), (T0 + 15 * s, Decimal("99.0")))
        self.assertEqual(model._previous_mark(T0 + 60 * s), (T0 + 45 * s, Decimal("101.0")))
        # the first mark of the second candle follows the last of the first
        self.assertEqual(model._previous_mark(T0 + 75 * s), (T0 + 60 * s, Decimal("101.0")))
        self.assertIsNone(model._previous_mark(T0 + 17 * s))  # not a mark
        self.assertIsNone(model._previous_mark(T0 + 15 * s))  # nothing before the first candle

    def test_a_crossing_is_only_seen_by_a_mark_that_the_position_lived_through(self) -> None:
        from types import SimpleNamespace

        instrument = fixtures.make_instrument()
        model = realistic.make_fill_model_class()({"candle_close": 1.0, "stop": 5.0, "target": 0.0})
        # one mark candle: path (low first) 98 at +15 s, 103 at +30 s; the mark that decides is the one at +30 s
        model.marks = realistic.load_marks(
            reader_of(mark_rows([(100.0, 103.0, 98.0, 101.0)])), T0, T0 + 10 * MIN
        )
        model.inc = instrument.price_increment.as_decimal()
        s = 1_000_000_000

        def reference(opened: int, mark_ts: int, mark: float, level: str) -> Decimal:
            model.strategy = SimpleNamespace(_mk_px=mark, _mk_ts=mark_ts, be_level=float(level))
            pos = SimpleNamespace(signed_qty=-1, ts_opened=opened, avg_px_open=100.0)
            # a short's break-even stop at `level`; the previous mark (+15 s) was 98.0
            return model.stop_reference(
                Decimal(level), pos, "break-even stop (mark 1 s)", instrument, False
            )

        # the short existed at +15 s (98.0 is below its stop 99.0: not crossed): the crossing is seen, the level stays
        self.assertEqual(reference(T0 + 15 * s, T0 + 30 * s, 103.0, "99.0"), Decimal("99.0"))
        # opened after that mark (at +20 s): the previous mark says nothing about it: the deciding mark 103 is the fill
        self.assertEqual(reference(T0 + 20 * s, T0 + 30 * s, 103.0, "99.0"), Decimal("103.0"))
        self.assertEqual(model.counts["gap_exits"], 1)

    def test_the_chunks_of_one_exit_keep_the_reference_of_its_first_chunk(self) -> None:
        from types import SimpleNamespace

        instrument = fixtures.make_instrument()
        model = realistic.make_fill_model_class()({"candle_close": 1.0, "stop": 5.0, "target": 0.0})
        model.marks = realistic.load_marks(
            reader_of(mark_rows([(100.0, 103.0, 98.0, 101.0)] * 3)), T0, T0 + 10 * MIN
        )
        model.inc = instrument.price_increment.as_decimal()
        s = 1_000_000_000
        pos = SimpleNamespace(signed_qty=-1, ts_opened=T0 + 15 * s, avg_px_open=100.0)

        def chunk(mark_ts: int, mark: float, reason: str = "break-even stop (mark 1 s)") -> Decimal:
            model.strategy = SimpleNamespace(
                _mk_px=mark, _mk_ts=mark_ts, be_level=99.0, trail_level=99.0
            )
            return model.stop_reference(Decimal("99.0"), pos, reason, instrument, False)

        # the first chunk: the crossing is seen (98.0 at +15 s, 103.0 at +30 s, a short's stop at 99.0)
        self.assertEqual(chunk(T0 + 30 * s, 103.0), Decimal("99.0"))
        # the next chunks go out at later marks, where the previous mark is already beyond the stop: same reference,
        # no gap counted
        self.assertEqual(chunk(T0 + 45 * s, 105.0), Decimal("99.0"))
        self.assertEqual(chunk(T0 + 120 * s, 110.0), Decimal("99.0"))
        self.assertEqual(model.counts["gap_exits"], 0)
        # another exit (another reason) is its own: it is priced from its own first chunk
        self.assertEqual(chunk(T0 + 105 * s, 108.0, "trailing stop (mark 1 s)"), Decimal("108.0"))
        self.assertEqual(model.counts["gap_exits"], 1)

    def test_the_heartbeat_lists_the_features(self) -> None:
        import tempfile

        from platform_worker import worker

        with tempfile.TemporaryDirectory() as tmp:
            root = __import__("pathlib").Path(tmp)
            worker.ensure_dirs(root)
            worker.heartbeat(root, force=True)
            doc = json.loads((root / "status" / "_worker.json").read_text())
        # D66 added the features `funding`, `limit_through` and `stop_entry_slippage` to the list
        self.assertEqual(
            doc["features"], ["realistic", "funding", "limit_through", "stop_entry_slippage"]
        )
        self.assertIn("ts", doc)

    def test_too_many_missing_mark_minutes_fail_the_job_but_a_short_tail_does_not(self) -> None:
        last = [QUIET5] * 20  # 100 minutes
        with self.assertRaisesRegex(runner.JobError, "of the mark price data are missing"):
            run_hand("lvl_long", last, mark_rows([QUIET1] * 100, skip={20, 21, 22}))  # 3 %
        # a tail of at most 15 minutes (the candle that closed seconds ago) is a hole, not a failure
        result = run_hand("lvl_long", last, mark_rows([QUIET1] * 100, skip=set(range(88, 100))))
        self.assertEqual(result["meta"]["realistic"]["mark_hole_minutes"], 12)
        self.assertIn("mark_data_holes", [w["code"] for w in result["warnings"]])

    def test_sub_minute_candles_get_their_warning(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 600, interval="5-SECOND", source="INTERNAL")
        marks = mark_rows([QUIET1] * 60, first=int(bars[0].ts_event) // MIN * MIN)
        job = job_of("ema_cross_5s", instrument, bars)
        result = runner.execute(
            job, lambda *_: None, instrument=instrument, bars=bars, mark_reader=reader_of(marks)
        )
        self.assertIn("realistic_sub_minute", [w["code"] for w in result["warnings"]])
        self.assertNotIn(
            "realistic_sub_minute",
            [w["code"] for w in run_hand("lvl_long", FIVE, mark_rows(QUIET_MARKS))["warnings"]],
        )

    def test_custom_code_says_that_only_its_orders_were_priced(self) -> None:
        marks = mark_rows(QUIET_MARKS)
        compiled = run_hand("lvl_long", FIVE, marks)
        self.assertNotIn("realistic_custom_code", [w["code"] for w in compiled["warnings"]])
        custom = run_hand("lvl_long", FIVE, marks, code_origin="custom")
        self.assertIn("realistic_custom_code", [w["code"] for w in custom["warnings"]])

    def test_a_hole_in_the_marks_falls_back_to_the_candle_check_and_says_so(self) -> None:
        last = [QUIET5] * 60  # 300 minutes: one missing minute is 0.3 %
        last[2] = (
            60000.0,
            60010.0,
            59380.0,
            59500.0,
        )  # LAST low through the stop, minutes 10 to 14
        marks = mark_rows([QUIET1] * 300, skip={14})  # the last minute of that candle has no mark
        result = run_hand("lvl_long", last, marks)
        info = result["meta"]["realistic"]
        self.assertEqual((info["mark_holes"], info["mark_hole_minutes"]), (1, 1))
        self.assertEqual(info["exits_on_mark"], 0)
        (stop,) = exits(result)[:1]
        # decided at the candle close (minute 15), priced from the candle close with the candle_close bps
        self.assertEqual(stop["time"], iso_of(T0 + 15 * MIN))
        self.assertEqual(stop["avg_price"], float(worse("59500.0", "1", False)))
        self.assertEqual([w["code"] for w in result["warnings"]], ["mark_data_holes"])
        self.assertIn("1 of 300 minutes", result["warnings"][0]["message"])

    def test_the_newest_mark_is_fresh_at_every_candle_close(self) -> None:
        overlay = """

_Compiled = GraphStrategy


class GraphStrategy(_Compiled):
    fresh_at_bars = []

    def on_bar(self, bar):
        GraphStrategy.fresh_at_bars.append(self._mark_fresh())
        super().on_bar(bar)
"""
        for minutes, count in ((5, 12), (60, 6)):
            instrument = fixtures.make_instrument()
            bars = bars_of(instrument, [QUIET5] * count, minutes)
            marks = mark_rows([QUIET1] * count * minutes)
            job = job_of("lvl_long", instrument, bars)
            job["code"] += overlay
            seen: list[bool] = []
            real = runner.load_strategy_module

            def loader(code: str, seen: list[bool] = seen, real: Any = real) -> Any:
                module = real(code)
                module.GraphStrategy.fresh_at_bars = seen
                return module

            with mock.patch.object(runner, "load_strategy_module", loader):
                result = runner.execute(
                    job,
                    lambda *_: None,
                    instrument=instrument,
                    bars=bars,
                    mark_reader=reader_of(marks),
                )
            self.assertEqual(len(seen), count)
            self.assertTrue(all(seen), f"{minutes}-minute candles: {seen}")
            self.assertEqual(result["meta"]["realistic"]["mark_holes"], 0)

    def test_the_same_job_twice_gives_the_same_document(self) -> None:
        marks = mark_rows(with_marks(QUIET_MARKS, {12: (60000.0, 60010.0, 59380.0, 59500.0)}))
        first = stable(run_hand("lvl_long", FIVE, marks))
        second = stable(run_hand("lvl_long", FIVE, marks))
        self.assertEqual(first, second)

    def test_a_job_that_asks_for_level_orders_still_runs_on_the_mark_price(self) -> None:
        marks = mark_rows(with_marks(QUIET_MARKS, {12: (60000.0, 60010.0, 59380.0, 59500.0)}))
        result = run_hand("lvl_long", FIVE, marks, options={"level_exits": True})
        self.assertEqual(
            {o["type"] for o in result["orders"]}, {"MARKET"}
        )  # no resting stop orders
        self.assertEqual(result["meta"]["realistic"]["exits_on_mark"], 1)
        # (in a fast job the same option makes resting STOP_MARKET / MARKET_IF_TOUCHED orders)
        instrument = fixtures.make_instrument()
        bars = bars_of(instrument, FIVE, 5)
        fast = runner.execute(
            job_of("lvl_long", instrument, bars, mode="fast", options={"level_exits": True}),
            lambda *_: None,
            instrument=instrument,
            bars=bars,
        )
        self.assertTrue({o["type"] for o in fast["orders"]} - {"MARKET"})

    def test_buys_never_pay_less_and_sells_never_get_less_than_the_candle_close(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 800)
        marks = mark_rows(
            [(float(b.open), float(b.high), float(b.low), float(b.close)) for b in bars]
        )
        job = job_of(
            "ema_cross",
            instrument,
            bars,
            slippage_bps={"candle_close": 10.0, "stop": 10.0, "target": 10.0},
        )
        result = runner.execute(
            job, lambda *_: None, instrument=instrument, bars=bars, mark_reader=reader_of(marks)
        )
        closes = {iso_of(int(b.ts_event)): float(b.close) for b in bars}
        checked = 0
        for order in result["orders"]:
            close = closes.get(order["time"])
            if close is None:
                continue
            checked += 1
            if order["side"] == "BUY":
                self.assertGreater(order["avg_price"], close, order)
            else:
                self.assertLess(order["avg_price"], close, order)
        self.assertGreater(checked, 4)


class TestTheLimitOrdersAndTheFastMode(unittest.TestCase):
    def test_limit_orders_fill_as_in_a_fast_job(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 1500)
        marks = mark_rows(
            [(float(b.open), float(b.high), float(b.low), float(b.close)) for b in bars]
        )
        fast = runner.execute(
            job_of("rest_limit", instrument, bars, mode="fast", options={"level_exits": True}),
            lambda *_: None,
            instrument=instrument,
            bars=bars,
        )
        real = runner.execute(
            job_of("rest_limit", instrument, bars, slippage_bps={"candle_close": 0.0}),
            lambda *_: None,
            instrument=instrument,
            bars=bars,
            mark_reader=reader_of(marks),
        )
        limits_fast = [o for o in fast["orders"] if o["type"] == "LIMIT"]
        limits_real = [o for o in real["orders"] if o["type"] == "LIMIT"]
        self.assertTrue(limits_fast)
        self.assertEqual(limits_real[0]["avg_price"], limits_fast[0]["avg_price"])
        self.assertEqual(
            [(o["time"], o["avg_price"]) for o in limits_real][:5],
            [(o["time"], o["avg_price"]) for o in limits_fast][:5],
        )

    def test_a_fast_job_never_builds_the_realistic_fill_model(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 300)
        with (
            mock.patch.object(
                realistic, "make_fill_model_class", side_effect=AssertionError("fill model built")
            ),
            mock.patch.object(realistic, "mark_chunks", side_effect=AssertionError("marks made")),
        ):
            for mode in ({}, {"mode": "fast"}):
                runner.execute(
                    job_of("ema_cross", instrument, bars, **{"mode": "fast", **mode}),
                    lambda *_: None,
                    instrument=instrument,
                    bars=bars,
                )

    def test_a_job_without_a_mode_is_a_fast_job(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 600)
        plain = job_of("kitchen_sink", instrument, bars)
        del plain["mode"]
        plain["options"] = {"level_exits": True}
        fast = {**plain, "mode": "fast"}
        docs = [
            stable(runner.execute(dict(j), lambda *_: None, instrument=instrument, bars=bars))
            for j in (plain, fast)
        ]
        self.assertEqual(docs[0], docs[1])
        self.assertNotIn('"realistic"', docs[0])


EXIT_GOLDENS = sorted(
    p.stem
    for p in GOLDEN.glob("*.py")
    if "_lv_wanted" in p.read_text() and not p.stem.startswith("feeds_")
)


_REAL_MODEL_CLASS = realistic.make_fill_model_class


def recording_model(log: list[dict]):
    """
    The realistic fill model that also records, for each exit decided on the mark, the level it priced from and what
    the strategy compares against.
    """
    base = _REAL_MODEL_CLASS()

    class Recording(base):  # type: ignore[valid-type, misc]
        last_ref = None

        def stop_reference(self, level, pos, reason, instrument, is_target):
            self.last_ref = super().stop_reference(level, pos, reason, instrument, is_target)
            return self.last_ref

        def get_orderbook_for_fill_simulation(self, instrument, order, best_bid, best_ask):
            strategy = self.strategy
            reason = str(getattr(strategy, "_exit_reason", None) or "")
            row = None
            gaps_before = self.counts["gap_exits"]
            if order.is_reduce_only and realistic.MARK_TAG in reason:
                pos = list(
                    strategy.cache.positions_open(
                        instrument_id=strategy._instrument_id, strategy_id=strategy.strategy_id
                    )
                )[0]
                log.append(
                    row := {
                        "reason": reason,
                        "level": self._level(reason, instrument),
                        "be": getattr(strategy, "be_level", None),
                        "mark": D(strategy._mk_px),
                        "entry": D(float(pos.avg_px_open)),
                        "long": pos.signed_qty > 0,
                        "trail": getattr(strategy, "trail_level", None),
                        "inc": instrument.price_increment.as_decimal(),
                        "module": strategy.__class__.__module__,
                    }
                )
            book = super().get_orderbook_for_fill_simulation(instrument, order, best_bid, best_ask)
            if row is not None:
                row["ref"] = self.last_ref
                row["gap"] = self.counts["gap_exits"] > gaps_before
            return book

    return Recording


def check_exit_rows(
    case: unittest.TestCase, name: str, log: list[dict], kinds: dict[str, int]
) -> int:
    """
    Every exit decided on the mark has a level, on the price grid, that the deciding mark had crossed, and (stop loss,
    take profit, trailing stop) the level the strategy itself computes from its entry or its trail, to one tick.
    """
    module = load_strategy_module((GOLDEN / f"{name}.py").read_text())
    for row in log:
        kind = row["reason"].split(" (mark")[0]
        kinds[kind] = kinds.get(kind, 0) + 1
        level, inc, mark, long = row["level"], row["inc"], row["mark"], row["long"]
        case.assertIsNotNone(level, (name, row["reason"]))
        case.assertEqual(level % inc, 0, (name, "level off the grid"))
        # a long's stop and a short's target are below the entry (the mark fell to the level), the others above
        case.assertTrue(
            mark >= level if (kind == "take profit") == long else mark <= level, (name, row)
        )
        exact = None
        if kind == "stop loss" and module.GRAPH_STOP_LOSS_PCT is not None:
            pct = Decimal(repr(module.GRAPH_STOP_LOSS_PCT))
            exact = row["entry"] * (1 - pct / 100 if long else 1 + pct / 100)
        elif kind == "take profit" and module.GRAPH_TAKE_PROFIT_PCT is not None:
            pct = Decimal(repr(module.GRAPH_TAKE_PROFIT_PCT))
            exact = row["entry"] * (1 + pct / 100 if long else 1 - pct / 100)
        elif kind == "trailing stop":
            exact = D(row["trail"])
        elif kind == "break-even stop" and row["be"] is not None:
            exact = D(row["be"])
        if exact is not None:
            case.assertLess(abs(level - exact), inc, (name, kind, level, exact))
        if kind in ("trailing stop", "break-even stop") and exact is not None:
            # the strategy's own rule for these levels (also when the level comes from the spent partial trail)
            rule = (exact / inc).to_integral_value(
                rounding=ROUND_CEILING if long else ROUND_FLOOR
            ) * inc
            case.assertEqual(level, rule, (name, kind, level, exact))
        # the price an exit is priced from (D64 round 2): a take profit its level; a stop-type exit the exact level
        # on the grid on the side the mark crossed (a long's floor, a short's ceiling), and in a gap no better
        # than the deciding mark. A partial trailing exit is priced from the trail too.
        if kind == "take profit":
            case.assertEqual(row["ref"], level, (name, row))
        elif exact is not None:
            near = (exact / inc).to_integral_value(
                rounding=ROUND_FLOOR if long else ROUND_CEILING
            ) * inc
            if abs(near - level) <= inc:
                want = near
                if row["gap"]:
                    want = min(near, mark) if long else max(near, mark)
                case.assertEqual(row["ref"], want, (name, kind, row))
    return len(log)


class TestEveryGoldenWithExits(unittest.TestCase):
    """
    All golden strategies with a stop loss, take profit, trailing or break-even exit run in realistic mode over
    the same fixture bars (1-minute LAST candles, the mark candles equal to them). Each exit decided on the mark
    has a level, a level the mark crossed, and for the plain exits the level the strategy itself works out.
    """

    def test_the_helper_gives_the_level_of_every_exit_decided_on_the_mark(self) -> None:
        kinds: dict[str, int] = {}
        total = 0
        for name in EXIT_GOLDENS:
            instrument = fixtures.make_instrument()
            bars = fixtures.make_bars(instrument, 2500)
            marks = mark_rows(
                [(float(b.open), float(b.high), float(b.low), float(b.close)) for b in bars]
            )
            log: list[dict] = []
            with mock.patch.object(
                realistic, "make_fill_model_class", lambda log=log: recording_model(log)
            ):
                result = runner.execute(
                    job_of(name, instrument, bars),
                    lambda *_: None,
                    instrument=instrument,
                    bars=bars,
                    mark_reader=reader_of(marks),
                )
            self.assertEqual(result["status"], "completed", name)
            info = result["meta"]["realistic"]
            self.assertEqual(info["exits_without_level"], 0, name)
            self.assertEqual(info["exits_on_mark"], len(log), name)
            total += check_exit_rows(self, name, log, kinds)
        self.assertGreaterEqual(len(EXIT_GOLDENS), 50)
        self.assertGreaterEqual(total, 150)
        for kind in ("stop loss", "take profit", "trailing stop", "break-even stop"):
            self.assertGreater(kinds.get(kind, 0), 0, f"no {kind} exercised: {kinds}")


class TestTheOtherFeatures(unittest.TestCase):
    """
    Features that read more than the traded coin's candles, with the mark candles in a Parquet catalog.
    """

    def run_in_catalog(
        self,
        name: str,
        bars: list,
        instrument: Any,
        extra_bars: list | None = None,
        **job_extra: Any,
    ) -> dict:
        from nautilus_trader.model import Bar, BarType
        from nautilus_trader.persistence import ParquetDataCatalog

        mark_type = BarType.from_str(f"{instrument.id}-1-MINUTE-MARK-EXTERNAL")
        step = 60 * 1_000_000_000
        last = int(bars[-1].ts_event)
        one_minute = str(bars[0].bar_type).split("-")[-3] == "MINUTE"
        first_open = (int(bars[0].ts_event) - 300 * 1_000_000_000) // step * step
        n = (last - first_open) // step
        mk = []
        for k in range(n):
            ts = first_open + (k + 1) * step
            if one_minute and 0 <= k - 5 < len(bars):
                # the mark candle of a 1-minute run is the LAST candle: its levels are reached on the mark too
                b = bars[k - 5]
                row = (b.open, b.high, b.low, b.close)
            else:
                base = instrument.make_price(60000.0 + 480.0 * math.sin(k / 37.0))
                row = (
                    base,
                    base + instrument.price_increment,
                    base - instrument.price_increment,
                    base,
                )
            mk.append(Bar(mark_type, *row, instrument.make_qty(0), ts, ts))
        with tempfile.TemporaryDirectory() as tmp:
            catalog = ParquetDataCatalog(tmp)
            catalog.write_instruments([instrument])
            catalog.write_bars(bars)
            catalog.write_bars(mk)
            for more in extra_bars or []:
                catalog.write_bars(more)
            job = job_of(name, instrument, bars, **job_extra)
            job["start"] = None
            return runner.execute(job, lambda *_: None, catalog_path=tmp)

    def test_the_catalog_reader_feeds_a_whole_job(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 900)
        result = self.run_in_catalog("lvl_long", bars, instrument)
        info = result["meta"]["realistic"]
        self.assertEqual(result["status"], "completed")
        self.assertEqual(info["mark_holes"], 0)
        self.assertGreater(info["exits_on_mark"], 0)
        self.assertEqual(info["exits_without_level"], 0)

    def test_partial_closes_flips_and_chunked_exits(self) -> None:
        for name in (
            "exec_partial",
            "exec_reverse",
            "capped_exits",
            "trail_partial",
            "trail_fix_partial",
        ):
            instrument = fixtures.make_instrument()
            bars = fixtures.make_bars(instrument, 2500)
            result = self.run_in_catalog(name, bars, instrument)
            self.assertEqual(result["status"], "completed", name)
            self.assertGreater(result["summary"]["trades"], 0, name)
            self.assertEqual(result["meta"]["realistic"]["exits_without_level"], 0, name)

    def test_chunked_exits_under_an_order_notional_cap_all_fill_from_the_level(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 2500)
        capped = self.run_in_catalog(
            "capped_exits", bars, instrument, options={"max_order_notional": 1000.0}
        )
        self.assertEqual(capped["status"], "completed")
        self.assertGreater(capped["summary"]["orders"], capped["summary"]["trades"] * 2)
        self.assertEqual(capped["meta"]["realistic"]["exits_without_level"], 0)

    def test_the_block_trace_and_the_memory_guard_work(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 1200)
        result = self.run_in_catalog(
            "ema_cross",
            bars,
            instrument,
            trace={"snapshot_bars": 5, "full": True, "cap_rows": 5000},
        )
        self.assertIn("_trace", result)
        self.assertIsNotNone(result["_trace"])
        with mock.patch.object(
            memory_guard,
            "report_budget",
            side_effect=memory_guard.MemoryExhausted("too many trades and orders: test"),
        ):
            with self.assertRaisesRegex(runner.JobError, "too many trades and orders"):
                self.run_in_catalog("ema_cross", bars, instrument)

    def test_second_candles_run_with_marks(self) -> None:
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 3000, interval="5-SECOND", source="INTERNAL")
        result = self.run_in_catalog("ema_cross_5s", bars, instrument)
        self.assertEqual(result["status"], "completed")
        self.assertGreater(result["summary"]["trades"], 0)
        self.assertEqual(result["meta"]["bar_type"].split("-")[-3], "SECOND")


def mark_bars_like(instrument: Any, bars: list, back: int = 600) -> list:
    """
    MARK candles (1-minute, close-time stamps) that copy the 1-minute LAST `bars`, and `back` minutes before them.
    """
    from nautilus_trader.model import Bar, BarType

    mark_type = BarType.from_str(f"{instrument.id}-1-MINUTE-MARK-EXTERNAL")
    out = []
    first = bars[0]
    for k in range(back, 0, -1):  # the minutes before the first bar: flat at its open
        ts = int(first.ts_event) - k * MIN
        out.append(
            Bar(mark_type, first.open, first.open, first.open, first.open, first.volume, ts, ts)
        )
    for b in bars:
        ts = int(b.ts_event)
        out.append(Bar(mark_type, b.open, b.high, b.low, b.close, b.volume, ts, ts))
    return out


class TestFeedsKronosAndTheWarmup(unittest.TestCase):
    """
    The three things a strategy can read besides its own candles, in realistic mode.
    """

    def test_other_coins_feeds_run_and_keep_their_status(self) -> None:
        from nautilus_trader.persistence import ParquetDataCatalog

        from . import test_d45b_feed_backtest as fb

        market = fb.Market(back=300)
        log: list[dict] = []
        with tempfile.TemporaryDirectory() as tmp:
            market.catalog(tmp)
            ParquetDataCatalog(tmp).write_bars(mark_bars_like(market.sol, market.main))
            fast = fb.run_job(tmp, fb.job_for("feeds_probe"))
            with mock.patch.object(
                realistic, "make_fill_model_class", lambda: recording_model(log)
            ):
                real = fb.run_job(tmp, {**fb.job_for("feeds_probe"), "mode": "realistic"})
        self.assertEqual(real["meta"]["realistic"]["exits_on_mark"], len(log))
        self.assertGreater(check_exit_rows(self, "feeds_probe", log, {}), 0)
        self.assertEqual(real["status"], "completed")
        self.assertEqual(real["meta"]["mode"], "realistic")
        self.assertEqual(
            [c["instrument_id"] for c in real["meta"]["feeds"]["coins"]],
            [c["instrument_id"] for c in fast["meta"]["feeds"]["coins"]],
        )
        self.assertEqual(
            real["meta"]["feeds"]["coins"][0]["bars"], fast["meta"]["feeds"]["coins"][0]["bars"]
        )
        self.assertEqual(real["summary"]["bars"], fast["summary"]["bars"])
        self.assertEqual(real["meta"]["realistic"]["exits_without_level"], 0)

    def test_the_three_coin_graph_gives_the_level_of_its_exits_too(self) -> None:
        from nautilus_trader.persistence import ParquetDataCatalog

        from .test_d45_market_bars import make_inst, series
        from .test_d45b_feed_backtest import START, job_for, run_job, write_catalog

        sol, btc, eth, xrp = (make_inst(s) for s in ("SOLUSDT", "BTCUSDT", "ETHUSDT", "XRPUSDT"))
        back, n = 200, 480
        main = series(sol, n, "1-MINUTE", 3, START)
        feeds = [
            (btc, series(btc, n + back, "1-MINUTE", 5, START - back * MIN)),
            (eth, series(eth, n + back, "1-MINUTE", 9, START - back * MIN)),
            (xrp, series(xrp, n + back, "1-MINUTE", 11, START - back * MIN)),
        ]
        log: list[dict] = []
        with tempfile.TemporaryDirectory() as tmp:
            write_catalog(
                tmp, instruments=[sol, btc, eth, xrp], bars=[main, *(bars for _, bars in feeds)]
            )
            ParquetDataCatalog(tmp).write_bars(mark_bars_like(sol, main))
            with mock.patch.object(
                realistic, "make_fill_model_class", lambda: recording_model(log)
            ):
                real = run_job(tmp, {**job_for("feeds_three"), "mode": "realistic"})
        self.assertEqual(real["status"], "completed")
        self.assertEqual(real["meta"]["realistic"]["exits_without_level"], 0)
        self.assertEqual(real["meta"]["realistic"]["exits_on_mark"], len(log))
        check_exit_rows(self, "feeds_three", log, {})
        self.assertEqual([c["feed"] for c in real["meta"]["feeds"]["coins"]], [1, 2, 3])

    def test_a_kronos_table_is_read_in_realistic_mode(self) -> None:
        from .kronos_stub import rows_of, table
        from .test_kronos_block import blocks_of

        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 2500)
        forecasts = table(rows_of(bars), blocks_of("kronos_basic"))
        marks = mark_rows(
            [(float(b.open), float(b.high), float(b.low), float(b.close)) for b in bars]
        )
        result = runner.execute(
            job_of("kronos_basic", instrument, bars, forecasts=forecasts),
            lambda *_: None,
            instrument=instrument,
            bars=bars,
            mark_reader=reader_of(marks),
        )
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["meta"]["kronos"]["used"], result["meta"]["kronos"])
        self.assertGreater(result["summary"]["trades"], 0)

    def test_a_multi_timeframe_strategy_is_warmed_from_the_native_klines(self) -> None:
        from nautilus_trader.persistence import ParquetDataCatalog

        from .test_native_warmup import TestCatalogLoader

        helper = TestCatalogLoader("test_the_catalog_run_equals_the_injected_run")
        helper.setUp()
        bars = fixtures.make_bars(helper.instrument, 2500)
        start = int(bars[900].ts_event) - MIN
        with tempfile.TemporaryDirectory() as tmp:
            helper.write_catalog(tmp, bars)
            ParquetDataCatalog(tmp).write_bars(mark_bars_like(helper.instrument, bars))
            job = {**helper.catalog_job("mtf_trend_filter", bars, start + MIN), "mode": "realistic"}
            result = runner.execute(job, lambda *_: None, catalog_path=tmp)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["meta"]["native_warmup"]["used"], result["meta"]["native_warmup"])
        self.assertEqual(result["summary"]["bars"], len(bars) - 900)
        self.assertGreater(result["summary"]["trades"], 0)
        self.assertEqual(result["meta"]["realistic"]["mark_holes"], 0)


class TestMarkPriceAndTheMemory(unittest.TestCase):
    def test_the_marks_are_added_before_the_candles(self) -> None:
        instrument = fixtures.make_instrument()
        bars = bars_of(instrument, FIVE, 5)
        order: list[str] = []
        from nautilus_trader.backtest import BacktestEngine

        real = BacktestEngine.add_data

        def spy(self: Any, data: Any, *args: Any, **kwargs: Any) -> Any:
            order.append(type(data[0]).__name__)
            return real(self, data, *args, **kwargs)

        with mock.patch.object(BacktestEngine, "add_data", spy):
            runner.execute(
                job_of("lvl_long", instrument, bars),
                lambda *_: None,
                instrument=instrument,
                bars=bars,
                mark_reader=reader_of(mark_rows(QUIET_MARKS)),
            )
        self.assertEqual(order, ["MarkPriceUpdate", "Bar"])

    def test_only_the_strategys_own_series_counts_as_bars(self) -> None:
        instrument = fixtures.make_instrument()
        bars = bars_of(instrument, FIVE, 5)
        result = runner.execute(
            job_of("lvl_long", instrument, bars),
            lambda *_: None,
            instrument=instrument,
            bars=bars,
            mark_reader=reader_of(mark_rows(QUIET_MARKS)),
        )
        self.assertEqual(result["summary"]["bars"], 5)
        self.assertEqual(result["meta"]["realistic"]["mark_candles"], 25)
        series = BarSeries.from_bars(bars)
        self.assertEqual(len(series), 5)


if __name__ == "__main__":
    unittest.main()
