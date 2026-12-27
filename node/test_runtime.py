"""
Host-side tests (no Nautilus needed) for the platform runtime pieces of the node: the encrypted key
store, the runtime settings document, the platform-mode settings resolution (paper / testnet /
mainnet), the paper-account bookkeeping, the minimal Redis client helpers and the supervisor's
settings handling.

Run from the `node/` directory with `python -m unittest -v test_runtime`.

"""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from test_platform import CHILD, make_manifest

import manifest
import node_status
import paper_state
import redis_min
import runtime_settings
import secretstore
import settings
import supervisor

MASTER = secretstore.generate_master_key()
OTHER_MASTER = secretstore.generate_master_key()
FAKE_KEY = "TESTKEYxxxxxxxx"
FAKE_SECRET = "TESTSECRETyyyyyyyyyyyyyyyyyyyyyyyyyyyy"
POSIX = os.name == "posix"


def runtime_doc(mode: str = "demo", **paper: Any) -> dict[str, Any]:
    doc = runtime_settings.default_settings("e" * 12, "2026-11-04T00:00:00Z")
    doc["mode"] = mode
    doc["paper"].update(paper)
    return runtime_settings.validate_settings(doc)


def creds(env: str = "testnet") -> dict[str, settings.Credentials]:
    return {env: settings.Credentials(api_key=FAKE_KEY, api_secret=FAKE_SECRET)}


class TestSecretStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name, secretstore.EXCHANGE_FILE)

    def store(
        self,
        master: str = MASTER,
        *,
        writable: bool = True,
        purpose: str = secretstore.PURPOSE_EXCHANGE,
    ):
        return secretstore.SecretStore(self.path, [master], purpose, writable=writable)

    def test_roundtrip_and_public_status(self) -> None:
        store = self.store()
        meta = store.put("testnet", {"api_key": FAKE_KEY, "api_secret": FAKE_SECRET}, now=100.0)
        self.assertEqual(meta, {"set": True, "last4": FAKE_KEY[-4:], "saved_at": 100.0})
        entry = self.store(writable=False).get("testnet")
        assert entry is not None
        self.assertEqual((entry["api_key"], entry["api_secret"]), (FAKE_KEY, FAKE_SECRET))
        status = store.public_status()
        self.assertEqual(set(status["testnet"]), {"set", "last4", "saved_at"})
        self.assertNotIn(FAKE_SECRET, json.dumps(status))
        self.assertNotIn(FAKE_KEY, json.dumps(status))

    def test_file_is_encrypted_and_private(self) -> None:
        self.store().put("mainnet", {"api_key": FAKE_KEY, "api_secret": FAKE_SECRET})
        raw = self.path.read_bytes()
        for needle in (FAKE_KEY, FAKE_SECRET, "mainnet", "api_secret", FAKE_KEY[-4:] + '"'):
            self.assertNotIn(needle.encode(), raw)
        if POSIX:
            self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_wrong_master_key_gives_an_error_without_secrets(self) -> None:
        self.store().put("testnet", {"api_key": FAKE_KEY, "api_secret": FAKE_SECRET})
        with self.assertRaises(secretstore.StoreError) as ctx:
            self.store(OTHER_MASTER, writable=False).entries()
        self.assertNotIn(FAKE_KEY, str(ctx.exception))
        self.assertNotIn(MASTER, str(ctx.exception))

    def test_purposes_are_separated(self) -> None:
        self.store().put("testnet", {"api_key": FAKE_KEY, "api_secret": FAKE_SECRET})
        with self.assertRaises(secretstore.StoreError):
            self.store(purpose="another-purpose", writable=False).entries()

    def test_key_rotation_with_retired_key(self) -> None:
        self.store().put("testnet", {"api_key": FAKE_KEY, "api_secret": FAKE_SECRET})
        rotated = secretstore.SecretStore(
            self.path, [OTHER_MASTER, MASTER], secretstore.PURPOSE_EXCHANGE, writable=True
        )
        self.assertEqual(rotated.get("testnet")["api_key"], FAKE_KEY)  # type: ignore[index]
        self.assertTrue(rotated.rotate_if_needed())
        self.assertFalse(rotated.rotate_if_needed())
        only_new = self.store(OTHER_MASTER, writable=False)  # old key no longer needed
        self.assertEqual(only_new.get("testnet")["api_key"], FAKE_KEY)  # type: ignore[index]

    def test_failed_write_keeps_the_old_file_and_leaves_no_temp_file(self) -> None:
        store = self.store()
        store.put("testnet", {"api_key": FAKE_KEY, "api_secret": FAKE_SECRET})
        before = self.path.read_bytes()
        with mock.patch("secretstore.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                store.put("mainnet", {"api_key": FAKE_KEY + "2", "api_secret": FAKE_SECRET})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(
            [p.name for p in Path(self.tmp.name).iterdir() if p.name.endswith(".tmp")], []
        )
        self.assertIsNone(store.get("mainnet"))

    @unittest.skipUnless(POSIX, "symlink semantics")
    def test_symlink_and_non_regular_files_are_refused(self) -> None:
        target = Path(self.tmp.name, "other")
        target.write_bytes(b"x")
        self.path.symlink_to(target)
        with self.assertRaises(secretstore.StoreError):
            self.store(writable=False).entries()
        self.path.unlink()
        self.path.mkdir()
        with self.assertRaises(secretstore.StoreError):
            self.store(writable=False).entries()

    def test_oversize_file_is_refused(self) -> None:
        self.path.write_bytes(b"A" * (secretstore.MAX_STORE_BYTES + 1))
        with self.assertRaises(secretstore.StoreError):
            self.store(writable=False).entries()

    def test_read_only_store_cannot_write(self) -> None:
        with self.assertRaises(secretstore.StoreError):
            self.store(writable=False).put("testnet", {"api_key": FAKE_KEY})
        self.assertFalse(self.path.exists())

    def test_validation(self) -> None:
        store = self.store()
        for bad in (
            "",
            "has space",
            "line\nbreak",
            "tab\t",
            "x" * (secretstore.MAX_VALUE_CHARS + 1),
        ):
            with self.assertRaises(secretstore.StoreError, msg=repr(bad[:10])):
                store.put("testnet", {"api_key": bad})
        with self.assertRaises(secretstore.StoreError):
            store.put("Bad Name", {"api_key": FAKE_KEY})
        with self.assertRaises(secretstore.StoreError):
            store.put("testnet", {"api_secret": FAKE_SECRET})  # api_key is required

    def test_delete(self) -> None:
        store = self.store()
        store.put("testnet", {"api_key": FAKE_KEY, "api_secret": FAKE_SECRET})
        self.assertTrue(store.delete("testnet"))
        self.assertFalse(store.delete("testnet"))
        self.assertEqual(store.entries(), {})

    def test_master_key_validation(self) -> None:
        for bad in ("", "short", "!" * 44, secretstore.generate_master_key()[:-4]):
            with self.assertRaises(secretstore.MasterKeyError):
                secretstore.parse_master_keys(bad)
        self.assertEqual(len(secretstore.parse_master_keys(MASTER, f"{OTHER_MASTER},")), 2)

    def test_scrub_and_exchange_credentials(self) -> None:
        self.assertEqual(
            secretstore.scrub(f"boom {FAKE_KEY} / {FAKE_SECRET}", FAKE_KEY, FAKE_SECRET),
            "boom [redacted] / [redacted]",
        )
        store = self.store()
        store.put("testnet", {"api_key": FAKE_KEY, "api_secret": FAKE_SECRET})
        store.put("mainnet", {"api_key": FAKE_KEY + "2"})  # incomplete pair: ignored
        self.assertEqual(
            secretstore.load_exchange_credentials(store), {"testnet": (FAKE_KEY, FAKE_SECRET)}
        )


class TestRuntimeSettings(unittest.TestCase):
    def test_default_document_validates_and_roundtrips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            doc = runtime_settings.default_settings("a" * 12, "2026-11-04T00:00:00Z")
            sha = runtime_settings.write_settings(tmp, doc)
            loaded = runtime_settings.read_settings(tmp)
            assert loaded is not None
            self.assertEqual(loaded[1], sha)
            self.assertEqual(loaded[0]["mode"], "demo")
            self.assertIsNone(runtime_settings.read_settings(Path(tmp, "missing")))

    def test_invalid_documents(self) -> None:
        good = runtime_doc()
        cases: list[dict[str, Any]] = []
        for mutate in (
            lambda d: d.update(mode="bybit-demo"),
            lambda d: d.update(version=2),
            lambda d: d["paper"].update(leverage=0),
            lambda d: d["paper"].update(leverage=101),
            lambda d: d["paper"].update(leverage=True),
            lambda d: d["paper"].update(starting_balance=5),
            lambda d: d["paper"].update(starting_balance=float("nan")),
            lambda d: d["paper"].update(starting_balance=2e9),
            lambda d: d["paper"].update(epoch="bad epoch"),
            lambda d: d["key_revisions"].update(testnet=-1),
        ):
            doc = json.loads(json.dumps(good))
            mutate(doc)
            cases.append(doc)
        for doc in cases:
            with self.assertRaises(runtime_settings.SettingsFileError):
                runtime_settings.validate_settings(doc)

    def test_fingerprint_only_changes_for_what_matters_to_the_node(self) -> None:
        fp = runtime_settings.effective_fingerprint
        demo = runtime_doc("demo")
        self.assertEqual(fp(demo), fp(runtime_doc("demo", starting_balance=5000.0, leverage=5)))
        self.assertNotEqual(fp(demo), fp(runtime_doc("demo", epoch="f" * 12)))  # a reset
        self.assertNotEqual(fp(demo), fp(runtime_doc("testnet")))
        testnet = runtime_doc("testnet")
        bumped_other = json.loads(json.dumps(testnet))
        bumped_other["key_revisions"]["mainnet"] = 3
        self.assertEqual(fp(testnet), fp(bumped_other))  # other environment's keys: no restart
        bumped_same = json.loads(json.dumps(testnet))
        bumped_same["key_revisions"]["testnet"] = 1
        self.assertNotEqual(fp(testnet), fp(bumped_same))
        self.assertEqual(
            fp(testnet), fp(runtime_doc("testnet", epoch="f" * 12))
        )  # paper reset: not relevant
        self.assertIsNone(fp(None))

    def test_write_is_atomic_with_unique_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            doc = runtime_settings.default_settings("a" * 12)
            runtime_settings.write_settings(tmp, doc)
            before = Path(tmp, runtime_settings.SETTINGS_FILE).read_text()
            with mock.patch("runtime_settings.os.replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    runtime_settings.write_settings(tmp, {**doc, "mode": "testnet"})
            self.assertEqual(Path(tmp, runtime_settings.SETTINGS_FILE).read_text(), before)
            self.assertEqual(
                [p.name for p in Path(tmp).iterdir()], [runtime_settings.SETTINGS_FILE]
            )

    def test_unreadable_file_has_a_distinct_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(runtime_settings.read_fingerprint(tmp))
            Path(tmp, runtime_settings.SETTINGS_FILE).write_text("{not json")
            self.assertEqual(runtime_settings.read_fingerprint(tmp), "invalid")


class TestPlatformModeSettings(unittest.TestCase):
    ENV = {"MAINNET_PLACEHOLDER": ""}

    def load(
        self, runtime: dict[str, Any], env: dict[str, str] | None = None, **kw: Any
    ) -> settings.Settings:
        return settings.load_settings(env or {}, runtime=runtime, **kw)

    def test_demo_is_paper_without_keys_and_without_a_cache_database(self) -> None:
        cfg = self.load(
            runtime_doc("demo", starting_balance=2500.0, leverage=3),
            {
                "BYBIT_DEMO_API_KEY": FAKE_KEY,  # legacy demo-trading pair: ignored in paper mode
                "BYBIT_DEMO_API_SECRET": FAKE_SECRET,
                "CACHE_BACKEND": "redis",
            },
            stored_credentials=creds("testnet"),
        )
        self.assertTrue(cfg.paper)
        self.assertEqual(cfg.environment, "demo")
        self.assertIsNone(cfg.credentials)
        self.assertTrue(cfg.has_exec_client)
        self.assertEqual(cfg.cache_backend, "none")
        self.assertEqual(cfg.account_id, "BYBIT-PAPER-001")
        self.assertEqual(
            (cfg.paper_starting_balance, cfg.paper_configured_balance, cfg.paper_leverage),
            (2500.0, 2500.0, 3),
        )
        self.assertEqual(cfg.mode_source, "platform")

    def test_paper_carry_over(self) -> None:
        cfg = self.load(runtime_doc("demo", starting_balance=10000.0), paper_carry=9876.5)
        self.assertEqual(cfg.paper_starting_balance, 9876.5)
        self.assertEqual(cfg.paper_configured_balance, 10000.0)
        self.assertIn("carried over", cfg.paper_carry_note or "")
        blown = self.load(runtime_doc("demo"), paper_carry=-50.0)
        self.assertEqual(blown.paper_starting_balance, 0.0)

    def test_trading_epoch_changes_per_paper_run_but_not_per_real_restart(self) -> None:
        from dataclasses import replace

        paper = self.load(runtime_doc("demo"))
        self.assertNotEqual(
            replace(paper, run_id="1").trading_epoch, replace(paper, run_id="2").trading_epoch
        )
        real = self.load(runtime_doc("testnet"), stored_credentials=creds("testnet"))
        self.assertEqual(
            replace(real, run_id="1").trading_epoch, replace(real, run_id="2").trading_epoch
        )
        self.assertEqual(real.trading_epoch, "testnet")

    def test_paper_order_strategy_loads_without_keys_and_streams_its_instrument(self) -> None:
        deploy = manifest.validate_manifest(
            make_manifest(
                instrument_id="SOLUSDT-LINEAR.BYBIT",
                bar_type="SOLUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
            )
        )
        cfg = self.load(runtime_doc("demo"), {}, deployment=deploy)
        self.assertTrue(cfg.deployment_active)
        self.assertTrue(cfg.orders_enabled)
        self.assertIn("SOLUSDT-LINEAR.BYBIT", cfg.instruments)  # the sandbox needs live quotes

    def test_testnet_store_takes_precedence_over_env(self) -> None:
        env = {
            "BYBIT_TESTNET_API_KEY": "ENVKEYenvkey1234",
            "BYBIT_TESTNET_API_SECRET": "ENVSECRETenvsecret1234",
        }
        cfg = self.load(runtime_doc("testnet"), env, stored_credentials=creds("testnet"))
        assert cfg.credentials is not None
        self.assertEqual((cfg.credentials.api_key, cfg.credentials_source), (FAKE_KEY, "store"))
        fallback = self.load(runtime_doc("testnet"), env, stored_credentials={})
        assert fallback.credentials is not None
        self.assertEqual(
            (fallback.credentials.api_key, fallback.credentials_source), ("ENVKEYenvkey1234", "env")
        )
        none = self.load(runtime_doc("testnet"), {}, stored_credentials={})
        self.assertIsNone(none.credentials)
        self.assertFalse(none.has_exec_client)
        self.assertEqual(none.key_sources, {"testnet": None, "mainnet": None})

    def test_half_env_pair_is_a_notice_not_a_crash(self) -> None:
        cfg = self.load(runtime_doc("testnet"), {"BYBIT_TESTNET_API_KEY": FAKE_KEY})
        self.assertIsNone(cfg.credentials)
        self.assertIn("data-only", cfg.mode_notice or "")

    def test_mainnet_keys_without_machine_gate_run_data_only(self) -> None:
        cfg = self.load(runtime_doc("mainnet"), {}, stored_credentials=creds("mainnet"))
        self.assertIsNone(cfg.credentials)
        self.assertIn("BYBIT_MAINNET_CONFIRM", cfg.mode_notice or "")
        gate = {"BYBIT_MAINNET_CONFIRM": settings.MAINNET_CONFIRMATION}
        ok = self.load(runtime_doc("mainnet"), gate, stored_credentials=creds("mainnet"))
        self.assertIsNotNone(ok.credentials)
        self.assertTrue(ok.is_mainnet)
        wrong = self.load(
            runtime_doc("mainnet"),
            {"BYBIT_MAINNET_CONFIRM": "yes"},
            stored_credentials=creds("mainnet"),
        )
        self.assertIsNone(wrong.credentials)

    def test_mainnet_orders_manifest_is_loaded_at_a_cold_start(self) -> None:
        deploy = manifest.validate_manifest(
            make_manifest(environment="mainnet", mainnet_confirmed=True)
        )
        gate = {"BYBIT_MAINNET_CONFIRM": settings.MAINNET_CONFIRMATION}
        cold = self.load(
            runtime_doc("mainnet"), gate, deployment=deploy, stored_credentials=creds("mainnet")
        )
        self.assertFalse(cold.deployment_paused)  # Patch D63: no pause after a restart
        self.assertTrue(cold.orders_enabled)
        armed = self.load(
            runtime_doc("mainnet"),
            gate,
            deployment=deploy,
            armed=True,
            stored_credentials=creds("mainnet"),
        )
        self.assertTrue(armed.orders_enabled)

    def test_manifest_of_another_environment_is_not_loaded(self) -> None:
        deploy = manifest.validate_manifest(make_manifest(environment="demo"))
        cfg = self.load(
            runtime_doc("testnet"), {}, deployment=deploy, stored_credentials=creds("testnet")
        )
        self.assertFalse(cfg.deployment_active)
        self.assertIn("deployment targets DEMO", cfg.deployment_notice or "")
        paper_cfg = self.load(
            runtime_doc("demo"),
            {},
            deployment=manifest.validate_manifest(make_manifest(environment="testnet")),
        )
        self.assertFalse(paper_cfg.deployment_active)

    def test_testnet_order_strategy_without_keys_points_to_settings(self) -> None:
        deploy = manifest.validate_manifest(make_manifest(environment="testnet"))
        cfg = self.load(runtime_doc("testnet"), {}, deployment=deploy, stored_credentials={})
        self.assertFalse(cfg.deployment_active)
        self.assertIn("Settings", cfg.deployment_notice or "")

    def test_strategy_hook_is_refused_outside_paper_in_platform_mode(self) -> None:
        env = {"STRATEGY_PATH": "strategies.quote_logger:QuoteLogger", "STRATEGY_KIND": "strategy"}
        for mode in ("testnet", "mainnet"):
            cfg = self.load(
                runtime_doc(mode),
                {**env, "BYBIT_MAINNET_CONFIRM": settings.MAINNET_CONFIRMATION},
                stored_credentials=creds(mode),
            )
            self.assertIsNone(cfg.strategy_path, mode)
            self.assertIn("hook", cfg.mode_notice or "")
        paper = self.load(runtime_doc("demo"), env)
        self.assertEqual(paper.strategy_path, env["STRATEGY_PATH"])
        actor = self.load(
            runtime_doc("testnet"),
            {**env, "STRATEGY_KIND": "actor"},
            stored_credentials=creds("testnet"),
        )
        self.assertEqual(actor.strategy_path, env["STRATEGY_PATH"])  # data-only actors are fine
        legacy = settings.load_settings({**env, "BYBIT_ENVIRONMENT": "testnet"})
        self.assertEqual(legacy.strategy_path, env["STRATEGY_PATH"])  # legacy mode unchanged

    def test_presence_labels_do_not_need_the_pairs(self) -> None:
        cfg = settings.load_settings(
            {}, runtime=runtime_doc("testnet"), stored_presence={"testnet": True, "mainnet": True}
        )
        self.assertEqual(cfg.key_sources, {"testnet": "store", "mainnet": "store"})
        self.assertIsNone(cfg.credentials)

    def test_legacy_mode_is_unchanged_without_runtime_settings(self) -> None:
        cfg = settings.load_settings({"BYBIT_ENVIRONMENT": "demo"})
        self.assertEqual((cfg.mode_source, cfg.paper, cfg.environment), ("env", False, "demo"))
        with self.assertRaises(settings.SettingsError):
            settings.load_settings(
                {
                    "BYBIT_ENVIRONMENT": "mainnet",
                    "BYBIT_API_KEY": FAKE_KEY,
                    "BYBIT_API_SECRET": FAKE_SECRET,
                }
            )

    def test_credentials_never_appear_in_repr_or_status(self) -> None:
        cfg = self.load(runtime_doc("testnet"), {}, stored_credentials=creds("testnet"))
        self.assertNotIn(FAKE_SECRET, repr(cfg))
        self.assertNotIn(FAKE_KEY, repr(cfg))
        status = node_status.build_status(
            {},
            {"key_sources": cfg.key_sources, "key_pairs": {"testnet": True}, "paper": False},
            {"state": "running"},
        )
        self.assertNotIn(FAKE_KEY, json.dumps(status))
        self.assertNotIn(FAKE_SECRET, json.dumps(status))
        self.assertEqual(status["key_pairs"]["testnet"], True)
        self.assertEqual(status["key_sources"], {"testnet": "store", "mainnet": None})
        self.assertIsNone(
            node_status.build_status({}, {}, {"state": "running"})["mode_source"]
        )  # unknown until the child reports (never "env")


class TestPaperState(unittest.TestCase):
    def report(self, **over: Any) -> dict[str, Any]:
        base = paper_state.build_account_report(
            account_id="BYBIT-PAPER-001",
            balances=[{"currency": "USDT", "total": "9990.5", "free": "9900", "locked": "90.5"}],
            positions=[
                {
                    "instrument_id": "BTCUSDT-LINEAR.BYBIT",
                    "side": "LONG",
                    "quantity": "0.05",
                    "avg_px_open": "70000",
                    "last_px": "70100",
                    "unrealized": "5",
                },
                {
                    "instrument_id": "ETHUSDT-LINEAR.BYBIT",
                    "side": "SHORT",
                    "quantity": "1",
                    "avg_px_open": "2000",
                    "last_px": "2001",
                    "unrealized": "-1",
                },
            ],
            paper=True,
            epoch="epoch-0001",
            currency="USDT",
            now=1000.0,
        )
        return {**base, **over}

    def test_equity_is_balance_plus_unrealized(self) -> None:
        report = self.report()
        self.assertEqual(
            tuple(float(report[k]) for k in ("balance", "unrealized", "equity")),
            (9990.5, 4.0, 9994.5),
        )
        self.assertTrue(report["all_positions_priced"])

    def test_carry_over_settles_open_positions_at_the_last_mark(self) -> None:
        self.assertEqual(paper_state.carry_equity(self.report(), "epoch-0001"), 9994.5)

    def test_new_epoch_or_bad_state_carries_nothing(self) -> None:
        self.assertIsNone(paper_state.carry_equity(self.report(), "epoch-0002"))
        self.assertIsNone(paper_state.carry_equity(None, "epoch-0001"))
        self.assertIsNone(paper_state.carry_equity(self.report(v=99), "epoch-0001"))

    def test_unpriced_position_never_invents_pnl(self) -> None:
        report = paper_state.build_account_report(
            account_id="A",
            balances=[{"currency": "USDT", "total": "1000", "free": "1000", "locked": "0"}],
            positions=[
                {
                    "instrument_id": "X",
                    "side": "LONG",
                    "quantity": "1",
                    "avg_px_open": "1",
                    "last_px": None,
                    "unrealized": None,
                }
            ],
            paper=True,
            epoch="epoch-0001",
            currency="USDT",
            now=1.0,
        )
        self.assertFalse(report["all_positions_priced"])
        self.assertEqual(paper_state.carry_equity(report, "epoch-0001"), 1000.0)

    def test_forged_huge_equity_is_ignored(self) -> None:
        huge = self.report(equity="1e30", all_positions_priced=True)
        self.assertIsNone(paper_state.carry_equity(huge, "epoch-0001"))
        nan = self.report(equity="NaN", all_positions_priced=True)
        self.assertIn(paper_state.carry_equity(nan, "epoch-0001"), (None, 0.0))

    def test_blown_account_starts_empty_not_negative(self) -> None:
        report = self.report(equity="-20", all_positions_priced=True)
        self.assertEqual(paper_state.carry_equity(report, "epoch-0001"), 0.0)

    def test_loadable(self) -> None:
        self.assertTrue(paper_state.loadable(self.report(), "epoch-0001"))
        self.assertFalse(paper_state.loadable(self.report(), "other-epoch"))
        self.assertFalse(paper_state.loadable(self.report(paper=False), "epoch-0001"))
        self.assertFalse(paper_state.loadable(self.report(balances=[]), "epoch-0001"))
        self.assertFalse(paper_state.loadable(None, "epoch-0001"))


class FakeRedisServer:
    """
    A tiny RESP server that records commands and answers GET / SCAN / UNLINK / SET / AUTH.
    """

    def __init__(self, keys: dict[str, str] | None = None) -> None:
        self.keys = dict(keys or {})
        self.commands: list[list[str]] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.sock.close()

    def _read_command(self, f: Any) -> list[str] | None:
        line = f.readline()
        if not line:
            return None
        count = int(line[1:])
        parts = []
        for _ in range(count):
            size = int(f.readline()[1:])
            parts.append(f.read(size + 2)[:-2].decode())
        return parts

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn, conn.makefile("rwb") as f:
                while True:
                    cmd = self._read_command(f)
                    if cmd is None:
                        break
                    self.commands.append(cmd)
                    name = cmd[0].upper()
                    if name == "AUTH":
                        f.write(b"+OK\r\n")
                    elif name == "GET":
                        value = self.keys.get(cmd[1])
                        f.write(
                            b"$-1\r\n"
                            if value is None
                            else f"${len(value)}\r\n{value}\r\n".encode()
                        )
                    elif name == "SET":
                        self.keys[cmd[1]] = cmd[2]
                        f.write(b"+OK\r\n")
                    elif name == "SCAN":
                        pattern = cmd[cmd.index("MATCH") + 1]
                        literal = pattern.rstrip("*").replace("\\", "")
                        hits = [k for k in self.keys if k.startswith(literal)]
                        body = "".join(f"${len(k)}\r\n{k}\r\n" for k in hits)
                        f.write(f"*2\r\n$1\r\n0\r\n*{len(hits)}\r\n{body}".encode())
                    elif name == "UNLINK":
                        removed = 0
                        for k in cmd[1:]:
                            removed += 1 if self.keys.pop(k, None) is not None else 0
                        f.write(f":{removed}\r\n".encode())
                    else:
                        f.write(b"-ERR unknown\r\n")
                    f.flush()


class TestRedisMin(unittest.TestCase):
    def setUp(self) -> None:
        self.server = FakeRedisServer(
            {
                "trader-T-1:accounts:BYBIT-001": "a",
                "trader-T-1:orders:O-1": "b",
                "trader-T-1:instruments:BTCUSDT": "keep",
                "trader-T-1:stream:events.order.S": "e",
                "trader-T-1:stream:data.quotes.X": "keep",
                "trader-T-10:accounts:x": "other trader",
                "weird*prefix:1": "star",
            }
        )
        self.addCleanup(self.server.close)

    def test_get_text(self) -> None:
        self.assertEqual(
            redis_min.get_text("127.0.0.1", self.server.port, "pw", "trader-T-1:orders:O-1"), "b"
        )
        self.assertIsNone(redis_min.get_text("127.0.0.1", self.server.port, None, "nope"))
        self.assertEqual(self.server.commands[0][:2], ["AUTH", "pw"])

    def test_delete_prefix_only_touches_the_literal_prefix(self) -> None:
        removed = redis_min.delete_prefix(
            "127.0.0.1", self.server.port, None, "trader-T-1:accounts:"
        )
        removed += redis_min.delete_prefix(
            "127.0.0.1", self.server.port, None, "trader-T-1:orders:"
        )
        removed += redis_min.delete_prefix(
            "127.0.0.1", self.server.port, None, "trader-T-1:stream:events.order."
        )
        self.assertEqual(removed, 3)
        self.assertEqual(
            sorted(self.server.keys),
            sorted(
                [
                    "trader-T-1:instruments:BTCUSDT",
                    "trader-T-1:stream:data.quotes.X",
                    "trader-T-10:accounts:x",
                    "weird*prefix:1",
                ]
            ),
        )

    def test_glob_characters_in_the_prefix_are_escaped(self) -> None:
        redis_min.delete_prefix("127.0.0.1", self.server.port, None, "weird*prefix:")
        scan = next(c for c in self.server.commands if c[0] == "SCAN")
        self.assertEqual(scan[scan.index("MATCH") + 1], "weird\\*prefix:*")

    def test_connection_failure_is_a_redis_error(self) -> None:
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()  # nothing listens on this port any more
        with self.assertRaises(redis_min.RedisError):
            redis_min.get_text("127.0.0.1", port, None, "k")


@unittest.skipUnless(POSIX, "signal semantics: run in the Linux container")
class TestSupervisorSettings(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name, "deploy")
        self.dir.mkdir()
        self.marker = Path(self.tmp.name, "marker")
        self.script = Path(self.tmp.name, "child.py")
        self.script.write_text(CHILD)
        old = supervisor.POLL_SECS
        supervisor.POLL_SECS = 0.05
        self.addCleanup(setattr, supervisor, "POLL_SECS", old)
        self.status = Path(self.tmp.name, "child.json")
        self.account = Path(self.tmp.name, "account.json")

    def make(self, *, publish: bool = False) -> supervisor.Supervisor:
        return supervisor.Supervisor(
            [sys.executable, str(self.script), "ok", str(self.marker)],
            str(self.dir),
            env={
                **os.environ,
                "NODE_CHILD_STATUS_FILE": str(self.status),
                "NODE_ACCOUNT_STATUS_FILE": str(self.account),
            },
            publish=publish,
        )

    def starts(self) -> int:
        try:
            return self.marker.read_text().count("start")
        except OSError:
            return 0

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

    def write_settings(self, **changes: Any) -> None:
        doc = runtime_settings.read_settings(self.dir)
        base = doc[0] if doc else runtime_doc("demo")
        for key, value in changes.items():
            if key == "paper":
                base["paper"].update(value)
            elif key == "revision":
                base["key_revisions"].update(value)
            else:
                base[key] = value
        runtime_settings.write_settings(self.dir, base)

    def test_mode_change_restarts_the_node_but_a_leverage_edit_does_not(self) -> None:
        self.write_settings()
        sup = self.make()
        thread = self.run_in_thread(sup)
        self.wait_for(lambda: self.starts() == 1)
        self.write_settings(paper={"leverage": 7, "starting_balance": 777.0})
        time.sleep(0.4)
        self.assertEqual(self.starts(), 1)
        self.write_settings(mode="testnet")
        self.wait_for(lambda: self.starts() == 2)
        self.assertEqual(sup.last_restart_reason, "platform settings changed")
        self.write_settings(revision={"mainnet": 4})  # the other environment's keys
        time.sleep(0.4)
        self.assertEqual(self.starts(), 2)
        self.write_settings(revision={"testnet": 1})
        self.wait_for(lambda: self.starts() == 3)
        sup.terminating = True
        thread.join(10)

    def test_a_paper_reset_restarts_the_node(self) -> None:
        self.write_settings()
        sup = self.make()
        thread = self.run_in_thread(sup)
        self.wait_for(lambda: self.starts() == 1)
        self.write_settings(paper={"epoch": "f" * 12})
        self.wait_for(lambda: self.starts() == 2)
        sup.terminating = True
        thread.join(10)

    def test_a_settings_change_never_arms_a_cold_start_manifest(self) -> None:
        self.write_settings(mode="mainnet")
        manifest.write_manifest(
            self.dir, make_manifest(environment="mainnet", mainnet_confirmed=True)
        )  # present BEFORE the supervisor starts
        sup = self.make()
        thread = self.run_in_thread(sup)
        self.wait_for(lambda: self.starts() == 1)
        self.write_settings(mode="testnet")
        self.wait_for(lambda: self.starts() == 2)
        self.assertIsNone(sup.armed_fp)
        self.assertIn("armed=\n", self.marker.read_text().split("start")[-1] + "\n")
        sup.terminating = True
        thread.join(10)

    def test_paper_state_is_persisted_for_the_current_epoch_only(self) -> None:
        self.write_settings()
        epoch = runtime_doc()["paper"]["epoch"]
        report = paper_state.build_account_report(
            account_id="BYBIT-PAPER-001",
            balances=[{"currency": "USDT", "total": "10000", "free": "10000", "locked": "0"}],
            positions=[],
            paper=True,
            epoch=epoch,
            currency="USDT",
            now=time.time(),
        )
        sup = self.make(publish=True)
        written: list[tuple[str, str]] = []
        with mock.patch.object(
            redis_min, "set_persistent", lambda h, p, pw, key, value: written.append((key, value))
        ):
            node_status.write_account_status(report, str(self.account))
            sup.persist_paper_state()
            self.assertEqual(len(written), 1)
            self.assertEqual(written[0][0], "trader-TRADER-001:platform:paper_account")
            self.assertEqual(json.loads(written[0][1])["epoch"], epoch)
            sup.persist_paper_state()  # unchanged report: not written again
            self.assertEqual(len(written), 1)
            node_status.write_account_status(
                {**report, "epoch": "old-epoch-1", "updated_at": time.time() + 5}, str(self.account)
            )
            sup.persist_paper_state()  # a different (old) epoch: ignored
            self.assertEqual(len(written), 1)

    def test_child_gets_an_allowlisted_environment_and_the_secrets_through_a_pipe(self) -> None:
        secret_file = Path(self.tmp.name, "master_key")
        secret_file.write_text(MASTER + "\n")
        env_dump = Path(self.tmp.name, "child_env.json")
        script = Path(self.tmp.name, "dump.py")
        script.write_text(
            "import json, os, sys\n"
            "fd = int(os.environ['NODE_SECRETS_FD'])\n"
            "secrets = json.loads(os.fdopen(fd, 'rb').read())\n"
            f"open({str(env_dump)!r}, 'w').write(json.dumps({{'env': dict(os.environ), 'secrets': secrets}}))\n"
        )
        sup = supervisor.Supervisor(
            [sys.executable, str(script)],
            str(self.dir),
            env={
                "PATH": os.environ.get("PATH", ""),
                "TRADER_ID": "TRADER-001",
                "REDIS_PASSWORD": "redis-pw-value",
                "PLATFORM_PASSWORD": "platform-password-value",
                "PLATFORM_SECRET_KEY": "cookie-key-value",
                "PLATFORM_SECRETS_KEY": "env-master-should-not-be-used",
                "PLATFORM_SECRETS_KEY_FILE": str(secret_file),
                "BYBIT_TESTNET_API_KEY": "ENVFALLBACKkey1234",
                "BYBIT_TESTNET_API_SECRET": "ENVFALLBACKsecret1234",
                "LOG_LEVEL": "INFO",
                "NODE_CHILD_STATUS_FILE": str(self.status),
                "NODE_ACCOUNT_STATUS_FILE": str(self.account),
            },
            publish=False,
        )
        sup.start_child()
        assert sup.child is not None
        sup.child.wait(10)
        dumped = json.loads(env_dump.read_text())
        child_env, pipe = dumped["env"], dumped["secrets"]
        for secret_name in (
            "PLATFORM_PASSWORD", "PLATFORM_SECRET_KEY", "PLATFORM_SECRETS_KEY",
            "REDIS_PASSWORD", "BYBIT_TESTNET_API_KEY", "BYBIT_TESTNET_API_SECRET",
        ):  # fmt: skip
            self.assertNotIn(secret_name, child_env)
        self.assertEqual((child_env["TRADER_ID"], child_env["LOG_LEVEL"]), ("TRADER-001", "INFO"))
        self.assertEqual(
            pipe["PLATFORM_SECRETS_KEY"], MASTER
        )  # from the secret FILE, not the env var
        self.assertEqual(pipe["REDIS_PASSWORD"], "redis-pw-value")
        self.assertEqual(pipe["BYBIT_TESTNET_API_KEY"], "ENVFALLBACKkey1234")
        self.assertNotIn("PLATFORM_PASSWORD", pipe)

    def test_status_document_carries_the_account_section(self) -> None:
        self.write_settings()
        sup = self.make()
        node_status.write_account_status(
            {"paper": True, "updated_at": time.time(), "equity": "1"}, str(self.account)
        )
        sup.start_child()
        # start_child clears the previous child's account file
        self.addCleanup(sup.stop_child)
        self.assertIsNone(sup.status_document()["account"])
        node_status.write_account_status(
            {"paper": True, "updated_at": time.time() - 100, "equity": "1"}, str(self.account)
        )
        self.assertTrue(sup.status_document()["account"]["stale"])


if __name__ == "__main__":
    unittest.main()
