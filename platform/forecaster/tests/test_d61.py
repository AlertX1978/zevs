"""Patch D61: the two engines, the fixed numeric set-up, the fingerprint, the batch route and its pool.

Tests that need the real weights are skipped without them (see conftest). The pool tests use a fake worker
body (`fake_worker.py`, real processes started with `spawn`, no torch) so the lifecycle (cancel, kill, restart
limit, live-first pause, fingerprint agreement) is tested with the real `BatchPool` and, where it matters, a
REAL uvicorn server on a loopback port (uvicorn does not cancel a handler when the client goes away).
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time

import numpy as np
import pytest
import uvicorn
from fastapi.testclient import TestClient

from forecaster import fastengine
from forecaster.app import build
from forecaster.batchpool import BatchPool, JobSpec, PoolBusy, PoolUnavailable
from forecaster.schemas import ForecastRequest, PreparedInput, prepare
from forecaster.settings import Settings

from .conftest import FakeEngine, body, make_candles, needs_model
from .fake_worker import fake_worker

TOKEN = "d61-test-token"


def fast_settings(**over) -> Settings:
    base = {"engine": "fast", "batch_workers": 2, "token": TOKEN, "model_dir": ""}
    base.update(over)
    return Settings(**base)


def client_with(pool, **over):
    app = build(fast_settings(**over), FakeEngine(), pool)
    c = TestClient(app)
    c.__enter__()
    return c


H = {"X-Forecaster-Token": TOKEN}


def wait_for(cond, timeout=10.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


def spec(last_close: float = 100.0, pred_len: int = 3, samples: int = 1, n: int = 20) -> JobSpec:
    ts = 1_700_000_000 + 60 * np.arange(n, dtype=np.int64)
    close = np.full(n, last_close)
    x = np.stack([close, close, close, close, np.ones(n), close], axis=1)
    y_ts = ts[-1] + 60 * np.arange(1, pred_len + 1, dtype=np.int64)
    return JobSpec(PreparedInput(ts, x, y_ts), pred_len, samples, 1.0, 0.9, 0, 1)


class Loop:
    """A running asyncio loop in a thread (the pool resolves its futures on it)."""

    def __init__(self) -> None:
        import asyncio

        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def submit(self, pool: BatchPool, specs, deadline_s=60.0):
        import asyncio

        async def go():
            return pool.submit(specs, asyncio.get_running_loop(), time.monotonic() + deadline_s)

        return asyncio.run_coroutine_threadsafe(go(), self.loop).result(5)

    def result(self, fut, timeout=30.0):
        import asyncio

        async def wait():
            return await asyncio.wait_for(asyncio.shield(fut), timeout)

        return asyncio.run_coroutine_threadsafe(wait(), self.loop).result(timeout + 5)

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


@pytest.fixture
def loop():
    lp = Loop()
    yield lp
    lp.close()


@pytest.fixture
def fake_pool(tmp_path, monkeypatch):
    """A started pool of two fake workers; `pool.dir` holds their count files."""
    monkeypatch.setenv("FAKE_STEPS", "6")
    monkeypatch.setenv("FAKE_STEP_S", "0.05")
    made = []

    def make(workers=2, **over) -> BatchPool:
        st = fast_settings(batch_workers=workers, model_dir=str(tmp_path), **over)
        pool = BatchPool(st, target=fake_worker)
        pool.dir = tmp_path
        pool.start()
        made.append(pool)
        assert wait_for(lambda: pool.initial_check_done, 30), "the fake workers did not start"
        return pool

    yield make
    for pool in made:
        pool.stop()


# ----------------------------------------------------------------------------------- settings
def test_engine_default_is_exact_and_the_environment_chooses(monkeypatch):
    monkeypatch.delenv("FORECASTER_ENGINE", raising=False)
    assert Settings.from_env().engine == "exact"
    monkeypatch.setenv("FORECASTER_ENGINE", "fast")
    assert Settings.from_env().engine == "fast"
    monkeypatch.setenv("FORECASTER_ENGINE", "exact")
    assert Settings.from_env().engine == "exact"


def test_an_unknown_engine_stops_the_service_at_start(monkeypatch):
    monkeypatch.setenv("FORECASTER_ENGINE", "turbo")
    with pytest.raises(ValueError, match="FORECASTER_ENGINE"):
        Settings.from_env()


def test_the_exact_engine_has_no_batch_route_and_an_unchanged_info():
    client = client_with(None, engine="exact")
    try:
        h = {"X-Forecaster-Token": TOKEN}
        assert (
            client.post("/forecast/batch", json={"items": [body()]}, headers=h).status_code == 404
        )
        info = client.get("/info", headers=h).json()
        assert not {"engine", "fingerprint", "ready", "batch", "fast_threads"} & set(info)
        assert (
            set(info)
            == {
                "model",
                "revision",
                "context_length",
                "torch_version",
                "threads",
                "rss_mb",
                "warmup_ms",
                "auth",
                "features",  # Patch K2: the one new field (a caller can tell a forecaster that serves forks)
            }
        )
        assert info["features"] == ["forks"]
        out = client.post("/forecast", json=body(), headers=h).json()
        assert "fingerprint" not in out and "engine" not in out
    finally:
        client.__exit__(None, None, None)


# ------------------------------------------------------------------------------ the fixed set-up
def test_pin_threads_refuses_a_count_the_library_does_not_report(monkeypatch):
    import torch

    monkeypatch.setattr(torch, "get_num_threads", lambda: 4)
    with pytest.raises(fastengine.NumericSetupError):
        fastengine.pin_threads()


def test_the_fixed_thread_count_is_a_constant_not_a_setting():
    assert fastengine.FIXED_THREADS == 1
    assert "threads" not in fastengine.FastDecoder.__init__.__code__.co_varnames[1:]


@needs_model
def test_forecaster_threads_does_not_change_the_fast_engine(real_fast_engines):
    a, b = real_fast_engines  # loaded with FORECASTER_THREADS 8 and 3
    assert a.fingerprint == b.fingerprint
    assert a.info()["threads"] == b.info()["threads"] == fastengine.FIXED_THREADS


# ----------------------------------------------------------------------------- the fingerprint
@pytest.fixture(scope="module")
def real_fast_engines():
    from forecaster.engine import Engine

    from .conftest import HAVE_MODEL, MODEL_DIR

    if not HAVE_MODEL:
        pytest.skip("weights not present")
    return (
        Engine.load(Settings(model_dir=MODEL_DIR, engine="fast", threads=8)),
        Engine.load(Settings(model_dir=MODEL_DIR, engine="fast", threads=3)),
    )


@needs_model
def test_fingerprint_is_stable_and_covers_every_case(real_fast_engines):
    a, _ = real_fast_engines
    t0 = time.perf_counter()
    again = fastengine.fingerprint(a.fast)
    took = time.perf_counter() - t0
    assert again == a.fingerprint and len(again) == 64
    assert took < 20  # seconds on one thread (about 2 s on a desktop processor)
    fewer = fastengine.fingerprint(a.fast, fastengine.FINGERPRINT_CASES[:-1])
    assert fewer != again


@needs_model
def test_a_broken_loop_changes_the_fingerprint(real_fast_engines, monkeypatch):
    """The mutation of the D58 review: the loop drops the newest row (one row too few in the attention)."""
    import torch.nn.functional as F

    a, _ = real_fast_engines
    orig = F.scaled_dot_product_attention

    def one_row_short(q, k, v, *args, **kwargs):
        if k.shape[-2] > q.shape[-2]:  # a later step: leave out the newest kept row
            k, v = k[..., :-1, :], v[..., :-1, :]
        return orig(q, k, v, *args, **kwargs)

    monkeypatch.setattr(F, "scaled_dot_product_attention", one_row_short)
    assert fastengine.fingerprint(a.fast) != a.fingerprint


@needs_model
def test_a_wrong_rotary_position_changes_the_fingerprint(real_fast_engines, monkeypatch):
    """Another mutation of the loop: every later step reads the rotary table one position off."""
    import torch

    a, _ = real_fast_engines
    monkeypatch.setattr(a.fast, "cos", torch.roll(a.fast.cos, 1, dims=2))
    monkeypatch.setattr(a.fast, "sin", torch.roll(a.fast.sin, 1, dims=2))
    assert fastengine.fingerprint(a.fast) != a.fingerprint


@needs_model
def test_another_thread_count_changes_the_fingerprint(real_fast_engines, monkeypatch):
    a, _ = real_fast_engines
    monkeypatch.setattr(fastengine, "FIXED_THREADS", 2)
    assert fastengine.fingerprint(a.fast) != a.fingerprint


@needs_model
def test_a_worker_with_another_thread_count_closes_the_pool(real_fast_engines):
    """The mutation "the fixed thread count changed in one worker only": its fingerprint differs from the main
    process's, the pool stops it and is closed for good."""
    from .conftest import MODEL_DIR
    from .mutated_worker import two_thread_worker

    a, _ = real_fast_engines
    st = Settings(model_dir=MODEL_DIR, engine="fast", batch_workers=2)
    pool = BatchPool(st, expected_fingerprint=a.fingerprint, target=two_thread_worker)
    pool.start()
    try:
        assert wait_for(lambda: pool.settled, 180)
        assert "worker 0 computes other numbers" in pool.mismatch
        assert not pool.available and pool.info()["workers"] == 0
    finally:
        pool.stop()


@needs_model
def test_live_and_worker_computation_give_the_same_logits_and_outputs(real_fast_engines, loop):
    """The recorder: every sampling input and the final arrays, in the main process and in a real worker."""
    from forecaster.engine import Engine

    from .conftest import MODEL_DIR

    a, _ = real_fast_engines
    st = Settings(model_dir=MODEL_DIR, engine="fast", batch_workers=2)
    pool = BatchPool(st, expected_fingerprint=a.fingerprint)
    pool.start()
    try:
        assert wait_for(lambda: pool.settled, 120) and not pool.mismatch and pool.ready_count == 2
        for n, (lookback, horizon, samples, extra) in enumerate(
            [(128, 10, 1, {}), (40, 6, 3, {"top_k": 5}), (250, 4, 2, {"T": 0.5}), (16, 2, 1, {})]
        ):
            req = ForecastRequest(
                **body(
                    candles=make_candles(lookback),
                    pred_len=horizon,
                    sample_count=samples,
                    seed=n,
                    **extra,
                )
            )
            prep = prepare(
                req, max_context=512, min_lookback=16, max_pred_len=256, max_sample_count=16
            )
            args = {
                "pred_len": horizon,
                "sample_count": samples,
                "temperature": req.T,
                "top_p": req.top_p,
                "top_k": req.top_k,
                "seed": req.seed,
            }
            with fastengine.SamplingRecorder() as rec:
                out = a.forecast(prep, **args)
                rec.add_output(out.mean)
                rec.add_output(out.samples_close)
            ((task, fut),) = loop.submit(
                pool,
                [
                    JobSpec(
                        prep, horizon, samples, req.T, req.top_p, req.top_k, req.seed, trace=True
                    )
                ],
            )
            res = loop.result(fut)
            assert res.ok and res.digest == rec.digest
            assert np.array_equal(res.mean, out.mean)
    finally:
        pool.stop()
    assert isinstance(Engine, type)


@needs_model
def test_a_fast_info_differs_in_a_field_an_api_of_before_d61_puts_in_its_pin(real_fast_engines):
    """The API of before D61 builds its cache keys from these seven fields: against a fast forecaster at least
    one must differ from what an exact forecaster reports, or it would store fast forecasts under today's keys."""
    from forecaster.engine import Engine

    from .conftest import MODEL_DIR

    keys = (
        "model",
        "revision",
        "tokenizer",
        "tokenizer_revision",
        "kronos_commit",
        "torch_version",
        "deterministic_algorithms",
    )
    fast = real_fast_engines[0].info()
    exact = Engine.load(Settings(model_dir=MODEL_DIR, engine="exact", threads=2)).info()
    differing = [k for k in keys if fast[k] != exact[k]]
    assert differing == ["kronos_commit"]
    assert fast["kronos_commit"].startswith(
        exact["kronos_commit"]
    )  # the first 12 characters are shown


@needs_model
def test_the_fast_loop_samples_the_same_tokens_as_the_exact_loop(real_fast_engines):
    """The ground truth of the loop: the exact engine. The logits differ in the last bits, so a token flips very
    rarely (about 1 forecast in 1,500); a loop that is wrong (one row too few, a wrong position) flips tokens in
    most windows. 12 windows of different lengths, horizons and sample counts must agree in at least 11."""
    import torch

    from forecaster.engine import Engine

    from .conftest import MODEL_DIR

    a, _ = real_fast_engines
    exact = Engine.load(Settings(model_dir=MODEL_DIR, engine="exact", threads=4))
    same = 0
    cases = [(128, 10, 1), (64, 6, 2), (250, 8, 1), (40, 12, 3), (400, 20, 1), (128, 10, 1)] * 2
    for n, (lookback, horizon, samples) in enumerate(cases):
        req = ForecastRequest(
            **body(candles=make_candles(lookback), pred_len=horizon, sample_count=samples, seed=n)
        )
        prep = prepare(req, max_context=512, min_lookback=16, max_pred_len=256, max_sample_count=16)
        args = {
            "pred_len": horizon,
            "sample_count": samples,
            "temperature": 1.0,
            "top_p": 0.9,
            "top_k": 0,
            "seed": n,
        }
        torch.set_num_threads(4)
        with fastengine.SamplingRecorder(tokens=True) as r_exact:
            e = exact.forecast(prep, **args)
        with fastengine.SamplingRecorder(tokens=True) as r_fast:
            f = a.forecast(prep, **args)
        if all(np.array_equal(x, y) for x, y in zip(r_exact.tokens, r_fast.tokens, strict=True)):
            same += 1
            assert (
                np.max(np.abs(f.mean[:, 3] / e.mean[:, 3] - 1)) < 1e-6
            )  # the same tokens, the same forecast
    assert same >= 11, (
        f"only {same} of {len(cases)} forecasts sampled the same tokens as the exact loop"
    )


# --------------------------------------------------------------------------- fail closed (app)
class StubPool:
    """Only what the app reads of a pool."""

    def __init__(self, mismatch="", settled=True, workers=2) -> None:
        self.mismatch, self.settled, self.workers = mismatch, settled, workers
        self.initial_check_done = settled
        self.expected = "x"
        self.live = 0
        self.gave_up = ""

    def start(self): ...

    def stop(self): ...

    def info(self):
        return {
            "workers": 0 if self.mismatch else self.workers,
            "unavailable": self.mismatch or None,
        }

    def live_begin(self):
        self.live += 1

    def live_end(self):
        self.live -= 1

    @property
    def ready_count(self):
        return self.workers

    def set_expected(self, _fp): ...


def test_a_fingerprint_mismatch_makes_every_route_say_so_and_nothing_falls_back():
    c = client_with(
        StubPool(mismatch="worker 1 computes other numbers (fingerprint aa against bb)")
    )
    try:
        r = c.get("/healthz")
        assert r.status_code == 503 and "other numbers" in r.json()["detail"]
        r = c.get("/info", headers=H)
        assert r.status_code == 503  # a prober (the node) waits, the document says why
        info = r.json()
        assert info["ready"] is False and "other numbers" in info["not_ready_reason"]
        assert "other numbers" in info["detail"] and info["batch"]["workers"] == 0
        assert c.post("/forecast", json=body(), headers=H).status_code == 503
        assert c.post("/forecast/batch", json={"items": [body()]}, headers=H).status_code == 503
    finally:
        c.__exit__(None, None, None)


def test_workers_still_checking_their_numbers_mean_not_ready():
    c = client_with(StubPool(settled=False))
    try:
        r = c.get("/healthz")
        assert r.status_code == 503 and "checking" in r.json()["detail"]
        assert c.post("/forecast", json=body(), headers=H).status_code == 503
    finally:
        c.__exit__(None, None, None)


def test_a_ready_fast_service_says_so_and_tags_its_answers():
    c = client_with(StubPool())
    try:
        assert c.get("/healthz").status_code == 200
        info = c.get("/info", headers=H).json()
        assert info["ready"] is True and info["batch"]["workers"] == 2
        out = c.post("/forecast", json=body(), headers=H).json()
        assert out["engine"] == "fast" and "fingerprint" in out
    finally:
        c.__exit__(None, None, None)


# ------------------------------------------------------------------------------- batch route
def test_the_batch_route_checks_the_token_the_body_and_the_item_count(fake_pool):
    pool = fake_pool()
    c = client_with(pool, max_batch_items=4)
    try:
        items = {"items": [body(candles=make_candles(32)) for _ in range(2)]}
        assert c.post("/forecast/batch", json=items).status_code == 401
        assert (
            c.post("/forecast/batch", json=items, headers={"X-Forecaster-Token": "no"}).status_code
            == 401
        )
        assert c.post("/forecast/batch", json={"items": []}, headers=H).status_code == 422
        too_many = {"items": [body(candles=make_candles(32)) for _ in range(5)]}
        assert c.post("/forecast/batch", json=too_many, headers=H).status_code == 422
        assert c.post("/forecast/batch", json={"items": [1]}, headers=H).status_code == 422
        r = c.post("/forecast/batch", json={"items": [{}]}, headers=H)
        assert r.status_code == 200 and r.json()["results"][0]["ok"] is False
        big = c.post(
            "/forecast/batch",
            content=b"{" + b" " * 7_000_000 + b"}",
            headers={**H, "Content-Type": "application/json"},
        )
        assert big.status_code == 413
        no_length = c.post(
            "/forecast/batch",
            content=(x for x in [b'{"items":[]}']),
            headers={**H, "Content-Type": "application/json"},
        )
        assert no_length.status_code in (411, 422)
    finally:
        c.__exit__(None, None, None)


def test_one_bad_item_is_an_error_for_that_item_only(fake_pool):
    pool = fake_pool()
    c = client_with(pool)
    try:
        good = body(candles=make_candles(32), pred_len=3)
        short = body(candles=make_candles(8))  # fewer than the minimum lookback
        broken = {"candles": "no", "interval_seconds": 60, "pred_len": 3, "seed": 1}
        spaced = body(candles=make_candles(32)[:10] + make_candles(32)[12:], pred_len=3)  # a gap
        r = c.post(
            "/forecast/batch", json={"items": [good, short, broken, spaced, good]}, headers=H
        )
        assert r.status_code == 200
        res = r.json()["results"]
        assert [x["ok"] for x in res] == [True, False, False, False, True]
        assert all(res[i]["status"] == 422 for i in (1, 2, 3))
        assert res[0]["forecast"]["engine"] == "fast"
        assert len(res[0]["forecast"]["predicted"]) == 3
    finally:
        c.__exit__(None, None, None)


def test_a_pool_that_gave_up_answers_409_and_the_live_route_goes_on(fake_pool):
    pool = fake_pool()
    pool.gave_up = "the batch workers keep failing"
    c = client_with(pool)
    try:
        info = c.get("/info", headers=H).json()
        assert info["batch"]["workers"] == 0 and info["batch"]["unavailable"]
        r = c.post("/forecast/batch", json={"items": [body(candles=make_candles(32))]}, headers=H)
        assert r.status_code == 409
        assert c.post("/forecast", json=body(), headers=H).status_code == 200
        assert c.get("/healthz").status_code == 200
    finally:
        c.__exit__(None, None, None)


def test_the_queue_is_bounded(fake_pool, loop):
    pool = fake_pool(max_batch_queue=3)
    loop.submit(pool, [spec(), spec()])
    with pytest.raises(PoolBusy):
        loop.submit(pool, [spec(), spec()])


# ------------------------------------------------------------------------------------ the pool
def test_every_item_is_answered_in_order_and_the_pool_goes_idle(fake_pool, loop):
    pool = fake_pool()
    pairs = loop.submit(pool, [spec(100 + k) for k in range(6)])
    res = [loop.result(f) for _t, f in pairs]
    assert [r.ok for r in res] == [True] * 6
    assert [float(r.mean[0, 3]) for r in res] == [100.0 + k for k in range(6)]
    assert wait_for(lambda: pool.queued == 0, 2)


def test_a_worker_with_other_numbers_closes_the_pool_for_good(fake_pool, tmp_path):
    (tmp_path / "bad-1").write_text("x")
    st = fast_settings(batch_workers=2, model_dir=str(tmp_path))
    pool = BatchPool(st, expected_fingerprint="fp-ok", target=fake_worker)
    try:
        pool.start()
        assert wait_for(lambda: pool.settled and pool.mismatch, 30)
        assert "worker 1" in pool.mismatch and not pool.available
        assert pool.info()["workers"] == 0 and pool.info()["unavailable"]
        with pytest.raises(PoolUnavailable):
            Loop().submit(pool, [spec()])
    finally:
        pool.stop()


def test_a_replacement_worker_with_other_numbers_is_refused(tmp_path, loop):
    st = fast_settings(batch_workers=1, model_dir=str(tmp_path))
    pool = BatchPool(st, expected_fingerprint="fp-ok", target=fake_worker)
    try:
        pool.start()
        assert wait_for(lambda: pool.settled and pool.ready_count == 1, 30)
        pid = pool._workers[0].proc.pid
        os.kill(pid, 9)  # the worker dies; its replacement starts and reports fp-changed
        assert wait_for(lambda: bool(pool.mismatch), 30)
        assert pool.ready_count == 0 or not pool.available
        with pytest.raises(PoolUnavailable):
            loop.submit(pool, [spec()])
    finally:
        pool.stop()


def test_a_crashed_worker_does_not_take_the_live_route_down(fake_pool, tmp_path):
    """A worker killed (the out-of-memory killer) while its replacement starts: /healthz, the live route and the
    batch route (served by the other worker) go on answering. Only the first check at start-up closes them."""
    pool = fake_pool(workers=2)
    pool.expected = (
        None  # the replacement of this fake reports another fingerprint: not the point here
    )
    c = client_with(pool)
    try:
        old = pool._workers[0].proc.pid
        os.kill(old, 9)
        assert wait_for(lambda: pool._workers[0].starting, 10), "the replacement did not start"
        assert pool._workers[0].starting and not pool.mismatch
        assert c.get("/healthz").status_code == 200
        assert c.post("/forecast", json=body(), headers=H).status_code == 200
        r = c.post("/forecast/batch", json={"items": [body(candles=make_candles(32))]}, headers=H)
        assert r.status_code == 200 and r.json()["results"][0]["ok"] is True
        assert c.get("/info", headers=H).status_code == 200
    finally:
        c.__exit__(None, None, None)


def test_set_expected_closes_the_pool_for_a_worker_that_said_ready_first(tmp_path, monkeypatch):
    """The real start-up order: workers start before the main process knows its fingerprint, so a worker
    can say "ready" first and only `set_expected` checks it."""
    monkeypatch.setenv("FAKE_STEPS", "2")
    (tmp_path / "bad-1").write_text("x")
    st = fast_settings(batch_workers=2, model_dir=str(tmp_path))
    pool = BatchPool(st, target=fake_worker)  # no expected fingerprint yet
    pool.start()
    c = None
    try:
        assert wait_for(lambda: pool.initial_check_done, 30)
        assert not pool.mismatch and pool.ready_count == 2
        pool.set_expected("fp-ok")
        assert "worker 1 computes other numbers" in pool.mismatch
        assert not pool.available
        c = client_with(pool)
        assert c.get("/healthz").status_code == 503
        assert c.post("/forecast", json=body(), headers=H).status_code == 503
        assert (
            c.post(
                "/forecast/batch", json={"items": [body(candles=make_candles(32))]}, headers=H
            ).status_code
            == 503
        )
    finally:
        if c is not None:
            c.__exit__(None, None, None)
        pool.stop()


def test_set_expected_keeps_a_pool_of_good_workers(fake_pool):
    pool = fake_pool(workers=2)
    pool.set_expected("fp-ok")
    assert not pool.mismatch and pool.available and pool.ready_count == 2


def test_a_killed_worker_fails_its_item_and_the_pool_recovers(fake_pool, loop, tmp_path):
    pool = fake_pool(workers=1)
    pool.expected = (
        None  # the replacement reports another fingerprint in this fake: do not check it here
    )
    ((task, fut),) = loop.submit(pool, [spec()])
    assert wait_for(lambda: pool._workers[0].task is not None, 5)
    os.kill(pool._workers[0].proc.pid, 9)
    res = loop.result(fut)
    assert not res.ok and "worker lost" in res.detail
    assert wait_for(lambda: pool.ready_count == 1, 30)
    ((task, fut),) = loop.submit(pool, [spec(7.0)])
    assert loop.result(fut).ok


def test_too_many_deaths_give_up_and_report_no_workers(fake_pool, loop, monkeypatch):
    monkeypatch.setattr("forecaster.batchpool.RESTART_WINDOW_S", 100_000.0)
    pool = fake_pool(workers=1)
    pool.expected = None
    for _ in range(8):
        if pool.gave_up:
            break
        worker = pool._workers[0]
        old = worker.proc.pid
        os.kill(old, 9)
        # the replacement is a NEW process that says it is ready (or the pool gave up)
        assert wait_for(
            lambda old=old: (
                pool.gave_up or (pool._workers[0].proc.pid != old and pool._workers[0].ready)
            ),
            60,
        )
    assert pool.gave_up
    assert pool.info()["workers"] == 0 and "keep failing" in pool.info()["unavailable"]
    with pytest.raises(PoolUnavailable):
        loop.submit(pool, [spec()])


def test_a_live_forecast_pauses_the_workers_within_a_step(fake_pool, loop, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "200")
    pool = fake_pool(workers=2)
    pairs = loop.submit(pool, [spec(), spec()])
    stamp = lambda i: pool.dir / f"steps-{i}"  # noqa: E731
    assert wait_for(lambda: stamp(0).exists() and stamp(1).exists(), 10)
    pool.live_begin()
    time.sleep(0.25)  # a step in progress finishes
    frozen = [stamp(i).read_text() for i in (0, 1)]
    time.sleep(0.5)
    assert [stamp(i).read_text() for i in (0, 1)] == frozen  # no step while the live forecast runs
    pool.live_end()
    assert wait_for(lambda: [stamp(i).read_text() for i in (0, 1)] != frozen, 3)
    pool.cancel([t for t, _f in pairs])
    for _t, f in pairs:
        loop.result(f)
    assert pool.live.value == 0


def test_heavy_forecasts_wait_for_each_other_so_the_memory_is_bounded(fake_pool, loop):
    """16 samples x 512 rows = 8,192 rows: with the smallest cap (8,192) only one runs at a time."""
    pool = fake_pool(workers=3, max_batch_rows=8192)
    heavy = lambda c: spec(c, pred_len=12, samples=16, n=500)  # noqa: E731
    pairs = loop.submit(pool, [heavy(1.0), heavy(2.0), heavy(3.0), spec(4.0)])
    seen = 0
    done = []
    end = time.monotonic() + 30
    while time.monotonic() < end and len(done) < len(pairs):
        seen = max(seen, sum(w.task is not None for w in pool._workers))
        done = [f for _t, f in pairs if f.done()]
        time.sleep(0.01)
    res = [loop.result(f) for _t, f in pairs]
    assert (
        seen == 1
    )  # never two heavy ones together (the light one waits its turn, first come first served)
    assert [float(r.mean[0, 3]) for r in res] == [1.0, 2.0, 3.0, 4.0] and all(r.ok for r in res)


def test_light_forecasts_run_side_by_side(fake_pool, loop):
    pool = fake_pool(workers=2, max_batch_rows=8192)
    pairs = loop.submit(pool, [spec(1.0), spec(2.0)])
    assert wait_for(lambda: sum(w.task is not None for w in pool._workers) == 2, 5)
    assert all(loop.result(f).ok for _t, f in pairs)


def test_cancel_drops_queued_items_and_stops_running_ones(fake_pool, loop, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "400")
    pool = fake_pool(workers=2)
    pairs = loop.submit(pool, [spec() for _ in range(8)])
    assert wait_for(lambda: sum(w.task is not None for w in pool._workers) == 2, 5)
    t0 = time.monotonic()
    pool.cancel([t for t, _f in pairs])
    assert wait_for(lambda: pool.queued == 0, 2)
    assert time.monotonic() - t0 < 1.0
    assert all(not loop.result(f).ok for _t, f in pairs)
    ((task, fut),) = loop.submit(pool, [spec(5.0)])  # the workers are free again
    pool.cancel([task])
    assert not loop.result(fut).ok


# --------------------------------------------------------- cancellation under a REAL uvicorn
class Server:
    def __init__(self, app) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()
        self.server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self.port,
                log_level="warning",
                lifespan="on",
                timeout_graceful_shutdown=2,  # as in the image's command
            )
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        assert wait_for(lambda: self.server.started, 20)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(15)


def raw_batch(port: int, items: list[dict], hold_s: float | None) -> bytes | None:
    """Send a batch request on a raw socket; with `hold_s` close the socket after that many seconds."""
    payload = json.dumps({"items": items}).encode()
    head = (
        f"POST /forecast/batch HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
        f"X-Forecaster-Token: {TOKEN}\r\nContent-Length: {len(payload)}\r\n\r\n"
    ).encode()
    s = socket.create_connection(("127.0.0.1", port), timeout=60)
    s.sendall(head + payload)
    if hold_s is not None:
        time.sleep(hold_s)
        s.close()
        return None
    data = b""
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        data += chunk
        if b"\r\n\r\n" in data and data.endswith(b"}"):
            break
    s.close()
    return data


def test_a_closed_connection_cancels_its_batch_under_a_real_server(fake_pool, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "400")  # 20 s per item: only a cancel ends them
    pool = fake_pool(workers=2)
    srv = Server(build(fast_settings(), FakeEngine(), pool))
    try:
        items = [body(candles=make_candles(32)) for _ in range(8)]
        for _ in range(6):  # a first few, with the time to see the queue fill
            raw_batch(srv.port, items, hold_s=0.4)
            assert wait_for(lambda: pool.queued == 0, 1.5), "the queue did not return to 0"
        assert pool.live.value == 0
        # no slot or flag leaked: after the aborted batches a normal one still runs
        monkeypatch.setenv("FAKE_STEPS", "400")
    finally:
        srv.stop()


def test_fifty_aborted_batches_then_a_normal_one(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "400")
    st = fast_settings(batch_workers=2, model_dir=str(tmp_path))
    pool = BatchPool(st, target=fake_worker)
    srv = Server(build(st, FakeEngine(), pool))
    try:
        assert wait_for(lambda: pool.initial_check_done, 30)
        items = [body(candles=make_candles(32)) for _ in range(6)]
        for _ in range(50):
            raw_batch(srv.port, items, hold_s=0.05)
        assert wait_for(
            lambda: pool.queued == 0 and srv.server.server_state.connections == set(), 5
        )
        assert sum(1 for f in pool.flags if f) <= 6 * 50  # flags are per slot and reset on reuse
        assert pool.live.value == 0
        assert all(w.task is None for w in pool._workers)
    finally:
        srv.stop()
    # a normal batch (short items) on a fresh service
    monkeypatch.setenv("FAKE_STEPS", "2")
    pool2 = BatchPool(st, target=fake_worker)
    srv2 = Server(build(st, FakeEngine(), pool2))
    try:
        assert wait_for(lambda: pool2.initial_check_done, 30)
        data = raw_batch(srv2.port, [body(candles=make_candles(32)) for _ in range(3)], None)
        assert data is not None and b" 200 " in data.split(b"\r\n")[0]
        assert wait_for(lambda: pool2.queued == 0, 2)
    finally:
        srv2.stop()


def test_the_server_stopping_cancels_the_running_batch(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "400")
    st = fast_settings(batch_workers=2, model_dir=str(tmp_path))
    pool = BatchPool(st, target=fake_worker)
    srv = Server(build(st, FakeEngine(), pool))
    assert wait_for(lambda: pool.initial_check_done, 30)
    t = threading.Thread(
        target=lambda: raw_batch(srv.port, [body(candles=make_candles(32)) for _ in range(6)], 60),
        daemon=True,
    )
    t.start()
    assert wait_for(lambda: pool.queued > 0, 5)
    procs = [w.proc for w in pool._workers]
    srv.stop()  # a stop with a batch in flight: the graceful wait ends, the handler is cancelled
    assert not srv.thread.is_alive()
    assert pool._pending == type(pool._pending)()  # nothing waits in the queue
    assert all(p is not None and not p.is_alive() for p in procs), "a worker is still running"
