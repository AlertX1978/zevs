// Patch D64: the backtest mode (Fast / Realistic) on the Backtest page and the MARK price series on the Data page. /api is mocked.
//  - the page opens on Realistic with one sentence per mode; the three basis point fields (1, 5, 0) and their hint show in Realistic only
//  - a bad value blocks Run with a message; the request carries mode (and slippage_bps for Realistic only)
//  - the run list and the result show the mode; a Realistic result shows the slippage used, the exits on the mark price and the mark warnings
//  - the phase downloading_data comes first with its progress; a refusal / failure is shown as plain text
//  - the Data page labels MARK series, Update of a MARK series asks for price_type MARK, and no strategy picker offers a MARK series

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const JOB_ID = "77777777-7777-4777-8777-777777777777";
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const strategy = { id: STRATEGY_ID, name: "mark test", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: true };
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
  created_at: now,
  note: null,
};
const versionRows = { versions: [{ version: 1, graph_sha256: "b".repeat(64), code_sha256: "a".repeat(64), compile_ok: true, created_at: now, note: null }] };
const bar = (instrument: string, priceType: "LAST" | "MARK") => ({
  bar_type: `${instrument}-1-MINUTE-${priceType}-EXTERNAL`,
  instrument_id: instrument,
  interval: "1-MINUTE",
  price_type: priceType,
  ...(priceType === "MARK" ? { label: "Mark price (used by Realistic backtests, not a strategy series)" } : {}),
  aggregation_source: "EXTERNAL",
  start: "2026-10-01T00:00:00Z",
  end: "2026-11-04T00:00:00Z",
  segments: [{ start: "2026-10-01T00:00:00Z", end: "2026-11-04T00:00:00Z" }],
  rows: priceType === "MARK" ? 77777 : 48000,
});
const instruments = [BTC, ETH].map((i) => ({ instrument_id: i, type: "CryptoPerpetual", price_precision: 2, size_precision: 3, base_currency: i.slice(0, 3), quote_currency: "USDT" }));
const summary = {
  starting_balance: 1000, ending_equity: 1010, net_pnl: 10, return_pct: 1, realized_pnl: 10, max_drawdown: 5, max_drawdown_pct: 0.5, sharpe: 1, sortino: 1, win_rate: 1, trades: 1, winning_trades: 1, losing_trades: 0,
  profit_factor: null, avg_win: 10, avg_loss: null, expectancy: 10, fees_total: 0.1, orders: 2, fills: 2, open_position: null, bars: 100, period_start: "2026-10-09T08:54:00.000Z", period_end: "2026-10-09T12:00:00.000Z", ratio_method: "x",
};
const job = (over: Record<string, unknown> = {}) => ({ id: JOB_ID, name: "x", state: "running", phase: "running", progress: 0.3, params: {}, created_at: now, finished_at: null, error: null, summary: null, source: "compiled", strategy_id: STRATEGY_ID, strategy_version: 1, code_sha256: null, mode: "realistic", slippage_bps: { candle_close: 1, stop: 5, target: 0 }, ...over });

interface Seen {
  preflights: Record<string, unknown>[];
  runs: Record<string, unknown>[];
}
interface Script {
  create?: () => { status?: number; body: unknown };
  job?: () => Record<string, unknown>;
  result?: Record<string, unknown>;
  list?: Record<string, unknown>[];
  catalog?: Record<string, unknown>[];
}

async function mockRun(page: Page, script: Script = {}): Promise<Seen> {
  await mockApi(page);
  const seen: Seen = { preflights: [], runs: [] };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    const method = req.method();
    if (method === "GET" && path === "/data/catalog") return ok(route, { instruments, bar_types: script.catalog ?? [bar(BTC, "LAST"), bar(BTC, "MARK"), bar(ETH, "MARK")] });
    if (method === "GET" && path === "/strategies") return ok(route, { strategies: [strategy] });
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, versionRows);
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    if (method === "GET" && path === "/backtests") return ok(route, { backtests: script.list ?? [] });
    if (method === "POST" && path === "/coverage/check") return ok(route, { purpose: "backtest", instrument_id: BTC, applicable: true, native_warmup: false, series: [], missing_total_bars: 0, missing_series: 0, estimated_requests: 0, auto_download: false, auto_download_max_klines: 2000, complete: true });
    if (method === "POST" && path === "/backtests/preflight") {
      seen.preflights.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { warnings: [], checked: true });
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
const modeGroup = (page: Page) => page.getByRole("group", { name: "Backtest mode" });
const field = (page: Page, name: string) => page.getByRole("textbox", { name, exact: true });

test("the page opens on Realistic with its sentence and the three basis point fields", async ({ page }) => {
  await mockRun(page);
  await expect(modeGroup(page).getByRole("button", { name: "Realistic" })).toHaveAttribute("aria-pressed", "true");
  await expect(modeGroup(page).getByRole("button", { name: "Fast" })).toHaveAttribute("aria-pressed", "false");
  await expect(page.getByTestId("mode-sentence")).toHaveText(
    "Stop loss and take profit follow the Bybit mark price, as the live node does, and orders fill a little against you. Slower, and it downloads mark price data the first time.",
  );
  await expect(field(page, "Orders at candle close")).toHaveValue("1");
  await expect(field(page, "Stop exits")).toHaveValue("5");
  await expect(field(page, "Target exits")).toHaveValue("0");
  await expect(page.getByTestId("bps-fields").getByText("1 bp = 0.01 %")).toHaveCount(3);
  // the old probability control is hidden in Realistic
  await page.getByRole("button", { name: /Fill model/ }).click();
  await expect(page.getByText("Slippage probability")).toHaveCount(0);
  await expect(page.getByText("Random seed")).toBeVisible();
});

test("Fast hides the fields, shows its sentence and brings back the probability control", async ({ page }) => {
  await mockRun(page);
  await modeGroup(page).getByRole("button", { name: "Fast" }).click();
  await expect(page.getByTestId("mode-sentence")).toHaveText("Stop loss and take profit fill at their price the moment a candle touches it. Quickest.");
  await expect(page.getByTestId("bps-fields")).toHaveCount(0);
  await expect(field(page, "Stop exits")).toHaveCount(0);
  await page.getByRole("button", { name: /Fill model/ }).click();
  await expect(page.getByText("Slippage probability")).toBeVisible();
  await modeGroup(page).getByRole("button", { name: "Realistic" }).click();
  await expect(page.getByTestId("bps-fields")).toBeVisible();
  await expect(page.getByText("Slippage probability")).toHaveCount(0);
});

test("a bad value blocks Run with a message and a good one frees it", async ({ page }) => {
  await mockRun(page);
  await expect(runButton(page)).toBeEnabled();
  await field(page, "Stop exits").fill("150");
  await expect(runButton(page)).toBeDisabled();
  await expect(page.getByText("Stop exits cannot be more than 100 basis points.")).toBeVisible();
  await field(page, "Stop exits").fill("5");
  await field(page, "Target exits").fill("-1");
  await expect(runButton(page)).toBeDisabled();
  await expect(page.getByText("Target exits cannot be negative. A target exit never fills better than its price.")).toBeVisible();
  await field(page, "Target exits").fill("");
  await expect(page.getByText("Target exits must be a number from 0 to 100.")).toBeVisible();
  await field(page, "Target exits").fill("2.5");
  await expect(runButton(page)).toBeEnabled();
  // Fast ignores the Realistic fields
  await field(page, "Orders at candle close").fill("abc");
  await expect(runButton(page)).toBeDisabled();
  await modeGroup(page).getByRole("button", { name: "Fast" }).click();
  await expect(runButton(page)).toBeEnabled();
});

test("the request carries mode and slippage_bps for Realistic", async ({ page }) => {
  const seen = await mockRun(page);
  await field(page, "Orders at candle close").fill("2");
  await field(page, "Stop exits").fill("7.5");
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.runs[0]).toMatchObject({ mode: "realistic", slippage_bps: { candle_close: 2, stop: 7.5, target: 0 } });
  expect(seen.preflights[0]).toMatchObject({ mode: "realistic", slippage_bps: { candle_close: 2, stop: 7.5, target: 0 } });
});

test("the request of a Fast run has mode fast and no slippage_bps", async ({ page }) => {
  const seen = await mockRun(page);
  await modeGroup(page).getByRole("button", { name: "Fast" }).click();
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.runs[0].mode).toBe("fast");
  expect(seen.runs[0]).not.toHaveProperty("slippage_bps");
  expect(seen.preflights[0].mode).toBe("fast");
  expect(seen.preflights[0]).not.toHaveProperty("slippage_bps");
});

test("the run list shows the mode of every run, Fast when the API sends none", async ({ page }) => {
  const a = job({ id: "aaaaaaaa-1111-4111-8111-111111111111", name: "real run", state: "completed", phase: "finished", progress: 1, created_at: now + 2, mode: "realistic" });
  const b = job({ id: "bbbbbbbb-1111-4111-8111-111111111111", name: "fast run", state: "completed", phase: "finished", progress: 1, created_at: now + 1, mode: "fast", slippage_bps: null });
  const c = { ...job({ id: "cccccccc-1111-4111-8111-111111111111", name: "old run", state: "completed", phase: "finished", progress: 1, created_at: now }) } as Record<string, unknown>;
  delete c.mode;
  delete c.slippage_bps;
  await mockRun(page, { list: [a, b, c] });
  const rows = page.locator("table.tbl").filter({ hasText: "Max DD" }).locator("tbody tr");
  await expect(rows).toHaveCount(3);
  await expect(rows.filter({ hasText: "real run" })).toContainText("Realistic");
  await expect(rows.filter({ hasText: "fast run" })).toContainText("Fast");
  await expect(rows.filter({ hasText: "old run" })).toContainText("Fast");
  await expect(rows.filter({ hasText: "old run" })).not.toContainText("Realistic");
});

test("a Realistic result shows the mode, the slippage used, the mark exits and the mark warnings", async ({ page }) => {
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
        { severity: "warning", code: "mark_data_holes", message: "The mark price data has 2 gaps (14 minutes). Exits in those minutes used the candle." },
        { severity: "info", code: "exit_level_unknown", message: "1 exit had no known stop or target level." },
        { severity: "warning", code: "other_warning", message: "something unrelated" },
      ],
      meta: {
        instrument_id: BTC,
        bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`,
        elapsed_secs: 3.2,
        code_sha256: "a".repeat(64),
        mode: "realistic",
        slippage_bps: { candle_close: 1, stop: 5, target: 0 },
        realistic: { mark_minutes: 4000, mark_candles: 4000, mark_holes: 2, mark_hole_minutes: 14, first_holes: [{ from: "2026-10-09T09:00:00Z", to: "2026-10-09T09:07:00Z", minutes: 7 }], exits_on_mark: 12, exits_without_level: 1, entries: 15, candle_exits: 3 },
      },
    },
  });
  await runButton(page).click();
  await expect(page.getByTestId("result-mode")).toHaveText("Realistic");
  await expect(page.getByTestId("realistic-slippage")).toHaveText("Slippage used: candle close 1 bp, stop 5 bp, target 0 bp");
  await expect(page.getByTestId("realistic-exits")).toContainText("12 exits judged on the mark price");
  await expect(page.getByTestId("realistic-exits")).toContainText("1 exit without a known stop or target level");
  await expect(page.getByTestId("realistic-warning-mark_data_holes")).toContainText("2 gaps (14 minutes)");
  await expect(page.getByTestId("realistic-warning-exit_level_unknown")).toContainText("no known stop or target level");
  await expect(page.getByText("something unrelated")).toHaveCount(0);
});

test("a Realistic result of custom code, a gap and a sub-minute run shows those warnings too", async ({ page }) => {
  const done = job({ state: "completed", phase: "finished", progress: 1, finished_at: now, summary, source: "custom", strategy_id: null, strategy_version: null });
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
        { severity: "warning", code: "realistic_custom_code", message: "This is custom code. Its stop loss and take profit are judged on the mark price only if the code reads it." },
        { severity: "warning", code: "stop_gap_exits", message: "3 stop exits were priced from the mark after a gap." },
        { severity: "warning", code: "realistic_sub_minute", message: "One-minute marks cannot model a sub-minute path." },
        { severity: "warning", code: "guarded_series_holes", message: "The 1-HOUR series has 1 of 119 candles missing." },
      ],
      meta: {
        instrument_id: BTC,
        bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`,
        elapsed_secs: 1,
        code_sha256: "a".repeat(64),
        mode: "realistic",
        slippage_bps: { candle_close: 1, stop: 5, target: 0 },
        realistic: { mark_minutes: 100, mark_candles: 100, mark_holes: 0, mark_hole_minutes: 0, exits_on_mark: 0, exits_without_level: 0, gap_exits: 3, entries: 4, candle_exits: 4 },
      },
    },
  });
  await runButton(page).click();
  await expect(page.getByTestId("realistic-warning-realistic_custom_code")).toContainText("custom code");
  await expect(page.getByTestId("realistic-warning-stop_gap_exits")).toContainText("after a gap");
  await expect(page.getByTestId("realistic-warning-realistic_sub_minute")).toContainText("sub-minute");
  await expect(page.getByTestId("realistic-warning-guarded_series_holes")).toContainText("1 of 119");
  await expect(page.getByTestId("realistic-exits")).toContainText("3 stop exits priced from the mark price after a gap");
});

test("a Fast result with a data guard warning shows it", async ({ page }) => {
  const done = job({ state: "completed", phase: "finished", progress: 1, finished_at: now, summary, mode: "fast", slippage_bps: null });
  await mockRun(page, {
    create: () => ({ status: 202, body: done }),
    job: () => done,
    result: {
      status: "completed", summary, equity: [], bars: [], bars_downsampled: false, markers: [], trades: [], orders: [],
      warnings: [{ severity: "warning", code: "guarded_series_holes", message: "The 1-HOUR series has 2 of 200 candles missing." }],
      meta: { instrument_id: BTC, bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`, elapsed_secs: 1, code_sha256: "a".repeat(64), mode: "fast" },
    },
  });
  await modeGroup(page).getByRole("button", { name: "Fast" }).click();
  await runButton(page).click();
  await expect(page.getByTestId("realistic-warning-guarded_series_holes")).toContainText("2 of 200");
});

test("a period over 270 days blocks Realistic with a message and Last 270 days fixes it; Fast has no limit", async ({ page }) => {
  const long = { ...bar(BTC, "LAST"), start: "2025-01-01T00:00:00Z", end: "2026-11-04T00:00:00Z", segments: [{ start: "2025-01-01T00:00:00Z", end: "2026-11-04T00:00:00Z" }] };
  const seen = await mockRun(page, { catalog: [long] });
  await page.getByRole("button", { name: "Full range" }).click();
  await expect(page.getByText(/Realistic mode holds at most 270 days and this period is 672\./)).toBeVisible();
  await expect(runButton(page)).toBeDisabled();
  await page.getByRole("button", { name: "Last 270 days" }).click();
  await expect(page.getByText(/holds at most 270 days/)).toHaveCount(0);
  await expect(runButton(page)).toBeEnabled();
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  const days = (Date.parse(String(seen.runs[0].end)) - Date.parse(String(seen.runs[0].start))) / 86400e3;
  expect(days).toBeLessThanOrEqual(270);
  // Fast: the same long period is fine and the 270 days action is gone
  await page.getByRole("button", { name: "Full range" }).click();
  await modeGroup(page).getByRole("button", { name: "Fast" }).click();
  await expect(page.getByText(/holds at most 270 days/)).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Last 270 days" })).toHaveCount(0);
  await expect(runButton(page)).toBeEnabled();
});

test("a Fast result shows the Fast badge and nothing extra", async ({ page }) => {
  const done = job({ state: "completed", phase: "finished", progress: 1, finished_at: now, summary, mode: "fast", slippage_bps: null });
  await mockRun(page, {
    create: () => ({ status: 202, body: done }),
    job: () => done,
    result: { status: "completed", summary, equity: [], bars: [], bars_downsampled: false, markers: [], trades: [], orders: [], warnings: [], meta: { instrument_id: BTC, bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`, elapsed_secs: 1, code_sha256: "a".repeat(64) } },
  });
  await modeGroup(page).getByRole("button", { name: "Fast" }).click();
  await runButton(page).click();
  await expect(page.getByTestId("result-mode")).toHaveText("Fast");
  await expect(page.getByTestId("realistic-details")).toHaveCount(0);
});

test("the downloading_data phase comes first, with its label and progress", async ({ page }) => {
  let j = job({ phase: "downloading_data", progress: 0.42, state: "queued" });
  await mockRun(page, { create: () => ({ status: 202, body: j }), job: () => j });
  await runButton(page).click();
  const label = page.getByTestId("job-phase-label");
  await expect(label).toHaveText("Downloading mark price and candle data 42 %");
  const steps = page.locator(".row.wrap.mono", { hasText: "downloading data" });
  await expect(steps).toContainText("› downloading data");
  await expect(steps).not.toContainText("✓");
  await expect(steps).toContainText("· queued");
  j = job({ phase: "downloading_data", progress: 0.9, state: "running" });
  await expect(label).toHaveText("Downloading mark price and candle data 90 %");
  j = job({ phase: "running", progress: 0.1 });
  await expect(label).toHaveCount(0);
  await expect(page.locator(".row.wrap.mono", { hasText: "running" })).not.toContainText("downloading data");
});

test("a refusal of Realistic mode is shown as plain text", async ({ page }) => {
  await mockRun(page, {
    create: () => ({ status: 422, body: { error: "realistic_not_possible", message: "Realistic mode needs a mark price for this coin and at most 270 days. Use Fast, or a shorter period." } }),
  });
  await runButton(page).click();
  await expect(page.getByText("Realistic mode needs a mark price for this coin and at most 270 days.")).toBeVisible();
});

test("a failed Realistic job shows the API message", async ({ page }) => {
  const failed = job({ state: "failed", phase: "downloading_data", progress: 0.2, error: "Bybit gave no mark price data for this coin." });
  await mockRun(page, { create: () => ({ status: 202, body: failed }), job: () => failed });
  await runButton(page).click();
  await expect(page.getByText("Bybit gave no mark price data for this coin.")).toBeVisible();
});

test("no Backtest bar type list offers a MARK series", async ({ page }) => {
  await mockRun(page);
  // ETH has only a MARK series: it is not offered at all; BTC offers its LAST series only
  const instrumentOptions = page.locator("select.select").nth(2).locator("option");
  await expect(instrumentOptions).toHaveCount(1);
  await expect(instrumentOptions.first()).toHaveText(BTC);
  const barOptions = page.locator("option", { hasText: "bars" });
  await expect(barOptions).toHaveCount(1);
  expect((await barOptions.first().textContent())?.replace(/[,\s ]/g, "")).toBe("1-MINUTE·48000bars");
});

test("the Data page labels the MARK series and Update of it asks for price_type MARK", async ({ page }) => {
  await mockApi(page);
  const posts: Record<string, unknown>[] = [];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET" && path === "/data/catalog") return ok(route, { instruments, bar_types: [bar(BTC, "LAST"), bar(BTC, "MARK")] });
    if (req.method() === "GET" && path === "/data/jobs") return ok(route, { jobs: [] });
    if (req.method() === "GET" && path === "/data/recording") return ok(route, { node_recording: { enabled: false }, recorder: { alive: true, bar_types: {} }, streams: [], note: "" });
    if (req.method() === "POST" && path === "/data/download") {
      posts.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { id: "dl-1", state: "queued", created_at: now }, 202);
    }
    return route.fallback();
  });
  await page.goto("/data");
  const rows = page.locator("table.tbl").filter({ hasText: "Coverage" }).locator("tbody tr");
  await expect(rows).toHaveCount(2);
  const markRow = rows.filter({ hasText: "Mark price" });
  const lastRow = rows.filter({ hasNotText: "Mark price" });
  await expect(markRow).toHaveCount(1);
  await expect(markRow.getByTestId("mark-series-label")).toHaveText("Mark price (used by Realistic backtests, not a strategy series)");
  await expect(lastRow.getByTestId("mark-series-label")).toHaveCount(0);
  await expect(lastRow.getByRole("link", { name: "Backtest" })).toBeVisible();
  await expect(markRow.getByRole("link", { name: "Backtest" })).toHaveCount(0);
  // Update of the LAST row: the body has no price_type
  await lastRow.getByRole("button", { name: "Update" }).click();
  await expect(page.getByTestId("mark-download-note")).toHaveCount(0);
  await page.getByRole("button", { name: "Start download" }).click();
  await expect.poll(() => posts.length).toBe(1);
  expect(posts[0]).not.toHaveProperty("price_type");
  // Update of the MARK row: price_type MARK, 1-MINUTE
  await markRow.getByRole("button", { name: "Update" }).click();
  await expect(page.getByTestId("mark-download-note")).toBeVisible();
  await page.getByRole("button", { name: "Start download" }).click();
  await expect.poll(() => posts.length).toBe(2);
  expect(posts[1]).toMatchObject({ symbols: ["BTCUSDT"], product: "LINEAR", interval: "1-MINUTE", price_type: "MARK" });
  // changing the form goes back to normal bars
  await markRow.getByRole("button", { name: "Update" }).click();
  await expect(page.getByTestId("mark-download-note")).toBeVisible();
  await page.locator("select.select").nth(1).selectOption("5-MINUTE");
  await expect(page.getByTestId("mark-download-note")).toHaveCount(0);
});


// ---- Patch D66: funding payments, resting limit orders -------------------------------------------------------------------

const switches = (page: Page) => page.getByTestId("realistic-switches");
const fundingGroup = (page: Page) => page.getByRole("group", { name: "Funding payments", exact: true });
const limitGroup = (page: Page) => page.getByRole("group", { name: "Limit orders fill", exact: true });

test("D66: Realistic has Funding payments on and Limit orders fill through the price, one sentence each", async ({ page }) => {
  await mockRun(page);
  await expect(switches(page)).toBeVisible();
  await expect(fundingGroup(page).getByRole("button", { name: "On" })).toHaveAttribute("aria-pressed", "true");
  await expect(fundingGroup(page).getByRole("button", { name: "Off" })).toHaveAttribute("aria-pressed", "false");
  await expect(page.getByTestId("funding-sentence")).toHaveText("Perpetual contracts pay or receive funding every few hours. It is counted as a cost, from Bybit's funding history.");
  await expect(limitGroup(page).getByRole("button", { name: "When the price trades through" })).toHaveAttribute("aria-pressed", "true");
  await expect(limitGroup(page).getByRole("button", { name: "On touch" })).toHaveAttribute("aria-pressed", "false");
  await expect(page.getByTestId("limit-sentence")).toHaveText("A resting limit order fills only when the price goes past it by one tick. A candle cannot show the queue, so a touch is not enough.");
  // the sentences follow the switches
  await fundingGroup(page).getByRole("button", { name: "Off" }).click();
  await expect(page.getByTestId("funding-sentence")).toHaveText("Funding is not counted.");
  await limitGroup(page).getByRole("button", { name: "On touch" }).click();
  await expect(page.getByTestId("limit-sentence")).toContainText("as soon as a candle touches its price");
});

test("D66: Fast hides the two switches", async ({ page }) => {
  await mockRun(page);
  await modeGroup(page).getByRole("button", { name: "Fast" }).click();
  await expect(switches(page)).toHaveCount(0);
  await modeGroup(page).getByRole("button", { name: "Realistic" }).click();
  await expect(switches(page)).toBeVisible();
});

test("D66: the request carries funding and limit_fill for Realistic", async ({ page }) => {
  const seen = await mockRun(page);
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.runs[0]).toMatchObject({ mode: "realistic", funding: true, limit_fill: "through" });
  expect(seen.preflights[0]).toMatchObject({ funding: true, limit_fill: "through" });
});

test("D66: the switches are sent as chosen", async ({ page }) => {
  const seen = await mockRun(page);
  await fundingGroup(page).getByRole("button", { name: "Off" }).click();
  await limitGroup(page).getByRole("button", { name: "On touch" }).click();
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.runs[0]).toMatchObject({ mode: "realistic", funding: false, limit_fill: "touch" });
});

test("D66: a Fast run sends neither switch", async ({ page }) => {
  const seen = await mockRun(page);
  await fundingGroup(page).getByRole("button", { name: "Off" }).click();
  await modeGroup(page).getByRole("button", { name: "Fast" }).click();
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.runs[0]).not.toHaveProperty("funding");
  expect(seen.runs[0]).not.toHaveProperty("limit_fill");
  expect(seen.preflights[0]).not.toHaveProperty("funding");
});

const fundingTrade = (id: string, funding: number | undefined) => ({
  id,
  side: "LONG",
  qty: 0.1,
  entry_time: "2026-10-09T09:00:00.000Z",
  entry_price: 100,
  exit_time: "2026-10-09T10:00:00.000Z",
  exit_price: 101,
  pnl: 0.1,
  return_pct: 1,
  fees: 0.01,
  duration_s: 3600,
  ...(funding === undefined ? {} : { funding }),
});

const metaOf = (realistic: Record<string, unknown>) => ({
  instrument_id: BTC,
  bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`,
  elapsed_secs: 1,
  code_sha256: "a".repeat(64),
  mode: "realistic",
  slippage_bps: { candle_close: 1, stop: 5, target: 0 },
  realistic,
});

async function runWithResult(page: Page, doc: Record<string, unknown>, summaryOver: Record<string, unknown> = {}) {
  const sum = { ...summary, ...summaryOver };
  const done = job({ state: "completed", phase: "finished", progress: 1, finished_at: now, summary: sum });
  await mockRun(page, {
    create: () => ({ status: 202, body: done }),
    job: () => done,
    result: { status: "completed", summary: sum, equity: [], bars: [], bars_downsampled: false, markers: [], trades: [], orders: [], warnings: [], meta: metaOf({ exits_on_mark: 1 }), ...doc },
  });
  await runButton(page).click();
  await expect(page.getByTestId("result-mode")).toHaveText("Realistic");
}

test("D66: a result with funding shows the total, the line, and a Funding column in the trades table", async ({ page }) => {
  await runWithResult(
    page,
    {
      trades: [fundingTrade("1", -1.25), fundingTrade("2", 0.5)],
      meta: metaOf({ exits_on_mark: 1, applied: ["funding"], funding: { requested: true, applied: true, payments: 3, total: -0.75 } }),
    },
    { funding_total: -0.75, net_pnl: 9.25, net_pnl_before_funding: 10 },
  );
  await expect(page.getByTestId("realistic-funding")).toHaveText("Funding counted: 3 payments, -0.75 USDT in all.");
  await expect(page.getByText("Net PnL before funding")).toBeVisible();
  await expect(page.getByText("Net PnL (after funding)")).toBeVisible();
  await expect(page.getByText("realised +10.00 before funding")).toBeVisible();
  await page.getByRole("tab", { name: /^Trades/ }).click();
  await expect(page.getByTestId("before-funding-legend")).toContainText("before funding");
  await expect(page.getByRole("columnheader", { name: "Funding" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "-1.250" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "+0.500" })).toBeVisible();
});

test("D66: a result without funding has no Funding column and no funding line", async ({ page }) => {
  await runWithResult(page, { trades: [fundingTrade("1", undefined)] });
  await expect(page.getByTestId("realistic-funding")).toHaveCount(0);
  await expect(page.getByText("Net PnL (after funding)")).toHaveCount(0);
  await page.getByRole("tab", { name: /^Trades/ }).click();
  await expect(page.getByTestId("before-funding-legend")).toHaveCount(0);
  await expect(page.getByRole("columnheader", { name: "Funding" })).toHaveCount(0);
});

test("D66: funding asked for but not counted is never shown as counted", async ({ page }) => {
  await runWithResult(page, { meta: metaOf({ exits_on_mark: 1, applied: [], funding: { requested: true, applied: false, reason: "x" } }) });
  await expect(page.getByTestId("realistic-funding")).toHaveText("Funding was asked for but not counted in this result.");
  await expect(page.getByText("Net PnL before funding")).toHaveCount(0);
});

test("D66: limit orders touched but not filled and the new warnings are shown", async ({ page }) => {
  await runWithResult(page, {
    warnings: [
      { severity: "warning", code: "limit_touched_unfilled", message: "2 limit order(s) were touched by the price but not filled." },
      { severity: "warning", code: "funding_not_counted", message: "Funding is not counted for the part of the period the funding data does not cover." },
      { severity: "warning", code: "backtester_older", message: "The backtester that ran this job is older than the lab and did NOT apply: funding payments." },
    ],
    meta: metaOf({ exits_on_mark: 1, limit_fill: "through", limit_touches: 3, limit_touched_unfilled: 2, stop_entries: 1 }),
  });
  await expect(page.getByTestId("realistic-exits")).toContainText("2 limit orders touched by the price but not filled");
  await expect(page.getByTestId("realistic-exits")).toContainText("1 stop entry priced with the stop slippage");
  await expect(page.getByTestId("realistic-warning-limit_touched_unfilled")).toContainText("2 limit order(s) were touched");
  await expect(page.getByTestId("realistic-warning-funding_not_counted")).toContainText("Funding is not counted");
  await expect(page.getByTestId("realistic-warning-backtester_older")).toContainText("did NOT apply");
});

test("D80: refused orders, a position left open and an account below zero are warnings of any result", async ({ page }) => {
  await runWithResult(page, {
    warnings: [
      { severity: "warning", code: "orders_refused", message: "31,204 orders were refused by the trading rules of the test, not for lack of margin. Most often QUANTITY_EXCEEDS_MAXIMUM (31,204 times): the order was bigger than the largest order the instrument allows." },
      { severity: "warning", code: "open_position_close_refused", message: "A position of 174,900 was still open at the end, and 31,204 orders were refused when the strategy tried to close it. The result does not show a real close." },
      { severity: "warning", code: "equity_below_zero", message: "The account went below zero (lowest -12,480.00, at the end -12,480.00). A real account would have been closed out before that, so the result is not a real one." },
      { severity: "warning", code: "other_warning", message: "something unrelated" },
    ],
  });
  await expect(page.getByTestId("realistic-warning-orders_refused")).toContainText("31,204 orders were refused");
  await expect(page.getByTestId("realistic-warning-orders_refused")).toContainText("QUANTITY_EXCEEDS_MAXIMUM");
  await expect(page.getByTestId("realistic-warning-open_position_close_refused")).toContainText("174,900 was still open at the end");
  await expect(page.getByTestId("realistic-warning-equity_below_zero")).toContainText("went below zero");
  await expect(page.getByText("something unrelated")).toHaveCount(0);
});

// ---- every figure after funding --------------------------------------------------------------------------
test("a result with every figure after funding says so, and each trade still shows the figure before it", async ({ page }) => {
  await runWithResult(
    page,
    {
      trades: [{ ...fundingTrade("1", -1.5), pnl: -0.3, pnl_before_funding: 1.2 }],
      meta: metaOf({ exits_on_mark: 1, applied: ["funding"], funding: { requested: true, applied: true, payments: 1, total: -1.5 } }),
    },
    { funding_total: -1.5, net_pnl: -0.3, net_pnl_before_funding: 1.2, realized_pnl: -0.3, realized_pnl_before_funding: 1.2, win_rate: 0, winning_trades: 0, losing_trades: 1, figures_after_funding: true },
  );
  await expect(page.getByText("Net PnL (after funding)")).toBeVisible();
  await expect(page.getByText("realised -0.30 after funding")).toBeVisible();
  await expect(page.getByText("before funding", { exact: false }).filter({ hasText: "realised" })).toHaveCount(0);
  await expect(page.getByTestId("side-kpis")).toContainText("net of commissions and funding");
  await page.getByRole("tab", { name: /^Trades/ }).click();
  await expect(page.getByTestId("after-funding-legend")).toContainText("are after funding");
  await expect(page.getByTestId("before-funding-legend")).toHaveCount(0);
  await expect(page.getByRole("columnheader", { name: "Before funding" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "-0.300" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "+1.200" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "-1.500" })).toBeVisible();
  await page.getByRole("tab", { name: "Engine stats" }).click();
  await expect(page.getByTestId("engine-stats-note")).toContainText("do not include funding");
});

test("a result stored before that change never says that its trade figures are after funding", async ({ page }) => {
  await runWithResult(
    page,
    { trades: [fundingTrade("1", -1.25)], meta: metaOf({ exits_on_mark: 1, applied: ["funding"], funding: { requested: true, applied: true, payments: 1, total: -1.25 } }) },
    { funding_total: -1.25, net_pnl: 8.75, net_pnl_before_funding: 10 },
  );
  await expect(page.getByText("realised +10.00 before funding")).toBeVisible();
  await expect(page.getByText("realised +10.00 after funding")).toHaveCount(0);
  await expect(page.getByTestId("side-kpis")).not.toContainText("and funding");
  await page.getByRole("tab", { name: /^Trades/ }).click();
  await expect(page.getByTestId("before-funding-legend")).toBeVisible();
  await expect(page.getByTestId("after-funding-legend")).toHaveCount(0);
  await expect(page.getByRole("columnheader", { name: "Before funding" })).toHaveCount(0);
  await page.getByRole("tab", { name: "Engine stats" }).click();
  await expect(page.getByTestId("engine-stats-note")).toHaveCount(0);
});
