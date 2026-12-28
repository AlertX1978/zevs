"""
Patch 2.5: the Volume Profile POC block - the runtime maths (hand-calculated profiles, an independent
oracle on thousands of random bars, sessions, bins and caps, trade ticks), the registry / validation,
the code generation, the backtest block for the live-only Precise mode.

The generated strategy is exercised through the real BacktestEngine in the backtester image
(`platform/worker/tests/test_volume_profile_backtest.py`).
"""

from __future__ import annotations

import ast
import json
import os
import random
import re
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from platform_api import sizing_check
from platform_api.compiler import compile_graph, registry, volume_profile
from platform_api.compiler import graph as graphlib
from platform_api.compiler.codegen import COMPILER_VERSION
from platform_worker.tests.vp_oracle import Oracle

from .helpers import logged_in_env

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
INST = "BTCUSDT-LINEAR.BYBIT"
MIN = 60 * 10**9
HOUR = 3600 * 10**9
DAY = 24 * HOUR
T_WED = int(datetime(2025, 10, 1, tzinfo=timezone.utc).timestamp()) * 10**9  # a Wednesday 00:00
T_MON = int(datetime(2025, 10, 6, tzinfo=timezone.utc).timestamp()) * 10**9  # a Monday 00:00


def ns_of(*args: int) -> int:
    return int(datetime(*args, tzinfo=timezone.utc).timestamp()) * 10**9


def runtime() -> dict[str, Any]:
    ns: dict[str, Any] = {}
    exec(volume_profile.HELPERS_SOURCE, ns)
    return ns


def make(
    mode: int = 0,
    *,
    b: int = 1,
    window: int = 3,
    session: str = "day",
    va: float = 70.0,
    tick: float = 1.0,
    digits: int = 0,
    interval_ns: int = MIN,
) -> Any:
    length, offset = volume_profile.SESSION_NS[session]
    p = runtime()["_VolumeProfile"](mode, b, window, length, offset, va, interval_ns)
    p.set_instrument(tick, digits)
    return p


def feed(p: Any, candles: list[tuple[float, float, float]], start: int = MIN) -> None:
    """
    Candles as (low, high, volume); consecutive bars of one minute, close = (low + high) / 2 rounded.
    """
    for i, (lo, hi, vol) in enumerate(candles):
        p.add_bar(start + i * MIN, hi, lo, float(round((lo + hi) / 2)), vol)


class TestHandCalculated(unittest.TestCase):
    """
    Small profiles worked out on paper. Volumes are whole numbers divisible by the number of tick
    levels of their candle, so every share is exact; `U` is the internal unit (1e-8 base units).
    """

    U = 10**8

    def rolling3(
        self,
        candles: list[tuple[float, float, float]],
        va: float = 70.0,
        close: float | None = None,
    ):
        p = make(0, b=1, window=3, va=va)
        feed(p, candles)
        return p, p.result(12.0 if close is None else close)

    # c1 10..12 vol 3 -> 1 per level; c2 11..14 vol 8 -> 2 per level; c3 12..12 vol 5 (zero range)
    # profile: 10:1 11:3 12:8 13:2 14:2 (total 16)
    CANDLES = [(10, 12, 3), (11, 14, 8), (12, 12, 5)]

    def test_profile_and_poc(self) -> None:
        p, got = self.rolling3(self.CANDLES)
        self.assertEqual(
            p.profile,
            {10: 1 * self.U, 11: 3 * self.U, 12: 8 * self.U, 13: 2 * self.U, 14: 2 * self.U},
        )
        self.assertEqual(p.total, 16 * self.U)
        self.assertEqual(got, (12.0, 13.0, 11.0))  # 70 %: 8 + 3 (bin 11) + 2 (bin 13) = 13 >= 11.2

    def test_value_area_at_other_percentages(self) -> None:
        # 50 % -> 8 >= 8 at once; 60 % -> 9.6: 8+3 (11) = 11; 90 % -> 14.4: +2 (13)=13, then 14 (2 > 1)
        # = 15; 100 % -> everything; 1 % -> the POC alone
        expect = {
            1.0: (12.0, 12.0, 12.0),
            50.0: (12.0, 12.0, 12.0),
            60.0: (12.0, 12.0, 11.0),
            90.0: (12.0, 14.0, 11.0),
            100.0: (12.0, 14.0, 10.0),
        }
        for va, want in expect.items():
            with self.subTest(va=va):
                self.assertEqual(self.rolling3(self.CANDLES, va=va)[1], want)

    def test_a_percentage_with_decimals_is_compared_exactly(self) -> None:
        # 68.75 % of 16 is exactly 11: the area (8 + 3 = 11) is enough; 68.76 % needs more
        self.assertEqual(self.rolling3(self.CANDLES, va=68.75)[1], (12.0, 12.0, 11.0))
        self.assertEqual(self.rolling3(self.CANDLES, va=68.76)[1], (12.0, 13.0, 11.0))

    def test_the_window_forgets_old_candles_exactly(self) -> None:
        p, _ = self.rolling3(self.CANDLES)
        # a 4th candle replaces c1 (10..12 vol 3): 10 disappears, 11 and 12 lose 1 each
        p.add_bar(5 * MIN, 12.0, 12.0, 12.0, 4.0)
        self.assertEqual(
            p.profile, {11: 2 * self.U, 12: 11 * self.U, 13: 2 * self.U, 14: 2 * self.U}
        )
        self.assertEqual(p.total, 17 * self.U)
        self.assertNotIn(10, p.profile)  # an emptied bin is deleted, not kept at zero

    def test_no_value_until_the_window_is_full(self) -> None:
        p = make(0, b=1, window=3)
        feed(p, self.CANDLES[:2])
        self.assertIsNone(p.result(12.0))
        feed(p, self.CANDLES[2:], start=3 * MIN)
        self.assertIsNotNone(p.result(12.0))

    def test_poc_tie_goes_to_the_bin_nearest_the_price_then_the_lower(self) -> None:
        tie = [(10, 10, 4), (11, 11, 2), (12, 12, 4)]  # bins 10 and 12 tie at 4
        self.assertEqual(self.rolling3(tie, va=1.0, close=12.0)[1][0], 12.0)
        self.assertEqual(self.rolling3(tie, va=1.0, close=10.0)[1][0], 10.0)
        self.assertEqual(self.rolling3(tie, va=1.0, close=11.0)[1][0], 10.0)  # equidistant: lower
        self.assertEqual(self.rolling3(tie, va=1.0, close=50.0)[1][0], 12.0)
        self.assertEqual(self.rolling3(tie, va=1.0, close=-50.0)[1][0], 10.0)

    def test_value_area_tie_goes_to_the_side_nearest_the_price_then_the_lower(self) -> None:
        # POC 12 (10); 11 and 13 both 3 (total 16; 70 % = 11.2 needs one of them: 13 >= 11.2)
        tie = [(11, 11, 3), (12, 12, 10), (13, 13, 3)]
        self.assertEqual(self.rolling3(tie, close=13.0)[1], (12.0, 13.0, 12.0))  # up first
        self.assertEqual(self.rolling3(tie, close=11.0)[1], (12.0, 12.0, 11.0))  # down first
        self.assertEqual(self.rolling3(tie, close=12.0)[1], (12.0, 12.0, 11.0))  # equal: lower

    def test_value_area_skips_empty_bins_and_takes_the_only_side_left(self) -> None:
        # populated bins 10 (2), 20 (10), 30 (1): the area jumps over the empty bins in between
        gap = [(10, 10, 2), (20, 20, 10), (30, 30, 1)]
        self.assertEqual(self.rolling3(gap, va=70.0, close=20.0)[1], (20.0, 20.0, 20.0))  # 10 of 13
        self.assertEqual(self.rolling3(gap, va=90.0, close=20.0)[1], (20.0, 20.0, 10.0))  # + bin 10
        self.assertEqual(self.rolling3(gap, va=100.0, close=20.0)[1], (20.0, 30.0, 10.0))
        top = [(10, 10, 1), (11, 11, 1), (12, 12, 5)]  # POC at the top: only the lower side exists
        self.assertEqual(self.rolling3(top, va=100.0, close=12.0)[1], (12.0, 12.0, 10.0))

    def test_bins_of_several_ticks(self) -> None:
        # bin 5 ticks: bin 1 = ticks 5..9, bin 2 = ticks 10..14. Candle 7..13 vol 7 = 1 per level:
        # bin 1 gets 7,8,9 = 3; bin 2 gets 10..13 = 4. POC = centre of bin 2 = (2*2*5+4)/2 = 12.
        for va, want in (
            (100.0, (12.0, 14.0, 5.0)),
            (70.0, (12.0, 14.0, 5.0)),
            (50.0, (12.0, 14.0, 10.0)),
        ):
            with self.subTest(va=va):
                p = make(0, b=5, window=2, va=va)
                p.add_bar(MIN, 13.0, 7.0, 10.0, 7.0)
                p.add_bar(2 * MIN, 13.0, 7.0, 10.0, 0.0)  # a zero-volume candle fills the window
                self.assertEqual(p.profile, {1: 3 * self.U, 2: 4 * self.U})
                self.assertEqual(p.result(10.0), want)

    def test_a_negative_price_floors_to_the_lower_bin(self) -> None:
        p = make(0, b=5, window=2, tick=1.0)
        p.add_bar(MIN, -1.0, -3.0, -2.0, 3.0)  # ticks -3..-1 are all in bin -1 (-5..-1)
        p.add_bar(2 * MIN, 0.0, 0.0, 0.0, 1.0)  # tick 0 starts bin 0
        self.assertEqual(sorted(p.profile), [-1, 0])

    def test_uneven_shares_add_up_exactly(self) -> None:
        # 1 unit of 1e-8 over 3 levels: the running floor gives 0, 0, 1 (the top bin gets the rest)
        p = make(0, b=1, window=2)
        p.add_bar(MIN, 12.0, 10.0, 11.0, 3e-8)
        p.add_bar(2 * MIN, 12.0, 10.0, 11.0, 4.0)
        self.assertEqual(p.total, 3 + 4 * self.U)
        self.assertEqual(sum(p.profile.values()), p.total)
        spread = runtime()["_vp_spread"](10, 12, 4 * self.U + 1, 1)
        self.assertEqual([s for _b, s in spread], [133333333, 133333334, 133333334])
        self.assertEqual(sum(s for _b, s in spread), 4 * self.U + 1)

    def test_zero_volume_and_zero_range_candles(self) -> None:
        p = make(0, b=1, window=2)
        feed(p, [(10, 12, 0), (11, 11, 0)])
        self.assertEqual(p.profile, {})
        self.assertIsNone(p.result(11.0))  # no volume: no value
        p.add_bar(3 * MIN, 11.0, 11.0, 11.0, 2.0)  # zero range: everything in one bin
        self.assertEqual(p.profile, {11: 2 * self.U})
        self.assertEqual(p.result(11.0), (11.0, 11.0, 11.0))
        for bad in (float("nan"), float("inf"), -1.0, 0.0):
            q = make(0, b=1, window=2)
            q.add_bar(MIN, 11.0, 11.0, 11.0, bad)
            q.add_bar(2 * MIN, 11.0, 11.0, 11.0, 1.0)
            self.assertEqual(q.total, self.U, bad)

    def test_prices_are_snapped_to_the_tick_and_outputs_rounded(self) -> None:
        p = make(0, b=3, window=2, tick=0.1, digits=2)
        p.add_bar(MIN, 100.30000000000001, 100.2, 100.2, 3.0)  # float noise: ticks 1002..1003
        p.add_bar(2 * MIN, 100.3, 100.2, 100.3, 3.0)
        self.assertEqual(p.profile, {334: 6 * self.U})  # 1002, 1003 // 3 = 334
        self.assertEqual(p.result(100.3), (100.3, 100.4, 100.2))  # centre (2*334*3+2)/2 x 0.1

    def test_a_high_priced_instrument(self) -> None:
        # tick 0.5, bin 20 ticks = 10.0 price units. Candle 99,950.0..99,969.5 = ticks 199900..199939
        # (40 levels) -> bin 9995 (199900..199919) and bin 9996 get 20 each. Tie: the close decides.
        def run(close: float):
            p = make(0, b=20, window=2, tick=0.5, digits=1)
            p.add_bar(MIN, 99969.5, 99950.0, close, 40.0)
            p.add_bar(2 * MIN, 99969.5, 99950.0, close, 0.0)
            self.assertEqual(p.profile, {9995: 20 * self.U, 9996: 20 * self.U})
            return p.result(close)

        # bin 9996 centre (2*9996*20+19)*0.5/2 = 99964.75 ; bin 9995 centre 99954.75
        self.assertEqual(run(99969.5)[0], 99964.75)
        self.assertEqual(run(99950.0)[0], 99954.75)
        # VAH = top tick of bin 9996 = 199939 x 0.5 = 99969.5 ; VAL = bottom of 9995 = 99950.0
        self.assertEqual(self.high_price_area(), (99964.75, 99969.5, 99950.0))

    def high_price_area(self):
        p = make(0, b=20, window=2, tick=0.5, digits=1, va=100.0)
        p.add_bar(MIN, 99969.5, 99950.0, 99969.5, 40.0)
        p.add_bar(2 * MIN, 99969.5, 99950.0, 99969.5, 0.0)
        return p.result(99969.5)


class TestSessionsByHand(unittest.TestCase):
    U = 10**8

    def hourly(self, **kw: Any) -> Any:
        return make(1, b=1, interval_ns=HOUR, **kw)

    def bar(
        self,
        p: Any,
        open_ns: int,
        lo: float,
        hi: float,
        vol: float = 1.0,
        close: float | None = None,
    ) -> None:
        p.add_bar(open_ns + HOUR, hi, lo, lo if close is None else close, vol)

    def test_day_sessions_by_the_open_time_of_the_bar(self) -> None:
        p = self.hourly()
        for h in range(24):  # a full day of one-tick candles, the first opens exactly at 00:00
            self.bar(p, T_WED + h * HOUR, 100, 100, 1.0)
        self.assertEqual(p.total, 24 * self.U)
        self.assertIsNone(p.prev)
        # the bar that CLOSES at 00:00 belonged to the day before; the next one opens the new day
        self.bar(p, T_WED + 24 * HOUR, 105, 105, 3.0)
        self.assertEqual(p.profile, {105: 3 * self.U})
        self.assertEqual(p.prev, (100.0, 100.0, 100.0))  # the complete first day, frozen
        self.assertEqual(p.result(105.0), (105.0, 105.0, 105.0))

    def test_a_first_partial_session_is_never_the_previous(self) -> None:
        p = self.hourly()
        self.bar(p, T_WED + 5 * HOUR, 100, 100)  # starts mid-day: partial
        self.bar(p, T_WED + 24 * HOUR, 101, 101)  # next day
        self.assertIsNone(p.prev)
        self.assertEqual(
            p.result(101.0), (101.0, 101.0, 101.0)
        )  # the current one is available at once
        self.bar(
            p, T_WED + 48 * HOUR, 102, 102
        )  # the day after: the (complete) 2nd day is previous
        self.assertEqual(p.prev, (101.0, 101.0, 101.0))

    def test_current_outputs_from_the_first_bar_previous_after_a_complete_session(self) -> None:
        p = self.hourly()
        self.bar(p, T_WED, 100, 100)  # opens at 00:00 exactly: the session is complete
        self.assertEqual(p.result(100.0), (100.0, 100.0, 100.0))
        self.bar(p, T_WED + DAY, 110, 110)
        self.assertEqual(p.prev, (100.0, 100.0, 100.0))

    def test_the_previous_session_uses_the_last_close_for_its_tie_break(self) -> None:
        for last_close, poc in ((10.0, 10.0), (12.0, 12.0)):
            with self.subTest(last_close=last_close):
                p = self.hourly()
                self.bar(p, T_WED, 10, 10, 2.0)  # 10 and 12 tie at 2.0 each
                self.bar(p, T_WED + HOUR, 12, 12, 2.0, close=last_close)
                self.bar(p, T_WED + DAY, 20, 20)
                self.assertEqual(p.prev[0], poc)  # type: ignore[index]

    def test_a_week_starts_on_monday_00_00_utc(self) -> None:
        p = self.hourly(session="week")
        sunday = T_MON - HOUR  # 23:00 Sunday: the last hour of the week that began Mon 29 Sep
        self.bar(p, T_MON - 7 * DAY, 100, 100)  # Monday 00:00 of the first week: complete
        self.bar(p, sunday, 101, 101)
        self.assertEqual(sorted(p.profile), [100, 101])
        self.bar(p, T_MON, 102, 102)  # Monday 00:00: a new week (it also starts a new day)
        self.assertEqual(sorted(p.profile), [102])
        self.assertEqual(
            p.prev, (101.0, 101.0, 100.0)
        )  # tie: nearest the last close (101); 70 % needs both

    def test_a_week_boundary_that_crosses_a_day_boundary_inside_the_week(self) -> None:
        # Mon..Sun candles: day rollovers inside a week do NOT reset a weekly profile
        p = self.hourly(session="week")
        for d in range(7):
            self.bar(p, T_MON + d * DAY, 100 + d, 100 + d)
        self.assertEqual(sorted(p.profile), [100, 101, 102, 103, 104, 105, 106])
        self.assertIsNone(p.prev)
        self.bar(p, T_MON + 7 * DAY, 200, 200)
        self.assertEqual(sorted(p.profile), [200])
        self.assertIsNotNone(p.prev)

    def test_missing_bars_and_missing_sessions(self) -> None:
        p = self.hourly()
        self.bar(p, T_WED, 100, 100)  # day 1 (complete, one candle)
        self.bar(p, T_WED + 4 * DAY + 7 * HOUR, 130, 130)  # day 5: days 2-4 have no data at all
        self.assertEqual(p.prev, (100.0, 100.0, 100.0))  # the last session that had candles
        self.bar(p, T_WED + 5 * DAY + 3 * HOUR, 140, 140)  # day 6 starts with a missing first bar
        self.assertEqual(
            p.prev, (130.0, 130.0, 130.0)
        )  # a session after the first one counts as complete

    def test_a_session_without_volume_has_no_previous_value(self) -> None:
        p = self.hourly()
        self.bar(p, T_WED, 100, 100, 0.0)
        self.bar(p, T_WED + DAY, 101, 101, 1.0)
        self.assertIsNone(p.prev)
        self.assertEqual(p.result(101.0), (101.0, 101.0, 101.0))

    def test_gaps_inside_a_session_keep_the_profile(self) -> None:
        p = self.hourly()
        self.bar(p, T_WED, 100, 100)
        self.bar(p, T_WED + 9 * HOUR, 100, 100)
        self.assertEqual(p.profile, {100: 2 * self.U})


class TestPreciseByHand(unittest.TestCase):
    U = 10**8

    def test_exact_volume_at_each_price(self) -> None:
        p = make(2, b=1, tick=0.5, digits=1, va=70.0)
        for i, (price, size) in enumerate(
            [(100.0, 1.5), (100.5, 2.25), (100.0, 0.5), (101.0, 0.25)]
        ):
            p.add_trade(T_WED + i * 1000, price, size)
        # ticks 200, 201, 202: 2.0 / 2.25 / 0.25 base units
        self.assertEqual(p.profile, {200: 2 * self.U, 201: 225_000_000, 202: 25_000_000})
        self.assertEqual(p.total, 450_000_000)
        # POC = 100.5 (2.25); 70 % of 4.5 = 3.15: 2.25 + 2.0 (the bin below is larger than 0.25)
        self.assertEqual(p.result(100.5), (100.5, 100.5, 100.0))

    def test_a_trade_moves_to_the_next_session_and_the_first_is_partial(self) -> None:
        p = make(2, b=1, tick=1.0, digits=0)
        p.add_trade(T_WED + 1000, 100.0, 1.0)
        p.add_trade(T_WED + DAY + 1000, 105.0, 2.0)
        self.assertEqual(p.profile, {105: 2 * self.U})
        self.assertIsNone(p.prev)  # the first session began before the first trade we saw
        p.add_trade(T_WED + 2 * DAY + 1000, 110.0, 1.0)
        self.assertEqual(p.prev, (105.0, 105.0, 105.0))

    def test_zero_size_trades_add_nothing_and_no_value_without_volume(self) -> None:
        p = make(2, b=1, tick=1.0, digits=0)
        p.add_trade(T_WED, 100.0, 0.0)
        self.assertIsNone(p.result(100.0))
        p.add_trade(T_WED + 1, 100.0, 1.0)
        self.assertEqual(p.result(100.0), (100.0, 100.0, 100.0))


class TestCaps(unittest.TestCase):
    def test_a_candle_spanning_more_than_the_cap_is_flagged_never_truncated(self) -> None:
        p = make(0, b=1, window=2, tick=1.0)
        p.add_bar(MIN, 100.0, 90.0, 95.0, 10.0)
        self.assertFalse(p.overflow)
        p.add_bar(2 * MIN, 6100.0, 0.0, 95.0, 5.0)  # 6,101 bins
        self.assertTrue(p.overflow)
        self.assertIsNone(p.result(95.0))
        total_before = p.total
        p.add_bar(3 * MIN, 100.0, 90.0, 95.0, 10.0)  # the first normal candle leaves the window
        self.assertTrue(p.overflow)  # the monster is still inside
        self.assertEqual(p.total, total_before + 10 * 10**8 - 10 * 10**8)  # monster never added
        p.add_bar(4 * MIN, 100.0, 90.0, 95.0, 10.0)  # the monster leaves
        self.assertFalse(p.overflow)
        self.assertIsNotNone(p.result(95.0))
        self.assertEqual(sum(p.profile.values()), p.total)

    def test_too_many_bins_in_total_gives_no_value_until_it_fits(self) -> None:
        p = make(0, b=1, window=10, tick=1.0)
        for i in range(6):  # six disjoint 1,000-bin candles = 6,000 bins
            p.add_bar((i + 1) * MIN, i * 1000 + 999.0, i * 1000.0, 5.0, 1.0)
        self.assertEqual(len(p.profile), 6000)
        self.assertTrue(p.overflow)
        self.assertIsNone(p.result(5.0))
        for i in range(6, 14):  # the window slides over the old candles
            p.add_bar((i + 1) * MIN, 999.0, 0.0, 5.0, 1.0)
        self.assertFalse(p.overflow)
        self.assertEqual(len(p.profile), 3000)  # old candles 4 and 5 + the new 0..999
        self.assertIsNotNone(p.result(5.0))

    def test_a_session_profile_over_the_cap_stops_growing_until_the_next_session(self) -> None:
        p = make(1, b=1, tick=1.0, interval_ns=HOUR)
        for i in range(6):  # six disjoint 1,000-bin candles in one session
            p.add_bar(T_WED + (i + 1) * HOUR, i * 1000 + 999.0, i * 1000.0, 5.0, 1.0)
        self.assertTrue(p.overflow)
        size = len(p.profile)
        p.add_bar(T_WED + 8 * HOUR, 20000.0, 19000.0, 5.0, 1.0)  # not added any more
        self.assertEqual(len(p.profile), size)
        self.assertIsNone(p.result(5.0))
        p.add_bar(T_WED + DAY + HOUR, 10.0, 0.0, 5.0, 1.0)  # a new session starts clean
        self.assertFalse(p.overflow)
        self.assertIsNotNone(p.result(5.0))

    def test_precise_profiles_stop_growing_at_the_cap(self) -> None:
        p = make(2, b=1, tick=1.0)
        for i in range(5000):
            p.add_trade(T_WED + i, float(i), 1.0)
        self.assertFalse(p.overflow)
        p.add_trade(T_WED + 6000, 9999.0, 1.0)  # a 5,001st price: not stored, flagged
        self.assertTrue(p.overflow)
        self.assertEqual(len(p.profile), 5000)
        self.assertIsNone(p.result(1.0))
        p.add_trade(T_WED + 6001, 1.0, 1.0)  # existing prices keep accumulating but the flag stays
        self.assertTrue(p.overflow)
        p.add_trade(T_WED + DAY, 1.0, 1.0)  # a new session starts clean
        self.assertFalse(p.overflow)
        self.assertEqual(p.result(1.0), (1.0, 1.0, 1.0))

    def test_the_cap_values_are_the_documented_ones(self) -> None:
        self.assertEqual(
            (
                volume_profile.MAX_BINS,
                volume_profile.MAX_ROLLING_BARS,
                volume_profile.MAX_BIN_TICKS,
            ),
            (5000, 2000, 100000),
        )
        self.assertEqual(runtime()["VP_MAX_BINS"], 5000)


def random_bars(
    rng: random.Random, n: int, *, gaps: bool, interval_ns: int, start: int, tick: float = 0.1
):
    """
    Random candles on a tick grid with ties likely: few distinct volumes, zero-range and zero-volume
    candles, optional missing bars and missing days. Yields (close_ns, high, low, close, volume).
    """
    k = 600_000  # ticks
    t = start
    out = []
    while len(out) < n:
        t += interval_ns
        if gaps and rng.random() < 0.03:
            t += rng.randint(1, 5) * interval_ns
        if gaps and rng.random() < 0.002:
            t += rng.randint(1, 3) * DAY
        k += rng.randint(-8, 8)
        width = 0 if rng.random() < 0.12 else rng.randint(1, 14)
        lo_k = k - rng.randint(0, width)
        hi_k = lo_k + width
        close_k = rng.randint(lo_k, hi_k)
        volume = 0.0 if rng.random() < 0.06 else float(rng.choice((1, 2, 3, 4, 6, 12)))
        if rng.random() < 0.3:
            volume = round(rng.uniform(0.001, 9.999), 3)
        out.append(
            (t, round(hi_k * tick, 1), round(lo_k * tick, 1), round(close_k * tick, 1), volume)
        )
    return out


class TestAgainstTheOracle(unittest.TestCase):
    """
    The runtime and the independent oracle must agree EXACTLY on every bar of thousands of random
    bars (POC, VAH, VAL and the previous session's).
    """

    BARS = 2400

    def run_pair(
        self, mode: str, *, seed: int, interval_ns: int, **kw: Any
    ) -> tuple[int, int, int]:
        rng = random.Random(seed)
        start = T_MON - 3 * DAY + 5 * interval_ns  # starts mid-day: a partial first session
        if kw.pop("aligned", False):
            start = T_MON - 3 * DAY
        bars = random_bars(
            rng, self.BARS, gaps=mode != "rolling", interval_ns=interval_ns, start=start
        )
        window = kw.get("window", 50)
        code = {"rolling": 0, "session": 1}[mode]
        p = make(
            code,
            b=kw["b"],
            window=window,
            session=kw.get("session", "day"),
            va=kw["va"],
            tick=0.1,
            digits=2,
            interval_ns=interval_ns,
        )
        o = Oracle(
            mode=mode,
            bin_ticks=kw["b"],
            window=window,
            session=kw.get("session", "day"),
            va_pct=kw["va"],
            interval_s=interval_ns // 10**9,
        )
        values = previous = 0
        for close_ns, high, low, close, volume in bars:
            p.add_bar(close_ns, high, low, close, volume)
            o.feed_bar(close_ns, high, low, close, volume)
            got, want = p.result(close), o.result(close)
            self.assertEqual(got, want, (mode, close_ns, kw))
            self.assertEqual(p.prev, o.previous(), (mode, close_ns, kw))
            values += got is not None
            previous += p.prev is not None
        return values, previous, len(bars)

    def test_rolling(self) -> None:
        for seed, kw in enumerate(
            (
                {"b": 1, "window": 5, "va": 70.0},
                {"b": 3, "window": 40, "va": 68.27},
                {"b": 7, "window": 200, "va": 100.0},
                {"b": 25, "window": 60, "va": 50.0},
                {"b": 1, "window": 2, "va": 1.0},
            )
        ):
            with self.subTest(**kw):
                values, _prev, n = self.run_pair("rolling", seed=seed, interval_ns=MIN, **kw)
                self.assertGreater(values, n * 0.5)

    def test_sessions_day_and_week(self) -> None:
        for seed, (interval, kw) in enumerate(
            (
                (HOUR, {"b": 1, "va": 70.0, "session": "day"}),
                (HOUR, {"b": 4, "va": 85.5, "session": "day", "aligned": True}),
                (15 * MIN, {"b": 2, "va": 70.0, "session": "week"}),
                (HOUR, {"b": 10, "va": 70.0, "session": "week", "aligned": True}),
                (4 * HOUR, {"b": 1, "va": 100.0, "session": "week"}),
            )
        ):
            with self.subTest(interval=interval // MIN, **kw):
                values, previous, n = self.run_pair(
                    "session", seed=100 + seed, interval_ns=interval, **kw
                )
                self.assertGreater(values, n * 0.9)
                self.assertGreater(previous, 0)

    def test_precise_trades(self) -> None:
        rng = random.Random(7)
        for b, va, session in ((1, 70.0, "day"), (5, 68.27, "week")):
            p = make(2, b=b, session=session, va=va, tick=0.1, digits=2)
            o = Oracle(mode="precise", bin_ticks=b, session=session, va_pct=va)
            t, k, seen_prev = T_MON - 2 * DAY, 600_000, 0
            for _ in range(2600):
                t += rng.randint(1, 4000) * 10**6
                if rng.random() < 0.02:  # a pause of up to 20 hours: sessions end
                    t += rng.randint(1, 20) * 3600 * 10**9
                k = max(1, k + rng.randint(-3, 3))
                price, size = round(k * 0.1, 1), rng.choice((0.0, 0.001, 0.5, 1.0, 2.0, 3.0))
                p.add_trade(t, price, size)
                o.feed_trade(t, price, size)
                self.assertEqual(p.result(price), o.result(price), (b, t))
                self.assertEqual(p.prev, o.previous(), (b, t))
                seen_prev += p.prev is not None
            self.assertGreater(seen_prev, 0)


class TestTheOracleCanSeeMistakes(unittest.TestCase):
    """
    A guard against a toothless comparison: runtimes with one deliberate defect must disagree with
    the oracle somewhere in a random run (so the exact-equality tests above can fail).
    """

    DEFECTS = {
        "poc tie goes to the farther bin": ("d < gap", "d > gap"),
        "poc tie ignores the price": ("(v == top and d < gap)", "False"),
        "value area tie goes up": ("(up == dn and d_up < d_dn)", "up == dn"),
        "value area compares with >": ("while acc * 10000 < total", "while acc * 10000 <= total"),
        "shares rounded up": ("upto = vq * through // n", "upto = -(-vq * through // n)"),
        "window one candle too long": (
            "self.window = max(2, int(window))",
            "self.window = max(2, int(window)) + 1",
        ),
        "week starts on Sunday": ("(7 * DAY_NS, 3 * DAY_NS)", "(7 * DAY_NS, 2 * DAY_NS)"),
    }

    def test_each_defect_is_caught(self) -> None:
        for name, (old, new) in self.DEFECTS.items():
            with self.subTest(defect=name):
                source = volume_profile.HELPERS_SOURCE
                session_ns = volume_profile.SESSION_NS
                if old.startswith("(7 *"):
                    session_ns = {"day": session_ns["day"], "week": (7 * DAY, 2 * DAY)}
                else:
                    self.assertIn(old, source)
                    source = source.replace(old, new)
                ns: dict[str, Any] = {}
                exec(source, ns)
                mismatches = 0
                for mode, kw in ((0, {"b": 1, "window": 30}), (1, {"b": 2, "session": "week"})):
                    session = kw.get("session", "day")
                    length, offset = session_ns[session]
                    p = ns["_VolumeProfile"](
                        mode,
                        kw["b"],
                        kw.get("window", 3),
                        length,
                        offset,
                        50.0,
                        HOUR if mode else MIN,
                    )
                    p.set_instrument(0.1, 2)
                    o = Oracle(
                        mode="session" if mode else "rolling",
                        bin_ticks=kw["b"],
                        window=kw.get("window", 3),
                        session=session,
                        interval_s=3600 if mode else 60,
                        va_pct=50.0,
                    )
                    rng = random.Random(5)
                    for close_ns, high, low, close, volume in random_bars(
                        rng,
                        900,
                        gaps=False,
                        interval_ns=HOUR if mode else MIN,
                        start=T_MON - 3 * DAY,
                    ):
                        p.add_bar(close_ns, high, low, close, volume)
                        o.feed_bar(close_ns, high, low, close, volume)
                        mismatches += (p.result(close), p.prev) != (o.result(close), o.previous())
                self.assertGreater(mismatches, 0, name)


def vp_graph(**params: Any) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "name": "vp",
        "nodes": [
            {
                "id": "src",
                "type": "bars",
                "params": {"instrument_id": INST, "interval": "1-HOUR"},
            },
            {"id": "vp", "type": "volume_profile_poc", "params": params},
            {"id": "px", "type": "price", "params": {"field": "close"}},
            {"id": "gt", "type": "greater_than"},
            {
                "id": "size",
                "type": "position_size",
                "params": {"mode": "fixed_qty", "qty": 0.001},
            },
            {"id": "buy", "type": "market_buy"},
        ],
        "edges": [
            {"source": "src", "source_port": "bar", "target": "vp", "target_port": "bar"},
            {"source": "src", "source_port": "bar", "target": "px", "target_port": "bar"},
            {"source": "px", "source_port": "value", "target": "gt", "target_port": "a"},
            {"source": "vp", "source_port": "poc", "target": "gt", "target_port": "b"},
            {"source": "gt", "source_port": "out", "target": "buy", "target_port": "when"},
            {"source": "size", "source_port": "size", "target": "buy", "target_port": "size"},
        ],
    }


class TestRegistryAndValidation(unittest.TestCase):
    def graph(self, **params: Any) -> dict[str, Any]:
        return vp_graph(**params)

    def codes(self, raw: Any, severity: str = "error") -> list[str]:
        return [i.code for i in graphlib.analyze(raw).issues if i.severity == severity]

    def test_the_block_in_the_catalog(self) -> None:
        spec = registry.NODE_SPECS["volume_profile_poc"]
        self.assertEqual((spec.category, spec.singleton), ("indicator", False))
        self.assertEqual([(p.name, p.type) for p in spec.inputs], [("bar", "bar")])
        self.assertEqual(
            [(o.name, o.type) for o in spec.outputs],
            [
                (n, "series")
                for n in ("poc", "vah", "val", "dist", "prev_poc", "prev_vah", "prev_val")
            ],
        )
        ranges = {o.name: (o.range or {}).get("kind") for o in spec.outputs}
        self.assertEqual(
            ranges,
            {
                "poc": "price",
                "vah": "price",
                "val": "price",
                "dist": None,
                "prev_poc": "price",
                "prev_vah": "price",
                "prev_val": "price",
            },
        )
        by = {p.name: p for p in spec.params}
        self.assertEqual(by["mode"].choices, ("rolling", "session", "precise"))
        self.assertEqual(by["session"].choices, ("day", "week"))
        self.assertEqual((by["rolling_bars"].min, by["rolling_bars"].max), (2, 2000))
        self.assertEqual((by["bin_ticks"].min, by["bin_ticks"].max), (1, 100000))
        self.assertEqual(
            (by["value_area_pct"].default, by["value_area_pct"].min, by["value_area_pct"].max),
            (70.0, 1.0, 100.0),
        )
        for name in ("rolling_bars", "bin_ticks", "value_area_pct"):
            self.assertEqual(by[name].ref, "static")
        self.assertEqual(by["rolling_bars"].show_if, (("mode", ("rolling",)),))
        self.assertEqual(by["session"].show_if, (("mode", ("session", "precise")),))
        json.dumps(registry.catalog_json())

    def test_defaults_compile_and_inactive_parameters_do_not_change_the_hash(self) -> None:
        a = compile_graph(self.graph())
        self.assertTrue(a.ok, [i.to_json() for i in a.issues])
        b = compile_graph(self.graph(mode="rolling", session="week"))  # session is inactive
        c = compile_graph(self.graph(mode="rolling", rolling_bars=100))
        self.assertEqual(a.graph_sha256, b.graph_sha256)
        self.assertEqual(a.code_sha256, c.code_sha256)
        d = compile_graph(self.graph(mode="session", session="week"))
        e = compile_graph(self.graph(mode="session", session="day", rolling_bars=7))
        self.assertNotEqual(d.graph_sha256, e.graph_sha256)

    def test_bad_parameters(self) -> None:
        for params in (
            {"mode": "tick"},
            {"mode": "session", "session": "month"},
            {"rolling_bars": 1},
            {"rolling_bars": 2001},
            {"bin_ticks": 0},
            {"bin_ticks": 100001},
            {"value_area_pct": 0.5},
            {"value_area_pct": 100.5},
            {"value_area_pct": "x"},
            {"bin_ticks": 2.5},
        ):
            with self.subTest(**params):
                got = graphlib.analyze(self.graph(**params))
                self.assertTrue(got.errors, params)
                self.assertTrue(all(e.node_id == "vp" for e in got.errors), got.errors)
        ok = graphlib.analyze(self.graph(rolling_bars=2000, bin_ticks=100000, value_area_pct=100))
        self.assertTrue(ok.ok, ok.issues)

    def test_variables_for_the_numbers(self) -> None:
        g = self.graph(rolling_bars="$n", bin_ticks="$bt", value_area_pct="$va")
        g["nodes"] += [
            {
                "id": "v1",
                "type": "variable",
                "params": {
                    "name": "n",
                    "kind": "input",
                    "value": 50,
                    "min": 10,
                    "max": 300,
                    "integer": True,
                },
            },
            {
                "id": "v2",
                "type": "variable",
                "params": {"name": "bt", "kind": "constant", "value": 20},
            },
            {
                "id": "v3",
                "type": "variable",
                "params": {"name": "va", "kind": "input", "value": 70, "min": 50, "max": 95},
            },
        ]
        got = compile_graph(g)
        self.assertTrue(got.ok, [i.to_json() for i in got.issues])
        self.assertIn("int(self._v", got.code or "")
        self.assertEqual(got.info["warmup_bars"], 300)  # an input counts at its largest value
        # an input's range is narrowed to the parameter's; a calculated variable is not allowed
        bad = self.graph(rolling_bars="$n")
        bad["nodes"].append(
            {
                "id": "v1",
                "type": "variable",
                "params": {
                    "name": "n",
                    "kind": "input",
                    "value": 50,
                    "min": 1,
                    "max": 5000,
                    "integer": True,
                },
            }
        )
        narrowed = compile_graph(bad)  # the range is narrowed to the parameter's, not an error
        self.assertTrue(narrowed.ok)
        self.assertEqual(
            (narrowed.info["inputs"][0]["min"], narrowed.info["inputs"][0]["max"]), (2.0, 2000.0)
        )
        bad["nodes"][-1]["params"]["value"] = 3000  # a default outside the parameter's range is
        self.assertTrue(graphlib.analyze(bad).errors)
        calc = self.graph(bin_ticks="$cv")
        calc["nodes"].append(
            {
                "id": "v1",
                "type": "variable",
                "params": {"name": "cv", "kind": "calculated", "expr": "close"},
            }
        )
        self.assertIn("var_not_static", self.codes(calc))
        self.assertIn("unknown_variable", self.codes(self.graph(bin_ticks="$nope")))

    def test_previous_session_outputs_do_not_exist_in_rolling_mode(self) -> None:
        g = self.graph(mode="rolling")
        g["edges"][3]["source_port"] = "prev_poc"
        self.assertEqual(self.codes(g), ["unavailable_output"])
        for mode in ("session", "precise"):
            g = self.graph(mode=mode)
            g["edges"][3]["source_port"] = "prev_poc"
            self.assertEqual(self.codes(g), [], mode)

    def test_at_most_four_blocks(self) -> None:
        g = self.graph()
        for i in range(4):
            g["nodes"].append({"id": f"x{i}", "type": "volume_profile_poc", "params": {}})
            g["edges"].append(
                {"source": "src", "source_port": "bar", "target": f"x{i}", "target_port": "bar"}
            )
        got = graphlib.analyze(g)
        self.assertEqual([e.code for e in got.errors], ["too_many_volume_profiles"])
        self.assertEqual(got.errors[0].node_id, "x3")
        self.assertTrue(
            graphlib.analyze({**g, "nodes": g["nodes"][:-1], "edges": g["edges"][:-1]}).ok
        )

    def test_warm_up_and_info(self) -> None:
        w = lambda **p: compile_graph(self.graph(**p)).info["warmup_bars"]  # noqa: E731
        self.assertEqual(w(), 100)  # rolling default
        self.assertEqual(w(rolling_bars=2000), 2000)
        self.assertEqual(w(mode="session"), 24)  # one UTC day of 1-hour bars
        self.assertEqual(w(mode="session", session="week"), 168)
        self.assertEqual(w(mode="precise"), 1)
        # downstream indicators add to it: EMA(10) of the POC
        g = self.graph(rolling_bars=40)
        g["nodes"].append({"id": "ema", "type": "ema", "params": {"period": 10}})
        g["edges"][3] = {
            "source": "ema",
            "source_port": "value",
            "target": "gt",
            "target_port": "b",
        }
        g["edges"].append(
            {"source": "vp", "source_port": "poc", "target": "ema", "target_port": "input"}
        )
        self.assertEqual(compile_graph(g).info["warmup_bars"], 49)
        # second candles have no history; a long session is flagged
        sec = self.graph(mode="session")
        sec["nodes"][0]["params"]["interval"] = "5-SECOND"
        got = compile_graph(sec)
        self.assertEqual(got.info["warmup_bars"], 1)
        self.assertEqual(self.codes(sec, "warning"), ["session_no_history"])
        minute = self.graph(mode="session", session="week")
        minute["nodes"][0]["params"]["interval"] = "1-MINUTE"
        self.assertEqual(compile_graph(minute).info["warmup_bars"], 10080)
        self.assertEqual(self.codes(minute, "warning"), ["long_warmup"])

    def test_a_used_previous_output_doubles_the_session_warm_up(self) -> None:
        g = self.graph(mode="session")
        self.assertEqual(compile_graph(g).info["warmup_bars"], 24)
        g["edges"][3]["source_port"] = "prev_poc"
        got = compile_graph(g)
        self.assertEqual(got.info["warmup_bars"], 48)  # two UTC days of 1-hour bars
        g["nodes"][0]["params"]["interval"] = "1-MINUTE"
        self.assertEqual(compile_graph(g).info["warmup_bars"], 2880)
        self.assertEqual(self.codes(g, "warning"), [])  # a day of 1-minute bars x 2 is not "long"
        g["nodes"][1]["params"]["session"] = "week"
        self.assertEqual(compile_graph(g).info["warmup_bars"], 20160)
        self.assertEqual(self.codes(g, "warning"), ["long_warmup"])
        # rolling and precise are unaffected
        r = self.graph(mode="rolling")
        self.assertEqual(compile_graph(r).info["warmup_bars"], 100)

    def test_on_start_hands_over_the_tick_and_interval_before_any_history_request(self) -> None:
        for params in ({"mode": "session"}, {"mode": "precise"}, {"mode": "rolling"}):
            code = compile_graph(self.graph(**params)).code or ""
            start = code.index("def on_start")
            setup = code.index("set_instrument(", start)
            self.assertIn("self._bar_type.spec.get_interval_ns()", code[setup : setup + 200])
            self.assertLess(setup, code.index("request_bars(", start), params)
            self.assertLess(setup, code.index("subscribe_bars(", start), params)
            if params["mode"] == "precise":
                self.assertLess(setup, code.index("subscribe_trades(", start))
            self.assertIn("historical bars processed in", code)
        plain = compile_graph(json.loads((GOLDEN / "ema_cross.graph.json").read_text())).code or ""
        self.assertNotIn("processed in", plain)

    def test_the_precise_flag_and_warning(self) -> None:
        self.assertNotIn("precise_poc", compile_graph(self.graph()).info)
        self.assertNotIn("precise_poc", compile_graph(self.graph(mode="session")).info)
        got = compile_graph(self.graph(mode="precise"))
        self.assertTrue(got.ok)
        self.assertIs(got.info["precise_poc"], True)
        self.assertEqual(
            [w.code for w in got.issues if w.severity == "warning"], ["precise_live_only"]
        )
        self.assertEqual(
            [w.message for w in got.issues if w.severity == "warning"],
            ["Precise POC needs live trades; use Rolling or Session for backtests"],
        )
        # a block that feeds nothing is ignored, so it cannot block a backtest
        unused = self.graph(mode="precise")
        unused["edges"][3] = {
            "source": "vp",
            "source_port": "poc",
            "target": "x",
            "target_port": "a",
        }
        unused["nodes"].append({"id": "x", "type": "constant", "params": {"value": 1}})
        unused["edges"].append(
            {"source": "px", "source_port": "value", "target": "gt", "target_port": "b"}
        )
        got = compile_graph(unused)
        self.assertNotIn("precise_poc", got.info)

    def test_price_scale_checks_apply_to_the_price_outputs(self) -> None:
        g = self.graph()
        g["nodes"].append({"id": "k", "type": "constant", "params": {"value": 5.0}})
        g["edges"][3] = {"source": "k", "source_port": "value", "target": "gt", "target_port": "b"}
        g["edges"][2] = {"source": "vp", "source_port": "vah", "target": "gt", "target_port": "a"}
        a = graphlib.analyze(g)
        self.assertTrue(a.ok, a.issues)
        self.assertEqual([c.kind["kind"] for c in a.comparisons], ["price"])
        inputs = sizing_check.sizing_inputs(g)
        self.assertEqual(len(inputs["price_comparisons"]), 1)  # type: ignore[index]
        warns = sizing_check.check_price_scale(inputs, 60000.0)
        self.assertEqual([w["code"] for w in warns], ["price_scale_mismatch"])
        # the distance output has no known scale: no comparison is flagged
        g["edges"][2] = {"source": "vp", "source_port": "dist", "target": "gt", "target_port": "a"}
        self.assertEqual(graphlib.analyze(g).comparisons, [])


class TestCodegen(unittest.TestCase):
    def graph(self, **params: Any) -> dict[str, Any]:
        return vp_graph(**params)

    def code(self, **params: Any) -> str:
        got = compile_graph(self.graph(**params))
        self.assertTrue(got.ok, [i.to_json() for i in got.issues])
        return got.code or ""

    def test_version_is_bumped(self) -> None:
        self.assertEqual(COMPILER_VERSION, 30)
        self.assertIn("COMPILER_VERSION = 30", self.code())

    def test_deterministic(self) -> None:
        for params in ({}, {"mode": "session", "session": "week"}, {"mode": "precise"}):
            self.assertEqual(self.code(**params), self.code(**params))

    def test_only_the_graphs_with_the_block_carry_the_runtime(self) -> None:
        plain = compile_graph(json.loads((GOLDEN / "ema_cross.graph.json").read_text())).code or ""
        for needle in ("_VolumeProfile", "_vp_", "volume profile", "on_trade", "subscribe_trades"):
            self.assertNotIn(needle, plain)
        code = self.code()
        self.assertIn("class _VolumeProfile", code)
        self.assertNotIn("on_trade", code)  # rolling / session: no trade subscription
        self.assertNotIn("subscribe_trades", code)

    def test_precise_mode_subscribes_to_trades_and_feeds_the_profile(self) -> None:
        code = self.code(mode="precise")
        self.assertIn("self.subscribe_trades(self._instrument_id)", code)
        self.assertIn("def on_trade(self, tick) -> None:", code)
        self.assertIn(".add_trade(stamp, price, size)", code)
        self.assertIsNone(re.search(r"self\._vp\d+\.add_bar\(", code))  # its candles are not fed
        self.assertEqual(code.count("subscribe_trades"), 1)
        # a second precise block shares the one subscription and gets its own feed
        g = self.graph(mode="precise")
        g["nodes"].append(
            {
                "id": "vp2",
                "type": "volume_profile_poc",
                "params": {"mode": "precise", "session": "week"},
            }
        )
        g["edges"].append(
            {"source": "src", "source_port": "bar", "target": "vp2", "target_port": "bar"}
        )
        g["nodes"] += [
            {"id": "gt2", "type": "greater_than"},
            {"id": "log2", "type": "log_only", "params": {"message": "x"}},
        ]
        g["edges"] += [
            {"source": "px", "source_port": "value", "target": "gt2", "target_port": "a"},
            {"source": "vp2", "source_port": "poc", "target": "gt2", "target_port": "b"},
            {"source": "gt2", "source_port": "out", "target": "log2", "target_port": "when"},
        ]
        two = compile_graph(g).code or ""
        self.assertEqual(two.count("subscribe_trades"), 1)
        self.assertEqual(two.count(".add_trade(stamp, price, size)"), 2)

    def test_the_block_combines_with_other_features(self) -> None:
        # trailing exit + state variable + second candles + two profiles in one module
        g = self.graph(mode="precise")
        g["nodes"][0]["params"]["interval"] = "5-SECOND"
        g["nodes"] += [
            {"id": "trail", "type": "armed_trailing_exit", "params": {"trail_kind": "atr"}},
            {
                "id": "v_s",
                "type": "variable",
                "params": {"name": "n", "kind": "state", "state": "entry_count"},
            },
            {"id": "vp2", "type": "volume_profile_poc", "params": {"mode": "rolling"}},
            {"id": "gt2", "type": "greater_than"},
            {"id": "log2", "type": "log_only", "params": {"message": "x"}},
        ]
        g["edges"] += [
            {"source": "src", "source_port": "bar", "target": "vp2", "target_port": "bar"},
            {"source": "px", "source_port": "value", "target": "gt2", "target_port": "a"},
            {"source": "vp2", "source_port": "val", "target": "gt2", "target_port": "b"},
            {"source": "gt2", "source_port": "out", "target": "log2", "target_port": "when"},
        ]
        got = compile_graph(g)
        self.assertTrue(got.ok, [i.to_json() for i in got.issues])
        code = got.code or ""
        ast.parse(code)
        self.assertEqual(code.count("class _VolumeProfile"), 1)  # the runtime is emitted once
        self.assertIn("self._vp", code)
        self.assertEqual(code.count("subscribe_trades"), 1)
        self.assertEqual(code.count("Armed trailing exit: state is not persisted"), 1)
        self.assertIs(got.info["precise_poc"], True)

    def test_imports_stay_inside_the_allowlist(self) -> None:
        from platform_api.compiler import safety

        # the runtime uses builtins only: the block adds no import to an otherwise equal graph
        base = ast.parse(self.code())
        want = {
            (n.module, a.name)
            for n in ast.walk(base)
            if isinstance(n, ast.ImportFrom)
            for a in n.names
        }
        self.assertEqual(
            want,
            {
                ("__future__", "annotations"),
                ("decimal", "Decimal"),
                ("nautilus_trader.config", "StrategyConfig"),
                ("nautilus_trader.model", "Bar"),
                ("nautilus_trader.model", "BarType"),
                ("nautilus_trader.model", "InstrumentId"),
                ("nautilus_trader.model", "OrderSide"),
                ("nautilus_trader.model", "PriceType"),
                ("nautilus_trader.model", "StrategyId"),
                ("nautilus_trader.trading", "Strategy"),
            },
        )
        for params in ({}, {"mode": "session"}, {"mode": "precise"}):
            code = self.code(**params)
            self.assertEqual(safety.check_source(code, strict_names=True), [], params)
            tree = ast.parse(code)
            self.assertFalse([n for n in ast.walk(tree) if isinstance(n, ast.Import)])
            found = {
                (n.module, a.name)
                for n in ast.walk(tree)
                if isinstance(n, ast.ImportFrom)
                for a in n.names
            }
            self.assertEqual(found, want, params)

    def test_the_node_import_guard_accepts_the_modules(self) -> None:
        import importlib.util
        import sys

        path = Path(__file__).resolve().parents[3] / "node" / "deployment.py"
        found = next((p for p in (path, Path("/srv/node/deployment.py")) if p.is_file()), None)
        if found is None:
            self.skipTest("node/deployment.py is not available in this image")
        spec = importlib.util.spec_from_file_location("node_deployment_under_test", found)
        assert spec is not None and spec.loader is not None
        sys.path.insert(0, str(found.parent))
        try:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        finally:
            sys.path.remove(str(found.parent))
        for params in ({}, {"mode": "session", "session": "week"}, {"mode": "precise"}):
            module.check_imports(self.code(**params))

    def test_parameters_reach_the_code_as_integers_only(self) -> None:
        code = self.code(mode="session", session="week", bin_ticks=37, value_area_pct=68.5)
        self.assertIn(
            "self._vp3 = _VolumeProfile(1, 37, 100, 604800000000000, 259200000000000, 68.5, 3600000000000)",
            code,
        )
        rolling = self.code(rolling_bars=321)
        self.assertIn("_VolumeProfile(0, 10, 321, 86400000000000, 0, 70.0, 3600000000000)", rolling)
        self.assertIn("self._vp3.set_instrument(float(_vp_inst.price_increment)", rolling)

    def test_user_text_never_reaches_the_code(self) -> None:
        g = self.graph(mode="session")
        g["nodes"][1]["label"] = "X = __import__('os')"
        g["name"] = "evil'); import os #"
        self.assertEqual(compile_graph(g).code, compile_graph(self.graph(mode="session")).code)

    def test_older_graphs_only_change_in_the_version_lines(self) -> None:
        # the golden snapshots are compared to the compiler by test_compiler; here a spot check that
        # a plain graph's module equals its v10 shape (no volume-profile line anywhere)
        plain = compile_graph(json.loads((GOLDEN / "ema_cross.graph.json").read_text())).code or ""
        self.assertEqual(plain, (GOLDEN / "ema_cross.py").read_text())
        self.assertIn("COMPILER_VERSION = 30", plain)


class TestPreflightBins(unittest.TestCase):
    SPEC = {"instrument_id": INST, "price_increment": "0.1", "price_precision": 2}

    def inputs(self, mode: str, bin_ticks: int, session: str = "day") -> dict[str, Any]:
        block = {"node_id": "vp", "mode": mode, "session": session, "bin_ticks": bin_ticks}
        return {"volume_profiles": [block]}

    def check(self, inputs: dict[str, Any] | None, price: float | None, spec: Any = SPEC):
        return sizing_check.check_volume_profile(inputs, spec, price)

    def test_bins_that_are_probably_too_fine_warn_with_a_suggestion(self) -> None:
        # BTC at 76,000, tick 0.1: a 5 % range is 3,800 USDT = 38,000 one-tick bins
        got = self.check(self.inputs("rolling", 1), 76000.0)
        self.assertEqual([w["code"] for w in got], ["volume_profile_bins"])
        self.assertEqual(
            (got[0]["node_id"], got[0]["port"], got[0]["severity"]), ("vp", "bin_ticks", "warning")
        )
        self.assertIn("~38,000 bins", got[0]["message"])
        self.assertIn("at most 5000", got[0]["message"])
        self.assertIn("at least 8 ticks", got[0]["suggestion"])  # 3800 / (5000 x 0.1) = 7.6
        self.assertEqual(self.check(self.inputs("rolling", 8), 76000.0), [])  # 4,750 bins
        self.assertEqual(self.check(self.inputs("session", 10), 76000.0), [])  # 3,800 bins

    def test_a_week_is_assumed_to_cover_twice_the_range(self) -> None:
        got = self.check(self.inputs("session", 10, "week"), 76000.0)  # 7,600 bins
        self.assertEqual([w["code"] for w in got], ["volume_profile_bins"])
        self.assertIn("at least 16 ticks", got[0]["suggestion"])
        self.assertEqual(self.check(self.inputs("session", 16, "week"), 76000.0), [])
        self.assertEqual(
            self.check(self.inputs("precise", 10, "week"), 76000.0)[0]["code"],
            "volume_profile_bins",
        )
        self.assertEqual(
            self.check(self.inputs("rolling", 10, "week"), 76000.0), []
        )  # the session is unused

    def test_nothing_to_judge_without_a_price_an_instrument_or_a_block(self) -> None:
        self.assertEqual(self.check(self.inputs("rolling", 1), None), [])
        self.assertEqual(self.check(self.inputs("rolling", 1), 0.0), [])
        self.assertEqual(self.check(self.inputs("rolling", 1), 76000.0, None), [])
        self.assertEqual(self.check(None, 76000.0), [])
        self.assertEqual(self.check({"volume_profiles": []}, 76000.0), [])

    def test_the_tick_falls_back_to_the_price_precision(self) -> None:
        spec = {"instrument_id": INST, "price_precision": 2}
        self.assertEqual(len(self.check(self.inputs("rolling", 1), 76000.0, spec)), 1)  # tick 0.01

    def test_sizing_inputs_reads_the_blocks_that_are_used(self) -> None:
        g = vp_graph(mode="session", session="week", bin_ticks=40)
        got = sizing_check.sizing_inputs(g)
        assert got is not None
        self.assertEqual(
            got["volume_profiles"],
            [{"node_id": "vp", "mode": "session", "session": "week", "bin_ticks": 40}],
        )
        self.assertFalse(got["precise_poc"])
        g2 = vp_graph(mode="precise", bin_ticks="$bt")
        g2["nodes"].append(
            {
                "id": "v",
                "type": "variable",
                "params": {
                    "name": "bt",
                    "kind": "input",
                    "value": 25,
                    "min": 1,
                    "max": 90,
                    "integer": True,
                },
            }
        )
        got2 = sizing_check.sizing_inputs(g2, {"bt": 60})
        assert got2 is not None
        self.assertEqual(got2["volume_profiles"][0]["bin_ticks"], 60)
        self.assertTrue(got2["precise_poc"])
        plain = sizing_check.sizing_inputs(
            json.loads((GOLDEN / "ema_cross.graph.json").read_text())
        )
        assert plain is not None
        self.assertEqual(plain["volume_profiles"], [])

    def test_check_sizing_includes_it(self) -> None:
        got = sizing_check.check_sizing(
            {**self.inputs("rolling", 1), "sizes": [], "price_comparisons": [], "trail": None},
            self.SPEC,
            price=76000.0,
        )
        self.assertEqual([w["code"] for w in got], ["volume_profile_bins"])


class TestBacktestBlockAndDeploy(unittest.TestCase):
    MESSAGE = "Precise POC needs live trades; use Rolling or Session for backtests"

    def setUp(self) -> None:
        from platform_api import catalog_ops
        from platform_worker import fixtures

        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        btc = fixtures.make_instrument()
        cat.write_instruments([btc])
        cat.write_bars(fixtures.make_bars(btc, 50))
        self.sids = {
            mode: self.c.post(
                "/api/strategies",
                json={
                    "name": f"vp {mode}",
                    "graph": vp_graph(mode=mode),
                },
                headers=self.env.mh,
            ).json()["id"]
            for mode in ("rolling", "session", "precise")
        }

    def body(self, mode: str) -> dict[str, Any]:
        return {
            "source": "strategy",
            "strategy_id": self.sids[mode],
            "instrument_id": INST,
            "interval": "1-MINUTE",
            "start": "2025-10-01T00:00:00Z",
            "end": "2025-12-01T00:00:00Z",
        }

    def test_precise_is_refused_for_backtests_with_the_exact_message(self) -> None:
        for path in ("/api/backtests/preflight", "/api/backtests"):
            r = self.c.post(path, json=self.body("precise"), headers=self.env.mh)
            self.assertEqual(r.status_code, 422, (path, r.text))
            err = r.json()
            self.assertEqual(err["message"], self.MESSAGE, path)
            self.assertEqual(err["error"], "precise_poc_needs_live", path)

    def test_rolling_and_session_backtests_are_accepted(self) -> None:
        for mode in ("rolling", "session"):
            r = self.c.post("/api/backtests/preflight", json=self.body(mode), headers=self.env.mh)
            self.assertEqual(r.status_code, 200, (mode, r.text))
            r = self.c.post("/api/backtests", json=self.body(mode), headers=self.env.mh)
            self.assertEqual(r.status_code, 202, (mode, r.text))

    def test_fine_bins_warn_before_the_run_but_never_block_it(self) -> None:
        sid = self.c.post(
            "/api/strategies",
            json={"name": "vp fine", "graph": vp_graph(mode="rolling", bin_ticks=1)},
            headers=self.env.mh,
        ).json()["id"]
        body = {**self.body("rolling"), "strategy_id": sid}
        r = self.c.post("/api/backtests/preflight", json=body, headers=self.env.mh)
        self.assertEqual([w["code"] for w in r.json()["warnings"]], ["volume_profile_bins"], r.text)
        r = self.c.post("/api/backtests", json=body, headers=self.env.mh)
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(
            [w["code"] for w in r.json()["warnings"]], ["volume_profile_bins", "candle_holes"]
        )
        ok = self.c.post("/api/backtests/preflight", json=self.body("rolling"), headers=self.env.mh)
        self.assertEqual(ok.json()["warnings"], [])  # the default 10 ticks fit

    def test_the_compile_response_carries_the_flag(self) -> None:
        for mode, flag in (("rolling", None), ("session", None), ("precise", True)):
            r = self.c.post(
                "/api/compile",
                json={"graph": vp_graph(mode=mode)},
                headers=self.env.mh,
            )
            self.assertEqual(r.json()["info"].get("precise_poc"), flag, mode)

    def test_deployment_validation_allows_every_mode(self) -> None:
        self.env.publish_node_status()
        self.env.set_mode("demo")
        for mode, sid in self.sids.items():
            body = {
                "strategy_id": sid,
                "environment": "demo",
                "instrument_id": INST,
                "risk": {"max_order_notional": 500, "max_position_qty": 0.02},
                "validate_only": True,
                "dry_run": True,
            }
            r = self.c.post("/api/deployments", json=body, headers=self.env.mh)
            self.assertEqual(r.status_code, 200, (mode, r.text))

    def test_the_node_catalog_lists_the_block(self) -> None:
        nodes = self.c.get("/api/nodes").json()["nodes"]
        (block,) = [n for n in nodes if n["id"] == "volume_profile_poc"]
        self.assertEqual([o["name"] for o in block["outputs"]][:4], ["poc", "vah", "val", "dist"])
        by = {p["name"]: p for p in block["params"]}
        self.assertEqual(by["rolling_bars"]["show_if"], {"mode": ["rolling"]})
        self.assertEqual(by["session"]["show_if"], {"mode": ["session", "precise"]})
        self.assertEqual(by["bin_ticks"]["ref"], "static")


if __name__ == "__main__":
    unittest.main()
