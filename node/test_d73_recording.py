"""
Patch D73: live candle recording is set on the Settings screen (`recording` of the node's settings document).

One function decides (`runtime_settings.recording_effective`): a value stored on the Settings screen wins, else the
`.env` value (`RECORD_BARS`, `RECORD_BAR_SPEC`, `RECORD_SECOND_BARS`). The node reads it when it starts; a change of
it never restarts the node (it is not part of the supervisor's fingerprint). Offline: no exchange, no Redis.

Run in the node image: `python -m unittest test_d73_recording`.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from test_runtime import runtime_doc
from test_two_nodes import HAVE_NAUTILUS, MASTER, pin

import runtime_settings as rs
import settings
import supervisor

if HAVE_NAUTILUS:
    import run_node

ENV_ON = {"RECORD_BARS": "true", "RECORD_BAR_SPEC": "5-MINUTE-LAST", "RECORD_SECOND_BARS": "true"}
BTC = "BTCUSDT-LINEAR.BYBIT"


def with_recording(mode: str = "demo", **section: Any) -> dict[str, Any]:
    doc = dict(runtime_doc(mode))
    doc["recording"] = section
    return rs.validate_settings(doc)


class TestTheOneFunction(unittest.TestCase):
    ENV = {"enabled": True, "bar_spec": "1-MINUTE-LAST", "second_bars": True}

    def test_nothing_stored_is_the_env_value_for_every_key(self) -> None:
        for doc in (None, {}, runtime_doc("demo"), {"recording": None}):
            out = rs.recording_effective(self.ENV, doc)
            self.assertEqual(
                (out["enabled"], out["bar_spec"], out["second_bars"]), (True, "1-MINUTE-LAST", True)
            )
            self.assertEqual(set(out["sources"].values()), {"env"})
            self.assertEqual(out["problems"], [])

    def test_a_stored_key_wins_and_the_others_keep_the_env_value(self) -> None:
        out = rs.recording_effective(
            self.ENV, with_recording(enabled=False, bar_spec="15-MINUTE-LAST")
        )
        self.assertEqual(
            (out["enabled"], out["bar_spec"], out["second_bars"]), (False, "15-MINUTE-LAST", True)
        )
        self.assertEqual(
            out["sources"], {"enabled": "settings", "bar_spec": "settings", "second_bars": "env"}
        )

    def test_a_stored_false_is_a_real_value_not_a_missing_one(self) -> None:
        out = rs.recording_effective(self.ENV, with_recording(enabled=False, second_bars=False))
        self.assertFalse(out["enabled"])
        self.assertFalse(out["second_bars"])

    def test_a_malformed_stored_value_falls_back_to_env_and_says_so(self) -> None:
        # a document handed over by hand, past the validator (the function must never raise)
        for bad in (
            {"enabled": "true"},
            {"enabled": 1},
            {"bar_spec": "2-MINUTE-LAST"},
            {"bar_spec": 5},
            {"bar_spec": ""},
            {"second_bars": None},
            {"colour": "red"},
        ):
            out = rs.recording_effective(self.ENV, {"recording": bad})
            self.assertEqual(
                (out["enabled"], out["bar_spec"], out["second_bars"]),
                (True, "1-MINUTE-LAST", True),
                bad,
            )
            self.assertTrue(out["problems"], bad)
        out = rs.recording_effective(self.ENV, {"recording": "yes"})
        self.assertEqual(out["problems"], ["recording must be an object"])
        # one bad key does not spoil a good one
        out = rs.recording_effective(self.ENV, {"recording": {"enabled": False, "bar_spec": "x"}})
        self.assertFalse(out["enabled"])
        self.assertEqual(out["sources"]["bar_spec"], "env")
        self.assertEqual(len(out["problems"]), 1)

    def test_an_unknown_env_default_leaves_the_unstored_values_open(self) -> None:
        out = rs.recording_effective(None, with_recording(enabled=True))
        self.assertEqual((out["enabled"], out["bar_spec"], out["second_bars"]), (True, None, None))

    def test_strict_validation_rejects_what_the_lenient_reader_drops(self) -> None:
        for bad in ({"enabled": "yes"}, {"bar_spec": "7-MINUTE-LAST"}, {"x": 1}, "on", []):
            with self.assertRaises(rs.SettingsFileError, msg=str(bad)):
                rs.validate_recording(bad, strict=True)
        clean, problems = rs.validate_recording({"bar_spec": " 5-minute-last ", "enabled": True})
        self.assertEqual(clean, {"enabled": True, "bar_spec": "5-MINUTE-LAST"})
        self.assertEqual(problems, [])

    def test_the_candle_size_check_accepts_exactly_what_RECORD_BAR_SPEC_accepts(self) -> None:
        candidates = ["1-MINUTE-LAST", "x", "", "0-MINUTE-LAST", "1-SECOND-LAST", "1-MINUTE-MID"]
        for unit, steps in rs.RECORD_BAR_STEPS.items():
            candidates += [f"{n}-{unit}-LAST" for n in range(0, 40)]
            candidates += [f"{n}-{unit.lower()}-last" for n in steps]
        candidates += ["1-WEEK-LAST", "1-MINUTE", "-MINUTE-LAST", "1--LAST"]
        for text in candidates:
            if not text:
                continue  # empty means "the default" in the environment, an error when stored
            try:
                env_result: str | None = settings.parse_record_bar_spec(text)
            except settings.SettingsError:
                env_result = None
            try:
                stored_result: str | None = rs.normalise_record_bar_spec(text)
            except rs.SettingsFileError:
                stored_result = None
            self.assertEqual(stored_result, env_result, text)
        self.assertIs(settings.RECORD_BAR_STEPS, rs.RECORD_BAR_STEPS)
        self.assertEqual(settings.DEFAULT_RECORD_BAR_SPEC, rs.DEFAULT_RECORD_BAR_SPEC)
        with self.assertRaises(rs.SettingsFileError):
            rs.normalise_record_bar_spec("")


class TestTheDocument(unittest.TestCase):
    def test_a_document_without_the_section_is_unchanged(self) -> None:
        doc = rs.validate_settings(runtime_doc("demo"))
        self.assertNotIn("recording", doc)
        self.assertNotIn("recording_problems", doc)

    def test_the_section_survives_a_write_and_a_read_in_canonical_form(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            rs.write_settings(
                folder,
                {
                    **runtime_doc("demo"),
                    "recording": {"bar_spec": "5-minute-last", "enabled": False},
                },
            )
            doc, _ = rs.read_settings(folder) or ({}, "")
            self.assertEqual(doc["recording"], {"enabled": False, "bar_spec": "5-MINUTE-LAST"})

    def test_a_malformed_section_does_not_spoil_the_document_and_the_problem_is_never_written(
        self,
    ) -> None:
        raw = {
            **runtime_doc("demo"),
            "recording": {"enabled": "true", "bar_spec": "9-MINUTE-LAST", "second_bars": False},
        }
        doc = rs.validate_settings(raw)
        self.assertEqual(doc["recording"], {"second_bars": False})
        self.assertEqual(len(doc["recording_problems"]), 2)
        with tempfile.TemporaryDirectory() as folder:
            rs.write_settings(folder, doc)  # the reader's copy, written back as is
            on_disk = Path(folder, rs.SETTINGS_FILE).read_text()
            self.assertNotIn("recording_problems", on_disk)
            self.assertNotIn("9-MINUTE", on_disk)
            again, _ = rs.read_settings(folder) or ({}, "")
            self.assertNotIn("recording_problems", again)  # healed by the rewrite
            self.assertEqual(again["recording"], {"second_bars": False})

    def test_a_section_with_nothing_valid_is_dropped(self) -> None:
        doc = rs.validate_settings({**runtime_doc("demo"), "recording": {"enabled": 3}})
        self.assertNotIn("recording", doc)
        self.assertTrue(doc["recording_problems"])

    def test_an_older_validator_would_drop_the_key_so_it_is_top_level(self) -> None:
        # the market_data section stays strict about unknown keys: the new values must not live in it
        self.assertEqual(rs.MARKET_DATA_KEYS, {"second_intervals", "retention_days"})
        with self.assertRaises(rs.SettingsFileError):
            rs.validate_market_data({"recording": {"enabled": True}})


class TestNothingRestartsTheNode(unittest.TestCase):
    """
    The fingerprint is what the supervisor watches: it must not see these values, in any mode.
    """

    def test_the_fingerprint_ignores_the_section_in_every_mode_and_pinning(self) -> None:
        sections = (
            {"enabled": True},
            {"enabled": False},
            {"bar_spec": "1-HOUR-LAST"},
            {"second_bars": False},
            {"enabled": True, "bar_spec": "5-MINUTE-LAST", "second_bars": True},
        )
        for mode in ("demo", "testnet", "mainnet"):
            base = rs.effective_fingerprint(runtime_doc(mode))
            base_pinned = rs.effective_fingerprint(runtime_doc(mode), environment=mode, env={})
            for section in sections:
                doc = with_recording(mode, **section)
                self.assertEqual(rs.effective_fingerprint(doc), base, (mode, section))
                self.assertEqual(
                    rs.effective_fingerprint(doc, environment=mode, env={}),
                    base_pinned,
                    (mode, section),
                )

    def test_the_fingerprint_does_not_see_a_malformed_section_either(self) -> None:
        raw = {**runtime_doc("demo"), "recording": {"enabled": "x"}}
        self.assertEqual(
            rs.effective_fingerprint(rs.validate_settings(raw)),
            rs.effective_fingerprint(runtime_doc("demo")),
        )

    def test_read_fingerprint_of_the_file_is_the_same_before_and_after(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            rs.write_settings(folder, runtime_doc("demo"))
            before = rs.read_fingerprint(folder, environment="demo", env={})
            rs.write_settings(
                folder, with_recording("demo", enabled=True, bar_spec="3-MINUTE-LAST")
            )
            self.assertEqual(rs.read_fingerprint(folder, environment="demo", env={}), before)

    def test_the_fingerprint_function_does_not_mention_the_section(self) -> None:
        import inspect

        body = inspect.getsource(rs.effective_fingerprint)
        code = body.split('"""')[2]  # after the docstring
        self.assertNotIn("recording", code)


class TestTheSupervisor(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def make(self, environment: str | None) -> supervisor.Supervisor:
        base = {
            "PATH": os.environ.get("PATH", ""),
            "NODE_CHILD_STATUS_FILE": str(self.root / "child.json"),
            "NODE_ACCOUNT_STATUS_FILE": str(self.root / "account.json"),
            "PLATFORM_SECRETS_KEY": MASTER,
            "REDIS_PASSWORD": "pw",
            "DEPLOYMENT_ENGINE": "multi",
            "DEPLOYMENT_ENGINE_FROM_ENV": "true",
            **pin(environment),
        }
        return supervisor.Supervisor(
            [sys.executable, "-c", "pass"], str(self.root), env=base, publish=False
        )

    def restarts(self, sup: supervisor.Supervisor) -> bool:
        with (
            mock.patch.object(sup, "stop_child") as stop,
            mock.patch.object(sup, "start_child") as start,
            mock.patch.object(sup, "publish_status"),
        ):
            sup.tick_multi()
        self.assertEqual(stop.called, start.called)
        return start.called

    def test_a_change_of_the_section_never_restarts_the_trading_process(self) -> None:
        for environment in ("demo", None):
            sup = self.make(environment)
            rs.write_settings(self.root, runtime_doc("demo"))
            sup.child_settings_fp = sup.settings_fingerprint()
            self.assertFalse(self.restarts(sup))
            for section in (
                {"enabled": True},
                {"enabled": False, "bar_spec": "1-HOUR-LAST"},
                {"second_bars": False},
            ):
                rs.write_settings(self.root, with_recording("demo", **section))
                self.assertFalse(self.restarts(sup), (environment, section))
            Path(self.root, rs.SETTINGS_FILE).unlink()
            rs.write_settings(self.root, runtime_doc("demo"))
            self.assertFalse(self.restarts(sup))

    def test_a_real_child_process_keeps_running_when_the_section_changes(self) -> None:
        sup = self.make("demo")
        sup.command = [sys.executable, "-c", "import time; time.sleep(60)"]
        rs.write_settings(self.root, runtime_doc("demo"))
        sup.start_child()
        try:
            first = sup.child.pid
            for section in ({"enabled": True}, {"bar_spec": "5-MINUTE-LAST"}, {"enabled": False}):
                rs.write_settings(self.root, with_recording("demo", **section))
                self.assertIsNone(sup.tick())
                self.assertEqual(sup.restarts, 0)
                self.assertEqual(sup.child.pid, first)
        finally:
            sup.stop_child()

    def test_the_control_a_real_restart_reason_still_works(self) -> None:
        # the same harness does restart for a change that matters (so the test above can fail)
        sup = self.make("demo")
        rs.write_settings(self.root, runtime_doc("demo"))
        sup.child_settings_fp = sup.settings_fingerprint()
        changed = runtime_doc("demo")
        changed["paper"] = {**changed["paper"], "epoch": "another-epoch-12345"}
        rs.write_settings(self.root, changed)
        self.assertTrue(self.restarts(sup))


class TestTheNodeSettings(unittest.TestCase):
    ENV_VALUES = (
        {},
        {"RECORD_BARS": "true"},
        {"RECORD_BARS": "false", "RECORD_BAR_SPEC": "1-HOUR-LAST"},
        {"RECORD_BARS": "yes", "RECORD_BAR_SPEC": "15-minute-last", "RECORD_SECOND_BARS": "off"},
        ENV_ON,
    )

    def load(self, env: dict[str, str], runtime: Any = None, environment: str | None = None):
        return settings.load_settings({**pin(environment), **env}, runtime=runtime)

    def test_with_nothing_stored_the_node_is_exactly_what_the_env_says(self) -> None:
        for env in self.ENV_VALUES:
            expected = (
                settings.env_bool(env, "RECORD_BARS", False),
                settings.parse_record_bar_spec(env.get("RECORD_BAR_SPEC")),
                settings.env_bool(env, "RECORD_SECOND_BARS", True),
            )
            for runtime in (None, runtime_doc("demo"), rs.validate_settings(runtime_doc("demo"))):
                cfg = self.load(env, runtime, "demo" if runtime else None)
                self.assertEqual(
                    (cfg.record_bars, cfg.record_bar_spec, cfg.record_second_bars),
                    expected,
                    (env, runtime),
                )
                self.assertEqual(set(cfg.recording_sources.values()), {"env"})
                self.assertEqual(cfg.recording_problems, ())

    def test_a_stored_value_wins_over_the_env_value(self) -> None:
        cfg = self.load(
            ENV_ON, with_recording(enabled=False, second_bars=False, bar_spec="1-HOUR-LAST"), "demo"
        )
        self.assertEqual(
            (cfg.record_bars, cfg.record_bar_spec, cfg.record_second_bars),
            (False, "1-HOUR-LAST", False),
        )
        cfg = self.load({}, with_recording(enabled=True), "demo")
        self.assertTrue(cfg.record_bars)
        self.assertEqual(
            cfg.record_bar_types,
            tuple(f"{i}-1-MINUTE-LAST-EXTERNAL" for i in cfg.record_instruments),
        )
        self.assertEqual(cfg.recording_sources["enabled"], "settings")
        self.assertEqual(
            cfg.recording_env_default,
            {"enabled": False, "bar_spec": "1-MINUTE-LAST", "second_bars": True},
        )

    def test_the_unpinned_legacy_node_reads_it_too_but_other_environments_never(self) -> None:
        stored = with_recording(enabled=True, bar_spec="3-MINUTE-LAST")
        self.assertTrue(self.load({}, stored, None).record_bars)
        for environment in ("testnet", "mainnet"):
            doc = with_recording(environment, enabled=True, bar_spec="3-MINUTE-LAST")
            cfg = self.load({}, doc, environment)
            self.assertFalse(cfg.record_bars, environment)
            self.assertEqual(cfg.record_bar_spec, "1-MINUTE-LAST", environment)
            self.assertEqual(set(cfg.recording_sources.values()), {"env"}, environment)

    def test_a_malformed_stored_value_is_ignored_and_the_node_says_so(self) -> None:
        raw = {
            **runtime_doc("demo"),
            "recording": {"enabled": "maybe", "bar_spec": "2-MINUTE-LAST"},
        }
        cfg = self.load(ENV_ON, rs.validate_settings(raw), "demo")
        self.assertEqual((cfg.record_bars, cfg.record_bar_spec), (True, "5-MINUTE-LAST"))
        self.assertEqual(len(cfg.recording_problems), 2)

    def test_an_invalid_env_value_still_stops_the_start_as_before(self) -> None:
        with self.assertRaises(settings.SettingsError):
            self.load({"RECORD_BAR_SPEC": "7-MINUTE-LAST"}, with_recording(enabled=True), "demo")
        with self.assertRaises(settings.SettingsError):
            self.load({"RECORD_BARS": "maybe"}, None)

    @unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
    def test_the_banner_of_a_node_with_nothing_stored_is_as_it_was(self) -> None:
        cfg = self.load(ENV_ON, runtime_doc("demo"), "demo")
        self.assertEqual(
            run_node.describe_recording(cfg),
            f"5-MINUTE-LAST bars of {', '.join(cfg.record_instruments)} -> msgbus -> recorder",
        )
        off = self.load({}, runtime_doc("demo"), "demo")
        self.assertEqual(run_node.describe_recording(off), "off (RECORD_BARS=false)")
        self.assertEqual(run_node.describe_second_bars(off), "off (RECORD_BARS=false)")
        stored = self.load({}, with_recording(enabled=False), "demo")
        self.assertIn("[set in Settings: enabled]", run_node.describe_recording(stored))

    @unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
    def test_the_published_status_tells_what_the_api_needs(self) -> None:
        cfg = self.load(ENV_ON, with_recording(second_bars=False), "demo")
        report = run_node.child_status(cfg, None, "running", 1.0)["record_bars"]
        self.assertEqual(report["enabled"], True)
        self.assertEqual(report["bar_spec"], "5-MINUTE-LAST")
        self.assertEqual(report["second_candles"]["feature_enabled"], False)
        self.assertEqual(
            report["env_default"],
            {"enabled": True, "bar_spec": "5-MINUTE-LAST", "second_bars": True},
        )
        self.assertEqual(report["sources"]["second_bars"], "settings")
        self.assertEqual(report["problems"], [])


if __name__ == "__main__":
    unittest.main()
