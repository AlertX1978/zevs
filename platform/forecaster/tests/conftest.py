"""Shared fixtures. Tests needing the real weights are skipped when /models/manifest.json is absent
(mount the forecaster_models volume to run them)."""

from __future__ import annotations

import math
import os
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from forecaster.app import build
from forecaster.settings import Settings

MODEL_DIR = os.environ.get("FORECASTER_MODEL_DIR", "/models")
HAVE_MODEL = (Path(MODEL_DIR) / "manifest.json").is_file()
needs_model = pytest.mark.skipif(
    not HAVE_MODEL, reason="weights not present in FORECASTER_MODEL_DIR"
)

T0 = 1_760_000_040  # arbitrary minute-aligned epoch


def make_candles(n: int = 64, interval: int = 60, start: int = T0, volume: bool = True) -> list:
    rng = np.random.default_rng(123)
    close = 60000 * np.exp(np.cumsum(rng.normal(0, 0.0005, n)))
    out = []
    prev = close[0]
    for i in range(n):
        o, c = float(prev), float(close[i])
        h = max(o, c) * (1 + abs(rng.normal(0, 0.0002)))
        low = min(o, c) * (1 - abs(rng.normal(0, 0.0002)))
        row = {"ts": start + i * interval, "open": o, "high": h, "low": low, "close": c}
        if volume:
            v = float(abs(rng.normal(10, 3)) + 0.1)
            row["volume"] = v
            row["amount"] = v * (o + h + low + c) / 4
        out.append(row)
        prev = c
    return out


def body(**over) -> dict:
    b = {"candles": make_candles(), "interval_seconds": 60, "pred_len": 5, "seed": 1}
    b.update(over)
    return b


class FakeEngine:
    """Deterministic stand-in: no torch needed. Records calls."""

    model_label = "fake/Kronos@000000000000"

    def __init__(self, delay: float = 0.0, raises: Exception | None = None) -> None:
        self.delay, self.raises, self.calls = delay, raises, []

    def info(self) -> dict:
        return {
            "model": "fake",
            "revision": "0",
            "context_length": 512,
            "torch_version": "x",
            "threads": 1,
        }

    def forecast(
        self,
        prep,
        *,
        pred_len,
        sample_count,
        temperature,
        top_p,
        top_k,
        seed,
        deadline=None,
        cancel=None,
    ):
        from forecaster.engine import ForecastOutput

        self.calls.append({"pred_len": pred_len, "sample_count": sample_count, "seed": seed})
        if self.delay:
            time.sleep(self.delay)
        if self.raises:
            raise self.raises
        last = prep.x[-1, 3]
        base = last * (1 + 0.001 * np.arange(1, pred_len + 1))
        mean = np.stack(
            [
                base,
                base * 1.001,
                base * 0.999,
                base,
                np.full(pred_len, 5.0),
                np.full(pred_len, 5.0) * base,
            ],
            axis=1,
        )
        spread = np.linspace(-1, 1, sample_count)[:, None] * 0.002 * last
        return ForecastOutput(mean=mean, samples_close=base[None, :] + spread, elapsed_ms=1.0)


@pytest.fixture
def make_client():
    clients = []

    def _make(engine=None, **settings):
        st = Settings(**settings)
        app = build(st, engine if engine is not None else FakeEngine())
        c = TestClient(app)
        c.__enter__()
        clients.append(c)
        return c

    yield _make
    for c in clients:
        c.__exit__(None, None, None)


@pytest.fixture(scope="session")
def real_engine():
    if not HAVE_MODEL:
        pytest.skip("weights not present")
    from forecaster.engine import Engine

    threads = int(os.environ.get("TEST_THREADS", "4"))
    return Engine.load(Settings(model_dir=MODEL_DIR, threads=threads))


def finite(x) -> bool:
    return all(math.isfinite(v) for v in x)
