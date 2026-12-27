"""
Patch D46: a backtest that the sandbox ends because it is too big (too many trades, out of memory) is stored
as a failed backtest with the sandbox's message.

The results below are exactly the documents the worker publishes (`platform_worker.memory_guard` makes the
messages): `{"status": "failed", "kind": "job", "error": ...}`.
"""

from __future__ import annotations

import json
import unittest

from platform_worker import memory_guard

from .test_kronos_api import Base

TOO_MANY_TRADES = (
    "too many trades: this backtest made 133,333, more than the 100,000 this backtester can report. "
    + memory_guard.REMEDY
)
OUT_OF_MEMORY = memory_guard.out_of_memory_message("running", 3500, 3800)


class TestFailedSandboxJob(Base):
    with_stub = False

    def run_and_fail(self, message: str) -> dict:
        r = self.submit(self.ema)
        self.assertEqual(r.status_code, 202, r.text)
        jid = r.json()["id"]
        self.inbox(jid).unlink()
        doc = {"status": "failed", "kind": "job", "error": message}
        (self.env.config.jobs_dir / "results" / f"{jid}.json").write_text(json.dumps(doc))
        return self.wait(jid, lambda job: job["state"] not in ("queued", "running"))

    def test_the_message_of_the_sandbox_is_stored_with_the_failed_run(self) -> None:
        for message in (TOO_MANY_TRADES, OUT_OF_MEMORY):
            job = self.run_and_fail(message)
            self.assertEqual(job["state"], "failed")
            self.assertEqual(job["error"], message)
            listed = self.c.get("/api/backtests").json()["backtests"]
            stored = next(b for b in listed if b["id"] == job["id"])
            self.assertEqual((stored["state"], stored["error"]), ("failed", message))


if __name__ == "__main__":
    unittest.main()
