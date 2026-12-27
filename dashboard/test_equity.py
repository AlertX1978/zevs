"""
Host-side tests for Patch D20: the running equity / drawdown (`equity.py`, its sampling in the state,
its persistence in the paper journal) and the strategy labels (`labels.py` and their journal copy).

No Redis, no network: the `FakeRedis` and event helpers of `test_journal.py` are reused.

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`.

"""

from __future__ import annotations

import asyncio
import json
import unittest
from decimal import Decimal
from typing import Any

from dashboard.config import load_config
from dashboard.consumer import StreamConsumer
from dashboard.equity import (
    EARLY_WINDOW_S,
    FORCE_MIN_GAP_S,
    HEARTBEAT_INTERVAL_S,
    SAMPLE_INTERVAL_S,
    EquityTracker,
    thin,
)
from dashboard.journal import MAX_EQUITY_POINTS, PaperJournal
from dashboard.labels import extract_strategy_labels
from dashboard.state import EQUITY_LOAD_WAIT_S, DashboardState
from dashboard.test_journal import (
    EPOCH1,
    EPOCH2,
    EPOCH3,
    HAVE_FASTAPI,
    NOW,
    RUN1,
    TRADER,
    FakeRedis,
    FakeRedisValue,
    Rig,
    account,
    asgi_get,
    fill,
    mark,
    order,
    position,
)

D = Decimal
KEY = f"{TRADER}:dashboard:paper_journal:"


def sample(state: DashboardState, now: float) -> bool:
    """
    Take an equity sample as if the settling pause after the last event had passed.
    """
    state._last_trade_event_at = float("-inf")
    return state.sample_equity(now)


def lost(ts: float, amount: str = "-30") -> dict[str, Any]:
    """
    The position closes at a loss.
    """
    return position(
        "PositionClosed",
        ts,
        side="FLAT",
        realized_pnl={"amount": amount, "currency": "USDT"},
    )


class TestTracker(unittest.TestCase):
    def test_peak_drawdown_and_max_drawdown(self) -> None:
        t = EquityTracker()
        self.assertEqual(t.add(100, D("10000"), "USDT"), [100, 10000.0, 0.0])
        self.assertEqual(t.add(110, D("10500"), "USDT")[2], 0.0)  # a new peak
        p = t.add(120, D("10290"), "USDT")
        assert p is not None
        self.assertAlmostEqual(p[2], -2.0, places=6)  # 10290 / 10500 - 1
        p = t.add(130, D("10080"), "USDT")
        assert p is not None
        self.assertAlmostEqual(p[2], -4.0, places=6)
        p = t.add(140, D("10600"), "USDT")  # recovered and beyond: peak moves, drawdown is 0
        assert p is not None
        self.assertEqual(p[2], 0.0)
        p = t.add(150, D("10494"), "USDT")
        assert p is not None
        self.assertAlmostEqual(p[2], -1.0, places=6)
        self.assertEqual(t.peak, D("10600"))
        self.assertAlmostEqual(t.max_drawdown_pct, -4.0, places=6)  # the deepest, not the last
        s = t.summary()
        self.assertEqual((s["equity"], s["peak"], s["points"]), (10494.0, 10600.0, 6))

    def test_out_of_order_samples_are_ignored_and_a_new_currency_starts_over(self) -> None:
        t = EquityTracker()
        t.add(100, D("10"), "USDT")
        self.assertIsNone(t.add(90, D("11"), "USDT"))
        generation = t.generation
        t.add(110, D("5"), "USDC")
        self.assertEqual((t.currency, len(t.points), t.generation), ("USDC", 1, generation + 1))
        self.assertEqual(t.max_drawdown_pct, 0.0)

    def test_the_series_is_capped_by_thinning_and_the_extremes_stay_exact(self) -> None:
        t = EquityTracker(max_points=20)
        for i in range(200):
            # a dip at i = 50 and a peak at i = 120, both far from the points that survive
            value = 10000 + (i if i != 120 else 500) - (400 if i == 50 else 0)
            t.add(1000 + i * 5, D(value), "USDT")
        self.assertLessEqual(len(t.points), 20)
        self.assertTrue(t.thinned)
        self.assertGreater(t.interval_s, SAMPLE_INTERVAL_S)
        self.assertEqual(t.points[-1][0], 1000 + 199 * 5)  # the newest sample is never dropped
        self.assertEqual(t.peak, D("10500"))
        self.assertLess(t.max_drawdown_pct, -3.0)  # the dip is in the maximum although thinned away
        times = [p[0] for p in t.points]
        self.assertEqual(times, sorted(times))

    def test_thin_halves_keeping_first_and_last(self) -> None:
        points = [[float(i), float(i), 0.0] for i in range(11)]
        out = thin(points, 6)
        self.assertLessEqual(len(out), 6)
        self.assertEqual((out[0], out[-1]), (points[0], points[-1]))
        self.assertEqual(thin(points[:3], 6), points[:3])

    def test_when_a_sample_is_due(self) -> None:
        t = EquityTracker()
        self.assertTrue(t.due(0, D("1")))  # the first one
        t.add(0, D("1"), "USDT")
        t.add(100, D("1"), "USDT")  # the series is older than the early window
        self.assertFalse(t.due(100 + SAMPLE_INTERVAL_S - 0.1, D("2")))  # too soon, even if changed
        self.assertTrue(t.due(100 + SAMPLE_INTERVAL_S, D("2")))  # changed
        self.assertFalse(
            t.due(100 + SAMPLE_INTERVAL_S, D("1"))
        )  # unchanged: wait for the heartbeat
        self.assertTrue(t.due(100 + HEARTBEAT_INTERVAL_S, D("1")))
        self.assertTrue(t.due(100 + FORCE_MIN_GAP_S, D("1"), force=True))  # a fill
        self.assertFalse(t.due(100 + FORCE_MIN_GAP_S - 0.5, D("1"), force=True))

    def test_a_new_series_is_sampled_every_interval_even_when_flat(self) -> None:
        # Patch D21: after a restart the account is flat; the charts need a second point soon
        t = EquityTracker()
        t.add(1000, D("1"), "USDT")
        self.assertFalse(t.due(1000 + SAMPLE_INTERVAL_S - 0.1, D("1")))
        self.assertTrue(t.due(1000 + SAMPLE_INTERVAL_S, D("1")))  # unchanged, but early
        t.add(1000 + SAMPLE_INTERVAL_S, D("1"), "USDT")
        self.assertTrue(t.due(1000 + 2 * SAMPLE_INTERVAL_S, D("1")))
        # after the early window the D20 cadence is back: a flat value waits for the heartbeat
        last = 1000 + EARLY_WINDOW_S
        t.add(last, D("1"), "USDT")
        self.assertFalse(t.due(last + SAMPLE_INTERVAL_S, D("1")))
        self.assertTrue(t.due(last + SAMPLE_INTERVAL_S, D("2")))
        self.assertTrue(t.due(last + HEARTBEAT_INTERVAL_S, D("1")))

    def test_the_summary_says_why_the_series_started(self) -> None:
        t = EquityTracker()
        self.assertEqual(t.summary()["reset_reason"], "start")
        t.add(10, D("1"), "USDT")
        t.add(20, D("1"), "BTC")  # a currency change starts a new series
        self.assertEqual(t.summary()["reset_reason"], "currency")
        t.reset()
        self.assertEqual(t.summary()["reset_reason"], "restart")

    def test_an_epoch_flip_gives_the_restart_reason(self) -> None:
        state = DashboardState(environment="demo")
        state.set_node_info("demo", True, EPOCH1, now=NOW)
        self.assertEqual(state.snapshot(NOW)["equity"]["reset_reason"], "start")
        state.set_node_info("demo", True, EPOCH2, now=NOW + 100)
        self.assertEqual(state.snapshot(NOW)["equity"]["reset_reason"], "restart")

    def test_the_summary_says_when_the_series_started(self) -> None:
        t = EquityTracker()
        self.assertGreater(t.summary()["started_at"], 0)
        before = t.generation
        t.reset()
        self.assertEqual(t.generation, before + 1)
        t.restore([[10.0, 5.0, 0.0]], "USDT", "5", 0.0)
        self.assertEqual(t.summary()["started_at"], 10.0)

    def test_restore_continues_a_stored_series_once(self) -> None:
        t = EquityTracker()
        stored = [[100.0, 10000.0, 0.0], [110.0, 10500.0, 0.0], [120.0, 10290.0, -2.0]]
        t.restore(stored, "USDT", 10500.0, -2.0)
        self.assertEqual((t.peak, t.max_drawdown_pct, t.currency), (D("10500"), -2.0, "USDT"))
        p = t.add(130, D("10080"), "USDT")
        assert p is not None
        self.assertAlmostEqual(p[2], -4.0, places=6)  # measured against the restored peak
        # a restore after this process already sampled (slow journal load) merges the older
        # points and never lowers the peak or raises the drawdown that are already known
        t.restore([[1.0, 1.0, 0.0]], "USDT", 1, 0)
        self.assertEqual(len(t.points), 5)
        self.assertEqual((t.peak, t.max_drawdown_pct), (D("10500"), -4.0))
        late = EquityTracker()
        late.add(500, D("9000"), "USDT")  # a fresh tracker in a session that peaked at 10500
        late.restore(stored, "USDT", 10500.0, -2.0)
        self.assertEqual(late.peak, D("10500"))
        self.assertEqual(late.max_drawdown_pct, -2.0)
        self.assertEqual([p[0] for p in late.points], [100.0, 110.0, 120.0, 500.0])


class TestStateEquity(unittest.TestCase):
    def state(self) -> DashboardState:
        state = DashboardState(environment="demo")
        state.set_node_info("demo", True, EPOCH1, now=NOW)
        return state

    def open_long(self, state: DashboardState, ts: float = RUN1 + 12) -> None:
        for event in (
            account(RUN1 + 5),
            fill(1, ts),
            position("PositionOpened", ts),
            mark("71110", ts + 8),
        ):
            state.apply(event, now=NOW)

    def test_nothing_is_sampled_without_an_account(self) -> None:
        state = self.state()
        self.assertIsNone(state.current_equity())
        self.assertFalse(sample(state, NOW))
        self.assertEqual(state.snapshot(NOW)["equity"]["points"], 0)

    def test_equity_is_the_balance_plus_the_unrealized_pnl_of_open_positions(self) -> None:
        state = self.state()
        state.apply(account(RUN1 + 5), now=NOW)
        self.assertEqual(state.current_equity(), (D("10000"), "USDT"))
        self.open_long(state)
        # (71110 - 70000) * 0.05 = 55.5 from the mark price, the positions table's own figure
        self.assertEqual(state.current_equity(), (D("10055.5000"), "USDT"))
        view = state.snapshot(NOW)["positions"][0]["unrealized_pnl"]
        self.assertEqual(view["amount"], "55.5000")

    def test_a_position_closed_at_a_loss_lowers_equity_and_opens_a_drawdown(self) -> None:
        state = self.state()
        self.open_long(state)
        sample(state, NOW)  # peak: 10055.5
        state.apply(mark("69000", RUN1 + 30), now=NOW + 10)
        self.assertEqual(state.current_equity(), (D("9950.0000"), "USDT"))  # -1000 * 0.05 + 10000
        sample(state, NOW + 10)
        # the strategy closes at the loss: the realized -50 is in the balance, nothing is open
        state.apply(lost(RUN1 + 31, "-50"), now=NOW + 20)
        state.apply(account(RUN1 + 31, "9950"), now=NOW + 20)
        self.assertEqual(state.current_equity(), (D("9950"), "USDT"))
        point = state.equity.points[-1]
        sample(state, NOW + 20)
        last = state.equity.points[-1]
        self.assertGreater(last[0], point[0])
        self.assertEqual(last[1], 9950.0)
        self.assertAlmostEqual(last[2], (9950 / 10055.5 - 1) * 100, places=4)
        self.assertEqual(state.equity.peak, D("10055.5000"))
        self.assertAlmostEqual(state.equity.max_drawdown_pct, last[2], places=4)

    def test_positions_without_a_price_or_in_another_currency_add_nothing(self) -> None:
        state = self.state()
        state.apply(account(RUN1 + 5), now=NOW)
        state.apply(position("PositionOpened", RUN1 + 12, currency="BTC"), now=NOW)
        self.assertEqual(state.current_equity(), (D("10000"), "USDT"))
        self.assertEqual(state.equity_unpriced, 1)
        self.assertEqual(state.snapshot(NOW)["equity"]["unpriced_positions"], 1)

    def test_sampling_every_few_seconds_only_while_the_value_changes(self) -> None:
        state = self.state()
        self.open_long(state)
        t = 5000.0
        self.assertTrue(sample(state, t))
        # (Patch D21: inside the first minute a flat value is sampled too; D20 cadence from here)
        self.assertTrue(sample(state, t + EARLY_WINDOW_S))
        t += EARLY_WINDOW_S
        self.assertFalse(sample(state, t + 1))  # inside the interval
        self.assertFalse(sample(state, t + SAMPLE_INTERVAL_S))  # due, but nothing changed
        state.apply(mark("71200", RUN1 + 40), now=t)
        self.assertTrue(sample(state, t + SAMPLE_INTERVAL_S))  # changed
        self.assertFalse(sample(state, t + 2 * SAMPLE_INTERVAL_S))
        self.assertTrue(sample(state, t + SAMPLE_INTERVAL_S + HEARTBEAT_INTERVAL_S))
        self.assertEqual(len(state.equity.points), 4)

    def test_a_fill_samples_at_once_but_not_more_often_than_once_a_second(self) -> None:
        state = self.state()
        self.open_long(state)
        t = 6000.0
        sample(state, t)
        state.apply(fill(2, RUN1 + 50), now=t)
        state.apply(mark("71300", RUN1 + 50), now=t)
        self.assertFalse(sample(state, t + 0.5))  # too soon after the last point
        self.assertTrue(sample(state, t + FORCE_MIN_GAP_S))  # the fill is still pending
        self.assertEqual(len(state.equity.points), 2)

    def test_the_series_and_the_updates_are_capped_and_incremental(self) -> None:
        state = self.state()
        state.equity = EquityTracker(max_points=10)
        self.open_long(state)
        for i in range(60):
            state.apply(mark(str(71000 + i), RUN1 + 40 + i), now=NOW)
            sample(state, 7000 + i * 10)
        self.assertLessEqual(len(state.equity.points), 10)
        update = state.flush(8000.0)
        assert update is not None
        self.assertLessEqual(len(update["equity"]["new_points"]), 60)
        self.assertEqual(update["equity"]["points"], len(state.equity.points))
        again = state.flush(8001.0, force=True)
        assert again is not None
        self.assertNotIn("equity", again)  # only new points are sent, once

    def test_snapshot_is_light_and_labels_travel_only_when_they_change(self) -> None:
        state = self.state()
        self.open_long(state)
        sample(state, 9000.0)
        snap = state.snapshot(9000.0)
        self.assertNotIn("series", snap["equity"])
        self.assertNotIn("new_points", snap["equity"])
        self.assertEqual(snap["equity"]["currency"], "USDT")
        labels = {"GraphStrategy-001": {"name": "SOL Momentum", "version": 7}}
        state.set_strategy_labels(labels, EPOCH1)
        first = state.flush(9001.0)
        assert first is not None
        self.assertEqual(first["strategies"], labels)
        state.set_strategy_labels(dict(labels), EPOCH1)  # unchanged
        second = state.flush(9002.0, force=True)
        assert second is not None
        self.assertNotIn("strategies", second)
        self.assertEqual(state.snapshot(9003.0)["strategies"], labels)

    def test_event_log_entries_name_their_strategy(self) -> None:
        state = self.state()
        self.open_long(state)
        state.apply(lost(RUN1 + 40), now=NOW)
        by_kind = {e["kind"]: e["strategy_id"] for e in state.snapshot(NOW)["events"]}
        self.assertEqual(by_kind, {"fill": "GraphStrategy-000", "position": "GraphStrategy-000"})
        self.assertEqual(state.snapshot(NOW)["orders"][0]["strategy_id"], "GraphStrategy-000")

    def test_after_a_reset_a_flat_account_gets_a_second_point_within_ten_seconds(self) -> None:
        # Patch D21: a deploy restarts the node; with no position the equity is flat
        state = self.state()
        state.apply(account(RUN1 + 5), now=NOW)
        t = 20000.0
        self.assertTrue(sample(state, t))  # the first sample at once
        self.assertFalse(sample(state, t + 4))
        self.assertTrue(sample(state, t + SAMPLE_INTERVAL_S))  # flat, but early
        self.assertGreaterEqual(len(state.equity.points), 2)
        self.assertLessEqual(state.equity.points[-1][0] - state.equity.points[0][0], 10)
        # a restart (new epoch) resets the series and the same happens again
        generation = state.equity.generation
        state.set_node_info("demo", True, EPOCH2, now=NOW + 100)
        self.assertGreater(state.equity.generation, generation)
        self.assertEqual(len(state.equity.points), 0)
        state.apply(account(RUN1 + 105), now=NOW + 100)
        t2 = 20100.0
        self.assertTrue(sample(state, t2))
        self.assertTrue(sample(state, t2 + SAMPLE_INTERVAL_S))
        self.assertEqual(state.snapshot(NOW)["equity"]["points"], 2)

    def test_the_flat_cadence_returns_to_the_heartbeat_after_the_first_minute(self) -> None:
        state = self.state()
        state.apply(account(RUN1 + 5), now=NOW)
        t = 30000.0
        times = []
        for k in range(0, 200):
            if sample(state, t + k):
                times.append(k)
        early = [k for k in times if k <= EARLY_WINDOW_S]
        late = [k for k in times if k > EARLY_WINDOW_S]
        self.assertEqual(early, list(range(0, int(EARLY_WINDOW_S), int(SAMPLE_INTERVAL_S))))
        gaps = [b - a for a, b in zip(late, late[1:])]
        self.assertTrue(all(g >= HEARTBEAT_INTERVAL_S for g in gaps))
        self.assertLessEqual(len(late), 3)

    def test_a_node_restart_ends_the_live_series(self) -> None:
        state = self.state()
        self.open_long(state)
        sample(state, 9000.0)
        self.assertEqual(len(state.equity.points), 1)
        generation = state.equity.generation
        state.set_node_info("demo", True, EPOCH2, now=NOW + 100)
        self.assertEqual((len(state.equity.points), state.equity.peak), (0, None))
        self.assertGreater(state.equity.generation, generation)
        self.assertEqual(state.snapshot(NOW)["equity"]["points"], 0)

    def bybit_account(self, state: DashboardState, order: tuple[str, str]) -> None:
        coins = {"BTC": "0.0012", "USDT": "5000"}
        event = account(RUN1 + 5)
        event["base_currency"] = None
        event["balances"] = [
            {"currency": c, "total": coins[c], "locked": "0", "free": coins[c]} for c in order
        ]
        state.apply(event, now=NOW)

    def test_the_account_currency_is_chosen_deterministically_without_a_base_currency(
        self,
    ) -> None:
        state = self.state()
        self.bybit_account(state, ("BTC", "USDT"))
        for event in (
            fill(1, RUN1 + 12),
            position("PositionOpened", RUN1 + 12),
            mark("71110", RUN1 + 20),
        ):
            state.apply(event, now=NOW)
        # a Bybit-like account: no base currency, the BTC balance listed first
        self.assertEqual(state.current_equity(), (D("5055.5000"), "USDT"))
        self.assertEqual(state.equity_unpriced, 0)  # the USDT position is priced
        sample(state, 9000.0)
        generation = state.equity.generation
        self.bybit_account(state, ("USDT", "BTC"))  # the venue lists the coins the other way round
        self.assertEqual(state.current_equity(), (D("5055.5000"), "USDT"))
        sample(state, 9100.0)
        self.assertEqual(state.equity.generation, generation)  # the series is not reset
        self.assertEqual(state.equity.currency, "USDT")

    def test_without_a_base_currency_or_positions_usdt_then_usdc_then_alphabetical(self) -> None:
        state = self.state()
        pick = state._pick_equity_currency
        self.assertEqual(pick(None, {"BTC": 1, "USDC": 1, "USDT": 1}), "USDT")
        state._equity_ccy = None
        self.assertEqual(pick(None, {"BTC": 1, "USDC": 1}), "USDC")
        state._equity_ccy = None
        self.assertEqual(pick(None, {"ETH": 1, "BTC": 1}), "BTC")
        state._equity_ccy = None
        self.assertEqual(pick("ETH", {"ETH": 1, "USDT": 1}), "ETH")  # the base currency wins
        state._equity_ccy = "ETH"
        self.assertEqual(pick("USDT", {"ETH": 1, "USDT": 1}), "ETH")  # kept while it is still there
        self.assertEqual(pick("USDT", {"USDT": 1}), "USDT")  # gone: choose again

    def test_a_close_is_not_sampled_before_its_balance_update(self) -> None:
        state = self.state()
        self.open_long(state)
        t = 9000.0
        self.assertTrue(sample(state, t))  # 10055.5, the peak
        state.apply(lost(RUN1 + 31, "-50"), now=t + 10)  # PositionClosed arrives first ...
        self.assertFalse(
            state.sample_equity(t + 10.4)
        )  # ... so no sample inside the settling pause
        self.assertFalse(state.sample_equity(t + 10.9))
        state.apply(account(RUN1 + 31, "9950"), now=t + 10.95)  # ... the credited balance follows
        self.assertFalse(state.sample_equity(t + 11.5))  # still settling after the account event
        self.assertTrue(state.sample_equity(t + 12.0))  # the forced sample, after the quiet period
        self.assertEqual([p[1] for p in state.equity.points], [10055.5, 9950.0])
        self.assertAlmostEqual(state.equity.max_drawdown_pct, (9950 / 10055.5 - 1) * 100, places=4)
        self.assertNotIn(10000.0, [p[1] for p in state.equity.points])  # no false 10000 point

    def test_a_forced_sample_happens_about_a_second_after_the_last_fill(self) -> None:
        state = self.state()
        self.open_long(state)
        t = 9500.0
        sample(state, t)
        state.apply(fill(2, RUN1 + 50), now=t + 20)
        state.apply(mark("71300", RUN1 + 50), now=t + 20)
        self.assertFalse(state.sample_equity(t + 20.5))
        self.assertTrue(state.sample_equity(t + 21.0))
        self.assertEqual(len(state.equity.points), 2)

    def test_the_first_samples_wait_for_the_stored_paper_series(self) -> None:
        journal = PaperJournal()  # not loaded yet
        state = DashboardState(environment="demo", journal=journal)
        state.set_node_info("demo", True, EPOCH1, now=NOW)
        state.set_redis(True)
        state.apply(account(RUN1 + 5), now=NOW)
        self.assertFalse(sample(state, NOW))
        self.assertFalse(sample(state, NOW + EQUITY_LOAD_WAIT_S - 1))
        self.assertTrue(sample(state, NOW + EQUITY_LOAD_WAIT_S))  # Redis never answered


class TestJournalEquity(unittest.TestCase):
    def paper_rig(self, redis: FakeRedis | None = None) -> Rig:
        rig = Rig(redis or FakeRedis())
        rig.epoch(EPOCH1, RUN1 + 10)
        return rig

    def day(self, rig: Rig, t0: float = NOW, steps: int = 4) -> None:
        """
        A trading day sampled every 30 s: up, then down (a loss), recorded in the journal.
        """
        rig.feed(
            account(RUN1 + 5),
            fill(1, RUN1 + 12),
            position("PositionOpened", RUN1 + 12),
            now=t0,
        )
        for i in range(steps):
            rig.feed(mark(str(71000 - i * 400), RUN1 + 20 + i), now=t0)
            sample(rig.state, t0 + 30 * i)

    def test_a_paper_session_records_its_equity_and_returns_it_in_the_detail(self) -> None:
        rig = self.paper_rig()
        self.day(rig)
        rig.epoch(EPOCH2, NOW + 500)  # the node restarts: the session ends
        rig.flush()
        (summary,) = rig.sessions()
        eq = summary["equity_summary"]
        self.assertEqual((eq["points"], eq["currency"]), (4, "USDT"))
        self.assertGreater(eq["start"], eq["end"])
        self.assertLess(eq["max_drawdown_pct"], 0)
        detail = rig.run(rig.store.get_session(rig.redis, summary["sid"]))
        doc = detail["equity"]
        self.assertEqual(len(doc["points"]), 4)
        self.assertEqual(doc["currency"], "USDT")
        self.assertEqual(doc["max_drawdown_pct"], eq["max_drawdown_pct"])
        self.assertEqual(doc["points"][-1][1], eq["end"])
        self.assertTrue(all(len(p) == 3 for p in doc["points"]))
        # the live series ended at the restart; the next session starts its own
        self.assertEqual(len(rig.state.equity.points), 0)

    def test_the_live_session_document_is_stored_at_most_every_twenty_seconds(self) -> None:
        rig = self.paper_rig()
        self.day(rig, steps=1)
        rig.feed(mark("70000", RUN1 + 60), now=NOW)
        sample(rig.state, NOW + 40)  # the first sample is 40 s old: committed and stored
        rig.flush()
        sid = rig.journal.current.meta["sid"]  # type: ignore[union-attr]
        key = f"{KEY}equity:{sid}"
        before = json.loads(rig.redis.kv[key])["points"]
        self.assertEqual(len(before), 1)
        rig.feed(mark("70100", RUN1 + 61), now=NOW)
        sample(rig.state, NOW + 50)  # still inside the commit lag
        rig.flush()
        self.assertEqual(len(json.loads(rig.redis.kv[key])["points"]), 1)
        rig.feed(mark("70200", RUN1 + 62), now=NOW)
        sample(rig.state, NOW + 80)
        rig.flush()
        # two more points are committed now; the second is < 20 s after the first: stored later
        self.assertEqual(len(json.loads(rig.redis.kv[key])["points"]), 2)

    def test_a_failed_store_keeps_only_the_newest_document(self) -> None:
        rig = self.paper_rig()
        self.day(rig, steps=1)
        rig.redis.fail = True
        for i in range(1, 5):
            rig.feed(mark(str(70000 - i * 100), RUN1 + 60 + i), now=NOW)
            sample(rig.state, NOW + 100 * i)
            try:
                rig.flush()
            except ConnectionError:
                pass
        queued = [op for op in rig.journal._queue if op[0] == "equity"]
        self.assertEqual(len(queued), 1)
        rig.redis.fail = False
        rig.flush()
        sid = rig.journal.current.meta["sid"]  # type: ignore[union-attr]
        # the newest sample is still inside the commit lag: 4 of the 5 samples are stored
        self.assertEqual(len(json.loads(rig.redis.kv[f"{KEY}equity:{sid}"])["points"]), 4)

    def test_real_modes_record_nothing(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch("testnet", NOW, paper=False)
        rig.state.set_node_info("testnet", False, "testnet", now=NOW)
        rig.feed(account(RUN1 + 5), fill(1, RUN1 + 12), position("PositionOpened", RUN1 + 12))
        rig.feed(mark("71110", RUN1 + 20))
        self.assertTrue(sample(rig.state, NOW))  # shown live ...
        self.assertEqual(len(rig.state.equity.points), 1)
        rig.flush()
        self.assertEqual(rig.redis.keys(), [])  # ... but never stored
        self.assertEqual(rig.sessions(), [])

    def test_mainnet_epoch_after_paper_stores_no_new_equity(self) -> None:
        rig = self.paper_rig()
        self.day(rig, steps=2)
        rig.state.set_node_info("mainnet", False, "mainnet", now=NOW + 200)
        rig.feed(account(NOW + 201, "500"), now=NOW + 200)
        sample(rig.state, NOW + 300)
        rig.flush()
        (summary,) = rig.sessions()
        self.assertEqual(summary["equity_summary"]["points"], 2)  # the paper session only

    def test_no_equity_point_at_or_after_the_seal_enters_the_ending_session(self) -> None:
        rig = self.paper_rig()
        child = RUN1 + 600.0
        rig.feed(account(RUN1 + 5), fill(1, RUN1 + 12), position("PositionOpened", RUN1 + 12))
        rig.feed(mark("71000", RUN1 + 20))
        for i, ts in enumerate((child - 60, child - 30, child + 4)):
            rig.feed(mark(str(71000 + 100 * i), RUN1 + 21 + i))
            sample(rig.state, ts)
        # the supervisor's status naming the new process is read ~7 s after it started
        rig.epoch(EPOCH1, child + 7, child=child)
        rig.epoch(EPOCH2, child + 8)
        rig.flush()
        (summary,) = rig.sessions()
        self.assertLess(summary["equity_summary"]["last_ts"], child)
        doc = json.loads(rig.redis.kv[f"{KEY}equity:{summary['sid']}"])
        self.assertEqual(len(doc["points"]), 2)
        self.assertTrue(all(p[0] < child for p in doc["points"]))

    def test_a_normal_flip_without_a_seal_keeps_the_last_points(self) -> None:
        rig = self.paper_rig()
        self.day(rig, steps=3)  # three samples, the last two still inside the commit lag
        rig.epoch(EPOCH2, NOW + 500)
        rig.flush()
        (summary,) = rig.sessions()
        self.assertEqual(summary["equity_summary"]["points"], 3)

    def test_the_stored_series_is_capped_and_keeps_the_newest_point(self) -> None:
        rig = self.paper_rig()
        cur = rig.journal.current
        assert cur is not None
        for i in range(MAX_EQUITY_POINTS * 2 + 50):
            ts = RUN1 + 20 + i * 5.0
            rig.journal.record_equity([ts, 10000.0 + i, -0.5], "USDT", 12000, -3.5)
        self.assertLessEqual(len(cur.equity), MAX_EQUITY_POINTS)
        self.assertGreater(len(cur.equity), MAX_EQUITY_POINTS // 4)
        times = [p[0] for p in cur.equity]
        self.assertEqual(times, sorted(set(times)))
        self.assertGreater(cur.equity_min_gap, 5.0)  # later samples are spaced out
        summary = cur.meta["equity_summary"]
        self.assertEqual(summary["max_drawdown_pct"], -3.5)  # exact, from the tracker
        self.assertEqual(summary["points"], len(cur.equity))
        rig.flush()
        stored = json.loads(rig.redis.kv[f"{KEY}equity:{cur.meta['sid']}"])
        self.assertLessEqual(len(stored["points"]), MAX_EQUITY_POINTS)

    def test_a_dashboard_restart_continues_the_stored_series(self) -> None:
        redis = FakeRedis()
        rig = self.paper_rig(redis)
        self.day(rig, steps=3)
        rig.flush()
        stored = rig.journal.current.meta["equity_summary"]  # type: ignore[union-attr]
        peak = D(str(stored["peak"]))
        worst = stored["max_drawdown_pct"]
        # a new dashboard process on the same Redis, the node is still in the same epoch
        again = Rig(redis)
        self.assertTrue(again.journal.loaded)
        again.epoch(EPOCH1, NOW + 100)
        self.assertEqual(again.state.equity.points, type(again.state.equity.points)())
        self.assertTrue(again.state.restore_equity())
        self.assertEqual(len(again.state.equity.points), 2)  # the newest sample was still pending
        self.assertEqual(
            (again.state.equity.peak, again.state.equity.max_drawdown_pct), (peak, worst)
        )
        self.assertTrue(again.state.consume_reset())  # clients reload the series
        self.assertFalse(again.state.restore_equity())  # only once
        again.feed(account(RUN1 + 5), now=NOW + 100)
        self.assertEqual(again.state.current_equity(), (D("10000"), "USDT"))
        sample(again.state, NOW + 130)
        self.assertEqual(len(again.state.equity.points), 3)
        self.assertEqual(len(again.journal.current.equity), 2)  # type: ignore[union-attr]
        self.assertEqual(len(again.journal.current.equity_pending), 1)  # type: ignore[union-attr]

    def test_the_stored_series_of_an_ended_epoch_is_not_continued(self) -> None:
        redis = FakeRedis()
        rig = self.paper_rig(redis)
        self.day(rig, steps=2)
        rig.flush()
        again = Rig(redis)
        again.epoch(EPOCH2, NOW + 2000)  # the node restarted while the dashboard was down
        self.assertFalse(again.state.restore_equity())
        self.assertEqual(len(again.state.equity.points), 0)
        again.flush()
        (summary,) = again.sessions()
        self.assertEqual(summary["equity_summary"]["points"], 1)  # kept for the old session
        self.assertTrue(summary["end_detected_late"])

    def test_the_restore_waits_for_the_epoch_to_be_known(self) -> None:
        redis = FakeRedis()
        rig = self.paper_rig(redis)
        self.day(rig, steps=2)
        rig.flush()
        again = Rig(redis)  # loaded, but the node status has not been read yet
        self.assertFalse(again.state.restore_equity())
        again.epoch(EPOCH1, NOW + 100)
        self.assertTrue(again.state.restore_equity())

    def test_a_session_with_equity_but_no_trading_is_discarded_with_its_series(self) -> None:
        rig = self.paper_rig()
        rig.feed(account(RUN1 + 5), now=NOW)
        sample(rig.state, NOW)
        sample(rig.state, NOW + 70)  # the heartbeat sample commits the first
        rig.flush()
        sid = rig.journal.current.meta["sid"]  # type: ignore[union-attr]
        self.assertIn(f"{KEY}equity:{sid}", rig.redis.kv)
        rig.epoch(EPOCH3, NOW + 100)
        rig.flush()
        self.assertEqual(rig.sessions(), [])
        self.assertNotIn(f"{KEY}equity:{sid}", rig.redis.kv)

    def test_retention_drops_the_equity_of_dropped_sessions(self) -> None:
        redis = FakeRedis()
        rig = Rig(redis, max_sessions=1)
        sids = []
        for i, epoch in enumerate((EPOCH1, EPOCH2, EPOCH3)):
            rig.epoch(epoch, RUN1 + 100 + i * 1000)
            run = int(epoch.rsplit(":", 1)[1])
            rig.feed(account(run + 5), fill(i + 1, run + 12), now=run + 100)
            sample(rig.state, run + 100)
            sids.append(rig.journal.current.meta["sid"])  # type: ignore[union-attr]
            rig.flush()
        rig.epoch("demo:pe-last-last:%d" % (RUN1 + 9000), RUN1 + 9100)
        rig.flush()
        (kept,) = rig.sessions()
        self.assertEqual(kept["sid"], sids[-1])
        equity_keys = [k for k in redis.kv if k.startswith(f"{KEY}equity:")]
        self.assertEqual(equity_keys, [f"{KEY}equity:{sids[-1]}"])

    def test_the_only_new_writes_are_below_the_journal_namespace(self) -> None:
        rig = self.paper_rig()
        self.day(rig)
        rig.epoch(EPOCH2, NOW + 500)
        rig.flush()
        for key in rig.redis.keys():
            self.assertTrue(key.startswith(KEY), key)


class TestLabels(unittest.TestCase):
    MULTI = {
        "engine": "multi",
        "deployments": [
            {
                "id": "dep1:a1b2c",
                "deployment_id": "dep1",
                "state": "loaded",
                "nautilus_strategy_id": "GraphStrategy-a1b2c",
                "strategy_name": "SOL Momentum",
                "strategy_version": 7,
                "instrument_id": "SOLUSDT-LINEAR.BYBIT",
            },
            {
                "id": "dep2",
                "state": "error",
                "nautilus_strategy_id": "GraphStrategy-zzzzz",
                "strategy_name": "Broken",
                "strategy_version": 1,
            },
            {"state": "loaded", "strategy_name": "No id"},
            "junk",
        ],
        "deployment": {"state": "loaded", "id": "dep1", "strategy_name": "SOL Momentum"},
    }

    def test_multi_engine_labels_come_from_the_instances(self) -> None:
        labels = extract_strategy_labels(self.MULTI)
        self.assertEqual(
            labels,
            {
                "GraphStrategy-a1b2c": {
                    "name": "SOL Momentum",
                    "version": 7,
                    "deployment_id": "dep1",
                    "instrument_id": "SOLUSDT-LINEAR.BYBIT",
                }
            },
        )

    def test_single_engine_label_is_the_positional_strategy(self) -> None:
        status = {
            "engine": "single",
            "deployment": {
                "state": "loaded",
                "id": "dep9",
                "strategy_name": "BTC Breakout",
                "strategy_version": 3,
                "instrument_id": "BTCUSDT-LINEAR.BYBIT",
            },
        }
        self.assertEqual(
            extract_strategy_labels(status),
            {
                "GraphStrategy-001": {
                    "name": "BTC Breakout",
                    "version": 3,
                    "deployment_id": "dep9",
                    "instrument_id": "BTCUSDT-LINEAR.BYBIT",
                }
            },
        )
        status["deployment"]["state"] = "stopped"
        self.assertEqual(extract_strategy_labels(status), {})

    def test_odd_documents_give_no_labels_and_never_raise(self) -> None:
        for status in (None, {}, [], {"engine": "multi", "deployments": "x"}, {"deployment": 5}):
            self.assertEqual(extract_strategy_labels(status), {})  # type: ignore[arg-type]
        status = {
            "deployment": {"state": "loaded", "strategy_name": "  ", "strategy_version": True}
        }
        self.assertEqual(extract_strategy_labels(status), {})
        status = {
            "deployment": {"state": "loaded", "strategy_name": "X" * 500, "strategy_version": "7"}
        }
        label = extract_strategy_labels(status)["GraphStrategy-001"]
        self.assertEqual((len(label["name"]), label["version"]), (80, None))

    def paper_rig_with_labels(self, labels: dict[str, Any] | None = None) -> Rig:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1, RUN1 + 10)
        rig.state.set_strategy_labels(
            labels or {"GraphStrategy-000": {"name": "SOL Momentum", "version": 7}}, EPOCH1
        )
        return rig

    def test_the_label_is_recorded_in_the_session_and_survives_it(self) -> None:
        rig = self.paper_rig_with_labels(
            {
                "GraphStrategy-000": {"name": "SOL Momentum", "version": 7},
                "GraphStrategy-other": {"name": "Idle", "version": 1},  # never traded
            }
        )
        rig.trade_day()
        rig.epoch(EPOCH2, NOW + 500)
        rig.flush()
        (summary,) = rig.sessions()
        self.assertEqual(
            summary["strategy_labels"],
            {"GraphStrategy-000": {"name": "SOL Momentum", "version": 7}},
        )
        # later renaming or deleting the strategy changes nothing in the stored copy
        rig.state.set_strategy_labels(
            {"GraphStrategy-000": {"name": "Renamed", "version": 9}}, EPOCH2
        )
        self.assertEqual(
            rig.sessions()[0]["strategy_labels"]["GraphStrategy-000"]["name"], "SOL Momentum"
        )

    def test_the_single_engine_label_also_names_a_000_strategy(self) -> None:
        rig = self.paper_rig_with_labels({"GraphStrategy-001": {"name": "Solo", "version": 2}})
        rig.trade_day()  # the strategy trades as GraphStrategy-000
        rig.epoch(EPOCH2, NOW + 500)
        rig.flush()
        (summary,) = rig.sessions()
        self.assertEqual(summary["strategies"], ["GraphStrategy-000"])
        self.assertEqual(summary["strategy_labels"]["GraphStrategy-000"]["name"], "Solo")

    def test_a_label_of_another_epoch_never_lands_in_the_live_session(self) -> None:
        rig = self.paper_rig_with_labels()
        rig.state.set_strategy_labels(
            {"GraphStrategy-000": {"name": "NEXT RUN", "version": 8}}, EPOCH2
        )
        rig.trade_day()
        meta = rig.journal.current.meta  # type: ignore[union-attr]
        self.assertEqual(meta["strategy_labels"]["GraphStrategy-000"]["name"], "SOL Momentum")

    def test_labels_noted_before_the_journal_is_loaded_apply_afterwards(self) -> None:
        rig = Rig(FakeRedis(), load=False)
        rig.epoch(EPOCH1, RUN1 + 10)
        rig.state.set_strategy_labels(
            {"GraphStrategy-000": {"name": "Early", "version": 2}}, EPOCH1
        )
        rig.run(rig.store.load(rig.redis))
        rig.trade_day()
        self.assertEqual(
            rig.journal.current.meta["strategy_labels"]["GraphStrategy-000"]["name"],  # type: ignore[union-attr]
            "Early",
        )

    def test_a_session_recorded_before_this_patch_has_no_labels(self) -> None:
        redis = FakeRedis()
        rig = Rig(redis)
        rig.epoch(EPOCH1, RUN1 + 10)
        rig.trade_day()
        rig.epoch(EPOCH2, NOW + 500)
        rig.flush()
        sid = rig.sessions()[0]["sid"]
        meta = json.loads(redis.kv[f"{KEY}meta:{sid}"])
        for key in ("strategy_labels", "equity_summary"):
            meta.pop(key, None)
        redis.kv[f"{KEY}meta:{sid}"] = json.dumps(meta)
        (old,) = rig.sessions()
        self.assertNotIn("strategy_labels", old)  # the web falls back to the deployment history
        self.assertEqual(old["strategies"], ["GraphStrategy-000"])
        detail = rig.run(rig.store.get_session(redis, sid))
        self.assertIsNone(detail["equity"])

    def test_the_consumer_takes_the_labels_from_the_node_status(self) -> None:
        cfg = load_config({"TRADER_ID": "TRADER-001"})
        consumer = StreamConsumer(cfg, DashboardState(environment="demo", journal=PaperJournal()))
        doc = {**self.MULTI, "environment": "demo", "paper": True, "trading_epoch": EPOCH1}
        asyncio.run(consumer._poll_node_status(FakeRedisValue(json.dumps(doc))))
        self.assertEqual(list(consumer.state.strategy_labels), ["GraphStrategy-a1b2c"])
        asyncio.run(consumer._journal_tick(FakeRedis()))
        self.assertEqual(
            list(consumer.state.journal.current.meta["strategy_labels"]),  # type: ignore[union-attr]
            ["GraphStrategy-a1b2c"],
        )


@unittest.skipUnless(HAVE_FASTAPI, "needs the dashboard's dependencies (run in the image)")
class TestEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        from dashboard.app import create_app

        self.app = create_app(load_config({}), start_consumer=False, journal_client=FakeRedis())
        self.state: DashboardState = self.app.state.dashboard
        self.state.set_node_info("demo", True, EPOCH1, now=NOW)
        self.state.apply(account(RUN1 + 5), now=NOW)
        self.state.apply(order("Initialized", 1, RUN1 + 10), now=NOW)
        self.state.apply(position("PositionOpened", RUN1 + 12), now=NOW)
        self.state.apply(mark("71110", RUN1 + 20), now=NOW)
        sample(self.state, NOW)

    def get(self, path: str, host: str = "localhost") -> tuple[int, Any]:
        return asyncio.run(asgi_get(self.app, path, "", host))

    def test_the_series_has_its_own_get_only_endpoint(self) -> None:
        status, body = self.get("/api/equity")
        self.assertEqual(status, 200)
        self.assertEqual(body["currency"], "USDT")
        self.assertTrue(body["paper"])
        self.assertEqual(len(body["series"]), 1)
        self.assertEqual(body["series"][0][1], 10055.5)
        self.assertIn("generation", body)
        routes = {
            r.path: sorted(r.methods or ()) for r in self.app.routes if r.path == "/api/equity"
        }  # type: ignore[attr-defined]
        self.assertEqual(routes, {"/api/equity": ["GET"]})
        self.assertEqual(self.get("/api/equity", host="evil.example")[0], 400)

    def test_the_session_detail_carries_the_equity_curve(self) -> None:
        from dashboard.app import create_app

        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1, RUN1 + 10)
        rig.feed(account(RUN1 + 5), fill(1, RUN1 + 12), position("PositionOpened", RUN1 + 12))
        rig.feed(mark("71110", RUN1 + 20))
        sample(rig.state, NOW)
        rig.feed(mark("70500", RUN1 + 30))
        sample(rig.state, NOW + 40)
        rig.epoch(EPOCH2, NOW + 90)
        rig.flush()
        sid = rig.sessions()[0]["sid"]
        app = create_app(load_config({}), start_consumer=False, journal_client=rig.redis)
        status, body = asyncio.run(asgi_get(app, f"/api/paper-sessions/{sid}"))
        self.assertEqual(status, 200)
        self.assertEqual(len(body["equity"]["points"]), 2)
        status, listing = asyncio.run(asgi_get(app, "/api/paper-sessions"))
        self.assertEqual(listing["sessions"][0]["equity_summary"]["points"], 2)
        self.assertIsInstance(
            listing["sessions"][0]["equity_summary"]["points"], int
        )  # a count, no series


if __name__ == "__main__":
    unittest.main()
