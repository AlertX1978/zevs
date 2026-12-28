// Mocked platform API for the browser tests (page.route). Shapes follow the API and real
// responses; ids and secrets are fake. `compiles` records every POST /api/compile body, i.e. the graph
// document the app would validate/save: this is what the tests assert on.

import { readFileSync } from "node:fs";
import type { Page } from "@playwright/test";

export const STRATEGY_ID = "11111111-1111-4111-8111-111111111111";

const nodes = JSON.parse(readFileSync(new URL("./fixtures/nodes.json", import.meta.url), "utf8"));
const emptyGraph = { schema_version: 1, name: "e2e strategy", nodes: [], edges: [] };
const now = 1_800_000_000;

const storageGroups = Object.fromEntries(
  ["deleted_strategies", "stuck", "orphan_files", "deployed", "comparisons", "in_progress", "manual", "other"].map((g) => [
    g,
    { kind: ["deleted_strategies", "stuck", "orphan_files"].includes(g) ? "remove" : "kept", count: 0, bytes: 0, trace_bytes: 0 },
  ]),
);
const storageDoc = { totals: { backtests: 0, bytes: 0, trace_bytes: 0 }, groups: storageGroups, cleanup: { state: "idle" } };

const nodeStatus = {
  available: true,
  age_seconds: 1,
  ts: now,
  environment: "demo",
  paper: true,
  engine_version: "2.0.0rc9",
  mode_source: "platform",
  node: { state: "running" },
  deployment: null,
};

const json = {
  session: {
    authenticated: true,
    csrf_token: "e2e-csrf",
    expires_at: now + 86_400,
  },
  health: {
    status: "ok",
    version: "1.0.0",
    engine: { version: "2.0.0rc9", node: "2.0.0rc9", platform_api: "2.0.0rc9", mismatch: false },
    components: {
      database: { ok: true },
      catalog: { ok: true, path: "/catalog" },
      jobs: { ok: true },
      backtester: { ok: true, age_seconds: 1 },
      node: { ok: true, age_seconds: 1, engine_version: "2.0.0rc9" },
    },
  },
  settings: {
    mode: { selected: "demo", running: "demo", running_paper: true, applied: true, source: "platform", locked: false, locked_reason: null, node_available: true, notice: null, updated_at: "2026-01-01T00:00:00Z" },
    mainnet_gate: { set: false, variable: "BYBIT_MAINNET_CONFIRM", required_value: "x", steps: [], phrase_required: "TRADE REAL MONEY ON MAINNET" },
    paper: { starting_balance: 10000, leverage: 1, currency: "USDT", account_id: "PAPER", epoch: "e", reset_at: null, running_with: null, account: null, semantics: [], limits: { min_balance: 10, max_balance: 1e9, max_leverage: 100 } },
    keys: {
      testnet: { set: false, last4: null, saved_at: null, source: null, tested: null },
      mainnet: { set: false, last4: null, saved_at: null, source: null, tested: null },
    },
    exchange_account: null,
    secrets_store: { ok: true, error: null },
    node: { available: true, age_seconds: 1, state: "running" },
  },
  deployments: { current: null, node: nodeStatus, history: [], mainnet_confirm_phrase_required: false },
  catalog: {
    instruments: [{ instrument_id: "BTCUSDT-LINEAR.BYBIT", type: "CryptoPerpetual", price_precision: 2, size_precision: 3, base_currency: "BTC", quote_currency: "USDT" }],
    bar_types: [],
  },
  strategy: {
    id: STRATEGY_ID,
    name: "e2e strategy",
    created_at: now,
    updated_at: now,
    current_version: 1,
    compile_ok: false,
    code_sha256: null,
    graph_sha256: null,
    instrument_id: null,
    interval: null,
    places_orders: false,
  },
  version: {
    strategy_id: STRATEGY_ID,
    version: 1,
    graph: emptyGraph,
    graph_sha256: null,
    code_sha256: null,
    compiler_version: 4,
    compile_ok: false,
    errors: [],
    warnings: [],
    info: {},
    created_at: now,
    note: null,
    code: null,
  },
};

/** the default GET /settings document (Demo mode); specs spread it to build other modes */
export const baseSettings = json.settings;

// Patch 5.3: GET /settings/forecast (Kronos "refresh every N bars" per interval): the built-in defaults, forecaster off
const forecastIntervals = ["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND", "1-MINUTE", "3-MINUTE", "5-MINUTE", "15-MINUTE", "30-MINUTE", "1-HOUR", "2-HOUR", "4-HOUR", "6-HOUR", "12-HOUR", "1-DAY"];
const forecastDefaults: Record<string, number> = Object.fromEntries(forecastIntervals.map((i) => [i, i === "1-MINUTE" ? 15 : i === "3-MINUTE" || i === "5-MINUTE" ? 5 : /SECOND/.test(i) ? 60 : 1]));
const forecastSettings = {
  intervals: forecastIntervals,
  every_n: forecastDefaults,
  defaults: forecastDefaults,
  custom: [] as string[],
  min: 1,
  max: 1000,
  forecaster: { configured: false, reachable: false, message: "", model: null },
};

export interface GraphDoc {
  nodes: { id: string; type: string; params?: Record<string, unknown> }[];
  edges: { id?: string; source: string; source_port: string; target: string; target_port: string }[];
}

function listing(symbol: string, product: "SPOT" | "LINEAR" | "INVERSE", quote: string, turnover: number, extra: Record<string, unknown> = {}) {
  return {
    instrument_id: `${symbol}-${product}.BYBIT`,
    symbol,
    product,
    status: "Trading",
    delisted: false,
    base_coin: symbol.replace(new RegExp(`${quote}$`), ""),
    quote_coin: quote,
    tick_size: "0.1",
    lot_step: "0.001",
    min_qty: "0.001",
    max_qty: "100",
    min_notional: 5,
    max_leverage: product === "SPOT" ? null : 100,
    last_price: 100,
    turnover_24h: turnover,
    synced_at: now,
    favorite: false,
    ...extra,
  };
}

/** the synchronized instrument registry served by the mock (GET /api/instruments filters like the real API) */
export const REGISTRY = [
  listing("BTCUSDT", "LINEAR", "USDT", 9e9),
  listing("ETHUSDT", "LINEAR", "USDT", 4e9),
  listing("SOLUSDT", "LINEAR", "USDT", 6e8),
  listing("DOGEUSDT", "LINEAR", "USDT", 2e7),
  listing("PEPEUSDC", "LINEAR", "USDC", 5e5),
  listing("OLDUSDT", "LINEAR", "USDT", 0, { status: "Delisted", delisted: true }),
  listing("BTCUSDT", "SPOT", "USDT", 3e8),
  listing("DOGEUSDT", "SPOT", "USDT", 1e7),
  listing("BTCUSD", "INVERSE", "USD", 1e8),
];

export interface MockApi {
  /** graph documents of every POST /api/compile (live validation, debounced by the app) */
  compiles: GraphDoc[];
  /** query strings of every GET /api/instruments (the picker) */
  instrumentQueries: URLSearchParams[];
  /** bodies of PUT /api/instruments/favorites and the number of POST /api/instruments/sync */
  favoritePuts: Record<string, unknown>[];
  syncPosts: number;
  /** requests that reached the mock without a handler */
  unmocked: string[];
}

export interface MockOptions {
  /** graph of the stored strategy version (default: empty canvas) */
  graph?: unknown;
  /** answers POST /api/compile (live validation) for the posted graph; default: ok with no issues */
  compile?: (graph: GraphDoc) => unknown;
}

/** Nothing bought and nothing connected (premium-page.spec plays the other states). */
export const PREMIUM_OFF = {
  agent: "ok",
  test_shop: false,
  clock_off_seconds: 0,
  connection: { state: "none", url: "", check: "482 177", expires_at: null, name: "", account: "", error: "", trying_again: false, next_at: null },
  licence: { state: "none", reason: "", renewed_at: null, valid_until: null },
  order: "none",
  package: { state: "none", version: "", previous: "", done: 0, total: 0, error: "", numbers: {}, parts_down: [] },
  running: [],
};

export async function mockApi(page: Page, opts: MockOptions = {}): Promise<MockApi> {
  const api: MockApi = { compiles: [], instrumentQueries: [], favoritePuts: [], syncPosts: 0, unmocked: [] };
  const favorites = new Set<string>();
  const withGraph = <T extends { graph: unknown }>(v: T): T => (opts.graph === undefined ? v : { ...v, graph: opts.graph });
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    const method = req.method();
    const ok = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

    if (path === "/instruments/sync" && (method === "GET" || method === "POST")) {
      if (method === "POST") api.syncPosts++;
      const body = { running: false, last_started: now, last_finished: now, last_ok: now, ok: true, products: {}, interval_hours: 6, total: REGISTRY.length, trading: REGISTRY.length - 1, delisted: 1 };
      return ok(method === "POST" ? { ...body, started: true } : body, method === "POST" ? 202 : 200);
    }
    if (method === "PUT" && path === "/instruments/favorites") {
      const b = req.postDataJSON() as { instrument_id: string; favorite: boolean };
      api.favoritePuts.push(b);
      if (b.favorite) favorites.add(b.instrument_id);
      else favorites.delete(b.instrument_id);
      return ok({ favorites: [...favorites] });
    }
    if (method === "GET" && path === "/instruments") {
      const q = new URL(req.url()).searchParams;
      api.instrumentQueries.push(q);
      const needle = (q.get("q") ?? "").toUpperCase();
      const found = REGISTRY.filter((r) => {
        if (q.get("product") && r.product !== q.get("product")) return false;
        if (q.get("quote") && r.quote_coin !== q.get("quote")) return false;
        const status = q.get("status");
        if (status === "Delisted" ? !r.delisted : status ? r.delisted || r.status !== status : false) return false;
        if (r.turnover_24h < Number(q.get("min_turnover") ?? 0)) return false;
        if (q.get("favorites") === "true" && !favorites.has(r.instrument_id)) return false;
        return !needle || r.symbol.includes(needle) || r.base_coin.includes(needle);
      })
        .map((r) => ({ ...r, favorite: favorites.has(r.instrument_id) }))
        .sort((a, b) => b.turnover_24h - a.turnover_24h);
      const quotes = [...new Set(REGISTRY.filter((r) => !q.get("product") || r.product === q.get("product")).map((r) => r.quote_coin))].sort();
      const sync = { running: false, last_started: now, last_finished: now, last_ok: now, ok: true, products: {}, interval_hours: 6, total: REGISTRY.length, trading: REGISTRY.length - 1, delisted: 1 };
      return ok({ instruments: found, total: found.length, limit: Number(q.get("limit") ?? 200), offset: 0, quote_coins: quotes, sync });
    }
    if (method === "GET" && path === "/data/jobs") return ok({ jobs: [] }); // the Backtest page looks for a download of an earlier visit
    // no backtest starts without an answer about the stored data: everything is there (specs about downloads mock their own)
    if (method === "POST" && path === "/coverage/check") return ok({ purpose: "backtest", instrument_id: "BTCUSDT-LINEAR.BYBIT", applicable: true, native_warmup: false, series: [], missing_total_bars: 0, missing_series: 0, estimated_requests: 0, auto_download: false, auto_download_max_klines: 600_000, complete: true });
    const one = method === "GET" ? REGISTRY.find((r) => path === `/instruments/${r.instrument_id}`) : undefined;
    if (one) return ok(one); // the Backtest page reads the listing date of the chosen coin
    if (method === "GET") {
      // Patch D62b: the mainnet node's Monitor backend (/monitor-mainnet/...) answers the same defaults as the demo one
      const mpath = path.startsWith("/monitor-mainnet/") ? path.replace("/monitor-mainnet/", "/monitor/") : path;
      if (path === "/auth/session") return ok(json.session);
      if (path === "/auth/state") return ok({ own_password: true });
      if (path === "/auth/sign-in") return ok({ own_password: true, two_step: false, recovery_left: 0 }); // sign-in.spec mocks its own
      if (path === "/health") return ok(json.health);
      if (path === "/settings") return ok(json.settings);
      if (path === "/deployments") return ok(json.deployments);
      if (path === "/deployments/remembered-limits") return ok({ found: false }); // Patch D63: nothing remembered (specs that test it mock their own)
      if (path === "/node/status") return ok(nodeStatus);
      if (path === "/nodes") return ok(nodes);
      if (path === "/settings/forecast") return ok(forecastSettings); // Patch 5.3: the built-in Kronos defaults (specs that test the card mock their own)
      if (path === "/storage/backtests") return ok(storageDoc); // Patch D81: nothing stored (specs that test the Storage block mock their own)
      if (path === "/data/catalog") return ok(json.catalog);
      if (path === "/monitor/layouts") return ok({ layouts: [], max_layouts: 50 }); // Patch 4.1: none saved (specs that test layouts mock their own)
      if (path.startsWith("/monitor/tab-layouts/")) return ok({ strategy_id: path.split("/").pop(), own: null, shared: null, own_count: 0, max_own_layouts: 200 }); // Patch D77: no strategy tab has a stored layout (specs that test them mock their own)
      if (path === "/candles/history") return ok({ found: false, count: 0, candles: [], sources: { catalog: 0, bybit: 0 }, missing: [], fill: { status: "none", bybit_calls: 0 } }); // Patch D22: no kline history (specs that test it mock their own)
      if (mpath === "/monitor/api/equity") return ok({ generation: 1, currency: null, points: 0, equity: null, peak: null, drawdown_pct: null, max_drawdown_pct: 0, thinned: false, unpriced_positions: 0, series: [], paper: false }); // Patch D20: no equity yet (specs that test it mock their own)
      if (mpath === "/monitor/api/strategies/pnl") return ok({ generation: 1, paper: false, scope: "since_monitor_start", since: now, currency: null, strategies: [], deployments: [], combined: {}, series: [], truncated: false }); // Patch 4.4: no strategy activity (specs that test it mock their own)
      if (mpath === "/monitor/api/strategies/pnl/series") return ok({ generation: 1, currency: null, series: {}, unknown: [] });
      // Patch 4.2 + 4.3: no strategy sends telemetry (specs that test it mock their own)
      if (mpath === "/monitor/api/telemetry/latest") return ok(req.url().includes("strategy_id=") ? {} : { strategies: [], dropped: 0, server_time: now, hours: 6 });
      if (mpath === "/monitor/api/telemetry/log") return ok({ entries: [], hours: 6, server_time: now });
      if (mpath === "/monitor/api/telemetry/series") return ok({ strategy_id: "", series: {}, server_time: now });
      if (mpath === "/monitor/api/paper-sessions") return ok({ sessions: [], max_sessions: 30 }); // Patch D18: no earlier paper sessions (specs that test them mock their own)
      if (mpath === "/monitor/api/positions/history") return ok({ generation: 1, trading_epoch: null, paper: false, limit: 100, offset: 0, total: 0, held: 0, dropped: 0, capacity: 1000, rows: [], server_time: now }); // Patch D43: no closed positions (specs that test them mock their own)
      if (path === "/update") return ok({ enabled: true, checked_at: null, version: "1.1.0", notice: null }); // every page asks for news of a version; none here (update-line.spec mocks its own)
      if (path === "/premium/status") return ok(PREMIUM_OFF); // every page asks for the yellow line
      if (path === `/strategies/${STRATEGY_ID}`) return ok({ ...json.strategy, version: withGraph(json.version) });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(withGraph(json.version));
    }
    if (method === "POST" && path === "/premium/check") return ok({ accepted: true }); // the page Premium asks when it is opened
    if (method === "POST" && path === "/compile") {
      const graph = (req.postDataJSON() as { graph: GraphDoc }).graph;
      api.compiles.push(graph);
      return ok(opts.compile ? opts.compile(graph) : { ok: true, errors: [], warnings: [], info: {} });
    }
    if (method === "PUT" && path === `/strategies/${STRATEGY_ID}`) {
      return ok({ id: STRATEGY_ID, name: "e2e strategy", version: null }); // autosave: nothing is persisted
    }
    api.unmocked.push(`${method} ${path}`);
    return ok({ error: "not_mocked", message: `e2e: ${method} ${path} is not mocked` }, 404);
  });
  return api;
}

/** Patch D14: one stored backtest for `mockBacktests` (`result` has no `job`; the mock adds it like the API does). */
export interface MockBacktest {
  job: { id: string } & Record<string, unknown>;
  result: Record<string, unknown>;
}

/**
 * Serves stored backtests: the run list, the job, `/result` and `/equity` (which, like the API, returns
 * only `by_side.stats`, and nothing when the result has no `by_side`). Call after `mockApi`.
 */
export async function mockBacktests(page: Page, items: MockBacktest[]): Promise<void> {
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    const ok = (body: unknown) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
    if (req.method() !== "GET") return route.fallback();
    if (path === "/strategies") return ok({ strategies: [json.strategy] });
    if (path === "/backtests") return ok({ backtests: items.map((i) => i.job) });
    const m = /^\/backtests\/([^/]+)(?:\/(result|equity))?$/.exec(path);
    const item = m && items.find((i) => i.job.id === m[1]);
    if (!m || !item) return route.fallback();
    if (m[2] === "result") return ok({ job: item.job, ...item.result });
    if (m[2] === "equity") {
      const bySide = item.result.by_side as { basis: string; stats: unknown } | undefined;
      return ok({ equity: item.result.equity, summary: item.result.summary, ...(bySide ? { by_side: { basis: bySide.basis, stats: bySide.stats } } : {}) });
    }
    return ok(item.job);
  });
}
