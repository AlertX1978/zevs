"""Request/response models and strict input validation for POST /forecast."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Annotated, Any

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_SEED = 2**63 - 1
MAX_TS = 4_102_444_800  # 2100-01-01 UTC: keeps every datetime/int64 conversion in range


class ValidationFailure(ValueError):
    """Semantic validation error (HTTP 422)."""


def _to_epoch_seconds(v: Any) -> int:
    """ts: integer epoch seconds (UTC) or an ISO-8601 string with an explicit UTC offset."""
    if isinstance(v, bool):
        raise ValueError("ts must be integer epoch seconds or ISO-8601 string")
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        if not math.isfinite(v) or v != int(v):
            raise ValueError("ts must be a whole number of seconds")
        return int(v)
    if isinstance(v, str):
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("ts is not a valid ISO-8601 timestamp") from exc
        if dt.tzinfo is None:
            raise ValueError("ISO-8601 ts needs an explicit UTC offset (e.g. 'Z')")
        return int(dt.astimezone(timezone.utc).timestamp())
    raise ValueError("ts must be integer epoch seconds or ISO-8601 string")


class Candle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ts: Annotated[int, Field(ge=0, le=MAX_TS)]
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None
    amount: float | None = None

    @field_validator("ts", mode="before")
    @classmethod
    def _ts(cls, v: Any) -> int:
        return _to_epoch_seconds(v)


class ForecastRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # hard schema cap = the context window; the lookback + pred_len rule is enforced in prepare()
    candles: Annotated[list[Candle], Field(min_length=1, max_length=512)]
    interval_seconds: Annotated[int, Field(ge=1, le=7 * 86400)]
    pred_len: Annotated[int, Field(ge=1)]
    sample_count: Annotated[int, Field(ge=1)] = 1
    T: Annotated[float, Field(gt=0.0, le=5.0)] = 1.0  # sampling temperature
    top_p: Annotated[float, Field(gt=0.0, le=1.0)] = 0.9
    top_k: Annotated[int, Field(ge=0, le=1024)] = 0
    seed: Annotated[int, Field(ge=0, le=MAX_SEED)]
    # Patch K2: absent (or "base") = the base model, exactly as before; a Kronos fork is named by
    # "<fork id>:<first 16 hex of its weights sha256>" (checked in forks.parse_ref, never used as a path)
    model: Annotated[str | None, Field(max_length=64)] = None


class PreparedInput:
    """Validated, numpy form of a request."""

    def __init__(self, ts: np.ndarray, x: np.ndarray, y_ts: np.ndarray) -> None:
        self.ts = ts  # (L,) int64 epoch seconds
        self.x = x  # (L, 6) float64: open high low close volume amount
        self.y_ts = y_ts  # (pred_len,) int64


def prepare(
    req: ForecastRequest,
    *,
    max_context: int,
    min_lookback: int,
    max_pred_len: int,
    max_sample_count: int,
) -> PreparedInput:
    """Semantic checks that need the service limits; raises ValidationFailure."""
    n = len(req.candles)
    if n < min_lookback:
        raise ValidationFailure(f"need at least {min_lookback} candles, got {n}")
    if req.pred_len > max_pred_len:
        raise ValidationFailure(f"pred_len {req.pred_len} > max {max_pred_len}")
    if req.sample_count > max_sample_count:
        raise ValidationFailure(f"sample_count {req.sample_count} > max {max_sample_count}")
    if n + req.pred_len > max_context:
        raise ValidationFailure(
            f"lookback ({n}) + pred_len ({req.pred_len}) exceeds the model context ({max_context})"
        )

    ts = np.array([c.ts for c in req.candles], dtype=np.int64)
    diffs = np.diff(ts)
    if n > 1 and not np.all(diffs > 0):
        i = int(np.argmax(diffs <= 0)) + 1
        raise ValidationFailure(f"timestamps must be strictly ascending (violated at index {i})")
    if n > 1 and not np.all(diffs == req.interval_seconds):
        i = int(np.argmax(diffs != req.interval_seconds)) + 1
        raise ValidationFailure(
            f"candles must be evenly spaced by interval_seconds={req.interval_seconds} "
            f"(gap/mismatch at index {i}); fill or cut the series before calling"
        )
    if int(ts[-1]) + req.interval_seconds * req.pred_len > MAX_TS:
        raise ValidationFailure("forecast timestamps would exceed year 2100")

    has_vol = [c.volume is not None for c in req.candles]
    has_amt = [c.amount is not None for c in req.candles]
    if any(has_vol) and not all(has_vol):
        raise ValidationFailure("volume must be given for all candles or for none")
    if any(has_amt) and not all(has_amt):
        raise ValidationFailure("amount must be given for all candles or for none")
    if any(has_amt) and not any(has_vol):
        raise ValidationFailure("amount requires volume")

    o = np.array([c.open for c in req.candles], dtype=np.float64)
    h = np.array([c.high for c in req.candles], dtype=np.float64)
    low = np.array([c.low for c in req.candles], dtype=np.float64)
    c_ = np.array([c.close for c in req.candles], dtype=np.float64)
    for name, arr in (("open", o), ("high", h), ("low", low), ("close", c_)):
        if not np.all(np.isfinite(arr)):
            raise ValidationFailure(f"{name} contains NaN/inf")
        if np.any(arr <= 0):
            raise ValidationFailure(f"{name} must be > 0")
    if np.any(h < np.maximum.reduce([o, c_, low])) or np.any(low > np.minimum.reduce([o, c_, h])):
        raise ValidationFailure("inconsistent OHLC (high must be the max, low the min of the bar)")

    if any(has_vol):
        vol = np.array([c.volume for c in req.candles], dtype=np.float64)
        if not np.all(np.isfinite(vol)) or np.any(vol < 0):
            raise ValidationFailure("volume must be finite and >= 0")
    else:
        vol = np.zeros(n)
    if any(has_amt):
        amt = np.array([c.amount for c in req.candles], dtype=np.float64)
        if not np.all(np.isfinite(amt)) or np.any(amt < 0):
            raise ValidationFailure("amount must be finite and >= 0")
    elif any(has_vol):
        amt = vol * (o + h + low + c_) / 4.0  # same default as Kronos' predictor
    else:
        amt = np.zeros(n)

    x = np.stack([o, h, low, c_, vol, amt], axis=1)
    y_ts = ts[-1] + req.interval_seconds * np.arange(1, req.pred_len + 1, dtype=np.int64)
    return PreparedInput(ts, x, y_ts)


class BatchRequest(BaseModel):
    """POST /forecast/batch (Patch D61): up to `max_batch_items` items, each exactly a POST /forecast body.

    The items stay plain dicts here and are checked one by one (`ForecastRequest.model_validate`), so one bad
    item gets its own error entry and never fails the others. The count is bounded here (schema) and by the
    service limit `max_batch_items` (a 422 for the whole request).
    """

    model_config = ConfigDict(extra="forbid")

    items: Annotated[list[dict[str, Any]], Field(min_length=1, max_length=1024)]


class ForksRequest(BaseModel):
    """PUT /settings/forks-in-memory (Patch D73): how many Kronos forks the forecaster keeps in memory."""

    model_config = ConfigDict(extra="forbid")

    count: Annotated[int, Field(strict=True)]


class PredictedCandle(BaseModel):
    ts: Annotated[int, Field(ge=0, le=MAX_TS)]
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float


class QuantileRow(BaseModel):
    ts: int
    p10: float
    p50: float
    p90: float


class ForecastResponse(BaseModel):
    predicted: list[PredictedCandle]
    quantiles: list[QuantileRow] | None = None
    model: str
    elapsed_ms: float
    queue_ms: float
    sample_count: int
    seed: int
