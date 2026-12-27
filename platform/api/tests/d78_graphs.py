"""
Patch D78: graphs whose telemetry block table is as large as a table can be (80 tracked outputs), built only
from the real node catalog and compiled by the real compiler.

* `wide_like()`   an invented wide strategy (volume profile, SMA, ATR, highest highs, a lowest low,
                  Bollinger bands, EMA, a Kronos forecast and many Calculus blocks; Close position / Limit
                  entry / Log only actions): 80 tracked outputs.
* `largest()`     the largest table a graph can make from the catalog: 80 Calculus blocks (40 signals and 40
                  numbers, three wires each, 80 rows) and 100 Stop / Limit entry actions.
"""

from __future__ import annotations

from typing import Any

SRC = {
    "id": "src",
    "type": "bars",
    "params": {"instrument_id": "BTCUSDT-LINEAR.BYBIT", "interval": "1-MINUTE"},
}


def _edge(a: str, ap: str, b: str, bp: str) -> dict[str, str]:
    return {"source": a, "source_port": ap, "target": b, "target_port": bp}


def _tail(nodes: list[dict[str, Any]], edges: list[dict[str, str]], *, name: str) -> dict[str, Any]:
    nodes.append(
        {"id": "size", "type": "position_size", "params": {"mode": "fixed_qty", "qty": 0.01}}
    )
    nodes.append({"id": "maxpos", "type": "max_position", "params": {"qty": 0.02}})
    return {"schema_version": 1, "name": name, "nodes": nodes, "edges": edges}


def wide_like(calculus: int = 60, actions: int = 11) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = [SRC, {"id": "px", "type": "price", "params": {"field": "close"}}]
    edges = [_edge("src", "bar", "px", "bar")]
    nodes.append(
        {
            "id": "vp",
            "type": "volume_profile_poc",
            "params": {
                "mode": "session",
                "session": "week",
                "bin_ticks": 245,
                "value_area_pct": 66.0,
            },
        }
    )
    edges.append(_edge("src", "bar", "vp", "bar"))
    for nid, kind, params in (
        ("sma", "sma", {"period": 55}),
        ("atr", "atr", {"period": 11}),
        ("hi1", "highest", {"period": 32, "window": "previous"}),
        ("hi2", "highest", {"period": 96, "window": "previous"}),
        ("lo", "lowest", {"period": 60, "window": "previous"}),
        ("bb", "bollinger", {"period": 30, "k": 1.8}),
        ("ema", "ema", {"period": 34}),
    ):
        nodes.append({"id": nid, "type": kind, "params": params})
        edges.append(
            _edge("src", "bar", nid, "bar")
            if kind in ("atr", "highest", "lowest")
            else _edge("px", "value", nid, "input")
        )
    nodes.append(
        {
            "id": "kr",
            "type": "kronos_forecast",
            "params": {"lookback": 96, "horizon": 6, "samples": 1, "seed": 11, "every_n": 3},
        }
    )
    edges.append(_edge("src", "bar", "kr", "bar"))
    # every indicator feeds a Calculus block (a block that feeds no action is dropped by the compiler)
    feed = [
        ("vp", "poc"), ("vp", "vah"), ("vp", "val"), ("vp", "dist"), ("vp", "prev_poc"),
        ("vp", "prev_vah"), ("vp", "prev_val"), ("sma", "value"), ("atr", "value"),
        ("hi1", "value"), ("hi2", "value"), ("lo", "value"), ("bb", "upper"), ("bb", "mid"),
        ("bb", "lower"), ("ema", "value"), ("kr", "close"), ("kr", "high"), ("kr", "low"),
        ("kr", "pct"), ("kr", "spread"), ("px", "value"),
    ]  # fmt: skip
    for i in range(calculus):
        nid = f"calc{i}"
        expr = "a > b + c"
        nodes.append({"id": nid, "type": "calculus", "params": {"expr": expr}})
        for j, port in enumerate("abc"):
            node, out = feed[(i + j) % len(feed)]
            edges.append(_edge(node, out, nid, port))
        if i:  # the signals are joined in a chain, and the last join feeds every action
            nodes.append({"id": f"or{i}", "type": "or", "params": {}})
            edges += [
                _edge(f"calc{i}", "out", f"or{i}", "a"),
                _edge("calc0" if i == 1 else f"or{i - 1}", "out", f"or{i}", "b"),
            ]
    for i in range(actions):
        kind = ("close_position", "limit_entry", "log_only")[i % 3]
        nid = f"act{i}"
        params: dict[str, Any] = {}
        if kind == "limit_entry":
            params = {"side": "buy"}
        nodes.append({"id": nid, "type": kind, "params": params})
        edges.append(_edge(f"or{calculus - 1}", "out", nid, "when"))
        if kind == "limit_entry":
            edges += [_edge("size", "size", nid, "size"), _edge("ema", "value", nid, "price")]
    return _tail(nodes, edges, name="D78 wide")


def largest(calculus: int = 80, actions: int = 100) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = [SRC, {"id": "px", "type": "price", "params": {"field": "close"}}]
    edges = [_edge("src", "bar", "px", "bar")]
    last = "px"
    for i in range(calculus):  # even: a signal (the `out` row), odd: a number (the `value` row)
        nid = f"calc{i}"
        number = i % 2 == 1
        expr = "a - b + c" if number else "a > b + c"
        nodes.append({"id": nid, "type": "calculus", "params": {"expr": expr}})
        edges += [
            _edge(last, "value", nid, "a"),
            _edge("px", "value", nid, "b"),
            _edge(last, "value", nid, "c"),
        ]
        if number:
            last = nid
    for i in range(actions):
        nid = f"act{i}"
        nodes.append({"id": nid, "type": "stop_entry", "params": {"side": "buy"}})
        j = i % (calculus // 2)
        edges += [
            _edge(f"calc{2 * j}", "out", nid, "when"),
            _edge("size", "size", nid, "size"),
            _edge(f"calc{2 * j + 1}", "value", nid, "level"),
        ]
    return _tail(nodes, edges, name="D78 largest table")
