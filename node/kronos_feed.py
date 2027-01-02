"""
Patch 5.3: forecasts for the Kronos blocks of live / paper strategies.

A compiled strategy never talks to the forecaster and never blocks on it. It keeps the last `lookback`
closed bars and, on the bars of its every-N-bars schedule, hands a PLAIN LIST OF TUPLES to a `KronosFeed`
(`feed.submit(...)`); on every bar it asks the feed for the newest forecast made on an earlier bar
(`feed.get(...)`). Both calls run on the strategy's own (event loop) thread and are cheap: `submit` only
puts the request into a queue.

Threading - the rule of this module: NOTHING HERE EVER TOUCHES A STRATEGY. The hub has one background
thread; it receives only tuples, floats and strings, asks the forecaster over HTTP and appends the
finished forecast (also plain numbers) to the `deque` inbox of every feed that waits for it
(`deque.append` / `popleft` are thread-safe). The strategy drains that inbox itself in `feed.get`, on its
own thread, and keeps its per-block state in plain attributes only that thread uses. `attach` is called
once, by the thread that builds the strategy, and is the only place that calls a strategy method
(`kronos_set`). The hub is told the strategy's label / instrument / bar type as STRINGS.

Requests are de-duplicated and bounded:

* a block has at most one queued request (a newer one replaces it) and at most one in flight; the hub
  runs ONE request at a time (the forecaster computes one at a time too), the queue holds `MAX_QUEUE`
  (the oldest is dropped, counted);
* the same request (instrument, bar type, last bar, lookback, horizon, samples, seed, a digest of the
  candles) made by several blocks or deployments is computed once and delivered to all of them; finished
  forecasts stay in a small LRU (`RESULT_CACHE`) so a restart of a strategy or a second deployment on the
  same bars asks nothing;
* every request has a timeout (`KRONOS_REQUEST_TIMEOUT_S`, default 90 s).

The forecaster is optional. When it is not reachable (profile `forecast` off, not started, wrong token,
overloaded) the hub records one problem text (shown in the node status and logged at most every 10
minutes), backs off exponentially (5 s ... 5 min) while it probes `/info`, drops the requests it cannot
serve and hands the strategies nothing: their Kronos outputs have no value and the strategy keeps
running. A strategy logs the problem itself, once an hour, on its own thread.

Patch D44 - blocks on other timeframes. A strategy whose Kronos blocks read different timeframes of its
Bars block (a 1-hour block and a 1-minute block in one strategy) tells the feed, per block, the series
it reads (`kronos_plan()["series"]`: interval name, candle length, and for a block slower than the
trigger the trigger's candle length). The feed then

* keys / dedups each request by the REAL series of the block (`<instrument>-<interval>-LAST-EXTERNAL`),
  so a 1-hour block shares a forecast with any other use of the same 1-hour candles;
* works out when the result becomes USABLE (its `deadline`, wall-clock epoch ns): the instant of the first
  evaluation that may use it (`made_open + own + (trigger or own)`, the strategy's rule in
  `compiler/kronos.py`), and serves the queue earliest-deadline first, so a request made at the top of
  the hour never holds up the one-minute request that is due sooner, and is itself served before its
  usable time whenever the forecaster has the capacity;
* counts a forecast that arrives AFTER its usable time as `late` (it is still delivered: the strategy's
  lookups at the evaluations that already happened are over, the next ones see it; nothing is ever
  applied retroactively).

A strategy of an older compiler (one series, no `series` in its plan) behaves exactly as before.

Patch K3 - Kronos forks. A block may name a fine-tuned fork of the model (`kronos_plan()["models"]`, only in
the module of a strategy that names one: block index -> `fk-xxxxxxxx:<16 hex>`). For such a block, and only
for it,

* the request body carries `"model": "<ref>"` and the cache key carries the reference (every other request
  is byte for byte what it was, with the same key);
* the answer must name the fork it was made by (`fork.id`, `fork.weights_sha256`); an answer that does not,
  or names another, is refused: no value, never cached;
* a refusal about the fork (`detail.code` starts with `fork_`, `forks_unavailable`, `model_malformed`, or an
  old forecaster that does not know the field) gives the block NO value (never a base-model forecast, never
  an old fork value) and one "fork problem" per deployment and block, published in the feed status and
  logged once when it starts and once when it clears. It does NOT put the hub into its problem and
  back-off state: the base forecasts of other blocks and deployments keep flowing. It is asked again on the
  strategy's normal schedule only;
* a 500 without a code, an unusable answer or no answer in time for a fork request is the fork's problem too,
  but unlike a refusal it keeps the last forecast of the fork in use, as for any block (the strategy holds it
  until it is 2 x N bars old);
* at attach, one `GET /models/resolve` per distinct fork runs in a short-lived thread (the strategy's thread
  and the start of the deployment never wait for it) and sets the same problem early when the forecaster
  refuses the fork or cannot be asked.

Standard library only; the transport is injectable for tests.
"""

from __future__ import annotations

import collections
import hashlib
import http.client
import itertools
import json
import logging
import math
import os
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import weakref
from collections.abc import Callable, Mapping
from typing import Any

import runtime_settings

LOG = logging.getLogger("kronos_feed")

ENV_URL = "KRONOS_FORECASTER_URL"
ENV_TOKEN = "KRONOS_FORECASTER_TOKEN"
ENV_TIMEOUT = "KRONOS_REQUEST_TIMEOUT_S"
DEFAULT_URL = "http://forecaster:8090"
SAMPLING = {
    "T": 1.0,
    "top_p": 0.9,
    "top_k": 0,
}  # the service defaults (also in the API's cache key)
REQUEST_TIMEOUT_S = 90.0
PROBE_TIMEOUT_S = 3.0
MAX_QUEUE = 32
RESULT_CACHE = 256
BACKOFF_START_S = 5.0
BACKOFF_MAX_S = 300.0
BUSY_FAILURES = 3  # consecutive "busy" answers before the forecaster counts as a problem
LOG_GAP_S = 600.0  # one log line per problem text and 10 minutes
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
RESOLVE_TIMEOUT_S = 30.0  # Patch K3: a first look at a fork loads it in the forecaster (about 9 s)
# Patch K3: this code can forecast with a Kronos fork; the child reports it (see `node_status`)
SUPPORTS_FORK_MODELS = True
FORK_REF_RE = re.compile(r"(fk-[0-9a-f]{8}):([0-9a-f]{16})")  # always used with fullmatch
# the refusals of the forecaster that are about the model, not about the forecaster itself
FORK_CODES_EXTRA = ("forks_unavailable", "model_malformed")
FORK_REASONS = {
    "fork_missing": "the fork no longer exists",
    "fork_not_ready": "the fork is not finished",
    "fork_weights_differ": "the fork no longer has the weights this strategy was made with",
    "fork_weights_corrupt": "the weights file of the fork does not match its record",
    "fork_other_base": "the fork was made on another base model",
    "fork_other_architecture": "the fork does not have the architecture of the base model",
    "fork_unreadable": "the record of the fork cannot be read",
    "fork_fingerprint_mismatch": "the forecaster's workers compute other numbers for the fork",
    "fork_load_failed": "the forecaster could not load the fork or make a forecast with it",
    # the node's own code: the request for a forecast with the fork ran out of time
    "fork_no_answer": "the forecaster did not answer in time when asked for a forecast with it",
    "forks_unavailable": "the forecaster cannot see the forks folder",
    "model_malformed": "the model of the block is not a fork reference",
    "forecaster_old": "the forecaster is an older version that cannot serve forks",
    "fork_unconfirmed": "the forecaster answered without naming the fork, so the answer was not used",
    "fork_answer_other": "the forecaster answered for another fork, so the answer was not used",
    "forecaster_unreachable": "the forecaster could not be asked",
    "fork_too_large": "the files of the fork are too large",
    "fork_no_memory": "there is not enough memory in the forecaster to load it",
}

INTERVAL_NAMES = {
    5: "5-SECOND",
    10: "10-SECOND",
    15: "15-SECOND",
    30: "30-SECOND",
    60: "1-MINUTE",
    180: "3-MINUTE",
    300: "5-MINUTE",
    900: "15-MINUTE",
    1800: "30-MINUTE",
    3600: "1-HOUR",
    7200: "2-HOUR",
    14400: "4-HOUR",
    21600: "6-HOUR",
    43200: "12-HOUR",
    86400: "1-DAY",
}

Row = tuple[int, float, float, float, float, float]  # (open_ns, o, h, l, c, v)
Summary = tuple[float, float, float, float | None]  # close, high, low, spread
Transport = Callable[[str, str, "bytes | None", float], "tuple[int, Any]"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def make_transport(url: str, token: str) -> Transport:
    """
    The real HTTP transport: `(method, path, body, timeout) -> (status, parsed JSON | None)`; network
    problems raise `OSError` / `TimeoutError`.
    """
    base = url.rstrip("/")
    parts = urllib.parse.urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
        raise ValueError("the forecaster URL must be http(s)://host[:port] without credentials")

    def call(method: str, path: str, body: bytes | None, timeout: float) -> tuple[int, Any]:
        request = urllib.request.Request(base + path, data=body, method=method)  # noqa: S310
        request.add_header("Accept", "application/json")
        if body is not None:
            request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("X-Forecaster-Token", token)
        try:
            with _OPENER.open(request, timeout=timeout) as response:  # noqa: S310
                status, raw = response.status, response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read(4096)
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, OSError):
                raise reason from None
            raise OSError(str(reason)) from None
        except http.client.HTTPException as exc:  # IncompleteRead, BadStatusLine, ...: not OSErrors
            raise OSError(f"bad HTTP answer ({type(exc).__name__})") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            return status, None
        try:
            return status, json.loads(raw or b"null")
        except ValueError:
            return status, None

    return call


def summarize(response: Any, horizon: int | None = None) -> Summary | None:
    """
    `(close, high, low, spread)` of a forecast answer (the predicted close of the LAST horizon bar, the
    highest predicted high and the lowest predicted low over the horizon, the p90 - p10 of the sampled
    closes of the last bar, None with one sample), or None when the answer is not usable.
    """
    try:
        steps = response["predicted"]
        if horizon is not None and len(steps) != horizon:
            return None
        close = float(steps[-1]["close"])
        high = max(float(s["high"]) for s in steps)
        low = min(float(s["low"]) for s in steps)
        spread = None
        quantiles = response.get("quantiles")
        if quantiles:
            spread = float(quantiles[-1]["p90"]) - float(quantiles[-1]["p10"])
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None
    numbers = [close, high, low, *([] if spread is None else [spread])]
    if not all(math.isfinite(v) for v in numbers) or close <= 0 or high <= 0 or low <= 0:
        return None
    if spread is not None and spread < 0:
        return None
    return close, high, low, spread


def is_fork_code(code: Any) -> bool:
    """
    Patch K3: whether a refusal code of the forecaster is about a Kronos fork.
    """
    return isinstance(code, str) and (code.startswith("fork_") or code in FORK_CODES_EXTRA)


def fork_reason(code: str) -> str:
    """
    Patch K3: the plain reason for a fork problem code.
    """
    return FORK_REASONS.get(code, f"the forecaster refused it ({code})")


def request_body(
    rows: list[Row],
    bar_ns: int,
    horizon: int,
    samples: int,
    seed: int,
    model: str | None = None,
) -> bytes:
    """
    The JSON body of `POST /forecast`: `ts` is the bar OPEN in epoch seconds, closed bars only. Patch K3:
    `model` (a fork reference) is added for a fork block only; without it the body is what it always was.
    """
    return json.dumps(
        {
            "candles": [
                {
                    "ts": int(t) // 1_000_000_000,
                    "open": o,
                    "high": h,
                    "low": low,
                    "close": c,
                    "volume": v,
                }
                for t, o, h, low, c, v in rows
            ],
            "interval_seconds": int(bar_ns) // 1_000_000_000,
            "pred_len": int(horizon),
            "sample_count": int(samples),
            "seed": int(seed),
            **SAMPLING,
            **({"model": model} if model else {}),
        },
        separators=(",", ":"),
    ).encode()


def _echo_matches(data: Any, ref: str) -> bool:
    """
    Patch K3: the answer names the fork it was made by, and it is the fork of `ref`.
    """
    fork = data.get("fork") if isinstance(data, dict) else None
    if not isinstance(fork, dict):
        return False
    fork_id, _, prefix = ref.partition(":")
    sha = fork.get("weights_sha256")
    return fork.get("id") == fork_id and isinstance(sha, str) and sha.startswith(prefix)


class _Job:
    __slots__ = (
        "key",
        "rows",
        "bar_ns",
        "horizon",
        "samples",
        "seed",
        "subs",
        "deadline",
        "model",
    )

    def __init__(
        self,
        key: str,
        rows: list[Row],
        bar_ns: int,
        horizon: int,
        samples: int,
        seed: int,
        deadline: int = 0,
        model: str | None = None,
    ):
        self.key = key
        self.rows = rows
        self.bar_ns = bar_ns
        self.horizon = horizon
        self.samples = samples
        self.seed = seed
        self.deadline = (
            deadline  # Patch D44: epoch ns of the first evaluation that may use the result
        )
        self.model = model  # Patch K3: the fork reference of a fork block, None for the base model
        self.subs: list[
            tuple[KronosFeed, int, int, float]
        ] = []  # (feed, block, made_open_ns, base)


class KronosHub:
    """
    The process-wide queue, de-duplication and the one background thread (see the module text).
    """

    def __init__(
        self,
        url: str,
        token: str = "",
        *,
        timeout_s: float = REQUEST_TIMEOUT_S,
        max_queue: int = MAX_QUEUE,
        transport: Transport | None = None,
        clock: Callable[[], float] = time.monotonic,
        autostart: bool = True,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.url = url
        self._wall = wall  # epoch seconds: the deadlines of the requests are epoch instants
        self.timeout_s = timeout_s
        self.max_queue = max_queue
        self._transport = transport or make_transport(url, token)
        self._clock = clock
        self._cv = threading.Condition()
        self._queue: collections.OrderedDict[str, _Job] = collections.OrderedDict()
        self._inflight: _Job | None = None
        self._results: collections.OrderedDict[str, Summary] = collections.OrderedDict()
        self._waiting: dict[tuple[int, int], str] = {}  # (feed id, block) -> the key it waits for
        self._feed_ids = itertools.count(1)
        self._feed_refs: weakref.WeakSet[KronosFeed] = weakref.WeakSet()  # feeds still alive
        self._stop = False
        self._fails = 0
        self._backoff_until = 0.0
        # probe /info at once: the first status says whether the forecaster is there at all
        self._probe_due: float | None = clock()
        self._reachable: bool | None = None
        self._problem: str | None = None
        self._last_ok: float | None = None
        self._logged: dict[str, float] = {}
        self.counters = {
            "requests": 0,
            "served": 0,
            "cache_hits": 0,
            "shared": 0,
            "failed": 0,
            "rejected": 0,
            "dropped": 0,
            "skipped_backoff": 0,
            "late": 0,  # Patch D44: forecasts that arrived after the evaluation that could use them
            "already_due": 0,  # ... asked for when their usable time had passed (end of a replay)
        }
        self._thread: threading.Thread | None = None
        self._fork_refusals = (
            0  # Patch K3: answers refused for a fork block (shown only when not 0)
        )
        self._resolvers: list[threading.Thread] = []  # Patch K3: attach-time looks at a fork
        if autostart:
            self.start()

    # ---- life cycle ---------------------------------------------------------------------------
    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="kronos-hub", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._cv:
            self._stop = True
            self._cv.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=5.0)

    def feed(self, label: str, instrument_id: str, bar_type: str) -> KronosFeed:
        feed = KronosFeed(self, next(self._feed_ids), label, instrument_id, bar_type)
        with self._cv:
            self._feed_refs.add(feed)
        return feed

    # ---- called on a STRATEGY's thread ----------------------------------------------------------
    def enqueue(
        self,
        feed: KronosFeed,
        block: int,
        open_ns: int,
        lookback: int,
        horizon: int,
        samples: int,
        seed: int,
        bar_ns: int,
        rows: list[Row],
    ) -> None:
        if feed.blocked(block):  # Patch K3: a fork block whose reference is not valid: never asked
            return
        model = feed.model_of(block)  # Patch K3: None for every block that names no fork
        digest = hashlib.sha256()
        for row in rows:
            digest.update(struct.pack("<q5d", *row))
        key = hashlib.sha256(
            json.dumps(
                [
                    feed.series_instrument(block),
                    feed.series_bar_type(block),
                    open_ns,
                    lookback,
                    horizon,
                    samples,
                    seed,
                    bar_ns,
                    digest.hexdigest(),
                    # Patch K3: the model is part of the key of a fork block only (a base block's key is
                    # what it always was); a value of one model is never served to the other
                    *([model] if model else []),
                ]
            ).encode()
        ).hexdigest()
        base = float(rows[-1][4])
        now = self._clock()
        with self._cv:
            self.counters["requests"] += 1
            cached = self._results.get(key)
            if cached is not None:
                self._results.move_to_end(key)
                self.counters["cache_hits"] += 1
                feed._deliver(block, open_ns, base, cached)
                if model:  # a cached value was checked when it was made
                    feed._fork_ok(block)
                return
            if self._backoff_until > now:  # known to be down: the next scheduled bar asks again
                self.counters["skipped_backoff"] += 1
                return
            slot = (feed.id, block)
            current = self._waiting.get(slot)
            if current == key:
                return  # already waiting for exactly this
            job = self._queue.get(key)
            if job is None and self._inflight is not None and self._inflight.key == key:
                job = self._inflight
            deadline = feed.usable_ns(block, open_ns, bar_ns)
            if feed.series and deadline <= int(self._wall() * 1_000_000_000):
                # already past its usable time when asked (the one request at the end of a history
                # replay is made on the last CLOSED candle): not "late", counted as `already_due`
                if len(feed.already_due) >= 64:  # requests that never finish are not remembered
                    feed.already_due.clear()
                feed.already_due.add((block, open_ns))
            if job is None:
                job = _Job(key, rows, bar_ns, horizon, samples, seed, deadline, model)
                # the block's own queued request is replaced by this one, which frees its place
                mine = self._queue.get(current) if current is not None else None
                frees = 1 if mine is not None and len(mine.subs) == 1 else 0
                refused = False
                while len(self._queue) - frees >= self.max_queue:
                    # the request whose result is needed LAST goes (the queue is served by deadline):
                    # decided over the queue AND this job, so an urgent request is never evicted by
                    # one that is needed later. A TIE (Patch D47: the rule was undocumented): the new
                    # job is refused only when EVERY other queued job is due strictly earlier than it
                    # (`<` below); when the latest queued deadline equals the new one, the QUEUED job
                    # goes and the new one takes its place; among several queued jobs with that same
                    # latest deadline `max` picks the first in the queue, the one that has waited longest
                    worst = max(
                        (k for k in self._queue if k != current),
                        key=lambda k: self._queue[k].deadline,
                        default=None,
                    )
                    if worst is None or self._queue[worst].deadline < deadline:
                        refused = True
                        break
                    old = self._queue.pop(worst)
                    self.counters["dropped"] += 1
                    self._forget(old)
                if refused:
                    self.counters["dropped"] += 1
                    return
                self._queue[key] = job
            else:
                self.counters["shared"] += 1
                job.deadline = min(job.deadline, deadline)
            if (
                current is not None
            ):  # one outstanding request per block: the newer replaces the older
                self._unsubscribe(slot, current)
            job.subs.append((feed, block, open_ns, base))
            self._waiting[slot] = key
            self._cv.notify()

    # ---- bookkeeping (lock held) ----------------------------------------------------------------
    def _forget(self, job: _Job) -> None:
        for feed, block, _made, _base in job.subs:
            if self._waiting.get((feed.id, block)) == job.key:
                del self._waiting[(feed.id, block)]
        job.subs.clear()

    def _unsubscribe(self, slot: tuple[int, int], key: str) -> None:
        job = self._queue.get(key)
        if job is None and self._inflight is not None and self._inflight.key == key:
            job = self._inflight
        if job is None:
            return
        job.subs = [s for s in job.subs if (s[0].id, s[1]) != slot]
        if not job.subs and key in self._queue:  # nobody waits for it any more
            del self._queue[key]

    def _log(self, level: int, text: str) -> None:
        now = self._clock()
        last = self._logged.get(text)
        if last is None or now - last >= LOG_GAP_S:
            if len(self._logged) > 50:
                self._logged.clear()
            self._logged[text] = now
            LOG.log(level, text)

    # ---- the worker thread ----------------------------------------------------------------------
    def _run(self) -> None:
        while True:
            job: _Job | None = None
            with self._cv:
                while True:
                    if self._stop:
                        return
                    if self._queue:
                        # earliest deadline first (Patch D44); the order of arrival breaks a tie, so a
                        # strategy with one series is served first come, first served as before
                        key = min(self._queue, key=lambda k: self._queue[k].deadline)
                        job = self._queue.pop(key)
                        self._inflight = job
                        break
                    due = self._probe_due
                    now = self._clock()
                    if due is not None and now >= due:
                        break  # time to ask /info again
                    self._cv.wait(timeout=1.0 if due is None else max(0.0, min(1.0, due - now)))
            try:
                if job is not None:
                    self._process(job)
                else:
                    self._probe()
            except Exception:  # the thread must never die
                LOG.exception("kronos hub worker failed")
                with self._cv:
                    if job is not None:
                        self._forget(job)
                    self._inflight = None
                    self._probe_due = self._clock() + BACKOFF_START_S

    def _probe(self) -> None:
        """
        GET /info: reachable, token accepted and model loaded. Clears or refreshes the problem.
        """
        try:
            status, _data = self._transport("GET", "/info", None, PROBE_TIMEOUT_S)
        except (OSError, TimeoutError) as exc:
            self._failed(
                "unreachable", f"the Kronos forecaster is not reachable ({type(exc).__name__})"
            )
            return
        if status == 200:
            self._healthy()
        elif status == 401:
            self._failed(
                "auth", "the Kronos forecaster refused the token (KRONOS_FORECASTER_TOKEN)"
            )
        else:
            self._failed("busy", f"the Kronos forecaster is not ready (HTTP {status})", force=True)

    def _healthy(self) -> None:
        with self._cv:
            was = self._problem
            self._fails = 0
            self._backoff_until = 0.0
            self._probe_due = None
            self._problem = None
            self._reachable = True
            self._last_ok = self._clock()
        if was:
            LOG.info("The Kronos forecaster answers again")

    def _failed(
        self, kind: str, text: str, *, force: bool = False, job: _Job | None = None
    ) -> None:
        with self._cv:
            self._fails += 1
            self.counters["failed"] += 1
            delay = min(BACKOFF_MAX_S, BACKOFF_START_S * 2 ** (self._fails - 1))
            now = self._clock()
            self._backoff_until = now + delay
            self._probe_due = now + delay
            if kind != "busy" or force or self._fails >= BUSY_FAILURES:
                self._problem = text
                self._reachable = False
            for job in list(
                self._queue.values()
            ):  # they are asked again on their next scheduled bar
                self._forget(job)
            self._queue.clear()
            if self._inflight is not None:
                self._forget(self._inflight)
            if job is not None:  # the job just handled: its waiters must be free to ask again
                self._forget(job)
        self._log(logging.WARNING, f"{text}; Kronos blocks have no value until it is back")

    def _fork_refused(self, job: _Job, code: str, *, keep: bool = False) -> None:
        """
        Patch K3: there is no forecast with the fork of this job. The blocks that wait for it get the problem;
        the hub itself is fine (no back-off, nothing else is dropped). With `keep` (a fault that says nothing
        about the fork being gone) a block goes on using its last forecast, else it has no value.
        """
        with self._cv:
            self.counters["rejected"] += 1
            self._fork_refusals += 1
            subs = list(job.subs)
            self._forget(job)
        for feed, block, _made, _base in subs:
            feed._fork_problem(block, code, keep=keep)

    def _process(self, job: _Job) -> None:
        body = request_body(job.rows, job.bar_ns, job.horizon, job.samples, job.seed, job.model)
        try:
            status, data = self._transport("POST", "/forecast", body, self.timeout_s)
        except TimeoutError:
            if job.model:
                # a load that hangs must not hold back the others; a forecaster that is really down is
                # noticed by the next ordinary request
                self._fork_refused(job, "fork_no_answer", keep=True)
                return
            self._failed("timeout", "the Kronos forecaster did not answer in time", job=job)
            return
        except OSError as exc:
            self._failed(
                "unreachable",
                f"the Kronos forecaster is not reachable ({type(exc).__name__})",
                job=job,
            )
            return
        finally:
            with self._cv:
                self._inflight = None if self._inflight is job else self._inflight
        if job.model and status == 200 and not isinstance(data, dict):
            self._fork_refused(job, "fork_load_failed", keep=True)
            return
        if job.model and status == 200 and not _echo_matches(data, job.model):
            # a forecaster that ignored the field (or answered for another fork) forecast with some other
            # model: the answer is not used, not cached
            fork = data.get("fork")
            self._fork_refused(job, "fork_answer_other" if fork else "fork_unconfirmed")
            return
        if job.model and status != 200:
            code = self._fork_code(status, data)
            keep = code is None  # a refusal with a code removes the value at once
            if code is None and status == 500:
                # a fault while forecasting with a fork is the fork's: the others' requests go on
                code = "fork_load_failed"
            if code is not None:
                self._fork_refused(job, code, keep=keep)
                return
        if status == 200:
            summary = summarize(data, job.horizon)
            if summary is None and job.model:
                self._fork_refused(job, "fork_load_failed", keep=True)
                return
            if summary is None:
                self._failed(
                    "bad", "the Kronos forecaster sent an unusable answer", force=True, job=job
                )
                return
            with self._cv:
                self.counters["served"] += 1
                self._results[job.key] = summary
                while len(self._results) > RESULT_CACHE:
                    self._results.popitem(last=False)
                subs, job.subs = job.subs, []
                now_ns = int(self._wall() * 1_000_000_000)
                for feed, block, made, base in subs:
                    if self._waiting.get((feed.id, block)) == job.key:
                        del self._waiting[(feed.id, block)]
                    if (block, made) in feed.already_due:
                        feed.already_due.discard((block, made))
                        self.counters["already_due"] += 1
                    elif feed.is_late(block, made, now_ns):
                        self.counters["late"] += 1
                        feed.late += 1
                    feed._deliver(block, made, base, summary)
                    if job.model:
                        feed._fork_ok(block)
            self._healthy()
        elif status == 401:
            self._failed(
                "auth",
                "the Kronos forecaster refused the token (KRONOS_FORECASTER_TOKEN)",
                job=job,
            )
        elif status in (503, 504):
            self._failed("busy", f"the Kronos forecaster is busy (HTTP {status})", job=job)
        elif 400 <= status < 500:  # this request is invalid; the forecaster itself is fine
            with self._cv:
                self.counters["rejected"] += 1
                self._forget(job)
            self._log(logging.WARNING, f"the Kronos forecaster rejected a request (HTTP {status})")
        else:
            self._failed(
                "unreachable",
                f"the Kronos forecaster answered HTTP {status}",
                force=True,
                job=job,
            )

    @staticmethod
    def _fork_code(status: int, data: Any) -> str | None:
        """
        Patch K3: the fork problem code of a refused fork request, or None when the refusal carries no such
        code. Decided by the body, not by the status alone. Without a code `_process` goes by the status: a
        401, 503 or 504 (and any other 5xx but 500) is the hub's problem, as for any block; a 500 is the fork's
        problem; any other 4xx is an ordinary rejected request.
        """
        detail = data.get("detail") if isinstance(data, dict) else None
        code = detail.get("code") if isinstance(detail, dict) else None
        if is_fork_code(code):
            return str(code)
        if status == 422 and isinstance(detail, list):
            for item in detail:  # an old forecaster: the field `model` is not allowed
                loc = item.get("loc") if isinstance(item, dict) else None
                if isinstance(loc, (list, tuple)) and loc and loc[-1] == "model":
                    return "forecaster_old"
        return None

    # ---- attach-time look at a fork (Patch K3) -------------------------------------------------------
    def resolve_forks(self, feed: KronosFeed, refs: list[str]) -> None:
        """
        Ask the forecaster about each fork reference once (`GET /models/resolve`), in a thread of its own so
        that neither the strategy nor the hub's queue waits for it (the first look loads the fork, about
        9 s). A refusal or an unreachable forecaster sets the fork problem of the blocks that use it now,
        before their first forecast is due. Never raises; never changes the hub's own state.
        """
        if not refs:
            return
        thread = threading.Thread(
            target=self._resolve, args=(feed, list(refs)), name="kronos-resolve", daemon=True
        )
        with self._cv:
            self._resolvers = [t for t in self._resolvers if t.is_alive()]
            self._resolvers.append(thread)
        thread.start()

    def wait_resolves(self, timeout: float = 5.0) -> None:
        """
        Wait for the running attach-time looks to end (tests).
        """
        with self._cv:
            threads = list(self._resolvers)
        for thread in threads:
            thread.join(timeout=timeout)

    def _resolve(self, feed: KronosFeed, refs: list[str]) -> None:
        try:
            for ref in refs:
                code = self._resolve_one(ref)
                if code is not None:
                    feed._fork_problem_for(ref, code)
        except Exception:
            LOG.exception("looking up a Kronos fork failed")

    def _resolve_one(self, ref: str) -> str | None:
        path = "/models/resolve?" + urllib.parse.urlencode({"model": ref})
        try:
            status, data = self._transport("GET", path, None, RESOLVE_TIMEOUT_S)
        except (OSError, TimeoutError):
            return "forecaster_unreachable"
        if status == 200:
            return None if _echo_matches(data, ref) else "fork_answer_other"
        code = self._fork_code(status, data)
        if code is not None:
            return code
        return "forecaster_old" if status in (404, 405) else "forecaster_unreachable"

    # ---- status ---------------------------------------------------------------------------------
    @property
    def problem(self) -> str | None:
        return self._problem

    def status(self) -> dict[str, Any]:
        with self._cv:
            now = self._clock()
            return {
                "url": urllib.parse.urlsplit(self.url).netloc,
                "reachable": self._reachable,
                "problem": self._problem,
                "in_flight": self._inflight is not None,
                "queued": len(self._queue),
                "backoff_s": max(0.0, round(self._backoff_until - now, 1)),
                "last_ok_age_s": None if self._last_ok is None else round(now - self._last_ok, 1),
                "feeds": len(self._feed_refs),
                **self.counters,
                **({"fork_refused": self._fork_refusals} if self._fork_refusals else {}),
            }


class KronosFeed:
    """
    The forecast source of ONE strategy (what `kronos_set` receives). `submit` and `get` are called by the
    strategy's thread; the hub's thread only calls `_deliver`.
    """

    def __init__(
        self, hub: KronosHub, feed_id: int, label: str, instrument_id: str, bar_type: str
    ) -> None:
        self.hub = hub
        self.id = feed_id
        self.label = label
        self.instrument_id = instrument_id
        self.bar_type = bar_type
        # Patch D44: block -> {"bar_type", "interval", "bar_ns", "trigger_ns"} of the series it reads;
        # empty = every block reads `bar_type` (a strategy of an older compiler)
        self.series: dict[int, dict[str, Any]] = {}
        self.already_due: set[tuple[int, int]] = set()  # (block, made_open) asked for past its time
        self.late = (
            0  # forecasts of this strategy that arrived after the evaluation that could use them
        )
        self._inbox: collections.deque[tuple[int, int, float, Summary]] = collections.deque()
        # per block the two newest forecasts (by the bar they were made on): a delivery made on the bar
        # being processed must not hide the one that is still the valid one for that bar
        self._latest: dict[int, list[tuple[int, float, float, float, float, float | None]]] = {}
        self.received = 0
        # Patch K3: the Kronos forks of this strategy's blocks (empty for a strategy that names none, which
        # is then served exactly as before). `models` holds the references of the fork blocks, `_blocked` the
        # blocks whose reference is not valid (never asked), `_forks` the state of each fork block: a dict
        # that is REPLACED, never changed, so the strategy's thread can read it while the hub writes it
        self.models: dict[int, str] = {}
        self._blocked: dict[int, str] = {}
        self._forks: dict[int, dict[str, Any]] = {}
        self._fork_lock = threading.Lock()
        # blocks whose fork has been ANSWERED (a good answer or a refusal of the forecaster): the attach-time
        # look is only a hint for the time before any answer, so it never changes such a block again
        self._answered: set[int] = set()

    def set_models(self, models: Any, blocks: Mapping[int, Any]) -> None:
        """
        Patch K3: called once by `attach` (trusted platform code, before any request): remember which blocks
        name a fork. A value that is not a valid reference blocks its block (no request is ever made with
        it) and shows as a problem; the base blocks of the strategy are not affected.
        """
        if not isinstance(models, Mapping):
            models = {int(b): None for b in blocks}
        for raw, ref in models.items():
            try:
                block = int(raw)
            except (TypeError, ValueError):
                continue
            if block not in blocks:
                continue
            if isinstance(ref, str) and FORK_REF_RE.fullmatch(ref):
                self.models[block] = ref
                self._forks[block] = self._fork_doc(ref, "ok", None, None)
            else:
                self._blocked[block] = "model_malformed"
                self._forks[block] = self._fork_doc(
                    str(ref)[:64] if isinstance(ref, str) else "",
                    "problem",
                    "model_malformed",
                    self._now(),
                )

    def model_of(self, block: int) -> str | None:
        """
        The fork reference of a block, None for a block of the base model.
        """
        return self.models.get(block)

    def blocked(self, block: int) -> bool:
        return block in self._blocked

    def _now(self) -> float:
        return round(float(self.hub._wall()), 1)

    @staticmethod
    def _fork_doc(ref: str, state: str, code: str | None, since: float | None) -> dict[str, Any]:
        return {
            "model": ref,
            "state": state,
            "code": code,
            "message": fork_reason(code) if code else "",
            "since": since,
        }

    def _fork_problem_for(self, ref: str, code: str) -> None:
        for block in [b for b, r in self.models.items() if r == ref]:
            self._fork_problem(block, code, from_look=True)

    def _fork_problem(
        self, block: int, code: str, from_look: bool = False, *, keep: bool = False
    ) -> None:
        """
        Patch K3 (hub's thread): the fork of this block was refused or could not be asked. The block has no
        value, or with `keep` goes on using its last forecast; the problem is logged when it starts (or
        changes), never once per refused request.
        """
        with self._fork_lock:
            current = self._forks.get(block)
            if current is None or block in self._blocked:
                return
            if from_look:
                if block in self._answered:  # a check result never overrides an answer
                    return
            else:
                self._answered.add(block)
            # a fork the forecaster REFUSED has no value until a good answer, whatever fails after that
            keep = keep and (current["state"] == "ok" or bool(current.get("keep")))
            if (current["state"], current["code"], bool(current.get("keep"))) == (
                "problem",
                code,
                keep,
            ):
                return
            since = current["since"] if current["state"] == "problem" else self._now()
            self._forks[block] = {
                **self._fork_doc(current["model"], "problem", code, since),
                "keep": keep,
            }
            ref = current["model"]
        self.hub._log(
            logging.WARNING,
            f"Kronos fork {ref.partition(':')[0]} of deployment {self.label} is not available to the "
            f"forecaster ({fork_reason(code)}); "
            + (
                "until it is, its Kronos block has at most its last forecast, and none once that is "
                "older than 2 x N bars"
                if keep
                else "its Kronos block has no forecast until it is"
            ),
        )

    def _fork_ok(self, block: int) -> None:
        """
        Patch K3 (hub's thread): a forecast of this fork block was answered and checked: the problem, if any,
        is over (logged once).
        """
        with self._fork_lock:
            current = self._forks.get(block)
            if current is None or block in self._blocked:
                return
            self._answered.add(block)
            if current["state"] != "problem":
                return
            self._forks[block] = self._fork_doc(current["model"], "ok", None, None)
            ref = current["model"]
        self.hub._log(
            logging.INFO,
            f"Kronos fork {ref.partition(':')[0]} of deployment {self.label} is available again",
        )

    def submit(
        self,
        block: int,
        open_ns: int,
        lookback: int,
        horizon: int,
        samples: int,
        seed: int,
        bar_ns: int,
        rows: list[Row],
    ) -> None:
        self.hub.enqueue(self, block, open_ns, lookback, horizon, samples, seed, bar_ns, rows)

    def get(
        self, block: int, open_ns: int
    ) -> tuple[int, float, float, float, float, float | None] | None:
        """
        `(made_open_ns, base_close, close, high, low, spread)` of the newest forecast of `block` made on a
        bar BEFORE the bar that opened at `open_ns`, or None.
        """
        inbox = self._inbox
        while inbox:
            b, made, base, (close, high, low, spread) = inbox.popleft()
            kept = [e for e in self._latest.get(b, []) if e[0] != made]
            kept.append((made, base, close, high, low, spread))
            kept.sort(key=lambda e: e[0])
            self._latest[b] = kept[-2:]
        if self._forks:
            doc = self._forks.get(block)
            if doc is not None and doc["state"] == "problem" and not doc.get("keep"):
                return None  # Patch K3: a fork that is refused has no value (never an old one)
        for entry in reversed(self._latest.get(block, [])):
            if entry[0] < open_ns:
                return entry
        return None

    def series_instrument(self, block: int) -> str:
        """
        Patch D45c: the instrument the block reads (the strategy's own unless the block sits on another
        coin's Market bars block).
        """
        return str(self.series.get(block, {}).get("instrument_id") or self.instrument_id)

    def series_bar_type(self, block: int) -> str:
        """
        The series name the block reads (the strategy's own bar type when it declared none).
        """
        return str(self.series.get(block, {}).get("bar_type") or self.bar_type)

    def usable_ns(self, block: int, made_open_ns: int, bar_ns: int) -> int:
        """
        The epoch instant of the first evaluation that may use a forecast made on the candle that opened
        at `made_open_ns` (the rule of `compiler/kronos.py`): the candle closes at `made_open + bar_ns`;
        a block not slower than the trigger is used from the close of the NEXT own candle, a block
        slower than the trigger from the close of the first trigger bar that opens after that.
        """
        trigger_ns = int(self.series.get(block, {}).get("trigger_ns") or 0)
        return made_open_ns + bar_ns + (trigger_ns or bar_ns)

    def is_late(self, block: int, made_open_ns: int, now_ns: int) -> bool:
        bar_ns = int(self.series.get(block, {}).get("bar_ns") or 0)
        if not bar_ns:  # an older strategy: its bar length travels with the request only
            return False
        return now_ns > self.usable_ns(block, made_open_ns, bar_ns)

    def problem(self) -> str | None:
        return self.hub.problem

    def _fork_message(self) -> str | None:
        """
        The refused forks in one plain sentence each, or None. It goes into the status of the deployment, which
        is shown on the page: a fork that gives no forecast must be seen there.
        """
        refused = {
            doc["model"].partition(":")[0]: doc["message"]
            for _block, doc in sorted(self._forks.items())
            if doc["state"] == "problem"
        }
        return (
            "; ".join(f"model {name} is not available ({why})" for name, why in refused.items())
            or None
        )

    def _deliver(self, block: int, made_open_ns: int, base: float, summary: Summary) -> None:
        # called from the hub's thread (or the submitting thread for a cached answer): append only
        self._inbox.append((block, made_open_ns, base, summary))
        self.received += 1

    def status(self) -> dict[str, Any]:
        """
        A small read-only snapshot for the deployment status (safe from any thread).
        """
        problem = self.hub.problem or self._fork_message()
        return {
            "state": "unavailable" if problem else "ok",
            "message": problem or "",
            "forecasts": self.received,
            **(
                {
                    "late": self.late,
                    "series": {str(b): str(v.get("interval")) for b, v in self.series.items()},
                    # Patch D45c: a block on another coin's Market bars block names its coin
                    **(
                        {
                            "coins": {
                                str(b): str(v["instrument_id"])
                                for b, v in self.series.items()
                                if v.get("instrument_id")
                            }
                        }
                        if any(v.get("instrument_id") for v in self.series.values())
                        else {}
                    ),
                }
                if self.series
                else {}
            ),
            # Patch K3: only a strategy that names a Kronos fork has this part
            **(
                {
                    "forks": {
                        str(b): {k: v for k, v in doc.items() if k != "keep"}
                        for b, doc in sorted(self._forks.items())
                    }
                }
                if self._forks
                else {}
            ),
        }


# ---- the process-wide hub -------------------------------------------------------------------------
_HUB: KronosHub | None = None
_HUB_LOCK = threading.Lock()
_TOKEN: str | None = None  # handed over through the supervisor's secret pipe (see `configure`)


def configure(token: str | None) -> None:
    """
    The forecaster token, as read from the supervisor's secret pipe (`NODE_SECRETS_FD`): the node's
    environment never holds it. Called once by `run_node.main` before any strategy is built.
    """
    global _TOKEN
    _TOKEN = (token or "").strip() or None


def get_hub(env: Mapping[str, str] | None = None) -> KronosHub:
    """
    The one hub of this process (created on first use from `KRONOS_FORECASTER_URL` / `_TOKEN`).
    """
    global _HUB
    with _HUB_LOCK:
        if _HUB is None:
            source = os.environ if env is None else env
            url = (source.get(ENV_URL) or DEFAULT_URL).strip()
            token = (_TOKEN or source.get(ENV_TOKEN) or "").strip()
            try:
                timeout = float(source.get(ENV_TIMEOUT) or REQUEST_TIMEOUT_S)
            except ValueError:
                timeout = REQUEST_TIMEOUT_S
            _HUB = KronosHub(url, token, timeout_s=max(5.0, min(timeout, 300.0)))
        return _HUB


def set_hub(hub: KronosHub | None) -> None:
    """
    Install (tests) or drop the process-wide hub.
    """
    global _HUB
    with _HUB_LOCK:
        previous, _HUB = _HUB, hub
    if previous is not None and previous is not hub:
        previous.stop()


def hub_status() -> dict[str, Any] | None:
    """
    The hub's status for the node status document, or None when no strategy ever used it.
    """
    hub = _HUB
    return hub.status() if hub is not None else None


# the engine Single publishes no forecast status of its own per strategy, so it cannot say "ok" about a fork
SINGLE_ENGINE_FORK_MESSAGE = (
    "This strategy uses a model you trained. It needs the deployment engine Multi. Here Zevs cannot "
    "tell you whether its forecasts arrive."
)


def uses_fork() -> bool:
    """Whether a strategy of this process forecasts with a trained model."""
    hub = _HUB
    if hub is None:
        return False
    with hub._cv:
        return any(feed.models for feed in hub._feed_refs)


def feed_status(strategy: Any) -> dict[str, Any] | None:
    """
    The Kronos status of one strategy (None when it has no Kronos block).
    """
    feed = getattr(strategy, "_kronos_feed", None)
    return feed.status() if isinstance(feed, KronosFeed) else None


def settings_default(interval: str | None, deploy_dir: str | None = None) -> int:
    """
    The Settings default "every N bars" for `interval` (the built-in default when the settings document is
    missing or unreadable).
    """
    directory = deploy_dir or os.environ.get("PLATFORM_DEPLOY_DIR", "/deployments")
    doc = None
    try:
        loaded = runtime_settings.read_settings(directory)
        doc = loaded[0] if loaded else None
    except runtime_settings.SettingsFileError:
        doc = None
    return int(runtime_settings.forecast_every_for(doc, interval or "") or 1)


def attach(
    strategy: Any,
    deployment: Mapping[str, Any],
    *,
    hub: KronosHub | None = None,
    deploy_dir: str | None = None,
) -> KronosFeed | None:
    """
    Give a strategy that has Kronos blocks (a module of compiler v26+) its forecast source. Called ONCE, by
    the thread that builds the strategy. Returns None for a strategy without such blocks; never raises (a
    failure is logged and the strategy simply has no forecasts).
    """
    plan_fn = getattr(strategy, "kronos_plan", None)
    set_fn = getattr(strategy, "kronos_set", None)
    if not callable(plan_fn) or not callable(set_fn):
        return None
    try:
        plan = plan_fn()
        blocks: Mapping[int, tuple[int, int, int, int, int]] = plan["blocks"]
        if not blocks:
            return None
        interval = INTERVAL_NAMES.get(int(plan["bar_ns"]) // 1_000_000_000)
        default = settings_default(interval, deploy_dir)
        # Patch D44: blocks on other timeframes: per block the series it reads and the Settings default
        # of THAT interval ("series" is absent from the plan of an older module)
        declared: Mapping[int, tuple[int, str, int, int]] = plan.get("series") or {}
        instrument_id = str(deployment["instrument_id"])
        # Patch D45c: a block on another coin's Market bars block reads THAT coin's series (`sources`: block
        # -> (instrument, bar type of its series)); the strategy's own coin may differ from the compiled
        # one (a multi-coin deployment), so the other coins are told by the module's `feeds_plan`
        sources: Mapping[int, tuple[str, str]] = plan.get("sources") or {}
        feeds_fn = getattr(strategy, "feeds_plan", None)
        other_coins: frozenset[str] = frozenset()
        if callable(feeds_fn):
            try:
                other_coins = frozenset(str(f["instrument_id"]) for f in feeds_fn(0)["feeds"])
            except Exception:
                other_coins = frozenset()
        series: dict[int, dict[str, Any]] = {}
        defaults: dict[str, int] = {}
        every: dict[int, int] = {}
        for i, spec in blocks.items():
            row = declared.get(i)
            if row is None:
                every[int(i)] = int(spec[4]) or default
                continue
            _slot, name, own_ns, trig_ns = row
            if name not in defaults:
                defaults[name] = (
                    default if own_ns == int(plan["bar_ns"]) else settings_default(name, deploy_dir)
                )
            every[int(i)] = int(spec[4]) or defaults[name]
            series[int(i)] = {
                "interval": str(name),
                "bar_ns": int(own_ns),
                "trigger_ns": int(trig_ns),
                # the subscribed series keeps the name the deployment gave it
                "bar_type": str(deployment["bar_type"])
                if int(own_ns) == int(plan["bar_ns"])
                else f"{instrument_id}-{name}-LAST-EXTERNAL",
            }
            source = sources.get(int(i))
            if source is not None and str(source[0]) in other_coins:
                series[int(i)]["instrument_id"] = str(source[0])
                series[int(i)]["bar_type"] = str(source[1])
        the_hub = hub or get_hub()
        feed = the_hub.feed(
            str(deployment.get("deployment_id") or deployment.get("slot") or ""),
            instrument_id,
            str(deployment["bar_type"]),
        )
        feed.series = series
        # Patch K3: the module of a strategy that names a Kronos fork lists it (`models` is absent from the
        # plan of every other module, also of every module compiled before this patch)
        models = plan.get("models")
        if models:
            feed.set_models(models, blocks)
        set_fn(feed, every)
        strategy._kronos_feed = feed
        if feed.models:
            LOG.info(
                "Kronos fork block(s) of %s: %s",
                deployment.get("instrument_id"),
                ", ".join(sorted({r.partition(":")[0] for r in feed.models.values()})),
            )
            the_hub.resolve_forks(feed, sorted(set(feed.models.values())))
        LOG.info(
            "Kronos forecast block(s) of %s on %s: refreshed every %s bars (%s)",
            deployment.get("instrument_id"),
            ", ".join(sorted({v["interval"] for v in series.values()})) or interval,
            ", ".join(str(n) for n in every.values()),
            "the Settings default" if default in every.values() else "the blocks' own values",
        )
        return feed
    except Exception:
        LOG.exception("Kronos blocks could not be attached; they will have no value")
        return None
