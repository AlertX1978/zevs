"""
Redis consumer: discovers the node's message bus streams and feeds `DashboardState`.

The node writes one stream per topic: `trader-<TRADER_ID>:<prefix>:<topic>`. The consumer

1. loads a best-effort snapshot from the Redis cache keys (`snapshot.py`),
2. discovers the stream keys with `SCAN` (re-run every few seconds so streams that appear
   later, such as the first order event stream, are picked up),
3. seeds each newly found stream from its recent history (`XREVRANGE`), so charts, funding
   rates and recent order events are populated immediately, then
4. follows all streams with one blocking `XREAD` from the last seen ID.

Any Redis error drops the connection and retries with exponential backoff (1 s up to 30 s,
jittered). The consumer reads from Redis, with TWO exceptions (Patch D18 and D69). The first: the paper session
journal (`journal.py`) is stored under its own key namespace `trader-<ID>:dashboard:paper_journal:`
and read back by the history endpoints. The second is the exit reason of each closed position,
under `trader-<ID>:dashboard:exit_reasons` (`exit_reasons.py`). Nothing else is ever written.

"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any

import redis.asyncio as redis

from .config import (
    CANDLE_BUFFER,
    CANDLE_TOPIC_PREFIX,
    ENVIRONMENTS,
    EVENT_TOPIC_PREFIXES,
    Config,
)
from .exit_reasons import ExitReasonStore
from .journal import JournalStore, parse_paper_epoch
from .labels import departed_states, extract_strategy_labels, labels_complete
from .parser import parse_entry, topic_wanted
from .safe import finite_float, loads_checked
from .snapshot import load_cache_snapshot
from .state import CLOSED_ORDER_STATUSES, DashboardState
from .streams import (
    CLASS_LIMITS,
    CLASS_NAMES,
    StreamReport,
    candle_instrument,
    clean_name,
    plan_streams,
    report_names,
)
from .streams import (
    stream_priority as stream_priority,  # re-exported: tests and callers use it here
)
from .telemetry import telemetry_topic

LOG = logging.getLogger("dashboard.consumer")

DISCOVERY_INTERVAL = 5.0
NODE_STATUS_INTERVAL = 2.0
JOURNAL_INTERVAL = 2.0  # store the queued journal records at most this often
EXIT_REASON_INTERVAL = 5.0  # store the changed exit reasons at most this often (Patch D69)
PAPER_REPORT_INTERVAL = 5.0  # how often the node's stored paper account is read (journal)
XREAD_BLOCK_MS = 1000
XREAD_COUNT = 500  # entries per stream and read ...
XREAD_BURST = (
    100_000  # ... but at most about this many in one answer (what 200 streams could return)
)
SEED_QUOTES = 5000  # about the stream's autotrim_maxlen: chart history after a restart
SEED_EVENTS = 1000  # every entry an event stream still holds (the node trims it to 30 min / ~5000)
IGNORED_LOG_INTERVAL = 600.0  # one WARNING per this many seconds while streams are ignored
IGNORED_LOG_FIRST = 10  # streams named one by one in the log when they first appear
SEED_LATEST = 1
SEED_TELEMETRY = 1000  # about the stream's retention: the decision log after a restart
BACKOFF_MIN = 1.0
BACKOFF_MAX = 30.0


def seed_count(topic: str, candle_buffer: int = CANDLE_BUFFER) -> int:
    """
    Return how many recent entries to read from a newly discovered stream.
    """
    if topic.startswith(CANDLE_TOPIC_PREFIX):
        return candle_buffer
    if topic.startswith("data.quotes."):
        return SEED_QUOTES
    if topic.startswith(EVENT_TOPIC_PREFIXES):
        return SEED_EVENTS
    if telemetry_topic(topic):
        return SEED_TELEMETRY
    return SEED_LATEST


def entry_ms(entry_id: str) -> int:
    """
    Return the millisecond timestamp part of a Redis stream entry ID.
    """
    try:
        return int(entry_id.split("-", 1)[0])
    except ValueError:
        return 0


class StreamConsumer:
    """
    Follows the node's Redis streams and applies every entry to the shared state.
    """

    def __init__(self, cfg: Config, state: DashboardState) -> None:
        self.cfg = cfg
        self.state = state
        self.last_ids: dict[str, str] = {}
        self.dropped = 0
        self.rejected_errors = 0  # the part of `dropped` that raised (a bug), not just unwanted
        self._backoff = BACKOFF_MIN
        self.journal_store = (
            JournalStore(cfg.trader_key, state.journal) if state.journal is not None else None
        )
        self._journal_failing = False
        # Patch D69: the exit reasons kept across a restart (None when the state keeps none)
        self.exit_store = ExitReasonStore(cfg.trader_key) if state.exit_book.enabled else None
        self._status_refused = False
        self._next_report = 0.0
        # Patch D55: the streams that are wanted but not followed (key -> class), what was said
        # about them in the log, and how many followed streams gave up their place
        self.ignored: dict[str, str] = {}
        self.streams_dropped = 0
        self._ignored_said: set[str] = set()
        self._ignored_log_at = float("-inf")

    def _client(self, *, decode: bool) -> redis.Redis:
        return redis.Redis(
            host=self.cfg.redis_host,
            port=self.cfg.redis_port,
            password=self.cfg.redis_password,
            decode_responses=decode,
            # Patch DB1: bytes that are not UTF-8 become U+FFFD instead of raising on read, which
            # would drop the session again after every reconnect (the entry stays in the stream).
            # A no-op for valid UTF-8 and for the binary client.
            encoding_errors="replace",
            socket_connect_timeout=5,
            socket_timeout=15,
            health_check_interval=15,
        )

    async def run(self) -> None:
        """
        Consume forever, reconnecting with backoff. Only cancellation ends this coroutine.
        """
        while True:
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"
                self.state.set_redis(False, message)
                delay = self._backoff * (0.5 + random.random())
                LOG.warning("Redis session failed (%s); retrying in %.1f s", message, delay)
                await asyncio.sleep(delay)
                self._backoff = min(self._backoff * 2, BACKOFF_MAX)

    async def _session(self) -> None:
        client = self._client(decode=True)
        raw_client = self._client(decode=False)
        try:
            await client.ping()
            self.state.set_redis(True)
            self._backoff = BACKOFF_MIN
            LOG.info("Connected to Redis %s:%s", self.cfg.redis_host, self.cfg.redis_port)
            await self._load_cache(raw_client)
            await self._follow(client)
        finally:
            await client.aclose()
            await raw_client.aclose()

    async def _load_cache(self, raw_client: Any) -> None:
        try:
            counts = await load_cache_snapshot(
                raw_client,
                self.cfg.trader_key,
                lambda event: self.state.apply(event, now=time.time(), source="cache"),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the snapshot is optional; never block streaming on it
            LOG.warning("Cache snapshot failed: %s: %s", type(exc).__name__, exc)
            return
        LOG.info("Cache snapshot: %s", counts)

    def _traded(self) -> set[str]:
        """
        The instruments somebody trades: an open position, an open order or a deployed strategy.
        """
        state = self.state
        out: set[str] = set()
        for position in list(state.positions.values()):
            out.add(str(position.get("instrument_id") or ""))
        for order in list(state.orders.values()):
            if order.get("status") not in CLOSED_ORDER_STATUSES:
                out.add(str(order.get("instrument_id") or ""))
        for label in list(state.strategy_labels.values()):
            if isinstance(label, dict):
                out.add(str(label.get("instrument_id") or ""))
        out.discard("")
        return out

    async def _discover(self, client: Any) -> None:
        prefix = f"{self.cfg.stream_key_prefix}:"
        found: dict[str, str] = {}
        async for key in client.scan_iter(match=f"{prefix}*", count=500):
            if topic_wanted(key[len(prefix) :]):
                found[key] = key[len(prefix) :]
        plan = plan_streams(
            found,
            self.last_ids,
            limit=self.cfg.max_streams,
            class_limits=CLASS_LIMITS,
            traded=self._traded(),
            known_instruments=self.state.instruments.keys(),
            live_ids=set(self.state.strategy_labels),
        )
        for key in plan.forget:  # the stream is gone from Redis: its place is free again
            del self.last_ids[key]
        for key in plan.drop:
            self.last_ids.pop(key, None)
        if plan.drop:
            self.streams_dropped += len(plan.drop)
            self._say_dropped(plan, prefix)
        for key in plan.follow:
            await self._seed(client, key, key[len(prefix) :])
        self.ignored = dict(plan.ignored)
        self._say_ignored(prefix)
        self.state.set_stream_count(len(self.last_ids))
        self.state.set_stream_report(self._report(plan, prefix))

    def _report(self, plan: Any, prefix: str) -> StreamReport:
        ignored = dict.fromkeys(CLASS_NAMES, 0)
        for name in self.ignored.values():
            ignored[name] += 1
        off: list[list[str]] = []
        for key in sorted(k for k, name in self.ignored.items() if name == "candles"):
            series = candle_instrument(key[len(prefix) :])
            if series is not None:
                off.append([series[0], series[1]])
        return StreamReport(
            limit=self.cfg.max_streams,
            followed=len(self.last_ids),
            ignored=ignored,
            names=report_names(self.ignored, len(prefix)),
            candles_off=off,
            unused=len(plan.unused),
            dropped=self.streams_dropped,
        )

    def _say_dropped(self, plan: Any, prefix: str) -> None:
        """
        One WARNING for the streams that gave up their place in this pass (never one line per pass).
        """
        names = ", ".join(clean_name(k[len(prefix) :]) for k in plan.drop[:IGNORED_LOG_FIRST])
        more = len(plan.drop) - IGNORED_LOG_FIRST
        LOG.warning(
            "Stream limit: %d followed stream(s) gave up their place for more important ones: %s%s",
            len(plan.drop),
            names,
            f" and {more} more" if more > 0 else "",
        )

    def _say_ignored(self, prefix: str) -> None:
        """
        The ignored streams in the log: each one named once when it first appears (the first few; the
        rest in one line), then one summary line every `IGNORED_LOG_INTERVAL` seconds with the count.
        """
        current = set(self.ignored)
        for key in sorted(self._ignored_said - current):  # followed now, or gone
            self._ignored_said.discard(key)
            LOG.info("Stream %s is no longer ignored", clean_name(key[len(prefix) :]))
        fresh = sorted(current - self._ignored_said)
        if fresh:
            for key in fresh[:IGNORED_LOG_FIRST]:
                LOG.warning(
                    "Stream limit reached (%d streams in all): not following %s stream %s",
                    self.cfg.max_streams,
                    self.ignored[key],
                    clean_name(key[len(prefix) :]),
                )
            if len(fresh) > IGNORED_LOG_FIRST:
                LOG.warning(
                    "Stream limit reached; %d more streams are not followed",
                    len(fresh) - IGNORED_LOG_FIRST,
                )
            self._ignored_said.update(fresh)
            self._ignored_log_at = time.monotonic()
        elif current and time.monotonic() - self._ignored_log_at >= IGNORED_LOG_INTERVAL:
            self._ignored_log_at = time.monotonic()
            counts = {n: list(self.ignored.values()).count(n) for n in CLASS_NAMES}
            LOG.warning(
                "Stream limit still reached; %d streams are not followed (%s)",
                len(current),
                ", ".join(f"{n} {c}" for n, c in counts.items() if c),
            )

    async def _seed(self, client: Any, key: str, topic: str) -> None:
        entries = await client.xrevrange(key, count=seed_count(topic, self.cfg.candle_buffer))
        self.last_ids[key] = entries[0][0] if entries else "0-0"
        for entry_id, fields in reversed(entries):
            self._handle(fields, entry_id, seeded=True)
        LOG.info("Following stream %s (seeded %d entries)", key, len(entries))

    def _handle(self, fields: dict[str, str], entry_id: str, *, seeded: bool) -> None:
        try:
            event = parse_entry(fields)
        except Exception:  # Patch DB1: a parser bug on one entry must not look like a Redis outage
            self._reject("parse", entry_id)
            return
        if event is None:
            self.dropped += 1
            return
        try:
            self.state.apply(event, now=time.time(), seeded=seeded, entry_ms=entry_ms(entry_id))
        except Exception:  # a reducer bug must not look like a Redis outage
            self._reject("apply", entry_id)

    def _reject(self, what: str, entry_id: str) -> None:
        """
        Count an entry that could not be parsed or applied (call from an `except` block) and log it:
        the first few, then one in a thousand, so a stream of bad entries cannot flood the log.
        """
        self.dropped += 1
        self.rejected_errors += 1
        if self.rejected_errors <= 20 or self.rejected_errors % 1000 == 0:
            LOG.exception("Failed to %s entry %s (%d so far)", what, entry_id, self.rejected_errors)

    async def _poll_node_status(self, client: Any) -> bool:
        """
        Read the node's published status (active mode, paper flag, trading epoch). The dashboard
        never talks to the node; this key is written by the node's supervisor.
        """
        try:
            raw = await client.get(self.cfg.node_status_key)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.debug("node status read failed: %s", exc)
            return False
        if not raw:
            return False
        try:
            status = loads_checked(raw)  # Patch DB1: a lone surrogate in it is refused
        except ValueError as exc:
            if not self._status_refused:  # once per spell, not every poll
                LOG.warning("Node status document refused: %s", exc)
            self._status_refused = True
            return False
        self._status_refused = False
        if not isinstance(status, dict):
            return False
        environment = status.get("environment")
        epoch = status.get("trading_epoch")
        new_epoch = epoch if isinstance(epoch, str) else None
        changed = bool(new_epoch) and new_epoch != self.state.trading_epoch
        journal = self.state.journal
        if changed and journal is not None and journal.wants_report():
            # the node's final document of the ending run: read it BEFORE the epoch flips (the
            # new run has not written its own yet) and ignore anything the new run wrote
            parsed = parse_paper_epoch(new_epoch)
            before = (
                float(parsed[1])
                if parsed and parsed[1].isascii() and parsed[1].isdigit() and len(parsed[1]) <= 18
                else None
            )
            await self._poll_paper_report(client, before=before)
        supervisor = status.get("supervisor")
        started = supervisor.get("child_started_at") if isinstance(supervisor, dict) else None
        if isinstance(started, bool) or not isinstance(started, (int, float)):
            started = None
        elif finite_float(started) is None:  # nan, inf, or an integer too large for a float
            started = None
        reset = self.state.set_node_info(
            environment if isinstance(environment, str) and environment in ENVIRONMENTS else None,
            bool(status.get("paper", False)),
            new_epoch,
            child_started_at=started,
        )
        # Patch D72: the node's own list of open positions and its equity (the Monitor compares)
        self.state.set_node_account(status.get("account"), now=time.time())
        # Patch D20: the strategy names and versions of the same status document
        self.state.set_strategy_labels(
            extract_strategy_labels(status),
            new_epoch,
            complete=labels_complete(status),
            gone=departed_states(status),
        )
        if reset:
            # The node purged its account/order/position event streams: follow them from scratch
            # (the next discovery re-seeds them) so the new account shows up immediately.
            prefix = f"{self.cfg.stream_key_prefix}:"
            for key in [
                k for k in self.last_ids if k[len(prefix) :].startswith(EVENT_TOPIC_PREFIXES)
            ]:
                del self.last_ids[key]
        return changed

    async def _poll_paper_report(self, client: Any, *, before: float | None = None) -> None:
        """
        Read (never write) the node's stored paper account document while a paper session is live:
        it is what the node settles the open positions with at its next restart, so the journal can
        report how they were closed.
        """
        try:
            raw = await client.get(f"{self.cfg.trader_key}:platform:paper_account")
            doc = loads_checked(raw) if raw else None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.debug("paper account read failed: %s", exc)
            return
        if isinstance(doc, dict) and self.state.journal is not None:
            try:
                self.state.journal.note_report(doc, time.time(), before=before)
            except Exception:  # Patch DB1: a bad document is not a Redis outage
                LOG.warning("Paper account document refused", exc_info=True)

    async def _journal_tick(self, client: Any) -> None:
        """
        Keep the paper session journal in step: load the stored live session once, read the node's
        paper account, store what was queued. A failure never disturbs streaming (and is retried).
        """
        journal = self.state.journal
        if journal is None or self.journal_store is None:
            return
        try:
            if not journal.loaded:
                await self.journal_store.load(client)
            self.state.restore_equity()
            self.state.restore_strategy_pnl()
            self.state.restore_history()
            self.state.restore_ledger()
            if journal.wants_report() and time.monotonic() >= self._next_report:
                self._next_report = time.monotonic() + PAPER_REPORT_INTERVAL
                await self._poll_paper_report(client)
            await self.journal_store.flush(client)
            self._journal_failing = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._journal_failing:
                LOG.warning(
                    "Paper journal storage failed (will retry): %s: %s", type(exc).__name__, exc
                )
            self._journal_failing = True

    async def _exit_reason_tick(self, client: Any) -> None:
        """
        Patch D69: read the stored exit reasons once, then store the ones that changed. Bounded in time and
        never raises (a failure is counted in `state.exit_book.errors` and retried).
        """
        if self.exit_store is None:
            return
        entries = await self.exit_store.tick(
            client, self.state.exit_book, time.time(), time.monotonic()
        )
        if entries is not None:
            self.state.restore_exit_reasons(entries)

    async def _housekeeping(self, client: Any, due: dict[str, float]) -> None:
        """
        The periodic node status and journal work of the follow loop (`due`: monotonic deadlines).
        A changed trading epoch makes the journal store at once, so the session that just ended is
        readable by the Monitor before it asks for the list.
        """
        if time.monotonic() >= due["status"]:
            try:
                changed = await self._poll_node_status(client)
            except asyncio.CancelledError:
                raise
            except Exception:  # Patch DB1: a bad status document is not a Redis outage
                LOG.warning("Node status document refused", exc_info=True)
                changed = False
            due["status"] = time.monotonic() + NODE_STATUS_INTERVAL
            if changed:
                due["journal"] = 0.0
        if time.monotonic() >= due["journal"]:
            await self._journal_tick(client)
            due["journal"] = time.monotonic() + JOURNAL_INTERVAL
        if time.monotonic() >= due.setdefault("exit_reasons", 0.0):
            await self._exit_reason_tick(client)
            due["exit_reasons"] = time.monotonic() + EXIT_REASON_INTERVAL

    async def _follow(self, client: Any) -> None:
        next_discovery = 0.0
        due = {"status": 0.0, "journal": 0.0}
        while True:
            await self._housekeeping(client, due)
            if time.monotonic() >= next_discovery:
                await self._discover(client)
                next_discovery = time.monotonic() + DISCOVERY_INTERVAL
            if not self.last_ids:
                await asyncio.sleep(1.0)
                continue
            await self._read(client)

    async def _read(self, client: Any) -> None:
        """
        One blocking read of every followed stream from its last seen ID; apply what arrived.
        """
        # COUNT is per stream: with many streams a backlog (after a stall) must not become one huge answer
        count = min(XREAD_COUNT, max(50, XREAD_BURST // max(1, len(self.last_ids))))
        response = await client.xread(
            streams=dict(self.last_ids),
            count=count,
            block=XREAD_BLOCK_MS,
        )
        if not response:
            return
        items = response.items() if isinstance(response, dict) else response
        for key, entries in items:
            for entry_id, fields in entries:
                self.last_ids[key] = entry_id
                self._handle(fields, entry_id, seeded=False)
