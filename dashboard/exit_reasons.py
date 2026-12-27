"""
Exit reasons that survive a restart of the dashboard (Patch D69).

The dashboard learns WHY a position closed (stop loss, take profit, signal, ...) only from the strategy's
telemetry `exit` entries, matched to the closed row in memory (`DashboardState._pair_exits`). After a
restart of the dashboard container the older rows come back (from the node's streams or the paper journal)
without a reason. This module keeps the reason of each closed row in a small Redis store of the dashboard's
OWN, so the reason is back after a restart.

* `ExitReasonBook` is the synchronous half, held by `DashboardState`: the reasons loaded from the store
  that wait for their row, the rows whose reason came from the store, and the changes waiting to be
  stored. No I/O, bounded, deterministic in tests.
* `ExitReasonStore` is the async half: reads the store once at start, writes the queued changes, and keeps
  the store small (a cap and an age limit; the oldest go first).

Storage (below `trader-<ID>:dashboard:exit_reasons`; the trader id already separates the demo dashboard
from the mainnet one, as it does for the paper journal):

* `trader-<ID>:dashboard:exit_reasons`        hash: row id -> JSON `{"r": reason, "t": time the row closed}`
* `trader-<ID>:dashboard:exit_reasons:index`  sorted set: row id, scored by the time the row closed

Nothing else is ever written, and no key or stream of the node, the API or the paper journal is touched.
Rules: a stored reason only fills a row that has NONE; whatever the dashboard derives itself from live
events always wins (and replaces the stored one); a malformed stored value is ignored; a store that cannot
be reached costs a counted error and a retry, never a failure or a wait longer than `STORE_TIMEOUT_S`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Mapping
from typing import Any

from .safe import contains_lone_surrogate, finite_float

LOG = logging.getLogger("dashboard.exit_reasons")

NAMESPACE = "dashboard:exit_reasons"
MAX_STORED = (
    2000  # reasons kept in the store (twice the rows the history holds); the oldest go first
)
MAX_AGE_S = 30 * 86400.0  # a reason of a row that closed longer ago than this is dropped
MAX_PENDING = 1000  # changes waiting for the store while it is unreachable (the oldest go, counted)
MAX_REASON_CHARS = 120  # the same bound the earlier-sessions rows use
MAX_ID_CHARS = 400
STORE_TIMEOUT_S = 3.0  # one store step (load, write or trim) never takes longer than this
FLUSH_BATCH = 200  # changes written in one step
LOAD_CHUNK = 500
TRIM_INTERVAL_S = 600.0
TRIM_BATCH = 500


def clean_reason(value: Any) -> str | None:
    """
    A reason fit to be stored or restored: text, not empty, at most `MAX_REASON_CHARS`, no lone surrogate.
    """
    if not isinstance(value, str) or contains_lone_surrogate(value):
        return None
    text = value.strip()
    return text if 0 < len(text) <= MAX_REASON_CHARS else None


class ExitReasonBook:
    """
    The exit reasons the dashboard remembers across a restart, in memory. Disabled by default.
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        max_stored: int = MAX_STORED,
        max_pending: int = MAX_PENDING,
    ) -> None:
        self.enabled = enabled
        self.max_stored = max_stored
        self.max_pending = max_pending
        self.loaded = False
        # row id -> reason, read from the store, waiting for the row (never more than `max_stored`)
        self.stored: dict[str, str] = {}
        # ids of held rows whose reason came from the store and was not yet confirmed or replaced by a
        # reason derived live; the live pairing never clears such a reason, it only replaces it
        self.restored: set[str] = set()
        # row id -> (reason or None to forget it, time the row closed): changes not yet stored
        self.pending: dict[str, tuple[str | None, float]] = {}
        self.written = 0
        self.errors = 0
        self.ignored = 0  # stored values that were malformed, too old, or beyond the cap
        self.dropped = 0  # changes dropped because the store stayed unreachable

    def note(self, row_id: str, reason: str | None, closed_at: Any) -> None:
        """
        A row's reason was set (or cleared) by the live pairing: queue it for the store.
        """
        if not self.enabled or not isinstance(row_id, str) or not 0 < len(row_id) <= MAX_ID_CHARS:
            return
        stamp = finite_float(closed_at)
        if stamp is None:
            return
        if reason is not None:
            reason = clean_reason(reason)
            if reason is None:
                return
        self.pending.pop(row_id, None)  # the newest change of a row goes last
        self.pending[row_id] = (reason, stamp)
        while len(self.pending) > self.max_pending:
            del self.pending[next(iter(self.pending))]
            self.dropped += 1

    def take(self, count: int = FLUSH_BATCH) -> dict[str, tuple[str | None, float]]:
        """
        Remove and return up to `count` queued changes (oldest first).
        """
        out: dict[str, tuple[str | None, float]] = {}
        while self.pending and len(out) < count:
            row_id = next(iter(self.pending))
            out[row_id] = self.pending.pop(row_id)
        return out

    def requeue(self, items: Mapping[str, tuple[str | None, float]]) -> None:
        """
        Put back changes that could not be stored; a newer change of the same row stays.
        """
        for row_id, item in items.items():
            if row_id not in self.pending:
                self.pending[row_id] = item
        while len(self.pending) > self.max_pending:
            del self.pending[next(iter(self.pending))]
            self.dropped += 1

    def stats(self) -> dict[str, int]:
        return {
            "stored": len(self.stored),
            "restored": len(self.restored),
            "pending": len(self.pending),
            "written": self.written,
            "errors": self.errors,
            "ignored": self.ignored,
            "dropped": self.dropped,
        }


def parse_entry(row_id: Any, raw: Any, now: float, max_age_s: float) -> tuple[str, float] | None:
    """
    `(reason, closed_at)` of one stored value, or None when it is malformed or too old.
    """
    if not isinstance(row_id, str) or not 0 < len(row_id) <= MAX_ID_CHARS:
        return None
    if contains_lone_surrogate(row_id) or not isinstance(raw, str):
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    reason = clean_reason(doc.get("r"))
    closed = finite_float(doc.get("t"))
    if reason is None or closed is None or not math.isfinite(closed):
        return None
    if now - closed > max_age_s:
        return None
    return reason, closed


class ExitReasonStore:
    """
    Redis side: reads the stored reasons, writes the queued changes, keeps the store small. Uses the
    connection the dashboard already has and writes only to its own two keys.
    """

    def __init__(
        self,
        trader_key: str,
        *,
        max_stored: int = MAX_STORED,
        max_age_s: float = MAX_AGE_S,
    ) -> None:
        self.hash_key = f"{trader_key}:{NAMESPACE}"
        self.index_key = f"{self.hash_key}:index"
        self.max_stored = max_stored
        self.max_age_s = max_age_s
        self._next_trim = float("-inf")

    async def load(self, client: Any, now: float) -> tuple[dict[str, str], int]:
        """
        The newest stored reasons (`row id -> reason`, at most `max_stored`) and how many stored values were
        malformed or too old. Redis errors propagate to the caller.
        """
        ids = [
            i
            for i in await client.zrange(self.index_key, -self.max_stored, -1)
            if isinstance(i, str)
        ]
        out: dict[str, str] = {}
        ignored = 0
        for start in range(0, len(ids), LOAD_CHUNK):
            chunk = ids[start : start + LOAD_CHUNK]
            for row_id, raw in zip(chunk, await client.hmget(self.hash_key, chunk), strict=True):
                parsed = parse_entry(row_id, raw, now, self.max_age_s)
                if parsed is None:
                    ignored += 1
                else:
                    out[row_id] = parsed[0]
        return out, ignored

    async def write(self, client: Any, items: Mapping[str, tuple[str | None, float]]) -> None:
        """
        Store the changes in one transaction.
        """
        if not items:
            return
        pipe = client.pipeline(transaction=True)
        for row_id, (reason, closed_at) in items.items():
            if reason is None:
                pipe.hdel(self.hash_key, row_id)
                pipe.zrem(self.index_key, row_id)
            else:
                doc = json.dumps({"r": reason, "t": closed_at}, separators=(",", ":"))
                pipe.hset(self.hash_key, row_id, doc)
                pipe.zadd(self.index_key, {row_id: closed_at})
        await pipe.execute()

    async def trim(self, client: Any, now: float) -> int:
        """
        Remove the reasons of rows that closed longer ago than the age limit, then the oldest ones past the
        cap (at most `TRIM_BATCH` of each per call). Returns how many went.
        """
        gone = list(
            await client.zrangebyscore(self.index_key, "-inf", now - self.max_age_s, 0, TRIM_BATCH)
        )
        count = int(await client.zcard(self.index_key)) - len(gone)
        if count > self.max_stored:
            extra = count - self.max_stored
            gone += list(await client.zrange(self.index_key, len(gone), len(gone) + extra - 1))
            gone = gone[: TRIM_BATCH * 2]
        if gone:
            pipe = client.pipeline(transaction=True)
            pipe.zrem(self.index_key, *gone)
            pipe.hdel(self.hash_key, *gone)
            await pipe.execute()
        return len(gone)

    async def tick(
        self, client: Any, book: ExitReasonBook, now: float, monotonic: float
    ) -> dict[str, str] | None:
        """
        One bounded round of store work (`STORE_TIMEOUT_S` at most). Until the store was read once, a round
        reads it and returns the stored reasons for the caller to hand to
        `DashboardState.restore_exit_reasons` (which sets `book.loaded`); afterwards a round writes what is
        queued and trims now and then, and returns None. A failure is counted and the work is retried at
        the next call; it never raises (except cancellation).
        """
        if not book.enabled:
            return None
        taken: dict[str, tuple[str | None, float]] = {}
        try:
            async with asyncio.timeout(STORE_TIMEOUT_S):
                if not book.loaded:
                    entries, ignored = await self.load(client, now)
                    book.ignored += ignored
                    return entries
                taken = book.take()
                await self.write(client, taken)
                book.written += len(taken)
                if monotonic >= self._next_trim:
                    await self.trim(client, now)
                    self._next_trim = monotonic + TRIM_INTERVAL_S
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            book.errors += 1
            book.requeue(taken)
            if book.errors <= 3 or book.errors % 100 == 0:
                LOG.warning(
                    "Exit reason storage failed (will retry; %d so far): %s: %s",
                    book.errors,
                    type(exc).__name__,
                    exc,
                )
        return None
