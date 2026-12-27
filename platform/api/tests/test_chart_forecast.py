"""
Patch 5.4: `GET /api/forecast/chart` (Kronos ghost candles for the Monitor charts) with a STUB forecaster on a
loopback port and a Bybit mock transport that records every call (nothing leaves the test).

Covered: login required / GET only, strict validation (422), forecaster off or down (503 JSON, never a 500),
the request the forecaster receives (closed bars only, the forming bar excluded, anchored to the newest closed
bar), predicted candle times, the cache (a repeat on the same closed bar costs nothing, a newly closed bar asks
again), busy handling (forecaster busy, Monitor single flight, one Monitor forecast at a time, the live
strategy guard, the back-off), missing candles, the 5.3 cache key scheme.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

import httpx

from platform_api import candle_history, catalog_ops, chart_forecast, main
from platform_api import forecast_prep as fp
from platform_worker import fixtures

from .forecaster_stub import StubForecaster
from .helpers import Env, logged_in_env

INSTRUMENT = fixtures.make_instrument()
IID = str(INSTRUMENT.id)
NS = 1_000_000_000
BASE = 1_800_000_000  # a multiple of every chart interval up to 1 day
URL = "/api/forecast/chart"
STEP = {"1-MINUTE": 60, "5-MINUTE": 300, "1-HOUR": 3600}


def make_bars(interval: str, open_times: list[int]) -> list[Any]:
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    bar_type = BarType.from_str(f"{IID}-{interval}-LAST-EXTERNAL")
    step = STEP[interval]
    out = []
    for t in open_times:
        close_ns = (t + step) * NS
        base = 60_000.0 + ((t // step) % 40) * 5.0
        out.append(
            Bar(
                bar_type,
                Price.from_str(f"{base:.2f}"),
                Price.from_str(f"{base + 3:.2f}"),
                Price.from_str(f"{base - 2:.2f}"),
                Price.from_str(f"{base + 1:.2f}"),
                Quantity.from_str("2.500"),
                close_ns,
                close_ns,
            )
        )
    return out


class EmptyBybit:
    """
    The public kline API: always an empty list (a gap stays a gap), every call recorded.
    """

    def __init__(self) -> None:
        self.calls: list[str] = []

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.calls.append(str(request.url))
            return httpx.Response(200, json={"retCode": 0, "retMsg": "OK", "result": {"list": []}})

        return httpx.MockTransport(handle)


REAL_LIVE_KRONOS_ACTIVE = main._live_kronos_active  # before setUp replaces it


class Case(unittest.TestCase):
    now = float(BASE + 37)  # 37 s into a minute: outside the live-strategy guard window
    with_stub = True

    def setUp(self) -> None:
        self.mono = [1000.0]
        clock = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.mono[0])
        for module in (chart_forecast, candle_history):
            patcher = mock.patch.object(module, "time", clock)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.live = False
        self.live_calls = 0
        self.guard_delay = 0.0  # the real guard awaits the node status in redis

        async def live_active(_state: Any) -> bool:
            self.live_calls += 1
            if self.guard_delay:
                await asyncio.sleep(self.guard_delay)
            return self.live

        patcher = mock.patch.object(main, "_live_kronos_active", live_active)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.stub = StubForecaster()
        self.addCleanup(self.stub.close)
        self.bybit = EmptyBybit()
        self.env = logged_in_env(
            forecaster_url=self.stub.url if self.with_stub else "",
            public_transport=self.bybit.transport(),
        )
        self.addCleanup(self.env.close)
        self.c = self.env.client
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        catalog_ops.ensure_instrument(cat, INSTRUMENT)
        self.written: set[tuple[str, int]] = set()

    # ---- helpers --------------------------------------------------------------------------------
    def newest_closed(self, interval: str = "1-MINUTE") -> int:
        step = STEP[interval]
        return int(self.now) // step * step - step

    def store(self, interval: str = "1-MINUTE", count: int = 300, *, forming: bool = False) -> None:
        """
        `count` closed bars ending at the newest closed one (+ the forming bar when asked).
        """
        step = STEP[interval]
        last = self.newest_closed(interval)
        times = [last - k * step for k in range(count - 1, -1, -1)]
        if forming:
            times.append(last + step)
        times = [t for t in times if (interval, t) not in self.written]
        self.written.update((interval, t) for t in times)
        bars = make_bars(interval, times)
        with catalog_ops.write_lock(self.env.config.catalog_dir):
            catalog_ops.merge_bars(
                self.env.config.catalog_dir,
                catalog_ops.open_catalog(self.env.config.catalog_dir),
                str(bars[0].bar_type),
                bars,
            )

    def get(self, interval: str = "1-MINUTE", **params: Any) -> Any:
        return self.c.get(URL, params={"instrument_id": IID, "interval": interval, **params})

    def ok(self, interval: str = "1-MINUTE", **params: Any) -> dict[str, Any]:
        r = self.get(interval, **params)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()


class TestAuthAndValidation(Case):
    def test_login_required_and_get_only(self) -> None:
        env = Env(forecaster_url=self.stub.url, public_transport=self.bybit.transport())
        self.addCleanup(env.close)
        r = env.client.get(URL, params={"instrument_id": IID, "interval": "1-MINUTE"})
        self.assertEqual(r.status_code, 401)
        self.assertNotIn("candles", r.text)
        self.assertEqual(env.client.get(URL).status_code, 401)  # malformed: login first
        self.assertEqual(self.stub.requests, [])
        self.assertEqual(self.c.post(URL, headers=self.env.mh, json={}).status_code, 405)
        self.assertEqual(self.c.delete(URL, headers=self.env.mh).status_code, 405)

    def test_bad_input_is_422_and_asks_nobody(self) -> None:
        for bad in ("btcusdt-linear.bybit", "BTCUSDT.BYBIT", "", "../etc", "X-LINEAR.BYBIT;1"):
            r = self.c.get(URL, params={"instrument_id": bad, "interval": "1-MINUTE"})
            self.assertEqual(r.status_code, 422, bad)
            self.assertEqual(r.json()["error"], "bad_instrument", bad)
        for bad in ("1-SECOND", "30-SECOND", "2-HOUR", "1-WEEK", "1-minute", "", "1m"):
            r = self.get(bad)
            self.assertEqual(r.status_code, 422, bad)
            self.assertEqual(r.json()["error"], "bad_interval", bad)
        cases = (
            ({"lookback": 15}, "bad_lookback"),
            ({"lookback": 513}, "bad_lookback"),
            ({"horizon": 0}, "bad_horizon"),
            ({"horizon": 257}, "bad_horizon"),
            ({"samples": 0}, "bad_samples"),
            ({"samples": 17}, "bad_samples"),
            ({"lookback": 500, "horizon": 20}, "bad_context"),
            ({"lookback": 512, "horizon": 1}, "bad_context"),
            ({"lookback": 256, "horizon": 20, "samples": 16}, "too_expensive"),
            ({"lookback": "x"}, "validation_error"),
            ({"horizon": 1.5}, "validation_error"),
            ({"samples": ""}, "validation_error"),
        )
        for params, code in cases:
            r = self.get(**params)
            self.assertEqual(r.status_code, 422, params)
            self.assertEqual(r.json()["error"], code, params)
        self.assertEqual(self.c.get(URL).status_code, 422)
        self.assertEqual(self.c.get(URL, params={"instrument_id": IID}).status_code, 422)
        self.assertEqual(self.stub.requests, [])
        self.assertEqual(self.bybit.calls, [])

    def test_the_documented_defaults_and_caps(self) -> None:
        self.assertEqual(
            (
                chart_forecast.DEFAULT_LOOKBACK,
                chart_forecast.DEFAULT_HORIZON,
                chart_forecast.DEFAULT_SAMPLES,
                chart_forecast.SEED,
            ),
            (256, 20, 1, 42),
        )
        self.assertEqual((chart_forecast.MIN_LOOKBACK, chart_forecast.MAX_LOOKBACK), (16, 512))
        self.assertEqual((chart_forecast.MAX_HORIZON, chart_forecast.MAX_SAMPLES), (256, 16))
        self.store()
        body = self.ok(lookback=200, horizon=100, samples=1)
        self.assertEqual(len(body["candles"]), 100)
        self.assertEqual(body["lookback"], 200)


class TestForecasterDown(Case):
    def test_off_is_503_json_with_the_command(self) -> None:
        self.stub.down = True
        self.store()
        r = self.get()
        self.assertEqual(r.status_code, 503, r.text)
        doc = r.json()
        self.assertEqual(doc["error"], "forecaster_unavailable")
        self.assertIn("starts with the lab by itself", doc["message"])
        self.assertNotIn("docker", doc["message"])
        # the field an older web tab still reads is kept, with a neutral value (no command)
        self.assertEqual(doc["command"], "nothing: it starts with the lab by itself")
        self.assertFalse(doc["forecaster"]["reachable"])
        self.assertNotIn("candles", doc)
        self.assertEqual(self.stub.requests, [])

    def test_no_url_configured(self) -> None:
        self.tearDown_env_and_rebuild()
        r = self.get()
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual(r.json()["error"], "forecaster_unavailable")

    def tearDown_env_and_rebuild(self) -> None:  # noqa: N802
        self.env.close()
        self.env = logged_in_env(forecaster_url="", public_transport=self.bybit.transport())
        self.addCleanup(self.env.close)
        self.c = self.env.client

    def test_the_server_stopping_after_health_is_503_not_500(self) -> None:
        self.store()
        self.ok()  # health cached as reachable
        self.stub.close()
        self.now += 60
        self.store()
        r = self.get()
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual(r.json()["error"], "forecaster_unavailable")

    def test_a_rejected_or_unusable_answer_is_never_a_500(self) -> None:
        self.store()
        self.stub.reject = True
        r = self.get()
        self.assertEqual((r.status_code, r.json()["error"]), (422, "forecast_rejected"))
        self.stub.reject = False
        self.stub.bad_answer = True
        r = self.get()
        self.assertEqual(r.status_code, 502, r.text)
        self.assertEqual(r.json()["error"], "forecaster_bad_response")
        self.assertEqual(self._cached_rows(), 0, "a failed forecast is not cached")

    def _cached_rows(self) -> int:
        cache = self.env.app.state.platform.forecasts.cache
        return int(cache._conn.execute("SELECT COUNT(*) FROM chart_forecasts").fetchone()[0])


class TestReady(Case):
    def test_ghost_candles_follow_the_last_closed_bar(self) -> None:
        self.store(forming=True)
        body = self.ok()
        last = self.newest_closed()
        self.assertEqual(body["state"], "ready")
        self.assertFalse(body["cached"])
        self.assertEqual(body["anchor"]["t"], last)
        self.assertEqual(body["anchor"]["closed_at"], last + 60)
        self.assertEqual(
            (body["lookback"], body["horizon"], body["samples"], body["seed"]),
            (256, 20, 1, 42),
        )
        times = [c["t"] for c in body["candles"]]
        self.assertEqual(times, [last + 60 * (k + 1) for k in range(20)])
        self.assertTrue(all(t > last for t in times))
        # the forming bar (open = last + 60) is not in the input: the forecaster saw up to `last`
        (sent,) = self.stub.requests
        self.assertEqual(len(sent["candles"]), 256)
        self.assertEqual(sent["candles"][-1]["ts"], last)
        self.assertEqual(sent["candles"][0]["ts"], last - 255 * 60)
        steps = {
            b["ts"] - a["ts"] for a, b in zip(sent["candles"], sent["candles"][1:], strict=False)
        }
        self.assertEqual(steps, {60})
        self.assertEqual((sent["pred_len"], sent["sample_count"], sent["seed"]), (20, 1, 42))
        self.assertEqual(sent["interval_seconds"], 60)
        summary = body["summary"]
        self.assertAlmostEqual(summary["close"], body["candles"][-1]["c"])
        self.assertEqual(summary["high"], max(c["h"] for c in body["candles"]))
        self.assertEqual(summary["low"], min(c["l"] for c in body["candles"]))
        self.assertAlmostEqual(
            summary["pct"], (summary["close"] / body["anchor"]["close"] - 1.0) * 100.0
        )
        self.assertIsNone(summary["spread"])
        self.assertIsNone(body["band"])
        self.assertEqual(body["model"]["name"], "NeoQuasar/Kronos-small")
        self.assertEqual(body["model"]["revision"], "901c26c13326")
        self.assertEqual(self.bybit.calls, [], "a complete catalog asks Bybit nothing")

    def test_other_interval_spacing_and_samples_give_a_band(self) -> None:
        self.store("5-MINUTE")
        body = self.ok("5-MINUTE", lookback=64, horizon=8, samples=2)
        last = self.newest_closed("5-MINUTE")
        self.assertEqual(
            [c["t"] for c in body["candles"]], [last + 300 * (k + 1) for k in range(8)]
        )
        self.assertEqual(len(body["band"]), 8)
        self.assertEqual(body["band"][0]["t"], last + 300)
        self.assertLess(body["band"][0]["p10"], body["band"][0]["p90"])
        self.assertGreater(body["summary"]["spread"], 0)
        self.assertEqual(self.stub.requests[0]["sample_count"], 2)

    def test_closed_bars_only_even_when_the_catalog_is_ahead(self) -> None:
        # a bar whose close is in the future must not be an input, whatever the catalog holds
        self.store(forming=True)
        self.ok()
        self.assertEqual(self.stub.requests[0]["candles"][-1]["ts"], self.newest_closed())

    def test_the_cache_key_is_the_5_3_scheme(self) -> None:
        self.store()
        body = self.ok(lookback=64, horizon=8)
        cache = self.env.app.state.platform.forecasts.cache
        rows = cache._conn.execute("SELECT key FROM chart_forecasts").fetchall()
        self.assertEqual(len(rows), 1)
        pin = cache.last_pin()
        sent = self.stub.requests[0]["candles"]
        window = [
            (c["ts"] * NS, c["open"], c["high"], c["low"], c["close"], c["volume"]) for c in sent
        ]
        block = fp.Block(0, "chart", 64, 8, 1, 42, 1, "chart")
        key = fp.make_key(pin, body["bar_type"], block, window[-1][0], fp.window_digest(window))
        self.assertEqual(rows[0][0], key)


class TestCacheAndRefresh(Case):
    def test_repeat_on_the_same_closed_bar_is_free(self) -> None:
        self.store()
        first = self.ok()
        self.now += 20  # still the same closed bar
        second = self.ok()
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(first["candles"], second["candles"])
        self.assertEqual(first["computed_at"], second["computed_at"])
        self.assertEqual(len(self.stub.requests), 1)
        self.assertEqual(
            len(
                self.c.get(URL, params={"instrument_id": IID, "interval": "1-MINUTE"}).json()[
                    "candles"
                ]
            ),
            20,
        )
        self.assertEqual(len(self.stub.requests), 1)

    def test_a_newly_closed_bar_asks_once_more(self) -> None:
        self.store()
        first = self.ok()
        self.now += 60  # the next bar has closed
        self.store()
        second = self.ok()
        third = self.ok()
        self.assertFalse(second["cached"])
        self.assertTrue(third["cached"])
        self.assertEqual(second["anchor"]["t"], first["anchor"]["t"] + 60)
        self.assertEqual(len(self.stub.requests), 2)
        self.assertEqual(self.stub.requests[1]["candles"][-1]["ts"], second["anchor"]["t"])

    def test_other_params_are_other_forecasts(self) -> None:
        self.store()
        self.ok(horizon=10)
        self.ok(horizon=12)
        self.ok(horizon=10)
        self.assertEqual(len(self.stub.requests), 2)

    def test_a_chart_forecast_survives_in_the_cache_file(self) -> None:
        self.store()
        self.ok()
        svc = self.env.app.state.platform.forecasts
        cache = svc.cache
        (key,) = [r[0] for r in cache._conn.execute("SELECT key FROM chart_forecasts")]
        value = cache.get_chart(key)
        self.assertEqual(len(value["candles"]), 20)
        cache.put_chart(key, {"candles": []})  # the first value of a key wins
        self.assertEqual(len(cache.get_chart(key)["candles"]), 20)
        for n in range(5):
            cache.put_chart(f"k{n}", {"n": n}, keep=3)
        self.assertEqual(
            cache._conn.execute("SELECT COUNT(*) FROM chart_forecasts").fetchone()[0], 3
        )


class TestMissingCandles(Case):
    def test_too_few_candles(self) -> None:
        self.store(count=100)
        body = self.ok()
        self.assertEqual(body["state"], "insufficient_data")
        self.assertNotIn("candles", body)
        self.assertEqual(self.stub.requests, [])

    def test_the_newest_closed_bar_missing_waits(self) -> None:
        self.store()
        self.now += 120  # two more bars closed, the catalog (and Bybit) lack them
        body = self.ok()
        self.assertEqual(body["state"], "waiting_for_candles")
        self.assertEqual(body["retry_after"], chart_forecast.RETRY_AFTER_S)
        self.assertEqual(self.stub.requests, [])

    def test_a_gap_inside_the_window_is_not_forecast(self) -> None:
        self.store(count=300)
        last = self.newest_closed()
        # rebuild a catalog with a hole 10 bars back
        self.env.close()
        self.written.clear()
        env = logged_in_env(forecaster_url=self.stub.url, public_transport=self.bybit.transport())
        self.addCleanup(env.close)
        self.env, self.c = env, env.client
        cat = catalog_ops.open_catalog(env.config.catalog_dir)
        catalog_ops.ensure_instrument(cat, INSTRUMENT)
        times = [t for t in (last - k * 60 for k in range(299, -1, -1)) if t != last - 600]
        bars = make_bars("1-MINUTE", times)
        with catalog_ops.write_lock(env.config.catalog_dir):
            catalog_ops.merge_bars(env.config.catalog_dir, cat, str(bars[0].bar_type), bars)
        body = self.ok()
        self.assertEqual(body["state"], "insufficient_data")
        self.assertEqual(self.stub.requests, [])


class TestBusyAndPriority(Case):
    def test_forecaster_busy_returns_a_busy_state_and_pauses_the_monitor(self) -> None:
        self.store()
        self.stub.busy = 1
        body = self.ok()
        self.assertEqual((body["state"], body["reason"]), ("busy", "forecaster_busy"))
        self.assertEqual(body["retry_after"], chart_forecast.RETRY_AFTER_S)
        self.assertNotIn("candles", body)
        self.assertEqual(len(self.stub.requests), 1)
        # the back-off: nothing more is sent to a forecaster that said busy
        again = self.ok()
        self.assertEqual((again["state"], again["reason"]), ("busy", "forecaster_busy"))
        self.assertEqual(len(self.stub.requests), 1)
        self.mono[0] += chart_forecast.BACKOFF_S + 1
        done = self.ok()
        self.assertEqual(done["state"], "ready")
        self.assertEqual(len(self.stub.requests), 2)

    def test_a_cache_hit_needs_no_slot_even_during_the_backoff(self) -> None:
        self.store()
        self.ok()
        self.stub.busy = 1
        self.now += 60
        self.store()
        self.assertEqual(self.ok()["state"], "busy")
        self.assertEqual(self.ok(horizon=20)["state"], "busy")  # still backing off
        self.now -= 60  # (a chart that still shows the earlier bar) is a cache hit
        self.assertEqual(self.ok()["state"], "ready")

    def test_one_monitor_forecast_at_a_time_and_single_flight(self) -> None:
        self.store()
        self.store("5-MINUTE")
        self.stub.delay = 1.5
        results: dict[str, Any] = {}

        def first() -> None:
            results["first"] = self.get()

        worker = threading.Thread(target=first)
        worker.start()
        deadline = time.time() + 5
        while not self.stub.requests and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(self.stub.requests), 1)
        same = self.ok()  # the identical request: single flight
        other = self.ok("5-MINUTE")  # another chart: one at a time over the whole API
        worker.join(10)
        self.assertEqual((same["state"], same["reason"]), ("busy", "in_flight"))
        self.assertEqual((other["state"], other["reason"]), ("busy", "monitor_busy"))
        self.assertEqual(results["first"].status_code, 200)
        self.assertEqual(results["first"].json()["state"], "ready")
        self.assertEqual(len(self.stub.requests), 1, "nothing was queued at the forecaster")
        self.stub.delay = 0
        self.assertEqual(self.ok("5-MINUTE")["state"], "ready")  # the slot is free again

    def test_a_deployed_kronos_strategy_goes_first(self) -> None:
        self.now = float(BASE + 7)  # 7 s into the minute: bar closes, the node is asking
        self.store()
        self.live = True
        body = self.ok()
        self.assertEqual((body["state"], body["reason"]), ("busy", "live_priority"))
        self.assertEqual(self.stub.requests, [])
        self.assertGreaterEqual(self.live_calls, 1)
        self.live = False
        self.assertEqual(self.ok()["state"], "ready")
        self.assertEqual(len(self.stub.requests), 1)

    def test_the_live_guard_is_only_for_the_start_of_a_minute(self) -> None:
        self.store()  # now = 37 s into the minute
        self.live = True
        self.assertEqual(self.ok()["state"], "ready")
        self.assertEqual(self.live_calls, 0, "no node status is read outside the window")

    def test_a_cached_forecast_is_served_during_the_live_window(self) -> None:
        self.now = float(BASE + 3)  # computed in the first seconds of a minute, nothing deployed
        self.store()
        first = self.ok()
        self.assertFalse(first["cached"])
        self.live = True  # a Kronos strategy is deployed now; still the same closed bar, still inside the window
        self.now = float(BASE + 9)
        again = self.ok()
        self.assertTrue(again["cached"])
        self.assertEqual(again["candles"], first["candles"])
        self.assertEqual(len(self.stub.requests), 1, "no second forecaster request")
        self.assertEqual(
            self.live_calls, 1, "the guard was only asked for the first (uncached) forecast"
        )

    def test_one_forecast_at_a_time_also_while_the_guard_awaits(self) -> None:
        self.now = float(
            BASE + 5
        )  # inside the live window: the guard really awaits the node status
        self.store()
        self.store("5-MINUTE")
        self.guard_delay = 0.3
        self.stub.delay = 1.0
        results: dict[str, Any] = {}

        def ask(name: str, interval: str) -> None:
            results[name] = self.get(interval)

        threads = [threading.Thread(target=ask, args=(i, i)) for i in ("1-MINUTE", "5-MINUTE")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        states = sorted((r.json()["state"], r.json().get("reason", "")) for r in results.values())
        self.assertEqual(states, [("busy", "monitor_busy"), ("ready", "")])
        self.assertEqual(
            len(self.stub.requests), 1, "the forecaster saw one request, not two at once"
        )

    def test_a_forecast_that_would_run_into_the_next_minutes_closes_does_not_start(self) -> None:
        self.now = float(BASE + 58)  # started now it would still run when the next bar closes
        self.store()
        self.live = True
        body = self.ok()
        self.assertEqual((body["state"], body["reason"]), ("busy", "live_priority"))
        self.assertEqual(self.stub.requests, [])
        self.live = False  # nothing deployed: no reason to wait
        self.assertEqual(self.ok()["state"], "ready")

    def test_no_forecast_is_computed_under_a_model_pin_that_may_be_stale(self) -> None:
        self.store()
        self.assertEqual(self.ok()["state"], "ready")
        self.now += 60
        self.store()
        self.stub.info_down = True  # /healthz answers, /info does not
        r = self.get()
        self.assertEqual((r.status_code, r.json()["error"]), (503, "forecaster_unavailable"))
        self.assertEqual(len(self.stub.requests), 1, "nothing new was computed")
        self.stub.info_down = False
        self.assertEqual(self.ok()["state"], "ready")

    def test_a_malformed_candle_or_quantile_is_refused_and_not_cached(self) -> None:
        good = chart_forecast.check_steps
        base_step = {"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 1.0}
        good({"predicted": [base_step], "quantiles": [{"p10": 1, "p50": 2, "p90": 3}]}, 1)
        for bad in (
            {"predicted": [{**base_step, "open": float("nan")}]},
            {"predicted": [{**base_step, "low": 0.0}]},
            {"predicted": [{**base_step, "close": -1.0}]},
            {"predicted": [{**base_step, "volume": float("inf")}]},
            {"predicted": [{"open": 1}]},
            {"predicted": [base_step], "quantiles": []},
            {"predicted": [base_step], "quantiles": [{"p10": 1, "p50": float("nan"), "p90": 3}]},
        ):
            with self.assertRaises(chart_forecast.ForecasterError, msg=str(bad)):
                good(bad, 1)

    def test_the_real_guard_treats_an_unreadable_status_as_a_kronos_strategy(self) -> None:
        class Redis:
            def __init__(self, value: Any = None, boom: bool = False) -> None:
                self.value, self.boom = value, boom

            async def get(self, _key: str) -> Any:
                if self.boom:
                    raise OSError("redis down")
                return self.value

        def state(redis: Any, active: list[dict[str, Any]]) -> Any:
            return SimpleNamespace(
                redis=redis,
                config=SimpleNamespace(node_status_key="nautilus:node:status"),
                deployments=SimpleNamespace(active=lambda: active),
            )

        dep = {
            "id": "d1",
            "instrument_count": 1,
            "instances": [{"slot": "AAAAA", "instrument_id": "BTCUSDT-LINEAR.BYBIT"}],
        }
        run = lambda st: asyncio.run(REAL_LIVE_KRONOS_ACTIVE(st))  # noqa: E731
        now = time.time()
        fresh = lambda forecast: json.dumps(  # noqa: E731
            {"ts": now, "deployment": {"id": "d1", "forecast": forecast}}
        )
        self.assertFalse(run(state(Redis(), [])), "nothing deployed: no strategy to protect")
        self.assertTrue(run(state(None, [dep])), "no redis")
        self.assertTrue(run(state(Redis(boom=True), [dep])), "redis raising")
        self.assertTrue(run(state(Redis(None), [dep])), "the key is missing")
        self.assertTrue(run(state(Redis("{not json"), [dep])), "bad JSON")
        self.assertTrue(run(state(Redis(json.dumps({"ts": now - 600})), [dep])), "a stale status")
        self.assertTrue(run(state(Redis(fresh({"state": "ok"})), [dep])), "a Kronos strategy runs")
        self.assertFalse(
            run(state(Redis(fresh(None)), [dep])), "a fresh status without a Kronos block"
        )

    def test_an_unreadable_node_status_protects_the_live_strategies(self) -> None:
        async def boom(_state: Any) -> bool:
            raise RuntimeError("redis")

        self.now = float(BASE + 3)
        self.store()
        chart = chart_forecast.ChartForecaster(self.env.app.state.platform.forecasts)
        chart.live_kronos_active = lambda: boom(None)
        import asyncio

        self.assertTrue(asyncio.run(chart._live_guard(self.now)))

    def test_the_caps_are_what_the_docs_say(self) -> None:
        self.assertEqual(chart_forecast.GLOBAL_SLOTS, 1)
        self.assertEqual(chart_forecast.CALL_TIMEOUT_S, 25.0)
        self.assertEqual(chart_forecast.MAX_ESTIMATED_SECONDS, 10.0)
        self.assertEqual(chart_forecast.LIVE_GUARD_S, 15.0)
        self.assertEqual(chart_forecast.BACKOFF_S, 15.0)


if __name__ == "__main__":
    unittest.main()
