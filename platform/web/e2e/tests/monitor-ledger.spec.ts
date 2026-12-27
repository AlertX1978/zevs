// Patch D53: strategy runs and the "Strategy ledger" block of the Monitor. A run is one deployment's time on the node inside one
// paper session. The live "P&L per strategy" block shows the running strategies (a stopped one with an open position stays,
// marked "stopping"), names the running total and the whole-session total apart, and the ended runs are listed in the
// ledger: newest first, filtered by coin and text, runs without a fill behind a switch, "Show more", totals, and a detail
// with the closed positions (the Position history columns), fills, events and the P&L curve. After a restart the live
// blocks say where the earlier history is. /api, /monitor/api/* and the /monitor/ws WebSocket are mocked.

import { expect, test, type Page, type WebSocketRoute } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const T0 = 1_800_000_000;
const SID = "1799990000-pe1abcde";
const SID_OLD = "1799900000-pe1abcde";
const LIVE = "1799999000-pe1abcde";

const status = { environment: "demo", paper: true, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 };
const money = (amount: string, currency = "USDT") => ({ amount, currency });
const figs = (realized: string, fees = "1.925") => ({ USDT: { realized, unrealized: "0.0000", total: realized, fees } });

let counter = 0;
const run = (over: Record<string, unknown> = {}) => {
  counter += 1;
  return {
    id: counter.toString(16).padStart(16, "0"),
    session: SID,
    strategy_id: `GraphStrategy-a${counter}`,
    deployment_id: `dep-${counter}`,
    name: "SOL Momentum",
    version: 7,
    instrument_id: SOL,
    started_at: T0 - 7200 - counter * 100,
    ended_at: T0 - 3600 - counter * 100,
    duration_s: 3600 - 0,
    ended_by: "stopped",
    replaced_by: null,
    approx: false,
    shared: false,
    source: "live",
    idle: false,
    open_positions: 0,
    unpriced_positions: 0,
    fills: 4,
    trades: 2,
    wins: 1,
    losses: 1,
    win_rate: 0.5,
    currencies: figs("12.5"),
    open_at_end: [],
    sids: [`GraphStrategy-a${counter}`],
    keys: [`GraphStrategy-a${counter}@dep-${counter}`],
    ...over,
  };
};
const totals = (runs: number, trades: number, wins: number, losses: number, realized: string, fees: string) => ({ runs, fills: trades * 2, trades, wins, losses, win_rate: trades ? wins / trades : null, realized: { USDT: realized }, total: { USDT: realized }, fees: { USDT: fees } });
const pageBody = (runs: unknown[], over: Record<string, unknown> = {}) => ({
  ledger: "runs",
  ready: true,
  paper: true,
  runs,
  total: runs.length,
  idle_hidden: 0,
  totals: totals(runs.length, runs.length * 2, runs.length, runs.length, "25.000000", "3.850000"),
  coins: [SOL, ETH],
  stored: runs.length,
  capacity: 2000,
  limit: 50,
  offset: 0,
  paper_session: { sid: LIVE, started_at: T0 - 100, previous: null, has_earlier: true },
  ...over,
});

const closedRow = {
  id: `${SOL}-GraphStrategy-a1:c1`,
  position_id: `${SOL}-GraphStrategy-a1`,
  instrument_id: SOL,
  strategy_id: "GraphStrategy-a1",
  deployment_id: "dep-1",
  side: "LONG",
  quantity: "10",
  avg_px_open: "150.1",
  avg_px_close: "151.6",
  ts_opened: T0 - 5000,
  ts_closed: T0 - 4900,
  duration_s: 100,
  realized_pnl: money("14.2"),
  fees: money("0.3"),
  return_pct: "0.9461",
  exit_reason: null,
};
const detailBody = (r: Record<string, unknown>, over: Record<string, unknown> = {}) => ({
  ledger: "run",
  run: r,
  available: true,
  reason: null,
  positions: [closedRow],
  positions_total: 1,
  fills: [{ k: "fill", ts: T0 - 5000, eid: "f1", instrument_id: SOL, side: "BUY", qty: "10", px: "150.1", fee: money("0.15"), strategy_id: r.strategy_id }],
  fills_total: 1,
  events: [{ k: "order", ts: T0 - 5001, eid: "o1", event: "Accepted", instrument_id: SOL, side: "BUY", qty: "10", status: "ACCEPTED", strategy_id: r.strategy_id }],
  events_total: 1,
  curve: { key: `${r.strategy_id}@${r.deployment_id}`, currency: "USDT", points: [[T0 - 5000, 0], [T0 - 4900, 14.2], [T0 - 4800, 14.2]] },
  truncated: false,
  skipped: 0,
  ...over,
});

const baseSnapshot = (over: Record<string, unknown> = {}) => ({
  type: "snapshot",
  status,
  instruments: { [BTC]: { instrument_id: BTC, quote: { bid: "51207.1", ask: "51207.2", ts: T0 }, mid: "51207.15", spread: "0.1", spread_bps: 0.01, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0, 51207.15]] } },
  accounts: [{ account_id: "BYBIT-PAPER-001", account_type: "MARGIN", source: "stream", updated: T0, balances: [{ currency: "USDT", total: "10000", locked: "0", free: "10000" }] }],
  positions: [],
  orders: [],
  events: [],
  ...over,
});

interface Harness {
  ws: WebSocketRoute[];
  pageCalls: URLSearchParams[];
  detailCalls: string[];
  errors: string[];
  send: (msg: unknown) => void;
}
type Options = {
  snapshot?: Record<string, unknown>;
  ledger?: (q: URLSearchParams) => { status: number; body: unknown };
  detail?: (sid: string, id: string) => { status: number; body: unknown };
  sessions?: unknown[];
};

async function setup(page: Page, opts: Options = {}): Promise<Harness> {
  const h: Harness = { ws: [], pageCalls: [], detailCalls: [], errors: [], send: (m) => h.ws.at(-1)?.send(JSON.stringify(m)) };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  await page.route("**/monitor/api/paper-sessions**", (route) => {
    const url = new URL(route.request().url());
    expect(route.request().method(), "read-only: GET only").toBe("GET");
    const reply = (a: { status: number; body: unknown }) => route.fulfill({ status: a.status, contentType: "application/json", body: JSON.stringify(a.body) });
    if (url.pathname === "/monitor/api/paper-sessions") {
      if (url.searchParams.get("ledger") === "runs") {
        h.pageCalls.push(url.searchParams);
        return reply(opts.ledger ? opts.ledger(url.searchParams) : { status: 200, body: { sessions: [], max_sessions: 30 } });
      }
      return reply({ status: 200, body: { sessions: opts.sessions ?? [], max_sessions: 30 } });
    }
    const sid = url.pathname.split("/").pop() ?? "";
    const id = url.searchParams.get("run");
    if (id) {
      h.detailCalls.push(`${sid}:${id}`);
      return reply(opts.detail ? opts.detail(sid, id) : { status: 404, body: {} });
    }
    return reply({ status: 404, body: {} });
  });
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => {
    h.ws.push(ws);
    ws.send(JSON.stringify(baseSnapshot(opts.snapshot)));
  });
  return h;
}

const ledger = (page: Page) => page.getByTestId("strategy-ledger");
const rows = (page: Page) => ledger(page).getByTestId("ledger-row");
const cell = (page: Page, row: number, col: number) => rows(page).nth(row).locator("td").nth(col);

// ---- the ledger block -------------------------------------------------------------------------------------------------

test("the ledger lists the ended runs newest first with every column and the words of how each ended", async ({ page }) => {
  counter = 0;
  const runs = [
    run({ started_at: T0 - 3700, ended_at: T0 - 100, ended_by: "stopped" }),
    run({ ended_at: T0 - 200, ended_by: "replaced", replaced_by: "SOL Trend v1", instrument_id: ETH, name: "ETH Mean", version: 3, currencies: figs("-7.25"), trades: 3, wins: 1, losses: 2, win_rate: 1 / 3 }),
    run({ ended_at: T0 - 300, ended_by: "node_restart", open_at_end: [{ position_id: "P-1", instrument_id: SOL, side: "LONG", quantity: "1", avg_px_open: "150", close_px: "151", pnl: money("1"), source: "estimate" }] }),
    run({ ended_at: T0 - 400, ended_by: "paper_reset", approx: true }),
    run({ ended_at: T0 - 500, ended_by: "mode_switch" }),
  ];
  await setup(page, { ledger: () => ({ status: 200, body: pageBody(runs) }) });
  await page.goto("/live");
  await expect(ledger(page).getByRole("heading", { name: /Strategy ledger/ })).toBeVisible();
  await expect(rows(page)).toHaveCount(5);
  const heads = (await ledger(page).locator("thead th").allTextContents()).map((t) => t.trim());
  expect(heads.slice(0, 10)).toEqual(["Strategy", "Coin", "Started", "Ended", "Duration", "How it ended", "Trades", "Win rate", "Realized P&L", "Fees"]);
  await expect(cell(page, 0, 0)).toContainText("SOL Momentum v7");
  await expect(cell(page, 0, 1)).toHaveText("SOLUSDT");
  await expect(cell(page, 0, 2)).toHaveText(/^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$/);
  await expect(cell(page, 0, 4)).toHaveText("1h 00m");
  await expect(cell(page, 0, 5)).toHaveText("You stopped it");
  await expect(cell(page, 0, 6)).toHaveText("2");
  await expect(cell(page, 0, 7)).toHaveText("50%");
  await expect(cell(page, 0, 8)).toHaveText("+12.50 USDT");
  await expect(cell(page, 0, 8)).toHaveClass(/pos/);
  await expect(cell(page, 0, 9)).toHaveText("1.9250 USDT");
  await expect(cell(page, 1, 0)).toContainText("ETH Mean v3");
  await expect(cell(page, 1, 5)).toHaveText("Replaced by SOL Trend v1");
  await expect(cell(page, 1, 8)).toHaveText("-7.25 USDT");
  await expect(cell(page, 1, 8)).toHaveClass(/neg/);
  await expect(cell(page, 2, 5)).toContainText("Session ended: node restarted");
  await expect(cell(page, 2, 5)).toContainText("1 open at end");
  await expect(cell(page, 3, 5)).toHaveText("Session ended: paper account reset");
  await expect(cell(page, 3, 2)).toContainText("~"); // an approximate time says so
  await expect(cell(page, 4, 5)).toHaveText("Session ended: mode switched");
  await expect(page.getByTestId("ledger-footer")).toHaveText("5 runs · 10 trades · 5 won · 5 lost · win rate 50% · realized +25 USDT · fees 3.85 USDT");
  await expect(page.getByTestId("ledger-note")).toContainText("All 5 runs are shown.");
  await expect(page.getByTestId("ledger-note")).toContainText("The ledger keeps the last 2000 runs");
});

test("runs without a fill are hidden until the switch is on", async ({ page }) => {
  counter = 0;
  const traded = run();
  const idle = run({ idle: true, fills: 0, trades: 0, wins: 0, losses: 0, win_rate: null, currencies: {} });
  const h = await setup(page, {
    ledger: (q) => (q.get("idle") === "1" ? { status: 200, body: pageBody([traded, idle], { total: 2 }) } : { status: 200, body: pageBody([traded], { idle_hidden: 9 }) }),
  });
  await page.goto("/live");
  await expect(rows(page)).toHaveCount(1);
  await expect(ledger(page).getByTestId("ledger-idle")).not.toBeChecked();
  await expect(ledger(page)).toContainText("Show runs without a fill (9)");
  await expect(page.getByTestId("ledger-note")).toContainText("9 without a fill are hidden");
  await ledger(page).getByTestId("ledger-idle").check();
  await expect(rows(page)).toHaveCount(2);
  await expect(rows(page).nth(1)).toContainText("no fills");
  expect(h.pageCalls.at(-1)?.get("idle")).toBe("1");
  expect(h.pageCalls[0].get("idle")).toBeNull();
});

test("the coin and the strategy text filters are sent to the dashboard and the totals follow", async ({ page }) => {
  counter = 0;
  const sol = run();
  const eth = run({ instrument_id: ETH, name: "ETH Mean", currencies: figs("3") });
  const h = await setup(page, {
    ledger: (q) => {
      const coin = q.get("instrument_id");
      const text = q.get("q");
      let list = [sol, eth];
      if (coin) list = list.filter((r) => r.instrument_id === coin);
      if (text) list = list.filter((r) => `${r.name}`.toLowerCase().includes(text.toLowerCase()));
      return { status: 200, body: pageBody(list, { totals: totals(list.length, list.length * 2, list.length, list.length, list.length === 1 ? (list[0] === sol ? "12.500000" : "3.000000") : "15.500000", "1.925000") }) };
    },
  });
  await page.goto("/live");
  await expect(rows(page)).toHaveCount(2);
  await expect(ledger(page).getByTestId("ledger-coin").locator("option")).toHaveText(["All coins", "SOLUSDT", "ETHUSDT"]);
  await ledger(page).getByTestId("ledger-coin").selectOption(ETH);
  await expect(rows(page)).toHaveCount(1);
  await expect(cell(page, 0, 0)).toContainText("ETH Mean");
  expect(h.pageCalls.at(-1)?.get("instrument_id")).toBe(ETH);
  await expect(page.getByTestId("ledger-footer")).toContainText("realized +3 USDT");
  await ledger(page).getByTestId("ledger-coin").selectOption("");
  await expect(rows(page)).toHaveCount(2);
  await ledger(page).getByTestId("ledger-text").fill("momentum");
  await expect(rows(page)).toHaveCount(1);
  await expect(cell(page, 0, 0)).toContainText("SOL Momentum");
  expect(h.pageCalls.at(-1)?.get("q")).toBe("momentum");
  await ledger(page).getByTestId("ledger-text").fill("nothing like this");
  await expect(page.getByTestId("ledger-empty")).toHaveText("No ended run matches the filter.");
});

test("Show more pages through the dashboard with the number of runs loaded, and the totals count them all", async ({ page }) => {
  counter = 0;
  const all = Array.from({ length: 7 }, (_, i) => run({ ended_at: T0 - 100 * (i + 1) }));
  const h = await setup(page, {
    ledger: (q) => {
      const off = Number(q.get("offset"));
      const lim = Number(q.get("limit"));
      return { status: 200, body: pageBody(all.slice(off, off + 3), { total: 7, limit: lim, offset: off, totals: totals(7, 14, 7, 7, "87.500000", "13.475000") }) };
    },
  });
  await page.goto("/live");
  await expect(rows(page)).toHaveCount(3);
  await expect(page.getByTestId("ledger-note")).toContainText("3 of 7 runs are loaded; the totals count all 7.");
  await expect(page.getByTestId("ledger-footer")).toContainText("7 runs");
  await page.getByTestId("ledger-more").click();
  await expect(rows(page)).toHaveCount(6);
  expect(h.pageCalls.at(-1)?.get("offset")).toBe("3");
  await page.getByTestId("ledger-more").click();
  await expect(rows(page)).toHaveCount(7);
  await expect(page.getByTestId("ledger-more")).toHaveCount(0);
  await expect(page.getByTestId("ledger-note")).toContainText("All 7 runs are shown.");
});

test("a run opens to its closed positions with the Position history columns, fills, events and curve", async ({ page }) => {
  counter = 0;
  const r = run({ strategy_id: "GraphStrategy-a1", deployment_id: "dep-1", open_at_end: [{ position_id: "P-1", instrument_id: SOL, side: "LONG", quantity: "1", avg_px_open: "150", close_px: "151", pnl: money("1"), source: "node_paper_state" }], ended_by: "node_restart", approx: true });
  const h = await setup(page, { ledger: () => ({ status: 200, body: pageBody([r]) }), detail: () => ({ status: 200, body: detailBody(r) }) });
  await page.goto("/live");
  await ledger(page).getByTestId("ledger-toggle").click();
  await expect(ledger(page).getByTestId("ledger-detail")).toBeVisible();
  await expect.poll(() => h.detailCalls).toEqual([`${SID}:${r.id}`]);
  await expect(page.getByTestId("ledger-ended-detail")).toContainText("Session ended: node restarted. A position was still open and closed by the restart at the last mark price.");
  await expect(page.getByTestId("ledger-approx-note")).toContainText("Approximate");
  await expect(page.getByTestId("ledger-open-at-end")).toContainText("price from the node's paper state");
  const positions = page.getByTestId("ledger-positions");
  const heads = (await positions.locator("thead th").allTextContents()).map((t) => t.replace(/[▲▼]/g, "").trim());
  expect(heads).toEqual(["Closed", "Coin", "Strategy", "Side", "Qty", "Entry", "Exit", "Duration", "Result", "Fees", "Return %", "Exit reason"]);
  await expect(positions.locator("tbody tr").first().locator("td").nth(8)).toHaveText("+14.2 USDT");
  await expect(page.getByTestId("ledger-positions-footer")).toContainText("1 closed · 1 won · 0 lost");
  await page.getByRole("button", { name: /^Fills \(1\)/ }).click();
  await expect(ledger(page).getByTestId("ledger-detail")).toContainText("150.1");
  await page.getByRole("button", { name: /^Orders and events \(1\)/ }).click();
  await expect(ledger(page).getByTestId("ledger-detail")).toContainText("Accepted");
  await page.getByRole("button", { name: "P&L curve" }).click();
  await expect(page.getByTestId("ledger-curve")).toBeVisible();
  await ledger(page).getByTestId("ledger-toggle").click();
  await expect(ledger(page).getByTestId("ledger-detail")).toHaveCount(0);
});

test("a run whose session was pruned says so plainly instead of showing empty tables", async ({ page }) => {
  counter = 0;
  const r = run();
  const idle = run({ idle: true, fills: 0, trades: 0, wins: 0, losses: 0, win_rate: null, currencies: {} });
  await setup(page, {
    ledger: () => ({ status: 200, body: pageBody([r, idle]) }),
    detail: (_sid, id) => ({ status: 200, body: detailBody(id === r.id ? r : idle, { available: false, reason: id === r.id ? "removed" : "idle", positions: [], fills: [], events: [], curve: null, positions_total: 0, fills_total: 0, events_total: 0 }) }),
  });
  await page.goto("/live");
  await rows(page).nth(0).getByTestId("ledger-toggle").click();
  await expect(page.getByTestId("ledger-detail-unavailable")).toContainText("no longer stored (the dashboard keeps the details of the 30 newest sessions)");
  await expect(ledger(page).locator("table.tbl").nth(1)).toHaveCount(0);
  await rows(page).nth(1).getByTestId("ledger-toggle").click();
  await expect(page.getByTestId("ledger-detail-unavailable").last()).toContainText("did not trade");
});

test("a run the dashboard no longer knows, and an unreadable answer, are said and the page keeps working", async ({ page }) => {
  counter = 0;
  const r = run();
  const h = await setup(page, { ledger: () => ({ status: 200, body: pageBody([r]) }), detail: () => ({ status: 404, body: { error: "not_found" } }) });
  await page.goto("/live");
  await ledger(page).getByTestId("ledger-toggle").click();
  await expect(page.getByTestId("ledger-detail-gone")).toBeVisible();
  expect(h.errors).toEqual([]);
});

test("a dashboard without the ledger (404 or the plain session list) is said, and the block explains paper mode only elsewhere", async ({ page }) => {
  await setup(page, { ledger: () => ({ status: 404, body: {} }) });
  await page.goto("/live");
  await expect(page.getByTestId("ledger-unavailable")).toHaveText("This dashboard does not provide the strategy ledger yet (it needs to be updated).");
  await expect(ledger(page).getByTestId("ledger-filters")).toHaveCount(0);
});

test("an older dashboard that answers the plain list of sessions is taken for one without the ledger", async ({ page }) => {
  await setup(page); // no `ledger` handler: the mock answers { sessions: [], max_sessions: 30 }
  await page.goto("/live");
  await expect(page.getByTestId("ledger-unavailable")).toBeVisible();
});

test("outside paper mode the page has no ledger, and a layout that holds the block says it is paper only and asks for nothing", async ({ page }) => {
  const h = await setup(page, { snapshot: { status: { ...status, environment: "testnet", paper: false } } });
  await withLayouts(page, [WITH]);
  await page.goto("/live");
  await expect(page.getByTestId("monitor-grid").locator('[data-panel-id="ledger"]')).toBeVisible();
  await expect(page.getByTestId("ledger-off")).toContainText("paper mode only");
  expect(h.pageCalls).toEqual([]);
});

test("on the plain page outside paper mode there is no ledger block at all", async ({ page }) => {
  await setup(page, { snapshot: { status: { ...status, environment: "testnet", paper: false } } });
  await page.goto("/live");
  await expect(page.getByRole("heading", { name: "Orders", exact: true })).toBeVisible();
  await expect(page.getByTestId("strategy-ledger")).toHaveCount(0);
});

test("an empty ledger says when a run appears here", async ({ page }) => {
  await setup(page, { ledger: () => ({ status: 200, body: pageBody([]) }) });
  await page.goto("/live");
  await expect(page.getByTestId("ledger-empty")).toContainText("A run appears here when you stop a deployment");
});

test("the list asks again when a run ends in the live session", async ({ page }) => {
  counter = 0;
  const first = run();
  const second = run({ ended_at: T0 - 50 });
  let phase = 0;
  const h = await setup(page, {
    snapshot: { strategy_pnl: pnlTable({ ended_runs: 0 }) },
    ledger: () => ({ status: 200, body: pageBody(phase === 0 ? [first] : [second, first]) }),
  });
  await page.goto("/live");
  await expect(rows(page)).toHaveCount(1);
  const calls = h.pageCalls.length;
  phase = 1;
  h.send({ type: "update", status, instruments: {}, accounts: [], positions: [], orders: [], removed: { positions: [], orders: [] }, events: [], strategy_pnl: pnlTable({ ended_runs: 1 }) });
  await expect(rows(page)).toHaveCount(2);
  expect(h.pageCalls.length).toBeGreaterThan(calls);
});

// ---- the live P&L block ----------------------------------------------------------------------------------------------

const strategies = {
  "GraphStrategy-b1": { name: "BTC Trend", version: 2, deployment_id: "dep-b", instrument_id: BTC },
  "GraphStrategy-s1": { name: "SOL Momentum", version: 7, deployment_id: "dep-s", instrument_id: SOL },
};
const pnlRow = (sid: string, dep: string, name: string, inst: string, realized: string, over: Record<string, unknown> = {}) => ({
  key: `${sid}@${dep}`,
  strategy_id: sid,
  deployment_id: dep,
  name,
  version: 2,
  instrument_id: inst,
  open_positions: 0,
  unpriced_positions: 0,
  fills: 2,
  trades: 1,
  wins: 1,
  losses: 0,
  win_rate: 1,
  currencies: figs(realized),
  run_state: "running",
  ...over,
});
function pnlTable(over: Record<string, unknown> = {}) {
  const rowsList = (over.strategies as unknown[] | undefined) ?? [pnlRow("GraphStrategy-b1", "dep-b", "BTC Trend", BTC, "5.0000")];
  const ended = Number(over.ended_runs ?? 0);
  const one = { open_positions: 0, unpriced_positions: 0, fills: 2, trades: 1, wins: 1, losses: 0, win_rate: 1, currencies: figs("5.0000") };
  const session = { ...one, fills: 2 + ended * 4, trades: 1 + ended * 2, wins: 1 + ended, losses: ended, win_rate: 0.5, currencies: figs(String(5 + ended * 12.5)) };
  return { generation: 1, paper: true, scope: "session", since: T0 - 1000, currency: "USDT", deployments: [], combined: one, series: [], truncated: false, server_time: T0, session, ended_runs: ended, ...over, strategies: rowsList };
}

test("the P&L block shows the running strategies, names the running total and the whole session apart, and keeps a stopping row", async ({ page }) => {
  await setup(page, {
    ledger: () => ({ status: 200, body: pageBody([]) }),
    snapshot: {
      strategies,
      strategy_pnl: pnlTable({
        ended_runs: 2,
        strategies: [pnlRow("GraphStrategy-b1", "dep-b", "BTC Trend", BTC, "5.0000"), pnlRow("GraphStrategy-s1", "dep-s", "SOL Momentum", SOL, "0.0000", { open_positions: 1, run_state: "stopping" })],
      }),
    },
  });
  await page.goto("/live");
  const block = page.getByTestId("pnl-panel");
  await expect(block.getByTestId("pnl-row")).toHaveCount(2);
  await expect(block.getByTestId("pnl-stopping")).toHaveCount(1);
  await expect(block.getByTestId("pnl-stopping")).toHaveAttribute("title", /still has an open position/);
  await expect(block.getByTestId("pnl-row").nth(1)).toContainText("stopping");
  await expect(block.getByTestId("pnl-combined")).toContainText("Running strategies");
  await expect(block.getByTestId("pnl-session-total")).toContainText("Whole session, including 2 ended runs");
  await expect(block.getByTestId("pnl-session-total").getByTestId("pnl-total")).toHaveText("+30.00 USDT");
  await expect(block.getByTestId("pnl-note")).toContainText("listed in Strategy ledger");
});

test("with no ended run the block is as before: one combined row", async ({ page }) => {
  await setup(page, { snapshot: { strategies, strategy_pnl: pnlTable({ ended_runs: 0 }) } });
  await page.goto("/live");
  const block = page.getByTestId("pnl-panel");
  await expect(block.getByTestId("pnl-combined")).toContainText("Combined (all strategies)");
  await expect(block.getByTestId("pnl-session-total")).toHaveCount(0);
});

test("when every strategy ended the block says no strategy is running and where they went", async ({ page }) => {
  await setup(page, { snapshot: { strategies, strategy_pnl: pnlTable({ ended_runs: 3, strategies: [] }) } });
  await page.goto("/live");
  await expect(page.getByTestId("pnl-empty")).toContainText("No strategy is running. The 3 runs of this session that ended are in Strategy ledger");
});

test("a stopped strategy's row leaves the block with the next update, and the ledger gets it", async ({ page }) => {
  const both = [pnlRow("GraphStrategy-b1", "dep-b", "BTC Trend", BTC, "5.0000"), pnlRow("GraphStrategy-s1", "dep-s", "SOL Momentum", SOL, "12.5000")];
  const h = await setup(page, { ledger: () => ({ status: 200, body: pageBody([]) }), snapshot: { strategies, strategy_pnl: pnlTable({ strategies: both }) } });
  await page.goto("/live");
  await expect(page.getByTestId("pnl-panel").getByTestId("pnl-row")).toHaveCount(2);
  h.send({ type: "update", status, instruments: {}, accounts: [], positions: [], orders: [], removed: { positions: [], orders: [] }, events: [], strategy_pnl: pnlTable({ ended_runs: 1, strategies: [both[0]] }) });
  await expect(page.getByTestId("pnl-panel").getByTestId("pnl-row")).toHaveCount(1);
  await expect(page.getByTestId("pnl-panel").getByTestId("pnl-session-total")).toBeVisible();
});

// ---- after a restart: where the history is ----------------------------------------------------------------------------

const session = (reason: string | null, over: Record<string, unknown> = {}) => ({ sid: LIVE, started_at: Date.now() / 1000 - 120, previous: reason ? { ended_at: Date.now() / 1000 - 130, reason } : null, has_earlier: true, ...over });
const clock = (page: Page, ts: number) => page.evaluate((t) => { const d = new Date(t * 1000); return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`; }, ts);

test("the live blocks that start empty say a new paper session began, why, and where the earlier history is", async ({ page }) => {
  const info = session("node_restart");
  await setup(page, { snapshot: { paper_session: info, strategy_pnl: pnlTable({ strategies: [] }), position_history: { generation: 1, trading_epoch: "demo:p:1", total: 0, dropped: 0, capacity: 1000, rows: [], cut: false } } });
  await page.goto("/live");
  const hhmm = await clock(page, info.started_at);
  const line = `A new paper session started at ${hhmm} because the node was restarted. Earlier history is in Strategy ledger and Previous paper sessions.`;
  for (const id of ["pnl-panel", "position-history"]) await expect(page.getByTestId(id).getByTestId("new-session-note")).toHaveText(line);
  await expect(page.getByRole("heading", { name: "Orders", exact: true }).locator("xpath=ancestor::section").getByTestId("new-session-note")).toHaveText(line);
  await expect(page.getByRole("heading", { name: "Events", exact: true }).locator("xpath=ancestor::section").getByTestId("new-session-note")).toHaveText(line);
});

test("the line says a reset when the paper account was reset, and nothing about why when it is not known", async ({ page }) => {
  await setup(page, { snapshot: { paper_session: session("paper_reset") } });
  await page.goto("/live");
  await expect(page.getByTestId("new-session-note").first()).toContainText("because the paper account was reset");
  const second = await page.context().newPage();
  await mockApi(second);
  await second.route("**/monitor/api/paper-sessions**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ sessions: [], max_sessions: 30 }) }));
  await second.routeWebSocket(/\/monitor\/ws$/, (ws) => ws.send(JSON.stringify(baseSnapshot({ paper_session: session(null) }))));
  await second.goto("/live");
  const note = second.getByTestId("new-session-note").first();
  await expect(note).toContainText("A new paper session started at");
  await expect(note).not.toContainText("because");
});

test("an old session whose block has rows shows no line, and a dashboard without the session shows none at all", async ({ page }) => {
  const old = session("node_restart", { started_at: Date.now() / 1000 - 3 * 3600 });
  const ev = { ts: T0, kind: "order", event: "Accepted", instrument_id: BTC, side: "BUY", quantity: "1", price: "1", status: "ACCEPTED", strategy_id: null };
  await setup(page, { snapshot: { paper_session: old, events: [ev] } });
  await page.goto("/live");
  const eventsBlock = page.getByRole("heading", { name: "Events", exact: true }).locator("xpath=ancestor::section");
  await expect(eventsBlock).toBeVisible();
  await expect(page.getByTestId("strategy-ledger")).toBeVisible();
  await expect(eventsBlock.getByTestId("new-session-note")).toHaveCount(0); // it has a row and the session is old
  await expect(page.getByRole("heading", { name: "Orders", exact: true }).locator("xpath=ancestor::section").getByTestId("new-session-note")).toHaveCount(1); // empty block
  const plain = await page.context().newPage();
  await mockApi(plain);
  await plain.routeWebSocket(/\/monitor\/ws$/, (ws) => ws.send(JSON.stringify(baseSnapshot())));
  await plain.goto("/live");
  await expect(plain.getByRole("heading", { name: "Orders", exact: true })).toBeVisible();
  await expect(plain.getByTestId("new-session-note")).toHaveCount(0);
});

test("outside paper mode there is no line", async ({ page }) => {
  await setup(page, { snapshot: { status: { ...status, environment: "testnet", paper: false }, paper_session: session("node_restart") } });
  await page.goto("/live");
  await expect(page.getByRole("heading", { name: "Orders", exact: true })).toBeVisible();
  await expect(page.getByTestId("new-session-note")).toHaveCount(0);
});

// ---- the ledger and Previous paper sessions point at each other -----------------------------------------------------------

const prevSession = {
  sid: SID,
  epoch: "demo:pe1:1799990000",
  started_at: T0 - 20_000,
  ended_at: T0 - 10_000,
  end_reason: "node_restart",
  end_detected_late: false,
  strategies: ["GraphStrategy-a1"],
  fills: 3,
  trades: 1,
  realized_pnl: { USDT: "23.075" },
  fees: { USDT: "5.775" },
  start_balance: null,
  end_balance: null,
  end_equity: null,
  closed_by_restart: [],
  end_estimated: false,
  truncated: false,
  records: 9,
};
const sessionDetail = { session: prevSession, fills: [], trades: [], events: [], events_total: 0, equity: null, strategy_pnl_series: null };

test("a ledger row opens its session in Previous paper sessions, and the session lists its runs", async ({ page }) => {
  counter = 0;
  const r = run();
  const olderSession = run({ session: SID_OLD });
  await setup(page, {
    sessions: [prevSession],
    ledger: (q) => ({ status: 200, body: q.get("session") ? pageBody([r]) : pageBody([r, olderSession]) }),
    detail: (_s, id) => ({ status: 200, body: detailBody(id === r.id ? r : olderSession) }),
  });
  await page.route(`**/monitor/api/paper-sessions/${SID}`, (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(sessionDetail) }));
  await page.goto("/live");
  await expect(rows(page)).toHaveCount(2);
  await rows(page).nth(0).getByTestId("ledger-toggle").click();
  await ledger(page).getByTestId("ledger-open-session").click();
  await expect(page.getByTestId("paper-session-detail")).toBeVisible();
  await expect(page.getByTestId("paper-session-runs")).toContainText("SOL Momentum v7");
  await expect(page.getByTestId("paper-session-runs")).toContainText("You stopped it");
  // a run of a session that is not in the list says so
  await rows(page).nth(1).getByTestId("ledger-toggle").click();
  await ledger(page).getByTestId("ledger-open-session").last().click();
  await expect(page.getByTestId("ledger-session-note")).toContainText("not in Previous paper sessions");
});

test("a run of the live session says so instead of linking", async ({ page }) => {
  counter = 0;
  const r = run({ session: LIVE });
  await setup(page, { ledger: () => ({ status: 200, body: pageBody([r]) }), detail: () => ({ status: 200, body: detailBody(r) }) });
  await page.goto("/live");
  await ledger(page).getByTestId("ledger-toggle").click();
  await expect(page.getByTestId("ledger-session-live")).toBeVisible();
  await expect(ledger(page).getByTestId("ledger-open-session")).toHaveCount(0);
});

// ---- layouts ------------------------------------------------------------------------------------------------------------------------

interface PanelDoc { id: string; kind: string; x: number; y: number; w: number; h: number }
interface Saved { id: string; name: string; is_default: boolean; created_at: number; updated_at: number; spec: { version: number; panels: PanelDoc[] } }
const infoDoc = (kind: string, y: number, h = 9): PanelDoc => ({ id: kind, kind, x: 0, y, w: 12, h });
// a version 2 layout saved before the ledger (and Position history) existed
const OLD: Saved = { id: "00000000-0000-4000-8000-0000000000c1", name: "Mine", is_default: true, created_at: T0, updated_at: T0, spec: { version: 2, panels: [infoDoc("positions", 0), infoDoc("history", 9), infoDoc("sessions", 21)] } };

// a layout that holds the ledger between Events and Previous paper sessions
const WITH: Saved = { id: "00000000-0000-4000-8000-0000000000c2", name: "With ledger", is_default: true, created_at: T0, updated_at: T0, spec: { version: 2, panels: [infoDoc("events", 0, 11), infoDoc("ledger", 11, 13), infoDoc("sessions", 24, 12)] } };

async function withLayouts(page: Page, layouts: Saved[]): Promise<unknown[]> {
  const writes: unknown[] = [];
  await page.route("**/api/monitor/layouts**", (route) => {
    const req = route.request();
    if (req.method() === "GET") return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ layouts, max_layouts: 50 }) });
    writes.push(req.postDataJSON());
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(layouts[0]) });
  });
  return writes;
}

test("a layout saved before the ledger shows it under its grid with a note, opens as saved and writes nothing", async ({ page }) => {
  await setup(page, { ledger: () => ({ status: 200, body: pageBody([run()]) }) });
  const puts = await withLayouts(page, [OLD]);
  await page.goto("/live");
  await expect(page.getByTestId("monitor-grid").locator('[data-panel-id="sessions"]')).toBeVisible();
  await expect(page.getByTestId("layout-new-panel")).toContainText("Strategy ledger is a new panel that this saved layout does not have yet");
  await expect(page.getByTestId("monitor-left").getByTestId("strategy-ledger")).toBeVisible();
  expect(puts, "opening a layout writes nothing").toEqual([]);
  await page.getByTestId("hide-new-panel").click();
  await expect(page.getByTestId("layout-new-panel")).toHaveCount(0);
  await expect(page.getByTestId("strategy-ledger")).toHaveCount(0);
});

test("a layout that holds the ledger shows it between Events and Previous paper sessions, and it can be folded", async ({ page }) => {
  await setup(page, { ledger: () => ({ status: 200, body: pageBody([run()]) }) });
  await withLayouts(page, [WITH]);
  await page.goto("/live");
  const grid = page.getByTestId("monitor-grid");
  await expect(grid.locator('[data-panel-id="ledger"]')).toBeVisible();
  await expect(page.getByTestId("layout-new-panel")).not.toContainText("Strategy ledger"); // (it has no Position history: that is the late panel it names)
  const ids = await grid.locator("[data-panel-id]").evaluateAll((els) => els.map((e) => e.getAttribute("data-panel-id")));
  expect(ids).toEqual(["events", "ledger", "sessions"]);
  await ledger(page).getByTestId("panel-toggle").click();
  await expect(ledger(page).locator("[data-collapsed='true']").first()).toBeVisible();
});

// ---- the runs of a session in Previous paper sessions -------------------------------------------------------------------

test("a session with more runs than one page says how many are shown, and a failing ledger says the runs could not be loaded", async ({ page }) => {
  counter = 0;
  const r = run();
  let fail = false;
  await setup(page, {
    sessions: [prevSession],
    ledger: (q) => {
      if (!q.get("session")) return { status: 200, body: pageBody([r]) };
      return fail ? { status: 500, body: {} } : { status: 200, body: pageBody([r], { total: 250 }) };
    },
  });
  await page.route(`**/monitor/api/paper-sessions/${SID}`, (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(sessionDetail) }));
  await page.goto("/live");
  await page.getByTestId("paper-session-row").getByRole("button", { name: /Show details/ }).click();
  await expect(page.getByTestId("paper-session-runs")).toBeVisible();
  await expect(page.getByTestId("paper-session-runs-more")).toHaveText("Showing the newest 1 of 250 runs of this session. The others are in Strategy ledger.");
  // the same session again, now with a failing ledger page
  fail = true;
  await page.getByTestId("paper-session-row").getByRole("button", { name: /Hide details/ }).click();
  await page.getByTestId("paper-session-row").getByRole("button", { name: /Show details/ }).click();
  await expect(page.getByTestId("paper-session-runs-error")).toContainText("could not be loaded");
  await expect(page.getByText("does not list the strategy runs")).toHaveCount(0);
});

test("the ledger words a removal, an error, the kill switch and a pause each in its own way", async ({ page }) => {
  counter = 0;
  const runs = [
    run({ ended_by: "removed" }),
    run({ ended_by: "error" }),
    run({ ended_by: "killed" }),
    run({ ended_by: "paused" }),
    run({ ended_by: "stopped" }),
  ];
  await setup(page, { ledger: () => ({ status: 200, body: pageBody(runs) }) });
  await page.goto("/live");
  await expect(rows(page)).toHaveCount(5);
  const words = await rows(page).locator('[data-testid="ledger-ended"]').allTextContents();
  expect(words.map((w) => w.trim())).toEqual(["It was removed from Deployment", "It ended with an error", "It was ended by the kill switch", "It is paused until the node restarts", "You stopped it"]);
});
