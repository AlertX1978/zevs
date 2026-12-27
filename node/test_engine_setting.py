"""
Patch D25 - the deployment engine (single / multi) is a platform setting.

Host-side tests (no Nautilus needed): the `deployment_engine` key of the runtime settings document and
its precedence over `DEPLOYMENT_ENGINE` (the environment is only the default; `DEPLOYMENT_ENGINE_FROM_ENV`
locks it), the fingerprint that restarts the node when the engine changes, the supervisor handing the
resolved engine to the child at every start, the account report's order count, and the manifest helpers
that move a deployment between `active.json` and `active/<id>.json`.

Run from the `node/` directory with `python -m unittest -v test_engine_setting`.

"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from test_platform import make_manifest

import manifest
import node_status
import paper_state
import runtime_settings as rs
import supervisor

POSIX = os.name == "posix"

# records the engine the supervisor handed to each child start
ENGINE_CHILD = textwrap.dedent(
    """
    import signal, sys, time, os
    marker = sys.argv[1]
    open(marker, "a").write("start engine=" + os.environ.get("DEPLOYMENT_ENGINE", "?") + "\\n")
    open(marker, "a").write("armed=" + os.environ.get("PLATFORM_ARMED_MANIFEST_SHA256", "?") + " manifests=" + os.environ.get("PLATFORM_ARMED_MANIFESTS", "?") + "\\n")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    while True:
        time.sleep(0.05)
    """
)


def doc(mode: str = "demo", **extra: Any) -> dict[str, Any]:
    base = rs.default_settings("e" * 12, "2026-11-07T00:00:00Z")
    base["mode"] = mode
    return rs.validate_settings({**base, **extra})


class TestSettingsDocument(unittest.TestCase):
    def test_the_engine_is_optional_and_validated(self) -> None:
        self.assertNotIn("deployment_engine", doc())
        self.assertIsNone(rs.engine_for(doc()))
        self.assertEqual(doc(deployment_engine="multi")["deployment_engine"], "multi")
        self.assertEqual(rs.engine_for(doc(deployment_engine="single")), "single")
        for bad in ("both", "", "MULTI", 1, True, ["multi"]):
            with self.assertRaises(rs.SettingsFileError, msg=repr(bad)):
                doc(deployment_engine=bad)

    def test_it_survives_a_write_and_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rs.write_settings(tmp, doc(deployment_engine="multi"))
            loaded = rs.read_settings(tmp)
            assert loaded is not None
            self.assertEqual(loaded[0]["deployment_engine"], "multi")

    def test_a_document_written_before_the_key_existed_is_unchanged(self) -> None:
        self.assertEqual(
            set(doc()), {"version", "mode", "paper", "key_revisions", "updated_at", "updated_by"}
        )


class TestPrecedence(unittest.TestCase):
    def test_the_settings_value_wins_over_the_environment(self) -> None:
        self.assertEqual(
            rs.resolve_engine(doc(deployment_engine="multi"), "single"), ("multi", "settings")
        )
        self.assertEqual(
            rs.resolve_engine(doc(deployment_engine="single"), "multi"), ("single", "settings")
        )

    def test_without_a_settings_value_the_environment_is_the_default(self) -> None:
        self.assertEqual(rs.resolve_engine(doc(), "multi"), ("multi", "env"))
        self.assertEqual(rs.resolve_engine(None, "single"), ("single", "env"))  # no settings at all

    def test_the_env_lock_makes_the_environment_win(self) -> None:
        self.assertEqual(
            rs.resolve_engine(doc(deployment_engine="multi"), "single", locked=True),
            ("single", "env_locked"),
        )

    def test_an_invalid_environment_value_only_matters_without_a_settings_value(self) -> None:
        self.assertEqual(
            rs.resolve_engine(doc(deployment_engine="multi"), None), ("multi", "settings")
        )
        self.assertEqual(rs.resolve_engine(doc(), None), (None, "env"))

    def test_env_flag(self) -> None:
        for on in ("true", "TRUE", "1", "yes", " on "):
            self.assertTrue(rs.env_flag({"X": on}, "X"), on)
        for off in ("", "false", "0", "no", "banana"):
            self.assertFalse(rs.env_flag({"X": off}, "X"), off)
        self.assertFalse(rs.env_flag({}, "X"))


class TestFingerprint(unittest.TestCase):
    def test_a_document_without_the_engine_keeps_the_fingerprint_it_always_had(self) -> None:
        plain = doc()
        # the fingerprint of a pre-D25 document is the hash of {"mode", "epoch"} only
        import hashlib

        legacy = hashlib.sha256(
            json.dumps({"mode": "demo", "epoch": "e" * 12}, sort_keys=True).encode()
        ).hexdigest()
        self.assertEqual(rs.effective_fingerprint(plain), legacy)

    def test_an_engine_change_changes_it_and_an_unchanged_engine_does_not(self) -> None:
        single = rs.effective_fingerprint(doc(deployment_engine="single"))
        multi = rs.effective_fingerprint(doc(deployment_engine="multi"))
        self.assertNotEqual(single, multi)
        self.assertNotEqual(single, rs.effective_fingerprint(doc()))
        again = doc(deployment_engine="multi")
        again["paper"]["leverage"] = 5  # a leverage edit still never restarts
        self.assertEqual(rs.effective_fingerprint(again), multi)

    def test_when_locked_the_settings_value_is_ignored(self) -> None:
        plain = rs.effective_fingerprint(doc(), engine_locked=True)
        self.assertEqual(
            rs.effective_fingerprint(doc(deployment_engine="multi"), engine_locked=True), plain
        )
        self.assertEqual(
            rs.effective_fingerprint(doc(deployment_engine="single"), engine_locked=True), plain
        )

    def test_read_fingerprint_follows_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rs.write_settings(tmp, doc())
            before = rs.read_fingerprint(tmp)
            rs.write_settings(tmp, doc(deployment_engine="multi"))
            self.assertNotEqual(rs.read_fingerprint(tmp), before)
            self.assertEqual(rs.read_fingerprint(tmp, engine_locked=True), before)


@unittest.skipUnless(POSIX, "signal semantics: run in the Linux container")
class TestSupervisorEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name, "deploy")
        self.dir.mkdir()
        self.marker = Path(self.tmp.name, "marker")
        self.script = Path(self.tmp.name, "child.py")
        self.script.write_text(ENGINE_CHILD)
        old = supervisor.POLL_SECS
        supervisor.POLL_SECS = 0.05
        self.addCleanup(setattr, supervisor, "POLL_SECS", old)

    def make(self, **env: str) -> supervisor.Supervisor:
        return supervisor.Supervisor(
            [sys.executable, str(self.script), str(self.marker)],
            str(self.dir),
            env={
                "PATH": os.environ.get("PATH", ""),
                "NODE_CHILD_STATUS_FILE": str(Path(self.tmp.name, "child.json")),
                "NODE_ACCOUNT_STATUS_FILE": str(Path(self.tmp.name, "account.json")),
                **env,
            },
            publish=False,
        )

    def engines(self) -> list[str]:
        try:
            lines = self.marker.read_text().splitlines()
        except OSError:
            return []
        return [x.removeprefix("start engine=") for x in lines if x.startswith("start engine=")]

    def write(self, **extra: Any) -> None:
        rs.write_settings(self.dir, doc(**extra))

    def run_in_thread(self, sup: supervisor.Supervisor) -> threading.Thread:
        def target() -> None:
            sup.start_child()
            while sup.tick() is None:
                time.sleep(0.05)

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread

    def wait_for(self, predicate: Any, timeout: float = 10.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail("timed out")

    def stop(self, sup: supervisor.Supervisor, thread: threading.Thread) -> None:
        sup.terminating = True
        thread.join(10)

    def test_the_child_gets_the_engine_from_the_settings_over_the_environment(self) -> None:
        self.write(deployment_engine="multi")
        sup = self.make(DEPLOYMENT_ENGINE="single")
        sup.start_child()
        assert sup.child is not None
        self.wait_for(lambda: self.engines() == ["multi"])
        self.assertEqual((sup.engine, sup.engine_source), ("multi", "settings"))
        sup.stop_child()

    def test_without_a_settings_value_the_environment_default_reaches_the_child(self) -> None:
        self.write()
        sup = self.make(DEPLOYMENT_ENGINE="multi")
        sup.start_child()
        self.wait_for(lambda: self.engines() == ["multi"])
        self.assertEqual((sup.engine, sup.engine_source), ("multi", "env"))
        sup.stop_child()

    def test_without_any_settings_file_and_no_environment_value_it_is_single(self) -> None:
        sup = self.make()
        sup.start_child()
        self.wait_for(lambda: self.engines() == ["single"])
        self.assertEqual((sup.engine, sup.engine_source), ("single", "env"))
        sup.stop_child()

    def test_the_env_lock_ignores_the_settings(self) -> None:
        self.write(deployment_engine="multi")
        sup = self.make(DEPLOYMENT_ENGINE="single", DEPLOYMENT_ENGINE_FROM_ENV="true")
        thread = self.run_in_thread(sup)
        self.wait_for(lambda: self.engines() == ["single"])
        self.assertEqual((sup.engine, sup.engine_source), ("single", "env_locked"))
        self.write(deployment_engine="single")  # a settings change of the engine: no restart
        time.sleep(0.5)
        self.assertEqual(self.engines(), ["single"])
        self.stop(sup, thread)

    def test_a_settings_change_of_the_engine_restarts_the_node_into_it(self) -> None:
        self.write()
        sup = self.make(DEPLOYMENT_ENGINE="single")
        thread = self.run_in_thread(sup)
        self.wait_for(lambda: self.engines() == ["single"])
        self.write(deployment_engine="multi")
        self.wait_for(lambda: self.engines() == ["single", "multi"])
        self.assertEqual(sup.last_restart_reason, "platform settings changed")
        self.assertEqual(sup.engine, "multi")
        self.write(deployment_engine="single")  # and back, from the multi watch loop
        self.wait_for(lambda: self.engines() == ["single", "multi", "single"])
        self.assertEqual(sup.engine, "single")
        self.stop(sup, thread)

    def armed(self) -> list[str]:
        """
        `armed=<sha> manifests=<shas>` of every child start, in order.
        """
        try:
            lines = self.marker.read_text().splitlines()
        except OSError:
            return []
        return [x for x in lines if x.startswith("armed=")]

    def child_armed(self, sup: supervisor.Supervisor, *shas: str) -> None:
        node_status.write_child_status(
            {"state": "running", "armed_manifests": list(shas)}, sup.status_file
        )

    def test_a_round_trip_multi_single_multi_never_keeps_a_manifest_armed(self) -> None:
        self.write(deployment_engine="multi")
        sup = self.make()
        thread = self.run_in_thread(sup)
        self.wait_for(lambda: self.engines() == ["multi"])
        self.child_armed(
            sup, "ccc"
        )  # the multi node armed a mainnet manifest published while it ran
        self.write(deployment_engine="single")
        self.wait_for(lambda: self.engines() == ["multi", "single"])
        self.write(deployment_engine="multi")
        self.wait_for(lambda: self.engines() == ["multi", "single", "multi"])
        self.assertEqual(self.armed()[1:], ["armed= manifests=", "armed= manifests="])
        self.stop(sup, thread)

    def test_a_round_trip_single_multi_single_never_keeps_a_manifest_armed(self) -> None:
        self.write(deployment_engine="single")
        sup = self.make()
        thread = self.run_in_thread(sup)
        self.wait_for(lambda: self.engines() == ["single"])
        manifest.write_manifest(self.dir, make_manifest())  # published while the single node runs
        self.wait_for(lambda: len(self.engines()) == 2)
        self.assertNotEqual(self.armed()[1], "armed= manifests=")  # armed within the same engine
        self.write(deployment_engine="multi")
        self.wait_for(lambda: self.engines() == ["single", "single", "multi"])
        self.write(deployment_engine="single")
        self.wait_for(lambda: len(self.engines()) == 4)
        self.assertEqual(self.armed()[2:], ["armed= manifests=", "armed= manifests="])
        self.stop(sup, thread)

    def test_a_settings_restart_without_an_engine_change_keeps_what_is_armed(self) -> None:
        self.write(deployment_engine="multi")
        sup = self.make()
        thread = self.run_in_thread(sup)
        self.wait_for(lambda: self.engines() == ["multi"])
        self.child_armed(sup, "ccc")
        self.write(mode="testnet", deployment_engine="multi")
        self.wait_for(lambda: self.engines() == ["multi", "multi"])
        self.assertEqual(self.armed()[1], "armed= manifests=ccc")
        self.stop(sup, thread)

    def test_an_unchanged_engine_does_not_restart_the_node(self) -> None:
        self.write(deployment_engine="multi")
        sup = self.make()
        thread = self.run_in_thread(sup)
        self.wait_for(lambda: self.engines() == ["multi"])
        self.write(deployment_engine="multi", paper={**doc()["paper"], "leverage": 9})
        time.sleep(0.5)
        self.assertEqual(self.engines(), ["multi"])
        self.stop(sup, thread)

    def test_an_unreadable_settings_file_falls_back_to_the_environment(self) -> None:
        (self.dir / "settings.json").write_text("{not json")
        sup = self.make(DEPLOYMENT_ENGINE="multi")
        sup.start_child()
        self.wait_for(lambda: self.engines() == ["multi"])
        self.assertEqual(sup.engine_source, "env")
        sup.stop_child()

    def test_the_published_status_names_the_engine_and_where_it_comes_from(self) -> None:
        self.write(deployment_engine="multi")
        sup = self.make(DEPLOYMENT_ENGINE="single")
        sup.start_child()
        status = sup.status_document()
        self.assertEqual((status["engine"], status["engine_source"]), ("multi", "settings"))
        sup.stop_child()


class TestAccountReport(unittest.TestCase):
    def report(self, **kw: Any) -> dict[str, Any]:
        return paper_state.build_account_report(
            account_id="BYBIT-PAPER-001",
            balances=[],
            positions=[],
            paper=True,
            epoch="e" * 12,
            currency="USDT",
            **kw,
        )

    def test_the_order_count_is_reported_when_known(self) -> None:
        r = self.report(orders_open=3)
        self.assertEqual((r["orders_known"], r["orders_open"]), (True, 3))
        self.assertEqual(self.report(orders_open=0)["orders_open"], 0)

    def test_an_uncountable_order_book_is_not_reported_as_zero(self) -> None:
        r = self.report()
        self.assertNotIn("orders_known", r)
        self.assertNotIn("orders_open", r)
        self.assertTrue(r["positions_known"])

    def test_the_report_passes_through_the_published_status(self) -> None:
        status = node_status.build_status(
            {}, {}, {"engine_source": "settings"}, account=self.report(orders_open=1)
        )
        self.assertEqual(status["account"]["orders_open"], 1)
        self.assertEqual(status["engine_source"], "settings")


class TestManifestMoves(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def deploy(self) -> tuple[str, str]:
        m = make_manifest()
        manifest.write_manifest(self.dir, m)
        return m["deployment_id"], (self.dir / "active.json").read_text()

    def test_single_to_multi_and_back_is_byte_identical(self) -> None:
        dep_id, text = self.deploy()
        self.assertIn("migrated", manifest.migrate_legacy(self.dir) or "")
        moved = manifest.deployment_path(self.dir, dep_id)
        self.assertEqual(moved.read_text(), text)
        self.assertFalse((self.dir / "active.json").exists())
        sha = manifest.publish_legacy(self.dir, dep_id)
        self.assertEqual((self.dir / "active.json").read_text(), text)
        self.assertEqual(sha, manifest.sha256_text(text))
        self.assertEqual(manifest.retire_deployment_files(self.dir), [moved.name])
        self.assertEqual(manifest.list_deployment_files(self.dir), [])
        self.assertTrue(moved.with_name(moved.name + ".switched").exists())  # kept, not deleted
        # the single engine reads exactly the deployment it had
        loaded = manifest.read_manifest(self.dir)
        assert loaded is not None
        self.assertEqual(loaded[0]["deployment_id"], dep_id)

    def test_publish_legacy_never_overwrites_an_existing_active_json(self) -> None:
        dep_id, _ = self.deploy()
        manifest.migrate_legacy(self.dir)
        (self.dir / "active.json").write_text("{}")
        with self.assertRaises(manifest.ManifestError):
            manifest.publish_legacy(self.dir, dep_id)
        self.assertEqual((self.dir / "active.json").read_text(), "{}")

    def test_publish_legacy_refuses_a_missing_or_broken_file(self) -> None:
        with self.assertRaises(manifest.ManifestError):
            manifest.publish_legacy(self.dir, "cccccccc-cccc-4ccc-8ccc-cccccccccccc")
        broken = manifest.deployment_path(self.dir, "cccccccc-cccc-4ccc-8ccc-cccccccccccc")
        broken.parent.mkdir(parents=True)
        broken.write_text("{broken")
        with self.assertRaises(manifest.ManifestError):
            manifest.publish_legacy(self.dir, "cccccccc-cccc-4ccc-8ccc-cccccccccccc")
        self.assertFalse((self.dir / "active.json").exists())

    def test_retiring_with_nothing_there_is_a_no_op(self) -> None:
        self.assertEqual(manifest.retire_deployment_files(self.dir), [])


if __name__ == "__main__":
    unittest.main()
