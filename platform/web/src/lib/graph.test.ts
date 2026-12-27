// Regression tests for the client-side connection rules. Run with `npm test` (Node's built-in
// runner strips the TypeScript types; no extra dependency).
//
// The nodes below are shaped exactly like the builder's React Flow nodes: their `type` is always
// the component type "strategy" and the domain definition lives in `data.def`. A lookup by
// `node.type` (the original bug) reports "Unknown port." for every connection.

import assert from "node:assert/strict";
import { test } from "node:test";
import { barsTimeframes, checkConnection, constantScaleHint, portOf, rangeTag, visibleOutputs, type CanvasNode } from "./graph.ts";
import type { NodeDef, PortDef } from "./types.ts";

const port = (name: string, type: PortDef["type"]): PortDef => ({ name, label: name, type, required: true });

const def = (id: string, inputs: PortDef[], outputs: PortDef[]): NodeDef => ({
  id,
  category: "indicator",
  label: id,
  params: [],
  inputs,
  outputs,
  singleton: false,
});

const flowNode = (id: string, d: NodeDef): CanvasNode & { type: "strategy" } => ({ id, type: "strategy", data: { def: d } });

const price = def("price", [port("bar", "bar")], [port("value", "series")]);
const rsi = def("rsi", [port("input", "series")], [port("value", "series")]);
const gt = def("greater_than", [port("a", "series"), port("b", "series")], [port("out", "bool")]);
const buy = def("market_buy", [port("when", "bool"), port("size", "size")], []);

const nodes = [flowNode("px", price), flowNode("rsi", rsi), flowNode("gt", gt), flowNode("buy", buy)];
const c = (source: string, sourceHandle: string, target: string, targetHandle: string) => ({ source, sourceHandle, target, targetHandle });

test("valid series -> series connection on React Flow shaped nodes", () => {
  assert.deepEqual(checkConnection(nodes, [], c("px", "value", "rsi", "input")), { ok: true });
  assert.deepEqual(checkConnection(nodes, [], c("rsi", "value", "gt", "a")), { ok: true });
  assert.deepEqual(checkConnection(nodes, [], c("gt", "out", "buy", "when")), { ok: true });
});

test("type mismatch is rejected with a type message (not 'Unknown port.')", () => {
  const r = checkConnection(nodes, [], c("rsi", "value", "buy", "when"));
  assert.equal(r.ok, false);
  assert.match(r.reason ?? "", /Type mismatch: series output cannot feed a bool input/);
});

test("same-direction (input as source / output as target) is rejected", () => {
  // dragging output->output or input->input leaves one side without the required port kind
  assert.equal(checkConnection(nodes, [], c("rsi", "value", "gt", "out")).ok, false);
  assert.equal(checkConnection(nodes, [], c("rsi", "input", "gt", "a")).ok, false);
  assert.equal(checkConnection(nodes, [], c("rsi", "input", "gt", "a")).reason, "Unknown port.");
});

test("genuinely missing port or node", () => {
  assert.equal(checkConnection(nodes, [], c("px", "nope", "rsi", "input")).reason, "Unknown port.");
  assert.equal(checkConnection(nodes, [], c("px", "value", "ghost", "input")).reason, "Unknown node.");
  assert.equal(checkConnection(nodes, [], c("px", "value", "px", "bar")).reason, "A node cannot connect to itself.");
});

test("cycle is rejected", () => {
  const edges = [c("px", "value", "rsi", "input"), c("rsi", "value", "gt", "a")];
  const loop = [flowNode("a", rsi), flowNode("b", rsi), flowNode("c", rsi)];
  const chain = [c("a", "value", "b", "input"), c("b", "value", "c", "input")];
  const r = checkConnection(loop, chain, c("c", "value", "a", "input"));
  assert.equal(r.ok, false);
  assert.match(r.reason ?? "", /cycle/);
  // an acyclic extension of the same graph is fine
  assert.equal(checkConnection(nodes, edges, c("px", "value", "gt", "b")).ok, true);
});

test("an input accepts exactly one edge", () => {
  const edges = [c("px", "value", "gt", "a")];
  const r = checkConnection(nodes, edges, c("rsi", "value", "gt", "a"));
  assert.equal(r.ok, false);
  assert.match(r.reason ?? "", /already has a connection/);
  assert.equal(checkConnection(nodes, edges, c("rsi", "value", "gt", "b")).ok, true);
});

test("portOf resolves ports through data.def, not the React Flow type", () => {
  assert.equal(portOf(nodes, "gt", "out", "out")?.type, "bool");
  assert.equal(portOf(nodes, "gt", "a", "in")?.type, "series");
  assert.equal(portOf(nodes, "gt", "a", "out"), undefined);
  assert.equal(portOf(nodes, "ghost", "a", "in"), undefined);
});

test("rangeTag labels bounded ranges only", () => {
  assert.equal(rangeTag({ kind: "bounded", min: 0, max: 100 }), "0–100");
  assert.equal(rangeTag({ kind: "price" }), null);
  assert.equal(rangeTag(undefined), null);
});

test("constantScaleHint describes what a Constant is compared with", () => {
  const rsiR = def("rsi", [port("input", "series")], [{ ...port("value", "series"), range: { kind: "bounded", min: 0, max: 100 } }]);
  const emaR = def("lowband", [port("input", "series")], [{ ...port("value", "series"), range: { kind: "price" } }]);
  const cst = def("constant", [], [port("value", "series")]);
  const nodes = [flowNode("r", rsiR), flowNode("e", emaR), flowNode("c", cst), flowNode("g", gt)];
  const edge = (source: string, sourceHandle: string, target: string, targetHandle: string) => ({ source, sourceHandle, target, targetHandle });
  // constant on B, RSI on A
  let hint = constantScaleHint(nodes, [edge("r", "value", "g", "a"), edge("c", "value", "g", "b")], "c");
  assert.match(hint ?? "", /compared with rsi \(0–100\)/);
  // swapped input order, price-kind output
  hint = constantScaleHint(nodes, [edge("e", "value", "g", "b"), edge("c", "value", "g", "a")], "c");
  assert.match(hint ?? "", /price units/);
  // unconnected / no scale
  assert.equal(constantScaleHint(nodes, [edge("c", "value", "g", "b")], "c"), null);
});

test("constantScaleHint follows the input scale of EMA/SMA/Bollinger and ignores volume", () => {
  const bounded = { kind: "bounded", min: 0, max: 100 } as const;
  const priceK = { kind: "price" } as const;
  const rsiR = def("rsi", [port("input", "series")], [{ ...port("value", "series"), range: bounded }]);
  const emaR = def("ema", [port("input", "series")], [{ ...port("value", "series"), range: priceK }]);
  const bbR = def("bollinger", [port("input", "series")], [{ ...port("upper", "series"), range: priceK }]);
  const priceR = def("price", [port("bar", "bar")], [{ ...port("value", "series"), range: priceK }]);
  const cst = def("constant", [], [port("value", "series")]);
  const withParams = (id: string, d: NodeDef, params: Record<string, string>) => ({ ...flowNode(id, d), data: { def: d, params } });
  const edge = (source: string, sourceHandle: string, target: string, targetHandle: string) => ({ source, sourceHandle, target, targetHandle });
  const cmp = [edge("m", "value", "g", "a"), edge("c", "value", "g", "b")];

  // EMA of RSI -> 0-100 hint
  let nodes = [flowNode("r", rsiR), flowNode("m", emaR), flowNode("c", cst), flowNode("g", gt)];
  let hint = constantScaleHint(nodes, [edge("r", "value", "m", "input"), ...cmp], "c");
  assert.match(hint ?? "", /compared with ema of rsi \(0–100\)/i);
  // EMA of a price field -> price units
  nodes = [withParams("p", priceR, { field: "close" }), flowNode("m", emaR), flowNode("c", cst), flowNode("g", gt)];
  hint = constantScaleHint(nodes, [edge("p", "value", "m", "input"), ...cmp], "c");
  assert.match(hint ?? "", /price units/);
  // price field = volume -> nothing (also through an EMA)
  nodes = [withParams("p", priceR, { field: "volume" }), flowNode("m", emaR), flowNode("c", cst), flowNode("g", gt)];
  assert.equal(constantScaleHint(nodes, [edge("p", "value", "g", "a"), edge("c", "value", "g", "b")], "c"), null);
  assert.equal(constantScaleHint(nodes, [edge("p", "value", "m", "input"), ...cmp], "c"), null);
  // Bollinger of RSI -> nothing
  nodes = [flowNode("r", rsiR), flowNode("m", bbR), flowNode("c", cst), flowNode("g", gt)];
  assert.equal(constantScaleHint(nodes, [edge("r", "value", "m", "input"), edge("m", "upper", "g", "a"), edge("c", "value", "g", "b")], "c"), null);
});

test("Patch 2.4a: WMA/HMA/DEMA/AMA follow their input's scale like EMA (HMA/DEMA only a price scale)", () => {
  const bounded = { kind: "bounded", min: 0, max: 100 } as const;
  const priceK = { kind: "price" } as const;
  const rsiR = def("rsi", [port("input", "series")], [{ ...port("value", "series"), range: bounded }]);
  const priceR = def("price", [port("bar", "bar")], [{ ...port("value", "series"), range: priceK }]);
  const cst = def("constant", [], [port("value", "series")]);
  const edge = (source: string, sourceHandle: string, target: string, targetHandle: string) => ({ source, sourceHandle, target, targetHandle });
  for (const id of ["wma", "hma", "dema", "ama"]) {
    const maR = def(id, [port("input", "series")], [{ ...port("value", "series"), range: priceK }]);
    const cmp = [edge("m", "value", "g", "a"), edge("c", "value", "g", "b")];
    // WMA / AMA of an RSI stay inside 0-100; HMA / DEMA can overshoot it, so they have no scale
    let nodes = [flowNode("r", rsiR), flowNode("m", maR), flowNode("c", cst), flowNode("g", gt)];
    const ofRsi = constantScaleHint(nodes, [edge("r", "value", "m", "input"), ...cmp], "c");
    if (id === "wma" || id === "ama") assert.match(ofRsi ?? "", /0–100/, id);
    else assert.equal(ofRsi, null, id);
    // the average of a price field is in price units, of volume it has no scale
    const priceNode = (field: string) => ({ ...flowNode("p", priceR), data: { def: priceR, params: { field } } });
    nodes = [priceNode("close"), flowNode("m", maR), flowNode("c", cst), flowNode("g", gt)];
    assert.match(constantScaleHint(nodes, [edge("p", "value", "m", "input"), ...cmp], "c") ?? "", /price units/, id);
    nodes = [priceNode("volume"), flowNode("m", maR), flowNode("c", cst), flowNode("g", gt)];
    assert.equal(constantScaleHint(nodes, [edge("p", "value", "m", "input"), ...cmp], "c"), null, id);
  }
});

const barsDef = def(
  "bars",
  [],
  [port("bar", "bar"), port("bar_2", "bar"), port("bar_3", "bar"), port("bar_4", "bar")],
);

test("a Bars block with one timeframe shows the plain Bar port (nothing changes for old graphs)", () => {
  assert.deepEqual(visibleOutputs(barsDef, { interval: "5-MINUTE" }).map((p) => [p.name, p.label]), [["bar", "bar"]]);
  assert.deepEqual(visibleOutputs(barsDef, {}).map((p) => p.name), ["bar"]);
  assert.deepEqual(visibleOutputs(barsDef, { interval: "1-MINUTE", interval_2: "", trigger_interval: "" }).map((p) => p.name), ["bar"]);
});

test("a Bars block with several timeframes shows only the selected ports, labelled with the timeframe and the trigger", () => {
  const params = { interval: "1-MINUTE", interval_2: "15-MINUTE", interval_3: "", interval_4: "1-HOUR", trigger_interval: "" };
  assert.deepEqual(barsTimeframes(params).map((t) => [t.slot, t.port, t.interval]), [
    [1, "bar", "1-MINUTE"],
    [2, "bar_2", "15-MINUTE"],
    [4, "bar_4", "1-HOUR"],
  ]);
  assert.deepEqual(visibleOutputs(barsDef, params).map((p) => [p.name, p.label]), [
    ["bar", "1-MINUTE ▸ trigger"],
    ["bar_2", "15-MINUTE"],
    ["bar_4", "1-HOUR"],
  ]);
  assert.deepEqual(visibleOutputs(barsDef, { ...params, trigger_interval: "1-HOUR" }).map((p) => p.label), ["1-MINUTE", "15-MINUTE", "1-HOUR ▸ trigger"]);
});

test("other nodes keep their declared ports", () => {
  assert.equal(visibleOutputs(price, {}), price.outputs);
});

test("a connection from a selected Bars port is allowed like any bar output", () => {
  const nodes = [flowNode("src", barsDef), flowNode("px", price)];
  const r = checkConnection(nodes, [], { source: "src", sourceHandle: "bar_2", target: "px", targetHandle: "bar" });
  assert.equal(r.ok, true);
});

// Patch 2.6: the branch and bias port types connect only to their own kind (same rule as every other type).
const direction = def("direction", [port("bias", "bias")], [port("branch", "branch")]);
const filter = def("filter", [port("branch", "branch"), port("when", "bool")], [port("out", "branch")]);
const enter = def("enter", [port("branch", "branch"), port("size", "size")], []);
const bias = def("bias", [port("long", "bool"), port("short", "bool")], [port("out", "bias")]);
const branchNodes = [
  ...nodes,
  flowNode("d", direction),
  flowNode("f", filter),
  flowNode("f2", filter),
  flowNode("en", enter),
  flowNode("b", bias),
];

test("branch ports connect branch to branch and bias to bias only", () => {
  assert.deepEqual(checkConnection(branchNodes, [], c("d", "branch", "f", "branch")), { ok: true });
  assert.deepEqual(checkConnection(branchNodes, [], c("f", "out", "en", "branch")), { ok: true });
  assert.deepEqual(checkConnection(branchNodes, [], c("b", "out", "d", "bias")), { ok: true });
  for (const [src, sp, dst, dp, msg] of [
    ["d", "branch", "en", "size", /branch output cannot feed a size input/],
    ["d", "branch", "f", "when", /branch output cannot feed a bool input/],
    ["gt", "out", "f", "branch", /bool output cannot feed a branch input/],
    ["b", "out", "f", "when", /bias output cannot feed a bool input/],
    ["gt", "out", "d", "bias", /bool output cannot feed a bias input/],
    ["d", "branch", "d", "bias", /A node cannot connect to itself/],
  ] as const) {
    const r = checkConnection(branchNodes, [], c(src, sp, dst, dp));
    assert.equal(r.ok, false, `${src}.${sp} -> ${dst}.${dp}`);
    assert.match(r.reason ?? "", msg);
  }
});

test("a branch input takes one edge and a ring of filters is a cycle", () => {
  const edges = [{ source: "d", sourceHandle: "branch", target: "f", targetHandle: "branch" }];
  const second = checkConnection(branchNodes, edges, c("f2", "out", "f", "branch"));
  assert.equal(second.ok, false);
  assert.match(second.reason ?? "", /already has a connection/);
  const chain = [...edges, { source: "f", sourceHandle: "out", target: "f2", targetHandle: "branch" }];
  const ring = checkConnection(branchNodes, chain, c("f2", "out", "en", "branch"));
  assert.equal(ring.ok, true); // f2 -> enter is fine
  const loop = checkConnection(branchNodes, [{ source: "f", sourceHandle: "out", target: "f2", targetHandle: "branch" }], c("f2", "out", "f", "branch"));
  assert.equal(loop.ok, false);
  assert.match(loop.reason ?? "", /cycle/);
});

// ---- Patch D13: what counts as a canvas change, and what the Apply button does

test("Patch 5.3: Kronos forecast ports connect to Bars / conditions and carry their scale hints", () => {
  const kr = def(
    "kronos_forecast",
    [{ ...port("bar", "bar"), required: true }],
    [
      { ...port("close", "series"), range: { kind: "price" } },
      { ...port("spread", "series"), range: { kind: "price_diff" } },
      port("pct", "series"),
      port("fresh", "bool"),
    ],
  );
  const bars = def("bars", [], [port("bar", "bar")]);
  const cst = def("constant", [], [port("value", "series")]);
  const nodes = [flowNode("b", bars), flowNode("k", kr), flowNode("c", cst), flowNode("g", gt), flowNode("buy", buy)];
  const edge = (source: string, sourceHandle: string, target: string, targetHandle: string) => ({ source, sourceHandle, target, targetHandle });
  assert.equal(checkConnection(nodes, [], edge("b", "bar", "k", "bar")).ok, true);
  assert.equal(checkConnection(nodes, [], edge("k", "close", "g", "a")).ok, true);
  assert.equal(checkConnection(nodes, [], edge("k", "pct", "g", "a")).ok, true);
  assert.equal(checkConnection(nodes, [], edge("k", "fresh", "buy", "when")).ok, true);
  assert.equal(checkConnection(nodes, [], edge("k", "fresh", "g", "a")).ok, false); // bool into a series input
  // a Constant compared with the predicted close is in price units; with spread (price difference), pct or fresh there is no hint
  assert.match(constantScaleHint(nodes, [edge("k", "close", "g", "a"), edge("c", "value", "g", "b")], "c") ?? "", /price units/);
  assert.equal(constantScaleHint(nodes, [edge("k", "spread", "g", "a"), edge("c", "value", "g", "b")], "c"), null);
  assert.equal(constantScaleHint(nodes, [edge("k", "pct", "g", "a"), edge("c", "value", "g", "b")], "c"), null);
  assert.equal(rangeTag({ kind: "price_diff" }), null);
});
