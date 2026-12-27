"""Environment-driven settings of the forecaster service (all optional, safe defaults)."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


def _engine(value: str) -> str:
    """The engine name; anything else stops the service at start (nothing falls back silently)."""
    if value not in ("exact", "fast"):
        raise ValueError(f"FORECASTER_ENGINE must be 'exact' or 'fast', not {value!r}")
    return value


@dataclass(frozen=True)
class Settings:
    model_dir: str = "/models"
    threads: int = 8
    max_context: int = 512  # Kronos-small context window (tokens == bars)
    min_lookback: int = 16
    max_pred_len: int = 256
    max_sample_count: int = 16
    max_concurrency: int = 1  # simultaneous inferences (each already uses all `threads`)
    max_queue: int = 8  # requests allowed to wait for a free slot; beyond that -> 503
    queue_timeout_s: float = 30.0  # max wait for a free slot -> 503
    request_timeout_s: float = 120.0  # max inference time -> 504 (checked every decoding step)
    max_body_bytes: int = 1_000_000
    token: str = ""  # FORECASTER_TOKEN; empty = no auth (network isolation only)
    deterministic: bool = True
    # Patch D61: "exact" = the 5.2a loop, byte for byte (FORECASTER_THREADS threads, no workers);
    # "fast" = the fast loop on ONE fixed thread everywhere (live route and batch workers)
    engine: str = "exact"
    batch_workers: int = 6  # fast engine only: worker processes of POST /forecast/batch (0 = none)
    max_batch_items: int = 32  # items in one batch request
    max_batch_queue: int = 256  # items waiting or running over all batch requests; beyond -> 503
    max_batch_requests: int = 4  # batch requests in flight at once; beyond -> 503
    # the forecasts running at once in the workers keep at most this many rows (samples x (lookback +
    # horizon)) in memory, about 80 KB each: 20,000 rows are 1.6 GB (the heaviest forecast is 8,064 rows)
    max_batch_rows: int = 20_000
    batch_timeout_s: float = 300.0  # one batch request: items not finished by then answer 504
    max_batch_body_bytes: int = 6_000_000

    @classmethod
    def from_env(cls) -> Settings:
        d = cls()
        batch_rows = max(8_192, _int("FORECASTER_MAX_BATCH_ROWS", d.max_batch_rows))
        return cls(
            model_dir=os.environ.get("FORECASTER_MODEL_DIR", d.model_dir),
            threads=max(1, _int("FORECASTER_THREADS", d.threads)),
            max_context=_int("FORECASTER_MAX_CONTEXT", d.max_context),
            min_lookback=_int("FORECASTER_MIN_LOOKBACK", d.min_lookback),
            max_pred_len=_int("FORECASTER_MAX_PRED_LEN", d.max_pred_len),
            max_sample_count=_int("FORECASTER_MAX_SAMPLE_COUNT", d.max_sample_count),
            max_concurrency=max(1, _int("FORECASTER_MAX_CONCURRENCY", d.max_concurrency)),
            max_queue=max(0, _int("FORECASTER_MAX_QUEUE", d.max_queue)),
            queue_timeout_s=_float("FORECASTER_QUEUE_TIMEOUT_S", d.queue_timeout_s),
            request_timeout_s=_float("FORECASTER_REQUEST_TIMEOUT_S", d.request_timeout_s),
            max_body_bytes=_int("FORECASTER_MAX_BODY_BYTES", d.max_body_bytes),
            token=os.environ.get("FORECASTER_TOKEN", "").strip(),
            deterministic=os.environ.get("FORECASTER_DETERMINISTIC", "1") != "0",
            engine=_engine(os.environ.get("FORECASTER_ENGINE", "").strip() or d.engine),
            batch_workers=max(0, min(12, _int("FORECASTER_BATCH_WORKERS", d.batch_workers))),
            max_batch_items=max(1, _int("FORECASTER_MAX_BATCH_ITEMS", d.max_batch_items)),
            max_batch_queue=max(1, _int("FORECASTER_MAX_BATCH_QUEUE", d.max_batch_queue)),
            max_batch_requests=max(1, _int("FORECASTER_MAX_BATCH_REQUESTS", d.max_batch_requests)),
            max_batch_rows=batch_rows,
            batch_timeout_s=_float("FORECASTER_BATCH_TIMEOUT_S", d.batch_timeout_s),
            max_batch_body_bytes=_int("FORECASTER_MAX_BATCH_BODY_BYTES", d.max_batch_body_bytes),
        )
