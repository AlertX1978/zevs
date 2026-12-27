"""
Host-side tests for Patch D75: the figures behind the Monitor's KPI cards and strategy tabs.

* the equity summary carries the STARTING equity (the first sample of the series) and the deepest fall below the
  peak as an amount; both survive a dashboard restart inside a paper session (`EquityTracker.restore`, the journal);
* every strategy row keeps its best P&L (the peak of `total`), the fall from it now and the deepest fall, per
  currency (`StrategyRisk`): updated at every sampling tick (fills, closes AND mark-price changes), stored with the
  curves in the paper journal, never lowered by a restore, forgotten with the book;
* malformed stored or live input never raises (see `test_malformed_input.py` for the rest of the Monitor).

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`.
"""

from __future__ import annotations

import json
import unittest
from decimal import Decimal
from typing import Any

from dashboard.equity import EquityTracker
from dashboard.journal import _clean_risk
from dashboard.state import DashboardState
from dashboard.strategy_pnl import StrategyPnlBook, StrategyRisk
from dashboard.test_journal import EPOCH1, EPOCH2, INST, NOW, RUN1, FakeRedis, Rig, account
from dashboard.test_strategy_pnl import MULTI, SID, closed, fills, mark, pos, psample, row

D = Decimal
KEY = f"{SID}"


def esample(state: DashboardState, now: float) -> bool:
    state._last_trade_event_at = float("-inf")
    return state.sample_equity(now)


class TestEquityStart(unittest.TestCase):
    def test_the_first_sample_is_the_starting_equity_and_stays(self) -> None:
        t = EquityTracker()
        self.assertIsNone(t.summary()["start_equity"])
        self.assertEqual(t.summary()["max_drawdown_amount"], 0.0)
        t.add(100, D("10000"), "USDT")
        t.add(110, D("10500"), "USDT")
        t.add(120, D("9800"), "USDT")
        s = t.summary()
        self.assertEqual(s["start_equity"], 10000.0)
        self.assertEqual(s["peak"], 10500.0)
        self.assertEqual(s["max_drawdown_amount"], 700.0)  # 10500 - 9800
        self.assertAlmostEqual(s["max_drawdown_pct"], -6.666667, places=4)

    def test_the_deepest_fall_is_the_deepest_not_the_latest(self) -> None:
        t = EquityTracker()
        for i, v in enumerate(["100", "120", "90", "119"]):
            t.add(10 + i, D(v), "USDT")
        self.assertEqual(t.summary()["max_drawdown_amount"], 30.0)
        self.assertEqual(t.summary()["equity"], 119.0)

    def test_a_reset_forgets_the_start_and_the_fall(self) -> None:
        t = EquityTracker()
        t.add(1, D("100"), "USDT")
        t.add(2, D("80"), "USDT")
        t.reset("restart")
        s = t.summary()
        self.assertIsNone(s["start_equity"])
        self.assertEqual(s["max_drawdown_amount"], 0.0)

    def test_a_new_currency_starts_a_new_series_with_its_own_start(self) -> None:
        t = EquityTracker()
        t.add(1, D("100"), "USDT")
        t.add(2, D("5"), "BTC")
        self.assertEqual(t.summary()["start_equity"], 5.0)
        self.assertEqual(t.summary()["max_drawdown_amount"], 0.0)

    def test_a_sample_that_is_refused_does_not_set_the_start(self) -> None:
        t = EquityTracker()
        self.assertIsNone(t.add(1, D("1e400"), "USDT"))
        self.assertIsNone(t.summary()["start_equity"])

    def test_restore_keeps_the_stored_start_and_the_deepest_fall(self) -> None:
        t = EquityTracker()
        stored = [[100.0, 10000.0, 0.0], [110.0, 10500.0, 0.0], [120.0, 10290.0, -2.0]]
        t.restore(stored, "USDT", 10500.0, -2.0, 10000.0, 400.0)
        s = t.summary()
        self.assertEqual((s["start_equity"], s["peak"]), (10000.0, 10500.0))
        self.assertEqual(
            s["max_drawdown_amount"], 400.0
        )  # the stored figure is larger than the points show (210)
        # a restore without stored figures reads them from the points
        u = EquityTracker()
        u.restore(stored, "USDT", 10500.0, -2.0)
        self.assertEqual(u.summary()["start_equity"], 10000.0)
        self.assertEqual(u.summary()["max_drawdown_amount"], 210.0)

    def test_a_restore_after_new_samples_never_lowers_what_is_known(self) -> None:
        late = EquityTracker()
        late.add(500, D("9000"), "USDT")
        late.add(510, D("8000"), "USDT")  # this process saw a fall of 1000
        stored = [[100.0, 10000.0, 0.0], [110.0, 10500.0, 0.0], [120.0, 10290.0, -2.0]]
        late.restore(stored, "USDT", 10500.0, -2.0, 10000.0, 300.0)
        s = late.summary()
        self.assertEqual(s["start_equity"], 10000.0)  # the series began before this process
        self.assertEqual(s["started_at"], 100.0)
        self.assertEqual(s["peak"], 10500.0)
        self.assertEqual(s["max_drawdown_amount"], 1000.0)  # the larger of the two
        # newer stored points do not move the start
        again = EquityTracker()
        again.add(50, D("7"), "USDT")
        again.restore([[100.0, 1.0, 0.0]], "USDT", 1, 0)
        self.assertEqual(again.summary()["start_equity"], 7.0)

    def test_garbage_in_a_stored_start_does_not_crash(self) -> None:
        for bad in ("abc", "NaN", "Infinity", True, [], {}, "1e999999"):
            t = EquityTracker()
            t.restore([[1.0, 5.0, 0.0], [2.0, 4.0, -20.0]], "USDT", 5, -20.0, bad, bad)  # type: ignore[arg-type]
            s = t.summary()
            self.assertEqual(s["start_equity"], 5.0, bad)  # falls back to the first stored point
            self.assertEqual(s["max_drawdown_amount"], 1.0, bad)
            json.dumps(s, allow_nan=False)

    def test_the_summary_travels_in_the_snapshot_and_in_updates(self) -> None:
        state = DashboardState(environment="demo")
        state.set_node_info("demo", True, EPOCH1, now=NOW)
        state.apply(account(RUN1 + 5), now=NOW)
        self.assertTrue(esample(state, NOW))
        self.assertEqual(state.snapshot(NOW)["equity"]["start_equity"], 10000.0)
        update = state.flush(NOW, force=True)
        assert update is not None
        self.assertEqual(update["equity"]["start_equity"], 10000.0)
        self.assertIn("max_drawdown_amount", update["equity"])


class TestJournalEquityStart(unittest.TestCase):
    def test_a_dashboard_restart_inside_the_session_keeps_the_start_and_the_fall(self) -> None:
        redis = FakeRedis()
        rig = Rig(redis)
        rig.epoch(EPOCH1, RUN1 + 10)
        rig.feed(account(RUN1 + 5), now=NOW)
        esample(rig.state, NOW)
        rig.feed(account(RUN1 + 6, "10500"), now=NOW + 30)
        esample(rig.state, NOW + 30)
        rig.feed(account(RUN1 + 7, "9900"), now=NOW + 60)
        esample(rig.state, NOW + 60)
        rig.feed(account(RUN1 + 8, "9950"), now=NOW + 90)
        esample(rig.state, NOW + 90)
        rig.flush()
        stored = rig.journal.current.meta["equity_summary"]  # type: ignore[union-attr]
        self.assertEqual(stored["max_drawdown_amount"], 600.0)
        again = Rig(redis)
        again.epoch(EPOCH1, NOW + 100)
        self.assertTrue(again.state.restore_equity())
        s = again.state.equity.summary()
        self.assertEqual(s["start_equity"], 10000.0)
        self.assertEqual(s["peak"], 10500.0)
        self.assertEqual(s["max_drawdown_amount"], 600.0)

    def test_an_old_stored_session_without_the_amount_still_restores(self) -> None:
        redis = FakeRedis()
        rig = Rig(redis)
        rig.epoch(EPOCH1, RUN1 + 10)
        rig.feed(account(RUN1 + 5), now=NOW)
        esample(rig.state, NOW)
        for i, total in enumerate(["9000", "9500", "9400"]):
            rig.feed(account(RUN1 + 6 + i, total), now=NOW + 30 * (i + 1))
            esample(rig.state, NOW + 30 * (i + 1))
        cur = rig.journal.current
        assert cur is not None
        cur.meta["equity_summary"].pop(
            "max_drawdown_amount", None
        )  # as an older dashboard stored it
        cur.meta["equity_summary"].pop("start", None)
        rig.journal._queue_equity(cur)
        rig.flush()
        again = Rig(redis)
        again.epoch(EPOCH1, NOW + 100)
        self.assertTrue(again.state.restore_equity())
        s = again.state.equity.summary()
        self.assertEqual(s["start_equity"], 10000.0)
        self.assertEqual(s["max_drawdown_amount"], 1000.0)


class TestStrategyRiskUnit(unittest.TestCase):
    def test_peak_fall_and_deepest_fall_per_currency(self) -> None:
        r = StrategyRisk()
        self.assertTrue(r.observe("k", "USDT", D("0")))
        self.assertTrue(r.observe("k", "USDT", D("10")))
        self.assertTrue(r.observe("k", "USDT", D("4")))
        self.assertFalse(r.observe("k", "USDT", D("4")))  # nothing new
        self.assertTrue(r.observe("k", "USDT", D("-3")))
        self.assertTrue(r.observe("k", "BTC", D("0.5")))
        v = r.view("k", {"USDT": D("-3"), "BTC": D("0.5")}, D("1000"), "USDT")
        self.assertEqual(v["USDT"]["peak"], "10.0000")
        self.assertEqual(v["USDT"]["drawdown"], "13.0000")
        self.assertEqual(v["USDT"]["max_drawdown"], "13.0000")
        self.assertEqual(v["USDT"]["drawdown_pct"], 1.3)  # of the account's starting equity
        self.assertEqual(v["BTC"]["peak"], "0.5000")
        self.assertIsNone(v["BTC"]["drawdown_pct"])  # not the account currency: no percent
        r.observe("k", "USDT", D("9"))
        v = r.view("k", {"USDT": D("9")}, D("1000"), "USDT")
        self.assertEqual(v["USDT"]["drawdown"], "1.0000")
        self.assertEqual(v["USDT"]["max_drawdown"], "13.0000")  # the deepest stays

    def test_a_row_that_only_loses_has_a_peak_of_zero(self) -> None:
        r = StrategyRisk()
        r.observe("k", "USDT", D("-5"))
        v = r.view("k", {"USDT": D("-5")}, None, "USDT")
        self.assertEqual((v["USDT"]["peak"], v["USDT"]["drawdown"]), ("0.0000", "5.0000"))
        self.assertIsNone(v["USDT"]["drawdown_pct"])  # no starting equity yet

    def test_restore_never_lowers_a_peak_or_shallows_a_fall(self) -> None:
        r = StrategyRisk()
        r.observe("k", "USDT", D("20"))
        r.observe("k", "USDT", D("5"))  # peak 20, deepest 15
        r.restore({"k": {"USDT": ["12", "3"]}})
        self.assertEqual(r.rows["k"]["USDT"], [D("20"), D("15")])
        r.restore({"k": {"USDT": ["30", "40"]}, "other": {"USDT": ["1", "0"]}})
        self.assertEqual(r.rows["k"]["USDT"], [D("30"), D("40")])
        self.assertEqual(r.rows["other"]["USDT"], [D("1"), D("0")])

    def test_restore_from_a_curve_reads_its_peak_and_fall(self) -> None:
        r = StrategyRisk()
        r.restore_curve("k", "USDT", [[1, 0.0], [2, 8.0], [3, 2.0], [4, 5.0]])
        self.assertEqual(r.rows["k"]["USDT"], [D("8"), D("6")])
        r.restore_curve("k", None, [[1, 100.0]])  # no currency: nothing
        self.assertEqual(list(r.rows["k"]), ["USDT"])

    def test_malformed_input_is_skipped_and_never_raises(self) -> None:
        r = StrategyRisk()
        for bad in (
            None,
            5,
            "x",
            [],
            [1],
            {"k": 5},
            {"k": {"USDT": 5}},
            {"k": {"USDT": ["a", "b"]}},
            {"k": {"": ["1", "2"]}},
            {5: {"USDT": ["1", "1"]}},
            {"k": {"USDT": ["NaN", "1"]}},
            {"k": {"USDT": [True, "1"]}},
            {"k": {"USDT": ["1"]}},
        ):
            r.restore(bad)
        self.assertEqual(r.rows, {})
        r.restore_curve("k", "USDT", [None, [1], ["a", "b"], [1, "NaN"], [1, float("inf")], 5])  # type: ignore[list-item]
        self.assertFalse(r.observe("k", "USDT", D("NaN")))
        self.assertFalse(r.observe("k", "USDT", D("Infinity")))
        json.dumps(r.view("k", {"USDT": D("0")}, D("0"), "USDT"), allow_nan=False)
        self.assertEqual(
            _clean_risk({"a": {"USDT": ["1", "-2"]}, "b": 3, 4: {}, "c": {"X": ["NaN", "1"]}}), {}
        )

    def test_the_number_of_currencies_per_row_is_capped(self) -> None:
        r = StrategyRisk()
        for i in range(20):
            r.observe("k", f"C{i}", D(i))
        self.assertLessEqual(len(r.rows["k"]), 8)

    def test_a_segment_that_adopts_a_deployment_id_keeps_its_figures(self) -> None:
        r = StrategyRisk()
        r.observe("sid", "USDT", D("7"))
        r.move("sid", "sid@dep")
        self.assertNotIn("sid", r.rows)
        self.assertEqual(r.rows["sid@dep"]["USDT"], [D("7"), D("0")])

    def test_dump_is_text_that_round_trips(self) -> None:
        r = StrategyRisk()
        r.observe("k", "USDT", D("0.12345678"))
        r.observe("k", "USDT", D("-0.5"))
        again = StrategyRisk()
        again.restore(json.loads(json.dumps(r.dump())))
        self.assertEqual(again.rows, r.rows)


class TestStrategyRiskInTheState(unittest.TestCase):
    def state(self) -> DashboardState:
        state = DashboardState(environment="demo")
        state.set_node_info("demo", True, EPOCH1, now=NOW)
        state.apply(account(RUN1 + 5), now=NOW)
        return state

    def open_long(self, state: DashboardState) -> None:
        state.apply(fills(1, RUN1 + 10), now=NOW)
        state.apply(pos("PositionOpened", RUN1 + 10), now=NOW)

    def risk(self, state: DashboardState, now: float) -> dict[str, Any]:
        return row(state.pnl_table(now), SID)["risk"]["USDT"]

    def test_a_mark_price_change_moves_the_peak_without_a_fill(self) -> None:
        state = self.state()
        self.open_long(state)
        state.apply(mark(INST, "71110", RUN1 + 20), now=NOW)  # +55.5
        psample(state, NOW + 10)
        self.assertEqual(self.risk(state, NOW + 10)["peak"], "55.5000")
        state.apply(mark(INST, "71500", RUN1 + 21), now=NOW)
        # a second sample one second later: the curve is not due, the figures still follow
        psample(state, NOW + 11)
        self.assertGreater(D(self.risk(state, NOW + 11)["peak"]), D("55.5"))
        peak = self.risk(state, NOW + 11)["peak"]
        state.apply(mark(INST, "69000", RUN1 + 22), now=NOW)  # -50
        psample(state, NOW + 12)
        r = self.risk(state, NOW + 12)
        self.assertEqual(r["peak"], peak)
        self.assertEqual(D(r["drawdown"]), D(peak) + 50)
        self.assertEqual(r["max_drawdown"], r["drawdown"])
        state.apply(mark(INST, "70500", RUN1 + 23), now=NOW)  # recovers part of it
        psample(state, NOW + 13)
        r2 = self.risk(state, NOW + 13)
        self.assertLess(D(r2["drawdown"]), D(r["drawdown"]))
        self.assertEqual(r2["max_drawdown"], r["max_drawdown"])  # the deepest stays

    def test_a_close_realizes_and_the_drawdown_is_measured_from_the_peak(self) -> None:
        state = self.state()
        self.open_long(state)
        state.apply(mark(INST, "71110", RUN1 + 20), now=NOW)
        psample(state, NOW + 10)
        state.apply(closed(RUN1 + 30, "20"), now=NOW + 20)
        psample(state, NOW + 30)
        r = self.risk(state, NOW + 30)
        self.assertEqual(r["peak"], "55.5000")
        self.assertEqual(r["drawdown"], "35.5000")  # 55.5 - 20

    def test_the_percent_is_of_the_accounts_starting_equity(self) -> None:
        state = self.state()
        self.open_long(state)
        esample(state, NOW)  # starting equity 10000
        state.apply(mark(INST, "69000", RUN1 + 20), now=NOW)  # -50
        psample(state, NOW + 10)
        r = self.risk(state, NOW + 10)
        self.assertEqual(r["peak"], "0.0000")
        self.assertEqual(r["drawdown"], "50.0000")
        self.assertEqual(r["drawdown_pct"], 0.5)
        self.assertEqual(r["max_drawdown_pct"], 0.5)

    def test_a_row_without_activity_has_no_figures(self) -> None:
        state = self.state()
        state.set_strategy_labels({SID: {"name": "Idle", "version": 1}}, EPOCH1)
        psample(state, NOW + 10)
        self.assertEqual(row(state.pnl_table(NOW + 10), SID)["risk"], {})

    def test_a_deployment_has_the_peak_of_its_instances_added_up(self) -> None:
        state = self.state()
        state.set_strategy_labels(MULTI, EPOCH1)
        a1, a2 = "GraphStrategy-a1", "GraphStrategy-a2"
        sol, eth = "SOLUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"
        state.apply(closed(RUN1 + 10, "10", a1, sol, pid="p1"), now=NOW)  # the sum is 10
        psample(state, NOW + 10)
        state.apply(
            closed(RUN1 + 11, "-10", a1, sol, pid="p2"), now=NOW + 10
        )  # a1 back at 0: the sum is 0
        psample(state, NOW + 20)
        state.apply(
            closed(RUN1 + 12, "10", a2, eth, pid="p3"), now=NOW + 20
        )  # a2 at 10: the sum is 10 again
        psample(state, NOW + 30)
        table = state.pnl_table(NOW + 30)
        r1, r2 = row(table, a1)["risk"]["USDT"], row(table, a2)["risk"]["USDT"]
        self.assertEqual(
            (r1["peak"], r2["peak"]), ("10.0000", "10.0000")
        )  # each row peaked at 10 ...
        dep = table["deployment_risk"]["dep1"]["USDT"]
        self.assertEqual(dep["peak"], "10.0000")  # ... but the deployment never had more than 10
        self.assertEqual(dep["max_drawdown"], "10.0000")  # the sum fell from 10 to 0 once
        self.assertEqual(dep["drawdown"], "0.0000")
        self.assertNotIn("dep:dep1", {r["key"] for r in table["strategies"]})

    def test_the_book_reset_forgets_the_figures(self) -> None:
        state = self.state()
        self.open_long(state)
        state.apply(mark(INST, "71110", RUN1 + 20), now=NOW)
        psample(state, NOW + 10)
        self.assertTrue(state.pnl.risk.rows)
        state.set_node_info("demo", True, EPOCH2, now=NOW + 20)  # a node restart resets the book
        self.assertEqual(state.pnl.risk.rows, {})
        book = StrategyPnlBook()
        book.risk.observe("k", "USDT", D("3"))
        book.reset("restart")
        self.assertEqual(book.risk.rows, {})

    def test_two_currencies_are_tracked_apart(self) -> None:
        state = self.state()
        self.open_long(state)
        state.apply(mark(INST, "71110", RUN1 + 20), now=NOW)
        # a realized close in another currency on the same strategy
        state.apply(
            pos(
                "PositionClosed",
                RUN1 + 25,
                side="FLAT",
                pid="x",
                realized_pnl={"amount": "0.002", "currency": "BTC"},
            ),
            now=NOW,
        )
        psample(state, NOW + 10)
        risk = row(state.pnl_table(NOW + 10), SID)["risk"]
        self.assertIn("USDT", risk)
        self.assertIn("BTC", risk)
        self.assertEqual(risk["BTC"]["peak"], "0.0020")
        self.assertIsNone(risk["BTC"]["drawdown_pct"])


class TestStrategyRiskJournal(unittest.TestCase):
    def day(self, rig: Rig) -> None:
        rig.feed(account(RUN1 + 5), fills(1, RUN1 + 12), pos("PositionOpened", RUN1 + 12))
        for i, px in enumerate(["71110", "72000", "69000", "70000"]):
            rig.feed(mark(INST, px, RUN1 + 20 + i))
            psample(rig.state, NOW + 30 * (i + 1))

    def test_a_dashboard_restart_inside_the_session_keeps_the_peaks(self) -> None:
        redis = FakeRedis()
        rig = Rig(redis)
        rig.epoch(EPOCH1, RUN1 + 10)
        self.day(rig)
        before = rig.state.pnl.risk.rows[next(iter(rig.state.pnl.risk.rows))]["USDT"]
        rig.flush()
        stored = json.loads(redis.kv[next(k for k in redis.kv if ":spnl:" in k)])
        self.assertIn("risk", stored)
        again = Rig(redis)
        again.epoch(EPOCH1, NOW + 200)
        self.assertTrue(again.state.restore_strategy_pnl())
        (key,) = again.state.pnl.risk.rows
        after = again.state.pnl.risk.rows[key]["USDT"]
        self.assertGreaterEqual(
            after[0], before[0] - D("0.01")
        )  # the stored peak (curve points can lag the last sample)
        self.assertGreater(after[0], 0)
        # a restore never lowers what this process already knows
        again.state.pnl.risk.rows[key]["USDT"] = [D("999"), D("500")]
        again.state.pnl.risk.restore({key: {"USDT": ["1", "1"]}})
        self.assertEqual(again.state.pnl.risk.rows[key]["USDT"], [D("999"), D("500")])

    def test_real_modes_store_no_figures(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch("testnet", NOW, paper=False)
        rig.state.set_node_info("testnet", False, "testnet", now=NOW)
        rig.feed(account(RUN1 + 5), fills(1, RUN1 + 12), pos("PositionOpened", RUN1 + 12))
        rig.feed(mark(INST, "71110", RUN1 + 20))
        psample(rig.state, NOW)
        self.assertTrue(rig.state.pnl.risk.rows)  # shown live
        rig.flush()
        self.assertEqual(rig.redis.keys(), [])  # never stored

    def test_malformed_stored_figures_do_not_stop_the_restore(self) -> None:
        redis = FakeRedis()
        rig = Rig(redis)
        rig.epoch(EPOCH1, RUN1 + 10)
        self.day(rig)
        rig.flush()
        name = next(k for k in redis.kv if ":spnl:" in k)
        doc = json.loads(redis.kv[name])
        doc["risk"] = {"a": 5, "b": {"USDT": "x"}, "c": {"USDT": ["NaN", "-1"]}, "d": [1, 2]}
        redis.kv[name] = json.dumps(doc)
        again = Rig(redis)
        again.epoch(EPOCH1, NOW + 200)
        self.assertTrue(again.state.restore_strategy_pnl())
        for bad in (None, 5, "x", [1], {"k": 1}, {1: {"USDT": ["1", "1"]}}):
            again.journal.record_strategy_risk(bad)  # type: ignore[arg-type]
        doc["risk"] = "text"
        redis.kv[name] = json.dumps(doc)
        third = Rig(redis)
        third.epoch(EPOCH1, NOW + 300)
        self.assertTrue(third.state.restore_strategy_pnl())


if __name__ == "__main__":
    unittest.main()


A1, A2, B1 = "GraphStrategy-a1", "GraphStrategy-a2", "GraphStrategy-b1"
SOL, ETH = "SOLUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"


def _close(state: DashboardState, n: int, amount: str, sid: str, inst: str, at: float) -> None:
    state.apply(closed(RUN1 + 20 + n, amount, sid, inst, pid=f"pid-{n}"), now=at)


class TestDeploymentFigures(unittest.TestCase):
    def state(self) -> DashboardState:
        state = DashboardState(environment="demo")
        state.set_node_info("demo", True, EPOCH1, now=NOW)
        state.set_strategy_labels(MULTI, EPOCH1)
        state.apply(account(RUN1 + 5), now=NOW)
        return state

    def test_two_instances_that_are_non_zero_together_add_up(self) -> None:
        state = self.state()
        _close(state, 1, "10", A1, SOL, NOW)
        _close(state, 2, "5", A2, ETH, NOW)
        psample(state, NOW + 10)  # the deployment is at 15 now: a1 10 + a2 5
        table = state.pnl_table(NOW + 10)
        dep = table["deployment_risk"]["dep1"]["USDT"]
        self.assertEqual(
            (dep["peak"], dep["drawdown"], dep["max_drawdown"]), ("15.0000", "0.0000", "0.0000")
        )
        _close(state, 3, "-10", A1, SOL, NOW + 10)  # a1 falls back to 0
        psample(state, NOW + 20)
        table = state.pnl_table(NOW + 20)
        dep = table["deployment_risk"]["dep1"]["USDT"]
        self.assertEqual(
            (dep["peak"], dep["drawdown"], dep["max_drawdown"]), ("15.0000", "10.0000", "10.0000")
        )
        r1, r2 = row(table, A1)["risk"]["USDT"], row(table, A2)["risk"]["USDT"]
        self.assertEqual(
            (r1["peak"], r2["peak"]), ("10.0000", "5.0000")
        )  # each row keeps its own peak
        now_total = sum(D(row(table, s)["currencies"]["USDT"]["total"]) for s in (A1, A2))
        self.assertEqual(
            D("15.0000") - D(dep["drawdown"]), now_total
        )  # peak minus fall is the sum of the rows now


class TestOlderJournal(unittest.TestCase):
    """
    A paper journal written before D75 has no `risk` key. This is what runs on the first start of the new dashboard against
    the journal of the paper session that is already running: every row and every deployment must be rebuilt from the curves.
    """

    def stored_session(self, redis: FakeRedis, strip: bool = True) -> None:
        rig = Rig(redis)
        rig.epoch(EPOCH1, RUN1 + 10)
        rig.state.set_strategy_labels(MULTI, EPOCH1)
        rig.feed(account(RUN1 + 5))
        steps = [
            (A1, SOL, "10"),  # dep1 at 10
            (A1, SOL, "-10"),  # dep1 back at 0
            (A2, ETH, "5"),  # dep1 at 5
            (B1, INST, "7"),  # dep2 at 7
            (B1, INST, "-9"),  # dep2 at -2
            (A2, ETH, "1"),  # dep1 at 6
        ]
        for n, (sid, inst, amount) in enumerate(steps, 1):
            _close(rig.state, n, amount, sid, inst, NOW + 30 * n)
            psample(rig.state, NOW + 30 * n)
        _close(rig.state, 20, "0.5", B1, INST, NOW + 600)
        psample(rig.state, NOW + 600)  # later samples commit the earlier ones
        _close(rig.state, 21, "0.5", A2, ETH, NOW + 700)
        psample(rig.state, NOW + 700)
        rig.flush()
        name = next(k for k in redis.kv if ":spnl:" in k)
        doc = json.loads(redis.kv[name])
        self.assertIn("risk", doc)
        if strip:
            doc.pop("risk")  # as the dashboard before D75 stored it
        redis.kv[name] = json.dumps(doc)

    def restored(self) -> DashboardState:
        redis = FakeRedis()
        self.stored_session(redis)
        again = Rig(redis)
        again.epoch(EPOCH1, NOW + 800)
        again.state.set_strategy_labels(MULTI, EPOCH1)
        again.feed(account(RUN1 + 5), now=NOW + 800)
        self.assertTrue(again.state.restore_strategy_pnl())
        for sid, inst, n in ((A1, SOL, 1), (A2, ETH, 3), (B1, INST, 4)):
            _close(
                again.state, 100 + n, "0", sid, inst, NOW + 800
            )  # the strategies show activity again
        psample(again.state, NOW + 830)
        return again.state

    def test_the_rows_are_rebuilt_from_their_stored_curves(self) -> None:
        table = self.restored().pnl_table(NOW + 830)
        a1 = row(table, A1)["risk"]["USDT"]
        self.assertEqual((a1["peak"], a1["max_drawdown"]), ("10.0000", "10.0000"))
        b1 = row(table, B1)["risk"]["USDT"]
        self.assertEqual(b1["peak"], "7.0000")
        self.assertGreaterEqual(D(b1["max_drawdown"]), D("9"))

    def test_a_single_coin_deployment_is_rebuilt(self) -> None:
        dep = self.restored().pnl_table(NOW + 830)["deployment_risk"]["dep2"]["USDT"]
        self.assertEqual(dep["peak"], "7.0000")
        self.assertGreaterEqual(D(dep["max_drawdown"]), D("9"))  # 7 down to -2

    def test_a_two_coin_deployment_is_rebuilt_from_the_sum_of_its_curves(self) -> None:
        dep = self.restored().pnl_table(NOW + 830)["deployment_risk"]["dep1"]["USDT"]
        # the sum was 10, 0, 5, 6 (and 6.5 later): its best value is 10, not 10 + 5 + ..., and it fell from 10 to 0
        self.assertEqual(dep["peak"], "10.0000")
        self.assertEqual(dep["max_drawdown"], "10.0000")

    def test_rebuilding_never_lowers_what_the_new_process_already_saw(self) -> None:
        redis = FakeRedis()
        self.stored_session(redis)
        again = Rig(redis)
        again.epoch(EPOCH1, NOW + 800)
        again.state.set_strategy_labels(MULTI, EPOCH1)
        again.state.pnl.risk.rows["dep:dep1"] = {"USDT": [D("99"), D("98")]}
        self.assertTrue(again.state.restore_strategy_pnl())
        self.assertEqual(again.state.pnl.risk.rows["dep:dep1"]["USDT"], [D("99"), D("98")])


class TestRestoreSum(unittest.TestCase):
    def test_step_function_sum_over_the_union_of_the_times(self) -> None:
        r = StrategyRisk()
        # a: 0 at t1, 10 at t2, 0 at t4 ; b: 0 at t3, 5 at t5. The sum is only known where every started row has a
        # point at that time: t1 (b has not started: 0) and t2 (b has not started: 10); not at t3, t4 or t5.
        r.restore_sum("dep:x", "USDT", [[[1, 0], [2, 10], [4, 0]], [[3, 0], [5, 5]]])
        self.assertEqual(r.rows["dep:x"]["USDT"], [D("10"), D("0")])
        r2 = StrategyRisk()
        r2.restore_sum("dep:y", "USDT", [[[1, 4], [2, 6]], [[1, -3], [2, 1]]])  # 1 at t1, 7 at t2
        self.assertEqual(r2.rows["dep:y"]["USDT"], [D("7"), D("0")])

    def test_junk_is_skipped(self) -> None:
        r = StrategyRisk()
        r.restore_sum("dep:x", None, [[[1, 1]]])
        r.restore_sum("dep:x", "USDT", [[None, [1], ["a", "b"], [1, "NaN"], [float("inf"), 1]], 5])  # type: ignore[list-item]
        self.assertEqual(r.rows, {})


class TestJournalKeepsTheLarger(unittest.TestCase):
    def test_a_lower_figure_recorded_before_the_restore_never_lowers_the_stored_one(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1, RUN1 + 10)
        cur = rig.journal.current
        assert cur is not None
        rig.journal.record_strategy_risk({"k": {"USDT": ["20", "15"]}})
        rig.journal.record_strategy_risk({"k": {"USDT": ["5", "2"]}})  # a new process that saw less
        self.assertEqual(cur.pnl_risk["k"]["USDT"], ["20", "15"])
        rig.journal.record_strategy_risk({"k": {"USDT": ["30", "1"]}})
        self.assertEqual(cur.pnl_risk["k"]["USDT"], ["30", "15"])


class TestRebuildNeverOverstates(unittest.TestCase):
    """
    Round 3: rows are sampled and thinned one by one, so a row's value between two of its stored points is not known.
    A rebuilt deployment figure is only taken where every started row has a point at that time, and never when the
    journal has the deployment's own figures.
    """

    def staggered(self, strip: bool, mutate: Any = None) -> tuple[DashboardState, FakeRedis]:
        redis = FakeRedis()
        rig = Rig(redis)
        rig.epoch(EPOCH1, RUN1 + 10)
        rig.state.set_strategy_labels(MULTI, EPOCH1)
        rig.feed(account(RUN1 + 5), now=NOW)
        # both rows are long 0.05 at 70,000: a mark of 70,200 is +10
        rig.feed(fills(1, RUN1 + 21, A1, SOL), pos("PositionOpened", RUN1 + 21, A1, SOL), now=NOW)
        psample(rig.state, NOW)
        rig.feed(
            fills(2, RUN1 + 22, A2, ETH), pos("PositionOpened", RUN1 + 22, A2, ETH), now=NOW + 2
        )
        psample(rig.state, NOW + 2)
        rig.feed(mark(SOL, "70200", RUN1 + 28), now=NOW + 8)
        psample(rig.state, NOW + 8)  # a1 +10 (a1 gets a point, a2 does not)
        rig.feed(mark(SOL, "70000", RUN1 + 30), mark(ETH, "70200", RUN1 + 30), now=NOW + 10)
        psample(rig.state, NOW + 10)  # a1 0, a2 +10 (only a2 is due)
        psample(rig.state, NOW + 16)  # a1's 0 point
        for later in (120, 200, 280):
            psample(rig.state, NOW + later)  # heartbeats commit the earlier points
        live = rig.state.pnl_table(NOW + 280)["deployment_risk"]["dep1"]["USDT"]
        self.assertEqual(
            (live["peak"], live["max_drawdown"]), ("10.0000", "0.0000")
        )  # never above 10, never fell
        rig.flush()
        name = next(k for k in redis.kv if ":spnl:" in k)
        doc = json.loads(redis.kv[name])
        self.assertIn("risk", doc)
        if strip:
            doc.pop("risk")
        if mutate:
            mutate(doc)
        redis.kv[name] = json.dumps(doc)
        again = Rig(redis)
        again.epoch(EPOCH1, NOW + 300)
        again.state.set_strategy_labels(MULTI, EPOCH1)
        again.feed(account(RUN1 + 5), now=NOW + 300)
        self.assertTrue(again.state.restore_strategy_pnl())
        # the node's stream is replayed: the positions are open again, at the marks they ended on
        again.feed(
            fills(1, RUN1 + 21, A1, SOL),
            pos("PositionOpened", RUN1 + 21, A1, SOL),
            fills(2, RUN1 + 22, A2, ETH),
            pos("PositionOpened", RUN1 + 22, A2, ETH),
            mark(SOL, "70000", RUN1 + 31),
            mark(ETH, "70200", RUN1 + 31),
            now=NOW + 300,
        )
        psample(again.state, NOW + 310)
        return again.state, redis

    def test_a_restart_keeps_the_live_figures_of_a_journal_with_its_own_figures(self) -> None:
        state, _ = self.staggered(strip=False)
        dep = state.pnl_table(NOW + 310)["deployment_risk"]["dep1"]["USDT"]
        self.assertEqual((dep["peak"], dep["max_drawdown"]), ("10.0000", "0.0000"))  # not 20 and 10

    def test_an_older_journal_never_gives_more_than_the_truth(self) -> None:
        state, _ = self.staggered(strip=True)
        dep = state.pnl_table(NOW + 310)["deployment_risk"]["dep1"]["USDT"]
        self.assertLessEqual(D(dep["peak"]), D("10"))
        self.assertEqual(dep["max_drawdown"], "0.0000")

    def test_only_the_deployments_the_journal_has_no_figures_for_are_rebuilt(self) -> None:
        redis = FakeRedis()
        TestOlderJournal().stored_session(redis, strip=False)
        name = next(k for k in redis.kv if ":spnl:" in k)
        doc = json.loads(redis.kv[name])
        self.assertIn("dep:dep1", doc["risk"])
        doc["risk"]["dep:dep1"] = {
            "USDT": ["3", "1"]
        }  # the journal's own figures, deliberately unlike its curves
        doc["risk"].pop("dep:dep2", None)  # this deployment has none
        redis.kv[name] = json.dumps(doc)
        again = Rig(redis)
        again.epoch(EPOCH1, NOW + 400)
        again.state.set_strategy_labels(MULTI, EPOCH1)
        self.assertTrue(again.state.restore_strategy_pnl())
        rows = again.state.pnl.risk.rows
        self.assertEqual(
            rows["dep:dep1"]["USDT"], [D("3"), D("1")]
        )  # taken as stored, never rebuilt (its curves give 10)
        self.assertEqual(
            rows["dep:dep2"]["USDT"][0], D("7")
        )  # the one without stored figures is rebuilt from its curve


class TestRebuildBound(unittest.TestCase):
    def test_staggered_and_thinned_curves_never_give_a_higher_peak_or_a_deeper_fall(self) -> None:
        import random

        rng = random.Random(75)
        for _ in range(200):
            rows = rng.randint(1, 3)
            grid = list(range(0, 60, 5))
            full = [[rng.choice([-5, -3, 0, 4, 10]) for _ in grid] for _ in range(rows)]
            for r in full:
                r[0] = 0  # every curve starts at 0
            true_top = Decimal(0)
            true_fall = Decimal(0)
            for i in range(len(grid)):
                total = D(sum(r[i] for r in full))
                true_top = max(true_top, total)
                true_fall = max(true_fall, true_top - total)
            stored = []
            for r in full:
                kept = [i for i in range(len(grid)) if i == 0 or rng.random() < 0.6]
                stored.append([[grid[i], r[i]] for i in kept])
            risk = StrategyRisk()
            risk.restore_sum("dep:x", "USDT", stored)
            top, fall = risk.rows.get("dep:x", {}).get("USDT", [D(0), D(0)])
            self.assertLessEqual(top, true_top, (full, stored))
            self.assertLessEqual(fall, true_fall, (full, stored))

    def test_the_reviewers_curves(self) -> None:
        r = StrategyRisk()
        r.restore_sum("dep:x", "USDT", [[[0, 0], [12, 10], [30, 0]], [[0, 0], [20, 10]]])
        # only the first instant is known: nothing is stored (the truth can be 10 / 0, never 20 / 10)
        self.assertNotIn("dep:x", r.rows)

    def test_one_row_uses_its_own_curve_and_no_common_instant_stores_nothing(self) -> None:
        r = StrategyRisk()
        r.restore_sum("dep:one", "USDT", [[[0, 0], [5, 8], [9, 2]]])
        self.assertEqual(r.rows["dep:one"]["USDT"], [D("8"), D("6")])
        s = StrategyRisk()
        s.restore_sum(
            "dep:gap", "USDT", [[[0, 5], [10, 6]], [[1, 0], [11, 3]]]
        )  # only the first instant is known
        self.assertNotIn("dep:gap", s.rows)

    def test_a_rows_own_rebuild_and_the_accounts_are_never_above_the_truth_either(self) -> None:
        import random

        rng = random.Random(7)
        for _ in range(200):
            values = [0] + [rng.choice([-5, -3, 0, 4, 10]) for _ in range(11)]
            true_top = Decimal(0)
            true_fall = Decimal(0)
            for v in values:
                true_top = max(true_top, D(v))
                true_fall = max(true_fall, true_top - v)
            kept = [i for i in range(12) if i == 0 or rng.random() < 0.5]
            row = StrategyRisk()
            row.restore_curve("k", "USDT", [[i * 5, values[i]] for i in kept])
            top, fall = row.rows["k"]["USDT"]
            self.assertLessEqual(top, true_top)
            self.assertLessEqual(fall, true_fall)
            # the account: the deepest fall of the stored equity points (a subset of the real samples)
            equity = [10000 + v for v in values]
            account = EquityTracker()
            account.restore(
                [[i * 5, float(equity[i]), 0.0] for i in kept],
                "USDT",
                max(equity[i] for i in kept),
                0.0,
            )
            self.assertLessEqual(account.max_drawdown_amount, true_fall)
