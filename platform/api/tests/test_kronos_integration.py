"""
Patch 5.3, OPTIONAL integration test against the REAL forecaster (the Patch 5.2a image with its weights).

Skipped unless `KRONOS_INTEGRATION_URL` points at a running forecaster (and `KRONOS_INTEGRATION_TOKEN` holds
its token, if it has one). It proves, with the real model on the CPU:

* the end-to-end shape: the API's client -> plan -> execute -> the table the sandbox accepts;
* determinism: the same candles and seed give the SAME forecast over HTTP, twice; two cold caches give two
  identical tables; a different seed gives a different one;
* the cache: a second run asks the service for nothing.

Run it in throw-away containers (nothing of the live stack is touched), for example:

    docker network create --internal kt53
    docker run -d --name kf53 --network kt53 --read-only --tmpfs /tmp:size=256m --cap-drop ALL \
        -v zevs_free_forecaster_models:/models:ro -e FORECASTER_MODEL_DIR=/models -e HF_HUB_OFFLINE=1 \
        -e FORECASTER_THREADS=8 -e OMP_NUM_THREADS=8 --cpus 8 ghcr.io/alertx1978/zevs-forecaster:1.0.0
    docker run --rm --network kt53 -e KRONOS_INTEGRATION_URL=http://kf53:8090 \
        -v "$PWD/platform/api:/srv/platform_api:ro" -v "$PWD/platform/worker:/srv/platform_worker:ro" \
        -v "$PWD/node:/srv/node:ro" -w /srv ghcr.io/alertx1978/zevs-api:1.0.0 \
        python -m unittest platform_api.tests.test_kronos_integration
    docker rm -f kf53; docker network rm kt53
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from platform_api import forecast_prep as fp
from platform_api import forecaster_client as fc
from platform_worker import fixtures, kronos_table
from platform_worker.tests import kronos_stub

URL = os.environ.get("KRONOS_INTEGRATION_URL", "")
TOKEN = os.environ.get("KRONOS_INTEGRATION_TOKEN", "")
BAR_NS = 60_000_000_000
BAR_TYPE = "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"


@unittest.skipUnless(URL, "set KRONOS_INTEGRATION_URL to a running forecaster to run this test")
class TestRealForecaster(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = fc.ForecasterClient(URL, TOKEN, timeout_s=180)
        end = time.time() + 120
        while time.time() < end:  # the model takes a few seconds to load
            if cls.client.health()["reachable"]:
                break
            time.sleep(1)
        cls.rows = kronos_stub.rows_of(fixtures.make_bars(fixtures.make_instrument(), 260))

    def plan(self, cache: fp.ForecastCache, seed: int = 42) -> fp.Plan:
        block = fp.Block(2, "kr", 128, 10, 1, seed, 40, "node")
        pin = fc.model_pin(self.client.info())
        return fp.build_plan(
            series=self.rows,
            run_first=130,
            bar_type=BAR_TYPE,
            bar_ns=BAR_NS,
            blocks=[block],
            pin=pin,
            cache=cache,
        )

    def test_the_service_is_the_pinned_one(self) -> None:
        health = self.client.health()
        self.assertTrue(health["reachable"], health)
        info = self.client.info()
        self.assertEqual(info["model"], "NeoQuasar/Kronos-small")
        self.assertTrue(info["deterministic_algorithms"])
        self.assertEqual(len(info["revision"]), 40)

    def test_the_same_candles_and_seed_give_the_same_bytes(self) -> None:
        window = self.rows[:128]
        first = self.client.forecast(window, 60, 10, 2, 42)
        second = self.client.forecast(window, 60, 10, 2, 42)
        for key in ("predicted", "quantiles"):
            self.assertEqual(json.dumps(first[key]), json.dumps(second[key]), key)
        self.assertEqual(fc.summarize(first), fc.summarize(second))
        other = self.client.forecast(window, 60, 10, 2, 43)
        self.assertNotEqual(json.dumps(first["predicted"]), json.dumps(other["predicted"]))
        # the shape the block relies on
        self.assertEqual(len(first["predicted"]), 10)
        self.assertEqual(first["predicted"][0]["ts"], window[-1][0] // 10**9 + 60)
        close, high, low, spread = fc.summarize(first)
        self.assertGreater(high, 0)
        self.assertGreaterEqual(high, max(close, low))
        self.assertIsNotNone(spread)

    def test_end_to_end_cold_runs_agree_and_the_cache_answers_the_rest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tables = []
            for name in ("a", "b"):  # two cold caches: two independent computations
                cache = fp.ForecastCache(Path(tmp) / f"{name}.sqlite3")
                self.addCleanup(cache.close)
                plan = self.plan(cache)
                self.assertGreaterEqual(len(plan.jobs), 3)
                tables.append(
                    fp.execute(plan, self.client, cache, lambda d, t: None, lambda: False)
                )
            self.assertEqual(tables[0]["nodes"], tables[1]["nodes"])  # deterministic end to end
            feed, every = kronos_table.parse(json.loads(json.dumps(tables[0])))
            self.assertEqual(every, {2: 40})
            self.assertGreaterEqual(feed.count, 3)
            # the cache: a third run asks nothing
            cache = fp.ForecastCache(Path(tmp) / "a.sqlite3")
            self.addCleanup(cache.close)
            warm = self.plan(cache)
            self.assertEqual(warm.missing(), [])
            self.assertEqual(
                fp.execute(warm, self.client, cache, lambda d, t: None, lambda: False)["nodes"],
                tables[0]["nodes"],
            )
            # another seed is another forecast
            differs = fp.execute(
                self.plan(cache, seed=7), self.client, cache, lambda d, t: None, lambda: False
            )
            self.assertNotEqual(differs["nodes"], tables[0]["nodes"])

    def test_a_bad_window_is_rejected_cleanly(self) -> None:
        gappy = self.rows[:60] + self.rows[61:129]
        with self.assertRaises(fc.ForecasterError) as ctx:
            self.client.forecast(gappy, 60, 10, 1, 42)
        self.assertEqual(ctx.exception.kind, "rejected")


if __name__ == "__main__":
    unittest.main()
