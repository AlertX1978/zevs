"""
Patch D17: strategy export / import (`.nsl.json`): document content and headers, safe file name,
import (new strategy, recompiled here, embedded code ignored), round trip, error handling, guards.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import unittest
from pathlib import Path

from platform_api import strategy_io
from platform_api.compiler import compile_graph
from platform_api.compiler.codegen import COMPILER_VERSION

from .helpers import ORIGIN, logged_in_env

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))


def golden_graph(name: str) -> dict:
    return json.loads((GOLDEN / f"{name}.graph.json").read_text())


class TestHelpers(unittest.TestCase):
    def test_safe_filename(self) -> None:
        self.assertEqual(strategy_io.safe_filename("EMA cross", 3), "EMA-cross-v3.zsl.json")
        for nasty in ("../../etc/passwd", 'a\\b:c*?"<>|', "x\r\ny", "   ", "日本語", "é/ü"):
            f = strategy_io.safe_filename(nasty, 2)
            self.assertRegex(f, r"^[A-Za-z0-9-]+-v2\.zsl\.json$", nasty)
        self.assertEqual(strategy_io.safe_filename("日本語", 2), "strategy-v2.zsl.json")
        self.assertEqual(strategy_io.safe_filename("eu é", 1), "eu-e-v1.zsl.json")
        long = strategy_io.safe_filename("a" * 500, 12)
        self.assertLessEqual(len(long), strategy_io.FILENAME_BASE_MAX + len("-v12.zsl.json"))

    def test_unique_name(self) -> None:
        self.assertEqual(strategy_io.unique_name("A", set()), "A")
        self.assertEqual(strategy_io.unique_name("A", {"a"}), "A (imported)")
        self.assertEqual(strategy_io.unique_name("A", {"A", "A (imported)"}), "A (imported 2)")
        long = "x" * 120
        self.assertLessEqual(len(strategy_io.unique_name(long, {long})), 120)


class TestExportImport(unittest.TestCase):
    def setUp(self) -> None:
        self.env = logged_in_env()
        self.addCleanup(self.env.close)
        self.c = self.env.client

    def create(self, graph: dict | None = None, name: str = "EMA cross") -> dict:
        r = self.c.post(
            "/api/strategies",
            json={"name": name, "graph": graph or golden_graph("ema_cross")},
            headers=self.env.mh,
        )
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def export(self, sid: str, version: int = 1):
        return self.c.get(f"/api/strategies/{sid}/versions/{version}/export")

    def do_import(self, doc, **kw):
        body = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
        return self.c.post(
            "/api/strategies/import",
            content=body,
            headers={**self.env.mh, "Content-Type": "application/json"},
            **kw,
        )

    # ------------------------------------------------------------------ export
    def test_export_content_and_headers(self) -> None:
        sid = self.create(name="My: strat/ü")["id"]
        r = self.export(sid)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.headers["content-disposition"], 'attachment; filename="My-strat-u-v1.zsl.json"'
        )
        self.assertTrue(r.headers["content-type"].startswith("application/json"))
        doc = r.json()
        self.assertEqual(doc["format"], "zevs-strategy-lab/strategy")
        self.assertEqual(doc["format_version"], 1)
        self.assertRegex(doc["exported_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(doc["strategy"]["name"], "My: strat/ü")
        stored = self.c.get(f"/api/strategies/{sid}/versions/1").json()
        v = doc["version"]
        self.assertEqual(v["number"], 1)
        self.assertEqual(v["compiler_version"], COMPILER_VERSION)
        self.assertEqual(v["graph_sha256"], stored["graph_sha256"])
        self.assertEqual(v["code_sha256"], stored["code_sha256"])
        self.assertEqual(doc["graph"], stored["graph"])
        self.assertEqual(doc["code"], stored["code"])
        self.assertEqual(doc["info"], stored["info"])
        self.assertEqual(doc["inputs"], stored["info"].get("inputs", []))
        self.assertEqual(
            set(doc),
            {
                "format",
                "format_version",
                "exported_at",
                "strategy",
                "version",
                "graph",
                "inputs",
                "info",
                "code",
            },
        )

    def test_export_has_input_variables_and_no_foreign_data(self) -> None:
        sid = self.create(golden_graph("input_params"), "IN")["id"]
        doc = self.export(sid).json()
        self.assertTrue(doc["inputs"])
        text = json.dumps(doc).lower()
        for needle in ("csrf", "api_key", "api_secret", "password"):
            self.assertNotIn(needle, text, needle)

    def test_export_unknown_ids_and_auth(self) -> None:
        sid = self.create()["id"]
        self.assertEqual(self.export(sid, 9).status_code, 404)
        self.assertEqual(self.export("nope").status_code, 404)
        self.c.cookies.clear()
        self.assertEqual(self.export(sid).status_code, 401)

    def test_export_of_an_invalid_graph_still_works(self) -> None:
        g = golden_graph("ema_cross")
        g["edges"] = []
        sid = self.create(g)["id"]
        doc = self.export(sid).json()
        self.assertFalse(doc["version"]["compile_ok"])
        self.assertEqual(doc["graph"], g)

    # ------------------------------------------------------------------ import
    def test_round_trip_same_hash_and_code(self) -> None:
        for name in ("ema_cross", "input_params"):
            made = self.create(golden_graph(name), name)
            orig = self.c.get(f"/api/strategies/{made['id']}/versions/1").json()
            doc = self.export(made["id"]).json()
            r = self.do_import(doc)
            self.assertEqual(r.status_code, 201, r.text)
            out = r.json()
            self.assertNotEqual(out["id"], made["id"])
            self.assertEqual(out["name"], f"{name} (imported)")  # the original still exists
            self.assertTrue(out["renamed"])
            self.assertTrue(out["compile_ok"])
            self.assertEqual(out["warnings"], [])
            new = self.c.get(f"/api/strategies/{out['id']}/versions/1").json()
            self.assertEqual(new["graph_sha256"], orig["graph_sha256"])
            self.assertEqual(new["code_sha256"], orig["code_sha256"])
            self.assertEqual(new["code"], orig["code"])
            self.assertEqual(out["graph_sha256"], orig["graph_sha256"])
            self.assertEqual(new["compiler_version"], COMPILER_VERSION)
            # the original strategy is untouched
            self.assertEqual(self.c.get(f"/api/strategies/{made['id']}").json()["name"], name)

    def test_import_into_free_name_keeps_it_and_collisions_count_up(self) -> None:
        doc = self.export(self.create(name="Alpha")["id"]).json()
        self.c.delete(
            f"/api/strategies/{self.c.get('/api/strategies').json()['strategies'][0]['id']}",
            headers=self.env.mh,
        )
        first = self.do_import(doc).json()
        self.assertEqual((first["name"], first["renamed"]), ("Alpha", False))
        second = self.do_import(doc).json()
        self.assertEqual(second["name"], "Alpha (imported)")
        third = self.do_import(doc).json()
        self.assertEqual(third["name"], "Alpha (imported 2)")
        got = self.c.get(f"/api/strategies/{third['id']}").json()
        self.assertEqual(got["version"]["graph"]["name"], "Alpha (imported 2)")

    def test_embedded_code_and_hashes_are_ignored(self) -> None:
        made = self.create()
        orig = self.c.get(f"/api/strategies/{made['id']}/versions/1").json()
        doc = self.export(made["id"]).json()
        evil = "import os\nos.system('echo pwned')\n# EVIL_MARKER\n"
        doc["code"] = evil
        doc["version"]["code_sha256"] = "0" * 64
        doc["info"] = {"inputs": [{"name": "evil"}]}
        doc["inputs"] = [{"name": "evil"}]
        r = self.do_import(doc)
        self.assertEqual(r.status_code, 201, r.text)
        new = self.c.get(f"/api/strategies/{r.json()['id']}/versions/1").json()
        self.assertNotIn("EVIL_MARKER", new["code"])
        self.assertNotIn("pwned", new["code"])
        self.assertEqual(new["code"], orig["code"])
        self.assertEqual(new["code_sha256"], orig["code_sha256"])
        self.assertNotIn("evil", json.dumps(new["info"]))
        row = (
            sqlite3.connect(self.env.config.data_dir / "platform.db")
            .execute("SELECT count(*) FROM strategy_versions WHERE code LIKE '%EVIL_MARKER%'")
            .fetchone()
        )
        self.assertEqual(row[0], 0)

    def test_older_compiler_version_warns(self) -> None:
        doc = self.export(self.create()["id"]).json()
        doc["version"]["compiler_version"] = COMPILER_VERSION - 2
        out = self.do_import(doc).json()
        self.assertEqual(len(out["warnings"]), 1)
        self.assertIn(f"compiled with v{COMPILER_VERSION}", out["warnings"][0])
        self.assertIn(f"exported with v{COMPILER_VERSION - 2}", out["warnings"][0])
        self.assertIn("results may differ", out["warnings"][0])

    def test_graph_hash_mismatch_warns(self) -> None:
        doc = self.export(self.create()["id"]).json()
        doc["version"]["graph_sha256"] = "f" * 64
        out = self.do_import(doc).json()
        self.assertTrue(any("graph hash differs" in w for w in out["warnings"]))

    def test_invalid_graph_is_imported_as_a_draft_with_the_errors(self) -> None:
        g = golden_graph("ema_cross")
        g["edges"] = []
        doc = self.export(self.create(g, "Broken")["id"]).json()
        r = self.do_import(doc)
        self.assertEqual(r.status_code, 201, r.text)
        out = r.json()
        self.assertFalse(out["compile_ok"])
        self.assertTrue(out["errors"])
        self.assertTrue(any("error(s)" in w for w in out["warnings"]))
        self.assertIsNone(out["code_sha256"])
        listed = {s["id"]: s for s in self.c.get("/api/strategies").json()["strategies"]}
        self.assertFalse(listed[out["id"]]["compile_ok"])

    def test_garbage_graph_does_not_crash(self) -> None:
        for graph in ({}, {"nodes": "x", "edges": 5}, {"nodes": [1, 2], "edges": [None]}):
            doc = {"format": strategy_io.FORMAT, "format_version": 1, "graph": graph}
            r = self.do_import(doc)
            self.assertEqual(r.status_code, 201, (graph, r.text))
            self.assertFalse(r.json()["compile_ok"])
            self.assertEqual(r.json()["name"].startswith("Imported strategy"), True)

    def test_name_falls_back_to_the_graph_name(self) -> None:
        g = {**golden_graph("ema_cross"), "name": "From graph"}
        doc = {"format": strategy_io.FORMAT, "format_version": 1, "graph": g}
        self.assertEqual(self.do_import(doc).json()["name"], "From graph")

    def test_a_file_exported_before_the_rename_still_imports(self) -> None:
        # D67a: the product was renamed, the file marker was not. The literal below is what every
        # file exported before the rename carries; it must stay accepted (and must stay the marker).
        self.assertEqual(strategy_io.OLD_FORMAT, "nautilus-strategy-lab/strategy")
        self.assertIn("nautilus-strategy-lab/strategy", strategy_io.ACCEPTED_FORMATS)
        old_file = {
            "format": "nautilus-strategy-lab/strategy",
            "format_version": 1,
            "exported_at": "2026-11-05T10:00:00Z",
            "strategy": {"name": "Old export"},
            "graph": golden_graph("ema_cross"),
        }
        r = self.do_import(old_file)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertTrue(r.json()["compile_ok"])
        self.assertEqual(r.json()["name"], "Old export")

    def test_a_file_exported_after_the_rename_imports_and_carries_the_new_marker(self) -> None:
        # D67b: the new marker is what an export writes, and an import accepts it
        self.assertEqual(strategy_io.FORMAT, "zevs-strategy-lab/strategy")
        self.assertEqual(strategy_io.FILE_SUFFIX, ".zsl.json")
        self.assertEqual(strategy_io.OLD_FILE_SUFFIX, ".nsl.json")
        new_file = {
            "format": "zevs-strategy-lab/strategy",
            "format_version": 1,
            "exported_at": "2026-11-23T10:00:00Z",
            "strategy": {"name": "New export"},
            "graph": golden_graph("ema_cross"),
        }
        r = self.do_import(new_file)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["name"], "New export")

    def test_an_exported_file_imports_back_and_other_markers_are_refused(self) -> None:
        sid = self.create(name="Round trip")["id"]
        doc = self.export(sid).json()
        self.assertEqual(self.do_import(doc).status_code, 201)
        for marker in (
            "nautilus-backtest-export",
            "zevs-backtest-export",
            "nautilus",
            "",
            None,
            5,
            ["zevs-strategy-lab/strategy"],
        ):
            r = self.do_import({**doc, "format": marker})
            self.assertEqual((r.status_code, r.json()["error"]), (422, "bad_format"), marker)

    # ------------------------------------------------------------------ rejects
    def test_rejects_bad_files_cleanly(self) -> None:
        good = self.export(self.create()["id"]).json()
        cases = [
            (b"not json at all", 400, "not_json"),
            (b"\xff\xfe\x00", 400, "not_json"),
            (b"", 400, "not_json"),
            (b"[" * 200000, 400, "not_json"),
            (b"[1,2]", 422, "bad_format"),
            (b'"x"', 422, "bad_format"),
            (json.dumps({**good, "format": "other/thing"}).encode(), 422, "bad_format"),
            (json.dumps({**good, "format_version": 2}).encode(), 422, "unsupported_format_version"),
            (
                json.dumps({**good, "format_version": True}).encode(),
                422,
                "unsupported_format_version",
            ),
            (
                json.dumps({**good, "format_version": "1"}).encode(),
                422,
                "unsupported_format_version",
            ),
            (json.dumps({**good, "graph": [1]}).encode(), 422, "bad_graph"),
        ]
        before = len(self.c.get("/api/strategies").json()["strategies"])
        for body, status, code in cases:
            r = self.do_import(body)
            self.assertEqual((r.status_code, r.json()["error"]), (status, code), body[:40])
            self.assertTrue(r.json()["message"])
        no_graph = {k: v for k, v in good.items() if k != "graph"}
        self.assertEqual(self.do_import(no_graph).json()["error"], "bad_graph")
        self.assertEqual(len(self.c.get("/api/strategies").json()["strategies"]), before)

    def test_oversized_body_is_rejected(self) -> None:
        pad = "x" * (strategy_io.IMPORT_MAX_BYTES + 10)
        r = self.do_import(
            {"format": strategy_io.FORMAT, "format_version": 1, "graph": {}, "p": pad}
        )
        self.assertEqual((r.status_code, r.json()["error"]), (413, "body_too_large"))
        huge = "x" * (self.env.config.max_body_bytes + 10)  # the global body cap answers first
        r = self.do_import({"p": huge})
        self.assertEqual((r.status_code, r.json()["error"]), (413, "body_too_large"))

    def test_import_requires_session_csrf_and_origin(self) -> None:
        doc = json.dumps(self.export(self.create()["id"]).json()).encode()
        hdr = {"Content-Type": "application/json"}
        n = len(self.c.get("/api/strategies").json()["strategies"])
        r = self.c.post("/api/strategies/import", content=doc, headers={**ORIGIN, **hdr})
        self.assertEqual(r.status_code, 403)  # no CSRF token
        r = self.c.post(
            "/api/strategies/import",
            content=doc,
            headers={"Origin": "http://evil.example", "X-CSRF-Token": self.env.csrf, **hdr},
        )
        self.assertEqual(r.status_code, 403)
        self.c.cookies.clear()
        r = self.c.post("/api/strategies/import", content=doc, headers={**self.env.mh, **hdr})
        self.assertIn(r.status_code, (401, 403))
        self.env.login()
        self.assertEqual(len(self.c.get("/api/strategies").json()["strategies"]), n)

    def test_import_is_audited(self) -> None:
        doc = self.export(self.create()["id"]).json()
        out = self.do_import(doc).json()
        audit = self.c.get("/api/audit").json()
        text = json.dumps(audit)
        self.assertIn("strategy_import", text)
        self.assertIn(out["id"], text)
        self.assertNotIn("EVIL", text)

    def test_current_compile_matches_direct_compiler(self) -> None:
        doc = self.export(self.create()["id"]).json()
        out = self.do_import(doc).json()
        direct = compile_graph({**doc["graph"], "name": out["name"]})
        self.assertEqual(out["code_sha256"], direct.code_sha256)
        self.assertRegex(out["id"], re.compile(r"^[0-9a-f-]{36}$"))


if __name__ == "__main__":
    unittest.main()
