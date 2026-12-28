#!/usr/bin/env python3
"""
Run a NautilusTrader v2 `LiveNode` connected to Bybit (demo, testnet or mainnet).

The node streams market data with the built-in `DataTester` actor and, when an API
key pair is available for the selected environment, also connects the execution
client so account state and positions are reconciled. It places NO orders: no
`ExecTester` and no order-placing strategy is registered, and the risk engine is left
at its defaults (not bypassed).

All configuration comes from environment variables, parsed and validated by
`settings.py` (see `.env.example` for the full list).

Platform deployment: if the platform API published a manifest (`PLATFORM_DEPLOY_DIR`, default
/deployments) the node loads the hash-verified strategy from it, takes the Bybit environment from
it (API keys and the mainnet confirmation still come ONLY from the environment, so the mainnet
gate is unchanged) and applies its risk limits to the risk engine. No manifest, or a stop
manifest, means the previous behaviour: data and account only, no orders.

Multi engine (Patch 3.0, `DEPLOYMENT_ENGINE=multi`): the deployments are the manifest files of
`<PLATFORM_DEPLOY_DIR>/active/`. Those present at start are gated and loaded before the node runs
(`prepare_multi`, `add_multi_strategies`); afterwards the deployment Controller
(`deployment_controller.py`, registered with `with_controller`) adds, replaces and removes strategies
while the node runs, without a restart.

Shutdown: `LiveNode.run()` owns signal handling. SIGINT and SIGTERM (`docker stop`)
start a graceful shutdown, `run()` returns, and `node.dispose()` then flushes the cache
backing in the `finally` block.

"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal

import catalog_warmup
import deployment_controller
import deployment_engine
import feed_warmup
import isolation
import kronos_feed
import startup_cleanup
import strategy_state
from nautilus_trader.adapters.bybit import (
    BYBIT,
    BybitDataClientConfig,
    BybitDataClientFactory,
    BybitEnvironment,
    BybitExecutionClientConfig,
    BybitExecutionClientFactory,
    BybitProductType,
)
from nautilus_trader.adapters.sandbox import (
    SandboxExecutionClientConfig,
    SandboxExecutionClientFactory,
)
from nautilus_trader.common import (
    Environment,
    FileWriterConfig,
    ImportableActorConfig,
    LoggerConfig,
    LogLevel,
    MessageBusConfig,
    SerializationEncoding,
)
from nautilus_trader.config import LiveRiskEngineConfig
from nautilus_trader.execution import MakerTakerFeeModel
from nautilus_trader.infrastructure import (
    RedisCacheConfig,
    RedisMessageBusConfig,
)
from nautilus_trader.live import LiveDataEngineConfig, LiveNode, LiveNodeBuilder
from nautilus_trader.model import (
    AccountId,
    AccountType,
    ActorId,
    BarType,
    ClientId,
    Currency,
    InstrumentId,
    Money,
    OmsType,
    TraderId,
    Venue,
)
from nautilus_trader.testkit import DataTesterConfig
from nautilus_trader.trading import ImportableControllerConfig, ImportableStrategyConfig
from startup_cleaner import StartupCleaner, StartupCleanerConfig

import deployment as platform_deployment
import manifest as manifest_lib
import native_warmup
import node_identity
import node_status
import paper_state
import redis_min
import runtime_settings
import secretstore
import settings
import volume_prewarm
from reporter import Reporter, ReporterConfig
from second_bars import SecondBars, SecondBarsConfig
from settings import Settings, SettingsError

LOG = logging.getLogger("run_node")

LOG_FILE_ROTATE = (50_000_000, 10)  # (max bytes per file, backup files to keep)
DEFAULT_SECRETS_DIR = "/secrets"
# Bybit USDT-perpetual default fee tiers (the backtester uses the same): paper fills are charged these.
PAPER_MAKER_FEE = Decimal("0.0002")
PAPER_TAKER_FEE = Decimal("0.00055")
# Environment variables the node process must not keep after start-up: exchange credentials, the
# key-store master key and platform secrets it has no use for.
SCRUBBED_ENV = (
    "PLATFORM_SECRETS_KEY",
    "PLATFORM_SECRETS_KEY_OLD",
    "PLATFORM_PASSWORD",
    "PLATFORM_SECRET_KEY",
)
# Trading-state keys of the node's Redis cache and the event streams the dashboard replays. They
# are discarded when the trading scope (paper / testnet / mainnet) changes.
CACHE_STATE_PREFIXES = (
    "accounts",
    "orders",
    "positions",
    "index",
    "snapshots",
    "strategies",
    "actors",
)
EVENT_STREAM_PREFIXES = ("events.account.", "events.order.", "events.position.")
DEFAULT_ACTOR_CONFIG_PATH = "nautilus_trader.common:DataActorConfig"
DEFAULT_STRATEGY_CONFIG_PATH = "nautilus_trader.trading:StrategyConfig"


def configure_bootstrap_logging() -> None:
    """
    Configure plain Python logging for messages emitted before the node exists.

    Nautilus initializes its own logger when the node is built.

    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)


def scrub_credential_env() -> None:
    """
    Remove every Bybit credential variable (and the platform secrets) from `os.environ`.

    The selected key pair is passed explicitly to the client configs, so the adapter
    must not also resolve credentials from the environment. In particular a blank
    `BYBIT_*_API_KEY=` line from `.env` would otherwise be picked up as an empty key
    pair when running data-only.

    This only edits THIS process's Python-level environment. It does not change
    /proc/self/environ (the kernel's copy from exec time), which is why the secrets never
    enter the child's environment in the first place: the supervisor hands them over through
    an inherited pipe (`NODE_SECRETS_FD`, see `read_secret_env`) and builds the child's
    environment from an allowlist. The scrub is a second line of defence for runs without the
    supervisor.

    """
    for name in (*settings.ALL_CREDENTIAL_VARS, *SCRUBBED_ENV):
        os.environ.pop(name, None)


def read_secret_env(environ: dict[str, str] | os._Environ[str]) -> dict[str, str]:
    """
    Read the secrets the supervisor passed through the inherited pipe `NODE_SECRETS_FD` (a JSON
    object of environment-style names: the key-store master key(s), the `.env` fallback Bybit
    keys, the Redis password). Returns {} when there is no pipe (node started without the
    supervisor: then everything comes from the real environment).
    """
    raw_fd = environ.get("NODE_SECRETS_FD")
    os.environ.pop("NODE_SECRETS_FD", None)
    if not raw_fd:
        return {}
    try:
        with os.fdopen(int(raw_fd), "rb") as handle:
            data = json.loads(handle.read(256 * 1024) or b"{}")
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def node_mode(cfg: Settings) -> str:
    """
    Return the human readable operating mode.
    """
    if cfg.paper:
        if cfg.orders_enabled:
            return "DEMO (PAPER) + PLATFORM STRATEGY (SIMULATED ORDERS ENABLED)"
        return "DEMO (PAPER): simulated account, no orders"
    if cfg.orders_enabled:
        return "DATA + ACCOUNT + PLATFORM STRATEGY (ORDERS ENABLED)"
    return "DATA + ACCOUNT (reconciliation, no new orders)" if cfg.has_exec_client else "DATA-ONLY"


def log_banner(cfg: Settings) -> None:
    """
    Log a startup banner describing what this node is about to do.
    """
    mode = node_mode(cfg)
    lines = [
        "=" * 72,
        "NautilusTrader Bybit node",
        f"  environment : {'DEMO (PAPER, local simulation)' if cfg.paper else cfg.environment.upper()}"
        f" [mode source: {cfg.mode_source}]",
        f"  mode        : {mode}",
        f"  products    : {', '.join(cfg.product_types)}"
        + (
            f" (market data also: {', '.join(getattr(cfg, 'data_product_types', cfg.product_types))})"
            if getattr(cfg, "data_product_types", cfg.product_types) != cfg.product_types
            else ""
        ),
        f"  instruments : {', '.join(cfg.instruments)}",
        f"  cache       : {cfg.cache_backend}",
        f"  msgbus      : {describe_msgbus(cfg)}",
        f"  trader id   : {cfg.trader_id}",
        f"  account id  : {cfg.account_id if cfg.has_exec_client else 'n/a (data-only)'}",
        *(
            [
                f"  paper       : starts with {cfg.paper_starting_balance:,.2f} "
                f"{settings.PAPER_CURRENCY} (configured {cfg.paper_configured_balance:,.2f}), "
                f"leverage {cfg.paper_leverage}x, epoch {cfg.paper_epoch}",
                f"  paper note  : {cfg.paper_carry_note or 'fresh paper account'}",
            ]
            if cfg.paper
            else []
        ),
        f"  log level   : {cfg.log_level} (market data logging: {cfg.log_market_data})",
        f"  user hook   : {cfg.strategy_path or 'off'}"
        + (f" ({cfg.strategy_kind})" if cfg.strategy_path else ""),
        f"  recording   : {describe_recording(cfg)}",
        f"  second bars : {describe_second_bars(cfg)}",
        f"  platform    : {describe_deployment(cfg)}",
    ]
    if cfg.credentials is not None:
        source = (
            "the encrypted platform key store"
            if cfg.credentials_source == "store"
            else " / ".join(cfg.credential_vars)
        )
        lines.append(f"  credentials : {cfg.credentials.describe()} from {source}")
    lines.append("=" * 72)
    for line in lines:
        LOG.info(line)

    for problem in cfg.recording_problems:
        LOG.warning(
            "Recording setting ignored (the .env value is used instead): %s",
            problem,
        )
    if cfg.mode_notice:
        LOG.warning("Mode notice: %s", cfg.mode_notice)
    if cfg.paper:
        LOG.info(
            "DEMO (PAPER) mode: live Bybit public market data, SIMULATED fills against the best "
            "bid/ask (sandbox matching engine). No API keys, no exchange order is ever sent."
        )
    elif (
        cfg.credentials is None
        and cfg.is_mainnet
        and cfg.key_sources.get("mainnet")
        and not cfg.mainnet_gate_open
    ):
        # Patch D70: keys are saved but real-money trading is off: they are reported, never used
        LOG.warning(
            "REAL-MONEY TRADING IS OFF: mainnet keys are saved but NOT used, the node runs DATA-ONLY. "
            "Turn on Real-money trading on the platform Settings page."
        )
    elif cfg.credentials is None and cfg.mode_source == settings.MODE_SOURCE_PLATFORM:
        LOG.warning(
            "NO API KEYS for %s: running DATA-ONLY, the execution client is NOT connected so "
            "account balances and positions are not reconciled. Add the %s keys on the platform "
            "Settings page (or as %s in .env).",
            cfg.environment.upper(),
            cfg.environment,
            " / ".join(cfg.credential_vars),
        )
    elif cfg.credentials is None:
        key_var, secret_var = cfg.credential_vars
        LOG.warning(
            "NO API KEYS for %s: running DATA-ONLY, the execution client is NOT connected so "
            "account balances and positions are not reconciled. To enable it set %s and %s in "
            ".env, then recreate the container.",
            cfg.environment.upper(),
            key_var,
            secret_var,
        )
    if cfg.is_mainnet and cfg.credentials is not None:
        LOG.warning("MAINNET with API keys: this node is connected to a REAL-FUNDS account.")
    if cfg.strategy_path and cfg.strategy_kind == "strategy" and not cfg.has_exec_client:
        LOG.warning(
            "STRATEGY_KIND=strategy but there is no execution client (data-only): the strategy "
            "cannot submit orders.",
        )


def describe_recording(cfg: Settings) -> str:
    """
    Describe live bar recording for the startup banner.
    """
    if not cfg.record_bars:
        return "off (RECORD_BARS=false)" + _recording_source_note(cfg)
    return (
        f"{cfg.record_bar_spec} bars of {', '.join(cfg.record_instruments)} -> msgbus -> recorder"
        + _recording_source_note(cfg)
    )


def _recording_source_note(cfg: Settings) -> str:
    """
    Patch D73: a banner note when a recording value comes from the Settings screen. Nothing at all when
    every value comes from `.env`, so the banner of a node with nothing stored is as it always was.
    """
    from_settings = sorted(
        key for key, source in cfg.recording_sources.items() if source == "settings"
    )
    if not from_settings:
        return ""
    return f" [set in Settings: {', '.join(from_settings)}]"


def describe_second_bars(cfg: Settings) -> str:
    """
    Describe the second bars (live 1-second readings, stored 5/10/15/30 s candles) for the banner.
    """
    if not cfg.record_bars:
        return "off (RECORD_BARS=false)"
    if not cfg.record_second_bars:
        return "off (RECORD_SECOND_BARS=false)" + _recording_source_note(cfg)
    parts = [
        f"{instrument.removesuffix('.' + settings.BYBIT_VENUE)}: 1-SECOND live"
        + "".join(f", {interval} stored" for interval in intervals)
        for instrument, intervals in cfg.second_bar_intervals.items()
    ]
    return "; ".join(parts) or "no instruments"


def describe_deployment(cfg: Settings) -> str:
    """
    Describe the platform deployment for the startup banner.
    """
    if cfg.engine == "multi":
        shown = ", ".join(
            f"{d['strategy']['name']!r} on {d['instrument_id']}" for d in cfg.deployments
        )
        return (
            f"MULTI engine: {len(cfg.deployments)} deployment manifest(s) at start"
            + (f" ({shown})" if shown else "")
            + "; the controller adds and removes strategies at runtime"
        )
    if cfg.deployment_notice:
        return f"NOT ACTIVE: {cfg.deployment_notice}"
    if cfg.deployment is None:
        return "no deployment (data/account only, no orders)"
    strategy = cfg.deployment["strategy"]
    orders = "ORDERS ENABLED" if cfg.orders_enabled else "no orders"
    return (
        f"{strategy['name']!r} v{strategy['version']} on {cfg.deployment['instrument_id']} "
        f"[{orders}] deployment {cfg.deployment['deployment_id']}"
    )


def describe_msgbus(cfg: Settings) -> str:
    """
    Describe the external message bus (Redis streams) setting for the startup banner.
    """
    if not cfg.msgbus_streams:
        return "off (MSGBUS_STREAMS=false)"
    return (
        f"redis streams trader-{cfg.trader_id}:{settings.MSGBUS_STREAMS_PREFIX}:<topic> "
        f"(JSON, trim {settings.MSGBUS_AUTOTRIM_MINS} min / ~{settings.MSGBUS_AUTOTRIM_MAXLEN})"
    )


def build_msgbus_config(cfg: Settings) -> tuple[MessageBusConfig, RedisMessageBusConfig]:
    """
    Build the external message bus config that streams node messages into Redis.

    One Redis stream per topic (`stream_per_topic`) keeps the high-frequency quote streams
    from pushing the rare account/order/position events out of a shared stream, and each
    stream is bounded on its own by `autotrim_mins` and `autotrim_maxlen`. The stream key is
    `trader-{trader_id}:{streams_prefix}:{topic}` (no instance UUID), so the dashboard finds
    the streams from the trader ID alone. `types_filter` is an EXCLUDE list (types named in
    it are not published); it drops instrument definitions and order book payloads.

    """
    message_bus = MessageBusConfig(
        encoding=SerializationEncoding.JSON,
        timestamps_as_iso8601=True,
        buffer_interval_ms=settings.MSGBUS_BUFFER_INTERVAL_MS,
        autotrim_mins=settings.MSGBUS_AUTOTRIM_MINS,
        autotrim_maxlen=settings.MSGBUS_AUTOTRIM_MAXLEN,
        use_trader_prefix=True,
        use_trader_id=True,
        use_instance_id=False,
        streams_prefix=settings.MSGBUS_STREAMS_PREFIX,
        stream_per_topic=True,
        types_filter=list(settings.MSGBUS_EXCLUDED_TYPES),
        heartbeat_interval_secs=settings.MSGBUS_HEARTBEAT_SECS,
    )
    if message_bus.external_streams:
        # Hard invariant of the read-only dashboard: the node must never consume Redis streams
        # (inbound external ingress), only publish to them.
        raise RuntimeError("external_streams must stay unset (read-only dashboard)")
    redis_config = RedisMessageBusConfig(
        host=cfg.redis_host,
        port=cfg.redis_port,
        password=cfg.redis_password,
    )
    return message_bus, redis_config


def build_logger_config(cfg: Settings) -> LoggerConfig:
    """
    Build the Nautilus `LoggerConfig` (stdout always, rotating log files optionally).
    """
    level = getattr(LogLevel, cfg.log_level)
    if not cfg.log_to_file:
        return LoggerConfig(
            stdout_level=level,
            fileout_level=LogLevel.OFF,
            is_colored=cfg.log_colored,
        )
    return LoggerConfig(
        stdout_level=level,
        fileout_level=level,
        is_colored=cfg.log_colored,
        file_config=FileWriterConfig(
            directory=cfg.log_dir,
            file_format="json",
            file_rotate=LOG_FILE_ROTATE,
        ),
    )


def build_cache_database(
    cfg: Settings,
) -> RedisCacheConfig | None:
    """
    Build the cache database config for the selected backend (`None` is in-memory).

    Only Redis supports `load_state`/`save_state`.

    """
    if cfg.cache_backend == "redis":
        return RedisCacheConfig(
            host=cfg.redis_host,
            port=cfg.redis_port,
            password=cfg.redis_password,
        )
    return None


def build_data_tester_configs(cfg: Settings) -> list[DataTesterConfig]:
    """
    Build `DataTester` configs: derivatives get mark/index/funding, others quotes/trades.

    Mark prices, index prices and funding rates exist only for LINEAR and INVERSE
    contracts, so SPOT and OPTION instruments go to a separate tester instance with
    those subscriptions disabled. Each instance needs its own actor ID.

    """
    derivatives: list[InstrumentId] = []
    others: list[InstrumentId] = []
    for instrument in cfg.instruments:
        target = (
            derivatives
            if settings.instrument_product(instrument) in settings.DERIVATIVE_PRODUCT_TYPES
            else others
        )
        target.append(InstrumentId.from_str(instrument))

    client_id = ClientId.from_str(BYBIT)
    configs: list[DataTesterConfig] = []
    for actor_id, instrument_ids, derivative in (
        ("DATA_TESTER-DERIVATIVES", derivatives, True),
        ("DATA_TESTER-OTHER", others, False),
    ):
        if not instrument_ids:
            continue
        configs.append(
            DataTesterConfig(
                actor_id=ActorId.from_str(actor_id),
                client_id=client_id,
                instrument_ids=instrument_ids,
                subscribe_quotes=True,
                subscribe_trades=True,
                subscribe_mark_prices=derivative,
                subscribe_index_prices=derivative,
                subscribe_funding_rates=derivative,
                manage_book=True,
                log_data=cfg.log_market_data,
            ),
        )
    if cfg.record_bar_types:
        configs.append(build_bar_recorder_config(cfg))
    return configs


def build_bar_recorder_config(cfg: Settings) -> DataTesterConfig:
    """
    Build the `DataTester` instance that ONLY subscribes to completed bars (Bybit kline WS,
    `confirm=true` candles only), so they flow over the msgbus Redis streams to the recorder.

    Every other subscription/request is explicitly disabled; `log_data=False` keeps it silent.
    """
    return DataTesterConfig(
        actor_id=ActorId.from_str("BAR_RECORDER-001"),
        client_id=ClientId.from_str(BYBIT),
        instrument_ids=[InstrumentId.from_str(i) for i in cfg.record_instruments],
        bar_types=[BarType.from_str(b) for b in cfg.record_bar_types],
        subscribe_bars=True,
        subscribe_quotes=False,
        subscribe_trades=False,
        subscribe_mark_prices=False,
        subscribe_index_prices=False,
        subscribe_funding_rates=False,
        subscribe_book_deltas=False,
        subscribe_book_depth=False,
        subscribe_book_at_interval=False,
        subscribe_instrument=False,
        subscribe_instrument_status=False,
        subscribe_instrument_close=False,
        request_instruments=False,
        request_quotes=False,
        request_trades=False,
        request_bars=False,
        request_book_snapshot=False,
        request_book_deltas=False,
        request_funding_rates=False,
        manage_book=False,
        log_data=False,
    )


def build_second_bars_plan(cfg: Settings) -> dict[str, list[str]]:
    """
    For every second-bar instrument the bar types to aggregate: the live 1-SECOND bar (always) and
    the enabled stored candles. Empty when recording or the second bars are off.
    """
    intervals = cfg.second_bar_intervals
    return {
        instrument: [
            f"{instrument}-{runtime_settings.LIVE_SECOND_INTERVAL}-{settings.SECOND_BAR_SOURCE}",
            *(f"{instrument}-{i}-{settings.SECOND_BAR_SOURCE}" for i in intervals[instrument]),
        ]
        for instrument in cfg.second_instruments
    }


def add_user_hook(node: LiveNode, cfg: Settings) -> None:
    """
    Register the optional user actor or strategy named by `STRATEGY_PATH`.

    Uses `LiveNode.add_actor_from_config` / `add_strategy_from_config`, which import
    `module:Class` at registration time. `/app` (the mounted `node/` directory) is on
    `sys.path` because `run_node.py` lives there.

    """
    if cfg.strategy_path is None:
        return

    if cfg.strategy_kind == "strategy":
        node.add_strategy_from_config(
            ImportableStrategyConfig(
                strategy_path=cfg.strategy_path,
                config_path=cfg.strategy_config_path or DEFAULT_STRATEGY_CONFIG_PATH,
                config=cfg.strategy_config,
            ),
        )
    else:
        node.add_actor_from_config(
            ImportableActorConfig(
                actor_path=cfg.strategy_path,
                config_path=cfg.strategy_config_path or DEFAULT_ACTOR_CONFIG_PATH,
                config=cfg.strategy_config,
            ),
        )
    LOG.info("Registered user %s from %s", cfg.strategy_kind, cfg.strategy_path)


def add_startup_cleanup(
    node: LiveNode,
    cfg: Settings,
    instruments: tuple[str, ...],
    on_done: Callable[[set[str]], object] | None = None,
    *,
    always: bool = False,
) -> StartupCleaner | None:
    """
    Register the start-up order cleanup (Patch D16) whenever the node has an execution client and
    something to check (`always`, the multi engine: even with nothing to check, because the Controller
    runs a pass for every deployment it adds later; returns the cleaner). It must come BEFORE the platform strategy so that it starts first; it runs
    after the venue reconciliation and needs no deployment (paused, refused, dry run and "none" are
    covered). Instruments whose product type the execution client does not load are reported, not
    silently skipped.
    """
    if not cfg.has_exec_client or not (instruments or always):
        return None
    unchecked = startup_cleanup.unloaded_instruments(
        instruments, cfg.product_types, settings.instrument_product
    )
    cleaner = StartupCleaner(
        StartupCleanerConfig(instruments=instruments, unchecked=unchecked, on_done=on_done)
    )
    node.add_strategy(cleaner)
    LOG.info("Registered the start-up order cleanup for %s", ", ".join(instruments) or "(none yet)")
    return cleaner


def add_platform_strategy(node: LiveNode, cfg: Settings, strategy: object | None) -> None:
    """
    Register the strategy of the active platform deployment (hash-verified, import-guarded).
    """
    if strategy is None or not cfg.deployment_active:
        return
    assert cfg.deployment is not None
    node.add_strategy(strategy)
    LOG.info(
        "Registered platform strategy %r (graph %s, module sha256 %s)",
        cfg.deployment["strategy"]["name"],
        cfg.deployment["strategy"]["graph_sha256"][:12],
        cfg.deployment["strategy"]["module_sha256"][:12],
    )


def fastest_submit_rate(deployments: list[dict]) -> str:
    """
    The order submit rate of the node's risk engine in the multi engine: the engine has ONE rate for
    all strategies, so the most permissive of the deployments' rates applies (each strategy also
    chunks its own exits under the manifest minimum of 10 orders per second).
    """
    return max(
        (d["risk"]["max_order_submit_rate"] for d in deployments),
        key=manifest_lib.submit_rate_per_second,
    )


def multi_risk_engine_config(
    ordering: list[dict], iso: isolation.IsolationConfig
) -> LiveRiskEngineConfig:
    """
    Patch 3.3: the RiskEngine of the multi engine, built once when the node starts.

    * `max_order_submit_rate` is the NODE's order rate (`NODE_ORDER_RATE`, never below the most
      permissive start-up deployment) whether or not an order-placing deployment runs at start: a
      deployment added later is covered by it too. rc9 has ONE throttle for the node and no
      per-strategy one, so each deployment also gets its own budget in code (`isolation.OrderBudget`),
      an equal share of the node rate.
    * `max_notional_per_order` exists only for the coins of the order-placing deployments that run at
      start; rc9 cannot add a coin to a running risk engine, so later deployments are `code-only`.
    """
    rate = isolation.node_submit_rate(iso, [d["risk"]["max_order_submit_rate"] for d in ordering])
    caps = {d["instrument_id"]: Decimal(str(d["risk"]["max_order_notional"])) for d in ordering}
    if caps:
        return LiveRiskEngineConfig(
            bypass=False, max_notional_per_order=caps, max_order_submit_rate=rate
        )
    return LiveRiskEngineConfig(bypass=False, max_order_submit_rate=rate)


@dataclass
class StartupDeployment:
    """
    A deployment of the manifest folder the multi engine handles before the node runs.
    """

    entry: manifest_lib.DeploymentFile
    state: str
    notice: str | None
    strategy: object | None = None
    strategy_id: str | None = None
    saver: object | None = None


def make_gate(cfg: Settings) -> Callable[[dict, bool], tuple[str, str | None]]:
    """
    The per-deployment load gate (`settings.gate_deployment`) bound to this node's mode and keys.
    """

    def gate(manifest: dict, armed: bool) -> tuple[str, str | None]:
        return settings.gate_deployment(
            manifest,
            environment=cfg.environment,
            credentials_present=cfg.credentials is not None,
            paper=cfg.paper,
            armed=armed,
            platform_mode=cfg.mode_source == settings.MODE_SOURCE_PLATFORM,
            real_money_off=cfg.is_mainnet
            and not cfg.mainnet_gate_open
            and bool(cfg.key_sources.get("mainnet")),
        )

    return gate


def prepare_multi(
    cfg: Settings,
    entries: list[manifest_lib.DeploymentFile],
    armed_shas: set[str],
    iso: isolation.IsolationConfig | None = None,
    deploy_dir: str | None = None,
) -> list[StartupDeployment]:
    """
    The multi engine's start: gate every deployment of the folder and load the strategies that pass
    (D7 state restore, 2.8 volume pre-warm, 2.4d-2 native warm-up, each blocking here exactly as in
    the single engine; the node is not running yet). A deployment that fails is recorded with the
    reason and never affects the others. Unusable files and slot losers are reported by the engine's
    first tick.

    Patch 3.3: every strategy gets its isolation guard (handler timing, order budget). A deployment
    with a pending kill request (the node restarted in the middle of a kill) starts with its new
    orders refused; the engine's first tick finishes the kill.
    """
    iso = iso or isolation.IsolationConfig()
    gate = make_gate(cfg)
    wanted, _losers = deployment_engine.resolve_entries(
        entries, manifest_lib.MAX_ACTIVE_DEPLOYMENTS
    )
    out: list[StartupDeployment] = []
    preps: list[tuple[str, volume_prewarm.PendingPrep]] = []
    for entry in wanted.values():
        manifest = entry.manifest
        assert manifest is not None
        state, notice = gate(manifest, entry.sha in armed_shas)
        item = StartupDeployment(entry, state, notice)
        if state == settings.GATE_LOADED:
            try:
                item.strategy = platform_deployment.create_strategy(
                    manifest,
                    paper_leverage=cfg.paper_leverage if cfg.paper else None,
                    use_slot=True,
                    start_guard=True,
                )
                item.saver = strategy_state.attach(
                    manifest,
                    item.strategy,
                    trader_id=cfg.trader_id,
                    host=cfg.redis_host,
                    port=cfg.redis_port,
                    password=cfg.redis_password,
                )
                guard = deployment_controller.attach_guard(item.strategy, manifest, iso)
                if deploy_dir and manifest_lib.read_kill_request(
                    deploy_dir, str(manifest["deployment_id"])
                ):
                    guard.killing = True
                ok = bool(cfg.paper or cfg.environment == "mainnet")
                # started now, finished together below: N instances wait for one bound, not N
                for begin in (volume_prewarm.begin, native_warmup.begin, catalog_warmup.begin):
                    pending = begin(
                        item.strategy, environment_ok=ok, instrument_id=manifest["instrument_id"]
                    )
                    if not isinstance(pending, str):
                        preps.append((entry.deployment_id, pending))
                # Patch D45c: the history of the strategy's other coins (the node is not running yet: the
                # instrument cache is not known, the strategy's own start check names a missing coin)
                pending = feed_warmup.begin(
                    item.strategy,
                    environment_ok=ok,
                    instrument_id=manifest["instrument_id"],
                    flatten_only=bool(manifest.get("flatten_only")),
                )
                if not isinstance(pending, str):
                    preps.append((entry.deployment_id, pending))
            except Exception as exc:
                LOG.exception("Deployment %s failed to load", entry.deployment_id)
                item.state, item.notice = settings.GATE_ERROR, f"strategy failed to load: {exc}"
                item.strategy = item.saver = None
                # its queued warm-ups belong to the discarded strategy: do not wait for or finish them
                preps[:] = [(d, p) for d, p in preps if d != entry.deployment_id]
        if item.notice:
            LOG.warning("Deployment %s not active: %s", entry.deployment_id, item.notice)
        out.append(item)
    refused = finish_preps(preps, bound=feed_warmup.DEADLINE_S + 5.0)
    for item in out:  # Patch D45c: a strategy whose other coins' history cannot be had never starts
        reason = refused.get(item.entry.deployment_id)
        if reason is not None and item.strategy is not None:
            LOG.error("Deployment %s NOT started: %s", item.entry.deployment_id, reason)
            if item.saver is not None:
                try:
                    item.saver.detach()
                except Exception:
                    LOG.exception(
                        "Detaching the state saver of %s failed", item.entry.deployment_id
                    )
            item.state, item.notice = settings.GATE_ERROR, reason
            item.strategy = item.saver = None
    return out


def finish_preps(
    preps: list[tuple[str, volume_prewarm.PendingPrep]],
    *,
    bound: float = volume_prewarm.DEADLINE_S + 5.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, str]:
    """
    Wait for every start-up warm-up worker against ONE overall deadline (`bound`), then hand each payload
    over on this thread (`finish` also covers a worker that missed its own bound). The workers run in
    parallel, so N instances cost about one bound, not N. Never raises.

    Patch D45c: returns `{deployment id: reason}` for the deployments whose START must be refused (the history
    of the strategy's other coins could not be had: `feed_warmup.FeedStartError`); the other preparations only
    fall back to a slower warm-up.
    """
    deadline = clock() + bound
    while clock() < deadline and not all(p.done() for _, p in preps):
        sleep(0.05)
    refused: dict[str, str] = {}
    for deployment_id, prep in preps:
        try:
            LOG.info("Deployment %s: %s: %s", deployment_id, prep.label, prep.finish())
        except feed_warmup.FeedStartError as exc:
            refused[deployment_id] = str(exc)
        except Exception:
            LOG.exception("Deployment %s: %s failed", deployment_id, prep.label)
    return refused


def add_multi_strategies(node: LiveNode, startup: list[StartupDeployment]) -> None:
    """
    Register the strategies of the deployments loaded at start (the node is not running yet). One
    that cannot be registered is recorded as failed; the others and the node carry on.
    """
    for item in startup:
        if item.strategy is None:
            continue
        manifest = item.entry.manifest
        assert manifest is not None
        try:
            node.add_strategy(item.strategy)
            item.strategy_id = str(item.strategy.strategy_id)  # type: ignore[attr-defined]
            LOG.info(
                "Registered platform strategy %r as %s (graph %s, module sha256 %s)",
                manifest["strategy"]["name"],
                item.strategy_id,
                manifest["strategy"]["graph_sha256"][:12],
                manifest["strategy"]["module_sha256"][:12],
            )
        except Exception as exc:
            LOG.exception("Deployment %s could not be registered", item.entry.deployment_id)
            item.state, item.notice = (
                settings.GATE_ERROR,
                f"strategy could not be registered: {exc}",
            )
            item.strategy = item.saver = None


def startup_item(item: StartupDeployment) -> deployment_engine.Item:
    """
    The status item of a start-up deployment (what the engine adopts and publishes).
    """
    manifest = item.entry.manifest or {}
    return deployment_engine.Item(
        deployment_id=item.entry.deployment_id,
        sha=item.entry.sha,
        manifest=item.entry.manifest,
        state=deployment_engine.STATE_LOADED
        if item.strategy_id is not None
        else (
            deployment_engine.STATE_LOADING
            if item.strategy is not None
            else (
                item.state if item.state != settings.GATE_LOADED else deployment_engine.STATE_ERROR
            )
        ),
        error=item.notice,
        source="start",
        slot=manifest.get("slot", ""),
        instrument_id=manifest.get("instrument_id", ""),
        strategy_id=item.strategy_id,
        since=time.time(),
        risk_cap=deployment_engine.RISK_ENGINE_AND_CODE,
    )


def build_sandbox_config(cfg: Settings) -> SandboxExecutionClientConfig:
    """
    The paper account: one USDT balance, margin account with netting positions (like Bybit USDT
    perpetuals, one position per instrument), Bybit's default taker/maker fee rates.
    """
    usdt = Currency.from_str(settings.PAPER_CURRENCY)
    return SandboxExecutionClientConfig(
        venue=Venue.from_str(settings.BYBIT_VENUE),
        starting_balances=[Money(cfg.paper_starting_balance, usdt)],
        account_id=AccountId.from_str(cfg.account_id),
        base_currency=usdt,
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        default_leverage=Decimal(cfg.paper_leverage),
        fee_model=MakerTakerFeeModel(maker_rate=PAPER_MAKER_FEE, taker_rate=PAPER_TAKER_FEE),
        bar_execution=False,
        trade_execution=False,
    )


def build_data_engine_config() -> LiveDataEngineConfig:
    """
    Engine-wide: an INTERNAL time-bar aggregator drops the partial window it starts in (Patch 1.1b).
    The recorder's own subscriptions already ask for this; the setting also covers an aggregator that
    a second-candle STRATEGY creates first (shared per bar type, the first subscriber's options win).
    """
    return LiveDataEngineConfig(time_bars_skip_first_non_full_bar=True)


def build_node(
    cfg: Settings,
    platform_strategy: object | None = None,
    cleanup_instruments: tuple[str, ...] = (),
    cleanup_done: Callable[[set[str]], object] | None = None,
    *,
    startup: list[StartupDeployment] | None = None,
    context: deployment_controller.Context | None = None,
) -> LiveNode:
    """
    Build the `LiveNode` (clients, cache backing, logging, actors) from `cfg`.

    `cleanup_instruments` are the instruments whose leftover non-reduce-only orders the start-up
    cleanup (Patch D16) cancels; it is registered before the platform strategy.

    Multi engine (`cfg.engine == "multi"`, Patch 3.0): `startup` are the deployments loaded at start,
    registered one by one; the node gets the deployment Controller, and `context` (shared with the
    Controller) receives the cleanup strategy it needs for the deployments it adds later.
    """
    # Paper trading streams the PUBLIC mainnet market data (no keys) and simulates the account.
    bybit_environment = (
        BybitEnvironment.MAINNET
        if cfg.paper
        else getattr(BybitEnvironment, cfg.environment.upper())
    )
    product_types = [getattr(BybitProductType, name) for name in cfg.product_types]
    # Patch 1.2: recording a product the .env does not list widens only the DATA client
    data_product_types = [
        getattr(BybitProductType, name)
        for name in getattr(cfg, "data_product_types", cfg.product_types)  # old Settings: no field
    ]
    api_key = cfg.credentials.api_key if cfg.credentials else None
    api_secret = cfg.credentials.api_secret if cfg.credentials else None

    builder: LiveNodeBuilder = LiveNode.builder(
        "BYBIT-PAPER-NODE" if cfg.paper else f"BYBIT-{cfg.environment.upper()}-NODE",
        TraderId.from_str(cfg.trader_id),
        Environment.SANDBOX if cfg.paper else Environment.LIVE,
    ).with_logging(build_logger_config(cfg))

    cache_database = build_cache_database(cfg)
    if cache_database is not None:
        builder = builder.with_cache_database_factory(cache_database)
    if cfg.cache_backend == "redis":
        builder = builder.with_load_state(True).with_save_state(True)

    if cfg.msgbus_streams:
        message_bus, message_bus_backing = build_msgbus_config(cfg)
        builder = builder.with_msgbus_config(message_bus).with_external_msgbus_factory(
            message_bus_backing,
        )

    builder = builder.add_data_client(
        None,
        BybitDataClientFactory(),
        BybitDataClientConfig(
            product_types=data_product_types,
            environment=bybit_environment,
            api_key=api_key,
            api_secret=api_secret,
        ),
    )

    ordering = [
        item.entry.manifest
        for item in startup or ()
        if item.strategy is not None and item.entry.manifest is not None
        if settings.deployment_orders_enabled(item.entry.manifest)
    ]
    if cfg.engine == "multi":
        # Risk limits of the order-placing deployments loaded at start, enforced by the risk engine in
        # addition to the generated code. A deployment added while the node runs has NO engine-level
        # notional cap (rc9 cannot change the engine config once the node is built); its code-level
        # limits apply and its status says `risk_cap: code-only` (Patch 3.3 documents why and how to
        # get an engine cap: restart the node). The node's submit rate is always set.
        builder = builder.with_risk_engine_config(
            multi_risk_engine_config(
                ordering, context.isolation if context is not None else isolation.IsolationConfig()
            ),
        )
        builder = builder.with_controller(
            ImportableControllerConfig(
                controller_path=deployment_controller.CONTROLLER_PATH,
                config_path=deployment_controller.CONTROLLER_CONFIG_PATH,
                config={"actor_id": "DEPLOYMENT_CONTROLLER-001"},
            )
        )
    elif cfg.orders_enabled:
        # Deployment risk limits, enforced by the risk engine in addition to the generated code.
        # The engine has no max-position setting, only per-order notional and the submit rate.
        assert cfg.deployment is not None
        risk = cfg.deployment["risk"]
        builder = builder.with_risk_engine_config(
            LiveRiskEngineConfig(
                bypass=False,
                max_notional_per_order={
                    cfg.deployment["instrument_id"]: Decimal(str(risk["max_order_notional"])),
                },
                max_order_submit_rate=risk["max_order_submit_rate"],
            ),
        )

    if cfg.paper:
        # Simulated account: nothing to reconcile with. Fills come from the sandbox matching engine
        # against the live best bid/ask; bars and trade ticks do not move the simulated market
        # (bar_execution/trade_execution off), so the account follows the real order book only.
        builder = builder.with_reconciliation(reconciliation=False).add_simulated_exec_client(
            BYBIT,
            SandboxExecutionClientFactory(),
            build_sandbox_config(cfg),
        )
    elif cfg.has_exec_client:
        # Reconcile account, order and position state with the venue on startup.
        # The risk engine is not bypassed (defaults, or the deployment limits above).
        builder = builder.with_reconciliation(reconciliation=True).add_exec_client(
            None,
            BybitExecutionClientFactory(),
            BybitExecutionClientConfig(
                product_types=product_types,
                environment=bybit_environment,
                api_key=api_key,
                api_secret=api_secret,
                account_id=AccountId.from_str(cfg.account_id),
            ),
        )

    builder = builder.with_data_engine_config(build_data_engine_config())

    node = builder.build()

    for tester_config in build_data_tester_configs(cfg):
        node.add_builtin_actor("DataTester", tester_config)

    if cfg.has_exec_client:
        node.add_actor(
            Reporter(
                ReporterConfig(
                    venue=settings.BYBIT_VENUE,
                    paper=cfg.paper,
                    epoch=cfg.paper_epoch if cfg.paper else None,
                    currency=settings.PAPER_CURRENCY,
                )
            )
        )

    second_plan = build_second_bars_plan(cfg)
    if second_plan:
        node.add_actor(SecondBars(SecondBarsConfig(client_id=BYBIT, plan=second_plan)))

    cleaner = add_startup_cleanup(
        node, cfg, cleanup_instruments, cleanup_done, always=cfg.engine == "multi"
    )
    add_user_hook(node, cfg)
    if cfg.engine == "multi":
        if context is not None:
            context.cleaner = cleaner
            context.risk_instruments = frozenset(d["instrument_id"] for d in ordering)
            context.risk_caps = {
                d["instrument_id"]: float(d["risk"]["max_order_notional"]) for d in ordering
            }
        add_multi_strategies(node, startup or [])
    else:
        add_platform_strategy(node, cfg, platform_strategy)
    return node


def final_savers(
    startup: list[StartupDeployment], context: deployment_controller.Context | None
) -> list:
    """
    The state savers still running at shutdown (multi engine): those of the deployments loaded at
    start and of the ones the controller added later, each once.
    """
    savers: dict[int, object] = {}
    for item in startup:
        if item.strategy_id is not None and item.saver is not None:
            savers[id(item.saver)] = item.saver
    engine = context.engine if context is not None else None
    for entry in engine.shutdown() if engine is not None else ():
        if entry.saver is not None:
            savers[id(entry.saver)] = entry.saver
    return list(savers.values())


def child_status(
    cfg: Settings,
    manifest: dict | None,
    state: str,
    started_at: float,
    last_error: str | None = None,
    *,
    records: list[dict] | None = None,
    armed: list[str] | None = None,
    restart: dict | None = None,
) -> dict:
    """
    Build the status fields this process hands to the supervisor.

    Multi engine: `records` are the per-deployment entries (`deployments`; `deployment` stays a
    one-entry summary for older readers), `armed` the manifest fingerprints that are armed (the
    supervisor keeps them armed across a node restart) and `restart` a request for a node restart
    (a deployment needs something the running node lacks).
    """
    multi = cfg.engine == "multi"
    forecaster = kronos_feed.hub_status()  # Patch 5.3: None until a Kronos strategy exists
    summary: dict = {"state": "none"}
    if multi and records:
        first = next((r for r in records if r["state"] == "loaded"), records[0])
        summary = {k: first.get(k) for k in ("state", "id", "instrument_id", "error")}
    out = {
        "engine": cfg.engine,
        # Patch K3: this child has the Kronos fork code (the multi engine publishes the per-deployment fork
        # status the platform shows); the supervisor lists the capability only when it reads this
        **({"kronos_models": True} if multi and kronos_feed.SUPPORTS_FORK_MODELS else {}),
        "deployments": list(records or []) if multi else [],
        "armed_manifests": list(armed or []) if multi else [],
        "restart_needed": restart if multi else None,
        "state": state,
        "started_at": started_at,
        "last_error": last_error,
        "environment": cfg.environment,
        "engine_version": node_status.engine_version(),
        "mode": node_mode(cfg),
        "mode_source": cfg.mode_source,
        # why the node ignores the platform settings: "forced" (PLATFORM_MODE_FROM_ENV=true) or
        # "no_settings" (settings.json does not exist yet); None when it follows them
        "legacy_reason": cfg.legacy_reason,
        "mode_notice": cfg.mode_notice,
        "paper": cfg.paper,
        "trading_epoch": cfg.trading_epoch,
        # labels and booleans only, never key material
        "key_sources": dict(cfg.key_sources),
        "key_pairs": {name: source is not None for name, source in cfg.key_sources.items()},
        # Patch D70: the real-money gate this node process really used (the `.env` line or the switch)
        "mainnet_gate": {"open": cfg.mainnet_gate_open, "source": cfg.mainnet_gate_source},
        "store": {"ok": cfg.store_error is None, "error": cfg.store_error},
        "paper_info": (
            {
                "account_id": cfg.paper_account_id,
                "epoch": cfg.paper_epoch,
                "currency": settings.PAPER_CURRENCY,
                "starting_balance": cfg.paper_starting_balance,
                "configured_balance": cfg.paper_configured_balance,
                "leverage": cfg.paper_leverage,
                "carry_note": cfg.paper_carry_note,
            }
            if cfg.paper
            else None
        ),
        "record_bars": {
            "enabled": cfg.record_bars,
            "bar_spec": cfg.record_bar_spec,
            "bar_types": list(cfg.record_bar_types),
            # Patch D73: where each value came from ("settings" = the Settings screen, "env" = the `.env`
            # default), the `.env` defaults (the API never reads `.env`: it learns them here) and what was
            # wrong in the stored section (empty: nothing)
            "sources": dict(cfg.recording_sources),
            "env_default": dict(cfg.recording_env_default),
            "problems": list(cfg.recording_problems),
            # Patch 1.1a: what this run builds (live 1-second readings, stored 5/10/15/30 s candles)
            "second_candles": {
                "enabled": bool(cfg.second_instruments),
                # Patch 1.1b: the RECORD_SECOND_BARS switch itself (the API refuses second-candle
                # strategies while it is off)
                "feature_enabled": bool(cfg.record_second_bars),
                "live_bar_types": list(cfg.live_second_bar_types),
                "stored_bar_types": list(cfg.second_bar_types),
                "intervals": {i: list(v) for i, v in cfg.second_bar_intervals.items()},
                "retention_days": runtime_settings.retention_days_for(cfg.market_data),
                "configured": cfg.market_data is not None,
            },
        },
        "deployment": summary
        if multi
        else {
            **platform_deployment.describe_status(manifest, cfg),
            # Patch 5.3: the single engine reports the forecaster's state when the strategy has Kronos blocks
            # a trained model in the single engine: never "ok", nothing here watches it
            **(
                {
                    "forecast": {
                        "state": "unavailable",
                        "message": kronos_feed.SINGLE_ENGINE_FORK_MESSAGE,
                    }
                }
                if kronos_feed.uses_fork()
                else {
                    "forecast": {
                        "state": "unavailable" if forecaster["problem"] else "ok",
                        "message": forecaster["problem"] or "",
                    }
                }
                if forecaster is not None
                else {}
            ),
        },
        "forecaster": forecaster,
    }
    if cfg.pinned_environment is not None:
        # Patch D62a: only a node service pinned to an environment says so
        out["pinned_environment"] = cfg.pinned_environment
    return out


def refused_start_status(
    cfg: Settings, manifest: dict | None, started_at: float, reason: str
) -> dict:
    """
    Patch D19: the child status after the single engine's strategy refused to start (its coin is not in
    the instrument cache). The node keeps running; the deployment is `error` with the reason (the API
    shows it as the deployment's `node_state` / `node_error`), never `loaded`, and no longer places orders.
    """
    return child_status(
        replace(cfg, deployment_notice=reason), manifest, "running", started_at, reason
    )


def final_status_cfg(cfg: Settings, refused: list[str]) -> Settings:
    """
    Patch D19: the config for the final status writes (clean stop, node failure): after a refused
    start the deployment must stay `error` there too, not revert to `loaded` with orders enabled.
    """
    return replace(cfg, deployment_notice=refused[0]) if refused else cfg


def read_runtime(
    deploy_dir: str, env: dict[str, str] | os._Environ[str] | None = None
) -> tuple[dict | None, str | None]:
    """
    Read the platform runtime settings. ``(None, None)`` when the file does not exist (legacy mode:
    the mode comes from `.env`). An unreadable or invalid file must NEVER fall back to the `.env`
    environment (which could be mainnet): the node then runs in Demo (paper) mode and says so.
    """
    source = os.environ if env is None else env
    pinned = node_identity.pinned_environment(source)
    if pinned is not None:
        return read_pinned_runtime(deploy_dir, pinned, source)
    try:
        if settings.env_bool(os.environ if env is None else env, "PLATFORM_MODE_FROM_ENV", False):
            return None, None  # explicit legacy mode: BYBIT_ENVIRONMENT decides
        loaded = runtime_settings.read_settings(deploy_dir)
    except settings.SettingsError as exc:
        LOG.error("PLATFORM_MODE_FROM_ENV is invalid: %s", exc)
        fallback = runtime_settings.default_settings("invalid-settings")
        return fallback, f"{exc}; running in Demo (paper) mode"
    except runtime_settings.SettingsFileError as exc:
        LOG.error("Platform settings are unusable: %s", exc)
        fallback = runtime_settings.default_settings("invalid-settings")
        return fallback, f"platform settings are unusable ({exc}); running in Demo (paper) mode"
    return (loaded[0] if loaded else None), None


def read_pinned_runtime(
    deploy_dir: str, pinned: str, env: Mapping[str, str] | os._Environ[str]
) -> tuple[dict, str | None]:
    """
    Patch D62a: the runtime settings of a node service pinned to `pinned` (`NODE_ENVIRONMENT`). The
    document is read from THIS node's own folder; its `mode` is replaced by the pinned environment, so a
    node never follows the global mode, `PLATFORM_MODE_FROM_ENV` or `BYBIT_ENVIRONMENT`. A missing file
    gives the defaults (a real-money node starts without a paper epoch it does not use); an unreadable
    file gives the defaults too, with a notice, and NEVER another environment.
    """
    notice: str | None = None
    try:
        loaded = runtime_settings.read_settings(deploy_dir)
    except runtime_settings.SettingsFileError as exc:
        LOG.error("Platform settings are unusable: %s", exc)
        loaded = None
        notice = f"platform settings are unusable ({exc}); using the defaults"
    doc = (
        dict(loaded[0])
        if loaded
        else runtime_settings.default_settings("invalid-settings" if notice else "not-initialised")
    )
    if loaded and doc["mode"] != pinned:
        notice = (
            f"the settings file names the mode {doc['mode']}; this node is pinned to {pinned} "
            "(NODE_ENVIRONMENT) and ignores it"
        )
    doc["mode"] = pinned
    if settings.env_bool(env, "PLATFORM_MODE_FROM_ENV", False):
        LOG.warning("PLATFORM_MODE_FROM_ENV is ignored: this node is pinned to %s", pinned)
    return doc, notice


def load_store_credentials(
    env: dict[str, str] | os._Environ[str],
    mode: str,
    only: tuple[str, ...] | None = None,
) -> tuple[dict[str, settings.Credentials], dict[str, bool], str | None]:
    """
    Read the encrypted platform key store (read-only). Returns
    ``(credentials, presence, problem)``: `credentials` holds ONLY the pair of `mode` (the other
    environment's pair is decrypted transiently to report that it exists and is then dropped, so
    a mainnet pair never sits in a testnet node's memory), `presence` says which environments have
    a complete pair. Patch D62a: `only` (a node pinned to an environment) limits `presence` to the
    environments that node may look at. Any failure yields no keys plus a message without secrets, never an exception
    (the node falls back to `.env` keys or runs data-only).
    """
    primary = (env.get("PLATFORM_SECRETS_KEY") or "").strip()
    if not primary:
        return {}, {}, "PLATFORM_SECRETS_KEY is not set: the encrypted key store is unavailable"
    directory = settings.env_str(env, "PLATFORM_SECRETS_DIR", DEFAULT_SECRETS_DIR)
    try:
        keys = secretstore.parse_master_keys(primary, env.get("PLATFORM_SECRETS_KEY_OLD"))
        store = secretstore.SecretStore(
            os.path.join(directory, secretstore.EXCHANGE_FILE),
            keys,
            secretstore.PURPOSE_EXCHANGE,
            writable=False,
        )
        presence = (
            secretstore.exchange_pairs_present(store)
            if only is None
            else secretstore.exchange_pairs_present(store, only)
        )
        pairs = (
            secretstore.load_exchange_credentials(store, (mode,))
            if mode in runtime_settings.REAL_MODES
            else {}
        )
    except secretstore.StoreError as exc:
        return {}, {}, f"key store unavailable: {exc}"
    except Exception as exc:  # defensive: never let a store problem take the node down
        return {}, {}, f"key store unavailable ({type(exc).__name__})"
    return (
        {
            name: settings.Credentials(api_key=key, api_secret=secret)
            for name, (key, secret) in pairs.items()
        },
        presence,
        None,
    )


def read_peer_status(cfg: Settings, peer_trader_id: str) -> dict | None:
    """
    Patch D62a: the status document the other node service publishes (None when it publishes none, or
    Redis cannot be read: the check then cannot say anything and the node starts).
    """
    try:
        raw = redis_min.get_text(
            cfg.redis_host,
            cfg.redis_port,
            cfg.redis_password,
            node_status.status_key(peer_trader_id),
        )
        loaded = json.loads(raw) if raw else None
    except (redis_min.RedisError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def store_credentials_for(
    env: dict[str, str] | os._Environ[str], mode: str, pinned: str | None
) -> tuple[dict[str, settings.Credentials], dict[str, bool], str | None]:
    """
    Patch D62a: the key store as THIS node may use it. A node pinned to demo never opens the store (it
    was not even given the master key); a node pinned to a real environment looks at its own pair only;
    a node without the pin does what it always did.
    """
    if pinned == "demo":
        return {}, {}, None
    return load_store_credentials(
        env, mode, node_identity.key_environments(pinned) if pinned is not None else None
    )


def cache_scope(cfg: Settings) -> str:
    """
    Which trading scope owns the node's cache keys in Redis. Paper never uses the cache database,
    but its scope name is recorded so the next real run starts from a clean slate.
    """
    if cfg.paper:
        return "paper"
    if cfg.mode_source == settings.MODE_SOURCE_ENV and cfg.environment == "demo":
        return "bybit-demo"  # the legacy Bybit demo-trading environment is its own scope
    # testnet/mainnet carry the SAME label in legacy and platform mode, so moving a legacy
    # deployment under the platform settings never discards the venue state it was running on
    return cfg.environment


def reconcile_cache_scope(cfg: Settings) -> None:
    """
    Discard the trading state (accounts, orders, positions, strategy state, and the replayed
    account/order/position event streams) of a DIFFERENT scope before this node starts.

    With GUI mode switching, testnet/mainnet/paper all share TRADER_ID (dashboard and recorder
    stream names depend on it), so without this the Redis cache of one scope would be reloaded into
    the next one (stale testnet positions adopted on mainnet, stale paper orders reloaded into a
    fresh sandbox). Real scopes are re-synchronised from the venue by reconciliation. A paper run is
    always a fresh simulation, so its state is discarded on EVERY paper start (the account balance is
    carried over separately, see `paper_state.py`). Market-data
    keys, instruments, currencies and the platform keys are never touched.
    """
    scope = cache_scope(cfg)
    host, port, password = cfg.redis_host, cfg.redis_port, cfg.redis_password
    try:
        current = redis_min.get_text(
            host, port, password, node_status.cache_scope_key(cfg.trader_id)
        )
        if current == scope and not cfg.paper:
            return  # same real scope: the cache is reloaded and reconciled with the venue
        if current is None and not cfg.paper:
            # An install that never wrote the label (every pre-feature install): its cache IS this
            # real scope's, so adopt it. Purging would cut reconciled orders/positions off from the
            # strategy that owns them.
            redis_min.set_persistent(
                host, port, password, node_status.cache_scope_key(cfg.trader_id), scope
            )
            LOG.info("Trading scope %s adopted (no previous label): cache kept", scope)
            return
        deleted = 0
        prefix = f"trader-{cfg.trader_id}"
        for name in CACHE_STATE_PREFIXES:
            deleted += redis_min.delete_prefix(host, port, password, f"{prefix}:{name}:")
        for topic in EVENT_STREAM_PREFIXES:
            deleted += redis_min.delete_prefix(
                host, port, password, f"{prefix}:{settings.MSGBUS_STREAMS_PREFIX}:{topic}"
            )
        redis_min.set_persistent(
            host, port, password, node_status.cache_scope_key(cfg.trader_id), scope
        )
        LOG.info(
            "Trading scope changed (%s -> %s): discarded %d cached trading-state keys",
            current or "unknown",
            scope,
            deleted,
        )
    except redis_min.RedisError as exc:
        if cfg.paper:
            LOG.warning(
                "Could not reconcile the Redis cache scope (paper mode, continuing): %s", exc
            )
        else:
            raise


def main() -> int:
    """
    Load settings, build the node, and run it until it is told to stop.

    Returns
    -------
    int
        Process exit code: 0 on a clean shutdown, 2 on invalid configuration, 1 on a
        runtime failure.

    """
    configure_bootstrap_logging()
    started_at = time.time()
    # secrets arrive through an inherited pipe, never through this process's environment
    env: dict[str, str] = {**os.environ, **read_secret_env(os.environ)}
    kronos_feed.configure(env.get("KRONOS_FORECASTER_TOKEN"))  # Patch 5.3
    deploy_dir = env.get("PLATFORM_DEPLOY_DIR", settings.DEFAULT_DEPLOY_DIR)
    try:
        engine = manifest_lib.engine_mode(env)
        pinned = node_identity.pinned_environment(env)  # Patch D62a
        shared_id = node_identity.check_trader_ids(env)
        if shared_id:
            raise SettingsError(shared_id)
    except (manifest_lib.ManifestError, node_identity.IdentityError, SettingsError) as exc:
        LOG.error("Invalid configuration: %s", exc)
        node_status.write_child_status(
            {"state": "error", "last_error": f"invalid configuration: {exc}"}
        )
        return 2
    entries: list[manifest_lib.DeploymentFile] = []
    armed_shas: set[str] = set()
    # Patch 3.3: NODE_ORDER_RATE, NODE_WATCHDOG_P99_MS / _CALL_MS / _AUTO_PAUSE (the multi engine)
    iso = isolation.IsolationConfig.from_env(env)
    if engine == "multi":
        LOG.info(
            "Isolation: node order rate %g/s shared by the order-placing deployments; watchdog "
            "p99 > %g ms or one call > %g ms alerts; auto-pause %s",
            iso.node_order_rate,
            iso.p99_ms,
            iso.call_ms,
            "ON" if iso.auto_pause else "off",
        )
    if engine == "multi":
        # Patch 3.0: one manifest file per deployment; the controller handles later changes
        manifest, manifest_error, manifest_sha = None, None, None
        entries = manifest_lib.read_deployments(deploy_dir)
        armed = False
        # fingerprints of the manifests the supervisor saw being published while running (Patch D63:
        # no gate reads them any more; a mainnet deployment found at a cold start loads by itself)
        armed_shas = {x for x in env.get("PLATFORM_ARMED_MANIFESTS", "").split(",") if x}
    else:
        manifest, manifest_error, manifest_sha = platform_deployment.read_deployment(deploy_dir)
        # The supervisor exports the fingerprint of a manifest it saw being PUBLISHED while running
        # (Patch D63: informational only; a manifest found at a cold start loads by itself).
        armed = bool(manifest_sha) and env.get("PLATFORM_ARMED_MANIFEST_SHA256") == manifest_sha

    runtime, runtime_notice = read_runtime(deploy_dir, env)
    stored: dict[str, settings.Credentials] = {}
    presence: dict[str, bool] = {}
    store_error: str | None = None
    paper_carry: float | None = None
    if runtime is not None:
        stored, presence, store_error = store_credentials_for(env, runtime["mode"], pinned)
        if store_error and runtime["mode"] == "demo":
            store_error = None  # paper trading needs no keys: not worth a warning
        if runtime["mode"] == "demo":
            paper_carry = paper_state.carry_equity(
                paper_state.read_state(
                    settings.env_str(env, "REDIS_HOST", "redis"),
                    settings.env_int(env, "REDIS_PORT", 6379),
                    settings.env_str(env, "REDIS_PASSWORD") or None,
                    settings.env_str(env, "TRADER_ID", "TRADER-001"),
                ),
                runtime["paper"]["epoch"],
            )

    try:
        cfg = settings.load_settings(
            env,
            deployment=manifest,
            armed=armed,
            runtime=runtime,
            stored_credentials=stored,
            stored_presence=presence,
            paper_carry=paper_carry,
            store_error=store_error,
            deployments=[e.manifest for e in entries if e.manifest is not None]
            if engine == "multi"
            else None,
        )
    except SettingsError as exc:
        LOG.error("Invalid configuration: %s", exc)
        node_status.write_child_status(
            {"state": "error", "last_error": f"invalid configuration: {exc}"}
        )
        return 2
    if cfg.is_mainnet and not cfg.mainnet_gate_open:
        # Patch D70 round 2: the gate is closed, so the decrypted pair is not needed any more (`key_pairs`
        # reporting comes from `presence`): do not keep it in this process
        stored = {}
    if pinned in node_identity.REAL_ENVIRONMENTS:
        # Patch D62a: two nodes never trade one exchange account at once. When the other node service
        # publishes a status for the same real environment (not paper), this node does not start.
        peer_id = (env.get(node_identity.PEER_VAR) or "").strip()
        peer = read_peer_status(cfg, peer_id) if peer_id else None
        conflict = node_identity.peer_conflict(cfg.environment, cfg.paper, peer)
        if conflict:
            LOG.error("Invalid configuration: %s", conflict)
            node_status.write_child_status(
                {"state": "error", "last_error": f"invalid configuration: {conflict}"}
            )
            return 2
    if manifest_error:
        cfg = replace(cfg, deployment_notice=manifest_error)
    cfg = replace(cfg, run_id=str(int(started_at)))
    if runtime is None:
        forced = settings.env_bool(env, "PLATFORM_MODE_FROM_ENV", False)
        cfg = replace(cfg, legacy_reason="forced" if forced else "no_settings")
    if runtime_notice:
        cfg = replace(cfg, mode_notice=runtime_notice)

    scrub_credential_env()
    del env  # the merged copy (with the secrets) is not needed any more
    try:
        reconcile_cache_scope(cfg)
    except redis_min.RedisError as exc:
        LOG.error("Cannot reconcile the Redis cache scope: %s", exc)
        node_status.write_child_status(
            {"state": "error", "last_error": f"redis unavailable at start: {exc}"}
        )
        return 1

    state_saver = None
    refused: list[str] = []

    def report_refused_start(reason: str) -> None:
        """
        Patch D19 (single engine; runs once on the event loop): the strategy's start was refused
        because its coin is not in the instrument cache. The strategy stays registered but inert (it
        never subscribed); the deployment is published as failed (`state: error`, the reason), so
        it is not "loaded" or armed, and its stored state is left alone.
        """
        LOG.error("Platform deployment NOT running: %s", reason)
        refused.append(reason)
        if state_saver is not None:
            state_saver.detach()
        node_status.write_child_status(refused_start_status(cfg, manifest, started_at, reason))

    # Load the platform strategy BEFORE building the node: a module that fails verification or
    # import must never take the node down; it then runs without the strategy (data/account only).
    strategy = None
    startup: list[StartupDeployment] = []
    if cfg.engine == "multi":
        startup = prepare_multi(cfg, entries, armed_shas, iso, deploy_dir)
        cfg = replace(
            cfg,
            orders_loaded=any(
                i.strategy is not None
                and i.entry.manifest is not None
                and settings.deployment_orders_enabled(i.entry.manifest)
                for i in startup
            ),
        )
    elif cfg.deployment_active:
        try:
            strategy = platform_deployment.create_strategy(
                cfg.deployment,
                paper_leverage=cfg.paper_leverage if cfg.paper else None,
                # Patch D19: a coin missing from the instrument cache must not fail the node's start
                start_guard=True,
                cache_only=True,
                on_start_failure=lambda reason: report_refused_start(reason),
            )
        except Exception as exc:
            LOG.exception("Platform strategy failed to load")
            cfg = replace(cfg, deployment_notice=f"strategy failed to load: {exc}")
    # Patch D7: restore the Counter / Latch / Bars since / Once per day state of THIS deployment
    # (Redis, keyed by deployment id; code hash, graph and instrument must match). Never raises.
    if strategy is not None and cfg.deployment_active and cfg.deployment is not None:
        state_saver = strategy_state.attach(
            cfg.deployment,
            strategy,
            trader_id=cfg.trader_id,
            host=cfg.redis_host,
            port=cfg.redis_port,
            password=cfg.redis_password,
        )
    log_banner(cfg)
    if cfg.engine == "multi" and len(cfg.trader_id.rsplit("-", 1)[-1]) > 3:
        # Bybit limits a client order id to 36 characters: O-YYYYMMDD-HHMMSS-<trader tag>-<slot>-<n>
        LOG.warning(
            "TRADER_ID %r has a %d-character tag: with the multi engine's 5-character strategy tag "
            "client order ids can exceed Bybit's 36 characters and be rejected. Use a tag of at most "
            "3 characters (e.g. TRADER-001).",
            cfg.trader_id,
            len(cfg.trader_id.rsplit("-", 1)[-1]),
        )
    if cfg.deployment_notice:
        LOG.warning("Platform deployment NOT active: %s", cfg.deployment_notice)
    node_status.write_child_status(
        child_status(
            cfg,
            manifest,
            "starting",
            started_at,
            cfg.deployment_notice,
            records=[startup_item(i).record() for i in startup],
            armed=sorted(armed_shas),
        )
    )

    # Patch D26: the base bars' warm-up comes from the Data catalog first (only the gaps from Bybit's
    # public klines); its worker runs next to the two preparations below and is finished after them.
    base_prep = None
    if strategy is not None and cfg.deployment_active and cfg.deployment is not None:
        base_prep = catalog_warmup.begin(
            strategy,
            environment_ok=bool(cfg.paper or cfg.environment == "mainnet"),
            instrument_id=cfg.deployment["instrument_id"],
        )

    # Patch 2.8: prepare the volume blocks' warm-up from whole klines (Data catalog + Bybit public
    # klines, 20 s at most; never raises). Only a strategy with volume blocks is touched.
    if strategy is not None and cfg.deployment_active and cfg.deployment is not None:
        volume_prewarm.attach(
            strategy,
            environment_ok=bool(cfg.paper or cfg.environment == "mainnet"),
            instrument_id=cfg.deployment["instrument_id"],
        )

    # Patch 2.4d-2: native higher-timeframe klines for a multi-timeframe strategy's warm-up (catalog +
    # Bybit public klines, 20 s at most; never raises). Only such a strategy is touched.
    if strategy is not None and cfg.deployment_active and cfg.deployment is not None:
        native_warmup.attach(
            strategy,
            environment_ok=bool(cfg.paper or cfg.environment == "mainnet"),
            instrument_id=cfg.deployment["instrument_id"],
        )

    # Patch D45c: the history of the strategy's other coins (Market bars blocks). When it cannot be had the
    # strategy is not started at all (a node never runs half of its coins).
    if strategy is not None and cfg.deployment_active and cfg.deployment is not None:
        try:
            outcome = feed_warmup.attach(
                strategy,
                environment_ok=bool(cfg.paper or cfg.environment == "mainnet"),
                instrument_id=cfg.deployment["instrument_id"],
                flatten_only=bool(cfg.deployment.get("flatten_only")),
            )
            if not outcome.startswith(("none", "skipped")):
                LOG.info("Other coins' history: %s", outcome)
        except feed_warmup.FeedStartError as exc:
            LOG.error("Platform deployment NOT started: %s", exc)
            if state_saver is not None:
                state_saver.detach()
            strategy = None
            base_prep = None
            cfg = replace(cfg, deployment_notice=str(exc))

    if base_prep is not None and not isinstance(base_prep, str):
        base_prep.wait()  # only THIS thread ever hands the prepared bars to the strategy
        LOG.info("%s: %s", base_prep.label, base_prep.finish())

    # Patch D16: leftover entry orders of this deployment's instrument and of the previous run's
    # deployment are cancelled at start (after reconciliation); the current instrument is
    # remembered for the next start. Never raises.
    # Multi engine (Patch 3.0): every deployment's instrument, paused or refused ones included
    current_instrument: str | list[str] | None = (
        [d["instrument_id"] for d in cfg.deployments]
        if cfg.engine == "multi"
        else (cfg.deployment["instrument_id"] if cfg.deployment else None)
    )
    memory = startup_cleanup.Memory(
        cfg.trader_id,
        cache_scope(cfg),
        host=cfg.redis_host,
        port=cfg.redis_port,
        password=cfg.redis_password,
        cap=startup_cleanup.MAX_REMEMBERED + manifest_lib.MAX_ACTIVE_DEPLOYMENTS
        if cfg.engine == "multi"
        else startup_cleanup.MAX_REMEMBERED,
    )
    stored = memory.load()
    cleanup_instruments = tuple(
        startup_cleanup.merge(current_instrument, stored, warn=True, cap=memory.cap)
    )
    # remembered BEFORE the run so that a failed start loses nothing; the cleanup pass forgets only
    # the stored instruments it really checked
    memory.store(cleanup_instruments)
    cleanup_done = memory.completion(current_instrument, stored)

    context: deployment_controller.Context | None = None
    if cfg.engine == "multi":

        def publish(records: list[dict], armed_list: list[str], restart: dict | None) -> None:
            node_status.write_child_status(
                child_status(
                    cfg,
                    None,
                    "running",
                    started_at,
                    None,
                    records=records,
                    armed=armed_list,
                    restart=restart,
                )
            )

        context = deployment_controller.Context(
            cfg=cfg,
            deploy_dir=deploy_dir,
            gate=make_gate(cfg),
            publish=publish,
            armed={sha: True for sha in armed_shas},
            memory=memory,
            remembered=list(cleanup_instruments),
            isolation=iso,
        )
        deployment_controller.install(context)

    node: LiveNode | None = None
    exit_code = 0
    try:
        node = build_node(
            cfg,
            strategy,
            cleanup_instruments,
            cleanup_done,
            startup=startup,
            context=context,
        )
        if context is not None:
            context.startup = [
                (
                    i.entry,
                    deployment_engine.STATE_LOADED if i.strategy_id is not None else i.state,
                    i.notice,
                    i.strategy,
                    i.strategy_id,
                    i.saver,
                )
                for i in startup
            ]
        node_status.write_child_status(
            child_status(
                cfg,
                manifest,
                "running",
                started_at,
                cfg.deployment_notice,
                records=[startup_item(i).record() for i in startup],
                armed=sorted(armed_shas),
            )
        )
        if state_saver is not None:
            state_saver.start()
        for item in startup:
            if item.strategy_id is not None and item.saver is not None:
                item.saver.start()  # type: ignore[attr-defined]
        node.run()
    except KeyboardInterrupt:
        LOG.info("Interrupted")
    except Exception as exc:
        LOG.exception("Node failed")
        exit_code = 1
        node_status.write_child_status(
            child_status(
                final_status_cfg(cfg, refused), manifest, "error", started_at, f"node failed: {exc}"
            )
        )
    finally:
        try:
            if state_saver is not None:
                state_saver.stop()  # final snapshot (the strategy has stopped by now)
        except BaseException:  # never let the final save skip dispose()
            LOG.exception("Final strategy state save failed")
        for saver in final_savers(startup, context):
            try:
                saver.stop()  # multi engine: one final snapshot per running deployment
            except BaseException:
                LOG.exception("Final strategy state save failed")
        if node is not None:
            try:
                node.dispose()
            except Exception:
                LOG.exception("Error while disposing the node")
                exit_code = exit_code or 1

    if exit_code == 0:
        node_status.write_child_status(
            child_status(
                final_status_cfg(cfg, refused),
                manifest,
                "stopped",
                started_at,
                final_status_cfg(cfg, refused).deployment_notice,
            )
        )
    LOG.info("Node stopped (exit code %d)", exit_code)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
