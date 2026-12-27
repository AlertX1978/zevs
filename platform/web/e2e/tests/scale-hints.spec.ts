// Patch D5: bounded output ports (RSI 0-100) carry a range tag on the node, and a Constant that feeds
// a condition compared with such a port shows a scale hint in the Inspector.

import { expect, test } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

test("RSI shows its 0–100 range tag; EMA (price scale) shows none", async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await page.locator(".pal-item", { hasText: "RSI" }).click();
  await page.locator(".pal-item", { hasText: "EMA" }).first().click();
  await expect(page.locator(".react-flow__node")).toHaveCount(2);
  await expect(page.locator(".react-flow__node").filter({ hasText: "RSI" }).locator(".sn-range")).toHaveText("0–100");
  await expect(page.locator(".react-flow__node").filter({ hasText: "EMA" }).locator(".sn-range")).toHaveCount(0);
});
