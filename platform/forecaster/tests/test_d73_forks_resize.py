"""Patch D73: the number of Kronos forks kept in memory can be changed while the forecaster runs.

No weights needed: forks are folders in a fake lab, the registry gets a fake loader (as in test_k2_forks). The
real-weights part (the numbers do not change) is at the end and is skipped without the weights volume.
"""

from __future__ import annotations

import threading
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from forecaster import settings as settings_mod
from forecaster.app import build
from forecaster.batchpool import BatchPool, JobSpec
from forecaster.forks import ForkRegistry
from forecaster.settings import Settings, forks_ceiling

from .conftest import FakeEngine, body
from .test_k2_forks import (
    FID,
    WEIGHTS,
    FakeFork,
    H,
    Lab,
    ref_of,
    registry,
    wait_for,
)

URL = "/settings/forks-in-memory"


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


def three_forks(folder: Lab) -> list[str]:
    names = ((b"one", "fk-00000001"), (b"two", "fk-00000002"), (b"three", "fk-00000003"))
    out = []
    for weights, fid in names:
        folder.fork(fid, weights=weights)
        out.append(ref_of(fid, weights))
    return out


def client(folder: Lab, engine=None, reg=None, **over) -> TestClient:
    st = folder.settings(forks_ceiling=over.pop("forks_ceiling", 2), **over)
    app = build(st, engine or FakeEngine(), None, forks=reg)
    c = TestClient(app)
    c.__enter__()
    return c


# ------------------------------------------------------------------------------------------ the cache
def test_a_smaller_number_drops_the_least_recently_used_forks_at_once(lab):
    r1, r2, r3 = three_forks(lab)
    reg = registry(lab, limit=3)
    for ref in (r1, r2, r3, r1):  # r2 is now the least recently used, then r3, then r1
        reg.get(ref)
    assert reg.loaded() == [r2, r3, r1]
    assert reg.set_limit(2) == [r2]
    assert reg.loaded() == [r3, r1]
    assert reg.set_limit(1) == [r3]
    assert reg.loaded() == [r1]
    assert reg.limit == 1


def test_a_larger_number_keeps_every_loaded_fork_and_lets_more_in(lab):
    r1, r2, r3 = three_forks(lab)
    reg = registry(lab, limit=1)
    reg.get(r1)
    assert reg.set_limit(2) == []
    assert reg.loaded() == [r1]
    reg.get(r2)
    assert reg.loaded() == [r1, r2]
    assert reg.built == [r1, r2]  # r1 was not loaded again
    reg.get(r3)  # room for two only: the least recently used goes
    assert reg.loaded() == [r2, r3]


def test_the_number_never_goes_below_one(lab):
    reg = registry(lab, limit=2)
    for bad in (0, -5):
        reg.set_limit(bad)
        assert reg.limit == 1


def test_a_fork_that_is_loading_while_the_number_shrinks_is_trimmed_when_it_arrives(lab):
    r1, r2, _ = three_forks(lab)
    st = lab.settings()
    gate, started = threading.Event(), threading.Event()

    def build_fork(rec):
        if rec.ref == r2:
            started.set()
            assert gate.wait(10)
        return FakeFork(st, rec)

    reg = ForkRegistry(st, build=build_fork, limit=2)
    reg.get(r1)
    got: list = []
    t = threading.Thread(target=lambda: got.append(reg.get(r2)))
    t.start()
    assert started.wait(10)
    assert reg.set_limit(1) == []  # r1 alone fits; r2 is not in the cache yet
    gate.set()
    t.join(10)
    assert got and reg.loaded() == [r2]  # the new fork stays: it is the most recently used
    assert reg.limit == 1


def test_many_requests_while_the_number_changes_never_break_or_overfill_it(lab):
    refs = three_forks(lab)
    reg = registry(lab, limit=2)
    errors: list[Exception] = []
    stop = threading.Event()

    def asker(n: int) -> None:
        i = n
        while not stop.is_set():
            try:
                eng = reg.get(refs[i % 3])
                assert eng.record.ref == refs[i % 3]
            except Exception as exc:  # pragma: no cover - the test fails below
                errors.append(exc)
            i += 1

    def resizer() -> None:
        for k in range(200):
            reg.set_limit(1 + (k % 3))
            time.sleep(0.001)

    threads = [threading.Thread(target=asker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    r = threading.Thread(target=resizer)
    r.start()
    r.join(30)
    stop.set()
    for t in threads:
        t.join(10)
    assert errors == []
    reg.set_limit(2)
    assert len(reg.loaded()) <= 2


# ------------------------------------------------------------------------------------------- the route
def test_the_route_needs_the_token(lab):
    c = client(lab)
    try:
        assert c.put(URL, json={"count": 2}).status_code == 401
        assert (
            c.put(URL, json={"count": 2}, headers={"X-Forecaster-Token": "wrong"}).status_code
            == 401
        )
        assert c.get(URL, headers=H).json()["limit"] == 1  # nothing changed
        assert c.put(URL, json={"count": 2}, headers=H).status_code == 200
    finally:
        c.__exit__(None, None, None)


@pytest.mark.parametrize(
    "bad", [0, -1, 3, 8, 99, "2", 2.0, True, None, [], {}, {"count": 2, "extra": 1}]
)
def test_a_number_outside_the_range_or_of_the_wrong_kind_is_refused(lab, bad):
    c = client(lab)
    try:
        payload = bad if isinstance(bad, dict) else {"count": bad}
        r = c.put(URL, json=payload, headers=H)
        assert r.status_code == 422, (bad, r.text)
        assert c.get(URL, headers=H).json()["limit"] == 1
    finally:
        c.__exit__(None, None, None)


def test_a_refusal_says_the_most_it_allows_in_plain_words(lab):
    c = client(lab)
    try:
        detail = c.put(URL, json={"count": 3}, headers=H).json()["detail"]
        assert detail["code"] == "forks_too_many" and detail["max"] == 2
        assert "between 1 and 2" in detail["message"] and "not allowed" in detail["message"]
        assert c.put(URL, json={"count": 0}, headers=H).json()["detail"]["code"] == "forks_too_few"
    finally:
        c.__exit__(None, None, None)


def test_shrinking_through_the_route_drops_the_least_recently_used_fork(lab):
    r1, r2, _ = three_forks(lab)
    reg = registry(lab, limit=2)
    reg.get(r1)
    reg.get(r2)
    reg.get(r1)  # r2 is the least recently used
    c = client(lab, reg=reg)
    try:
        assert c.get(URL, headers=H).json() == {
            "limit": 2,
            "max": 2,
            "env_default": 1,
            "loaded": 2,
        }
        r = c.put(URL, json={"count": 1}, headers=H)
        assert r.status_code == 200, r.text
        doc = r.json()
        assert doc["evicted"] == [r2] and doc["limit"] == 1 and doc["loaded"] == 1
        assert reg.loaded() == [r1]
        # growing keeps what is loaded
        assert c.put(URL, json={"count": 2}, headers=H).json()["evicted"] == []
        assert reg.loaded() == [r1]
        assert c.get(URL, headers=H).json()["limit"] == 2
    finally:
        c.__exit__(None, None, None)


def test_concurrent_resizes_and_fork_requests_through_the_route(lab):
    r1, r2, r3 = three_forks(lab)
    reg = registry(lab, limit=2)
    c = client(lab, reg=reg)
    errors: list[str] = []

    def resize(n: int) -> None:
        for k in range(15):
            r = c.put(URL, json={"count": 1 + ((n + k) % 2)}, headers=H)
            if r.status_code != 200:
                errors.append(r.text)

    def resolve(ref: str) -> None:
        for _ in range(10):
            r = c.get("/models/resolve", params={"model": ref}, headers=H)
            if r.status_code != 200:
                errors.append(r.text)

    try:
        threads = [threading.Thread(target=resize, args=(n,)) for n in range(2)]
        threads += [threading.Thread(target=resolve, args=(ref,)) for ref in (r1, r2, r3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        assert errors == []
        assert len(reg.loaded()) <= reg.limit
    finally:
        c.__exit__(None, None, None)


def test_base_forecasts_do_not_change_when_the_number_changes(lab):
    c = client(lab)
    try:
        before = c.post("/forecast", json=body(), headers=H).json()
        c.put(URL, json={"count": 2}, headers=H)
        c.put(URL, json={"count": 1}, headers=H)
        after = c.post("/forecast", json=body(), headers=H).json()
        before.pop("elapsed_ms", None), after.pop("elapsed_ms", None)
        before.pop("queue_ms", None), after.pop("queue_ms", None)
        assert before == after
    finally:
        c.__exit__(None, None, None)


def test_info_is_exactly_what_it_was_and_the_forks_have_their_own_route(lab):
    c = client(lab)
    try:
        info = c.get("/info", headers=H).json()
        assert info["features"] == ["forks"]
        assert "forks" not in info  # /info and every model pin stay exactly as they were
        assert {"model", "revision", "context_length", "torch_version", "threads", "auth"} <= set(
            info
        )
        doc = c.get(URL, headers=H).json()
        assert set(doc) == {"limit", "max", "env_default", "loaded"}
        assert c.get(URL).status_code == 401  # the token is needed to read it too
    finally:
        c.__exit__(None, None, None)


# --------------------------------------------------------------------------------- the batch workers
def limit_worker(
    idx, conn, settings, flags, live, forks_limit
) -> None:  # pragma: no cover - subprocess
    """A stand-in worker that answers with the shared fork limit it can see (as the real one applies it)."""
    conn.send(("ready", idx, "fp-ok"))
    while True:
        try:
            msg = conn.recv()
        except (EOFError, OSError):
            return
        if msg is None:
            return
        seq, _slot, spec, _deadline = msg
        mean = np.full((spec.pred_len, 6), float(forks_limit.value))
        conn.send(("done", seq, mean, np.tile(mean[:, 3], (spec.sample_count, 1)), 1.0, ""))


def test_the_workers_see_the_new_number_and_so_does_a_worker_started_later(lab):
    from forecaster.schemas import ForecastRequest, prepare

    st = lab.settings(engine="fast", batch_workers=2, forks_in_memory=1)
    pool = BatchPool(st, target=limit_worker)
    app = build(st, FakeEngine(), pool, forks=ForkRegistry(st, build=lambda rec: FakeFork(st, rec)))
    with TestClient(app) as c:
        assert wait_for(lambda: pool.initial_check_done)

        def seen() -> float:
            req = ForecastRequest.model_validate(body())
            prep = prepare(
                req, max_context=512, min_lookback=16, max_pred_len=256, max_sample_count=16
            )
            spec = JobSpec(prep, 5, 1, 1.0, 0.9, 0, 1)
            import asyncio

            async def go():
                loop = asyncio.get_running_loop()
                pairs = pool.submit([spec], loop, time.monotonic() + 30)
                return await pairs[0][1]

            return float(asyncio.run(go()).mean[0, 0])

        assert seen() == 1.0
        assert c.put(URL, json={"count": 2}, headers=H).status_code == 200
        assert pool.forks_limit.value == 2
        assert seen() == 2.0


def test_a_worker_body_with_five_arguments_still_starts(lab):
    from .fake_worker import fake_worker

    st = lab.settings(engine="fast", batch_workers=1)
    pool = BatchPool(st, target=fake_worker)
    pool.start()
    try:
        assert wait_for(lambda: pool.initial_check_done)
        assert pool.ready_count == 1
    finally:
        pool.stop()


# --------------------------------------------------------------------------------------- the ceiling
def test_the_ceiling_follows_the_memory_limit_with_the_measured_numbers():
    assert forks_ceiling(6144) == 2  # the 6 GB of the compose file
    assert forks_ceiling(None) == 2  # no limit readable: the value for 6 GB
    assert forks_ceiling(4096) == 1  # never below one
    assert forks_ceiling(1024) == 1
    assert forks_ceiling(8192) > forks_ceiling(6144)
    assert forks_ceiling(1 << 20) == settings_mod.HARD_MAX_FORKS  # never above the old range
    # a bigger batch limit takes memory away from the forks
    assert forks_ceiling(8192, 40_000) <= forks_ceiling(8192, 20_000)


def test_the_environment_number_is_kept_inside_the_ceiling(monkeypatch):
    monkeypatch.setattr(settings_mod, "container_mem_limit_mb", lambda: 6144.0)
    monkeypatch.setenv("FORECASTER_FORKS_IN_MEMORY", "8")
    st = Settings.from_env()
    assert (st.forks_in_memory, st.forks_ceiling) == (2, 2)
    monkeypatch.setenv("FORECASTER_FORKS_IN_MEMORY", "0")
    assert Settings.from_env().forks_in_memory == 1
    monkeypatch.delenv("FORECASTER_FORKS_IN_MEMORY")
    assert Settings.from_env().forks_in_memory == 1  # the default is unchanged
    monkeypatch.setattr(settings_mod, "container_mem_limit_mb", lambda: 12288.0)
    monkeypatch.setenv("FORECASTER_FORKS_IN_MEMORY", "3")
    assert Settings.from_env().forks_in_memory == 3


def test_the_memory_limit_is_read_from_the_cgroup_or_is_none(tmp_path, monkeypatch):
    import builtins

    real_open = builtins.open
    f = tmp_path / "memory.max"

    def fake_open(path, *a, **k):
        if path == "/sys/fs/cgroup/memory.max":
            return real_open(f, *a, **k)
        raise FileNotFoundError(path)

    monkeypatch.setattr(builtins, "open", fake_open)
    f.write_text("6442450944\n")
    assert settings_mod.container_mem_limit_mb() == 6144.0
    f.write_text("max\n")
    assert settings_mod.container_mem_limit_mb() is None


def test_the_forecaster_service_default_still_keeps_one_fork(lab):
    assert Settings().forks_in_memory == 1
    assert Settings().forks_ceiling == 2
    assert WEIGHTS and FID  # the helpers of the K2 tests are in use


def test_missing_model_files_are_said_in_plain_words_with_no_command(tmp_path):
    from forecaster.engine import Engine, ModelNotReady

    with pytest.raises(ModelNotReady) as exc:
        Engine.load(Settings(model_dir=str(tmp_path)))
    text = str(exc.value)
    assert "the model files are not installed" in text
    assert "docker" not in text and "--profile" not in text and "forecaster-download" not in text


# ------------------------------------------------------------------------------ an idle batch worker
class _Registry:
    """What `next_message` needs of a registry: a limit and a way to change it."""

    def __init__(self, limit, changed):
        self.limit, self.changed, self.calls = limit, changed, []

    def set_limit(self, count):
        self.calls.append(count)
        self.limit = count
        self.changed.set()


def test_an_idle_worker_applies_the_new_number_without_waiting_for_a_job():
    import multiprocessing as mp

    from forecaster.batchpool import next_message

    ctx = mp.get_context("spawn")
    parent, child = ctx.Pipe(duplex=True)
    shared = ctx.RawValue("i", 2)
    changed = threading.Event()
    registry = _Registry(2, changed)
    got = []
    t = threading.Thread(
        target=lambda: got.append(next_message(child, registry, shared, poll_s=0.02)),
        daemon=True,
    )
    t.start()
    try:
        assert not changed.wait(0.2)  # same number: nothing happens while idle
        shared.value = 1  # the main process lowers it; no job is sent
        assert changed.wait(5), "an idle worker did not apply the new number"
        assert registry.calls == [1] and t.is_alive()  # still idle, still waiting for a job
    finally:
        parent.send(("job",))  # lets the thread end, whatever happened above
    t.join(5)
    assert got == [("job",)]


def test_a_worker_applies_a_change_that_arrives_with_a_job_too():
    import multiprocessing as mp

    from forecaster.batchpool import next_message

    ctx = mp.get_context("spawn")
    parent, child = ctx.Pipe(duplex=True)
    shared = ctx.RawValue("i", 2)
    registry = _Registry(2, threading.Event())
    parent.send(("job",))
    shared.value = 1
    assert next_message(child, registry, shared, poll_s=0.02) == ("job",)
    assert registry.calls == [1]
