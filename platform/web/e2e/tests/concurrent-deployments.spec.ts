// Patch 3.2: the SAME strategy deployed several times with different inputs and coins, all running at once
// (DEPLOYMENT_ENGINE=multi). The Deploy page groups the deployments of a strategy and names each one, shows its
// inputs and its own unrealized P&L, and offers "Deploy again with other settings" (strategy, version, inputs and
// limits copied; the coin is left for the user because a coin has ONE deployment). The wizard's inputs editor
// shows the default beside the new value and the running one. The deployment name is generated and editable.
// The Monitor groups its Deployments panel by strategy and names the strategies in its tables by deployment.
// /api and the dashboard are mocked; the asserted data is what the app sends and shows.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const ok = (route: Route, body: unknown) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });

const SPECS = [
  { name: "fast", default: 8, min: 2, max: 50, integer: true },
  { name: "slow", default: 21, min: 3, max: 200, integer: true },
];
const strategy = { id: STRATEGY_ID, name: "EMA inputs", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: true };
const version = {
  strategy_id: STRATEGY_ID, version: 1, graph: { schema_version: 1, name: "EMA inputs", nodes: [], edges: [] }, graph_sha256: "b".repeat(64), code_sha256: "a".repeat(64),
  compiler_version: 25, compile_ok: true, errors: [], warnings: [],
  info: { instrument_id: BTC, interval: "1-MINUTE", warmup_bars: 30, places_orders: true, order_action_nodes: ["market_buy"], inputs: SPECS },
  created_at: now, note: null,
};

function deployment(id: string, coin: string, inputs: Record<string, number>, label: string, over: Record<string, unknown> = {}) {
  const slot = id.slice(0, 5).toUpperCase();
  return {
    id, strategy_id: STRATEGY_ID, strategy_version: 1, strategy_name: "EMA inputs", code_sha256: "a".repeat(64),
    environment: "demo", instrument_id: coin, instruments: [coin], instrument_count: 1,
    risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
    dry_run: true, flatten_only: false, sizing_leverage: 1, inputs, label, places_orders: true, state: "active", created_at: now, stopped_at: null, stop_reason: null,
    slot, nautilus_strategy_id: `GraphStrategy-${slot}`,
    paused_restart: false, node_state: "loaded", node_error: null, deployment_state: "running",
    instances: [{ instrument_id: coin, slot, nautilus_strategy_id: `GraphStrategy-${slot}`, state: "loaded", error: null, risk_cap: "code-only", since: now }],
    ...over,
  };
}

const depA = () => deployment(A, BTC, { fast: 5, slow: 21 }, "EMA inputs v1 · BTCUSDT · fast=5");
const depB = () => deployment(B, ETH, { fast: 12, slow: 21 }, "EMA inputs v1 · ETHUSDT · fast=12");
const SID_A = "GraphStrategy-AAAAA";
const SID_B = "GraphStrategy-BBBBB";
const T0 = 1_800_000_000;

interface Seen { deployments: Record<string, unknown>[]; errors: string[] }

async function setup(page: Page, active: Record<string, unknown>[] = [depA(), depB()], engine: "single" | "multi" = "multi"): Promise<Seen> {
  const seen: Seen = { deployments: [], errors: [] };
  page.on("pageerror", (e) => seen.errors.push(e.message));
  await mockApi(page);
  const settings = {
    ...baseSettings,
    mode: { ...baseSettings.mode, selected: "demo", running: "demo", running_paper: true },
  };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/settings") return ok(route, settings);
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [{ version: 1, graph_sha256: version.graph_sha256, code_sha256: version.code_sha256, compile_ok: true, created_at: now, note: null }] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
      if (path === "/deployments") {
        return ok(route, {
          engine, current: active[0] ?? null, active,
          node: { available: true, age_seconds: 1, engine, mode: "DATA + ACCOUNT", environment: "demo", key_pairs: { demo: true }, supervisor: { state: "running", restarts: 0 }, deployment: { state: "loaded" } },
          history: [], mainnet_confirm_phrase_required: true,
        });
      }
    }
    if (req.method() === "POST" && path === "/deployments/sizing") return ok(route, { sizing_warnings: [], sizing_summary: null });
    if (req.method() === "POST" && path === "/deployments") {
      const body = req.postDataJSON() as Record<string, unknown>;
      seen.deployments.push(body);
      return ok(route, { validated: true, written: !body.validate_only, orders_enabled: !body.dry_run, note: "ok", confirm_phrase_required: false });
    }
    return route.fallback();
  });
  const positions = [
    { position_id: "P-A", instrument_id: BTC, side: "LONG", quantity: "0.05", avg_px_open: "70000", unrealized_pnl: { amount: "12.5", currency: "USDT", source: "mark" }, strategy_id: SID_A },
    { position_id: "P-B", instrument_id: ETH, side: "SHORT", quantity: "1", avg_px_open: "3000", unrealized_pnl: { amount: "-4", currency: "USDT", source: "mark" }, strategy_id: SID_B },
  ];
  await page.route("**/monitor/api/candles**", (route) => ok(route, { candles: [] }));
  await page.route("**/monitor/api/state", (route) => ok(route, { positions }));
  await page.route("**/monitor/api/equity", (route) => ok(route, { generation: 1, currency: "USDT", points: 0, equity: null, peak: null, drawdown_pct: null, max_drawdown_pct: null, thinned: false, unpriced_positions: 0, series: [], paper: true }));
  await page.route("**/monitor/api/paper-sessions**", (route) => ok(route, { sessions: [], max_sessions: 30 }));
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => {
    ws.send(JSON.stringify({
      type: "snapshot",
      status: { environment: "demo", paper: true, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 },
      instruments: Object.fromEntries([BTC, ETH].map((id) => [id, { instrument_id: id, quote: { bid: "100.1", ask: "100.2", ts: T0 }, mid: "100.15", spread: "0.1", spread_bps: 1, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0, 100.15]] }])),
      accounts: [{ account_id: "BYBIT-PAPER-001", account_type: "MARGIN", source: "stream", updated: T0, balances: [{ currency: "USDT", total: "10000", locked: "0", free: "10000" }] }],
      positions,
      orders: [],
      events: [],
      // the dashboard knows the strategy name and version only; the platform adds the deployment's own name
      strategies: { [SID_A]: { name: "EMA inputs", version: 1, deployment_id: A }, [SID_B]: { name: "EMA inputs", version: 1, deployment_id: B } },
    }));
  });
  return seen;
}

test("Deploy page: two deployments of one strategy form a group, each with its name, inputs and own P&L", async ({ page }) => {
  const seen = await setup(page);
  await page.goto("/deploy");
  const group = page.getByTestId("strategy-group");
  await expect(group).toHaveCount(1);
  await expect(group).toHaveAttribute("data-count", "2");
  await expect(page.getByTestId("strategy-group-title")).toContainText("2 deployments running at once");
  const cards = page.getByTestId("deployment-card");
  await expect(cards).toHaveCount(2);
  await expect(cards.nth(0).getByTestId("current-label")).toHaveText("EMA inputs v1 · BTCUSDT · fast=5");
  await expect(cards.nth(1).getByTestId("current-label")).toHaveText("EMA inputs v1 · ETHUSDT · fast=12");
  await expect(cards.nth(0).getByTestId("current-inputs")).toHaveText("$fast = 5 · $slow = 21");
  await expect(cards.nth(1).getByTestId("current-inputs")).toHaveText("$fast = 12 · $slow = 21");
  // P&L of each deployment only counts the positions of its own strategy id
  await expect(cards.nth(0).getByTestId("current-pnl")).toHaveText("+12.5 USDT");
  await expect(cards.nth(1).getByTestId("current-pnl")).toHaveText("-4 USDT");
  expect(seen.errors).toEqual([]);
});

test("a deployment without a stored name (older API) is called by strategy and version", async ({ page }) => {
  const plain = { ...depA(), label: undefined };
  await setup(page, [plain]);
  await page.goto("/deploy");
  await expect(page.getByTestId("current-label")).toHaveText("EMA inputs v1");
  await expect(page.getByTestId("strategy-group-title")).toHaveCount(0); // one deployment: no group title
});

test("Deploy again with other settings: copies strategy, version, inputs and limits, asks for a free coin", async ({ page }) => {
  const seen = await setup(page);
  await page.goto("/deploy");
  await page.getByTestId("deployment-card").nth(0).getByTestId("deploy-again").click();

  // lands on the target step with the strategy copied and NO coin chosen
  await expect(page.getByTestId("again-note")).toContainText("EMA inputs v1 · BTCUSDT · fast=5");
  await expect(page.getByTestId("coin-count")).toHaveText("0 of 20 coins");
  await expect(page.getByRole("button", { name: "Next →" })).toBeDisabled();

  // a coin that a deployment already uses is still refused (one coin, one deployment)
  await page.getByRole("button", { name: "Choose coins…" }).click();
  await expect(page.getByTestId(`picker-row-${BTC}`).getByTestId("picker-in-use")).toContainText(A.slice(0, 8));
  await expect(page.getByTestId(`picker-row-${ETH}`).getByTestId("picker-in-use")).toContainText(B.slice(0, 8));
  await page.getByRole("checkbox", { name: `Select ${BTC}` }).check();
  await page.getByRole("button", { name: "Done" }).click();
  await expect(page.getByTestId("coin-conflict-alert")).toContainText(A.slice(0, 8));
  await expect(page.getByRole("button", { name: "Next →" })).toBeDisabled();
  await page.getByRole("button", { name: `Remove ${BTC}` }).click();
  await page.getByRole("button", { name: "Choose coins…" }).click();
  await page.getByRole("checkbox", { name: `Select ${SOL}` }).check();
  await page.getByRole("button", { name: "Done" }).click();
  await expect(page.getByRole("button", { name: "Next →" })).toBeEnabled();
  await page.getByRole("button", { name: "Next →" }).click();

  // the inputs editor: default, running (the deployment it was copied from) and the new value side by side
  await expect(page.getByTestId("input-reference-note")).toContainText("EMA inputs v1 · BTCUSDT · fast=5");
  await expect(page.getByTestId("input-fast")).toHaveValue("5");
  await expect(page.getByTestId("input-default-fast")).toHaveText("default: 8");
  await expect(page.getByTestId("input-running-fast")).toHaveText("running: 5");
  await expect(page.getByTestId("input-changed-fast")).toHaveText("changed");
  await expect(page.getByTestId("input-changed-slow")).toHaveCount(0); // 21 is the default
  await page.getByTestId("input-fast").fill("12");
  await expect(page.getByTestId("input-running-fast")).toHaveText("running: 5"); // the running value does not move
  await expect(page.getByTestId("input-fast")).toHaveValue("12");
  // the limits are copied, except the position cap: it is in the new coin's own units
  await expect(page.getByPlaceholder("e.g. 500")).toHaveValue("500");
  await expect(page.getByPlaceholder("e.g. 0.02")).toHaveValue("");
  await page.getByPlaceholder("e.g. 0.02").fill("1");
  await page.getByRole("button", { name: "Review →" }).click();

  // Review: the generated name, a note about the twin, and a dry run like the original
  await expect(page.getByTestId("deployment-label-input")).toHaveValue("EMA inputs v1 · SOLUSDT · fast=12");
  await expect(page.getByTestId("review-label")).toHaveText("EMA inputs v1 · SOLUSDT · fast=12");
  await expect(page.getByTestId("same-strategy-note")).toContainText("2 deployments of this strategy version are already running");
  await expect(page.getByTestId("review-inputs")).toHaveText("$fast = 12 · $slow = 21");
  await page.getByRole("button", { name: "Deploy…" }).click();
  await expect(page.getByTestId("confirm-label")).toHaveText("EMA inputs v1 · SOLUSDT · fast=12");
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect.poll(() => seen.deployments.filter((d) => !d.validate_only).length).toBe(1);
  const sent = seen.deployments.find((d) => !d.validate_only)!;
  expect(sent).toMatchObject({ strategy_id: STRATEGY_ID, version: 1, instrument_id: SOL, dry_run: true, inputs: { fast: 12, slow: 21 } });
  expect(sent).not.toHaveProperty("instrument_ids");
  expect(sent).not.toHaveProperty("label"); // untouched: the API generates the same name
  expect(seen.errors).toEqual([]);
});

test("the deployment name is editable, sent as typed, and can go back to the generated one", async ({ page }) => {
  const seen = await setup(page, [depA()]);
  await page.goto("/deploy");
  await page.getByTestId("deployment-card").getByTestId("deploy-again").click();
  await page.getByRole("button", { name: "Choose coins…" }).click();
  await page.getByRole("checkbox", { name: `Select ${ETH}` }).check();
  await page.getByRole("button", { name: "Done" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByPlaceholder("e.g. 0.02").fill("1");
  await page.getByRole("button", { name: "Review →" }).click();
  const name = page.getByTestId("deployment-label-input");
  await expect(name).toHaveValue("EMA inputs v1 · ETHUSDT · fast=5");
  await name.fill("scalp ETH");
  await expect(page.getByTestId("review-label")).toHaveText("scalp ETH");
  await page.getByTestId("deployment-label-reset").click();
  await expect(name).toHaveValue("EMA inputs v1 · ETHUSDT · fast=5");
  await name.fill("  scalp ETH ");
  await page.getByRole("button", { name: "Deploy…" }).click();
  await expect(page.getByTestId("confirm-label")).toHaveText("scalp ETH");
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect.poll(() => seen.deployments.filter((d) => !d.validate_only).length).toBe(1);
  expect(seen.deployments.find((d) => !d.validate_only)).toMatchObject({ label: "scalp ETH", instrument_id: ETH });
});

test("a fresh deployment of an already running strategy: the same strategy is allowed, a taken coin is not", async ({ page }) => {
  await setup(page, [depA()]);
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.getByText("places orders")).toBeVisible();
  await page.getByRole("button", { name: "Next →" }).click(); // the strategy was not refused for running already
  await expect(page.getByTestId("coin-conflict-alert")).toContainText(A.slice(0, 8)); // its own coin (BTC) is taken
  await expect(page.getByRole("button", { name: "Next →" })).toBeDisabled();
  await page.getByRole("button", { name: `Remove ${BTC}` }).click();
  await page.getByRole("button", { name: "Choose coins…" }).click();
  await page.getByRole("checkbox", { name: `Select ${ETH}` }).check();
  await page.getByRole("button", { name: "Done" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("input-fast")).toHaveValue("8"); // a fresh deployment starts at the defaults
  await expect(page.getByTestId("input-changed-fast")).toHaveCount(0);
  await expect(page.getByTestId("input-reference-note")).toHaveCount(0);
});

test("Monitor: the Deployments panel groups by strategy with inputs and P&L, and the tables name each deployment", async ({ page }) => {
  const seen = await setup(page);
  await page.goto("/live");
  const panel = page.getByTestId("monitor-deployments");
  await expect(page.getByTestId("monitor-strategy-group")).toHaveCount(1);
  await expect(page.getByTestId("monitor-strategy-group")).toContainText("EMA inputs · 2 deployments");
  const rows = panel.getByTestId("monitor-deployment");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(0).getByTestId("monitor-deployment-label")).toHaveText("EMA inputs v1 · BTCUSDT · fast=5");
  await expect(rows.nth(1).getByTestId("monitor-deployment-label")).toHaveText("EMA inputs v1 · ETHUSDT · fast=12");
  await expect(rows.nth(0).getByTestId("monitor-deployment-inputs")).toHaveText("fast = 5 · slow = 21");
  await expect(rows.nth(1).getByTestId("monitor-deployment-inputs")).toHaveText("fast = 12 · slow = 21");
  await expect(rows.nth(0).getByTestId("monitor-deployment-pnl")).toHaveText("+12.5 USDT");
  await expect(rows.nth(1).getByTestId("monitor-deployment-pnl")).toHaveText("-4 USDT");
  await expect(rows.nth(0)).toContainText("running");
  // the positions table tells the two apart by deployment name; the id and the inputs are on hover
  const names = page.getByTestId("strategy-name");
  await expect(names.filter({ hasText: "EMA inputs v1 · BTCUSDT · fast=5" }).first()).toBeVisible();
  const second = names.filter({ hasText: "EMA inputs v1 · ETHUSDT · fast=12" }).first();
  await expect(second).toBeVisible();
  await expect(second).toHaveAttribute("title", new RegExp(`${SID_B} · deployment ${B} · inputs fast=12 slow=21`));
  expect(seen.errors).toEqual([]);
});

test("Monitor, single engine: no uPnL column (its position is owned by the positional GraphStrategy-001, never matched)", async ({ page }) => {
  const single = { ...depA(), label: undefined, nautilus_strategy_id: "GraphStrategy-AAAAA" };
  const seen = await setup(page, [single], "single");
  await page.goto("/live");
  const rows = page.getByTestId("monitor-deployments").getByTestId("monitor-deployment");
  await expect(rows).toHaveCount(1);
  await expect(page.getByTestId("monitor-deployment-pnl")).toHaveCount(0);
  await expect(page.getByTestId("monitor-strategy-group")).toHaveCount(0);
  await expect(page.getByTestId("monitor-deployments")).not.toContainText("flat");
  await expect(page.getByTestId("monitor-deployments").getByRole("columnheader", { name: "uPnL" })).toHaveCount(0);
  expect(seen.errors).toEqual([]);
});
