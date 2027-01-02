// Patch D14: backtest KPIs and equity / drawdown curves by Long and Short. A stored result with `by_side`
// shows the All | Long | Short table and four legend-toggled curves (equity (All) mark-to-market, All realised,
// Longs, Shorts); a result stored before D14 is derived from its trades when they are complete, otherwise the
// table says to re-run; the comparison table has Long / Short rows.

import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi, mockBacktests, type MockBacktest } from "../mock-api.ts";

const NEW_ID = "33333333-3333-4333-8333-333333333333";
const OLD_ID = "44444444-4444-4444-8444-444444444444";
const CUT_ID = "55555555-5555-4555-8555-555555555555";
const now = 1_800_000_000;
const START = 1000;
const periodStart = "2025-10-09T08:54:00.000Z";
const periodEnd = "2025-10-09T12:00:00.000Z";
const sec = (iso: string) => Math.floor(Date.parse(iso) / 1000);

const summary = (trades: number) => ({
  starting_balance: START, ending_equity: 1060, net_pnl: 60, return_pct: 6, realized_pnl: 60, max_drawdown: 40, max_drawdown_pct: 3.6,
  sharpe: 1.1, sortino: 1.5, win_rate: 0.5, trades, winning_trades: 1, losing_trades: 1, profit_factor: 2.5, avg_win: 100, avg_loss: -40, expectancy: 30,
  fees_total: 1.5, orders: 4, fills: 4, open_position: null, bars: 100, period_start: periodStart, period_end: periodEnd, ratio_method: "x",
});

// One long that won 100 (closed 09:00) and one short that lost 40 (closed 09:30), commissions already in the pnl.
const trade = (id: number, side: "LONG" | "SHORT", pnl: number, exit: string, duration: number) => ({
  id, side, qty: 1, entry_time: new Date(Date.parse(exit) - duration * 1000).toISOString(), entry_price: 100, exit_time: exit, exit_price: 101, pnl, return_pct: 0.1, fees: 0.5, duration_s: duration,
});
const trades = [trade(1, "LONG", 100, "2025-10-09T09:00:00.000Z", 600), trade(2, "SHORT", -40, "2025-10-09T09:30:00.000Z", 1200)];

const blank = { win_rate: null, profit_factor: null, profit_factor_infinite: false, gross_win: 0, gross_loss: 0, avg_win: null, avg_loss: null, avg_win_loss_ratio: null, largest_win: null, largest_loss: null, avg_duration_s: null };
const stats = {
  all: { ...blank, trades: 2, winning_trades: 1, losing_trades: 1, win_rate: 0.5, profit_factor: 2.5, gross_win: 100, gross_loss: 40, avg_win: 100, avg_loss: -40, avg_win_loss_ratio: 2.5, net_pnl: 60, largest_win: 100, largest_loss: -40, avg_duration_s: 900, max_drawdown: 40, max_drawdown_pct: (40 / 1100) * 100, max_equity: 1100, final_equity: 1060 },
  long: { ...blank, trades: 1, winning_trades: 1, losing_trades: 0, win_rate: 1, profit_factor_infinite: true, gross_win: 100, avg_win: 100, net_pnl: 100, largest_win: 100, avg_duration_s: 600, max_drawdown: 0, max_drawdown_pct: 0, max_equity: 1100, final_equity: 1100 },
  short: { ...blank, trades: 1, winning_trades: 0, losing_trades: 1, win_rate: 0, profit_factor: 0, gross_loss: 40, avg_loss: -40, net_pnl: -40, largest_loss: -40, avg_duration_s: 1200, max_drawdown: 40, max_drawdown_pct: 4, max_equity: 1000, final_equity: 960 },
};
const t1 = sec(trades[0].exit_time);
const t2 = sec(trades[1].exit_time);
const p0 = sec(periodStart);
const p1 = sec(periodEnd);
const curves = {
  all: [{ t: p0, v: 1000 }, { t: t1, v: 1100 }, { t: t2, v: 1060 }, { t: p1, v: 1060 }],
  long: [{ t: p0, v: 1000 }, { t: t1, v: 1100 }, { t: p1, v: 1100 }],
  short: [{ t: p0, v: 1000 }, { t: t2, v: 960 }, { t: p1, v: 960 }],
};
const equity = [{ t: p0 + 60, v: 1000 }, { t: t1, v: 1105 }, { t: t2, v: 1062 }, { t: p1, v: 1060 }];

const job = (id: string, name: string, s: ReturnType<typeof summary>) => ({
  id, name, source: "compiled", strategy_id: STRATEGY_ID, strategy_version: 1, code_sha256: "a".repeat(64), state: "completed", phase: "done", progress: 1, error: null, created_at: now, finished_at: now, params: {}, summary: s,
});
const meta = { instrument_id: "BTCUSDT-LINEAR.BYBIT", bar_type: "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL", elapsed_secs: 1.2, code_sha256: "a".repeat(64) };
const base = { status: "completed", equity, bars: [], bars_downsampled: false, markers: [], orders: [], meta };

const newRun: MockBacktest = {
  job: job(NEW_ID, "new run", summary(2)),
  result: { ...base, summary: summary(2), trades, by_side: { basis: "realised_at_close", stats, curves, mark_to_market: { max_drawdown: 40, max_drawdown_pct: 3.6, max_equity: 1105, final_equity: 1060 } } },
};
// stored before D14: no by_side, but the complete trade list
const oldRun: MockBacktest = { job: job(OLD_ID, "old run", summary(2)), result: { ...base, summary: summary(2), trades } };
// stored before D14 and the trade list was cut (summary says 5 trades, only 2 are stored)
const cutRun: MockBacktest = { job: job(CUT_ID, "cut run", summary(5)), result: { ...base, summary: summary(5), trades } };

async function open(page: Page, items: MockBacktest[], id: string) {
  await mockApi(page);
  await mockBacktests(page, items);
  await page.goto(`/backtest?id=${id}`);
}

const cell = (page: Page, kpi: string, side: string) => page.locator(`td[data-kpi="${kpi}"][data-side="${side}"]`);

async function expectTable(page: Page) {
  const table = page.getByTestId("side-kpis");
  await expect(table.locator("thead th")).toHaveText(["Metric", "All", "Long", "Short"]);
  const rows: [string, string, string, string][] = [
    ["trades", "2", "1", "1"],
    ["win_rate", "50.0%", "100.0%", "0.0%"],
    ["profit_factor", "2.50", "∞", "0.00"],
    ["avg_win", "+100.00", "+100.00", "—"],
    ["avg_loss", "-40.00", "—", "-40.00"],
    ["ratio", "2.50", "—", "—"],
    ["net_pnl", "+60.00", "+100.00", "-40.00"],
    ["max_dd", "40.00 (3.64%)", "0.00 (0.00%)", "40.00 (4.00%)"],
    ["max_equity", "1,100.00", "1,100.00", "1,000.00"],
    ["final_equity", "1,060.00", "1,100.00", "960.00"],
    ["largest_win", "+100.00", "+100.00", "—"],
    ["largest_loss", "-40.00", "—", "-40.00"],
    ["avg_duration", "15m 00s", "10m 00s", "20m 00s"],
  ];
  for (const [kpi, all, long, short] of rows) {
    await expect(cell(page, kpi, "all"), kpi).toHaveText(all);
    await expect(cell(page, kpi, "long"), kpi).toHaveText(long);
    await expect(cell(page, kpi, "short"), kpi).toHaveText(short);
  }
}

test("a stored result shows the All | Long | Short table and the three curves with a legend that toggles them", async ({ page }) => {
  await open(page, [newRun], NEW_ID);
  await expectTable(page);
  await expect(page.getByTestId("side-kpis")).toHaveAttribute("data-source", "stored");

  const chart = page.getByTestId("equity-chart");
  await expect(chart).toHaveAttribute("data-series", "mtm,all,long,short");
  await expect(chart.locator("canvas").first()).toBeVisible();
  // every series sits on the equity curve's 4 timestamps (extra times would warp the mark-to-market line)
  await expect(chart).toHaveAttribute("data-counts", "4,4,4,4");
  for (const [key, label] of [["mtm", "Equity (All, mark-to-market)"], ["all", "Equity (All, realised)"], ["long", "Equity Longs"], ["short", "Equity Shorts"]]) {
    await expect(page.getByTestId(`legend-${key}`)).toHaveText(label);
    await expect(page.getByTestId(`legend-${key}`)).toHaveAttribute("aria-pressed", "true");
  }

  await page.getByTestId("legend-long").click();
  await expect(page.getByTestId("legend-long")).toHaveAttribute("aria-pressed", "false");
  await expect(chart).toHaveAttribute("data-hidden", "long");
  await page.getByTestId("legend-short").click();
  await expect(chart).toHaveAttribute("data-hidden", "long,short");
  await page.getByTestId("legend-long").click();
  await expect(chart).toHaveAttribute("data-hidden", "short");
  await expect(page.getByTestId("legend-long")).toHaveAttribute("aria-pressed", "true");
});

test("the info tooltip defines the per-side equity", async ({ page }) => {
  await open(page, [newRun], NEW_ID);
  const tip = page.getByTestId("equity-chart").getByTestId("info-tip");
  await tip.focus();
  const body = tip.locator(".info-tip-body");
  await expect(body).toBeVisible();
  await expect(body).toContainText("starting balance plus the cumulative net PnL (after commissions)");
  await expect(body).toContainText("mark-to-market");
  await expect(body).toContainText("opened on");
  await expect(body).toContainText("Equity (All, mark-to-market)");
  await expect(body).toContainText("Equity (All, realised)");
});

for (const width of [1440, 1100]) {
  test(`the info popovers stay inside the window at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await open(page, [newRun], NEW_ID);
    for (const tip of [page.getByTestId("equity-chart").getByTestId("info-tip"), page.getByTestId("side-kpis").getByTestId("info-tip")]) {
      await tip.focus();
      const body = tip.locator(".info-tip-body");
      await expect(body).toBeVisible();
      const box = await body.boundingBox();
      expect(box).not.toBeNull();
      expect(box!.x).toBeGreaterThanOrEqual(0);
      expect(box!.x + box!.width).toBeLessThanOrEqual(width);
    }
  });
}

test("the charts follow the width of their column", async ({ page }) => {
  await open(page, [newRun], NEW_ID);
  const box = page.getByTestId("equity-chart").locator(".chart-box");
  const canvasWidth = () => box.locator("canvas").first().evaluate((c) => c.getBoundingClientRect().width);
  await expect(box.locator("canvas").first()).toBeVisible();
  const wide = await box.evaluate((e) => e.clientWidth);
  await expect.poll(canvasWidth).toBeGreaterThan(wide - 80);
  await page.setViewportSize({ width: 1100, height: 900 });
  await expect.poll(() => box.evaluate((e) => e.clientWidth)).toBeLessThan(wide);
  const narrow = await box.evaluate((e) => e.clientWidth);
  await expect.poll(canvasWidth).toBeGreaterThan(narrow - 80);
  await expect.poll(canvasWidth).toBeLessThanOrEqual(narrow);
});

test("a result stored before D14 is derived from its complete trade list", async ({ page }) => {
  await open(page, [oldRun], OLD_ID);
  await expectTable(page);
  await expect(page.getByTestId("side-kpis")).toHaveAttribute("data-source", "computed");
  await expect(page.getByTestId("side-kpis")).toContainText("stored before per-side KPIs existed");
  await expect(page.getByTestId("equity-chart")).toHaveAttribute("data-series", "mtm,all,long,short");
});

test("a result stored before D14 whose trade list was cut says to re-run and still draws the equity", async ({ page }) => {
  await open(page, [cutRun], CUT_ID);
  await expect(page.getByTestId("side-kpis-unavailable")).toContainText("not available for this result — re-run the backtest");
  await expect(page.getByTestId("side-kpis")).toHaveCount(0);
  const chart = page.getByTestId("equity-chart");
  await expect(chart).toHaveAttribute("data-series", "mtm");
  await expect(chart.locator("canvas").first()).toBeVisible();
  await expect(page.getByTestId("legend-long")).toHaveCount(0);
  await expect(page.locator(".stat .k", { hasText: "Return" })).toBeVisible(); // the summary cards are untouched
});

test("the comparison table has Long and Short rows; runs without per-side data show a dash", async ({ page }) => {
  await open(page, [newRun, oldRun], NEW_ID);
  const boxes = page.getByRole("checkbox", { name: "Compare" });
  await boxes.nth(0).check();
  await boxes.nth(1).check();
  const win = (side: string) => page.getByTestId(`compare-${side}-win_rate`).locator("td");
  await expect(win("long")).toHaveText(["Win rate · Long", "100.0%", "—"]);
  await expect(win("short")).toHaveText(["Win rate · Short", "0.0%", "—"]);
  await expect(page.getByTestId("compare-long-profit_factor").locator("td")).toHaveText(["Profit factor · Long", "∞", "—"]);
  await expect(page.getByTestId("compare-short-net_pnl").locator("td")).toHaveText(["Net PnL · Short", "-40.00", "—"]);
  await expect(page.getByTestId("compare-short-max_dd").locator("td")).toHaveText(["Max drawdown · Short", "40.00 (4.00%)", "—"]);
});

// ---- runs that count funding by different rules -------------------------------------------------------------------
const funded = (run: MockBacktest, after: boolean): MockBacktest => {
  const s = { ...summary(2), funding_total: -1, net_pnl_before_funding: 61, ...(after ? { figures_after_funding: true } : {}) };
  return { job: { ...run.job, summary: s }, result: { ...run.result, summary: s } };
};
const compareBoth = async (page: Page, runs: MockBacktest[]) => {
  await open(page, runs, NEW_ID);
  const boxes = page.getByRole("checkbox", { name: "Compare" });
  await boxes.nth(0).check();
  await boxes.nth(1).check();
  await expect(page.getByTestId("compare-long-win_rate")).toBeVisible();
};

test("an old and a new funding result compared say that they count funding in different ways", async ({ page }) => {
  await compareBoth(page, [funded(newRun, true), funded(oldRun, false)]);
  await expect(page.getByTestId("compare-funding-note")).toHaveText(
    "These runs count funding in different ways. In the older ones the win rate, the profit factor and the Long / Short rows are before funding; in the newer ones they are after funding. Run the older backtest again to compare them.",
  );
});

test("two new funding results compared show no such note", async ({ page }) => {
  await compareBoth(page, [funded(newRun, true), funded(oldRun, true)]);
  await expect(page.getByTestId("compare-funding-note")).toHaveCount(0);
});
