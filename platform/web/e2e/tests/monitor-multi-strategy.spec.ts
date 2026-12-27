// Patch 4.4: multi-strategy monitoring. A strategy (deployment) filter and a coin filter, multi-select with "All" by default,
// change every panel of the Monitor (charts, positions, orders, events, Deployments, the P&L table, the strategy curves);
// the choice survives a reload (URL query + localStorage); a P&L table per deployment (instances when expanded) with a
// combined row; per-strategy curves that show and hide with the filter; the per-strategy breakdown and curves in
// "Previous paper sessions"; an older dashboard without the new endpoints. Everything is mocked: /api (the platform's
// deployments and layouts), the dashboard's /monitor/api/* and the /monitor/ws WebSocket.

import { expect, test, type Page, type WebSocketRoute } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const T0 = 4_100_000_000;
const A1 = "GraphStrategy-a1";
const A2 = "GraphStrategy-a2";
const B1 = "GraphStrategy-b1";

const status = (paper: boolean, environment = "demo") => ({ environment, paper, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 });

const LABELS = {
  [A1]: { name: "SOL Momentum", version: 7, deployment_id: "dep-1", instrument_id: SOL },
  [A2]: { name: "SOL Momentum", version: 7, deployment_id: "dep-1", instrument_id: ETH },
  [B1]: { name: "BTC Trend", version: 2, deployment_id: "dep-2", instrument_id: BTC },
};

const ccy = (realized: number, unrealized: number, fees: number) => ({ USDT: { realized: realized.toFixed(4), unrealized: unrealized.toFixed(4), total: (realized + unrealized).toFixed(4), fees: fees.toFixed(6) } });
const prow = (id: string, dep: string, name: string, version: number, inst: string, c: object, n: { fills: number; trades: number; wins: number; losses: number; open: number }) => ({
  strategy_id: id,
  deployment_id: dep,
  name,
  version,
  instrument_id: inst,
  open_positions: n.open,
  unpriced_positions: 0,
  fills: n.fills,
  trades: n.trades,
  wins: n.wins,
  losses: n.losses,
  win_rate: n.trades ? n.wins / n.trades : null,
  currencies: c,
});
const ROWS = [
  prow(A1, "dep-1", "SOL Momentum", 7, SOL, ccy(12.5, 3.5, 0.4), { fills: 6, trades: 3, wins: 2, losses: 1, open: 1 }),
  prow(A2, "dep-1", "SOL Momentum", 7, ETH, ccy(-4, 1, 0.2), { fills: 2, trades: 1, wins: 0, losses: 1, open: 1 }),
  prow(B1, "dep-2", "BTC Trend", 2, BTC, ccy(7, 55.5, 0.1), { fills: 2, trades: 1, wins: 1, losses: 0, open: 1 }),
];
const table = (over: Record<string, unknown> = {}) => ({ generation: 1, paper: true, scope: over.paper === false ? "since_monitor_start" : "session", since: T0 - 1000, currency: "USDT", strategies: ROWS, deployments: [], combined: {}, series: [A1, A2, B1], truncated: false, server_time: T0, ...over });
const CURVES: Record<string, [number, number][]> = {
  [A1]: [[T0 - 100, 0], [T0 - 50, 5], [T0, 16]],
  [A2]: [[T0 - 100, 0], [T0 - 50, -1], [T0, -3]],
  [B1]: [[T0 - 100, 0], [T0, 62.5]],
};

const inst = (id: string, mid: string) => ({ instrument_id: id, quote: { bid: mid, ask: mid, ts: T0 }, mid, spread: "0.1", spread_bps: 0.01, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0, Number(mid)]] });
const pos = (id: string, instrument: string, strategy: string) => ({ position_id: id, instrument_id: instrument, side: "LONG", quantity: "1", avg_px_open: "100", unrealized_pnl: { amount: "1", currency: "USDT", source: "mark" }, strategy_id: strategy });
const ord = (id: string, instrument: string, strategy: string) => ({ client_order_id: id, instrument_id: instrument, side: "BUY", order_type: "MARKET", quantity: "1", filled_qty: "1", avg_px: "100", status: "FILLED", updated: T0 - 30, strategy_id: strategy });
const evt = (instrument: string, strategy: string) => ({ ts: T0 - 30, kind: "fill", event: "Filled", instrument_id: instrument, side: "BUY", quantity: "1", price: "100", status: "FILLED", strategy_id: strategy });

function snapshot(opts: { paper?: boolean; environment?: string; withPnl?: boolean; pnl?: unknown } = {}) {
  return {
    type: "snapshot",
    status: status(opts.paper ?? true, opts.environment),
    instruments: { [BTC]: inst(BTC, "51207.15"), [ETH]: inst(ETH, "3100.5"), [SOL]: inst(SOL, "150.25") },
    accounts: [{ account_id: "BYBIT-PAPER-001", account_type: "MARGIN", source: "stream", updated: T0, balances: [{ currency: "USDT", total: "10000", locked: "0", free: "10000" }] }],
    positions: [pos("P-1", BTC, B1), pos("P-2", SOL, A1), pos("P-3", ETH, A2)],
    orders: [ord("O-1", BTC, B1), ord("O-2", SOL, A1)],
    events: [evt(BTC, B1), evt(SOL, A1)],
    strategies: LABELS,
    equity: { generation: 1, currency: "USDT", points: 2, equity: 10060, peak: 10060, drawdown_pct: 0, max_drawdown_pct: 0, thinned: false, unpriced_positions: 0 },
    ...(opts.withPnl === false ? {} : { strategy_pnl: opts.pnl ?? table({ paper: opts.paper ?? true }) }),
  };
}

const update = (over: Record<string, unknown> = {}) => ({ type: "update", status: status(true), instruments: {}, accounts: [], positions: [], orders: [], removed: { positions: [], orders: [] }, events: [], candles: {}, ...over });

const DEPLOYMENT_BASE = { strategy_id: "s", code_sha256: "a", environment: "demo", risk: {}, dry_run: false, flatten_only: false, places_orders: true, state: "active", created_at: T0 - 5000, stopped_at: null, stop_reason: null, node_state: "loaded", strategy_version: 7 };
const DEPLOYMENTS = [
  { ...DEPLOYMENT_BASE, id: "dep-1", strategy_name: "SOL Momentum", instrument_id: SOL, instruments: [SOL, ETH], nautilus_strategy_id: A1, instances: [{ instrument_id: SOL, slot: "SOL", nautilus_strategy_id: A1, state: "loaded" }, { instrument_id: ETH, slot: "ETH", nautilus_strategy_id: A2, state: "loaded" }] },
  { ...DEPLOYMENT_BASE, id: "dep-2", strategy_name: "BTC Trend", strategy_version: 2, instrument_id: BTC, label: "BTC Trend v2 · BTCUSDT · fast=5", nautilus_strategy_id: B1 },
];

interface Harness {
  sockets: WebSocketRoute[];
  errors: string[];
  tableCalls: number;
  seriesCalls: string[][];
}

type Options = {
  paper?: boolean;
  environment?: string;
  /** an older dashboard: no `strategy_pnl` in the snapshot and 404 on both endpoints */
  oldDashboard?: boolean;
  sessions?: unknown[];
  detail?: unknown;
  layouts?: unknown[];
  /** replaces the P&L rows (and the curves) */
  pnlRows?: unknown[];
};

const tableFor = (opts: Options) => table({ paper: opts.paper ?? true, ...(opts.pnlRows ? { strategies: opts.pnlRows, series: [] } : {}) });

async function setup(page: Page, opts: Options = {}): Promise<Harness> {
  const h: Harness = { sockets: [], errors: [], tableCalls: 0, seriesCalls: [] };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  await page.route("**/api/deployments", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ engine: "multi", current: DEPLOYMENTS[0], active: DEPLOYMENTS, node: { available: true, age_seconds: 1 }, history: [], mainnet_confirm_phrase_required: true }) });
  });
  await page.route("**/api/monitor/layouts**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ layouts: opts.layouts ?? [], max_layouts: 50 }) }));
  await page.route("**/monitor/api/candles**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ candles: [] }) }));
  await page.route("**/monitor/api/equity", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ generation: 1, currency: "USDT", points: 2, equity: 10060, peak: 10060, drawdown_pct: 0, max_drawdown_pct: 0, thinned: false, unpriced_positions: 0, series: [[T0 - 20, 10000, 0], [T0 - 10, 10060, 0]], paper: opts.paper ?? true, server_time: T0 })}));
  await page.route("**/monitor/api/strategies/pnl", (route) => {
    expect(route.request().method(), "read-only: GET only").toBe("GET");
    h.tableCalls++;
    if (opts.oldDashboard) return route.fulfill({ status: 404, contentType: "application/json", body: "{}" });
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(tableFor(opts)) });
  });
  await page.route("**/monitor/api/strategies/pnl/series**", (route) => {
    expect(route.request().method(), "read-only: GET only").toBe("GET");
    const ids = (new URL(route.request().url()).searchParams.get("ids") ?? "").split(",").filter(Boolean);
    h.seriesCalls.push(ids);
    if (opts.oldDashboard) return route.fulfill({ status: 404, contentType: "application/json", body: "{}" });
    const series = Object.fromEntries(ids.filter((i) => CURVES[i]).map((i) => [i, CURVES[i]]));
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ generation: 1, currency: "USDT", series, unknown: ids.filter((i) => !CURVES[i]), paper: true, server_time: T0 }) });
  });
  await page.route("**/monitor/api/paper-sessions**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/monitor/api/paper-sessions") return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ sessions: opts.sessions ?? [], max_sessions: 30 }) });
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(opts.detail ?? {}) });
  });
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => {
    h.sockets.push(ws);
    ws.send(JSON.stringify(snapshot({ paper: opts.paper, environment: opts.environment, withPnl: !opts.oldDashboard, pnl: tableFor(opts) })));
  });
  return h;
}

const section = (page: Page, title: string) => page.locator("section.panel", { has: page.getByRole("heading", { name: title }) });
const cards = (page: Page) => page.getByTestId("monitor-panel");
const cardIds = async (page: Page) => (await cards(page).evaluateAll((els) => els.map((e) => e.getAttribute("data-instrument")))).sort();
const strategyIds = async (page: Page, title: string) => (await section(page, title).getByTestId("strategy-name").evaluateAll((els) => els.map((e) => e.getAttribute("data-strategy-id")))).sort();
const pnlRow = (page: Page, key: string) => page.locator(`[data-testid="pnl-row"][data-key="${key}"]`);
const combined = (page: Page) => page.getByTestId("pnl-combined");

async function pick(page: Page, which: "strategies" | "coins", name: string) {
  await page.getByTestId(`filter-${which}-button`).click();
  await page.getByRole("checkbox", { name, exact: true }).check();
  await page.keyboard.press("Escape");
}

test("with the default filter (All) nothing is hidden and the P&L table lists the deployments and a combined row", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(page.getByTestId("filter-strategies-button")).toContainText("All");
  await expect(page.getByTestId("filter-coins-button")).toContainText("All");
  await expect(page.getByTestId("filter-clear")).toHaveCount(0);
  await expect.poll(() => cardIds(page)).toEqual([BTC, ETH, SOL]);
  // one row per deployment, named like the labels (the platform's own deployment name for dep-2)
  await expect(pnlRow(page, "dep-1").getByTestId("pnl-name")).toHaveText("SOL Momentum v7");
  await expect(pnlRow(page, "dep-2").getByTestId("pnl-name")).toHaveText("BTC Trend v2 · BTCUSDT · fast=5");
  // dep-1 = SOL + ETH instances: realized 12.5 - 4, unrealized 3.5 + 1, trades 3 + 1, wins 2 of 4
  const d1 = pnlRow(page, "dep-1");
  await expect(d1.getByTestId("pnl-realized")).toHaveText("+8.50 USDT");
  await expect(d1.getByTestId("pnl-unrealized")).toHaveText("+4.50 USDT");
  await expect(d1.getByTestId("pnl-total")).toHaveText("+13.00 USDT");
  await expect(d1.getByTestId("pnl-fees")).toHaveText("0.6000 USDT");
  await expect(d1.getByTestId("pnl-trades")).toHaveText("4");
  await expect(d1.getByTestId("pnl-winrate")).toHaveText("50.0%");
  const d2 = pnlRow(page, "dep-2");
  await expect(d2.getByTestId("pnl-total")).toHaveText("+62.50 USDT");
  await expect(d2.getByTestId("pnl-winrate")).toHaveText("100.0%");
  // the combined row adds both up
  await expect(combined(page)).toContainText("Combined (all strategies)");
  await expect(combined(page).getByTestId("pnl-realized")).toHaveText("+15.50 USDT");
  await expect(combined(page).getByTestId("pnl-unrealized")).toHaveText("+60.00 USDT");
  await expect(combined(page).getByTestId("pnl-total")).toHaveText("+75.50 USDT");
  await expect(combined(page).getByTestId("pnl-trades")).toHaveText("5");
  await expect(combined(page).getByTestId("pnl-winrate")).toHaveText("60.0%");
  await expect(page.getByTestId("pnl-note")).toContainText("Current paper session");
  // the Deployments panel gains the realized figure of each deployment (from the same table)
  await expect(page.locator('[data-testid="monitor-deployment"][data-deployment-id="dep-1"] [data-testid="monitor-deployment-realized"]')).toHaveText("+8.50 USDT");
  // instances show when a deployment is expanded
  await expect(page.getByTestId("pnl-instance")).toHaveCount(0);
  await d1.getByTestId("pnl-expand").click();
  await expect(page.getByTestId("pnl-instance")).toHaveCount(2);
  await expect(page.locator(`[data-testid="pnl-instance"][data-strategy-id="${A2}"] [data-testid="pnl-total"]`)).toHaveText("-3.00 USDT");
  expect(h.errors).toEqual([]);
});

test("a strategy id reused by a newer deployment keeps the earlier deployment's figures under its own name", async ({ page }) => {
  const old = { ...prow(B1, "dep-9", "Old Breakout", 1, BTC, ccy(50, 0, 0.1), { fills: 2, trades: 1, wins: 1, losses: 0, open: 0 }), key: `${B1}@dep-9` };
  const current = { ...prow(B1, "dep-2", "BTC Trend", 2, BTC, ccy(-10, 5, 0.1), { fills: 2, trades: 1, wins: 0, losses: 1, open: 1 }), key: `${B1}@dep-2` };
  await setup(page, { pnlRows: [old, current] });
  await page.goto("/live");
  await expect(page.getByTestId("pnl-row")).toHaveCount(2);
  await expect(pnlRow(page, "dep-9").getByTestId("pnl-name")).toHaveText("Old Breakout v1");
  await expect(pnlRow(page, "dep-9").getByTestId("pnl-realized")).toHaveText("+50.00 USDT");
  await expect(pnlRow(page, "dep-2").getByTestId("pnl-name")).toHaveText("BTC Trend v2 · BTCUSDT · fast=5");
  await expect(pnlRow(page, "dep-2").getByTestId("pnl-realized")).toHaveText("-10.00 USDT");
  await expect(combined(page).getByTestId("pnl-realized")).toHaveText("+40.00 USDT");
  // the finished deployment can be filtered on its own
  await pick(page, "strategies", "Old Breakout v1");
  await expect(page.getByTestId("pnl-row")).toHaveCount(1);
  await expect(pnlRow(page, "dep-9")).toBeVisible();
});

test("the strategy filter changes every panel", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(cards(page)).toHaveCount(3);
  await pick(page, "strategies", "SOL Momentum v7");
  await expect(page.getByTestId("filter-strategies-button")).toContainText("SOL Momentum v7");
  await expect(page.getByTestId("filter-clear")).toBeVisible();
  // positions, orders, events: only the two instances of dep-1 (orders and events only A1 traded here)
  expect(await strategyIds(page, "Positions")).toEqual([A1, A2]);
  expect(await strategyIds(page, "Orders")).toEqual([A1]);
  expect(await strategyIds(page, "Events")).toEqual([A1]);
  // the Deployments panel
  await expect(page.getByTestId("monitor-deployment")).toHaveCount(1);
  await expect(page.getByTestId("monitor-deployment")).toHaveAttribute("data-deployment-id", "dep-1");
  await expect(section(page, "Deployments (1 of 2, filtered)")).toBeVisible();
  // the P&L table: one deployment, and the combined row follows it
  await expect(page.getByTestId("pnl-row")).toHaveCount(1);
  await expect(combined(page)).toContainText("Combined (filtered)");
  await expect(combined(page).getByTestId("pnl-total")).toHaveText("+13.00 USDT");
  await expect(combined(page).getByTestId("pnl-trades")).toHaveText("4");
  // the strategy curves: only dep-1
  await expect(page.getByTestId("strategy-pnl-chart")).toHaveAttribute("data-curves", "dep-1");
  // charts follow the coin filter only
  await expect(cards(page)).toHaveCount(3);
  // a second strategy: both again
  await pick(page, "strategies", "BTC Trend v2 · BTCUSDT · fast=5");
  await expect(page.getByTestId("filter-strategies-button")).toContainText("2 selected");
  await expect(page.getByTestId("monitor-deployment")).toHaveCount(2);
  await expect(page.getByTestId("pnl-row")).toHaveCount(2);
  expect(await strategyIds(page, "Positions")).toEqual([A1, A2, B1]);
  // Clear filter: back to All
  await page.getByTestId("filter-clear").click();
  await expect(page.getByTestId("filter-strategies-button")).toContainText("All");
  await expect(page.getByTestId("monitor-deployment")).toHaveCount(2);
  // nothing the filter does is a write
  expect(h.errors).toEqual([]);
});

test("the coin filter hides the other charts, rows and instances; a pinned chart stays", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await pick(page, "coins", "ETHUSDT LINEAR");
  await expect.poll(() => cardIds(page)).toEqual([ETH]);
  await expect(page.getByTestId("monitor-hidden-note")).toContainText("2 charts hidden");
  expect(await strategyIds(page, "Positions")).toEqual([A2]);
  await expect(section(page, "Orders").getByTestId("strategy-name")).toHaveCount(0);
  await expect(page.getByTestId("monitor-deployment")).toHaveCount(1); // dep-1 trades ETH too
  await expect(page.getByTestId("monitor-deployment")).toHaveAttribute("data-deployment-id", "dep-1");
  // the P&L of dep-1 is now only its ETH instance
  await expect(pnlRow(page, "dep-1").getByTestId("pnl-total")).toHaveText("-3.00 USDT");
  await expect(combined(page).getByTestId("pnl-total")).toHaveText("-3.00 USDT");
  // select BTC too, pin it, then drop it from the filter: the pinned chart stays
  await pick(page, "coins", "BTCUSDT LINEAR");
  await expect.poll(() => cardIds(page)).toEqual([BTC, ETH]);
  await page.locator(`[data-testid="monitor-panel"][data-instrument="${BTC}"]`).getByTestId("pin-chart").click();
  await page.getByTestId("filter-coins-button").click();
  await page.getByRole("checkbox", { name: "BTCUSDT LINEAR", exact: true }).uncheck();
  await page.keyboard.press("Escape");
  await expect.poll(() => cardIds(page)).toEqual([BTC, ETH]);
  await expect(page.getByTestId("monitor-hidden-note")).toContainText("1 chart hidden");
  // unpin: it goes
  await page.locator(`[data-testid="monitor-panel"][data-instrument="${BTC}"]`).getByTestId("pin-chart").click();
  await expect.poll(() => cardIds(page)).toEqual([ETH]);
});

test("saved layouts keep working: the filter hides panels without touching the layout", async ({ page }) => {
  const panel = (id: string, instrument_id: string, x: number) => ({ id, instrument_id, interval: "1-SECOND", chart: "candles", volume: true, x, y: 0, w: 4, h: 10 });
  const layout = { id: "00000000-0000-4000-8000-000000000001", name: "Three", is_default: true, created_at: T0, updated_at: T0, spec: { version: 1, panels: [panel("p1", BTC, 0), panel("p2", ETH, 4), panel("p3", SOL, 8)] } };
  await setup(page, { layouts: [layout] });
  await page.goto("/live");
  await expect(cards(page)).toHaveCount(3);
  await pick(page, "coins", "SOLUSDT LINEAR");
  await expect.poll(() => cardIds(page)).toEqual([SOL]);
  await expect(page.getByTestId("monitor-hidden-note")).toContainText("2 charts hidden");
  // editing shows every panel of the layout again (the filter is not part of the layout)
  await page.getByRole("button", { name: "Edit layout" }).click();
  await expect(cards(page)).toHaveCount(3);
  await page.getByRole("button", { name: "Done editing" }).click();
  await expect.poll(() => cardIds(page)).toEqual([SOL]);
  await page.getByTestId("filter-clear").click();
  await expect(cards(page)).toHaveCount(3);
});

test("the filter is in the URL and survives a reload; the stored choice applies without a query", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await pick(page, "strategies", "BTC Trend v2 · BTCUSDT · fast=5");
  await pick(page, "coins", "BTCUSDT LINEAR");
  await expect.poll(() => new URL(page.url()).searchParams.get("strategy")).toBe("dep-2");
  await expect.poll(() => new URL(page.url()).searchParams.get("coin")).toBe(BTC);
  expect(await page.evaluate(() => JSON.parse(localStorage.getItem("zevs.monitor.filter.v1") ?? "null"))).toEqual({ strategies: ["dep-2"], coins: [BTC] });
  await page.reload();
  await expect(page.getByTestId("filter-strategies-button")).toContainText("BTC Trend v2");
  await expect(page.getByTestId("filter-coins-button")).toContainText("BTCUSDT LINEAR");
  await expect.poll(() => cardIds(page)).toEqual([BTC]);
  expect(await strategyIds(page, "Positions")).toEqual([B1]);
  await expect(page.getByTestId("pnl-row")).toHaveCount(1);
  // the address without a query: the stored choice applies (and is written back to the address)
  await page.goto("/live");
  await expect(page.getByTestId("filter-strategies-button")).toContainText("BTC Trend v2");
  await expect.poll(() => cardIds(page)).toEqual([BTC]);
  await expect.poll(() => new URL(page.url()).searchParams.get("strategy")).toBe("dep-2");
  // a query that names a filter wins over the stored one
  await page.goto(`/live?strategy=dep-1`);
  await expect(page.getByTestId("filter-strategies-button")).toContainText("SOL Momentum v7");
  await expect(page.getByTestId("filter-coins-button")).toContainText("All");
  expect(await strategyIds(page, "Positions")).toEqual([A1, A2]);
  // Clear filter empties both the address and the stored choice
  await page.getByTestId("filter-clear").click();
  await expect.poll(() => new URL(page.url()).search).toBe("");
  expect(await page.evaluate(() => JSON.parse(localStorage.getItem("zevs.monitor.filter.v1") ?? "null"))).toEqual({ strategies: [], coins: [] });
});

test("D67b: a filter saved under the old storage name still applies and moves to the new name", async ({ page }) => {
  await setup(page);
  await page.addInitScript(([k, v]) => {
    if (sessionStorage.getItem("__seeded")) return;
    sessionStorage.setItem("__seeded", "1");
    localStorage.setItem(k, v);
  }, ["nautilus.monitor.filter.v1", JSON.stringify({ strategies: ["dep-2"], coins: [BTC] })] as const);
  await page.goto("/live");
  await expect(page.getByTestId("filter-strategies-button")).toContainText("BTC Trend v2");
  await expect.poll(() => cardIds(page)).toEqual([BTC]);
  expect(await page.evaluate(() => JSON.parse(localStorage.getItem("zevs.monitor.filter.v1") ?? "null"))).toEqual({ strategies: ["dep-2"], coins: [BTC] });
  expect(await page.evaluate(() => localStorage.getItem("nautilus.monitor.filter.v1"))).toBeNull();
});

test("strategy P&L curves show and hide with the filter, and only the wanted curves are requested", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live?strategy=dep-2");
  await expect(page.getByTestId("strategy-pnl-chart")).toHaveAttribute("data-curves", "dep-2");
  await expect(page.getByTestId("strategy-pnl-chart")).toHaveAttribute("data-points", "2");
  expect(h.seriesCalls).toEqual([[B1]]); // dep-1's curves were not requested
  // all deployments: dep-1's two instances are summed into one curve (3 points), dep-2's has 2
  await page.getByTestId("filter-clear").click();
  await expect(page.getByTestId("strategy-pnl-chart")).toHaveAttribute("data-curves", "dep-1|dep-2");
  await expect(page.getByTestId("strategy-pnl-chart")).toHaveAttribute("data-points", "5");
  expect(h.seriesCalls.flat().sort()).toEqual([A1, A2, B1].sort());
  await expect(page.getByTestId("pnl-curve-legend")).toHaveCount(2);
  // a coin filter restricts a deployment's curve to its matching instances: ETH is only A2's
  await pick(page, "coins", "ETHUSDT LINEAR");
  await expect(page.getByTestId("strategy-pnl-chart")).toHaveAttribute("data-curves", "dep-1");
  await expect(page.getByTestId("strategy-pnl-chart")).toHaveAttribute("data-points", "3");
  // a filter that matches nothing: no curve, and the panel says so
  await pick(page, "strategies", "BTC Trend v2 · BTCUSDT · fast=5");
  await expect(page.getByTestId("strategy-pnl-chart")).toHaveCount(0);
  await expect(page.getByTestId("equity-strategy-curves-empty")).toContainText("No strategy matches the filter");
  await expect(page.getByTestId("pnl-none-match")).toBeVisible();
  // the account equity curve is not filtered
  await expect(page.getByTestId("live-equity-chart")).toBeVisible();
});

test("a socket update refreshes the table and appends curve points", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(page.getByTestId("strategy-pnl-chart")).toHaveAttribute("data-points", "5");
  await expect(pnlRow(page, "dep-2").getByTestId("pnl-total")).toHaveText("+62.50 USDT");
  const rows = [ROWS[0], ROWS[1], prow(B1, "dep-2", "BTC Trend", 2, BTC, ccy(20, 50, 0.3), { fills: 4, trades: 2, wins: 2, losses: 0, open: 1 })];
  h.sockets[0].send(JSON.stringify(update({ strategy_pnl: { ...table({ strategies: rows }), new_points: { [B1]: [[T0 + 10, 70]] } } })));
  await expect(pnlRow(page, "dep-2").getByTestId("pnl-total")).toHaveText("+70.00 USDT");
  await expect(pnlRow(page, "dep-2").getByTestId("pnl-trades")).toHaveText("2");
  await expect(combined(page).getByTestId("pnl-total")).toHaveText("+83.00 USDT");
  await expect(page.getByTestId("strategy-pnl-chart")).toHaveAttribute("data-points", "6");
  // points alone (no table) are enough
  h.sockets[0].send(JSON.stringify(update({ strategy_pnl: { generation: 1, currency: "USDT", new_points: { [B1]: [[T0 + 20, 71]] } } })));
  await expect(page.getByTestId("strategy-pnl-chart")).toHaveAttribute("data-points", "7");
  await expect(pnlRow(page, "dep-2").getByTestId("pnl-total")).toHaveText("+70.00 USDT");
  // a started-over snapshot (node restart) replaces the table and reloads the curves
  h.sockets[0].send(JSON.stringify(snapshot({ pnl: table({ generation: 2, strategies: [], series: [] }) })));
  await expect(page.getByTestId("pnl-empty")).toBeVisible();
  await expect(page.getByTestId("strategy-pnl-chart")).toHaveCount(0);
});

test("real modes say the figures are live only", async ({ page }) => {
  await setup(page, { paper: false, environment: "testnet" });
  await page.goto("/live");
  await expect(page.getByTestId("pnl-note")).toContainText("Live only, since the monitor service started");
  await expect(page.getByTestId("pnl-panel")).toContainText("since monitor start");
  await expect(pnlRow(page, "dep-1")).toBeVisible();
});

test("an older dashboard without the new endpoints degrades gracefully", async ({ page }) => {
  const h = await setup(page, { oldDashboard: true });
  await page.goto("/live");
  await expect(page.getByTestId("pnl-unavailable")).toContainText("does not provide per-strategy P&L yet");
  await expect(page.getByTestId("equity-strategy-curves")).toHaveCount(0);
  await expect(page.getByTestId("equity-panel")).toBeVisible();
  await expect(page.getByTestId("live-equity-chart")).toBeVisible(); // the account curve is unaffected
  // the Deployments panel shows no realized figure; everything else still works and still filters
  await expect(page.locator('[data-testid="monitor-deployment"][data-deployment-id="dep-1"] [data-testid="monitor-deployment-realized"]')).toHaveText("—");
  await pick(page, "strategies", "BTC Trend v2 · BTCUSDT · fast=5");
  expect(await strategyIds(page, "Positions")).toEqual([B1]);
  await expect(page.getByTestId("monitor-deployment")).toHaveCount(1);
  expect(h.tableCalls).toBeGreaterThan(0);
  expect(h.errors).toEqual([]);
});

const SESSION_ROW = (id: string, dep: string, name: string, c: object, n: { fills: number; trades: number; wins: number; losses: number; open: number }) => prow(id, dep, name, 7, SOL, c, n);
const money = (amount: string) => ({ amount, currency: "USDT" });
const session = (over: Record<string, unknown> = {}) => ({
  sid: "1799990000-pe1abcde",
  epoch: "demo:pe1:1799990000",
  started_at: T0 - 20_000,
  ended_at: T0 - 10_000,
  end_reason: "node_restart",
  end_detected_late: false,
  strategies: [A1, A2],
  strategy_labels: { [A1]: LABELS[A1], [A2]: LABELS[A2] },
  fills: 4,
  trades: 2,
  realized_pnl: { USDT: "8.5" },
  fees: { USDT: "0.6" },
  start_balance: { currency: "USDT", total: "10000", free: "10000", locked: "0" },
  end_balance: { currency: "USDT", total: "10008", free: "10008", locked: "0" },
  end_equity: null,
  closed_by_restart: [{ position_id: "P-9", instrument_id: SOL, strategy_id: A1, side: "LONG", quantity: "1", avg_px_open: "100", close_px: "103", pnl: money("3.5"), source: "node_paper_state" }],
  end_estimated: false,
  truncated: false,
  records: 5,
  ...over,
});
const PNL_SESSION = {
  strategies: [
    SESSION_ROW(A1, "dep-1", "SOL Momentum", ccy(12.5, 3.5, 0.4), { fills: 3, trades: 2, wins: 2, losses: 0, open: 1 }),
    SESSION_ROW(A2, "dep-1", "SOL Momentum", ccy(-4, 0, 0.2), { fills: 1, trades: 1, wins: 0, losses: 1, open: 0 }),
  ],
  deployments: [],
  combined: SESSION_ROW("combined", "", "", ccy(8.5, 3.5, 0.6), { fills: 4, trades: 3, wins: 2, losses: 1, open: 1 }),
  unrealized_is: "settled_at_restart",
};

test("a previous paper session shows the per-strategy breakdown and curves; an older one says it has none", async ({ page }) => {
  const withPnl = session({ strategy_pnl: PNL_SESSION });
  const older = session({ sid: "1799980000-pe0abcde", started_at: T0 - 40_000, ended_at: T0 - 30_000 });
  await setup(page, {
    sessions: [withPnl, older],
    detail: { session: withPnl, fills: [], trades: [], events: [], events_total: 0, equity: null, strategy_pnl_series: { currency: "USDT", series: { [A1]: [[T0 - 15_000, 0], [T0 - 12_000, 9], [T0 - 10_500, 16]], [A2]: [[T0 - 15_000, 0], [T0 - 11_000, -4]] } } },
  });
  await page.goto("/live");
  const rows = page.getByTestId("paper-session-row");
  await expect(rows).toHaveCount(2);
  await rows.nth(0).getByRole("button", { name: /details of the session/ }).click();
  const pnl = page.getByTestId("paper-session-pnl");
  await expect(pnl).toBeVisible();
  const dep = pnl.getByTestId("pnl-row");
  await expect(dep).toHaveCount(1); // two instances of one deployment
  await expect(dep.getByTestId("pnl-name")).toHaveText("SOL Momentum v7");
  await expect(dep.getByTestId("pnl-realized")).toHaveText("+8.50 USDT");
  await expect(dep.getByTestId("pnl-unrealized")).toHaveText("+3.50 USDT");
  await expect(dep.getByTestId("pnl-trades")).toHaveText("3");
  await expect(dep.getByTestId("pnl-winrate")).toHaveText("66.7%");
  await expect(pnl.getByTestId("pnl-combined").getByTestId("pnl-total")).toHaveText("+12.00 USDT");
  await expect(pnl.getByTestId("paper-session-pnl-curves")).toHaveAttribute("data-count", "1");
  await expect(page.getByTestId("session-strategy-pnl-chart")).toHaveAttribute("data-curves", "dep-1");
  await expect(page.getByTestId("session-strategy-pnl-chart")).toHaveAttribute("data-points", "4"); // the two instances summed on the union of times
  // a session recorded before 4.4 has no breakdown (and says so)
  await rows.nth(1).getByRole("button", { name: /details of the session/ }).click();
  await expect(page.getByTestId("paper-session-no-pnl")).toBeVisible();
});
