// Unit tests of the layout of a strategy tab (Patch D75): the same rules as the server, chart slots instead of coins, the default,
// what is drawn for a deployment with fewer coins than the layout names, and the edits.

import assert from "node:assert/strict";
import { test } from "node:test";
import { GRID_VERSION, MAX_PANELS, toGridItems, type GridItem } from "./layout.ts";
import {
  MAX_SLOT,
  TAB_INFO_KINDS,
  canAddTab,
  canonicalTab,
  defaultTabSpec,
  openTabSpec,
  parseTabLayouts,
  parseTabPanel,
  parseTabSpec,
  sameTab,
  tabAddChart,
  tabAddInfo,
  tabApplyPositions,
  tabConfigure,
  tabRemove,
  tabSetCompact,
  tabSetFit,
  toView,
  type TabSpec,
} from "./tab-layout.ts";

const chart = (over: Record<string, unknown> = {}) => ({ id: "c1", kind: "chart", slot: 0, interval: "1-MINUTE", chart: "candles", volume: true, x: 0, y: 0, w: 12, h: 33, ...over });
const info = (kind = "orders", over: Record<string, unknown> = {}) => ({ id: kind, kind, x: 0, y: 33, w: 24, h: 30, fit: true, ...over });
const doc = (...panels: unknown[]) => ({ version: 1, compact: true, panels });
const spec = (...panels: unknown[]): TabSpec => parseTabSpec(doc(...panels)) as TabSpec;
const COINS = ["BTCUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"];

test("a document is read exactly as the server reads it", () => {
  const d = doc(chart(), chart({ id: "c2", slot: 1, x: 12 }), info("orders"), info("events", { y: 63 }));
  assert.deepEqual(parseTabSpec(d), d);
  assert.deepEqual(parseTabSpec({ version: 1, panels: [] }), { version: 1, panels: [] }, "an absent `compact` stays absent");
});

test("what the server refuses is refused here", () => {
  const bad: unknown[] = [
    null, [], "x", { version: 2, panels: [] }, { version: "1", panels: [] }, { version: 1 }, { version: 1, panels: [], extra: 1 }, { version: 1, compact: null, panels: [] }, { version: 1, compact: 1, panels: [] },
    doc(chart({ instrument_id: "BTCUSDT-LINEAR.BYBIT" })), // a coin in a chart
    doc(chart({ slot: -1 })), doc(chart({ slot: MAX_SLOT + 1 })), doc(chart({ slot: 1.5 })), doc(chart({ slot: "0" })),
    doc(chart({ fit: true })), doc(chart({ interval: "2-MINUTE" })), doc(chart({ chart: "bars" })), doc(chart({ volume: 1 })),
    doc(info("orders", { slot: 0 })), doc(info("orders", { interval: "1-MINUTE" })), doc(info("orders", { fit: 1 })), doc(info("orders", { extra: 1 })),
    doc(info("equity")), doc(info("balances")), doc(info("ledger")), doc(info("sessions")), doc(info("indicator")), // the kinds a strategy tab does not hold
    doc(info("orders"), info("orders", { id: "o2", y: 70 })), // a kind twice
    doc(chart(), chart()), // an id twice
    doc(chart({ x: -1 })), doc(chart({ x: 21 })), doc(chart({ x: 13, w: 12 })), doc(chart({ w: 3 })), doc(chart({ w: 25 })), doc(chart({ h: 5 })), doc(chart({ h: 181 })), doc(chart({ y: 595, h: 7 })),
    doc(chart({ id: "" })), doc(chart({ id: "a b" })), doc(chart({ id: "x".repeat(17) })),
    { version: 1, panels: Array.from({ length: MAX_PANELS + 1 }, (_, n) => chart({ id: `c${n}` })) },
  ];
  for (const b of bad) assert.equal(parseTabSpec(b), null, JSON.stringify(b).slice(0, 90));
  assert.ok(parseTabSpec(doc(chart({ slot: MAX_SLOT, x: 20, w: 4, y: 594, h: 6 }))));
  for (const kind of TAB_INFO_KINDS) assert.ok(parseTabPanel(info(kind)), kind);
  assert.equal(parseTabPanel(chart({ kind: undefined })), null, "the kind is required");
});

test("the default: the strategy's chart(s), the Indicators block (D77), then Decision, Positions, Orders, Position history, Events, P&L, with no gap", () => {
  const one = defaultTabSpec(1);
  assert.deepEqual(one.panels.map((p) => p.kind), ["chart", "indicators", "decision", "positions", "orders", "history", "events", "pnl"]);
  assert.equal(one.compact, true);
  assert.ok(parseTabSpec(one), "valid for the server");
  const ys = one.panels.map((p) => [p.y, p.y + p.h]);
  for (let i = 1; i < ys.length; i++) assert.equal(ys[i][0], ys[i - 1][1], "each block starts where the block above ends");
  const three = defaultTabSpec(3);
  assert.deepEqual(three.panels.filter((p) => p.kind === "chart").map((p) => (p as { slot: number }).slot), [0, 1, 2]);
  assert.ok(parseTabSpec(three));
  assert.equal(defaultTabSpec(0).panels.filter((p) => p.kind === "chart").length, 1, "a deployment always has a first coin");
  assert.ok(parseTabSpec(defaultTabSpec(40)), "even for far more coins than a layout holds");
  assert.ok(defaultTabSpec(40).panels.length <= MAX_PANELS);
});

test("a chart whose slot the deployment has no coin for is not drawn and takes no room", () => {
  const s = spec(chart({ id: "c1", slot: 0 }), chart({ id: "c2", slot: 1, x: 12 }), chart({ id: "c3", slot: 2, x: 0, y: 33 }), info("orders", { y: 66 }));
  const one = toView(s, [COINS[0]]);
  assert.deepEqual(one.view.panels.map((p) => p.id), ["c1", "orders"]);
  assert.deepEqual(one.absent, ["c2", "c3"]);
  const items = toGridItems(one.view, { editing: false, folded: new Set(), measured: new Map() });
  assert.deepEqual(items.map((i) => i.i), ["c1", "orders"], "no grid item, so no room");
  const two = toView(s, COINS);
  assert.deepEqual(two.view.panels.map((p) => p.id), ["c1", "c2", "orders"]);
  assert.deepEqual(two.absent, ["c3"]);
  const c2 = two.view.panels.find((p) => p.id === "c2") as { instrument_id: string };
  assert.equal(c2.instrument_id, COINS[1], "slot 1 is the second coin");
  assert.equal(two.view.version, GRID_VERSION);
});

test("the same layout draws other coins for another deployment", () => {
  const s = spec(chart({ slot: 0 }));
  const a = toView(s, ["BTCUSDT-LINEAR.BYBIT"]).view.panels[0] as { instrument_id: string };
  const b = toView(s, ["SOLUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"]).view.panels[0] as { instrument_id: string };
  assert.deepEqual([a.instrument_id, b.instrument_id], ["BTCUSDT-LINEAR.BYBIT", "SOLUSDT-LINEAR.BYBIT"]);
});

test("positions from the grid reach the layout; a block that is not drawn keeps its place", () => {
  const s = spec(chart({ id: "c1", slot: 0 }), chart({ id: "c2", slot: 5, x: 12, y: 40 }), info("orders"));
  const items: GridItem[] = [{ i: "c1", x: 4, y: 2, w: 10, h: 20 }, { i: "orders", x: 0, y: 22, w: 24, h: 30 }, { i: "c2", x: 0, y: 0, w: 4, h: 6 }];
  const next = tabApplyPositions(s, COINS, items);
  const by = (id: string) => next.panels.find((p) => p.id === id)!;
  assert.deepEqual([by("c1").x, by("c1").y, by("c1").w, by("c1").h], [4, 2, 10, 20]);
  assert.deepEqual([by("orders").y], [22]);
  assert.deepEqual([by("c2").x, by("c2").y, by("c2").w, by("c2").h], [12, 40, 12, 33], "slot 5 does not exist for this deployment: untouched");
  assert.equal(tabApplyPositions(next, COINS, items), next, "the same object when nothing moved");
  const clamped = tabApplyPositions(s, COINS, [{ i: "c1", x: 30, y: 0, w: 99, h: 1 }]);
  assert.ok(parseTabSpec(clamped), "what is stored stays inside the grid");
  const folded = tabApplyPositions(s, COINS, [{ i: "orders", x: 0, y: 5, w: 24, h: 3 }], new Set(["orders"]));
  assert.equal(folded.panels.find((p) => p.id === "orders")!.h, 30, "a folded block keeps its stored height");
});

test("edits: add a chart or a block, remove, configure a chart, fit, compact (each returns the same object when nothing changes)", () => {
  let s = spec(chart(), info("orders"));
  s = tabAddChart(s, 1);
  assert.equal(s.panels.length, 3);
  assert.equal((s.panels[2] as { slot: number }).slot, 1);
  assert.equal(s.panels[2].y, 63, "below the others");
  assert.equal(tabAddChart(s, MAX_SLOT + 1), s);
  s = tabAddInfo(s, "events");
  assert.equal(s.panels.at(-1)!.kind, "events");
  assert.equal(tabAddInfo(s, "events"), s, "a kind is only once");
  assert.equal(tabAddInfo(s, "equity" as never), s, "the account's blocks do not exist here");
  assert.ok(canAddTab(s, "chart"));
  assert.ok(!canAddTab(s, "events"));
  const full = { ...s, panels: Array.from({ length: MAX_PANELS }, (_, n) => ({ ...(s.panels[0] as object), id: `c${n}` }) as TabSpec["panels"][number]) };
  assert.ok(!canAddTab(full, "chart"));
  assert.equal(tabAddChart(full, 0), full);
  const cfg = tabConfigure(s, "c1", { slot: 1, interval: "5-MINUTE", chart: "line", volume: false });
  assert.deepEqual([(cfg.panels[0] as { slot: number }).slot, (cfg.panels[0] as { interval: string }).interval, (cfg.panels[0] as { chart: string }).chart], [1, "5-MINUTE", "line"]);
  assert.equal(tabConfigure(s, "c1", { interval: "nonsense" }), s);
  assert.equal(tabConfigure(s, "orders", { slot: 1 }), s, "an info block has no chart settings");
  assert.equal(tabConfigure(s, "c1", { slot: 99 }), s);
  assert.equal(tabSetFit(s, "orders", true), s);
  assert.equal((tabSetFit(s, "orders", false).panels.find((p) => p.id === "orders") as { fit: boolean }).fit, false);
  assert.equal(tabSetFit(s, "c1", false), s, "a chart has no fit");
  assert.equal(tabSetCompact(s, true), s);
  assert.equal(tabSetCompact(s, false).compact, false);
  assert.equal(tabRemove(s, "nope"), s);
  assert.equal(tabRemove(s, "orders").panels.some((p) => p.id === "orders"), false);
});

test("the canonical form is stable, ordered by place, and writes fit and compact out", () => {
  const a = spec(info("orders", { fit: undefined, y: 40 }), chart({ id: "z", x: 12 }), chart({ id: "a" }));
  const c = canonicalTab(a);
  assert.deepEqual(c.panels.map((p) => p.id), ["a", "z", "orders"]);
  assert.equal(c.compact, true);
  assert.equal((c.panels[2] as { fit: boolean }).fit, true);
  assert.deepEqual(Object.keys(c.panels[0]), ["id", "kind", "slot", "interval", "chart", "volume", "x", "y", "w", "h"]);
  assert.ok(parseTabSpec(c), "what is sent is valid");
  assert.ok(sameTab(a, c));
  assert.ok(!sameTab(a, tabSetCompact(a, false)));
  assert.ok(sameTab({ version: 1, panels: [] }, { version: 1, compact: true, panels: [] }), "absent compact is on");
});

test("what a strategy tab opens with: its own layout, else the shared one, else the default", () => {
  const own = spec(chart({ id: "mine" }));
  const shared = spec(info("pnl"));
  const l = (over: Record<string, unknown>) => ({ own: null, ownInvalid: false, shared: null, sharedInvalid: false, ownCount: 0, ...over }) as Parameters<typeof openTabSpec>[0];
  assert.deepEqual(openTabSpec(l({ own, shared }), 2), { spec: own, source: "own" });
  assert.deepEqual(openTabSpec(l({ shared }), 2), { spec: shared, source: "shared" });
  assert.equal(openTabSpec(l({}), 2).source, "default");
  assert.equal(openTabSpec(null, 2).source, "default", "before the server has answered");
  assert.equal(openTabSpec(l({ ownInvalid: true }), 1).source, "default", "an unreadable layout is not used");
  assert.equal(openTabSpec(l({}), 2).spec.panels.filter((p) => p.kind === "chart").length, 2);
});

test("the server's answer: layouts that cannot be read are never fatal", () => {
  const good = doc(chart());
  assert.deepEqual(parseTabLayouts({ own: { spec: good, invalid: false }, shared: null, own_count: 3 }), { own: good, ownInvalid: false, shared: null, sharedInvalid: false, ownCount: 3 });
  const bad = parseTabLayouts({ own: { spec: null, invalid: true }, shared: { spec: { version: 9, panels: [] }, invalid: false }, own_count: -2 });
  assert.equal(bad.own, null);
  assert.equal(bad.ownInvalid, true);
  assert.equal(bad.shared, null);
  assert.equal(bad.sharedInvalid, true);
  assert.equal(bad.ownCount, 0);
  for (const junk of [null, undefined, 5, "x", [], { own: 5, shared: [] }]) {
    const r = parseTabLayouts(junk);
    assert.deepEqual([r.own, r.shared, r.ownCount], [null, null, 0]);
  }
});
