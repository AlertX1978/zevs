// Patch D18: "Previous paper sessions" on the Monitor. A paper node run starts from a fresh simulation, so the live
// panels only show the current one; the read-only dashboard keeps a journal of the earlier ones. The panel lists them
// (newest first) in paper mode only, expands one to show its fills, closed trades and events, and says honestly how a
// position that was open at the end was closed. /api, /monitor/api/paper-sessions and the /monitor/ws WebSocket are mocked.

import { expect, test, type Page, type WebSocketRoute } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const T0 = 1_800_000_000;

const status = (paper: boolean, environment = "demo") => ({ environment, paper, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 });
const snapshot = (paper: boolean, environment = "demo") => ({
  type: "snapshot",
  status: status(paper, environment),
  instruments: { [BTC]: { instrument_id: BTC, quote: { bid: "51207.1", ask: "51207.2", ts: T0 }, mid: "51207.15", spread: "0.1", spread_bps: 0.012, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0, 51207.15]] } },
  accounts: [],
  positions: [],
  orders: [],
  events: [],
});

const SID_NEW = "1799990000-pe1abcde";
const SID_OLD = "1799900000-pe1abcde";
const money = (amount: string) => ({ amount, currency: "USDT" });

const sessions = [
  {
    sid: SID_NEW,
    epoch: "demo:pe1:1799990000",
    started_at: T0 - 20_000,
    ended_at: T0 - 10_000,
    end_reason: "node_restart",
    end_detected_late: false,
    strategies: ["GraphStrategy-000"],
    fills: 3,
    trades: 1,
    realized_pnl: { USDT: "23.075" },
    fees: { USDT: "5.775" },
    start_balance: { currency: "USDT", total: "10000", free: "10000", locked: "0", ts: T0 - 19_990 },
    end_balance: { currency: "USDT", total: "9988.150", free: "9988", locked: "0", ts: T0 - 10_010 },
    end_equity: { currency: "USDT", total: "10043.650" },
    closed_by_restart: [{ position_id: "P-9", instrument_id: BTC, strategy_id: "GraphStrategy-000", side: "LONG", quantity: "0.05", avg_px_open: "70000", close_px: "71110", pnl: money("55.5"), source: "node_paper_state", note: "closed by restart at the last mark price" }],
    end_estimated: false,
    truncated: false,
    records: 9,
  },
  {
    sid: SID_OLD,
    epoch: "demo:pe0:1799900000",
    started_at: T0 - 120_000,
    ended_at: T0 - 100_000,
    end_reason: "paper_reset",
    end_detected_late: true,
    strategies: ["ScalpA-001", "ScalpB-002"],
    fills: 2,
    trades: 1,
    realized_pnl: { USDT: "-4.100" },
    fees: { USDT: "3.85" },
    start_balance: { currency: "USDT", total: "10000", free: "10000", locked: "0" },
    end_balance: { currency: "USDT", total: "9995.9", free: "9995.9", locked: "0" },
    end_equity: null,
    closed_by_restart: [{ position_id: "P-3", instrument_id: "ETHUSDT-LINEAR.BYBIT", side: "SHORT", quantity: "1", avg_px_open: "3000", close_px: "2990", pnl: money("10"), source: "estimate", note: "closed by restart at the last mark price" }],
    end_estimated: true,
    truncated: true,
    records: 5000,
  },
];

const detail = {
  session: sessions[0],
  fills: [
    { k: "fill", ts: T0 - 19_000, eid: "f1", instrument_id: BTC, side: "BUY", qty: "0.05", px: "70000", fee: money("1.925"), strategy_id: "GraphStrategy-000", order_id: "O-1" },
    { k: "fill", ts: T0 - 15_000, eid: "f2", instrument_id: BTC, side: "SELL", qty: "0.05", px: "70500", fee: money("1.925"), strategy_id: "GraphStrategy-000", order_id: "O-2" },
  ],
  trades: [{ k: "position", ts: T0 - 15_000, eid: "p2", event: "PositionClosed", instrument_id: BTC, side: "LONG", qty: "0.05", avg_px_open: "70000", avg_px_close: "70500", realized_pnl: money("23.075"), strategy_id: "GraphStrategy-000" }],
  events: [
    { k: "order", ts: T0 - 19_100, eid: "o1", event: "Accepted", instrument_id: BTC, side: "BUY", qty: "0.05", status: "ACCEPTED", order_id: "O-1" },
    { k: "fill", ts: T0 - 19_000, eid: "f1", instrument_id: BTC, side: "BUY", qty: "0.05", px: "70000" },
    { k: "position", ts: T0 - 15_000, eid: "p2", event: "PositionClosed", instrument_id: BTC, side: "LONG", qty: "0.05", realized_pnl: money("23.075") },
  ],
  events_total: 3,
};

interface Harness {
  listCalls: number;
  detailCalls: string[];
  sockets: WebSocketRoute[];
  errors: string[];
}

type SetupOptions = { paper?: boolean; environment?: string; list?: unknown; listStatus?: number; detailStatus?: number };

async function setup(page: Page, opts: SetupOptions = {}): Promise<Harness> {
  const paper = opts.paper ?? true;
  const h: Harness = { listCalls: 0, detailCalls: [], sockets: [], errors: [] };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  // registered after mockApi: the last matching route wins
  await page.route("**/monitor/api/paper-sessions**", (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    expect(route.request().method(), "read-only: GET only").toBe("GET");
    // Patch D53: the Strategy ledger block asks the same path with ?ledger=runs; this spec is about the list of sessions, so those
    // requests are answered (as by a dashboard without the ledger) and not counted
    // Patch D57: Position history and Orders ask the same path with ?earlier= (answered the same way, not counted)
    if (url.searchParams.has("ledger") || url.searchParams.has("earlier")) return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ sessions: [], max_sessions: 30 }) });
    if (path === "/monitor/api/paper-sessions") {
      h.listCalls++;
      if (opts.listStatus) return route.fulfill({ status: opts.listStatus, contentType: "application/json", body: "{}" });
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ sessions: opts.list ?? sessions, max_sessions: 30 }) });
    }
    const sid = path.split("/").pop() ?? "";
    h.detailCalls.push(sid);
    if (opts.detailStatus) return route.fulfill({ status: opts.detailStatus, contentType: "application/json", body: "{}" });
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(sid === SID_NEW ? detail : { ...detail, session: sessions[1], fills: [], trades: [], events: [], events_total: 0 }) });
  });
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => {
    h.sockets.push(ws);
    ws.send(JSON.stringify(snapshot(paper, opts.environment)));
  });
  return h;
}

const panel = (page: Page) => page.getByTestId("paper-sessions");
const rows = (page: Page) => page.getByTestId("paper-session-row");

test("paper mode: earlier sessions are listed newest first with their summary", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(panel(page).getByRole("heading", { name: /Previous paper sessions/ })).toBeVisible();
  await expect(rows(page)).toHaveCount(2);
  await expect(panel(page).locator("thead th")).toHaveText(["Started", "Ended", "Why it ended", "Strategies", "Trades", "Realized PnL (net of fees)", "End balance", "Max drawdown", ""]);
  const first = rows(page).nth(0);
  await expect(first).toHaveAttribute("data-sid", SID_NEW);
  await expect(first).toContainText("Node restart");
  await expect(first).toContainText("GraphStrategy-000");
  await expect(first).toContainText("+23.075 USDT");
  await expect(first).toContainText("9988.15 USDT");
  await expect(first.locator("td").nth(5)).toHaveClass(/pos/);
  await expect(first).toContainText("1 open at end");
  const second = rows(page).nth(1);
  await expect(second).toContainText("Paper account reset");
  await expect(second).toContainText("ScalpA-001, ScalpB-002");
  await expect(second).toContainText("-4.1 USDT");
  await expect(second.locator("td").nth(5)).toHaveClass(/neg/);
  await expect(second).toContainText("est."); // an estimated close is marked as such in the list
  expect(h.listCalls).toBe(1);
  expect(h.detailCalls, "details load only on demand").toEqual([]);
  expect(h.errors).toEqual([]);
});

test("a session expands to its fills, closed trades, events and how the open position was closed", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(rows(page)).toHaveCount(2);
  await rows(page).nth(0).getByRole("button", { name: /Show details/ }).click();
  const open = page.getByTestId("paper-session-expanded");
  await expect(open).toBeVisible();
  const detailView = page.getByTestId("paper-session-detail");
  await expect(detailView).toContainText("Balance 10000 USDT → 9988.15 USDT");
  await expect(detailView).toContainText("Equity at the end 10043.65 USDT");
  // the position that was open: closed by the restart, with the node's price
  const atEnd = page.getByTestId("paper-session-open-at-end");
  await expect(atEnd).toContainText("closed by the restart at the last mark price");
  await expect(atEnd).toContainText("71110");
  await expect(atEnd).toContainText("55.5 USDT");
  await expect(atEnd).toContainText("price from the node's paper state");
  // fills (the default tab)
  await expect(detailView.locator("tbody tr")).toHaveCount(2 + 1); // 1 open-at-end row + 2 fills
  await expect(detailView.getByRole("button", { name: "Fills (2)" })).toHaveAttribute("aria-pressed", "true");
  await expect(detailView).toContainText("70500");
  // closed trades
  await detailView.getByRole("button", { name: "Closed trades (1)" }).click();
  await expect(detailView).toContainText("23.075 USDT");
  await expect(detailView).toContainText("70000");
  // events
  await detailView.getByRole("button", { name: "Events (3)" }).click();
  await expect(detailView).toContainText("Accepted");
  await expect(detailView).toContainText("PositionClosed");
  expect(h.detailCalls).toEqual([SID_NEW]);
  // hide again
  await rows(page).nth(0).getByRole("button", { name: /Hide details/ }).click();
  await expect(open).toHaveCount(0);
  expect(h.errors).toEqual([]);
});

test("an estimated close and a truncated or late-detected session say so", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await rows(page).nth(1).getByRole("button", { name: /Show details/ }).click();
  const atEnd = page.getByTestId("paper-session-open-at-end");
  await expect(atEnd).toContainText("estimate from the last mark the dashboard saw");
  await expect(page.getByTestId("paper-session-truncated")).toContainText("only the first 5000 events are listed");
  await expect(page.getByTestId("paper-session-detail")).toContainText("it ended while the dashboard was not running");
});

for (const environment of ["testnet", "mainnet"]) {
  test(`outside paper mode (${environment}) the panel is not on the page and nothing is requested`, async ({ page }) => {
    const h = await setup(page, { paper: false, environment });
    await page.goto("/live");
    await expect(page.getByRole("heading", { name: "Monitor" })).toBeVisible();
    await expect(page.getByText("Orders", { exact: true })).toBeVisible(); // the live panels are there
    await expect(panel(page)).toHaveCount(0);
    await expect(page.getByText("Previous paper sessions")).toHaveCount(0);
    expect(h.listCalls).toBe(0);
    expect(h.errors).toEqual([]);
  });
}

test("no earlier sessions: an explanation, not an empty table", async ({ page }) => {
  await setup(page, { list: [] });
  await page.goto("/live");
  await expect(page.getByTestId("paper-sessions-empty")).toContainText("No earlier paper sessions yet");
  await expect(page.getByTestId("paper-sessions-table")).toHaveCount(0);
});

test("an older dashboard (404) does not break the Monitor", async ({ page }) => {
  const h = await setup(page, { listStatus: 404 });
  await page.goto("/live");
  await expect(panel(page)).toContainText("no paper session history yet");
  await expect(page.getByText("Orders", { exact: true })).toBeVisible();
  expect(h.errors).toEqual([]);
});

test("a failing request does not break the Monitor", async ({ page }) => {
  const h = await setup(page, { listStatus: 503 });
  await page.goto("/live");
  await expect(panel(page)).toContainText("could not be loaded");
  await expect(page.getByText("Orders", { exact: true })).toBeVisible();
  expect(h.errors).toEqual([]);
});

test("a session whose details cannot be loaded shows a message", async ({ page }) => {
  await setup(page, { detailStatus: 503 });
  await page.goto("/live");
  await rows(page).nth(0).getByRole("button", { name: /Show details/ }).click();
  await expect(page.getByTestId("paper-session-expanded")).toContainText("Could not load this session");
});

test("Refresh reloads the list, and a restart of the live monitor reloads it too", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(rows(page)).toHaveCount(2);
  expect(h.listCalls).toBe(1);
  await panel(page).getByRole("button", { name: "Refresh" }).click();
  await expect.poll(() => h.listCalls).toBe(2);
  // the monitor socket sends a new snapshot (the node restarted: the live panels start over): the list is read again
  h.sockets[h.sockets.length - 1].send(JSON.stringify(snapshot(true)));
  await expect.poll(() => h.listCalls).toBe(3);
});

test("a session that ended with the restart appears without clicking Refresh", async ({ page }) => {
  const opts: SetupOptions = { list: [] };
  const h = await setup(page, opts);
  await page.goto("/live");
  await expect(page.getByTestId("paper-sessions-empty")).toBeVisible();
  // the node restarts: the monitor starts over at once and asks right away, but the dashboard has not stored the
  // ended session yet (empty answer); it has it a moment later and the panel asks once more by itself
  h.sockets[h.sockets.length - 1].send(JSON.stringify(snapshot(true)));
  await expect.poll(() => h.listCalls).toBe(2);
  await expect(page.getByTestId("paper-sessions-empty")).toBeVisible();
  opts.list = sessions;
  await expect(rows(page)).toHaveCount(2, { timeout: 10_000 });
  expect(h.listCalls).toBe(3);
});
