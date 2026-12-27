// Patch D77: the "Indicators" block of the Monitor: one strategy's indicator values (its telemetry) as a chart with several panes.
// Everything is mocked: /api (deployments, the layouts of the All tab, the layouts of the strategy tabs as stateful mocks), the
// dashboard's /monitor/api/* (including the telemetry reads, per strategy) and the /monitor/ws WebSocket. The chart canvas cannot be
// read, so the chart exposes what it draws in data-* attributes (data-overlay-lines: lines on the price pane, data-pane-lines: one
// entry per sub-pane) and the block prints a legend.
//
// Asserted: a strategy tab's block shows its own deployment's values only (two deployments on the SAME coin, each with its own series
// and legend, and only its own rows requested); price-scale values on the top pane, an oscillator in its own sub-pane, an unknown kind in
// a pane of its own; hide and show from the legend; every empty state; the All tab with and without one strategy chosen; the block
// added in Edit and saved for a strategy, and there after a reload; the generated default has it under the chart and a stored layout
// does not get it; a multi-coin deployment with its slot; the narrow window; only what is new is asked for.

import { expect, test, type Locator, type Page } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

test.use({ viewport: { width: 1440, height: 1500 } });

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const NOW = Math.floor(Date.now() / 1000);
const BAR = NOW - (NOW % 60); // the close of the newest evaluated 1-minute bar
const A = "GraphStrategy-a1"; // BTC Trend, deployment dep-a, BTC
const B = "GraphStrategy-b1"; // BTC Break, deployment dep-b, BTC (the SAME coin as A)
const C1 = "GraphStrategy-c1"; // SOL-less multi-coin deployment dep-c: BTC
const C2 = "GraphStrategy-c2"; // and ETH
const D1 = "GraphStrategy-d1"; // wide: 80 outputs, a table cut to 40 rows, colliding labels, a Kronos block
const SID_A = "aaaaaaaa-0000-4000-8000-0000000000a1";
const SID_B = "aaaaaaaa-0000-4000-8000-0000000000b1";
const SID_C = "aaaaaaaa-0000-4000-8000-0000000000c1";
const SID_D = "aaaaaaaa-0000-4000-8000-0000000000d1";
const SEED: Record<string, number> = { [A]: 100, [B]: 200, [C1]: 300, [C2]: 400, [D1]: 500 };

const status = { environment: "demo", paper: true, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 };
const LABELS = {
  [A]: { name: "BTC Trend", version: 3, deployment_id: "dep-a", instrument_id: BTC },
  [B]: { name: "BTC Break", version: 1, deployment_id: "dep-b", instrument_id: BTC },
  [C1]: { name: "Multi Coin", version: 2, deployment_id: "dep-c", instrument_id: BTC },
  [C2]: { name: "Multi Coin", version: 2, deployment_id: "dep-c", instrument_id: ETH },
  [D1]: { name: "Wide Kronos", version: 4, deployment_id: "dep-d", instrument_id: BTC },
};

const ind = (k: string, l: string, n: string, p: "price" | "osc") => ({ k, c: "ind", l, n, p, o: [] });
const SRC = { k: "2.value", c: "src", l: "Price field", n: "price", p: "price", o: [] };
const COND = { k: "9.out", c: "cond", l: "Less than", n: "less_than", p: "osc", o: [["a", "4.value"], ["b", "2.value"]] };
const META: Record<string, unknown> = {
  [A]: { m: "aaaa1111", cv: 28, bs: 60, b: [SRC, ind("3.value", "EMA (20)", "ema", "price"), ind("4.value", "RSI (14)", "rsi", "osc"), ind("5.value", "Future indicator (3)", "future_thing", "osc"), COND], a: [] },
  [B]: { m: "bbbb2222", cv: 28, bs: 60, b: [SRC, ind("3.value", "SMA (50)", "sma", "price"), ind("4.macd", "MACD (12,26) MACD line", "macd", "osc"), ind("4.signal", "MACD (12,26) Signal", "macd", "osc")], a: [] },
  [C1]: { m: "cccc3333", cv: 28, bs: 60, b: [SRC, ind("3.value", "EMA (10)", "ema", "price"), ind("4.adx", "ADX (14) ADX", "adx", "osc")], a: [] },
  [C2]: { m: "dddd4444", cv: 28, bs: 60, b: [SRC, ind("3.value", "SMA (20)", "sma", "price"), ind("4.value", "RSI (14)", "rsi", "osc")], a: [] },
};
const INSTRUMENT: Record<string, string> = { [A]: BTC, [B]: BTC, [C1]: BTC, [C2]: ETH, [D1]: BTC };

/** the table of a wide strategy: 40 rows (7 volume-profile outputs with colliding cut labels, 14 other indicators, Kronos last), cond rows between */
function wideTable(): Record<string, unknown>[] {
  const VP = "Volume Profile POC (100,245) ";
  const b: Record<string, unknown>[] = [{ k: "0.out", c: "cond", l: "Calculus Signal", n: "calculus", p: "osc", o: [] }];
  for (const [port, name, p] of [["poc", "POC", "price"], ["vah", "Value area", "price"], ["val", "Value area", "price"], ["dist", "Distance to", "osc"], ["prev_poc", "Previous PO", "price"], ["prev_vah", "Previous VA", "price"], ["prev_val", "Previous VA", "price"]] as const) b.push(ind(`2.${port}`, (VP + name).slice(0, 40), "volume_profile_poc", p));
  b.push(ind("3.value", "SMA (55)", "sma", "price"), ind("4.value", "ATR (11)", "atr", "osc"), ind("6.value", "Highest high (32)", "highest", "price"), ind("9.upper", "Bollinger bands (30,1.8) Upper", "bollinger", "price"), ind("9.mid", "Bollinger bands (30,1.8) Middle", "bollinger", "price"), ind("9.lower", "Bollinger bands (30,1.8) Lower", "bollinger", "price"), ind("11.value", "EMA (34)", "ema", "price"), ind("18.value", "Highest high (96)", "highest", "price"), ind("19.value", "Lowest low (60)", "lowest", "price"));
  for (let i = 20; i < 38; i++) b.push({ k: `${i}.out`, c: "cond", l: `Condition ${i}`, n: "less_than", p: "osc", o: [] });
  for (const [port, name, p] of [["close", "Predicted close", "price"], ["high", "Predicted high", "price"], ["low", "Predicted low", "price"], ["pct", "Change vs last", "osc"], ["spread", "Spread (p90 - p10)", "osc"]] as const) b.push(ind(`35.${port}`, `Kronos forecast (96,6) ${name}`.slice(0, 40), "kronos_forecast", p));
  return b.slice(0, 40);
}
// A big invented strategy: a table of 40 rows out of 80 outputs, compiler 28 (before the full table of D77)
const WIDE = wideTable();
META[D1] = { m: "eeee5555", cv: 28, bs: 300, b: WIDE, a: [] };
const EXTRA = Array.from({ length: 80 - WIDE.length }, (_, i) => `${40 + i}.out`);
const WIDE_VALUES: Record<string, number> = Object.fromEntries([...WIDE.map((r) => String(r.k)), ...EXTRA].map((k, i) => [k, 100 + (i % 7) / 10]));
const outputs80 = (_id: string): Record<string, number> => ({ ...WIDE_VALUES }); // 80 outputs, 40 of them not named in the table

const inst = (id: string, mid: string) => ({ instrument_id: id, quote: { bid: mid, ask: mid, ts: NOW }, mid, spread: "0.1", spread_bps: 0.01, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[NOW, Number(mid)]] });
const snapshot = { type: "snapshot", status, instruments: { [BTC]: inst(BTC, "100"), [ETH]: inst(ETH, "3100.5") }, accounts: [], positions: [], orders: [], events: [], strategies: LABELS };

interface Dep { id: string; strategy_id: string; strategy_name: string; strategy_version: number; instrument_id: string; instruments?: string[]; nautilus_strategy_id: string; instances?: unknown[] }
const baseDep = { code_sha256: "a", environment: "demo", risk: {}, dry_run: false, flatten_only: false, places_orders: true, state: "active", created_at: NOW - 5000, stopped_at: null, stop_reason: null, node_state: "loaded" };
const DEP_A: Dep = { id: "dep-a", strategy_id: SID_A, strategy_name: "BTC Trend", strategy_version: 3, instrument_id: BTC, nautilus_strategy_id: A };
const DEP_B: Dep = { id: "dep-b", strategy_id: SID_B, strategy_name: "BTC Break", strategy_version: 1, instrument_id: BTC, nautilus_strategy_id: B };
const DEP_D: Dep = { id: "dep-d", strategy_id: SID_D, strategy_name: "Wide Kronos", strategy_version: 4, instrument_id: BTC, nautilus_strategy_id: D1 };
const DEP_C: Dep = { id: "dep-c", strategy_id: SID_C, strategy_name: "Multi Coin", strategy_version: 2, instrument_id: BTC, instruments: [BTC, ETH], nautilus_strategy_id: C1, instances: [{ instrument_id: BTC, slot: "BTC", nautilus_strategy_id: C1, state: "loaded" }, { instrument_id: ETH, slot: "ETH", nautilus_strategy_id: C2, state: "loaded" }] };

interface TabDoc { version: number; compact?: boolean; panels: Record<string, unknown>[] }
interface SeriesCall { id: string; keys: string[]; since: string | null }
interface World {
  deployments: Dep[];
  /** strategies that send telemetry */
  senders: string[];
  /** an older Monitor service: 404 on the telemetry endpoints */
  old: boolean;
  noTable: Set<string>;
  noIndicators: Set<string>;
  emptySeries: Set<string>;
  age: Record<string, number>;
  /** a Monitor service older than D77 keeps this many series per strategy (the first ones of the table); null: all */
  cap: number | null;
  /** the compiler version the strategies say in their block table (`cv`); null: the one in META */
  cv: number | null;
  own: Map<string, TabDoc>;
  shared: TabDoc | null;
  /** the saved layouts of the All tab */
  layouts: { id: string; name: string; is_default: boolean; created_at: number; updated_at: number; spec: unknown }[];
  layoutCalls: { method: string; body: Record<string, unknown> | null }[];
  tabCalls: { method: string; path: string; body: Record<string, unknown> | null }[];
  seriesCalls: SeriesCall[];
  latestCalls: string[];
  errors: string[];
}

const newWorld = (over: Partial<World> = {}): World => ({
  deployments: [DEP_A, DEP_B],
  senders: [A, B, C1, C2, D1],
  old: false,
  noTable: new Set(),
  noIndicators: new Set(),
  emptySeries: new Set(),
  age: {},
  cap: null,
  cv: null,
  own: new Map(),
  shared: null,
  layouts: [],
  layoutCalls: [],
  tabCalls: [],
  seriesCalls: [],
  latestCalls: [],
  errors: [],
  ...over,
});

const json = (route: { fulfill: (o: object) => Promise<void> }, body: unknown, code = 200) => route.fulfill({ status: code, contentType: "application/json", body: JSON.stringify(body) });

const metaOf = (w: World, id: string) => {
  if (w.noTable.has(id)) return null;
  const stored = META[id] as { b: Record<string, unknown>[] };
  const meta = w.cv === null ? stored : { ...stored, cv: w.cv };
  return w.noIndicators.has(id) ? { ...meta, b: meta.b.filter((b) => b.c !== "ind") } : meta;
};
const indKeys = (id: string) => (META[id] as { b: { k: string; c: string }[] }).b.filter((b) => b.c === "ind").map((b) => b.k);
const barOf = () => ({ t: BAR, c: 100, g: [], p: null, l: {}, q: [0, 0, 0], tc: 0 });
const kept = (w: World, id: string) => (w.cap === null ? indKeys(id) : indKeys(id).slice(0, w.cap));
const valueOf = (id: string, key: string, n: number) => SEED[id] + indKeys(id).indexOf(key) + n * 0.1;
const LOG = (id: string) => [
  { n: 1, ts: BAR - 300, bt: BAR - 300, kind: "entry", text: "BUY order submitted", detail: "", price: 100, s: id, i: INSTRUMENT[id] },
  { n: 2, ts: BAR - 120, bt: BAR - 120, kind: "exit", text: "trailing stop", detail: "", price: 100.6, s: id, i: INSTRUMENT[id] },
];

async function setup(page: Page, w: World = newWorld()): Promise<World> {
  page.on("pageerror", (e) => w.errors.push(e.message));
  await mockApi(page);
  const asDep = (d: Dep) => ({ ...baseDep, ...d });
  await page.route("**/api/deployments", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const active = w.deployments.map(asDep);
    return json(route, { engine: "multi", current: active[0] ?? null, active, node: { available: true, age_seconds: 1 }, history: [], mainnet_confirm_phrase_required: true });
  });
  await page.route("**/api/monitor/layouts**", async (route) => {
    const req = route.request();
    const method = req.method();
    const id = new URL(req.url()).pathname.split("/").pop() as string;
    const body = method === "GET" || method === "DELETE" ? null : (req.postDataJSON() as Record<string, unknown>);
    if (method !== "GET") w.layoutCalls.push({ method, body });
    if (method === "GET" && id === "layouts") return json(route, { layouts: w.layouts, max_layouts: 50 });
    if (method === "POST") {
      const made = { id: `00000000-0000-4000-8000-${String(w.layouts.length + 1).padStart(12, "0")}`, name: String(body?.name), is_default: false, created_at: NOW, updated_at: NOW, spec: body?.spec };
      w.layouts.push(made);
      return json(route, made, 201);
    }
    return json(route, { error: "not_mocked", message: "not mocked" }, 404);
  });
  await page.route("**/api/monitor/tab-layouts/**", async (route) => {
    const req = route.request();
    const method = req.method();
    const path = new URL(req.url()).pathname;
    const id = path.split("/").pop() as string;
    const body = method === "GET" || method === "DELETE" ? null : (req.postDataJSON() as Record<string, unknown>);
    if (method !== "GET") w.tabCalls.push({ method, path, body });
    const doc = (d: TabDoc | null | undefined) => (d ? { spec: d, invalid: false, updated_at: NOW } : null);
    const state = (sid: string) => ({ strategy_id: sid, own: doc(w.own.get(sid)), shared: doc(w.shared), own_count: w.own.size, max_own_layouts: 200 });
    if (method === "GET") return json(route, state(id));
    if (path.endsWith("/shared") && method === "DELETE") {
      w.shared = null;
      return route.fulfill({ status: 204 });
    }
    if (path.endsWith("/shared")) {
      w.shared = (body as { spec: TabDoc }).spec;
      return json(route, { shared: doc(w.shared), removed_own: 0, own_count: w.own.size });
    }
    if (method === "PUT") {
      w.own.set(id, (body as { spec: TabDoc }).spec);
      return json(route, state(id));
    }
    w.own.delete(id);
    return route.fulfill({ status: 204 });
  });
  await page.route("**/monitor/api/candles**", (route) => json(route, { candles: [] }));
  await page.route("**/api/data/bars**", (route) => json(route, { found: false, count: 0, candles: [] }));
  await page.route("**/api/candles/history**", (route) => json(route, { found: false, count: 0, candles: [], sources: { catalog: 0, bybit: 0 }, missing: [], fill: { status: "none", bybit_calls: 0 } }));
  await page.route("**/monitor/api/telemetry/**", (route) => {
    const url = new URL(route.request().url());
    const q = url.searchParams;
    if (w.old) return json(route, {}, 404);
    const id = q.get("strategy_id") ?? "";
    if (url.pathname.endsWith("/latest")) {
      if (!id) {
        return json(route, { strategies: w.senders.map((s) => ({ strategy_id: s, instrument_id: INSTRUMENT[s], bars: 12, events: 2, age_s: w.age[s] ?? 2, bar: barOf() })), dropped: 0, server_time: NOW, hours: 6 });
      }
      w.latestCalls.push(id);
      if (!w.senders.includes(id)) return json(route, {});
      return json(route, { strategy_id: id, instrument_id: INSTRUMENT[id], bars: 12, events: 2, age_s: w.age[id] ?? 2, bar: { ...barOf(), x: id === D1 ? outputs80(id) : {} }, meta: metaOf(w, id), recent: [], server_time: NOW, hours: 6 });
    }
    if (url.pathname.endsWith("/log")) {
      const kinds = (q.get("kind") ?? "").split(",").filter(Boolean);
      return json(route, { entries: LOG(id).filter((e) => (kinds.length === 0 || kinds.includes(e.kind)) && w.senders.includes(id)), hours: 6, server_time: NOW });
    }
    if (url.pathname.endsWith("/series")) {
      const keys = (q.get("key") ?? "").split(",").filter(Boolean);
      const since = q.get("since");
      w.seriesCalls.push({ id, keys, since });
      const series = w.emptySeries.has(id) ? {} : Object.fromEntries(keys.filter((k) => kept(w, id).includes(k)).map((k) => [k, Array.from({ length: 8 }, (_, n) => [BAR - (7 - n) * 60, valueOf(id, k, n)]).filter(([t]) => since === null || t > Number(since))]));
      return json(route, { strategy_id: id, series, server_time: NOW });
    }
    return json(route, {}, 404);
  });
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => ws.send(JSON.stringify(snapshot)));
  return w;
}

// ------------------------------------------------------------------------------------------------ helpers

const block = (page: Page) => page.getByTestId("indicators-block");
const chart = (page: Page) => page.getByTestId("indicators-chart");
const legendItems = (page: Page) => page.getByTestId("indicators-legend-item");
const keys = async (l: Locator) => l.evaluateAll((els) => els.map((e) => e.getAttribute("data-key")));
const texts = async (l: Locator) => l.evaluateAll((els) => els.map((e) => (e.textContent ?? "").replace(/\s+/g, " ").trim()));
const empty = (page: Page) => page.getByTestId("indicators-empty");
const wrap = (page: Page) => page.getByTestId("strategy-grid-wrap");
const panelIds = (page: Page) => page.locator("[data-panel-id]").evaluateAll((els) => els.map((e) => e.getAttribute("data-panel-id")));
const box = async (l: Locator) => {
  const b = await l.boundingBox();
  if (!b) throw new Error("no bounding box");
  return b;
};
const last = (id: string, key: string) => String(Number((valueOf(id, key, 7)).toPrecision(6)));

const ownChart = (id: string, slot: number) => ({ id, kind: "chart", slot, interval: "1-MINUTE", chart: "candles", volume: true, x: 0, y: 0, w: 24, h: 33 });
const ownInfo = (kind: string, y: number) => ({ id: kind, kind, x: 0, y, w: 24, h: 30, fit: true });
const ownInd = (id: string, slot: number, y: number) => ({ id, kind: "indicators", slot, x: 0, y, w: 24, h: 45 });

// ------------------------------------------------------------------------------------------------ the strategy tab

test("a strategy tab's block shows its own deployment's values only, even when another deployment trades the same coin", async ({ page }) => {
  const w = await setup(page);
  await page.goto("/live?tab=dep-a");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  await expect(block(page)).toHaveAttribute("data-strategy-id", A);
  await expect(block(page)).toHaveAttribute("data-scope", "tab");
  await expect(block(page)).toHaveAttribute("data-instrument", BTC);
  expect(await keys(legendItems(page))).toEqual(["3.value", "4.value", "5.value"]);
  expect(await texts(legendItems(page))).toEqual([`EMA (20) ${last(A, "3.value")}`, `RSI (14) ${last(A, "4.value")}`, `Future indicator (3) ${last(A, "5.value")}`]);
  await expect(block(page)).not.toContainText("SMA (50)");
  await expect(block(page)).not.toContainText("MACD");
  await expect(chart(page)).toHaveAttribute("data-overlay-points", "8"); // 8 points of the one price-scale line
  expect(w.seriesCalls.length).toBeGreaterThan(0);
  expect(new Set(w.seriesCalls.map((c) => c.id))).toEqual(new Set([A]));
  expect(new Set(w.latestCalls)).toEqual(new Set([A]));

  // the other deployment, same coin: its own values, its own legend
  w.seriesCalls.length = 0;
  await page.goto("/live?tab=dep-b");
  await expect(block(page)).toHaveAttribute("data-strategy-id", B);
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  expect(await keys(legendItems(page))).toEqual(["3.value", "4.macd", "4.signal"]);
  expect(await texts(legendItems(page))).toEqual([`SMA (50) ${last(B, "3.value")}`, `MACD (12,26) MACD line ${last(B, "4.macd")}`, `MACD (12,26) Signal ${last(B, "4.signal")}`]);
  await expect(block(page)).not.toContainText("EMA (20)");
  await expect(block(page)).not.toContainText("RSI");
  expect(new Set(w.seriesCalls.map((c) => c.id))).toEqual(new Set([B]));
  expect(w.errors).toEqual([]);
});

test("price-scale values are on the top pane, an oscillator in a sub-pane, a value of an unknown kind in a pane of its own", async ({ page }) => {
  await setup(page);
  await page.goto("/live?tab=dep-a");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  await expect(chart(page)).toHaveAttribute("data-overlay-lines", "3.value"); // the EMA, on the price pane with the candles
  await expect(chart(page)).toHaveAttribute("data-pane-lines", "rsi=4.value;own:5.value=5.value");
  await expect(chart(page)).toHaveAttribute("data-pane-count", "2");
  const panes = await page.getByTestId("indicators-legend-pane").evaluateAll((els) => els.map((e) => [e.getAttribute("data-pane"), (e.querySelector(".ind-legend-title")?.textContent ?? "").trim()]));
  expect(panes).toEqual([["price", "Price"], ["rsi", "RSI"], ["own:5.value", "Future indicator (3)"]]);
  // the entries and the exits of the strategy are marked on the price pane
  await expect(chart(page)).toHaveAttribute("data-overlay-markers", "2");
  // the timeframe opens with the strategy's own bar size and can be changed (this visit only)
  await expect(block(page)).toHaveAttribute("data-interval", "1-MINUTE");
  await page.getByTestId("indicators-interval").selectOption("5-MINUTE");
  await expect(block(page)).toHaveAttribute("data-interval", "5-MINUTE");
  await expect(chart(page)).toHaveAttribute("data-interval", "5-MINUTE");
  await expect(chart(page)).toHaveAttribute("data-pane-lines", "rsi=4.value;own:5.value=5.value");
});

test("the price pane has the candles of the coin, and the lines are on the same chart", async ({ page }) => {
  await setup(page);
  const candles = Array.from({ length: 30 }, (_, n) => ({ t: BAR - (30 - n) * 60, o: 100 + n * 0.1, h: 101 + n * 0.1, l: 99 + n * 0.1, c: 100.5 + n * 0.1, v: 5 }));
  await page.route("**/api/candles/history**", (route) => json(route, { found: true, count: candles.length, candles, sources: { catalog: candles.length, bybit: 0 }, missing: [], fill: { status: "none", bybit_calls: 0 } }));
  await page.goto("/live?tab=dep-a");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  await expect(chart(page)).toHaveAttribute("data-status", "ready");
  await expect(chart(page)).toHaveAttribute("data-count", "30");
  await expect(chart(page)).toHaveAttribute("data-volume", "off");
  await expect(chart(page)).toHaveAttribute("data-overlay-lines", "3.value");
  await expect(chart(page)).toHaveAttribute("data-pane-count", "2");
});

test("the MACD line and its signal share one pane; the other strategy's panes are its own", async ({ page }) => {
  await setup(page);
  await page.goto("/live?tab=dep-b");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  await expect(chart(page)).toHaveAttribute("data-overlay-lines", "3.value");
  await expect(chart(page)).toHaveAttribute("data-pane-lines", "macd=4.macd,4.signal");
  await expect(chart(page)).toHaveAttribute("data-pane-count", "1");
});

test("a click on a legend entry hides the line and a second click shows it again; the panes stay", async ({ page }) => {
  await setup(page);
  await page.goto("/live?tab=dep-a");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  const item = (key: string) => page.locator(`[data-testid="indicators-legend-item"][data-key="${key}"]`);
  // a sub-pane line
  await item("4.value").click();
  await expect(item("4.value")).toHaveAttribute("data-hidden", "yes");
  await expect(item("4.value")).toHaveAttribute("aria-pressed", "false");
  await expect(chart(page)).toHaveAttribute("data-pane-lines", "rsi=;own:5.value=5.value");
  await expect(chart(page)).toHaveAttribute("data-pane-count", "2"); // the pane stays: nothing jumps
  await expect(item("3.value")).toHaveAttribute("data-hidden", "no");
  await item("4.value").click();
  await expect(item("4.value")).toHaveAttribute("data-hidden", "no");
  await expect(chart(page)).toHaveAttribute("data-pane-lines", "rsi=4.value;own:5.value=5.value");
  // a price-pane line
  await item("3.value").click();
  await expect(chart(page)).toHaveAttribute("data-overlay-lines", "");
  await expect(item("3.value")).toHaveAttribute("data-hidden", "yes");
  await item("3.value").click();
  await expect(chart(page)).toHaveAttribute("data-overlay-lines", "3.value");
  // the legend keeps its last value for a hidden line
  await item("5.value").click();
  await expect(item("5.value")).toContainText(last(A, "5.value"));
});

test("a hidden line stays hidden while the data refreshes, and is asked for only what is new", async ({ page }) => {
  test.setTimeout(45_000);
  const w = await setup(page);
  await page.goto("/live?tab=dep-a");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  await page.locator('[data-testid="indicators-legend-item"][data-key="4.value"]').click();
  expect(w.seriesCalls.filter((c) => c.since === null).length).toBeGreaterThan(0);
  expect(w.seriesCalls.every((c) => c.keys.length <= 8)).toBe(true);
  // the next poll (every 6 s, the existing rate) asks only for what is newer than what is held
  await expect.poll(() => w.seriesCalls.some((c) => c.since !== null), { timeout: 20_000 }).toBe(true);
  const later = w.seriesCalls.find((c) => c.since !== null) as SeriesCall;
  expect(Number(later.since)).toBe(BAR);
  await expect(chart(page)).toHaveAttribute("data-pane-lines", "rsi=;own:5.value=5.value");
  await expect(chart(page)).toHaveAttribute("data-overlay-points", "8");
});

// ------------------------------------------------------------------------------------------------ the empty states

const SENTENCE = {
  none: "No indicator values have arrived for this strategy yet.",
  noTable: "This strategy sends telemetry, but the list of its blocks has not arrived yet. It comes with the first bar and again at least every 10 minutes.",
  noIndicators: "This strategy sends telemetry but has no indicator blocks, so there is nothing to draw.",
  noValues: "The indicators of this strategy have not produced a value yet.",
  old: "The newest indicator value is more than 6 hours old and the strategy has sent nothing since, so nothing is drawn.",
  unavailable: "The Monitor service does not offer strategy telemetry, so there are no indicator values to draw.",
};

const CASES: { name: string; kind: string; text: string; world: () => World; hints: number }[] = [
  { name: "the strategy sends no telemetry", kind: "none", text: SENTENCE.none, world: () => newWorld({ senders: [B] }), hints: 3 },
  { name: "telemetry is on but the block table has not arrived", kind: "no-table", text: SENTENCE.noTable, world: () => newWorld({ noTable: new Set([A]) }), hints: 0 },
  { name: "the strategy has no indicator blocks", kind: "no-indicators", text: SENTENCE.noIndicators, world: () => newWorld({ noIndicators: new Set([A]) }), hints: 0 },
  { name: "the indicators have produced no value yet", kind: "no-values", text: SENTENCE.noValues, world: () => newWorld({ emptySeries: new Set([A]) }), hints: 0 },
  { name: "the newest value is older than the window", kind: "old", text: SENTENCE.old, world: () => newWorld({ age: { [A]: 7 * 3600 } }), hints: 0 },
  { name: "an older Monitor service without telemetry", kind: "unavailable", text: SENTENCE.unavailable, world: () => newWorld({ old: true }), hints: 0 },
];

for (const c of CASES) {
  test(`empty state: ${c.name}: one plain sentence instead of an empty chart`, async ({ page }) => {
    const w = await setup(page, c.world());
    await page.goto("/live?tab=dep-a");
    await expect(block(page)).toHaveAttribute("data-state", c.kind);
    await expect(page.getByTestId("indicators-empty-text")).toHaveText(c.text);
    await expect(chart(page)).toHaveCount(0);
    await expect(legendItems(page)).toHaveCount(0);
    await expect(page.getByTestId("indicators-hints").locator("li")).toHaveCount(c.hints);
    // no instruction to edit a file or type a command
    await expect(empty(page)).not.toContainText(/\.env|docker|compose/i);
    if (c.kind === "none") {
      const hints = await texts(page.getByTestId("indicators-hints").locator("li"));
      expect(hints[0]).toContain("compiler version 25");
      expect(hints.join(" ")).toContain("1,000 values");
      expect(hints.join(" ")).toContain("17 hours for 1-minute bars");
      expect(hints.join(" ")).not.toContain("Mainnet"); // the Mainnet reason only on the Mainnet node
    }
    expect(w.errors).toEqual([]);
  });
}

test("a note says when the last evaluation is old, under a chart that is still drawn", async ({ page }) => {
  await setup(page, newWorld({ age: { [A]: 1200 } }));
  await page.goto("/live?tab=dep-a");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  await expect(page.getByTestId("indicators-note")).toHaveText("The last evaluation was 20 minutes ago.");
});

// ------------------------------------------------------------------------------------------------ the All tab

const ALL_LAYOUT = { id: "00000000-0000-4000-8000-0000000000aa", name: "With indicators", is_default: true, created_at: NOW, updated_at: NOW, spec: { version: 3, compact: true, panels: [{ id: "indicators", kind: "indicators", x: 0, y: 0, w: 24, h: 45 }] } };

async function pickStrategy(page: Page, name: string) {
  await page.getByTestId("filter-strategies-button").click();
  await page.getByRole("checkbox", { name, exact: true }).check();
  await page.keyboard.press("Escape");
}

test("the All tab: with no strategy chosen the block asks for one; with one chosen it draws that strategy only", async ({ page }) => {
  const w = await setup(page, newWorld({ layouts: [ALL_LAYOUT] }));
  await page.goto("/live");
  await expect(block(page)).toHaveAttribute("data-scope", "all");
  await expect(block(page)).toHaveAttribute("data-state", "pick");
  await expect(page.getByTestId("indicators-empty-text")).toHaveText("Pick one strategy in the filter above, or open its strategy tab, to see its indicators.");
  expect(w.seriesCalls, "nothing is asked for while no strategy is chosen").toEqual([]);

  await pickStrategy(page, "BTC Trend v3");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  await expect(block(page)).toHaveAttribute("data-strategy-id", A);
  expect(await keys(legendItems(page))).toEqual(["3.value", "4.value", "5.value"]);
  expect(new Set(w.seriesCalls.map((c) => c.id))).toEqual(new Set([A]));

  // a second strategy: no single strategy any more, nothing of two deployments in one chart
  await pickStrategy(page, "BTC Break v1");
  await expect(block(page)).toHaveAttribute("data-state", "pick");
  await expect(chart(page)).toHaveCount(0);
  expect(w.errors).toEqual([]);
});

test("the All tab with a multi-coin strategy: the block offers its coins", async ({ page }) => {
  await setup(page, newWorld({ deployments: [DEP_A, DEP_C], layouts: [ALL_LAYOUT] }));
  await page.goto("/live");
  await pickStrategy(page, "Multi Coin v2");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  await expect(block(page)).toHaveAttribute("data-instrument", BTC);
  await expect(block(page)).toHaveAttribute("data-strategy-id", C1);
  await page.getByTestId("indicators-coin").selectOption(ETH);
  await expect(block(page)).toHaveAttribute("data-instrument", ETH);
  await expect(block(page)).toHaveAttribute("data-strategy-id", C2);
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  expect(await keys(legendItems(page))).toEqual(["3.value", "4.value"]);
  await expect(chart(page)).toHaveAttribute("data-pane-lines", "rsi=4.value");
});

test("the All tab without the block is as it was: no block in the default view, the picker lists it", async ({ page }) => {
  await setup(page);
  await page.goto("/live");
  await expect(page.getByTestId("monitor-grid")).toBeVisible();
  await expect(block(page)).toHaveCount(0);
  await page.getByRole("button", { name: "Edit layout" }).click();
  const options = await page.getByTestId("add-kind").locator("option").evaluateAll((els) => els.map((e) => (e as HTMLOptionElement).value));
  expect(options).toEqual(["chart", "deployments", "pnl", "equity", "decision", "balances", "positions", "history", "orders", "events", "ledger", "sessions", "indicators"]);
});

test("the All tab: the block is added in Edit, saved by name with no `fit`, and stored as a version 3 document", async ({ page }) => {
  const w = await setup(page);
  await page.goto("/live");
  await page.getByRole("button", { name: "Edit layout" }).click();
  await page.getByTestId("add-kind").selectOption("indicators");
  await page.getByTestId("add-panel").click();
  await expect(block(page)).toHaveCount(1);
  await expect(page.locator('[data-panel-id="indicators"] [data-testid="panel-fit"]'), "Fit to content is not offered on it").toHaveCount(0);
  await expect(page.locator('[data-panel-id="orders"] [data-testid="panel-fit"]')).toHaveCount(1); // the other blocks keep it
  await expect(page.getByTestId("add-kind").locator('option[value="indicators"]')).toBeDisabled(); // single-instance
  await page.getByRole("button", { name: "Save as…" }).click();
  await page.getByLabel("Layout name").fill("Mine");
  await page.getByRole("button", { name: "Save layout" }).click();
  await expect.poll(() => w.layoutCalls.length).toBe(1);
  const spec = w.layoutCalls[0].body?.spec as { version: number; panels: Record<string, unknown>[] };
  expect(spec.version).toBe(3);
  const mine = spec.panels.filter((p) => p.kind === "indicators");
  expect(mine).toHaveLength(1);
  expect(Object.keys(mine[0]).sort()).toEqual(["h", "id", "kind", "w", "x", "y"]);
});

// ------------------------------------------------------------------------------------------------ the layout of a strategy tab

test("the generated default of a strategy tab has the block directly under the chart", async ({ page }) => {
  await setup(page);
  await page.goto("/live?tab=dep-a");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "default");
  await expect.poll(() => panelIds(page)).toEqual(["c1", "i1", "decision", "positions", "orders", "history", "events", "pnl"]);
  const c = await box(page.locator('[data-panel-id="c1"]').getByTestId("panel-box"));
  await expect.poll(async () => Math.round((await box(page.locator('[data-panel-id="i1"]').getByTestId("panel-box"))).y - (c.y + c.height))).toBe(14);
  const d = await box(page.locator('[data-panel-id="decision"]').getByTestId("panel-box"));
  const i = await box(page.locator('[data-panel-id="i1"]').getByTestId("panel-box"));
  expect(Math.round(d.y - (i.y + i.height))).toBe(14);
  expect(Math.round(i.width)).toBe(Math.round(c.width));
});

test("a strategy with a layout of its own or a shared layout does not get the block", async ({ page }) => {
  const w = await setup(page);
  w.own.set(SID_A, { version: 1, compact: true, panels: [ownChart("c1", 0), ownInfo("orders", 33)] });
  w.shared = { version: 1, compact: true, panels: [ownChart("c1", 0), ownInfo("events", 33)] };
  await page.goto("/live?tab=dep-a");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "own");
  await expect.poll(() => panelIds(page)).toEqual(["c1", "orders"]);
  await expect(block(page)).toHaveCount(0);
  await page.goto("/live?tab=dep-b");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "shared");
  await expect.poll(() => panelIds(page)).toEqual(["c1", "events"]);
  await expect(block(page)).toHaveCount(0);
  expect(w.tabCalls, "nothing was written").toEqual([]);
});

test("add the block in Edit, save for this strategy, reload: it is there", async ({ page }) => {
  const w = await setup(page);
  w.own.set(SID_B, { version: 1, compact: true, panels: [ownChart("c1", 0), ownInfo("orders", 33)] });
  await page.goto("/live?tab=dep-b");
  await expect(block(page)).toHaveCount(0);
  await page.getByTestId("strategy-edit-layout").click();
  await page.getByTestId("add-kind").selectOption("indicators");
  await expect(page.getByTestId("add-coin")).toBeVisible();
  await page.getByTestId("add-panel").click();
  await expect(block(page)).toHaveCount(1);
  await expect(page.getByTestId("panel-fit")).toHaveCount(1); // only the Orders block has it
  await page.getByTestId("save-own").click();
  await expect.poll(() => w.tabCalls.filter((c) => c.method === "PUT").length).toBe(1);
  const put = w.tabCalls.find((c) => c.method === "PUT") as { path: string; body: { spec: TabDoc } };
  expect(put.path).toBe(`/api/monitor/tab-layouts/${SID_B}`);
  const added = put.body.spec.panels.filter((p) => p.kind === "indicators");
  expect(added).toHaveLength(1);
  expect(added[0].slot).toBe(0);
  expect(Object.keys(added[0]).sort()).toEqual(["h", "id", "kind", "slot", "w", "x", "y"]);
  await page.reload();
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "own");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  await expect(block(page)).toHaveAttribute("data-strategy-id", B);
});

test("a multi-coin deployment: the block of slot 1 charts its second coin, a slot with no coin is not drawn and stays in the layout", async ({ page }) => {
  const w = await setup(page, newWorld({ deployments: [DEP_C] }));
  w.own.set(SID_C, { version: 1, compact: true, panels: [ownChart("c1", 0), ownInd("i1", 1, 33), ownInd("i2", 7, 78), ownInfo("orders", 123)] });
  await page.goto("/live?tab=dep-c");
  await expect(block(page)).toHaveCount(1);
  await expect(block(page)).toHaveAttribute("data-instrument", ETH);
  await expect(block(page)).toHaveAttribute("data-strategy-id", C2);
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  expect(await keys(legendItems(page))).toEqual(["3.value", "4.value"]);
  expect(new Set(w.seriesCalls.map((c) => c.id))).toEqual(new Set([C2]));
  await expect.poll(() => panelIds(page)).toEqual(["c1", "i1", "orders"]); // i2 has no coin: not drawn
  // editing and saving must not delete it
  await page.getByTestId("strategy-edit-layout").click();
  await expect(page.getByTestId("layout-note")).toContainText("1 block of this layout has no coin on this strategy");
  await page.getByTestId("compact-toggle").uncheck();
  await page.getByTestId("save-own").click();
  await expect.poll(() => w.tabCalls.filter((c) => c.method === "PUT").length).toBe(1);
  const put = w.tabCalls.find((c) => c.method === "PUT") as { body: { spec: TabDoc } };
  expect(put.body.spec.panels.map((p) => p.id).sort()).toEqual(["c1", "i1", "i2", "orders"]);
  expect(put.body.spec.panels.find((p) => p.id === "i2")?.slot).toBe(7);
});

test("the default of a two-coin deployment: a block under each chart, none over another", async ({ page }) => {
  await setup(page, newWorld({ deployments: [DEP_C] }));
  await page.goto("/live?tab=dep-c");
  await expect.poll(() => panelIds(page)).toEqual(["c1", "c2", "i1", "i2", "decision", "positions", "orders", "history", "events", "pnl"]);
  await expect(page.locator('[data-testid="indicators-block"]')).toHaveCount(2);
  const instruments = await page.getByTestId("indicators-block").evaluateAll((els) => els.map((e) => e.getAttribute("data-instrument")));
  expect(instruments).toEqual([BTC, ETH]);
  const c1 = await box(page.locator('[data-panel-id="c1"]').getByTestId("panel-box"));
  const i1 = await box(page.locator('[data-panel-id="i1"]').getByTestId("panel-box"));
  const i2 = await box(page.locator('[data-panel-id="i2"]').getByTestId("panel-box"));
  expect(Math.abs(i1.x - c1.x)).toBeLessThan(2);
  expect(i2.x).toBeGreaterThan(i1.x + i1.width - 2);
  expect(i1.y).toBeGreaterThan(c1.y + c1.height - 2);
});

test("folding the block closes it up to its header, and it opens again", async ({ page }) => {
  await setup(page);
  await page.goto("/live?tab=dep-a");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  const before = (await box(page.locator('[data-panel-id="i1"]').getByTestId("panel-box"))).height;
  await page.getByTestId("indicators-toggle").click();
  await expect.poll(async () => (await box(page.locator('[data-panel-id="i1"]').getByTestId("panel-box"))).height).toBeLessThan(before / 3);
  await expect(chart(page)).toBeHidden();
  await page.getByTestId("indicators-toggle").click();
  await expect(chart(page)).toBeVisible();
});

// ------------------------------------------------------------------------------------------------ narrow windows

for (const width of [880, 700, 420]) {
  test(`a window ${width} px wide: the block stays in one column, nothing runs out of the window`, async ({ page }) => {
    await setup(page);
    await page.setViewportSize({ width, height: 1500 });
    await page.goto("/live?tab=dep-a");
    await expect(block(page)).toHaveAttribute("data-state", "ok");
    await expect(chart(page)).toBeVisible();
    const b = await box(block(page));
    expect(b.x).toBeGreaterThanOrEqual(0);
    expect(b.x + b.width).toBeLessThanOrEqual(width + 1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
    const inner = await block(page).evaluate((el) => el.scrollWidth <= el.clientWidth + 1);
    expect(inner, "nothing inside the block is wider than the block").toBe(true);
    const item = await box(legendItems(page).first());
    expect(item.x + item.width).toBeLessThanOrEqual(width + 1);
  });
}

test("the empty sentence fits a narrow window too", async ({ page }) => {
  await setup(page, newWorld({ senders: [] }));
  await page.setViewportSize({ width: 420, height: 1500 });
  await page.goto("/live?tab=dep-a");
  await expect(block(page)).toHaveAttribute("data-state", "none");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
  await expect(page.getByTestId("indicators-hints")).toBeVisible();
});

// ------------------------------------------------------------------------------------------------ round 2: a big strategy

const UNNAMED = "40 more block outputs are not named in the strategy's block list (the list was too long for one message), so they cannot be drawn.";
// Patch D78: a strategy compiled before version 29 is also told what to do (the table of D1 says version 28)
const ADVICE = "To see them all, redeploy this strategy as a new version.";

test("a wide strategy: every indicator of the table is asked for and drawn, the outputs the table does not name are said", async ({ page }) => {
  const w = await setup(page, newWorld({ deployments: [DEP_D] }));
  await page.goto("/live?tab=dep-d");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  const all = indKeys(D1);
  expect(all.length).toBeGreaterThan(16);
  expect((await keys(legendItems(page))).sort()).toEqual([...all].sort());
  expect(await keys(legendItems(page))).toContain("35.close");
  await expect(page.getByTestId("indicators-not-drawn")).toHaveCount(0);
  await expect(page.getByTestId("indicators-unnamed")).toHaveText(UNNAMED);
  await expect(page.getByTestId("indicators-advice")).toHaveText(ADVICE);
  // every key was asked for, 8 at most in a request
  expect(new Set(w.seriesCalls.flatMap((c) => c.keys))).toEqual(new Set(all));
  expect(w.seriesCalls.every((c) => c.keys.length <= 8)).toBe(true);
  expect(w.errors).toEqual([]);
});

test("a Monitor service that keeps only 16 series: the page draws what came back and names what is not drawn", async ({ page }) => {
  await setup(page, newWorld({ deployments: [DEP_D], cap: 16 }));
  await page.goto("/live?tab=dep-d");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  const got = await keys(legendItems(page));
  expect(got.sort()).toEqual(indKeys(D1).slice(0, 16).sort());
  const text = await page.getByTestId("indicators-not-drawn").innerText();
  expect(text).toContain("Not drawn, because the Monitor service holds no current values for them:");
  expect(text).toContain("Kronos forecast (96,6) Predicted close");
  expect(text).toContain("This Monitor service keeps at most 16 values per strategy.");
  await expect(page.getByTestId("indicators-unnamed")).toHaveText(UNNAMED);
  await expect(page.getByTestId("indicators-advice")).toHaveText(ADVICE);
});

const STEP_NAMES = ["Deploy again with other settings…", "Stop & flatten…", "Stop deployment…", "Validate (deploys nothing)", "compiled again", "Deploy…"];
const notes = (page: Page) => page.getByTestId("indicators-notes");
// the advice row is no scrolling box: all of it must lie inside the card, the How? button too
async function expectAdviceRowVisible(page: Page) {
  const card = await box(block(page));
  for (const id of ["indicators-advice-row", "indicators-how"]) {
    const b = await box(page.getByTestId(id));
    expect(b.x, id).toBeGreaterThanOrEqual(card.x - 1);
    expect(b.x + b.width, id).toBeLessThanOrEqual(card.x + card.width + 1);
    expect(b.y + b.height, id).toBeLessThanOrEqual(card.y + card.height + 1);
  }
  expect(await page.getByTestId("indicators-advice-row").evaluate((el) => el.scrollHeight <= el.clientHeight + 1)).toBe(true);
}
const fits = (l: Locator) => l.evaluate((el) => el.scrollHeight <= el.clientHeight + 0);

// The advice and its "How?" button, measured on what the owner SEES: the notes box scrolls inside itself (56 px at most), so its
// scroll height must not be taller than its box, and the steps lie in a panel of their own over the top of the chart, inside the card.
for (const width of [1024, 800]) {
  test(`${width} px: the closed note is whole in its box, How? opens the steps whole inside the card, nothing moves`, async ({ page }) => {
    await setup(page, newWorld({ deployments: [DEP_D] }));
    await page.setViewportSize({ width, height: 1500 });
    await page.goto("/live?tab=dep-d");
    await expect(page.getByTestId("indicators-unnamed")).toHaveText(UNNAMED);
    await expect(page.getByTestId("indicators-advice")).toHaveText(ADVICE);
    await expect(page.getByTestId("indicators-how")).toHaveAttribute("aria-expanded", "false");
    await expect(page.getByTestId("indicators-how-panel")).toHaveCount(0); // closed by default
    expect(await fits(notes(page)), "the whole note is visible without scrolling in the notes box").toBe(true);
    const box0 = await box(block(page));
    const chart0 = await box(chart(page));
    const nb = await box(notes(page));
    console.log(`ADVICE-CLOSED width=${width} notes=${Math.round(nb.height)}px scroll=${await notes(page).evaluate((el) => el.scrollHeight)}px`);
    await expectAdviceRowVisible(page);
    await page.getByTestId("indicators-how").click();
    const panel = page.getByTestId("indicators-how-panel");
    await expect(panel).toBeVisible();
    await expect(page.getByTestId("indicators-how")).toHaveAttribute("aria-expanded", "true");
    expect(await fits(panel), "every step is visible without scrolling in the panel").toBe(true);
    const pb = await box(panel);
    const card = await box(block(page));
    expect(pb.x).toBeGreaterThanOrEqual(card.x - 1);
    expect(pb.y).toBeGreaterThanOrEqual(card.y - 1);
    expect(pb.x + pb.width).toBeLessThanOrEqual(card.x + card.width + 1);
    expect(pb.y + pb.height).toBeLessThanOrEqual(card.y + card.height + 1);
    const steps = page.getByTestId("indicators-how-steps").locator("li");
    await expect(steps).toHaveCount(4);
    for (let i = 0; i < 4; i++) {
      const sb = await box(steps.nth(i));
      expect(sb.y).toBeGreaterThanOrEqual(pb.y - 1);
      expect(sb.y + sb.height).toBeLessThanOrEqual(pb.y + pb.height + 1);
    }
    const all = (await texts(steps)).join(" ");
    for (const name of STEP_NAMES) expect(all, name).toContain(name);
    await expect(page.getByTestId("indicators-how-note")).toContainText("Do not reload the page");
    console.log(`ADVICE-OPEN width=${width} panel=${Math.round(pb.height)}px scroll=${await panel.evaluate((el) => el.scrollHeight)}px card=${Math.round(card.height)}px`);
    // it takes no room and moves nothing
    const box1 = await box(block(page));
    const chart1 = await box(chart(page));
    expect(box1.height).toBeCloseTo(box0.height, 0);
    expect(chart1.y).toBeCloseTo(chart0.y, 0);
    expect(chart1.height).toBeCloseTo(chart0.height, 0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
    expect(await panel.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    // closing: a second press, Close, Escape
    await page.getByTestId("indicators-how").click();
    await expect(panel).toHaveCount(0);
    await page.getByTestId("indicators-how").click();
    await page.getByTestId("indicators-how-close").click();
    await expect(panel).toHaveCount(0);
    await page.getByTestId("indicators-how").click();
    await expect(panel).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(panel).toHaveCount(0);
    // the open state is not stored anywhere: a reload shows it closed
    await page.getByTestId("indicators-how").click();
    await page.reload();
    await expect(page.getByTestId("indicators-unnamed")).toBeVisible();
    await expect(page.getByTestId("indicators-how-panel")).toHaveCount(0);
  });
}

test("420 px: the closed note is no worse than before D78, the open steps stay in the card and can be scrolled to the end", async ({ page }) => {
  await setup(page, newWorld({ deployments: [DEP_D] }));
  await page.setViewportSize({ width: 420, height: 1500 });
  await page.goto("/live?tab=dep-d");
  await expect(page.getByTestId("indicators-unnamed")).toHaveText(UNNAMED);
  await expect(page.getByTestId("indicators-advice")).toHaveText(ADVICE);
  const closed = await notes(page).evaluate((el) => ({ scroll: el.scrollHeight, box: el.clientHeight }));
  console.log(`ADVICE-CLOSED width=420 notes=${closed.box}px scroll=${closed.scroll}px`);
  expect(closed.scroll, "main already had 100 px of text in the 56 px box at this width").toBeLessThanOrEqual(100);
  await expectAdviceRowVisible(page);
  await page.getByTestId("indicators-how").click();
  const panel = page.getByTestId("indicators-how-panel");
  await expect(panel).toBeVisible();
  const pb = await box(panel);
  const card = await box(block(page));
  console.log(`ADVICE-OPEN width=420 panel=${Math.round(pb.height)}px scroll=${await panel.evaluate((el) => el.scrollHeight)}px card=${Math.round(card.height)}px`);
  expect(pb.x).toBeGreaterThanOrEqual(card.x - 1);
  expect(pb.y).toBeGreaterThanOrEqual(card.y - 1);
  expect(pb.x + pb.width).toBeLessThanOrEqual(card.x + card.width + 1);
  expect(pb.y + pb.height).toBeLessThanOrEqual(card.y + card.height + 1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
  expect(await panel.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  // the end of the list is reachable by scrolling inside the panel
  await panel.evaluate((el) => { el.scrollTop = el.scrollHeight; });
  const lastStep = await box(page.getByTestId("indicators-how-note"));
  expect(lastStep.y + lastStep.height).toBeLessThanOrEqual(pb.y + pb.height + 1);
  await page.getByTestId("indicators-how-close").click();
  await expect(panel).toHaveCount(0);
});

test("a strategy of compiler version 29 that still has unnamed outputs is not told to recompile, version 28 and a missing version are", async ({ page }) => {
  await setup(page, newWorld({ deployments: [DEP_D], cv: 29 }));
  await page.goto("/live?tab=dep-d");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  await expect(page.getByTestId("indicators-unnamed")).toHaveText(UNNAMED);
  await page.reload();
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  await expect(page.getByTestId("indicators-unnamed")).not.toContainText("Recompile");
  await expect(page.getByTestId("indicators-how")).toHaveCount(0); // no advice, no How?
  await expect(page.getByTestId("indicators-advice")).toHaveCount(0);
  const old = await page.context().newPage();
  await setup(old, newWorld({ deployments: [DEP_D], cv: 28 }));
  await old.goto("/live?tab=dep-d");
  await expect(old.getByTestId("indicators-unnamed")).toHaveText(UNNAMED);
  await expect(old.getByTestId("indicators-advice")).toHaveText(ADVICE);
  const none = await page.context().newPage();
  await setup(none, newWorld({ deployments: [DEP_D], cv: 0 }));
  await none.goto("/live?tab=dep-d");
  await expect(none.getByTestId("indicators-unnamed")).toHaveText(UNNAMED);
  await expect(none.getByTestId("indicators-advice")).toHaveText(ADVICE);
});

test("the legend has no duplicate name and no two lines of one pane share a colour", async ({ page }) => {
  await setup(page, newWorld({ deployments: [DEP_D] }));
  await page.goto("/live?tab=dep-d");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  const names = await texts(page.locator('[data-testid="indicators-legend-item"]'));
  const labels = names.map((n) => n.replace(/ [-0-9.e+]+$/, ""));
  expect(new Set(labels).size).toBe(labels.length);
  const panes = await page.getByTestId("indicators-legend-pane").evaluateAll((els) => els.map((e) => ({ id: e.getAttribute("data-pane"), colours: [...e.querySelectorAll("[data-testid=indicators-legend-item]")].map((i) => `${i.getAttribute("data-color")}|${i.getAttribute("data-dash")}`) })));
  expect(panes.length).toBeGreaterThanOrEqual(3);
  for (const p of panes) expect(new Set(p.colours).size, p.id ?? "").toBe(p.colours.length);
  const price = panes.find((p) => p.id === "price");
  expect(price?.colours.length).toBeGreaterThanOrEqual(14);
});

test("a pane's all / none switch hides or shows its lines in one click", async ({ page }) => {
  await setup(page, newWorld({ deployments: [DEP_D] }));
  await page.goto("/live?tab=dep-d");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  const price = page.locator('[data-testid="indicators-legend-pane"][data-pane="price"]');
  const n = await price.locator("[data-testid=indicators-legend-item]").count();
  expect(n).toBeGreaterThanOrEqual(14);
  await price.getByTestId("indicators-pane-none").click();
  await expect(chart(page)).toHaveAttribute("data-overlay-lines", "");
  await expect(price.locator('[data-testid="indicators-legend-item"][data-hidden="yes"]')).toHaveCount(n);
  await price.getByTestId("indicators-pane-all").click();
  await expect(price.locator('[data-testid="indicators-legend-item"][data-hidden="no"]')).toHaveCount(n);
  expect(((await chart(page).getAttribute("data-overlay-lines")) ?? "").split(",").length).toBe(n);
});

for (const [width, height] of [[1440, 900], [1024, 800], [800, 800]] as const) {
  for (const [dep, id, panes] of [[DEP_A, "dep-a", 2], [DEP_D, "dep-d", 4]] as const) {
    test(`the chart, its panes and the time axis are inside the card at ${width} px (${panes} sub-panes)`, async ({ page }) => {
      await setup(page, newWorld({ deployments: [dep] }));
      await page.setViewportSize({ width, height });
      await page.goto(`/live?tab=${id}`);
      await expect(block(page)).toHaveAttribute("data-state", "ok");
      await expect(chart(page)).toHaveAttribute("data-pane-count", String(panes));
      await block(page).scrollIntoViewIfNeeded();
      const card = await box(block(page));
      const ch = await box(chart(page));
      const lg = await box(page.getByTestId("indicators-legend"));
      expect(ch.y).toBeGreaterThanOrEqual(card.y - 1);
      expect(ch.y + ch.height, "the chart ends inside the card: the time axis is visible").toBeLessThanOrEqual(card.y + card.height + 1);
      expect(lg.height, "the legend has a height of its own").toBeLessThanOrEqual(100);
      expect(ch.height, "the panes have room").toBeGreaterThan(160 + 40 * panes);
      // nothing in the card scrolls: the card body is not taller than its box
      const body = await block(page).locator(".inst-body").evaluate((el) => el.scrollHeight <= el.clientHeight + 1);
      expect(body).toBe(true);
    });
  }
}

test("the mouse wheel over the chart scrolls the page (it does not zoom the chart)", async ({ page }) => {
  await setup(page);
  await page.setViewportSize({ width: 1440, height: 700 });
  await page.goto("/live?tab=dep-a");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  await block(page).scrollIntoViewIfNeeded();
  const b = await box(chart(page));
  // the element that scrolls the page: the first scrollable ancestor of the block
  const top = () => block(page).evaluate((el) => {
    let n: HTMLElement | null = el;
    while (n && n.scrollHeight <= n.clientHeight + 1) n = n.parentElement;
    return n ? n.scrollTop : -1;
  });
  const before = await top();
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2);
  await page.mouse.wheel(0, 300);
  await expect.poll(top).toBeGreaterThan(before);
});

test("folding the block stops its requests", async ({ page }) => {
  test.setTimeout(45_000);
  const w = await setup(page);
  await page.goto("/live?tab=dep-a");
  await expect(block(page)).toHaveAttribute("data-state", "ok");
  await page.getByTestId("indicators-toggle").click();
  await expect(chart(page)).toBeHidden();
  const before = { series: w.seriesCalls.length };
  await page.waitForTimeout(8000); // longer than one series poll (6 s); only this block asks for series
  expect(w.seriesCalls.length).toBe(before.series);
});

test("a deployment with 12 coins: the default has an Indicators block for the first 6 and Edit says so", async ({ page }) => {
  const coins = Array.from({ length: 12 }, (_, i) => `COIN${i}USDT-LINEAR.BYBIT`);
  const dep: Dep = { ...DEP_A, instrument_id: coins[0], instruments: coins };
  await setup(page, newWorld({ deployments: [dep] }));
  await page.goto("/live?tab=dep-a");
  await expect(wrap(page)).toHaveAttribute("data-layout-source", "default");
  await expect.poll(async () => (await panelIds(page)).filter((id) => /^i\d+$/.test(id ?? "")).length).toBe(6);
  await page.getByTestId("strategy-edit-layout").click();
  await expect(page.getByTestId("layout-note")).toContainText("the generated default has an Indicators block for the first 6 of 12 coins only");
});

test("a coin that has an Indicators block already cannot get a second one", async ({ page }) => {
  const w = await setup(page);
  w.own.set(SID_A, { version: 1, compact: true, panels: [ownChart("c1", 0), ownInd("i1", 0, 33)] });
  await page.goto("/live?tab=dep-a");
  await page.getByTestId("strategy-edit-layout").click();
  await page.getByTestId("add-kind").selectOption("indicators");
  await expect(page.getByTestId("add-slot-taken")).toBeVisible();
  await expect(page.getByTestId("add-panel")).toBeDisabled();
});
