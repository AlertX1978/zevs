"""
Recent candles from the data catalog for the Monitor charts (Patch 1.1c), read-only.

`GET /api/data/bars` opens a chart with history: the newest candles of one stored series, at most
`MAX_CANDLES` per call and, for second candles, at most `MAX_SECOND_WINDOW_S` (7 days) before the
last stored candle. The 1-second candles are live only (never stored), so they are not served here;
the Monitor takes them from the dashboard.

The catalog is shared with the live recorder, so a read here must never slow it down:

* the shared lock is tried for `LOCK_TIMEOUT` seconds and then the request gives up with
  `BarsBusy` (HTTP 503) instead of reading unlocked or waiting like the backtester does;
* at most `MAX_CONCURRENT` reads run at the same time, further ones give up immediately;
* only a small time window (about `MAX_CANDLES` candles) is queried, never the whole series.

"""

from __future__ import annotations

import contextlib
import fcntl
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

NS_PER_SEC = 1_000_000_000
MAX_CANDLES = 1500
MAX_SECOND_WINDOW_S = 7 * 86_400
LOCK_TIMEOUT = 0.5
MAX_CONCURRENT = 2

# interval -> (seconds, aggregation source the node/recorder stores it under)
HISTORY_SERIES: dict[str, tuple[int, str]] = {
    "5-SECOND": (5, "INTERNAL"),
    "10-SECOND": (10, "INTERNAL"),
    "15-SECOND": (15, "INTERNAL"),
    "30-SECOND": (30, "INTERNAL"),
    "1-MINUTE": (60, "EXTERNAL"),
}
LIVE_ONLY_INTERVAL = "1-SECOND"

_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT)


class BarsBusy(Exception):
    """
    The catalog is being rewritten (or too many reads are running): try again in a moment.
    """


def bar_type_for(instrument_id: str, interval: str) -> str:
    """
    The stored bar type of a chart interval, e.g. `BTCUSDT-LINEAR.BYBIT-5-SECOND-LAST-INTERNAL`.
    """
    seconds_source = HISTORY_SERIES[interval]
    return f"{instrument_id}-{interval}-LAST-{seconds_source[1]}"


def window_seconds(interval: str, limit: int) -> int:
    """
    How far back from the last stored candle one call looks.
    """
    seconds = HISTORY_SERIES[interval][0]
    span = max(1, limit) * seconds
    return min(span, MAX_SECOND_WINDOW_S) if interval.endswith("SECOND") else span


@contextlib.contextmanager
def shared_lock_or_give_up(catalog_path: Path, timeout: float = LOCK_TIMEOUT) -> Iterator[None]:
    """
    Hold the catalog's shared lock, or raise `BarsBusy` when a writer keeps it for `timeout`.

    Like `catalog_ops.read_lock` this works on a read-only mount and without a lock file (then
    there is nothing to wait for); unlike it, running out of time is an error, not a free pass.
    """
    lock_path = catalog_path / ".write.lock"
    try:
        handle = lock_path.open("rb")
    except OSError:
        yield
        return
    with handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise BarsBusy("the catalog is being written; try again in a moment") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(handle, fcntl.LOCK_UN)


@contextlib.contextmanager
def read_slot() -> Iterator[None]:
    """
    One of the `MAX_CONCURRENT` read slots, or `BarsBusy` at once (shared with `read_recent_bars`).
    """
    if not _SLOTS.acquire(blocking=False):
        raise BarsBusy("too many chart history reads are running; try again in a moment")
    try:
        yield
    finally:
        _SLOTS.release()


def _empty(instrument_id: str, interval: str, limit: int, *, found: bool) -> dict[str, Any]:
    return {
        "instrument_id": instrument_id,
        "interval": interval,
        "bar_type": bar_type_for(instrument_id, interval),
        "found": found,
        "limit": limit,
        "count": 0,
        "has_earlier": False,
        "candles": [],
    }


def candle_rows(bars: list[Any], seconds: int, limit: int) -> list[dict[str, Any]]:
    """
    Chart candles of catalog bars: oldest first, unique open times, the newest `limit` of them.

    `t` is the OPEN time in UNIX seconds (the catalog stores the close time in `ts_event`, like
    the backtest result charts), prices and volume are rounded to their own precision.
    """
    rows: list[dict[str, Any]] = []
    for bar in sorted(bars, key=lambda b: int(b.ts_event)):
        t = int(bar.ts_event) // NS_PER_SEC - seconds
        if rows and t <= rows[-1]["t"]:
            continue
        rows.append(
            {
                "t": t,
                "o": round(float(bar.open), bar.open.precision),
                "h": round(float(bar.high), bar.high.precision),
                "l": round(float(bar.low), bar.low.precision),
                "c": round(float(bar.close), bar.close.precision),
                "v": round(float(bar.volume), bar.volume.precision),
            }
        )
    return rows[-limit:]


def read_recent_bars(
    catalog_dir: Path | str,
    instrument_id: str,
    interval: str,
    limit: int = MAX_CANDLES,
    *,
    lock_timeout: float = LOCK_TIMEOUT,
) -> dict[str, Any]:
    """
    Read the newest candles of one stored series (blocking: call it from a worker thread).

    The inputs must already be validated (`interval` in `HISTORY_SERIES`, a well-formed
    instrument id, `1 <= limit <= MAX_CANDLES`). A series that is not in the catalog is an empty
    result with `found: false`, not an error. Raises `BarsBusy` when the catalog is locked by a
    writer for longer than `lock_timeout` or all read slots are taken.
    """
    from nautilus_trader.model import NautilusDataType
    from nautilus_trader.persistence import ParquetDataCatalog

    path = Path(catalog_dir)
    if not path.exists():
        return _empty(instrument_id, interval, limit, found=False)
    if not _SLOTS.acquire(blocking=False):
        raise BarsBusy("too many chart history reads are running; try again in a moment")
    try:
        seconds = HISTORY_SERIES[interval][0]
        bar_type = bar_type_for(instrument_id, interval)
        with shared_lock_or_give_up(path, lock_timeout):
            catalog = ParquetDataCatalog(str(path))
            intervals = list(catalog.get_intervals(NautilusDataType.Bar, bar_type))
            if not intervals:
                return _empty(instrument_id, interval, limit, found=False)
            end_ns = max(int(end) for _, end in intervals)
            # exactly the newest `limit` close times (the start itself would be the one before)
            start_ns = max(0, end_ns - window_seconds(interval, limit) * NS_PER_SEC + 1)
            has_earlier = min(int(begin) for begin, _ in intervals) < start_ns
            bars = catalog.query(
                NautilusDataType.Bar, identifiers=[bar_type], start=start_ns, end=end_ns
            )
    finally:
        _SLOTS.release()
    rows = candle_rows(bars, seconds, limit)
    return {
        **_empty(instrument_id, interval, limit, found=True),
        "count": len(rows),
        "has_earlier": has_earlier,
        "candles": rows,
    }
