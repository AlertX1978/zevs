"""
Loading of the platform deployment inside the node process.

Reads the manifest (`manifest.py`), re-checks the module source (SHA-256 is verified by
`manifest.validate_manifest`; here an AST import allowlist is applied on top), executes it with a
guarded `__import__`, and builds the strategy through the module's `create_strategy()` factory.

Standard library only at import time: Nautilus is imported by the executed module, not here.
"""

from __future__ import annotations

import ast
import builtins
import os
import types
from collections.abc import Callable, Mapping
from typing import Any

import kronos_feed

import manifest as manifest_lib

ALLOWED_IMPORT_ROOTS = frozenset(
    {"nautilus_trader", "decimal", "math", "collections", "typing", "__future__"},
)
REMOVED_BUILTINS = (
    "open",
    "eval",
    "exec",
    "compile",
    "input",
    "breakpoint",
    "exit",
    "quit",
    "help",
    "globals",
    "locals",
    "vars",
    "memoryview",
)


# the first compiler version whose strategies take a deployment slot (Patch 3.0)
SLOT_COMPILER_VERSION = 24


class DeploymentError(RuntimeError):
    """
    The deployment cannot be loaded; the node then runs without the platform strategy.
    """


def read_deployment(directory: str) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """
    Read the active manifest. Returns `(manifest, error, file_sha256)`; all None when absent.
    """
    try:
        loaded = manifest_lib.read_manifest(directory)
    except manifest_lib.ManifestError as exc:
        return (
            None,
            f"invalid deployment manifest: {exc}",
            manifest_lib.manifest_fingerprint(directory),
        )
    if loaded is None:
        return None, None, None
    return loaded[0], None, loaded[1]


# The compiler's templates import exactly these names and nothing else.
ALLOWED_IMPORTS: dict[str, frozenset[str]] = {
    "__future__": frozenset({"annotations"}),
    "decimal": frozenset({"Decimal"}),
    # Patch 2.2: the expression helpers of Calculus / calculated variables
    "math": frozenset({"exp", "log", "sqrt"}),
    "nautilus_trader.config": frozenset({"StrategyConfig"}),
    "nautilus_trader.indicators": frozenset(
        {
            "AdaptiveMovingAverage",
            "AroonOscillator",
            "AverageTrueRange",
            "BollingerBands",
            "CommodityChannelIndex",
            "DirectionalMovement",
            "DonchianChannel",
            "DoubleExponentialMovingAverage",
            "EfficiencyRatio",
            "ExponentialMovingAverage",
            "HullMovingAverage",
            "KeltnerChannel",
            "MovingAverageConvergenceDivergence",
            "OnBalanceVolume",
            "RateOfChange",
            "RelativeStrengthIndex",
            "SimpleMovingAverage",
            "Stochastics",
            "Swings",
            "VolumeWeightedAveragePrice",
            "WeightedMovingAverage",
            "WilderMovingAverage",
            "ZScore",
        },
    ),
    "nautilus_trader.model": frozenset(
        {"Bar", "BarType", "InstrumentId", "OrderSide", "PriceType", "StrategyId"},
    ),
    "nautilus_trader.trading": frozenset({"Strategy"}),
}
# Mirrors platform_api.compiler.safety (the node image has no pydantic to import it).
BANNED_NAMES = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "open",
        "__import__",
        "globals",
        "locals",
        "vars",
        "input",
        "breakpoint",
        "getattr",
        "setattr",
        "delattr",
        "memoryview",
        "exit",
        "quit",
    },
)
BANNED_ATTRS = frozenset(
    {
        "__class__",
        "__bases__",
        "__subclasses__",
        "__mro__",
        "__globals__",
        "__builtins__",
        "__code__",
        "__dict__",
        "__import__",
        "__loader__",
        "__spec__",
        "__getattribute__",
    },
)


def check_imports(source: str) -> None:
    """
    Raise `DeploymentError` unless `source` parses, imports exactly the template's names and uses
    no banned name/attribute (defence in depth: the manifest's "compiled" origin and hash are
    self-attested, and this process holds the exchange keys).
    """
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise DeploymentError(f"strategy module has a syntax error: {exc}") from None
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            raise DeploymentError("strategy uses a plain 'import' statement")
        if isinstance(node, ast.ImportFrom):
            allowed = ALLOWED_IMPORTS.get(node.module or "") if not node.level else None
            if allowed is None:
                raise DeploymentError(f"strategy imports forbidden module {node.module!r}")
            for alias in node.names:
                if alias.name not in allowed:
                    raise DeploymentError(
                        f"strategy imports forbidden name {alias.name!r} from {node.module!r}",
                    )
        elif isinstance(node, ast.Name) and node.id in BANNED_NAMES:
            raise DeploymentError(f"strategy uses banned name {node.id!r}")
        elif isinstance(node, ast.Attribute) and node.attr in BANNED_ATTRS:
            raise DeploymentError(f"strategy uses banned attribute {node.attr!r}")


def _guarded_import(
    name: str,
    globals_: dict | None = None,
    locals_: dict | None = None,
    fromlist: tuple = (),
    level: int = 0,
) -> types.ModuleType:
    if level != 0 or name.split(".")[0] not in ALLOWED_IMPORT_ROOTS:
        raise ImportError(f"import of {name!r} is not allowed in platform strategies")
    return builtins.__import__(name, globals_, locals_, fromlist, level)


def load_module(source: str, name: str = "platform_strategy") -> types.ModuleType:
    """
    Execute the (already verified) module source with restricted builtins.
    """
    check_imports(source)
    module = types.ModuleType(name)
    table = dict(vars(builtins))
    for removed in REMOVED_BUILTINS:
        table.pop(removed, None)
    table["__import__"] = _guarded_import
    module.__dict__["__builtins__"] = table
    code = compile(source, f"<{name}>", "exec", dont_inherit=True)
    exec(code, module.__dict__)  # noqa: S102 - hash-verified compiler output, import-guarded
    return module


_TELEMETRY_TRUE = frozenset({"1", "true", "yes", "on", "y", "t"})
_TELEMETRY_FALSE = frozenset({"0", "false", "no", "off", "n", "f"})


def telemetry_enabled(environment: str | None, env: Mapping[str, str] | None = None) -> bool:
    """
    Patch 4.2 + 4.3: whether a strategy publishes its telemetry (`STRATEGY_TELEMETRY`).

    Unset or empty: ON for paper trading (the Demo environment), OFF on testnet and mainnet. `true` /
    `false` (and 1/0, yes/no, on/off) override that for every environment; any other value is
    ignored (the default applies). Only strategies compiled with v25 or later have the code at all;
    older ones ignore the option.
    """
    raw = ((env if env is not None else os.environ).get("STRATEGY_TELEMETRY") or "").strip().lower()
    if raw in _TELEMETRY_TRUE:
        return True
    if raw in _TELEMETRY_FALSE:
        return False
    return environment == "demo"


def strategy_options(
    deployment: Mapping[str, Any], paper_leverage: float | None = None, use_slot: bool = False
) -> dict[str, Any]:
    """
    Options handed to the module's `create_strategy()` (risk limits are enforced in the code too).

    `sizing_leverage` scales "% of equity" sizing (Patch D4). In paper trading it is the paper
    account's leverage (`paper_leverage`, exactly what the simulated account uses); on testnet and
    mainnet it is the deployment's own setting. The platform never changes exchange leverage.

    `use_slot` (the multi engine, Patch 3.0) names the strategy after the deployment's slot
    (`GraphStrategy-<slot>`); the single engine leaves it out and keeps the positional strategy id.
    """
    risk = deployment["risk"]
    leverage = (
        paper_leverage if paper_leverage is not None else deployment.get("sizing_leverage", 1.0)
    )
    return {
        "max_order_notional": risk["max_order_notional"],
        "max_position_qty": risk["max_position_qty"],
        # Patch D80: Bybit's largest market order, only when the manifest has it (older strategy modules ignore it)
        **(
            {"max_market_qty": risk["max_market_qty"]}
            if risk.get("max_market_qty") is not None
            else {}
        ),
        "sizing_leverage": float(leverage),
        "enable_orders": not deployment["dry_run"],
        "close_positions_on_stop": False,
        "request_warmup": True,
        "flatten_only": bool(deployment.get("flatten_only", False)),
        # Patch 4.2 + 4.3: strategy telemetry (compiler v25+; older modules drop the key)
        "telemetry": telemetry_enabled(deployment.get("environment")),
        # Patch 2.1: values of the strategy's input parameters (validated by the manifest AND again
        # by the strategy module itself); only present for strategies that declare inputs
        **({"inputs": dict(deployment["inputs"])} if deployment.get("inputs") else {}),
        **({"slot": deployment["slot"]} if use_slot else {}),
    }


def feed_instrument_problem(strategy: Any, cache: Any) -> str | None:
    """
    Patch D45c: a strategy with other coins (Market bars blocks) needs each of those instruments in the node's
    cache before it starts (it subscribes to their bars). The reason naming the coin, or None. A flatten-only
    start needs no other coin; a module without other coins has none to check.
    """
    ids = getattr(strategy, "_fd_ids", None)
    if not isinstance(ids, dict) or getattr(strategy, "_flatten_only", False):
        return None
    for instrument_id in ids.values():
        if cache.instrument(instrument_id) is None:
            return (
                f"{instrument_id} (other coin of the strategy, Market bars block) is not in the node's "
                "instrument cache (unknown or delisted symbol, or its product type is not loaded)"
            )
    return None


# Patch 3.0: start-up deployments of the multi engine whose guarded `on_start` refused or failed, by
# Nautilus strategy id -> reason; the Controller's first tick removes them and reports the error
START_FAILURES: dict[str, str] = {}


def _mark_refused(strategy: Any, reason: str) -> None:
    """
    Remember on the instance that the start guard refused (or caught a failure of) its start: the strategy
    is inert and nothing may be delivered to it later (Patch D26).
    """
    try:
        strategy._start_refused = reason
    except Exception:
        pass


def guard_on_start(
    cls: Any,
    instrument_id: str,
    require_instrument: bool = True,
    *,
    cache_only: bool = False,
    on_failure: Callable[[str], object] | None = None,
) -> None:
    """
    Patch D19 (single engine): `cache_only=True` applies ONLY the instrument-cache check (no foreign-position
    check, no exception catching: everything else behaves exactly as without a guard), and `on_failure`
    is called with the reason when the check refuses the start (never raises; runs on the event loop).

    Patch 3.0 (multi engine, deployments registered before the node runs). Wrap THIS module's private
    `GraphStrategy.on_start` so that (0) an instrument that is not in the cache (the generated code would call `self.stop()`, which
    fails the whole node's start), (1) a position of the instrument owned by another strategy id
    (a leftover `GraphStrategy-001`, a persisted EXTERNAL one) stops the strategy from starting, and (2)
    an exception in `on_start` cannot fail `Trader.start_components`, which would take the whole node
    and every other deployment down. Both are recorded in `START_FAILURES`. Runs on the event loop.
    """
    original = cls.on_start

    def on_start(self: Any) -> None:
        own = str(self.strategy_id)
        if cache_only:
            from nautilus_trader.model import InstrumentId

            reason = None
            if self.cache.instrument(InstrumentId.from_str(instrument_id)) is None:
                reason = (
                    f"{instrument_id} is not in the node's instrument cache (unknown or delisted "
                    "symbol, or its product type is not loaded)"
                )
            else:
                # Patch D45c: the other coins of a strategy with Market bars blocks are checked the same way
                reason = feed_instrument_problem(self, self.cache)
            if reason is None:
                original(self)
                return
            START_FAILURES[own] = reason
            _mark_refused(self, reason)
            self.log.error(f"Not started: {reason}")
            if on_failure is not None:
                try:
                    on_failure(reason)
                except Exception as exc:
                    self.log.error(f"Reporting the failed start failed: {exc}")
            return
        try:
            from nautilus_trader.model import InstrumentId

            if (
                require_instrument
                and self.cache.instrument(InstrumentId.from_str(instrument_id)) is None
            ):
                # the generated on_start calls self.stop() for an unknown instrument; in the start-up
                # path that moves the strategy to STOPPING and Trader.start_components then fails,
                # taking the node and every other deployment down. Never reach it.
                reason = (
                    f"{instrument_id} is not in the node's instrument cache (unknown or delisted "
                    "symbol, or its product type is not loaded)"
                )
                START_FAILURES[own] = reason
                _mark_refused(self, reason)
                self.log.error(f"Not started: {reason}")
                return
            feed_reason = feed_instrument_problem(self, self.cache)  # Patch D45c
            if feed_reason is not None:
                START_FAILURES[own] = feed_reason
                _mark_refused(self, feed_reason)
                self.log.error(f"Not started: {feed_reason}")
                return
            positions = self.cache.positions_open(
                instrument_id=InstrumentId.from_str(instrument_id)
            )
            foreign = sorted({str(p.strategy_id) for p in positions} - {own})
            if foreign:
                reason = (
                    f"{instrument_id} has an open position owned by {', '.join(foreign)}: close it, "
                    "or flatten it with the deployment/engine that owns it, then deploy again"
                )
                START_FAILURES[own] = reason
                _mark_refused(self, reason)
                self.log.error(f"Not started: {reason}")
                return
            original(self)
        except Exception as exc:
            START_FAILURES[own] = f"strategy failed to start: {exc}"
            _mark_refused(self, START_FAILURES[own])
            self.log.error(f"on_start failed: {exc}")

    cls.on_start = on_start


def create_strategy(
    deployment: Mapping[str, Any],
    paper_leverage: float | None = None,
    use_slot: bool = False,
    start_guard: bool = False,
    require_instrument: bool = True,
    cache_only: bool = False,
    on_start_failure: Callable[[str], object] | None = None,
) -> Any:
    """
    Build the strategy instance of a validated deploy manifest. `start_guard` wraps its `on_start`
    (`cache_only` / `on_start_failure`: see `guard_on_start`; the single engine, Patch D19).
    """
    strategy = deployment["strategy"]
    module = load_module(strategy["module_source"])
    factory = getattr(module, "create_strategy", None)
    if not callable(factory):
        raise DeploymentError("strategy module has no create_strategy()")
    if use_slot and int(getattr(module, "COMPILER_VERSION", 0) or 0) < SLOT_COMPILER_VERSION:
        raise DeploymentError(
            "this strategy module was compiled before compiler v"
            f"{SLOT_COMPILER_VERSION} and cannot be named after a deployment slot: recompile the "
            "strategy as a new version and deploy that"
        )
    if start_guard:
        cls = getattr(module, "GraphStrategy", None)
        if cls is not None:
            guard_on_start(
                cls,
                deployment["instrument_id"],
                require_instrument,
                cache_only=cache_only,
                on_failure=on_start_failure,
            )
    declared = getattr(module, "GRAPH_SHA256", None)
    if strategy.get("graph_sha256") and declared != strategy["graph_sha256"]:
        raise DeploymentError("strategy module does not belong to the recorded graph hash")
    built = factory(
        deployment["instrument_id"],
        deployment["bar_type"],
        strategy_options(deployment, paper_leverage, use_slot),
    )
    # Patch 5.3: a strategy with Kronos forecast blocks (compiler v26+) gets its forecast source. The
    # feed's background thread never touches the strategy; this is the only call that does.
    kronos_feed.attach(built, deployment)
    return built


def describe_status(manifest: Mapping[str, Any] | None, cfg: Any) -> dict[str, Any]:
    """
    Deployment section of the node status (`cfg` is a `settings.Settings`).
    """
    notice = cfg.deployment_notice
    if manifest is None:
        return {"state": "error", "error": notice} if notice else {"state": "none"}
    if manifest.get("action") == "stop":
        return {
            "state": "stopped",
            "id": manifest["deployment_id"],
            "reason": manifest.get("reason", ""),
        }
    strategy = manifest["strategy"]
    status: dict[str, Any] = {
        "state": ("paused_restart" if getattr(cfg, "deployment_paused", False) else "error")
        if notice
        else "loaded",
        "id": manifest["deployment_id"],
        "strategy_id": strategy.get("strategy_id"),
        "strategy_name": strategy.get("name"),
        "strategy_version": strategy.get("version"),
        "code_sha256": strategy.get("module_sha256"),
        "environment": manifest["environment"],
        "instrument_id": manifest["instrument_id"],
        "places_orders": bool(strategy.get("places_orders")),
        "dry_run": bool(manifest.get("dry_run")),
        "orders_enabled": bool(cfg.orders_enabled),
        "flatten_only": bool(manifest.get("flatten_only", False)),
        "error": notice,
    }
    return status
