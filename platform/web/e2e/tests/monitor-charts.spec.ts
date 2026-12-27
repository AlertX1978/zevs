// Patch D22: Monitor chart improvements. Gaps are filled (GET /api/candles/history: catalog first, Bybit klines for what
// is missing, on the server), the candle sizes 3 m ... 1 d exist, and the newest candle of every interval is a "forming"
// candle that grows with the live 1-second / 1-minute readings until the real candle replaces it. /api, /monitor/api and
// the /monitor/ws WebSocket are mocked; the chart's state is read from its data-* attributes (the canvas itself cannot be
// inspected).

import { expect, test, type Page, type WebSocketRoute } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const T0 = 1_800_000_000; // a multiple of 1 s ... 4 h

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
const row = (t: number, o = 100, h = 102, l = 98, c = 101, v = 1.5): Row => ({ t, o, h, l, c, v });
const tuple = (r: Row) => [r.t, r.o, r.h, r.l, r.c, r.v];
const seconds: Record<string, number> = { "1-SECOND": 1, "5-SECOND": 5, "10-SECOND": 10, "15-SECOND": 15, "30-SECOND": 30, "1-MINUTE": 60, "3-MINUTE": 180, "5-MINUTE": 300, "15-MINUTE": 900, "30-MINUTE": 1800, "1-HOUR": 3600, "4-HOUR": 14400, "1-DAY": 86400 };

/** n stored candles of an interval, the newest one OPENING at `last` */
const stored = (interval: string, n: number, last = T0): Row[] => Array.from({ length: n }, (_, i) => row(last - (n - 1 - i) * seconds[interval]));

interface Kline {
  interval: string;
  start: string | null;
  limit: string | null;
}

interface Harness {
  sockets: WebSocketRoute[];
  klineCalls: Kline[];
  barCalls: string[];
  liveCalls: string[];
  push: (update: object) => void;
  errors: string[];
}

interface Options {
  /** closed candles of the klines endpoint per request (default: 300 up to T0 - one step) */
  klines?: (interval: string, q: URLSearchParams) => { candles: Row[]; filled?: number; missing?: number; status?: string };
  /** the dashboard's live buffer per interval */
  live?: (interval: string) => Row[];
  /** answer the klines endpoint like a platform-api that does not have it */
  oldApi?: boolean;
}

async function setup(page: Page, opts: Options = {}): Promise<Harness> {
  const h: Harness = { sockets: [], klineCalls: [], barCalls: [], liveCalls: [], push: () => {}, errors: [] };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  await page.route("**/api/data/bars**", (route) => {
    const interval = new URL(route.request().url()).searchParams.get("interval") ?? "";
    h.barCalls.push(interval);
    const candles = stored(interval, 120);
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ instrument_id: BTC, interval, found: true, count: candles.length, candles }) });
  });
  await page.route("**/api/candles/history**", (route) => {
    const q = new URL(route.request().url()).searchParams;
    const interval = q.get("interval") ?? "";
    h.klineCalls.push({ interval, start: q.get("start"), limit: q.get("limit") });
    if (opts.oldApi) return route.fulfill({ status: 404, contentType: "application/json", body: JSON.stringify({ detail: "Not Found" }) });
    const res = opts.klines ? opts.klines(interval, q) : { candles: stored(interval, 300, T0 - seconds[interval]) };
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ instrument_id: BTC, interval, found: true, count: res.candles.length, candles: res.candles, sources: { catalog: res.candles.length - (res.filled ?? 0), bybit: res.filled ?? 0 }, missing: res.missing ? [{ start: "x", end: "y", bars: res.missing }] : [], fill: { status: res.status ?? (res.filled ? "complete" : "none"), bybit_calls: res.filled ? 1 : 0 } }),
    });
  });
  await page.route("**/monitor/api/candles**", (route) => {
    const interval = new URL(route.request().url()).searchParams.get("interval") ?? "";
    h.liveCalls.push(interval);
    const live = opts.live ? opts.live(interval) : [];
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
const sizeSelect = (page: Page) => page.getByTestId("candle-interval");
const pick = (page: Page, label: string) => sizeSelect(page).selectOption({ label });

test("a gap is filled after the chart opens: the klines endpoint's answer (catalog + Bybit) is what the chart shows", async ({ page }) => {
  // 60 one-minute candles ending at T0 - 60; 4 of them came from Bybit (the recorder was down)
  const h = await setup(page, { klines: (i) => ({ candles: stored(i, 60, T0 - 60), filled: 4 }) });
  await page.goto("/live");
  await pick(page, "1 m");
  await expect(chart(page)).toHaveAttribute("data-status", "ready");
  await expect(chart(page)).toHaveAttribute("data-count", "60");
  await expect(chart(page)).toHaveAttribute("data-filled", "4");
  await expect(chart(page)).toHaveAttribute("data-last-t", String(T0 - 60));
  expect(h.klineCalls.map((c) => c.interval)).toEqual(["1-MINUTE"]);
  expect(h.klineCalls[0].start, "the chart asks for the newest candles; the server decides the window").toBeNull();
  expect(h.barCalls, "1 m no longer reads the plain catalog endpoint").toEqual([]);
  await expect(page.getByTestId("candle-status")).not.toContainText("could not be filled");
  expect(h.errors).toEqual([]);
});

test("a gap that Bybit could not fill is reported, and the dashboard's buffer still fills what it has (live wins, no duplicates)", async ({ page }) => {
  // the endpoint has T0 - 120 ... T0 - 60 and misses 3 candles it could not fill; the dashboard buffer has T0 - 60 (again) ... T0
  const h = await setup(page, {
    klines: (i) => ({ candles: stored(i, 61, T0 - 60).filter((c) => c.t % 180 !== 0 || c.t === T0 - 60), missing: 3, status: "partial" }),
    live: (i) => (i === "1-MINUTE" ? [row(T0 - 60, 5, 6, 4, 5.5), row(T0, 5, 6, 4, 5.5), row(T0 + 60, 5, 6, 4, 5.5)] : []),
  });
  await page.goto("/live");
  await pick(page, "1 m");
  await expect(chart(page)).toHaveAttribute("data-status", "ready");
  const stats = await chart(page).evaluate((el) => ({ count: Number(el.getAttribute("data-count")), last: el.getAttribute("data-last-t") }));
  expect(stats.last).toBe(String(T0 + 60));
  // 61 requested candles minus the unfillable ones, plus T0 and T0 + 60 from the dashboard; T0 - 60 exists once
  const expected = stored("1-MINUTE", 61, T0 - 60).filter((c) => c.t % 180 !== 0 || c.t === T0 - 60).length + 2;
  expect(stats.count).toBe(expected);
  await expect(page.getByTestId("candle-status")).toContainText("3 candles could not be filled from Bybit.");
  expect(h.errors).toEqual([]);
});

test("the new sizes 3 m, 5 m, 15 m, 30 m, 1 h, 4 h and 1 d render with their own history", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  const sizes: [string, string][] = [["3 m", "3-MINUTE"], ["5 m", "5-MINUTE"], ["15 m", "15-MINUTE"], ["30 m", "30-MINUTE"], ["1 h", "1-HOUR"], ["4 h", "4-HOUR"], ["1 d", "1-DAY"]];
  for (const [label, id] of sizes) {
    await pick(page, label);
    await expect(chart(page)).toHaveAttribute("data-interval", id);
    await expect(chart(page)).toHaveAttribute("data-count", "300");
    await expect(chart(page)).toHaveAttribute("data-last-t", String(T0 - seconds[id]));
    await expect(sizeSelect(page)).toHaveValue(id);
    await expect(chart(page).locator("canvas").first()).toBeVisible();
  }
  expect(h.klineCalls.filter((c) => c.limit === null).map((c) => c.interval)).toEqual(sizes.map((s) => s[1]));
  expect(h.barCalls).toEqual([]);
  expect(h.errors).toEqual([]);
});

test("a new size can be configured in a panel and is kept as a valid interval", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await page.getByRole("button", { name: "Edit layout" }).click();
  await page.getByRole("button", { name: /Configure BTCUSDT/ }).click();
  const select = page.getByRole("group", { name: "Configure BTCUSDT" }).getByLabel("Interval");
  await expect(select.locator("option")).toHaveText(["1 s (live)", "5 s", "10 s", "15 s", "30 s", "1 m", "3 m", "5 m", "15 m", "30 m", "1 h", "4 h", "1 d"]);
  await select.selectOption("4-HOUR");
  await expect(chart(page)).toHaveAttribute("data-interval", "4-HOUR");
});

test("the forming candle of a 10 s chart grows from the 1 s readings and the real candle replaces it", async ({ page }) => {
  // stored 10 s candles end at T0 (closed). The dashboard buffer holds the 1 s candles T0 + 10 ... T0 + 12 of the period now forming
  const h = await setup(page, {
    klines: () => ({ candles: [] }),
    live: (i) => (i === "1-SECOND" ? [row(T0 + 10, 100, 103, 99, 102, 1), row(T0 + 11, 102, 104, 101, 103, 2), row(T0 + 12, 103, 105, 100, 101, 3)] : []),
  });
  await page.route("**/api/data/bars**", (route) => {
    const interval = new URL(route.request().url()).searchParams.get("interval") ?? "";
    const candles = stored(interval, 100);
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ found: true, count: candles.length, candles }) });
  });
  await page.goto("/live");
  await expect(chart(page)).toHaveAttribute("data-forming", "off"); // 1 s: no finer reading, no forming candle
  await pick(page, "10 s");
  await expect(chart(page)).toHaveAttribute("data-count", "100");
  await expect(chart(page)).toHaveAttribute("data-forming", "on");
  await expect(chart(page)).toHaveAttribute("data-forming-t", String(T0 + 10));
  await expect(chart(page)).toHaveAttribute("data-forming-o", "100");
  await expect(chart(page)).toHaveAttribute("data-forming-h", "105");
  await expect(chart(page)).toHaveAttribute("data-forming-l", "99");
  await expect(chart(page)).toHaveAttribute("data-forming-c", "101");
  const note = page.getByTestId("candle-forming");
  await expect(note).toContainText("live");
  await expect(note).toContainText("101");
  await expect(chart(page)).toHaveAttribute("data-count", "100"); // the forming candle is not counted as stored

  // the next readings: high and close move, open and low stay
  h.push({ candles: { [BTC]: { "1-SECOND": [tuple(row(T0 + 13, 101, 110, 100, 108, 1))] } } });
  await expect(chart(page)).toHaveAttribute("data-forming-h", "110");
  await expect(chart(page)).toHaveAttribute("data-forming-c", "108");
  await expect(chart(page)).toHaveAttribute("data-forming-o", "100");
  await expect(chart(page)).toHaveAttribute("data-forming-l", "99");
  await expect(chart(page)).toHaveAttribute("data-count", "100");

  // the real 10 s candle arrives: it replaces the forming one (one more candle, no forming candle)
  h.push({ candles: { [BTC]: { "10-SECOND": [tuple(row(T0 + 10, 100, 111, 99, 109, 7))] } } });
  await expect(chart(page)).toHaveAttribute("data-count", "101");
  await expect(chart(page)).toHaveAttribute("data-last-t", String(T0 + 10));
  await expect(chart(page)).toHaveAttribute("data-forming", "off");
  await expect(page.getByTestId("candle-forming")).toHaveCount(0);

  // the next period starts with the next reading
  h.push({ candles: { [BTC]: { "1-SECOND": [tuple(row(T0 + 20, 109, 112, 108, 111, 1))] } } });
  await expect(chart(page)).toHaveAttribute("data-forming-t", String(T0 + 20));
  await expect(chart(page)).toHaveAttribute("data-forming-o", "109");
  await expect(chart(page)).toHaveAttribute("data-count", "101");
  // across three periods the forming series never holds an old hollow candle: one point at most
  await expect(chart(page)).toHaveAttribute("data-forming-points", "1");
  h.push({ candles: { [BTC]: { "1-SECOND": [tuple(row(T0 + 30, 111, 113, 110, 112, 1))] } } });
  await expect(chart(page)).toHaveAttribute("data-forming-t", String(T0 + 30));
  await expect(chart(page)).toHaveAttribute("data-forming-points", "1");
  h.push({ candles: { [BTC]: { "1-SECOND": [tuple(row(T0 + 40, 112, 114, 111, 113, 1))] } } });
  await expect(chart(page)).toHaveAttribute("data-forming-t", String(T0 + 40));
  await expect(chart(page)).toHaveAttribute("data-forming-points", "1");
  expect(h.errors).toEqual([]);
});

test("the forming candle of a 5 m chart is folded from the 1 m candles and the minute in progress", async ({ page }) => {
  const h = await setup(page, {
    // the 5 m history ends with the candle that opened at T0 - 300
    klines: (i) => {
      if (i === "1-MINUTE") return { candles: [row(T0, 100, 104, 99, 103, 10), row(T0 + 60, 103, 108, 102, 106, 20)] }; // the seed of the current period
      return { candles: stored(i, 100, T0 - 300) };
    },
    live: (i) => (i === "1-MINUTE" ? [row(T0 + 60, 103, 108, 102, 106, 20), row(T0 + 120, 106, 107, 95, 96, 30)] : i === "1-SECOND" ? [row(T0 + 180, 96, 100, 94, 99, 1)] : []),
  });
  await page.goto("/live");
  await pick(page, "5 m");
  await expect(chart(page)).toHaveAttribute("data-count", "100");
  await expect(chart(page)).toHaveAttribute("data-forming-t", String(T0));
  await expect(chart(page)).toHaveAttribute("data-forming-o", "100");
  await expect(chart(page)).toHaveAttribute("data-forming-h", "108");
  await expect(chart(page)).toHaveAttribute("data-forming-l", "94");
  await expect(chart(page)).toHaveAttribute("data-forming-c", "99");
  // the seed was asked for the minutes of the current period only, within the cap
  const seed = h.klineCalls.find((c) => c.interval === "1-MINUTE");
  expect(seed).toBeTruthy();
  expect(Number(seed?.start) % 60).toBe(0);
  expect(Number(seed?.limit)).toBeGreaterThan(0);
  expect(Number(seed?.limit)).toBeLessThanOrEqual(1500);

  // another second of the same minute: the close moves
  h.push({ candles: { [BTC]: { "1-SECOND": [tuple(row(T0 + 181, 99, 101, 98, 100, 1))] } } });
  await expect(chart(page)).toHaveAttribute("data-forming-c", "100");

  // a minute of the NEXT 5 m period arrives: the finished period is shown as closed (nobody streams 5 m), a new one forms,
  // and the real candle is fetched from the history shortly after
  h.push({ candles: { [BTC]: { "1-MINUTE": [tuple(row(T0 + 180, 96, 100, 94, 100, 2)), tuple(row(T0 + 240, 100, 101, 99, 100.5, 2)), tuple(row(T0 + 300, 100.5, 102, 100, 101, 3))] } } });
  await expect(chart(page)).toHaveAttribute("data-forming-t", String(T0 + 300));
  await expect(chart(page)).toHaveAttribute("data-count", "101");
  await expect(chart(page)).toHaveAttribute("data-last-t", String(T0));
  await expect(chart(page)).toHaveAttribute("data-forming-points", "1");
  // and a third period: the promoted candle is a closed one, the forming series still holds one point
  h.push({ candles: { [BTC]: { "1-MINUTE": [tuple(row(T0 + 600, 101, 103, 100, 102, 3))] } } });
  await expect(chart(page)).toHaveAttribute("data-forming-t", String(T0 + 600));
  await expect(chart(page)).toHaveAttribute("data-forming-points", "1");
  expect(h.errors).toEqual([]);
});

test("a promoted 5 m candle is replaced by the real one fetched shortly after its period", async ({ page }) => {
  const h = await setup(page, {
    // the 5 m history ends with the candle that opened at T0 - 300
    klines: (i) => {
      if (i === "1-MINUTE") return { candles: [row(T0, 100, 104, 99, 103, 10), row(T0 + 60, 103, 108, 102, 106, 20)] }; // the seed of the current period
      return { candles: stored(i, 100, T0 - 300) };
    },
    live: (i) => (i === "1-MINUTE" ? [row(T0 + 60, 103, 108, 102, 106, 20), row(T0 + 120, 106, 107, 95, 96, 30)] : i === "1-SECOND" ? [row(T0 + 180, 96, 100, 94, 99, 1)] : []),
  });
  await page.goto("/live");
  await pick(page, "5 m");
  await expect(chart(page)).toHaveAttribute("data-count", "100");
  await expect(chart(page)).toHaveAttribute("data-forming-t", String(T0));
  await expect(chart(page)).toHaveAttribute("data-forming-o", "100");
  await expect(chart(page)).toHaveAttribute("data-forming-h", "108");
  await expect(chart(page)).toHaveAttribute("data-forming-l", "94");
  await expect(chart(page)).toHaveAttribute("data-forming-c", "99");
  // the seed was asked for the minutes of the current period only, within the cap
  const seed = h.klineCalls.find((c) => c.interval === "1-MINUTE");
  expect(seed).toBeTruthy();
  expect(Number(seed?.start) % 60).toBe(0);
  expect(Number(seed?.limit)).toBeGreaterThan(0);
  expect(Number(seed?.limit)).toBeLessThanOrEqual(1500);

  // another second of the same minute: the close moves
  h.push({ candles: { [BTC]: { "1-SECOND": [tuple(row(T0 + 181, 99, 101, 98, 100, 1))] } } });
  await expect(chart(page)).toHaveAttribute("data-forming-c", "100");

  // a minute of the NEXT 5 m period arrives: the finished period is shown as closed (nobody streams 5 m), a new one forms,
  // and the real candle is fetched from the history shortly after
  h.push({ candles: { [BTC]: { "1-MINUTE": [tuple(row(T0 + 180, 96, 100, 94, 100, 2)), tuple(row(T0 + 240, 100, 101, 99, 100.5, 2)), tuple(row(T0 + 300, 100.5, 102, 100, 101, 3))] } } });
  await expect(chart(page)).toHaveAttribute("data-forming-t", String(T0 + 300));
  await expect(chart(page)).toHaveAttribute("data-count", "101");
  await expect(chart(page)).toHaveAttribute("data-last-t", String(T0));
  await expect(chart(page)).toHaveAttribute("data-forming-points", "1");
  await expect.poll(() => h.klineCalls.filter((c) => c.interval === "5-MINUTE" && c.start === String(T0)).length, { timeout: 15_000 }).toBe(1);
  expect(h.errors).toEqual([]);
});

test("a rate-limited fill is asked once more after about a minute and the gap fills", async ({ page }) => {
  let calls = 0;
  const h = await setup(page, {
    klines: (i) => {
      calls += 1;
      return calls === 1
        ? { candles: stored(i, 55, T0 - 60), missing: 5, status: "rate_limited" }
        : { candles: stored(i, 60, T0 - 60), filled: 5 };
    },
  });
  await page.clock.install();
  await page.goto("/live");
  await pick(page, "1 m");
  await expect(chart(page)).toHaveAttribute("data-count", "55");
  await expect(page.getByTestId("candle-status")).toContainText("5 candles could not be filled from Bybit.");
  expect(h.klineCalls.filter((c) => c.interval === "1-MINUTE").length).toBe(1);
  await page.clock.fastForward(66_000);
  await expect(chart(page)).toHaveAttribute("data-count", "60");
  await expect(chart(page)).toHaveAttribute("data-filled", "5");
  await expect(page.getByTestId("candle-status")).not.toContainText("could not be filled");
  expect(h.klineCalls.filter((c) => c.interval === "1-MINUTE").length).toBe(2);
  // no retry loop: a quiet chart asks nothing more
  await page.clock.fastForward(200_000);
  expect(h.klineCalls.filter((c) => c.interval === "1-MINUTE").length).toBe(2);
  expect(h.errors).toEqual([]);
});

test("a failed retry keeps the caption and does not retry again", async ({ page }) => {
  const h = await setup(page, { klines: (i) => ({ candles: stored(i, 55, T0 - 60), missing: 5, status: "error" }) });
  await page.clock.install();
  await page.goto("/live");
  await pick(page, "1 m");
  await expect(chart(page)).toHaveAttribute("data-count", "55");
  await page.clock.fastForward(66_000);
  await expect.poll(() => h.klineCalls.filter((c) => c.interval === "1-MINUTE").length).toBe(2);
  await page.clock.fastForward(200_000);
  expect(h.klineCalls.filter((c) => c.interval === "1-MINUTE").length).toBe(2);
  await expect(page.getByTestId("candle-status")).toContainText("could not be filled");
  expect(h.errors).toEqual([]);
});

test("a reconnect of the monitor socket reloads the history, so a gap while it was down is backfilled", async ({ page }) => {
  let n = 60;
  const h = await setup(page, { klines: (i) => ({ candles: stored(i, n, T0 - 60), filled: n > 60 ? n - 60 : 0 }) });
  await page.goto("/live");
  await pick(page, "1 m");
  await expect(chart(page)).toHaveAttribute("data-count", "60");
  n = 75; // while the socket was down 15 candles were filled
  h.sockets[h.sockets.length - 1].close();
  await expect(chart(page)).toHaveAttribute("data-count", "75", { timeout: 15_000 });
  await expect(chart(page)).toHaveAttribute("data-filled", "15");
  expect(h.klineCalls.filter((c) => c.interval === "1-MINUTE" && c.limit === null).length).toBeGreaterThanOrEqual(2);
  expect(h.errors).toEqual([]);
});

test("an older platform API (no klines endpoint) degrades: 1 m falls back to the catalog candles, longer sizes show live data and a note", async ({ page }) => {
  const h = await setup(page, { oldApi: true, live: (i) => (i === "1-MINUTE" ? [row(T0, 100, 104, 99, 103, 10), row(T0 + 60, 103, 108, 102, 106, 20)] : []) });
  await page.goto("/live");
  await expect(page.getByRole("heading", { name: "BTCUSDT" })).toBeVisible();
  await pick(page, "1 m");
  await expect(chart(page)).toHaveAttribute("data-status", "ready");
  await expect(chart(page)).toHaveAttribute("data-count", "121"); // 120 catalog candles (ending at T0) + the dashboard's T0 + 60
  expect(h.barCalls).toEqual(["1-MINUTE"]);
  await pick(page, "5 m");
  await expect(chart(page)).toHaveAttribute("data-interval", "5-MINUTE");
  await expect(page.getByTestId("candle-status")).toContainText("needs an updated platform API");
  await expect(chart(page)).toHaveAttribute("data-count", "0");
  await expect(chart(page).locator("canvas").first()).toBeVisible();
  // the forming candle is still built from the live minutes
  await expect(chart(page)).toHaveAttribute("data-forming", "on");
  expect(h.errors).toEqual([]);
});
