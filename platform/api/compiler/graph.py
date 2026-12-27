"""
Graph model, validation and normalisation.

`analyze()` never raises on user input: it returns the parsed graph (when the structure is
valid enough to continue) plus a list of `Issue`s, each mapped to a node/port/edge ID so the
frontend can highlight the culprit. Severity `error` blocks compilation, `warning` does not.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..supplementary import FEED_HISTORY_MARGIN, MAX_FEED_HISTORY_BARS
from . import (
    conditions_pack,
    direction_pack,
    execution_pack,
    expr,
    indicators_pack,
    kronos,
    timeframes,
    variables,
    volume_profile,
)
from .registry import (
    INSTRUMENT_ID_RE,
    LOG_MESSAGE_RE,
    NODE_ID_RE,
    NODE_SPECS,
    RANGE_PRICE,
    SCHEMA_VERSION,
    NodeSpec,
    ParamSpec,
    bar_type_for,
    interval_seconds,
    is_second_interval,
)

MAX_NODES = 200
MAX_EDGES = 600


class Pos(BaseModel):
    """
    Canvas position (UI only; never part of the graph hash).
    """

    model_config = ConfigDict(extra="forbid")
    x: float = 0.0
    y: float = 0.0


class GraphNode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    type: str
    params: dict[str, Any] = Field(default_factory=dict)
    label: str | None = Field(default=None, max_length=80)
    position: Pos | None = None


class GraphEdge(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = None
    source: str
    source_port: str
    target: str
    target_port: str


class Graph(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: int = SCHEMA_VERSION
    name: str = Field(default="Untitled strategy", max_length=120)
    nodes: list[GraphNode] = Field(default_factory=list, max_length=MAX_NODES)
    edges: list[GraphEdge] = Field(default_factory=list, max_length=MAX_EDGES)


@dataclass(frozen=True)
class Issue:
    """
    One validation finding.
    """

    severity: str  # error | warning
    code: str
    message: str
    node_id: str | None = None
    port: str | None = None
    edge_id: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "code": self.code,
            "message": self.message,
            "node_id": self.node_id,
            "port": self.port,
            "edge_id": self.edge_id,
        }


@dataclass
class Analysis:
    """
    Result of `analyze()`.
    """

    graph: Graph | None
    issues: list[Issue] = field(default_factory=list)
    params: dict[str, dict[str, Any]] = field(default_factory=dict)  # node id -> clean params
    order: list[str] = field(default_factory=list)  # topological order of node ids
    info: dict[str, Any] = field(default_factory=dict)
    used: set[str] = field(default_factory=set)  # nodes that feed an action (others are ignored)
    # Patch D5: condition nodes comparing a bounded/price series with a Constant (see
    # `_scale_comparisons`); empty when the graph has errors.
    comparisons: list[ScaleComparison] = field(default_factory=list)
    # Patch 2.1/2.2 (see variables.py): `$name` parameters and expressions, resolved
    refs: dict[tuple[str, str], str] = field(default_factory=dict)  # (node, param) -> variable
    variables: dict[str, variables.Var] = field(default_factory=dict)  # name -> definition
    exprs: dict[str, expr.Parsed] = field(default_factory=dict)  # node id -> parsed expression
    getters: dict[str, str] = field(default_factory=dict)  # get_variable node -> variable name
    implicit: list[tuple[str, str]] = field(default_factory=list)  # (variable node, consumer node)
    # Patch D45: the USED Market bars blocks (supplementary coins), numbered from 1 by node id
    feeds: list[timeframes.Feed] = field(default_factory=list)

    def num(self, nid: str, name: str, bound: str = "default") -> Any:
        """
        The number of a parameter. A `$name` reference resolves to its constant value or to an
        input variable's default (`bound="max"`: the largest value the input allows, which is what
        warm-up estimates need); a dynamic (calculated / state) reference stays a `$name` string.
        """
        value = self.params[nid][name]
        ref = self.refs.get((nid, name))
        if ref is None:
            return value
        var = self.variables[ref]
        if var.kind == "constant":
            return var.value
        if var.kind == "input":
            return var.eff_hi if bound == "max" else var.value
        return value

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def ok(self) -> bool:
        return self.graph is not None and not self.errors


@dataclass(frozen=True)
class ScaleComparison:
    """
    A condition node comparing a series of known scale with a Constant, normalised to
    "<series> <op> <constant>" (op: gt | lt | cross_above | cross_below) whatever the port order.
    """

    node_id: str  # the condition node
    op: str
    constant: float
    kind: dict[str, Any]  # resolved range descriptor of the series (registry RANGE_*)
    label: str  # e.g. "RSI" or "EMA"
    const_port: str  # input port of the condition driven by the Constant
    edge_id: str | None  # the edge from the Constant


def _err(code: str, message: str, **kw: Any) -> Issue:
    return Issue("error", code, message, **kw)


def _warn(code: str, message: str, **kw: Any) -> Issue:
    return Issue("warning", code, message, **kw)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _clean_param(node: GraphNode, spec: ParamSpec, value: Any) -> tuple[Any, Issue | None]:
    """
    Validate and normalise one parameter value; returns `(clean_value, issue)`. A number too large
    for a float (hundreds of digits) raises `OverflowError` inside the conversion and becomes an
    ordinary `bad_param` issue. Only that is caught: a `ValueError` or `TypeError` would be a bug in
    the validation itself, so it propagates instead of being reported as bad user input.
    """
    try:
        return _clean_param_value(node, spec, value)
    except OverflowError:
        return None, _err(
            "bad_param", f"{node.type}.{spec.name}: number out of range", node_id=node.id
        )


def _clean_param_value(node: GraphNode, spec: ParamSpec, value: Any) -> tuple[Any, Issue | None]:

    def bad(msg: str) -> tuple[Any, Issue | None]:
        return None, _err("bad_param", f"{node.type}.{spec.name}: {msg}", node_id=node.id)

    t = spec.type
    if spec.ref and t in ("int", "float") and isinstance(value, str):
        if not expr.REF_RE.fullmatch(value):
            return bad("a number, or a variable written $name")
        return value, None
    if t == "int":
        if isinstance(value, float) and math.isfinite(value) and value.is_integer():
            value = int(value)
        if not _is_int(value):
            return bad("must be an integer")
    elif t == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return bad("must be a number")
        if not math.isfinite(float(value)):
            return bad("must be finite")
        value = float(value)
    elif t == "bool":
        if not isinstance(value, bool):
            return bad("must be true or false")
        return value, None
    elif t == "enum":
        if (
            node.type == timeframes.FEED_TYPE
            and isinstance(value, str)
            and spec.name.startswith("interval")
            and is_second_interval(value)
        ):  # Patch D45
            return bad(
                f"{value} is not available on a Market bars block in this version (no second-based "
                "timeframes on another coin): use 1-MINUTE or longer"
            )
        if not isinstance(value, str) or value not in spec.choices:
            return bad(f"must be one of {', '.join(c or '""' for c in spec.choices)}")
        return value, None
    elif t == "instrument":
        if not isinstance(value, str) or not INSTRUMENT_ID_RE.fullmatch(value):
            return bad("must look like BTCUSDT-LINEAR.BYBIT (SPOT, LINEAR or INVERSE)")
        return value, None
    elif t == "text":
        if not isinstance(value, str) or not LOG_MESSAGE_RE.fullmatch(value):
            return bad("up to 80 characters of letters, digits, spaces and _.,:;()+=/-")
        return value, None
    elif t == "ident":
        if not isinstance(value, str) or not expr.VARIABLE_NAME_RE.fullmatch(value):
            return bad("letters, digits and _ only, starting with a letter or _ (max 32)")
        if node.type == "variable" and value in expr.RESERVED_VARIABLE_NAMES:
            return bad(f"{value!r} is reserved (built-in value or function name)")
        return value, None
    elif t == "expr":
        try:
            expr.parse(value, inputs=expr.INPUT_NAMES if node.type == "calculus" else ())
        except expr.ExprError as exc:
            return None, _err(
                "bad_expr", f"{node.type}.{spec.name}: {exc}", node_id=node.id, port=spec.name
            )
        return value, None
    else:  # pragma: no cover - registry bug
        return bad(f"unknown parameter type {t}")

    if spec.min is not None and value < spec.min:
        return bad(f"must be >= {spec.min:g}")
    if spec.max is not None and value > spec.max:
        return bad(f"must be <= {spec.max:g}")
    return value, None


def _clean_params(node: GraphNode, spec: NodeSpec) -> tuple[dict[str, Any], list[Issue]]:
    issues: list[Issue] = []
    clean: dict[str, Any] = {}
    known = {p.name for p in spec.params}
    for key, raw in node.params.items():
        if key == "model" and node.type == kronos.NODE_TYPE:
            if kronos.refused_value(raw):
                issues.append(
                    _err(kronos.MODEL_REFUSED_CODE, kronos.MODEL_REFUSED, node_id=node.id, port=key)
                )
        elif key not in known:
            issues.append(
                _err("unknown_param", f"{node.type}: unknown parameter {key!r}", node_id=node.id),
            )
    current = {p.name: node.params.get(p.name, p.when_absent()) for p in spec.params}
    for p in spec.params:
        if p.show_if and not p.active(current):
            clean[p.name] = p.default  # not applicable for this kind: ignored and normalised
            continue
        raw = node.params.get(p.name, p.when_absent())
        value, issue = _clean_param(node, p, raw)
        if issue is not None:
            issues.append(issue)
        else:
            clean[p.name] = value
    return clean, issues


def _semantic_param_checks(node: GraphNode, params: dict[str, Any]) -> list[Issue]:
    issues: list[Issue] = []
    fast, slow = params.get("fast_period", 0), params.get("slow_period", 1)
    if node.type == "macd" and _is_num(fast) and _is_num(slow) and fast >= slow:
        issues.append(
            _err("bad_param", "macd: fast_period must be < slow_period", node_id=node.id),
        )
    if node.type == "armed_trailing_exit":
        issues.extend(_trail_tier_issues(node, params))
    if node.type == "bars":  # Patch 2.4d-1
        for code, message, param in timeframes.validate(params):
            issues.append(_err(code, message, node_id=node.id, port=param))
    if node.type == timeframes.FEED_TYPE:  # Patch D45: the same timeframe rules, no trigger
        for code, message, param in timeframes.validate(params, "market_bars"):
            issues.append(_err(code, message, node_id=node.id, port=param))
    for message in indicators_pack.semantic_issues(node.type, params):  # Patch 2.4a
        issues.append(_err("bad_param", message, node_id=node.id))
    for message in conditions_pack.semantic_issues(node.type, params):  # Patch 2.4b
        issues.append(_err("bad_param", message, node_id=node.id))
    for message in execution_pack.semantic_issues(node.type, params):  # Patch 2.4c-1
        issues.append(_err("bad_param", message, node_id=node.id))
    for message in kronos.semantic_issues(node.type, params):  # Patch 5.3
        issues.append(_err("bad_param", message, node_id=node.id))
    return issues


_TRAIL_DISTANCE = {"percent": "trail_percent", "absolute": "trail_absolute", "atr": "atr_mult"}
_TRAIL_UNIT = {"percent": "%", "absolute": "price units", "atr": "x ATR"}
# Patch 2.3b: the parameters of the `profit_steps` trail distance
PROFIT_STEPS_PARAMS = (
    "ps_start_profit",
    "ps_start_distance",
    "ps_profit_step",
    "ps_distance_step",
    "ps_max_distance",
    "ps_min_distance",
)
TRAIL_PARAMS = (
    "trail_percent",
    "trail_absolute",
    "atr_mult",
    "tighten_1_profit",
    "tighten_1_trail",
    "tighten_2_profit",
    "tighten_2_trail",
    *PROFIT_STEPS_PARAMS,
)


def _profit_steps_issues(node: GraphNode, params: dict[str, Any]) -> list[Issue]:
    """
    Patch 2.3b: the 'profit_steps' trail distance (percent units). `params` holds numbers; anything
    that is not a number yet (an unresolved `$name`) is skipped.
    """
    issues: list[Issue] = []

    def bad(message: str, port: str) -> None:
        issues.append(
            _err("bad_param", f"armed_trailing_exit: {message}", node_id=node.id, port=port)
        )

    start_profit = params.get("ps_start_profit")
    start = params.get("ps_start_distance")
    step = params.get("ps_profit_step")
    dstep = params.get("ps_distance_step")
    hi = params.get("ps_max_distance")
    lo = params.get("ps_min_distance")
    if _is_num(start_profit) and start_profit < 0:
        bad("ps_start_profit must be >= 0", "ps_start_profit")
    if _is_num(step) and step <= 0:
        bad("ps_profit_step must be > 0", "ps_profit_step")
    if _is_num(start) and start <= 0:
        bad("ps_start_distance must be > 0", "ps_start_distance")
    if _is_num(lo) and lo <= 0:
        bad("ps_min_distance must be > 0", "ps_min_distance")
    if _is_num(lo) and _is_num(hi) and lo > hi:
        bad(
            f"ps_min_distance ({lo:g} %) must not be above ps_max_distance ({hi:g} %)",
            "ps_min_distance",
        )
    if _is_num(start) and _is_num(dstep):
        if dstep >= 0 and _is_num(hi) and hi < start:
            bad(
                f"ps_max_distance ({hi:g} %) must be at least the start distance ({start:g} %) "
                "when the distance step is not negative",
                "ps_max_distance",
            )
        if dstep <= 0 and _is_num(lo) and lo > start:
            bad(
                f"ps_min_distance ({lo:g} %) must be at most the start distance ({start:g} %) "
                "when the distance step is not positive",
                "ps_min_distance",
            )
    return issues


def _trail_tier_issues(node: GraphNode, params: dict[str, Any]) -> list[Issue]:
    """
    Patch 2.3: the tightening steps of an Armed Trailing Exit must really narrow the distance, and
    step 2 must lie above step 1. `params` holds numbers (a `$name` is resolved by the caller;
    anything not a number is skipped here).
    """
    kind = params.get("trail_kind")
    base = params.get(_TRAIL_DISTANCE.get(kind, ""))
    unit = _TRAIL_UNIT.get(kind, "")
    steps: list[tuple[int, float, float]] = []
    issues: list[Issue] = []

    def bad(message: str, port: str) -> None:
        issues.append(
            _err("bad_param", f"armed_trailing_exit: {message}", node_id=node.id, port=port)
        )

    if kind == "profit_steps":
        issues.extend(_profit_steps_issues(node, params))
        for n in (1, 2):
            at = params.get(f"tighten_{n}_profit")
            if _is_num(at) and at > 0:
                bad(
                    "the 'profit_steps' distance cannot be combined with the tightening steps: "
                    f"set tighten_{n}_profit to 0 (the steps already widen or narrow the "
                    "distance)",
                    f"tighten_{n}_profit",
                )
        return issues
    for n in (1, 2):
        at, to = params.get(f"tighten_{n}_profit"), params.get(f"tighten_{n}_trail")
        if not (_is_num(at) and _is_num(to)) or at <= 0:
            continue  # off, or not a number yet
        if to <= 0:
            bad(
                f"tighten_{n}_trail must be > 0 when tighten_{n}_profit is set",
                f"tighten_{n}_trail",
            )
        elif _is_num(base) and to >= base:
            bad(
                f"tighten_{n}_trail ({to:g} {unit}) must be narrower than the trail distance "
                f"({base:g} {unit})",
                f"tighten_{n}_trail",
            )
        else:
            steps.append((n, at, to))
    if len(steps) == 2:
        (_, at1, to1), (_, at2, to2) = steps
        if at2 <= at1:
            bad("tighten_2_profit must be above tighten_1_profit", "tighten_2_profit")
        if to2 >= to1:
            bad("tighten_2_trail must be narrower than tighten_1_trail", "tighten_2_trail")
    return issues


def _trailing_issues(
    node: GraphNode,
    result: Analysis,
    driven: dict[tuple[str, str], str],
    has_stop_loss: bool,
) -> list[Issue]:
    """
    Patch 2.3: checks of an Armed Trailing Exit that need the wiring or resolved `$name`s.
    """
    params = result.params[node.id]
    issues: list[Issue] = []
    kind = params.get("arm_kind")
    wired = (node.id, "arm") in driven
    if kind == "condition" and not wired:
        issues.append(
            _err(
                "missing_input",
                "armed_trailing_exit: arming on a condition needs a signal connected to 'Arm when'",
                node_id=node.id,
                port="arm",
            )
        )
    elif kind != "condition" and wired:
        issues.append(
            _warn(
                "unused_input",
                "armed_trailing_exit: 'Arm when' is connected but the arming kind is "
                f"{kind}, so the signal is ignored",
                node_id=node.id,
                port="arm",
            )
        )
    if kind == "variable" and not isinstance(params.get("arm_variable"), str):
        issues.append(
            _err(
                "bad_param",
                "armed_trailing_exit.arm_variable: write the variable as $name",
                node_id=node.id,
                port="arm_variable",
            )
        )
    if any(
        (node.id, k) in result.refs for k in TRAIL_PARAMS
    ):  # literal values were checked already
        resolved = {k: (result.num(node.id, k) if k in params else None) for k in TRAIL_PARAMS}
        issues.extend(_trail_tier_issues(node, {"trail_kind": params["trail_kind"], **resolved}))
    pct = result.num(node.id, "exit_percent")
    if _is_num(pct) and pct < 100.0 and not has_stop_loss:
        issues.append(
            _warn(
                "partial_trail_unprotected",
                f"armed_trailing_exit closes only {pct:g} % at the trail and then never arms "
                "again for that position: add a Stop loss % so the rest is protected",
                node_id=node.id,
                port="exit_percent",
            )
        )
    return issues


def _topological_order(
    ids: list[str],
    edges: list[tuple[str, str]],
) -> tuple[list[str], list[str]]:
    """
    Deterministic Kahn ordering. Returns `(order, nodes_left_in_cycles)`.
    """
    indeg: dict[str, int] = dict.fromkeys(ids, 0)
    out: dict[str, list[str]] = defaultdict(list)
    for src, dst in set(edges):
        out[src].append(dst)
        indeg[dst] += 1
    ready = sorted(i for i, d in indeg.items() if d == 0)
    order: list[str] = []
    while ready:
        current = ready.pop(0)
        order.append(current)
        for nxt in sorted(out[current]):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
        ready.sort()
    return order, sorted(i for i in ids if i not in set(order))


def _schema_issues(exc: ValidationError, raw: Any) -> list[Issue]:
    issues: list[Issue] = []
    for err in exc.errors():
        loc = err.get("loc", ())
        node_id = None
        if len(loc) >= 2 and loc[0] == "nodes" and isinstance(loc[1], int):
            try:
                node_id = str(raw["nodes"][loc[1]].get("id"))
            except (KeyError, IndexError, TypeError, AttributeError):
                node_id = None
        path = ".".join(str(p) for p in loc)
        issues.append(_err("schema", f"{path}: {err.get('msg')}", node_id=node_id))
    return issues


def analyze(raw: Any) -> Analysis:
    """
    Validate a raw graph document (dict) and return the analysis.
    """
    if not isinstance(raw, dict):
        return Analysis(None, [_err("schema", "graph must be a JSON object")])
    try:
        graph = Graph.model_validate(raw)
    except ValidationError as exc:
        return Analysis(None, _schema_issues(exc, raw))

    result = Analysis(graph)
    issues = result.issues

    if graph.schema_version != SCHEMA_VERSION:
        issues.append(_err("schema_version", f"schema_version must be {SCHEMA_VERSION}"))

    nodes: dict[str, GraphNode] = {}
    for node in graph.nodes:
        if not NODE_ID_RE.fullmatch(node.id):
            issues.append(
                _err(
                    "bad_id",
                    "node id must start with a letter and contain only letters, digits, - and _",
                    node_id=node.id,
                ),
            )
            continue
        if node.id in nodes:
            issues.append(_err("duplicate_id", f"duplicate node id {node.id!r}", node_id=node.id))
            continue
        if node.type not in NODE_SPECS:
            issues.append(_err("unknown_type", f"unknown node type {node.type!r}", node_id=node.id))
            continue
        nodes[node.id] = node

    # Parameters
    for node in nodes.values():
        spec = NODE_SPECS[node.type]
        clean, param_issues = _clean_params(node, spec)
        issues.extend(param_issues)
        result.params[node.id] = clean
        if not param_issues:
            issues.extend(_semantic_param_checks(node, clean))
        if (
            node.type == "position_size"
            and not param_issues
            and clean.get("mode") == "percent_equity"
            and _is_num(clean.get("percent", 0))
            and clean.get("percent", 0) <= 0
        ):
            issues.append(_err("bad_param", "percent must be > 0", node_id=node.id))

    # Edges: endpoints, ports, types, single driver per input
    driven: dict[tuple[str, str], str] = {}
    valid_edges: list[GraphEdge] = []
    valid_edge_ids: list[str] = []  # parallel to valid_edges (explicit id or "edge#<index>")
    seen_edge_ids: set[str] = set()
    for idx, edge in enumerate(graph.edges):
        edge_id = edge.id or f"edge#{idx}"
        if edge.id is not None:
            if edge.id in seen_edge_ids:
                issues.append(
                    _err("duplicate_id", f"duplicate edge id {edge.id!r}", edge_id=edge_id)
                )
                continue
            seen_edge_ids.add(edge.id)
        src, dst = nodes.get(edge.source), nodes.get(edge.target)
        if src is None or dst is None:
            missing = edge.source if src is None else edge.target
            issues.append(
                _err("dangling_edge", f"edge references unknown node {missing!r}", edge_id=edge_id),
            )
            continue
        out_port = NODE_SPECS[src.type].output(edge.source_port)
        in_port = NODE_SPECS[dst.type].input(edge.target_port)
        if out_port is None:
            issues.append(
                _err(
                    "unknown_port",
                    f"{src.type} has no output port {edge.source_port!r}",
                    node_id=src.id,
                    port=edge.source_port,
                    edge_id=edge_id,
                ),
            )
            continue
        if src.type in ("bars", timeframes.FEED_TYPE) and not _slot_configured(
            result.params.get(src.id), out_port.name
        ):
            issues.append(  # Patch 2.4d-1: only the configured timeframes have a usable port
                _err(
                    "unconfigured_port",
                    f"{src.type} output {out_port.name!r} has no timeframe: set "
                    f"{timeframes.SLOT_PARAMS[timeframes.SLOT_PORTS.index(out_port.name)]} first",
                    node_id=src.id,
                    port=out_port.name,
                    edge_id=edge_id,
                ),
            )
            continue
        if in_port is None:
            issues.append(
                _err(
                    "unknown_port",
                    f"{dst.type} has no input port {edge.target_port!r}",
                    node_id=dst.id,
                    port=edge.target_port,
                    edge_id=edge_id,
                ),
            )
            continue
        if out_port.type != in_port.type:
            issues.append(
                _err(
                    "type_mismatch",
                    f"cannot connect {out_port.type} ({src.id}.{out_port.name}) to "
                    f"{in_port.type} ({dst.id}.{in_port.name})",
                    node_id=dst.id,
                    port=in_port.name,
                    edge_id=edge_id,
                ),
            )
            continue
        key = (dst.id, in_port.name)
        if key in driven:
            issues.append(
                _err(
                    "multiple_drivers",
                    direction_pack.input_message("multiple", dst.type, dst.id, in_port.name)
                    or f"input {dst.id}.{in_port.name} already has a connection",
                    node_id=dst.id,
                    port=in_port.name,
                    edge_id=edge_id,
                ),
            )
            continue
        driven[key] = src.id
        valid_edges.append(edge)
        valid_edge_ids.append(edge_id)

    # Required inputs
    for node in nodes.values():
        for port in NODE_SPECS[node.type].inputs:
            if port.required and (node.id, port.name) not in driven:
                issues.append(
                    _err(
                        "missing_input",
                        direction_pack.input_message("missing", node.type, node.id, port.name)
                        or f"{node.type} input {port.name!r} is not connected",
                        node_id=node.id,
                        port=port.name,
                    ),
                )

    # Variables, Calculus and `$name` references (Patch 2.1/2.2)
    var_res = variables.resolve(
        nodes, result.params, driven, list(zip(valid_edges, valid_edge_ids, strict=True))
    )
    issues.extend(var_res.issues)
    result.variables, result.refs = var_res.variables, var_res.refs
    result.exprs, result.getters, result.implicit = var_res.exprs, var_res.getters, var_res.implicit
    for node in nodes.values():
        if node.type == "macd" and any((node.id, k) in var_res.refs for k in _MACD_PERIODS):
            fast, slow = (result.num(node.id, k) for k in ("fast_period", "slow_period"))
            if _is_num(fast) and _is_num(slow) and fast >= slow:
                issues.append(
                    _err("bad_param", "macd: fast_period must be < slow_period", node_id=node.id)
                )
        if node.type == "ama" and any(  # Patch 2.4a
            (node.id, k) in var_res.refs for k in ("fast_period", "slow_period")
        ):
            nums = {k: result.num(node.id, k) for k in ("fast_period", "slow_period")}
            for message in indicators_pack.semantic_issues("ama", nums):
                issues.append(_err("bad_param", message, node_id=node.id))
        if node.type in ("between", "outside") and any(  # Patch 2.4b
            (node.id, k) in var_res.refs for k in ("low", "high")
        ):
            nums = {k: result.num(node.id, k) for k in ("low", "high")}
            for message in conditions_pack.semantic_issues(node.type, nums):
                issues.append(_err("bad_param", message, node_id=node.id))
    has_stop_loss = any(n.type == "stop_loss" for n in nodes.values())
    issues.extend(_execution_issues(nodes, result, driven, has_stop_loss))  # Patch 2.4c-1
    for node in nodes.values():
        if node.type == "armed_trailing_exit" and not any(
            i.severity == "error" and i.node_id == node.id and i.code == "bad_param" for i in issues
        ):
            issues.extend(
                i for i in _trailing_issues(node, result, driven, has_stop_loss) if i not in issues
            )

    issues.extend(  # Patch 2.5: Volume Profile POC rules
        Issue(*t)
        for t in volume_profile.structure_issues(
            {nid: (n.type, result.params[nid]) for nid, n in nodes.items()},
            [(e.source, e.source_port) for e in valid_edges],
        )
    )

    issues.extend(  # Patch 2.6: every branch runs Direction -> Filter ... -> Enter
        Issue(*t)
        for t in direction_pack.structure_issues(
            {nid: n.type for nid, n in nodes.items()},
            [
                (e.source, e.source_port, e.target, e.target_port, eid)
                for e, eid in zip(valid_edges, valid_edge_ids, strict=True)
            ],
        )
    )

    # Cycles
    order, cyclic = _topological_order(
        sorted(nodes),
        [(e.source, e.target) for e in valid_edges] + var_res.implicit,
    )
    if cyclic:
        issues.append(
            _err(
                "cycle",
                f"graph contains a cycle through: {', '.join(cyclic)}",
                node_id=cyclic[0],
            ),
        )
    result.order = order if not cyclic else []

    # Structure: exactly one source, at least one action, singleton risk nodes
    by_type: dict[str, list[str]] = defaultdict(list)
    for node in nodes.values():
        by_type[node.type].append(node.id)
    sources = by_type.get("bars", [])
    if not sources:
        issues.append(_err("no_source", "the graph needs exactly one 'bars' source node"))
    elif len(sources) > 1:
        for sid in sources[1:]:
            issues.append(
                _err("multiple_sources", "only one 'bars' source node is allowed", node_id=sid),
            )
    action_ids = [n.id for n in nodes.values() if NODE_SPECS[n.type].category == "action"]
    if not action_ids:
        issues.append(_err("no_action", "the graph needs at least one action node"))
    for node in nodes.values():
        spec = NODE_SPECS[node.type]
        if spec.singleton and len(by_type[node.type]) > 1 and by_type[node.type][0] != node.id:
            issues.append(
                _err(
                    "duplicate_singleton",
                    f"only one '{node.type}' node is allowed",
                    node_id=node.id,
                ),
            )

    # Unused nodes (warnings) and warm-up estimate
    consumers: dict[str, set[str]] = defaultdict(set)
    for e in valid_edges:
        consumers[e.source].add(e.target)
    used: set[str] = set(action_ids)
    stack = list(action_ids)
    producers: dict[str, set[str]] = defaultdict(set)
    for e in valid_edges:
        producers[e.target].add(e.source)
    for src_id, dst_id in var_res.implicit:
        producers[dst_id].add(src_id)
    for node in nodes.values():  # a variable read by a risk guard is used although the guard is not
        spec = NODE_SPECS[node.type]
        if spec.category == "risk" and not spec.outputs:
            for p in producers[node.id]:
                if p not in used:
                    used.add(p)
                    stack.append(p)
    while stack:
        cur = stack.pop()
        for p in producers[cur]:
            if p not in used:
                used.add(p)
                stack.append(p)
    result.used = used
    issues.extend(_feed_issues(nodes, result))  # Patch D45
    result.feeds = timeframes.feeds_of(result)
    for node in nodes.values():
        spec = NODE_SPECS[node.type]
        if node.id not in used and not (spec.category == "risk" and not spec.outputs):
            issues.append(
                _warn(
                    "unused_node",
                    f"{node.type} node does not feed any action and is ignored",
                    node_id=node.id,
                ),
            )

    if result.order and not [i for i in issues if i.severity == "error"]:
        result.info = _build_info(nodes, result, valid_edges, driven)
        used_order = [nid for nid in result.order if nid in used]
        kr_rows = [  # Patch 5.3: the Kronos blocks (index = position in the generated module)
            kronos.info_row(
                nid, i, result.params[nid], _kronos_series(nodes, result, valid_edges, nid)
            )
            for i, nid in enumerate(used_order)
            if nodes[nid].type == kronos.NODE_TYPE
        ]
        if kr_rows:
            result.info["kronos"] = kr_rows
        needs = _needs_node(nodes, result, valid_edges, kr_rows)
        if needs:
            result.info["needs_node"] = needs
        issues.extend(_mtf_issues(nodes, result, valid_edges))
        used_vp = {  # Patch 2.5: Volume Profile POC flags / warnings (only blocks that feed an action)
            nid: (n.type, result.params[nid])
            for nid, n in nodes.items()
            if nid in used and n.type == volume_profile.NODE_TYPE
        }
        result.info.update(volume_profile.info_flags(used_vp))
        issues.extend(
            Issue(*t)
            for t in volume_profile.warnings(
                used_vp,
                _vp_candle_seconds(nodes, result, valid_edges, used_vp),
                result.info["second_bars"],
                frozenset(
                    e.source for e in valid_edges if e.source_port in volume_profile.PREV_PORTS
                ),
            )
        )
        declared = variables.input_list(var_res, used)
        if declared:
            result.info["inputs"] = declared
        result.comparisons = _scale_comparisons(nodes, result, valid_edges, valid_edge_ids)
        for comp in result.comparisons:
            issues.extend(_scale_issues(comp))
    return result


def _execution_issues(
    nodes: dict[str, GraphNode],
    result: Analysis,
    driven: dict[tuple[str, str], str],
    has_stop_loss: bool,
) -> list[Issue]:
    """
    Patch 2.4c-1: rules of the execution & risk blocks that need the wiring or resolved `$name`s.
    """
    issues: list[Issue] = []
    stop_loss = next((n for n in nodes.values() if n.type == "stop_loss"), None)
    stop_pct = None
    if stop_loss is not None and "percent" in result.params[stop_loss.id]:
        stop_pct = result.num(stop_loss.id, "percent")
    for node in nodes.values():
        params = result.params[node.id]
        if node.type == execution_pack.RISK_SIZE:
            if any(i.severity == "error" and i.node_id == node.id for i in result.issues):
                continue
            own = result.num(node.id, "stop_pct") if "stop_pct" in params else None
            for severity, code, message, port in execution_pack.wiring_issues(
                node.id,
                {"stop_pct": own},
                (node.id, "stop_pct") in driven,
                stop_pct,
                has_stop_loss,
            ):
                issues.append(Issue(severity, code, message, node_id=node.id, port=port))
        elif node.type in execution_pack.REST_TYPES:  # Patch 2.4c-2
            if any(i.severity == "error" and i.node_id == node.id for i in result.issues):
                continue
            level_port = "price" if node.type == execution_pack.LIMIT_ENTRY else "level"
            own = {
                "offset_pct": result.num(node.id, "offset_pct"),
                "post_only": params.get("post_only"),
            }
            for severity, code, message, port in execution_pack.rest_wiring_issues(
                node.id, node.type, own, (node.id, level_port) in driven
            ):
                issues.append(Issue(severity, code, message, node_id=node.id, port=port))
        elif node.type == execution_pack.BREAK_EVEN:
            if any(i.severity == "error" and i.node_id == node.id for i in result.issues):
                continue
            nums = {k: result.num(node.id, k) for k in ("trigger_pct", "offset_pct")}
            if any((node.id, k) in result.refs for k in nums):  # literals were checked already
                for message in execution_pack.semantic_issues(node.type, nums):
                    issues.append(_err("bad_param", message, node_id=node.id))
            take_profit = next((n for n in nodes.values() if n.type == "take_profit"), None)
            if take_profit is not None and _is_num(nums["trigger_pct"]):
                target = (
                    result.num(take_profit.id, "percent")
                    if "percent" in result.params[take_profit.id]
                    else None
                )
                if _is_num(target) and target <= nums["trigger_pct"]:
                    issues.append(
                        _warn(
                            "be_never_arms",
                            f"break_even_stop: the take profit ({target:g} %) is not above the "
                            f"trigger ({nums['trigger_pct']:g} %), so the position is closed at "
                            "the target before the stop can arm",
                            node_id=node.id,
                            port="trigger_pct",
                        )
                    )
    return issues


_MACD_PERIODS = ("fast_period", "slow_period")

MTF_WARMUP_ERROR_BARS = 100_000  # base bars of history; beyond this a start-up is impractical
MTF_WARMUP_WARN_BARS = 5_000
MTF_SECONDS_WARMUP_WARN_S = 3_600  # second-candle base: live warm-up time
MTF_SECONDS_WARMUP_ERROR_S = 24 * 3_600


NODE_FEATURE_TIMEFRAMES = "timeframe_blocks"  # Patch D44: what a node image must publish to run it


NODE_FEATURE_EXTRA_FEEDS = "extra_feeds"  # Patch D45: the node must handle supplementary coins


def _bar_slot(
    nodes: dict[str, GraphNode],
    edges: list[GraphEdge],
    nid: str,
    result: Analysis | None = None,
) -> int:
    """
    The clock of the Bars port the `bar` input of `nid` is wired to: the slot (1-4) of the main Bars block,
    or (Patch D45, `result` given) the clock 10 x feed + slot of a Market bars block. 1 when it is not
    wired to a source.
    """
    feed_of = {f.node_id: f for f in result.feeds} if result is not None else {}
    for e in edges:
        if e.target == nid and e.target_port == "bar":
            if nodes[e.source].type == "bars":
                return timeframes.port_slot(e.source_port) or 1
            if nodes[e.source].type == timeframes.FEED_TYPE and e.source in feed_of:
                return feed_of[e.source].clock(timeframes.port_slot(e.source_port) or 1)
    return 1


def _main_bars_id(nodes: dict[str, GraphNode]) -> str:
    return next(n.id for n in nodes.values() if n.type == "bars")


def _feed_issues(nodes: dict[str, GraphNode], result: Analysis) -> list[Issue]:
    """
    Patch D45: the rules of the USED Market bars blocks (an unused one costs nothing and is only a
    warning): at most `MAX_FEEDS`, each a coin other than the traded one and than the other feeds, of the
    same product type as the traded coin. (Timeframe rules and the no-seconds rule are parameter checks.)
    """
    issues: list[Issue] = []
    ids = sorted(
        n.id for n in nodes.values() if n.type == timeframes.FEED_TYPE and n.id in result.used
    )
    main = next((n for n in nodes.values() if n.type == "bars"), None)
    main_coin = result.params[main.id].get("instrument_id") if main is not None else None
    main_product = str(main_coin).split("-")[-1].split(".")[0] if main_coin else None
    seen: dict[str, str] = {}
    for k, nid in enumerate(ids):
        coin = result.params[nid].get("instrument_id")
        if not isinstance(coin, str):
            continue
        if k >= timeframes.MAX_FEEDS:
            issues.append(
                _err(
                    "too_many_feeds",
                    f"at most {timeframes.MAX_FEEDS} Market bars blocks can be used (this is the "
                    f"{k + 1}th): remove one, or leave it unconnected",
                    node_id=nid,
                )
            )
            continue
        if coin == main_coin:
            issues.append(
                _err(
                    "feed_same_coin",
                    f"market_bars: {coin} is the coin the Bars block trades: use another coin here "
                    "(the traded coin's own timeframes belong to the Bars block)",
                    node_id=nid,
                    port="instrument_id",
                )
            )
        elif coin in seen:
            issues.append(
                _err(
                    "feed_duplicate_coin",
                    f"market_bars: {coin} is already read by {seen[coin]!r}: every Market bars block "
                    "needs its own coin (put the timeframes of one coin on one block)",
                    node_id=nid,
                    port="instrument_id",
                )
            )
        seen.setdefault(coin, nid)
        product = coin.split("-")[-1].split(".")[0]
        if main_product and product != main_product:
            issues.append(
                _err(
                    "feed_product_mismatch",
                    f"market_bars: {coin} is a {product} instrument but the traded coin is "
                    f"{main_product}: a Market bars block must be the same product type "
                    "(SPOT, LINEAR or INVERSE) as the traded coin",
                    node_id=nid,
                    port="instrument_id",
                )
            )
    return issues


def _vp_candle_seconds(
    nodes: dict[str, GraphNode],
    result: Analysis,
    edges: list[GraphEdge],
    used_vp: dict[str, Any],
) -> dict[str, int]:
    """
    Patch D44: the candle length of each Volume Profile block: that of the Bars timeframe it is wired to
    (the trigger's when the Bars block has one timeframe, as before). Patch D45: or of a Market bars port.
    """
    bars_id = _main_bars_id(nodes)
    bp = result.params[bars_id]
    if not timeframes.is_multi(bp) and not result.feeds:
        return dict.fromkeys(used_vp, interval_seconds(bp["interval"]))
    return {
        nid: timeframes.clock_seconds(bp, result.feeds, _bar_slot(nodes, edges, nid, result))
        for nid in used_vp
    }


def _kronos_series(
    nodes: dict[str, GraphNode], result: Analysis, edges: list[GraphEdge], nid: str
) -> dict[str, Any]:
    """
    Patch D44: the timeframe a Kronos block reads (its "own" series) as `info["kronos"]` keys: slot,
    interval, bar_ns, bar_type, instrument_id, `base` (it is the strategy's subscribed series: every
    older strategy), `late` (slower than the trigger: looked up on the trigger clock) and trigger_ns.

    Patch D45: a block wired to a Market bars port reads that coin's series: `slot` is the clock
    (10 x feed + slot), `instrument_id` / `bar_type` are the other coin's, `feed` is its number, and `base`
    is False (it is never the strategy's own subscribed series).
    """
    bars_id = _main_bars_id(nodes)
    bp = result.params[bars_id]
    instrument_id = bp["instrument_id"]
    feed_no = None
    if timeframes.is_multi(bp) or result.feeds:
        slot = _bar_slot(nodes, edges, nid, result)
        trig = timeframes.trigger_slot(bp)
        interval = timeframes.clock_interval(bp, result.feeds, slot)
        late = timeframes.clock_seconds(bp, result.feeds, slot) > timeframes.clock_seconds(
            bp, result.feeds, trig
        )
        trigger = timeframes.interval_of(bp, trig)
        if timeframes.is_feed_clock(slot):
            feed = timeframes.feed_of_clock(result.feeds, slot)
            instrument_id, feed_no, base = feed.instrument_id, feed.index, False
        else:
            base = slot == timeframes.base_slot(bp)
    else:
        slot, interval, base, late, trigger = 1, bp["interval"], True, False, bp["interval"]
    row = {
        "slot": slot,
        "interval": interval,
        "bar_ns": interval_seconds(interval) * 1_000_000_000,
        "bar_type": bar_type_for(instrument_id, interval),
        "instrument_id": instrument_id,
        "base": base,
        "late": late,
        "trigger_ns": interval_seconds(trigger) * 1_000_000_000,
    }
    if feed_no is not None:
        row["feed"] = feed_no
    return row


def _needs_node(
    nodes: dict[str, GraphNode],
    result: Analysis,
    edges: list[GraphEdge],
    kr_rows: list[dict[str, Any]],
) -> list[str]:
    """
    What a node must publish to run this strategy.
    """
    return _needs_node_base(nodes, result, edges, kr_rows)


def _needs_node_base(
    nodes: dict[str, GraphNode],
    result: Analysis,
    edges: list[GraphEdge],
    kr_rows: list[dict[str, Any]],
) -> list[str]:
    """
    Patch D44: what a node must be able to do to run this strategy beyond what every node since compiler
    v24 does: a Kronos block on a timeframe other than the subscribed series (its own hub series, bar
    type, every-N default and deadline) or a Volume Profile on a timeframe other than the trigger. A
    strategy that needs none of it runs on the node image of Patch 5.3.

    Patch D45: a strategy that reads another coin's bars needs `extra_feeds` (more subscriptions, the
    history handover, the same-instant rule); a node that has it also has everything above.
    """
    if result.feeds:
        return [NODE_FEATURE_EXTRA_FEEDS]
    if any(not r.get("base", True) for r in kr_rows):
        return [NODE_FEATURE_TIMEFRAMES]
    bars_id = _main_bars_id(nodes)
    bp = result.params[bars_id]
    if timeframes.is_multi(bp):
        trig = timeframes.trigger_slot(bp)
        for nid, node in nodes.items():
            if (
                nid in result.used
                and node.type == volume_profile.NODE_TYPE
                and _bar_slot(nodes, edges, nid) != trig
            ):
                return [NODE_FEATURE_TIMEFRAMES]
    return []


_PRICE_BUILTINS = ("close", "open", "high", "low", "volume")
_COIN_COMPARISONS = ("greater_than", "less_than", "crosses_above", "crosses_below")


# What a value's scale is, for `mixed_coin_prices` (Patch D45d, N4). A value carries
#   * `coins`: the coins whose RAW PRICE SCALE it has (a close, an EMA of a close, a difference of two closes of
#     one coin ...); more than one coin means it already puts two coins' prices side by side;
#   * `ratio`: it is a KNOWN dimensionless cross-coin value, the quotient of the price-scale values of two
#     DIFFERENT coins (BTC close / SOL close), or something computed on one (an EMA of the ratio, the ratio
#     times 100 ...). A ratio is a legitimate cross-coin value (relative strength): never a mixing by itself.
#     A quotient of one coin's own values (a percentage change) is not tracked: it stays "no scale".
# Neither (the empty set and False) is "unknown or a plain number": a constant, a variable, an RSI, a log, a
# percentage ... Unknown never warns: the rule only speaks when it is sure (when in doubt, no warning).
# The rule: a comparison, a crossing, `+`, `-`, `*`, min, max or pow that joins price-scale values of
# DIFFERENT coins warns; so does joining a raw price with a ratio (a ratio of 400 against a price of 150
# is as meaningless); `/` of two DIFFERENT coins' price-scale values is a ratio and never warns; a ratio against a number or
# against another ratio (or an indicator of one) does not warn.
Scale = tuple[frozenset[str], bool]
_NO_SCALE: Scale = (frozenset(), False)


def _is_constant(tree: tuple[Any, ...]) -> bool:
    """
    Patch D47: the expression is built from number literals only (`2`, `-2`, `1 + 1`, `(3 - 1) * 2`, `abs(-2)`):
    it has the value of a plain number, whatever its form. A symbol (a price, a variable, a built-in) or a
    comparison makes it not constant.
    """
    kind = tree[0]
    if kind == "num":
        return True
    if kind == "neg":
        return _is_constant(tree[1])
    if kind == "bin":
        return _is_constant(tree[2]) and _is_constant(tree[3])
    if kind == "call":
        return all(_is_constant(a) for a in tree[2])
    return False


def _join_scales(left: Scale, right: Scale, mixes: list[tuple[str, frozenset[str]]]) -> Scale:
    """
    The scale of `left OP right` for an operator that needs both on one scale; records a mixing in `mixes`.
    """
    coins = left[0] | right[0]
    if left[0] and right[0] and left[0] != right[0]:
        mixes.append(("coins", coins))
    elif (left[0] and right[1] and not right[0]) or (right[0] and left[1] and not left[0]):
        mixes.append(("ratio", coins))
    return (coins, bool(not coins and (left[1] or right[1])))


def calculus_scale(
    tree: tuple[Any, ...],
    symbol: Callable[[str, str], Scale],
    mixes: list[tuple[str, frozenset[str]]],
) -> Scale:
    """
    The scale of a Calculus expression (`expr.Tree`) and, in `mixes`, every place that joins different coins'
    prices or a ratio with a price. `symbol(kind, name)` is the scale of a built-in / wired input / variable.
    """
    kind = tree[0]
    if kind == "num":
        return _NO_SCALE
    if kind == "sym":
        return symbol(tree[1], tree[2])
    if kind == "neg":
        return calculus_scale(tree[1], symbol, mixes)
    if kind in ("bin", "cmp"):
        left = calculus_scale(tree[2], symbol, mixes)
        right = calculus_scale(tree[3], symbol, mixes)
        if kind == "cmp" or tree[1] in ("+", "-"):
            return _join_scales(left, right, mixes)
        if tree[1] == "*":
            coins = left[0] | right[0]
            if left[0] and right[0] and left[0] != right[0]:
                mixes.append(("coins", coins))
            return (coins, bool(not coins and (left[1] or right[1])))
        # "/": a quotient of two coins' price-scale values is a cross-coin ratio; a quotient of one coin's own
        # values (a percentage change) and anything else over a price is a unit this rule does not know (no
        # scale, never warned about, as before); a price over a NUMBER (a literal, also negated, or an expression of
        # literals only such as `1 + 1`: Patch D47) keeps its scale, a price over anything else (a variable of
        # unknown scale) has none. (A multiplier that is a number never needed this: a number has no scale.)
        if left[0] and right[0]:
            return (frozenset(), True) if left[0] != right[0] else _NO_SCALE
        if left[0]:
            return (left[0], False) if _is_constant(tree[3]) else _NO_SCALE
        if right[0]:
            return _NO_SCALE
        return (frozenset(), left[1] or right[1])
    fn, args = tree[1], [calculus_scale(a, symbol, mixes) for a in tree[2]]
    if fn in ("abs", "round"):
        return args[0]
    if fn in ("min", "max", "pow"):
        out = args[0]
        for more in args[1:]:
            out = _join_scales(out, more, mixes)
        return out
    return _NO_SCALE  # sqrt, log, exp: other units


def _mixed_issue(
    what: str,
    verb: str,
    mix: tuple[str, frozenset[str]],
    node_id: str,
    sides: tuple[frozenset[str], frozenset[str]] | None = None,
) -> Issue:
    kind, coins = mix
    names = ", ".join(sorted(coins))
    if sides is not None and kind == "coins":
        names = f"{', '.join(sorted(sides[0]))} against {', '.join(sorted(sides[1]))}"
    if kind == "ratio":
        text = (
            f"{what} {verb} a ratio of two coins' prices ({names}) with a raw price: a ratio has no "
            "price scale (BTC / SOL is about 400 whatever SOL costs); compare it with a number, another "
            "ratio or an indicator of the ratio"
        )
    elif what == "calculus":
        text = (
            f"calculus mixes price-scale values of different coins ({names}) in one expression: raw "
            "prices of two coins are not comparable; use a ratio, a percentage change or a bounded "
            "indicator"
        )
    else:
        text = (
            f"{what} compares price-scale values of different coins ({names}): their prices are "
            "not comparable as they are; use a ratio, a percentage change or an "
            "indicator that has no price scale (RSI, a percent rate of change)"
        )
    return _warn("mixed_coin_prices", text, node_id=node_id)


def _feed_warnings(
    nodes: dict[str, GraphNode],
    result: Analysis,
    edges: list[GraphEdge],
    clocks: dict[str, int],
) -> list[Issue]:
    """
    Patch D45: the two traps of reading another coin.

    * `feed_builtin_means_traded_coin`: a Calculus (or calculated variable) whose wired inputs all come from
      another coin's bars but which uses `close`, `open`, `high`, `low` or `volume`: those built-ins
      are always the TRADED coin's bar, so the block runs on the trigger clock (it cannot run on the
      other coin's candles) and a Price block wired to the other coin's bars is what gives that coin's price;
    * `mixed_coin_prices`: a comparison, crossing or Calculus that puts price-scale values of DIFFERENT coins
      side by side directly (BTC at 60,000 against SOL at 150), or a raw price against a ratio of two coins:
      only ratios, percentages or normalised values are comparable with each other. Patch D45d: a RATIO of two
      coins' price-scale values (BTC close / SOL close, relative strength) is a legitimate cross-coin value and
      never warns, nor does comparing it with a number, with another ratio or with an indicator computed on
      a ratio. The scale rule is `calculus_scale` (see the comment above `Scale`).
    """
    issues: list[Issue] = []
    main = next(n for n in nodes.values() if n.type == "bars")
    main_coin = result.params[main.id]["instrument_id"]
    feed_coin = {f.node_id: f.instrument_id for f in result.feeds}
    incoming: dict[str, dict[str, tuple[str, str]]] = defaultdict(dict)
    for e in edges:
        incoming[e.target][e.target_port] = (e.source, e.source_port)
    memo: dict[tuple[str, str], Scale] = {}

    def scale_of(nid: str, port: str) -> Scale:
        key = (nid, port)
        if key in memo:
            return memo[key]
        memo[key] = _NO_SCALE
        node = nodes[nid]
        found: Scale = _NO_SCALE
        if node.type == "bars":
            found = (frozenset({main_coin}), False)
        elif node.type == timeframes.FEED_TYPE:
            found = (frozenset({feed_coin[nid]}) if nid in feed_coin else frozenset(), False)
        elif node.type == "calculus":
            parsed = result.exprs.get(nid)
            if parsed is not None and port == "value":

                def symbol(kind: str, name: str, _nid: str = nid) -> Scale:
                    if kind == "input" and name in incoming[_nid]:
                        return scale_of(*incoming[_nid][name])
                    if kind == "builtin" and name in ("close", "open", "high", "low"):
                        return (frozenset({main_coin}), False)
                    return _NO_SCALE

                # the scale of the whole expression, as `calculus_scale` worked it out (Patch D45d: no test on the
                # text any more: a division, a log, an exp or a sqrt gives the scale its own rule decides)
                found = calculus_scale(parsed.tree, symbol, [])
        else:
            out = NODE_SPECS[node.type].output(port)
            is_price = out is not None and out.range is not None
            if is_price and out is not None and out.range is not None:
                is_price = out.range["kind"] in ("price", "price_diff")
            if node.type == "price" and result.params[nid].get("field") == "volume":
                is_price = False
            if is_price:
                ins = [scale_of(src, sp) for src, sp in incoming[nid].values()]
                coins = frozenset().union(*(c for c, _ in ins))
                found = (coins, bool(not coins and any(r for _, r in ins)))
        memo[key] = found
        return found

    for nid in result.order:
        if nid not in result.used:
            continue
        node = nodes[nid]
        wired = incoming[nid]
        if node.type in _COIN_COMPARISONS and "a" in wired and "b" in wired:
            mixes: list[tuple[str, frozenset[str]]] = []
            sa, sb = scale_of(*wired["a"]), scale_of(*wired["b"])
            _join_scales(sa, sb, mixes)
            if mixes:
                issues.append(
                    _mixed_issue(node.type, "compares", mixes[0], nid, sides=(sa[0], sb[0]))
                )
        parsed = result.exprs.get(nid)
        if node.type == "calculus" and parsed is not None:
            mixes = []

            def symbol(kind: str, name: str, _w: dict[str, tuple[str, str]] = wired) -> Scale:
                if kind == "input" and name in _w:
                    return scale_of(*_w[name])
                if kind == "builtin" and name in ("close", "open", "high", "low"):
                    return (frozenset({main_coin}), False)
                return _NO_SCALE

            calculus_scale(parsed.tree, symbol, mixes)
            if mixes:
                issues.append(_mixed_issue("calculus", "mixes", mixes[0], nid))
        if parsed is not None and any(b in _PRICE_BUILTINS for b in parsed.builtins):
            source_clocks = set()
            for name in parsed.inputs:
                if name in wired:
                    src, sp = wired[name]
                    if nodes[src].type == timeframes.FEED_TYPE and src in feed_coin:
                        feed = next(f for f in result.feeds if f.node_id == src)
                        source_clocks.add(feed.clock(timeframes.port_slot(sp) or 1))
                    elif nodes[src].type == "bars":
                        source_clocks.add(1)  # the traded coin
                    elif clocks.get(src, timeframes.NEUTRAL) != timeframes.NEUTRAL:
                        source_clocks.add(clocks[src])
            if source_clocks and all(timeframes.is_feed_clock(c) for c in source_clocks):
                names = ", ".join(sorted(b for b in parsed.builtins if b in _PRICE_BUILTINS))
                issues.append(
                    _warn(
                        "feed_builtin_means_traded_coin",
                        f"{node.type}: {names} always mean the TRADED coin ({main_coin}), not the "
                        "coin whose bars feed this block; the block therefore runs on the trigger "
                        "timeframe. Wire a Price field block to the other coin's Bars port to use "
                        "that coin's price",
                        node_id=nid,
                    )
                )
    return issues


def _mtf_issues(
    nodes: dict[str, GraphNode], result: Analysis, edges: list[GraphEdge]
) -> list[Issue]:
    """
    Patch 2.4d-1: rules that need the whole graph, for a Bars block with several timeframes.
    """
    bars_id = next(n.id for n in nodes.values() if n.type == "bars")
    bp = result.params[bars_id]
    if not timeframes.is_multi(bp) and not result.feeds:
        return []
    issues: list[Issue] = []
    trig = timeframes.trigger_slot(bp)
    clocks = timeframes.compute_clocks(result)
    used_ports = {e.source_port for e in edges if e.source == bars_id and e.target in result.used}
    for slot, interval in timeframes.configured(bp) if timeframes.is_multi(bp) else []:
        port = timeframes.SLOT_PORTS[slot - 1]
        if port not in used_ports:
            issues.append(
                _warn(
                    "unused_timeframe",
                    f"bars: timeframe {interval} (port {port}) is not connected to any block",
                    node_id=bars_id,
                    port=port,
                )
            )
    for feed in result.feeds:  # Patch D45: the same for every Market bars block
        feed_ports = {
            e.source_port for e in edges if e.source == feed.node_id and e.target in result.used
        }
        for slot, interval in feed.timeframes():
            port = timeframes.SLOT_PORTS[slot - 1]
            if port not in feed_ports and len(feed.timeframes()) > 1:
                issues.append(
                    _warn(
                        "unused_timeframe",
                        f"market_bars {feed.node_id}: timeframe {interval} (port {port}) is not "
                        "connected to any block",
                        node_id=feed.node_id,
                        port=port,
                    )
                )
    for e in edges:
        node = nodes[e.target]
        if e.target not in result.used or node.type != volume_profile.NODE_TYPE:
            continue
        if (
            nodes[e.source].type == timeframes.FEED_TYPE
            and result.params[e.target]["mode"] == "precise"
        ):
            issues.append(  # Patch D45: the trade-fed profile is the traded coin's and live only
                _err(
                    "mtf_volume_profile",
                    "volume_profile_poc in Precise mode (built from live trades) cannot read a "
                    "Market bars block: the trade stream is the traded coin's. Use a Rolling or "
                    "Session profile on the other coin's bars",
                    node_id=e.target,
                    port=e.target_port,
                    edge_id=e.id,
                )
            )
        elif (
            nodes[e.source].type == "bars"
            and timeframes.port_slot(e.source_port) != trig
            and result.params[e.target]["mode"] == "precise"
        ):
            # Patch D44: Rolling and Session profiles run on the candles of ANY timeframe; the Precise
            # profile is built from live trades and keeps its place on the trigger timeframe
            issues.append(
                _err(
                    "mtf_volume_profile",
                    "volume_profile_poc in Precise mode (built from live trades) must be fed by the "
                    f"trigger timeframe's bars ({timeframes.SLOT_PORTS[trig - 1]}); Rolling and "
                    "Session profiles work on any timeframe",
                    node_id=e.target,
                    port=e.target_port,
                    edge_id=e.id,
                )
            )
    base = timeframes.base_slot(bp)
    feed_of = {f.node_id: f for f in result.feeds}
    for e in edges:  # a block that needs a real Nautilus Bar object only works on the base series
        if (
            e.target in result.used
            and nodes[e.target].type in indicators_pack.BAR_OBJECT_TYPES
            and nodes[e.source].type == timeframes.FEED_TYPE
            and e.source in feed_of
            and timeframes.port_slot(e.source_port) != feed_of[e.source].base
        ):  # Patch D45: the same rule for another coin's shortest timeframe
            issues.append(
                _err(
                    "mtf_bar_object",
                    f"{nodes[e.target].type} needs the original bars: connect it to the shortest "
                    f"timeframe's port of {e.source} "
                    f"({timeframes.SLOT_PORTS[feed_of[e.source].base - 1]})",
                    node_id=e.target,
                    port=e.target_port,
                    edge_id=e.id,
                )
            )
        if (
            e.target in result.used
            and nodes[e.target].type in indicators_pack.BAR_OBJECT_TYPES
            and nodes[e.source].type == "bars"
            and timeframes.port_slot(e.source_port) != base
        ):
            issues.append(
                _err(
                    "mtf_bar_object",
                    f"{nodes[e.target].type} needs the original bars: connect it to the shortest "
                    f"timeframe's port ({timeframes.SLOT_PORTS[base - 1]})",
                    node_id=e.target,
                    port=e.target_port,
                    edge_id=e.id,
                )
            )
    for nid in result.order:
        node = nodes[nid]
        if nid in result.used and node.type in ("crosses_above", "crosses_below"):
            if clocks.get(nid) not in (trig, timeframes.NEUTRAL):
                issues.append(
                    _warn(
                        "mtf_held_event",
                        f"{node.type} runs on a timeframe other than the trigger: its signal stays "
                        "true on every trigger bar until that timeframe's next bar closes",
                        node_id=nid,
                    )
                )
    issues.extend(_feed_warnings(nodes, result, edges, clocks))  # Patch D45
    for row in result.info.get("feeds", []):
        history = int(row["history_bars"])
        if history > MTF_WARMUP_ERROR_BARS:
            issues.append(
                _err(
                    "mtf_warmup_too_long",
                    f"market_bars {row['node_id']} ({row['instrument_id']}) needs {history} "
                    f"{row['base_interval']} bars of history to warm up (limit "
                    f"{MTF_WARMUP_ERROR_BARS}); use shorter periods or a longer shortest timeframe "
                    "on that block",
                    node_id=row["node_id"],
                )
            )
        elif history + FEED_HISTORY_MARGIN > MAX_FEED_HISTORY_BARS:
            issues.append(
                _warn(
                    "mtf_warmup_long",
                    f"market_bars {row['node_id']} ({row['instrument_id']}) needs {history} "
                    f"{row['base_interval']} bars of history: this strategy can be backtested but NOT "
                    f"deployed (the live node prepares at most {MAX_FEED_HISTORY_BARS:,} bars of history "
                    "per other coin); use shorter lookbacks or longer timeframes on that block",
                    node_id=row["node_id"],
                )
            )
        elif history > MTF_WARMUP_WARN_BARS:
            issues.append(
                _warn(
                    "mtf_warmup_long",
                    f"market_bars {row['node_id']} ({row['instrument_id']}) needs {history} "
                    f"{row['base_interval']} bars of history (loaded at start; slow to start)",
                    node_id=row["node_id"],
                )
            )
    warm = result.info["warmup_bars"]
    base = result.info["interval"]
    if result.info["second_bars"]:
        # second candles have no history: the warm-up is LIVE time (the candles must be built from
        # the trade stream), so the limits are in hours, not bars
        aggregated = warm
        native = result.info.get("native_warmup") or {}
        if native.get("enabled"):
            # Patch 2.4d-2: the longer timeframes are seeded from native klines, so only the base
            # series' own need is live time (the aggregated figure applies if the klines can't be had)
            warm = int(native["base_bars"])
            fallback_s = (aggregated + 1) * interval_seconds(base)
            if fallback_s > MTF_SECONDS_WARMUP_WARN_S:
                issues.append(
                    _warn(
                        "mtf_native_fallback",
                        "the longer timeframes are warmed from their own klines at start; if those "
                        f"cannot be fetched, the warm-up falls back to {aggregated} {base} candles = "
                        f"about {fallback_s / 3600.0:.1f} h of live warm-up (no orders until then)",
                        node_id=bars_id,
                    )
                )
        secs = (warm + 1) * interval_seconds(base)
        hours = secs / 3600.0
        if secs > MTF_SECONDS_WARMUP_ERROR_S:
            issues.append(
                _err(
                    "mtf_warmup_too_long",
                    f"the slowest timeframe needs {warm} {base} candles = about {hours:.1f} h of "
                    f"live warm-up (limit {MTF_SECONDS_WARMUP_ERROR_S // 3600} h; second candles have "
                    "no history); use shorter periods or minute candles as the shortest timeframe",
                    node_id=bars_id,
                )
            )
        elif secs > MTF_SECONDS_WARMUP_WARN_S:
            issues.append(
                _warn(
                    "mtf_warmup_long",
                    f"warm-up needs {warm} {base} candles = about {hours:.1f} h of live warm-up "
                    "(second candles have no history: no orders until then)",
                    node_id=bars_id,
                )
            )
    elif (
        result.info.get("needs_node")
        and (result.info.get("native_warmup") or {}).get("enabled")
        and (result.info["native_warmup"]["slots"])
    ):
        # Patch D44: a strategy with a Kronos block / Volume Profile on another timeframe seeds that
        # timeframe from its own native klines, so the history a start really needs is `base_bars` (the
        # aggregated figure only applies when the klines cannot be fetched): the limits judge the
        # native figure and the fallback gets its own warning
        native_bars = int(result.info["native_warmup"]["base_bars"])
        if native_bars > MTF_WARMUP_ERROR_BARS:
            issues.append(
                _err(
                    "mtf_warmup_too_long",
                    f"even with native klines the base series needs {native_bars} bars of {base} "
                    f"history to warm up (limit {MTF_WARMUP_ERROR_BARS}); use shorter periods",
                    node_id=bars_id,
                )
            )
        elif native_bars > MTF_WARMUP_WARN_BARS:
            issues.append(
                _warn(
                    "mtf_warmup_long",
                    f"warm-up needs {native_bars} bars of {base} history (loaded at start; slow to start)",
                    node_id=bars_id,
                )
            )
        if warm > MTF_WARMUP_ERROR_BARS:
            lost = (warm - MTF_WARMUP_ERROR_BARS) * interval_seconds(base)
            span = f"{lost / 86400:.1f} days" if lost >= 2 * 86400 else f"{lost / 3600:.1f} hours"
            issues.append(
                _warn(
                    "mtf_native_fallback",
                    "the longer timeframes are warmed from their own klines at start; if those cannot "
                    f"be fetched, the history request is capped at {MTF_WARMUP_ERROR_BARS} {base} bars "
                    f"(the full warm-up would be {warm}): the blocks on the longer timeframes then stay "
                    f"without a value until about {span} more of candles have arrived",
                    node_id=bars_id,
                )
            )
        elif warm > MTF_WARMUP_WARN_BARS:
            issues.append(
                _warn(
                    "mtf_native_fallback",
                    "the longer timeframes are warmed from their own klines at start; if those cannot "
                    f"be fetched, the warm-up falls back to {warm} {base} bars of history "
                    "(slow to start)",
                    node_id=bars_id,
                )
            )
    elif warm > MTF_WARMUP_ERROR_BARS:
        issues.append(
            _err(
                "mtf_warmup_too_long",
                f"the slowest timeframe needs {warm} bars of {base} history to warm up (limit "
                f"{MTF_WARMUP_ERROR_BARS}); use shorter periods or a longer shortest timeframe",
                node_id=bars_id,
            )
        )
    elif warm > MTF_WARMUP_WARN_BARS:
        issues.append(
            _warn(
                "mtf_warmup_long",
                f"warm-up needs {warm} bars of {base} history (loaded at start; slow to start)",
                node_id=bars_id,
            )
        )
    return issues


def _slot_configured(bars_params: dict[str, Any] | None, port: str) -> bool:
    """
    Whether the Bars output `port` has a timeframe (slot 1 always has one). Unknown params: yes,
    the parameter errors are reported separately.
    """
    if bars_params is None or port not in timeframes.SLOT_PORTS:
        return True
    param = timeframes.SLOT_PARAMS[timeframes.SLOT_PORTS.index(port)]
    return bool(bars_params.get(param, "x"))


# ---- value-scale warnings (Patch D5) -----------------------------------------------------------
_FLIPPED_OP = {"gt": "lt", "lt": "gt", "cross_above": "cross_below", "cross_below": "cross_above"}
_CONDITION_OPS = {
    "greater_than": "gt",
    "less_than": "lt",
    "crosses_above": "cross_above",
    "crosses_below": "cross_below",
}
_OP_TEXT = {
    "gt": "is greater than",
    "lt": "is less than",
    "cross_above": "crosses above",
    "cross_below": "crosses below",
}


def _scale_comparisons(
    nodes: dict[str, GraphNode],
    result: Analysis,
    edges: list[GraphEdge],
    edge_ids: list[str],
) -> list[ScaleComparison]:
    """
    Find condition nodes that compare a series of known scale (a bounded one such as RSI, or a
    price-unit one such as an EMA) with a Constant node. The scale of a series is the registry
    range of its output port, except that the `volume` price field has none and EMA/SMA/Bollinger
    follow their input (an EMA of an RSI is still 0-100).
    """
    incoming: dict[tuple[str, str], tuple[GraphEdge, str]] = {
        (e.target, e.target_port): (e, eid) for e, eid in zip(edges, edge_ids, strict=True)
    }
    memo: dict[tuple[str, str], tuple[dict[str, Any], str] | None] = {}

    def scale_of(nid: str, port: str) -> tuple[dict[str, Any], str] | None:
        key = (nid, port)
        if key in memo:
            return memo[key]
        memo[key] = None  # defensive: the graph is acyclic here, but never recurse forever
        node = nodes[nid]
        out = NODE_SPECS[node.type].output(port)
        found: tuple[dict[str, Any], str] | None = None
        if node.type == "calculus" and port == "value":
            parsed = result.exprs.get(nid)
            found = _bare_scale(parsed, nid, incoming, scale_of) if parsed is not None else None
        elif out is not None and out.range is not None:
            if node.type == "price":
                field_name = result.params[nid].get("field")
                if field_name != "volume":
                    found = (out.range, f"price ({field_name})")
            elif node.type in ("ema", "sma", "bollinger", *indicators_pack.FOLLOW_INPUT):
                up = incoming.get((nid, "input"))
                src = scale_of(up[0].source, up[0].source_port) if up else None
                label = indicators_pack.scale_label(node.type)
                if src is not None and src[0]["kind"] == "price":
                    found = (src[0], label)
                elif (
                    src is not None
                    and src[0]["kind"] == "bounded"
                    and node.type not in ("bollinger", "hma", "dema")
                ):
                    found = (src[0], f"{label} of {src[1]}")
            elif out.range["kind"] in ("bounded", "price", "price_diff"):
                found = (out.range, indicators_pack.scale_label(node.type))
        memo[key] = found
        return found

    found_all: list[ScaleComparison] = []
    for nid in sorted(result.used):
        op = _CONDITION_OPS.get(nodes[nid].type)
        ea, eb = incoming.get((nid, "a")), incoming.get((nid, "b"))
        if op is None or ea is None or eb is None:
            continue
        # (series edge, constant edge, constant port, constant is A -> comparison is flipped)
        for series_e, const_e, const_port, flip in ((ea, eb, "b", False), (eb, ea, "a", True)):
            cnode = nodes[const_e[0].source]
            value = result.num(cnode.id, "value") if cnode.type == "constant" else None
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            scale = scale_of(series_e[0].source, series_e[0].source_port)
            if scale is None:
                continue
            found_all.append(
                ScaleComparison(
                    node_id=nid,
                    op=_FLIPPED_OP[op] if flip else op,
                    constant=float(value),
                    kind=scale[0],
                    label=scale[1],
                    const_port=const_port,
                    edge_id=const_e[1],
                )
            )
            break
    for nid in sorted(result.used):
        parsed = result.exprs.get(nid)
        if nodes[nid].type == "calculus" and parsed is not None:
            found_all.extend(_inline_comparison(nid, parsed, result, incoming, scale_of))
    return found_all


_PRICE_FIELDS = ("close", "open", "high", "low")


def _bare_scale(
    parsed: expr.Parsed,
    nid: str,
    incoming: dict[tuple[str, str], tuple[GraphEdge, str]],
    scale_of: Any,
) -> tuple[dict[str, Any], str] | None:
    """
    Scale of a Calculus expression that is just one name: a wired input keeps its scale, a price
    field is in price units. Any real formula has no known scale.
    """
    tree = parsed.tree
    if tree[0] != "sym" or tree[3] != 0:
        return None
    if tree[1] == "input":
        up = incoming.get((nid, tree[2]))
        return scale_of(up[0].source, up[0].source_port) if up else None
    if tree[1] == "builtin" and tree[2] in _PRICE_FIELDS:
        return RANGE_PRICE, f"price ({tree[2]})"
    return None


def _inline_comparison(
    nid: str,
    parsed: expr.Parsed,
    result: Analysis,
    incoming: dict[tuple[str, str], tuple[GraphEdge, str]],
    scale_of: Any,
) -> list[ScaleComparison]:
    """
    D5 for expressions: `a < 30` / `$level < a` inside a Calculus, where one side is a wired input
    of known scale and the other a number literal or a constant / input variable.
    """
    tree = parsed.tree
    if tree[0] != "cmp" or tree[1] not in ("<", ">"):
        return []
    op = "lt" if tree[1] == "<" else "gt"

    def number(t: tuple[Any, ...]) -> float | None:
        if t[0] == "num":
            return float(t[1])
        if t[0] == "sym" and t[1] == "var" and t[3] == 0:
            var = result.variables.get(t[2])
            if var is not None and var.kind in ("constant", "input"):
                return float(var.value)
        return None

    for series, const, flip in ((tree[2], tree[3], False), (tree[3], tree[2], True)):
        value = number(const)
        if value is None or series[0] != "sym" or series[1] != "input" or series[3] != 0:
            continue
        up = incoming.get((nid, series[2]))
        scale = scale_of(up[0].source, up[0].source_port) if up else None
        if scale is None:
            continue
        return [
            ScaleComparison(
                node_id=nid,
                op=_FLIPPED_OP[op] if flip else op,
                constant=value,
                kind=scale[0],
                label=scale[1],
                const_port="expr",
                edge_id=None,
            )
        ]
    return []


def _fmt(x: float) -> str:
    return f"{x:.10g}"


def _scale_issues(comp: ScaleComparison) -> list[Issue]:
    """
    Warnings for a bounded series compared with a constant: a constant outside the range makes
    the condition never/always true; one in (0, 1] on a 0-100 range is probably a 0-1 fraction.
    """
    kind = comp.kind
    if kind.get("kind") != "bounded":
        return []
    lo, hi, c, op = float(kind["min"]), float(kind["max"]), comp.constant, comp.op
    where = {"node_id": comp.node_id, "port": comp.const_port, "edge_id": comp.edge_id}
    rng = f"{_fmt(lo)}-{_fmt(hi)}"
    text = f"{comp.label} {_OP_TEXT[op]} {_fmt(c)}"
    never = always = False  # "X op c" with X in [lo, hi]
    if op == "gt":
        never, always = c >= hi, c < lo
    elif op == "lt":
        never, always = c <= lo, c > hi
    elif op == "cross_above":  # needs X <= c on the previous bar and X > c now
        never = c >= hi or c < lo
    else:  # cross_below: needs X >= c before and X < c now
        never = c <= lo or c > hi
    if never or always:
        verdict = "never" if never else "always"
        return [
            _warn(
                "scale_out_of_range",
                f"{text}: {comp.label} only takes values from {rng}, so this condition is "
                f"{verdict} true. Use a threshold inside {rng}.",
                **where,
            )
        ]
    if lo == 0.0 and hi == 100.0 and 0.0 < c <= 1.0:
        scaled = round(c * 100.0, 6)
        # only suggest a value that is itself a sensible threshold (>= 1 and inside the range)
        hint = f"; did you mean {_fmt(scaled)}?" if 1.0 <= scaled < hi else ""
        return [
            _warn(
                "scale_mismatch",
                f"{text}: {comp.label} is {rng} here, not 0-1{hint}",
                **where,
            )
        ]
    return []


_INDICATOR_INPUTS = {
    "ema": lambda p: p["period"],
    "sma": lambda p: p["period"],
    "rsi": lambda p: p["period"] + 1,
    "macd": lambda p: p["slow_period"] + p["signal_period"] - 1,
    "bollinger": lambda p: p["period"],
    "atr": lambda p: p["period"],
    **indicators_pack.WARMUP_INPUTS,  # Patch 2.4a
}


def _legacy_volume(node: GraphNode, params: dict[str, Any], clock: int, trig: int) -> bool:
    """
    Patch 2.8 / D44: a block that a live start pre-warms from klines (`vol_plan`): VWAP and OBV, and a
    Rolling / Session Volume Profile on the trigger timeframe. A profile on another timeframe is fed
    with the real candles of its own timeframe instead (the native warm-up), never from the klines.
    """
    if node.type in indicators_pack.VOLUME_TYPES:
        return not timeframes.is_feed_clock(
            clock
        )  # Patch D45: another coin's volume is never pre-warmed
    return (
        node.type == volume_profile.NODE_TYPE
        and params["mode"] != "precise"
        and clock in (trig, timeframes.NEUTRAL)
    )


def _native_seed_slots(
    nodes: dict[str, GraphNode],
    result: Analysis,
    edges: list[GraphEdge],
    clocks: dict[str, int],
    bars_params: dict[str, Any],
    trig: int,
) -> frozenset[int]:
    """
    Patch 2.4d-2 / D44: the timeframes (other than the base) whose history is seeded with their own
    native klines.

    * no pre-warmed volume block in the graph: every timeframe something reads (Patch 2.4d-2);
    * pre-warmed volume blocks (Patch 2.8): the two warm-ups were never combined, and still are not for
      what 2.4d-2 covered, so such a graph seeds only the timeframes of the blocks that NEED real
      candles of their own timeframe (a Kronos block on a timeframe other than the subscribed one, a
      Volume Profile on a timeframe other than the trigger) and never the timeframe a pre-warmed block
      reads: its candles between the pre-warm cut-over and now come from the aggregated history, which
      a native seed (it replaces the aggregation before its cut) would leave with a hole. A graph with
      pre-warmed blocks and none of the new blocks seeds nothing, exactly as before.
    """
    if (
        result.feeds
    ):  # Patch D45: with supplementary coins every history is the aggregated one (one span)
        return frozenset()
    base = timeframes.base_slot(bars_params)
    used = {trig}
    for nid, clock in clocks.items():
        if clock != timeframes.NEUTRAL and nid in result.order:
            used.add(clock)
    for e in edges:
        if nodes[e.source].type == "bars":
            used.add(timeframes.port_slot(e.source_port) or 1)
    legacy = [
        nid
        for nid, n in nodes.items()
        if _legacy_volume(n, result.params[nid], clocks.get(nid, timeframes.NEUTRAL), trig)
    ]
    if not legacy:
        return frozenset(used - {base})
    wanted: set[int] = set()
    for nid, n in nodes.items():
        if nid not in result.used:
            continue
        if n.type == kronos.NODE_TYPE:
            wanted.add(_bar_slot(nodes, edges, nid))
        elif n.type == volume_profile.NODE_TYPE and clocks.get(nid) != trig:
            wanted.add(clocks.get(nid) or trig)
    held_back = {
        clocks.get(nid, timeframes.NEUTRAL)
        for nid in legacy
        if clocks.get(nid, timeframes.NEUTRAL) not in (timeframes.NEUTRAL, base)
    }
    return frozenset(wanted - {base} - held_back)


def _native_warmup(
    nodes: dict[str, GraphNode],
    result: Analysis,
    edges: list[GraphEdge],
    clocks: dict[str, int],
    ready: dict[str, int],
    bars_params: dict[str, Any],
    trig: int,
    base_interval: str,
    seeds: frozenset[int],
    ready_other: dict[str, int] | None = None,
) -> dict[str, Any]:
    """
    Patch 2.4d-2: the history a multi-timeframe strategy needs when every longer timeframe is warmed
    from its own NATIVE klines: per timeframe the number of bars of ITS OWN length (`bars`), and for
    the base series the number of base bars (`base_bars`). The base series is warmed from its own
    history as before. Only the timeframes something reads are listed.

    Patch D44: `seeds` are the timeframes that are seeded (see `_native_seed_slots`); the others are
    built from the base history as before, so `base_bars` also covers what they need (in base bars). A
    Kronos block counts its lookback on ITS OWN timeframe even when it runs on the trigger clock.
    `ready_other` (graphs with pre-warmed volume blocks): the same count without the volume blocks;
    gives `base_bars_other`, the base history the module requests when the kline pre-warm worked.
    """
    base = timeframes.base_slot(bars_params)

    def needs(ready_map: dict[str, int]) -> dict[int, int]:
        # units: a seeded timeframe's figure is in ITS OWN candles; the figure of a timeframe that is
        # not seeded is already in base bars (`ready_bars` multiplied by the ratio): never twice
        out: dict[int, int] = {}
        for nid, node in nodes.items():
            clock = clocks.get(nid, timeframes.NEUTRAL)
            if timeframes.is_feed_clock(clock):
                continue  # Patch D45: a supplementary coin's blocks are counted per feed (`feeds`)
            if nid in ready_map and clock != timeframes.NEUTRAL:
                value = ready_map[nid]
                slot = clock
                if node.type == kronos.NODE_TYPE:
                    slot = _bar_slot(nodes, edges, nid)
                    if slot in seeds:
                        value = kronos.warmup_bars(result.params[nid])
                out[slot] = max(out.get(slot, 1), value)
        for n in nodes.values():  # the trailing exit's own ATR runs on the trigger clock
            if n.type == "armed_trailing_exit" and result.params[n.id]["trail_kind"] == "atr":
                period = int(result.num(n.id, "atr_period", "max"))
                if trig not in seeds:
                    period *= timeframes.ratio(bars_params, trig)
                out[trig] = max(out.get(trig, 1), period)
        return out

    need = needs(ready)
    used = {trig, *need}
    for e in edges:
        if nodes[e.source].type == "bars":
            used.add(timeframes.port_slot(e.source_port) or 1)

    def base_need(need_map: dict[int, int], with_day: bool) -> int:
        bars = need_map.get(base, 1)
        if with_day:
            bars = max(
                bars,
                indicators_pack.history_bars(
                    ((n.type, result.params[n.id]) for n in nodes.values()),
                    interval_seconds(base_interval),
                ),
            )
        for slot in used - seeds - {base}:  # built from the base history: counted in base bars
            # (+ ratio - 1: a history that starts inside a longer candle loses that partial candle, and
            # a timeframe that is not the trigger shows no value until its next candle closes)
            bars = max(bars, need_map.get(slot, 1) + timeframes.ratio(bars_params, slot) - 1)
        return bars

    base_bars = base_need(need, True)
    # a graph with pre-warmed volume blocks keeps the aggregated warm-up unless it has a block that
    # needs a seeded timeframe (Patch 2.8's kline pre-warm and this one both shorten the history)
    volume_blocks = any(
        _legacy_volume(n, result.params[n.id], clocks.get(n.id, timeframes.NEUTRAL), trig)
        for n in nodes.values()
    )
    doc: dict[str, Any] = {
        "enabled": not volume_blocks or bool(seeds),
        "base_bars": int(base_bars),
        "slots": [
            {
                "slot": slot,
                "interval": interval,
                "seconds": interval_seconds(interval),
                "bars": int(need.get(slot, 1)),
            }
            for slot, interval in timeframes.configured(bars_params)
            if slot != base and slot in used and slot in seeds
        ],
    }
    if volume_blocks and seeds and ready_other is not None:
        doc["base_bars_other"] = int(base_need(needs(ready_other), False))
    return doc


def _feed_rows(
    result: Analysis,
    edges: list[GraphEdge],
    feeds: list[timeframes.Feed],
    warmup_bars: int,
    main_base_s: int,
) -> list[dict[str, Any]]:
    """
    Patch D45: `info["feeds"]`, one row per used Market bars block, with the history it needs.

    Warm-up rule (one time span for every history): the span is the traded coin's own warm-up
    (`warmup_bars` base bars, which already counts every block, the supplementary coins' blocks in the traded
    coin's base bars rounded up), and a feed gets the bars of ITS base series that cover that span, plus
    the partial-candle margin of its slowest used timeframe (a history that starts inside a longer candle
    loses that partial candle: ratio base bars; counted once, never twice): `history_bars =
    ceil(span / feed base) + max ratio`. Native klines are not used with feeds, so there is no second
    figure and no unit conversion: every figure is in the feed's own base bars.
    """
    span_ns = warmup_bars * main_base_s * 1_000_000_000
    rows: list[dict[str, Any]] = []
    for feed in feeds:
        base_interval = timeframes.interval_of(feed.params, feed.base)
        base_ns = interval_seconds(base_interval) * 1_000_000_000
        used_slots = {
            timeframes.port_slot(e.source_port) or 1
            for e in edges
            if e.source == feed.node_id and e.target in result.used
        } | {feed.base}
        margin = max(timeframes.ratio(feed.params, s) for s in used_slots)
        rows.append(
            {
                "index": feed.index,
                "node_id": feed.node_id,
                "instrument_id": feed.instrument_id,
                "product": feed.instrument_id.split("-")[-1].split(".")[0],
                "base_interval": base_interval,
                "base_ns": base_ns,
                "bar_type": bar_type_for(feed.instrument_id, base_interval),
                "timeframes": [
                    {
                        "slot": slot,
                        "clock": feed.clock(slot),
                        "port": timeframes.SLOT_PORTS[slot - 1],
                        "interval": interval,
                        "bars_per_bar": timeframes.ratio(feed.params, slot),
                        "used": slot in used_slots,
                    }
                    for slot, interval in feed.timeframes()
                ],
                "span_ns": span_ns,
                "history_bars": -(-span_ns // base_ns) + margin,
            }
        )
    return rows


def _build_info(
    nodes: dict[str, GraphNode],
    result: Analysis,
    edges: list[GraphEdge],
    driven: dict[tuple[str, str], str],
) -> dict[str, Any]:
    """
    Summarise a valid graph: instrument/bar type, warm-up estimate, which actions place orders.
    """
    variable_inputs: dict[str, list[str]] = defaultdict(list)
    for src_id, dst_id in result.implicit:
        variable_inputs[dst_id].append(src_id)
    # Patch 2.4d-1: warm-up is counted in BASE bars (the series the strategy subscribes to). A node
    # needs `periods` bars of ITS clock, each `rc` base bars long; with one timeframe rc is 1.
    bars_id0 = next(n.id for n in nodes.values() if n.type == "bars")
    bars_params = result.params[bars_id0]
    feeds = result.feeds  # Patch D45: the used Market bars blocks (clock 10 x feed + slot)
    feed_of = {f.node_id: f for f in feeds}
    multi = timeframes.is_multi(bars_params) or bool(feeds)
    clocks = timeframes.compute_clocks(result) if multi else {}
    trig = timeframes.trigger_slot(bars_params)
    main_base_s = interval_seconds(
        timeframes.interval_of(bars_params, timeframes.base_slot(bars_params))
    )

    def slot_ratio(slot: int) -> int:
        # base bars (of the traded coin) per bar of the clock; a supplementary coin's timeframe is
        # counted in the traded coin's base bars, rounded UP (an estimate never too short)
        if timeframes.is_feed_clock(slot):
            seconds = timeframes.clock_seconds(bars_params, feeds, slot)
            return -(-seconds // main_base_s)
        return timeframes.ratio(bars_params, slot) if multi else 1

    def source_clock(src: str, port: str) -> int:
        """
        The clock of a Bars / Market bars port (slot 1-4, or 10 x feed + slot).
        """
        if src in feed_of:
            return feed_of[src].clock(timeframes.port_slot(port) or 1)
        return timeframes.port_slot(port) or 1

    src_port: dict[tuple[str, str], str] = {(e.target, e.target_port): e.source_port for e in edges}

    def ready_bars(vol_free: bool, native: Any = False) -> dict[str, int]:
        """
        Bars until each node is ready. `vol_free`: the Volume Profile blocks (on the trigger clock) count
        as ready at once (Patch 2.8: a live start pre-warms them from klines instead of from history).

        `native` (Patch 2.4d-2): count in bars of each node's OWN clock (a block on 1-hour bars
        needs its periods in 1-hour bars) and treat what another timeframe holds as ready, because
        that timeframe is warmed from its own native klines. True: every timeframe; a set of slots
        (Patch D44): only those (the others keep the aggregated count).
        """

        def nat(slot: int) -> bool:
            return native is True or (isinstance(native, (set, frozenset)) and slot in native)

        def covered(slot: int) -> bool:
            # warmed on its own: a seeded timeframe, or the base series (its own history request)
            return bool(native) and (
                nat(slot) or (multi and slot == timeframes.base_slot(bars_params))
            )

        ready_at: dict[str, int] = {}
        for nid in result.order:
            node = nodes[nid]
            spec = NODE_SPECS[node.type]
            clock = clocks.get(nid, timeframes.NEUTRAL)
            upstream = 1
            for p in spec.inputs:
                i = driven.get((nid, p.name))
                if i is None:
                    continue
                if multi and (nodes[i].type == "bars" or i in feed_of):
                    slot = source_clock(i, src_port[(nid, p.name)])
                    upstream = max(upstream, 1 if nat(slot) else slot_ratio(slot))
                elif i in ready_at:
                    if covered(clocks.get(i, timeframes.NEUTRAL)) and clocks.get(
                        i, timeframes.NEUTRAL
                    ) not in (clock, timeframes.NEUTRAL):
                        continue
                    upstream = max(upstream, ready_at[i])
            for i in variable_inputs[nid]:
                if i in ready_at:
                    if covered(clocks.get(i, timeframes.NEUTRAL)) and clocks.get(
                        i, timeframes.NEUTRAL
                    ) not in (clock, timeframes.NEUTRAL):
                        continue
                    upstream = max(upstream, ready_at[i])
            rc = 1 if nat(clock or trig) else slot_ratio(clock or trig)
            own = _INDICATOR_INPUTS.get(node.type) or conditions_pack.WARMUP_INPUTS.get(node.type)
            if own is not None:
                # a period read from an input variable counts at its largest allowed value
                periods = {
                    k: result.num(nid, k, "max") if (nid, k) in result.refs else v
                    for k, v in result.params[nid].items()
                }
                ready_at[nid] = upstream + (int(own(periods)) - 1) * rc
            elif node.type in ("crosses_above", "crosses_below"):
                ready_at[nid] = upstream + rc
            elif node.type == kronos.NODE_TYPE:  # Patch 5.3: the lookback window must be full
                # Patch D44: counted in the block's OWN timeframe (its clock may be the trigger's)
                own = _bar_slot(nodes, edges, nid, result) if multi else 1
                krc = 1 if nat(own) else slot_ratio(own)
                if multi and nat(own) and own != (clock or trig):
                    # a block slower than the trigger runs on the trigger clock, but its window is in
                    # ITS OWN candles, which a native seed covers: the lookback must not leak, in the
                    # wrong unit, into the trigger clock (the slot's own need is counted in `needs`)
                    ready_at[nid] = upstream
                else:
                    ready_at[nid] = upstream + (kronos.warmup_bars(result.params[nid]) - 1) * krc
            elif (
                node.type == volume_profile.NODE_TYPE
                and vol_free
                and clock in (trig, timeframes.NEUTRAL)
            ):  # Patch 2.8 (a profile on another timeframe is not pre-warmed: Patch D44)
                ready_at[nid] = upstream  # pre-warmed from klines: no candles of history needed
            elif node.type == volume_profile.NODE_TYPE:  # Patch 2.5
                interval = timeframes.clock_interval(bars_params, feeds, clock or trig)
                ready_at[nid] = (
                    upstream
                    + (
                        volume_profile.warmup(
                            result.params[nid],
                            result.num(nid, "rolling_bars", "max"),
                            interval_seconds(interval),
                            is_second_interval(interval),
                            any(
                                e.source == nid and e.source_port in volume_profile.PREV_PORTS
                                for e in edges
                            ),
                        )
                        - 1
                    )
                    * rc
                )
            elif nid in result.exprs:  # Calculus / calculated variable: x[k] needs k more bars
                ready_at[nid] = upstream + result.exprs[nid].max_lag * rc
            else:
                ready_at[nid] = upstream
        return ready_at

    ready_at = ready_bars(False)
    source_id = next(n.id for n in nodes.values() if n.type == "bars")
    sp = result.params[source_id]
    interval = sp["interval"]
    if multi:  # the series the strategy subscribes to / the backtest feeds: the shortest timeframe
        interval = timeframes.interval_of(sp, timeframes.base_slot(sp))
    instrument_id = sp["instrument_id"]
    order_actions = sorted(
        n.id
        for n in nodes.values()
        if n.type
        in (
            "market_buy",
            "market_sell",
            "close_position",
            direction_pack.ENTER,
            *execution_pack.ORDER_ACTIONS,
        )
    )
    indicators = sum(1 for n in nodes.values() if n.type in _INDICATOR_INPUTS)

    def history_bars(ready: dict[str, int], vol_free: bool) -> int:
        bars = max(ready.values(), default=1)
        for n in nodes.values():  # Patch 2.3: the trailing exit's own ATR (period at its largest)
            if n.type == "armed_trailing_exit" and result.params[n.id]["trail_kind"] == "atr":
                bars = max(bars, int(result.num(n.id, "atr_period", "max")) * slot_ratio(trig))
        if multi:  # history that starts inside a longer bar loses that partial bar: up to ratio - 1
            bars += max(slot_ratio(s) for s, _ in timeframes.configured(sp)) - 1
        if vol_free:
            return bars
        return max(  # Patch 2.4a+: a daily VWAP loads the bars since UTC midnight (base bars)
            bars,
            indicators_pack.history_bars(
                ((n.type, result.params[n.id]) for n in nodes.values()), interval_seconds(interval)
            ),
        )

    warmup_bars = history_bars(ready_at, False)
    # Patch 2.8: the history the blocks other than the volume blocks need when a live start
    # pre-warms the volume blocks from klines (only for graphs that have such blocks)
    if any(
        _legacy_volume(n, result.params[n.id], clocks.get(n.id, timeframes.NEUTRAL), trig)
        for n in nodes.values()
    ):
        extra_info: dict[str, Any] = {
            "warmup_bars_other": history_bars(ready_bars(True), True),
        }
    else:
        extra_info = {}
    second_bars = is_second_interval(interval)
    extra: dict[str, Any] = {}
    if multi:
        seeds = _native_seed_slots(nodes, result, edges, clocks, bars_params, trig)
        extra = {
            "native_warmup": _native_warmup(
                nodes,
                result,
                edges,
                clocks,
                ready_bars(False, seeds),
                bars_params,
                trig,
                interval,
                seeds,
                ready_bars(True, seeds) if extra_info else None,
            ),
            "timeframes": [
                {
                    "slot": slot,
                    "port": timeframes.SLOT_PORTS[slot - 1],
                    "interval": tf,
                    "trigger": slot == trig,
                    "bars_per_bar": slot_ratio(slot),
                }
                for slot, tf in timeframes.configured(sp)
            ],
            "trigger_interval": timeframes.interval_of(sp, trig),
        }
        if feeds:
            extra["feeds"] = _feed_rows(result, edges, feeds, int(warmup_bars), main_base_s)
    return {
        **extra,
        **extra_info,
        "instrument_id": instrument_id,
        "interval": interval,
        "bar_type": bar_type_for(instrument_id, interval),
        "warmup_bars": warmup_bars,
        # Patch 1.1b: second candles have no exchange history, so the indicators warm up on the
        # live stream; `live_warmup_seconds` is the estimate ((warm-up bars + 1 dropped first candle) x interval length)
        "second_bars": second_bars,
        "live_warmup_seconds": (warmup_bars + 1) * interval_seconds(interval)
        if second_bars
        else None,
        "indicator_count": indicators,
        "order_action_nodes": order_actions,
        "places_orders": bool(order_actions),
        "product": instrument_id.split("-")[-1].split(".")[0],
    }


def _canonical_params(node: GraphNode, params: dict[str, Any]) -> dict[str, Any]:
    """
    The parameters the hash covers. The multi-timeframe parameters of a Bars block are left out
    while they are unused, so a single-timeframe graph keeps the hash it had before Patch 2.4d-1.
    """
    if node.type == "bars" and not timeframes.is_multi(params):
        return {k: v for k, v in params.items() if k not in timeframes.EXTRA_PARAMS}
    if node.type == "armed_trailing_exit" and params.get("trail_kind") != "profit_steps":
        # Patch 2.3b: the profit-steps parameters are left out while unused, so every trailing
        # exit of an older graph keeps the hash it had before
        return {k: v for k, v in params.items() if k not in PROFIT_STEPS_PARAMS}
    return indicators_pack.canonical_params(node.type, params)  # Patch 2.4a+: VWAP reset "none"


def canonical_graph(analysis: Analysis) -> dict[str, Any]:
    """
    The normalised graph the hash is computed over (no positions or labels, defaults filled).
    """
    assert analysis.graph is not None
    nodes = sorted(analysis.graph.nodes, key=lambda n: n.id)
    return {
        "schema_version": SCHEMA_VERSION,
        "nodes": [
            {"id": n.id, "type": n.type, "params": _canonical_params(n, analysis.params[n.id])}
            for n in nodes
        ],
        "edges": sorted(
            (
                {
                    "source": e.source,
                    "source_port": e.source_port,
                    "target": e.target,
                    "target_port": e.target_port,
                }
                for e in analysis.graph.edges
            ),
            key=lambda e: (e["target"], e["target_port"], e["source"], e["source_port"]),
        ),
    }


def graph_hash(analysis: Analysis) -> str:
    """
    SHA-256 of the canonical graph JSON.
    """
    payload = json.dumps(canonical_graph(analysis), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()
