// Patch D4: leverage that sizes positions. The deploy wizard has a "Leverage (sizing)" field on
// testnet/mainnet (default 1x, validated 1..100) whose value is sent with the deployment and shown in the
// confirm dialog together with the effective position size and a note about Bybit's own leverage; Demo
// shows the paper account leverage instead. Backtest results show leverage and the margin figures.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";

const BACKTEST_ID = "22222222-2222-4222-8222-222222222222";
const now = 1_800_000_000;

const strategy = { id: STRATEGY_ID, name: "pct strategy", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", places_orders: true };
const version = {
  strategy_id: STRATEGY_ID,
  version: 1,
  graph: { schema_version: 1, name: "pct strategy", nodes: [], edges: [] },
  graph_sha256: "b".repeat(64),
  code_sha256: "a".repeat(64),
  compiler_version: 7,
  compile_ok: true,
  errors: [],
  warnings: [],
  info: { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", warmup_bars: 30, places_orders: true, order_action_nodes: ["market_buy"] },
  created_at: now,
  note: null,
};

function settingsFor(mode: "demo" | "testnet", paperLeverage = 1) {
  return {
    ...baseSettings,
    mode: { ...baseSettings.mode, selected: mode, running: mode, running_paper: mode === "demo" },
    paper: { ...baseSettings.paper, leverage: paperLeverage },
    keys: { ...baseSettings.keys, testnet: { set: true, last4: "ab12", saved_at: now, source: "store", tested: null } },
  };
}

const summaryFor = (leverage: number, paper: boolean) => ({
  leverage,
  price: 60000,
  balance: paper ? 10000 : null,
  margin_rate: 0.1,
  paper,
  max_order_notional: 500,
  max_position_qty: 0.02,
  sizes: [
    {
      mode: "percent_equity",
      value: 1,
      effective_percent: leverage,
      margin_percent: 0.1,
      quantity: paper ? 0.00166 * leverage : null,
      notional: paper ? 100 * leverage : null,
      margin: paper ? 10 : null,
      capped_by: null,
    },
  ],
});

interface Seen {
  deployments: Record<string, unknown>[];
  sizing: Record<string, unknown>[];
}

const ok = (route: Route, body: unknown) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });

async function mockDeploy(page: Page, mode: "demo" | "testnet", paperLeverage = 1): Promise<Seen> {
  await mockApi(page);
  const seen: Seen = { deployments: [], sizing: [] };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/settings") return ok(route, settingsFor(mode, paperLeverage));
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [{ version: 1, graph_sha256: version.graph_sha256, code_sha256: version.code_sha256, compile_ok: true, created_at: now, note: null }] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    }
    if (req.method() === "POST" && path === "/deployments/sizing") {
      const body = req.postDataJSON() as Record<string, unknown>;
      seen.sizing.push(body);
      const lev = mode === "demo" ? paperLeverage : Number(body.sizing_leverage ?? 1);
      return ok(route, { sizing_warnings: [], sizing_summary: summaryFor(lev, mode === "demo") });
    }
    if (req.method() === "POST" && path === "/deployments") {
      const body = req.postDataJSON() as Record<string, unknown>;
      seen.deployments.push(body);
      return ok(route, { validated: true, written: !body.validate_only, orders_enabled: !body.dry_run, note: "ok" });
    }
    return route.fallback();
  });
  return seen;
}

async function toRiskStep(page: Page) {
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID); // the newest compiled version is preselected
  await expect(page.getByText("places orders")).toBeVisible();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.locator("label.check", { hasText: "orders disabled" }).click(); // dry-run off: orders enabled
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByPlaceholder("e.g. 500").fill("500");
  await page.getByPlaceholder("e.g. 0.02").fill("0.02");
}

test("testnet wizard: leverage field defaults to 1x, is validated, shown in the review and confirm dialog and sent", async ({ page }) => {
  const seen = await mockDeploy(page, "testnet");
  await toRiskStep(page);
  const field = page.getByTestId("sizing-leverage");
  await expect(field).toHaveValue("1");
  const review = page.getByRole("button", { name: "Review →" });
  for (const bad of ["0", "0.5", "101", "abc"]) {
    await field.fill(bad);
    await expect(review).toBeDisabled();
    await expect(page.getByText("Leverage (sizing) must be", { exact: false })).toBeVisible();
  }
  await field.fill("10");
  await expect(review).toBeEnabled();
  await review.click();
  await expect(page.getByTestId("review-leverage")).toHaveText("10×");
  await page.getByRole("button", { name: "Deploy…" }).click();
  await expect(page.getByTestId("confirm-leverage")).toHaveText("10×");
  const sizing = page.getByTestId("confirm-sizing");
  await expect(sizing).toContainText("1% of equity × 10 = 10% of equity per entry");
  await expect(sizing).toContainText("initial margin");
  await expect(page.getByTestId("confirm-exchange-note")).toContainText("must be at least this value");
  await expect(page.getByTestId("confirm-exchange-note")).toContainText("never changes exchange settings");
  await page.getByRole("button", { name: "Deploy and enable orders" }).click();
  await expect.poll(() => seen.deployments.filter((d) => d.validate_only === false).length).toBe(1);
  const sent = seen.deployments.find((d) => d.validate_only === false)!;
  expect(sent.sizing_leverage).toBe(10);
  expect(sent.environment).toBe("testnet");
  expect(seen.sizing.some((b) => b.sizing_leverage === 10)).toBe(true);
});

test("testnet wizard: an untouched field sends 1x", async ({ page }) => {
  const seen = await mockDeploy(page, "testnet");
  await toRiskStep(page);
  await page.getByRole("button", { name: "Review →" }).click();
  await expect(page.getByTestId("review-leverage")).toHaveText("1×");
  await page.getByRole("button", { name: "Deploy…" }).click();
  await expect(page.getByTestId("confirm-sizing")).toContainText("1% of equity × 1 = 1% of equity per entry");
  await page.getByRole("button", { name: "Deploy and enable orders" }).click();
  await expect.poll(() => seen.deployments.filter((d) => d.validate_only === false).length).toBe(1);
  expect(seen.deployments.find((d) => d.validate_only === false)!.sizing_leverage).toBe(1);
});

test("demo wizard: the paper account leverage is shown, read-only, and no sizing_leverage is sent", async ({ page }) => {
  const seen = await mockDeploy(page, "demo", 5);
  await toRiskStep(page);
  const field = page.getByTestId("sizing-leverage");
  await expect(field).toHaveValue("5×");
  await expect(field).toBeDisabled();
  await page.getByRole("button", { name: "Review →" }).click();
  await expect(page.getByTestId("review-leverage")).toContainText("5× (paper account");
  await page.getByRole("button", { name: "Deploy…" }).click();
  await expect(page.getByTestId("confirm-leverage")).toContainText("5×");
  const sizing = page.getByTestId("confirm-sizing");
  await expect(sizing).toContainText("1% of equity × 5 = 5% of equity per entry");
  await expect(sizing).toContainText("USDT notional");
  await expect(page.getByTestId("confirm-exchange-note")).toHaveCount(0);
  await page.getByRole("button", { name: "Deploy and enable orders" }).click();
  await expect.poll(() => seen.deployments.filter((d) => d.validate_only === false).length).toBe(1);
  expect(seen.deployments.find((d) => d.validate_only === false)).not.toHaveProperty("sizing_leverage");
});

// ---------------------------------------------------------------------------------- backtest results

const summary = {
  starting_balance: 10000, ending_equity: 10250, net_pnl: 250, return_pct: 2.5, realized_pnl: 250, max_drawdown: 120, max_drawdown_pct: 1.2,
  sharpe: 1.1, sortino: 1.5, win_rate: 0.5, trades: 2, winning_trades: 1, losing_trades: 1, profit_factor: 2, avg_win: 300, avg_loss: -50, expectancy: 125,
  fees_total: 4.2, orders: 4, fills: 4, open_position: null, bars: 100, period_start: "2025-10-09T08:54:00Z", period_end: "2025-10-11T02:33:00Z", ratio_method: "x",
};

function result(margin: Record<string, unknown> | undefined) {
  return {
    job: { id: BACKTEST_ID, name: "lev run", source: "compiled", strategy_id: STRATEGY_ID, strategy_version: 1, code_sha256: "a".repeat(64), state: "completed", phase: "done", progress: 1, error: null, created_at: now, finished_at: now, params: {}, summary },
    status: "completed",
    summary,
    ...(margin ? { margin } : {}),
    equity: [{ t: 1760000000, v: 10000 }, { t: 1760003600, v: 10250 }],
    bars: [], bars_downsampled: false, markers: [], trades: [], orders: [],
    meta: { instrument_id: "BTCUSDT-LINEAR.BYBIT", bar_type: "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL", elapsed_secs: 1.2, code_sha256: "a".repeat(64) },
  };
}

async function mockBacktest(page: Page, margin: Record<string, unknown> | undefined) {
  await mockApi(page);
  const res = result(margin);
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === "/backtests") return ok(route, { backtests: [res.job] });
      if (path === `/backtests/${BACKTEST_ID}`) return ok(route, res.job);
      if (path === `/backtests/${BACKTEST_ID}/result`) return ok(route, res);
    }
    return route.fallback();
  });
}

test("backtest results show leverage, peak margin, lowest free balance and margin-denied orders", async ({ page }) => {
  await mockBacktest(page, { leverage: 10, sizing_applied: true, peak_margin_used: 1234.5, peak_margin_pct_of_start: 12.3, lowest_free_balance: 8765.5, margin_denied_orders: 3, denied_orders: 3 });
  await page.goto(`/backtest?id=${BACKTEST_ID}`);
  const stats = page.getByTestId("margin-stats");
  await expect(stats).toBeVisible();
  await expect(stats).toContainText("Leverage");
  await expect(stats).toContainText("10×");
  await expect(stats).toContainText("1,234.5");
  await expect(stats).toContainText("12.3 % of 10,000 start");
  await expect(stats).toContainText("Lowest free balance");
  await expect(stats).toContainText("8,765.5");
  await expect(stats).toContainText("Margin-denied orders");
  await expect(stats).not.toContainText("compiled before compiler v7");
});

test("backtest results warn when an older compile ignored the leverage", async ({ page }) => {
  await mockBacktest(page, { leverage: 5, sizing_applied: false, peak_margin_used: 10, peak_margin_pct_of_start: 0.1, lowest_free_balance: 9990, margin_denied_orders: 0, denied_orders: 0 });
  await page.goto(`/backtest?id=${BACKTEST_ID}`);
  await expect(page.getByTestId("margin-stats")).toContainText("compiled before compiler v7");
  await expect(page.getByTestId("margin-stats")).toContainText("margin only");
});

test("results of runs without margin data (old results) render without the margin block", async ({ page }) => {
  await mockBacktest(page, undefined);
  await page.goto(`/backtest?id=${BACKTEST_ID}`);
  await expect(page.getByText("Max drawdown")).toBeVisible();
  await expect(page.getByTestId("margin-stats")).toHaveCount(0);
});

// A paused mainnet deployment (left paused by an older node) must show the stored sizing leverage.
test("a paused mainnet deployment shows its sizing leverage in the status card", async ({ page }) => {
  await mockApi(page);
  const current = {
    id: "33333333-3333-4333-8333-333333333333", strategy_id: STRATEGY_ID, strategy_version: 1, strategy_name: "pct strategy", code_sha256: "a".repeat(64),
    environment: "mainnet", instrument_id: "BTCUSDT-LINEAR.BYBIT", risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
    dry_run: false, flatten_only: false, sizing_leverage: 20, places_orders: true, state: "active", created_at: now, stopped_at: null, stop_reason: null, paused_restart: true,
  };
  await page.route("**/api/deployments", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    return ok(route, { current, node: { available: true, age_seconds: 1, deployment: { id: current.id, state: "paused_restart" } }, history: [], mainnet_confirm_phrase_required: true });
  });
  await page.goto("/deploy");
  await expect(page.getByTestId("current-leverage")).toHaveText("20×");
  await expect(page.getByRole("button", { name: "Resume deployment" })).toBeVisible(); // Patch D63: one click, no dialog
});
