// Patch 5.4: every panel of the Monitor is part of the layout (add / remove / move / resize / fold), not only the charts. The
// default page is today's page; in "Edit layout" the Deployments, P&L, Equity, Decision, Balances, Positions, Orders, Events and
// Previous paper sessions panels get the same drag bar, resize corner and Remove button as the charts, and an "Add panel" picker
// (panel type, and for a chart the coin). Layouts saved by 4.1 (charts only, no `kind`) open with the info panels appended. Every
// panel can be folded to its header (remembered in localStorage) without losing its data or its charts. /api (a stateful mock of
// /api/monitor/layouts, deployments), /monitor/api/* and the /monitor/ws WebSocket are mocked.

import { expect, test, type Locator, type Page } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const T0 = 4_100_000_000; // far in the future: the live tail of the equity series never adds a point
const SID = "GraphStrategy-AAAAA";
const DEP = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const KINDS = ["deployments", "pnl", "equity", "decision", "balances", "positions", "history", "orders", "events", "ledger", "sessions"];
const LABEL: Record<string, string> = { deployments: "Deployments", pnl: "P&L per strategy", equity: "Equity and drawdown", decision: "Decision", balances: "Balances", positions: "Positions", history: "Position history", orders: "Orders", events: "Events", ledger: "Strategy ledger", sessions: "Previous paper sessions" };

const status = { environment: "demo", paper: true, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 };
const inst = (id: string, mid: string) => ({ instrument_id: id, quote: { bid: mid, ask: mid, ts: T0 }, mid, spread: "0.1", spread_bps: 0.01, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0, Number(mid)]] });
const snapshot = {
  type: "snapshot",
  status,
  instruments: { [BTC]: inst(BTC, "51207.15"), [ETH]: inst(ETH, "3100.5"), [SOL]: inst(SOL, "150.25") },
  accounts: [{ account_id: "BYBIT-PAPER-001", account_type: "MARGIN", source: "stream", updated: T0, balances: [{ currency: "USDT", total: "10000", locked: "0", free: "10000" }] }],
  positions: [{ position_id: "P-1", instrument_id: BTC, side: "LONG", quantity: "0.05", avg_px_open: "70000", unrealized_pnl: { amount: "55.5", currency: "USDT", source: "mark" }, strategy_id: SID }],
  orders: [{ client_order_id: "O-1", instrument_id: BTC, side: "BUY", order_type: "MARKET", quantity: "0.05", filled_qty: "0.05", avg_px: "70000", status: "FILLED", updated: T0 - 30, strategy_id: SID }],
  events: [{ ts: T0 - 30, kind: "fill", event: "Filled", instrument_id: BTC, side: "BUY", quantity: "0.05", price: "70000", status: "FILLED", strategy_id: SID }],
  strategies: { [SID]: { name: "BTC Trend", version: 3, deployment_id: DEP, instrument_id: BTC } },
};
const SERIES = [[T0 - 20, 10000, 0], [T0 - 15, 10100, 0], [T0 - 10, 10055.5, -0.4406]];

const quiet = { calls: 120, p50_ms: 0.4, p99_ms: 2.5, max_ms: 8.1, alert: null, paused: null };
const budget = { rate_per_sec: 10, own_rate_per_sec: 10, share_per_sec: 10, node_rate_per_sec: 20, alert: null };
const deployment = {
  id: DEP, strategy_id: "s", strategy_version: 3, strategy_name: "BTC Trend", code_sha256: "a".repeat(64), environment: "demo", instrument_id: BTC, instruments: [BTC], instrument_count: 1,
  risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" }, dry_run: false, flatten_only: false, sizing_leverage: 1, inputs: {}, label: "BTC Trend v3 · BTCUSDT",
  places_orders: true, state: "active", created_at: 1_800_000_000, stopped_at: null, stop_reason: null, slot: "AAAAA", nautilus_strategy_id: SID, paused_restart: false, node_state: "loaded", node_error: null, deployment_state: "running",
  instances: [{ instrument_id: BTC, slot: "AAAAA", nautilus_strategy_id: SID, state: "loaded", error: null, risk_cap: "engine+code", risk_cap_note: "", watchdog: quiet, order_budget: budget, kill: null, since: 1_800_000_000 }],
  alerts: [],
};

interface PanelDoc { id: string; kind?: string; instrument_id?: string; interval?: string; chart?: string; volume?: boolean; x: number; y: number; w: number; h: number }
interface SpecDoc { version: number; panels: PanelDoc[] }
interface Saved { id: string; name: string; is_default: boolean; created_at: number; updated_at: number; spec: SpecDoc | null; invalid?: boolean }
interface Call { method: string; id: string | null; body: Record<string, unknown> | null }
interface Harness { layouts: Saved[]; calls: Call[]; errors: string[]; seriesCalls: number }

let counter = 0;
const chartDoc = (id: string, instrument_id: string, over: Partial<PanelDoc> = {}): PanelDoc => ({ id, instrument_id, interval: "1-SECOND", chart: "candles", volume: true, x: 0, y: 0, w: 6, h: 11, ...over });
const saved = (name: string, spec: SpecDoc, is_default = false): Saved => ({ id: `00000000-0000-4000-8000-${String(++counter).padStart(12, "0")}`, name, is_default, created_at: T0, updated_at: T0, spec });

async function setup(page: Page, layouts: Saved[] = []): Promise<Harness> {
  const h: Harness = { layouts: layouts.map((l) => structuredClone(l)), calls: [], errors: [], seriesCalls: 0 };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  await page.route("**/api/deployments", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ engine: "multi", current: deployment, active: [deployment], node: { available: true, age_seconds: 1, engine: "multi" }, history: [], mainnet_confirm_phrase_required: true }) });
  });
  await page.route("**/api/data/bars**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ found: false, count: 0, candles: [] }) }));
  await page.route("**/monitor/api/candles**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ candles: [] }) }));
  await page.route("**/monitor/api/equity", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ generation: 1, currency: "USDT", points: 3, equity: 10055.5, peak: 10100, drawdown_pct: -0.4406, max_drawdown_pct: -1.2, thinned: false, unpriced_positions: 0, series: SERIES, paper: true }) }));
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => ws.send(JSON.stringify(snapshot)));
  await page.route("**/api/monitor/layouts**", async (route) => {
    const req = route.request();
    const method = req.method();
    const id = new URL(req.url()).pathname.split("/").slice(4)[0] ?? null;
    const body = method === "GET" || method === "DELETE" ? null : (req.postDataJSON() as Record<string, unknown>);
    const reply = (status: number, data?: unknown) => (data === undefined ? route.fulfill({ status }) : route.fulfill({ status, contentType: "application/json", body: JSON.stringify(data) }));
    if (method === "GET") return reply(200, { layouts: [...h.layouts].sort((a, b) => a.name.localeCompare(b.name)), max_layouts: 50 });
    h.calls.push({ method, id, body });
    if (method === "POST") {
      const made = saved(String(body?.name), body?.spec as SpecDoc, body?.is_default === true);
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

const cell = (page: Page, kind: string) => page.locator(`[data-panel-id="${kind}"]`);
const bar = (page: Page, kind: string) => cell(page, kind).getByTestId("panel-bar");
const cards = (page: Page) => page.getByTestId("monitor-panel");
const editToggle = (page: Page) => page.getByRole("button", { name: /^(Edit layout|Done editing)$/ });
const btn = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const kindSelect = (page: Page) => page.getByLabel("Panel type", { exact: true });
const coinSelect = (page: Page) => page.getByLabel("Coin to add", { exact: true });
const box = async (l: Locator) => {
  const b = await l.boundingBox();
  if (!b) throw new Error("no bounding box");
  return b;
};
const lastBody = (h: Harness, method: string) => h.calls.filter((c) => c.method === method).at(-1)?.body as { name?: string; spec: SpecDoc; is_default?: boolean };

/** a block that follows its content (Patch D74) settles within a few frames of the first draw: wait until its box stops changing */
async function settled(l: Locator) {
  let last = "";
  await expect.poll(async () => {
    const b = await l.boundingBox();
    const now = JSON.stringify(b);
    const same = now === last;
    last = now;
    await new Promise((r) => setTimeout(r, 300));
    return same;
  }).toBe(true);
}

async function drag(page: Page, from: { x: number; y: number }, by: { dx: number; dy: number }) {
  await page.mouse.move(from.x, from.y);
  await page.mouse.down();
  await page.mouse.move(from.x + by.dx / 2, from.y + by.dy / 2, { steps: 8 });
  await page.mouse.move(from.x + by.dx, from.y + by.dy, { steps: 8 });
  await page.mouse.up();
}

test("without a layout the page is today's page: the charts, then every panel in the old order, nothing to drag", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(cards(page)).toHaveCount(3);
  await expect(page.getByTestId("monitor-grid")).toHaveAttribute("data-editing", "off"); // Patch D74: the default page is the grid itself
  await settled(page.getByTestId("monitor-grid")); // the blocks settle on their content height first
  const info = page.getByTestId("monitor-grid");
  for (const id of ["monitor-deployments", "pnl-panel", "equity-panel", "decision-panel", "paper-sessions"]) await expect(info.getByTestId(id)).toHaveCount(1);
  for (const title of ["Simulated account (paper)", "Positions", "Orders", "Events"]) await expect(info.getByRole("heading", { name: title, exact: true })).toBeVisible();
  // the order of today's page, top to bottom, and Balances beside Positions
  const ys = await Promise.all(["monitor-deployments", "pnl-panel", "equity-panel", "decision-panel"].map(async (id) => (await box(info.getByTestId(id))).y));
  expect([...ys].sort((a, b) => a - b)).toEqual(ys);
  const [balances, positions] = [await box(info.getByRole("heading", { name: "Simulated account (paper)" })), await box(info.getByRole("heading", { name: "Positions", exact: true }))];
  expect(Math.abs(balances.y - positions.y)).toBeLessThan(2);
  await expect(page.getByTestId("panel-bar")).toHaveCount(0);
  await expect(page.locator(".react-resizable-handle:visible")).toHaveCount(0);
  expect(h.calls, "viewing the default page writes nothing").toEqual([]);
  expect(h.errors).toEqual([]);
});

test("editing the default: every panel has a drag bar and a Remove button, the picker offers a panel type and a coin", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await editToggle(page).click();
  await expect(page.getByTestId("monitor-grid")).toHaveAttribute("data-editing", "on");
  for (const kind of KINDS) {
    await expect(bar(page, kind), kind).toHaveCount(1);
    await expect(bar(page, kind)).toContainText(LABEL[kind]);
    await expect(cell(page, kind).getByRole("button", { name: `Remove ${LABEL[kind]}` })).toBeVisible();
  }
  await expect(page.locator(".react-resizable-handle-se:visible")).toHaveCount(3 + KINDS.length); // Patch D74: eight handles each, counted by the south-east one
  // the picker: every info panel is on the layout already, so only "Chart" can be added
  await expect(kindSelect(page)).toHaveValue("chart");
  for (const kind of KINDS) await expect(kindSelect(page).locator(`option[value="${kind}"]`)).toHaveText(`${LABEL[kind]} (on layout)`);
  for (const kind of KINDS) await expect(kindSelect(page).locator(`option[value="${kind}"]`)).toBeDisabled();
  // coins: the first coin without a chart is selected; all three are on the layout, so the first one is
  await expect(coinSelect(page)).toHaveValue(BTC);
  await expect(coinSelect(page).locator("option")).toHaveText([`${BTC} (on layout)`, `${ETH} (on layout)`, `${SOL} (on layout)`]);
});

test("remove an info panel and add it back; the picker shows what is on the layout", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await editToggle(page).click();
  await cell(page, "orders").getByRole("button", { name: "Remove Orders" }).click();
  await expect(cell(page, "orders")).toHaveCount(0);
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  await expect(kindSelect(page).locator('option[value="orders"]')).toHaveText("Orders");
  await expect(kindSelect(page).locator('option[value="orders"]')).toBeEnabled();
  await kindSelect(page).selectOption("orders");
  await expect(coinSelect(page), "a coin is only asked for a chart").toHaveCount(0);
  await btn(page, "Add panel").click();
  await expect(cell(page, "orders")).toHaveCount(1);
  await expect(bar(page, "orders")).toBeVisible();
  await expect(kindSelect(page).locator('option[value="orders"]')).toBeDisabled(); // single instance
  // the orders table works again in its new place and the data never stopped
  await expect(cell(page, "orders").getByText("FILLED", { exact: true })).toBeVisible();
  // the other panels did not move out of the grid
  await expect(page.getByTestId("panel-bar")).toHaveCount(KINDS.length);
});

test("removing a panel only removes it from the layout: the others keep their data", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await editToggle(page).click();
  await cell(page, "positions").getByRole("button", { name: "Remove Positions" }).click();
  await cell(page, "equity").getByRole("button", { name: "Remove Equity and drawdown" }).click();
  await expect(cell(page, "positions")).toHaveCount(0);
  await expect(cell(page, "equity")).toHaveCount(0);
  await expect(cell(page, "orders").getByText("FILLED", { exact: true })).toBeVisible();
  await expect(cell(page, "events").getByRole("cell", { name: "Filled", exact: true })).toBeVisible();
  await expect(cell(page, "balances").getByText("10,000", { exact: true }).first()).toBeVisible();
  await expect(cell(page, "deployments").getByTestId("monitor-deployment")).toHaveCount(1);
  await expect(cards(page)).toHaveCount(3);
  expect(h.calls, "nothing is written until the layout is saved").toEqual([]);
});

test("the chart picker: choose the coin, Add, the new chart shows that coin; the default is the first unused coin", async ({ page }) => {
  await setup(page, [saved("Two", { version: 2, panels: [{ ...chartDoc("p1", BTC), kind: "chart" }, { ...chartDoc("p2", ETH, { x: 6 }), kind: "chart" }] })]);
  await page.goto("/live");
  await page.locator("#mon-layout").selectOption({ label: "Two" });
  await editToggle(page).click();
  await expect(cards(page)).toHaveCount(2);
  // BTC and ETH are on the layout: SOL is first and preselected, the others are marked and last
  await expect(coinSelect(page)).toHaveValue(SOL);
  await expect(coinSelect(page).locator("option")).toHaveText([SOL, `${BTC} (on layout)`, `${ETH} (on layout)`]);
  await coinSelect(page).selectOption(ETH); // a coin already on the layout stays selectable (another interval)
  await btn(page, "Add panel").click();
  await expect(cards(page)).toHaveCount(3);
  await expect(page.locator(`[data-testid="monitor-panel"][data-instrument="${ETH}"]`)).toHaveCount(2);
  await coinSelect(page).selectOption(SOL);
  await btn(page, "Add panel").click();
  await expect(page.locator(`[data-testid="monitor-panel"][data-instrument="${SOL}"]`)).toHaveCount(1);
  // the panel's own Configure is unchanged
  await page.getByRole("button", { name: "Configure SOLUSDT" }).click();
  await expect(page.getByRole("group", { name: "Configure SOLUSDT" }).getByLabel("Instrument")).toHaveValue(SOL);
});

test("the Add panel button is disabled at 24 panels, and a chart needs an instrument", async ({ page }) => {
  const charts = Array.from({ length: 23 }, (_, i) => ({ ...chartDoc(`p${i}`, BTC, { x: (i % 2) * 6, y: (i >> 1) * 11 }), kind: "chart" }));
  await setup(page, [saved("Full", { version: 2, panels: [...charts, { id: "pnl", kind: "pnl", x: 0, y: 130, w: 12, h: 10 }] })]);
  await page.goto("/live");
  await page.locator("#mon-layout").selectOption({ label: "Full" });
  await editToggle(page).click();
  await expect(page.locator("[data-panel-id]")).toHaveCount(24);
  await expect(btn(page, "Add panel")).toBeDisabled();
  await kindSelect(page).selectOption("orders");
  await expect(btn(page, "Add panel")).toBeDisabled();
});

test("reset to default asks first and restores the default arrangement", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await editToggle(page).click();
  await cell(page, "orders").getByRole("button", { name: "Remove Orders" }).click();
  await cell(page, "events").getByRole("button", { name: "Remove Events" }).click();
  await expect(page.getByTestId("panel-bar")).toHaveCount(KINDS.length - 2);
  // declined: nothing changes
  page.once("dialog", (d) => d.dismiss());
  await page.getByTestId("reset-default").click();
  await expect(page.getByTestId("panel-bar")).toHaveCount(KINDS.length - 2);
  // confirmed
  page.once("dialog", (d) => {
    expect(d.message()).toContain("Reset");
    void d.accept();
  });
  await page.getByTestId("reset-default").click();
  await expect(page.getByTestId("panel-bar")).toHaveCount(KINDS.length);
  await expect(cards(page)).toHaveCount(3);
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0); // the same as the default it started from
});

test("move and resize an info panel, save, reload: the same layout comes back", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await editToggle(page).click();
  await cell(page, "orders").scrollIntoViewIfNeeded();
  const before = await box(cell(page, "orders"));
  // move it by its bar, resize it with its corner
  const b = await box(bar(page, "orders"));
  await drag(page, { x: b.x + 60, y: b.y + b.height / 2 }, { dx: 0, dy: 0 });
  const handle = await box(cell(page, "orders").locator(".react-resizable-handle-se"));
  await drag(page, { x: handle.x + handle.width / 2, y: handle.y + handle.height / 2 }, { dx: -300, dy: 120 });
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  const resized = await box(cell(page, "orders"));
  expect(resized.width).toBeLessThan(before.width - 100);
  expect(resized.height).toBeGreaterThan(before.height + 60);
  // save under a name and make it the layout that opens on load
  await btn(page, "Save as…").click();
  await page.getByLabel("Layout name").fill("Mine");
  await btn(page, "Save layout").click();
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  const posted = lastBody(h, "POST");
  expect(posted.spec.version).toBe(3); // Patch D74
  expect(posted.spec.panels.filter((p) => p.kind !== "chart").map((p) => p.kind).sort()).toEqual([...KINDS].sort());
  const sent = posted.spec.panels.find((p) => p.kind === "orders")!;
  expect(sent.w).toBeLessThan(24); // Patch D74: the default width is 24 of 24 columns
  expect(Object.keys(sent).sort()).toEqual(["fit", "h", "id", "kind", "w", "x", "y"]); // Patch D74: an info panel carries `fit`
  await page.getByLabel("Open on load").click();
  await expect(page.getByLabel("Open on load")).toBeChecked();
  await expect.poll(() => h.calls.filter((c) => c.method === "PUT").length).toBe(1);
  // Patch D74: outside editing a block follows its content, so the layout before and after the reload is compared in the same mode, once it has settled
  await editToggle(page).click();
  await settled(page.getByTestId("monitor-grid"));
  const gridTop = async () => (await box(page.getByTestId("monitor-grid"))).y;
  const after = await box(cell(page, "orders"));
  const afterY = after.y - (await gridTop());
  await page.reload();
  await expect(cell(page, "orders")).toHaveCount(1);
  await expect(page.locator("#mon-layout")).not.toHaveValue("");
  await settled(page.getByTestId("monitor-grid"));
  const reloaded = await box(cell(page, "orders"));
  expect(Math.abs(reloaded.width - after.width)).toBeLessThan(3);
  expect(Math.abs(reloaded.height - after.height)).toBeLessThan(3);
  expect(Math.abs(reloaded.y - (await gridTop()) - afterY)).toBeLessThan(3);
  expect(h.errors).toEqual([]);
});

test("a layout saved by 4.1 (charts, no kind) opens with every info panel appended below, and saving makes it version 2", async ({ page }) => {
  const h = await setup(page, [saved("Old", { version: 1, panels: [chartDoc("p1", BTC), chartDoc("p2", ETH, { x: 6 })] })]);
  await page.goto("/live");
  await page.locator("#mon-layout").selectOption({ label: "Old" });
  await expect(cards(page)).toHaveCount(2);
  for (const kind of KINDS) await expect(cell(page, kind), kind).toHaveCount(1);
  await expect(page.getByTestId("layout-dirty"), "opening it is not an edit").toHaveCount(0);
  const chartBottom = (await box(cards(page).first())).y + (await box(cards(page).first())).height;
  expect((await box(cell(page, "deployments"))).y).toBeGreaterThan(chartBottom - 5);
  expect(h.calls, "opening writes nothing: the stored layout is still version 1").toEqual([]);
  expect(h.layouts[0].spec?.version).toBe(1);
  // the first edit and Save store the whole arrangement
  await editToggle(page).click();
  await cell(page, "events").getByRole("button", { name: "Remove Events" }).click();
  await btn(page, "Save").click();
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  const put = lastBody(h, "PUT");
  expect(put.spec.version).toBe(3); // Patch D74
  expect(put.spec.panels.map((p) => p.kind).filter((k) => k !== "chart").sort()).toEqual(KINDS.filter((k) => k !== "events").sort());
  expect(put.spec.panels.filter((p) => p.kind === "chart")).toHaveLength(2);
  // the removed panel stays removed after a reload (version 2 is shown as saved)
  await page.reload();
  await page.locator("#mon-layout").selectOption({ label: "Old" });
  await expect(cell(page, "events")).toHaveCount(0);
  await expect(cell(page, "orders")).toHaveCount(1);
});

test("Stop and Kill in the Deployments panel work in edit mode and do not start a drag", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await editToggle(page).click();
  await settled(page.getByTestId("monitor-grid")); // Patch D74: the cards change from their natural height to their set height when editing starts
  const start = await box(cell(page, "deployments"));
  const stop = cell(page, "deployments").getByRole("button", { name: "Stop…" });
  const sb = await box(stop);
  // press on the button and pull: the panel must not move
  await drag(page, { x: sb.x + sb.width / 2, y: sb.y + sb.height / 2 }, { dx: 0, dy: 200 });
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  const end = await box(cell(page, "deployments"));
  expect([Math.round(end.x), Math.round(end.y)]).toEqual([Math.round(start.x), Math.round(start.y)]);
  // a plain click opens the confirmation
  await stop.click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  const kill = cell(page, "deployments").getByTestId("monitor-kill");
  await kill.click();
  await expect(page.getByTestId("kill-dialog")).toBeVisible();
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  expect(h.calls).toEqual([]);
});

test("folding a panel keeps it in the layout, shrinks it to its header and is remembered after a reload", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await editToggle(page).click();
  await btn(page, "Done editing").click();
  // not editing, still the default page: the same toggles work there
  const toggle = page.getByTestId("panel-toggle").filter({ has: page.locator("xpath=.") }).and(page.locator('[data-panel="orders"]'));
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  const body = page.locator(`#${await toggle.getAttribute("aria-controls")}`);
  await expect(body).toBeVisible();
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await expect(body).toBeHidden();
  await expect(page.getByTestId("panel-summary").filter({ hasText: "1 order" })).toBeVisible();
  expect(await page.evaluate(() => window.localStorage.getItem("monitor.collapsed.orders"))).toBe("1");
  await page.reload();
  await expect(toggle).toHaveAttribute("aria-expanded", "false"); // survives a reload
  // the title toggles too, and the keyboard (Enter / Space on the chevron button)
  await page.getByRole("heading", { name: "Orders", exact: true }).click();
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await toggle.focus();
  await page.keyboard.press("Enter");
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await page.keyboard.press("Space");
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  expect(await page.evaluate(() => window.localStorage.getItem("monitor.collapsed.orders")), "expanded is the default: the key is gone").toBeNull();
});

test("in a layout a folded panel shrinks to its header and the panels below move up; unfolding restores it", async ({ page }) => {
  await setup(page, [saved("Folds", { version: 2, panels: [{ id: "deployments", kind: "deployments", x: 0, y: 0, w: 12, h: 9 }, { id: "orders", kind: "orders", x: 0, y: 9, w: 12, h: 11 }, { id: "events", kind: "events", x: 0, y: 20, w: 12, h: 11 }] }, true)]);
  await page.goto("/live");
  await settled(cell(page, "orders")); // Patch D74: a block settles on its content height first
  await settled(cell(page, "events"));
  const ordersBefore = await box(cell(page, "orders"));
  const eventsBefore = await box(cell(page, "events"));
  await cell(page, "orders").locator('[data-testid="panel-toggle"]').click();
  await expect.poll(async () => (await box(cell(page, "orders"))).height).toBeLessThan(ordersBefore.height / 2);
  await expect.poll(async () => (await box(cell(page, "events"))).y).toBeLessThan(eventsBefore.y - ordersBefore.height / 2); // Patch D74: the Orders block is as high as its content now, so "moved up" is measured against its own height (it was a fixed 100 px against a fixed 388 px block)
  await cell(page, "orders").locator('[data-testid="panel-toggle"]').click();
  await expect.poll(async () => Math.round((await box(cell(page, "orders"))).height)).toBe(Math.round(ordersBefore.height));
  await expect.poll(async () => Math.round((await box(cell(page, "events"))).y)).toBe(Math.round(eventsBefore.y));
});

test("the equity and drawdown charts are still correct after a fold and unfold, and after a resize and a move", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  const panel = page.getByTestId("equity-panel");
  const chart = page.getByTestId("live-equity-chart");
  await expect(chart).toHaveAttribute("data-points", "3");
  await expect(panel.getByTestId("equity-equity")).toHaveText("10,055.50 USDT");
  const width = (await box(chart)).width;
  const canvasWidth = (await box(chart.locator("canvas").first())).width;
  expect(width).toBeGreaterThan(150);
  await panel.getByTestId("panel-toggle").click();
  await expect(chart, "folded: the body is hidden, the chart stays mounted").toBeHidden();
  await expect(panel.getByTestId("panel-summary")).toContainText("equity 10,055.50 USDT");
  await panel.getByTestId("panel-toggle").click();
  await expect(chart).toBeVisible();
  await expect(chart).toHaveAttribute("data-points", "3");
  await expect(chart.locator("canvas").first()).toBeVisible();
  await expect.poll(async () => Math.round((await box(chart)).width)).toBe(Math.round(width));
  await expect.poll(async () => (await box(chart.locator("canvas").first())).width, "the canvas has the width of its box again").toBeGreaterThan(canvasWidth - 4);
  await expect(page.getByTestId("live-drawdown-chart")).toHaveAttribute("data-points", "3");
  // in the layout grid: fold, unfold, narrow the panel, the charts follow the new width
  await editToggle(page).click();
  await cell(page, "equity").scrollIntoViewIfNeeded();
  const cellBox = await box(cell(page, "equity"));
  await cell(page, "equity").getByTestId("panel-toggle").click();
  await cell(page, "equity").getByTestId("panel-toggle").click();
  // the grid item grows back from its header height: measure the resize corner only when it has settled
  await expect.poll(async () => Math.round((await box(cell(page, "equity"))).height), { timeout: 10_000 }).toBe(Math.round(cellBox.height));
  await cell(page, "equity").locator(".react-resizable-handle-se").scrollIntoViewIfNeeded();
  const handle = await box(cell(page, "equity").locator(".react-resizable-handle-se"));
  await drag(page, { x: handle.x + handle.width / 2, y: handle.y + handle.height / 2 }, { dx: -(cellBox.width / 2), dy: 0 });
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  await expect.poll(async () => (await box(chart)).width).toBeLessThan(width * 0.75);
  await expect(chart).toHaveAttribute("data-points", "3");
  await expect.poll(async () => (await box(chart.locator("canvas").first())).width).toBeLessThan(canvasWidth * 0.75 + 4);
});

test("the coin filter still hides charts in a layout, and the info panels stay", async ({ page }) => {
  await setup(page);
  await page.goto("/live?coin=" + encodeURIComponent(BTC));
  await expect(page.locator(`[data-testid="monitor-panel"][data-instrument="${BTC}"]`)).toHaveCount(1);
  await expect(page.locator(`[data-testid="monitor-panel"][data-instrument="${ETH}"]`)).toHaveCount(0);
  await expect(page.getByTestId("monitor-hidden-note")).toContainText("2 charts hidden");
  await editToggle(page).click();
  await expect(cards(page), "editing shows every chart").toHaveCount(3);
  await expect(page.getByTestId("panel-bar")).toHaveCount(KINDS.length);
});

const DEPLOYMENTS_BELOW = {
  version: 2,
  panels: [
    { id: "deployments", kind: "deployments", x: 0, y: 0, w: 4, h: 6 }, // its minimum size, with panels directly below
    { id: "pnl", kind: "pnl", x: 0, y: 6, w: 12, h: 10 },
    { id: "equity", kind: "equity", x: 0, y: 16, w: 12, h: 15 },
  ],
};

async function dialogCoversThePage(page: Page, open: Locator, button: string) {
  await open.scrollIntoViewIfNeeded();
  await open.click();
  const overlay = page.locator(".overlay");
  await expect(overlay).toHaveCount(1);
  const size = await page.evaluate(() => ({ w: window.innerWidth, h: window.innerHeight }));
  const b = await box(overlay);
  expect([Math.round(b.x), Math.round(b.y), Math.round(b.width), Math.round(b.height)], "the backdrop is the window, not one grid cell").toEqual([0, 0, size.w, size.h]);
  // the dialog sits in <body>, outside the transformed grid item, and its buttons are the topmost thing at their centre
  expect(await page.evaluate(() => !!document.querySelector(".react-grid-item .overlay"))).toBe(false);
  for (const name of [button, "Cancel"]) {
    const target = page.getByRole("dialog").getByRole("button", { name, exact: true });
    await expect(target).toBeVisible();
    const hit = await target.evaluate((el) => {
      const r = el.getBoundingClientRect();
      const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
      return top === el || el.contains(top);
    });
    expect(hit, `${name} is not covered by another panel`).toBe(true);
  }
  await page.getByRole("dialog").getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.locator(".overlay")).toHaveCount(0);
}

for (const mode of ["open", "editing"] as const) {
  test(`Kill and Stop dialogs cover the whole window in a layout (${mode}), also with Deployments at its minimum size and panels below`, async ({ page }) => {
    await setup(page, [saved("Dialogs", DEPLOYMENTS_BELOW, true)]);
    await page.goto("/live");
    await expect(cell(page, "deployments")).toHaveCount(1);
    if (mode === "editing") await editToggle(page).click();
    await dialogCoversThePage(page, cell(page, "deployments").getByTestId("monitor-kill"), "Kill now");
    await dialogCoversThePage(page, cell(page, "deployments").getByRole("button", { name: "Stop…" }), "Stop strategy");
  });
}

test("a 4.1 layout with 24 charts still shows Deployments (Kill), Positions and Equity, under the grid", async ({ page }) => {
  const charts = Array.from({ length: 24 }, (_, i) => chartDoc(`p${i}`, [BTC, ETH, SOL][i % 3], { x: (i % 2) * 6, y: Math.floor(i / 2) * 11 }));
  await setup(page, [saved("Many", { version: 1, panels: charts }, true)]);
  await page.goto("/live");
  await expect(cards(page)).toHaveCount(24);
  const left = page.getByTestId("monitor-left");
  await expect(left.getByTestId("monitor-deployments")).toHaveCount(1);
  await expect(left.getByTestId("monitor-kill")).toBeVisible();
  await expect(left.getByRole("heading", { name: "Positions", exact: true })).toBeVisible();
  await expect(left.getByTestId("equity-panel")).toBeVisible();
  await expect(page.getByTestId("layout-note").first()).toContainText("do not fit in the grid");
  // below the last chart
  const lastChart = await box(cards(page).last());
  expect((await box(left)).y).toBeGreaterThan(lastChart.y);
  // opening it wrote nothing
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
});
