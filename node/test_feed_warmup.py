"""
Patch D45c: the live node's side of supplementary coins (Market bars blocks): the history preparation
(`feed_warmup`), the start refusals, the cut, the Kronos hub keyed by series, the status and the stale alert,
the capability, the old contracts, and "backtest equals live" on a real BacktestEngine.

Everything runs on fakes (the exchange of `test_volume_prewarm.FakeMarket`, an in-memory catalog): no Bybit,
no forecaster.

    docker run --rm --network none -v "$PWD:/repo:ro" -w /repo/node -e GOLDEN_DIR=/repo/platform/golden \
        ghcr.io/alertx1978/zevs-node:1.0.0 python -B -m unittest test_feed_warmup
"""

from __future__ import annotations

import gc
import importlib.util
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import weakref
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import feed_warmup as fw
import kronos_feed
from test_deployment_engine import EngineCase, FakePrep, dep
from test_kronos_feed import BAR_NS, HubCase, rows, wait_for
from test_volume_prewarm import MIDNIGHT, FakeMarket, aggregated, minute_klines

import deployment as platform_deployment
import native_warmup
import node_status
import volume_prewarm as vp

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/golden"))
NS = vp.NS
MIN = 60 * NS
HOUR = 60 * MIN
SOL, BTC, ETH = (f"{c}USDT-LINEAR.BYBIT" for c in ("SOL", "BTC", "ETH"))
NOW = MIDNIGHT + 10 * HOUR + 37 * MIN + 12 * NS  # 10:37:12


def load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"golden_{name}", GOLDEN / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def probe_strategy(options: dict[str, Any] | None = None) -> Any:
    module = load("feeds_probe")
    return module.create_strategy(SOL, module.BAR_TYPE, options or {})


class World:
    """
    Three coins' 1-minute markets (SOL traded, BTC and ETH read), the exchange that serves them and the
    catalog that holds some of them.
    """

    def __init__(self, start: int = MIDNIGHT - 3 * HOUR, count: int = 3 * 60 + 11 * 60) -> None:
        self.minutes = {
            "SOLUSDT": minute_klines(start, count, seed=3),
            "BTCUSDT": minute_klines(start, count, seed=5),
            "ETHUSDT": minute_klines(start, count, seed=9),
        }
        self.markets = {s: FakeMarket(m) for s, m in self.minutes.items()}
        self.urls: list[str] = []
        self.clock = 1000.0

    def fetch(self, url: str, timeout: float) -> Any:
        self.urls.append(url)
        symbol = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["symbol"][0]
        return self.markets[symbol].fetch(url, timeout)

    def now(self) -> float:
        return self.clock

    def catalog(self, bars: dict[str, tuple[int, int]]) -> Any:
        """
        A `Reader` holding, per bar type, the base bars whose open is in `(first, last)` (inclusive).
        """

        def read(bar_type: str, start: int, end: int) -> list:
            if bar_type not in bars:
                return []
            symbol = bar_type.split("-")[0]
            step = 5 * MIN if "-5-MINUTE-" in bar_type else MIN
            first, last = bars[bar_type]
            out = []
            opened = max(first, -(-(start - step) // step) * step)
            while opened <= last and opened + step <= end:
                if opened + step >= start:
                    k = aggregated(self.minutes[symbol], opened, step)
                    out.append((opened + step, k[2], k[3], k[4], k[5], k[6]))
                opened += step
            return out

        return read


def plan_for(strategy: Any, now: int = NOW) -> dict[str, Any]:
    return strategy.feeds_plan(now - 2 * NS)


class TestBuildPayload(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World()
        self.strategy = probe_strategy()
        self.plan = plan_for(self.strategy)

    def build(self, reader: Any = None, **kw: Any) -> Any:
        return fw.build_payload(
            self.plan,
            reader=reader or (lambda *a: []),
            fetch=self.world.fetch,
            clock=self.world.now,
            now_ns=lambda: NOW,
            **kw,
        )

    def full_catalog(self) -> Any:
        wide = (MIDNIGHT - 2 * HOUR, MIDNIGHT + 12 * HOUR)
        return self.world.catalog(
            {
                f"{BTC}-1-MINUTE-LAST-EXTERNAL": wide,
                f"{ETH}-5-MINUTE-LAST-EXTERNAL": wide,
            }
        )

    def test_the_plan_is_what_the_module_says(self) -> None:
        feeds = {f["feed"]: f for f in self.plan["feeds"]}
        self.assertEqual(feeds[1]["need"], 25)
        self.assertEqual(feeds[1]["bars"], 27)
        self.assertEqual(feeds[2]["bars"], 7)
        self.assertEqual(feeds[1]["cut_ns"], MIDNIGHT + 10 * HOUR + 37 * MIN)
        self.assertEqual(feeds[2]["cut_ns"], MIDNIGHT + 10 * HOUR + 35 * MIN)

    def test_catalog_alone_needs_no_network(self) -> None:
        payload, outcome, info = self.build(self.full_catalog())
        assert payload is not None
        self.assertEqual(self.world.urls, [])
        self.assertEqual(len(payload["feeds"][1]["bars"]), 27)
        self.assertEqual(len(payload["feeds"][2]["bars"]), 7)
        self.assertEqual(payload["feeds"][1]["bars"][-1][0], payload["feeds"][1]["cut_ns"])
        self.assertIn("catalog 27, Bybit 0", outcome)
        self.assertEqual([c["bybit"] for c in info["coins"]], [0, 0])

    def test_catalog_and_klines(self) -> None:
        first = MIDNIGHT + 10 * HOUR + 37 * MIN - 27 * MIN
        # the catalog holds only the older half of BTC's window: the rest comes from Bybit
        reader = self.world.catalog({f"{BTC}-1-MINUTE-LAST-EXTERNAL": (first, first + 13 * MIN)})
        payload, _outcome, info = self.build(reader)
        assert payload is not None
        btc = info["coins"][0]
        self.assertEqual((btc["catalog"] > 0, btc["bybit"] > 0), (True, True))
        self.assertEqual(btc["bars"], 27)
        self.assertTrue(any("BTCUSDT" in u for u in self.world.urls))

    def test_klines_only(self) -> None:
        payload, outcome, _info = self.build()
        assert payload is not None
        self.assertIn("catalog 0, Bybit 27", outcome)
        rows_ = payload["feeds"][1]["bars"]
        self.assertEqual([r[0] for r in rows_], sorted(r[0] for r in rows_))
        self.assertTrue(all(r[0] % MIN == 0 for r in rows_))

    def test_the_payload_is_accepted_by_the_compiled_strategy(self) -> None:
        payload, _o, _i = self.build()
        self.strategy.feeds_set(payload)
        accepted = self.strategy._feeds_accept(self.strategy._fd_payload)
        assert accepted is not None
        self.assertEqual({k: len(v) for k, v in accepted.items()}, {1: 27, 2: 7})

    def test_budget_exceeded_names_the_coin(self) -> None:
        old = fw.MAX_REQUESTS_PER_FEED
        self.addCleanup(setattr, fw, "MAX_REQUESTS_PER_FEED", old)
        fw.MAX_REQUESTS_PER_FEED = 0
        payload, outcome, _info = self.build()
        self.assertIsNone(payload)
        self.assertIn(BTC, outcome)
        self.assertIn("of the 25", outcome)

    def test_a_bybit_failure_names_the_coin(self) -> None:
        self.world.markets["BTCUSDT"].error = True
        payload, outcome, _info = self.build()
        self.assertIsNone(payload)
        self.assertIn(BTC, outcome)
        self.assertIn("OSError", outcome)

    def test_too_long_a_history_is_refused_with_the_figures(self) -> None:
        self.plan["feeds"][0]["need"] = 20000
        self.plan["feeds"][0]["bars"] = 20002
        payload, outcome, _info = self.build()
        self.assertIsNone(payload)
        self.assertIn("20,002", outcome)

    def test_two_holes_are_tolerated_three_are_not(self) -> None:
        cut = self.plan["feeds"][0]["cut_ns"]
        market = self.world.markets["BTCUSDT"]
        full = list(market.minutes)

        def without(*closes: int) -> None:
            drop = {c - MIN for c in closes}
            market.minutes = [m for m in full if m[0] not in drop]

        without(cut - 5 * MIN, cut - 9 * MIN)
        payload, _o, info = self.build()
        assert payload is not None
        self.assertEqual(info["coins"][0]["holes"], 2)
        self.assertEqual(len(payload["feeds"][1]["bars"]), 25)
        without(cut - 5 * MIN, cut - 9 * MIN, cut - 12 * MIN)
        payload, outcome, _i = self.build()
        self.assertIsNone(payload)
        self.assertIn("24 of the 25", outcome)

    def test_bad_rows_are_dropped_and_duplicates_collapse(self) -> None:
        good = self.full_catalog()
        cut = self.plan["feeds"][0]["cut_ns"]

        def dirty(bar_type: str, a: int, b: int) -> list:
            out = good(bar_type, a, b)
            if "BTCUSDT" in bar_type:
                last = out[-1]
                out = [*out[:-1], (last[0], float("nan"), last[2], last[3], last[4], last[5])]
                out.append((last[0] + 7, *last[1:]))  # off the grid
                out.append(out[0])  # a duplicate of the first stored row
            return out

        payload, _o, info = self.build(dirty)
        assert payload is not None
        bars = payload["feeds"][1]["bars"]
        self.assertEqual(len({b[0] for b in bars}), len(bars))
        self.assertTrue(all(b[0] % MIN == 0 and b[0] <= cut for b in bars))
        self.assertGreaterEqual(info["coins"][0]["bybit"], 1)  # the NaN row was refetched

    def test_the_cut_is_extended_by_the_bars_that_closed_meanwhile(self) -> None:
        later = NOW + 3 * MIN
        payload, outcome, info = fw.build_payload(
            self.plan,
            reader=self.full_catalog(),
            fetch=self.world.fetch,
            clock=self.world.now,
            now_ns=lambda: later,
        )
        assert payload is not None
        self.assertEqual(payload["feeds"][1]["cut_ns"], self.plan["feeds"][0]["cut_ns"] + 3 * MIN)
        self.assertEqual(len(payload["feeds"][1]["bars"]), 27)  # the oldest ones left the window
        self.assertEqual(info["coins"][0]["top_up_bars"], 3)
        self.assertIn("+3 newest", outcome)

    def test_a_failing_top_up_keeps_the_original_cut(self) -> None:
        later = NOW + 3 * MIN
        self.world.markets["BTCUSDT"].fail_after = 0
        payload, _o, _i = fw.build_payload(
            self.plan,
            reader=self.full_catalog(),
            fetch=self.world.fetch,
            clock=self.world.now,
            now_ns=lambda: later,
        )
        assert payload is not None
        self.assertEqual(payload["feeds"][1]["cut_ns"], self.plan["feeds"][0]["cut_ns"])

    def test_bad_plans(self) -> None:
        for bad in ({}, {"feeds": [{"feed": 1}]}):
            payload, outcome, _i = fw.build_payload(bad, reader=lambda *a: [])
            self.assertIsNone(payload)
            self.assertIn("not available", outcome)
        payload, outcome, _i = fw.build_payload({"feeds": []}, reader=lambda *a: [])
        self.assertIsNone(payload)


class TestBeginAndFinish(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World()
        self.strategy = probe_strategy()

    def begin(self, strategy: Any = None, **kw: Any) -> Any:
        args = {
            "environment_ok": True,
            "instrument_id": SOL,
            "now_ns": NOW,
            "now_fn": lambda: NOW,
            "reader": lambda *a: [],
            "fetch": self.world.fetch,
            "clock": self.world.now,
        }
        args.update(kw)
        return fw.begin(strategy or self.strategy, **args)

    def test_it_hands_the_payload_over_before_the_start(self) -> None:
        pending = self.begin()
        pending.wait()
        text = pending.finish()
        self.assertIn("BTCUSDT 1-MINUTE x27", text)
        self.assertIsNotNone(self.strategy._fd_payload)
        self.assertEqual(self.strategy._feed_node["history"]["gap_bars"], {1: 0, 2: 0})

    def test_the_plan_is_cut_two_seconds_back(self) -> None:
        planned: list[int] = []

        class Spy:
            def __init__(self, inner: Any) -> None:
                self.inner = inner

            def feeds_plan(self, ref: int) -> Any:
                planned.append(ref)
                return self.inner.feeds_plan(ref)

            def feeds_set(self, payload: Any) -> None:
                self.inner.feeds_set(payload)

        pending = self.begin(Spy(self.strategy))
        pending.wait()
        pending.finish()
        self.assertEqual(planned[0], NOW - 2 * NS)  # at the beginning ...
        self.assertEqual(len(planned), 2)  # ... and again right before the hand-over (the gap)

    def test_a_start_that_waited_reports_the_gap(self) -> None:
        later = [NOW]
        pending = self.begin(now_fn=lambda: later[0])
        pending.wait()
        later[0] = NOW + 2 * MIN
        text = pending.finish()
        self.assertEqual(self.strategy._feed_node["history"]["gap_bars"], {1: 2, 2: 0})
        self.assertIn("behind now", text)

    def test_a_coin_that_cannot_be_had_refuses_the_start_naming_it(self) -> None:
        self.world.markets["ETHUSDT"].error = True
        pending = self.begin()
        pending.wait()
        with self.assertRaises(fw.FeedStartError) as ctx:
            pending.finish()
        self.assertIn(ETH, str(ctx.exception))
        self.assertIn("was not started", str(ctx.exception))
        self.assertIsNone(self.strategy._fd_payload)  # nothing half-handed over

    def test_an_unknown_instrument_refuses_without_any_request(self) -> None:
        pending = self.begin(instrument_of=lambda text: None if text == ETH else object())
        pending.wait()
        with self.assertRaises(fw.FeedStartError) as ctx:
            pending.finish()
        self.assertIn(f"{ETH} (other coin of the strategy", str(ctx.exception))
        self.assertEqual(self.world.urls, [])

    def test_a_row_that_cannot_be_a_bar_refuses_the_start(self) -> None:
        class Inst:
            def make_price(self, v: float) -> Any:
                raise ValueError("precision")

            def make_qty(self, v: float) -> Any:
                return v

        pending = self.begin(instrument_of=lambda text: Inst())
        pending.wait()
        with self.assertRaises(fw.FeedStartError) as ctx:
            pending.finish()
        self.assertIn("cannot be turned into a bar", str(ctx.exception))

    def test_a_missed_deadline_refuses(self) -> None:
        pending = self.begin(
            fetch=lambda url, timeout: time.sleep(5), join_timeout=0.2, clock=time.monotonic
        )
        pending.wait()
        with self.assertRaises(fw.FeedStartError) as ctx:
            pending.finish()
        self.assertIn("did not arrive", str(ctx.exception))

    def test_other_environments_are_refused_plainly(self) -> None:
        pending = self.begin(environment_ok=False)
        with self.assertRaises(fw.FeedStartError) as ctx:
            pending.finish()
        self.assertIn("only paper and mainnet", str(ctx.exception))

    def test_a_flatten_only_start_skips_everything(self) -> None:
        out = self.begin(flatten_only=True)
        self.assertIsInstance(out, str)
        self.assertIn("flatten-only", out)
        self.assertEqual(self.world.urls, [])
        self.assertIsNone(self.strategy._fd_payload)

    def test_a_planning_error_becomes_a_refusal_never_an_exception(self) -> None:
        class Boom:
            def feeds_plan(self, ref: int) -> Any:
                raise RuntimeError("boom")

            def feeds_set(self, payload: Any) -> None: ...

        pending = self.begin(Boom())
        with self.assertRaises(fw.FeedStartError):
            pending.finish()


def fast_fetch(fail_first: int = 0) -> Any:
    """
    A cheap exchange for the big-history tests: every minute exists; answers like `/v5/market/kline`.
    """
    state: dict[str, Any] = {"fails": {}}
    urls: list[str] = []

    def fetch(url: str, timeout: float) -> Any:
        urls.append(url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}
        symbol = q["symbol"]
        if state["fails"].get(symbol, 0) < fail_first:
            state["fails"][symbol] = state["fails"].get(symbol, 0) + 1
            raise OSError("transient")
        lo, hi, limit = int(q["start"]), int(q["end"]), int(q["limit"])
        opens = list(range(-(-lo // 60_000) * 60_000, hi + 1, 60_000))[:limit]
        rows = [[str(o), "100", "101", "99", "100.5", "5", "0"] for o in opens]
        return {"retCode": 0, "retMsg": "OK", "result": {"list": list(reversed(rows))}}

    fetch.urls = urls  # type: ignore[attr-defined]
    return fetch


def big_plan(count: int, coins: int = 3) -> dict[str, Any]:
    cut = NOW // MIN * MIN
    return {
        "feeds": [
            {
                "feed": k + 1,
                "instrument_id": f"C{k}USDT-LINEAR.BYBIT",
                "bar_type": f"C{k}USDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
                "base_ns": MIN,
                "need": count - 2,
                "bars": count,
                "cut_ns": cut,
            }
            for k in range(coins)
        ]
    }


class TestBudgetAndRetry(unittest.TestCase):
    def build(self, plan: dict[str, Any], fetch: Any) -> Any:
        return fw.build_payload(
            plan,
            reader=lambda *a: [],
            fetch=fetch,
            clock=time.monotonic,
            now_ns=lambda: NOW,
        )

    def test_three_coins_of_the_most_history_always_fit_with_no_catalog(self) -> None:
        fetch = fast_fetch()
        payload, _outcome, info = self.build(big_plan(fw.MAX_HISTORY_BARS), fetch)
        assert payload is not None
        self.assertEqual([c["bars"] for c in info["coins"]], [fw.MAX_HISTORY_BARS] * 3)
        self.assertLessEqual(info["requests"], fw.MAX_REQUESTS)
        self.assertLessEqual(info["klines"], fw.MAX_KLINES)
        self.assertLessEqual(len(fetch.urls), 30)  # ten pages of 1,000 per coin

    def test_one_more_bar_than_the_limit_is_refused_with_the_figure(self) -> None:
        payload, outcome, _i = self.build(big_plan(fw.MAX_HISTORY_BARS + 1, 1), fast_fetch())
        self.assertIsNone(payload)
        self.assertIn("10,001", outcome)

    def test_one_transient_failure_is_retried_and_a_second_one_refuses(self) -> None:
        payload, _o, _i = self.build(big_plan(60, 2), fast_fetch(fail_first=1))
        self.assertIsNotNone(payload)
        payload, outcome, _i = self.build(big_plan(60, 2), fast_fetch(fail_first=2))
        self.assertIsNone(payload)
        self.assertIn("C0USDT", outcome)
        self.assertIn("transient", outcome)

    def test_the_budget_numbers_are_in_one_place(self) -> None:
        self.assertEqual(fw.MAX_HISTORY_BARS, 10000)
        self.assertGreaterEqual(fw.MAX_REQUESTS, 3 * (fw.MAX_HISTORY_BARS // 1000))
        self.assertGreaterEqual(fw.MAX_KLINES, 3 * fw.MAX_HISTORY_BARS)
        self.assertGreaterEqual(fw.DEADLINE_S, fw.MAX_REQUESTS * 0.5)


class TestStartTopUp(unittest.TestCase):
    """
    The cut is taken again when the strategy really starts (review round 1, B1).
    """

    def setUp(self) -> None:
        self.world = World()
        self.strategy = probe_strategy()
        saved = dict(fw.HOOKS)
        self.addCleanup(fw.HOOKS.update, saved)

    def hand_over(self, at: int) -> None:
        pending = fw.begin(
            self.strategy,
            environment_ok=True,
            now_ns=at,
            now_fn=lambda: at,
            reader=lambda *a: [],
            fetch=self.world.fetch,
            clock=self.world.now,
        )
        pending.wait()
        pending.finish()

    def start(self, at: int, fetch: Any = None) -> dict[str, Any]:
        fw.HOOKS.update(now=lambda: at, clock=self.world.now, fetch=fetch or self.world.fetch)
        return fw.start_top_up(self.strategy)

    def test_the_bars_that_closed_after_the_hand_over_are_added(self) -> None:
        self.hand_over(NOW)
        cut = self.strategy._fd_payload["feeds"][1]["cut_ns"]
        out = self.start(NOW + 70 * NS)
        self.assertEqual(out["start_top_up_bars"][1], 1)
        self.assertEqual(out["gap_bars"], {1: 0, 2: 0})
        payload = self.strategy._fd_payload["feeds"][1]
        self.assertEqual(payload["cut_ns"], cut + MIN)
        self.assertEqual(payload["bars"][-1][0], cut + MIN)
        self.assertEqual(len(payload["bars"]), 27)
        self.assertEqual(self.strategy._feed_node["history"]["gap_bars"], {1: 0, 2: 0})
        self.assertEqual(self.strategy._feed_node["history"]["start_top_up_bars"][1], 1)
        accepted = self.strategy._feeds_accept(self.strategy._fd_payload)
        assert accepted is not None
        self.assertEqual(len(accepted[1]), 27)

    def test_the_blind_spot_of_the_last_two_seconds_is_closed(self) -> None:
        # a bar closes at T; the hand-over is at T + 1.5 s (its cut is taken at now - 2 s, before T)
        t = NOW // MIN * MIN + MIN  # 10:38:00
        self.hand_over(t + int(1.5 * NS))
        self.assertEqual(self.strategy._fd_payload["feeds"][1]["cut_ns"], t - MIN)
        out = self.start(t + int(1.6 * NS))
        self.assertEqual(out["gap_bars"][1], 0)
        self.assertEqual(self.strategy._fd_payload["feeds"][1]["cut_ns"], t)

    def test_a_failing_fetch_publishes_the_gap_and_never_raises(self) -> None:
        self.hand_over(NOW)

        def down(url: str, timeout: float) -> Any:
            raise OSError("down")

        with self.assertLogs("feed_warmup", level="WARNING") as logs:
            out = self.start(NOW + 130 * NS, down)
        self.assertEqual(out["gap_bars"][1], 2)
        self.assertEqual(out["start_top_up_bars"][1], 0)
        self.assertIn("a hole", "".join(logs.output))
        self.assertEqual(self.strategy._feed_node["history"]["gap_bars"][1], 2)

    def test_a_gap_longer_than_the_top_up_is_a_published_hole(self) -> None:
        self.hand_over(NOW)
        out = self.start(NOW + 20 * MIN)
        self.assertEqual(out["start_top_up_bars"][1], 0)
        self.assertEqual(out["gap_bars"][1], 20)

    def test_a_bar_that_cannot_be_a_bar_is_not_appended(self) -> None:
        self.hand_over(NOW)

        class Inst:
            def make_price(self, v: float) -> Any:
                raise ValueError("no")

            def make_qty(self, v: float) -> Any:
                return v

        stub = SimpleNamespace(
            _fd_payload=self.strategy._fd_payload,
            _feed_node=self.strategy._feed_node,
            _flatten_only=False,
            feeds_plan=self.strategy.feeds_plan,
            _fd_ids=self.strategy._fd_ids,
            cache=SimpleNamespace(instrument=lambda i: Inst()),
        )
        fw.HOOKS.update(now=lambda: NOW + 70 * NS, clock=self.world.now, fetch=self.world.fetch)
        out = fw.start_top_up(stub)
        self.assertEqual(out["start_top_up_bars"][1], 0)
        self.assertEqual(out["gap_bars"][1], 1)

    def test_nothing_to_do_without_a_payload(self) -> None:
        self.assertEqual(fw.start_top_up(self.strategy), {"gap_bars": {}, "start_top_up_bars": {}})

    def test_the_wrapper_runs_before_on_start_and_installs_once(self) -> None:
        calls: list[str] = []

        class Dummy:
            _fd_payload = None

            def on_start(self) -> None:
                calls.append("original")

        fw.install_start_top_up(Dummy())
        wrapped = Dummy.on_start
        fw.install_start_top_up(Dummy())
        self.assertIs(Dummy.on_start, wrapped)
        Dummy().on_start()
        self.assertEqual(calls, ["original"])

    def test_finish_installs_it_on_the_strategys_class(self) -> None:
        self.hand_over(NOW)
        self.assertTrue(type(self.strategy).__dict__.get("_feed_start_wrapped"))


class TestOldContracts(unittest.TestCase):
    """
    A module without other coins (every golden but the feeds ones, and any stored v26 / v27 module) is left
    alone by every new helper; the old helpers still handle a module WITH other coins.
    """

    def test_modules_without_feeds_are_untouched(self) -> None:
        names = [p.stem for p in GOLDEN.glob("*.py") if not p.stem.startswith("feeds_")]
        self.assertGreater(len(names), 50)
        for name in names:
            module = load(name)
            strategy = module.create_strategy("BTCUSDT-LINEAR.BYBIT", module.BAR_TYPE, {})
            self.assertIsInstance(fw.begin(strategy, environment_ok=True), str, name)
            self.assertIsNone(fw.status(strategy), name)
            self.assertIsNone(
                platform_deployment.feed_instrument_problem(strategy, SimpleNamespace()), name
            )

    def test_a_v26_style_object_without_any_new_method(self) -> None:
        class Old:
            def native_plan(self, ref: int) -> dict:
                return {"slots": []}

        self.assertIsInstance(fw.begin(Old(), environment_ok=True), str)
        self.assertIsNone(fw.status(Old()))
        watch = fw.Watch()
        self.assertIsNone(watch.update(Old(), 1.0))
        self.assertIsNone(platform_deployment.feed_instrument_problem(Old(), SimpleNamespace()))

    def test_the_old_preparations_leave_a_feeds_module_alone(self) -> None:
        strategy = probe_strategy()
        for begin in (vp.begin, native_warmup.begin):
            out = begin(strategy, environment_ok=True, instrument_id=SOL)
            if not isinstance(out, str):
                out.wait()
                out.finish()
        self.assertIsNone(strategy._fd_payload)

    def test_the_capability_is_published(self) -> None:
        self.assertIn("extra_feeds", node_status.CAPABILITIES)
        self.assertIn("timeframe_blocks", node_status.CAPABILITIES)
        doc = node_status.build_status({}, None, {"state": "running"}, now=1.0)
        self.assertEqual(doc["capabilities"], ["timeframe_blocks", "extra_feeds"])


class TestInstrumentCheck(unittest.TestCase):
    def test_an_unknown_other_coin_is_named_and_a_known_one_passes(self) -> None:
        strategy = probe_strategy()
        have = {BTC}
        cache = SimpleNamespace(instrument=lambda i: object() if str(i) in have else None)
        problem = platform_deployment.feed_instrument_problem(strategy, cache)
        assert problem is not None
        self.assertIn(ETH, problem)
        have.add(ETH)
        self.assertIsNone(platform_deployment.feed_instrument_problem(strategy, cache))

    def test_a_flatten_only_strategy_needs_no_other_coin(self) -> None:
        strategy = probe_strategy({"flatten_only": True, "enable_orders": False})
        cache = SimpleNamespace(instrument=lambda i: None)
        self.assertIsNone(platform_deployment.feed_instrument_problem(strategy, cache))

    def test_the_start_guard_refuses_and_records_the_reason(self) -> None:
        refused: list[str] = []

        class Cls:
            def on_start(self) -> None:
                raise AssertionError("must not start")

        platform_deployment.guard_on_start(
            Cls, SOL, True, cache_only=True, on_failure=refused.append
        )
        started = probe_strategy()
        log = SimpleNamespace(error=lambda text: None)
        host = SimpleNamespace(
            strategy_id="S-1",
            cache=SimpleNamespace(instrument=lambda i: None if str(i) == ETH else object()),
            log=log,
            _fd_ids=started._fd_ids,
            _flatten_only=False,
        )
        Cls.on_start(host)
        self.assertEqual(len(refused), 1)
        self.assertIn(ETH, refused[0])
        self.assertEqual(host._start_refused, refused[0])
        platform_deployment.START_FAILURES.pop("S-1", None)


class TestKronosOnAnotherCoin(HubCase):
    def attach(self, hub: kronos_feed.KronosHub, instrument: str) -> tuple[Any, Any]:
        module = load("feeds_acceptance")
        strategy = module.create_strategy(instrument, module.BAR_TYPE, {})
        dep = {
            "instrument_id": instrument,
            "bar_type": module.BAR_TYPE,
            "deployment_id": "d-" + instrument[:3],
        }
        with tempfile.TemporaryDirectory() as tmp:
            feed = kronos_feed.attach(strategy, dep, hub=hub, deploy_dir=tmp)
        assert feed is not None
        return strategy, feed

    def test_a_block_on_another_coin_is_keyed_by_that_coins_series(self) -> None:
        hub, _server, _ = self.make_hub()
        _strategy, feed = self.attach(hub, SOL)
        self.assertEqual(feed.series_instrument(2), BTC)
        self.assertEqual(feed.series_bar_type(2), f"{BTC}-1-HOUR-LAST-EXTERNAL")
        self.assertEqual(feed.series[2]["interval"], "1-HOUR")
        self.assertEqual(feed.status()["coins"], {"2": BTC})

    def test_same_candles_of_two_coins_are_two_forecasts_and_one_coins_are_shared(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        a = hub.feed("a", SOL, f"{SOL}-1-MINUTE-LAST-EXTERNAL")
        a.series = {
            2: {
                "interval": "1-HOUR",
                "bar_ns": 3600 * NS,
                "trigger_ns": BAR_NS,
                "bar_type": f"{SOL}-1-HOUR-LAST-EXTERNAL",
            }
        }
        b = hub.feed("b", SOL, f"{SOL}-1-MINUTE-LAST-EXTERNAL")
        b.series = {
            2: {
                "interval": "1-HOUR",
                "bar_ns": 3600 * NS,
                "trigger_ns": BAR_NS,
                "bar_type": f"{BTC}-1-HOUR-LAST-EXTERNAL",
                "instrument_id": BTC,
            }
        }
        c = hub.feed("c", ETH, f"{ETH}-1-MINUTE-LAST-EXTERNAL")  # trades ETH, reads BTC too
        c.series = dict(b.series)
        window = [
            (k * 3600 * NS, 100.0 + k, 101.0 + k, 99.0 + k, 100.5 + k, 5.0) for k in range(16)
        ]
        server.gate = threading.Event()
        for feed in (a, b, c):
            feed.submit(2, window[-1][0], 16, 10, 1, 42, 3600 * NS, window)
        server.gate.set()
        wait_for(lambda: a.received == 1 and b.received == 1 and c.received == 1)
        self.assertEqual(len(server.posts()), 2)  # SOL's candles, BTC's candles (shared by b and c)

    def test_the_deadline_order_is_unchanged_for_a_block_on_another_coin(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        feed = hub.feed("d", SOL, f"{SOL}-1-MINUTE-LAST-EXTERNAL")
        feed.series = {
            2: {
                "interval": "1-HOUR",
                "bar_ns": 3600 * NS,
                "trigger_ns": BAR_NS,
                "bar_type": f"{BTC}-1-HOUR-LAST-EXTERNAL",
                "instrument_id": BTC,
            },
            3: {
                "interval": "1-MINUTE",
                "bar_ns": BAR_NS,
                "trigger_ns": 0,
                "bar_type": f"{BTC}-1-MINUTE-LAST-EXTERNAL",
                "instrument_id": BTC,
            },
        }
        self.assertEqual(feed.usable_ns(2, 0, 3600 * NS), 3600 * NS + BAR_NS)
        self.assertEqual(feed.usable_ns(3, 0, BAR_NS), 2 * BAR_NS)
        del server

    def test_a_main_coin_block_keeps_its_old_key(self) -> None:
        hub, _server, _ = self.make_hub()
        feed = hub.feed("m", SOL, f"{SOL}-1-MINUTE-LAST-EXTERNAL")
        self.assertEqual(feed.series_instrument(2), SOL)
        self.assertEqual(rows(2)[0][0] > 0, True)


class TestStatusAndAlert(unittest.TestCase):
    def setUp(self) -> None:
        self.strategy = probe_strategy()
        self.t0 = NOW
        for number, base in ((1, MIN), (2, 5 * MIN)):
            self.strategy._fd_last[number] = (NOW - 2 * NS) // base * base

    def at(self, minutes: float) -> tuple[float, int]:
        ns = NOW + int(minutes * MIN)
        return ns / NS, ns

    def test_a_strategy_without_other_coins_has_no_document(self) -> None:
        module = load("ema_cross")
        plain = module.create_strategy(SOL, module.BAR_TYPE, {})
        self.assertIsNone(fw.status(plain))

    def test_the_document(self) -> None:
        doc = fw.status(self.strategy, fw.Watch(), now_ns=NOW)
        assert doc is not None
        self.assertEqual(doc["state"], "ok")
        self.assertIsNone(doc["alert"])
        self.assertEqual([c["instrument_id"] for c in doc["coins"]], [BTC, ETH])
        self.assertEqual([c["behind_bars"] for c in doc["coins"]], [0, 0])
        for key in (
            "deferred",
            "timeouts",
            "ignored",
            "held",
            "held_dropped",
            "waiting_for_history",
        ):
            self.assertIn(key, doc)

    def test_a_stale_stream_raises_the_alert_and_bars_clear_it(self) -> None:
        watch = fw.Watch()
        s, ns = self.at(2)
        self.assertIsNone(watch.update(self.strategy, s, ns))  # 2 bars behind: not yet
        s, ns = self.at(3)
        text = watch.update(self.strategy, s, ns)
        assert text is not None
        self.assertIn("BTCUSDT: 3 bars behind", text)
        self.assertEqual(fw.status(self.strategy, watch, now_ns=ns)["state"], "stale")
        self.strategy._fd_last[1] = (ns - 2 * NS) // MIN * MIN  # bars flow again
        self.assertIsNone(watch.update(self.strategy, s, ns))
        self.assertEqual(fw.status(self.strategy, watch, now_ns=ns)["state"], "ok")

    def test_late_and_timed_out_bars_raise_it_and_the_window_clears_it(self) -> None:
        watch = fw.Watch()
        s, ns = self.at(0)
        self.assertIsNone(watch.update(self.strategy, s, ns))
        self.strategy._fd_late[1] = 2
        self.strategy._fd_timeouts = 1
        text = watch.update(self.strategy, s + 60, ns + MIN)
        assert text is not None
        self.assertIn("3 bars of the other coins were late or missing", text)
        # no growth for longer than the window: cleared
        self.strategy._fd_last[1] = ((ns + 20 * MIN) - 2 * NS) // MIN * MIN
        self.strategy._fd_last[2] = ((ns + 20 * MIN) - 2 * NS) // (5 * MIN) * 5 * MIN
        self.assertIsNone(watch.update(self.strategy, s + 1200, ns + 20 * MIN))

    def test_before_the_first_bar_nothing_is_stale(self) -> None:
        fresh = probe_strategy()
        s, ns = self.at(30)
        self.assertIsNone(fw.Watch().update(fresh, s, ns))


class TestEngineRecord(unittest.TestCase):
    def test_the_record_and_the_watchdog_publish_the_feeds(self) -> None:
        import deployment_engine as de

        strategy = probe_strategy()
        item = de.Item(
            deployment_id="d1", sha="x", manifest=None, state=de.STATE_LOADED, strategy=strategy
        )
        item.feed_watch = fw.Watch()
        doc = item.record()["feeds"]
        assert doc is not None
        self.assertEqual(doc["state"], "ok")
        item.feed_watch.alert = "no new bars from BTCUSDT: 4 bars behind"
        self.assertEqual(item.record()["feeds"]["state"], "stale")
        plain = de.Item(deployment_id="d2", sha="x", manifest=None, state=de.STATE_LOADED)
        self.assertIsNone(plain.record()["feeds"])


class RefusingPrep(FakePrep):
    def finish(self) -> str:
        raise fw.FeedStartError(
            f"{ETH}: only 3 of the 25 bars could be had; the strategy was not started"
        )


class TestStartRefusalInTheEngine(EngineCase):
    def test_a_refused_preparation_fails_the_start_with_the_message_and_nothing_starts(
        self,
    ) -> None:
        class Host(type(self.host)):
            def begin_prep(self, m: Any, strategy: Any) -> list[Any]:
                return [RefusingPrep(True, fw.LABEL)]

        self.host.__class__ = Host
        self.put(dep(1))
        self.tick(2)
        item = self.engine.items[dep(1)["deployment_id"]]
        self.assertEqual(item.state, "error")
        self.assertIn(ETH, item.error or "")
        self.assertIn("was not started", item.error or "")
        self.assertNotIn(("start", dep(1)["instrument_id"]), self.host.calls)

    def test_finish_preps_at_node_start_reports_the_refusal(self) -> None:
        import run_node

        ok = FakePrep(True)
        bad = RefusingPrep(True, fw.LABEL)
        refused = run_node.finish_preps([("a", ok), ("b", bad)], bound=1.0)
        self.assertEqual(list(refused), ["b"])
        self.assertIn(ETH, refused["b"])


class RefusedStrategy:
    """
    A stub module whose own start refused (`_fd_refused`, the flag the generated module sets).
    """

    def __init__(self, known: set[str], handed_over: bool = True) -> None:
        self._fd_refused = True
        self._fd_ids = {1: BTC, 2: ETH}
        self._feed_node = {"history": {}} if handed_over else None
        self.known = known
        self.cache = SimpleNamespace(
            instrument=lambda i: object() if str(i) in self.known else None
        )

    def feeds_plan(self, ref: int) -> dict[str, Any]:
        return {"feeds": [{"feed": 1, "instrument_id": BTC}, {"feed": 2, "instrument_id": ETH}]}


class TestTheModulesOwnRefusalIsReported(EngineCase):
    """
    Patch D45d, N3: a module that refuses its own start ends STOPPED with no evaluation; the engine must not
    list it as loaded.
    """

    def load_one(self) -> Any:
        self.put(dep(1))
        self.tick(2)
        self.assertEqual(self.state(1), "loaded")
        return self.engine.items[dep(1)["deployment_id"]]

    def test_the_reason_names_the_coin_and_the_item_is_an_error(self) -> None:
        item = self.load_one()
        sid = item.strategy_id
        item.strategy = RefusedStrategy({BTC})
        self.tick()  # seen
        self.assertEqual(
            self.state(1), "loaded"
        )  # the strategy's own stop has run by the next tick
        self.tick()  # acted on
        self.assertEqual(self.state(1), "error")
        self.assertIn(ETH, item.error or "")
        self.assertIn("nothing trades", item.error or "")
        self.assertIsNone(item.strategy)
        self.assertIn(("stop", sid), self.host.calls)
        record = item.record()
        self.assertEqual(record["state"], "error")
        self.assertEqual(record["error"], item.error)
        self.assertEqual(self.host.published[-1][0][0]["state"], "error")

    def test_without_a_handed_over_history_the_reason_says_so(self) -> None:
        item = self.load_one()
        item.strategy = RefusedStrategy({BTC, ETH}, handed_over=False)
        self.tick(2)
        self.assertEqual(self.state(1), "error")
        self.assertIn("never handed over", item.error or "")

    def test_a_healthy_strategy_and_one_without_other_coins_stay_loaded(self) -> None:
        item = self.load_one()
        item.strategy = probe_strategy()
        self.tick(3)
        self.assertEqual(self.state(1), "loaded")
        item.strategy = RefusedStrategy({BTC, ETH})
        item.strategy._fd_refused = False
        self.tick(3)
        self.assertEqual(self.state(1), "loaded")

    def test_a_failing_removal_is_reported_and_stuck(self) -> None:
        item = self.load_one()
        item.strategy = RefusedStrategy({BTC})
        self.host.fail_stop.add(dep(1)["instrument_id"])
        self.tick(2)
        self.assertEqual(item.state, "error")
        self.assertTrue(item.stuck)
        self.assertIn("removal failed", item.error or "")

    def test_the_flag_is_the_one_the_generated_module_sets(self) -> None:
        text = (GOLDEN / "feeds_probe.py").read_text()
        self.assertIn("self._fd_refused = False", text)
        self.assertIn("self._fd_refused = True", text)
        self.assertIsNone(fw.refusal(probe_strategy()))
        real = probe_strategy()
        stub = SimpleNamespace(
            _fd_refused=True,
            feeds_plan=real.feeds_plan,
            _fd_ids=real._fd_ids,
            cache=SimpleNamespace(instrument=lambda i: None),
            _feed_node=None,
        )
        self.assertIn(BTC, fw.refusal(stub) or "")

    def test_modules_without_other_coins_have_no_refusal(self) -> None:
        for name in [p.stem for p in GOLDEN.glob("*.py") if not p.stem.startswith("feeds_")][:40]:
            module = load(name)
            strategy = module.create_strategy("BTCUSDT-LINEAR.BYBIT", module.BAR_TYPE, {})
            self.assertIsNone(fw.refusal(strategy), name)
        self.assertIsNone(fw.refusal(None))
        self.assertIsNone(
            fw.refusal(SimpleNamespace(_fd_refused=object()))
        )  # a mock is not a refusal


class Timeline:
    """
    The clock of the start top-up tests: wall time (ns) and the monotonic clock move together; `sleep`
    moves them; the exchange costs `latency` seconds per request (never more than the timeout it is given,
    like a real client) and, like Bybit, serves a candle that closed less than `final_after` seconds ago
    with its volume still incomplete.
    """

    def __init__(self, world: World, now_ns: int) -> None:
        self.world = world
        self.now_ns = now_ns
        self.mono = 5000.0
        self.slept: list[float] = []
        self.latency = 0.0
        self.down = False
        self.final_after = 2.0
        self.urls: list[str] = []
        self.sleep_at_request: list[float] = []

    def now(self) -> int:
        return self.now_ns

    def clock(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.now_ns += int(seconds * NS)

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.advance(seconds)

    def fetch(self, url: str, timeout: float) -> Any:
        self.urls.append(url)
        self.sleep_at_request.append(sum(self.slept))
        if self.down or self.latency > timeout:
            self.advance(timeout)
            raise OSError("timed out")
        self.advance(self.latency)
        doc = self.world.fetch(url, timeout)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        size_ns = (
            next(sec for sec, (_, code) in vp.INTERVALS.items() if code == query["interval"][0])
            * NS
        )
        for row in doc["result"]["list"]:
            closes = int(row[0]) * 1_000_000 + size_ns
            if self.now_ns - closes < self.final_after * NS:
                row[5] = str(float(row[5]) / 2)  # not finalised yet: the volume is incomplete
        return doc


class TestStartTopUpIsBounded(unittest.TestCase):
    """
    Patch D45d, N1 (the loop is not blocked for long), N2 (an unfinished candle never stays) and the figures
    the first live start is judged by.
    """

    T = (
        NOW // (5 * MIN) * (5 * MIN) + 5 * MIN
    )  # 10:40:00, a boundary of both feeds (1 and 5 minutes)

    def setUp(self) -> None:
        self.world = World()
        saved = dict(fw.HOOKS)
        self.addCleanup(fw.HOOKS.update, saved)
        fw.reset_start_budget()
        self.addCleanup(fw.reset_start_budget)

    def handed_over(self, at: int) -> Any:
        strategy = probe_strategy()
        pending = fw.begin(
            strategy,
            environment_ok=True,
            now_ns=at,
            now_fn=lambda: at,
            reader=lambda *a: [],
            fetch=self.world.fetch,
            clock=self.world.now,
        )
        pending.wait()
        pending.finish()
        return strategy

    def timeline(self, at: int) -> Timeline:
        line = Timeline(self.world, at)
        fw.HOOKS.update(now=line.now, clock=line.clock, fetch=line.fetch, sleep=line.sleep)
        return line

    def truth(self, symbol: str, close: int, size: int = MIN) -> tuple:
        k = aggregated(self.world.minutes[symbol], close - size, size)
        return (close, k[2], k[3], k[4], k[5], k[6])

    # ---- N1 ------------------------------------------------------------------------------------
    def test_nothing_is_fetched_when_nothing_is_behind(self) -> None:
        strategy = self.handed_over(NOW)
        line = self.timeline(NOW + 1 * NS)
        out = fw.start_top_up(strategy)
        self.assertEqual(line.urls, [])
        self.assertEqual(out["gap_bars"], {1: 0, 2: 0})
        record = strategy._feed_node["history"]["start_top_up"]
        self.assertEqual(
            (record["note"], record["requests"], record["ms"], record["waited_ms"]),
            ("nothing to add", 0, 0, 0),
        )

    def test_one_start_never_blocks_longer_than_its_budget_even_with_a_slow_exchange(self) -> None:
        strategy = self.handed_over(NOW)
        line = self.timeline(NOW + 5 * MIN)  # BTC 5 bars behind, ETH 1
        line.latency = 0.7
        out = fw.start_top_up(strategy)
        record = strategy._feed_node["history"]["start_top_up"]
        self.assertLessEqual(record["ms"], int(fw.START_TOP_UP_BUDGET_S * 1000))
        self.assertEqual(out["start_top_up_bars"][1], 5)  # the first request fit
        self.assertEqual(out["gap_bars"], {1: 0, 2: 1})  # the second did not: a published hole
        self.assertEqual(len(line.urls), 2)
        self.assertEqual(line.slept, [])

    def test_the_retry_is_inside_the_same_budget(self) -> None:
        strategy = self.handed_over(NOW)
        line = self.timeline(NOW + 130 * NS)
        line.down = True  # every request times out at its timeout (the budget left)
        fw.start_top_up(strategy)
        record = strategy._feed_node["history"]["start_top_up"]
        self.assertLessEqual(record["ms"], 1000)
        self.assertLessEqual(len(line.urls), 2)
        self.assertEqual(strategy._feed_node["history"]["gap_bars"][1], 2)

    def test_a_node_start_with_many_deployments_blocks_five_seconds_at_the_very_most(self) -> None:
        strategies = [self.handed_over(NOW) for _ in range(8)]
        line = self.timeline(NOW + 130 * NS)
        line.down = True
        spent = []
        for strategy in strategies:
            fw.start_top_up(strategy)
            spent.append(strategy._feed_node["history"]["start_top_up"])
        self.assertLessEqual(sum(r["ms"] for r in spent), int(fw.START_BURST_BUDGET_S * 1000))
        skipped = [r for r in spent if r["note"].startswith("skipped")]
        self.assertEqual(
            len(skipped), 3
        )  # the first five used the budget, the rest fetched nothing
        self.assertTrue(all(r["requests"] == 0 and r["ms"] == 0 for r in skipped))
        for strategy in strategies:  # a hole, published, never blind trading
            self.assertEqual(strategy._feed_node["history"]["gap_bars"][1], 2)
        # a minute later the budget is back
        late = self.handed_over(NOW)
        line.advance(fw.START_BURST_WINDOW_S + 1)
        line.down = False
        fw.start_top_up(late)
        self.assertEqual(late._feed_node["history"]["gap_bars"][1], 0)

    def test_deployments_on_the_same_coins_fetch_them_once(self) -> None:
        strategies = [self.handed_over(NOW) for _ in range(8)]
        line = self.timeline(NOW + 130 * NS)
        for strategy in strategies:
            out = fw.start_top_up(strategy)
            self.assertEqual(out["gap_bars"], {1: 0, 2: 0})
            self.assertEqual(out["start_top_up_bars"][1], 2)
        self.assertEqual(len(line.urls), 1)  # BTC once; ETH (5-minute, nothing behind) not at all
        reused = strategies[-1]._feed_node["history"]["start_top_up"]
        self.assertEqual(reused["requests"], 0)

    def test_the_figures_are_published_and_logged(self) -> None:
        strategy = self.handed_over(NOW)
        self.timeline(NOW + 70 * NS)
        with self.assertLogs("feed_warmup", level="INFO") as logs:
            fw.start_top_up(strategy)
        history = strategy._feed_node["history"]
        self.assertEqual(history["start_top_up"]["requests"], 1)
        self.assertEqual(history["start_top_up"]["note"], "added what was missing")
        self.assertEqual(history["start_top_up_bars"][1], 1)
        text = "".join(logs.output)
        self.assertIn("start top-up: added what was missing", text)
        self.assertIn("1 request(s)", text)
        self.assertIn(" ms ", text)
        doc = fw.status(strategy)
        assert doc is not None
        self.assertEqual(doc["history"]["start_top_up"]["requests"], 1)

    # ---- N2 ------------------------------------------------------------------------------------
    def test_no_unfinished_candle_survives_at_any_start_offset(self) -> None:
        """
        Start the strategy at every offset from 0 to 5 s after a base bar closed, against an exchange that
        serves a candle closed less than 2 s ago with half its volume: every bar of every payload is the
        finished one and none is missing (the start waits for the newest bar to become 2 s old; the wait is
        counted in the shared budget).
        """
        waited_for = []
        for tenth in range(0, 51):
            offset = tenth / 10
            self.world = World()
            fw.reset_start_budget()
            strategy = self.handed_over(self.T - 30 * NS)
            line = self.timeline(self.T + int(offset * NS))
            out = fw.start_top_up(strategy)
            entry = strategy._fd_payload["feeds"][1]
            for row in entry["bars"]:
                self.assertEqual(tuple(row), self.truth("BTCUSDT", int(row[0])), offset)
            for row in strategy._fd_payload["feeds"][2]["bars"]:
                self.assertEqual(tuple(row), self.truth("ETHUSDT", int(row[0]), 5 * MIN), offset)
            self.assertEqual(out["gap_bars"], {1: 0, 2: 0}, offset)
            self.assertEqual(entry["cut_ns"], self.T, offset)
            if line.slept:
                waited_for.append(offset)
                self.assertAlmostEqual(line.slept[0], 2.0 - offset, places=6)
                self.assertGreaterEqual(min(line.sleep_at_request), line.slept[0] - 1e-9)
        self.assertEqual(waited_for, [x / 10 for x in range(0, 20)])

    def test_the_newest_bar_is_fetched_only_after_it_is_final(self) -> None:
        strategy = self.handed_over(self.T - 30 * NS)
        line = self.timeline(self.T + int(1.6 * NS))
        out = fw.start_top_up(strategy)
        self.assertEqual(out["gap_bars"], {1: 0, 2: 0})
        self.assertEqual(len(line.urls), 2)  # BTC and ETH both closed a bar at this instant
        for before in line.sleep_at_request:  # every request came after the wait
            self.assertAlmostEqual(before, 0.4, places=6)
        record = strategy._feed_node["history"]["start_top_up"]
        self.assertEqual(record["waited_ms"], 400)
        self.assertIn("waited 0.40 s", record["note"])
        self.assertEqual(
            tuple(strategy._fd_payload["feeds"][1]["bars"][-1]), self.truth("BTCUSDT", self.T)
        )

    def test_a_start_that_cannot_wait_leaves_the_young_bar_out_and_takes_the_older_ones(
        self,
    ) -> None:
        strategy = self.handed_over(self.T - 3 * MIN)
        line = self.timeline(self.T + int(0.3 * NS))
        fw.SPENT.add(line.clock(), 4.5)  # the burst has 0.5 s left: not enough for a 1.7 s wait
        out = fw.start_top_up(strategy)
        self.assertEqual(out["start_top_up_bars"][1], 3)  # every bar but the young one
        self.assertEqual(out["gap_bars"][1], 1)
        self.assertEqual(strategy._fd_payload["feeds"][1]["cut_ns"], self.T - MIN)
        self.assertEqual(line.slept, [])
        record = strategy._feed_node["history"]["start_top_up"]
        self.assertIn("left out", record["note"])
        for url in line.urls:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            self.assertLess(int(query["end"][0]) * 1_000_000, self.T - MIN + 1)

    def test_a_node_start_waits_once_for_every_deployment_and_counts_it(self) -> None:
        strategies = [self.handed_over(self.T - 30 * NS) for _ in range(8)]
        line = self.timeline(self.T)  # all start right at the boundary
        spent = []
        for strategy in strategies:
            out = fw.start_top_up(strategy)
            self.assertEqual(out["gap_bars"], {1: 0, 2: 0})
            spent.append(strategy._feed_node["history"]["start_top_up"])
        self.assertEqual(line.slept, [2.0])  # ONE wait: the clock moved for everybody after it
        self.assertEqual(spent[0]["waited_ms"], 2000)
        self.assertLessEqual(sum(r["ms"] for r in spent), int(fw.START_BURST_BUDGET_S * 1000))
        self.assertEqual(len(line.urls), 2)  # BTC and ETH once; the other seven reuse them

    # ---- B2: the budget is real time, whatever the exchange does ------------------------------------
    def test_a_fetch_that_ignores_its_timeout_cannot_hold_the_loop_longer_than_the_budget(
        self,
    ) -> None:
        strategy = self.handed_over(NOW)
        release = threading.Event()
        finished = threading.Event()

        def stuck(url: str, timeout: float) -> Any:
            release.wait(10)  # ignores `timeout`, like a server that sends a byte every so often
            doc = self.world.fetch(url, timeout)
            finished.set()
            return doc

        fw.HOOKS.update(
            now=lambda: NOW + 130 * NS, clock=time.monotonic, fetch=stuck, sleep=lambda s: None
        )
        began = time.monotonic()
        out = fw.start_top_up(strategy)
        took = time.monotonic() - began
        # bound on a busy host: the fetch would block 10 s; the cut-off is the budget (1 s), measured with the
        # monotonic clock around the call; 2.0 s still proves it (a missing cut-off takes 10 s)
        self.assertLess(took, 2.0)
        self.assertGreaterEqual(took, 0.9)
        record = strategy._feed_node["history"]["start_top_up"]
        self.assertLessEqual(record["ms"], 2000)
        self.assertIn("timed out", record["note"])
        self.assertEqual(out["gap_bars"][1], 2)  # published, never blind trading
        self.assertEqual(strategy._fd_payload["feeds"][1]["cut_ns"], NOW // MIN * MIN)
        # the real time spent is what the shared budget is charged
        self.assertLess(fw.SPENT.left(time.monotonic()), fw.START_BURST_BUDGET_S - 0.9)
        # the abandoned thread's late answer is DISCARDED: nothing of it is stored or reused
        release.set()
        self.assertTrue(finished.wait(5))
        time.sleep(0.05)
        self.assertEqual(fw.SPENT._klines, {})
        self.assertEqual(strategy._fd_payload["feeds"][1]["cut_ns"], NOW // MIN * MIN)

    def test_the_fetch_thread_touches_only_the_exchange_function(self) -> None:
        seen: list[str] = []

        def spy(url: str, timeout: float) -> Any:
            seen.append(threading.current_thread().name)
            return self.world.fetch(url, timeout)

        strategy = self.handed_over(NOW)
        fw.HOOKS.update(now=lambda: NOW + 70 * NS, clock=time.monotonic, fetch=spy)
        fw.start_top_up(strategy)
        self.assertEqual(seen, ["feed-top-up-fetch"])

    def test_the_start_delay_info_texts(self) -> None:
        probe = probe_strategy()
        self.assertEqual(
            fw.start_delay_info(probe, self.T + int(0.6 * NS)),
            (
                1.4,
                "starting in about 1.4 s: bars of BTCUSDT and ETHUSDT closed a moment ago and are not final yet",
            ),
        )
        self.assertEqual(
            fw.start_delay_info(probe, self.T + MIN - int(0.5 * NS)),
            (2.5, "starting in about 2.5 s: a bar of BTCUSDT is about to close"),
        )
        self.assertEqual(fw.start_delay_info(probe, self.T + 30 * NS), (0.0, ""))
        self.assertEqual(fw.start_delay_info(None, self.T), (0.0, ""))

    def test_one_start_is_cut_at_exactly_the_request_budget_on_the_fake_clock(self) -> None:
        self.assertEqual(fw.START_TOP_UP_BUDGET_S, 1.0)
        strategy = self.handed_over(NOW)
        line = self.timeline(NOW + 130 * NS)  # BTC two bars behind
        line.latency = (
            5.0  # an answer that would take 5 s: the timeout it is given is the budget left
        )
        out = fw.start_top_up(strategy)
        record = strategy._feed_node["history"]["start_top_up"]
        self.assertEqual(record["ms"], 1000)
        self.assertEqual(record["waited_ms"], 0)
        self.assertEqual(len(line.urls), 1)
        self.assertEqual(out["gap_bars"][1], 2)  # published
        self.assertEqual(record["note"], "nothing could be fetched")

    def test_the_start_delay(self) -> None:
        hour = 3600 * NS
        stub = SimpleNamespace(feeds_plan=lambda ref: {"feeds": [{"base_ns": hour}]})
        self.assertAlmostEqual(fw.start_delay_s(stub, 7 * hour + int(0.5 * NS)), 1.5)
        self.assertEqual(fw.start_delay_s(stub, 7 * hour + 2 * NS), 0.0)
        self.assertEqual(
            fw.start_delay_s(stub, 7 * hour + 1800 * NS), 0.0
        )  # the length of the bar is irrelevant
        self.assertAlmostEqual(fw.start_delay_s(stub, 7 * hour), 2.0)
        probe = probe_strategy()
        self.assertAlmostEqual(
            fw.start_delay_s(probe, self.T + 1 * NS), 1.0
        )  # 1- and 5-minute coins
        self.assertEqual(fw.start_delay_s(probe, self.T + MIN + 5 * NS), 0.0)
        # the lead: a start so close BEFORE a boundary that it could cross it is deferred past it (+ 2 s)
        self.assertAlmostEqual(fw.start_delay_s(probe, self.T + MIN - int(0.5 * NS)), 2.5)
        self.assertEqual(fw.start_delay_s(probe, self.T + MIN - int(1.5 * NS)), 0.0)
        self.assertAlmostEqual(
            fw.start_delay_s(stub, 8 * hour - int(0.25 * NS)), 2.25
        )  # a 1-hour coin too
        flat = SimpleNamespace(feeds_plan=stub.feeds_plan, _flatten_only=True)
        self.assertEqual(fw.start_delay_s(flat, 7 * hour), 0.0)
        self.assertEqual(fw.start_delay_s(SimpleNamespace(), 7 * hour), 0.0)
        self.assertEqual(fw.start_delay_s(None, 7 * hour), 0.0)

    def test_the_ones_that_are_old_enough_are_not_waited_for(self) -> None:
        strategy = self.handed_over(self.T - 30 * NS)
        line = self.timeline(self.T + 2 * NS)
        out = fw.start_top_up(strategy)
        self.assertEqual(out["gap_bars"], {1: 0, 2: 0})
        self.assertEqual(line.slept, [])


class FeedHost:
    """
    The engine's host for the deferral tests: the deployment on SOL gets a real strategy with other coins whose
    history was handed over (as the node does while it prepares) and whose `start` runs the start top-up against
    the timeline's exchange; every other deployment is a plain fake.
    """

    def __init__(self, base: Any, world: World, line: "Timeline") -> None:
        self.base = base
        self.world = world
        self.line = line
        self.top_ups: dict[str, dict[str, Any]] = {}
        self.started_at: dict[str, int] = {}
        self.start_takes = (
            0.0  # seconds the registration + start take (the clock moves inside `start`)
        )
        self.strategies: dict[str, Any] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self.base, name)

    def build(self, m: dict[str, Any]) -> tuple[Any, Any]:
        if m["instrument_id"] != SOL:
            return self.base.build(m)
        strategy = probe_strategy()
        now = self.line.now_ns
        pending = fw.begin(
            strategy,
            environment_ok=True,
            now_ns=now,
            now_fn=lambda: now,
            reader=lambda *a: [],
            fetch=self.world.fetch,
            clock=self.world.now,
        )
        pending.wait()
        pending.finish()
        self.strategies[m["deployment_id"]] = strategy
        return strategy, None

    def begin_prep(self, m: dict[str, Any], strategy: Any) -> list[Any]:
        if m["instrument_id"] == SOL:
            return [FakePrep(True)]
        return self.base.begin_prep(m, strategy)

    def start(self, m: dict[str, Any], strategy: Any) -> str:
        if m["instrument_id"] != SOL:
            return self.base.start(m, strategy)
        self.base.calls.append(("start", m["instrument_id"]))
        self.line.advance(self.start_takes)
        self.started_at[m["deployment_id"]] = self.line.now_ns
        self.top_ups[m["deployment_id"]] = fw.start_top_up(strategy)
        return "GraphStrategy-" + m["slot"]


class TestARuntimeStartIsDeferredNotBlocked(unittest.TestCase):
    """
    Patch D45d, B1: at a runtime deploy the engine keeps ONE strategy that reads other coins `loading` until the
    newest bar of each of them closed at least 2 s ago, so the start top-up finds only final bars: no hole, no
    unfinished candle, no wait on the loop. Every other deployment is not delayed.
    """

    T = TestStartTopUpIsBounded.T

    def setUp(self) -> None:
        import deployment_engine as engine_mod
        from test_deployment_engine import FakeHost, open_gate

        saved = dict(fw.HOOKS)
        self.addCleanup(fw.HOOKS.update, saved)
        fw.reset_start_budget()
        self.addCleanup(fw.reset_start_budget)
        self.engine_mod, self.FakeHost, self.open_gate = engine_mod, FakeHost, open_gate

    def run_at(self, offset: float, start_takes: float = 0.0) -> dict[str, Any]:
        from manifest import write_deployment

        world = World()
        line = Timeline(world, self.T + int(offset * NS))
        fw.HOOKS.update(now=line.now, clock=line.clock, fetch=line.fetch, sleep=line.sleep)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        host = FeedHost(self.FakeHost(), world, line)
        host.start_takes = start_takes
        engine = self.engine_mod.Engine(Path(tmp.name), host, self.open_gate, min_readd_secs=0)
        feed_dep, plain_dep = dep(1, SOL), dep(2, ETH)
        write_deployment(Path(tmp.name), feed_dep)
        write_deployment(Path(tmp.name), plain_dep)
        feed_id, plain_id = feed_dep["deployment_id"], plain_dep["deployment_id"]
        log: list[tuple[int, str, str, str | None]] = []
        for tick in range(12):
            engine.tick()
            f, p = engine.items.get(feed_id), engine.items.get(plain_id)
            log.append(
                (tick, f.state if f else "", p.state if p else "", f.start_wait if f else None)
            )
            if f is not None and f.state == "loaded":
                break
            line.advance(1.0)  # one engine tick is about a second
        return {
            "log": log,
            "host": host,
            "item": engine.items[feed_id],
            "feed_id": feed_id,
            "line": line,
            "world": world,
            "engine": engine,
        }

    def truth(self, world: World, symbol: str, close: int, size: int = MIN) -> tuple:
        k = aggregated(world.minutes[symbol], close - size, size)
        return (close, k[2], k[3], k[4], k[5], k[6])

    def test_a_start_at_every_offset_ends_with_no_hole_and_only_final_rows(self) -> None:
        for quarter in range(0, 21):  # 0.0 .. 5.0 s after a boundary of both coins
            offset = quarter / 4
            r = self.run_at(offset)
            item, host = r["item"], r["host"]
            self.assertEqual(item.state, "loaded", offset)
            started = host.started_at[r["feed_id"]]
            self.assertGreaterEqual(
                started - self.T, 2 * NS, offset
            )  # the start came 2 s after the boundary
            out = host.top_ups[r["feed_id"]]
            self.assertEqual(out["gap_bars"], {1: 0, 2: 0}, offset)
            strategy = host.strategies[r["feed_id"]]
            history = strategy._feed_node["history"]["start_top_up"]
            self.assertEqual(history["waited_ms"], 0, offset)  # nothing waited on the loop
            self.assertEqual(strategy._fd_payload["feeds"][1]["cut_ns"], self.T, offset)
            for row in strategy._fd_payload["feeds"][1]["bars"]:
                self.assertEqual(tuple(row), self.truth(r["world"], "BTCUSDT", int(row[0])), offset)
            for row in strategy._fd_payload["feeds"][2]["bars"]:
                self.assertEqual(
                    tuple(row), self.truth(r["world"], "ETHUSDT", int(row[0]), 5 * MIN), offset
                )
            self.assertIsNone(item.start_wait, offset)
            self.assertIsNone(item.record()["start_wait"], offset)

    def test_the_item_stays_loading_while_the_delay_is_above_zero_and_says_why(self) -> None:
        r = self.run_at(0.25)
        states = {tick: (feed, plain, text) for tick, feed, plain, text in r["log"]}
        # tick 0 adds the items, tick 1 is the first that may start them: 0.25 + 1 s later the bar is 1.25 s old
        self.assertEqual(states[1][0], "loading")
        self.assertEqual(
            states[1][2],
            "starting in about 0.8 s: bars of BTCUSDT and ETHUSDT closed a moment ago and are not final yet",
        )
        self.assertEqual(r["log"][-1][1], "loaded")
        self.assertGreaterEqual(len(r["log"]), 3)

    def test_other_deployments_are_not_delayed(self) -> None:
        r = self.run_at(0.0)
        waiting = [entry for entry in r["log"] if entry[1] == "loading"]
        self.assertTrue(waiting)
        for tick, feed, plain, _text in r["log"]:
            if feed == "loading" and tick >= 1:
                self.assertEqual(plain, "loaded", tick)  # the plain deployment trades meanwhile

    def test_a_check_just_before_a_boundary_is_deferred_past_it_and_the_start_never_sleeps(
        self,
    ) -> None:
        # tick 1 checks at B - 0.05 s; the registration and start take 0.1 s, so an unguarded start would run its
        # `on_start` at B + 0.05 s and (as a node start would) sleep ~2 s on the loop
        boundary = self.T + MIN
        r = self.run_at(boundary / NS - self.T / NS - 0.05 - 1.0, start_takes=0.1)
        self.assertEqual(r["item"].state, "loaded")
        started = r["host"].started_at[r["feed_id"]]
        self.assertGreaterEqual(started - boundary, 2 * NS)
        strategy = r["host"].strategies[r["feed_id"]]
        record = strategy._feed_node["history"]["start_top_up"]
        self.assertEqual(record["waited_ms"], 0)
        self.assertEqual(r["line"].slept, [])
        self.assertEqual(r["host"].top_ups[r["feed_id"]]["gap_bars"], {1: 0, 2: 0})
        self.assertTrue(strategy._fd_runtime_start)
        self.assertIsNotNone(r["log"][1][3])  # tick 1: loading, with the reason

    def test_a_start_that_crosses_a_boundary_anyway_never_sleeps_and_publishes_the_hole(
        self,
    ) -> None:
        # checked at B - 1.5 s (outside the lead: not deferred), but the start takes 1.6 s: it crosses B
        boundary = self.T + MIN
        r = self.run_at(boundary / NS - self.T / NS - 1.5 - 1.0, start_takes=1.6)
        self.assertEqual(r["item"].state, "loaded")
        strategy = r["host"].strategies[r["feed_id"]]
        record = strategy._feed_node["history"]["start_top_up"]
        self.assertEqual(record["waited_ms"], 0)
        self.assertEqual(r["line"].slept, [])
        self.assertIn("start crossed a boundary", record["note"])
        self.assertEqual(r["host"].top_ups[r["feed_id"]]["gap_bars"][1], 1)

    def test_a_node_start_strategy_has_no_runtime_mark(self) -> None:
        strategy = probe_strategy()
        self.assertFalse(getattr(strategy, "_fd_runtime_start", False))

    def test_the_wait_text_says_which_case_it_is(self) -> None:
        boundary = self.T + MIN
        r = self.run_at(boundary / NS - self.T / NS - 0.5 - 1.0)  # tick 1 checks at B - 0.5 s
        self.assertEqual(
            r["log"][1][3], "starting in about 2.5 s: a bar of BTCUSDT is about to close"
        )
        self.assertEqual(r["item"].state, "loaded")

    def test_a_strategy_started_long_after_a_boundary_is_not_delayed_at_all(self) -> None:
        r = self.run_at(30.0)
        self.assertEqual([entry[1] for entry in r["log"]][-1], "loaded")
        self.assertEqual(len(r["log"]), 2)  # add, then start
        self.assertTrue(all(entry[3] is None for entry in r["log"]))


# ---- backtest equals live -----------------------------------------------------------------------
def make_inst(symbol: str, tick: str = "0.10") -> Any:
    from nautilus_trader.model import (
        CryptoPerpetual,
        Currency,
        InstrumentId,
        Money,
        Price,
        Quantity,
        Symbol,
    )

    usdt = Currency.from_str("USDT")
    return CryptoPerpetual(
        instrument_id=InstrumentId.from_str(f"{symbol}-LINEAR.BYBIT"),
        raw_symbol=Symbol(symbol),
        base_currency=Currency.from_str("BTC"),
        quote_currency=usdt,
        settlement_currency=usdt,
        is_inverse=False,
        price_precision=2,
        size_precision=3,
        price_increment=Price.from_str(tick),
        size_increment=Quantity.from_str("0.001"),
        ts_event=0,
        ts_init=0,
        multiplier=Quantity.from_int(1),
        lot_size=Quantity.from_str("0.001"),
        max_quantity=Quantity.from_str("1500.000"),
        min_quantity=Quantity.from_str("0.001"),
        min_notional=Money.from_str("5.00000000 USDT"),
        max_price=Price.from_str("1999999.80"),
        min_price=Price.from_str("0.01"),
        margin_init=Decimal("0.1"),
        margin_maint=Decimal("0.1"),
    )


def to_bars(inst: Any, interval: str, klines: list[tuple]) -> list[Any]:
    """
    Nautilus bars of the given klines `(open_ns, size_ns, o, h, l, c, v)`, closing at open + size.
    """
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    bar_type = BarType.from_str(f"{inst.id}-{interval}-LAST-EXTERNAL")
    out = []
    for opened, size, o, h, lo, c, v in klines:
        ts = opened + size
        out.append(
            Bar(
                bar_type,
                Price(o, 2),
                Price(h, 2),
                Price(lo, 2),
                Price(c, 2),
                Quantity(v, 3),
                ts,
                ts,
            )
        )
    return out


def klines_of(minutes: list, size: int, first: int, last: int) -> list[tuple]:
    return [aggregated(minutes, o, size) for o in range(first, last, size)]


class TestBacktestEqualsLive(unittest.TestCase):
    """
    The same multi-coin candle stream through the backtest path (the whole history from the first bar, the
    payload cut from the first bar's open, the feeds' bars as data) and through the LIVE path (the node's
    preparation from a fake exchange handed over right before the start, a main history, live bars only after
    the start): the held values of every block and the indicator gate are identical at every evaluation after
    the start, including the first ones.
    """

    START = MIDNIGHT + 60 * MIN  # the instant of the (simulated) live start
    END = MIDNIGHT + 180 * MIN

    def setUp(self) -> None:
        self.world = World(start=MIDNIGHT - 60 * MIN, count=6 * 60)
        self.sol, self.btc, self.eth = (
            make_inst("SOLUSDT", "0.01"),
            make_inst("BTCUSDT"),
            make_inst("ETHUSDT"),
        )
        m = self.world.minutes
        first = MIDNIGHT - 60 * MIN
        self.sol_bars = to_bars(self.sol, "1-MINUTE", klines_of(m["SOLUSDT"], MIN, first, self.END))
        self.btc_bars = to_bars(self.btc, "1-MINUTE", klines_of(m["BTCUSDT"], MIN, first, self.END))
        self.eth_bars = to_bars(
            self.eth, "5-MINUTE", klines_of(m["ETHUSDT"], 5 * MIN, first, self.END)
        )

    def engine(self) -> Any:
        from nautilus_trader.backtest import BacktestEngine
        from nautilus_trader.common import LoggerConfig, LogLevel
        from nautilus_trader.config import BacktestEngineConfig
        from nautilus_trader.execution import DefaultFillModel, MakerTakerFeeModel
        from nautilus_trader.model import AccountType, Money, OmsType, TraderId, Venue

        engine = BacktestEngine(
            BacktestEngineConfig(
                trader_id=TraderId.from_str("BACKTESTER-001"),
                logging=LoggerConfig(stdout_level=LogLevel.ERROR, is_colored=False),
            )
        )
        usdt = self.sol.quote_currency
        engine.add_venue(
            venue=Venue("BYBIT"),
            oms_type=OmsType.NETTING,
            account_type=AccountType.MARGIN,
            starting_balances=[Money.from_decimal(Decimal(10000), usdt)],
            base_currency=usdt,
            default_leverage=Decimal(1),
            fee_model=MakerTakerFeeModel(
                maker_rate=Decimal("0.0002"), taker_rate=Decimal("0.00055")
            ),
            fill_model=DefaultFillModel(prob_fill_on_limit=1.0, prob_slippage=0.0, random_seed=42),
        )
        for inst in (self.sol, self.btc, self.eth):
            engine.add_instrument(inst)
        return engine

    def play(
        self, *, live: bool, early_ns: int = 0, fail_start: bool = False
    ) -> list[dict[str, Any]]:
        module = load("feeds_probe")
        cls = module.GraphStrategy
        evals: list[dict[str, Any]] = []
        original = cls._evaluate

        def spy(this: Any, bar: Any, trade: bool) -> None:
            names = [n for n in dir(this) if n.startswith("_f") and n[2:3].isdigit()]
            evals.append(
                {
                    "ts": int(bar.ts_event),
                    "vals": {n: getattr(this, n) for n in names},
                    "ready": all(i.initialized for i in this._indicators),
                }
            )
            original(this, bar, trade)

        cls._evaluate = spy
        original_start = cls.on_start
        try:
            engine = self.engine()
            strategy = module.create_strategy(
                SOL, module.BAR_TYPE, {"enable_orders": False, "request_warmup": live}
            )
            if live:
                cls.request_bars = lambda this, *a, **k: None  # the node answers it itself
                sol_before = [b for b in self.sol_bars if int(b.ts_event) <= self.START]
                history = sol_before[-module.WARMUP_BARS :]

                def start(this: Any) -> None:
                    original_start(this)
                    this.on_historical_bars(history)

                cls.on_start = start
                # the node's preparation from the fake exchange (nothing in the catalog), the cut taken
                # right at the start: now = START + 2 s
                now = self.START + 2 * NS - early_ns  # the hand-over is `early_ns` before the start
                out = fw.attach(
                    strategy,
                    environment_ok=True,
                    instrument_id=SOL,
                    now_ns=now,
                    now_fn=lambda: now,
                    reader=lambda *a: [],
                    fetch=self.world.fetch,
                    clock=self.world.now,
                )
                self.assertIn("BTCUSDT", out)
                # the strategy starts at START + 2 s: the top-up of the guarded on_start asks the exchange then
                at_start = self.START + 2 * NS
                saved = dict(fw.HOOKS)
                self.addCleanup(fw.HOOKS.update, saved)

                def failing(url: str, timeout: float) -> Any:
                    raise OSError("network down")

                fw.HOOKS.update(
                    now=lambda: at_start,
                    clock=self.world.now,
                    fetch=failing if fail_start else self.world.fetch,
                )
                self.last_strategy = strategy
                for data in (self.btc_bars, self.eth_bars, self.sol_bars):
                    engine.add_data([b for b in data if int(b.ts_event) > self.START])
            else:
                first_open = int(self.sol_bars[0].ts_event) - MIN
                plan = strategy.feeds_plan(first_open)
                payload: dict[str, Any] = {"feeds": {}}
                for f in plan["feeds"]:
                    series = self.btc_bars if f["feed"] == 1 else self.eth_bars
                    cut = f["cut_ns"]
                    hist = [b for b in series if int(b.ts_event) <= cut][-f["bars"] :]
                    payload["feeds"][f["feed"]] = {
                        "cut_ns": cut,
                        "bars": [
                            [
                                int(b.ts_event),
                                float(b.open),
                                float(b.high),
                                float(b.low),
                                float(b.close),
                                float(b.volume),
                            ]
                            for b in hist
                        ],
                    }
                strategy.feeds_set(payload)
                for data in (self.btc_bars, self.eth_bars, self.sol_bars):
                    engine.add_data(
                        [b for b in data if int(b.ts_event) > plan["feeds"][0]["cut_ns"]]
                    )
            engine.add_strategy(strategy)
            engine.run(end=int(self.sol_bars[-1].ts_init) + 2 * NS)
            engine.dispose()
        finally:
            cls._evaluate = original
            cls.on_start = original_start
            if live:
                cls.request_bars = type(strategy).__mro__[1].request_bars
        return evals

    def compare(self, early_ns: int = 0) -> None:
        backtest = [e for e in self.play(live=False) if e["ts"] > self.START]
        live = [e for e in self.play(live=True, early_ns=early_ns) if e["ts"] > self.START]
        # an exponential average remembers its whole past, so only its presence is compared (the windowed
        # averages are exact: the D45a contract); find the EMA field and the one derived from it (mix2) from the module text
        import re

        ema: set[str] = set()
        pending = False
        for line in (GOLDEN / "feeds_probe.py").read_text().splitlines():
            if re.match(r"\s*# node (ema: |calculus: mix2)", line):
                pending = True
            elif pending and (m := re.search(r"\bo(\d+)_\w+", line)):
                ema.add(f"_f{m.group(1)}_value")
                pending = False
        self.assertTrue(ema)
        self.assertGreater(len(backtest), 100)
        self.assertEqual([e["ts"] for e in live], [e["ts"] for e in backtest])
        for a, b in zip(backtest, live, strict=True):
            self.assertEqual(a["ready"], b["ready"], a["ts"])
            self.assertEqual(a["vals"].keys(), b["vals"].keys())
            for name, value in a["vals"].items():
                other = b["vals"][name]
                if name in ema:
                    self.assertEqual(value is None, other is None, f"{name} at {a['ts']}")
                    continue
                if isinstance(value, float) and isinstance(other, float):
                    self.assertAlmostEqual(value, other, places=6, msg=f"{name} at {a['ts']}")
                else:
                    self.assertEqual(value, other, f"{name} at {a['ts']}")
        self.assertTrue(
            backtest[0]["ready"]
        )  # the first evaluation after the start already has every value
        self.assertTrue(any(v is not None for v in backtest[0]["vals"].values()))

    def test_the_block_outputs_are_identical_at_every_evaluation_after_the_start(self) -> None:
        self.compare()

    def test_a_history_handed_over_70_and_130_seconds_before_the_start_is_topped_up(self) -> None:
        # a node start: the history was prepared before the node connected; the guarded on_start asks for the
        # bars that closed meanwhile (review round 1, B1)
        for early in (70 * NS, 130 * NS):
            self.compare(early)
            gap = self.last_strategy._feed_node["history"]
            self.assertEqual(gap["gap_bars"], {1: 0, 2: 0}, early)
            self.assertEqual(gap["start_top_up_bars"], {1: 3 if early == 130 * NS else 2, 2: 1})

    def test_a_failing_fetch_at_the_start_publishes_the_gap_and_the_strategy_still_runs(
        self,
    ) -> None:
        live = self.play(live=True, early_ns=130 * NS, fail_start=True)
        after = [e for e in live if e["ts"] > self.START]
        self.assertGreater(len(after), 100)  # started anyway: a hole, not blind trading
        history = self.last_strategy._feed_node["history"]
        self.assertGreater(history["gap_bars"][1], 0)
        self.assertEqual(history["start_top_up_bars"][1], 0)


class TestThreads(unittest.TestCase):
    def test_the_worker_never_touches_the_strategy(self) -> None:
        touched: list[str] = []

        class Strategy:
            def feeds_plan(self, ref: int) -> Any:
                touched.append(threading.current_thread().name)
                return probe_strategy().feeds_plan(ref)

            def feeds_set(self, payload: Any) -> None:
                touched.append(threading.current_thread().name)

        world = World()
        pending = fw.begin(
            Strategy(),
            environment_ok=True,
            now_ns=NOW,
            now_fn=lambda: NOW,
            reader=lambda *a: [],
            fetch=world.fetch,
            clock=world.now,
        )
        pending.wait()
        pending.finish()
        self.assertEqual(set(touched), {threading.current_thread().name})

    def test_the_cost_of_a_status_read_is_small(self) -> None:
        strategy = probe_strategy()
        started = time.perf_counter()
        for _ in range(500):
            fw.status(strategy, fw.Watch(), now_ns=NOW)
        self.assertLess((time.perf_counter() - started) / 500, 0.005)


# ---- Patch D47, item 1: the hole of a start that crossed a boundary is closed afterwards ---------------------------
def put_a_cache_on(strategy: Any) -> None:
    """
    The probe strategy is not registered with a trader: give its class the instruments of the three coins.
    """
    insts = {f"{s}USDT-LINEAR.BYBIT": make_inst(f"{s}USDT") for s in ("SOL", "BTC", "ETH")}
    type(strategy).cache = property(
        lambda self: SimpleNamespace(instrument=lambda iid: insts.get(str(iid)))
    )


def like_on_start(strategy: Any, wait: bool = False) -> None:
    """
    What the module's own `on_start` does with the handed-over history (validate, make real bars) and what
    follows it: replay it at once, or keep the rows while the strategy waits for the traded coin's history.
    """
    rows = strategy._feeds_accept(strategy._fd_payload)
    strategy._fd_payload = None
    strategy._fd_wait = wait
    strategy._fd_rows = strategy._feeds_real(rows)
    strategy._feeds_begin()


def finish_request_threads(release: threading.Event | None = None) -> None:
    """
    End of a test: let a stuck request go, wait for the request threads and collect garbage HERE, so that no
    strategy is ever dropped by the collector on a request thread (rc9's Strategy is unsendable).
    """
    if release is not None:
        release.set()
    for thread in threading.enumerate():
        if thread.name == "feed-heal-fetch":
            thread.join(5)
    gc.collect()


def settle(strategy: Any) -> None:
    """
    Wait for the daemon threads of the late-bar requests (the tests' fetch answers at once or is released).
    """
    heal = getattr(strategy, "_feed_heal", None)
    for c in list(heal.coins if heal else []):
        if c.request is not None:
            c.request.thread.join(5)


class TestAStartThatCrossedABoundaryIsHealed(unittest.TestCase):
    """
    Patch D47, item 1: a runtime start that crosses a boundary leaves the young bar of each coin with that
    boundary out (a published one-bar hole). The bar is now fetched once it is final, off the loop, and handed to
    the strategy on the loop while it still precedes the first live bar of its series; otherwise the hole stays as
    published.
    """

    T = TestStartTopUpIsBounded.T  # 10:40:00, a boundary of the 1-minute and the 5-minute coin

    def setUp(self) -> None:
        self.world = World()
        saved = dict(fw.HOOKS)
        self.addCleanup(fw.HOOKS.update, saved)
        fw.reset_start_budget()
        self.addCleanup(fw.reset_start_budget)
        self.requests: list[tuple[str, float]] = []
        self.release = threading.Event()
        self.addCleanup(finish_request_threads, self.release)

    def crossed(
        self, start_after: float = 0.1, wait: bool = False, boundary: int | None = None
    ) -> tuple[Any, Timeline]:
        """
        A runtime start at `T + start_after` s whose history was handed over 1 s before the boundary: both coins
        miss the bar that closed at T (a published hole of 1 each); the module then starts (`like_on_start`).
        """
        pending = probe_strategy()
        put_a_cache_on(pending)
        edge = self.T if boundary is None else boundary
        at = edge - NS
        prep = fw.begin(
            pending,
            environment_ok=True,
            now_ns=at,
            now_fn=lambda: at,
            reader=lambda *a: [],
            fetch=self.world.fetch,
            clock=self.world.now,
        )
        prep.wait()
        prep.finish()
        line = Timeline(self.world, edge + int(start_after * NS))
        recording = line.fetch

        def fetch(url: str, timeout: float) -> Any:
            self.requests.append((urllib.parse.urlparse(url).query, timeout))
            return recording(url, timeout)

        fw.HOOKS.update(now=line.now, clock=line.clock, fetch=fetch, sleep=line.sleep)
        pending._fd_runtime_start = True
        out = fw.start_top_up(pending)
        self.assertEqual(out["gap_bars"], {1: 1, 2: 1} if boundary is None else {1: 1, 2: 0})
        like_on_start(pending, wait)
        gc.collect()  # a strategy is never dropped by the collector on a request thread (rc9: unsendable)
        return pending, line

    def history(self, strategy: Any) -> dict[str, Any]:
        return strategy._feed_node["history"]

    def tick_at(
        self, strategy: Any, line: Timeline, age: float, boundary: int | None = None
    ) -> bool:
        """
        Move the fake clock to `age` seconds after the boundary and look once (the loop's tick).
        """
        target = (self.T if boundary is None else boundary) + int(age * NS)
        line.mono += (target - line.now_ns) / NS
        line.now_ns = target
        return fw.heal_tick(strategy)

    def test_a_bar_that_is_final_is_added_and_the_status_says_so(self) -> None:
        strategy, line = self.crossed()
        published = dict(self.history(strategy)["start_top_up"])
        calls: list[tuple[int, Any, bool, int]] = []
        original = strategy._feed_process
        strategy._feed_process = lambda n, b, live: (
            calls.append((n, b, live, threading.get_ident())),
            original(n, b, live),
        )[1]
        self.assertFalse(self.tick_at(strategy, line, 1.9))  # not final yet: nothing is asked for
        self.assertEqual(self.requests, [])
        self.assertFalse(
            self.tick_at(strategy, line, 2.0)
        )  # the requests start; the tick does not wait
        self.assertEqual(len(self.requests), 2)
        settle(strategy)
        self.assertTrue(self.tick_at(strategy, line, 2.0))
        self.assertEqual(self.history(strategy)["gap_bars"], {1: 0, 2: 0})
        self.assertEqual(self.history(strategy)["start_top_up_bars"], {1: 1, 2: 1})
        note = self.history(strategy)["start_top_up"]["note"]
        self.assertTrue(note.startswith(published["note"]))
        self.assertIn("the bar of BTCUSDT that closed at", note)
        self.assertIn("the bar of ETHUSDT that closed at", note)
        self.assertIn("added 2.0 s after it closed", note)
        self.assertEqual(
            {k: v for k, v in self.history(strategy)["start_top_up"].items() if k != "note"},
            {k: v for k, v in published.items() if k != "note"},
        )
        self.assertEqual(strategy._fd_last, {1: self.T, 2: self.T})
        # the bar is the final candle, in order, as history (not live), on THIS thread
        self.assertEqual([(n, live) for n, _b, live, _t in calls], [(1, False), (2, False)])
        self.assertEqual({t for *_x, t in calls}, {threading.get_ident()})
        bar = calls[0][1]
        truth = self.world_truth("BTCUSDT", self.T, MIN)
        self.assertEqual(int(bar.ts_event), self.T)
        self.assertAlmostEqual(float(bar.close), truth[4], places=1)
        self.assertAlmostEqual(float(bar.volume), truth[5], places=2)
        self.assertIsNone(strategy._feed_heal)  # nothing left to do
        self.assertFalse(fw.heal_tick(strategy))
        self.assertEqual(self.requests.__len__(), 2)  # nothing more was asked for
        coins = fw.status(strategy)
        assert coins is not None
        self.assertEqual(coins["history"]["gap_bars"], {1: 0, 2: 0})

    def world_truth(self, symbol: str, close: int, size: int) -> tuple:
        k = aggregated(self.world.minutes[symbol], close - size, size)
        return (close, k[2], k[3], k[4], k[5], k[6])

    def test_the_hole_before_the_fix_was_only_published_and_never_closed(self) -> None:
        # the start alone leaves the hole: nothing but the heal can change it
        strategy, _line = self.crossed()
        self.assertEqual(self.history(strategy)["gap_bars"], {1: 1, 2: 1})
        self.assertIn("start crossed a boundary", self.history(strategy)["start_top_up"]["note"])
        self.assertEqual(strategy._fd_last, {1: self.T - MIN, 2: self.T - 5 * MIN})

    def test_a_candle_the_exchange_does_not_serve_yet_is_asked_for_again_a_second_later(
        self,
    ) -> None:
        strategy, line = self.crossed()
        first = {"left": 2}  # the first answer of each coin carries no candle
        real_fetch = fw.HOOKS["fetch"]

        def empty_first(url: str, timeout: float) -> Any:
            doc = real_fetch(url, timeout)
            if first["left"] > 0:
                first["left"] -= 1
                doc["result"]["list"] = []
            return doc

        fw.HOOKS["fetch"] = empty_first
        self.tick_at(strategy, line, 2.0)
        settle(strategy)
        self.assertFalse(self.tick_at(strategy, line, 2.0))  # the answers are read: no candle
        self.assertEqual(self.history(strategy)["gap_bars"], {1: 1, 2: 1})
        self.assertFalse(self.tick_at(strategy, line, 2.5))  # too early for the second try
        self.assertEqual(len(self.requests), 2)
        self.tick_at(strategy, line, 3.1)
        settle(strategy)
        self.assertEqual(len(self.requests), 4)
        self.assertTrue(self.tick_at(strategy, line, 3.1))
        self.assertEqual(self.history(strategy)["gap_bars"], {1: 0, 2: 0})
        self.assertEqual(strategy._fd_last, {1: self.T, 2: self.T})

    def test_a_request_that_times_out_leaves_the_hole_exactly_as_published(self) -> None:
        strategy, line = self.crossed()
        published = {
            "gap_bars": dict(self.history(strategy)["gap_bars"]),
            "bars": dict(self.history(strategy)["start_top_up_bars"]),
            "record": dict(self.history(strategy)["start_top_up"]),
        }

        def stuck(url: str, timeout: float) -> Any:
            self.release.wait(10)
            raise OSError("stuck")

        fw.HOOKS["fetch"] = stuck
        began = time.monotonic()
        self.assertFalse(self.tick_at(strategy, line, 2.0))
        self.assertLess(time.monotonic() - began, 0.5)  # starting the requests never waits
        self.assertFalse(self.tick_at(strategy, line, 2.5))  # still inside the second
        self.assertFalse(self.tick_at(strategy, line, 3.0))  # no answer by the deadline: abandoned
        self.assertFalse(
            self.tick_at(strategy, line, 3.1)
        )  # the coin's second is spent: no more tries
        self.assertIsNone(strategy._feed_heal)
        self.release.set()  # a late answer (an error here) is never read
        for thread in threading.enumerate():
            if thread.name == "feed-heal-fetch":
                thread.join(5)
        self.assertEqual(self.history(strategy)["gap_bars"], published["gap_bars"])
        self.assertEqual(self.history(strategy)["start_top_up_bars"], published["bars"])
        self.assertEqual(self.history(strategy)["start_top_up"], published["record"])
        self.assertEqual(strategy._fd_last, {1: self.T - MIN, 2: self.T - 5 * MIN})
        self.assertEqual(len(self.requests), 0)  # the stuck fetch never reached the exchange

    def test_a_late_answer_is_discarded(self) -> None:
        strategy, line = self.crossed()
        real_fetch = fw.HOOKS["fetch"]

        def slow(url: str, timeout: float) -> Any:
            doc = real_fetch(url, 0.0)
            line.advance(5.0)  # the answer comes after the deadline, on the fake clock
            return doc

        fw.HOOKS["fetch"] = slow
        self.tick_at(strategy, line, 2.0)
        settle(strategy)
        self.assertFalse(self.tick_at(strategy, line, 7.5))
        self.assertEqual(self.history(strategy)["gap_bars"], {1: 1, 2: 1})
        self.assertEqual(strategy._fd_last, {1: self.T - MIN, 2: self.T - 5 * MIN})

    def test_a_live_bar_that_came_first_keeps_the_hole_and_nothing_is_reordered(self) -> None:
        strategy, line = self.crossed()
        calls: list[tuple[int, int]] = []
        original = strategy._feed_process
        strategy._feed_process = lambda n, b, live: (
            calls.append((n, int(b.ts_event))),
            original(n, b, live),
        )[1]
        # the 1-minute coin's NEXT bar arrives live before the late one is added
        c = fw._HealCoin(
            {"instrument_id": BTC.replace("SOL", "BTC"), "cut_ns": self.T + MIN}, 1, MIN
        )
        live = fw._heal_bar(strategy, c, aggregated(self.world.minutes["BTCUSDT"], self.T, MIN))
        strategy._feed_live(1, live)
        before = self.history(strategy)["gap_bars"]
        self.assertEqual(strategy._fd_last[1], self.T + MIN)
        self.tick_at(strategy, line, 2.0)
        self.assertEqual([u for u in self.requests if "BTC" in u[0]], [])  # not even asked for
        settle(strategy)
        self.tick_at(strategy, line, 2.0)
        # the 5-minute coin (no live bar yet) was still closed; the 1-minute coin was not
        self.assertEqual(self.history(strategy)["gap_bars"], {1: before[1], 2: 0})
        self.assertEqual(strategy._fd_last, {1: self.T + MIN, 2: self.T})
        self.assertEqual(calls, [(1, self.T + MIN), (2, self.T)])  # nothing out of order
        self.assertIn("ETHUSDT", self.history(strategy)["start_top_up"]["note"])
        self.assertNotIn("the bar of BTCUSDT", self.history(strategy)["start_top_up"]["note"])

    def test_a_live_bar_that_arrives_while_the_request_is_out_wins_too(self) -> None:
        strategy, line = self.crossed()
        self.tick_at(strategy, line, 2.0)
        settle(strategy)  # the answers are in the box, not yet read
        c = fw._HealCoin({"instrument_id": BTC, "cut_ns": self.T + MIN}, 1, MIN)
        live = fw._heal_bar(strategy, c, aggregated(self.world.minutes["BTCUSDT"], self.T, MIN))
        strategy._feed_live(1, live)
        self.tick_at(strategy, line, 2.0)
        self.assertEqual(self.history(strategy)["gap_bars"][1], 1)
        self.assertEqual(strategy._fd_last[1], self.T + MIN)
        self.assertEqual(self.history(strategy)["gap_bars"][2], 0)

    def test_a_strategy_still_waiting_for_the_traded_coins_history_takes_it_in_order(self) -> None:
        strategy, line = self.crossed(wait=True)
        self.assertIsNotNone(strategy._fd_rows)
        self.tick_at(strategy, line, 2.0)
        settle(strategy)
        self.assertTrue(self.tick_at(strategy, line, 2.0))
        rows = strategy._fd_rows
        self.assertEqual(int(rows[1][-1].ts_event), self.T)
        self.assertEqual([int(b.ts_event) for b in rows[1]][-2:], [self.T - MIN, self.T])
        # the history is then replayed in time order (nothing is dropped as a duplicate or as old)
        strategy._feeds_replay([], rows)
        strategy._fd_rows = None
        self.assertEqual(strategy._fd_last, {1: self.T, 2: self.T})

    def test_one_coin_with_a_boundary_of_its_own_is_healed_alone(self) -> None:
        # a start that crosses a 1-minute boundary that is not a 5-minute one: only the 1-minute coin misses a bar
        strategy, line = self.crossed(boundary=self.T + MIN)
        self.assertEqual(self.history(strategy)["gap_bars"], {1: 1, 2: 0})
        self.tick_at(strategy, line, 2.0, boundary=self.T + MIN)
        settle(strategy)
        self.assertTrue(self.tick_at(strategy, line, 2.0, boundary=self.T + MIN))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.history(strategy)["gap_bars"], {1: 0, 2: 0})
        self.assertEqual(strategy._fd_last[1], self.T + MIN)
        self.assertEqual(self.history(strategy)["start_top_up_bars"], {1: 1, 2: 0})

    def test_the_budgets_are_not_exceeded(self) -> None:
        strategy, line = self.crossed()
        spent_before = fw.SPENT.left(line.clock())
        self.tick_at(strategy, line, 2.0)
        settle(strategy)
        self.tick_at(strategy, line, 2.0)
        for _query, timeout in self.requests:
            self.assertLessEqual(timeout, fw.START_TOP_UP_BUDGET_S)
        self.assertLessEqual(len(self.requests), 2 * fw.HEAL_TRIES)
        self.assertLessEqual(
            spent_before - fw.SPENT.left(line.clock()), 2 * fw.START_TOP_UP_BUDGET_S
        )

    def test_with_the_shared_budget_used_up_nothing_is_asked_for(self) -> None:
        strategy, line = self.crossed()
        fw.SPENT.add(line.clock(), fw.START_BURST_BUDGET_S)
        published = dict(self.history(strategy)["start_top_up"])
        self.tick_at(strategy, line, 2.0)
        self.assertEqual(self.requests, [])
        self.assertFalse(self.tick_at(strategy, line, 3.0))
        self.assertIsNotNone(strategy._feed_heal)  # round 3: it keeps looking until the give-up
        with self.assertLogs("feed_warmup", level="WARNING"):
            self.tick_at(strategy, line, fw.HEAL_GIVE_UP_S + 1.0)
        self.assertIsNone(strategy._feed_heal)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.history(strategy)["gap_bars"], {1: 1, 2: 1})
        self.assertEqual(self.history(strategy)["start_top_up"], published)

    def test_a_kline_another_start_fetched_is_reused_without_a_request(self) -> None:
        strategy, line = self.crossed()
        for symbol, size in (("BTCUSDT", MIN), ("ETHUSDT", 5 * MIN)):
            fw.SPENT.put(
                line.clock(),
                (f"{symbol}-LINEAR.BYBIT", size, self.T - size),
                aggregated(self.world.minutes[symbol], self.T - size, size),
            )
        self.assertTrue(self.tick_at(strategy, line, 2.0))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.history(strategy)["gap_bars"], {1: 0, 2: 0})

    def test_nothing_is_planned_for_a_node_start_or_for_a_start_that_did_not_cross(self) -> None:
        # a node start (no runtime mark) never plans it: it waits on the loop instead
        pending = probe_strategy()
        at = self.T - NS
        prep = fw.begin(
            pending,
            environment_ok=True,
            now_ns=at,
            now_fn=lambda: at,
            reader=lambda *a: [],
            fetch=self.world.fetch,
            clock=self.world.now,
        )
        prep.wait()
        prep.finish()
        line = Timeline(self.world, self.T + int(0.1 * NS))
        fw.HOOKS.update(now=line.now, clock=line.clock, fetch=line.fetch, sleep=line.sleep)
        fw.start_top_up(pending)
        self.assertIsNone(getattr(pending, "_feed_heal", None))
        # a runtime start long after the boundary has no hole and nothing to heal
        again = probe_strategy()
        prep = fw.begin(
            again,
            environment_ok=True,
            now_ns=self.T + 30 * NS,
            now_fn=lambda: self.T + 30 * NS,
            reader=lambda *a: [],
            fetch=self.world.fetch,
            clock=self.world.now,
        )
        prep.wait()
        prep.finish()
        line = Timeline(self.world, self.T + 31 * NS)
        fw.HOOKS.update(now=line.now, clock=line.clock, fetch=line.fetch, sleep=line.sleep)
        again._fd_runtime_start = True
        fw.start_top_up(again)
        self.assertIsNone(getattr(again, "_feed_heal", None))

    def test_a_module_without_other_coins_and_odd_objects_are_untouched(self) -> None:
        for odd in (None, object(), SimpleNamespace(), SimpleNamespace(_feed_heal=None)):
            self.assertFalse(fw.heal_tick(odd))
        mock = SimpleNamespace(_feed_heal=object())  # not a plan of ours
        self.assertFalse(fw.heal_tick(mock))
        for name in [p.stem for p in GOLDEN.glob("*.py") if not p.stem.startswith("feeds_")][:60]:
            module = load(
                name
            )  # a module without other coins: no heal, never an attribute left behind
            strategy = module.create_strategy("BTCUSDT-LINEAR.BYBIT", module.BAR_TYPE, {})
            self.assertFalse(fw.heal_tick(strategy), name)
            self.assertFalse(hasattr(strategy, "_feed_heal"), name)

    def test_a_stopped_or_refused_strategy_is_left_alone(self) -> None:
        strategy, line = self.crossed()
        strategy._fd_refused = True
        self.assertFalse(self.tick_at(strategy, line, 2.0))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.history(strategy)["gap_bars"], {1: 1, 2: 1})

    def test_a_bar_the_instrument_cannot_take_stays_a_hole(self) -> None:
        strategy, line = self.crossed()
        self.tick_at(strategy, line, 2.0)
        settle(strategy)
        for c in strategy._feed_heal.coins:  # a candle with a nonsense price
            c.request.box[0][0][c.close_ns - c.size] = (
                c.close_ns - c.size,
                c.size,
                float("nan"),
                1.0,
                1.0,
                1.0,
                1.0,
            )
        self.assertFalse(self.tick_at(strategy, line, 2.0))
        self.assertEqual(self.history(strategy)["gap_bars"], {1: 1, 2: 1})
        self.assertEqual(strategy._fd_last, {1: self.T - MIN, 2: self.T - 5 * MIN})

    def test_it_is_only_ever_the_exchange_function_that_runs_off_the_loop(self) -> None:
        strategy, line = self.crossed()
        seen: list[str] = []
        real_fetch = fw.HOOKS["fetch"]

        def spy(url: str, timeout: float) -> Any:
            seen.append(threading.current_thread().name)
            return real_fetch(url, timeout)

        fw.HOOKS["fetch"] = spy
        self.tick_at(strategy, line, 2.0)
        settle(strategy)
        self.assertEqual(seen, ["feed-heal-fetch", "feed-heal-fetch"])
        self.assertTrue(all(t.daemon for t in threading.enumerate() if t.name == "feed-heal-fetch"))

    # ---- round 2 (review): the shared budget, the plan's conditions, the tries, the give-up, a bar from the stream
    def stuck_fetch(self) -> None:
        def stuck(url: str, timeout: float) -> Any:
            self.release.wait(10)
            raise OSError("stuck")

        fw.HOOKS["fetch"] = stuck

    def charged(self) -> float:
        """
        Seconds charged in the shared start budget (reservations included).
        """
        return sum(entry[1] for entry in fw.SPENT._items)

    def test_concurrent_requests_cannot_overshoot_the_shared_budget(self) -> None:
        strategies = []
        line = None
        for _ in range(6):  # six strategies that crossed the same boundary, two coins each
            strategy, line = self.crossed()
            strategies.append(strategy)
        assert line is not None
        fw.reset_start_budget()
        fw.SPENT.add(line.clock(), 3.0)  # 2.0 s of the 5 s are left
        self.stuck_fetch()
        for strategy in strategies:
            self.tick_at(strategy, line, 2.0)
        timeouts = [
            c.request.timeout
            for strategy in strategies
            if strategy._feed_heal is not None
            for c in strategy._feed_heal.coins
            if c.request is not None
        ]
        self.assertEqual(len(timeouts), 2)  # 2.0 s of budget: two requests of 1.0 s and no more
        self.assertLessEqual(sum(timeouts), 2.0 + 1e-9)
        self.assertLessEqual(self.charged(), fw.START_BURST_BUDGET_S + 1e-9)
        self.assertEqual(fw.SPENT.left(line.clock()), 0.0)
        for strategy in strategies[
            2:
        ]:  # the rest found no request time left: their holes stay as published
            self.assertEqual(self.history(strategy)["gap_bars"], {1: 1, 2: 1})

    def test_a_fast_answer_charges_what_it_took(self) -> None:
        strategy, line = self.crossed(boundary=self.T + MIN)
        fw.reset_start_budget()
        line.latency = 0.3
        edge = self.T + MIN
        self.tick_at(strategy, line, 2.0, boundary=edge)
        self.assertAlmostEqual(self.charged(), 1.0)  # reserved when the request starts
        settle(strategy)
        self.tick_at(strategy, line, 2.4, boundary=edge)
        self.assertAlmostEqual(self.charged(), 0.3)  # settled to the real time

    def test_an_abandoned_request_keeps_its_full_charge_even_when_a_live_bar_ends_the_plan(
        self,
    ) -> None:
        edge = self.T + MIN
        strategy, line = self.crossed(boundary=edge)
        fw.reset_start_budget()
        self.stuck_fetch()
        self.tick_at(strategy, line, 2.0, boundary=edge)
        c = fw._HealCoin({"instrument_id": BTC, "cut_ns": edge + MIN}, 1, MIN)
        live = fw._heal_bar(strategy, c, aggregated(self.world.minutes["BTCUSDT"], edge, MIN))
        strategy._feed_live(
            1, live
        )  # a live bar of the series first: the plan ends, the request is still out
        self.tick_at(strategy, line, 2.5, boundary=edge)
        self.assertIsNone(strategy._feed_heal)
        self.assertAlmostEqual(
            self.charged(), 1.0
        )  # never settled: the whole timeout stays charged
        # a plan whose request times out charges the whole timeout too, once
        again, line2 = self.crossed(boundary=edge)
        fw.reset_start_budget()
        self.stuck_fetch()
        self.tick_at(again, line2, 2.0, boundary=edge)
        self.tick_at(again, line2, 3.2, boundary=edge)
        self.assertAlmostEqual(self.charged(), 1.0)

    def handed(self, at: int) -> Any:
        strategy = probe_strategy()
        put_a_cache_on(strategy)
        prep = fw.begin(
            strategy,
            environment_ok=True,
            now_ns=at,
            now_fn=lambda: at,
            reader=lambda *a: [],
            fetch=self.world.fetch,
            clock=self.world.now,
        )
        prep.wait()
        prep.finish()
        return strategy

    def test_a_node_start_that_cannot_wait_leaves_the_bar_out_and_plans_nothing(self) -> None:
        strategy = self.handed(self.T - 3 * MIN)
        line = Timeline(self.world, self.T + int(0.3 * NS))
        fw.HOOKS.update(now=line.now, clock=line.clock, fetch=line.fetch, sleep=line.sleep)
        fw.SPENT.add(line.clock(), 4.5)  # the burst has 0.5 s left: not enough for a 1.7 s wait
        out = fw.start_top_up(strategy)  # no runtime mark: a node start
        self.assertEqual(out["gap_bars"][1], 1)
        self.assertEqual(self.history(strategy)["gap_bars"][1], 1)
        self.assertIsNone(getattr(strategy, "_feed_heal", None))
        # the same start as a RUNTIME start does plan it (so the missing mark is what keeps the plan away)
        fw.reset_start_budget()
        fw.SPENT.add(line.clock(), 4.5)
        runtime = self.handed(self.T - 3 * MIN)
        runtime._fd_runtime_start = True
        fw.start_top_up(runtime)
        self.assertIsNotNone(runtime._feed_heal)

    def test_a_coin_that_misses_two_bars_is_not_planned_but_a_coin_that_misses_one_is(self) -> None:
        strategy = self.handed(self.T - MIN - NS)  # BTC cut T - 2 min, ETH cut T - 5 min
        line = Timeline(self.world, self.T + int(0.1 * NS))

        def fetch(url: str, timeout: float) -> Any:
            if "symbol=BTCUSDT" in url:  # BTC's older bar cannot be had
                raise OSError("down")
            return line.fetch(url, timeout)

        fw.HOOKS.update(now=line.now, clock=line.clock, fetch=fetch, sleep=line.sleep)
        strategy._fd_runtime_start = True
        out = fw.start_top_up(strategy)
        self.assertEqual(out["gap_bars"], {1: 2, 2: 1})
        self.assertEqual([c.number for c in strategy._feed_heal.coins], [2])

    def test_an_exchange_that_never_serves_the_candle_gets_exactly_the_tries_a_second_apart(
        self,
    ) -> None:
        edge = self.T + MIN
        strategy, line = self.crossed(boundary=edge)
        published = (
            dict(self.history(strategy)["gap_bars"]),
            dict(self.history(strategy)["start_top_up"]),
        )
        times: list[float] = []
        real_fetch = fw.HOOKS["fetch"]

        def empty(url: str, timeout: float) -> Any:
            times.append(line.mono)
            doc = real_fetch(url, timeout)
            doc["result"]["list"] = []
            return doc

        fw.HOOKS["fetch"] = empty
        with self.assertLogs("feed_warmup", level="WARNING") as logs:
            for age in (2.0, 2.2, 2.5, 3.3, 3.5, 4.6, 4.8, 5.0, 6.0, 8.0):
                self.tick_at(strategy, line, age, boundary=edge)
                settle(strategy)
        self.assertEqual(len(times), fw.HEAL_TRIES)
        self.assertTrue(all(b - a >= fw.HEAL_RETRY_S - 1e-9 for a, b in zip(times, times[1:])))
        self.assertIsNone(strategy._feed_heal)
        self.assertIn("not served after 3 tries", "".join(logs.output))
        self.assertEqual(
            (
                dict(self.history(strategy)["gap_bars"]),
                dict(self.history(strategy)["start_top_up"]),
            ),
            published,
        )

    def test_a_bar_still_missing_fifteen_seconds_after_its_close_is_given_up_with_a_warning(
        self,
    ) -> None:
        edge = self.T + MIN
        strategy, line = self.crossed(boundary=edge)
        with self.assertLogs("feed_warmup", level="WARNING") as logs:
            self.tick_at(strategy, line, fw.HEAL_GIVE_UP_S + 1.0, boundary=edge)
        self.assertIn("within 15 s", "".join(logs.output))
        self.assertEqual(self.requests, [])
        self.assertIsNone(strategy._feed_heal)
        self.assertEqual(self.history(strategy)["gap_bars"], {1: 1, 2: 0})

    def test_a_bar_the_stream_delivered_itself_is_no_hole_and_says_so_without_a_warning(
        self,
    ) -> None:
        strategy, line = self.crossed()
        c = fw._HealCoin({"instrument_id": BTC, "cut_ns": self.T}, 1, MIN)
        live = fw._heal_bar(
            strategy, c, aggregated(self.world.minutes["BTCUSDT"], self.T - MIN, MIN)
        )
        strategy._feed_live(1, live)  # the missing bar itself, from the stream
        self.assertEqual(strategy._fd_last[1], self.T)
        with self.assertNoLogs("feed_warmup", level="WARNING"):
            changed = self.tick_at(strategy, line, 2.0)
        self.assertTrue(changed)
        history = self.history(strategy)
        self.assertEqual(history["gap_bars"][1], 0)
        self.assertEqual(history["start_top_up_bars"][1], 0)  # nothing was added by the node
        self.assertIn("arrived from the live stream", history["start_top_up"]["note"])
        self.assertEqual([q for q in self.requests if "BTC" in q[0]], [])
        # the other coin is still closed the normal way
        settle(strategy)
        self.tick_at(strategy, line, 2.0)
        self.assertEqual(history["gap_bars"], {1: 0, 2: 0})
        self.assertIn("the bar of ETHUSDT that closed at", history["start_top_up"]["note"])

    # ---- round 3 (review): settle before the checks, wait for the shared budget
    def test_the_stream_bar_and_the_answer_in_the_same_tick_charge_the_real_time(self) -> None:
        edge = self.T + MIN
        strategy, line = self.crossed(boundary=edge)
        fw.reset_start_budget()
        line.latency = 0.3
        self.tick_at(strategy, line, 2.0, boundary=edge)  # the request starts
        settle(strategy)  # its answer is in the box, not yet read
        c = fw._HealCoin({"instrument_id": BTC, "cut_ns": edge}, 1, MIN)
        live = fw._heal_bar(strategy, c, aggregated(self.world.minutes["BTCUSDT"], edge - MIN, MIN))
        strategy._feed_live(1, live)  # the stream delivers the missing bar itself in the same tick
        self.assertTrue(self.tick_at(strategy, line, 2.4, boundary=edge))
        self.assertIsNone(strategy._feed_heal)
        self.assertEqual(self.history(strategy)["gap_bars"][1], 0)
        self.assertAlmostEqual(self.charged(), 0.3)  # what the request took, not the 1.0 s reserved

    def test_plans_that_found_no_budget_wait_for_it_and_end_at_the_give_up(self) -> None:
        window = fw.START_BURST_WINDOW_S
        fw.START_BURST_WINDOW_S = 10.0
        self.addCleanup(setattr, fw, "START_BURST_WINDOW_S", window)
        strategies = []
        line = None
        for _ in range(6):
            strategy, line = self.crossed()
            strategies.append(strategy)
        assert line is not None
        fw.reset_start_budget()
        fw.SPENT.add(line.clock(), 3.0)  # 2.0 s of the shared 5 s are left (for 10 s)
        self.stuck_fetch()

        def tick_all(age: float) -> None:
            for strategy in strategies:
                self.tick_at(strategy, line, age)

        def coins() -> list[Any]:
            return [c for s in strategies if s._feed_heal for c in s._feed_heal.coins]

        tick_all(2.0)
        self.assertEqual(len([c for c in coins() if c.request is not None]), 2)
        self.assertEqual(len(coins()), 12)  # the 10 that found no budget are still alive
        tick_all(2.5)
        self.assertEqual(
            len([c for c in coins() if c.request is not None]), 2
        )  # none starts: no budget
        tick_all(3.5)  # the two requests timed out: their second is gone and their plans end
        waiting = coins()
        self.assertEqual(len(waiting), 10)
        self.assertTrue(all(c.tries == 0 and c.request is None for c in waiting))
        self.assertLessEqual(self.charged(), fw.START_BURST_BUDGET_S + 1e-9)
        tick_all(12.5)  # the window has moved on (10 s): the shared budget is free again
        started = [c for c in coins() if c.request is not None]
        self.assertTrue(started)
        self.assertLessEqual(
            sum(c.request.timeout for c in started), fw.START_BURST_BUDGET_S + 1e-9
        )
        self.assertLessEqual(self.charged(), fw.START_BURST_BUDGET_S + 1e-9)
        with self.assertLogs("feed_warmup", level="WARNING") as logs:
            tick_all(fw.HEAL_GIVE_UP_S + 1.0)
        self.assertIn("within 15 s", "".join(logs.output))
        self.assertEqual(coins(), [])
        for strategy in strategies:
            self.assertIsNone(strategy._feed_heal)


def reaches_a_strategy(root: Any) -> bool:
    """
    Whether a thread target reaches a Nautilus Strategy through closures, bound methods, defaults and the
    contents of plain objects (module globals and classes are not followed).
    """
    seen: set[int] = set()
    todo = [root]
    while todo:
        obj = todo.pop()
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        if any(c.__name__ == "Strategy" for c in type(obj).__mro__):
            return True
        if isinstance(obj, (type, type(os), type(None), str, bytes, int, float)):
            continue
        if hasattr(obj, "__func__"):  # a bound method: its object and its function
            todo += [obj.__self__, obj.__func__]
            continue
        if hasattr(obj, "__code__"):  # a function: its closure and defaults (not its globals)
            todo += [cell.cell_contents for cell in (obj.__closure__ or ())]
            todo += list(obj.__defaults__ or ())
            continue
        todo += gc.get_referents(obj)
    return False


class TestTheWorkerThreadsOfThePreparationHoldNoStrategy(unittest.TestCase):
    """
    Patch D47 (E5): the last reference to a Strategy must never be dropped by a worker thread (rc9's Strategy is
    unsendable). The history preparation's thread gets plain data and a result box only.
    """

    def setUp(self) -> None:
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.addCleanup(gc.collect)

    def test_the_walk_finds_a_strategy_when_there_is_one(self) -> None:
        strategy = probe_strategy()
        self.assertTrue(reaches_a_strategy(lambda: strategy))
        self.assertTrue(reaches_a_strategy(strategy.feeds_set))
        self.assertFalse(reaches_a_strategy(lambda: 5))

    def test_the_feed_preparation_worker_holds_no_strategy(self) -> None:
        strategy = probe_strategy()

        release = self.release

        def build() -> Any:
            release.wait(10)
            return None, "stopped", {}

        prep = fw.FeedPrep(
            strategy,
            None,
            build=build,
            refusal=None,
            clock=time.monotonic,
            join_timeout=5.0,
        )
        thread = prep._thread
        assert thread is not None and thread.is_alive()
        self.assertFalse(reaches_a_strategy(thread._target))  # type: ignore[attr-defined]
        self.release.set()
        thread.join(5)
        self.assertEqual(prep.done(), True)  # the result box still reaches the loop side

    def test_the_volume_preparation_worker_holds_no_strategy(self) -> None:
        strategy = probe_strategy()

        release = self.release

        def build() -> Any:
            release.wait(10)
            return None, "stopped"

        prep = vp.PendingPrep(
            label="x",
            fallback="y",
            thread_name="vp-test",
            set_fn=strategy.feeds_set,  # a strategy's own method, as in production
            build=build,
            clock=time.monotonic,
            join_timeout=5.0,
            began=time.monotonic(),
        )
        self.assertFalse(reaches_a_strategy(prep._thread._target))  # type: ignore[attr-defined]
        self.release.set()
        prep._thread.join(5)
        self.assertTrue(prep.done())

    def test_a_strategy_dropped_while_its_preparation_runs_is_dropped_on_this_thread(self) -> None:
        strategy = probe_strategy()

        release = self.release

        def build() -> Any:
            release.wait(10)
            return None, "stopped", {}

        prep = fw.FeedPrep(
            strategy, None, build=build, refusal=None, clock=time.monotonic, join_timeout=5.0
        )
        thread = prep._thread
        assert thread is not None
        gone = weakref.ref(strategy)
        raised: list[Any] = []
        old_unraisable, old_thread_hook = sys.unraisablehook, threading.excepthook
        sys.unraisablehook = raised.append
        threading.excepthook = raised.append
        try:
            del strategy
            del (
                prep
            )  # the loop side lets go of the strategy AND its preparation; the worker still runs
            gc.collect()
            self.assertIsNone(gone())  # dropped HERE, on this thread, with the worker still running
            self.assertTrue(thread.is_alive())
            self.release.set()
            thread.join(5)
            gc.collect()
        finally:
            sys.unraisablehook, threading.excepthook = old_unraisable, old_thread_hook
        self.assertEqual(raised, [])  # no "unsendable" traceback from the worker or the collector


class HealingHost(FeedHost):
    """
    `FeedHost` whose started strategy also does what the module's own `on_start` does with the history, so the
    late bar can be handed to it.
    """

    def build(self, m: dict[str, Any]) -> tuple[Any, Any]:
        strategy, saver = super().build(m)
        if m["instrument_id"] == SOL:
            put_a_cache_on(strategy)
        return strategy, saver

    def start(self, m: dict[str, Any], strategy: Any) -> str:
        out = super().start(m, strategy)
        if m["instrument_id"] == SOL:
            like_on_start(strategy)
        return out


class TestTheEngineClosesTheHoleOnItsTicks(unittest.TestCase):
    """
    Patch D47, item 1, engine level: a real `Engine`, a fake clock and a strategy whose start crosses a minute
    boundary (the registration takes 1.6 s): the item ends `loaded` with the hole published, and a later tick adds
    the bar and publishes `gap_bars` 0.
    """

    T = TestStartTopUpIsBounded.T

    def setUp(self) -> None:
        saved = dict(fw.HOOKS)
        self.addCleanup(fw.HOOKS.update, saved)
        fw.reset_start_budget()
        self.addCleanup(fw.reset_start_budget)
        self.addCleanup(finish_request_threads)

    def test_the_tick_after_the_bar_is_final_adds_it_and_publishes_it(self) -> None:
        import deployment_engine as engine_mod
        from test_deployment_engine import FakeHost, open_gate

        from manifest import write_deployment

        world = World()
        boundary = self.T + MIN
        line = Timeline(world, boundary - int(2.5 * NS))  # tick 1 checks at B - 1.5 s
        fw.HOOKS.update(now=line.now, clock=line.clock, fetch=line.fetch, sleep=line.sleep)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        host = HealingHost(FakeHost(), world, line)
        host.start_takes = 1.6
        engine = engine_mod.Engine(Path(tmp.name), host, open_gate, min_readd_secs=0)
        feed = dep(1, SOL)
        write_deployment(Path(tmp.name), feed)
        feed_id = feed["deployment_id"]
        seen: list[tuple[float, dict[int, int], int]] = []
        for _tick in range(12):
            engine.tick()
            item = engine.items[feed_id]
            strategy = host.strategies.get(feed_id)
            if item.state == "loaded" and strategy is not None:
                settle(strategy)  # the daemon thread answered (the fake exchange is instant)
                feeds = item.record()["feeds"]
                seen.append(
                    (
                        (line.now_ns - boundary) / NS,
                        dict(feeds["history"]["gap_bars"]),
                        len(line.urls),
                    )
                )
            line.advance(1.0)
        self.assertEqual(engine.items[feed_id].state, "loaded")
        self.assertEqual(seen[0][1], {1: 1, 2: 0})  # the start crossed the boundary: published
        self.assertEqual(seen[-1][1], {1: 0, 2: 0})  # a later tick added the bar
        strategy = host.strategies[feed_id]
        self.assertEqual(strategy._fd_last[1], boundary)
        note = engine.items[feed_id].record()["feeds"]["history"]["start_top_up"]["note"]
        self.assertIn("start crossed a boundary", note)
        self.assertIn("the bar of BTCUSDT that closed at", note)
        self.assertIsNone(getattr(strategy, "_feed_heal", None))
        # nothing was asked for before the bar was final
        for age, _gap, urls in seen:
            if age < 2.0:
                self.assertEqual(urls, seen[0][2], age)


class TestTheWaitNamesEveryCoinOfTheDecidingBoundary(unittest.TestCase):
    """
    Patch D47, item 2: every coin whose bar decides the wait is named, once.
    """

    T = TestStartTopUpIsBounded.T

    def info(self, now: int, probe: Any = None) -> tuple[float, str]:
        return fw.start_delay_info(probe or probe_strategy(), now)

    def test_the_one_and_the_five_minute_coin_share_the_boundary(self) -> None:
        self.assertEqual(
            self.info(self.T + int(0.6 * NS)),
            (
                1.4,
                "starting in about 1.4 s: bars of BTCUSDT and ETHUSDT closed a moment ago "
                "and are not final yet",
            ),
        )
        self.assertEqual(
            self.info(self.T + 5 * MIN - int(0.5 * NS)),
            (2.5, "starting in about 2.5 s: bars of BTCUSDT and ETHUSDT are about to close"),
        )

    def test_a_coin_whose_boundary_is_not_the_deciding_one_is_not_named(self) -> None:
        self.assertEqual(
            self.info(self.T + MIN + int(0.6 * NS)),
            (
                1.4,
                "starting in about 1.4 s: a bar of BTCUSDT closed a moment ago and is not final yet",
            ),
        )
        self.assertEqual(
            self.info(self.T + MIN - int(0.5 * NS)),
            (2.5, "starting in about 2.5 s: a bar of BTCUSDT is about to close"),
        )

    def test_three_coins_are_listed_in_feed_order_and_a_coin_is_named_once(self) -> None:
        feeds = [
            {"base_ns": MIN, "instrument_id": BTC},
            {"base_ns": 5 * MIN, "instrument_id": ETH},
            {"base_ns": HOUR, "instrument_id": SOL},
            {"base_ns": 5 * MIN, "instrument_id": BTC},  # BTC again, on another timeframe
        ]
        stub = SimpleNamespace(feeds_plan=lambda ref: {"feeds": feeds})
        self.assertEqual(
            fw.start_delay_info(stub, 7 * HOUR + int(0.6 * NS)),
            (
                1.4,
                "starting in about 1.4 s: bars of BTCUSDT, ETHUSDT and SOLUSDT closed a moment ago "
                "and are not final yet",
            ),
        )
        self.assertEqual(
            fw.start_delay_info(stub, 8 * HOUR - int(0.4 * NS)),
            (
                2.4,
                "starting in about 2.4 s: bars of BTCUSDT, ETHUSDT and SOLUSDT are about to close",
            ),
        )
        # one minute into the hour only the 1-minute coin has a boundary
        self.assertEqual(
            fw.start_delay_info(stub, 7 * HOUR + MIN + int(0.6 * NS)),
            (
                1.4,
                "starting in about 1.4 s: a bar of BTCUSDT closed a moment ago and is not final yet",
            ),
        )

    def test_the_delay_is_unchanged_and_a_coin_without_a_name_is_another_coin(self) -> None:
        stub = SimpleNamespace(feeds_plan=lambda ref: {"feeds": [{"base_ns": MIN}]})
        self.assertEqual(
            fw.start_delay_info(stub, 7 * HOUR + int(0.5 * NS)),
            (
                1.5,
                "starting in about 1.5 s: a bar of another coin closed a moment ago and is not final yet",
            ),
        )
        self.assertEqual(fw.start_delay_info(stub, 7 * HOUR + 30 * NS), (0.0, ""))


if __name__ == "__main__":
    unittest.main()
