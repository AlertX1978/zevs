// Patch D45a: the new `market_bars` block ("Market bars (other coin)") reaches the web only through the node
// catalog (GET /api/nodes, mocked from fixtures/nodes.json, which is the registry). The Builder knows nothing
// special about it yet (its own UI is Patch D45c): this only pins that the palette lists it, that it can be
// added and shows its parameters and four Bar outputs, and that nothing throws on the page.

import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const NODE = (id: string) => `.react-flow__node[data-id="${id}"]`;
const item = (page: Page, label: string) => page.locator(".pal-item").filter({ has: page.getByText(label, { exact: true }) });

test("the palette lists the Market bars block with four Bar outputs and it can be added without errors", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(item(page, "Market bars (other coin)")).toHaveCount(1);
  await expect(item(page, "Market bars (other coin)").locator(".pdot.bar")).toHaveCount(4);
  await expect(item(page, "Bars")).toHaveCount(1); // the main block is still there, still one
  await item(page, "Market bars (other coin)").click();
  const block = page.locator(NODE("market_bars"));
  await expect(block).toHaveCount(1);
  await expect(block).toContainText("Market bars (other coin)");
  await expect(page.locator("input[list]").first()).toHaveValue("ETHUSDT-LINEAR.BYBIT"); // the Inspector opened on it
  expect(errors).toEqual([]);
});

test("a graph with the block loads and renders", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await item(page, "Market bars (other coin)").click();
  await item(page, "Price field").click();
  await expect(page.locator(NODE("market_bars"))).toHaveCount(1);
  await expect(page.locator(NODE("price"))).toHaveCount(1);
  expect(errors).toEqual([]);
});
