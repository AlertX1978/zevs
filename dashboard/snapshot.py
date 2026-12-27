"""
Startup snapshot from the node's Redis cache (accounts, open orders, open positions).

The node's cache backing (`CACHE_BACKEND=redis`, JSON encoding) persists, under
`trader-<TRADER_ID>:`:

* `accounts:<account_id>`   - list of `AccountState` payloads (the last element is current)
* `orders:<client_order_id>` - list of `OrderEventAny` payloads (`Initialized`, `Accepted`, ...)
* `positions:<position_id>` - list of untagged `OrderFilled` payloads (the fills)
* `index:orders_open`, `index:orders_inflight`, `index:positions_open` - sets of IDs

This is only a *best effort* seed so that balances and open positions/orders are visible
right after a dashboard restart; live message bus events replace it as they arrive. Values
that cannot be decoded (for example a MessagePack cache) are skipped. In demo data-only
mode none of these keys exist, which simply yields an empty snapshot.

The pure helpers (`replay_position`, `decode_json`) are unit tested; the Redis access is a
thin loop around them.

"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal
from typing import Any

from .parser import parse_account_state, parse_order_event, parse_order_fill_body
from .safe import loads_checked

LOG = logging.getLogger("dashboard.snapshot")

MAX_CACHE_ITEMS = 500


def decode_json(raw: bytes | str | None) -> Any | None:
    """
    Decode a cache value as JSON, returning `None` if it is not (valid) JSON text.
    """
    if raw is None:
        return None
    try:
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
        return loads_checked(text)  # Patch DB1: also refuses a lone surrogate and absurd nesting
    except (UnicodeDecodeError, ValueError):
        return None


def replay_position(position_id: str, fills: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    """
    Rebuild a net position from its cached fill events (netting, average entry price).

    Parameters
    ----------
    position_id : str
        The position ID (the Redis key suffix).
    fills : Iterable[Mapping]
        Parsed `order` events of kind `Filled`, oldest first.

    Returns
    -------
    dict or None
        A `position` event (`CacheReplay`), or `None` if the position is flat or empty.

    """
    signed = Decimal(0)
    avg = Decimal(0)
    first: Mapping[str, Any] | None = None
    last: Mapping[str, Any] | None = None
    for fill in fills:
        try:
            qty = Decimal(str(fill["last_qty"]))
            px = Decimal(str(fill["last_px"]))
        except (KeyError, ArithmeticError, ValueError):
            continue
        if fill.get("side") not in {"BUY", "SELL"}:
            continue
        delta = qty if fill["side"] == "BUY" else -qty
        first = first or fill
        last = fill
        new_signed = signed + delta
        if signed == 0 or (signed > 0) == (delta > 0):
            avg = (avg * abs(signed) + px * qty) / abs(new_signed) if new_signed else Decimal(0)
        elif new_signed == 0:
            avg = Decimal(0)
        elif (new_signed > 0) != (signed > 0):
            avg = px  # crossed through zero: the remainder opens at this fill price
        signed = new_signed
    if signed == 0 or last is None or first is None:
        return None
    currency = last.get("currency") or (last.get("commission") or {}).get("currency")
    return {
        "kind": "position",
        "event": "CacheReplay",
        "position_id": position_id,
        "instrument_id": last.get("instrument_id"),
        "strategy_id": last.get("strategy_id"),
        "account_id": last.get("account_id"),
        "side": "LONG" if signed > 0 else "SHORT",
        "signed_qty": format(signed, "f"),
        "quantity": format(abs(signed), "f"),
        "avg_px_open": format(avg, "f"),
        "avg_px_close": None,
        "last_px": last.get("last_px"),
        "currency": currency,
        "realized_pnl": None,
        "unrealized_pnl": None,
        "ts_opened": first.get("ts_event"),
        "ts_event": last.get("ts_event"),
        "event_id": None,
    }


def _tagged_fill(payload: Any) -> dict[str, Any] | None:
    """
    Parse a cached position fill (untagged `OrderFilled`, tolerating a tagged variant).
    """
    if isinstance(payload, dict) and "Filled" in payload and len(payload) == 1:
        return parse_order_event(payload)
    if isinstance(payload, dict):
        return parse_order_fill_body(payload)
    return None


def _applied(apply: Callable[[dict[str, Any]], None], event: dict[str, Any], what: str) -> bool:
    """
    Apply one cached item; if the state cannot take it (Patch DB1) it is skipped and counted by the
    caller like any other unusable item, and the snapshot goes on with the next one.
    """
    try:
        apply(event)
    except Exception as exc:
        LOG.warning("Skipping cached %s: %s: %s", what, type(exc).__name__, exc)
        return False
    return True


async def _scan_keys(client: Any, pattern: str) -> list[str]:
    keys: list[str] = []
    async for key in client.scan_iter(match=pattern, count=500):
        keys.append(key.decode() if isinstance(key, bytes) else key)
        if len(keys) >= MAX_CACHE_ITEMS:
            break
    return keys


async def _members(client: Any, key: str) -> list[str]:
    members = await client.smembers(key)
    return sorted(m.decode() if isinstance(m, bytes) else m for m in members)[:MAX_CACHE_ITEMS]


async def load_cache_snapshot(
    client: Any,
    trader_key: str,
    apply: Callable[[dict[str, Any]], None],
) -> dict[str, int]:
    """
    Read accounts, open orders and open positions from the cache and `apply` them as events.

    Parameters
    ----------
    client
        A redis-py asyncio client created with `decode_responses=False`.
    trader_key : str
        The cache key prefix (`trader-<TRADER_ID>`).
    apply : Callable
        Receives each parsed event (call `DashboardState.apply(..., source="cache")`).

    Returns
    -------
    dict[str, int]
        How many accounts, orders and positions were loaded (for the log).

    """
    counts = {"accounts": 0, "orders": 0, "positions": 0, "skipped": 0}

    for key in await _scan_keys(client, f"{trader_key}:accounts:*"):
        try:
            raw = await client.lrange(key, -1, -1)
            event = parse_account_state(decode_json(raw[0]) or {}) if raw else None
        except Exception as exc:
            LOG.warning("Skipping cache key %s: %s", key, exc)
            counts["skipped"] += 1
            continue
        if event is None or not _applied(apply, event, key):
            counts["skipped"] += 1
            continue
        counts["accounts"] += 1

    order_ids: set[str] = set()
    for index in ("index:orders_open", "index:orders_inflight"):
        order_ids.update(await _members(client, f"{trader_key}:{index}"))
    for order_id in sorted(order_ids):
        loaded = 0
        try:
            for raw in await client.lrange(f"{trader_key}:orders:{order_id}", 0, -1):
                try:
                    event = parse_order_event(decode_json(raw))
                except (AttributeError, LookupError, TypeError, ValueError, ArithmeticError):
                    event = None  # one bad stored event must not cost the order its others
                    counts["skipped"] += 1
                if event is not None and _applied(apply, event, order_id):
                    loaded += 1
        except Exception as exc:
            LOG.warning("Skipping cached order %s: %s", order_id, exc)
        counts["orders" if loaded else "skipped"] += 1

    for position_id in await _members(client, f"{trader_key}:index:positions_open"):
        try:
            fills = [
                fill
                for raw in await client.lrange(f"{trader_key}:positions:{position_id}", 0, -1)
                if (fill := _tagged_fill(decode_json(raw))) is not None
            ]
            position = replay_position(position_id, fills)
        except Exception as exc:
            LOG.warning("Skipping cached position %s: %s", position_id, exc)
            position = None
        if position is None or not _applied(apply, position, position_id):
            counts["skipped"] += 1
            continue
        counts["positions"] += 1
    return counts


__all__ = ["decode_json", "load_cache_snapshot", "replay_position"]
