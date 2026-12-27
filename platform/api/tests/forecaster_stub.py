"""
Patch 5.3 test helper: a STUB of the Kronos forecaster (platform/forecaster) on a loopback port.

It speaks the same HTTP API (`GET /healthz`, `GET /info`, `POST /forecast`, optional `X-Forecaster-Token`)
and answers with a deterministic function of the candles it receives (a straight-line extrapolation of the
last eight closes), recording every request. Switches: `down` (answer 503 on /healthz and /info),
`busy` (answer 503 to the next N forecasts), `reject` (422), `delay` (seconds per forecast), `bad_answer`.
Patch D61: `fast` = True makes it the fast engine (`/info` names the engine, its version, a fingerprint, `ready`;
every answer carries the fingerprint), `batch` = True answers `POST /forecast/batch` (up to 32 items, the answer
of every item as the single route gives it) and `/info` then reports `batch.workers` (`workers`); `batch_status`
answers the batch route with that HTTP status instead (a pool that gave up: 409); `batch_sizes` records the size
of every batch request.
Unit tests never depend on a running forecaster or on torch.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

INFO = {
    "model": "NeoQuasar/Kronos-small",
    "revision": "901c26c1332695a2a8f243eb2f37243a37bea320",
    "tokenizer": "NeoQuasar/Kronos-Tokenizer-base",
    "tokenizer_revision": "0e0117387f39004a9016484a186a908917e22426",
    "kronos_commit": "67b630e67f6a18c9e9be918d9b4337c960db1e9a",
    "context_length": 512,
    "torch_version": "2.12.1+cpu",
    "threads": 8,
    "deterministic_algorithms": True,
}


def predict(body: dict[str, Any]) -> dict[str, Any]:
    candles = body["candles"]
    closes = [c["close"] for c in candles]
    slope = (closes[-1] - closes[-9]) / 8.0
    step = body["interval_seconds"]
    predicted = []
    for k in range(1, body["pred_len"] + 1):
        close = closes[-1] + slope * k
        predicted.append(
            {
                "ts": candles[-1]["ts"] + step * k,
                "open": close,
                "high": close * 1.0005,
                "low": close * 0.9995,
                "close": close,
                "volume": 1.0,
                "amount": 1.0,
            }
        )
    quantiles = None
    if body["sample_count"] > 1:
        last = predicted[-1]["close"]
        quantiles = [
            {"ts": p["ts"], "p10": p["close"] * 0.999, "p50": p["close"], "p90": p["close"] * 1.001}
            for p in predicted
        ]
        quantiles[-1]["p90"] = last * 1.002
    return {
        "predicted": predicted,
        "quantiles": quantiles,
        "model": "NeoQuasar/Kronos-small@901c26c1332695a2a8f243eb2f37243a37bea320"[:50],
        "elapsed_ms": 12.5,
        "queue_ms": 0.0,
        "sample_count": body["sample_count"],
        "seed": body["seed"],
    }


class StubForecaster:
    def __init__(self, token: str = "") -> None:
        self.token = token
        self.requests: list[dict[str, Any]] = []
        self.down = False
        self.info_down = False  # /info answers 503 while /healthz stays up
        self.busy = 0
        self.reject = False
        self.reject_distinct = (
            0  # the first N distinct windows (by last candle) are rejected for good
        )
        self._rejected_windows: set[Any] = set()
        self.bad_answer = False
        self.delay = 0.0
        self.fast = False
        self.fingerprint = "f" * 64
        self.ready = True
        self.batch = False
        self.workers = 6
        self.batch_status = 0
        self.batch_sizes: list[int] = []
        self.batch_fail_items: set[int] = set()  # seeds whose item answers 504 once (a worker lost)
        self.info = dict(INFO)
        self.down_detail = (
            "model loading"  # what /healthz says while `down` (an old forecaster named a command)
        )
        self.lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def _send(self, status: int, doc: Any) -> None:
                raw = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _auth(self) -> bool:
                if stub.token and self.headers.get("X-Forecaster-Token") != stub.token:
                    self._send(401, {"detail": "missing or invalid X-Forecaster-Token"})
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/healthz":
                    if stub.down:
                        self._send(503, {"status": "unavailable", "detail": stub.down_detail})
                    else:
                        self._send(200, {"status": "ok"})
                elif self.path == "/info":
                    if not self._auth():
                        return
                    if stub.down or stub.info_down:
                        self._send(503, {"detail": "model loading"})
                    else:
                        self._send(200, stub.info_doc())
                else:
                    self._send(404, {})

            def _batch(self, body: dict[str, Any]) -> None:
                items = body.get("items") or []
                with stub.lock:
                    stub.batch_sizes.append(len(items))
                    stub.requests.extend(items)
                    busy = stub.busy > 0
                    stub.busy = max(0, stub.busy - 1)
                if stub.delay:
                    time.sleep(stub.delay * len(items))
                if stub.batch_status:
                    self._send(stub.batch_status, {"detail": "the batch workers are not available"})
                elif len(items) > 32:
                    self._send(422, {"detail": "at most 32 items in one batch"})
                elif stub.down or busy:
                    self._send(503, {"detail": "forecaster busy (batch queue full)"})
                else:
                    results: list[dict[str, Any]] = []
                    for item in items:
                        if item.get("seed") in stub.batch_fail_items:
                            stub.batch_fail_items.discard(item.get("seed"))
                            results.append({"ok": False, "status": 504, "detail": "timeout"})
                        elif stub.reject or stub.rejects_window(item):
                            results.append(
                                {
                                    "ok": False,
                                    "status": 422,
                                    "detail": "candles must be evenly spaced",
                                }
                            )
                        else:
                            results.append({"ok": True, "forecast": stub.answer(item)})
                    self._send(
                        200, {"results": results, "elapsed_ms": 1.0, "workers": stub.workers}
                    )

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/forecast/batch" and stub.batch:
                    if self._auth():
                        self._batch(body)
                    return
                if self.path != "/forecast" or not self._auth():
                    if self.path != "/forecast":
                        self._send(404, {})
                    return
                with stub.lock:
                    stub.requests.append(body)
                    busy = stub.busy > 0
                    stub.busy = max(0, stub.busy - 1)
                if stub.delay:
                    time.sleep(stub.delay)
                if stub.down:
                    self._send(503, {"detail": "model loading"})
                elif busy:
                    self._send(503, {"detail": "forecaster busy (queue full)"})
                elif stub.reject or stub.rejects_window(body):
                    self._send(422, {"detail": "candles must be evenly spaced"})
                elif stub.bad_answer:
                    self._send(200, {"predicted": []})
                else:
                    self._send(200, stub.answer(body))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def answer(self, body: dict[str, Any]) -> dict[str, Any]:
        doc = predict(body)
        if self.fast:
            doc = {**doc, "engine": "fast", "fingerprint": self.fingerprint}
        return doc

    def info_doc(self) -> dict[str, Any]:
        doc = dict(self.info)
        if self.fast:
            doc.update(
                kronos_commit=f"{doc['kronos_commit']}+d61-1-fast",
                engine="fast",
                engine_version="d61-1",
                fast_threads=1,
                fingerprint=self.fingerprint,
                ready=self.ready,
                not_ready_reason=None if self.ready else "the batch workers are starting",
                batch={
                    "workers": self.workers if self.batch and not self.batch_status else 0,
                    "max_items": 32,
                },
            )
        elif self.batch:
            doc["batch"] = {"workers": self.workers, "max_items": 32}
        return doc

    def rejects_window(self, body: dict[str, Any]) -> bool:
        last = body["candles"][-1]["ts"]
        with self.lock:
            if last in self._rejected_windows:
                return True
            if len(self._rejected_windows) < self.reject_distinct:
                self._rejected_windows.add(last)
                return True
        return False

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
