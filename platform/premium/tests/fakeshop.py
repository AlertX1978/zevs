"""A stand-in for the shop behind `httpx.MockTransport`: it checks every signature as the contract
says and answers with documents signed by the test keys."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from zevs_premium import signing

from tests import contract

T0 = 1798366862


class Cut(httpx.SyncByteStream):
    def __init__(self, data: bytes) -> None:
        self.data = data

    def __iter__(self):
        yield self.data
        raise httpx.ReadError("cut off")


class Shop:
    def __init__(self) -> None:
        self.now = T0  # the true time, the server's
        self.state = "active"
        self.order = "none"
        self.again_in = 86400
        self.reason = ""  # of the notice; "" is the usual one for the state
        self.requested_at = 0  # of an open refund request: its notice bears this time
        self.release: tuple[bytes, bytes, bytes] | None = None  # archive, manifest, signature
        self.offered = True  # whether the licence answer names the package
        self.trouble = ""  # login_page, 403, 500, 429, tls, down
        self.cuts: list[int] = []  # bytes after which the next downloads break off
        self.used_up = 0  # how many downloads answer 403
        self.requests: list[tuple[str, dict, dict]] = []
        self.reports: list[dict] = []
        self.codes: set[str] = set()
        self.tokens: set[str] = set()
        self.leases = 0
        self.transport = httpx.MockTransport(self.handle)

    def count(self, name: str) -> int:
        return sum(1 for path, *_ in self.requests if path.endswith("/" + name))

    def error(self, status: int, code: str, **more) -> httpx.Response:
        body = {"error": code, "message": "invented", "server_time": self.now} | more
        return httpx.Response(status, json=body)

    def signed(self, kind: str, fields: dict) -> dict:
        raw = json.dumps(fields, separators=(",", ":")).encode()
        signature = contract.private("lease").sign(signing.PREFIXES[kind] + raw)
        return {"doc": base64.b64encode(raw).decode(), "sig": signing.b64u_encode(signature)}

    def licence(self, key: str) -> dict:
        cert = contract.data()["documents"]["cert"]
        answer = {
            "state": self.state,
            "order": self.order,
            "lease": None,
            "notice": None,
            "cert": {"doc": cert["doc"], "sig": cert["sig"]},
            "package": None,
            "account": None if self.state == "reconnect" else "a***@example.com",
            # the contract: an ended licence is asked about again after 5 minutes, whatever ended it
            "again_in": 300 if self.state == "ended" else self.again_in,
            "server_time": self.now,
        }
        base = {"format": 1, "product": "zevs-premium", "key": key}
        if self.state == "active":
            self.leases += 1
            answer["lease"] = self.signed(
                "lease",
                base
                | {
                    "kind": "lease",
                    "lease": f"{self.leases:032x}",
                    "licence": "1" * 32,
                    "issued_at": self.now,
                    "renew_at": self.now + 86400,
                    "valid_until": self.now + 14 * 86400,
                    "rights": {},
                },
            )
            if self.release and self.offered:
                manifest = json.loads(self.release[1])
                answer["package"] = {"version": manifest["version"], "sha256": manifest["sha256"]}
        if self.state in ("ended", "moved"):
            reason = self.reason or {"ended": "refunded", "moved": "disconnected"}[self.state]
            answer["notice"] = self.signed(
                "notice",
                base
                | {"kind": "notice", "state": self.state, "reason": reason}
                | {"at": self.requested_at if reason == "refund_requested" else self.now},
            )
        return answer

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = request.content
        headers = {k.lower(): v for k, v in request.headers.items()}
        self.requests.append((path, headers, json.loads(body) if body else {}))
        if self.trouble == "down":
            raise httpx.ConnectError("no route")
        if self.trouble == "tls":
            raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] invented")
        if self.trouble == "login_page":
            return httpx.Response(200, text="<html>Sign in to the hotel network</html>")
        if self.trouble == "403":
            return httpx.Response(403, text="blocked")
        if self.trouble == "500":
            return self.error(500, "server_error")
        if self.trouble == "429":
            return self.error(429, "limited", retry_after=60)
        assert "cookie" not in headers and "origin" not in headers
        stamp = int(headers["zevs-time"])
        text = signing.request_text(request.method, path, stamp, body)
        public = signing.b64u_decode(headers["zevs-key"])
        try:
            Ed25519PublicKey.from_public_bytes(public).verify(
                signing.b64u_decode(headers["zevs-signature"]), text.encode()
            )
        except InvalidSignature:
            return self.error(401, "bad_signature")
        if abs(stamp - self.now) > 300:
            return self.error(401, "wrong_time")
        name = path.removeprefix("/api/licence/v1/")
        sent = json.loads(body) if body else {}
        if name == "connect":
            if sent["code"] not in self.codes:
                return self.error(409, "code_invalid")
            self.codes.discard(sent["code"])
            return httpx.Response(200, json=self.licence(headers["zevs-key"]))
        if name in ("lease", "disconnect"):
            if name == "disconnect":
                self.state = "moved"
            return httpx.Response(200, json=self.licence(headers["zevs-key"]))
        if name == "report":
            self.reports.append(sent)
            return httpx.Response(204)
        if name == "package":
            return httpx.Response(200, json=self.package(sent))
        assert name == "file"
        return self.file(headers)

    def ask_for_a_refund(self) -> None:
        self.state, self.reason, self.again_in = "ended", "refund_requested", 300
        self.requested_at = self.now

    def keep_premium(self) -> None:
        self.state, self.reason = "active", ""

    def package(self, sent: dict) -> dict:
        if self.state != "active":
            known = self.state in ("ended", "no_licence")
            return {"state": "no_licence" if known else "not_connected"}
        if not self.release:
            return {"state": "none_for_version", "again_in": 3600}
        archive, manifest, signature = self.release
        fields = json.loads(manifest)
        if fields["package"]["fits"] != sent["free_version"]:
            return {"state": "none_for_version", "again_in": 3600}
        if sent["have"] == hashlib.sha256(archive).hexdigest():
            return {"state": "current"}
        token = secrets.token_urlsafe(32)
        self.tokens.add(token)
        return {
            "state": "offer",
            "manifest": base64.b64encode(manifest).decode(),
            "signature": base64.b64encode(signature).decode(),
            "size": len(archive),
            "token": token,
            "expires_in": 600,
        }

    def file(self, headers: dict) -> httpx.Response:
        token = headers["authorization"].removeprefix("Zevs ")
        if token not in self.tokens or self.used_up or self.state != "active":
            self.used_up = max(0, self.used_up - 1)
            return self.error(403, "not_allowed")
        archive = self.release[0]
        start = 0
        if "range" in headers:
            start = int(headers["range"].removeprefix("bytes=").removesuffix("-"))
        data = archive[start:]
        extra = {}
        if "range" in headers:
            extra = {"content-range": f"bytes {start}-{len(archive) - 1}/{len(archive)}"}
        status = 206 if "range" in headers else 200
        if self.cuts:
            return httpx.Response(status, headers=extra, stream=Cut(data[: self.cuts.pop(0)]))
        return httpx.Response(status, headers=extra, stream=httpx.ByteStream(data))
