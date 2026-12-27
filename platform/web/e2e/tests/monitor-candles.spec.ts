// Patch 1.1c: Monitor candle charts. Each instrument card has a candlestick chart with volume and an interval
// switch (1 s live / 5 s / 10 s / 15 s / 30 s / 1 m, and from Patch D22 3 m ... 1 d: monitor-charts.spec.ts); the stored history loads first (not for the live-only
// 1-second candles), then candles that arrive over the monitor socket update the chart in place; a Line toggle
// keeps the old mid-price line; an older dashboard that sends no candles still renders. /api, /monitor/api and
// the /monitor/ws WebSocket are mocked; the chart's state is read from its data-* attributes (the canvas
// itself cannot be inspected).

import { expect, test, type Page, type WebSocketRoute } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const T0 = 1_800_000_000; // open time of the newest stored 5-second candle

const status = { environment: "demo", paper: true, mode: "DATA-ONLY", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 };
const snapshot = {
  type: "snapshot",
  status,
  instruments: {
    [BTC]: { instrument_id: BTC, quote: { bid: "51207.1", ask: "51207.2", ts: T0 }, mid: "51207.15", spread: "0.1", spread_bps: 0.012, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0 - 2, 51206.9], [T0 - 1, 51207.0], [T0, 51207.15]] },
  },
  accounts: [],
  positions: [],
  orders: [],
  events: [],
};

type Row = { t: number; o: number; h: number; l: number; c: number; v: number };
const row = (t: number, c = 51207): Row => ({ t, o: c - 1, h: c + 2, l: c - 3, c, v: 1.5 });
const tuple = (r: Row) => [r.t, r.o, r.h, r.l, r.c, r.v];
const seconds: Record<string, number> = { "1-SECOND": 1, "5-SECOND": 5, "10-SECOND": 10, "15-SECOND": 15, "30-SECOND": 30, "1-MINUTE": 60 };

/** n stored candles of an interval, the newest one opening at T0 */
const stored = (interval: string, n: number) => Array.from({ length: n }, (_, i) => row(T0 - (n - 1 - i) * seconds[interval]));

interface Harness {
  sockets: WebSocketRoute[];
  historyCalls: string[];
  klineCalls: string[];
  liveCalls: string[];
  push: (update: object) => void;
  errors: string[];
}

interface Options {
  /** stored history per interval (default: 300 candles for every stored interval) */
  history?: (interval: string) => Row[];
  /** the dashboard's live buffer per interval */
  live?: (interval: string) => Row[] | "old";
  historyStatus?: number;
}

async function setup(page: Page, opts: Options = {}): Promise<Harness> {
  const h: Harness = { sockets: [], historyCalls: [], klineCalls: [], liveCalls: [], push: () => {}, errors: [] };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  // registered after mockApi: the last matching route wins
  await page.route("**/api/data/bars**", (route) => {
    const q = new URL(route.request().url()).searchParams;
    const interval = q.get("interval") ?? "";
    h.historyCalls.push(interval);
    if (opts.historyStatus) {
      return route.fulfill({ status: opts.historyStatus, contentType: "application/json", body: JSON.stringify({ error: "catalog_busy", message: "busy" }) });
    }
    const candles = opts.history ? opts.history(interval) : stored(interval, 300);
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ instrument_id: BTC, interval, found: candles.length > 0, count: candles.length, candles }) });
  });
  // Patch D22: 1 m and longer come from the klines endpoint (catalog + Bybit gap fill)
  await page.route("**/api/candles/history**", (route) => {
    const q = new URL(route.request().url()).searchParams;
    const interval = q.get("interval") ?? "";
    h.klineCalls.push(interval);
    if (opts.historyStatus) {
      return route.fulfill({ status: opts.historyStatus, contentType: "application/json", body: JSON.stringify({ error: "catalog_busy", message: "busy" }) });
    }
    const candles = opts.history ? opts.history(interval) : stored(interval, 300);
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ instrument_id: BTC, interval, found: candles.length > 0, count: candles.length, candles, sources: { catalog: candles.length, bybit: 0 }, missing: [], fill: { status: "none", bybit_calls: 0 } }) });
  });
  await page.route("**/monitor/api/candles**", (route) => {
    const q = new URL(route.request().url()).searchParams;
    const interval = q.get("interval") ?? "";
    h.liveCalls.push(interval);
    const live = opts.live ? opts.live(interval) : [];
    if (live === "old") return route.fulfill({ status: 404, contentType: "application/json", body: "{}" });
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ instrument_id: BTC, interval, candles: live.map(tuple) }) });
  });
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => {
    h.sockets.push(ws);
    ws.send(JSON.stringify(snapshot));
  });
  h.push = (update) => h.sockets[h.sockets.length - 1].send(JSON.stringify({ type: "update", status, instruments: {}, accounts: [], positions: [], orders: [], removed: { positions: [], orders: [] }, events: [], ...update }));
  return h;
}

const chart = (page: Page) => page.getByTestId("candle-chart");
const sizes = (page: Page) => page.getByTestId("candle-interval");
const pick = (page: Page, label: string) => page.getByTestId("candle-interval").selectOption({ label });

test("interval switch: 1 s (live) default, then 5/10/15/30 s and 1 m load their own history", async ({ page }) => {
  const h = await setup(page, { live: (i) => (i === "1-SECOND" ? Array.from({ length: 90 }, (_, k) => row(T0 - 89 + k)) : []) });
  await page.goto("/live");
  await expect(sizes(page).locator("option")).toHaveText(["1 s (live)", "5 s", "10 s", "15 s", "30 s", "1 m", "3 m", "5 m", "15 m", "30 m", "1 h", "4 h", "1 d"]);
  await expect(chart(page)).toHaveAttribute("data-interval", "1-SECOND");
  await expect(chart(page)).toHaveAttribute("data-status", "ready");
  await expect(chart(page)).toHaveAttribute("data-count", "90");
  await expect(chart(page).locator("canvas").first()).toBeVisible();
  expect(h.historyCalls, "1-second candles are live only: no catalog history request").toEqual([]);
  expect(h.liveCalls).toEqual(["1-SECOND"]);
  await expect(sizes(page)).toHaveValue("1-SECOND");

  for (const [label, id] of [["5 s", "5-SECOND"], ["10 s", "10-SECOND"], ["15 s", "15-SECOND"], ["30 s", "30-SECOND"], ["1 m", "1-MINUTE"]]) {
    await pick(page, label);
    await expect(chart(page)).toHaveAttribute("data-interval", id);
    await expect(chart(page)).toHaveAttribute("data-count", "300");
    await expect(chart(page)).toHaveAttribute("data-last-t", String(T0));
    await expect(sizes(page)).toHaveValue(id);
  }
  expect(h.historyCalls).toEqual(["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"]); // recorded catalog candles
  expect(h.klineCalls).toEqual(["1-MINUTE"]); // Patch D22: 1 m comes from the klines endpoint
  expect(h.errors).toEqual([]);
});

test("Patch D32: the candle size is one dropdown listing all 13 sizes; choosing one changes the chart", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  const select = page.getByRole("combobox", { name: "Candle interval" });
  await expect(select).toHaveCount(1);
  await expect(select.locator("option")).toHaveText(["1 s (live)", "5 s", "10 s", "15 s", "30 s", "1 m", "3 m", "5 m", "15 m", "30 m", "1 h", "4 h", "1 d"]);
  await expect(select.locator("option")).toHaveCount(13);
  await expect(select).toHaveValue("1-SECOND");
  await expect(page.getByRole("group", { name: "Candle interval" })).toHaveCount(0); // the button row is gone
  await select.selectOption("15-MINUTE");
  await expect(chart(page)).toHaveAttribute("data-interval", "15-MINUTE");
  await expect(select).toHaveValue("15-MINUTE");
  await select.selectOption({ label: "1 s (live)" });
  await expect(chart(page)).toHaveAttribute("data-interval", "1-SECOND");
});

test("history first, then live candles update in place (new, replaced, other intervals ignored)", async ({ page }) => {
  // the live buffer overlaps the stored tail by two candles and adds one the recorder has not written yet
  const h = await setup(page, { live: (i) => (i === "5-SECOND" ? [row(T0 - 5, 51100), row(T0, 51200), row(T0 + 5, 51300)] : []) });
  await page.goto("/live");
  await pick(page, "5 s");
  await expect(chart(page)).toHaveAttribute("data-status", "ready");
  await expect(chart(page)).toHaveAttribute("data-count", "301"); // 300 stored + 1 only the dashboard has
  await expect(chart(page)).toHaveAttribute("data-last-t", String(T0 + 5));
  expect(h.historyCalls).toEqual(["5-SECOND"]);

  // a new candle over the socket: appended
  h.push({ candles: { [BTC]: { "5-SECOND": [tuple(row(T0 + 10, 51400))] } } });
  await expect(chart(page)).toHaveAttribute("data-count", "302");
  await expect(chart(page)).toHaveAttribute("data-last-t", String(T0 + 10));

  // the same open time again: replaced in place, not appended
  h.push({ candles: { [BTC]: { "5-SECOND": [tuple(row(T0 + 10, 51450))] } } });
  await page.waitForTimeout(400);
  await expect(chart(page)).toHaveAttribute("data-count", "302");

  // a different interval and a different instrument do not touch this chart
  h.push({ candles: { [BTC]: { "10-SECOND": [tuple(row(T0 + 20))], "1-SECOND": [tuple(row(T0 + 21))] }, "ETHUSDT-LINEAR.BYBIT": { "5-SECOND": [tuple(row(T0 + 99))] } } });
  await page.waitForTimeout(400);
  await expect(chart(page)).toHaveAttribute("data-count", "302");
  await expect(chart(page)).toHaveAttribute("data-last-t", String(T0 + 10));

  // malformed candles are ignored
  h.push({ candles: { [BTC]: { "5-SECOND": [[1, 2], "x", null, [T0 + 15, "a", 1, 1, 1, 1]] } } });
  await page.waitForTimeout(400);
  await expect(chart(page)).toHaveAttribute("data-count", "302");

  // switching away and back reloads history and the dashboard buffer
  await pick(page, "10 s");
  await expect(chart(page)).toHaveAttribute("data-interval", "10-SECOND");
  await expect(chart(page)).toHaveAttribute("data-count", "301"); // 300 stored + the socket's candle at T0 + 20
  expect(h.errors).toEqual([]);
});

test("1-second candles come from the dashboard and update live", async ({ page }) => {
  const h = await setup(page, { live: () => [] });
  await page.goto("/live");
  await expect(chart(page)).toHaveAttribute("data-status", "empty");
  await expect(page.getByTestId("candle-status")).toHaveText("Waiting for the first 1-second candle…");
  h.push({ candles: { [BTC]: { "1-SECOND": [tuple(row(T0)), tuple(row(T0 + 1))] } } });
  await expect(chart(page)).toHaveAttribute("data-status", "ready");
  await expect(chart(page)).toHaveAttribute("data-count", "2");
  h.push({ candles: { [BTC]: { "1-SECOND": [tuple(row(T0 + 2))] } } });
  await expect(chart(page)).toHaveAttribute("data-count", "3");
  expect(h.historyCalls).toEqual([]);
});

test("the Line toggle keeps the old mid-price line view", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(chart(page)).toHaveCount(1);
  const toggle = page.getByRole("group", { name: "Chart type" });
  await expect(toggle.getByRole("button", { name: "Candles" })).toHaveAttribute("aria-pressed", "true");
  await toggle.getByRole("button", { name: "Line" }).click();
  await expect(chart(page)).toHaveCount(0);
  await expect(sizes(page)).toHaveCount(0);
  await expect(page.locator(".inst-card .chart-box canvas").first()).toBeVisible(); // the line chart
  await expect(toggle.getByRole("button", { name: "Line" })).toHaveAttribute("aria-pressed", "true");
  // live updates while the line view is shown do not break anything and the candles come back
  h.push({ candles: { [BTC]: { "1-SECOND": [tuple(row(T0 + 1))] } } });
  await toggle.getByRole("button", { name: "Candles" }).click();
  await expect(chart(page)).toHaveCount(1);
  await expect(chart(page)).toHaveAttribute("data-status", "ready");
  await expect(chart(page)).toHaveAttribute("data-count", "1");
  expect(h.errors).toEqual([]);
});

test("an older dashboard without candles still renders (404 buffer, no candles in updates)", async ({ page }) => {
  const h = await setup(page, { live: () => "old" });
  await page.goto("/live");
  await expect(page.getByRole("heading", { name: "BTCUSDT" })).toBeVisible();
  await expect(chart(page)).toHaveAttribute("data-status", "empty"); // 1 s: nothing live to show
  // a plain update of the old shape: no `candles` key at all
  h.sockets[0].send(JSON.stringify({ type: "update", status, instruments: { [BTC]: { instrument_id: BTC, mid: "51208.0", points: [[T0 + 1, 51208.0]] } }, accounts: [], positions: [], orders: [], removed: { positions: [], orders: [] }, events: [] }));
  await expect(page.locator(".inst-card .mid")).toContainText("51,208.0");
  // stored intervals still show their history
  await pick(page, "1 m");
  await expect(chart(page)).toHaveAttribute("data-count", "300");
  await page.getByRole("group", { name: "Chart type" }).getByRole("button", { name: "Line" }).click();
  await expect(page.locator(".inst-card .chart-box canvas").first()).toBeVisible();
  expect(h.errors).toEqual([]);
});

test("history failing (busy catalog) falls back to live candles with a note", async ({ page }) => {
  const h = await setup(page, { historyStatus: 503, live: (i) => (i === "5-SECOND" ? [row(T0), row(T0 + 5)] : []) });
  await page.goto("/live");
  await pick(page, "5 s");
  await expect(chart(page)).toHaveAttribute("data-count", "2");
  await expect(page.getByTestId("candle-status")).toContainText("History is busy, showing live candles only.");
  h.push({ candles: { [BTC]: { "5-SECOND": [tuple(row(T0 + 10))] } } });
  await expect(chart(page)).toHaveAttribute("data-count", "3");
  expect(h.errors).toEqual([]);
});

test("a reconnect of the monitor socket reloads the chart (the gap is filled)", async ({ page }) => {
  let live: Row[] = [row(T0)];
  const h = await setup(page, { live: () => live });
  await page.goto("/live");
  await expect(chart(page)).toHaveAttribute("data-count", "1");
  live = [row(T0), row(T0 + 1), row(T0 + 2), row(T0 + 3)];
  h.sockets[0].close();
  await expect(chart(page)).toHaveAttribute("data-count", "4", { timeout: 15_000 });
  expect(h.liveCalls.length).toBeGreaterThanOrEqual(2);
});
