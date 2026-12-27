"""
Environment-driven configuration of the dashboard service.

Only non-secret settings are read here. The dashboard never receives Bybit API keys.

"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

ENVIRONMENTS = ("demo", "testnet", "mainnet")

# Topic prefixes of the node's message bus streams that the dashboard consumes.
DATA_TOPIC_PREFIXES = (
    "data.quotes.",
    "data.trades.",
    "data.mark_prices.",
    "data.index_prices.",
    "data.funding_rates.",
)
# Only the strategy/account/position topics. The execution engine also publishes every order
# event on fan-out topics `events.order_<kind>.<instrument>` (and DECLINED fills on
# `events.order_fill_declined.<instrument>`, crates/execution/src/engine/mod.rs); those must
# not be consumed: a declined fill is not a fill and the duplicates would only add streams.
# "events.order." deliberately does not match "events.order_...".
EVENT_TOPIC_PREFIXES = ("events.account.", "events.order.", "events.position.")
HEARTBEAT_TOPIC = "health:heartbeat"

# Candle (bar) streams the Monitor charts (Patch 1.1c): the live 1-second readings (never stored
# anywhere), the 5/10/15/30-second candles (built by the node, `INTERNAL`) and the exchange's
# 1-minute candles (`EXTERNAL`). Any other bar stream, e.g. of a deployed strategy, is ignored.
CANDLE_TOPIC_PREFIX = "data.bars."
CANDLE_INTERVALS = ("1-SECOND", "5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND", "1-MINUTE")
CANDLE_SECONDS = {
    "1-SECOND": 1,
    "5-SECOND": 5,
    "10-SECOND": 10,
    "15-SECOND": 15,
    "30-SECOND": 30,
    "1-MINUTE": 60,
}
CANDLE_SOURCE = {interval: "INTERNAL" for interval in CANDLE_INTERVALS} | {
    "1-MINUTE": "EXTERNAL",
}
# Strategy telemetry (Patch 4.2 + 4.3): a compiled strategy (compiler v25+) publishes `Signal` data named
# `tlm<slot>`; the node streams it as `data.Signal<Name>` (the case of the name is the bus's, so the
# match is case-insensitive). One stream per deployment.
TELEMETRY_TOPIC_PREFIX = "data.signaltlm"
TELEMETRY_HOURS = 6.0  # decision log history kept per strategy (DASHBOARD_TELEMETRY_HOURS)
CANDLE_BUFFER = 1500  # candles kept per instrument and interval (also the cap of one history load)
# Patch D55: the most streams followed in all (DASHBOARD_MAX_STREAMS may set another value); the bound of
# each class of stream is in `streams.py`, where the numbers are explained
MAX_STREAMS = 640
MIN_STREAMS = 8
MAX_STREAMS_SETTING = 5000


class ConfigError(ValueError):
    """
    Raised when the environment holds an invalid dashboard setting.
    """


def _text(env: Mapping[str, str], name: str, default: str) -> str:
    value = (env.get(name) or "").strip()
    return value or default


def _int(env: Mapping[str, str], name: str, default: int, *, minimum: int = 1) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name}={raw!r} is not an integer") from None
    if value < minimum:
        raise ConfigError(f"{name}={value} must be >= {minimum}")
    return value


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = (env.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on", "y", "t"}:
        return True
    if raw in {"0", "false", "no", "off", "n", "f"}:
        return False
    raise ConfigError(f"{name}={raw!r} is not a boolean")


@dataclass(frozen=True)
class Config:
    """
    Validated dashboard settings.
    """

    redis_host: str
    redis_port: int
    redis_password: str | None = field(repr=False)
    trader_id: str
    streams_prefix: str
    environment: str
    msgbus_streams: bool
    history_seconds: int
    flush_interval: float
    max_clients: int
    allowed_hosts: tuple[str, ...]
    candle_buffer: int = CANDLE_BUFFER
    telemetry_hours: float = TELEMETRY_HOURS
    max_streams: int = MAX_STREAMS
    # Patch D62a: the paper session journal and strategy ledger (paper only). False for the monitor of the
    # mainnet node: nothing is stored or read under its trader id and the paper endpoints answer "empty".
    paper_journal: bool = True
    # Patch D69: keep the exit reason of each closed position in the dashboard's own Redis keys
    # (`trader-<ID>:dashboard:exit_reasons`), so it survives a restart of the dashboard. Follows the paper
    # journal unless `DASHBOARD_EXIT_REASONS` says otherwise: the mainnet monitor stores nothing (D62a).
    exit_reason_store: bool = False

    @property
    def trader_key(self) -> str:
        """
        Return the Redis key prefix of the node's cache (`trader-<TRADER_ID>`).
        """
        return f"trader-{self.trader_id}"

    @property
    def node_status_key(self) -> str:
        """
        Return the Redis key under which the node's supervisor publishes its status.
        """
        return f"{self.trader_key}:platform:node_status"

    @property
    def stream_key_prefix(self) -> str:
        """
        Return the common prefix of the node's per-topic stream keys (without topic).
        """
        return f"{self.trader_key}:{self.streams_prefix}"


def load_config(env: Mapping[str, str]) -> Config:
    """
    Build a `Config` from an environment mapping.
    """
    environment = _text(env, "BYBIT_ENVIRONMENT", "demo").lower()
    if environment not in ENVIRONMENTS:
        raise ConfigError(
            f"BYBIT_ENVIRONMENT={environment!r} is invalid; expected one of {', '.join(ENVIRONMENTS)}",
        )
    extra_hosts = tuple(
        h.strip().lower()
        for h in (env.get("DASHBOARD_ALLOWED_HOSTS") or "").split(",")
        if h.strip()
    )
    paper_journal = _bool(env, "DASHBOARD_PAPER_JOURNAL", True)
    return Config(
        redis_host=_text(env, "REDIS_HOST", "redis"),
        redis_port=_int(env, "REDIS_PORT", 6379),
        redis_password=_text(env, "REDIS_PASSWORD", "") or None,
        trader_id=_text(env, "TRADER_ID", "TRADER-001"),
        streams_prefix=_text(env, "MSGBUS_STREAMS_PREFIX", "stream"),
        environment=environment,
        msgbus_streams=_bool(env, "MSGBUS_STREAMS", True),
        history_seconds=_int(env, "DASHBOARD_HISTORY_SECONDS", 3600, minimum=60),
        flush_interval=0.25,
        max_clients=_int(env, "DASHBOARD_MAX_CLIENTS", 20),
        allowed_hosts=("localhost", "127.0.0.1", "[::1]", *extra_hosts),
        candle_buffer=min(_int(env, "DASHBOARD_CANDLE_BUFFER", CANDLE_BUFFER, minimum=10), 5000),
        telemetry_hours=float(min(_int(env, "DASHBOARD_TELEMETRY_HOURS", 6, minimum=1), 48)),
        max_streams=min(
            _int(env, "DASHBOARD_MAX_STREAMS", MAX_STREAMS, minimum=MIN_STREAMS),
            MAX_STREAMS_SETTING,
        ),
        paper_journal=paper_journal,
        exit_reason_store=_bool(env, "DASHBOARD_EXIT_REASONS", paper_journal),
    )
