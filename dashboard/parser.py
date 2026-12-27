"""
Parser for the node's external message bus entries (Redis stream fields -> plain events).

The node (`MSGBUS_STREAMS=true`, JSON encoding, one stream per topic) writes each message
as a Redis stream entry with the fields `topic`, `type`, `payload` and `encoding`
(plus `payload_kind` for typed messages). This module turns such an entry into a small
normalized `dict` ("event") that `state.DashboardState` reduces. It has no Redis or web
dependency, so it is unit tested on the host (`test_parser.py`) with invented entries in the format of
the running node.

Wire format (example entries in `fixtures/live_samples.json`):

* Market data payloads are flat JSON objects with string prices/sizes and integer UNIX
  nanosecond timestamps, e.g. `{"type":"QuoteTick","instrument_id":"BTCUSDT-LINEAR.BYBIT",
  "bid_price":"50000.00",...,"ts_event":1768474790819000000,...}`.
* `health:heartbeat` entries have an empty `type`; the payload is a bare ISO 8601 timestamp.

Account, order and position payloads are not produced in data-only mode, so their parsers
follow the serde representation in `crates/model` (externally tagged enums for order and
position events, `"<amount> <CCY>"` strings for money) and are tolerant of variations.
Timestamps are accepted as integer nanoseconds or ISO 8601 strings (the Redis cache uses ISO).

"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from .config import (
    CANDLE_INTERVALS,
    CANDLE_SECONDS,
    CANDLE_SOURCE,
    CANDLE_TOPIC_PREFIX,
    DATA_TOPIC_PREFIXES,
    EVENT_TOPIC_PREFIXES,
    HEARTBEAT_TOPIC,
    TELEMETRY_TOPIC_PREFIX,
)
from .safe import loads_checked
from .telemetry import parse_telemetry

# Patch DB1: a nanosecond timestamp or a number of minutes beyond this is garbage, not a time
_MAX_TS_NS = 1 << 64
# Patch DB1: the decimal exponents a price may have (`Decimal.adjusted()`): above it the value is
# infinite as a float, below it formatting it as a plain string would need gigabytes
_MAX_ADJUSTED, _MIN_ADJUSTED = 308, -1000

_ISO_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})[T ](?P<time>\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<frac>\d+))?\s*(?P<tz>Z|[+-]\d{2}:?\d{2})?$",
)
# `BTCUSDT-LINEAR.BYBIT-5-SECOND-LAST-INTERNAL`
_BAR_TYPE_RE = re.compile(
    r"^(?P<instrument>[A-Z0-9]{2,20}-(?:SPOT|LINEAR|INVERSE)\.BYBIT)"
    r"-(?P<interval>\d+-(?:SECOND|MINUTE))-LAST-(?P<source>INTERNAL|EXTERNAL)$",
)
_MONEY_RE = re.compile(r"^\s*(?P<amount>[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s+(?P<ccy>\S+)\s*$")


def candle_series(bar_type: str) -> tuple[str, str] | None:
    """
    Return `(instrument_id, interval)` of a bar type the Monitor charts, else `None`.

    Only the series the node publishes for the charts qualify (`CANDLE_INTERVALS` with their
    source), so a strategy's own bar stream (e.g. `5-MINUTE`) is never followed.
    """
    match = _BAR_TYPE_RE.match(bar_type)
    if match is None:
        return None
    interval = match.group("interval")
    if interval not in CANDLE_INTERVALS or match.group("source") != CANDLE_SOURCE[interval]:
        return None
    return match.group("instrument"), interval


def topic_wanted(topic: str) -> bool:
    """
    Return whether a stream topic is one the dashboard consumes.
    """
    if topic.startswith(CANDLE_TOPIC_PREFIX):
        return candle_series(topic[len(CANDLE_TOPIC_PREFIX) :]) is not None
    return (
        topic == HEARTBEAT_TOPIC
        or topic.startswith(DATA_TOPIC_PREFIXES)
        or topic.startswith(EVENT_TOPIC_PREFIXES)
        or topic.lower().startswith(TELEMETRY_TOPIC_PREFIX)
    )


def parse_ts_ns(value: Any) -> int | None:
    """
    Parse a timestamp into UNIX nanoseconds.

    Accepts an integer (or digit string) of nanoseconds and ISO 8601 strings with any
    number of fractional digits and an optional `Z` / `+HH:MM` offset. Returns `None`
    for anything else (including `None` and booleans).

    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if -_MAX_TS_NS < value < _MAX_TS_NS else None
    if isinstance(value, float):
        return int(value) if abs(value) < _MAX_TS_NS else None  # False for inf and nan
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.isascii() and text.isdigit():
        return int(text) if len(text) <= 20 and int(text) < _MAX_TS_NS else None
    match = _ISO_RE.match(text)
    if match is None:
        return None
    frac = (match.group("frac") or "")[:9].ljust(9, "0")
    tz = match.group("tz") or "Z"
    if tz == "Z":
        tz = "+00:00"
    elif ":" not in tz:
        tz = f"{tz[:3]}:{tz[3:]}"
    try:
        dt = datetime.fromisoformat(f"{match.group('date')}T{match.group('time')}{tz}")
        seconds = int(dt.astimezone(UTC).timestamp())  # year 1 / 9999 plus an offset overflows
    except (ValueError, OverflowError, OSError):
        return None
    return seconds * 1_000_000_000 + int(frac)


def _dec(value: Any) -> Decimal | None:
    """
    Parse a number into a `Decimal`, or `None` if it is not one the Monitor can hold: not finite
    (`NaN`, `Infinity`), infinite once converted to a float (`"1e400"`, a 400 digit integer), or with
    an exponent so extreme that writing it out would exhaust memory (`1e-999999999`).
    """
    if value is None or isinstance(value, bool):
        return None
    text = value if value.__class__ is str else str(value)
    try:
        result = Decimal(text)
    except (InvalidOperation, ValueError):  # ValueError: an int with more than 4300 digits
        return None
    if not result.is_finite():
        return None
    if len(text) <= 300 and "e" not in text and "E" not in text:
        return result  # the common case: a plain decimal of at most 300 digits is within range
    adjusted = result.adjusted()
    if not _MIN_ADJUSTED <= adjusted <= _MAX_ADJUSTED:
        return None
    if adjusted == _MAX_ADJUSTED and not math.isfinite(float(result)):
        return None
    return result


def _num_str(value: Any) -> str | None:
    """
    Return a decimal value as a plain string (never exponent notation), or `None`.
    """
    dec = _dec(value)
    return None if dec is None else format(dec, "f")


def parse_money(value: Any) -> dict[str, str] | None:
    """
    Parse a Nautilus `Money` (`"1525000.00 USD"`) into `{"amount": ..., "currency": ...}`.
    """
    if isinstance(value, Mapping):
        amount = _num_str(value.get("amount") if "amount" in value else value.get("value"))
        ccy = value.get("currency")
        if amount is not None and isinstance(ccy, str):
            return {"amount": amount, "currency": ccy}
        return None
    if not isinstance(value, str):
        return None
    match = _MONEY_RE.match(value)
    if match is None:
        return None
    amount = _num_str(match.group("amount"))
    if amount is None:
        return None
    return {"amount": amount, "currency": match.group("ccy")}


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    text = str(value)
    return text or None


def _upper(value: Any) -> str | None:
    text = _text(value)
    return None if text is None else text.upper()


def _instrument(payload: Mapping[str, Any]) -> str | None:
    return _text(payload.get("instrument_id"))


def _unwrap_tagged(payload: Any) -> tuple[str, Mapping[str, Any]] | None:
    """
    Unwrap a serde externally tagged enum (`{"Filled": {...}}`) into `(variant, body)`.
    """
    if isinstance(payload, Mapping) and len(payload) == 1:
        ((variant, body),) = payload.items()
        if isinstance(body, Mapping):
            return str(variant), body
    return None


def parse_account_state(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """
    Parse an `AccountState` payload (message bus or Redis cache) into an `account` event.
    """
    account_id = _text(payload.get("account_id"))
    if account_id is None:
        return None
    balances: list[dict[str, str]] = []
    for item in payload.get("balances") or []:
        if not isinstance(item, Mapping):
            continue
        total = parse_money(item.get("total"))
        locked = parse_money(item.get("locked"))
        free = parse_money(item.get("free"))
        currency = _text(item.get("currency")) or (total or {}).get("currency")
        if currency is None or total is None:
            continue
        balances.append(
            {
                "currency": currency,
                "total": total["amount"],
                "locked": (locked or {}).get("amount", "0"),
                "free": (free or {}).get("amount", "0"),
            },
        )
    margins: list[dict[str, str | None]] = []
    for item in payload.get("margins") or []:
        if not isinstance(item, Mapping):
            continue
        initial = parse_money(item.get("initial"))
        maintenance = parse_money(item.get("maintenance"))
        if initial is None or maintenance is None:
            continue
        margins.append(
            {
                "currency": _text(item.get("currency")) or initial["currency"],
                "initial": initial["amount"],
                "maintenance": maintenance["amount"],
                "instrument_id": _text(item.get("instrument_id")),
            },
        )
    return {
        "kind": "account",
        "account_id": account_id,
        "account_type": _upper(payload.get("account_type")),
        "base_currency": _text(payload.get("base_currency")),
        "balances": balances,
        "margins": margins,
        "is_reported": bool(payload.get("is_reported", False)),
        "ts_event": parse_ts_ns(payload.get("ts_event")),
        "event_id": _text(payload.get("event_id")),
    }


def parse_order_event(payload: Any) -> dict[str, Any] | None:
    """
    Parse an `OrderEventAny` payload (`{"Accepted": {...}}`) into an `order` event.
    """
    tagged = _unwrap_tagged(payload)
    if tagged is None:
        return None
    variant, body = tagged
    client_order_id = _text(body.get("client_order_id"))
    if client_order_id is None:
        return None
    return {
        "kind": "order",
        "event": variant,
        "client_order_id": client_order_id,
        "instrument_id": _instrument(body),
        "strategy_id": _text(body.get("strategy_id")),
        "venue_order_id": _text(body.get("venue_order_id")),
        "account_id": _text(body.get("account_id")),
        "side": _upper(body.get("order_side")),
        "order_type": _upper(body.get("order_type")),
        "quantity": _num_str(body.get("quantity")),
        "price": _num_str(body.get("price")),
        "trigger_price": _num_str(body.get("trigger_price")),
        "time_in_force": _upper(body.get("time_in_force")),
        "post_only": body.get("post_only"),
        "reduce_only": body.get("reduce_only"),
        "last_qty": _num_str(body.get("last_qty")),
        "last_px": _num_str(body.get("last_px")),
        "trade_id": _text(body.get("trade_id")),
        "position_id": _text(body.get("position_id")),
        "commission": parse_money(body.get("commission")),
        "currency": _text(body.get("currency")),
        "reason": _text(body.get("reason")),
        "ts_event": parse_ts_ns(body.get("ts_event")),
        "event_id": _text(body.get("event_id")),
    }


def parse_position_event(payload: Any) -> dict[str, Any] | None:
    """
    Parse a `PositionEvent` payload (`{"PositionOpened": {...}}`) into a `position` event.
    """
    tagged = _unwrap_tagged(payload)
    if tagged is None:
        return None
    variant, body = tagged
    position_id = _text(body.get("position_id"))
    if position_id is None:
        return None
    return {
        "kind": "position",
        "event": variant,
        "position_id": position_id,
        "instrument_id": _instrument(body),
        "strategy_id": _text(body.get("strategy_id")),
        "account_id": _text(body.get("account_id")),
        "side": _upper(body.get("side")),
        "signed_qty": _num_str(body.get("signed_qty")),
        "quantity": _num_str(body.get("quantity")),
        "avg_px_open": _num_str(body.get("avg_px_open")),
        "avg_px_close": _num_str(body.get("avg_px_close")),
        "peak_quantity": _num_str(body.get("peak_quantity")),
        "entry": _upper(body.get("entry")),
        "last_px": _num_str(body.get("last_px")),
        "currency": _text(body.get("currency")),
        "realized_pnl": parse_money(body.get("realized_pnl")),
        "unrealized_pnl": parse_money(body.get("unrealized_pnl")),
        "ts_opened": parse_ts_ns(body.get("ts_opened")),
        "ts_closed": parse_ts_ns(body.get("ts_closed")),
        "ts_event": parse_ts_ns(body.get("ts_event")),
        "event_id": _text(body.get("event_id")),
    }


def _parse_market(type_name: str, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    instrument = _instrument(payload)
    if instrument is None:
        return None
    ts_event = parse_ts_ns(payload.get("ts_event"))
    if type_name == "QuoteTick":
        bid = _num_str(payload.get("bid_price"))
        ask = _num_str(payload.get("ask_price"))
        if bid is None or ask is None:
            return None
        return {
            "kind": "quote",
            "instrument_id": instrument,
            "bid": bid,
            "ask": ask,
            "bid_size": _num_str(payload.get("bid_size")),
            "ask_size": _num_str(payload.get("ask_size")),
            "ts_event": ts_event,
        }
    if type_name == "TradeTick":
        price = _num_str(payload.get("price"))
        if price is None:
            return None
        return {
            "kind": "trade",
            "instrument_id": instrument,
            "price": price,
            "size": _num_str(payload.get("size")),
            "side": _upper(payload.get("aggressor_side")),
            "trade_id": _text(payload.get("trade_id")),
            "ts_event": ts_event,
        }
    if type_name in {"MarkPriceUpdate", "IndexPriceUpdate"}:
        value = _num_str(payload.get("value"))
        if value is None:
            return None
        return {
            "kind": "mark" if type_name == "MarkPriceUpdate" else "index",
            "instrument_id": instrument,
            "value": value,
            "ts_event": ts_event,
        }
    if type_name == "FundingRateUpdate":
        rate = _num_str(payload.get("rate"))
        if rate is None:
            return None
        interval = payload.get("interval")
        return {
            "kind": "funding",
            "instrument_id": instrument,
            "rate": rate,
            "interval_min": interval
            if isinstance(interval, int) and abs(interval) < _MAX_TS_NS
            else None,
            "next_funding_ns": parse_ts_ns(payload.get("next_funding_ns")),
            "ts_event": ts_event,
        }
    return None


def _parse_bar(topic: str, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """
    Parse a completed candle (`Bar`) of a stream the Monitor charts.

    The candle's bar type must equal the stream's topic and be one of the supported series
    (`CANDLE_INTERVALS`, the node's source for that interval); `ts_event` is the CLOSE time of the
    candle (the recorder and the backtester use the same convention), so the candle opens at
    `ts_event - interval`. Prices and volume must be finite and consistent (`low <= high`).
    """
    bar_type = payload.get("bar_type")
    if not isinstance(bar_type, str) or topic != f"{CANDLE_TOPIC_PREFIX}{bar_type}":
        return None
    series = candle_series(bar_type)
    if series is None:
        return None
    instrument_id, interval = series
    ts_event = parse_ts_ns(payload.get("ts_event"))
    if ts_event is None or ts_event <= 0:
        return None
    values = {k: _dec(payload.get(k)) for k in ("open", "high", "low", "close", "volume")}
    if any(v is None for v in values.values()):
        return None
    if values["volume"] < 0 or values["low"] > values["high"]:  # type: ignore[operator]
        return None
    if any(values[k] <= 0 for k in ("open", "high", "low", "close")):  # type: ignore[operator]
        return None
    floats = {k: float(v) for k, v in values.items()}  # type: ignore[arg-type]
    if not all(math.isfinite(x) for x in floats.values()):  # "1e400" is a finite Decimal but inf
        return None
    return {
        "kind": "bar",
        "instrument_id": instrument_id,
        "interval": interval,
        "open_s": ts_event // 1_000_000_000 - CANDLE_SECONDS[interval],
        **floats,
        "ts_event": ts_event,
    }


def _parse_telemetry_signal(payload: Any) -> dict[str, Any] | None:
    """
    A `Signal` entry (`{"payload": {"name": ..., "value": "<json>"}}`) carrying a telemetry message.
    """
    if not isinstance(payload, dict):
        return None
    inner = payload.get("payload")
    if not isinstance(inner, dict) or not str(inner.get("name", "")).lower().startswith("tlm"):
        return None
    try:
        message = parse_telemetry(inner.get("value"))
    except (AttributeError, LookupError, TypeError, ValueError, ArithmeticError):  # never raises
        return None
    return None if message is None else {"kind": "telemetry", "msg": message}


def parse_entry(fields: Mapping[str, str]) -> dict[str, Any] | None:
    """
    Parse one message bus stream entry (its field map) into a normalized event.

    Returns `None` for entries that are not understood or not wanted (unknown payload
    type, non-JSON encoding, malformed JSON). Never raises on bad input.

    """
    topic = fields.get("topic") or ""
    if not topic_wanted(topic):
        return None
    payload_text = fields.get("payload")
    if payload_text is None:
        return None

    if topic == HEARTBEAT_TOPIC:
        ts = parse_ts_ns(payload_text.strip().strip('"'))
        return {"kind": "heartbeat", "ts_event": ts} if ts is not None else None

    if (fields.get("encoding") or "json").lower() != "json":
        return None
    try:
        payload = loads_checked(payload_text)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, (dict, list)):
        return None

    type_name = fields.get("type") or (payload.get("type") if isinstance(payload, dict) else "")
    if topic.lower().startswith(TELEMETRY_TOPIC_PREFIX):
        return _parse_telemetry_signal(payload)
    try:
        if type_name == "AccountState" and isinstance(payload, dict):
            return parse_account_state(payload)
        if type_name == "OrderEventAny":
            return parse_order_event(payload)
        if type_name == "PositionEvent":
            return parse_position_event(payload)
        if type_name == "Bar" and isinstance(payload, dict):
            return _parse_bar(topic, payload)
        if isinstance(payload, dict):
            return _parse_market(type_name, payload)
    except (AttributeError, LookupError, TypeError, ValueError, ArithmeticError):
        return None
    return None


def parse_order_fill_body(body: Mapping[str, Any]) -> dict[str, Any] | None:
    """
    Parse an untagged `OrderFilled` struct (the Redis cache stores position fills this way).
    """
    return parse_order_event({"Filled": body})
