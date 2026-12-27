"""
Graphs of Patch D45 (supplementary coins) shared by the API and worker tests: small builders, no logic.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))
SOL = "SOLUSDT-LINEAR.BYBIT"
BTC = "BTCUSDT-LINEAR.BYBIT"
ETH = "ETHUSDT-LINEAR.BYBIT"
XRP = "XRPUSDT-LINEAR.BYBIT"
DOGE = "DOGEUSDT-LINEAR.BYBIT"


def n(nid: str, ntype: str, **params: Any) -> dict[str, Any]:
    return {"id": nid, "type": ntype, "params": params}


def e(src: str, sport: str, dst: str, dport: str) -> dict[str, Any]:
    return {"source": src, "source_port": sport, "target": dst, "target_port": dport}


def graph(nodes: list[dict[str, Any]], edges: list[dict[str, Any]], name: str = "d45") -> dict:
    return {"schema_version": 1, "name": name, "nodes": nodes, "edges": edges}


def golden(name: str) -> dict[str, Any]:
    return json.loads((GOLDEN / f"{name}.graph.json").read_text())


def acceptance() -> dict[str, Any]:
    return copy.deepcopy(golden("feeds_acceptance"))


def two_feeds() -> dict[str, Any]:
    return copy.deepcopy(golden("feeds_two"))


def tail(buy_when: tuple[str, str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    A fixed-size market buy fired by `buy_when` = (node, port), so a graph under test has an action.
    """
    nodes = [n("size", "position_size", mode="fixed_qty", qty=1), n("buy", "market_buy")]
    edges = [e(buy_when[0], buy_when[1], "buy", "when"), e("size", "size", "buy", "size")]
    return nodes, edges


def simple(
    *,
    main: str = SOL,
    main_intervals: dict[str, str] | None = None,
    feeds: dict[str, dict[str, Any]] | None = None,
    body: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None,
    when: tuple[str, str] = ("go", "out"),
) -> dict[str, Any]:
    """
    A main Bars block, the given Market bars blocks (`id -> params`) and a body of extra nodes and
    edges; the buy is fired by `when`.
    """
    nodes = [n("sol", "bars", instrument_id=main, **(main_intervals or {"interval": "1-MINUTE"}))]
    for nid, params in (feeds or {}).items():
        nodes.append(n(nid, "market_bars", **params))
    extra_nodes, extra_edges = body or ([], [])
    t_nodes, t_edges = tail(when)
    return graph([*nodes, *extra_nodes, *t_nodes], [*extra_edges, *t_edges])


def feed_ema_cond(feed_port: tuple[str, str], period: int = 3) -> tuple[list, list]:
    """
    price(close) of a Market bars port -> EMA -> greater_than(price, EMA) named `go`.
    """
    nodes = [
        n("px", "price", field="close"),
        n("ma", "ema", period=period),
        n("go", "greater_than"),
    ]
    edges = [
        e(feed_port[0], feed_port[1], "px", "bar"),
        e("px", "value", "ma", "input"),
        e("px", "value", "go", "a"),
        e("ma", "value", "go", "b"),
    ]
    return nodes, edges
