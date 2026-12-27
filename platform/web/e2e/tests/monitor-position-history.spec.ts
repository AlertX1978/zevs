// Patch D43: the Monitor's "Position history" block: the closed positions (round-trip trades) of the running session, newest
// first, with the real strategy name, side colours, size, entry and exit, duration, the result the node reported, fees, return
// and the exit reason. Rows come with the snapshot and the socket updates; "Show more" pages through
// /monitor/api/positions/history. The strategy / coin filter applies. A layout saved before the block existed still shows
// it (under its grid, with a note) and the block can be added, removed and folded like every other panel. /api, the
// /monitor/api/* data and the /monitor/ws WebSocket are mocked.

import { expect, test, type Page, type WebSocketRoute } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const LINK = "LINKUSDT-LINEAR.BYBIT";
const T0 = 1_800_000_000;
const SID_LINK = "GraphStrategy-003";
const SID_BTC = "GraphStrategy-004";

const status = { environment: "demo", paper: true, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 };
const strategies = {
  [SID_LINK]: { name: "LINK Scalper", version: 4, deployment_id: "dep-link", instrument_id: LINK },
  [SID_BTC]: { name: "BTC Trend", version: 2, deployment_id: "dep-btc", instrument_id: BTC },
};
const money = (amount: string, currency = "USDT") => ({ amount, currency });

const nearRow = {
  id: `${LINK}-${SID_LINK}:link1`,
  position_id: `${LINK}-${SID_LINK}`,
  instrument_id: LINK,
  strategy_id: SID_LINK,
  deployment_id: "dep-link",
  side: "SHORT",
  quantity: "41.5",
  avg_px_open: "12.480",
  avg_px_close: "12.560",
  ts_opened: T0 + 1,
  ts_closed: T0 + 152,
  duration_s: 151,
  realized_pnl: money("-3.891538"),
  fees: money("0.571538"),
  return_pct: "-0.7514",
  exit_reason: "stop loss (mark 1 s)",
};
const btcRow = {
  id: `${BTC}-${SID_BTC}:btc1`,
  position_id: `${BTC}-${SID_BTC}`,
  instrument_id: BTC,
  strategy_id: SID_BTC,
  deployment_id: "dep-btc",
  side: "LONG",
  quantity: "0.010",
  avg_px_open: "76999.4",
  avg_px_close: "77100",
  ts_opened: T0 - 100,
  ts_closed: T0 - 40,
  duration_s: 60,
  realized_pnl: money("0.84994000"),
  fees: money("0.15399400"),
  return_pct: "0.1104",
  exit_reason: null,
};
const bareRow = {
  id: "X-1:bare",
  position_id: "X-1",
  instrument_id: null,
  strategy_id: "GraphStrategy-077",
  deployment_id: null,
  side: null,
  quantity: null,
  avg_px_open: null,
  avg_px_close: null,
  ts_opened: null,
  ts_closed: T0 - 500,
  duration_s: null,
  realized_pnl: null,
  fees: null,
  return_pct: null,
  exit_reason: null,
};
const block = (rows: unknown[], total = rows.length, over: Record<string, unknown> = {}) => ({ generation: 1, trading_epoch: "demo:pe:1", total, dropped: 0, capacity: 1000, rows, cut: false, ...over });
const snapshot = (history?: unknown, paper = true) => ({
  type: "snapshot",
  status: paper ? status : { ...status, environment: "testnet", paper: false },
  instruments: { [BTC]: { instrument_id: BTC, quote: { bid: "51207.1", ask: "51207.2", ts: T0 }, mid: "51207.15", spread: "0.1", spread_bps: 0.01, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0, 51207.15]] } },
  accounts: [{ account_id: "BYBIT-PAPER-001", account_type: "MARGIN", source: "stream", updated: T0, balances: [{ currency: "USDT", total: "10000", locked: "0", free: "10000" }] }],
  positions: [],
  orders: [],
  events: [],
  strategies,
  ...(history === undefined ? {} : { position_history: history }),
});
const update = (history: unknown) => ({ type: "update", status, instruments: {}, accounts: [], positions: [], orders: [], removed: { positions: [], orders: [] }, events: [], position_history: history });

interface Harness {
  ws: WebSocketRoute[];
  pageCalls: string[];
  errors: string[];
  send: (msg: unknown) => void;
}
type Options = { history?: unknown; paper?: boolean; page?: (offset: number, limit: number) => { status: number; body: unknown } };

async function setup(page: Page, opts: Options = {}): Promise<Harness> {
  const h: Harness = { ws: [], pageCalls: [], errors: [], send: (m) => h.ws.at(-1)?.send(JSON.stringify(m)) };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  await page.route("**/monitor/api/positions/history**", (route) => {
    expect(route.request().method(), "read-only: GET only").toBe("GET");
    const q = new URL(route.request().url()).searchParams;
    h.pageCalls.push(`limit=${q.get("limit")}&offset=${q.get("offset")}`);
    const answer = opts.page ? opts.page(Number(q.get("offset")), Number(q.get("limit"))) : { status: 404, body: {} };
    return route.fulfill({ status: answer.status, contentType: "application/json", body: JSON.stringify(answer.body) });
  });
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => {
    h.ws.push(ws);
    ws.send(JSON.stringify(snapshot(opts.history, opts.paper)));
  });
  return h;
}

const panel = (page: Page) => page.getByTestId("position-history");
const bodyRows = (page: Page) => panel(page).locator("tbody tr");
const cell = (page: Page, row: number, col: number) => bodyRows(page).nth(row).locator("td").nth(col);
const headers = async (page: Page) => (await panel(page).locator("thead th").allTextContents()).map((t) => t.replace(/[▲▼]/g, "").trim());

test("the block lists the closed positions newest first with every column, real names and colours", async ({ page }) => {
  const h = await setup(page, { history: block([bareRow, btcRow, nearRow]) });
  await page.goto("/live");
  await expect(panel(page).getByRole("heading", { name: /Position history/ })).toBeVisible();
  await expect(bodyRows(page)).toHaveCount(3);
  expect(await headers(page)).toEqual(["Closed", "Coin", "Strategy", "Side", "Qty", "Entry", "Exit", "Duration", "Result", "Fees", "Return %", "Exit reason"]);
  // newest first: the LINK short (one short trade), then the BTC long, then the one with unknown data
  await expect(cell(page, 0, 0)).toHaveText(/^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$/);
  await expect(cell(page, 0, 1)).toHaveText("LINKUSDT");
  await expect(cell(page, 0, 1).locator("span")).toHaveAttribute("title", LINK);
  await expect(cell(page, 0, 2)).toHaveText("LINK Scalper v4");
  await expect(cell(page, 0, 3)).toHaveText("SHORT");
  await expect(cell(page, 0, 3)).toHaveClass(/side-short/);
  await expect(cell(page, 0, 4)).toHaveText("41.5");
  await expect(cell(page, 0, 5)).toHaveText("12.480");
  await expect(cell(page, 0, 6)).toHaveText("12.560");
  await expect(cell(page, 0, 7)).toHaveText("2m 31s");
  await expect(cell(page, 0, 8)).toHaveText("-3.891538 USDT");
  await expect(cell(page, 0, 8)).toHaveClass(/neg/);
  await expect(cell(page, 0, 9)).toHaveText("0.571538 USDT");
  await expect(cell(page, 0, 10)).toHaveText("-0.75%");
  await expect(cell(page, 0, 11)).toHaveText("stop loss (mark 1 s)");
  await expect(cell(page, 1, 1)).toHaveText("BTCUSDT");
  await expect(cell(page, 1, 3)).toHaveClass(/side-long/);
  await expect(cell(page, 1, 5)).toHaveText("76,999.4");
  await expect(cell(page, 1, 8)).toHaveText("+0.84994 USDT");
  await expect(cell(page, 1, 8)).toHaveClass(/pos/);
  await expect(cell(page, 1, 11)).toHaveText("—");
  // what is not known is a dash, never a number
  for (const col of [1, 3, 4, 5, 6, 7, 8, 9, 10, 11]) await expect(cell(page, 2, col)).toHaveText("—");
  await expect(cell(page, 2, 2)).toHaveText("GraphStrategy-077"); // no label known: the raw id
  await expect(page.getByTestId("position-history-footer")).toHaveText("3 closed · 1 won · 1 lost · 1 break-even · win rate 33.3% · net -3.041598 USDT");
  await expect(page.getByTestId("position-history-more")).toHaveCount(0);
  expect(h.pageCalls, "everything arrived with the snapshot").toEqual([]);
  expect(h.errors).toEqual([]);
});

test("the block sits between Positions and Orders on the default page", async ({ page }) => {
  await setup(page, { history: block([nearRow]) });
  await page.goto("/live");
  await expect(panel(page)).toBeVisible();
  const order = await page.locator("section.panel h3").allTextContents();
  const names = order.map((t) => t.trim());
  const at = (re: RegExp) => names.findIndex((t) => re.test(t));
  expect(at(/^Positions/)).toBeGreaterThanOrEqual(0);
  expect(at(/^Position history/)).toBeGreaterThan(at(/^Positions/));
  expect(at(/^Orders/)).toBeGreaterThan(at(/^Position history/));
});

test("a header click sorts; numbers sort as numbers and unknown values go last", async ({ page }) => {
  await setup(page, { history: block([bareRow, btcRow, nearRow]) });
  await page.goto("/live");
  const th = (name: string) => panel(page).locator("thead th", { hasText: name });
  await expect(th("Closed")).toHaveAttribute("aria-sort", "descending");
  await th("Result").click(); // first click: highest first
  await expect(cell(page, 0, 8)).toHaveText("+0.84994 USDT");
  await expect(cell(page, 1, 8)).toHaveText("-3.891538 USDT");
  await expect(cell(page, 2, 8)).toHaveText("—");
  await th("Result").click(); // second click: lowest first
  await expect(cell(page, 0, 8)).toHaveText("-3.891538 USDT");
  await expect(cell(page, 2, 8)).toHaveText("—");
  await th("Qty").click();
  await expect(cell(page, 0, 4)).toHaveText("41.5"); // 41.5 > 0.010 as numbers
  await th("Closed").click();
  await expect(cell(page, 0, 1)).toHaveText("LINKUSDT");
});

test("the empty state says where earlier sessions are", async ({ page }) => {
  await setup(page, { history: block([]) });
  await page.goto("/live");
  await expect(page.getByTestId("position-history-empty")).toHaveText("No closed positions in this session yet. Earlier paper sessions are under Previous paper sessions.");
  await expect(page.getByTestId("position-history-footer")).toHaveCount(0);
  await expect(panel(page).getByTestId("panel-toggle")).toBeVisible();
});

test("outside paper mode the empty state does not point at a panel that is not there", async ({ page }) => {
  await setup(page, { history: block([]), paper: false });
  await page.goto("/live");
  await expect(page.getByTestId("position-history-empty")).toHaveText("No closed positions in this session yet.");
  await expect(page.getByText("Previous paper sessions")).toHaveCount(0);
});

test("the strategy and coin filter apply to the rows, like the positions and orders blocks", async ({ page }) => {
  await setup(page, { history: block([btcRow, nearRow, bareRow]) });
  await page.goto(`/live?coin=${BTC}`);
  await expect(bodyRows(page)).toHaveCount(1);
  await expect(cell(page, 0, 1)).toHaveText("BTCUSDT");
  await expect(page.getByTestId("position-history-footer")).toHaveText(/^1 closed · 1 won · 0 lost · win rate 100% · net \+0.84994 USDT$/);
  await page.goto("/live?strategy=dep-link");
  await expect(bodyRows(page)).toHaveCount(1);
  await expect(cell(page, 0, 2)).toHaveText("LINK Scalper v4");
  await page.goto(`/live?strategy=dep-link&coin=${BTC}`);
  await expect(page.getByTestId("position-history-empty")).toHaveText("No closed position matches the filter.");
  await page.goto("/live?strategy=GraphStrategy-077"); // by strategy id
  await expect(bodyRows(page)).toHaveCount(1);
});

test("Show more pages through the endpoint until every closed position is loaded", async ({ page }) => {
  const older = Array.from({ length: 4 }, (_, i) => ({ ...btcRow, id: `old${i}`, ts_closed: T0 - 1000 - i * 10, realized_pnl: money(String(i + 1)) }));
  const h = await setup(page, {
    history: block([nearRow, btcRow], 6),
    page: (offset, limit) => ({ status: 200, body: { ...block(older.slice(Math.max(0, offset - 2)), 6), limit, offset, held: 6 } }),
  });
  await page.goto("/live");
  await expect(bodyRows(page)).toHaveCount(2);
  await expect(page.getByTestId("position-history-note")).toHaveText("2 newest of 6 closed positions are loaded.");
  await page.getByTestId("position-history-more").click();
  await expect(bodyRows(page)).toHaveCount(6);
  expect(h.pageCalls).toEqual(["limit=100&offset=2"]);
  await expect(page.getByTestId("position-history-more")).toHaveCount(0);
  await expect(page.getByTestId("position-history-note")).toHaveCount(0);
  await expect(page.getByTestId("position-history-footer")).toContainText("6 closed");
  expect(h.errors).toEqual([]);
});

test("a failing Show more says so and can be tried again; dropped rows are mentioned", async ({ page }) => {
  let fail = true;
  const h = await setup(page, {
    history: block([nearRow], 3, { dropped: 7 }),
    page: () => (fail ? { status: 500, body: {} } : { status: 200, body: block([btcRow, bareRow], 3, { dropped: 7 }) }),
  });
  await page.goto("/live");
  await expect(page.getByTestId("position-history-note")).toContainText("7 older closed positions were dropped (the dashboard keeps the newest 1000).");
  await page.getByTestId("position-history-more").click();
  await expect(panel(page).getByRole("alert")).toHaveText("Could not load more closed positions.");
  await expect(bodyRows(page)).toHaveCount(1);
  fail = false;
  await page.getByTestId("position-history-more").click();
  await expect(bodyRows(page)).toHaveCount(3);
  expect(h.pageCalls).toEqual(["limit=100&offset=1", "limit=100&offset=1"]);
});

test("a live update adds a row at the top, changes a row in place and keeps the totals right", async ({ page }) => {
  const h = await setup(page, { history: block([btcRow]) });
  await page.goto("/live");
  await expect(bodyRows(page)).toHaveCount(1);
  h.send(update(block([nearRow], 2)));
  await expect(bodyRows(page)).toHaveCount(2);
  await expect(cell(page, 0, 1)).toHaveText("LINKUSDT");
  await expect(cell(page, 0, 11)).toHaveText("stop loss (mark 1 s)");
  await expect(page.getByTestId("position-history-footer")).toContainText("2 closed · 1 won · 1 lost");
  // the dashboard sends the same row again once its exit reason became known
  h.send(update(block([{ ...btcRow, exit_reason: "take profit" }], 2)));
  await expect(bodyRows(page)).toHaveCount(2);
  await expect(cell(page, 1, 11)).toHaveText("take profit");
  // a burst the dashboard had to cut: the page asks the endpoint for the newest rows
  expect(h.pageCalls).toEqual([]);
  h.send(update(block([nearRow], 2, { cut: true })));
  await expect.poll(() => h.pageCalls.length).toBe(1);
  expect(h.pageCalls[0]).toBe("limit=100&offset=0");
});

test("a new snapshot of another session replaces the rows", async ({ page }) => {
  const h = await setup(page, { history: block([nearRow, btcRow]) });
  await page.goto("/live");
  await expect(bodyRows(page)).toHaveCount(2);
  h.send(snapshot(block([], 0, { generation: 2 })));
  await expect(page.getByTestId("position-history-empty")).toBeVisible();
  h.send(update(block([nearRow], 1, { generation: 2 })));
  await expect(bodyRows(page)).toHaveCount(1);
});

test("an older dashboard without the endpoint: the block says it is not available and nothing breaks", async ({ page }) => {
  const h = await setup(page); // no block in the snapshot, the endpoint answers 404
  await page.goto("/live");
  await expect(page.getByTestId("position-history-unavailable")).toHaveText("This dashboard does not provide the position history yet.");
  expect(h.pageCalls).toEqual(["limit=100&offset=0"]);
  expect(h.errors).toEqual([]);
});

test("a snapshot without the block still shows the rows when the endpoint has them", async ({ page }) => {
  const h = await setup(page, { page: () => ({ status: 200, body: block([nearRow, btcRow]) }) });
  await page.goto("/live");
  await expect(bodyRows(page)).toHaveCount(2);
  expect(h.pageCalls).toEqual(["limit=100&offset=0"]);
});

test("the block folds to its header like every panel and says how many positions it holds", async ({ page }) => {
  await setup(page, { history: block([nearRow, btcRow]) });
  await page.goto("/live");
  const toggle = panel(page).getByTestId("panel-toggle");
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await expect(panel(page).getByTestId("panel-summary")).toHaveText("2 closed");
  await expect(bodyRows(page).first()).toBeHidden();
  await page.reload();
  await expect(panel(page).getByTestId("panel-toggle")).toHaveAttribute("aria-expanded", "false"); // remembered
  await panel(page).getByTestId("panel-toggle").click();
  await expect(bodyRows(page).first()).toBeVisible();
});

test("on a narrow screen the table scrolls inside the block, the page does not", async ({ page }) => {
  await setup(page, { history: block([nearRow, btcRow]) });
  await page.setViewportSize({ width: 375, height: 800 });
  await page.goto("/live");
  await expect(bodyRows(page)).toHaveCount(2);
  const wrap = panel(page).locator(".tbl-wrap");
  const sizes = await wrap.evaluate((el) => ({ scroll: el.scrollWidth, client: el.clientWidth, overflowX: getComputedStyle(el).overflowX }));
  expect(sizes.scroll).toBeGreaterThan(sizes.client);
  expect(["auto", "scroll"]).toContain(sizes.overflowX);
  const page_ = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(page_, "no horizontal scroll of the whole page").toBeLessThanOrEqual(1);
});

// ---- layouts -------------------------------------------------------------------------------------------------------

interface PanelDoc { id: string; kind: string; x: number; y: number; w: number; h: number }
interface Saved { id: string; name: string; is_default: boolean; created_at: number; updated_at: number; spec: { version: number; panels: PanelDoc[] } }
const infoDoc = (kind: string, y: number, h = 9): PanelDoc => ({ id: kind, kind, x: 0, y, w: 12, h });
// a version 2 layout saved before the block existed: it has Positions and Orders only (and, since Patch D53, the Strategy ledger, so that only the Position history block is "new" to it)
const OLD: Saved = { id: "00000000-0000-4000-8000-0000000000a1", name: "Mine", is_default: true, created_at: T0, updated_at: T0, spec: { version: 2, panels: [infoDoc("positions", 0), infoDoc("orders", 9, 11), infoDoc("ledger", 20, 13)] } };

async function withLayouts(page: Page, layouts: Saved[]): Promise<{ puts: Record<string, unknown>[]; posts: Record<string, unknown>[]; layouts: Saved[] }> {
  const state = { puts: [] as Record<string, unknown>[], posts: [] as Record<string, unknown>[], layouts: layouts.map((l) => structuredClone(l)) };
  await page.route("**/api/monitor/layouts**", (route) => {
    const req = route.request();
    const id = new URL(req.url()).pathname.split("/").slice(4)[0] ?? null;
    if (req.method() === "GET") return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ layouts: state.layouts, max_layouts: 50 }) });
    if (req.method() === "POST") {
      const body = req.postDataJSON() as Record<string, unknown>;
      state.posts.push(body);
      const made: Saved = { id: `00000000-0000-4000-8000-0000000000b${state.posts.length}`, name: String(body.name), is_default: false, created_at: T0, updated_at: T0, spec: body.spec as Saved["spec"] };
      state.layouts.push(made);
      return route.fulfill({ status: 201, contentType: "application/json", body: JSON.stringify(made) });
    }
    if (req.method() === "PUT") {
      const body = req.postDataJSON() as Record<string, unknown>;
      state.puts.push(body);
      const found = state.layouts.find((l) => l.id === id);
      if (found && body.spec) found.spec = body.spec as Saved["spec"];
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(found) });
    }
    return route.fulfill({ status: 405, body: "{}" });
  });
  return state;
}

test("a layout saved before the block existed shows it under its grid with a note; adding it to the grid and saving keeps it", async ({ page }) => {
  await setup(page, { history: block([nearRow]) });
  const api = await withLayouts(page, [OLD]);
  await page.goto("/live");
  await expect(page.getByTestId("monitor-grid").locator('[data-panel-id="orders"]')).toBeVisible();
  const note = page.getByTestId("layout-new-panel");
  await expect(note).toContainText("Position history is a new panel that this saved layout does not have yet");
  const below = page.getByTestId("monitor-left");
  await expect(below.getByTestId("position-history")).toBeVisible(); // seen without editing anything
  await expect(bodyRows(page)).toHaveCount(1);
  expect(api.puts, "opening a layout writes nothing").toEqual([]);
  // Edit layout, Add panel: it moves into the grid
  await page.getByRole("button", { name: "Edit layout" }).click();
  await page.getByTestId("add-kind").selectOption("history");
  await page.getByTestId("add-panel").click();
  await expect(page.getByTestId("monitor-grid").locator('[data-panel-id="history"]')).toBeVisible();
  await expect(page.getByTestId("monitor-left")).toHaveCount(0);
  await expect(page.getByTestId("layout-new-panel")).toHaveCount(0);
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => api.puts.length).toBe(1);
  const spec = api.puts[0].spec as Saved["spec"];
  expect(spec.version).toBe(3); // Patch D74: a save is always version 3
  expect(spec.panels.map((p) => p.kind).sort()).toEqual(["history", "ledger", "orders", "positions"]);
  expect(spec.panels.find((p) => p.kind === "history")).toMatchObject({ id: "history", w: 24, h: 36 }); // Patch D74: the default size on the finer grid (12 x 12 before)
  await page.reload();
  await expect(page.getByTestId("monitor-grid").locator('[data-panel-id="history"]')).toBeVisible();
  await expect(page.getByTestId("layout-new-panel")).toHaveCount(0);
});

test("the note's Hide it keeps the block away for that layout, also after a reload; Add panel brings it back", async ({ page }) => {
  await setup(page, { history: block([nearRow]) });
  await withLayouts(page, [OLD]);
  await page.goto("/live");
  await expect(page.getByTestId("layout-new-panel")).toBeVisible();
  await page.getByTestId("hide-new-panel").click();
  await expect(page.getByTestId("layout-new-panel")).toHaveCount(0);
  await expect(panel(page)).toHaveCount(0);
  await page.reload();
  await expect(page.getByTestId("monitor-grid").locator('[data-panel-id="orders"]')).toBeVisible();
  await expect(panel(page)).toHaveCount(0);
  await page.getByRole("button", { name: "Edit layout" }).click();
  await page.getByTestId("add-kind").selectOption("history");
  await page.getByTestId("add-panel").click();
  await expect(page.getByTestId("monitor-grid").locator('[data-panel-id="history"]')).toBeVisible();
});

test("a layout that has the block shows it in the grid; removing it in Edit layout does not make it come back below", async ({ page }) => {
  await setup(page, { history: block([nearRow]) });
  const mine: Saved = { ...OLD, spec: { version: 2, panels: [infoDoc("positions", 0), infoDoc("history", 9, 12), infoDoc("orders", 21, 11), infoDoc("ledger", 32, 13)] } };
  await withLayouts(page, [mine]);
  await page.goto("/live");
  await expect(page.getByTestId("monitor-grid").locator('[data-panel-id="history"]')).toBeVisible();
  await expect(page.getByTestId("layout-new-panel")).toHaveCount(0);
  await page.getByRole("button", { name: "Edit layout" }).click();
  await expect(page.getByTestId("add-kind").locator("option", { hasText: "Position history (on layout)" })).toBeDisabled();
  await page.getByRole("button", { name: "Remove Position history" }).click();
  await expect(panel(page)).toHaveCount(0);
  await expect(page.getByTestId("layout-new-panel")).toHaveCount(0);
  await expect(page.getByTestId("monitor-left")).toHaveCount(0);
  await expect(page.getByTestId("add-kind").locator("option", { hasText: /^Position history$/ })).toBeEnabled();
});

test("the default arrangement (no saved layout) has the block, and Edit layout can remove and add it", async ({ page }) => {
  await setup(page, { history: block([nearRow]) });
  await page.goto("/live");
  await expect(panel(page)).toBeVisible();
  await page.getByRole("button", { name: "Edit layout" }).click();
  await expect(page.getByTestId("monitor-grid").locator('[data-panel-id="history"]')).toBeVisible();
  await page.getByRole("button", { name: "Remove Position history" }).click();
  await expect(panel(page)).toHaveCount(0);
  await page.getByTestId("add-kind").selectOption("history");
  await page.getByTestId("add-panel").click();
  await expect(panel(page)).toBeVisible();
});

test("Save as after removing the block does not bring it back as a new panel", async ({ page }) => {
  await setup(page, { history: block([nearRow]) });
  const api = await withLayouts(page, []);
  await page.goto("/live");
  await page.getByRole("button", { name: "Edit layout" }).click();
  await page.getByRole("button", { name: "Remove Position history" }).click();
  await page.getByRole("button", { name: "Save as…" }).click();
  await page.getByLabel("Layout name").fill("No history");
  await page.getByRole("button", { name: "Save layout" }).click();
  await expect.poll(() => api.posts.length).toBe(1);
  expect((api.posts[0].spec as Saved["spec"]).panels.map((p) => p.kind)).not.toContain("history");
  await expect(page.locator("#mon-layout")).not.toHaveValue("");
  await expect(page.getByTestId("layout-new-panel")).toHaveCount(0);
  await expect(panel(page)).toHaveCount(0);
  await page.reload();
  await page.locator("#mon-layout").selectOption({ label: "No history" });
  await expect(panel(page)).toHaveCount(0);
});

test("a layout saved before the block: Hide it, then Save as a copy keeps it hidden", async ({ page }) => {
  await setup(page, { history: block([nearRow]) });
  const api = await withLayouts(page, [OLD]);
  await page.goto("/live");
  await page.getByTestId("hide-new-panel").click();
  await page.getByRole("button", { name: "Edit layout" }).click();
  await page.getByRole("button", { name: "Save as…" }).click();
  await page.getByLabel("Layout name").fill("Mine copy");
  await page.getByRole("button", { name: "Save layout" }).click();
  await expect.poll(() => api.posts.length).toBe(1);
  await expect(page.getByTestId("layout-new-panel")).toHaveCount(0);
  await expect(panel(page)).toHaveCount(0);
});

test("with browser storage blocked the Monitor still renders (nothing is remembered)", async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(window, "localStorage", {
      get() {
        throw new DOMException("denied", "SecurityError");
      },
    });
  });
  const h = await setup(page, { history: block([nearRow]) });
  await page.goto("/live");
  await expect(page.getByTestId("monitor-grid")).toBeVisible(); // Patch D74: the default page is the grid
  await expect(panel(page)).toBeVisible();
  await expect(bodyRows(page)).toHaveCount(1);
  expect(h.errors).toEqual([]);
});

test("a restored list from a truncated journal says that older closes may be missing", async ({ page }) => {
  await setup(page, { history: block([nearRow], 1, { incomplete: true }) });
  await page.goto("/live");
  await expect(page.getByTestId("position-history-note")).toHaveText("Some older closes may be missing: the session's journal was truncated (it keeps 5,000 records).");
});

test("after a burst the newest page replaces the rows held, so Show more leaves no gap", async ({ page }) => {
  const newer = Array.from({ length: 3 }, (_, i) => ({ ...nearRow, id: `new${i}`, ts_closed: T0 + 1000 + i }));
  const h = await setup(page, {
    history: block([btcRow], 150),
    page: (offset) => ({ status: 200, body: block(offset === 0 ? newer : [{ ...btcRow, id: "older" }], 150) }),
  });
  await page.goto("/live");
  await expect(bodyRows(page)).toHaveCount(1);
  h.send(update(block([newer[2]], 150, { cut: true })));
  await expect(bodyRows(page)).toHaveCount(3); // the three newest only: the old row held before is gone
  await expect(panel(page).locator("tbody")).not.toContainText("BTCUSDT");
  await page.getByTestId("position-history-more").click();
  expect(h.pageCalls).toEqual(["limit=100&offset=0", "limit=100&offset=3"]);
});

// Patch D51: a row carries `rev`, its version; the newer copy of a row wins whichever way it reached the page.
test("after a burst the page's copy of a row wins over an older copy the socket delivered first", async ({ page }) => {
  const h = await setup(page, {
    history: block([btcRow], 150),
    page: () => ({ status: 200, body: block([{ ...nearRow, rev: 200, exit_reason: "stop loss (mark 1 s)" }, { ...btcRow, rev: 90 }], 150) }),
  });
  await page.goto("/live");
  await expect(bodyRows(page)).toHaveCount(1);
  // the socket delivers the row (version 100, no reason yet) and says the burst was cut; the page, built later, has the reason
  h.send(update(block([{ ...nearRow, rev: 100, exit_reason: null }], 150, { cut: true })));
  await expect.poll(() => h.pageCalls.length).toBe(1);
  await expect(bodyRows(page)).toHaveCount(2);
  await expect(cell(page, 0, 1)).toHaveText("LINKUSDT");
  await expect(cell(page, 0, 11)).toHaveText("stop loss (mark 1 s)");
  expect(h.errors).toEqual([]);
});

// A regression guard only: it also passes on the bundle without `rev` (the held copy used to win), and fails if the merge order is swapped.
test("after a burst a row the socket delivered later than the page was built keeps its newer version", async ({ page }) => {
  const h = await setup(page, {
    history: block([btcRow], 150),
    page: () => ({ status: 200, body: block([{ ...nearRow, rev: 200, exit_reason: null }, { ...btcRow, rev: 90 }], 150) }),
  });
  await page.goto("/live");
  await expect(bodyRows(page)).toHaveCount(1);
  h.send(update(block([{ ...nearRow, rev: 300, exit_reason: "take profit" }], 150, { cut: true })));
  await expect.poll(() => h.pageCalls.length).toBe(1);
  await expect(bodyRows(page)).toHaveCount(2);
  await expect(cell(page, 0, 11)).toHaveText("take profit");
});

test("after a burst the count and Show more are right at once, also when the page's count is older than the socket's", async ({ page }) => {
  const newer = Array.from({ length: 3 }, (_, i) => ({ ...nearRow, id: `new${i}`, ts_closed: T0 + 1000 + i }));
  const older = Array.from({ length: 2 }, (_, i) => ({ ...btcRow, id: `old${i}`, ts_closed: T0 - 1000 - i * 10 }));
  const h = await setup(page, {
    history: block(newer, 8),
    // the page was built when the dashboard held 5 closed positions; the socket already said 8
    page: () => ({ status: 200, body: block(older, 5) }),
  });
  await page.goto("/live");
  await expect(bodyRows(page)).toHaveCount(3);
  h.send(update(block([newer[2]], 8, { cut: true })));
  await expect.poll(() => h.pageCalls.length).toBe(1);
  await expect(bodyRows(page)).toHaveCount(5); // the three the socket delivered and the page's two
  await expect(page.getByTestId("position-history-note")).toHaveText("5 newest of 8 closed positions are loaded.");
  await expect(page.getByTestId("position-history-more")).toBeVisible();
  await expect(page.getByTestId("position-history-footer")).toContainText("5 closed");
});

test("an unrelated Save of a layout saved before the block does not hide the block", async ({ page }) => {
  await setup(page, { history: block([nearRow]) });
  const api = await withLayouts(page, [OLD]);
  await page.goto("/live");
  await expect(page.getByTestId("layout-new-panel")).toBeVisible();
  await page.getByRole("button", { name: "Edit layout" }).click();
  await page.getByTestId("add-kind").selectOption("events");
  await page.getByTestId("add-panel").click();
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => api.puts.length).toBe(1);
  await page.getByRole("button", { name: "Done editing" }).click();
  await expect(page.getByTestId("layout-new-panel")).toBeVisible();
  await expect(panel(page)).toBeVisible();
  await page.reload();
  await expect(page.getByTestId("layout-new-panel")).toBeVisible();
  await expect(panel(page)).toBeVisible();
});
