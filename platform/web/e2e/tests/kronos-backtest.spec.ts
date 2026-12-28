// Patch 5.3: Kronos forecasts on the Backtest page. The pre-flight can carry a `forecast` summary: with the
// kronos_many_forecasts warning the run is held back with "Run anyway" and the panel lists, per block, N and
// where it came from, forecasts, cache, seconds each and the estimated total time. The two refusals
// (kronos_too_many_forecasts, forecaster_unavailable) are shown in the panel and nothing is posted to
// /api/backtests. A strategy without a forecast behaves as before, a failing pre-flight of any other kind
// never blocks, the "forecasting" phase reads "Computing Kronos forecasts NN %", and a finished result shows
// its forecast count and the kronos_forecasts_missing warning. /api is mocked.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const JOB_ID = "66666666-6666-4666-8666-666666666666";
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const strategy = { id: STRATEGY_ID, name: "kronos trend", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: true };
const version = {
  strategy_id: STRATEGY_ID,
  version: 1,
  graph: { schema_version: 1, name: "kronos trend", nodes: [], edges: [] },
  graph_sha256: "b".repeat(64),
  code_sha256: "a".repeat(64),
  compiler_version: 30,
  compile_ok: true,
  errors: [],
  warnings: [],
  info: { instrument_id: BTC, interval: "1-MINUTE", warmup_bars: 130, places_orders: true, order_action_nodes: ["market_buy"], second_bars: false, live_warmup_seconds: null, timeframes: [] },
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

const forecast = (over: Record<string, unknown> = {}) => ({
  blocks: [{ node_id: "kr", index: 2, lookback: 128, horizon: 10, samples: 1, seed: 42, every_n: 15, every_source: "settings", forecasts: 2880, cached: 0, missing: 2880, seconds_each: 0.38, seconds_each_source: "estimated" }],
  forecasts: 2880,
  cached: 0,
  missing: 2880,
  est_seconds: 1094,
  level: "warn",
  warn_forecasts: 500,
  warn_seconds: 900,
  max_forecasts: 5000,
  max_seconds: 21600,
  forecaster: { reachable: true, message: "" },
  ...over,
});
const manyWarning = { severity: "warning", code: "kronos_many_forecasts", message: "This run needs 2,880 Kronos forecasts (about 18 min). Continue?" };

const job = (over: Record<string, unknown> = {}) => ({ id: JOB_ID, name: "x", state: "running", phase: "running", progress: 0.3, params: {}, created_at: now, finished_at: null, error: null, summary: null, source: "compiled", strategy_id: STRATEGY_ID, strategy_version: 1, code_sha256: null, ...over });

interface Seen {
  preflights: Record<string, unknown>[];
  runs: Record<string, unknown>[];
}
interface Script {
  /** answer of POST /backtests/preflight */
  preflight?: () => { status?: number; body: unknown };
  /** answer of POST /backtests */
  create?: () => { status?: number; body: unknown };
  /** the job served by GET /backtests/bt-1 */
  job?: () => Record<string, unknown>;
  /** the stored result served by GET /backtests/bt-1/result */
  result?: Record<string, unknown>;
}

async function mockRun(page: Page, script: Script): Promise<Seen> {
  await mockApi(page);
  const seen: Seen = { preflights: [], runs: [] };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    const method = req.method();
    if (method === "GET" && path === "/data/catalog") {
      return ok(route, { instruments: [{ instrument_id: BTC, type: "CryptoPerpetual", price_precision: 2, size_precision: 3, base_currency: "BTC", quote_currency: "USDT" }], bar_types: [series] });
    }
    if (method === "GET" && path === "/strategies") return ok(route, { strategies: [strategy] });
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, versionRows);
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    if (method === "GET" && path === "/backtests") return ok(route, { backtests: [] });
    if (method === "POST" && path === "/coverage/check") return ok(route, { purpose: "backtest", instrument_id: "", applicable: true, native_warmup: false, series: [], missing_total_bars: 0, missing_series: 0, estimated_requests: 0, auto_download: false, auto_download_max_klines: 2000, complete: true }); // nothing is missing
    if (method === "POST" && path === "/backtests/preflight") {
      seen.preflights.push(req.postDataJSON() as Record<string, unknown>);
      const r = script.preflight ? script.preflight() : { body: { warnings: [], checked: true } };
      return ok(route, r.body, r.status ?? 200);
    }
    if (method === "POST" && path === "/backtests") {
      seen.runs.push(req.postDataJSON() as Record<string, unknown>);
      const r = script.create ? script.create() : { status: 202, body: job() };
      return ok(route, r.body, r.status ?? 202);
    }
    if (method === "GET" && path === `/backtests/${JOB_ID}`) return ok(route, script.job ? script.job() : job());
    if (method === "GET" && path === `/backtests/${JOB_ID}/result` && script.result) return ok(route, { job: script.job ? script.job() : job(), ...script.result });
    return route.fallback();
  });
  await page.goto("/backtest");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.locator("select.select").nth(1)).toHaveValue("1");
  return seen;
}

const runButton = (page: Page) => page.getByRole("button", { name: /Run backtest/ });
const runAnyway = (page: Page) => page.getByRole("button", { name: "Run anyway" });

test("a many-forecasts pre-flight holds the run back and lists the forecast summary; Run anyway posts the backtest", async ({ page }) => {
  const seen = await mockRun(page, { preflight: () => ({ body: { warnings: [manyWarning], checked: true, forecast: forecast() } }) });
  await runButton(page).click();
  const panel = page.getByTestId("sizing-warnings");
  await expect(panel).toBeVisible();
  await expect(panel).toContainText("This run needs 2,880 Kronos forecasts (about 18 min). Continue?");
  const lines = page.getByTestId("kronos-summary").locator("li");
  await expect(lines).toHaveCount(2);
  await expect(lines.nth(0)).toHaveText("Block kr: every 15 bars (Settings default); 2,880 forecasts (0 cached, 2,880 to compute); 0.38 s each (estimated)");
  await expect(lines.nth(1)).toHaveText("2,880 forecasts in total (0 cached, 2,880 to compute); estimated time 18 min");
  await expect(runAnyway(page)).toBeVisible();
  expect(seen.preflights).toHaveLength(1);
  expect(seen.runs).toHaveLength(0); // held back
  await runAnyway(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.runs[0]).toMatchObject({ source: "strategy", strategy_id: STRATEGY_ID, version: 1, instrument_id: BTC, interval: "1-MINUTE" });
  expect(seen.preflights).toHaveLength(1); // not checked again
  await expect(panel).toHaveCount(0);
});

test("the summary names a block whose N was set on the node, with measured timing and a cache hit", async ({ page }) => {
  const f = forecast({
    blocks: [
      { node_id: "kr", index: 2, lookback: 128, horizon: 10, samples: 1, seed: 42, every_n: 15, every_source: "settings", forecasts: 2880, cached: 880, missing: 2000, seconds_each: 0.5, seconds_each_source: "measured" },
      { node_id: "k2", index: 3, lookback: 64, horizon: 5, samples: 4, seed: 7, every_n: 5, every_source: "node", forecasts: 8640, cached: 0, missing: 8640, seconds_each: 1.2, seconds_each_source: "estimated" },
    ],
    forecasts: 11520,
    cached: 880,
    missing: 10640,
    est_seconds: 4320,
  });
  await mockRun(page, { preflight: () => ({ body: { warnings: [manyWarning], checked: true, forecast: f } }) });
  await runButton(page).click();
  const lines = page.getByTestId("kronos-summary").locator("li");
  await expect(lines).toHaveCount(3);
  await expect(lines.nth(0)).toContainText("every 15 bars (Settings default); 2,880 forecasts (880 cached, 2,000 to compute); 0.50 s each (measured)");
  await expect(lines.nth(1)).toContainText("Block k2: every 5 bars (set on the block); 8,640 forecasts (0 cached, 8,640 to compute); 1.20 s each (estimated)");
  await expect(lines.nth(2)).toContainText("11,520 forecasts in total (880 cached, 10,640 to compute); estimated time 1 h 12 min");
});

test("a stored time that was not believed is said under its block, and only then", async ({ page }) => {
  const f = forecast({
    blocks: [
      { node_id: "kr", index: 2, lookback: 128, horizon: 10, samples: 1, seed: 42, every_n: 15, every_source: "settings", forecasts: 2880, cached: 0, missing: 2880, seconds_each: 0.38, seconds_each_source: "estimated", seconds_measured_ignored: 452.9 },
      { node_id: "k2", index: 3, lookback: 64, horizon: 5, samples: 4, seed: 7, every_n: 5, every_source: "node", forecasts: 100, cached: 0, missing: 100, seconds_each: 1.2, seconds_each_source: "estimated" },
    ],
    forecasts: 2980,
    missing: 2980,
    est_seconds: 1214,
  });
  await mockRun(page, { preflight: () => ({ body: { warnings: [manyWarning], checked: true, forecast: f } }) });
  await runButton(page).click();
  const lines = page.getByTestId("kronos-summary").locator("li");
  await expect(lines).toHaveCount(4);
  await expect(lines.nth(0)).toContainText("Block kr: every 15 bars (Settings default)");
  await expect(lines.nth(1)).toHaveText("Block kr: the saved time of 8 min for each forecast looked wrong, so it was not used. The time shown is an estimate.");
  await expect(lines.nth(2)).toContainText("Block k2: every 5 bars (set on the block)");
  await expect(page.getByTestId("kronos-summary")).not.toContainText("Block k2: the saved time");
});

test("a pre-flight with a forecast summary but no warning (level ok) runs straight away", async ({ page }) => {
  const seen = await mockRun(page, { preflight: () => ({ body: { warnings: [], checked: true, forecast: forecast({ level: "ok", forecasts: 40, missing: 40, est_seconds: 15 }) } }) });
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  await expect(page.getByTestId("sizing-warnings")).toHaveCount(0);
  await expect(page.getByTestId("kronos-refusal")).toHaveCount(0);
});

test("a normal strategy without `forecast` behaves as before: sizing warnings hold the run, no Kronos summary", async ({ page }) => {
  const seen = await mockRun(page, {
    preflight: () => ({ body: { warnings: [{ severity: "warning", code: "order_below_min", message: "The order size is below the minimum." }], checked: true } }),
  });
  await runButton(page).click();
  await expect(page.getByTestId("sizing-warnings")).toContainText("The order size is below the minimum.");
  await expect(page.getByTestId("kronos-summary")).toHaveCount(0);
  expect(seen.runs).toHaveLength(0);
  await runAnyway(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
});

test("kronos_too_many_forecasts from the pre-flight: the message and numbers are shown, no Run anyway, nothing is posted", async ({ page }) => {
  const message = "This run needs 12,000 Kronos forecasts, more than the limit of 5,000. Use a larger N (30) or a longer interval (5-MINUTE).";
  const seen = await mockRun(page, {
    preflight: () => ({ status: 422, body: { error: "kronos_too_many_forecasts", message, forecast: forecast({ forecasts: 12000, missing: 12000, est_seconds: 4560, level: "warn" }) } }),
  });
  await runButton(page).click();
  const refusal = page.getByTestId("kronos-refusal");
  await expect(refusal).toBeVisible();
  await expect(refusal).toHaveAttribute("data-kind", "too_many");
  await expect(page.getByTestId("kronos-refusal-message")).toHaveText(message);
  await expect(page.getByTestId("kronos-summary")).toContainText("12,000 forecasts in total");
  await expect(runAnyway(page)).toHaveCount(0);
  await expect(page.getByTestId("sizing-warnings")).toHaveCount(0);
  expect(seen.runs).toHaveLength(0);
  // running again asks again (and is refused again)
  await runButton(page).click();
  await expect.poll(() => seen.preflights.length).toBe(2);
  await expect(refusal).toBeVisible();
  expect(seen.runs).toHaveLength(0);
});

test("kronos_backtest_too_large (Patch D79) from the pre-flight: its own title, the message, no Run anyway, nothing is posted", async ({ page }) => {
  const message = "this backtest would carry 9,500 Kronos forecasts (9,500 stored, 0 still to compute). One backtest can carry at most 9,300 forecasts, stored or not, because they all go into one file for the backtester. Stored forecasts do not help with this limit.";
  const seen = await mockRun(page, {
    preflight: () => ({ status: 422, body: { error: "kronos_backtest_too_large", message, forecast: forecast({ forecasts: 9500, cached: 9500, missing: 0, est_seconds: 0 }) } }),
  });
  await runButton(page).click();
  const refusal = page.getByTestId("kronos-refusal");
  await expect(refusal).toBeVisible();
  await expect(refusal).toHaveAttribute("data-kind", "too_large");
  await expect(refusal).toContainText("Too many Kronos forecasts for one backtest");
  await expect(page.getByTestId("kronos-refusal-message")).toHaveText(message);
  await expect(page.getByTestId("kronos-summary")).toContainText("9,500 forecasts in total");
  await expect(runAnyway(page)).toHaveCount(0);
  expect(seen.runs).toHaveLength(0);
});

for (const status of [503, 422]) {
  test(`forecaster_unavailable (HTTP ${status}) from the pre-flight: the message is shown and nothing is posted`, async ({ page }) => {
    const message = "The Kronos forecaster is not reachable. It starts with the lab by itself, so it may still be starting.";
    const seen = await mockRun(page, { preflight: () => ({ status, body: { error: "forecaster_unavailable", message } }) });
    await runButton(page).click();
    await expect(page.getByTestId("kronos-refusal")).toHaveAttribute("data-kind", "unavailable");
    await expect(page.getByTestId("kronos-refusal-message")).toHaveText(message);
    await expect(runAnyway(page)).toHaveCount(0);
    expect(seen.runs).toHaveLength(0);
  });
}

test("a refusal by POST /api/backtests itself (after Run anyway) is shown in the panel, not as a toast", async ({ page }) => {
  const message = "Too many Kronos forecasts for this run: use a larger N or interval.";
  const seen = await mockRun(page, {
    preflight: () => ({ body: { warnings: [manyWarning], checked: true, forecast: forecast() } }),
    create: () => ({ status: 422, body: { error: "kronos_too_many_forecasts", message, forecast: forecast({ forecasts: 9000, missing: 9000 }) } }),
  });
  await runButton(page).click();
  await runAnyway(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  await expect(page.getByTestId("kronos-refusal-message")).toHaveText(message);
  await expect(page.getByTestId("kronos-summary")).toContainText("9,000 forecasts in total");
  await expect(page.getByTestId("sizing-warnings")).toHaveCount(0);
  await expect(runAnyway(page)).toHaveCount(0);
});

test("forecaster_unavailable from POST /api/backtests is shown in the panel", async ({ page }) => {
  const message = "The Kronos forecaster went away while the run was queued.";
  const seen = await mockRun(page, { create: () => ({ status: 503, body: { error: "forecaster_unavailable", message } }) });
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  await expect(page.getByTestId("kronos-refusal")).toHaveAttribute("data-kind", "unavailable");
  await expect(page.getByTestId("kronos-refusal-message")).toHaveText(message);
});

test("any other failing pre-flight still never blocks the run", async ({ page }) => {
  const seen = await mockRun(page, { preflight: () => ({ status: 500, body: { error: "internal_error", message: "boom" } }) });
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  await expect(page.getByTestId("kronos-refusal")).toHaveCount(0);
});

test("a job that computes forecasts reads 'Computing Kronos forecasts NN %' and moves on to running", async ({ page }) => {
  let j = job({ phase: "forecasting", progress: 0.37 });
  await mockRun(page, { create: () => ({ status: 202, body: j }), job: () => j });
  await runButton(page).click();
  const label = page.getByTestId("job-phase-label");
  await expect(label).toHaveText("Computing Kronos forecasts 37 %");
  const steps = page.locator(".row.wrap.mono", { hasText: "forecasting" });
  await expect(steps).toContainText("› forecasting");
  // the steps that come AFTER forecasting are not shown as done
  await expect(steps).not.toContainText("✓");
  await expect(steps).toContainText("· queued");
  await expect(steps).toContainText("· running");
  j = job({ phase: "forecasting", progress: 0.81 });
  await expect(label).toHaveText("Computing Kronos forecasts 81 %");
  j = job({ phase: "running", progress: 0.1 });
  await expect(label).toHaveCount(0);
  await expect(page.getByText("Computing Kronos forecasts")).toHaveCount(0);
  await expect(page.locator(".row.wrap.mono", { hasText: "running" })).not.toContainText("forecasting");
});

test("a finished run shows its forecast count in the meta line and the missing-forecasts warning", async ({ page }) => {
  const summary = {
    starting_balance: 1000, ending_equity: 1010, net_pnl: 10, return_pct: 1, realized_pnl: 10, max_drawdown: 5, max_drawdown_pct: 0.5, sharpe: 1, sortino: 1, win_rate: 1, trades: 1, winning_trades: 1, losing_trades: 0,
    profit_factor: null, avg_win: 10, avg_loss: null, expectancy: 10, fees_total: 0.1, orders: 2, fills: 2, open_position: null, bars: 100, period_start: "2026-10-09T08:54:00.000Z", period_end: "2026-10-09T12:00:00.000Z", ratio_method: "x",
  };
  const done = job({ state: "completed", phase: "finished", progress: 1, finished_at: now, summary });
  await mockRun(page, {
    create: () => ({ status: 202, body: done }),
    job: () => done,
    result: {
      status: "completed",
      summary,
      equity: [],
      bars: [],
      bars_downsampled: false,
      markers: [],
      trades: [],
      orders: [],
      warnings: [
        { severity: "warning", code: "kronos_forecasts_missing", message: "Kronos forecasts were missing for 12 bars; those bars had no forecast value." },
        { severity: "warning", code: "other_warning", message: "something unrelated" },
      ],
      meta: { instrument_id: BTC, bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`, elapsed_secs: 3.2, code_sha256: "a".repeat(64), kronos: { used: true, message: "", forecasts: 2880 } },
    },
  });
  await runButton(page).click();
  await expect(page.getByTestId("kronos-meta")).toHaveText(" · Kronos: 2,880 forecasts");
  await expect(page.getByTestId("kronos-result-warning")).toHaveCount(1);
  await expect(page.getByTestId("kronos-result-warning")).toContainText("12 bars");
});
