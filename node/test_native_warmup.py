"""
Patch 2.4d-2: the node's native higher-timeframe warm-up (`native_warmup.py`): the catalog read, the
Bybit gap fill, all-or-nothing delivery, the budget and the deadline. Everything runs on fakes (the
exchange of `test_volume_prewarm.FakeMarket`, an in-memory catalog): no real Bybit call.

    cd node && python -m unittest test_native_warmup
"""

from __future__ import annotations

import importlib.util
import os
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from test_volume_prewarm import (
    DAY,
    HOUR,
    INST,
    MIDNIGHT,
    MIN,
    FakeMarket,
    aggregated,
    catalog_reader,
    minute_klines,
)

import native_warmup as nw
import volume_prewarm as vp

NOW = MIDNIGHT + 10 * HOUR + 37 * MIN + 12_000_000_000  # 10:37:12
CUT_1H = MIDNIGHT + 10 * HOUR  # the last closed 1-hour bar at NOW - 2 s
CUT_15M = MIDNIGHT + 10 * HOUR + 30 * MIN


def slot(slot_no: int, size: int, need: int, cut: int, margin: int = 2) -> dict[str, int]:
    return {
        "slot": slot_no,
        "step_ns": size,
        "need": need,
        "bars": need + margin,
        "cut_ns": cut,
    }


def plan(*slots: dict[str, int]) -> dict[str, Any]:
    return {
        "slots": list(slots),
        "base_ns": MIN,
        "base_bars": 16,
        "from_ns": min(s["cut_ns"] for s in slots),
    }


class FakeStrategy:
    def __init__(self, the_plan: dict[str, Any] | None = None, boom: bool = False) -> None:
        self.the_plan = the_plan
        self.boom = boom
        self.planned_at: list[int] = []
        self.payload: dict[str, Any] | None = None

    def native_plan(self, ref_ns: int) -> dict[str, Any]:
        self.planned_at.append(ref_ns)
        if self.boom:
            raise RuntimeError("boom")
        assert self.the_plan is not None
        return self.the_plan

    def native_set(self, payload: dict[str, Any]) -> None:
        self.payload = payload


class Clock:
    def __init__(self, market: FakeMarket | None = None) -> None:
        self.market = market

    def __call__(self) -> float:
        return 1000.0 + (self.market.clock if self.market else 0.0)


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.minutes = minute_klines(MIDNIGHT - 6 * DAY, 6 * 1440 + 11 * 60)
        self.market = FakeMarket(self.minutes)

    def hours(self, first: int, last: int) -> list[tuple]:
        """
        The catalog's 1-hour klines with an open in `[first, last]` (as `(open, o, h, l, c, v)`).
        """
        return [
            aggregated(self.minutes, o, HOUR)[0:1] + aggregated(self.minutes, o, HOUR)[2:]
            for o in range(first, last + 1, HOUR)
        ]

    def build(self, the_plan: dict[str, Any], series: dict[str, list], **kw: Any) -> Any:
        return nw.build_payload(
            the_plan,
            INST,
            reader=catalog_reader(series),
            fetch=self.market.fetch,
            clock=Clock(self.market),
            **kw,
        )


class TestBuildPayload(Case):
    def test_catalog_alone_needs_no_network(self) -> None:
        series = {"1-HOUR": self.hours(CUT_1H - 60 * HOUR, CUT_1H - HOUR)}
        payload, outcome = self.build(plan(slot(3, HOUR, 50, CUT_1H)), series)
        self.assertIsNotNone(payload, outcome)
        self.assertEqual(self.market.requests, [])
        rows = payload["slots"][3]["bars"]
        self.assertEqual(len(rows), 52)  # need + margin
        self.assertEqual(payload["slots"][3]["cut_ns"], CUT_1H)
        self.assertEqual(rows[-1][0], CUT_1H)  # (close, o, h, l, c, v): the last closes at the cut
        self.assertEqual([b[0] - a[0] for a, b in zip(rows, rows[1:], strict=False)], [HOUR] * 51)
        want = aggregated(self.minutes, CUT_1H - HOUR, HOUR)
        self.assertEqual(rows[-1][1:], want[2:])
        self.assertIn("catalog 52, Bybit 0", outcome)

    def test_the_gap_up_to_now_comes_from_bybit(self) -> None:
        # the catalog stops 3 hours before the cut-over (the recorder was off)
        series = {"1-HOUR": self.hours(CUT_1H - 60 * HOUR, CUT_1H - 4 * HOUR)}
        payload, outcome = self.build(plan(slot(3, HOUR, 50, CUT_1H)), series)
        self.assertIsNotNone(payload, outcome)
        self.assertEqual(len(payload["slots"][3]["bars"]), 52)
        self.assertEqual(len(self.market.requests), 1)
        query = self.market.requests[0]
        self.assertEqual(query["interval"], "60")
        self.assertEqual(query["category"], "linear")
        self.assertEqual(query["symbol"], "BTCUSDT")
        self.assertEqual(int(query["start"]) * 1_000_000, CUT_1H - 3 * HOUR)
        self.assertEqual(int(query["end"]) * 1_000_000, CUT_1H - HOUR)
        self.assertIn("Bybit 3", outcome)

    def test_a_hole_inside_the_window_is_filled(self) -> None:
        full = self.hours(CUT_1H - 60 * HOUR, CUT_1H - HOUR)
        series = {
            "1-HOUR": [r for r in full if r[0] not in (CUT_1H - 20 * HOUR, CUT_1H - 19 * HOUR)]
        }
        payload, outcome = self.build(plan(slot(3, HOUR, 50, CUT_1H)), series)
        self.assertIsNotNone(payload, outcome)
        self.assertEqual(len(payload["slots"][3]["bars"]), 52)
        self.assertIn("Bybit 2", outcome)

    def test_nothing_in_the_catalog_everything_from_bybit(self) -> None:
        payload, outcome = self.build(plan(slot(3, HOUR, 50, CUT_1H)), {})
        self.assertIsNotNone(payload, outcome)
        self.assertEqual(len(payload["slots"][3]["bars"]), 52)
        self.assertEqual(len(self.market.requests), 1)

    def test_two_timeframes(self) -> None:
        payload, outcome = self.build(
            plan(slot(2, 15 * MIN, 8, CUT_15M), slot(3, HOUR, 6, CUT_1H)), {}
        )
        self.assertIsNotNone(payload, outcome)
        self.assertEqual(set(payload["slots"]), {2, 3})
        self.assertEqual(payload["slots"][2]["bars"][-1][0], CUT_15M)
        self.assertEqual(len(payload["slots"][2]["bars"]), 10)
        self.assertEqual({q["interval"] for q in self.market.requests}, {"15", "60"})

    def test_all_or_nothing(self) -> None:
        # the 15-minute klines are there, the 1-hour ones cannot be had: no payload at all
        market = FakeMarket(self.minutes, error=True)
        series = {
            "15-MINUTE": [
                aggregated(self.minutes, o, 15 * MIN)[0:1]
                + aggregated(self.minutes, o, 15 * MIN)[2:]
                for o in range(CUT_15M - 12 * 15 * MIN, CUT_15M, 15 * MIN)
            ]
        }
        payload, outcome = nw.build_payload(
            plan(slot(2, 15 * MIN, 8, CUT_15M), slot(3, HOUR, 6, CUT_1H)),
            INST,
            reader=catalog_reader(series),
            fetch=market.fetch,
            clock=Clock(market),
        )
        self.assertIsNone(payload)
        self.assertIn("not available", outcome)
        self.assertIn("1h", outcome)
        self.assertIn("needed", outcome)

    def test_a_short_contiguous_run_is_not_enough(self) -> None:
        # only the newest 5 hours exist anywhere; 6 are needed
        market = FakeMarket([m for m in self.minutes if m[0] >= CUT_1H - 5 * HOUR])
        payload, outcome = nw.build_payload(
            plan(slot(3, HOUR, 6, CUT_1H)),
            INST,
            reader=catalog_reader({}),
            fetch=market.fetch,
            clock=Clock(market),
        )
        self.assertIsNone(payload)
        self.assertIn("5 contiguous klines", outcome)

    def test_exactly_the_need_is_enough_without_the_margin(self) -> None:
        market = FakeMarket([m for m in self.minutes if m[0] >= CUT_1H - 6 * HOUR])
        payload, outcome = nw.build_payload(
            plan(slot(3, HOUR, 6, CUT_1H)),
            INST,
            reader=catalog_reader({}),
            fetch=market.fetch,
            clock=Clock(market),
        )
        self.assertIsNotNone(payload, outcome)
        self.assertEqual(len(payload["slots"][3]["bars"]), 6)

    def test_use_catalog_false_ignores_the_catalog(self) -> None:
        series = {"1-HOUR": self.hours(CUT_1H - 60 * HOUR, CUT_1H - HOUR)}
        payload, outcome = self.build(plan(slot(3, HOUR, 50, CUT_1H)), series, use_catalog=False)
        self.assertIsNotNone(payload)
        self.assertIn("catalog 0, Bybit 52", outcome)

    def test_bad_plans(self) -> None:
        for bad in (
            {},
            {"slots": [{"slot": "x"}]},
            plan(slot(3, 7 * MIN, 5, CUT_1H)),  # not a kline size Bybit offers
            plan(slot(3, HOUR, 5, CUT_1H + 1)),  # the cut-over is off the bar grid
            plan(slot(3, HOUR, 0, CUT_1H)),
        ):
            payload, outcome = self.build(bad, {})
            self.assertIsNone(payload, bad)
            self.assertIn("not", outcome)
        self.assertEqual(self.market.requests, [])
        payload, outcome = self.build({"slots": []}, {})
        self.assertIsNone(payload)
        self.assertIn("not needed", outcome)


class TestBudget(Case):
    def test_the_request_and_kline_caps_and_the_deadline(self) -> None:
        # a small budget stands in for the real one (8,000 klines / 12 requests): 150 one-hour klines
        # are more than 100, so there is no payload and Bybit is never asked for more than the budget
        with mock.patch.object(nw, "MAX_KLINES", 100), mock.patch.object(nw, "MAX_REQUESTS", 2):
            market = FakeMarket(self.minutes)
            payload, outcome = nw.build_payload(
                plan(slot(3, HOUR, 150, CUT_1H, margin=0)),
                INST,
                reader=catalog_reader({}),
                fetch=market.fetch,
                clock=Clock(market),
            )
        self.assertIsNone(payload)
        self.assertLessEqual(len(market.requests), 2)
        asked = sum((int(q["end"]) - int(q["start"])) // 3_600_000 + 1 for q in market.requests)
        self.assertLessEqual(asked, 100)
        # a slow exchange: 12 s per request, the 20 s deadline stops after two
        slow = FakeMarket(self.minutes)
        slow.latency = 12.0
        payload, outcome = nw.build_payload(
            plan(slot(3, HOUR, 2500, CUT_1H, margin=0)),
            INST,
            reader=catalog_reader({}),
            fetch=slow.fetch,
            clock=Clock(slow),
        )
        self.assertIsNone(payload)
        self.assertLessEqual(len(slow.requests), 3)

    def test_the_budget_is_not_the_volume_prewarms(self) -> None:
        bybit = vp.BybitKlines(INST)
        self.assertEqual(
            (bybit.max_requests, bybit.max_klines), (vp.MAX_BYBIT_REQUESTS, vp.MAX_BYBIT_KLINES)
        )
        self.assertGreater(nw.MAX_KLINES, vp.MAX_BYBIT_KLINES)


class TestAttach(Case):
    def attach(self, strategy: Any, **kw: Any) -> str:
        kw.setdefault("environment_ok", True)
        series = {"1-HOUR": self.hours(CUT_1H - 60 * HOUR, CUT_1H - HOUR)}
        return nw.attach(
            strategy,
            instrument_id=INST,
            now_ns=NOW,
            reader=catalog_reader(series),
            fetch=self.market.fetch,
            clock=Clock(self.market),
            **kw,
        )

    def test_hands_the_payload_to_the_strategy_with_the_cut_two_seconds_back(self) -> None:
        s = FakeStrategy(plan(slot(3, HOUR, 50, CUT_1H)))
        out = self.attach(s)
        self.assertIsNotNone(s.payload)
        self.assertEqual(s.planned_at, [NOW - 2 * 1_000_000_000])
        self.assertIn("1h x52", out)

    def test_testnet_is_skipped_without_touching_anything(self) -> None:
        s = FakeStrategy(plan(slot(3, HOUR, 50, CUT_1H)))
        out = self.attach(s, environment_ok=False)
        self.assertIsNone(s.payload)
        self.assertEqual(s.planned_at, [])
        self.assertEqual(self.market.requests, [])
        self.assertIn("skipped", out)

    def test_a_single_timeframe_strategy_is_left_alone(self) -> None:
        class Plain:
            pass

        self.assertIn("single timeframe", self.attach(Plain()))

    def test_it_never_raises_and_leaves_the_strategy_untouched(self) -> None:
        s = FakeStrategy(boom=True)
        self.assertIn("failed", self.attach(s))
        self.assertIsNone(s.payload)
        s = FakeStrategy({"slots": [{"slot": 1}]})
        self.attach(s)
        self.assertIsNone(s.payload)
        market = FakeMarket(self.minutes, error=True)
        s = FakeStrategy(plan(slot(3, HOUR, 50, CUT_1H)))
        out = nw.attach(
            s,
            environment_ok=True,
            instrument_id=INST,
            now_ns=NOW,
            reader=catalog_reader({}),
            fetch=market.fetch,
            clock=Clock(market),
        )
        self.assertIsNone(s.payload)
        self.assertIn("not available", out)

    def test_a_hung_fetch_cannot_hold_the_start(self) -> None:
        release = threading.Event()

        def hang(url: str, timeout: float) -> Any:
            release.wait(5)
            raise OSError("late")

        s = FakeStrategy(plan(slot(3, HOUR, 50, CUT_1H)))
        began = time.monotonic()
        out = nw.attach(
            s,
            environment_ok=True,
            instrument_id=INST,
            now_ns=NOW,
            reader=catalog_reader({}),
            fetch=hang,
            join_timeout=0.3,
        )
        release.set()
        self.assertLess(time.monotonic() - began, 3.0)
        self.assertIn("timed out", out)
        self.assertIsNone(s.payload)


GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))


@unittest.skipUnless((GOLDEN / "mtf_trend_filter.py").is_file(), "golden strategies not mounted")
class TestWithTheGeneratedStrategy(Case):
    """
    The contract with the compiled module: its own `native_plan` -> this module -> its own
    `_native_prepare` accepts the payload.
    """

    def load(self, name: str) -> Any:
        spec = importlib.util.spec_from_file_location(f"golden_{name}", GOLDEN / f"{name}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_the_payload_is_accepted_by_the_compiled_strategy(self) -> None:
        module = self.load("mtf_trend_filter")
        strategy = module.create_strategy(INST, f"{INST}-1-MINUTE-LAST-EXTERNAL", {})
        series = {
            "15-MINUTE": [
                aggregated(self.minutes, o, 15 * MIN)[0:1]
                + aggregated(self.minutes, o, 15 * MIN)[2:]
                for o in range(CUT_15M - 30 * 15 * MIN, CUT_15M, 15 * MIN)
            ],
            "1-HOUR": self.hours(CUT_1H - 30 * HOUR, CUT_1H - HOUR),
        }
        out = nw.attach(
            strategy,
            environment_ok=True,
            instrument_id=INST,
            now_ns=NOW,
            reader=catalog_reader(series),
            fetch=self.market.fetch,
            clock=Clock(self.market),
        )
        self.assertIn("1h x8", out)
        self.assertEqual(self.market.requests, [])  # the catalog had everything
        strategy._native_prepare()
        self.assertIsNotNone(strategy._native)
        self.assertEqual(set(strategy._native), {2, 3})
        self.assertEqual(strategy._native_cuts, {2: CUT_15M, 3: CUT_1H})

    def test_a_single_timeframe_compiled_strategy_is_ignored(self) -> None:
        module = self.load("ema_cross")
        strategy = module.create_strategy(INST, f"{INST}-1-MINUTE-LAST-EXTERNAL", {})
        out = nw.attach(strategy, environment_ok=True, instrument_id=INST, now_ns=NOW)
        self.assertIn("single timeframe", out)


class TestD44SlowBlocks(Case):
    """
    Patch D44: the compiled `kronos_tf` / `poc_tf` goldens name the 1-hour slot with the candles their
    Kronos window / rolling profile need; the node reads them from the catalog (Bybit for the rest) and
    the strategy accepts the payload, with or without the volume pre-warm in the same graph.
    """

    load = TestWithTheGeneratedStrategy.load

    def attach(self, name: str, hours: int = 30) -> Any:
        module = self.load(name)
        strategy = module.create_strategy(INST, f"{INST}-1-MINUTE-LAST-EXTERNAL", {})
        series = {"1-HOUR": self.hours(CUT_1H - hours * HOUR, CUT_1H - HOUR)}
        out = nw.attach(
            strategy,
            environment_ok=True,
            instrument_id=INST,
            now_ns=NOW,
            reader=catalog_reader(series),
            fetch=self.market.fetch,
            clock=Clock(self.market),
        )
        return strategy, out

    def test_a_one_hour_kronos_window_is_seeded_from_the_catalog(self) -> None:
        strategy, out = self.attach("kronos_tf")
        self.assertIn("1h x18", out)  # 16 candles of lookback + the 2 of margin
        self.assertEqual(self.market.requests, [])
        strategy._native_prepare()
        self.assertEqual(set(strategy._native), {2})
        self.assertEqual(strategy._native_cuts, {2: CUT_1H})

    def test_a_slow_profile_asks_for_its_own_candles(self) -> None:
        strategy, out = self.attach("poc_tf", hours=40)
        # the session profile (a UTC day of 1-hour candles) needs 24 of them
        self.assertIn("1h x26", out)
        strategy._native_prepare()
        self.assertEqual(len(strategy._native[2]), 26)

    def test_the_missing_part_comes_from_bybit_within_the_budget(self) -> None:
        module = self.load("kronos_tf")
        strategy = module.create_strategy(INST, f"{INST}-1-MINUTE-LAST-EXTERNAL", {})
        out = nw.attach(
            strategy,
            environment_ok=True,
            instrument_id=INST,
            now_ns=NOW,
            reader=catalog_reader({"1-HOUR": []}),
            fetch=self.market.fetch,
            clock=Clock(self.market),
        )
        self.assertIn("1h x18", out)
        self.assertLessEqual(len(self.market.requests), nw.MAX_REQUESTS)
        strategy._native_prepare()
        self.assertIsNotNone(strategy._native)


if __name__ == "__main__":
    unittest.main()
