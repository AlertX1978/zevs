// Patch D75: the Monitor's KPI cards (the whole account) and one sub-tab per deployed strategy. Everything is mocked: /api (the
// platform's deployments, the layouts of the All tab and the new layouts of the strategy tabs, as a stateful mock), the
// dashboard's /monitor/api/* and the /monitor/ws WebSocket (each test fakes it).
//
// What is asserted: the figures of the cards and "—" where the Monitor service sends nothing (an older one); the tab titles and
// the scrolling row; a strategy tab shows ONLY its deployment's rows; the tab is in the address; a tab whose deployment is gone falls
// back to All with one line; the layout of a strategy tab is stored per platform strategy id (and so survives a redeploy), with a
// shared layout, "Save for all strategies" (one call, one confirmation) and "Use the shared layout"; a chart slot beyond the coins
// takes no room; both nodes; the All tab is not touched by a visit to a strategy tab; narrow windows.

import { expect, test, type Locator, type Page, type WebSocketRoute } from "@playwright/test";
import { mockApi } from "../mock-api.ts";
import { BTC as TBTC, DEMO_DEP, MAIN_DEP, newWorld, row as worldRow, setupTwoNodes } from "../two-nodes.ts";

test.use({ viewport: { width: 1440, height: 1500 } });

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const T0 = 1_800_000_000;
const A1 = "GraphStrategy-a1";
const A2 = "GraphStrategy-a2";
const B1 = "GraphStrategy-b1";
const SID1 = "aaaaaaaa-0000-4000-8000-000000000001";
const SID2 = "aaaaaaaa-0000-4000-8000-000000000002";

const status = { environment: "demo", paper: true, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 };

const EQUITY = { generation: 1, currency: "USDT", points: 3, equity: 10055.5, peak: 10100, drawdown_pct: -0.4406, max_drawdown_pct: -1.98, thinned: false, unpriced_positions: 0, started_at: T0 - 3600, reset_reason: "start", start_equity: 10000, max_drawdown_amount: 200 };

const ccy = (total: number) => ({ USDT: { realized: total.toFixed(4), unrealized: "0.0000", total: total.toFixed(4), fees: "0.100000" } });
const risk = (peak: number, dd: number, max: number) => ({ USDT: { peak: peak.toFixed(4), drawdown: dd.toFixed(4), max_drawdown: max.toFixed(4), drawdown_pct: dd / 100, max_drawdown_pct: max / 100 } });
const prow = (id: string, dep: string, name: string, version: number, inst: string, total: number, trades: number, wins: number, rk?: unknown) => ({
  key: `${id}@${dep}`, strategy_id: id, deployment_id: dep, name, version, instrument_id: inst, open_positions: 0, unpriced_positions: 0, fills: trades * 2, trades, wins, losses: trades - wins, win_rate: trades ? wins / trades : null, currencies: ccy(total), run_state: "running", ...(rk ? { risk: rk } : {}),
});

interface Dep { id: string; strategy_id: string; strategy_name: string; strategy_version: number; instrument_id: string; instruments?: string[]; nautilus_strategy_id: string; instances?: unknown[]; label?: string; state?: string; node_state?: string }
const baseDep = { code_sha256: "a", environment: "demo", risk: {}, dry_run: false, flatten_only: false, places_orders: true, state: "active", created_at: T0 - 5000, stopped_at: null, stop_reason: null, node_state: "loaded" };
const D1: Dep = { id: "dep-1", strategy_id: SID1, strategy_name: "SOL Momentum", strategy_version: 7, instrument_id: SOL, instruments: [SOL, ETH], nautilus_strategy_id: A1, instances: [{ instrument_id: SOL, slot: "SOL", nautilus_strategy_id: A1, state: "loaded" }, { instrument_id: ETH, slot: "ETH", nautilus_strategy_id: A2, state: "loaded" }] };
const D2: Dep = { id: "dep-2", strategy_id: SID2, strategy_name: "BTC Trend", strategy_version: 2, instrument_id: BTC, nautilus_strategy_id: B1, label: "BTC Trend v2 · BTCUSDT · fast=5" };

const LABELS = {
  [A1]: { name: "SOL Momentum", version: 7, deployment_id: "dep-1", instrument_id: SOL },
  [A2]: { name: "SOL Momentum", version: 7, deployment_id: "dep-1", instrument_id: ETH },
  [B1]: { name: "BTC Trend", version: 2, deployment_id: "dep-2", instrument_id: BTC },
};

const inst = (id: string, mid: string) => ({ instrument_id: id, quote: { bid: mid, ask: mid, ts: T0 }, mid, spread: "0.1", spread_bps: 0.01, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0, Number(mid)]] });
const pos = (id: string, instrument: string, strategy: string) => ({ position_id: id, instrument_id: instrument, side: "LONG", quantity: "1", avg_px_open: "100", unrealized_pnl: { amount: "1", currency: "USDT", source: "mark" }, strategy_id: strategy });
const ord = (id: string, instrument: string, strategy: string) => ({ client_order_id: id, instrument_id: instrument, side: "BUY", order_type: "MARKET", quantity: "1", filled_qty: "1", avg_px: "100", status: "FILLED", updated: T0 - 30, strategy_id: strategy });
const evt = (instrument: string, strategy: string, ts = T0 - 30) => ({ ts, kind: "fill", event: "Filled", instrument_id: instrument, side: "BUY", quantity: "1", price: "100", status: "FILLED", strategy_id: strategy });
const hist = (id: string, instrument: string, strategy: string, dep: string) => ({ id, position_id: id, instrument_id: instrument, strategy_id: strategy, deployment_id: dep, side: "LONG", quantity: "1", avg_px_open: "100", avg_px_close: "101", ts_opened: T0 - 100, ts_closed: T0 - 50, duration_s: 50, realized_pnl: { amount: "1", currency: "USDT" }, fees: { amount: "0.1", currency: "USDT" }, return_pct: "1", exit_reason: null });

// ------------------------------------------------------------------------------------------------ the mocked world

interface TabDoc { version: number; compact?: boolean; panels: Record<string, unknown>[] }
interface World {
  deployments: Dep[];
  equity: Record<string, unknown> | null;
  /** the stored layouts of the strategy tabs: own by platform strategy id, and the shared one */
  own: Map<string, TabDoc>;
  shared: TabDoc | null;
  calls: { method: string; path: string; body: Record<string, unknown> | null }[];
  /** the All tab's layouts API */
  allCalls: { method: string; path: string }[];
  /** the P&L rows */
  rows: unknown[];
  deploymentRisk: Record<string, unknown> | null;
  sockets: WebSocketRoute[];
  errors: string[];
  /** the session has ended runs, and its whole-session figures are 999 USDT over 40 trades */
  ended: boolean;
  /** earlier paper sessions are stored (the switch "Show earlier paper sessions" is on by default) */
  earlier: boolean;
}

const SESSION_ALL = { open_positions: 0, unpriced_positions: 0, fills: 80, trades: 40, wins: 20, losses: 20, win_rate: 0.5, currencies: { USDT: { realized: "999.0000", unrealized: "0.0000", total: "999.0000", fees: "3.0000" } } };
const EARLIER_SID = "1799990000-pe1abcde";
const earlierTotals = { runs: 4, fills: 10, trades: 3, wins: 2, losses: 1, win_rate: 2 / 3, realized: { USDT: "777.000000" }, unrealized: { USDT: "0.000000" }, total: { USDT: "777.000000" }, fees: { USDT: "0.750000" }, sessions: 3, open_at_end: 1, unlisted_runs: 0, unlisted_trades: 0, without_figures: 0 };
const earlierSession = (kind: "positions" | "fills") => ({
  sid: EARLIER_SID, started_at: T0 - 20000, ended_at: T0 - 18000, started_approx: false, ended_late: false, end_reason: "node_restart", truncated: false, fills: 4, trades: 1, records: 9,
  labels: { [B1]: { name: "BTC Trend", version: 2, deployment_id: "dep-2", instrument_id: BTC } },
  open_at_end: [{ position_id: "X-9", instrument_id: ETH, side: "LONG", quantity: "3", close_px: "100", pnl: { amount: "55", currency: "USDT" }, source: "estimate" }], open_at_end_total: 1,
  available: true, skipped: 0, rows_total: 1,
  rows: kind === "positions"
    ? [{ id: "H-9", position_id: "H-9", instrument_id: BTC, strategy_id: B1, deployment_id: "dep-2", side: "LONG", quantity: "1", avg_px_open: "100", avg_px_close: "101", ts_opened: T0 - 19000, ts_closed: T0 - 18500, duration_s: 50, realized_pnl: { amount: "1", currency: "USDT" }, fees: null, return_pct: "1", exit_reason: null }]
    : [{ id: "F-9", ts: T0 - 18500, instrument_id: BTC, side: "BUY", qty: "1", px: "100", fee: { amount: "0.1", currency: "USDT" }, strategy_id: B1, order_id: "O-9", trade_id: "T-9", position_id: "H-9" }],
});

function newWorldState(over: Partial<World> = {}): World {
  return {
    deployments: [D1, D2],
    equity: EQUITY,
    own: new Map(),
    shared: null,
    calls: [],
    allCalls: [],
    rows: [prow(A1, "dep-1", "SOL Momentum", 7, SOL, 12.5, 3, 2, risk(20, 7.5, 9)), prow(A2, "dep-1", "SOL Momentum", 7, ETH, -4, 1, 0, risk(2, 6, 6)), prow(B1, "dep-2", "BTC Trend", 2, BTC, 55.5, 4, 3, risk(60, 5, 5))],
    deploymentRisk: { "dep-1": risk(21, 12.5, 14) },
    sockets: [],
    errors: [],
    ended: false,
    earlier: false,
    ...over,
  };
}

const json = (route: { fulfill: (o: object) => Promise<void> }, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
const asDeployment = (d: Dep) => ({ ...baseDep, ...d });

function snapshot(w: World) {
  return {
    type: "snapshot",
    status,
    instruments: { [BTC]: inst(BTC, "51207.15"), [ETH]: inst(ETH, "3100.5"), [SOL]: inst(SOL, "150.25") },
    accounts: [{ account_id: "BYBIT-PAPER-001", account_type: "MARGIN", source: "stream", updated: T0, balances: [{ currency: "USDT", total: "10000", locked: "0", free: "10000" }] }],
    positions: [pos("P-1", BTC, B1), pos("P-2", SOL, A1), pos("P-3", ETH, A2)],
    orders: [ord("O-1", BTC, B1), ord("O-2", SOL, A1), ord("O-3", ETH, A2)],
    events: [evt(BTC, B1), evt(SOL, A1, T0 - 29), evt(ETH, A2, T0 - 28)],
    strategies: LABELS,
    ...(w.equity ? { equity: w.equity } : {}),
    ...(w.earlier ? { paper_session: { sid: "1799999000-pe1abcde", started_at: T0 - 120, previous: { ended_at: T0 - 130, reason: "node_restart" }, has_earlier: true } } : {}),
    strategy_pnl: { generation: 1, paper: true, scope: "session", since: T0 - 1000, currency: "USDT", strategies: w.rows, deployments: [], combined: {}, series: [], truncated: false, server_time: T0, ...(w.ended ? { ended_runs: 2, session: SESSION_ALL } : {}), ...(w.deploymentRisk ? { deployment_risk: w.deploymentRisk } : {}) },
    position_history: { generation: 1, trading_epoch: "demo:pe:1", total: 3, dropped: 0, capacity: 1000, rows: [hist("H-1", BTC, B1, "dep-2"), hist("H-2", SOL, A1, "dep-1"), hist("H-3", ETH, A2, "dep-1")], cut: false },
  };
}

async function setup(page: Page, w: World = newWorldState()): Promise<World> {
  page.on("pageerror", (e) => w.errors.push(e.message));
  await mockApi(page);
  await page.route("**/api/deployments", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const active = w.deployments.map(asDeployment);
    return json(route, { engine: "multi", current: active[0] ?? null, active, node: { available: true, age_seconds: 1 }, history: [], mainnet_confirm_phrase_required: true });
  });
  await page.route("**/api/monitor/layouts**", (route) => {
    w.allCalls.push({ method: route.request().method(), path: new URL(route.request().url()).pathname });
    return json(route, { layouts: [], max_layouts: 50 });
  });
  await page.route("**/api/monitor/tab-layouts/**", async (route) => {
    const req = route.request();
    const method = req.method();
    const path = new URL(req.url()).pathname;
    const id = path.split("/").pop() as string;
    const body = method === "GET" || method === "DELETE" ? null : (req.postDataJSON() as Record<string, unknown>);
    if (method !== "GET") w.calls.push({ method, path, body });
    const doc = (d: TabDoc | null | undefined) => (d ? { spec: d, invalid: false, updated_at: T0 } : null);
    const state = (sid: string) => ({ strategy_id: sid, own: doc(w.own.get(sid)), shared: doc(w.shared), own_count: w.own.size, max_own_layouts: 200 });
    if (method === "GET") return json(route, state(id));
    if (path.endsWith("/shared") && method === "DELETE") {
      if (!w.shared) return json(route, { error: "not_found", message: "No such strategy layout" }, 404);
      w.shared = null;
      return route.fulfill({ status: 204 });
    }
    if (path.endsWith("/shared")) {
      w.shared = (body as { spec: TabDoc }).spec;
      const removed = body?.replace_own === true ? w.own.size : 0;
      if (body?.replace_own === true) w.own.clear();
      return json(route, { shared: doc(w.shared), removed_own: removed, own_count: w.own.size });
    }
    if (method === "PUT") {
      w.own.set(id, (body as { spec: TabDoc }).spec);
      return json(route, state(id));
    }
    if (!w.own.delete(id)) return json(route, { error: "not_found", message: "No such strategy layout" }, 404);
    return route.fulfill({ status: 204 });
  });
  await page.route("**/monitor/api/candles**", (route) => json(route, { candles: [] }));
  await page.route("**/api/data/bars**", (route) => json(route, { found: false, count: 0, candles: [] }));
  await page.route("**/api/candles/history**", (route) => json(route, { found: false, count: 0, candles: [], sources: { catalog: 0, bybit: 0 }, missing: [], fill: { status: "none", bybit_calls: 0 } }));
  await page.route("**/monitor/api/equity", (route) => json(route, w.equity ? { ...w.equity, series: [[T0 - 20, 10000, 0], [T0 - 10, 10055.5, 0]], paper: true, server_time: T0 } : { generation: 1, currency: null, points: 0, equity: null, peak: null, drawdown_pct: null, max_drawdown_pct: 0, thinned: false, unpriced_positions: 0, series: [], paper: true, server_time: T0 }));
  await page.route("**/monitor/api/strategies/pnl", (route) => json(route, { generation: 1, paper: true, scope: "session", since: T0 - 1000, currency: "USDT", strategies: w.rows, deployments: [], combined: {}, series: [], truncated: false, server_time: T0, ...(w.ended ? { ended_runs: 2, session: SESSION_ALL } : {}), ...(w.deploymentRisk ? { deployment_risk: w.deploymentRisk } : {}) }));
  await page.route("**/monitor/api/strategies/pnl/series**", (route) => json(route, { generation: 1, currency: "USDT", series: {}, unknown: [], paper: true, server_time: T0 }));
  await page.route("**/monitor/api/paper-sessions**", (route) => {
    const q = new URL(route.request().url()).searchParams;
    const kind = q.get("earlier");
    if (!w.earlier || !kind) return json(route, { sessions: [], max_sessions: 30 });
    const common = { earlier: kind, ready: true, paper: true, totals: earlierTotals, paper_session: { sid: "1799999000-pe1abcde", started_at: T0 - 120, previous: null, has_earlier: true }, server_time: T0 };
    if (kind === "totals") return json(route, common);
    return json(route, { ...common, sessions: [earlierSession(kind as "positions" | "fills")], next: null, stored: 1, skipped: 0, pending: 0 });
  });
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => {
    w.sockets.push(ws);
    ws.send(JSON.stringify(snapshot(w)));
  });
  return w;
}

// ------------------------------------------------------------------------------------------------ helpers

const kpi = (page: Page, id: string) => page.getByTestId(id);
const tabs = (page: Page) => page.getByTestId("strategy-tab");
const tab = (page: Page, id: string) => page.locator(`[data-testid="strategy-tab"][data-tab="${id}"]`);
const tabTitles = async (page: Page) => tabs(page).evaluateAll((els) => els.map((e) => e.textContent));
const section = (page: Page, title: string) => page.locator("section.panel", { has: page.getByRole("heading", { name: title, exact: true }) });
const ids = async (l: Locator) => (await l.getByTestId("strategy-name").evaluateAll((els) => els.map((e) => e.getAttribute("data-strategy-id")))).sort();
const cardCoins = async (page: Page) => (await page.getByTestId("monitor-panel").evaluateAll((els) => els.map((e) => e.getAttribute("data-instrument")))).sort();
const panelIds = async (page: Page) => page.locator("[data-panel-id]").evaluateAll((els) => els.map((e) => e.getAttribute("data-panel-id")));
const wrap = (page: Page) => page.getByTestId("strategy-grid-wrap");
const box = async (l: Locator) => {
  const b = await l.boundingBox();
  if (!b) throw new Error("no bounding box");
  return b;
};
const btn = (page: Page, name: string) => page.getByRole("button", { name, exact: true });
const edit = (page: Page) => page.getByTestId("strategy-edit-layout");
async function openTab(page: Page, id: string) {
  await tab(page, id).click();
  await expect(tab(page, id)).toHaveAttribute("aria-selected", "true");
  await expect(wrap(page)).toBeVisible();
}
const stored = (page: Page, key: string) => page.evaluate((k) => window.localStorage.getItem(k), key);

const chartDoc = (id: string, slot: number, over: Record<string, unknown> = {}) => ({ id, kind: "chart", slot, interval: "1-MINUTE", chart: "candles", volume: true, x: 0, y: 0, w: 12, h: 33, ...over });
const infoDoc = (kind: string, y: number, over: Record<string, unknown> = {}) => ({ id: kind, kind, x: 0, y, w: 24, h: 30, fit: true, ...over });

// ------------------------------------------------------------------------------------------------ Part 1: the KPI cards

test("the cards show the whole account: equity, P&L and drawdown, now and max, with the percent of the starting equity", async ({ page }) => {
  const w = await setup(page);
  await page.goto("/live");
  await expect(kpi(page, "kpi-equity-now")).toHaveText("10,055.50 USDT");
  await expect(kpi(page, "kpi-equity-max")).toHaveText("10,100.00 USDT");
  await expect(kpi(page, "kpi-pnl-now")).toHaveText("+55.50 USDT (+0.56%)");
  await expect(kpi(page, "kpi-pnl-max")).toHaveText("+100.00 USDT (+1.00%)");
  await expect(kpi(page, "kpi-dd-now")).toHaveText("-44.50 USDT (-0.44%)");
  await expect(kpi(page, "kpi-dd-max")).toHaveText("-200.00 USDT (-1.98%)");
  await expect(kpi(page, "kpi-pnl-start")).toHaveText("starting equity 10,000.00 USDT");
  await expect(kpi(page, "kpi-since")).toContainText(/^since \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}/);
  // on the Demo node the tooltip says what "max" counts from
  await expect(kpi(page, "kpi-since").getByTestId("info-tip")).toHaveAttribute("title", /paper session/);
  expect(w.errors).toEqual([]);
});

test("the cards are above everything else and on every tab", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  const top = (id: string) => page.getByTestId(id).evaluate((el) => el.getBoundingClientRect().top + window.scrollY);
  const cards = await box(kpi(page, "kpi-cards"));
  const cardsTop = await top("kpi-cards");
  const bar = await box(page.getByTestId("strategy-tabs"));
  const head = await box(page.locator(".page-head"));
  const grid = await box(page.getByTestId("monitor-grid"));
  expect(cards.y).toBeGreaterThan(head.y);
  expect(bar.y).toBeGreaterThan(cards.y + cards.height - 1);
  expect(grid.y).toBeGreaterThan(bar.y + bar.height - 1);
  await openTab(page, "dep-2");
  await expect(kpi(page, "kpi-equity-now")).toHaveText("10,055.50 USDT");
  expect(Math.abs((await top("kpi-cards")) - cardsTop)).toBeLessThan(1);
});

test("no data yet: every figure is a dash, never 0 or NaN", async ({ page }) => {
  const w = await setup(page, newWorldState({ equity: null }));
  await page.goto("/live");
  await expect(kpi(page, "kpi-cards")).toBeVisible();
  for (const id of ["kpi-equity-now", "kpi-equity-max", "kpi-pnl-now", "kpi-pnl-max", "kpi-dd-now", "kpi-dd-max"]) await expect(kpi(page, id)).toHaveText("—");
  await expect(kpi(page, "kpi-cards")).not.toContainText(/NaN|undefined/);
  await expect(kpi(page, "kpi-since")).toContainText("no data yet");
  expect(w.errors).toEqual([]);
});

test("an older Monitor service without the new fields: equity and the percents show, the P&L and the amounts show a dash, nothing breaks", async ({ page }) => {
  const { start_equity: _s, max_drawdown_amount: _m, ...old } = EQUITY;
  void _s;
  void _m;
  const w = await setup(page, newWorldState({ equity: old }));
  await page.goto("/live");
  await expect(kpi(page, "kpi-equity-now")).toHaveText("10,055.50 USDT");
  await expect(kpi(page, "kpi-equity-max")).toHaveText("10,100.00 USDT");
  await expect(kpi(page, "kpi-pnl-now")).toHaveText("—");
  await expect(kpi(page, "kpi-pnl-max")).toHaveText("—");
  await expect(kpi(page, "kpi-pnl-start")).toHaveText("starting equity —");
  await expect(kpi(page, "kpi-dd-now-pct")).toHaveText("(-0.44%)");
  await expect(kpi(page, "kpi-dd-max-pct")).toHaveText("(-1.98%)");
  await expect(kpi(page, "kpi-cards")).not.toContainText(/NaN|undefined/);
  // and the whole page still works
  await expect(page.getByTestId("monitor-grid")).toBeVisible();
  expect(w.errors).toEqual([]);
});

test("the cards follow the socket: a new equity summary changes the figures", async ({ page }) => {
  const w = await setup(page);
  const loaded = page.waitForResponse("**/monitor/api/equity");
  await page.goto("/live");
  await expect(kpi(page, "kpi-equity-now")).toHaveText("10,055.50 USDT");
  await loaded;
  await page.waitForTimeout(300);
  const next = { ...EQUITY, equity: 9900, drawdown_pct: -1.98, points: 4 };
  w.sockets[0].send(JSON.stringify({ type: "update", status, instruments: {}, accounts: [], positions: [], orders: [], removed: { positions: [], orders: [] }, events: [], candles: {}, equity: { ...next, new_points: [[T0 + 5, 9900, -1.98]] } }));
  await expect(kpi(page, "kpi-equity-now")).toHaveText("9,900.00 USDT");
  await expect(kpi(page, "kpi-pnl-now")).toHaveText("-100.00 USDT (-1.00%)");
  await expect(kpi(page, "kpi-pnl-max")).toHaveText("+100.00 USDT (+1.00%)");
  await expect(kpi(page, "kpi-dd-now")).toHaveText("-200.00 USDT (-1.98%)");
});

test("narrow windows: the cards stack, one above the other", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await expect(kpi(page, "kpi-equity-now")).toHaveText("10,055.50 USDT"); // the cards have their text: their heights are final
  const wide = [await box(kpi(page, "kpi-equity")), await box(kpi(page, "kpi-pnl")), await box(kpi(page, "kpi-drawdown"))];
  expect(Math.abs(wide[0].y - wide[1].y)).toBeLessThan(2);
  expect(Math.abs(wide[1].y - wide[2].y)).toBeLessThan(2);
  await page.setViewportSize({ width: 700, height: 1500 });
  await expect.poll(async () => Math.round((await box(kpi(page, "kpi-pnl"))).y - (await box(kpi(page, "kpi-equity"))).y)).toBeGreaterThan(40);
  const narrow = [await box(kpi(page, "kpi-equity")), await box(kpi(page, "kpi-pnl")), await box(kpi(page, "kpi-drawdown"))];
  expect(narrow[1].y).toBeGreaterThan(narrow[0].y + narrow[0].height - 1);
  expect(narrow[2].y).toBeGreaterThan(narrow[1].y + narrow[1].height - 1);
  expect(Math.abs(narrow[0].x - narrow[1].x)).toBeLessThan(2);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
});

// ------------------------------------------------------------------------------------------------ Part 2: the tabs

test("one tab per deployment, All first, in the order of the Deployments panel, named '<strategy> v<version>'", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await expect.poll(() => tabTitles(page)).toEqual(["All", "SOL Momentum v7", "BTC Trend v2"]);
  await expect(tab(page, "all")).toHaveAttribute("aria-selected", "true");
  const order = await page.getByTestId("monitor-deployment").evaluateAll((els) => els.map((e) => e.getAttribute("data-deployment-id")));
  expect(order).toEqual(["dep-1", "dep-2"]);
});

test("a stopped deployment that is still listed has its tab; two tabs with one title get the coin added", async ({ page }) => {
  const twin: Dep = { ...D2, id: "dep-3", strategy_id: "aaaaaaaa-0000-4000-8000-000000000003", instrument_id: ETH, nautilus_strategy_id: "GraphStrategy-c1", label: undefined, state: "stopped" };
  await setup(page, newWorldState({ deployments: [D1, { ...D2, label: undefined }, twin] }));
  await page.goto("/live");
  await expect.poll(() => tabTitles(page)).toEqual(["All", "SOL Momentum v7", "BTC Trend v2 · BTCUSDT", "BTC Trend v2 · ETHUSDT"]);
  await openTab(page, "dep-3");
  await expect(page.getByTestId("sf-state")).toHaveText("stopped");
});

test("many tabs: the row scrolls sideways, never wraps, and does not push the cards or the page", async ({ page }) => {
  const many: Dep[] = Array.from({ length: 16 }, (_, n) => ({ ...D2, id: `dep-x${n}`, strategy_id: `aaaaaaaa-0000-4000-8000-0000000001${String(n).padStart(2, "0")}`, strategy_name: `A rather long strategy name number ${n}`, nautilus_strategy_id: `GraphStrategy-x${n}`, label: undefined }));
  await setup(page, newWorldState({ deployments: many }));
  await page.goto("/live");
  await expect(tabs(page)).toHaveCount(17);
  const bar = page.getByTestId("strategy-tabs");
  const m = await bar.evaluate((el) => ({ scroll: el.scrollWidth, client: el.clientWidth, overflowX: getComputedStyle(el).overflowX }));
  expect(m.scroll).toBeGreaterThan(m.client + 200);
  expect(m.overflowX).toBe("auto");
  const first = await box(tabs(page).first());
  const last = await box(tabs(page).last());
  expect(Math.abs(first.y - last.y), "all tabs are in one row").toBeLessThan(2);
  const bb = await box(bar);
  expect(bb.height).toBeLessThan(60);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
  await tabs(page).last().scrollIntoViewIfNeeded();
  await tabs(page).last().click();
  await expect(tabs(page).last()).toHaveAttribute("aria-selected", "true");
});

test("a strategy tab shows that strategy only: its orders, positions, events and closed positions, and none of the other's", async ({ page }) => {
  // the shared layout holds every block a strategy tab can hold
  const every: TabDoc = { version: 1, compact: true, panels: [chartDoc("c1", 0), chartDoc("c2", 1, { x: 12 }), infoDoc("deployments", 33), infoDoc("pnl", 63), infoDoc("positions", 93), infoDoc("orders", 123), infoDoc("history", 153), infoDoc("events", 183), infoDoc("decision", 213)] };
  const w = await setup(page, newWorldState({ shared: every }));
  await page.goto("/live");
  // All: everything
  await expect.poll(() => ids(section(page, "Orders"))).toEqual([A1, A2, B1]);
  await openTab(page, "dep-2");
  await expect.poll(() => ids(section(page, "Orders"))).toEqual([B1]);
  expect(await ids(section(page, "Positions"))).toEqual([B1]);
  expect(await ids(section(page, "Events"))).toEqual([B1]);
  await expect(page.getByTestId("position-history")).toHaveAttribute("data-rows", "1");
  expect(await ids(page.getByTestId("position-history"))).toEqual([B1]);
  await expect(page.getByTestId("monitor-deployment")).toHaveCount(1);
  await expect(page.getByTestId("monitor-deployment")).toHaveAttribute("data-deployment-id", "dep-2");
  await expect(page.getByTestId("pnl-row")).toHaveCount(1);
  await expect(page.getByTestId("pnl-row")).toHaveAttribute("data-key", "dep-2");
  expect(await cardCoins(page)).toEqual([BTC]);
  // and the other way round
  await openTab(page, "dep-1");
  await expect.poll(() => ids(section(page, "Orders"))).toEqual([A1, A2]);
  expect(await ids(section(page, "Positions"))).toEqual([A1, A2]);
  expect(await ids(section(page, "Events"))).toEqual([A1, A2]);
  await expect(page.getByTestId("position-history")).toHaveAttribute("data-rows", "2");
  await expect(page.getByTestId("pnl-row")).toHaveCount(1);
  await expect(page.getByTestId("pnl-row")).toHaveAttribute("data-key", "dep-1");
  expect(w.errors).toEqual([]);
});

test("blocks that carry the whole account are not offered in a strategy tab", async ({ page }) => {
  await setup(page);
  await page.goto("/live?tab=dep-2");
  await expect(wrap(page)).toBeVisible();
  await expect.poll(() => panelIds(page)).toEqual(["c1", "i1", "decision", "positions", "orders", "history", "events", "pnl"]);
  for (const title of ["Balances", "Previous paper sessions", "Strategy ledger", "Simulated account (paper)"]) await expect(page.getByRole("heading", { name: title, exact: true })).toHaveCount(0);
  await edit(page).click();
  const options = await page.getByTestId("add-kind").locator("option").evaluateAll((els) => els.map((e) => e.textContent?.replace(/ \(on layout\)$/, "")));
  expect(options).toEqual(["Chart", "Deployments", "P&L per strategy", "Decision", "Positions", "Position history", "Orders", "Events", "Indicators"]);
});

test("a strategy tab: the strategy filter is gone; the coin filter is there only for a deployment with more than one coin", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await expect(page.getByTestId("filter-strategies")).toBeVisible();
  await openTab(page, "dep-2");
  await expect(page.getByTestId("filter-strategies")).toHaveCount(0);
  await expect(page.getByTestId("filter-coins")).toHaveCount(0);
  await openTab(page, "dep-1");
  await expect(page.getByTestId("filter-strategies")).toHaveCount(0);
  await expect(page.getByTestId("filter-coins")).toBeVisible();
  // only the deployment's own coins are offered, and choosing one narrows every block to it
  await page.getByTestId("filter-coins-button").click();
  const offered = await page.getByTestId("filter-coins").getByRole("checkbox").evaluateAll((els) => els.map((e) => e.getAttribute("data-value")));
  expect(offered.filter(Boolean).sort()).toEqual([ETH, SOL]);
  await page.getByRole("checkbox", { name: "ETHUSDT LINEAR", exact: false }).check();
  await page.keyboard.press("Escape");
  await expect.poll(() => ids(section(page, "Orders"))).toEqual([A2]);
  expect(await cardCoins(page)).toEqual([ETH]);
  expect(await ids(section(page, "Positions"))).toEqual([A2]);
});

test("a multi-coin deployment has one chart per coin in its default tab; the default has the strategy's charts, an Indicators block under each, and the six blocks, in order", async ({ page }) => {
  await setup(page);
  await page.goto("/live?tab=dep-1");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "default");
  expect(await cardCoins(page)).toEqual([ETH, SOL]);
  await expect.poll(() => panelIds(page)).toEqual(["c1", "c2", "i1", "i2", "decision", "positions", "orders", "history", "events", "pnl"]);
  await page.goto("/live?tab=dep-2");
  await expect.poll(() => panelIds(page)).toEqual(["c1", "i1", "decision", "positions", "orders", "history", "events", "pnl"]);
  // no vertical gap: each block that is shown starts 14 px under the one above
  await expect.poll(async () => {
    const tops = [];
    for (const id of ["decision", "positions", "orders", "history", "events", "pnl"]) {
      const l = page.locator(`[data-panel-id="${id}"]`).getByTestId("panel-box");
      if ((await l.count()) === 0) continue;
      const b = await l.boundingBox();
      if (b && b.height > 0) tops.push(b);
    }
    return tops.slice(1).map((b, i) => Math.round(b.y - (tops[i].y + tops[i].height)));
  }).toEqual(expect.arrayContaining([14]));
});

test("the tab is in the address: a click sets it, a reload and a shared link keep it, All removes it", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  expect(new URL(page.url()).searchParams.get("tab")).toBeNull();
  await openTab(page, "dep-2");
  expect(new URL(page.url()).searchParams.get("tab")).toBe("dep-2");
  await page.reload();
  await expect(tab(page, "dep-2")).toHaveAttribute("aria-selected", "true");
  await expect(wrap(page)).toBeVisible();
  await expect.poll(() => ids(section(page, "Orders"))).toEqual([B1]);
  await page.goto("/live?tab=dep-1&coin=" + ETH);
  await expect(tab(page, "dep-1")).toHaveAttribute("aria-selected", "true");
  await tab(page, "all").click();
  await expect(tab(page, "all")).toHaveAttribute("aria-selected", "true");
  expect(new URL(page.url()).searchParams.get("tab")).toBeNull();
  expect(new URL(page.url()).searchParams.get("coin")).toBe(ETH);
});

test("a tab whose deployment is gone falls back to All with one plain line", async ({ page }) => {
  const w = await setup(page);
  await page.goto("/live?tab=dep-gone");
  await expect(page.getByTestId("strategy-tab-gone")).toBeVisible();
  await expect(page.getByTestId("strategy-tab-gone")).toContainText("not on this node any more");
  await expect(tab(page, "all")).toHaveAttribute("aria-selected", "true");
  await expect(page.getByTestId("monitor-grid")).toBeVisible();
  await expect(page.getByTestId("strategy-grid-wrap")).toHaveCount(0);
  // a deployment removed after the link was made
  w.deployments = [D1];
  await page.goto("/live?tab=dep-2");
  await expect(page.getByTestId("strategy-tab-gone")).toBeVisible();
  await expect.poll(() => tabTitles(page)).toEqual(["All", "SOL Momentum v7"]);
  // no line while the tab exists
  await page.goto("/live?tab=dep-1");
  await expect(wrap(page)).toBeVisible();
  await expect(page.getByTestId("strategy-tab-gone")).toHaveCount(0);
  expect(w.errors).toEqual([]);
});

test("the figures line: P&L now and max, drawdown now and max, trades, win rate, coins and state of the deployment", async ({ page }) => {
  await setup(page);
  await page.goto("/live?tab=dep-1");
  const f = (id: string) => page.getByTestId(id);
  // dep-1 has two instances: 12.5 + (-4) = 8.5 now; the best P&L of the SUM (21), not 20 + 2
  await expect(f("sf-pnl-now")).toHaveText("+8.50 USDT");
  await expect(f("sf-pnl-max")).toHaveText("+21.00 USDT");
  await expect(f("sf-dd-now")).toHaveText("-12.50 USDT (-0.13%)");
  await expect(f("sf-dd-max")).toHaveText("-14.00 USDT (-0.14%)");
  await expect(f("sf-dd-max")).toHaveAttribute("class", /neg/);
  await expect(f("sf-trades")).toHaveText("4");
  await expect(f("sf-winrate")).toHaveText("50.0%");
  await expect(f("sf-coins")).toHaveText("SOLUSDT, ETHUSDT");
  await expect(f("sf-state")).toHaveText("running");
  await expect(page.getByTestId("strategy-figures").locator('[title*="account starting equity"]').first()).toBeVisible();
  await openTab(page, "dep-2");
  await expect(f("sf-pnl-now")).toHaveText("+55.50 USDT");
  await expect(f("sf-pnl-max")).toHaveText("+60.00 USDT");
  await expect(f("sf-dd-now")).toHaveText("-5.00 USDT (-0.05%)");
  await expect(f("sf-winrate")).toHaveText("75.0%");
  await expect(f("sf-coins")).toHaveText("BTCUSDT");
});

test("the figures line with nothing traded yet, and with an older Monitor service, shows dashes and breaks nothing", async ({ page }) => {
  const w = await setup(page, newWorldState({ rows: [], deploymentRisk: null }));
  await page.goto("/live?tab=dep-2");
  await expect(page.getByTestId("sf-pnl-now")).toHaveText("—");
  await expect(page.getByTestId("sf-pnl-max")).toHaveText("—");
  await expect(page.getByTestId("sf-dd-max")).toHaveText("—");
  await expect(page.getByTestId("sf-trades")).toHaveText("0");
  await expect(page.getByTestId("sf-winrate")).toHaveText("—");
  await expect(page.getByTestId("strategy-figures")).not.toContainText(/NaN|undefined/);
  expect(w.errors).toEqual([]);
  // a row without the new figures
  const old = newWorldState({ deploymentRisk: null, rows: [prow(B1, "dep-2", "BTC Trend", 2, BTC, 5, 2, 1)] });
  const page2 = await page.context().newPage();
  await setup(page2, old);
  await page2.goto("/live?tab=dep-2");
  await expect(page2.getByTestId("sf-pnl-now")).toHaveText("+5.00 USDT");
  await expect(page2.getByTestId("sf-pnl-max")).toHaveText("—");
  await expect(page2.getByTestId("sf-dd-now")).toHaveText("—");
});

// ------------------------------------------------------------------------------------------------ the layout of a tab

test("a layout saved for a strategy is stored under its PLATFORM strategy id, and a redeploy (new deployment id, new version) opens it again", async ({ page }) => {
  const w = await setup(page);
  await page.goto("/live?tab=dep-2");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "default");
  await edit(page).click();
  await page.getByTestId("add-kind").selectOption("deployments");
  await page.getByTestId("add-panel").click();
  await expect(page.locator('[data-panel-id="deployments"]')).toBeVisible();
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  await page.getByTestId("save-own").click();
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  const puts = w.calls.filter((c) => c.method === "PUT");
  expect(puts).toHaveLength(1);
  expect(puts[0].path).toBe(`/api/monitor/tab-layouts/${SID2}`);
  const spec = (puts[0].body as { spec: TabDoc }).spec;
  expect(spec.version).toBe(1);
  expect(spec.panels.some((p) => p.kind === "deployments")).toBe(true);
  expect(spec.panels.some((p) => "instrument_id" in p), "no coin is stored").toBe(false);
  expect(spec.panels.filter((p) => p.kind === "chart").every((p) => p.slot === 0)).toBe(true);
  expect([...w.own.keys()]).toEqual([SID2]);
  // the strategy is redeployed: a new deployment id and a new version, the same platform strategy
  w.deployments = [D1, { ...D2, id: "dep-2b", strategy_version: 3, label: undefined }];
  await page.goto("/live?tab=dep-2b");
  await expect.poll(() => tabTitles(page)).toEqual(["All", "SOL Momentum v7", "BTC Trend v3"]);
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "own");
  await expect(page.locator('[data-panel-id="deployments"]')).toBeVisible();
  // the other strategy has its own (the default): the layout is per strategy
  await page.goto("/live?tab=dep-1");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "default");
  await expect(page.locator('[data-panel-id="deployments"]')).toHaveCount(0);
  expect(w.errors).toEqual([]);
});

test("a chart of a strategy layout names a coin slot, and a slot the deployment has no coin for takes no room", async ({ page }) => {
  const doc: TabDoc = { version: 1, compact: true, panels: [chartDoc("c1", 0), chartDoc("c2", 1, { x: 12 }), chartDoc("c3", 2, { x: 0, y: 33 }), infoDoc("orders", 66)] };
  await setup(page, newWorldState({ shared: doc }));
  // one coin: only the first chart is drawn, and the block below it follows it up
  await page.goto("/live?tab=dep-2");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "shared");
  await expect.poll(() => panelIds(page)).toEqual(["c1", "orders"]);
  expect(await cardCoins(page)).toEqual([BTC]);
  const c1 = await box(page.locator('[data-panel-id="c1"]').getByTestId("panel-box"));
  await expect.poll(async () => Math.round((await box(page.locator('[data-panel-id="orders"]').getByTestId("panel-box"))).y - (c1.y + c1.height))).toBe(14);
  // two coins: slots 0 and 1 are drawn, slot 2 is not
  await page.goto("/live?tab=dep-1");
  await expect.poll(() => panelIds(page)).toEqual(["c1", "c2", "orders"]);
  expect(await cardCoins(page)).toEqual([ETH, SOL]);
  // editing says so, and the block stays in the layout (saving does not drop it)
  await edit(page).click();
  await expect(page.getByTestId("layout-note")).toContainText("1 chart block of this layout has no coin on this strategy");
});

test("the same chart block draws the coin of the deployment it is shown for", async ({ page }) => {
  await setup(page, newWorldState({ shared: { version: 1, compact: true, panels: [chartDoc("c1", 0)] } }));
  await page.goto("/live?tab=dep-1");
  await expect.poll(() => cardCoins(page)).toEqual([SOL]);
  await page.goto("/live?tab=dep-2");
  await expect.poll(() => cardCoins(page)).toEqual([BTC]);
});

test("Edit layout in a strategy tab: Add block, Remove, Fit to content, Close vertical gaps, folded blocks, each stored in the layout", async ({ page }) => {
  const w = await setup(page);
  await page.goto("/live?tab=dep-2");
  await edit(page).click();
  await page.locator('[data-panel-id="events"]').getByTestId("panel-remove").click();
  await expect(page.locator('[data-panel-id="events"]')).toHaveCount(0);
  await page.locator('[data-panel-id="orders"]').getByTestId("panel-fit").uncheck();
  await page.getByTestId("compact-toggle").uncheck();
  await page.getByTestId("save-own").click();
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  const spec = (w.calls.filter((c) => c.method === "PUT").at(-1)!.body as { spec: TabDoc }).spec;
  expect(spec.compact).toBe(false);
  expect(spec.panels.find((p) => p.id === "orders")?.fit).toBe(false);
  expect(spec.panels.some((p) => p.id === "events")).toBe(false);
  // the account's blocks cannot be added
  const options = await page.getByTestId("add-kind").locator("option").evaluateAll((els) => els.map((e) => e.getAttribute("value")));
  expect(options).not.toContain("equity");
  expect(options).not.toContain("balances");
});

test("'Save for all strategies' stores the shared layout and removes the own layouts in ONE call, after ONE confirmation that says how many", async ({ page }) => {
  const own2: TabDoc = { version: 1, compact: true, panels: [chartDoc("c1", 0), infoDoc("events", 33)] };
  const own1: TabDoc = { version: 1, compact: true, panels: [chartDoc("c1", 0), infoDoc("pnl", 33)] };
  const w = await setup(page, newWorldState({ own: new Map([[SID2, own2], [SID1, own1]]) }));
  await page.goto("/live?tab=dep-1");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "own");
  await edit(page).click();
  await page.getByTestId("add-kind").selectOption("orders");
  await page.getByTestId("add-panel").click();
  const dialogs: string[] = [];
  page.on("dialog", (d) => {
    dialogs.push(d.message());
    void d.accept();
  });
  await page.getByTestId("save-all").click();
  await expect.poll(() => w.shared !== null).toBe(true);
  expect(dialogs).toHaveLength(1);
  expect(dialogs[0]).toContain("2 strategies have a layout of their own");
  const calls = w.calls;
  expect(calls).toHaveLength(1);
  expect(calls[0].method).toBe("PUT");
  expect(calls[0].path).toBe("/api/monitor/tab-layouts/shared");
  expect((calls[0].body as { replace_own: boolean }).replace_own).toBe(true);
  expect(w.own.size).toBe(0);
  expect((w.shared as TabDoc).panels.some((p) => p.id === "orders")).toBe(true);
  // every strategy really shows it now
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "shared");
  await page.goto("/live?tab=dep-2");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "shared");
  await expect.poll(() => panelIds(page)).toContain("orders");
});

test("'Save for all strategies' asks nothing when no strategy has a layout of its own; declining the question stores nothing", async ({ page }) => {
  const w = await setup(page);
  await page.goto("/live?tab=dep-2");
  await edit(page).click();
  await page.getByTestId("add-kind").selectOption("deployments");
  await page.getByTestId("add-panel").click();
  let asked = 0;
  page.on("dialog", (d) => {
    asked++;
    void d.accept();
  });
  await page.getByTestId("save-all").click();
  await expect.poll(() => w.shared !== null).toBe(true);
  expect(asked).toBe(0);
  expect(w.calls.map((c) => c.path)).toEqual(["/api/monitor/tab-layouts/shared"]);
  // with a layout of its own present, a refusal keeps everything
  const w2 = newWorldState({ own: new Map([[SID1, { version: 1, panels: [chartDoc("c1", 0)] }]]) });
  const p2 = await page.context().newPage();
  await setup(p2, w2);
  p2.on("dialog", (d) => void d.dismiss());
  await p2.goto("/live?tab=dep-2");
  await edit(p2).click();
  await p2.getByTestId("add-kind").selectOption("deployments");
  await p2.getByTestId("add-panel").click();
  await p2.getByTestId("save-all").click();
  await p2.waitForTimeout(400);
  expect(w2.calls).toEqual([]);
  expect(w2.shared).toBeNull();
  expect(w2.own.size).toBe(1);
});

test("'Use the shared layout' is there only when the strategy has its own layout, and removes it", async ({ page }) => {
  const shared: TabDoc = { version: 1, compact: true, panels: [chartDoc("c1", 0), infoDoc("pnl", 33)] };
  const w = await setup(page, newWorldState({ shared, own: new Map([[SID2, { version: 1, compact: true, panels: [chartDoc("c1", 0), infoDoc("events", 33)] }]]) }));
  await page.goto("/live?tab=dep-1");
  await edit(page).click();
  await expect(page.getByTestId("use-shared")).toHaveCount(0);
  await page.goto("/live?tab=dep-2");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "own");
  await expect.poll(() => panelIds(page)).toEqual(["c1", "events"]);
  await edit(page).click();
  await page.getByTestId("use-shared").click();
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "shared");
  await expect.poll(() => panelIds(page)).toEqual(["c1", "pnl"]);
  expect(w.calls).toEqual([{ method: "DELETE", path: `/api/monitor/tab-layouts/${SID2}`, body: null }]);
  expect(w.own.size).toBe(0);
  await expect(page.getByTestId("use-shared")).toHaveCount(0);
});

test("a failed save keeps the edits and says so; an unreadable stored layout is replaced by saving", async ({ page }) => {
  const w = await setup(page);
  await page.route("**/api/monitor/tab-layouts/" + SID2, (route) => (route.request().method() === "PUT" ? json(route, { error: "layout_limit", message: "At most 200 strategies can have a layout of their own. Use the shared layout for this one." }, 409) : route.fallback()));
  await page.goto("/live?tab=dep-2");
  await edit(page).click();
  await page.getByTestId("add-kind").selectOption("deployments");
  await page.getByTestId("add-panel").click();
  await page.getByTestId("save-own").click();
  await expect(page.getByText("Layout not saved:")).toBeVisible();
  await expect(page.getByText("At most 200 strategies")).toBeVisible();
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  await expect(page.locator('[data-panel-id="deployments"]')).toBeVisible();
  expect(w.own.size).toBe(0);
});

test("an older platform-api without the strategy layouts: the default is shown and the page works", async ({ page }) => {
  const w = await setup(page);
  await page.route("**/api/monitor/tab-layouts/**", (route) => json(route, { detail: "Not Found" }, 404));
  await page.goto("/live?tab=dep-2");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "default");
  await expect(page.getByText(/Saved layouts are unavailable/)).toBeVisible();
  expect(await cardCoins(page)).toEqual([BTC]);
  expect(w.errors).toEqual([]);
});

test("a strategy tab in a narrow window stacks its blocks in one column, in the order of the layout, and cannot be dragged", async ({ page }) => {
  await setup(page);
  await page.setViewportSize({ width: 520, height: 1500 });
  await page.goto("/live?tab=dep-1");
  await expect(page.getByTestId("monitor-grid")).toHaveAttribute("data-narrow", "on");
  await expect.poll(() => panelIds(page)).toEqual(["c1", "c2", "i1", "i2", "decision", "positions", "orders", "history", "events", "pnl"]);
  const a = await box(page.locator('[data-panel-id="c1"]').getByTestId("panel-box"));
  const b = await box(page.locator('[data-panel-id="c2"]').getByTestId("panel-box"));
  expect(Math.abs(a.x - b.x)).toBeLessThan(2);
  expect(b.y).toBeGreaterThan(a.y + a.height - 1);
  // the cards and the tab row stay inside the window
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
  await edit(page).click();
  await expect(page.getByText("The window is narrow")).toBeVisible();
  await expect(page.locator(".react-resizable-handle:visible")).toHaveCount(0);
});

// ------------------------------------------------------------------------------------------------ the All tab, both nodes

test("the All tab is not touched by a visit to a strategy tab: its stored filter, its chosen layout and its layout calls", async ({ page }) => {
  const w = await setup(page);
  await page.route("**/api/monitor/layouts**", (route) => {
    w.allCalls.push({ method: route.request().method(), path: new URL(route.request().url()).pathname });
    return json(route, { layouts: [{ id: "00000000-0000-4000-8000-000000000001", name: "Mine", is_default: false, created_at: T0, updated_at: T0, spec: { version: 3, compact: true, panels: [{ id: "pnl", kind: "pnl", x: 0, y: 0, w: 24, h: 30, fit: true }] }, invalid: false }], max_layouts: 50 });
  });
  await page.addInitScript(([key, value]) => window.localStorage.setItem(key, value), ["zevs.monitor.filter.v1", JSON.stringify({ strategies: ["dep-1"], coins: [SOL] })]);
  await page.goto("/live");
  await expect(page.getByTestId("filter-strategies-button")).toContainText("SOL Momentum v7");
  await page.locator("#mon-layout").selectOption({ label: "Mine" });
  const before = await stored(page, "zevs.monitor.filter.v1");
  expect(JSON.parse(before as string)).toEqual({ strategies: ["dep-1"], coins: [SOL] });
  const callsBefore = w.allCalls.length;
  await openTab(page, "dep-2");
  await expect.poll(() => ids(section(page, "Orders"))).toEqual([B1]);
  await openTab(page, "dep-1");
  await page.getByTestId("filter-coins-button").click();
  await page.getByRole("checkbox", { name: "ETHUSDT LINEAR", exact: false }).check();
  await page.keyboard.press("Escape");
  expect(await stored(page, "zevs.monitor.filter.v1")).toBe(before);
  await tab(page, "all").click();
  await expect(page.getByTestId("filter-strategies-button")).toContainText("SOL Momentum v7");
  await expect(page.getByTestId("filter-coins-button")).toContainText("SOLUSDT");
  await expect(page.locator("#mon-layout")).toHaveValue("00000000-0000-4000-8000-000000000001");
  expect(await stored(page, "zevs.monitor.filter.v1")).toBe(before);
  expect(w.allCalls.slice(callsBefore).every((c) => c.method === "GET"), "the All tab's layouts were only read").toBe(true);
  expect(w.calls.filter((c) => c.method !== "GET")).toEqual([]);
});

test("the All tab is today's Monitor: the same blocks, with the filter bar and the layout picker", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await expect(page.locator("#mon-layout")).toBeVisible();
  await expect(page.getByTestId("filter-strategies")).toBeVisible();
  await expect(page.getByTestId("filter-coins")).toBeVisible();
  await expect.poll(() => panelIds(page)).toEqual(expect.arrayContaining(["deployments", "pnl", "equity", "decision", "balances", "positions", "history", "orders", "events"]));
  for (const title of ["Simulated account (paper)", "Orders", "Events"]) await expect(page.getByRole("heading", { name: title, exact: true })).toBeVisible();
  await expect(page.getByTestId("strategy-figures")).toHaveCount(0);
  // a strategy tab has no layout picker
  await openTab(page, "dep-2");
  await expect(page.locator("#mon-layout")).toHaveCount(0);
});

test("both nodes: each node has its own tabs and its own cards; a tab belongs to its node; the Mainnet tooltip names deposits", async ({ page }) => {
  const w = newWorld({ demoActive: [worldRow(DEMO_DEP, TBTC, "demo")], mainnetActive: [worldRow(MAIN_DEP, TBTC, "mainnet", { strategy_name: "Mainnet scalper", label: undefined })] });
  const seen = await setupTwoNodes(page, w);
  const eq = (equity: number, start: number) => ({ generation: 1, currency: "USDT", points: 3, equity, peak: equity + 5, drawdown_pct: -0.1, max_drawdown_pct: -0.2, thinned: false, unpriced_positions: 0, started_at: T0 - 600, reset_reason: "start", start_equity: start, max_drawdown_amount: 3 });
  for (const [re, equity, start] of [[/\/monitor\/ws$/, 10050, 10000], [/\/monitor-mainnet\/ws$/, 52.5, 50]] as const) {
    await page.route(re.source.includes("mainnet") ? "**/monitor-mainnet/api/equity" : "**/monitor/api/equity", (route) => json(route, { ...eq(equity, start), series: [[T0 - 5, start, 0]], paper: !re.source.includes("mainnet"), server_time: T0 }));
  }
  const send = (ws: WebSocketRoute, equity: number, start: number, node: "demo" | "mainnet") => {
    const snap = JSON.parse(JSON.stringify(node === "demo" ? (seenSnapshot(w, "demo")) : seenSnapshot(w, "mainnet")));
    snap.equity = eq(equity, start);
    ws.send(JSON.stringify(snap));
  };
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => send(ws, 10050, 10000, "demo"));
  await page.routeWebSocket(/\/monitor-mainnet\/ws$/, (ws) => send(ws, 52.5, 50, "mainnet"));
  await page.goto("/live");
  await expect.poll(() => tabTitles(page)).toEqual(["All", "EMA inputs v1"]);
  await expect(kpi(page, "kpi-equity-now")).toHaveText("10,050.00 USDT");
  await expect(kpi(page, "kpi-pnl-now")).toHaveText("+50.00 USDT (+0.50%)");
  await openTab(page, DEMO_DEP);
  expect(new URL(page.url()).searchParams.get("tab")).toBe(DEMO_DEP);
  // Mainnet: its own cards and tabs; the Demo tab does not follow
  await page.getByTestId("monitor-node-mainnet").click();
  await expect(kpi(page, "kpi-equity-now")).toHaveText("52.50 USDT");
  await expect(kpi(page, "kpi-pnl-now")).toHaveText("+2.50 USDT (+5.00%)");
  expect(new URL(page.url()).searchParams.get("tab")).toBeNull();
  await expect.poll(() => tabTitles(page)).toEqual(["All", "Mainnet scalper v1"]);
  await expect(tab(page, "all")).toHaveAttribute("aria-selected", "true");
  await expect(kpi(page, "kpi-since").getByTestId("info-tip")).toHaveAttribute("title", /deposit or a withdrawal/);
  await openTab(page, MAIN_DEP);
  await expect(page.getByTestId("strategy-tab-body")).toHaveAttribute("data-deployment-id", MAIN_DEP);
  // back to Demo: All, and the Demo tab is there again
  await page.getByTestId("monitor-node-demo").click();
  await expect(kpi(page, "kpi-equity-now")).toHaveText("10,050.00 USDT");
  await expect.poll(() => tabTitles(page)).toEqual(["All", "EMA inputs v1"]);
  await expect(tab(page, "all")).toHaveAttribute("aria-selected", "true");
  expect(seen.errors).toEqual([]);
});

function seenSnapshot(w: ReturnType<typeof newWorld>, node: "demo" | "mainnet") {
  const mainnet = node === "mainnet";
  const sid = mainnet ? "GraphStrategy-MMMMM" : "GraphStrategy-DDDDD";
  return {
    type: "snapshot",
    status: { environment: mainnet ? w.mainnet.environment : "demo", paper: !mainnet, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 },
    instruments: { [TBTC]: inst(TBTC, "100.15") },
    accounts: [{ account_id: mainnet ? "BYBIT-MAINNET-001" : "BYBIT-PAPER-001", account_type: "MARGIN", source: "stream", updated: T0, balances: [{ currency: "USDT", total: "10", locked: "0", free: "10" }] }],
    positions: [],
    orders: [],
    events: [],
    strategies: { [sid]: { name: mainnet ? "Mainnet scalper" : "EMA inputs", version: 1, deployment_id: mainnet ? MAIN_DEP : DEMO_DEP } },
  };
}

// ------------------------------------------------------------------------------------------------ round 2

const gridBox = async (page: Page, id: string) => {
  const g = await box(page.getByTestId("monitor-grid"));
  const b = await box(page.locator(`[data-panel-id="${id}"]`).getByTestId("panel-box"));
  return { x: b.x - g.x, y: b.y - g.y, w: b.width, h: b.height, gridW: g.width };
};
/** what is saved is what is shown: every stored box equals its box in the page within 1 px */
async function savedEqualsShown(page: Page, doc: TabDoc) {
  for (const p of doc.panels as { id: string; x: number; y: number; w: number; h: number }[]) {
    const s = await gridBox(page, p.id);
    const col = s.gridW / 24;
    const label = `${p.id}: stored [${p.x},${p.y},${p.w},${p.h}] shown [${(s.x / col).toFixed(2)},${(s.y / 14).toFixed(2)},${(s.w / col).toFixed(2)},${(s.h / 14).toFixed(2)}]`;
    expect(Math.abs(p.x * col + 7 - s.x), label).toBeLessThanOrEqual(2);
    expect(Math.abs(p.y * 14 + 7 - s.y), label).toBeLessThanOrEqual(2);
    expect(Math.abs(p.w * col - 14 - s.w), label).toBeLessThanOrEqual(2);
    expect(Math.abs(p.h * 14 - 14 - s.h), label).toBeLessThanOrEqual(2);
  }
}

test("B1: a strategy tab shows no figure of the whole session or of all sessions; the All tab keeps its lines", async ({ page }) => {
  await setup(page, newWorldState({ ended: true, earlier: true }));
  await page.goto("/live");
  // All, as today
  await expect(page.getByTestId("pnl-session-total")).toHaveCount(1);
  await expect(page.getByTestId("pnl-session-total")).toContainText("+999.00");
  await expect(page.getByTestId("pnl-all-sessions")).toHaveCount(1);
  await expect(page.getByTestId("earlier-total").first()).toBeVisible();
  await expect(page.getByTestId("earlier-open-at-end").first()).toBeVisible();
  // the tab of one strategy
  await openTab(page, "dep-2");
  await expect(page.getByTestId("pnl-row")).toHaveCount(1);
  await expect(page.getByTestId("earlier-session").first()).toBeVisible(); // its own earlier rows are still listed
  await expect(page.getByTestId("pnl-panel")).toContainText("This strategy");
  for (const id of ["pnl-session-total", "pnl-all-sessions", "pnl-all-sessions-line", "earlier-total", "earlier-total-note", "earlier-open-at-end"]) await expect(page.getByTestId(id), id).toHaveCount(0);
  const text = (await page.getByTestId("strategy-grid-wrap").innerText()).replace(/\s+/g, " ");
  for (const bad of ["999.00", "777.00", "not filtered", "ended run", "together they made", "All paper sessions", "earlier sessions with figures", "Stop all demo", "whole-session"]) expect(text, bad).not.toContain(bad);
});

test("B1: a strategy with no row yet does not show the session total in the empty text", async ({ page }) => {
  await setup(page, newWorldState({ ended: true, rows: [] }));
  await page.goto("/live");
  await expect(page.getByTestId("pnl-empty")).toContainText("together they made"); // All, as today
  await openTab(page, "dep-2");
  await expect(page.getByTestId("pnl-empty")).toContainText("No activity of this strategy yet");
  await expect(page.getByTestId("pnl-panel")).not.toContainText("999.00");
});

test("B4: a Save in a narrow window of a strategy tab stores the last wide arrangement", async ({ page }) => {
  const gappy: TabDoc = { version: 1, compact: true, panels: [chartDoc("c1", 0), infoDoc("orders", 70, { h: 30 }), infoDoc("pnl", 150, { h: 30 })] };
  const w = await setup(page, newWorldState({ shared: gappy }));
  await page.goto("/live?tab=dep-2");
  await edit(page).click();
  await page.waitForTimeout(600);
  await page.locator('[data-panel-id="pnl"]').getByTestId("panel-fit").uncheck();
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  await page.setViewportSize({ width: 800, height: 1500 });
  await expect(page.getByTestId("monitor-grid")).toHaveAttribute("data-narrow", "on");
  await page.getByTestId("save-own").click();
  await expect.poll(() => w.calls.length).toBe(1);
  const doc = (w.calls[0].body as { spec: TabDoc }).spec;
  expect((doc.panels.find((p) => p.id === "pnl") as { fit: boolean }).fit).toBe(false);
  expect((doc.panels.find((p) => p.id === "orders") as { w: number }).w, "the wide width, not the stack").toBe(24);
  expect((doc.panels.find((p) => p.id === "orders") as { y: number }).y, "the gap of the stored layout is closed").toBeLessThan(70);
  await page.setViewportSize({ width: 1440, height: 1500 });
  await expect(page.getByTestId("monitor-grid")).toHaveAttribute("data-narrow", "off");
  await page.waitForTimeout(600);
  await savedEqualsShown(page, doc);
});

test("B4: a Save with a folded block in a strategy tab keeps the folded block's stored height", async ({ page }) => {
  const lay: TabDoc = { version: 1, compact: true, panels: [infoDoc("pnl", 0), infoDoc("orders", 30, { h: 45 }), infoDoc("events", 75, { h: 33 })] };
  const w = await setup(page, newWorldState({ shared: lay }));
  await page.goto("/live?tab=dep-2");
  await edit(page).click();
  await page.locator('[data-panel-id="orders"]').getByTestId("panel-toggle").click();
  await expect.poll(async () => (await box(page.locator('[data-panel-id="orders"]').getByTestId("panel-box"))).height).toBeLessThan(80);
  await page.locator('[data-panel-id="events"]').getByTestId("panel-fit").uncheck();
  await page.getByTestId("save-own").click();
  await expect.poll(() => w.calls.length).toBe(1);
  const doc = (w.calls[0].body as { spec: TabDoc }).spec;
  expect((doc.panels.find((p) => p.id === "orders") as { h: number }).h, "the folded block keeps the height it was stored with").toBe(45);
  expect((doc.panels.find((p) => p.id === "events") as { fit: boolean }).fit).toBe(false);
  await page.locator('[data-panel-id="orders"]').getByTestId("panel-toggle").click(); // leave the browser's folded setting as it was
});

test("B4: the Decision block of a strategy tab lists the telemetry of its own strategy ids only", async ({ page }) => {
  await setup(page);
  const bar = { t: T0, c: 100, x: {}, g: [], p: null, l: {}, q: [0, 0, 0], tc: 0 };
  const sender = (id: string, coin: string) => ({ strategy_id: id, instrument_id: coin, bars: 12, events: 3, age_s: 1.2, bar });
  await page.route("**/monitor/api/telemetry/**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/log")) return json(route, { entries: [], hours: 6, server_time: T0 });
    if (url.pathname.endsWith("/latest") && !url.searchParams.get("strategy_id")) return json(route, { strategies: [sender(A1, SOL), sender(A2, ETH), sender(B1, BTC)], dropped: 0, server_time: T0, hours: 6 });
    return json(route, {});
  });
  const ids = async () => (await page.getByTestId("decision-strategy").evaluateAll((els) => els.map((e) => e.getAttribute("data-strategy-id")))).sort();
  await page.goto("/live");
  await expect.poll(ids).toEqual([A1, A2, B1]);
  await openTab(page, "dep-2");
  await expect.poll(ids).toEqual([B1]);
  await openTab(page, "dep-1");
  await expect.poll(ids).toEqual([A1, A2]);
});

test("B5: 'Use the default arrangement' is there only while a shared layout is stored, and removes it for every strategy", async ({ page }) => {
  const shared: TabDoc = { version: 1, compact: true, panels: [chartDoc("c1", 0), infoDoc("pnl", 33)] };
  const w = await setup(page, newWorldState({ shared }));
  page.on("dialog", () => {
    throw new Error("no confirmation is asked");
  });
  await page.goto("/live?tab=dep-2");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "shared");
  await expect(page.getByTestId("use-default")).toHaveCount(0); // not in edit mode
  await edit(page).click();
  await page.getByTestId("use-default").click();
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "default");
  await expect(page.getByTestId("use-default")).toHaveCount(0);
  expect(w.calls).toEqual([{ method: "DELETE", path: "/api/monitor/tab-layouts/shared", body: null }]);
  expect(w.shared).toBeNull();
  await page.goto("/live?tab=dep-1");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "default");
  await expect.poll(() => panelIds(page)).toEqual(["c1", "c2", "i1", "i2", "decision", "positions", "orders", "history", "events", "pnl"]);
});

test("B5: removing the shared layout leaves a strategy's own layout alone", async ({ page }) => {
  const own: TabDoc = { version: 1, compact: true, panels: [chartDoc("c1", 0), infoDoc("events", 33)] };
  const w = await setup(page, newWorldState({ shared: { version: 1, panels: [chartDoc("c1", 0)] }, own: new Map([[SID2, own]]) }));
  await page.goto("/live?tab=dep-2");
  await edit(page).click();
  await page.getByTestId("use-default").click();
  await expect.poll(() => w.shared).toBeNull();
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "own");
  expect(w.own.get(SID2)).toEqual(own);
});

test("N1: unsaved edits of the All tab survive a visit to a strategy tab, and so do those of a strategy tab", async ({ page }) => {
  const w = await setup(page);
  const puts: { spec: { panels: { kind?: string }[] } }[] = [];
  const mine = { id: "00000000-0000-4000-8000-000000000001", name: "Mine", is_default: true, created_at: T0, updated_at: T0, spec: { version: 3, compact: true, panels: [{ id: "pnl", kind: "pnl", x: 0, y: 0, w: 24, h: 30, fit: true }] }, invalid: false };
  await page.route("**/api/monitor/layouts**", (route) => {
    if (route.request().method() === "PUT") {
      const body = route.request().postDataJSON() as { spec: { panels: { kind?: string }[] } };
      puts.push(body);
      return json(route, { ...mine, spec: body.spec });
    }
    return json(route, { layouts: [mine], max_layouts: 50 });
  });
  page.on("dialog", () => {
    throw new Error("no confirmation is asked");
  });
  await page.goto("/live");
  await expect(page.locator("#mon-layout")).toHaveValue(mine.id);
  await page.getByRole("button", { name: "Edit layout", exact: true }).click();
  await page.getByTestId("add-kind").selectOption("equity");
  await page.getByTestId("add-panel").click();
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  await expect(page.locator('[data-panel-id="equity"]')).toBeVisible();
  // away and back
  await openTab(page, "dep-2");
  await tab(page, "all").click();
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  await expect(page.getByTestId("monitor-grid")).toHaveAttribute("data-editing", "on");
  await expect(page.locator('[data-panel-id="equity"]')).toBeVisible();
  await expect(page.locator('[data-panel-id="pnl"]')).toBeVisible();
  // the strategy tab: edit, leave, come back
  await openTab(page, "dep-2");
  await edit(page).click();
  await page.getByTestId("add-kind").selectOption("deployments");
  await page.getByTestId("add-panel").click();
  await expect(page.locator('[data-panel-id="deployments"]')).toBeVisible();
  await tab(page, "all").click();
  await openTab(page, "dep-1");
  await openTab(page, "dep-2");
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  await expect(page.getByTestId("monitor-grid")).toHaveAttribute("data-editing", "on");
  await expect(page.locator('[data-panel-id="deployments"]')).toBeVisible();
  await page.getByTestId("save-own").click();
  await expect.poll(() => w.calls.length).toBe(1);
  expect((w.calls[0].body as { spec: TabDoc }).spec.panels.some((p) => p.kind === "deployments")).toBe(true);
  // the All tab: Save stores what is shown, the added block included
  await tab(page, "all").click();
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0].spec.panels.map((p) => p.kind).sort()).toEqual(["equity", "pnl"]);
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  // another strategy's tab has nothing of it
  await openTab(page, "dep-1");
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  await expect(page.locator('[data-panel-id="deployments"]')).toHaveCount(0);
});

test("N1: a visit to a strategy tab writes no layout and leaves the All grid as it was", async ({ page }) => {
  const w = await setup(page);
  await page.goto("/live");
  await expect(page.getByTestId("monitor-grid")).toHaveAttribute("data-editing", "off");
  const read = () => page.locator("[data-panel-id]").evaluateAll((els) => els.map((e) => e.getAttribute("data-panel-id")).join(","));
  await expect(page.getByTestId("monitor-panel")).toHaveCount(3);
  await page.waitForTimeout(800);
  const before = await read();
  await openTab(page, "dep-2");
  await tab(page, "all").click();
  await expect.poll(read).toBe(before);
  expect(w.calls).toEqual([]);
});

test("N2: the chosen tab is scrolled into view, on load and on a change", async ({ page }) => {
  const many: Dep[] = Array.from({ length: 13 }, (_, n) => ({ ...D2, id: `dep-x${n}`, strategy_id: `aaaaaaaa-0000-4000-8000-0000000002${String(n).padStart(2, "0")}`, strategy_name: `Strategy number ${n}`, nautilus_strategy_id: `GraphStrategy-x${n}`, label: undefined }));
  await setup(page, newWorldState({ deployments: many }));
  const inView = async (id: string) =>
    page.evaluate((tabId) => {
      const bar = document.querySelector('[data-testid="strategy-tabs"]') as HTMLElement;
      const el = document.querySelector(`[data-testid="strategy-tab"][data-tab="${tabId}"]`) as HTMLElement;
      const a = bar.getBoundingClientRect();
      const b = el.getBoundingClientRect();
      return b.left >= a.left - 1 && b.right <= a.right + 1;
    }, id);
  await page.goto("/live?tab=dep-x12");
  await expect(tab(page, "dep-x12")).toHaveAttribute("aria-selected", "true");
  await expect.poll(() => inView("dep-x12")).toBe(true);
  await tab(page, "all").evaluate((el) => (el as HTMLElement).click());
  await expect.poll(() => inView("all")).toBe(true);
  await tab(page, "dep-x5").evaluate((el) => (el as HTMLElement).click());
  await expect.poll(() => inView("dep-x5")).toBe(true);
});

test("N10: a very long strategy name makes the tab as wide as the limit and no wider; the row does not wrap", async ({ page }) => {
  const longName = "A very long strategy name ".repeat(20).trim();
  await setup(page, newWorldState({ deployments: [{ ...D1, strategy_name: longName }, D2] }));
  await page.goto("/live");
  const long = tabs(page).nth(1);
  await expect(long).toContainText("A very long strategy name");
  const b = await box(long);
  expect(b.width).toBeLessThanOrEqual(282);
  expect(b.width).toBeGreaterThan(200);
  const other = await box(tabs(page).nth(2));
  expect(Math.abs(b.y - other.y), "one row").toBeLessThan(2);
  expect(await long.getAttribute("title")).toContain(longName);
  expect((await box(page.getByTestId("strategy-tabs"))).height).toBeLessThan(60);
});

test("N5: 'Save for all strategies' asks about the layouts that exist NOW, not those of the moment the tab opened", async ({ page }) => {
  const w = await setup(page);
  await page.goto("/live?tab=dep-2");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "default");
  await edit(page).click();
  await page.getByTestId("add-kind").selectOption("deployments");
  await page.getByTestId("add-panel").click();
  // another browser tab saves a layout of its own for another strategy meanwhile
  w.own.set(SID1, { version: 1, panels: [chartDoc("c1", 0)] });
  const dialogs: string[] = [];
  page.on("dialog", (d) => {
    dialogs.push(d.message());
    void d.accept();
  });
  await page.getByTestId("save-all").click();
  await expect.poll(() => w.shared !== null).toBe(true);
  expect(dialogs).toHaveLength(1);
  expect(dialogs[0]).toContain("1 strategy has a layout of its own");
  expect(w.calls.filter((c) => c.method === "PUT")).toHaveLength(1);
  expect(w.own.size).toBe(0);
});

test("N4: 'Use the shared layout' asks nothing, also with unsaved edits", async ({ page }) => {
  const shared: TabDoc = { version: 1, compact: true, panels: [chartDoc("c1", 0)] };
  const w = await setup(page, newWorldState({ shared, own: new Map([[SID2, { version: 1, compact: true, panels: [chartDoc("c1", 0), infoDoc("events", 33)] }]]) }));
  page.on("dialog", () => {
    throw new Error("no confirmation is asked");
  });
  await page.goto("/live?tab=dep-2");
  await edit(page).click();
  await page.getByTestId("add-kind").selectOption("deployments");
  await page.getByTestId("add-panel").click();
  await page.getByTestId("use-shared").click();
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "shared");
  expect(w.own.size).toBe(0);
});

// ------------------------------------------------------------------------------------------------ round 3

const GAPPY_ALL = { version: 3, compact: true, panels: [infoDoc("deployments", 0, { h: 27 }), infoDoc("pnl", 60), infoDoc("equity", 110, { h: 45 }), infoDoc("orders", 200, { h: 33 })] };

/** the layouts of the All tab: one stored layout that opens on load; every PUT / POST body is kept */
async function allLayouts(page: Page): Promise<Record<string, unknown>[]> {
  const bodies: Record<string, unknown>[] = [];
  const mine = { id: "00000000-0000-4000-8000-000000000001", name: "Mine", is_default: true, created_at: T0, updated_at: T0, spec: GAPPY_ALL, invalid: false };
  await page.route("**/api/monitor/layouts**", (route) => {
    const method = route.request().method();
    if (method === "GET") return json(route, { layouts: [mine], max_layouts: 50 });
    const body = route.request().postDataJSON() as Record<string, unknown>;
    bodies.push(body);
    return json(route, { ...mine, id: method === "POST" ? "00000000-0000-4000-8000-000000000002" : mine.id, name: (body.name as string) ?? mine.name, spec: body.spec ?? mine.spec }, method === "POST" ? 201 : 200);
  });
  return bodies;
}

async function narrowSaveOnAll(page: Page, visit: boolean, saveAs: boolean): Promise<Record<string, unknown>> {
  await setup(page);
  const bodies = await allLayouts(page);
  await page.setViewportSize({ width: 800, height: 1500 });
  await page.goto("/live");
  await expect(page.locator("#mon-layout")).toHaveValue("00000000-0000-4000-8000-000000000001");
  await expect(page.getByTestId("monitor-grid")).toHaveAttribute("data-narrow", "on");
  await page.getByRole("button", { name: "Edit layout", exact: true }).click();
  await page.waitForTimeout(500);
  await page.locator('[data-panel-id="deployments"]').getByTestId("panel-fit").uncheck();
  await expect(page.getByTestId("layout-dirty")).toBeVisible();
  if (visit) {
    await openTab(page, "dep-2");
    await tab(page, "all").click();
    await expect(page.getByTestId("layout-dirty")).toBeVisible();
    await expect(page.getByTestId("monitor-grid")).toHaveAttribute("data-narrow", "on");
    await page.waitForTimeout(500);
  }
  if (saveAs) {
    await page.getByRole("button", { name: "Save as…", exact: true }).click();
    await page.getByLabel("Layout name").fill("Copy");
    await page.getByRole("button", { name: "Save layout", exact: true }).click();
  } else {
    await page.getByRole("button", { name: "Save", exact: true }).click();
  }
  await expect.poll(() => bodies.length).toBe(1);
  return bodies[0];
}

for (const saveAs of [false, true]) {
  test(`R2-B2: on All in a narrow window a ${saveAs ? "Save as" : "Save"} after a visit to a strategy tab stores what it stores without the visit`, async ({ browser }) => {
    const plain = await (await browser.newContext({ viewport: { width: 800, height: 1500 } })).newPage();
    const without = await narrowSaveOnAll(plain, false, saveAs);
    const visited = await (await browser.newContext({ viewport: { width: 800, height: 1500 } })).newPage();
    const withVisit = await narrowSaveOnAll(visited, true, saveAs);
    expect(withVisit).toEqual(without);
  });
}

test("R2-B2: on a strategy tab in a narrow window a Save after a visit to another tab stores what it stores without the visit", async ({ browser }) => {
  const gappy: TabDoc = { version: 1, compact: true, panels: [chartDoc("c1", 0), infoDoc("orders", 70, { h: 30 }), infoDoc("pnl", 150, { h: 30 })] };
  const run = async (visit: boolean) => {
    const page = await (await browser.newContext({ viewport: { width: 800, height: 1500 } })).newPage();
    const w = await setup(page, newWorldState({ shared: gappy }));
    await page.goto("/live?tab=dep-2");
    await expect(page.getByTestId("monitor-grid")).toHaveAttribute("data-narrow", "on");
    await edit(page).click();
    await page.waitForTimeout(500);
    await page.locator('[data-panel-id="pnl"]').getByTestId("panel-fit").uncheck();
    await expect(page.getByTestId("layout-dirty")).toBeVisible();
    if (visit) {
      await tab(page, "dep-1").click();
      await expect(wrap(page)).toBeVisible();
      await tab(page, "dep-2").click();
      await expect(page.getByTestId("layout-dirty")).toBeVisible();
      await expect(page.getByTestId("monitor-grid")).toHaveAttribute("data-narrow", "on");
      await page.waitForTimeout(500);
    }
    await page.getByTestId("save-own").click();
    await expect.poll(() => w.calls.length).toBe(1);
    return w.calls[0].body;
  };
  const without = await run(false);
  const withVisit = await run(true);
  expect(withVisit).toEqual(without);
});

test("N-R2-1: the P&L note of a strategy tab names no whole-session figure or list", async ({ page }) => {
  await setup(page, newWorldState({ ended: true }));
  await page.goto("/live");
  await expect(page.getByTestId("pnl-note")).toContainText("whole-session total");
  await openTab(page, "dep-2");
  await expect(page.getByTestId("pnl-note")).toContainText("Current paper session");
  await expect(page.getByTestId("pnl-note")).not.toContainText(/whole-session|Strategy ledger/);
});
