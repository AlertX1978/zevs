// Patch D45c: a strategy with Market bars blocks (other coins) on the Backtest page. /api is mocked.
//  - the instrument override says it changes the TRADED coin only;
//  - the data check lists the other coins' series with their own symbol and per-coin message, and the existing
//    "Download missing data" action fetches them (one /coverage/download for the strategy);
//  - the refusals 409 feed_data_missing, 422 feed_instrument_conflict and 422 feeds_too_many_bars are readable panels;
//  - the pre-flight's other-coins line, the job phase loading_other_coins, and the result's other coins and gap warning.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const JOB_ID = "77777777-7777-4777-8777-777777777777";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const BTC = "BTCUSDT-LINEAR.BYBIT";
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
  info: { instrument_id: SOL, interval: "1-MINUTE", warmup_bars: 130, places_orders: true, order_action_nodes: ["market_buy"], second_bars: false, live_warmup_seconds: null, timeframes: [], needs_node: ["extra_feeds"], feeds: [feedRow] },
  created_at: now,
  note: null,
};
const versionRows = { versions: [{ version: 1, graph_sha256: "b".repeat(64), code_sha256: "a".repeat(64), compile_ok: true, created_at: now, note: null }] };
const series = {
  bar_type: `${SOL}-1-MINUTE-LAST-EXTERNAL`,
  instrument_id: SOL,
  interval: "1-MINUTE",
  price_type: "LAST",
  aggregation_source: "EXTERNAL",
  start: "2026-10-01T00:00:00Z",
  end: "2026-11-04T00:00:00Z",
  segments: [{ start: "2026-10-01T00:00:00Z", end: "2026-11-04T00:00:00Z" }],
  rows: 48000,
};
const BTC_MESSAGE = "BTCUSDT (Market bars block 'btc'): 1-MINUTE bars from 2026-10-01 to 2026-10-02 are missing; download them first";

const feedSeries = (over: Record<string, unknown> = {}) => ({
  role: "feed",
  slot: 1,
  interval: "1-MINUTE",
  bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`,
  symbol: "BTCUSDT",
  instrument_id: BTC,
  node_id: "btc",
  message: BTC_MESSAGE,
  start: "2026-10-01T00:00:00Z",
  end: "2026-10-02T00:00:00Z",
  expected_bars: 1440,
  existing_bars: 0,
  missing_bars: 1440,
  missing: [{ start: "2026-10-01T00:00:00Z", end: "2026-10-02T00:00:00Z", bars: 1440 }],
  ...over,
});
const report = (complete = false) => ({
  purpose: "backtest",
  instrument_id: SOL,
  applicable: true,
  native_warmup: false,
  series: [feedSeries(complete ? { missing_bars: 0, missing: [], existing_bars: 1440 } : {})],
  missing_total_bars: complete ? 0 : 1440,
  missing_series: complete ? 0 : 1,
  estimated_requests: complete ? 0 : 2,
  auto_download: false,
  auto_download_max_klines: 2000,
  complete,
  other_coins: ["BTCUSDT"],
});

const job = (over: Record<string, unknown> = {}) => ({ id: JOB_ID, name: "x", state: "running", phase: "running", progress: 0.3, params: {}, created_at: now, finished_at: null, error: null, summary: null, source: "compiled", strategy_id: STRATEGY_ID, strategy_version: 1, code_sha256: null, ...over });

interface Seen {
  log: string[];
  downloads: Record<string, unknown>[];
  runs: Record<string, unknown>[];
}
interface Script {
  coverage?: () => { status?: number; body: unknown };
  preflight?: () => { status?: number; body: unknown };
  create?: () => { status?: number; body: unknown };
  job?: () => Record<string, unknown>;
  result?: Record<string, unknown>;
}

async function mockRun(page: Page, script: Script): Promise<Seen> {
  await mockApi(page);
  const seen: Seen = { log: [], downloads: [], runs: [] };
  let polls = 0;
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    const method = req.method();
    if (method === "GET" && path === "/data/catalog") {
      return ok(route, { instruments: [{ instrument_id: SOL, type: "CryptoPerpetual", price_precision: 2, size_precision: 3, base_currency: "SOL", quote_currency: "USDT" }], bar_types: [series] });
    }
    if (method === "GET" && path === "/strategies") return ok(route, { strategies: [strategy] });
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, versionRows);
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    if (method === "GET" && path === "/backtests") return ok(route, { backtests: [] });
    if (method === "POST" && path === "/compile") return ok(route, { ok: true, errors: [], warnings: [], info: version.info });
    if (method === "POST" && path === "/coverage/check") {
      seen.log.push("check");
      // (after a download nothing is missing any more; a script without coverage has everything)
      const r: { status?: number; body: unknown } = seen.downloads.length || !script.coverage ? { body: report(true) } : script.coverage();
      return ok(route, r.body, r.status ?? 200);
    }
    if (method === "POST" && path === "/coverage/download") {
      seen.log.push("download");
      seen.downloads.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { jobs: [{ id: "dj-1", interval: "1-MINUTE", reused: false }], report: report() }, 202);
    }
    if (method === "GET" && path === "/data/jobs/dj-1") {
      polls += 1;
      return ok(route, { id: "dj-1", state: polls < 2 ? "running" : "completed", progress: polls < 2 ? 0.5 : 1, message: polls < 2 ? "BTCUSDT 1m: page 1" : "BTCUSDT: +1440 bars" });
    }
    if (method === "POST" && path === "/backtests/preflight") {
      seen.log.push("preflight");
      const r = script.preflight ? script.preflight() : { body: { warnings: [], checked: true } };
      return ok(route, r.body, r.status ?? 200);
    }
    if (method === "POST" && path === "/backtests") {
      seen.log.push("run");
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

test("the instrument override says it changes the traded coin only and names the other coins", async ({ page }) => {
  await mockRun(page, {});
  const note = page.getByTestId("override-note");
  await expect(note).toContainText("This changes the TRADED coin only");
  await expect(note).toContainText("other coins (BTC)");
});

test("the data check lists the other coin's series with its symbol and message, and the download fetches it before the run", async ({ page }) => {
  const seen = await mockRun(page, { coverage: () => ({ body: report() }) });
  await runButton(page).click();
  const panel = page.getByTestId("missing-data");
  await expect(panel).toBeVisible();
  await expect(page.getByTestId("missing-lines").locator("li")).toHaveText(["BTCUSDT 1-minute candles (other coin): 2026-10-01 → 2026-10-02, about 1,440"]);
  await expect(page.getByTestId("missing-coin-messages")).toContainText(BTC_MESSAGE);
  await expect(panel).toContainText("The strategy also reads other coins (Market bars blocks)");
  expect(seen.runs).toHaveLength(0);
  await page.getByTestId("download-missing").click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.downloads).toHaveLength(1);
  expect(seen.downloads[0]).toMatchObject({ purpose: "backtest", strategy_id: STRATEGY_ID, version: 1, instrument_id: SOL });
  expect(seen.log.indexOf("download")).toBeLessThan(seen.log.indexOf("run"));
});

test("409 feed_data_missing from the run lists every coin with its message, as a panel and not a toast", async ({ page }) => {
  const seen = await mockRun(page, {
    create: () => ({
      status: 409,
      body: {
        error: "feed_data_missing",
        message: `${BTC_MESSAGE}; ETHUSDT (Market bars block 'eth'): history missing at the start`,
        feeds: [
          { feed: 1, node_id: "btc", instrument_id: BTC, bar_type: "x", reason: "absent", needed: 1440, present: 0, missing: [{ first: "2026-10-01T00:00:00Z", last: "2026-10-02T00:00:00Z", count: 1440 }], message: BTC_MESSAGE },
          { feed: 2, node_id: "eth", instrument_id: "ETHUSDT-LINEAR.BYBIT", bar_type: "y", reason: "history", needed: 25, present: 3, missing: [], message: "ETHUSDT (Market bars block 'eth'): history missing at the start" },
        ],
      },
    }),
  });
  await runButton(page).click();
  const panel = page.getByTestId("feed-refusal");
  await expect(panel).toHaveAttribute("data-kind", "feed_data_missing");
  await expect(panel).toContainText("Data missing for the other coins");
  await expect(page.getByTestId("feed-refusal-lines").locator("li")).toHaveText([BTC_MESSAGE, "ETHUSDT (Market bars block 'eth'): history missing at the start"]);
  await expect(page.getByTestId("feed-refusal-hint")).toContainText("Download the missing series");
  expect(seen.runs).toHaveLength(1);
  await panel.getByRole("button", { name: "Dismiss" }).click();
  await expect(panel).toHaveCount(0);
});

test("422 feed_instrument_conflict is shown with the override explanation", async ({ page }) => {
  await mockRun(page, { create: () => ({ status: 422, body: { error: "feed_instrument_conflict", message: "BTCUSDT-LINEAR.BYBIT is one of the strategy's other coins (Market bars block 'btc'): the instrument of a run is the traded coin" } }) });
  await runButton(page).click();
  const panel = page.getByTestId("feed-refusal");
  await expect(panel).toHaveAttribute("data-kind", "feed_instrument_conflict");
  await expect(page.getByTestId("feed-refusal-lines")).toContainText("is one of the strategy's other coins");
  await expect(page.getByTestId("feed-refusal-hint")).toContainText("changes the TRADED coin only");
});

test("422 feeds_too_many_bars from the pre-flight shows the API's message as given and nothing is posted", async ({ page }) => {
  const seen = await mockRun(page, { preflight: () => ({ status: 422, body: { error: "feeds_too_many_bars", message: "the period needs 7,777 bars across the coins; at most 4,321 are allowed (figures made up by this test)", bars: 7777, limit: 4321 } }) });
  await runButton(page).click();
  const panel = page.getByTestId("feed-refusal");
  await expect(panel).toHaveAttribute("data-kind", "feeds_too_many_bars");
  await expect(panel).toContainText("Too many bars with the other coins");
  await expect(page.getByTestId("feed-refusal-lines").locator("li")).toHaveText(["the period needs 7,777 bars across the coins; at most 4,321 are allowed (figures made up by this test)"]);
  expect(seen.runs).toHaveLength(0);
});

test("the pre-flight shows its other-coins line and its missing-data warning, and Run anyway posts the run", async ({ page }) => {
  const seen = await mockRun(page, {
    preflight: () => ({
      body: {
        warnings: [{ severity: "warning", code: "feed_data_missing", message: BTC_MESSAGE }],
        checked: true,
        other_coins: { coins: [{ index: 1, node_id: "btc", instrument_id: BTC, base_interval: "1-MINUTE" }], data_ok: false, problems: [{ feed: 1, node_id: "btc", instrument_id: BTC, reason: "absent", message: BTC_MESSAGE }], warnings: [] },
      },
    }),
  });
  await runButton(page).click();
  const panel = page.getByTestId("sizing-warnings");
  await expect(panel).toContainText(BTC_MESSAGE);
  await expect(page.getByTestId("preflight-other-coins")).toHaveText("Other coins: BTC (1-MINUTE) · 1 problem");
  expect(seen.runs).toHaveLength(0);
  await page.getByRole("button", { name: "Run anyway" }).click();
  await expect.poll(() => seen.runs.length).toBe(1);
});

test("a job that loads the other coins shows the new phase between loading data and running", async ({ page }) => {
  // the real sequence of the worker (runner.execute): loading_data (0.1), loading_other_coins (0.15), running (0.25)
  let j = job({ phase: "loading_data", progress: 0.1 });
  await mockRun(page, { create: () => ({ status: 202, body: j }), job: () => j });
  await runButton(page).click();
  const steps = page.locator(".row.wrap.mono", { hasText: "validating" });
  await expect(steps).toContainText("› loading data");
  j = job({ phase: "loading_other_coins", progress: 0.15 });
  await expect(steps).toContainText("› loading other coins");
  await expect(steps).toContainText("✓ loading data");
  await expect(steps).toContainText("· running");
  j = job({ phase: "running", progress: 0.25 });
  // it never steps back: the phase stays in the list, done, while the engine runs
  await expect(steps).toContainText("› running");
  await expect(steps).toContainText("✓ loading other coins");
});

test("a result whose per-coin objects lack keys or carry the new ones renders without NaN or undefined", async ({ page }) => {
  const summary = {
    starting_balance: 1000, ending_equity: 1010, net_pnl: 10, return_pct: 1, realized_pnl: 10, max_drawdown: 5, max_drawdown_pct: 0.5, sharpe: 1, sortino: 1, win_rate: 1, trades: 1, winning_trades: 1, losing_trades: 0,
    profit_factor: null, avg_win: 10, avg_loss: null, expectancy: 10, fees_total: 0.1, orders: 2, fills: 2, open_position: null, bars: 100, period_start: "2026-10-09T08:54:00.000Z", period_end: "2026-10-09T12:00:00.000Z", ratio_method: "x",
  };
  const done = job({ state: "completed", phase: "finished", progress: 1, finished_at: now, summary });
  await mockRun(page, {
    create: () => ({ status: 202, body: done }),
    job: () => done,
    result: {
      status: "completed", summary, equity: [], bars: [], bars_downsampled: false, markers: [], trades: [], orders: [],
      warnings: [{ severity: "warning", code: "supplementary_coin_gaps", message: "the other coins' data has gaps (text of the API)" }],
      meta: {
        instrument_id: SOL,
        bar_type: `${SOL}-1-MINUTE-LAST-EXTERNAL`,
        elapsed_secs: 3.2,
        code_sha256: "a".repeat(64),
        feeds: {
          coins: [
            { instrument_id: BTC, bars: 500, surprise_key: { nested: true } },
            { feed: 2, node_id: "eth", instrument_id: "ETHUSDT-LINEAR.BYBIT", bars: 900, history_bars: 25, holes: 4, late: 0, missing_before_first: 1200, missing_after_last: 3 },
          ],
          timeouts: 1,
          mystery: 7,
        },
      },
    },
  });
  await runButton(page).click();
  await expect(page.getByTestId("feeds-meta")).toHaveText(" · Other coins: BTC 500 bars, ETH 900 bars");
  await expect(page.getByTestId("feed-gaps-counters")).toHaveText(" (timeouts 1)");
  await expect(page.getByTestId("feeds-detail").locator("li")).toHaveText([
    `BTC (${BTC}): 500 bars, – of history, holes –, late –`,
    "ETH (ETHUSDT-LINEAR.BYBIT, block eth): 900 bars, 25 of history, 4 holes, 0 late, 1,200 missing before the first bar, 3 missing after the last bar",
  ]);
  await expect(page.getByTestId("feeds-detail")).not.toContainText(/NaN|undefined/);
});

test("a finished run lists the other coins it read and warns about gaps with the counters", async ({ page }) => {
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
      warnings: [{ severity: "warning", code: "supplementary_coin_gaps", message: "the other coins' data has gaps: BTCUSDT: 3 bar(s) missing. The traded coin's bar then waited up to the sync limit (2 time(s) it ran out)." }],
      meta: {
        instrument_id: SOL,
        bar_type: `${SOL}-1-MINUTE-LAST-EXTERNAL`,
        elapsed_secs: 3.2,
        code_sha256: "a".repeat(64),
        feeds: { coins: [{ feed: 1, node_id: "btc", instrument_id: BTC, bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`, bars: 43200, history_bars: 25, holes: 3, late: 1 }], deferred: 5, timeouts: 2, ignored: 0, holes: 3, late: 1 },
      },
    },
  });
  await runButton(page).click();
  await expect(page.getByTestId("feeds-meta")).toHaveText(" · Other coins: BTC 43,200 bars");
  await expect(page.getByTestId("feed-gaps-warning")).toContainText("the other coins' data has gaps: BTCUSDT: 3 bar(s) missing");
  await expect(page.getByTestId("feed-gaps-counters")).toHaveText(" (deferred 5 · timeouts 2 · ignored 0 · holes 3 · late 1)");
  await expect(page.getByTestId("feeds-detail").locator("li")).toHaveText([`BTC (${BTC}, block btc): 43,200 bars, 25 of history, 3 holes, 1 late`]);
});

test("the other coin still lacks more than 2 % after the download: listed again as not delivered, no run", async ({ page }) => {
  const seen = await mockRun(page, { coverage: () => ({ body: report() }) });
  // the check after the download says the same as the one before it
  await page.route("**/api/coverage/check", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(report()) }));
  await runButton(page).click();
  await page.getByTestId("download-missing").click();
  await expect(page.getByTestId("missing-data")).toContainText("Bybit did not deliver these candles");
  await expect(page.getByTestId("missing-coin-messages")).toContainText(BTC_MESSAGE);
  await expect(page.getByTestId("download-missing")).toHaveText("Try the download again");
  expect(seen.downloads).toHaveLength(1);
  expect(seen.runs).toHaveLength(0);
});
