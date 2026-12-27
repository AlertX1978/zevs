// Patch D55: the Monitor says so when the dashboard does not follow every stream of the node. `status.streams_note`
// (absent or null while all is followed) lists what is left out; the page shows one warning with a line per kind, and
// a chart whose candle feed is among them says in its caption that the live feed stopped. /api, /monitor/api and the
// /monitor/ws WebSocket are mocked.

import { expect, test, type Page, type WebSocketRoute } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const T0 = 1_800_000_000;

const baseStatus = { environment: "demo", paper: true, mode: "DATA-ONLY", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 640, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 };
const inst = (id: string) => ({ instrument_id: id, quote: { bid: "100", ask: "101", ts: T0 }, mid: "100.5", spread: "1", spread_bps: 99, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0, 100.5]] });
const note = (over: Record<string, unknown> = {}) => ({
  limit: 640,
  followed: 640,
  ignored: { heartbeat: 0, events: 0, telemetry: 0, prices: 0, candles: 0 },
  names: [],
  candles_off: [],
  ...over,
});

interface Harness {
  sockets: WebSocketRoute[];
  push: (status: object) => void;
  errors: string[];
}

async function setup(page: Page, status: object): Promise<Harness> {
  const h: Harness = { sockets: [], push: () => {}, errors: [] };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  await page.route("**/monitor/api/candles**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ candles: [] }) }));
  await page.route("**/api/data/bars**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ found: false, count: 0, candles: [] }) }));
  await page.route("**/api/candles/history**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ found: false, count: 0, candles: [], sources: { catalog: 0, bybit: 0 }, missing: [], fill: { status: "none", bybit_calls: 0 } }) }));
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => {
    h.sockets.push(ws);
    ws.send(JSON.stringify({ type: "snapshot", status, instruments: { [BTC]: inst(BTC), [ETH]: inst(ETH) }, accounts: [], positions: [], orders: [], events: [] }));
  });
  h.push = (next) => h.sockets[h.sockets.length - 1].send(JSON.stringify({ type: "update", status: next, instruments: {}, accounts: [], positions: [], orders: [], removed: { positions: [], orders: [] }, events: [] }));
  return h;
}

const warning = (page: Page) => page.getByTestId("streams-warning");

test("every stream followed: no warning and live charts", async ({ page }) => {
  const h = await setup(page, { ...baseStatus, streams_note: null });
  await page.goto("/live");
  await expect(page.getByTestId("candle-chart").first()).toHaveAttribute("data-status", /ready|empty|loading/);
  await expect(warning(page)).toHaveCount(0);
  await expect(page.getByTestId("candle-feed-off")).toHaveCount(0);
  for (const c of await page.getByTestId("candle-chart").all()) await expect(c).toHaveAttribute("data-feed", "live");
  expect(h.errors).toEqual([]);
});

test("an older dashboard (no note at all) shows no warning", async ({ page }) => {
  const h = await setup(page, baseStatus);
  await page.goto("/live");
  await expect(page.getByTestId("candle-chart").first()).toBeVisible();
  await expect(warning(page)).toHaveCount(0);
  expect(h.errors).toEqual([]);
});

test("ignored streams: one warning that says what is missing, per kind", async ({ page }) => {
  const h = await setup(
    page,
    {
      ...baseStatus,
      streams_note: note({
        followed: 640,
        ignored: { heartbeat: 0, events: 2, telemetry: 1, prices: 3, candles: 4 },
        names: ["events.order.GraphStrategy-eth", "events.position.GraphStrategy-eth"],
        candles_off: [[BTC, "5-SECOND"]],
      }),
    },
  );
  await page.goto("/live");
  const w = warning(page);
  await expect(w).toBeVisible();
  await expect(w).toContainText("The monitor follows 640 of the node's streams and has reached its limit");
  await expect(w).toContainText("2 account, order and position streams are not followed (events.order.GraphStrategy-eth, events.position.GraphStrategy-eth)");
  await expect(w).toContainText("missing from Orders, Position history, P&L per strategy and the Strategy ledger");
  await expect(w).toContainText("1 strategy decision stream is not followed");
  await expect(w).toContainText("3 price streams are not followed");
  await expect(w).toContainText("4 candle streams are not followed");
  await expect(w).toContainText("BTCUSDT 5 s and 3 more");
  await expect(w.locator(".alert.warn")).toHaveCount(1);
  expect(h.errors).toEqual([]);
});

test("a chart fed by a stream that is not followed says the live feed stopped; the others stay live", async ({ page }) => {
  const h = await setup(
    page,
    { ...baseStatus, streams_note: note({ ignored: { heartbeat: 0, events: 0, telemetry: 0, prices: 0, candles: 1 }, candles_off: [[BTC, "1-SECOND"]] }) },
  );
  await page.goto("/live");
  const charts = page.getByTestId("candle-chart");
  await expect(charts).toHaveCount(2);
  // the default interval is 1 s: the BTC chart is fed by the stream that is left out, the ETH chart is not
  const btc = page.locator(`[data-testid='candle-chart'][aria-label^='${BTC}']`);
  const eth = page.locator(`[data-testid='candle-chart'][aria-label^='${ETH}']`);
  await expect(btc).toHaveAttribute("data-feed", "off");
  await expect(eth).toHaveAttribute("data-feed", "live");
  await expect(page.getByTestId("candle-feed-off")).toHaveCount(1);
  await expect(page.getByTestId("candle-feed-off")).toContainText("Live feed stopped: the monitor does not follow the 1 s candles of this coin");
  // a longer interval of the same coin is folded from the 1 s candles, so it is marked too
  await page.getByTestId("candle-interval").first().selectOption("10-SECOND");
  await expect(btc).toHaveAttribute("data-interval", "10-SECOND");
  await expect(btc).toHaveAttribute("data-feed", "off");
  expect(h.errors).toEqual([]);
});

test("the warning follows the live status: it appears and goes away without a reload", async ({ page }) => {
  const h = await setup(page, { ...baseStatus, streams_note: null });
  await page.goto("/live");
  await expect(page.getByTestId("candle-chart").first()).toBeVisible();
  await expect(warning(page)).toHaveCount(0);
  h.push({ ...baseStatus, streams_note: note({ ignored: { heartbeat: 0, events: 1, telemetry: 0, prices: 0, candles: 0 }, names: ["events.order.GraphStrategy-zec"] }) });
  await expect(warning(page)).toContainText("1 account, order or position stream is not followed (events.order.GraphStrategy-zec)");
  h.push({ ...baseStatus, streams_note: null });
  await expect(warning(page)).toHaveCount(0);
  expect(h.errors).toEqual([]);
});

const malformed: [string, unknown][] = [
  ["a string", "x"],
  ["a number", 5],
  ["a list", []],
  ["a text limit", { limit: "640" }],
  ["a text for the ignored counts", { limit: 640, followed: 640, ignored: "many" }],
  ["counts that are not whole numbers", note({ ignored: { events: -1, candles: 1.5 } })],
];
for (const [name, bad] of malformed) {
  test(`a malformed note (${name}) is ignored: no warning, no error`, async ({ page }) => {
    const h = await setup(page, { ...baseStatus, streams_note: bad });
    await page.goto("/live");
    await expect(page.getByTestId("candle-chart").first()).toBeVisible();
    await expect(warning(page)).toHaveCount(0);
    await expect(page.getByTestId("candle-feed-off")).toHaveCount(0);
    expect(h.errors).toEqual([]);
  });
}
