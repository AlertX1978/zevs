// Patch 2.8: volume blocks (Volume Profile POC, VWAP, OBV) are pre-warmed from klines at a live start.
// /api is mocked. The Deploy wizard names it next to the warm-up estimate and gives the fallback history size;
// strategies without such blocks show no extra row.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ok = (route: Route, body: unknown) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });

const strategy = { id: STRATEGY_ID, name: "week POC", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: false };
const version = (info: Record<string, unknown>) => ({
  strategy_id: STRATEGY_ID,
  version: 1,
  graph: { schema_version: 1, name: "week POC", nodes: [], edges: [] },
  graph_sha256: "b".repeat(64),
  code_sha256: "a".repeat(64),
  compiler_version: 22,
  compile_ok: true,
  errors: [],
  warnings: [],
  info: { instrument_id: BTC, interval: "1-MINUTE", places_orders: false, order_action_nodes: [], second_bars: false, live_warmup_seconds: null, ...info },
  created_at: now,
  note: null,
});

async function mockWizard(page: Page, info: Record<string, unknown>) {
  await mockApi(page);
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/settings") return ok(route, { ...baseSettings });
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [{ version: 1, graph_sha256: "b".repeat(64), code_sha256: "a".repeat(64), compile_ok: true, created_at: now, note: null }] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version(info));
    }
    return route.fallback();
  });
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.getByTestId("warmup-line")).toBeVisible();
}

test("wizard: a strategy with a week POC says the volume blocks are pre-warmed from klines", async ({ page }) => {
  await mockWizard(page, { warmup_bars: 20160, warmup_bars_other: 2 });
  await expect(page.getByTestId("warmup-line")).toHaveText("20160 bars");
  const line = page.getByTestId("volume-prewarm-line");
  await expect(line).toBeVisible();
  await expect(line).toContainText("Pre-warmed from klines at start");
  await expect(line).toContainText("only 2 bars of history");
  await expect(line).toContainText("full 20160-bar history is loaded instead");
});

test("wizard: a strategy without volume blocks shows no pre-warm row", async ({ page }) => {
  await mockWizard(page, { warmup_bars: 30 });
  await expect(page.getByTestId("warmup-line")).toHaveText("30 bars");
  await expect(page.getByTestId("volume-prewarm-line")).toHaveCount(0);
});
