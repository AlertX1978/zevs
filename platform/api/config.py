"""
Environment-driven configuration of platform-api.

The login password, the cookie-signing key and the master key of the encrypted key store
(`PLATFORM_SECRETS_KEY`) are required. The API never receives Bybit API keys through its
environment: they are entered in the web UI and stored encrypted (see `settings_service.py`).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import manifest as manifest_lib
from . import runtime_settings
from .secretstore import MasterKeyError, parse_master_keys

DEFAULT_ALLOWED_HOSTS = ("localhost", "127.0.0.1", "[::1]", "::1")


class ConfigError(ValueError):
    """
    Raised for missing or invalid configuration (the service refuses to start).
    """


def _text(env: Mapping[str, str], name: str, default: str = "") -> str:
    value = env.get(name)
    return default if value is None or not value.strip() else value.strip()


def _text_or_file(env: Mapping[str, str], name: str) -> str:
    """
    A value from the environment, or (compose secret) from the file named by `<NAME>_FILE`.
    """
    value = _text(env, name)
    if value:
        return value
    path = _text(env, f"{name}_FILE")
    if not path:
        return ""
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def _int(env: Mapping[str, str], name: str, default: int, minimum: int = 1) -> int:
    raw = _text(env, name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name}={raw!r} is not an integer") from None
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}")
    return value


@dataclass(frozen=True)
class Config:
    """
    Validated platform-api settings.
    """

    password: str = field(repr=False)
    secret_key: str = field(repr=False)
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS
    data_dir: Path = Path("/data")
    jobs_dir: Path = Path("/jobs")
    catalog_dir: Path = Path("/catalog")
    deploy_dir: Path = Path("/deployments")
    # encrypted exchange key store (volume `platform_secrets`, read-write here, read-only in the node)
    secrets_dir: Path = Path("/secrets")
    # master key(s) of the key stores: primary first, then retired keys (decrypt only)
    secrets_keys: tuple[str, ...] = field(default=(), repr=False)
    redis_host: str = "redis"
    redis_port: int = 6379
    redis_password: str | None = field(default=None, repr=False)
    trader_id: str = "TRADER-001"
    # instruments the node records (BYBIT_INSTRUMENTS of .env): the instruments offered in
    # Settings -> Market data when the node's own status is not available (Patch 1.1a)
    record_instruments: tuple[str, ...] = ("BTCUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT")
    bybit_public_url: str = "https://api.bybit.com"
    # Patch 5.3: the Kronos forecaster (it starts with the lab since Patch D73, internal network only);
    # empty = not configured (the dataclass default, so unit tests never reach a network)
    forecaster_url: str = ""
    forecaster_token: str = field(default="", repr=False)
    # Patch 1.2: keep the instrument registry in sync with Bybit's public API (start + every 6 h).
    # Off in the dataclass default so unit tests never reach the network; on in production.
    instrument_sync: bool = False
    cookie_secure: bool = False
    # where the one-time value of the first link is kept; None = the container's /tmp
    first_link_file: Path | None = None
    session_hours: int = 12
    csrf_header: str = "X-CSRF-Token"
    max_body_bytes: int = 4 * 1024 * 1024
    # Patch 5.1: the browser-facing origin of the platform. Never taken
    # from request headers; its host must be in `allowed_hosts`.
    # Patch 3.0: "single" (the pre-3.0 behaviour, default) or "multi" (several deployments, one
    # manifest file each, strategies added/removed in the running node). Must equal the node's.
    deployment_engine: str = "single"
    # Patch D25: `deployment_engine` above is only the DEFAULT: the engine chosen in the Settings page
    # (settings.json) wins. DEPLOYMENT_ENGINE_FROM_ENV=true locks it: this value always wins and the
    # Settings switch is read-only.
    engine_from_env: bool = False
    # Patch D62a: the second node service (real money). None = not configured: the API then behaves as
    # before the patch (one node). `mainnet_environment` is what that node is set to (`mainnet`, or
    # `testnet` for a test run); its trader id names its Redis keys, its folder holds its manifests.
    mainnet_deploy_dir: Path | None = None
    mainnet_trader_id: str = "MAINNET-001"
    mainnet_environment: str = "mainnet"

    @property
    def mainnet_node_status_key(self) -> str:
        return f"trader-{self.mainnet_trader_id}:platform:node_status"

    @property
    def streams_prefix(self) -> str:
        return f"trader-{self.trader_id}"

    @property
    def node_status_key(self) -> str:
        return f"trader-{self.trader_id}:platform:node_status"

    @property
    def paper_state_key(self) -> str:
        return f"trader-{self.trader_id}:platform:paper_account"

    @property
    def recorder_status_key(self) -> str:
        return f"trader-{self.trader_id}:platform:recorder_status"


def parse_record_instruments(raw: str) -> tuple[str, ...]:
    """
    `BYBIT_INSTRUMENTS` (`BTCUSDT-LINEAR[.BYBIT],...`) as normalised recordable instrument ids:
    SPOT/LINEAR/INVERSE only, anything else (options, malformed entries) is skipped.
    """
    out: list[str] = []
    for item in raw.split(","):
        entry = item.strip().upper()
        if not entry:
            continue
        instrument = entry if entry.endswith(".BYBIT") else f"{entry}.BYBIT"
        if runtime_settings.MARKET_INSTRUMENT_RE.fullmatch(instrument) and instrument not in out:
            out.append(instrument)
    return tuple(out)


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """
    Build the configuration from `env` (defaults to `os.environ`).
    """
    env = os.environ if env is None else env
    password = _text(env, "PLATFORM_PASSWORD")
    if len(password) < 12:
        raise ConfigError("PLATFORM_PASSWORD must be set (at least 12 characters) in .env")
    secret = _text(env, "PLATFORM_SECRET_KEY")
    if len(secret) < 32:
        raise ConfigError("PLATFORM_SECRET_KEY must be set (at least 32 characters) in .env")
    try:
        secrets_keys = tuple(
            parse_master_keys(
                _text_or_file(env, "PLATFORM_SECRETS_KEY") or None,
                _text_or_file(env, "PLATFORM_SECRETS_KEY_OLD"),
            )
        )
    except MasterKeyError as exc:
        raise ConfigError(str(exc)) from None
    extra = [
        h.strip().lower() for h in _text(env, "PLATFORM_ALLOWED_HOSTS").split(",") if h.strip()
    ]
    for host in extra:
        if not re.fullmatch(r"[a-z0-9.\-\[\]:]+", host):
            raise ConfigError(f"PLATFORM_ALLOWED_HOSTS contains an invalid host {host!r}")
    trader_id = _text(env, "TRADER_ID", "TRADER-001")
    if not re.fullmatch(r"[A-Za-z0-9_]+(-[A-Za-z0-9_]+)+", trader_id):
        raise ConfigError(f"TRADER_ID={trader_id!r} is not in NAME-TAG form")
    try:
        deployment_engine = manifest_lib.engine_mode(env)
    except manifest_lib.ManifestError as exc:
        raise ConfigError(str(exc)) from None
    engine_from_env = (env.get("DEPLOYMENT_ENGINE_FROM_ENV") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "y",
        "t",
    }
    mainnet_dir = _text(env, "MAINNET_DEPLOY_DIR")
    mainnet_trader_id = _text(env, "MAINNET_TRADER_ID", Config.mainnet_trader_id)
    if not re.fullmatch(r"[A-Za-z0-9_]+(-[A-Za-z0-9_]+)+", mainnet_trader_id):
        raise ConfigError(f"MAINNET_TRADER_ID={mainnet_trader_id!r} is not in NAME-TAG form")
    if mainnet_trader_id == trader_id:
        raise ConfigError(
            f"MAINNET_TRADER_ID and TRADER_ID are both {trader_id!r}: the two nodes must never share "
            "their Redis keys"
        )
    mainnet_environment = _text(env, "MAINNET_NODE_ENVIRONMENT", Config.mainnet_environment).lower()
    if mainnet_environment not in ("mainnet", "testnet"):
        raise ConfigError("MAINNET_NODE_ENVIRONMENT must be mainnet or testnet")
    if mainnet_dir and Path(mainnet_dir) == Path(_text(env, "DEPLOY_DIR", "/deployments")):
        raise ConfigError("MAINNET_DEPLOY_DIR must not be the demo node's deployment folder")
    return Config(
        password=password,
        secret_key=secret,
        allowed_hosts=(*DEFAULT_ALLOWED_HOSTS, *extra),
        data_dir=Path(_text(env, "DATA_DIR", "/data")),
        jobs_dir=Path(_text(env, "JOBS_DIR", "/jobs")),
        catalog_dir=Path(_text(env, "CATALOG_DIR", "/catalog")),
        deploy_dir=Path(_text(env, "DEPLOY_DIR", "/deployments")),
        secrets_dir=Path(_text(env, "SECRETS_DIR", "/secrets")),
        secrets_keys=secrets_keys,
        redis_host=_text(env, "REDIS_HOST", "redis"),
        redis_port=_int(env, "REDIS_PORT", 6379),
        redis_password=_text(env, "REDIS_PASSWORD") or None,
        trader_id=trader_id,
        record_instruments=parse_record_instruments(_text(env, "BYBIT_INSTRUMENTS"))
        or Config.record_instruments,
        bybit_public_url=_text(env, "BYBIT_PUBLIC_URL", "https://api.bybit.com").rstrip("/"),
        forecaster_url=_text(env, "FORECASTER_URL").rstrip("/"),
        forecaster_token=_text(env, "FORECASTER_TOKEN"),
        instrument_sync=_text(env, "INSTRUMENT_SYNC", "true").lower()
        not in ("0", "false", "no", "off"),
        cookie_secure=_text(env, "PLATFORM_COOKIE_SECURE", "false").lower() in ("1", "true", "yes"),
        session_hours=_int(env, "PLATFORM_SESSION_HOURS", 12),
        deployment_engine=deployment_engine,
        engine_from_env=engine_from_env,
        mainnet_deploy_dir=Path(mainnet_dir) if mainnet_dir else None,
        mainnet_trader_id=mainnet_trader_id,
        mainnet_environment=mainnet_environment,
    )
