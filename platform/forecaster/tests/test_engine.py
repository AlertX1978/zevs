"""Tests against the REAL Kronos weights: determinism per seed, output sanity, deadline."""

from __future__ import annotations

import time

import numpy as np
import pytest

from forecaster.engine import InferenceTimeout
from forecaster.schemas import ForecastRequest, prepare

from .conftest import body, finite, make_candles, needs_model

pytestmark = needs_model


def _req(n=128, pred_len=6, **kw):
    return ForecastRequest(**body(candles=make_candles(n), pred_len=pred_len, **kw))


def _run(engine, req, **over):
    prep = prepare(req, max_context=512, min_lookback=16, max_pred_len=256, max_sample_count=16)
    args = {
        "pred_len": req.pred_len,
        "sample_count": req.sample_count,
        "temperature": req.T,
        "top_p": req.top_p,
        "top_k": req.top_k,
        "seed": req.seed,
    }
    args.update(over)
    return engine.forecast(prep, **args)


def test_same_seed_is_bit_identical(real_engine):
    req = _req(seed=42)
    a, b = _run(real_engine, req), _run(real_engine, req)
    assert np.array_equal(a.mean, b.mean)
    assert np.array_equal(a.samples_close, b.samples_close)


def test_same_seed_identical_with_samples(real_engine):
    req = _req(seed=7, sample_count=4)
    a, b = _run(real_engine, req), _run(real_engine, req)
    assert np.array_equal(a.samples_close, b.samples_close)


def test_different_seed_differs(real_engine):
    a = _run(real_engine, _req(seed=1))
    b = _run(real_engine, _req(seed=2))
    assert not np.array_equal(a.mean, b.mean)


def test_output_shape_and_sanity(real_engine):
    req = _req(n=200, pred_len=10, sample_count=4, seed=3)
    out = _run(real_engine, req)
    assert out.mean.shape == (10, 6) and out.samples_close.shape == (4, 10)
    assert finite(out.mean.ravel())
    o, h, low, c = out.mean[:, 0], out.mean[:, 1], out.mean[:, 2], out.mean[:, 3]
    assert np.all(h >= np.maximum(o, c)) and np.all(low <= np.minimum(o, c))
    assert np.all(out.mean[:, 4:] >= 0)
    last_close = req.candles[-1].close
    assert np.all(np.abs(c / last_close - 1) < 0.2)  # not wildly off the synthetic series


def test_samples_are_not_all_identical(real_engine):
    out = _run(real_engine, _req(seed=5, sample_count=4))
    assert out.samples_close.std(axis=0).max() > 0


def test_full_context_window(real_engine):
    out = _run(real_engine, _req(n=500, pred_len=12, seed=9))  # 512 total
    assert out.mean.shape == (12, 6)


def test_expired_deadline_raises(real_engine):
    t0 = time.perf_counter()
    with pytest.raises(InferenceTimeout):
        _run(real_engine, _req(seed=1, pred_len=20), deadline=time.monotonic() - 1)
    assert time.perf_counter() - t0 < 5  # aborted at the first step, not after the full run


def test_http_roundtrip_real_model(real_engine, make_client):
    c = make_client(engine=real_engine)
    j = c.post("/forecast", json=body(pred_len=4, sample_count=3, seed=11)).json()
    j2 = c.post("/forecast", json=body(pred_len=4, sample_count=3, seed=11)).json()
    assert j["predicted"] == j2["predicted"] and j["quantiles"] == j2["quantiles"]
    assert len(j["quantiles"]) == 4


def test_cancel_event_aborts(real_engine):
    import threading

    ev = threading.Event()
    ev.set()
    with pytest.raises(InferenceTimeout):
        _run(real_engine, _req(seed=1, pred_len=20), cancel=ev)
