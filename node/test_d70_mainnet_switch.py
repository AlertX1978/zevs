"""
Patch D70: the "Real-money trading" switch, node side.

The gate of the mainnet keys is open when the `.env` line holds the phrase OR the switch in the node's own
`settings.json` is on. One function decides (`runtime_settings.mainnet_gate`); these tests pin the function, the
settings document, the fingerprint (when the node notices a change), the node's settings, its published status and
the supervisor. Offline: a fake Redis, fake keys, no exchange.

Run in the node image: `python -m unittest test_d70_mainnet_switch` (never inside the live node container).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from test_deployment_engine import dep
from test_platform import make_manifest
from test_runtime import FakeRedisServer, creds, runtime_doc
from test_two_nodes import (
    ALL_KEYS,
    GATE,
    HAVE_NAUTILUS,
    MAINNET_KEY,
    MAINNET_SECRET,
    MASTER,
    pin,
)

import manifest
import node_status
import runtime_settings
import secretstore
import settings
import supervisor

if HAVE_NAUTILUS:
    import run_node

KEYS = creds("mainnet")
LINE = {"BYBIT_MAINNET_CONFIRM": GATE}


def doc_with(switch: Any = None, mode: str = "mainnet") -> dict[str, Any]:
    """
    A validated mainnet settings document with the raw switch value put in AFTER validation (so the tests can
    also hand the node values the validator would have dropped).
    """
    doc = dict(runtime_doc(mode))
    if switch is not None:
        doc[runtime_settings.MAINNET_TRADING_KEY] = switch
    return doc


def switch_doc(mode: str = "mainnet") -> dict[str, Any]:
    return runtime_settings.validate_settings(doc_with(True, mode))


class TestTheOneFunction(unittest.TestCase):
    def test_the_four_combinations(self) -> None:
        on, off = switch_doc(), runtime_doc("mainnet")
        self.assertEqual(runtime_settings.mainnet_gate({}, off), (False, None))
        self.assertEqual(runtime_settings.mainnet_gate(LINE, off), (True, "env"))
        self.assertEqual(runtime_settings.mainnet_gate({}, on), (True, "switch"))
        self.assertEqual(runtime_settings.mainnet_gate(LINE, on), (True, "both"))

    def test_only_the_real_value_true_is_on(self) -> None:
        for bad in (
            "true",
            "True",
            "yes",
            "on",
            1,
            1.0,
            0,
            "",
            [],
            [True],
            {},
            {"on": True},
            False,
        ):
            doc = dict(runtime_doc("mainnet"))
            doc[runtime_settings.MAINNET_TRADING_KEY] = bad
            self.assertFalse(runtime_settings.mainnet_switch_on(doc), repr(bad))
            self.assertEqual(runtime_settings.mainnet_gate({}, doc), (False, None), repr(bad))
        self.assertTrue(runtime_settings.mainnet_switch_on({"mainnet_trading": True}))

    def test_a_missing_or_odd_document_or_environment_is_off_and_never_raises(self) -> None:
        for doc in (None, {}, [], "x", 5):
            self.assertEqual(runtime_settings.mainnet_gate({}, doc), (False, None), repr(doc))  # type: ignore[arg-type]
        self.assertEqual(runtime_settings.mainnet_gate(None, None), (False, None))
        self.assertEqual(runtime_settings.mainnet_gate(None, switch_doc()), (True, "switch"))

    def test_the_line_must_hold_the_exact_phrase(self) -> None:
        off = runtime_doc("mainnet")
        for wrong in ("", " ", "yes", "i_understand_real_funds", "I_UNDERSTAND_REAL_FUNDS_", "1"):
            self.assertEqual(
                runtime_settings.mainnet_gate({"BYBIT_MAINNET_CONFIRM": wrong}, off),
                (False, None),
                wrong,
            )
        self.assertEqual(
            runtime_settings.mainnet_gate({"BYBIT_MAINNET_CONFIRM": f"  {GATE} \n"}, off),
            (True, "env"),
        )

    def test_the_status_helper_and_the_old_name_give_the_combined_answer(self) -> None:
        self.assertTrue(node_status.mainnet_confirm_set({}, switch_doc()))
        self.assertTrue(node_status.mainnet_confirm_set(LINE, None))
        self.assertTrue(node_status.mainnet_confirm_set(LINE))  # the old one-argument call
        self.assertFalse(node_status.mainnet_confirm_set({}, runtime_doc("mainnet")))
        self.assertFalse(node_status.mainnet_confirm_set({}))
        self.assertTrue(runtime_settings.status_gate_open({"mainnet_confirm_set": True}))
        for status in (
            None,
            {},
            {"mainnet_confirm_set": False},
            {"mainnet_confirm_set": "yes"},
            {"mainnet_confirm_set": "false"},
            {"mainnet_confirm_set": "true"},
            {"mainnet_confirm_set": 1},
        ):
            self.assertFalse(runtime_settings.status_gate_open(status))

    def test_the_constants_agree(self) -> None:
        self.assertEqual(settings.MAINNET_CONFIRMATION, runtime_settings.MAINNET_CONFIRMATION)
        self.assertEqual(node_status.MAINNET_CONFIRMATION, runtime_settings.MAINNET_CONFIRMATION)


class TestTheDocument(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_an_older_document_is_unchanged(self) -> None:
        out = runtime_settings.validate_settings(runtime_doc("mainnet"))
        self.assertNotIn(runtime_settings.MAINNET_TRADING_KEY, out)

    def test_true_is_kept_and_everything_else_is_dropped_without_spoiling_the_document(
        self,
    ) -> None:
        self.assertIs(switch_doc()[runtime_settings.MAINNET_TRADING_KEY], True)
        for bad in ("true", 1, [], {}, False, None):
            out = runtime_settings.validate_settings(doc_with(bad))
            self.assertNotIn(runtime_settings.MAINNET_TRADING_KEY, out, repr(bad))
            self.assertEqual(out["mode"], "mainnet")  # the rest of the document is still usable

    def test_the_switch_survives_a_write_and_a_read(self) -> None:
        runtime_settings.write_settings(self.tmp.name, doc_with(True))
        loaded = runtime_settings.read_settings(self.tmp.name)
        assert loaded is not None
        self.assertTrue(runtime_settings.mainnet_switch_on(loaded[0]))
        runtime_settings.write_settings(self.tmp.name, runtime_doc("mainnet"))
        loaded = runtime_settings.read_settings(self.tmp.name)
        assert loaded is not None
        self.assertFalse(runtime_settings.mainnet_switch_on(loaded[0]))

    def test_a_hand_written_malformed_value_in_the_file_reads_as_off(self) -> None:
        text = json.dumps({**runtime_doc("mainnet"), "mainnet_trading": "true"})
        Path(self.tmp.name, runtime_settings.SETTINGS_FILE).write_text(text)
        loaded = runtime_settings.read_settings(self.tmp.name)
        assert loaded is not None
        self.assertEqual(runtime_settings.mainnet_gate({}, loaded[0]), (False, None))


class TestWhenTheNodeNotices(unittest.TestCase):
    """
    The supervisor restarts the node's process when `effective_fingerprint` of its settings file changes.
    """

    def fp(
        self, doc: dict[str, Any], env: dict[str, str] | None = None, mode: str = "mainnet"
    ) -> Any:
        return runtime_settings.effective_fingerprint(doc, environment=mode, env=env)

    def test_the_closed_gate_leaves_every_older_fingerprint_exactly_as_it_was(self) -> None:
        doc = runtime_doc("mainnet")
        old = runtime_settings.effective_fingerprint(doc, environment="mainnet")
        self.assertEqual(self.fp(doc, {}), old)
        self.assertEqual(self.fp(doc, None), old)

    def test_turning_the_switch_on_or_off_changes_it(self) -> None:
        closed, opened = self.fp(runtime_doc("mainnet"), {}), self.fp(switch_doc(), {})
        self.assertNotEqual(closed, opened)

    def test_the_source_does_not_matter_only_the_opened_gate(self) -> None:
        opened = self.fp(switch_doc(), {})
        self.assertEqual(self.fp(runtime_doc("mainnet"), LINE), opened)
        self.assertEqual(
            self.fp(switch_doc(), LINE), opened
        )  # the switch toggled with the line open: no restart

    def test_a_demo_or_testnet_node_never_follows_the_switch_or_the_line(self) -> None:
        for mode in ("demo", "testnet"):
            doc = runtime_doc(mode)
            base = self.fp(doc, {}, mode)
            self.assertEqual(self.fp(doc, LINE, mode), base, mode)
            self.assertEqual(self.fp(switch_doc(mode), LINE, mode), base, mode)

    def test_read_fingerprint_passes_the_environment_on(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            runtime_settings.write_settings(folder, runtime_doc("mainnet"))
            closed = runtime_settings.read_fingerprint(folder, environment="mainnet", env={})
            self.assertNotEqual(
                closed, runtime_settings.read_fingerprint(folder, environment="mainnet", env=LINE)
            )
            Path(folder, runtime_settings.SETTINGS_FILE).write_text("{broken")
            self.assertEqual(
                runtime_settings.read_fingerprint(folder, environment="mainnet", env=LINE),
                "invalid",
            )


class TestTheNodeSettings(unittest.TestCase):
    def cfg(self, env: dict[str, str], doc: Any, stored: Any = KEYS) -> settings.Settings:
        return settings.load_settings(
            {**pin("mainnet"), **env},
            runtime=doc,
            stored_credentials=stored,
            stored_presence={"mainnet": True} if stored else {"mainnet": False},
        )

    def test_keys_saved_and_the_gate_closed_is_data_only_and_never_uses_the_keys(self) -> None:
        cfg = self.cfg({}, runtime_doc("mainnet"))
        self.assertIsNone(cfg.credentials)
        self.assertIsNone(cfg.credentials_source)
        self.assertFalse(cfg.has_exec_client)
        self.assertFalse(cfg.mainnet_gate_open)
        self.assertIsNone(cfg.mainnet_gate_source)
        self.assertIn("data-only", cfg.mode_notice or "")
        self.assertIn("switch in Settings", cfg.mode_notice or "")
        # the keys are still reported as saved, so the page can say "saved, not used"
        self.assertEqual(cfg.key_sources["mainnet"], "store")

    def test_with_the_switch_on_the_saved_keys_are_used(self) -> None:
        cfg = self.cfg({}, switch_doc())
        self.assertIsNotNone(cfg.credentials)
        self.assertEqual(cfg.credentials.api_key, KEYS["mainnet"].api_key)
        self.assertEqual(cfg.credentials_source, "store")
        self.assertTrue(cfg.has_exec_client)
        self.assertEqual((cfg.mainnet_gate_open, cfg.mainnet_gate_source), (True, "switch"))
        self.assertIsNone(cfg.mode_notice)

    def test_the_old_env_line_still_opens_it_and_so_does_both(self) -> None:
        env_only = self.cfg(LINE, runtime_doc("mainnet"))
        self.assertIsNotNone(env_only.credentials)
        self.assertEqual(env_only.mainnet_gate_source, "env")
        both = self.cfg(LINE, switch_doc())
        self.assertIsNotNone(both.credentials)
        self.assertEqual(both.mainnet_gate_source, "both")

    def test_a_malformed_value_never_opens_the_gate(self) -> None:
        for bad in ("true", 1, "yes", [True], {"on": True}):
            cfg = self.cfg({}, doc_with(bad))
            self.assertIsNone(cfg.credentials, repr(bad))
            self.assertFalse(cfg.mainnet_gate_open, repr(bad))

    def test_the_env_pair_of_the_environment_is_not_used_either_while_the_gate_is_closed(
        self,
    ) -> None:
        cfg = self.cfg(ALL_KEYS, runtime_doc("mainnet"), stored=None)
        self.assertIsNone(cfg.credentials)
        opened = self.cfg(ALL_KEYS, switch_doc(), stored=None)
        self.assertEqual(opened.credentials.api_key, MAINNET_KEY)
        self.assertEqual(opened.credentials_source, "env")

    def test_an_orders_deployment_does_not_load_without_the_gate_and_loads_with_it(self) -> None:
        live = dep(1, environment="mainnet")
        for doc, loads in ((runtime_doc("mainnet"), False), (switch_doc(), True)):
            cfg = settings.load_settings(
                pin("mainnet"),
                runtime=doc,
                stored_credentials=KEYS,
                deployments=[live],
            )
            state, notice = settings.gate_deployment(
                live,
                environment="mainnet",
                credentials_present=cfg.credentials is not None,
                paper=cfg.paper,
            )
            self.assertEqual(state, settings.GATE_LOADED if loads else settings.GATE_ERROR)
            if not loads:
                self.assertIn("no API keys for MAINNET", notice or "")

    def test_with_the_gate_closed_and_keys_saved_the_deployment_says_it_waits(self) -> None:
        live = dep(1, environment="mainnet")
        state, notice = settings.gate_deployment(
            live,
            environment="mainnet",
            credentials_present=False,
            paper=False,
            real_money_off=True,
        )
        self.assertEqual(state, settings.GATE_ERROR)
        self.assertEqual(
            notice,
            "Real-money trading is off: this deployment waits and starts when it is turned on.",
        )
        _, plain = settings.gate_deployment(
            live, environment="mainnet", credentials_present=False, paper=False
        )
        self.assertIn("no API keys for MAINNET", plain or "")

    def test_a_single_engine_manifest_with_saved_keys_and_the_gate_closed_waits(self) -> None:
        doc = manifest.validate_manifest(make_manifest(environment="mainnet"))
        cfg = settings.load_settings(
            pin("mainnet"),
            deployment=doc,
            runtime=runtime_doc("mainnet"),
            stored_credentials=KEYS,
            stored_presence={"mainnet": True},
        )
        self.assertEqual(cfg.deployment_notice, settings.REAL_MONEY_OFF_NOTICE)

    def test_a_testnet_node_ignores_the_switch(self) -> None:
        keys = creds("testnet")
        doc = runtime_settings.validate_settings(doc_with(True, "testnet"))
        with_switch = settings.load_settings(pin("testnet"), runtime=doc, stored_credentials=keys)
        without = settings.load_settings(
            pin("testnet"), runtime=runtime_doc("testnet"), stored_credentials=keys
        )
        self.assertEqual(with_switch, without)
        self.assertIsNotNone(with_switch.credentials)  # the testnet keys never needed the gate

    def test_the_demo_node_is_the_same_with_the_switch_in_its_file_or_not(self) -> None:
        for env in (pin("demo"), {**pin("demo"), **LINE}, {}):
            plain = settings.load_settings(env, runtime=runtime_doc("demo"))
            odd = settings.load_settings(env, runtime=doc_with(True, "demo"))
            self.assertEqual(plain, odd, env)
            self.assertTrue(plain.paper)
            self.assertIsNone(plain.credentials)


class TestThePublishedStatus(unittest.TestCase):
    def status(self, env: dict[str, str], child: Any = None, doc: Any = None) -> dict[str, Any]:
        return node_status.build_status(
            {**pin("mainnet"), **env}, child, {"state": "running"}, now=1.0, settings_doc=doc
        )

    def test_it_tells_the_truth_about_the_combined_gate_and_says_which_source_opened_it(
        self,
    ) -> None:
        cases = [
            ({}, runtime_doc("mainnet"), False, None),
            (LINE, runtime_doc("mainnet"), True, "env"),
            ({}, switch_doc(), True, "switch"),
            (LINE, switch_doc(), True, "both"),
        ]
        for env, doc, opened, source in cases:
            out = self.status(env, doc=doc)
            self.assertEqual(out["mainnet_confirm_set"], opened, (env, source))
            self.assertEqual(out["mainnet_gate_source"], source, (env, source))

    def test_the_process_report_wins_over_the_file(self) -> None:
        # the file says on, the running process says it started with the gate closed: not open yet
        closed = self.status({}, {"mainnet_gate": {"open": False, "source": None}}, switch_doc())
        self.assertFalse(closed["mainnet_confirm_set"])
        self.assertIsNone(closed["mainnet_gate_source"])
        opened = self.status({}, {"mainnet_gate": {"open": True, "source": "switch"}}, None)
        self.assertTrue(opened["mainnet_confirm_set"])
        self.assertEqual(opened["mainnet_gate_source"], "switch")

    def test_a_malformed_report_is_ignored(self) -> None:
        for bad in ("open", {"open": "yes"}, {"source": "switch"}, [], 3):
            out = self.status({}, {"mainnet_gate": bad}, switch_doc())
            self.assertEqual(
                (out["mainnet_confirm_set"], out["mainnet_gate_source"]), (True, "switch")
            )
        out = self.status({}, {"mainnet_gate": {"open": False, "source": "switch"}}, None)
        self.assertIsNone(out["mainnet_gate_source"])  # a closed gate has no source

    def test_a_node_without_the_pin_and_a_demo_node_say_nothing_new(self) -> None:
        legacy = node_status.build_status(LINE, None, {}, now=1.0)
        self.assertNotIn("mainnet_gate_source", legacy)
        self.assertTrue(legacy["mainnet_confirm_set"])
        demo = node_status.build_status(pin("demo"), None, {}, now=1.0)
        self.assertNotIn("mainnet_gate_source", demo)
        self.assertFalse(demo["mainnet_confirm_set"])
        demo_line = node_status.build_status({**pin("demo"), **LINE}, None, {}, now=1.0)
        self.assertTrue(demo_line["mainnet_confirm_set"])  # what the demo node always said

    def test_the_child_status_reports_the_gate_it_used(self) -> None:
        if not HAVE_NAUTILUS:
            self.skipTest("needs the NautilusTrader image")
        for doc, opened, source in (
            (runtime_doc("mainnet"), False, None),
            (switch_doc(), True, "switch"),
        ):
            cfg = settings.load_settings(pin("mainnet"), runtime=doc, stored_credentials=KEYS)
            report = run_node.child_status(cfg, None, "running", 1.0)["mainnet_gate"]
            self.assertEqual(report, {"open": opened, "source": source})


class TestTheSupervisor(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def make(self, name: str, env: str | None, **more: str) -> supervisor.Supervisor:
        folder = self.root / name
        folder.mkdir(exist_ok=True)
        base = {
            "PATH": os.environ.get("PATH", ""),
            "NODE_CHILD_STATUS_FILE": str(self.root / f"{name}-child.json"),
            "NODE_ACCOUNT_STATUS_FILE": str(self.root / f"{name}-account.json"),
            "PLATFORM_SECRETS_KEY": MASTER,
            "REDIS_PASSWORD": "pw",
            "DEPLOYMENT_ENGINE": "multi",
            "DEPLOYMENT_ENGINE_FROM_ENV": "true",
            **pin(env),
            **more,
        }
        return supervisor.Supervisor(
            [sys.executable, "-c", "pass"], str(folder), env=base, publish=False
        )

    def write(self, sup: supervisor.Supervisor, doc: dict[str, Any]) -> None:
        runtime_settings.write_settings(sup.deploy_dir, doc)

    def restarts(self, sup: supervisor.Supervisor) -> bool:
        """
        Run one multi-engine tick against a fake child; True when the supervisor restarted it.
        """
        with (
            mock.patch.object(sup, "stop_child") as stop,
            mock.patch.object(sup, "start_child") as start,
            mock.patch.object(sup, "publish_status"),
        ):
            sup.tick_multi()
        self.assertEqual(stop.called, start.called)
        return start.called

    def test_the_node_restarts_its_process_when_the_switch_changes_the_gate(self) -> None:
        sup = self.make("m", "mainnet")
        self.write(sup, runtime_doc("mainnet"))
        sup.child_settings_fp = sup.settings_fingerprint()
        self.assertFalse(self.restarts(sup))  # nothing changed
        self.write(sup, switch_doc())  # the API turns the switch on
        self.assertTrue(self.restarts(sup))
        self.assertEqual(sup.last_restart_reason, "platform settings changed")
        sup.child_settings_fp = sup.settings_fingerprint()
        self.assertFalse(self.restarts(sup))
        self.write(sup, runtime_doc("mainnet"))  # turned off again
        self.assertTrue(self.restarts(sup))

    def test_a_real_child_process_is_replaced_when_the_switch_changes_the_gate(self) -> None:
        sup = self.make("real", "mainnet")
        sup.command = [sys.executable, "-c", "import time; time.sleep(60)"]
        self.write(sup, runtime_doc("mainnet"))
        sup.start_child()
        try:
            first = sup.child.pid
            self.assertIsNone(sup.tick())
            self.assertEqual(sup.restarts, 0)  # nothing changed: the same process
            self.write(sup, switch_doc())  # the API turns the switch on
            self.assertIsNone(sup.tick())
            self.assertEqual(
                (sup.restarts, sup.last_restart_reason), (1, "platform settings changed")
            )
            self.assertNotEqual(sup.child.pid, first)
            self.assertIsNone(sup.child.poll())  # the new process is running
        finally:
            sup.stop_child()

    def test_with_the_old_env_line_open_the_switch_restarts_nothing(self) -> None:
        sup = self.make("m", "mainnet", **LINE)
        self.write(sup, runtime_doc("mainnet"))
        sup.child_settings_fp = sup.settings_fingerprint()
        self.write(sup, switch_doc())
        self.assertFalse(self.restarts(sup))
        self.write(sup, runtime_doc("mainnet"))
        self.assertFalse(self.restarts(sup))

    def test_the_status_follows_the_file_until_the_process_has_reported(self) -> None:
        sup = self.make("m", "mainnet")
        self.assertEqual(sup.status_document()["mainnet_gate_source"], None)  # no file at all
        self.write(sup, switch_doc())
        out = sup.status_document()
        self.assertTrue(out["mainnet_confirm_set"])
        self.assertEqual(out["mainnet_gate_source"], "switch")
        # once the process has reported that it started with the gate closed, that is what is published
        node_status.write_child_status(
            {"mainnet_gate": {"open": False, "source": None}, "state": "running"},
            sup.status_file,
        )
        self.assertFalse(sup.status_document()["mainnet_confirm_set"])

    def test_an_unreadable_or_missing_file_is_closed_and_never_an_exception(self) -> None:
        sup = self.make("m", "mainnet")
        self.assertFalse(sup.status_document()["mainnet_confirm_set"])
        Path(sup.deploy_dir, runtime_settings.SETTINGS_FILE).write_text("{broken")
        out = sup.status_document()
        self.assertFalse(out["mainnet_confirm_set"])
        self.assertEqual(sup.settings_fingerprint(), "invalid")
        sup_line = self.make("l", "mainnet", **LINE)
        Path(sup_line.deploy_dir, runtime_settings.SETTINGS_FILE).write_text("{broken")
        self.assertTrue(
            sup_line.status_document()["mainnet_confirm_set"]
        )  # the line alone still opens it

    def test_the_demo_node_is_byte_identical_with_the_switch_in_its_file_or_not(self) -> None:
        plain, odd = self.make("a", "demo"), self.make("b", "demo")
        self.write(plain, runtime_doc("demo"))
        self.write(odd, runtime_settings.validate_settings(doc_with(True, "demo")))
        self.assertEqual(plain.settings_fingerprint(), odd.settings_fingerprint())
        a, b = plain.status_document(), odd.status_document()
        a.pop("ts"), b.pop("ts")
        self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))
        self.assertNotIn("mainnet_gate_source", a)
        self.assertFalse(a["mainnet_confirm_set"])

    def test_the_forced_publish_of_a_restart_never_says_open(self) -> None:
        sup = self.make("m", "mainnet")
        self.write(sup, switch_doc())
        sup.child_settings_fp = sup.settings_fingerprint()
        node_status.write_child_status(
            {"mainnet_gate": {"open": True, "source": "switch"}, "state": "running"},
            sup.status_file,
        )
        self.assertTrue(sup.status_document()["mainnet_confirm_set"])
        self.write(sup, runtime_doc("mainnet"))  # the switch is turned off
        seen: list[dict[str, Any]] = []
        with (
            mock.patch.object(sup, "stop_child"),
            mock.patch.object(sup, "start_child"),
            mock.patch.object(
                sup,
                "publish_status",
                side_effect=lambda force=False: seen.append(sup.status_document()),
            ),
        ):
            sup.tick_multi()
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0]["mainnet_confirm_set"])
        self.assertIsNone(seen[0]["mainnet_gate_source"])
        self.assertFalse(sup.restarting_for_settings)

    def test_an_unpinned_node_never_reads_the_switch(self) -> None:
        sup = self.make("u", None)
        self.write(sup, switch_doc())  # a legacy document that says mainnet and holds the key
        self.assertFalse(sup.status_document()["mainnet_confirm_set"])
        closed = runtime_settings.effective_fingerprint(runtime_doc("mainnet"), env={})
        self.assertEqual(runtime_settings.effective_fingerprint(switch_doc(), env={}), closed)
        cfg = settings.load_settings({}, runtime=switch_doc(), stored_credentials=KEYS)
        self.assertIsNone(cfg.credentials)
        self.assertFalse(cfg.mainnet_gate_open)

    def test_a_testnet_node_never_reads_the_switch_for_its_status(self) -> None:
        sup = self.make("t", "testnet")
        self.write(sup, runtime_settings.validate_settings(doc_with(True, "testnet")))
        out = sup.status_document()
        self.assertFalse(out["mainnet_confirm_set"])
        self.assertIsNone(out["mainnet_gate_source"])

    def test_a_node_without_the_pin_is_what_it_was(self) -> None:
        sup = self.make("old", None)
        self.write(sup, runtime_doc("demo"))
        out = sup.status_document()
        self.assertNotIn("mainnet_gate_source", out)
        self.assertNotIn("pinned_environment", out)

    def test_the_supervisor_still_hands_the_line_to_the_child(self) -> None:
        sup = self.make("m", "mainnet", **LINE)
        self.assertEqual(sup.child_env()["BYBIT_MAINNET_CONFIRM"], GATE)


class _Stop(BaseException):  # not an Exception: `main()` must not swallow it
    pass


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestTheMainnetNodeStartsIdle(unittest.TestCase):
    """
    `run_node.main()` of a node pinned to mainnet, offline: with no keys or with the gate closed it must start
    data-only (no crash loop, no execution client, no key given to any client) and publish its status.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.server = FakeRedisServer({})
        self.addCleanup(self.server.close)
        self.calls: list[dict[str, Any]] = []
        patcher = mock.patch.object(
            node_status,
            "write_child_status",
            side_effect=lambda fields, path=None: self.calls.append(fields),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def env(self, **more: str) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", ""),
            "PLATFORM_DEPLOY_DIR": self.dir,
            "PLATFORM_SECRETS_DIR": self.dir,
            "DEPLOYMENT_ENGINE": "multi",
            "REDIS_HOST": "127.0.0.1",
            "REDIS_PORT": str(self.server.port),
            "LOG_TO_FILE": "false",
            "NODE_ENVIRONMENT": "mainnet",
            "TRADER_ID": "MAINNET-001",
            "PEER_TRADER_ID": "TRADER-001",
            **more,
        }

    def store_keys(self) -> None:
        store = secretstore.SecretStore(
            Path(self.dir, secretstore.EXCHANGE_FILE),
            [MASTER],
            secretstore.PURPOSE_EXCHANGE,
            writable=True,
        )
        store.put("mainnet", {"api_key": MAINNET_KEY, "api_secret": MAINNET_SECRET})

    def start(self, env: dict[str, str]) -> settings.Settings:
        """
        Run `main()` up to the moment the node would be built; return the settings it would be built from.
        """
        seen: list[settings.Settings] = []

        def stop_at_build(cfg: settings.Settings, *args: Any, **kwargs: Any) -> None:
            seen.append(cfg)
            raise _Stop

        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(run_node, "build_node", side_effect=stop_at_build),
        ):
            with self.assertRaises(_Stop):
                run_node.main()
        self.assertEqual(len(seen), 1)
        return seen[0]

    def test_no_settings_file_no_keys_the_gate_closed_starts_data_only(self) -> None:
        cfg = self.start(self.env())
        self.assertEqual(cfg.environment, "mainnet")
        self.assertFalse(cfg.paper)
        self.assertIsNone(cfg.credentials)
        self.assertFalse(cfg.has_exec_client)
        self.assertEqual(cfg.key_sources["mainnet"], None)
        self.assertFalse(cfg.mainnet_gate_open)
        starting = [c for c in self.calls if c.get("state") == "starting"]
        self.assertTrue(starting)  # it published its state
        self.assertEqual(starting[-1]["mainnet_gate"], {"open": False, "source": None})
        self.assertEqual(starting[-1]["environment"], "mainnet")
        self.assertEqual(starting[-1]["key_pairs"], {"testnet": False, "mainnet": False})

    def test_an_unreadable_settings_file_does_not_stop_the_node_and_the_gate_stays_closed(
        self,
    ) -> None:
        Path(self.dir, runtime_settings.SETTINGS_FILE).write_text("{broken")
        cfg = self.start(self.env())
        self.assertIsNone(cfg.credentials)
        self.assertFalse(cfg.mainnet_gate_open)

    def test_saved_keys_and_the_switch_off_are_never_given_to_a_client(self) -> None:
        self.store_keys()
        runtime_settings.write_settings(self.dir, runtime_doc("mainnet"))
        cfg = self.start(self.env(PLATFORM_SECRETS_KEY=MASTER))
        self.assertIsNone(cfg.credentials)
        self.assertFalse(cfg.has_exec_client)
        self.assertEqual(cfg.key_sources["mainnet"], "store")  # saved, reported, not used
        starting = [c for c in self.calls if c.get("state") == "starting"][-1]
        self.assertEqual(starting["key_pairs"]["mainnet"], True)
        self.assertEqual(starting["mainnet_gate"], {"open": False, "source": None})

    def test_saved_keys_and_the_switch_on_are_used(self) -> None:
        self.store_keys()
        runtime_settings.write_settings(self.dir, doc_with(True))
        cfg = self.start(self.env(PLATFORM_SECRETS_KEY=MASTER))
        self.assertIsNotNone(cfg.credentials)
        self.assertEqual(cfg.credentials.api_key, MAINNET_KEY)
        self.assertTrue(cfg.has_exec_client)
        starting = [c for c in self.calls if c.get("state") == "starting"][-1]
        self.assertEqual(starting["mainnet_gate"], {"open": True, "source": "switch"})


if __name__ == "__main__":
    unittest.main()
