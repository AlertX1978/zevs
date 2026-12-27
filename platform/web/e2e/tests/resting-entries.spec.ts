// Patch 2.4c-2 "Execution blocks, part 2": the palette lists Limit entry and Stop / breakout entry in the
// Action group, with their ports (when, size, and an optional Price / Level series input), the Inspector
// shows their parameters, and the help says how the resting order behaves. The catalog is the real one
// (fixtures/nodes.json).

import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const base = {
  schema_version: 1,
  name: "rest",
  nodes: [{ id: "src", type: "bars", params: { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE" }, position: { x: 0, y: 0 } }],
  edges: [],
};

const item = (page: Page, label: string) => page.locator(".pal-item").filter({ has: page.getByText(label, { exact: true }) });

test("the palette lists both resting entry blocks in the Action group, after the older actions", async ({ page }) => {
  await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  for (const label of ["Limit entry", "Stop / breakout entry"]) await expect(item(page, label), label).toHaveCount(1);
  const order = await page.locator(".palette h4, .palette .pal-item > span:first-child").allInnerTexts();
  const actionAt = order.findIndex((t) => /^action/i.test(t));
  const riskAt = order.findIndex((t) => /^risk/i.test(t));
  for (const label of ["Limit entry", "Stop / breakout entry"]) {
    expect(order.indexOf(label), label).toBeGreaterThan(actionAt);
    expect(order.indexOf(label), label).toBeLessThan(riskAt);
  }
  expect(order.indexOf("Limit entry")).toBeGreaterThan(order.indexOf("Cancel open orders"));
});

test("the palette search finds them by what they do without catching the older blocks", async ({ page }) => {
  await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  const search = page.getByLabel("Search nodes");
  await search.fill("post-only");
  await expect(page.locator(".pal-item")).toHaveText([/Limit entry/]);
  await search.fill("breaks out");
  await expect(page.locator(".pal-item")).toHaveText([/Stop \/ breakout entry/]);
  await search.fill("one entry order rests");
  await expect(page.locator(".pal-item")).toHaveCount(2);
  // the searches of the older tests still find only their own blocks
  await search.fill("blocks new entries");
  await expect(page.locator(".pal-item")).toHaveText([/Daily loss limit/, /Max trades per day/]);
  await search.fill("break-even stop");
  await expect(page.locator(".pal-item")).toHaveCount(1);
  await search.fill("mark price");
  await expect(page.locator(".pal-item")).not.toContainText(["Limit entry"]);
});

test("Limit entry has the signal, size and an optional Price input", async ({ page }) => {
  await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(item(page, "Limit entry").locator(".pdot.bool")).toHaveCount(1);
  await expect(item(page, "Limit entry").locator(".pdot.size")).toHaveCount(1);
  await expect(item(page, "Limit entry").locator(".pdot.series")).toHaveCount(1);
  await item(page, "Limit entry").click();
  await expect(page.getByRole("heading", { name: "Limit entry" })).toBeVisible();
  for (const label of [
    "Side",
    "Offset from the close (%)",
    "Post-only",
    "Cancel after (bars)",
    "If an order rests",
    "Close opposite first",
    "Allow adding",
  ]) {
    await expect(page.locator("label.field", { hasText: label }).first(), label).toBeVisible();
  }
  const help = page.locator("p.dim").filter({ hasText: "resting LIMIT order" }).first();
  for (const text of ["Post-only", "not sent again on the same bar", "At most one entry order rests", "A restart cancels"]) {
    await expect(help).toContainText(text);
  }
  const offset = page.locator("label.field", { hasText: "Offset from the close (%)" }).locator("input");
  await expect(offset).toHaveValue("0.2");
  await offset.fill("0.35");
  await offset.blur();
  await expect(offset).toHaveValue("0.35");
  await page.locator("label.field", { hasText: "If an order rests" }).locator("select").selectOption("replace");
  await expect(page.locator("label.field", { hasText: "If an order rests" }).locator("select")).toHaveValue("replace");
});

test("Stop / breakout entry has a Level input and no post-only switch", async ({ page }) => {
  await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(item(page, "Stop / breakout entry").locator(".pdot.series")).toHaveCount(1);
  await item(page, "Stop / breakout entry").click();
  await expect(page.getByRole("heading", { name: "Stop / breakout entry" })).toBeVisible();
  await expect(page.locator("label.field", { hasText: "Post-only" })).toHaveCount(0);
  await expect(page.locator("label.field", { hasText: "Offset from the close (%)" }).locator("input")).toHaveValue("0.5");
  const help = page.locator("p.dim").filter({ hasText: "STOP-MARKET" }).first();
  for (const text of ["Donchian high", "the open when a bar gaps", "already reached is skipped"]) {
    await expect(help).toContainText(text);
  }
  await expect(page.locator(".react-flow__node").filter({ hasText: "Stop / breakout entry" })).toContainText("Level");
});
