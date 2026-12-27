"""
Patch 2.9: the backtest export bundle (`GET /api/backtests/{id}/export`) and the node index that maps
the columns of the block trace back to graph nodes.

The worker records the trace by the generated local names `o<index>_<port>` (`index` = position of the
node among the nodes that feed an action, in topological order, see the compiler's module docstring).
The API stores that node order with the run (`params.trace.node_order`, written at submit from the same
analysis the compiler uses), so a column can always be turned back into a node id, whatever the
compiler does later.
"""

from __future__ import annotations

import re
import time
from typing import Any

from .compiler import graph as graphlib
from .compiler.registry import NODE_SPECS

# Patch D67b: new bundles carry the new marker; bundles made before the rename carry the old one. Nothing in
# the lab reads a bundle back today; whatever reads one later must accept both (never remove the old entry).
FORMAT = "zevs-backtest-export"
OLD_FORMAT = "nautilus-backtest-export"
ACCEPTED_FORMATS = (FORMAT, OLD_FORMAT)
FORMAT_VERSION = 1
COLUMN_RE = re.compile(r"^o(\d+)_([A-Za-z0-9_]+)$")


def clean(value: Any) -> Any:
    """
    The same document with every NaN / infinity replaced by None (strict JSON has neither).
    """
    if isinstance(value, float):
        return value if value - value == 0.0 else None
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    return value


def node_order(raw_graph: Any) -> list[str]:
    """
    The node ids in the order the generated code numbers them (`o<index>_<port>`); [] if the graph
    does not analyse.
    """
    analysis = graphlib.analyze(raw_graph)
    if not analysis.ok:
        return []
    return [nid for nid in analysis.order if nid in analysis.used]


def safe_filename_part(text: str | None) -> str:
    """
    A file-name-safe form of a strategy name (letters, digits, `.`, `_`, `-`).
    """
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", text or "").strip("-.")
    return cleaned[:40] or "backtest"


def export_filename(strategy_name: str | None, job_id: str) -> str:
    return f"{safe_filename_part(strategy_name)}-{safe_filename_part(job_id)}.backtest.json"


def column_index(
    graph_doc: dict[str, Any] | None, order: list[str], columns: list[str]
) -> list[dict[str, Any]]:
    """
    For every trace column: the node id, type, label and port it carries.
    """
    nodes = {n.get("id"): n for n in (graph_doc or {}).get("nodes", [])}
    out: list[dict[str, Any]] = []
    for name in columns:
        m = COLUMN_RE.match(name)
        item: dict[str, Any] = {"column": name, "node_id": None, "type": None, "label": None}
        if m:
            idx, port = int(m.group(1)), m.group(2)
            item["port"] = port
            if idx < len(order):
                node = nodes.get(order[idx], {})
                item["node_id"] = order[idx]
                item["type"] = node.get("type")
                item["label"] = node.get("label") or (
                    NODE_SPECS[node["type"]].label if node.get("type") in NODE_SPECS else None
                )
        out.append(item)
    return out


def action_index(
    graph_doc: dict[str, Any] | None, order: list[str], columns: list[str]
) -> list[dict[str, Any]]:
    """
    The action blocks with the trace column that feeds each of their inputs, so a reader can tell
    which condition drove which action.
    """
    if not graph_doc:
        return []
    pos = {nid: i for i, nid in enumerate(order)}
    have = set(columns)
    edges: dict[tuple[str, str], tuple[str, str]] = {
        (e.get("target"), e.get("target_port")): (e.get("source"), e.get("source_port"))
        for e in graph_doc.get("edges", [])
    }
    out = []
    for n in graph_doc.get("nodes", []):
        spec = NODE_SPECS.get(n.get("type"))
        if spec is None or spec.category != "action" or n.get("id") not in pos:
            continue
        inputs: dict[str, Any] = {}
        for port in spec.inputs:
            src = edges.get((n["id"], port.name))
            if src is None:
                continue
            col = f"o{pos[src[0]]}_{src[1]}" if src[0] in pos else None
            inputs[port.name] = {
                "node_id": src[0],
                "port": src[1],
                "column": col if col in have else None,
            }
        out.append(
            {
                "node_id": n["id"],
                "type": n["type"],
                "label": n.get("label") or spec.label,
                "params": n.get("params", {}),
                "inputs": inputs,
            }
        )
    return out


def drawdown_series(equity: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Drawdown of the stored (thinned) equity curve: below the running maximum, absolute and in percent.
    """
    peak = None
    out = []
    for p in equity:
        v = p.get("v")
        if not isinstance(v, (int, float)):
            continue
        peak = v if peak is None or v > peak else peak
        dd = v - peak
        out.append(
            {
                "t": p.get("t"),
                "dd": round(dd, 8),
                "dd_pct": round(dd / peak * 100.0, 6) if peak else 0.0,
            }
        )
    return out


def link_trades(
    trades: list[dict[str, Any]], trace: dict[str, Any] | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    `(trades with entry_snapshot / exit_snapshot indexes, the list of those links)`.
    """
    if not trace:
        return [{**t, "entry_snapshot": None, "exit_snapshot": None} for t in trades], []
    by_order = {s.get("order_id"): i for i, s in enumerate(trace.get("snapshots", []))}
    links = {
        link.get("trade_id"): link for link in trace.get("links", []) if isinstance(link, dict)
    }
    out, pairs = [], []
    for t in trades:
        item = dict(t)
        link = links.get(t.get("id"), {})
        entry = by_order.get(link.get("entry_order_id"))
        exit_ = by_order.get(link.get("exit_order_id"))
        item["entry_snapshot"] = entry
        item["exit_snapshot"] = exit_
        out.append(item)
        pairs.append({"trade_id": t.get("id"), "entry": entry, "exit": exit_})
    return out, pairs


def trace_section(
    trace: dict[str, Any] | None,
    graph_doc: dict[str, Any] | None,
    order: list[str],
    why_not: str,
) -> dict[str, Any]:
    if not trace:
        return {"available": False, "reason": why_not}
    columns = [c for c in trace.get("columns", []) if isinstance(c, str)]
    section: dict[str, Any] = {
        "available": True,
        "time": trace.get("time"),
        "snapshot_bars": trace.get("snapshot_bars"),
        "bars_evaluated": trace.get("bars_evaluated"),
        "how_to_read": (
            "A row is [t, v0, v1, ...]: t = close time of the bar (unix seconds; the chart bars above "
            "use the OPEN time), then one value per entry of `columns`, in that order (null = the "
            "block had no value yet). `column_index` names the node, type and port of each column. "
            "A snapshot freezes the rows of the last bars evaluated when an order was first filled. "
            "For a market order (`fill_bar_in_rows` true) the LAST row is the bar on which the "
            "strategy decided and `ts` is that bar's close. For a resting or level order (stop loss, "
            "take profit, trailing, limit / stop entry; `fill_bar_in_rows` false) the last row is the "
            "last bar evaluated BEFORE the fill: the fill happened during the next bar, which is "
            "not in the rows. `ev` lists, per row position, what the action blocks did on that bar "
            "(enter / exit / partial_close / reverse / cancel_orders / place_rest with result "
            "submitted | skipped | not_submitted and the reason, and skip events). `trade_snapshots` "
            "ties trades to snapshots. Order fills are not stored one by one in the result: the "
            "first fill of each order is in its snapshot (qty, px, side, ts). Multi-timeframe "
            "graphs: a block of a slower timeframe shows the value of its last CLOSED bar "
            "(the value the strategy used on that trigger bar). Rows are the bars of the requested "
            "period only: the warm-up history before it (native klines, historical bars) feeds the "
            "blocks but is never a row (`warmup_rows` counts those evaluations)."
        ),
        "columns": columns,
        "column_index": column_index(graph_doc, order, columns),
        "actions": action_index(graph_doc, order, columns),
        "snapshots": trace.get("snapshots", []),
        "snapshots_dropped": trace.get("snapshots_dropped", 0),
        "recorder_errors": trace.get("recorder_errors", 0),
        "full": trace.get("full"),
    }
    return section


def build_export(
    *,
    job: dict[str, Any],
    result: dict[str, Any],
    trace: dict[str, Any] | None,
    graph_doc: dict[str, Any] | None,
    strategy_name: str | None,
    compiler_version_now: int,
) -> dict[str, Any]:
    """
    The export document. Everything comes from what was stored for the run; nothing is recomputed
    except the drawdown series of the stored equity curve.
    """
    params = job.get("params") or {}
    summary = result.get("summary") or {}
    topts = params.get("trace") or {}
    order = [x for x in topts.get("node_order", []) if isinstance(x, str)]
    if trace:
        trace_why = ""
    elif not params.get("trace"):
        trace_why = "this run was made before the block trace existed (Patch 2.9) or is custom code"
    elif job.get("source") == "custom":
        trace_why = "custom code has no blocks to trace"
    else:
        trace_why = "no trace was recorded for this run"
    trades, trade_snapshots = link_trades(result.get("trades", []), trace)
    equity = result.get("equity") or []
    meta = result.get("meta") or {}
    by_side = result.get("by_side")
    doc = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "backtest": {
            "id": job.get("id"),
            "name": job.get("name"),
            "source": job.get("source"),
            "state": job.get("state"),
            "created_at": job.get("created_at"),
            "finished_at": job.get("finished_at"),
            "strategy": {
                "id": job.get("strategy_id"),
                "name": strategy_name,
                "version": job.get("strategy_version"),
            },
            "graph_sha256": params.get("graph_sha256"),
            "code_sha256": job.get("code_sha256"),
            "compiler_version": params.get("compiler_version"),
            "compiler_version_now": compiler_version_now,
            "instrument_id": params.get("instrument_id") or meta.get("instrument_id"),
            "bar_type": params.get("bar_type") or meta.get("bar_type"),
            "period": {
                "requested_start": params.get("start"),
                "requested_end": params.get("end"),
                "first_bar": summary.get("period_start"),
                "last_bar": summary.get("period_end"),
                "bars": summary.get("bars"),
            },
            "starting_balance": params.get("starting_balance"),
            "leverage": params.get("leverage"),
            "fees": {"maker": params.get("maker_fee"), "taker": params.get("taker_fee")},
            "fill_model": params.get("fill_model"),
            # Patch D64: the mode the run RAN in, and for a realistic one the slippage and what the run counted
            "mode": job.get("mode") or "fast",
            **(
                {
                    "slippage_bps": meta.get("slippage_bps") or params.get("slippage_bps"),
                    "realistic": meta.get("realistic"),
                }
                if job.get("mode") == "realistic"
                else {}
            ),
            "options": params.get("options"),
            "inputs": params.get("inputs") or {},
            "trace_options": {
                k: v for k, v in topts.items() if k in ("snapshot_bars", "full", "cap_rows")
            },
            "elapsed_secs": meta.get("elapsed_secs"),
        },
        "graph": graph_doc,
        "summary": summary,
        "by_side": by_side,
        "equity": {
            "points": equity,
            "drawdown": drawdown_series(equity),
            "note": "mark-to-market equity at bar closes, thinned to at most 1500 points",
        },
        "engine_stats": result.get("nautilus"),
        "margin": result.get("margin"),
        "skipped_entries": result.get("skipped_entries"),
        "warnings": result.get("warnings"),
        "chart": {
            "bars": result.get("bars"),
            "bars_downsampled": result.get("bars_downsampled"),
            "markers": result.get("markers"),
            "note": "bars: t = open time (unix s); markers: entries / exits",
        },
        "trades": trades,
        "orders": result.get("orders", []),
        "trade_snapshots": trade_snapshots,
        "trace": trace_section(trace, graph_doc, order, trace_why),
    }
    return clean(doc)  # type: ignore[no-any-return]
