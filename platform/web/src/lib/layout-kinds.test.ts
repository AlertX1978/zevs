// Unit tests of the panel kinds of the Monitor layout (Patch 5.4): every panel is part of the layout. Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  FOLDED_FALLBACK_ROWS,
  GRID_COLS,
  INFO_KINDS,
  KIND_META,
  MAX_H,
  MAX_PANELS,
  MAX_ROWS,
  addInfoPanel,
  addPanel,
  applyPositions,
  canAdd,
  canonical,
  coinChoices,
  configurePanel,
  defaultLayout,
  firstUnusedCoin,
  fullDefaultLayout,
  infoKindsIn,
  isChart,
  LATE_INFO_KINDS,
  migrateToV3,
  missingLateKinds,
  openSpec,
  parsePanel,
  parseSaved,
  parseSpec,
  removePanel,
  sameSpec,
  serialize,
  toGridItems,
  withInfoPanels,
  type AnyPanel,
  type InfoPanelSpec,
  type LayoutSpec,
  type PanelSpec,
  type ShownView,
} from "./layout.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-SPOT.BYBIT";

const chart = (over: Partial<PanelSpec> = {}): PanelSpec => ({ id: "p1", instrument_id: BTC, interval: "1-SECOND", chart: "candles", volume: true, x: 0, y: 0, w: 6, h: 11, ...over });
const info = (kind: InfoPanelSpec["kind"], over: Partial<InfoPanelSpec> = {}): InfoPanelSpec => ({ id: kind, kind, x: 0, y: 0, w: 12, h: 9, ...over });
const v1 = (...panels: PanelSpec[]): LayoutSpec => ({ version: 1, panels });
const v2 = (...panels: AnyPanel[]): LayoutSpec => ({ version: 2, panels });
/** the working layout of the page: version 3 (Patch D74) */
const v3 = (...panels: AnyPanel[]): LayoutSpec => ({ version: 3, panels });
const view = (over: Partial<ShownView> = {}): ShownView => ({ editing: true, folded: new Set<string>(), measured: new Map<string, number>(), ...over });

test("the info kinds are the page's panels, each with a label, a default and a minimum size inside the grid", () => {
  assert.deepEqual([...INFO_KINDS], ["deployments", "pnl", "equity", "decision", "balances", "positions", "history", "orders", "events", "ledger", "sessions"]);
  for (const k of ["chart", ...INFO_KINDS] as const) {
    const m = KIND_META[k];
    assert.ok(m.label.length > 0, k);
    assert.ok(m.minW >= 2 && m.minH >= 6, `${k}: not below the server's minimum`);
    assert.ok(m.w >= m.minW && m.h >= m.minH && m.w <= GRID_COLS && m.h <= MAX_H, k);
  }
  assert.ok(KIND_META.equity.minH >= 10, "two charts need room");
});

test("a 4.1 document (no kind) is valid version 1 and every panel is a chart", () => {
  const doc = { version: 1, panels: [chart()] };
  const spec = parseSpec(doc);
  assert.ok(spec);
  assert.deepEqual(spec, doc, "no key is added");
  assert.ok(spec.panels.every(isChart));
  assert.equal(parsePanel(chart({ kind: "chart" }))?.kind, "chart", "an explicit chart kind is accepted");
});

test("version 2 holds info panels; they are single-instance; version 1 refuses them", () => {
  const ok = v2(chart({ kind: "chart" }), info("equity", { y: 11 }), info("pnl", { y: 20 }));
  assert.deepEqual(parseSpec(ok), ok);
  assert.equal(parseSpec(v2(info("pnl"), info("pnl", { id: "pnl2", y: 10 }))), null, "a kind can be on a layout only once");
  assert.equal(parseSpec({ version: 1, panels: [info("pnl")] }), null, "info panels need version 2");
  // charts may repeat, also at the same coin
  assert.ok(parseSpec(v2(chart({ id: "a", kind: "chart" }), chart({ id: "b", kind: "chart", y: 11 }))));
});

test("an info panel is only a kind and a place: chart settings, unknown kinds and unknown keys are refused", () => {
  assert.ok(parsePanel(info("orders")));
  for (const bad of [
    { ...info("orders"), instrument_id: BTC },
    { ...info("orders"), interval: "1-MINUTE" },
    { ...info("orders"), chart: "line" },
    { ...info("orders"), volume: true },
    { ...info("orders"), script: "x" },
    { ...info("orders"), kind: "weather" },
    { ...info("orders"), kind: "Orders" },
    { ...info("orders"), kind: 3 },
    { ...info("orders"), kind: null },
    { ...info("orders"), w: 1 },
    { ...info("orders"), h: 5 },
    { ...info("orders"), x: 11 },
    { ...info("orders"), y: MAX_ROWS - 3 },
    { ...info("orders"), id: "bad id" },
    { id: "x", kind: "chart", x: 0, y: 0, w: 6, h: 6 }, // a chart needs its settings
  ]) {
    assert.equal(parsePanel(bad, 2), null, JSON.stringify(bad)); // as a version 2 document (the 12-column grid)
  }
  assert.equal(parseSpec(v2(...Array.from({ length: MAX_PANELS + 1 }, (_, i) => chart({ id: `p${i}`, kind: "chart", y: i })))), null, "info panels count against the same limit as charts");
});

test("serialize always writes version 3: an older layout is converted exactly, every kind is named", () => {
  const old = v1(chart({ id: "p1" }), chart({ id: "p2", x: 6 }));
  const json = JSON.parse(serialize(old));
  assert.equal(json.version, 3);
  assert.equal(json.compact, true);
  assert.deepEqual(Object.keys(json.panels[0]), ["id", "kind", "instrument_id", "interval", "chart", "volume", "x", "y", "w", "h"]);
  assert.deepEqual([json.panels[1].x, json.panels[1].w, json.panels[1].h], [12, 12, 33], "x and w times 2, h times 3");
  const next = v3(chart({ w: 12, h: 33 }), info("equity", { y: 33, w: 24, h: 45 }));
  const doc = JSON.parse(serialize(next));
  assert.equal(doc.version, 3);
  assert.deepEqual(Object.keys(doc.panels[0]), ["id", "kind", "instrument_id", "interval", "chart", "volume", "x", "y", "w", "h"]);
  assert.deepEqual(Object.keys(doc.panels[1]), ["id", "kind", "x", "y", "w", "h", "fit"]);
  assert.deepEqual(parseSpec(doc), canonical(next));
  // an info panel in a layout that says version 1 makes the document version 3 on the wire
  assert.equal(canonical({ version: 1, panels: [info("pnl")] }).version, 3);
  assert.ok(sameSpec(next, parseSpec(doc) as LayoutSpec));
});

test("opening a 4.1 layout appends the info panels under its charts in the order of today's page, nothing else changes", () => {
  const old = v1(chart({ id: "p1" }), chart({ id: "p2", x: 6 }), chart({ id: "p3", y: 11 }));
  const { spec, left } = openSpec(old);
  assert.deepEqual(left, []);
  assert.equal(spec.version, 3);
  assert.deepEqual(spec.panels.slice(0, 3), migrateToV3(old).panels, "the charts are only converted to the finer grid");
  const added = spec.panels.slice(3) as InfoPanelSpec[];
  assert.deepEqual(added.map((p) => p.kind), ["deployments", "pnl", "equity", "decision", "balances", "positions", "history", "orders", "events", "ledger", "sessions"]);
  assert.ok(added.every((p) => p.y >= 66), "all below the charts (bottom row is 22 x 3)");
  assert.ok(added.every((p) => p.fit === true), "info panels follow their content");
  const ys = added.map((p) => p.y);
  assert.deepEqual([...ys].sort((a, b) => a - b), ys, "in page order, top to bottom");
  const balances = added.find((p) => p.kind === "balances");
  const positions = added.find((p) => p.kind === "positions");
  assert.equal(balances?.y, positions?.y, "balances and positions share a row, as on today's page");
  assert.deepEqual([balances?.x, positions?.x], [0, 12]);
  assert.ok(parseSpec(spec), "and the result is a valid, saveable layout");
  assert.equal(old.version, 1, "the argument is not changed");
  assert.equal(old.panels.length, 3);
});

test("a version 2 layout opens exactly as saved: a panel the user removed stays removed", () => {
  const saved = v2(chart({ kind: "chart" }), info("equity", { y: 11 }));
  const r = openSpec(saved);
  assert.deepEqual(r.spec, migrateToV3(saved), "converted to the finer grid, nothing added");
  assert.deepEqual(r.left, []);
  assert.deepEqual([...infoKindsIn(r.spec)], ["equity"]);
});

test("info panels that do not fit under the charts are reported, not dropped silently", () => {
  const full = v1(...Array.from({ length: 20 }, (_, i) => chart({ id: `p${i}`, x: (i % 2) * 6, y: Math.floor(i / 2) * 11 })));
  const { spec, left } = openSpec(full);
  assert.equal(spec.panels.length, MAX_PANELS);
  assert.equal(infoKindsIn(spec).size, MAX_PANELS - 20);
  assert.equal(infoKindsIn(spec).size + left.length, INFO_KINDS.length);
  assert.deepEqual(left, ["balances", "positions", "history", "orders", "events", "ledger", "sessions"], "the last ones of the page fall away");
  assert.ok(parseSpec(spec));
  // the grid's own height limit
  const tall = v1(chart({ y: MAX_ROWS - 11 }));
  const t = withInfoPanels(tall);
  assert.equal(t.left.length, INFO_KINDS.length);
  assert.equal(t.spec.panels.length, 1);
});

test("the default layout with every panel: the charts that fit, then all info panels, valid and equal to today's page", () => {
  const one = fullDefaultLayout([ETH, BTC]);
  assert.equal(one.charts, 2);
  assert.deepEqual(one.left, []);
  assert.equal(one.spec.version, 3);
  assert.deepEqual(one.spec.panels.filter(isChart).map((p) => (p as PanelSpec).instrument_id), [BTC, ETH]);
  assert.deepEqual(one.spec.panels.filter((p) => !isChart(p)).map((p) => p.kind), [...INFO_KINDS]);
  assert.ok(parseSpec(one.spec));
  const many = Array.from({ length: 40 }, (_, i) => `A${String(i).padStart(2, "0")}USDT-LINEAR.BYBIT`);
  const m = fullDefaultLayout(many);
  assert.equal(m.charts, MAX_PANELS - INFO_KINDS.length);
  assert.equal(m.spec.panels.length, MAX_PANELS);
  assert.deepEqual(m.left, []);
  assert.ok(parseSpec(m.spec));
  assert.deepEqual(fullDefaultLayout([]).spec.panels.map((p) => p.kind), [...INFO_KINDS]);
  // charts-only default (the pre-5.4 page): no kinds, on the finer grid
  assert.deepEqual(defaultLayout([BTC]), { version: 3, panels: defaultLayout([BTC]).panels });
  assert.equal(defaultLayout([BTC]).panels[0].kind, undefined);
});

test("reset: the full default is the same layout whatever was edited before", () => {
  const edited = removePanel(fullDefaultLayout([BTC, ETH]).spec, "pnl");
  assert.ok(!sameSpec(edited, fullDefaultLayout([BTC, ETH]).spec));
  assert.ok(sameSpec(fullDefaultLayout([BTC, ETH]).spec, fullDefaultLayout([ETH, BTC, BTC]).spec), "deterministic and order independent");
});

test("addInfoPanel puts a panel under the others, once per kind, and stops at the maximum", () => {
  const start = v2(chart({ kind: "chart" }));
  const a = addInfoPanel(start, "equity");
  assert.equal(a.panels.length, 2);
  const added = a.panels[1] as InfoPanelSpec;
  assert.deepEqual([added.id, added.kind, added.x, added.y, added.w, added.h], ["equity", "equity", 0, 11, KIND_META.equity.w, KIND_META.equity.h]);
  assert.equal(addInfoPanel(a, "equity"), a, "already on the layout: nothing added");
  assert.ok(!canAdd(a, "equity"));
  assert.ok(canAdd(a, "pnl"));
  assert.ok(canAdd(a, "chart"));
  assert.equal(addInfoPanel(a, "nope" as never), a);
  // a version 1 layout becomes version 3 with the first info panel
  assert.equal(addInfoPanel(v1(chart()), "orders").version, 3);
  // remove it and add it back
  const removed = removePanel(a, "equity");
  assert.ok(canAdd(removed, "equity"));
  assert.ok(sameSpec(addInfoPanel(removed, "equity"), a));
  // the maximum counts every panel
  let full: LayoutSpec = v2();
  for (let i = 0; i < MAX_PANELS - 1; i++) full = addPanel(full, BTC);
  full = addInfoPanel(full, "pnl");
  assert.equal(full.panels.length, MAX_PANELS);
  assert.equal(addInfoPanel(full, "orders"), full);
  assert.equal(addPanel(full, BTC), full);
  assert.ok(!canAdd(full, "orders") && !canAdd(full, "chart"));
  assert.ok(parseSpec(full));
});

test("an info panel id never clashes with another panel's id", () => {
  const taken = v2(chart({ id: "equity", kind: "chart" }));
  const a = addInfoPanel(taken, "equity");
  assert.equal(a.panels.length, 2);
  assert.notEqual(a.panels[1].id, "equity");
  assert.ok(parseSpec(a));
});

test("configurePanel only touches charts", () => {
  const s = v2(chart({ id: "p1", kind: "chart" }), info("pnl", { y: 11 }));
  assert.equal(configurePanel(s, "pnl", { chart: "line" }), s);
  assert.equal(configurePanel(s, "p1", { chart: "line" }).panels[0].id, "p1");
});

test("the picker: the first unused coin is the default, coins on the layout come last and stay selectable", () => {
  const s = v2(chart({ id: "a", instrument_id: BTC, kind: "chart" }), chart({ id: "b", instrument_id: ETH, kind: "chart", y: 11 }), info("pnl", { y: 22 }));
  assert.equal(firstUnusedCoin(s, [BTC, ETH, SOL]), SOL);
  assert.equal(firstUnusedCoin(s, [BTC, ETH]), BTC, "all used: the first one (the same coin at another interval is valid)");
  assert.equal(firstUnusedCoin(s, []), undefined);
  assert.equal(firstUnusedCoin(v2(), [ETH, BTC]), ETH, "the order given");
  assert.deepEqual(coinChoices(s, [BTC, ETH, SOL]), [
    { id: SOL, onLayout: false },
    { id: BTC, onLayout: true },
    { id: ETH, onLayout: true },
  ]);
  assert.deepEqual(coinChoices(v2(), [BTC, BTC, ETH]).map((c) => c.id), [BTC, ETH], "no duplicates");
  // adding a coin that is already on the layout is allowed
  assert.equal(addPanel(s, BTC).panels.length, 4);
  // a chart picked from the picker is a valid panel for the chosen coin
  const added = addPanel(s, SOL).panels.at(-1) as PanelSpec;
  assert.equal(added.instrument_id, SOL);
  assert.deepEqual([added.interval, added.chart, added.volume], ["1-SECOND", "candles", true], "the defaults of today");
});

test("grid items carry each kind's minimum; a folded panel is as high as its header", () => {
  const s = v3(chart({ id: "p1", kind: "chart", w: 12, h: 33 }), info("equity", { y: 33, h: 45, w: 24 }));
  const items = toGridItems(s, view());
  assert.deepEqual(items[1], { i: "equity", x: 0, y: 33, w: 24, h: 45, minW: KIND_META.equity.minW, minH: KIND_META.equity.minH, maxH: MAX_H });
  const folded = toGridItems(s, view({ folded: new Set(["equity"]), measured: new Map([["equity", 4]]) }));
  assert.deepEqual([folded[1].h, folded[1].minH, folded[1].maxH], [4, 4, 4], "the rows of its measured header");
  assert.equal(toGridItems(s, view({ folded: new Set(["equity"]) }))[1].h, FOLDED_FALLBACK_ROWS, "until the header is measured");
  assert.equal(folded[0].h, 33, "other panels are unchanged");
});

test("a drag or resize is clamped to the kind's minimum; a folded panel keeps its stored height", () => {
  const s = v3(info("equity", { y: 0, h: 45, w: 24 }), info("pnl", { y: 45, h: 30, w: 24 }));
  const small = applyPositions(s, [{ i: "equity", x: 0, y: 0, w: 1, h: 6 }]);
  assert.ok(small.panels[0].w >= KIND_META.equity.minW);
  assert.equal(small.panels[0].h, KIND_META.equity.minH, "not smaller than the kind allows");
  assert.ok(parseSpec(small));
  // the grid reports a folded panel with the height of its header: the layout keeps the real height, takes the new place
  const reported = applyPositions(s, [{ i: "equity", x: 0, y: 3, w: 24, h: 4 }], new Set(["equity"]));
  assert.deepEqual([reported.panels[0].y, reported.panels[0].h], [3, 45]);
  const folded = view({ folded: new Set(["equity"]) });
  assert.equal(applyPositions(s, toGridItems(s, folded), new Set(["equity"])), s, "the grid reporting the folded layout changes nothing");
});

test("moving and resizing an info panel is part of the layout and survives a round trip", () => {
  const s = v3(chart({ kind: "chart", w: 12, h: 33 }), info("orders", { y: 33, h: 33, w: 24 }));
  const moved = applyPositions(s, [{ i: "orders", x: 2, y: 60, w: 8, h: 40 }]);
  assert.deepEqual([moved.panels[1].x, moved.panels[1].y, moved.panels[1].w, moved.panels[1].h], [2, 60, 8, 40]);
  assert.ok(!sameSpec(s, moved));
  assert.ok(sameSpec(moved, parseSpec(JSON.parse(serialize(moved))) as LayoutSpec));
});

test("a saved layout from a newer platform: panels of an unknown kind are left out with a count, anything else unreadable is invalid", () => {
  const good = { id: "i", name: "n", is_default: false, created_at: 1, updated_at: 2 };
  const ok = parseSaved({ ...good, spec: v2(info("pnl"), { id: "x", kind: "weather", x: 0, y: 20, w: 6, h: 6 } as never, { id: "y", kind: "tides", x: 0, y: 30, w: 6, h: 6 } as never) });
  assert.equal(ok?.invalid, false);
  assert.equal(ok?.dropped, 2);
  assert.deepEqual(ok?.spec.panels.map((p) => p.id), ["pnl"]);
  assert.equal(parseSaved({ ...good, spec: v2(info("pnl")) })?.dropped, undefined);
  // a known kind with bad values is still invalid, not dropped
  assert.equal(parseSaved({ ...good, spec: v2({ ...info("pnl"), w: 99 }) })?.invalid, true);
  assert.equal(parseSaved({ ...good, spec: v2(info("pnl"), info("pnl", { id: "again", y: 10 })) })?.invalid, true);
  assert.equal(parseSaved({ ...good, spec: null })?.invalid, true);
});

test("a 4.1 saved layout is read unchanged (version 1) and only opens with the info panels appended", () => {
  const raw = { id: "i", name: "Old", is_default: true, created_at: 1, updated_at: 2, spec: { version: 1, panels: [chart()] } };
  const saved = parseSaved(raw);
  assert.equal(saved?.invalid, false);
  assert.deepEqual(saved?.spec, raw.spec, "what the server stored is what the page reads");
  assert.equal(openSpec(saved!.spec).spec.panels.length, 1 + INFO_KINDS.length);
});

test("a 4.1 layout with the maximum of charts gets no info panel in the grid: all nine are reported, for the page to draw under it", () => {
  const full = v1(...Array.from({ length: MAX_PANELS }, (_, i) => chart({ id: `p${i}`, x: (i % 2) * 6, y: Math.floor(i / 2) * 11 })));
  const { spec, left } = openSpec(full);
  assert.equal(spec.panels.length, MAX_PANELS);
  assert.deepEqual(left, [...INFO_KINDS], "Deployments (Stop, Kill) among them: nothing may vanish");
  assert.equal(infoKindsIn(spec).size, 0);
});

// ---- Patch D43: the "history" panel (Position history) ---------------------------------------------------------------

test("history is an ordinary version 2 info panel, listed right after positions, with a size of its own", () => {
  const i = INFO_KINDS.indexOf("history");
  assert.equal(INFO_KINDS[i - 1], "positions");
  assert.equal(INFO_KINDS[i + 1], "orders");
  assert.equal(KIND_META.history.label, "Position history");
  assert.ok(KIND_META.history.w <= GRID_COLS && KIND_META.history.h >= KIND_META.history.minH);
  const spec = v2(chart({ kind: "chart" }), info("positions", { y: 11 }), info("history", { y: 20 }), info("orders", { y: 32 }));
  assert.deepEqual(parseSpec(spec), spec);
  assert.equal(parseSpec(v2(info("history"), info("history", { id: "h2", y: 12 }))), null, "once per layout");
  assert.equal(parseSpec({ version: 1, panels: [info("history")] }), null, "info panels need version 2");
  assert.equal(parsePanel({ ...info("history"), instrument_id: BTC }), null, "no chart settings on an info panel");
  assert.equal(canonical(spec).version, 3);
});

test("a newer layout holding history is read by a page that does not know the kind: the panel is left out with a note", () => {
  // the older page's own list of kinds (before D43): its parseSaved drops what it does not know. Here the same rule is
  // checked with a kind this page does not know, which is what an older page sees for `history`.
  const doc = { version: 2, panels: [chart({ kind: "chart" }), { ...info("history"), kind: "history-from-the-future" }] };
  const saved = parseSaved({ id: "L1", name: "x", is_default: true, created_at: 1, updated_at: 2, spec: doc });
  assert.ok(saved && !saved.invalid, "the layout still opens");
  assert.equal(saved.dropped, 1);
  assert.deepEqual(saved.spec.panels.map((p) => p.id), ["p1"]);
});

test("a version 2 layout saved before history opens exactly as saved, and names the late panel it lacks", () => {
  const saved = v2(chart({ kind: "chart" }), info("positions", { y: 11 }), info("orders", { y: 20 }));
  const opened = openSpec(saved);
  assert.deepEqual(opened.spec, migrateToV3(saved), "opened as saved, converted to the finer grid (a removed panel stays removed)");
  assert.deepEqual(opened.left, []);
  assert.deepEqual([...LATE_INFO_KINDS], ["history", "ledger"]);
  assert.deepEqual(missingLateKinds(saved), ["history", "ledger"]);
  assert.deepEqual(missingLateKinds(saved, new Set(["history", "ledger"])), [], "the user hid it for this layout");
  assert.deepEqual(missingLateKinds(addInfoPanel(opened.spec, "history")), ["ledger"], "placed in the grid: only the other late panel is missing");
  assert.ok(sameSpec(removePanel(addInfoPanel(opened.spec, "history"), "history"), opened.spec));
});

test("a version 1 layout (4.1) gets history with the other info panels, between positions and orders", () => {
  const { spec } = openSpec(v1(chart()));
  const kinds = spec.panels.filter((p) => !isChart(p)).map((p) => p.kind);
  assert.ok(kinds.includes("history"));
  const ys = (k: string) => spec.panels.find((p) => p.kind === k)?.y ?? -1;
  assert.ok(ys("history") > ys("positions") && ys("history") < ys("orders"), "after positions, before orders");
  assert.deepEqual(missingLateKinds(spec), []);
});

test("the room for charts in the default layout shrinks by the new panel, and MAX_PANELS still holds", () => {
  const many = Array.from({ length: 40 }, (_, i) => `A${String(i).padStart(2, "0")}USDT-LINEAR.BYBIT`);
  const full = fullDefaultLayout(many);
  assert.equal(full.charts, MAX_PANELS - INFO_KINDS.length);
  assert.equal(full.spec.panels.length, MAX_PANELS);
  assert.ok(parseSpec(full.spec));
  const toGrid = toGridItems(full.spec, view());
  assert.ok(toGrid.every((it) => it.x + it.w <= GRID_COLS));
});

// ---- Patch D53: the "ledger" panel (Strategy ledger) -------------------------------------------------------------------

test("ledger is an ordinary version 2 info panel, listed after events and before the previous paper sessions", () => {
  const i = INFO_KINDS.indexOf("ledger");
  assert.equal(INFO_KINDS[i - 1], "events");
  assert.equal(INFO_KINDS[i + 1], "sessions");
  assert.equal(KIND_META.ledger.label, "Strategy ledger");
  assert.ok(KIND_META.ledger.w <= GRID_COLS && KIND_META.ledger.h >= KIND_META.ledger.minH);
  const spec = v2(chart({ kind: "chart" }), info("events", { y: 11 }), info("ledger", { y: 22 }), info("sessions", { y: 35 }));
  assert.ok(parseSpec(spec));
  assert.equal(parseSpec(v2(info("ledger"), info("ledger", { id: "l2", y: 12 }))), null, "once per layout");
  assert.equal(parseSpec({ version: 1, panels: [info("ledger")] }), null, "info panels need version 2");
  assert.equal(parsePanel({ ...info("ledger"), instrument_id: BTC }), null, "no chart settings on an info panel");
});

test("a version 2 layout saved before the ledger names it as a late panel and opens as saved", () => {
  const saved = v2(chart({ kind: "chart" }), info("history", { y: 11 }), info("sessions", { y: 25 }));
  const opened = openSpec(saved);
  assert.deepEqual(opened.spec, migrateToV3(saved));
  assert.deepEqual(missingLateKinds(saved), ["ledger"]);
  assert.deepEqual(missingLateKinds(saved, new Set(["ledger"])), []);
  assert.deepEqual(missingLateKinds(addInfoPanel(opened.spec, "ledger")), []);
  assert.ok(sameSpec(removePanel(addInfoPanel(opened.spec, "ledger"), "ledger"), opened.spec));
});

test("a version 1 layout gets the ledger with the other info panels, between events and the previous paper sessions", () => {
  const { spec } = openSpec(v1(chart()));
  const ys = (k: string) => spec.panels.find((p) => p.kind === k)?.y ?? -1;
  assert.ok(ys("ledger") > ys("events") && ys("ledger") < ys("sessions"));
  assert.deepEqual(missingLateKinds(spec), []);
});
