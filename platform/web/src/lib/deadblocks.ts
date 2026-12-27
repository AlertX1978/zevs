// Patch 6.1b: blocks that feed no action. The compiler warns about them (`unused_node`: "does not feed
// any action and is ignored"), so a run never uses them; the Backtest page offers to remove them first.
// The compiler decides what is dead (standalone risk guards and `$name` variables that are read count as used);
// the Bars block is never listed, because every graph needs it.

import type { CompileInfo, Graph, Issue } from "./types";

export interface DeadBlock {
  id: string;
  type: string;
  /** "Crosses above 'up'" */
  label: string;
}

const UNUSED = "unused_node";

function typeName(type: string): string {
  const words = type.replace(/_/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** The blocks of `graph` the compiler reported as not feeding any action, in graph order. */
export function deadBlocks(graph: Pick<Graph, "nodes"> | null | undefined, warnings: Issue[] | null | undefined): DeadBlock[] {
  const ids = new Set((warnings ?? []).filter((w) => w.code === UNUSED && w.node_id).map((w) => w.node_id as string));
  if (ids.size === 0 || !graph) return [];
  return graph.nodes
    .filter((n) => ids.has(n.id) && n.type !== "bars")
    .map((n) => ({ id: n.id, type: n.type, label: `${typeName(n.type)} '${n.label || n.id}'` }));
}

/** A copy of the graph without those blocks and the edges that touch them. */
export function pruneBlocks<G extends Pick<Graph, "nodes" | "edges">>(graph: G, ids: readonly string[]): G {
  const gone = new Set(ids);
  return {
    ...graph,
    nodes: graph.nodes.filter((n) => !gone.has(n.id)),
    edges: graph.edges.filter((e) => !gone.has(e.source) && !gone.has(e.target)),
  };
}

/** "3 blocks are" / "1 block is" */
export function deadBlocksCount(n: number): string {
  return `${n} block${n === 1 ? " is" : "s are"}`;
}

/** The version note of the pruned copy. */
export function pruneNote(blocks: readonly DeadBlock[]): string {
  return `Removed ${blocks.length} unconnected block${blocks.length === 1 ? "" : "s"} before a backtest: ${blocks.map((b) => b.label).join(", ")}`.slice(0, 2000);
}

/**
 * Patch 6.1b: the compiler counts dead blocks in the warm-up (`warmup_bars`, `native_warmup`), so removing them can shorten the
 * warm-up history. That changes indicator start values (live starts, multi-timeframe backtests with native warm-up). Returns
 * the bars before and after when they differ, otherwise null (also when either side is unknown).
 */
export function warmupChange(before: CompileInfo | null | undefined, after: CompileInfo | null | undefined): { from: number; to: number } | null {
  if (!before || !after) return null;
  const a = before.warmup_bars;
  const b = after.warmup_bars;
  if (a !== undefined && b !== undefined && a !== b) return { from: a, to: b };
  const na = before.native_warmup;
  const nb = after.native_warmup;
  if (JSON.stringify(na ?? null) !== JSON.stringify(nb ?? null)) {
    return { from: na?.base_bars ?? a ?? 0, to: nb?.base_bars ?? b ?? 0 };
  }
  return null;
}

export function warmupText(c: { from: number; to: number }): string {
  return `Removing them shortens the warm-up history from ${c.from} to ${c.to} bars, so the results can differ slightly from this version's (mostly near the start of the range).`;
}
