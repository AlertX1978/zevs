// Conversion between the API graph document and React Flow nodes/edges.

import type { Edge } from "@xyflow/react";
import type { Graph, GraphEdge, GraphNode, NodeDef } from "@/lib/types";
import { GRAPH_SCHEMA_VERSION, PORT_COLOR, loadedParams, newEdgeId, portOf, type CanvasNode } from "../../lib/graph.ts";
import type { SNode } from "./StrategyNode";

export function autoLayout(nodes: GraphNode[], edges: GraphEdge[]): Map<string, { x: number; y: number }> {
  const depth = new Map<string, number>(nodes.map((n) => [n.id, 0]));
  for (let pass = 0; pass < nodes.length; pass++) {
    let changed = false;
    for (const e of edges) {
      const d = (depth.get(e.source) ?? 0) + 1;
      if (depth.has(e.target) && d > (depth.get(e.target) ?? 0) && d <= nodes.length) {
        depth.set(e.target, d);
        changed = true;
      }
    }
    if (!changed) break;
  }
  const connected = new Set<string>();
  for (const e of edges) {
    connected.add(e.source);
    connected.add(e.target);
  }
  const layers = new Map<number, string[]>();
  const loose: string[] = [];
  for (const n of nodes) {
    if (!connected.has(n.id) && edges.length > 0) {
      loose.push(n.id);
      continue;
    }
    const d = depth.get(n.id) ?? 0;
    layers.set(d, [...(layers.get(d) ?? []), n.id]);
  }
  const out = new Map<string, { x: number; y: number }>();
  let maxRows = 0;
  for (const [d, ids] of [...layers.entries()].sort((a, b) => a[0] - b[0])) {
    ids.forEach((id, i) => out.set(id, { x: d * 250, y: i * 135 }));
    maxRows = Math.max(maxRows, ids.length);
  }
  loose.forEach((id, i) => out.set(id, { x: i * 250, y: maxRows * 135 + 40 }));
  return out;
}

export function edgeStyleFor(nodes: CanvasNode[], source: string, port: string) {
  const t = portOf(nodes, source, port, "out")?.type;
  return { stroke: t ? PORT_COLOR[t] : "#566273", strokeWidth: 1.8 };
}

export function fromGraph(graph: Graph, defs: Map<string, NodeDef>, forceLayout = false): { nodes: SNode[]; edges: Edge[]; skipped: string[] } {
  const skipped: string[] = [];
  const known = graph.nodes.filter((n) => {
    if (defs.has(n.type)) return true;
    skipped.push(`${n.id} (${n.type})`);
    return false;
  });
  const needLayout = forceLayout || known.some((n) => !n.position);
  const layout = needLayout ? autoLayout(known, graph.edges) : null;
  const nodes: SNode[] = known.map((n) => {
    const def = defs.get(n.type)!;
    return {
      id: n.id,
      type: "strategy",
      position: layout?.get(n.id) ?? n.position ?? { x: 0, y: 0 },
      data: { def, params: { ...loadedParams(def), ...n.params }, label: n.label ?? null, issues: [] },
    };
  });
  const ids = new Set(nodes.map((n) => n.id));
  const edges: Edge[] = graph.edges
    .filter((e) => ids.has(e.source) && ids.has(e.target))
    .map((e) => ({
      id: e.id ?? newEdgeId(),
      source: e.source,
      sourceHandle: e.source_port,
      target: e.target,
      targetHandle: e.target_port,
      style: edgeStyleFor(nodes, e.source, e.source_port),
    }));
  return { nodes, edges, skipped };
}

export function toGraph(name: string, nodes: SNode[], edges: Edge[]): Graph {
  return {
    schema_version: GRAPH_SCHEMA_VERSION,
    name,
    nodes: nodes.map((n) => {
      const g: GraphNode = {
        id: n.id,
        type: n.data.def.id,
        params: n.data.params,
        position: { x: Math.round(n.position.x), y: Math.round(n.position.y) },
      };
      if (n.data.label) g.label = n.data.label;
      return g;
    }),
    edges: edges.map((e) => ({
      id: e.id,
      source: e.source,
      source_port: e.sourceHandle ?? "",
      target: e.target,
      target_port: e.targetHandle ?? "",
    })),
  };
}

/** signature of the logic only (no layout / labels), used to debounce live validation */
export function structSig(g: Graph): string {
  return JSON.stringify([
    g.nodes.map((n) => [n.id, n.type, n.params]),
    g.edges.map((e) => [e.source, e.source_port, e.target, e.target_port]),
  ]);
}
