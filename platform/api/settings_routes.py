"""
`/api/settings/*`: active mode, Demo (paper) account, Bybit API keys.

Every mutation needs the session, the CSRF header and the Host/Origin allowlist (the `mutation`
dependency). On top of that:

* saving, replacing and deleting API keys needs the platform PASSWORD again (`password` in the body),
  and mainnet key changes also the typed phrase `TRADE REAL MONEY ON MAINNET`;
* switching the mode TO mainnet needs the password and the phrase too (the UI additionally shows a
  confirmation dialog listing the consequences);
* switching the deployment engine (single <-> multi, Patch D25) needs a flat account and, while the
  mode is mainnet (or a mainnet deployment is active), the password and the typed word SWITCH;
* saving the market-data intervals restarts the node: with a deployment active it needs
  `acknowledge_restart`, with an order-placing testnet/mainnet one also the password again;
* the "Real-money trading" switch (Patch D70, `PUT /api/settings/mainnet-trading`) is one click for a signed-in
  session with the CSRF header: no password and no typed phrase (the mainnet KEYS still need both). Turning it off while an order-placing mainnet deployment is active is refused.

Wrong passwords are rate limited per client address (5 per 5 minutes) and audited. Responses never
contain a key or a secret; request bodies are never logged.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StringConstraints

from . import runtime_settings, security
from .deployments import DeployError
from .market_data import MarketDataService
from .settings_service import ENGINE_CONFIRM_WORD, MAINNET_PHRASE, SettingsService

KEY_PATTERN = r"^[A-Za-z0-9_\-]+$"


class PasswordBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=1, max_length=256)
    confirm_phrase: str | None = Field(default=None, max_length=100)


class KeysBody(PasswordBody):
    # Bybit API keys are 18-20 and secrets 36-48 letters/digits; the limits leave head-room.
    api_key: str = Field(min_length=12, max_length=128, pattern=KEY_PATTERN, repr=False)
    api_secret: str = Field(min_length=12, max_length=128, pattern=KEY_PATTERN, repr=False)


class ModeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str = Field(pattern=r"^(demo|testnet|mainnet)$")
    password: str | None = Field(default=None, max_length=256)
    confirm_phrase: str | None = Field(default=None, max_length=100)
    acknowledge_open_positions: bool = False


class EngineBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    engine: str = Field(pattern=r"^(single|multi)$")
    password: str | None = Field(default=None, max_length=256)
    confirm_word: str | None = Field(default=None, max_length=100)


class MainnetTradingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


class PaperBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    starting_balance: float = Field(
        ge=runtime_settings.MIN_STARTING_BALANCE,
        le=runtime_settings.MAX_STARTING_BALANCE,
        allow_inf_nan=False,
    )
    leverage: int = Field(default=1, ge=1, le=runtime_settings.MAX_LEVERAGE)


class MarketDataBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # instrument id -> stored second-candle intervals (5-SECOND ... 30-SECOND); an offered instrument
    # that is missing gets the defaults (all four)
    second_intervals: dict[str, list[str]] = Field(
        max_length=runtime_settings.MAX_MARKET_INSTRUMENTS
    )
    retention_days: int | None = Field(
        default=None,
        strict=True,  # "7" and true are not day counts
        ge=runtime_settings.MIN_RETENTION_DAYS,
        le=runtime_settings.MAX_RETENTION_DAYS,
    )
    # Patch 1.2: the instruments the node records (None = unchanged); at most 20, each must be a trading
    # instrument of the synchronized registry; the .env list again clears the override
    record_instruments: list[Annotated[str, StringConstraints(max_length=60)]] | None = Field(
        default=None, max_length=64
    )
    password: str | None = Field(default=None, max_length=256)
    acknowledge_restart: bool = False


class RecordingBody(BaseModel):
    """
    Patch D73: live candle recording. A key that is sent with a value is stored; a key sent as null goes
    back to the `.env` value; a key that is left out stays as it is; `reset` removes everything stored.
    """

    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = Field(default=None, strict=True)
    bar_spec: str | None = Field(default=None, max_length=30)
    second_bars: bool | None = Field(default=None, strict=True)
    reset: bool = Field(default=False, strict=True)


class ForecastSettingsBody(BaseModel):
    """
    Patch 5.3: the Settings default "every N bars" per strategy interval (the full set the user wants;
    an interval left out, or equal to its built-in default, goes back to the default).
    """

    model_config = ConfigDict(extra="forbid")
    every_n: dict[str, StrictInt] = Field(max_length=len(runtime_settings.FORECAST_INTERVALS))


def error_body(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": code, "message": message, **extra}


def client_of(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def reauthenticate(st: Any, request: Request, password: str | None) -> None:
    """
    Re-enter the platform password: constant-time compare, per-client failure limit, audit.
    Raises 403 `invalid_password` (never 401, which would sign the user out) or 429.
    """
    key = f"reauth:{client_of(request)}"
    wait = st.reauth_limiter.retry_after(key)
    if wait > 0:
        raise HTTPException(
            429,
            detail=error_body(
                "rate_limited", "too many wrong passwords; try again later", retry_after=wait
            ),
            headers={"Retry-After": str(wait)},
        )
    if not password or not security.password_matches(password, st.config.password):
        st.reauth_limiter.record_failure(key)
        st.db.audit("user", "settings_reauth_failed", {"client": client_of(request)})
        raise HTTPException(
            403,
            detail=error_body("invalid_password", "the password is not correct"),
        )
    st.reauth_limiter.reset(key)


def require_phrase(phrase: str | None) -> None:
    """
    The typed mainnet confirmation phrase.
    """
    if phrase != MAINNET_PHRASE:
        raise HTTPException(
            403,
            detail=error_body(
                "mainnet_confirmation_required",
                f"type the phrase exactly: {MAINNET_PHRASE}",
            ),
        )


def register_settings_routes(
    app: FastAPI,
    *,
    get_state: Callable[[Request], Any],
    auth: Callable[..., security.Session],
    mutation: Callable[..., security.Session],
    read_node_status: Callable[..., Awaitable[dict[str, Any] | None]],
    open_positions: Callable[[Any], Awaitable[dict[str, Any]]],
    read_paper_state: Callable[[Any], Awaitable[dict[str, Any] | None]],
) -> None:
    """
    Register the routes. The callables are the application's own helpers (kept as parameters so this
    module does not import `main`).
    """

    def service(request: Request) -> SettingsService:
        return get_state(request).settings

    def failing(exc: DeployError) -> HTTPException:
        return HTTPException(exc.status, detail=exc.to_json())

    @app.get("/api/settings")
    async def get_settings(request: Request, _: security.Session = Depends(auth)) -> dict[str, Any]:
        st = get_state(request)
        status = await read_node_status(st)
        # Patch D70: the mainnet node's own status tells whether the real-money gate is open there
        mainnet_status = await read_node_status(st, "mainnet") if st.settings.mainnet_dir else None
        try:
            return st.settings.view(
                status,
                await read_paper_state(st),
                positions=await open_positions(st),
                mainnet_status=mainnet_status,
            )
        except DeployError as exc:
            raise failing(exc) from None

    @app.put("/api/settings/mainnet-trading")
    async def put_mainnet_trading(
        body: MainnetTradingBody, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        """
        Patch D70: the "Real-money trading" switch. A signed-in session with the CSRF header is enough: no
        password and no phrase. It places no order and deploys nothing. Turning it off while an
        order-placing mainnet deployment is active is refused (`409 mainnet_trading_deployments_active`).
        """
        st = get_state(request)
        status = await read_node_status(st, "mainnet")
        try:
            async with st.settings_lock:
                return st.settings.set_mainnet_trading(
                    body.enabled, status, actor_client=client_of(request)
                )
        except DeployError as exc:
            raise failing(exc) from None

    @app.put("/api/settings/mode")
    async def put_mode(
        body: ModeBody, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        st = get_state(request)
        try:
            st.settings.refuse_real_mode(body.mode)  # Patch D62a: before any password question
        except DeployError as exc:
            raise failing(exc) from None
        status = await read_node_status(st)
        positions = await open_positions(st)
        try:
            need = st.settings.requirements(body.mode, positions)
        except DeployError as exc:
            raise failing(exc) from None
        if body.mode == "mainnet" or need["password_required"]:
            reauthenticate(st, request, body.password)
        if body.mode == "mainnet":
            require_phrase(body.confirm_phrase)
        try:
            async with st.settings_lock:
                return st.settings.set_mode(
                    body.mode,
                    status,
                    positions,
                    actor_client=client_of(request),
                    acknowledge_open_positions=body.acknowledge_open_positions,
                )
        except DeployError as exc:
            raise failing(exc) from None

    @app.put("/api/settings/engine")
    async def put_engine(
        body: EngineBody, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        """
        Switch the deployment engine (Patch D25). Mainnet: password + the word SWITCH.
        """
        st = get_state(request)
        status = await read_node_status(st)
        positions = await open_positions(st)
        try:
            need = st.settings.engine_requirements()
        except DeployError as exc:
            raise failing(exc) from None
        if need["password_required"]:
            reauthenticate(st, request, body.password)
            if body.confirm_word != ENGINE_CONFIRM_WORD:
                raise HTTPException(
                    403,
                    detail=error_body(
                        "engine_switch_confirmation_required",
                        f"type the word exactly: {ENGINE_CONFIRM_WORD}",
                    ),
                )
        try:
            async with st.settings_lock:
                return st.settings.set_engine(
                    body.engine, status, positions, actor_client=client_of(request)
                )
        except DeployError as exc:
            raise failing(exc) from None

    @app.post("/api/settings/repair")
    async def repair_settings(
        body: PasswordBody, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        """
        Replace an unreadable settings.json by the Demo defaults (password re-entry).
        """
        st = get_state(request)
        reauthenticate(st, request, body.password)
        async with st.settings_lock:
            return st.settings.repair(actor_client=client_of(request))

    @app.put("/api/settings/paper")
    async def put_paper(
        body: PaperBody, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        st = get_state(request)
        try:
            async with st.settings_lock:
                return st.settings.set_paper(body.starting_balance, body.leverage)
        except DeployError as exc:
            raise failing(exc) from None

    @app.post("/api/settings/paper/reset")
    async def reset_paper(
        request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        st = get_state(request)
        try:
            async with st.settings_lock:
                return st.settings.reset_paper()
        except DeployError as exc:
            raise failing(exc) from None

    @app.get("/api/settings/market-data")
    async def get_market_data(
        request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        st = get_state(request)
        status = await read_node_status(st)
        try:
            return await MarketDataService(st.settings).view(st, status)
        except DeployError as exc:
            raise failing(exc) from None

    @app.put("/api/settings/market-data")
    async def put_market_data(
        body: MarketDataBody, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        st = get_state(request)
        service = MarketDataService(st.settings)
        status = await read_node_status(st)
        positions = await open_positions(st)
        offered = service.offered(status)
        try:
            retention = body.retention_days
            if retention is None:
                retention = runtime_settings.retention_days_for(
                    (st.settings.read_optional() or {}).get("market_data")
                )
            plan = service.plan(body.second_intervals, retention, offered, body.record_instruments)
            need = service.requirements(plan["restart_required"], positions)
        except DeployError as exc:
            raise failing(exc) from None
        verified = False
        if need["password_required"]:
            reauthenticate(st, request, body.password)
            verified = True
        try:
            async with st.settings_lock:
                return service.save(
                    body.second_intervals,
                    retention,
                    offered,
                    body.record_instruments,
                    acknowledge_restart=body.acknowledge_restart,
                    password_verified=verified,
                    positions=positions,
                    actor_client=client_of(request),
                )
        except DeployError as exc:
            raise failing(exc) from None

    @app.put("/api/settings/market-data/recording")
    async def put_recording(
        body: RecordingBody, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        """
        Patch D73: live candle recording (`RECORD_BARS`, `RECORD_BAR_SPEC`, `RECORD_SECOND_BARS`). Never
        restarts the node and needs no password: the node reads the values when it next starts.
        """
        st = get_state(request)
        changes = {key: getattr(body, key) for key in body.model_fields_set if key != "reset"}
        try:
            async with st.settings_lock:
                return MarketDataService(st.settings).set_recording(
                    changes, reset=body.reset, actor_client=client_of(request)
                )
        except DeployError as exc:
            raise failing(exc) from None

    @app.get("/api/settings/forecast")
    async def get_forecast_settings(
        request: Request, _: security.Session = Depends(auth)
    ) -> dict[str, Any]:
        st = get_state(request)
        health = await st.forecasts.health() if st.forecasts is not None else {}
        try:
            view = st.settings.forecast_view(health)
        except DeployError as exc:
            raise failing(exc) from None
        if st.forecasts is not None:  # Patch D61: which engine the forecasts come from
            view["engine"] = await st.forecasts.engine_view(health)
        return view

    @app.put("/api/settings/forecast")
    async def put_forecast_settings(
        body: ForecastSettingsBody, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        """
        Patch 5.3: the Settings default "every N bars" of the Kronos forecast block. No restart, no
        password: it applies to strategies built from now on and to the next backtest.
        """
        st = get_state(request)
        try:
            async with st.settings_lock:
                st.settings.set_forecast(body.every_n, actor_client=client_of(request))
            health = await st.forecasts.health() if st.forecasts is not None else {}
            view = st.settings.forecast_view(health)
            if st.forecasts is not None:
                view["engine"] = await st.forecasts.engine_view(health)
            return view
        except DeployError as exc:
            raise failing(exc) from None

    def env_of(environment: str) -> str:
        if environment not in runtime_settings.REAL_MODES:
            raise HTTPException(404, detail=error_body("not_found", "unknown environment"))
        return environment

    @app.put("/api/settings/keys/{environment}")
    async def put_keys(
        environment: str,
        body: KeysBody,
        request: Request,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        env_of(environment)
        reauthenticate(get_state(request), request, body.password)
        if environment == "mainnet":
            require_phrase(body.confirm_phrase)
        st = get_state(request)
        try:
            async with st.settings_lock:
                return st.settings.put_keys(
                    environment, body.api_key, body.api_secret, actor_client=client_of(request)
                )
        except DeployError as exc:
            raise failing(exc) from None

    @app.delete("/api/settings/keys/{environment}")
    async def delete_keys(
        environment: str,
        body: PasswordBody,
        request: Request,
        _: security.Session = Depends(mutation),
    ) -> dict[str, Any]:
        env_of(environment)
        reauthenticate(get_state(request), request, body.password)
        if environment == "mainnet":
            require_phrase(body.confirm_phrase)
        st = get_state(request)
        try:
            async with st.settings_lock:
                return st.settings.delete_keys(environment, actor_client=client_of(request))
        except DeployError as exc:
            raise failing(exc) from None

    @app.post("/api/settings/keys/{environment}/test")
    async def test_keys(
        environment: str, request: Request, _: security.Session = Depends(mutation)
    ) -> dict[str, Any]:
        env_of(environment)
        st = get_state(request)
        try:
            return await st.settings.test_keys(
                environment, transport=st.exchange_transport, actor_client=client_of(request)
            )
        except DeployError as exc:
            headers = (
                {"Retry-After": str(exc.extra["retry_after"])}
                if "retry_after" in exc.extra
                else None
            )
            raise HTTPException(exc.status, detail=exc.to_json(), headers=headers) from None


def parse_paper_state(raw: str | None) -> dict[str, Any] | None:
    """
    The paper account document the supervisor stored in Redis (public fields only).
    """
    if not raw:
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None
