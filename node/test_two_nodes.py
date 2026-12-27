"""
Patch D62a: a demo node and a mainnet node side by side (node side).

Offline, no exchange: the node settings, the supervisor and the Redis purge are exercised with the same
stubs the other node tests use (a fake Redis server, fake keys). The tests that need NautilusTrader are
skipped on a host without it.

Run in the node image: `python -m unittest test_two_nodes` (never inside the live node container).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from test_deployment_engine import BTC, ETH, dep
from test_runtime import FAKE_KEY, FAKE_SECRET, MASTER, FakeRedisServer, creds, runtime_doc

import manifest
import node_identity
import node_status
import runtime_settings
import secretstore
import settings
import supervisor

HAVE_NAUTILUS = importlib.util.find_spec("nautilus_trader") is not None
if HAVE_NAUTILUS:
    import run_node

GATE = "I_UNDERSTAND_REAL_FUNDS"
MAINNET_KEY = "MAINNETKEYxxxxxx"
MAINNET_SECRET = "MAINNETSECRETyyyyyyyyyyyyyyyyyyyyyy"
TESTNET_KEY = "TESTNETKEYxxxxxx"
TESTNET_SECRET = "TESTNETSECRETyyyyyyyyyyyyyyyyyyyyyy"
DEMO_KEY = "DEMOKEYxxxxxxxxxx"
DEMO_SECRET = "DEMOSECRETyyyyyyyyyyyyyyyyyyyyyyyy"
ALL_KEYS = {
    "BYBIT_API_KEY": MAINNET_KEY,
    "BYBIT_API_SECRET": MAINNET_SECRET,
    "BYBIT_TESTNET_API_KEY": TESTNET_KEY,
    "BYBIT_TESTNET_API_SECRET": TESTNET_SECRET,
    "BYBIT_DEMO_API_KEY": DEMO_KEY,
    "BYBIT_DEMO_API_SECRET": DEMO_SECRET,
}


def pin(env: str | None, **more: str) -> dict[str, str]:
    out = {"TRADER_ID": "TRADER-001" if env != "mainnet" else "MAINNET-001", **more}
    if env is not None:
        out["NODE_ENVIRONMENT"] = env
    return out


class TestIdentity(unittest.TestCase):
    def test_the_variable_is_parsed_strictly(self) -> None:
        self.assertIsNone(node_identity.pinned_environment({}))
        self.assertIsNone(node_identity.pinned_environment({"NODE_ENVIRONMENT": "  "}))
        for value in ("demo", "TESTNET", " mainnet "):
            self.assertEqual(
                node_identity.pinned_environment({"NODE_ENVIRONMENT": value}), value.strip().lower()
            )
        for bad in ("paper", "live", "main"):
            with self.assertRaises(node_identity.IdentityError):
                node_identity.pinned_environment({"NODE_ENVIRONMENT": bad})

    def test_the_key_table_equals_the_settings_one(self) -> None:
        self.assertEqual(node_identity.KEY_VARS, settings.CREDENTIAL_VARS)
        self.assertEqual(node_identity.KEY_VARS, node_status.KEY_VARS)

    def test_secrets_a_node_may_receive(self) -> None:
        names = (*supervisor.CHILD_SECRET_NAMES,)
        every = set(names)
        self.assertEqual(set(node_identity.allowed_secret_names(None, names)), every)
        demo = set(node_identity.allowed_secret_names("demo", names))
        self.assertFalse(demo & set(node_identity.ALL_KEY_VARS))
        self.assertIn("REDIS_PASSWORD", demo)
        mainnet = set(node_identity.allowed_secret_names("mainnet", names))
        self.assertEqual(
            mainnet & set(node_identity.ALL_KEY_VARS), {"BYBIT_API_KEY", "BYBIT_API_SECRET"}
        )
        testnet = set(node_identity.allowed_secret_names("testnet", names))
        self.assertEqual(
            testnet & set(node_identity.ALL_KEY_VARS),
            {"BYBIT_TESTNET_API_KEY", "BYBIT_TESTNET_API_SECRET"},
        )

    def test_a_real_node_refuses_the_trader_id_of_the_peer(self) -> None:
        same = {
            "NODE_ENVIRONMENT": "mainnet",
            "TRADER_ID": "TRADER-001",
            "PEER_TRADER_ID": "TRADER-001",
        }
        self.assertIn("never share", node_identity.check_trader_ids(same) or "")
        self.assertIsNone(node_identity.check_trader_ids({**same, "TRADER_ID": "MAINNET-001"}))
        self.assertIsNone(node_identity.check_trader_ids({**same, "NODE_ENVIRONMENT": "demo"}))
        self.assertIsNone(node_identity.check_trader_ids({"TRADER_ID": "TRADER-001"}))

    def test_a_paper_peer_never_conflicts_even_with_the_same_environment_name(self) -> None:
        paper = {"environment": "mainnet", "paper": True}
        self.assertIsNone(node_identity.peer_conflict("mainnet", False, paper))

    def test_two_nodes_never_trade_one_account(self) -> None:
        live = {"environment": "mainnet", "paper": False}
        self.assertIn(
            "never trade the same", node_identity.peer_conflict("mainnet", False, live) or ""
        )
        self.assertIsNone(
            node_identity.peer_conflict("mainnet", False, {"environment": "demo", "paper": True})
        )
        self.assertIsNone(
            node_identity.peer_conflict(
                "mainnet", False, {"environment": "testnet", "paper": False}
            )
        )
        self.assertIsNone(node_identity.peer_conflict("mainnet", False, None))
        self.assertIsNone(node_identity.peer_conflict("demo", True, live))


class TestSettingsOfAPinnedNode(unittest.TestCase):
    def test_a_pinned_demo_node_is_paper_whatever_the_settings_and_the_environment_say(
        self,
    ) -> None:
        env = {
            **pin("demo"),
            **ALL_KEYS,
            "BYBIT_ENVIRONMENT": "mainnet",
            "BYBIT_MAINNET_CONFIRM": GATE,
        }
        cfg = settings.load_settings(env, runtime=runtime_doc("demo"))
        self.assertTrue(cfg.paper)
        self.assertEqual((cfg.environment, cfg.pinned_environment), ("demo", "demo"))
        self.assertIsNone(cfg.credentials)
        self.assertEqual(cfg.key_sources, {"testnet": None, "mainnet": None})

    def test_a_pinned_node_refuses_settings_of_another_mode(self) -> None:
        with self.assertRaises(settings.SettingsError):
            settings.load_settings(pin("mainnet"), runtime=runtime_doc("demo"))
        with self.assertRaises(settings.SettingsError):
            settings.load_settings(pin("demo"), runtime=runtime_doc("mainnet"))
        with self.assertRaises(settings.SettingsError):
            settings.load_settings(pin("mainnet"), runtime=None)
        with self.assertRaises(settings.SettingsError):
            settings.load_settings({"NODE_ENVIRONMENT": "paper"}, runtime=runtime_doc("demo"))

    def test_the_mainnet_node_never_runs_paper_and_reads_the_mainnet_pair_only(self) -> None:
        env = {**pin("mainnet"), **ALL_KEYS, "BYBIT_MAINNET_CONFIRM": GATE}
        cfg = settings.load_settings(env, runtime=runtime_doc("mainnet"))
        self.assertFalse(cfg.paper)
        self.assertEqual(cfg.credentials.api_key, MAINNET_KEY)
        self.assertEqual(cfg.credentials_source, "env")
        # the testnet pair in the environment is not even reported
        self.assertEqual(cfg.key_sources, {"testnet": None, "mainnet": "env"})

    def test_the_testnet_setting_reads_the_testnet_pair_only(self) -> None:
        env = {**pin("testnet"), **ALL_KEYS}
        cfg = settings.load_settings(env, runtime=runtime_doc("testnet"))
        self.assertEqual(cfg.credentials.api_key, TESTNET_KEY)
        self.assertEqual(cfg.key_sources, {"testnet": "env", "mainnet": None})

    def test_without_the_gate_line_the_mainnet_node_is_data_only_as_today(self) -> None:
        env = {**pin("mainnet"), **ALL_KEYS}
        cfg = settings.load_settings(env, runtime=runtime_doc("mainnet"))
        self.assertIsNone(cfg.credentials)
        self.assertIn("BYBIT_MAINNET_CONFIRM", cfg.mode_notice or "")

    def test_without_keys_the_mainnet_node_is_data_only_and_does_not_start_orders(self) -> None:
        cfg = settings.load_settings(
            {**pin("mainnet"), "BYBIT_MAINNET_CONFIRM": GATE}, runtime=runtime_doc("mainnet")
        )
        self.assertIsNone(cfg.credentials)
        self.assertFalse(cfg.paper)
        self.assertIsNone(cfg.credentials_source)  # data-only, as today

    def test_the_stored_key_of_another_environment_is_never_used(self) -> None:
        env = {**pin("mainnet"), "BYBIT_MAINNET_CONFIRM": GATE}
        cfg = settings.load_settings(
            env, runtime=runtime_doc("mainnet"), stored_credentials=creds("testnet")
        )
        self.assertIsNone(cfg.credentials)

    def test_a_mainnet_manifest_of_the_wrong_environment_is_not_loaded(self) -> None:
        demo_manifest = dep(1, environment="demo")
        mainnet_manifest = dep(2, ETH, environment="mainnet", mainnet_confirmed=True)
        env = {**pin("mainnet"), **ALL_KEYS, "BYBIT_MAINNET_CONFIRM": GATE}
        cfg = settings.load_settings(
            env, runtime=runtime_doc("mainnet"), deployments=[demo_manifest, mainnet_manifest]
        )
        self.assertEqual([d["environment"] for d in cfg.deployments], ["mainnet"])
        state, notice = settings.gate_deployment(
            demo_manifest, environment="mainnet", credentials_present=True, paper=False, armed=True
        )
        self.assertEqual(state, settings.GATE_ERROR)
        self.assertIn("not loaded", notice or "")
        state, _ = settings.gate_deployment(
            mainnet_manifest, environment="demo", credentials_present=False, paper=True, armed=False
        )
        self.assertEqual(state, settings.GATE_ERROR)

    def test_an_unpinned_node_is_what_it_was(self) -> None:
        cfg = settings.load_settings({}, runtime=runtime_doc("demo"))
        self.assertIsNone(cfg.pinned_environment)
        self.assertEqual(set(cfg.key_sources), {"testnet", "mainnet"})
        cfg = settings.load_settings(
            {"BYBIT_MAINNET_CONFIRM": GATE, **ALL_KEYS}, runtime=runtime_doc("mainnet")
        )
        self.assertEqual(cfg.credentials.api_key, MAINNET_KEY)


class TestFingerprints(unittest.TestCase):
    def doc(self, mode: str, **changes: Any) -> dict[str, Any]:
        doc = runtime_doc(mode)
        doc.update(changes)
        return doc

    def test_a_pinned_demo_node_fingerprint_equals_the_old_one_for_a_demo_document(self) -> None:
        doc = self.doc("demo")
        old = runtime_settings.effective_fingerprint(doc)
        self.assertEqual(runtime_settings.effective_fingerprint(doc, environment="demo"), old)

    def test_the_global_mode_never_moves_a_pinned_node(self) -> None:
        demo = runtime_settings.effective_fingerprint(self.doc("demo"), environment="demo")
        for mode in ("testnet", "mainnet"):
            self.assertEqual(
                runtime_settings.effective_fingerprint(self.doc(mode), environment="demo"), demo
            )
        self.assertNotEqual(
            runtime_settings.effective_fingerprint(self.doc("mainnet")),
            runtime_settings.effective_fingerprint(self.doc("demo")),
        )

    def test_the_mainnet_node_follows_its_own_key_revision_only(self) -> None:
        base = self.doc("mainnet")
        fp = runtime_settings.effective_fingerprint(base, environment="mainnet")
        other = json.loads(json.dumps(base))
        other["key_revisions"]["testnet"] = 5
        other["paper"]["epoch"] = "another-epoch-1"
        self.assertEqual(runtime_settings.effective_fingerprint(other, environment="mainnet"), fp)
        other["key_revisions"]["mainnet"] = 1
        self.assertNotEqual(
            runtime_settings.effective_fingerprint(other, environment="mainnet"), fp
        )


class TestSupervisorOfAPinnedNode(unittest.TestCase):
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
            **ALL_KEYS,
            **pin(env),
            **more,
        }
        return supervisor.Supervisor(
            [sys.executable, "-c", "pass"], str(folder), env=base, publish=False
        )

    def test_secrets_handed_to_the_child(self) -> None:
        legacy = self.make("a", None).child_secrets()
        self.assertEqual(set(ALL_KEYS) & set(legacy), set(ALL_KEYS))
        self.assertEqual(legacy["PLATFORM_SECRETS_KEY"], MASTER)
        demo = self.make("b", "demo").child_secrets()
        self.assertFalse(set(demo) & set(node_identity.ALL_KEY_VARS))
        self.assertNotIn("PLATFORM_SECRETS_KEY", demo)
        self.assertEqual(demo["REDIS_PASSWORD"], "pw")
        mainnet = self.make("c", "mainnet").child_secrets()
        self.assertEqual(
            set(mainnet) & set(node_identity.ALL_KEY_VARS), {"BYBIT_API_KEY", "BYBIT_API_SECRET"}
        )
        self.assertEqual(mainnet["PLATFORM_SECRETS_KEY"], MASTER)
        self.assertNotIn(DEMO_SECRET, json.dumps(mainnet))
        self.assertNotIn(TESTNET_SECRET, json.dumps(mainnet))

    def test_the_child_environment_carries_the_pin_and_no_secret(self) -> None:
        env = self.make("m", "mainnet", PEER_TRADER_ID="TRADER-001").child_env()
        self.assertEqual(env["NODE_ENVIRONMENT"], "mainnet")
        self.assertEqual(env["PEER_TRADER_ID"], "TRADER-001")
        for name in ALL_KEYS:
            self.assertNotIn(name, env)

    def test_an_invalid_pin_stops_the_supervisor_before_it_starts_anything(self) -> None:
        with self.assertRaises(node_identity.IdentityError):
            self.make("x", "paper")

    def test_one_supervisor_does_not_react_to_the_settings_of_the_other(self) -> None:
        demo, main = self.make("demo", "demo"), self.make("mainnet", "mainnet")
        runtime_settings.write_settings(demo.deploy_dir, runtime_doc("demo"))
        runtime_settings.write_settings(main.deploy_dir, runtime_doc("mainnet"))
        before = (demo.settings_fingerprint(), main.settings_fingerprint())
        # a paper reset, a mode change and a second-candle choice on the demo side
        changed = runtime_doc("testnet")
        changed["paper"]["epoch"] = "a-new-epoch-1"
        changed["market_data"] = {"second_intervals": {BTC: ["5-SECOND"]}, "retention_days": 3}
        runtime_settings.write_settings(demo.deploy_dir, changed)
        self.assertEqual(main.settings_fingerprint(), before[1])
        self.assertNotEqual(demo.settings_fingerprint(), before[0])  # its own reset restarts it
        # a key change of the mainnet pair on the mainnet side
        bumped = runtime_doc("mainnet")
        bumped["key_revisions"]["mainnet"] = 1
        runtime_settings.write_settings(main.deploy_dir, bumped)
        self.assertNotEqual(main.settings_fingerprint(), before[1])

    def test_the_global_mode_in_the_file_never_moves_a_pinned_supervisor(self) -> None:
        demo = self.make("demo2", "demo")
        runtime_settings.write_settings(demo.deploy_dir, runtime_doc("demo"))
        before = demo.settings_fingerprint()
        runtime_settings.write_settings(demo.deploy_dir, runtime_doc("mainnet"))
        self.assertEqual(demo.settings_fingerprint(), before)
        legacy = self.make("legacy", None)
        runtime_settings.write_settings(legacy.deploy_dir, runtime_doc("demo"))
        old = legacy.settings_fingerprint()
        runtime_settings.write_settings(legacy.deploy_dir, runtime_doc("mainnet"))
        self.assertNotEqual(legacy.settings_fingerprint(), old)  # an unpinned node follows it

    def test_manifests_kill_requests_and_deployments_are_invisible_across_folders(self) -> None:
        demo, main = self.make("demo", "demo"), self.make("mainnet", "mainnet")
        manifest.write_deployment(demo.deploy_dir, dep(1, BTC))
        manifest.write_kill_request(
            demo.deploy_dir, "11111111-aaaa", "kill-0000001", "2026-11-21T00:00:00Z"
        )
        self.assertEqual(
            manifest.deployments_fingerprint(main.deploy_dir),
            manifest.deployments_fingerprint(self.root / "empty"),
        )
        self.assertEqual(manifest.read_deployments(main.deploy_dir), [])
        self.assertEqual(manifest.list_kill_requests(main.deploy_dir), [])
        self.assertEqual(len(manifest.read_deployments(demo.deploy_dir)), 1)
        self.assertEqual(len(manifest.list_kill_requests(demo.deploy_dir)), 1)

    def test_the_two_status_documents_use_their_own_keys_and_say_who_they_are(self) -> None:
        demo, main = self.make("demo", "demo"), self.make("mainnet", "mainnet")
        d, m = demo.status_document(), main.status_document()
        self.assertEqual((d["pinned_environment"], d["environment"]), ("demo", "demo"))
        self.assertEqual((m["pinned_environment"], m["environment"]), ("mainnet", "mainnet"))
        self.assertEqual(d["trader_id"], "TRADER-001")
        self.assertEqual(m["trader_id"], "MAINNET-001")
        self.assertNotEqual(
            node_status.status_key(d["trader_id"]), node_status.status_key(m["trader_id"])
        )
        # key presence: only what the node may look at
        self.assertEqual(d["key_pairs"], {"demo": False, "testnet": False, "mainnet": False})
        self.assertEqual(m["key_pairs"], {"demo": False, "testnet": False, "mainnet": True})

    def test_the_status_of_a_node_without_the_variable_is_what_it_was(self) -> None:
        doc = self.make("old", None).status_document()
        self.assertNotIn("pinned_environment", doc)
        self.assertNotIn("trader_id", doc)
        self.assertEqual(doc["key_pairs"], {"demo": True, "testnet": True, "mainnet": True})

    def test_a_real_money_node_stores_no_paper_account(self) -> None:
        sup = self.make("m", "mainnet", NODE_ACCOUNT_STATUS_FILE=str(self.root / "acc.json"))
        sup.publish = True
        node_status.write_account_status(
            {"paper": True, "updated_at": 5.0, "epoch": "e" * 12}, sup.account_file
        )
        sup.persist_paper_state()  # returns before touching Redis (there is none)
        self.assertEqual(sup._persisted_account_ts, 0.0)


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestRunNodeOfAPinnedNode(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def test_the_pinned_runtime_ignores_the_mode_of_the_file_and_the_legacy_switch(self) -> None:
        runtime_settings.write_settings(self.dir, runtime_doc("mainnet"))
        env = {**pin("demo"), "PLATFORM_MODE_FROM_ENV": "true", "BYBIT_ENVIRONMENT": "mainnet"}
        doc, notice = run_node.read_runtime(self.dir, env)
        self.assertEqual(doc["mode"], "demo")
        self.assertIn("pinned to demo", notice or "")

    def test_a_missing_or_broken_file_never_changes_the_environment(self) -> None:
        doc, notice = run_node.read_runtime(self.dir, pin("mainnet"))
        self.assertEqual(doc["mode"], "mainnet")
        self.assertIsNone(notice)
        Path(self.dir, runtime_settings.SETTINGS_FILE).write_text("{not json")
        doc, notice = run_node.read_runtime(self.dir, pin("mainnet"))
        self.assertEqual(doc["mode"], "mainnet")
        self.assertIn("unusable", notice or "")

    def test_without_the_variable_the_old_rules_hold(self) -> None:
        self.assertEqual(run_node.read_runtime(self.dir, {}), (None, None))
        self.assertEqual(
            run_node.read_runtime(self.dir, {"PLATFORM_MODE_FROM_ENV": "true"}), (None, None)
        )
        runtime_settings.write_settings(self.dir, runtime_doc("testnet"))
        doc, notice = run_node.read_runtime(self.dir, {})
        self.assertEqual((doc["mode"], notice), ("testnet", None))
        Path(self.dir, runtime_settings.SETTINGS_FILE).write_text("{not json")
        doc, notice = run_node.read_runtime(self.dir, {})
        self.assertEqual(doc["mode"], "demo")  # the old safe fallback

    def test_the_store_presence_is_limited_to_the_pinned_environment(self) -> None:
        store = secretstore.SecretStore(
            Path(self.dir, secretstore.EXCHANGE_FILE),
            [MASTER],
            secretstore.PURPOSE_EXCHANGE,
            writable=True,
        )
        store.put("testnet", {"api_key": FAKE_KEY, "api_secret": FAKE_SECRET})
        store.put("mainnet", {"api_key": MAINNET_KEY, "api_secret": MAINNET_SECRET})
        env = {"PLATFORM_SECRETS_KEY": MASTER, "PLATFORM_SECRETS_DIR": self.dir}
        pairs, presence, problem = run_node.load_store_credentials(env, "mainnet", ("mainnet",))
        self.assertIsNone(problem)
        self.assertEqual(presence, {"mainnet": True})
        self.assertEqual(set(pairs), {"mainnet"})
        _, legacy, _ = run_node.load_store_credentials(env, "mainnet")
        self.assertEqual(legacy, {"testnet": True, "mainnet": True})

    def test_the_child_status_names_the_pin_only_when_there_is_one(self) -> None:
        pinned = settings.load_settings(pin("demo"), runtime=runtime_doc("demo"))
        old = settings.load_settings({}, runtime=runtime_doc("demo"))
        self.assertEqual(
            run_node.child_status(pinned, None, "running", 1.0)["pinned_environment"], "demo"
        )
        self.assertNotIn("pinned_environment", run_node.child_status(old, None, "running", 1.0))

    def test_traders_accept_the_mainnet_trader_id(self) -> None:
        from nautilus_trader.model import TraderId

        self.assertEqual(str(TraderId.from_str("MAINNET-001")), "MAINNET-001")


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestRedisIsolation(unittest.TestCase):
    DEMO = "trader-TRADER-001"
    MAIN = "trader-MAINNET-001"

    def setUp(self) -> None:
        keys = {}
        for prefix in (self.DEMO, self.MAIN):
            keys.update(
                {
                    f"{prefix}:accounts:A": "a",
                    f"{prefix}:orders:O-1": "o",
                    f"{prefix}:positions:P-1": "p",
                    f"{prefix}:stream:events.order.S": "e",
                    f"{prefix}:platform:node_status": "status",
                    f"{prefix}:platform:paper_account": "paper",
                }
            )
        self.server = FakeRedisServer(keys)
        self.addCleanup(self.server.close)
        self.server.keys[f"{self.DEMO}:platform:cache_scope"] = "paper"
        self.server.keys[f"{self.MAIN}:platform:cache_scope"] = "testnet"

    def cfg(self, node: str, mode: str) -> settings.Settings:
        trader = "TRADER-001" if node == "demo" else "MAINNET-001"
        env = {
            **pin(node),
            "TRADER_ID": trader,
            "REDIS_HOST": "127.0.0.1",
            "REDIS_PORT": str(self.server.port),
            "BYBIT_MAINNET_CONFIRM": GATE,
            "BYBIT_API_KEY": MAINNET_KEY,
            "BYBIT_API_SECRET": MAINNET_SECRET,
            "BYBIT_TESTNET_API_KEY": TESTNET_KEY,
            "BYBIT_TESTNET_API_SECRET": TESTNET_SECRET,
        }
        return settings.load_settings(env, runtime=runtime_doc(mode))

    def keys_of(self, prefix: str) -> set[str]:
        return {k for k in self.server.keys if k.startswith(prefix + ":")}

    def test_the_purge_of_one_node_leaves_the_keys_of_the_other(self) -> None:
        mainnet_before = self.keys_of(self.MAIN)
        run_node.reconcile_cache_scope(
            self.cfg("demo", "demo")
        )  # a paper start purges its own state
        self.assertNotIn(f"{self.DEMO}:orders:O-1", self.server.keys)
        self.assertEqual(self.keys_of(self.MAIN), mainnet_before)
        demo_before = self.keys_of(self.DEMO)
        run_node.reconcile_cache_scope(
            self.cfg("mainnet", "mainnet")
        )  # testnet -> mainnet scope change
        self.assertNotIn(f"{self.MAIN}:orders:O-1", self.server.keys)
        self.assertEqual(self.server.keys[f"{self.MAIN}:platform:cache_scope"], "mainnet")
        self.assertEqual(self.keys_of(self.DEMO), demo_before)
        self.assertEqual(self.server.keys[f"{self.DEMO}:platform:cache_scope"], "paper")

    def test_the_status_keys_do_not_overwrite_each_other(self) -> None:
        self.assertNotEqual(
            node_status.status_key("TRADER-001"), node_status.status_key("MAINNET-001")
        )
        self.assertEqual(self.server.keys[f"{self.DEMO}:platform:node_status"], "status")

    def test_the_peer_status_is_read_from_the_peer_key_only(self) -> None:
        cfg = self.cfg("mainnet", "mainnet")
        self.assertIsNone(run_node.read_peer_status(cfg, "TRADER-001"))  # "status" is not JSON
        self.server.keys[f"{self.DEMO}:platform:node_status"] = json.dumps(
            {"environment": "mainnet", "paper": False}
        )
        peer = run_node.read_peer_status(cfg, "TRADER-001")
        self.assertIn(
            "never trade the same", node_identity.peer_conflict("mainnet", False, peer) or ""
        )
        self.server.keys[f"{self.DEMO}:platform:node_status"] = json.dumps(
            {"environment": "demo", "paper": True}
        )
        self.assertIsNone(
            node_identity.peer_conflict(
                "mainnet", False, run_node.read_peer_status(cfg, "TRADER-001")
            )
        )


class _Stop(Exception):
    pass


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestMainOfAPinnedNode(unittest.TestCase):
    """
    `run_node.main()` itself, offline: the checks the function-level tests cannot see are wired in.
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
            "DEPLOYMENT_ENGINE": "multi",
            "REDIS_HOST": "127.0.0.1",
            "REDIS_PORT": str(self.server.port),
            "LOG_TO_FILE": "false",
            **more,
        }

    def run_main(self, env: dict[str, str]) -> int:
        with mock.patch.dict(os.environ, env, clear=True):
            return run_node.main()

    def test_a_real_node_with_the_trader_id_of_its_peer_does_not_start(self) -> None:
        env = self.env(
            NODE_ENVIRONMENT="mainnet", TRADER_ID="TRADER-001", PEER_TRADER_ID="TRADER-001"
        )
        self.assertEqual(self.run_main(env), 2)
        self.assertIn("never share", self.calls[-1]["last_error"])

    def test_a_real_node_does_not_start_while_the_peer_trades_the_same_environment(self) -> None:
        runtime_settings.write_settings(self.dir, runtime_doc("mainnet"))
        self.server.keys["trader-TRADER-001:platform:node_status"] = json.dumps(
            {"environment": "mainnet", "paper": False}
        )
        env = self.env(
            NODE_ENVIRONMENT="mainnet", TRADER_ID="MAINNET-001", PEER_TRADER_ID="TRADER-001"
        )
        self.assertEqual(self.run_main(env), 2)
        self.assertIn("never trade the same", self.calls[-1]["last_error"])

    def test_the_same_node_starts_when_the_peer_is_paper_or_silent(self) -> None:
        runtime_settings.write_settings(self.dir, runtime_doc("mainnet"))
        env = self.env(
            NODE_ENVIRONMENT="mainnet", TRADER_ID="MAINNET-001", PEER_TRADER_ID="TRADER-001"
        )
        for peer in (None, {"environment": "demo", "paper": True}):
            self.server.keys.pop("trader-TRADER-001:platform:node_status", None)
            if peer:
                self.server.keys["trader-TRADER-001:platform:node_status"] = json.dumps(peer)
            with mock.patch.object(run_node, "reconcile_cache_scope", side_effect=_Stop):
                with self.assertRaises(_Stop):
                    self.run_main(env)

    def test_a_demo_node_never_opens_the_key_store(self) -> None:
        runtime_settings.write_settings(self.dir, runtime_doc("demo"))
        env = self.env(NODE_ENVIRONMENT="demo", TRADER_ID="TRADER-001", PLATFORM_SECRETS_KEY=MASTER)
        with (
            mock.patch.object(
                run_node, "load_store_credentials", side_effect=AssertionError("store")
            ),
            mock.patch.object(run_node, "reconcile_cache_scope", side_effect=_Stop),
        ):
            with self.assertRaises(_Stop):
                self.run_main(env)

    def test_a_node_without_the_pin_still_opens_the_store_as_before(self) -> None:
        runtime_settings.write_settings(self.dir, runtime_doc("demo"))
        env = self.env(TRADER_ID="TRADER-001", PLATFORM_SECRETS_KEY=MASTER)
        with (
            mock.patch.object(
                run_node, "load_store_credentials", return_value=({}, {}, None)
            ) as opened,
            mock.patch.object(run_node, "reconcile_cache_scope", side_effect=_Stop),
        ):
            with self.assertRaises(_Stop):
                self.run_main(env)
        opened.assert_called_once()
        self.assertEqual(opened.call_args.args[2:], (None,))

    def test_the_store_helper_by_pin(self) -> None:
        with mock.patch.object(
            run_node, "load_store_credentials", return_value=({}, {}, None)
        ) as opened:
            self.assertEqual(run_node.store_credentials_for({}, "demo", "demo"), ({}, {}, None))
            opened.assert_not_called()
            run_node.store_credentials_for({}, "mainnet", "mainnet")
            self.assertEqual(opened.call_args.args[2], ("mainnet",))


if __name__ == "__main__":
    unittest.main()
