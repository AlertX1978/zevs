// Patch D77: the "indicators" block kind in the layout model: the All tab's layout (layout.ts) and a strategy tab's layout (tab-layout.ts).
// The same rules as the two server validators (platform/api/layouts.py, tab_layouts.py).

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  GRID_VERSION,
  INDICATORS_KIND,
  INFO_KINDS,
  KIND_META,
  MAX_PANELS,
  PICKER_KINDS,
  addInfoPanel,
  applyPositions,
  canAdd,
  canonical,
  defaultViewSpec,
  fullDefaultLayout,
  migrateToV3,
  openSpec,
  ownsCell,
  panelFit,
  parsePanel,
  parseSaved,
  parseSpec,
  serialize,
  setFit,
  toGridItems,
  withInfoPanels,
  type LayoutSpec,
} from "./layout.ts";
import {
  DEFAULT_INDICATORS_H,
  MAX_SLOT,
  canAddTab,
  canonicalTab,
  defaultTabSpec,
  parseTabPanel,
  parseTabSpec,
  tabAddIndicators,
  tabApplyPositions,
  tabConfigure,
  tabRemove,
  tabSetFit,
  toView,
  type TabSpec,
} from "./tab-layout.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const ind = (over: Record<string, unknown> = {}) => ({ id: "indicators", kind: "indicators", x: 0, y: 0, w: 24, h: 45, ...over });
const doc3 = (...panels: unknown[]) => ({ version: 3, compact: true, panels });
const tabInd = (over: Record<string, unknown> = {}) => ({ id: "i1", kind: "indicators", slot: 0, x: 0, y: 0, w: 24, h: 45, ...over });
const tabDoc = (...panels: unknown[]) => ({ version: 1, compact: true, panels });

// ---- the "All" tab's layout -------------------------------------------------------------------------

test("an indicators block is read and written back exactly, in a version 3 layout only", () => {
  const d = doc3(ind());
  assert.deepEqual(parseSpec(d), d);
  assert.deepEqual(JSON.parse(serialize(parseSpec(d) as LayoutSpec)), { version: 3, compact: true, panels: [{ id: "indicators", kind: "indicators", x: 0, y: 0, w: 24, h: 45 }] }, "no `fit` is written for it");
  assert.equal(parseSpec({ version: 2, panels: [ind({ w: 12, h: 15 })] }), null, "an older version does not hold it");
  assert.equal(parseSpec({ version: 1, panels: [ind({ w: 12, h: 15 })] }), null);
  assert.equal(parsePanel(ind(), 2), null);
  assert.ok(parsePanel(ind(), 3));
});

test("an indicators block with `fit`, a coin, an interval or any unknown key is refused; it exists once", () => {
  for (const extra of [{ fit: true }, { fit: false }, { instrument_id: BTC }, { interval: "1-MINUTE" }, { chart: "candles" }, { volume: true }, { slot: 0 }, { extra: 1 }]) {
    assert.equal(parseSpec(doc3(ind(extra))), null, JSON.stringify(extra));
  }
  assert.equal(parseSpec(doc3(ind(), ind({ id: "i2", y: 45 }))), null, "single-instance");
  assert.equal(parseSpec(doc3(ind({ w: 3 }))), null, "the box limits of version 3 apply");
  assert.equal(parseSpec(doc3(ind({ h: 181 }))), null);
  assert.equal(parseSpec(doc3(ind({ x: 13, w: 12 }))), null);
  assert.ok(parseSpec(doc3(ind({ x: 12, w: 12 }))));
});

test("every other info panel is unchanged: `fit` still allowed, the kinds list is the old one", () => {
  assert.ok(parseSpec(doc3({ id: "orders", kind: "orders", x: 0, y: 0, w: 24, h: 33, fit: true })));
  assert.deepEqual([...INFO_KINDS], ["deployments", "pnl", "equity", "decision", "balances", "positions", "history", "orders", "events", "ledger", "sessions"]);
  assert.deepEqual([...PICKER_KINDS], [...INFO_KINDS, "indicators"]);
});

test("the picker adds it once, without `fit`, in a version 3 layout; Fit to content never applies to it", () => {
  const empty: LayoutSpec = { version: 3, panels: [] };
  assert.equal(canAdd(empty, INDICATORS_KIND), true);
  const one = addInfoPanel(empty, INDICATORS_KIND);
  assert.equal(one.panels.length, 1);
  const p = one.panels[0];
  assert.equal(p.kind, "indicators");
  assert.equal("fit" in p, false);
  assert.equal(p.h, KIND_META.indicators.h);
  assert.equal(canAdd(one, INDICATORS_KIND), false, "only once");
  assert.equal(addInfoPanel(one, INDICATORS_KIND), one);
  assert.equal(panelFit(p), false, "it fills its cell like a chart");
  assert.equal(ownsCell(p), true);
  assert.equal(setFit(one, p.id, true), one, "setFit leaves it alone");
  assert.ok(parseSpec(one), "what the picker makes is a valid document");
  assert.equal(canAdd({ version: 3, panels: Array.from({ length: MAX_PANELS }, (_, n) => ({ id: `p${n}`, kind: "orders" as const, x: 0, y: n, w: 4, h: 6 })) }, INDICATORS_KIND), false, "a full layout takes no more");
});

test("it keeps its stored height (no content height), and the grid may resize it from its kind's minimum", () => {
  const spec: LayoutSpec = { version: 3, panels: [{ id: "indicators", kind: "indicators", x: 0, y: 0, w: 24, h: 45 }] };
  const calm = { editing: false, folded: new Set<string>(), measured: new Map([["indicators", 7]]) };
  assert.equal(toGridItems(spec, calm)[0].h, 45, "a measured content height is not used");
  const edit = toGridItems(spec, { ...calm, editing: true })[0];
  assert.equal(edit.minH, KIND_META.indicators.minH);
  assert.equal(edit.minW, Math.max(4, KIND_META.indicators.minW));
  const moved = applyPositions(spec, [{ i: "indicators", x: 0, y: 3, w: 24, h: 10 }]);
  assert.equal(moved.panels[0].h, KIND_META.indicators.minH, "never below the kind's minimum");
});

test("the default view of the All tab and the default arrangement do not hold the block", () => {
  assert.ok(!defaultViewSpec([BTC, ETH]).panels.some((p) => p.kind === "indicators"));
  const full = fullDefaultLayout([BTC, ETH]);
  assert.ok(!full.spec.panels.some((p) => p.kind === "indicators"));
  assert.equal(withInfoPanels({ version: 3, panels: [] }, true).spec.panels.length, INFO_KINDS.length);
  const v2: LayoutSpec = { version: 2, panels: [{ id: "orders", kind: "orders", x: 0, y: 0, w: 12, h: 11 }] };
  assert.ok(!openSpec(v2).spec.panels.some((p) => p.kind === "indicators"));
  const v1: LayoutSpec = { version: 1, panels: [] };
  assert.ok(!migrateToV3(v1).panels.some((p) => p.kind === "indicators"));
});

test("a layout with the block is canonical without `fit` and round-trips", () => {
  const spec = parseSpec(doc3({ id: "orders", kind: "orders", x: 0, y: 45, w: 24, h: 33, fit: true }, ind())) as LayoutSpec;
  const c = canonical(spec);
  assert.deepEqual(c.panels.map((p) => p.kind), ["indicators", "orders"], "ordered by row");
  assert.equal("fit" in c.panels[0], false);
  assert.equal((c.panels[1] as { fit: boolean }).fit, true);
  assert.deepEqual(parseSpec(c), c);
});

test("a saved layout that holds the block is read (not left out as an unknown kind)", () => {
  const saved = parseSaved({ id: "l1", name: "A", is_default: false, created_at: 1, updated_at: 2, spec: doc3(ind(), { id: "x", kind: "teleport", x: 0, y: 50, w: 4, h: 6 }) });
  assert.ok(saved);
  assert.equal(saved.invalid, false);
  assert.equal(saved.dropped, 1, "only the really unknown kind is dropped");
  assert.deepEqual(saved.spec.panels.map((p) => p.kind), ["indicators"]);
});

// ---- a strategy tab's layout ------------------------------------------------------------------------------

test("a tab block of kind indicators has a slot and the box, nothing else, and may be there several times", () => {
  assert.ok(parseTabPanel(tabInd()));
  assert.ok(parseTabPanel(tabInd({ slot: MAX_SLOT })));
  for (const bad of [{ slot: undefined }, { slot: -1 }, { slot: MAX_SLOT + 1 }, { slot: 1.5 }, { slot: "0" }, { fit: true }, { fit: false }, { interval: "1-MINUTE" }, { chart: "candles" }, { volume: true }, { instrument_id: BTC }, { extra: 1 }, { w: 3 }, { h: 5 }, { x: 13, w: 12 }, { y: 595, h: 7 }]) {
    assert.equal(parseTabPanel(tabInd(bad)), null, JSON.stringify(bad));
  }
  assert.ok(parseTabSpec(tabDoc(tabInd(), tabInd({ id: "i2", slot: 1, y: 45 }))), "one per coin");
  assert.equal(parseTabSpec(tabDoc(tabInd(), tabInd())), null, "an id twice");
  const d = tabDoc(tabInd());
  assert.deepEqual(parseTabSpec(d), d);
});

test("the tab edits: add (slot), change the coin, remove; Fit never applies; the canonical form has no `fit`", () => {
  const empty: TabSpec = { version: 1, panels: [] };
  assert.equal(canAddTab(empty, INDICATORS_KIND), true);
  const one = tabAddIndicators(empty, 1);
  assert.deepEqual(one.panels.map((p) => [p.kind, (p as { slot: number }).slot]), [["indicators", 1]]);
  assert.ok(parseTabSpec(one));
  assert.equal(tabAddIndicators(empty, MAX_SLOT + 1), empty);
  const two = tabAddIndicators(one, 0);
  assert.equal(two.panels.length, 2);
  assert.equal(canAddTab(two, INDICATORS_KIND), true, "several are allowed");
  const id = one.panels[0].id;
  assert.equal((tabConfigure(one, id, { slot: 3 }).panels[0] as { slot: number }).slot, 3);
  assert.equal(tabConfigure(one, id, { slot: 1 }), one, "nothing changes");
  assert.equal(tabConfigure(one, id, { slot: 99 }), one);
  assert.equal(tabSetFit(one, id, true), one);
  assert.equal(tabRemove(one, id).panels.length, 0);
  assert.deepEqual(canonicalTab(one).panels[0], { id, kind: "indicators", slot: 1, x: 0, y: 0, w: 24, h: KIND_META.indicators.h });
  assert.equal(canAddTab({ version: 1, panels: Array.from({ length: MAX_PANELS }, (_, n) => ({ id: `p${n}`, kind: "chart" as const, slot: 0, interval: "1-MINUTE", chart: "candles" as const, volume: true, x: 0, y: n, w: 4, h: 6 })) }, INDICATORS_KIND), false);
});

test("a block whose slot has no coin is not drawn, takes no room and stays in the layout; one with a coin is drawn with its coin", () => {
  const spec = parseTabSpec(tabDoc(tabInd({ id: "i1", slot: 0 }), tabInd({ id: "i2", slot: 1, y: 45 }), tabInd({ id: "i3", slot: 2, y: 90 }))) as TabSpec;
  const view = toView(spec, [BTC, ETH]);
  assert.deepEqual(view.view.panels.map((p) => [p.id, p.kind, (p as { coin?: string }).coin]), [["i1", "indicators", BTC], ["i2", "indicators", ETH]]);
  assert.deepEqual(view.absent, ["i3"]);
  assert.equal(spec.panels.length, 3, "the stored layout still has it");
  const one = toView(spec, [BTC]);
  assert.deepEqual(one.view.panels.map((p) => p.id), ["i1"]);
  assert.deepEqual(one.absent, ["i2", "i3"]);
  // saving what the grid reports must not delete the block that is not drawn
  const moved = tabApplyPositions(spec, [BTC], [{ i: "i1", x: 0, y: 0, w: 24, h: 30 }]);
  assert.equal(moved.panels.length, 3);
  assert.equal(moved.panels[0].h, 30);
  assert.deepEqual(moved.panels.slice(1), spec.panels.slice(1), "the blocks that are not drawn keep their place");
});

// ---- the generated default of a strategy tab -------------------------------------------------------------------

interface Box {
  id: string;
  kind: string;
  x: number;
  y: number;
  w: number;
  h: number;
  slot?: number;
}

function assertNoOverlap(panels: Box[]) {
  for (let i = 0; i < panels.length; i++) {
    for (let j = i + 1; j < panels.length; j++) {
      const a = panels[i];
      const b = panels[j];
      const apart = a.x + a.w <= b.x || b.x + b.w <= a.x || a.y + a.h <= b.y || b.y + b.h <= a.y;
      assert.ok(apart, `${a.id} and ${b.id} overlap`);
    }
  }
}

/** a block starts at the top or directly under a block that ends exactly where it starts and shares a column with it: no gap */
function assertNoGap(panels: Box[]) {
  for (const p of panels) {
    if (p.y === 0) continue;
    const above = panels.some((q) => q.y + q.h === p.y && q.x < p.x + p.w && p.x < q.x + q.w);
    assert.ok(above, `${p.id} has a gap above it`);
  }
}

for (const coins of [1, 2, 5, 20]) {
  test(`the default of a strategy tab with ${coins} coin${coins === 1 ? "" : "s"}: an Indicators block under the chart(s), no gap, no overlap, valid for the server`, () => {
    const spec = defaultTabSpec(coins);
    const panels = spec.panels as Box[];
    assert.ok(parseTabSpec(spec), "valid");
    assert.ok(panels.length <= MAX_PANELS);
    assertNoOverlap(panels);
    assertNoGap(panels);
    const charts = panels.filter((p) => p.kind === "chart");
    const inds = panels.filter((p) => p.kind === "indicators");
    assert.equal(charts.length, Math.min(coins, 12));
    assert.ok(inds.length >= 1);
    assert.equal(inds.length, Math.min(charts.length, MAX_PANELS - charts.length - 6), "as many as fit under the cap of 24 blocks");
    for (const i of inds) {
      const chart = charts.find((c) => c.slot === i.slot);
      assert.ok(chart, "its chart exists");
      assert.equal(i.y, (chart as Box).y + (chart as Box).h, "directly under its chart");
      assert.equal(i.x, (chart as Box).x);
      assert.equal(i.w, (chart as Box).w);
    }
    // the info blocks come after, in the old order, full width
    const rest = panels.filter((p) => p.kind !== "chart" && p.kind !== "indicators");
    assert.deepEqual(rest.map((p) => p.kind), ["decision", "positions", "orders", "history", "events", "pnl"]);
    for (const r of rest) assert.equal(r.w, 24);
    assert.ok(rest[0].y >= Math.max(...[...charts, ...inds].map((p) => p.y + p.h)), "under every chart block");
  });
}

test("the default for one coin is the chart and the Indicators block, both full width", () => {
  const [c, i] = defaultTabSpec(1).panels as Box[];
  assert.deepEqual([c.kind, c.x, c.y, c.w, c.h], ["chart", 0, 0, 24, 33]);
  assert.deepEqual([i.kind, i.slot, i.x, i.y, i.w, i.h], ["indicators", 0, 0, 33, 24, DEFAULT_INDICATORS_H]);
});

test("the version of a layout that holds the block is 3 (the tab layout is its own version 1)", () => {
  assert.equal(GRID_VERSION, 3);
  assert.equal(defaultTabSpec(2).version, 1);
});
