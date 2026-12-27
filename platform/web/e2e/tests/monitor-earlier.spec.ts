// Patch D57: earlier paper sessions in the Monitor's main blocks. After a node restart the live blocks start empty (a restart is a
// new paper session). In paper mode Position history lists the closed positions of the stored sessions below the live rows and
// Orders their fills, each session under its own dividing line, newest first, a few sessions at a time ("Show more"); P&L per
// strategy gets one extra line, "All paper sessions". One switch ("Show earlier paper sessions", on by default, remembered per
// browser) controls all three. /api, /monitor/api/* (the `earlier=` queries of /monitor/api/paper-sessions included) and the
// /monitor/ws WebSocket are mocked.

import { expect, test, type Page, type WebSocketRoute } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const T0 = 1_800_000_000;
const LIVE = "1799999000-pe1abcde";
const S_A = "1799990000-pe1abcde";
const S_B = "1799900000-pe1abcde";
const S_C = "1799800000-pe1abcde";

const status = { environment: "demo", paper: true, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 };
const money = (amount: string, currency = "USDT") => ({ amount, currency });
const figs = (realized: string, fees = "1.925") => ({ USDT: { realized, unrealized: "0.0000", total: realized, fees } });

const row = (sid: string, n: number, ts: number, pnl: string, over: Record<string, unknown> = {}) => ({
  id: `${SOL}-GraphStrategy-a1:${sid}-${n}`,
  position_id: `${SOL}-GraphStrategy-a1`,
  instrument_id: SOL,
  strategy_id: "GraphStrategy-a1",
  deployment_id: "dep-1",
  side: "LONG",
  quantity: "10",
  avg_px_open: "150.1",
  avg_px_close: "151.6",
  ts_opened: ts - 100,
  ts_closed: ts,
  duration_s: 100,
  realized_pnl: money(pnl),
  fees: null,
  return_pct: "0.9461",
  exit_reason: null,
  ...over,
});
const fill = (sid: string, n: number, ts: number, over: Record<string, unknown> = {}) => ({
  id: `${sid}-f${n}`,
  ts,
  instrument_id: SOL,
  side: "BUY",
  qty: "10",
  px: "150.1",
  fee: money("0.15"),
  strategy_id: "GraphStrategy-a1",
  order_id: `O-${n}`,
  trade_id: `T-${n}`,
  position_id: `${SOL}-GraphStrategy-a1`,
  ...over,
});
const session = (sid: string, started: number, ended: number, over: Record<string, unknown> = {}, rows: unknown[] = []) => ({
  sid,
  started_at: started,
  ended_at: ended,
  started_approx: false,
  ended_late: false,
  end_reason: "node_restart",
  truncated: false,
  fills: 4,
  trades: rows.length,
  records: 9,
  labels: { "GraphStrategy-a1": { name: "SOL Momentum", version: 7, deployment_id: "dep-1", instrument_id: SOL } },
  open_at_end: [],
  open_at_end_total: 0,
  available: true,
  skipped: 0,
  rows_total: rows.length,
  rows,
  ...over,
});

const positionSessions = () => [
  session(S_A, T0 - 20000, T0 - 18000, {}, [row(S_A, 2, T0 - 18100, "-4.2"), row(S_A, 1, T0 - 19000, "14.2")]),
  session(S_B, T0 - 90000, T0 - 80000, { end_reason: "paper_reset", ended_late: true, labels: { "GraphStrategy-a1": { name: "BTC Trend", version: 2, deployment_id: "dep-9", instrument_id: BTC } } }, [row(S_B, 1, T0 - 81000, "1.5", { instrument_id: BTC, position_id: `${BTC}-GraphStrategy-a1` })]),
  session(S_C, T0 - 190000, T0 - 180000, { end_reason: "mode_switch" }, []),
];
const fillSessions = () => [
  session(S_A, T0 - 20000, T0 - 18000, {}, [fill(S_A, 3, T0 - 18100, { side: "SELL", px: "151.6" }), fill(S_A, 2, T0 - 19000, { side: "SELL" }), fill(S_A, 1, T0 - 19100)]),
  session(S_B, T0 - 90000, T0 - 80000, { end_reason: "paper_reset", ended_late: true, labels: { "GraphStrategy-a1": { name: "BTC Trend", version: 2, deployment_id: "dep-9", instrument_id: BTC } } }, [fill(S_B, 1, T0 - 81000, { instrument_id: BTC })]),
  session(S_C, T0 - 190000, T0 - 180000, { end_reason: "mode_switch" }, []),
];
const totals = (over: Record<string, unknown> = {}) => ({
  runs: 4,
  fills: 10,
  trades: 3,
  wins: 2,
  losses: 1,
  win_rate: 2 / 3,
  realized: { USDT: "11.500000" },
  unrealized: { USDT: "0.000000" },
  total: { USDT: "11.500000" },
  fees: { USDT: "0.750000" },
  sessions: 3,
  open_at_end: 0,
  unlisted_runs: 0,
  unlisted_trades: 0,
  without_figures: 0,
  ...over,
});
const info = (sid = LIVE, over: Record<string, unknown> = {}) => ({ sid, started_at: Date.now() / 1000 - 120, previous: { ended_at: Date.now() / 1000 - 130, reason: "node_restart" }, has_earlier: true, ...over });

const strategies = { "GraphStrategy-b1": { name: "BTC Trend", version: 2, deployment_id: "dep-b", instrument_id: BTC } };
const pnlRow = (realized: string) => ({ key: "GraphStrategy-b1@dep-b", strategy_id: "GraphStrategy-b1", deployment_id: "dep-b", name: "BTC Trend", version: 2, instrument_id: BTC, open_positions: 0, unpriced_positions: 0, fills: 2, trades: 1, wins: 1, losses: 0, win_rate: 1, currencies: figs(realized), run_state: "running" });
const pnlTable = () => {
  const one = { open_positions: 0, unpriced_positions: 0, fills: 2, trades: 1, wins: 1, losses: 0, win_rate: 1, currencies: figs("5.0000", "0.4") };
  return { generation: 1, paper: true, scope: "session", since: T0 - 1000, currency: "USDT", deployments: [], combined: one, series: [], truncated: false, server_time: T0, session: one, ended_runs: 0, strategies: [pnlRow("5.0000")] };
};

const baseSnapshot = (over: Record<string, unknown> = {}) => ({
  type: "snapshot",
  status,
  instruments: { [BTC]: { instrument_id: BTC, quote: { bid: "51207.1", ask: "51207.2", ts: T0 }, mid: "51207.15", spread: "0.1", spread_bps: 0.01, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0, 51207.15]] } },
  accounts: [{ account_id: "BYBIT-PAPER-001", account_type: "MARGIN", source: "stream", updated: T0, balances: [{ currency: "USDT", total: "10000", locked: "0", free: "10000" }] }],
  positions: [],
  orders: [],
  events: [],
  strategies,
  paper_session: info(),
  strategy_pnl: pnlTable(),
  position_history: { generation: 1, trading_epoch: "demo:pe:1", total: 0, dropped: 0, capacity: 1000, rows: [], cut: false },
  ...over,
});

interface Harness {
  ws: WebSocketRoute[];
  calls: string[];
  errors: string[];
  send: (msg: unknown) => void;
}
type Reply = { status: number; body: unknown };
type Options = {
  snapshot?: Record<string, unknown>;
  /** the sessions a kind has, newest first (default: the three above); `per` of them in a page */
  sessions?: (kind: "positions" | "fills") => unknown[];
  per?: number;
  totals?: Record<string, unknown>;
  next?: Record<string, unknown>;
  /** the answer to an `earlier=` query (default: served from `sessions`); a dashboard without it answers the plain list */
  answer?: (q: URLSearchParams) => Reply | null;
  plain?: boolean;
};

async function setup(page: Page, opts: Options = {}): Promise<Harness> {
  const h: Harness = { ws: [], calls: [], errors: [], send: (m) => h.ws.at(-1)?.send(JSON.stringify(m)) };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  const reply = (a: Reply) => ({ status: a.status, contentType: "application/json", body: JSON.stringify(a.body) });
  await page.route("**/monitor/api/paper-sessions**", (route) => {
    const url = new URL(route.request().url());
    expect(route.request().method(), "read-only: GET only").toBe("GET");
    const q = url.searchParams;
    const kind = q.get("earlier");
    if (url.pathname !== "/monitor/api/paper-sessions" || !kind) return route.fulfill(reply({ status: 200, body: { sessions: [], max_sessions: 30 } }));
    h.calls.push(`${kind}${q.get("after") ? `>${q.get("after")}` : ""}`);
    if (opts.plain) return route.fulfill(reply({ status: 200, body: { sessions: [], max_sessions: 30 } }));
    const custom = opts.answer?.(q);
    if (custom) return route.fulfill(reply(custom));
    const t = opts.totals ? totals(opts.totals) : totals();
    if (kind === "totals") return route.fulfill(reply({ status: 200, body: { earlier: "totals", ready: true, paper: true, totals: t, paper_session: opts.snapshot?.paper_session ?? info(), server_time: T0 } }));
    const all = (opts.sessions ?? ((k) => (k === "positions" ? positionSessions() : fillSessions())))(kind as "positions" | "fills");
    const after = q.get("after");
    const start = after ? all.findIndex((s) => (s as { sid: string }).sid === after) + 1 : 0;
    const take = all.slice(start, start + (opts.per ?? 2));
    const next = start + take.length < all.length ? (take.at(-1) as { sid: string }).sid : null;
    return route.fulfill(reply({ status: 200, body: { earlier: kind, ready: true, paper: true, sessions: take, next, stored: all.length, skipped: 0, pending: 0, totals: t, paper_session: opts.snapshot?.paper_session ?? info(), server_time: T0, ...opts.next } }));
  });
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => {
    h.ws.push(ws);
    ws.send(JSON.stringify(baseSnapshot(opts.snapshot)));
  });
  return h;
}

const history = (page: Page) => page.getByTestId("position-history");
/** the two lists use the same test ids: the Position history one, and the Orders one */
const pos = (page: Page) => page.getByTestId("earlier-positions");
const sections = (page: Page) => page.getByTestId("earlier-positions").getByTestId("earlier-session");
const ordersBlock = (page: Page) => page.getByRole("heading", { name: "Orders", exact: true }).locator("xpath=ancestor::section");
const unique = (calls: string[]) => [...new Set(calls)];

// ---- Position history ---------------------------------------------------------------------------------------------------

test("earlier sessions are listed below the live session, newest first, each under its own line, with the live columns", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(sections(page)).toHaveCount(2); // a page of two sessions
  const live = (await history(page).locator("table").first().locator("thead th").allTextContents()).map((t) => t.trim());
  const earlier = (await sections(page).first().locator("thead th").allTextContents()).map((t) => t.trim());
  expect(earlier.length).toBeGreaterThan(8);
  const liveCols = ["Closed", "Coin", "Strategy", "Side", "Qty", "Entry", "Exit", "Duration", "Result", "Fees", "Return %", "Exit reason"];
  expect(earlier.map((t) => t.replace(/[▲▼]/g, ""))).toEqual(liveCols);
  expect(live.length === 0 || live.length === liveCols.length).toBe(true); // the live session is empty after a restart: no table of its own
  const lines = pos(page).getByTestId("earlier-divider-text");
  await expect(lines.nth(0)).toHaveText(/^Earlier session: started \d{4}-\d\d-\d\d \d\d:\d\d:\d\d · ended \d{4}-\d\d-\d\d \d\d:\d\d:\d\d · Session ended: node restarted$/);
  await expect(lines.nth(1)).toContainText("Session ended: paper account reset");
  await expect(lines.nth(1)).toContainText("~"); // the end was noticed late
  await expect(pos(page).getByTestId("earlier-approx-note").first()).toContainText("noticed the end of this session late");
  // rows of the newest session, newest first, in the session's own words
  const first = sections(page).nth(0);
  await expect(first.locator("tbody tr")).toHaveCount(2);
  await expect(first.locator("tbody tr").nth(0)).toContainText("-4.2 USDT");
  await expect(first.locator("tbody tr").nth(1)).toContainText("+14.2 USDT");
  await expect(first.locator("tbody tr").nth(0)).toContainText("SOL Momentum v7");
  await expect(sections(page).nth(1).locator("tbody tr").nth(0)).toContainText("BTC Trend v2"); // the same strategy id meant another deployment then
  expect(unique(h.calls)).toContain("positions");
  expect(h.errors).toEqual([]);
});

test("the footers say what is shown and the totals of all earlier sessions", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await expect(pos(page).getByTestId("earlier-shown")).toHaveText("Shown from 2 earlier sessions: 3 closed · 2 won · 1 lost · win rate 66.7% · net +11.5 USDT");
  await expect(pos(page).getByTestId("earlier-total")).toHaveText("All 3 earlier sessions with figures: 3 closed · 2 won · 1 lost · win rate 66.7% · realized +11.5 USDT · fees 0.75 USDT");
  await expect(pos(page).getByTestId("earlier-coverage")).toHaveText("2 of 3 stored sessions are loaded; the totals count all earlier sessions.");
});

test("Show more asks for the sessions after the last one held and adds them below; at the end the button goes", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(sections(page)).toHaveCount(2);
  await pos(page).getByTestId("earlier-more").click();
  await expect(sections(page)).toHaveCount(3);
  await expect(pos(page).getByTestId("earlier-more")).toHaveCount(0);
  await expect(pos(page).getByTestId("earlier-coverage")).toHaveCount(0);
  await expect(sections(page).nth(2).getByTestId("earlier-no-rows")).toHaveText("This session closed no position.");
  await expect(pos(page).getByTestId("earlier-divider-text").nth(2)).toContainText("Session ended: mode switched");
  expect(h.calls.filter((c) => c.startsWith("positions"))).toEqual(["positions", `positions>${S_B}`]);
  await expect(pos(page).getByTestId("earlier-total")).toContainText("All 3 earlier sessions"); // the totals never wait for a page
});

test("a failing Show more says so and keeps what is shown; a failing first load says so and keeps the live rows", async ({ page }) => {
  let fail = false;
  await setup(page, { answer: (q) => (fail && q.get("after") ? { status: 500, body: {} } : null) });
  await page.goto("/live");
  await expect(sections(page)).toHaveCount(2);
  fail = true;
  await pos(page).getByTestId("earlier-more").click();
  await expect(pos(page).getByTestId("earlier-error")).toContainText("monitor HTTP 500");
  await expect(sections(page)).toHaveCount(2);
  const second = await page.context().newPage();
  await mockApi(second);
  await second.route("**/monitor/api/paper-sessions**", (route) => route.fulfill({ status: 500, contentType: "application/json", body: "{}" }));
  await second.routeWebSocket(/\/monitor\/ws$/, (ws) => ws.send(JSON.stringify(baseSnapshot())));
  await second.goto("/live");
  await expect(second.getByTestId("earlier-failed").first()).toContainText("could not be loaded");
  await expect(second.getByTestId("position-history")).toBeVisible();
});

test("the choice is on for a browser that never chose, and off is remembered and asks for nothing", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(page.getByTestId("earlier-switch").first()).toBeChecked();
  expect(await page.evaluate(() => window.localStorage.getItem("monitor.earlier"))).toBeNull();
  await expect(sections(page)).toHaveCount(2);
  await page.getByTestId("earlier-switch").first().uncheck();
  await expect(page.getByTestId("earlier-positions")).toHaveCount(0);
  await expect(page.getByTestId("earlier-fills")).toHaveCount(0); // one choice for the Monitor: Orders follows
  expect(await page.evaluate(() => window.localStorage.getItem("monitor.earlier"))).toBe("0");
  const before = h.calls.length;
  await page.reload();
  await expect(page.getByTestId("earlier-switch").first()).not.toBeChecked();
  await expect(history(page)).toBeVisible();
  await page.waitForTimeout(500);
  expect(h.calls.length, "nothing is asked for while the switch is off").toBe(before);
  await expect(page.getByTestId("pnl-all-sessions")).toHaveCount(0);
  await page.getByTestId("earlier-switch").first().check();
  await expect(sections(page)).toHaveCount(2);
  expect(await page.evaluate(() => window.localStorage.getItem("monitor.earlier"))).toBeNull();
});

test("the Monitor's coin filter applies to the earlier rows too", async ({ page }) => {
  await setup(page);
  await page.goto(`/live?coin=${BTC}`);
  await expect(pos(page).getByTestId("earlier-shown")).toContainText("(filtered)");
  await expect(sections(page).nth(0).getByTestId("earlier-no-rows")).toHaveText("No closed position of this session matches the filter.");
  await expect(sections(page).nth(1).locator("tbody tr")).toHaveCount(1);
  await expect(pos(page).getByTestId("earlier-shown")).toContainText("1 closed");
  await expect(pos(page).getByTestId("earlier-total")).toContainText("(not filtered)");
});

test("a session with more positions than the dashboard sends, a truncated one, one without records and unreadable records each say so", async ({ page }) => {
  const sessions = [
    session(S_A, T0 - 20000, T0 - 18000, { rows_total: 800, truncated: true, skipped: 2 }, [row(S_A, 1, T0 - 19000, "14.2")]),
    session(S_B, T0 - 90000, T0 - 80000, { available: false }, []),
  ];
  await setup(page, { sessions: () => sessions, totals: { unlisted_trades: 5, without_figures: 1 } });
  await page.goto("/live");
  const notes = pos(page).getByTestId("earlier-session-note");
  await expect(notes.nth(0)).toContainText("only the first recorded events are stored");
  await expect(notes.nth(1)).toHaveText("Showing the newest 1 of 800 closed positions of this session.");
  await expect(notes.nth(2)).toHaveText("2 stored records were unreadable and left out.");
  await expect(notes.nth(3)).toHaveText("The records of this session are no longer stored. The totals below still count it.");
  const totalNotes = pos(page).getByTestId("earlier-total-note");
  await expect(totalNotes.nth(0)).toContainText("5 of these trades belong to older sessions whose details are no longer stored");
  await expect(totalNotes.nth(1)).toContainText("1 stored session has no per-strategy figures");
});

test("a position still open when the session ended is shown as the session stored it, not as a trade", async ({ page }) => {
  const open = { position_id: "P9", instrument_id: SOL, side: "LONG", quantity: "3", avg_px_open: "150", close_px: "151.5", pnl: money("4.5"), source: "estimate" };
  await setup(page, { sessions: () => [session(S_A, T0 - 20000, T0 - 18000, { open_at_end: [open], open_at_end_total: 2 }, [row(S_A, 1, T0 - 19000, "14.2")])] });
  await page.goto("/live");
  const line = pos(page).getByTestId("earlier-open-at-end");
  await expect(line).toContainText("LONG 3 SOLUSDT-LINEAR.BYBIT: closed by the restart at 151.5, result 4.5 USDT (estimate from the last mark the dashboard saw). Not a trade of the list above.");
  await expect(line).toContainText("and 1 more.");
  await expect(sections(page).first().locator("tbody tr")).toHaveCount(1); // the open one is not a row
});

test("an empty journal shows nothing odd: the switch and one plain line", async ({ page }) => {
  await setup(page, { sessions: () => [], totals: { runs: 0, fills: 0, trades: 0, wins: 0, losses: 0, win_rate: null, realized: {}, unrealized: {}, total: {}, fees: {}, sessions: 0, without_figures: 0 }, snapshot: { paper_session: info(LIVE, { previous: null, has_earlier: false }) } });
  await page.goto("/live");
  await expect(page.getByTestId("earlier-switch").first()).toBeChecked();
  await expect(pos(page).getByTestId("earlier-empty").first()).toHaveText("No earlier paper session with closed positions is stored yet.");
  await expect(pos(page).getByTestId("earlier-shown")).toHaveCount(0);
  await expect(page.getByTestId("pnl-all-sessions")).toHaveCount(0);
});

test("when the live session ends the earlier list is read again: the session moves below the line once, never twice", async ({ page }) => {
  let ended = false;
  const NEW_LIVE = "1799999900-pe1abcde";
  const justEnded = session(LIVE, T0 - 600, T0 - 10, {}, [row(LIVE, 1, T0 - 100, "3.3")]);
  const h = await setup(page, { sessions: () => (ended ? [justEnded, ...positionSessions()] : positionSessions()), per: 5 });
  await page.goto("/live");
  await expect(sections(page)).toHaveCount(3);
  await expect(pos(page).getByTestId("earlier-divider").first()).toHaveAttribute("data-sid", S_A);
  ended = true;
  h.send({ type: "snapshot", ...baseSnapshot({ paper_session: info(NEW_LIVE), position_history: { generation: 2, trading_epoch: "demo:pe:2", total: 0, dropped: 0, capacity: 1000, rows: [], cut: false } }) });
  await expect(sections(page)).toHaveCount(4);
  await expect(pos(page).getByTestId("earlier-divider").first()).toHaveAttribute("data-sid", LIVE);
  expect(await pos(page).locator('[data-testid="earlier-divider"][data-sid="' + LIVE + '"]').count()).toBe(1);
  expect(h.calls.filter((c) => c === "positions").length).toBe(2);
});

test("a session the dashboard has not stored yet is asked for again in a moment", async ({ page }) => {
  let n = 0;
  await setup(page, {
    answer: (q) => {
      if (q.get("earlier") !== "positions") return null;
      n += 1;
      return n === 1 ? { status: 200, body: { earlier: "positions", ready: true, paper: true, sessions: [], next: null, stored: 0, skipped: 0, pending: 1, totals: totals(), paper_session: info(), server_time: T0 } } : null;
    },
  });
  await page.goto("/live");
  await expect(sections(page)).toHaveCount(2, { timeout: 15_000 });
  expect(n).toBeGreaterThanOrEqual(2);
});

test("the new-session line points at the list below, and keeps the old wording where nothing is listed below", async ({ page }) => {
  const a = info();
  await setup(page, { snapshot: { paper_session: a } });
  await page.goto("/live");
  const hhmm = await page.evaluate((t) => { const d = new Date(t * 1000); return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`; }, a.started_at);
  const start = `A new paper session started at ${hhmm} because the node was restarted.`;
  await expect(history(page).getByTestId("new-session-note")).toHaveText(`${start} The closed positions of earlier paper sessions are listed below. More history is in Strategy ledger and Previous paper sessions.`);
  await expect(ordersBlock(page).getByTestId("new-session-note")).toHaveText(`${start} The fills of earlier paper sessions are listed below. More history is in Strategy ledger and Previous paper sessions.`);
  await expect(page.getByTestId("pnl-panel").getByTestId("new-session-note")).toContainText("The line All paper sessions adds the earlier sessions up.");
  await expect(page.getByRole("heading", { name: "Events", exact: true }).locator("xpath=ancestor::section").getByTestId("new-session-note")).toHaveText(`${start} Earlier history is in Strategy ledger and Previous paper sessions.`);
  await page.getByTestId("earlier-switch").first().uncheck();
  await expect(history(page).getByTestId("new-session-note")).toHaveText(`${start} Earlier history is in Strategy ledger and Previous paper sessions.`);
  await expect(ordersBlock(page).getByTestId("new-session-note")).toHaveText(`${start} Earlier history is in Strategy ledger and Previous paper sessions.`);
});

test("an empty live block says the earlier ones are below", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await expect(page.getByTestId("position-history-empty")).toHaveText("No closed positions in this session yet. The closed positions of earlier paper sessions are listed below.");
});

test("the live footer is named when earlier sessions are listed", async ({ page }) => {
  const live = { ...row(LIVE, 7, T0 - 50, "2"), id: "live-1" };
  await setup(page, { snapshot: { position_history: { generation: 1, trading_epoch: "demo:pe:1", total: 1, dropped: 0, capacity: 1000, rows: [live], cut: false } } });
  await page.goto("/live");
  await expect(page.getByTestId("position-history-footer")).toHaveText("This session: 1 closed · 1 won · 0 lost · win rate 100% · net +2 USDT");
  await expect(history(page).locator("table").first().locator("tbody tr")).toHaveCount(1);
});

// ---- Orders ---------------------------------------------------------------------------------------------------------------

test("Orders lists the fills of the earlier sessions below the live orders under the same kind of line, with the columns a fill has", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  const block = page.getByTestId("earlier-fills");
  await expect(block.getByTestId("earlier-session")).toHaveCount(2);
  await expect(block.getByTestId("earlier-divider-text").nth(0)).toContainText("Session ended: node restarted");
  const heads = (await block.getByTestId("earlier-fills-table").first().locator("thead th").allTextContents()).map((t) => t.trim());
  expect(heads).toEqual(["Updated", "Instrument", "Strategy", "Side", "Fill qty", "Fill price", "Fee"]);
  const first = block.getByTestId("earlier-fills-table").first().locator("tbody tr");
  await expect(first).toHaveCount(3);
  await expect(first.nth(0)).toContainText("SELL");
  await expect(first.nth(0)).toContainText("151.6");
  await expect(first.nth(0)).toContainText("0.15 USDT");
  await expect(first.nth(0)).toContainText("SOL Momentum v7");
  await expect(block.getByTestId("earlier-shown")).toHaveText("Shown from 2 earlier sessions: 4 fills");
  await expect(block.getByTestId("earlier-total")).toHaveText("All 3 earlier sessions with figures: 10 fills");
  await block.getByTestId("earlier-more").click();
  await expect(block.getByTestId("earlier-session")).toHaveCount(3);
  await expect(block.getByTestId("earlier-no-rows").last()).toHaveText("This session has no fill.");
  expect(h.calls.filter((c) => c.startsWith("fills"))).toEqual(["fills", `fills>${S_B}`]);
  await expect(ordersBlock(page).getByTestId("earlier-switch")).toBeChecked();
});

// ---- P&L per strategy -----------------------------------------------------------------------------------------------------

test("P&L per strategy gets one extra line, All paper sessions: the earlier sessions and the running one", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  const block = page.getByTestId("pnl-panel");
  const line = block.getByTestId("pnl-all-sessions");
  await expect(line).toContainText("All paper sessions (3 earlier and the running one)");
  await expect(line.getByTestId("pnl-realized")).toHaveText("+16.50 USDT"); // 11.5 earlier + 5 of the running session
  await expect(line.getByTestId("pnl-fees")).toHaveText("1.1500 USDT"); // 0.75 + 0.4
  await expect(line.getByTestId("pnl-trades")).toHaveText("4"); // 3 + 1
  await expect(line.getByTestId("pnl-winrate")).toHaveText("75.0%"); // 3 of 4
  await expect(block.getByTestId("pnl-combined")).toContainText("Combined (all strategies)"); // the running rows are as before
  await expect(block.getByTestId("pnl-row")).toHaveCount(1);
});

test("the All paper sessions line follows the live session: totals read for another session are not used", async ({ page }) => {
  let stale = true;
  await setup(page, { answer: (q) => (q.get("earlier") === "totals" && stale ? { status: 200, body: { earlier: "totals", ready: true, paper: true, totals: totals(), paper_session: info("1799000000-oldsess"), server_time: T0 } } : null) });
  await page.goto("/live");
  await expect(page.getByTestId("pnl-row")).toHaveCount(1);
  await page.waitForTimeout(400);
  await expect(page.getByTestId("pnl-all-sessions")).toHaveCount(0);
  stale = false;
  await page.reload();
  await expect(page.getByTestId("pnl-all-sessions")).toHaveCount(1);
});

test("with no strategy running the line is still there, in words", async ({ page }) => {
  await setup(page, { snapshot: { strategy_pnl: { ...pnlTable(), strategies: [], combined: {}, session: { open_positions: 0, unpriced_positions: 0, fills: 0, trades: 0, wins: 0, losses: 0, win_rate: null, currencies: {} }, ended_runs: 0 } } });
  await page.goto("/live");
  await expect(page.getByTestId("pnl-all-sessions-line")).toContainText("All paper sessions (3 earlier and the running one): realized +11.50 USDT");
});

// ---- both directions, and the other modes -------------------------------------------------------------------------------------

test("a dashboard that does not provide earlier sessions yet: the switch says so and nothing else changes", async ({ page }) => {
  const h = await setup(page, { plain: true });
  await page.goto("/live");
  await expect(page.getByTestId("earlier-unavailable").first()).toHaveText("This dashboard does not provide earlier paper sessions in these blocks yet (it needs to be updated).");
  await expect(page.getByTestId("earlier-positions")).toHaveCount(0);
  await expect(page.getByTestId("earlier-fills")).toHaveCount(0);
  await expect(page.getByTestId("pnl-all-sessions")).toHaveCount(0);
  await expect(page.getByTestId("position-history-empty")).toHaveText("No closed positions in this session yet. Earlier paper sessions are under Previous paper sessions.");
  await expect(history(page).getByTestId("new-session-note")).toContainText("Earlier history is in Strategy ledger and Previous paper sessions.");
  expect(unique(h.calls).sort()).toEqual(["fills", "positions", "totals"]);
  expect(h.errors).toEqual([]);
});

test("outside paper mode there is no switch, no line and no request", async ({ page }) => {
  const h = await setup(page, { snapshot: { status: { ...status, environment: "testnet", paper: false }, paper_session: null, strategy_pnl: { ...pnlTable(), paper: false, scope: "since_monitor_start" } } });
  await page.goto("/live");
  await expect(page.getByRole("heading", { name: "Orders", exact: true })).toBeVisible();
  await expect(history(page)).toBeVisible();
  await page.waitForTimeout(500);
  await expect(page.getByTestId("earlier-switch")).toHaveCount(0);
  await expect(page.getByTestId("pnl-all-sessions")).toHaveCount(0);
  expect(h.calls).toEqual([]);
});

test("the three requests of a page load are small: a few sessions at a time, never the whole history", async ({ page }) => {
  const urls: string[] = [];
  page.on("request", (r) => {
    if (r.url().includes("/monitor/api/paper-sessions")) urls.push(new URL(r.url()).search);
  });
  await setup(page);
  await page.goto("/live");
  await expect(sections(page)).toHaveCount(2);
  await expect(page.getByTestId("pnl-all-sessions")).toHaveCount(1);
  const earlier = urls.filter((u) => u.includes("earlier="));
  expect(earlier.sort()).toEqual(["?earlier=fills&limit=3", "?earlier=positions&limit=3", "?earlier=totals"]);
});

// ---- review round 1 -------------------------------------------------------------------------------------------------------

const OPEN_NOTE_2 = "2 positions were still open when their session ended. Their realized part (the fee of the opening fill and any partial close) is in these totals, but they are not rows, so the realized figure can differ from the rows listed.";

test("positions still open at a session's end are named under the totals and in the tooltip of the All paper sessions line, in the same words", async ({ page }) => {
  await setup(page, { totals: { open_at_end: 2 } });
  await page.goto("/live");
  await expect(pos(page).getByTestId("earlier-total-note").first()).toHaveText(OPEN_NOTE_2);
  const title = await page.getByTestId("pnl-all-sessions").locator("td").first().getAttribute("title");
  expect(title).toContain(OPEN_NOTE_2);
  await expect(pos(page).getByTestId("earlier-total")).toContainText("realized +11.5 USDT");
});

test("the dividing lines are headings, and a late end and an approximate start are both said", async ({ page }) => {
  const sessions = [session(S_A, T0 - 20000, T0 - 18000, { started_approx: true, ended_late: true }, [row(S_A, 1, T0 - 19000, "14.2")])];
  await setup(page, { sessions: () => sessions });
  await page.goto("/live");
  await expect(pos(page).getByRole("heading", { level: 4 })).toHaveCount(1);
  const notes = pos(page).getByTestId("earlier-approx-note");
  await expect(notes).toHaveCount(2);
  await expect(notes.nth(0)).toContainText("did not give an exact start time");
  await expect(notes.nth(1)).toContainText("The closed positions are exact");
});

test("the switch and Show more work from the keyboard", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await expect(sections(page)).toHaveCount(2);
  await pos(page).getByTestId("earlier-more").focus();
  await page.keyboard.press("Enter");
  await expect(sections(page)).toHaveCount(3);
  await page.getByTestId("earlier-switch").first().focus();
  await page.keyboard.press("Space");
  await expect(page.getByTestId("earlier-switch").first()).not.toBeChecked();
  await expect(page.getByTestId("earlier-positions")).toHaveCount(0);
  await page.keyboard.press("Space");
  await expect(page.getByTestId("earlier-switch").first()).toBeChecked();
  await expect(sections(page)).toHaveCount(2);
});

test("a session still being saved is announced, and when it never arrives the block says so", async ({ page }) => {
  test.setTimeout(60_000);
  await setup(page, { answer: (q) => (q.get("earlier") === "positions" ? { status: 200, body: { earlier: "positions", ready: true, paper: true, sessions: [], next: null, stored: 0, skipped: 0, pending: 1, totals: totals(), paper_session: info(), server_time: T0 } } : null) });
  await page.goto("/live");
  await expect(pos(page).getByTestId("earlier-pending")).toHaveText("The session that just ended is still being saved; it will be listed here in a moment.");
  await expect(pos(page).getByTestId("earlier-pending")).toHaveText("The session that just ended is not stored yet; reload the page later to see it here.", { timeout: 30_000 });
});

test("Show more that finds its session gone says the list changed", async ({ page }) => {
  await setup(page, { answer: (q) => (q.get("after") ? { status: 200, body: { earlier: q.get("earlier"), ready: true, paper: true, sessions: [], next: null, stored: 1, skipped: 0, pending: 0, totals: totals(), paper_session: info(), server_time: T0 } } : null) });
  await page.goto("/live");
  await pos(page).getByTestId("earlier-more").click();
  await expect(pos(page).getByTestId("earlier-cursor-lost")).toHaveText("An old session was removed while you were reading this list. Reload the page to see the current list.");
  await expect(pos(page).getByTestId("earlier-more")).toHaveCount(0);
  await expect(sections(page)).toHaveCount(2);
});
