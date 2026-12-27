"""
Host-side tests (no Nautilus needed) of the multi-deployment engine (Patch 3.0): the per-deployment
manifest folder, the slot/strategy-id rules, the gate and the engine that keeps the running strategies
equal to the folder (with a fake host standing in for the node's Controller).

Run from the `node/` directory with `python -m unittest -v test_deployment_engine`.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

import deployment_engine as engine_mod
import strategy_state
from test_platform import make_manifest

import deployment
import manifest
import native_warmup
import settings
import volume_prewarm

BTC = "BTCUSDT-LINEAR.BYBIT"
ETH = "ETHUSDT-LINEAR.BYBIT"
SOL = "SOLUSDT-LINEAR.BYBIT"


def dep(n: int, instrument: str = BTC, **overrides: Any) -> dict[str, Any]:
    """
    A deploy manifest with a distinct id and creation time per `n`.
    """
    return make_manifest(
        deployment_id=f"{n:08d}-2222-3333-4444-555555555555",
        created_at=f"2026-11-06T00:00:{n:02d}Z",
        instrument_id=instrument,
        bar_type=f"{instrument}-1-MINUTE-LAST-EXTERNAL",
        **overrides,
    )


class FakeStrategy:
    """
    Remembers the thread it was created on; every call must come from that thread.
    """

    def __init__(self, owner: int) -> None:
        self.owner = owner
        self.threads: set[int] = {threading.get_ident()}

    def touch(self) -> None:
        self.threads.add(threading.get_ident())


class FakePrep:
    def __init__(self, ready: bool, label: str = "Fake pre-warm") -> None:
        self.ready = ready
        self.label = label
        self.finished = False

    def done(self) -> bool:
        return self.ready

    def finish(self) -> str:
        self.finished = True
        return "ok"


class FakeSaver:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True


class FakeHost:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.fail_build: set[str] = set()
        self.fail_start: set[str] = set()
        self.fail_stop: set[str] = set()
        self.reason: dict[str, str] = {}
        self.prep_ready = True
        self.refuse: dict[str, str] = {}
        self.failed_starts: dict[str, str] = {}
        self.published: list[tuple[list[dict[str, Any]], list[str], dict[str, Any] | None]] = []
        self.preps: dict[str, FakePrep] = {}
        self.strategies: dict[str, FakeStrategy] = {}

    def build(self, m: dict[str, Any]) -> tuple[Any, Any]:
        self.calls.append(("build", m["instrument_id"]))
        if m["instrument_id"] in self.fail_build:
            raise RuntimeError("module failed")
        strategy = FakeStrategy(0)
        self.strategies[m["deployment_id"]] = strategy
        return strategy, FakeSaver()

    def begin_prep(self, m: dict[str, Any], strategy: Any) -> list[Any]:
        self.calls.append(("prep", m["instrument_id"]))
        strategy.touch()
        prep = FakePrep(self.prep_ready)
        self.preps[m["deployment_id"]] = prep
        return [prep]

    def start(self, m: dict[str, Any], strategy: Any) -> str:
        self.calls.append(("start", m["instrument_id"]))
        strategy.touch()
        if m["instrument_id"] in self.fail_start:
            raise RuntimeError("claim refused")
        return "GraphStrategy-" + m["slot"]

    def stop(self, m: dict[str, Any], strategy_id: str, saver: Any) -> None:
        self.calls.append(("stop", strategy_id))
        if m["instrument_id"] in self.fail_stop:
            raise RuntimeError("remove failed")
        if saver is not None:
            saver.stop()

    def discard(self, strategy: Any) -> None:
        self.calls.append(("discard", None))

    def refusal_reason(self, m: dict[str, Any]) -> str | None:
        return self.refuse.get(m["instrument_id"])

    def start_failures(self) -> dict[str, str]:
        return self.failed_starts

    def node_change_reason(self, m: dict[str, Any]) -> str | None:
        return self.reason.get(m["instrument_id"])

    def risk_cap(self, m: dict[str, Any]) -> str:
        return engine_mod.RISK_CODE_ONLY

    def remember(self, instrument_id: str) -> None:
        self.calls.append(("remember", instrument_id))

    def publish(self, records: Any, armed: Any, restart: Any) -> None:
        self.published.append((records, armed, restart))

    def removed(self, m: dict[str, Any], replaced: bool) -> dict[str, Any]:
        return {"cleanup_cancels": 0}

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


def open_gate(m: dict[str, Any], armed: bool) -> tuple[str, str | None]:
    return settings.GATE_LOADED, None


class EngineCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.host = FakeHost()
        self.engine = engine_mod.Engine(self.dir, self.host, open_gate, min_readd_secs=0)

    def put(self, m: dict[str, Any]) -> str:
        return manifest.write_deployment(self.dir, m)

    def tick(self, times: int = 1) -> None:
        for _ in range(times):
            self.engine.tick()

    def state(self, n: int) -> str | None:
        item = self.engine.items.get(f"{n:08d}-2222-3333-4444-555555555555")
        return item.state if item else None


class TestSlotAndFolder(unittest.TestCase):
    def test_slot_is_deterministic_short_and_distinct(self) -> None:
        slots = {manifest.slot_for(i) for i in (BTC, ETH, SOL, "BTCUSDT-SPOT.BYBIT")}
        self.assertEqual(len(slots), 4)
        self.assertEqual(manifest.slot_for(BTC), manifest.slot_for(BTC))
        for slot in slots:
            self.assertEqual(len(slot), manifest.SLOT_LENGTH)
            self.assertTrue(slot.isalnum() and slot.upper() == slot)
        self.assertEqual(manifest.strategy_id_for_slot("ABCDE"), "GraphStrategy-ABCDE")

    def test_client_order_id_stays_within_bybits_36_characters(self) -> None:
        # O-YYYYMMDD-HHMMSS-<trader tag>-<slot>-<count>
        worst = f"O-20261106-123456-001-{manifest.slot_for(BTC)}-{10**8 - 1}"
        self.assertLessEqual(len(worst), 36)

    def test_manifest_carries_and_verifies_the_slot(self) -> None:
        good = manifest.validate_manifest(dep(1))
        self.assertEqual(good["slot"], manifest.slot_for(BTC))
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_manifest({**dep(1), "slot": "WRONG"})

    def test_write_read_remove_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sha = manifest.write_deployment(tmp, dep(1))
            entries = manifest.read_deployments(tmp)
            self.assertEqual([e.deployment_id for e in entries], [dep(1)["deployment_id"]])
            self.assertEqual(entries[0].sha, sha)
            self.assertIsNone(entries[0].error)
            self.assertTrue(manifest.remove_deployment(tmp, dep(1)["deployment_id"]))
            self.assertFalse(manifest.remove_deployment(tmp, dep(1)["deployment_id"]))
            self.assertEqual(manifest.read_deployments(tmp), [])

    def test_a_stop_manifest_is_not_published_per_deployment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(manifest.ManifestError):
            manifest.write_deployment(
                tmp, {"version": 1, "action": "stop", "deployment_id": "9" * 8 + "-x"}
            )

    def test_the_deployment_id_cannot_traverse_the_folder(self) -> None:
        with self.assertRaises(manifest.ManifestError):
            manifest.deployment_path("/x", "../../etc/passwd-aaaa")

    def test_broken_files_are_reported_not_raised(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest.write_deployment(tmp, dep(1))
            folder = manifest.active_dir(tmp)
            (folder / "22222222-2222-3333-4444-555555555555.json").write_text("garbage")
            tampered = dep(3)
            tampered["strategy"]["module_source"] += "# tampered"
            (folder / "33333333-2222-3333-4444-555555555555.json").write_text(json.dumps(tampered))
            (folder / "44444444-2222-3333-4444-555555555555.json").write_text(
                json.dumps(dep(9))  # another deployment id inside
            )
            (folder / "not-a-manifest.txt").write_text("x")
            (folder / ".11111111.json.tmp").write_text("x")
            entries = {e.deployment_id: e for e in manifest.read_deployments(tmp)}
            self.assertEqual(len(entries), 4)
            self.assertIsNone(entries[dep(1)["deployment_id"]].error)
            self.assertIn("not valid JSON", entries["22222222-2222-3333-4444-555555555555"].error)
            self.assertIn("SHA-256", entries["33333333-2222-3333-4444-555555555555"].error)
            self.assertIn(
                "differs from the file name", entries["44444444-2222-3333-4444-555555555555"].error
            )

    def test_legacy_active_json_is_read_as_a_deployment_and_migrated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sha = manifest.write_manifest(tmp, dep(1))
            entries = manifest.read_deployments(tmp)
            self.assertEqual(len(entries), 1)
            self.assertTrue(entries[0].legacy)
            note = manifest.migrate_legacy(tmp)
            self.assertIn("migrated", note or "")
            self.assertFalse(manifest.manifest_path(tmp).exists())
            self.assertTrue(Path(tmp, "active.json.migrated").exists())
            entries = manifest.read_deployments(tmp)
            self.assertEqual([e.legacy for e in entries], [False])
            self.assertEqual(
                entries[0].sha, sha
            )  # byte-identical: the fingerprint (arming) is kept
            self.assertIsNone(manifest.migrate_legacy(tmp))

    def test_a_legacy_stop_manifest_is_retired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest.write_manifest(
                tmp, {"version": 1, "action": "stop", "deployment_id": "99999999-aaaa"}
            )
            self.assertEqual(manifest.read_deployments(tmp), [])
            self.assertIn("retired", manifest.migrate_legacy(tmp) or "")

    def test_engine_setting(self) -> None:
        self.assertEqual(manifest.engine_mode({}), "single")
        self.assertEqual(manifest.engine_mode({"DEPLOYMENT_ENGINE": " MULTI "}), "multi")
        with self.assertRaises(manifest.ManifestError):
            manifest.engine_mode({"DEPLOYMENT_ENGINE": "both"})

    def test_fingerprint_changes_with_the_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(manifest.deployments_fingerprint(tmp))
            manifest.write_deployment(tmp, dep(1))
            first = manifest.deployments_fingerprint(tmp)
            manifest.write_deployment(tmp, dep(2, ETH))
            self.assertNotEqual(first, manifest.deployments_fingerprint(tmp))


class TestGate(unittest.TestCase):
    def gate(self, m: dict[str, Any], **kw: Any) -> tuple[str, str | None]:
        args: dict[str, Any] = {
            "environment": "demo",
            "credentials_present": False,
            "paper": True,
            "armed": False,
        }
        args.update(kw)
        return settings.gate_deployment(manifest.validate_manifest(m), **args)

    def test_paper_loads(self) -> None:
        self.assertEqual(self.gate(dep(1)), (settings.GATE_LOADED, None))

    def test_wrong_environment_is_an_error(self) -> None:
        state, note = self.gate(
            dep(1), environment="testnet", paper=False, credentials_present=True
        )
        self.assertEqual(state, settings.GATE_ERROR)
        self.assertIn("not loaded", note or "")

    def test_orders_without_keys_are_refused_but_dry_runs_are_not(self) -> None:
        kw = {"environment": "testnet", "paper": False, "credentials_present": False}
        m = dep(1, environment="testnet")
        self.assertEqual(self.gate(m, **kw)[0], settings.GATE_ERROR)
        self.assertEqual(self.gate({**m, "dry_run": True}, **kw)[0], settings.GATE_LOADED)

    def test_mainnet_orders_load_by_themselves_armed_or_not(self) -> None:
        # Patch D63: a cold start no longer pauses a mainnet deployment; `armed` changes nothing
        kw = {"environment": "mainnet", "paper": False, "credentials_present": True}
        live = dep(1, environment="mainnet", mainnet_confirmed=True)
        dry = dep(2, ETH, environment="mainnet", mainnet_confirmed=True, dry_run=True)
        self.assertEqual(self.gate(live, **kw)[0], settings.GATE_LOADED)
        self.assertEqual(self.gate(live, armed=True, **kw)[0], settings.GATE_LOADED)
        self.assertEqual(self.gate(live, armed=False, **kw)[0], settings.GATE_LOADED)
        self.assertEqual(self.gate(dry, **kw)[0], settings.GATE_LOADED)  # a dry run places nothing

    def test_legacy_env_mode_is_refused(self) -> None:
        self.assertEqual(self.gate(dep(1), platform_mode=False)[0], settings.GATE_ERROR)


class TestSettingsMulti(unittest.TestCase):
    def runtime(self, mode: str = "demo") -> dict[str, Any]:
        import runtime_settings

        doc = runtime_settings.default_settings("test")
        doc["mode"] = mode
        return doc

    def test_every_manifest_of_the_mode_adds_its_instrument_and_product(self) -> None:
        spot = dep(2, "BTCUSDT-SPOT.BYBIT")
        cfg = settings.load_settings(
            {"BYBIT_INSTRUMENTS": ETH, "BYBIT_PRODUCT_TYPES": "LINEAR"},
            runtime=self.runtime(),
            deployments=[
                manifest.validate_manifest(dep(1, SOL)),
                manifest.validate_manifest(spot),
            ],
        )
        self.assertEqual(cfg.engine, "multi")
        self.assertIn("SPOT", cfg.product_types)
        self.assertIn(SOL, cfg.instruments)  # paper: the deployed instruments are streamed
        self.assertIn("BTCUSDT-SPOT.BYBIT", cfg.instruments)
        self.assertEqual(len(cfg.deployments), 2)
        self.assertIsNone(cfg.deployment)
        self.assertFalse(cfg.orders_enabled)

    def test_manifests_of_another_mode_do_not_contribute(self) -> None:
        cfg = settings.load_settings(
            {},
            runtime=self.runtime("demo"),
            deployments=[manifest.validate_manifest(dep(1, environment="testnet"))],
        )
        self.assertEqual(cfg.deployments, ())

    def test_single_engine_is_unchanged(self) -> None:
        cfg = settings.load_settings({}, deployment=manifest.validate_manifest(dep(1)))
        self.assertEqual((cfg.engine, cfg.deployments), ("single", ()))
        self.assertEqual(len(cfg.all_deployments), 1)


class TestEngine(EngineCase):
    def test_add_runs_the_prestart_steps_in_order_then_starts(self) -> None:
        self.put(dep(1))
        self.tick()
        self.assertEqual(self.host.names(), ["build", "prep"])
        self.assertEqual(self.state(1), engine_mod.STATE_LOADING)
        self.tick()
        self.assertEqual(self.host.names(), ["build", "prep", "start", "remember"])
        self.assertEqual(self.state(1), engine_mod.STATE_LOADED)
        self.assertTrue(self.host.preps[dep(1)["deployment_id"]].finished)
        item = self.engine.items[dep(1)["deployment_id"]]
        self.assertTrue(item.saver.started)  # the D7 saver runs for the added strategy
        self.assertEqual(item.strategy_id, "GraphStrategy-" + manifest.slot_for(BTC))
        record = self.host.published[-1][0][0]
        self.assertEqual(record["state"], "loaded")
        self.assertEqual(record["nautilus_strategy_id"], item.strategy_id)
        self.assertEqual(record["source"], "runtime")

    def test_a_slow_preparation_does_not_block_other_deployments(self) -> None:
        self.host.prep_ready = False
        self.put(dep(1))
        self.tick()
        self.assertEqual(self.state(1), engine_mod.STATE_LOADING)
        self.host.prep_ready = True
        self.put(dep(2, ETH))
        self.tick(2)
        self.assertEqual(self.state(2), engine_mod.STATE_LOADED)
        self.assertEqual(self.state(1), engine_mod.STATE_LOADING)  # still waiting for its data
        self.host.preps[dep(1)["deployment_id"]].ready = True
        self.tick()
        self.assertEqual(self.state(1), engine_mod.STATE_LOADED)

    def test_each_strategy_gets_its_own_slot_id_and_state(self) -> None:
        self.put(dep(1))
        self.put(dep(2, ETH))
        self.tick(2)
        ids = {i.strategy_id for i in self.engine.items.values()}
        self.assertEqual(len(ids), 2)
        # D7: the persisted state is keyed by each deployment's own state id
        keys = {
            strategy_state.state_key(
                "TRADER-001", strategy_state.identity(i.manifest)["deployment_id"]
            )
            for i in self.engine.items.values()
        }
        self.assertEqual(len(keys), 2)

    def test_remove_stops_only_that_strategy(self) -> None:
        self.put(dep(1))
        self.put(dep(2, ETH))
        self.tick(2)
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        self.tick()
        stops = [c for c in self.host.calls if c[0] == "stop"]
        self.assertEqual(stops, [("stop", "GraphStrategy-" + manifest.slot_for(BTC))])
        self.assertIsNone(self.state(1))
        self.assertEqual(self.state(2), engine_mod.STATE_LOADED)
        self.assertIn(("remember", BTC), self.host.calls)
        self.assertEqual(
            [r["id"] for r in self.host.published[-1][0]], [dep(2, ETH)["deployment_id"]]
        )

    def test_replacement_removes_the_old_strategy_before_adding_the_new_one(self) -> None:
        self.put(dep(1))
        self.tick(2)
        # same coin, newer manifest naming the holder (flatten / resume), old file still there
        self.put(dep(2, replaces=dep(1)["deployment_id"]))
        self.tick()
        order = [c for c in self.host.calls if c[0] in ("stop", "build")]
        self.assertEqual([c[0] for c in order], ["build", "stop", "build"])
        self.assertEqual(self.state(2), engine_mod.STATE_LOADING)
        self.assertEqual(self.state(1), engine_mod.STATE_ERROR)  # the old file: superseded, listed
        self.assertIn("replaced by", self.engine.items[dep(1)["deployment_id"]].error or "")
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        self.tick(2)
        self.assertIsNone(self.state(1))
        self.assertEqual(self.state(2), engine_mod.STATE_LOADED)
        self.assertEqual([c[0] for c in self.host.calls].count("stop"), 1)

    def test_a_changed_manifest_under_the_same_id_is_removed_then_added(self) -> None:
        self.put(dep(1))
        self.tick(2)
        self.put(dep(1, risk={"max_order_notional": 100.0, "max_position_qty": 0.01}))
        self.tick(2)
        names = [c[0] for c in self.host.calls if c[0] in ("build", "stop", "start")]
        self.assertEqual(names, ["build", "start", "stop", "build", "start"])
        self.assertEqual(self.state(1), engine_mod.STATE_LOADED)

    def test_a_broken_manifest_is_isolated(self) -> None:
        folder = manifest.active_dir(self.dir)
        folder.mkdir()
        (folder / "22222222-2222-3333-4444-555555555555.json").write_text("garbage")
        self.put(dep(1))
        self.tick(2)
        self.assertEqual(self.state(1), engine_mod.STATE_LOADED)
        broken = self.engine.items["22222222-2222-3333-4444-555555555555"]
        self.assertEqual(broken.state, engine_mod.STATE_ERROR)
        self.assertIn("not valid JSON", broken.error or "")
        # fixing the file (another content) loads it; removing it forgets it
        self.put(dep(2, ETH))
        (folder / "22222222-2222-3333-4444-555555555555.json").unlink()
        self.tick()
        self.assertNotIn("22222222-2222-3333-4444-555555555555", self.engine.items)

    def test_a_strategy_that_fails_to_load_does_not_stop_the_others(self) -> None:
        self.host.fail_build = {BTC}
        self.put(dep(1))
        self.put(dep(2, ETH))
        self.tick(2)
        self.assertEqual(self.state(1), engine_mod.STATE_ERROR)
        self.assertIn("failed to load", self.engine.items[dep(1)["deployment_id"]].error or "")
        self.assertEqual(self.state(2), engine_mod.STATE_LOADED)

    def test_a_failed_start_is_rolled_back_and_marked(self) -> None:
        self.host.fail_start = {BTC}
        self.put(dep(1))
        self.put(dep(2, ETH))
        self.tick(2)
        self.assertEqual(self.state(1), engine_mod.STATE_ERROR)
        self.assertIn("claim refused", self.engine.items[dep(1)["deployment_id"]].error or "")
        self.assertIn(("discard", None), self.host.calls)
        self.assertEqual(self.state(2), engine_mod.STATE_LOADED)
        self.assertNotIn(("remember", BTC), self.host.calls)
        # the broken deployment is never retried in a loop
        before = len(self.host.calls)
        self.tick(3)
        self.assertEqual(len(self.host.calls), before)

    def test_a_failed_removal_is_reported_and_never_retried(self) -> None:
        self.put(dep(1))
        self.tick(2)
        self.host.fail_stop = {BTC}
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        self.tick(3)
        item = self.engine.items[dep(1)["deployment_id"]]
        self.assertEqual(item.state, engine_mod.STATE_ERROR)
        self.assertIn("stop failed", item.error or "")
        self.assertEqual([c[0] for c in self.host.calls].count("stop"), 1)
        # a new deployment on the same coin is refused with a clear message
        self.put(dep(2))
        self.tick()
        self.assertIn("still held", self.engine.items[dep(2)["deployment_id"]].error or "")

    def test_a_running_strategy_survives_its_manifest_turning_unreadable(self) -> None:
        self.put(dep(1))
        self.tick(2)
        path = manifest.deployment_path(self.dir, dep(1)["deployment_id"])
        path.write_text("{ not json")
        os.utime(path, ns=(1, 1))
        self.tick()
        item = self.engine.items[dep(1)["deployment_id"]]
        self.assertEqual(item.state, engine_mod.STATE_LOADED)
        self.assertIn("keeps running", item.warning or "")
        self.assertNotIn("stop", self.host.names())
        path.unlink()
        self.tick()
        self.assertIn("stop", self.host.names())

    def test_runtime_manifests_are_armed_and_the_gate_sees_that(self) -> None:
        seen: list[bool] = []

        def gate(m: dict[str, Any], armed: bool) -> tuple[str, str | None]:
            seen.append(armed)
            return settings.GATE_LOADED, None

        engine = engine_mod.Engine(self.dir, self.host, gate)
        sha = self.put(dep(1))
        engine.tick()
        self.assertEqual(seen, [True])
        self.assertIn(sha, self.host.published[-1][1])  # handed to the supervisor for a restart

    def test_a_paused_gate_holds_the_deployment_back(self) -> None:
        engine = engine_mod.Engine(
            self.dir, self.host, lambda m, armed: (settings.GATE_PAUSED, "paused")
        )
        self.put(dep(1))
        engine.tick(), engine.tick()
        self.assertEqual(self.host.names(), [])
        self.assertEqual(engine.items[dep(1)["deployment_id"]].state, engine_mod.STATE_PAUSED)

    def test_startup_deployments_are_adopted_not_rebuilt_and_removable(self) -> None:
        self.put(dep(1))
        self.put(dep(2, ETH, environment="mainnet", mainnet_confirmed=True))
        entries = {e.deployment_id: e for e in manifest.read_deployments(self.dir)}
        saver = FakeSaver()
        self.engine.adopt(
            entries[dep(1)["deployment_id"]],
            engine_mod.STATE_LOADED,
            None,
            strategy=object(),
            strategy_id="GraphStrategy-X",
            saver=saver,
        )
        self.engine.adopt(
            entries[dep(2, ETH)["deployment_id"]],
            engine_mod.STATE_PAUSED,
            "paused after a restart",
        )
        self.tick(2)
        self.assertEqual(self.host.names(), [])  # nothing rebuilt
        self.assertEqual(self.state(2), engine_mod.STATE_PAUSED)
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        self.tick()
        self.assertIn(("stop", "GraphStrategy-X"), self.host.calls)
        self.assertTrue(saver.stopped)

    def test_resume_replaces_a_paused_deployment_and_loads_it(self) -> None:
        paused = dep(1, environment="mainnet", mainnet_confirmed=True)
        self.put(paused)
        entry = manifest.read_deployments(self.dir)[0]
        self.engine.adopt(entry, engine_mod.STATE_PAUSED, "paused after a restart")
        self.put(  # the resume manifest
            dep(
                2,
                environment="mainnet",
                mainnet_confirmed=True,
                replaces=paused["deployment_id"],
            )
        )
        manifest.remove_deployment(self.dir, paused["deployment_id"])
        self.tick(2)
        self.assertIsNone(self.state(1))
        self.assertEqual(self.state(2), engine_mod.STATE_LOADED)

    def test_a_deployment_the_node_cannot_host_asks_for_a_restart_once(self) -> None:
        self.host.reason = {SOL: "the SPOT product type is not loaded"}
        sha = self.put(dep(1, SOL))
        self.tick(3)
        self.assertEqual(self.state(1), engine_mod.STATE_NEEDS_RESTART)
        self.assertEqual(self.host.names(), [])
        request = self.host.published[-1][2]
        self.assertEqual(request["manifests"], [sha])
        self.tick(2)
        self.assertEqual(self.engine.restart["manifests"], [sha])

    def test_the_limit_never_displaces_a_running_deployment(self) -> None:
        engine = engine_mod.Engine(self.dir, self.host, open_gate, max_active=2)
        for n, instrument in ((1, BTC), (2, ETH), (3, SOL)):
            self.put(dep(n, instrument))
        engine.tick(), engine.tick()
        running = [i.deployment_id[:8] for i in engine.items.values() if i.state == "loaded"]
        self.assertEqual(sorted(running), ["00000001", "00000002"])
        self.assertIn("more than 2", engine.items[dep(3, SOL)["deployment_id"]].error or "")

    def test_slot_conflicts_at_start_keep_the_oldest_unless_a_manifest_replaces_it(self) -> None:
        def entries(*docs: dict[str, Any]) -> list[manifest.DeploymentFile]:
            return [
                manifest.DeploymentFile(
                    m["deployment_id"], Path("x"), "s", manifest.validate_manifest(m)
                )
                for m in docs
            ]

        wanted, losers = engine_mod.resolve_entries(entries(dep(1), dep(2), dep(3, ETH)), 20)
        self.assertEqual(sorted(k[:8] for k in wanted), ["00000001", "00000003"])
        self.assertIn("already used by deployment 00000001", losers[dep(2)["deployment_id"]])
        wanted, losers = engine_mod.resolve_entries(
            entries(dep(1), dep(2, replaces=dep(1)["deployment_id"])), 20
        )
        self.assertEqual(sorted(k[:8] for k in wanted), ["00000002"])
        self.assertIn("replaced by", losers[dep(1)["deployment_id"]])

    def test_a_conflicting_deploy_is_refused_and_the_holder_keeps_running(self) -> None:
        self.put(dep(1))
        self.tick(2)
        self.put(dep(2))  # newer, same coin, does not name the holder
        self.tick(3)
        holder = self.engine.items[dep(1)["deployment_id"]]
        self.assertEqual(holder.state, engine_mod.STATE_LOADED)
        refused = self.engine.items[dep(2)["deployment_id"]]
        self.assertEqual(refused.state, engine_mod.STATE_ERROR)
        self.assertIn("is already used by deployment 00000001", refused.error or "")
        self.assertIn("one deployment only", refused.error or "")
        self.assertNotIn("stop", self.host.names())
        # the refusal is final: removing the holder later does not start the refused file
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        self.tick(3)
        self.assertEqual(self.state(2), engine_mod.STATE_ERROR)
        self.assertEqual([c[0] for c in self.host.calls].count("start"), 1)

    def test_a_replaces_naming_another_deployment_does_not_take_the_slot(self) -> None:
        self.put(dep(1))
        self.tick(2)
        self.put(dep(2, replaces="99999999-2222-3333-4444-555555555555"))
        self.tick(2)
        self.assertEqual(self.state(1), engine_mod.STATE_LOADED)
        self.assertEqual(self.state(2), engine_mod.STATE_ERROR)

    def test_a_refused_foreign_position_is_an_error_not_a_restart(self) -> None:
        self.host.refuse = {BTC: f"{BTC} has an open position owned by EXTERNAL: close it"}
        self.put(dep(1))
        self.tick(2)
        self.assertEqual(self.state(1), engine_mod.STATE_ERROR)
        self.assertIn("EXTERNAL", self.engine.items[dep(1)["deployment_id"]].error or "")
        self.assertIsNone(self.engine.restart)
        self.assertEqual(self.host.names(), [])

    def test_a_startup_deployment_that_did_not_start_is_removed_and_reported(self) -> None:
        self.put(dep(1))
        self.put(dep(2, ETH))
        entries = {e.deployment_id: e for e in manifest.read_deployments(self.dir)}
        for n, instrument in ((1, BTC), (2, ETH)):
            self.engine.adopt(
                entries[dep(n, instrument)["deployment_id"]],
                engine_mod.STATE_LOADED,
                None,
                strategy=object(),
                strategy_id="GraphStrategy-" + manifest.slot_for(instrument),
                saver=FakeSaver(),
            )
        bad = "GraphStrategy-" + manifest.slot_for(BTC)
        self.host.failed_starts[bad] = "has an open position owned by GraphStrategy-001"
        self.tick()
        self.assertEqual(self.state(1), engine_mod.STATE_ERROR)
        self.assertIn("GraphStrategy-001", self.engine.items[dep(1)["deployment_id"]].error or "")
        self.assertEqual(self.state(2), engine_mod.STATE_LOADED)
        self.assertEqual([c for c in self.host.calls if c[0] == "stop"], [("stop", bad)])
        self.assertEqual(self.host.failed_starts, {})  # handled once; a later add is not hit by it

    def test_a_slot_is_not_restarted_within_a_second_of_its_removal(self) -> None:
        now = [100.0]
        engine = engine_mod.Engine(self.dir, self.host, open_gate, mono=lambda: now[0])
        self.put(dep(1))
        engine.tick(), engine.tick()
        manifest.remove_deployment(self.dir, dep(1)["deployment_id"])
        engine.tick()
        self.put(dep(2))
        now[0] += 0.5
        engine.tick()
        self.assertNotIn(dep(2)["deployment_id"], engine.items)  # too early: ids would repeat
        now[0] += 0.7
        engine.tick(), engine.tick()
        self.assertEqual(engine.items[dep(2)["deployment_id"]].state, engine_mod.STATE_LOADED)

    def test_a_changed_file_discards_a_deployment_still_preparing(self) -> None:
        self.host.prep_ready = False
        self.put(dep(1))
        self.tick()
        self.assertEqual(self.state(1), engine_mod.STATE_LOADING)
        path = manifest.deployment_path(self.dir, dep(1)["deployment_id"])
        path.write_text("{ broken")
        os.utime(path, ns=(5, 5))
        self.tick()
        self.assertIn(("discard", None), self.host.calls)
        self.assertEqual(self.state(1), engine_mod.STATE_ERROR)

    def test_a_legacy_active_json_is_run_as_a_deployment(self) -> None:
        manifest.write_manifest(self.dir, dep(1))
        self.tick(2)
        self.assertEqual(self.state(1), engine_mod.STATE_LOADED)

    def test_a_host_failure_inside_a_tick_never_escapes(self) -> None:
        class Boom(FakeHost):
            def publish(self, *a: Any) -> None:
                raise RuntimeError("status file unavailable")

        engine = engine_mod.Engine(self.dir, Boom(), open_gate)
        self.put(dep(1))
        engine.tick()
        engine.tick()  # still alive; the publish is retried
        self.assertEqual(engine.items[dep(1)["deployment_id"]].state, engine_mod.STATE_LOADED)


class TestNothingTouchesAStrategyOffTheLoopThread(EngineCase):
    def test_engine_calls_come_from_the_ticking_thread_only(self) -> None:
        self.put(dep(1))
        done = threading.Event()

        def run() -> None:
            for _ in range(3):
                self.engine.tick()
            done.set()

        thread = threading.Thread(target=run)
        thread.start()
        thread.join(5)
        self.assertTrue(done.is_set())
        # the strategy was created on the ticking thread and every later call came from it too
        strategy = self.host.strategies[dep(1)["deployment_id"]]
        self.assertEqual(len(strategy.threads), 1)

    def test_warmup_workers_never_touch_the_strategy(self) -> None:
        class Spy:
            def __init__(self) -> None:
                self.main = threading.get_ident()
                self.threads: list[int] = []
                self.payload: dict[str, Any] | None = None

            def vol_plan(self, now_ns: int) -> dict[str, Any]:
                self.threads.append(threading.get_ident())
                return {"unit_ns": 1}

            def vol_set(self, payload: dict[str, Any]) -> None:
                self.threads.append(threading.get_ident())
                self.payload = payload

            native_plan = vol_plan
            native_set = vol_set

        spy = Spy()
        worker_threads: list[int] = []

        def build(plan: Any, instrument: str, **kw: Any) -> tuple[dict[str, Any], str]:
            worker_threads.append(threading.get_ident())
            return {"klines": []}, "built"

        original = (volume_prewarm.build_payload, native_warmup.build_payload)
        volume_prewarm.build_payload = build  # type: ignore[assignment]
        native_warmup.build_payload = build  # type: ignore[assignment]
        self.addCleanup(
            lambda: (
                setattr(volume_prewarm, "build_payload", original[0]),
                setattr(native_warmup, "build_payload", original[1]),
            )
        )
        pending = [
            volume_prewarm.begin(spy, environment_ok=True, instrument_id=BTC),
            native_warmup.begin(spy, environment_ok=True, instrument_id=BTC),
        ]
        self.assertTrue(all(not isinstance(p, str) for p in pending))
        for p in pending:
            p.wait()
            self.assertTrue(p.done())
            self.assertEqual(p.finish(), "built")
        self.assertEqual(set(spy.threads), {spy.main})  # plan and set on the owning thread
        self.assertTrue(worker_threads and spy.main not in worker_threads)  # fetch elsewhere

    def test_begin_returns_an_outcome_for_nothing_to_do_or_untrusted_environments(self) -> None:
        self.assertIn(
            "no volume blocks",
            volume_prewarm.begin(object(), environment_ok=True, instrument_id=BTC),
        )  # type: ignore[arg-type]

        class S:
            def vol_plan(self, now_ns: int) -> dict[str, Any]:
                return {}

            def vol_set(self, payload: Any) -> None:  # pragma: no cover
                raise AssertionError

        out = volume_prewarm.begin(S(), environment_ok=False, instrument_id=BTC)
        self.assertIsInstance(out, str)
        self.assertIn("skipped", out)


class TestStateAndCleanupPerStrategy(unittest.TestCase):
    def test_strategy_state_is_keyed_by_each_deployments_state_id(self) -> None:
        a, b = manifest.validate_manifest(dep(1)), manifest.validate_manifest(dep(2, ETH))
        store: dict[str, str] = {}
        savers = []
        for m in (a, b):
            persist = strategy_state.StatePersistence(
                m,
                "TRADER-001",
                read=store.get,
                write=lambda k, v: store.__setitem__(k, v),
            )

            class Strat:
                def __init__(self, tag: str) -> None:
                    self.tag = tag

                def export_state(self) -> dict[str, Any]:
                    return {"v": 1, "ts": 1, "blocks": {"n": {"tag": self.tag}}}

                def import_state(self, state: Any) -> bool:
                    return True

            persist.restore(Strat(m["instrument_id"]))
            savers.append(persist)
        for s in savers:
            s.save()
        self.assertEqual(len(store), 2)
        self.assertEqual(len({k for k in store}), 2)
        self.assertIn(a["deployment_id"], next(iter(store)))

    def test_cleanup_memory_remembers_every_deployments_instrument(self) -> None:
        import startup_cleanup

        merged = startup_cleanup.merge([BTC, ETH, SOL], ["XRPUSDT-LINEAR.BYBIT"], cap=24)
        self.assertEqual(merged, [BTC, ETH, SOL, "XRPUSDT-LINEAR.BYBIT"])
        # the single engine's cap of 4 is unchanged
        self.assertEqual(len(startup_cleanup.merge([BTC, ETH, SOL], ["A-B", "C-D"])), 4)
        store: dict[str, str] = {}
        memory = startup_cleanup.Memory(
            "T-1", "paper", read=store.get, write=lambda k, v: store.__setitem__(k, v), cap=24
        )
        done = memory.completion([BTC, ETH], [SOL])
        done({SOL})  # SOL was checked: forgotten; the current ones stay
        self.assertEqual(memory.load(), [BTC, ETH])


class TestStrategyOptions(unittest.TestCase):
    def test_slot_option_only_in_the_multi_engine(self) -> None:
        m = manifest.validate_manifest(dep(1))
        self.assertNotIn("slot", deployment.strategy_options(m))
        self.assertEqual(
            deployment.strategy_options(m, use_slot=True)["slot"], manifest.slot_for(BTC)
        )

    def test_old_compiled_modules_are_refused_in_the_multi_engine(self) -> None:
        old = dep(1)
        source = (
            "COMPILER_VERSION = 23\nGRAPH_SHA256 = 'g' * 64\n"
            "def create_strategy(instrument_id, bar_type, options):\n    return options\n"
        )
        old["strategy"]["module_source"] = source
        old["strategy"]["module_sha256"] = manifest.sha256_text(source)
        m = manifest.validate_manifest(old)
        self.assertEqual(deployment.create_strategy(m), {**deployment.strategy_options(m)})
        with self.assertRaises(deployment.DeploymentError) as ctx:
            deployment.create_strategy(m, use_slot=True)
        self.assertIn("recompile", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
