// Patch D45c: where the other coins of a strategy (Market bars blocks) are shown outside the Builder, Backtest and Deploy pages.
//  - the Strategies list: `SOLUSDT-LINEAR.BYBIT 1-MINUTE + BTC` (nothing added for a strategy without other coins, or on an older API);
// /api is mocked.

import { expect, test, type Page } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const SID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";
const SID2 = "dddddddd-dddd-4ddd-8ddd-dddddddddddd";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";

const row = (id: string, name: string, over: Record<string, unknown> = {}) => ({ id, name, created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: null, graph_sha256: null, instrument_id: SOL, interval: "1-MINUTE", places_orders: true, ...over });

test("the Strategies list shows the other coins next to the traded coin, and nothing for a strategy without any", async ({ page }) => {
  await mockApi(page);
  await page.route("**/api/strategies", async (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ strategies: [row(SID, "sol + btc", { other_coins: [BTC, ETH] }), row(SID2, "sol only"), row("cccccccc-cccc-4ccc-8ccc-cccccccccccc", "sol empty list", { other_coins: [] })] }),
    });
  });
  await page.goto("/strategies");
  const withCoins = page.locator("tr", { hasText: "sol + btc" });
  await expect(withCoins.getByTestId("other-coins")).toHaveText("+ BTC, ETH");
  await expect(withCoins).toContainText("SOLUSDT-LINEAR.BYBIT");
  await expect(withCoins.getByTestId("other-coins")).toHaveAttribute("title", "Also reads (never trades): BTCUSDT-LINEAR.BYBIT, ETHUSDT-LINEAR.BYBIT");
  await expect(page.locator("tr", { hasText: "sol only" }).getByTestId("other-coins")).toHaveCount(0);
  await expect(page.locator("tr", { hasText: "sol empty list" }).getByTestId("other-coins")).toHaveCount(0);
});

