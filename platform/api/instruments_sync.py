"""
Synchronized Bybit instrument registry (Patch 1.2).

Fills the `instruments` table of the platform database from Bybit's PUBLIC market endpoints (no API
key, nothing signed): `/v5/market/instruments-info` (cursor paging, 1000 per page) and
`/v5/market/tickers` (24 h turnover and last price) for SPOT, LINEAR and INVERSE.

Algorithm
---------
* Per product the whole listing is fetched first (paged, a short pause between pages, the shared
  `downloader._get_json` backs off on HTTP 429/403/5xx and Bybit's rate-limit codes). Only a
  COMPLETE listing is merged (one transaction, `Database.instruments_apply`): new rows are inserted,
  known rows updated, a delisted row that is listed again is revived, and an instrument that is no
  longer listed is MARKED delisted (`delisted = 1`, status `Delisted`), never deleted.
* A product whose fetch fails (or returns nothing) keeps its old rows untouched; the other products
  are still merged and the failure is reported in the sync status. Tickers failing only leaves the
  stored turnover / last price as they were.
* Runs once at start, then every 6 hours (retry after 30 minutes when something failed), and on the
  "Sync now" button (`POST /api/instruments/sync`, at most one sync at a time, 30 s cooldown).

Dated futures with hyphenated symbols (e.g. BTCUSDT-27MAR26) are skipped: the platform's instrument
ids do not support them (the same rule as the Data page always had).

The registry also provides the sizing limits of an instrument that has no catalog data yet
(`spec_from_row`), used by the pre-run checks.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from .db import Database
from .downloader import CATEGORY, SYMBOL_RE, DownloadError, _get_json

LOG = logging.getLogger("instruments_sync")

SYNC_INTERVAL_SECS = 6 * 3600
RETRY_SECS = 30 * 60
COOLDOWN_SECS = 30  # "Sync now" is refused this long after the last sync finished
PAGE_PAUSE_SECS = 0.15  # courtesy pause between pages (Bybit allows far more; we stay polite)
MAX_PAGES = 20
KV_STATUS = "instruments_sync"
KV_FAVORITES = "instrument_favorites"
MAX_FAVORITES = 200
PRODUCTS = tuple(CATEGORY)  # SPOT, LINEAR, INVERSE


DECIMAL_RE = re.compile(r"^\d{1,20}(\.\d{1,20})?$")
STATUS_RE = re.compile(r"^[A-Za-z]{1,20}$")
COIN_RE = re.compile(r"^[A-Z0-9]{1,20}$")
CONTRACT_RE = re.compile(r"^[A-Za-z]{1,30}$")
MASS_DELIST_MIN_KNOWN = 10  # below this many known rows the shrink guard is not applied
MASS_DELIST_KEEP = 0.5  # a listing smaller than this share of the known one is refused


def _text(value: Any) -> str | None:
    """
    A plain decimal string ("0.001") or None: anything else Bybit might send is dropped.
    """
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    text = str(value)
    return text if DECIMAL_RE.fullmatch(text) else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def market_max_qty(row: dict[str, Any] | None) -> float | None:
    """
    Bybit's largest MARKET order of a registry row as a number (Patch D80); None when the row, or the
    figure, is not known (a row synced before D80 has none until the next sync).
    """
    value = _number((row or {}).get("max_mkt_qty"))
    return value if value is not None and value > 0 else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def parse_instrument(product: str, item: dict[str, Any]) -> dict[str, Any] | None:
    """
    One `instruments-info` entry as a registry row; None for symbols the platform does not support.
    """
    if not isinstance(item, dict):
        return None
    symbol = item.get("symbol")
    if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol):
        return None
    lot = _dict(item.get("lotSizeFilter"))
    price = _dict(item.get("priceFilter"))
    leverage = _dict(item.get("leverageFilter"))
    status, base, quote, contract = (
        item.get("status"),
        item.get("baseCoin"),
        item.get("quoteCoin"),
        item.get("contractType"),
    )
    return {
        "instrument_id": f"{symbol}-{product}.BYBIT",
        "symbol": symbol,
        "status": status if isinstance(status, str) and STATUS_RE.fullmatch(status) else "Unknown",
        "base_coin": base if isinstance(base, str) and COIN_RE.fullmatch(base) else "",
        "quote_coin": quote if isinstance(quote, str) and COIN_RE.fullmatch(quote) else "",
        # LinearPerpetual / LinearFutures / InversePerpetual / InverseFutures (none for spot)
        "contract_type": contract
        if isinstance(contract, str) and CONTRACT_RE.fullmatch(contract)
        else None,
        "tick_size": _text(price.get("tickSize")),
        # spot has no qtyStep: the base precision is the size step
        "lot_step": _text(lot.get("qtyStep")) or _text(lot.get("basePrecision")),
        "min_qty": _text(lot.get("minOrderQty")),
        "max_qty": _text(lot.get("maxOrderQty")),
        # Bybit's largest MARKET order (lower than maxOrderQty); spot has none (Patch D80)
        "max_mkt_qty": _text(lot.get("maxMktOrderQty")),
        # linear: minNotionalValue; spot: minOrderAmt
        "min_notional": _number(lot.get("minNotionalValue") or lot.get("minOrderAmt")),
        "max_leverage": _number(leverage.get("maxLeverage")),
        # linear / inverse: when the contract was listed, in ms (spot has none)
        "launch_ms": int(_number(item.get("launchTime")) or 0) or None,
    }


async def fetch_listing(client: httpx.AsyncClient, product: str) -> list[dict[str, Any]]:
    """
    The complete, parsed `instruments-info` listing of a product (all pages).
    """
    rows: dict[str, dict[str, Any]] = {}
    cursor = ""
    for page in range(MAX_PAGES):
        params: dict[str, Any] = {"category": CATEGORY[product], "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        data = await _get_json(client, "/v5/market/instruments-info", params)
        result = data["result"]
        if not isinstance(result, dict) or not isinstance(result.get("list", []), list):
            raise DownloadError("unexpected instruments-info response")
        for item in result.get("list", []):
            row = parse_instrument(product, item)
            if row is not None:
                rows[row["instrument_id"]] = row
        cursor = result.get("nextPageCursor") or ""
        if not cursor:
            return list(rows.values())
        if page + 1 < MAX_PAGES:
            await asyncio.sleep(PAGE_PAUSE_SECS)
    raise DownloadError(f"instruments-info of {product} has more than {MAX_PAGES} pages")


async def fetch_tickers(
    client: httpx.AsyncClient, product: str
) -> dict[str, tuple[float | None, float | None]]:
    """
    `{symbol: (turnover24h, lastPrice)}` of a product (one request returns every symbol).
    """
    data = await _get_json(client, "/v5/market/tickers", {"category": CATEGORY[product]})
    out: dict[str, tuple[float | None, float | None]] = {}
    result = data["result"]
    if not isinstance(result, dict) or not isinstance(result.get("list", []), list):
        raise DownloadError("unexpected tickers response")
    for item in result.get("list", []):
        if not isinstance(item, dict):
            continue
        out[str(item.get("symbol", ""))] = (
            _number(item.get("turnover24h")),
            _number(item.get("lastPrice")),
        )
    return out


class InstrumentRegistry:
    """
    Owns the synchronisation of the `instruments` table and its status document.
    """

    def __init__(self, db: Database, client: httpx.AsyncClient) -> None:
        self.db = db
        self.client = client
        self.running = False
        self._task: asyncio.Task[Any] | None = None

    # ---- status ----------------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        """
        The sync status document plus the row counts.
        """
        stored = self.db.kv_get(KV_STATUS, {}) or {}
        return {
            "running": self.running,
            "last_started": stored.get("last_started"),
            "last_finished": stored.get("last_finished"),
            "last_ok": stored.get("last_ok"),
            "ok": stored.get("ok"),
            "products": stored.get("products", {}),
            "interval_hours": SYNC_INTERVAL_SECS // 3600,
            **self.db.instruments_summary(),
        }

    def cooldown_left(self, now: float | None = None) -> float:
        stored = self.db.kv_get(KV_STATUS, {}) or {}
        finished = stored.get("last_finished")
        if not finished or self.running:
            return 0.0
        return max(0.0, COOLDOWN_SECS - ((time.time() if now is None else now) - finished))

    # ---- one sync --------------------------------------------------------------------------
    async def sync(self) -> dict[str, Any]:
        """
        Synchronise every product now; returns the status document. A sync that is already running
        is not started twice (the running status is returned).
        """
        if self.running:
            return self.status()
        self.running = True
        started = time.time()
        stored = self.db.kv_get(KV_STATUS, {}) or {}
        self.db.kv_set(KV_STATUS, {**stored, "last_started": started})
        products: dict[str, Any] = {}
        try:
            for product in PRODUCTS:
                products[product] = await self._sync_product(product)
        finally:
            # always finalise the status document, even if something unexpected escaped
            self.running = False
            finished = time.time()
            ok = (
                bool(products)
                and len(products) == len(PRODUCTS)
                and all(p["ok"] for p in products.values())
            )
            self.db.kv_set(
                KV_STATUS,
                {
                    "last_started": started,
                    "last_finished": finished,
                    "last_ok": finished if ok else stored.get("last_ok"),
                    "ok": ok,
                    "products": products,
                },
            )
        return self.status()

    async def _sync_product(self, product: str) -> dict[str, Any]:
        now = time.time()
        try:
            rows = await fetch_listing(self.client, product)
            if not rows:
                raise DownloadError("Bybit returned no instruments")
            known = self.db.one(
                "SELECT COUNT(*) AS n FROM instruments WHERE product=? AND delisted=0", (product,)
            )
            known_n = int(known["n"]) if known else 0
            if known_n >= MASS_DELIST_MIN_KNOWN and len(rows) < known_n * MASS_DELIST_KEEP:
                # a truncated answer must not delist half the market: keep the old rows
                raise DownloadError(
                    f"listing of {len(rows)} is far below the {known_n} known instruments; "
                    "not applied"
                )
        except Exception as exc:  # any malformed answer fails this product only
            LOG.warning("instrument sync of %s failed: %s", product, exc)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200], "synced_at": None}
        warning = None
        try:
            tickers = await fetch_tickers(self.client, product)
            for row in rows:
                turnover, last = tickers.get(row["symbol"], (None, None))
                row["turnover_24h"] = turnover
                row["last_price"] = last
        except Exception as exc:
            LOG.warning("ticker sync of %s failed: %s", product, exc)
            warning = f"24 h turnover not refreshed: {type(exc).__name__}: {exc}"[:200]
        try:
            counts = await asyncio.to_thread(self.db.instruments_apply, product, rows, now)
        except Exception as exc:
            LOG.warning("instrument merge of %s failed: %s", product, exc)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200], "synced_at": None}
        return {"ok": True, "count": len(rows), "synced_at": now, "warning": warning, **counts}

    # ---- background ------------------------------------------------------------------------
    def start_background(self) -> bool:
        """
        Start a sync in the background (the "Sync now" button); False when one is running.
        """
        if self.running or (self._task is not None and not self._task.done()):
            return False
        self._task = asyncio.create_task(self._guarded())
        self.running = True  # visible at once; `sync()` takes over below
        return True

    async def _guarded(self) -> None:
        self.running = False  # sync() sets it itself
        try:
            await self.sync()
        except asyncio.CancelledError:
            raise
        except Exception:  # never let a background sync take anything down
            LOG.exception("instrument sync crashed")
            self.running = False

    def cancel(self) -> None:
        """
        Stop a background sync (shutdown).
        """
        if self._task is not None and not self._task.done():
            self._task.cancel()

    async def wait(self) -> None:
        """
        Wait for a background sync (tests, shutdown).
        """
        task = self._task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)


async def run_scheduler(
    registry: InstrumentRegistry,
    *,
    interval: float = SYNC_INTERVAL_SECS,
    retry: float = RETRY_SECS,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    """
    Sync now, then every `interval` seconds (after `retry` seconds when the last sync failed).
    """
    while True:
        try:
            status = await registry.sync()
            delay = interval if status.get("ok") else retry
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception("scheduled instrument sync failed")
            delay = retry
        await sleep(delay)


# ---- favourites ---------------------------------------------------------------------------------
def favorites(db: Database) -> list[str]:
    stored = db.kv_get(KV_FAVORITES, [])
    return [str(i) for i in stored] if isinstance(stored, list) else []


def set_favorite(db: Database, instrument_id: str, on: bool) -> list[str]:
    current = favorites(db)
    if on and instrument_id not in current:
        if len(current) >= MAX_FAVORITES:
            raise ValueError(f"at most {MAX_FAVORITES} favourites")
        current.append(instrument_id)
    elif not on and instrument_id in current:
        current.remove(instrument_id)
    db.kv_set(KV_FAVORITES, current)
    return current


# ---- shape for the API and the pre-run checks ----------------------------------------------------
def public_row(row: dict[str, Any], favorite_ids: set[str] | None = None) -> dict[str, Any]:
    """
    A registry row as the API returns it (booleans, no internal bookkeeping).
    """
    return {
        "instrument_id": row["instrument_id"],
        "symbol": row["symbol"],
        "product": row["product"],
        "status": row["status"],
        "contract_type": row.get("contract_type"),
        "delisted": bool(row["delisted"]),
        "base_coin": row["base_coin"],
        "quote_coin": row["quote_coin"],
        "tick_size": row["tick_size"],
        "lot_step": row["lot_step"],
        "min_qty": row["min_qty"],
        "max_qty": row["max_qty"],
        "max_mkt_qty": row.get("max_mkt_qty"),
        "min_notional": row["min_notional"],
        "max_leverage": row["max_leverage"],
        "launch_ms": row.get("launch_ms"),
        "last_price": row["last_price"],
        "turnover_24h": row["turnover_24h"],
        "synced_at": row["synced_at"],
        "favorite": row["instrument_id"] in (favorite_ids or ()),
    }


def _decimals(step: str | None) -> int:
    try:
        exponent = Decimal(str(step)).normalize().as_tuple().exponent
    except (InvalidOperation, ValueError):
        return 0
    return max(0, -exponent) if isinstance(exponent, int) else 0


def spec_from_row(row: dict[str, Any] | None) -> tuple[dict[str, Any], float | None] | None:
    """
    The same `(spec, last price)` pair as `sizing_check.read_instrument`, built from the synced
    limits of an instrument that has no catalog data yet. None when the row (or its lot step) is
    unknown. The price is Bybit's last price at the last sync, so the price-dependent checks use
    an approximate value.
    """
    if row is None or not row.get("lot_step"):
        return None
    return (
        {
            "instrument_id": row["instrument_id"],
            "size_increment": row["lot_step"],
            "min_quantity": row["min_qty"],
            "max_quantity": row["max_qty"],
            "max_market_quantity": row.get("max_mkt_qty"),
            "min_notional": row["min_notional"],
            "min_notional_currency": row["quote_coin"] or None,
            "price_precision": _decimals(row["tick_size"]),
            "price_increment": row["tick_size"],
            "size_precision": _decimals(row["lot_step"]),
            "multiplier": 1.0,
            "margin_init": 1.0,
            "base_currency": row["base_coin"] or None,
            "quote_currency": row["quote_coin"],
            "source": "registry",
        },
        row["last_price"],
    )
