"""
Patch D66: the funding rate history a Realistic backtest needs.

Bybit perpetuals pay or receive funding at each funding time (`GET /v5/market/funding/history`, public, no key). The
history of a coin is kept in the API's own database (`funding_rates`, with the time ranges that were fetched in
`funding_coverage`), so only what is missing is fetched. Nothing here touches the data catalog.

* The request carries BOTH `startTime` and `endTime` (Bybit answers an error to `startTime` alone), `limit` 200, and
  returns the newest rows first; the loop pages backwards (`endTime` = oldest time of the page - 1 ms) until it passes
  `startTime`.
* The interval between two funding times is NOT assumed: coins differ (8 h, 4 h, 1 h) and a coin can change it. It is
  read from the time stamps of the rows. A hole is a gap between two rows that is more than 1.5 times the usual
  interval around it; a hole at the edge of the period is a missing row at the start or end.
* Funding is a small cost. Whatever goes wrong (Bybit cannot be reached, a hole, a page limit) is returned as
  `uncovered` ranges: the job still runs, and its result says that funding is not counted there. Nothing here raises
  into the caller.
"""

from __future__ import annotations

import asyncio
import logging
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from .db import Database
from .downloader import DownloadError, _get_json

LOG = logging.getLogger("funding")

PATH = "/v5/market/funding/history"
PAGE_LIMIT = 200  # rows a call returns at most
MAX_PAGES = 100  # pages one range may take (20,000 rows: 270 days of 1-hour funding are 6,480)
MAX_ROWS = PAGE_LIMIT * MAX_PAGES
PAUSE_S = 0.12
RETRIES = (
    3  # a backtest waits for this: a few seconds of retrying, not the minute a download may take
)
HOUR_MS = 3_600_000
# funding times before the period are needed to see the interval and the first hole: the longest interval is 8 h
PAD_MS = 12 * HOUR_MS
HOLE_FACTOR = 1.5  # a gap of more than this many usual intervals has a missing row
EDGE_SLACK_MS = 10 * 60_000  # the newest funding time may be published a little late
CATEGORY = {
    "LINEAR": "linear"
}  # inverse contracts are not funded in a backtest (their balance is in the coin)

Cancelled = Callable[[], bool]


@dataclass
class Funding:
    """
    What a backtest gets: the rows of its period `(time ms, rate)`, the ranges it has no data for, and what went
    wrong (None when nothing did).
    """

    rows: list[tuple[int, float]] = field(default_factory=list)
    uncovered: list[tuple[int, int]] = field(default_factory=list)
    covered: tuple[int, int] | None = None
    error: str | None = None
    fetched_rows: int = 0
    fetched_ranges: int = 0

    def job_doc(self) -> dict[str, Any]:
        """
        The `funding` object of the job file (the worker reads it; see `platform_worker/funding.py`).
        """
        doc: dict[str, Any] = {
            "on": True,
            "rows": [[t, r] for t, r in self.rows],
            "uncovered": [[a, b] for a, b in self.uncovered],
        }
        if self.covered is not None:
            doc["covered"] = [self.covered[0], self.covered[1]]
        return doc

    def summary(self) -> dict[str, Any]:
        """
        What is kept with the stored job parameters (no rows).
        """
        return {
            "rows": len(self.rows),
            "uncovered": [[a, b] for a, b in self.uncovered[:20]],
            "uncovered_ranges": len(self.uncovered),
            "error": self.error,
            "fetched_rows": self.fetched_rows,
            "fetched_ranges": self.fetched_ranges,
        }


def merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """
    Sorted, overlapping or touching ranges joined.
    """
    out: list[tuple[int, int]] = []
    for a, b in sorted(ranges):
        if out and a <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def missing_in(covered: list[tuple[int, int]], start: int, end: int) -> list[tuple[int, int]]:
    """
    The parts of `[start, end]` that no range of `covered` covers.
    """
    out: list[tuple[int, int]] = []
    cursor = start
    for a, b in merge_ranges(covered):
        if b < cursor:
            continue
        if a > end:
            break
        if a > cursor:
            out.append((cursor, a - 1))
        cursor = max(cursor, b + 1)
        if cursor > end:
            break
    if cursor <= end:
        out.append((cursor, end))
    return out


def usual_interval(times: list[int], i: int) -> int:
    """
    The usual gap around the gap `times[i] -> times[i + 1]`: the median of up to five gaps on each side.
    """
    gaps = [times[k + 1] - times[k] for k in range(max(0, i - 5), min(len(times) - 1, i + 6))]
    return int(statistics.median(gaps)) if gaps else 0


def tail_interval(times: list[int]) -> int:
    """
    The usual interval at the end of the rows (12 h when there is only one row).
    """
    return usual_interval(times, len(times) - 2) if len(times) >= 2 else PAD_MS


def find_holes(times: list[int], start: int, end: int, pad_start: int) -> list[tuple[int, int]]:
    """
    The ranges of `[start, end]` in which a funding row is missing, from the sorted `times` of the rows of
    `[pad_start, end]`.

    * Between two rows: a gap of more than `HOLE_FACTOR` usual intervals (the usual interval is the median of the gaps
      around it, so a coin that changed its interval is not a hole).
    * At the head: the first row is more than the longest interval (12 h) after `pad_start`.
    * At the tail: a row is DUE when `end >= newest + one usual interval`; a due row that is absent (not yet published,
      or not fetched) is a hole `[newest + interval, end]`. No slack hides a due row.
    * No row at all: the whole range.
    """
    if not times:
        return [(start, end)]
    holes: list[tuple[int, int]] = []
    if times[0] - pad_start > PAD_MS + EDGE_SLACK_MS:
        holes.append((max(start, pad_start), times[0] - 1))
    for i in range(len(times) - 1):
        gap = times[i + 1] - times[i]
        usual = usual_interval(times, i)
        if usual and gap > HOLE_FACTOR * usual:
            holes.append((times[i] + usual, times[i + 1] - usual))
    usual = tail_interval(times)
    if end >= times[-1] + usual:
        holes.append((times[-1] + usual, end))
    clipped = [(max(a, start), min(b, end)) for a, b in holes if b >= start and a <= end]
    return merge_ranges([(a, b) for a, b in clipped if a <= b])


async def fetch_history(
    client: httpx.AsyncClient,
    category: str,
    symbol: str,
    start_ms: int,
    end_ms: int,
    cancelled: Cancelled,
    max_pages: int = MAX_PAGES,
) -> tuple[list[tuple[int, str]], int | None]:
    """
    The funding rows with `start_ms <= time <= end_ms`, oldest first, de-duplicated, as `(time ms, rate text)`. The
    second value is the oldest time covered CONTIGUOUSLY from `end_ms` down when the page limit stopped the loop
    before `start_ms` was reached (the range below it is missing), else None.
    """
    rows: dict[int, str] = {}
    cursor_end = end_ms
    pages = 0
    while True:
        if cancelled():
            raise DownloadError("cancelled")
        data = await _get_json(
            client,
            PATH,
            {
                "category": category,
                "symbol": symbol,
                "startTime": start_ms,
                "endTime": cursor_end,
                "limit": PAGE_LIMIT,
            },
            retries=RETRIES,
            sleep_after_last=False,
        )
        batch = data["result"].get("list") or []
        pages += 1
        if not batch:
            break
        times = []
        for row in batch:
            t = int(row["fundingRateTimestamp"])
            times.append(t)
            if start_ms <= t <= end_ms:
                rows[t] = str(row["fundingRate"])
        oldest = min(times)
        if len(batch) < PAGE_LIMIT or oldest <= start_ms:
            break
        if pages >= max_pages:
            return [(t, rows[t]) for t in sorted(rows)], oldest
        cursor_end = oldest - 1
        await asyncio.sleep(PAUSE_S)
    return [(t, rows[t]) for t in sorted(rows)], None


class FundingService:
    """
    The stored funding history and what a backtest asks of it.
    """

    def __init__(self, db: Database, client: httpx.AsyncClient) -> None:
        self.db = db
        self.client = client

    # ---- the stored history ----------------------------------------------------------------------
    def covered(self, symbol: str) -> list[tuple[int, int]]:
        rows = self.db.all(
            "SELECT from_ms, to_ms FROM funding_coverage WHERE symbol=? ORDER BY from_ms", (symbol,)
        )
        return merge_ranges([(r["from_ms"], r["to_ms"]) for r in rows])

    def _add_coverage(self, symbol: str, start: int, end: int) -> None:
        with self.db.transaction():
            merged = merge_ranges([*self.covered(symbol), (start, end)])
            self.db.execute("DELETE FROM funding_coverage WHERE symbol=?", (symbol,))
            for a, b in merged:
                self.db.execute(
                    "INSERT INTO funding_coverage (symbol, from_ms, to_ms) VALUES (?,?,?)",
                    (symbol, a, b),
                )

    def _store(self, symbol: str, rows: list[tuple[int, str]]) -> None:
        with self.db.transaction():
            for t, rate in rows:
                self.db.execute(
                    "INSERT OR REPLACE INTO funding_rates (symbol, ts_ms, rate) VALUES (?,?,?)",
                    (symbol, t, rate),
                )

    def stored(self, symbol: str, start: int, end: int) -> list[tuple[int, float]]:
        rows = self.db.all(
            "SELECT ts_ms, rate FROM funding_rates WHERE symbol=? AND ts_ms>=? AND ts_ms<=? ORDER BY ts_ms",
            (symbol, start, end),
        )
        out: list[tuple[int, float]] = []
        for r in rows:
            try:
                out.append((int(r["ts_ms"]), float(r["rate"])))
            except (TypeError, ValueError):
                continue
        return out

    # ---- what a backtest asks ---------------------------------------------------------------------
    async def ensure(
        self,
        symbol: str,
        product: str,
        start_ms: int,
        end_ms: int,
        now_ms: int,
        cancelled: Cancelled = lambda: False,
    ) -> Funding:
        """
        The funding rows for the period `[start_ms, end_ms]` (never past now). Fetches only the ranges the database
        has not fetched before; never raises (a failure is `error` and an `uncovered` range).
        """
        end = min(end_ms, now_ms)
        out = Funding()
        if end <= start_ms:
            return out
        category = CATEGORY.get(product)
        if category is None:
            out.error = f"funding is not counted for {product.lower()} contracts"
            out.uncovered = [(start_ms, end)]
            return out
        pad = start_ms - PAD_MS
        try:
            todo = missing_in(await asyncio.to_thread(self.covered, symbol), pad, end)
            for a, b in todo:
                rows, short_of = await fetch_history(self.client, category, symbol, a, b, cancelled)
                await asyncio.to_thread(self._store, symbol, rows)
                lo = short_of if short_of is not None else a
                # A row Bybit has not published yet must not be marked as fetched: far enough in the past every row
                # of the range is there; near now, coverage stops at the newest row received (the newest row is
                # published by definition), so the next job asks for the tail again
                if b <= now_ms - PAD_MS:
                    hi = b
                else:
                    newest = rows[-1][0] if rows else lo - 1
                    hi = min(b, newest)
                if hi >= lo:
                    await asyncio.to_thread(self._add_coverage, symbol, lo, hi)
                out.fetched_rows += len(rows)
                out.fetched_ranges += 1
                if short_of is not None:
                    out.error = (
                        f"the funding history is longer than {MAX_ROWS} rows; the part before "
                        f"{short_of} ms was not fetched"
                    )
        except asyncio.CancelledError:
            raise
        except (DownloadError, httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            out.error = f"could not fetch the funding history from Bybit ({_why(exc)})"
            LOG.warning("funding history fetch failed: %s", out.error)
        except Exception as exc:  # funding is a small cost: it never fails a job
            out.error = f"could not fetch the funding history ({type(exc).__name__})"
            LOG.exception("funding history fetch failed")
        try:
            return await asyncio.to_thread(self._answer, symbol, start_ms, end, pad, out)
        except Exception as exc:
            out.error = out.error or f"could not read the funding history ({type(exc).__name__})"
            out.uncovered = [(start_ms, end)]
            out.rows = []
            return out

    def _answer(self, symbol: str, start: int, end: int, pad: int, out: Funding) -> Funding:
        have = self.covered(symbol)
        unfetched = missing_in(have, pad, end)
        rows = self.stored(symbol, pad, end)
        times = [t for t, _ in rows]
        holes = find_holes(times, start, end, pad)
        # what could not be fetched counts only inside the period itself
        unfetched_in = [(max(a, start), b) for a, b in unfetched if b >= start]
        if times:
            # the part after the newest row counts only from the first funding time that is DUE in it (newest + one
            # interval): before that no row is missing; from there on a row that is absent (not published yet, or its
            # fetch failed) is not counted. The coverage stops at the newest row, so the next job asks again.
            due = times[-1] + tail_interval(times)
            unfetched_in = [(max(a, due) if a > times[-1] else a, b) for a, b in unfetched_in]
        out.uncovered = merge_ranges([*holes, *[(a, b) for a, b in unfetched_in if a <= b]])
        out.rows = [(t, r) for t, r in rows if t >= start]
        if not out.uncovered:
            out.covered = (start, end)
        return out


def _why(exc: Exception) -> str:
    text = str(exc) or type(exc).__name__
    return text[:160]
