import assert from "node:assert/strict";
import { test } from "node:test";
import { emaCrossTemplate } from "./graph.ts";
import { wireLayout, type Box, type Layout, type Wire } from "./wire-layout.ts";

/** a block of about the drawn size: header 30 px, one row of 22 px per port */
function box(id: string, inputs: string[], outputs: string[], w = 200): Box {
  const rows = (names: string[]) => Object.fromEntries(names.map((n, i) => [n, 46 + i * 22]));
  return { id, w, h: 80 + Math.max(inputs.length, outputs.length, 1) * 22, inY: rows(inputs), outY: rows(outputs) };
}

function fromWires(ids: string[], wires: Wire[]): Box[] {
  return ids.map((id) => box(id, wires.filter((w) => w.target === id).map((w) => w.targetPort), [...new Set(wires.filter((w) => w.source === id).map((w) => w.sourcePort))]));
}

const wire = (source: string, sourcePort: string, target: string, targetPort: string): Wire => ({ source, sourcePort, target, targetPort });

function overlaps(boxes: Box[], layout: Layout): string[] {
  const at = (b: Box) => layout.positions.get(b.id)!;
  return boxes.flatMap((a, i) =>
    boxes
      .slice(i + 1)
      .filter((b) => at(a).x < at(b).x + b.w && at(b).x < at(a).x + a.w && at(a).y < at(b).y + b.h && at(b).y < at(a).y + a.h)
      .map((b) => `${a.id}/${b.id}`),
  );
}

test("the example: the wire to A does not run behind the EMA that feeds B", () => {
  const wires = [wire("px", "value", "ema", "in"), wire("px", "value", "up", "a"), wire("ema", "value", "up", "b")];
  const boxes = fromWires(["px", "ema", "up"], wires);
  const layout = wireLayout(boxes, wires);
  assert.equal(layout.hidden, 0);
  assert.deepEqual(overlaps(boxes, layout), []);
});

test("the starter strategy: no hidden wire, no overlap, the same result every time", () => {
  const g = emaCrossTemplate();
  const boxes = fromWires(
    g.nodes.map((n) => n.id),
    g.edges.map((e) => wire(e.source, e.source_port, e.target, e.target_port)),
  );
  const wires = g.edges.map((e) => wire(e.source, e.source_port, e.target, e.target_port));
  const layout = wireLayout(boxes, wires);
  assert.equal(layout.hidden, 0);
  assert.deepEqual(overlaps(boxes, layout), []);
  assert.equal(layout.positions.size, boxes.length);
  assert.deepEqual([...wireLayout(boxes, wires).positions], [...layout.positions]);
});

test("a long chain with a wire that skips every column", () => {
  const ids = ["a", "b", "c", "d", "e"];
  const wires = [...ids.slice(1).map((id, i) => wire(ids[i], "out", id, "in")), wire("a", "out", "e", "other")];
  const boxes = fromWires(ids, wires);
  const layout = wireLayout(boxes, wires);
  assert.equal(layout.hidden, 0);
  assert.deepEqual(overlaps(boxes, layout), []);
});

test("blocks without wires go in a row below, and an empty canvas is fine", () => {
  const boxes = [...fromWires(["a", "b"], [wire("a", "out", "b", "in")]), box("alone", [], [])];
  const layout = wireLayout(boxes, [wire("a", "out", "b", "in")]);
  assert.ok(layout.positions.get("alone")!.y > layout.positions.get("a")!.y);
  assert.deepEqual(overlaps(boxes, layout), []);
  assert.equal(wireLayout([], []).positions.size, 0);
});

test("the time limit: a large tangled graph stops early, with a place for every block and no overlap", () => {
  const ids = Array.from({ length: 200 }, (_, i) => `n${i}`);
  // two columns of 100 blocks, every block wired to six of the other column
  const wires = ids.slice(0, 100).flatMap((id, i) => [0, 1, 2, 3, 4, 5].map((k) => wire(id, "out", ids[100 + ((i * 7 + k * 13) % 100)], `in${k}`)));
  const boxes = fromWires(ids, wires);
  const start = performance.now();
  const layout = wireLayout(boxes, wires, Infinity, 50);
  assert.ok(performance.now() - start < 5000); // without a limit it works for much longer
  assert.equal(layout.positions.size, 200);
  assert.deepEqual(overlaps(boxes, layout), []);
});
