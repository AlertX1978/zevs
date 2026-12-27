"""
Host-side tests for Patch D53: strategy runs and the strategy ledger (`ledger.py`, their tracking in
`journal.py`, the live P&L table in `state.py` and the read-only `ledger=runs` / `run=` queries of
`/api/paper-sessions`).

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

from dashboard.config import load_config
from dashboard.consumer import StreamConsumer
from dashboard.journal import (
    MAX_ACTIVE_RUNS,
    RUN_STOP_GRACE_S,
    JournalStore,
    PaperJournal,
)
from dashboard.labels import extract_strategy_labels, labels_complete
from dashboard.ledger import (
    ENTRY_KEYS,
    Ledger,
    build_entry,
    clean_entry,
    entries_from_meta,
    run_id,
    select_records,
    totals_of,
)
from dashboard.state import DashboardState
from dashboard.strategy_pnl import Acc
from dashboard.test_journal import (
    EPOCH1,
    EPOCH2,
    EPOCH3,
    HAVE_FASTAPI,
    INST,
    NOW,
    RUN1,
    TRADER,
    FakeRedis,
    FakeRedisValue,
    Rig,
    account,
    asgi_get,
)
from dashboard.test_position_history import SID as PH_SID
from dashboard.test_position_history import T0
from dashboard.test_position_history import label as ph_label
from dashboard.test_position_history import trade as ph_trade
from dashboard.test_strategy_pnl import closed, fills, mark, pos, psample

D = Decimal
KEY = f"{TRADER}:dashboard:paper_journal:"
ETH = "ETHUSDT-LINEAR.BYBIT"
SOL = "SOLUSDT-LINEAR.BYBIT"
A1, A2, B1 = "GraphStrategy-a1", "GraphStrategy-a2", "GraphStrategy-b1"


def label(
    dep: str, name: str = "SOL Momentum", version: int = 7, inst: str = SOL
) -> dict[str, Any]:
    return {"name": name, "version": version, "deployment_id": dep, "instrument_id": inst}


class FakeRedis2(FakeRedis):
    """
    `FakeRedis` plus what the ledger store needs beyond it (`zrem` on a pipeline exists already).
    """

    def keys_with(self, part: str) -> list[str]:
        return sorted(k for k in self.keys() if part in k)


def trade(rig: Rig, n: int, ts: float, sid: str, pnl: str, inst: str = SOL) -> None:
    """
    A whole trade: fill, open, fill, close (one position id per strategy id and instrument).
    """
    rig.feed(
        fills(n, ts, sid, inst),
        pos("PositionOpened", ts + 1, sid, inst),
        fills(n + 500, ts + 5, sid, inst),
        closed(ts + 6, pnl, sid, inst),
    )


def labelled(rig: Rig, labels: dict[str, dict[str, Any]], now: float, epoch: str = EPOCH1) -> None:
    rig.state.set_strategy_labels(labels, epoch, now=now)


def entries(rig: Rig) -> list[dict[str, Any]]:
    return rig.journal.ledger._newest_first()


def assert_whole(case: unittest.TestCase, rig: Rig, tag: Any) -> None:
    """
    The check that must hold at every moment of a live session (review of Patch D53): the open positions of the
    rows are all of the session's, and the running rows plus the ended runs of this session are the whole
    session, per currency and field.
    """
    table = rig.state.pnl_table(NOW + 5000)
    whole = table["session"]
    rows = table["strategies"]
    case.assertEqual(sum(r["open_positions"] for r in rows), whole["open_positions"], tag)
    sid = rig.journal.current.meta["sid"]  # type: ignore[union-attr]
    ended = [e for e in entries(rig) if e["session"] == sid]
    combined = table["combined"]
    case.assertEqual(combined["trades"] + sum(e["trades"] for e in ended), whole["trades"], tag)
    case.assertEqual(combined["fills"] + sum(e["fills"] for e in ended), whole["fills"], tag)
    for ccy, figures in whole["currencies"].items():
        for field in ("realized", "unrealized", "total", "fees"):
            have = D(combined["currencies"].get(ccy, {}).get(field, "0")) + sum(
                D(e["currencies"][ccy][field]) for e in ended if ccy in e["currencies"]
            )
            case.assertEqual(have, D(figures[field]), (tag, ccy, field))


def stored_entries(redis: FakeRedis) -> dict[str, dict[str, Any]]:
    out = {}
    for k, v in redis.kv.items():
        if k.startswith(KEY + "ledger:run:"):
            out[k.rsplit(":", 1)[1]] = json.loads(v)
    return out


def make_rig(redis: FakeRedis | None = None) -> Rig:
    rig = Rig(redis or FakeRedis2())
    rig.epoch(EPOCH1)
    rig.feed(account(RUN1 + 5))
    return rig


class TestEntryValidation(unittest.TestCase):
    def good(self, **over: Any) -> dict[str, Any]:
        doc = {
            "id": "ab" * 8,
            "session": f"{RUN1}-pe",
            "strategy_id": A1,
            "deployment_id": "dep1",
            "name": "SOL Momentum",
            "version": 7,
            "instrument_id": SOL,
            "started_at": 100.0,
            "ended_at": 200.0,
            "ended_by": "stopped",
            "fills": 4,
            "trades": 2,
            "wins": 1,
            "losses": 1,
            "currencies": {"USDT": {"realized": "5", "unrealized": "0", "total": "5", "fees": "1"}},
            "sids": [A1],
            "keys": [f"{A1}@dep1"],
        }
        doc.update(over)
        return doc

    def test_a_good_document_becomes_an_entry_with_every_key_in_order(self) -> None:
        entry = clean_entry(self.good())
        assert entry is not None
        self.assertEqual(tuple(entry), ENTRY_KEYS)
        self.assertEqual(entry["duration_s"], 100.0)
        self.assertEqual(entry["win_rate"], 0.5)
        self.assertFalse(entry["idle"])
        self.assertEqual(entry["ended_by"], "stopped")

    def test_a_run_without_a_fill_is_idle(self) -> None:
        entry = clean_entry(self.good(fills=0, trades=0, wins=0, losses=0, currencies={}))
        assert entry is not None
        self.assertTrue(entry["idle"])

    def test_malformed_documents_are_refused_never_raised(self) -> None:
        bad = [
            None,
            [],
            "x",
            1,
            {},
            self.good(id=5),
            self.good(id=""),
            self.good(session=None),
            self.good(started_at=float("nan")),
            self.good(started_at=float("inf")),
            self.good(ended_at="9"),
            self.good(started_at=True),
            self.good(started_at=10**400),
            self.good(strategy_id=None, sids=[]),
            self.good(id="x" * 100),
        ]
        for doc in bad:
            self.assertIsNone(clean_entry(doc), doc)

    def test_odd_values_inside_a_usable_document_are_cleaned_not_trusted(self) -> None:
        entry = clean_entry(
            self.good(
                name="bad\ud800name",
                version=True,
                instrument_id=["x"],
                ended_by="exploded",
                fills=-3,
                trades="5",
                wins=99,
                currencies={
                    "USDT": {"realized": "nan", "unrealized": "0", "total": "0", "fees": "0"},
                    "BTC": {"realized": "1", "unrealized": "0", "total": "1", "fees": "0"},
                    5: {},
                },
                open_at_end=[{"position_id": 5, "pnl": {"amount": "inf", "currency": "USDT"}}, 4],
                sids=[A1, A1, 5, "x" * 99],
                ended_at=50.0,
            )
        )
        assert entry is not None
        self.assertIsNone(entry["name"])
        self.assertIsNone(entry["version"])
        self.assertIsNone(entry["instrument_id"])
        self.assertEqual(entry["ended_by"], "unknown")
        self.assertEqual((entry["fills"], entry["trades"], entry["wins"]), (0, 0, 0))
        self.assertEqual(list(entry["currencies"]), ["BTC"])
        self.assertEqual(entry["ended_at"], 100.0)  # never before the start
        self.assertEqual(entry["sids"], [A1])
        self.assertEqual(len(entry["open_at_end"]), 1)
        self.assertIsNone(entry["open_at_end"][0]["pnl"])
        json.dumps(entry, allow_nan=False)

    def test_win_and_loss_counts_never_exceed_the_trades(self) -> None:
        entry = clean_entry(self.good(trades=2, wins=5, losses=5))
        assert entry is not None
        self.assertEqual((entry["wins"], entry["losses"]), (2, 0))


class TestLedgerIndex(unittest.TestCase):
    def entry(self, n: int, *, idle: bool = False, **over: Any) -> dict[str, Any]:
        acc = Acc()
        if not idle:
            acc.fills, acc.trades, acc.wins = 2, 1, 1
            acc.realized["USDT"] = D(n)
            acc.fees["USDT"] = D("0.5")
        entry = build_entry(
            session=over.pop("session", f"{RUN1}-pe"),
            key=f"{A1}@dep{n}",
            sids=[A1],
            keys=[f"{A1}@dep{n}"],
            deployment_id=f"dep{n}",
            label={
                "name": over.pop("name", "SOL Momentum"),
                "version": 7,
                "instrument_id": over.pop("inst", SOL),
            },
            started_at=1000.0 + n,
            ended_at=2000.0 + n,
            ended_by="stopped",
            acc=acc,
        )
        assert entry is not None
        return entry

    def test_newest_first_with_totals_of_everything_that_passes(self) -> None:
        ledger = Ledger()
        for n in (1, 3, 2):
            ledger.put(self.entry(n))
        page = ledger.page(2, 0)
        self.assertEqual([e["deployment_id"] for e in page["runs"]], ["dep3", "dep2"])
        self.assertEqual(page["total"], 3)
        self.assertEqual(page["totals"]["trades"], 3)
        self.assertEqual(page["totals"]["realized"], {"USDT": "6.000000"})
        self.assertEqual(page["totals"]["fees"], {"USDT": "1.500000"})
        self.assertEqual(ledger.page(2, 2)["runs"][0]["deployment_id"], "dep1")

    def test_filters_by_coin_text_and_session(self) -> None:
        ledger = Ledger()
        ledger.put(self.entry(1, inst=SOL))
        ledger.put(self.entry(2, inst=ETH, name="ETH Trend"))
        ledger.put(self.entry(3, inst=SOL, session=f"{RUN1 + 9}-pe"))
        self.assertEqual(ledger.page(10, 0, instrument_id=ETH)["total"], 1)
        self.assertEqual(ledger.page(10, 0, q="trend")["total"], 1)
        self.assertEqual(ledger.page(10, 0, q="SOL MOMENTUM v7")["total"], 2)
        self.assertEqual(ledger.page(10, 0, q="dep2")["total"], 1)
        self.assertEqual(ledger.page(10, 0, q="nothing")["total"], 0)
        self.assertEqual(ledger.page(10, 0, session=f"{RUN1 + 9}-pe")["total"], 1)
        self.assertEqual(ledger.page(10, 0, q="nothing")["totals"]["runs"], 0)

    def test_runs_without_a_fill_are_hidden_unless_asked_for(self) -> None:
        ledger = Ledger()
        ledger.put(self.entry(1))
        ledger.put(self.entry(2, idle=True))
        page = ledger.page(10, 0)
        self.assertEqual((page["total"], page["idle_hidden"]), (1, 1))
        shown = ledger.page(10, 0, include_idle=True)
        self.assertEqual((shown["total"], shown["idle_hidden"]), (2, 0))

    def test_the_bounds_drop_idle_runs_first_and_the_oldest_next(self) -> None:
        ledger = Ledger(max_runs=5, max_idle=2)
        dropped: list[str] = []
        for n in range(1, 4):
            dropped += ledger.put(self.entry(n, idle=True))
        self.assertEqual(len(ledger.entries), 2)  # at most 2 idle
        self.assertEqual(dropped, [self.entry(1)["id"]])
        for n in range(10, 16):
            dropped += ledger.put(self.entry(n))
        self.assertLessEqual(len(ledger.entries), 5)
        self.assertEqual(ledger.idle_count(), 0)  # the idle ones went before any run that traded
        kept = sorted(e["deployment_id"] for e in ledger.entries.values())
        self.assertEqual(kept, ["dep11", "dep12", "dep13", "dep14", "dep15"])

    def test_putting_the_same_id_twice_is_one_entry(self) -> None:
        ledger = Ledger()
        ledger.put(self.entry(1))
        ledger.put(self.entry(1))
        self.assertEqual(len(ledger), 1)

    def test_totals_never_add_currencies(self) -> None:
        a, b = self.entry(1), self.entry(2)
        b["currencies"] = {"BTC": {"realized": "1", "unrealized": "0", "total": "1", "fees": "0"}}
        self.assertEqual(totals_of([a, b])["realized"], {"BTC": "1.000000", "USDT": "1.000000"})


def run_a_stop(rig: Rig) -> None:
    """
    Two deployments run; a1 trades and is stopped by the user while flat, b1 keeps running.
    """
    labelled(rig, {A1: label("dep1"), B1: label("dep2", "BTC Trend", 2, INST)}, NOW)
    trade(rig, 1, RUN1 + 20, A1, "50")
    trade(rig, 2, RUN1 + 40, B1, "-5", INST)
    labelled(
        rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 100
    )  # a1 is gone from the status


class TestRunTracking(unittest.TestCase):
    def test_a_listed_deployment_starts_a_run_and_it_is_not_in_the_ledger_while_it_runs(
        self,
    ) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        runs = rig.journal.current.meta["runs"]  # type: ignore[union-attr]
        self.assertEqual(list(runs), [f"{A1}@dep1"])
        self.assertEqual(runs[f"{A1}@dep1"]["started_at"], NOW)
        self.assertEqual(entries(rig), [])

    def test_a_stopped_deployment_ends_its_run_and_leaves_the_live_table(self) -> None:
        rig = make_rig()
        run_a_stop(rig)
        # missing for less than the grace period (15 s): still a running strategy
        self.assertEqual(entries(rig), [])
        self.assertEqual(RUN_STOP_GRACE_S, 15.0)
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 100 + 14)
        self.assertEqual(entries(rig), [])
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 100 + 16)
        (entry,) = entries(rig)
        self.assertEqual(entry["deployment_id"], "dep1")
        self.assertEqual(entry["ended_by"], "removed")
        self.assertEqual(entry["started_at"], NOW)
        self.assertEqual(
            entry["ended_at"], NOW + 100
        )  # when it was first missed, not when it was sure
        self.assertEqual((entry["fills"], entry["trades"], entry["wins"]), (2, 1, 1))
        self.assertEqual(entry["currencies"]["USDT"]["realized"], "50.0000")
        self.assertEqual(entry["name"], "SOL Momentum")
        self.assertEqual(entry["instrument_id"], SOL)
        table = rig.state.pnl_table(NOW + 200)
        self.assertEqual([r["deployment_id"] for r in table["strategies"]], ["dep2"])
        self.assertEqual(table["combined"]["currencies"]["USDT"]["realized"], "-5.0000")
        self.assertEqual(table["session"]["currencies"]["USDT"]["realized"], "45.0000")
        self.assertEqual(table["ended_runs"], 1)
        self.assertNotIn(f"{A1}@dep1", table["series"])

    def test_an_ended_run_is_not_sampled_any_more_but_keeps_its_curve(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1"), B1: label("dep2", "BTC Trend", 2, INST)}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        trade(rig, 2, RUN1 + 40, B1, "-5", INST)
        for t in (0, 10, 70):
            psample(rig.state, NOW + t)
        key = f"{A1}@dep1"
        before = list(rig.state.pnl.curves[key].points)
        self.assertGreaterEqual(len(before), 2)
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 100)
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 100 + RUN_STOP_GRACE_S)
        self.assertEqual(len(entries(rig)), 1)
        for t in (200, 300, 400):  # a running strategy is sampled at least every minute
            psample(rig.state, NOW + t)
        self.assertEqual(
            rig.state.pnl.curves[key].points, type(rig.state.pnl.curves[key].points)(before)
        )
        self.assertGreater(len(rig.state.pnl.curves[f"{B1}@dep2"].points), 2)
        self.assertEqual(rig.state.pnl_series([key])["series"][key], [list(p) for p in before])
        self.assertNotIn(key, rig.state.pnl_table(NOW + 400)["series"])

    def test_a_missing_label_for_a_moment_does_not_end_a_run(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        labelled(rig, {}, NOW + 50)  # a status without deployments for a moment
        labelled(rig, {}, NOW + 50 + 14)  # the grace period is 15 s
        labelled(rig, {A1: label("dep1")}, NOW + 50 + 14.5)  # and it is back
        labelled(rig, {A1: label("dep1")}, NOW + 200)
        self.assertEqual(entries(rig), [])
        self.assertEqual(len(rig.state.pnl_table(NOW + 200)["strategies"]), 1)

    def test_a_status_of_an_unknown_shape_never_stops_anything(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        rig.state.set_strategy_labels({}, EPOCH1, now=NOW + 60, complete=False)
        rig.state.set_strategy_labels({}, EPOCH1, now=NOW + 600, complete=False)
        self.assertEqual(entries(rig), [])
        # the journal refuses it on its own as well (the state's own guard is the first of two)
        rig.journal.note_labels({}, EPOCH1, now=NOW + 700, complete=False)
        rig.journal.note_labels({}, EPOCH1, now=NOW + 800, complete=False)
        self.assertEqual(entries(rig), [])
        self.assertTrue(labels_complete({"engine": "multi", "deployments": []}))
        self.assertTrue(labels_complete({"engine": "single", "deployment": {"state": "none"}}))
        self.assertFalse(labels_complete({"engine": "multi", "deployments": "x"}))
        self.assertFalse(labels_complete({"engine": "single"}))
        self.assertFalse(labels_complete(None))
        self.assertFalse(labels_complete([]))
        self.assertEqual(extract_strategy_labels({"engine": "multi", "deployments": 5}), {})

    def test_a_session_sealed_by_a_restart_in_progress_ends_no_run_by_absence(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        rig.state.set_node_info("demo", True, EPOCH1, now=NOW + 10, child_started_at=RUN1 + 600)
        labelled(rig, {}, NOW + 20)
        labelled(rig, {}, NOW + 20 + 10 * RUN_STOP_GRACE_S)
        self.assertEqual(entries(rig), [])
        rig.epoch(EPOCH2, NOW + 400)  # the restart arrives: the run ends with the session
        (entry,) = entries(rig)
        self.assertEqual(entry["ended_by"], "node_restart")

    def test_a_stopped_run_with_an_open_position_stays_in_the_table_marked_stopping(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        rig.feed(fills(1, RUN1 + 20, A1, SOL), pos("PositionOpened", RUN1 + 21, A1, SOL))
        labelled(rig, {}, NOW + 50)
        labelled(rig, {}, NOW + 50 + RUN_STOP_GRACE_S + 1)
        self.assertEqual(entries(rig), [])  # not in the ledger: its position is still open
        table = rig.state.pnl_table(NOW + 100)
        (row,) = table["strategies"]
        self.assertEqual(row["run_state"], "stopping")
        self.assertEqual(row["open_positions"], 1)
        rig.feed(closed(NOW + 90, "7", A1, SOL))
        (entry,) = entries(rig)
        self.assertEqual(entry["ended_by"], "removed")
        self.assertEqual(entry["ended_at"], NOW + 90)  # the close of its last position
        self.assertEqual(rig.state.pnl_table(NOW + 100)["strategies"], [])

    def test_a_running_strategy_row_says_running(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        (row,) = rig.state.pnl_table(NOW + 30)["strategies"]
        self.assertEqual(row["run_state"], "running")

    def test_a_strategy_id_reused_by_another_deployment_replaces_the_run(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        labelled(rig, {A1: label("dep2", "SOL Trend", 1)}, NOW + 60)
        (entry,) = entries(rig)
        self.assertEqual((entry["deployment_id"], entry["ended_by"]), ("dep1", "replaced"))
        self.assertEqual(entry["replaced_by"], "SOL Trend v1")
        self.assertEqual(entry["ended_at"], NOW + 60)
        trade(rig, 5, RUN1 + 80, A1, "-10")
        table = rig.state.pnl_table(NOW + 100)
        self.assertEqual([r["deployment_id"] for r in table["strategies"]], ["dep2"])
        self.assertEqual(table["combined"]["currencies"]["USDT"]["realized"], "-10.0000")
        self.assertEqual(table["session"]["currencies"]["USDT"]["realized"], "40.0000")
        self.assertTrue(entry["shared"] is False or entry["shared"] is True)

    def test_the_same_deployment_listed_again_continues_its_run(self) -> None:
        rig = make_rig()
        run_a_stop(rig)
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 200)
        self.assertEqual(len(entries(rig)), 1)
        labelled(rig, {A1: label("dep1"), B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 300)
        self.assertEqual(entries(rig), [])  # the run is running again, with its first start
        run = rig.journal.current.meta["runs"][f"{A1}@dep1"]  # type: ignore[union-attr]
        self.assertEqual(run["started_at"], NOW)
        self.assertEqual(len(rig.state.pnl_table(NOW + 310)["strategies"]), 2)

    def test_the_session_end_ends_every_run_with_its_reason(self) -> None:
        for epoch, reason in (
            (EPOCH2, "node_restart"),
            (EPOCH3, "paper_reset"),
            ("testnet", "mode_switch"),
        ):
            rig = make_rig()
            labelled(rig, {A1: label("dep1")}, NOW)
            trade(rig, 1, RUN1 + 20, A1, "50")
            rig.epoch(epoch, NOW + 300, paper=epoch != "testnet")
            (entry,) = entries(rig)
            self.assertEqual(entry["ended_by"], reason)
            self.assertEqual(entry["currencies"]["USDT"]["realized"], "50.0000")

    def test_a_position_still_open_at_the_end_is_listed_and_the_total_agrees_with_the_summary(
        self,
    ) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        rig.feed(fills(1, RUN1 + 20, A1, SOL), pos("PositionOpened", RUN1 + 21, A1, SOL))
        rig.feed(mark(SOL, "71", RUN1 + 22))
        rig.epoch(EPOCH2, NOW + 300)
        rig.flush()
        (entry,) = entries(rig)
        self.assertEqual(entry["open_positions"], 1)
        self.assertEqual(len(entry["open_at_end"]), 1)
        self.assertEqual(entry["open_at_end"][0]["position_id"], f"{SOL}-{A1}")
        (summary,) = rig.sessions()
        row = summary["strategy_pnl"]["combined"]["currencies"]
        self.assertEqual(entry["currencies"], row)

    def test_a_session_without_activity_leaves_no_runs(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1"), B1: label("dep2", "BTC Trend", 2, INST)}, NOW)
        rig.epoch(EPOCH2, NOW + 300)
        self.assertEqual(entries(rig), [])
        self.assertEqual(rig.journal.ledger.page(10, 0, include_idle=True)["total"], 0)

    def test_idle_runs_of_a_session_that_traded_are_stored_but_hidden_by_default(self) -> None:
        rig = make_rig()
        deps = {f"GraphStrategy-i{n}": label(f"idle{n}", f"Idle {n}", 1, ETH) for n in range(9)}
        labelled(rig, {A1: label("dep1"), **deps}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        rig.epoch(EPOCH2, NOW + 300)
        page = rig.journal.ledger.page(50, 0)
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["idle_hidden"], 9)
        self.assertEqual(rig.journal.ledger.page(50, 0, include_idle=True)["total"], 10)

    def test_the_runs_of_generated_sessions_add_up_to_the_session_table(self) -> None:
        """
        Stops, a replacement and a reused strategy id, then a restart: the runs of the session add up to
        the figures the finished session's table holds, per currency, and every trade is in one run.
        """
        rig = make_rig()
        labelled(
            rig,
            {
                A1: label("dep1"),
                A2: label("dep2", "ETH Mean", 3, ETH),
                B1: label("dep3", "BTC Trend", 2, INST),
            },
            NOW,
        )
        trade(rig, 1, RUN1 + 20, A1, "50")
        trade(rig, 2, RUN1 + 30, A2, "-12.5", ETH)
        trade(rig, 3, RUN1 + 40, B1, "7", INST)
        labelled(
            rig,
            {A2: label("dep2", "ETH Mean", 3, ETH), B1: label("dep3", "BTC Trend", 2, INST)},
            NOW + 100,
        )
        labelled(
            rig,
            {A2: label("dep2", "ETH Mean", 3, ETH), B1: label("dep3", "BTC Trend", 2, INST)},
            NOW + 130,
        )
        trade(rig, 4, RUN1 + 150, A2, "3", ETH)
        labelled(
            rig,
            {A1: label("dep4", "SOL Trend", 1), A2: label("dep2", "ETH Mean", 3, ETH)},
            NOW + 200,
        )
        labelled(
            rig,
            {A1: label("dep4", "SOL Trend", 1), A2: label("dep2", "ETH Mean", 3, ETH)},
            NOW + 230,
        )
        trade(rig, 5, RUN1 + 220, A1, "-1")
        rig.feed(
            fills(6, RUN1 + 230, A2, ETH),
            pos("PositionOpened", RUN1 + 231, A2, ETH),
            mark(ETH, "3200", RUN1 + 232),
        )
        rig.epoch(EPOCH2, NOW + 400)
        rig.flush()
        (summary,) = rig.sessions()
        combined = summary["strategy_pnl"]["combined"]
        mine = entries(rig)
        self.assertEqual(sum(e["trades"] for e in mine), combined["trades"])
        self.assertEqual(sum(e["fills"] for e in mine), combined["fills"])
        for ccy, figures in combined["currencies"].items():
            for field in ("realized", "unrealized", "total", "fees"):
                total = sum(D(e["currencies"][ccy][field]) for e in mine if ccy in e["currencies"])
                self.assertEqual(total, D(figures[field]), (ccy, field))
        self.assertEqual(len(mine), len(summary["strategy_pnl"]["strategies"]))
        self.assertEqual(
            sorted((e["deployment_id"], e["ended_by"]) for e in mine),
            [
                ("dep1", "removed"),
                ("dep2", "node_restart"),
                ("dep3", "removed"),
                ("dep4", "node_restart"),
            ],
        )

    def test_forty_generated_sessions_add_up_to_their_table(self) -> None:
        """
        Random sessions: deployments started, stopped, replaced under a reused strategy id, trades closed or
        left open, then a restart. In every one the runs add up to the stored table and no trade is lost.
        """
        sids = [A1, A2, B1]
        coins = {A1: SOL, A2: ETH, B1: INST}
        checked = stopped = replaced = 0
        for seed in range(40):
            rng = random.Random(seed)
            rig = make_rig()
            live: dict[str, dict[str, Any]] = {}
            deps = n = 0
            now = RUN1 + 30.0
            for _ in range(rng.randint(6, 16)):
                now += rng.choice([10.0, 25.0, 40.0])
                roll = rng.random()
                if roll < 0.3 or not live:
                    sid = rng.choice(sids)
                    deps += 1
                    live[sid] = label(f"dep{deps}", f"Strategy {deps}", deps, coins[sid])
                elif roll < 0.5:
                    live.pop(rng.choice(sorted(live)))
                labelled(rig, live, now)
                assert_whole(self, rig, (seed, now, "labels"))
                if live and rng.random() < 0.8:
                    sid = rng.choice(sorted(live))
                    n += 1
                    if rng.random() < 0.85:
                        trade(rig, n, now + 1, sid, str(rng.choice([-8, -1, 0, 3, 12])), coins[sid])
                    else:  # a position left open
                        rig.feed(
                            fills(n, now + 1, sid, coins[sid]),
                            pos("PositionOpened", now + 2, sid, coins[sid]),
                            mark(coins[sid], "100", now + 3),
                        )
                assert_whole(self, rig, (seed, now, "trade"))
                if rng.random() < 0.15:  # activity on a strategy id the status no longer lists
                    sid = rng.choice(sids)
                    if sid not in live:
                        n += 1
                        if rng.random() < 0.5:
                            trade(rig, n, now + 4, sid, str(rng.choice([-2, 5])), coins[sid])
                        else:
                            rig.feed(
                                fills(n, now + 4, sid, coins[sid]),
                                pos("PositionOpened", now + 5, sid, coins[sid]),
                                mark(coins[sid], "100", now + 6),
                            )
                        assert_whole(self, rig, (seed, now, "unlisted"))
                labelled(rig, live, now + rng.choice([0.0, 20.0]))
                assert_whole(self, rig, (seed, now, "later"))
            rig.epoch(EPOCH2, now + 500)
            rig.flush()
            mine = entries(rig)
            sessions = rig.sessions()
            if not sessions:  # nothing traded: the journal keeps nothing, and the ledger none
                self.assertEqual(mine, [], seed)
                continue
            checked += 1
            stopped += sum(e["ended_by"] == "removed" for e in mine)
            replaced += sum(e["ended_by"] == "replaced" for e in mine)
            combined = sessions[0]["strategy_pnl"]["combined"]
            self.assertEqual(sum(e["trades"] for e in mine), combined["trades"], seed)
            self.assertEqual(sum(e["fills"] for e in mine), combined["fills"], seed)
            self.assertEqual(
                sum(e["open_positions"] for e in mine), combined["open_positions"], seed
            )
            self.assertEqual(len({e["id"] for e in mine}), len(mine), seed)
            for ccy, figures in combined["currencies"].items():
                for field in ("realized", "unrealized", "total", "fees"):
                    total = sum(
                        D(e["currencies"][ccy][field]) for e in mine if ccy in e["currencies"]
                    )
                    self.assertEqual(total, D(figures[field]), (seed, ccy, field))
            # every segment of the table is in exactly one run
            self.assertEqual(
                sorted(k for e in mine for k in e["keys"]),
                sorted(r["key"] for r in sessions[0]["strategy_pnl"]["strategies"]),
                seed,
            )
        self.assertGreater(checked, 30)  # the sessions that traded were really compared
        self.assertGreater(stopped, 5)
        self.assertGreater(replaced, 5)

    def test_the_cap_of_runs_followed_at_once(self) -> None:
        rig = make_rig()
        many = {
            f"GraphStrategy-m{n}": label(f"dep{n}", f"S{n}", 1, ETH)
            for n in range(MAX_ACTIVE_RUNS + 5)
        }
        labelled(rig, many, NOW)
        self.assertEqual(len(rig.journal.current.meta["runs"]), MAX_ACTIVE_RUNS)  # type: ignore[union-attr]

    def test_real_modes_track_nothing(self) -> None:
        state = DashboardState(environment="testnet", journal=PaperJournal())
        state.set_node_info("testnet", False, "testnet", now=NOW)
        state.set_strategy_labels({A1: label("dep1")}, "testnet", now=NOW)
        state.set_strategy_labels({}, "testnet", now=NOW + 500)
        self.assertEqual(len(state.journal.ledger), 0)  # type: ignore[union-attr]
        self.assertIsNone(state.session_info())
        self.assertIsNone(state.snapshot(NOW)["paper_session"])


class TestStorage(unittest.TestCase):
    def test_an_ended_run_is_stored_at_once_beside_the_journal(self) -> None:
        redis = FakeRedis2()
        rig = make_rig(redis)
        run_a_stop(rig)
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 200)
        rig.flush()
        docs = stored_entries(redis)
        (entry,) = entries(rig)
        self.assertEqual(list(docs), [entry["id"]])
        self.assertEqual(clean_entry(docs[entry["id"]]), entry)
        self.assertEqual(redis.zsets[KEY + "ledger:index"], {entry["id"]: entry["ended_at"]})
        self.assertTrue(all(k.startswith(KEY) for k in redis.keys()))

    def test_runs_survive_a_dashboard_restart_and_do_not_come_back_as_running(self) -> None:
        redis = FakeRedis2()
        one = make_rig(redis)
        run_a_stop(one)
        labelled(one, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 200)
        one.flush()
        two = Rig(redis)
        two.epoch(EPOCH1, NOW + 300)
        self.assertEqual(entries(two), entries(one))
        labelled(two, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 310)
        table = two.state.pnl_table(NOW + 320)
        self.assertEqual([r["deployment_id"] for r in table["strategies"]], ["dep2"])
        self.assertEqual(table["ended_runs"], 1)
        self.assertEqual(len(entries(two)), 1)  # nothing doubled
        two.epoch(EPOCH2, NOW + 500)
        two.flush()
        self.assertEqual(len(stored_entries(redis)), 2)  # dep1 (stopped) and dep2 (the restart)

    def test_a_run_stays_in_the_ledger_when_its_session_is_pruned(self) -> None:
        redis = FakeRedis2()
        rig = Rig(redis, max_sessions=1)
        for n, epoch in enumerate((EPOCH1, EPOCH2, EPOCH3)):
            rig.epoch(epoch, NOW + 1000 * n)
            rig.feed(account(RUN1 + 5 + 1000 * n))
            labelled(rig, {A1: label(f"dep{n}")}, NOW + 1000 * n, epoch)
            base = RUN1 + 1000 * n
            rig.feed(
                fills(n + 1, base + 20, A1, SOL),
                pos("PositionOpened", base + 21, A1, SOL),
                closed(base + 22, "5", A1, SOL),
            )
            rig.flush()
        rig.epoch("testnet", NOW + 5000, paper=False)
        rig.flush()
        self.assertEqual(len(rig.sessions()), 1)  # only the newest session keeps its detail
        self.assertEqual(len(stored_entries(redis)), 3)
        self.assertEqual(len(entries(rig)), 3)
        self.assertEqual(
            len(redis.zsets[KEY + "ledger:sessions"]), 1
        )  # follows the stored sessions
        old = [e for e in entries(rig) if e["session"] != rig.sessions()[0]["sid"]]
        detail = rig.run(rig.store.get_run_detail(redis, old[0]))
        self.assertFalse(detail["available"])
        self.assertEqual(detail["reason"], "removed")
        self.assertEqual(detail["positions"], [])

    def test_the_stored_ledger_is_bounded_and_the_eviction_is_stored(self) -> None:
        redis = FakeRedis2()
        rig = make_rig(redis)
        rig.journal.ledger = Ledger(max_runs=3, max_idle=3)
        labelled(rig, {A1: label("depx")}, NOW)
        for n in range(6):
            labelled(
                rig, {A1: label(f"dep{n}")}, NOW + 10 * (n + 1)
            )  # each replaces the one before
            trade(rig, n + 1, RUN1 + 20 + 10 * n, A1, str(n + 1))
        rig.flush()
        self.assertEqual(len(stored_entries(redis)), len(entries(rig)))
        self.assertLessEqual(len(entries(rig)), 3)
        self.assertEqual(len(redis.zsets[KEY + "ledger:index"]), len(entries(rig)))

    def test_nothing_is_written_outside_the_journal_namespace(self) -> None:
        redis = FakeRedis2()
        rig = make_rig(redis)
        run_a_stop(rig)
        rig.epoch(EPOCH2, NOW + 400)
        rig.flush()
        self.assertTrue(redis.keys())
        self.assertTrue(all(k.startswith(KEY) for k in redis.keys()))


class TestExistingHistory(unittest.TestCase):
    def finished_without_a_ledger(self) -> tuple[FakeRedis, str]:
        """
        A finished session as the dashboard before this patch stored it: its summary, no ledger keys.
        """
        redis = FakeRedis2()
        rig = make_rig(redis)
        labelled(rig, {A1: label("dep1"), B1: label("dep3", "BTC Trend", 2, INST)}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        trade(rig, 3, RUN1 + 40, B1, "7", INST)
        rig.epoch(EPOCH2, NOW + 400)
        rig.flush()
        sid = rig.sessions()[0]["sid"]
        for key in [k for k in redis.keys() if "ledger" in k]:
            redis.kv.pop(key, None)
            redis.zsets.pop(key, None)
        return redis, sid

    def test_finished_sessions_get_entries_when_the_dashboard_starts(self) -> None:
        redis, sid = self.finished_without_a_ledger()
        rig = Rig(redis)
        mine = entries(rig)
        self.assertEqual(sorted(e["deployment_id"] for e in mine), ["dep1", "dep3"])
        for e in mine:
            self.assertEqual((e["session"], e["source"], e["approx"]), (sid, "backfill", True))
            self.assertEqual(e["ended_by"], "node_restart")
        rig.flush()
        self.assertEqual(len(stored_entries(redis)), 2)
        self.assertIn(sid, redis.zsets[KEY + "ledger:sessions"])

    def test_a_second_start_does_not_double_them(self) -> None:
        redis, _ = self.finished_without_a_ledger()
        rig = Rig(redis)
        rig.flush()
        again = Rig(redis)
        self.assertEqual(entries(again), entries(rig))
        self.assertEqual(len(stored_entries(redis)), 2)

    def test_a_session_an_older_dashboard_finished_later_is_found_too(self) -> None:
        redis, sid = self.finished_without_a_ledger()
        rig = Rig(redis)
        rig.flush()
        before = len(entries(rig))
        # the old image finished one more session (a summary without ledger keys), then the new one starts
        meta = json.loads(redis.kv[KEY + f"meta:{sid}"])
        meta["sid"] = f"{RUN1 + 99}-pe"
        meta["started_at"] = RUN1 + 99
        redis.kv[KEY + f"meta:{meta['sid']}"] = json.dumps(meta)
        redis.zsets[KEY + "index"][meta["sid"]] = RUN1 + 99
        again = Rig(redis)
        self.assertEqual(len(entries(again)), before * 2)

    def test_a_session_before_per_strategy_figures_gives_none_and_is_marked_done(self) -> None:
        redis, sid = self.finished_without_a_ledger()
        meta = json.loads(redis.kv[KEY + f"meta:{sid}"])
        meta["strategy_pnl"] = None
        redis.kv[KEY + f"meta:{sid}"] = json.dumps(meta)
        rig = Rig(redis)
        self.assertEqual(entries(rig), [])
        rig.flush()
        self.assertIn(sid, redis.zsets[KEY + "ledger:sessions"])

    def test_an_unknown_deployment_is_listed_under_its_strategy_id(self) -> None:
        meta = {
            "sid": f"{RUN1}-pe",
            "started_at": RUN1,
            "ended_at": RUN1 + 100,
            "end_reason": "paper_reset",
            "strategy_pnl": {
                "strategies": [
                    {
                        "key": A1,
                        "strategy_id": A1,
                        "deployment_id": None,
                        "name": None,
                        "version": None,
                        "instrument_id": None,
                        "open_positions": 0,
                        "unpriced_positions": 0,
                        "fills": 2,
                        "trades": 1,
                        "wins": 1,
                        "losses": 0,
                        "win_rate": 1.0,
                        "currencies": {
                            "USDT": {"realized": "5", "unrealized": "0", "total": "5", "fees": "1"}
                        },
                    },
                ]
            },
        }
        (entry,) = entries_from_meta(meta)
        self.assertEqual(
            (entry["strategy_id"], entry["deployment_id"], entry["ended_by"]),
            (A1, None, "paper_reset"),
        )

    def test_the_runs_of_the_current_session_that_already_ended_are_found_after_the_upgrade(
        self,
    ) -> None:
        redis = FakeRedis2()
        one = make_rig(redis)
        labelled(one, {A1: label("dep1"), B1: label("dep3", "BTC Trend", 2, INST)}, NOW)
        trade(one, 1, RUN1 + 20, A1, "50")
        trade(one, 3, RUN1 + 40, B1, "7", INST)
        one.flush()
        # the stored live session as the dashboard before this patch wrote it: no runs
        meta = json.loads(redis.kv[KEY + "current"])
        meta.pop("runs"), meta.pop("runs_done")
        redis.kv[KEY + "current"] = json.dumps(meta)
        two = Rig(redis)
        two.epoch(EPOCH1, NOW + 500)
        self.assertEqual(sorted(two.journal.current.meta["runs"]), [f"{A1}@dep1", f"{B1}@dep3"])  # type: ignore[union-attr]
        labelled(two, {B1: label("dep3", "BTC Trend", 2, INST)}, NOW + 510)
        labelled(two, {B1: label("dep3", "BTC Trend", 2, INST)}, NOW + 510 + RUN_STOP_GRACE_S)
        (entry,) = entries(two)
        self.assertEqual(
            (entry["deployment_id"], entry["ended_by"], entry["approx"]), ("dep1", "removed", True)
        )


class TestMalformedStorage(unittest.TestCase):
    def test_garbage_ledger_documents_never_break_the_start(self) -> None:
        redis = FakeRedis2()
        rig = make_rig(redis)
        run_a_stop(rig)
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 200)
        rig.flush()
        (good,) = entries(rig)
        index = redis.zsets[KEY + "ledger:index"]
        bad = {
            "1": "not json",
            "2": "[]",
            "3": '{"id": 5}',
            "4": '{"id": "x", "session": "s", "started_at": NaN}',
            "5": '"\\ud800"',
            "6": "[" * 100000,
            "7": json.dumps({**good, "currencies": {"USDT": 7}, "started_at": "now"}),
            "8": json.dumps({**good, "id": "8"}).replace('"SOL Momentum"', '"\\ud800"'),
        }
        for rid, text in bad.items():
            redis.kv[KEY + f"ledger:run:{rid}"] = text
            index[rid] = 5.0
        index["ghost"] = 6.0  # an index member without a document
        again = Rig(redis)
        self.assertEqual([e["id"] for e in entries(again)], [good["id"]])
        self.assertNotIn("ghost", redis.zsets[KEY + "ledger:index"])

    def test_malformed_runs_in_a_stored_session_are_dropped_not_trusted(self) -> None:
        redis = FakeRedis2()
        one = make_rig(redis)
        labelled(one, {A1: label("dep1")}, NOW)
        trade(one, 1, RUN1 + 20, A1, "50")
        one.flush()
        meta = json.loads(redis.kv[KEY + "current"])
        meta["runs"] = {
            f"{A1}@dep1": {"lsid": A1, "dep": "dep1", "started_at": "x"},
            "bad": 5,
            "other@x": {"lsid": "other", "dep": "y", "started_at": 1.0},
            f"{B1}@dep3": {"lsid": B1, "dep": "dep3", "started_at": float("inf"), "name": 5},
            "x@y": {
                "lsid": "x",
                "dep": "y",
                "started_at": 5.0,
                "version": True,
                "stopped_at": "no",
            },
        }
        meta["runs_done"] = {
            "r": {"keys": "no"},
            5: {},
            "ok": {"keys": ["k"], "sids": ["s"]},
            "bad": None,
        }
        redis.kv[KEY + "current"] = json.dumps(meta, allow_nan=True)
        two = Rig(redis)
        two.epoch(EPOCH1, NOW + 500)
        runs = two.journal.current.meta["runs"]  # type: ignore[union-attr]
        self.assertEqual(sorted(runs), ["x@y"])
        self.assertEqual(runs["x@y"]["version"], None)
        self.assertIsNone(runs["x@y"]["stopped_at"])
        self.assertEqual(list(two.journal.current.meta["runs_done"]), ["ok"])  # type: ignore[union-attr]
        two.state.pnl_table(NOW + 600)  # still serves

    def test_malformed_session_summaries_give_no_entries_and_no_error(self) -> None:
        for meta in (
            {},
            {"sid": 5},
            {"sid": f"{RUN1}-pe", "started_at": "x"},
            {"sid": f"{RUN1}-pe", "started_at": 1.0, "strategy_pnl": {"strategies": "x"}},
            {"sid": f"{RUN1}-pe", "started_at": 1.0, "strategy_pnl": {"strategies": [1, None, {}]}},
            {
                "sid": f"{RUN1}-pe",
                "started_at": 1.0,
                "ended_at": float("nan"),
                "strategy_pnl": {
                    "strategies": [
                        {
                            "key": "k",
                            "strategy_id": "s",
                            "fills": "x",
                            "currencies": {"USDT": {"realized": "nope"}},
                        }
                    ]
                },
            },
        ):
            self.assertIsInstance(entries_from_meta(meta), list)
        self.assertEqual(entries_from_meta({}), [])

    def test_a_malformed_summary_in_the_store_does_not_stop_the_backfill(self) -> None:
        redis = FakeRedis2()
        redis.zsets[KEY + "index"] = {"100000000-a": 1.0, "100000001-b": 2.0}
        redis.kv[KEY + "meta:100000000-a"] = "not json"
        redis.kv[KEY + "meta:100000001-b"] = "[1,2]"
        rig = Rig(redis)
        self.assertEqual(entries(rig), [])
        self.assertTrue(rig.journal.loaded)

    def test_selecting_records_from_malformed_ones_is_safe(self) -> None:
        entry = clean_entry(
            {
                "id": "a" * 16,
                "session": f"{RUN1}-pe",
                "strategy_id": A1,
                "started_at": 1.0,
                "ended_at": 2.0,
                "shared": True,
                "approx": False,
                "sids": [A1],
                "keys": [A1],
            }
        )
        assert entry is not None
        recs: list[Any] = [
            None,
            5,
            {},
            {"k": "fill"},
            {"k": "fill", "strategy_id": A1, "ts": "x"},
            {"k": "fill", "strategy_id": A1, "ts": 1.5},
        ]
        chosen, skipped = select_records(entry, recs)
        self.assertEqual((len(chosen), skipped), (1, 1))


class TestRecords(unittest.TestCase):
    def entry(self, **over: Any) -> dict[str, Any]:
        base = {
            "id": run_id("s", "k"),
            "session": f"{RUN1}-pe",
            "strategy_id": A1,
            "deployment_id": "dep1",
            "started_at": 100.0,
            "ended_at": 200.0,
            "ended_by": "stopped",
            "sids": [A1],
            "keys": [f"{A1}@dep1"],
            "shared": False,
            "approx": False,
        }
        base.update(over)
        entry = clean_entry(base)
        assert entry is not None
        return entry

    RECS = [
        {"k": "fill", "strategy_id": A1, "ts": 50.0},
        {"k": "fill", "strategy_id": A1, "ts": 150.0},
        {"k": "fill", "strategy_id": B1, "ts": 150.0},
        {"k": "balance", "ts": 150.0},
        {"k": "position", "event": "PositionClosed", "strategy_id": A1, "ts": 160.0, "dep": "dep1"},
        {"k": "position", "event": "PositionClosed", "strategy_id": A1, "ts": 170.0, "dep": "dep9"},
        {"k": "position", "event": "PositionClosed", "strategy_id": A1, "ts": 180.0},
    ]

    def test_a_strategy_id_nobody_else_used_gives_all_its_records(self) -> None:
        chosen, skipped = select_records(self.entry(), self.RECS)
        self.assertEqual(len(chosen), 5)
        self.assertEqual(skipped, 0)

    def test_a_shared_strategy_id_is_told_apart_by_deployment_and_by_time(self) -> None:
        chosen, skipped = select_records(self.entry(shared=True), self.RECS)
        got = sorted((r["k"], r["ts"]) for r in chosen)
        # the close of dep9 is not ours; the one without a deployment is ours by time; the fill at 50 is not
        self.assertEqual(got, [("fill", 150.0), ("position", 160.0), ("position", 180.0)][:3])
        self.assertEqual(skipped, 0)

    def test_a_shared_strategy_id_of_an_older_session_claims_nothing_it_cannot_tell(self) -> None:
        chosen, skipped = select_records(self.entry(shared=True, approx=True), self.RECS)
        self.assertEqual([(r["ts"], r["dep"]) for r in chosen], [(160.0, "dep1")])
        self.assertEqual(skipped, 3)


class TestDetailAndPositions(unittest.TestCase):
    def reused(self, redis: FakeRedis) -> Rig:
        """
        Deployment A trades twice, is replaced by B under the same strategy id, B trades once.
        """
        one = Rig(redis)
        one.epoch(EPOCH1)
        one.state.set_strategy_labels({PH_SID: ph_label("dep-A")}, EPOCH1, now=T0)
        ph_trade(one.state, 1, T0, "1", tag="a")
        ph_trade(one.state, 2, T0 + 100, "2", tag="b")
        one.state.set_strategy_labels({PH_SID: ph_label("dep-B")}, EPOCH1, now=T0 + 160)
        ph_trade(one.state, 3, T0 + 200, "3", tag="c")
        one.flush()
        return one

    @staticmethod
    def without_reason(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{k: v for k, v in r.items() if k != "exit_reason"} for r in rows]

    def test_the_closed_positions_of_a_run_are_the_position_history_rows_of_its_deployment(
        self,
    ) -> None:
        redis = FakeRedis2()
        one = self.reused(redis)
        (entry,) = entries(one)
        self.assertEqual((entry["deployment_id"], entry["ended_by"]), ("dep-A", "replaced"))
        live = [r for r in one.state.history.newest(50) if r["deployment_id"] == "dep-A"]
        self.assertEqual(len(live), 2)
        detail = one.run(
            one.store.get_run_detail(
                redis, entry, segments=one.journal.live_segments(entry["session"])
            )
        )
        self.assertTrue(detail["available"])
        self.assertIsNone(detail["reason"])
        self.assertEqual(self.without_reason(detail["positions"]), self.without_reason(live))
        self.assertEqual(detail["positions_total"], entry["trades"])
        self.assertEqual(detail["fills_total"], entry["fills"])
        self.assertTrue(all(f["strategy_id"] == PH_SID for f in detail["fills"]))
        self.assertGreater(detail["events_total"], 0)
        # the same after a restart of the dashboard, without the live segments
        two = Rig(redis)
        two.epoch(EPOCH1)
        again = two.run(two.store.get_run_detail(redis, entries(two)[0]))
        self.assertEqual(
            self.without_reason(again["positions"]), self.without_reason(detail["positions"])
        )

    def test_the_other_deployments_trades_are_not_in_the_run(self) -> None:
        redis = FakeRedis2()
        one = self.reused(redis)
        (entry,) = entries(one)
        detail = one.run(one.store.get_run_detail(redis, entry))
        self.assertEqual({r["realized_pnl"]["amount"] for r in detail["positions"]}, {"1", "2"})
        self.assertTrue(all(r["deployment_id"] == "dep-A" for r in detail["positions"]))

    def test_the_curve_comes_from_the_stored_session_curves(self) -> None:
        redis = FakeRedis2()
        rig = make_rig(redis)
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        for t in (0, 10, 70, 140):
            psample(rig.state, NOW + t)
        labelled(rig, {}, NOW + 200)
        labelled(rig, {}, NOW + 200 + RUN_STOP_GRACE_S)
        rig.epoch(EPOCH2, NOW + 500)
        rig.flush()
        (entry,) = entries(rig)
        detail = rig.run(rig.store.get_run_detail(redis, entry))
        assert detail["curve"] is not None
        self.assertEqual(detail["curve"]["key"], f"{A1}@dep1")
        self.assertGreaterEqual(len(detail["curve"]["points"]), 2)

    def test_an_idle_run_says_it_had_nothing_to_show(self) -> None:
        redis = FakeRedis2()
        rig = make_rig(redis)
        labelled(rig, {A1: label("dep1"), B1: label("dep3", "BTC Trend", 2, INST)}, NOW)
        trade(rig, 3, RUN1 + 40, B1, "7", INST)
        rig.epoch(EPOCH2, NOW + 400)
        rig.flush()
        (idle,) = [e for e in rig.journal.ledger.page(9, 0, include_idle=True)["runs"] if e["idle"]]
        detail = rig.run(rig.store.get_run_detail(redis, idle))
        self.assertEqual(
            (detail["available"], detail["reason"]), (True, None)
        )  # the session has records
        self.assertEqual(detail["positions"], [])

    def test_malformed_stored_records_are_skipped(self) -> None:
        redis = FakeRedis2()
        rig = make_rig(redis)
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        rig.epoch(EPOCH2, NOW + 400)
        rig.flush()
        (entry,) = entries(rig)
        key = KEY + f"rec:{entry['session']}"
        redis.lists[key] += [
            "not json",
            "[]",
            "5",
            json.dumps(
                {
                    "k": "position",
                    "event": "PositionClosed",
                    "strategy_id": A1,
                    "ts": "x",
                    "eid": "e1",
                }
            ),
            '{"k": "fill", "strategy_id": "' + A1 + '", "ts": NaN, "eid": "e2"}',
            '{"k": "fill", "strategy_id": "\\ud800", "ts": 1}',
        ]
        detail = rig.run(rig.store.get_run_detail(redis, entry))
        self.assertEqual(len(detail["positions"]), 1)
        json.dumps(detail, allow_nan=False)


class TestStateWire(unittest.TestCase):
    def test_the_snapshot_tells_the_paper_session_and_how_the_one_before_ended(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        before = rig.state.snapshot(NOW)["paper_session"]
        self.assertEqual(before["started_at"], RUN1)
        self.assertIsNone(before["previous"])
        rig.epoch(EPOCH2, RUN1 + 1010)
        info = rig.state.snapshot(NOW)["paper_session"]
        self.assertEqual(info["started_at"], RUN1 + 1000)
        assert info["previous"] is not None
        self.assertEqual(info["previous"]["reason"], "node_restart")
        self.assertTrue(info["has_earlier"])
        rig.epoch(EPOCH3, RUN1 + 2010)
        self.assertEqual(
            rig.state.snapshot(NOW)["paper_session"]["previous"]["reason"], "paper_reset"
        )  # type: ignore[index]

    def test_a_dashboard_restarted_inside_a_session_still_knows_how_the_one_before_ended(
        self,
    ) -> None:
        redis = FakeRedis2()
        one = make_rig(redis)
        labelled(one, {A1: label("dep1")}, NOW)
        trade(one, 1, RUN1 + 20, A1, "50")
        one.epoch(EPOCH2, RUN1 + 1010)
        one.flush()
        two = Rig(redis)
        two.epoch(EPOCH2, RUN1 + 1500)
        info = two.state.snapshot(NOW)["paper_session"]
        self.assertEqual(info["previous"]["reason"], "node_restart")

    def test_a_changed_session_asks_for_a_fresh_snapshot_once(self) -> None:
        rig = make_rig()
        rig.state.consume_reset()
        self.assertTrue(rig.state.restore_ledger())
        self.assertTrue(rig.state.consume_reset())
        self.assertFalse(rig.state.restore_ledger())
        self.assertFalse(rig.state.consume_reset())

    def test_the_table_has_the_new_keys_after_the_old_ones(self) -> None:
        rig = make_rig()
        table = rig.state.pnl_table(NOW)
        self.assertEqual(
            list(table),
            [
                "generation",
                "paper",
                "scope",
                "since",
                "currency",
                "strategies",
                "deployments",
                "combined",
                "series",
                "truncated",
                "server_time",
                "session",
                "ended_runs",
                "deployment_risk",  # Patch D75: the newest key, after the old ones
            ],
        )

    def test_a_table_without_ended_runs_equals_the_old_combined_row(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        table = rig.state.pnl_table(NOW + 30)
        self.assertEqual(table["session"], table["combined"])
        self.assertEqual(table["ended_runs"], 0)

    def test_a_failing_journal_never_breaks_the_table_or_the_snapshot(self) -> None:
        rig = make_rig()

        def boom(*_: Any) -> Any:
            raise RuntimeError("x")

        rig.journal.run_view = boom  # type: ignore[method-assign]
        rig.journal.session_info = boom  # type: ignore[method-assign]
        self.assertIsNone(rig.state.snapshot(NOW)["paper_session"])
        rig.state.pnl_table(NOW)


@unittest.skipUnless(HAVE_FASTAPI, "needs the dashboard's dependencies")
class TestEndpoints(unittest.TestCase):
    def app_with_runs(self) -> tuple[Any, Rig, FakeRedis]:
        from dashboard.app import create_app

        redis = FakeRedis2()
        rig = make_rig(redis)
        run_a_stop(rig)
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 200)
        rig.epoch(EPOCH2, NOW + 500)
        rig.flush()
        cfg = load_config({})
        app = create_app(cfg, start_consumer=False, journal_client=redis)
        app.state.dashboard.journal = rig.journal
        return app, rig, redis

    def get(self, app: Any, path: str) -> tuple[int, dict[str, Any]]:
        route, _, query = path.partition("?")
        return asyncio.run(asgi_get(app, route, query))

    def test_the_ledger_page(self) -> None:
        app, rig, _ = self.app_with_runs()
        status, body = self.get(app, "/api/paper-sessions?ledger=runs")
        self.assertEqual(status, 200)
        self.assertEqual(body["ledger"], "runs")
        self.assertTrue(body["ready"])
        self.assertEqual(body["total"], 2)
        self.assertEqual({r["deployment_id"] for r in body["runs"]}, {"dep1", "dep2"})
        self.assertEqual(body["totals"]["trades"], 2)
        self.assertEqual(body["capacity"], 2000)
        self.assertEqual(body["stored"], 2)
        self.assertEqual(tuple(body["runs"][0]), ENTRY_KEYS)
        status, body = self.get(
            app, f"/api/paper-sessions?ledger=runs&instrument_id={INST}&limit=1"
        )
        self.assertEqual([r["deployment_id"] for r in body["runs"]], ["dep2"])
        status, body = self.get(app, "/api/paper-sessions?ledger=runs&q=momentum")
        self.assertEqual(body["total"], 1)
        status, body = self.get(
            app, f"/api/paper-sessions?ledger=runs&session={rig.sessions()[0]['sid']}"
        )
        self.assertEqual(body["total"], 2)

    def test_the_old_list_is_unchanged(self) -> None:
        app, _, _ = self.app_with_runs()
        status, body = self.get(app, "/api/paper-sessions")
        self.assertEqual(status, 200)
        self.assertEqual(sorted(body), ["max_sessions", "server_time", "sessions"])

    def test_bad_queries_are_422(self) -> None:
        app, _, _ = self.app_with_runs()
        for query in (
            "ledger=nope",
            "ledger=runs&limit=0",
            "ledger=runs&limit=201",
            "ledger=runs&limit=x",
            "ledger=runs&offset=5001",
            "ledger=runs&offset=-1",
            "ledger=runs&instrument_id=BTC",
            "ledger=runs&q=" + "x" * 65,
            "ledger=runs&idle=2",
            "ledger=runs&session=nope",
        ):
            status, body = self.get(app, "/api/paper-sessions?" + query)
            self.assertEqual((status, body["error"]), (422, "bad_request"), query)

    def test_a_run_detail(self) -> None:
        app, rig, _ = self.app_with_runs()
        (one,) = [e for e in entries(rig) if e["deployment_id"] == "dep1"]
        status, body = self.get(app, f"/api/paper-sessions/{one['session']}?run={one['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(body["ledger"], "run")
        self.assertEqual(body["run"]["id"], one["id"])
        self.assertEqual(len(body["positions"]), 1)
        self.assertEqual(body["positions"][0]["deployment_id"], "dep1")
        for path in (
            f"/api/paper-sessions/{one['session']}?run=zz",
            f"/api/paper-sessions/{one['session']}?run={'0' * 16}",
            f"/api/paper-sessions/{RUN1 + 5}-pe?run={one['id']}",
        ):
            status, body = self.get(app, path)
            self.assertIn(status, (404, 422), path)

    def test_a_redis_failure_is_a_503_and_the_page_still_serves(self) -> None:
        app, rig, redis = self.app_with_runs()
        (one,) = [e for e in entries(rig) if e["deployment_id"] == "dep1"]
        redis.fail = True
        status, body = self.get(app, f"/api/paper-sessions/{one['session']}?run={one['id']}")
        self.assertEqual((status, body["error"]), (503, "unavailable"))
        status, body = self.get(app, "/api/paper-sessions?ledger=runs")
        self.assertEqual(status, 200)  # the page is memory only

    def test_the_state_endpoint_carries_the_session(self) -> None:
        app, _, _ = self.app_with_runs()
        status, body = self.get(app, "/api/state")
        self.assertEqual(status, 200)
        self.assertIn("paper_session", body)


def make_consumer() -> StreamConsumer:
    state = DashboardState(environment="demo", journal=PaperJournal())
    return StreamConsumer(load_config({"TRADER_ID": "TRADER-001"}), state)


class TestConsumerWiring(unittest.TestCase):
    def doc(self, deployments: Any) -> str:
        return json.dumps(
            {
                "environment": "demo",
                "paper": True,
                "trading_epoch": EPOCH1,
                "engine": "multi",
                "deployments": deployments,
            }
        )

    def running(self) -> list[dict[str, Any]]:
        return [
            {
                "state": "loaded",
                "nautilus_strategy_id": A1,
                "strategy_name": "SOL Momentum",
                "strategy_version": 7,
                "deployment_id": "dep1",
                "instrument_id": SOL,
            }
        ]

    def test_the_status_lists_start_a_run_and_only_a_known_shape_can_stop_it(self) -> None:
        consumer = make_consumer()
        journal = consumer.state.journal
        poll = lambda text: asyncio.run(consumer._poll_node_status(FakeRedisValue(text)))  # noqa: E731
        poll(self.doc(self.running()))
        asyncio.run(consumer._journal_tick(FakeRedis2()))
        poll(self.doc(self.running()))
        run = journal.current.meta["runs"][f"{A1}@dep1"]  # type: ignore[union-attr]
        self.assertIsNone(run["absent_since"])
        poll(self.doc("not a list"))  # an unknown shape: nobody is missing
        self.assertIsNone(run["absent_since"])
        poll(self.doc([]))  # a list without it: it is missing
        self.assertIsNotNone(run["absent_since"])

    def test_a_journal_tick_tells_the_clients_about_the_session_once(self) -> None:
        consumer = make_consumer()
        asyncio.run(consumer._poll_node_status(FakeRedisValue(self.doc(self.running()))))
        asyncio.run(consumer._journal_tick(FakeRedis2()))
        self.assertTrue(consumer.state.consume_reset())
        asyncio.run(consumer._journal_tick(FakeRedis2()))
        self.assertFalse(consumer.state.consume_reset())


class TestStoreSurface(unittest.TestCase):
    def test_journal_store_has_no_new_write_beyond_its_namespace(self) -> None:
        store = JournalStore(TRADER, PaperJournal())
        self.assertTrue(store.key("ledger", "run", "x").startswith(KEY))


class TestReviewRound1(unittest.TestCase):
    """
    Patch D53, review round 1: B1 to B3 and the notes that asked for a test.
    """

    # ---- B1
    def test_a_position_the_replacement_inherited_is_never_hidden(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        rig.feed(fills(1, RUN1 + 20, A1, SOL), pos("PositionOpened", RUN1 + 21, A1, SOL))
        labelled(rig, {}, NOW + 50)
        labelled(rig, {}, NOW + 50 + 16)
        (row,) = rig.state.pnl_table(NOW + 80)["strategies"]
        self.assertEqual((row["run_state"], row["open_positions"]), ("stopping", 1))
        labelled(
            rig, {A1: label("dep2", "SOL Trend", 1)}, NOW + 100
        )  # the slot is reused: dep1 is replaced
        assert_whole(self, rig, "replaced")
        labelled(rig, {}, NOW + 110)  # and dep2 is removed in its turn
        labelled(rig, {}, NOW + 130)
        table = rig.state.pnl_table(NOW + 140)
        self.assertEqual(table["session"]["open_positions"], 1)
        self.assertEqual(sum(r["open_positions"] for r in table["strategies"]), 1)  # still in sight
        self.assertEqual([r["run_state"] for r in table["strategies"]], ["stopping"])
        assert_whole(self, rig, "dep2 removed")
        rig.feed(closed(RUN1 + 150, "7", A1, SOL))
        assert_whole(self, rig, "closed")
        self.assertEqual(rig.state.pnl_table(NOW + 160)["strategies"], [])
        self.assertEqual(sorted(e["ended_by"] for e in entries(rig)), ["removed", "replaced"])

    def test_a_close_booked_to_an_ended_run_updates_its_entry(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        # a stray close on the ended segment (the status never named the deployment again)
        labelled(rig, {A2: label("dep2", "ETH", 1, ETH)}, NOW + 100)
        labelled(rig, {A2: label("dep2", "ETH", 1, ETH)}, NOW + 130)
        (entry,) = [e for e in entries(rig) if e["deployment_id"] == "dep1"]
        self.assertEqual(entry["currencies"]["USDT"]["realized"], "50.0000")
        rig.feed(
            fills(9, RUN1 + 300, A1, SOL),
            pos("PositionOpened", RUN1 + 301, A1, SOL),
            closed(RUN1 + 302, "5", A1, SOL),
        )
        (entry,) = [e for e in entries(rig) if e["deployment_id"] == "dep1"]
        self.assertEqual((entry["trades"], entry["currencies"]["USDT"]["realized"]), (2, "55.0000"))
        assert_whole(self, rig, "stray close")

    def test_an_ended_key_that_holds_a_position_is_kept_in_sight_by_the_table(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        labelled(rig, {A2: label("dep2", "ETH", 1, ETH)}, NOW + 100)
        labelled(rig, {A2: label("dep2", "ETH", 1, ETH)}, NOW + 130)
        self.assertEqual(entries(rig)[0]["deployment_id"], "dep1")
        rig.feed(fills(9, RUN1 + 300, A1, SOL), pos("PositionOpened", RUN1 + 301, A1, SOL))
        table = rig.state.pnl_table(NOW + 200)
        by_dep = {r["deployment_id"]: r for r in table["strategies"]}
        self.assertEqual(by_dep["dep1"]["open_positions"], 1)  # never hidden
        self.assertEqual(by_dep["dep1"]["run_state"], "stopping")
        self.assertEqual(table["ended_runs"], 0)

    # ---- B2
    def test_a_stored_figure_beyond_reason_never_breaks_the_page(self) -> None:
        for bad in ("1e22", "9" * 40, "-1e30", "1E+15"):
            doc = TestEntryValidation().good(
                currencies={"USDT": {"realized": bad, "unrealized": "0", "total": bad, "fees": "1"}}
            )
            entry = clean_entry(doc)
            assert entry is not None
            self.assertEqual(entry["currencies"], {}, bad)
        ok = clean_entry(TestEntryValidation().good())
        assert ok is not None
        big = dict(ok)
        big["currencies"] = {
            "USDT": {"realized": "999999999999999", "unrealized": "0", "total": "1", "fees": "0"}
        }
        self.assertEqual(
            totals_of([big, big, big])["realized"], {"USDT": "2999999999999997.000000"}
        )
        self.assertEqual(
            totals_of(
                [
                    {
                        **ok,
                        "currencies": {
                            "USDT": {
                                "realized": "1e30",
                                "unrealized": "0",
                                "total": "0",
                                "fees": "0",
                            }
                        },
                    }
                ]
            )["realized"],
            {},
        )

    def test_a_malformed_stored_figure_and_a_backfilled_one_give_a_page_200(self) -> None:
        if not HAVE_FASTAPI:
            self.skipTest("needs the dashboard's dependencies")
        from dashboard.app import create_app

        redis = FakeRedis2()
        rig = make_rig(redis)
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        rig.epoch(EPOCH2, NOW + 400)
        rig.flush()
        sid = rig.sessions()[0]["sid"]
        good = next(iter(stored_entries(redis).values()))
        for n, bad in enumerate(("1e22", "9" * 40)):
            doc = {
                **good,
                "id": f"{n:016x}",
                "currencies": {
                    "USDT": {"realized": bad, "unrealized": "0", "total": bad, "fees": "0"}
                },
            }
            redis.kv[KEY + f"ledger:run:{doc['id']}"] = json.dumps(doc)
            redis.zsets[KEY + "ledger:index"][doc["id"]] = 5.0 + n
        # a finished session stored (by an older image) with an absurd figure: the backfill must cope
        meta = json.loads(redis.kv[KEY + f"meta:{sid}"])
        meta["sid"] = f"{RUN1 + 77}-pe"
        meta["started_at"] = RUN1 + 77
        meta["strategy_pnl"]["strategies"][0]["currencies"]["USDT"]["realized"] = "1e22"
        redis.kv[KEY + f"meta:{meta['sid']}"] = json.dumps(meta)
        redis.zsets[KEY + "index"][meta["sid"]] = RUN1 + 77
        again = Rig(redis)
        app = create_app(load_config({}), start_consumer=False, journal_client=redis)
        app.state.dashboard.journal = again.journal
        status, body = asyncio.run(asgi_get(app, "/api/paper-sessions", "ledger=runs&idle=1"))
        self.assertEqual(status, 200)
        self.assertGreaterEqual(body["total"], 3)

    # ---- B3
    def test_after_forty_segments_the_running_strategies_are_still_named(self) -> None:
        rig = make_rig()
        sids = [f"GraphStrategy-w{n:02d}" for n in range(46)]
        live: dict[str, dict[str, Any]] = {}
        expected = D(0)
        now = NOW
        for n, sid in enumerate(sids[:45]):
            now += 40
            live = {sid: label(f"dep{n}", f"S{n}", 1, ETH)}
            labelled(rig, live, now)
            trade(rig, n + 1, RUN1 + 20 + n * 2, sid, "2", ETH)
            expected += 2
            labelled(rig, {}, now + 20)  # removed
            labelled(rig, {}, now + 40)
        live = {
            sids[45]: label("depA", "Running A", 1, SOL),
            "GraphStrategy-w99": label("depB", "Running B", 1, INST),
        }
        now += 100
        labelled(rig, live, now)
        trade(rig, 900, RUN1 + 400, sids[45], "3", SOL)
        expected += 3
        table = rig.state.pnl_table(now + 10)
        self.assertEqual(sorted(r["name"] for r in table["strategies"]), ["Running A", "Running B"])
        self.assertEqual(table["ended_runs"], 45)
        self.assertEqual(table["session"]["currencies"]["USDT"]["realized"], f"{expected}.0000")
        assert_whole(self, rig, "forty")

    # ---- E1
    def test_the_done_markers_of_idle_runs_go_first(self) -> None:
        from unittest import mock

        from dashboard import journal as journal_module

        with mock.patch.object(journal_module, "MAX_DONE_RUNS", 4):
            rig = make_rig()
            traded = [f"GraphStrategy-t{n}" for n in range(3)]
            idle = [f"GraphStrategy-i{n}" for n in range(6)]
            live: dict[str, dict[str, Any]] = {}
            now = NOW
            for n, sid in enumerate(traded):
                live[sid] = label(f"dt{n}", f"T{n}", 1, ETH)
                labelled(rig, live, now)
                trade(rig, n + 1, RUN1 + 20 + 10 * n, sid, "1", ETH)
            for n, sid in enumerate(idle):
                live[sid] = label(f"di{n}", f"I{n}", 1, SOL)
            labelled(rig, live, now + 1)
            labelled(rig, {}, now + 20)
            labelled(rig, {}, now + 40)  # everything is removed: nine ended runs, the bound is 4
            done = rig.journal.current.meta["runs_done"]  # type: ignore[union-attr]
            self.assertLessEqual(len(done), 4)
            self.assertEqual(
                sum(1 for i in done.values() if i["keys"]), 3
            )  # every run that traded kept its marker
            table = rig.state.pnl_table(now + 50)
            self.assertEqual(table["strategies"], [])  # none of them comes back as running
            self.assertEqual(table["ended_runs"], 3)

    # ---- E2
    def test_how_a_run_ended_follows_the_state_the_status_gives(self) -> None:
        cases = [
            ("error", "error"),
            ("killed", "killed"),
            ("kill_incomplete", "killed"),
            ("paused_restart", "paused"),
            ("stopped", "stopped"),
            ("stopping", "stopped"),
            ("weird", "removed"),
            (None, "removed"),
        ]
        for state, want in cases:
            rig = make_rig()
            labelled(rig, {A1: label("dep1")}, NOW)
            trade(rig, 1, RUN1 + 20, A1, "50")
            gone = {"dep1": state} if state else {}
            rig.state.set_strategy_labels({}, EPOCH1, now=NOW + 50, gone=gone)
            rig.state.set_strategy_labels({}, EPOCH1, now=NOW + 80, gone=gone)
            (entry,) = entries(rig)
            self.assertEqual(entry["ended_by"], want, state)
            self.assertEqual(entry["ended_at"], NOW + 50)

    def test_the_reason_is_the_last_state_seen_before_the_end(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        rig.state.set_strategy_labels(
            {}, EPOCH1, now=NOW + 50
        )  # first it is only gone from the list
        rig.state.set_strategy_labels({}, EPOCH1, now=NOW + 60, gone={"dep1": "error"})
        rig.state.set_strategy_labels({}, EPOCH1, now=NOW + 70, gone={"dep1": "error"})
        self.assertEqual(entries(rig)[0]["ended_by"], "error")

    def test_departed_states_reads_both_engines_and_odd_documents(self) -> None:
        from dashboard.labels import departed_states

        multi = {
            "engine": "multi",
            "deployments": [
                {"state": "loaded", "deployment_id": "a"},
                {"state": "error", "deployment_id": "b"},
                {"state": "kill_incomplete", "id": "c"},
                {"state": "paused_restart", "deployment_id": "d"},
                {"state": "error"},
                5,
            ],
        }
        self.assertEqual(
            departed_states(multi), {"b": "error", "c": "kill_incomplete", "d": "paused_restart"}
        )
        single = {"engine": "single", "deployment": {"state": "error", "id": "x"}}
        self.assertEqual(departed_states(single), {"x": "error"})
        self.assertEqual(
            departed_states(
                {"engine": "single", "deployment": {"state": "paused_restart", "id": "x"}}
            ),
            {},
        )
        self.assertEqual(departed_states({"engine": "single", "deployment": {"state": "none"}}), {})
        for odd in (None, [], {"engine": "multi", "deployments": "x"}, {"deployment": 5}):
            self.assertEqual(departed_states(odd), {})

    # ---- E4
    def test_an_index_member_whose_document_is_not_a_usable_entry_is_removed(self) -> None:
        redis = FakeRedis2()
        rig = make_rig(redis)
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        rig.epoch(EPOCH2, NOW + 400)
        rig.flush()
        for n, text in enumerate(
            (
                '{"id": 5}',
                '{"id": NaN}',
                "[]",
                '{"id": "x", "session": "s", "started_at": 1, "ended_at": 2}',
            )
        ):
            redis.kv[KEY + f"ledger:run:u{n}"] = text
            redis.zsets[KEY + "ledger:index"][f"u{n}"] = 9.0
        Rig(redis)
        self.assertEqual(len(redis.zsets[KEY + "ledger:index"]), 1)
        self.assertFalse([k for k in redis.kv if k.startswith(KEY + "ledger:run:u")])

    # ---- E7
    def test_a_stop_dated_by_the_dashboards_own_restart_is_approximate(self) -> None:
        redis = FakeRedis2()
        one = make_rig(redis)
        labelled(one, {A1: label("dep1"), B1: label("dep2", "BTC Trend", 2, INST)}, NOW)
        trade(one, 1, RUN1 + 20, A1, "50")
        trade(one, 2, RUN1 + 40, B1, "1", INST)
        one.flush()
        two = Rig(redis)
        two.epoch(EPOCH1, NOW + 500)
        # the status after the restart no longer lists dep1 (stopped while the dashboard was down); dep2 is listed
        labelled(two, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 510)
        labelled(two, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 540)
        (entry,) = entries(two)
        self.assertEqual((entry["deployment_id"], entry["approx"]), ("dep1", True))
        # dep2 is seen running by this process, then stopped while it watched: exact
        labelled(two, {}, NOW + 600)
        labelled(two, {}, NOW + 630)
        exact = [e for e in entries(two) if e["deployment_id"] == "dep2"][0]
        self.assertEqual((exact["approx"], exact["ended_at"]), (False, NOW + 600))

    # ---- E8
    def test_a_put_at_the_cap_never_sorts_the_whole_ledger(self) -> None:
        ledger = Ledger(max_runs=50, max_idle=10)
        base = TestLedgerIndex().entry
        for n in range(60):
            ledger.put(base(n))

        def boom() -> Any:
            raise AssertionError("sorted the whole ledger")

        ledger._newest_first = boom  # type: ignore[method-assign]
        for n in range(60, 400):
            dropped = ledger.put(base(n, idle=n % 7 == 0))
            self.assertTrue(dropped or len(ledger) <= 50)
        self.assertEqual(len(ledger), 50)
        self.assertLessEqual(ledger.idle_count(), 10)
        self.assertEqual(ledger.idle_count(), sum(e["idle"] for e in ledger.entries.values()))

    # ---- E9
    def test_the_curve_of_a_run_is_stored_when_it_ends(self) -> None:
        redis = FakeRedis2()
        rig = make_rig(redis)
        labelled(rig, {A1: label("dep1"), B1: label("dep2", "BTC Trend", 2, INST)}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        for t in (0, 10, 70, 140, 300):
            psample(rig.state, NOW + t)
        rig.flush()
        self.assertFalse([op for op in rig.journal._queue if op[0] == "spnl"])
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 400)
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 420)
        self.assertEqual(len(entries(rig)), 1)
        self.assertTrue([op for op in rig.journal._queue if op[0] == "spnl"])
        rig.flush()
        sid = rig.journal.current.meta["sid"]  # type: ignore[union-attr]
        doc = json.loads(redis.kv[KEY + f"spnl:{sid}"])
        self.assertIn(f"{A1}@dep1", doc["series"])

    def test_segments_no_run_covers_are_in_the_sum_rule(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        trade(
            rig, 2, RUN1 + 40, "GraphStrategy-nolabel", "-4", ETH
        )  # a strategy the status never listed
        rig.feed(
            fills(3, RUN1 + 60, None, ETH),
            pos("PositionOpened", RUN1 + 61, None, ETH),
            closed(RUN1 + 62, "9", None, ETH),
        )  # no strategy id at all
        rig.epoch(EPOCH2, NOW + 400)
        rig.flush()
        mine = entries(rig)
        combined = rig.sessions()[0]["strategy_pnl"]["combined"]
        self.assertEqual(sum(e["trades"] for e in mine), combined["trades"])
        self.assertEqual(
            sum(D(e["currencies"]["USDT"]["realized"]) for e in mine),
            D(combined["currencies"]["USDT"]["realized"]),
        )
        loose = [e for e in mine if e["deployment_id"] is None]
        self.assertEqual(
            sorted(e["strategy_id"] for e in loose), ["GraphStrategy-nolabel", "unattributed"]
        )
        self.assertTrue(all(e["approx"] for e in loose))

    def test_live_shared_detection_keeps_the_other_deployments_closes_out_of_a_stopped_run(
        self,
    ) -> None:
        redis = FakeRedis2()
        rig = make_rig(redis)
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        labelled(rig, {}, NOW + 50)
        labelled(
            rig, {}, NOW + 80
        )  # dep1 is removed: its entry says not shared (nobody else used the id yet)
        (entry,) = entries(rig)
        self.assertFalse(entry["shared"])
        labelled(rig, {A1: label("dep2", "SOL Trend", 1)}, NOW + 200)
        trade(rig, 2, RUN1 + 220, A1, "9")
        rig.flush()
        detail = rig.run(
            rig.store.get_run_detail(
                redis, entry, segments=rig.journal.live_segments(entry["session"])
            )
        )
        self.assertEqual(detail["positions_total"], 1)
        self.assertEqual([r["deployment_id"] for r in detail["positions"]], ["dep1"])

    def test_the_finished_meta_holds_no_run_bookkeeping(self) -> None:
        redis = FakeRedis2()
        rig = make_rig(redis)
        labelled(rig, {A1: label("dep1"), B1: label("dep2", "BTC Trend", 2, INST)}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 100)
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 130)
        rig.epoch(EPOCH2, NOW + 400)
        rig.flush()
        sid = rig.sessions()[0]["sid"]
        stored = json.loads(redis.kv[KEY + f"meta:{sid}"])
        self.assertNotIn("runs", stored)
        self.assertNotIn("runs_done", stored)

    def test_a_run_with_a_position_open_at_the_end_is_not_idle(self) -> None:
        doc = TestEntryValidation().good(fills=0, trades=0, wins=0, losses=0, currencies={})
        self.assertTrue(clean_entry(doc)["idle"])  # type: ignore[index]
        open_end = [
            {
                "position_id": "P",
                "instrument_id": SOL,
                "side": "LONG",
                "quantity": "1",
                "avg_px_open": "1",
                "close_px": "2",
                "pnl": {"amount": "1", "currency": "USDT"},
                "source": "estimate",
            }
        ]
        self.assertFalse(clean_entry({**doc, "open_at_end": open_end})["idle"])  # type: ignore[index]

    def test_an_older_session_with_a_shared_strategy_id_never_shows_another_deployments_records(
        self,
    ) -> None:
        redis = FakeRedis2()
        sid = f"{RUN1}-pe"
        meta = {
            "v": 1,
            "sid": sid,
            "epoch": EPOCH1,
            "started_at": RUN1,
            "ended_at": RUN1 + 900,
            "end_reason": "node_restart",
            "strategies": [A1],
            "records": 6,
            "truncated": False,
            "strategy_pnl": {
                "strategies": [
                    {
                        "key": f"{A1}@dep1",
                        "strategy_id": A1,
                        "deployment_id": "dep1",
                        "name": "One",
                        "version": 1,
                        "instrument_id": SOL,
                        "open_positions": 0,
                        "unpriced_positions": 0,
                        "fills": 2,
                        "trades": 1,
                        "wins": 1,
                        "losses": 0,
                        "win_rate": 1.0,
                        "currencies": {
                            "USDT": {"realized": "5", "unrealized": "0", "total": "5", "fees": "1"}
                        },
                    },
                    {
                        "key": f"{A1}@dep2",
                        "strategy_id": A1,
                        "deployment_id": "dep2",
                        "name": "Two",
                        "version": 1,
                        "instrument_id": SOL,
                        "open_positions": 0,
                        "unpriced_positions": 0,
                        "fills": 2,
                        "trades": 1,
                        "wins": 0,
                        "losses": 1,
                        "win_rate": 0.0,
                        "currencies": {
                            "USDT": {
                                "realized": "-3",
                                "unrealized": "0",
                                "total": "-3",
                                "fees": "1",
                            }
                        },
                    },
                ]
            },
        }
        redis.kv[KEY + f"meta:{sid}"] = json.dumps(meta)
        redis.zsets[KEY + "index"] = {sid: float(RUN1)}
        records = [
            {
                "k": "fill",
                "eid": "f1",
                "ts": RUN1 + 10,
                "strategy_id": A1,
                "instrument_id": SOL,
                "side": "BUY",
                "qty": "1",
                "px": "1",
                "position_id": "P1",
            },
            {
                "k": "position",
                "eid": "PositionClosed:P1:1",
                "event": "PositionClosed",
                "ts": RUN1 + 20,
                "strategy_id": A1,
                "instrument_id": SOL,
                "position_id": "P1",
                "realized_pnl": {"amount": "5", "currency": "USDT"},
            },
            {
                "k": "fill",
                "eid": "f2",
                "ts": RUN1 + 500,
                "strategy_id": A1,
                "instrument_id": SOL,
                "side": "BUY",
                "qty": "1",
                "px": "1",
                "position_id": "P2",
            },
            {
                "k": "position",
                "eid": "PositionClosed:P2:1",
                "event": "PositionClosed",
                "ts": RUN1 + 520,
                "strategy_id": A1,
                "instrument_id": SOL,
                "position_id": "P2",
                "realized_pnl": {"amount": "-3", "currency": "USDT"},
            },
        ]
        redis.lists[KEY + f"rec:{sid}"] = [json.dumps(r) for r in records]
        rig = Rig(redis)
        mine = entries(rig)
        self.assertEqual(len(mine), 2)
        self.assertTrue(all(e["shared"] and e["approx"] for e in mine))
        for e in mine:
            detail = rig.run(rig.store.get_run_detail(redis, e))
            self.assertEqual((detail["positions"], detail["fills"]), ([], []), e["deployment_id"])
            self.assertEqual(detail["reason"], "unattributed")


class TestReviewRound2(unittest.TestCase):
    """
    Patch D53, review round 2: R2-B1 and the notes that asked for a test.
    """

    def test_a_position_that_opens_on_an_ended_run_reopens_it_and_it_is_counted_once(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1"), B1: label("dep2", "BTC Trend", 2, INST)}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        gone = {"dep1": "error"}
        rig.state.set_strategy_labels(
            {B1: label("dep2", "BTC Trend", 2, INST)}, EPOCH1, now=NOW + 50, gone=gone
        )
        rig.state.set_strategy_labels(
            {B1: label("dep2", "BTC Trend", 2, INST)}, EPOCH1, now=NOW + 80, gone=gone
        )
        (first,) = entries(rig)
        self.assertEqual(first["ended_by"], "error")
        assert_whole(self, rig, "ended")
        # a new position opens on the strategy id nobody is listed for
        rig.feed(fills(5, RUN1 + 300, A1, SOL), pos("PositionOpened", RUN1 + 301, A1, SOL))
        assert_whole(self, rig, "opened")
        table = rig.state.pnl_table(NOW + 200)
        row = next(r for r in table["strategies"] if r["deployment_id"] == "dep1")
        self.assertEqual((row["run_state"], row["open_positions"]), ("stopping", 1))
        self.assertEqual(
            [e for e in entries(rig) if e["deployment_id"] == "dep1"], []
        )  # never both
        rig.state.set_strategy_labels(
            {B1: label("dep2", "BTC Trend", 2, INST)}, EPOCH1, now=NOW + 150, gone={}
        )
        assert_whole(self, rig, "still open")
        rig.feed(closed(RUN1 + 400, "4", A1, SOL))
        assert_whole(self, rig, "closed")
        (again,) = [e for e in entries(rig) if e["deployment_id"] == "dep1"]
        self.assertEqual((again["id"], again["ended_by"]), (first["id"], "error"))
        self.assertEqual(again["trades"], 2)
        self.assertEqual(again["started_at"], first["started_at"])
        self.assertGreaterEqual(again["ended_at"], first["ended_at"])

    def test_a_fill_alone_on_an_ended_run_updates_its_entry(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        labelled(rig, {}, NOW + 50)
        labelled(rig, {}, NOW + 80)
        (entry,) = entries(rig)
        self.assertEqual(entry["fills"], 2)
        rig.feed(fills(9, RUN1 + 300, A1, SOL))  # only a fill, no position, no close
        (entry,) = entries(rig)
        self.assertEqual(entry["fills"], 3)
        assert_whole(self, rig, "fill")

    def test_a_key_the_table_keeps_in_sight_is_sampled(self) -> None:
        rig = make_rig()
        rig.journal._reopen_done = lambda *a, **k: None  # type: ignore[method-assign]  # leave the guard alone
        labelled(rig, {A1: label("dep1"), B1: label("dep2", "BTC Trend", 2, INST)}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        for t in (0, 10, 70):
            psample(rig.state, NOW + t)
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 100)
        labelled(rig, {B1: label("dep2", "BTC Trend", 2, INST)}, NOW + 130)
        key = f"{A1}@dep1"
        before = len(rig.state.pnl.curves[key].points)
        rig.feed(fills(5, RUN1 + 300, A1, SOL), pos("PositionOpened", RUN1 + 301, A1, SOL))
        self.assertIn(key, [r["key"] for r in rig.state.pnl_table(NOW + 140)["strategies"]])
        for t in (200, 300, 400):
            psample(rig.state, NOW + t)
        self.assertGreater(len(rig.state.pnl.curves[key].points), before)

    def test_two_instances_of_one_deployment_in_different_states_end_each_its_own_way(self) -> None:
        from dashboard.labels import departed_states

        status = {
            "engine": "multi",
            "deployments": [
                {"state": "error", "deployment_id": "dep1", "nautilus_strategy_id": A1},
                {"state": "paused_restart", "deployment_id": "dep1", "nautilus_strategy_id": A2},
            ],
        }
        gone = departed_states(status)
        self.assertEqual(gone[f"{A1}@dep1"], "error")
        self.assertEqual(gone[f"{A2}@dep1"], "paused_restart")
        rig = make_rig()
        both = {A1: label("dep1", "Two coins", 1, SOL), A2: label("dep1", "Two coins", 1, ETH)}
        labelled(rig, both, NOW)
        trade(rig, 1, RUN1 + 20, A1, "5")
        trade(rig, 2, RUN1 + 40, A2, "6", ETH)
        rig.state.set_strategy_labels({}, EPOCH1, now=NOW + 50, gone=gone)
        rig.state.set_strategy_labels({}, EPOCH1, now=NOW + 80, gone=gone)
        by_sid = {e["strategy_id"]: e["ended_by"] for e in entries(rig)}
        self.assertEqual(by_sid, {A1: "error", A2: "paused"})


class TestReviewRound3(unittest.TestCase):
    """
    Patch D53, review round 3.
    """

    def test_a_reopened_run_that_is_listed_again_gets_a_new_reason(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        rig.state.set_strategy_labels({}, EPOCH1, now=NOW + 50, gone={"dep1": "paused_restart"})
        rig.state.set_strategy_labels({}, EPOCH1, now=NOW + 80, gone={"dep1": "paused_restart"})
        (first,) = entries(rig)
        self.assertEqual(first["ended_by"], "paused")
        rig.feed(fills(5, RUN1 + 300, A1, SOL), pos("PositionOpened", RUN1 + 301, A1, SOL))
        run = rig.journal.current.meta["runs"][f"{A1}@dep1"]  # type: ignore[union-attr]
        self.assertTrue(run["reopened"])
        labelled(rig, {A1: label("dep1")}, NOW + 150)  # the node lists it again
        rig.state.set_strategy_labels({}, EPOCH1, now=NOW + 200, gone={"dep1": "error"})
        rig.state.set_strategy_labels({}, EPOCH1, now=NOW + 230, gone={"dep1": "error"})
        rig.feed(closed(RUN1 + 400, "4", A1, SOL))
        (last,) = [e for e in entries(rig) if e["deployment_id"] == "dep1"]
        self.assertEqual((last["id"], last["ended_by"]), (first["id"], "error"))
        assert_whole(self, rig, "relisted")

    def test_a_reopen_at_the_cap_gives_up_an_idle_followed_run_never_doubles(self) -> None:
        rig = make_rig()
        labelled(rig, {A1: label("dep1")}, NOW)
        trade(rig, 1, RUN1 + 20, A1, "50")
        idle = {
            f"GraphStrategy-q{n:03d}": label(f"dq{n}", f"Q{n}", 1, ETH)
            for n in range(MAX_ACTIVE_RUNS + 1)
        }
        labelled(rig, idle, NOW + 50)  # dep1 is gone: with the idle ones the cap is reached
        labelled(rig, idle, NOW + 80)
        labelled(rig, idle, NOW + 90)  # room for the hundredth
        self.assertEqual(len(entries(rig)), 1)
        self.assertEqual(len(rig.journal.current.meta["runs"]), MAX_ACTIVE_RUNS)  # type: ignore[union-attr]
        rig.feed(fills(5, RUN1 + 300, A1, SOL), pos("PositionOpened", RUN1 + 301, A1, SOL))
        assert_whole(self, rig, "cap")
        self.assertEqual([e for e in entries(rig) if e["deployment_id"] == "dep1"], [])
        self.assertLessEqual(len(rig.journal.current.meta["runs"]), MAX_ACTIVE_RUNS)  # type: ignore[union-attr]

    def test_the_marker_key_and_the_reopened_flag_survive_a_dashboard_restart(self) -> None:
        redis = FakeRedis2()
        one = make_rig(redis)
        labelled(one, {A1: label("dep1")}, NOW)
        trade(one, 1, RUN1 + 20, A1, "50")
        labelled(one, {}, NOW + 50)
        labelled(one, {}, NOW + 80)
        (entry,) = entries(one)
        one.flush()
        two = Rig(redis)
        two.epoch(EPOCH1, NOW + 500)
        done = two.journal.current.meta["runs_done"]  # type: ignore[union-attr]
        self.assertEqual(done[entry["id"]]["rkey"], f"{A1}@dep1")
        two.feed(fills(5, RUN1 + 300, A1, SOL), pos("PositionOpened", RUN1 + 301, A1, SOL))
        self.assertTrue(two.journal.current.meta["runs"][f"{A1}@dep1"]["reopened"])  # type: ignore[union-attr]
        two.flush()
        three = Rig(redis)
        three.epoch(EPOCH1, NOW + 600)
        self.assertTrue(three.journal.current.meta["runs"][f"{A1}@dep1"]["reopened"])  # type: ignore[union-attr]
        self.assertEqual(three.journal.current.meta["runs"][f"{A1}@dep1"]["left"], "removed")  # type: ignore[union-attr]


if __name__ == "__main__":
    unittest.main()
