"""
Patch D26: the catalog-first base warm-up (`catalog_warmup.py`). Everything runs on fakes (the exchange of
`test_volume_prewarm.FakeMarket`, an in-memory catalog): no real Bybit call. The last class runs a compiled
golden strategy on a REAL rc9 SANDBOX `LiveNode` with a throw-away Parquet catalog.

Run in the node image (never inside the live node container):
`docker run --rm --network none -v "$PWD:/repo:ro" -w /repo/node -e GOLDEN_DIR=/repo/platform/golden \
 ghcr.io/alertx1978/zevs-node:1.0.0 python -m unittest test_catalog_warmup`
"""

from __future__ import annotations

import asyncio
import gc
import importlib.util
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import catalog_warmup as cw
import run_node
from test_volume_prewarm import (
    HOUR,
    INST,
    MIDNIGHT,
    MIN,
    FakeMarket,
    catalog_reader,
    minute_klines,
)

import volume_prewarm as vp

HAVE_NAUTILUS = importlib.util.find_spec("nautilus_trader") is not None
GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/golden"))
NS = cw.NS
SEC = NS
NOW = MIDNIGHT + 10 * HOUR + 37 * MIN + 12 * SEC  # 10:37:12 -> the last closed bar closes 10:37:00
END = MIDNIGHT + 10 * HOUR + 37 * MIN
BAR_TYPE = f"{INST}-1-MINUTE-LAST-EXTERNAL"
WARM = 60  # WARMUP_BARS of the fake strategy -> 65 bars
COUNT = WARM + 5


def rows_of(minutes: list[tuple], opened_from: int, opened_to: int) -> list[tuple]:
    return [m for m in minutes if opened_from <= m[0] <= opened_to]


class Clock:
    def __init__(self, market: FakeMarket | None = None) -> None:
        self.market = market

    def __call__(self) -> float:
        return 1000.0 + (self.market.clock if self.market else 0.0)


class FakeClock:
    def __init__(self, now_ns: int) -> None:
        self.now = now_ns
        self.alerts: list[tuple[str, int, Any]] = []
        self.fail = False

    def timestamp_ns(self) -> int:
        return self.now

    def set_time_alert_ns(self, name: str, when: int, callback: Any) -> None:
        if self.fail:
            raise RuntimeError("no alert")
        self.alerts.append((name, when, callback))

    def fire(self) -> None:
        pending, self.alerts = self.alerts, []
        for name, _when, callback in pending:
            callback(name)


class FakeLog:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, text: str) -> None:
        self.lines.append(text)


def make_strategy_class(
    bar_type: str = BAR_TYPE, *, vol: bool = False, native: bool = False
) -> type:
    """
    A strategy shaped like the generated one: `request_bars` / `on_historical_bars` / `on_start` as the
    data client sees them. `requests` are the calls that reach the (fake) data client.
    """

    class FakeConfig:
        request_warmup = True

    class Fake:
        def __init__(self, now_ns: int = NOW) -> None:
            self._bar_type = bar_type
            self.clock = FakeClock(now_ns)
            self.log = FakeLog()
            self.config = FakeConfig()
            self.requests: list[tuple[str, dict]] = []
            self.fed: list[list[Any]] = []
            self.cache = mock.Mock()
            self.cache.instrument.return_value = None
            self.running = True
            self.start_hook = lambda s: None

        def is_running(self) -> bool:
            return self.running

        def request_bars(self, bar_type, **kwargs):
            self.requests.append((str(bar_type), kwargs))

        def on_historical_bars(self, bars):
            self.fed.append(list(bars))

        def on_start(self):
            self.start_hook(self)
            if self.config.request_warmup and "SECOND" not in bar_type:
                self.request_bars(self._bar_type, limit=WARM + 5)

    if vol:
        Fake.vol_plan = lambda self, now: {  # type: ignore[attr-defined]
            "unit_ns": MIN,
            "cut_ns": now // MIN * MIN - 20 * MIN,
            "starts": [],
        }
    if native:
        Fake.native_plan = lambda self, ref: {  # type: ignore[attr-defined]
            "slots": [],
            "base_ns": MIN,
            "base_bars": 40,
            "from_ns": ref // MIN * MIN - 90 * MIN,
        }
    return Fake


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.minutes = minute_klines(MIDNIGHT - 3 * HOUR, 3 * 60 + 10 * 60 + 39)  # last open 10:38
        self.market = FakeMarket(self.minutes)

    def catalog(self, *, without: tuple[int, int] | None = None, drop_tail: int = 0) -> Any:
        first = END - COUNT * MIN
        rows = rows_of(self.minutes, first, END - MIN - drop_tail * MIN)
        if without:
            rows = [m for m in rows if not (without[0] <= m[0] <= without[1])]
        return catalog_reader({"1-MINUTE": rows})

    def plan(self) -> cw.Plan:
        plan, why = cw.make_plan(make_strategy_class()(), NOW, warmup_bars=WARM, bar_type=BAR_TYPE)
        assert plan is not None, why
        return plan

    def build(self, reader: Any, **kw: Any) -> tuple[Any, str]:
        return cw.build_payload(
            self.plan(), reader=reader, fetch=self.market.fetch, clock=Clock(self.market), **kw
        )

    def truth(self, first_open: int, last_open: int) -> list[tuple]:
        return [(m[0] + MIN, *m[1:]) for m in rows_of(self.minutes, first_open, last_open)]


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestIntervalMapping(unittest.TestCase):
    def kind(self, text: str) -> Any:
        parts = cw.parse_bar_type(f"{INST}-{text}")
        return cw.series_size_ns(parts) if parts else None

    def test_native_kline_sizes_map_to_the_same_catalog_series(self) -> None:
        self.assertEqual(self.kind("1-MINUTE-LAST-EXTERNAL"), ("kline", MIN))
        self.assertEqual(self.kind("5-MINUTE-LAST-EXTERNAL"), ("kline", 5 * MIN))
        self.assertEqual(self.kind("15-MINUTE-LAST-EXTERNAL"), ("kline", 15 * MIN))
        self.assertEqual(self.kind("4-HOUR-LAST-EXTERNAL"), ("kline", 4 * HOUR))
        self.assertEqual(self.kind("1-DAY-LAST-EXTERNAL"), ("kline", 24 * HOUR))

    def test_stored_second_candles_map_to_the_catalog(self) -> None:
        for step in (5, 10, 15, 30):
            self.assertEqual(self.kind(f"{step}-SECOND-LAST-INTERNAL"), ("second", step * SEC))

    def test_everything_else_is_left_to_the_data_client(self) -> None:
        self.assertIsNone(self.kind("10-MINUTE-LAST-EXTERNAL"))  # Bybit has no 10-minute kline
        self.assertIsNone(self.kind("1-SECOND-LAST-INTERNAL"))  # never stored
        self.assertIsNone(self.kind("7-SECOND-LAST-INTERNAL"))
        self.assertIsNone(self.kind("5-MINUTE-LAST-INTERNAL"))
        self.assertIsNone(self.kind("1-MINUTE-MID-EXTERNAL"))
        self.assertIsNone(cw.parse_bar_type("not a bar type"))


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestBuildPayload(Case):
    def test_catalog_has_everything_no_bybit_call(self) -> None:
        payload, outcome = self.build(self.catalog())
        self.assertEqual(self.market.requests, [])
        self.assertIsNotNone(payload)
        self.assertEqual(len(payload["bars"]), COUNT)
        self.assertEqual(payload["bars"], self.truth(END - COUNT * MIN, END - MIN))
        closes = [r[0] for r in payload["bars"]]
        self.assertEqual(closes, sorted(closes))
        self.assertEqual(closes[-1], END)  # the last closed bar, ts_event = open + interval
        self.assertEqual(payload["end_ns"], END)
        self.assertEqual(payload["bybit"], frozenset())
        self.assertIn(f"{COUNT} bars from catalog + 0 from Bybit", outcome)

    def test_a_hole_and_a_missing_tail_request_exactly_those_ranges(self) -> None:
        hole = (END - 20 * MIN, END - 18 * MIN)  # three bars in the middle
        payload, outcome = self.build(self.catalog(without=hole, drop_tail=4))
        self.assertIsNotNone(payload, outcome)
        ranges = [
            (int(r["start"]) * 1_000_000, int(r["end"]) * 1_000_000) for r in self.market.requests
        ]
        self.assertEqual(ranges, [hole, (END - 4 * MIN, END - MIN)])
        self.assertTrue(all(r["interval"] == "1" for r in self.market.requests))
        self.assertEqual(payload["bars"], self.truth(END - COUNT * MIN, END - MIN))
        self.assertEqual(len(payload["bybit"]), 3 + 4)
        self.assertIn(f"{COUNT - 7} bars from catalog + 7 from Bybit", outcome)

    def test_an_empty_catalog_makes_no_bybit_call_and_keeps_the_original_request(self) -> None:
        payload, outcome = self.build(catalog_reader({}))
        self.assertIsNone(payload)
        self.assertIn("catalog has no bars", outcome)
        self.assertEqual(self.market.requests, [])

    def test_bybit_failing_gives_no_payload(self) -> None:
        self.market.error = True
        payload, outcome = self.build(self.catalog(drop_tail=3))
        self.assertIsNone(payload)
        self.assertIn("catalog incomplete", outcome)
        self.assertEqual(len(self.market.requests), 1)  # one failure ends the use of Bybit

    def test_a_gap_bybit_cannot_fill_gives_no_payload(self) -> None:
        market = FakeMarket(self.minutes[:-30])  # the exchange's answer misses the newest bars
        market.minutes = [
            m for m in market.minutes if m[0] != END - 30 * MIN
        ]  # and one in the middle
        payload, outcome = cw.build_payload(
            self.plan(),
            reader=self.catalog(drop_tail=3),
            fetch=market.fetch,
            clock=Clock(market),
        )
        self.assertIsNone(payload)
        self.assertIn("catalog incomplete", outcome)

    def test_an_unreadable_catalog_gives_no_payload(self) -> None:
        def boom(*_a: Any) -> list:
            raise OSError("corrupt parquet")

        payload, outcome = self.build(boom)
        self.assertIsNone(payload)
        self.assertIn("catalog unreadable", outcome)

    def test_implausible_catalog_rows_are_ignored_and_refetched(self) -> None:
        reader = self.catalog()

        def dirty(bar_type: str, a: int, b: int) -> list:
            rows = reader(bar_type, a, b)
            rows[5] = (rows[5][0], 10.0, 9.0, 11.0, 10.0, 1.0)  # high < low
            return rows

        payload, _ = self.build(dirty)
        self.assertEqual(len(self.market.requests), 1)
        self.assertEqual(payload["bars"], self.truth(END - COUNT * MIN, END - MIN))

    def test_nothing_at_or_after_the_start_boundary(self) -> None:
        everything = catalog_reader(
            {"1-MINUTE": rows_of(self.minutes, END - 200 * MIN, END + 5 * MIN)}
        )
        payload, _ = self.build(everything)
        self.assertEqual(payload["bars"][-1][0], END)  # the bar that opens at END is still running
        self.assertTrue(all(r[0] <= END for r in payload["bars"]))


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestPlan(unittest.TestCase):
    def test_plain_strategy_asks_warmup_plus_five(self) -> None:
        plan, _ = cw.make_plan(make_strategy_class()(), NOW, warmup_bars=WARM)
        self.assertEqual((plan.kind, plan.count, plan.end_ns), ("kline", COUNT, END))

    def test_volume_and_native_strategies_prepare_only_what_their_history_request_needs(
        self,
    ) -> None:
        big = 12_000
        plan, _ = cw.make_plan(make_strategy_class(vol=True)(), NOW, warmup_bars=big)
        self.assertLess(plan.count, 200)
        plan, _ = cw.make_plan(make_strategy_class(native=True)(), NOW, warmup_bars=big)
        self.assertLess(plan.count, 200)
        self.assertGreater(plan.count, 90)  # reaches back to the first cut-over

    def test_a_window_longer_than_the_limit_is_left_to_the_data_client(self) -> None:
        plan, why = cw.make_plan(make_strategy_class()(), NOW, warmup_bars=cw.MAX_BARS)
        self.assertIsNone(plan)
        self.assertIn("more than", why)

    def test_second_candles_with_volume_blocks_keep_their_own_warmup(self) -> None:
        cls = make_strategy_class(f"{INST}-5-SECOND-LAST-INTERNAL", vol=True)
        plan, why = cw.make_plan(cls(), NOW, warmup_bars=40)
        self.assertIsNone(plan)
        self.assertIn("not used", why)

    def test_testnet_and_unknown_bar_types_are_skipped(self) -> None:
        strategy = make_strategy_class()()
        self.assertIn("skipped", cw.begin(strategy, environment_ok=False))
        odd = make_strategy_class(f"{INST}-10-MINUTE-LAST-EXTERNAL")()
        self.assertIn("no stored series", cw.begin(odd, environment_ok=True, warmup_bars=WARM))
        self.assertFalse(hasattr(type(odd), cw.INSTALLED))  # untouched


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestDelivery(Case):
    """
    The class hooks on a strategy shaped like the generated one.
    """

    def prepared(self, reader: Any = None, now: int = NOW, **kw: Any) -> Any:
        cls = make_strategy_class()
        strategy = cls(now)
        pending = cw.begin(
            strategy,
            environment_ok=True,
            now_ns=NOW,
            warmup_bars=WARM,
            reader=reader or self.catalog(),
            fetch=self.market.fetch,
            clock=Clock(self.market),
            **kw,
        )
        self.assertNotIsInstance(pending, str)
        pending.wait()
        self.last_outcome = pending.finish()
        return strategy

    def test_the_catalog_answers_the_history_request_without_the_data_client(self) -> None:
        strategy = self.prepared()
        strategy.on_start()
        self.assertEqual(strategy.requests, [])  # nothing went to the data client
        self.assertEqual(strategy.fed, [])  # and nothing is fed before the alert (after on_start)
        self.assertEqual(len(strategy.clock.alerts), 1)
        strategy.clock.fire()
        self.assertEqual(len(strategy.fed), 1)  # ONE call, as a response would be
        bars = strategy.fed[0]
        self.assertEqual(len(bars), COUNT)
        stamps = [int(b.ts_event) for b in bars]
        self.assertEqual(stamps, [END - (COUNT - 1 - k) * MIN for k in range(COUNT)])
        first = self.minutes[[m[0] for m in self.minutes].index(END - COUNT * MIN)]
        self.assertEqual(
            (float(bars[0].open), float(bars[0].high), float(bars[0].low), float(bars[0].close)),
            first[1:5],
        )
        self.assertEqual(str(bars[0].bar_type), BAR_TYPE)
        self.assertIn(f"Warm-up: {COUNT} bars from catalog + 0 from Bybit", strategy.log.lines)
        self.assertEqual(self.market.requests, [])

    def test_only_the_last_limit_bars_are_delivered_and_a_second_request_is_not_answered(
        self,
    ) -> None:
        strategy = self.prepared()
        strategy.request_bars(strategy._bar_type, limit=20)
        strategy.clock.fire()
        self.assertEqual(len(strategy.fed[0]), 20)
        self.assertEqual(int(strategy.fed[0][-1].ts_event), END)
        strategy.request_bars(strategy._bar_type, limit=20)  # used once: no double feed
        self.assertEqual(len(strategy.requests), 1)
        strategy.clock.fire()
        self.assertEqual(len(strategy.fed), 1)

    def test_gap_and_tail_from_bybit_are_marked_in_the_log_line(self) -> None:
        strategy = self.prepared(
            self.catalog(without=(END - 20 * MIN, END - 18 * MIN), drop_tail=4)
        )
        strategy.on_start()
        strategy.clock.fire()
        self.assertEqual(len(strategy.fed[0]), COUNT)
        self.assertIn(f"Warm-up: {COUNT - 7} bars from catalog + 7 from Bybit", strategy.log.lines)

    def test_volume_prewarm_shortens_the_request_and_the_catalog_still_answers_it_once(
        self,
    ) -> None:
        # Patch 2.8: after a kline pre-warm the strategy asks for only the history up to the cut-over
        cls = make_strategy_class(vol=True)
        strategy = cls(NOW)
        plan, _ = cw.make_plan(strategy, NOW, warmup_bars=12_000)
        self.assertLess(plan.count, 200)
        pending = cw.begin(
            strategy,
            environment_ok=True,
            now_ns=NOW,
            warmup_bars=12_000,
            reader=catalog_reader(
                {"1-MINUTE": rows_of(self.minutes, END - plan.count * MIN, END - MIN)}
            ),
            fetch=self.market.fetch,
            clock=Clock(self.market),
        )
        pending.wait()
        pending.finish()
        strategy.request_bars(strategy._bar_type, limit=plan.count - 10)  # _warm_bars() after 2.8
        strategy.clock.fire()
        self.assertEqual(strategy.requests, [])
        self.assertEqual([len(b) for b in strategy.fed], [plan.count - 10])

    def test_a_larger_limit_than_prepared_keeps_the_original_request(self) -> None:
        strategy = self.prepared()
        strategy.request_bars(strategy._bar_type, limit=COUNT + 1)
        self.assertEqual(strategy.requests, [(BAR_TYPE, {"limit": COUNT + 1})])
        self.assertEqual(strategy.clock.alerts, [])
        self.assertTrue(any("catalog incomplete" in line for line in strategy.log.lines))

    def test_other_arguments_or_series_pass_through_untouched(self) -> None:
        strategy = self.prepared()
        strategy.request_bars(strategy._bar_type, start=None, limit=10)
        strategy.request_bars(f"{INST}-5-MINUTE-LAST-EXTERNAL", limit=10)
        self.assertEqual(len(strategy.requests), 2)
        self.assertIsNotNone(strategy._catalog_warmup.payload)  # still there for the real call
        strategy.request_bars(strategy._bar_type, limit=10)
        self.assertEqual(len(strategy.requests), 2)

    def test_the_first_bars_after_the_preparation_are_asked_from_the_data_client_and_merged(
        self,
    ) -> None:
        strategy = self.prepared()
        strategy.clock.now = NOW + 2 * MIN  # two more bars have closed by on_start
        strategy.on_start()
        self.assertEqual(strategy.requests, [(BAR_TYPE, {"limit": 3})])  # only the tail
        self.assertEqual(strategy.clock.alerts, [])
        tail = cw.make_bars(
            strategy,
            {"instrument": INST, "bar_type": BAR_TYPE},
            self.truth(END, END + MIN)[:2] + self.truth(END - MIN, END - MIN),
        )
        # the response may carry one older bar too; it is ignored
        strategy.on_historical_bars(sorted(tail, key=lambda b: int(b.ts_event)))
        self.assertEqual(len(strategy.fed), 1)
        stamps = [int(b.ts_event) for b in strategy.fed[0]]
        self.assertEqual(len(stamps), COUNT)
        self.assertEqual(stamps, [END + 2 * MIN - (COUNT - 1 - k) * MIN for k in range(COUNT)])
        self.assertIn(f"Warm-up: {COUNT - 2} bars from catalog + 2 from Bybit", strategy.log.lines)

    def test_an_incomplete_tail_is_replaced_by_the_full_original_request(self) -> None:
        strategy = self.prepared()
        strategy.clock.now = NOW + 2 * MIN
        strategy.on_start()
        only_one = cw.make_bars(
            strategy, {"instrument": INST, "bar_type": BAR_TYPE}, self.truth(END, END)
        )
        strategy.on_historical_bars(only_one)
        self.assertEqual(strategy.fed, [])  # nothing half-delivered
        self.assertEqual(strategy.requests[-1], (BAR_TYPE, {"limit": COUNT}))

    def test_stale_prepared_bars_keep_the_original_request(self) -> None:
        strategy = self.prepared()
        strategy.clock.now = NOW + (cw.MAX_TAIL_BARS + 2) * MIN
        strategy.on_start()
        self.assertEqual(strategy.requests, [(BAR_TYPE, {"limit": COUNT})])
        self.assertTrue(any("stale" in line for line in strategy.log.lines))

    def test_no_payload_logs_the_source_and_keeps_the_original_request(self) -> None:
        strategy = self.prepared(catalog_reader({}))
        self.assertIn("catalog has no bars", self.last_outcome)
        strategy.on_start()
        self.assertEqual(strategy.requests, [(BAR_TYPE, {"limit": COUNT})])
        self.assertIn("Warm-up: Bybit (catalog incomplete)", strategy.log.lines)

    def test_bybit_failing_falls_back_and_the_strategy_still_warms_up(self) -> None:
        self.market.error = True
        strategy = self.prepared(self.catalog(drop_tail=3))
        strategy.on_start()
        self.assertEqual(strategy.requests, [(BAR_TYPE, {"limit": COUNT})])
        self.assertIn("Warm-up: Bybit (catalog incomplete)", strategy.log.lines)

    def test_a_failing_alert_falls_back_to_the_original_request(self) -> None:
        strategy = self.prepared()
        strategy.clock.fail = True
        strategy.on_start()
        self.assertEqual(strategy.requests, [(BAR_TYPE, {"limit": COUNT})])
        self.assertEqual(strategy.fed, [])

    def test_a_strategy_stopped_before_the_alert_gets_nothing(self) -> None:
        strategy = self.prepared()
        strategy.on_start()
        strategy.running = False
        strategy.clock.fire()
        self.assertEqual(strategy.fed, [])

    def test_the_class_is_patched_once_and_an_unprepared_instance_is_untouched(self) -> None:
        strategy = self.prepared()
        cls = type(strategy)
        patched = cls.request_bars
        again = cls(NOW)
        cw.install(again, self.plan())
        self.assertIs(cls.request_bars, patched)
        other = make_strategy_class()(NOW)  # its own class, never prepared
        other.request_bars(other._bar_type, limit=5)
        self.assertEqual(other.requests, [(BAR_TYPE, {"limit": 5})])


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestSecondCandles(unittest.TestCase):
    BT = f"{INST}-5-SECOND-LAST-INTERNAL"
    STEP = 5 * SEC

    def stored(self, count: int, *, ends: int, skip: int | None = None) -> Any:
        rows = []
        price = 100.0
        for k in range(count):
            opened = ends - (count - k) * self.STEP
            price += 0.1
            if opened == skip:
                continue
            rows.append((opened + self.STEP, price, price + 0.2, price - 0.2, price + 0.1, 1.5))

        def read(bar_type: str, a: int, b: int) -> list:
            assert bar_type == self.BT
            return [r for r in rows if a <= r[0] <= b]

        return read

    def prepare(self, reader: Any, now: int = NOW) -> Any:
        strategy = make_strategy_class(self.BT)(now)
        pending = cw.begin(
            strategy,
            environment_ok=True,
            now_ns=NOW,
            warmup_bars=40,
            reader=reader,
            fetch=mock.Mock(side_effect=AssertionError("Bybit has no second candles")),
        )
        self.assertNotIsInstance(pending, str)
        pending.wait()
        pending.finish()
        return strategy

    def test_stored_candles_are_delivered_after_on_start(self) -> None:
        end = NOW // self.STEP * self.STEP - 10 * SEC
        strategy = self.prepare(self.stored(300, ends=end))
        strategy.on_start()
        self.assertEqual(strategy.requests, [])  # second candles never had a request
        strategy.clock.fire()
        self.assertEqual(len(strategy.fed), 1)
        bars = strategy.fed[0]
        self.assertEqual(len(bars), 45)  # WARMUP_BARS + 5
        stamps = [int(b.ts_event) for b in bars]
        self.assertEqual(stamps, list(range(stamps[0], stamps[0] + 45 * self.STEP, self.STEP)))
        self.assertEqual(stamps[-1], end)
        self.assertEqual(str(bars[0].bar_type), self.BT)

    def test_a_hole_keeps_only_the_contiguous_newest_run(self) -> None:
        end = NOW // self.STEP * self.STEP - 10 * SEC
        # a missing candle 20 candles back: the run is 19 candles, fewer than the 41 needed
        strategy = self.prepare(self.stored(300, ends=end, skip=end - 20 * self.STEP))
        strategy.on_start()
        self.assertEqual(strategy.clock.alerts, [])
        self.assertEqual(strategy.fed, [])

    def test_old_candles_are_not_used(self) -> None:
        end = NOW // self.STEP * self.STEP - 20 * 60 * SEC
        strategy = self.prepare(self.stored(300, ends=end))
        strategy.on_start()
        self.assertEqual(strategy.clock.alerts, [])

    def test_no_catalog_means_the_live_warmup_of_today(self) -> None:
        strategy = self.prepare(lambda *_a: [])
        strategy.on_start()
        self.assertEqual((strategy.clock.alerts, strategy.fed, strategy.requests), ([], [], []))

    def test_a_backtest_style_config_without_warmup_gets_nothing(self) -> None:
        end = NOW // self.STEP * self.STEP - 10 * SEC
        strategy = self.prepare(self.stored(300, ends=end))
        strategy.config.request_warmup = False
        strategy.on_start()
        self.assertEqual(strategy.clock.alerts, [])


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestThreadsAndDeadlines(Case):
    def test_the_worker_never_touches_the_strategy_and_the_hand_over_is_on_this_thread(
        self,
    ) -> None:
        threads: dict[str, int] = {}
        reader = self.catalog()

        def traced(bar_type: str, a: int, b: int) -> list:
            threads["read"] = threading.get_ident()
            return reader(bar_type, a, b)

        strategy = make_strategy_class()(NOW)
        set_threads: list[int] = []
        pending = cw.begin(
            strategy,
            environment_ok=True,
            now_ns=NOW,
            warmup_bars=WARM,
            reader=traced,
            fetch=self.market.fetch,
        )
        original = strategy._catalog_warmup.set_payload

        def spy(payload: Any) -> None:
            set_threads.append(threading.get_ident())
            original(payload)

        pending._set_fn = spy
        pending.wait()
        pending.finish()
        self.assertNotEqual(threads["read"], threading.get_ident())
        self.assertEqual(set_threads, [threading.get_ident()])

    def test_a_slow_catalog_never_blocks_longer_than_the_bound_and_leaves_the_strategy_alone(
        self,
    ) -> None:
        release = threading.Event()

        def slow(*_a: Any) -> list:
            release.wait(5)
            return []

        strategy = make_strategy_class()(NOW)
        pending = cw.begin(
            strategy,
            environment_ok=True,
            now_ns=NOW,
            warmup_bars=WARM,
            reader=slow,
            join_timeout=0.3,
        )
        began = time.monotonic()
        pending.wait()
        outcome = pending.finish()
        release.set()
        self.assertLess(time.monotonic() - began, 2.0)
        self.assertIn("timed out", outcome)
        strategy.on_start()
        self.assertEqual(strategy.requests, [(BAR_TYPE, {"limit": COUNT})])

    def test_parallel_preparations_of_the_multi_engine_stay_within_one_deadline(self) -> None:
        def slow(*_a: Any) -> list:
            time.sleep(0.4)
            return []

        preps = []
        for n in range(6):
            strategy = make_strategy_class()(NOW)
            pending = cw.begin(
                strategy,
                environment_ok=True,
                now_ns=NOW,
                warmup_bars=WARM,
                reader=slow,
                join_timeout=3.0,
            )
            preps.append((f"dep-{n}", pending))
        began = time.monotonic()
        run_node.finish_preps(preps, bound=3.0)
        took = time.monotonic() - began
        self.assertLess(took, 1.5)  # 6 x 0.4 s in parallel, not in sequence
        self.assertTrue(all(p.done() for _, p in preps))

    def test_the_single_engine_attach_never_raises(self) -> None:
        strategy = make_strategy_class()(NOW)
        out = cw.attach(
            strategy,
            environment_ok=True,
            now_ns=NOW,
            warmup_bars=WARM,
            reader=self.catalog(),
            fetch=self.market.fetch,
        )
        self.assertIn(f"{COUNT} bars from catalog + 0 from Bybit", out)
        bad = object()  # nothing like a strategy
        self.assertIsInstance(cw.attach(bad, environment_ok=True), str)


@unittest.skipUnless(
    HAVE_NAUTILUS and (GOLDEN / "ema_cross.py").is_file(),
    "needs the node image and the golden modules",
)
class TestCompiledStrategyPlans(unittest.TestCase):
    """
    The contract with the compiled modules: their own constants and plans give the counts.
    """

    def load(self, name: str) -> Any:
        spec = importlib.util.spec_from_file_location(f"golden_{name}", GOLDEN / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_plain_native_volume_and_second_goldens(self) -> None:
        base = f"{INST}-1-MINUTE-LAST-EXTERNAL"
        plain = self.load("ema_cross").create_strategy(INST, base, {})
        plan, why = cw.make_plan(plain, NOW)
        self.assertIsNotNone(plan, why)
        self.assertEqual(plan.count, self.load("ema_cross").WARMUP_BARS + 5)
        native = self.load("mtf_trend_filter").create_strategy(INST, base, {})
        plan, why = cw.make_plan(native, NOW)
        self.assertIsNotNone(plan, why)
        self.assertLess(
            plan.count, self.load("mtf_trend_filter").WARMUP_BARS
        )  # the klines carry the rest
        volume = self.load("vp_rolling").create_strategy(INST, base, {})
        plan, why = cw.make_plan(volume, NOW)
        self.assertTrue(plan is None or plan.count <= cw.MAX_BARS, why)
        seconds = self.load("ema_cross_5s").create_strategy(
            INST, f"{INST}-5-SECOND-LAST-INTERNAL", {}
        )
        plan, why = cw.make_plan(seconds, NOW)
        self.assertEqual(plan.kind, "second")


@unittest.skipUnless(
    HAVE_NAUTILUS and (GOLDEN / "ema_cross.py").is_file(),
    "needs the node image and the golden modules",
)
class TestOnARealSandboxNode(unittest.IsolatedAsyncioTestCase):
    """
    A compiled golden (`ema_cross`) on a REAL rc9 SANDBOX `LiveNode` (no exchange, no network) with a
    throw-away Parquet catalog: it warms up from the catalog, the Bybit fetcher is never called, and its
    indicators are ready. (The sandbox has no instruments, so the module's "instrument not in the cache ->
    stop" guard is switched off in this copy of the source, as in test_deployment_controller.)
    """

    async def test_ema_cross_warms_up_from_the_catalog_with_zero_bybit_calls(self) -> None:
        from nautilus_trader.common import Environment
        from nautilus_trader.live import LiveExecutionEngineConfig, LiveNode, LiveNodeConfig
        from nautilus_trader.model import Bar, BarType, Price, Quantity, TraderId
        from nautilus_trader.persistence import ParquetDataCatalog
        from test_platform import make_manifest

        import deployment as platform_deployment
        import manifest

        # stay away from a minute boundary: the prepared bars must be the freshest when on_start runs
        while not 6 < time.time() % 60 < 40:
            await asyncio.sleep(0.5)
        source = (
            (GOLDEN / "ema_cross.py")
            .read_text()
            .replace("if self.cache.instrument(self._instrument_id) is None:", "if False:", 1)
        )
        m = make_manifest(source=source, dry_run=True)
        m["strategy"]["graph_sha256"] = ""
        checked = manifest.validate_manifest(m)
        strategy = platform_deployment.create_strategy(checked)
        warm = (
            strategy.on_start.__globals__["WARMUP_BARS"]
            if False
            else cw._module_globals(strategy)["WARMUP_BARS"]
        )
        limit = warm + 5
        bar_type = BarType.from_str(BAR_TYPE)
        now = time.time_ns()
        end = (now - cw.SAFETY_NS) // MIN * MIN
        bars = []
        price = 100.0
        for k in range(400):  # far more than needed
            opened = end - (400 - k) * MIN
            price += 0.1 if k % 7 else -0.3
            bars.append(
                Bar(
                    bar_type,
                    Price(price, 1),
                    Price(price + 0.4, 1),
                    Price(price - 0.4, 1),
                    Price(price + 0.1, 1),
                    Quantity(2.5, 3),
                    opened + MIN,
                    opened + MIN,
                )
            )
        calls: list[str] = []

        def no_bybit(url: str, timeout: float) -> Any:
            calls.append(url)
            raise AssertionError("the catalog had everything: no Bybit call expected")

        with tempfile.TemporaryDirectory() as tmp:
            ParquetDataCatalog(tmp).write_bars(bars)
            outcome = cw.attach(
                strategy, environment_ok=True, instrument_id=INST, catalog_dir=tmp, fetch=no_bybit
            )
        self.assertIn(f"{limit} bars from catalog + 0 from Bybit", outcome)
        self.assertEqual(calls, [])

        node = LiveNode.build(
            "TEST",
            LiveNodeConfig(
                trader_id=TraderId("TESTER-026"),
                environment=Environment.SANDBOX,
                exec_engine=LiveExecutionEngineConfig(reconciliation=False),
                timeout_connection_secs=0,
                timeout_reconciliation_secs=0,
                timeout_portfolio_secs=0,
                timeout_disconnection_secs=0,
                delay_post_stop_secs=0,
                timeout_shutdown_secs=0,
            ),
        )
        handle = node.handle()
        node.add_strategy(strategy)
        task = asyncio.create_task(node.run_async())
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if strategy.is_running() and all(i.initialized for i in strategy._indicators):
                    break
                await asyncio.sleep(0.1)
            self.assertTrue(strategy.is_running())
            self.assertTrue(all(i.initialized for i in strategy._indicators))
            self.assertEqual(calls, [])
            self.assertIsNone(strategy._catalog_warmup.payload)  # used exactly once
        finally:
            handle.stop()
            await asyncio.wait_for(task, 30)
            node.dispose()
            node = handle = task = None
            gc.collect()


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestWiring(unittest.TestCase):
    """
    All three entry points start the catalog warm-up next to the 2.8 / 2.4d-2 preparations.
    """

    def test_the_multi_engine_start_up_and_the_controller_both_begin_it(self) -> None:
        import deployment_controller
        from test_deployment_controller import probe_manifest
        from test_deployment_engine import BTC, ETH
        from test_runtime import runtime_doc

        import manifest
        import settings

        with tempfile.TemporaryDirectory() as tmp:
            for n, coin in ((1, BTC), (2, ETH)):
                manifest.write_deployment(Path(tmp), probe_manifest(n, coin))
            entries = manifest.read_deployments(Path(tmp))
            cfg = settings.load_settings(
                {},
                runtime=runtime_doc("demo"),
                deployments=[e.manifest for e in entries if e.manifest],
            )
            seen: list[tuple[str, bool]] = []

            def spy(strategy: Any, *, environment_ok: bool, instrument_id: str, **_kw: Any) -> str:
                seen.append((instrument_id, environment_ok))
                return "spy"

            with mock.patch.object(cw, "begin", spy):
                run_node.prepare_multi(cfg, entries, set())
                self.assertEqual(sorted(i for i, _ in seen), sorted([BTC, ETH]))
                seen.clear()
                host = deployment_controller.NodeHost(
                    None,
                    deployment_controller.Context(
                        cfg=mock.Mock(paper=True, environment="testnet"),
                        deploy_dir=tmp,
                        gate=lambda *_a: ("loaded", None),
                        publish=lambda *_a: None,
                    ),
                )
                self.assertEqual(host.begin_prep(entries[0].manifest, object()), [])
                self.assertEqual(seen, [(BTC, True)])  # paper reads the mainnet market data


def write_klines(catalog_dir: str, now_ns: int, sizes_min: tuple[int, ...], days: int = 4) -> None:
    """
    A throw-away Parquet catalog with `days` of 1-minute klines ending at the last closed minute and the
    klines of every size in `sizes_min` aggregated from them (what the Data page / recorder would store).
    """
    import random

    from nautilus_trader.model import Bar, BarType, Price, Quantity
    from nautilus_trader.persistence import ParquetDataCatalog

    end = (now_ns - cw.SAFETY_NS) // MIN * MIN
    rng = random.Random(7)
    price = 100.0
    minutes: list[tuple] = []
    for k in range(days * 1440):
        o = price
        price = max(20.0, round(price + rng.gauss(0, 0.25), 1))
        hi = round(max(o, price) + abs(rng.gauss(0, 0.15)), 1)
        lo = round(min(o, price) - abs(rng.gauss(0, 0.15)), 1)
        minutes.append(
            (end - (days * 1440 - k) * MIN, o, hi, lo, price, round(rng.uniform(0.5, 9), 3))
        )
    catalog = ParquetDataCatalog(catalog_dir)
    for size_min in (1, *sizes_min):
        size = size_min * MIN
        name = {1: "1-MINUTE", 60: "1-HOUR", 240: "4-HOUR"}.get(size_min, f"{size_min}-MINUTE")
        bar_type = BarType.from_str(f"{INST}-{name}-LAST-EXTERNAL")
        groups: dict[int, list[tuple]] = {}
        for m in minutes:
            groups.setdefault(m[0] // size * size, []).append(m)
        bars = []
        for opened in sorted(groups):
            part = groups[opened]
            if len(part) != size_min or opened + size > end:
                continue
            bars.append(
                Bar(
                    bar_type,
                    Price(part[0][1], 1),
                    Price(max(p[2] for p in part), 1),
                    Price(min(p[3] for p in part), 1),
                    Price(part[-1][4], 1),
                    Quantity(sum(p[5] for p in part), 3),
                    opened + size,
                    opened + size,
                )
            )
        catalog.write_bars(bars)


@unittest.skipUnless(
    HAVE_NAUTILUS and (GOLDEN / "ema_cross.py").is_file(),
    "needs the node image and the golden modules",
)
class TestNoDoubleFeedOnARealSandboxNode(unittest.IsolatedAsyncioTestCase):
    """
    The 2.4d-2 native klines run together with the catalog warm-up on a compiled golden: the strategy still gets
    exactly ONE history delivery and its blocks are fed once. (A volume golden cannot start on the instrument-less
    sandbox: its pre-warm needs the tick size. The 2.8 case is covered by `TestDelivery.test_volume_...`.)
    """

    async def run_golden(
        self, name: str, catalog_sizes: tuple[int, ...]
    ) -> tuple[Any, list[int], list[str]]:
        from nautilus_trader.common import Environment
        from nautilus_trader.live import LiveExecutionEngineConfig, LiveNode, LiveNodeConfig
        from nautilus_trader.model import TraderId
        from test_platform import make_manifest

        import deployment as platform_deployment
        import manifest
        import native_warmup

        while not 6 < time.time() % 60 < 40:
            await asyncio.sleep(0.5)
        source = (
            (GOLDEN / f"{name}.py")
            .read_text()
            .replace("if self.cache.instrument(self._instrument_id) is None:", "if False:", 1)
        )
        m = make_manifest(source=source, dry_run=True)
        m["strategy"]["graph_sha256"] = ""
        strategy = platform_deployment.create_strategy(manifest.validate_manifest(m))
        calls: list[str] = []

        def no_bybit(url: str, timeout: float) -> Any:
            calls.append(url)
            raise AssertionError("the catalog had everything: no Bybit call expected")

        deliveries: list[int] = []
        cls = type(strategy)
        with tempfile.TemporaryDirectory() as tmp:
            write_klines(tmp, time.time_ns(), catalog_sizes)
            kw = {
                "environment_ok": True,
                "instrument_id": INST,
                "catalog_dir": tmp,
                "fetch": no_bybit,
            }
            outcomes = [
                vp.attach(strategy, **kw),
                native_warmup.attach(strategy, **kw),
                cw.attach(strategy, **kw),
            ]
        original = cls.on_historical_bars

        def counting(self: Any, bars: Any) -> Any:
            deliveries.append(len(list(bars)))
            return original(self, bars)

        cls.on_historical_bars = counting
        node = LiveNode.build(
            "TEST",
            LiveNodeConfig(
                trader_id=TraderId("TESTER-026"),
                environment=Environment.SANDBOX,
                exec_engine=LiveExecutionEngineConfig(reconciliation=False),
                timeout_connection_secs=0,
                timeout_reconciliation_secs=0,
                timeout_portfolio_secs=0,
                timeout_disconnection_secs=0,
                delay_post_stop_secs=0,
                timeout_shutdown_secs=0,
            ),
        )
        handle = node.handle()
        node.add_strategy(strategy)
        task = asyncio.create_task(node.run_async())
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if deliveries and all(i.initialized for i in strategy._indicators):
                    break
                await asyncio.sleep(0.1)
            await asyncio.sleep(0.5)  # a second delivery would show up now
            self.assertEqual(calls, [])
            self.assertTrue(all(i.initialized for i in strategy._indicators))
            ready = strategy
        finally:
            handle.stop()
            await asyncio.wait_for(task, 30)
            node.dispose()
            node = handle = task = None
            gc.collect()
        return ready, deliveries, outcomes

    async def test_native_klines_and_catalog_warmup_feed_once(self) -> None:
        strategy, deliveries, outcomes = await self.run_golden("mtf_trend_filter", (15, 60))
        self.assertIn("x", outcomes[1])  # the 2.4d-2 native klines were prepared
        self.assertIn("bars from catalog + 0 from Bybit", outcomes[2])
        self.assertEqual(len(deliveries), 1)
        self.assertIsNone(strategy._native)  # consumed by the one delivery
        plan = strategy.native_plan(time.time_ns())
        self.assertLess(deliveries[0], 419 + 5)  # not the whole aggregated history
        self.assertGreaterEqual(deliveries[0], plan["base_bars"])


class TestRefusedStartGetsNothing(unittest.TestCase):
    """
    Review fix: a strategy whose start the guard refused (or whose `on_start` failed) is inert and must not be
    fed stored second candles.
    """

    BT = f"{INST}-5-SECOND-LAST-INTERNAL"

    def prepared(self, fail: bool) -> Any:
        import deployment

        cls = make_strategy_class(self.BT)
        strategy_id = f"GraphStrategy-test-{id(cls)}"
        cls.strategy_id = strategy_id
        if fail:

            def boom(self: Any) -> None:
                raise RuntimeError("on_start exploded")

            cls.on_start = boom
        else:
            cls.on_start = lambda self: None
        cls.cache = None
        deployment.guard_on_start(cls, INST, require_instrument=True)
        strategy = cls(NOW)
        strategy.cache = mock.Mock()
        # fail=False: the instrument is missing from the cache (refused); fail=True: it is there, on_start raises
        strategy.cache.instrument.return_value = object() if fail else None
        strategy.cache.positions_open.return_value = []
        strategy.log.error = lambda text: None
        end = NOW // (5 * SEC) * (5 * SEC) - 10 * SEC
        rows = [(end - (299 - k) * 5 * SEC, 1.0, 1.1, 0.9, 1.0, 1.0) for k in range(300)]
        pending = cw.begin(
            strategy,
            environment_ok=True,
            now_ns=NOW,
            warmup_bars=40,
            reader=lambda bt, a, b: [r for r in rows if a <= r[0] <= b],
        )
        pending.wait()
        pending.finish()
        self.assertIsNotNone(strategy._catalog_warmup.payload)
        return strategy

    def test_a_refused_start_is_not_fed(self) -> None:
        strategy = self.prepared(fail=False)
        strategy.on_start()
        self.assertTrue(strategy._start_refused)
        self.assertIsNone(strategy._catalog_warmup.payload)
        self.assertEqual((strategy.clock.alerts, strategy.fed), ([], []))

    def test_a_start_that_raised_is_not_fed(self) -> None:
        strategy = self.prepared(fail=True)
        strategy.on_start()
        self.assertIn("exploded", strategy._start_refused)
        self.assertIsNone(strategy._catalog_warmup.payload)
        self.assertEqual((strategy.clock.alerts, strategy.fed), ([], []))


@unittest.skipUnless(
    HAVE_NAUTILUS and (GOLDEN / "ema_cross_5s.py").is_file(),
    "needs the node image and the golden modules",
)
class TestRefusedStartOnARealSandboxNode(unittest.IsolatedAsyncioTestCase):
    """
    The unmodified `ema_cross_5s` golden with a recent second-candle catalog on a SANDBOX node that has no
    instruments: the start guard (single `cache_only` and multi) refuses the start and nothing is delivered.
    """

    async def refused(self, cache_only: bool) -> None:
        from nautilus_trader.common import Environment
        from nautilus_trader.live import LiveExecutionEngineConfig, LiveNode, LiveNodeConfig
        from nautilus_trader.model import Bar, BarType, Price, Quantity, TraderId
        from nautilus_trader.persistence import ParquetDataCatalog
        from test_platform import make_manifest

        import deployment as platform_deployment
        import manifest

        bt = f"{INST}-5-SECOND-LAST-INTERNAL"
        m = make_manifest(
            source=(GOLDEN / "ema_cross_5s.py").read_text(), dry_run=True, bar_type=bt
        )
        m["strategy"]["graph_sha256"] = ""
        strategy = platform_deployment.create_strategy(
            manifest.validate_manifest(m), start_guard=True, cache_only=cache_only
        )
        warm = cw._module_globals(strategy)["WARMUP_BARS"]
        step = 5 * SEC
        end = (time.time_ns() - 10 * SEC) // step * step
        bar_type = BarType.from_str(bt)
        bars = [
            Bar(
                bar_type,
                Price(100.0, 1),
                Price(100.5, 1),
                Price(99.5, 1),
                Price(100.1, 1),
                Quantity(1.0, 3),
                end - (warm + 60 - k) * step,
                end - (warm + 60 - k) * step,
            )
            for k in range(warm + 60)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            ParquetDataCatalog(tmp).write_bars(bars)
            outcome = cw.attach(strategy, environment_ok=True, catalog_dir=tmp)
        self.assertIn("bars from catalog", outcome)
        self.assertIsNotNone(strategy._catalog_warmup.payload)
        delivered: list[int] = []
        cls = type(strategy)
        original = cls.on_historical_bars

        def counting(self: Any, b: Any) -> Any:
            delivered.append(len(list(b)))
            return original(self, b)

        cls.on_historical_bars = counting
        node = LiveNode.build(
            "TEST",
            LiveNodeConfig(
                trader_id=TraderId("TESTER-026"),
                environment=Environment.SANDBOX,
                exec_engine=LiveExecutionEngineConfig(reconciliation=False),
                timeout_connection_secs=0,
                timeout_reconciliation_secs=0,
                timeout_portfolio_secs=0,
                timeout_disconnection_secs=0,
                delay_post_stop_secs=0,
                timeout_shutdown_secs=0,
            ),
        )
        handle = node.handle()
        node.add_strategy(strategy)
        task = asyncio.create_task(node.run_async())
        try:
            await asyncio.sleep(1.5)
            self.assertTrue(node.is_running)
            self.assertTrue(strategy._start_refused)
            self.assertEqual(delivered, [])
            self.assertIsNone(strategy._catalog_warmup.payload)
        finally:
            handle.stop()
            await asyncio.wait_for(task, 30)
            node.dispose()
            node = handle = task = None
            gc.collect()

    async def test_single_engine_guard(self) -> None:
        await self.refused(cache_only=True)

    async def test_multi_engine_guard(self) -> None:
        await self.refused(cache_only=False)


if __name__ == "__main__":
    unittest.main()
