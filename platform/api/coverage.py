"""
Patch 2.4d-2: catalog coverage of the series a run needs, and the download of what is missing.

A strategy reads more than its trigger series:

* a BACKTEST needs the base (shortest) interval for the run range, plus, for a multi-timeframe
  strategy warmed from native klines, the base bars just before the start and, for every longer
  timeframe, its own klines for the warm-up window that ends at the last bar boundary at or before
  the start (`info["native_warmup"]`, see `compiler/graph.py`);
* Patch D44: a Kronos block needs `lookback` candles of ITS OWN timeframe before the start (the first
  forecast of the run is made on them). They are part of the check (listed, and downloaded under the
  same automatic-download rule) but never required: a run without them works, the forecasts whose
  window is short are skipped and counted in the pre-flight;
* a LIVE deployment (paper or mainnet) reads the catalog first and Bybit for the rest at start, so
  the series it can use are the native klines of every longer timeframe up to now.

`check` compares those windows with the catalog (`gaps.plan_gaps`, read-only) and lists what is
missing per series with a kline count. `download_bodies` turns the missing series into bodies for the
existing Data download job (`downloader.parse_request`, public Bybit klines only); the downloader itself
fetches only the gaps. Nothing here writes to the catalog.

Auto-download threshold: a run whose missing data is at most `AUTO_DOWNLOAD_MAX_KLINES` klines in total
(more than a year of 1-minute candles) downloads it without asking; anything above is listed, with about how
long it takes, and waits for the user's click. The web client reads both numbers from the response.

`listed` (instrument id -> listing time in ms, from the instrument registry) keeps the windows from reaching
back before a coin existed: Bybit has no candles there, so they are neither counted nor asked for.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import gaps
from .compiler.registry import bar_type_for, interval_seconds, is_second_interval

AUTO_DOWNLOAD_MAX_KLINES = 600_000
KLINES_PER_REQUEST = 1000
JOB_MAX_KLINES = 500_000  # one download job; a longer series is fetched by several
# "about how long" for the question above. Measured on a fake Bybit that answers after 0.2 s: a year of
# 1-minute candles (525,600, 526 requests) takes 188 s, of it about 2 s to store; 86 s with no answer time
SECONDS_PER_REQUEST = 0.36
SECONDS_PER_KLINE = 0.000005
SAFETY_MS = 2000  # the newest kline must have closed this long ago (as the node's live fetch)
PURPOSES = ("backtest", "deploy")
OTHER_COIN_ROLES = ("feed",)  # Patch D45b


@dataclass(frozen=True)
class Requirement:
    """
    One series window: bars whose OPEN lies in `[start_ms, end_ms)` (end = close of the last bar).
    """

    role: str  # "base" | "native" | "kronos" (Patch D44: a Kronos block's history before the start)
    slot: int
    interval: str
    start_ms: int
    end_ms: int
    # Patch D45b: a series of ANOTHER coin ("" = the traded coin), its Market bars block and the base
    # bars the history (`need`) is counted in; role "feed" = a Market bars block's base series
    instrument_id: str = ""
    node_id: str = ""
    need: int = 0


def parse_iso_ms(value: str) -> int:
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def native_slots(info: dict[str, Any]) -> list[dict[str, Any]]:
    """
    The timeframes warmed from native klines (empty: single timeframe, or a graph with volume blocks).
    """
    nw = info.get("native_warmup")
    if not nw or not nw.get("enabled"):
        return []
    return list(nw.get("slots", []))


def requirements(
    info: dict[str, Any],
    purpose: str,
    start_ms: int | None,
    end_ms: int | None,
    now_ms: int,
) -> list[Requirement]:
    """
    The series windows a run of `purpose` needs (pure). `start_ms` / `end_ms` are the backtest range.
    """
    out: list[Requirement] = []
    base = info["interval"]
    base_ms = interval_seconds(base) * 1000
    slots = native_slots(info)
    if purpose == "backtest":
        if start_ms is None or end_ms is None:
            raise ValueError("a backtest needs a start and an end")
        end_ms = min(end_ms, now_ms)
        if start_ms >= end_ms:
            return []
        from_ms = start_ms
        for s in slots:
            step = int(s["seconds"]) * 1000
            cut = start_ms // step * step
            first = cut - int(s["bars"]) * step
            out.append(Requirement("native", int(s["slot"]), s["interval"], first, cut))
            from_ms = min(from_ms, cut)
        if slots:
            from_ms = min(
                from_ms, start_ms - (int(info["native_warmup"]["base_bars"]) + 2) * base_ms
            )
        have = {int(s["slot"]): int(s["bars"]) for s in slots}
        feed_nodes = {int(f["index"]): str(f.get("node_id") or "") for f in info.get("feeds") or []}
        feed_reqs = feed_requirements(info, start_ms, end_ms, base_ms)
        # (a Kronos block on a coin's BASE series is covered by that coin's feed window: its history counts
        # the Kronos window too)
        covered = {(r.instrument_id, r.interval) for r in feed_reqs}
        for row in info.get("kronos") or []:
            # Patch D44: the `lookback` candles a Kronos block needs BEFORE the start, on ITS OWN
            # timeframe (the first forecast of the run is made on them; without them the forecasts
            # whose window is short are skipped). Listed and downloaded like the native klines, never
            # required: a run without them still works (the pre-flight counts what is skipped).
            step = interval_seconds(row.get("interval") or base) * 1000
            cut = start_ms // step * step
            first = cut - int(row["lookback"]) * step
            if row.get("base", True):
                from_ms = min(from_ms, first)
            elif have.get(int(row.get("slot", 0)), 0) < int(row["lookback"]):
                other = str(row["instrument_id"]) if row.get("feed") else ""  # Patch D45b
                if other and (other, row["interval"]) in covered:
                    continue
                out.append(
                    Requirement(
                        "kronos",
                        int(row.get("slot", 1)),
                        row["interval"],
                        first,
                        cut,
                        other,
                        feed_nodes.get(int(row.get("feed") or 0), "") if other else "",
                    )
                )
                have[int(row.get("slot", 0))] = int(row["lookback"])
        if not is_second_interval(base):  # second candles are recorded by the node, not downloaded
            out.insert(0, Requirement("base", 1, base, from_ms // base_ms * base_ms, end_ms))
        out.extend(feed_reqs)
    elif purpose == "deploy":
        ref = now_ms - SAFETY_MS
        for s in slots:
            step = int(s["seconds"]) * 1000
            cut = ref // step * step
            out.append(
                Requirement(
                    "native", int(s["slot"]), s["interval"], cut - int(s["bars"]) * step, cut
                )
            )
    else:
        raise ValueError(f"purpose must be one of {', '.join(PURPOSES)}")
    return out


FEED_HISTORY_MARGIN = 2  # the runtime's `FEED_MARGIN`: bars asked beyond the need


def feed_requirements(
    info: dict[str, Any], start_ms: int, end_ms: int, main_ms: int = 0
) -> list[Requirement]:
    """
    Patch D45b: the base series of every Market bars block (another coin) for a backtest of
    `[start_ms, end_ms)`: from the history the runtime asks before the first bar (`history_bars` + the
    margin) to the end of the range. The sandbox cuts the history at the last base-bar boundary at or before
    the OPEN of the first main bar; that bar closes at or after `start`, so its open is at or after
    `start - main_ms`: the window here starts from that earliest instant (`main_ms` = the main bar length),
    which makes the series a download fetches cover whatever main bar the run really starts on.
    """
    out = []
    for feed in info.get("feeds") or []:
        base_ms = int(feed["base_ns"]) // 1_000_000
        need = int(feed["history_bars"])
        cut = (start_ms - main_ms) // base_ms * base_ms
        out.append(
            Requirement(
                "feed",
                int(feed["index"]),
                feed["base_interval"],
                cut - (need + FEED_HISTORY_MARGIN) * base_ms,
                end_ms,
                str(feed["instrument_id"]),
                str(feed.get("node_id") or ""),
                need,
            )
        )
    return out


def check(
    catalog_dir: Path,
    info: dict[str, Any],
    purpose: str,
    start_ms: int | None,
    end_ms: int | None,
    now_ms: int,
    *,
    listed: dict[str, int] | None = None,
    delisted: set[str] | None = None,
    marks: bool = False,
) -> dict[str, Any]:
    """
    Compare the windows with the catalog (blocking; run in a worker thread). The answer lists every
    series with its missing ranges and a kline count, and says whether the amount is small enough to
    download without asking. `marks`: a Realistic backtest, so the 1-minute mark price candles of the traded
    coin are listed too. The candles of a `delisted` coin are listed but never downloaded; history of another coin
    from before its listing blocks the run (`blocked`, in words for the user).
    """
    instrument_id = info["instrument_id"]
    series: list[dict[str, Any]] = []
    blocked: list[str] = []
    wanted = [(r, "LAST") for r in requirements(info, purpose, start_ms, end_ms, now_ms)]
    if marks and purpose == "backtest" and start_ms is not None and end_ms is not None:
        wanted += [(r, "MARK") for r in mark_requirements(info, start_ms, min(end_ms, now_ms))]
    for req, price_type in wanted:
        step_secs = interval_seconds(req.interval)
        series_instrument = req.instrument_id or instrument_id
        floor = (listed or {}).get(series_instrument)
        if floor:
            floor = floor // (step_secs * 1000) * (step_secs * 1000)
            margin = FEED_HISTORY_MARGIN * step_secs * 1000
            if req.role == "feed" and floor > req.start_ms + margin:
                # (the history before the start is what is missing: the earliest start has all of it after `floor`)
                blocked.append(
                    listing_message(series_instrument, floor, floor + start_ms - req.start_ms)
                )
            if floor >= req.end_ms:
                continue
            req = replace(req, start_ms=max(req.start_ms, floor))
        bar_type = bar_type_for(series_instrument, req.interval)
        if price_type == "MARK":
            bar_type = bar_type.replace("-LAST-", "-MARK-")
        plan, _ = gaps.plan_gaps(
            catalog_dir,
            bar_type,
            series_instrument,
            step_secs,
            req.start_ms,
            req.end_ms - 1,
            now_ms,
        )
        entry = {
            "role": req.role,
            "slot": req.slot,
            "interval": req.interval,
            "bar_type": bar_type,
            "symbol": series_instrument.split("-")[0],
            "start": iso(req.start_ms),
            "end": iso(req.end_ms),
            "expected_bars": plan.expected_bars,
            "existing_bars": plan.existing_bars,
            "missing_bars": plan.missing_bars,
            "missing": gaps.describe_ranges(plan.missing, step_secs * 1000),
        }
        if req.instrument_id:  # Patch D45b: another coin's series, named per coin
            entry["instrument_id"] = req.instrument_id
            entry["node_id"] = req.node_id
            entry["message"] = coin_message(entry, req)
        if price_type == "MARK":
            entry["price_type"] = "MARK"
        if plan.missing:
            step_ms = step_secs * 1000
            # (the listed ranges are cut at 100; these two cover all of them)
            entry["complete_from"] = iso(plan.missing[-1].last_open_ms + step_ms)
            entry["longest_hole"] = max(r.bars for r in plan.missing)
            if delisted and series_instrument in delisted:
                entry["delisted"] = True
        series.append(entry)
    wanted_series = [s for s in series if s["missing_bars"] and not s.get("delisted")]
    total = sum(s["missing_bars"] for s in wanted_series)
    requests = sum(math.ceil(s["missing_bars"] / KLINES_PER_REQUEST) for s in wanted_series)
    gone = sorted({s["symbol"] for s in series if s.get("delisted")})
    feeds = [s for s in series if s["role"] in OTHER_COIN_ROLES or s.get("instrument_id")]
    return {
        "purpose": purpose,
        "instrument_id": instrument_id,
        "applicable": bool(series),
        "native_warmup": bool(native_slots(info)),
        "series": series,
        "missing_total_bars": total,
        "missing_series": len(wanted_series),
        "estimated_requests": requests,
        "auto_download": 0 < total <= AUTO_DOWNLOAD_MAX_KLINES,
        "auto_download_max_klines": AUTO_DOWNLOAD_MAX_KLINES,
        "complete": total == 0,
        # "about how long", only where the question comes
        **(
            {
                "estimated_seconds": math.ceil(
                    requests * SECONDS_PER_REQUEST + total * SECONDS_PER_KLINE
                )
            }
            if total > AUTO_DOWNLOAD_MAX_KLINES
            else {}
        ),
        **({"other_coins": sorted({s["symbol"] for s in feeds})} if feeds else {}),
        **({"delisted": gone} if gone else {}),
        **({"blocked": blocked} if blocked else {}),
    }


def mark_requirements(info: dict[str, Any], start_ms: int, end_ms: int) -> list[Requirement]:
    """
    The mark price candles of a Realistic backtest: the window `backtest_prep` asks for (from the open of the
    bar before the start). Spot has no mark price.
    """
    if info["instrument_id"].split("-")[-1].split(".")[0] not in ("LINEAR", "INVERSE"):
        return []
    first = (start_ms - interval_seconds(info["interval"]) * 1000) // 60_000 * 60_000
    return [Requirement("mark", 0, "1-MINUTE", first, end_ms)] if first < end_ms else []


def coin_message(entry: dict[str, Any], req: Requirement) -> str:
    """
    The per-coin line of the coverage check for a Market bars block's series (Patch D45b).
    """
    where = f"Market bars block '{req.node_id}'" if req.node_id else "a Market bars block"
    what = "candles before the start (its history)" if req.role == "feed" else "candles for Kronos"
    interval = entry["interval"].lower()  # "1-minute candles"
    if not entry["missing_bars"]:
        return f"{entry['symbol']} ({where}): all {interval} candles are in the catalog"
    return (
        f"{entry['symbol']} ({where}): {entry['missing_bars']} of {entry['expected_bars']} "
        f"{interval} candles are missing from the catalog ({what} and the run)"
    )


def listing_message(instrument_id: str, listed_ms: int, earliest_ms: int) -> str:
    def day(ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")

    return (
        f"{instrument_id.split('-')[0]} is listed on Bybit since {day(listed_ms)}: "
        f"choose a start from {day(earliest_ms)}."
    )


def body_instrument(report: dict[str, Any], body: dict[str, Any]) -> str:
    """
    The instrument a download body (`download_bodies`) is for: the traded coin's, or (Patch D45b) another
    coin's of the same product.
    """
    if body["symbols"][0] == report["instrument_id"].split("-")[0]:
        return str(report["instrument_id"])
    venue = report["instrument_id"].split(".")[-1]
    return f"{body['symbols'][0]}-{body['product']}.{venue}"


def download_bodies(report: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Bodies for `POST /api/data/download`, built from a server-side `check` report, never from client-supplied
    windows: from the first to the last missing candle of each series, in pieces of at most `JOB_MAX_KLINES`
    (oldest first). Nothing for a coin Bybit no longer lists. `series` numbers the series with something missing.
    """
    product = report["instrument_id"].split("-")[-1].split(".")[0]
    bodies = []
    number = -1
    for s in report["series"]:
        if not s["missing_bars"]:
            continue
        number += 1
        if s.get("delisted"):
            continue
        step = interval_seconds(s["interval"]) * 1000
        first = parse_iso_ms(s["missing"][0]["start"])
        last = parse_iso_ms(s["complete_from"])  # (the downloader's end is inclusive)
        for begin in range(first, last, JOB_MAX_KLINES * step):
            bodies.append(
                {
                    "series": number,
                    "symbols": [s["symbol"]],
                    "product": product,
                    "interval": s["interval"],
                    "start": iso(begin),
                    "end": iso(
                        last
                        if last - begin <= JOB_MAX_KLINES * step
                        else begin + (JOB_MAX_KLINES - 1) * step
                    ),
                    "full_refresh": False,
                    **({"price_type": s["price_type"]} if s.get("price_type") else {}),
                }
            )
    return bodies
