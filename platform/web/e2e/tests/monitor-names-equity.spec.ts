// Patch D20: the Monitor shows the strategy's real name and version instead of "GraphStrategy-001" (the id stays on
// hover), and running Equity and Drawdown charts. Everything is mocked: /api (the platform's deployments), the
// dashboard's /monitor/api/equity and /monitor/api/paper-sessions and the /monitor/ws WebSocket. The asserted data is
// what the page shows (labels, titles, figures, the data-points of the charts).

import { expect, test, type Page, type WebSocketRoute } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const T0 = 4_100_000_000; // far in the future: the live tail (a flat line up to now) never adds a point to the fixed series
const SID_ID = "GraphStrategy-001";
const SID_OLD = "GraphStrategy-sol01";

const status = (paper: boolean, environment = "demo") => ({ environment, paper, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 });

const equitySummary = (over: Record<string, unknown> = {}) => ({ generation: 1, currency: "USDT", points: 3, equity: 10055.5, peak: 10100, drawdown_pct: -0.4406, max_drawdown_pct: -1.2, thinned: false, unpriced_positions: 0, ...over });
const SERIES = [
  [T0 - 20, 10000, 0],
  [T0 - 15, 10100, 0],
  [T0 - 10, 10055.5, -0.4406],
];

function snapshot(opts: { paper?: boolean; environment?: string; strategies?: unknown; equity?: unknown } = {}) {
  return {
    type: "snapshot",
    status: status(opts.paper ?? true, opts.environment),
    instruments: { [BTC]: { instrument_id: BTC, quote: { bid: "51207.1", ask: "51207.2", ts: T0 }, mid: "51207.15", spread: "0.1", spread_bps: 0.012, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0, 51207.15]] } },
    accounts: [{ account_id: "BYBIT-PAPER-001", account_type: "MARGIN", source: "stream", updated: T0, balances: [{ currency: "USDT", total: "10000", locked: "0", free: "10000" }] }],
    positions: [{ position_id: "P-1", instrument_id: BTC, side: "LONG", quantity: "0.05", avg_px_open: "70000", unrealized_pnl: { amount: "55.5", currency: "USDT", source: "mark" }, strategy_id: SID_ID }],
    orders: [{ client_order_id: "O-1", instrument_id: BTC, side: "BUY", order_type: "MARKET", quantity: "0.05", filled_qty: "0.05", avg_px: "70000", status: "FILLED", updated: T0 - 30, strategy_id: SID_ID }],
    events: [{ ts: T0 - 30, kind: "fill", event: "Filled", instrument_id: BTC, side: "BUY", quantity: "0.05", price: "70000", status: "FILLED", strategy_id: SID_ID }],
    ...(opts.strategies === undefined ? {} : { strategies: opts.strategies }),
    ...(opts.equity === undefined ? {} : { equity: opts.equity }),
  };
}

const update = (over: Record<string, unknown> = {}) => ({ type: "update", status: status(true), instruments: {}, accounts: [], positions: [], orders: [], removed: { positions: [], orders: [] }, events: [], candles: {}, ...over });

const LABELS = { [SID_ID]: { name: "SOL Momentum", version: 7, deployment_id: "dep-1" } };

interface Harness {
  equityCalls: number;
  sockets: WebSocketRoute[];
  errors: string[];
}

type Options = {
  paper?: boolean;
  environment?: string;
  strategies?: unknown;
  equity?: unknown;
  equityStatus?: number;
  series?: number[][];
  sessions?: unknown[];
  detail?: unknown;
  deployments?: { active?: unknown[]; history?: unknown[]; engine?: string };
};

async function setup(page: Page, opts: Options = {}): Promise<Harness> {
  const h: Harness = { equityCalls: 0, sockets: [], errors: [] };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  const dep = opts.deployments ?? {};
  await page.route("**/api/deployments", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const active = dep.active ?? [];
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ engine: dep.engine ?? "multi", current: active[0] ?? null, active, node: { available: true, age_seconds: 1 }, history: dep.history ?? [], mainnet_confirm_phrase_required: true }) });
  });
  await page.route("**/monitor/api/equity", (route) => {
    expect(route.request().method(), "read-only: GET only").toBe("GET");
    h.equityCalls++;
    if (opts.equityStatus) return route.fulfill({ status: opts.equityStatus, contentType: "application/json", body: "{}" });
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ ...equitySummary(), series: opts.series ?? SERIES, paper: opts.paper ?? true }) });
  });
  await page.route("**/monitor/api/paper-sessions**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/monitor/api/paper-sessions") return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ sessions: opts.sessions ?? [], max_sessions: 30 }) });
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(opts.detail ?? {}) });
  });
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => {
    h.sockets.push(ws);
    ws.send(JSON.stringify(snapshot({ paper: opts.paper, environment: opts.environment, strategies: opts.strategies, equity: opts.equity === undefined ? equitySummary() : opts.equity })));
  });
  return h;
}

const money = (amount: string) => ({ amount, currency: "USDT" });
const session = (over: Record<string, unknown>) => ({
  sid: "1799990000-pe1abcde",
  epoch: "demo:pe1:1799990000",
  started_at: T0 - 20_000,
  ended_at: T0 - 10_000,
  end_reason: "node_restart",
  end_detected_late: false,
  strategies: [SID_ID],
  fills: 2,
  trades: 1,
  realized_pnl: { USDT: "23.075" },
  fees: { USDT: "3.85" },
  start_balance: { currency: "USDT", total: "10000", free: "10000", locked: "0" },
  end_balance: { currency: "USDT", total: "10023", free: "10023", locked: "0" },
  end_equity: null,
  closed_by_restart: [{ position_id: "P-9", instrument_id: BTC, strategy_id: SID_ID, side: "LONG", quantity: "0.05", avg_px_open: "70000", close_px: "71110", pnl: money("55.5"), source: "node_paper_state" }],
  end_estimated: false,
  truncated: false,
  records: 5,
  ...over,
});

const tableOf = (page: Page, title: string) => page.locator("section.panel", { has: page.getByRole("heading", { name: title, exact: true }) });

test("positions, orders and events show the strategy's name and version; the id is on hover", async ({ page }) => {
  const h = await setup(page, { strategies: LABELS });
  await page.goto("/live");
  for (const title of ["Positions", "Orders", "Events"]) {
    const name = tableOf(page, title).getByTestId("strategy-name").first();
    await expect(name, title).toHaveText("SOL Momentum v7");
    await expect(name, title).toHaveAttribute("title", /^GraphStrategy-001/);
    await expect(name, title).toHaveAttribute("data-strategy-id", SID_ID);
    await expect(tableOf(page, title), title).not.toContainText("GraphStrategy-001"); // the raw id is not shown as text
  }
  await expect(tableOf(page, "Positions").getByTestId("strategy-name").first()).toHaveAttribute("title", /deployment dep-1/);
  expect(h.errors).toEqual([]);
});

test("a strategy id without a known label is shown as it is", async ({ page }) => {
  await setup(page, { strategies: {} });
  await page.goto("/live");
  const name = tableOf(page, "Positions").getByTestId("strategy-name").first();
  await expect(name).toHaveText("GraphStrategy-001");
  await expect(name).toHaveAttribute("data-labelled", "no");
});

test("without labels from the dashboard the platform's active deployments name the strategy", async ({ page }) => {
  const active = [{ id: "dep-9", strategy_id: "s", strategy_version: 4, strategy_name: "Fallback Strat", code_sha256: "a", environment: "demo", instrument_id: BTC, risk: {}, dry_run: false, flatten_only: false, places_orders: true, state: "active", created_at: T0 - 100, stopped_at: null, stop_reason: null }];
  await setup(page, { deployments: { engine: "single", active } });
  await page.goto("/live");
  await expect(tableOf(page, "Positions").getByTestId("strategy-name").first()).toHaveText("Fallback Strat v4");
});

test("a label update over the socket renames the strategy live", async ({ page }) => {
  const h = await setup(page, { strategies: LABELS });
  await page.goto("/live");
  const name = tableOf(page, "Positions").getByTestId("strategy-name").first();
  await expect(name).toHaveText("SOL Momentum v7");
  h.sockets[0].send(JSON.stringify(update({ strategies: { [SID_ID]: { name: "SOL Momentum", version: 8, deployment_id: "dep-2" } } })));
  await expect(name).toHaveText("SOL Momentum v8");
});

test("the equity and drawdown charts render with the figures and follow the socket", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  const panel = page.getByTestId("equity-panel");
  await expect(panel.getByRole("heading", { name: /Equity and drawdown/ })).toBeVisible();
  await expect(panel.getByTestId("equity-equity")).toHaveText("10,055.50 USDT");
  await expect(panel.getByTestId("equity-peak")).toHaveText("10,100.00 USDT");
  await expect(panel.getByTestId("equity-drawdown")).toHaveText("-0.44%");
  await expect(panel.getByTestId("equity-max-drawdown")).toHaveText("-1.20%");
  const eq = page.getByTestId("live-equity-chart");
  const dd = page.getByTestId("live-drawdown-chart");
  await expect(eq).toHaveAttribute("data-points", "3");
  await expect(dd).toHaveAttribute("data-points", "3");
  await expect(eq.locator("canvas").first()).toBeVisible();
  await expect(dd.locator("canvas").first()).toBeVisible();
  await expect(panel.getByTestId("equity-note")).toContainText("saved with the session");
  await expect(panel.getByTestId("equity-note")).toContainText("The account curve is not filtered by strategy");
  expect(h.equityCalls).toBe(1);
  // two more samples arrive incrementally; a repeated one is not double counted
  const next = equitySummary({ points: 5, equity: 10020, drawdown_pct: -0.79, max_drawdown_pct: -0.79 });
  h.sockets[0].send(JSON.stringify(update({ equity: { ...next, new_points: [[T0 - 10, 10055.5, -0.4406], [T0 - 5, 10040, -0.59], [T0, 10020, -0.79]] } })));
  await expect(eq).toHaveAttribute("data-points", "5");
  await expect(dd).toHaveAttribute("data-points", "5");
  await expect(panel.getByTestId("equity-equity")).toHaveText("10,020.00 USDT");
  await expect(panel.getByTestId("equity-drawdown")).toHaveText("-0.79%");
  // the series starts over (a node restart): the old points are gone
  h.sockets[0].send(JSON.stringify(update({ equity: { ...equitySummary({ generation: 2, reset_reason: "restart", points: 1, equity: 10000, peak: 10000, drawdown_pct: 0, max_drawdown_pct: 0 }), new_points: [[T0 + 5, 10000, 0]] } })));
  // Patch D21: the charts stay (with the one new point), nothing says "Collecting samples", and a note names the new session
  await expect(eq).toHaveAttribute("data-points", "1");
  await expect(dd).toHaveAttribute("data-points", "1");
  await expect(panel.getByTestId("equity-new-session")).toContainText("New paper session since");
  await expect(panel.getByTestId("equity-new-session")).toContainText("the node restarted, e.g. after a deploy");
  await expect(panel.getByTestId("equity-new-session")).toContainText("Previous paper sessions");
  await expect(panel).not.toContainText("Collecting samples");
  await expect(panel.getByTestId("equity-equity")).toHaveText("10,000.00 USDT");
  expect(h.errors).toEqual([]);
});

test("right after a restart with no sample yet the figures and empty charts are shown, with a new-session note", async ({ page }) => {
  const h = await setup(page, { equity: equitySummary({ generation: 2, points: 0, equity: null, peak: null, drawdown_pct: null, max_drawdown_pct: 0, started_at: T0 }), series: [] });
  await page.goto("/live");
  const panel = page.getByTestId("equity-panel");
  await expect(panel.getByTestId("equity-equity")).toHaveText("—");
  await expect(panel.getByTestId("equity-max-drawdown")).toHaveText("0.00%");
  await expect(page.getByTestId("live-equity-chart")).toHaveAttribute("data-points", "0");
  await expect(page.getByTestId("live-drawdown-chart")).toHaveAttribute("data-points", "0");
  await expect(page.getByTestId("live-equity-chart").locator("canvas").first()).toBeVisible();
  await expect(panel.getByTestId("equity-new-session")).toContainText("New paper session since");
  await expect(panel.getByTestId("equity-new-session")).toContainText("first sample follows");
  await expect(panel).not.toContainText("Collecting samples");
  // the first sample arrives: the note about the restart stays, the line appears
  h.sockets[0].send(JSON.stringify(update({ equity: { ...equitySummary({ generation: 2, points: 1, equity: 10000, peak: 10000, drawdown_pct: 0, max_drawdown_pct: 0, started_at: T0 }), new_points: [[T0 + 8, 10000, 0]] } })));
  await expect(page.getByTestId("live-equity-chart")).toHaveAttribute("data-points", "1");
  await expect(panel.getByTestId("equity-equity")).toHaveText("10,000.00 USDT");
  expect(h.errors).toEqual([]);
});

test("a flat session is drawn on to the current time (a growing flat line)", async ({ page }) => {
  const now = Math.floor(Date.now() / 1000);
  const series = [[now - 30, 10000, 0], [now - 25, 10000, 0]];
  await setup(page, { equity: equitySummary({ generation: 1, points: 2, equity: 10000, peak: 10000, drawdown_pct: 0, max_drawdown_pct: 0 }), series });
  await page.goto("/live");
  // two samples plus the "now" extension of the last value
  await expect(page.getByTestId("live-equity-chart")).toHaveAttribute("data-points", "3");
  await expect(page.getByTestId("live-drawdown-chart")).toHaveAttribute("data-points", "3");
  await expect(page.getByTestId("equity-new-session")).toHaveCount(0); // the first series since the monitor started: no restart note
});

test("in the real modes the series is labelled as since the monitor started and not stored", async ({ page }) => {
  await setup(page, { paper: false, environment: "testnet" });
  await page.goto("/live");
  await expect(page.getByTestId("equity-note")).toContainText("since the monitor service started");
  await expect(page.getByTestId("equity-note")).toContainText("not stored");
  await expect(page.getByTestId("equity-note")).not.toContainText("saved with the session");
  await expect(page.getByTestId("paper-sessions")).toHaveCount(0);
});

test("an older dashboard without the equity endpoint says so and the page keeps working", async ({ page }) => {
  const h = await setup(page, { equityStatus: 404, equity: undefined });
  await page.goto("/live");
  await expect(page.getByTestId("equity-panel")).toContainText("does not provide the equity series yet");
  await expect(tableOf(page, "Positions")).toContainText("0.05");
  expect(h.errors).toEqual([]);
});

const sessionEquity = { currency: "USDT", peak: 10100, max_drawdown_pct: -2.5, points: [[T0 - 19_000, 10000, 0], [T0 - 18_000, 10100, 0], [T0 - 17_000, 9847.5, -2.5], [T0 - 16_000, 9900, -1.98], [T0 - 15_000, 10043.65, -0.56]] };

test("previous sessions: recorded labels, the history fallback and the stored curves", async ({ page }) => {
  const recorded = session({ strategy_labels: { [SID_ID]: { name: "SOL Momentum", version: 7 } }, equity_summary: { currency: "USDT", points: 5, start: 10000, end: 10043.65, peak: 10100, max_drawdown_pct: -2.5 } });
  const old = session({ sid: "1799900000-pe0abcde", started_at: T0 - 120_000, ended_at: T0 - 100_000, strategies: [SID_OLD, "GraphStrategy-zzzzz"], closed_by_restart: [] });
  const history = [{ id: "dep-h", strategy_id: "s", strategy_version: 3, strategy_name: "BTC Breakout", code_sha256: "a", environment: "demo", instrument_id: BTC, risk: {}, dry_run: false, flatten_only: false, places_orders: true, state: "stopped", created_at: T0 - 200_000, stopped_at: T0 - 90_000, stop_reason: "replaced", nautilus_strategy_id: SID_OLD }];
  await setup(page, { sessions: [recorded, old], detail: { session: recorded, fills: [{ k: "fill", ts: T0 - 19_000, eid: "f1", instrument_id: BTC, side: "BUY", qty: "0.05", px: "70000", fee: money("1.9"), strategy_id: SID_ID }], trades: [], events: [{ k: "fill", ts: T0 - 19_000, eid: "f1", instrument_id: BTC, side: "BUY", qty: "0.05", px: "70000", strategy_id: SID_ID }], events_total: 1, equity: sessionEquity }, deployments: { history } });
  await page.goto("/live");
  const rows = page.getByTestId("paper-session-row");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(0).getByTestId("paper-session-strategies")).toHaveText("SOL Momentum v7");
  await expect(rows.nth(0).getByTestId("strategy-name")).toHaveAttribute("title", SID_ID);
  await expect(rows.nth(0)).toContainText("-2.50%"); // the max drawdown column
  // an older session without recorded labels: matched from the deployment history (approximate), the rest stays raw
  const oldNames = rows.nth(1).getByTestId("strategy-name");
  await expect(oldNames.nth(0)).toHaveText("BTC Breakout v3");
  await expect(oldNames.nth(0)).toHaveAttribute("title", /approximate/);
  await expect(oldNames.nth(1)).toHaveText("GraphStrategy-zzzzz");
  await expect(rows.nth(1)).toContainText("—"); // no stored curve: no max drawdown
  // details of the first: tables use the label, curves are drawn from the stored series
  await rows.nth(0).getByRole("button", { name: /Show details/ }).click();
  const view = page.getByTestId("paper-session-detail");
  await expect(view.getByTestId("paper-session-open-at-end").getByTestId("strategy-name")).toHaveText("SOL Momentum v7");
  await expect(view.locator("tbody").last().getByTestId("strategy-name").first()).toHaveText("SOL Momentum v7");
  const curves = page.getByTestId("paper-session-equity");
  await expect(curves.getByTestId("equity-max-drawdown")).toHaveText("-2.50%");
  await expect(curves.getByTestId("equity-equity")).toHaveText("10,043.65 USDT");
  await expect(page.getByTestId("session-equity-chart")).toHaveAttribute("data-points", "5");
  await expect(page.getByTestId("session-drawdown-chart")).toHaveAttribute("data-points", "5");
  await expect(page.getByTestId("session-equity-chart").locator("canvas").first()).toBeVisible();
  await expect(page.getByTestId("session-drawdown-chart").locator("canvas").first()).toBeVisible();
});

test("a session recorded without a curve says so", async ({ page }) => {
  const s = session({});
  await setup(page, { sessions: [s], detail: { session: s, fills: [], trades: [], events: [], events_total: 0, equity: null } });
  await page.goto("/live");
  await page.getByTestId("paper-session-row").getByRole("button", { name: /Show details/ }).click();
  await expect(page.getByTestId("paper-session-no-equity")).toContainText("No equity curve was recorded");
  await expect(page.getByTestId("session-equity-chart")).toHaveCount(0);
});

test("a currency change says so and not that the node restarted", async ({ page }) => {
  await setup(page, { equity: equitySummary({ generation: 2, reset_reason: "currency", currency: "BTC", points: 1 }), series: [[T0, 1, 0]] });
  await page.goto("/live");
  const note = page.getByTestId("equity-new-session");
  await expect(note).toContainText("the account currency changed to BTC");
  await expect(note).not.toContainText("node restarted");
});

test("a monitor that just started says it is collecting, not that a session started", async ({ page }) => {
  await setup(page, { equity: equitySummary({ generation: 1, reset_reason: "start", points: 0, equity: null, peak: null, drawdown_pct: null }), series: [] });
  await page.goto("/live");
  const note = page.getByTestId("equity-new-session");
  await expect(note).toContainText("the monitor service started");
  await expect(note).not.toContainText("New session");
});

test("closing the socket stops the live tail and says there is no new data", async ({ page }) => {
  const now = Math.floor(Date.now() / 1000);
  const h = await setup(page, { equity: equitySummary({ generation: 1, points: 2, equity: 10000, peak: 10000, drawdown_pct: 0, max_drawdown_pct: 0 }), series: [[now - 30, 10000, 0], [now - 25, 10000, 0]] });
  await page.goto("/live");
  const eq = page.getByTestId("live-equity-chart");
  await expect(eq).toHaveAttribute("data-points", "3");
  await expect(page.getByTestId("equity-no-new-data")).toHaveCount(0);
  await h.sockets[0].close();
  await expect(eq).toHaveAttribute("data-points", "2");
  await expect(page.getByTestId("equity-no-new-data")).toContainText("No new data since");
});
