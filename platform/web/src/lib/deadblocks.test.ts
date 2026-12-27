import assert from "node:assert/strict";
import { test } from "node:test";
import { deadBlocks, deadBlocksCount, pruneBlocks, pruneNote, warmupChange, warmupText } from "./deadblocks.ts";
import type { Graph, Issue } from "./types.ts";

const node = (id: string, type: string, label?: string) => ({ id, type, params: {}, label });
const edge = (source: string, target: string) => ({ source, source_port: "out", target, target_port: "a" });
const warn = (node_id: string, code = "unused_node"): Issue => ({ severity: "warning", code, message: "x", node_id });

const graph: Graph = {
  schema_version: 1,
  name: "g",
  nodes: [node("src", "bars"), node("fast", "ema"), node("up", "crosses_above"), node("dn", "crosses_below", "Down"), node("buy", "market_buy"), node("sl", "stop_loss")],
  edges: [edge("src", "fast"), edge("fast", "up"), edge("fast", "dn"), edge("up", "buy")],
};

test("deadBlocks lists the blocks the compiler reported as not feeding an action, in graph order", () => {
  const dead = deadBlocks(graph, [warn("dn"), warn("fast", "other_warning"), { ...warn("src") }]);
  assert.deepEqual(dead.map((d) => d.id), ["dn"]); // the Bars block is never listed; other warning codes are not dead blocks
  assert.equal(dead[0].label, "Crosses below 'Down'");
  assert.equal(deadBlocks(graph, [warn("up"), warn("dn")]).map((d) => d.label).join(" | "), "Crosses above 'up' | Crosses below 'Down'");
});

test("deadBlocks is empty without warnings, without the node, or without a graph", () => {
  assert.deepEqual(deadBlocks(graph, []), []);
  assert.deepEqual(deadBlocks(graph, undefined), []);
  assert.deepEqual(deadBlocks(graph, [warn("gone")]), []);
  assert.deepEqual(deadBlocks(null, [warn("dn")]), []);
  assert.deepEqual(deadBlocks(graph, [{ severity: "warning", code: "unused_node", message: "x" }]), []); // no node id
});

test("pruneBlocks removes the blocks and every edge that touches them, and leaves the input alone", () => {
  const before = JSON.stringify(graph);
  const out = pruneBlocks(graph, ["dn"]);
  assert.equal(JSON.stringify(graph), before);
  assert.deepEqual(out.nodes.map((n) => n.id), ["src", "fast", "up", "buy", "sl"]);
  assert.deepEqual(out.edges.map((e) => `${e.source}>${e.target}`), ["src>fast", "fast>up", "up>buy"]);
  assert.equal(out.name, "g");
  assert.deepEqual(pruneBlocks(graph, []).nodes, graph.nodes);
});

test("the count and the version note are readable", () => {
  assert.equal(deadBlocksCount(1), "1 block is");
  assert.equal(deadBlocksCount(2), "2 blocks are");
  const dead = deadBlocks(graph, [warn("up"), warn("dn")]);
  assert.equal(pruneNote(dead), "Removed 2 unconnected blocks before a backtest: Crosses above 'up', Crosses below 'Down'");
  assert.equal(pruneNote(dead.slice(0, 1)), "Removed 1 unconnected block before a backtest: Crosses above 'up'");
});

test("warmupChange reports a shorter warm-up, a changed native warm-up, and nothing when equal or unknown", () => {
  assert.deepEqual(warmupChange({ warmup_bars: 503 }, { warmup_bars: 204 }), { from: 503, to: 204 });
  assert.equal(warmupChange({ warmup_bars: 50 }, { warmup_bars: 50 }), null);
  const slot = { slot: 2, interval: "1-HOUR", seconds: 3600, bars: 200 };
  const nat = (base_bars: number) => ({ enabled: true, base_bars, slots: [slot] });
  assert.deepEqual(warmupChange({ warmup_bars: 50, native_warmup: nat(500) }, { warmup_bars: 50, native_warmup: nat(54) }), { from: 500, to: 54 });
  assert.equal(warmupChange({ warmup_bars: 50, native_warmup: nat(54) }, { warmup_bars: 50, native_warmup: nat(54) }), null);
  assert.equal(warmupChange(undefined, { warmup_bars: 1 }), null);
  assert.equal(warmupChange({ warmup_bars: 1 }, null), null);
  assert.match(warmupText({ from: 503, to: 204 }), /from 503 to 204 bars, so the results can differ slightly/);
});
