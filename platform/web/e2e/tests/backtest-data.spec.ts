// A backtest gets its market data by itself: a new computer with an empty catalog, a download that fails or is
// cancelled (no backtest starts), leaving the page, a coin listed later than the start.

import { expect, test, type Page, type Route } from "@playwright/test";
import { REGISTRY, mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const now = 1_790_000_000;
const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const report = (missing: number, existing = 0) => ({
  purpose: "backtest",
  instrument_id: BTC,
  applicable: true,
  native_warmup: false,
  series: [{ role: "base", slot: 1, interval: "1-MINUTE", bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`, symbol: "BTCUSDT", start: "2026-11-01T00:00:00Z", end: "2026-12-01T00:00:00Z", expected_bars: missing, existing_bars: existing, missing_bars: missing, missing: [{ start: "2026-11-01T00:00:00Z", end: "2026-12-01T00:00:00Z", bars: missing }] }],
  missing_total_bars: missing,
  missing_series: missing ? 1 : 0,
  estimated_requests: Math.ceil(missing / 1000),
  estimated_seconds: Math.ceil((missing / 1000) * 0.5),
  auto_download: missing > 0 && missing <= 600_000,
  auto_download_max_klines: 600_000,
  complete: missing === 0,
});

interface Script {
  /** how the download job ends; "running" until the test changes it */
  end: "completed" | "failed" | "running" | "cancelled";
  missing: number;
  launch?: number;
  emptyRegistry?: boolean;
  /** what the finished job says it fetched */
  results?: Record<string, unknown>;
  checkFails?: boolean;
  /** recorded second candles of BTCUSDT are in the catalog */
  seconds?: boolean;
  /** candles of the run that are stored already */
  existing?: number;
  /** what the check after a completed download still misses */
  after?: Record<string, unknown>;
  /** the download job belongs to someone else (another tab) */
  reused?: boolean;
  /** what Cancel ends the job as */
  cancelEnds?: "completed" | "cancelled";
  /** so many questions about the job fail first */
  pollErrors?: number;
  /** the job waits behind another one */
  queued?: boolean;
  /** a second job of the download, another window's, that goes on running */
  second?: boolean;
  /** so many Cancel requests are answered with this status */
  cancelStatus?: number;
  /** further keys of the check's answer */
  extra?: Record<string, unknown>;
}

interface Seen {
  log: string[];
  runs: Record<string, unknown>[];
  checks: Record<string, unknown>[];
  script: Script;
}

async function open(page: Page, script: Script): Promise<Seen> {
  await mockApi(page);
  const seen: Seen = { log: [], runs: [], checks: [], script };
  let synced = !script.emptyRegistry;
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    const method = req.method();
    if (method === "GET" && path === "/data/catalog") return ok(route, { instruments: [], bar_types: script.seconds ? [{ bar_type: `${BTC}-5-SECOND-LAST-INTERNAL`, instrument_id: BTC, interval: "5-SECOND", price_type: "LAST", source: "INTERNAL", start: "2026-12-01T00:00:00Z", end: "2026-12-02T00:00:00Z", segments: [], rows: 100 }] : [] });
    if (method === "GET" && path === "/strategies") return ok(route, { strategies: [] });
    if (method === "GET" && path === "/backtests") return ok(route, { backtests: [] });
    if (method === "GET" && path === "/instruments" && !synced) {
      return ok(route, { instruments: [], total: 0, limit: 1, offset: 0, quote_coins: [], sync: { running: false, total: 0, ok: null, products: {}, last_ok: null, last_started: null, last_finished: null, interval_hours: 6, trading: 0, delisted: 0 } });
    }
    if (path === "/instruments/sync" && !synced) {
      if (method === "POST") {
        seen.log.push("sync");
        return ok(route, { running: true }, 202);
      }
      synced = true;
      return ok(route, { running: false, total: REGISTRY.length });
    }
    if (method === "GET" && path === `/instruments/${BTC}`) return ok(route, { ...REGISTRY[0], launch_ms: seen.script.launch ?? null });
    if (method === "POST" && path === "/coverage/check") {
      seen.log.push("check");
      seen.checks.push(req.postDataJSON() as Record<string, unknown>);
      if (seen.script.checkFails) return ok(route, { detail: "boom" }, 500);
      // (a completed download has stored everything, unless the script says otherwise)
      const stored = seen.log.includes("download") && seen.script.end === "completed" && !seen.script.results;
      return ok(route, { ...report(stored ? 0 : seen.script.missing, seen.script.existing), ...seen.script.extra, ...(stored ? seen.script.after : {}) });
    }
    if (method === "POST" && path === "/coverage/download") {
      seen.log.push("download");
      const jobs = [{ id: "dj-1", interval: "1-MINUTE", reused: seen.script.reused ?? false }];
      if (seen.script.second) jobs.push({ id: "dj-2", interval: "1-MINUTE", reused: true });
      return ok(route, { jobs, report: report(seen.script.missing) }, 202);
    }
    if (method === "GET" && path === "/data/jobs/dj-1") {
      if (seen.script.pollErrors) {
        seen.script.pollErrors -= 1;
        return ok(route, { detail: "busy" }, 500);
      }
      if (seen.script.queued) return ok(route, { id: "dj-1", state: "queued", progress: 0, message: "queued", params: { symbols: ["BTCUSDT"], interval: "1-MINUTE", requested_by: "backtest" }, results: {} });
      const state = seen.script.end;
      const message = state === "failed" ? "Bybit returned HTTP 500" : state === "running" ? "BTCUSDT: downloading klines" : state;
      return ok(route, { id: "dj-1", state, progress: state === "running" ? 0.37 : 1, message, params: { symbols: ["BTCUSDT"], interval: "1-MINUTE", requested_by: "backtest" }, results: seen.script.results ?? {} });
    }
    if (method === "GET" && path === "/data/jobs/dj-2") {
      return ok(route, { id: "dj-2", state: "running", progress: 0.1, message: "BTCUSDT: downloading klines", params: { symbols: ["BTCUSDT"], interval: "1-MINUTE", requested_by: "data" }, results: {} });
    }
    if (method === "POST" && path === "/data/jobs/dj-1/cancel") {
      seen.log.push("cancel");
      const status = seen.script.cancelStatus;
      if (status) {
        seen.script.cancelStatus = undefined;
        return ok(route, { detail: "no" }, status);
      }
      seen.script.end = seen.script.cancelEnds ?? "cancelled";
      return ok(route, { cancelling: true });
    }
    if (method === "POST" && path === "/backtests/preflight") return ok(route, { warnings: [], checked: true });
    if (method === "POST" && path === "/backtests") {
      seen.log.push("run");
      seen.runs.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { id: "bt-1", name: "x", state: "queued", phase: "queued", progress: 0, params: {}, created_at: now, finished_at: null, error: null, summary: null, source: "custom" }, 202);
    }
    if (method === "GET" && path === "/backtests/bt-1") return ok(route, { id: "bt-1", name: "x", state: "queued", phase: "queued", progress: 0, params: {}, created_at: now, finished_at: null, error: null, summary: null, source: "custom" });
    return route.fallback();
  });
  await page.goto("/backtest");
  await page.getByRole("button", { name: "Custom code" }).click();
  await page.locator("textarea").fill("def create_strategy(instrument_id, bar_type, options):\n    return None\n");
  return seen;
}

const runButton = (page: Page) => page.getByRole("button", { name: /Run backtest/ });
const instrument = (page: Page) => page.getByLabel("Instrument", { exact: true });

test("a new computer: BTCUSDT and 30 days are there, one press downloads and runs", async ({ page }) => {
  const seen = await open(page, { end: "completed", missing: 43_200 });
  await expect(instrument(page)).toHaveValue(BTC);
  await expect(page.getByTestId("data-line")).toContainText("Nothing stored yet");
  await expect(page.locator("main")).not.toContainText("Data page");
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.log).toEqual(["check", "download", "check", "run"]);
  const days = (Date.parse(String(seen.runs[0].end)) - Date.parse(String(seen.runs[0].start))) / 86_400_000;
  expect(days).toBe(30);
  expect(seen.checks[0]).toMatchObject({ instrument_id: BTC, interval: "1-MINUTE", mode: "realistic" });
});

test("the list of coins is fetched by the page, and the search picks one", async ({ page }) => {
  const seen = await open(page, { end: "completed", missing: 0, emptyRegistry: true });
  await expect.poll(() => seen.log.includes("sync")).toBe(true);
  await expect(page.getByTestId("instrument-fill")).toHaveCount(0);
  await page.getByTestId("all-coins").click();
  await page.getByLabel("Select DOGEUSDT-LINEAR.BYBIT").click();
  await expect(instrument(page)).toHaveValue("DOGEUSDT-LINEAR.BYBIT");
});

test("a failed download starts no backtest and says what is missing", async ({ page }) => {
  const seen = await open(page, { end: "failed", missing: 43_200, existing: 100 });
  await runButton(page).click();
  const failed = page.getByTestId("download-failed");
  await expect(failed).toContainText("No backtest was started, because 1-minute candles of BTCUSDT");
  await expect(failed).toContainText("could not be downloaded (Bybit returned HTTP 500)");
  await expect(failed).toContainText("What was downloaded is kept");
  await expect(page.getByTestId("run-without")).toHaveCount(0);
  await expect(runButton(page)).toBeEnabled();
  expect(seen.runs).toHaveLength(0);
});

test("Cancel stops the download and no backtest starts", async ({ page }) => {
  const seen = await open(page, { end: "running", missing: 43_200 });
  await runButton(page).click();
  await expect(page.getByTestId("coverage-progress")).toContainText("37 %");
  await page.getByTestId("cancel-download").click();
  await expect(page.getByTestId("download-failed")).toContainText("you cancelled the download");
  expect(seen.runs).toHaveLength(0);
});

test("leaving the page: the download goes on, coming back shows it, only a new press starts the test", async ({ page }) => {
  const seen = await open(page, { end: "running", missing: 43_200 });
  await instrument(page).selectOption(BTC);
  await page.getByRole("button", { name: "Last 7 d" }).click();
  const start = await page.locator("input[type=datetime-local]").first().inputValue();
  await runButton(page).click();
  await expect(page.getByTestId("coverage-progress")).toBeVisible();
  await page.locator('a[href="/data"]').first().click();
  await expect(page).toHaveURL(/\/data/);
  await page.locator('a[href="/backtest"]').first().click();
  await expect(page.getByTestId("earlier-download")).toContainText("still running");
  await expect(page.locator("input[type=datetime-local]").first()).toHaveValue(start);
  seen.script.end = "completed";
  await expect(page.getByTestId("earlier-download")).toContainText("has finished. No backtest was started");
  // a little longer than one poll of the download: nothing starts by itself
  await page.waitForTimeout(2000);
  expect(seen.runs).toHaveLength(0);
});

test("more than 600,000 candles asks first, with the number and about how long", async ({ page }) => {
  const seen = await open(page, { end: "completed", missing: 700_000 });
  await runButton(page).click();
  const panel = page.getByTestId("missing-data");
  await expect(panel).toContainText("700,000 candles");
  await expect(panel).toContainText("about 6 minutes");
  await expect(panel).toContainText("More than 600,000 candles are never downloaded without asking");
  expect(seen.log).toEqual(["check"]);
});

test("a coin listed later than the chosen start: the form starts at the listing and says so", async ({ page }) => {
  const launch = Date.now() - 5 * 86_400_000;
  const seen = await open(page, { end: "completed", missing: 0, launch });
  const start = page.locator("input[type=datetime-local]").first();
  await expect.poll(async () => Date.parse(`${await start.inputValue()}Z`)).toBeGreaterThanOrEqual(launch - 60_000);
  await start.fill("2020-01-01T00:00");
  await expect(page.locator("main")).toContainText("BTCUSDT is listed on Bybit since");
  await expect(runButton(page)).toBeDisabled();
  expect(seen.runs).toHaveLength(0);
});

test("second candles of a coin without a recording: said, and no run", async ({ page }) => {
  const seen = await open(page, { end: "completed", missing: 0, seconds: true });
  await page.getByLabel("Bar type").selectOption("5-SECOND");
  await page.getByTestId("all-coins").click();
  await page.getByLabel("Select DOGEUSDT-LINEAR.BYBIT").click();
  await expect(page.locator("main")).toContainText("No recorded 5-SECOND candles for DOGEUSDT");
  await expect(runButton(page)).toBeDisabled();
  expect(seen.log).toEqual([]);
});

test("an end in the future: said, and no run", async ({ page }) => {
  const seen = await open(page, { end: "completed", missing: 0 });
  await page.locator("input[type=datetime-local]").nth(1).fill("2099-01-01T00:00");
  await expect(page.locator("main")).toContainText("End is in the future.");
  await expect(runButton(page)).toBeDisabled();
  expect(seen.log).toEqual([]);
});

test("the check of the stored data fails: no backtest starts", async ({ page }) => {
  const seen = await open(page, { end: "completed", missing: 0, checkFails: true });
  await runButton(page).click();
  await expect(page.getByTestId("download-failed")).toContainText("could not check which data is stored");
  expect(seen.runs).toHaveLength(0);
});

test("Bybit has nothing for the period: no backtest starts", async ({ page }) => {
  const seen = await open(page, { end: "completed", missing: 43_200, results: { BTCUSDT: { existing_bars: 0, bars_fetched: 0, still_missing_bars: 43_200 } } });
  await runButton(page).click();
  await expect(page.getByTestId("download-failed")).toContainText("because Bybit has no 1-minute candles of BTCUSDT");
  expect(seen.runs).toHaveLength(0);
});

const holes = (missing: number, over: Record<string, unknown> = {}) => ({
  series: [{ ...report(missing).series[0], expected_bars: 43_200, existing_bars: 43_200 - missing, longest_hole: missing, ...over }],
  missing_total_bars: missing,
  missing_series: 1,
  complete: false,
});

test("more than 2 % still missing after the download: listed with the complete start, no run", async ({ page }) => {
  const from = new Date(Date.now() - 5 * 86_400_000).toISOString();
  const seen = await open(page, { end: "completed", missing: 43_200, after: holes(5_000, { complete_from: from, start: "2100-01-01T00:00:00Z" }) });
  await runButton(page).click();
  await expect(page.getByTestId("missing-data")).toContainText("5,000 candles");
  await expect(page.getByTestId("complete-from")).toBeVisible();
  await expect(page.getByTestId("run-without")).toBeVisible();
  await expect(page.getByTestId("missing-data")).toContainText("Bybit did not deliver these candles");
  await expect(page.getByTestId("missing-data")).not.toContainText("never downloaded without asking");
  await expect(page.getByTestId("download-missing")).toHaveText("Try the download again");
  expect(seen.runs).toHaveLength(0);
  await page.getByRole("button", { name: "Start from then" }).click();
  const chosen = Date.parse(`${await page.locator("input[type=datetime-local]").first().inputValue()}Z`);
  expect(Math.abs(chosen - Date.parse(from))).toBeLessThanOrEqual(60_000);
  seen.script.missing = 0;
  seen.script.after = undefined;
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
});

test("up to 2 % still missing: the test starts and the page keeps saying what is missing", async ({ page }) => {
  const seen = await open(page, { end: "completed", missing: 43_200, after: holes(300) });
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  await expect(page.getByTestId("data-notes")).toContainText("300 of 43,200 1-minute candles of BTCUSDT are missing, the longest hole is 300");
});

test("Cancel pressed when the download has just finished: still no backtest, and all is stored", async ({ page }) => {
  const seen = await open(page, { end: "running", missing: 43_200, cancelEnds: "completed" });
  await runButton(page).click();
  await expect(page.getByTestId("coverage-progress")).toContainText("37 %");
  await page.getByTestId("cancel-download").click();
  await expect(page.getByTestId("download-failed")).toContainText("because you cancelled. All candles are stored; press Run backtest.");
  expect(seen.runs).toHaveLength(0);
});

test("failed questions about the download do not end the waiting", async ({ page }) => {
  const seen = await open(page, { end: "completed", missing: 43_200, pollErrors: 3 });
  await runButton(page).click();
  await expect.poll(() => seen.runs.length, { timeout: 15_000 }).toBe(1);
  await expect(page.getByTestId("download-failed")).toHaveCount(0);
});

test("while a download runs the form is locked and only Cancel works", async ({ page }) => {
  await open(page, { end: "running", missing: 43_200 });
  await runButton(page).click();
  await expect(page.getByTestId("coverage-progress")).toBeVisible();
  await expect(instrument(page)).toBeDisabled();
  await expect(page.locator("textarea")).toBeDisabled();
  await expect(page.getByTestId("all-coins")).toBeDisabled();
  await expect(page.getByTestId("cancel-download")).toBeEnabled();
});

test("a coin Bybit no longer lists: nothing is downloaded, the test uses what is stored", async ({ page }) => {
  const seen = await open(page, { end: "completed", missing: 0, extra: { delisted: ["BTCUSDT"] } });
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.log).toEqual(["check", "run"]);
  await expect(page.getByTestId("data-notes")).toContainText("Bybit no longer lists BTCUSDT; the test uses what is stored.");
});

test("another coin listed later than the start: said, nothing is downloaded or run", async ({ page }) => {
  const message = "ETHUSDT is listed on Bybit since 2026-11-10 00:00 UTC: choose a start from 2026-11-11 00:00 UTC.";
  const seen = await open(page, { end: "completed", missing: 43_200, extra: { blocked: [message] } });
  await runButton(page).click();
  await expect(page.getByTestId("download-failed")).toContainText(message);
  expect(seen.log).toEqual(["check"]);
});

test("Cancel on a download another window started stops only the waiting", async ({ page }) => {
  const seen = await open(page, { end: "running", missing: 43_200, reused: true });
  await runButton(page).click();
  await expect(page.getByTestId("coverage-progress")).toContainText("37 %");
  await page.getByTestId("cancel-download").click();
  await expect(page.getByTestId("download-failed")).toContainText("you cancelled the download");
  expect(seen.log).not.toContain("cancel");
  expect(seen.runs).toHaveLength(0);
});

test("the note about an earlier download goes away when a run starts", async ({ page }) => {
  const seen = await open(page, { end: "running", missing: 43_200 });
  await runButton(page).click();
  await expect(page.getByTestId("coverage-progress")).toBeVisible();
  await page.locator('a[href="/data"]').first().click();
  await expect(page).toHaveURL(/\/data/);
  await page.locator('a[href="/backtest"]').first().click();
  seen.script.end = "completed";
  await expect(page.getByTestId("earlier-download")).toContainText("has finished");
  seen.script.missing = 0;
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  await expect(page.getByTestId("earlier-download")).toHaveCount(0);
});

test("a download that waits its turn says so", async ({ page }) => {
  await open(page, { end: "running", missing: 43_200, queued: true });
  await runButton(page).click();
  await expect(page.getByTestId("coverage-progress")).toContainText("Waiting for another download to finish");
});

test("Cancel with another window's download beside ours: ours ends, the page stops waiting", async ({ page }) => {
  const seen = await open(page, { end: "running", missing: 43_200, second: true });
  await runButton(page).click();
  await expect(page.getByTestId("coverage-progress")).toBeVisible();
  await page.getByTestId("cancel-download").click();
  await expect(page.getByTestId("download-failed")).toContainText("you cancelled the download");
  await expect(page.getByTestId("coverage-progress")).toHaveCount(0);
  expect(seen.runs).toHaveLength(0);
});

test("a Cancel that does not get through says so and can be pressed again", async ({ page }) => {
  const seen = await open(page, { end: "running", missing: 43_200, cancelStatus: 502 });
  await runButton(page).click();
  await expect(page.getByTestId("coverage-progress")).toBeVisible();
  await page.getByTestId("cancel-download").click();
  await expect(page.getByTestId("cancel-failed")).toHaveText("Could not cancel, try again.");
  await expect(page.getByTestId("cancel-download")).toBeEnabled();
  await page.getByTestId("cancel-download").click();
  await expect(page.getByTestId("download-failed")).toContainText("you cancelled the download");
  expect(seen.runs).toHaveLength(0);
});

test("a download that has ended already is no failed Cancel", async ({ page }) => {
  await open(page, { end: "running", missing: 43_200, cancelStatus: 409 });
  await runButton(page).click();
  await expect(page.getByTestId("coverage-progress")).toBeVisible();
  await page.getByTestId("cancel-download").click();
  await expect(page.getByTestId("cancel-download")).toHaveText("Cancelling…");
  await page.waitForTimeout(1500);
  await expect(page.getByTestId("cancel-failed")).toHaveCount(0);
});
