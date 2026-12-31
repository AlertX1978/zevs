"""
Patch 2.9: the backtest export bundle and the stored block trace.

A finished run is made with the REAL engine (`platform_worker.runner.execute` with a trace on the
EMA-cross golden) and then published the way the worker does it (result file, trace file), so the export
and the analysis context are tested against real recorded data. The provider is always mocked.
"""

from __future__ import annotations

import ast
import copy
import errno
import json
import re
import shutil
import unittest
from collections import namedtuple
from pathlib import Path
from typing import Any
from unittest import mock

from platform_api import backtest_export
from platform_api.backtests import valid_trace
from platform_api.compiler import codegen, compile_graph
from platform_api.compiler import graph as graphlib
from platform_worker import fixtures
from platform_worker import trace as wtrace

from .helpers import Env
from .test_api import golden_graph

GOLDEN = Path(__import__("os").environ.get("GOLDEN_DIR", "/srv/golden"))
FIXTURE = json.loads((GOLDEN / "trace_ema_cross.fixture.json").read_text())
BARS = FIXTURE["result"]["summary"]["bars"]


class Base(unittest.TestCase):
    """
    An API with one EMA-cross strategy and helpers to finish backtests with real engine output.
    """

    def setUp(self) -> None:
        self.env = Env()
        self.addCleanup(self.env.close)
        self.env.login()
        self.c = self.env.client
        self.graph = golden_graph("ema_cross")
        self.sid = self.c.post(
            "/api/strategies", json={"name": "EMA cross", "graph": self.graph}, headers=self.env.mh
        ).json()["id"]
        from platform_api import catalog_ops

        self.instrument = fixtures.make_instrument()
        self.bars = fixtures.make_bars(self.instrument, 50)
        cat = catalog_ops.open_catalog(self.env.config.catalog_dir)
        cat.write_instruments([self.instrument])
        cat.write_bars(self.bars)

    def submit(self, **kw: Any) -> dict[str, Any]:
        body = {
            "source": "strategy",
            "strategy_id": self.sid,
            "start": "2025-10-01T00:00:00Z",
            "end": "2025-12-01T00:00:00Z",
            **kw,
        }
        r = self.c.post("/api/backtests", json=body, headers=self.env.mh)
        self.assertEqual(r.status_code, 202, r.text)
        return r.json()

    def finish(self, publish_trace: bool = True, **kw: Any) -> str:
        """
        Submit, then publish the files the worker would write for a run of the EMA cross: the real
        engine output stored in `golden/trace_ema_cross.fixture.json` (made by the backtester test
        `TestApiFixture`; the API image has no pandas, so it cannot run the engine itself).
        """
        job_id = self.submit(**kw)["id"]
        jobs = self.env.config.jobs_dir
        (jobs / "inbox" / f"{job_id}.json").unlink()
        result = copy.deepcopy(FIXTURE["result"])
        doc = copy.deepcopy(FIXTURE["trace"])
        if not (kw.get("trace") or {}).get("full"):
            doc.pop("full")
        (jobs / "results" / f"{job_id}.json").write_text(json.dumps(result))
        if publish_trace:
            (jobs / "results" / f"{job_id}.trace.json").write_text(json.dumps(doc))
        self.result = result
        self.trace_doc = doc
        return job_id

    def export(self, job_id: str) -> Any:
        return self.c.get(f"/api/backtests/{job_id}/export")


class TestMarkers(unittest.TestCase):
    def test_new_bundles_carry_the_new_marker_and_the_old_one_is_still_known(self) -> None:
        # Patch D67b: nothing reads a bundle back today; whatever reads one later must accept both
        self.assertEqual(backtest_export.FORMAT, "zevs-backtest-export")
        self.assertEqual(backtest_export.OLD_FORMAT, "nautilus-backtest-export")
        self.assertEqual(
            backtest_export.ACCEPTED_FORMATS, ("zevs-backtest-export", "nautilus-backtest-export")
        )


class TestCompilerIsolation(unittest.TestCase):
    """
    The block trace lives entirely in the worker: the generated modules (and so the live node, which
    runs them) are byte-identical to the compiler v24 snapshots; no golden `.py` changed in Patch 2.9.
    """

    def test_every_golden_graph_still_compiles_to_its_snapshot_without_any_trace_code(self) -> None:
        graphs = sorted(GOLDEN.glob("*.graph.json"))
        self.assertGreater(len(graphs), 80)
        for path in graphs:
            code = compile_graph(json.loads(path.read_text())).code
            self.assertEqual(
                code,
                path.with_name(path.name[: -len(".graph.json")] + ".py").read_text(),
                path.name,
            )
            self.assertNotIn("monitoring", code)
            self.assertNotIn("snapshot_bars", code)
            self.assertNotIn("_trace", code)

    def test_the_compiler_version_is_unchanged(self) -> None:
        self.assertEqual(codegen.COMPILER_VERSION, 30)

    def test_the_config_of_a_compiled_strategy_has_no_trace_option(self) -> None:
        code = (GOLDEN / "kitchen_sink.py").read_text()
        self.assertNotIn("trace", code.lower().replace("traceback", ""))


class TestCoupling(unittest.TestCase):
    """
    The worker's recorder reads names the compiler emits. Fail HERE (not silently in production) if the
    generated modules stop matching what `platform_worker/trace.py` relies on.
    """

    # method -> the leading parameters `trace._describe` / the recorder rely on
    SIGNATURES = {
        "_enter": ["self", "side", "size_spec", "close_opposite", "allow_add", "price"],
        "_skip": ["self", "reason", "detail"],
        "_start_exit": ["self", "reason", "price"],
        "_partial_close": ["self", "pct", "once", "slot", "price"],
        "_reverse": ["self", "size_spec", "price"],
        "_cancel_orders": ["self", "reason"],
        "_place_rest": [
            "self",
            "kind",
            "side",
            "size_spec",
            "close_opposite",
            "allow_add",
            "price",
        ],
    }

    def modules(self):  # type: ignore[no-untyped-def]
        for path in sorted(GOLDEN.glob("*.graph.json")):
            graph = json.loads(path.read_text())
            code = compile_graph(graph).code or ""
            yield path.name, graph, code

    def test_every_column_belongs_to_the_node_at_its_index(self) -> None:
        total = 0
        for name, graph, code in self.modules():
            order = backtest_export.node_order(graph)
            current = ""
            for line in code.splitlines():
                m = re.match(r"\s+# node \w+: (\S+)$", line)
                if m:
                    current = m.group(1)
                    continue
                m = re.match(r"\s+(o\d+_\w+) = (.*)$", line)
                if m and not m.group(2).startswith("self._f"):  # (not a carried value)
                    total += 1
                    idx = int(wtrace.LOCAL_RE.match(m.group(1)).group(1))  # type: ignore[union-attr]
                    self.assertEqual(order[idx], current, (name, line))
        self.assertGreater(total, 500)

    def test_the_hooked_functions_and_helpers_keep_their_shape(self) -> None:
        seen_methods: set[str] = set()
        for name, _graph, code in self.modules():
            tree = ast.parse(code)
            cls = next(
                n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "GraphStrategy"
            )
            methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
            evaluate = methods.get("_evaluate") or methods["_process"]
            self.assertEqual([a.arg for a in evaluate.args.args], ["self", "bar", "trade"], name)
            for method, wanted in self.SIGNATURES.items():
                if method in methods:
                    seen_methods.add(method)
                    got = [a.arg for a in methods[method].args.args][: len(wanted)]
                    self.assertEqual(got, wanted, (name, method))
            for attr in ("_entry_ts", "_last_ts", "_exit_reason", "_cooldown_left"):
                self.assertIn(f"self.{attr} =", code, (name, attr))
            if "def _level_sync" in code:
                self.assertIn("self._lv", code, name)
        self.assertEqual(seen_methods, set(self.SIGNATURES))

    def test_the_recorder_and_the_tests_use_the_same_names(self) -> None:
        self.assertEqual(set(wtrace._ACTION_METHODS), set(self.SIGNATURES) - {"_skip"})
        self.assertEqual(wtrace.LOCAL_RE.match("o12_out").groups(), ("12", "out"))  # type: ignore[union-attr]
        self.assertTrue(wtrace.TF_METHOD_RE.match("_process_tf2"))


class TestSubmission(Base):
    def test_default_trace_option_and_node_order_are_in_the_job(self) -> None:
        job = self.submit()
        payload = json.loads((self.env.config.jobs_dir / "inbox" / f"{job['id']}.json").read_text())
        trace = payload["trace"]
        self.assertEqual(
            {k: trace[k] for k in ("snapshot_bars", "full", "cap_rows")},
            {"snapshot_bars": 5, "full": False, "cap_rows": 200000},
        )
        # the nodes that feed an action, in the order the generated code numbers them
        self.assertEqual(
            {n for n in trace["node_order"] if n in ("px", "fast", "slow", "up", "dn")},
            {"px", "fast", "slow", "up", "dn"},
        )
        self.assertEqual(payload["compiler_version"], codegen.COMPILER_VERSION)
        self.assertEqual(len(payload["graph_sha256"]), 64)
        self.assertEqual(job["params"]["trace"], trace)  # shown with the run

    def test_the_option_is_validated_and_passed_on(self) -> None:
        job = self.submit(trace={"snapshot_bars": 12, "full": True})
        payload = json.loads((self.env.config.jobs_dir / "inbox" / f"{job['id']}.json").read_text())
        self.assertEqual((payload["trace"]["snapshot_bars"], payload["trace"]["full"]), (12, True))
        for bad in ({"snapshot_bars": 51}, {"snapshot_bars": -1}, {"full": "maybe"}, {"x": 1}):
            r = self.c.post(
                "/api/backtests",
                json={
                    "source": "strategy",
                    "strategy_id": self.sid,
                    "start": "2025-10-01T00:00:00Z",
                    "end": "2025-12-01T00:00:00Z",
                    "trace": bad,
                },
                headers=self.env.mh,
            )
            self.assertEqual(r.status_code, 422, bad)

    def test_node_order_matches_the_numbering_of_the_generated_code(self) -> None:
        # independent of backtest_export: read the node of every `o<i>_<port>` straight out of the
        # generated module (each node's statements follow its `# node <type>: <id>` comment)
        code = compile_graph(self.graph).code or ""
        owner: dict[str, str] = {}
        current = ""
        for line in code.splitlines():
            m = re.match(r"\s+# node \w+: (\S+)$", line)
            if m:
                current = m.group(1)
                continue
            m = re.match(r"\s+(o\d+_\w+)\s*=", line)
            if m and current:
                owner.setdefault(m.group(1), current)
        job_id = self.finish()
        order = self.c.get(f"/api/backtests/{job_id}").json()["params"]["trace"]["node_order"]
        columns = self.trace_doc["columns"]
        self.assertEqual(len(columns), 5)
        for column in columns:
            index = int(column[1:].split("_")[0])
            self.assertEqual(order[index], owner[column], column)
        mapped = backtest_export.column_index(self.graph, order, columns)
        self.assertEqual(
            sorted((c["node_id"], c["type"]) for c in mapped),
            [
                ("dn", "crosses_below"),
                ("fast", "ema"),
                ("px", "price"),
                ("slow", "ema"),
                ("up", "crosses_above"),
            ],
        )

    def test_the_normal_result_is_unchanged_and_has_no_trace(self) -> None:
        job_id = self.finish()
        body = self.c.get(f"/api/backtests/{job_id}/result").json()
        self.assertNotIn("trace", body)
        self.assertNotIn("_trace", body)


class TestStoredTrace(Base):
    def test_the_trace_is_copied_to_the_data_dir_and_survives_the_jobs_volume(self) -> None:
        job_id = self.finish()
        self.assertEqual(self.export(job_id).status_code, 200)  # refresh copies the files
        store = self.env.config.data_dir / "backtests"
        self.assertTrue((store / f"{job_id}.trace.json").exists())
        for f in (self.env.config.jobs_dir / "results").glob(f"{job_id}*"):
            f.unlink()  # the worker's retention window passed
        r = self.export(job_id)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["trace"]["available"])

    def test_deleting_the_run_deletes_the_trace(self) -> None:
        job_id = self.finish()
        self.export(job_id)
        store = self.env.config.data_dir / "backtests"
        self.assertEqual(
            self.c.delete(f"/api/backtests/{job_id}", headers=self.env.mh).status_code, 204
        )
        self.assertFalse((store / f"{job_id}.trace.json").exists())
        self.assertFalse((store / f"{job_id}.json").exists())

    def test_a_malformed_trace_file_is_ignored(self) -> None:
        job_id = self.finish(publish_trace=False)
        (self.env.config.jobs_dir / "results" / f"{job_id}.trace.json").write_text(
            json.dumps({"version": 1, "columns": [1], "snapshots": []})
        )
        r = self.export(job_id)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["trace"]["available"])

    def test_valid_trace_shape(self) -> None:
        good = {"version": 1, "columns": ["o1_value"], "snapshots": [{}], "links": []}
        self.assertTrue(valid_trace(good))
        for bad in (
            None,
            [],
            {**good, "version": 2},
            {**good, "columns": "x"},
            {**good, "snapshots": [1]},
        ):
            self.assertFalse(valid_trace(bad))


class TestStoringOnAFullDisk(Base):
    """
    The API keeps each result and trace a second time: that copy must not take the last free space.
    """

    PAD = "x" * (6 * 1024 * 1024)

    def big_run(self) -> str:
        job_id = self.finish()
        results = self.env.config.jobs_dir / "results"
        for name in (f"{job_id}.json", f"{job_id}.trace.json"):
            doc = json.loads((results / name).read_text())
            (results / name).write_text(json.dumps({**doc, "pad": self.PAD}))
        return job_id

    def look(self, job_id: str) -> list[str]:
        r = self.c.get(f"/api/backtests/{job_id}", headers=self.env.mh)
        self.assertEqual((r.status_code, r.json()["state"]), (200, "completed"), r.text)
        store = self.env.config.data_dir / "backtests"
        return sorted(p.name for p in store.iterdir()) if store.exists() else []

    def test_nothing_is_copied_when_too_little_is_free(self) -> None:
        job_id = self.big_run()
        usage = namedtuple("Usage", "total used free")(10**12, 0, 55 * 1024**2)
        with mock.patch.object(shutil, "disk_usage", return_value=usage):
            self.assertEqual(self.look(job_id), [])

    def test_a_copy_that_fails_half_way_leaves_no_file(self) -> None:
        job_id = self.big_run()
        real = Path.write_text

        def write_text(path: Path, text: str, *args: Any, **kw: Any) -> int:
            if path.name.endswith(".tmp") and len(text) > len(self.PAD):
                real(path, text[: len(text) // 2])
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(path, text, *args, **kw)

        with mock.patch.object(Path, "write_text", write_text):
            self.assertEqual(self.look(job_id), [])


class TestExportRoute(Base):
    def test_shape_and_download_headers(self) -> None:
        job_id = self.finish()
        r = self.export(job_id)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.headers["content-type"], "application/json")
        self.assertEqual(
            r.headers["content-disposition"],
            f'attachment; filename="EMA-cross-{job_id}.backtest.json"',
        )
        doc = r.json()
        self.assertEqual(doc["format"], "zevs-backtest-export")
        self.assertEqual(
            list(doc),
            [
                "format",
                "format_version",
                "exported_at",
                "backtest",
                "graph",
                "summary",
                "by_side",
                "equity",
                "engine_stats",
                "margin",
                "skipped_entries",
                "warnings",
                "chart",
                "trades",
                "orders",
                "trade_snapshots",
                "trace",
            ],
        )
        meta = doc["backtest"]
        self.assertEqual(meta["id"], job_id)
        self.assertEqual(meta["strategy"], {"id": self.sid, "name": "EMA cross", "version": 1})
        self.assertEqual(meta["compiler_version"], codegen.COMPILER_VERSION)
        self.assertEqual(meta["instrument_id"], "BTCUSDT-LINEAR.BYBIT")
        self.assertTrue(meta["bar_type"].endswith("-1-MINUTE-LAST-EXTERNAL"))
        self.assertEqual(meta["starting_balance"], 10000.0)
        self.assertEqual(meta["fees"], {"maker": 0.0002, "taker": 0.00055})
        self.assertEqual(
            meta["trace_options"], {"snapshot_bars": 5, "full": False, "cap_rows": 200000}
        )
        self.assertEqual(meta["period"]["bars"], BARS)
        graph_hash = graphlib.graph_hash(graphlib.analyze(self.graph))
        self.assertEqual(meta["graph_sha256"], graph_hash)
        self.assertEqual(doc["graph"], self.graph)

    def test_not_cached_and_strict_json_and_snapshot_wording(self) -> None:
        job_id = self.finish()
        r = self.export(job_id)
        self.assertEqual(r.headers["cache-control"], "no-store")
        how = r.json()["trace"]["how_to_read"]
        self.assertIn("BEFORE the fill", how)
        self.assertIn("fill_bar_in_rows", how)
        self.assertIn("OPEN time", how)
        # a NaN in a stored result must not make the file invalid JSON
        bad = copy.deepcopy(self.result)
        bad["summary"]["sharpe"] = float("nan")
        bad["equity"][0]["v"] = float("inf")
        jobs = self.env.config.jobs_dir / "results"
        (jobs / f"{job_id}.json").write_text(json.dumps(bad))
        (self.env.config.data_dir / "backtests" / f"{job_id}.json").write_text(json.dumps(bad))
        r = self.export(job_id)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("NaN", r.text)
        self.assertNotIn("Infinity", r.text)
        self.assertIsNone(r.json()["summary"]["sharpe"])
        self.assertEqual(backtest_export.clean({"a": [float("nan"), 1.0, {"b": float("-inf")}]}),
                         {"a": [None, 1.0, {"b": None}]})  # fmt: skip

    def test_metrics_series_and_tables_are_what_the_result_holds(self) -> None:
        job_id = self.finish()
        doc = self.export(job_id).json()
        self.assertEqual(doc["summary"], self.result["summary"])
        self.assertEqual(doc["engine_stats"], self.result["nautilus"])
        self.assertEqual(doc["by_side"], self.result["by_side"])
        self.assertEqual(doc["orders"], self.result["orders"])
        self.assertEqual(doc["equity"]["points"], self.result["equity"])
        dd = doc["equity"]["drawdown"]
        self.assertEqual(len(dd), len(self.result["equity"]))
        self.assertTrue(all(p["dd"] <= 0 and p["dd_pct"] <= 0 for p in dd))
        peak = 0.0
        for point, d in zip(self.result["equity"], dd, strict=True):
            peak = max(peak, point["v"])
            self.assertAlmostEqual(d["dd"], point["v"] - peak, places=6)
        self.assertEqual(len(doc["trades"]), self.result["summary"]["trades"])
        self.assertEqual(
            [
                {k: v for k, v in t.items() if k not in ("entry_snapshot", "exit_snapshot")}
                for t in doc["trades"]
            ],
            self.result["trades"],
        )
        self.assertEqual(doc["chart"]["markers"], self.result["markers"])

    def test_every_trade_is_tied_to_the_snapshots_of_its_entry_and_exit_orders(self) -> None:
        job_id = self.finish()
        doc = self.export(job_id).json()
        snaps = doc["trace"]["snapshots"]
        self.assertGreater(len(doc["trades"]), 5)
        for t in doc["trades"]:
            entry, exit_ = snaps[t["entry_snapshot"]], snaps[t["exit_snapshot"]]
            self.assertEqual(entry["side"], "BUY" if t["side"] == "LONG" else "SELL")
            self.assertAlmostEqual(entry["px"], t["entry_price"], places=6)
            self.assertEqual(entry["rows"][-1][0], entry["ts"])
            self.assertLessEqual(entry["ts"], exit_["ts"])
        self.assertEqual(len(doc["trade_snapshots"]), len(doc["trades"]))

    def test_the_column_index_names_the_blocks_and_the_actions_name_their_triggers(self) -> None:
        job_id = self.finish()
        trace = self.export(job_id).json()["trace"]
        self.assertTrue(trace["available"])
        self.assertEqual(
            [(c["column"], c["node_id"]) for c in trace["column_index"]][1:3],
            [(trace["columns"][1], "fast"), (trace["columns"][2], "slow")],
        )
        actions = {a["node_id"]: a for a in trace["actions"]}
        up_column = next(c["column"] for c in trace["column_index"] if c["node_id"] == "up")
        self.assertEqual(actions["buy"]["type"], "market_buy")
        self.assertEqual(actions["buy"]["inputs"]["when"]["column"], up_column)
        self.assertEqual(actions["buy"]["inputs"]["when"]["node_id"], "up")
        self.assertIn("how_to_read", trace)
        self.assertIsNone(trace["full"])

    def test_full_trace_is_exported_when_it_was_recorded(self) -> None:
        job_id = self.finish(trace={"snapshot_bars": 3, "full": True})
        trace = self.export(job_id).json()["trace"]
        self.assertEqual(trace["snapshot_bars"], 5)  # what the fixture run recorded
        self.assertEqual(len(trace["full"]["rows"]), BARS)
        self.assertFalse(trace["full"]["truncated"])

    def test_sizes(self) -> None:
        job_id = self.finish()
        size = len(self.export(job_id).content)
        full_id = self.finish(trace={"snapshot_bars": 5, "full": True})
        full_size = len(self.export(full_id).content)
        plain_size = len(self.c.get(f"/api/backtests/{job_id}/result").content)
        print(
            f"\n[sizes] {BARS} bars: result {plain_size} B, export {size} B, "
            f"export with full trace {full_size} B"
        )
        self.assertLess(size, 600_000)
        self.assertLess(full_size, 1_500_000)
        self.assertLess(size, plain_size * 4)

    def test_a_run_without_a_trace_still_exports_everything_else(self) -> None:
        job_id = self.finish(publish_trace=False)
        doc = self.export(job_id).json()
        self.assertEqual(doc["trace"]["available"], False)
        self.assertIn("no trace", doc["trace"]["reason"])
        self.assertTrue(
            all(t["entry_snapshot"] is None for t in doc["trades"]) or doc["trades"] == []
        )
        self.assertEqual(doc["summary"], self.result["summary"])

    def test_a_run_from_before_the_trace_existed(self) -> None:
        job_id = self.submit()["id"]
        jobs = self.env.config.jobs_dir
        (jobs / "inbox" / f"{job_id}.json").unlink()
        old = {
            "status": "completed",
            "summary": {"net_pnl": 1.0, "trades": 1},
            "equity": [{"t": 1, "v": 10.0}, {"t": 2, "v": 9.0}],
            "bars": [],
            "markers": [],
            "trades": [{"id": 1, "side": "LONG", "pnl": 1.0}],
            "orders": [],
        }
        (jobs / "results" / f"{job_id}.json").write_text(json.dumps(old))
        # simulate a params record without the trace block
        self.env.app.state.platform.db.execute(
            "UPDATE backtests SET params_json=? WHERE id=?",
            (json.dumps({"instrument_id": "BTCUSDT-LINEAR.BYBIT"}), job_id),
        )
        r = self.export(job_id)
        self.assertEqual(r.status_code, 200)
        doc = r.json()
        self.assertFalse(doc["trace"]["available"])
        self.assertIn("before the block trace existed", doc["trace"]["reason"])
        self.assertEqual(doc["equity"]["drawdown"][1]["dd"], -1.0)
        self.assertIsNone(doc["by_side"])

    def test_errors(self) -> None:
        self.assertEqual(self.c.get("/api/backtests/nope/export").status_code, 404)
        queued = self.submit()["id"]
        r = self.export(queued)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["state"], "queued")  # (the body of the existing not_ready 409)

    def test_login_is_required(self) -> None:
        job_id = self.finish()
        self.c.cookies.clear()
        self.assertEqual(self.export(job_id).status_code, 401)

    def test_filename_helpers(self) -> None:
        self.assertEqual(backtest_export.safe_filename_part("My strat/../v2!"), "My-strat-..-v2")
        self.assertEqual(backtest_export.safe_filename_part("   "), "backtest")
        self.assertEqual(backtest_export.safe_filename_part(None), "backtest")
        self.assertEqual(len(backtest_export.safe_filename_part("x" * 99)), 40)
        self.assertEqual(backtest_export.export_filename("A b", "id-1"), "A-b-id-1.backtest.json")

    def test_drawdown_series(self) -> None:
        eq = [{"t": 1, "v": 100.0}, {"t": 2, "v": 110.0}, {"t": 3, "v": 99.0}, {"t": 4, "v": 120.0}]
        dd = backtest_export.drawdown_series(eq)
        self.assertEqual([p["dd"] for p in dd], [0.0, 0.0, -11.0, 0.0])
        self.assertAlmostEqual(dd[2]["dd_pct"], -10.0, places=6)


if __name__ == "__main__":
    unittest.main()
