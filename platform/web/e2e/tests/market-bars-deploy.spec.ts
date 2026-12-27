// Patch D45c: a strategy with Market bars blocks (other coins) in the Deploy wizard, the running deployment card and the Monitor.
// /api is mocked.
//  - the wizard names the other coins, says they cannot be traded by the same deployment, and warns when the traded coin is one;
//  - node_needs_restart for `extra_feeds` is the same block as D44's (with a fallback text that names the other coins);
//  - 422 feed_coin_is_traded and 422 feed_instrument_unavailable are readable errors on the Review step;
//  - the running card shows the other coins, the feed status of each instance and the feed alert; the Monitor lists the coins and the alert.

import { readFileSync } from "node:fs";
import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const SOL = "SOLUSDT-LINEAR.BYBIT";
const BTC = "BTCUSDT-LINEAR.BYBIT";
const A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const nodesFixture = JSON.parse(readFileSync(new URL("../fixtures/nodes.json", import.meta.url), "utf8")) as Record<string, unknown>;
const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const strategy = { id: STRATEGY_ID, name: "sol + btc", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: SOL, interval: "1-MINUTE", places_orders: true, other_coins: [BTC] };
const feedRow = {
  index: 1,
  node_id: "btc",
  instrument_id: BTC,
  product: "LINEAR",
  base_interval: "1-MINUTE",
  base_ns: 60_000_000_000,
  bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`,
  timeframes: [
    { slot: 1, clock: 11, port: "bar", interval: "1-MINUTE", bars_per_bar: 1, used: true },
    { slot: 2, clock: 12, port: "bar_2", interval: "1-HOUR", bars_per_bar: 60, used: true },
  ],
  span_ns: 0,
  history_bars: 25,
};
const version = {
  strategy_id: STRATEGY_ID,
  version: 1,
  graph: { schema_version: 1, name: "sol + btc", nodes: [], edges: [] },
  graph_sha256: "b".repeat(64),
  code_sha256: "a".repeat(64),
  compiler_version: 32,
  compile_ok: true,
  errors: [],
  warnings: [],
  info: { instrument_id: SOL, interval: "1-MINUTE", warmup_bars: 130, places_orders: true, order_action_nodes: ["market_buy"], needs_node: ["extra_feeds"], feeds: [feedRow] },
  created_at: now,
  note: null,
};
const versionRows = { versions: [{ version: 1, graph_sha256: "b".repeat(64), code_sha256: "a".repeat(64), compile_ok: true, created_at: now, note: null }] };

// ---------------------------------------------------------------------------------- the wizard

type Reply = { status: number; body: unknown };

async function toStep(page: Page, reply: (validateOnly: boolean) => Reply | null, step: 1 | 2 | 4, opts: { mode?: string; history?: number; limits?: Record<string, number> } = {}): Promise<string[]> {
  await mockApi(page);
  const posts: string[] = [];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      const mode = opts.mode ?? "demo";
      if (path === "/nodes" && opts.limits) return ok(route, { ...nodesFixture, limits: opts.limits });
      if (path === "/settings") return ok(route, { ...baseSettings, mode: { ...baseSettings.mode, selected: mode, running: mode, running_paper: mode === "demo" } });
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, versionRows);
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, opts.history ? { ...version, info: { ...version.info, feeds: [{ ...feedRow, history_bars: opts.history }] } } : version);
    }
    if (req.method() === "POST" && path === "/deployments/sizing") return ok(route, { sizing_warnings: [], sizing_summary: null });
    if (req.method() === "POST" && path === "/deployments") {
      const body = req.postDataJSON() as Record<string, unknown>;
      posts.push(body.validate_only ? "validate" : "deploy");
      const r = reply(body.validate_only === true);
      return r ? ok(route, r.body, r.status) : ok(route, { validated: true, written: !body.validate_only, orders_enabled: !body.dry_run, note: "ok" });
    }
    return route.fallback();
  });
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.getByText("places orders")).toBeVisible();
  if (step === 1) return posts;
  await page.getByRole("button", { name: "Next →" }).click();
  if (step === 2) return posts;
  await page.locator("label.check", { hasText: "orders disabled" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByPlaceholder("e.g. 500").fill("500");
  await page.getByPlaceholder("e.g. 0.02").fill("0.02");
  await page.getByRole("button", { name: "Review →" }).click();
  return posts;
}

test("step 1 names the other coins of the strategy and the node feature they need", async ({ page }) => {
  await toStep(page, () => null, 1);
  const feeds = page.getByTestId("wizard-feeds");
  await expect(feeds).toContainText("BTC (1-MINUTE, 1-HOUR)");
  await expect(feeds).toContainText("read only, never traded");
  await expect(page.getByTestId("wizard-feeds-need")).toContainText("node feature extra_feeds");
});

test("the coin picker says the other coins cannot be traded, and warns when the traded coin is one of them", async ({ page }) => {
  await toStep(page, () => null, 2);
  await expect(page.getByTestId("traded-coin-note")).toHaveText("This strategy reads BTC as other coin: a deployment cannot trade it (the same coin cannot be traded and read by one strategy).");
  await expect(page.getByTestId("traded-is-other-coin")).toHaveCount(0);
  await page.locator("input[list='dep-instruments']").fill(BTC);
  await expect(page.getByTestId("traded-is-other-coin")).toContainText("BTCUSDT-LINEAR.BYBIT is one of this strategy's other coins");
  await page.locator("input[list='dep-instruments']").fill(SOL);
  await expect(page.getByTestId("traded-is-other-coin")).toHaveCount(0);
});

test("the Review step lists the other coins as read only", async ({ page }) => {
  await toStep(page, () => null, 4);
  await expect(page.getByTestId("review-feeds")).toContainText("BTC (1-MINUTE, 1-HOUR)");
  await expect(page.getByTestId("review-feeds")).toContainText("(read only)");
});

const RESTART = "this strategy reads the bars of other coins (BTCUSDT), which the running node does not support yet: restart the node before deploying it. Nothing was deployed; the node and the strategies running on it are untouched.";

async function expectRestartBlock(page: Page, message: string | RegExp) {
  const block = page.getByTestId("node-needs-restart");
  await expect(block).toBeVisible();
  await expect(block).toContainText("The running node has to be restarted before this strategy can be deployed");
  await expect(page.getByTestId("node-needs-restart-message")).toContainText(message);
  await expect(block).toContainText("That is your decision");
  await expect(block).toContainText("A paper-mode restart clears the sandbox position and the Monitor history");
  await expect(block).toContainText("Nothing was deployed");
}

test("node_needs_restart for extra_feeds is the D44 block with the API's message that names the other coins", async ({ page }) => {
  const posts = await toStep(page, () => ({ status: 409, body: { error: "node_needs_restart", message: RESTART, needs: ["extra_feeds"] } }), 4);
  await page.getByRole("button", { name: /Validate \(deploys nothing\)/ }).click();
  await expect.poll(() => posts).toEqual(["validate"]);
  await expectRestartBlock(page, RESTART);
  await expect(page.getByText("Validated", { exact: false })).toHaveCount(0);
});

test("node_needs_restart without a message falls back to a text that names the other coins; Deploy closes the dialog", async ({ page }) => {
  const posts = await toStep(page, () => ({ status: 409, body: { error: "node_needs_restart", message: "", needs: ["extra_feeds"] } }), 4);
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: /^Deploy( and enable orders)?$/ }).click();
  await expect.poll(() => posts).toEqual(["deploy"]);
  await expect(page.getByRole("button", { name: /^Deploy( and enable orders)?$/ })).toHaveCount(0);
  await expectRestartBlock(page, "reads other coins (Market bars blocks)");
});

// the real wording of platform/api/deployments.py (_check_feeds)
const TRADED = "BTCUSDT-LINEAR.BYBIT is one of this strategy's other coins (a Market bars block reads it), so it cannot also be a coin this deployment trades: pick another coin to trade, or change the strategy's Market bars blocks. Nothing was deployed.";
const UNAVAILABLE_BTC = "BTCUSDT-LINEAR.BYBIT is not in the instrument registry: sync the registry (Data page) or pick a listed coin";
const UNAVAILABLE = `this strategy reads other coins that cannot be used: ${UNAVAILABLE_BTC}; ETHUSDT-LINEAR.BYBIT must be the same product type (LINEAR) as the traded coin. Nothing was deployed.`;
const MODE_REFUSAL = "only Demo (paper) and Mainnet can run a strategy with other coins (Market bars blocks): the node prepares their history from Bybit's mainnet market data, which Testnet's prices are not (the active mode is TESTNET). Switch the mode in Settings, or deploy a strategy without Market bars blocks. Nothing was deployed.";
const TOO_LONG = "the live node prepares at most 10,000 bars of history per other coin before a start, and BTCUSDT-LINEAR.BYBIT needs 12,002 1-MINUTE bars: this strategy can be backtested but not deployed. Use shorter lookbacks or longer timeframes on that Market bars block. Nothing was deployed.";

test("422 feed_coin_is_traded is an error on the Review step with the API's message once; nothing is deployed", async ({ page }) => {
  const posts = await toStep(page, () => ({ status: 422, body: { error: "feed_coin_is_traded", message: TRADED, instrument_ids: [BTC], feed_instrument_ids: [BTC] } }), 4);
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: /^Deploy( and enable orders)?$/ }).click();
  await expect.poll(() => posts).toEqual(["deploy"]);
  await expect(page.getByRole("button", { name: /^Deploy( and enable orders)?$/ })).toHaveCount(0);
  const alert = page.locator(".alert.bad", { hasText: "feed_coin_is_traded" });
  await expect(alert).toContainText(TRADED);
  expect(((await alert.innerText()).match(/Nothing was deployed/g) ?? []).length).toBe(1);
  await expect(page.getByTestId("node-needs-restart")).toHaveCount(0);
});

test("422 feed_instrument_unavailable shows the API's message with each coin's problem", async ({ page }) => {
  const posts = await toStep(
    page,
    () => ({
      status: 422,
      body: {
        error: "feed_instrument_unavailable",
        message: UNAVAILABLE,
        problems: [
          { code: "instrument_not_in_registry", instrument_id: BTC, message: UNAVAILABLE_BTC },
          { code: "feed_product_mismatch", instrument_id: "ETHUSDT-LINEAR.BYBIT", message: "ETHUSDT-LINEAR.BYBIT must be the same product type (LINEAR) as the traded coin" },
        ],
      },
    }),
    4,
  );
  await page.getByRole("button", { name: /Validate \(deploys nothing\)/ }).click();
  await expect.poll(() => posts).toEqual(["validate"]);
  const alert = page.locator(".alert.bad", { hasText: "feed_instrument_unavailable" });
  await expect(alert).toContainText(UNAVAILABLE_BTC);
  await expect(alert).toContainText("must be the same product type (LINEAR)");
  expect(((await alert.innerText()).match(/Nothing was deployed/g) ?? []).length).toBe(1);
});

test("422 feeds_need_market_data and 422 feed_history_too_long are shown as the API words them", async ({ page }) => {
  let reply: Reply = { status: 422, body: { error: "feeds_need_market_data", message: MODE_REFUSAL, environment: "testnet" } };
  const posts = await toStep(page, () => reply, 4);
  await page.getByRole("button", { name: /Validate \(deploys nothing\)/ }).click();
  await expect.poll(() => posts).toEqual(["validate"]);
  const mode = page.locator(".alert.bad", { hasText: "feeds_need_market_data" });
  await expect(mode).toContainText(MODE_REFUSAL);
  reply = { status: 422, body: { error: "feed_history_too_long", message: TOO_LONG, limit: 10000, coins: [{ node_id: "btc", instrument_id: BTC, base_interval: "1-MINUTE", history_bars: 12002, limit: 10000 }] } };
  await page.getByRole("button", { name: /Validate \(deploys nothing\)/ }).click();
  await expect.poll(() => posts.length).toBe(2);
  const long = page.locator(".alert.bad", { hasText: "feed_history_too_long" });
  await expect(long).toContainText(TOO_LONG);
});

test("before the user tries: the testnet note and the history note are shown on the coin step", async ({ page }) => {
  await toStep(page, () => null, 2, { mode: "testnet", history: 12_000 });
  await expect(page.getByTestId("feeds-mode-note")).toContainText("Only Demo (paper) and Mainnet");
  await expect(page.getByTestId("feeds-mode-note")).toContainText("TESTNET");
  const note = page.getByTestId("feeds-history-note");
  await expect(note).toContainText("at most 10,000 bars of history per other coin");
  await expect(note).toContainText("BTCUSDT needs 12,002 1-MINUTE bars");
  await expect(note).toContainText("backtested but not deployed");
});

test("no note on Demo (paper) with a deployable history", async ({ page }) => {
  await toStep(page, () => null, 2);
  await expect(page.getByTestId("feeds-mode-note")).toHaveCount(0);
  await expect(page.getByTestId("feeds-history-note")).toHaveCount(0);
});

// ---------------------------------------------------------------------------------- running deployment and Monitor

const feedStatus = (over: Record<string, unknown> = {}) => ({
  state: "ok",
  alert: null,
  coins: [{ feed: 1, instrument_id: BTC, behind_bars: 0, late: 0 }],
  deferred: 3,
  timeouts: 0,
  ignored: 0,
  held: 0,
  held_dropped: 0,
  waiting_for_history: false,
  history: {},
  ...over,
});

function deployment(over: Record<string, unknown> = {}, feeds: unknown = feedStatus()) {
  return {
    id: A, strategy_id: STRATEGY_ID, strategy_version: 1, strategy_name: "sol + btc", code_sha256: "a".repeat(64),
    environment: "demo", instrument_id: SOL, instruments: [SOL], instrument_count: 1,
    risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
    dry_run: false, flatten_only: false, sizing_leverage: 1, inputs: {}, label: "sol + btc v1 · SOLUSDT", places_orders: true, state: "active", created_at: now, stopped_at: null, stop_reason: null,
    slot: "AAAAA", nautilus_strategy_id: "GraphStrategy-AAAAA",
    paused_restart: false, node_state: "loaded", node_error: null, deployment_state: "running",
    feeds: [{ node_id: "btc", instrument_id: BTC, intervals: ["1-MINUTE", "1-HOUR"] }],
    instances: [{ instrument_id: SOL, slot: "AAAAA", nautilus_strategy_id: "GraphStrategy-AAAAA", state: "loaded", error: null, feeds }],
    alerts: [],
    ...over,
  };
}

async function runningSetup(page: Page, dep: Record<string, unknown>, engine: "single" | "multi" = "single") {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await mockApi(page);
  const settings = { ...baseSettings, mode: { ...baseSettings.mode, selected: "demo", running: "demo", running_paper: true } };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/settings") return ok(route, settings);
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === "/deployments") {
        return ok(route, {
          engine, current: dep, active: [dep],
          node: { available: true, age_seconds: 1, engine, mode: "DATA + ACCOUNT", environment: "demo", key_pairs: { demo: true, mainnet: true }, supervisor: { state: "running", restarts: 0 }, deployment: { state: "loaded" } },
          history: [], mainnet_confirm_phrase_required: true,
        });
      }
    }
    return route.fallback();
  });
  await page.route("**/monitor/api/candles**", (route) => ok(route, { candles: [] }));
  await page.route("**/monitor/api/state", (route) => ok(route, { positions: [] }));
  await page.route("**/monitor/api/equity", (route) => ok(route, { generation: 1, currency: "USDT", points: 0, equity: null, peak: null, drawdown_pct: null, max_drawdown_pct: null, thinned: false, unpriced_positions: 0, series: [], paper: true }));
  await page.route("**/monitor/api/paper-sessions**", (route) => ok(route, { sessions: [], max_sessions: 30 }));
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => {
    ws.send(JSON.stringify({
      type: "snapshot",
      status: { environment: "demo", paper: true, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 },
      instruments: {},
      accounts: [{ account_id: "BYBIT-PAPER-001", account_type: "MARGIN", source: "stream", updated: now, balances: [{ currency: "USDT", total: "10000", locked: "0", free: "10000" }] }],
      positions: [], orders: [], events: [], strategies: {},
    }));
  });
  return errors;
}

test("the running card shows the other coins and the feed status of its instance", async ({ page }) => {
  const errors = await runningSetup(page, deployment());
  await page.goto("/deploy");
  await expect(page.getByTestId("current-feeds")).toContainText("BTC (1-MINUTE, 1-HOUR)");
  await expect(page.getByTestId("current-feeds")).toContainText("(read only)");
  const row = page.getByTestId("current-feed-instance");
  await expect(row).toHaveAttribute("data-state", "ok");
  await expect(row).toContainText("BTC 0 bars behind · deferred 3 · timeouts 0");
  await expect(page.getByTestId("isolation-alert")).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("a coin that has not delivered a bar yet reads \"no bar yet\", not \"0 bars behind\"", async ({ page }) => {
  const errors = await runningSetup(page, deployment({}, feedStatus({ coins: [{ feed: 1, instrument_id: BTC, behind_bars: null, last_bar_ns: null, late: 0 }] })));
  await page.goto("/deploy");
  const row = page.getByTestId("current-feed-instance");
  await expect(row).toContainText("BTC no bar yet");
  await expect(row).not.toContainText("0 bars behind");
  expect(errors).toEqual([]);
});

test("a stale other-coin stream is an alert on the Deploy page and on the Monitor, on the single engine too", async ({ page }) => {
  const text = "BTCUSDT bars have stopped: the last one closed 4 minutes ago, so this strategy decides on old BTC values";
  const dep = deployment({ alerts: [{ kind: "feed", instrument_id: SOL, text }] }, feedStatus({ state: "stale", alert: text, coins: [{ feed: 1, instrument_id: BTC, behind_bars: 4, late: 2 }] }));
  const errors = await runningSetup(page, dep);
  await page.goto("/deploy");
  const alert = page.getByTestId("isolation-alert");
  await expect(alert).toHaveAttribute("data-kind", "feed");
  await expect(alert).toContainText("Other coin:");
  await expect(alert).toContainText(text);
  const row = page.getByTestId("current-feed-instance");
  await expect(row).toHaveAttribute("data-state", "stale");
  await expect(row).toContainText("BTC 4 bars behind, 2 late");
  await page.goto("/live");
  await expect(page.getByTestId("monitor-isolation-alert")).toContainText(text);
  await expect(page.getByTestId("monitor-feeds")).toHaveText("+ BTC (1-MINUTE, 1-HOUR)");
  expect(errors).toEqual([]);
});

test("an older API without feeds shows no other coins and no error", async ({ page }) => {
  const dep = deployment({ feeds: undefined }, null);
  const errors = await runningSetup(page, { ...dep, instruments: [SOL], instances: [{ instrument_id: SOL, slot: "AAAAA", nautilus_strategy_id: "GraphStrategy-AAAAA", state: "loaded", error: null }] });
  await page.goto("/deploy");
  await expect(page.getByTestId("deployment-card")).toHaveCount(1);
  await expect(page.getByTestId("current-feeds")).toHaveCount(0);
  await expect(page.getByTestId("current-feed-status")).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("an instance whose feeds object lacks fields still renders", async ({ page }) => {
  const errors = await runningSetup(page, deployment({}, { state: "stale" }));
  await page.goto("/deploy");
  const row = page.getByTestId("current-feed-instance");
  await expect(row).toHaveAttribute("data-state", "stale");
  await expect(row).not.toContainText(/NaN|undefined/);
  expect(errors).toEqual([]);
});

// Patch D45d, N7: the live history limit of the note is the API's (`GET /api/nodes` `limits`); 10,000 is only the fallback
test("the history note uses the live limit the API sends", async ({ page }) => {
  await toStep(page, () => null, 2, { history: 6_000, limits: { max_market_bars: 3, live_feed_history_limit: 5_000 } });
  const note = page.getByTestId("feeds-history-note");
  await expect(note).toContainText("at most 5,000 bars of history per other coin");
  await expect(note).toContainText("BTCUSDT needs 6,002 1-MINUTE bars");
});

test("a larger live limit from the API removes the note", async ({ page }) => {
  await toStep(page, () => null, 2, { history: 12_000, limits: { max_market_bars: 3, live_feed_history_limit: 20_000 } });
  await expect(page.getByTestId("feeds-history-note")).toHaveCount(0);
});

// Patch D45d, B1: a hole in an other coin's history at the start is visible (Deploy card and Monitor), with the coin and the top-up's note
const GAP_NOTE = "nothing could be fetched; the exchange did not answer within the budget (timed out)";
const gapStatus = () => feedStatus({ history: { gap_bars: { 1: 2 }, start_top_up: { note: GAP_NOTE, ms: 1000, waited_ms: 0, requests: 1 } } });

test("a hole in the history of an other coin is shown on the running card with the coin and the top-up note", async ({ page }) => {
  const errors = await runningSetup(page, deployment({}, gapStatus()));
  await page.goto("/deploy");
  const gap = page.getByTestId("current-feed-gap");
  await expect(gap).toContainText("BTC is missing 2 bars of its history");
  await expect(gap).toContainText(GAP_NOTE);
  expect(errors).toEqual([]);
});

test("the Monitor shows the same hole next to the deployment", async ({ page }) => {
  const errors = await runningSetup(page, deployment({}, gapStatus()));
  await page.goto("/live");
  await expect(page.getByTestId("monitor-feed-gap")).toContainText("BTC is missing 2 bars of its history");
  expect(errors).toEqual([]);
});

test("no hole, no line: gap_bars of 0 shows nothing", async ({ page }) => {
  const errors = await runningSetup(page, deployment({}, feedStatus({ history: { gap_bars: { 1: 0 }, start_top_up: { note: "nothing to add" } } })));
  await page.goto("/deploy");
  await expect(page.getByTestId("current-feed-instance")).toBeVisible();
  await expect(page.getByTestId("current-feed-gap")).toHaveCount(0);
  await page.goto("/live");
  await expect(page.getByTestId("monitor-feed-gap")).toHaveCount(0);
  expect(errors).toEqual([]);
});

// Patch D45d: a loading instance says why it waits a moment before it starts (deferred until the other coins' newest bar is final)
const WAIT_TEXT = "starting in about 1.4 s: a bar of BTCUSDT closed a moment ago and is not final yet";
function waiting() {
  const dep = deployment({ node_state: "loading", deployment_state: "loading" }, null);
  const inst = (dep.instances as Record<string, unknown>[])[0];
  return { ...dep, instances: [{ ...inst, state: "loading", start_wait: WAIT_TEXT }] };
}

test("a deferred start shows its reason on the running card and on the Monitor", async ({ page }) => {
  const errors = await runningSetup(page, waiting());
  await page.goto("/deploy");
  await expect(page.getByTestId("current-start-wait")).toContainText(WAIT_TEXT);
  await page.goto("/live");
  await expect(page.getByTestId("monitor-start-wait")).toContainText(WAIT_TEXT);
  expect(errors).toEqual([]);
});

test("an older node without start_wait shows no waiting line", async ({ page }) => {
  const errors = await runningSetup(page, deployment());
  await page.goto("/deploy");
  await expect(page.getByTestId("current-feeds")).toBeVisible();
  await expect(page.getByTestId("current-start-wait")).toHaveCount(0);
  await page.goto("/live");
  await expect(page.getByTestId("monitor-start-wait")).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("the hole lines are status regions", async ({ page }) => {
  const errors = await runningSetup(page, deployment({}, feedStatus({ history: { gap_bars: { 1: 2 }, start_top_up: { note: "x" } } })));
  await page.goto("/deploy");
  await expect(page.getByTestId("current-feed-gap")).toHaveAttribute("role", "status");
  await page.goto("/live");
  await expect(page.getByTestId("monitor-feed-gap")).toHaveAttribute("role", "status");
  expect(errors).toEqual([]);
});
