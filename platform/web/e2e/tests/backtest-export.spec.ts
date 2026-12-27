// Patch 2.9: the backtest export. The result view has a "Download results (JSON)" button that saves the
// API's export bundle under the name the server gives it; the backtest form has the block-snapshot
// settings (bars before each trade, full trace) whose values are posted with the run.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, mockApi, mockBacktests, type MockBacktest } from "../mock-api.ts";

const RUN_ID = "66666666-6666-4666-8666-666666666666";
const now = 1_800_000_000;
const periodStart = "2025-10-09T08:54:00.000Z";
const periodEnd = "2025-10-09T12:00:00.000Z";
const summary = {
  starting_balance: 1000, ending_equity: 1060, net_pnl: 60, return_pct: 6, realized_pnl: 60, max_drawdown: 40, max_drawdown_pct: 3.6, sharpe: 1, sortino: 1, win_rate: 0.5,
  trades: 0, winning_trades: 0, losing_trades: 0, profit_factor: null, avg_win: null, avg_loss: null, expectancy: 0, fees_total: 0, orders: 0, fills: 0, open_position: null, bars: 100,
  period_start: periodStart, period_end: periodEnd, ratio_method: "x",
};
const job = {
  id: RUN_ID, name: "export run", source: "compiled", strategy_id: STRATEGY_ID, strategy_version: 1, code_sha256: "a".repeat(64), state: "completed", phase: "done", progress: 1, error: null,
  created_at: now, finished_at: now, params: { trace: { snapshot_bars: 5, full: false, cap_rows: 200000 } }, summary,
};
const run: MockBacktest = {
  job,
  result: {
    status: "completed", summary, trades: [], orders: [], bars: [], bars_downsampled: false, markers: [],
    equity: [{ t: 1_760_000_000, v: 1000 }, { t: 1_760_000_600, v: 1060 }],
    meta: { instrument_id: "BTCUSDT-LINEAR.BYBIT", bar_type: "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL", elapsed_secs: 1, code_sha256: "a".repeat(64) },
  },
};

const BUNDLE = { format: "zevs-backtest-export", format_version: 1, backtest: { id: RUN_ID }, trace: { available: true, snapshots: [] } };

test("Download results (JSON) saves the export under the server's file name", async ({ page }) => {
  await mockApi(page);
  await mockBacktests(page, [run]);
  const calls: string[] = [];
  await page.route("**/api/backtests/*/export", (route: Route) => {
    calls.push(route.request().url());
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: { "Content-Disposition": `attachment; filename="e2e-strategy-${RUN_ID}.backtest.json"` },
      body: JSON.stringify(BUNDLE),
    });
  });
  await page.goto(`/backtest?id=${RUN_ID}`);
  const button = page.getByTestId("download-results");
  await expect(button).toBeEnabled();
  const [download] = await Promise.all([page.waitForEvent("download"), button.click()]);
  expect(download.suggestedFilename()).toBe(`e2e-strategy-${RUN_ID}.backtest.json`);
  const stream = await download.createReadStream();
  const chunks: Buffer[] = [];
  for await (const c of stream) chunks.push(c as Buffer);
  expect(JSON.parse(Buffer.concat(chunks).toString())).toEqual(BUNDLE);
  expect(calls).toHaveLength(1);
  expect(new URL(calls[0]).pathname).toBe(`/api/backtests/${RUN_ID}/export`);
  await expect(page.getByText(`saved e2e-strategy-${RUN_ID}.backtest.json`)).toBeVisible();
});

test("a failed download shows the error and keeps the button", async ({ page }) => {
  await mockApi(page);
  await mockBacktests(page, [run]);
  await page.route("**/api/backtests/*/export", (route) =>
    route.fulfill({ status: 410, contentType: "application/json", body: JSON.stringify({ error: "result_gone", message: "the result file is no longer available" }) }),
  );
  await page.goto(`/backtest?id=${RUN_ID}`);
  await page.getByTestId("download-results").click();
  await expect(page.getByRole("alert").filter({ hasText: "Download failed" })).toContainText("result_gone");
  await expect(page.getByTestId("download-results")).toBeEnabled();
});

// ---- the form

const series = {
  bar_type: "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL", instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", price_type: "LAST", aggregation_source: "EXTERNAL",
  start: "2026-11-04T10:00:00Z", end: "2026-11-04T15:00:00Z", segments: [{ start: "2026-11-04T10:00:00Z", end: "2026-11-04T15:00:00Z" }], rows: 300,
};
const strategy = { id: STRATEGY_ID, name: "e2e strategy", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", places_orders: true };

async function mockForm(page: Page): Promise<Record<string, unknown>[]> {
  await mockApi(page);
  const posted: Record<string, unknown>[] = [];
  const reply = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/data/catalog")
        return reply(route, { instruments: [{ instrument_id: "BTCUSDT-LINEAR.BYBIT", type: "CryptoPerpetual", price_precision: 2, size_precision: 3, base_currency: "BTC", quote_currency: "USDT" }], bar_types: [series] });
      if (path === "/strategies") return reply(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return reply(route, { versions: [{ version: 1, graph_sha256: "b".repeat(64), code_sha256: "a".repeat(64), compile_ok: true, created_at: now, note: null }] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`)
        return reply(route, { strategy_id: STRATEGY_ID, version: 1, graph: { schema_version: 1, name: "x", nodes: [], edges: [] }, compile_ok: true, errors: [], warnings: [], info: { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", warmup_bars: 30 }, created_at: now, note: null });
      if (path === "/backtests") return reply(route, { backtests: [] });
      if (path === `/backtests/${RUN_ID}`) return reply(route, { ...job, state: "queued", summary: null });
    }
    if (req.method() === "POST" && path === "/backtests/preflight") return reply(route, { warnings: [] });
    if (req.method() === "POST" && path === "/backtests") {
      posted.push(req.postDataJSON() as Record<string, unknown>);
      return reply(route, { ...job, state: "queued", summary: null }, 202);
    }
    return route.fallback();
  });
  return posted;
}

test("the form posts the block-snapshot settings and validates them", async ({ page }) => {
  const posted = await mockForm(page);
  await page.goto(`/backtest?strategy=${STRATEGY_ID}&version=1`);
  const bars = page.getByLabel("Bars before each trade in the block snapshots");
  const full = page.getByLabel("Record every block on every bar (full trace)");
  const runButton = page.getByRole("button", { name: "Run backtest" });
  await expect(bars).toHaveValue("5");
  await expect(full).not.toBeChecked();
  await expect(page.getByTestId("trace-options")).toContainText("200,000 bars or 12 MB");
  await expect(runButton).toBeEnabled();

  // invalid values block the run and say why
  for (const bad of ["51", "-1", "2.5", ""]) {
    await bars.fill(bad);
    await expect(runButton).toBeDisabled();
    await expect(page.getByText("Bars before each trade must be a whole number from 0 to 50.")).toBeVisible();
  }

  // defaults: nothing is sent
  await bars.fill("5");
  await runButton.click();
  await expect.poll(() => posted.length).toBe(1);
  expect(posted[0]).not.toHaveProperty("trace");

  // changed values are posted
  await page.goto(`/backtest?strategy=${STRATEGY_ID}&version=1`);
  await page.getByLabel("Bars before each trade in the block snapshots").fill("12");
  await page.getByLabel("Record every block on every bar (full trace)").check();
  await page.getByRole("button", { name: "Run backtest" }).click();
  await expect.poll(() => posted.length).toBe(2);
  expect(posted[1].trace).toEqual({ snapshot_bars: 12, full: true });

  // the full trace alone, with the default number of bars
  await page.goto(`/backtest?strategy=${STRATEGY_ID}&version=1`);
  await page.getByLabel("Record every block on every bar (full trace)").check();
  await page.getByRole("button", { name: "Run backtest" }).click();
  await expect.poll(() => posted.length).toBe(3);
  expect(posted[2].trace).toEqual({ snapshot_bars: 5, full: true });
});

test("custom code has no block settings", async ({ page }) => {
  await mockForm(page);
  await page.goto(`/backtest?strategy=${STRATEGY_ID}&version=1`);
  await expect(page.getByTestId("trace-options")).toBeVisible();
  await page.getByRole("button", { name: "Custom code" }).click();
  await expect(page.getByTestId("trace-options")).toHaveCount(0);
});
