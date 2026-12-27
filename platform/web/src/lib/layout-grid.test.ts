// Unit tests of the finer Monitor grid (Patch D74): layout version 3, the exact conversion of versions 1 and 2, the height a
// block is drawn with (fit, folded, editing), the default view and the free placement. Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import { freeCompactor } from "./grid-compactors.ts";
import {
  CELL_PAD,
  FIT_MIN_ROWS,
  FOLDED_FALLBACK_ROWS,
  GRID_COLS,
  GRID_GAP,
  INFO_KINDS,
  KIND_META,
  MAX_H,
  MAX_PANELS,
  MAX_ROWS,
  MIN_W,
  ROW_HEIGHT,
  applyPositions,
  canonical,
  defaultLayout,
  defaultViewSpec,
  fullDefaultLayout,
  isChart,
  migrateToV3,
  openSpec,
  panelFit,
  parsePanel,
  parseSaved,
  parseSpec,
  rowsForPx,
  sameSpec,
  serialize,
  setCompact,
  setFit,
  shownHeight,
  stackedItems,
  toGridItems,
  type AnyPanel,
  type InfoPanelSpec,
  type LayoutSpec,
  type PanelSpec,
  type ShownView,
} from "./layout.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";

const chart = (over: Partial<PanelSpec> = {}): PanelSpec => ({ id: "p1", instrument_id: BTC, interval: "1-SECOND", chart: "candles", volume: true, x: 0, y: 0, w: 6, h: 11, ...over });
const info = (kind: InfoPanelSpec["kind"], over: Partial<InfoPanelSpec> = {}): InfoPanelSpec => ({ id: kind, kind, x: 0, y: 0, w: 12, h: 9, ...over });
const doc = (version: 1 | 2 | 3, ...panels: AnyPanel[]): LayoutSpec => ({ version, panels });
const view = (over: Partial<ShownView> = {}): ShownView => ({ editing: false, folded: new Set<string>(), measured: new Map<string, number>(), ...over });
const rows = (id: string, n: number) => new Map([[id, n]]);

// ---- the exact conversion -------------------------------------------------------------------------------------

test("a version 1 and a version 2 layout become version 3 by x and w times 2, y and h times 3", () => {
  const old1 = doc(1, chart({ id: "a", x: 0, y: 0, w: 6, h: 11 }), chart({ id: "b", x: 6, y: 0, w: 6, h: 11 }), chart({ id: "c", x: 3, y: 11, w: 9, h: 7 }));
  const v1 = migrateToV3(old1);
  assert.equal(v1.version, 3);
  assert.equal(v1.compact, true);
  assert.deepEqual(v1.panels.map((p) => [p.x, p.y, p.w, p.h]), [[0, 0, 12, 33], [12, 0, 12, 33], [6, 33, 18, 21]]);
  const old2 = doc(2, chart({ id: "a", kind: "chart", x: 2, y: 5, w: 4, h: 8 }), info("equity", { x: 1, y: 13, w: 11, h: 15 }), info("pnl", { y: 28, h: 6, w: 2, x: 10 }));
  const v2 = migrateToV3(old2);
  assert.deepEqual(v2.panels.map((p) => [p.x, p.y, p.w, p.h]), [[4, 15, 8, 24], [2, 39, 22, 45], [20, 84, 4, 18]]);
  assert.deepEqual(v2.panels.filter((p) => !isChart(p)).map((p) => (p as InfoPanelSpec).fit), [true, true], "info panels follow their content, the stored height is the maximum");
  assert.equal("fit" in v2.panels[0], false, "a chart has no fit");
  assert.ok(parseSpec(v1) && parseSpec(v2), "the result is a valid version 3 document");
  assert.equal(old1.version, 1, "the argument is not changed");
  assert.equal(old1.panels[0].w, 6);
});

test("the conversion is exact in pixels: heights, offsets and widths are what the old grid drew", () => {
  // old grid: rows of 28 px with 14 px gaps (a block of h rows is 28h + 14(h-1) = 42h - 14 px, offset y * 42), 12 columns with 14 px gaps.
  // new grid: rows of 14 px, no margin, 7 px cell padding (a block of H rows is 14H - 14 px visible, offset 14y, 24 columns) and
  // the container 14 px wider than the page (7 px out on each side)
  for (const [x, y, w, h] of [[0, 0, 6, 11], [6, 0, 6, 11], [3, 11, 9, 7], [0, 30, 12, 6], [10, 2, 2, 60]] as const) {
    const p = migrateToV3(doc(1, chart({ x, y, w, h }))).panels[0];
    assert.equal(14 * p.h - GRID_GAP, 28 * h + 14 * (h - 1), `height of ${h} rows`);
    assert.equal(ROW_HEIGHT * p.y, 42 * y, `offset of row ${y}`); // the container starts 7 px above the page, the cell pads 7 px
    for (const page of [320, 800, 1235, 1440]) {
      const oldCol = (page - 11 * 14) / 12;
      const oldLeft = x * (oldCol + 14);
      const oldWidth = w * oldCol + (w - 1) * 14;
      const newCol = (page + 2 * CELL_PAD) / GRID_COLS;
      const newLeft = p.x * newCol; // the container starts 7 px left of the page, the cell pads 7 px: they cancel
      const newWidth = p.w * newCol - 2 * CELL_PAD;
      assert.ok(Math.abs(newLeft - oldLeft) < 1e-9, `left of col ${x} at ${page}`);
      assert.ok(Math.abs(newWidth - oldWidth) < 1e-9, `width of ${w} cols at ${page}`);
    }
  }
});

test("opening an older layout is the same as converting it; a version 3 layout opens unchanged (idempotent)", () => {
  const old = doc(2, chart({ id: "a", kind: "chart" }), info("equity", { y: 11 }));
  const once = openSpec(old).spec;
  assert.deepEqual(once, migrateToV3(old));
  assert.equal(openSpec(once).spec, once, "a version 3 layout is returned as it is");
  assert.equal(migrateToV3(once), once);
  assert.deepEqual(migrateToV3(migrateToV3(old)), migrateToV3(old));
  const v1 = openSpec(doc(1, chart())).spec;
  assert.equal(v1.version, 3);
  assert.ok((v1.panels.filter((p) => !isChart(p)) as InfoPanelSpec[]).every((p) => p.fit === true));
  assert.ok(sameSpec(old, once), "an older layout and its conversion are the same document on the wire");
});

// ---- version 3 on the wire --------------------------------------------------------------------------------------

test("version 3: limits of the 24-column grid, and each older version keeps its own", () => {
  const wide = (over: Partial<PanelSpec>) => parsePanel(chart({ w: 12, h: 33, ...over }), 3);
  assert.ok(wide({ x: 12 }), "x + w = 24");
  assert.ok(wide({ x: 20, w: 4 }));
  assert.equal(wide({ x: 13 }), null, "x + w beyond 24");
  assert.equal(wide({ w: 3 }), null, "narrower than 4");
  assert.ok(wide({ w: 4, h: 6 }));
  assert.equal(wide({ h: 5 }), null);
  assert.ok(wide({ h: MAX_H }));
  assert.equal(wide({ h: MAX_H + 1 }), null);
  assert.ok(wide({ y: MAX_ROWS - 33 }));
  assert.equal(wide({ y: MAX_ROWS - 32 }), null, "y + h beyond the rows");
  assert.equal(wide({ x: 1.5 }), null);
  // version 1 and 2 keep 12 columns, 200 rows, heights 6..60
  assert.equal(parsePanel(chart({ x: 8, w: 6 }), 1), null);
  assert.equal(parsePanel(chart({ w: 13 }), 2), null);
  assert.equal(parsePanel(chart({ h: 61 }), 2), null);
  assert.equal(parsePanel(chart({ y: 195, h: 10 }), 1), null);
  assert.ok(parsePanel(chart({ x: 10, w: 2, y: 190, h: 10 }), 1));
  assert.equal(parsePanel(chart({ w: 2 }), 3), null, "2 columns are fine in version 2 only");
  assert.ok(parsePanel(chart({ w: 2 }), 2));
  assert.equal(MIN_W, 4);
});

test("fit and compact exist in version 3 only: fit on an info panel, compact on the layout", () => {
  const ok = doc(3, chart({ id: "c", kind: "chart", w: 12, h: 33 }), info("pnl", { y: 33, w: 24, h: 30, fit: false }), info("equity", { y: 63, w: 24, h: 45, fit: true }));
  assert.deepEqual(parseSpec({ ...ok, compact: false }), { ...ok, compact: false });
  assert.deepEqual(parseSpec(ok), ok);
  assert.equal(parseSpec({ ...doc(2, info("pnl")), compact: true }), null, "compact needs version 3");
  assert.equal(parseSpec(doc(2, info("pnl", { fit: true }))), null, "fit needs version 3");
  assert.equal(parseSpec(doc(1, chart(), { ...chart(), fit: true } as never)), null);
  assert.equal(parsePanel({ ...chart({ w: 12, h: 33 }), fit: true }, 3), null, "a chart has no fit");
  assert.equal(parsePanel({ ...chart({ w: 12, h: 33 }), kind: "chart", fit: false }, 3), null);
  assert.equal(parsePanel({ ...info("pnl", { w: 24, h: 30 }), fit: "yes" }, 3), null, "fit is a boolean");
  assert.equal(parseSpec({ ...ok, compact: "yes" }), null, "compact is a boolean");
  assert.equal(parseSpec({ ...ok, compact: null }), null);
  assert.equal(parseSpec({ ...ok, extra: 1 }), null, "unknown keys are refused");
  assert.equal(parseSpec({ version: 3, panels: [{ ...info("pnl", { w: 24, h: 30 }), extra: 1 }] }), null);
  assert.equal(parseSpec({ version: 3, panels: [info("pnl", { w: 13, x: 12, h: 30 })] }), null, "x + w beyond 24");
});

test("canonical writes version 3 with fit and compact in one fixed order, and survives a round trip", () => {
  const spec = doc(3, info("pnl", { id: "b", y: 33, w: 24, h: 30 }), chart({ id: "a", w: 12, h: 33 }));
  const c = canonical(spec);
  const json = JSON.parse(serialize(spec));
  assert.deepEqual(Object.keys(json), ["version", "compact", "panels"]);
  assert.equal(json.compact, true, "absent compact is written as on");
  assert.deepEqual(json.panels.map((p: { id: string }) => p.id), ["a", "b"], "ordered by row, column, id");
  assert.deepEqual(Object.keys(json.panels[0]), ["id", "kind", "instrument_id", "interval", "chart", "volume", "x", "y", "w", "h"]);
  assert.deepEqual(Object.keys(json.panels[1]), ["id", "kind", "x", "y", "w", "h", "fit"]);
  assert.equal(json.panels[1].fit, true, "absent fit is written as on");
  assert.deepEqual(parseSpec(c), c);
  assert.deepEqual(parseSpec(JSON.parse(serialize(c))), c);
  const off = setCompact(setFit(spec, "b", false), false);
  const offJson = JSON.parse(serialize(off));
  assert.equal(offJson.compact, false);
  assert.equal(offJson.panels[1].fit, false);
  assert.deepEqual(parseSpec(offJson), canonical(off));
  assert.ok(!sameSpec(spec, off));
  assert.ok(sameSpec(spec, setCompact(setFit(spec, "b", true), true)), "the default and the explicit default are the same document");
});

test("a saved version 3 layout is read as saved; an unknown version stays unreadable, not lost", () => {
  const raw = { id: "i", name: "Grid", is_default: false, created_at: 1, updated_at: 2, spec: { version: 3, compact: false, panels: [info("pnl", { w: 24, h: 30, fit: false })] } };
  const saved = parseSaved(raw);
  assert.equal(saved?.invalid, false);
  assert.deepEqual(saved?.spec, raw.spec);
  assert.equal(parseSaved({ ...raw, spec: { ...raw.spec, version: 4 } })?.invalid, true, "a newer version is listed as unreadable");
});

// ---- the height a block is drawn with ------------------------------------------------------------------------------

test("rowsForPx rounds a content height up to whole rows of the finer grid", () => {
  assert.equal(rowsForPx(0), 1);
  assert.equal(rowsForPx(14), 2);
  assert.equal(rowsForPx(15), 3);
  assert.equal(rowsForPx(70), 6);
  assert.equal(rowsForPx(71), 7);
  for (const px of [1, 13, 14, 27, 28, 100, 333, 1234]) assert.ok(14 * rowsForPx(px) - GRID_GAP >= px, `${px} px fit in their rows`);
  for (const px of [14, 28, 100, 333]) assert.ok(14 * (rowsForPx(px) - 1) - GRID_GAP < px, `${px} px do not get a spare row`);
});

test("a fit panel is as high as its content, at most its stored height; the stored height is only the maximum", () => {
  const p = info("pnl", { w: 24, h: 30, fit: true });
  assert.equal(shownHeight(p, view({ measured: rows("pnl", 12) })), 12, "content shorter than h");
  assert.equal(shownHeight(p, view({ measured: rows("pnl", 30) })), 30, "content as high as h");
  assert.equal(shownHeight(p, view({ measured: rows("pnl", 50) })), 30, "content longer than h: it scrolls inside");
  assert.equal(shownHeight(p, view({ measured: rows("pnl", 1) })), FIT_MIN_ROWS, "never lower than a header and a line");
  assert.equal(shownHeight(p, view()), 30, "not measured yet: the stored height");
  assert.equal(shownHeight(p, view({ measured: rows("pnl", 0) })), 0, "a panel that draws nothing takes no room");
  assert.equal(p.h, 30, "nothing writes the measured height back");
  assert.equal(shownHeight({ ...p, fit: undefined }, view({ measured: rows("pnl", 12) })), 12, "absent fit is on");
  assert.equal(shownHeight({ ...p, fit: false }, view({ measured: rows("pnl", 12) })), 30, "fit off: the set height");
  assert.equal(shownHeight(chart({ w: 12, h: 33 }), view({ measured: rows("p1", 12) })), 33, "a chart has no natural height");
  assert.ok(panelFit(p) && !panelFit({ ...p, fit: false }) && !panelFit(chart()));
});

test("while editing every block shows its set size", () => {
  const p = info("pnl", { w: 24, h: 30 });
  assert.equal(shownHeight(p, view({ editing: true, measured: rows("pnl", 12) })), 30);
  assert.equal(toGridItems(doc(3, p), view({ editing: true, measured: rows("pnl", 12) }))[0].h, 30);
});

test("a folded block takes only its header, in every case, and its stored height is untouched", () => {
  const folded = new Set(["pnl", "p1"]);
  const p = info("pnl", { w: 24, h: 30 });
  assert.equal(shownHeight(p, view({ folded, measured: rows("pnl", 5) })), 5);
  assert.equal(shownHeight(p, view({ folded, editing: true, measured: rows("pnl", 5) })), 5, "also while editing");
  assert.equal(shownHeight({ ...p, fit: false }, view({ folded, measured: rows("pnl", 5) })), 5, "also with fit off");
  assert.equal(shownHeight(chart({ w: 12, h: 33 }), view({ folded, measured: rows("p1", 6) })), 6, "a chart too");
  assert.equal(shownHeight(p, view({ folded })), FOLDED_FALLBACK_ROWS, "until its header is measured");
  assert.equal(shownHeight(p, view({ folded, measured: rows("pnl", 99) })), 30, "never higher than the stored height");
  const items = toGridItems(doc(3, p), view({ folded, measured: rows("pnl", 5) }));
  assert.deepEqual([items[0].h, items[0].minH, items[0].maxH], [5, 5, 5], "and it cannot be resized while folded");
  assert.equal(p.h, 30);
});

test("outside editing a block cannot be resized (min = max = the drawn height); while editing it can", () => {
  const spec = doc(3, info("pnl", { w: 24, h: 30 }));
  const idle = toGridItems(spec, view({ measured: rows("pnl", 12) }))[0];
  assert.deepEqual([idle.h, idle.minH, idle.maxH], [12, 12, 12]);
  const edit = toGridItems(spec, view({ editing: true }))[0];
  assert.deepEqual([edit.h, edit.minH, edit.maxH, edit.minW], [30, KIND_META.pnl.minH, MAX_H, KIND_META.pnl.minW]);
});

// ---- positions come back from the grid for every block ---------------------------------------------------------------------

test("every block the grid reports is taken over, not only the one that was dragged", () => {
  const spec = doc(3, chart({ id: "a", w: 12, h: 33 }), chart({ id: "b", x: 12, w: 12, h: 33 }), chart({ id: "c", y: 33, w: 12, h: 33 }));
  const next = applyPositions(spec, [{ i: "a", x: 12, y: 0, w: 12, h: 33 }, { i: "b", x: 12, y: 33, w: 12, h: 33 }, { i: "c", x: 0, y: 0, w: 12, h: 33 }]);
  assert.deepEqual(next.panels.map((p) => [p.id, p.x, p.y]), [["a", 12, 0], ["b", 12, 33], ["c", 0, 0]]);
  assert.equal(applyPositions(next, toGridItems(next, view({ editing: true }))), next, "what the grid shows is what is stored");
});

// ---- the default view -------------------------------------------------------------------------------------------------------

test("the default view is a generated layout: every instrument two per row, then every info panel full width, in today's order", () => {
  const many = Array.from({ length: 30 }, (_, i) => `A${String(i).padStart(2, "0")}USDT-LINEAR.BYBIT`);
  const d = defaultViewSpec(many);
  const charts = d.panels.filter(isChart);
  assert.equal(charts.length, 30, "no instrument is left out of the page");
  assert.deepEqual(charts.slice(0, 3).map((p) => [p.x, p.y, p.w, p.h]), [[0, 0, 12, 33], [12, 0, 12, 33], [0, 33, 12, 33]]);
  const infos = d.panels.filter((p) => !isChart(p)) as InfoPanelSpec[];
  assert.deepEqual(infos.map((p) => p.kind), [...INFO_KINDS]);
  assert.ok(infos.every((p) => p.fit === true));
  const bottom = Math.max(...charts.map((p) => p.y + p.h));
  assert.ok(infos.every((p) => p.y >= bottom), "under the charts");
  assert.equal(infos.find((p) => p.kind === "balances")?.y, infos.find((p) => p.kind === "positions")?.y, "balances and positions share a row");
  assert.equal(d.version, 3);
  // what editing starts from is a layout a user can save
  const start = fullDefaultLayout(many.slice(0, 5));
  assert.ok(parseSpec(start.spec));
  assert.ok(parseSpec(defaultViewSpec([BTC, ETH])), "a small default view is itself valid");
  assert.ok(defaultViewSpec(many).panels.length > MAX_PANELS, "the default view is not limited to what a layout holds");
  assert.deepEqual(defaultLayout([BTC, ETH]).panels.map((p) => p.x), [0, 12]);
});

// ---- narrow windows ---------------------------------------------------------------------------------------------------------

test("a narrow window stacks the blocks in one column, in the order of the layout, with their drawn heights", () => {
  const spec = doc(3, chart({ id: "b", x: 12, w: 12, h: 33 }), chart({ id: "a", w: 12, h: 33 }), info("pnl", { y: 33, w: 24, h: 30 }));
  const items = stackedItems(toGridItems(spec, view({ measured: rows("pnl", 10) })));
  assert.deepEqual(items.map((i) => [i.i, i.x, i.y, i.w, i.h]), [["a", 0, 0, 1, 33], ["b", 0, 33, 1, 33], ["pnl", 0, 66, 1, 10]]);
});

// ---- free placement ---------------------------------------------------------------------------------------------------------

const item = (i: string, x: number, y: number, w: number, h: number) => ({ i, x, y, w, h });

test("free placement: a layout without overlaps is left as it is, gaps included", () => {
  const layout = [item("a", 0, 0, 12, 10), item("b", 0, 40, 12, 10), item("c", 12, 25, 12, 10)];
  assert.deepEqual(freeCompactor.compact(layout, 24).map((l) => [l.i, l.x, l.y]), [["a", 0, 0], ["b", 0, 40], ["c", 12, 25]]);
  assert.equal(freeCompactor.allowOverlap, false);
  assert.equal(freeCompactor.type, null);
});

test("free placement: blocks never overlap, a block is only pushed down, never up", () => {
  const layout = [item("a", 0, 0, 12, 10), item("b", 6, 5, 12, 10), item("c", 0, 12, 24, 4)];
  const out = freeCompactor.compact(layout, 24);
  const by = (id: string) => out.find((l) => l.i === id)!;
  assert.deepEqual([by("a").y, by("b").y], [0, 10], "b moves below a");
  assert.equal(by("c").y, 20, "and c below b, which now reaches row 20");
  for (const l of out) for (const o of out) if (l !== o) assert.ok(l.x + l.w <= o.x || o.x + o.w <= l.x || l.y + l.h <= o.y || o.y + o.h <= l.y, `${l.i} and ${o.i} do not overlap`);
  assert.deepEqual(out.map((l) => l.i), ["a", "b", "c"], "same order as given");
  assert.ok(layout.every((l, n) => out[n].y >= l.y), "nothing moves up");
});

test("free placement: three blocks at the same row end up one under the other, whatever their order (a single pass is not enough)", () => {
  for (const order of [["a", "b", "c"], ["c", "b", "a"], ["b", "c", "a"]]) {
    const out = freeCompactor.compact(order.map((id) => item(id, 0, 0, 24, 5)), 24);
    const by = (id: string) => out.find((l) => l.i === id)!;
    assert.deepEqual(["a", "b", "c"].map((id) => by(id).y), [0, 5, 10], order.join(""));
    for (const l of out) for (const o of out) if (l !== o) assert.ok(l.y + l.h <= o.y || o.y + o.h <= l.y, `${l.i} and ${o.i} do not overlap`);
  }
});

test("free placement: four blocks at the same row end up one under the other (one pass per block already placed is needed, two are not enough)", () => {
  for (const order of [["a", "b", "c", "d"], ["d", "c", "b", "a"], ["c", "a", "d", "b"]]) {
    const out = freeCompactor.compact(order.map((id) => item(id, 0, 0, 24, 5)), 24);
    const by = (id: string) => out.find((l) => l.i === id)!;
    assert.deepEqual(["a", "b", "c", "d"].map((id) => by(id).y), [0, 5, 10, 15], order.join(""));
  }
});

// ---- Patch D74 round 2 ------------------------------------------------------------------------------------------------------

test("the default view draws a chart as high as its content needs (not capped by its stored height); editing and saved layouts keep the stored height", () => {
  const c = chart({ w: 12, h: 33 });
  assert.equal(shownHeight(c, view({ naturalCharts: true, measured: rows("p1", 50) })), 50, "grows past the stored height");
  assert.equal(shownHeight(c, view({ naturalCharts: true, measured: rows("p1", 20) })), 20, "and shrinks below it");
  assert.equal(shownHeight(c, view({ naturalCharts: true })), 33, "not measured yet: the stored height");
  assert.equal(shownHeight(c, view({ measured: rows("p1", 50) })), 33, "a saved layout: the stored height");
  assert.equal(shownHeight(c, view({ naturalCharts: true, editing: true, measured: rows("p1", 50) })), 33, "editing: the set height");
  assert.equal(shownHeight(c, view({ naturalCharts: true, folded: new Set(["p1"]), measured: rows("p1", 5) })), 5, "folded: the header");
  assert.equal(c.h, 33);
});

test("free placement always returns, also for an input that never settles", async () => {
  const { spawnSync } = await import("node:child_process");
  const url = new URL("./grid-compactors.ts", import.meta.url).href;
  const code = `import { compactFree } from ${JSON.stringify(url)};
    const items = [0, 1, 2, 3].map((n) => ({ i: "b" + n, x: 0, y: n, w: 24, h: 5 }));
    const out = compactFree(items, () => true);
    console.log(out.length);`;
  const r = spawnSync(process.execPath, ["--input-type=module", "-e", code], { timeout: 4000, encoding: "utf8" });
  assert.equal(r.error, undefined, "it must not hang (the run was stopped after 4 s)");
  assert.equal(r.status, 0, r.stderr);
  assert.equal(r.stdout.trim(), "4");
});
