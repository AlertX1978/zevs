"""
Patch 2.5: the Volume Profile POC block through the real BacktestEngine.

* Golden strategies (rolling POC, day session VAH/VAL, distance to the POC through a Calculus
  condition, previous-week levels on hourly bars): the profile the generated strategy computes on
  EVERY bar (recorded from the real engine run) must equal `vp_oracle.Oracle`, an independent
  re-implementation, and the trades must equal the trades the oracle's signals predict.
* Precise mode: trade ticks fed to a BacktestEngine (a unit-test device: the platform refuses
  backtests of this mode) give the exact volume at each price, equal to the oracle's.
"""

from __future__ import annotations

import random
import time
import unittest
from typing import Any

from platform_worker import fixtures, runner
from platform_worker.results import iso
from platform_worker.sandbox import load_strategy_module

from .test_golden_backtests import BAR_COUNT, GOLDEN, Oracle, digest, run_golden
from .vp_oracle import Oracle as ProfileOracle


def rows(bars: list[Any]) -> list[tuple[int, float, float, float, float]]:
    return [
        (int(b.ts_event), float(b.high), float(b.low), float(b.close), float(b.volume))
        for b in bars
    ]


def run_module(
    name: str,
    bars: list[Any],
    instrument: Any,
    trades: list[Any] | None = None,
    history: list[Any] | None = None,
):
    """
    Run a golden module through the engine. Returns (result, strategy, calls) where `calls` holds
    `(result, previous)` of the profile for every processed bar. `history` bars are handed to
    `on_historical_bars` at start (what the live warm-up request does).
    """
    module = load_strategy_module((GOLDEN / f"{name}.py").read_text())
    cls = module._VolumeProfile
    original = cls.result
    calls: list[tuple[Any, Any]] = []

    def recording(self: Any, close: float) -> Any:
        got = original(self, close)
        calls.append((got, self.prev))
        return got

    cls.result = recording
    job = {
        "job_id": f"vp-{name}",
        "instrument_id": str(instrument.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": 10000,
        "options": {},
    }
    engine = runner.build_engine(instrument, bars, job)
    try:
        if trades:
            engine.add_data(trades)
        if history:

            class Warm(module.GraphStrategy):
                def on_start(self) -> None:
                    super().on_start()
                    self.on_historical_bars(history)

            strategy = Warm(
                module.GraphStrategyConfig(
                    instrument_id=str(instrument.id),
                    bar_type=job["bar_type"],
                    close_positions_on_stop=True,
                )
            )
        else:
            strategy = module.create_strategy(
                str(instrument.id), job["bar_type"], {"close_positions_on_stop": True}
            )
        engine.add_strategy(strategy)
        engine.run()
        result = runner.collect_result(engine, instrument, bars, job, time.time(), strategy)
    finally:
        engine.dispose()
    return result, strategy, calls


def crosses_above(a: list, b: list) -> list:
    return Oracle.crosses(a, b)


def crosses_below(a: list, b: list) -> list:
    return Oracle.crosses(b, a)  # crosses_below(a, b) is crosses_above(b, a)


class VpGoldenCase(unittest.TestCase):
    def setUp(self) -> None:
        self.instrument = fixtures.make_instrument()

    def expected_trades(self, bars: list[Any], buy: list, sell: list) -> list[tuple]:
        plain = Oracle(bars)
        return [
            (s, iso(a), round(p, 2), iso(b), round(q, 2))
            for s, a, p, b, q in plain.entries(buy, sell, 0)
        ]

    @staticmethod
    def actual_trades(result: dict) -> list[tuple]:
        return [
            (t["side"], t["entry_time"], t["entry_price"], t["exit_time"], t["exit_price"])
            for t in result["trades"]
        ]

    def profile_series(self, bars: list[Any], **kw: Any) -> list[tuple[Any, Any]]:
        oracle = ProfileOracle(**kw)
        out = []
        for ts, high, low, close, volume in rows(bars):
            oracle.feed_bar(ts, high, low, close, volume)
            out.append((oracle.result(close), oracle.previous()))
        return out


class TestGoldens(VpGoldenCase):
    def check(self, name: str, bars: list[Any], oracle_kw: dict[str, Any], pick: Any):
        result, _strategy, calls = run_module(name, bars, self.instrument)
        self.assertEqual(result["status"], "completed")
        want = self.profile_series(bars, **oracle_kw)
        self.assertEqual(len(calls), len(bars))
        self.assertEqual(calls, want)  # the profile on every bar, exactly
        buy, sell = pick(want, rows(bars))
        expected = self.expected_trades(bars, buy, sell)
        self.assertGreater(len(expected), 3, name)
        self.assertEqual(self.actual_trades(result), expected)
        return result, calls

    def test_rolling_poc_crosses(self) -> None:
        bars = fixtures.make_bars(self.instrument, BAR_COUNT)

        def pick(series, data):
            close = [r[3] for r in data]
            poc = [s[0][0] if s[0] else None for s in series]
            return crosses_above(close, poc), crosses_below(close, poc)

        result, calls = self.check(
            "vp_rolling",
            bars,
            {"mode": "rolling", "bin_ticks": 20, "window": 60, "va_pct": 70.0},
            pick,
        )
        self.assertEqual(sum(1 for c in calls if c[0] is None), 59)  # warm-up: the first 59 bars
        self.assertGreater(result["summary"]["trades"], 20)
        print("vp_rolling trades:", result["summary"]["trades"])

    def test_day_session_value_area_breakouts(self) -> None:
        bars = fixtures.make_bars(self.instrument, BAR_COUNT)

        def pick(series, data):
            close = [r[3] for r in data]
            vah = [s[0][1] if s[0] else None for s in series]
            val = [s[0][2] if s[0] else None for s in series]
            return crosses_above(close, vah), crosses_below(close, val)

        _result, calls = self.check(
            "vp_session",
            bars,
            {"mode": "session", "session": "day", "bin_ticks": 30, "va_pct": 68.27},
            pick,
        )
        # the fixture runs from 2025-10-09 08:53 to 10-11 02:33: the 1st day is partial, the 2nd is
        # complete and becomes "previous" at 10-11 00:00
        self.assertEqual(next(i for i, c in enumerate(calls) if c[1] is not None), 2347)
        self.assertIsNotNone(calls[-1][1])

    def test_distance_to_the_poc_through_calculus(self) -> None:
        bars = fixtures.make_bars(self.instrument, BAR_COUNT)

        def pick(series, data):
            buy, sell = [], []
            for s, r in zip(series, data, strict=True):
                if s[0] is None or s[0][0] <= 0.0:
                    buy.append(None)
                    sell.append(None)
                    continue
                dist = (r[3] - s[0][0]) / s[0][0] * 100.0
                buy.append(dist < -0.05)
                sell.append(dist > 0.05)
            return buy, sell

        self.check(
            "vp_dist",
            bars,
            {"mode": "session", "session": "day", "bin_ticks": 10, "va_pct": 70.0},
            pick,
        )

    def test_previous_week_levels_on_hourly_bars(self) -> None:
        bars = fixtures.make_bars(self.instrument, BAR_COUNT, interval="1-HOUR")

        def pick(series, data):
            close = [r[3] for r in data]
            vah = [s[1][1] if s[1] else None for s in series]
            val = [s[1][2] if s[1] else None for s in series]
            return crosses_above(close, vah), crosses_below(close, val)

        _result, calls = self.check(
            "vp_week_1h",
            bars,
            {
                "mode": "session",
                "session": "week",
                "bin_ticks": 100,
                "va_pct": 70.0,
                "interval_s": 3600,
            },
            pick,
        )
        first = next(i for i, c in enumerate(calls) if c[1] is not None)
        # 2025-10-09 08:53 (Thu) starts a partial week; the week of Mon 10-13 is the first complete
        # one and becomes "previous" with the first bar that opens after Mon 10-20 00:00 (bar 256)
        self.assertEqual(first, 256)

    def test_history_bars_warm_the_profile_without_trading(self) -> None:
        # the live start requests history and hands it to on_historical_bars: the profile must be
        # built from it exactly as from live bars, and no order may be placed for a history bar
        bars = fixtures.make_bars(self.instrument, 500)
        history, live = bars[:200], bars[200:]
        result, _strategy, calls = run_module("vp_rolling", live, self.instrument, history=history)
        self.assertEqual(result["status"], "completed")
        want = self.profile_series(bars, mode="rolling", bin_ticks=20, window=60, va_pct=70.0)
        self.assertEqual(calls, want)  # 200 history bars + 300 live bars, in order
        data = rows(bars)
        close = [r[3] for r in data]
        poc = [s[0][0] if s[0] else None for s in want]
        plain = Oracle(bars)
        expected = [
            (s, iso(a), round(p, 2), iso(b), round(q, 2))
            for s, a, p, b, q in plain.entries(
                crosses_above(close, poc), crosses_below(close, poc), 200
            )
        ]
        self.assertGreater(len(expected), 2)
        self.assertEqual(self.actual_trades(result), expected)
        first_live = iso(int(live[0].ts_event))
        self.assertTrue(all(t["entry_time"] >= first_live for t in result["trades"]))

    def test_a_backtest_on_another_interval_cuts_sessions_by_that_interval(self) -> None:
        # compiled for 1-MINUTE, run on 5-MINUTE bars: the profile must use the interval of the bar
        # type it runs on (set in on_start), not the compiled one
        bars = fixtures.make_bars(self.instrument, 2500, interval="5-MINUTE")

        def pick(series, data):
            close = [r[3] for r in data]
            vah = [s[0][1] if s[0] else None for s in series]
            val = [s[0][2] if s[0] else None for s in series]
            return crosses_above(close, vah), crosses_below(close, val)

        _result, calls = self.check(
            "vp_session",
            bars,
            {
                "mode": "session",
                "session": "day",
                "bin_ticks": 30,
                "va_pct": 68.27,
                "interval_s": 300,
            },
            pick,
        )
        self.assertTrue(any(c[1] is not None for c in calls))

    def test_a_restart_with_the_requested_history_has_the_previous_session(self) -> None:
        # the live start requests WARMUP_BARS + 5 bars; when a previous-session output is used the
        # warm-up is two sessions, so the previous one is complete in the history at ANY time of day
        module = load_strategy_module((GOLDEN / "vp_week_1h.py").read_text())
        wanted = module.WARMUP_BARS + 5
        self.assertGreaterEqual(module.WARMUP_BARS, 2 * 168)  # +1 for the crossing
        bars = fixtures.make_bars(self.instrument, 2500, interval="1-HOUR")
        for end in (900, 937, 1005, 1100, 1530):  # different weekdays and hours
            history, live = bars[end - wanted : end], bars[end : end + 3]
            _result, _strategy, calls = run_module(
                "vp_week_1h", live, self.instrument, history=history
            )
            want = self.profile_series(
                bars[end - wanted : end + 3],
                mode="session",
                session="week",
                bin_ticks=100,
                va_pct=70.0,
                interval_s=3600,
            )
            self.assertEqual(calls, want)
            self.assertIsNotNone(calls[wanted - 1][1], end)  # previous available after the history

    def test_runs_are_deterministic(self) -> None:
        a, b = run_golden("vp_rolling"), run_golden("vp_rolling")
        self.assertEqual(digest(a), digest(b))
        self.assertEqual(a["equity"], b["equity"])


def make_trades(instrument: Any, bars: list[Any], per_bar: int = 6, seed: int = 3) -> list[Any]:
    from nautilus_trader.model import AggressorSide, Price, Quantity, TradeId, TradeTick

    rng = random.Random(seed)
    out = []
    for b in bars:
        close_ns = int(b.ts_event)
        lo_k, hi_k = round(float(b.low) / 0.1), round(float(b.high) / 0.1)
        for j in range(per_bar):
            k = rng.randint(lo_k, hi_k)
            ts = close_ns - (per_bar - j) * 4_000_000_000 + rng.randint(0, 3_000_000_000)
            size = rng.choice((0.001, 0.002, 0.005, 0.01, 0.25))
            out.append(
                TradeTick(
                    instrument.id,
                    Price(round(k * 0.1, 1), 2),
                    Quantity(size, 3),
                    AggressorSide.BUY,
                    TradeId(f"T{len(out)}"),
                    ts,
                    ts,
                )
            )
    return out


class TestPreciseThroughTheEngine(VpGoldenCase):
    def run_precise(self, count: int = 700):
        bars = fixtures.make_bars(self.instrument, count, interval="5-MINUTE")
        trades = make_trades(self.instrument, bars)
        return bars, trades, *run_module("vp_precise", bars, self.instrument, trades)

    def test_the_profile_is_the_exact_volume_at_each_price(self) -> None:
        bars, trades, result, strategy, calls = self.run_precise()
        self.assertEqual(result["status"], "completed")
        oracle = ProfileOracle(mode="precise", bin_ticks=10, session="day", va_pct=70.0)
        seen = 0
        want = []
        pending = sorted(trades, key=lambda t: int(t.ts_event))
        for ts, _high, _low, close, _volume in rows(bars):
            while seen < len(pending) and int(pending[seen].ts_event) < ts:
                t = pending[seen]
                oracle.feed_trade(int(t.ts_event), float(t.price), float(t.size))
                seen += 1
            want.append((oracle.result(close), oracle.previous()))
        self.assertEqual(calls, want)
        self.assertIsNotNone(want[-1][1])  # a complete earlier session was seen
        self.assertGreater(sum(1 for c in calls if c[0] is not None), len(bars) - 2)
        # the strategy's own profile holds the volume of every trade of the current session
        profile = strategy._vp3
        self.assertEqual(profile.mode, 2)
        self.assertEqual(sum(profile.profile.values()), profile.total)

    def test_trades_equal_oracle_signals(self) -> None:
        bars, _trades, result, _strategy, calls = self.run_precise()
        data = rows(bars)
        close = [r[3] for r in data]
        poc = [c[0][0] if c[0] else None for c in calls]
        val = [c[0][2] if c[0] else None for c in calls]
        expected = self.expected_trades(bars, crosses_above(close, poc), crosses_below(close, val))
        self.assertGreater(len(expected), 2)
        self.assertEqual(self.actual_trades(result), expected)

    def test_without_trade_data_the_precise_block_just_has_no_value(self) -> None:
        bars = fixtures.make_bars(self.instrument, 300)
        result, _strategy, calls = run_module("vp_precise", bars, self.instrument)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(all(c == (None, None) for c in calls))
        self.assertEqual(result["trades"], [])


if __name__ == "__main__":
    unittest.main()
