"""
Patch 5.4, OPTIONAL integration test of `GET /api/forecast/chart` against the REAL forecaster (the Patch 5.2a image).

Skipped unless `KRONOS_INTEGRATION_URL` points at a running forecaster (see `test_kronos_integration.py` for the
throw-away container and network commands; `KRONOS_INTEGRATION_TOKEN` holds its token, if it has one). It proves, with
the real model on the CPU and the real wall clock:

* the full path: closed candles from a catalog -> the real model -> predicted candles after the last closed bar;
* the same closed bar and seed give identical ghost candles from two cold caches (determinism, 5.3's rule);
* the second request on the same bar is a cache read (no second inference).
"""

from __future__ import annotations

import os
import time
import unittest

from platform_api import catalog_ops

from .helpers import logged_in_env
from .test_chart_forecast import BASE, IID, INSTRUMENT, STEP, make_bars

URL = os.environ.get("KRONOS_INTEGRATION_URL", "")
TOKEN = os.environ.get("KRONOS_INTEGRATION_TOKEN", "")


def wait_for_a_safe_second() -> int:
    """
    Return the newest closed 1-minute open time, after making sure the bar boundary is not about to pass.
    """
    while time.time() % 60 > 52:
        time.sleep(1)
    return int(time.time()) // 60 * 60 - 60


@unittest.skipUnless(URL, "set KRONOS_INTEGRATION_URL to a running forecaster to run this test")
class TestRealForecasterOnTheChartEndpoint(unittest.TestCase):
    def env(self):  # noqa: ANN201
        from .test_chart_forecast import EmptyBybit

        bybit = EmptyBybit()
        env = logged_in_env(
            forecaster_url=URL, forecaster_token=TOKEN, public_transport=bybit.transport()
        )
        self.addCleanup(env.close)
        cat = catalog_ops.open_catalog(env.config.catalog_dir)
        catalog_ops.ensure_instrument(cat, INSTRUMENT)
        return env

    def store(self, env, last: int, count: int = 300) -> None:  # noqa: ANN001
        times = [last - k * 60 for k in range(count - 1, -1, -1)]
        bars = make_bars("1-MINUTE", times)
        with catalog_ops.write_lock(env.config.catalog_dir):
            catalog_ops.merge_bars(
                env.config.catalog_dir,
                catalog_ops.open_catalog(env.config.catalog_dir),
                str(bars[0].bar_type),
                bars,
            )

    def get(self, env, **params):  # noqa: ANN001, ANN201
        q = {"instrument_id": IID, "interval": "1-MINUTE", "lookback": 128, "horizon": 10, **params}
        return env.client.get("/api/forecast/chart", params=q)

    def test_ghost_candles_from_the_real_model_are_deterministic_and_cached(self) -> None:
        self.assertEqual(STEP["1-MINUTE"], 60)
        self.assertGreater(BASE, 0)
        last = wait_for_a_safe_second()
        first_env = self.env()
        self.store(first_env, last)
        r = self.get(first_env)
        self.assertEqual(r.status_code, 200, r.text)
        first = r.json()
        self.assertEqual(first["state"], "ready", first)
        self.assertFalse(first["cached"])
        self.assertEqual(first["anchor"]["t"], last)
        self.assertEqual(
            [c["t"] for c in first["candles"]], [last + 60 * (k + 1) for k in range(10)]
        )
        self.assertTrue(all(c["h"] >= c["l"] > 0 for c in first["candles"]))
        self.assertEqual(first["model"]["name"], "NeoQuasar/Kronos-small")
        # the same closed bar again: a cache read
        again = self.get(first_env).json()
        self.assertTrue(again["cached"])
        self.assertEqual(again["candles"], first["candles"])
        # a cold cache elsewhere computes the same candles from the same bar and seed
        second_env = self.env()
        self.store(second_env, last)
        other = self.get(second_env).json()
        self.assertEqual(other["state"], "ready", other)
        self.assertFalse(other["cached"])
        self.assertEqual(
            other["candles"], first["candles"], "same closed bar + seed = same forecast"
        )

    def test_samples_give_a_band(self) -> None:
        last = wait_for_a_safe_second()
        env = self.env()
        self.store(env, last)
        body = self.get(env, samples=2).json()
        self.assertEqual(body["state"], "ready", body)
        self.assertEqual(len(body["band"]), 10)
        self.assertTrue(all(p["p10"] <= p["p90"] for p in body["band"]))
        self.assertIsNotNone(body["summary"]["spread"])


if __name__ == "__main__":
    unittest.main()
