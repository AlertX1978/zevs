// Port round-trip: the graph document that gets saved/compiled (toGraph) must carry exactly the
// ports the graph was loaded with (fromGraph). A comparator input A swapped with B (or `when` with
// `size`) would silently invert a trading signal, so every edge's ports are asserted, in both orders.

import assert from "node:assert/strict";
import { test } from "node:test";
import { fromGraph, toGraph } from "./convert.ts";
import { defaultParams } from "../../lib/graph.ts";
import type { Graph, GraphEdge, NodeDef, PortDef } from "../../lib/types.ts";

const port = (name: string, type: PortDef["type"]): PortDef => ({ name, label: name.toUpperCase(), type, required: true });
const def = (id: string, inputs: PortDef[], outputs: PortDef[]): NodeDef => ({
  id,
  category: "condition",
  label: id,
  params: [],
  inputs,
  outputs,
  singleton: false,
});

const defs = new Map<string, NodeDef>(
  [
    def("constant", [], [port("value", "series")]),
    def("ema", [port("input", "series")], [port("value", "series")]),
    def("crosses_above", [port("a", "series"), port("b", "series")], [port("out", "bool")]),
    def("greater_than", [port("a", "series"), port("b", "series")], [port("out", "bool")]),
    def("and", [port("a", "bool"), port("b", "bool")], [port("out", "bool")]),
    def("or", [port("a", "bool"), port("b", "bool")], [port("out", "bool")]),
    def("position_size", [], [port("size", "size")]),
    def("market_buy", [port("when", "bool"), port("size", "size")], []),
  ].map((d) => [d.id, d]),
);

const node = (id: string, type: string) => ({ id, type, params: {}, position: { x: 0, y: 0 } });
const edge = (id: string, source: string, source_port: string, target: string, target_port: string): GraphEdge => ({
  id,
  source,
  source_port,
  target,
  target_port,
});

function graphOf(edges: GraphEdge[]): Graph {
  return {
    schema_version: 1,
    name: "t",
    nodes: [
      node("k1", "constant"),
      node("k2", "constant"),
      node("e1", "ema"),
      node("x", "crosses_above"),
      node("gt", "greater_than"),
      node("and1", "and"),
      node("or1", "or"),
      node("sz", "position_size"),
      node("buy", "market_buy"),
    ],
    edges,
  };
}

const norm = (edges: GraphEdge[]) =>
  edges.map((e) => `${e.source}.${e.source_port}>${e.target}.${e.target_port}`).sort();

// every 2-input node wired on both inputs, plus market_buy when/size
const base: GraphEdge[] = [
  edge("1", "k1", "value", "x", "a"),
  edge("2", "k2", "value", "x", "b"),
  edge("3", "k1", "value", "gt", "a"),
  edge("4", "k2", "value", "gt", "b"),
  edge("5", "x", "out", "and1", "a"),
  edge("6", "gt", "out", "and1", "b"),
  edge("7", "x", "out", "or1", "a"),
  edge("8", "gt", "out", "or1", "b"),
  edge("9", "and1", "out", "buy", "when"),
  edge("10", "sz", "size", "buy", "size"),
];

function roundTrip(g: Graph): Graph {
  const r = fromGraph(g, defs);
  assert.deepEqual(r.skipped, []);
  return toGraph(g.name, r.nodes, r.edges);
}

test("every edge keeps its source and target port through fromGraph -> toGraph", () => {
  const out = roundTrip(graphOf(base));
  assert.deepEqual(norm(out.edges), norm(base));
  assert.deepEqual(out.edges.map((e) => e.id).sort(), base.map((e) => e.id).sort());
});

test("order independence: reversed edge list, and a/b wired the other way round", () => {
  const reversed = [...base].reverse();
  assert.deepEqual(norm(roundTrip(graphOf(reversed)).edges), norm(base));

  // same graph with a<->b swapped on every 2-input target (when/size swapped too): still exact
  const swap: Record<string, string> = { a: "b", b: "a", when: "size", size: "when" };
  const swapped = base
    .filter((e) => !["9", "10"].includes(e.id ?? ""))
    .map((e) => ({ ...e, target_port: swap[e.target_port] }));
  assert.deepEqual(norm(roundTrip(graphOf(swapped)).edges), norm(swapped));
  assert.notDeepEqual(norm(swapped), norm(base.filter((e) => !["9", "10"].includes(e.id ?? ""))));
});

test("a node's own input order does not matter: only the target port name does", () => {
  // b first, then a (input B connected before input A)
  const g = graphOf([edge("1", "k2", "value", "gt", "b"), edge("2", "k1", "value", "gt", "a")]);
  const out = roundTrip(g);
  assert.equal(out.edges.find((e) => e.source === "k1")?.target_port, "a");
  assert.equal(out.edges.find((e) => e.source === "k2")?.target_port, "b");
});

test("canvas edges carry the handle ids React Flow reports", () => {
  const r = fromGraph(graphOf(base), defs);
  const e = r.edges.find((x) => x.id === "4");
  assert.equal(e?.targetHandle, "b");
  assert.equal(e?.sourceHandle, "value");
});

// Patch 2.4a+: a saved node that lacks a parameter opens with `absent` (VWAP reset: "none"), a new block with `default` ("day")
test("a parameter missing in a saved graph takes `absent`, a new node takes `default`", () => {
  const vwap: NodeDef = {
    ...def("vwap", [port("bar", "bar")], [port("value", "series")]),
    category: "indicator",
    params: [{ name: "reset", type: "enum", label: "Reset", default: "day", absent: "none", choices: ["day", "none"] }],
  };
  const m = new Map([[vwap.id, vwap]]);
  const g: Graph = { schema_version: 1, name: "t", nodes: [node("v", "vwap")], edges: [] };
  const loaded = fromGraph(g, m).nodes[0].data.params;
  assert.equal(loaded.reset, "none");
  assert.equal(toGraph("t", fromGraph(g, m).nodes, []).nodes[0].params.reset, "none");
  const explicit = fromGraph({ ...g, nodes: [{ ...node("v", "vwap"), params: { reset: "day" } }] }, m).nodes[0].data.params;
  assert.equal(explicit.reset, "day"); // an explicit value is kept
  assert.equal(defaultParams(vwap).reset, "day"); // a block added from the palette
});

// Patch D45c: a graph with Market bars blocks (other coins) round-trips through the canvas
// without losing a block, an interval or a wire from its second port; an unknown block type is still the only thing skipped.
test("a graph with a Market bars block loads, keeps its ports and parameters and is not skipped", async () => {
  const out = (name: string): PortDef => ({ name, label: name, type: "bar" });
  const market: NodeDef = {
    id: "market_bars",
    category: "source",
    label: "Market bars (other coin)",
    singleton: false,
    inputs: [],
    outputs: [out("bar"), out("bar_2"), out("bar_3"), out("bar_4")],
    params: [
      { name: "instrument_id", type: "instrument", label: "Instrument", default: "ETHUSDT-LINEAR.BYBIT" },
      { name: "interval", type: "enum", label: "Timeframe 1", default: "1-MINUTE", choices: ["1-MINUTE", "1-HOUR"] },
      { name: "interval_2", type: "enum", label: "Timeframe 2", default: "", choices: ["", "1-MINUTE", "1-HOUR"] },
    ],
  };
  const withMarket = new Map(defs);
  withMarket.set(market.id, market);
  withMarket.set("price", { ...def("price", [port("bar", "bar")], [port("value", "series")]), category: "source" });
  const g: Graph = {
    schema_version: 1,
    name: "sol + btc",
    nodes: [
      { id: "btc", type: "market_bars", params: { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", interval_2: "1-HOUR" }, position: { x: 0, y: 0 } },
      node("px", "price"),
      node("slow", "ema"),
    ],
    edges: [edge("a", "btc", "bar_2", "px", "bar"), edge("b", "px", "value", "slow", "input")],
  };
  const r = fromGraph(g, withMarket);
  assert.deepEqual(r.skipped, []);
  assert.equal(r.nodes.length, 3);
  assert.equal(r.edges.find((e) => e.id === "a")?.sourceHandle, "bar_2");
  const back = toGraph("sol + btc", r.nodes, r.edges);
  assert.deepEqual(back.nodes.find((n) => n.id === "btc")?.params, { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", interval_2: "1-HOUR" });
  assert.deepEqual(
    back.edges.map((e) => [e.source, e.source_port, e.target, e.target_port]),
    g.edges.map((e) => [e.source, e.source_port, e.target, e.target_port]),
  );
  // a type the catalog does not know is skipped by name, the block is not
  const unknown = fromGraph({ ...g, nodes: [...g.nodes, node("zz", "no_such_block")] }, withMarket);
  assert.deepEqual(unknown.skipped, ["zz (no_such_block)"]);
  assert.equal(unknown.nodes.filter((n) => n.data.def.id === "market_bars").length, 1);
});
