// Patch D44: Kronos blocks and Volume Profile blocks on any timeframe port of the Bars block, seen from the pages
// that run a strategy. /api is mocked.
//  - Backtest pre-flight: the forecasts are listed per timeframe plus the total (limits apply to the total); a
//    single base timeframe keeps the old list.
//  - Backtest data check: the candles a Kronos block needs on its own timeframe are listed as "Kronos history".
//  - Deploy wizard: the node_needs_restart refusal (HTTP 409) is a clear block of its own, from Validate and from
//    Deploy; nothing was deployed and the wizard says the restart is the user's decision.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const BTC = "SOLUSDT-LINEAR.BYBIT";
const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const strategy = { id: STRATEGY_ID, name: "sol 1m+1h", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: true };
const version = {
  strategy_id: STRATEGY_ID,
  version: 1,
  graph: { schema_version: 1, name: "sol 1m+1h", nodes: [], edges: [] },
  graph_sha256: "b".repeat(64),
  code_sha256: "a".repeat(64),
  compiler_version: 31,
  compile_ok: true,
  errors: [],
  warnings: [],
  info: { instrument_id: BTC, interval: "1-MINUTE", warmup_bars: 130, places_orders: true, order_action_nodes: ["market_buy"], second_bars: false, live_warmup_seconds: null, timeframes: [], needs_node: ["timeframe_blocks"] },
  created_at: now,
  note: null,
};
const versionRows = { versions: [{ version: 1, graph_sha256: "b".repeat(64), code_sha256: "a".repeat(64), compile_ok: true, created_at: now, note: null }] };
const series = {
  bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`,
  instrument_id: BTC,
  interval: "1-MINUTE",
  price_type: "LAST",
  aggregation_source: "EXTERNAL",
  start: "2026-10-01T00:00:00Z",
  end: "2026-11-04T00:00:00Z",
  segments: [{ start: "2026-10-01T00:00:00Z", end: "2026-11-04T00:00:00Z" }],
  rows: 48000,
};

const block = (over: Record<string, unknown>) => ({ node_id: "kr", index: 2, lookback: 128, horizon: 10, samples: 1, seed: 42, every_n: 15, every_source: "settings", forecasts: 2880, cached: 0, missing: 2880, seconds_each: 0.38, seconds_each_source: "estimated", ...over });
const forecast = (over: Record<string, unknown> = {}) => ({
  blocks: [
    block({}),
    block({ node_id: "kr_1h", index: 3, every_n: 1, forecasts: 800, missing: 800, slot: 2, interval: "1-HOUR", bar_type: `${BTC}-1-HOUR-LAST-EXTERNAL` }),
  ],
  timeframes: [
    { interval: "1-MINUTE", blocks: 1, forecasts: 2880, cached: 0, missing: 2880, skipped: 0 },
    { interval: "1-HOUR", blocks: 1, forecasts: 800, cached: 0, missing: 800, skipped: 0, candles: { interval: "1-HOUR", rows: 900, source: "catalog", from_base: false, missing: 0 } },
  ],
  forecasts: 3680,
  cached: 0,
  missing: 3680,
  est_seconds: 1400,
  level: "warn",
  warn_forecasts: 500,
  warn_seconds: 900,
  max_forecasts: 5000,
  max_seconds: 21600,
  forecaster: { reachable: true, message: "" },
  ...over,
});
const manyWarning = { severity: "warning", code: "kronos_many_forecasts", message: "This run needs 3,680 Kronos forecasts (about 23 min). Continue?" };

const kronosReport = () => ({
  purpose: "backtest",
  instrument_id: BTC,
  applicable: true,
  native_warmup: true,
  series: [
    {
      role: "kronos",
      slot: 2,
      interval: "1-HOUR",
      bar_type: `${BTC}-1-HOUR-LAST-EXTERNAL`,
      symbol: "SOLUSDT",
      start: "2026-09-01T00:00:00Z",
      end: "2026-10-01T00:00:00Z",
      expected_bars: 720,
      existing_bars: 0,
      missing_bars: 720,
      missing: [{ start: "2026-09-01T00:00:00Z", end: "2026-10-01T00:00:00Z", bars: 720 }],
    },
  ],
  missing_total_bars: 720,
  missing_series: 1,
  estimated_requests: 1,
  auto_download: false,
  auto_download_max_klines: 2000,
  complete: false,
});

interface Seen {
  runs: Record<string, unknown>[];
}

async function mockRun(page: Page, opts: { preflight?: unknown; coverage?: { status?: number; body: unknown } }): Promise<Seen> {
  await mockApi(page);
  const seen: Seen = { runs: [] };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    const method = req.method();
    if (method === "GET" && path === "/data/catalog") {
      return ok(route, { instruments: [{ instrument_id: BTC, type: "CryptoPerpetual", price_precision: 2, size_precision: 3, base_currency: "SOL", quote_currency: "USDT" }], bar_types: [series] });
    }
    if (method === "GET" && path === "/strategies") return ok(route, { strategies: [strategy] });
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, versionRows);
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    if (method === "GET" && path === "/backtests") return ok(route, { backtests: [] });
    if (method === "POST" && path === "/coverage/check") {
      const c: { status?: number; body: unknown } = opts.coverage ?? { body: { purpose: "backtest", instrument_id: "", applicable: true, native_warmup: false, series: [], missing_total_bars: 0, missing_series: 0, estimated_requests: 0, auto_download: false, auto_download_max_klines: 2000, complete: true } };
      return ok(route, c.body, c.status ?? 200);
    }
    if (method === "POST" && path === "/backtests/preflight") return ok(route, opts.preflight ?? { warnings: [], checked: true });
    if (method === "POST" && path === "/backtests") {
      seen.runs.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { id: "bt-1", name: "x", state: "running", phase: "running", progress: 0.3, params: {}, created_at: now, finished_at: null, error: null, summary: null, source: "compiled" }, 202);
    }
    return route.fallback();
  });
  await page.goto("/backtest");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.locator("select.select").nth(1)).toHaveValue("1");
  return seen;
}

const runButton = (page: Page) => page.getByRole("button", { name: /Run backtest/ });

test("the pre-flight lists the forecasts per timeframe and then the total, and Run anyway posts the backtest", async ({ page }) => {
  const seen = await mockRun(page, { preflight: { warnings: [manyWarning], checked: true, forecast: forecast() } });
  await runButton(page).click();
  const lines = page.getByTestId("kronos-summary").locator("li");
  await expect(lines).toHaveCount(5);
  await expect(lines.nth(0)).toContainText("Block kr: every 15 bars (Settings default); 2,880 forecasts");
  await expect(lines.nth(1)).toContainText("Block kr_1h (1-HOUR): every 1 bars (Settings default); 800 forecasts");
  await expect(lines.nth(2)).toHaveText("1-MINUTE: 1 block; 2,880 forecasts (0 cached, 2,880 to compute)");
  await expect(lines.nth(3)).toHaveText("1-HOUR: 1 block; 800 forecasts (0 cached, 800 to compute); own candles 900 (from the catalog)");
  await expect(lines.nth(4)).toContainText("3,680 forecasts in total (0 cached, 3,680 to compute); estimated time 23 min");
  expect(seen.runs).toHaveLength(0);
  await page.getByRole("button", { name: "Run anyway" }).click();
  await expect.poll(() => seen.runs.length).toBe(1);
});

test("a single base timeframe keeps the old list: one line per block and the total", async ({ page }) => {
  const f = forecast({ blocks: [block({})], timeframes: [{ interval: "1-MINUTE", blocks: 1, forecasts: 2880, cached: 0, missing: 2880, skipped: 0 }], forecasts: 2880, missing: 2880 });
  await mockRun(page, { preflight: { warnings: [manyWarning], checked: true, forecast: f } });
  await runButton(page).click();
  const lines = page.getByTestId("kronos-summary").locator("li");
  await expect(lines).toHaveCount(2);
  await expect(lines.nth(0)).toContainText("Block kr: every 15 bars");
  await expect(lines.nth(1)).toContainText("2,880 forecasts in total");
});

test("the candles a Kronos block needs on its own timeframe are listed as Kronos history", async ({ page }) => {
  const seen = await mockRun(page, { coverage: { body: kronosReport() } });
  await runButton(page).click();
  const panel = page.getByTestId("missing-data");
  await expect(panel).toBeVisible();
  await expect(page.getByTestId("missing-lines").locator("li")).toHaveText(["SOLUSDT 1-hour candles (Kronos history): 2026-09-01 → 2026-10-01, about 720"]);
  await expect(panel).toContainText("A Kronos block on a longer timeframe forecasts from the candles of that timeframe");
  expect(seen.runs).toHaveLength(0);
});

// ---------------------------------------------------------------------------------- deploy wizard

const RESTART_MESSAGE =
  "this strategy uses a Kronos forecast or a Volume Profile on an additional timeframe of the Bars block, which the running node does not support yet: restart the node before deploying it. Nothing was deployed.";

async function toReview(page: Page): Promise<string[]> {
  await mockApi(page);
  const posts: string[] = [];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/settings") return ok(route, { ...baseSettings, mode: { ...baseSettings.mode, selected: "demo", running: "demo", running_paper: true } });
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, versionRows);
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    }
    if (req.method() === "POST" && path === "/deployments/sizing") return ok(route, { sizing_warnings: [], sizing_summary: null });
    if (req.method() === "POST" && path === "/deployments") {
      const body = req.postDataJSON() as Record<string, unknown>;
      posts.push(body.validate_only ? "validate" : "deploy");
      return ok(route, { error: "node_needs_restart", message: RESTART_MESSAGE, needs: ["timeframe_blocks"] }, 409);
    }
    return route.fallback();
  });
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.getByText("places orders")).toBeVisible();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.locator("label.check", { hasText: "orders disabled" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByPlaceholder("e.g. 500").fill("500");
  await page.getByPlaceholder("e.g. 0.02").fill("0.02");
  await page.getByRole("button", { name: "Review →" }).click();
  return posts;
}

async function expectRestartBlock(page: Page) {
  const block = page.getByTestId("node-needs-restart");
  await expect(block).toBeVisible();
  await expect(block).toContainText("The running node has to be restarted before this strategy can be deployed");
  await expect(page.getByTestId("node-needs-restart-message")).toHaveText(RESTART_MESSAGE);
  await expect(block).toContainText("That is your decision");
  await expect(block).toContainText("A paper-mode restart clears the sandbox position and the Monitor history");
  await expect(block).toContainText("Nothing was deployed");
  await expect(page.getByTestId("slot-collision-alert")).toHaveCount(0);
}

test("Validate: the node_needs_restart refusal is a block of its own and nothing counts as validated", async ({ page }) => {
  const posts = await toReview(page);
  await page.getByRole("button", { name: /Validate \(deploys nothing\)/ }).click();
  await expect.poll(() => posts).toEqual(["validate"]);
  await expectRestartBlock(page);
  await expect(page.getByText("Validated", { exact: false })).toHaveCount(0);
});

test("Deploy: the refusal closes the confirmation dialog and shows the same block", async ({ page }) => {
  const posts = await toReview(page);
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: /^Deploy( and enable orders)?$/ }).click();
  await expect.poll(() => posts).toEqual(["deploy"]);
  await expect(page.getByRole("button", { name: /^Deploy( and enable orders)?$/ })).toHaveCount(0); // the dialog is closed
  await expectRestartBlock(page);
});
