"""
Gap planning for catalog downloads (Patch D1): find which bars of a requested period are missing.

Bars are keyed by their OPEN time, aligned to the interval on the UTC epoch grid (Bybit klines of
1/3/5/15/30-minute, 1/2/4/6/12-hour and 1-day all start on multiples of the interval). The catalog
stores `ts_event = ts_init = open + interval`, so the open time of a stored bar is `ts_event -
interval`. A bar is "expected" for a request when its open time lies in `[start_ms, end_ms]` (the
same inclusive window `fetch_klines` asks Bybit for) and it has already closed (`open + interval <=
now`). Missing bars are the expected ones that the catalog lacks - at either edge of the existing
coverage or as internal holes - grouped into contiguous ranges. Exchange gaps (periods Bybit has no
candles for) are not remembered anywhere: they simply stay "missing" and are re-requested.

Reads use `catalog_ops.read_lock`; nothing here writes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .catalog_ops import interval_seconds, parse_bar_type, read_lock

READ_BARS = 50_000  # stored candles are read in slices of this many candle steps
MAX_LISTED_RANGES = 100  # ranges listed in a job result (counts always cover all of them)


@dataclass(frozen=True)
class MissingRange:
    """
    A contiguous run of missing bars, as open times (inclusive) in epoch milliseconds.
    """

    first_open_ms: int
    last_open_ms: int
    bars: int


@dataclass(frozen=True)
class GapPlan:
    expected_bars: int
    existing_bars: int
    missing: tuple[MissingRange, ...]

    @property
    def missing_bars(self) -> int:
        return sum(r.bars for r in self.missing)


def expected_window(
    start_ms: int,
    end_ms: int,
    step_ms: int,
    now_ms: int,
) -> tuple[int, int] | None:
    """
    First and last expected bar index (`open_ms // step_ms`), or None when the period has no bar.
    """
    first = -(-start_ms // step_ms)  # ceil: first aligned open >= start
    last = end_ms // step_ms  # floor: last aligned open <= end
    last = min(last, (now_ms - step_ms) // step_ms)  # only bars that have closed
    return (first, last) if first <= last else None


def plan_from_indices(first: int, last: int, present: list[int], step_ms: int) -> GapPlan:
    """
    Pure gap detection. `present` are the bar indices found in the catalog (any order, may repeat,
    may lie outside `[first, last]`).
    """
    inside = sorted({i for i in present if first <= i <= last})
    missing: list[MissingRange] = []
    cursor = first
    for idx in inside:
        if idx > cursor:
            missing.append(_range(cursor, idx - 1, step_ms))
        cursor = idx + 1
    if cursor <= last:
        missing.append(_range(cursor, last, step_ms))
    return GapPlan(last - first + 1, len(inside), tuple(missing))


def _range(first_idx: int, last_idx: int, step_ms: int) -> MissingRange:
    return MissingRange(first_idx * step_ms, last_idx * step_ms, last_idx - first_idx + 1)


def ranges_from_indices(indices: list[int], step_ms: int) -> tuple[MissingRange, ...]:
    """
    Group sorted-or-not bar indices into contiguous ranges.
    """
    out: list[MissingRange] = []
    start: int | None = None
    prev = 0
    for idx in sorted(set(indices)):
        if start is not None and idx == prev + 1:
            prev = idx
            continue
        if start is not None:
            out.append(_range(start, prev, step_ms))
        start = prev = idx
    if start is not None:
        out.append(_range(start, prev, step_ms))
    return tuple(out)


def read_catalog_state(
    catalog_path: Path,
    bar_type: str,
    instrument_id: str,
    first_close_ns: int,
    last_close_ns: int,
) -> tuple[list[int], Any | None]:
    """
    Close timestamps (ns) of the stored bars of `bar_type` within `[first_close, last_close]` and
    the catalog's own instrument definition (latest version) or None. Blocking; read-only; run in
    a worker thread. Never creates the catalog directory.
    """
    from nautilus_trader.model import NautilusDataType
    from nautilus_trader.persistence import ParquetDataCatalog

    path = Path(catalog_path)
    if not path.is_dir():
        return [], None
    with read_lock(path):
        catalog = ParquetDataCatalog(str(path))
        instruments = list(catalog.instruments(instrument_ids=[instrument_id]))
        instrument = max(instruments, key=lambda i: int(i.ts_init)) if instruments else None
        intervals = catalog.get_intervals(NautilusDataType.Bar, bar_type)
        chunk = interval_seconds(parse_bar_type(bar_type)["interval"]) * 1_000_000_000 * READ_BARS
        closes: list[int] = []
        start = first_close_ns
        while start <= last_close_ns:
            end = min(start + chunk - 1, last_close_ns)
            # files that do not overlap the slice cannot contain bars of it: skip the (slow) query
            if any(iv[1] >= start and iv[0] <= end for iv in intervals):
                bars = catalog.query(
                    NautilusDataType.Bar, identifiers=[bar_type], start=start, end=end
                )
                closes.extend(int(b.ts_event) for b in bars)
                del bars
            start = end + 1
        return closes, instrument


def first_stored_close(
    catalog_path: Path,
    bar_type: str,
    first_close_ns: int,
    window_ns: int,
    last_close_ns: int | None = None,
) -> int | None:
    """
    Patch D45d: the earliest stored close (ns) of `bar_type` at or after `first_close_ns`, however far after it
    (None when the series has none). Blocking; read-only; run in a worker thread; never creates the catalog
    directory. It asks the catalog in windows that jump to the next stored file when the series is empty
    there and double (up to 64 times the first window) when a window found nothing, so a series that starts years
    later costs a few queries, not a read of everything between. `last_close_ns` ends the search: a close after
    the period the caller asks about is of no use (the sandbox has no main bar there either), None is returned.
    """
    from nautilus_trader.model import NautilusDataType
    from nautilus_trader.persistence import ParquetDataCatalog

    path = Path(catalog_path)
    if not path.is_dir():
        return None
    with read_lock(path):
        catalog = ParquetDataCatalog(str(path))
        intervals = sorted(catalog.get_intervals(NautilusDataType.Bar, bar_type))
        start, window = first_close_ns, max(1, window_ns)
        biggest = window * 64
        while True:
            ahead = [iv for iv in intervals if iv[1] >= start]
            if not ahead:
                return None
            start = max(start, ahead[0][0])
            if last_close_ns is not None and start > last_close_ns:
                return None
            end = start + window
            if last_close_ns is not None:
                end = min(end, last_close_ns)
            bars = catalog.query(NautilusDataType.Bar, identifiers=[bar_type], start=start, end=end)
            closes = [int(b.ts_event) for b in bars]
            if closes:
                return min(closes)
            start, window = end + 1, min(window * 2, biggest)


def plan_gaps(
    catalog_path: Path,
    bar_type: str,
    instrument_id: str,
    step_secs: int,
    start_ms: int,
    end_ms: int,
    now_ms: int,
) -> tuple[GapPlan, Any | None]:
    """
    Compare the requested period with the catalog (blocking). Returns the plan and the catalog's
    instrument definition (None when the catalog has none).
    """
    step_ms = step_secs * 1000
    window = expected_window(start_ms, end_ms, step_ms, now_ms)
    if window is None:
        _, instrument = read_catalog_state(catalog_path, bar_type, instrument_id, 0, 0)
        return GapPlan(0, 0, ()), instrument
    first, last = window
    step_ns = step_ms * 1_000_000
    closes, instrument = read_catalog_state(
        catalog_path,
        bar_type,
        instrument_id,
        (first + 1) * step_ns,
        (last + 1) * step_ns,
    )
    # only closes on the interval grid count as bars of this series
    present = [c // step_ns - 1 for c in closes if c % step_ns == 0]
    return plan_from_indices(first, last, present, step_ms), instrument


def iso_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def describe_ranges(ranges: tuple[MissingRange, ...], step_ms: int) -> list[dict[str, Any]]:
    """
    JSON form of ranges: first/last bar open time and, as `end`, the close of the last bar.
    """
    return [
        {"start": iso_ms(r.first_open_ms), "end": iso_ms(r.last_open_ms + step_ms), "bars": r.bars}
        for r in ranges[:MAX_LISTED_RANGES]
    ]


def summarize_symbol(symbol: str, res: dict[str, Any]) -> str:
    """
    One human line for a per-symbol result (used in the job message).
    """
    if res.get("no_closed_bars"):
        return f"{symbol}: no completed bar in the period yet"
    if res.get("already_complete"):
        return f"{symbol}: already complete - nothing to download"
    text = f"{symbol}: +{res.get('bars_added', 0)} bars ({res.get('bars_fetched', 0)} fetched"
    if "missing_ranges_found" in res:
        text += f", {res['missing_ranges_found']} missing ranges"
    text += ")"
    if res.get("still_missing_bars"):
        text += (
            f"; {res['still_missing_bars']} bars still missing: "
            "Bybit returned no data for these ranges"
        )
    return text


__all__ = [
    "MAX_LISTED_RANGES",
    "GapPlan",
    "MissingRange",
    "describe_ranges",
    "expected_window",
    "plan_from_indices",
    "plan_gaps",
    "ranges_from_indices",
    "summarize_symbol",
]
