"""
Patch D45b: the backtest path of a strategy with supplementary coins (Market bars blocks).

A compile's `info["feeds"]` lists the other coins (instrument, product, base series, history). This module
holds the API's rules for them, used by `POST /api/backtests`, the pre-flight, the coverage check:

* `job_feeds`        what the job carries for the sandbox (from the compile, never from the request);
* `override_problem` the instrument override of a backtest applies to the TRADED coin only;
* `bars_problem`     the same size limits the sandbox applies (`platform_worker.feed_history`), before a job exists;
* `data_problems`    a backtest is refused when a feed's base series is absent for the period or missing at the
                     start (its history); holes INSIDE the period are not a refusal (below);
* `kronos_rows`      the Kronos rows of the compile with the base series each feed block rebuilds candles from.

The gap rule (the same as the traded coin's): the backtest runs on the bars that exist. A hole inside the period
is reported by the coverage check (and filled by its download) but never refuses the run; at runtime a missing
feed bar behaves like a late bar (the traded coin's bar waits up to `FEED_SYNC_WAIT_NS`, then is evaluated with the
coin's previous values: deterministic, counted in the result). What IS refused is what would make the first
evaluations blind: no bar at all for the period, or fewer history bars before the start than the strategy needs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from platform_worker import feed_history

from . import coverage, gaps
from .compiler.registry import bar_type_for, interval_seconds

CODE_DATA = "feed_data_missing"
CODE_OVERRIDE = "feed_instrument_conflict"
CODE_BARS = "feeds_too_many_bars"
CODE_EDGES = "feed_series_edges"
DOWNLOAD_HINT = "press Run backtest on the Backtest page: it downloads what is missing first"


def feeds_of(info: dict[str, Any] | None) -> list[dict[str, Any]]:
    return list((info or {}).get("feeds") or [])


def coin_of(instrument_id: str) -> str:
    return str(instrument_id).split("-")[0]


def product_of(instrument_id: str) -> str:
    return str(instrument_id).split("-")[-1].split(".")[0]


def block_name(feed: dict[str, Any]) -> str:
    return f"{coin_of(feed['instrument_id'])} (Market bars block '{feed['node_id']}')"


def job_feeds(info: dict[str, Any] | None) -> list[dict[str, Any]]:
    """
    What the job carries: the instrument and base series of every Market bars block (the sandbox checks it
    against the strategy module, which is the authority).
    """
    return [
        {
            "index": int(f["index"]),
            "node_id": str(f["node_id"]),
            "instrument_id": str(f["instrument_id"]),
            "bar_type": str(f["bar_type"]),
            "base_interval": str(f["base_interval"]),
            "history_bars": int(f["history_bars"]),
        }
        for f in feeds_of(info)
    ]


def kronos_rows(info: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """
    `info["kronos"]` with, on the rows of a block on another coin, the base series (and its bar length)
    the block's missing candles are rebuilt from. Rows of the traded coin are returned as they are.
    """
    rows = (info or {}).get("kronos") or None
    if not rows:
        return None
    by_index = {int(f["index"]): f for f in feeds_of(info)}
    out = []
    for row in rows:
        feed = by_index.get(int(row.get("feed") or 0))
        if feed is None:
            out.append(row)
        else:
            out.append({**row, "src_bar_type": feed["bar_type"], "src_ns": int(feed["base_ns"])})
    return out


def override_problem(info: dict[str, Any] | None, instrument_id: str | None) -> str | None:
    """
    The instrument override of a backtest is the TRADED coin: it may not be one of
    the strategy's other coins, nor of another product type than they are.
    """
    feeds = feeds_of(info)
    if not feeds or not instrument_id:
        return None
    for f in feeds:
        if instrument_id == f["instrument_id"]:
            return (
                f"{coin_of(instrument_id)} is also read by the strategy's Market bars block "
                f"'{f['node_id']}': the traded coin must differ from its other coins; choose another "
                "instrument or change that block"
            )
    products = {f["product"] for f in feeds}
    if product_of(instrument_id) not in products or len(products) > 1:
        return (
            f"the traded coin {instrument_id} must be the same product type as the strategy's other coins "
            f"({', '.join(sorted(products))}); choose a {sorted(products)[0]} instrument"
        )
    return None


def bars_problem(
    info: dict[str, Any] | None, interval: str, start_ms: int, end_ms: int
) -> dict[str, Any] | None:
    """
    The sandbox's size limits, before a job exists: an upper bound from the period (`end` may be in the
    future: the caller clips it). None when the run fits.
    """
    feeds = feeds_of(info)
    if not feeds or end_ms <= start_ms:
        return None
    main_ms = interval_seconds(interval) * 1000
    main = (end_ms - start_ms) // main_ms + 1
    counts = {}
    total = main
    for f in feeds:
        base_ms = int(f["base_ns"]) // 1_000_000
        # the sandbox counts from its own cut (the history before the first main bar: at the earliest
        # `start - main bar length`, as the coverage check) to the last close, so this is never below its count
        cut = (start_ms - main_ms) // base_ms * base_ms
        n = (end_ms - cut) // base_ms + 1 + int(f["history_bars"]) + coverage.FEED_HISTORY_MARGIN
        counts[f["instrument_id"]] = n
        total += n
        if n > feed_history.MAX_FEED_BARS:
            return {
                "message": (
                    f"{block_name(f)} would need about {n:,} {f['base_interval']} bars for this period; "
                    f"one series is limited to {feed_history.MAX_FEED_BARS:,}: use a shorter period or a "
                    "longer interval"
                ),
                "bars": total,
                "limit": feed_history.MAX_TOTAL_BARS,
            }
    if total > feed_history.MAX_TOTAL_BARS:
        return {
            "message": (
                f"this period needs about {total:,} bars over the traded coin ({main:,}) and its other "
                f"coins ({', '.join(f'{coin_of(k)} {v:,}' for k, v in counts.items())}); the limit is "
                f"{feed_history.MAX_TOTAL_BARS:,} ({feed_history.cap_hint(1 + len(feeds))}): use a "
                "shorter period or longer intervals"
            ),
            "bars": total,
            "limit": feed_history.MAX_TOTAL_BARS,
        }
    return None


def first_main_open(
    catalog_dir: Any, instrument_id: str, interval: str, start_ms: int, end_ms: int | None = None
) -> int:
    """
    The open (ms) of the first main bar the sandbox will load: the first stored close at or after `start`
    minus the bar length (the sandbox's `feeds_plan(first_open)` reference), however far after the start it is
    (Patch D45d: there is no horizon any more; the catalog is asked in jumping, doubling windows, see
    `gaps.first_stored_close`). Without any stored close at or after the start, the earliest possible,
    `start - bar length` (the sandbox then has no main bar either and says so itself). `end_ms` (the period's end)
    limits the search: a first close after it is not a main bar of this run.
    """
    main_ms = interval_seconds(interval) * 1000
    try:
        close = gaps.first_stored_close(
            Path(catalog_dir),
            bar_type_for(instrument_id, interval),
            start_ms * 1_000_000,
            1000 * main_ms * 1_000_000,
            None if end_ms is None else end_ms * 1_000_000,
        )
    except Exception:
        close = None
    return (close // 1_000_000 - main_ms) if close is not None else start_ms - main_ms


def data_problems(
    catalog_dir: Any,
    info: dict[str, Any],
    start_ms: int,
    end_ms: int,
    now_ms: int,
    instrument_id: str | None = None,
    interval: str | None = None,
    delisted: set[str] | None = None,
) -> list[dict[str, Any]]:
    """
    The Market bars blocks whose base series cannot serve a backtest of `[start_ms, end_ms)` (blocking: call
    from a thread). Per feed one entry (`reason` "instrument" / "absent" / "range" / "history") with the
    missing ranges, or nothing when it can. A hole inside the period is not a problem (module text). The
    history window is the sandbox's: it ends at the last base-bar boundary at or before the open of the
    FIRST MAIN BAR (read from the catalog; `instrument_id` / `interval` are the traded coin and its bar
    length, default the compile's).
    """
    out: list[dict[str, Any]] = []
    end_ms = min(end_ms, now_ms)
    first_open = first_main_open(
        catalog_dir,
        instrument_id or info["instrument_id"],
        interval or info["interval"],
        start_ms,
        end_ms,
    )
    for req in coverage.feed_requirements(info, start_ms, end_ms):
        feed = next(f for f in feeds_of(info) if int(f["index"]) == req.slot)
        step_secs = interval_seconds(req.interval)
        step_ms = step_secs * 1000
        cut = first_open // step_ms * step_ms
        hist_start = cut - (req.need + coverage.FEED_HISTORY_MARGIN) * step_ms
        run_start = start_ms // step_ms * step_ms
        bar_type = bar_type_for(req.instrument_id, req.interval)
        history, instrument = gaps.plan_gaps(
            catalog_dir, bar_type, req.instrument_id, step_secs, hist_start, cut - 1, now_ms
        )
        run, _ = gaps.plan_gaps(
            catalog_dir, bar_type, req.instrument_id, step_secs, run_start, end_ms - 1, now_ms
        )
        who = block_name(feed)
        reason = message = None
        missing: list[dict[str, Any]] = []
        if instrument is None:
            reason = "instrument"
            message = (
                f"{who}: instrument {req.instrument_id} is not in the data catalog; {DOWNLOAD_HINT}"
            )
            missing = gaps.describe_ranges(run.missing, step_ms)
        elif run.expected_bars and not run.existing_bars:
            reason = "absent" if not history.existing_bars else "range"
            message = (
                f"{who}: no {req.interval} bars in the catalog for the requested period "
                f"({coverage.iso(run_start)} to {coverage.iso(end_ms)}); {DOWNLOAD_HINT}"
            )
            missing = gaps.describe_ranges(run.missing, step_ms)
        elif history.existing_bars < req.need:
            reason = "history"
            message = (
                f"{who} has {history.existing_bars} of the {req.need} {req.interval} bars of history the "
                f"strategy needs before the start ({coverage.iso(hist_start)} to {coverage.iso(cut)}); "
                f"{DOWNLOAD_HINT}"
            )
            missing = gaps.describe_ranges(history.missing, step_ms)
        if reason and req.instrument_id in (delisted or ()):
            # nothing can be downloaded for it: a press of Run backtest would never help
            coin = coin_of(req.instrument_id)
            if reason == "history":
                message = (
                    f"{who}: Bybit no longer lists {coin} and only a part of its history is stored: "
                    "choose another coin in the block or a later start"
                )
            elif reason == "range":  # candles before the period, none in it
                message = (
                    f"{who}: Bybit no longer lists {coin} and its stored candles end before this period: "
                    "choose another coin in the block or an earlier period"
                )
            else:
                message = (
                    f"{who}: Bybit no longer lists {coin} and its history is not stored: "
                    "choose another coin in the block"
                )
        if reason:
            out.append(
                {
                    "feed": req.slot,
                    "node_id": req.node_id,
                    "instrument_id": req.instrument_id,
                    "bar_type": bar_type,
                    "reason": reason,
                    "message": message,
                    "needed": req.need,
                    "present": history.existing_bars,
                    "missing": missing,
                }
            )
    return out


def edge_warnings(
    catalog_dir: Any, info: dict[str, Any], start_ms: int, end_ms: int, now_ms: int
) -> list[dict[str, Any]]:
    """
    Pre-flight warnings for a feed whose stored series starts AFTER the start of the period or stops BEFORE
    its end (blocking: call from a thread). That is not an isolated hole: the run is evaluated on absent or
    frozen values of that coin there (the result counts it and warns), so it is said before the run.
    """
    out: list[dict[str, Any]] = []
    end_ms = min(end_ms, now_ms)
    for feed in feeds_of(info):
        step_ms = int(feed["base_ns"]) // 1_000_000
        first_close = (
            start_ms + step_ms - 1
        ) // step_ms * step_ms + step_ms  # first close after the start
        last_close = end_ms // step_ms * step_ms
        if last_close < first_close:
            continue
        try:
            closes, _ = gaps.read_catalog_state(
                Path(catalog_dir),
                feed["bar_type"],
                feed["instrument_id"],
                first_close * 1_000_000,
                last_close * 1_000_000,
            )
        except Exception:
            continue
        if not closes:
            continue  # nothing at all: the refusal (`feed_data_missing`) says so
        first, last = min(closes) // 1_000_000, max(closes) // 1_000_000
        before, after = (first - first_close) // step_ms, (last_close - last) // step_ms
        who = block_name(feed)
        if before > 0:
            out.append(
                {
                    "severity": "warning",
                    "code": CODE_EDGES,
                    "feed": int(feed["index"]),
                    "message": (
                        f"{who}: its {feed['base_interval']} series starts {before} bar(s) after the start "
                        f"of the period ({coverage.iso(first - step_ms)}): until then the strategy runs "
                        "without that coin's values"
                    ),
                }
            )
        if after > 0:
            out.append(
                {
                    "severity": "warning",
                    "code": CODE_EDGES,
                    "feed": int(feed["index"]),
                    "message": (
                        f"{who}: its {feed['base_interval']} series stops {after} bar(s) before the end "
                        f"of the period ({coverage.iso(last)}): from then on the strategy runs on that "
                        "coin's last values"
                    ),
                }
            )
    return out


def data_refusal(problems: list[dict[str, Any]]) -> dict[str, Any]:
    """
    The body of the 409 `feed_data_missing` (naming every coin and its missing range).
    """
    text = "; ".join(p["message"] for p in problems)
    return {"error": CODE_DATA, "message": text, "feeds": problems}
