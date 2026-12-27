// Patch 4.1: custom chart layout on the Monitor page. The default layout is today's cards (one per instrument, two per
// row); in "Edit layout" panels can be added, removed, dragged, resized and configured (instrument, interval,
// candles/line, volume); layouts are saved by name on the server (here a stateful mock of /api/monitor/layouts),
// restored after a reload, switched and deleted; an API error while saving shows a message and keeps the layout in
// the browser. /api, /monitor/api and the /monitor/ws WebSocket are mocked. The asserted data is what the app
// sends to the layouts API and the data-* attributes of the charts.

import { expect, test, type Locator, type Page } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const T0 = 1_800_000_000;

const status = { environment: "demo", paper: true, mode: "DATA-ONLY", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 };
const inst = (id: string, mid: string) => ({ instrument_id: id, quote: { bid: mid, ask: mid, ts: T0 }, mid, spread: "0.1", spread_bps: 0.01, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0 - 1, Number(mid)], [T0, Number(mid)]] });
const snapshot = { type: "snapshot", status, instruments: { [BTC]: inst(BTC, "51207.15"), [ETH]: inst(ETH, "3100.5") }, accounts: [], positions: [], orders: [], events: [] };

interface PanelDoc { id: string; instrument_id: string; interval: string; chart: string; volume: boolean; x: number; y: number; w: number; h: number }
interface SpecDoc { version: number; panels: PanelDoc[] }
interface Saved { id: string; name: string; is_default: boolean; created_at: number; updated_at: number; spec: SpecDoc | null; invalid?: boolean }
interface Call { method: string; id: string | null; body: Record<string, unknown> | null }

const panel = (id: string, instrument_id: string, over: Partial<PanelDoc> = {}): PanelDoc => ({ id, instrument_id, interval: "1-SECOND", chart: "candles", volume: true, x: 0, y: 0, w: 6, h: 10, ...over });
let counter = 0;
const saved = (name: string, panels: PanelDoc[], is_default = false): Saved => ({ id: `00000000-0000-4000-8000-${String(++counter).padStart(12, "0")}`, name, is_default, created_at: T0, updated_at: T0, spec: { version: 1, panels } });

interface Harness {
  layouts: Saved[];
  calls: Call[];
  barCalls: string[];
  errors: string[];
  /** while set, every layout write answers with this status */
  failWrites: { status: number; body: object } | null;
  /** while true, layout writes never reach the API (network error) */
  unreachable: boolean;
  /** answer GET /api/monitor/layouts like a platform-api without this feature */
  oldApi: boolean;
}

async function setup(page: Page, layouts: Saved[] = []): Promise<Harness> {
  const h: Harness = { layouts: layouts.map((l) => structuredClone(l)), calls: [], barCalls: [], errors: [], failWrites: null, unreachable: false, oldApi: false };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  await page.route("**/api/data/bars**", (route) => {
    const q = new URL(route.request().url()).searchParams;
    h.barCalls.push(`${q.get("instrument_id")}|${q.get("interval")}`);
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ found: false, count: 0, candles: [] }) });
  });
  // Patch D22: 1 m and longer size histories come from the klines endpoint
  await page.route("**/api/candles/history**", (route) => {
    const q = new URL(route.request().url()).searchParams;
    h.barCalls.push(`${q.get("instrument_id")}|${q.get("interval")}`);
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ found: false, count: 0, candles: [], sources: { catalog: 0, bybit: 0 }, missing: [], fill: { status: "none", bybit_calls: 0 } }) });
  });
  await page.route("**/monitor/api/candles**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ candles: [] }) }));
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => ws.send(JSON.stringify(snapshot)));
  await page.route("**/api/monitor/layouts**", async (route) => {
    const req = route.request();
    const method = req.method();
    const id = new URL(req.url()).pathname.split("/").slice(4)[0] ?? null;
    const body = method === "GET" || method === "DELETE" ? null : (req.postDataJSON() as Record<string, unknown>);
    const reply = (status: number, data?: unknown) => (data === undefined ? route.fulfill({ status }) : route.fulfill({ status, contentType: "application/json", body: JSON.stringify(data) }));
    if (method === "GET") {
      if (h.oldApi) return reply(404, { error: "http_404", message: "Not Found" });
      return reply(200, { layouts: [...h.layouts].sort((a, b) => a.name.localeCompare(b.name)), max_layouts: 50 });
    }
    if (h.unreachable) return route.abort("connectionrefused");
    h.calls.push({ method, id, body });
    if (h.failWrites) return reply(h.failWrites.status, h.failWrites.body);
    if (method === "POST") {
      const name = String(body?.name);
      if (h.layouts.some((l) => l.name.toLowerCase() === name.toLowerCase())) return reply(409, { error: "layout_name_taken", message: `A layout named '${name}' already exists` });
      const made = saved(name, (body?.spec as SpecDoc).panels, body?.is_default === true);
      made.spec = body?.spec as SpecDoc; // Patch 5.4: stored as sent (version 2 holds the info panels)
      if (made.is_default) h.layouts.forEach((l) => (l.is_default = false));
      h.layouts.push(made);
      return reply(201, made);
    }
    const found = h.layouts.find((l) => l.id === id);
    if (!found) return reply(404, { error: "not_found", message: "No such layout" });
    if (method === "PUT") {
      if (body?.name !== undefined) found.name = String(body.name);
      if (body?.spec !== undefined) found.spec = body.spec as SpecDoc;
      if (body?.is_default !== undefined) {
        if (body.is_default) h.layouts.forEach((l) => (l.is_default = false));
        found.is_default = body.is_default === true;
      }
      return reply(200, found);
    }
    h.layouts = h.layouts.filter((l) => l !== found);
    return reply(204);
  });
  return h;
}

const cards = (page: Page) => page.getByTestId("monitor-panel");
const card = (page: Page, instrument: string) => page.locator(`[data-testid="monitor-panel"][data-instrument="${instrument}"]`);
const layoutSelect = (page: Page) => page.locator("#mon-layout");
const editToggle = (page: Page) => page.getByRole("button", { name: /^(Edit layout|Done editing)$/ });
const btn = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const box = async (l: Locator) => {
  const b = await l.boundingBox();
  if (!b) throw new Error("no bounding box");
  return b;
};
const lastBody = (h: Harness, method: string) => h.calls.filter((c) => c.method === method).at(-1)?.body as { name?: string; spec: SpecDoc; is_default?: boolean };

async function drag(page: Page, from: { x: number; y: number }, by: { dx: number; dy: number }) {
  await page.mouse.move(from.x, from.y);
  await page.mouse.down();
  await page.mouse.move(from.x + by.dx / 2, from.y + by.dy / 2, { steps: 8 });
  await page.mouse.move(from.x + by.dx, from.y + by.dy, { steps: 8 });
  await page.mouse.up();
}

const saveAs = async (page: Page, name: string) => {
  await btn(page, "Save as…").click();
  await page.getByLabel("Layout name").fill(name);
  await btn(page, "Save layout").click();
};

test("the default layout looks like the pre-4.1 cards: one per instrument, two per row, nothing to drag", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(cards(page)).toHaveCount(2);
  await expect(page.getByRole("heading", { name: "BTCUSDT" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "ETHUSDT" })).toBeVisible();
  const [a, b] = [await box(card(page, BTC)), await box(card(page, ETH))];
  expect(Math.abs(a.y - b.y), "side by side").toBeLessThan(2);
  expect(b.x).toBeGreaterThan(a.x + a.width);
  expect(Math.abs(a.width - b.width)).toBeLessThan(2);
  expect(a.height).toBeGreaterThan(300);
  // the card's content is unchanged: price, the four stat labels, the chart switches and a candle chart on the live 1 s series
  await expect(card(page, BTC).locator(".mid")).toContainText("51,207.15");
  for (const label of ["Last trade", "Mark", "Index", "Funding"]) await expect(card(page, BTC).getByText(label, { exact: true })).toBeVisible();
  await expect(card(page, BTC).getByTestId("candle-interval").locator("option")).toHaveText(["1 s (live)", "5 s", "10 s", "15 s", "30 s", "1 m", "3 m", "5 m", "15 m", "30 m", "1 h", "4 h", "1 d"]);
  await expect(card(page, BTC).getByTestId("candle-chart")).toHaveAttribute("data-interval", "1-SECOND");
  await expect(card(page, BTC).getByTestId("candle-chart")).toHaveAttribute("data-volume", "on");
  await expect(card(page, BTC).locator("canvas").first()).toBeVisible();
  // exactly the pre-4.1 sizes: the card follows its content, the candle chart is 210 px and the line chart 170 px,
  // at a wide and at a narrow window, and nothing in the card is clipped
  for (const width of [1440, 1024, 800]) {
    await page.setViewportSize({ width, height: 900 });
    for (const kind of ["Candles", "Line"]) {
      await card(page, BTC).getByRole("group", { name: "Chart type" }).getByRole("button", { name: kind }).click();
      const chartBox = kind === "Candles" ? card(page, BTC).getByTestId("candle-chart") : card(page, BTC).locator(".chart-box");
      await expect.poll(async () => (await box(chartBox)).height, `${kind} chart at ${width}px`).toBe(kind === "Candles" ? 210 : 170);
      // Patch D74: the cell follows the card's content within a frame or two after the switch, so "not clipped" is waited for
      await expect.poll(() => card(page, BTC).evaluate((el) => el.scrollHeight > el.clientHeight), `card clipped at ${width}px (${kind})`).toBe(false);
    }
    await card(page, BTC).getByRole("group", { name: "Chart type" }).getByRole("button", { name: "Candles" }).click();
  }
  // cards in one row are equally tall (grid stretch reaches the cards themselves), also when their content differs
  await page.setViewportSize({ width: 1024, height: 900 });
  await card(page, BTC).getByRole("group", { name: "Chart type" }).getByRole("button", { name: "Line" }).click();
  await expect.poll(async () => Math.abs((await box(card(page, BTC))).height - (await box(card(page, ETH))).height)).toBeLessThan(1);
  expect((await box(card(page, BTC))).height).toBeGreaterThan(300);
  await page.setViewportSize({ width: 1440, height: 900 });
  await expect(page.getByTestId("monitor-grid")).toHaveAttribute("data-editing", "off"); // Patch D74: the same grid as a saved layout, not editable
  // not editing: no drag grips, no resize handles, no panel buttons; the layout select shows the default
  await expect(page.locator(".react-resizable-handle:visible")).toHaveCount(0);
  await expect(page.getByTestId("panel-head").first()).not.toHaveClass(/panel-drag/);
  await expect(page.getByRole("button", { name: /^(Configure|Remove) / })).toHaveCount(0);
  await expect(layoutSelect(page)).toHaveValue("");
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  // the tables below are still there
  await expect(page.getByText("Positions", { exact: true })).toBeVisible();
  expect(h.calls, "viewing the default layout writes nothing").toEqual([]);
  expect(h.errors).toEqual([]);
});

test("add and remove panels in edit mode", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await expect(cards(page)).toHaveCount(2);
  await editToggle(page).click();
  await expect(page.locator(".react-resizable-handle-se:visible")).toHaveCount(2 + 11); // Patch 5.4: the info panels have one too (ten since Patch D43, eleven since Patch D53); Patch D74: eight handles each, counted by the south-east one
  await btn(page, "Add panel").click();
  await expect(cards(page)).toHaveCount(3);
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  // the new panel sits below the others
  const heads = await Promise.all((await cards(page).all()).map((c) => box(c)));
  expect(Math.max(...heads.map((b) => b.y))).toBeGreaterThan(Math.min(...heads.map((b) => b.y)) + 300);
  // remove the new one, then one of the originals
  await page.getByRole("button", { name: "Remove BTCUSDT" }).last().click();
  await expect(cards(page)).toHaveCount(2);
  await page.getByRole("button", { name: "Remove ETHUSDT" }).click();
  await expect(cards(page)).toHaveCount(1);
  await expect(card(page, ETH)).toHaveCount(0);
  await btn(page, "Discard changes").click();
  await expect(cards(page)).toHaveCount(2);
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  // the maximum: the Add button stops at 24 panels
  for (let i = 0; i < 11; i++) await btn(page, "Add panel").click(); // 2 charts + 11 info panels + 11 = 24 panels (Patch 5.4, ten info panels since D43, eleven since D53)
  await expect(cards(page)).toHaveCount(13);
  await expect(btn(page, "Add panel")).toBeDisabled();
  await editToggle(page).click();
  await expect(page.locator(".react-resizable-handle:visible")).toHaveCount(0);
});

test("resize and drag a panel; the new geometry is what gets saved", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(cards(page)).toHaveCount(2);
  await editToggle(page).click();

  // resize: drag the south-east handle of the BTC panel out and down
  const handle = page.locator('[data-panel-id] >> nth=0').locator(".react-resizable-handle-se");
  await handle.scrollIntoViewIfNeeded(); // the KPI cards and the tab row above the grid push it below the window
  const before = await box(card(page, BTC));
  const hb = await box(handle);
  await drag(page, { x: hb.x + hb.width / 2, y: hb.y + hb.height / 2 }, { dx: 120, dy: 130 });
  const after = await box(card(page, BTC));
  expect(after.height).toBeGreaterThan(before.height + 80);
  expect(after.width).toBeGreaterThanOrEqual(before.width); // wider or clamped by its neighbour's column

  // drag: the BTC panel's title bar down below the ETH panel
  const eth = await box(card(page, ETH));
  const head = await box(card(page, BTC).getByTestId("panel-head"));
  await drag(page, { x: head.x + 60, y: head.y + head.height / 2 }, { dx: 0, dy: eth.height + 200 });
  await expect.poll(async () => (await box(card(page, BTC))).y - (await box(card(page, ETH))).y).toBeGreaterThan(100);

  await saveAs(page, "Moved");
  await expect(layoutSelect(page)).not.toHaveValue("");
  const body = lastBody(h, "POST");
  expect(body.name).toBe("Moved");
  const byInstrument = Object.fromEntries(body.spec.panels.map((p) => [p.instrument_id, p]));
  expect(byInstrument[BTC].h, "the resize was taken over").toBeGreaterThan(10);
  expect(byInstrument[BTC].y, "BTC now sits below ETH").toBeGreaterThan(byInstrument[ETH].y);
  expect(h.errors).toEqual([]);
});

test("configure a panel: instrument, interval, candles or line, volume", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(cards(page)).toHaveCount(2);
  await editToggle(page).click();
  const first = page.locator("[data-panel-id]").first();
  await first.getByRole("button", { name: "Configure BTCUSDT" }).click();
  const cfg = first.getByRole("group", { name: /^Configure / });
  await expect(cfg.getByLabel("Instrument")).toHaveValue(BTC);
  await expect(cfg.getByLabel("Interval")).toHaveValue("1-SECOND");
  await expect(cfg.getByLabel("Saved chart type")).toHaveValue("candles");
  await expect(cfg.getByLabel("Volume")).toBeChecked();

  await cfg.getByLabel("Interval").selectOption("1-MINUTE");
  const chart = first.getByTestId("candle-chart");
  await expect(chart).toHaveAttribute("data-interval", "1-MINUTE");
  await expect.poll(() => h.barCalls).toContain(`${BTC}|1-MINUTE`);
  await cfg.getByLabel("Volume").uncheck();
  await expect(chart).toHaveAttribute("data-volume", "off");
  await cfg.getByLabel("Volume").check();
  await expect(chart).toHaveAttribute("data-volume", "on");
  await cfg.getByLabel("Volume").uncheck();

  // another instrument: the panel now shows ETH and loads ETH's history
  await cfg.getByLabel("Instrument").selectOption(ETH);
  await expect.poll(() => h.barCalls).toContain(`${ETH}|1-MINUTE`);
  await expect(first.getByRole("heading", { name: "ETHUSDT" })).toBeVisible();

  // line chart: the candle chart is replaced by the line chart, volume does not apply
  await cfg.getByLabel("Saved chart type").selectOption("line");
  await expect(first.getByTestId("candle-chart")).toHaveCount(0);
  await expect(first.locator(".chart-box canvas").first()).toBeVisible();
  await expect(cfg.getByLabel("Volume")).toBeDisabled();
  await cfg.getByLabel("Saved chart type").selectOption("candles");
  await expect(first.getByTestId("candle-chart")).toHaveAttribute("data-volume", "off");

  await saveAs(page, "Configured");
  const configured = lastBody(h, "POST").spec.panels.filter((x) => x.instrument_id === ETH && x.interval === "1-MINUTE");
  expect(configured).toHaveLength(1);
  expect(configured[0]).toMatchObject({ chart: "candles", volume: false });
  expect(h.errors).toEqual([]);
});

test("save as a named layout, reload and restore it (also as the layout that opens on load)", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(cards(page)).toHaveCount(2);
  await editToggle(page).click();
  await btn(page, "Add panel").click();
  const third = page.locator('[data-kind="chart"]').nth(2);
  await third.getByRole("button", { name: /^Configure / }).click();
  await third.getByRole("group", { name: /^Configure / }).getByLabel("Interval").selectOption("30-SECOND");
  await third.getByRole("group", { name: /^Configure / }).getByLabel("Chart type").selectOption("line");
  await saveAs(page, "  Three panels  ");
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  await expect(layoutSelect(page).locator("option:checked")).toHaveText("Three panels");
  expect(lastBody(h, "POST").name?.trim()).toBe("Three panels");
  expect(lastBody(h, "POST").spec.version).toBe(3); // Patch 5.4: the whole arrangement is saved; Patch D74: always as version 3
  expect(lastBody(h, "POST").spec.panels.filter((p) => p.kind === "chart")).toHaveLength(3);
  expect(lastBody(h, "POST").spec.panels.filter((p) => p.chart === "line" && p.interval === "30-SECOND")).toHaveLength(1);

  // reload: nothing opens on load yet, so the default layout is back, and the saved one is in the list
  await page.reload();
  await expect(cards(page)).toHaveCount(2);
  await expect(layoutSelect(page)).toHaveValue("");
  await layoutSelect(page).selectOption({ label: "Three panels" });
  await expect(cards(page)).toHaveCount(3);
  await expect(page.locator(".inst-card").filter({ has: page.getByRole("button", { name: "Line" }) })).not.toHaveCount(0);

  // make it the layout that opens on load; after a reload it is restored without choosing it
  await editToggle(page).click();
  await page.getByLabel("Open on load").click(); // the box follows the server's answer
  await expect(page.getByLabel("Open on load")).toBeChecked();
  await expect.poll(() => h.calls.filter((c) => c.method === "PUT").length).toBe(1);
  expect(lastBody(h, "PUT")).toEqual({ is_default: true });
  await page.reload();
  await expect(cards(page)).toHaveCount(3);
  await expect(layoutSelect(page).locator("option:checked")).toContainText("Three panels");
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);

  // an edit of the open layout is saved with Save (PUT of the spec), not as a new layout
  await editToggle(page).click();
  await page.getByRole("button", { name: /^Remove / }).last().click();
  await expect(cards(page)).toHaveCount(2);
  await btn(page, "Save").click();
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  expect(lastBody(h, "PUT").spec.panels.filter((p) => p.kind === "chart")).toHaveLength(2);
  expect(h.calls.filter((c) => c.method === "POST")).toHaveLength(1);
  expect(h.errors).toEqual([]);
});

test("switch between layouts and delete one", async ({ page }) => {
  const one = saved("Only BTC", [panel("p1", BTC, { w: 12 })]);
  const two = saved("Both, 1 minute", [panel("p1", BTC, { interval: "1-MINUTE" }), panel("p2", ETH, { x: 6, interval: "1-MINUTE" })]);
  const h = await setup(page, [one, two]);
  await page.goto("/live");
  await expect(layoutSelect(page).locator("option")).toHaveText(["Default (one card per instrument)", "Both, 1 minute", "Only BTC"]);
  await expect(cards(page)).toHaveCount(2); // the default

  await layoutSelect(page).selectOption({ label: "Only BTC" });
  await expect(cards(page)).toHaveCount(1);
  const wide = await box(card(page, BTC));
  const grid = await box(page.getByTestId("monitor-grid"));
  expect(wide.width).toBeGreaterThan(grid.width - 14 - 4); // 12 of 12 columns (the grid reaches 7 px past the page on each side, Patch D74)

  await layoutSelect(page).selectOption({ label: "Both, 1 minute" });
  await expect(cards(page)).toHaveCount(2);
  await expect(card(page, ETH).getByTestId("candle-chart")).toHaveAttribute("data-interval", "1-MINUTE");

  // delete it (the app asks first: dismissing keeps it)
  await editToggle(page).click();
  page.once("dialog", (d) => void d.dismiss());
  await btn(page, "Delete layout").click();
  expect(h.calls.filter((c) => c.method === "DELETE")).toHaveLength(0);
  await expect(layoutSelect(page).locator("option:checked")).toHaveText("Both, 1 minute");
  page.once("dialog", (d) => void d.accept());
  await btn(page, "Delete layout").click();
  await expect.poll(() => h.calls.filter((c) => c.method === "DELETE").length).toBe(1);
  expect(h.calls.find((c) => c.method === "DELETE")?.id).toBe(two.id);
  await expect(layoutSelect(page)).toHaveValue(""); // back to the default layout
  await expect(layoutSelect(page).locator("option")).toHaveText(["Default (one card per instrument)", "Only BTC"]);
  await expect(cards(page)).toHaveCount(2);
  expect(h.layouts.map((l) => l.name)).toEqual(["Only BTC"]);

  // switching away from unsaved edits asks first
  await layoutSelect(page).selectOption({ label: "Only BTC" });
  await page.getByRole("button", { name: "Remove BTCUSDT" }).click();
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  page.once("dialog", (d) => void d.dismiss());
  await layoutSelect(page).selectOption("");
  await expect(layoutSelect(page).locator("option:checked")).toHaveText("Only BTC");
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  expect(h.errors).toEqual([]);
});

test("an API error while saving shows a message and keeps the layout in the browser", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(cards(page)).toHaveCount(2);
  await editToggle(page).click();
  await btn(page, "Add panel").click();
  await btn(page, "Add panel").click();
  await expect(cards(page)).toHaveCount(4);

  h.failWrites = { status: 500, body: { error: "internal_error", message: "database is locked" } };
  await saveAs(page, "Will fail");
  const alert = page.locator(".alert.bad");
  await expect(alert).toContainText("Layout not saved");
  await expect(alert).toContainText("database is locked");
  await expect(alert).toContainText("Your changes are still here");
  await expect(cards(page)).toHaveCount(4);
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  await expect(page.getByLabel("Layout name")).toHaveValue("Will fail"); // the name form stays open
  await expect(layoutSelect(page)).toHaveValue("");

  // a validation error lists the details
  h.failWrites = { status: 422, body: { error: "validation_error", message: "request validation failed", details: [{ path: "spec.panels.0.w", message: "Input should be less than or equal to 12" }] } };
  await btn(page, "Save layout").click();
  await expect(alert).toContainText("request validation failed");
  await expect(alert).toContainText("spec.panels.0.w");
  await expect(cards(page)).toHaveCount(4);

  // a gateway error (no JSON body) and an unreachable API
  h.failWrites = { status: 502, body: {} };
  await btn(page, "Save layout").click();
  await expect(alert).toContainText("gateway error");
  h.unreachable = true;
  await btn(page, "Save layout").click();
  await expect(alert).toContainText("Cannot reach the platform API");
  await expect(cards(page)).toHaveCount(4);
  expect(h.layouts, "nothing was stored by the failed saves").toEqual([]);

  // nothing was lost: once the API is back the very same layout saves
  h.unreachable = false;
  h.failWrites = null;
  await btn(page, "Save layout").click();
  await expect(layoutSelect(page).locator("option:checked")).toHaveText("Will fail");
  await expect(alert).toHaveCount(0);
  await expect(cards(page)).toHaveCount(4);
  expect(lastBody(h, "POST").spec.panels.filter((p) => p.kind === "chart")).toHaveLength(4);
  expect(h.layouts).toHaveLength(1);
  expect(h.errors).toEqual([]);
});

test("a duplicate name is reported and the edits stay; a name that is too long is refused before the request", async ({ page }) => {
  const h = await setup(page, [saved("Taken", [panel("p1", BTC)])]);
  await page.goto("/live");
  await editToggle(page).click();
  await btn(page, "Add panel").click();
  await saveAs(page, "taken");
  await expect(page.locator(".alert.bad")).toContainText("already exists");
  await expect(cards(page)).toHaveCount(3);
  await page.getByLabel("Layout name").fill("x".repeat(70)); // maxLength 80 in the field, 64 for the server
  await btn(page, "Save layout").click();
  await expect(page.locator(".alert.bad")).toContainText("at most 64");
  expect(h.calls.filter((c) => c.method === "POST")).toHaveLength(1);
  await page.getByLabel("Layout name").fill("   ");
  await btn(page, "Save layout").click();
  await expect(page.locator(".alert.bad")).toContainText("Enter a name");
  await page.getByLabel("Layout name").fill("Fresh");
  await btn(page, "Save layout").click();
  await expect(layoutSelect(page).locator("option:checked")).toHaveText("Fresh");
  await expect(page.locator(".alert.bad")).toHaveCount(0);
});

test("an unreadable layout marked open on load falls back to the default cards with a note", async ({ page }) => {
  const broken: Saved = { ...saved("Broken", [], true), spec: null, invalid: true };
  await setup(page, [broken]);
  await page.goto("/live");
  await expect(cards(page)).toHaveCount(2);
  await expect(layoutSelect(page)).toHaveValue("");
  await expect(page.getByText("that opens on load is unreadable")).toBeVisible();
});

test("an unreadable stored layout is listed as such and can be deleted", async ({ page }) => {
  const broken: Saved = { ...saved("Broken", []), spec: null, invalid: true };
  const h = await setup(page, [broken]);
  await page.goto("/live");
  await expect(layoutSelect(page).locator("option")).toHaveText(["Default (one card per instrument)", "Broken (unreadable)"]);
  await layoutSelect(page).selectOption({ label: "Broken (unreadable)" });
  await expect(page.getByText("This layout is unreadable")).toBeVisible();
  await editToggle(page).click();
  page.once("dialog", (d) => void d.accept());
  await btn(page, "Delete layout").click();
  await expect.poll(() => h.calls.filter((c) => c.method === "DELETE").length).toBe(1);
  await expect(layoutSelect(page)).toHaveValue("");
  await expect(layoutSelect(page).locator("option")).toHaveCount(1);
});

test("a platform-api without layouts still shows the default Monitor", async ({ page }) => {
  const h = await setup(page);
  h.oldApi = true;
  await page.goto("/live");
  await expect(cards(page)).toHaveCount(2);
  await expect(page.getByText("Saved layouts are unavailable")).toBeVisible();
  await expect(layoutSelect(page).locator("option")).toHaveCount(1);
  await editToggle(page).click();
  await btn(page, "Add panel").click();
  await expect(cards(page)).toHaveCount(3); // editing still works, it just cannot be stored
  expect(h.errors).toEqual([]);
});

test("a layout whose panel shows an instrument the Monitor does not know renders a placeholder card", async ({ page }) => {
  await setup(page, [saved("Odd", [panel("p1", "SOLUSDT-LINEAR.BYBIT", { w: 12 })], true)]);
  await page.goto("/live");
  await expect(cards(page)).toHaveCount(1);
  await expect(page.getByRole("heading", { name: "SOLUSDT" })).toBeVisible();
  await expect(card(page, "SOLUSDT-LINEAR.BYBIT")).toContainText("no data");
  await expect(card(page, "SOLUSDT-LINEAR.BYBIT")).toHaveClass(/stale/);
});
