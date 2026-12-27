// Patch D62b: a mocked world with two nodes (a demo node and a mainnet node) for the browser tests. The world is a plain object
// the specs change while the page runs (the mainnet node starts, a key is saved, a deployment appears); every route reads it
// again on each request. /api and both Monitor backends (/monitor/ and /monitor-mainnet/, REST and WebSocket) are mocked, with
// distinct data per node so that a test can prove nothing of one node is drawn under the other's label.
//
// `twoNodes: false` is an API without a second node: no `nodes`, `active_all`, `history_all`, `node` or `demo_only`.

import type { Page, Route, WebSocketRoute } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "./mock-api.ts";

export const now = 1_800_000_000;
export const BTC = "BTCUSDT-LINEAR.BYBIT";
export const ETH = "ETHUSDT-LINEAR.BYBIT";
export const SOL = "SOLUSDT-LINEAR.BYBIT";
export const PHRASE = "TRADE REAL MONEY ON MAINNET";
export const SPECS = [
  { name: "fast", default: 8, min: 2, max: 50, integer: true },
  { name: "slow", default: 21, min: 3, max: 200, integer: true },
];

const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

export const strategy = { id: STRATEGY_ID, name: "EMA inputs", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: true };
export const version = {
  strategy_id: STRATEGY_ID,
  version: 1,
  graph: { schema_version: 1, name: "EMA inputs", nodes: [], edges: [] },
  graph_sha256: "b".repeat(64),
  code_sha256: "a".repeat(64),
  compiler_version: 25,
  compile_ok: true,
  errors: [],
  warnings: [],
  info: { instrument_id: BTC, interval: "1-MINUTE", warmup_bars: 30, places_orders: true, order_action_nodes: ["market_buy"], inputs: SPECS },
  created_at: now,
  note: null,
};

export type Row = Record<string, unknown> & { id: string; node?: "demo" | "mainnet" };

/** One deployment row as the API sends it. */
export function row(id: string, coin: string, node: "demo" | "mainnet", over: Record<string, unknown> = {}): Row {
  const slot = id.slice(0, 5).toUpperCase();
  const mainnet = node === "mainnet";
  return {
    id,
    strategy_id: STRATEGY_ID,
    strategy_version: 1,
    strategy_name: "EMA inputs",
    code_sha256: "a".repeat(64),
    environment: mainnet ? "mainnet" : "demo",
    node,
    instrument_id: coin,
    instruments: [coin],
    instrument_count: 1,
    risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
    risk_by_instrument: {},
    dry_run: false,
    flatten_only: false,
    sizing_leverage: 1,
    inputs: { fast: 5, slow: 21 },
    label: `EMA inputs v1 · ${coin.split("-")[0]} · fast=5`,
    places_orders: true,
    state: "active",
    created_at: now - (mainnet ? 100 : 200),
    stopped_at: null,
    stop_reason: null,
    slot,
    nautilus_strategy_id: `GraphStrategy-${slot}`,
    paused_restart: false,
    node_state: "loaded",
    node_error: null,
    deployment_state: "running",
    instances: [{ instrument_id: coin, slot, nautilus_strategy_id: `GraphStrategy-${slot}`, state: "loaded", error: null, risk_cap: "code-only", since: now }],
    ...over,
  };
}

export const DEMO_DEP = "dddddddd-dddd-4ddd-8ddd-dddddddddddd";
export const MAIN_DEP = "mmmmmmmm-mmmm-4mmm-8mmm-mmmmmmmmmmmm";

export interface World {
  /** false: an API without a second node */
  twoNodes: boolean;
  demoNode: { available: boolean; pinned: boolean; environment: string; paper: boolean };
  mainnet: { running: boolean; environment: "mainnet" | "testnet"; keys: boolean; gate: boolean; error: string | null };
  demoActive: Row[];
  mainnetActive: Row[];
  demoHistory: Row[];
  mainnetHistory: Row[];
  /** the settings mode document (`selected`) */
  modeSelected: string;
  /** POST /deployments (not validate-only) answers this refusal */
  refuse: { status: number; code: string; message?: string; payload?: Record<string, unknown> } | null;
  /** POST /deployments with validate_only answers this refusal */
  refuseValidate: { status: number; code: string; message?: string; payload?: Record<string, unknown> } | null;
  /** delay (ms) before the mainnet WebSocket sends its snapshot */
  mainnetSnapshotDelayMs: number;
  /** Patch D63: the answer of GET /deployments/remembered-limits (the API sends {found: false} when it remembers nothing); "fail" = a server error */
  remembered: Record<string, unknown> | "fail";
  /** Patch D63: the `capabilities` each node publishes (`order_limits` = it checks the size limits itself) */
  capabilities: { demo: string[]; mainnet: string[] };
  /** Patch D70: the "Real-money trading" switch: stored value, the deployments that block turning it off, a refusal to answer, an older API without it */
  switch: {
    on: boolean;
    blocked: { id: string; strategy_name: string }[];
    refuse: { status: number; code: string; message: string; payload?: Record<string, unknown> } | null;
    /** the page shows "pending" while this is above 0; it counts down by one with every read of the settings */
    pendingReads: number;
    /** the source of the open gate the node reports */
    source: "switch" | "env" | "both";
    /** an API from before the switch: no `switch` object, no `source` */
    old: boolean;
  };
}

export function newWorld(over: Partial<World> = {}): World {
  return {
    twoNodes: true,
    capabilities: { demo: ["timeframe_blocks", "extra_feeds", "order_limits"], mainnet: ["timeframe_blocks", "extra_feeds", "order_limits"] },
    switch: { on: true, blocked: [], refuse: null, pendingReads: 0, source: "switch", old: false },
    demoNode: { available: true, pinned: true, environment: "demo", paper: true },
    mainnet: { running: true, environment: "mainnet", keys: true, gate: true, error: null },
    demoActive: [],
    mainnetActive: [],
    demoHistory: [],
    mainnetHistory: [],
    modeSelected: "demo",
    refuse: null,
    refuseValidate: null,
    mainnetSnapshotDelayMs: 0,
    remembered: { found: false },
    ...over,
  };
}

export interface Seen {
  /** POST bodies by path (the path without /api) */
  posts: { path: string; body: Record<string, unknown> }[];
  /** every request URL that reached a /monitor-mainnet/ address */
  mainnetRequests: string[];
  /** every request URL that reached a /monitor/ address */
  demoRequests: string[];
  /** WebSocket connections opened per node */
  sockets: { demo: number; mainnet: number };
  /** WebSocket connections the page closed per node */
  closed: { demo: number; mainnet: number };
  openSockets: { demo: WebSocketRoute[]; mainnet: WebSocketRoute[] };
  errors: string[];
  /** Patch D63: the query strings of every GET /deployments/remembered-limits */
  remembered: string[];
  /** Patch D70: every PUT (path without /api, body, whether the CSRF header was sent) */
  puts: { path: string; body: Record<string, unknown>; csrf: boolean }[];
}

function demoNodeStatus(w: World) {
  return {
    available: w.demoNode.available,
    age_seconds: 1,
    engine: "multi",
    mode: "DATA + ACCOUNT",
    environment: w.demoNode.environment,
    paper: w.demoNode.paper,
    pinned_environment: w.demoNode.pinned ? "demo" : null,
    capabilities: w.capabilities.demo,
    key_pairs: { demo: true, testnet: false, mainnet: false },
    mainnet_confirm_set: false,
    supervisor: { state: "running", restarts: 0, child_pid: 11 },
    deployment: { state: "loaded" },
  };
}

function mainnetNodeStatus(w: World) {
  const m = w.mainnet;
  if (!m.running) return { available: false, reason: "no status published: the mainnet node is not started" };
  return {
    available: true,
    age_seconds: 1,
    engine: "multi",
    mode: "DATA + ACCOUNT",
    environment: m.environment,
    paper: false,
    capabilities: w.capabilities.mainnet,
    key_pairs: { demo: false, testnet: m.environment === "testnet" && m.keys, mainnet: m.environment === "mainnet" && m.keys },
    mainnet_confirm_set: m.gate,
    ...(w.switch.old ? {} : { mainnet_gate_source: m.gate ? w.switch.source : null }),
    supervisor: { state: "running", restarts: 0, child_pid: 22 },
    deployment: { state: "loaded" },
  };
}

const newestFirst = (rows: Row[]) => [...rows].sort((a, b) => Number(b.created_at) - Number(a.created_at));

export function deploymentsDoc(w: World) {
  const node = demoNodeStatus(w);
  const base = {
    engine: "multi",
    current: w.demoActive[0] ?? null,
    active: w.demoActive,
    node,
    history: w.demoHistory,
    mainnet_confirm_phrase_required: false,
  };
  if (!w.twoNodes) {
    // an API without a second node: its rows carry no `node`
    const strip = (r: Row) => {
      const { node: _n, ...rest } = r;
      void _n;
      return rest;
    };
    return { ...base, current: w.demoActive[0] ? strip(w.demoActive[0]) : null, active: w.demoActive.map(strip), history: w.demoHistory.map(strip) };
  }
  return {
    ...base,
    nodes: {
      demo: { engine: "multi", environment: "demo", current: w.demoActive[0] ?? null, active: w.demoActive, node, history: w.demoHistory, migration_note: null },
      mainnet: {
        configured: true,
        engine: "multi",
        environment: w.mainnet.environment,
        current: w.mainnetActive[0] ?? null,
        active: w.mainnetActive,
        node: mainnetNodeStatus(w),
        history: w.mainnetHistory,
        migration_note: null,
        error: w.mainnet.error,
      },
    },
    active_all: newestFirst([...w.demoActive, ...w.mainnetActive]),
    history_all: newestFirst([...w.demoHistory, ...w.mainnetHistory]),
  };
}

export function settingsDoc(w: World) {
  return {
    ...baseSettings,
    mode: { ...baseSettings.mode, selected: w.modeSelected, running: w.modeSelected, running_paper: w.modeSelected === "demo", ...(w.twoNodes ? { demo_only: true } : {}) },
    mainnet_gate: {
      ...baseSettings.mainnet_gate,
      set: w.mainnet.gate,
      ...(w.switch.old
        ? {}
        : {
            source: w.mainnet.gate ? w.switch.source : null,
            switch: { available: true, on: w.switch.on, error: null, node_running: w.mainnet.running, pending: w.switch.pendingReads > 0, blocked_off_by: w.switch.blocked },
          }),
    },
    keys: {
      testnet: { set: w.mainnet.environment === "testnet" && w.mainnet.keys, last4: "tn01", saved_at: now, source: "store", tested: null },
      mainnet: { set: w.mainnet.environment === "mainnet" && w.mainnet.keys, last4: w.mainnet.keys ? "mn01" : null, saved_at: w.mainnet.keys ? now : null, source: w.mainnet.keys ? "store" : null, tested: null },
    },
  };
}

// ------------------------------------------------------------ the two Monitor backends

export const DEMO_ACCOUNT = "BYBIT-PAPER-001";
export const MAIN_ACCOUNT = "BYBIT-MAINNET-001";
export const DEMO_MID = "100.15";
export const MAIN_MID = "250.75";

export function snapshot(kind: "demo" | "mainnet", w: World) {
  const mainnet = kind === "mainnet";
  const sid = mainnet ? "GraphStrategy-MMMMM" : "GraphStrategy-DDDDD";
  const mid = mainnet ? MAIN_MID : DEMO_MID;
  return {
    type: "snapshot",
    status: { environment: mainnet ? w.mainnet.environment : "demo", paper: !mainnet, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 },
    instruments: { [BTC]: { instrument_id: BTC, quote: { bid: mid, ask: mid, ts: now }, mid, spread: "0.1", spread_bps: 1, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[now, Number(mid)]] } },
    accounts: [{ account_id: mainnet ? MAIN_ACCOUNT : DEMO_ACCOUNT, account_type: "MARGIN", source: "stream", updated: now, balances: [{ currency: "USDT", total: mainnet ? "42.5" : "10000", locked: "0", free: mainnet ? "42.5" : "10000" }] }],
    positions: [{ position_id: mainnet ? "P-MAINNET-1" : "P-DEMO-1", instrument_id: BTC, side: "LONG", quantity: mainnet ? "0.003" : "0.05", avg_px_open: mid, unrealized_pnl: { amount: "1", currency: "USDT", source: "mark" }, strategy_id: sid }],
    orders: [],
    events: [],
    strategies: { [sid]: { name: "EMA inputs", version: 1, deployment_id: mainnet ? MAIN_DEP : DEMO_DEP } },
  };
}

// ----------------------------------------------------------------------------------- setup

export async function setupTwoNodes(page: Page, w: World): Promise<Seen> {
  const seen: Seen = { posts: [], mainnetRequests: [], demoRequests: [], sockets: { demo: 0, mainnet: 0 }, closed: { demo: 0, mainnet: 0 }, openSockets: { demo: [], mainnet: [] }, errors: [], remembered: [], puts: [] };
  page.on("pageerror", (e) => seen.errors.push(e.message));
  page.on("request", (r) => {
    const p = new URL(r.url()).pathname;
    if (p.startsWith("/monitor-mainnet/")) seen.mainnetRequests.push(p);
    else if (p.startsWith("/monitor/")) seen.demoRequests.push(p);
  });
  await mockApi(page);
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    const method = req.method();
    if (method === "GET") {
      if (path === "/settings") {
        const doc = settingsDoc(w);
        // a switch that is turned on or off shows as pending for a few reads, then the node has it
        if (w.switch.pendingReads > 0) w.switch.pendingReads--;
        return ok(route, doc);
      }
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [{ version: 1, graph_sha256: version.graph_sha256, code_sha256: version.code_sha256, compile_ok: true, created_at: now, note: null }] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
      if (path === "/deployments") return ok(route, deploymentsDoc(w));
      if (path === "/deployments/remembered-limits") {
        seen.remembered.push(new URL(req.url()).search);
        return w.remembered === "fail" ? ok(route, { error: "boom" }, 500) : ok(route, w.remembered);
      }
      return route.fallback();
    }
    if (method === "PUT" && path === "/settings/mainnet-trading") {
      const body = (req.postDataJSON() ?? {}) as Record<string, unknown>;
      seen.puts.push({ path, body, csrf: !!req.headers()["x-csrf-token"] });
      const refusal = w.switch.refuse;
      if (refusal) return ok(route, { error: refusal.code, code: refusal.code, message: refusal.message, ...(refusal.payload ?? {}) }, refusal.status);
      if (body.enabled === false && w.switch.blocked.length > 0) {
        return ok(route, { error: "mainnet_trading_deployments_active", message: `Real-money trading cannot be turned off while an order-placing mainnet deployment is active (${w.switch.blocked.map((b) => b.strategy_name).join(", ")}). Stop it first. Nothing was changed.`, deployments: w.switch.blocked }, 409);
      }
      const enabled = body.enabled === true;
      const previous = w.switch.on;
      w.switch.on = enabled;
      w.mainnet.gate = enabled; // the node follows (the e2e does not model the restart)
      return ok(route, { changed: previous !== enabled, enabled, previous, node_restarts: previous !== enabled });
    }
    if (method === "POST" && path === "/deployments/sizing") return ok(route, { sizing_warnings: [], sizing_summary: null });
    if (method === "POST") {
      const body = (req.postDataJSON() ?? {}) as Record<string, unknown>;
      if (path === "/deployments") {
        seen.posts.push({ path, body });
        const refusal = body.validate_only ? w.refuseValidate : w.refuse;
        if (refusal) return ok(route, { error: refusal.code, code: refusal.code, message: refusal.message ?? "", ...(refusal.payload ?? {}) }, refusal.status);
        return ok(route, { validated: true, written: !body.validate_only, orders_enabled: !body.dry_run, note: "ok", confirm_phrase_required: false });
      }
      if (path === "/deployments/stop" || /^\/deployments\/[^/]+\/(stop|kill|resume)$/.test(path)) {
        seen.posts.push({ path, body });
        if (path.endsWith("/kill")) return ok(route, { state: "done", ok: true, errors: [], instances: [] });
        return ok(route, { stopped: true, all: path === "/deployments/stop", count: path === "/deployments/stop" ? 2 : 1, note: "stopped" });
      }
    }
    return route.fallback();
  });

  // the two Monitor backends
  for (const [node, prefix] of [["demo", "monitor"], ["mainnet", "monitor-mainnet"]] as const) {
    await page.route(`**/${prefix}/api/candles**`, (route) => ok(route, { candles: [] }));
    await page.route(`**/${prefix}/api/state`, (route) => ok(route, { positions: snapshot(node, w).positions }));
  }
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => {
    seen.sockets.demo++;
    seen.openSockets.demo.push(ws);
    ws.onClose(() => seen.closed.demo++);
    ws.send(JSON.stringify(snapshot("demo", w)));
  });
  await page.routeWebSocket(/\/monitor-mainnet\/ws$/, (ws) => {
    seen.sockets.mainnet++;
    seen.openSockets.mainnet.push(ws);
    ws.onClose(() => seen.closed.mainnet++);
    const send = () => ws.send(JSON.stringify(snapshot("mainnet", w)));
    if (w.mainnetSnapshotDelayMs > 0) setTimeout(send, w.mainnetSnapshotDelayMs);
    else send();
  });
  return seen;
}

/** Walks the wizard to the Target step with the strategy chosen. */
export async function toTargetStep(page: Page) {
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await page.getByRole("button", { name: "Next →" }).click();
}
