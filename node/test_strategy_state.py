"""
Tests of the persistence of the strategy state blocks (Patch D7, `strategy_state.py`).

Everything runs without Redis (injected read / write or the tiny RESP server of `test_runtime`).
The restart simulations load a REAL compiled module (`platform/golden/cond_state_machine.py`, through
the node's own import guard) and need NautilusTrader; they are skipped on a host without it.

Run from the `node/` directory with `python -m unittest -v test_strategy_state`.
"""

from __future__ import annotations

import json
import re
import threading
import time
import unittest
from pathlib import Path
from typing import Any

import strategy_state
from test_runtime import FakeRedisServer

import deployment
import redis_min

try:  # the real-module simulations need the engine's Bar types
    from nautilus_trader.model import Bar, BarType, Price, Quantity

    HAVE_NAUTILUS = True
except Exception:  # pragma: no cover - host without NautilusTrader
    HAVE_NAUTILUS = False

GOLDEN = Path(__file__).resolve().parent.parent / "platform" / "golden"
SEC = 1_000_000_000
MIDNIGHT = 1_760_054_400 * SEC  # 2025-10-10 00:00:00 UTC
NOW = MIDNIGHT + 400 * 3600 * SEC


def make_deployment(source: str = "x = 1\n", **overrides: Any) -> dict[str, Any]:
    graph = re.search(r"GRAPH_SHA256 = '([0-9a-f]{64})'", source)
    base: dict[str, Any] = {
        "deployment_id": "11111111-2222-3333-4444-555555555555",
        "instrument_id": "BTCUSDT-LINEAR.BYBIT",
        "bar_type": "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
        "dry_run": True,
        "risk": {"max_order_notional": 500.0, "max_position_qty": 0.02},
        "strategy": {
            "module_source": source,
            "module_sha256": "a" * 64,
            "graph_sha256": graph.group(1) if graph else "b" * 64,
        },
    }
    base.update(overrides)
    return base


class FakeStrategy:
    """
    The state API of a generated strategy, with a state that the test changes.
    """

    def __init__(self, ts: int | None = 100, value: int = 1) -> None:
        self.ts, self.value = ts, value
        self.imported: list[dict] = []
        self.accept = True

    def export_state(self) -> dict | None:
        if self.ts is None:
            return None
        return {"v": 1, "ts": self.ts, "blocks": {"c1": ["counter", self.value]}}

    def import_state(self, state: dict) -> bool:
        self.imported.append(state)
        return self.accept


class Store:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.writes: list[tuple[str, str]] = []
        self.fail_reads = False
        self.fail_writes = False

    def read(self, key: str) -> str | None:
        if self.fail_reads:
            raise redis_min.RedisError("down")
        return self.data.get(key)

    def write(self, key: str, text: str) -> None:
        if self.fail_writes:
            raise redis_min.RedisError("down")
        self.writes.append((key, text))
        self.data[key] = text


def persistence(
    dep: dict | None = None, store: Store | None = None, now: int = NOW
) -> tuple[strategy_state.StatePersistence, Store]:
    store = store or Store()
    p = strategy_state.StatePersistence(
        dep or make_deployment(),
        "TRADER-001",
        read=store.read,
        write=store.write,
        now_ns=lambda: now,
    )
    return p, store


class TestDocument(unittest.TestCase):
    def test_key_contains_trader_and_deployment(self) -> None:
        self.assertEqual(
            strategy_state.state_key("TRADER-001", "abc-12345678"),
            "trader-TRADER-001:platform:strategy_state:abc-12345678",
        )

    def test_roundtrip(self) -> None:
        ident = strategy_state.identity(make_deployment())
        state = FakeStrategy(ts=NOW - 60 * SEC).export_state()
        text = strategy_state.encode(ident, state)
        assert text is not None
        self.assertEqual(strategy_state.decode(text, ident, NOW), (state, ""))

    def test_missing_document_is_not_an_error(self) -> None:
        ident = strategy_state.identity(make_deployment())
        self.assertEqual(strategy_state.decode(None, ident, NOW), (None, ""))

    def test_every_identity_field_must_match(self) -> None:
        dep = make_deployment()
        ident = strategy_state.identity(dep)
        text = strategy_state.encode(ident, FakeStrategy(ts=NOW - SEC).export_state())
        variants = {
            "deployment": make_deployment(deployment_id="99999999-2222-3333-4444-555555555555"),
            "instrument": make_deployment(instrument_id="ETHUSDT-LINEAR.BYBIT"),
            "bar type": make_deployment(bar_type="BTCUSDT-LINEAR.BYBIT-5-MINUTE-LAST-EXTERNAL"),
        }
        other_code = make_deployment()
        other_code["strategy"] = {**dep["strategy"], "module_sha256": "c" * 64}
        other_graph = make_deployment()
        other_graph["strategy"] = {**dep["strategy"], "graph_sha256": "d" * 64}
        variants["code hash"] = other_code
        variants["graph hash"] = other_graph
        for label, other in variants.items():
            with self.subTest(label):
                state, reason = strategy_state.decode(text, strategy_state.identity(other), NOW)
                self.assertIsNone(state)
                self.assertIn("different", reason)

    def test_corrupt_and_malformed_documents_are_ignored(self) -> None:
        ident = strategy_state.identity(make_deployment())
        good = json.loads(strategy_state.encode(ident, FakeStrategy(ts=NOW - SEC).export_state()))
        bad = [
            "{not json",
            "",
            "null",
            "[]",
            "\x00\xff",
            json.dumps({**good, "fmt": 2}),
            json.dumps({**good, "fmt": True}),
            json.dumps({**good, "state": "x"}),
            json.dumps({**good, "state": {"v": 1}}),
            json.dumps({**good, "state": {"v": 1, "ts": 0}}),
            json.dumps({**good, "state": {"v": 1, "ts": -5}}),
            json.dumps({**good, "state": {"v": 1, "ts": 1.5e18}}),
            json.dumps({**good, "state": {"v": 1, "ts": True}}),
            json.dumps({**good, "state": {"v": 1, "ts": "5"}}),
            json.dumps({k: v for k, v in good.items() if k != "id"}),
        ]
        for text in bad:
            with self.subTest(text[:40]):
                state, reason = strategy_state.decode(text, ident, NOW)
                self.assertIsNone(state)
                self.assertTrue(reason)

    def test_a_bar_time_in_the_future_is_ignored(self) -> None:
        ident = strategy_state.identity(make_deployment())
        text = strategy_state.encode(ident, FakeStrategy(ts=NOW + 3600 * SEC).export_state())
        state, reason = strategy_state.decode(text, ident, NOW)
        self.assertIsNone(state)
        self.assertIn("future", reason)
        # a little clock skew is fine
        ok = strategy_state.encode(ident, FakeStrategy(ts=NOW + 30 * SEC).export_state())
        self.assertIsNotNone(strategy_state.decode(ok, ident, NOW)[0])

    def test_size_bound_on_write_and_read(self) -> None:
        ident = strategy_state.identity(make_deployment())
        big = {"v": 1, "ts": NOW - SEC, "blocks": {f"c{i}": ["counter", i] for i in range(2000)}}
        self.assertIsNone(strategy_state.encode(ident, big))
        small = {"v": 1, "ts": NOW - SEC, "blocks": {f"c{i}": ["counter", i] for i in range(100)}}
        text = strategy_state.encode(ident, small)
        assert text is not None
        self.assertLess(len(text), strategy_state.MAX_STATE_BYTES)
        padded = text[:-1] + ',"pad":"' + "x" * strategy_state.MAX_STATE_BYTES + '"}'
        state, reason = strategy_state.decode(padded, ident, NOW)
        self.assertIsNone(state)
        self.assertIn("larger", reason)

    def test_not_serialisable_state_is_refused(self) -> None:
        ident = strategy_state.identity(make_deployment())
        self.assertIsNone(strategy_state.encode(ident, {"v": 1, "ts": float("nan")}))
        self.assertIsNone(strategy_state.encode(ident, {"v": 1, "x": object()}))

    def test_identity_ignores_flatten_and_dry_run(self) -> None:
        # flags that do not select the state do not matter
        a = strategy_state.identity(make_deployment())
        b = strategy_state.identity(make_deployment(flatten_only=True, dry_run=False))
        self.assertEqual(a, b)


class TestResumeKeepsTheState(unittest.TestCase):
    """
    A resume publishes a NEW deployment id but carries the resumed deployment's `state_id`
    (manifest field, Patch D7); a flatten or a normal deploy has a state_id equal to its own id.
    """

    def test_state_id_selects_the_key_and_the_identity(self) -> None:
        first = make_deployment()
        resumed = make_deployment(
            deployment_id="99999999-2222-3333-4444-555555555555", state_id=first["deployment_id"]
        )
        self.assertEqual(strategy_state.identity(first), strategy_state.identity(resumed))
        p, store = persistence(first)
        q, _ = persistence(resumed, store)
        self.assertEqual(p.key, q.key)
        self.assertTrue(p.key.endswith(first["deployment_id"]))

    def test_a_resumed_deployment_restores_and_a_fresh_one_does_not(self) -> None:
        first = make_deployment()
        p, store = persistence(first)
        s = FakeStrategy(ts=NOW - SEC, value=7)
        p.restore(s)
        p.save()
        resumed = make_deployment(
            deployment_id="99999999-2222-3333-4444-555555555555", state_id=first["deployment_id"]
        )
        q, _ = persistence(resumed, store)
        s2 = FakeStrategy(ts=None)
        self.assertEqual(q.restore(s2), "restored")
        self.assertEqual(s2.imported[0]["blocks"]["c1"], ["counter", 7])
        # a flatten / a normal redeploy: its own id is its state id -> nothing stored under it
        other_id = "88888888-2222-3333-4444-555555555555"
        for fresh in (
            make_deployment(deployment_id=other_id, state_id=other_id),
            make_deployment(deployment_id=other_id),
        ):
            r, _ = persistence(fresh, store)
            s3 = FakeStrategy(ts=None)
            self.assertEqual(r.restore(s3), "none")
            self.assertEqual(s3.imported, [])

    def test_the_manifest_validator_carries_and_checks_state_id(self) -> None:
        from test_platform import make_manifest

        import manifest as manifest_lib

        plain = manifest_lib.validate_manifest(make_manifest())
        self.assertEqual(plain["state_id"], plain["deployment_id"])  # old API: no field
        carried = manifest_lib.validate_manifest(make_manifest(state_id="abcdefgh-1234"))
        self.assertEqual(carried["state_id"], "abcdefgh-1234")
        for bad in ("short", "x" * 65, "has space!!", 5, None, ["a"]):
            with self.assertRaises(manifest_lib.ManifestError):
                manifest_lib.validate_manifest(make_manifest(state_id=bad))
        # an OLD node ignores the field instead of rejecting the manifest (unknown keys are dropped)
        self.assertNotIn("not_a_key", manifest_lib.validate_manifest(make_manifest(not_a_key=1)))


class TestRestoreAndSave(unittest.TestCase):
    def test_save_then_restore_hands_the_same_state_back(self) -> None:
        p, store = persistence()
        s = FakeStrategy(ts=NOW - 60 * SEC, value=5)
        p.restore(s)  # nothing stored yet
        self.assertEqual(s.imported, [])
        p._strategy = s
        self.assertTrue(p.save())
        q, _ = persistence(store=store)
        s2 = FakeStrategy(ts=None)
        self.assertEqual(q.restore(s2), "restored")
        self.assertEqual(s2.imported, [s.export_state()])

    def test_a_detached_strategy_is_never_saved(self) -> None:
        # Patch D19: a deployment whose start was refused must not overwrite its stored state
        p, store = persistence()
        s = FakeStrategy(ts=NOW - SEC)
        p.restore(s)
        p.detach()
        self.assertFalse(p.save())
        p.stop()
        self.assertEqual(store.writes, [])

    def test_unchanged_state_is_not_written_again(self) -> None:
        p, store = persistence()
        s = FakeStrategy(ts=NOW - SEC)
        p.restore(s)
        self.assertTrue(p.save())
        self.assertFalse(p.save())
        s.ts += SEC
        self.assertTrue(p.save())
        self.assertEqual(len(store.writes), 2)

    def test_nothing_is_written_before_the_strategy_has_a_state(self) -> None:
        p, store = persistence()
        p.restore(FakeStrategy(ts=None))
        self.assertFalse(p.save())
        self.assertEqual(store.writes, [])

    def test_different_deployment_code_and_graph_start_fresh(self) -> None:
        p, store = persistence()
        s = FakeStrategy(ts=NOW - SEC)
        p.restore(s)
        p.save()
        for other in (
            make_deployment(deployment_id="99999999-2222-3333-4444-555555555555"),
            make_deployment(strategy={**make_deployment()["strategy"], "module_sha256": "c" * 64}),
        ):
            q, _ = persistence(other, store)
            s2 = FakeStrategy(ts=None)
            self.assertIn(
                q.restore(s2),
                ("none", "ignored: belongs to a different deployment, code, graph or instrument"),
            )
            self.assertEqual(s2.imported, [])
        # another deployment's key is simply empty; the same key with a changed code hash is ignored
        q, _ = persistence(
            make_deployment(strategy={**make_deployment()["strategy"], "module_sha256": "c" * 64}),
            store,
        )
        q.key = p.key  # force the same key: the identity inside the document still refuses it
        with self.assertLogs("strategy_state", "WARNING"):
            self.assertTrue(q.restore(FakeStrategy(ts=None)).startswith("ignored"))

    def test_corrupt_state_starts_fresh_with_a_warning_and_never_raises(self) -> None:
        for text in ("{broken", "\x00", "[]", '{"fmt":1}'):
            p, store = persistence()
            store.data[p.key] = text
            s = FakeStrategy(ts=None)
            with self.assertLogs("strategy_state", "WARNING") as logs:
                outcome = p.restore(s)
            self.assertTrue(outcome.startswith("ignored"), text)
            self.assertEqual(s.imported, [])
            self.assertIn("starting fresh", logs.output[0])

    def test_a_strategy_that_rejects_the_state_starts_fresh(self) -> None:
        p, store = persistence()
        seed = FakeStrategy(ts=NOW - SEC)
        p.restore(seed)
        p.save()
        q, _ = persistence(store=store)
        s = FakeStrategy(ts=None)
        s.accept = False
        with self.assertLogs("strategy_state", "WARNING"):
            self.assertEqual(q.restore(s), "ignored: rejected")

    def test_a_strategy_that_raises_in_import_does_not_crash_the_node(self) -> None:
        p, store = persistence()
        seed = FakeStrategy(ts=NOW - SEC)
        p.restore(seed)
        p.save()

        class Boom(FakeStrategy):
            def import_state(self, state: dict) -> bool:
                raise RuntimeError("boom")

        q, _ = persistence(store=store)
        with self.assertLogs("strategy_state", "WARNING"):
            self.assertEqual(q.restore(Boom(ts=None)), "ignored: rejected")

    def test_unreachable_redis_at_start_and_at_save(self) -> None:
        p, store = persistence()
        store.fail_reads = True
        with self.assertLogs("strategy_state", "WARNING"):
            self.assertEqual(p.restore(FakeStrategy(ts=None)), "ignored: storage unavailable")
        s = FakeStrategy(ts=NOW - SEC)
        p._strategy = s
        store.fail_writes = True
        with self.assertLogs("strategy_state", "WARNING"):
            self.assertFalse(p.save())
        store.fail_writes = False
        self.assertTrue(p.save())  # the next attempt succeeds, nothing was lost

    def test_a_failed_write_keeps_the_previous_value(self) -> None:
        p, store = persistence()
        s = FakeStrategy(ts=NOW - 2 * SEC, value=1)
        p.restore(s)
        p.save()
        before = store.data[p.key]
        s.ts, s.value = NOW - SEC, 2
        store.fail_writes = True
        with self.assertLogs("strategy_state", "WARNING"):
            p.save()
        self.assertEqual(store.data[p.key], before)  # never a half-written value

    def test_export_that_raises_is_contained(self) -> None:
        p, _ = persistence()

        class Bad(FakeStrategy):
            def export_state(self) -> dict | None:
                raise RuntimeError("x")

        p._strategy = Bad()
        with self.assertLogs("strategy_state", "WARNING"):
            self.assertFalse(p.save())

    def test_oversized_state_is_not_written(self) -> None:
        p, store = persistence()

        class Huge(FakeStrategy):
            def export_state(self) -> dict | None:
                return {"v": 1, "ts": 5, "blocks": {f"c{i}": ["counter", i] for i in range(3000)}}

        p._strategy = Huge()
        with self.assertLogs("strategy_state", "WARNING"):
            self.assertFalse(p.save())
        self.assertEqual(store.writes, [])

    def test_a_value_larger_than_the_cap_is_refused_before_it_is_read(self) -> None:
        big = "x" * (strategy_state.MAX_STATE_BYTES + 100)
        server = FakeRedisServer({"k": big})
        try:
            with self.assertRaises(redis_min.RedisError):
                redis_min.get_text(
                    "127.0.0.1", server.port, None, "k", max_bytes=strategy_state.MAX_STATE_BYTES
                )
        finally:
            server.close()
        dep = make_deployment()
        key = strategy_state.state_key("T", dep["deployment_id"])
        server = FakeRedisServer({key: big})
        try:
            p = strategy_state.StatePersistence(
                dep, "T", host="127.0.0.1", port=server.port, now_ns=lambda: NOW
            )
            with self.assertLogs("strategy_state", "WARNING"):
                self.assertEqual(p.restore(FakeStrategy(ts=None)), "ignored: storage unavailable")
        finally:
            server.close()

    def test_stop_never_hangs_on_a_stuck_save(self) -> None:
        p, _ = persistence()
        p.restore(FakeStrategy())
        p._lock.acquire()  # a save that never finishes
        try:
            started = time.time()
            with self.assertLogs("strategy_state", "WARNING"):
                p._stop.set()
                self.assertFalse(p.save(lock_timeout=0.2))
            self.assertLess(time.time() - started, 3)
        finally:
            p._lock.release()

    def test_attach_skips_strategies_without_the_state_api(self) -> None:
        self.assertIsNone(
            strategy_state.attach(
                make_deployment(), object(), trader_id="T", host="127.0.0.1", port=1, password=None
            )
        )

    def test_attach_never_raises(self) -> None:
        # unreachable Redis (closed port): the strategy starts fresh
        with self.assertLogs("strategy_state", "WARNING"):
            saver = strategy_state.attach(
                make_deployment(),
                FakeStrategy(ts=None),
                trader_id="T",
                host="127.0.0.1",
                port=1,
                password=None,
            )
        self.assertIsNotNone(saver)


class TestSaverThread(unittest.TestCase):
    def test_periodic_save_and_final_save(self) -> None:
        p, store = persistence()
        s = FakeStrategy(ts=NOW - 5 * SEC)
        p.restore(s)
        p.start(interval=0.01)
        deadline = time.time() + 5
        while not store.writes and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(store.writes)
        s.ts, s.value = NOW - SEC, 9  # changed just before the shutdown
        p.stop()
        self.assertEqual(json.loads(store.data[p.key])["state"]["blocks"]["c1"], ["counter", 9])
        self.assertIsNone(p._thread)
        self.assertEqual(
            [t.name for t in threading.enumerate() if t.name == "strategy-state-saver"], []
        )

    def test_the_thread_is_a_daemon(self) -> None:
        p, _ = persistence()
        p.restore(FakeStrategy())
        p.start(interval=60)
        try:
            assert p._thread is not None
            self.assertTrue(p._thread.daemon)
        finally:
            p.stop()


class TestRedisPath(unittest.TestCase):
    def test_one_atomic_set_with_expiry_and_a_read_back(self) -> None:
        server = FakeRedisServer()
        try:
            dep = make_deployment()
            s = FakeStrategy(ts=NOW - SEC, value=3)
            p = strategy_state.StatePersistence(
                dep, "TRADER-001", host="127.0.0.1", port=server.port, now_ns=lambda: NOW
            )
            p.restore(s)
            self.assertTrue(p.save())
            writes = [c for c in server.commands if c[0].upper() != "GET"]
            self.assertEqual(
                len(writes), 1
            )  # a single command: a reader never sees a partial value
            name, key, value, ex, ttl = writes[0]
            self.assertEqual((name.upper(), ex.upper()), ("SET", "EX"))
            self.assertEqual(int(ttl), strategy_state.TTL_SECS)
            self.assertEqual(
                key, "trader-TRADER-001:platform:strategy_state:" + dep["deployment_id"]
            )
            self.assertLessEqual(len(value), strategy_state.MAX_STATE_BYTES)
            # a restart reads it back through the same client code
            q = strategy_state.StatePersistence(
                dep, "TRADER-001", host="127.0.0.1", port=server.port, now_ns=lambda: NOW
            )
            s2 = FakeStrategy(ts=None)
            self.assertEqual(q.restore(s2), "restored")
            self.assertEqual(s2.imported[0]["blocks"]["c1"], ["counter", 3])
        finally:
            server.close()


# ---- restart simulation with a REAL compiled module ---------------------------------------------
def make_bars(closes: list[float], start_ns: int, bar_type: str) -> list:
    bt = BarType.from_str(bar_type)
    bars = []
    for k, close in enumerate(closes):
        c = Price(float(close), 2)
        ts = start_ns + (k + 1) * 60 * SEC
        bars.append(Bar(bt, c, c, c, c, Quantity(1, 3), ts, ts))
    return bars


@unittest.skipUnless(HAVE_NAUTILUS and GOLDEN.is_dir(), "needs NautilusTrader and platform/golden")
class TestRestartSimulation(unittest.TestCase):
    """
    The cond_state_machine golden (latch, counter, bars since, once per day) loaded through the node's
    import guard: a run interrupted at any bar, saved to the store, restarted with warm-up history and
    continued must end in the same state as the uninterrupted run.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.source = (GOLDEN / "cond_state_machine.py").read_text()
        cls.dep = make_deployment(cls.source)
        cls.dep["strategy"]["module_sha256"] = (
            __import__("hashlib").sha256(cls.source.encode()).hexdigest()
        )
        closes = []
        for k in range(400):
            closes.append(round(100 + 4.0 * __import__("math").sin(k / 9.0) + (k % 5) * 0.3, 2))
        # starts 20:01 UTC: crosses midnight at bar 239
        cls.start = MIDNIGHT - 4 * 3600 * SEC
        cls.bars = make_bars(closes, cls.start, cls.dep["bar_type"])

    def new_strategy(self) -> Any:
        return deployment.create_strategy(self.dep)

    def feed(self, strat: Any, bars: list) -> None:
        for bar in bars:
            strat._process(bar, False)

    def test_the_golden_has_the_state_api(self) -> None:
        s = self.new_strategy()
        self.assertTrue(strategy_state.StatePersistence.supports(s))
        self.assertIsNone(s.export_state())

    def test_interrupted_runs_equal_the_uninterrupted_run(self) -> None:
        full = self.new_strategy()
        self.feed(full, self.bars)
        want = full.export_state()
        checked = 0
        for saved_at in range(0, len(self.bars) - 2, 7):
            for lag in (0, 3):
                store = Store()
                p, _ = persistence(self.dep, store, now=self.start + 10_000 * 60 * SEC)
                a = self.new_strategy()
                p.restore(a)
                self.feed(a, self.bars[: saved_at + 1])
                p.stop()  # the final save at shutdown
                restart_at = saved_at + 1 + lag
                q, _ = persistence(self.dep, store, now=self.start + 10_000 * 60 * SEC)
                b = self.new_strategy()
                self.assertEqual(q.restore(b), "restored" if saved_at >= 0 else "none")
                self.feed(
                    b, self.bars[:restart_at]
                )  # warm-up history (indicators warm, as in a backtest)
                self.feed(b, self.bars[restart_at:])
                self.assertEqual(b.export_state(), want, (saved_at, lag))
                checked += 1
        self.assertGreater(checked, 50)

    def test_a_crash_between_saves_is_made_up_by_the_warmup_replay(self) -> None:
        full = self.new_strategy()
        self.feed(full, self.bars)
        # saved at bar 100, the node died at bar 130; the history includes the 30 missed bars
        store = Store()
        p, _ = persistence(self.dep, store, now=self.start + 10_000 * 60 * SEC)
        a = self.new_strategy()
        p.restore(a)
        self.feed(a, self.bars[:101])
        p.save()
        q, _ = persistence(self.dep, store, now=self.start + 10_000 * 60 * SEC)
        b = self.new_strategy()
        q.restore(b)
        self.feed(b, self.bars[:131])  # the history covers the bars missed since the save
        self.feed(b, self.bars[131:])
        self.assertEqual(b.export_state(), full.export_state())

    def test_an_outage_longer_than_the_warmup_history_starts_counters_fresh(self) -> None:
        store = Store()
        p, _ = persistence(self.dep, store, now=self.start + 10_000 * 60 * SEC)
        a = self.new_strategy()
        p.restore(a)
        self.feed(a, self.bars[:101])
        p.save()
        q, _ = persistence(self.dep, store, now=self.start + 10_000 * 60 * SEC)
        b = self.new_strategy()
        q.restore(b)
        self.feed(b, self.bars[200:230])  # nothing between 101 and 200 was ever seen
        fresh = self.new_strategy()
        self.feed(fresh, self.bars[200:230])
        got, want = b.export_state(), fresh.export_state()
        kinds = {v[0]: v[1] for v in got["blocks"].values()}
        fkinds = {v[0]: v[1] for v in want["blocks"].values()}
        for kind in ("counter", "latch", "bars_since"):
            self.assertEqual(kinds[kind], fkinds[kind], kind)

    def test_a_different_compile_of_the_graph_starts_fresh(self) -> None:
        store = Store()
        p, _ = persistence(self.dep, store, now=self.start + 10_000 * 60 * SEC)
        a = self.new_strategy()
        p.restore(a)
        self.feed(a, self.bars[:101])
        p.save()
        other = make_deployment(self.source)
        other["strategy"]["module_sha256"] = "e" * 64  # e.g. a recompile with another compiler
        q, _ = persistence(other, store, now=self.start + 10_000 * 60 * SEC)
        q.key = p.key
        b = self.new_strategy()
        with self.assertLogs("strategy_state", "WARNING"):
            self.assertTrue(q.restore(b).startswith("ignored"))
        self.assertIsNone(b.export_state())

    def test_a_corrupt_state_leaves_a_working_fresh_strategy(self) -> None:
        store = Store()
        p, _ = persistence(self.dep, store, now=self.start + 10_000 * 60 * SEC)
        store.data[p.key] = '{"fmt":1,"id":{},"state":{"v":1'
        b = self.new_strategy()
        with self.assertLogs("strategy_state", "WARNING"):
            p.restore(b)
        fresh = self.new_strategy()
        self.feed(b, self.bars[:50])
        self.feed(fresh, self.bars[:50])
        self.assertEqual(b.export_state(), fresh.export_state())

    def test_two_process_lifetimes_through_the_redis_client(self) -> None:
        # what run_node does: attach() before the node runs, start() the saver, stop() at shutdown
        full = self.new_strategy()
        self.feed(full, self.bars)
        server = FakeRedisServer()
        try:
            kwargs = {"trader_id": "TRADER-001", "host": "127.0.0.1", "port": server.port}
            a = self.new_strategy()
            saver = strategy_state.attach(self.dep, a, password=None, **kwargs)
            assert saver is not None
            saver.start(interval=0.01)
            self.feed(a, self.bars[:150])
            saver.stop()  # shutdown: final snapshot
            self.assertEqual(len([c for c in server.commands if c[0].upper() == "SET"]) >= 1, True)
            b = self.new_strategy()
            saver_b = strategy_state.attach(self.dep, b, password=None, **kwargs)
            assert saver_b is not None
            self.feed(b, self.bars[:160])  # warm-up history, two bars newer than the stored one
            self.feed(b, self.bars[160:])
            self.assertEqual(b.export_state(), full.export_state())
            # a third start with a different deployment id finds nothing under its own key
            other = dict(self.dep, deployment_id="99999999-2222-3333-4444-555555555555")
            c = self.new_strategy()
            saver_c = strategy_state.attach(other, c, password=None, **kwargs)
            assert saver_c is not None
            self.assertIsNone(c.export_state())
            self.assertEqual(len(c._pst_snap or ()), 0)
        finally:
            server.close()

    def test_the_stored_document_is_small(self) -> None:
        store = Store()
        p, _ = persistence(self.dep, store, now=self.start + 10_000 * 60 * SEC)
        a = self.new_strategy()
        p.restore(a)
        self.feed(a, self.bars[:101])
        p.save()
        self.assertLess(len(store.data[p.key]), 800)


if __name__ == "__main__":
    unittest.main()
