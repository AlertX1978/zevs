// Patch 2.4b "Conditions & state blocks": the palette lists the 10 new blocks in the Conditions / Logic
// groups, the Inspector edits their parameters (catalog ranges, enum, `$name` variables) and the edit
// reaches the document the app validates (all against a mocked /api).

import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const CONDITIONS = ["Between", "Outside", "Rising", "Falling", "Changed by %"];
const LOGIC = ["True for N bars", "Latch", "Bars since", "Counter", "Once per bar / day"];

const item = (page: Page, label: string) => page.locator(".pal-item").filter({ has: page.getByText(label, { exact: true }) });
const canvasNode = (page: Page, label: string) => page.locator(".react-flow__node").filter({ hasText: label });
const node = (id: string, type: string, params: Record<string, unknown>, x: number, y: number) => ({ id, type, params, position: { x, y } });

test("the palette lists the new blocks after the original conditions and logic blocks", async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  for (const label of [...CONDITIONS, ...LOGIC]) await expect(item(page, label), label).toHaveCount(1);
  const labels = await page.locator(".pal-item > span:first-child").allInnerTexts();
  const cond = labels.indexOf("Crosses above");
  expect(labels.slice(cond, cond + 4 + CONDITIONS.length)).toEqual(["Crosses above", "Crosses below", "Greater than", "Less than", ...CONDITIONS]);
  const logic = labels.indexOf("AND");
  expect(labels.slice(logic, logic + 3 + LOGIC.length)).toEqual(["AND", "OR", "NOT", ...LOGIC]);
  const search = page.getByLabel("Search nodes");
  await search.fill("latch");
  await expect(page.locator(".pal-item")).toHaveCount(1);
  await search.fill("utc day");
  await expect(page.locator(".pal-item")).toHaveText([/Once per bar \/ day/]);
});

test("every new block can be added and shows its ports", async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  for (const label of [...CONDITIONS, ...LOGIC]) await item(page, label).click();
  await expect(page.locator(".react-flow__node")).toHaveCount(CONDITIONS.length + LOGIC.length);
  await expect(canvasNode(page, "Latch")).toContainText("Set");
  await expect(canvasNode(page, "Latch")).toContainText("Reset");
  await expect(canvasNode(page, "Counter")).toContainText("Event");
  await expect(canvasNode(page, "Counter")).toContainText("Count");
  // bool and count outputs have no price scale, so no range tag anywhere
  await expect(page.locator(".react-flow__node .sn-range")).toHaveCount(0);
});

test("Between: inclusive bounds as editable fields with the catalog defaults and a $name", async ({ page }) => {
  const graph = {
    schema_version: 1,
    name: "cond",
    nodes: [
      node("src", "bars", { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE" }, 0, 0),
      node("lo", "variable", { name: "lo", kind: "input", value: 30, min: 0, max: 100 }, 0, 300),
      node("calc", "variable", { name: "calc", kind: "calculated", expr: "close * 2" }, 0, 420),
    ],
    edges: [],
  };
  const api = await mockApi(page, { graph });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await item(page, "Between").click();
  await expect(canvasNode(page, "Between")).toHaveCount(1);
  await expect(page.getByLabel("Low", { exact: true })).toHaveValue("30");
  await expect(page.getByLabel("High", { exact: true })).toHaveValue("70");
  await page.getByLabel("High", { exact: true }).fill("65.5");
  await expect
    .poll(() => api.compiles.at(-1)?.nodes.find((n) => n.type === "between") as unknown as { params: Record<string, unknown> } | undefined)
    .toMatchObject({ params: { low: 30, high: 65.5 } });
  // a variable: the input one is offered, the per-bar one is refused (the bound is fixed at start)
  const low = page.getByLabel("Low", { exact: true });
  await low.fill("$");
  const list = page.getByTestId("suggestions");
  await expect(list.getByRole("option")).toHaveCount(1);
  await list.getByRole("option", { name: /\$lo/ }).click();
  await expect(low).toHaveValue("$lo");
  await low.fill("$calc");
  await expect(page.getByText("needs a constant or input variable")).toBeVisible();
});

test("Changed by %: direction, bars (1-500) and percent are edited in the inspector", async ({ page }) => {
  const api = await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await item(page, "Changed by %").click();
  await expect(page.getByLabel("Bars", { exact: true })).toHaveValue("10");
  await expect(page.getByLabel("Percent (X)")).toHaveValue("1");
  await expect(page.getByLabel("Direction")).toHaveValue("up");
  await page.getByLabel("Bars", { exact: true }).fill("0");
  await expect(page.getByText("Minimum is 1.")).toBeVisible();
  await page.getByLabel("Bars", { exact: true }).fill("501");
  await expect(page.getByText("Maximum is 500.")).toBeVisible();
  await page.getByLabel("Bars", { exact: true }).fill("20");
  await expect(page.getByText("Maximum is 500.")).toHaveCount(0);
  await page.getByLabel("Percent (X)").fill("2.5");
  await page.getByLabel("Direction").selectOption("either");
  await expect
    .poll(() => api.compiles.at(-1)?.nodes.find((n) => n.type === "changed_pct") as unknown as { params: Record<string, unknown> } | undefined)
    .toMatchObject({ params: { percent: 2.5, bars: 20, direction: "either" } });
});
