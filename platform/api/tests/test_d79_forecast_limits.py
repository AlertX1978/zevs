"""
Patch D79: the forecast limit counts only the forecasts still to compute.

Two separate limits instead of one count of every forecast:

* the compute limit (`MAX_FORECASTS`, `MAX_SECONDS`): per run, counts
  the forecasts still to compute; forecasts already stored never count;
* the size limit (`MAX_BACKTEST_FORECASTS`): per backtest, counts
  every forecast the backtest carries, stored or not, because they all go into one job file.

The tests cover the limit functions, a real job file built by the real submit code at the size limit, and the
backtest routes.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from platform_api import forecast_prep as fp
from platform_api.backtests import (
    FEATURE_FUNDING,
    FEATURE_LIMIT,
    MAX_CODE_BYTES,
    MAX_JOB_BYTES,
    BacktestRequest,
    BacktestService,
)
from platform_api.compiler import compile_graph
from platform_api.db import Database
from platform_api.forecast_service import limits_doc
from platform_api.funding import Funding
from platform_worker import kronos_table
from platform_worker import worker as backtester

from .d78_graphs import largest
from .test_kronos_api import Base
from .test_kronos_prep import BAR_NS, BAR_TYPE, PIN, block

# a period inside the catalog of the test (700 one-minute bars from 08:53), 64 bars after its first bar: the
# rough count of the early look then equals the real one
INSIDE = {"start": "2025-10-09T10:00:00Z", "end": "2025-10-09T20:30:00Z"}
BAR_HOUR_NS = 3_600_000_000_000
T0 = 1_700_000_000_000_000_000
GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))


def synthetic_plan(total: int, stored: int, **block_kw: Any) -> fp.Plan:
    """
    A plan of `total` forecasts of one block of which the first `stored` are in the cache.
    """
    jobs = [fp.Job(f"k{i}", 0, i, T0 + i * BAR_NS) for i in range(total)]
    cached = {f"k{i}": (100.0, 100.5, 101.0, 99.0, 0.01) for i in range(stored)}
    return fp.Plan([block(**block_kw)], BAR_TYPE, BAR_NS, PIN, [], jobs, cached=cached)


def assess(plan: fp.Plan, **kw: Any) -> dict[str, Any]:
    return fp.assess(plan, None, {"reachable": True}, **kw)


class TestComputeLimit(unittest.TestCase):
    def test_all_forecasts_stored_and_a_total_over_the_limit_is_accepted(self) -> None:
        with mock.patch.object(fp, "MAX_FORECASTS", 20):
            doc = assess(synthetic_plan(30, 30))
        self.assertNotIn("refuse", doc)
        self.assertEqual((doc["forecasts"], doc["cached"], doc["missing"]), (30, 30, 0))

    def test_some_stored_and_the_rest_within_the_limit_is_accepted(self) -> None:
        with mock.patch.object(fp, "MAX_FORECASTS", 20):
            self.assertNotIn("refuse", assess(synthetic_plan(500, 480)))

    def test_exactly_the_limit_still_to_compute_passes_and_one_more_is_refused(self) -> None:
        with mock.patch.object(fp, "MAX_FORECASTS", 20):
            self.assertNotIn("refuse", assess(synthetic_plan(40, 20)))  # 20 missing
            doc = assess(synthetic_plan(40, 19))  # 21 missing
        self.assertEqual(doc["refuse"]["code"], "kronos_too_many_forecasts")

    def test_the_text_names_the_limit_and_the_numbers_and_the_way_out(self) -> None:
        with mock.patch.object(fp, "MAX_FORECASTS", 20):
            text = assess(synthetic_plan(40, 19))["refuse"]["message"]
        for part in (
            "40 Kronos forecasts",  # needed in total
            "19 are stored",
            "21 still have to be computed",
            "the limit is 20 forecasts still to compute per run",
            "Run a shorter period first",
            "its forecasts are stored",
            "larger 'Every N bars'",  # the old advice stays
            "longer bar interval",
        ):
            self.assertIn(part, text)

    def test_the_time_limit_counts_the_missing_forecasts_only(self) -> None:
        with mock.patch.object(fp, "MAX_SECONDS", 1.0):
            self.assertIn("refuse", assess(synthetic_plan(10, 0)))
            doc = assess(synthetic_plan(10, 10))  # nothing to compute: no time
        self.assertNotIn("refuse", doc)

    def test_the_time_text_names_the_time_limit(self) -> None:
        with mock.patch.object(fp, "MAX_SECONDS", 1.0):
            text = assess(synthetic_plan(10, 0))["refuse"]["message"]
        self.assertIn("the limit is 1 s of computing per run", text)

    def test_the_refusal_function_keeps_its_old_call(self) -> None:
        refuse = fp.refusal(10, 7 * 3600.0, [block()], BAR_NS)
        assert refuse is not None
        self.assertEqual(refuse["code"], "kronos_too_many_forecasts")
        self.assertIn("7.0 h", refuse["message"])


class TestSizeLimit(unittest.TestCase):
    def test_the_size_limit_counts_stored_forecasts_too(self) -> None:
        with mock.patch.object(fp, "MAX_BACKTEST_FORECASTS", 30):
            doc = assess(synthetic_plan(31, 31))
        self.assertEqual(doc["refuse"]["code"], "kronos_backtest_too_large")

    def test_exactly_the_size_limit_passes(self) -> None:
        with mock.patch.object(fp, "MAX_BACKTEST_FORECASTS", 30):
            self.assertNotIn("refuse", assess(synthetic_plan(30, 30)))
            self.assertNotIn("refuse", assess(synthetic_plan(30, 0)))

    def test_the_text_names_the_limit_and_the_numbers(self) -> None:
        with mock.patch.object(fp, "MAX_BACKTEST_FORECASTS", 30):
            text = assess(synthetic_plan(36, 20))["refuse"]["message"]
        for part in (
            "this backtest would carry 36 Kronos forecasts",
            "20 stored, 16 still to compute",
            "at most 30 forecasts, stored or not",
            "Stored forecasts do not help",
            "larger 'Every N bars' (now 5; about 6 or more would fit)",
            "shorter period",
        ):
            self.assertIn(part, text)
        self.assertNotIn("Run a shorter period first", text)  # that way out does not help here

    def test_the_size_limit_is_named_first_when_both_are_over(self) -> None:
        with (
            mock.patch.object(fp, "MAX_BACKTEST_FORECASTS", 30),
            mock.patch.object(fp, "MAX_FORECASTS", 20),
        ):
            self.assertEqual(
                assess(synthetic_plan(40, 0))["refuse"]["code"], "kronos_backtest_too_large"
            )

    def test_the_document_names_both_limits(self) -> None:
        doc = assess(synthetic_plan(3, 0))
        self.assertEqual(doc["max_forecasts"], fp.MAX_FORECASTS)
        self.assertEqual(doc["max_seconds"], fp.MAX_SECONDS)
        self.assertEqual(doc["max_backtest_forecasts"], fp.MAX_BACKTEST_FORECASTS)

    def test_the_limits_and_their_codes(self) -> None:
        self.assertEqual(fp.MAX_FORECASTS, 5000)
        self.assertEqual(fp.MAX_SECONDS, 6 * 3600.0)
        self.assertGreaterEqual(fp.MAX_BACKTEST_FORECASTS, 9240)  # 385 days of hourly forecasts
        self.assertLessEqual(
            fp.MAX_BACKTEST_FORECASTS, kronos_table.MAX_ROWS
        )  # the backtester's own
        self.assertNotEqual(fp.CODE_SIZE, fp.CODE_COMPUTE)
        self.assertEqual(fp.CODE_COMPUTE, "kronos_too_many_forecasts")

    def test_the_document_of_an_early_refusal(self) -> None:
        self.assertEqual(limits_doc(5)["max_backtest_forecasts"], fp.MAX_BACKTEST_FORECASTS)
        self.assertTrue(limits_doc(5, approximate=True)["approximate"])
        with mock.patch.object(fp, "MAX_BACKTEST_FORECASTS", 4):
            size = fp.size_refusal(5, [block()], 0)
        assert size is not None
        self.assertIn("this backtest would carry 5", size["message"])


# ---- a real job file at the size limit ---------------------------------------------------------------------
def big_plan(rows: int, *, theoretical: bool = False) -> fp.Plan:
    """
    `rows` forecasts of one hourly block with the longest numbers a row can hold. `theoretical`: the longest
    a Python float is written (17 digits and a three-digit exponent); else the smallest prices the lab trades.
    """
    low = theoretical
    jobs = [fp.Job(f"k{i}", 0, i, T0 + i * BAR_HOUR_NS) for i in range(rows)]
    cached = {}
    for i in range(rows):
        wiggle = 1.0 + i * 1e-16
        if low:
            v = 1.2345678901234567e-300 * wiggle
        else:
            v = (0.0000001234567890123 + i * 1e-12) * wiggle
        cached[f"k{i}"] = (v, v * 1.1, v * 1.2, v * 0.9, v * 0.01)
    plan_block = block(index=0, every=1, every_source="node", lookback=2048)
    return fp.Plan([plan_block], BAR_TYPE, BAR_HOUR_NS, PIN, [], jobs, cached=cached)


class TestJobFileAtTheLimit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "p.db")
        self.addCleanup(self.db.close)
        self.svc = BacktestService(self.db, self.root / "jobs", self.root)

    def release(self, rows: int, code_bytes: int, *, theoretical: bool = False) -> tuple[bool, str]:
        """
        Submit a job with the real submit code and release it with a table of `rows` forecasts. Returns
        whether it was released and the job id.
        """
        plan = big_plan(rows, theoretical=theoretical)
        table = fp.table_of(plan)
        req = BacktestRequest(start="2025-01-01T00:00:00Z", end="2026-01-01T00:00:00Z")
        job = self.svc.submit(
            req,
            code='"' * code_bytes,  # every byte becomes two in the file
            code_sha256="h" * 64,
            instrument_id="BTCUSDT-LINEAR.BYBIT",
            interval="1h",
            origin="compiled",
            name="n",
            strategy_id="s",
            strategy_version=1,
            kronos={"blocks": [b.to_json() for b in plan.blocks]},
            trace_nodes=[f"node_{i:04d}_abcdefgh" for i in range(300)],
            inputs={f"input_{i}": 1234.56789012345 for i in range(20)},
            defer=True,
        )
        jid = job.get("id") or job["job_id"]
        return self.svc.release(jid, table), jid

    def inbox_size(self, jid: str) -> int:
        return (self.root / "jobs" / "inbox" / f"{jid}.json").stat().st_size

    def test_a_job_at_the_size_limit_with_the_largest_code_fits(self) -> None:
        # a stress case, not a case a Kronos job can reach: 200,000 bytes of code that all escape to two
        # (compiled code, the only code with Kronos blocks, escapes by about 3 %: see the test below)
        for theoretical in (False, True):
            ok, jid = self.release(
                fp.MAX_BACKTEST_FORECASTS, MAX_CODE_BYTES, theoretical=theoretical
            )
            self.assertTrue(ok, theoretical)
            size = self.inbox_size(jid)
            self.assertLessEqual(size, MAX_JOB_BYTES - 100_000, (theoretical, size))
            self.assertLess(size, backtester.MAX_JOB_BYTES)  # what the backtester reads

    def test_a_realistic_job_at_the_size_limit_with_funding_fits(self) -> None:
        """
        The largest legal job that carries Kronos forecasts: Realistic, 270 days with 1-hour funding (6,600
        rows and 20 uncovered ranges), 9,300 forecasts of the longest numbers over 16 blocks, real
        compiled code at the largest size, a long trace, 32 inputs and other coins.
        """
        rows, blocks = fp.MAX_BACKTEST_FORECASTS, 16
        names = [block(index=i, node_id=f"n{i}", every=1) for i in range(blocks)]
        v0 = 1.2345678901234567e-300
        jobs = [fp.Job(f"k{i}", i % blocks, i, T0 + i * BAR_HOUR_NS) for i in range(rows)]
        cached = {}
        for i in range(rows):
            v = v0 * (1.0 + i * 1e-16)
            cached[f"k{i}"] = (v, v * 1.1, v * 1.2, v * 0.9, v * 0.01)
        plan = fp.Plan(names, BAR_TYPE, BAR_HOUR_NS, PIN, [], jobs, cached=cached)
        table = fp.table_of(plan)
        code = "".join(f.read_text() for f in sorted(GOLDEN.glob("*.py")))
        self.assertTrue(code.isascii())
        code = code[:MAX_CODE_BYTES]
        self.assertEqual(len(code.encode()), MAX_CODE_BYTES)
        req = BacktestRequest(
            start="2025-01-01T00:00:00Z", end="2025-09-28T00:00:00Z", mode="realistic", funding=True
        )
        job = self.svc.submit(
            req,
            code=code,
            code_sha256="h" * 64,
            instrument_id="BTCUSDT-LINEAR.BYBIT",
            interval="1h",
            origin="compiled",
            name="n",
            strategy_id="s",
            strategy_version=1,
            kronos={"blocks": [b.to_json() for b in plan.blocks]},
            trace_nodes=[f"{i:03d}" + "n" * 37 for i in range(200)],
            inputs={f"{i:02d}" + "i" * 30: 1234.56789012345 for i in range(32)},
            feeds=[
                {"instrument_id": f"COIN{i}USDT-LINEAR.BYBIT", "base_interval": "1-HOUR"}
                for i in range(3)
            ],
            features=[FEATURE_FUNDING, FEATURE_LIMIT],
            defer=True,
        )
        jid = job.get("id") or job["job_id"]
        t0 = 1_735_689_600_000
        funding = Funding(
            rows=[(t0 + i * 3_600_000, -1.2345678901234567e-05) for i in range(6600)],
            uncovered=[(t0 + i * 10_000_000, t0 + i * 10_000_000 + 5_000_000) for i in range(20)],
            covered=(t0, t0 + 6600 * 3_600_000),
        )
        self.svc.set_funding(jid, funding)
        self.assertTrue(self.svc.release(jid, table))
        size = self.inbox_size(jid)
        self.assertLessEqual(size, MAX_JOB_BYTES - 50_000, size)
        written = json.loads((self.root / "jobs" / "inbox" / f"{jid}.json").read_text())
        self.assertEqual(len(written["funding"]["rows"]), 6600)
        self.assertEqual(written["mode"], "realistic")
        feed, _ = kronos_table.parse(written["forecasts"])
        self.assertEqual(feed.count, fp.MAX_BACKTEST_FORECASTS)

    def test_compiled_code_is_ascii_and_escapes_little(self) -> None:
        """
        The size limit assumes the code of a Kronos job is compiled code: ASCII, and about 3 % longer once
        written as JSON. Pinned here for every golden strategy and the largest graph of the D78 tests.
        """
        codes = {f.name: f.read_text() for f in sorted(GOLDEN.glob("*.py"))}
        compiled = compile_graph(largest())
        self.assertTrue(compiled.ok)
        codes["d78 largest"] = compiled.code
        self.assertGreater(len(codes), 50)
        for name, code in codes.items():
            self.assertTrue(code.isascii(), name)
            self.assertLessEqual(len(json.dumps(code)) - 2, 1.05 * len(code), name)

    def test_the_backtester_accepts_the_table_at_the_limit(self) -> None:
        table = fp.table_of(big_plan(fp.MAX_BACKTEST_FORECASTS))
        feed, every = kronos_table.parse(table)
        self.assertEqual(feed.count, fp.MAX_BACKTEST_FORECASTS)
        self.assertEqual(every, {0: 1})

    def test_a_row_is_never_longer_than_the_figure_the_limit_was_derived_from(self) -> None:
        plan = big_plan(1000, theoretical=True)
        rows = fp.table_of(plan)["nodes"]["0"]
        longest = max(len(json.dumps(r, separators=(",", ":"))) + 1 for r in rows)
        self.assertLessEqual(longest, 146)
        # a row whose values after the base price are negative is one byte longer per sign
        v = 1.2345678901234567e-300
        row = [T0 + 10**15, v, -v * 1.1, -v * 1.2, -v * 0.9, -v * 0.01]
        negative = len(json.dumps(row, separators=(",", ":"))) + 1
        self.assertLessEqual(negative, 146)
        self.assertGreaterEqual(negative, longest)

    def test_the_last_guard_gives_a_plain_message(self) -> None:
        rows = kronos_table.MAX_ROWS  # more than the size limit lets through
        ok, jid = self.release(rows, MAX_CODE_BYTES, theoretical=True)
        self.assertFalse(ok)
        got = self.db.one("SELECT state, error FROM backtests WHERE id=?", (jid,))
        self.assertEqual(got["state"], "failed")
        self.assertIn("job file is too large for the backtester", got["error"])
        self.assertIn("larger 'Every N bars'", got["error"])
        self.assertFalse((self.root / "jobs" / "inbox" / f"{jid}.json").exists())


# ---- the backtest routes --------------------------------------------------------------------------------
class TestBacktestRoutes(Base):
    def total(self) -> int:
        r = self.preflight(self.basic, **INSIDE)
        self.assertEqual(r.status_code, 200, r.text)
        doc = r.json()["forecast"]
        self.assertEqual((doc["cached"], doc["missing"]), (0, doc["forecasts"]))
        return int(doc["forecasts"])

    def store(self) -> None:
        job = self.submit(self.basic, **INSIDE).json()
        self.wait(job["id"], lambda j: j["phase"] == "queued")

    def test_stored_forecasts_do_not_count_toward_the_compute_limit(self) -> None:
        total = self.total()
        self.assertGreater(total, 30)
        with mock.patch.object(fp, "MAX_FORECASTS", total - 1):
            cold = self.preflight(self.basic, **INSIDE)
            self.assertEqual(cold.status_code, 422, cold.text)
            self.assertEqual(cold.json()["error"], "kronos_too_many_forecasts")
        self.store()
        with mock.patch.object(fp, "MAX_FORECASTS", total - 1):
            warm = self.preflight(self.basic, **INSIDE)
            self.assertEqual(warm.status_code, 200, warm.text)
            self.assertEqual(warm.json()["forecast"]["missing"], 0)
            self.assertEqual(warm.json()["forecast"]["max_forecasts"], total - 1)
            made = self.submit(self.basic, **INSIDE)
            self.assertEqual(made.status_code, 202, made.text)

    def test_exactly_the_limit_to_compute_passes_and_one_less_is_refused(self) -> None:
        total = self.total()
        with mock.patch.object(fp, "MAX_FORECASTS", total):
            self.assertEqual(self.preflight(self.basic, **INSIDE).status_code, 200)
        with mock.patch.object(fp, "MAX_FORECASTS", total - 1):
            refused = self.submit(self.basic, **INSIDE)
            self.assertEqual(refused.status_code, 422, refused.text)
            body = refused.json()
            self.assertEqual(body["error"], "kronos_too_many_forecasts")
            self.assertIn(f"{total} Kronos forecasts", body["message"])
            self.assertIn("Run a shorter period first", body["message"])
        self.assertEqual(self.c.get("/api/backtests").json()["backtests"], [])

    def test_the_size_limit_refuses_even_when_everything_is_stored(self) -> None:
        total = self.total()
        self.store()
        with mock.patch.object(fp, "MAX_BACKTEST_FORECASTS", total - 1):
            for resp in (self.preflight(self.basic, **INSIDE), self.submit(self.basic, **INSIDE)):
                self.assertEqual(resp.status_code, 422, resp.text)
                body = resp.json()
                self.assertEqual(body["error"], "kronos_backtest_too_large")
                self.assertIn(f"would carry {total} Kronos forecasts", body["message"])
                self.assertIn(f"at most {total - 1} forecasts", body["message"])
                self.assertEqual(body["forecast"]["missing"], 0)
                self.assertEqual(body["forecast"]["max_backtest_forecasts"], total - 1)
        with mock.patch.object(fp, "MAX_BACKTEST_FORECASTS", total):
            self.assertEqual(self.preflight(self.basic, **INSIDE).status_code, 200)

    def test_the_early_refusal_of_a_huge_period_carries_the_limits(self) -> None:
        r = self.preflight(self.basic, start="2010-01-01T00:00:00Z", end="2025-12-01T00:00:00Z")
        self.assertEqual(r.status_code, 422)
        body = r.json()
        self.assertEqual(body["error"], "kronos_backtest_too_large")
        forecast = body["forecast"]
        self.assertEqual(
            (forecast["max_forecasts"], forecast["max_backtest_forecasts"]),
            (fp.MAX_FORECASTS, fp.MAX_BACKTEST_FORECASTS),
        )
        self.assertGreater(forecast["forecasts"], fp.MAX_BACKTEST_FORECASTS)
        self.assertIn("larger 'Every N bars'", body["message"])

    def test_a_refusal_for_compute_carries_the_full_document(self) -> None:
        total = self.total()
        with mock.patch.object(fp, "MAX_FORECASTS", 10):
            self.assertGreater(total, 10 * 1.05)  # the early look must let it through
            refused = self.preflight(self.basic, **INSIDE)
        self.assertEqual(refused.json()["error"], "kronos_too_many_forecasts")
        self.assertIn("blocks", refused.json()["forecast"])  # the full document, not the rough one


if __name__ == "__main__":
    unittest.main()
