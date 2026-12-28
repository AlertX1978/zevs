"""
Patch 2.4d-2: the pre-period of a multi-timeframe backtest.

A compiled multi-timeframe strategy (`native_plan` / `native_set`, see `compiler/codegen.py`) can be
warmed from the NATIVE klines of every longer timeframe instead of from hours of aggregated base bars.
The runner asks the strategy what it needs (`native_plan(first bar's open)`), this module reads it from
the catalog and hands it over:

* per longer timeframe: its own klines (`...-1-HOUR-LAST-EXTERNAL`) ending at the last bar boundary at
  or before the backtest's first bar, as many as its indicators need (the longest contiguous run);
* the base series' bars BEFORE the first bar of the period (from the earliest of those boundaries, and
  at least the base series' own warm-up), which warm the base blocks and let each longer timeframe's
  first built bar continue its native series on a bucket boundary.

The history is warm-up only: nothing trades in it, and the reported period, bars, equity and trades
are those of the requested range. Everything is all-or-nothing: when any piece is missing (no series,
a hole, base bars missing between a boundary and the start) nothing is handed over, the strategy warms
up on the first bars of the period exactly as in Patch 2.4d-1, and the reason goes into the result
(`meta.native_warmup`) as a warning.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

NS = 1_000_000_000
INTERVAL_NAMES = {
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

Loader = Callable[[dict[str, Any], int], tuple[dict[str, Any] | None, str]]
Rows = list[tuple[int, float, float, float, float, float]]  # (close_ns, o, h, l, c, v)


def longest_run(rows: Rows, cut: int, size: int, count: int) -> Rows:
    """
    The longest run of klines of `size` that ends exactly at `cut` (a bar close), with no hole, at
    most `count` long. Rows off the grid or after the cut are ignored.
    """
    by_close = {r[0]: r for r in rows if r[0] % size == 0 and r[0] <= cut}
    run: Rows = []
    close = cut
    while close in by_close and len(run) < count:
        run.append(by_close[close])
        close -= size
    run.reverse()
    return run


def build_payload(
    plan: dict[str, Any],
    first_open_ns: int,
    base_rows: Callable[[int, int], list[Any]],
    slot_rows: Callable[[int, int, int], Rows],
) -> tuple[dict[str, Any] | None, str]:
    """
    Assemble the payload for `plan` from two readers (pure; the catalog readers are below):

    * `base_rows(a, b)` -> the base Bars with a close in `[a, b]`, oldest first;
    * `slot_rows(size_ns, a, b)` -> `(close, o, h, l, c, v)` rows of the timeframe with a close in `[a, b]`.

    Returns `(payload, message)`; the payload is None (with the reason) when anything is missing.
    """
    base_ns = int(plan["base_ns"])
    slots: dict[int, dict[str, Any]] = {}
    notes = []
    for s in plan["slots"]:
        slot, size, need, count, cut = (
            int(s["slot"]),
            int(s["step_ns"]),
            int(s["need"]),
            int(s["bars"]),
            int(s["cut_ns"]),
        )
        rows = slot_rows(size, cut - count * size + size, cut)
        run = longest_run(rows, cut, size, count)
        name = INTERVAL_NAMES.get(size // NS, f"{size // NS}s")
        if len(run) < need:
            return None, (
                f"{name}: {len(run)} contiguous klines up to {cut // NS} (epoch s), {need} needed; "
                "download them (Run backtest on the Backtest page does it, as the coverage check does)"
            )
        slots[slot] = {"cut_ns": cut, "bars": run}
        notes.append(f"{name} x{len(run)}")
    from_ns = min(min(int(s["cut_ns"]) for s in plan["slots"]), first_open_ns)
    from_ns = min(from_ns, first_open_ns - (int(plan["base_bars"]) + 2) * base_ns)
    base = base_rows(from_ns, first_open_ns)
    # every base bar from the earliest cut-over to the first bar of the period must exist: a longer
    # bar built from fewer base bars than a real one is never produced
    first_cut = min(int(s["cut_ns"]) for s in plan["slots"])
    have = {int(b.ts_event) for b in base}
    missing = [t for t in range(first_cut + base_ns, first_open_ns + 1, base_ns) if t not in have]
    if missing:
        return None, (
            f"base bars missing between {first_cut // NS} and {first_open_ns // NS} (epoch s): "
            f"{len(missing)} bars; download them"
        )
    return {"slots": slots, "base": base}, f"{', '.join(notes)} + {len(base)} base bars"


def catalog_loader(catalog_path: str, instrument_id: str, bar_type: str) -> Loader:
    """
    A loader that reads the pre-period from the Parquet catalog (read-only, shared lock).
    """

    def load(plan: dict[str, Any], first_open_ns: int) -> tuple[dict[str, Any] | None, str]:
        from nautilus_trader.model import NautilusDataType
        from nautilus_trader.persistence import ParquetDataCatalog

        from .runner import _shared_catalog_lock, as_external

        catalog = ParquetDataCatalog(catalog_path)

        def query(series: str, a: int, b: int) -> list[Any]:
            if a > b:
                return []
            return catalog.query(NautilusDataType.Bar, identifiers=[series], start=a, end=b)

        def base_rows(a: int, b: int) -> list[Any]:
            found = sorted(query(bar_type, a, b), key=lambda x: x.ts_event)
            return as_external(found)[0] if found else []

        def slot_rows(size: int, a: int, b: int) -> Rows:
            name = INTERVAL_NAMES.get(size // NS)
            if name is None:
                return []
            series = f"{instrument_id}-{name}-LAST-EXTERNAL"
            return [
                (
                    int(x.ts_event),
                    float(x.open),
                    float(x.high),
                    float(x.low),
                    float(x.close),
                    float(x.volume),
                )
                for x in sorted(query(series, a, b), key=lambda x: x.ts_event)
            ]

        with _shared_catalog_lock(catalog_path):
            return build_payload(plan, first_open_ns, base_rows, slot_rows)

    return load


def attach(
    strategy: Any,
    first_bar: Any,
    bar_seconds: int,
    loader: Loader | None,
) -> dict[str, Any] | None:
    """
    Hand the pre-period to a strategy that wants one. Returns None when the strategy has no native
    warm-up (single timeframe, volume blocks, custom code) or no loader exists; otherwise a summary
    `{"used": bool, "message": str}` for the result.
    """
    plan_fn = getattr(strategy, "native_plan", None)
    set_fn = getattr(strategy, "native_set", None)
    if not callable(plan_fn) or not callable(set_fn) or loader is None:
        return None
    first_open = int(first_bar.ts_event) - bar_seconds * NS
    try:
        plan = plan_fn(first_open)
        payload, message = loader(plan, first_open)
    except Exception as exc:  # never fail a run because the pre-period could not be read
        payload, message = None, f"could not be read: {type(exc).__name__}: {exc}"[:300]
    if payload is None:
        return {"used": False, "message": message}
    set_fn(payload)
    return {"used": True, "message": message}


def warnings_for(info: dict[str, Any] | None) -> list[dict[str, str]]:
    """
    The result warning for a native warm-up that could not be used (nothing when it was used).
    """
    if not info or info.get("used"):
        return []
    return [
        {
            "severity": "warning",
            "code": "native_warmup_unavailable",
            "message": (
                "Higher-timeframe klines were not available before the start, so the indicators of "
                "the longer timeframes warmed up on the first bars of the period instead (trading "
                f"starts later): {info.get('message', '')}"
            ),
        }
    ]
