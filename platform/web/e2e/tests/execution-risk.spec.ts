// Patch 2.4c-1 "Execution & risk blocks, part 1": the palette lists the three new actions (Action group) and
// the five risk blocks (Risk group), the Inspector shows their parameters (a conditional field for the daily loss
// limit), and the help says what each block does. The catalog is the real one (fixtures/nodes.json).

import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const ACTIONS = ["Partial close %", "Reverse position", "Cancel open orders"];
const RISK = ["Risk-based size", "Break-even stop", "Time exit (bars)", "Daily loss limit", "Max trades per day"];

const base = {
  schema_version: 1,
  name: "exec",
  nodes: [{ id: "src", type: "bars", params: { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE" }, position: { x: 0, y: 0 } }],
  edges: [],
};

const item = (page: Page, label: string) => page.locator(".pal-item").filter({ has: page.getByText(label, { exact: true }) });

test("the palette lists the new actions and risk blocks in their groups", async ({ page }) => {
  await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  for (const label of [...ACTIONS, ...RISK]) await expect(item(page, label), label).toHaveCount(1);
  // each group heading precedes its blocks: the actions are in "action", the risk blocks in "risk"
  const order = await page.locator(".palette h4, .palette .pal-item > span:first-child").allInnerTexts();
  const actionAt = order.findIndex((t) => /^action/i.test(t));
  const riskAt = order.findIndex((t) => /^risk/i.test(t));
  expect(actionAt).toBeGreaterThan(-1);
  expect(riskAt).toBeGreaterThan(actionAt);
  for (const label of ACTIONS) {
    const at = order.indexOf(label);
    expect(at, label).toBeGreaterThan(actionAt);
    expect(at, label).toBeLessThan(riskAt);
  }
  for (const label of RISK) expect(order.indexOf(label), label).toBeGreaterThan(riskAt);
  // the older blocks are still there
  for (const label of ["Market buy", "Close position", "Position size", "Stop loss %", "Cooldown (bars)"]) {
    await expect(item(page, label), label).toHaveCount(1);
  }
});

test("palette search finds the new blocks by what they do, without catching the older ones", async ({ page }) => {
  await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  const search = page.getByLabel("Search nodes");
  await search.fill("break-even stop");
  await expect(page.locator(".pal-item")).toHaveCount(1);
  await search.fill("blocks new entries");
  await expect(page.locator(".pal-item")).toHaveText([/Daily loss limit/, /Max trades per day/]);
  await search.fill("utc day"); // the words the 2.4b search test relies on: only Once per bar / day has them
  await expect(page.locator(".pal-item")).toHaveText([/Once per bar \/ day/]);
  await search.fill("latch");
  await expect(page.locator(".pal-item")).toHaveCount(1);
});

test("Partial close %: percent and the once-per-position switch, editable", async ({ page }) => {
  await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await item(page, "Partial close %").click();
  await expect(page.getByRole("heading", { name: "Partial close %" })).toBeVisible();
  await expect(page.locator("label.field", { hasText: "Percent of the position" })).toBeVisible();
  await expect(page.locator("label.field", { hasText: "Once per position" })).toBeVisible();
  const field = page.locator("label.field", { hasText: "Percent of the position" }).locator("input");
  await expect(field).toHaveValue("50");
  await field.fill("25");
  await field.blur();
  await expect(field).toHaveValue("25");
});

test("Break-even stop and Time exit show their parameters and the help", async ({ page }) => {
  await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await item(page, "Break-even stop").click();
  await expect(page.getByRole("heading", { name: "Break-even stop" })).toBeVisible();
  await expect(page.locator("label.field", { hasText: "Trigger at profit (%)" })).toBeVisible();
  await expect(page.locator("label.field", { hasText: "Offset (%)" })).toBeVisible();
  const help = page.locator("p.dim").filter({ hasText: "break-even" }).first();
  for (const text of ["mark price", "once a second", "CLOSES at or beyond the trigger", "reduce-only stop order", "gaps through it"]) {
    await expect(help).toContainText(text);
  }
  await item(page, "Time exit (bars)").click();
  await expect(page.getByRole("heading", { name: "Time exit (bars)" })).toBeVisible();
  await expect(page.locator("label.field", { hasText: "Bars" }).first()).toBeVisible();
});

test("Daily loss limit: the amount or the percent field is shown for the chosen kind", async ({ page }) => {
  await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await item(page, "Daily loss limit").click();
  await expect(page.getByRole("heading", { name: "Daily loss limit" })).toBeVisible();
  // the default kind is a percent of the day-start equity: only that field shows
  await expect(page.locator("label.field", { hasText: "Loss limit (% of day-start equity)" })).toBeVisible();
  await expect(page.locator("label.field", { hasText: "Loss limit (quote currency)" })).toHaveCount(0);
  await page.locator("label.field", { hasText: "Limit is" }).locator("select").selectOption("amount");
  await expect(page.locator("label.field", { hasText: "Loss limit (quote currency)" })).toBeVisible();
  await expect(page.locator("label.field", { hasText: "Loss limit (% of day-start equity)" })).toHaveCount(0);
  await expect(page.locator("label.field", { hasText: "Also close the open position" })).toBeVisible();
});

test("Risk-based size has a Size output and an optional Stop distance input", async ({ page }) => {
  await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(item(page, "Risk-based size").locator(".pdot.size")).toHaveCount(1);
  await expect(item(page, "Risk-based size").locator(".pdot.series")).toHaveCount(1);
  await item(page, "Risk-based size").click();
  await expect(page.getByRole("heading", { name: "Risk-based size" })).toBeVisible();
  await expect(page.locator("label.field", { hasText: "Risk (% of equity)" })).toBeVisible();
  await expect(page.locator("label.field", { hasText: "Stop distance (%)" })).toBeVisible();
  await expect(page.locator(".react-flow__node").filter({ hasText: "Risk-based size" })).toContainText("Size");
});

test("Reverse position has an optional size input next to the signal", async ({ page }) => {
  await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(item(page, "Reverse position").locator(".pdot.bool")).toHaveCount(1);
  await expect(item(page, "Reverse position").locator(".pdot.size")).toHaveCount(1);
  await item(page, "Reverse position").click();
  const help = page.locator("p.dim").filter({ hasText: "Flips the open position" }).first();
  await expect(help).toContainText("it never opens a position by itself");
});
