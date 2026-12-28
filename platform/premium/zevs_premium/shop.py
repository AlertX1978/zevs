"""Talk to the shop (spec 2.6 and 4.2) and make what a person takes there (2.3 and 2.4).

No cookie, no redirect, certificate checks never off. `HTTPS_PROXY` and `NO_PROXY` of the agent's
environment are used. Only a JSON answer of the shop counts; anything else (a sign-in page of a
hotel, a broken proxy) is a failure that changes nothing.
"""

from __future__ import annotations

import json
import re
import ssl
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx

from .package import file_sha256
from .signing import b64u_encode, public_bytes, signed_headers

BASE = "/api/licence/v1"
MAX_ANSWER = 64 * 1024
# a question must not hold the agent long: it answers the page between them
QUESTION_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
FILE_TIMEOUT = httpx.Timeout(20.0, read=60.0)
LICENCE_STATES = ("active", "no_licence", "ended", "moved", "reconnect")
PACKAGE_STATES = ("offer", "current", "none_for_version", "no_licence", "not_connected")
WAITS = (2, 5, 15, 60, 300)
LAST_WAIT = 900
TOKENS_WITHOUT_PROGRESS = 3
LOOPBACK = {"127.0.0.1": 1, "localhost": 2, "[::1]": 3}
BACK_PATH = "/premium/connect"

_CODE = re.compile(r"[0-9A-HJKMNP-TV-Z]{20}")


class ShopError(Exception):
    """A request that did not succeed. `code` is the shop's, or `network`, `tls`, `bad_answer`."""

    def __init__(self, code: str, status: int = 0, body: dict | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.body = body or {}

    @property
    def retry_after(self) -> int | None:
        """429 and 503 are not failures: wait this long."""
        if self.status not in (429, 503):
            return None
        value = self.body.get("retry_after")
        return value if type(value) is int and 0 < value <= 3600 else 60


def _network_error(exc: Exception) -> ShopError:
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, ssl.SSLError):
            return ShopError("tls")
        seen = seen.__cause__ or seen.__context__
    return ShopError("tls" if "CERTIFICATE_VERIFY" in str(exc) else "network")


class Shop:
    def __init__(
        self,
        url: str,
        key,
        free_version: str,
        arch: str,
        clock: Callable[[], float] = time.time,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.key = key
        self.free_version = free_version
        self.arch = arch
        self.clock = clock
        self.transport = transport
        self.offset = 0  # corrects `Zevs-Time` only; `server_time` is not signed
        self.server_time: int | None = None
        self.answered_at: float | None = None
        self.before_request: Callable[[], None] = lambda: None

    # ---- one request

    def _client(self, timeout: httpx.Timeout = QUESTION_TIMEOUT) -> httpx.Client:
        return httpx.Client(
            transport=self.transport,
            timeout=timeout,
            follow_redirects=False,
            headers={"User-Agent": f"Zevs/{self.free_version}"},
        )

    def _headers(self, method: str, path: str, body: bytes) -> dict[str, str]:
        stamp = int(self.clock()) + self.offset
        return signed_headers(self.key, method, path, stamp, body)

    def _heard(self, body: dict) -> None:
        if type(body.get("server_time")) is int:
            self.server_time, self.answered_at = body["server_time"], self.clock()

    def _refusal(self, response: httpx.Response) -> ShopError:
        try:
            response.read()
            body = response.json()
            code = body["error"]
            if not isinstance(code, str):
                raise ValueError("error")
        except (httpx.HTTPError, ValueError, KeyError, TypeError, RecursionError):
            busy = response.status_code if response.status_code in (429, 503) else 0
            return ShopError("bad_answer", busy)
        self._heard(body)
        return ShopError(code, response.status_code, body)

    def _post(self, name: str, value: dict) -> dict | None:
        path = f"{BASE}/{name}"
        body = json.dumps(value, separators=(",", ":")).encode()
        for attempt in (1, 2):
            self.before_request()
            headers = self._headers("POST", path, body) | {"Content-Type": "application/json"}
            try:
                with self._client() as client:
                    with client.stream(
                        "POST", self.url + path, content=body, headers=headers
                    ) as response:
                        if response.status_code == 204:
                            return None
                        if response.status_code != 200:
                            raise self._refusal(response)
                        data = bytearray()
                        for block in response.iter_bytes():
                            data += block
                            if len(data) > MAX_ANSWER:
                                raise ShopError("bad_answer")
            except httpx.HTTPError as exc:
                raise _network_error(exc) from exc
            except ShopError as error:
                server = error.body.get("server_time")
                if error.code != "wrong_time" or attempt == 2 or type(server) is not int:
                    raise
                self.offset = server - int(self.clock())
                continue
            try:
                answer = json.loads(bytes(data))
            except (ValueError, RecursionError) as exc:
                raise ShopError("bad_answer") from exc
            if not isinstance(answer, dict):
                raise ShopError("bad_answer")
            self._heard(answer)
            return answer
        raise ShopError("wrong_time")

    # ---- the endpoints

    def _licence(self, name: str, value: dict) -> dict:
        answer = self._post(name, value)
        if answer is None or answer.get("state") not in LICENCE_STATES:
            raise ShopError("bad_answer")
        return answer

    def connect(self, code: str) -> dict:
        return self._licence(
            "connect", {"code": code, "free_version": self.free_version, "arch": self.arch}
        )

    def lease(self, lease: dict | None, attempt: str, package: str) -> dict:
        sent = None if lease is None else {"doc": lease.get("doc"), "sig": lease.get("sig")}
        return self._licence(
            "lease",
            {
                "lease": sent,
                "attempt": attempt,
                "free_version": self.free_version,
                "arch": self.arch,
                "package": package,
            },
        )

    def package(self, have: str) -> dict:
        answer = self._post("package", {"free_version": self.free_version, "have": have})
        if answer is None or answer.get("state") not in PACKAGE_STATES:
            raise ShopError("bad_answer")
        return answer

    def report(self, sha256: str, result: str, reason: str | None) -> None:
        self._post("report", {"sha256": sha256, "result": result, "reason": reason})

    def disconnect(self) -> dict:
        return self._licence("disconnect", {})

    @contextmanager
    def file(self, token: str, offset: int) -> Iterator[tuple[bool, Iterator[bytes]]]:
        """(is it the rest from `offset`, the blocks). Without `Range` the whole file comes."""
        path = f"{BASE}/file"
        headers = self._headers("GET", path, b"") | {
            "Authorization": f"Zevs {token}",
            "Accept-Encoding": "identity",
        }
        if offset:
            headers["Range"] = f"bytes={offset}-"
        try:
            with self._client(FILE_TIMEOUT) as client:
                with client.stream("GET", self.url + path, headers=headers) as response:
                    if response.status_code not in (200, 206):
                        raise self._refusal(response)
                    rest = response.status_code == 206
                    if rest and not response.headers.get("content-range", "").startswith(
                        f"bytes {offset}-"
                    ):
                        raise ShopError("bad_answer")
                    yield rest, response.iter_raw()
        except httpx.HTTPError as exc:
            raise _network_error(exc) from exc


def download(
    shop: Shop,
    token: str,
    part: Path,
    size: int,
    sha256: str,
    *,
    new_token: Callable[[], str],
    wait: Callable[[float, str], None],
    progress: Callable[[int], None] = lambda done: None,
) -> None:
    """
    Load the file to `part`, going on where it broke off. Never more bytes than `size`. A wrong
    SHA-256 is loaded once more from the start. `wait` may raise to give up.
    """
    part.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        waited = unhelped = 0
        while True:
            have = part.stat().st_size if part.exists() else 0
            if have > size:
                part.unlink()
                continue
            if have == size:
                break
            try:
                with shop.file(token, have) as (rest, blocks):
                    done = have if rest else 0
                    with open(part, "ab" if rest else "wb") as out:
                        for block in blocks:
                            out.write(block[: size - done])
                            done += len(block)
                            progress(min(done, size))
                            if done > size:
                                raise ShopError("checksum")
                if part.stat().st_size < size:
                    raise ShopError("network")  # cut off without an error
            except ShopError as error:
                if part.exists() and part.stat().st_size > have:
                    waited = unhelped = 0
                if error.code == "checksum":
                    break
                if error.code == "not_allowed":  # used up or old: a new token, the same byte
                    unhelped += 1
                    if unhelped > TOKENS_WITHOUT_PROGRESS:
                        raise
                    token = new_token()
                    continue
                if error.code == "bad_range":
                    part.unlink(missing_ok=True)
                seconds = WAITS[waited] if waited < len(WAITS) else LAST_WAIT
                waited += 1
                wait(error.retry_after or seconds, error.code)
                if error.code == "not_found":
                    token = new_token()
        if part.exists() and part.stat().st_size == size and file_sha256(part) == sha256:
            return
        part.unlink(missing_ok=True)
    raise ShopError("checksum")


# ---- what a person takes to the shop --------------------------------------------------------------


def place_of(host: str) -> tuple[int, int]:
    """(where the browser goes back, port) of a checked `Host` header. 0: no way back."""
    host = host.strip().lower()
    if host.startswith("["):
        name, _, rest = host.partition("]")
        name, port = name + "]", rest.removeprefix(":")
    else:
        name, _, port = host.partition(":")
    where = LOOPBACK.get(name, 0)
    number = int(port) if port.isdigit() and int(port) <= 0xFFFF else (80 if not port else 0)
    return (where, number) if number else (0, 0)


def connect_link(url: str, key, host: str, state: bytes, free_version: str) -> str:
    """`https://zevs.app/connect/<request>`: 58 bytes, 78 letters."""
    where, port = place_of(host)
    version = b"".join(int(number).to_bytes(2, "big") for number in free_version.split("."))
    request = bytes((1, where)) + port.to_bytes(2, "big") + public_bytes(key) + state + version
    if len(request) != 58:
        raise ValueError("free version or state of the wrong form")
    return f"{url}/connect/{b64u_encode(request)}"


def canonical_code(typed: str) -> str | None:
    """A typed code as the shop takes it, or None."""
    if not typed.isascii() or len(typed) > 80:
        return None
    text = typed.upper().replace(" ", "").replace("-", "").strip()
    if not text.startswith("CONN"):
        return None
    body = text[4:].replace("O", "0").replace("I", "1").replace("L", "1")
    if not _CODE.fullmatch(body):
        return None
    return "CONN-" + "-".join(body[i : i + 5] for i in range(0, 20, 5))
