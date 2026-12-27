"""
Patch 5.3 test helper: a deterministic STUB of the Kronos forecaster for the backtest tests.

`forecast(window, horizon, samples)` is a pure function of the candles it is given (a straight-line
extrapolation of the last eight closes, widened a little for the high / low); `table(...)` builds the
job's `forecasts` table from bars the way `platform_api/forecast_prep.py` does: it uses the SAME schedule
function (`kronos_table.schedule`: the first bar with a full window of consecutive bars, then the aligned
bars that have one) and a window that ENDS at that bar. `run_first` is the index of the run's first bar;
bars before it are history. No model, no network.
"""

from __future__ import annotations

from typing import Any

from platform_worker import kronos_table

BAR_NS = 60_000_000_000


def rows_of(bars: list[Any]) -> list[tuple[int, float, float, float, float, float]]:
    """
    `(open_ns, o, h, l, c, v)` rows of nautilus bars (the bar's `ts_event` is its close).
    """
    return [
        (
            int(b.ts_event) - BAR_NS,
            float(b.open),
            float(b.high),
            float(b.low),
            float(b.close),
            float(b.volume),
        )
        for b in bars
    ]


def forecast(
    window: list[tuple[int, float, float, float, float, float]], horizon: int, samples: int
) -> tuple[float, float, float, float, float | None]:
    """
    `(base, close, high, low, spread)` from the candles of the window only.
    """
    closes = [r[4] for r in window]
    base = closes[-1]
    slope = (closes[-1] - closes[-9]) / 8.0
    close = max(1.0, base + slope * horizon)
    high = max(base, close) * 1.0008
    low = min(base, close) * 0.9992
    spread = None if samples == 1 else round(base * 0.0006, 4)
    return base, round(close, 4), round(high, 4), round(low, 4), spread


def table(
    rows: list[tuple[int, float, float, float, float, float]],
    blocks: dict[int, dict[str, int]],
    *,
    bar_ns: int = BAR_NS,
    run_first: int = 0,
) -> dict[str, Any]:
    """
    The `forecasts` table for `blocks` (`index -> {lookback, horizon, samples, every}`).
    """
    open_times = [r[0] for r in rows[run_first:]]
    index_of = {t: run_first + k for k, t in enumerate(open_times)}
    nodes: dict[str, list[list[Any]]] = {}
    for index, spec in blocks.items():
        out = []

        def full_window(t: int, lookback: int = spec["lookback"]) -> bool:
            n = index_of[t]
            window = rows[n - lookback + 1 : n + 1] if n + 1 >= lookback else []
            return len(window) == lookback and all(
                b[0] - a[0] == bar_ns for a, b in zip(window, window[1:], strict=False)
            )

        made, _skipped = kronos_table.schedule(open_times, bar_ns, spec["every"], full_window)
        for t in made:
            n = index_of[t]
            window = rows[n - spec["lookback"] + 1 : n + 1]
            base, close, high, low, spread = forecast(window, spec["horizon"], spec["samples"])
            out.append([t, base, close, high, low, spread])
        nodes[str(index)] = out
    return {
        "version": kronos_table.VERSION,
        "every": {str(i): s["every"] for i, s in blocks.items()},
        "nodes": nodes,
    }
