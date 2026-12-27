"""
Patch D58: faster Kronos forecasts and the queue in front of them.

* `execute` looks the cache up again before it asks: forecasts another preparation finished are not computed
  again, a key twice in a plan is computed once;
* `ForecastService`: a job with nothing to compute does not wait behind a job that computes, two jobs that
  need the same forecasts compute them once, the jobs that compute go in the order they asked;
* a released Kronos job is dated ahead in the inbox so plain jobs go first in the backtester.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from platform_api import forecast_prep as fp
from platform_api.backtests import KRONOS_QUEUE_DELAY_S, BacktestService
from platform_api.db import Database
from platform_api.forecast_service import ForecastService
from platform_worker import worker as backtester

from .test_kronos_prep import BAR_NS, BAR_TYPE, PIN, Base, block, make_rows


class TestRefresh(Base):
    def test_forecasts_another_preparation_finished_are_not_computed_again(self) -> None:
        first, second = self.plan(), self.plan()  # both planned before either ran
        self.assertEqual(len(first.missing()), len(second.missing()))
        a = self.execute(first)
        asked = len(self.stub.requests)
        b = self.execute(second)
        self.assertEqual(len(self.stub.requests), asked)  # nothing asked for the second
        self.assertEqual(b["nodes"], a["nodes"])
        self.assertEqual(b["meta"]["computed"], 0)

    def test_a_key_twice_in_one_plan_is_computed_once(self) -> None:
        plan = self.plan()
        plan.jobs.append(plan.jobs[0])
        self.execute(plan)
        self.assertEqual(len(self.stub.requests), len(plan.jobs) - 1)


# ---- the service: who waits for whom ----------------------------------------------------------------
class GateClient:
    """A forecaster client whose forecasts wait for `go`; counts the calls per window."""

    def __init__(self, go: threading.Event | None = None) -> None:
        self.go = go
        self.calls: list[int] = []
        self.lock = threading.Lock()

    def forecast(self, rows, interval, pred_len, samples, seed):  # noqa: ANN001
        if self.go is not None:
            self.go.wait(20)
        with self.lock:
            self.calls.append(rows[-1][0])
        closes = [r[4] for r in rows]
        last = closes[-1]
        predicted = [
            {
                "ts": 0,
                "open": last,
                "high": last * 1.001,
                "low": last * 0.999,
                "close": last,
                "volume": 1.0,
                "amount": 1.0,
            }
            for _ in range(pred_len)
        ]
        return {"predicted": predicted, "quantiles": None, "elapsed_ms": 1.0}


class FakeBacktests:
    def __init__(self) -> None:
        self.released: list[str] = []
        self.failed: list[tuple[str, str]] = []
        self.prep_cancel = None

    def set_prep_progress(self, job_id: str, fraction: float) -> None:
        pass

    def release(self, job_id: str, table: dict[str, Any]) -> bool:
        self.released.append(job_id)
        return True

    def fail_prep(self, job_id: str, message: str, state: str = "failed") -> None:
        self.failed.append((job_id, message))


class TestGate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = SimpleNamespace(
            data_dir=Path(self.tmp.name), forecaster_url="", forecaster_token="", catalog_dir=None
        )

    def service(self, client: GateClient) -> tuple[ForecastService, FakeBacktests]:
        back = FakeBacktests()
        svc = ForecastService(self.cfg, back, client)  # type: ignore[arg-type]
        return svc, back

    def plan(
        self, svc: ForecastService, seed: int, cached: bool = False, start: int = 100
    ) -> fp.Plan:
        plan = fp.build_plan(
            series=make_rows(),
            run_first=start,
            bar_type=BAR_TYPE,
            bar_ns=BAR_NS,
            blocks=[block(seed=seed)],
            pin=PIN,
            cache=svc.cache,
        )
        if cached:
            fp.execute(plan, GateClient(), svc.cache, lambda d, t: None, lambda: False)
            plan = fp.build_plan(
                series=make_rows(),
                run_first=start,
                bar_type=BAR_TYPE,
                bar_ns=BAR_NS,
                blocks=[block(seed=seed)],
                pin=PIN,
                cache=svc.cache,
            )
            self.assertEqual(plan.missing(), [])
        return plan

    async def until(self, cond, timeout: float = 15.0) -> None:  # noqa: ANN001
        end = time.monotonic() + timeout
        while not cond():
            if time.monotonic() > end:
                raise AssertionError("timed out")
            await asyncio.sleep(0.02)

    def test_a_job_with_everything_cached_does_not_wait_for_one_that_computes(self) -> None:
        async def go() -> None:
            go_event = threading.Event()
            client = GateClient(go_event)
            svc, back = self.service(client)
            slow = self.plan(svc, seed=1)  # needs new forecasts: blocks on the event
            warm = self.plan(svc, seed=2, cached=True)
            svc.start("slow", slow)
            await self.until(lambda: len(client.calls) == 0 and "slow" in svc._tasks)
            svc.start("warm", warm)
            await self.until(lambda: "warm" in back.released)
            self.assertNotIn("slow", back.released)  # still computing
            go_event.set()
            await self.until(lambda: "slow" in back.released)
            await svc.shutdown()

        asyncio.run(go())

    def test_two_jobs_that_need_the_same_forecasts_compute_them_once(self) -> None:
        async def go() -> None:
            go_event = threading.Event()
            client = GateClient(go_event)
            svc, back = self.service(client)
            first, second = self.plan(svc, seed=3), self.plan(svc, seed=3)
            want = len(first.missing())
            self.assertGreater(want, 3)
            svc.start("v1", first)
            svc.start("v2", second)
            go_event.set()
            await self.until(lambda: set(back.released) == {"v1", "v2"})
            self.assertEqual(len(client.calls), want)  # not twice
            await svc.shutdown()

        asyncio.run(go())

    def test_jobs_that_compute_go_in_the_order_they_asked(self) -> None:
        async def go() -> None:
            client = GateClient()
            svc, back = self.service(client)
            for n, name in enumerate(("a", "b", "c", "d")):
                svc.start(name, self.plan(svc, seed=10 + n))
            await self.until(lambda: len(back.released) == 4)
            self.assertEqual(back.released, ["a", "b", "c", "d"])
            await svc.shutdown()

        asyncio.run(go())

    def test_a_cancelled_job_that_waits_for_its_turn_is_dropped(self) -> None:
        async def go() -> None:
            go_event = threading.Event()
            client = GateClient(go_event)
            svc, back = self.service(client)
            svc.start("a", self.plan(svc, seed=20))
            svc.start("b", self.plan(svc, seed=21))
            await asyncio.sleep(0.2)
            svc.cancel("b")
            go_event.set()
            await self.until(
                lambda: "a" in back.released and ("b", "cancelled by user") in back.failed
            )
            self.assertNotIn("b", back.released)
            await svc.shutdown()

        asyncio.run(go())


class TestInboxOrder(unittest.TestCase):
    def test_a_released_kronos_job_is_dated_ahead_so_plain_jobs_go_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = Database(root / "p.db")
            self.addCleanup(db.close)
            svc = BacktestService(db, root / "jobs", root)
            db.execute(
                "INSERT INTO backtests (id, source, name, code_sha256, params_json, state, phase, progress, "
                "created_at) VALUES ('k1','compiled','x','h','{}','queued','forecasting',0.4,1)"
            )
            svc._pending["k1"] = {"job_id": "k1", "kind": "backtest"}
            self.assertTrue(svc.release("k1", {"nodes": {}}))
            inbox = root / "jobs" / "inbox"
            kronos = inbox / "k1.json"
            self.assertGreater(kronos.stat().st_mtime, time.time() + KRONOS_QUEUE_DELAY_S - 5)
            time.sleep(0.02)
            plain = inbox / "p1.json"  # a plain job submitted AFTER the Kronos job was released
            plain.write_text(json.dumps({"job_id": "p1"}))
            self.assertEqual([p.stem for p in backtester._inbox_jobs(inbox)], ["p1", "k1"])
            # the Kronos jobs keep their own order
            db.execute(
                "INSERT INTO backtests (id, source, name, code_sha256, params_json, state, phase, progress, "
                "created_at) VALUES ('k2','compiled','x','h','{}','queued','forecasting',0.4,2)"
            )
            svc._pending["k2"] = {"job_id": "k2", "kind": "backtest"}
            svc.release("k2", {"nodes": {}})
            self.assertEqual([p.stem for p in backtester._inbox_jobs(inbox)], ["p1", "k1", "k2"])
            self.assertIsNotNone(os)


if __name__ == "__main__":
    unittest.main()
