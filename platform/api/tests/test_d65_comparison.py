"""
Patch D65: the comparison of live trades with the trades of a Realistic backtest (`platform_api/comparison.py`), the
rules only: reading rows, matching by side and entry time, the measured slippage and what is stored from it, the
totals and the report. No server, no files.
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from typing import Any

from platform_api import comparison as cmp

T0 = datetime(2025, 10, 9, 10, 0, 0, tzinfo=UTC).timestamp()


def iso(offset_s: float) -> str:
    return cmp.iso(T0 + offset_s) or ""


def live_row(
    entry_s: float,
    exit_s: float,
    *,
    side: str = "LONG",
    entry: float = 100.0,
    exit_: float = 101.0,
    qty: str = "1",
    pnl: str | None = None,
    reason: str | None = "stop loss (mark 1 s)",
    deployment: str = "dep",
    row_id: str | None = None,
) -> dict[str, Any]:
    sign = 1 if side == "LONG" else -1
    profit = pnl if pnl is not None else str(round(sign * (exit_ - entry) * float(qty), 6))
    return {
        "id": row_id or f"p{entry_s}",
        "deployment_id": deployment,
        "instrument_id": "BTCUSDT-LINEAR.BYBIT",
        "side": side,
        "quantity": qty,
        "avg_px_open": str(entry),
        "avg_px_close": str(exit_),
        "ts_opened": T0 + entry_s,
        "ts_closed": T0 + exit_s,
        "realized_pnl": {"amount": profit, "currency": "USDT"},
        "exit_reason": reason,
    }


def bt_row(
    entry_s: float,
    exit_s: float,
    *,
    side: str = "LONG",
    entry: float = 100.0,
    exit_: float = 101.0,
    qty: float = 1.0,
    reason: str | None = "stop loss (mark 1 s)",
    entry_ref: float | None = 100.0,
    exit_ref: float | None = 101.0,
    entry_kind: str | None = "candle_close",
    exit_kind: str | None = "stop",
    gap: bool = False,
    mixed: bool = False,
    level_found: bool = True,
) -> dict[str, Any]:
    sign = 1 if side == "LONG" else -1
    return {
        "exit_mixed": mixed,
        "exit_level_found": level_found,
        "id": 1,
        "side": side,
        "qty": qty,
        "entry_time": iso(entry_s),
        "entry_price": entry,
        "exit_time": iso(exit_s),
        "exit_price": exit_,
        "pnl": sign * (exit_ - entry) * qty,
        "exit_reason": reason,
        "entry_kind": entry_kind,
        "exit_kind": exit_kind,
        "exit_gap": gap,
        "entry_reference": entry_ref,
        "exit_reference": exit_ref,
    }


def report(
    live: list[Any], bt: list[Any], interval_s: float | None = 60.0, **kw: Any
) -> dict[str, Any]:
    return cmp.build_report(
        live_rows=live,
        backtest_rows=bt,
        period_start=T0 - 3600,
        period_end=T0 + 86400,
        interval_s=interval_s,
        **kw,
    )


class TestReadingRows(unittest.TestCase):
    def test_a_live_row_and_a_backtest_row_become_one_shape(self) -> None:
        a = cmp.live_trade(live_row(0, 60))
        b = cmp.backtest_trade(bt_row(0, 60))
        assert a is not None and b is not None
        self.assertEqual(
            (a["side"], a["entry_ts"], a["exit_ts"]), (b["side"], b["entry_ts"], b["exit_ts"])
        )
        self.assertEqual((a["class"], b["class"]), ("stop_loss", "stop_loss"))
        self.assertAlmostEqual(a["return_pct"], 1.0)

    def test_a_short_gains_when_the_price_falls(self) -> None:
        trade = cmp.live_trade(live_row(0, 60, side="SHORT", entry=100, exit_=99))
        assert trade is not None
        self.assertAlmostEqual(trade["return_pct"], 1.0)

    def test_rows_that_cannot_be_read_are_none(self) -> None:
        for bad in (
            None,
            "x",
            {**live_row(0, 60), "side": None},
            {**live_row(0, 60), "ts_opened": None},
            {**live_row(0, 60), "avg_px_open": "nan"},
            {**live_row(0, 60), "avg_px_close": "0"},
        ):
            self.assertIsNone(cmp.live_trade(bad), bad)

    def test_exit_classes(self) -> None:
        cases = {
            "stop loss (mark 1 s)": "stop_loss",
            "take profit": "take_profit",
            "Trailing stop (mark 1 s)": "trailing_stop",
            "break-even stop": "break_even",
            "reverse": "signal",
            "": "unknown",
            None: "unknown",
        }
        for reason, want in cases.items():
            self.assertEqual(cmp.exit_class(reason), want, reason)

    def test_times_come_as_numbers_or_iso_text(self) -> None:
        self.assertEqual(cmp.parse_time("2025-10-09T10:00:00Z"), T0)
        self.assertEqual(cmp.parse_time("2025-10-09T10:00:00.000Z"), T0)
        self.assertEqual(cmp.parse_time(T0), T0)
        self.assertIsNone(cmp.parse_time("soon"))
        self.assertIsNone(cmp.parse_time(True))


class TestMatching(unittest.TestCase):
    def test_identical_lists_all_match(self) -> None:
        rows = [live_row(i * 600, i * 600 + 300) for i in range(5)]
        bts = [bt_row(i * 600, i * 600 + 300) for i in range(5)]
        r = report(rows, bts)
        self.assertEqual(r["counts"]["matched"], 5)
        self.assertEqual((r["counts"]["only_live"], r["counts"]["only_backtest"]), (0, 0))
        self.assertEqual(r["counts"]["ended_differently"], 0)
        for pair in r["pairs"]:
            self.assertEqual((pair["entry_diff_bps"], pair["exit_diff_bps"]), (0.0, 0.0))

    def test_a_live_trade_the_backtest_lacks_and_the_reverse(self) -> None:
        live = [live_row(0, 300), live_row(1200, 1500)]
        bts = [bt_row(0, 300), bt_row(2400, 2700)]
        r = report(live, bts)
        self.assertEqual(r["counts"]["matched"], 1)
        self.assertEqual([t["entry_time"] for t in r["only_live"]], [iso(1200)])
        self.assertEqual([t["entry_time"] for t in r["only_backtest"]], [iso(2400)])

    def test_the_live_entry_follows_the_candle_close_by_seconds(self) -> None:
        r = report([live_row(3, 300)], [bt_row(0, 300)])
        self.assertEqual(r["counts"]["matched"], 1)
        self.assertEqual(r["pairs"][0]["entry_diff_s"], 3.0)

    def test_two_entries_on_neighbouring_candles_each_find_their_own(self) -> None:
        live = [live_row(2, 100), live_row(62, 160)]
        bts = [bt_row(0, 100), bt_row(60, 160)]
        r = report(live, bts)
        self.assertEqual(r["counts"]["matched"], 2)
        self.assertEqual(
            [(p["entry_time_live"], p["entry_time_backtest"]) for p in r["pairs"]],
            [(iso(2), iso(0)), (iso(62), iso(60))],
        )

    def test_a_single_live_entry_between_two_candles_takes_the_nearer_one_only(self) -> None:
        r = report([live_row(62, 160)], [bt_row(0, 100), bt_row(60, 160)])
        self.assertEqual(r["counts"]["matched"], 1)
        self.assertEqual(r["pairs"][0]["entry_time_backtest"], iso(60))
        self.assertEqual([t["entry_time"] for t in r["only_backtest"]], [iso(0)])

    def test_the_neighbouring_candle_is_not_taken_when_the_nearer_one_is_missing(self) -> None:
        # the live entry belongs to the candle at 0 (2 s after it) but the backtest has none there; the one at 60 is
        # 58 s away, a whole candle: no match
        r = report([live_row(2, 100)], [bt_row(60, 160)])
        self.assertEqual(r["counts"]["matched"], 0)

    def test_the_tolerance_is_not_unlimited(self) -> None:
        for gap in (40, 300, 3600):
            r = report([live_row(gap, gap + 100)], [bt_row(0, 100)])
            self.assertEqual(r["counts"]["matched"], 0, gap)
            self.assertEqual((r["counts"]["only_live"], r["counts"]["only_backtest"]), (1, 1), gap)

    def test_the_tolerance_is_half_a_candle_up_to_thirty_seconds(self) -> None:
        self.assertEqual(cmp.entry_tolerance_s(60), 30.0)
        self.assertEqual(cmp.entry_tolerance_s(3600), 30.0)
        self.assertEqual(cmp.entry_tolerance_s(10), 5.0)
        self.assertEqual(cmp.entry_tolerance_s(1), cmp.ENTRY_TOLERANCE_MIN_S)
        self.assertEqual(cmp.entry_tolerance_s(None), 30.0)

    def test_the_side_decides(self) -> None:
        r = report([live_row(0, 100, side="LONG")], [bt_row(0, 100, side="SHORT", exit_=99)])
        self.assertEqual(r["counts"]["matched"], 0)
        self.assertEqual((r["counts"]["only_live"], r["counts"]["only_backtest"]), (1, 1))

    def test_a_flip_is_two_trades_matched_by_side(self) -> None:
        # a long closes and a short opens at the same moment, in both lists
        live = [
            live_row(0, 600, side="LONG", reason="reverse"),
            live_row(601, 1200, side="SHORT", entry=101, exit_=100, reason="reverse"),
        ]
        bts = [
            bt_row(0, 600, side="LONG", reason="reverse", exit_kind="candle_close"),
            bt_row(
                600,
                1200,
                side="SHORT",
                entry=101,
                exit_=100,
                reason="reverse",
                exit_kind="candle_close",
            ),
        ]
        r = report(live, bts)
        self.assertEqual(r["counts"]["matched"], 2)
        self.assertEqual([p["side"] for p in r["pairs"]], ["LONG", "SHORT"])

    def test_a_trade_that_ended_differently_is_flagged_with_the_reason(self) -> None:
        live = [live_row(0, 300, reason="stop loss (mark 1 s)", exit_=99)]
        bts = [bt_row(0, 300, reason="take profit (mark 1 s)", exit_=101, exit_kind="target")]
        (pair,) = report(live, bts)["pairs"]
        self.assertTrue(pair["ended_differently"])
        self.assertIn("stop loss", pair["why"][0])
        self.assertIn("take profit", pair["why"][0])

    def test_exits_far_apart_end_differently_even_when_the_kind_is_the_same(self) -> None:
        near = report([live_row(0, 300 + 100)], [bt_row(0, 300)])["pairs"][0]
        far = report([live_row(0, 300 + 400)], [bt_row(0, 300)])["pairs"][0]
        self.assertFalse(near["ended_differently"])
        self.assertTrue(far["ended_differently"])
        self.assertIn("minutes apart", far["why"][0])

    def test_an_unknown_live_reason_does_not_make_a_trade_differ_by_kind(self) -> None:
        (pair,) = report([live_row(0, 300, reason=None)], [bt_row(0, 300)])["pairs"]
        self.assertFalse(pair["ended_differently"])
        self.assertEqual(pair["exit_kind_live"], "unknown")

    def test_sizes_that_differ_are_flagged_and_noted(self) -> None:
        r = report([live_row(0, 300, qty="1")], [bt_row(0, 300, qty=3.0)])
        self.assertTrue(r["pairs"][0]["sizes_differ"])
        self.assertEqual(r["counts"]["sizes_differ"], 1)
        self.assertTrue(any("sizes differ" in n for n in r["notes"]))
        same = report([live_row(0, 300, qty="1")], [bt_row(0, 300, qty=1.05)])
        self.assertFalse(same["pairs"][0]["sizes_differ"])

    def test_returns_are_percent_of_each_sides_own_entry(self) -> None:
        r = report(
            [live_row(0, 300, entry=200, exit_=202, qty="5")],
            [bt_row(0, 300, entry=100, exit_=101, qty=1.0)],
        )
        (pair,) = r["pairs"]
        self.assertEqual(
            (pair["return_pct_live"], pair["return_pct_backtest"], pair["return_diff_pct"]),
            (1.0, 1.0, 0.0),
        )

    def test_a_live_trade_after_the_end_of_the_period_is_left_out_and_counted(self) -> None:
        r = cmp.build_report(
            live_rows=[live_row(0, 300), live_row(7200, 7500)],
            backtest_rows=[bt_row(0, 300)],
            period_start=T0 - 60,
            period_end=T0 + 3600,
            interval_s=60,
        )
        self.assertEqual(r["counts"]["live"], 1)
        self.assertTrue(any("after the end of the period" in n for n in r["notes"]))

    def test_a_cut_backtest_list_is_said(self) -> None:
        r = report([live_row(0, 300)], [bt_row(0, 300)], backtest_total=9)
        self.assertTrue(any("makes" in n or "made 9 trades" in n for n in r["notes"]))

    def test_lists_are_capped_and_the_rest_is_counted(self) -> None:
        n = cmp.MAX_PAIR_ROWS + 30
        live = [live_row(i * 60, i * 60 + 30) for i in range(n)]
        bts = [bt_row(i * 60, i * 60 + 30) for i in range(n)]
        r = report(live, bts)
        self.assertEqual(r["counts"]["matched"], n)
        self.assertEqual(len(r["pairs"]), cmp.MAX_PAIR_ROWS)
        self.assertEqual(r["counts"]["pairs_left_out"], 30)
        m = cmp.MAX_UNMATCHED_ROWS + 7
        r = report([live_row(i * 60, i * 60 + 30) for i in range(m)], [])
        self.assertEqual(len(r["only_live"]), cmp.MAX_UNMATCHED_ROWS)
        self.assertEqual(r["counts"]["only_live_left_out"], 7)

    def test_the_pairs_that_differ_come_first_in_a_cut_list(self) -> None:
        n = cmp.MAX_PAIR_ROWS + 5
        live = [live_row(i * 60, i * 60 + 30) for i in range(n)]
        bts = [bt_row(i * 60, i * 60 + 30) for i in range(n)]
        bts[-1] = bt_row((n - 1) * 60, (n - 1) * 60 + 30, reason="take profit", exit_kind="target")
        r = report(live, bts)
        self.assertTrue(r["pairs"][0]["ended_differently"])


class TestTheMeasuredSlippage(unittest.TestCase):
    def test_an_entry_against_the_order_is_positive_long_and_short(self) -> None:
        self.assertAlmostEqual(cmp.entry_slippage_bps("LONG", 60006.0, 60000.0), 1.0)
        self.assertAlmostEqual(cmp.entry_slippage_bps("SHORT", 59994.0, 60000.0), 1.0)
        self.assertLess(cmp.entry_slippage_bps("LONG", 59990.0, 60000.0), 0)
        self.assertLess(cmp.entry_slippage_bps("SHORT", 60010.0, 60000.0), 0)

    def test_a_stop_exit_long_and_short(self) -> None:
        # long: the level is 1 % below the entry, the live exit 1.1 % below: 10 bp worse than the level
        self.assertAlmostEqual(cmp.exit_slippage_bps("LONG", 100, 98.9, 100, 99.0), 10.0)
        # short: the level is 1 % above, the live exit 1.1 % above
        self.assertAlmostEqual(cmp.exit_slippage_bps("SHORT", 100, 101.1, 100, 101.0), 10.0)

    def test_a_target_exit_long_and_short_worse_and_better(self) -> None:
        self.assertAlmostEqual(cmp.exit_slippage_bps("LONG", 100, 101.9, 100, 102.0), 10.0)
        self.assertAlmostEqual(cmp.exit_slippage_bps("LONG", 100, 102.1, 100, 102.0), -10.0)
        self.assertAlmostEqual(cmp.exit_slippage_bps("SHORT", 100, 98.1, 100, 98.0), 10.0)
        self.assertAlmostEqual(cmp.exit_slippage_bps("SHORT", 100, 97.9, 100, 98.0), -10.0)

    def test_a_different_live_entry_does_not_distort_the_exit(self) -> None:
        # the live entry is 0.5 % higher, so its stop (1 % below it) is 0.5 % higher too: no slippage at all
        live_entry = 100.5
        live_exit = live_entry * 0.99
        self.assertAlmostEqual(
            cmp.exit_slippage_bps("LONG", live_entry, live_exit, 100, 99.0), 0.0, places=6
        )
        # an absolute comparison would read this as 50 bp of slippage
        self.assertGreater(abs(live_exit - 99.0) / 99.0 * 1e4, 49)

    def _pairs(self, count: int, **over: Any) -> list[tuple[dict[str, Any], dict[str, Any], bool]]:
        out = []
        for i in range(count):
            live = cmp.live_trade(
                live_row(
                    i * 600, i * 600 + 300, entry=100.02, exit_=98.9, reason="stop loss (mark 1 s)"
                )
            )
            bt = cmp.backtest_trade(
                bt_row(i * 600, i * 600 + 300, entry=100.0, exit_=98.9, exit_ref=99.0, **over)
            )
            assert live is not None and bt is not None
            out.append((live, bt, False))
        return out

    def test_every_kind_is_measured_with_its_count_and_range(self) -> None:
        pairs = self._pairs(5)
        stats = cmp.measure_slippage(pairs)
        self.assertEqual(stats["kinds"]["candle_close"]["count"], 5)
        self.assertAlmostEqual(
            stats["kinds"]["candle_close"]["mean"], 2.0, places=2
        )  # 100.02 against 100.0
        self.assertEqual(stats["kinds"]["stop"]["count"], 5)
        self.assertEqual(stats["kinds"]["target"]["count"], 0)
        self.assertEqual(stats["ready"], ["candle_close", "stop"])
        self.assertTrue(stats["can_save"])
        self.assertEqual(stats["kinds"]["stop"]["min"], stats["kinds"]["stop"]["max"])

    def test_mean_median_and_range_of_known_inputs(self) -> None:
        pairs = []
        for gap in (1.0, 2.0, 3.0, 4.0, 10.0):
            live = cmp.live_trade(live_row(0, 300, entry=100 * (1 + gap / 1e4)))
            bt = cmp.backtest_trade(bt_row(0, 300))
            assert live is not None and bt is not None
            pairs.append((live, bt, False))
        entry = cmp.measure_slippage(pairs)["kinds"]["candle_close"]
        self.assertEqual((entry["count"], entry["min"], entry["max"]), (5, 1.0, 10.0))
        self.assertAlmostEqual(entry["mean"], 4.0, places=3)
        self.assertAlmostEqual(entry["median"], 3.0, places=3)

    def test_fewer_than_five_fills_of_a_kind_cannot_be_stored(self) -> None:
        stats = cmp.measure_slippage(self._pairs(4))
        self.assertFalse(stats["can_save"])
        self.assertEqual(stats["ready"], [])
        self.assertIsNone(cmp.numbers_to_store(stats, None))

    def test_a_kind_with_enough_fills_is_stored_and_the_others_keep_their_number(self) -> None:
        stats = cmp.measure_slippage(self._pairs(5))
        stored = cmp.numbers_to_store(stats, None)
        assert stored is not None
        self.assertEqual(stored["measured_kinds"], ["candle_close", "stop"])
        self.assertAlmostEqual(stored["candle_close"], 2.0, places=2)
        self.assertEqual(stored["target"], 0.0)  # the default: no target fills were measured
        kept = cmp.numbers_to_store(stats, {"candle_close": 9.0, "stop": 9.0, "target": 3.5})
        assert kept is not None
        self.assertEqual(kept["target"], 3.5)
        self.assertEqual(kept["counts"], {"candle_close": 5, "stop": 5, "target": 0})

    def test_numbers_are_clamped_and_a_negative_one_is_stored_as_zero(self) -> None:
        self.assertEqual(cmp.clamp_bps(150.0), 100.0)
        self.assertEqual(cmp.clamp_bps(-3.2), 0.0)
        self.assertEqual(cmp.clamp_bps(1.23456), 1.23)
        self.assertEqual(cmp.clamp_bps(float("nan")), 0.0)
        pairs = []
        for _ in range(5):  # take profits that filled 10 bp BETTER than the level
            live = cmp.live_trade(live_row(0, 300, exit_=102.1, reason="take profit (mark 1 s)"))
            bt = cmp.backtest_trade(
                bt_row(
                    0,
                    300,
                    exit_=102.0,
                    exit_ref=102.0,
                    reason="take profit (mark 1 s)",
                    exit_kind="target",
                )
            )
            assert live is not None and bt is not None
            pairs.append((live, bt, False))
        stats = cmp.measure_slippage(pairs)
        self.assertAlmostEqual(stats["kinds"]["target"]["mean"], -10.0, places=2)
        stored = cmp.numbers_to_store(stats, None)
        assert stored is not None
        self.assertEqual(stored["target"], 0.0)

    def test_pairs_that_gave_no_sample_for_a_stop_or_target(self) -> None:
        live = cmp.live_trade(live_row(0, 300))
        assert live is not None
        cases = {
            "ended differently": (cmp.backtest_trade(bt_row(0, 300)), True),
            "a gap exit (its reference is the mark)": (
                cmp.backtest_trade(bt_row(0, 300, gap=True)),
                False,
            ),
            "no exit reference": (cmp.backtest_trade(bt_row(0, 300, exit_ref=None)), False),
            "the backtest exited at a candle close": (
                cmp.backtest_trade(bt_row(0, 300, exit_kind="candle_close")),
                False,
            ),
            "the live exit was a take profit": (cmp.backtest_trade(bt_row(0, 300)), False),
        }
        for label, (bt, differs) in cases.items():
            assert bt is not None
            this_live = (
                cmp.live_trade(live_row(0, 300, reason="take profit"))
                if "take profit" in label
                else live
            )
            assert this_live is not None
            kinds = cmp.measure_slippage([(this_live, bt, differs)])["kinds"]
            self.assertEqual((kinds["stop"]["count"], kinds["target"]["count"]), (0, 0), label)

    def test_a_trade_without_references_gives_no_entry_sample(self) -> None:
        live = cmp.live_trade(live_row(0, 300))
        bt = cmp.backtest_trade(bt_row(0, 300, entry_ref=None, entry_kind=None))
        assert live is not None and bt is not None
        self.assertEqual(
            cmp.measure_slippage([(live, bt, False)])["kinds"]["candle_close"]["count"], 0
        )

    def test_the_measurement_is_taken_from_the_report_pairs(self) -> None:
        live = [live_row(i * 600, i * 600 + 300, entry=100.02, exit_=98.9) for i in range(6)]
        bts = [bt_row(i * 600, i * 600 + 300, exit_=98.9, exit_ref=99.0) for i in range(6)]
        r = report(live, bts)
        self.assertEqual(r["slippage"]["kinds"]["stop"]["count"], 6)
        self.assertEqual(r["slippage"]["min_fills"], cmp.MIN_MEASURED_FILLS)
        self.assertEqual(cmp.MIN_MEASURED_FILLS, 5)


class TestTimesInEveryUnit(unittest.TestCase):
    def test_a_number_is_read_as_seconds_milliseconds_microseconds_or_nanoseconds(self) -> None:
        for scale in (1, 1e3, 1e6, 1e9):
            self.assertAlmostEqual(cmp.parse_time(T0 * scale) or 0, T0, places=3, msg=scale)
        self.assertEqual(cmp.parse_time(1790000001000000000), 1790000001.0)

    def test_live_trades_with_nanosecond_or_millisecond_times_pair_with_their_twin(self) -> None:
        for scale in (1e9, 1e3, 1e6):
            row = live_row(2, 300)
            row["ts_opened"] = int((T0 + 2) * scale)
            row["ts_closed"] = int((T0 + 300) * scale)
            r = report([row], [bt_row(0, 300)])
            self.assertEqual((r["counts"]["matched"], r["counts"]["only_backtest"]), (1, 0), scale)
            self.assertEqual(r["pairs"][0]["entry_diff_s"], 2.0, scale)
            self.assertFalse(any("after the end" in n for n in r["notes"]), scale)

    def test_a_nanosecond_open_with_a_seconds_close_still_pairs(self) -> None:
        row = live_row(0, 300)
        row["ts_opened"] = int(T0 * 1e9)
        r = report([row], [bt_row(0, 300)])
        self.assertEqual(r["counts"]["matched"], 1)


class TestThePeriodEdges(unittest.TestCase):
    def test_a_live_trade_from_before_the_period_is_left_out_and_said(self) -> None:
        # a deployment of 300 days compares its last 270: a live trade at day 10 is outside the backtest's period
        start = T0 - 270 * 86400
        early = live_row(-290 * 86400, -290 * 86400 + 300)
        late = live_row(0, 300)
        r = cmp.build_report(
            live_rows=[early, late],
            backtest_rows=[bt_row(0, 300)],
            period_start=start,
            period_end=T0 + 3600,
            interval_s=60,
        )
        self.assertEqual(r["counts"]["live"], 1)
        self.assertEqual(r["counts"]["only_live"], 0)
        self.assertEqual(r["totals"]["live"]["trades"], 1)
        self.assertTrue(any("began before the period compared" in n for n in r["notes"]))

    def test_a_trade_a_few_seconds_before_the_start_still_counts(self) -> None:
        r = cmp.build_report(
            live_rows=[live_row(-5, 300)],
            backtest_rows=[bt_row(0, 300)],
            period_start=T0,
            period_end=T0 + 3600,
            interval_s=60,
        )
        self.assertEqual(r["counts"]["matched"], 1)

    def test_a_trade_that_closes_after_the_end_of_a_running_deployment_is_left_out(self) -> None:
        kw = {"period_start": T0 - 60, "period_end": T0 + 3600, "interval_s": 60}
        rows = [live_row(3500, 5000)]
        bts = [bt_row(3500, 3600)]
        kept = cmp.build_report(live_rows=rows, backtest_rows=bts, **kw)
        self.assertEqual(kept["counts"]["matched"], 1)
        dropped = cmp.build_report(
            live_rows=rows, backtest_rows=bts, drop_closing_after_end=True, **kw
        )
        self.assertEqual((dropped["counts"]["live"], dropped["counts"]["matched"]), (0, 0))
        self.assertTrue(any("closed after its end" in n for n in dropped["notes"]))
        self.assertEqual(dropped["counts"]["only_backtest"], 1)


class TestPairingEdgeCases(unittest.TestCase):
    def test_two_live_rows_after_one_backtest_entry_make_one_pair_with_the_nearer(self) -> None:
        r = report(
            [live_row(1, 300, row_id="near"), live_row(3, 300, row_id="far")],
            [bt_row(0, 300)],
            interval_s=None,
        )
        self.assertEqual(r["counts"]["matched"], 1)
        self.assertEqual(r["pairs"][0]["entry_diff_s"], 1.0)
        self.assertEqual((r["counts"]["only_live"], r["counts"]["only_backtest"]), (1, 0))
        self.assertEqual([t["entry_time"] for t in r["only_live"]], [iso(3)])

    def test_one_live_row_between_two_backtest_rows_pairs_with_the_nearer_only(self) -> None:
        r = report([live_row(10, 300)], [bt_row(0, 300), bt_row(22, 300)], interval_s=None)
        self.assertEqual(r["counts"]["matched"], 1)
        self.assertEqual(r["pairs"][0]["entry_time_backtest"], iso(0))
        self.assertEqual([t["entry_time"] for t in r["only_backtest"]], [iso(22)])

    def test_crossing_candidates_take_the_nearest_pair_first(self) -> None:
        # gaps: L1-B1 18, L2-B1 2, L2-B2 18, L1-B2 38 (too far): (L2, B1) first; L1 and B2 stay alone
        r = report(
            [live_row(0, 300), live_row(20, 300)],
            [bt_row(18, 300), bt_row(38, 300)],
            interval_s=None,
        )
        self.assertEqual(
            [(p["entry_time_live"], p["entry_time_backtest"]) for p in r["pairs"]],
            [(iso(20), iso(18))],
        )
        self.assertEqual([t["entry_time"] for t in r["only_live"]], [iso(0)])
        self.assertEqual([t["entry_time"] for t in r["only_backtest"]], [iso(38)])

    def test_no_trade_appears_in_two_pairs(self) -> None:
        live = [live_row(i * 7, 300 + i, row_id=f"l{i}") for i in range(12)]
        bts = [bt_row(i * 5, 300 + i) for i in range(12)]
        r = report(live, bts, interval_s=None)
        self.assertEqual(len({p["entry_time_live"] for p in r["pairs"]}), r["counts"]["matched"])
        self.assertEqual(
            len({p["entry_time_backtest"] for p in r["pairs"]}), r["counts"]["matched"]
        )
        self.assertEqual(r["counts"]["matched"] + r["counts"]["only_live"], 12)
        self.assertEqual(r["counts"]["matched"] + r["counts"]["only_backtest"], 12)

    def test_the_size_limit_is_ten_percent(self) -> None:
        over = report([live_row(0, 300, qty="1")], [bt_row(0, 300, qty=1.11)])
        under = report([live_row(0, 300, qty="1")], [bt_row(0, 300, qty=1.09)])
        self.assertTrue(over["pairs"][0]["sizes_differ"])
        self.assertFalse(under["pairs"][0]["sizes_differ"])


class TestWhatIsMeasured(unittest.TestCase):
    def test_the_entry_is_measured_against_the_reference_and_the_stop_against_the_fill(
        self,
    ) -> None:
        # the backtest filled 2 bp above its reference (100.0 -> 100.02); the live entry is 100.05
        live = live_row(0, 300, entry=100.05, exit_=100.05 * (1 - 0.011))
        bt = bt_row(
            0, 300, entry=100.02, exit_=100.02 * 0.99, entry_ref=100.0, exit_ref=100.02 * 0.99
        )
        kinds = report([live], [bt])["slippage"]["kinds"]
        self.assertAlmostEqual(
            kinds["candle_close"]["mean"], 5.0, places=1
        )  # against the reference 100.0
        self.assertAlmostEqual(
            kinds["stop"]["mean"], 10.0, places=1
        )  # each exit against its own entry FILL

    def test_the_measurement_does_not_depend_on_the_numbers_the_backtest_ran_with(self) -> None:
        results = []
        for entry_bps, stop_bps, target_bps in ((1.0, 5.0, 0.0), (10.0, 20.0, 3.0)):
            live, bts = [], []
            fill = 100.0 * (1 + entry_bps / 1e4)
            for i in range(6):
                t = i * 600
                live.append(live_row(t, t + 100, entry=100.01, exit_=100.01 * (1 - 0.0107)))
                level = fill * 0.99
                bts.append(
                    bt_row(
                        t,
                        t + 100,
                        entry=fill,
                        exit_=level * (1 - stop_bps / 1e4),
                        entry_ref=100.0,
                        exit_ref=level,
                    )
                )
                live.append(
                    live_row(
                        t + 300,
                        t + 400,
                        entry=100.01,
                        exit_=100.01 * 1.0198,
                        reason="take profit (mark 1 s)",
                    )
                )
                tlevel = fill * 1.02
                bts.append(
                    bt_row(
                        t + 300,
                        t + 400,
                        entry=fill,
                        exit_=tlevel * (1 - target_bps / 1e4),
                        entry_ref=100.0,
                        exit_ref=tlevel,
                        reason="take profit (mark 1 s)",
                        exit_kind="target",
                    )
                )
            kinds = report(live, bts)["slippage"]["kinds"]
            results.append(
                {
                    k: (kinds[k]["count"], kinds[k]["mean"])
                    for k in ("candle_close", "stop", "target")
                }
            )
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0]["stop"][0], 6)
        self.assertEqual(results[0]["target"][0], 6)

    def test_a_trailing_stop_gives_no_sample_and_is_counted(self) -> None:
        live = [
            live_row(i * 600, i * 600 + 100, exit_=98.9, reason="trailing stop (mark 1 s)")
            for i in range(6)
        ]
        bts = [
            bt_row(
                i * 600, i * 600 + 100, exit_=98.9, exit_ref=99.0, reason="trailing stop (mark 1 s)"
            )
            for i in range(6)
        ]
        r = report(live, bts)
        stop = r["slippage"]["kinds"]["stop"]
        self.assertEqual(stop["count"], 0)
        self.assertEqual(
            stop["left_out"],
            {
                "trailing": 6,
                "mixed": 0,
                "no_level": 0,
                "no_live_reason": 0,
                "assumed_too_far": 0,
            },
        )
        self.assertTrue(any("trailing stop" in n for n in r["notes"]))
        self.assertEqual(
            r["slippage"]["kinds"]["candle_close"]["count"], 6
        )  # the entries still count

    def test_a_trailing_stop_is_left_out_whatever_entry_slippage_the_backtest_ran_with(
        self,
    ) -> None:
        for entry_bps in (1.0, 10.0):
            fill = 100.0 * (1 + entry_bps / 1e4)
            live = [
                live_row(
                    i * 600,
                    i * 600 + 100,
                    entry=100.0,
                    exit_=99.0,
                    reason="trailing stop (mark 1 s)",
                )
                for i in range(6)
            ]
            bts = [
                bt_row(
                    i * 600,
                    i * 600 + 100,
                    entry=fill,
                    exit_=99.0,
                    entry_ref=100.0,
                    exit_ref=99.0,
                    reason="trailing stop (mark 1 s)",
                )
                for i in range(6)
            ]
            self.assertEqual(report(live, bts)["slippage"]["kinds"]["stop"]["count"], 0)

    def test_a_partial_take_profit_then_a_stop_gives_no_stop_sample(self) -> None:
        live = [live_row(i * 600, i * 600 + 100, exit_=98.9) for i in range(6)]
        bts = [
            bt_row(i * 600, i * 600 + 100, exit_=98.9, exit_ref=99.0, mixed=True) for i in range(6)
        ]
        stop = report(live, bts)["slippage"]["kinds"]["stop"]
        self.assertEqual((stop["count"], stop["left_out"]["mixed"]), (0, 6))

    def test_an_exit_without_a_level_gives_no_sample(self) -> None:
        live = [live_row(i * 600, i * 600 + 100, exit_=98.9) for i in range(6)]
        bts = [
            bt_row(i * 600, i * 600 + 100, exit_=98.9, exit_ref=99.0, level_found=False)
            for i in range(6)
        ]
        stop = report(live, bts)["slippage"]["kinds"]["stop"]
        self.assertEqual((stop["count"], stop["left_out"]["no_level"]), (0, 6))

    def test_a_break_even_stop_is_measured(self) -> None:
        live = [
            live_row(i * 600, i * 600 + 100, exit_=99.9, reason="break-even stop (mark 1 s)")
            for i in range(6)
        ]
        bts = [
            bt_row(
                i * 600,
                i * 600 + 100,
                exit_=100.0,
                exit_ref=100.0,
                reason="break-even stop (mark 1 s)",
            )
            for i in range(6)
        ]
        stop = report(live, bts)["slippage"]["kinds"]["stop"]
        self.assertEqual(stop["count"], 6)
        self.assertAlmostEqual(stop["mean"], 10.0, places=1)

    def test_a_signal_exit_at_a_candle_close_is_a_sample_in_the_exit_direction(self) -> None:
        # a long exit sells: below the reference is worse; a short exit buys: above it is worse
        self.assertAlmostEqual(
            cmp.exit_candle_close_slippage_bps("LONG", 99.99, 100.0), 1.0, places=6
        )
        self.assertAlmostEqual(
            cmp.exit_candle_close_slippage_bps("SHORT", 100.01, 100.0), 1.0, places=6
        )
        self.assertLess(cmp.exit_candle_close_slippage_bps("LONG", 100.01, 100.0), 0)
        long_live = live_row(0, 300, exit_=99.99, reason="reverse")
        long_bt = bt_row(
            0, 300, exit_=99.99, exit_ref=100.0, reason="reverse", exit_kind="candle_close"
        )
        short_live = live_row(600, 900, side="SHORT", exit_=100.01, reason="reverse")
        short_bt = bt_row(
            600,
            900,
            side="SHORT",
            exit_=100.01,
            exit_ref=100.0,
            reason="reverse",
            exit_kind="candle_close",
        )
        kinds = report([long_live, short_live], [long_bt, short_bt])["slippage"]["kinds"]
        self.assertEqual(kinds["candle_close"]["count"], 4)  # two entries and two exits
        self.assertAlmostEqual(kinds["candle_close"]["max"], 1.0, places=2)

    def _signal_pair(self, live_exit_s: float, live_px: float) -> dict:
        live = live_row(0, live_exit_s, exit_=live_px, reason="exit signal")
        bt = bt_row(
            0, 300, exit_=100.0, exit_ref=100.0, reason="exit signal", exit_kind="candle_close"
        )
        return report([live], [bt])

    def test_a_signal_exit_on_another_candle_is_not_a_sample_and_is_counted(self) -> None:
        r = self._signal_pair(
            300 + 60.5, 100.2
        )  # a candle later: the price moved 20 bp, the fill did not
        self.assertFalse(r["pairs"][0]["ended_differently"])
        kinds = r["slippage"]["kinds"]["candle_close"]
        self.assertEqual(kinds["count"], 1)  # the entry only
        self.assertEqual(
            kinds["left_out"],
            {"other_candle": 1, "no_live_reason": 0, "assumed_too_far": 0, "stop_entry": 0},
        )
        self.assertTrue(any("different candle" in n for n in r["notes"]))

    def test_a_signal_exit_one_second_after_is_a_sample_with_the_right_sign(self) -> None:
        r = self._signal_pair(301, 99.99)
        kinds = r["slippage"]["kinds"]["candle_close"]
        self.assertEqual(
            (kinds["count"], kinds["left_out"]),
            (2, {"other_candle": 0, "no_live_reason": 0, "assumed_too_far": 0, "stop_entry": 0}),
        )
        self.assertAlmostEqual(
            kinds["max"], 1.0, places=2
        )  # a long sold 1 bp under the reference: worse
        self.assertFalse(any("different candle" in n for n in r["notes"]))

    def test_stop_exits_keep_the_two_minute_rule(self) -> None:
        live = [live_row(i * 600, i * 600 + 100 + 90, exit_=98.9) for i in range(6)]
        bts = [bt_row(i * 600, i * 600 + 100, exit_=98.9, exit_ref=99.0) for i in range(6)]
        self.assertEqual(report(live, bts)["slippage"]["kinds"]["stop"]["count"], 6)

    def test_the_mean_is_stored_not_the_median(self) -> None:
        pairs = []
        for gap in (1.0, 1.0, 1.0, 1.0, 11.0):
            live = cmp.live_trade(live_row(0, 300, entry=100 * (1 + gap / 1e4)))
            bt = cmp.backtest_trade(bt_row(0, 300))
            assert live is not None and bt is not None
            pairs.append((live, bt, False))
        stats = cmp.measure_slippage(pairs)
        self.assertEqual(stats["kinds"]["candle_close"]["median"], 1.0)
        stored = cmp.numbers_to_store(stats, None)
        assert stored is not None
        self.assertAlmostEqual(stored["candle_close"], 3.0, places=2)


class TestTheTotals(unittest.TestCase):
    def test_both_sides_are_counted_whole_matched_or_not(self) -> None:
        live = [
            live_row(0, 300, entry=100, exit_=101, qty="1"),
            live_row(600, 900, entry=100, exit_=99, qty="1"),
            live_row(1200, 1500, entry=100, exit_=102, qty="1"),
        ]
        bts = [bt_row(0, 300, entry=100, exit_=101), bt_row(5000, 5300, entry=100, exit_=98)]
        totals = report(live, bts)["totals"]
        self.assertEqual(totals["live"]["trades"], 3)
        self.assertEqual(totals["live"]["wins"], 2)
        self.assertAlmostEqual(totals["live"]["win_rate"], 2 / 3)
        self.assertAlmostEqual(totals["live"]["sum_return_pct"], 1.0 - 1.0 + 2.0)
        self.assertAlmostEqual(totals["live"]["net_usdt"], 2.0)
        self.assertEqual(totals["backtest"]["trades"], 2)
        self.assertEqual(totals["backtest"]["wins"], 1)
        self.assertAlmostEqual(totals["backtest"]["net_usdt"], -1.0)

    def test_no_trades_gives_no_win_rate(self) -> None:
        t = cmp.totals_of([])
        self.assertEqual((t["trades"], t["win_rate"], t["net_usdt"]), (0, None, None))


class TestTheExitKindFromTheBacktest(unittest.TestCase):
    """
    Patch D65a: a live exit with no recorded reason takes its kind from the matched backtest exit.
    """

    @staticmethod
    def assumed_case() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        # made-up trades without a reason: six stops (live 7 bp worse than the level) and eight targets (2 bp
        # better), every live exit a few seconds after the backtest's
        live, bts = [], []
        late = [4, 8, 12, 16, 20, 24, 28, 6, 10, 14, 18, 22, 26, 30]
        for i in range(14):
            entry_s = i * 600
            exit_s = entry_s + 300
            if i < 6:
                live_exit = 99.0 - 100.0 * 0.0007  # bp of the entry price
                bt = bt_row(
                    entry_s, exit_s, exit_=99.0, exit_ref=99.0, reason="stop loss (mark 1 s)"
                )
            else:
                live_exit = 102.0 + 100.0 * 0.0002
                bt = bt_row(
                    entry_s,
                    exit_s,
                    exit_=102.0,
                    exit_ref=102.0,
                    reason="take profit (mark 1 s)",
                    exit_kind="target",
                )
            live.append(live_row(entry_s, exit_s + late[i], exit_=live_exit, reason=None))
            bts.append(bt)
        return live, bts

    @staticmethod
    def one(live_late: float, **bt_over: Any) -> dict[str, Any]:
        live = live_row(0, 300 + live_late, exit_=98.9, reason=None)
        bt = bt_row(0, 300, **{"exit_": 99.0, "exit_ref": 99.0, **bt_over})
        return report([live], [bt])

    def test_the_assumed_case_gives_stop_and_target_samples_all_assumed(self) -> None:
        live, bts = self.assumed_case()
        r = report(live, bts)
        kinds = r["slippage"]["kinds"]
        self.assertEqual(r["counts"]["matched"], 14)
        self.assertEqual(r["counts"]["ended_differently"], 0)
        self.assertEqual((kinds["stop"]["count"], kinds["stop"]["assumed"]), (6, 6))
        self.assertEqual((kinds["target"]["count"], kinds["target"]["assumed"]), (8, 8))
        self.assertAlmostEqual(kinds["stop"]["mean"], 7.0, places=2)
        self.assertAlmostEqual(kinds["target"]["mean"], -2.0, places=2)
        self.assertEqual(kinds["candle_close"]["assumed"], 0)
        self.assertEqual(kinds["stop"]["left_out"]["no_live_reason"], 0)
        self.assertTrue(r["slippage"]["can_save"])
        self.assertEqual(r["slippage"]["ready"], ["candle_close", "stop", "target"])
        self.assertTrue(
            any(
                "14 exit(s) had no recorded reason on the live side" in n
                and "taken from the backtest exit at the same time" in n
                for n in r["notes"]
            ),
            r["notes"],
        )
        for row in r["pairs"]:
            self.assertEqual(row["exit_kind_live"], "unknown")
            self.assertTrue(row["exit_kind_live_assumed"])

    def test_the_sixty_second_bound(self) -> None:
        for late, sampled in ((59.0, True), (60.0, True), (61.0, False)):
            r = self.one(late)
            stop = r["slippage"]["kinds"]["stop"]
            self.assertEqual(stop["count"], 1 if sampled else 0, late)
            self.assertEqual(stop["assumed"], 1 if sampled else 0, late)
            self.assertEqual(stop["left_out"]["no_live_reason"], 0 if sampled else 1, late)
            self.assertEqual(r["pairs"][0]["exit_kind_live_assumed"], sampled, late)
            self.assertEqual(r["pairs"][0]["exit_kind_live"], "unknown")
            self.assertFalse(r["pairs"][0]["ended_differently"])
            said = any("more than 60 seconds" in n for n in r["notes"])
            self.assertEqual(said, not sampled, late)

    def test_a_target_too_far_apart_is_counted_under_the_target_kind(self) -> None:
        live = live_row(0, 361, exit_=102.1, reason=None)
        bt = bt_row(0, 300, exit_=102.0, exit_ref=102.0, reason="take profit", exit_kind="target")
        kinds = report([live], [bt])["slippage"]["kinds"]
        self.assertEqual((kinds["target"]["count"], kinds["target"]["assumed"]), (0, 0))
        self.assertEqual(kinds["target"]["left_out"]["no_live_reason"], 1)
        self.assertEqual(kinds["stop"]["left_out"]["no_live_reason"], 0)

    def test_a_known_live_reason_is_never_overridden(self) -> None:
        live = live_row(0, 305, exit_=102.0, reason="take profit (mark 1 s)")
        bt = bt_row(0, 300, exit_=99.0, exit_ref=99.0)  # the backtest stopped out
        r = report([live], [bt])
        row = r["pairs"][0]
        self.assertTrue(row["ended_differently"])
        self.assertEqual(row["exit_kind_live"], "take_profit")
        self.assertFalse(row["exit_kind_live_assumed"])
        for kind in ("stop", "target", "candle_close"):
            self.assertEqual(r["slippage"]["kinds"][kind]["assumed"], 0)
        self.assertEqual(r["slippage"]["kinds"]["stop"]["count"], 0)
        self.assertEqual(r["slippage"]["kinds"]["target"]["count"], 0)

    def test_a_known_live_stop_against_a_backtest_target_is_not_assumed_either(self) -> None:
        live = live_row(0, 305, exit_=98.9, reason="stop loss (mark 1 s)")
        bt = bt_row(0, 300, exit_=102.0, exit_ref=102.0, reason="take profit", exit_kind="target")
        r = report([live], [bt])
        self.assertTrue(r["pairs"][0]["ended_differently"])
        self.assertEqual(r["slippage"]["kinds"]["target"]["count"], 0)
        self.assertEqual(r["slippage"]["kinds"]["stop"]["count"], 0)

    def test_exits_the_measurement_does_not_accept_are_not_assumed(self) -> None:
        cases = {
            "a trailing stop": ({"reason": "trailing stop (mark 1 s)"}, "trailing"),
            "a mixed exit": ({"mixed": True}, "mixed"),
            "an exit without a level": ({"level_found": False}, "no_level"),
            "a gap exit": ({"gap": True}, None),
            "an exit without a reference": ({"exit_ref": None}, None),
        }
        for label, (over, left_key) in cases.items():
            r = self.one(10, **over)
            stop = r["slippage"]["kinds"]["stop"]
            self.assertEqual((stop["count"], stop["assumed"]), (0, 0), label)
            self.assertFalse(r["pairs"][0]["exit_kind_live_assumed"], label)
            self.assertEqual(stop["left_out"]["no_live_reason"], 0, label)
            for key in ("trailing", "mixed", "no_level"):
                self.assertEqual(stop["left_out"][key], 1 if key == left_key else 0, (label, key))
            self.assertFalse(any("no recorded reason" in n for n in r["notes"]), label)

    def test_an_unknown_backtest_exit_gives_nothing_to_take(self) -> None:
        r = self.one(10, reason=None, exit_kind=None)
        kinds = r["slippage"]["kinds"]
        self.assertEqual([kinds[k]["assumed"] for k in kinds], [0, 0, 0])
        self.assertEqual(kinds["stop"]["count"], 0)

    def test_a_strategy_exit_at_a_candle_close_is_taken_on_the_same_candle(self) -> None:
        live = live_row(0, 305, exit_=99.99, reason=None)
        bt = bt_row(0, 300, exit_=99.99, exit_ref=100.0, reason="reverse", exit_kind="candle_close")
        r = report([live], [bt])
        kinds = r["slippage"]["kinds"]["candle_close"]
        self.assertEqual((kinds["count"], kinds["assumed"]), (2, 1))  # the entry and the exit
        self.assertTrue(r["pairs"][0]["exit_kind_live_assumed"])
        # 40 s later is another candle (the entry tolerance is 30 s): no sample, and not counted as assumed
        r = report([live_row(0, 340, exit_=99.99, reason=None)], [bt])
        kinds = r["slippage"]["kinds"]["candle_close"]
        self.assertEqual((kinds["count"], kinds["assumed"]), (1, 0))
        self.assertEqual(
            kinds["left_out"],
            {"other_candle": 1, "no_live_reason": 0, "assumed_too_far": 0, "stop_entry": 0},
        )
        self.assertFalse(r["pairs"][0]["exit_kind_live_assumed"])
        # 61 s later: too far apart to take the kind
        r = report([live_row(0, 361, exit_=99.99, reason=None)], [bt])
        kinds = r["slippage"]["kinds"]["candle_close"]
        self.assertEqual(
            kinds["left_out"],
            {"other_candle": 0, "no_live_reason": 1, "assumed_too_far": 0, "stop_entry": 0},
        )

    def test_a_signal_exit_ten_seconds_late_on_five_second_candles_is_another_candle(self) -> None:
        # the entry tolerance on 5-second candles is 2.5 s: build_report must hand it to measure_slippage
        live = live_row(0, 310, exit_=100.2, reason="exit signal")
        bt = bt_row(
            0, 300, exit_=100.0, exit_ref=100.0, reason="exit signal", exit_kind="candle_close"
        )
        r = report([live], [bt], interval_s=5.0)
        self.assertEqual(r["tolerance"]["entry_s"], 2.5)
        kinds = r["slippage"]["kinds"]["candle_close"]
        self.assertEqual(kinds["count"], 1)  # the entry only
        self.assertEqual(kinds["left_out"]["other_candle"], 1)
        self.assertTrue(any("different candle" in n for n in r["notes"]))

    def test_assumed_samples_count_toward_the_minimum_and_are_in_what_is_stored(self) -> None:
        live, bts = self.assumed_case()
        stats = report(live, bts)["slippage"]
        stored = cmp.numbers_to_store(stats, None)
        assert stored is not None
        self.assertEqual(stored["assumed"], {"candle_close": 0, "stop": 6, "target": 8})
        self.assertEqual(stored["measured_kinds"], ["candle_close", "stop", "target"])
        self.assertAlmostEqual(stored["stop"], 7.0, places=2)
        self.assertEqual(stored["target"], 0.0)  # a negative number is stored as 0
        # four assumed samples are not enough
        fewer = report(live[:4], bts[:4])["slippage"]
        self.assertEqual(fewer["kinds"]["stop"]["count"], 4)
        self.assertIsNone(cmp.numbers_to_store(fewer, None))
        self.assertFalse(fewer["can_save"])


class TestTheAssumedExitPriceBound(unittest.TestCase):
    """
    Patch D69: a live exit with no recorded reason takes its kind from the backtest exit only when its price is at most
    `ASSUMED_EXIT_MAX_BP` (25) basis points from the backtest's reference for that exit.
    """

    @staticmethod
    def one(live_exit: float, kind: str = "stop", late: float = 10.0, **live_over: Any):
        reason = {"stop": "stop loss (mark 1 s)", "target": "take profit (mark 1 s)"}.get(
            kind, "reverse"
        )
        live = live_row(0, 300 + late, exit_=live_exit, **{"reason": None, **live_over})
        bt = bt_row(0, 300, exit_=100.0, exit_ref=100.0, reason=reason, exit_kind=kind)
        return report([live], [bt])

    def test_the_constant_is_25_basis_points(self) -> None:
        self.assertEqual(cmp.ASSUMED_EXIT_MAX_BP, 25.0)

    def test_exactly_25_bp_is_in_and_just_above_is_out_on_both_sides_of_the_level(self) -> None:
        for kind in ("stop", "target"):
            for px, inside in (
                (100.25, True),
                (99.75, True),
                (100.2501, False),
                (99.7499, False),
                (100.0, True),
            ):
                r = self.one(px, kind)
                stats = r["slippage"]["kinds"][kind]
                label = (kind, px)
                self.assertEqual(
                    (stats["count"], stats["assumed"]), (1, 1) if inside else (0, 0), label
                )
                self.assertEqual(stats["left_out"]["assumed_too_far"], 0 if inside else 1, label)
                self.assertEqual(stats["left_out"]["no_live_reason"], 0, label)
                self.assertEqual(r["pairs"][0]["exit_kind_live_assumed"], inside, label)
                self.assertEqual(r["pairs"][0]["exit_kind_live"], "unknown", label)

    def test_a_strategy_exit_at_a_candle_close_has_its_own_count(self) -> None:
        for px, inside in ((100.25, True), (100.2501, False)):
            r = self.one(px, "candle_close", late=5.0)
            stats = r["slippage"]["kinds"]["candle_close"]
            self.assertEqual(stats["assumed"], 1 if inside else 0, px)
            self.assertEqual(stats["left_out"]["assumed_too_far"], 0 if inside else 1, px)
            self.assertEqual(stats["left_out"]["other_candle"], 0, px)
            for kind in ("stop", "target"):
                self.assertEqual(r["slippage"]["kinds"][kind]["left_out"]["assumed_too_far"], 0)

    def test_too_late_in_time_is_still_the_old_count_and_the_time_check_comes_first(self) -> None:
        r = self.one(105.0, "stop", late=61.0)  # too late AND too far
        stats = r["slippage"]["kinds"]["stop"]["left_out"]
        self.assertEqual((stats["no_live_reason"], stats["assumed_too_far"]), (1, 0))

    def test_a_known_live_reason_is_never_held_to_the_bound(self) -> None:
        r = self.one(100.6, "stop", reason="stop loss (mark 1 s)")  # 60 bp from the level
        stats = r["slippage"]["kinds"]["stop"]
        self.assertEqual((stats["count"], stats["assumed"]), (1, 0))
        self.assertEqual(stats["left_out"]["assumed_too_far"], 0)
        self.assertFalse(r["pairs"][0]["exit_kind_live_assumed"])

    def test_the_bound_is_measured_from_the_backtests_reference_not_from_its_fill(self) -> None:
        # the backtest filled at 100.0 but priced the exit from 99.0 (a stop level, before its slippage): a live exit
        # at 99.1 is 10 bp from the reference (in) and 90 bp from the fill; one at 100.0 is the reverse
        for live_px, inside in ((99.1, True), (99.25 + 0.0001, False), (100.0, False)):
            live = live_row(0, 310, exit_=live_px, reason=None)
            bt = bt_row(0, 300, exit_=100.0, exit_ref=99.0, exit_kind="stop")
            stats = report([live], [bt])["slippage"]["kinds"]["stop"]
            self.assertEqual(
                (stats["assumed"], stats["left_out"]["assumed_too_far"]),
                (int(inside), int(not inside)),
                live_px,
            )

    def test_the_report_says_how_many_were_left_out_for_their_price(self) -> None:
        live = [live_row(i * 600, i * 600 + 310, exit_=100.5, reason=None) for i in range(3)]
        bts = [
            bt_row(i * 600, i * 600 + 300, exit_=100.0, exit_ref=100.0, exit_kind="stop")
            for i in range(3)
        ]
        r = report(live, bts)
        self.assertEqual(r["slippage"]["kinds"]["stop"]["left_out"]["assumed_too_far"], 3)
        self.assertTrue(
            any(
                "3 exit(s) had no recorded reason on the live side and filled more than 25 basis points"
                in n
                for n in r["notes"]
            ),
            r["notes"],
        )
        self.assertFalse(any("kind was taken from the backtest exit" in n for n in r["notes"]))
        self.assertFalse(any("more than 60 seconds" in n for n in r["notes"]))

    def test_no_note_when_nothing_was_too_far(self) -> None:
        r = self.one(100.1)
        self.assertFalse(any("basis points from the price" in n for n in r["notes"]))


class TestALimitLabelIsNoSampleOfAnotherKind(unittest.TestCase):
    """
    Patch D69: the backtester labels an entry or an exit made by a resting limit order `limit`. It is no
    candle-close, stop or target sample, and the results for every other trade are exactly what they were.
    """

    @staticmethod
    def mixed(entry_kind: str | None, exit_kind: str | None) -> dict[str, Any]:
        live = [
            live_row(0, 300, exit_=99.0, reason="stop loss (mark 1 s)"),
            live_row(600, 900, exit_=102.0, reason="take profit (mark 1 s)"),
            live_row(1200, 1500, exit_=100.4, reason=None),
        ]
        bts = [
            bt_row(0, 300, exit_=99.0, exit_ref=99.0),
            bt_row(
                600,
                900,
                exit_=102.0,
                exit_ref=102.0,
                reason="take profit (mark 1 s)",
                exit_kind="target",
            ),
            # the limit trade: its own kinds are what is varied
            bt_row(
                1200,
                1500,
                exit_=100.0,
                exit_ref=100.0,
                reason=None,
                entry_kind=entry_kind,
                exit_kind=exit_kind,
            ),
        ]
        return report(live, bts)

    def test_a_limit_entry_or_exit_gives_the_same_report_as_a_label_that_was_null(self) -> None:
        before = self.mixed(None, None)
        for entry_kind, exit_kind in (("limit", None), (None, "limit"), ("limit", "limit")):
            after = self.mixed(entry_kind, exit_kind)
            self.assertEqual(after, before, (entry_kind, exit_kind))
        kinds = before["slippage"]["kinds"]
        self.assertEqual((kinds["stop"]["count"], kinds["target"]["count"]), (1, 1))
        self.assertEqual(kinds["candle_close"]["count"], 2)  # the two market entries only
        self.assertEqual(kinds["candle_close"]["left_out"]["stop_entry"], 0)

    def test_a_limit_exit_is_never_assumed_to_be_a_stop_target_or_signal(self) -> None:
        r = self.mixed("limit", "limit")
        row = next(p for p in r["pairs"] if p["entry_time_live"].endswith("10:20:00Z"))
        self.assertEqual(row["exit_kind_live"], "unknown")
        self.assertFalse(row["exit_kind_live_assumed"])
        self.assertEqual(r["slippage"]["kinds"]["stop"]["assumed"], 0)
        self.assertEqual(r["slippage"]["kinds"]["candle_close"]["assumed"], 0)

    def test_a_limit_exit_that_ended_as_a_strategy_exit_is_not_assumed_either(self) -> None:
        live = [live_row(0, 305, exit_=100.0, reason=None)]
        kinds = {}
        for exit_kind in ("candle_close", "limit", None):
            bt = bt_row(0, 300, exit_=100.0, exit_ref=100.0, reason="reverse", exit_kind=exit_kind)
            r = report(live, [bt])
            kinds[exit_kind] = r["slippage"]["kinds"]["candle_close"]
            self.assertEqual(r["pairs"][0]["exit_kind_live_assumed"], exit_kind == "candle_close")
        self.assertEqual(kinds["candle_close"]["assumed"], 1)
        self.assertEqual(kinds["limit"], kinds[None])  # exactly what a label that was null gives
        self.assertEqual(kinds["limit"]["assumed"], 0)

    def test_the_old_labels_still_make_samples(self) -> None:
        live = [live_row(0, 305, exit_=100.2, reason=None)]
        for exit_kind, reason in (
            ("stop", "stop loss (mark 1 s)"),
            ("target", "take profit (mark 1 s)"),
        ):
            label = exit_kind
            bt = bt_row(0, 300, exit_=100.0, exit_ref=100.0, exit_kind=exit_kind, reason=reason)
            self.assertEqual(report(live, [bt])["slippage"]["kinds"][label]["assumed"], 1)
        bt = bt_row(0, 300, exit_=100.0, exit_ref=100.0, reason="reverse", exit_kind="candle_close")
        self.assertEqual(report(live, [bt])["slippage"]["kinds"]["candle_close"]["assumed"], 1)


if __name__ == "__main__":
    unittest.main()
