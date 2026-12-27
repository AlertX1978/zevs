// Graph document helpers: ids, defaults, connection rules, templates, diffs.

import type { Category, Graph, GraphEdge, GraphNode, NodeDef, ParamDef, ParamValue, PortDef, PortRange, PortType } from "./types";
import { MARKET_BARS_ID, feedPortLabel } from "./feeds.ts";

export const GRAPH_SCHEMA_VERSION = 1;

export const CATEGORY_COLOR: Record<Category, string> = {
  source: "rgba(247,168,35,0.30)",
  variable: "rgba(255,196,102,0.30)",
  indicator: "rgba(94,170,255,0.28)",
  math: "rgba(86,214,214,0.28)",
  condition: "rgba(197,140,255,0.28)",
  logic: "rgba(120,130,255,0.26)",
  direction: "rgba(255,95,168,0.28)",
  action: "rgba(46,211,160,0.30)",
  risk: "rgba(255,93,115,0.28)",
};

export const CATEGORY_SOLID: Record<Category, string> = {
  source: "#f7a823",
  variable: "#ffc466",
  indicator: "#5eaaff",
  math: "#56d6d6",
  condition: "#c58cff",
  logic: "#7882ff",
  direction: "#ff5fa8",
  action: "#2ed3a0",
  risk: "#ff5d73",
};

export const PORT_COLOR: Record<PortType, string> = {
  bar: "#f7a823",
  series: "#5eaaff",
  bool: "#c58cff",
  size: "#b8e65c",
  branch: "#ff5fa8",
  bias: "#3fe0d0",
};

/** Whether a parameter applies given the node's other values (`show_if`, e.g. a variable's `expr` only for kind "calculated"). */
export function isActive(p: ParamDef, values: Record<string, ParamValue>, all: ParamDef[]): boolean {
  return Object.entries(p.show_if ?? {}).every(([k, allowed]) => allowed.includes((values[k] ?? all.find((d) => d.name === k)?.default) as ParamValue));
}

/** Patch 2.4d-1: the Bars block has up to four timeframes in fixed slots; slot k drives output port BARS_PORTS[k]. */
export const BARS_SLOT_PARAMS = ["interval", "interval_2", "interval_3", "interval_4"] as const;
export const BARS_PORTS = ["bar", "bar_2", "bar_3", "bar_4"] as const;

/** The timeframes a Bars block has selected, in slot order (slot 1 always has one). */
export function barsTimeframes(params: Record<string, ParamValue>): { slot: number; port: string; interval: string }[] {
  const out: { slot: number; port: string; interval: string }[] = [];
  BARS_SLOT_PARAMS.forEach((name, i) => {
    const v = params[name] ?? (i === 0 ? "1-MINUTE" : "");
    if (typeof v === "string" && v !== "") out.push({ slot: i + 1, port: BARS_PORTS[i], interval: v });
  });
  return out;
}

/**
 * Output ports a node shows. A Bars block shows only the ports of its selected timeframes, labelled with the
 * timeframe (one timeframe: the plain "Bar" port, as before); everything else shows its ports as declared.
 */
export function visibleOutputs(def: NodeDef, params: Record<string, ParamValue>): PortDef[] {
  if (def.id === MARKET_BARS_ID) {
    // Patch D45: a Market bars block labels every port with its coin and timeframe ("BTC · 1-HOUR"), even with one timeframe
    const inst = String(params.instrument_id ?? def.params.find((p) => p.name === "instrument_id")?.default ?? "");
    return barsTimeframes(params).flatMap((t) => {
      const port = def.outputs.find((p) => p.name === t.port);
      return port ? [{ ...port, label: feedPortLabel(inst, t.interval) }] : [];
    });
  }
  if (def.id !== "bars") return def.outputs;
  const tfs = barsTimeframes(params);
  if (tfs.length < 2) return def.outputs.filter((p) => p.name === "bar");
  const trigger = String(params.trigger_interval ?? "") || tfs[0].interval;
  return tfs.flatMap((t) => {
    const port = def.outputs.find((p) => p.name === t.port);
    return port ? [{ ...port, label: t.interval === trigger ? `${t.interval} ▸ trigger` : t.interval }] : [];
  });
}

export function defaultParams(def: NodeDef): Record<string, ParamValue> {
  const out: Record<string, ParamValue> = {};
  for (const p of def.params) out[p.name] = p.default;
  return out;
}

/** Patch 2.4a+: the params of a node loaded from a saved graph: a missing one takes `absent` (else `default`), so opening an old graph never changes what it does. */
export function loadedParams(def: NodeDef): Record<string, ParamValue> {
  const out: Record<string, ParamValue> = {};
  for (const p of def.params) out[p.name] = p.absent ?? p.default;
  return out;
}

export function newNodeId(type: string, existing: Iterable<string>): string {
  const used = new Set(existing);
  const base = type.slice(0, 34);
  if (!used.has(base)) return base;
  for (let i = 2; i < 1000; i++) {
    const id = `${base}${i}`;
    if (!used.has(id)) return id;
  }
  return `${base}_${Math.random().toString(36).slice(2, 7)}`;
}

export function newEdgeId(): string {
  return `e_${Math.random().toString(36).slice(2, 10)}`;
}

export interface ConnectionCheck {
  ok: boolean;
  reason?: string;
}

/**
 * A canvas node as the editor holds it. NOTE: the React Flow `type` of every node is the component
 * type ("strategy"); the domain definition (catalog entry: ports, params) lives in `data.def`.
 * Never look a canvas node up in the catalog by its React Flow `type`.
 */
export interface CanvasNode {
  id: string;
  data: { def: NodeDef; params?: Record<string, ParamValue> };
}

type EdgeLike = { source: string; target: string; sourceHandle?: string | null; targetHandle?: string | null };

/** Patch 2.4a: moving averages whose output scale follows their input, like EMA/SMA. */
const FOLLOW_INPUT = new Set(["wma", "hma", "dema", "ama"]);
/** ... of which only WMA and AMA stay inside a bounded input's range (HMA and DEMA can overshoot it). */
const FOLLOW_BOUNDED = new Set(["wma", "ama"]);

/**
 * Scale of the series on an output port, mirroring the compiler's `_scale_comparisons.scale_of`:
 * the `volume` price field has none; EMA/SMA/Bollinger follow their input (price -> price, bounded ->
 * bounded for EMA/SMA only, e.g. an EMA of an RSI is still 0-100); any other node uses its static range.
 */
export function resolveRange(
  nodes: CanvasNode[],
  edges: EdgeLike[],
  nodeId: string,
  port: string | null | undefined,
  seen: Set<string> = new Set(),
): { range: PortRange; label: string } | null {
  if (seen.has(nodeId)) return null;
  const node = nodes.find((n) => n.id === nodeId);
  const out = portOf(nodes, nodeId, port, "out");
  if (!node || !out?.range) return null;
  const id = node.data.def.id;
  const label = node.data.def.label;
  if (id === "price") return node.data.params?.field === "volume" ? null : { range: out.range, label };
  if (id === "ema" || id === "sma" || id === "bollinger" || FOLLOW_INPUT.has(id)) {
    const up = edges.find((e) => e.target === nodeId && e.targetHandle === "input");
    const src = up ? resolveRange(nodes, edges, up.source, up.sourceHandle, new Set(seen).add(nodeId)) : null;
    if (!src) return null;
    if (src.range.kind === "price") return { range: src.range, label };
    if (src.range.kind === "bounded" && id !== "bollinger" && (!FOLLOW_INPUT.has(id) || FOLLOW_BOUNDED.has(id))) return { range: src.range, label: `${label} of ${src.label}` };
    return null;
  }
  return { range: out.range, label };
}

/** Port definition of `port` on the node `nodeId` (an output when `dir` is "out", else an input). */
export function portOf(nodes: CanvasNode[], nodeId: string, port: string | null | undefined, dir: "out" | "in") {
  const def = nodes.find((n) => n.id === nodeId)?.data.def;
  return (dir === "out" ? def?.outputs : def?.inputs)?.find((p) => p.name === port);
}

/** Short tag for a bounded output range ("0–100" for RSI); null for ranges that need no tag. */
export function rangeTag(range: PortRange | undefined): string | null {
  return range && range.kind === "bounded" ? `${range.min}–${range.max}` : null;
}

/**
 * Inspector hint for a Constant node feeding a condition whose other input has a known scale
 * ("compared with RSI (0–100)"); null when there is nothing useful to say.
 */
export function constantScaleHint(
  nodes: CanvasNode[],
  edges: EdgeLike[],
  constantId: string,
): string | null {
  for (const out of edges.filter((e) => e.source === constantId)) {
    const other = edges.find((e) => e.target === out.target && e.targetHandle !== out.targetHandle);
    if (!other) continue;
    const resolved = resolveRange(nodes, edges, other.source, other.sourceHandle);
    if (!resolved) continue;
    const { range, label } = resolved;
    const tag = rangeTag(range);
    if (tag) return `compared with ${label} (${tag}): use a value on that scale, e.g. 30 or 70, not 0.3`;
    if (range.kind === "price") return `compared with ${label} (price units): use a value near the instrument price`;
  }
  return null;
}

/** Client-side mirror of the compiler's edge rules (the server validates again). */
export function checkConnection(
  nodes: CanvasNode[],
  edges: { source: string; target: string; sourceHandle?: string | null; targetHandle?: string | null }[],
  c: { source: string; target: string; sourceHandle?: string | null; targetHandle?: string | null },
): ConnectionCheck {
  if (c.source === c.target) return { ok: false, reason: "A node cannot connect to itself." };
  if (!nodes.some((n) => n.id === c.source) || !nodes.some((n) => n.id === c.target)) {
    return { ok: false, reason: "Unknown node." };
  }
  const out = portOf(nodes, c.source, c.sourceHandle, "out");
  const inp = portOf(nodes, c.target, c.targetHandle, "in");
  if (!out || !inp) return { ok: false, reason: "Unknown port." };
  if (out.type !== inp.type) return { ok: false, reason: `Type mismatch: ${out.type} output cannot feed a ${inp.type} input.` };
  if (edges.some((e) => e.target === c.target && e.targetHandle === c.targetHandle)) {
    return { ok: false, reason: "That input already has a connection (an input accepts exactly one edge)." };
  }
  // cycle: is `source` reachable from `target`?
  const adj = new Map<string, string[]>();
  for (const e of edges) adj.set(e.source, [...(adj.get(e.source) ?? []), e.target]);
  const stack = [c.target];
  const seen = new Set<string>();
  while (stack.length) {
    const cur = stack.pop()!;
    if (cur === c.source) return { ok: false, reason: "This connection would create a cycle." };
    if (seen.has(cur)) continue;
    seen.add(cur);
    stack.push(...(adj.get(cur) ?? []));
  }
  return { ok: true };
}

/** Starter graph: EMA 10/30 cross on BTCUSDT 1m with a position cap (places orders, backtest-ready). */
export function emaCrossTemplate(name = "EMA cross 10/30"): Graph {
  const n = (id: string, type: string, params: Record<string, ParamValue>, x: number, y: number): GraphNode => ({
    id,
    type,
    params,
    position: { x, y },
  });
  const e = (source: string, source_port: string, target: string, target_port: string): GraphEdge => ({
    id: `e_${source}_${target}_${target_port}`,
    source,
    source_port,
    target,
    target_port,
  });
  return {
    schema_version: GRAPH_SCHEMA_VERSION,
    name,
    nodes: [
      n("src", "bars", { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE" }, 0, 140),
      n("px", "price", { field: "close" }, 270, 140),
      n("fast", "ema", { period: 10 }, 520, 40),
      n("slow", "ema", { period: 30 }, 520, 240),
      n("up", "crosses_above", {}, 800, 20),
      n("dn", "crosses_below", {}, 800, 260),
      n("size", "position_size", { mode: "fixed_qty", qty: 0.01 }, 800, 480),
      n("buy", "market_buy", {}, 1080, 60),
      n("sell", "market_sell", {}, 1080, 300),
      n("maxpos", "max_position", { qty: 0.02 }, 1080, 540),
    ],
    edges: [
      e("src", "bar", "px", "bar"),
      e("px", "value", "fast", "input"),
      e("px", "value", "slow", "input"),
      e("fast", "value", "up", "a"),
      e("slow", "value", "up", "b"),
      e("fast", "value", "dn", "a"),
      e("slow", "value", "dn", "b"),
      e("up", "out", "buy", "when"),
      e("size", "size", "buy", "size"),
      e("dn", "out", "sell", "when"),
      e("size", "size", "sell", "size"),
    ],
  };
}

export function emptyGraph(name: string): Graph {
  return { schema_version: GRAPH_SCHEMA_VERSION, name, nodes: [], edges: [] };
}
