"""
Patch K3 on the node: Kronos forks in live and paper trading (`kronos_feed.py`, `node_status.py`).

* a fork block's request names its model, the answer must name the same fork, the cache key carries the
  model (a base value is never served to a fork block and the reverse);
* a refusal about the fork gives the block NO value and a per-deployment problem, and never puts the hub
  into its problem and back-off state; it clears when a later answer is good; one log line each way;
* the attach-time look at each fork (`GET /models/resolve`) never blocks, never stops anything;
* INVARIANT A: a strategy that names no fork is served exactly as by main (request bytes, cache keys, hub
  state, counters, status document, log lines). `TestBaseIsAsOnMain` pins values computed on main and,
  when the node folder of before the change is mounted (`K3_MAIN_NODE`), runs main's `kronos_feed.py` and the patched one on
  the same script and compares everything;
* INVARIANT B: the capability `kronos_models` is published only by a supervisor that has this code and a
  child that reports it; main's supervisor with the new child does not publish it;
* INVARIANT C: a module compiled before K2 / K3 (no `models` in its plan) is served as before.

Run in the node image (never inside the live node container):
`docker run --rm --network none -v "$PWD/node:/app:ro" -v "$PWD:/repo:ro" -e GOLDEN_DIR=/repo/platform/golden \
 [-v "<earlier export>/node:/main_node:ro" -e K3_MAIN_NODE=/main_node] -w /app ghcr.io/alertx1978/zevs-node:1.0.0 \
 python -m unittest test_k3_kronos_forks`
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import kronos_feed
import run_node
from test_deployment_engine import BTC, dep
from test_kronos_feed import (
    BAR_NS,
    GOLDEN,
    STUB_PATH,
    T0,
    Clock,
    HubCase,
    StrategyDouble,
    answer,
    load_stub,
    wait_for,
)
from test_platform import make_manifest
from test_runtime import runtime_doc

import deployment as platform_deployment
import manifest
import node_status
import settings

HAVE_NAUTILUS = importlib.util.find_spec("nautilus_trader") is not None
MAIN_NODE = os.environ.get("K3_MAIN_NODE")
REF = "fk-1a2b3c4d:9f3c2a7b1e4d5a60"
OTHER = "fk-5e6f7a8b:0011223344556677"
FORK_ID = "fk-1a2b3c4d"


def base_rows(n: int = 64) -> list[kronos_feed.Row]:
    """
    The window the pinned values of main were computed with.
    """
    return [
        (T0 + k * BAR_NS, 100 + k * 0.1, 101 + k * 0.1, 99 + k * 0.1, 100.05 + k * 0.1, 5.0)
        for k in range(n)
    ]


def echo(ref: str) -> dict[str, str]:
    fork_id, _, prefix = ref.partition(":")
    return {"id": fork_id, "weights_sha256": prefix + "0" * 48}


def refusal(code: str, ref: str = REF) -> dict[str, Any]:
    return {"detail": {"code": code, "message": "no", "model": ref}}


class ForkServer:
    """
    A scriptable forecaster that knows forks: records the RAW body of every call, answers a base request
    with a forecast, a fork request with a forecast that names the fork (or with a refusal), and
    `/models/resolve` the same way.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bytes | None]] = []
        self.lock = threading.Lock()
        self.refusals: dict[str, tuple[int, Any]] = {}  # ref -> (status, body) for forecasts
        self.resolve_refusals: dict[str, tuple[int, Any]] = {}
        self.ignore_model = False  # a forecaster that does not know the field: no echo
        self.echo_override: dict[str, dict[str, str] | None] = {}  # ref -> what it echoes
        self.base: tuple[int, Any] | None = None  # (status, body) for every base request
        self.any_post: tuple[int, Any] | None = None  # (status, body) for EVERY forecast request
        self.raises: BaseException | None = None
        self.resolve_raises: BaseException | None = None
        self.resolve_gate: threading.Event | None = None
        self.resolve_entered = threading.Event()
        self.post_delay = 0.0

    def __call__(
        self, method: str, path: str, body: bytes | None, timeout: float
    ) -> tuple[int, Any]:
        with self.lock:
            self.calls.append((method, path, body))
        if path == "/info":
            return 200, {"model": "m"}
        if path.startswith("/models/resolve?"):
            self.resolve_entered.set()
            if self.resolve_gate is not None:
                self.resolve_gate.wait(10)
            if self.resolve_raises is not None:
                raise self.resolve_raises
            ref = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["model"][0]
            if ref in self.resolve_refusals:
                return self.resolve_refusals[ref]
            return 200, {"model": ref, "fork": echo(ref), "used_ranges": []}
        if self.raises is not None:
            raise self.raises
        if self.post_delay:
            time.sleep(self.post_delay)
        doc = json.loads(body) if body else {}
        ref = doc.get("model")
        if self.any_post is not None:
            return self.any_post
        if ref is None:
            return self.base or (200, answer())
        if ref in self.refusals:
            return self.refusals[ref]
        good = answer()
        if not self.ignore_model:
            good["fork"] = self.echo_override[ref] if ref in self.echo_override else echo(ref)
            if good["fork"] is None:
                del good["fork"]
        return 200, good

    def posts(self) -> list[dict[str, Any]]:
        return [json.loads(b) for m, p, b in self.calls if m == "POST" and b]

    def raw_posts(self) -> list[bytes]:
        return [b for m, _p, b in self.calls if m == "POST" and b]

    def resolves(self) -> list[str]:
        return [p for m, p, _b in self.calls if m == "GET" and p.startswith("/models/resolve")]


class ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def lines(self, text: str = "") -> list[str]:
        return [r.getMessage() for r in self.records if text in r.getMessage()]


class ForkCase(HubCase):
    def make_hub(self, **kw: Any) -> tuple[kronos_feed.KronosHub, ForkServer, Clock]:  # type: ignore[override]
        server = ForkServer()
        clock = Clock()
        hub = kronos_feed.KronosHub("http://forecaster:8090", transport=server, clock=clock, **kw)
        self.addCleanup(hub.stop)
        return hub, server, clock

    def setUp(self) -> None:
        self.log = ListHandler()
        logger = logging.getLogger("kronos_feed")
        logger.addHandler(self.log)
        self.addCleanup(logger.removeHandler, self.log)
        old_level = logger.level
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.setLevel, old_level)

    def fork_feed(
        self,
        hub: kronos_feed.KronosHub,
        models: dict[int, Any] | None = None,
        label: str = "dep",
    ) -> kronos_feed.KronosFeed:
        feed = hub.feed(
            label, "BTCUSDT-LINEAR.BYBIT", "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL"
        )
        feed.set_models(
            {2: REF} if models is None else models, {2: (64, 10, 2, 42, 0), 3: (64, 10, 2, 42, 0)}
        )
        return feed

    def submit(self, feed: kronos_feed.KronosFeed, block: int = 2, end: int = 63) -> int:
        window = base_rows(end + 1)[-64:]
        feed.submit(block, window[-1][0], 64, 10, 2, 42, BAR_NS, window)
        return window[-1][0]


class TestTheRequest(ForkCase):
    def test_a_fork_block_asks_for_its_model_and_a_base_block_does_not(self) -> None:
        hub, server, _ = self.make_hub()
        feed = self.fork_feed(hub)
        self.settle(hub)
        self.submit(feed, 2)
        self.submit(feed, 3)
        wait_for(lambda: len(server.posts()) == 2)
        by_block = {("model" in p): p for p in server.posts()}
        self.assertEqual(by_block[True]["model"], REF)
        self.assertNotIn("model", by_block[False])  # no `model: base` either

    def test_the_body_of_a_base_block_is_the_body_of_main(self) -> None:
        body = kronos_feed.request_body(base_rows(), BAR_NS, 10, 2, 42)
        self.assertEqual(
            hashlib.sha256(body).hexdigest(),
            "31f73e49a6cba9b70e1e46fcf400defbea79c4541f09a88d2edcb4965a2e0c28",
        )
        self.assertEqual(len(body), 5628)
        with_model = kronos_feed.request_body(base_rows(), BAR_NS, 10, 2, 42, REF)
        self.assertTrue(with_model.startswith(body[:-1]))  # only the model is added, at the end
        self.assertEqual(json.loads(with_model)["model"], REF)
        self.assertEqual(
            kronos_feed.request_body(base_rows(), BAR_NS, 10, 2, 42, None), body
        )  # None is not "base"

    def test_the_cache_key_of_a_base_block_is_the_key_of_main(self) -> None:
        hub = kronos_feed.KronosHub(
            "http://x", transport=ForkServer(), autostart=False, clock=Clock()
        )
        feed = hub.feed("d", "I", "B")
        rows_ = base_rows()
        feed.submit(2, rows_[-1][0], 64, 10, 2, 42, BAR_NS, rows_)
        self.assertEqual(
            list(hub._queue), ["1d617fc1776cebd46cbc3e7ff9bf0b88bafd4d2e614eb1f6a8e5a5fc6e4d3e12"]
        )

    def test_the_fork_is_part_of_the_cache_key(self) -> None:
        hub = kronos_feed.KronosHub(
            "http://x", transport=ForkServer(), autostart=False, clock=Clock()
        )
        base = hub.feed("base", "I", "B")
        one = hub.feed("one", "I", "B")
        one.set_models({2: REF}, {2: ()})
        two = hub.feed("two", "I", "B")
        two.set_models({2: OTHER}, {2: ()})
        rows_ = base_rows()
        for feed in (base, one, two):
            feed.submit(2, rows_[-1][0], 64, 10, 2, 42, BAR_NS, rows_)
        self.assertEqual(len(hub._queue), 3)  # the same window, three models, three requests

    def test_a_base_value_is_never_served_to_a_fork_block_and_the_reverse(self) -> None:
        hub, server, _ = self.make_hub()
        base, fork = hub.feed("base", "I", "B"), hub.feed("fork", "I", "B")
        fork.set_models({2: REF}, {2: ()})
        self.settle(hub)
        made = self.submit(base)
        wait_for(lambda: base.received == 1)
        self.submit(fork)  # the same window: must be asked, not served from the base value
        wait_for(lambda: fork.received == 1)
        self.assertEqual(len(server.posts()), 2)
        self.assertEqual(hub.status()["cache_hits"], 0)
        # the reverse: the fork's value is not served to a base block
        other = hub.feed("base2", "I", "B")
        self.submit(other)  # base again: its own cached value
        self.assertEqual(hub.status()["cache_hits"], 1)
        self.assertEqual(len(server.posts()), 2)
        self.assertEqual(other.get(2, made + BAR_NS)[0], made)
        fork2 = hub.feed("fork2", "I", "B")
        fork2.set_models({2: REF}, {2: ()})
        self.submit(fork2)  # the same fork: shared
        self.assertEqual(len(server.posts()), 2)
        self.assertEqual(hub.status()["cache_hits"], 2)


class TestTheAnswerNamesTheFork(ForkCase):
    def run_one(
        self, server: ForkServer
    ) -> tuple[kronos_feed.KronosFeed, kronos_feed.KronosHub, int]:
        hub = self.hub_for(server)
        feed = self.fork_feed(hub)
        self.settle(hub)
        made = self.submit(feed)
        wait_for(lambda: hub.status()["queued"] == 0 and not hub.status()["in_flight"])
        return feed, hub, made

    def hub_for(self, server: ForkServer) -> kronos_feed.KronosHub:
        hub = kronos_feed.KronosHub("http://forecaster:8090", transport=server, clock=Clock())
        self.addCleanup(hub.stop)
        return hub

    def test_a_good_answer_is_a_value(self) -> None:
        feed, hub, made = self.run_one(ForkServer())
        wait_for(lambda: feed.received == 1)
        self.assertEqual(feed.get(2, made + BAR_NS)[0], made)
        self.assertEqual(feed.status()["forks"]["2"]["state"], "ok")

    def test_an_answer_without_the_echo_is_refused(self) -> None:
        server = ForkServer()
        server.ignore_model = True  # a forecaster that does not know the field
        feed, hub, made = self.run_one(server)
        self.assertEqual(feed.received, 0)
        self.assertIsNone(feed.get(2, made + BAR_NS))
        self.assertEqual(hub._results, {})  # never cached
        doc = feed.status()["forks"]["2"]
        self.assertEqual((doc["state"], doc["code"]), ("problem", "fork_unconfirmed"))
        self.assertIsNone(hub.problem)  # the hub is fine
        self.assertEqual(hub.status()["rejected"], 1)

    def test_an_answer_for_another_fork_is_refused(self) -> None:
        server = ForkServer()
        server.echo_override[REF] = echo(OTHER)
        feed, hub, made = self.run_one(server)
        self.assertEqual(feed.received, 0)
        self.assertEqual(feed.status()["forks"]["2"]["code"], "fork_answer_other")

    def test_the_hash_prefix_is_compared_too(self) -> None:
        server = ForkServer()
        server.echo_override[REF] = {"id": FORK_ID, "weights_sha256": "0" * 64}
        feed, hub, made = self.run_one(server)
        self.assertEqual(feed.received, 0)
        self.assertEqual(feed.status()["forks"]["2"]["code"], "fork_answer_other")
        # a malformed echo is refused, not raised
        for bad in ("x", ["a"], {"id": FORK_ID}, {"id": FORK_ID, "weights_sha256": 7}):
            self.assertFalse(kronos_feed._echo_matches({"fork": bad}, REF), bad)
        self.assertFalse(kronos_feed._echo_matches(None, REF))
        self.assertTrue(kronos_feed._echo_matches({"fork": echo(REF)}, REF))

    def test_a_base_block_is_not_checked(self) -> None:
        server = ForkServer()
        server.ignore_model = True
        hub = self.hub_for(server)
        feed = hub.feed("b", "I", "B")
        self.settle(hub)
        made = self.submit(feed)
        wait_for(lambda: feed.received == 1)
        self.assertEqual(feed.get(2, made + BAR_NS)[0], made)
        self.assertNotIn("forks", feed.status())


class TestARefusalIsOnlyTheForks(ForkCase):
    CODES = [
        (404, "fork_missing"),
        (409, "fork_not_ready"),
        (409, "fork_weights_differ"),
        (409, "fork_weights_corrupt"),
        (409, "fork_other_base"),
        (409, "fork_other_architecture"),
        (409, "fork_unreadable"),
        (409, "fork_fingerprint_mismatch"),
        (500, "fork_load_failed"),
        (503, "forks_unavailable"),
        (422, "model_malformed"),
    ]

    def test_each_refusal_gives_no_value_and_leaves_the_hub_alone(self) -> None:
        for status, code in self.CODES:
            with self.subTest(code=code):
                hub, server, _ = self.make_hub()
                server.refusals[REF] = (status, refusal(code))
                feed = self.fork_feed(hub)
                base = hub.feed("base", "I", "B")
                self.settle(hub)
                made = self.submit(feed)
                wait_for(lambda: hub.status()["rejected"] == 1)
                self.assertIsNone(feed.get(2, made + BAR_NS))
                doc = feed.status()["forks"]["2"]
                self.assertEqual((doc["state"], doc["code"]), ("problem", code))
                self.assertTrue(doc["message"])
                self.assertGreater(doc["since"], 0)
                status_doc = hub.status()
                self.assertIsNone(hub.problem)
                self.assertEqual((status_doc["failed"], status_doc["backoff_s"]), (0, 0.0))
                self.assertTrue(status_doc["reachable"])
                # another deployment's base forecast keeps flowing
                made_base = self.submit(base)
                wait_for(lambda: base.received == 1)
                self.assertEqual(base.get(2, made_base + BAR_NS)[0], made_base)
                # the deployment says it (this is what the page shows); a base strategy says nothing
                self.assertEqual(feed.status()["state"], "unavailable")
                self.assertIn(FORK_ID, feed.status()["message"])
                self.assertEqual(base.status()["state"], "ok")

    def test_a_refused_fork_does_not_stop_the_strategys_base_blocks(self) -> None:
        hub, server, _ = self.make_hub()
        server.refusals[REF] = (404, refusal("fork_missing"))
        feed = self.fork_feed(hub)
        self.settle(hub)
        self.submit(feed, 2)
        made = self.submit(feed, 3)
        wait_for(lambda: feed.received == 1)
        self.assertEqual(feed.get(3, made + BAR_NS)[0], made)
        self.assertIsNone(feed.get(2, made + BAR_NS))

    def test_a_503_or_504_without_a_fork_code_is_the_hubs_problem_as_before(self) -> None:
        for status, body in (
            (503, {"detail": "forecaster busy (queue full)"}),
            (503, {"detail": {"code": "something_else"}}),
            (504, None),
        ):
            with self.subTest(status=status, body=body):
                hub, server, _ = self.make_hub()
                server.any_post = (status, body)
                feed = self.fork_feed(hub)
                self.settle(hub)
                self.submit(feed)
                wait_for(lambda: hub.status()["failed"] >= 1)
                self.assertGreater(hub.status()["backoff_s"], 0)
                self.assertNotIn("fork_refused", hub.status())
                self.assertEqual(feed.status()["forks"]["2"]["state"], "ok")  # not the fork's fault

    def test_a_500_or_an_unusable_answer_to_a_fork_is_the_forks_problem_only(self) -> None:
        unusable = {"fork": echo(REF), "predicted": []}
        for status, body in (
            (500, {"detail": "boom"}),
            (500, None),
            (200, None),
            (200, []),
            (200, "text"),
            (200, unusable),
        ):
            with self.subTest(status=status, body=body):
                hub, server, _ = self.make_hub()
                server.any_post = (status, body)
                feed = self.fork_feed(hub)
                self.settle(hub)
                self.submit(feed)
                wait_for(lambda: feed.status()["forks"]["2"]["state"] == "problem")
                self.assertEqual(feed.status()["forks"]["2"]["code"], "fork_load_failed")
                self.assertIsNone(hub.problem)
                self.assertEqual((hub.status()["failed"], hub.status()["backoff_s"]), (0, 0))

    def test_an_ordinary_strategy_beside_a_broken_fork_gets_every_forecast(self) -> None:
        unusable = (200, {"fork": echo(REF), "predicted": []})
        for reply in ((500, None), unusable):
            with self.subTest(reply=reply[0]):
                hub, server, clock = self.make_hub()
                server.refusals[REF] = reply
                base = hub.feed("base", "ETHUSDT-LINEAR.BYBIT", "B")
                fork = self.fork_feed(hub)
                self.settle(hub)
                for bar in range(5):  # the fork asks first
                    before = base.received
                    self.submit(fork, end=63 + bar)
                    self.submit(base, end=63 + bar)
                    wait_for(lambda: base.received == before + 1)
                    clock.now += 60
                self.assertEqual(base.status()["state"], "ok")
                self.assertIsNone(hub.problem)

    def test_the_token_refusal_stays_the_hubs_problem(self) -> None:
        hub, server, _ = self.make_hub()
        server.any_post = (401, {"detail": "bad token"})
        feed = self.fork_feed(hub)
        self.settle(hub)
        self.submit(feed)
        wait_for(lambda: hub.problem is not None)
        self.assertIn("token", hub.problem)

    def test_an_old_forecaster_refuses_the_field_and_that_is_the_forks_problem(self) -> None:
        hub, server, _ = self.make_hub()
        detail = [
            {
                "type": "extra_forbidden",
                "loc": ["body", "model"],
                "msg": "Extra inputs are not permitted",
            }
        ]
        server.refusals[REF] = (422, {"detail": detail})
        feed = self.fork_feed(hub)
        self.settle(hub)
        self.submit(feed)
        wait_for(lambda: feed.status()["forks"]["2"]["state"] == "problem")
        self.assertEqual(feed.status()["forks"]["2"]["code"], "forecaster_old")
        self.assertIsNone(hub.problem)
        self.assertEqual(hub.status()["failed"], 0)

    def test_a_plain_rejection_of_the_candles_is_not_a_fork_problem(self) -> None:
        hub, server, _ = self.make_hub()
        server.refusals[REF] = (422, {"detail": "candles must be evenly spaced"})
        feed = self.fork_feed(hub)
        self.settle(hub)
        self.submit(feed)
        wait_for(lambda: hub.status()["rejected"] == 1)
        self.assertEqual(feed.status()["forks"]["2"]["state"], "ok")
        self.assertNotIn("fork_refused", hub.status())

    def test_it_is_asked_again_on_the_normal_schedule_only(self) -> None:
        hub, server, _ = self.make_hub()
        server.refusals[REF] = (404, refusal("fork_missing"))
        feed = self.fork_feed(hub)
        self.settle(hub)
        before = len(server.calls)
        self.submit(feed, end=63)
        wait_for(lambda: hub.status()["rejected"] == 1)
        time.sleep(0.3)  # nothing retries by itself
        self.assertEqual(len(server.calls) - before, 1)
        self.assertEqual(hub.status()["queued"], 0)
        self.assertIsNone(hub._probe_due)
        self.submit(feed, end=68)  # the next due forecast asks once more
        wait_for(lambda: hub.status()["rejected"] == 2)
        self.assertEqual(len(server.calls) - before, 2)

    def test_a_shared_job_gives_every_waiting_deployment_the_problem(self) -> None:
        hub, server, _ = self.make_hub()
        server.refusals[REF] = (404, refusal("fork_missing"))
        a, b = self.fork_feed(hub, label="a"), self.fork_feed(hub, label="b")
        self.settle(hub)
        server.post_delay = 0.2
        self.submit(a)
        self.submit(b)
        wait_for(lambda: a.status()["forks"]["2"]["state"] == "problem")
        wait_for(lambda: b.status()["forks"]["2"]["state"] == "problem")
        self.assertEqual(len(server.posts()), 1)


class TestTheProblemClears(ForkCase):
    def test_a_good_answer_clears_it_and_the_value_is_the_new_one(self) -> None:
        hub, server, _ = self.make_hub()
        server.refusals[REF] = (409, refusal("fork_not_ready"))
        feed = self.fork_feed(hub)
        self.settle(hub)
        self.submit(feed, end=63)
        wait_for(lambda: feed.status()["forks"]["2"]["state"] == "problem")
        del server.refusals[REF]
        made = self.submit(feed, end=68)
        wait_for(lambda: feed.received == 1)
        self.assertEqual(feed.status()["forks"]["2"]["state"], "ok")
        self.assertIsNone(feed.status()["forks"]["2"]["since"])
        self.assertEqual(feed.get(2, made + BAR_NS)[0], made)

    def test_an_old_fork_value_is_not_shown_while_the_fork_is_refused(self) -> None:
        hub, server, _ = self.make_hub()
        feed = self.fork_feed(hub)
        self.settle(hub)
        made = self.submit(feed, end=63)
        wait_for(lambda: feed.received == 1)
        self.assertIsNotNone(feed.get(2, made + BAR_NS))
        server.refusals[REF] = (404, refusal("fork_missing"))
        self.submit(feed, end=68)
        wait_for(lambda: feed.status()["forks"]["2"]["state"] == "problem")
        self.assertIsNone(feed.get(2, made + 6 * BAR_NS))  # held no longer: no value at all
        self.assertEqual(feed.received, 1)

    def test_a_cached_good_value_clears_it_too(self) -> None:
        hub, server, _ = self.make_hub()
        first, second = self.fork_feed(hub, label="a"), self.fork_feed(hub, label="b")
        self.settle(hub)
        self.submit(first, end=63)
        wait_for(lambda: first.received == 1)
        second._fork_problem(2, "fork_missing")
        self.assertEqual(second.status()["forks"]["2"]["state"], "problem")
        self.submit(second, end=63)  # answered from the hub's cache: it was checked when made
        self.assertEqual(second.status()["forks"]["2"]["state"], "ok")

    def test_the_problem_keeps_its_start_time_and_follows_a_change_of_reason(self) -> None:
        hub = kronos_feed.KronosHub(
            "http://x", transport=ForkServer(), autostart=False, clock=Clock(), wall=lambda: 5000.0
        )
        feed = self.fork_feed(hub)
        feed._fork_problem(2, "fork_missing")
        first = feed.status()["forks"]["2"]
        self.assertEqual(first["since"], 5000.0)
        hub._wall = lambda: 6000.0
        feed._fork_problem(2, "fork_missing")  # same reason: nothing changes
        self.assertEqual(feed.status()["forks"]["2"], first)
        feed._fork_problem(2, "fork_not_ready")  # another reason: the start time stays
        self.assertEqual(feed.status()["forks"]["2"]["since"], 5000.0)
        self.assertEqual(feed.status()["forks"]["2"]["code"], "fork_not_ready")


class TestTheLog(ForkCase):
    def test_a_fork_that_stays_missing_logs_one_line_not_one_per_request(self) -> None:
        hub, server, clock = self.make_hub()
        server.refusals[REF] = (404, refusal("fork_missing"))
        feed = self.fork_feed(hub)
        self.settle(hub)
        for end in range(63, 63 + 40):
            self.submit(feed, end=end)
            wait_for(lambda: hub.status()["queued"] == 0 and not hub.status()["in_flight"])
            clock.now += 1000.0  # days pass: still one line per start, the repeats are silent
        self.assertGreaterEqual(hub.status()["rejected"], 30)
        self.assertEqual(len(self.log.lines("Kronos fork fk-1a2b3c4d")), 1)
        self.assertIn("no longer exists", self.log.lines("Kronos fork")[0])
        self.assertIn("dep", self.log.lines("Kronos fork")[0])

    def test_the_start_and_the_end_are_one_line_each(self) -> None:
        hub, server, _ = self.make_hub()
        server.refusals[REF] = (404, refusal("fork_missing"))
        feed = self.fork_feed(hub)
        self.settle(hub)
        for end in (63, 64, 65):
            self.submit(feed, end=end)
            wait_for(lambda: hub.status()["queued"] == 0 and not hub.status()["in_flight"])
        del server.refusals[REF]
        self.submit(feed, end=66)
        wait_for(lambda: feed.received == 1)
        lines = self.log.lines("Kronos fork")
        self.assertEqual(len(lines), 2, lines)
        self.assertIn("not available", lines[0])
        self.assertIn("available again", lines[1])
        warn = [r for r in self.log.records if "not available" in r.getMessage()]
        self.assertEqual(warn[0].levelno, logging.WARNING)

    def test_a_problem_that_is_never_started_logs_nothing(self) -> None:
        hub, server, _ = self.make_hub()
        feed = self.fork_feed(hub)
        self.settle(hub)
        self.submit(feed)
        wait_for(lambda: feed.received == 1)
        self.assertEqual(self.log.lines("Kronos fork"), [])


class TestTheLookAtAttach(ForkCase):
    def strategy_attach(
        self, hub: kronos_feed.KronosHub, models: Any = None, blocks: Any = None
    ) -> tuple[Any, Any]:
        plan = {
            "bar_ns": BAR_NS,
            "blocks": blocks or {2: (64, 10, 2, 42, 0), 3: (64, 10, 2, 42, 0)},
        }
        if models is not None:
            plan["models"] = models

        class Double(StrategyDouble):
            def kronos_plan(self) -> dict:
                return plan

        strategy = Double()
        dep = {"deployment_id": "dep1", "instrument_id": "BTCUSDT-LINEAR.BYBIT", "bar_type": "B"}
        feed = kronos_feed.attach(strategy, dep, hub=hub, deploy_dir=tempfile.gettempdir())
        return strategy, feed

    def test_one_look_per_distinct_fork(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        _strategy, feed = self.strategy_attach(hub, {2: REF, 3: REF})
        hub.wait_resolves()
        self.assertEqual(len(server.resolves()), 1)
        self.assertEqual(
            server.resolves()[0], "/models/resolve?model=fk-1a2b3c4d%3A9f3c2a7b1e4d5a60"
        )
        _s, feed2 = self.strategy_attach(hub, {2: REF, 3: OTHER})
        hub.wait_resolves()
        self.assertEqual(len(server.resolves()), 3)  # two more: one per distinct fork of the second
        self.assertEqual(feed.status()["forks"]["2"]["state"], "ok")

    def test_a_refusal_shows_before_the_first_forecast_is_due(self) -> None:
        hub, server, _ = self.make_hub()
        server.resolve_refusals[REF] = (404, refusal("fork_missing"))
        self.settle(hub)
        _s, feed = self.strategy_attach(hub, {2: REF})
        hub.wait_resolves()
        doc = feed.status()["forks"]["2"]
        self.assertEqual((doc["state"], doc["code"]), ("problem", "fork_missing"))
        self.assertEqual(server.posts(), [])  # no forecast was asked for
        self.assertIsNone(hub.problem)
        self.assertEqual(len(self.log.lines("Kronos fork fk-1a2b3c4d")), 1)

    def test_an_old_forecaster_and_an_unreachable_one(self) -> None:
        hub, server, _ = self.make_hub()
        server.resolve_refusals[REF] = (
            404,
            {"detail": "Not Found"},
        )  # no such route: an old forecaster
        _s, feed = self.strategy_attach(hub, {2: REF})
        hub.wait_resolves()
        self.assertEqual(feed.status()["forks"]["2"]["code"], "forecaster_old")
        server.resolve_refusals.clear()
        server.resolve_raises = ConnectionRefusedError()
        _s, feed = self.strategy_attach(hub, {2: REF})
        hub.wait_resolves()
        self.assertEqual(feed.status()["forks"]["2"]["code"], "forecaster_unreachable")
        server.resolve_raises = TimeoutError()
        _s, feed = self.strategy_attach(hub, {2: REF})
        hub.wait_resolves()
        self.assertEqual(feed.status()["forks"]["2"]["code"], "forecaster_unreachable")

    def test_an_answer_for_another_fork_is_a_problem(self) -> None:
        hub, server, _ = self.make_hub()
        server.resolve_refusals[REF] = (200, {"model": REF, "fork": echo(OTHER)})
        _s, feed = self.strategy_attach(hub, {2: REF})
        hub.wait_resolves()
        self.assertEqual(feed.status()["forks"]["2"]["code"], "fork_answer_other")

    def test_attach_does_not_wait_for_the_look(self) -> None:
        hub, server, _ = self.make_hub()
        server.resolve_gate = threading.Event()
        self.addCleanup(server.resolve_gate.set)
        started = time.monotonic()
        _s, feed = self.strategy_attach(hub, {2: REF})
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertTrue(server.resolve_entered.wait(5))
        self.assertIsNotNone(feed)
        # the hub's own queue is not held up either: a base forecast flows while the look waits
        base = hub.feed("base", "I", "B")
        self.settle(hub)
        made = self.submit(base)
        wait_for(lambda: base.received == 1)
        self.assertEqual(base.get(2, made + BAR_NS)[0], made)
        server.resolve_gate.set()
        hub.wait_resolves()

    def test_the_look_never_changes_the_hub(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        before = hub.status()
        server.resolve_raises = ConnectionRefusedError()
        self.strategy_attach(hub, {2: REF})
        hub.wait_resolves()
        self.assertEqual({**hub.status(), "feeds": 0}, {**before, "feeds": 0})

    def test_a_reference_that_is_not_valid_is_never_sent_and_has_no_value(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        for bad in (
            "fk-1a2b3c4d",
            "fk-1a2b3c4d:9f3c2a7b1e4d5a6",
            "fk-1a2b3c4d:9f3c2a7b1e4d5a60\n",
            "../fk-1a2b3c4d:9f3c2a7b1e4d5a60",
            "FK-1A2B3C4D:9F3C2A7B1E4D5A60",
            "base",
            "",
            None,
            7,
        ):
            with self.subTest(bad=bad):
                strategy, feed = self.strategy_attach(hub, {2: bad})
                hub.wait_resolves()
                self.assertIsNotNone(feed)
                made = self.submit(feed, 2)
                self.submit(feed, 3)  # the other block is a base block: it is asked
                wait_for(lambda: feed.received == 1)
                self.assertEqual([p.get("model") for p in server.posts()[-1:]], [None])
                self.assertEqual([p for p in server.posts() if "model" in p], [])
                self.assertIsNone(feed.get(2, made + BAR_NS))
                self.assertEqual(feed.status()["forks"]["2"]["code"], "model_malformed")
                self.assertEqual(feed.status()["forks"]["2"]["state"], "problem")
        self.assertEqual(server.resolves(), [])

    def test_models_that_are_not_a_mapping_block_every_block(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        _s, feed = self.strategy_attach(hub, ["fk-1a2b3c4d:9f3c2a7b1e4d5a60"])
        hub.wait_resolves()
        self.assertEqual(sorted(feed.status()["forks"]), ["2", "3"])
        self.submit(feed, 2)
        self.submit(feed, 3)
        time.sleep(0.2)
        self.assertEqual(server.posts(), [])

    def test_a_block_the_plan_does_not_have_is_ignored(self) -> None:
        hub, server, _ = self.make_hub()
        _s, feed = self.strategy_attach(hub, {9: REF})
        hub.wait_resolves()
        self.assertNotIn("forks", feed.status())
        self.assertEqual(server.resolves(), [])

    def test_the_hub_thread_never_touches_the_strategy(self) -> None:
        hub, server, _ = self.make_hub()
        server.refusals[REF] = (404, refusal("fork_missing"))
        self.settle(hub)
        me = threading.get_ident()
        strategy, feed = self.strategy_attach(hub, {2: REF})
        self.submit(feed)
        wait_for(lambda: feed.status()["forks"]["2"]["state"] == "problem")
        hub.wait_resolves()
        self.assertEqual({tid for _name, tid in strategy._seen}, {me})


def attach_double(hub: kronos_feed.KronosHub, models: Any) -> tuple[Any, Any]:
    plan = {
        "bar_ns": BAR_NS,
        "blocks": {2: (64, 10, 2, 42, 0), 3: (64, 10, 2, 42, 0)},
        "models": models,
    }

    class Double(StrategyDouble):
        def kronos_plan(self) -> dict:
            return plan

    strategy = Double()
    dep = {"deployment_id": "dep1", "instrument_id": "BTCUSDT-LINEAR.BYBIT", "bar_type": "B"}
    return strategy, kronos_feed.attach(strategy, dep, hub=hub, deploy_dir=tempfile.gettempdir())


class TestTheLookNeverOverridesAnAnswer(ForkCase):
    """
    The attach-time look is a hint for the time before the first answer. Once the forecaster has answered for
    a block (a good forecast or a refusal) a late look result changes nothing.
    """

    def test_a_late_failed_look_does_not_hide_a_good_forecast(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        server.resolve_gate = threading.Event()
        self.addCleanup(server.resolve_gate.set)
        server.resolve_raises = TimeoutError()
        _s, feed = attach_double(hub, {2: REF})
        self.assertTrue(server.resolve_entered.wait(5))
        made = self.submit(feed)
        wait_for(lambda: feed.received == 1)
        self.assertIsNotNone(feed.get(2, made + BAR_NS))
        server.resolve_gate.set()  # now the held look ends with a timeout
        hub.wait_resolves()
        self.assertEqual(feed.status()["forks"]["2"]["state"], "ok")
        self.assertEqual(feed.get(2, made + BAR_NS)[0], made)
        self.assertEqual(self.log.lines("Kronos fork fk-1a2b3c4d"), [])

    def test_a_late_failed_look_does_not_change_the_reason_of_a_refusal(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        server.refusals[REF] = (404, refusal("fork_missing"))
        server.resolve_gate = threading.Event()
        self.addCleanup(server.resolve_gate.set)
        server.resolve_raises = TimeoutError()
        _s, feed = attach_double(hub, {2: REF})
        self.assertTrue(server.resolve_entered.wait(5))
        self.submit(feed)
        wait_for(lambda: feed.status()["forks"]["2"]["state"] == "problem")
        server.resolve_gate.set()
        hub.wait_resolves()
        self.assertEqual(feed.status()["forks"]["2"]["code"], "fork_missing")
        self.assertEqual(len(self.log.lines("Kronos fork fk-1a2b3c4d")), 1)

    def test_a_look_that_ends_before_any_answer_still_sets_the_problem(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        server.resolve_refusals[REF] = (404, refusal("fork_missing"))
        _s, feed = attach_double(hub, {2: REF})
        hub.wait_resolves()
        self.assertEqual(feed.status()["forks"]["2"]["code"], "fork_missing")
        self.assertEqual(len(self.log.lines("Kronos fork fk-1a2b3c4d")), 1)

    def test_a_late_good_look_does_not_clear_a_refusal(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        server.refusals[REF] = (409, refusal("fork_not_ready"))
        server.resolve_gate = threading.Event()
        self.addCleanup(server.resolve_gate.set)
        _s, feed = attach_double(hub, {2: REF})
        self.assertTrue(server.resolve_entered.wait(5))
        made = self.submit(feed)
        wait_for(lambda: feed.status()["forks"]["2"]["state"] == "problem")
        server.resolve_gate.set()  # the look ends well
        hub.wait_resolves()
        doc = feed.status()["forks"]["2"]
        self.assertEqual((doc["state"], doc["code"]), ("problem", "fork_not_ready"))
        self.assertIsNone(feed.get(2, made + BAR_NS))
        self.assertEqual(len(self.log.lines("Kronos fork fk-1a2b3c4d")), 1)

    def test_the_look_cannot_set_a_problem_on_a_block_with_a_held_value(self) -> None:
        # why no old value can show under a look problem: a value only exists after an answer, and an answered
        # block ignores the look
        hub, _server, _ = self.make_hub()
        feed = self.fork_feed(hub)
        feed._deliver(2, 5 * BAR_NS, 100.0, (101.0, 102.0, 99.0, None))
        feed._fork_ok(2)
        feed._fork_problem_for(REF, "forecaster_unreachable")
        self.assertEqual(feed.status()["forks"]["2"]["state"], "ok")
        self.assertIsNotNone(feed.get(2, 9 * BAR_NS))


class TestAFailedForkRequestIsTheHubsProblem(ForkCase):
    def test_a_refused_connection_is_a_hub_problem_as_before(self) -> None:
        for exc in (ConnectionRefusedError(),):
            with self.subTest(exc=type(exc).__name__):
                hub, server, _ = self.make_hub()
                server.raises = exc
                feed = self.fork_feed(hub)
                self.settle(hub)
                self.submit(feed)
                wait_for(lambda: hub.problem is not None)
                self.assertGreater(hub.status()["backoff_s"], 0)
                self.assertEqual(feed.status()["forks"]["2"]["state"], "ok")
                self.assertNotIn("fork_refused", hub.status())
                self.assertEqual(self.log.lines("Kronos fork fk-1a2b3c4d"), [])


class TestAForkThatDoesNotAnswerInTime(ForkCase):
    def test_it_is_the_forks_problem_only_and_it_is_asked_again(self) -> None:
        hub, server, clock = self.make_hub()
        answering = server.__call__
        hangs = [True]

        def transport(method: str, path: str, body: bytes | None, timeout: float) -> Any:
            if hangs[0] and body and json.loads(body).get("model"):
                raise TimeoutError
            return answering(method, path, body, timeout)

        hub._transport = transport
        base = hub.feed("base", "ETHUSDT-LINEAR.BYBIT", "B")
        fork = self.fork_feed(hub)
        self.settle(hub)
        for bar in range(5):  # the fork asks first
            refused = hub.status().get("fork_refused", 0)
            before = base.received
            self.submit(fork, end=63 + bar)
            self.submit(base, end=63 + bar)
            wait_for(lambda: base.received == before + 1)
            self.assertEqual(hub.status()["fork_refused"], refused + 1)  # asked again at this bar
            clock.now += 60
        self.assertEqual(fork.status()["forks"]["2"]["code"], "fork_no_answer")
        self.assertEqual(base.status()["state"], "ok")
        self.assertIsNone(hub.problem)
        self.assertEqual((hub.status()["failed"], hub.status()["backoff_s"]), (0, 0))
        hangs[0] = False
        self.submit(fork, end=68)
        wait_for(lambda: fork.status()["forks"]["2"]["state"] == "ok")
        self.assertEqual((fork.status()["state"], fork.status()["message"]), ("ok", ""))


class TestTheLastForecastAfterAShortFault(ForkCase):
    """
    A 500 without a code, an unusable answer or no answer in time keeps the last forecast of the fork in use
    (the strategy holds it until it is 2 x N bars old). A refusal with a fork code drops it at once.
    """

    SHORT = (
        ("500 without a body", (500, None), "fork_load_failed"),
        ("500 without a code", (500, {"detail": "boom"}), "fork_load_failed"),
        ("not a document", (200, "text"), "fork_load_failed"),
        ("unusable answer", (200, {"fork": echo(REF), "predicted": []}), "fork_load_failed"),
        ("no answer in time", TimeoutError(), "fork_no_answer"),
    )
    LASTING = (
        ("gone", (404, refusal("fork_missing")), "fork_missing"),
        ("500 with a code", (500, refusal("fork_load_failed")), "fork_load_failed"),
        ("old forecaster", (422, {"detail": [{"loc": ["body", "model"]}]}), "forecaster_old"),
        ("another model", (200, {**answer(), "fork": echo(OTHER)}), "fork_answer_other"),
        ("no name", (200, answer()), "fork_unconfirmed"),
    )

    def start(self) -> tuple[Any, Any, Any]:
        hub, server, _ = self.make_hub()
        feed = self.fork_feed(hub)
        self.settle(hub)
        return hub, server, feed

    def reply(self, server: Any, hub: Any, feed: Any, reply: Any, end: int) -> None:
        server.raises = reply if isinstance(reply, BaseException) else None
        server.any_post = None if isinstance(reply, BaseException) else reply
        done = hub.status().get("fork_refused", 0)
        before = feed.status()["forks"]["2"]
        self.submit(feed, end=end)
        wait_for(lambda: hub.status().get("fork_refused", 0) == done + 1)
        wait_for(lambda: feed.status()["forks"]["2"] != before or before["state"] == "problem")
        time.sleep(0.05)

    def good(self, server: Any, feed: Any, end: int) -> int:
        server.raises = server.any_post = None
        count = feed.received
        made = self.submit(feed, end=end)
        wait_for(lambda: feed.received == count + 1)
        wait_for(lambda: feed.status()["forks"]["2"]["state"] == "ok")
        return made

    def test_a_short_fault_keeps_the_last_forecast(self) -> None:
        for name, reply, code in self.SHORT:
            with self.subTest(name):
                hub, server, feed = self.start()
                made = self.good(server, feed, 63)
                self.reply(server, hub, feed, reply, 68)
                doc = feed.status()["forks"]["2"]
                self.assertEqual((doc["state"], doc["code"]), ("problem", code))
                self.assertEqual(
                    sorted(doc), ["code", "message", "model", "since", "state"]
                )  # the status is as before
                self.assertEqual(feed.status()["state"], "unavailable")
                self.assertIsNotNone(feed.get(2, made + 6 * BAR_NS))
                self.assertEqual(feed.get(2, made + 6 * BAR_NS)[0], made)
                self.assertIsNone(hub.problem)
                self.assertEqual((hub.status()["failed"], hub.status()["backoff_s"]), (0, 0))

    def test_a_refusal_drops_it_and_no_later_fault_brings_it_back(self) -> None:
        for name, reply, code in self.LASTING:
            with self.subTest(name):
                hub, server, feed = self.start()
                made = self.good(server, feed, 63)
                self.reply(server, hub, feed, reply, 68)
                self.assertEqual(feed.status()["forks"]["2"]["code"], code)
                self.assertIsNone(feed.get(2, made + 6 * BAR_NS))
                end = 73
                for _name, short, _code in self.SHORT:
                    self.reply(server, hub, feed, short, end)
                    self.assertIsNone(feed.get(2, made + 11 * BAR_NS))
                    end += 5
                again = self.good(server, feed, end)
                self.assertEqual(feed.get(2, again + BAR_NS)[0], again)

    def test_a_refusal_after_a_short_fault_with_the_same_code_drops_it(self) -> None:
        hub, server, feed = self.start()
        made = self.good(server, feed, 63)
        self.reply(server, hub, feed, (500, None), 68)
        self.assertIsNotNone(feed.get(2, made + 6 * BAR_NS))
        self.reply(server, hub, feed, (500, refusal("fork_load_failed")), 73)
        wait_for(lambda: feed.get(2, made + 11 * BAR_NS) is None)
        self.assertEqual(len(self.log.lines("Kronos fork fk-1a2b3c4d")), 2)

    def test_a_fault_before_the_first_forecast_gives_no_value(self) -> None:
        for name, reply, code in self.SHORT:
            with self.subTest(name):
                hub, server, feed = self.start()
                self.reply(server, hub, feed, reply, 63)
                self.assertEqual(feed.status()["forks"]["2"]["code"], code)
                self.assertIsNone(feed.get(2, 200 * BAR_NS + T0))
                # there is no last forecast yet: the log must not say that the block has one
                line = self.log.lines("not available")[-1]
                self.assertNotIn("has only its last forecast", line)
                self.assertIn("has at most its last forecast", line)

    def test_the_log_says_whether_the_last_forecast_is_still_used(self) -> None:
        for reply, kept in (((500, None), True), ((404, refusal("fork_missing")), False)):
            with self.subTest(kept=kept):
                self.log.records.clear()
                hub, server, feed = self.start()
                self.good(server, feed, 63)
                self.reply(server, hub, feed, reply, 68)
                (line,) = self.log.lines("not available")
                self.assertEqual("has at most its last forecast" in line, kept, line)
                self.assertEqual("has no forecast until it is" in line, not kept, line)


class TestACompiledExitWithAForecast(ForkCase):
    """
    The exit "price below 50 OR forecast below price" as a compiled module (Bars, Price, Constant 50, Kronos with
    the fork every 5 bars, two Less than, OR, Close position), built the node's way.
    """

    def setUp(self) -> None:
        super().setUp()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        kronos_feed.set_hub(None)
        self.addCleanup(kronos_feed.set_hub, None)
        os.environ["PLATFORM_DEPLOY_DIR"] = self.dir.name
        self.addCleanup(os.environ.pop, "PLATFORM_DEPLOY_DIR", None)

    def run_exit(self, fault: Any) -> tuple[Any, Any, list[int], Any]:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        kronos_feed.set_hub(hub)
        source = (GOLDEN / "forks" / "kronos_fork_exit_or.py").read_text()
        doc = make_manifest(source=source, dry_run=True, environment="demo")
        doc["strategy"]["graph_sha256"] = ""
        strategy = platform_deployment.create_strategy(doc)
        exits: list[int] = []
        seen = [0]
        strategy._check_stops = lambda bar: None
        strategy._start_exit = lambda reason, price: exits.append(seen[0])

        def step() -> bool:
            """One closed bar (price 130, forecast 105); True when the rule asked for the exit."""
            seen[0] += 1
            bar = SimpleNamespace(
                ts_event=T0 + seen[0] * BAR_NS,
                open=130.0,
                high=131.0,
                low=129.0,
                close=130.0,
                volume=5.0,
            )
            count = len(exits)
            asked = len(server.posts())
            strategy._process(bar, True)
            if hub.status()["queued"] or hub.status()["in_flight"] or len(server.posts()) > asked:
                wait_for(lambda: hub.status()["queued"] == 0 and not hub.status()["in_flight"])
            time.sleep(0.02)
            return len(exits) > count

        hub_wait = strategy._kronos_feed
        while not hub_wait.received:
            step()
        self.assertTrue(step())  # the exit works with a good forecast
        server.any_post = fault
        while hub.status().get("fork_refused", 0) == 0:
            step()
        wait_for(lambda: strategy._kronos_feed.status()["forks"]["2"]["state"] == "problem")
        return strategy, server, exits, step

    def test_it_closes_during_a_short_fault_until_the_forecast_is_too_old(self) -> None:
        strategy, _server, _exits, step = self.run_exit((500, None))
        feed = strategy._kronos_feed
        made = feed._latest[2][-1][0]
        outcomes = {}
        for _ in range(12):
            closed = step()
            age = (T0 + (strategy._last_ts - T0) - BAR_NS - made) // BAR_NS
            outcomes[age] = closed
        self.assertTrue(any(a <= 10 for a in outcomes), outcomes)
        self.assertTrue(any(a > 10 for a in outcomes), outcomes)
        self.assertEqual({a: a <= 10 for a in outcomes}, outcomes)  # 2 x N = 10 bars

    def test_it_does_not_close_after_a_refusal_with_a_code(self) -> None:
        _strategy, _server, _exits, step = self.run_exit((404, refusal("fork_missing")))
        self.assertEqual([step() for _ in range(3)], [False] * 3)


class TestTheFullPrefixIsCompared(ForkCase):
    def test_a_hash_that_differs_in_the_last_hex_of_the_prefix_is_refused(self) -> None:
        near = {"id": FORK_ID, "weights_sha256": "9f3c2a7b1e4d5a6" + "1" + "0" * 48}
        self.assertFalse(kronos_feed._echo_matches({"fork": near}, REF))
        self.assertTrue(kronos_feed._echo_matches({"fork": echo(REF)}, REF))
        hub, server, _ = self.make_hub()
        server.echo_override[REF] = near
        feed = self.fork_feed(hub)
        self.settle(hub)
        made = self.submit(feed)
        wait_for(lambda: feed.status()["forks"]["2"]["state"] == "problem")
        self.assertEqual(feed.status()["forks"]["2"]["code"], "fork_answer_other")
        self.assertIsNone(feed.get(2, made + BAR_NS))


class TestBaseStaysAsItWas(ForkCase):
    """
    INVARIANT C and the plain base: no `models` in the plan, no change anywhere.
    """

    def test_a_plan_without_models_has_no_fork_part_and_no_look(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        feed = kronos_feed.attach(
            StrategyDouble(),
            {"deployment_id": "d", "instrument_id": "BTCUSDT-LINEAR.BYBIT", "bar_type": "B"},
            hub=hub,
            deploy_dir=tempfile.gettempdir(),
        )
        self.assertEqual((feed.models, feed._forks, feed._blocked), ({}, {}, {}))
        self.assertNotIn("forks", feed.status())
        self.assertEqual(feed.status(), {"state": "ok", "message": "", "forecasts": 0})
        hub.wait_resolves()
        self.assertEqual(server.resolves(), [])
        made = self.submit(feed)
        wait_for(lambda: feed.received == 1)
        self.assertNotIn("model", server.posts()[0])
        self.assertEqual(feed.get(2, made + BAR_NS)[0], made)
        self.assertNotIn("fork_refused", hub.status())

    def test_an_empty_models_mapping_is_the_same(self) -> None:
        hub, server, _ = self.make_hub()
        plan_strategy = StrategyDouble()
        plan_strategy.kronos_plan = lambda: {  # type: ignore[method-assign]
            "bar_ns": BAR_NS,
            "blocks": {2: (64, 10, 2, 42, 0)},
            "models": {},
        }
        feed = kronos_feed.attach(
            plan_strategy,
            {"deployment_id": "d", "instrument_id": "I", "bar_type": "B"},
            hub=hub,
            deploy_dir=tempfile.gettempdir(),
        )
        self.assertNotIn("forks", feed.status())

    def test_a_strategy_without_kronos_plan_has_no_feed(self) -> None:
        hub, _server, _ = self.make_hub()
        self.assertIsNone(
            kronos_feed.attach(SimpleNamespace(), {"instrument_id": "I", "bar_type": "B"}, hub=hub)
        )

    def test_a_module_compiled_before_k2_runs_as_before(self) -> None:
        # kronos_basic / kronos_tf are goldens of a base strategy (their plan has no `models` key)
        os.environ["PLATFORM_DEPLOY_DIR"] = tempfile.gettempdir()
        self.addCleanup(os.environ.pop, "PLATFORM_DEPLOY_DIR", None)
        for name in ("kronos_basic", "kronos_tf", "kronos_defaults"):
            with self.subTest(name=name):
                hub, server, _ = self.make_hub()
                kronos_feed.set_hub(hub)
                self.addCleanup(kronos_feed.set_hub, None)
                doc = make_manifest(
                    source=(GOLDEN / f"{name}.py").read_text(), dry_run=True, environment="demo"
                )
                doc["strategy"]["graph_sha256"] = ""
                strategy = platform_deployment.create_strategy(doc)
                self.assertNotIn("models", strategy.kronos_plan())
                feed = strategy._kronos_feed
                self.assertEqual((feed.models, feed._forks), ({}, {}))
                self.assertNotIn("forks", kronos_feed.feed_status(strategy))
                hub.wait_resolves()
                self.assertEqual(server.resolves(), [])


class TestTheRealForkModule(ForkCase):
    """
    The compiled goldens of a fork strategy, built the node's way.
    """

    def setUp(self) -> None:
        super().setUp()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        kronos_feed.set_hub(None)
        self.addCleanup(kronos_feed.set_hub, None)
        os.environ["PLATFORM_DEPLOY_DIR"] = self.dir.name
        self.addCleanup(os.environ.pop, "PLATFORM_DEPLOY_DIR", None)

    def create(self, name: str, hub: kronos_feed.KronosHub) -> Any:
        kronos_feed.set_hub(hub)
        doc = make_manifest(
            source=(GOLDEN / "forks" / f"{name}.py").read_text(), dry_run=True, environment="demo"
        )
        doc["strategy"]["graph_sha256"] = ""
        return platform_deployment.create_strategy(doc)

    def bar(self, k: int) -> Any:
        return SimpleNamespace(
            ts_event=T0 + (k + 1) * BAR_NS,
            open=100.0 + k * 0.1,
            high=101.0 + k * 0.1,
            low=99.0 + k * 0.1,
            close=100.05 + k * 0.1,
            volume=5.0,
        )

    def test_the_module_reads_the_fork_through_the_generated_code(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        strategy = self.create("kronos_fork", hub)
        self.assertEqual(strategy.kronos_plan()["models"], {2: REF})
        feed = strategy._kronos_feed
        self.assertEqual(feed.models, {2: REF})
        hub.wait_resolves()
        self.assertEqual(len(server.resolves()), 1)
        for k in range(70):  # live bars: the generated code calls feed.submit with 8 arguments
            strategy._kr_out(2, self.bar(k), True)
        wait_for(lambda: len(server.posts()) >= 1 and not hub.status()["in_flight"])
        self.assertTrue(all(p["model"] == REF for p in server.posts()))
        wait_for(lambda: feed.received >= 1)
        self.assertIsNotNone(strategy._kr_out(2, self.bar(70), True) or True)
        self.assertEqual(feed.status()["forks"]["2"]["state"], "ok")

    def test_a_refused_fork_gives_the_generated_code_no_value(self) -> None:
        hub, server, _ = self.make_hub()
        server.refusals[REF] = (404, refusal("fork_missing"))
        server.resolve_refusals[REF] = (404, refusal("fork_missing"))
        self.settle(hub)
        strategy = self.create("kronos_fork", hub)
        hub.wait_resolves()
        feed = strategy._kronos_feed
        outs = [strategy._kr_out(2, self.bar(k), True) for k in range(80)]
        wait_for(lambda: hub.status()["queued"] == 0 and not hub.status()["in_flight"])
        outs.append(strategy._kr_out(2, self.bar(80), True))
        self.assertTrue(all(o is None for o in outs))
        self.assertEqual(feed.status()["forks"]["2"]["code"], "fork_missing")
        self.assertIsNone(hub.problem)

    def test_the_mixed_module_asks_each_block_with_its_own_model(self) -> None:
        hub, server, _ = self.make_hub()
        self.settle(hub)
        strategy = self.create("kronos_fork_tf", hub)
        feed = strategy._kronos_feed
        self.assertEqual(sorted(feed.series), [2, 3])
        self.assertEqual(feed.models, {2: REF})
        feed.submit(2, base_rows()[-1][0], 16, 10, 1, 42, 3600 * 10**9, base_rows(16))
        feed.submit(3, base_rows()[-1][0], 16, 10, 1, 42, BAR_NS, base_rows(16))
        wait_for(lambda: len(server.posts()) == 2)
        models = sorted(str(p.get("model")) for p in server.posts())
        self.assertEqual(sorted(models), sorted([REF, "None"]))
        self.assertEqual(sorted(feed.status()["forks"]), ["2"])


@unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
class TestTheSingleEngineNeverSaysOkForAFork(ForkCase):
    """The single engine has no forecast status per strategy that could follow a fork: it says so."""

    def status(self, models: dict[int, Any]) -> dict[str, Any]:
        hub, _server, _ = self.make_hub()
        kronos_feed.set_hub(hub)
        self.addCleanup(kronos_feed.set_hub, None)
        self.feed = self.fork_feed(hub, models)
        self.settle(hub)
        single = settings.load_settings({}, runtime=runtime_doc("demo"))
        return run_node.child_status(single, None, "running", 1.0)["deployment"]["forecast"]

    def test_with_a_fork_it_is_unavailable_and_still_asked_for(self) -> None:
        self.assertEqual(
            self.status({2: REF}),
            {
                "state": "unavailable",
                "message": "This strategy uses a model you trained. It needs the deployment engine "
                "Multi. Here Zevs cannot tell you whether its forecasts arrive.",
            },
        )
        self.submit(self.feed)
        wait_for(lambda: self.feed.received == 1)

    def test_without_a_fork_it_is_as_before(self) -> None:
        self.assertEqual(self.status({}), {"state": "ok", "message": ""})


class TestANodeThatStartsAgain(ForkCase):
    """
    A restart reads the manifest folder and nothing else: the API (and with it any licence) is not asked.
    The multi engine loads through `prepare_multi`, the single engine through `create_strategy` with its
    own arguments; both give the strategy its forecast source.
    """

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        kronos_feed.set_hub(None)
        self.addCleanup(kronos_feed.set_hub, None)
        os.environ["PLATFORM_DEPLOY_DIR"] = tmp.name
        self.addCleanup(os.environ.pop, "PLATFORM_DEPLOY_DIR", None)
        doc = dep(1, BTC, source=(GOLDEN / "forks" / "kronos_fork.py").read_text(), dry_run=True)
        doc["strategy"]["graph_sha256"] = ""
        manifest.write_deployment(self.dir, doc)

    def start(self) -> tuple[Any, kronos_feed.KronosHub, ForkServer]:
        """One start of a node process: a new hub, the manifests read from the folder."""
        hub, server, _ = self.make_hub()
        kronos_feed.set_hub(hub)
        self.settle(hub)
        entries = manifest.read_deployments(self.dir)
        cfg = settings.load_settings(
            {}, runtime=runtime_doc("demo"), deployments=[e.manifest for e in entries]
        )
        (item,) = run_node.prepare_multi(cfg, entries, set())
        hub.wait_resolves()
        return item, hub, server

    def test_every_start_loads_the_fork_strategy_again(self) -> None:
        for _ in range(2):
            item, _hub, server = self.start()
            self.assertEqual(item.state, settings.GATE_LOADED, item.notice)
            self.assertEqual(item.strategy._kronos_feed.models, {2: REF})
            self.assertEqual(len(server.resolves()), 1)
            self.assertEqual(kronos_feed.feed_status(item.strategy)["forks"]["2"]["state"], "ok")

    def test_it_starts_also_when_the_fork_is_gone(self) -> None:
        make = self.make_hub

        def refusing(**kw: Any) -> Any:
            hub, server, clock = make(**kw)
            server.resolve_refusals[REF] = (404, refusal("fork_missing"))
            return hub, server, clock

        self.make_hub = refusing  # type: ignore[method-assign]
        item, _hub, _server = self.start()
        self.assertEqual(item.state, settings.GATE_LOADED, item.notice)
        status = kronos_feed.feed_status(item.strategy)
        self.assertEqual(status["state"], "unavailable")
        self.assertIn(FORK_ID, status["message"])

    def test_the_single_engine_gives_it_the_same_source(self) -> None:
        hub, server, _ = self.make_hub()
        kronos_feed.set_hub(hub)
        self.settle(hub)
        (entry,) = manifest.read_deployments(self.dir)
        strategy = platform_deployment.create_strategy(
            entry.manifest, start_guard=True, cache_only=True
        )
        hub.wait_resolves()
        self.assertEqual(strategy._kronos_feed.models, {2: REF})
        self.assertEqual(len(server.resolves()), 1)


@unittest.skipUnless(STUB_PATH.exists(), "the stub forecaster is not mounted")
class TestOverRealHttp(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = load_stub().StubForecaster(token="tok")
        self.addCleanup(self.stub.close)
        self.stub.forks[REF] = {"model": REF, "fork": echo(REF), "used_ranges": []}
        self.hub = kronos_feed.KronosHub(self.stub.url, "tok")
        self.addCleanup(self.hub.stop)

    def ask(self, feed: kronos_feed.KronosFeed) -> int:
        window = base_rows()
        feed.submit(2, window[-1][0], 64, 10, 2, 7, BAR_NS, window)
        return window[-1][0]

    def test_a_fork_forecast_and_its_look(self) -> None:
        feed = self.hub.feed("a", "I", "B")
        feed.set_models({2: REF}, {2: ()})
        self.hub.resolve_forks(feed, [REF])
        self.hub.wait_resolves()
        self.assertEqual(self.stub.resolves, [REF])
        made = self.ask(feed)
        wait_for(lambda: feed.received == 1)
        self.assertEqual(self.stub.requests[0]["model"], REF)
        self.assertEqual(feed.get(2, made + BAR_NS)[0], made)

    def test_a_forecaster_that_ignores_the_field_is_refused(self) -> None:
        self.stub.ignore_model = True
        feed = self.hub.feed("a", "I", "B")
        feed.set_models({2: REF}, {2: ()})
        made = self.ask(feed)
        wait_for(lambda: feed.status()["forks"]["2"]["state"] == "problem")
        self.assertEqual(feed.status()["forks"]["2"]["code"], "fork_unconfirmed")
        self.assertIsNone(feed.get(2, made + BAR_NS))
        self.assertIsNone(self.hub.problem)

    def test_a_missing_fork_over_http(self) -> None:
        self.stub.forks.clear()  # the stub answers 404 fork_missing
        feed = self.hub.feed("a", "I", "B")
        feed.set_models({2: REF}, {2: ()})
        self.hub.resolve_forks(feed, [REF])
        self.hub.wait_resolves()
        self.assertEqual(feed.status()["forks"]["2"]["code"], "fork_missing")
        self.stub.fork_refusals[REF] = (404, "fork_missing")
        self.ask(feed)
        wait_for(lambda: self.hub.status()["rejected"] == 1)
        self.assertIsNone(self.hub.problem)
        self.assertEqual(self.hub.status()["failed"], 0)


# ---- INVARIANT A against main's own file ------------------------------------------------------------
def load_main(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(
        f"{name}_main", Path(MAIN_NODE or "") / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Recorder(ListHandler):
    pass


def run_script(kf: Any) -> list[Any]:
    """
    One deterministic run of base traffic through a `kronos_feed` module (main's or the patched one):
    every step ends with what an observer can see. Nothing here is a fork.
    """
    log = Recorder()
    logger = logging.getLogger("kronos_feed")
    logger.addHandler(log)
    old_level = logger.level
    logger.setLevel(logging.DEBUG)
    try:
        clock = Clock()
        sent: list[bytes] = []
        mode: dict[str, Any] = {"post": (200, answer()), "raise": None, "info": 200}

        def transport(
            method: str, path: str, body: bytes | None, timeout: float
        ) -> tuple[int, Any]:
            if body is not None:
                sent.append(body)
            if mode["raise"] is not None:
                raise mode["raise"]
            if path == "/info":
                return mode["info"], {"model": "m"} if mode["info"] == 200 else None
            return mode["post"]

        hub = kf.KronosHub(
            "http://forecaster:8090/x",
            transport=transport,
            clock=clock,
            autostart=False,
            wall=lambda: 2_000_000_000.0,
            max_queue=3,
        )
        out: list[Any] = []

        def drive() -> None:
            while True:
                with hub._cv:
                    if hub._queue:
                        key = min(hub._queue, key=lambda k: hub._queue[k].deadline)
                        job = hub._queue.pop(key)
                        hub._inflight = job
                    else:
                        job = None
                        due = hub._probe_due
                        if due is None or clock.now < due:
                            return
                if job is not None:
                    hub._process(job)
                else:
                    hub._probe()

        def snap(tag: str, *feeds: Any) -> None:
            out.append(
                (
                    tag,
                    hub.status(),
                    list(hub._results),
                    sorted(hub._waiting.items()),
                    [f.status() for f in feeds],
                    [f.get(2, 10**30) for f in feeds],
                    list(sent),
                    [(r.levelno, r.getMessage()) for r in log.records],
                    hub.problem,
                )
            )

        a = hub.feed("dep-a", "BTCUSDT-LINEAR.BYBIT", "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL")
        b = hub.feed("dep-b", "BTCUSDT-LINEAR.BYBIT", "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL")
        b.series = {2: {"interval": "1-MINUTE", "bar_ns": BAR_NS, "trigger_ns": BAR_NS}}
        rows_ = base_rows()
        shifted = base_rows(80)[16:]
        drive()
        snap("probe", a, b)
        a.submit(2, rows_[-1][0], 64, 10, 2, 42, BAR_NS, rows_)
        drive()
        snap("one", a, b)
        b.submit(2, rows_[-1][0], 64, 10, 2, 42, BAR_NS, rows_)  # cache hit
        snap("cached", a, b)
        a.submit(2, shifted[-1][0], 64, 10, 2, 42, BAR_NS, shifted)
        b.submit(2, shifted[-1][0], 64, 10, 3, 42, BAR_NS, shifted)  # another sample count
        snap("queued", a, b)
        drive()
        snap("two", a, b)
        mode["post"] = (422, {"detail": "candles must be evenly spaced"})
        window = base_rows(90)[26:]
        a.submit(2, window[-1][0], 64, 10, 2, 42, BAR_NS, window)
        drive()
        snap("rejected", a, b)
        for status in (503, 503, 503):
            mode["post"] = (status, {"detail": "busy"})
            w = base_rows(100 + status)[36:]
            a.submit(2, w[-1][0], 64, 10, 2, 43, BAR_NS, w)
            drive()
            clock.now += 600
            snap(f"busy{status}", a, b)
        a.submit(
            2, rows_[-1][0], 64, 10, 2, 99, BAR_NS, rows_
        )  # asked during back-off? time moved on
        mode["post"] = (401, {"detail": "no"})
        drive()
        snap("auth", a, b)
        mode["post"] = (500, {"detail": "x"})
        w = base_rows(120)[56:]
        a.submit(2, w[-1][0], 64, 10, 2, 44, BAR_NS, w)
        drive()
        snap("five hundred", a, b)
        mode["post"] = (200, {"predicted": []})
        w = base_rows(121)[57:]
        a.submit(2, w[-1][0], 64, 10, 2, 45, BAR_NS, w)
        drive()
        snap("unusable", a, b)
        mode["raise"] = TimeoutError()
        clock.now += 1000
        w = base_rows(122)[58:]
        a.submit(2, w[-1][0], 64, 10, 2, 46, BAR_NS, w)
        drive()
        snap("timeout", a, b)
        mode["raise"] = ConnectionRefusedError()
        clock.now += 1000
        w = base_rows(123)[59:]
        a.submit(2, w[-1][0], 64, 10, 2, 47, BAR_NS, w)
        drive()
        snap("down", a, b)
        mode["raise"] = None
        mode["post"] = (200, answer(close=110.0))
        clock.now += 1000
        drive()
        snap("probed", a, b)
        w = base_rows(124)[60:]
        a.submit(2, w[-1][0], 64, 10, 2, 48, BAR_NS, w)
        drive()
        snap("back", a, b)
        for k in range(6):  # a queue that overflows (max_queue 3)
            wk = base_rows(130 + k)[66 + k :]
            feed = (a, b)[k % 2]
            feed.submit(2, wk[-1][0], 64, 10, 2, 100 + k, BAR_NS, wk)
        snap("overflow", a, b)
        drive()
        snap("end", a, b)
        return out
    finally:
        logger.removeHandler(log)
        logger.setLevel(old_level)


@unittest.skipUnless(MAIN_NODE, "needs main's node folder (K3_MAIN_NODE)")
class TestBaseIsAsOnMain(unittest.TestCase):
    """
    INVARIANT A: main's `kronos_feed.py` and the patched one, on identical traffic of a strategy that names
    no fork, show the same request bytes, cache keys, waiting slots, hub state, counters, feed status,
    forecasts, hub problem and log lines at every step.
    """

    def test_the_script_is_the_same_on_main_and_on_the_patch(self) -> None:
        main = run_script(load_main("kronos_feed"))
        patched = run_script(kronos_feed)
        self.assertEqual(len(main), len(patched))
        for a, b in zip(main, patched, strict=True):
            self.assertEqual(a[0], b[0])
            for index, name in enumerate(
                (
                    "tag",
                    "hub status",
                    "results",
                    "waiting",
                    "feeds",
                    "gets",
                    "bytes sent",
                    "log",
                    "problem",
                )
            ):
                self.assertEqual(a[index], b[index], f"{a[0]}: {name}")
        steps = {s[0] for s in main}
        self.assertTrue(
            {"one", "cached", "rejected", "busy503", "auth", "back", "overflow"} <= steps
        )
        self.assertGreater(len(main[-1][6]), 5)  # the script really sent requests
        self.assertGreater(main[-1][1]["failed"], 3)

    def test_main_is_really_main(self) -> None:
        main = load_main("kronos_feed")
        self.assertFalse(hasattr(main, "SUPPORTS_FORK_MODELS"))
        self.assertFalse(hasattr(main.KronosFeed, "set_models"))

    def test_the_body_and_the_key_on_main(self) -> None:
        main = load_main("kronos_feed")
        self.assertEqual(
            main.request_body(base_rows(), BAR_NS, 10, 2, 42),
            kronos_feed.request_body(base_rows(), BAR_NS, 10, 2, 42),
        )


# ---- the capability -----------------------------------------------------------------------------
CHILD_FIELDS = {"engine": "multi", "kronos_models": True}
SCRIPT = """
import json, sys
sys.path.insert(0, sys.argv[1])
import supervisor
s = supervisor.Supervisor(["true"], sys.argv[2], {"NODE_CHILD_STATUS_FILE": sys.argv[3],
    "NODE_ACCOUNT_STATUS_FILE": sys.argv[3] + ".acc", "PLATFORM_DEPLOY_DIR": sys.argv[2]}, publish=False)
print(json.dumps(s.status_document()["capabilities"]))
"""


def capabilities_of(node_dir: str, child: dict[str, Any] | None) -> list[str]:
    """
    The capabilities the supervisor of `node_dir` publishes for a child status file (a fresh process, so two
    versions of the node code never meet in one interpreter).
    """
    with tempfile.TemporaryDirectory() as tmp:
        status = Path(tmp, "child.json")
        if child is not None:
            status.write_text(json.dumps({**child, "updated_at": time.time()}))
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-c", SCRIPT, node_dir, tmp, str(status)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout.strip().splitlines()[-1])


class TestTheCapability(unittest.TestCase):
    def status(self, child: dict[str, Any] | None, env: dict[str, str] | None = None) -> list[str]:
        return node_status.build_status(env or {}, child, {"state": "running"}, now=1.0)[
            "capabilities"
        ]

    def test_a_multi_engine_child_that_says_so_publishes_it(self) -> None:
        caps = self.status(CHILD_FIELDS)
        self.assertEqual(caps, ["timeframe_blocks", "extra_feeds", "order_limits", "kronos_models"])

    def test_a_child_that_does_not_report_it_does_not_publish_it(self) -> None:
        self.assertNotIn("kronos_models", self.status({"engine": "multi"}))
        self.assertNotIn("kronos_models", self.status({"engine": "multi", "kronos_models": False}))
        self.assertNotIn("kronos_models", self.status({"engine": "multi", "kronos_models": "yes"}))
        self.assertNotIn("kronos_models", self.status(None, {"DEPLOYMENT_ENGINE": "multi"}))
        self.assertNotIn("kronos_models", self.status({}))

    def test_the_environment_alone_never_publishes_it(self) -> None:
        env = {"DEPLOYMENT_ENGINE": "multi", "KRONOS_MODELS": "true"}
        self.assertNotIn("kronos_models", self.status({"engine": "multi"}, env))

    def test_the_single_engine_does_not(self) -> None:
        self.assertNotIn("kronos_models", self.status({"engine": "single", "kronos_models": True}))

    def test_the_other_capabilities_are_what_they_were(self) -> None:
        self.assertEqual(self.status(None), ["timeframe_blocks", "extra_feeds"])
        self.assertEqual(self.status({"engine": "single"}), ["timeframe_blocks", "extra_feeds"])
        self.assertEqual(
            self.status({"engine": "multi"}), ["timeframe_blocks", "extra_feeds", "order_limits"]
        )

    @unittest.skipUnless(HAVE_NAUTILUS, "needs the NautilusTrader image")
    def test_the_real_child_reports_it_on_the_multi_engine_only(self) -> None:
        import run_node
        from test_runtime import runtime_doc

        import settings

        multi = settings.load_settings({}, runtime=runtime_doc("demo"), deployments=[])
        single = settings.load_settings({}, runtime=runtime_doc("demo"))
        self.assertEqual(multi.engine, "multi")
        doc = run_node.child_status(multi, None, "running", 1.0)
        self.assertIs(doc["kronos_models"], True)
        self.assertIn("kronos_models", self.status(doc))
        doc = run_node.child_status(single, None, "running", 1.0)
        self.assertNotIn("kronos_models", doc)
        self.assertNotIn("kronos_models", self.status(doc))

    def test_the_child_file_survives_a_round_trip_through_the_status_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp, "child.json"))
            node_status.write_child_status(CHILD_FIELDS, path)
            doc = node_status.build_status({}, node_status.read_child_status(path), {})
            self.assertIn("kronos_models", doc["capabilities"])

    def test_the_new_supervisor_with_the_new_child_publishes_it(self) -> None:
        caps = capabilities_of(str(Path(__file__).parent), CHILD_FIELDS)
        self.assertIn("kronos_models", caps)

    def test_the_new_supervisor_with_a_child_that_does_not_report_it_does_not(self) -> None:
        for child in ({"engine": "multi"}, {"engine": "single", "kronos_models": True}, None):
            caps = capabilities_of(str(Path(__file__).parent), child)
            self.assertNotIn("kronos_models", caps, child)

    @unittest.skipUnless(MAIN_NODE, "needs main's node folder (K3_MAIN_NODE)")
    def test_main_s_supervisor_with_the_new_child_does_not_publish_it(self) -> None:
        # the state right after the merge: the child loads the new code, the supervisor is the old one
        caps = capabilities_of(str(MAIN_NODE), CHILD_FIELDS)
        self.assertNotIn("kronos_models", caps)
        self.assertEqual(caps, ["timeframe_blocks", "extra_feeds", "order_limits"])

    @unittest.skipUnless(MAIN_NODE and HAVE_NAUTILUS, "needs main's node folder and the image")
    def test_main_s_supervisor_with_the_status_the_real_new_child_writes(self) -> None:
        import run_node
        from test_runtime import runtime_doc

        import settings

        multi = settings.load_settings({}, runtime=runtime_doc("demo"), deployments=[])
        doc = run_node.child_status(multi, None, "running", 1.0, records=[])
        self.assertIs(doc["kronos_models"], True)  # the new child says so ...
        caps = capabilities_of(str(MAIN_NODE), json.loads(json.dumps(doc)))
        self.assertNotIn("kronos_models", caps)  # ... and main's supervisor does not list it
        self.assertIn(
            "kronos_models",
            capabilities_of(str(Path(__file__).parent), json.loads(json.dumps(doc))),
        )

    @unittest.skipUnless(MAIN_NODE, "needs main's node folder (K3_MAIN_NODE)")
    def test_main_s_supervisor_passes_the_new_status_through_without_complaint(self) -> None:
        # the deployments list of the new child (with the fork part) is carried on as it is
        forks = {
            "2": {
                "model": REF,
                "state": "problem",
                "code": "fork_missing",
                "message": "x",
                "since": 1.0,
            }
        }
        child = {
            **CHILD_FIELDS,
            "deployments": [
                {"id": "d1", "forecast": {"state": "ok", "message": "", "forks": forks}}
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            status = Path(tmp, "child.json")
            status.write_text(json.dumps({**child, "updated_at": time.time()}))
            script = SCRIPT.replace('["capabilities"]', '["deployments"]')
            done = subprocess.run(  # noqa: S603
                [sys.executable, "-c", script, str(MAIN_NODE), tmp, str(status)],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout.strip().splitlines()[-1]), child["deployments"])


if __name__ == "__main__":
    unittest.main()
