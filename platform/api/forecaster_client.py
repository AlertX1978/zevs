"""
Patch 5.3: the platform's client of the optional Kronos forecaster (Patch 5.2a), standard library only.

The forecaster is an internal HTTP service of the compose network (`http://forecaster:8090`, compose
profile `forecast`, no host port). This module is what platform-api uses to check it (deploy warning,
Settings status, backtest pre-flight) and to ask it for forecasts when it precomputes a backtest's
forecast table. `node/kronos_feed.py` has its own small copy of the request/response handling for the live
path (the node image shares no code with the API image; `tests/test_kronos_prep.py` checks the two agree).

Everything that can go wrong is a `ForecasterError` with a `kind`, never a bare exception:

* `unreachable`  the service is not running / not on the network (it starts with the lab since Patch D73)
* `timeout`      no answer in time
* `busy`         HTTP 503 (queue full / queue timeout) or 504: try again later
* `auth`         HTTP 401: `FORECASTER_TOKEN` is wrong
* `rejected`     HTTP 4xx other than 401: this request is invalid (the message says why)
* `bad_response` the answer is not what the service promises

Patch D61: the forecaster has two engines (`/info` says which): `exact` (the 5.2a loop, one forecast at a time)
and `fast` (its own numbers, a fingerprint, worker processes behind `POST /forecast/batch`). `model_pin` makes a
cache key of each engine that no other engine can produce; `forecast_batch` asks for many forecasts in one request
when `/info` offers workers (`batch_capacity`), else the callers go on one by one.
"""

from __future__ import annotations

import http.client
import json
import math
import select
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# Bump when the forecaster's inference code changes in a way that can change a forecast: it is part of every
# cache key (the pinned model / tokenizer revisions, the Kronos commit and the torch build come from /info).
FORECASTER_CODE_VERSION = "5.2a-1"
# Patch D61: the code version of the fast engine's forecasts (the exact engine keeps the one above).
FAST_CODE_VERSION = "d61-1"
# the sampling parameters every request uses (the service defaults; part of the cache key)
SAMPLING = {"T": 1.0, "top_p": 0.9, "top_k": 0}

REQUEST_TIMEOUT_S = 150.0  # a little above the service's own 120 s inference limit
HEALTH_TIMEOUT_S = 3.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
BATCH_RESPONSE_BYTES = 16 * 1024 * 1024
BATCH_TIMEOUT_S = 330.0  # a little above the service's own batch limit (300 s)
BATCH_ITEMS = 16  # forecasts per batch request (the service allows 32)
BATCH_POLL_S = 0.5  # how often a waiting batch call looks at its abort flag

# reference figures: one sample, 8 threads, 400 candles, 30 steps
REF_SECONDS = 3.27
REF_LOOKBACK = 400
REF_HORIZON = 30
# Patch D61: the fast engine, ONE thread, one sample, reference figures:
# 64 / 10 0.14 s, 128 / 10 0.21 s, 256 / 10 0.41 s, 128 / 24 0.33 s, 400 / 30 0.72 s. The first step runs the
# lookback once (a cost per lookback bar), every later step one row (a cost per horizon step); the fit below
# is a little higher than every one of those figures.
FAST_BASE_S = 0.02
FAST_PER_LOOKBACK_S = 0.0013
FAST_PER_STEP_S = 0.0081
FAST_BATCH_EFFICIENCY = 0.6  # 6 workers ran 3.6 times faster than the same forecasts one by one


class ForecasterError(Exception):
    """
    A failed call to the forecaster; `kind` says which way (see the module text).
    """

    def __init__(self, kind: str, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status = status  # the HTTP status when there was one


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:  # noqa: D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def estimate_seconds(lookback: int, horizon: int, samples: int, engine: str = "exact") -> float:
    """
    Seconds one forecast takes, scaled from the benchmark: every decoding step re-reads the whole
    context, so the cost is about horizon x (lookback + horizon / 2); extra samples cost 0.7 each (4
    samples ~ 3.1x, 16 ~ 11.5x). Patch D61: the same shape of
    figure for the fast engine, from its own benchmark (one thread).
    """
    more_samples = 1.0 + 0.7 * (max(1, samples) - 1)
    if engine == "fast":
        return (
            FAST_BASE_S + FAST_PER_LOOKBACK_S * lookback + FAST_PER_STEP_S * horizon
        ) * more_samples
    work = horizon * (lookback + horizon / 2.0)
    ref = REF_HORIZON * (REF_LOOKBACK + REF_HORIZON / 2.0)
    return REF_SECONDS * work / ref * more_samples


def batch_speedup(workers: int) -> float:
    """
    Patch D61: how many times faster than one at a time a cold preparation runs with this many batch
    workers (measured with 6 workers).
    """
    w = max(0, int(workers))
    return 1.0 if w <= 0 else max(1.0, w * FAST_BATCH_EFFICIENCY)


def batch_workers_of(info: Any) -> int:
    """
    Patch D61: the number of ready batch workers an `/info` answer reports (0 = none, an exact engine or an
    older service).
    """
    batch = info.get("batch") if isinstance(info, dict) else None
    try:
        return max(0, int(batch.get("workers") or 0)) if isinstance(batch, dict) else 0
    except (TypeError, ValueError, AttributeError):
        return 0


PIN_KEYS = (
    "model",
    "revision",
    "tokenizer",
    "tokenizer_revision",
    "kronos_commit",
    "torch_version",
    "deterministic_algorithms",
)


def model_pin(info: dict[str, Any]) -> dict[str, Any]:
    """
    What identifies the model and the inference stack in a cache key: the service's `/info` fields that
    can change a forecast, plus a code version.

    Patch D61: an exact engine (or an older service, which has no `engine` field) gives EXACTLY the pin of
    before, so the forecasts stored under it stay valid. A fast engine adds its name, its code version, its
    own version and its numeric fingerprint: every key of the fast engine differs from every key of the
    exact one, and a changed fingerprint (another library build, another CPU instruction path) is a new set
    of keys. Raises `ForecasterError` when a fast service is not ready (it reports no usable fingerprint).
    """
    base = {k: info.get(k) for k in PIN_KEYS}
    if info.get("engine") != "fast":
        return {**base, "code_version": FORECASTER_CODE_VERSION}
    fingerprint = info.get("fingerprint")
    if not info.get("ready", False) or not isinstance(fingerprint, str) or not fingerprint:
        reason = str(info.get("not_ready_reason") or "the fast engine is not ready")
        raise ForecasterError("busy", reason[:300])
    return {
        **base,
        "code_version": FAST_CODE_VERSION,
        "engine": "fast",
        "engine_version": info.get("engine_version"),
        "fingerprint": fingerprint,
    }


def engine_of(pin: dict[str, Any] | None) -> str:
    """`"fast"` or `"exact"`: the engine a pin belongs to (a pin of before D61 is exact)."""
    return "fast" if isinstance(pin, dict) and pin.get("engine") == "fast" else "exact"


def engine_id(pin: dict[str, Any] | None) -> str:
    """
    A short identity of the forecasts a pin stands for, for comparing runs and results: `exact:5.2a-1`, or
    `fast:d61-1:<first 12 of the fingerprint>`. Two results are comparable only when this is equal.
    """
    if not isinstance(pin, dict):
        return ""
    version = str(pin.get("code_version") or "")
    if engine_of(pin) == "fast":
        ident = f"fast:{version}:{str(pin.get('fingerprint') or '')[:12]}"
    else:
        ident = f"exact:{version}"
    return ident


def answer_matches_pin(answer: dict[str, Any], pin: dict[str, Any] | None) -> bool:
    """
    Patch D61: whether a forecast answer was made by the engine `pin` stands for. A fast engine tags every
    answer with its fingerprint; an exact engine (and every service of before D61) tags none. A forecaster
    that was switched between the planning and the answer fails this check, so its numbers are never
    stored under the other engine's keys.
    """
    if engine_of(pin) == "fast":
        return answer.get("fingerprint") == (pin or {}).get("fingerprint")
    return "fingerprint" not in answer


def engine_label(pin: dict[str, Any] | None) -> str:
    """The engine in plain words for the Settings page."""
    if not isinstance(pin, dict):
        return ""
    if engine_of(pin) == "fast":
        return f"fast (version {pin.get('code_version')})"
    return "exact"


def summarize(
    response: dict[str, Any], horizon: int | None = None
) -> tuple[float, float, float, float | None]:
    """
    `(close, high, low, spread)` of a forecast response: the predicted close of the LAST horizon bar, the
    highest predicted high and the lowest predicted low over the horizon, and the p90 - p10 spread of the
    sampled closes of the last bar (None with a single sample). Raises `ForecasterError("bad_response")`.
    """
    try:
        steps = response["predicted"]
        if horizon is not None and len(steps) != horizon:
            raise ValueError("wrong number of predicted steps")
        close = float(steps[-1]["close"])
        high = max(float(s["high"]) for s in steps)
        low = min(float(s["low"]) for s in steps)
        quantiles = response.get("quantiles")
        spread = None
        if quantiles:
            spread = float(quantiles[-1]["p90"]) - float(quantiles[-1]["p10"])
    except (KeyError, IndexError, TypeError, ValueError):
        raise ForecasterError(
            "bad_response", "the forecast answer has an unexpected shape"
        ) from None
    values = [close, high, low, *([] if spread is None else [spread])]
    if (
        not all(math.isfinite(v) for v in values)
        or close <= 0
        or high <= 0
        or low <= 0
        or (spread is not None and spread < 0)
    ):
        raise ForecasterError(
            "bad_response", "the forecast answer holds a non-finite or non-positive price"
        )
    return close, high, low, spread


def candles_payload(
    rows: list[tuple[int, float, float, float, float, float]],
) -> list[dict[str, Any]]:
    """
    The `candles` of a request from `(open_ns, o, h, l, c, v)` rows: `ts` is the bar OPEN in epoch seconds.
    """
    return [
        {
            "ts": int(t) // 1_000_000_000,
            "open": o,
            "high": h,
            "low": low,
            "close": c,
            "volume": v,
        }
        for t, o, h, low, c, v in rows
    ]


def plain_detail(text: str) -> str:
    """
    Patch D73: an answer of a forecaster from before the patch names a docker command when the model
    files are missing. The owner never sees a command: it is said in plain words instead.
    """
    if "docker compose" in text.lower() or "forecaster-download" in text.lower():
        return "the model files are not installed (an install step, see the README)"
    return text


class ForecasterClient:
    """
    One forecaster (`url`, optional shared `token`). Blocking calls: run them in a worker thread.
    """

    def __init__(self, url: str, token: str = "", *, timeout_s: float = REQUEST_TIMEOUT_S) -> None:
        self.url = url.strip().rstrip("/")
        self.token = token.strip()
        self.timeout_s = timeout_s
        if self.url:
            parts = urllib.parse.urlsplit(self.url)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
                raise ValueError(
                    "the forecaster URL must be http(s)://host[:port] without credentials"
                )

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def _call(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        if not self.url:
            raise ForecasterError("unreachable", "no forecaster URL is configured")
        data = json.dumps(body, separators=(",", ":")).encode() if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method)  # noqa: S310
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if self.token:
            request.add_header("X-Forecaster-Token", self.token)
        try:
            with _OPENER.open(request, timeout=timeout or self.timeout_s) as response:  # noqa: S310
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                raw_error = exc.read(4096) or b""
            except OSError:
                raw_error = b""
            try:
                detail = str(json.loads(raw_error or b"{}").get("detail", ""))[:300]
            except (ValueError, AttributeError):
                pass
            detail = plain_detail(detail)
            if exc.code == 401:
                raise ForecasterError(
                    "auth", "the forecaster refused the token (check FORECASTER_TOKEN)"
                ) from None
            if exc.code in (503, 504):
                raise ForecasterError(
                    "busy", detail or f"the forecaster answered {exc.code}", exc.code
                ) from None
            if 400 <= exc.code < 500:
                raise ForecasterError(
                    "rejected", detail or f"the forecaster answered {exc.code}", exc.code
                ) from None
            raise ForecasterError(
                "unreachable", f"the forecaster answered {exc.code}", exc.code
            ) from None
        except TimeoutError:
            raise ForecasterError("timeout", "the forecaster did not answer in time") from None
        except http.client.HTTPException as exc:
            raise ForecasterError(
                "unreachable", f"the forecaster sent a broken HTTP answer ({type(exc).__name__})"
            ) from None
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, TimeoutError):
                raise ForecasterError("timeout", "the forecaster did not answer in time") from None
            raise ForecasterError(
                "unreachable", f"the forecaster is not reachable ({type(reason).__name__})"
            ) from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ForecasterError("bad_response", "the forecaster answer is too large")
        try:
            return json.loads(raw or b"null")
        except ValueError:
            raise ForecasterError("bad_response", "the forecaster answer is not JSON") from None

    def health(self, timeout: float = HEALTH_TIMEOUT_S) -> dict[str, Any]:
        """
        `{"configured", "reachable", "message", "model"}`; never raises. `model` is `repo@revision`.
        """
        if not self.url:
            return {
                "configured": False,
                "reachable": False,
                "message": "no forecaster URL is configured",
                "model": None,
            }
        try:
            self._call("GET", "/healthz", timeout=timeout)
        except ForecasterError as exc:
            return {"configured": True, "reachable": False, "message": exc.message, "model": None}
        model = None
        engine = None
        workers = 0
        try:
            info = self._call("GET", "/info", timeout=timeout)
            if isinstance(info, dict) and info.get("model"):
                model = f"{info['model']}@{info.get('revision')}"
            if isinstance(info, dict):
                engine = "fast" if info.get("engine") == "fast" else "exact"
            workers = batch_workers_of(info)
        except ForecasterError:
            pass  # healthy but /info refused (token): reachable all the same
        return {
            "configured": True,
            "reachable": True,
            "message": "",
            "model": model,
            "engine": engine,
            "batch_workers": workers,
        }

    def info(self, timeout: float = HEALTH_TIMEOUT_S) -> dict[str, Any]:
        value = self._call("GET", "/info", timeout=timeout)
        if not isinstance(value, dict):
            raise ForecasterError("bad_response", "the forecaster /info answer is not an object")
        return value

    def forecast(
        self,
        rows: list[tuple[int, float, float, float, float, float]],
        interval_seconds: int,
        pred_len: int,
        sample_count: int,
        seed: int,
    ) -> dict[str, Any]:
        """
        One forecast of the candles `rows` (`(open_ns, o, h, l, c, v)`, consecutive closed bars).
        """
        body = {
            "candles": candles_payload(rows),
            "interval_seconds": int(interval_seconds),
            "pred_len": int(pred_len),
            "sample_count": int(sample_count),
            "seed": int(seed),
            **SAMPLING,
        }
        value = self._call("POST", "/forecast", body)
        if not isinstance(value, dict) or not value.get("predicted"):
            raise ForecasterError("bad_response", "the forecast answer has an unexpected shape")
        return value

    # ---- Patch D61: many forecasts in one request ------------------------------------------------
    def batch_capacity(self) -> int:
        """
        Forecasts to put in one batch request: 0 when the service has no batch workers (the exact engine, an
        older service, the pool gave up) or cannot be asked. Looked up from `/info` and kept for a minute.
        """
        now = time.monotonic()
        cached = getattr(self, "_capacity", None)
        if cached is not None and now - cached[0] < 60.0:
            return cached[1]
        try:
            info = self.info()
            workers = batch_workers_of(info) if info.get("engine") == "fast" else 0
            limit = int((info.get("batch") or {}).get("max_items") or BATCH_ITEMS)
        except (ForecasterError, TypeError, ValueError):
            workers, limit = 0, BATCH_ITEMS
        capacity = min(BATCH_ITEMS, max(1, limit)) if workers > 0 else 0
        self._capacity = (now, capacity)
        return capacity

    def batch_failed(self) -> None:
        """
        The service cannot do the batch route now (404, 405 or 409): ask one by one for a while.
        """
        self._capacity = (time.monotonic(), 0)

    def forecast_batch(
        self,
        items: list[tuple[Any, ...]],
        abort: threading.Event | None = None,
    ) -> list[dict[str, Any] | ForecasterError]:
        """
        Forecasts for `items` (each `(rows, interval_seconds, pred_len, sample_count, seed)` as for
        `forecast`), one request, answers in order: a forecast document, or a `ForecasterError` of its own
        (`rejected` for a bad window, `busy` / `unreachable` for one that did not finish). Raises
        `ForecasterError` when the whole request fails. When `abort` is set the connection is closed, which
        stops the work on the service.
        """
        if not self.url:
            raise ForecasterError("unreachable", "no forecaster URL is configured")
        body = {
            "items": [
                {
                    "candles": candles_payload(rows),
                    "interval_seconds": int(interval),
                    "pred_len": int(pred_len),
                    "sample_count": int(samples),
                    "seed": int(seed),
                    **SAMPLING,
                }
                for rows, interval, pred_len, samples, seed in items
            ]
        }
        data = json.dumps(body, separators=(",", ":")).encode()
        parts = urllib.parse.urlsplit(self.url)
        conn_cls = (
            http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        )
        conn = conn_cls(parts.hostname, parts.port, timeout=BATCH_TIMEOUT_S)
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["X-Forecaster-Token"] = self.token
        end = time.monotonic() + BATCH_TIMEOUT_S
        try:
            try:
                conn.request("POST", (parts.path or "") + "/forecast/batch", data, headers)
                sock = conn.sock
                while sock is not None:  # wait for the first byte of the answer, looking at `abort`
                    if abort is not None and abort.is_set():
                        raise ForecasterError("timeout", "the batch request was abandoned")
                    if time.monotonic() > end:
                        raise ForecasterError("timeout", "the forecaster did not answer in time")
                    ready, _, _ = select.select([sock], [], [], BATCH_POLL_S)
                    if ready:
                        break
                response = conn.getresponse()
                raw = response.read(BATCH_RESPONSE_BYTES + 1)
                status = response.status
            except ForecasterError:
                raise
            except TimeoutError:
                raise ForecasterError("timeout", "the forecaster did not answer in time") from None
            except (http.client.HTTPException, OSError) as exc:
                raise ForecasterError(
                    "unreachable", f"the forecaster is not reachable ({type(exc).__name__})"
                ) from None
        finally:
            conn.close()  # also what stops the work on the service when the request was abandoned
        if len(raw) > BATCH_RESPONSE_BYTES:
            raise ForecasterError("bad_response", "the forecaster answer is too large")
        try:
            value = json.loads(raw or b"null")
        except ValueError:
            value = None
        if status != 200:
            detail = str(value.get("detail", ""))[:300] if isinstance(value, dict) else ""
            if status == 401:
                raise ForecasterError("auth", "the forecaster refused the token", status)
            if status in (503, 504):
                raise ForecasterError("busy", detail or f"the forecaster answered {status}", status)
            if 400 <= status < 500:
                raise ForecasterError(
                    "rejected", detail or f"the forecaster answered {status}", status
                )
            raise ForecasterError("unreachable", f"the forecaster answered {status}", status)
        results = value.get("results") if isinstance(value, dict) else None
        if not isinstance(results, list) or len(results) != len(items):
            raise ForecasterError("bad_response", "the batch answer has an unexpected shape")
        out: list[dict[str, Any] | ForecasterError] = []
        for item in results:
            if isinstance(item, dict) and item.get("ok") and isinstance(item.get("forecast"), dict):
                out.append(item["forecast"])
                continue
            code = int(item.get("status") or 0) if isinstance(item, dict) else 0
            text = str(item.get("detail", ""))[:300] if isinstance(item, dict) else ""
            kind = (
                "rejected" if 400 <= code < 500 else "busy" if code in (503, 504) else "unreachable"
            )
            out.append(ForecasterError(kind, text or f"the forecaster answered {code}", code))
        return out
