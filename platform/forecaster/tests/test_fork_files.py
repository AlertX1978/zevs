"""A forecast with a real fork: a tiny model with random weights, made here. No download, no weights volume.

The fork is loaded and run by the same code as a real one. Then: a damaged, missing, too large and foreign
fork, and a container without room, each refuses the fork alone; the base model goes on.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
from pathlib import Path

import pytest
import torch
from fastapi.testclient import TestClient
from safetensors.torch import load_file, save_file

from forecaster import forks as forks_mod
from forecaster.app import build
from forecaster.download_models import KRONOS_COMMIT, PINNED
from forecaster.engine import Engine
from forecaster.settings import Settings
from model.kronos import Kronos, KronosTokenizer

from .conftest import body

FID = "fk-0a0b0c0d"


def tiny_tokenizer() -> KronosTokenizer:
    torch.manual_seed(1)
    return KronosTokenizer(6, 16, 2, 32, 1, 1, 0.0, 0.0, 0.0, 4, 4, 0.05, 1.0, 1.1, 0.05, 4)


def tiny_model(seed: int, d_model: int = 16) -> Kronos:
    torch.manual_seed(seed)
    return Kronos(4, 4, 1, d_model, 2, 32, 0.0, 0.0, 0.0, 0.0, False)


class Home:
    def __init__(self, tmp: Path) -> None:
        self.models = tmp / "models"
        self.lab = tmp / "lab"
        tiny_tokenizer().save_pretrained(str(self.models / PINNED["tokenizer"]["dir"]))
        tiny_model(2).save_pretrained(str(self.models / PINNED["model"]["dir"]))
        self.folder = self.lab / "forks" / FID
        tiny_model(3).save_pretrained(str(self.folder))
        self.write_meta()

    def sha(self) -> str:
        return hashlib.sha256((self.folder / "model.safetensors").read_bytes()).hexdigest()

    @property
    def ref(self) -> str:
        return f"{FID}:{self.sha()[:16]}"

    def write_meta(self, **over: object) -> None:
        meta = {
            "id": FID,
            "name": "Test fork",
            "state": "ready",
            "tokenizer": {k: PINNED["tokenizer"][k] for k in ("repo", "revision")},
            "base_model": {k: PINNED["model"][k] for k in ("repo", "revision")},
            "kronos_commit": KRONOS_COMMIT,
            "weights": {"file": "model.safetensors", "sha256": self.sha()},
        }
        (self.folder / "fork.json").write_text(json.dumps({**meta, **over}))

    def client(self, engine: str = "exact", **over: object) -> TestClient:
        st = Settings(model_dir=str(self.models), lab_dir=str(self.lab), engine=engine, **over)
        tok = KronosTokenizer.from_pretrained(str(self.models / PINNED["tokenizer"]["dir"]))
        mdl = Kronos.from_pretrained(str(self.models / PINNED["model"]["dir"]))
        eng = Engine(
            st,
            tok.eval(),
            mdl.eval(),
            {"model": PINNED["model"], "tokenizer": PINNED["tokenizer"]},
        )
        if engine == "fast":
            from forecaster.fastengine import FastDecoder, fingerprint

            eng.fast = FastDecoder(eng.tokenizer, eng.model, st.max_context)
            eng.fingerprint = fingerprint(eng.fast)
        return TestClient(build(st, eng))


@pytest.fixture
def home(tmp_path):
    return Home(tmp_path)


def forecast(client: TestClient, **over: object):
    return client.post("/forecast", json=body(**over))


def assert_refused(client: TestClient, ref: str, code: str, status: int) -> str:
    base_before = forecast(client).json()["predicted"]
    answer = forecast(client, model=ref)
    assert (answer.status_code, answer.json()["detail"]["code"]) == (status, code), answer.text
    assert "predicted" not in answer.json()
    assert forecast(client).json()["predicted"] == base_before  # the ordinary forecast goes on
    return answer.json()["detail"]["message"]


@pytest.mark.parametrize("engine", ["exact", "fast"])
def test_a_forecast_with_a_fork(home, engine):
    with home.client(engine) as client:
        base = forecast(client).json()
        answer = forecast(client, model=home.ref)
        assert answer.status_code == 200, answer.text
        doc = answer.json()
        assert doc["fork"] == {"id": FID, "weights_sha256": home.sha()}
        assert doc["model"].endswith(f"+{FID}@{home.sha()[:12]}")
        assert doc["predicted"] != base["predicted"]
        if engine == "fast":
            assert doc["fingerprint"] != base["fingerprint"]
        assert forecast(client).json()["predicted"] == base["predicted"]
        resolved = client.get("/models/resolve", params={"model": home.ref})
        assert resolved.json()["fork"]["id"] == FID


def test_damaged_weights(home):
    ref = home.ref
    with (home.folder / "model.safetensors").open("r+b") as f:
        f.seek(-4, 2)
        f.write(b"\x01\x02\x03\x04")
    with home.client() as client:
        assert_refused(client, ref, "fork_weights_corrupt", 409)


def test_weights_that_are_not_a_model(home):
    (home.folder / "model.safetensors").write_bytes(b"not a model at all")
    home.write_meta()
    with home.client() as client:
        assert_refused(client, home.ref, "fork_load_failed", 500)


def test_a_missing_fork(home):
    ref = home.ref
    shutil.rmtree(home.folder)
    with home.client() as client:
        assert_refused(client, ref, "fork_missing", 404)


@pytest.mark.parametrize("limit", ["MAX_WEIGHTS_BYTES", "MAX_CONFIG_BYTES"])
def test_a_file_that_is_far_too_large(home, monkeypatch, limit):
    monkeypatch.setattr(forks_mod, limit, 100)
    read = []
    monkeypatch.setattr(forks_mod, "sha256_file", lambda p: read.append(p))
    with home.client() as client:
        assert_refused(client, home.ref, "fork_too_large", 409)
    assert read == []  # refused before a byte of it is read


def test_a_fork_of_another_architecture(home):
    tiny_model(3, d_model=8).save_pretrained(str(home.folder))
    home.write_meta()
    with home.client() as client:
        assert_refused(client, home.ref, "fork_other_architecture", 409)


def test_a_fork_of_another_base_model(home):
    home.write_meta(base_model={"repo": "someone/else", "revision": "0" * 40})
    with home.client() as client:
        assert_refused(client, home.ref, "fork_other_base", 409)


def test_no_memory_left_refuses_only_the_fork(home):
    with home.client(fork_free_mb=10**9) as client:
        message = assert_refused(client, home.ref, "fork_no_memory", 503)
    assert message == (
        "There is not enough memory to load the model Test fork. The strategy gets no forecast from it. "
        "Close other work or give Docker more memory."
    )


def test_what_is_left_is_read(monkeypatch):
    left = forks_mod.memory_left_mb()
    assert left is not None and left > 0
    files = {
        "/sys/fs/cgroup/memory.max": 2560 * 1048576,
        "/sys/fs/cgroup/memory.current": 2400 * 1048576,
        "/sys/fs/cgroup/memory.stat": 100 * 1048576,
    }
    monkeypatch.setattr(forks_mod, "_number_in", lambda path, key=None: files.get(path))
    assert forks_mod.memory_left_mb() == min(260.0, forks_mod.memory_left_mb())
    assert forks_mod.memory_left_mb() <= 260.0  # 2560 - 2400 + 100 of file cache that is given back


# ------------------------------------------------------------------ whatever is wrong with a fork is the fork's


def raw_meta(home: Home, text: str) -> None:
    (home.folder / "fork.json").write_text(text)


def swap_in_meta(home: Home, old: str, new: str) -> None:
    text = (home.folder / "fork.json").read_text()
    assert old in text
    raw_meta(home, text.replace(old, new, 1))


def change_weights(home: Home, change) -> None:
    path = home.folder / "model.safetensors"
    save_file(change(load_file(str(path))), str(path))
    home.write_meta()


def weights_entry(home: Home, **over: object) -> None:
    home.write_meta(weights={"file": "model.safetensors", "sha256": home.sha(), **over})


def swap_for(home: Home, name: str, make) -> None:
    path = home.folder / name
    path.rename(home.lab / f"moved-{name}")
    make(path)


DEEP = "[" * 200_000 + "]" * 200_000
NOT_PLAIN = {
    "weights_link": lambda h: swap_for(
        h, "model.safetensors", lambda p: p.symlink_to(h.lab / "moved-model.safetensors")
    ),
    "record_link": lambda h: swap_for(
        h, "fork.json", lambda p: p.symlink_to(h.lab / "moved-fork.json")
    ),
    "config_link": lambda h: swap_for(
        h, "config.json", lambda p: p.symlink_to(h.lab / "moved-config.json")
    ),
    "weights_pipe": lambda h: swap_for(h, "model.safetensors", os.mkfifo),
    "weights_folder": lambda h: swap_for(h, "model.safetensors", os.mkdir),
}
DAMAGE = {
    "nested_record": (lambda h: raw_meta(h, DEEP), "fork_unreadable"),
    "nested_config": (lambda h: (h.folder / "config.json").write_text(DEEP), "fork_unreadable"),
    "weights_no_rights": (
        lambda h: (h.folder / "model.safetensors").chmod(0),
        "fork_unreadable",
    ),
    **{name: (make, "fork_unreadable") for name, make in NOT_PLAIN.items()},
    "nan_weights": (
        lambda h: change_weights(
            h,
            lambda t: {k: v * float("nan") if v.is_floating_point() else v for k, v in t.items()},
        ),
        "fork_load_failed",
    ),
    "missing_tensor": (
        lambda h: change_weights(h, lambda t: {k: v for k, v in t.items() if k != sorted(t)[0]}),
        "fork_load_failed",
    ),
}
STATUSES = {"fork_unreadable": 409, "fork_load_failed": 500}


@pytest.mark.parametrize("engine", ["exact", "fast"])
@pytest.mark.parametrize("name", list(DAMAGE))
def test_a_damaged_fork_is_refused_with_a_fork_code(home, name, engine):
    ref = home.ref
    damage, code = DAMAGE[name]
    damage(home)
    ref = home.ref if name in ("nan_weights", "missing_tensor") else ref
    with home.client(engine) as client:
        assert_refused(
            TestClient(client.app, raise_server_exceptions=False), ref, code, STATUSES[code]
        )


# these are only numbers and texts of the record: the fork works, and nothing of the record breaks the answer
ODD_RECORDS = {
    "bytes_text": lambda h: weights_entry(h, bytes="abc"),
    "bytes_list": lambda h: weights_entry(h, bytes=[1]),
    "bytes_endless": lambda h: swap_in_meta(h, '"weights": {', '"weights": {"bytes": 1e999, '),
    "finished_nan": lambda h: swap_in_meta(h, '"state"', '"finished": NaN, "state"'),
    "surrogate_name": lambda h: swap_in_meta(h, '"Test fork"', '"\\ud800"'),
}


@pytest.mark.parametrize("name", list(ODD_RECORDS))
def test_an_odd_record_does_not_break_the_answer(home, name):
    ODD_RECORDS[name](home)
    with home.client() as client:
        quiet = TestClient(client.app, raise_server_exceptions=False)
        assert forecast(quiet, model=home.ref).status_code == 200
        resolved = quiet.get("/models/resolve", params={"model": home.ref})
        assert resolved.status_code == 200, resolved.text
        size = (home.folder / "model.safetensors").stat().st_size
        assert resolved.json()["fork"]["weights_bytes"] == size


def test_any_failure_of_a_load_is_a_refusal(home, monkeypatch):
    def broken(*a, **k):
        raise KeyError("x")

    monkeypatch.setattr(forks_mod, "used_ranges_of", broken)
    with home.client() as client:
        assert_refused(
            TestClient(client.app, raise_server_exceptions=False), home.ref, "fork_load_failed", 500
        )


def test_a_forecast_that_raises_is_the_forks_fault(home, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("shape")

    monkeypatch.setattr(forks_mod.ForkEngine, "forecast", broken)
    with home.client() as client:
        assert_refused(
            TestClient(client.app, raise_server_exceptions=False), home.ref, "fork_load_failed", 500
        )


def test_the_largest_file_read_fits_the_memory_asked_for(home):
    assert forks_mod.MAX_WEIGHTS_BYTES == 150_000_000


def registry_for_two(
    home: Home, monkeypatch, gate: threading.Event | None = None, megabytes: float = 400.0
):
    """A registry whose loads are slow and each take 100 of the 500 MB a fake computer has left."""
    second = home.folder.parent / "fk-0e0f0a0b"
    shutil.copytree(home.folder, second)
    meta = json.loads((second / "fork.json").read_text())
    (second / "fork.json").write_text(json.dumps({**meta, "id": second.name}))
    st = Settings(model_dir=str(home.models), lab_dir=str(home.lab), fork_free_mb=330)
    left = [megabytes]
    monkeypatch.setattr(forks_mod, "memory_left_mb", lambda: left[0])
    inside = threading.Event()

    def build(rec):
        inside.set()
        if gate is not None:
            assert gate.wait(10)
        else:
            threading.Event().wait(0.3)  # the other load has checked the memory by now, if it may
        left[0] -= 100.0
        eng = forks_mod.build_engine(st, rec)
        return eng

    reg = forks_mod.ForkRegistry(st, build=build, limit=2)
    return reg, [home.ref, f"{second.name}:{home.sha()[:16]}"], inside


def test_two_loads_at_once_do_not_both_pass_the_memory_check(home, monkeypatch):
    reg, refs, _inside = registry_for_two(home, monkeypatch)
    outcomes: list[str] = []

    def load(ref):
        try:
            reg.get(ref)
            outcomes.append("loaded")
        except forks_mod.ForkRefused as exc:
            outcomes.append(exc.code)

    threads = [threading.Thread(target=load, args=(ref,)) for ref in refs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert sorted(outcomes) == ["fork_no_memory", "loaded"]


def test_a_loaded_fork_does_not_wait_for_another_load(home, monkeypatch):
    gate = threading.Event()
    reg, (first, second), inside = registry_for_two(home, monkeypatch, gate, 1000.0)
    gate.set()
    held = reg.get(first)
    gate.clear()
    inside.clear()
    loading = threading.Thread(target=reg.get, args=(second,))
    loading.start()
    assert inside.wait(10)
    got: list = []
    other = threading.Thread(target=lambda: got.append(reg.get(first)))
    other.start()
    other.join(5)
    waited = other.is_alive()
    gate.set()
    loading.join(20)
    other.join(20)
    assert not waited and got == [held]


def test_an_answer_that_is_not_finite_is_refused_also_when_nothing_raises(home, monkeypatch):
    real = forks_mod.ForkEngine.forecast

    def not_finite(self, *a, **k):
        out = real(self, *a, **k)
        out.mean = out.mean * float("nan")
        return out

    monkeypatch.setattr(forks_mod.ForkEngine, "forecast", not_finite)
    with home.client() as client:
        quiet = TestClient(client.app, raise_server_exceptions=False)
        assert_refused(quiet, home.ref, "fork_load_failed", 500)


def test_a_loaded_fork_does_not_wait_behind_the_ones_being_loaded(home, monkeypatch):
    gate = threading.Event()
    real = forks_mod.ForkRegistry.get

    def get(self, ref, *a):
        if ref.startswith("fk-ffff"):
            gate.wait(20)  # a load that takes long
            raise forks_mod.ForkRefused("fork_missing", "gone", ref)
        return real(self, ref, *a)

    monkeypatch.setattr(forks_mod.ForkRegistry, "get", get)
    with home.client() as client:
        assert forecast(client, model=home.ref).status_code == 200  # loaded now
        others = [
            threading.Thread(
                target=forecast, args=(client,), kwargs={"model": f"fk-ffff000{i}:{'0' * 16}"}
            )
            for i in range(10)
        ]
        for t in others:
            t.start()
        threading.Event().wait(1.0)  # they hold every loading thread
        answer: list = []
        mine = threading.Thread(
            target=lambda: answer.append(forecast(client, model=home.ref).status_code)
        )
        mine.start()
        mine.join(8)
        answered = list(answer)
        gate.set()
        for t in [*others, mine]:
            t.join(30)
    assert answered == [200]
