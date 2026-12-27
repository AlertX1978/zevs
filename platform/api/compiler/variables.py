"""
Name resolution for Variables and Calculus (Patch 2.1 + 2.2).

`resolve()` runs inside `graph.analyze()` after the parameters are cleaned and the wires are
checked. It finds every variable definition, resolves every `$name` (number parameters, Calculus
and calculated-variable expressions, Get variable blocks), rejects unknown names, duplicate names,
circular references and type mismatches, checks that a constant / input variable used for a
parameter respects that parameter's range, and returns the implicit "variable feeds consumer"
dependencies that the topological order and the unused-node analysis need.

A graph never reaches code generation with an unresolved name: each reference is bound to the node
that defines it here, and the code generator only ever uses generated identifiers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import expr
from .registry import NODE_SPECS, ParamSpec

if TYPE_CHECKING:  # pragma: no cover
    from .graph import GraphEdge, GraphNode, Issue


@dataclass
class Var:
    """
    One variable definition.
    """

    name: str
    node_id: str
    kind: str  # constant | input | calculated | state
    value: float = 0.0
    lo: float = 0.0  # declared bounds (input)
    hi: float = 0.0
    integer: bool = False
    state: str = ""
    parsed: expr.Parsed | None = None
    # effective constraints of an input / constant: declared bounds narrowed by every parameter
    # that reads it (e.g. an EMA period must lie in 2..500 and be a whole number)
    eff_lo: float = 0.0
    eff_hi: float = 0.0
    eff_integer: bool = False
    users: list[str] = field(default_factory=list)  # "<node>.<param>" labels, for messages


@dataclass
class VarResult:
    issues: list[Issue] = field(default_factory=list)
    variables: dict[str, Var] = field(default_factory=dict)  # name -> definition
    refs: dict[tuple[str, str], str] = field(default_factory=dict)  # (node, param) -> var name
    exprs: dict[str, expr.Parsed] = field(default_factory=dict)  # node id -> parsed expression
    getters: dict[str, str] = field(default_factory=dict)  # get_variable node id -> var name
    implicit: list[tuple[str, str]] = field(default_factory=list)  # (variable node, consumer)
    cyclic: bool = False


def _param_in_use(node_type: str, params: dict[str, Any], name: str) -> bool:
    """
    Whether a parameter has any effect (position_size reads only the field of its mode).
    """
    if node_type == "position_size":
        mode = params.get("mode")
        return (name == "qty") == (mode == "fixed_qty")
    return True


def _fmt(x: float) -> str:
    return f"{x:.10g}"


def resolve(
    nodes: dict[str, GraphNode],
    params: dict[str, dict[str, Any]],
    driven: dict[tuple[str, str], str],
    edges: list[tuple[GraphEdge, str]],
) -> VarResult:
    from .graph import Issue  # local: graph imports this module

    res = VarResult()

    def error(code: str, message: str, **kw: Any) -> None:
        res.issues.append(Issue("error", code, message, **kw))

    def warn(code: str, message: str, **kw: Any) -> None:
        res.issues.append(Issue("warning", code, message, **kw))

    # ---- definitions -----------------------------------------------------------------------
    broken = False  # a variable block with invalid parameters: its name is unknown, so do not
    # also report every use of it as "unknown variable"
    seen_lower: dict[str, str] = {}
    for nid in sorted(nodes):
        node = nodes[nid]
        if node.type != "variable":
            continue
        p = params[nid]
        spec = NODE_SPECS["variable"]
        if any(ps.name not in p for ps in spec.params):
            broken = True
            continue
        name, kind = p["name"], p["kind"]
        low = name.lower()
        if low in seen_lower:
            error(
                "duplicate_variable",
                f"variable name ${name} is already defined by {seen_lower[low]!r}"
                " (names are case-insensitive)",
                node_id=nid,
            )
            continue
        seen_lower[low] = nid
        var = Var(
            name=name,
            node_id=nid,
            kind=kind,
            value=float(p["value"]),
            lo=float(p["min"]),
            hi=float(p["max"]),
            integer=bool(p["integer"]),
            state=p["state"],
        )
        if kind == "calculated":
            try:
                var.parsed = expr.parse(p["expr"], inputs=())
            except expr.ExprError as exc:
                error("bad_expr", f"variable ${name}: {exc}", node_id=nid, port="expr")
                broken = True
            else:
                res.exprs[nid] = var.parsed
                if var.parsed.type != "number":
                    error(
                        "expr_type",
                        f"variable ${name}: a calculated variable must be a number, not a "
                        "comparison",
                        node_id=nid,
                        port="expr",
                    )
        elif kind == "input":
            if var.lo > var.hi:
                error("bad_param", f"variable ${name}: minimum is above maximum", node_id=nid)
            elif not var.lo <= var.value <= var.hi:
                error(
                    "bad_param",
                    f"variable ${name}: the default {_fmt(var.value)} is outside "
                    f"{_fmt(var.lo)}..{_fmt(var.hi)}",
                    node_id=nid,
                )
            if var.integer and var.value != int(var.value):
                error(
                    "bad_param",
                    f"variable ${name}: the default {_fmt(var.value)} is not a whole number",
                    node_id=nid,
                )
        var.eff_lo, var.eff_hi, var.eff_integer = var.lo, var.hi, var.integer
        if kind == "constant":
            var.eff_lo, var.eff_hi = -1e12, 1e12
        res.variables[name] = var
    by_node = {v.node_id: v for v in res.variables.values()}

    def lookup(name: str, nid: str, *, port: str | None = None) -> Var | None:
        var = res.variables.get(name)
        if var is None:
            if not broken:
                error(
                    "unknown_variable",
                    f"unknown variable ${name}: define it with a Variable block",
                    node_id=nid,
                    port=port,
                )
            return None
        res.implicit.append((var.node_id, nid))
        return var

    # ---- references ------------------------------------------------------------------------
    consumers: list[tuple[Var, str, ParamSpec]] = []
    for nid in sorted(nodes):
        node = nodes[nid]
        spec = NODE_SPECS[node.type]
        p = params[nid]
        for ps in spec.params:
            value = p.get(ps.name)
            if ps.ref and isinstance(value, str):
                var = lookup(value[1:], nid, port=ps.name)
                if var is None:
                    continue
                res.refs[(nid, ps.name)] = var.name
                if ps.ref == "static" and var.kind not in ("constant", "input"):
                    error(
                        "var_not_static",
                        f"{node.type}.{ps.name}: ${var.name} is a {var.kind} variable; "
                        "this parameter is fixed when the strategy starts, so it needs a "
                        "constant or input variable",
                        node_id=nid,
                        port=ps.name,
                    )
                elif ps.ref == "static" and _param_in_use(node.type, p, ps.name):
                    consumers.append((var, nid, ps))
        if node.type == "get_variable" and "variable" in p:
            var = lookup(p["variable"], nid, port="variable")
            if var is not None:
                res.getters[nid] = var.name
        if node.type == "calculus" and "expr" in p:
            try:
                parsed = expr.parse(p["expr"], inputs=expr.INPUT_NAMES)
            except expr.ExprError as exc:
                error("bad_expr", f"calculus: {exc}", node_id=nid, port="expr")
                continue
            res.exprs[nid] = parsed
        parsed = res.exprs.get(nid)
        if parsed is not None:
            for name in parsed.variables:
                lookup(name, nid, port="expr")

    # ---- circular references (only calculated variables can depend on other variables) -----
    deps: dict[str, list[str]] = {
        v.name: [n for n in v.parsed.variables if n in res.variables]
        for v in res.variables.values()
        if v.parsed is not None
    }
    state: dict[str, int] = {}  # 1 = on the stack, 2 = done
    reported: set[frozenset[str]] = set()

    def visit(name: str, path: list[str]) -> None:
        state[name] = 1
        path.append(name)
        for nxt in deps.get(name, ()):
            if state.get(nxt) == 1:
                cycle = path[path.index(nxt) :]
                key = frozenset(cycle)
                if key not in reported:
                    reported.add(key)
                    first = min(cycle, key=lambda n: res.variables[n].node_id)
                    shown = " -> ".join(f"${n}" for n in [*cycle, cycle[0]])
                    error(
                        "var_cycle",
                        f"circular variable references: {shown}",
                        node_id=res.variables[first].node_id,
                        port="expr",
                    )
            elif nxt not in state:
                visit(nxt, path)
        path.pop()
        state[name] = 2

    for name in sorted(deps):
        if name not in state:
            visit(name, [])
    if reported:
        res.cyclic = True
        # the cycle is reported once, precisely; keep it out of the generic graph-cycle check
        res.implicit = [(s, d) for s, d in res.implicit if not (s in by_node and d in by_node)]

    # ---- Calculus wiring and output type ----------------------------------------------------
    for nid in sorted(nodes):
        if nodes[nid].type != "calculus" or nid not in res.exprs:
            continue
        parsed = res.exprs[nid]
        for port in expr.INPUT_NAMES:
            wired = (nid, port) in driven
            if port in parsed.inputs and not wired:
                error(
                    "missing_input",
                    f"calculus: the expression uses {port} but input {port!r} is not connected",
                    node_id=nid,
                    port=port,
                )
            elif wired and port not in parsed.inputs:
                warn(
                    "unused_input",
                    f"calculus: input {port!r} is connected but the expression does not use it",
                    node_id=nid,
                    port=port,
                )
        for edge, edge_id in edges:
            if edge.source != nid:
                continue
            if edge.source_port == "value" and parsed.type != "number":
                error(
                    "expr_type",
                    "calculus: this expression is a comparison (true/false); wire its "
                    "'Signal' output, not 'Number'",
                    node_id=nid,
                    port="value",
                    edge_id=edge_id,
                )
            elif edge.source_port == "out" and parsed.type != "bool":
                error(
                    "expr_type",
                    "calculus: this expression is a number; wire its 'Number' output, or "
                    "compare it (for example 'a > b') to get a true/false 'Signal'",
                    node_id=nid,
                    port="out",
                    edge_id=edge_id,
                )

    # ---- ranges of constants / inputs read by parameters -----------------------------------
    for var, nid, ps in consumers:
        label = f"{nodes[nid].type}.{ps.name}"
        var.users.append(label)
        is_int = ps.type == "int"
        lo = float(ps.min) if ps.min is not None else -1e12
        hi = float(ps.max) if ps.max is not None else 1e12
        if var.kind == "constant":
            if is_int and var.value != int(var.value):
                error(
                    "var_range",
                    f"{label}: ${var.name} = {_fmt(var.value)} must be a whole number",
                    node_id=nid,
                    port=ps.name,
                )
            elif not lo <= var.value <= hi:
                error(
                    "var_range",
                    f"{label}: ${var.name} = {_fmt(var.value)} is outside {_fmt(lo)}..{_fmt(hi)}",
                    node_id=nid,
                    port=ps.name,
                )
        else:  # input
            var.eff_lo, var.eff_hi = max(var.eff_lo, lo), min(var.eff_hi, hi)
            var.eff_integer = var.eff_integer or is_int
    for var in res.variables.values():
        if var.kind != "input":
            continue
        where = f" (used by {', '.join(sorted(set(var.users)))})" if var.users else ""
        if var.eff_lo > var.eff_hi:
            error(
                "var_range",
                f"input ${var.name}: no value satisfies its bounds and the parameters that "
                f"use it{where}",
                node_id=var.node_id,
            )
        elif not var.eff_lo <= var.value <= var.eff_hi:
            error(
                "var_range",
                f"input ${var.name}: the default {_fmt(var.value)} is outside the allowed "
                f"{_fmt(var.eff_lo)}..{_fmt(var.eff_hi)}{where}",
                node_id=var.node_id,
            )
        elif var.eff_integer and var.value != int(var.value):
            error(
                "var_range",
                f"input ${var.name}: the default {_fmt(var.value)} must be a whole number{where}",
                node_id=var.node_id,
            )
    res.implicit = sorted(set(res.implicit))
    return res


def input_list(res: VarResult, used: set[str]) -> list[dict[str, Any]]:
    """
    The input parameters of the compiled strategy (input variables that feed an action), sorted
    by name: what the Backtest form and the Deploy wizard offer and what the API validates.
    """
    out = []
    for name in sorted(res.variables):
        var = res.variables[name]
        if var.kind == "input" and var.node_id in used:
            out.append(
                {
                    "name": name,
                    "default": var.value,
                    "min": var.eff_lo,
                    "max": var.eff_hi,
                    "integer": var.eff_integer,
                }
            )
    return out


def check_input_combination(raw_graph: Any, values: dict[str, float]) -> str | None:
    """
    Re-validate a graph with the given input values substituted (every input variable becomes a
    constant with its value) so every cross-parameter rule (MACD fast < slow, ranges, ...) is
    applied to the REAL values, not only to each value alone. Returns the first error or None.
    """
    import copy

    from .graph import analyze

    if not values or not isinstance(raw_graph, dict):
        return None
    doc = copy.deepcopy(raw_graph)
    for node in doc.get("nodes", []):
        if not isinstance(node, dict):
            continue
        params = node.get("params")
        if node.get("type") == "variable" and isinstance(params, dict):
            name = params.get("name")
            if params.get("kind") == "input" and name in values:
                params["kind"] = "constant"
                params["value"] = values[name]
    errors = analyze(doc).errors
    if errors:
        return "these input values do not work together: " + errors[0].message
    return None


def check_input_values(
    declared: list[dict[str, Any]], given: Any
) -> tuple[dict[str, float], str | None]:
    """
    Validate user-supplied input values against `declared` (see `input_list`). Returns the complete
    `{name: value}` (defaults filled in) and None, or `({}, message)`. Strict: no unknown names,
    booleans / strings / NaN / inf rejected, bounds and whole-number rules enforced.
    """
    if given is None:
        given = {}
    if not isinstance(given, dict):
        return {}, "inputs must be an object of name: number"
    known = {d["name"]: d for d in declared}
    unknown = sorted(str(k) for k in given if k not in known)
    if unknown:
        return {}, "unknown input(s): " + ", ".join(unknown)
    values: dict[str, float] = {}
    for name, d in known.items():
        raw = given.get(name, d["default"])
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return {}, f"input {name}: must be a number"
        try:
            value = float(raw)
        except OverflowError:  # an int too large for a float
            return {}, f"input {name}: number out of range"
        if value - value != 0.0:  # nan / inf
            return {}, f"input {name}: must be a finite number"
        if d["integer"] and value != int(value):
            return {}, f"input {name}: must be a whole number"
        if not d["min"] <= value <= d["max"]:
            return {}, f"input {name}: must be between {_fmt(d['min'])} and {_fmt(d['max'])}"
        values[name] = int(value) if d["integer"] else value
    return values, None
