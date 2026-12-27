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
# a module stored by another version of Zevs can name a model this one does not have
OTHER_MODEL = (
    "this strategy was compiled for a Kronos model that this version does not have: its forecast blocks give "
    "no value (compile it again with the base model). Stop loss, take profit and trailing exits keep working. "
    "An exit that depends on the forecast will not fire; close the position yourself if you want out."
)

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


def request_body(
    rows: list[Row],
    bar_ns: int,
    horizon: int,
    samples: int,
    seed: int,
) -> bytes:
    """
    The JSON body of `POST /forecast`: `ts` is the bar OPEN in epoch seconds, closed bars only.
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
        },
        separators=(",", ":"),
    ).encode()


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
                job = _Job(key, rows, bar_ns, horizon, samples, seed, deadline)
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

    def _process(self, job: _Job) -> None:
        body = request_body(job.rows, job.bar_ns, job.horizon, job.samples, job.seed)
        try:
            status, data = self._transport("POST", "/forecast", body, self.timeout_s)
        except TimeoutError:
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
        if status == 200:
            summary = summarize(data, job.horizon)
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
        # blocks of a stored module that name another model than base: they never get a value
        self.blocked: set[int] = set()
        self.already_due: set[tuple[int, int]] = set()  # (block, made_open) asked for past its time
        self.late = (
            0  # forecasts of this strategy that arrived after the evaluation that could use them
        )
        self._inbox: collections.deque[tuple[int, int, float, Summary]] = collections.deque()
        # per block the two newest forecasts (by the bar they were made on): a delivery made on the bar
        # being processed must not hide the one that is still the valid one for that bar
        self._latest: dict[int, list[tuple[int, float, float, float, float, float | None]]] = {}
        self.received = 0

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
        if block in self.blocked:
            return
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
        return OTHER_MODEL if self.blocked else self.hub.problem

    def _deliver(self, block: int, made_open_ns: int, base: float, summary: Summary) -> None:
        # called from the hub's thread (or the submitting thread for a cached answer): append only
        self._inbox.append((block, made_open_ns, base, summary))
        self.received += 1

    def status(self) -> dict[str, Any]:
        """
        A small read-only snapshot for the deployment status (safe from any thread).
        """
        problem = self.problem()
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
        models = plan.get("models")
        if models:
            named = models if isinstance(models, Mapping) else blocks
            feed.blocked = {int(block) for block in named}
            LOG.error("ALERT: %s on %s: %s", feed.label, instrument_id, OTHER_MODEL)
        set_fn(feed, every)
        strategy._kronos_feed = feed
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
