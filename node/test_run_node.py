"""
Tests of the platform-mode parts of `run_node.py` that need the NautilusTrader image (they are
skipped on a host without Nautilus): the paper sandbox configuration, store credential loading, the
safe fallbacks for unusable platform settings, the Redis cache-scope purge and the environment
scrubbing. No network, no exchange: Redis is a tiny fake server, keys are obviously fake.

Run in the node image (never inside the live node container):
`docker run --rm -v "$PWD/node:/app:ro" -w /app ghcr.io/alertx1978/zevs-node:1.0.0 python -m unittest test_run_node`

"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from test_deployment_controller import probe_manifest
from test_deployment_engine import BTC, ETH, SOL, dep
from test_runtime import FAKE_KEY, FAKE_SECRET, MASTER, FakeRedisServer, creds, runtime_doc

import manifest
import runtime_settings
import secretstore
import settings

HAVE_NAUTILUS = importlib.util.find_spec("nautilus_trader") is not None
if HAVE_NAUTILUS:
    import deployment_controller
    import isolation
    import run_node

    import deployment as platform_deployment


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestRunNodePlatformMode(unittest.TestCase):
    def cfg(self, mode: str = "demo", **kw: object) -> settings.Settings:
        return settings.load_settings({}, runtime=runtime_doc(mode, **kw))

    def test_paper_sandbox_config(self) -> None:
        cfg = self.cfg("demo", starting_balance=2500.0, leverage=3)
        cfg = replace(cfg, paper_starting_balance=1234.5)
        sandbox = run_node.build_sandbox_config(cfg)
        self.assertEqual(str(sandbox.venue), "BYBIT")
        self.assertEqual(str(sandbox.account_id), "BYBIT-PAPER-001")
        self.assertEqual([str(b) for b in sandbox.starting_balances], ["1234.50000000 USDT"])
        self.assertEqual(int(sandbox.default_leverage), 3)
        self.assertFalse(sandbox.bar_execution)
        self.assertFalse(sandbox.trade_execution)

    def test_blown_account_can_start_empty(self) -> None:
        sandbox = run_node.build_sandbox_config(replace(self.cfg(), paper_starting_balance=0.0))
        self.assertEqual([str(b) for b in sandbox.starting_balances], ["0.00000000 USDT"])

    def test_store_credentials_roundtrip_and_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = secretstore.SecretStore(
                Path(tmp, secretstore.EXCHANGE_FILE),
                [MASTER],
                secretstore.PURPOSE_EXCHANGE,
                writable=True,
            )
            store.put("testnet", {"api_key": FAKE_KEY, "api_secret": FAKE_SECRET})
            env = {"PLATFORM_SECRETS_KEY": MASTER, "PLATFORM_SECRETS_DIR": tmp}
            store.put("mainnet", {"api_key": FAKE_KEY + "M", "api_secret": FAKE_SECRET + "M"})
            pairs, presence, problem = run_node.load_store_credentials(env, "testnet")
            self.assertIsNone(problem)
            self.assertEqual(pairs["testnet"].api_key, FAKE_KEY)
            self.assertNotIn(FAKE_SECRET, repr(pairs))
            # only the ACTIVE environment's pair is kept; the other one is just reported as present
            self.assertEqual(sorted(pairs), ["testnet"])
            self.assertEqual(presence, {"testnet": True, "mainnet": True})
            paper_pairs, paper_presence, _ = run_node.load_store_credentials(env, "demo")
            self.assertEqual((paper_pairs, paper_presence["mainnet"]), ({}, True))
            wrong = {**env, "PLATFORM_SECRETS_KEY": secretstore.generate_master_key()}
            pairs, _, problem = run_node.load_store_credentials(wrong, "testnet")
            self.assertEqual(pairs, {})
            self.assertIn("cannot be decrypted", problem or "")
            self.assertNotIn(FAKE_KEY, problem or "")
            pairs, _, problem = run_node.load_store_credentials(
                {"PLATFORM_SECRETS_DIR": tmp}, "testnet"
            )
            self.assertEqual(pairs, {})
            self.assertIn("PLATFORM_SECRETS_KEY", problem or "")

    def test_unusable_platform_settings_fall_back_to_paper_never_to_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(run_node.read_runtime(tmp), (None, None))  # absent: legacy
            Path(tmp, runtime_settings.SETTINGS_FILE).write_text("{broken")
            runtime, note = run_node.read_runtime(tmp)
            assert runtime is not None
            self.assertEqual(runtime["mode"], "demo")
            self.assertIn("unusable", note or "")
            Path(tmp, runtime_settings.SETTINGS_FILE).write_text(
                json.dumps({"version": 1, "mode": "mainnet"})
            )
            runtime, note = run_node.read_runtime(tmp)
            assert runtime is not None
            self.assertEqual(runtime["mode"], "demo")  # an invalid mainnet document is NOT mainnet

    def test_platform_mode_from_env_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime_settings.write_settings(tmp, runtime_settings.default_settings("a" * 12))
            old = os.environ.get("PLATFORM_MODE_FROM_ENV")
            os.environ["PLATFORM_MODE_FROM_ENV"] = "true"
            try:
                self.assertEqual(run_node.read_runtime(tmp), (None, None))
                os.environ["PLATFORM_MODE_FROM_ENV"] = "perhaps"
                runtime, note = run_node.read_runtime(tmp)
                assert runtime is not None
                self.assertEqual(runtime["mode"], "demo")
                self.assertIn("not a boolean", note or "")
            finally:
                if old is None:
                    os.environ.pop("PLATFORM_MODE_FROM_ENV", None)
                else:
                    os.environ["PLATFORM_MODE_FROM_ENV"] = old

    def test_scrub_removes_credentials_and_the_master_key(self) -> None:
        names = (*settings.ALL_CREDENTIAL_VARS, *run_node.SCRUBBED_ENV)
        saved = {n: os.environ.get(n) for n in names}
        try:
            for name in names:
                os.environ[name] = "x"
            run_node.scrub_credential_env()
            self.assertEqual([n for n in names if n in os.environ], [])
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_secrets_arrive_through_the_pipe_not_the_environment(self) -> None:
        read_fd, write_fd = os.pipe()
        os.write(
            write_fd, json.dumps({"PLATFORM_SECRETS_KEY": MASTER, "REDIS_PASSWORD": "pw"}).encode()
        )
        os.close(write_fd)
        environ = {"NODE_SECRETS_FD": str(read_fd), "TRADER_ID": "TRADER-001"}
        os.environ["NODE_SECRETS_FD"] = str(read_fd)
        self.assertEqual(
            run_node.read_secret_env(environ),
            {"PLATFORM_SECRETS_KEY": MASTER, "REDIS_PASSWORD": "pw"},
        )
        self.assertNotIn("NODE_SECRETS_FD", os.environ)
        self.assertEqual(run_node.read_secret_env({}), {})
        self.assertEqual(run_node.read_secret_env({"NODE_SECRETS_FD": "999999"}), {})

    def test_cache_scope_names(self) -> None:
        self.assertEqual(run_node.cache_scope(self.cfg("demo")), "paper")
        self.assertEqual(
            run_node.cache_scope(
                settings.load_settings(
                    {}, runtime=runtime_doc("testnet"), stored_credentials=creds()
                )
            ),
            "testnet",
        )
        self.assertEqual(
            run_node.cache_scope(settings.load_settings({"BYBIT_ENVIRONMENT": "testnet"})),
            "testnet",  # legacy and platform testnet share one scope: no purge when migrating
        )
        self.assertEqual(
            run_node.cache_scope(settings.load_settings({"BYBIT_ENVIRONMENT": "demo"})),
            "bybit-demo",
        )

    def test_child_status_has_labels_but_no_key_material(self) -> None:
        cfg = settings.load_settings(
            {"PLATFORM_DEPLOY_DIR": "/x"},
            runtime=runtime_doc("testnet"),
            stored_credentials=creds(),
        )
        status = run_node.child_status(cfg, None, "running", 1.0)
        text = json.dumps(status)
        self.assertNotIn(FAKE_KEY, text)
        self.assertNotIn(FAKE_SECRET, text)
        self.assertEqual(status["key_sources"], {"testnet": "store", "mainnet": None})
        self.assertEqual(status["key_pairs"], {"testnet": True, "mainnet": False})
        self.assertFalse(status["paper"])
        self.assertEqual(status["trading_epoch"], "testnet")
        self.assertTrue(status["engine_version"])
        paper = run_node.child_status(self.cfg(), None, "running", 1.0)
        self.assertTrue(paper["paper"])
        self.assertEqual(paper["paper_info"]["account_id"], "BYBIT-PAPER-001")


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestRefusedStartStatus(unittest.TestCase):
    """
    Patch D19: what the single engine publishes after its strategy refused to start.
    """

    REASON = (
        "BTCUSDT-LINEAR.BYBIT is not in the node's instrument cache (unknown or delisted symbol)"
    )

    def cfg_and_manifest(self) -> tuple[settings.Settings, dict]:
        doc = manifest.validate_manifest(dep(1, BTC, dry_run=False))
        return settings.load_settings({}, deployment=doc, runtime=runtime_doc("demo")), doc

    def test_the_deployment_is_reported_as_failed_with_the_reason_and_the_node_as_running(
        self,
    ) -> None:
        cfg, doc = self.cfg_and_manifest()
        self.assertTrue(cfg.deployment_active)
        before = run_node.child_status(cfg, doc, "running", 1.0)
        self.assertEqual(before["deployment"]["state"], "loaded")
        status = run_node.refused_start_status(cfg, doc, 1.0, self.REASON)
        self.assertEqual(status["state"], "running")  # the node itself is up
        self.assertEqual(status["last_error"], self.REASON)
        shown = status["deployment"]
        self.assertEqual(shown["state"], "error")
        self.assertEqual(shown["error"], self.REASON)
        self.assertEqual(shown["id"], doc["deployment_id"])
        self.assertEqual(shown["instrument_id"], BTC)
        self.assertFalse(shown["orders_enabled"])  # never "armed and running"
        self.assertEqual(status["engine"], "single")
        self.assertEqual(status["deployments"], [])

    def test_the_final_writes_keep_the_deployment_failed(self) -> None:
        cfg, doc = self.cfg_and_manifest()
        same = run_node.final_status_cfg(cfg, [])
        self.assertEqual(
            run_node.child_status(same, doc, "stopped", 1.0)["deployment"]["state"], "loaded"
        )
        final = run_node.final_status_cfg(cfg, [self.REASON])
        for state in ("stopped", "error"):
            shown = run_node.child_status(final, doc, state, 1.0, final.deployment_notice)
            self.assertEqual(shown["deployment"]["state"], "error")
            self.assertEqual(shown["deployment"]["error"], self.REASON)
            self.assertFalse(shown["deployment"]["orders_enabled"])


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestCacheScopeReconcile(unittest.TestCase):
    PREFIX = "trader-TRADER-001"

    def setUp(self) -> None:
        self.server = FakeRedisServer(
            {
                f"{self.PREFIX}:accounts:BYBIT-001": "a",
                f"{self.PREFIX}:orders:O-1": "o",
                f"{self.PREFIX}:positions:P-1": "p",
                f"{self.PREFIX}:index:positions_open": "i",
                f"{self.PREFIX}:strategies:GraphStrategy-000:state": "s",
                f"{self.PREFIX}:stream:events.order.GraphStrategy-000": "e1",
                f"{self.PREFIX}:stream:events.account.BYBIT-001": "e2",
                f"{self.PREFIX}:stream:events.position.GraphStrategy-000": "e3",
                f"{self.PREFIX}:stream:data.quotes.BYBIT.BTCUSDT-LINEAR": "keep",
                f"{self.PREFIX}:instruments:BTCUSDT-LINEAR.BYBIT": "keep",
                f"{self.PREFIX}:currencies:USDT": "keep",
                f"{self.PREFIX}:platform:node_status": "keep",
                "trader-OTHER-001:accounts:x": "keep",
            }
        )
        self.addCleanup(self.server.close)

    def cfg(self, mode: str, **kw: object) -> settings.Settings:
        env = {"REDIS_HOST": "127.0.0.1", "REDIS_PORT": str(self.server.port)}
        stored = creds(mode) if mode != "demo" else None
        return settings.load_settings(env, runtime=runtime_doc(mode), stored_credentials=stored)

    def keys(self) -> set[str]:
        return set(self.server.keys)

    def test_a_scope_change_discards_trading_state_but_not_market_data(self) -> None:
        self.server.keys[f"{self.PREFIX}:platform:cache_scope"] = "testnet"
        run_node.reconcile_cache_scope(self.cfg("testnet"))
        self.assertIn(f"{self.PREFIX}:accounts:BYBIT-001", self.keys())  # same scope: untouched
        run_node.reconcile_cache_scope(self.cfg("demo"))  # testnet -> paper
        remaining = self.keys()
        for gone in (
            "accounts:BYBIT-001",
            "orders:O-1",
            "positions:P-1",
            "index:positions_open",
            "strategies:GraphStrategy-000:state",
            "stream:events.order.GraphStrategy-000",
            "stream:events.account.BYBIT-001",
            "stream:events.position.GraphStrategy-000",
        ):
            self.assertNotIn(f"{self.PREFIX}:{gone}", remaining, gone)
        for kept in (
            "stream:data.quotes.BYBIT.BTCUSDT-LINEAR",
            "instruments:BTCUSDT-LINEAR.BYBIT",
            "currencies:USDT",
            "platform:node_status",
        ):
            self.assertIn(f"{self.PREFIX}:{kept}", remaining, kept)
        self.assertIn(
            "trader-OTHER-001:accounts:x", remaining
        )  # another trader id is never touched
        self.assertEqual(self.server.keys[f"{self.PREFIX}:platform:cache_scope"], "paper")

    def test_every_paper_start_is_a_fresh_simulation(self) -> None:
        self.server.keys[f"{self.PREFIX}:platform:cache_scope"] = "paper"
        run_node.reconcile_cache_scope(self.cfg("demo"))
        self.assertNotIn(f"{self.PREFIX}:stream:events.order.GraphStrategy-000", self.keys())
        self.assertNotIn(f"{self.PREFIX}:orders:O-1", self.keys())

    def test_a_real_restart_in_the_same_scope_keeps_the_cache(self) -> None:
        self.server.keys[f"{self.PREFIX}:platform:cache_scope"] = "testnet"
        before = self.keys()
        run_node.reconcile_cache_scope(self.cfg("testnet"))
        self.assertEqual(self.keys(), before)

    def test_an_unlabelled_real_cache_is_adopted_not_purged(self) -> None:
        for mode in ("testnet", "mainnet"):
            before = self.keys()
            self.server.keys.pop(f"{self.PREFIX}:platform:cache_scope", None)
            run_node.reconcile_cache_scope(self.cfg(mode))
            self.assertEqual(
                self.keys() - {f"{self.PREFIX}:platform:cache_scope"},
                before - {f"{self.PREFIX}:platform:cache_scope"},
                mode,
            )
            self.assertEqual(self.server.keys[f"{self.PREFIX}:platform:cache_scope"], mode)

    def test_a_different_recorded_scope_is_purged_then_recorded(self) -> None:
        self.server.keys[f"{self.PREFIX}:platform:cache_scope"] = "paper"
        run_node.reconcile_cache_scope(self.cfg("testnet"))
        self.assertNotIn(f"{self.PREFIX}:positions:P-1", self.keys())
        self.assertEqual(self.server.keys[f"{self.PREFIX}:platform:cache_scope"], "testnet")

    def test_paper_without_a_label_is_still_fresh(self) -> None:
        run_node.reconcile_cache_scope(self.cfg("demo"))
        self.assertNotIn(f"{self.PREFIX}:orders:O-1", self.keys())


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.now += secs


class SlowPrep:
    """
    A warm-up worker that is ready `after` seconds into the start (a stuck one never is).
    """

    def __init__(self, clock: FakeClock, after: float | None, label: str = "Fake") -> None:
        self.clock, self.after, self.label = clock, after, label
        self.finished_at: float | None = None

    def done(self) -> bool:
        return self.after is not None and self.clock() >= self.after

    def finish(self) -> str:
        self.finished_at = self.clock()
        return "ok"


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestStartupWarmupIsParallel(unittest.TestCase):
    def test_n_slow_preparations_cost_about_one_bound_not_n(self) -> None:
        clock = FakeClock()
        preps = [(f"dep-{i}", SlowPrep(clock, 20.0)) for i in range(20)]
        run_node.finish_preps(preps, bound=25.0, sleep=clock.sleep, clock=clock)
        self.assertLess(clock.now, 21.0)  # one worker's time, not 20 x 20 s
        self.assertTrue(all(p.finished_at is not None for _, p in preps))

    def test_a_stuck_worker_is_cut_at_the_overall_bound_and_the_rest_still_finish(self) -> None:
        clock = FakeClock()
        preps = [
            ("a", SlowPrep(clock, 1.0)),
            ("b", SlowPrep(clock, None)),
            ("c", SlowPrep(clock, 2.0)),
        ]
        run_node.finish_preps(preps, bound=25.0, sleep=clock.sleep, clock=clock)
        self.assertAlmostEqual(clock.now, 25.0, delta=0.1)
        self.assertTrue(
            all(p.finished_at is not None for _, p in preps)
        )  # finish() reports timeouts

    def test_nothing_to_wait_for_returns_at_once(self) -> None:
        clock = FakeClock()
        run_node.finish_preps([], bound=25.0, sleep=clock.sleep, clock=clock)
        self.assertEqual(clock.now, 0.0)


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestMultiEngineStart(unittest.TestCase):
    """
    The multi engine's start-up path of `run_node` (Patch 3.0): gating, loading and registering the
    deployments present in the manifest folder before the node runs.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def entries(self, *docs: dict) -> list:
        for doc in docs:
            manifest.write_deployment(self.dir, doc)
        return manifest.read_deployments(self.dir)

    def cfg(self, entries: list, mode: str = "demo") -> settings.Settings:
        return settings.load_settings(
            {},
            runtime=runtime_doc(mode),
            deployments=[e.manifest for e in entries if e.manifest],
        )

    def test_every_deployment_is_gated_and_loaded_on_its_own(self) -> None:
        entries = self.entries(
            probe_manifest(1, BTC), probe_manifest(2, ETH), probe_manifest(3, SOL, fail=True)
        )
        startup = run_node.prepare_multi(self.cfg(entries), entries, set())
        self.assertEqual({i.state for i in startup}, {settings.GATE_LOADED})
        self.assertTrue(all(i.strategy is not None for i in startup))
        self.assertEqual(
            sorted(str(i.strategy.config.strategy_id) for i in startup),
            sorted(f"GraphStrategy-{manifest.slot_for(x)}" for x in (BTC, ETH, SOL)),
        )

    def test_a_module_that_fails_to_load_does_not_stop_the_others(self) -> None:
        broken = probe_manifest(1, BTC)
        source = "this is not python ("
        broken["strategy"]["module_source"] = source
        broken["strategy"]["module_sha256"] = manifest.sha256_text(source)
        entries = self.entries(broken, probe_manifest(2, ETH))
        startup = {
            i.entry.deployment_id: i
            for i in run_node.prepare_multi(self.cfg(entries), entries, set())
        }
        bad, good = startup[dep(1)["deployment_id"]], startup[dep(2, ETH)["deployment_id"]]
        self.assertEqual(bad.state, settings.GATE_ERROR)
        self.assertIn("failed to load", bad.notice or "")
        self.assertIsNone(bad.strategy)
        self.assertEqual(good.state, settings.GATE_LOADED)
        self.assertIsNotNone(good.strategy)

    def test_mainnet_orders_are_loaded_at_a_cold_start_armed_or_not(self) -> None:
        live_a = probe_manifest(1, BTC)
        live_b = probe_manifest(2, ETH)
        for doc in (live_a, live_b):
            doc.update(environment="mainnet", mainnet_confirmed=True, dry_run=False)
        dry = {**probe_manifest(3, SOL), "environment": "mainnet", "mainnet_confirmed": True}
        entries = self.entries(live_a, live_b, dry)
        cfg = settings.load_settings(
            {"BYBIT_MAINNET_CONFIRM": settings.MAINNET_CONFIRMATION},
            runtime=runtime_doc("mainnet"),
            stored_credentials={"mainnet": settings.Credentials("k" * 20, "s" * 20)},
            deployments=[e.manifest for e in entries if e.manifest],
        )
        by_id = {e.deployment_id: e for e in entries}
        armed = {by_id[dep(2, ETH)["deployment_id"]].sha}  # Patch D63: arming changes nothing
        startup = {i.entry.deployment_id: i for i in run_node.prepare_multi(cfg, entries, armed)}
        self.assertEqual(startup[dep(1)["deployment_id"]].state, settings.GATE_LOADED)
        self.assertIsNotNone(startup[dep(1)["deployment_id"]].strategy)
        # Patch D63 (B2): a mainnet deployment found at a cold start has the node's own size check too
        for n, coin in ((1, BTC), (2, ETH)):
            limits = startup[dep(n, coin)["deployment_id"]].strategy._isolation.limits
            risk = dep(n, coin)["risk"]
            self.assertIsNotNone(limits, coin)
            self.assertEqual(
                (float(limits.max_order_notional), float(limits.max_position_qty)),
                (risk["max_order_notional"], risk["max_position_qty"]),
            )
        self.assertIsNone(
            startup[dep(3, SOL)["deployment_id"]].strategy._isolation.limits
        )  # dry run
        self.assertEqual(startup[dep(2, ETH)["deployment_id"]].state, settings.GATE_LOADED)
        self.assertEqual(startup[dep(3, SOL)["deployment_id"]].state, settings.GATE_LOADED)

    def test_the_node_builds_with_the_controller_cleanup_and_slot_named_strategies(self) -> None:
        live = probe_manifest(1, BTC)
        live["dry_run"] = False  # an order-placing deployment: its notional cap goes to the engine
        entries = self.entries(live, probe_manifest(2, ETH))
        cfg = self.cfg(entries)
        startup = run_node.prepare_multi(cfg, entries, set())
        cfg = replace(cfg, orders_loaded=True)
        context = deployment_controller.Context(
            cfg=cfg,
            deploy_dir=str(self.dir),
            gate=run_node.make_gate(cfg),
            publish=lambda *a: None,
        )
        node = run_node.build_node(cfg, None, (BTC, ETH), None, startup=startup, context=context)
        try:
            self.assertEqual(
                sorted(i.strategy_id for i in startup),
                sorted(f"GraphStrategy-{manifest.slot_for(x)}" for x in (BTC, ETH)),
            )
            self.assertIsNotNone(context.cleaner)  # the Controller runs a cleanup pass per addition
            self.assertEqual(context.risk_instruments, frozenset({BTC}))
        finally:
            node.dispose()

    def test_a_strategy_that_cannot_be_registered_is_recorded_not_fatal(self) -> None:
        entries = self.entries(probe_manifest(1, BTC), probe_manifest(2, ETH))
        cfg = self.cfg(entries)
        startup = run_node.prepare_multi(cfg, entries, set())
        # a second strategy object with the first one's id (a slot clash that slipped through)
        startup[1].strategy = platform_deployment.create_strategy(
            startup[0].entry.manifest, use_slot=True
        )
        node = run_node.build_node(cfg, None, (), None, startup=startup)
        try:
            self.assertIsNotNone(startup[0].strategy_id)
            self.assertIsNone(startup[1].strategy_id)
            self.assertEqual(startup[1].state, settings.GATE_ERROR)
            self.assertIn("could not be registered", startup[1].notice or "")
        finally:
            node.dispose()

    def test_child_status_lists_the_deployments_and_what_is_armed(self) -> None:
        entries = self.entries(probe_manifest(1, BTC))
        cfg = self.cfg(entries)
        startup = run_node.prepare_multi(cfg, entries, set())
        records = [run_node.startup_item(i).record() for i in startup]
        doc = run_node.child_status(
            cfg, None, "running", 1.0, records=records, armed=["abc"], restart={"reason": "x"}
        )
        self.assertEqual(doc["engine"], "multi")
        self.assertEqual(doc["armed_manifests"], ["abc"])
        self.assertEqual(doc["restart_needed"], {"reason": "x"})
        self.assertEqual(doc["deployments"][0]["instrument_id"], BTC)
        self.assertEqual(doc["deployment"]["id"], dep(1)["deployment_id"])
        single = run_node.child_status(settings.load_settings({}), None, "running", 1.0)
        self.assertEqual(
            (single["engine"], single["deployments"], single["restart_needed"]),
            ("single", [], None),
        )

    def test_the_fastest_submit_rate_of_the_order_placing_deployments_applies(self) -> None:
        slow = probe_manifest(1, BTC)
        fast = probe_manifest(2, ETH)
        slow["risk"]["max_order_submit_rate"] = "10/00:00:01"
        fast["risk"]["max_order_submit_rate"] = "50/00:00:01"
        self.assertEqual(run_node.fastest_submit_rate([slow, fast]), "50/00:00:01")

    def test_the_multi_risk_engine_always_carries_the_node_order_rate(self) -> None:
        iso = isolation.IsolationConfig(node_order_rate=30)
        empty = run_node.multi_risk_engine_config([], iso)
        self.assertEqual(empty.max_order_submit_rate, "30/00:00:01")
        self.assertFalse(empty.bypass)
        fast = probe_manifest(1, BTC)
        fast["risk"]["max_order_submit_rate"] = "50/00:00:01"
        full = run_node.multi_risk_engine_config([fast, probe_manifest(2, ETH)], iso)
        self.assertEqual(full.max_order_submit_rate, "50/00:00:01")  # never below a start-up rate
        self.assertEqual(sorted(full.max_notional_per_order), [BTC, ETH])

    def test_every_start_up_strategy_has_its_isolation_guard(self) -> None:
        entries = self.entries(probe_manifest(1, BTC), probe_manifest(2, ETH))
        cfg = self.cfg(entries)
        startup = run_node.prepare_multi(
            cfg, entries, set(), isolation.IsolationConfig(node_order_rate=8), str(self.dir)
        )
        guards = [i.strategy._isolation for i in startup]
        self.assertTrue(all(isinstance(g, isolation.Guard) for g in guards))
        self.assertIsNot(guards[0], guards[1])
        self.assertEqual(guards[0].budget.node_rate, 8.0)
        self.assertEqual(
            guards[0].budget.own_rate, 10.0
        )  # the manifest's own max_order_submit_rate
        self.assertFalse(any(g.killing for g in guards))

    def test_a_start_up_strategy_with_a_pending_kill_request_starts_with_its_entries_refused(
        self,
    ) -> None:
        entries = self.entries(probe_manifest(1, BTC), probe_manifest(2, ETH))
        manifest.write_kill_request(self.dir, dep(2, ETH)["deployment_id"], "kill-0001-aaaa", "now")
        cfg = self.cfg(entries)
        startup = {
            i.entry.deployment_id: i
            for i in run_node.prepare_multi(
                cfg, entries, set(), isolation.IsolationConfig(), str(self.dir)
            )
        }
        self.assertFalse(startup[dep(1)["deployment_id"]].strategy._isolation.killing)
        self.assertTrue(startup[dep(2, ETH)["deployment_id"]].strategy._isolation.killing)


if __name__ == "__main__":
    unittest.main()
