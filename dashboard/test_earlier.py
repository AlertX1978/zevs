"""
Host-side tests for Patch D57: the earlier paper sessions in the Monitor's main blocks (`earlier.py`,
`JournalStore.earlier_page` and the `earlier=positions|fills|totals` query of `/api/paper-sessions`).

No Redis, no network: the `FakeRedis`, `Rig` and event helpers of the other test files are reused.

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`.
"""

from __future__ import annotations

import asyncio
import json
import random
import unittest
from decimal import Decimal
from typing import Any
from unittest import mock

from dashboard import earlier
from dashboard.config import load_config
from dashboard.earlier import (
    FILL_KEYS,
    ROW_KEYS,
    SESSION_KEYS,
    EarlierCache,
    build_session,
    clean_fill,
    clean_row,
    clean_session,
    grand_totals,
    segments_of,
)
from dashboard.journal import JournalStore, PaperJournal
from dashboard.test_journal import (
    HAVE_FASTAPI,
    INST,
    NOW,
    RUN1,
    TRADER,
    FakeRedis,
    Rig,
    account,
    asgi_get,
)
from dashboard.test_ledger import (
    A1,
    A2,
    B1,
    ETH,
    SOL,
    FakeRedis2,
    label,
    labelled,
    make_rig,
    trade,
)
from dashboard.test_position_history import SID as PH_SID
from dashboard.test_position_history import T0
from dashboard.test_position_history import label as ph_label
from dashboard.test_position_history import trade as ph_trade
from dashboard.test_strategy_pnl import fills, mark, money, pos

D = Decimal
KEY = f"{TRADER}:dashboard:paper_journal:"


def epoch_of(k: int) -> str:
    return f"demo:pe-aaaa-bbbb:{RUN1 + 1000 * k}"


def page(
    rig: Rig, kind: str = "positions", after: str | None = None, limit: int = 3
) -> dict[str, Any]:
    return rig.run(rig.store.earlier_page(rig.redis, kind, after, limit))


def all_pages(rig: Rig, kind: str = "positions", limit: int = 3) -> list[dict[str, Any]]:
    """
    Every stored session, newest first, by following `next` until it is None.
    """
    out: list[dict[str, Any]] = []
    after: str | None = None
    for _ in range(50):
        got = page(rig, kind, after, limit)
        out += got["sessions"]
        after = got["next"]
        if after is None:
            return out
    raise AssertionError("the pages never ended")


def generated(redis: FakeRedis, sessions: int, seed: int = 0, **store_kw: Any) -> tuple[Rig, int]:
    """
    A dashboard whose journal holds `sessions` finished sessions of random strategies (stops, replacements,
    reused strategy ids, trades closed or left open) and a live one; returns it and the finished count that
    traded.
    """
    rig = Rig(redis, **store_kw)
    rig.epoch(epoch_of(0), RUN1 + 700)
    rig.feed(account(RUN1 + 5), now=RUN1 + 700)
    sids = [A1, A2, B1]
    coins = {A1: SOL, A2: ETH, B1: INST}
    n = 0
    for k in range(sessions + 1):
        rng = random.Random(seed * 1000 + k)
        off = 1000 * k
        live: dict[str, dict[str, Any]] = {}
        deps = 0
        now = RUN1 + off + 30.0
        if k > 0:
            rig.feed(account(RUN1 + off + 5), now=now)
        if k == sessions:
            break  # the last one stays live and empty
        for _ in range(rng.randint(3, 9)):
            now += rng.choice([10.0, 25.0, 40.0])
            roll = rng.random()
            if roll < 0.35 or not live:
                sid = rng.choice(sids)
                deps += 1
                live[sid] = label(f"dep{k}-{deps}", f"Strategy {deps}", deps, coins[sid])
            elif roll < 0.5:
                live.pop(rng.choice(sorted(live)))
            labelled(rig, live, now, epoch_of(k))
            if live and rng.random() < 0.85:
                sid = rng.choice(sorted(live))
                n += 1
                if rng.random() < 0.85:
                    trade(
                        rig, n % 480, now + 1, sid, str(rng.choice([-8, -1, 0, 3, 12])), coins[sid]
                    )
                else:  # a position left open
                    rig.feed(
                        fills(n % 480, now + 1, sid, coins[sid]),
                        # as Nautilus books the commission of the opening fill: realized at once
                        pos(
                            "PositionOpened", now + 2, sid, coins[sid], realized_pnl=money("-1.925")
                        ),
                        mark(coins[sid], "100", now + 3),
                    )
        rig.epoch(epoch_of(k + 1), RUN1 + off + 1000)
    rig.flush()
    return rig, sessions


def metas(redis: FakeRedis) -> dict[str, dict[str, Any]]:
    out = {}
    for key, raw in redis.kv.items():
        if key.startswith(KEY + "meta:"):
            out[key.rsplit(":", 1)[1]] = json.loads(raw)
    return out


def reused(redis: FakeRedis) -> Rig:
    """
    Deployment A trades twice, is replaced by B under the same strategy id, B trades once; then a restart.
    """
    one = Rig(redis)
    one.epoch(epoch_of(0))
    one.state.set_strategy_labels({PH_SID: ph_label("dep-A")}, epoch_of(0), now=T0)
    ph_trade(one.state, 1, T0, "1", tag="a")
    ph_trade(one.state, 2, T0 + 100, "2", tag="b")
    one.state.set_strategy_labels({PH_SID: ph_label("dep-B")}, epoch_of(0), now=T0 + 160)
    ph_trade(one.state, 3, T0 + 200, "3", tag="c")
    one.flush()
    return one


class TestRowsAreTheLiveRows(unittest.TestCase):
    def test_an_earlier_session_shows_the_position_history_rows_it_showed_while_live(self) -> None:
        redis = FakeRedis2()
        one = reused(redis)
        live = one.state.history.newest(50)
        self.assertEqual(len(live), 3)
        one.epoch(epoch_of(1), RUN1 + 1500)  # the node restarts: the session is stored
        one.flush()
        (got,) = page(one)["sessions"]
        self.assertEqual(got["rows_total"], 3)
        self.assertEqual(len(got["rows"]), 3)
        for live_row, row in zip(live, got["rows"], strict=True):
            self.assertEqual(tuple(row), ROW_KEYS)
            self.assertEqual(tuple(row), tuple(live_row))
            for key in ROW_KEYS:  # field by field
                self.assertEqual(row[key], live_row[key], key)
        # the same after a restart of the dashboard (another process reads the stored session)
        two = Rig(redis)
        again = page(two)["sessions"][0]["rows"]
        self.assertEqual(again, got["rows"])

    def test_the_stored_row_has_no_exit_reason_and_the_deployment_follows_the_close(self) -> None:
        redis = FakeRedis2()
        one = reused(redis)
        one.epoch(epoch_of(1), RUN1 + 1500)
        one.flush()
        (got,) = page(one)["sessions"]
        self.assertEqual({r["exit_reason"] for r in got["rows"]}, {None})
        deps = [r["deployment_id"] for r in got["rows"]]
        self.assertEqual(deps, ["dep-B", "dep-A", "dep-A"])  # newest first

    def test_a_strategy_id_shared_by_two_deployments_is_not_attributed_without_dep(self) -> None:
        redis = FakeRedis2()
        one = reused(redis)
        one.epoch(epoch_of(1), RUN1 + 1500)
        one.flush()
        (sid,) = metas(redis)
        key = KEY + f"rec:{sid}"
        stripped = []
        for line in redis.lists[key]:
            rec = json.loads(line)
            rec.pop("dep", None)  # a session stored before D51
            stripped.append(json.dumps(rec))
        redis.lists[key] = stripped
        two = Rig(redis)
        (got,) = page(two)["sessions"]
        self.assertEqual(len(got["rows"]), 3)  # the trades are shown
        self.assertEqual({r["deployment_id"] for r in got["rows"]}, {None})  # not attributed

    def test_a_closed_position_stored_before_dep_is_attributed_when_one_deployment_used_the_id(
        self,
    ) -> None:
        redis = FakeRedis2()
        one = Rig(redis)
        one.epoch(epoch_of(0))
        one.state.set_strategy_labels({PH_SID: ph_label("dep-A")}, epoch_of(0), now=T0)
        ph_trade(one.state, 1, T0, "1", tag="a")
        ph_trade(one.state, 2, T0 + 100, "2", tag="b")
        one.flush()
        one.epoch(epoch_of(1), RUN1 + 1500)
        one.flush()
        (sid,) = metas(redis)
        key = KEY + f"rec:{sid}"
        redis.lists[key] = [
            json.dumps({k: v for k, v in json.loads(x).items() if k != "dep"})
            for x in redis.lists[key]
        ]
        two = Rig(redis)
        (got,) = page(two)["sessions"]
        self.assertEqual([r["deployment_id"] for r in got["rows"]], ["dep-A", "dep-A"])

    def test_the_fills_are_the_stored_fill_records_and_nothing_else(self) -> None:
        redis = FakeRedis2()
        one = reused(redis)
        sid = one.journal.current.meta["sid"]  # type: ignore[union-attr]
        one.epoch(epoch_of(1), RUN1 + 1500)
        one.flush()
        stored = [r for r in one.records(sid) if r["k"] == "fill"]
        (got,) = page(one, "fills")["sessions"]
        self.assertEqual(got["rows_total"], len(stored))
        self.assertGreater(len(stored), 0)
        for rec, row in zip(reversed(stored), got["rows"], strict=True):  # newest first
            self.assertEqual(tuple(row), FILL_KEYS)
            self.assertEqual(row["id"], rec["eid"])
            for key in FILL_KEYS[1:]:
                self.assertEqual(row[key], rec[key], key)

    def test_odd_stored_values_are_dropped_from_the_row_not_trusted(self) -> None:
        good = {
            "id": "P:1",
            "position_id": "P",
            "ts_closed": 5.0,
            "side": "LONG",
            "quantity": "0.5",
            "realized_pnl": {"amount": "1.5", "currency": "USDT"},
        }
        self.assertEqual(clean_row(good)["realized_pnl"], good["realized_pnl"])  # type: ignore[index]
        odd = {
            **good,
            "side": "UP",
            "quantity": {"x": 1},
            "avg_px_open": "NaN",
            "avg_px_close": "9" * 60,
            "realized_pnl": {"amount": "1e22", "currency": "USDT"},
            "fees": {"amount": "1", "currency": ""},
            "ts_opened": float("inf"),
            "instrument_id": "\ud800",
            "return_pct": 5,
        }
        row = clean_row(odd)
        assert row is not None
        for key in ("side", "quantity", "avg_px_open", "avg_px_close", "realized_pnl", "fees"):
            self.assertIsNone(row[key], key)
        for key in ("ts_opened", "instrument_id", "return_pct"):
            self.assertIsNone(row[key], key)
        json.dumps(row, allow_nan=False)
        for bad in (
            {},
            {**good, "ts_closed": "x"},
            {**good, "id": ""},
            {**good, "ts_closed": True},
        ):
            self.assertIsNone(clean_row(bad))
        self.assertIsNone(clean_fill({"k": "fill", "ts": float("nan"), "eid": "x"}))
        self.assertIsNone(clean_fill({"k": "fill", "ts": 1.0}))


class TestPaging(unittest.TestCase):
    def test_the_pages_list_every_session_once_newest_first(self) -> None:
        rig, count = generated(FakeRedis2(), 7)
        got = all_pages(rig)
        stored = metas(rig.redis)
        self.assertEqual(len(got), len(stored))
        self.assertEqual(len({s["sid"] for s in got}), len(got))
        ended = [s["ended_at"] for s in got]
        self.assertEqual(ended, sorted(ended, reverse=True))
        self.assertEqual({s["sid"] for s in got}, set(stored))
        first = page(rig, limit=2)
        self.assertEqual(len(first["sessions"]), 2)
        self.assertEqual(first["next"], first["sessions"][1]["sid"])
        self.assertEqual(first["stored"], len(stored))
        self.assertEqual(count, 7)
        for session in got:
            self.assertEqual(tuple(session)[: len(SESSION_KEYS)], SESSION_KEYS)

    def test_the_last_page_has_no_next_and_an_unknown_after_is_the_end(self) -> None:
        rig, _ = generated(FakeRedis2(), 4)
        sessions = all_pages(rig, limit=5)
        last = page(rig, limit=5)
        self.assertIsNone(last["next"])
        self.assertEqual([s["sid"] for s in last["sessions"]], [s["sid"] for s in sessions])
        gone = page(rig, after="123456789-pruned")
        self.assertEqual((gone["sessions"], gone["next"]), ([], None))

    def test_a_page_stops_at_the_row_budget_but_always_holds_one_session(self) -> None:
        rig, _ = generated(FakeRedis2(), 6, seed=3)
        sizes = [len(s["rows"]) for s in all_pages(rig, limit=5)]
        self.assertGreater(max(sizes), 0)
        with mock.patch("dashboard.journal.PAGE_ROWS", 1):
            got = all_pages(rig, limit=5)
            first = page(rig, limit=5)
        self.assertEqual(len(first["sessions"]), 1)  # budget 1: one session per page
        self.assertEqual([len(s["rows"]) for s in got], sizes)  # and no session lost
        self.assertEqual(len(got), len(sizes))

    def test_a_session_with_more_rows_than_the_cap_says_so(self) -> None:
        rig, _ = generated(FakeRedis2(), 5, seed=1)
        totals = {s["sid"]: s["rows_total"] for s in all_pages(rig)}
        most = max(totals.values())
        self.assertGreater(most, 2)
        with mock.patch("dashboard.earlier.SESSION_ROWS", 2):
            rig.store.earlier_cache.clear()
            capped = {s["sid"]: s for s in all_pages(rig)}
        big = [s for s in capped.values() if s["rows_total"] > 2]
        self.assertTrue(big)
        for s in big:
            self.assertEqual(len(s["rows"]), 2)  # the newest two
            self.assertEqual(s["rows_total"], totals[s["sid"]])
            self.assertGreaterEqual(s["rows"][0]["ts_closed"], s["rows"][1]["ts_closed"])

    def test_an_unreadable_session_is_skipped_and_counted_the_rest_still_listed(self) -> None:
        rig, _ = generated(FakeRedis2(), 5, seed=2)
        sids = [s["sid"] for s in all_pages(rig)]
        rig.redis.kv[KEY + f"meta:{sids[1]}"] = "not json"
        rig.redis.kv[KEY + f"meta:{sids[2]}"] = '{"sid": "\\ud800"}'
        rig.redis.kv[KEY + f"meta:{sids[3]}"] = "[]"
        got = page(rig, limit=5)
        self.assertEqual(got["skipped"], 3)
        self.assertEqual([s["sid"] for s in got["sessions"]], [sids[0], *sids[4:]])
        self.assertEqual(got["next"], None)

    def test_malformed_stored_records_are_skipped_and_counted(self) -> None:
        rig, _ = generated(FakeRedis2(), 3, seed=4)
        before = {s["sid"]: s for s in all_pages(rig)}
        sid = next(iter(before))
        rig.store.earlier_cache.clear()
        redis = rig.redis
        redis.lists[KEY + f"rec:{sid}"] += [
            "not json",
            "[]",
            "5",
            json.dumps({"k": "position", "event": "PositionClosed", "ts": "x", "eid": "e1"}),
            '{"k": "fill", "ts": NaN, "eid": "e2"}',
            '{"k": "fill", "strategy_id": "\\ud800", "ts": 1, "eid": "e3"}',
        ]
        after = {s["sid"]: s for s in all_pages(rig)}
        self.assertEqual(after[sid]["rows"], before[sid]["rows"])
        self.assertGreaterEqual(after[sid]["skipped"], 5)
        self.assertEqual(before[sid]["skipped"], 0)
        json.dumps(after, allow_nan=False)

    def test_a_record_that_would_break_the_row_builder_is_left_out_not_a_failed_page(self) -> None:
        rig, _ = generated(FakeRedis2(), 3, seed=4)
        sid = all_pages(rig)[0]["sid"]
        good = len(page(rig, limit=5)["sessions"])
        rig.store.earlier_cache.clear()
        close = {
            "k": "position",
            "eid": "PositionClosed:P:huge",
            "ts": 1.0,
            "event": "PositionClosed",
            "position_id": "P",
            "ts_opened": 10**400,
        }
        rig.redis.lists[KEY + f"rec:{sid}"].append(json.dumps(close))
        got = page(rig, limit=5)
        self.assertEqual(len(got["sessions"]), good)
        self.assertGreaterEqual({s["sid"]: s for s in got["sessions"]}[sid]["skipped"], 1)

    def test_odd_values_inside_a_stored_close_are_cleaned_on_the_way_out(self) -> None:
        rig, _ = generated(FakeRedis2(), 2, seed=4)
        sid = all_pages(rig)[0]["sid"]
        before = {s["sid"]: s for s in all_pages(rig)}[sid]
        rig.store.earlier_cache.clear()
        close = {
            "k": "position",
            "eid": "PositionClosed:P:odd",
            "ts": 5.0,
            "event": "PositionClosed",
            "position_id": "P",
            "instrument_id": "x" * 500,
            "strategy_id": "GraphStrategy-a1",
            "side": "LONG",
            "avg_px_open": "NaN",
            "avg_px_close": {"x": 1},
            "realized_pnl": {"amount": "1e22", "currency": "USDT"},
        }
        rig.redis.lists[KEY + f"rec:{sid}"].append(json.dumps(close))
        after = {s["sid"]: s for s in all_pages(rig)}[sid]
        self.assertEqual(after["rows_total"], before["rows_total"] + 1)
        odd = next(r for r in after["rows"] if r["position_id"] == "P")
        for key in ("instrument_id", "avg_px_open", "avg_px_close", "realized_pnl"):
            self.assertIsNone(odd[key], key)
        self.assertEqual(odd["strategy_id"], "GraphStrategy-a1")
        json.dumps(after, allow_nan=False)

    def test_a_session_without_records_is_listed_and_says_so(self) -> None:
        rig, _ = generated(FakeRedis2(), 3, seed=5)
        sid = all_pages(rig)[0]["sid"]
        del rig.redis.lists[KEY + f"rec:{sid}"]
        rig.store.earlier_cache.clear()
        got = {s["sid"]: s for s in all_pages(rig)}[sid]
        self.assertEqual((got["available"], got["rows"], got["rows_total"]), (False, [], 0))
        self.assertGreater(got["trades"], -1)

    def test_an_empty_journal_gives_an_empty_page(self) -> None:
        rig = Rig(FakeRedis2())
        got = page(rig)
        self.assertEqual(
            (got["sessions"], got["next"], got["stored"], got["skipped"]), ([], None, 0, 0)
        )
        self.assertEqual(grand_totals([], None, got["listed"])["trades"], 0)

    def test_a_session_finishing_between_two_pages_loses_and_doubles_nothing(self) -> None:
        rig, _ = generated(FakeRedis2(), 6, seed=6)
        first = page(rig, limit=2)
        # the live session ends and is stored: a newer session now heads the list
        k = 6
        rig.epoch(epoch_of(k), RUN1 + 1000 * k + 700)
        rig.feed(account(RUN1 + 1000 * k + 5), now=RUN1 + 1000 * k + 700)
        labelled(rig, {A1: label("depX")}, RUN1 + 1000 * k + 800, epoch_of(k))
        trade(rig, 400, RUN1 + 1000 * k + 810, A1, "5")
        rig.epoch(epoch_of(k + 1), RUN1 + 1000 * k + 1500)
        rig.flush()
        rest: list[dict[str, Any]] = []
        after = first["next"]
        for _ in range(40):  # bounded: a cursor that never ends is a failure, not a hang
            if after is None:
                break
            got = page(rig, after=after, limit=2)
            rest += got["sessions"]
            after = got["next"]
        self.assertIsNone(after)
        sids = [s["sid"] for s in first["sessions"]] + [s["sid"] for s in rest]
        self.assertEqual(len(sids), len(set(sids)))  # never twice
        newest = page(rig, limit=1)["sessions"][0]["sid"]
        self.assertEqual(set(sids) | {newest}, set(metas(rig.redis)))  # never lost


class TestCache(unittest.TestCase):
    class Counting(FakeRedis2):
        def __init__(self) -> None:
            super().__init__()
            self.record_reads = 0

        async def lrange(self, key: str, start: int, end: int) -> list[str]:
            self.record_reads += 1
            return await super().lrange(key, start, end)

    def test_a_session_read_once_is_not_read_again_while_it_is_cached(self) -> None:
        redis = self.Counting()
        rig, _ = generated(redis, 4, seed=7)
        redis.record_reads = 0
        first = page(rig, limit=2)
        self.assertEqual(redis.record_reads, 2)
        again = page(rig, limit=2)
        self.assertEqual(redis.record_reads, 2)
        self.assertEqual(first["sessions"], again["sessions"])
        fills_view = page(
            rig, "fills", limit=2
        )  # the other block, the same sessions: no read either
        self.assertEqual(redis.record_reads, 2)
        self.assertEqual(len(fills_view["sessions"]), 2)

    def test_a_session_stored_again_is_read_again(self) -> None:
        redis = self.Counting()
        rig, _ = generated(redis, 3, seed=8)
        sid = page(rig, limit=1)["sessions"][0]["sid"]
        redis.record_reads = 0
        meta = json.loads(redis.kv[KEY + f"meta:{sid}"])
        meta["records"] += 1  # an older image finished it again
        redis.kv[KEY + f"meta:{sid}"] = json.dumps(meta)
        page(rig, limit=1)
        self.assertEqual(redis.record_reads, 1)

    def test_the_cache_is_bounded(self) -> None:
        cache = EarlierCache(3)
        for n in range(10):
            summary = {
                "sid": f"{RUN1 + n}-x",
                "ended_at": 1.0,
                "records": 1,
                "fills": 1,
                "trades": 1,
                "truncated": False,
            }
            cache.put(summary, {"n": n})
            self.assertLessEqual(len(cache), 3)
        self.assertEqual(len(cache), 3)
        self.assertIsNone(cache.get({**summary, "sid": f"{RUN1}-x"}))
        self.assertEqual(cache.get(summary), {"n": 9})
        self.assertIsNone(cache.get({**summary, "records": 2}))

    def test_a_cold_start_reads_at_most_the_cache_and_a_page_is_bounded(self) -> None:
        rig, _ = generated(self.Counting(), 8, seed=9)
        rig.store.earlier_cache.clear()
        all_pages(rig, limit=5)
        self.assertLessEqual(len(rig.store.earlier_cache), earlier.CACHE_SESSIONS)
        for s in page(rig, limit=5)["sessions"]:
            self.assertLessEqual(len(s["rows"]), earlier.SESSION_ROWS)


class TestTotalsAgree(unittest.TestCase):
    def check(self, rig: Rig, seed: Any) -> tuple[int, int]:
        """
        The totals of all earlier sessions equal the sum of the stored session summaries, the Strategy
        ledger's own totals and (for what the rows hold) the rows of every stored session.
        """
        stored = metas(rig.redis)
        info = rig.state.session_info()
        live = info["sid"] if info else None
        totals = grand_totals(rig.journal.ledger.entries.values(), live, list(stored))
        rows = [r for s in all_pages(rig) for r in s["rows"]]
        combined = [m["strategy_pnl"]["combined"] for m in stored.values() if m.get("strategy_pnl")]
        for field in ("fills", "trades", "wins", "losses"):
            self.assertEqual(totals[field], sum(c[field] for c in combined), (seed, field))
        for field in ("realized", "unrealized", "total", "fees"):
            for ccy, have in totals[field].items():
                want = sum(
                    D(c["currencies"][ccy][field]) for c in combined if ccy in c["currencies"]
                )
                self.assertEqual(D(have), want, (seed, field, ccy))
        # the ledger's own page for the same sessions (idle runs add nothing to the figures)
        ledger = rig.journal.ledger.page(200, 0, include_idle=True)["totals"]
        mine = [e for e in rig.journal.ledger.entries.values() if e["session"] != live]
        self.assertEqual(totals["trades"], sum(e["trades"] for e in mine))
        self.assertEqual(
            totals["trades"]
            + sum(e["trades"] for e in rig.journal.ledger.entries.values() if e["session"] == live),
            ledger["trades"],
            seed,
        )
        # the rows the sessions list
        self.assertEqual(len(rows), totals["trades"], seed)
        self.assertEqual(sum(1 for r in rows if _sign(r) > 0), totals["wins"], seed)
        self.assertEqual(sum(1 for r in rows if _sign(r) < 0), totals["losses"], seed)
        # realized = the rows + the realized part of positions that never closed in their session
        held = open_realized(rig.redis)
        for ccy, have in totals["realized"].items():
            net = sum(D(r["realized_pnl"]["amount"]) for r in rows if _ccy(r) == ccy)
            self.assertEqual(D(have), net + held.get(ccy, D(0)), (seed, ccy))
        self.assertEqual(totals["open_at_end"], sum(c["open_positions"] for c in combined), seed)
        self.assertEqual(totals["unlisted_runs"], 0)
        return len(combined), len(rows)

    def test_generated_sessions_add_up_to_their_summaries_the_ledger_and_the_rows(self) -> None:
        compared = trades = 0
        for seed in range(25):
            rig, _ = generated(FakeRedis2(), 5, seed=seed)
            sessions, rows = self.check(rig, seed)
            compared += sessions
            trades += rows
        self.assertGreater(compared, 60)  # sessions with per-strategy figures were compared
        self.assertGreater(trades, 100)

    def test_the_live_session_is_not_in_the_totals_of_the_earlier_ones(self) -> None:
        rig, _ = generated(FakeRedis2(), 3, seed=11)
        live = rig.state.session_info()["sid"]  # type: ignore[index]
        labelled(rig, {A1: label("depL")}, RUN1 + 3000 + 40, epoch_of(3))
        trade(rig, 450, RUN1 + 3000 + 50, A1, "7")
        labelled(rig, {}, RUN1 + 3000 + 100, epoch_of(3))
        labelled(rig, {}, RUN1 + 3000 + 130, epoch_of(3))
        ended_live = [e for e in rig.journal.ledger.entries.values() if e["session"] == live]
        self.assertTrue(ended_live)  # the live session already has an ended run in the ledger
        with_live = grand_totals(rig.journal.ledger.entries.values(), None)
        without = grand_totals(rig.journal.ledger.entries.values(), live)
        self.assertEqual(
            with_live["trades"] - without["trades"], sum(e["trades"] for e in ended_live)
        )
        self.assertEqual(with_live["runs"] - without["runs"], len(ended_live))

    def test_a_truncated_session_lists_fewer_rows_than_the_totals_count(self) -> None:
        rig, _ = generated(FakeRedis2(), 4, seed=2)
        sid = max((s for s in all_pages(rig)), key=lambda s: s["rows_total"])["sid"]
        key = KEY + f"rec:{sid}"
        kept = [
            line
            for line in rig.redis.lists[key]
            if not (
                json.loads(line).get("k") == "position" and json.loads(line).get("ts", 0) % 2 == 0
            )
        ]
        drop = len(rig.redis.lists[key]) - len(kept)
        meta = json.loads(rig.redis.kv[KEY + f"meta:{sid}"])
        meta["truncated"] = True
        rig.redis.kv[KEY + f"meta:{sid}"] = json.dumps(meta)
        rig.redis.lists[key] = kept
        rig.store.earlier_cache.clear()
        got = {s["sid"]: s for s in all_pages(rig)}[sid]
        totals = grand_totals(rig.journal.ledger.entries.values(), None)
        self.assertTrue(got["truncated"])
        if drop:
            self.assertLess(got["rows_total"], got["trades"])
        self.assertGreaterEqual(totals["trades"], sum(s["rows_total"] for s in all_pages(rig)))

    def test_sessions_of_which_the_details_are_pruned_still_count_in_the_totals(self) -> None:
        rig, _ = generated(FakeRedis2(), 6, seed=12, max_sessions=3)
        stored = metas(rig.redis)
        self.assertEqual(len(stored), 3)  # the journal keeps the newest 3
        got = page(rig, limit=5)
        self.assertEqual(got["stored"], 3)
        live = rig.state.session_info()["sid"]  # type: ignore[index]
        totals = grand_totals(rig.journal.ledger.entries.values(), live, got["listed"])
        every = grand_totals(rig.journal.ledger.entries.values(), live)
        self.assertEqual(totals["trades"], every["trades"])
        self.assertGreater(totals["unlisted_runs"], 0)
        listed = [e for e in rig.journal.ledger.entries.values() if e["session"] in stored]
        self.assertEqual(
            totals["trades"] - totals["unlisted_trades"], sum(e["trades"] for e in listed)
        )

    def test_a_stored_session_without_figures_is_counted_not_summed(self) -> None:
        rig, _ = generated(FakeRedis2(), 3, seed=13)
        sid = all_pages(rig)[0]["sid"]
        for entry in list(rig.journal.ledger.entries.values()):
            if entry["session"] == sid:
                rig.journal.ledger.delete(
                    entry["id"]
                )  # as a session recorded before per-strategy figures
        totals = grand_totals(rig.journal.ledger.entries.values(), None, list(metas(rig.redis)))
        self.assertEqual(totals["without_figures"], 1)

    def test_a_position_open_at_the_end_is_listed_as_the_session_stored_it_not_as_a_trade(
        self,
    ) -> None:
        redis = FakeRedis2()
        rig = make_rig(redis)
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        rig.feed(
            fills(2, RUN1 + 30, A1, SOL),
            pos("PositionOpened", RUN1 + 31, A1, SOL),
            mark(SOL, "150", RUN1 + 32),
        )
        rig.epoch(epoch_of(1), NOW + 400)
        rig.flush()
        (got,) = page(rig)["sessions"]
        self.assertEqual(got["rows_total"], 1)  # the open one is not a closed position
        self.assertEqual(got["open_at_end_total"], 1)
        (open_one,) = got["open_at_end"]
        self.assertIn(open_one["source"], ("node_paper_state", "estimate", "unknown"))
        self.assertEqual(open_one["instrument_id"], SOL)
        stored = metas(redis)[got["sid"]]["closed_by_restart"][0]
        self.assertEqual(open_one["close_px"], stored["close_px"])  # as stored, nothing recomputed
        self.assertEqual(open_one["source"], stored["source"])


def open_realized(redis: FakeRedis) -> dict[str, Decimal]:
    """
    The realized part of the positions each stored session still held when it ended, from the stored
    records: the last event of a position id that is not a close.
    """
    out: dict[str, Decimal] = {}
    for key, lines in redis.lists.items():
        if not key.startswith(KEY + "rec:"):
            continue
        last: dict[str, dict[str, Any]] = {}
        for rec in sorted((json.loads(x) for x in lines), key=lambda r: r["ts"]):
            if rec.get("k") == "position" and rec.get("event") != "PositionAdjusted":
                last[rec["position_id"]] = rec
        for rec in last.values():
            money_ = rec.get("realized_pnl")
            if rec["event"] != "PositionClosed" and money_:
                out[money_["currency"]] = out.get(money_["currency"], D(0)) + D(money_["amount"])
    return out


def _ccy(row: dict[str, Any]) -> str | None:
    money = row["realized_pnl"]
    return money["currency"] if money else None


def _sign(row: dict[str, Any]) -> int:
    money = row["realized_pnl"]
    if not money:
        return 0
    amount = D(money["amount"])
    return (amount > 0) - (amount < 0)


class TestSessionSummary(unittest.TestCase):
    def meta(self, **over: Any) -> dict[str, Any]:
        base = {
            "sid": f"{RUN1}-peaaaabb",
            "started_at": float(RUN1),
            "ended_at": RUN1 + 900.0,
            "end_reason": "node_restart",
            "fills": 4,
            "trades": 2,
            "records": 9,
            "strategy_labels": {A1: {"name": "SOL Momentum", "version": 7, "deployment_id": "d1"}},
            "closed_by_restart": [],
        }
        return {**base, **over}

    def test_a_good_summary_is_rebuilt_from_known_fields(self) -> None:
        got = clean_session(
            {**self.meta(), "secret": "x", "recent_eids": ["a"]}, f"{RUN1}-peaaaabb"
        )
        assert got is not None
        self.assertEqual(tuple(got), SESSION_KEYS)
        self.assertEqual(got["end_reason"], "node_restart")
        self.assertEqual(got["labels"][A1]["name"], "SOL Momentum")
        self.assertNotIn("secret", json.dumps(got))

    def test_malformed_summaries_are_refused_or_cleaned(self) -> None:
        sid = f"{RUN1}-peaaaabb"
        for bad in (
            None,
            [],
            "x",
            {},
            self.meta(sid="other"),
            self.meta(started_at="x"),
            self.meta(started_at=True),
            self.meta(started_at=float("nan")),
        ):
            self.assertIsNone(clean_session(bad, sid))
        odd = clean_session(
            self.meta(
                end_reason="nope",
                ended_at=None,
                fills=-3,
                trades="x",
                strategy_labels={"a": 5, "b": {"name": 7}, "c": {"name": "ok", "version": True}},
                closed_by_restart="no",
            ),
            sid,
        )
        assert odd is not None
        self.assertIsNone(odd["end_reason"])
        self.assertEqual((odd["fills"], odd["trades"]), (0, 0))
        self.assertEqual(odd["ended_at"], odd["started_at"])
        self.assertEqual(list(odd["labels"]), ["c"])
        self.assertIsNone(odd["labels"]["c"]["version"])
        self.assertEqual((odd["open_at_end"], odd["open_at_end_total"]), ([], 0))

    def test_segments_come_from_the_per_strategy_summary(self) -> None:
        meta = {
            "strategy_pnl": {
                "strategies": [
                    {"key": f"{A1}@d1", "strategy_id": A1, "deployment_id": "d1"},
                    {"key": f"{A1}@d2", "strategy_id": A1, "deployment_id": "d2"},
                    "junk",
                    {"key": 5},
                ]
            }
        }
        self.assertEqual(
            segments_of(meta),
            {f"{A1}@d1": {"sid": A1, "dep": "d1"}, f"{A1}@d2": {"sid": A1, "dep": "d2"}},
        )
        self.assertEqual(segments_of({}), {})
        self.assertEqual(segments_of({"strategy_pnl": 5}), {})

    def test_build_session_counts_what_it_could_not_use(self) -> None:
        recs = [
            {
                "k": "position",
                "event": "PositionClosed",
                "eid": "c1",
                "ts": "x",
                "position_id": "P",
            },
            {"k": "fill", "eid": "f1", "ts": float("nan")},
        ]
        got = build_session({}, recs, unreadable=2)
        self.assertEqual(got["skipped"], 2 + 1 + 1)
        self.assertEqual((got["positions"]["rows"], got["fills"]["rows"]), ([], []))
        self.assertTrue(got["available"])
        self.assertFalse(build_session({}, [])["available"])


@unittest.skipUnless(HAVE_FASTAPI, "needs the dashboard's dependencies")
class TestEndpoint(unittest.TestCase):
    def app(self, sessions: int = 4) -> tuple[Any, Rig, FakeRedis]:
        from dashboard.app import create_app

        redis = FakeRedis2()
        rig, _ = generated(redis, sessions, seed=21)
        app = create_app(load_config({}), start_consumer=False, journal_client=redis)
        app.state.dashboard.journal = rig.journal
        app.state.dashboard.paper = True
        return app, rig, redis

    def get(self, app: Any, path: str) -> tuple[int, Any]:
        route, _, query = path.partition("?")
        return asyncio.run(asgi_get(app, route, query))

    def test_the_positions_and_fills_pages(self) -> None:
        app, rig, _ = self.app()
        status, body = self.get(app, "/api/paper-sessions?earlier=positions")
        self.assertEqual(status, 200)
        self.assertEqual(
            list(body),
            [
                "earlier",
                "ready",
                "paper",
                "sessions",
                "next",
                "stored",
                "skipped",
                "pending",
                "totals",
                "paper_session",
                "server_time",
            ],
        )
        self.assertEqual(body["earlier"], "positions")
        self.assertEqual(len(body["sessions"]), 3)
        self.assertEqual(body["stored"], 4)
        self.assertNotIn("listed", body)
        self.assertEqual(body["paper_session"]["sid"], rig.state.session_info()["sid"])  # type: ignore[index]
        status, nxt = self.get(app, f"/api/paper-sessions?earlier=positions&after={body['next']}")
        self.assertEqual(len(nxt["sessions"]), 1)
        self.assertIsNone(nxt["next"])
        status, fills_body = self.get(app, "/api/paper-sessions?earlier=fills&limit=1")
        self.assertEqual(fills_body["earlier"], "fills")
        self.assertEqual(len(fills_body["sessions"]), 1)
        for row in fills_body["sessions"][0]["rows"]:
            self.assertEqual(tuple(row), FILL_KEYS)
        self.assertEqual(
            list(body["totals"]),
            [
                "runs",
                "fills",
                "trades",
                "wins",
                "losses",
                "win_rate",
                "realized",
                "unrealized",
                "total",
                "fees",
                "sessions",
                "open_at_end",
                "unlisted_runs",
                "unlisted_trades",
                "without_figures",
            ],
        )

    def test_a_session_finished_but_not_stored_yet_is_announced_so_the_page_is_asked_again(
        self,
    ) -> None:
        app, rig, _ = self.app(2)
        status, body = self.get(app, "/api/paper-sessions?earlier=positions")
        self.assertEqual(body["pending"], 0)
        k = 2
        rig.epoch(epoch_of(k), RUN1 + 1000 * k + 700)
        rig.feed(account(RUN1 + 1000 * k + 5), now=RUN1 + 1000 * k + 700)
        labelled(rig, {A1: label("depP")}, RUN1 + 1000 * k + 800, epoch_of(k))
        trade(rig, 401, RUN1 + 1000 * k + 810, A1, "5")
        rig.epoch(
            epoch_of(k + 1), RUN1 + 1000 * k + 1500
        )  # the session ends; the store has not run yet
        status, body = self.get(app, "/api/paper-sessions?earlier=positions&limit=5")
        self.assertEqual(body["pending"], 1)
        self.assertEqual(len(body["sessions"]), 2)  # the finished one is not in the page yet
        rig.flush()
        status, body = self.get(app, "/api/paper-sessions?earlier=positions&limit=5")
        self.assertEqual((body["pending"], len(body["sessions"])), (0, 3))

    def test_the_totals_mode_reads_no_redis(self) -> None:
        app, _, redis = self.app()
        redis.fail = True
        status, body = self.get(app, "/api/paper-sessions?earlier=totals")
        self.assertEqual(status, 200)
        self.assertEqual(
            list(body), ["earlier", "ready", "paper", "totals", "paper_session", "server_time"]
        )
        self.assertNotIn("unlisted_runs", body["totals"])
        self.assertIn("open_at_end", body["totals"])
        status, body = self.get(app, "/api/paper-sessions?earlier=positions")
        self.assertEqual((status, body["error"]), (503, "unavailable"))

    def test_bad_queries_are_422(self) -> None:
        app, _, _ = self.app()
        for query in (
            "earlier=nope",
            "earlier=positions&limit=0",
            "earlier=positions&limit=6",
            "earlier=positions&limit=x",
            "earlier=positions&limit=-1",
            "earlier=fills&after=nope",
            "earlier=positions&ledger=runs",
        ):
            status, body = self.get(app, "/api/paper-sessions?" + query)
            self.assertEqual((status, body["error"]), (422, "bad_request"), query)

    def test_the_old_answers_are_unchanged(self) -> None:
        app, _, _ = self.app()
        status, body = self.get(app, "/api/paper-sessions")
        self.assertEqual(sorted(body), ["max_sessions", "server_time", "sessions"])
        status, body = self.get(app, "/api/paper-sessions?ledger=runs")
        self.assertEqual(body["ledger"], "runs")

    def test_a_real_mode_has_nothing_to_list_and_reads_nothing(self) -> None:
        app, _, redis = self.app()
        app.state.dashboard.paper = False
        redis.fail = True  # a read would be a 503
        status, body = self.get(app, "/api/paper-sessions?earlier=positions")
        self.assertEqual(status, 200)
        self.assertEqual((body["paper"], body["sessions"], body["totals"]), (False, [], None))
        self.assertEqual(
            list(body),
            [
                "earlier",
                "ready",
                "paper",
                "sessions",
                "next",
                "stored",
                "skipped",
                "pending",
                "totals",
                "paper_session",
                "server_time",
            ],
        )

    def test_the_snapshot_does_not_grow_with_the_stored_sessions(self) -> None:
        sizes = []
        for count in (1, 12):
            redis = FakeRedis2()
            generated(redis, count, seed=22)
            fresh = Rig(redis)  # a dashboard process that starts on what the journal holds
            fresh.epoch(epoch_of(99), RUN1 + 99_000)
            fresh.run(fresh.store.load(redis))
            sizes.append(json.dumps(fresh.state.snapshot(RUN1 + 99_100)))
        self.assertLess(abs(len(sizes[1]) - len(sizes[0])), 120)
        self.assertEqual(sorted(json.loads(sizes[0])), sorted(json.loads(sizes[1])))

    def test_reading_pages_writes_nothing_to_redis(self) -> None:
        app, _, redis = self.app()
        before = (
            dict(redis.kv),
            {k: list(v) for k, v in redis.lists.items()},
            {k: dict(v) for k, v in redis.zsets.items()},
        )
        for query in ("earlier=positions", "earlier=fills", "earlier=totals"):
            self.get(app, "/api/paper-sessions?" + query)
        after = (
            dict(redis.kv),
            {k: list(v) for k, v in redis.lists.items()},
            {k: dict(v) for k, v in redis.zsets.items()},
        )
        self.assertEqual(before, after)


class TestReviewRound1(unittest.TestCase):
    """
    Patch D57, review round 1 (Opus): B1, B2 and the notes that asked for a test.
    """

    def test_b1_a_position_left_open_with_a_realized_fee_is_named_in_the_totals_not_in_the_rows(
        self,
    ) -> None:
        redis = FakeRedis2()
        rig = make_rig(redis)
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        rig.feed(
            fills(2, RUN1 + 30, A1, SOL),
            pos("PositionOpened", RUN1 + 31, A1, SOL, realized_pnl=money("-1.925")),
            mark(SOL, "150", RUN1 + 32),
        )
        rig.epoch(epoch_of(1), NOW + 400)
        rig.flush()
        (got,) = page(rig)["sessions"]
        totals = grand_totals(rig.journal.ledger.entries.values(), None, [got["sid"]])
        net = sum(D(r["realized_pnl"]["amount"]) for r in got["rows"])
        self.assertEqual((got["rows_total"], net), (1, D(50)))
        self.assertEqual(
            D(totals["realized"]["USDT"]) - net, D("-1.925")
        )  # the open position's part
        self.assertEqual(totals["open_at_end"], 1)
        self.assertEqual(totals["trades"], 1)

    def append_to(self, rig: Rig, sid: str, *records: dict[str, Any]) -> None:
        rig.redis.lists[KEY + f"rec:{sid}"] += [json.dumps(r) for r in records]
        rig.store.earlier_cache.clear()

    def test_b2_a_record_with_a_non_text_field_is_counted_not_a_failed_page(self) -> None:
        rig, _ = generated(FakeRedis2(), 6, seed=2)
        sids = [s["sid"] for s in all_pages(rig, limit=5)]
        bad = (
            {
                "k": "position",
                "event": "PositionClosed",
                "eid": "PositionClosed:z:z",
                "ts": 7.0,
                "position_id": "R",
                "side": {"x": 1},
            },
            {
                "k": "position",
                "event": ["PositionClosed"],
                "eid": "PositionClosed:y:y",
                "ts": 8.0,
                "position_id": "R2",
                "side": [1],
            },
            {"k": "fill", "eid": "f-z", "ts": 9.0, "side": {"x": 1}, "event": ["x"]},
            {
                "k": "position",
                "event": "PositionClosed",
                "eid": "PositionClosed:w:w",
                "ts": 6.0,
                "position_id": "R3",
                "instrument_id": ["BTC"],
                "realized_pnl": {"amount": "1", "currency": "USDT"},
            },
        )
        for index in (0, 3):  # the newest session, and one on a later page
            self.append_to(rig, sids[index], *bad)
        for kind in ("positions", "fills"):
            got = {s["sid"]: s for s in all_pages(rig, kind, limit=2)}
            self.assertEqual(set(got), set(sids))  # every session is still reached
            for index in (0, 3):
                self.assertGreaterEqual(got[sids[index]]["skipped"], 4, (kind, index))
        self.assertEqual(page(rig, after=sids[2], limit=2)["skipped"], 0)

    def test_b2_a_session_whose_build_fails_is_skipped_counted_and_not_rebuilt(self) -> None:
        rig, _ = generated(FakeRedis2(), 4, seed=2)
        sids = [s["sid"] for s in all_pages(rig, limit=5)]
        rig.store.earlier_cache.clear()
        calls: list[int] = []
        real = earlier.build_session

        def flaky(segments: Any, records: Any, unreadable: int = 0) -> Any:
            calls.append(1)
            if len(calls) == 1:
                raise ValueError("a shape nobody foresaw")
            return real(segments, records, unreadable)

        with mock.patch("dashboard.journal.build_session", flaky):
            first = page(rig, limit=5)
            again = page(rig, limit=5)
        self.assertEqual(first["skipped"], 1)
        self.assertEqual(len(first["sessions"]), len(sids) - 1)
        self.assertEqual(
            [s["sid"] for s in first["sessions"]], sids[1:]
        )  # the next ones are reached
        self.assertEqual(again["skipped"], 1)
        self.assertEqual(len(calls), len(sids))  # the failed session was not built again
        self.assertEqual(page(rig, after=sids[0], limit=1)["sessions"][0]["sid"], sids[1])

    @staticmethod
    def app_over(redis: FakeRedis, loaded: bool = True) -> Any:
        from dashboard.app import create_app

        app = create_app(load_config({}), start_consumer=False, journal_client=redis)
        state = app.state.dashboard
        if loaded:
            state.journal = Rig(redis).journal
        state.paper = True
        return app

    @unittest.skipUnless(HAVE_FASTAPI, "needs the dashboard's dependencies")
    def test_n2_no_totals_while_the_journal_is_not_loaded(self) -> None:
        redis = FakeRedis2()
        generated(redis, 3, seed=3)
        app = self.app_over(redis, loaded=False)
        for kind in ("positions", "fills", "totals"):
            status, body = asyncio.run(asgi_get(app, "/api/paper-sessions", f"earlier={kind}"))
            self.assertEqual((status, body["ready"], body["totals"]), (200, False, None), kind)

    def test_n3_a_session_being_written_still_counts_as_not_stored(self) -> None:
        rig, _ = generated(FakeRedis2(), 2, seed=4)
        k = 2
        rig.epoch(epoch_of(k), RUN1 + 1000 * k + 700)
        rig.feed(account(RUN1 + 1000 * k + 5), now=RUN1 + 1000 * k + 700)
        labelled(rig, {A1: label("depW")}, RUN1 + 1000 * k + 800, epoch_of(k))
        trade(rig, 402, RUN1 + 1000 * k + 810, A1, "5")
        rig.epoch(epoch_of(k + 1), RUN1 + 1000 * k + 1500)
        self.assertEqual(rig.journal.unsaved_sessions(), 1)
        ops, queued, version = rig.journal.take_pending()  # the batch is being written
        self.assertEqual(rig.journal.unsaved_sessions(), 1)
        rig.journal.ack(queued, version)
        self.assertEqual(rig.journal.unsaved_sessions(), 0)
        self.assertTrue(ops)

    @unittest.skipUnless(HAVE_FASTAPI, "needs the dashboard's dependencies")
    def test_n3_the_totals_route_leaves_out_the_live_session(self) -> None:
        redis = FakeRedis2()
        rig, _ = generated(redis, 3, seed=5)
        live = rig.state.session_info()["sid"]  # type: ignore[index]
        base = RUN1 + 3000
        labelled(rig, {A1: label("depL")}, base + 40, epoch_of(3))
        trade(rig, 451, base + 50, A1, "7")
        labelled(rig, {}, base + 100, epoch_of(3))
        labelled(rig, {}, base + 130, epoch_of(3))
        ended = [e for e in rig.journal.ledger.entries.values() if e["session"] == live]
        self.assertTrue(ended)
        from dashboard.app import create_app

        app = create_app(load_config({}), start_consumer=False, journal_client=redis)
        app.state.dashboard.journal = rig.journal
        app.state.dashboard.paper = True
        status, body = asyncio.run(asgi_get(app, "/api/paper-sessions", "earlier=totals"))
        every = sum(e["trades"] for e in rig.journal.ledger.entries.values())
        self.assertEqual(body["totals"]["trades"], every - sum(e["trades"] for e in ended))
        self.assertLess(body["totals"]["trades"], every)

    def test_n4_requests_at_the_same_time_share_one_read_and_the_build_is_off_the_loop(
        self,
    ) -> None:
        import threading

        class Slow(FakeRedis2):
            reads = 0

            async def lrange(self, key: str, start: int, end: int) -> list[str]:
                if key.startswith(KEY + "rec:"):
                    Slow.reads += 1
                    await asyncio.sleep(0.05)
                return await super().lrange(key, start, end)

        redis = Slow()
        rig, _ = generated(redis, 3, seed=6)
        rig.store.earlier_cache.clear()
        Slow.reads = 0
        threads: list[str] = []
        real = earlier.build_session

        def spy(segments: Any, records: Any, unreadable: int = 0) -> Any:
            threads.append(threading.current_thread().name)
            return real(segments, records, unreadable)

        async def both() -> list[dict[str, Any]]:
            return list(
                await asyncio.gather(
                    rig.store.earlier_page(redis, "positions", None, 1),
                    rig.store.earlier_page(redis, "fills", None, 1),
                    rig.store.earlier_page(redis, "positions", None, 1),
                )
            )

        with mock.patch("dashboard.journal.build_session", spy):
            first, second, third = rig.run(both())
        self.assertEqual(Slow.reads, 1)  # one read of the session for three requests
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], threading.main_thread().name)
        self.assertEqual(first["sessions"], third["sessions"])
        self.assertEqual(len(second["sessions"]), 1)

    def test_n4_a_failed_read_is_raised_to_every_waiter_and_not_cached(self) -> None:
        class Down(FakeRedis2):
            fail_records = False

            async def lrange(self, key: str, start: int, end: int) -> list[str]:
                if Down.fail_records and key.startswith(KEY + "rec:"):
                    await asyncio.sleep(0.01)
                    raise ConnectionError("redis down")
                return await super().lrange(key, start, end)

        redis = Down()
        rig, _ = generated(redis, 2, seed=7)
        rig.store.earlier_cache.clear()
        Down.fail_records = True

        async def both() -> list[Any]:
            return await asyncio.gather(
                rig.store.earlier_page(redis, "positions", None, 1),
                rig.store.earlier_page(redis, "fills", None, 1),
                return_exceptions=True,
            )

        got = rig.run(both())
        Down.fail_records = False
        self.assertTrue(all(isinstance(g, ConnectionError) for g in got))
        self.assertEqual(len(rig.store.earlier_cache), 0)
        self.assertEqual(rig.store._earlier_inflight, {})

    def test_n4_what_is_read_for_one_session_is_bounded_and_the_rest_counted(self) -> None:
        rig, _ = generated(FakeRedis2(), 4, seed=1)
        sid = max(all_pages(rig), key=lambda s: s["rows_total"])["sid"]
        stored = len(rig.redis.lists[KEY + f"rec:{sid}"])
        self.assertGreater(stored, 12)
        rig.store.earlier_cache.clear()
        with mock.patch("dashboard.journal.READ_LIMIT", 10):
            got = {s["sid"]: s for s in all_pages(rig)}[sid]
        self.assertTrue(got["truncated"])
        self.assertGreaterEqual(got["skipped"], 1)
        self.assertLessEqual(got["rows_total"], 10)

    @unittest.skipUnless(HAVE_FASTAPI, "needs the dashboard's dependencies")
    def test_n10_parameters_the_mode_does_not_use_are_refused(self) -> None:
        redis = FakeRedis2()
        generated(redis, 2, seed=8)
        app = self.app_over(redis)
        sid = "1768474200-peaaaabb"
        for query in (
            "earlier=positions&offset=1",
            "earlier=positions&q=x",
            "earlier=positions&idle=1",
            "earlier=fills&session=" + sid,
            "earlier=fills&instrument_id=BTCUSDT-LINEAR.BYBIT",
            "earlier=positions&run=" + "a" * 16,
            "earlier=totals&limit=2",
            "earlier=totals&after=" + sid,
        ):
            status, body = asyncio.run(asgi_get(app, "/api/paper-sessions", query))
            self.assertEqual((status, body["error"]), (422, "bad_request"), query)
            self.assertIn("cannot be used with earlier=", body["message"])
        for query in ("earlier=positions&limit=2", "earlier=fills&after=" + sid, "earlier=totals"):
            status, _ = asyncio.run(asgi_get(app, "/api/paper-sessions", query))
            self.assertEqual(status, 200, query)


class TestStoreSurface(unittest.TestCase):
    def test_the_store_has_one_new_method_and_no_new_write(self) -> None:
        import inspect

        source = inspect.getsource(JournalStore.earlier_page) + inspect.getsource(
            JournalStore._read_earlier
        )
        for write in (".set(", ".rpush(", ".zadd(", ".delete(", ".zrem(", ".expire(", "pipeline"):
            self.assertNotIn(write, source)
        self.assertTrue(JournalStore(TRADER, PaperJournal()).key("meta", "x").startswith(KEY))


if __name__ == "__main__":
    unittest.main()
