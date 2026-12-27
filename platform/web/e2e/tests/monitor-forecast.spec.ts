// Patch 5.4: Kronos "ghost candles" and the forecast panel on a Monitor chart card. /api (incl. GET /api/forecast/chart),
// the dashboard's /monitor/api/* and the /monitor/ws WebSocket are mocked; the chart canvas cannot be inspected, so the
// chart exposes what it draws in data-* attributes (data-ghost*, as the strategy overlays do in 4.2).

import { expect, test, type Page } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const STRAT = "GraphStrategy-k1";
const NOW = Math.floor(Date.now() / 1000);
// an API from before Patch D73 still sends this `command` field; the page no longer shows it
const OLD_COMMAND = "docker compose --profile forecast up -d forecaster";
const STEP: Record<string, number> = { "1-MINUTE": 60, "5-MINUTE": 300, "1-HOUR": 3600 };

const status = { environment: "demo", paper: true, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 };
const snapshot = {
  type: "snapshot",
  status,
  instruments: { [BTC]: { instrument_id: BTC, quote: { bid: "100", ask: "100", ts: NOW }, mid: "100", spread: "0.1", spread_bps: 0.01, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[NOW, 100]] } },
  accounts: [],
  positions: [],
  orders: [],
  events: [],
  strategies: { [STRAT]: { name: "BTC Kronos", version: 1, deployment_id: "dep-k", instrument_id: BTC } },
};

const META = {
  m: "kr000001",
  cv: 26,
  bs: 60,
  b: [
    { k: "2.value", c: "src", l: "Price field", n: "price", p: "price", o: [] },
    { k: "5.close", c: "ind", l: "Kronos forecast (128,10) Predicted close", n: "kronos_forecast", p: "price", o: [["bar", "2.value"]] },
    { k: "5.high", c: "ind", l: "Kronos forecast (128,10) Predicted high", n: "kronos_forecast", p: "price", o: [["bar", "2.value"]] },
    { k: "5.low", c: "ind", l: "Kronos forecast (128,10) Predicted low", n: "kronos_forecast", p: "price", o: [["bar", "2.value"]] },
    { k: "5.pct", c: "ind", l: "Kronos forecast (128,10) Change", n: "kronos_forecast", p: "osc", o: [["bar", "2.value"]] },
    { k: "5.fresh", c: "cond", l: "Kronos forecast (128,10) Fresh", n: "kronos_forecast", p: "osc", o: [["bar", "2.value"]] },
  ],
  a: [],
};
const BAR = NOW - (NOW % 60);
const KRONOS_BAR = { t: BAR, c: 100, x: { "2.value": 100, "5.close": 101.25, "5.high": 101.9, "5.low": 99.4, "5.pct": 1.25, "5.fresh": true }, g: [], p: null, l: {}, q: [0, 0, 0], tc: 0 };

interface Options {
  /** the forecaster: answers in order (the last one repeats) */
  answers?: ("ready" | "ready_old" | "off" | "busy" | "bad_candles")[];
  /** a strategy with a Kronos block runs on BTC */
  strategy?: boolean;
  samples2?: boolean;
}

interface Harness {
  errors: string[];
  forecastCalls: URLSearchParams[];
  latestCalls: string[];
}

function ready(interval: string, samples2: boolean, behind = 0) {
  const step = STEP[interval];
  const nowS = Math.floor(Date.now() / 1000);
  const anchor = Math.floor(nowS / step) * step - step - behind * step;
  const candles = Array.from({ length: 20 }, (_, k) => ({ t: anchor + step * (k + 1), o: 100 + k * 0.1, h: 100.4 + k * 0.1, l: 99.8 + k * 0.1, c: 100.2 + k * 0.1, v: 1 }));
  return {
    state: "ready",
    instrument_id: BTC,
    interval,
    bar_type: `${BTC}-${interval}-LAST-EXTERNAL`,
    lookback: 256,
    horizon: 20,
    samples: 1,
    seed: 42,
    interval_seconds: step,
    server_time: nowS,
    cached: false,
    anchor: { t: anchor, closed_at: anchor + step, close: 100.0 },
    candles,
    band: samples2 ? candles.map((c) => ({ t: c.t, p10: c.c - 0.5, p50: c.c, p90: c.c + 0.5 })) : null,
    summary: { close: 102.1, high: 102.4, low: 99.8, spread: samples2 ? 1 : null, base_close: 100, pct: 2.1, high_pct: 2.4, low_pct: -0.2 },
    model: { name: "NeoQuasar/Kronos-small", revision: "901c26c13326", tokenizer: "NeoQuasar/Kronos-Tokenizer-base", kronos_commit: "67b630e67f6a", torch: "2.12.1+cpu", code_version: "5.2a-1" },
    elapsed_ms: 410.5,
    computed_at: nowS,
  };
}

async function setup(page: Page, opts: Options = {}): Promise<Harness> {
  const h: Harness = { errors: [], forecastCalls: [], latestCalls: [] };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  const dep = { id: "dep-k", strategy_id: "s", strategy_name: "BTC Kronos", strategy_version: 1, code_sha256: "a", environment: "demo", instrument_id: BTC, risk: {}, dry_run: false, flatten_only: false, places_orders: true, state: "active", created_at: NOW - 5000, stopped_at: null, stop_reason: null, node_state: "loaded", nautilus_strategy_id: STRAT };
  await page.route("**/api/deployments", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ engine: "multi", current: dep, active: [dep], node: { available: true, age_seconds: 1 }, history: [], mainnet_confirm_phrase_required: true }) });
  });
  await page.route("**/monitor/api/candles**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ candles: [] }) }));
  await page.route("**/monitor/api/telemetry/**", (route) => {
    const url = new URL(route.request().url());
    const json = (body: unknown) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
    if (!opts.strategy) return json(url.pathname.endsWith("/latest") && !url.searchParams.get("strategy_id") ? { strategies: [], dropped: 0, server_time: NOW, hours: 6 } : {});
    if (url.pathname.endsWith("/latest")) {
      const id = url.searchParams.get("strategy_id");
      h.latestCalls.push(id ?? "");
      if (!id) return json({ strategies: [{ strategy_id: STRAT, instrument_id: BTC, bars: 12, events: 0, age_s: 1, bar: { ...KRONOS_BAR, x: undefined } }], dropped: 0, server_time: NOW, hours: 6 });
      return json({ strategy_id: STRAT, instrument_id: BTC, bars: 12, events: 0, age_s: 1, bar: KRONOS_BAR, meta: META, recent: [], server_time: NOW, hours: 6 });
    }
    if (url.pathname.endsWith("/log")) return json({ entries: [], hours: 6, server_time: NOW });
    return json({ strategy_id: STRAT, series: {}, server_time: NOW });
  });
  let n = 0;
  await page.route("**/api/forecast/chart**", (route) => {
    const q = new URL(route.request().url()).searchParams;
    h.forecastCalls.push(q);
    const answers = opts.answers ?? ["ready"];
    const kind = answers[Math.min(n++, answers.length - 1)];
    const json = (status: number, body: unknown) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (kind === "off") return json(503, { error: "forecaster_unavailable", message: `The Kronos forecaster is not running or not reachable (the forecaster is not reachable (URLError)). It starts with the lab by itself, so it may still be starting.`, command: OLD_COMMAND, forecaster: { reachable: false, message: "x" } });
    if (kind === "busy") return json(200, { state: "busy", reason: "live_priority", message: "a deployed Kronos strategy is asking for its forecast now; the Monitor waits", retry_after: 3, interval_seconds: STEP[q.get("interval") ?? "1-MINUTE"], lookback: 256 });
    if (kind === "bad_candles") return json(200, { state: "insufficient_data", message: "fewer than 256 consecutive closed 1-MINUTE candles are available for this coin", interval_seconds: 60, lookback: 256 });
    return json(200, ready(q.get("interval") ?? "1-MINUTE", !!opts.samples2, kind === "ready_old" ? 1 : 0));
  });
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => ws.send(JSON.stringify(snapshot)));
  return h;
}

const card = (page: Page) => page.locator(`[data-testid="monitor-panel"][data-instrument="${BTC}"]`);
const chart = (page: Page) => card(page).getByTestId("candle-chart");
const pickInterval = (page: Page, id: string) => card(page).getByTestId("candle-interval").selectOption(id);

test("the Forecast toggle is off by default and nothing is requested until it is switched on", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await pickInterval(page, "1-MINUTE");
  const toggle = card(page).getByTestId("forecast-toggle");
  await expect(toggle).toBeVisible();
  await expect(toggle).toHaveAttribute("aria-pressed", "false");
  await expect(chart(page)).toHaveAttribute("data-ghost", "off");
  await expect(card(page).getByTestId("forecast-panel")).toHaveCount(0);
  await page.waitForTimeout(500);
  expect(h.forecastCalls).toEqual([]);

  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-pressed", "true");
  await expect(chart(page)).toHaveAttribute("data-ghost", "on");
  expect(h.forecastCalls).toHaveLength(1);
  const q = h.forecastCalls[0];
  expect([q.get("instrument_id"), q.get("interval"), q.get("lookback"), q.get("horizon"), q.get("samples")]).toEqual([BTC, "1-MINUTE", "256", "20", "1"]);

  await toggle.click(); // and off again: the ghost candles and the panel go away
  await expect(chart(page)).toHaveAttribute("data-ghost", "off");
  await expect(card(page).getByTestId("forecast-panel")).toHaveCount(0);
  expect(h.errors).toEqual([]);
});

test("ghost candles come after the last closed candle, one bar apart, and the panel shows the forecast", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await pickInterval(page, "1-MINUTE");
  await card(page).getByTestId("forecast-toggle").click();
  const c = chart(page);
  await expect(c).toHaveAttribute("data-ghost", "on");
  const anchor = Number(await c.getAttribute("data-ghost-anchor-t"));
  expect(anchor % 60).toBe(0);
  await expect(c).toHaveAttribute("data-ghost-count", "20");
  await expect(c).toHaveAttribute("data-ghost-first-t", String(anchor + 60));
  await expect(c).toHaveAttribute("data-ghost-last-t", String(anchor + 20 * 60));
  await expect(c).toHaveAttribute("data-ghost-band", "off");

  const panel = card(page).getByTestId("forecast-panel");
  await expect(panel).toHaveAttribute("data-state", "ready");
  await expect(panel.getByTestId("forecast-coin")).toContainText("BTCUSDT");
  await expect(panel.getByTestId("forecast-coin")).toContainText("1 m");
  await expect(panel.getByTestId("forecast-made")).toContainText("closed then");
  await expect(panel.getByTestId("forecast-close")).toHaveText("102.100");
  await expect(panel.getByTestId("forecast-pct")).toHaveText("+2.10%");
  await expect(panel.getByTestId("forecast-high")).toContainText("102.400");
  await expect(panel.getByTestId("forecast-low")).toContainText("99.800");
  await expect(panel.getByTestId("forecast-spread")).toContainText("samples");
  await expect(panel.getByTestId("forecast-window")).toContainText("256 / 20");
  await expect(panel.getByTestId("forecast-sampling")).toHaveText("1 / 42");
  await expect(panel.getByTestId("forecast-model")).toHaveText("NeoQuasar/Kronos-small @ 901c26c13326");
  await expect(panel.getByTestId("forecast-stale")).toHaveAttribute("data-behind", "0");
  await expect(panel.getByTestId("forecast-stale")).toContainText("current");

  // a longer candle: the ghost candles follow ITS bar length
  await pickInterval(page, "5-MINUTE");
  await expect(c).toHaveAttribute("data-interval", "5-MINUTE");
  await expect(c).toHaveAttribute("data-ghost-count", "20");
  const anchor5 = Number(await c.getAttribute("data-ghost-anchor-t"));
  expect(anchor5 % 300).toBe(0);
  await expect(c).toHaveAttribute("data-ghost-first-t", String(anchor5 + 300));
  expect(h.forecastCalls.at(-1)?.get("interval")).toBe("5-MINUTE");
  expect(h.errors).toEqual([]);
});

test("with samples >= 2 the p10 - p90 band is drawn and the spread is shown", async ({ page }) => {
  await setup(page, { samples2: true });
  await page.goto("/live");
  await pickInterval(page, "1-MINUTE");
  await card(page).getByTestId("forecast-toggle").click();
  await expect(chart(page)).toHaveAttribute("data-ghost-band", "on");
  await expect(card(page).getByTestId("forecast-spread")).toHaveText("1.0000");
});

test("when the forecaster is off the panel says so, that it starts with the lab, and no ghost candles are drawn", async ({ page }) => {
  const h = await setup(page, { answers: ["off"] });
  await page.goto("/live");
  await pickInterval(page, "1-MINUTE");
  await card(page).getByTestId("forecast-toggle").click();
  const panel = card(page).getByTestId("forecast-panel");
  await expect(panel).toHaveAttribute("data-state", "unavailable");
  await expect(panel.getByTestId("forecast-unavailable")).toContainText("off or not reachable");
  await expect(panel.getByTestId("forecast-unavailable")).toContainText("no ghost candles");
  await expect(panel.getByTestId("forecast-starts-itself")).toContainText("starts with the lab by itself");
  // an old API's command field is not shown
  await expect(panel).not.toContainText("docker");
  await expect(panel.getByTestId("forecast-command")).toHaveCount(0);
  await expect(chart(page)).toHaveAttribute("data-ghost", "off");
  await expect(chart(page)).toHaveAttribute("data-ghost-count", "0");
  expect(h.errors).toEqual([]);
});

test("a busy forecaster shows a retrying state, then the ghost candles appear by themselves", async ({ page }) => {
  const h = await setup(page, { answers: ["busy", "ready"] });
  await page.goto("/live");
  await pickInterval(page, "1-MINUTE");
  await card(page).getByTestId("forecast-toggle").click();
  const panel = card(page).getByTestId("forecast-panel");
  await expect(panel).toHaveAttribute("data-state", "busy");
  await expect(panel.getByTestId("forecast-wait")).toContainText("Live strategies come first");
  await expect(chart(page)).toHaveAttribute("data-ghost", "off");
  await expect(chart(page)).toHaveAttribute("data-ghost", "on", { timeout: 15_000 });
  await expect(panel).toHaveAttribute("data-state", "ready");
  expect(h.forecastCalls.length).toBeGreaterThanOrEqual(2);
});

test("too few candles is said plainly and draws nothing", async ({ page }) => {
  await setup(page, { answers: ["bad_candles"] });
  await page.goto("/live");
  await pickInterval(page, "1-MINUTE");
  await card(page).getByTestId("forecast-toggle").click();
  await expect(card(page).getByTestId("forecast-panel")).toHaveAttribute("data-state", "insufficient_data");
  await expect(card(page).getByTestId("forecast-wait")).toContainText("fewer than 256");
  await expect(chart(page)).toHaveAttribute("data-ghost", "off");
});

test("second candles have no Forecast toggle and ask nothing", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  for (const id of ["1-SECOND", "5-SECOND", "15-SECOND", "30-SECOND"]) {
    await pickInterval(page, id);
    await expect(chart(page)).toHaveAttribute("data-interval", id);
    await expect(card(page).getByTestId("forecast-toggle"), id).toHaveCount(0);
  }
  // switching a chart that has the forecast on to a second size removes the panel and the ghost, and nothing more is asked
  await pickInterval(page, "1-MINUTE");
  await card(page).getByTestId("forecast-toggle").click();
  await expect(chart(page)).toHaveAttribute("data-ghost", "on");
  const calls = h.forecastCalls.length;
  await pickInterval(page, "5-SECOND");
  await expect(chart(page)).toHaveAttribute("data-ghost", "off");
  await expect(card(page).getByTestId("forecast-panel")).toHaveCount(0);
  await page.waitForTimeout(500);
  expect(h.forecastCalls.length).toBe(calls);
  // the line chart has no candles to forecast either
  await card(page).getByRole("button", { name: "Line", exact: true }).click();
  await expect(card(page).getByTestId("forecast-toggle")).toHaveCount(0);
});

test("a running strategy's own Kronos forecast is listed and labelled as the strategy's", async ({ page }) => {
  const h = await setup(page, { strategy: true });
  await page.goto("/live");
  await pickInterval(page, "1-MINUTE");
  await card(page).getByTestId("forecast-toggle").click();
  const row = card(page).getByTestId("forecast-strategy-row");
  await expect(row).toHaveCount(1);
  await expect(card(page).getByTestId("forecast-strategy")).toContainText("BTC Kronos");
  await expect(card(page).getByTestId("forecast-strategy")).toContainText("the strategy's own forecast");
  await expect(row).toContainText("Kronos forecast (128,10)");
  await expect(row.locator('[data-field="close"]')).toHaveText("101.250");
  await expect(row.locator('[data-field="high"]')).toHaveText("101.900");
  await expect(row.locator('[data-field="low"]')).toHaveText("99.400");
  await expect(row.locator('[data-field="pct"]')).toHaveText("+1.25%");
  await expect(row).toHaveAttribute("data-fresh", "true");
  // it comes from the telemetry the page already reads: the chart's own forecast request names no strategy
  expect(h.forecastCalls.every((q) => !q.has("strategy_id"))).toBe(true);
  expect(h.latestCalls).toContain(STRAT);
});

test("the strategy's forecast is still listed when the forecaster is off, and a chart without a Kronos strategy lists none", async ({ page }) => {
  await setup(page, { strategy: true, answers: ["off"] });
  await page.goto("/live");
  await pickInterval(page, "1-MINUTE");
  await card(page).getByTestId("forecast-toggle").click();
  await expect(card(page).getByTestId("forecast-panel")).toHaveAttribute("data-state", "unavailable");
  await expect(card(page).getByTestId("forecast-strategy-row")).toHaveCount(1);

  const plain = await page.context().newPage();
  await setup(plain);
  await plain.goto("/live");
  await pickInterval(plain, "1-MINUTE");
  await card(plain).getByTestId("forecast-toggle").click();
  await expect(card(plain).getByTestId("forecast-panel")).toHaveAttribute("data-state", "ready");
  await expect(card(plain).getByTestId("forecast-strategy-row")).toHaveCount(0);
});

test("the panel can be collapsed without switching the ghost candles off", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await pickInterval(page, "1-MINUTE");
  await card(page).getByTestId("forecast-toggle").click();
  const panel = card(page).getByTestId("forecast-panel");
  await expect(panel.getByTestId("forecast-ready")).toBeVisible();
  await panel.getByTestId("forecast-collapse").click();
  await expect(panel.getByTestId("forecast-ready")).toHaveCount(0);
  await expect(chart(page)).toHaveAttribute("data-ghost", "on");
  await panel.getByTestId("forecast-collapse").click();
  await expect(panel.getByTestId("forecast-ready")).toBeVisible();
});

test("a busy answer after a ready one keeps the ghost candles, marked stale, and never draws one on a real candle", async ({ page }) => {
  // the forecast on show was made one closed bar ago (a 1-hour chart: no bar closes during the test); the next ask is busy
  await setup(page, { answers: ["ready_old", "busy"] });
  await page.goto("/live");
  await pickInterval(page, "1-HOUR");
  await card(page).getByTestId("forecast-toggle").click();
  const c = chart(page);
  const panel = card(page).getByTestId("forecast-panel");
  await expect(c).toHaveAttribute("data-ghost", "on");
  await expect(panel.getByTestId("forecast-stale")).toHaveAttribute("data-behind", "1");
  const anchor = Number(await c.getAttribute("data-ghost-anchor-t"));
  const newestClosed = anchor + 3600;
  // the predicted candle for the bar that has already closed is left out: the first ghost candle is the one forming now
  await expect(c).toHaveAttribute("data-ghost-first-t", String(newestClosed + 3600));
  await expect(c).toHaveAttribute("data-ghost-count", "19");
  // the next poll is busy: the panel says so, the ghost candles stay
  await expect(panel).toHaveAttribute("data-state", "busy", { timeout: 20_000 });
  await expect(panel.getByTestId("forecast-wait")).toContainText("Live strategies come first");
  await expect(panel.getByTestId("forecast-stale")).toContainText("1 behind");
  await expect(c).toHaveAttribute("data-ghost", "on");
  await expect(c).toHaveAttribute("data-ghost-first-t", String(newestClosed + 3600));
});

test("default view: with the forecast on, the whole forecast panel is inside the card, nothing scrolls inside it, and the blocks below close up", async ({ page }) => {
  const writes: string[] = [];
  page.on("request", (r) => {
    if (r.url().includes("/monitor/layouts") && r.method() !== "GET") writes.push(r.method());
  });
  await setup(page);
  await page.goto("/live");
  await pickInterval(page, "1-MINUTE");
  await expect(page.getByTestId("monitor-deployments")).toBeVisible(); // the block right under the card in this mock
  const gridBox = (id: string) => page.locator(`[data-panel-id="${id}"]`).getByTestId("panel-box");
  const box = async (l: import("@playwright/test").Locator) => (await l.boundingBox())!;
  const gapBelow = async () => Math.round((await box(gridBox("deployments"))).y - ((await box(card(page))).y + (await box(card(page))).height));
  await expect.poll(gapBelow).toBe(14);
  const closed = await box(card(page));
  await card(page).getByTestId("forecast-toggle").click();
  const panel = card(page).getByTestId("forecast-panel");
  await expect(panel.getByTestId("forecast-ready")).toBeVisible();
  // the card grows with the forecast panel (as before), the panel is entirely inside it, and the card does not scroll inside
  await expect.poll(async () => (await box(card(page))).height).toBeGreaterThan(closed.height + 100);
  await expect.poll(gapBelow).toBe(14);
  const [c, p] = [await box(card(page)), await box(panel)];
  expect(p.y).toBeGreaterThanOrEqual(c.y);
  expect(p.y + p.height).toBeLessThanOrEqual(c.y + c.height + 1);
  const scrolls = await card(page).locator(".inst-body").evaluate((el) => el.scrollHeight > el.clientHeight + 1);
  expect(scrolls, "nothing is behind an inner scrollbar").toBe(false);
  expect(Math.round((await box(card(page).locator(".chart-box").first())).height)).toBe(210);
  // and the same after it shrinks again
  await card(page).getByTestId("forecast-toggle").click();
  await expect.poll(async () => Math.round((await box(card(page))).height)).toBe(Math.round(closed.height));
  await expect.poll(gapBelow).toBe(14);
  await expect(page.getByTestId("layout-dirty")).toHaveCount(0);
  expect(writes, "the growth of a card never reaches a saved layout").toEqual([]);
});
