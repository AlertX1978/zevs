// Patch D65: a deployment against a backtest of its period. /api, both Monitors and the dashboards are mocked.
//  - "Compare with backtest" is offered for every order-placing deployment: active cards and the history, both nodes, and the
//    Monitor's list; never for a dry run
//  - the page: state while it prepares and runs, the matched trades with the differing rows marked, the trades only one side
//    has, totals, notes, the lists that were cut say how many are left out, "Run again", the link to the backtest
//  - the measured slippage: the button needs enough fills, stores the numbers, the stored numbers can be cleared
//  - the Backtest page opens a coin with its stored numbers and a visible note; typing over them hides the note and sends them

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";
import { BTC, DEMO_DEP, ETH, MAIN_DEP, newWorld, row, setupTwoNodes } from "../two-nodes.ts";

const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
const DEP = "dddddddd-dddd-4ddd-8ddd-aaaaaaaaaaaa";
const JOB = "77777777-7777-4777-8777-777777777777";

// ---- the lists ---------------------------------------------------------------------------------------------------------

test("every order-placing deployment of both nodes has the action, a dry run has none", async ({ page }) => {
  const w = newWorld({
    demoActive: [row(DEMO_DEP, BTC, "demo"), row("dddddddd-dddd-4ddd-8ddd-bbbbbbbbbbbb", ETH, "demo", { dry_run: true, places_orders: false })],
    mainnetActive: [row(MAIN_DEP, ETH, "mainnet")],
    demoHistory: [row("dddddddd-dddd-4ddd-8ddd-cccccccccccc", BTC, "demo", { state: "stopped", stopped_at: 1_800_000_100 }), row("dddddddd-dddd-4ddd-8ddd-dddddddddd01", ETH, "demo", { state: "stopped", stopped_at: 1_800_000_100, dry_run: true })],
    mainnetHistory: [row("mmmmmmmm-mmmm-4mmm-8mmm-hhhhhhhhhhhh", BTC, "mainnet", { state: "stopped", stopped_at: 1_800_000_100 })],
  });
  await setupTwoNodes(page, w);
  await page.goto("/deploy");
  const demo = page.getByTestId("node-section-demo");
  const main = page.getByTestId("node-section-mainnet");
  await expect(demo.getByTestId("deployment-card")).toHaveCount(2);
  await expect(demo.getByTestId("compare-with-backtest")).toHaveCount(1);
  await expect(demo.getByTestId("compare-with-backtest")).toHaveAttribute("href", `/compare?deployment=${DEMO_DEP}`);
  await expect(main.getByTestId("compare-with-backtest")).toHaveCount(1);
  await expect(main.getByTestId("compare-with-backtest")).toHaveAttribute("href", `/compare?deployment=${MAIN_DEP}`);
  // the history: the order-placing rows of both nodes, not the dry run
  await expect(page.getByTestId("history-compare")).toHaveCount(2);
  await expect(page.getByTestId("history-compare").first()).toContainText("Compare with backtest");
});

test("the Monitor's list of active deployments has it too", async ({ page }) => {
  await setupTwoNodes(page, newWorld({ demoActive: [row(DEMO_DEP, BTC, "demo")] }));
  await page.goto("/live");
  await expect(page.getByTestId("monitor-compare")).toHaveCount(1);
  await expect(page.getByTestId("monitor-compare")).toHaveAttribute("href", `/compare?deployment=${DEMO_DEP}`);
});

// ---- the page ----------------------------------------------------------------------------------------------------------

const kind = (count: number, mean: number | null) => ({ count, mean, median: mean, min: mean, max: mean });
const pair = (n: number, over: Record<string, unknown> = {}) => ({
  side: "LONG",
  entry_time_live: `2026-10-09T09:${String(10 + n).padStart(2, "0")}:02Z`,
  entry_time_backtest: `2026-10-09T09:${String(10 + n).padStart(2, "0")}:00Z`,
  entry_diff_s: 2,
  entry_price_live: 100.02,
  entry_price_backtest: 100,
  entry_diff_bps: 2,
  exit_time_live: `2026-10-09T09:${String(20 + n).padStart(2, "0")}:10Z`,
  exit_time_backtest: `2026-10-09T09:${String(20 + n).padStart(2, "0")}:00Z`,
  exit_diff_s: 10,
  exit_price_live: 98.9,
  exit_price_backtest: 98.95,
  exit_diff_bps: -5,
  exit_kind_live: "stop_loss",
  exit_kind_backtest: "stop_loss",
  exit_reason_live: "stop loss (mark 1 s)",
  exit_reason_backtest: "stop loss (mark 1 s)",
  return_pct_live: -1.1,
  return_pct_backtest: -1.05,
  return_diff_pct: -0.05,
  qty_live: 1,
  qty_backtest: 1,
  sizes_differ: false,
  pnl_live: -1.1,
  pnl_backtest: -1.05,
  ended_differently: false,
  why: [],
  ...over,
});
const only = (n: number, over: Record<string, unknown> = {}) => ({ side: "SHORT", entry_time: `2026-10-09T09:3${n}:00Z`, entry_price: 100, exit_time: `2026-10-09T09:4${n}:00Z`, exit_price: 99, exit_kind: "take_profit", exit_reason: "take profit", return_pct: 1, qty: 1, pnl: 1, ...over });
const totals = (trades: number, net: number) => ({ trades, wins: 1, win_rate: 1 / trades, sum_return_pct: -0.5, net_usdt: net, pnl_missing: 0 });

function report(over: Record<string, unknown> = {}) {
  return {
    tolerance: { entry_s: 30, exit_min: 2, size_pct: 10 },
    counts: { live: 3, backtest: 3, matched: 2, ended_differently: 1, only_live: 1, only_backtest: 1, sizes_differ: 0, pairs_listed: 2, pairs_left_out: 0, only_live_listed: 1, only_live_left_out: 0, only_backtest_listed: 1, only_backtest_left_out: 0 },
    pairs: [pair(0, { ended_differently: true, exit_kind_live: "stop_loss", exit_kind_backtest: "take_profit", why: ["live ended on a stop loss, the backtest on a take profit"] }), pair(1)],
    only_live: [only(1)],
    only_backtest: [only(2, { side: "LONG" })],
    totals: { live: totals(3, -2.5), backtest: totals(3, -1.5) },
    slippage: { kinds: { candle_close: kind(6, 2), stop: kind(6, 7.5), target: kind(0, null) }, min_fills: 5, ready: ["candle_close", "stop"], can_save: true, stored: null, would_store: { candle_close: 2, stop: 7.5, target: 0, counts: { candle_close: 6, stop: 6, target: 0 }, measured_kinds: ["candle_close", "stop"] } },
    notes: ["The node restarted 1 time(s) inside the period: 2026-10-09 09:30 UTC (node restart). A restart starts a new paper session."],
    live: { available: true, message: null, known_from: "2026-10-09T08:50:00Z", sessions: [] },
    backtest_link: `/backtest?id=${JOB}`,
    ...over,
  };
}

interface World {
  state: "none" | "preparing" | "running" | "failed" | "ready";
  message: string;
  eligible: boolean;
  problem: string | null;
  report: Record<string, unknown>;
  stored: Record<string, unknown> | null;
  instruments: string[];
  posts: string[];
  deletes: string[];
}
const newView = (over: Partial<World> = {}): World => ({ state: "none", message: "", eligible: true, problem: null, report: report(), stored: null, instruments: [BTC], posts: [], deletes: [], ...over });

function view(w: World, coin: string) {
  return {
    state: w.state,
    message: w.message,
    eligible: w.eligible,
    problem: w.problem,
    instrument_id: coin,
    instruments: w.instruments,
    deployment: { id: DEP, label: "EMA inputs v1 · BTC", strategy_name: "EMA inputs", strategy_version: 1, node: "demo", state: "stopped", created_at: 1_800_000_000, stopped_at: 1_800_000_900 },
    stored_slippage: w.stored,
    default_slippage: { candle_close: 1, stop: 5, target: 0 },
    min_fills: 5,
    ...(w.state === "none" ? {} : { backtest: { id: JOB, state: "running", phase: "running", progress: 0.4, error: null, slippage_bps: { candle_close: 1, stop: 5, target: 0 }, slippage_source: "default" }, period: { start: "2026-10-09T09:00:00Z", end: "2026-10-09T10:00:00Z", limited_to_days: null, deployment_running: false, starting_balance: 10000, balance_source: "the paper account's starting balance" } }),
    ...(w.state === "ready" ? { report: { ...w.report, slippage: { ...(w.report.slippage as Record<string, unknown>), stored: w.stored } } } : {}),
  };
}

async function mockCompare(page: Page, w: World) {
  await mockApi(page);
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname.replace(/^\/api/, "");
    const coin = url.searchParams.get("instrument_id") ?? w.instruments[0];
    const base = `/deployments/${DEP}/comparison`;
    if (req.method() === "GET" && path === base) return ok(route, view(w, coin));
    if (req.method() === "POST" && path === base) {
      w.posts.push(`start ${coin}`);
      w.state = "preparing";
      w.message = "Downloading the mark price and candle data";
      return ok(route, view(w, coin), 202);
    }
    if (req.method() === "POST" && path === `${base}/slippage`) {
      w.posts.push(`store ${coin}`);
      w.stored = { candle_close: 2, stop: 7.5, target: 0, counts: { candle_close: 6, stop: 6, target: 0 }, matched: 2, measured_at: "2026-10-09T10:00:00Z", measured_kinds: ["candle_close", "stop"] };
      return ok(route, { instrument_id: coin, setting: w.stored });
    }
    if (req.method() === "DELETE" && path.startsWith("/slippage/")) {
      w.deletes.push(path);
      w.stored = null;
      return ok(route, { instrument_id: coin, setting: null, cleared: true });
    }
    return route.fallback();
  });
}

const state = (page: Page) => page.getByTestId("comparison-state");

test("the page runs a comparison: preparing, running, then the report", async ({ page }) => {
  const w = newView();
  await mockCompare(page, w);
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(state(page)).toHaveAttribute("data-state", "none");
  await page.getByTestId("run-comparison").click();
  await expect.poll(() => w.posts).toEqual([`start ${BTC}`]);
  await expect(state(page)).toHaveAttribute("data-state", "preparing");
  await expect(page.getByTestId("comparison-progress")).toContainText("Downloading the mark price and candle data");
  await expect(page.getByTestId("run-comparison")).toBeDisabled();
  w.state = "running";
  w.message = "The backtest is running.";
  await expect(state(page)).toHaveAttribute("data-state", "running", { timeout: 10_000 });
  w.state = "ready";
  await expect(state(page)).toHaveAttribute("data-state", "ready", { timeout: 10_000 });
  await expect(page.getByTestId("run-comparison")).toHaveText("Run again");
  await expect(page.getByTestId("run-comparison")).toBeEnabled();
  await expect(page.getByTestId("comparison-period")).toContainText("Starting balance 10,000 USDT (the paper account's starting balance)");
  await expect(page.getByTestId("comparison-period")).toContainText("Slippage: default numbers");
});

test("the report: matched trades with the differing row marked, the trades only one side has, totals, notes and the link", async ({ page }) => {
  const w = newView({ state: "ready" });
  await mockCompare(page, w);
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(state(page)).toHaveAttribute("data-state", "ready");
  const pairs = page.getByTestId("pairs").locator("tbody tr");
  await expect(pairs).toHaveCount(2);
  await expect(pairs.filter({ hasText: "ended differently" })).toHaveCount(1);
  await expect(pairs.filter({ hasText: "ended differently" })).toContainText("live ended on a stop loss, the backtest on a take profit");
  await expect(pairs.first()).toContainText("LONG");
  await expect(page.getByTestId("only-live").locator("tbody tr")).toHaveCount(1);
  await expect(page.getByTestId("only-backtest").locator("tbody tr")).toHaveCount(1);
  const totalsRows = page.getByTestId("totals").locator("tbody tr");
  await expect(totalsRows.filter({ hasText: "Trades" })).toContainText("3");
  await expect(totalsRows.filter({ hasText: "Net profit" })).toContainText("-2.50");
  await expect(page.getByTestId("notes")).toContainText("The node restarted 1 time(s)");
  await expect(page.getByTestId("match-rule")).toContainText("at most 30 s apart");
  await expect(page.getByTestId("open-backtest")).toHaveAttribute("href", `/backtest?id=${JOB}`);
  await expect(page.getByTestId("pairs-left-out")).toHaveCount(0);
});

test("a list that was cut says how many trades are left out", async ({ page }) => {
  const r = report({ counts: { ...report().counts, matched: 230, pairs_listed: 200, pairs_left_out: 30, only_live: 107, only_live_left_out: 7, only_live_listed: 100 } });
  await mockCompare(page, newView({ state: "ready", report: r }));
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(page.getByTestId("pairs-left-out")).toContainText("30 more matched trades are left out");
  await expect(page.getByTestId("only-live-left-out")).toContainText("7 more trades are left out");
});

test("live trades that cannot be read are said, the backtest totals stay, nothing else is drawn", async ({ page }) => {
  const r = report({ live: { available: false, message: "Live trades cannot be read now: the Demo monitor is not running or cannot be reached. The backtest below is complete; run the comparison again later.", known_from: null, sessions: [] }, totals: { live: null, backtest: totals(3, -1.5) }, pairs: [], only_backtest: [] });
  await mockCompare(page, newView({ state: "ready", report: r }));
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(page.getByTestId("live-unavailable")).toContainText("Live trades cannot be read now");
  await expect(page.getByTestId("pairs")).toHaveCount(0);
  await expect(page.getByTestId("slippage")).toHaveCount(0);
  await expect(page.getByTestId("totals")).toContainText("Backtest");
  await expect(page.getByTestId("open-backtest")).toBeVisible();
});

test("a failed comparison shows its reason and can be run again", async ({ page }) => {
  const w = newView({ state: "failed", message: "Could not download the mark price and candle data this backtest needs from Bybit (timeout). Realistic mode needs the mark price data; Fast mode does not and still works." });
  await mockCompare(page, w);
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(page.getByText("Could not download the mark price and candle data")).toBeVisible();
  await expect(page.getByTestId("run-comparison")).toHaveText("Run again");
  await page.getByTestId("run-comparison").click();
  await expect.poll(() => w.posts.length).toBe(1);
});

test("a deployment that cannot be compared says why and the button is off", async ({ page }) => {
  await mockCompare(page, newView({ eligible: false, problem: "This deployment placed no orders (it is a dry run, log-only or flatten-only), so it has no trades to compare with a backtest." }));
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(page.getByText("placed no orders")).toBeVisible();
  await expect(page.getByTestId("run-comparison")).toBeDisabled();
});

test("a deployment with several coins is compared one coin at a time", async ({ page }) => {
  const w = newView({ instruments: [BTC, ETH] });
  await mockCompare(page, w);
  await page.goto(`/compare?deployment=${DEP}`);
  await page.getByLabel("Coin").selectOption(ETH);
  await expect(page).toHaveURL(new RegExp(`coin=${ETH.replace(".", "\\.")}`));
  await page.getByTestId("run-comparison").click();
  await expect.poll(() => w.posts).toEqual([`start ${ETH}`]);
});

test("a page address that is not a deployment id is not sent to the API", async ({ page }) => {
  const seen: string[] = [];
  await mockApi(page);
  await page.route("**/api/deployments/**", (route) => {
    seen.push(route.request().url());
    return route.fallback();
  });
  await page.goto("/compare?deployment=../../settings");
  await expect(page.getByText("Open this page from a deployment")).toBeVisible();
  expect(seen).toEqual([]);
});

// ---- the measured slippage ---------------------------------------------------------------------------------------------

test("the measured slippage: counts and range per kind, the button stores the numbers, Clear takes them away", async ({ page }) => {
  const w = newView({ state: "ready" });
  await mockCompare(page, w);
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(page.getByTestId("slip-candle_close")).toContainText("6");
  await expect(page.getByTestId("slip-candle_close")).toContainText("+2.0 bp");
  await expect(page.getByTestId("slip-target")).toContainText("0");
  await expect(page.getByTestId("slippage-hint")).toContainText("Stores entries 2 bp, stop exits 7.5 bp, target exits 0 bp");
  const store = page.getByTestId("store-slippage");
  await expect(store).toHaveText("Use these for Realistic backtests of BTCUSDT");
  await expect(store).toBeEnabled();
  await store.click();
  await expect.poll(() => w.posts).toEqual([`store ${BTC}`]);
  await expect(page.getByTestId("stored-slippage")).toContainText("Stored for BTCUSDT: entries 2 bp, stop exits 7.5 bp, target exits 0 bp");
  await page.getByTestId("clear-slippage").click();
  await expect.poll(() => w.deletes).toEqual([`/slippage/${BTC}`]);
  await expect(page.getByTestId("stored-slippage")).toHaveCount(0);
});

test("exits left out of the measurement are named under the table", async ({ page }) => {
  const stop = { ...kind(6, 7.5), left_out: { trailing: 3, mixed: 1, no_level: 0 } };
  const slip = { ...(report().slippage as Record<string, unknown>), kinds: { candle_close: kind(6, 2), stop, target: kind(0, null) } };
  await mockCompare(page, newView({ state: "ready", report: report({ slippage: slip }) }));
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(page.getByTestId("left-out-stop")).toContainText("3 trailing stops, 1 exit closed in orders of different kinds not measured");
  await expect(page.getByTestId("left-out-target")).toHaveCount(0);
});

test("exits whose live kind was taken from the backtest are counted and said", async ({ page }) => {
  const stop = { ...kind(7, 6.2), assumed: 7, left_out: { trailing: 0, mixed: 0, no_level: 0, no_live_reason: 2 } };
  const target = { ...kind(9, -1.5), assumed: 9 };
  const slip = { ...(report().slippage as Record<string, unknown>), kinds: { candle_close: kind(6, 2), stop, target }, ready: ["candle_close", "stop", "target"] };
  const note = "16 exit(s) had no recorded reason on the live side; their kind was taken from the backtest exit at the same time (at most 60 seconds apart).";
  const pairs = [pair(0, { exit_kind_live: "unknown", exit_kind_live_assumed: true })];
  await mockCompare(page, newView({ state: "ready", report: report({ slippage: slip, pairs, notes: [note] }) }));
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(page.getByTestId("assumed-stop")).toHaveText("(7 assumed)");
  await expect(page.getByTestId("assumed-target")).toHaveText("(9 assumed)");
  await expect(page.getByTestId("assumed-candle_close")).toHaveCount(0);
  await expect(page.getByTestId("slip-stop")).toContainText("7 (7 assumed)");
  await expect(page.getByTestId("left-out-stop")).toContainText("2 exits with no recorded live reason");
  await expect(page.getByTestId("kind-assumed")).toHaveText("(taken from the backtest)");
  await expect(page.getByTestId("notes")).toContainText("their kind was taken from the backtest exit at the same time");
});

test("exits left out for their price are named under the table", async ({ page }) => {
  const stop = { ...kind(7, 6.2), assumed: 7, left_out: { trailing: 0, mixed: 0, no_level: 0, no_live_reason: 0, assumed_too_far: 2 } };
  const slip = { ...(report().slippage as Record<string, unknown>), kinds: { candle_close: kind(6, 2), stop, target: kind(0, null) } };
  const note = "2 exit(s) had no recorded reason on the live side and filled more than 25 basis points from the price the backtest priced its exit from; their kind was not taken from the backtest and they are not in the measured slippage.";
  await mockCompare(page, newView({ state: "ready", report: report({ slippage: slip, notes: [note] }) }));
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(page.getByTestId("left-out-stop")).toContainText("2 exits with no recorded live reason and a price more than 25 basis points from the backtest's price not measured");
  await expect(page.getByTestId("left-out-target")).toHaveCount(0);
  await expect(page.getByTestId("notes")).toContainText("filled more than 25 basis points");
});

test("with too few fills the button is off and says why", async ({ page }) => {
  const slip = { kinds: { candle_close: kind(4, 2), stop: kind(3, 7), target: kind(0, null) }, min_fills: 5, ready: [], can_save: false, stored: null, would_store: null };
  await mockCompare(page, newView({ state: "ready", report: report({ slippage: slip }) }));
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(page.getByTestId("store-slippage")).toBeDisabled();
  await expect(page.getByTestId("slippage-hint")).toContainText("at least 5 matched fills");
});

// ---- the Backtest page -------------------------------------------------------------------------------------------------

const strategy = { id: STRATEGY_ID, name: "mark test", created_at: 1_800_000_000, updated_at: 1_800_000_000, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: true };
const version = {
  strategy_id: STRATEGY_ID,
  version: 1,
  graph: { schema_version: 1, name: "mark test", nodes: [], edges: [] },
  graph_sha256: "b".repeat(64),
  code_sha256: "a".repeat(64),
  compiler_version: 30,
  compile_ok: true,
  errors: [],
  warnings: [],
  info: { instrument_id: BTC, interval: "1-MINUTE", warmup_bars: 10, places_orders: true, order_action_nodes: ["market_buy"], second_bars: false, live_warmup_seconds: null, timeframes: [] },
  created_at: 1_800_000_000,
  note: null,
};
const bar = (instrument: string, priceType: "LAST" | "MARK") => ({
  bar_type: `${instrument}-1-MINUTE-${priceType}-EXTERNAL`,
  instrument_id: instrument,
  interval: "1-MINUTE",
  price_type: priceType,
  aggregation_source: "EXTERNAL",
  start: "2026-10-01T00:00:00Z",
  end: "2026-11-04T00:00:00Z",
  segments: [{ start: "2026-10-01T00:00:00Z", end: "2026-11-04T00:00:00Z" }],
  rows: 48000,
});

async function backtestPage(page: Page, setting: Record<string, unknown> | null) {
  const runs: Record<string, unknown>[] = [];
  const asked: string[] = [];
  await mockApi(page);
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    const method = req.method();
    if (method === "GET" && path === "/data/catalog") {
      return ok(route, { instruments: [BTC, ETH].map((i) => ({ instrument_id: i, type: "CryptoPerpetual", price_precision: 2, size_precision: 3, base_currency: i.slice(0, 3), quote_currency: "USDT" })), bar_types: [bar(BTC, "LAST"), bar(BTC, "MARK"), bar(ETH, "LAST")] });
    }
    if (method === "GET" && path.startsWith("/slippage/")) {
      asked.push(path);
      return ok(route, { instrument_id: path.slice("/slippage/".length), setting: path.endsWith(BTC) ? setting : null, defaults: { candle_close: 1, stop: 5, target: 0 } });
    }
    if (method === "GET" && path === "/strategies") return ok(route, { strategies: [strategy] });
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [{ version: 1, graph_sha256: "b".repeat(64), code_sha256: "a".repeat(64), compile_ok: true, created_at: 1_800_000_000, note: null }] });
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    if (method === "GET" && path === "/backtests") return ok(route, { backtests: [] });
    if (method === "POST" && path === "/coverage/check") return ok(route, { purpose: "backtest", instrument_id: "", applicable: true, native_warmup: false, series: [], missing_total_bars: 0, missing_series: 0, estimated_requests: 0, auto_download: false, auto_download_max_klines: 2000, complete: true });
    if (method === "POST" && path === "/backtests/preflight") return ok(route, { warnings: [], checked: true });
    if (method === "POST" && path === "/backtests") {
      runs.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { id: JOB, name: "x", state: "queued", phase: "queued", progress: 0, params: {}, created_at: 1_800_000_000, finished_at: null, error: null, summary: null, source: "compiled", strategy_id: STRATEGY_ID, strategy_version: 1, code_sha256: null, mode: "realistic", slippage_bps: null }, 202);
    }
    return route.fallback();
  });
  await page.goto("/backtest");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.locator("select.select").nth(1)).toHaveValue("1");
  return { runs, asked };
}

const field = (page: Page, name: string) => page.getByRole("textbox", { name, exact: true });
const SETTING = { candle_close: 2.5, stop: 8, target: 0.5, matched: 12, counts: { candle_close: 12, stop: 7, target: 5 }, measured_at: "2026-10-01T10:00:00Z", deployment_id: DEP };

test("a coin with measured slippage opens with its numbers and a visible note; the numbers shown are the ones sent (the API says measured when they are the stored ones)", async ({ page }) => {
  const seen = await backtestPage(page, SETTING);
  await expect(field(page, "Orders at candle close")).toHaveValue("2.5");
  await expect(field(page, "Stop exits")).toHaveValue("8");
  await expect(field(page, "Target exits")).toHaveValue("0.5");
  await expect(page.getByTestId("measured-note")).toHaveText("Measured from 12 live trades on 2026-10-01");
  expect(seen.asked).toContain(`/slippage/${BTC}`);
  await page.getByRole("button", { name: /Run backtest/ }).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.runs[0]).toMatchObject({ mode: "realistic", slippage_bps: { candle_close: 2.5, stop: 8, target: 0.5 } });
});

test("typing over the measured numbers hides the note and sends what was typed", async ({ page }) => {
  const seen = await backtestPage(page, SETTING);
  await expect(page.getByTestId("measured-note")).toBeVisible();
  await field(page, "Stop exits").fill("9");
  await expect(page.getByTestId("measured-note")).toHaveCount(0);
  await page.getByRole("button", { name: /Run backtest/ }).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.runs[0]).toMatchObject({ mode: "realistic", slippage_bps: { candle_close: 2.5, stop: 9, target: 0.5 } });
});

test("a coin without a stored setting keeps the defaults and shows no note", async ({ page }) => {
  const seen = await backtestPage(page, null);
  await expect(field(page, "Stop exits")).toHaveValue("5");
  await expect(page.getByTestId("measured-note")).toHaveCount(0);
  await page.getByRole("button", { name: /Run backtest/ }).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.runs[0]).toMatchObject({ slippage_bps: { candle_close: 1, stop: 5, target: 0 } });
});

test("Fast mode shows none of it and sends no slippage", async ({ page }) => {
  const seen = await backtestPage(page, SETTING);
  await page.getByRole("group", { name: "Backtest mode" }).getByRole("button", { name: "Fast" }).click();
  await expect(page.getByTestId("measured-note")).toHaveCount(0);
  await page.getByRole("button", { name: /Run backtest/ }).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.runs[0].mode).toBe("fast");
  expect(seen.runs[0]).not.toHaveProperty("slippage_bps");
});

// ---- Patch D66: the comparison says whether funding was counted ------------------------------------------------------

test("D66: the report says whether funding was counted in the backtest", async ({ page }) => {
  const counted = { asked: true, counted: true, total: -12.5, note: "Funding was counted in the backtest (-12.50 USDT in all). The live trades of the Mainnet node pay it too." };
  const w = newView({ state: "ready", report: report({ funding: counted }) });
  await mockCompare(page, w);
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(state(page)).toHaveAttribute("data-state", "ready");
  await expect(page.getByTestId("funding-counted")).toContainText("Funding was counted in the backtest (-12.50 USDT in all)");
});

test("D66: a demo comparison says the paper account has no funding, and asked-but-not-applied is said too", async ({ page }) => {
  const demo = { asked: false, counted: false, total: null, note: "Funding was not counted in the backtest: the Demo node trades on a paper account, which has no funding." };
  await mockCompare(page, newView({ state: "ready", report: report({ funding: demo }) }));
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(page.getByTestId("funding-counted")).toContainText("paper account");
  const missed = { asked: true, counted: false, total: null, note: "Funding was asked for but the backtest did not count it (see its warnings), so its profit does not include funding." };
  await mockCompare(page, newView({ state: "ready", report: report({ funding: missed }) }));
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(page.getByTestId("funding-counted")).toContainText("did not count it");
});

test("D66: a report from an API without the funding field shows no such line", async ({ page }) => {
  await mockCompare(page, newView({ state: "ready" }));
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(state(page)).toHaveAttribute("data-state", "ready");
  await expect(page.getByTestId("funding-counted")).toHaveCount(0);
});

test("funding: the report's note that the totals are before funding on both sides is shown", async ({ page }) => {
  const note = "Funding was counted in the backtest (-12.50 USDT in all). The live trades of the Mainnet node pay it too. The totals above are before funding on both sides (each trade's profit, without the funding line).";
  await mockCompare(page, newView({ state: "ready", report: report({ funding: { asked: true, counted: true, total: -12.5, note } }) }));
  await page.goto(`/compare?deployment=${DEP}`);
  await expect(page.getByTestId("funding-counted")).toContainText("before funding on both sides");
  await expect(page.getByText("Net profit is after fees and before funding on both sides.")).toBeVisible();
});
