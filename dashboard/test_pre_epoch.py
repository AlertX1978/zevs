"""
Host-side tests for Patch D72: state of an earlier trading epoch is never shown as current.

The case: the computer restarts, the node (paper) and the dashboard start again together,
the Redis streams still hold the order and position events of the run before, and the Monitor would show a
position that does not exist. The rule under test: the epoch of a paper run ends with the start time of
the run; an order, position or account event older than that start is the earlier run's and never
becomes current state; a real environment keeps its positions across a node restart, so nothing is
left out there.

No Redis, no network: `World` is the node's streams and the journal's keys in memory.

Run from the repository root: `python -m unittest discover -s dashboard -t . -v`.

"""

from __future__ import annotations

import asyncio
import json
import time
import unittest
from decimal import Decimal
from typing import Any

from dashboard.config import load_config
from dashboard.consumer import StreamConsumer
from dashboard.journal import PaperJournal
from dashboard.state import (
    DIFFER_GRACE_S,
    MONITOR_NOTE,
    UNKNOWN_START_NOTE,
    DashboardState,
)
from dashboard.test_journal import (
    EPOCH1,
    INST,
    NOW,
    PID,
    RUN1,
    TRADER,
    FakeRedis,
    Rig,
    account,
    fill,
    mark,
    ns,
    order,
    position,
)
from dashboard.test_stream_limit import PREFIX, FakeStreams, Trade, quote, wire
from dashboard.test_telemetry import parsed as telemetry_messages

RUN2 = RUN1 + 1000  # the node's new run (a restart): its epoch ends with this time
EPOCH2 = f"demo:pe-aaaa-bbbb:{RUN2}"
EPOCH3 = f"demo:pe-aaaa-bbbb:{RUN2 + 1000}"
LATER = RUN2 + 60.0  # "now" of a dashboard that has just started after the restart
XRP = "XRPUSDT-LINEAR.BYBIT"
SID = "GraphStrategy-M4PVD"
XPID = f"{XRP}-{SID}"
STATUS_KEY = f"{TRADER}:platform:node_status"
REPORT_KEY = f"{TRADER}:platform:paper_account"


def old_trade(state: DashboardState, now: float = LATER) -> None:
    """
    The events of the run before: balance, an order, its fill, a position opened (all before RUN2).
    """
    for event in (
        account(RUN1 + 5, "10000"),
        order("Initialized", 1, RUN1 + 99, instrument_id=XRP, strategy_id=SID),
        fill(1, RUN1 + 100),
        position("PositionOpened", RUN1 + 100, position_id=XPID, instrument_id=XRP),
    ):
        state.apply(event, now=now)


def new_run(state: DashboardState, now: float = LATER) -> None:
    """
    The events of the run that began at RUN2: its balance (carried over) and one position opened.
    """
    for event in (
        account(RUN2 + 1, "9871.35"),
        order("Initialized", 2, RUN2 + 20),
        fill(2, RUN2 + 21),
        position("PositionOpened", RUN2 + 21),
    ):
        state.apply(event, now=now)


def node_account(positions: tuple[tuple[str, str], ...] = (), equity: str = "9871.35", **over: Any):
    return {
        "paper": True,
        "epoch": "pe-aaaa-bbbb",
        "positions_known": True,
        "stale": False,
        "currency": "USDT",
        "balance": equity,
        "unrealized": "0",
        "equity": equity,
        "positions": [{"instrument_id": i, "side": s} for i, s in positions],
        **over,
    }


def shown(state: DashboardState) -> dict[str, Any]:
    """
    What the Monitor shows of the trading state, in a form that two states can be compared by.
    """
    return {
        "positions": sorted(state.positions),
        "orders": sorted((o["client_order_id"], o["status"]) for o in state.orders.values()),
        "events": [(e["kind"], e["event"], e["ts"]) for e in state.events],
        "accounts": sorted(
            (a["account_id"], b["total"]) for a in state.accounts.values() for b in a["balances"]
        ),
        "equity": state.current_equity(),
        "history": [r["id"] for r in state.history.newest(50)],
    }


class TestTheRule(unittest.TestCase):
    def started(self, epoch: str = EPOCH2) -> DashboardState:
        state = DashboardState(environment="demo")
        state.set_node_info("demo", True, epoch, now=LATER)
        return state

    def test_events_of_the_run_before_are_not_current_state(self) -> None:
        state = self.started()
        old_trade(state)
        self.assertEqual((state.positions, state.orders, state.accounts), ({}, {}, {}))
        self.assertEqual(len(state.events), 0)
        self.assertIsNone(state.current_equity())
        self.assertEqual(state.pre_epoch_dropped, 4)
        snapshot = state.snapshot(LATER)
        self.assertEqual(
            (snapshot["positions"], snapshot["orders"], snapshot["events"]), ([], [], [])
        )

    def test_what_happened_after_the_start_is_shown(self) -> None:
        state = self.started()
        old_trade(state)
        new_run(state)
        self.assertEqual(list(state.positions), [PID])
        self.assertEqual(state.current_equity(), (Decimal("9871.35"), "USDT"))
        self.assertEqual(state.pre_epoch_dropped, 4)

    def test_an_event_exactly_at_the_start_is_shown_one_nanosecond_before_is_not(self) -> None:
        state = self.started()
        state.apply({**account(0), "ts_event": ns(RUN2) - 1}, now=LATER)
        self.assertEqual(state.accounts, {})
        state.apply({**account(0), "ts_event": ns(RUN2)}, now=LATER)
        self.assertEqual(len(state.accounts), 1)
        state.apply({**position("PositionOpened", 0), "ts_event": ns(RUN2) - 1}, now=LATER)
        self.assertEqual(state.positions, {})
        state.apply({**position("PositionOpened", 0), "ts_event": ns(RUN2)}, now=LATER)
        self.assertIn(PID, state.positions)

    def test_a_position_opened_before_and_closed_after_the_start(self) -> None:
        # cannot happen on a paper node (it discards everything at its start); this is what the rule
        # does: the open is the earlier run's and is left out, the close is this run's event, so it
        # is counted as a closed trade and never creates an open position
        state = self.started()
        state.apply(position("PositionOpened", RUN1 + 100), now=LATER)
        state.apply(
            position("PositionClosed", RUN2 + 5, side="FLAT", quantity="0", avg_px_close="71000"),
            now=LATER,
        )
        self.assertEqual(state.positions, {})
        self.assertEqual([r["ts_closed"] for r in state.history.newest(5)], [RUN2 + 5])
        self.assertEqual(state.pre_epoch_dropped, 1)

    def test_an_event_without_a_time_is_not_taken_for_current(self) -> None:
        state = self.started()
        state.apply({**position("PositionOpened", 0), "ts_event": None}, now=LATER)
        self.assertEqual(state.positions, {})
        # a stream entry carries its own time when the event has none
        state.apply(
            {**position("PositionOpened", 0), "ts_event": None},
            now=LATER,
            seeded=True,
            entry_ms=int((RUN2 + 3) * 1000),
        )
        self.assertIn(PID, state.positions)

    def test_the_cache_snapshot_obeys_the_same_rule(self) -> None:
        state = self.started()
        state.apply(position("CacheReplay", RUN1 + 100), now=LATER, source="cache")
        self.assertEqual(state.positions, {})
        state.apply(position("CacheReplay", RUN2 + 100), now=LATER, source="cache")
        self.assertEqual(list(state.positions), [PID])


class TestEitherOrder(unittest.TestCase):
    def feed_all(self, state: DashboardState) -> None:
        old_trade(state)
        state.apply(position("PositionOpened", RUN1 + 150, position_id="OLD-2"), now=LATER)
        state.apply(
            position("PositionClosed", RUN1 + 300, position_id="OLD-2", side="FLAT", quantity="0"),
            now=LATER,
        )
        state.apply(mark("71110", RUN2 + 30), now=LATER)
        new_run(state)
        state.apply(
            position("PositionOpened", RUN2 + 40, position_id="NEW-2"), now=LATER, seeded=True
        )
        state.apply(
            position("PositionClosed", RUN2 + 50, position_id="NEW-2", side="FLAT", quantity="0"),
            now=LATER,
        )

    def test_the_status_first_and_the_events_first_give_the_same_state(self) -> None:
        first = DashboardState(environment="demo")
        first.set_node_info("demo", True, EPOCH2, now=LATER)
        self.feed_all(first)
        second = DashboardState(environment="demo")
        self.feed_all(second)  # the events were replayed before the status was read
        self.assertIn(PID, second.positions)
        self.assertIn(XPID, second.positions)  # for now: nothing knows the run yet
        reset = second.set_node_info("demo", True, EPOCH2, now=LATER)
        self.assertFalse(reset)  # sorted out in memory: nothing to read again
        self.assertEqual(shown(second), shown(first))
        self.assertEqual(sorted(second.positions), [PID])
        self.assertEqual(len(first.history.newest(50)), 1)
        self.assertEqual((first.pre_epoch_dropped, second.pre_epoch_dropped), (6, 6))
        # and the later events of the run carry on as usual
        for state in (first, second):
            state.apply(fill(9, RUN2 + 90), now=LATER)
        self.assertEqual(shown(second), shown(first))

    def test_this_runs_telemetry_survives_the_sorting_out(self) -> None:
        messages = telemetry_messages()[:6]

        def feed(state: DashboardState) -> None:
            for message in messages[:3]:
                state.apply({"kind": "telemetry", "msg": message}, now=LATER)
            old_trade(state)
            for message in messages[3:]:
                state.apply({"kind": "telemetry", "msg": message}, now=LATER)
            new_run(state)

        first = DashboardState(environment="demo")
        first.set_node_info("demo", True, EPOCH2, now=LATER)
        feed(first)
        second = DashboardState(environment="demo")
        feed(second)
        second.set_node_info("demo", True, EPOCH2, now=LATER)
        self.assertGreater(
            first.telemetry.summary()["log_entries"] + len(first.telemetry.strategies), 0
        )
        self.assertEqual(second.telemetry.summary(), first.telemetry.summary())
        self.assertEqual(second.telemetry.latest(now=LATER), first.telemetry.latest(now=LATER))

    def test_events_that_are_all_current_cost_nothing(self) -> None:
        state = DashboardState(environment="demo")
        new_run(state)
        before = shown(state)
        self.assertFalse(state.set_node_info("demo", True, EPOCH2, now=LATER))
        self.assertEqual(shown(state), before)

    def test_too_many_events_to_sort_out_are_read_again_by_the_consumer(self) -> None:
        import dashboard.state as module

        state = DashboardState(environment="demo")
        original = module.MAX_UNSCREENED
        module.MAX_UNSCREENED = 2
        try:
            old_trade(state)
            new_run(state)
        finally:
            module.MAX_UNSCREENED = original
        self.assertTrue(state.set_node_info("demo", True, EPOCH2, now=LATER))  # cursors are reset
        self.assertEqual((state.positions, state.accounts), ({}, {}))


class TestNodeRestartWhileRunning(unittest.TestCase):
    def test_a_restart_clears_the_state_as_before_and_the_old_events_stay_out(self) -> None:
        state = DashboardState(environment="demo")
        state.set_node_info("demo", True, EPOCH1, now=RUN1 + 200)
        old_trade(state, now=RUN1 + 200)
        self.assertEqual(list(state.positions), [XPID])
        self.assertTrue(state.set_node_info("demo", True, EPOCH2, now=LATER))
        self.assertEqual((state.positions, state.orders, state.accounts), ({}, {}, {}))
        self.assertEqual(len(state.events), 0)
        self.assertTrue(state.consume_reset())
        state.apply({"kind": "telemetry", "msg": telemetry_messages()[0]}, now=LATER)
        self.assertEqual(state.telemetry.summary()["strategies"], 1)
        state.set_node_info("demo", True, EPOCH3, now=LATER + 5000)  # a real change clears it
        self.assertEqual(state.telemetry.summary()["strategies"], 0)
        state.set_node_info("demo", True, EPOCH2, now=LATER + 6000)
        # the streams are read again from the start: the old events come back, the new ones too
        old_trade(state)
        new_run(state)
        self.assertEqual(list(state.positions), [PID])
        self.assertEqual(state.current_equity(), (Decimal("9871.35"), "USDT"))


class TestRealEnvironments(unittest.TestCase):
    """
    A real account keeps its positions across a node restart: a position opened before it stays open.
    """

    OPENED = RUN1 - 86_400.0 * 3  # three days before

    def real(self, env: str) -> DashboardState:
        state = DashboardState(environment=env)
        state.set_node_info(env, False, env, now=LATER)
        state.apply(account(self.OPENED), now=LATER)
        state.apply(order("Initialized", 1, self.OPENED), now=LATER)
        state.apply(position("PositionOpened", self.OPENED), now=LATER)
        return state

    def test_a_position_opened_before_the_node_restart_stays_open(self) -> None:
        for env in ("testnet", "mainnet"):
            with self.subTest(env=env):
                state = self.real(env)
                self.assertEqual(list(state.positions), [PID])
                self.assertEqual(len(state.accounts), 1)
                # the node restarts: the epoch of a real environment is its name, it does not change
                self.assertFalse(state.set_node_info(env, False, env, now=LATER + 600))
                self.assertEqual(list(state.positions), [PID])
                self.assertEqual(state.pre_epoch_dropped, 0)

    def test_events_replayed_before_the_status_are_kept_too(self) -> None:
        for env in ("testnet", "mainnet"):
            with self.subTest(env=env):
                state = DashboardState(environment=env)
                state.apply(account(self.OPENED), now=LATER)
                state.apply(position("PositionOpened", self.OPENED), now=LATER)
                self.assertFalse(state.set_node_info(env, False, env, now=LATER))
                self.assertEqual(list(state.positions), [PID])
                self.assertEqual(len(state.accounts), 1)
                self.assertNotIn("monitor_note", state.status(LATER))

    def test_the_legacy_demo_epoch_is_a_real_account_too(self) -> None:
        # a demo node with real demo keys publishes the epoch "demo" (no colon) and paper false
        for events_first in (False, True):
            with self.subTest(events_first=events_first):
                state = DashboardState(environment="demo")
                if not events_first:
                    state.set_node_info("demo", False, "demo", now=LATER)
                state.apply(account(self.OPENED), now=LATER)
                state.apply(position("PositionOpened", self.OPENED), now=LATER)
                if events_first:
                    self.assertFalse(state.set_node_info("demo", False, "demo", now=LATER))
                self.assertEqual(list(state.positions), [PID])
                self.assertEqual(state.pre_epoch_dropped, 0)
                state.set_node_account(
                    node_account(), now=LATER
                )  # even a block that says nothing is open
                status = state.status(LATER + 10 * DIFFER_GRACE_S)
                self.assertNotIn("monitor_note", status)
                self.assertEqual(state.current_equity(), (Decimal("10000"), "USDT"))

    def test_the_node_account_is_never_compared_for_a_real_account(self) -> None:
        state = self.real("mainnet")
        state.set_node_account(node_account(), now=LATER)  # says: no positions
        self.assertNotIn("monitor_note", state.status(LATER + 10 * DIFFER_GRACE_S))


class TestUnreadableStart(unittest.TestCase):
    """
    The start of the run cannot be read: nothing can be told apart by time. The safe side is to say
    so and to show the account's own figures; never a silent wrong number.
    """

    BAD = ("demo:pe-aaaa-bbbb:abc", "demo:pe-aaaa-bbbb:0", "demo:pe-aaaa-bbbb:99999999999")

    def test_a_warning_and_the_accounts_own_equity(self) -> None:
        for epoch in self.BAD:
            with self.subTest(epoch=epoch):
                state = DashboardState(environment="demo")
                state.set_node_info("demo", True, epoch, now=LATER)
                old_trade(state)  # cannot be told from the current run: it is applied
                self.assertIn(XPID, state.positions)
                status = state.status(LATER)
                self.assertEqual(status["monitor_note"], UNKNOWN_START_NOTE)
                self.assertEqual(list(status)[-1], "monitor_note")
                state.set_node_account(node_account(), now=LATER)
                self.assertEqual(state.current_equity(), (Decimal("9871.35"), "USDT"))
                self.assertEqual(state.pre_epoch_dropped, 0)

    def test_without_the_accounts_figures_the_monitors_own_are_kept_with_the_warning(self) -> None:
        state = DashboardState(environment="demo")
        state.set_node_info("demo", True, "demo:pe-aaaa-bbbb:abc", now=LATER)
        old_trade(state)
        self.assertEqual(state.current_equity(), (Decimal("10000"), "USDT"))
        self.assertEqual(state.status(LATER)["monitor_note"], UNKNOWN_START_NOTE)

    def test_a_missing_epoch_says_nothing_and_leaves_everything_alone(self) -> None:
        state = DashboardState(environment="demo")
        state.set_node_info("demo", True, None, now=LATER)
        old_trade(state)
        self.assertIn(XPID, state.positions)
        self.assertNotIn("monitor_note", state.status(LATER))

    def test_a_readable_start_says_nothing(self) -> None:
        state = DashboardState(environment="demo")
        state.set_node_info("demo", True, EPOCH2, now=LATER)
        self.assertNotIn("monitor_note", state.status(LATER))
        self.assertEqual(list(state.status(LATER))[-1], "streams_note")


class TestTheWarning(unittest.TestCase):
    def state(self) -> DashboardState:
        state = DashboardState(environment="demo")
        state.set_node_info("demo", True, EPOCH2, now=LATER)
        new_run(state)  # the Monitor lists one open position and an account of 9871.35
        return state

    def test_it_appears_after_a_short_time_and_clears(self) -> None:
        state = self.state()
        state.set_node_account(node_account(), now=LATER)  # the node says: no position
        self.assertNotIn("monitor_note", state.status(LATER + 1))  # events and status arrive apart
        self.assertNotIn("monitor_note", state.status(LATER + DIFFER_GRACE_S - 1))
        status = state.status(LATER + DIFFER_GRACE_S + 1)
        self.assertEqual(status["monitor_note"], MONITOR_NOTE)
        self.assertTrue(MONITOR_NOTE.startswith("The Monitor's open positions differ from"))
        # the account's own equity is the one shown while it differs
        self.assertEqual(state.current_equity(), (Decimal("9871.35"), "USDT"))
        state.apply(
            position("PositionClosed", RUN2 + 90, side="FLAT", quantity="0"), now=LATER + 40
        )
        state.set_node_account(node_account(), now=LATER + 41)
        self.assertNotIn("monitor_note", state.status(LATER + 42))
        self.assertEqual(list(state.status(LATER + 42))[-1], "streams_note")

    def test_it_clears_when_the_node_lists_the_same_position(self) -> None:
        state = self.state()
        state.set_node_account(node_account(), now=LATER)
        self.assertEqual(state.status(LATER + 100)["monitor_note"], MONITOR_NOTE)
        state.set_node_account(node_account((("BTCUSDT-LINEAR.BYBIT", "LONG"),)), now=LATER + 101)
        self.assertNotIn("monitor_note", state.status(LATER + 102))

    def test_it_travels_in_the_update_and_in_the_snapshot(self) -> None:
        state = self.state()
        state.flush(LATER)
        state.set_node_account(node_account(), now=LATER)
        self.assertIsNone(state.flush(LATER + 1))
        state.set_node_account(node_account(), now=LATER + DIFFER_GRACE_S + 1)
        update = state.flush(LATER + DIFFER_GRACE_S + 1)
        assert update is not None
        self.assertEqual(update["status"]["monitor_note"], MONITOR_NOTE)
        self.assertEqual(
            state.snapshot(LATER + DIFFER_GRACE_S + 2)["status"]["monitor_note"], MONITOR_NOTE
        )

    def test_an_account_that_does_not_know_its_positions_is_not_compared(self) -> None:
        for over in (
            {"positions_known": False},
            {"stale": True},
            {"epoch": "another"},
            {"paper": False},
        ):
            with self.subTest(over=over):
                state = self.state()
                state.set_node_account(node_account(**over), now=LATER)
                self.assertNotIn("monitor_note", state.status(LATER + 100))
        state = self.state()
        state.set_node_account(
            {"paper": True, "positions_known": True, "positions": [1]}, now=LATER
        )
        state.set_node_account(None, now=LATER)
        self.assertNotIn("monitor_note", state.status(LATER + 100))

    def test_the_side_counts_not_only_the_instrument(self) -> None:
        state = self.state()
        state.set_node_account(node_account(((INST, "SHORT"),)), now=LATER)
        self.assertEqual(state.status(LATER + 100)["monitor_note"], MONITOR_NOTE)
        state.set_node_account(node_account(((INST, "LONG"),)), now=LATER + 101)
        self.assertNotIn("monitor_note", state.status(LATER + 102))


# ------------------------------------------------------------------------------ the whole dashboard


class World(FakeRedis, FakeStreams):
    """
    The node's streams and Redis keys in memory: what a dashboard starting after the node can read.
    """

    def __init__(self) -> None:
        FakeRedis.__init__(self)
        FakeStreams.__init__(self)

    def status(self, epoch: str, *, env: str = "demo", paper: bool = True, **account_over: Any):
        doc: dict[str, Any] = {"environment": env, "paper": paper, "trading_epoch": epoch}
        if paper:
            doc["account"] = node_account(**account_over)
        self.kv[STATUS_KEY] = json.dumps(doc)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def dashboard() -> StreamConsumer:
    cfg = load_config({"TRADER_ID": "TRADER-001"})
    return StreamConsumer(cfg, DashboardState(environment="demo", journal=PaperJournal()))


def settle(cons: StreamConsumer, world: World, *, status_first: bool = True) -> None:
    """
    What the consumer does after it connected: the node status and the journal, the discovery of the
    streams (which seeds them), then the periodic work again; in either order.
    """

    def due() -> dict[str, float]:
        return {"status": 0.0, "journal": 0.0}

    if status_first:
        run(cons._housekeeping(world, due()))
        run(cons._discover(world))
    else:
        run(cons._discover(world))
        run(cons._housekeeping(world, due()))
    run(cons._discover(world))  # a stream the status reset made the consumer follow again
    run(cons._housekeeping(world, due()))


ACCOUNT_TOPIC = "events.account.BYBIT-PAPER-001"


def account_entry(world: World, ts: float, total: str) -> None:
    body = {
        "account_id": "BYBIT-PAPER-001",
        "account_type": "MARGIN",
        "base_currency": "USDT",
        "balances": [
            {
                "currency": "USDT",
                "total": f"{total} USDT",
                "locked": "0 USDT",
                "free": f"{total} USDT",
            }
        ],
        "margins": [],
        "ts_event": ns(ts),
    }
    world.add(ACCOUNT_TOPIC, ts, wire(ACCOUNT_TOPIC, "AccountState", body))


def report_doc() -> dict[str, Any]:
    return {
        "v": 1,
        "paper": True,
        "epoch": "pe-aaaa-bbbb",
        "currency": "USDT",
        "balance": "9998",
        "unrealized": "1",
        "equity": "9999",
        "positions": [
            {
                "instrument_id": XRP,
                "side": "LONG",
                "quantity": "2",
                "avg_px_open": "100",
                "last_px": "100.5",
                "unrealized": "1",
            }
        ],
        "updated_at": RUN1 + 600.0,
    }


def sessions(cons: StreamConsumer, world: World) -> list[dict[str, Any]]:
    run(cons.journal_store.flush(world))  # type: ignore[union-attr]
    return run(cons.journal_store.list_sessions(world))  # type: ignore[union-attr]


class TestTheIncident(unittest.TestCase):
    """
    The paper node ran from RUN1 and held a position; the PC rebooted; node and dashboard started
    again at RUN2; the streams still hold the events of the run before.
    """

    def world(self, *, with_report: bool = True) -> World:
        world = World()
        Trade(SID, 1, RUN1 + 100, XRP).put(world, closing=False)
        account_entry(world, RUN1 + 5, "10000")
        # a price: a position that is not there would carry a profit into the equity
        world.add("data.quotes.BYBIT.XRPUSDT-LINEAR", RUN2 + 5, quote(XRP, RUN2 + 5))
        # the dashboard of the run before saw all that, and the node's own paper state
        world.status(EPOCH1)
        if with_report:
            world.kv[REPORT_KEY] = json.dumps(report_doc())
        before = dashboard()
        settle(before, world)
        self.assertEqual(list(before.state.positions), [XPID])
        run(before.journal_store.flush(world))  # type: ignore[union-attr]
        # the reboot: nobody watched the node restart; the new run carried the balance over
        world.kv.pop(REPORT_KEY, None)
        world.status(EPOCH2)
        account_entry(world, RUN2 + 1, "9871.35")
        return world

    def assert_clean(self, cons: StreamConsumer) -> None:
        state = cons.state
        self.assertEqual(state.positions, {})
        self.assertEqual(state.orders, {})
        self.assertEqual([e for e in state.events if e["ts"] < RUN2], [])
        self.assertEqual(state.current_equity(), (Decimal("9871.35"), "USDT"))
        snapshot = state.snapshot(LATER)
        self.assertEqual((snapshot["positions"], snapshot["orders"]), ([], []))
        self.assertEqual(snapshot["equity"]["unpriced_positions"], 0)
        self.assertNotIn("monitor_note", snapshot["status"])
        self.assertEqual(snapshot["position_history"]["rows"], [])
        self.assertEqual(snapshot["strategy_pnl"]["strategies"], [])

    def test_the_old_position_is_gone_and_is_in_the_history_once(self) -> None:
        world = self.world()
        cons = dashboard()
        settle(cons, world)
        self.assert_clean(cons)
        (summary,) = sessions(cons, world)
        self.assertEqual(
            (summary["end_reason"], summary["end_detected_late"]), ("node_restart", True)
        )
        (closed,) = summary["closed_by_restart"]
        self.assertEqual(closed["position_id"], XPID)
        # the price is the node's own, from its paper state kept while the dashboard watched
        self.assertEqual((closed["source"], closed["close_px"]), ("node_paper_state", "100.5"))
        self.assertIn("closed by restart", closed["note"])
        self.assertFalse(summary["end_estimated"])
        self.assertEqual(
            json.loads(world.kv[f"{TRADER}:dashboard:paper_journal:current"])["epoch"], EPOCH2
        )

    def test_a_second_start_changes_nothing_and_adds_no_row(self) -> None:
        world = self.world()
        first = dashboard()
        settle(first, world)
        stored = sessions(first, world)
        second = dashboard()
        settle(second, world)
        self.assert_clean(second)
        self.assertEqual(sessions(second, world), stored)
        third = dashboard()
        settle(third, world, status_first=False)
        self.assert_clean(third)
        self.assertEqual(sessions(third, world), stored)
        self.assertEqual(len(stored), 1)
        self.assertEqual(len(stored[0]["closed_by_restart"]), 1)
        # the node restarts once more: the run in between held nothing, and the position of the run
        # before must not come back as one of its own (it would be listed a second time)
        world.status(EPOCH3)
        account_entry(world, RUN2 + 1001, "9871.35")
        fourth = dashboard()
        settle(fourth, world)
        self.assertEqual(sessions(fourth, world), stored)

    def test_without_the_nodes_price_the_row_says_the_price_is_not_known(self) -> None:
        world = self.world(with_report=False)
        cons = dashboard()
        settle(cons, world)
        self.assert_clean(cons)
        (summary,) = sessions(cons, world)
        (closed,) = summary["closed_by_restart"]
        # the price of the last fill is not the price the position was closed at: none is invented
        self.assertEqual(
            (closed["source"], closed["close_px"], closed["pnl"]), ("unknown", None, None)
        )
        self.assertIn("closing price is not known", closed["note"])
        self.assertTrue(summary["end_estimated"])
        again = dashboard()
        settle(again, world)
        self.assertEqual(sessions(again, world), [summary])

    def test_events_first_gives_the_same_screen(self) -> None:
        world = self.world()
        a, b = dashboard(), dashboard()
        settle(a, world)
        settle(b, world, status_first=False)
        self.assert_clean(b)
        self.assertEqual(shown(a.state), shown(b.state))
        self.assertEqual(sessions(a, world), sessions(b, world))

    def test_the_run_after_the_restart_is_shown_while_the_old_one_is_not(self) -> None:
        world = self.world()
        Trade(SID, 2, RUN2 + 100, XRP).put(world, closing=False)
        world.status(EPOCH2, positions=((XRP, "LONG"),))
        for first in (True, False):
            cons = dashboard()
            settle(cons, world, status_first=first)
            self.assertEqual(list(cons.state.positions), [XPID], first)
            self.assertEqual(
                {o["client_order_id"] for o in cons.state.orders.values()}, {f"O-{SID}-2-1"}
            )
            self.assertTrue(all(e["ts"] >= RUN2 for e in cons.state.events))
            self.assertNotIn("monitor_note", cons.state.status(LATER))
            self.assertEqual(cons.state.status(time.time() + 100).get("monitor_note"), None)

    def test_a_node_that_says_it_holds_nothing_while_the_monitor_lists_a_position(self) -> None:
        world = self.world()
        Trade(SID, 2, RUN2 + 100, XRP).put(world, closing=False)
        cons = dashboard()
        settle(cons, world)  # the node status still lists no position
        self.assertEqual(list(cons.state.positions), [XPID])
        self.assertNotIn("monitor_note", cons.state.status(LATER))
        self.assertEqual(cons.state.status(time.time() + 100)["monitor_note"], MONITOR_NOTE)

    def test_mainnet_and_testnet_streams_keep_their_old_positions(self) -> None:
        for env in ("mainnet", "testnet"):
            with self.subTest(env=env):
                world = World()
                Trade(SID, 1, RUN1 + 100, XRP).put(world, closing=False)
                account_entry(world, RUN1 + 5, "10000")
                world.status(env, env=env, paper=False)
                for first in (True, False):
                    cfg = load_config(
                        {"TRADER_ID": "TRADER-001", "DASHBOARD_PAPER_JOURNAL": "false"}
                    )
                    cons = StreamConsumer(cfg, DashboardState(environment=env))
                    settle_real(cons, world, status_first=first)
                    self.assertEqual(list(cons.state.positions), [XPID], (env, first))
                    self.assertEqual(cons.state.current_equity()[1], "USDT")  # type: ignore[index]
                    self.assertNotIn("monitor_note", cons.state.status(LATER + 100))
                    self.assertEqual(cons.state.pre_epoch_dropped, 0)


def settle_real(cons: StreamConsumer, world: World, *, status_first: bool) -> None:
    due = {"status": 0.0, "journal": 0.0}
    if status_first:
        run(cons._housekeeping(world, dict(due)))
        run(cons._discover(world))
    else:
        run(cons._discover(world))
        run(cons._housekeeping(world, dict(due)))
    run(cons._discover(world))


class TestALateSessionKeepsNoPriceOfItsOwn(unittest.TestCase):
    """
    A dashboard that was not running when the node restarted has no price of that moment: its own
    mark is the price of now. The row says the price is not known; a restart the dashboard watched
    keeps its estimate, as before.
    """

    ESTIMATES = {PID: {"close_px": "72000", "pnl": {"amount": "1", "currency": "USDT"}}}

    def stored(self) -> FakeRedis:
        redis = FakeRedis()
        before = Rig(redis)
        before.epoch(EPOCH1, RUN1 + 10)
        before.trade_day(now=RUN1 + 100)
        before.flush()
        return redis

    def test_a_late_session_ignores_the_dashboards_own_mark(self) -> None:
        redis = self.stored()
        after = Rig(redis)  # a new process: loads the stored live session
        after.journal.on_epoch(EPOCH2, now=NOW + 3000, estimates=self.ESTIMATES)
        after.flush()
        (summary,) = after.sessions()
        self.assertTrue(summary["end_detected_late"])
        (closed,) = summary["closed_by_restart"]
        self.assertEqual((closed["source"], closed["close_px"]), ("unknown", None))

    def test_a_restart_the_dashboard_watched_keeps_its_estimate(self) -> None:
        rig = Rig(FakeRedis())
        rig.epoch(EPOCH1, RUN1 + 10)
        rig.trade_day(now=RUN1 + 100)
        rig.journal.on_epoch(EPOCH2, now=NOW + 90, estimates=self.ESTIMATES)
        rig.flush()
        (summary,) = rig.sessions()
        self.assertFalse(summary["end_detected_late"])
        (closed,) = summary["closed_by_restart"]
        self.assertEqual((closed["source"], closed["close_px"]), ("estimate", "72000"))


class TestAnEventStreamIsReadAgainOnlyWhenNeeded(unittest.TestCase):
    def test_a_status_that_reads_first_does_not_make_the_consumer_re_read(self) -> None:
        world = World()
        Trade(SID, 1, RUN1 + 100, XRP).put(world, closing=False)
        world.status(EPOCH2)
        cons = dashboard()
        run(cons._poll_node_status(world))
        run(cons._discover(world))
        before = dict(cons.last_ids)
        run(cons._poll_node_status(world))  # the same epoch again
        self.assertEqual(cons.last_ids, before)
        self.assertEqual(PREFIX + "events.order." + SID in cons.last_ids, True)


if __name__ == "__main__":
    unittest.main()
