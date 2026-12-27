import assert from "node:assert/strict";
import { test } from "node:test";
import { CANDLE_INTERVALS, DEFAULT_CANDLE_INTERVAL } from "./candles.ts";
import {
  DEFAULT_H,
  DEFAULT_W,
  GRID_COLS,
  KIND_META,
  MAX_PANELS,
  MAX_ROWS,
  addPanel,
  applyPositions,
  canonical,
  configurePanel,
  defaultLayout,
  nameProblem,
  nextPanelId,
  parsePanel,
  parseSaved,
  parseSpec,
  removePanel,
  sameSpec,
  serialize,
  toGridItems,
  type LayoutSpec,
  type PanelSpec,
} from "./layout.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-SPOT.BYBIT";

const panel = (over: Partial<PanelSpec> = {}): PanelSpec => ({ id: "p1", instrument_id: BTC, interval: "1-SECOND", chart: "candles", volume: true, x: 0, y: 0, w: 6, h: 10, ...over });
const spec = (...panels: PanelSpec[]): LayoutSpec<PanelSpec> => ({ version: 1, panels });
/** the working layout of the page: version 3, the 24-column grid (Patch D74) */
const spec3 = (...panels: PanelSpec[]): LayoutSpec<PanelSpec> => ({ version: 3, panels });
const calm = { editing: true, folded: new Set<string>(), measured: new Map<string, number>() };

test("the default layout is today's cards: one per instrument, alphabetical, two per row, candles with volume, 1 s", () => {
  const d = defaultLayout([SOL, BTC, ETH]);
  assert.deepEqual(d.panels.map((p) => p.instrument_id), [BTC, ETH, SOL]);
  assert.deepEqual(d.panels.map((p) => [p.x, p.y]), [[0, 0], [DEFAULT_W, 0], [0, DEFAULT_H]]);
  for (const p of d.panels) {
    assert.equal(p.w, DEFAULT_W);
    assert.equal(p.h, DEFAULT_H);
    assert.equal(p.interval, DEFAULT_CANDLE_INTERVAL);
    assert.equal(p.interval, "1-SECOND");
    assert.equal(p.chart, "candles");
    assert.equal(p.volume, true);
  }
  assert.equal(new Set(d.panels.map((p) => p.id)).size, 3, "panel ids are unique");
  // it is itself a valid, saveable layout
  assert.deepEqual(parseSpec(d), d);
  assert.deepEqual(defaultLayout([]), { version: 3, panels: [] });
  assert.ok(DEFAULT_H >= 11, "a default panel is tall enough for a 210 px chart");
});

test("default layout: duplicates and foreign ids are dropped, ids are stable while instruments come and go, at most 24 panels", () => {
  assert.deepEqual(defaultLayout([BTC, BTC, "garbage", "btc"]).panels.map((p) => p.instrument_id), [BTC]);
  const before = defaultLayout([ETH]).panels[0];
  const after = defaultLayout([BTC, ETH, SOL]).panels.find((p) => p.instrument_id === ETH);
  assert.equal(before.id, after?.id, "an instrument keeps its panel id (so its chart is not rebuilt)");
  const many = Array.from({ length: 40 }, (_, i) => `A${String(i).padStart(2, "0")}USDT-LINEAR.BYBIT`);
  assert.equal(defaultLayout(many).panels.length, MAX_PANELS);
  assert.equal(defaultLayout(many, 1000).panels.length, 40, "the page's default view shows every instrument");
});

test("parseSpec accepts exactly what the server accepts", () => {
  const ok = spec(panel(), panel({ id: "p2", instrument_id: ETH, interval: "1-MINUTE", chart: "line", volume: false, x: 6 }));
  assert.deepEqual(parseSpec(ok), ok);
  assert.deepEqual(parseSpec({ version: 1, panels: [] }), { version: 1, panels: [] });
  // the intervals are the chart's
  for (const i of CANDLE_INTERVALS) assert.ok(parsePanel(panel({ interval: i.id })), i.id);
});

test("parseSpec rejects unknown keys, bad values, out-of-grid boxes, duplicates and too many panels", () => {
  const bad: unknown[] = [
    null, [], "x", 1,
    { version: 4, panels: [] }, // Patch D74: version 3 exists now
    { version: "2", panels: [] },
    { panels: [] },
    { version: 1 },
    { version: 1, panels: [], extra: 1 },
    { version: 1, panels: [{ ...panel(), script: "alert(1)" }] },
    spec(panel({ instrument_id: "btc" })),
    spec(panel({ instrument_id: "BTCUSDT-OPTION.BYBIT" })),
    spec(panel({ interval: "2-SECOND" })),
    spec(panel({ chart: "bars" as never })),
    spec(panel({ volume: "yes" as never })),
    spec(panel({ id: "" })),
    spec(panel({ id: "a b" })),
    spec(panel({ id: "x".repeat(17) })),
    spec(panel({ x: -1 })),
    spec(panel({ x: 11 })),
    spec(panel({ x: 1.5 })),
    spec(panel({ y: MAX_ROWS })),
    spec(panel({ w: 1 })),
    spec(panel({ w: GRID_COLS + 1 })),
    spec(panel({ h: 5 })),
    spec(panel({ h: 61 })),
    spec(panel({ x: 8, w: 6 })),
    spec(panel({ y: 195, h: 10 })),
    spec(panel({ w: "6" as never })),
    spec(panel(), panel()),
    spec(...Array.from({ length: MAX_PANELS + 1 }, (_, i) => panel({ id: `p${i}` }))),
    { version: 1, panels: [1] },
    { version: 1, panels: "x" },
  ];
  bad.forEach((b, i) => assert.equal(parseSpec(b), null, `case ${i}: ${JSON.stringify(b)}`));
  assert.ok(parseSpec(spec(...Array.from({ length: MAX_PANELS }, (_, i) => panel({ id: `p${i}`, y: i })))), "24 panels are fine");
});

test("parseSaved needs a valid spec, an id and a name", () => {
  const raw = { id: "i".repeat(36), name: "Main", is_default: true, created_at: 1, updated_at: 2, spec: spec(panel()) };
  assert.deepEqual(parseSaved(raw), { ...raw, invalid: false });
  assert.equal(parseSaved(raw)?.invalid, false);
  // an unreadable document (the server sends spec null + invalid) stays listed with an empty layout, so it can be deleted
  const broken = parseSaved({ ...raw, spec: null, invalid: true });
  assert.equal(broken?.invalid, true);
  assert.deepEqual(broken?.spec, { version: 1, panels: [] });
  assert.equal(parseSaved({ ...raw, spec: { version: 4, panels: [] } })?.invalid, true);
  assert.equal(parseSaved({ ...raw, name: "" }), null);
  assert.equal(parseSaved({ ...raw, id: 5 }), null);
  assert.equal(parseSaved(null), null);
  assert.equal(parseSaved({ ...raw, is_default: "yes" })?.is_default, false);
});

test("nameProblem: 1-64 characters after trimming, no control characters", () => {
  assert.equal(nameProblem("Scalping 5s"), null);
  assert.equal(nameProblem("  x  "), null);
  assert.equal(nameProblem("x".repeat(64)), null);
  assert.notEqual(nameProblem(""), null);
  assert.notEqual(nameProblem("   "), null);
  assert.notEqual(nameProblem("x".repeat(65)), null);
  assert.notEqual(nameProblem("a\tb"), null);
  assert.notEqual(nameProblem("a\nb"), null);
  assert.notEqual(nameProblem("a\u0085b"), null, "C1 control");
  assert.notEqual(nameProblem("evil\u202egnp"), null, "bidi override");
  assert.equal(nameProblem("\u{1F600}".repeat(64)), null, "64 code points, 128 UTF-16 units");
  assert.notEqual(nameProblem("\u{1F600}".repeat(65)), null);
});

test("addPanel puts a default panel under the others with a free id; stops at the maximum", () => {
  const s = spec3(panel({ id: "p1", y: 0, h: 10 }), panel({ id: "p2", y: 10, h: 12, x: 6 }));
  const a = addPanel(s, ETH);
  assert.equal(a.panels.length, 3);
  const added = a.panels[2];
  assert.deepEqual(added, { id: "p3", instrument_id: ETH, interval: "1-SECOND", chart: "candles", volume: true, x: 0, y: 22, w: DEFAULT_W, h: DEFAULT_H });
  assert.ok(parseSpec(a));
  assert.equal(nextPanelId(spec(panel({ id: "p1" }), panel({ id: "p3" }))), "p2");
  assert.equal(addPanel(s, "nope"), s, "an invalid instrument adds nothing");
  let full = spec3();
  for (let i = 0; i < MAX_PANELS; i++) full = addPanel(full, BTC);
  assert.equal(full.panels.length, MAX_PANELS);
  assert.equal(addPanel(full, BTC), full);
  assert.ok(parseSpec(full), "24 added panels still form a valid layout");
  // the bottom of the grid is respected
  const deep = spec3(panel({ y: MAX_ROWS - 10, h: 10 }));
  assert.ok(parseSpec(addPanel(deep, BTC)));
});

test("removePanel", () => {
  const s = spec(panel({ id: "p1" }), panel({ id: "p2", x: 6 }));
  assert.deepEqual(removePanel(s, "p1").panels.map((p) => p.id), ["p2"]);
  assert.equal(removePanel(s, "zzz"), s);
  assert.deepEqual(removePanel(removePanel(s, "p1"), "p2").panels, []);
});

test("configurePanel changes the four settings, ignores invalid ones and keeps the object when nothing changes", () => {
  const s = spec(panel({ id: "p1" }), panel({ id: "p2", x: 6 }));
  const c = configurePanel(s, "p1", { instrument_id: SOL, interval: "30-SECOND", chart: "line", volume: false });
  assert.deepEqual(c.panels[0], panel({ id: "p1", instrument_id: SOL, interval: "30-SECOND", chart: "line", volume: false }));
  assert.equal(c.panels[1], s.panels[1], "other panels are untouched");
  assert.equal(configurePanel(s, "p1", {}), s);
  assert.equal(configurePanel(s, "p1", { interval: "1-SECOND", chart: "candles", volume: true }), s, "same values: same object");
  assert.equal(configurePanel(s, "p1", { instrument_id: "btc", interval: "3-SECOND" }), s, "invalid values are ignored");
  assert.equal(configurePanel(s, "nope", { chart: "line" }), s);
  assert.ok(parseSpec(c));
});

test("applyPositions takes over drags and resizes, clamps to the server's bounds and is a no-op when nothing moved", () => {
  const s = spec3(panel({ id: "p1", h: 20 }), panel({ id: "p2", x: 6, h: 20 }));
  assert.equal(applyPositions(s, toGridItems(s, calm)), s, "the grid reporting the same layout does not change the state");
  const moved = applyPositions(s, [{ i: "p1", x: 3, y: 4, w: 4, h: 20 }]);
  assert.deepEqual([moved.panels[0].x, moved.panels[0].y, moved.panels[0].w, moved.panels[0].h], [3, 4, 4, 20]);
  assert.equal(moved.panels[1], s.panels[1]);
  const wild = applyPositions(s, [{ i: "p1", x: 40, y: 9999, w: 99, h: 1 }, { i: "ghost", x: 0, y: 0, w: 2, h: 6 }]);
  assert.ok(parseSpec(wild), "clamped into a valid layout");
  assert.deepEqual([wild.panels[0].w, wild.panels[0].h, wild.panels[0].x], [GRID_COLS, KIND_META.chart.minH, 0]);
  assert.equal(wild.panels.length, 2);
});

test("toGridItems carries the size limits the grid enforces", () => {
  const items = toGridItems(spec3(panel()), calm);
  assert.deepEqual(items, [{ i: "p1", x: 0, y: 0, w: 6, h: 10, minW: 4, minH: KIND_META.chart.minH, maxH: 180 }]);
});

test("serialize is canonical: panel order and key order do not matter, content does", () => {
  const a = spec(panel({ id: "p1" }), panel({ id: "p2", x: 6 }));
  const b = spec(panel({ id: "p2", x: 6 }), panel({ id: "p1" }));
  assert.equal(serialize(a), serialize(b));
  assert.ok(sameSpec(a, b));
  assert.ok(!sameSpec(a, configurePanel(a, "p1", { chart: "line" })));
  assert.ok(!sameSpec(a, removePanel(a, "p2")));
  const json = JSON.parse(serialize(a));
  assert.deepEqual(Object.keys(json), ["version", "compact", "panels"]);
  assert.deepEqual(Object.keys(json.panels[0]), ["id", "kind", "instrument_id", "interval", "chart", "volume", "x", "y", "w", "h"]);
  assert.deepEqual(parseSpec(canonical(a)), canonical(a));
  // a round trip through JSON gives the same layout
  assert.deepEqual(parseSpec(JSON.parse(serialize(a))), canonical(a));
});

test("Patch D22: the longer candle sizes are valid in saved layouts, unknown ones are not", () => {
  for (const id of ["3-MINUTE", "5-MINUTE", "15-MINUTE", "30-MINUTE", "1-HOUR", "4-HOUR", "1-DAY"]) {
    assert.ok(parsePanel(panel({ interval: id })), id);
    const s = configurePanel(spec(panel()), "p1", { interval: id });
    assert.equal(s.panels[0].interval, id);
  }
  for (const id of ["2-HOUR", "1-WEEK", "6-HOUR", "1-hour", "3-SECOND"]) {
    assert.equal(parsePanel(panel({ interval: id })), null, id);
    assert.equal(configurePanel(spec(panel()), "p1", { interval: id }).panels[0].interval, "1-SECOND", id);
  }
});
