"""
Public Bybit kline downloader (no API key) into the Nautilus ParquetDataCatalog.

* `GET /v5/market/kline` is paginated backwards (newest first, 1000 rows per call) with a polite
  request rate and retries/backoff on 429, 5xx, transport errors and Bybit rate-limit codes.
* The instrument definition is built by NautilusTrader's own Bybit HTTP client (`instruments-info`
  parsed by the same code the live node uses), so backtest and live instruments are identical.
* Only completed candles are stored. Bars use `ts_event = ts_init = open + interval` (close time),
  exactly like the live adapter (`bars_timestamp_on_close=true`), so downloaded and recorded bars
  merge seamlessly.
* Patch D64: the same download can fetch the 1-minute MARK price candles (`price_type` "MARK", Bybit
  `GET /v5/market/mark-price-kline`): rows of five fields, no volume (stored with volume 0), the same
  close-time stamps, merge and hole handling. They are the mark price of a Realistic backtest.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from .catalog_ops import (
    NS_PER_SEC,
    consolidate_series,
    ensure_instrument,
    merge_bars,
    open_catalog,
    restore_recoveries,
    write_lock,
)
from .compiler.registry import INTERVAL_SECONDS, INTERVALS
from .gaps import (
    GapPlan,
    MissingRange,
    describe_ranges,
    iso_ms,
    plan_gaps,
    ranges_from_indices,
)

KLINE_LIMIT = 1000
LOG = logging.getLogger("downloader")
CATEGORY = {"SPOT": "spot", "LINEAR": "linear", "INVERSE": "inverse"}
SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,20}$")
MAX_BARS_PER_SYMBOL = 2_000_000
REQUEST_PAUSE_SECS = 0.12
RATE_LIMIT_CODES = {10006, 10018, 10016}
# Patch D64: the candle series the downloader can fetch, and the one-minute interval of the mark price candles
PRICE_TYPES = ("LAST", "MARK")
MARK_INTERVAL = "1-MINUTE"
KLINE_PATH = {"LAST": "/v5/market/kline", "MARK": "/v5/market/mark-price-kline"}

ProgressFn = Callable[[float, str], None]


class DownloadError(RuntimeError):
    """
    A failure the user can act on (bad symbol, exchange refused, ...).
    """


@dataclass(frozen=True)
class DownloadRequest:
    symbols: tuple[str, ...]
    product: str
    interval: str
    start_ms: int
    end_ms: int
    full_refresh: bool = False  # True: re-fetch the whole period (old behaviour), not just gaps
    price_type: str = (
        "LAST"  # Patch D64: "MARK" = the mark price candles (1-minute, linear / inverse only)
    )


def parse_request(body: dict[str, Any], now_ms: int | None = None) -> DownloadRequest:
    """
    Validate a download request body; raises `DownloadError` with a user-facing message.
    """
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    product = str(body.get("product", "LINEAR")).upper()
    if product not in CATEGORY:
        raise DownloadError(f"product must be one of {', '.join(CATEGORY)}")
    interval = str(body.get("interval", "1-MINUTE")).upper()
    if interval not in INTERVALS:
        raise DownloadError(f"interval must be one of {', '.join(INTERVALS)}")
    price_type = str(body.get("price_type") or "LAST").upper()
    if price_type not in PRICE_TYPES:
        raise DownloadError(f"price_type must be one of {', '.join(PRICE_TYPES)}")
    if price_type == "MARK" and (interval != MARK_INTERVAL or product not in ("LINEAR", "INVERSE")):
        raise DownloadError("mark price candles are 1-MINUTE and exist for LINEAR and INVERSE only")
    raw_symbols = body.get("symbols")
    if raw_symbols is None and body.get("symbol"):
        raw_symbols = [body["symbol"]]
    if not isinstance(raw_symbols, list) or not 1 <= len(raw_symbols) <= 10:
        raise DownloadError("symbols must be a list of 1-10 symbols, e.g. ['BTCUSDT']")
    symbols: list[str] = []
    for raw in raw_symbols:
        sym = str(raw).upper().strip()
        if not SYMBOL_RE.fullmatch(sym):
            raise DownloadError(f"invalid symbol {raw!r} (letters/digits only, e.g. BTCUSDT)")
        if sym not in symbols:
            symbols.append(sym)

    def parse_time(name: str) -> int:
        value = body.get(name)
        if value is None:
            raise DownloadError(f"{name} is required (ISO-8601, e.g. 2026-10-01T00:00:00Z)")
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            raise DownloadError(f"{name} is not an ISO-8601 timestamp: {value!r}") from None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.timestamp() * 1000)

    full_refresh = body.get("full_refresh", False)
    if full_refresh is None:
        full_refresh = False
    if not isinstance(full_refresh, bool):
        raise DownloadError("full_refresh must be true or false")
    start_ms, end_ms = parse_time("start"), parse_time("end")
    end_ms = min(end_ms, now_ms)
    if start_ms >= end_ms:
        raise DownloadError("start must be before end (and in the past)")
    est = (end_ms - start_ms) // (INTERVAL_SECONDS[interval] * 1000)
    if est > MAX_BARS_PER_SYMBOL:
        raise DownloadError(
            f"range too large: ~{est} bars per symbol (limit {MAX_BARS_PER_SYMBOL}); split it",
        )
    return DownloadRequest(
        tuple(symbols), product, interval, start_ms, end_ms, full_refresh, price_type
    )


async def _get_json(
    client: httpx.AsyncClient,
    path: str,
    params: dict[str, Any],
    retries: int = 6,
    sleep_after_last: bool = True,
) -> dict[str, Any]:
    """
    GET a Bybit JSON answer with retries/backoff. `sleep_after_last=False` (opt-in, Patch D22) makes the
    final attempt raise at once instead of first sleeping the back-off / Retry-After (interactive callers).
    """
    delay = 1.0
    last_error = "unknown error"
    for attempt in range(retries + 1):
        pause = sleep_after_last or attempt < retries
        try:
            response = await client.get(path, params=params)
        except httpx.TransportError as exc:
            last_error = f"network error: {type(exc).__name__}"
            if pause:
                await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
            continue
        if response.status_code in (403, 429) or response.status_code >= 500:
            last_error = f"HTTP {response.status_code}"
            wait = float(response.headers.get("Retry-After", delay) or delay)
            if pause:
                await asyncio.sleep(min(max(wait, delay), 60))
            delay = min(delay * 2, 30)
            continue
        if response.status_code != 200:
            raise DownloadError(f"Bybit returned HTTP {response.status_code} for {path}")
        data = response.json()
        code = data.get("retCode")
        if code == 0:
            return data
        if code in RATE_LIMIT_CODES:
            last_error = f"rate limited ({code})"
            if pause:
                await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
            continue
        raise DownloadError(f"Bybit error {code}: {data.get('retMsg')}")
    raise DownloadError(f"Bybit request kept failing ({last_error})")


async def fetch_klines(
    client: httpx.AsyncClient,
    product: str,
    symbol: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    on_page: Callable[[int], None],
    cancelled: Callable[[], bool],
    price_type: str = "LAST",
) -> list[list[str]]:
    """
    Download all klines with `start <= startTime <= end`, de-duplicated, oldest first. Patch D64: `price_type`
    "MARK" reads the mark price candles (five fields a row, no volume).
    """
    interval_code = INTERVALS[interval][2]
    rows: dict[int, list[str]] = {}
    cursor_end = end_ms
    while True:
        if cancelled():
            raise DownloadError("cancelled")
        data = await _get_json(
            client,
            KLINE_PATH[price_type],
            {
                "category": CATEGORY[product],
                "symbol": symbol,
                "interval": interval_code,
                "start": start_ms,
                "end": cursor_end,
                "limit": KLINE_LIMIT,
            },
        )
        batch = data["result"].get("list") or []
        if not batch:
            break
        for row in batch:
            rows[int(row[0])] = row
        oldest = min(int(r[0]) for r in batch)
        on_page(oldest)
        if len(batch) < KLINE_LIMIT or oldest <= start_ms:
            break
        cursor_end = oldest - 1
        await asyncio.sleep(REQUEST_PAUSE_SECS)
    return [rows[k] for k in sorted(rows)]


async def fetch_instrument(product: str, symbol: str) -> Any:
    """
    Build the Nautilus instrument from Bybit instruments-info via NautilusTrader's own client.
    """
    from nautilus_trader.adapters.bybit import BybitHttpClient, BybitProductType

    product_type = getattr(BybitProductType, product)
    client = BybitHttpClient()
    try:
        instruments = await client.request_instruments(product_type, symbol=symbol)
    except Exception as exc:
        raise DownloadError(f"could not load {symbol} {product} from Bybit: {exc}") from None
    if not instruments:
        raise DownloadError(f"Bybit has no {product} instrument {symbol}")
    return instruments[0]


def rows_to_bars(
    rows: list[list[str]],
    instrument: Any,
    bar_type: Any,
    interval: str,
    now_ns: int,
    price_type: str = "LAST",
) -> list[Any]:
    """
    Convert kline rows to Nautilus bars, dropping unfinished candles and malformed rows. Patch D64: a MARK row has
    five fields (no volume): the bar gets volume 0.
    """
    from nautilus_trader.model import Bar, Price, Quantity

    step_ns = INTERVAL_SECONDS[interval] * NS_PER_SEC
    pp, sp = instrument.price_precision, instrument.size_precision
    bars: list[Any] = []
    for row in rows:
        close_ns = int(row[0]) * 1_000_000 + step_ns
        if close_ns > now_ns:
            continue  # still forming
        try:
            o, h, low, c = (Price.from_str(f"{Decimal(row[i]):.{pp}f}") for i in (1, 2, 3, 4))
            vol = Quantity.from_str(f"{Decimal(row[5] if price_type != 'MARK' else '0'):.{sp}f}")
            bars.append(Bar(bar_type, o, h, low, c, vol, close_ns, close_ns))
        except (ValueError, ArithmeticError, OverflowError):
            continue
    return bars


def write_symbol(
    catalog_path: Path,
    instrument: Any,
    bar_type_str: str,
    bars: list[Any],
) -> dict[str, Any]:
    """
    Persist the instrument and merge the bars (blocking; run in a worker thread).

    Patch D71: under the write lock the series is first checked (a damaged file is moved to
    `.broken`, an interrupted rewrite is finished or undone); every new file is forced to disk; the
    consolidation keeps a recovery copy of the series until the combined file is complete on disk.
    """
    from nautilus_trader.model import NautilusDataType

    with write_lock(catalog_path):
        catalog = open_catalog(catalog_path)
        restore_recoveries(catalog_path, catalog, bar_type_str)
        wrote_instrument = ensure_instrument(catalog, instrument, catalog_path)
        added = merge_bars(catalog_path, catalog, bar_type_str, bars)
        files = catalog.list_parquet_files(NautilusDataType.Bar, bar_type_str)
        if len(files) > 8:
            consolidate_series(catalog_path, catalog, bar_type_str)
    return {"instrument_written": wrote_instrument, "bars_added": added}


async def run_download(
    request: DownloadRequest,
    catalog_path: Path,
    base_url: str,
    progress: ProgressFn,
    cancelled: Callable[[], bool],
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """
    Execute a download request; returns per-symbol results.
    """
    own_client = client is None
    http = client or httpx.AsyncClient(
        base_url=base_url,
        timeout=httpx.Timeout(20.0),
        headers={"User-Agent": "zevs-visual-platform/1"},
    )
    results: dict[str, Any] = {}
    total = len(request.symbols)
    try:
        for idx, symbol in enumerate(request.symbols):
            base = idx / total

            def report(frac: float, msg: str, base: float = base) -> None:
                progress(base + frac / total, msg)

            results[symbol] = await _download_symbol(
                request, symbol, catalog_path, http, report, cancelled
            )
            report(1.0, f"{symbol}: done")
    finally:
        if own_client:
            await http.aclose()
    return results


async def _download_symbol(
    request: DownloadRequest,
    symbol: str,
    catalog_path: Path,
    http: httpx.AsyncClient,
    report: ProgressFn,
    cancelled: Callable[[], bool],
) -> dict[str, Any]:
    """
    Plan (what is missing in the catalog), fetch and merge one symbol; returns its result document.

    Default: only the missing ranges are requested from Bybit. `full_refresh`: the whole period is
    requested and merged idempotently (the pre-D1 behaviour); the plan is still computed so the
    summary can report ranges Bybit did not deliver.
    """
    from nautilus_trader.model import BarType

    step_secs = INTERVAL_SECONDS[request.interval]
    step_ms = step_secs * 1000
    step_ns = step_secs * NS_PER_SEC
    instrument_id = f"{symbol}-{request.product}.BYBIT"
    bar_type_str = f"{instrument_id}-{request.interval}-{request.price_type}-EXTERNAL"
    now_ns = time.time_ns()

    report(0.0, f"{symbol}: checking the catalog for missing bars")
    try:
        plan, instrument = await asyncio.to_thread(
            plan_gaps,
            catalog_path,
            bar_type_str,
            instrument_id,
            step_secs,
            request.start_ms,
            request.end_ms,
            now_ns // 1_000_000,
        )
    except Exception:
        if not request.full_refresh:
            raise
        # full_refresh must keep working even if the (new) planner cannot read the catalog
        LOG.warning("gap planning failed; continuing with a full refresh", exc_info=True)
        plan, instrument = GapPlan(0, 0, ()), None
    if request.full_refresh:
        ranges = (
            [MissingRange(request.start_ms, request.end_ms, 0)]
            if request.start_ms <= request.end_ms
            else []
        )
        instrument = None  # refresh the definition from Bybit too
    else:
        ranges = list(plan.missing)

    result: dict[str, Any] = {
        "instrument_id": instrument_id,
        "bar_type": bar_type_str,
        "mode": "full_refresh" if request.full_refresh else "gaps_only",
        "period": {"start": iso_ms(request.start_ms), "end": iso_ms(request.end_ms)},
        "expected_bars": plan.expected_bars,
        "existing_bars": plan.existing_bars,
        "missing_ranges_found": len(plan.missing),
        "missing_bars_found": plan.missing_bars,
        "missing_ranges": describe_ranges(plan.missing, step_ms),
        "ranges_requested": len(ranges),
        "already_complete": False,
        "no_closed_bars": False,
        "bars_fetched": 0,
        "bars_added": 0,
        "instrument_written": False,
        "first": None,
        "last": None,
        "still_missing_ranges": 0,
        "still_missing_bars": 0,
        "still_missing": [],
    }
    if request.price_type != "LAST":
        result["price_type"] = request.price_type  # (a LAST result keeps the shape it always had)
    if not ranges:
        if plan.expected_bars == 0:
            result["no_closed_bars"] = True  # nothing has closed in the period yet
        else:
            result["already_complete"] = True
        return result

    if instrument is None:
        report(0.02, f"{symbol}: loading instrument")
        instrument = await fetch_instrument(request.product, symbol)
    result["instrument_id"] = str(instrument.id)
    bar_type = BarType.from_str(bar_type_str)

    windows = _fetch_windows(ranges, step_ms)
    result["fetch_windows"] = len(windows)
    total_bars = max(1, sum((w[1] - w[0]) // step_ms + 1 for w in windows))
    done_bars = 0
    all_bars: list[Any] = []
    for n, (w_first, w_last) in enumerate(windows):
        if n:
            await asyncio.sleep(REQUEST_PAUSE_SECS)

        def on_page(oldest: int, w_last: int = w_last, done: int = done_bars) -> None:
            part = max(0, (w_last - oldest) // step_ms)
            frac = min(1.0, (done + part) / total_bars)
            report(0.05 + 0.8 * frac, f"{symbol}: downloading klines")

        rows = await fetch_klines(
            http,
            request.product,
            symbol,
            request.interval,
            w_first,
            w_last,
            on_page,
            cancelled,
            request.price_type,
        )
        # a window may span bars that are already stored between nearby holes; they are fetched
        # again but merge_bars skips them, so nothing is ever written twice
        all_bars.extend(
            rows_to_bars(rows, instrument, bar_type, request.interval, now_ns, request.price_type)
        )
        done_bars += (w_last - w_first) // step_ms + 1

    if all_bars:
        report(0.9, f"{symbol}: writing {len(all_bars)} bars to the catalog")
        written = await asyncio.to_thread(
            write_symbol,
            catalog_path,
            instrument,
            bar_type_str,
            all_bars,
        )
    else:  # Bybit had nothing (exchange gap): leave the catalog untouched
        written = {"instrument_written": False, "bars_added": 0}
    fetched = {int(b.ts_event) // step_ns - 1 for b in all_bars}
    still = [
        i
        for r in plan.missing
        for i in range(r.first_open_ms // step_ms, r.last_open_ms // step_ms + 1)
        if i not in fetched
    ]
    still_ranges = ranges_from_indices(still, step_ms)
    ordered = sorted(all_bars, key=lambda b: int(b.ts_event))
    result.update(
        {
            "bars_fetched": len(all_bars),
            "first": _iso_ns(int(ordered[0].ts_event) - step_ns) if ordered else None,
            "last": _iso_ns(int(ordered[-1].ts_event)) if ordered else None,
            "still_missing_ranges": len(still_ranges),
            "still_missing_bars": len(still),
            "still_missing": describe_ranges(still_ranges, step_ms),
            **written,
        },
    )
    return result


def _fetch_windows(ranges: list[MissingRange], step_ms: int) -> list[tuple[int, int]]:
    """
    Merge nearby missing ranges into request windows of at most KLINE_LIMIT bars (one Bybit call
    each). Single ranges larger than the limit stay one window and are paginated by fetch_klines.
    """
    windows: list[tuple[int, int]] = []
    for rng in ranges:
        if windows and (rng.last_open_ms - windows[-1][0]) // step_ms + 1 <= KLINE_LIMIT:
            windows[-1] = (windows[-1][0], rng.last_open_ms)
        else:
            windows.append((rng.first_open_ms, rng.last_open_ms))
    return windows


def _iso_ns(ns: int) -> str:
    return datetime.fromtimestamp(ns / NS_PER_SEC, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


async def list_public_instruments(
    client: httpx.AsyncClient,
    product: str,
) -> list[dict[str, str]]:
    """
    Tradable symbols of a product category from `/v5/market/instruments-info` (paginated).
    """
    out: list[dict[str, str]] = []
    cursor = ""
    for _ in range(20):
        params: dict[str, Any] = {"category": CATEGORY[product], "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        data = await _get_json(client, "/v5/market/instruments-info", params)
        result = data["result"]
        for item in result.get("list", []):
            # dated futures (e.g. BTCUSDT-06NOV26) have hyphenated symbols: not supported
            if item.get("status") == "Trading" and SYMBOL_RE.fullmatch(item["symbol"]):
                out.append(
                    {
                        "symbol": item["symbol"],
                        "base": item.get("baseCoin", ""),
                        "quote": item.get("quoteCoin", ""),
                        "instrument_id": f"{item['symbol']}-{product}.BYBIT",
                    },
                )
        cursor = result.get("nextPageCursor") or ""
        if not cursor:
            break
    return sorted(out, key=lambda x: x["symbol"])
