// Patch 2.4d-2: the series a run needs (the base interval for the range, the longer timeframes' warm-up klines)
// are checked against the catalog. /api is mocked.
//  - Backtest: a large gap is listed with a "Download missing data and run" button and nothing is downloaded or
//    run until the click; a small gap (below the threshold the API reports) is downloaded at once and the run
//    starts; nothing missing runs straight away; "Run without it" skips the download; a failing check starts nothing.
//  - Deploy wizard: names the native warm-up, and the Review step lists missing warm-up klines with the same
//    button (deploying is never blocked).

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const nativeInfo = { enabled: true, base_bars: 16, slots: [{ slot: 2, interval: "1-HOUR", seconds: 3600, bars: 200 }] };
const strategy = { id: STRATEGY_ID, name: "1h trend", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: false };
const version = {
  strategy_id: STRATEGY_ID,
  version: 1,
  graph: { schema_version: 1, name: "1h trend", nodes: [], edges: [] },
  graph_sha256: "b".repeat(64),
  code_sha256: "a".repeat(64),
  compiler_version: 23,
  compile_ok: true,
  errors: [],
  warnings: [],
  info: {
    instrument_id: BTC,
    interval: "1-MINUTE",
    warmup_bars: 12059,
    places_orders: false,
    order_action_nodes: [],
    second_bars: false,
    live_warmup_seconds: null,
    timeframes: [],
    native_warmup: nativeInfo,
  },
  created_at: now,
  note: null,
};
const versionRows = { versions: [{ version: 1, graph_sha256: "b".repeat(64), code_sha256: "a".repeat(64), compile_ok: true, created_at: now, note: null }] };

const series = (interval: string, rows: number) => ({
  bar_type: `${BTC}-${interval}-LAST-EXTERNAL`,
  instrument_id: BTC,
  interval,
  price_type: "LAST",
  aggregation_source: "EXTERNAL",
  start: "2026-10-01T00:00:00Z",
  end: "2026-11-04T00:00:00Z",
  segments: [{ start: "2026-10-01T00:00:00Z", end: "2026-11-04T00:00:00Z" }],
  rows,
});

const report = (over: Record<string, unknown> = {}) => ({
  purpose: "backtest",
  instrument_id: BTC,
  applicable: true,
  native_warmup: true,
  series: [
    {
      role: "native",
      slot: 2,
      interval: "1-HOUR",
      bar_type: `${BTC}-1-HOUR-LAST-EXTERNAL`,
      symbol: "BTCUSDT",
      start: "2026-09-01T00:00:00Z",
      end: "2026-09-09T08:00:00Z",
      expected_bars: 200,
      existing_bars: 0,
      missing_bars: 200,
      missing: [{ start: "2026-09-01T00:00:00Z", end: "2026-09-09T08:00:00Z", bars: 200 }],
    },
    {
      role: "base",
      slot: 1,
      interval: "1-MINUTE",
      bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`,
      symbol: "BTCUSDT",
      start: "2026-09-09T07:00:00Z",
      end: "2026-10-01T00:00:00Z",
      expected_bars: 31260,
      existing_bars: 0,
      missing_bars: 31260,
      missing: [{ start: "2026-09-09T07:00:00Z", end: "2026-10-01T00:00:00Z", bars: 31260 }],
    },
  ],
  missing_total_bars: 31460,
  missing_series: 2,
  estimated_requests: 33,
  auto_download: false,
  auto_download_max_klines: 2000,
  complete: false,
  ...over,
});
const smallReport = () =>
  report({
    series: [
      {
        role: "native",
        slot: 2,
        interval: "1-HOUR",
        bar_type: `${BTC}-1-HOUR-LAST-EXTERNAL`,
        symbol: "BTCUSDT",
        start: "2026-09-01T00:00:00Z",
        end: "2026-09-09T08:00:00Z",
        expected_bars: 200,
        existing_bars: 0,
        missing_bars: 200,
        missing: [{ start: "2026-09-01T00:00:00Z", end: "2026-09-09T08:00:00Z", bars: 200 }],
      },
    ],
    missing_total_bars: 200,
    missing_series: 1,
    estimated_requests: 1,
    auto_download: true,
  });
const completeReport = () => report({ series: [], missing_total_bars: 0, missing_series: 0, estimated_requests: 0, auto_download: false, complete: true });

interface Seen {
  log: string[];
  checks: Record<string, unknown>[];
  downloads: Record<string, unknown>[];
  runs: Record<string, unknown>[];
}

/** Scripted coverage API: `checkReply` answers every check (status 500 = a failing check). */
async function mockRun(page: Page, checkReply: () => { status?: number; body: unknown }): Promise<Seen> {
  await mockApi(page);
  const seen: Seen = { log: [], checks: [], downloads: [], runs: [] };
  let polls = 0;
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    const method = req.method();
    if (method === "GET" && path === "/data/catalog") {
      return ok(route, {
        instruments: [{ instrument_id: BTC, type: "CryptoPerpetual", price_precision: 2, size_precision: 3, base_currency: "BTC", quote_currency: "USDT" }],
        bar_types: [series("1-MINUTE", 48000), series("1-HOUR", 800)],
      });
    }
    if (method === "GET" && path === "/strategies") return ok(route, { strategies: [strategy] });
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, versionRows);
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    if (method === "GET" && path === "/backtests") return ok(route, { backtests: [] });
    if (method === "POST" && path === "/coverage/check") {
      seen.log.push("check");
      seen.checks.push(req.postDataJSON() as Record<string, unknown>);
      // (after a download nothing is missing any more)
      const reply: { status?: number; body: unknown } = seen.downloads.length ? { body: completeReport() } : checkReply();
      return ok(route, reply.body, reply.status ?? 200);
    }
    if (method === "POST" && path === "/coverage/download") {
      seen.log.push("download");
      seen.downloads.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { jobs: [{ id: "dj-1", interval: "1-HOUR", reused: false }], report: report() }, 202);
    }
    if (method === "GET" && path === "/data/jobs/dj-1") {
      polls += 1;
      seen.log.push("poll");
      return ok(route, { id: "dj-1", state: polls < 2 ? "running" : "completed", progress: polls < 2 ? 0.5 : 1, message: polls < 2 ? "1h: page 1" : "BTCUSDT: +200 bars" });
    }
    if (method === "POST" && path === "/backtests/preflight") return ok(route, { warnings: [], checked: true });
    if (method === "POST" && path === "/backtests") {
      seen.log.push("run");
      seen.runs.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { id: "bt-1", name: "x", state: "running", phase: "running", progress: 0.3, params: {}, created_at: now, finished_at: null, error: null, summary: null, source: "compiled" }, 202);
    }
    if (method === "GET" && path === "/backtests/bt-1") {
      return ok(route, { id: "bt-1", name: "x", state: "running", phase: "running", progress: 0.3, params: {}, created_at: now, finished_at: null, error: null, summary: null, source: "compiled" });
    }
    return route.fallback();
  });
  await page.goto("/backtest");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.locator("select.select").nth(1)).toHaveValue("1"); // the newest version is preselected
  return seen;
}

const runButton = (page: Page) => page.getByRole("button", { name: /Run backtest/ });

test("backtest: a large gap is listed and nothing is downloaded or run until the click", async ({ page }) => {
  const seen = await mockRun(page, () => ({ body: report() }));
  await runButton(page).click();
  const panel = page.getByTestId("missing-data");
  await expect(panel).toBeVisible();
  await expect(panel).toContainText("Data missing for this run");
  const lines = page.getByTestId("missing-lines").locator("li");
  await expect(lines).toHaveCount(2);
  await expect(lines.nth(0)).toContainText("BTCUSDT 1-hour candles (warm-up): 2026-09-01 → 2026-09-09 08:00, about 200");
  await expect(lines.nth(1)).toContainText("BTCUSDT 1-minute candles (run range): 2026-09-09 07:00 → 2026-10-01, about 31,260");
  await expect(panel).toContainText("31,460 candles (2 coins and candle lengths)");
  await expect(panel).toContainText("More than 2,000 candles are never downloaded without asking");
  expect(seen.log).toEqual(["check"]); // not downloaded, not run
  // the check carries what the server needs to recompute the windows
  expect(seen.checks[0]).toMatchObject({ purpose: "backtest", strategy_id: STRATEGY_ID, version: 1, instrument_id: BTC, interval: "1-MINUTE" });
  expect(String(seen.checks[0].start)).toMatch(/^\d{4}-\d{2}-\d{2}T/);
  await page.getByTestId("download-missing").click();
  await expect.poll(() => seen.log.includes("run")).toBe(true);
  // check -> download -> polls -> check again -> run
  expect(seen.log[0]).toBe("check");
  expect(seen.log[1]).toBe("download");
  expect(seen.log.at(-1)).toBe("run");
  expect(seen.log.filter((x) => x === "check")).toHaveLength(2);
  expect(seen.log.filter((x) => x === "run")).toHaveLength(1);
  expect(seen.downloads[0]).toMatchObject({ purpose: "backtest", strategy_id: STRATEGY_ID, version: 1 });
  await expect(panel).toHaveCount(0);
});

test("backtest: a gap below the threshold is downloaded at once and the run starts without a click", async ({ page }) => {
  const seen = await mockRun(page, () => ({ body: smallReport() }));
  await runButton(page).click();
  await expect.poll(() => seen.log.includes("run")).toBe(true);
  expect(seen.log[0]).toBe("check");
  expect(seen.log[1]).toBe("download");
  expect(seen.log.at(-1)).toBe("run");
  await expect(page.getByTestId("missing-data")).toHaveCount(0);
  expect(seen.runs).toHaveLength(1);
});

test("backtest: nothing missing runs straight away", async ({ page }) => {
  const seen = await mockRun(page, () => ({ body: completeReport() }));
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.log).toEqual(["check", "run"]);
});

test("backtest: Run without it skips the download", async ({ page }) => {
  // (with candles of the run stored there is something to run; with none the button is not offered)
  const stored = report();
  Object.assign(stored.series[1], { existing_bars: 100 });
  const seen = await mockRun(page, () => ({ body: stored }));
  await runButton(page).click();
  await expect(page.getByTestId("missing-data")).toBeVisible();
  await page.getByTestId("run-without").click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.log).toEqual(["check", "run"]);
});

test("backtest: Cancel closes the list; a failing check starts nothing and offers Try again", async ({ page }) => {
  let failing = false;
  const seen = await mockRun(page, () => (failing ? { status: 500, body: { error: "catalog_unavailable", message: "x" } } : { body: report() }));
  await runButton(page).click();
  await expect(page.getByTestId("missing-data")).toBeVisible();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByTestId("missing-data")).toHaveCount(0);
  expect(seen.log).toEqual(["check"]);
  failing = true;
  await runButton(page).click();
  await expect(page.getByTestId("download-failed")).toContainText("could not check which data is stored");
  expect(seen.log).toEqual(["check", "check"]);
  failing = false;
  await page.getByTestId("try-again").click();
  await expect(page.getByTestId("missing-data")).toBeVisible();
  expect(seen.runs).toHaveLength(0);
});

// ---------------------------------------------------------------------------------- deploy wizard

async function toReview(page: Page, checkReply: () => unknown) {
  await mockApi(page);
  const seen: Seen = { log: [], checks: [], downloads: [], runs: [] };
  let polls = 0;
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    const method = req.method();
    if (method === "GET") {
      if (path === "/settings") return ok(route, { ...baseSettings });
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, versionRows);
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
      if (path === "/data/jobs/dj-1") {
        polls += 1;
        return ok(route, { id: "dj-1", state: polls < 2 ? "running" : "completed", progress: polls < 2 ? 0.4 : 1, message: polls < 2 ? "1h: page 1" : "BTCUSDT: +200 bars" });
      }
    }
    if (method === "POST" && path === "/coverage/check") {
      seen.log.push("check");
      seen.checks.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, checkReply());
    }
    if (method === "POST" && path === "/coverage/download") {
      seen.log.push("download");
      seen.downloads.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { jobs: [{ id: "dj-1", interval: "1-HOUR", reused: false }], report: report() }, 202);
    }
    return route.fallback();
  });
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  return seen;
}

test("wizard: the strategy step names the native warm-up of the longer timeframes", async ({ page }) => {
  await toReview(page, () => completeReport());
  const line = page.getByTestId("native-warmup-line");
  await expect(line).toBeVisible();
  await expect(line).toContainText("Start from their own klines");
  await expect(line).toContainText("1h × 200");
  await expect(line).toContainText("instead of the 12059-bar aggregated history");
});

test("wizard: the Review step lists missing warm-up klines, downloads on the click and never blocks Deploy", async ({ page }) => {
  let round = 0;
  const seen = await toReview(page, () => {
    round += 1;
    return round === 1 ? { ...report({ purpose: "deploy", series: [report().series[0]], missing_total_bars: 5000, missing_series: 1, estimated_requests: 5, auto_download: false }) } : completeReport();
  });
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Review →" }).click();
  const panel = page.getByTestId("deploy-coverage");
  await expect(panel).toBeVisible();
  await expect(panel).toContainText("BTCUSDT 1-hour candles (warm-up): 2026-09-01 → 2026-09-09 08:00");
  expect(seen.checks[0]).toMatchObject({ purpose: "deploy", strategy_id: STRATEGY_ID, version: 1 });
  expect(seen.log).toEqual(["check"]); // 5,000 klines are above the threshold: nothing downloaded yet
  await expect(page.getByRole("button", { name: "Deploy…" })).toBeEnabled();
  await panel.getByTestId("download-missing").click();
  await expect(page.getByTestId("coverage-ok")).toBeVisible();
  expect(seen.log.slice(0, 2)).toEqual(["check", "download"]);
  expect(seen.log.filter((x) => x === "check")).toHaveLength(2); // checked again after the download
});

test("wizard: a small warm-up gap is downloaded automatically", async ({ page }) => {
  let round = 0;
  const seen = await toReview(page, () => {
    round += 1;
    return round === 1 ? { ...smallReport(), purpose: "deploy" } : completeReport();
  });
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Review →" }).click();
  await expect(page.getByTestId("coverage-ok")).toBeVisible();
  expect(seen.log.slice(0, 2)).toEqual(["check", "download"]);
  await expect(page.getByTestId("deploy-coverage")).toHaveCount(0);
});
