"""
Patch 2.6: Direction blocks (branch and bias).

Four blocks, self-contained here (the rest of the compiler only has one-line hooks):

    direction  (category "direction")  starts a branch, Long or Short; optional `bias` input
    filter     (category "direction")  lets the branch through only while its bool `when` is true
    enter      (category "action")     ends the branch and opens a position in its direction
    bias       (category "direction")  outputs which directions are allowed right now

Two new port types:

    branch   `direction.branch` -> `filter.branch` (out: `filter.out`) -> ... -> `enter.branch`. A branch is a plain chain: an
             input takes one edge, so every Filter / Enter belongs to exactly one Direction. One output
             may feed several Filters / Enters (two entries off the same Direction), each of them is its
             own branch.
    bias     `bias.out` -> `direction.bias` / `market_buy.bias` / `market_sell.bias` (all optional).
             At run time it is a pair `(long_allowed, short_allowed)` of plain bools, never None.

Compile mapping (exact). An `enter` node becomes the same action a Market buy / Market sell is:

    if <f1.when> is True and <f2.when> is True and ... [and <bias>[0|1]]:
        self._enter(OrderSide.BUY|SELL, <size>, close_opposite, allow_add, price)

with f1, f2 ... the Filters from the Direction to the Enter, in that order. This is the AND of the
conditions wired into a Market buy / sell (`None` = "no value yet" is never true, so a filter whose
input has no value blocks the branch, exactly as the AND block gives no signal). The action sort
order (Close position first, then by node id), the one entry per bar rule, the cooldown, Max position,
the netting / reversal logic and the exit-in-progress gating are those of `_enter`, shared with
Market buy / sell. Conflicts on one bar are therefore decided like two classic market blocks: the
action with the smaller node id that actually opens an order wins, later entries of that bar are
skipped.

Bias at run time: `long_allowed = (long is True)`; `short_allowed = (short is True)` when the optional
`short` input is wired, else `(long is False)` (the opposite of Long). A bias input with no value
therefore allows neither direction (the conservative behaviour: no entry while the trend is unknown).
Direction Long needs `long_allowed`, Direction Short needs `short_allowed`; Market buy needs
`long_allowed`, Market sell needs `short_allowed`. A bias only gates entries; exits are untouched.
"""

from __future__ import annotations

from typing import Any

DIRECTION = "direction"
FILTER = "filter"
ENTER = "enter"
BIAS = "bias"
TYPES: frozenset[str] = frozenset({DIRECTION, FILTER, ENTER, BIAS})
BRANCH_TYPES: frozenset[str] = frozenset({DIRECTION, FILTER})
# actions that submit entry orders (the registry's Market buy / sell and the new Enter)
BIAS_ACTIONS = {"market_buy": 0, "market_sell": 1}  # index into the (long, short) pair
SIDES = ("long", "short")
CATEGORY = "direction"


def build_nodes(node_spec: Any, param_spec: Any, port_spec: Any) -> tuple[Any, ...]:
    """
    The registry specs of the pack (`registry.py` passes its `NodeSpec`, `ParamSpec`, `PortSpec`).
    """
    return (
        node_spec(
            DIRECTION,
            CATEGORY,
            "Direction",
            "Starts a trade branch that can only go Long or only Short. Connect its Branch "
            "output through Filters to an Enter block.",
            params=(
                param_spec(
                    "side",
                    "enum",
                    "Side",
                    "long",
                    choices=SIDES,
                    description="The direction every position opened by this branch takes.",
                ),
            ),
            inputs=(port_spec("bias", "bias", "Bias", required=False),),
            outputs=(port_spec("branch", "branch", "Branch"),),
        ),
        node_spec(
            FILTER,
            CATEGORY,
            "Filter",
            "Lets the branch through only while the condition is true. Chain several Filters "
            "to require all of them.",
            inputs=(
                port_spec("branch", "branch", "Branch"),
                port_spec("when", "bool", "Only when"),
            ),
            outputs=(port_spec("out", "branch", "Branch"),),
        ),
        node_spec(
            ENTER,
            "action",
            "Enter",
            "Ends a branch: opens a position in the branch's direction when every Filter is "
            "true, sized by a Position size block.",
            params=(
                param_spec(
                    "close_opposite",
                    "bool",
                    "Close opposite first",
                    True,
                    description="Close an open position of the other direction before entering.",
                ),
                param_spec(
                    "allow_add",
                    "bool",
                    "Allow adding",
                    False,
                    description="Also enter while already in the branch's direction "
                    "(bounded by Max position).",
                ),
            ),
            inputs=(
                port_spec("branch", "branch", "Branch"),
                port_spec("size", "size", "Size"),
            ),
        ),
        node_spec(
            BIAS,
            CATEGORY,
            "Bias",
            "Says which direction is allowed, for example price above the EMA 200 means Long "
            "only. Connect it to a Direction block or to Market buy / sell.",
            inputs=(
                port_spec("long", "bool", "Long allowed when"),
                port_spec("short", "bool", "Short allowed when", required=False),
            ),
            outputs=(port_spec("out", "bias", "Bias"),),
        ),
    )


# ---- validation --------------------------------------------------------------------------------
def input_message(kind: str, node_type: str, node_id: str, port: str) -> str | None:
    """
    A clearer message for the branch ports; `kind` is "missing" (required input not connected) or
    "multiple" (a second connection to an input). None for every other port.
    """
    if port != "branch" or node_type not in (FILTER, ENTER):
        return None
    name = "Filter" if node_type == FILTER else "Enter"
    if kind == "missing":
        if node_type == FILTER:
            return (
                f"Filter {node_id!r} is not part of a branch: connect its Branch input to a "
                "Direction block or to another Filter"
            )
        return (
            f"Enter {node_id!r} has no branch: connect its Branch input to a Direction block "
            "or to a Filter"
        )
    return (
        f"{name} {node_id!r}: a branch input can only be fed by one block, and its Branch "
        "input already has a connection (use one Enter per Direction, or chain the Filters)"
    )


def structure_issues(
    types: dict[str, str],
    edges: list[tuple[str, str, str, str, str | None]],
) -> list[tuple[str, str, str, str | None, str | None, str | None]]:
    """
    Whole-graph branch rules. `types` maps node id -> node type, `edges` holds the VALID edges as
    `(source, source_port, target, target_port, edge_id)`. Returns `Issue` argument tuples
    `(severity, code, message, node_id, port, edge_id)`.

    * every Direction / Filter must lead to an Enter (a branch that stops at a Filter or Direction
      does nothing);
    * every Filter / Enter must trace back to a Direction (cycles are reported by the generic cycle
      check; a Filter ring without a Direction is reported as not part of a branch too).
    """
    issues: list[tuple[str, str, str, str | None, str | None, str | None]] = []
    feeds: dict[str, list[str]] = {}
    driver: dict[str, str] = {}
    for src, sport, dst, dport, _eid in edges:
        if dport == "branch":  # a branch input; the type check already ran
            feeds.setdefault(src, []).append(dst)
            driver[dst] = src
    for nid in sorted(types):
        t = types[nid]
        if t in BRANCH_TYPES and not feeds.get(nid):
            if t == DIRECTION:
                message = (
                    f"Direction {nid!r} starts a branch that never reaches an Enter block: "
                    "connect its Branch output to a Filter or an Enter block"
                )
            else:
                message = (
                    f"Filter {nid!r} leads nowhere: its branch never reaches an Enter block "
                    "(connect its Branch output to another Filter or to an Enter block)"
                )
            issues.append(
                (
                    "error",
                    "branch_no_enter",
                    message,
                    nid,
                    "branch" if t == DIRECTION else "out",
                    None,
                )
            )
        if t in (FILTER, ENTER) and nid in driver:
            cur, seen = nid, set()
            while cur in driver and cur not in seen:
                seen.add(cur)
                cur = driver[cur]
            if cur in seen:  # a ring of Filters: no Direction at its start (an open end is reported
                # as a missing input by the generic check)
                name = "Filter" if t == FILTER else "Enter"
                issues.append(
                    (
                        "error",
                        "branch_no_direction",
                        f"{name} {nid!r} is not part of a branch: following its Branch input "
                        "back never reaches a Direction block",
                        nid,
                        "branch",
                        None,
                    )
                )
    biased = {dst for src, _sp, dst, dp, _e in edges if dp == "bias"}
    for nid in sorted(types):  # a Direction straight into an Enter has no condition at all
        if types[nid] == ENTER and types.get(driver.get(nid, "")) == DIRECTION:
            every = "every bar its bias allows" if driver[nid] in biased else "every bar"
            issues.append(
                (
                    "warning",
                    "branch_no_filter",
                    f"Enter {nid!r} follows a Direction directly with no Filter, so it enters on "
                    f"{every} (add a Filter with the entry condition)",
                    nid,
                    "branch",
                    None,
                )
            )
    return issues


# ---- compile -----------------------------------------------------------------------------------
def trace_branch(
    enter_id: str,
    types: dict[str, str],
    edge_to: dict[tuple[str, str], tuple[str, str]],
) -> tuple[str, list[str]]:
    """
    Walk an Enter's branch back to its Direction: `(direction_id, [filter ids, Direction side first])`.
    Only valid (acyclic) graphs are passed in.
    """
    filters: list[str] = []
    cur = edge_to[(enter_id, "branch")][0]
    while types[cur] == FILTER:
        filters.append(cur)
        cur = edge_to[(cur, "branch")][0]
    filters.reverse()
    return cur, filters


def bias_lines(out_var: str, long_var: str, short_var: str | None) -> list[str]:
    """
    The per-bar statement of a Bias block: `(long_allowed, short_allowed)`.
    """
    short = f"{short_var} is True" if short_var is not None else f"{long_var} is False"
    return [f"{out_var} = ({long_var} is True, {short})"]


def action_test(
    node_type: str,
    node_id: str,
    types: dict[str, str],
    edge_to: dict[tuple[str, str], tuple[str, str]],
    params: dict[str, dict[str, Any]],
    input_var: Any,
    bias_var: Any,
) -> str:
    """
    The Python condition that fires an action. For every action except Enter and a Market buy / sell
    with a bias connected this is exactly `<when> is True`, as before. `params` maps node id ->
    clean parameters; `input_var(id, port)` / `bias_var(id)` give the generated variables.
    """
    if node_type == ENTER:
        direction_id, filters = trace_branch(node_id, types, edge_to)
        parts = [f"{input_var(f, 'when')} is True" for f in filters]
        if (direction_id, "bias") in edge_to:
            parts.append(f"{bias_var(direction_id)}[{SIDES.index(params[direction_id]['side'])}]")
        return " and ".join(parts) if parts else "True"
    test = f"{input_var(node_id, 'when')} is True"
    if node_type in BIAS_ACTIONS and (node_id, "bias") in edge_to:
        test += f" and {bias_var(node_id)}[{BIAS_ACTIONS[node_type]}]"
    return test


def enter_side(
    enter_id: str,
    types: dict[str, str],
    edge_to: dict[tuple[str, str], tuple[str, str]],
    params: dict[str, dict[str, Any]],
) -> str:
    """
    "BUY" for a Long branch, "SELL" for a Short one.
    """
    direction_id, _ = trace_branch(enter_id, types, edge_to)
    return "BUY" if params[direction_id]["side"] == "long" else "SELL"
