"""
Host-side tests for Patch 4.4: the per-strategy P&L (`strategy_pnl.py`), its accounting and curves in
the state, its persistence in the paper journal, and the read-only `/api/strategies/pnl` endpoints.

No Redis, no network: the `FakeRedis` and event helpers of `test_journal.py` are reused.

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`.

"""

from __future__ import annotations

import asyncio
import unittest
from decimal import Decimal
from typing import Any

from dashboard.config import load_config
from dashboard.journal import MAX_PNL_POINTS, MAX_PNL_SERIES
from dashboard.state import DashboardState
from dashboard.strategy_pnl import (
    HEARTBEAT_INTERVAL_S,
    MAX_SERIES,
    MAX_STRATEGIES,
    OTHER,
    UNATTRIBUTED,
    PnlCurve,
    Segments,
    add_close,
    new_stats,
    win_rate,
)
from dashboard.test_journal import (
    EPOCH1,
    EPOCH2,
    HAVE_FASTAPI,
    INST,
    NOW,
    RUN1,
    TRADER,
    FakeRedis,
    Rig,
    account,
    asgi_get,
    ns,
    order,
    position,
)

D = Decimal
SID = "GraphStrategy-000"
ETH = "ETHUSDT-LINEAR.BYBIT"
KEY = f"{TRADER}:dashboard:paper_journal:"


def money(amount: str) -> dict[str, str]:
    return {"amount": amount, "currency": "USDT"}


def pos(
    name: str, ts: float, sid: str = SID, inst: str = INST, pid: str | None = None, **extra: Any
) -> dict[str, Any]:
    """
    A position event of strategy `sid` on `inst` (one position id per strategy and instrument).
    """
    return position(
        name,
        ts,
        strategy_id=sid,
        instrument_id=inst,
        position_id=pid or f"{inst}-{sid}",
        event_id=f"p-{name}-{sid}-{inst}-{int(ts)}",
        **extra,
    )


def closed(ts: float, realized: str, sid: str = SID, inst: str = INST, **extra: Any):
    return pos("PositionClosed", ts, sid, inst, side="FLAT", realized_pnl=money(realized), **extra)


def fills(n: int, ts: float, sid: str = SID, inst: str = INST) -> dict[str, Any]:
    return order(
        "Filled",
        n,
        ts,
        strategy_id=sid,
        instrument_id=inst,
        last_qty="0.05",
        last_px="70000",
        trade_id=f"T-{n}",
        commission={"amount": "1.925", "currency": "USDT"},
    )


def mark(inst: str, value: str, ts: float) -> dict[str, Any]:
    return {"kind": "mark", "instrument_id": inst, "value": value, "ts_event": ns(ts)}


def psample(state: DashboardState, now: float) -> bool:
    """
    Take a P&L sample as if the settling pause after the last event had passed.
    """
    state._last_trade_event_at = float("-inf")
    return state.sample_strategy_pnl(now)


def row(table: dict[str, Any], sid: str) -> dict[str, Any]:
    return next(r for r in table["strategies"] if r["strategy_id"] == sid)


MULTI = {
    "GraphStrategy-a1": {
        "name": "SOL Momentum",
        "version": 7,
        "deployment_id": "dep1",
        "instrument_id": "SOLUSDT-LINEAR.BYBIT",
    },
    "GraphStrategy-a2": {
        "name": "SOL Momentum",
        "version": 7,
        "deployment_id": "dep1",
        "instrument_id": ETH,
    },
    "GraphStrategy-b1": {
        "name": "BTC Trend",
        "version": 2,
        "deployment_id": "dep2",
        "instrument_id": INST,
    },
}


class TestAccounting(unittest.TestCase):
    def state(self, env: str = "demo", paper: bool = True) -> DashboardState:
        state = DashboardState(environment=env)
        state.set_node_info(env, paper, EPOCH1 if paper else env, now=NOW)
        return state

    def trade(self, state: DashboardState, n: int, ts: float, pnl: str, sid: str = SID) -> None:
        inst = INST if sid != "GraphStrategy-a2" else ETH
        state.apply(fills(n, ts, sid, inst), now=NOW)
        state.apply(pos("PositionOpened", ts, sid, inst), now=NOW)
        state.apply(fills(n + 100, ts + 1, sid, inst), now=NOW)
        state.apply(closed(ts + 1, pnl, sid, inst), now=NOW)

    def test_closed_positions_give_realized_trades_win_rate_and_fees(self) -> None:
        state = self.state()
        self.trade(state, 1, RUN1 + 10, "100")
        self.trade(state, 2, RUN1 + 20, "-40")
        r = row(state.pnl_table(NOW), SID)
        self.assertEqual(r["currencies"]["USDT"]["realized"], "60.0000")
        self.assertEqual(r["currencies"]["USDT"]["unrealized"], "0.0000")
        self.assertEqual(r["currencies"]["USDT"]["total"], "60.0000")
        self.assertEqual(r["currencies"]["USDT"]["fees"], "7.700000")  # four fills
        self.assertEqual((r["fills"], r["trades"], r["wins"], r["losses"]), (4, 2, 1, 1))
        self.assertEqual(r["win_rate"], 0.5)
        self.assertEqual(r["open_positions"], 0)

    def test_a_partial_close_counts_as_realized_but_not_as_a_trade(self) -> None:
        state = self.state()
        state.apply(pos("PositionOpened", RUN1 + 10), now=NOW)
        state.apply(
            pos("PositionChanged", RUN1 + 15, quantity="0.025", signed_qty="0.025",
                realized_pnl=money("20")),
            now=NOW,
        )  # fmt: skip
        r = row(state.pnl_table(NOW), SID)
        self.assertEqual(r["currencies"]["USDT"]["realized"], "20.0000")
        self.assertEqual((r["trades"], r["wins"], r["open_positions"]), (0, 0, 1))
        self.assertIsNone(r["win_rate"])
        # the close reports the cumulative realized PnL of the position: 35, not 20 + 35
        state.apply(closed(RUN1 + 20, "35"), now=NOW)
        r = row(state.pnl_table(NOW), SID)
        self.assertEqual(r["currencies"]["USDT"]["realized"], "35.0000")
        self.assertEqual((r["trades"], r["wins"], r["open_positions"]), (1, 1, 0))
        self.assertEqual(r["win_rate"], 1.0)

    def test_a_close_without_a_reported_pnl_uses_the_last_known_realized(self) -> None:
        state = self.state()
        state.apply(pos("PositionOpened", RUN1 + 10), now=NOW)
        state.apply(pos("PositionChanged", RUN1 + 15, realized_pnl=money("-8")), now=NOW)
        state.apply(pos("PositionClosed", RUN1 + 20, side="FLAT"), now=NOW)
        r = row(state.pnl_table(NOW), SID)
        self.assertEqual(r["currencies"]["USDT"]["realized"], "-8.0000")
        self.assertEqual((r["trades"], r["losses"]), (1, 1))

    def test_unrealized_pnl_is_the_positions_tables_own_figure(self) -> None:
        state = self.state()
        state.apply(pos("PositionOpened", RUN1 + 10), now=NOW)
        state.apply(mark(INST, "71110", RUN1 + 11), now=NOW)
        view = state.snapshot(NOW)["positions"][0]["unrealized_pnl"]
        r = row(state.pnl_table(NOW), SID)
        self.assertEqual(r["currencies"]["USDT"]["unrealized"], view["amount"])
        self.assertEqual(r["currencies"]["USDT"]["unrealized"], "55.5000")
        self.assertEqual(r["currencies"]["USDT"]["total"], "55.5000")
        state.apply(mark(INST, "69000", RUN1 + 12), now=NOW)  # follows the market
        self.assertEqual(
            row(state.pnl_table(NOW), SID)["currencies"]["USDT"]["unrealized"], "-50.0000"
        )

    def test_a_position_without_a_price_is_counted_as_unpriced(self) -> None:
        state = self.state()
        state.apply(pos("PositionOpened", RUN1 + 10), now=NOW)
        r = row(state.pnl_table(NOW), SID)
        self.assertEqual((r["open_positions"], r["unpriced_positions"]), (1, 1))
        self.assertEqual(r["currencies"], {})

    def test_a_break_even_trade_is_a_trade_but_not_a_win(self) -> None:
        stats = new_stats()
        add_close(stats, money("0"))
        add_close(stats, money("5"))
        add_close(stats, None)
        self.assertEqual((stats["trades"], stats["wins"], stats["losses"]), (3, 1, 0))
        self.assertEqual(win_rate(stats["wins"], stats["trades"]), 0.3333)
        self.assertIsNone(win_rate(0, 0))

    def test_a_repeated_close_event_is_counted_once(self) -> None:
        state = self.state()
        state.apply(pos("PositionOpened", RUN1 + 10), now=NOW)
        event = closed(RUN1 + 20, "10")
        del event["event_id"]  # no id from the node: the position id and event time identify it
        state.apply(event, now=NOW)
        state.apply(dict(event), now=NOW)
        self.assertEqual(row(state.pnl_table(NOW), SID)["trades"], 1)

    def test_cache_snapshots_do_not_count_as_trades_or_fills(self) -> None:
        state = self.state()
        state.apply(pos("PositionOpened", RUN1 + 10), now=NOW, source="cache")
        state.apply(fills(1, RUN1 + 10), now=NOW, source="cache")
        r = row(state.pnl_table(NOW), SID)
        self.assertEqual((r["fills"], r["trades"], r["open_positions"]), (0, 0, 1))

    def test_the_single_engine_strategy_maps_to_its_one_deployment(self) -> None:
        state = self.state()
        state.set_strategy_labels(
            {"GraphStrategy-001": {"name": "EMA", "version": 3, "deployment_id": "depS"}}, EPOCH1
        )
        self.trade(state, 1, RUN1 + 10, "12", sid="GraphStrategy-000")  # numbered 000, not 001
        table = state.pnl_table(NOW)
        self.assertEqual([r["strategy_id"] for r in table["strategies"]], ["GraphStrategy-000"])
        (dep,) = table["deployments"]
        self.assertEqual(
            (dep["deployment_id"], dep["name"], dep["version"], dep["instances"]),
            ("depS", "EMA", 3, ["GraphStrategy-000"]),
        )
        self.assertEqual(table["strategies"][0]["deployment_id"], "depS")

    def test_multi_engine_instances_roll_up_to_their_deployment(self) -> None:
        state = self.state()
        state.set_strategy_labels(MULTI, EPOCH1)
        self.trade(state, 1, RUN1 + 10, "10", sid="GraphStrategy-a1")
        self.trade(state, 2, RUN1 + 20, "-4", sid="GraphStrategy-a2")
        self.trade(state, 3, RUN1 + 30, "7", sid="GraphStrategy-b1")
        table = state.pnl_table(NOW)
        deps = {d["deployment_id"]: d for d in table["deployments"]}
        self.assertEqual(set(deps), {"dep1", "dep2"})
        self.assertEqual(deps["dep1"]["instances"], ["GraphStrategy-a1", "GraphStrategy-a2"])
        self.assertEqual(deps["dep1"]["currencies"]["USDT"]["realized"], "6.0000")
        self.assertEqual((deps["dep1"]["trades"], deps["dep1"]["wins"]), (2, 1))
        self.assertEqual(deps["dep1"]["win_rate"], 0.5)
        self.assertEqual(deps["dep2"]["currencies"]["USDT"]["realized"], "7.0000")
        self.assertEqual(deps["dep1"]["name"], "SOL Momentum")
        self.assertEqual(
            sorted(deps["dep1"]["instrument_ids"]), sorted(["SOLUSDT-LINEAR.BYBIT", ETH])
        )

    def test_the_combined_row_adds_everything_up(self) -> None:
        state = self.state()
        state.set_strategy_labels(MULTI, EPOCH1)
        self.trade(state, 1, RUN1 + 10, "10", sid="GraphStrategy-a1")
        self.trade(state, 2, RUN1 + 20, "-4", sid="GraphStrategy-a2")
        self.trade(state, 3, RUN1 + 30, "7", sid="GraphStrategy-b1")
        state.apply(pos("PositionOpened", RUN1 + 40, "GraphStrategy-b1", INST), now=NOW)
        state.apply(mark(INST, "71110", RUN1 + 41), now=NOW)
        c = state.pnl_table(NOW)["combined"]
        self.assertEqual(c["currencies"]["USDT"]["realized"], "13.0000")
        self.assertEqual(c["currencies"]["USDT"]["unrealized"], "55.5000")
        self.assertEqual(c["currencies"]["USDT"]["total"], "68.5000")
        self.assertEqual(
            (c["trades"], c["wins"], c["losses"], c["fills"], c["open_positions"]),
            (3, 2, 1, 6, 1),
        )
        self.assertEqual(c["win_rate"], 0.6667)

    def test_listed_strategies_without_activity_show_zero_rows_and_events_without_an_id(
        self,
    ) -> None:
        state = self.state()
        state.set_strategy_labels(MULTI, EPOCH1)
        state.apply(pos("PositionOpened", RUN1 + 10, None, INST), now=NOW)  # type: ignore[arg-type]
        table = state.pnl_table(NOW)
        ids = [r["strategy_id"] for r in table["strategies"]]
        self.assertEqual(ids, sorted([*MULTI, UNATTRIBUTED]))
        idle = row(table, "GraphStrategy-a1")
        self.assertEqual((idle["fills"], idle["trades"], idle["open_positions"]), (0, 0, 0))
        self.assertEqual(idle["name"], "SOL Momentum")

    def test_strategies_beyond_the_cap_fold_into_other(self) -> None:
        state = self.state()
        for i in range(MAX_STRATEGIES + 3):
            state.apply(fills(i, RUN1 + 10 + i, f"GraphStrategy-{i:03d}"), now=NOW)
        table = state.pnl_table(NOW)
        self.assertEqual(len(table["strategies"]), MAX_STRATEGIES + 1)
        self.assertEqual(row(table, OTHER)["fills"], 3)
        self.assertTrue(table["truncated"])

    def test_a_node_restart_forgets_the_figures(self) -> None:
        state = self.state()
        self.trade(state, 1, RUN1 + 10, "10")
        generation = state.pnl.generation
        state.set_node_info("demo", True, EPOCH2, now=NOW + 5)
        table = state.pnl_table(NOW + 5)
        self.assertEqual(table["strategies"], [])
        self.assertEqual(table["combined"]["trades"], 0)
        self.assertGreater(table["generation"], generation)

    def test_a_redeploy_under_the_same_id_keeps_each_deployments_figures(self) -> None:
        state = self.state(
            "testnet", paper=False
        )  # a real mode: a redeploy does not reset the book
        sid = "GraphStrategy-001"
        a = {"name": "BTC Breakout", "version": 1, "deployment_id": "dep-A"}
        b = {"name": "SOL Momentum", "version": 2, "deployment_id": "dep-B"}
        state.set_strategy_labels({sid: a}, "testnet")
        state.apply(pos("PositionOpened", RUN1 + 10, sid), now=NOW)
        state.apply(closed(RUN1 + 11, "50", sid), now=NOW)
        state.set_strategy_labels({sid: b}, "testnet")  # the node restarted with another deployment
        state.apply(pos("PositionOpened", RUN1 + 20, sid), now=NOW)
        state.apply(closed(RUN1 + 21, "-10", sid), now=NOW)
        table = state.pnl_table(NOW)
        rows = {r["deployment_id"]: r for r in table["strategies"]}
        self.assertEqual(set(rows), {"dep-A", "dep-B"})
        self.assertEqual((rows["dep-A"]["name"], rows["dep-A"]["trades"]), ("BTC Breakout", 1))
        self.assertEqual(rows["dep-A"]["currencies"]["USDT"]["realized"], "50.0000")
        self.assertEqual((rows["dep-B"]["name"], rows["dep-B"]["trades"]), ("SOL Momentum", 1))
        self.assertEqual(rows["dep-B"]["currencies"]["USDT"]["realized"], "-10.0000")
        self.assertEqual({r["strategy_id"] for r in table["strategies"]}, {sid})
        self.assertEqual(len({r["key"] for r in table["strategies"]}), 2)
        self.assertEqual(len(table["deployments"]), 2)
        self.assertEqual(table["combined"]["currencies"]["USDT"]["realized"], "40.0000")

    def test_a_label_that_disappears_does_not_start_a_new_segment(self) -> None:
        state = self.state("testnet", paper=False)
        sid = "GraphStrategy-001"
        label = {"name": "EMA", "version": 1, "deployment_id": "dep-A"}
        state.set_strategy_labels({sid: label}, "testnet")
        self.trade(state, 1, RUN1 + 10, "5", sid=sid)
        state.set_strategy_labels({}, "testnet")  # status lag during a node restart
        self.trade(state, 2, RUN1 + 30, "7", sid=sid)
        (r,) = state.pnl_table(NOW)["strategies"]
        self.assertEqual((r["deployment_id"], r["trades"]), ("dep-A", 2))

    def test_the_first_label_of_an_unlabelled_segment_is_adopted(self) -> None:
        state = self.state("testnet", paper=False)
        sid = "GraphStrategy-001"
        self.trade(state, 1, RUN1 + 10, "5", sid=sid)  # before the first status poll
        label = {"name": "EMA", "version": 1, "deployment_id": "dep-A"}
        state.set_strategy_labels({sid: label}, "testnet")
        self.trade(state, 2, RUN1 + 30, "7", sid=sid)
        (r,) = state.pnl_table(NOW)["strategies"]
        self.assertEqual((r["key"], r["trades"]), (f"{sid}@dep-A", 2))

    def test_real_modes_are_live_only_and_say_so(self) -> None:
        state = self.state("testnet", paper=False)
        self.trade(state, 1, RUN1 + 10, "10")
        table = state.pnl_table(NOW)
        self.assertEqual(table["scope"], "since_monitor_start")
        self.assertFalse(table["paper"])
        self.assertEqual(table["combined"]["trades"], 1)
        paper = self.state()
        self.assertEqual(paper.pnl_table(NOW)["scope"], "session")


class TestCurves(unittest.TestCase):
    def state(self) -> DashboardState:
        state = DashboardState(environment="demo")
        state.set_node_info("demo", True, EPOCH1, now=NOW)
        state.apply(account(RUN1 + 5), now=NOW)
        return state

    def open_long(self, state: DashboardState, sid: str = SID, inst: str = INST) -> None:
        state.apply(fills(1, RUN1 + 10, sid, inst), now=NOW)
        state.apply(pos("PositionOpened", RUN1 + 10, sid, inst), now=NOW)

    def test_a_curve_starts_at_zero_and_follows_realized_plus_unrealized(self) -> None:
        state = self.state()
        self.open_long(state)
        state.apply(mark(INST, "71110", RUN1 + 20), now=NOW)
        self.assertTrue(psample(state, NOW + 10))
        curve = state.pnl.curves[SID].series()
        self.assertEqual(curve, [[NOW, 0.0], [NOW + 10, 55.5]])
        state.apply(mark(INST, "69000", RUN1 + 30), now=NOW + 10)
        self.assertTrue(psample(state, NOW + 20))
        self.assertEqual(state.pnl.curves[SID].series()[-1], [NOW + 20, -50.0])
        # the strategy closes at a loss of 50: realized replaces unrealized, the total is the same
        state.apply(closed(RUN1 + 31, "-50"), now=NOW + 21)
        # a fill/close samples at once; the total is unchanged by the close itself
        self.assertTrue(psample(state, NOW + 30))
        self.assertEqual(state.pnl.curves[SID].series()[-1][1], -50.0)

    def test_samples_follow_the_equity_cadence_and_the_heartbeat(self) -> None:
        state = self.state()
        self.open_long(state)
        state.apply(mark(INST, "71110", RUN1 + 20), now=NOW)
        self.assertTrue(psample(state, NOW + 10))
        self.assertFalse(psample(state, NOW + 12))  # inside the 5 s interval
        state.apply(mark(INST, "71200", RUN1 + 21), now=NOW + 12)
        self.assertTrue(psample(state, NOW + 16))  # changed, interval passed
        self.assertFalse(psample(state, NOW + 30))  # flat: nothing
        self.assertTrue(psample(state, NOW + 16 + HEARTBEAT_INTERVAL_S))  # heartbeat

    def test_only_strategies_with_activity_get_a_curve(self) -> None:
        state = self.state()
        state.set_strategy_labels(MULTI, EPOCH1)
        self.open_long(state, "GraphStrategy-a1")
        psample(state, NOW + 10)
        self.assertEqual(sorted(state.pnl.curves), ["GraphStrategy-a1@dep1"])

    def test_nothing_is_sampled_right_after_an_event_and_a_fill_samples_soon_after(self) -> None:
        state = self.state()
        self.open_long(state)
        self.assertFalse(state.sample_strategy_pnl(NOW + 0.5))  # settle: 1 s after the last event
        self.assertTrue(state.sample_strategy_pnl(NOW + 1.5))
        state.apply(fills(2, RUN1 + 11), now=NOW + 2)
        self.assertFalse(state.sample_strategy_pnl(NOW + 2.2))
        self.assertTrue(state.sample_strategy_pnl(NOW + 3.5))  # the pending force, after the settle

    def test_a_curve_is_capped_by_thinning_and_keeps_the_newest_point(self) -> None:
        curve = PnlCurve(max_points=100)
        for i in range(500):
            curve.add(1000.0 + i * 5, D(i))
        self.assertLessEqual(len(curve.points), 100)
        self.assertTrue(curve.thinned)
        self.assertEqual(curve.points[-1][1], 499.0)
        self.assertEqual(curve.points[0][1], 0.0)
        self.assertGreater(curve.interval_s, 5.0)

    def test_older_samples_are_ignored(self) -> None:
        curve = PnlCurve()
        curve.add(100.0, D(1))
        self.assertIsNone(curve.add(99.0, D(2)))
        self.assertIsNone(curve.add(100.0, D(2)))

    def test_at_most_max_series_strategies_get_a_curve(self) -> None:
        state = self.state()
        for i in range(MAX_SERIES + 4):
            self.open_long(state, f"GraphStrategy-{i:03d}", f"C{i:03d}USDT-LINEAR.BYBIT")
        psample(state, NOW + 10)
        self.assertEqual(len(state.pnl.curves), MAX_SERIES)

    def test_snapshot_is_light_and_updates_carry_new_points_and_a_throttled_table(self) -> None:
        state = self.state()
        self.open_long(state)
        state.apply(mark(INST, "71110", RUN1 + 20), now=NOW)
        snap = state.snapshot(NOW)["strategy_pnl"]
        self.assertEqual(snap["series"], [])
        self.assertEqual(snap["deployments"], [])  # the web groups the rows itself
        self.assertNotIn("points", str(sorted(snap)))
        self.assertEqual(snap["combined"]["currencies"]["USDT"]["unrealized"], "55.5000")
        first = state.flush(NOW + 1)
        assert first is not None
        self.assertEqual(len(first["strategy_pnl"]["strategies"]), 1)
        # a new price a moment later: the table is withheld (2 s), no curve point yet
        state.apply(mark(INST, "71200", RUN1 + 21), now=NOW + 1.2)
        second = state.flush(NOW + 1.5)
        assert second is not None
        self.assertNotIn("strategy_pnl", second)
        # a sample: the new points travel at once; the table follows once 2 s have passed
        psample(state, NOW + 10)
        third = state.flush(NOW + 10)
        assert third is not None
        block = third["strategy_pnl"]
        self.assertEqual([p[1] for p in block["new_points"][SID]], [0.0, 60.0])
        self.assertEqual(block["strategies"][0]["currencies"]["USDT"]["unrealized"], "60.0000")
        state.apply(mark(INST, "71300", RUN1 + 22), now=NOW + 10.5)
        fourth = state.flush(NOW + 10.6)
        assert fourth is not None
        self.assertNotIn("strategy_pnl", fourth)
        self.assertIsNone(state.flush(NOW + 20))  # nothing changed at all

    def test_the_series_view_returns_known_curves_and_names_the_unknown(self) -> None:
        state = self.state()
        self.open_long(state)
        psample(state, NOW + 10)
        view = state.pnl_series([SID, "GraphStrategy-nope"])
        self.assertEqual(list(view["series"]), [SID])
        self.assertEqual(view["unknown"], ["GraphStrategy-nope"])
        self.assertEqual(view["currency"], "USDT")
        self.assertEqual(sorted(state.pnl_series()["series"]), [SID])

    def test_a_restart_of_the_node_clears_the_curves_and_bumps_the_generation(self) -> None:
        state = self.state()
        self.open_long(state)
        psample(state, NOW + 10)
        generation = state.pnl.generation
        state.set_node_info("demo", True, EPOCH2, now=NOW + 20)
        self.assertEqual(state.pnl.curves, {})
        self.assertEqual(state.pnl_series()["series"], {})
        self.assertGreater(state.pnl.generation, generation)
        self.assertTrue(state.consume_reset())

    def test_segment_keys(self) -> None:
        seg = Segments()
        self.assertEqual(seg.key_for("x", None)[0], "x")
        self.assertEqual(seg.peek("y", {"deployment_id": "d"}), "y@d")
        key, moved = seg.key_for(
            "x", {"name": "N", "deployment_id": "dA"}
        )  # the first id is adopted
        self.assertEqual((key, moved), ("x@dA", ("x", "x@dA")))
        self.assertEqual(seg.key_for("x", None)[0], "x@dA")  # a missing label keeps the segment
        self.assertEqual(seg.key_for("x", {"name": "N", "deployment_id": "dB"})[0], "x@dB")
        self.assertEqual(
            seg.key_for("x", {"deployment_id": "dA"})[0], "x@dA"
        )  # switching back reuses it


class TestJournalPnl(unittest.TestCase):
    def paper_rig(self, redis: FakeRedis | None = None) -> Rig:
        rig = Rig(redis or FakeRedis())
        rig.epoch(EPOCH1, RUN1 + 10)
        return rig

    def day(self, rig: Rig, steps: int = 4) -> None:
        rig.feed(
            account(RUN1 + 5),
            fills(1, RUN1 + 12),
            pos("PositionOpened", RUN1 + 12),
        )
        for i in range(steps):
            rig.feed(mark(INST, str(71000 - i * 400), RUN1 + 20 + i))
            psample(rig.state, NOW + 30 * (i + 1))

    def test_a_finished_session_keeps_the_per_strategy_summary_and_curves(self) -> None:
        rig = self.paper_rig()
        rig.state.set_strategy_labels(
            {SID: {"name": "SOL Momentum", "version": 7, "deployment_id": "dep1"}}, EPOCH1
        )
        self.day(rig)
        rig.epoch(EPOCH2, NOW + 500)  # the node restarts: the open position is settled
        rig.flush()
        (summary,) = rig.sessions()
        pnl = summary["strategy_pnl"]
        self.assertEqual(pnl["unrealized_is"], "settled_at_restart")
        (row_,) = pnl["strategies"]
        self.assertEqual(
            (row_["strategy_id"], row_["name"], row_["version"]), (SID, "SOL Momentum", 7)
        )
        self.assertEqual((row_["fills"], row_["trades"]), (1, 0))
        usdt = row_["currencies"]["USDT"]
        self.assertEqual(usdt["fees"], "1.925000")
        self.assertEqual(usdt["realized"], "0.0000")
        # settled against the last mark (69800 after the fourth step): (69800 - 70000) * 0.05
        self.assertEqual(usdt["unrealized"], "-10.0000")
        self.assertEqual(usdt["total"], "-10.0000")
        self.assertEqual(pnl["combined"]["currencies"]["USDT"]["total"], "-10.0000")
        self.assertEqual(pnl["deployments"][0]["deployment_id"], "dep1")
        self.assertNotIn("strategy_stats", summary)
        detail = rig.run(rig.store.get_session(rig.redis, summary["sid"]))
        doc = detail["strategy_pnl_series"]
        self.assertEqual(doc["currency"], "USDT")
        points = doc["series"][f"{SID}@dep1"]
        self.assertEqual(len(points), 5)  # the zero start + four samples
        self.assertEqual(points[0][1], 0.0)
        self.assertEqual(points[-1][1], -10.0)
        self.assertTrue(all(len(p) == 2 for p in points))

    def test_realized_trades_and_the_open_remainder_are_summed_at_the_end(self) -> None:
        rig = self.paper_rig()
        rig.feed(
            account(RUN1 + 5),
            fills(1, RUN1 + 12),
            pos("PositionOpened", RUN1 + 12),
            closed(RUN1 + 14, "30"),
            fills(2, RUN1 + 15),
            pos("PositionOpened", RUN1 + 15),
            pos("PositionChanged", RUN1 + 16, realized_pnl=money("5")),
            mark(INST, "71110", RUN1 + 17),
        )
        rig.epoch(EPOCH2, NOW + 500)
        rig.flush()
        (summary,) = rig.sessions()
        (row_,) = summary["strategy_pnl"]["strategies"]
        usdt = row_["currencies"]["USDT"]
        self.assertEqual(usdt["realized"], "35.0000")  # 30 closed + 5 partial of the open position
        self.assertEqual(usdt["unrealized"], "55.5000")
        self.assertEqual((row_["trades"], row_["wins"], row_["win_rate"]), (1, 1, 1.0))

    def test_a_same_slot_replacement_inside_one_session_gives_two_rows_and_two_curves(self) -> None:
        rig = self.paper_rig()
        sid = "GraphStrategy-a1"
        d1 = {"name": "SOL Momentum", "version": 7, "deployment_id": "dep1", "instrument_id": INST}
        d2 = {"name": "SOL Trend", "version": 1, "deployment_id": "dep2", "instrument_id": INST}
        rig.state.set_strategy_labels({sid: d1}, EPOCH1)
        rig.feed(account(RUN1 + 5), fills(1, RUN1 + 12, sid), pos("PositionOpened", RUN1 + 12, sid))
        rig.feed(closed(RUN1 + 14, "50", sid))
        psample(rig.state, NOW + 30)
        rig.state.set_strategy_labels({sid: d2}, EPOCH1)  # the deployment on that coin was replaced
        rig.feed(fills(2, RUN1 + 40, sid), pos("PositionOpened", RUN1 + 40, sid))
        rig.feed(closed(RUN1 + 44, "-10", sid))
        psample(rig.state, NOW + 90)
        table = rig.state.pnl_table(NOW + 90)
        live = {r["deployment_id"]: r for r in table["strategies"]}
        # Patch D53: the replaced deployment leaves the live table (it is in the ledger); the session
        # total still holds both
        self.assertEqual(sorted(live), ["dep2"])
        self.assertEqual(live["dep2"]["currencies"]["USDT"]["realized"], "-10.0000")
        self.assertEqual(table["session"]["currencies"]["USDT"]["realized"], "40.0000")
        self.assertEqual(sorted(rig.state.pnl.curves), [f"{sid}@dep1", f"{sid}@dep2"])
        rig.epoch(EPOCH2, NOW + 500)
        rig.flush()
        (summary,) = rig.sessions()
        rows = {r["deployment_id"]: r for r in summary["strategy_pnl"]["strategies"]}
        self.assertEqual((rows["dep1"]["name"], rows["dep1"]["trades"]), ("SOL Momentum", 1))
        self.assertEqual((rows["dep2"]["name"], rows["dep2"]["trades"]), ("SOL Trend", 1))
        self.assertEqual(rows["dep2"]["currencies"]["USDT"]["realized"], "-10.0000")
        self.assertEqual(len(summary["strategy_pnl"]["deployments"]), 2)
        detail = rig.run(rig.store.get_session(rig.redis, summary["sid"]))
        stored = sorted(detail["strategy_pnl_series"]["series"])
        self.assertEqual(stored, [f"{sid}@dep1", f"{sid}@dep2"])
        self.assertNotIn("strategy_segs", summary)

    def trades(self, rig: Rig, count: int) -> None:
        rig.feed(account(RUN1 + 5))
        for n in range(1, count + 1):
            ts = RUN1 + 10 * n
            rig.feed(fills(n, ts), pos("PositionOpened", ts), closed(ts + 1, "100"))

    def test_after_a_dashboard_restart_the_live_figures_do_not_fall_back_to_the_replay(
        self,
    ) -> None:
        redis = FakeRedis()
        rig = self.paper_rig(redis)
        self.trades(rig, 3)
        first = row(rig.state.pnl_table(NOW), SID)
        self.assertEqual(first["currencies"]["USDT"]["realized"], "300.0000")
        rig.flush()
        again = Rig(redis)
        again.epoch(EPOCH1, NOW + 100)
        # the node's stream replay only holds the last trade
        again.feed(
            account(RUN1 + 5),
            fills(3, RUN1 + 30),
            pos("PositionOpened", RUN1 + 30),
            closed(RUN1 + 31, "100"),
            now=NOW + 100,
        )
        self.assertEqual(again.state.pnl.stats[SID]["trades"], 1)  # this process's own book saw one
        live = row(again.state.pnl_table(NOW + 100), SID)
        self.assertEqual(live["currencies"]["USDT"]["realized"], "300.0000")
        self.assertEqual((live["trades"], live["wins"], live["fills"]), (3, 3, 3))
        self.assertEqual(again.state.pnl_table(NOW + 100)["combined"]["trades"], 3)
        self.assertTrue(psample(again.state, NOW + 200))
        self.assertEqual(again.state.pnl.curves[SID].points[-1][1], 300.0)  # no fake drop to 100

    def test_replaying_every_event_does_not_count_twice(self) -> None:
        redis = FakeRedis()
        rig = self.paper_rig(redis)
        self.trades(rig, 2)
        rig.flush()
        again = Rig(redis)
        again.epoch(EPOCH1, NOW + 100)
        self.trades(again, 2)  # the whole stream is replayed
        live = row(again.state.pnl_table(NOW + 100), SID)
        self.assertEqual((live["trades"], live["fills"]), (2, 2))
        self.assertEqual(live["currencies"]["USDT"]["realized"], "200.0000")

    def test_real_modes_still_use_the_live_book(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch("testnet", NOW, paper=False)
        self.trades(rig, 2)
        self.assertEqual(row(rig.state.pnl_table(NOW), SID)["trades"], 2)
        self.assertIsNone(rig.journal.live_pnl())

    def test_events_the_journal_holds_are_not_counted_live(self) -> None:
        rig = self.paper_rig()
        rig.state.set_node_info("demo", True, EPOCH1, now=NOW + 5, child_started_at=RUN1 + 100)
        rig.feed(
            account(RUN1 + 5),
            fills(1, RUN1 + 120),
            pos("PositionOpened", RUN1 + 120),
            closed(RUN1 + 121, "100"),
        )  # taken after the new node process started: the next run's trade
        self.assertEqual(rig.state.pnl_table(NOW + 30)["combined"]["trades"], 0)

    def test_no_curve_point_at_or_after_the_seal_enters_the_ending_session(self) -> None:
        rig = self.paper_rig()
        self.day(rig, steps=2)
        rig.state.set_node_info("demo", True, EPOCH1, now=NOW + 100, child_started_at=NOW + 45)
        rig.feed(mark(INST, "72000", RUN1 + 90), now=NOW + 100)
        psample(rig.state, NOW + 120)  # taken by the new node process: not this session's
        rig.epoch(EPOCH2, NOW + 130)
        rig.flush()
        (summary,) = rig.sessions()
        detail = rig.run(rig.store.get_session(rig.redis, summary["sid"]))
        times = [p[0] for p in detail["strategy_pnl_series"]["series"][SID]]
        self.assertEqual(times, [NOW, NOW + 30])  # the +60 sample was pending at the seal
        self.assertEqual(summary["strategy_pnl"]["strategies"][0]["fills"], 1)

    def test_a_dashboard_restart_continues_the_curves_and_does_not_double_count(self) -> None:
        redis = FakeRedis()
        rig = self.paper_rig(redis)
        self.day(rig, steps=3)
        rig.flush()
        stored = rig.current()
        assert stored is not None
        self.assertEqual(stored["strategy_stats"][SID]["fills"], 1)
        again = Rig(redis)
        again.epoch(EPOCH1, NOW + 100)
        self.assertTrue(again.state.restore_strategy_pnl())
        self.assertFalse(again.state.restore_strategy_pnl())  # only once
        self.assertTrue(again.state.consume_reset())  # clients reload
        restored = again.state.pnl.curves[SID].series()
        self.assertEqual(restored[0][1], 0.0)
        self.assertGreaterEqual(len(restored), 2)
        # the node's stream is replayed: the same events change nothing in the journal
        again.feed(
            account(RUN1 + 5),
            fills(1, RUN1 + 12),
            pos("PositionOpened", RUN1 + 12),
            mark(INST, "70000", RUN1 + 30),
            now=NOW + 100,
        )
        psample(again.state, NOW + 130)
        self.assertGreater(len(again.state.pnl.curves[SID].points), len(restored))
        again.epoch(EPOCH2, NOW + 600)
        again.flush()
        (summary,) = again.sessions()
        row_ = summary["strategy_pnl"]["strategies"][0]
        self.assertEqual(row_["fills"], 1)
        self.assertEqual(row_["currencies"]["USDT"]["fees"], "1.925000")

    def test_the_stored_curve_is_capped_and_a_session_holds_at_most_max_series(self) -> None:
        rig = self.paper_rig()
        cur = rig.journal.current
        assert cur is not None
        for i in range(MAX_PNL_POINTS + 50):
            rig.journal._store_pnl_point(cur, SID, [RUN1 + 100 + i * 10.0, float(i)], "USDT")
        self.assertLessEqual(len(cur.pnl[SID]), MAX_PNL_POINTS)
        self.assertEqual(cur.pnl[SID][-1][1], float(MAX_PNL_POINTS + 49))
        for i in range(MAX_PNL_SERIES + 5):
            rig.journal._store_pnl_point(cur, f"S{i}", [RUN1 + 100.0, 1.0], "USDT")
        self.assertEqual(len(cur.pnl), MAX_PNL_SERIES)

    def test_real_modes_store_nothing(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch("testnet", NOW, paper=False)
        rig.feed(account(RUN1 + 5), fills(1, RUN1 + 12), pos("PositionOpened", RUN1 + 12))
        rig.feed(mark(INST, "71000", RUN1 + 20))
        self.assertTrue(psample(rig.state, NOW + 30))
        rig.flush()
        self.assertEqual(rig.redis.keys(), [])
        table = rig.state.pnl_table(NOW + 30)
        self.assertEqual(table["scope"], "since_monitor_start")
        self.assertEqual(table["series"], [SID])

    def test_a_session_without_trading_is_discarded_with_its_curves(self) -> None:
        rig = self.paper_rig()
        cur = rig.journal.current
        assert cur is not None
        rig.journal._store_pnl_point(cur, SID, [RUN1 + 100.0, 1.0], "USDT")
        rig.journal._queue_pnl(cur)
        rig.flush()
        self.assertTrue(any(k.startswith(f"{KEY}spnl:") for k in rig.redis.kv))
        rig.epoch(EPOCH2, NOW + 500)
        rig.flush()
        self.assertFalse(any(k.startswith(f"{KEY}spnl:") for k in rig.redis.kv))

    def test_retention_drops_the_curves_of_dropped_sessions(self) -> None:
        redis = FakeRedis()
        rig = Rig(redis, max_sessions=1)
        t = NOW
        for n, epoch in enumerate((EPOCH1, EPOCH2, f"demo:pe-aaaa-bbbb:{RUN1 + 2000}")):
            rig.epoch(epoch, t + n * 1000, child=None)
            run = int(epoch.rsplit(":", 1)[1])
            rig.feed(
                account(run + 5),
                fills(10 + n, run + 12),
                pos("PositionOpened", run + 12),
                now=t + n * 1000,
            )
            psample(rig.state, t + n * 1000 + 30)
            psample(rig.state, t + n * 1000 + 60)
        rig.epoch("demo:pe-aaaa-bbbb:99999999999", t + 5000)
        rig.flush()
        spnl = [k for k in redis.kv if k.startswith(f"{KEY}spnl:")]
        metas = [k for k in redis.kv if k.startswith(f"{KEY}meta:")]
        self.assertLessEqual(len(spnl), len(metas) + 1)
        self.assertLessEqual(len(metas), 1)

    def test_the_only_new_writes_are_below_the_journal_namespace(self) -> None:
        rig = self.paper_rig()
        self.day(rig)
        rig.epoch(EPOCH2, NOW + 500)
        rig.flush()
        self.assertTrue(all(k.startswith(f"{TRADER}:dashboard:") for k in rig.redis.keys()))
        self.assertTrue(any(":spnl:" in k for k in rig.redis.keys()))


@unittest.skipUnless(HAVE_FASTAPI, "needs the dashboard's dependencies (run in the image)")
class TestEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        from dashboard.app import create_app

        self.app = create_app(load_config({}), start_consumer=False, journal_client=FakeRedis())
        self.state: DashboardState = self.app.state.dashboard
        self.state.set_node_info("demo", True, EPOCH1, now=NOW)
        self.state.set_strategy_labels(MULTI, EPOCH1)
        self.state.apply(account(RUN1 + 5), now=NOW)
        self.state.apply(fills(1, RUN1 + 10, "GraphStrategy-a1"), now=NOW)
        self.state.apply(pos("PositionOpened", RUN1 + 10, "GraphStrategy-a1"), now=NOW)
        self.state.apply(mark(INST, "71110", RUN1 + 20), now=NOW)
        psample(self.state, NOW + 10)

    def get(self, path: str, query: str = "", host: str = "localhost") -> tuple[int, Any]:
        return asyncio.run(asgi_get(self.app, path, query, host))

    def test_the_table_endpoint_shape(self) -> None:
        status, body = self.get("/api/strategies/pnl")
        self.assertEqual(status, 200)
        for key in ("generation", "paper", "scope", "since", "currency", "strategies"):
            self.assertIn(key, body)
        for key in ("deployments", "combined", "series", "truncated", "server_time"):
            self.assertIn(key, body)
        self.assertEqual(body["scope"], "session")
        self.assertEqual(body["currency"], "USDT")
        self.assertEqual(
            [r["strategy_id"] for r in body["strategies"]],
            ["GraphStrategy-a1", "GraphStrategy-a2", "GraphStrategy-b1"],
        )
        a1 = body["strategies"][0]
        self.assertEqual(a1["currencies"]["USDT"]["unrealized"], "55.5000")
        self.assertEqual(a1["deployment_id"], "dep1")
        self.assertEqual(body["combined"]["currencies"]["USDT"]["total"], "55.5000")
        self.assertEqual(body["series"], ["GraphStrategy-a1@dep1"])
        deps = {
            d["deployment_id"]: d for d in body["deployments"]
        }  # the endpoint rolls the instances up
        self.assertEqual(deps["dep1"]["instances"], ["GraphStrategy-a1", "GraphStrategy-a2"])
        self.assertEqual(deps["dep1"]["currencies"]["USDT"]["total"], "55.5000")
        self.assertEqual(deps["dep2"]["trades"], 0)

    def test_the_series_endpoint_shape_and_validation(self) -> None:
        status, body = self.get(
            "/api/strategies/pnl/series", "ids=GraphStrategy-a1@dep1,GraphStrategy-x"
        )
        self.assertEqual(status, 200)
        self.assertEqual(list(body["series"]), ["GraphStrategy-a1@dep1"])
        self.assertEqual(body["series"]["GraphStrategy-a1@dep1"][-1][1], 55.5)
        self.assertEqual(body["unknown"], ["GraphStrategy-x"])
        self.assertEqual(body["currency"], "USDT")
        self.assertTrue(body["paper"])
        self.assertEqual(
            self.get("/api/strategies/pnl/series")[1]["series"].keys(), body["series"].keys()
        )
        self.assertEqual(self.get("/api/strategies/pnl/series", "ids=bad id!")[0], 422)
        too_many = ",".join(f"S{i}" for i in range(MAX_SERIES + 1))
        self.assertEqual(self.get("/api/strategies/pnl/series", f"ids={too_many}")[0], 422)

    def test_get_only_and_the_host_guard(self) -> None:
        routes = {
            r.path: sorted(r.methods or ())
            for r in self.app.routes  # type: ignore[attr-defined]
            if r.path.startswith("/api/strategies")
        }
        self.assertEqual(
            routes,
            {"/api/strategies/pnl": ["GET"], "/api/strategies/pnl/series": ["GET"]},
        )
        for path in ("/api/strategies/pnl", "/api/strategies/pnl/series"):
            self.assertEqual(self.get(path, host="evil.example")[0], 400)

    def test_state_endpoint_carries_the_light_summary(self) -> None:
        status, body = self.get("/api/state")
        self.assertEqual(status, 200)
        block = body["strategy_pnl"]
        self.assertIn("combined", block)
        self.assertNotIn("points", block)
        self.assertEqual(block["series"], ["GraphStrategy-a1@dep1"])  # names only, no points


if __name__ == "__main__":
    unittest.main()
