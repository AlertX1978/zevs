"""
Host-side tests for the paper session journal (Patch D18): `journal.py`, its wiring into the state
and the consumer, and the read-only `/api/paper-sessions` endpoints.

No Redis, no network: `FakeRedis` implements the few commands the store uses.

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`.

"""

from __future__ import annotations

import asyncio
import json
import unittest
from typing import Any

from dashboard.config import load_config
from dashboard.consumer import StreamConsumer
from dashboard.journal import (
    MAX_ORDER_RECORDS,
    MAX_RECORDS,
    JournalStore,
    PaperJournal,
    end_reason,
    parse_paper_epoch,
)
from dashboard.state import DashboardState

try:
    import fastapi  # noqa: F401

    HAVE_FASTAPI = True
except ImportError:  # the host running the tests may lack the dashboard's dependencies
    HAVE_FASTAPI = False

RUN1 = 1768474200
EPOCH1 = f"demo:pe-aaaa-bbbb:{RUN1}"
EPOCH2 = f"demo:pe-aaaa-bbbb:{RUN1 + 1000}"  # same paper account, new run: a node restart
EPOCH3 = f"demo:pe-cccc-dddd:{RUN1 + 2000}"  # another paper account: a reset
NOW = RUN1 + 700.0
INST = "BTCUSDT-LINEAR.BYBIT"
PID = f"{INST}-GraphStrategy-000"
TRADER = "trader-TRADER-001"


def ns(seconds: float) -> int:
    return int(seconds * 1e9)


class FakePipeline:
    def __init__(self, redis: FakeRedis) -> None:
        self.redis, self.calls = redis, []

    def __getattr__(self, name: str) -> Any:
        def queue(*args: Any) -> FakePipeline:
            self.calls.append((name, args))
            return self

        return queue

    async def execute(self) -> list[Any]:
        if self.redis.fail:
            raise ConnectionError("redis down")
        return [getattr(self.redis, "_" + n)(*a) for n, a in self.calls]


class FakeRedis:
    """
    The Redis commands of the journal store, in memory (sync internals, async surface).
    """

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.fail = False

    def pipeline(self, transaction: bool = True) -> FakePipeline:
        return FakePipeline(self)

    def _set(self, key: str, value: str) -> bool:
        self.kv[key] = value
        return True

    def _delete(self, *keys: str) -> int:
        n = 0
        for key in keys:
            n += (self.kv.pop(key, None) is not None) + (self.lists.pop(key, None) is not None)
        return n

    def _rpush(self, key: str, *values: str) -> int:
        self.lists.setdefault(key, []).extend(values)
        return len(self.lists[key])

    def _zadd(self, key: str, mapping: dict[str, float]) -> int:
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    def _zrem(self, key: str, *members: str) -> int:
        z = self.zsets.get(key, {})
        return sum(z.pop(m, None) is not None for m in members)

    def _check(self) -> None:
        if self.fail:
            raise ConnectionError("redis down")

    async def get(self, key: str) -> str | None:
        self._check()
        return self.kv.get(key)

    async def set(self, key: str, value: str) -> bool:
        self._check()
        return self._set(key, value)

    async def delete(self, *keys: str) -> int:
        self._check()
        return self._delete(*keys)

    async def exists(self, key: str) -> int:
        return int(key in self.kv)

    async def mget(self, keys: list[str]) -> list[str | None]:
        self._check()
        return [self.kv.get(k) for k in keys]

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        self._check()
        return list(self.lists.get(key, []))

    async def zscore(self, key: str, member: str) -> float | None:
        return self.zsets.get(key, {}).get(member)

    async def zrange(self, key: str, start: int, end: int) -> list[str]:
        self._check()
        z = self.zsets.get(key, {})
        return sorted(z, key=lambda m: z[m])

    async def zrevrange(self, key: str, start: int, end: int) -> list[str]:
        members = list(reversed(await self.zrange(key, 0, -1)))
        return members[start : None if end == -1 else end + 1]

    def keys(self) -> list[str]:
        return [*self.kv, *self.lists, *self.zsets]


# ------------------------------------------------------------------------------------ events


def account(ts: float, total: str = "10000") -> dict[str, Any]:
    return {
        "kind": "account",
        "account_id": "BYBIT-PAPER-001",
        "account_type": "MARGIN",
        "base_currency": "USDT",
        "balances": [{"currency": "USDT", "total": total, "locked": "0", "free": total}],
        "margins": [],
        "is_reported": False,
        "ts_event": ns(ts),
    }


def order(name: str, n: int, ts: float, **extra: Any) -> dict[str, Any]:
    return {
        "kind": "order",
        "event": name,
        "client_order_id": f"O-{n}",
        "instrument_id": INST,
        "strategy_id": "GraphStrategy-000",
        "side": "BUY",
        "order_type": "MARKET",
        "quantity": "0.05",
        "event_id": f"ev-{name}-{n}",
        "ts_event": ns(ts),
        **extra,
    }


def fill(n: int, ts: float) -> dict[str, Any]:
    return order(
        "Filled",
        n,
        ts,
        last_qty="0.05",
        last_px="70000",
        trade_id=f"T-{n}",
        commission={"amount": "1.925", "currency": "USDT"},
    )


def position(name: str, ts: float, **extra: Any) -> dict[str, Any]:
    return {
        "kind": "position",
        "event": name,
        "position_id": PID,
        "instrument_id": INST,
        "strategy_id": "GraphStrategy-000",
        "side": "LONG",
        "signed_qty": "0.05",
        "quantity": "0.05",
        "avg_px_open": "70000",
        "last_px": "70000",
        "currency": "USDT",
        "event_id": f"p-{name}-{int(ts)}",
        "ts_event": ns(ts),
        **extra,
    }


def mark(value: str, ts: float) -> dict[str, Any]:
    return {"kind": "mark", "instrument_id": INST, "value": value, "ts_event": ns(ts)}


def report(**over: Any) -> dict[str, Any]:
    return {
        "v": 1,
        "paper": True,
        "epoch": "pe-aaaa-bbbb",
        "currency": "USDT",
        "balance": "9998.075",
        "unrealized": "55.5",
        "equity": "10053.575",
        "positions": [
            {
                "instrument_id": INST,
                "side": "LONG",
                "quantity": "0.05",
                "avg_px_open": "70000",
                "last_px": "71110",
                "unrealized": "55.5",
            }
        ],
        "updated_at": RUN1 + 600.0,
        **over,
    }


class Rig:
    """
    A dashboard state wired to a journal and a store on a fake Redis (one "dashboard process").
    """

    def __init__(self, redis: FakeRedis, *, load: bool = True, **store_kw: Any) -> None:
        self.redis = redis
        self.journal = PaperJournal()
        self.state = DashboardState(environment="demo", journal=self.journal)
        self.store = JournalStore(TRADER, self.journal, **store_kw)
        if load:
            self.run(self.store.load(redis))

    @staticmethod
    def run(coro: Any) -> Any:
        return asyncio.run(coro)

    def epoch(
        self, epoch: str, now: float = NOW, *, paper: bool = True, child: float | None = None
    ) -> None:
        env = "demo" if paper else epoch
        self.state.set_node_info(env, paper, epoch, now=now, child_started_at=child)

    def feed(self, *events: dict[str, Any], now: float = NOW) -> None:
        for event in events:
            self.state.apply(event, now=now)

    def flush(self) -> None:
        self.run(self.store.flush(self.redis))

    def records(self, sid: str) -> list[dict[str, Any]]:
        return [
            json.loads(x)
            for x in self.redis.lists.get(f"{TRADER}:dashboard:paper_journal:rec:{sid}", [])
        ]

    def current(self) -> dict[str, Any] | None:
        raw = self.redis.kv.get(f"{TRADER}:dashboard:paper_journal:current")
        return json.loads(raw) if raw else None

    def sessions(self) -> list[dict[str, Any]]:
        return self.run(self.store.list_sessions(self.redis))

    def trade_day(self, now: float = NOW) -> None:
        """
        A small realistic paper session: balance, an order, a fill, a position opened.
        """
        self.feed(
            account(RUN1 + 5),
            order("Initialized", 1, RUN1 + 10),
            order("Accepted", 1, RUN1 + 11),
            fill(1, RUN1 + 12),
            position("PositionOpened", RUN1 + 12),
            mark("71110", RUN1 + 20),
            now=now,
        )


class TestEpochHelpers(unittest.TestCase):
    def test_parse_paper_epoch(self) -> None:
        self.assertEqual(parse_paper_epoch(EPOCH1), ("pe-aaaa-bbbb", str(RUN1)))
        for bad in (None, "", "demo", "testnet", "mainnet", "demo:", "demo:x", "demo::5"):
            self.assertIsNone(parse_paper_epoch(bad), bad)

    def test_end_reason(self) -> None:
        self.assertEqual(end_reason(EPOCH1, EPOCH2), "node_restart")
        self.assertEqual(end_reason(EPOCH1, EPOCH3), "paper_reset")
        self.assertEqual(end_reason(EPOCH1, "testnet"), "mode_switch")
        self.assertEqual(end_reason(EPOCH1, None), "mode_switch")


class TestRecording(unittest.TestCase):
    def test_a_paper_epoch_is_recorded_as_it_arrives(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1)
        rig.trade_day()
        rig.flush()
        live = rig.current()
        assert live is not None
        self.assertEqual(live["epoch"], EPOCH1)
        self.assertEqual(live["started_at"], RUN1)  # the node's run id is its start time
        self.assertEqual(live["fills"], 1)
        self.assertEqual(live["fees"], {"USDT": "1.925"})
        self.assertEqual(live["strategies"], ["GraphStrategy-000"])
        self.assertEqual(live["start_balance"]["total"], "10000")
        self.assertIn(PID, live["open_positions"])
        kinds = [r["k"] for r in rig.records(live["sid"])]
        self.assertEqual(kinds, ["balance", "order", "order", "fill", "position"])
        fill_rec = rig.records(live["sid"])[3]
        self.assertEqual(
            (fill_rec["instrument_id"], fill_rec["side"], fill_rec["qty"], fill_rec["px"]),
            (INST, "BUY", "0.05", "70000"),
        )
        self.assertEqual(fill_rec["fee"], {"amount": "1.925", "currency": "USDT"})
        self.assertEqual(fill_rec["strategy_id"], "GraphStrategy-000")
        self.assertEqual(rig.sessions(), [])  # not finished yet: the live session stays as today

    def test_balance_snapshots_are_sparse_but_the_end_balance_is_exact(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1)
        rig.feed(account(RUN1 + 5, "10000"), account(RUN1 + 6, "9990"), account(RUN1 + 60, "9980"))
        rig.flush()
        live = rig.current()
        assert live is not None
        self.assertEqual([r["k"] for r in rig.records(live["sid"])], ["balance", "balance"])
        self.assertEqual(live["end_balance"]["total"], "9980")
        self.assertEqual(live["start_balance"]["total"], "10000")

    def test_cache_snapshot_events_are_not_recorded(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1)
        rig.state.apply(account(RUN1 + 5), now=NOW, source="cache")
        rig.state.apply(fill(1, RUN1 + 12), now=NOW, source="cache")
        rig.flush()
        live = rig.current()
        assert live is not None
        self.assertEqual(rig.records(live["sid"]), [])

    def test_a_closed_position_is_a_trade_with_its_realized_pnl(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1)
        rig.trade_day()
        rig.feed(
            fill(2, RUN1 + 30),
            position(
                "PositionClosed",
                RUN1 + 30,
                side="FLAT",
                quantity="0",
                avg_px_close="70500",
                realized_pnl={"amount": "23.075", "currency": "USDT"},
            ),
        )
        rig.epoch(EPOCH2, NOW + 50)
        rig.flush()
        (summary,) = rig.sessions()
        self.assertEqual((summary["trades"], summary["fills"]), (1, 2))
        self.assertEqual(summary["realized_pnl"], {"USDT": "23.075"})
        self.assertEqual(summary["closed_by_restart"], [])
        detail = rig.run(rig.store.get_session(rig.redis, summary["sid"]))
        (trade,) = detail["trades"]
        self.assertEqual(
            (trade["side"], trade["qty"], trade["avg_px_open"], trade["avg_px_close"]),
            ("LONG", "0.05", "70000", "70500"),
        )
        self.assertEqual(trade["realized_pnl"], {"amount": "23.075", "currency": "USDT"})
        self.assertEqual(len(detail["fills"]), 2)

    def test_events_before_the_status_and_the_stored_session_are_known_are_held(self) -> None:
        rig = Rig(FakeRedis(), load=False)
        rig.trade_day()  # replayed before the node's epoch and the store are known
        rig.epoch(EPOCH1)
        self.assertIsNone(rig.journal.current)  # still waiting for the store
        rig.run(rig.store.load(rig.redis))
        rig.flush()
        live = rig.current()
        assert live is not None
        self.assertEqual(live["fills"], 1)
        self.assertEqual(len(rig.records(live["sid"])), 5)

    def test_events_older_than_the_node_run_are_not_taken_into_the_new_session(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1)
        rig.feed(fill(9, RUN1 - 500), position("PositionOpened", RUN1 - 400))
        rig.flush()
        live = rig.current()
        assert live is not None
        self.assertEqual((live["fills"], rig.records(live["sid"])), (0, []))


class TestFinalizing(unittest.TestCase):
    def finished(self, new_epoch: str, **report_over: Any) -> dict[str, Any]:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1)
        rig.trade_day()
        if report_over is not None and report_over.get("use") is not False:
            rig.journal.note_report(report(), NOW)
        rig.epoch(new_epoch, NOW + 90)
        rig.flush()
        (summary,) = rig.sessions()
        return summary

    def test_open_positions_are_closed_by_the_restart_at_the_nodes_last_price(self) -> None:
        summary = self.finished(EPOCH2)
        self.assertEqual(summary["end_reason"], "node_restart")
        self.assertEqual(summary["started_at"], RUN1)
        (closed,) = summary["closed_by_restart"]
        self.assertEqual(closed["instrument_id"], INST)
        self.assertEqual(closed["close_px"], "71110")
        self.assertEqual(closed["pnl"], {"amount": "55.5", "currency": "USDT"})
        self.assertEqual(closed["source"], "node_paper_state")
        self.assertIn("closed by restart", closed["note"])
        self.assertFalse(summary["end_estimated"])
        self.assertEqual(summary["end_equity"], {"currency": "USDT", "total": "10053.575"})
        self.assertEqual(summary["end_balance"]["total"], "10000")

    def test_without_the_nodes_state_it_is_an_estimate_from_the_last_mark(self) -> None:
        summary = self.finished(EPOCH2, use=False)
        (closed,) = summary["closed_by_restart"]
        self.assertEqual(closed["source"], "estimate")
        self.assertEqual(closed["close_px"], "71110")
        self.assertEqual(closed["pnl"]["amount"], "55.5000")  # (71110 - 70000) * 0.05
        self.assertTrue(summary["end_estimated"])
        self.assertIsNone(summary["end_equity"])

    def test_a_report_of_another_paper_account_is_not_used(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1)
        rig.trade_day()
        rig.journal.note_report(report(epoch="somebody-else"), NOW)
        rig.journal.note_report(
            report(updated_at=RUN1 - 9999), NOW
        )  # an earlier run of the account
        rig.epoch(EPOCH2, NOW + 90)
        rig.flush()
        self.assertEqual(rig.sessions()[0]["closed_by_restart"][0]["source"], "estimate")

    def test_the_reason_follows_what_changed(self) -> None:
        self.assertEqual(self.finished(EPOCH3)["end_reason"], "paper_reset")
        self.assertEqual(self.finished("testnet")["end_reason"], "mode_switch")

    def test_the_dashboard_state_is_cleared_but_the_session_survives(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1)
        rig.trade_day()
        rig.epoch(EPOCH2, NOW + 90)
        self.assertEqual(rig.state.positions, {})  # the Monitor starts clean, as before
        rig.flush()
        self.assertEqual(len(rig.sessions()), 1)
        live = rig.current()
        assert live is not None
        self.assertEqual(live["epoch"], EPOCH2)  # and the new session is live
        self.assertEqual(live["fills"], 0)

    def test_the_end_time_is_the_last_time_the_node_was_heard(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1, RUN1 + 10)
        rig.trade_day(now=RUN1 + 100)
        rig.state.apply({"kind": "heartbeat", "ts_event": ns(RUN1 + 300)}, now=RUN1 + 300)
        rig.epoch(EPOCH2, NOW + 5000)
        rig.flush()
        self.assertEqual(rig.sessions()[0]["ended_at"], RUN1 + 300)

    def test_a_session_without_any_trading_activity_is_not_kept(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1)
        rig.feed(account(RUN1 + 5))
        rig.epoch(EPOCH2, NOW + 90)
        rig.flush()
        self.assertEqual(rig.sessions(), [])
        self.assertEqual([k for k in rig.redis.keys() if ":rec:" in k or ":meta:" in k], [])

    def test_real_modes_record_nothing_and_leaving_paper_closes_the_session(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch("testnet", paper=False)
        rig.trade_day()
        rig.flush()
        self.assertEqual(rig.redis.keys(), [])
        rig.epoch(EPOCH1, NOW + 1)
        rig.trade_day()
        rig.epoch("mainnet", NOW + 99, paper=False)
        rig.trade_day()  # real fills after the switch: not recorded anywhere
        rig.flush()
        (summary,) = rig.sessions()
        self.assertEqual((summary["end_reason"], summary["fills"]), ("mode_switch", 1))
        self.assertIsNone(rig.current())
        self.assertEqual(len(rig.records(summary["sid"])), 5)

    def test_a_dashboard_that_was_down_during_the_restart_closes_the_old_session_late(self) -> None:
        redis = FakeRedis()
        first = Rig(redis)
        first.epoch(EPOCH1, RUN1 + 10)
        first.trade_day(now=RUN1 + 100)
        first.journal.note_report(report(), NOW)
        first.state.apply({"kind": "heartbeat", "ts_event": ns(RUN1 + 400)}, now=RUN1 + 400)
        first.flush()
        # a new dashboard process starts after the node restarted
        second = Rig(redis, load=False)
        second.epoch(EPOCH2, NOW + 3000)
        second.run(second.store.load(redis))
        second.flush()
        (summary,) = second.sessions()
        self.assertTrue(summary["end_detected_late"])
        self.assertEqual(summary["ended_at"], RUN1 + 400)
        self.assertEqual(summary["closed_by_restart"][0]["source"], "node_paper_state")
        live = second.current()
        assert live is not None
        self.assertEqual(live["epoch"], EPOCH2)


class TestNoDoubleRecording(unittest.TestCase):
    def test_the_same_events_twice_in_one_process(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1)
        rig.trade_day()
        rig.trade_day()  # a stream re-seed delivers them again
        rig.flush()
        live = rig.current()
        assert live is not None
        self.assertEqual((live["fills"], len(rig.records(live["sid"]))), (1, 5))

    def test_a_dashboard_restart_followed_by_the_seed_replay(self) -> None:
        redis = FakeRedis()
        first = Rig(redis)
        first.epoch(EPOCH1)
        first.trade_day()
        first.feed(fill(2, RUN1 + 40), position("PositionChanged", RUN1 + 40, quantity="0.1"))
        first.flush()
        before = first.records(first.current()["sid"])  # type: ignore[index]

        second = Rig(redis)  # new process: empty state, loads the live session
        second.epoch(EPOCH1)
        self.assertEqual(second.journal.current.meta["fills"], 2)  # type: ignore[union-attr]
        second.trade_day()  # the seed replays what is still in the Redis streams
        second.feed(fill(2, RUN1 + 40), position("PositionChanged", RUN1 + 40, quantity="0.1"))
        second.flush()
        live = second.current()
        assert live is not None
        self.assertEqual(live["fills"], 2)
        self.assertEqual(second.records(live["sid"]), before)
        self.assertEqual(live["fees"], {"USDT": "3.850"})

        # ...and a genuinely new event after the replay is recorded
        second.feed(fill(3, RUN1 + 50))
        second.flush()
        self.assertEqual(second.current()["fills"], 3)  # type: ignore[index]
        self.assertEqual(len(second.records(live["sid"])), len(before) + 1)

    def test_a_balance_replay_is_ignored(self) -> None:
        redis = FakeRedis()
        first = Rig(redis)
        first.epoch(EPOCH1)
        first.feed(account(RUN1 + 5), account(RUN1 + 50, "9900"))
        first.flush()
        second = Rig(redis)
        second.epoch(EPOCH1)
        second.feed(account(RUN1 + 5), account(RUN1 + 50, "9900"))
        second.flush()
        live = second.current()
        assert live is not None
        self.assertEqual(len(second.records(live["sid"])), 2)

    def test_a_failed_store_is_retried_without_losing_or_repeating_records(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1)
        rig.trade_day()
        rig.redis.fail = True
        with self.assertRaises(ConnectionError):
            rig.flush()
        rig.feed(fill(2, RUN1 + 40))
        rig.redis.fail = False
        rig.flush()
        rig.flush()  # nothing left to store
        live = rig.current()
        assert live is not None
        self.assertEqual(len(rig.records(live["sid"])), 6)


class TestRetention(unittest.TestCase):
    def run_sessions(self, count: int, **store_kw: Any) -> Rig:
        rig = Rig(FakeRedis(), **store_kw)
        for i in range(count):
            epoch = f"demo:pe-aaaa-bbbb:{RUN1 + i * 100}"
            rig.epoch(epoch, NOW + i * 100)
            rig.feed(
                {**fill(i, RUN1 + i * 100 + 5), "event_id": f"f-{i}"},
                {**position("PositionOpened", RUN1 + i * 100 + 6), "event_id": f"p-{i}"},
            )
            rig.flush()
        rig.epoch("testnet", NOW + count * 100, paper=False)
        rig.flush()
        return rig

    def test_only_the_newest_30_sessions_are_kept_and_their_keys_removed(self) -> None:
        rig = self.run_sessions(34)
        sessions = rig.sessions()
        self.assertEqual(len(sessions), 30)
        starts = [s["started_at"] for s in sessions]
        self.assertEqual(starts, sorted(starts, reverse=True))  # newest first
        self.assertEqual(starts[0], RUN1 + 33 * 100)
        self.assertEqual(len(rig.redis.zsets[f"{TRADER}:dashboard:paper_journal:index"]), 30)
        self.assertEqual(len([k for k in rig.redis.lists if ":rec:" in k]), 30)
        self.assertEqual(len([k for k in rig.redis.kv if ":meta:" in k]), 30)

    def test_the_total_size_cap_drops_the_oldest(self) -> None:
        rig = self.run_sessions(6, max_total_bytes=1500)
        sessions = rig.sessions()
        self.assertTrue(1 <= len(sessions) < 6)
        self.assertEqual(sessions[0]["started_at"], RUN1 + 500)  # the newest always stays

    def test_events_per_session_are_capped_and_flagged_but_the_counters_stay_exact(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1)
        rig.feed(account(RUN1 + 5))
        for i in range(MAX_ORDER_RECORDS + 200):
            rig.feed({**order("Accepted", i, RUN1 + 10 + i / 100), "event_id": f"o-{i}"})
        for i in range(MAX_RECORDS):
            rig.feed({**fill(100000 + i, RUN1 + 100 + i / 100), "event_id": f"f-{i}"})
        rig.epoch(EPOCH2, NOW + 90)
        rig.flush()
        (summary,) = rig.sessions()
        self.assertTrue(summary["truncated"])
        self.assertEqual(summary["records"], MAX_RECORDS)
        self.assertEqual(summary["fills"], MAX_RECORDS)  # the fill counter is not capped
        records = rig.records(summary["sid"])
        self.assertEqual(len(records), MAX_RECORDS)
        self.assertEqual(sum(r["k"] == "order" for r in records), MAX_ORDER_RECORDS)
        detail = rig.run(rig.store.get_session(rig.redis, summary["sid"], 50))
        self.assertEqual(len(detail["events"]), 50)
        self.assertEqual(detail["events_total"], MAX_RECORDS - 1)


class TestConsumerWiring(unittest.TestCase):
    def consumer(self) -> StreamConsumer:
        cfg = load_config({"TRADER_ID": "TRADER-001"})
        state = DashboardState(environment="demo", journal=PaperJournal())
        return StreamConsumer(cfg, state)

    def test_tick_loads_polls_the_node_paper_state_and_stores(self) -> None:
        consumer = self.consumer()
        redis = FakeRedis()
        redis.kv[f"{TRADER}:platform:paper_account"] = json.dumps(report())
        state = consumer.state
        state.set_node_info("demo", True, EPOCH1, now=NOW)
        asyncio.run(consumer._journal_tick(redis))
        self.assertTrue(state.journal.loaded)  # type: ignore[union-attr]
        state.apply(fill(1, RUN1 + 12), now=NOW)
        state.apply(position("PositionOpened", RUN1 + 12), now=NOW)
        asyncio.run(consumer._journal_tick(redis))
        live = json.loads(redis.kv[f"{TRADER}:dashboard:paper_journal:current"])
        self.assertEqual(live["report"]["equity"], "10053.575")
        self.assertEqual(live["fills"], 1)

    def test_a_storage_failure_never_raises_into_the_stream_loop(self) -> None:
        consumer = self.consumer()
        redis = FakeRedis()
        redis.fail = True
        consumer.state.set_node_info("demo", True, EPOCH1, now=NOW)
        asyncio.run(consumer._journal_tick(redis))
        asyncio.run(consumer._journal_tick(redis))
        self.assertFalse(consumer.state.journal.loaded)  # type: ignore[union-attr]
        redis.fail = False
        asyncio.run(consumer._journal_tick(redis))
        self.assertTrue(consumer.state.journal.loaded)  # type: ignore[union-attr]

    def test_the_only_writes_are_below_the_journal_namespace(self) -> None:
        consumer = self.consumer()
        redis = FakeRedis()
        consumer.state.set_node_info("demo", True, EPOCH1, now=NOW)
        asyncio.run(consumer._journal_tick(redis))
        consumer.state.apply(fill(1, RUN1 + 12), now=NOW)
        consumer.state.set_node_info("demo", True, EPOCH2, now=NOW + 90)
        asyncio.run(consumer._journal_tick(redis))
        self.assertTrue(redis.keys())
        for key in redis.keys():
            self.assertTrue(key.startswith(f"{TRADER}:dashboard:paper_journal:"), key)


async def asgi_get(
    app: Any, path: str, query: str = "", host: str = "localhost"
) -> tuple[int, Any]:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": [(b"host", host.encode())],
        "client": ("127.0.0.1", 5000),
        "server": ("localhost", 80),
    }
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    try:
        return status, json.loads(body)
    except ValueError:
        return status, body


@unittest.skipUnless(HAVE_FASTAPI, "needs the dashboard's dependencies (run in the image)")
class TestEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        from dashboard.app import create_app

        self.rig = Rig(FakeRedis())
        self.rig.epoch(EPOCH1)
        self.rig.trade_day()
        self.rig.journal.note_report(report(), NOW)
        self.rig.epoch(EPOCH2, NOW + 90)
        self.rig.flush()
        self.sid = self.rig.sessions()[0]["sid"]
        self.app = create_app(load_config({}), start_consumer=False, journal_client=self.rig.redis)

    def get(self, path: str, query: str = "", host: str = "localhost") -> tuple[int, Any]:
        return asyncio.run(asgi_get(self.app, path, query, host))

    def test_the_list_is_newest_first_with_summaries(self) -> None:
        status, body = self.get("/api/paper-sessions")
        self.assertEqual(status, 200)
        self.assertEqual(body["max_sessions"], 30)
        (item,) = body["sessions"]
        self.assertEqual(item["sid"], self.sid)
        for key in (
            "started_at",
            "ended_at",
            "end_reason",
            "strategies",
            "fills",
            "trades",
            "realized_pnl",
            "start_balance",
            "end_balance",
            "closed_by_restart",
        ):
            self.assertIn(key, item)
        for internal in ("recent_eids", "open_positions", "report", "bytes"):
            self.assertNotIn(internal, item)

    def test_the_detail_has_fills_trades_and_events(self) -> None:
        status, body = self.get(f"/api/paper-sessions/{self.sid}")
        self.assertEqual(status, 200)
        self.assertEqual(body["session"]["sid"], self.sid)
        self.assertEqual(len(body["fills"]), 1)
        self.assertEqual(body["trades"], [])
        self.assertEqual([e["k"] for e in body["events"]], ["order", "order", "fill", "position"])
        self.assertEqual(len(body["balances"]), 1)
        status, body = self.get(f"/api/paper-sessions/{self.sid}", "events=2")
        self.assertEqual((status, len(body["events"]), body["events_total"]), (200, 2, 4))

    def test_bad_input_and_unknown_sessions(self) -> None:
        self.assertEqual(self.get("/api/paper-sessions/not-a-session")[0], 422)
        self.assertEqual(self.get("/api/paper-sessions/..%2Fsecret")[0], 422)
        self.assertEqual(self.get(f"/api/paper-sessions/{self.sid}", "events=0")[0], 422)
        self.assertEqual(self.get(f"/api/paper-sessions/{self.sid}", "events=99999")[0], 422)
        self.assertEqual(self.get("/api/paper-sessions/1768474200-nothere")[0], 404)

    def test_redis_trouble_is_a_503_without_details(self) -> None:
        self.rig.redis.fail = True
        status, body = self.get("/api/paper-sessions")
        self.assertEqual(status, 503)
        self.assertNotIn("redis down", json.dumps(body))
        self.assertEqual(self.get(f"/api/paper-sessions/{self.sid}")[0], 503)

    def test_read_only_and_behind_the_host_guard(self) -> None:
        from dashboard.app import create_app

        scope_methods = {
            route.path: sorted(route.methods or ())
            for route in create_app(load_config({}), start_consumer=False).routes
            if route.path.startswith("/api/paper-sessions")  # type: ignore[attr-defined]
        }
        self.assertEqual(
            scope_methods,
            {
                "/api/paper-sessions": ["GET"],
                "/api/paper-sessions/{sid}": ["GET"],
            },
        )
        self.assertEqual(self.get("/api/paper-sessions", host="evil.example")[0], 400)
        self.assertEqual(self.get(f"/api/paper-sessions/{self.sid}", host="evil.example")[0], 400)


class TestNextRunBeforeTheFlip(unittest.TestCase):
    """
    The node purges its streams and starts the next run BEFORE the new trading epoch is published;
    the dashboard follows the streams meanwhile. The supervisor reports the new process start.
    """

    CHILD2 = RUN1 + 992  # the next process started a few seconds before its run id

    def new_run_events(self) -> list[dict[str, Any]]:
        return [
            account(RUN1 + 1005, "10055"),
            order("Initialized", 2, RUN1 + 1006),
            fill(2, RUN1 + 1010),
            position(
                "PositionOpened", RUN1 + 1010, side="SHORT", quantity="0.2", avg_px_open="69000"
            ),
        ]

    def test_events_of_the_next_run_do_not_enter_the_ending_session(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1, RUN1 + 10)
        rig.trade_day(now=RUN1 + 100)
        rig.state.apply({"kind": "heartbeat", "ts_event": ns(RUN1 + 300)}, now=RUN1 + 300)
        rig.flush()
        rig.epoch(EPOCH1, RUN1 + 995, child=self.CHILD2)  # the status names a newer process
        self.assertEqual(rig.journal.current.meta["sealed_at"], self.CHILD2)  # type: ignore[union-attr]
        rig.state.apply({"kind": "heartbeat", "ts_event": ns(RUN1 + 1001)}, now=RUN1 + 1001)
        rig.feed(*self.new_run_events(), now=RUN1 + 1010)
        rig.epoch(EPOCH2, RUN1 + 1020, child=self.CHILD2)
        rig.feed(*self.new_run_events(), now=RUN1 + 1021)  # the normal reseed replay
        rig.flush()
        (old,) = rig.sessions()
        self.assertEqual(old["fills"], 1)
        self.assertEqual(old["end_reason"], "node_restart")
        (closed,) = old["closed_by_restart"]
        self.assertEqual((closed["side"], closed["quantity"]), ("LONG", "0.05"))
        self.assertEqual(closed["pnl"], {"amount": "55.5000", "currency": "USDT"})
        self.assertEqual(old["end_balance"]["total"], "10000")
        self.assertLessEqual(old["ended_at"], self.CHILD2)
        self.assertEqual(old["ended_at"], RUN1 + 300)
        new = rig.current()
        assert new is not None
        self.assertEqual(new["epoch"], EPOCH2)
        self.assertEqual(new["fills"], 1)
        self.assertEqual(new["start_balance"]["total"], "10055")
        self.assertEqual(
            [r["k"] for r in rig.records(new["sid"])], ["balance", "order", "fill", "position"]
        )
        self.assertIn(PID, new["open_positions"])
        self.assertEqual(new["open_positions"][PID]["side"], "SHORT")

    def test_a_dashboard_restart_mid_session_never_seals(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1, RUN1 + 10, child=RUN1 - 3)  # a few seconds BEFORE the run id
        rig.epoch(EPOCH1, RUN1 + 11, child=RUN1 + 3)
        self.assertIsNone(rig.journal.current.meta["sealed_at"])  # type: ignore[union-attr]
        rig.trade_day(now=RUN1 + 100)
        rig.flush()
        live = rig.current()
        assert live is not None
        self.assertEqual((live["fills"], live["sealed_at"]), (1, None))

    def test_a_status_without_supervisor_information_behaves_as_before(self) -> None:
        consumer = TestConsumerWiring().consumer()
        status = json.dumps({"environment": "demo", "paper": True, "trading_epoch": EPOCH1})
        for supervisor in (None, {}, {"child_started_at": "soon"}, {"child_started_at": True}):
            doc = json.loads(status)
            if supervisor is not None:
                doc["supervisor"] = supervisor
            asyncio.run(consumer._poll_node_status(FakeRedisValue(json.dumps(doc))))
        asyncio.run(
            consumer._poll_node_status(
                FakeRedisValue(status.replace("}", ', "supervisor": {"child_started_at": NaN}}'))
            )
        )
        asyncio.run(consumer._journal_tick(FakeRedis()))
        consumer.state.apply(fill(1, RUN1 + 12), now=NOW)
        self.assertIsNone(consumer.state.journal.current.meta["sealed_at"])  # type: ignore[union-attr]
        self.assertEqual(consumer.state.journal.current.meta["fills"], 1)  # type: ignore[union-attr]

    def test_the_status_child_start_seals_through_the_consumer(self) -> None:
        consumer = TestConsumerWiring().consumer()
        redis = FakeRedis()
        asyncio.run(
            consumer._poll_node_status(
                FakeRedisValue(
                    json.dumps({"environment": "demo", "paper": True, "trading_epoch": EPOCH1})
                )
            )
        )
        asyncio.run(consumer._journal_tick(redis))
        doc = {
            "environment": "demo",
            "paper": True,
            "trading_epoch": EPOCH1,
            "supervisor": {"child_started_at": self.CHILD2},
        }
        asyncio.run(consumer._poll_node_status(FakeRedisValue(json.dumps(doc))))
        self.assertEqual(consumer.state.journal.current.meta["sealed_at"], self.CHILD2)  # type: ignore[union-attr]


class FakeRedisValue:
    """
    A client whose every GET answers one value (the node status).
    """

    def __init__(self, value: str | None) -> None:
        self.value = value

    async def get(self, key: str) -> str | None:
        return self.value


class TestNodeFinalDocument(unittest.TestCase):
    def rig_with_position(self) -> Rig:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1, RUN1 + 10)
        rig.trade_day(now=RUN1 + 100)
        return rig

    def test_the_document_stored_at_the_flip_beats_the_last_periodic_poll(self) -> None:
        consumer = TestConsumerWiring().consumer()
        redis = FakeRedis()
        status_key = f"{TRADER}:platform:node_status"
        redis.kv[status_key] = json.dumps(
            {"environment": "demo", "paper": True, "trading_epoch": EPOCH1}
        )
        asyncio.run(consumer._poll_node_status(redis))
        asyncio.run(consumer._journal_tick(redis))
        for event in (
            account(RUN1 + 5),
            order("Initialized", 1, RUN1 + 10),
            fill(1, RUN1 + 12),
            position("PositionOpened", RUN1 + 12),
        ):
            consumer.state.apply(event, now=RUN1 + 100)
        consumer.state.journal.note_report(report(), NOW)  # type: ignore[union-attr]  # the periodic poll: 71110
        newer = report(updated_at=RUN1 + 650)
        newer["positions"][0]["last_px"] = "71500"
        newer["positions"][0]["unrealized"] = "75"
        redis.kv[f"{TRADER}:platform:paper_account"] = json.dumps(newer)
        redis.kv[status_key] = json.dumps(
            {"environment": "demo", "paper": True, "trading_epoch": EPOCH2}
        )
        self.assertTrue(asyncio.run(consumer._poll_node_status(redis)))
        asyncio.run(consumer._journal_tick(redis))
        (item,) = asyncio.run(consumer.journal_store.list_sessions(redis))  # type: ignore[union-attr]
        (closed,) = item["closed_by_restart"]
        self.assertEqual((closed["close_px"], closed["source"]), ("71500", "node_paper_state"))
        self.assertEqual(closed["pnl"]["amount"], "75")

    def test_the_flip_read_happens_before_the_epoch_changes(self) -> None:
        consumer = TestConsumerWiring().consumer()
        order_of_calls: list[str] = []

        class Spy(FakeRedis):
            async def get(self, key: str) -> str | None:
                order_of_calls.append(f"{key.rsplit(':', 1)[-1]}@{consumer.state.trading_epoch}")
                return await super().get(key)

        redis = Spy()
        status_key = f"{TRADER}:platform:node_status"
        redis.kv[status_key] = json.dumps(
            {"environment": "demo", "paper": True, "trading_epoch": EPOCH1}
        )
        asyncio.run(consumer._poll_node_status(redis))
        asyncio.run(consumer._journal_tick(redis))
        order_of_calls.clear()
        redis.kv[status_key] = json.dumps(
            {"environment": "demo", "paper": True, "trading_epoch": EPOCH2}
        )
        asyncio.run(consumer._poll_node_status(redis))
        self.assertEqual(order_of_calls, [f"node_status@{EPOCH1}", f"paper_account@{EPOCH1}"])
        self.assertEqual(consumer.state.trading_epoch, EPOCH2)

    def test_a_document_written_by_the_next_run_is_ignored(self) -> None:
        rig = self.rig_with_position()
        rig.journal.note_report(report(), NOW)
        rig.journal.note_report(
            report(updated_at=RUN1 + 1100, positions=[]), NOW, before=RUN1 + 1000
        )
        self.assertEqual(rig.journal.current.meta["report"]["updated_at"], RUN1 + 600.0)  # type: ignore[union-attr]
        rig.epoch(EPOCH2, RUN1 + 1020)
        rig.flush()
        self.assertEqual(rig.sessions()[0]["closed_by_restart"][0]["source"], "node_paper_state")

    def test_a_document_after_the_seal_is_ignored(self) -> None:
        rig = self.rig_with_position()
        rig.epoch(EPOCH1, RUN1 + 995, child=RUN1 + 900)
        rig.journal.note_report(report(updated_at=RUN1 + 950, positions=[]), NOW)
        self.assertIsNone(rig.journal.current.meta["report"])  # type: ignore[union-attr]

    def test_a_position_without_a_price_settles_at_the_realized_balance(self) -> None:
        rig = self.rig_with_position()
        unpriced = report(all_positions_priced=False)
        unpriced["positions"][0]["last_px"] = None
        unpriced["positions"][0]["unrealized"] = None
        rig.journal.note_report(unpriced, NOW)
        rig.epoch(EPOCH2, RUN1 + 1020)
        rig.flush()
        (item,) = rig.sessions()
        (closed,) = item["closed_by_restart"]
        self.assertEqual(closed["pnl"], {"amount": "0", "currency": "USDT"})
        self.assertEqual(closed["source"], "node_paper_state")
        self.assertIn("realized balance", closed["note"])
        self.assertEqual(item["end_equity"], {"currency": "USDT", "total": "9998.075"})

    def test_each_report_row_is_used_for_one_position_only(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1, RUN1 + 10)
        rig.trade_day(now=RUN1 + 100)  # LONG BTC, strategy GraphStrategy-000
        other = f"{INST}-Other-000"
        eth = "ETHUSDT-LINEAR.BYBIT"
        rig.feed(
            position(
                "PositionOpened",
                RUN1 + 40,
                position_id=other,
                strategy_id="Other-000",
                event_id="p-other",
            ),
            position(
                "PositionOpened",
                RUN1 + 41,
                position_id="ETH-X-000",
                instrument_id=eth,
                strategy_id="X-000",
                avg_px_open="3000",
                last_px="3010",
                event_id="p-eth",
            ),
            now=RUN1 + 100,
        )
        doc = report()
        first, second = dict(doc["positions"][0]), dict(doc["positions"][0])
        first.update(last_px="71000", unrealized="10")
        second.update(last_px="71200", unrealized="20")
        doc["positions"] = [first, second]
        rig.journal.note_report(doc, NOW)
        rig.epoch(EPOCH2, RUN1 + 1020)
        rig.flush()
        (item,) = rig.sessions()
        by_id = {c["position_id"]: c for c in item["closed_by_restart"]}
        self.assertEqual(by_id[PID]["pnl"]["amount"], "10")
        self.assertEqual(by_id[other]["pnl"]["amount"], "20")
        self.assertEqual((by_id[PID]["source"], by_id[other]["source"]), ("node_paper_state",) * 2)
        self.assertEqual(by_id["ETH-X-000"]["source"], "estimate")
        self.assertEqual(by_id["ETH-X-000"]["close_px"], "3010")


class TestStoredAtOnceAfterTheFlip(unittest.TestCase):
    def test_the_ended_session_is_readable_before_the_next_xread(self) -> None:
        consumer = TestConsumerWiring().consumer()
        redis = FakeRedis()
        status_key = f"{TRADER}:platform:node_status"
        redis.kv[status_key] = json.dumps(
            {"environment": "demo", "paper": True, "trading_epoch": EPOCH1}
        )
        import time

        due = {"status": 0.0, "journal": 0.0}
        asyncio.run(consumer._housekeeping(redis, due))
        due["journal"] = time.monotonic() + 1000  # the next regular store is far away
        for event in (
            order("Initialized", 1, RUN1 + 10),
            fill(1, RUN1 + 12),
            position("PositionOpened", RUN1 + 12),
        ):
            consumer.state.apply(event, now=RUN1 + 100)
        redis.kv[status_key] = json.dumps(
            {"environment": "demo", "paper": True, "trading_epoch": EPOCH2}
        )
        due["status"] = 0.0
        asyncio.run(consumer._housekeeping(redis, due))
        self.assertEqual(len(asyncio.run(consumer.journal_store.list_sessions(redis))), 1)  # type: ignore[union-attr]


class TestHeldEvents(unittest.TestCase):
    def test_a_long_wait_for_the_store_flags_the_session_truncated(self) -> None:
        rig = Rig(FakeRedis(), load=False)
        rig.epoch(EPOCH1)
        for i in range(2010):
            rig.feed({**fill(i, RUN1 + 20 + i / 100), "event_id": f"h-{i}"})
        rig.run(rig.store.load(rig.redis))
        rig.flush()
        live = rig.current()
        assert live is not None
        self.assertTrue(live["truncated"])
        self.assertEqual(live["fills"], 2000)


if __name__ == "__main__":
    unittest.main()
