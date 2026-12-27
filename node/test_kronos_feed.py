"""
Patch 5.3 on the node: the live / paper forecast source of the Kronos blocks (`kronos_feed.py`).

* the hand-off: the strategy's thread queues a request, the hub's thread asks the forecaster, the strategy
  polls the finished forecast on its own thread and gets it only on a LATER bar;
* de-duplication: one request in flight per block (a newer one replaces a queued one), identical requests
  of several deployments computed once, a small result cache, a bounded queue;
* the forecaster being off / refusing / busy / rejecting: one problem text, back-off, probes, recovery,
  rate-limited logging, no exception anywhere;
* NOTHING touches a strategy off its own thread (a strategy double records the thread of every access);
* the real compiled module, built the node's way (`deployment.create_strategy`), gets its feed with the
  Settings default "every N bars"; a history replay makes ONE request; a strategy without Kronos blocks
  creates no hub;
* the real HTTP transport against a stub forecaster (token header, 401, 503, 422).

Run in the node image (never inside the live node container):
`docker run --rm --network none -v "$PWD/node:/app:ro" -v "$PWD:/repo:ro" -e GOLDEN_DIR=/repo/platform/golden \
 -w /app ghcr.io/alertx1978/zevs-node:1.0.0 python -m unittest test_kronos_feed`
"""

from __future__ import annotations

import ast
import importlib.util
import json
import logging
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import deployment_engine
import kronos_feed
from test_platform import make_manifest

import deployment as platform_deployment
import runtime_settings
import supervisor

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/golden"))
STUB_PATH = Path("/repo/platform/api/tests/forecaster_stub.py")
BAR_NS = 60_000_000_000
T0 = 1_700_000_000_000_000_000


def rows(n: int = 64, end: int = 63, price: float = 100.0) -> list[kronos_feed.Row]:
    """
    `n` consecutive 1-minute candles whose last one opened at bar number `end`.
    """
    out = []
    for k in range(end - n + 1, end + 1):
        p = price + k * 0.1
        out.append((T0 + k * BAR_NS, p, p + 1, p - 1, p + 0.05, 5.0))
    return out


def answer(
    close: float = 105.0,
    high: float = 106.0,
    low: float = 99.0,
    spread: bool = True,
    steps: int = 10,
) -> dict:
    steps = [{"close": close - 1, "high": high - 1, "low": low}] * (steps - 1) + [
        {"close": close, "high": high, "low": low + 1}
    ]
    quantiles = [{"p10": close - 2, "p90": close + 3}] if spread else None
    return {"predicted": steps, "quantiles": quantiles}


class FakeServer:
    """
    A scriptable transport: records the calls and answers from `script` (a callable) or `status`/`data`.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.status = 200
        self.data: Any = answer()
        self.raises: BaseException | None = None
        self.gate: threading.Event | None = None
        self.entered = threading.Event()
        self.lock = threading.Lock()

    def __call__(
        self, method: str, path: str, body: bytes | None, timeout: float
    ) -> tuple[int, Any]:
        with self.lock:
            self.calls.append((method, path, json.loads(body) if body else None))
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(10)
        if self.raises is not None:
            raise self.raises
        if path == "/info":
            return self.status, {"model": "m"} if self.status == 200 else None
        return self.status, self.data if self.status == 200 else {"detail": "x"}

    def posts(self) -> list[Any]:
        return [c for c in self.calls if c[0] == "POST"]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def wait_for(condition: Any, timeout: float = 10.0) -> None:
    end = time.time() + timeout
    while time.time() < end:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


class HubCase(unittest.TestCase):
    def make_hub(self, **kw: Any) -> tuple[kronos_feed.KronosHub, FakeServer, Clock]:
        server = FakeServer()
        clock = Clock()
        hub = kronos_feed.KronosHub("http://forecaster:8090", transport=server, clock=clock, **kw)
        self.addCleanup(hub.stop)
        return hub, server, clock

    def settle(self, hub: kronos_feed.KronosHub) -> None:
        """
        Wait until the hub has nothing queued or in flight (the initial /info probe included).
        """
        wait_for(
            lambda: (
                hub.status()["queued"] == 0
                and not hub.status()["in_flight"]
                and hub._probe_due is None
            )
        )

    def ask(self, feed: kronos_feed.KronosFeed, block: int = 2, end: int = 63, **kw: Any) -> None:
        window = kw.pop("window", rows(64, end))
        feed.submit(block, window[-1][0], 64, 10, kw.get("samples", 2), 42, BAR_NS, window)


class TestHandOff(HubCase):
    def test_a_forecast_arrives_and_is_usable_from_the_next_bar_only(self) -> None:
        hub, server, _ = self.make_hub()
        feed = hub.feed(
            "dep", "BTCUSDT-LINEAR.BYBIT", "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"
        )
        self.settle(hub)
        made = rows(64, 63)[-1][0]
        self.ask(feed)
        wait_for(lambda: feed.received == 1)
        self.assertIsNone(feed.get(2, made))  # the bar it was made on
        self.assertIsNone(feed.get(2, made - BAR_NS))
        got = feed.get(2, made + BAR_NS)  # the next bar
        self.assertEqual(got[0], made)
        self.assertAlmostEqual(got[1], rows(64, 63)[-1][4])  # base = the close of the forecast bar
        self.assertEqual(got[2:5], (105.0, 106.0 - 1 + 1 if False else 106.0, 99.0))
        self.assertAlmostEqual(got[5], 5.0)  # p90 - p10 = (105+3) - (105-2)
        self.assertIsNone(feed.get(9, made + BAR_NS))  # another block has nothing
        body = server.posts()[0][2]
        self.assertEqual(
            body["candles"][-1]["ts"], made // 10**9
        )  # the window ends at the forecast bar
        self.assertEqual((body["pred_len"], body["sample_count"], body["seed"]), (10, 2, 42))

    def test_a_newer_forecast_replaces_an_older_one(self) -> None:
        hub, _server, _ = self.make_hub()
        feed = hub.feed("dep", "I", "B")
        self.settle(hub)
        self.ask(feed, end=63)
        wait_for(lambda: feed.received == 1)
        self.ask(feed, end=68)
        wait_for(lambda: feed.received == 2)
        late = rows(64, 68)[-1][0]
        self.assertEqual(feed.get(2, late + BAR_NS)[0], late)
        # an old answer never replaces a newer one
        feed._deliver(2, rows(64, 63)[-1][0], 1.0, (1.0, 1.0, 1.0, None))
        self.assertEqual(feed.get(2, late + BAR_NS)[0], late)

    def test_a_single_sample_has_no_spread(self) -> None:
        hub, server, _ = self.make_hub()
        server.data = answer(spread=False)
        feed = hub.feed("dep", "I", "B")
        self.settle(hub)
        self.ask(feed, samples=1)
        wait_for(lambda: feed.received == 1)
        self.assertIsNone(feed.get(2, rows(64, 63)[-1][0] + BAR_NS)[5])


class TestDeduplication(HubCase):
    def test_identical_requests_of_two_deployments_are_computed_once(self) -> None:
        hub, server, _ = self.make_hub()
        a, b = hub.feed("a", "I", "B"), hub.feed("b", "I", "B")
        self.settle(hub)
        server.gate = threading.Event()
        server.entered.clear()
        self.ask(a)
        server.entered.wait(5)
        self.ask(b)  # the same request, while it is in flight
        server.gate.set()
        wait_for(lambda: a.received == 1 and b.received == 1)
        self.assertEqual(len(server.posts()), 1)
        self.assertEqual(hub.status()["shared"], 1)

    def test_a_finished_forecast_is_served_from_the_small_cache(self) -> None:
        hub, server, _ = self.make_hub()
        a, b = hub.feed("a", "I", "B"), hub.feed("b", "I", "B")
        self.settle(hub)
        self.ask(a)
        wait_for(lambda: a.received == 1)
        self.ask(b)  # a second deployment, a restart: nothing to ask
        self.assertEqual(b.received, 1)  # delivered at once, on the caller's thread
        self.assertEqual(len(server.posts()), 1)
        self.assertEqual(hub.status()["cache_hits"], 1)

    def test_other_candles_other_instrument_other_params_are_other_requests(self) -> None:
        hub, server, _ = self.make_hub()
        a, b = hub.feed("a", "I", "B"), hub.feed("b", "J", "B")
        self.settle(hub)
        self.ask(a)
        self.ask(b)  # another instrument
        changed = rows(64, 63)
        changed[10] = (*changed[10][:4], changed[10][4] + 1, changed[10][5])
        self.ask(a, block=3, window=changed)  # same time, other candles
        wait_for(lambda: len(server.posts()) == 3)

    def test_one_request_in_flight_per_block_and_a_newer_one_replaces_the_queued(self) -> None:
        hub, server, _ = self.make_hub()
        feed = hub.feed("a", "I", "B")
        self.settle(hub)
        server.gate = threading.Event()
        server.entered.clear()
        self.ask(feed, end=63)
        server.entered.wait(5)  # request 1 is in flight
        self.ask(feed, end=64)  # queued
        self.ask(feed, end=65)  # replaces the queued one
        self.ask(feed, end=66)  # replaces it again
        self.assertEqual(hub.status()["queued"], 1)
        server.gate.set()
        wait_for(lambda: len(server.posts()) == 2 and hub.status()["queued"] == 0)
        time.sleep(0.1)
        self.assertEqual(len(server.posts()), 2)  # the in-flight one and the LAST one
        last = server.posts()[1][2]["candles"][-1]["ts"]
        self.assertEqual(last, rows(64, 66)[-1][0] // 10**9)

    def test_the_queue_is_bounded(self) -> None:
        hub, server, _ = self.make_hub(max_queue=3)
        self.settle(hub)
        server.gate = threading.Event()
        server.entered.clear()
        feeds = [hub.feed(str(n), "I", "B") for n in range(8)]
        self.ask(feeds[0])
        server.entered.wait(5)
        for n, feed in enumerate(feeds[1:], start=1):
            self.ask(feed, end=63 + n)
        self.assertLessEqual(hub.status()["queued"], 3)
        self.assertGreaterEqual(hub.status()["dropped"], 4)
        server.gate.set()
        wait_for(lambda: hub.status()["queued"] == 0 and not hub.status()["in_flight"])


class TestForecasterProblems(HubCase):
    def test_off_means_no_value_one_problem_text_and_back_off(self) -> None:
        server = FakeServer()
        server.raises = ConnectionRefusedError("no route")
        clock = Clock()
        hub = kronos_feed.KronosHub("http://forecaster:8090", transport=server, clock=clock)
        self.addCleanup(hub.stop)
        feed = hub.feed("a", "I", "B")
        wait_for(lambda: hub.problem is not None)  # the first /info probe found nobody
        self.assertIn("not reachable", hub.problem)
        self.assertFalse(hub.status()["reachable"])
        self.assertEqual(feed.status()["state"], "unavailable")
        self.assertEqual(feed.problem(), hub.problem)
        self.ask(feed)  # during the back-off nothing is queued
        self.assertEqual(hub.status()["queued"], 0)
        self.assertEqual(hub.status()["skipped_backoff"], 1)
        self.assertIsNone(feed.get(2, rows(64, 63)[-1][0] + BAR_NS))
        self.assertEqual(server.posts(), [])

    def test_recovery_is_noticed_by_the_probe(self) -> None:
        server = FakeServer()
        server.raises = ConnectionRefusedError("no route")
        clock = Clock()
        hub = kronos_feed.KronosHub("http://forecaster:8090", transport=server, clock=clock)
        self.addCleanup(hub.stop)
        feed = hub.feed("a", "I", "B")
        wait_for(lambda: hub.problem is not None)
        server.raises = None  # the service is started
        clock.now += kronos_feed.BACKOFF_START_S + 1
        wait_for(lambda: hub.problem is None, 10)
        self.assertTrue(hub.status()["reachable"])
        self.assertEqual(feed.status()["state"], "ok")
        self.ask(feed)
        wait_for(lambda: feed.received == 1)

    def test_the_back_off_grows_and_is_capped(self) -> None:
        hub, server, clock = self.make_hub()
        self.settle(hub)
        server.raises = OSError("down")
        for _ in range(10):
            hub._failed("unreachable", "x")
        self.assertLessEqual(hub.status()["backoff_s"], kronos_feed.BACKOFF_MAX_S)
        self.assertGreater(hub.status()["backoff_s"], kronos_feed.BACKOFF_START_S)

    def test_a_refused_token_names_the_token(self) -> None:
        server = FakeServer()
        server.status = 401
        hub = kronos_feed.KronosHub("http://forecaster:8090", transport=server, clock=Clock())
        self.addCleanup(hub.stop)
        wait_for(lambda: hub.problem is not None)
        self.assertIn("token", hub.problem)

    def test_a_rejected_request_is_not_a_forecaster_problem(self) -> None:
        hub, server, _ = self.make_hub()
        feed = hub.feed("a", "I", "B")
        self.settle(hub)
        server.status = 422
        self.ask(feed)
        wait_for(lambda: hub.status()["rejected"] == 1)
        self.assertIsNone(hub.problem)
        self.assertEqual(feed.received, 0)
        self.assertEqual(hub.status()["queued"], 0)

    def test_busy_answers_are_a_problem_only_when_they_repeat(self) -> None:
        hub, server, clock = self.make_hub()
        feed = hub.feed("a", "I", "B")
        self.settle(hub)
        server.status = 503
        self.ask(feed)
        wait_for(lambda: hub.status()["failed"] >= 1)
        self.assertIsNone(hub.problem)
        for _ in range(kronos_feed.BUSY_FAILURES):
            hub._failed("busy", "busy")
        self.assertIsNotNone(hub.problem)

    def test_an_unusable_answer_is_a_problem(self) -> None:
        hub, server, _ = self.make_hub()
        feed = hub.feed("a", "I", "B")
        self.settle(hub)
        server.data = {"predicted": []}
        self.ask(feed)
        wait_for(lambda: hub.problem is not None)
        self.assertEqual(feed.received, 0)

    def test_a_timeout_is_reported(self) -> None:
        hub, server, _ = self.make_hub()
        feed = hub.feed("a", "I", "B")
        self.settle(hub)
        server.raises = TimeoutError()
        self.ask(feed)
        wait_for(lambda: hub.problem is not None)
        self.assertIn("did not answer in time", hub.problem)

    def test_the_log_is_rate_limited(self) -> None:
        hub, _server, clock = self.make_hub()
        self.settle(hub)
        with self.assertLogs("kronos_feed", level="WARNING") as logs:
            for _ in range(20):
                hub._failed("unreachable", "the Kronos forecaster is not reachable (X)")
            clock.now += kronos_feed.LOG_GAP_S + 1
            hub._failed("unreachable", "the Kronos forecaster is not reachable (X)")
        self.assertEqual(len(logs.records), 2)  # one per 10 minutes, not one per failure

    def test_the_worker_survives_a_crash(self) -> None:
        hub, server, _ = self.make_hub()
        feed = hub.feed("a", "I", "B")
        self.settle(hub)
        server.raises = RuntimeError("bug")
        with self.assertLogs("kronos_feed", level="ERROR"):
            self.ask(feed)
            wait_for(lambda: hub.status()["queued"] == 0 and not hub.status()["in_flight"])
        self.assertTrue(hub._thread.is_alive())


class StrategyDouble:
    """
    Stands in for a Strategy: it records the thread of EVERY access to it.
    """

    def __init__(self) -> None:
        object.__setattr__(self, "_seen", set())
        object.__setattr__(self, "_feed", None)

    def __getattribute__(self, name: str) -> Any:
        if name not in ("_seen", "__class__"):
            object.__getattribute__(self, "_seen").add((name, threading.get_ident()))
        return object.__getattribute__(self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        object.__getattribute__(self, "_seen").add((name, threading.get_ident()))
        object.__setattr__(self, name, value)

    def kronos_plan(self) -> dict:
        return {"bar_ns": BAR_NS, "blocks": {2: (64, 10, 2, 42, 0)}}

    def kronos_set(self, feed: Any, every: dict) -> None:
        self.feed, self.every = feed, every


class TestNoStrategyAccessOffThread(HubCase):
    def test_the_strategy_is_only_touched_by_its_own_thread(self) -> None:
        hub, server, _ = self.make_hub()
        strategy = StrategyDouble()
        main = threading.get_ident()
        feed = kronos_feed.attach(
            strategy, {"instrument_id": "I", "bar_type": "B", "slot": "ab"}, hub=hub
        )
        self.assertIsNotNone(feed)
        self.settle(hub)
        server.gate = threading.Event()
        server.entered.clear()
        self.ask(feed)
        server.entered.wait(5)
        worker = hub._thread.ident
        self.assertNotEqual(worker, main)
        server.gate.set()
        wait_for(lambda: feed.received == 1)
        feed.get(2, rows(64, 63)[-1][0] + BAR_NS)
        hub.status()
        feed.status()
        kronos_feed.feed_status(strategy)  # reads one attribute: still the caller's thread
        threads = {t for _name, t in object.__getattribute__(strategy, "_seen")}
        self.assertEqual(threads, {main})
        self.assertNotIn(worker, threads)

    def test_the_hub_never_receives_a_strategy(self) -> None:
        # the hub and the feed take strings, numbers and tuples only
        import inspect

        for fn in (
            kronos_feed.KronosHub.enqueue,
            kronos_feed.KronosFeed.submit,
            kronos_feed.KronosHub.feed,
        ):
            self.assertNotIn("strategy", inspect.signature(fn).parameters)
        # the only code that names a strategy is `attach` / `feed_status` (the caller's thread)
        tree = ast.parse(Path(kronos_feed.__file__).read_text())
        for func in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            for node in ast.walk(func):
                if isinstance(node, ast.Name) and node.id == "strategy":
                    self.assertIn(func.name, ("attach", "feed_status"), func.name)
        touched = {
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "strategy"
        }
        self.assertEqual(
            touched, {"_kronos_feed"}
        )  # plus getattr(strategy, "kronos_plan"/"kronos_set")


@unittest.skipUnless(GOLDEN.exists(), "the golden modules are not mounted")
class TestAttachToTheRealModule(HubCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        kronos_feed.set_hub(None)
        self.addCleanup(kronos_feed.set_hub, None)

    def doc(self, name: str) -> dict[str, Any]:
        source = (GOLDEN / f"{name}.py").read_text()
        doc = make_manifest(source=source, dry_run=True, environment="demo")
        doc["strategy"]["graph_sha256"] = ""
        return doc

    def create(self, name: str, hub: kronos_feed.KronosHub | None = None) -> Any:
        os.environ["PLATFORM_DEPLOY_DIR"] = self.dir.name
        self.addCleanup(os.environ.pop, "PLATFORM_DEPLOY_DIR", None)
        if hub is not None:
            kronos_feed.set_hub(hub)
        return platform_deployment.create_strategy(self.doc(name))

    def test_a_strategy_without_kronos_blocks_creates_no_hub(self) -> None:
        strategy = self.create("ema_cross")
        self.assertIsNone(kronos_feed.hub_status())
        self.assertIsNone(kronos_feed.feed_status(strategy))

    def test_the_feed_is_attached_with_the_settings_default(self) -> None:
        hub, server, _ = self.make_hub()
        strategy = self.create("kronos_defaults", hub)  # every_n 0 = the Settings default
        self.assertIsInstance(strategy._kronos_feed, kronos_feed.KronosFeed)
        self.assertEqual(strategy._kr_every, {4: 15})  # the built-in default of 1-MINUTE
        # the Settings default is editable and read when the strategy is built
        runtime_settings.write_settings(self.dir.name, self.settings_doc({"1-MINUTE": 25}))
        again = self.create("kronos_defaults", hub)
        self.assertEqual(again._kr_every, {4: 25})
        # a block's own N wins
        own = self.create("kronos_basic", hub)
        self.assertEqual(own._kr_every, {2: 5})
        self.assertEqual(kronos_feed.feed_status(own)["state"], "ok")

    def settings_doc(self, every: dict[str, int]) -> dict[str, Any]:
        doc = runtime_settings.default_settings("e" * 12, "2026-01-01T00:00:00Z")
        doc["forecast"] = {"every_n": every}
        return doc

    def test_a_broken_settings_file_falls_back_to_the_built_in_default(self) -> None:
        Path(self.dir.name, "settings.json").write_text("{not json")
        hub, _server, _ = self.make_hub()
        strategy = self.create("kronos_defaults", hub)
        self.assertEqual(strategy._kr_every, {4: 15})

    def test_the_history_replay_makes_one_request_and_live_bars_resume_the_schedule(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        strategy = self.create("kronos_basic", hub)  # lookback 64, every 5
        for k in range(300):  # a replayed history: window only, no request
            history = SimpleNamespace(
                ts_event=T0 + (k + 1) * BAR_NS,
                open=100.0 + k * 0.1,
                high=101.0 + k * 0.1,
                low=99.0 + k * 0.1,
                close=100.05 + k * 0.1,
                volume=5.0,
            )
            self.assertIsNone(strategy._kr_out(2, history, False))
        self.assertEqual(server.posts(), [])
        strategy._kr_warm_done()
        wait_for(lambda: len(server.posts()) == 1)
        feed = strategy._kronos_feed
        wait_for(lambda: feed.received == 1)
        live = SimpleNamespace(
            ts_event=T0 + 302 * BAR_NS, open=130.0, high=131.0, low=129.0, close=130.5, volume=5.0
        )
        got = strategy._kr_out(
            2, live, True
        )  # the next bar finds the forecast made at the replay's end
        self.assertIsNotNone(got)
        self.assertEqual(got[0], 105.0)
        self.assertTrue(got[5])  # fresh
        self.assertEqual(len(server.posts()), 1 if (live.ts_event - BAR_NS) // BAR_NS % 5 else 2)

    def test_forecaster_off_the_strategy_logs_nothing_it_cannot_survive(self) -> None:
        server = FakeServer()
        server.raises = ConnectionRefusedError()
        hub = kronos_feed.KronosHub("http://forecaster:8090", transport=server, clock=Clock())
        self.addCleanup(hub.stop)
        strategy = self.create("kronos_basic", hub)
        wait_for(lambda: hub.problem is not None)
        bar = SimpleNamespace(
            ts_event=T0 + BAR_NS, open=1.0, high=2.0, low=0.5, close=1.5, volume=1.0
        )
        self.assertIsNone(
            strategy._kr_out(2, bar, True)
        )  # no value; the warning needs a registered strategy


class TestEnginePublishing(unittest.TestCase):
    def test_the_deployment_record_carries_the_forecast_status(self) -> None:
        hub = kronos_feed.KronosHub(
            "http://x", transport=FakeServer(), clock=Clock(), autostart=False
        )
        self.addCleanup(hub.stop)
        feed = hub.feed("dep", "I", "B")
        strategy = SimpleNamespace(_kronos_feed=feed)
        item = deployment_engine.Item(
            deployment_id="d1", sha="s", manifest=None, state="loaded", strategy=strategy
        )
        self.assertEqual(item.record()["forecast"], {"state": "ok", "message": "", "forecasts": 0})
        hub._problem = "the Kronos forecaster is not reachable (X)"
        self.assertEqual(item.record()["forecast"]["state"], "unavailable")
        plain = deployment_engine.Item(deployment_id="d2", sha="s", manifest=None, state="loaded")
        self.assertIsNone(plain.record()["forecast"])

    def test_the_supervisor_hands_the_settings_to_the_node_process(self) -> None:
        self.assertIn(kronos_feed.ENV_URL, supervisor.CHILD_ENV_EXACT)
        self.assertIn(kronos_feed.ENV_TIMEOUT, supervisor.CHILD_ENV_EXACT)
        # the token is a secret: it travels through the inherited pipe, never the child's environment
        self.assertFalse(kronos_feed.ENV_TOKEN.startswith(supervisor.CHILD_ENV_PREFIXES))
        self.assertNotIn(kronos_feed.ENV_TOKEN, supervisor.CHILD_ENV_EXACT)
        self.assertIn(kronos_feed.ENV_TOKEN, supervisor.CHILD_SECRET_NAMES)

    def test_the_token_from_the_pipe_reaches_the_hub(self) -> None:
        kronos_feed.set_hub(None)
        self.addCleanup(kronos_feed.set_hub, None)
        self.addCleanup(kronos_feed.configure, None)
        kronos_feed.configure("from-the-pipe")
        seen = {}
        real = kronos_feed.make_transport

        def spy(url: str, token: str) -> Any:
            seen["token"] = token
            return FakeServer()

        kronos_feed.make_transport = spy  # type: ignore[assignment]
        self.addCleanup(setattr, kronos_feed, "make_transport", real)
        kronos_feed.get_hub({"KRONOS_FORECASTER_URL": "http://x:1"})
        self.assertEqual(seen["token"], "from-the-pipe")

    def test_the_process_hub_comes_from_the_environment(self) -> None:
        kronos_feed.set_hub(None)
        self.addCleanup(kronos_feed.set_hub, None)
        hub = kronos_feed.get_hub(
            {"KRONOS_FORECASTER_URL": "http://elsewhere:1", "KRONOS_FORECASTER_TOKEN": "t"}
        )
        self.assertEqual(hub.url, "http://elsewhere:1")
        self.assertIs(kronos_feed.get_hub(), hub)
        self.assertEqual(kronos_feed.hub_status()["url"], "elsewhere:1")


def load_stub() -> Any:
    spec = importlib.util.spec_from_file_location("forecaster_stub", STUB_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(STUB_PATH.exists(), "the stub forecaster is not mounted")
class TestRealTransport(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = load_stub().StubForecaster(token="tok")
        self.addCleanup(self.stub.close)

    def hub(self, token: str) -> kronos_feed.KronosHub:
        hub = kronos_feed.KronosHub(self.stub.url, token)
        self.addCleanup(hub.stop)
        return hub

    def test_end_to_end_over_http_with_the_token(self) -> None:
        hub = self.hub("tok")
        feed = hub.feed("a", "I", "B")
        feed.submit(2, rows(64, 63)[-1][0], 64, 10, 2, 7, BAR_NS, rows(64, 63))
        wait_for(lambda: feed.received == 1)
        got = feed.get(2, rows(64, 63)[-1][0] + BAR_NS)
        self.assertGreater(got[5], 0)
        self.assertEqual(self.stub.requests[0]["candles"][-1]["ts"], rows(64, 63)[-1][0] // 10**9)
        self.assertIsNone(hub.problem)

    def test_a_wrong_token_is_a_problem(self) -> None:
        hub = self.hub("wrong")
        wait_for(lambda: hub.problem is not None)
        self.assertIn("token", hub.problem)

    def test_the_service_down_and_gone(self) -> None:
        hub = self.hub("tok")
        self.stub.close()
        feed = hub.feed("a", "I", "B")
        time.sleep(0.1)
        feed.submit(2, rows(64, 63)[-1][0], 64, 10, 2, 7, BAR_NS, rows(64, 63))
        wait_for(lambda: hub.problem is not None)
        self.assertIn("not reachable", hub.problem)
        self.assertIsNone(feed.get(2, rows(64, 63)[-1][0] + BAR_NS))

    def test_it_does_not_follow_redirects_or_accept_credentials(self) -> None:
        for bad in ("ftp://x", "http://user:pw@x:1", "x"):
            with self.assertRaises(ValueError):
                kronos_feed.make_transport(bad, "")


class TestReviewRound1(HubCase):
    def test_a_delivery_made_on_the_current_bar_does_not_hide_the_held_forecast(self) -> None:
        hub, _server, _ = self.make_hub()
        feed = hub.feed("a", "I", "B")
        old = T0 + 10 * BAR_NS
        new = old + 5 * BAR_NS
        feed._deliver(2, old, 100.0, (101.0, 102.0, 99.0, None))
        self.assertEqual(feed.get(2, old + BAR_NS)[0], old)
        feed._deliver(2, new, 110.0, (111.0, 112.0, 109.0, None))  # e.g. a cache hit inside submit
        self.assertEqual(feed.get(2, new)[0], old)  # still the valid one on its own bar
        self.assertEqual(feed.get(2, new + BAR_NS)[0], new)
        self.assertEqual(len(feed._latest[2]), 2)

    def test_a_failed_request_frees_its_waiters_so_the_same_window_can_be_asked_again(self) -> None:
        hub, server, clock = self.make_hub()
        feed = hub.feed("a", "I", "B")
        self.settle(hub)
        for status in (503, 401, 500):
            server.status = status
            before = len(server.posts())
            self.ask(feed)
            wait_for(lambda: len(server.posts()) == before + 1)
            wait_for(lambda: not hub.status()["in_flight"])
            self.assertEqual(hub._waiting, {}, status)
            server.status = 200
            clock.now += kronos_feed.BACKOFF_MAX_S + 1
            wait_for(lambda: hub.problem is None and hub._backoff_until == 0.0)
            before = len(server.posts())
            self.ask(feed)  # the identical window
            wait_for(lambda: len(server.posts()) == before + 1)
            wait_for(lambda: feed.received >= 1)
            feed.received = 0
            hub._results.clear()  # so the next round asks again
        server.data = {"predicted": []}
        before = len(server.posts())
        self.ask(feed)
        wait_for(lambda: hub.problem is not None)
        self.assertEqual(hub._waiting, {})

    def test_a_broken_http_answer_is_a_clean_failure(self) -> None:
        import http.client
        from unittest import mock

        transport = kronos_feed.make_transport("http://forecaster:8090", "")
        with mock.patch.object(
            kronos_feed._OPENER, "open", side_effect=http.client.IncompleteRead(b"x")
        ):
            with self.assertRaises(OSError):
                transport("GET", "/info", None, 1.0)
        hub, server, _ = self.make_hub()
        feed = hub.feed("a", "I", "B")
        self.settle(hub)
        server.raises = OSError("bad HTTP answer (IncompleteRead)")
        self.ask(feed)
        wait_for(lambda: hub.problem is not None)  # a problem text, not a traceback per request

    def test_summarize_checks_the_horizon_and_the_spread(self) -> None:
        good = answer(steps=2)
        self.assertIsNotNone(kronos_feed.summarize(good, 2))
        self.assertIsNone(kronos_feed.summarize(good, 10))
        negative = answer(steps=2)
        negative["quantiles"] = [{"p10": 120.0, "p90": 100.0}]
        self.assertIsNone(kronos_feed.summarize(negative, 2))

    def test_the_feed_count_follows_the_live_feeds(self) -> None:
        import gc

        hub, _server, _ = self.make_hub()
        keep = hub.feed("a", "I", "B")
        hub.feed("b", "I", "B")
        gc.collect()
        self.assertEqual(hub.status()["feeds"], 1)
        self.assertIsNotNone(keep)


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    unittest.main()


# ---- Patch D44: blocks on other timeframes ---------------------------------------------------------
HOUR_NS = 3_600_000_000_000
HNOW = T0 // HOUR_NS  # the hour number of T0 (the 1-hour candles end near it)
HOUR_TYPE = "BTCUSDT-LINEAR.BYBIT-1-HOUR-LAST-EXTERNAL"
MIN_TYPE = "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"


def hour_rows(n: int = 16, end_hour: int = HNOW, price: float = 100.0) -> list[kronos_feed.Row]:
    """
    `n` consecutive 1-hour candles whose last one opened at hour number `end_hour`.
    """
    out = []
    for k in range(end_hour - n + 1, end_hour + 1):
        p = price + k * 0.1
        out.append((k * HOUR_NS, p, p + 1, p - 1, p + 0.05, 50.0))
    return out


def with_series(feed: kronos_feed.KronosFeed) -> kronos_feed.KronosFeed:
    """
    A strategy of the D44 module shape: block 2 reads the 1-hour series (slower than its 1-minute trigger),
    block 3 the subscribed 1-minute one.
    """
    feed.series = {
        2: {"interval": "1-HOUR", "bar_ns": HOUR_NS, "trigger_ns": BAR_NS, "bar_type": HOUR_TYPE},
        3: {"interval": "1-MINUTE", "bar_ns": BAR_NS, "trigger_ns": 0, "bar_type": MIN_TYPE},
    }
    return feed


class TestTimeframeBlocks(HubCase):
    def ask_slow(self, feed: kronos_feed.KronosFeed, end_hour: int = HNOW) -> None:
        window = hour_rows(16, end_hour)
        feed.submit(2, window[-1][0], 16, 10, 1, 42, HOUR_NS, window)

    def test_the_request_carries_the_blocks_own_candle_length(self) -> None:
        hub, server, _ = self.make_hub()
        feed = with_series(hub.feed("d", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE))
        self.settle(hub)
        self.ask_slow(feed)
        wait_for(lambda: feed.received == 1)
        body = server.posts()[0][2]
        self.assertEqual(body["interval_seconds"], 3600)
        self.assertEqual(len(body["candles"]), 16)
        self.assertEqual(body["candles"][-1]["ts"], HNOW * 3600)

    def test_a_one_hour_forecast_is_shared_between_deployments_of_other_base_series(self) -> None:
        hub, server, _ = self.make_hub()
        a = with_series(hub.feed("a", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE))
        b = with_series(
            hub.feed("b", "BTCUSDT-LINEAR.BYBIT", "BTCUSDT-LINEAR.BYBIT-5-MINUTE-LAST-EXTERNAL")
        )
        self.settle(hub)
        server.gate = threading.Event()
        server.entered.clear()
        self.ask_slow(a)
        server.entered.wait(5)
        self.ask_slow(b)  # the same candles of the same 1-HOUR series
        server.gate.set()
        wait_for(lambda: a.received == 1 and b.received == 1)
        self.assertEqual(len(server.posts()), 1)  # computed once for both
        # the key names the block series, not the base bar type of the strategy
        self.assertEqual(a.series_bar_type(2), HOUR_TYPE)
        self.assertEqual(a.series_bar_type(3), MIN_TYPE)
        self.assertEqual(a.series_bar_type(9), MIN_TYPE)  # a block without a declared series

    def test_the_queue_is_served_by_when_the_result_becomes_usable(self) -> None:
        hub, server, _ = self.make_hub()
        feed = with_series(hub.feed("d", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE))
        other = hub.feed("o", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE)
        self.settle(hub)
        server.gate = threading.Event()
        server.entered.clear()
        self.ask(other, block=7)  # keeps the forecaster busy
        server.entered.wait(5)
        # made at the top of the hour: usable at made_open + 1 h + 1 min (the next minute evaluation)
        self.ask_slow(feed, end_hour=HNOW)
        # a 1-minute request whose result is due EARLIER (its candle opened two minutes before)
        window = rows(16, 10)
        feed.submit(3, window[-1][0], 16, 10, 1, 42, BAR_NS, window)
        slow_due = HNOW * HOUR_NS + HOUR_NS + BAR_NS
        fast_due = window[-1][0] + 2 * BAR_NS
        # the test data says: the 1-minute one is due first (T0 is far before hour 100)
        self.assertLess(fast_due, slow_due)
        server.gate.set()
        wait_for(lambda: len(server.posts()) == 3)
        self.assertEqual(server.posts()[1][2]["interval_seconds"], 60)  # served before the hour one
        self.assertEqual(server.posts()[2][2]["interval_seconds"], 3600)

    def test_a_slow_request_is_not_served_after_a_later_one_just_because_it_came_first(
        self,
    ) -> None:
        # the reverse arrival order gives the reverse queue order: the deadline decides, not FIFO
        hub, server, _ = self.make_hub()
        feed = with_series(hub.feed("d", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE))
        other = hub.feed("o", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE)
        self.settle(hub)
        server.gate = threading.Event()
        server.entered.clear()
        self.ask(other, block=7)
        server.entered.wait(5)
        window = rows(16, 10)
        feed.submit(3, window[-1][0], 16, 10, 1, 42, BAR_NS, window)
        self.ask_slow(feed, end_hour=HNOW)
        server.gate.set()
        wait_for(lambda: len(server.posts()) == 3)
        self.assertEqual([p[2]["interval_seconds"] for p in server.posts()[1:]], [60, 3600])

    def test_a_queued_request_is_dropped_when_a_newer_one_of_the_same_block_arrives(self) -> None:
        hub, server, _ = self.make_hub()
        feed = with_series(hub.feed("d", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE))
        other = hub.feed("o", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE)
        self.settle(hub)
        server.gate = threading.Event()
        server.entered.clear()
        self.ask(other, block=7)
        server.entered.wait(5)
        self.ask_slow(feed, end_hour=HNOW)
        self.ask_slow(feed, end_hour=HNOW + 1)  # supersedes the queued one
        self.assertEqual(hub.status()["queued"], 1)
        server.gate.set()
        wait_for(lambda: len(server.posts()) == 2 and hub.status()["queued"] == 0)
        self.assertEqual(server.posts()[1][2]["candles"][-1]["ts"], (HNOW + 1) * 3600)

    def test_a_late_forecast_is_counted_and_never_applied_to_an_earlier_lookup(self) -> None:
        wall = {"now": (HNOW + 1) * 3600.0 + 30.0}  # the 1-hour request is made 30 s after the hour
        hub, server, _ = self.make_hub(wall=lambda: wall["now"])
        feed = with_series(hub.feed("d", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE))
        self.settle(hub)
        server.gate = threading.Event()
        server.entered.clear()
        self.ask_slow(feed, end_hour=HNOW)  # made on the hour that opened at 100 h, closed at 101 h
        server.entered.wait(5)
        wall["now"] = (HNOW + 1) * 3600.0 + 61.0  # it arrives after the 101:01 evaluation was due
        server.gate.set()
        wait_for(lambda: feed.received == 1)
        self.assertEqual(feed.late, 1)
        self.assertEqual(hub.status()["late"], 1)
        self.assertEqual(feed.status()["late"], 1)
        made = HNOW * HOUR_NS
        # the feed keeps the strict rule: nothing made on or after the lookup instant is returned
        self.assertIsNone(feed.get(2, made))
        self.assertEqual(feed.get(2, made + HOUR_NS)[0], made)

    def test_an_on_time_forecast_is_not_late(self) -> None:
        wall = {"now": (HNOW + 1) * 3600.0 + 5.0}
        hub, _server, _ = self.make_hub(wall=lambda: wall["now"])
        feed = with_series(hub.feed("d", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE))
        self.settle(hub)
        self.ask_slow(feed)
        wait_for(lambda: feed.received == 1)
        self.assertEqual((feed.late, hub.status()["late"]), (0, 0))
        self.assertEqual(feed.status()["series"], {"2": "1-HOUR", "3": "1-MINUTE"})

    def test_an_older_strategy_without_series_is_unchanged(self) -> None:
        hub, _server, _ = self.make_hub()
        feed = hub.feed("d", "I", "B")
        self.settle(hub)
        self.ask(feed)
        wait_for(lambda: feed.received == 1)
        self.assertEqual(feed.late, 0)
        self.assertNotIn("series", feed.status())
        self.assertEqual(feed.series_bar_type(2), "B")

    def test_attach_gives_every_block_its_series_and_its_interval_default(self) -> None:
        class Double:
            def kronos_plan(self) -> dict:
                return {
                    "bar_ns": BAR_NS,
                    "blocks": {2: (16, 10, 1, 42, 0), 3: (16, 10, 1, 42, 7)},
                    "series": {
                        2: (2, "1-HOUR", HOUR_NS, BAR_NS),
                        3: (1, "1-MINUTE", BAR_NS, 0),
                    },
                }

            def kronos_set(self, feed: Any, every: dict) -> None:
                self.feed, self.every = feed, every

        with tempfile.TemporaryDirectory() as tmp:
            runtime_settings.write_settings(
                tmp,
                {
                    **runtime_settings.default_settings("e" * 12, "2026-01-01T00:00:00Z"),
                    "forecast": {"every_n": {"1-HOUR": 3}},
                },
            )
            hub, _server, _ = self.make_hub()
            strategy = Double()
            dep = {
                "instrument_id": "BTCUSDT-LINEAR.BYBIT",
                "bar_type": MIN_TYPE,
                "deployment_id": "x",
            }
            feed = kronos_feed.attach(strategy, dep, hub=hub, deploy_dir=tmp)
        assert feed is not None
        # block 2: the 1-HOUR default of the Settings; block 3: its own N
        self.assertEqual(strategy.every, {2: 3, 3: 7})
        self.assertEqual(feed.series_bar_type(2), HOUR_TYPE)
        self.assertEqual(feed.series_bar_type(3), MIN_TYPE)  # the subscribed series keeps its name
        self.assertEqual(feed.series[2]["trigger_ns"], BAR_NS)

    def test_a_stored_module_that_names_another_model_gets_no_value_and_an_alert(self) -> None:
        class Double:
            def kronos_plan(self) -> dict:
                return {
                    "bar_ns": BAR_NS,
                    "blocks": {2: (16, 10, 1, 42, 0), 3: (16, 10, 1, 42, 0)},
                    "models": {3: "another-model"},
                }

            def kronos_set(self, feed: Any, every: dict) -> None:
                self.every = every

        with tempfile.TemporaryDirectory() as tmp:
            hub, _server, _ = self.make_hub()
            dep = {"instrument_id": "I", "bar_type": "B", "deployment_id": "x"}
            with self.assertLogs("kronos_feed", "ERROR") as logs:
                feed = kronos_feed.attach(Double(), dep, hub=hub, deploy_dir=tmp)
        assert feed is not None
        self.assertIn("ALERT", " ".join(logs.output))
        self.assertEqual(feed.blocked, {3})
        from unittest import mock

        with mock.patch.object(hub, "enqueue") as enqueue:
            feed.submit(3, 0, 16, 10, 1, 42, BAR_NS, [])
            enqueue.assert_not_called()
            feed.submit(2, 0, 16, 10, 1, 42, BAR_NS, [])
            enqueue.assert_called_once()
        self.assertIsNone(feed.get(3, 10 * BAR_NS))
        status = feed.status()
        self.assertEqual(status["state"], "unavailable")
        self.assertIn("base model", status["message"])

    def test_attach_to_an_old_style_plan_is_what_it_was(self) -> None:
        class Double:
            def kronos_plan(self) -> dict:
                return {"bar_ns": BAR_NS, "blocks": {2: (16, 10, 1, 42, 0)}}

            def kronos_set(self, feed: Any, every: dict) -> None:
                self.every = every

        with tempfile.TemporaryDirectory() as tmp:
            hub, _server, _ = self.make_hub()
            strategy = Double()
            dep = {"instrument_id": "I", "bar_type": "B", "deployment_id": "x"}
            feed = kronos_feed.attach(strategy, dep, hub=hub, deploy_dir=tmp)
        assert feed is not None
        self.assertEqual(strategy.every, {2: 15})
        self.assertEqual(feed.series, {})


class TestRealTimeframeModule(HubCase):
    """
    The compiled golden `kronos_tf` (a 1-hour block, a 1-minute block and a 1-hour profile in a 1-minute
    strategy), built the node way.
    """

    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        kronos_feed.set_hub(None)
        self.addCleanup(kronos_feed.set_hub, None)
        os.environ["PLATFORM_DEPLOY_DIR"] = self.dir.name
        self.addCleanup(os.environ.pop, "PLATFORM_DEPLOY_DIR", None)

    def create(self, hub: kronos_feed.KronosHub) -> Any:
        kronos_feed.set_hub(hub)
        doc = make_manifest(
            source=(GOLDEN / "kronos_tf.py").read_text(), dry_run=True, environment="demo"
        )
        doc["strategy"]["graph_sha256"] = ""
        return platform_deployment.create_strategy(doc)

    def test_the_feed_is_attached_per_block(self) -> None:
        hub, _server, _ = self.make_hub()
        strategy = self.create(hub)
        feed = strategy._kronos_feed
        self.assertEqual(sorted(feed.series), [2, 3])
        self.assertEqual(
            {i: v["interval"] for i, v in feed.series.items()}, {2: "1-HOUR", 3: "1-MINUTE"}
        )
        self.assertEqual(strategy._kr_every, {2: 1, 3: 5})
        self.assertEqual(feed.series_bar_type(2), "BTCUSDT-LINEAR.BYBIT-1-HOUR-LAST-EXTERNAL")

    def test_on_bar_only_queues_and_stays_cheap(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        strategy = self.create(hub)
        server.gate = threading.Event()  # the forecaster never answers
        started = time.perf_counter()
        for k in range(3000):
            bar = SimpleNamespace(
                ts_event=T0 - T0 % HOUR_NS + (k + 1) * BAR_NS,
                open=100.0 + k * 0.01,
                high=101.0 + k * 0.01,
                low=99.0 + k * 0.01,
                close=100.05 + k * 0.01,
                volume=5.0,
            )
            strategy._kr_push(3, bar, True)
        per_bar = (time.perf_counter() - started) / 3000
        server.gate.set()
        self.assertLess(per_bar, 0.02)  # far below the watchdog (p99 200 ms)
        self.assertLessEqual(hub.status()["queued"], 32)


class TestD44ReviewRound1(HubCase):
    def test_an_overflow_drops_the_request_needed_last(self) -> None:
        hub, server, _ = self.make_hub(max_queue=2)
        self.settle(hub)
        server.gate = threading.Event()
        server.entered.clear()
        busy = hub.feed("busy", "I", "B")
        self.ask(busy, block=7)
        server.entered.wait(5)
        feed = with_series(hub.feed("d", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE))
        slow = hour_rows(16, HNOW)
        feed.submit(
            2, slow[-1][0], 16, 10, 1, 42, HOUR_NS, slow
        )  # needed at the top of the next hour
        early = rows(16, 10)
        feed.submit(
            3, early[-1][0], 16, 10, 1, 42, BAR_NS, early
        )  # needed two minutes after its candle
        other = with_series(hub.feed("e", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE))
        late_rows = rows(16, 12)
        other.submit(3, late_rows[-1][0], 16, 10, 1, 42, BAR_NS, late_rows)  # a third: one must go
        self.assertEqual(hub.status()["dropped"], 1)
        server.gate.set()
        wait_for(lambda: len(server.posts()) == 3 and hub.status()["queued"] == 0)
        served = [p[2]["interval_seconds"] for p in server.posts()[1:]]
        self.assertEqual(
            served, [60, 60]
        )  # the hour request (the latest deadline) was the one dropped

    def test_a_request_asked_for_after_its_usable_time_is_not_counted_late(self) -> None:
        # the end of a history replay asks for the last CLOSED hour: its usable time has passed
        wall = {"now": (HNOW + 1) * 3600.0 + 10 * 60}
        hub, _server, _ = self.make_hub(wall=lambda: wall["now"])
        feed = with_series(hub.feed("d", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE))
        self.settle(hub)
        window = hour_rows(16, HNOW)
        feed.submit(2, window[-1][0], 16, 10, 1, 42, HOUR_NS, window)
        wait_for(lambda: feed.received == 1)
        self.assertEqual((feed.late, hub.status()["late"], hub.status()["already_due"]), (0, 0, 1))


class TestRound2(HubCase):
    def test_a_new_request_with_the_latest_deadline_is_refused_not_an_urgent_one_evicted(
        self,
    ) -> None:
        hub, server, _ = self.make_hub(max_queue=2)
        self.settle(hub)
        server.gate = threading.Event()
        server.entered.clear()
        self.ask(hub.feed("busy", "I", "B"), block=7)
        server.entered.wait(5)
        a = with_series(hub.feed("a", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE))
        b = with_series(hub.feed("b", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE))
        c = with_series(hub.feed("c", "BTCUSDT-LINEAR.BYBIT", MIN_TYPE))
        for feed, end in ((a, 10), (b, 11)):
            w = rows(16, end)
            feed.submit(3, w[-1][0], 16, 10, 1, 42, BAR_NS, w)
        w = rows(16, 40)  # needed later than both queued ones
        c.submit(3, w[-1][0], 16, 10, 1, 42, BAR_NS, w)
        self.assertEqual(hub.status()["queued"], 2)
        self.assertEqual(hub.status()["dropped"], 1)
        server.gate.set()
        wait_for(lambda: len(server.posts()) == 3 and hub.status()["queued"] == 0)
        ends = [p[2]["candles"][-1]["ts"] for p in server.posts()[1:]]
        self.assertEqual(ends, [rows(16, 10)[-1][0] // 10**9, rows(16, 11)[-1][0] // 10**9])
        self.assertEqual(c.received, 0)

    def test_on_a_tie_the_queued_request_goes_and_the_new_one_is_kept(self) -> None:
        # Patch D47: the overflow rule for equal deadlines. Three requests due at the same instant (the same
        # candle, different seeds so they are different jobs) and room for two: the new one is NOT refused,
        # the one that has waited longest goes.
        hub, server, _ = self.make_hub(max_queue=2)
        self.settle(hub)
        server.gate = threading.Event()
        server.entered.clear()
        self.ask(hub.feed("busy", "I", "B"), block=7)
        server.entered.wait(5)
        first, second, third = (
            with_series(hub.feed(name, "BTCUSDT-LINEAR.BYBIT", MIN_TYPE)) for name in "abc"
        )
        w = rows(16, 10)
        for feed, seed in ((first, 41), (second, 42), (third, 43)):
            feed.submit(3, w[-1][0], 16, 10, 1, seed, BAR_NS, w)
        self.assertEqual(hub.status()["queued"], 2)
        self.assertEqual(hub.status()["dropped"], 1)
        server.gate.set()
        wait_for(lambda: len(server.posts()) == 3 and hub.status()["queued"] == 0)
        self.assertEqual(
            [p[2]["seed"] for p in server.posts()[1:]], [42, 43]
        )  # served in arrival order; the oldest, 41, went
        self.assertEqual((first.received, second.received, third.received), (0, 1, 1))
        # and a new request due STRICTLY later is refused instead (the test above this one)

    def test_the_catalog_warm_up_is_never_asked_for_more_than_the_cap(self) -> None:
        import catalog_warmup

        # the strategy asks the data client for at most WARMUP_BARS + 5 (capped at the old limit); the
        # catalog preparation handles 5000 bars at most and declines anything longer (no partial read)
        plan, why = catalog_warmup.make_plan(
            object(),
            0,
            warmup_bars=100_000,
            bar_type="BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
        )
        self.assertIsNone(plan)
        self.assertIn("more than the 5000", why)
