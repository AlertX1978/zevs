"""
Host-side tests for Patch D69: the exit reason of a closed position survives a restart of the dashboard
(`exit_reasons.py`, its use in `state.py` and `consumer.py`).

No network. A fake Redis with the few commands the store uses (hash, sorted set, pipeline). Run from the
repository root: `python -m unittest discover -s dashboard -t . -v`.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from typing import Any
from unittest import mock

from dashboard import exit_reasons
from dashboard.config import load_config
from dashboard.consumer import StreamConsumer
from dashboard.exit_reasons import MAX_REASON_CHARS, ExitReasonBook, ExitReasonStore
from dashboard.state import DashboardState
from dashboard.test_journal import EPOCH1, HAVE_FASTAPI, FakeRedis
from dashboard.test_position_history import (
    NOW,
    SID,
    T0,
    closed,
    exit_message,
    fill,
    near_trade,
    opened,
    trade,
)

KEY = "trader-TRADER-001"
MAIN_KEY = "trader-MAINNET-001"
HASH = f"{KEY}:dashboard:exit_reasons"
INDEX = f"{HASH}:index"


class HashRedis(FakeRedis):
    """
    The journal's fake Redis plus the hash and range commands of the exit reason store.
    """

    def __init__(self) -> None:
        super().__init__()
        self.hashes: dict[str, dict[str, str]] = {}

    def _hset(self, key: str, field: str, value: str) -> int:
        self.hashes.setdefault(key, {})[field] = value
        return 1

    def _hdel(self, key: str, *fields: str) -> int:
        h = self.hashes.get(key, {})
        return sum(h.pop(f, None) is not None for f in fields)

    async def hmget(self, key: str, fields: list[str]) -> list[str | None]:
        self._check()
        return [self.hashes.get(key, {}).get(f) for f in fields]

    def _ordered(self, key: str) -> list[str]:
        z = self.zsets.get(key, {})
        return sorted(z, key=lambda m: (z[m], m))

    async def zrange(self, key: str, start: int, end: int) -> list[str]:  # type: ignore[override]
        self._check()
        members = self._ordered(key)
        n = len(members)
        lo = max(start + n, 0) if start < 0 else start
        hi = end + n if end < 0 else end
        return members[lo : hi + 1]

    async def zrangebyscore(
        self, key: str, low: Any, high: Any, start: int = 0, num: int | None = None
    ) -> list[str]:
        self._check()
        lo = float("-inf") if low == "-inf" else float(low)
        z = self.zsets.get(key, {})
        found = [m for m in self._ordered(key) if lo <= z[m] <= float(high)]
        return found[start : None if num is None else start + num]

    async def zcard(self, key: str) -> int:
        self._check()
        return len(self.zsets.get(key, {}))

    def keys(self) -> list[str]:
        return [*super().keys(), *self.hashes]


def make_state(*, store: bool = True) -> DashboardState:
    state = DashboardState(environment="demo", exit_reason_store=store)
    state.set_node_info("demo", True, EPOCH1, now=NOW)
    return state


def run(coro: Any) -> Any:
    return asyncio.run(coro)


class Rig:
    """
    One dashboard run: a state, its store and the Redis it uses. `tick()` is what the consumer's
    housekeeping does (read once, then write what changed).
    """

    def __init__(
        self, redis: HashRedis, *, key: str = KEY, store: bool = True, **limits: Any
    ) -> None:
        self.redis = redis
        self.state = make_state(store=store)
        self.store = ExitReasonStore(key, **limits)
        self.clock = 0.0

    def tick(self, now: float = NOW) -> None:
        self.clock += 1000.0
        entries = run(self.store.tick(self.redis, self.state.exit_book, now, self.clock))
        if entries is not None:
            self.state.restore_exit_reasons(entries)

    def settle(self, now: float = NOW) -> None:
        """
        Read the store, then write everything queued.
        """
        for _ in range(3):
            self.tick(now)

    @property
    def rows(self) -> list[dict[str, Any]]:
        return self.state.history.newest(50)


def stored(redis: HashRedis, key: str = HASH) -> dict[str, Any]:
    return {k: json.loads(v) for k, v in redis.hashes.get(key, {}).items()}


class TestStoredAndRestored(unittest.TestCase):
    def first_run(self) -> tuple[HashRedis, str]:
        redis = HashRedis()
        one = Rig(redis)
        one.settle()
        one.state.apply(exit_message(T0 + 150.9), now=T0 + 152)
        near_trade(one.state, now=T0 + 152)
        (row,) = one.rows
        self.assertEqual(row["exit_reason"], "stop loss (mark 1 s)")
        one.settle()
        return redis, row["id"]

    def test_a_reason_found_live_is_stored_and_comes_back_after_a_restart(self) -> None:
        redis, row_id = self.first_run()
        self.assertEqual(stored(redis), {row_id: {"r": "stop loss (mark 1 s)", "t": T0 + 151.0}})
        self.assertEqual(list(redis.zsets[INDEX]), [row_id])
        # the dashboard restarts: no telemetry entry is replayed, the close is
        two = Rig(redis)
        two.settle()
        near_trade(two.state)
        (row,) = two.rows
        self.assertEqual(row["id"], row_id)
        self.assertEqual(row["exit_reason"], "stop loss (mark 1 s)")

    def test_it_does_not_matter_whether_the_rows_or_the_store_arrive_first(self) -> None:
        redis, _ = self.first_run()
        two = Rig(redis)
        near_trade(two.state)  # the row first (no reason known yet) ...
        self.assertIsNone(two.rows[0]["exit_reason"])
        two.state.history.take_changed()
        two.settle()  # ... then the store is read
        self.assertEqual(two.rows[0]["exit_reason"], "stop loss (mark 1 s)")
        update = two.state.flush(NOW + 1)
        assert update is not None
        self.assertEqual(
            update["position_history"]["rows"][0]["exit_reason"], "stop loss (mark 1 s)"
        )

    def test_nothing_is_lost_over_two_restarts(self) -> None:
        redis, _ = self.first_run()
        for _ in range(2):
            nxt = Rig(redis)
            nxt.settle()
            near_trade(nxt.state)
            nxt.settle()
            self.assertEqual(nxt.rows[0]["exit_reason"], "stop loss (mark 1 s)")
        self.assertEqual(len(stored(redis)), 1)

    def test_a_row_the_store_does_not_know_stays_without_a_reason(self) -> None:
        redis, _ = self.first_run()
        two = Rig(redis)
        two.settle()
        trade(two.state, 5, T0 + 600, "1", tag="x")
        self.assertIsNone(two.rows[0]["exit_reason"])

    def test_a_restored_reason_survives_the_pairing_of_a_later_close(self) -> None:
        redis, _ = self.first_run()
        two = Rig(redis)
        two.settle()
        near_trade(two.state)
        trade(two.state, 5, T0 + 600, "1", tag="x")  # the same strategy closes again: pairing runs
        by_close = {r["ts_closed"]: r["exit_reason"] for r in two.rows}
        self.assertEqual(by_close[T0 + 151.0], "stop loss (mark 1 s)")
        self.assertIsNone(by_close[T0 + 660])
        # a second close one second after the restored one, and an exit entry nearer to IT: the pairing runs
        # over both rows, gives the entry to the nearer one and finds nothing for the restored one, which keeps
        # the reason it was stored with
        trade(two.state, 7, T0 + 92, "1", tag="y")  # closes at T0 + 152
        two.state.apply(exit_message(T0 + 152.2, text="take profit (mark 1 s)"), now=T0 + 153)
        by_close = {r["ts_closed"]: r["exit_reason"] for r in two.rows}
        self.assertEqual(by_close[T0 + 152.0], "take profit (mark 1 s)")
        self.assertEqual(by_close[T0 + 151.0], "stop loss (mark 1 s)")
        self.assertEqual(len(two.state.exit_book.restored), 1)

    def test_the_restored_reason_is_not_written_again(self) -> None:
        redis, _ = self.first_run()
        two = Rig(redis)
        two.settle()
        near_trade(two.state)
        two.settle()
        self.assertEqual(two.state.exit_book.pending, {})
        self.assertEqual(two.state.exit_book.written, 0)


class TestAClearedReasonIsForgotten(unittest.TestCase):
    """
    When the live pairing takes a reason away from a row (a closer close claims the entry), the store forgets it for that
    row, so a restart does not bring it back.
    """

    def run_one(self, redis: HashRedis) -> Rig:
        one = Rig(redis)
        one.settle()
        one.state.apply(exit_message(T0 + 150.9), now=T0 + 152)
        near_trade(one.state, now=T0 + 152)
        one.settle()
        self.assertEqual(len(stored(redis)), 1)
        # a second close of the strategy at +150.95 s is nearer to the entry (0.05 s against 0.1 s) and takes it
        trade(one.state, 7, T0 + 90.95, "1", tag="n")
        by_close = {r["ts_closed"]: r["exit_reason"] for r in one.rows}
        self.assertIsNone(by_close[T0 + 151.0])
        self.assertEqual(by_close[T0 + 150.95], "stop loss (mark 1 s)")
        one.settle()
        return one

    def test_the_store_forgets_a_reason_the_pairing_cleared(self) -> None:
        redis = HashRedis()
        self.run_one(redis)
        (kept,) = stored(redis)
        self.assertIn(":n-close-", kept)  # only the row that holds the reason now
        two = Rig(redis)
        two.settle()
        near_trade(two.state)
        trade(two.state, 7, T0 + 90.95, "1", tag="n")
        by_close = {r["ts_closed"]: r["exit_reason"] for r in two.rows}
        self.assertIsNone(by_close[T0 + 151.0])  # nothing restored for the row that lost it
        self.assertEqual(by_close[T0 + 150.95], "stop loss (mark 1 s)")

    def test_a_deletion_queued_before_the_first_load_never_erases_what_the_row_shows(self) -> None:
        redis = HashRedis()
        row_id = f"LINKUSDT-LINEAR.BYBIT-{SID}:c-close-{SID}-LINKUSDT-LINEAR.BYBIT-{T0 + 151.0}"
        redis.hashes[HASH] = {row_id: json.dumps({"r": "old stored reason", "t": T0 + 151.0})}
        redis.zsets[INDEX] = {row_id: T0 + 151.0}
        rig = Rig(redis)
        redis.fail = True
        rig.tick()  # the first read fails
        self.assertFalse(rig.state.exit_book.loaded)
        rig.state.apply(exit_message(T0 + 150.9), now=T0 + 152)
        near_trade(rig.state, now=T0 + 152)
        trade(
            rig.state, 7, T0 + 90.95, "1", tag="n"
        )  # the pairing clears the first row: a deletion is queued
        self.assertEqual(rig.state.exit_book.pending[row_id][0], None)
        redis.fail = False
        rig.settle()
        by_close = {r["ts_closed"]: r["exit_reason"] for r in rig.rows}
        self.assertEqual(by_close[T0 + 151.0], "old stored reason")  # the row shows it ...
        self.assertIn(row_id, stored(redis))  # ... and the store still has it
        self.assertEqual(stored(redis)[row_id]["r"], "old stored reason")


class TestLiveWins(unittest.TestCase):
    def seed(self, reason: str = "old stored reason") -> HashRedis:
        redis = HashRedis()
        row_id = f"LINKUSDT-LINEAR.BYBIT-{SID}:c-close-{SID}-LINKUSDT-LINEAR.BYBIT-{T0 + 151.0}"
        redis.hashes[HASH] = {row_id: json.dumps({"r": reason, "t": T0 + 151.0})}
        redis.zsets[INDEX] = {row_id: T0 + 151.0}
        return redis

    def test_a_reason_from_live_events_replaces_a_stored_one_and_is_stored(self) -> None:
        redis = self.seed()
        two = Rig(redis)
        two.settle()
        near_trade(two.state, now=T0 + 152)
        self.assertEqual(two.rows[0]["exit_reason"], "old stored reason")
        two.state.apply(exit_message(T0 + 150.9), now=T0 + 153)
        self.assertEqual(two.rows[0]["exit_reason"], "stop loss (mark 1 s)")
        two.settle()
        (doc,) = stored(redis).values()
        self.assertEqual(doc["r"], "stop loss (mark 1 s)")

    def test_a_stored_reason_never_replaces_one_found_live(self) -> None:
        redis = self.seed()
        two = Rig(redis)
        two.state.apply(exit_message(T0 + 150.9), now=T0 + 152)
        near_trade(two.state, now=T0 + 152)  # live reason first
        two.settle()  # the store is read after
        self.assertEqual(two.rows[0]["exit_reason"], "stop loss (mark 1 s)")
        two.settle()
        (doc,) = stored(redis).values()
        self.assertEqual(doc["r"], "stop loss (mark 1 s)")  # and the store learns it

    def test_a_stored_reason_never_fills_a_row_that_has_one(self) -> None:
        redis = self.seed()
        two = Rig(redis)
        two.state.apply(exit_message(T0 + 150.9, text="take profit"), now=T0 + 152)
        near_trade(two.state, now=T0 + 152)
        two.settle()
        self.assertEqual(two.rows[0]["exit_reason"], "take profit")
        self.assertEqual(two.state.exit_book.restored, set())

    def test_the_book_alone_never_decides_a_row_without_the_state(self) -> None:
        book = ExitReasonBook(enabled=True)
        book.stored["x"] = "stored"
        state = make_state()
        state.exit_book = book
        row = {"id": "x", "exit_reason": "live"}
        self.assertFalse(state._adopt_stored_reason(row))
        self.assertEqual(row["exit_reason"], "live")


class TestCapAndAge(unittest.TestCase):
    def fill_store(self, rig: Rig, count: int) -> list[str]:
        ids = []
        for i in range(count):
            row_id = f"P-{i:03d}:close-{i}"
            ids.append(row_id)
            rig.state.exit_book.note(row_id, f"reason {i}", T0 + i)
        rig.settle(T0 + count)
        return ids

    def test_the_oldest_go_past_the_cap(self) -> None:
        redis = HashRedis()
        rig = Rig(redis, max_stored=5)
        ids = self.fill_store(rig, 12)
        self.assertEqual(sorted(redis.zsets[INDEX]), ids[-5:])
        self.assertEqual(sorted(redis.hashes[HASH]), ids[-5:])  # the hash goes with the index

    def test_a_load_reads_no_more_than_the_cap(self) -> None:
        redis = HashRedis()
        rig = Rig(redis)
        ids = self.fill_store(rig, 12)
        small = Rig(redis, max_stored=4)
        small.settle(T0 + 12)
        self.assertEqual(sorted(small.state.exit_book.stored), ids[-4:])

    def test_a_reason_past_the_age_limit_is_dropped_from_the_store_and_not_loaded(self) -> None:
        redis = HashRedis()
        rig = Rig(redis, max_age_s=100.0)
        self.fill_store(rig, 6)  # closed at T0 .. T0 + 5, now = T0 + 6
        later = Rig(redis, max_age_s=100.0)
        later.settle(T0 + 103.5)  # ages: 103.5 - i: rows 0..3 are older than 100 s
        self.assertEqual(sorted(later.state.exit_book.stored), ["P-004:close-4", "P-005:close-5"])
        self.assertEqual(later.state.exit_book.ignored, 4)
        later.settle(T0 + 103.5)  # a trim round of the later run removes them from the store
        self.assertEqual(sorted(redis.hashes[HASH]), ["P-004:close-4", "P-005:close-5"])

    def test_the_queue_is_bounded_and_counts_what_it_dropped(self) -> None:
        book = ExitReasonBook(enabled=True, max_pending=3)
        for i in range(5):
            book.note(f"r{i}", "x", T0 + i)
        self.assertEqual(list(book.pending), ["r2", "r3", "r4"])
        self.assertEqual(book.dropped, 2)

    def test_the_limits_are_small_and_fixed(self) -> None:
        self.assertEqual(exit_reasons.MAX_STORED, 2000)
        self.assertEqual(exit_reasons.MAX_AGE_S, 30 * 86400.0)
        self.assertLessEqual(exit_reasons.MAX_PENDING, 1000)


class TestMalformed(unittest.TestCase):
    GOOD = "LINK:good"

    def test_bad_stored_values_are_ignored_and_the_good_one_is_kept(self) -> None:
        redis = HashRedis()
        now = T0 + 200
        bad = {
            "b1": "not json",
            "b2": json.dumps(["list"]),
            "b3": json.dumps({"t": T0}),
            "b4": json.dumps({"r": 5, "t": T0}),
            "b5": json.dumps({"r": "", "t": T0}),
            "b6": json.dumps({"r": "x" * (MAX_REASON_CHARS + 1), "t": T0}),
            "b7": json.dumps({"r": "stop\ud800", "t": T0}),
            "b8": json.dumps({"r": "ok", "t": "soon"}),
            "b9": '{"r": "ok", "t": Infinity}',
            "b10": '{"r": "ok", "t": NaN}',
            "b11": json.dumps({"r": "ok", "t": True}),
            "b12": "null",
            "b13": json.dumps({"r": "ok"}),
        }
        redis.hashes[HASH] = {**bad, self.GOOD: json.dumps({"r": "stop loss", "t": T0})}
        redis.zsets[INDEX] = dict.fromkeys(redis.hashes[HASH], T0)
        redis.zsets[INDEX]["missing"] = T0  # in the index, not in the hash
        rig = Rig(redis)
        rig.settle(now)
        self.assertEqual(rig.state.exit_book.stored, {self.GOOD: "stop loss"})
        self.assertEqual(rig.state.exit_book.ignored, len(bad) + 1)

    def test_a_malformed_reason_never_reaches_a_row(self) -> None:
        redis = HashRedis()
        row_id = f"LINKUSDT-LINEAR.BYBIT-{SID}:c-close-{SID}-LINKUSDT-LINEAR.BYBIT-{T0 + 151.0}"
        redis.hashes[HASH] = {row_id: json.dumps({"r": ["a"], "t": T0 + 151.0})}
        redis.zsets[INDEX] = {row_id: T0 + 151.0}
        rig = Rig(redis)
        rig.settle()
        near_trade(rig.state)
        self.assertIsNone(rig.rows[0]["exit_reason"])

    def test_a_reason_that_cannot_be_stored_is_not_queued(self) -> None:
        book = ExitReasonBook(enabled=True)
        for reason in ("", "   ", "a\ud800", "x" * (MAX_REASON_CHARS + 1)):
            book.note("r", reason, T0)
        book.note("", "ok", T0)
        book.note("x" * 1000, "ok", T0)
        book.note("r", "ok", float("inf"))
        book.note("r", "ok", "never")
        self.assertEqual(book.pending, {})

    def test_the_reason_is_trimmed_of_spaces_when_it_is_stored(self) -> None:
        book = ExitReasonBook(enabled=True)
        book.note("r", "  stop loss  ", T0)
        self.assertEqual(book.pending["r"], ("stop loss", T0))


class TestRedisDown(unittest.TestCase):
    def test_a_down_store_costs_a_counted_error_and_nothing_else(self) -> None:
        redis = HashRedis()
        rig = Rig(redis)
        rig.settle()
        near_trade(rig.state)
        rig.state.apply(exit_message(T0 + 150.9), now=T0 + 152)
        redis.fail = True
        rig.tick()
        rig.tick()
        book = rig.state.exit_book
        self.assertEqual(book.errors, 2)
        self.assertEqual(redis.keys(), [])  # nothing was written
        self.assertEqual(len(book.pending), 1)  # and the change is kept
        self.assertEqual(
            rig.rows[0]["exit_reason"], "stop loss (mark 1 s)"
        )  # the dashboard is fine
        redis.fail = False
        rig.settle()
        self.assertEqual(len(stored(redis)), 1)  # retried
        self.assertEqual(book.pending, {})

    def test_a_down_store_at_start_is_retried_and_the_book_stays_unloaded(self) -> None:
        redis = HashRedis()
        redis.fail = True
        rig = Rig(redis)
        rig.tick()
        self.assertFalse(rig.state.exit_book.loaded)
        self.assertEqual(rig.state.exit_book.errors, 1)
        redis.fail = False
        rig.tick()
        self.assertTrue(rig.state.exit_book.loaded)

    def test_a_store_that_hangs_is_given_up_after_the_time_limit(self) -> None:
        class Hangs(HashRedis):
            async def zrange(self, key: str, start: int, end: int) -> list[str]:  # type: ignore[override]
                await asyncio.sleep(30)
                return []

        rig = Rig(Hangs())
        original = exit_reasons.STORE_TIMEOUT_S
        exit_reasons.STORE_TIMEOUT_S = 0.05
        try:
            loop = asyncio.new_event_loop()
            try:
                start = loop.time()
                loop.run_until_complete(rig.store.tick(rig.redis, rig.state.exit_book, NOW, 1.0))
                took = loop.time() - start
            finally:
                loop.close()
        finally:
            exit_reasons.STORE_TIMEOUT_S = original
        self.assertLess(took, 2.0)
        self.assertEqual(rig.state.exit_book.errors, 1)

    def test_the_consumer_tick_never_raises_when_redis_is_down(self) -> None:
        cfg = load_config({"TRADER_ID": "TRADER-001"})
        consumer = StreamConsumer(cfg, make_state())
        redis = HashRedis()
        redis.fail = True
        run(consumer._exit_reason_tick(redis))
        self.assertEqual(consumer.state.exit_book.errors, 1)


class TestEnvironmentsDoNotMix(unittest.TestCase):
    def test_two_trader_ids_have_their_own_keys(self) -> None:
        redis = HashRedis()
        demo = Rig(redis, key=KEY)
        main = Rig(redis, key=MAIN_KEY)
        demo.settle()
        main.settle()
        demo.state.exit_book.note("P-1:c", "demo reason", T0)
        main.state.exit_book.note("P-1:c", "mainnet reason", T0)  # the same row id on purpose
        demo.settle()
        main.settle()
        self.assertEqual(stored(redis, HASH), {"P-1:c": {"r": "demo reason", "t": T0}})
        self.assertEqual(
            stored(redis, f"{MAIN_KEY}:dashboard:exit_reasons"),
            {"P-1:c": {"r": "mainnet reason", "t": T0}},
        )
        again_main = Rig(redis, key=MAIN_KEY)
        again_main.settle()
        self.assertEqual(again_main.state.exit_book.stored, {"P-1:c": "mainnet reason"})
        again_demo = Rig(redis, key=KEY)
        again_demo.settle()
        self.assertEqual(again_demo.state.exit_book.stored, {"P-1:c": "demo reason"})

    def test_only_its_own_keys_are_written(self) -> None:
        redis = HashRedis()
        redis.kv[f"{KEY}:platform:node_status"] = "x"
        rig = Rig(redis)
        rig.settle()
        near_trade(rig.state)
        rig.state.apply(exit_message(T0 + 150.9), now=T0 + 152)
        rig.settle()
        own = {HASH, INDEX}
        self.assertEqual(set(redis.keys()) - {f"{KEY}:platform:node_status"}, own)

    def test_the_consumer_uses_the_trader_key_of_its_config(self) -> None:
        for trader, expected in (("TRADER-001", KEY), ("MAINNET-001", MAIN_KEY)):
            cfg = load_config({"TRADER_ID": trader})
            consumer = StreamConsumer(cfg, make_state())
            assert consumer.exit_store is not None
            self.assertEqual(consumer.exit_store.hash_key, f"{expected}:dashboard:exit_reasons")

    def test_the_mainnet_monitor_stores_nothing_unless_it_is_asked_to(self) -> None:
        self.assertTrue(load_config({}).exit_reason_store)
        mainnet = {"TRADER_ID": "MAINNET-001", "DASHBOARD_PAPER_JOURNAL": "false"}
        self.assertFalse(load_config(mainnet).exit_reason_store)
        self.assertTrue(
            load_config({**mainnet, "DASHBOARD_EXIT_REASONS": "true"}).exit_reason_store
        )
        self.assertFalse(load_config({"DASHBOARD_EXIT_REASONS": "false"}).exit_reason_store)

    def test_a_disabled_state_queues_and_writes_nothing(self) -> None:
        redis = HashRedis()
        rig = Rig(redis, store=False)
        cfg = load_config({"TRADER_ID": "MAINNET-001", "DASHBOARD_PAPER_JOURNAL": "false"})
        consumer = StreamConsumer(cfg, rig.state)
        self.assertIsNone(consumer.exit_store)
        rig.state.apply(exit_message(T0 + 150.9), now=T0 + 152)
        near_trade(rig.state, now=T0 + 152)
        self.assertEqual(rig.rows[0]["exit_reason"], "stop loss (mark 1 s)")  # live still works
        run(consumer._exit_reason_tick(redis))
        rig.tick()
        self.assertEqual((redis.keys(), rig.state.exit_book.pending), ([], {}))
        self.assertEqual(run(rig.store.tick(redis, rig.state.exit_book, NOW, 0.0)), None)


@unittest.skipUnless(HAVE_FASTAPI, "needs the dashboard's dependencies")
class TestTheAppTurnsTheStoreOn(unittest.TestCase):
    def enabled(self, env: dict[str, str]) -> bool:
        from dashboard.app import create_app

        cfg = load_config({"TRADER_ID": "TRADER-001", **env})
        app = create_app(cfg, start_consumer=False, journal_client=HashRedis())
        return bool(app.state.dashboard.exit_book.enabled)

    def test_the_demo_dashboard_stores_and_the_mainnet_one_does_not(self) -> None:
        self.assertTrue(self.enabled({}))
        self.assertFalse(self.enabled({"DASHBOARD_PAPER_JOURNAL": "false"}))
        self.assertTrue(
            self.enabled({"DASHBOARD_PAPER_JOURNAL": "false", "DASHBOARD_EXIT_REASONS": "true"})
        )
        self.assertFalse(self.enabled({"DASHBOARD_EXIT_REASONS": "false"}))


class TestPaperReset(unittest.TestCase):
    def test_a_reset_clears_the_rows_and_the_restored_marks_but_not_the_store(self) -> None:
        redis = HashRedis()
        one = Rig(redis)
        one.settle()
        one.state.apply(exit_message(T0 + 150.9), now=T0 + 152)
        near_trade(one.state, now=T0 + 152)
        one.settle()
        two = Rig(redis)
        two.settle()
        near_trade(two.state)
        self.assertEqual(len(two.state.exit_book.restored), 1)
        two.state.reset_trading()
        self.assertEqual(len(two.state.history), 0)
        self.assertEqual(two.state.exit_book.restored, set())
        two.settle()
        self.assertEqual(len(stored(redis)), 1)  # nothing was deleted by the reset

    def test_a_new_run_never_takes_the_reason_of_the_discarded_one(self) -> None:
        redis = HashRedis()
        one = Rig(redis)
        one.settle()
        one.state.apply(exit_message(T0 + 150.9), now=T0 + 152)
        near_trade(one.state, now=T0 + 152)
        one.settle()
        # the new run closes a trade at the same instant: its close event has another id
        one.state.reset_trading()
        one.state.apply(fill(1, T0, "SELL", "1", "3", "0.1"), now=NOW)
        one.state.apply(opened(T0, "SHORT", "1", "3", tag="new"), now=NOW)
        one.state.apply(
            closed(T0 + 151.0, "1", tag="new", peak_quantity="1", avg_px_close="3"), now=NOW
        )
        self.assertIsNone(one.rows[0]["exit_reason"])


class TestConsumerWiring(unittest.TestCase):
    def test_housekeeping_reads_then_stores(self) -> None:
        cfg = load_config({"TRADER_ID": "TRADER-001"})
        state = make_state()
        consumer = StreamConsumer(cfg, state)
        redis = HashRedis()
        redis.kv[f"{KEY}:platform:node_status"] = json.dumps(
            {"environment": "demo", "paper": True, "trading_epoch": EPOCH1}
        )
        due = {"status": 0.0, "journal": 1e12}  # no key for the exit reasons: the consumer adds it
        run(consumer._housekeeping(redis, due))
        self.assertTrue(state.exit_book.loaded)
        state.apply(exit_message(T0 + 150.9), now=T0 + 152)
        near_trade(state, now=T0 + 152)
        due["exit_reasons"] = 0.0
        # the clock stands just after the trade: a reason older than 30 days is not stored
        with mock.patch("time.time", return_value=T0 + 160.0):
            run(consumer._housekeeping(redis, due))
        self.assertEqual(len(stored(redis)), 1)
        self.assertGreater(due["exit_reasons"], 0.0)


if __name__ == "__main__":
    unittest.main()
