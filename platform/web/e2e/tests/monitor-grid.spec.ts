// Patch D74: the Monitor grid. One way to draw (the default view is the same grid as a saved layout), a finer grid (24 columns,
// rows of 14 px, layout version 3), blocks that close up vertically (`compact`) and follow their content (`fit`), resize from all
// four edges and corners, folded blocks that take only their header, and a saved version 1 / 2 layout that opens pixel for pixel
// as it was. Real mouse drags; the asserted data is the bounding boxes in the page and the spec the app sends to the layouts API
// (a stateful mock of /api/monitor/layouts). /api, /monitor/api and the /monitor/ws WebSocket are mocked.

import { expect, test, type Locator, type Page } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

test.use({ viewport: { width: 1440, height: 1300 } });

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const T0 = 1_800_000_000;

const status = { environment: "demo", paper: true, mode: "DATA-ONLY", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 };
const inst = (id: string, mid: string) => ({ instrument_id: id, quote: { bid: mid, ask: mid, ts: T0 }, mid, spread: "0.1", spread_bps: 0.01, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0 - 1, Number(mid)], [T0, Number(mid)]] });
const snapshot = { type: "snapshot", status, instruments: { [BTC]: inst(BTC, "51207.15"), [ETH]: inst(ETH, "3100.5") }, accounts: [], positions: [], orders: [], events: [] };

interface PanelDoc { id: string; kind?: string; instrument_id?: string; interval?: string; chart?: string; volume?: boolean; fit?: boolean; x: number; y: number; w: number; h: number }
interface SpecDoc { version: number; compact?: boolean; panels: PanelDoc[] }
interface Saved { id: string; name: string; is_default: boolean; created_at: number; updated_at: number; spec: SpecDoc | null }
interface Call { method: string; id: string | null; body: Record<string, unknown> | null }
interface Harness { layouts: Saved[]; calls: Call[]; errors: string[] }

let counter = 0;
const chart = (id: string, instrument_id: string, over: Partial<PanelDoc> = {}): PanelDoc => ({ id, kind: "chart", instrument_id, interval: "1-SECOND", chart: "candles", volume: true, x: 0, y: 0, w: 12, h: 33, ...over });
const infoDoc = (kind: string, over: Partial<PanelDoc> = {}): PanelDoc => ({ id: kind, kind, x: 0, y: 0, w: 24, h: 30, fit: true, ...over });
const saved = (name: string, spec: SpecDoc, is_default = true): Saved => ({ id: `00000000-0000-4000-8000-${String(++counter).padStart(12, "0")}`, name, is_default, created_at: T0, updated_at: T0, spec });
const v3 = (panels: PanelDoc[], compact?: boolean): SpecDoc => ({ version: 3, ...(compact === undefined ? {} : { compact }), panels });

async function setup(page: Page, layouts: Saved[] = []): Promise<Harness> {
  const h: Harness = { layouts: layouts.map((l) => structuredClone(l)), calls: [], errors: [] };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  await page.route("**/api/data/bars**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ found: false, count: 0, candles: [] }) }));
  await page.route("**/api/candles/history**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ found: false, count: 0, candles: [], sources: { catalog: 0, bybit: 0 }, missing: [], fill: { status: "none", bybit_calls: 0 } }) }));
  await page.route("**/monitor/api/candles**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ candles: [] }) }));
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => ws.send(JSON.stringify(snapshot)));
  await page.route("**/api/monitor/layouts**", async (route) => {
    const req = route.request();
    const method = req.method();
    const id = new URL(req.url()).pathname.split("/").slice(4)[0] ?? null;
    const body = method === "GET" || method === "DELETE" ? null : (req.postDataJSON() as Record<string, unknown>);
    const reply = (status: number, data?: unknown) => (data === undefined ? route.fulfill({ status }) : route.fulfill({ status, contentType: "application/json", body: JSON.stringify(data) }));
    if (method === "GET") return reply(200, { layouts: h.layouts, max_layouts: 50 });
    h.calls.push({ method, id, body });
    if (method === "POST") {
      const made = saved(String(body?.name), body?.spec as SpecDoc, body?.is_default === true);
      h.layouts.push(made);
      return reply(201, made);
    }
    const found = h.layouts.find((l) => l.id === id);
    if (!found) return reply(404, { error: "not_found", message: "No such layout" });
    if (method === "PUT") {
      if (body?.spec !== undefined) found.spec = body.spec as SpecDoc;
      if (body?.is_default !== undefined) found.is_default = body.is_default === true;
      return reply(200, found);
    }
    h.layouts = h.layouts.filter((l) => l !== found);
    return reply(204);
  });
  return h;
}

const grid = (page: Page) => page.getByTestId("monitor-grid");
const item = (page: Page, id: string) => page.locator(`[data-panel-id="${id}"]`);
/** the visible block (inside the 7 px of cell padding) */
const block = (page: Page, id: string) => item(page, id).getByTestId("panel-box");
const editToggle = (page: Page) => page.getByRole("button", { name: /^(Edit layout|Done editing)$/ });
const btn = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
/** the layout the test stored is the one that is drawn (before that the page shows the default view) */
const opened = (page: Page) => expect(page.locator("#mon-layout")).not.toHaveValue("");
const compactBox = (page: Page) => page.getByTestId("compact-toggle");
const box = async (l: Locator) => {
  const b = await l.boundingBox();
  if (!b) throw new Error("no bounding box");
  return b;
};
const lastPut = (h: Harness) => h.calls.filter((c) => c.method === "PUT").at(-1)?.body as { spec: SpecDoc };
const panelOf = (spec: SpecDoc, id: string) => spec.panels.find((p) => p.id === id) as PanelDoc;
const COL = async (page: Page) => (await box(grid(page))).width / 24;

async function drag(page: Page, from: { x: number; y: number }, by: { dx: number; dy: number }) {
  await page.mouse.move(from.x, from.y);
  await page.mouse.down();
  await page.mouse.move(from.x + by.dx / 2, from.y + by.dy / 2, { steps: 8 });
  await page.mouse.move(from.x + by.dx, from.y + by.dy, { steps: 8 });
  await page.mouse.up();
}
/** drag one resize handle ("w", "n", "se", ...) of a block */
async function dragHandle(page: Page, id: string, axis: string, by: { dx: number; dy: number }) {
  await item(page, id).scrollIntoViewIfNeeded();
  const hb = await box(item(page, id).locator(`.react-resizable-handle-${axis}`));
  await drag(page, { x: hb.x + hb.width / 2, y: hb.y + hb.height / 2 }, by);
}
/** the header of a chart block (the drag bar) */
const headOf = async (page: Page, id: string) => box(item(page, id).getByTestId("panel-head"));
async function dragBlock(page: Page, id: string, by: { dx: number; dy: number }) {
  await item(page, id).scrollIntoViewIfNeeded();
  const hd = await headOf(page, id);
  await drag(page, { x: hd.x + 70, y: hd.y + hd.height / 2 }, by);
}
/** a block that follows its content settles within a few frames: wait until its box stops changing */
async function settled(l: Locator) {
  let last = "";
  await expect.poll(async () => {
    const now = JSON.stringify(await l.boundingBox());
    const same = now === last;
    last = now;
    await new Promise((r) => setTimeout(r, 300));
    return same;
  }).toBe(true);
}
const fit = async (page: Page, id: string, px: number) => expect.poll(async () => Math.round((await box(block(page, id))).height), `${id} height`).toBe(px);

test("the default view is the grid, and a short block leaves no vertical hole between full-width blocks", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(grid(page)).toHaveAttribute("data-editing", "off");
  await expect(page.getByTestId("monitor-default")).toHaveCount(0);
  await expect(page.getByTestId("monitor-info")).toHaveCount(0);
  await expect(page.getByTestId("monitor-panel")).toHaveCount(2);
  // two charts per row, then the panels full width in today's order
  const charts = page.locator('[data-kind="chart"]');
  const [a, b] = [await box(charts.nth(0).getByTestId("panel-box")), await box(charts.nth(1).getByTestId("panel-box"))];
  expect(Math.abs(a.y - b.y)).toBeLessThan(2);
  expect(b.x).toBeGreaterThan(a.x + a.width);
  // the page's edges line up with the page head: the grid reaches 7 px past the page, the blocks keep 7 px of padding
  const head = await box(page.locator(".page-head"));
  expect(Math.abs(a.x - head.x)).toBeLessThan(1.5);
  expect(Math.abs(b.x + b.width - (head.x + head.width))).toBeLessThan(1.5);
  // the upper panel is shorter than its stored maximum (30 rows = 406 px), and the next one starts exactly one gap (14 px) below it
  const names = ["pnl", "equity", "decision"];
  await expect.poll(async () => {
    const boxes = await Promise.all(names.map((n) => box(block(page, n))));
    const heights = boxes.map((x) => x.height);
    const gaps = boxes.slice(1).map((x, i) => x.y - (boxes[i].y + boxes[i].height));
    return { short: heights[0] < 406 - 20, gaps: gaps.map((g) => Math.round(g)) };
  }).toEqual({ short: true, gaps: [14, 14] });
  expect(h.calls, "viewing the default view writes nothing").toEqual([]);
  expect(h.errors).toEqual([]);
});

test("a folded block takes only its header, the blocks below move up, unfolding restores it; nothing is stored", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(page.getByTestId("monitor-panel")).toHaveCount(2);
  const gapBelow = async (upper: string, lower: string) => Math.round((await box(block(page, lower))).y - ((await box(block(page, upper))).y + (await box(block(page, upper))).height));
  await expect.poll(() => gapBelow("equity", "decision")).toBe(14);
  const open = await box(block(page, "equity"));
  const decisionBefore = await box(block(page, "decision"));
  await item(page, "equity").getByTestId("panel-toggle").click();
  await expect.poll(async () => (await box(block(page, "equity"))).height).toBeLessThan(80);
  await expect.poll(() => gapBelow("equity", "decision")).toBe(14);
  expect((await box(block(page, "decision"))).y, "the block below moved up").toBeLessThan(decisionBefore.y - 30);
  await item(page, "equity").getByTestId("panel-toggle").click();
  await expect.poll(async () => Math.round((await box(block(page, "equity"))).height)).toBe(Math.round(open.height));
  await expect.poll(() => gapBelow("equity", "decision")).toBe(14);
  // folded charts close up as well: with both charts of the row folded, the panels below move up under them
  const chartIds = await page.locator('[data-kind="chart"]').evaluateAll((els) => els.map((e) => e.getAttribute("data-panel-id") as string));
  const pnlBefore = await box(block(page, "pnl"));
  for (const id of chartIds) await item(page, id).getByTestId("panel-toggle").click();
  for (const id of chartIds) await expect.poll(async () => (await box(block(page, id))).height).toBeLessThan(80);
  await expect.poll(async () => (await box(block(page, "pnl"))).y).toBeLessThan(pnlBefore.y - 300);
  const folded = await box(block(page, chartIds[0]));
  await expect.poll(async () => Math.round((await box(block(page, "pnl"))).y - (folded.y + folded.height))).toBe(14);
  for (const id of chartIds) await item(page, id).getByTestId("panel-toggle").click();
  await expect.poll(async () => Math.round((await box(block(page, "pnl"))).y)).toBe(Math.round(pnlBefore.y));
  expect(h.calls, "folding is a browser-only setting").toEqual([]);
});

test("a block is resized from its left edge and from its top edge; positions and sizes are saved", async ({ page }) => {
  const lay = saved("Free", v3([chart("p1", BTC, { x: 6, y: 12 })], false));
  const h = await setup(page, [lay]);
  await page.goto("/live");
  await opened(page);
  await expect(page.getByTestId("monitor-panel")).toHaveCount(1);
  await editToggle(page).click();
  await expect(item(page, "p1").locator(".react-resizable-handle")).toHaveCount(8);
  const col = await COL(page);
  // left edge: two columns to the left
  await dragHandle(page, "p1", "w", { dx: -2 * col, dy: 0 });
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.filter((c) => c.method === "PUT").length).toBe(1);
  let p = panelOf(lastPut(h).spec, "p1");
  expect([p.x, p.w, p.y, p.h]).toEqual([4, 14, 12, 33]);
  // top edge: six rows up (84 px), the bottom edge stays
  await dragHandle(page, "p1", "n", { dx: 0, dy: -84 });
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.filter((c) => c.method === "PUT").length).toBe(2);
  p = panelOf(lastPut(h).spec, "p1");
  expect([p.y, p.h, p.y + p.h]).toEqual([6, 39, 45]);
  expect(p.x + p.w).toBe(18);
  // the corner handles work too: north-west drags the corner
  await dragHandle(page, "p1", "nw", { dx: -col, dy: -28 });
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.filter((c) => c.method === "PUT").length).toBe(3);
  p = panelOf(lastPut(h).spec, "p1");
  expect([p.x, p.w, p.y, p.h]).toEqual([3, 15, 4, 41]);
  expect(h.errors).toEqual([]);
});

test("a block can be moved to the right and to the left, and cannot leave the 24 columns or get smaller than its minimum", async ({ page }) => {
  const lay = saved("Move", v3([chart("p1", BTC, { x: 6, y: 0 })], false));
  const h = await setup(page, [lay]);
  await page.goto("/live");
  await opened(page);
  await expect(page.getByTestId("monitor-panel")).toHaveCount(1);
  await editToggle(page).click();
  const col = await COL(page);
  await dragBlock(page, "p1", { dx: 3 * col, dy: 0 });
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(1);
  expect(panelOf(lastPut(h).spec, "p1").x).toBe(9);
  await dragBlock(page, "p1", { dx: -6 * col, dy: 0 });
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(2);
  expect(panelOf(lastPut(h).spec, "p1").x).toBe(3);
  // far to the right: it stops at the edge
  await dragBlock(page, "p1", { dx: 30 * col, dy: 0 });
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(3);
  let p = panelOf(lastPut(h).spec, "p1");
  expect(p.x + p.w).toBe(24);
  // the east edge far to the right never leaves the grid; far to the left it stops at the minimum width (4 columns)
  await dragHandle(page, "p1", "e", { dx: 20 * col, dy: 0 });
  await dragHandle(page, "p1", "w", { dx: 30 * col, dy: 0 });
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(4);
  p = panelOf(lastPut(h).spec, "p1");
  expect(p.x + p.w).toBeLessThanOrEqual(24);
  expect(p.w).toBe(4);
  expect(h.errors).toEqual([]);
});

test("neighbours that are pushed by a move are saved too, and the saved layout opens with the same boxes", async ({ page }) => {
  const lay = saved("Pushed", v3([chart("a", BTC, { x: 0, y: 0 }), chart("b", ETH, { x: 12, y: 0 }), chart("c", BTC, { x: 0, y: 33 })], true));
  const h = await setup(page, [lay]);
  await page.goto("/live");
  await opened(page);
  await expect(page.getByTestId("monitor-panel")).toHaveCount(3);
  await editToggle(page).click();
  // c goes up to the place of a: a is pushed down, b stays, nothing overlaps
  await dragBlock(page, "c", { dx: 0, dy: -33 * 14 });
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(1);
  const spec = lastPut(h).spec;
  expect(panelOf(spec, "c").y, "the dragged block").toBeLessThan(panelOf(spec, "a").y);
  expect(panelOf(spec, "a").y, "the pushed block was taken over too").toBeGreaterThan(0);
  // measured from the top left corner of the grid, so that the scroll position of the page (the KPI cards and the tab row above the grid make it taller than the window) does not matter
  const boxes = async () => {
    const g = await box(grid(page));
    return Object.fromEntries(await Promise.all(["a", "b", "c"].map(async (id) => {
      const b = await box(block(page, id));
      return [id, { x: b.x - g.x, y: b.y - g.y, width: b.width, height: b.height }];
    })));
  };
  await editToggle(page).click();
  const before = await boxes();
  await page.reload();
  await opened(page);
  await expect(page.getByTestId("monitor-panel")).toHaveCount(3);
  await expect.poll(async () => {
    const after = await boxes();
    return ["a", "b", "c"].every((id) => (["x", "y", "width", "height"] as const).every((k) => Math.abs(after[id][k] - before[id][k]) <= 1));
  }).toBe(true);
  for (const id of ["a", "b", "c"]) for (const o of ["a", "b", "c"]) {
    if (id >= o) continue;
    const [p, q] = [before[id], before[o]];
    expect(p.x + p.width <= q.x + 1 || q.x + q.width <= p.x + 1 || p.y + p.height <= q.y + 1 || q.y + q.height <= p.y + 1, `${id} and ${o} do not overlap`).toBe(true);
  }
});

test("a saved version 2 layout opens pixel for pixel as it was drawn on the old grid", async ({ page }) => {
  const old: SpecDoc = {
    version: 2,
    panels: [
      { id: "p1", kind: "chart", instrument_id: BTC, interval: "1-SECOND", chart: "candles", volume: true, x: 0, y: 0, w: 6, h: 11 },
      { id: "p2", kind: "chart", instrument_id: ETH, interval: "1-SECOND", chart: "candles", volume: true, x: 6, y: 0, w: 6, h: 11 },
      { id: "p3", kind: "chart", instrument_id: BTC, interval: "1-MINUTE", chart: "line", volume: false, x: 2, y: 11, w: 9, h: 8 },
      { id: "pnl", kind: "pnl", x: 3, y: 19, w: 7, h: 10 },
    ],
  };
  const h = await setup(page, [saved("Old", old)]);
  for (const width of [1440, 1100]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/live");
    await opened(page);
    await expect(page.getByTestId("monitor-panel")).toHaveCount(3);
    const g = await box(grid(page));
    // the old grid: the page's content width W, 12 columns with 14 px gaps, rows of 28 px with 14 px gaps
    const W = g.width - 14;
    const col = (W - 11 * 14) / 12;
    const origin = { x: g.x + 7, y: g.y + 7 };
    for (const p of old.panels) {
      const want = { x: p.x * (col + 14), y: p.y * 42, w: p.w * col + (p.w - 1) * 14, h: 42 * p.h - 14 };
      await expect.poll(async () => {
        const b = await box(block(page, p.id));
        const got = { x: b.x - origin.x, y: b.y - origin.y, w: b.width, h: b.height };
        // an info panel follows its content, so only its place and width are the old ones
        return [got.x - want.x, got.y - want.y, got.w - want.w, p.kind === "chart" ? got.h - want.h : 0].every((d) => Math.abs(d) <= 1);
      }, `${p.id} at ${width}px`).toBe(true);
    }
  }
  expect(h.calls, "opening an older layout writes nothing").toEqual([]);
  expect(h.layouts[0].spec?.version, "and it stays version 2 until it is saved").toBe(2);
});

test("an older layout is saved as version 3 with the exact numbers", async ({ page }) => {
  const old: SpecDoc = { version: 1, panels: [{ id: "p1", instrument_id: BTC, interval: "1-SECOND", chart: "candles", volume: true, x: 6, y: 11, w: 6, h: 11 }, { id: "p0", instrument_id: ETH, interval: "1-SECOND", chart: "candles", volume: true, x: 0, y: 0, w: 12, h: 11 }] };
  const h = await setup(page, [saved("v1", old)]);
  await page.goto("/live");
  await opened(page);
  await expect(page.getByTestId("monitor-panel")).toHaveCount(2);
  await editToggle(page).click();
  await page.getByTestId("panel-fit").first().click(); // any change makes it saveable
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(1);
  const spec = lastPut(h).spec;
  expect(spec.version).toBe(3);
  expect(spec.compact).toBe(true);
  expect([panelOf(spec, "p1").x, panelOf(spec, "p1").y, panelOf(spec, "p1").w, panelOf(spec, "p1").h]).toEqual([12, 33, 12, 33]);
  expect([panelOf(spec, "p0").x, panelOf(spec, "p0").y, panelOf(spec, "p0").w, panelOf(spec, "p0").h]).toEqual([0, 0, 24, 33]);
  const infoPanels = spec.panels.filter((p) => p.kind !== "chart");
  expect(infoPanels.length).toBe(11);
  expect(infoPanels.every((p) => typeof p.fit === "boolean")).toBe(true);
});

test("'Close vertical gaps automatically': on closes a gap, off keeps a deliberate gap after saving and reloading", async ({ page }) => {
  const lay = saved("Gaps", v3([chart("a", BTC, { x: 0, y: 0 }), chart("b", ETH, { x: 0, y: 33 })], true));
  const h = await setup(page, [lay]);
  await page.goto("/live");
  await opened(page);
  await expect(page.getByTestId("monitor-panel")).toHaveCount(2);
  const gap = async () => Math.round((await box(block(page, "b"))).y - ((await box(block(page, "a"))).y + (await box(block(page, "a"))).height));
  await expect.poll(gap).toBe(14);
  await editToggle(page).click();
  await expect(compactBox(page)).toBeChecked();
  // on: a block dropped lower than the free space allows moves up
  await dragBlock(page, "b", { dx: 0, dy: 280 });
  await expect.poll(gap).toBe(14);
  // off: it stays where it is dropped
  await compactBox(page).uncheck();
  await dragBlock(page, "b", { dx: 0, dy: 280 });
  await expect.poll(gap).toBeGreaterThan(200);
  const gapOff = await gap();
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(1);
  expect(lastPut(h).spec.compact).toBe(false);
  expect(panelOf(lastPut(h).spec, "b").y).toBeGreaterThan(33 + 10);
  await editToggle(page).click();
  await page.reload();
  await opened(page);
  await expect(page.getByTestId("monitor-panel")).toHaveCount(2);
  await expect.poll(gap).toBe(gapOff);
  await expect(grid(page)).toHaveAttribute("data-compact", "off");
  // switching it on again closes the gap, and that is what is saved
  await editToggle(page).click();
  await expect(compactBox(page)).not.toBeChecked();
  await compactBox(page).check();
  await expect.poll(gap).toBe(14);
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(2);
  expect(lastPut(h).spec.compact).toBe(true);
  expect(panelOf(lastPut(h).spec, "b").y, "what is saved is what is shown").toBe(33);
  expect(h.errors).toEqual([]);
});

test("with the gaps kept, a block that follows its content still shrinks but the blocks below stay where they are", async ({ page }) => {
  const lay = saved("Keep", v3([infoDoc("pnl", { y: 0, h: 30 }), infoDoc("equity", { y: 30, h: 45 })], false));
  const h = await setup(page, [lay]);
  await page.goto("/live");
  await opened(page);
  await expect(item(page, "pnl")).toBeVisible();
  await expect.poll(async () => (await box(block(page, "pnl"))).height).toBeLessThan(406 - 20);
  const pnl = await box(block(page, "pnl"));
  const equity = await box(block(page, "equity"));
  expect(equity.y - (pnl.y + pnl.height), "a gap under the short block: the block below did not move up").toBeGreaterThan(30);
  expect(Math.round(equity.y - pnl.y)).toBe(30 * 14);
  expect(h.calls).toEqual([]);
});

test("'Fit to content': a block is as high as its content (at most its set height), editing shows the set height, the stored height stays the maximum", async ({ page }) => {
  const lay = saved("Fit", v3([infoDoc("pnl", { y: 0, h: 30 })]));
  const h = await setup(page, [lay]);
  await page.goto("/live");
  await opened(page);
  await expect.poll(async () => (await box(block(page, "pnl"))).height).toBeLessThan(406 - 20);
  await settled(block(page, "pnl"));
  const short = await box(block(page, "pnl"));
  // editing: every block shows its set size (30 rows = 406 px) and a header control switches fit on and off
  await editToggle(page).click();
  await fit(page, "pnl", 406);
  await expect(page.getByTestId("panel-fit")).toBeChecked();
  // a manual height resize keeps fit as it is and changes the maximum
  await dragHandle(page, "pnl", "s", { dx: 0, dy: 70 });
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(1);
  let p = panelOf(lastPut(h).spec, "pnl");
  expect([p.h, p.fit]).toEqual([35, true]);
  // fit off: the block keeps its set height outside editing as well
  await page.getByTestId("panel-fit").uncheck();
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(2);
  p = panelOf(lastPut(h).spec, "pnl");
  expect([p.h, p.fit]).toEqual([35, false]);
  await editToggle(page).click();
  await fit(page, "pnl", 35 * 14 - 14);
  // fit on again: back to the content height, which is not what was stored
  await editToggle(page).click();
  await page.getByTestId("panel-fit").check();
  await editToggle(page).click();
  await expect.poll(async () => Math.round((await box(block(page, "pnl"))).height)).toBe(Math.round(short.height));
  expect(h.errors).toEqual([]);
});

test("in a narrow window the blocks are stacked in one column in the order of the layout, and nothing can be dragged", async ({ page }) => {
  const lay = saved("Stack", v3([chart("b", ETH, { x: 12, y: 0 }), chart("a", BTC, { x: 0, y: 0 }), infoDoc("pnl", { y: 33 })]));
  await setup(page, [lay]);
  await page.setViewportSize({ width: 520, height: 900 });
  await page.goto("/live");
  await opened(page);
  await expect(page.getByTestId("monitor-panel")).toHaveCount(2);
  await expect(grid(page)).toHaveAttribute("data-narrow", "on");
  const [a, b, pnl] = [await box(block(page, "a")), await box(block(page, "b")), await box(block(page, "pnl"))];
  expect(Math.abs(a.x - b.x)).toBeLessThan(1.5);
  expect(Math.abs(a.x - pnl.x)).toBeLessThan(1.5);
  expect(b.y).toBeGreaterThan(a.y + a.height);
  expect(pnl.y).toBeGreaterThan(b.y + b.height);
  expect(Math.abs(a.width - ((await box(grid(page))).width - 14))).toBeLessThan(2); // the whole width of the page
  await editToggle(page).click();
  await expect(page.getByText("The window is narrow")).toBeVisible();
  await expect(page.locator(".react-resizable-handle:visible")).toHaveCount(0);
});

test("a chart hidden by the coin filter leaves no hole while the gaps close, and leaves its place when they are kept", async ({ page }) => {
  for (const compact of [true, false]) {
    const lay = saved(`Filter ${compact}`, v3([chart("a", ETH, { y: 0 }), chart("b", BTC, { y: 33 }), chart("c", ETH, { y: 66 })], compact));
    await setup(page, [lay]);
    await page.goto("/live?coin=" + encodeURIComponent(ETH));
    await opened(page);
    await expect(page.getByTestId("monitor-panel")).toHaveCount(2);
    await expect(page.getByTestId("monitor-hidden-note")).toContainText("1 chart hidden");
    const [a, c] = [await box(block(page, "a")), await box(block(page, "c"))];
    const gap = Math.round(c.y - (a.y + a.height));
    expect(gap, compact ? "the next chart closes up under the first" : "the place of the hidden chart stays").toBe(compact ? 14 : 33 * 14 + 14);
    await page.unrouteAll({ behavior: "ignoreErrors" });
  }
});

/** the box of a panel as the page draws it, in grid units (x and w in columns of the 24, y and h in rows of 14 px) */
async function shownBoxes(page: Page, ids: string[]) {
  const g = await box(grid(page));
  const col = g.width / 24;
  const out: Record<string, number[]> = {};
  for (const id of ids) {
    const b = await box(block(page, id));
    out[id] = [(b.x - (g.x + 7)) / col, (b.y - (g.y + 7)) / 14, (b.width + 14) / col, (b.height + 14) / 14];
  }
  return out;
}
/** what is saved is what is shown: every stored box equals its box in the page within 1 px */
async function expectSavedEqualsShown(page: Page, spec: SpecDoc) {
  const g = await box(grid(page));
  const col = g.width / 24;
  const shown = await shownBoxes(page, spec.panels.map((p) => p.id));
  for (const p of spec.panels) {
    const s = shown[p.id];
    const label = `${p.id}: stored [${p.x},${p.y},${p.w},${p.h}] shown [${s.map((n) => n.toFixed(2))}]`;
    expect(Math.abs(p.x - s[0]) * col, label).toBeLessThanOrEqual(1);
    expect(Math.abs(p.y - s[1]) * 14, label).toBeLessThanOrEqual(1);
    expect(Math.abs(p.w - s[2]) * col, label).toBeLessThanOrEqual(1);
    expect(Math.abs(p.h - s[3]) * 14, label).toBeLessThanOrEqual(1);
  }
}

const twoCharts = (y1: number, y2: number, x2: number): SpecDoc => ({
  version: 1,
  panels: [
    { id: "p1", instrument_id: BTC, interval: "1-SECOND", chart: "candles", volume: true, x: 0, y: y1, w: 6, h: 11 },
    { id: "p2", instrument_id: ETH, interval: "1-SECOND", chart: "candles", volume: true, x: x2, y: y2, w: 6, h: 11 },
  ],
});

test("Save stores what is shown: a layout with overlapping stored boxes, Fit switched off, every saved box equals its box in the page", async ({ page }) => {
  // the shape of a layout that was saved while blocks were folded: boxes that overlap (version 2 numbers)
  const old: SpecDoc = {
    version: 2,
    panels: [
      { id: "deployments", kind: "deployments", x: 0, y: 0, w: 12, h: 9 },
      { id: "pnl", kind: "pnl", x: 0, y: 4, w: 12, h: 10 },
      { id: "equity", kind: "equity", x: 0, y: 8, w: 12, h: 15 },
      { id: "balances", kind: "balances", x: 0, y: 12, w: 6, h: 9 },
      { id: "positions", kind: "positions", x: 6, y: 12, w: 6, h: 9 },
      { id: "history", kind: "history", x: 0, y: 14, w: 12, h: 12 },
    ],
  };
  const h = await setup(page, [saved("Overlap", old)]);
  await page.goto("/live");
  await opened(page);
  await editToggle(page).click();
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0); // opening Edit is not an edit
  await settled(grid(page));
  await item(page, "history").getByTestId("panel-fit").uncheck();
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(1);
  const spec = lastPut(h).spec;
  expect(spec.panels.length).toBe(6);
  await settled(grid(page));
  await expectSavedEqualsShown(page, spec);
  expect(panelOf(spec, "history").fit).toBe(false);
});

test("Save stores what is shown after a chart setting changed (a gap between two charts of a version 1 layout)", async ({ page }) => {
  const h = await setup(page, [saved("Gaps v1", twoCharts(11, 77, 6))]);
  await page.goto("/live");
  await opened(page);
  await editToggle(page).click();
  await settled(grid(page));
  await item(page, "p1").getByRole("button", { name: /^Configure / }).click();
  await item(page, "p1").getByRole("group", { name: /^Configure / }).getByLabel("Interval").selectOption("1-MINUTE");
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(1);
  await settled(grid(page));
  const spec = lastPut(h).spec;
  expect(panelOf(spec, "p1").interval).toBe("1-MINUTE");
  await expectSavedEqualsShown(page, spec);
});

test("Save as of an unedited layout stores what is shown (stored gaps are closed)", async ({ page }) => {
  const h = await setup(page, [saved("Gaps copy", twoCharts(11, 77, 0))]);
  await page.goto("/live");
  await opened(page);
  await editToggle(page).click();
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  await settled(grid(page));
  await btn(page, "Save as…").click();
  await page.getByLabel("Layout name").fill("Copy");
  await btn(page, "Save layout").click();
  await expect.poll(() => h.calls.length).toBe(1);
  const spec = h.calls[0].body!.spec as SpecDoc;
  expect(panelOf(spec, "p1").y, "the first chart is at the top as shown").toBe(0);
  await settled(grid(page));
  await expectSavedEqualsShown(page, spec);
});

// ---- Patch D75 (leftovers of the D74 review) ----------------------------------------------------------------------------------

test("a Save pressed in a narrow window stores the last WIDE arrangement the grid showed, not the old stored positions and not the stack", async ({ page }) => {
  // stored with gaps: wide, the grid closes them; narrow, it only stacks the blocks
  const gappy = saved("Gappy", v3([infoDoc("pnl", { y: 0, h: 30 }), infoDoc("equity", { y: 70, h: 45 }), infoDoc("decision", { y: 150, h: 48 })]));
  const h = await setup(page, [gappy]);
  await page.goto("/live");
  await opened(page);
  await editToggle(page).click();
  await settled(grid(page));
  await item(page, "decision").getByTestId("panel-fit").uncheck();
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  await settled(grid(page));
  const wide = await Promise.all(["pnl", "equity", "decision"].map(async (id) => Math.round((await box(block(page, id))).y)));
  expect(wide[1], "wide: the gap above equity is closed").toBeLessThan(wide[0] + 30 * 14 + 40);
  await page.setViewportSize({ width: 800, height: 1300 });
  await expect(grid(page)).toHaveAttribute("data-narrow", "on");
  await expect(page.getByText("The window is narrow")).toBeVisible();
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(1);
  const spec = lastPut(h).spec;
  expect(panelOf(spec, "decision").fit).toBe(false);
  await page.setViewportSize({ width: 1440, height: 1300 });
  await expect(grid(page)).toHaveAttribute("data-narrow", "off");
  await settled(grid(page));
  // every saved box equals the box shown after widening: the stored gaps are closed, the blocks are as wide as before the stack
  await expectSavedEqualsShown(page, spec);
  expect(panelOf(spec, "pnl").w).toBe(24);
  expect(panelOf(spec, "equity").y, "the gap the stored layout had is closed").toBeLessThan(70);
});

test("Save while a block is folded in edit mode keeps the folded block's stored height", async ({ page }) => {
  const lay = saved("Fold", v3([infoDoc("pnl", { y: 0, h: 30 }), infoDoc("equity", { y: 30, h: 45 }), infoDoc("decision", { y: 75, h: 48 })]));
  const h = await setup(page, [lay]);
  await page.goto("/live");
  await opened(page);
  await editToggle(page).click();
  await settled(grid(page));
  await item(page, "equity").getByTestId("panel-toggle").click();
  await expect.poll(async () => (await box(block(page, "equity"))).height).toBeLessThan(80);
  await item(page, "decision").getByTestId("panel-fit").uncheck();
  await btn(page, "Save").click();
  await expect.poll(() => h.calls.length).toBe(1);
  const spec = lastPut(h).spec;
  expect(panelOf(spec, "equity").h, "the folded block keeps the height it was stored with").toBe(45);
  expect(panelOf(spec, "decision").fit).toBe(false);
  expect(panelOf(spec, "pnl").h).toBe(30);
  await item(page, "equity").getByTestId("panel-toggle").click(); // leave the browser's folded setting as it was
});
