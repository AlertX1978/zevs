// Second candles recorded by the node (Patch 1.1a) are INTERNAL series in the catalog. Since Patch 1.1b the
// Backtest page offers the recorded 5/10/15/30-second ones next to the downloaded EXTERNAL series; any other
// INTERNAL series (for example 1-second readings) stays hidden. (second-intervals.spec.ts covers the form.)

import { expect, test } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const series = (interval: string, source: "EXTERNAL" | "INTERNAL", rows: number) => ({
  bar_type: `BTCUSDT-LINEAR.BYBIT-${interval}-LAST-${source}`,
  instrument_id: "BTCUSDT-LINEAR.BYBIT",
  interval,
  price_type: "LAST",
  aggregation_source: source,
  start: "2026-11-04T10:00:00Z",
  end: "2026-11-04T15:00:00Z",
  segments: [{ start: "2026-11-04T10:00:00Z", end: "2026-11-04T15:00:00Z" }],
  rows,
});

test("the Backtest bar type list offers EXTERNAL series and the recorded 5/10/15/30-second candles only", async ({ page }) => {
  await mockApi(page);
  await page.route("**/api/data/catalog", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        instruments: [{ instrument_id: "BTCUSDT-LINEAR.BYBIT", type: "CryptoPerpetual", price_precision: 2, size_precision: 3, base_currency: "BTC", quote_currency: "USDT" }],
        bar_types: [series("1-MINUTE", "EXTERNAL", 300), series("5-SECOND", "INTERNAL", 3600), series("30-SECOND", "INTERNAL", 600), series("1-SECOND", "INTERNAL", 9)],
      }),
    }),
  );
  const empty = (key: string) => (route: import("@playwright/test").Route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ [key]: [] }) });
  await page.route("**/api/strategies", empty("strategies"));
  await page.route("**/api/backtests", empty("backtests"));
  await page.goto("/backtest");
  const bars = page.locator("option", { hasText: "bars" });
  await expect(bars).toHaveCount(3);
  const texts = (await bars.allTextContents()).map((t) => t.replace(/[,\s\u00a0]/g, "")).sort();
  expect(texts).toEqual(["1-MINUTE·300bars", "30-SECOND·600bars", "5-SECOND·3600bars"].sort());
  await expect(page.locator("option", { hasText: "1-SECOND" })).toHaveCount(0);
});
