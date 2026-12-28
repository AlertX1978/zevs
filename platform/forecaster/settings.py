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


# Patch D73: how many Kronos forks the forecaster may keep in memory, decided from measurements, not from a
# guess. The numbers are megabytes of the whole container
# (the main process and its batch workers together; every process holds its own copy of a fork).
BASE_MB = 2_555  # the base model with its 6 workers and nothing else (measured: 2,553 and 2,544)
FORK_MB = (
    790  # what one more fork in memory adds over all seven processes (measured: 786 on average)
)
SAFETY_MB = 300  # kept free on top of the heaviest batch
ROW_MB = 0.08  # one batch row (about 80 KB), see `max_batch_rows`
DEFAULT_MEM_LIMIT_MB = (
    6144  # FORECASTER_MEM of the compose file (6g) when the container limit cannot be read
)
HARD_MAX_FORKS = 8  # the old range of FORECASTER_FORKS_IN_MEMORY: never more, whatever the memory


def forks_ceiling(mem_limit_mb: float | None, max_batch_rows: int = 20_000) -> int:
    """
    The most forks that fit in memory with a safe margin: what is left of the container's memory limit after
    the base model, the heaviest batch (`max_batch_rows` rows) and a safety margin, divided by what one fork
    costs. At least 1 (the old default), at most `HARD_MAX_FORKS`. With the 6 GB limit and the default batch
    size it is 2.
    """
    limit = mem_limit_mb if mem_limit_mb and mem_limit_mb > 0 else DEFAULT_MEM_LIMIT_MB
    free = limit - BASE_MB - max_batch_rows * ROW_MB - SAFETY_MB
    return max(1, min(HARD_MAX_FORKS, int(free // FORK_MB)))


def container_mem_limit_mb() -> float | None:
    """The memory limit of this container in megabytes (cgroup v2 or v1), or None when there is none."""
    for name in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = open(name, encoding="ascii").read().strip()  # noqa: SIM115
        except OSError:
            continue
        if raw.isdigit() and int(raw) < 1 << 50:
            return int(raw) / 1048576.0
    return None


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
    # Patch K2: where the volume of the trained forks is mounted (read-only), and how many forks one process keeps
    # in memory (the base model is never counted and never evicted)
    lab_dir: str = "/lab"
    forks_in_memory: int = (
        1  # measured: each fork in memory adds about 0.75 GB over the 7 processes
    )
    # Patch D73: the most forks `forks_in_memory` may be set to (at start and at run time). `from_env` works it
    # out from the container's memory limit; the default is the value for the 6 GB limit.
    forks_ceiling: int = 2
    # memory (MB) that must be free in the container before one more fork is loaded in a process: about 115 MB for
    # the fork in each of the three processes of a small computer, and room for the forecast that runs meanwhile
    fork_free_mb: int = 330

    @classmethod
    def from_env(cls) -> Settings:
        d = cls()
        batch_rows = max(8_192, _int("FORECASTER_MAX_BATCH_ROWS", d.max_batch_rows))
        ceiling = forks_ceiling(container_mem_limit_mb(), batch_rows)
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
            lab_dir=os.environ.get("FORECASTER_LAB_DIR", d.lab_dir),
            forks_in_memory=max(
                1, min(ceiling, _int("FORECASTER_FORKS_IN_MEMORY", d.forks_in_memory))
            ),
            forks_ceiling=ceiling,
            fork_free_mb=max(0, _int("FORECASTER_FORK_FREE_MB", d.fork_free_mb)),
        )
