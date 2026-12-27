// Patch 4.2 + 4.3: strategy telemetry on the Monitor. Chart overlays (indicator lines, entry / exit / signal markers, live
// stop loss / take profit / trailing lines), the Decision panel (which conditions held, why an order was or was not sent),
// the filterable decision log and the "recompile this strategy to v25" notice. /api (deployments, layouts), the dashboard's
// /monitor/api/* (incl. the three telemetry reads) and the /monitor/ws WebSocket are mocked; the chart canvas cannot be
// inspected, so the chart exposes what it draws in data-* attributes and the card prints a legend.

import { expect, test, type Page } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const A = "GraphStrategy-a1"; // BTC Trend: sends telemetry
const B = "GraphStrategy-b1"; // ETH Break: compiled before v25, sends none
const C = "GraphStrategy-c1"; // SOL Reversion: sends telemetry
const NOW = Math.floor(Date.now() / 1000);
const BAR = NOW - (NOW % 60); // close of the evaluated 1-minute bar

const status = { environment: "demo", paper: true, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 };
const LABELS = {
  [A]: { name: "BTC Trend", version: 3, deployment_id: "dep-a", instrument_id: BTC },
  [B]: { name: "ETH Break", version: 1, deployment_id: "dep-b", instrument_id: ETH },
  [C]: { name: "SOL Reversion", version: 2, deployment_id: "dep-c", instrument_id: SOL },
};
const inst = (id: string, mid: string) => ({ instrument_id: id, quote: { bid: mid, ask: mid, ts: NOW }, mid, spread: "0.1", spread_bps: 0.01, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[NOW, Number(mid)]] });
const snapshot = {
  type: "snapshot",
  status,
  instruments: { [BTC]: inst(BTC, "100"), [ETH]: inst(ETH, "3100.5"), [SOL]: inst(SOL, "150.25") },
  accounts: [],
  positions: [],
  orders: [],
  events: [],
  strategies: LABELS,
};

const META_A = {
  m: "abcd1234",
  cv: 25,
  bs: 60,
  b: [
    { k: "2.value", c: "src", l: "Price field", n: "price", p: "price", o: [] },
    { k: "3.value", c: "ind", l: "EMA (10)", n: "ema", p: "price", o: [["input", "2.value"]] },
    { k: "4.value", c: "ind", l: "EMA (30)", n: "ema", p: "price", o: [["input", "2.value"]] },
    { k: "5.value", c: "ind", l: "RSI (14)", n: "rsi", p: "osc", o: [["input", "2.value"]] },
    { k: "6.value", c: "src", l: "Constant", n: "constant", p: "osc", o: [] },
    { k: "7.out", c: "cond", l: "Crosses above", n: "crosses_above", p: "osc", o: [["a", "3.value"], ["b", "4.value"]] },
    { k: "8.out", c: "cond", l: "Less than", n: "less_than", p: "osc", o: [["a", "5.value"], ["b", "6.value"]] },
  ],
  a: [
    { x: 0, n: "market_buy", l: "Market buy", o: [["when", "7.out"]] },
    { x: 1, n: "market_sell", l: "Market sell", o: [["when", "8.out"]] },
  ],
};
const META_C = { m: "c0ffee00", cv: 25, bs: 60, b: [{ k: "2.value", c: "ind", l: "SMA (20)", n: "sma", p: "price", o: [] }, { k: "3.out", c: "cond", l: "Greater than", n: "greater_than", p: "osc", o: [["a", "2.value"], ["b", "2.value"]] }], a: [{ x: 0, n: "market_buy", l: "Market buy", o: [["when", "3.out"]] }] };

const barA = (over: Record<string, unknown> = {}) => ({
  t: BAR,
  c: 100,
  x: { "2.value": 100, "3.value": 99.5, "4.value": 100.2, "5.value": 48.2, "6.value": 35, "7.out": false, "8.out": false },
  g: [],
  p: null,
  l: {},
  q: [0, 0, 0],
  tc: 0,
  ...over,
});
const OPEN_POSITION = { p: ["LONG", "0.010", 100], l: { sl: 99, tp: 102, tr: 100.5, ta: true } };

const entry = (n: number, over: Record<string, unknown> = {}) => ({ n, ts: BAR - 600 + n * 30, bt: BAR - 600 + n * 30, kind: "entry", text: "BUY order submitted", detail: "", price: 100, s: A, i: BTC, ...over });
const LOG_A = [
  entry(1, { kind: "flip", text: "Crosses above: false -> true", detail: "a EMA (10) = 100.4; b EMA (30) = 100.1" }),
  entry(2, { kind: "signal", text: "Market buy signal: condition true", detail: "when Crosses above = true | a EMA (10) = 100.4; b EMA (30) = 100.1" }),
  entry(3),
  entry(4, { kind: "skip", text: "max_position_reached", detail: "max position 0.02, room 0; min order is 0.001" }),
  entry(5, { kind: "exit", text: "trailing stop", price: 100.6 }),
  entry(6, { kind: "noentry", text: "cooldown" }),
];
const LOG_C = [entry(7, { s: C, i: SOL, kind: "denied", text: "order denied", detail: "NOTIONAL_EXCEEDS_MAX", price: null })];

interface Options {
  bar?: Record<string, unknown>;
  recent?: unknown[];
  log?: unknown[];
  /** an older dashboard: 404 on the telemetry endpoints */
  old?: boolean;
  /** strategies that send telemetry (default: A and C) */
  senders?: string[];
  /** the node's environment (default demo) */
  environment?: string;
}

interface Harness {
  errors: string[];
  methods: Set<string>;
  seriesKeys: string[];
  latestCalls: string[];
}

async function setup(page: Page, opts: Options = {}): Promise<Harness> {
  const h: Harness = { errors: [], methods: new Set(), seriesKeys: [], latestCalls: [] };
  page.on("pageerror", (e) => h.errors.push(e.message));
  await mockApi(page);
  const senders = opts.senders ?? [A, C];
  const barOf = (id: string) => (id === A ? barA(opts.bar) : barA({ x: { "2.value": 150, "3.out": false }, c: 150.25 }));
  const dep = (id: string, name: string, nid: string, instrument: string, version: number) => ({ id, strategy_id: "s", strategy_name: name, strategy_version: version, code_sha256: "a", environment: "demo", instrument_id: instrument, risk: {}, dry_run: false, flatten_only: false, places_orders: true, state: "active", created_at: NOW - 5000, stopped_at: null, stop_reason: null, node_state: "loaded", nautilus_strategy_id: nid });
  const deployments = [dep("dep-a", "BTC Trend", A, BTC, 3), dep("dep-b", "ETH Break", B, ETH, 1), dep("dep-c", "SOL Reversion", C, SOL, 2)];
  await page.route("**/api/deployments", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ engine: "multi", current: deployments[0], active: deployments, node: { available: true, age_seconds: 1 }, history: [], mainnet_confirm_phrase_required: true }) });
  });
  await page.route("**/monitor/api/candles**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ candles: [] }) }));
  await page.route("**/monitor/api/telemetry/**", (route) => {
    h.methods.add(route.request().method());
    const url = new URL(route.request().url());
    const q = url.searchParams;
    const json = (body: unknown, code = 200) => route.fulfill({ status: code, contentType: "application/json", body: JSON.stringify(body) });
    if (opts.old) return json({}, 404);
    if (url.pathname.endsWith("/latest")) {
      const id = q.get("strategy_id");
      h.latestCalls.push(id ?? "");
      if (!id) {
        return json({ strategies: senders.map((s) => ({ strategy_id: s, instrument_id: s === A ? BTC : SOL, bars: 12, events: 3, age_s: 1.2, bar: { ...barOf(s), x: undefined } })), dropped: 0, server_time: NOW, hours: 6 });
      }
      if (!senders.includes(id)) return json({});
      return json({ strategy_id: id, instrument_id: id === A ? BTC : SOL, bars: 12, events: 3, age_s: 1.2, bar: barOf(id), meta: id === A ? META_A : META_C, recent: id === A ? (opts.recent ?? []) : [], server_time: NOW, hours: 6 });
    }
    if (url.pathname.endsWith("/log")) {
      const kinds = (q.get("kind") ?? "").split(",").filter(Boolean);
      const id = q.get("strategy_id");
      const all = [...(opts.log ?? LOG_A), ...LOG_C].filter((e) => (!id || (e as { s: string }).s === id) && (kinds.length === 0 || kinds.includes((e as { kind: string }).kind)));
      return json({ entries: all, hours: 6, server_time: NOW });
    }
    if (url.pathname.endsWith("/series")) {
      const keys = (q.get("key") ?? "").split(",").filter(Boolean);
      h.seriesKeys.push(keys.join(","));
      const series = Object.fromEntries(keys.map((k, i) => [k, Array.from({ length: 8 }, (_, n) => [BAR - (7 - n) * 60, 99 + i + n * 0.1])]));
      return json({ strategy_id: q.get("strategy_id"), series, server_time: NOW });
    }
    return json({}, 404);
  });
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => ws.send(JSON.stringify({ ...snapshot, status: { ...status, environment: opts.environment ?? "demo", paper: (opts.environment ?? "demo") === "demo" }, })));
  return h;
}

const card = (page: Page, instrument: string) => page.locator(`[data-testid="monitor-panel"][data-instrument="${instrument}"]`);
const chart = (page: Page, instrument: string) => card(page, instrument).getByTestId("candle-chart");
const panel = (page: Page) => page.getByTestId("decision-panel");
const strategyBlock = (page: Page, id: string) => page.locator(`[data-testid="decision-strategy"][data-strategy-id="${id}"]`);

async function pick(page: Page, which: "strategies" | "coins", name: string) {
  await page.getByTestId(`filter-${which}-button`).click();
  await page.getByRole("checkbox", { name, exact: true }).check();
  await page.keyboard.press("Escape");
}

test("a chart with a telemetry strategy offers overlays; indicators on the price scale are lines, oscillators are listed", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await expect(card(page, BTC).getByTestId("overlay-toggle")).toBeVisible();
  await expect(card(page, ETH).getByTestId("overlay-toggle"), "ETH Break sends no telemetry").toHaveCount(0);
  await expect(chart(page, BTC)).toHaveAttribute("data-overlay-lines", "");
  expect(h.seriesKeys, "nothing is fetched until the overlays are on").toEqual([]);

  await card(page, BTC).getByTestId("overlay-toggle").click();
  await expect(card(page, BTC).getByTestId("overlay-toggle")).toHaveAttribute("aria-pressed", "true");
  const options = card(page, BTC).getByTestId("overlay-options");
  await expect(options.getByTestId("overlay-line-3.value")).toBeChecked();
  await expect(options.getByTestId("overlay-line-4.value")).toBeChecked();
  await expect(options.getByTestId("overlay-line-5.value"), "RSI is on another scale").toBeDisabled();
  await expect(options).toContainText("RSI (14)");
  await expect(options).toContainText("other scale, not drawn");
  await expect(chart(page, BTC)).toHaveAttribute("data-overlay-lines", "3.value,4.value");
  await expect(chart(page, BTC)).toHaveAttribute("data-overlay-points", "16"); // 8 points per line
  expect(h.seriesKeys.at(-1)).toBe("3.value,4.value");
  await expect(card(page, BTC).getByTestId("overlay-legend-line")).toHaveCount(2);

  // an indicator can be switched off again
  await options.getByTestId("overlay-line-4.value").uncheck();
  await expect(chart(page, BTC)).toHaveAttribute("data-overlay-lines", "3.value");
  await expect(card(page, BTC).getByTestId("overlay-legend-line")).toHaveCount(1);
  await expect(card(page, BTC).getByTestId("overlay-legend")).toContainText("EMA (10)");
  // and the whole overlay with the toggle
  await card(page, BTC).getByTestId("overlay-toggle").click();
  await expect(chart(page, BTC)).toHaveAttribute("data-overlay-lines", "");
  await expect(card(page, BTC).getByTestId("overlay-legend")).toHaveCount(0);
  expect(h.errors).toEqual([]);
});

test("entry, exit and signal markers can be switched on and off", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await card(page, BTC).getByTestId("overlay-toggle").click();
  const options = card(page, BTC).getByTestId("overlay-options");
  // defaults: entries and exits (1 entry + 1 exit in the log); signals off
  await expect(chart(page, BTC)).toHaveAttribute("data-overlay-markers", "2");
  await options.getByTestId("overlay-signals").check();
  await expect(chart(page, BTC)).toHaveAttribute("data-overlay-markers", "3");
  await options.getByTestId("overlay-entries").uncheck();
  await expect(chart(page, BTC)).toHaveAttribute("data-overlay-markers", "2");
  await options.getByTestId("overlay-exits").uncheck();
  await options.getByTestId("overlay-signals").uncheck();
  await expect(chart(page, BTC)).toHaveAttribute("data-overlay-markers", "0");
  await expect(card(page, BTC).getByTestId("overlay-legend-markers")).toHaveCount(0);
  await options.getByTestId("overlay-entries").check();
  await expect(card(page, BTC).getByTestId("overlay-legend-markers")).toHaveText("1 marker");
});

test("the live stop loss, take profit and trailing lines follow the open position and go away when flat", async ({ page }) => {
  await setup(page, { bar: OPEN_POSITION });
  await page.goto("/live");
  await card(page, BTC).getByTestId("overlay-toggle").click();
  await expect(chart(page, BTC)).toHaveAttribute("data-overlay-levels", "sl:99,tp:102,tr:100.5");
  const legend = card(page, BTC).getByTestId("overlay-legend-level");
  await expect(legend).toHaveCount(3);
  await expect(card(page, BTC).getByTestId("overlay-legend")).toContainText("SL 99");
  await expect(card(page, BTC).getByTestId("overlay-legend")).toContainText("TP 102");
  await expect(card(page, BTC).getByTestId("overlay-legend")).toContainText("Trail 100.5");
  await card(page, BTC).getByTestId("overlay-options").getByTestId("overlay-levels").uncheck();
  await expect(chart(page, BTC)).toHaveAttribute("data-overlay-levels", "");
});

test("a flat strategy has no exit lines, and an unarmed trail is not drawn", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await card(page, BTC).getByTestId("overlay-toggle").click();
  await expect(card(page, BTC).getByTestId("overlay-legend")).toContainText("flat: no exit lines");
  await expect(chart(page, BTC)).toHaveAttribute("data-overlay-levels", "");

  const second = await page.context().newPage();
  await setup(second, { bar: { p: ["SHORT", "1", 100], l: { sl: 101, tp: 98, tr: 99, ta: false } } });
  await second.goto("/live");
  await card(second, BTC).getByTestId("overlay-toggle").click();
  await expect(chart(second, BTC)).toHaveAttribute("data-overlay-levels", "sl:101,tp:98");
});

test("overlays follow the strategy filter and the coin filter", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await expect(card(page, BTC).getByTestId("overlay-toggle")).toHaveCount(1);
  await expect(card(page, SOL).getByTestId("overlay-toggle")).toHaveCount(1);
  // a strategy filter that excludes the BTC strategy takes its overlay option away
  await pick(page, "strategies", "SOL Reversion v2");
  await expect(card(page, BTC)).toHaveCount(1); // the chart stays (strategy filters do not hide charts) ...
  await expect(card(page, BTC).getByTestId("overlay-toggle")).toHaveCount(0); // ... its overlay option does not
  await expect(card(page, SOL).getByTestId("overlay-toggle")).toHaveCount(1);
  await expect(strategyBlock(page, A)).toHaveCount(0);
  await expect(strategyBlock(page, C)).toHaveCount(1);
  // a coin filter hides the other charts
  await pick(page, "coins", "BTCUSDT LINEAR");
  await expect(card(page, SOL)).toHaveCount(0);
});

test("the Decision panel shows which conditions held and why no order was sent", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  const a = strategyBlock(page, A);
  await expect(a).toContainText("BTC Trend v3");
  await expect(a).toContainText("flat");
  await expect(a.getByTestId("decision-condition")).toHaveCount(2);
  const cross = a.locator('[data-testid="decision-condition"][data-key="7.out"]');
  await expect(cross).toHaveAttribute("data-result", "false");
  await expect(cross).toContainText("Crosses above");
  await expect(cross).toContainText("EMA (10) 99.5 crosses above EMA (30) 100.2");
  const rsi = a.locator('[data-testid="decision-condition"][data-key="8.out"]');
  await expect(rsi).toContainText("RSI (14) 48.2 < Constant 35");
  await expect(a.getByTestId("decision-headline")).toContainText("No order: Market buy: condition false, Crosses above");
  await expect(a.getByTestId("decision-headline")).toContainText("Market sell: condition false, Less than (RSI (14) 48.2 < Constant 35)");
  await expect(a.getByTestId("decision-action")).toHaveCount(2);
  await expect(a.locator('[data-testid="decision-action"][data-fired="true"]')).toHaveCount(0);
});

test("a signal that was refused says why, with the numbers; a signal with an order says so", async ({ page }) => {
  await setup(page, {
    bar: { g: [0], x: { "2.value": 100, "3.value": 100.4, "4.value": 100.1, "5.value": 48.2, "6.value": 35, "7.out": true, "8.out": false } },
    recent: [{ n: 4, ts: BAR + 1, bt: BAR, kind: "skip", text: "max_position_reached", detail: "max position 0.02, room 0; min order is 0.001", price: 100, s: A, i: BTC }],
  });
  await page.goto("/live");
  const a = strategyBlock(page, A);
  await expect(a.getByTestId("decision-headline")).toHaveText("Signal fired, no order: max_position_reached (max position 0.02, room 0; min order is 0.001)");
  await expect(a.locator('[data-testid="decision-condition"][data-key="7.out"]')).toHaveAttribute("data-result", "true");
  await expect(a.locator('[data-testid="decision-action"][data-fired="true"]')).toHaveCount(1);

  const second = await page.context().newPage();
  await setup(second, { bar: { g: [0], x: { "7.out": true } }, recent: [{ n: 3, ts: BAR + 1, bt: BAR, kind: "entry", text: "BUY order submitted", detail: "", price: 100, s: A, i: BTC }] });
  await second.goto("/live");
  await expect(strategyBlock(second, A).getByTestId("decision-headline")).toHaveText("Order sent: BUY order submitted at 100");
});

test("the Decision panel shows the position and its exit levels", async ({ page }) => {
  await setup(page, { bar: OPEN_POSITION });
  await page.goto("/live");
  const a = strategyBlock(page, A);
  await expect(a).toContainText("LONG 0.010 @ 100");
  await expect(a.getByTestId("decision-levels")).toHaveText("SL 99 · TP 102 · Trail 100.5");
});

test("the decision log is timestamped, newest first, and filters by kind, strategy and text", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  const log = page.getByTestId("decision-log");
  await expect(log.getByTestId("log-row")).toHaveCount(7);
  await expect(log.getByTestId("log-count")).toHaveText("7 of 7 entries");
  // newest first (the SOL denial was logged last)
  await expect(log.getByTestId("log-row").first()).toHaveAttribute("data-kind", "denied");
  await expect(log.getByTestId("log-row").first()).toContainText("NOTIONAL_EXCEEDS_MAX");
  await expect(log.getByTestId("log-row").first().locator("td").first()).toHaveText(/\d{2}:\d{2}/);
  // kinds
  await log.getByTestId("log-kind-skip").check();
  await expect(log.getByTestId("log-row")).toHaveCount(1);
  await expect(log.getByTestId("log-row")).toContainText("max_position_reached");
  await log.getByTestId("log-kind-entry").check();
  await expect(log.getByTestId("log-row")).toHaveCount(2);
  await log.getByTestId("log-kind-skip").uncheck();
  await log.getByTestId("log-kind-entry").uncheck();
  await expect(log.getByTestId("log-row")).toHaveCount(7);
  // text
  await log.getByTestId("log-query").fill("trailing");
  await expect(log.getByTestId("log-row")).toHaveCount(1);
  await expect(log.getByTestId("log-row")).toHaveAttribute("data-kind", "exit");
  await log.getByTestId("log-query").fill("no such text");
  await expect(log.getByTestId("log-empty")).toHaveText("No entry matches the filter.");
  await log.getByTestId("log-query").fill("");
  // strategy
  await log.getByTestId("log-strategy").selectOption(C);
  await expect(log.getByTestId("log-row")).toHaveCount(1);
  await expect(log.getByTestId("log-count")).toHaveText("1 of 7 entries");
});

test("the strategy filter narrows the Decision panel and its log", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await expect(page.getByTestId("decision-strategy")).toHaveCount(2);
  await pick(page, "strategies", "BTC Trend v3");
  await expect(page.getByTestId("decision-strategy")).toHaveCount(1);
  await expect(strategyBlock(page, A)).toHaveCount(1);
  await expect(page.getByTestId("decision-log").getByTestId("log-row")).toHaveCount(6);
  await expect(page.getByTestId("decision-log").getByTestId("log-strategy")).toHaveCount(0); // one strategy: nothing to pick
});

test("a strategy that sends no telemetry is told to be recompiled to v25", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  const notice = page.locator('[data-testid="telemetry-notice"]');
  await expect(notice).toHaveCount(1);
  await expect(notice).toHaveAttribute("data-strategy-id", B);
  await expect(notice).toContainText("ETH Break v1");
  await expect(notice).toContainText("no telemetry received yet");
  await expect(notice).toContainText("recompile this strategy to v25");
  await expect(notice, "Demo: telemetry is on by default, so the testnet / mainnet hint is not shown").not.toContainText("STRATEGY_TELEMETRY=true");
  // the filter applies to the notice as well
  await pick(page, "strategies", "BTC Trend v3");
  await expect(notice).toHaveCount(0);
});

test("on testnet / mainnet the notice also says telemetry is off by default", async ({ page }) => {
  await setup(page, { environment: "mainnet", senders: [] });
  await page.goto("/live");
  await expect(page.getByTestId("telemetry-notice").first()).toContainText("Telemetry is off on testnet and mainnet unless STRATEGY_TELEMETRY=true");
});

test("with no telemetry at all the panel explains how to get it", async ({ page }) => {
  await setup(page, { senders: [] });
  await page.goto("/live");
  await expect(page.getByTestId("telemetry-notice")).toHaveCount(3);
  await expect(card(page, BTC).getByTestId("overlay-toggle")).toHaveCount(0);
  await pick(page, "strategies", "BTC Trend v3");
  await expect(page.getByTestId("telemetry-notice")).toHaveCount(1);
});

test("an older dashboard without the endpoints: a clear note, no overlay, no errors", async ({ page }) => {
  const h = await setup(page, { old: true });
  await page.goto("/live");
  await expect(page.getByTestId("telemetry-unavailable")).toContainText("does not offer strategy telemetry");
  await expect(card(page, BTC).getByTestId("overlay-toggle")).toHaveCount(0);
  await expect(page.getByTestId("telemetry-notice")).toHaveCount(0);
  expect(h.errors).toEqual([]);
});

test("everything the page asks of the telemetry endpoints is a plain GET", async ({ page }) => {
  const h = await setup(page);
  await page.goto("/live");
  await card(page, BTC).getByTestId("overlay-toggle").click();
  await expect(chart(page, BTC)).toHaveAttribute("data-overlay-lines", "3.value,4.value");
  await expect(page.getByTestId("decision-log").getByTestId("log-row")).toHaveCount(7);
  expect([...h.methods]).toEqual(["GET"]);
  expect(h.latestCalls).toContain("");
  expect(h.latestCalls).toContain(A);
  expect(h.errors).toEqual([]);
});

test("an emission problem of the strategy is shown, not hidden", async ({ page }) => {
  await setup(page, { bar: { q: [3, 1, 0], tc: 5 } });
  await page.goto("/live");
  const a = strategyBlock(page, A);
  await expect(a).toContainText("Telemetry emission failed 3 times in this strategy");
  await expect(a).toContainText("cut to the size cap (5 values left out)");
});
