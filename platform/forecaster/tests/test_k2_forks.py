"""Patch K2: Kronos forks in the forecaster (no weights needed; test_fork_files.py runs a real, tiny model).

A fork is a folder in a fake lab directory. The registry is given a fake loader, so no torch model is read.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from forecaster import forks as forks_mod
from forecaster.app import build
from forecaster.batchpool import BatchPool
from forecaster.download_models import KRONOS_COMMIT, PINNED
from forecaster.forks import ForkEngine, ForkRefused, ForkRegistry, parse_ref, read_fork
from forecaster.settings import Settings

from .conftest import FakeEngine, body
from .fake_fork_worker import fake_fork_worker

BASE_CFG = {"d_model": 512, "n_layers": 8}
FID = "fk-1a2b3c4d"
WEIGHTS = b"fork weights of the test"
TOKEN = "k2-test-token"
H = {"X-Forecaster-Token": TOKEN}


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def ref_of(fid: str = FID, weights: bytes = WEIGHTS) -> str:
    return f"{fid}:{sha(weights)[:16]}"


class Lab:
    def __init__(self, tmp: Path) -> None:
        self.models = tmp / "models"
        self.lab = tmp / "lab"
        (self.models / PINNED["model"]["dir"]).mkdir(parents=True)
        (self.models / PINNED["model"]["dir"] / "config.json").write_text(json.dumps(BASE_CFG))
        (self.lab / "forks").mkdir(parents=True)

    def settings(self, **over) -> Settings:
        kw = {
            "model_dir": str(self.models),
            "lab_dir": str(self.lab),
            "token": TOKEN,
            "engine": "exact",
        }
        kw.update(over)
        return Settings(**kw)

    def fork(self, fid: str = FID, *, weights: bytes = WEIGHTS, **over) -> Path:
        d = self.lab / "forks" / fid
        d.mkdir(parents=True, exist_ok=True)
        (d / "model.safetensors").write_bytes(weights)
        (d / "config.json").write_text(json.dumps(BASE_CFG))
        meta = {
            "schema": 1,
            "id": fid,
            "name": "My fork",
            "parent": "base",
            "kind": "predictor",
            "state": "ready",
            "tokenizer": {
                "mode": "frozen",
                "repo": PINNED["tokenizer"]["repo"],
                "revision": PINNED["tokenizer"]["revision"],
            },
            "base_model": {
                "repo": PINNED["model"]["repo"],
                "revision": PINNED["model"]["revision"],
            },
            "kronos_commit": KRONOS_COMMIT,
            "weights": {"file": "model.safetensors", "sha256": sha(weights), "bytes": len(weights)},
            "trained_ranges": {"BTCUSDT": {"1h": [[100, 200], [300, 400]]}},
            "checked_ranges": {"ETHUSDT": {"5m": [[150, 250], [400, 500]]}},
            "finished": 1_760_000_000,
        }
        meta.update(over)
        (d / "fork.json").write_text(json.dumps(meta))
        return d

    def edit_meta(self, fid: str = FID, **over) -> None:
        p = self.lab / "forks" / fid / "fork.json"
        meta = json.loads(p.read_text())
        meta.update(over)
        p.write_text(json.dumps(meta))


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


class FakeFork(ForkEngine):
    """A fork engine with no model: it forecasts twice the base fake's numbers."""

    def __init__(self, settings, rec, fp=None) -> None:  # noqa: D107
        self.settings = settings
        self.manifest = {"model": {"repo": "fake/Kronos", "revision": "0" * 40}}
        self.record = rec
        self.fast = object() if fp else None
        self.fingerprint = fp
        self.calls = []

    def forecast(self, prep, **kw):
        self.calls.append(kw)
        out = FakeEngine().forecast(prep, **kw)
        out.mean = out.mean * 2.0
        return out


def registry(lab: Lab, fp=None, limit=2, **over) -> ForkRegistry:
    st = lab.settings(**over)
    built = []

    def make(rec):
        built.append(rec.ref)
        return FakeFork(st, rec, fp)

    reg = ForkRegistry(st, build=make, limit=limit)
    reg.built = built
    return reg


# ------------------------------------------------------------------------------------ the reference
@pytest.mark.parametrize(
    "bad",
    [
        "",
        "fork",
        "fk-1a2b3c4d",
        "fk-1a2b3c4d:",
        "fk-1a2b3c4d:0123456789abcde",
        "fk-1a2b3c4d:0123456789abcdef0",
        "fk-1A2B3C4D:0123456789abcdef",
        "fk-1a2b3c4:0123456789abcdef",
        "../fk-1a2b3c4d:0123456789abcdef",
        "fk-1a2b3c4d/../..:0123456789abcdef",
        "fk-1a2b3c4d:../../etc/passwd",
        "fk-1a2b3c4d:0123456789abcdef\n",
        "base:0123456789abcdef",
        "fk-1a2b3c4d:0123456789abcdeg",
    ],
)
def test_a_malformed_reference_is_refused_before_any_path_is_built(bad, lab, monkeypatch):
    touched = []
    monkeypatch.setattr(Path, "is_dir", lambda self: touched.append(self) or False)
    with pytest.raises(ForkRefused) as exc:
        read_fork(lab.settings(), bad)
    assert exc.value.code == "model_malformed" and exc.value.status == 422
    assert touched == []  # no folder was even looked at


def test_a_reference_parses_into_its_id_and_prefix():
    assert parse_ref("fk-1a2b3c4d:0123456789abcdef") == ("fk-1a2b3c4d", "0123456789abcdef")


def test_the_base_model_is_no_model_or_the_word_base():
    assert forks_mod.is_base(None) and forks_mod.is_base("base")
    assert not forks_mod.is_base("fk-1a2b3c4d:0123456789abcdef")


# ----------------------------------------------------------------------------------------- the refusals
def code_of(lab: Lab, ref: str) -> str:
    with pytest.raises(ForkRefused) as exc:
        read_fork(lab.settings(), ref)
    return exc.value.code


def test_a_good_fork_is_read_with_its_name_and_merged_ranges(lab):
    lab.fork()
    rec = read_fork(lab.settings(), ref_of())
    assert (rec.fork_id, rec.name, rec.sha256) == (FID, "My fork", sha(WEIGHTS))
    # trained 100-200, 300-400; checked 150-250, 400-500, over two coins and two candle sizes: one union
    assert rec.used_ranges == [[100, 250], [300, 500]]


def test_a_missing_forks_folder_has_its_own_code(tmp_path):
    st = Settings(model_dir=str(tmp_path), lab_dir=str(tmp_path / "nowhere"))
    with pytest.raises(ForkRefused) as exc:
        read_fork(st, ref_of())
    assert exc.value.code == "forks_unavailable" and exc.value.status == 503


def test_a_missing_fork_is_refused(lab):
    assert code_of(lab, ref_of()) == "fork_missing"


def test_a_missing_fork_json_is_refused(lab):
    d = lab.fork()
    (d / "fork.json").unlink()
    assert code_of(lab, ref_of()) == "fork_missing"


def test_an_unreadable_fork_json_is_refused(lab):
    d = lab.fork()
    (d / "fork.json").write_text("{not json")
    assert code_of(lab, ref_of()) == "fork_unreadable"


def test_a_fork_json_of_another_id_is_refused(lab):
    lab.fork(id="fk-ffffffff")
    assert code_of(lab, ref_of()) == "fork_unreadable"


@pytest.mark.parametrize("state", ["training", "failed", "interrupted"])
def test_an_unfinished_fork_is_refused(lab, state):
    lab.fork(state=state)
    assert code_of(lab, ref_of()) == "fork_not_ready"


def test_a_ready_fork_without_weights_is_refused(lab):
    lab.fork()
    lab.edit_meta(weights=None)
    assert code_of(lab, ref_of()) == "fork_not_ready"


def test_a_cancelled_fork_with_finished_weights_is_served(lab):
    lab.fork(state="cancelled")
    assert read_fork(lab.settings(), ref_of()).state == "cancelled"


def test_a_cancelled_fork_without_weights_is_refused(lab):
    lab.fork(state="cancelled")
    lab.edit_meta(weights=None)
    assert code_of(lab, ref_of()) == "fork_not_ready"


def test_weights_that_do_not_hash_to_the_record_are_refused(lab):
    d = lab.fork()
    (d / "model.safetensors").write_bytes(WEIGHTS + b"x")
    assert code_of(lab, ref_of()) == "fork_weights_corrupt"


def test_a_hash_that_does_not_start_with_the_requested_prefix_is_refused(lab):
    lab.fork()
    other = f"{FID}:{sha(b'other weights')[:16]}"
    assert code_of(lab, other) == "fork_weights_differ"


@pytest.mark.parametrize(
    "field,value",
    [
        ("tokenizer", {"mode": "frozen", "repo": "other/tokenizer", "revision": "x"}),
        ("base_model", {"repo": PINNED["model"]["repo"], "revision": "another"}),
        ("kronos_commit", "0" * 40),
        ("tokenizer", None),
    ],
)
def test_a_fork_of_another_tokenizer_base_or_commit_is_refused(lab, field, value):
    lab.fork(**{field: value})
    assert code_of(lab, ref_of()) == "fork_other_base"


def test_another_architecture_is_refused(lab):
    d = lab.fork()
    (d / "config.json").write_text(json.dumps({**BASE_CFG, "n_layers": 12}))
    assert code_of(lab, ref_of()) == "fork_other_architecture"


def test_a_missing_weights_file_is_refused(lab):
    d = lab.fork()
    (d / "model.safetensors").unlink()
    assert code_of(lab, ref_of()) == "fork_missing"


def test_a_range_that_cannot_be_read_is_refused(lab):
    lab.fork(trained_ranges={"BTCUSDT": {"1h": [[300, 200]]}})
    assert code_of(lab, ref_of()) == "fork_unreadable"


def test_every_refusal_code_has_its_own_status():
    assert set(forks_mod.STATUS) >= {
        "model_malformed",
        "forks_unavailable",
        "fork_missing",
        "fork_unreadable",
        "fork_not_ready",
        "fork_weights_corrupt",
        "fork_weights_differ",
        "fork_other_base",
        "fork_other_architecture",
        "fork_fingerprint_mismatch",
        "fork_load_failed",
    }


def test_the_ranges_are_merged_when_they_touch_or_overlap():
    assert forks_mod.merge_ranges([[5, 9], [1, 3], [3, 4], [8, 12]]) == [[1, 4], [5, 12]]


# ------------------------------------------------------------------------------------------ the registry
def test_a_fork_is_loaded_once_and_then_served_from_memory(lab):
    lab.fork()
    reg = registry(lab)
    a = reg.get(ref_of())
    b = reg.get(ref_of())
    assert a is b and reg.built == [ref_of()]


def test_the_least_recently_used_fork_goes_first(lab):
    lab.fork("fk-00000001", weights=b"one")
    lab.fork("fk-00000002", weights=b"two")
    lab.fork("fk-00000003", weights=b"three")
    reg = registry(lab, limit=2)
    r1, r2, r3 = (ref_of(f"fk-0000000{n}", w) for n, w in ((1, b"one"), (2, b"two"), (3, b"three")))
    reg.get(r1)
    reg.get(r2)
    reg.get(r1)  # r2 is now the least recently used
    reg.get(r3)
    assert reg.loaded() == [r1, r3]


def test_weights_changed_on_disk_after_loading_are_refused_and_dropped(lab):
    d = lab.fork()
    reg = registry(lab)
    reg.get(ref_of())
    (d / "model.safetensors").write_bytes(b"changed under our feet")
    with pytest.raises(ForkRefused) as exc:
        reg.get(ref_of())
    assert exc.value.code == "fork_weights_corrupt"
    assert reg.loaded() == []


def test_a_fork_deleted_after_loading_is_refused_and_dropped(lab):
    d = lab.fork()
    reg = registry(lab)
    reg.get(ref_of())
    for f in d.iterdir():
        f.unlink()
    d.rmdir()
    with pytest.raises(ForkRefused) as exc:
        reg.get(ref_of())
    assert exc.value.code == "fork_missing" and reg.loaded() == []


def test_a_fork_whose_state_changed_after_loading_is_refused(lab):
    lab.fork()
    reg = registry(lab)
    reg.get(ref_of())
    lab.edit_meta(state="failed")
    with pytest.raises(ForkRefused) as exc:
        reg.get(ref_of())
    assert exc.value.code == "fork_not_ready"


def test_weights_rewritten_while_the_fork_loads_are_refused_and_nothing_is_kept(lab):
    d = lab.fork()
    st = lab.settings()

    def make(rec):
        (d / "model.safetensors").write_bytes(b"swapped during the load!")
        return FakeFork(st, rec)

    reg = ForkRegistry(st, build=make)
    with pytest.raises(ForkRefused) as exc:
        reg.get(ref_of())
    assert exc.value.code == "fork_weights_corrupt"
    assert reg.loaded() == []


def test_a_process_that_computes_another_fingerprint_refuses_the_fork_and_keeps_refusing(lab):
    lab.fork()
    reg = registry(lab, fp="aaaa")
    for _ in range(2):
        with pytest.raises(ForkRefused) as exc:
            reg.get(ref_of(), expected_fingerprint="bbbb")
        assert exc.value.code == "fork_fingerprint_mismatch"
    assert reg.built == [ref_of()]  # the second refusal did not load the fork again
    assert reg.loaded() == []  # and nothing refused stays in memory
    assert reg.get(ref_of(), expected_fingerprint="aaaa").fingerprint == "aaaa"


def test_resolve_names_the_fork_its_weights_fingerprint_and_ranges(lab):
    lab.fork()
    doc = registry(lab, fp="f" * 64, engine="fast").resolve(ref_of())
    assert doc["fork"]["id"] == FID and doc["fork"]["weights_sha256"] == sha(WEIGHTS)
    assert doc["fork"]["name"] == "My fork"
    assert doc["fingerprint"] == "f" * 64 and doc["engine"] == "fast"
    assert doc["used_ranges"] == [[100, 250], [300, 500]]


# ------------------------------------------------------------------------------------- the live route
def client(lab: Lab, reg=None, engine=None, pool=None, **over):
    st = lab.settings(**over)
    app = build(st, engine or FakeEngine(), pool, forks=reg or registry(lab))
    c = TestClient(app)
    c.__enter__()
    return c


def test_a_request_without_a_model_is_the_base_answer_with_no_fork_field(lab):
    lab.fork()
    c = client(lab)
    try:
        out = c.post("/forecast", json=body(), headers=H).json()
        assert "fork" not in out and out["model"] == "fake/Kronos@000000000000"
        same = c.post("/forecast", json=body(model="base"), headers=H).json()
        assert same["predicted"] == out["predicted"] and "fork" not in same
    finally:
        c.__exit__(None, None, None)


def test_a_fork_request_is_made_by_the_fork_and_says_so(lab):
    lab.fork()
    reg = registry(lab)
    c = client(lab, reg)
    try:
        base = c.post("/forecast", json=body(), headers=H).json()
        out = c.post("/forecast", json=body(model=ref_of()), headers=H).json()
        assert out["fork"] == {"id": FID, "weights_sha256": sha(WEIGHTS)}
        assert FID in out["model"]
        # the numbers come from the fork's engine, never the base engine
        assert out["predicted"][0]["close"] == pytest.approx(2 * base["predicted"][0]["close"])
        assert "fingerprint" not in out  # the exact engine has none
    finally:
        c.__exit__(None, None, None)


def test_a_fork_request_on_the_fast_engine_carries_the_forks_own_fingerprint(lab):
    lab.fork()
    reg = registry(lab, fp="c" * 64, engine="fast")
    st = lab.settings(engine="fast", batch_workers=0)
    app = build(st, FakeEngine(), None, forks=reg)
    c = TestClient(app)
    c.__enter__()
    try:
        out = c.post("/forecast", json=body(model=ref_of()), headers=H).json()
        assert out["engine"] == "fast" and out["fingerprint"] == "c" * 64
        assert out["fork"]["id"] == FID
    finally:
        c.__exit__(None, None, None)


@pytest.mark.parametrize(
    "setup,code,status",
    [
        (lambda lab: None, "fork_missing", 404),
        (lambda lab: lab.fork(state="failed"), "fork_not_ready", 409),
    ],
)
def test_a_refused_fork_is_a_coded_error_and_never_a_base_forecast(lab, setup, code, status):
    setup(lab)
    eng = FakeEngine()
    c = client(lab, engine=eng)
    try:
        r = c.post("/forecast", json=body(model=ref_of()), headers=H)
        assert r.status_code == status
        assert r.json()["detail"]["code"] == code and r.json()["detail"]["model"] == ref_of()
        assert eng.calls == []  # the base engine did not forecast
    finally:
        c.__exit__(None, None, None)


def test_a_wrong_hash_prefix_and_a_malformed_model_have_their_own_codes(lab):
    lab.fork()
    c = client(lab)
    try:
        r = c.post("/forecast", json=body(model=f"{FID}:{sha(b'x')[:16]}"), headers=H)
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "fork_weights_differ")
        r = c.post("/forecast", json=body(model="../../etc"), headers=H)
        assert (r.status_code, r.json()["detail"]["code"]) == (422, "model_malformed")
    finally:
        c.__exit__(None, None, None)


def test_a_candle_problem_is_still_a_plain_422_not_a_model_error(lab):
    c = client(lab)
    try:
        r = c.post("/forecast", json=body(pred_len=9999), headers=H)
        assert r.status_code == 422 and isinstance(r.json()["detail"], str)
    finally:
        c.__exit__(None, None, None)


def test_info_lists_the_forks_feature_and_keeps_its_other_fields(lab):
    c = client(lab)
    try:
        info = c.get("/info", headers=H).json()
        assert info["features"] == ["forks"]
        assert {"model", "revision", "context_length", "torch_version", "threads", "auth"} <= set(
            info
        )
    finally:
        c.__exit__(None, None, None)


def test_resolve_route_answers_the_identity_without_a_forecast(lab):
    lab.fork()
    eng = FakeEngine()
    c = client(lab, engine=eng)
    try:
        r = c.get("/models/resolve", params={"model": ref_of()}, headers=H)
        assert r.status_code == 200
        doc = r.json()
        assert doc["fork"]["weights_sha256"] == sha(WEIGHTS) and doc["fork"]["name"] == "My fork"
        assert doc["used_ranges"] == [[100, 250], [300, 500]]
        assert eng.calls == []
        gone = c.get("/models/resolve", params={"model": ref_of("fk-00000009")}, headers=H)
        assert gone.status_code == 404 and gone.json()["detail"]["code"] == "fork_missing"
        assert c.get("/models/resolve", params={"model": ref_of()}).status_code == 401
    finally:
        c.__exit__(None, None, None)


# --------------------------------------------------------------------------------------- the batch route
def wait_for(cond, timeout=30.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


@pytest.fixture
def batch_client(lab):
    made = []

    def make(reg):
        st = lab.settings(engine="fast", batch_workers=2)
        pool = BatchPool(st, target=fake_fork_worker)
        app = build(st, FakeEngine(), pool, forks=reg)
        c = TestClient(app)
        c.__enter__()
        assert wait_for(lambda: pool.initial_check_done)
        made.append(c)
        return c

    yield make
    for c in made:
        c.__exit__(None, None, None)


def test_a_batch_mixes_base_and_fork_items_and_refuses_each_fork_item_on_its_own(lab, batch_client):
    lab.fork()
    lab.fork("fk-dead0000", weights=b"dead")
    lab.fork("fk-bad00000", weights=b"bad")
    reg = registry(lab, fp="d" * 64, engine="fast")
    c = batch_client(reg)
    items = [
        body(),
        body(model=ref_of()),
        body(model=ref_of("fk-dead0000", b"dead")),
        body(model=ref_of("fk-bad00000", b"bad")),
        body(model=ref_of("fk-00000009")),
        body(model="nonsense"),
    ]
    res = c.post("/forecast/batch", json={"items": items}, headers=H).json()["results"]
    assert res[0]["ok"] and "fork" not in res[0]["forecast"]
    assert res[1]["ok"] and res[1]["forecast"]["fork"] == {
        "id": FID,
        "weights_sha256": sha(WEIGHTS),
    }
    assert res[1]["forecast"]["fingerprint"] == "d" * 64  # the worker's own number
    codes = [r.get("code") for r in res]
    assert codes[2:] == [
        "fork_missing",
        "fork_fingerprint_mismatch",
        "fork_missing",
        "model_malformed",
    ]
    assert [r["status"] for r in res[2:]] == [404, 409, 404, 422]
    # the base item has the numbers of the base worker, the fork item twice that
    base_close = res[0]["forecast"]["predicted"][0]["close"]
    assert res[1]["forecast"]["predicted"][0]["close"] == pytest.approx(2 * base_close)


def test_an_item_that_is_not_finite_fails_alone(lab, batch_client):
    lab.fork()
    c = batch_client(registry(lab, fp="d" * 64, engine="fast"))
    items = [body(), body(model=ref_of(), seed=666), body(seed=666), body(model=ref_of())]
    answer = c.post("/forecast/batch", json={"items": items}, headers=H)
    assert answer.status_code == 200, answer.text
    res = answer.json()["results"]
    assert [r["ok"] for r in res] == [True, False, False, True]
    assert (res[1]["status"], res[1]["code"]) == (500, "fork_load_failed")
    assert res[2]["status"] == 500 and "code" not in res[2]


def test_a_worker_that_reports_the_base_fingerprint_for_a_fork_is_refused(lab, batch_client):
    """Never an answer with a fork's name and another model's fingerprint."""
    lab.fork("fk-ba5e0000", weights=b"base-like")
    reg = registry(lab, fp="d" * 64, engine="fast")
    c = batch_client(reg)
    res = c.post(
        "/forecast/batch",
        json={"items": [body(model=ref_of("fk-ba5e0000", b"base-like")), body()]},
        headers=H,
    ).json()["results"]
    assert not res[0]["ok"] and res[0]["code"] == "fork_fingerprint_mismatch"
    assert res[0]["status"] == 409
    assert res[1]["ok"]  # the base item beside it is not affected


def test_a_batch_of_base_items_has_no_extra_fields(lab, batch_client):
    c = batch_client(registry(lab, engine="fast"))
    res = c.post("/forecast/batch", json={"items": [body()]}, headers=H).json()["results"]
    assert set(res[0]) == {"ok", "forecast"}
    assert "fork" not in res[0]["forecast"]


def test_the_job_spec_carries_the_model_and_the_main_processs_fingerprint(lab, monkeypatch):
    lab.fork()
    reg = registry(lab, fp="e" * 64, engine="fast")
    seen = []
    real = BatchPool.submit

    def spy(self, specs, loop, deadline):
        seen.extend((s.model, s.model_fingerprint) for s in specs)
        return real(self, specs, loop, deadline)

    monkeypatch.setattr(BatchPool, "submit", spy)
    st = lab.settings(engine="fast", batch_workers=1)
    pool = BatchPool(st, target=fake_fork_worker)
    c = TestClient(build(st, FakeEngine(), pool, forks=reg))
    c.__enter__()
    try:
        assert wait_for(lambda: pool.initial_check_done)
        c.post("/forecast/batch", json={"items": [body(), body(model=ref_of())]}, headers=H)
        assert seen == [(None, None), (ref_of(), "e" * 64)]
    finally:
        c.__exit__(None, None, None)


def test_a_fork_load_never_runs_in_the_threads_of_a_live_forecast(lab):
    """The fork is loaded before the live slot is taken, in the loader's own threads."""
    lab.fork()
    threads = []
    st = lab.settings()

    def make(rec):
        import threading

        threads.append(threading.current_thread().name)
        time.sleep(0.3)
        return FakeFork(st, rec)

    reg = ForkRegistry(st, build=make)
    c = TestClient(build(st, FakeEngine(), None, forks=reg))
    c.__enter__()
    try:
        t0 = time.monotonic()
        r = c.post("/forecast", json=body(model=ref_of()), headers=H)
        assert r.status_code == 200 and time.monotonic() - t0 >= 0.3
        assert threads and threads[0].startswith("fork-load")
    finally:
        c.__exit__(None, None, None)


def test_the_recorder_records_only_the_thread_that_opened_it():
    import threading

    import torch

    from forecaster import engine as eng
    from forecaster.fastengine import SamplingRecorder

    logits = torch.zeros(1, 4)
    other = []

    def foreign():
        gen = torch.Generator().manual_seed(1)
        other.append(eng._sample(torch.ones(1, 4), 1.0, 0, 0.9, gen).item())

    with SamplingRecorder() as rec:
        gen = torch.Generator().manual_seed(1)
        eng._sample(logits, 1.0, 0, 0.9, gen)
        t = threading.Thread(target=foreign)
        t.start()
        t.join()
        assert rec.count == 1  # the other thread's call was not recorded
    assert other and np.isfinite(other[0])
    plain = SamplingRecorder()
    with plain:
        eng._sample(logits, 1.0, 0, 0.9, torch.Generator().manual_seed(1))
    assert plain.digest == rec.digest  # the same logits give the same digest
