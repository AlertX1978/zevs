"""
Authentication and request protection.

* The password and two-step sign-in are in `sign_in.py`.
* Session = HttpOnly, SameSite=Strict cookie holding `session_id.expiry.signature` (HMAC-SHA256
  keyed with `PLATFORM_SECRET_KEY`). No server-side session table: the signature is the proof. It also covers
  `generation` of the sign-in file, so that a new value ends every session.
* The step between password and code is a ticket with a signature of its own: it opens nothing else.
* CSRF token = HMAC(secret, "csrf:" + session_id); the SPA reads it from `GET /api/auth/session`
  (or the login response) and sends it in `X-CSRF-Token` on every mutating request.
* Mutating requests must additionally carry an `Origin` header whose host is on the allowlist and a
  `Host` header on the allowlist (defence against DNS rebinding and cross-site requests).
* Login failures are rate limited per client address and globally, with a lockout window.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from .config import Config

SESSION_COOKIE = "platform_session"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _sign(secret: str, message: str) -> str:
    return _b64(hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest())


@dataclass(frozen=True)
class Session:
    session_id: str
    expires: int

    def csrf_token(self, secret: str) -> str:
        return _sign(secret, f"csrf:{self.session_id}")


def issue_session(config: Config, generation: str, now: float | None = None) -> tuple[Session, str]:
    """
    Create a session and return `(session, cookie_value)`.
    """
    now = time.time() if now is None else now
    session = Session(secrets.token_urlsafe(24), int(now + config.session_hours * 3600))
    body = f"{session.session_id}.{session.expires}"
    return session, f"{body}.{_sign(config.secret_key, f'session:{generation}:{body}')}"


def issue_ticket(config: Config, generation: str, now: float | None = None) -> tuple[str, str]:
    """`(id, value)` of the step between the password and the code."""
    now = time.time() if now is None else now
    ticket = secrets.token_urlsafe(18)
    body = f"{ticket}.{int(now + 300)}"
    return ticket, f"{body}.{_sign(config.secret_key, f'ticket:{generation}:{body}')}"


def parse_ticket(
    config: Config, generation: str, value: str, now: float | None = None
) -> str | None:
    """The id of a genuine ticket that has not run out, else None."""
    parts = value.split(".")
    if len(parts) != 3:
        return None
    body = f"{parts[0]}.{parts[1]}"
    expected = _sign(config.secret_key, f"ticket:{generation}:{body}")
    if not hmac.compare_digest(parts[2].encode("utf-8", "replace"), expected.encode()):
        return None
    if not parts[1].isdigit() or int(parts[1]) < (time.time() if now is None else now):
        return None
    return parts[0]


def parse_session(
    config: Config, generation: str | None, cookie: str | None, now: float | None = None
) -> Session | None:
    """
    Validate a cookie value; returns None if missing, malformed, forged or expired.
    """
    if not cookie or generation is None:
        return None
    parts = cookie.split(".")
    if len(parts) != 3:
        return None
    session_id, expires_raw, signature = parts
    body = f"{session_id}.{expires_raw}"
    expected = _sign(config.secret_key, f"session:{generation}:{body}")
    if not hmac.compare_digest(signature.encode("utf-8", "replace"), expected.encode()):
        return None
    try:
        expires = int(expires_raw)
    except ValueError:
        return None
    if expires < (time.time() if now is None else now):
        return None
    return Session(session_id, expires)


def host_only(value: str) -> str:
    """
    Lower-case host without port (IPv6 literals keep their brackets).
    """
    value = value.strip().lower()
    if value.startswith("["):
        end = value.find("]")
        return value[: end + 1] if end != -1 else value
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def origin_allowed(config: Config, request: Request) -> str | None:
    """
    Return an error message if the Host/Origin of `request` is not allowed, else None.
    """
    host = request.headers.get("host", "")
    if host_only(host) not in config.allowed_hosts:
        return f"host {host!r} is not allowed"
    origin = request.headers.get("origin")
    if origin is None:
        return "missing Origin header"
    parts = urlsplit(origin)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "invalid Origin header"
    origin_host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    if origin_host.lower() not in config.allowed_hosts:
        return f"origin {origin!r} is not allowed"
    return None


class LoginLimiter:
    """
    Sliding-window failure counter per key plus a global ceiling.
    """

    def __init__(
        self,
        per_key: int = 5,
        global_limit: int = 30,
        window_secs: int = 300,
        lockout_secs: int = 300,
    ) -> None:
        self.per_key = per_key
        self.global_limit = global_limit
        self.window = window_secs
        self.lockout = lockout_secs
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}
        self._global: deque[float] = deque()

    def _prune(self, q: deque[float], now: float) -> None:
        while q and now - q[0] > self.window:
            q.popleft()

    def retry_after(self, key: str, now: float | None = None) -> int:
        """
        Seconds until another attempt is allowed (0 = allowed).
        """
        now = time.time() if now is None else now
        with self._lock:
            q = self._failures.setdefault(key, deque())
            self._prune(q, now)
            self._prune(self._global, now)
            waits = []
            if len(q) >= self.per_key:
                waits.append(q[-1] + self.lockout - now)
            if len(self._global) >= self.global_limit:
                waits.append(self._global[-1] + self.lockout - now)
            return max(0, int(max(waits) + 1)) if waits and max(waits) > 0 else 0

    def record_failure(self, key: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            self._failures.setdefault(key, deque()).append(now)
            self._global.append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


class Revocations:
    """
    Session IDs logged out before their expiry (in memory; sessions are stateless otherwise).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._revoked: dict[str, int] = {}

    def add(self, session: Session) -> None:
        with self._lock:
            now = time.time()
            self._revoked = {k: v for k, v in self._revoked.items() if v > now}
            self._revoked[session.session_id] = session.expires

    def __contains__(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._revoked


def current_session(
    config: Config,
    request: Request,
    revoked: Revocations | None = None,
) -> Session | None:
    generation = request.app.state.sign_in.store.generation()
    session = parse_session(config, generation, request.cookies.get(SESSION_COOKIE))
    if session is not None and revoked is not None and session.session_id in revoked:
        return None
    return session


def require_session(
    config: Config,
    request: Request,
    revoked: Revocations | None = None,
) -> Session:
    """
    Dependency body for authenticated routes (read access).
    """
    session = current_session(config, request, revoked)
    if session is None:
        raise HTTPException(status_code=401, detail="not authenticated")
    return session


def require_mutation(
    config: Config,
    request: Request,
    revoked: Revocations | None = None,
) -> Session:
    """
    Dependency body for state-changing routes: session + Host/Origin allowlist + CSRF token.
    """
    session = require_session(config, request, revoked)
    problem = origin_allowed(config, request)
    if problem:
        raise HTTPException(status_code=403, detail=problem)
    token = request.headers.get(config.csrf_header, "")
    if not token or not hmac.compare_digest(token, session.csrf_token(config.secret_key)):
        # Patch D28: machine-readable, so the SPA can refresh its token once and retry
        raise HTTPException(
            status_code=403,
            detail={"error": "csrf_invalid", "message": "missing or invalid CSRF token"},
        )
    return session
