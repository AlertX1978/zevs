// Patch 2.7: the help text of the exit blocks says what they do live (Bybit mark price, read once a
// second, no waiting for a bar close) and in a backtest (trade bars, fill at the level, gap at the open).

import { expect, test } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const base = {
  schema_version: 1,
  name: "live exits",
  nodes: [{ id: "src", type: "bars", params: { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE" }, position: { x: 0, y: 0 } }],
  edges: [],
};

for (const [label, needles] of [
  ["Stop loss %", ["Bybit mark price", "once a second", "without waiting for a bar to close", "fills at the stop level", "gaps through it"]],
  ["Take profit %", ["Bybit mark price", "once a second", "without waiting for a bar to close", "fills at the target level", "gaps through it"]],
  ["Armed trailing exit", ["mark price read once a second", "judged there", "ATR of the last closed bar", "trade bars, not mark price", "fills at the resting level"]],
] as const) {
  test(`${label}: the Inspector explains the live mark price and the backtest fill`, async ({ page }) => {
    await mockApi(page, { graph: base });
    await page.goto(`/builder?id=${STRATEGY_ID}`);
    await page.locator(".pal-item", { hasText: label }).first().click();
    await expect(page.getByRole("heading", { name: label })).toBeVisible();
    const help = page.locator("p.dim").filter({ hasText: "mark price" }).first();
    for (const text of needles) await expect(help).toContainText(text);
    // the palette search finds the block by those words too
    await page.getByLabel("Search nodes").fill("mark price");
    await expect(page.locator(".pal-item", { hasText: label })).toHaveCount(1);
  });
}

test("the armed trailing exit's arming field says which triggers run live", async ({ page }) => {
  await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await page.locator(".pal-item", { hasText: "Armed trailing exit" }).click();
  const hint = page.locator("label.field", { hasText: "Arm when" }).locator(".hint").first();
  await expect(hint).toContainText("read on the mark price once a second");
  await expect(hint).toContainText("judged on bar close");
});
