"""
The routes of sign-in (NEW-LOGIN.md): the own password, two-step sign-in and the one place that asks for the
password again. Host is checked for every request by the application, and no answer is cached.

Closing positions, Stop, Flatten and Kill ask for nothing of this.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Callable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from . import security, sign_in

TICKET_SECONDS = 300
TICKET_TRIES = 5
SETUP_SECONDS = 600

CLOSE_ON_BYBIT = "Running strategies go on. You can always close a position on Bybit itself."
DAMAGED = (
    "Sign-in is locked: the file with your password cannot be read. Use Reset Zevs password (Start menu on "
    "Windows, sh reset-password.sh elsewhere). " + CLOSE_ON_BYBIT
)
WRONG_CODE = (
    "The code was not accepted. Wait for the next one. If it still fails, check the date and time of this "
    "computer and your phone."
)
OLD_KEY = (
    "The app code cannot be checked: the key of this installation was changed. Use a recovery code."
)
LINK_USED = "Open Zevs again from the Start menu (macOS and Linux: run sh start.sh)."


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


# more than the longest password, so that the answer is one sentence and not a validation error
class LoginBody(Body):
    password: str = Field(max_length=1024)


class CodeBody(Body):
    ticket: str = Field(max_length=512)
    code: str = Field(max_length=64)


class FirstBody(Body):
    value: str = Field(max_length=128)
    password: str = Field(max_length=1024)


class PasswordChange(Body):
    current: str | None = Field(default=None, max_length=1024)
    new: str = Field(max_length=1024)


class AskAgain(Body):
    password: str = Field(max_length=1024)


class OneCode(Body):
    code: str = Field(max_length=64)


class OffBody(Body):
    password: str = Field(max_length=1024)
    code: str = Field(max_length=64)


class SignInState:
    """What lives only as long as the API runs."""

    def __init__(self, store: sign_in.SignIn) -> None:
        self.store = store
        # one check at a time: parallel requests neither pass the limit nor fill the memory
        self.lock = asyncio.Lock()
        # ticket id -> (end, wrong codes, used)
        self.tickets: dict[str, list[Any]] = {}
        # session id -> (secret, end): two-step sign-in being switched on
        self.pending: dict[str, tuple[bytes, float]] = {}


def error(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    headers = {"Retry-After": str(extra["retry_after"])} if "retry_after" in extra else None
    return HTTPException(
        status, detail={"error": code, "message": message, **extra}, headers=headers
    )


def state_of(request: Request) -> SignInState:
    return request.app.state.sign_in


def client_of(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def locked(exc: sign_in.Damaged) -> HTTPException:
    full = isinstance(exc, sign_in.NotWritten)
    message = f"{sign_in.DISK_FULL} {CLOSE_ON_BYBIT}" if full else DAMAGED
    return error(503, "sign_in_damaged", message)


def healthy(request: Request) -> sign_in.Record:
    try:
        return state_of(request).store.healthy()
    except sign_in.Damaged as exc:
        raise locked(exc) from None


def limited(limiter: security.LoginLimiter, key: str, message: str) -> None:
    wait = limiter.retry_after(key)
    if wait > 0:
        raise error(429, "rate_limited", message, retry_after=wait)


def origin_checked(request: Request, config: Any) -> None:
    """Before the limiter: a website cannot lock the owner out."""
    problem = security.origin_allowed(config, request)
    if problem:
        raise error(403, "forbidden_origin", problem)


async def password_matches(request: Request, st: Any, password: str) -> bool:
    """The one comparison with the password, for every place that asks for it."""
    record = state_of(request).store.record()
    if record is None:
        return False
    return await asyncio.to_thread(sign_in.check_password, record, password, st.config.password)


async def reauthenticate(st: Any, request: Request, password: str | None) -> None:
    """
    Enter the password again: per-client failure limit, audit. Raises 403 `invalid_password` (never 401,
    which would sign the user out) or 429. Every place that asks again uses this.
    """
    key = f"reauth:{client_of(request)}"
    async with state_of(request).lock:
        limited(st.reauth_limiter, key, "too many wrong passwords; try again later")
        if not password or not await password_matches(request, st, password):
            st.reauth_limiter.record_failure(key)
            st.db.audit("user", "settings_reauth_failed", {"client": client_of(request)})
            raise error(403, "invalid_password", "the password is not correct")
        st.reauth_limiter.reset(key)


def set_session(response: Response, st: Any, generation: str) -> dict[str, Any]:
    session, cookie = security.issue_session(st.config, generation)
    # no lifetime of its own: it ends with the browser; the server's limit stays
    response.set_cookie(
        security.SESSION_COOKIE,
        cookie,
        httponly=True,
        samesite="strict",
        secure=st.config.cookie_secure,
        path="/",
    )
    return {
        "authenticated": True,
        "csrf_token": session.csrf_token(st.config.secret_key),
        "expires_at": session.expires,
    }


def new_password(text: str) -> str:
    if not sign_in.password_length_ok(text):
        raise error(
            422,
            "password_length",
            f"Choose a password of {sign_in.PASSWORD_MIN} to {sign_in.PASSWORD_MAX} characters.",
        )
    return text


def not_saved() -> HTTPException:
    return error(
        503,
        "not_saved",
        "It could not be saved: check the free space of the computer. Nothing was changed.",
    )


async def save(call: Callable[..., Any], *args: Any) -> Any:
    try:
        return await asyncio.to_thread(call, *args)
    except sign_in.Damaged as exc:
        raise locked(exc) from None
    except OSError:
        raise not_saved() from None


def wrong_code(recovery_only: bool) -> HTTPException:
    message = OLD_KEY if recovery_only else WRONG_CODE
    return error(403, "invalid_code", message, now=int(time.time()))


async def check_code(request: Request, st: Any, code: str) -> str | None:
    """A code, counted in the same limiter as wrong passwords. The caller holds the lock."""
    key = client_of(request)
    limited(st.limiter, key, "too many failed logins")
    kind = await save(state_of(request).store.use_code, code)
    if kind is None:
        st.limiter.record_failure(key)
        st.db.audit_if_possible("anonymous", "login_code_failed", {"client": key})
    return kind


def register_sign_in_routes(
    app: FastAPI,
    *,
    get_state: Callable[[Request], Any],
    auth: Callable[..., security.Session],
    mutation: Callable[..., security.Session],
) -> None:
    @app.get("/api/auth/state")
    async def auth_state(request: Request) -> dict[str, Any]:
        return {"own_password": healthy(request).password is not None}

    @app.post("/api/auth/login")
    async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
        st, own = get_state(request), state_of(request)
        origin_checked(request, st.config)
        key = client_of(request)
        async with own.lock:
            limited(st.limiter, key, "too many failed logins")
            record = healthy(request)
            if not await password_matches(request, st, body.password):
                st.limiter.record_failure(key)
                st.db.audit_if_possible("anonymous", "login_failed", {"client": key})
                raise error(401, "invalid_credentials", "invalid password")
            if record.totp is not None:
                # not reset: only the finished sign-in does that
                ticket, value = security.issue_ticket(st.config, record.generation)
                now = time.time()
                own.tickets = {k: v for k, v in own.tickets.items() if v[0] > now}
                own.tickets[ticket] = [now + TICKET_SECONDS, 0, False]
                return {
                    "authenticated": False,
                    "code_required": True,
                    "ticket": value,
                    "recovery_only": own.store.secret_of(record) is None,
                }
            st.limiter.reset(key)
        st.db.audit_if_possible("user", "login", {"client": key})
        # no own password yet: the page offers to choose one, with "Later"
        return set_session(response, st, record.generation) | {
            "choose_password": record.password is None
        }

    @app.post("/api/auth/code")
    async def login_code(body: CodeBody, request: Request, response: Response) -> dict[str, Any]:
        st, own = get_state(request), state_of(request)
        origin_checked(request, st.config)
        key = client_of(request)
        expired = error(401, "ticket_expired", "Enter your password again.")
        async with own.lock:
            record = healthy(request)
            ticket = security.parse_ticket(st.config, record.generation, body.ticket)
            entry = own.tickets.get(ticket) if ticket else None
            if entry is None or entry[2] or entry[1] >= TICKET_TRIES or entry[0] < time.time():
                raise expired
            kind = await check_code(request, st, body.code)
            if kind is None:
                entry[1] += 1
                raise wrong_code(own.store.secret_of(record) is None)
            entry[2] = True
            st.limiter.reset(key)
        st.db.audit_if_possible("user", "login", {"client": key, "code": kind})
        return set_session(response, st, record.generation)

    @app.post("/api/auth/first")
    async def first_password(
        body: FirstBody, request: Request, response: Response
    ) -> dict[str, Any]:
        st, own = get_state(request), state_of(request)
        origin_checked(request, st.config)
        healthy(request)
        password = new_password(body.password)
        async with own.lock:
            try:
                record = await save(own.store.use_first_link, body.value, password)
            except sign_in.LinkUsed:
                raise error(409, "link_used", LINK_USED) from None
        st.db.audit("user", "password_chosen", {"client": client_of(request)})
        return set_session(response, st, record.generation)

    # ------------------------------------------------------------ signed in
    @app.get("/api/auth/sign-in")
    async def sign_in_status(request: Request, _: Any = Depends(auth)) -> dict[str, Any]:
        record = healthy(request)
        return {
            "own_password": record.password is not None,
            "two_step": record.totp is not None,
            "recovery_left": len(record.recovery),
        }

    @app.post("/api/auth/password")
    async def change_password(
        body: PasswordChange,
        request: Request,
        response: Response,
        _: Any = Depends(mutation),
    ) -> dict[str, Any]:
        st, own = get_state(request), state_of(request)
        record = healthy(request)
        # without an own password the session was just made with the starting password
        if record.password is not None or body.current is not None:
            await reauthenticate(st, request, body.current)
        password = new_password(body.new)
        async with own.lock:
            record = await save(own.store.set_password, password)
        st.db.audit("user", "password_changed", {"client": client_of(request)})
        return set_session(response, st, record.generation)

    @app.post("/api/auth/two-step/start")
    async def two_step_start(
        body: AskAgain, request: Request, session: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        st, own = get_state(request), state_of(request)
        await reauthenticate(st, request, body.password)
        record = healthy(request)
        if record.password is None:
            raise error(409, "own_password_needed", "Choose your own password first")
        if record.totp is not None:
            raise error(409, "two_step_on", "Two-step sign-in is on already.")
        if not own.store.can_encrypt():
            raise error(503, "no_key", "Two-step sign-in needs the key of this installation.")
        secret = secrets.token_bytes(20)
        now = time.time()
        own.pending = {k: v for k, v in own.pending.items() if v[1] > now}
        own.pending[session.session_id] = (secret, now + SETUP_SECONDS)
        return {
            "secret": sign_in.secret_text(secret),
            "uri": sign_in.otpauth_uri(secret),
            "qr": qr_rows(sign_in.otpauth_uri(secret)),
        }

    @app.post("/api/auth/two-step/confirm")
    async def two_step_confirm(
        body: OneCode,
        request: Request,
        response: Response,
        session: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        st, own = get_state(request), state_of(request)
        key = client_of(request)
        async with own.lock:
            limited(st.limiter, key, "too many wrong codes")
            healthy(request)
            waiting = own.pending.get(session.session_id)
            if waiting is None or waiting[1] < time.time():
                raise error(409, "setup_expired", "Start switching on again.")
            step = sign_in.matching_step(
                waiting[0], "".join(body.code.split()), own.store.clock(), -1
            )
            if step is None:
                st.limiter.record_failure(key)
                raise wrong_code(False)
            codes = await save(own.store.enable_two_step, waiting[0], step)
            del own.pending[session.session_id]
        st.db.audit("user", "two_step_on", {"client": key})
        return set_session(response, st, healthy(request).generation) | {"recovery_codes": codes}

    @app.post("/api/auth/two-step/off")
    async def two_step_off(
        body: OffBody, request: Request, _: Any = Depends(mutation)
    ) -> dict[str, Any]:
        st, own = get_state(request), state_of(request)
        await reauthenticate(st, request, body.password)
        async with own.lock:
            record = healthy(request)
            if await check_code(request, st, body.code) is None:
                raise wrong_code(own.store.secret_of(record) is None)
            await save(own.store.disable_two_step)
        st.db.audit("user", "two_step_off", {"client": client_of(request)})
        return {"two_step": False}

    @app.post("/api/auth/everywhere")
    async def sign_out_everywhere(
        body: Body, request: Request, response: Response, _: Any = Depends(mutation)
    ) -> dict[str, Any]:
        st, own = get_state(request), state_of(request)
        async with own.lock:
            record = await save(own.store.sign_out_everywhere)
        st.db.audit_if_possible("user", "signed_out_everywhere", {"client": client_of(request)})
        return set_session(response, st, record.generation)


def qr_rows(text: str) -> list[str] | None:
    """The QR picture as rows of 0 and 1; the page draws it. None without the library: the text is enough."""
    try:
        import segno
    except ImportError:  # pragma: no cover - the image has it
        return None
    matrix = segno.make(text, error="m", micro=False).matrix
    return ["".join("1" if cell else "0" for cell in row) for row in matrix]
