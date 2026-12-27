"""API contract tests with a fake engine (fast, no weights): validation, shape, quantiles,
token, timeouts, queue limits, health."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest

from forecaster.app import build
from forecaster.engine import InferenceTimeout
from forecaster.settings import Settings

from .conftest import FakeEngine, body, make_candles


def test_healthz_ok_and_info(make_client):
    c = make_client()
    assert c.get("/healthz").json() == {"status": "ok"}
    info = c.get("/info").json()
    assert info["model"] == "fake" and info["auth"] is False


def test_healthz_503_without_weights(tmp_path):
    from fastapi.testclient import TestClient

    app = build(Settings(model_dir=str(tmp_path)))  # no manifest.json
    with TestClient(app) as c:
        r = c.get("/healthz")
        assert r.status_code == 503 and "download" in r.json()["detail"]
        assert c.post("/forecast", json=body()).status_code == 503


# ------------------------------------------------------------------ response shape
def test_forecast_shape_and_columns(make_client):
    c = make_client()
    r = c.post("/forecast", json=body(pred_len=7))
    assert r.status_code == 200, r.text
    j = r.json()
    assert len(j["predicted"]) == 7
    assert set(j["predicted"][0]) == {"ts", "open", "high", "low", "close", "volume", "amount"}
    last_ts = body()["candles"][-1]["ts"]
    assert [p["ts"] for p in j["predicted"]] == [last_ts + 60 * k for k in range(1, 8)]
    assert j["quantiles"] is None  # sample_count == 1
    assert j["model"] == "fake/Kronos@000000000000" and j["elapsed_ms"] >= 0
    assert j["seed"] == 1 and j["sample_count"] == 1


def test_quantiles_when_multiple_samples(make_client):
    c = make_client()
    j = c.post("/forecast", json=body(pred_len=4, sample_count=8)).json()
    assert len(j["quantiles"]) == 4
    for q, p in zip(j["quantiles"], j["predicted"], strict=True):
        assert q["ts"] == p["ts"] and q["p10"] <= q["p50"] <= q["p90"]


def test_optional_volume_and_iso_ts(make_client):
    c = make_client()
    cs = make_candles(32, volume=False)
    assert c.post("/forecast", json=body(candles=cs)).status_code == 200
    cs = make_candles(32)
    for x in cs:
        x["ts"] = datetime.fromtimestamp(x["ts"], timezone.utc).isoformat()
    assert c.post("/forecast", json=body(candles=cs)).status_code == 200


# --------------------------------------------------------------------- the model
def test_only_the_base_model_is_served(make_client):
    c = make_client()
    plain = c.post("/forecast", json=body()).json()
    named = c.post("/forecast", json=body(model="base")).json()
    assert named["predicted"] == plain["predicted"]
    r = c.post("/forecast", json=body(model="fk-1a2b3c4d:0123456789abcdef"))
    assert r.status_code == 422 and "base" in r.text


# --------------------------------------------------------------------- validation
def _drop_seed(b):
    b.pop("seed")


@pytest.mark.parametrize(
    "mutate,fragment",
    [
        (lambda b: b.update(seed=None), None),
        (_drop_seed, None),
        (lambda b: b.update(seed=-1), None),
        (lambda b: b.update(pred_len=0), None),
        (lambda b: b.update(pred_len=300), "max"),
        (lambda b: b.update(sample_count=17), "sample_count"),
        (lambda b: b.update(sample_count=0), None),
        (lambda b: b.update(T=0), None),
        (lambda b: b.update(top_p=1.5), None),
        (lambda b: b.update(interval_seconds=0), None),
        (lambda b: b.update(unknown_field=1), None),
        (lambda b: b.update(candles=make_candles(8)), "at least"),
        (lambda b: b.update(candles=make_candles(500), pred_len=20), "context"),
        (lambda b: b.update(candles=make_candles(513)), None),
        (lambda b: b.update(interval_seconds=300), "evenly spaced"),
    ],
)
def test_rejects_bad_requests(make_client, mutate, fragment):
    c = make_client()
    b = body()
    mutate(b)
    r = c.post("/forecast", json=b)
    assert r.status_code == 422, r.text
    if fragment:
        assert fragment in r.text


def test_lookback_plus_pred_len_boundary(make_client):
    c = make_client()
    ok = body(candles=make_candles(500), pred_len=12)  # 512 total
    assert c.post("/forecast", json=ok).status_code == 200
    assert c.post("/forecast", json=body(candles=make_candles(500), pred_len=13)).status_code == 422


def test_rejects_bad_candle_data(make_client):
    c = make_client()

    def post(mut):
        cs = make_candles(32)
        mut(cs)
        # raw content: the test client's json= refuses to encode NaN/inf, a real client may send them
        return c.post(
            "/forecast",
            content=json.dumps(body(candles=cs)),
            headers={"content-type": "application/json"},
        )

    r = post(lambda cs: cs.reverse())
    assert r.status_code == 422 and "ascending" in r.text
    r = post(lambda cs: cs[5].update(ts=cs[4]["ts"]))
    assert r.status_code == 422 and "ascending" in r.text
    r = post(lambda cs: cs.pop(10))  # gap
    assert r.status_code == 422 and "evenly spaced" in r.text
    r = post(lambda cs: cs[3].update(close=float("nan")))
    assert r.status_code == 422
    r = post(lambda cs: cs[3].update(open=float("inf")))
    assert r.status_code == 422
    r = post(lambda cs: cs[3].update(high=cs[3]["low"] * 0.5))
    assert r.status_code == 422 and "OHLC" in r.text
    r = post(lambda cs: cs[3].update(low=-1.0))
    assert r.status_code == 422
    r = post(lambda cs: cs[3].update(volume=-1.0))
    assert r.status_code == 422
    r = post(lambda cs: cs[3].pop("volume"))  # partial volume
    assert r.status_code == 422 and "volume" in r.text
    r = post(lambda cs: cs[0].update(ts="2025-01-01T00:00:00"))  # naive ISO
    assert r.status_code == 422


def test_body_size_limit(make_client):
    c = make_client(max_body_bytes=1000)
    assert c.post("/forecast", json=body()).status_code == 413


# ----------------------------------------------------------------------- token
def test_token_required_when_configured(make_client):
    c = make_client(token="unit-test-token")
    assert c.get("/healthz").status_code == 200  # healthcheck must stay open
    assert c.get("/info").status_code == 401
    assert c.post("/forecast", json=body()).status_code == 401
    bad = {"X-Forecaster-Token": "nope"}
    assert c.post("/forecast", json=body(), headers=bad).status_code == 401
    good = {"X-Forecaster-Token": "unit-test-token"}
    assert c.post("/forecast", json=body(), headers=good).status_code == 200
    assert c.get("/info", headers=good).json()["auth"] is True


def test_no_token_means_open(make_client):
    c = make_client()
    assert c.post("/forecast", json=body()).status_code == 200


# --------------------------------------------------------- timeouts / concurrency
def test_inference_timeout_is_504(make_client):
    c = make_client(engine=FakeEngine(raises=InferenceTimeout("too slow")))
    r = c.post("/forecast", json=body())
    assert r.status_code == 504 and "too slow" in r.text
    # the slot was released: the service still answers
    assert c.get("/healthz").status_code == 200
    assert c.post("/forecast", json=body()).status_code == 504


def _run_two(app):
    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as ac:
            first = asyncio.create_task(ac.post("/forecast", json=body()))
            await asyncio.sleep(0.2)
            second = await ac.post("/forecast", json=body())
            r1 = await first
            third = await ac.post("/forecast", json=body())
            return r1.status_code, second, third.status_code

    return asyncio.run(run())


def test_busy_queue_returns_503_and_recovers():
    app = build(Settings(max_concurrency=1, max_queue=0, queue_timeout_s=5), FakeEngine(delay=0.6))
    s1, second, s3 = _run_two(app)
    assert (s1, second.status_code, s3) == (200, 503, 200)
    assert second.headers.get("retry-after") == "5"


def test_queue_wait_timeout_is_503():
    app = build(
        Settings(max_concurrency=1, max_queue=4, queue_timeout_s=0.2), FakeEngine(delay=0.8)
    )
    s1, second, _ = _run_two(app)
    assert (s1, second.status_code) == (200, 503)


# ------------------------------------------------- review round 1: hardening regressions
def test_chunked_body_is_refused(make_client):
    c = make_client()

    def gen():
        yield json.dumps(body()).encode()

    r = c.post("/forecast", content=gen(), headers={"content-type": "application/json"})
    assert r.status_code == 411


def test_non_numeric_content_length_is_413(make_client):
    c = make_client()
    r = c.post(
        "/forecast",
        content=b"{}",
        headers={"content-type": "application/json", "content-length": "abc"},
    )
    assert r.status_code in (400, 413)  # h11 may reject it before the app sees it


def test_non_ascii_token_header_is_401_not_500(make_client):
    c = make_client(token="unit-test-token")
    r = c.post(
        "/forecast", json=body(), headers={"X-Forecaster-Token": "caf\u00e9".encode("latin-1")}
    )
    assert r.status_code == 401


@pytest.mark.parametrize("ts", [10**12, 2**63 - 100, 10**20, -1, 4_102_444_801])
def test_out_of_range_ts_is_422(make_client, ts):
    c = make_client()
    cs = make_candles(32)
    cs[-1]["ts"] = ts
    for i, x in enumerate(cs[:-1]):
        x["ts"] = ts - 60 * (31 - i)
    assert c.post("/forecast", json=body(candles=cs)).status_code == 422


def test_forecast_horizon_past_2100_is_422(make_client):
    c = make_client()
    start = 4_102_444_800 - 60 * 32  # last candle at the bound minus a few bars
    cs = make_candles(32, start=start)
    assert c.post("/forecast", json=body(candles=cs, pred_len=40)).status_code == 422


def test_tampered_weights_make_service_unavailable(tmp_path):
    """Right names/revisions but wrong bytes: Engine.load must refuse (503), not load them."""
    from fastapi.testclient import TestClient

    from forecaster.download_models import PINNED

    manifest = {"kronos_commit": "x"}
    for key, spec in PINNED.items():
        d = tmp_path / spec["dir"]
        d.mkdir()
        for name in spec["files"]:
            (d / name).write_bytes(b"not the pinned weights")
        manifest[key] = {"repo": spec["repo"], "revision": spec["revision"], "dir": spec["dir"]}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with TestClient(build(Settings(model_dir=str(tmp_path)))) as c:
        r = c.get("/healthz")
        assert r.status_code == 503 and "verification" in r.json()["detail"]


def test_manifest_revision_mismatch_is_unavailable(tmp_path):
    from fastapi.testclient import TestClient

    (tmp_path / "manifest.json").write_text(
        json.dumps({"model": {"revision": "bad"}, "tokenizer": {"revision": "bad"}})
    )
    with TestClient(build(Settings(model_dir=str(tmp_path)))) as c:
        assert c.get("/healthz").status_code == 503


def test_manifest_dir_cannot_redirect_loading(tmp_path):
    """A manifest pointing at another folder must be refused, never loaded from."""
    from fastapi.testclient import TestClient

    from forecaster.download_models import PINNED

    manifest = {"kronos_commit": "x"}
    for key, spec in PINNED.items():
        manifest[key] = {"repo": spec["repo"], "revision": spec["revision"], "dir": "elsewhere"}
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "pytorch_model.bin").write_bytes(b"would be unpickled")
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with TestClient(build(Settings(model_dir=str(tmp_path)))) as c:
        r = c.get("/healthz")
        assert r.status_code == 503 and "dir differs" in r.json()["detail"]
