"""
Environment-driven settings for the Nautilus Bybit node.

This module is deliberately free of any `nautilus_trader` import so the parsing and
validation rules can be unit tested on a host that does not have Nautilus installed
(see `test_settings.py`). `run_node.py` turns the validated `Settings` into live
Nautilus objects.

Every function takes the environment as an explicit mapping so tests never have to
touch `os.environ`.

"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import node_identity
import runtime_settings

BYBIT_VENUE = "BYBIT"
MAINNET_CONFIRMATION = runtime_settings.MAINNET_CONFIRMATION  # the phrase of the legacy `.env` line

ENVIRONMENTS = ("demo", "testnet", "mainnet")
PRODUCT_TYPES = ("SPOT", "LINEAR", "INVERSE", "OPTION")
DERIVATIVE_PRODUCT_TYPES = ("LINEAR", "INVERSE")
CACHE_BACKENDS = ("redis", "none")
LOG_LEVELS = ("OFF", "TRACE", "DEBUG", "INFO", "WARNING", "ERROR")
STRATEGY_KINDS = ("actor", "strategy")

# Environment variable names holding the API credentials for each Bybit environment.
CREDENTIAL_VARS: dict[str, tuple[str, str]] = {
    "demo": ("BYBIT_DEMO_API_KEY", "BYBIT_DEMO_API_SECRET"),
    "testnet": ("BYBIT_TESTNET_API_KEY", "BYBIT_TESTNET_API_SECRET"),
    "mainnet": ("BYBIT_API_KEY", "BYBIT_API_SECRET"),
}
ALL_CREDENTIAL_VARS: tuple[str, ...] = tuple(v for pair in CREDENTIAL_VARS.values() for v in pair)

DEFAULT_INSTRUMENTS = "BTCUSDT-LINEAR.BYBIT,ETHUSDT-LINEAR.BYBIT"

# Where the active mode comes from: the platform settings (GUI, `settings.json`) or, when that
# file does not exist, the legacy `BYBIT_ENVIRONMENT` of `.env` (which can also select Bybit's
# demo-trading environment with the BYBIT_DEMO_API_* keys; the GUI never offers that one).
MODE_SOURCE_PLATFORM = "platform"
MODE_SOURCE_ENV = "env"
PAPER_ACCOUNT_ID = runtime_settings.PAPER_ACCOUNT_ID
PAPER_CURRENCY = runtime_settings.PAPER_CURRENCY

# External message bus -> Redis streams (read by the dashboard). With stream_per_topic the
# stream key is `trader-{TRADER_ID}:{MSGBUS_STREAMS_PREFIX}:{topic}`; no instance UUID is
# part of it, so consumers can find the streams from the trader ID alone.
MSGBUS_STREAMS_PREFIX = "stream"
MSGBUS_AUTOTRIM_MINS = 30  # time window per stream (checked at most once a minute)
MSGBUS_AUTOTRIM_MAXLEN = 5000  # approximate hard cap of entries per stream (per topic)
MSGBUS_BUFFER_INTERVAL_MS = 50  # batch Redis writes (quotes arrive ~every 10 ms)
MSGBUS_HEARTBEAT_SECS = 1  # `health:heartbeat` stream entry every N seconds
# `types_filter` is an EXCLUDE list (crates/common/src/msgbus/config.rs: "payload type names
# **not** to publish externally"). Instruments would create one stream per loaded instrument
# (~900 on Bybit LINEAR) and order book payloads are high volume; the dashboard needs none.
MSGBUS_EXCLUDED_TYPES = ("InstrumentAny", "OrderBookDeltas", "OrderBookDepth")

# Live bar recording (RECORD_BARS): Bybit-streamable bar specifications
# (crates/adapters/bybit/src/common/parse.rs `bar_spec_to_bybit_interval`).
# Patch D73: the table lives in `runtime_settings` (the Settings screen stores a candle size that must pass
# the same check as RECORD_BAR_SPEC)
RECORD_BAR_STEPS = runtime_settings.RECORD_BAR_STEPS
DEFAULT_RECORD_BAR_SPEC = runtime_settings.DEFAULT_RECORD_BAR_SPEC
# Second candles (Patch 1.1a): bars built INSIDE the node by NautilusTrader's internal time-bar
# aggregation from the instrument's trade ticks (crates/data/src/engine/bar.rs `start_bar_aggregator`).
# 1-SECOND is live only (message bus); 5/10/15/30-SECOND are what the recorder stores.
SECOND_BAR_SOURCE = "LAST-INTERNAL"
RECORD_PRODUCT_TYPES = ("SPOT", "LINEAR", "INVERSE")  # Bybit has no kline data for options
DEFAULT_DEPLOY_DIR = "/deployments"

_TRUE = frozenset({"1", "true", "yes", "on", "y", "t"})
_FALSE = frozenset({"0", "false", "no", "off", "n", "f"})
_ID_RE = re.compile(r"^[A-Za-z0-9_]+(-[A-Za-z0-9_]+)+$")
_MODULE_PATH_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*$",
)


class SettingsError(ValueError):
    """
    Raised when the environment holds an invalid or unsafe configuration.
    """


def mask_secret(value: str) -> str:
    """
    Return a log-safe rendering of a secret, revealing at most its last 4 characters.

    Values shorter than 12 characters are fully masked.

    """
    if len(value) < 12:
        return "****"
    return f"****{value[-4:]}"


@dataclass(frozen=True)
class Credentials:
    """
    An API key pair. The `repr` never contains the key or the secret.
    """

    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)

    def describe(self) -> str:
        """
        Return a masked, log-safe description of the key pair.
        """
        return f"api_key={mask_secret(self.api_key)} api_secret=<set>"


@dataclass(frozen=True)
class Settings:
    """
    Validated node settings.
    """

    environment: str
    credentials: Credentials | None
    credential_vars: tuple[str, str]
    product_types: tuple[str, ...]
    instruments: tuple[str, ...]
    cache_backend: str
    trader_id: str
    account_id: str
    log_level: str
    log_market_data: bool
    log_to_file: bool
    log_dir: str
    log_colored: bool
    redis_host: str
    redis_port: int
    redis_password: str | None
    msgbus_streams: bool
    strategy_path: str | None
    strategy_kind: str
    strategy_config_path: str | None
    strategy_config: dict[str, Any]
    record_bars: bool = False
    record_bar_spec: str = DEFAULT_RECORD_BAR_SPEC
    # Second candles (needs record_bars): RECORD_SECOND_BARS switches the whole feature off, and
    # `market_data` is the optional `settings.json` section (None = defaults: all four intervals)
    record_second_bars: bool = True
    market_data: dict[str, Any] | None = None
    # Patch 1.2: product types of the DATA client. None = `product_types`. The recorded-instruments
    # list of the settings may add products here; the execution client always keeps `product_types`
    # (the .env products plus the deployment's), so recording never widens the real account scope.
    data_products: tuple[str, ...] | None = None
    deploy_dir: str = DEFAULT_DEPLOY_DIR
    # Platform deployment (manifest written by platform-api); None = no manifest or a stop manifest
    deployment: dict[str, Any] | None = None
    # Why a manifest was NOT activated (shown in the node status), or None
    deployment_notice: str | None = None
    # True when a mainnet orders-enabled manifest was found at a cold start and is held back
    deployment_paused: bool = False
    # ---- Patch 3.0 deployment engine ---------------------------------------------------------
    # "single": the one `deployment` above (pre-3.0 behaviour). "multi": `deployments` below, one per
    # manifest file, added and removed at runtime by the node's Controller.
    engine: str = "single"
    # multi engine: the manifests (valid deploy manifests of the ACTIVE mode, whether or not they are
    # paused) the node was started with; they contribute their product types and instruments
    deployments: tuple[dict[str, Any], ...] = ()
    # multi engine: whether any deployment loaded at start places orders (set by the node after it
    # loaded the strategies; the banner and the status mode line read it through `orders_enabled`)
    orders_loaded: bool = False
    # ---- platform mode (GUI settings) ------------------------------------------------------
    # `paper`: local paper trading (sandbox execution client, no keys, no cache database)
    paper: bool = False
    mode_source: str = MODE_SOURCE_ENV
    # Why the requested mode could not be honoured as asked (shown in the status), or None
    mode_notice: str | None = None
    # Where the active credentials came from: "store" (encrypted platform store), "env", or None
    credentials_source: str | None = None
    # For every real environment: "store" | "env" | None (labels only, never values)
    key_sources: dict[str, str | None] = field(default_factory=dict)
    store_error: str | None = None
    paper_account_id: str = PAPER_ACCOUNT_ID
    paper_epoch: str = ""
    paper_leverage: int = 1
    # Balance this paper account starts THIS run with (carried over or the configured one)
    paper_starting_balance: float = 0.0
    paper_configured_balance: float = 0.0
    paper_carry_note: str | None = None
    # Identifies this process run (set by run_node); part of the paper `trading_epoch`
    run_id: str = ""
    # legacy mode only: "forced" (PLATFORM_MODE_FROM_ENV=true) or "no_settings"
    legacy_reason: str | None = None
    # Patch D62a: the environment this node service is pinned to (NODE_ENVIRONMENT), None = legacy
    pinned_environment: str | None = None
    # Patch D70: the real-money gate this node actually used (`runtime_settings.mainnet_gate`): open, and
    # which source opened it ("env", "switch", "both"; None while closed)
    mainnet_gate_open: bool = False
    mainnet_gate_source: str | None = None
    # Patch D73: where each live-recording value came from (`runtime_settings.recording_effective`):
    # "settings" or "env", the `.env` values (the defaults) and what was wrong in the stored section
    recording_sources: dict[str, str] = field(default_factory=dict)
    recording_env_default: dict[str, Any] = field(default_factory=dict)
    recording_problems: tuple[str, ...] = ()

    @property
    def trading_epoch(self) -> str:
        """
        Opaque id of the trading state the dashboard shows. It changes whenever that state is
        discarded: every paper (re)start, and every change of the real environment.
        """
        if self.paper:
            return f"demo:{self.paper_epoch}:{self.run_id}"
        return self.environment

    @property
    def deployment_active(self) -> bool:
        """
        Return whether a platform strategy will be loaded.
        """
        return self.deployment is not None and self.deployment_notice is None

    @property
    def orders_enabled(self) -> bool:
        """
        Return whether the active platform strategy may place orders.
        """
        if self.engine == "multi":
            return self.orders_loaded
        return (
            self.deployment_active
            and bool(self.deployment["strategy"]["places_orders"])  # type: ignore[index]
            and not self.deployment["dry_run"]  # type: ignore[index]
        )

    @property
    def data_product_types(self) -> tuple[str, ...]:
        """
        Return the product types the market data client loads.
        """
        return self.product_types if self.data_products is None else self.data_products

    @property
    def record_instruments(self) -> tuple[str, ...]:
        """
        Return the configured instruments whose bars can be recorded.
        """
        return tuple(i for i in self.instruments if instrument_product(i) in RECORD_PRODUCT_TYPES)

    @property
    def record_bar_types(self) -> tuple[str, ...]:
        """
        Return the bar type strings the recorder subscribes to (empty when recording is off).
        """
        if not self.record_bars:
            return ()
        return tuple(f"{i}-{self.record_bar_spec}-EXTERNAL" for i in self.record_instruments)

    @property
    def all_deployments(self) -> tuple[dict[str, Any], ...]:
        """
        Return every deploy manifest the node knows at start (single: the one, multi: all).
        """
        if self.engine == "multi":
            return self.deployments
        return (self.deployment,) if self.deployment is not None else ()

    @property
    def second_instruments(self) -> tuple[str, ...]:
        """
        Return the instruments that get live 1-second readings and stored second candles: the
        recorded instruments plus the platform deployments' instruments (when they can be recorded).
        """
        if not (self.record_bars and self.record_second_bars):
            return ()
        out = list(self.record_instruments)
        for deployment in self.all_deployments:
            deployed = deployment["instrument_id"]
            if instrument_product(deployed) in RECORD_PRODUCT_TYPES and deployed not in out:
                out.append(deployed)
        return tuple(out)

    @property
    def live_second_bar_types(self) -> tuple[str, ...]:
        """
        Return the 1-second bar types (live only, never stored).
        """
        return tuple(
            f"{i}-{runtime_settings.LIVE_SECOND_INTERVAL}-{SECOND_BAR_SOURCE}"
            for i in self.second_instruments
        )

    @property
    def second_bar_intervals(self) -> dict[str, tuple[str, ...]]:
        """
        Return the enabled stored second-candle intervals of every second-bar instrument.
        """
        return {
            i: runtime_settings.second_intervals_for(self.market_data, i)
            for i in self.second_instruments
        }

    @property
    def second_bar_types(self) -> tuple[str, ...]:
        """
        Return the stored second-candle bar types (5/10/15/30-SECOND, only the enabled ones).
        """
        return tuple(
            f"{instrument}-{interval}-{SECOND_BAR_SOURCE}"
            for instrument, intervals in self.second_bar_intervals.items()
            for interval in intervals
        )

    @property
    def has_exec_client(self) -> bool:
        """
        Return whether an execution client (account and position data) is configured.
        """
        return self.credentials is not None or self.paper

    @property
    def is_mainnet(self) -> bool:
        """
        Return whether the node targets Bybit mainnet.
        """
        return self.environment == "mainnet"


def env_str(env: Mapping[str, str], name: str, default: str = "") -> str:
    """
    Return a stripped environment value, falling back to `default` when unset or blank.
    """
    value = env.get(name)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


def env_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    """
    Parse a boolean environment value (`true/false/1/0/yes/no/on/off`).
    """
    raw = env_str(env, name)
    if not raw:
        return default
    lowered = raw.lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise SettingsError(f"{name}={raw!r} is not a boolean (use true/false)")


def env_int(env: Mapping[str, str], name: str, default: int, *, minimum: int = 1) -> int:
    """
    Parse an integer environment value with a lower bound.
    """
    raw = env_str(env, name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SettingsError(f"{name}={raw!r} is not an integer") from None
    if value < minimum:
        raise SettingsError(f"{name}={value} must be >= {minimum}")
    return value


def split_csv(value: str) -> list[str]:
    """
    Split a comma separated list, dropping blanks and surrounding whitespace.
    """
    return [part.strip() for part in value.split(",") if part.strip()]


def parse_environment(value: str | None) -> str:
    """
    Parse `BYBIT_ENVIRONMENT` (case-insensitive, default `demo`).
    """
    normalized = (value or "").strip().lower() or "demo"
    if normalized not in ENVIRONMENTS:
        raise SettingsError(
            f"BYBIT_ENVIRONMENT={value!r} is invalid; expected one of {', '.join(ENVIRONMENTS)}",
        )
    return normalized


def resolve_credentials(env: Mapping[str, str], environment: str) -> Credentials | None:
    """
    Select the API key pair for `environment`; blank values count as missing.

    Returns `None` when neither half is set (data-only mode).

    Raises
    ------
    SettingsError
        If exactly one half of the pair is set, which is almost certainly a typo.

    """
    key_var, secret_var = CREDENTIAL_VARS[environment]
    key = env_str(env, key_var)
    secret = env_str(env, secret_var)
    if key and secret:
        return Credentials(api_key=key, api_secret=secret)
    if key or secret:
        missing = secret_var if key else key_var
        raise SettingsError(
            f"{missing} is empty but its counterpart is set; set both {key_var} and "
            f"{secret_var}, or leave both empty to run data-only",
        )
    return None


def parse_product_types(value: str | None) -> tuple[str, ...]:
    """
    Parse `BYBIT_PRODUCT_TYPES` (comma list, default `LINEAR`).
    """
    items = split_csv(value or "") or ["LINEAR"]
    result: list[str] = []
    for item in items:
        name = item.upper()
        if name not in PRODUCT_TYPES:
            raise SettingsError(
                f"BYBIT_PRODUCT_TYPES contains unknown product type {item!r}; "
                f"expected any of {', '.join(PRODUCT_TYPES)}",
            )
        if name not in result:
            result.append(name)
    return tuple(result)


def normalize_instrument_id(entry: str) -> tuple[str, str]:
    """
    Normalize one instrument entry, returning `(instrument_id, product_type)`.

    Accepts `BTCUSDT-LINEAR` or `BTCUSDT-LINEAR.BYBIT`; the venue suffix is appended
    when absent. Dots inside the symbol (decimal option strikes) are preserved.

    """
    raw = entry.strip()
    suffix = f".{BYBIT_VENUE}"
    if raw.upper().endswith(suffix):
        symbol = raw[: -len(suffix)]
    else:
        symbol = raw
        # A dot is only a venue separator when no hyphen follows it; symbols such as the
        # option XRP-27JUN25-2.5-C-OPTION contain dots inside the symbol itself.
        _, dot, tail = raw.rpartition(".")
        if dot and "-" not in tail:
            raise SettingsError(
                f"BYBIT_INSTRUMENTS entry {entry!r} has venue {tail!r}; only {suffix} is supported",
            )
    raw_symbol, hyphen, product = symbol.rpartition("-")
    product = product.upper()
    if not hyphen or not raw_symbol or product not in PRODUCT_TYPES:
        raise SettingsError(
            f"BYBIT_INSTRUMENTS entry {entry!r} is not a valid Nautilus instrument ID; expected "
            f"<SYMBOL>-<{'|'.join(PRODUCT_TYPES)}>[.{BYBIT_VENUE}], e.g. BTCUSDT-LINEAR.{BYBIT_VENUE}",
        )
    return f"{raw_symbol}-{product}.{BYBIT_VENUE}", product


def parse_instruments(
    value: str | None,
    product_types: tuple[str, ...],
) -> tuple[str, ...]:
    """
    Parse and validate `BYBIT_INSTRUMENTS` against the enabled product types.
    """
    items = split_csv(value or "") or split_csv(DEFAULT_INSTRUMENTS)
    result: list[str] = []
    for item in items:
        instrument_id, product = normalize_instrument_id(item)
        if product not in product_types:
            raise SettingsError(
                f"Instrument {instrument_id} is a {product} instrument but BYBIT_PRODUCT_TYPES="
                f"{','.join(product_types)}; add {product} to BYBIT_PRODUCT_TYPES or remove the "
                "instrument",
            )
        if instrument_id not in result:
            result.append(instrument_id)
    return tuple(result)


def instrument_product(instrument_id: str) -> str:
    """
    Return the product type suffix (`LINEAR`, ...) of a normalized instrument ID.
    """
    return normalize_instrument_id(instrument_id)[1]


def parse_choice(value: str | None, name: str, choices: tuple[str, ...], default: str) -> str:
    """
    Parse a case-insensitive choice, returning the lower-case `choices` spelling.
    """
    normalized = (value or "").strip().lower() or default
    lowered = {c.lower(): c for c in choices}
    if normalized not in lowered:
        raise SettingsError(f"{name}={value!r} is invalid; expected one of {', '.join(choices)}")
    return lowered[normalized]


def parse_log_level(value: str | None) -> str:
    """
    Parse `LOG_LEVEL` into a `LogLevel` member name (`WARN` is accepted for `WARNING`).
    """
    normalized = (value or "").strip().upper() or "INFO"
    if normalized == "WARN":
        normalized = "WARNING"
    if normalized not in LOG_LEVELS:
        raise SettingsError(
            f"LOG_LEVEL={value!r} is invalid; expected one of {', '.join(LOG_LEVELS)}",
        )
    return normalized


def parse_identifier(value: str, name: str) -> str:
    """
    Validate a Nautilus `NAME-TAG` style identifier (trader ID or account ID).
    """
    if not _ID_RE.fullmatch(value):
        raise SettingsError(
            f"{name}={value!r} is invalid; use the NAME-TAG form with letters, digits or "
            "underscores, e.g. TRADER-001",
        )
    return value


def parse_account_id(value: str) -> str:
    """
    Validate `BYBIT_ACCOUNT_ID`: NAME-TAG form whose issuer must be `BYBIT`.

    The cache indexes accounts by the issuer part of the account ID as the venue, so any
    other issuer would hide the Bybit account from venue lookups.

    """
    parse_identifier(value, "BYBIT_ACCOUNT_ID")
    if value.split("-", 1)[0] != BYBIT_VENUE:
        raise SettingsError(
            f"BYBIT_ACCOUNT_ID={value!r} must start with '{BYBIT_VENUE}-' (the issuer part is "
            f"used as the venue), e.g. {BYBIT_VENUE}-001",
        )
    return value


def parse_record_bar_spec(value: str | None) -> str:
    """
    Validate `RECORD_BAR_SPEC` (`<step>-<MINUTE|HOUR|DAY>-LAST`, a Bybit-streamable interval).
    """
    spec = (value or "").strip().upper() or DEFAULT_RECORD_BAR_SPEC
    parts = spec.split("-")
    if len(parts) != 3 or parts[2] != "LAST" or not parts[0].isdigit():
        raise SettingsError(
            f"RECORD_BAR_SPEC={value!r} is invalid; expected <step>-<MINUTE|HOUR|DAY>-LAST, "
            f"e.g. {DEFAULT_RECORD_BAR_SPEC}",
        )
    step, unit = int(parts[0]), parts[1]
    if unit not in RECORD_BAR_STEPS or step not in RECORD_BAR_STEPS[unit]:
        allowed = "; ".join(f"{u}: {', '.join(map(str, s_))}" for u, s_ in RECORD_BAR_STEPS.items())
        raise SettingsError(f"RECORD_BAR_SPEC={value!r} is not streamable by Bybit ({allowed})")
    return f"{step}-{unit}-LAST"


def parse_json_object(value: str | None, name: str) -> dict[str, Any]:
    """
    Parse a JSON object environment value; blank means an empty object.
    """
    if not value or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise SettingsError(f"{name} is not valid JSON: {exc}") from None
    if not isinstance(parsed, dict):
        raise SettingsError(f"{name} must be a JSON object, got {type(parsed).__name__}")
    return parsed


def parse_module_path(value: str | None, name: str) -> str | None:
    """
    Validate a `package.module:ClassName` import path; blank means unset.
    """
    if not value or not value.strip():
        return None
    candidate = value.strip()
    if not _MODULE_PATH_RE.fullmatch(candidate):
        raise SettingsError(
            f"{name}={value!r} is invalid; expected 'package.module:ClassName', "
            "e.g. strategies.quote_logger:QuoteLogger",
        )
    return candidate


def resolve_platform_credentials(
    env: Mapping[str, str],
    environment: str,
    stored: Mapping[str, Credentials] | None,
) -> tuple[Credentials | None, str | None, str | None]:
    """
    Credentials of a REAL environment in platform mode: the encrypted store takes precedence, the
    `.env` pair is the fallback. Returns ``(credentials, source, problem)``; a half-filled `.env`
    pair is reported as a problem (data-only) instead of crashing the node.
    """
    if stored and environment in stored:
        return stored[environment], "store", None
    try:
        credentials = resolve_credentials(env, environment)
    except SettingsError as exc:
        return None, None, str(exc)
    return credentials, ("env" if credentials else None), None


def env_key_sources(
    env: Mapping[str, str],
    stored: Mapping[str, bool] | None,
    only: tuple[str, ...] | None = None,
) -> dict[str, str | None]:
    """
    For testnet and mainnet: where a COMPLETE key pair would come from (labels only). `stored`
    says which environments have a complete pair in the encrypted store (presence only).

    Patch D62a: `only` (a node pinned to an environment) limits it to the environments that node may
    look at; the others are reported as absent, whatever the environment or the store holds.
    """
    out: dict[str, str | None] = {}
    for name in runtime_settings.REAL_MODES:
        if only is not None and name not in only:
            out[name] = None
            continue
        if stored and stored.get(name):
            out[name] = "store"
            continue
        key_var, secret_var = CREDENTIAL_VARS[name]
        out[name] = "env" if env_str(env, key_var) and env_str(env, secret_var) else None
    return out


REAL_MONEY_OFF_NOTICE = (
    "Real-money trading is off: this deployment waits and starts when it is turned on."
)
GATE_LOADED = "loaded"
GATE_PAUSED = "paused_restart"
GATE_ERROR = "error"


def deployment_orders_enabled(deploy: Mapping[str, Any]) -> bool:
    """
    Whether a deploy manifest places real (or simulated paper) orders: an order-placing strategy
    that is not a dry run.
    """
    return bool(deploy["strategy"]["places_orders"]) and not deploy["dry_run"]


def gate_deployment(
    deploy: Mapping[str, Any],
    *,
    environment: str,
    credentials_present: bool,
    paper: bool,
    armed: bool = True,
    platform_mode: bool = True,
    real_money_off: bool = False,
) -> tuple[str, str | None]:
    """
    Patch 3.0: the load gates of ONE deployment of the multi engine, the per-deployment form of the
    checks `load_settings` applies to the single deployment. Returns `(state, notice)` with state
    `loaded` or `error`.

    Patch D63: a mainnet deployment found at a cold start (container restart, crash, reboot) is loaded
    again by itself: there is no typed confirmation and no "paused until resumed" state any more.
    `armed` is still accepted (older callers pass it) and is ignored. The state `paused_restart`
    (`GATE_PAUSED`) is never returned; it is kept as a name so that an older reader of the status still
    knows it.
    """
    if not platform_mode:
        return (
            GATE_ERROR,
            "the multi deployment engine needs the platform settings (not the legacy .env mode): "
            "the deployment is not loaded",
        )
    if deploy["environment"] != environment:
        return (
            GATE_ERROR,
            f"deployment targets {deploy['environment'].upper()} but the node mode is "
            f"{environment.upper()} (the mode was changed): the deployment is not loaded",
        )
    orders = deployment_orders_enabled(deploy)
    if orders and not credentials_present and not paper and real_money_off:
        # Patch D70 round 2: the keys are saved; it is the real-money switch that is off
        return (GATE_ERROR, REAL_MONEY_OFF_NOTICE)
    if orders and not credentials_present and not paper:
        return (
            GATE_ERROR,
            f"no API keys for {environment.upper()}: the order-placing strategy is NOT loaded "
            f"(add the {environment} API keys in Settings)",
        )
    return GATE_LOADED, None


def load_settings(
    env: Mapping[str, str],
    deployment: Mapping[str, Any] | None = None,
    armed: bool = False,
    runtime: Mapping[str, Any] | None = None,
    stored_credentials: Mapping[str, Credentials] | None = None,
    paper_carry: float | None = None,
    store_error: str | None = None,
    stored_presence: Mapping[str, bool] | None = None,
    deployments: Sequence[Mapping[str, Any]] | None = None,
) -> Settings:
    """
    Build and validate `Settings` from an environment mapping.

    `deployment` is a manifest already validated by `manifest.validate_manifest` (the platform
    deployment). In legacy mode (no `runtime`) a "deploy" manifest overrides the environment
    (`BYBIT_ENVIRONMENT`) and adds its instrument's product type; API keys and the mainnet
    confirmation still come ONLY from `env`.

    `runtime` is the validated platform settings document (`runtime_settings`). When given, the
    active mode is `runtime["mode"]`: ``demo`` is local paper trading (no keys, sandbox execution
    client, no cache database), ``testnet``/``mainnet`` use the key pair from the encrypted store
    (`stored_credentials`, which takes precedence) or the `.env` pair. A manifest that targets a
    different environment than the mode is NOT loaded. `paper_carry` is the equity of the same
    paper epoch's previous run (positions settled at the last mark), `store_error` a message when
    the key store could not be read.

    `armed` is ignored since Patch D63 (kept so that older callers still work): a mainnet manifest found
    at a cold start (container restart, host reboot, crash loop) is loaded again by itself.
    A mainnet manifest whose keys exist but whose `.env` confirmation is missing is refused
    (falling back to the `.env` environment) instead of crash-looping the node.

    `deployments` (Patch 3.0, the multi engine) is the list of validated deploy manifests found in the
    manifest folder; when it is given (even empty) `deployment` / `armed` are not used and the
    per-deployment gates (`gate_deployment`) are applied by the caller. Only manifests of the ACTIVE
    mode contribute product types and instruments; the multi engine needs the platform settings
    (`runtime`), the legacy `.env` mode keeps the single engine.

    Raises
    ------
    SettingsError
        If any value is invalid, or (legacy mode only) if mainnet credentials are present without
        the real-money gate open (`runtime_settings.mainnet_gate`: the `BYBIT_MAINNET_CONFIRM` line
        or, with the platform settings, the "Real-money trading" switch).

    """
    try:
        pinned = node_identity.pinned_environment(env)
    except node_identity.IdentityError as exc:
        raise SettingsError(str(exc)) from None
    if pinned is not None:
        # Patch D62a: a node service pinned to an environment runs on the platform settings (the file's
        # mode is overridden before it gets here) and never in the legacy `.env` mode
        if runtime is None:
            raise SettingsError(f"NODE_ENVIRONMENT={pinned} needs the platform settings document")
        if runtime["mode"] != pinned:
            raise SettingsError(
                f"NODE_ENVIRONMENT={pinned} but the settings name {runtime['mode']}: refusing to start"
            )
    multi = deployments is not None
    if multi:
        deployment = None
    deploy = deployment if deployment and deployment.get("action") == "deploy" else None
    notice: str | None = None
    mode_notice: str | None = None
    paused = False
    paper = False
    credentials_source: str | None = None
    if runtime is None:
        mode_source = MODE_SOURCE_ENV
        environment = parse_environment(
            deploy["environment"] if deploy else env.get("BYBIT_ENVIRONMENT"),
        )
        credentials = resolve_credentials(env, environment)
        credentials_source = "env" if credentials else None
    else:
        mode_source = MODE_SOURCE_PLATFORM
        environment = runtime["mode"]
        paper = environment == "demo"
        if deploy and deploy["environment"] != environment:
            notice = (
                f"deployment targets {deploy['environment'].upper()} but the node mode is "
                f"{environment.upper()} (the mode was changed): the deployment is not loaded"
            )
            deploy = None
        credentials = None
        if not paper:
            credentials, credentials_source, problem = resolve_platform_credentials(
                env, environment, stored_credentials
            )
            if problem:
                mode_notice = f"{problem}; running data-only"
        if store_error:
            mode_notice = store_error if not mode_notice else f"{mode_notice}; {store_error}"

    # Patch D70: ONE decision for the node, its status and the API (the `.env` line OR the Settings switch of
    # the node's own settings document). Legacy mode (no document) can only have the line.
    # The switch only counts on a node PINNED to mainnet: a demo, testnet or unpinned legacy node never reads it.
    mainnet_confirmed, mainnet_gate_source = runtime_settings.mainnet_gate(
        env, runtime if pinned == "mainnet" else None
    )
    if (
        runtime is None
        and deploy
        and environment == "mainnet"
        and credentials is not None
        and not mainnet_confirmed
    ):
        notice = (
            "mainnet manifest refused: BYBIT_MAINNET_CONFIRM is not set in .env "
            "(running with the .env environment instead)"
        )
        deploy = None
        environment = parse_environment(env.get("BYBIT_ENVIRONMENT"))
        credentials = resolve_credentials(env, environment)
        credentials_source = "env" if credentials else None

    if environment == "mainnet" and credentials is not None and not mainnet_confirmed:
        if runtime is None:
            raise SettingsError(
                "Refusing to start: BYBIT_ENVIRONMENT=mainnet with API keys configured trades "
                f"REAL FUNDS. Set BYBIT_MAINNET_CONFIRM={MAINNET_CONFIRMATION} to acknowledge, "
                "or clear BYBIT_API_KEY/BYBIT_API_SECRET to run data-only.",
            )
        # Platform mode: never crash-loop; the keys are simply not used until real-money trading is
        # switched on (Settings) or the legacy `.env` line is set.
        credentials = None
        credentials_source = None
        mode_notice = (
            "mainnet keys exist but real-money trading is off (the Real-money trading switch in "
            "Settings is off and BYBIT_MAINNET_CONFIRM is not set): running data-only, the keys "
            "are NOT used"
        )

    product_types = parse_product_types(env.get("BYBIT_PRODUCT_TYPES"))
    # the deployments whose instruments this node must load and stream: the single engine's one, or
    # (multi engine, platform mode only) every manifest of the active mode
    here: list[Mapping[str, Any]] = (
        [deploy]
        if deploy
        else [
            d for d in deployments or () if runtime is not None and d["environment"] == environment
        ]
    )
    for item in here:
        product = instrument_product(item["instrument_id"])
        if product not in product_types:
            product_types = (*product_types, product)
    chosen = runtime_settings.record_instruments_for(runtime)
    data_products: tuple[str, ...] | None = None
    if chosen is not None:
        # Patch 1.2: Settings -> Market data chose the instruments to stream and record. They
        # replace BYBIT_INSTRUMENTS; their product types are added to the DATA client only (never
        # to `product_types`, which the execution client uses), and the deployed instrument stays
        # streamed (in every mode) so removing it from the list cannot starve a running deployment.
        instruments = tuple(normalize_instrument_id(i)[0] for i in chosen)
        data_products = tuple(
            dict.fromkeys((*product_types, *(instrument_product(i) for i in instruments)))
        )
        for item in here:
            if item["instrument_id"] not in instruments:
                instruments = (*instruments, item["instrument_id"])
    else:
        instruments = parse_instruments(env.get("BYBIT_INSTRUMENTS"), product_types)
        if paper:
            for item in here:
                if item["instrument_id"] not in instruments:
                    # The sandbox matches against live quotes: the deployed instrument must be streamed.
                    instruments = (*instruments, item["instrument_id"])
    if (env.get("CACHE_BACKEND") or "").strip().lower() == "postgres":
        raise SettingsError(
            "CACHE_BACKEND=postgres is no longer supported: the postgres backend was removed "
            "from this deployment. Use CACHE_BACKEND=redis or CACHE_BACKEND=none.",
        )
    cache_backend = parse_choice(env.get("CACHE_BACKEND"), "CACHE_BACKEND", CACHE_BACKENDS, "redis")
    if paper:
        # The sandbox account is local state: a cache database would reload stale paper orders
        # and positions into a fresh simulation. Paper runs in memory; carried balance only.
        cache_backend = "none"

    strategy_path = parse_module_path(env.get("STRATEGY_PATH"), "STRATEGY_PATH")
    strategy_kind = parse_choice(
        env.get("STRATEGY_KIND"),
        "STRATEGY_KIND",
        STRATEGY_KINDS,
        "actor",
    )
    if runtime is not None and not paper and strategy_path and strategy_kind == "strategy":
        # A hand-configured STRATEGY_KIND=strategy hook would start trading on testnet/mainnet as
        # soon as the GUI mode switch lands, bypassing the manifest gates (risk limits, key rules). In platform mode it is only honoured in Demo (paper).
        hook_notice = (
            "the STRATEGY_PATH strategy hook is NOT loaded outside Demo mode (it would bypass the "
            "deployment gates); deploy strategies through the platform"
        )
        mode_notice = hook_notice if not mode_notice else f"{mode_notice}; {hook_notice}"
        strategy_path = None
    strategy_config_path = parse_module_path(
        env.get("STRATEGY_CONFIG_PATH"),
        "STRATEGY_CONFIG_PATH",
    )
    strategy_config = parse_json_object(env.get("STRATEGY_CONFIG"), "STRATEGY_CONFIG")

    redis_password = env_str(env, "REDIS_PASSWORD") or None

    if deploy:
        orders = bool(deploy["strategy"]["places_orders"]) and not deploy["dry_run"]
        saved_mainnet_keys = bool(
            (stored_credentials and "mainnet" in stored_credentials)
            or (stored_presence and stored_presence.get("mainnet"))
        )
        if (
            orders
            and credentials is None
            and not paper
            and environment == "mainnet"
            and not mainnet_confirmed
            and saved_mainnet_keys
        ):
            notice = REAL_MONEY_OFF_NOTICE
        elif orders and credentials is None and not paper:
            if runtime is None:
                where = (
                    f"set {' / '.join(CREDENTIAL_VARS[environment])} in .env and recreate the node"
                )
            else:
                where = f"add the {environment} API keys in Settings"
            notice = (
                f"no API keys for {environment.upper()}: the order-placing strategy is NOT loaded "
                f"({where})"
            )
        elif orders and pinned in ("testnet", "mainnet"):
            # Patch D63: the size check of the node lives in the multi engine's guard only; a node pinned
            # to a real environment never runs an order-placing strategy without it
            notice = (
                f"a node pinned to {pinned.upper()} runs order-placing strategies on the multi engine "
                "only (the node's own size check): the strategy is NOT loaded"
            )

    paper_fields: dict[str, Any] = {}
    if runtime is not None:
        paper_cfg = runtime["paper"]
        configured = float(paper_cfg["starting_balance"])
        carry_note: str | None = None
        start_balance = configured
        if paper and paper_carry is not None:
            start_balance = max(0.0, float(paper_carry))
            carry_note = (
                f"carried over {start_balance:,.2f} {PAPER_CURRENCY} from the previous run of "
                "this paper account (open positions were closed at the last mark price)"
            )
        paper_fields = {
            "paper_epoch": paper_cfg["epoch"],
            "paper_leverage": int(paper_cfg["leverage"]),
            "paper_configured_balance": configured,
            "paper_starting_balance": start_balance,
            "paper_carry_note": carry_note,
        }

    # Patch D73: ONE decision for live candle recording: a value stored on the Settings screen wins, else the
    # `.env` value (the default; parsed exactly as before, an invalid `.env` value still stops the start).
    # Only the demo node (or an unpinned legacy node) reads it; the mainnet and testnet nodes keep `.env`.
    recording_env_default = {
        "enabled": env_bool(env, "RECORD_BARS", False),
        "bar_spec": parse_record_bar_spec(env.get("RECORD_BAR_SPEC")),
        "second_bars": env_bool(env, "RECORD_SECOND_BARS", True),
    }
    recording = runtime_settings.recording_effective(
        recording_env_default,
        runtime if runtime is not None and pinned in (None, "demo") else None,
    )

    return Settings(
        environment=environment,
        credentials=credentials,
        credential_vars=CREDENTIAL_VARS[environment],
        product_types=product_types,
        data_products=data_products,
        instruments=instruments,
        cache_backend=cache_backend,
        trader_id=parse_identifier(env_str(env, "TRADER_ID", "TRADER-001"), "TRADER_ID"),
        account_id=PAPER_ACCOUNT_ID
        if paper
        else parse_account_id(env_str(env, "BYBIT_ACCOUNT_ID", "BYBIT-001")),
        log_level=parse_log_level(env.get("LOG_LEVEL")),
        log_market_data=env_bool(env, "LOG_MARKET_DATA", True),
        log_to_file=env_bool(env, "LOG_TO_FILE", True),
        log_dir=env_str(env, "LOG_DIR", "/app_logs"),
        log_colored=env_bool(env, "LOG_COLORED", False),
        redis_host=env_str(env, "REDIS_HOST", "redis"),
        redis_port=env_int(env, "REDIS_PORT", 6379),
        redis_password=redis_password,
        msgbus_streams=env_bool(env, "MSGBUS_STREAMS", True),
        strategy_path=strategy_path,
        strategy_kind=strategy_kind,
        strategy_config_path=strategy_config_path,
        strategy_config=strategy_config,
        record_bars=recording["enabled"],
        record_bar_spec=recording["bar_spec"],
        record_second_bars=recording["second_bars"],
        recording_sources=dict(recording["sources"]),
        recording_env_default=recording_env_default,
        recording_problems=tuple(recording["problems"]),
        market_data=dict(runtime["market_data"])
        if runtime is not None and runtime.get("market_data")
        else None,
        deploy_dir=env_str(env, "PLATFORM_DEPLOY_DIR", DEFAULT_DEPLOY_DIR),
        deployment=dict(deploy) if deploy else None,
        deployment_notice=notice,
        deployment_paused=paused,
        engine="multi" if multi else "single",
        deployments=tuple(dict(d) for d in here) if multi else (),
        paper=paper,
        mode_source=mode_source,
        mode_notice=mode_notice,
        credentials_source=credentials_source,
        key_sources=env_key_sources(
            env,
            stored_presence
            if stored_presence is not None
            else {name: True for name in (stored_credentials or {})},
            node_identity.key_environments(pinned) if pinned is not None else None,
        )
        if runtime is not None
        else {},
        store_error=store_error,
        pinned_environment=pinned,
        mainnet_gate_open=mainnet_confirmed,
        mainnet_gate_source=mainnet_gate_source,
        **paper_fields,
    )
