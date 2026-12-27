// Patch D72: the Monitor says so when its open positions differ from the node's own paper account. `status.monitor_note`
// (absent while there is nothing to say) is one plain line; the page shows it as a warning, and removes it when a later
// update no longer carries it. /api, /monitor/api and the /monitor/ws WebSocket are mocked.

import { expect, test, type Page, type WebSocketRoute } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const T0 = 1_800_000_000;
const NOTE = "The Monitor's open positions differ from the paper account's. The account's own balance and equity are shown, not the Monitor's sums.";

const baseStatus = { environment: "demo", paper: true, mode: "DATA-ONLY", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 640, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100, streams_note: null };
const inst = (id: string) => ({ instrument_id: id, quote: { bid: "100", ask: "101", ts: T0 }, mid: "100.5", spread: "1", spread_bps: 99, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0, 100.5]] });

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
    ws.send(JSON.stringify({ type: "snapshot", status, instruments: { [BTC]: inst(BTC) }, accounts: [], positions: [], orders: [], events: [] }));
  });
  h.push = (next) => h.sockets[h.sockets.length - 1].send(JSON.stringify({ type: "update", status: next, instruments: {}, accounts: [], positions: [], orders: [], removed: { positions: [], orders: [] }, events: [] }));
  return h;
}

const noteBox = (page: Page) => page.getByTestId("monitor-note");

test("no note: no warning", async ({ page }) => {
  const h = await setup(page, baseStatus);
  await page.goto("/live");
  await expect(page.getByTestId("candle-chart").first()).toBeVisible();
  await expect(noteBox(page)).toHaveCount(0);
  expect(h.errors).toEqual([]);
});

test("a note in the snapshot is shown as one warning line", async ({ page }) => {
  const h = await setup(page, { ...baseStatus, monitor_note: NOTE });
  await page.goto("/live");
  await expect(noteBox(page)).toHaveCount(1);
  await expect(noteBox(page)).toContainText("The Monitor's open positions differ from the paper account's.");
  expect(h.errors).toEqual([]);
});

test("the warning appears with an update and goes when the note is gone", async ({ page }) => {
  const h = await setup(page, baseStatus);
  await page.goto("/live");
  await expect(page.getByTestId("candle-chart").first()).toBeVisible();
  await expect(noteBox(page)).toHaveCount(0);
  h.push({ ...baseStatus, monitor_note: NOTE });
  await expect(noteBox(page)).toHaveCount(1);
  h.push(baseStatus);
  await expect(noteBox(page)).toHaveCount(0);
  expect(h.errors).toEqual([]);
});

test("a value that is not a text is no warning", async ({ page }) => {
  const h = await setup(page, { ...baseStatus, monitor_note: { text: NOTE } });
  await page.goto("/live");
  await expect(page.getByTestId("candle-chart").first()).toBeVisible();
  await expect(noteBox(page)).toHaveCount(0);
  expect(h.errors).toEqual([]);
});
