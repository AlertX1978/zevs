"""
Golden backtests: the compiled strategy snapshots (golden/<name>.py, produced by the compiler's
snapshot test) are run through the real NautilusTrader BacktestEngine on deterministic fixture
bars and must reproduce the recorded trades exactly.

Regenerate the expectations after an intentional change with `UPDATE_GOLDEN=1`.
"""

from __future__ import annotations

import json
import math
import os
import unittest
from pathlib import Path
from typing import Any

from platform_worker import fixtures, runner

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
NAMES = (
    "ema_cross",
    "rsi_reversion",
    "macd_bollinger",
    "log_only",
    "kitchen_sink",
    "capped_exits",
    "double_buy",
    # Patch 2.1/2.2: variables and Calculus (hand-checked against an independent oracle below)
    "calc_spread",
    "input_params",
    "state_vars",
    "calc_builtins",
    "kitchen_vars",
    # Patch 2.3: armed trailing exit (checked order by order against an oracle in test_trailing_exit)
    "trail_profit",
    "trail_level",
    "trail_condition",
    "trail_variable",
    "trail_tighten",
    "trail_atr",
    "trail_with_stops",
    "trail_partial",
    # Patch 2.5: volume profile POC (the profile on every bar and the trades are checked against
    # an independent oracle in test_volume_profile_backtest; vp_precise is live only: snapshot only)
    "vp_rolling",
    "vp_session",
    "vp_dist",
    # Patch 2.4d-1: multi-timeframe Bars (trades and the per-bar values are checked against an
    # independent oracle in test_multi_timeframe; mtf_seconds_minute needs INTERNAL second candles:
    # snapshot + oracle test only)
    "mtf_trend_filter",
    "mtf_slow_trigger",
)
BAR_COUNT = 2500
# Patch 2.7: the bar-close exits (what a live strategy falls back to when no mark price arrives, and
# what Patch 2.3 did): the exit-in-progress machinery tests run with the level orders switched off
BAR_EXITS = {"level_exits": False}


def run_golden(name: str, *, options: dict[str, Any] | None = None, **job_extra: Any) -> dict:
    code = (GOLDEN / f"{name}.py").read_text()
    instrument = fixtures.make_instrument()
    bars = fixtures.make_bars(instrument, BAR_COUNT)
    job = {
        "job_id": f"golden-{name}",
        "code": code,
        "instrument_id": str(instrument.id),
        "bar_type": str(bars[0].bar_type),
        "starting_balance": 10000,
        # Patch 2.7: the goldens run as a compiled strategy does in a backtest (exits at the level)
        "options": {"level_exits": True, **(options or {})},
        **job_extra,
    }
    return runner.execute(job, lambda phase, frac: None, instrument=instrument, bars=bars)


def digest(result: dict) -> dict:
    s = result["summary"]
    return {
        "summary": {
            k: (round(v, 6) if isinstance(v, float) else v)
            for k, v in s.items()
            if k not in ("open_position", "ratio_method")
        },
        "trades": [
            [
                t["side"],
                t["qty"],
                t["entry_time"],
                t["entry_price"],
                t["exit_time"],
                t["exit_price"],
                round(t["pnl"], 6),
            ]
            for t in result["trades"]
        ],
        "orders": len(result["orders"]),
        "markers": len(result["markers"]),
    }


def order_key(order: dict) -> tuple[str, int]:
    return order["time"], int(order["id"].rsplit("-", 1)[1])


def exit_metrics(result: dict) -> dict:
    """
    Replay the orders (they all fill at submission in the backtest) and measure exit behaviour:
    max |net|, bursts of >= 5 reduce-only orders in one bar, and entries on the position's own
    side after its first reduce-only order and before it is flat again.
    """
    net = 0.0
    max_net = 0.0
    exiting = False
    same_side_during_exit = 0
    reduce_per_time: dict[str, int] = {}
    for o in sorted(result["orders"], key=order_key):
        if o["status"] != "FILLED":
            continue
        signed = o["filled_qty"] if o["side"] == "BUY" else -o["filled_qty"]
        if o["reduce_only"]:
            exiting = True
            reduce_per_time[o["time"]] = reduce_per_time.get(o["time"], 0) + 1
        elif exiting and net != 0 and (net > 0) == (signed > 0):
            same_side_during_exit += 1
        net = round(net + signed, 9)
        max_net = max(max_net, abs(net))
        if abs(net) < 1e-12:
            exiting = False
            net = 0.0
    bursts = sum(1 for n in reduce_per_time.values() if n >= 5)
    return {"max_net": max_net, "bursts": bursts, "same_side_during_exit": same_side_during_exit}


SLOW_EXIT = """

class _Slow(GraphStrategy):
    def _close(self, reason, price, limit=1):
        return super()._close(reason, price, 1 if limit is not None else None)


def create_strategy(instrument_id, bar_type, options):
    allowed = ("max_order_notional", "max_position_qty", "enable_orders", "close_positions_on_stop")
    kwargs = {k: options[k] for k in allowed if k in options}
    return _Slow(GraphStrategyConfig(instrument_id=instrument_id, bar_type=bar_type, **kwargs))
"""

MID_RUN_FLATTEN = """

class _MidRun(GraphStrategy):
    def on_bar(self, bar):
        if self._bar_count == FLATTEN_AT:
            self._flatten_only = True
        super().on_bar(bar)


def create_strategy(instrument_id, bar_type, options):
    allowed = ("max_order_notional", "max_position_qty", "enable_orders", "close_positions_on_stop")
    kwargs = {k: options[k] for k in allowed if k in options}
    return _MidRun(GraphStrategyConfig(instrument_id=instrument_id, bar_type=bar_type, **kwargs))
"""


class TestGoldenBacktests(unittest.TestCase):
    def test_goldens_match(self) -> None:
        update = os.environ.get("UPDATE_GOLDEN") == "1"
        for name in NAMES:
            with self.subTest(graph=name):
                result = run_golden(name)
                self.assertEqual(result["status"], "completed")
                actual = digest(result)
                path = GOLDEN / f"{name}.expected.json"
                if update:
                    path.write_text(json.dumps(actual, indent=1) + "\n")
                self.assertTrue(path.exists(), f"missing {path}")
                self.assertEqual(json.loads(path.read_text()), json.loads(json.dumps(actual)))

    def test_second_candle_golden(self) -> None:
        """
        Patch 1.1b: the 5-second golden runs over INTERNAL 5-second bars (as the catalog stores
        them). The engine gets them as EXTERNAL; the result still names the stored series, every
        bar is processed, and the trades equal those of the same bars labelled EXTERNAL.
        """
        update = os.environ.get("UPDATE_GOLDEN") == "1"
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, BAR_COUNT, interval="5-SECOND", source="INTERNAL")
        self.assertTrue(str(bars[0].bar_type).endswith("-5-SECOND-LAST-INTERNAL"))
        code = (GOLDEN / "ema_cross_5s.py").read_text()
        self.assertIn("-5-SECOND-LAST-INTERNAL", code)
        job = {
            "job_id": "golden-ema_cross_5s",
            "code": code,
            "instrument_id": str(instrument.id),
            "bar_type": str(bars[0].bar_type),
            "starting_balance": 10000,
            "options": {},
        }
        result = runner.execute(job, lambda phase, frac: None, instrument=instrument, bars=bars)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["summary"]["bars"], BAR_COUNT)
        self.assertTrue(result["meta"]["bar_type"].endswith("-5-SECOND-LAST-INTERNAL"))
        self.assertGreater(result["summary"]["trades"], 3)
        actual = digest(result)
        path = GOLDEN / "ema_cross_5s.expected.json"
        if update:
            path.write_text(json.dumps(actual, indent=1) + "\n")
        self.assertEqual(json.loads(path.read_text()), json.loads(json.dumps(actual)))
        external = fixtures.make_bars(instrument, BAR_COUNT, interval="5-SECOND")
        same = runner.execute(
            {**job, "bar_type": str(external[0].bar_type)},
            lambda phase, frac: None,
            instrument=instrument,
            bars=external,
        )
        self.assertEqual(digest(same), actual)

    def test_second_candle_strategy_drops_its_first_bar(self) -> None:
        """
        Patch 1.1b: the first candle after a start may miss trades from before the subscription, so a
        second-candle module does not process it (a minute module processes every bar).
        """
        from platform_worker.sandbox import load_strategy_module

        instrument = fixtures.make_instrument()
        counts = {}
        for name, interval, source in (
            ("ema_cross_5s", "5-SECOND", "INTERNAL"),
            ("ema_cross", "1-MINUTE", "EXTERNAL"),
        ):
            bars = fixtures.make_bars(instrument, 300, interval=interval, source=source)
            engine_bars, bar_type = runner.as_external(bars)
            job = {"instrument_id": str(instrument.id), "starting_balance": 10000}
            engine = runner.build_engine(instrument, engine_bars, job)
            module = load_strategy_module((GOLDEN / f"{name}.py").read_text())
            strategy = module.create_strategy(
                str(instrument.id), bar_type or str(bars[0].bar_type), {}
            )
            engine.add_strategy(strategy)
            engine.run()
            counts[name] = strategy._bar_count
            engine.dispose()
        self.assertEqual(counts, {"ema_cross_5s": 299, "ema_cross": 300})

    def test_as_external_relabels_internal_bars_only(self) -> None:
        instrument = fixtures.make_instrument()
        minute = fixtures.make_bars(instrument, 5)
        self.assertEqual(runner.as_external(minute), (minute, None))
        seconds = fixtures.make_bars(instrument, 5, interval="5-SECOND", source="INTERNAL")
        converted, bar_type = runner.as_external(seconds)
        self.assertEqual(bar_type, f"{instrument.id}-5-SECOND-LAST-EXTERNAL")
        self.assertEqual([str(b.bar_type) for b in converted], [bar_type] * 5)
        self.assertEqual(
            [(b.open, b.high, b.low, b.close, b.volume, b.ts_event) for b in converted],
            [(b.open, b.high, b.low, b.close, b.volume, b.ts_event) for b in seconds],
        )

    def test_deterministic_across_runs(self) -> None:
        a, b = run_golden("ema_cross"), run_golden("ema_cross")
        self.assertEqual(digest(a), digest(b))
        self.assertEqual(a["equity"], b["equity"])

    def test_ema_cross_trades(self) -> None:
        result = run_golden("ema_cross")
        self.assertGreater(result["summary"]["trades"], 3)
        self.assertTrue(all(t["qty"] <= 0.02 + 1e-12 for t in result["trades"]))
        self.assertTrue(all(o["qty"] <= 0.01 + 1e-12 for o in result["orders"]))
        # markers: one entry and one exit per closed trade
        kinds = [m["kind"] for m in result["markers"]]
        self.assertEqual(kinds.count("entry"), kinds.count("exit"))
        self.assertGreater(result["summary"]["fees_total"], 0)

    def test_log_only_places_no_orders(self) -> None:
        result = run_golden("log_only")
        self.assertEqual(result["summary"]["orders"], 0)
        self.assertEqual(result["summary"]["fills"], 0)
        self.assertEqual(result["trades"], [])
        self.assertEqual(result["summary"]["net_pnl"], 0.0)

    def test_percent_equity_sizing(self) -> None:
        result = run_golden("rsi_reversion")
        first = result["orders"][0]
        # 10 % of 10000 USDT at ~60k per BTC is ~0.0165 BTC, floored to the 0.001 increment
        self.assertTrue(0.014 <= first["qty"] <= 0.02, first)

    def test_order_notional_limit_caps_size(self) -> None:
        result = run_golden("ema_cross", options={"max_order_notional": 100})
        self.assertTrue(result["orders"])
        for order in result["orders"]:
            self.assertLessEqual(order["qty"] * (order["avg_price"] or 0), 100.0 + 1e-6, order)

    def test_dry_run_option_places_no_orders(self) -> None:
        result = run_golden("ema_cross", options={"enable_orders": False})
        self.assertEqual(result["summary"]["orders"], 0)

    def test_max_position_option_bounds_exposure(self) -> None:
        result = run_golden("kitchen_sink", options={"max_position_qty": 0.004})
        self.assertTrue(all(t["qty"] <= 0.004 + 1e-12 for t in result["trades"]))

    def test_exits_are_never_denied_by_the_order_notional_cap(self) -> None:
        # Positions grow by adds far beyond the per-order notional cap; the risk engine denies
        # plain reduce-only market orders above the cap, so exits must be chunked under it.
        result = run_golden("capped_exits", options={"max_order_notional": 2000, **BAR_EXITS})
        orders = result["orders"]
        self.assertTrue(orders)
        denied = [o for o in orders if o["status"] == "DENIED"]
        self.assertEqual(denied, [], denied[:3])
        self.assertGreater(result["summary"]["trades"], 3)
        self.assertIsNone(result["summary"]["open_position"])  # flat at the end
        for o in orders:
            if o["reduce_only"]:
                self.assertLessEqual(o["qty"] * o["avg_price"], 2000 + 1e-6, o)
        # positions did exceed the cap (otherwise the scenario proves nothing)
        self.assertGreater(max(t["qty"] for t in result["trades"]) * 50000, 1000)

    def test_a_chunked_stop_loss_is_never_abandoned_or_re_added_to(self) -> None:
        cap = 300
        result = run_golden("capped_exits", options={"max_order_notional": cap, **BAR_EXITS})
        m = exit_metrics(result)
        prices = [o["avg_price"] for o in result["orders"] if o["avg_price"]]
        bound = 5 * (int(0.95 * cap / (1.25 * min(prices)) / 0.001) * 0.001)
        self.assertEqual([o for o in result["orders"] if o["status"] == "DENIED"], [])
        self.assertLessEqual(m["max_net"], bound + 1e-9, (m, bound))
        self.assertEqual(m["same_side_during_exit"], 0, m)
        self.assertEqual(m["bursts"], 0, m)  # a full exit always fits well inside one bar
        self.assertIsNone(result["summary"]["open_position"])
        self.assertGreater(result["summary"]["trades"], 3)
        print("capped_exits cap=300:", m, "bound", round(bound, 6))

    def test_exit_continues_within_the_bar_with_time_alerts(self) -> None:
        # one chunk per call: the rest of every exit must be submitted by the 1-second alerts
        code = (GOLDEN / "capped_exits.py").read_text() + SLOW_EXIT
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, BAR_COUNT)
        job = {
            "job_id": "alerts",
            "code": code,
            "instrument_id": str(instrument.id),
            "bar_type": str(bars[0].bar_type),
            "starting_balance": 10000,
            "options": {"max_order_notional": 300},
        }
        result = runner.execute(job, lambda p, f: None, instrument=instrument, bars=bars)
        m = exit_metrics(result)
        self.assertEqual(m["same_side_during_exit"], 0, m)
        self.assertEqual([o for o in result["orders"] if o["status"] == "DENIED"], [])
        self.assertIsNone(result["summary"]["open_position"])
        off_bar = [
            o for o in result["orders"] if o["reduce_only"] and not o["time"].endswith(":00.000Z")
        ]
        self.assertTrue(off_bar, "expected reduce-only orders placed by the 1 s time alerts")
        print("alerts run:", m, "orders placed by alerts:", len(off_bar))

    def test_flatten_only_closes_an_open_position_and_enters_nothing(self) -> None:
        from platform_worker.results import iso

        options = {"max_order_notional": 300}
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, BAR_COUNT)
        # Baseline run: find a bar after which the strategy really holds a position, so the
        # switch happens with something to flatten (a switch while flat would test nothing).
        baseline = run_golden("capped_exits", options=options)
        net = 0.0
        net_after: dict[str, float] = {}
        for o in sorted(baseline["orders"], key=order_key):
            if o["status"] == "FILLED":
                net += o["filled_qty"] if o["side"] == "BUY" else -o["filled_qty"]
                net_after[o["time"]] = round(net, 9)
        k = next(i for i, b in enumerate(bars[:-3]) if net_after.get(iso(int(b.ts_event)), 0) != 0)
        switch_bar = k + 1
        code = (GOLDEN / "capped_exits.py").read_text() + MID_RUN_FLATTEN.replace(
            "FLATTEN_AT", str(switch_bar)
        )
        job = {
            "job_id": "flatten",
            "code": code,
            "instrument_id": str(instrument.id),
            "bar_type": str(bars[0].bar_type),
            "starting_balance": 10000,
            "options": options,
        }
        result = runner.execute(job, lambda p, f: None, instrument=instrument, bars=bars)
        switch_time = iso(int(bars[switch_bar].ts_event))
        # the run is identical to the baseline up to the switch, so a position IS open there
        self.assertNotEqual(net_after[iso(int(bars[k].ts_event))], 0)
        after = [o for o in result["orders"] if o["time"] >= switch_time]
        self.assertTrue(
            any(o["reduce_only"] for o in after), "flatten must close the open position"
        )
        late = [o for o in result["orders"] if o["time"] > switch_time]
        self.assertTrue(all(o["reduce_only"] for o in late), late[:3])  # no entry after the switch
        self.assertIsNone(result["summary"]["open_position"])  # and the run ends flat
        print(
            "flatten switch at bar", switch_bar, "net before", net_after[iso(int(bars[k].ts_event))]
        )

    def test_one_entry_per_bar_even_with_two_buy_nodes(self) -> None:
        result = run_golden("double_buy", options={"max_position_qty": 0.015})
        entries = [o for o in result["orders"] if not o["reduce_only"]]
        self.assertTrue(entries)
        per_bar: dict[str, int] = {}
        for o in entries:
            per_bar[o["time"]] = per_bar.get(o["time"], 0) + 1
        self.assertEqual(max(per_bar.values()), 1, per_bar)
        self.assertTrue(all(t["qty"] <= 0.015 + 1e-12 for t in result["trades"]))

    def test_flatten_only_closes_without_entering(self) -> None:
        result = run_golden("double_buy", options={"flatten_only": True})
        self.assertEqual(result["summary"]["orders"], 0)

    def test_result_shape(self) -> None:
        result = run_golden("ema_cross")
        for key in ("summary", "equity", "bars", "markers", "trades", "orders", "nautilus", "meta"):
            self.assertIn(key, result)
        for key in (
            "net_pnl",
            "return_pct",
            "max_drawdown",
            "max_drawdown_pct",
            "sharpe",
            "sortino",
            "win_rate",
            "trades",
            "fees_total",
            "starting_balance",
            "ending_equity",
        ):
            self.assertIn(key, result["summary"])
        self.assertLessEqual(len(result["equity"]), 1500)
        self.assertTrue(result["bars_downsampled"])
        json.dumps(result)  # fully serialisable

    def test_final_equity_matches_account_balance_when_flat(self) -> None:
        result = run_golden("ema_cross")
        s = result["summary"]
        self.assertIsNone(s["open_position"])
        self.assertAlmostEqual(s["ending_equity"], s["starting_balance"] + s["realized_pnl"], 4)

    def test_ending_equity_is_start_plus_trade_pnl_for_every_flat_golden(self) -> None:
        # Patch D15: the equity curve takes the last account state at a timestamp (event order), so
        # a golden that ends flat ends exactly on its real balance
        for name in NAMES:
            with self.subTest(graph=name):
                result = run_golden(name)
                s = result["summary"]
                if s["open_position"] is not None:
                    continue
                pnl = sum(t["pnl"] for t in result["trades"])
                self.assertAlmostEqual(s["ending_equity"], s["starting_balance"] + pnl, delta=1e-6)
                # Patch D14's realised "All" curve already used the true balances
                self.assertAlmostEqual(
                    s["ending_equity"],
                    result["by_side"]["stats"]["all"]["final_equity"],
                    delta=1e-6,
                )

    def test_code_hash_mismatch_is_rejected(self) -> None:
        with self.assertRaises(runner.JobError):
            run_golden("ema_cross", code_sha256="0" * 64)

    def test_unsupported_product_is_rejected(self) -> None:
        code = (GOLDEN / "ema_cross.py").read_text()
        job = {
            "job_id": "x",
            "code": code,
            "instrument_id": "BTCUSDT-SPOT.BYBIT",
            "bar_type": "BTCUSDT-SPOT.BYBIT-1-MINUTE-LAST-EXTERNAL",
        }
        with self.assertRaises(runner.JobError):
            runner.execute(job, lambda p, f: None)


if __name__ == "__main__":
    unittest.main()


# ---- Patch 2.1 + 2.2: variables, input parameters, state variables, Calculus ---------------------
class Oracle:
    """
    An independent re-implementation (plain Python floats, no Nautilus strategy code) of the three
    variable goldens. It replays the fixture bars and predicts every entry/exit, so a wrong
    expression, variable or state value shows up as a different trade list.
    """

    def __init__(self, bars: list) -> None:
        self.bars = [
            (int(b.ts_event), float(b.open), float(b.high), float(b.low), float(b.close))
            for b in bars
        ]

    def ema(self, period: int) -> list[float | None]:
        # Nautilus ExponentialMovingAverage: alpha = 2 / (period + 1), seeded with the first input,
        # initialized after `period` inputs
        alpha = 2.0 / (period + 1.0)
        out: list[float | None] = []
        value = 0.0
        for i, bar in enumerate(self.bars):
            price = bar[4]
            value = price if i == 0 else alpha * price + (1.0 - alpha) * value
            out.append(value if i + 1 >= period else None)
        return out

    @staticmethod
    def crosses(fast: list, slow: list) -> list[bool | None]:
        out: list[bool | None] = []
        prev = None
        for f, s in zip(fast, slow, strict=True):
            if f is None or s is None:
                out.append(None)
                continue
            out.append(prev is not None and prev[0] <= prev[1] and f > s)
            prev = (f, s)
        return out

    def entries(
        self, buy: list, sell: list, warm: int, stop_pct: float | None = None
    ) -> list[tuple]:
        """
        Position state machine of `market_buy` / `market_sell` (flip on the opposite signal, no
        adding) with an optional percent stop loss checked on the bar's extreme; actions start at
        bar index `warm` (every indicator initialized). Returns the closed trades
        [(side, entry_ts, entry_price, exit_ts, exit_price)].
        """
        trades: list[tuple] = []
        side, entry = 0, (0, 0.0)
        wait = 0  # `_exit_wait`: closing a position blocks closing/reversing for the next 2 bars
        for i, (ts, _o, high, low, close) in enumerate(self.bars):
            if wait > 0:
                wait -= 1
            if i < warm:
                continue
            if side and stop_pct is not None:
                hit = (
                    low <= entry[1] * (1.0 - stop_pct / 100.0)
                    if side > 0
                    else high >= entry[1] * (1.0 + stop_pct / 100.0)
                )
                if hit:  # the exit completes; no entry on this bar
                    if wait > 0:
                        raise AssertionError(f"stop during an in-flight close at bar {i}")
                    trades.append(("LONG" if side > 0 else "SHORT", *entry, ts, close))
                    side, wait = 0, 2
                    continue
            for want, signal in ((1, buy[i]), (-1, sell[i])):
                if signal is True and side != want:
                    if side and wait > 0:
                        continue
                    if side:
                        trades.append(("LONG" if side > 0 else "SHORT", *entry, ts, close))
                        wait = 2
                    side, entry = want, (ts, close)
        if side:  # the backtest closes an open position when the strategy stops (last bar)
            trades.append(("LONG" if side > 0 else "SHORT", *entry, *self.bars[-1][::4]))
        return trades


class TestVariableGoldens(unittest.TestCase):
    def setUp(self) -> None:
        from platform_worker.results import iso

        self.iso = iso
        self.instrument = fixtures.make_instrument()
        self.bars = fixtures.make_bars(self.instrument, BAR_COUNT)
        self.oracle = Oracle(self.bars)

    def expected(self, rows: list[tuple]) -> list[tuple]:
        iso = self.iso
        return [
            (s, iso(a), round(p, 2), iso(b), round(q, 2)) for s, a, p, b, q in rows
        ]  # tick 0.01

    def actual(self, result: dict) -> list[tuple]:
        return [
            (t["side"], t["entry_time"], t["entry_price"], t["exit_time"], t["exit_price"])
            for t in result["trades"]
        ]

    def check_trades(self, result: dict, expected: list[tuple]) -> None:
        got, want = self.actual(result), self.expected(expected)
        self.assertGreater(len(got), 3)
        self.assertEqual(got, want)

    def test_calculated_variable_and_calculus_match_the_oracle(self) -> None:
        # spread = (EMA10 - EMA30) / close * 100 (Calculus); thr = max(0.04, bar range % * 0.5)
        # (calculated variable); buy when spread > thr, sell when spread < -thr (Calculus signals)
        fast, slow = self.oracle.ema(10), self.oracle.ema(30)
        spread, buy, sell = [], [], []
        for i, (_ts, _o, high, low, close) in enumerate(self.oracle.bars):
            if fast[i] is None or slow[i] is None:
                spread.append(None)
                buy.append(None)
                sell.append(None)
                continue
            s = (fast[i] - slow[i]) / close * 100.0
            thr = max(0.04, (high - low) / close * 100.0 * 0.5)
            spread.append(s)
            buy.append(s > thr)
            sell.append(s < -thr)
        result = run_golden("calc_spread")
        self.assertEqual(result["status"], "completed")
        # actions start once every indicator is initialized (the slower EMA: 30 bars)
        self.check_trades(result, self.oracle.entries(buy, sell, warm=29))
        self.assertGreater(result["summary"]["trades"], 5)
        # plausibility: a long was opened while the fast EMA was above the slow one, a short below
        at = {self.iso(b[0]): i for i, b in enumerate(self.oracle.bars)}
        for t in result["trades"]:
            i = at[t["entry_time"]]
            self.assertTrue(spread[i] > 0 if t["side"] == "LONG" else spread[i] < 0, (i, t))

    def cross_signals(self, fast_p: int, slow_p: int) -> tuple[list, list]:
        fast, slow = self.oracle.ema(fast_p), self.oracle.ema(slow_p)
        return self.oracle.crosses(fast, slow), self.oracle.crosses(slow, fast)

    def test_input_parameters_defaults_and_overrides(self) -> None:
        # defaults (fast 8, slow 21, stop 1.5 %, qty 0.01) == the same run with explicit values
        defaults = {"fast": 8, "slow": 21, "stop": 1.5, "qty": 0.01}
        base = run_golden("input_params")
        explicit = run_golden("input_params", inputs=defaults, code_origin="compiled")
        self.assertEqual(digest(base), digest(explicit))
        buy, sell = self.cross_signals(8, 21)
        self.check_trades(base, self.oracle.entries(buy, sell, warm=20, stop_pct=1.5))
        self.assertTrue(all(t["qty"] == 0.01 for t in base["trades"]))
        # other values: different periods, a wider stop and half the size
        alt = {"fast": 5, "slow": 17, "stop": 5.0, "qty": 0.005}
        changed = run_golden("input_params", inputs=alt, code_origin="compiled")
        self.assertNotEqual(digest(changed)["trades"], digest(base)["trades"])
        buy, sell = self.cross_signals(5, 17)
        self.check_trades(changed, self.oracle.entries(buy, sell, warm=16, stop_pct=5.0))
        self.assertTrue(all(t["qty"] == 0.005 for t in changed["trades"]))
        self.assertEqual({o["qty"] for o in changed["orders"] if not o["reduce_only"]}, {0.005})
        # the stop input really is the strategy's stop loss: a very tight one stops out far more
        tight = run_golden("input_params", inputs={**defaults, "stop": 0.1}, code_origin="compiled")
        time_in_market = lambda r: sum(t["duration_s"] for t in r["trades"])  # noqa: E731
        self.assertLess(time_in_market(tight), time_in_market(base))
        self.assertNotEqual(digest(tight)["trades"], digest(base)["trades"])

    def test_input_parameters_are_validated_inside_the_strategy(self) -> None:
        for bad in (
            {"fast": 1},  # below the allowed 2..50
            {"fast": 51},
            {"fast": 2.5},  # not a whole number
            {"slow": float("nan")},
            {"stop": float("inf")},
            {"qty": True},
            {"qty": "0.01"},
            {"qty": None},
            {"nope": 1},
            {"fast": 10**400},
        ):
            with self.assertRaises((ValueError, TypeError, OverflowError), msg=repr(bad)):
                run_golden("input_params", inputs=bad, code_origin="compiled")

    def test_state_variables_match_the_oracle(self) -> None:
        # buy on an EMA(8/21) cross up while fewer than 3 entries were made; leave after 8 bars
        # (bars_since_entry >= 8) or when close < 99.5 % of the entry price (entry_price)
        fast, slow = self.oracle.ema(8), self.oracle.ema(21)
        cross = self.oracle.crosses(fast, slow)
        trades: list[tuple] = []
        pos, since, px0, count, entry_ts = False, None, 0.0, 0, 0
        for i, (ts, _o, _h, _l, close) in enumerate(self.oracle.bars):
            if since is not None:
                since += 1
            if i < 20:  # every indicator initialized from the 21st bar on
                continue
            if pos:
                if since >= 8 or close < px0 * (1 - 0.5 / 100):
                    trades.append(("LONG", entry_ts, px0, ts, close))
                    pos = False
                    continue
            elif cross[i] is True and count < 3:
                pos, entry_ts, px0, since, count = True, ts, close, 0.0, count + 1
        if pos:  # still open on the last bar: closed when the backtest stops
            last = self.oracle.bars[-1]
            trades.append(("LONG", entry_ts, px0, last[0], last[4]))
        result = run_golden("state_vars")
        self.assertEqual(result["summary"]["trades"], 3)
        self.assertEqual(self.actual(result), self.expected(trades))
        # plausibility: every trade lasts at most 8 bars (time exit) and the third entry is the
        # last one even though more crosses follow
        for t in result["trades"]:
            self.assertEqual(t["side"], "LONG")
            self.assertLessEqual(t["duration_s"], 8 * 60)
        self.assertGreater(sum(1 for v in cross[20:] if v is True), 3)

    def test_builtins_lookback_and_functions_match_the_oracle(self) -> None:
        # thr = round(exp(log(sqrt(pow(0.15, 2)))), 2) = 0.15 (% over the last 5 bars); buy when
        # close[5]-momentum > thr and position_qty == 0; leave when the open position's gain from
        # entry_price reaches +/-0.1 %
        thr = round(math.exp(math.log(math.sqrt(0.15**2))), 2)
        self.assertEqual(thr, 0.15)
        bars = self.oracle.bars
        trades: list[tuple] = []
        pos, entry_px, entry_ts = False, 0.0, 0
        for i, (ts, _o, _h, _l, close) in enumerate(bars):
            if pos:
                pnl = (close - entry_px) / entry_px * 100.0
                if pnl >= 0.1 or pnl <= -0.1:
                    trades.append(("LONG", entry_ts, entry_px, ts, round(close, 2)))
                    pos = False
                continue
            if i >= 5 and (close - bars[i - 5][4]) / bars[i - 5][4] * 100.0 > thr:
                pos, entry_px, entry_ts = True, round(close, 2), ts
        if pos:
            trades.append(("LONG", entry_ts, entry_px, bars[-1][0], round(bars[-1][4], 2)))
        result = run_golden("calc_builtins")
        self.assertGreater(len(trades), 10)
        self.assertEqual(self.actual(result), self.expected(trades))
        # plausibility: every closed trade left at roughly +/-0.1 % of its entry (one bar of slip)
        for t in result["trades"][:-1]:
            move = abs(t["exit_price"] / t["entry_price"] - 1.0) * 100.0
            self.assertTrue(0.1 <= move < 0.4, t)

    def test_every_parameter_read_from_a_variable_changes_nothing(self) -> None:
        # kitchen_vars is kitchen_sink with all 16 number parameters (periods, k, sizes, stop loss,
        # take profit, max position, cooldown, the Constant node) replaced by $variables of every
        # kind (constant, input at its default, calculated): same values, so identical results
        sink, with_vars = run_golden("kitchen_sink"), run_golden("kitchen_vars")
        self.assertGreater(sink["summary"]["trades"], 5)
        self.assertEqual(digest(with_vars), digest(sink))
        self.assertEqual(with_vars["equity"], sink["equity"])
        self.assertEqual(
            [(o["time"], o["side"], o["qty"], o["avg_price"]) for o in with_vars["orders"]],
            [(o["time"], o["side"], o["qty"], o["avg_price"]) for o in sink["orders"]],
        )
        # and the inputs are live: other values change the run (a wider stop and a bigger size)
        changed = run_golden(
            "kitchen_vars",
            inputs={"slp": 10.0, "pct": 20.0, "ema_p": 12, "mpq": 0.2},
            code_origin="compiled",
        )
        self.assertNotEqual(digest(changed)["trades"], digest(sink)["trades"])

    def test_variable_goldens_are_deterministic(self) -> None:
        for name in ("calc_spread", "input_params", "state_vars", "calc_builtins"):
            a, b = run_golden(name), run_golden(name)
            self.assertEqual(digest(a), digest(b))
            self.assertEqual(a["equity"], b["equity"])


class TestEntryPriceSeeding(unittest.TestCase):
    """
    A position adopted at start (restart, resume, new deployment) seeds the `entry_price` state; a
    backtest starts flat, so nothing is seeded there.
    """

    def start(self, positions: list) -> object:
        from types import SimpleNamespace

        from platform_worker.sandbox import load_strategy_module

        module = load_strategy_module((GOLDEN / "state_vars.py").read_text())
        logs: list[str] = []

        class Probe(module.GraphStrategy):  # type: ignore[name-defined, misc]
            cache = SimpleNamespace(
                instrument=lambda _id: object(),
                positions_open=lambda **_kw: positions,
            )
            log = SimpleNamespace(info=logs.append, warning=logs.append, error=logs.append)

            config = SimpleNamespace(request_warmup=False)

            def subscribe_bars(self, *_a: object, **_k: object) -> None:
                pass

            def request_bars(self, *_a: object, **_k: object) -> None:
                pass

        strategy = Probe.__new__(Probe)
        strategy._instrument_id = "X"
        strategy._bar_type = "B"
        strategy._enable_orders = False
        strategy._flatten_only = False
        strategy._s3 = strategy._s5 = None
        strategy._s0 = 0.0
        strategy.on_start()
        return strategy

    def test_adopted_position_seeds_entry_price_only(self) -> None:
        from types import SimpleNamespace

        pos = SimpleNamespace(id="P-1", signed_qty=0.01, avg_px_open=61234.5)
        seeded = self.start([pos])
        self.assertEqual(seeded._s3, 61234.5)  # px0 (entry_price)
        self.assertIsNone(seeded._s5)  # bars_since_entry is not known
        self.assertEqual(seeded._s0, 0.0)  # entry_count restarts

    def test_flat_start_seeds_nothing(self) -> None:
        flat = self.start([])
        self.assertIsNone(flat._s3)
