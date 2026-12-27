// Patch 1.1b: strategies and backtests on 5/10/15/30-second candles. /api is mocked.
//  - Builder: the Bars node offers the second intervals (and still the minute ones).
//  - Backtest: the recorded second series are selectable, other INTERNAL series stay hidden, and the form sends
//    the second interval.
//  - Deploy wizard: a second-candle strategy shows the live warm-up estimate and refuses an instrument that does
//    not record the interval (message from Settings -> Market data), with the API refusal shown as well.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ok = (route: Route, body: unknown) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });

const series = (interval: string, source: "EXTERNAL" | "INTERNAL", rows: number) => ({
  bar_type: `${BTC}-${interval}-LAST-${source}`,
  instrument_id: BTC,
  interval,
  price_type: "LAST",
  aggregation_source: source,
  start: "2026-11-04T10:00:00Z",
  end: "2026-11-04T15:00:00Z",
  segments: [{ start: "2026-11-04T10:00:00Z", end: "2026-11-04T15:00:00Z" }],
  rows,
});

test("builder: the Bars interval lists 5/10/15/30-SECOND and the minute intervals", async ({ page }) => {
  const node = (id: string, type: string, params: Record<string, unknown>, x: number, y: number) => ({ id, type, params, position: { x, y } });
  await mockApi(page, { graph: { schema_version: 1, name: "e2e strategy", nodes: [node("src", "bars", { instrument_id: BTC, interval: "1-MINUTE" }, 0, 0)], edges: [] } });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await page.locator('.react-flow__node[data-id="src"]').click();
  const timeframe1 = page.getByLabel("Timeframe 1", { exact: true }); // Patch 2.4d-1: the Bars block has four timeframe slots
  const options = timeframe1.locator("option");
  await expect(options.first()).toHaveText("5-SECOND");
  const all = await options.allTextContents();
  expect(all.slice(0, 4)).toEqual(["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"]);
  expect(all).toContain("1-MINUTE");
  expect(all).toContain("1-DAY");
  const select = timeframe1;
  await expect(select).toHaveValue("1-MINUTE");
  await select.selectOption("15-SECOND");
  await expect(select).toHaveValue("15-SECOND");
});

test("backtest: recorded second series are selectable, other INTERNAL series stay hidden, and the form sends the interval", async ({ page }) => {
  await mockApi(page);
  const posted: Record<string, unknown>[] = [];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET" && path === "/data/catalog") {
      return ok(route, {
        instruments: [{ instrument_id: BTC, type: "CryptoPerpetual", price_precision: 2, size_precision: 3, base_currency: "BTC", quote_currency: "USDT" }],
        bar_types: [series("1-MINUTE", "EXTERNAL", 300), series("5-SECOND", "INTERNAL", 3600), series("30-SECOND", "INTERNAL", 600), series("1-SECOND", "INTERNAL", 9)],
      });
    }
    if (req.method() === "GET" && path === "/strategies") return ok(route, { strategies: [] });
    if (req.method() === "GET" && path === "/backtests") return ok(route, { backtests: [] });
    if (req.method() === "POST" && path === "/backtests") {
      posted.push(req.postDataJSON() as Record<string, unknown>);
      return route.fulfill({ status: 422, contentType: "application/json", body: JSON.stringify({ error: "no_data", message: "e2e stop" }) });
    }
    return route.fallback();
  });
  await page.goto("/backtest");
  const bars = page.locator("option", { hasText: "bars" });
  await expect(bars).toHaveCount(3);
  // thousands separators depend on the locale: compare without them
  const texts = (await bars.allTextContents()).map((t) => t.replace(/[,\s\u00a0]/g, "")).sort();
  expect(texts).toEqual(["1-MINUTE·300bars", "30-SECOND·600bars", "5-SECOND·3600bars"].sort());
  await expect(page.getByText("1-SECOND")).toHaveCount(0); // an INTERNAL series outside 5/10/15/30 s is not offered

  // pick the 5-second series: the note about recorded candles appears and the interval is what the form sends
  const barType = page.locator("select.select").filter({ has: page.locator("option", { hasText: "5-SECOND" }) });
  await barType.selectOption("5-SECOND");
  await expect(page.getByTestId("second-series-note")).toContainText("recorded live by the node");
  await page.getByRole("button", { name: /^Custom code/ }).click();
  await page.locator("textarea").first().fill("# custom strategy code that is long enough\nclass S: pass\n");
  await page.getByRole("button", { name: /Run backtest/ }).click();
  await expect.poll(() => posted.length).toBe(1);
  expect(posted[0]).toMatchObject({ instrument_id: BTC, interval: "5-SECOND", source: "custom" });
});

// ---------------------------------------------------------------------------------- deploy wizard

const strategy = { id: STRATEGY_ID, name: "5s strategy", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "5-SECOND", places_orders: false };
const version = {
  strategy_id: STRATEGY_ID,
  version: 1,
  graph: { schema_version: 1, name: "5s strategy", nodes: [], edges: [] },
  graph_sha256: "b".repeat(64),
  code_sha256: "a".repeat(64),
  compiler_version: 8,
  compile_ok: true,
  errors: [],
  warnings: [],
  info: { instrument_id: BTC, interval: "5-SECOND", warmup_bars: 30, places_orders: false, order_action_nodes: [], second_bars: true, live_warmup_seconds: 155 },
  created_at: now,
  note: null,
};

const marketDoc = (intervals: string[], recording = true) => ({
  pending: false,
  intervals: ["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"],
  live_interval: "1-SECOND",
  instruments: [{ instrument_id: BTC, source: "recorded", intervals, explicit: true }],
  node: { available: true, recording, second_candles_enabled: recording, applied: true },
});

async function mockWizard(page: Page, doc: unknown, deployReply?: { status: number; body: unknown }) {
  await mockApi(page);
  const sent: Record<string, unknown>[] = [];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/settings") return ok(route, { ...baseSettings });
      if (path === "/settings/market-data") return ok(route, doc);
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [{ version: 1, graph_sha256: version.graph_sha256, code_sha256: version.code_sha256, compile_ok: true, created_at: now, note: null }] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    }
    if (req.method() === "POST" && path === "/deployments") {
      sent.push(req.postDataJSON() as Record<string, unknown>);
      const reply = deployReply ?? { status: 200, body: { validated: true, written: false, orders_enabled: false } };
      return route.fulfill({ status: reply.status, contentType: "application/json", body: JSON.stringify(reply.body) });
    }
    return route.fallback();
  });
  return sent;
}

async function toTargetStep(page: Page) {
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.getByTestId("warmup-line")).toBeVisible();
}

test("wizard: a second-candle strategy shows the live warm-up estimate", async ({ page }) => {
  await mockWizard(page, marketDoc(["5-SECOND", "10-SECOND"]));
  await toTargetStep(page);
  await expect(page.getByTestId("warmup-line")).toContainText("31 bars, no exchange history");
  await expect(page.getByTestId("warmup-line")).toContainText("about 2.6 minutes");
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("second-warmup-note")).toContainText("5-SECOND candles");
  await expect(page.getByTestId("second-recording-problem")).toHaveCount(0);
  const input = page.locator("input.mono").first();
  await input.fill(BTC);
  await expect(page.getByRole("button", { name: "Next →" })).toBeEnabled();
  await page.getByRole("button", { name: "Next →" }).click(); // risk step: log-only strategy
  await page.getByRole("button", { name: "Review →" }).click();
  await expect(page.getByTestId("review-warmup")).toContainText("about 2.6 minutes");
});

test("wizard: an instrument that does not record the interval is refused with a clear message", async ({ page }) => {
  await mockWizard(page, marketDoc(["10-SECOND", "15-SECOND"]));
  await toTargetStep(page);
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("second-recording-problem")).toContainText("5-SECOND candles are not recorded for BTCUSDT-LINEAR.BYBIT");
  await expect(page.getByTestId("second-recording-problem")).toContainText("Settings → Market data");
  await expect(page.getByRole("button", { name: "Next →" })).toBeDisabled();
});

test("wizard: recording switched off on the node is refused", async ({ page }) => {
  await mockWizard(page, marketDoc(["5-SECOND"], false));
  await toTargetStep(page);
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("second-recording-problem")).toContainText("Bar recording is switched off on the node");
  await expect(page.getByTestId("second-recording-problem")).not.toContainText(".env");
  await expect(page.getByRole("button", { name: "Next →" })).toBeDisabled();
});

test("wizard: the API refusal second_candles_not_recorded is shown on validate", async ({ page }) => {
  const message = "5-SECOND candles are not recorded for BTCUSDT-LINEAR.BYBIT: this strategy needs them.";
  const sent = await mockWizard(page, marketDoc(["5-SECOND"]), { status: 422, body: { error: "second_candles_not_recorded", message } });
  await toTargetStep(page);
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Review →" }).click();
  await page.getByRole("button", { name: /^Validate/ }).click();
  await expect(page.getByText("second_candles_not_recorded")).toBeVisible();
  await expect(page.locator("#main").getByText(message)).toBeVisible();
  expect(sent.at(-1)).toMatchObject({ validate_only: true, instrument_id: BTC });
});

test("wizard: minute strategies show no second-candle notes", async ({ page }) => {
  await mockWizard(page, marketDoc([]));
  await page.route("**/api/strategies/*/versions/1", (route) => ok(route, { ...version, info: { ...version.info, interval: "1-MINUTE", second_bars: false, live_warmup_seconds: null } }));
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.getByTestId("warmup-line")).toHaveText("30 bars");
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("second-warmup-note")).toHaveCount(0);
  await expect(page.getByTestId("second-recording-problem")).toHaveCount(0);
});
