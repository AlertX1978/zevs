// Patch 2.4d-1: the Bars block with up to four timeframes. /api is mocked.
//  - Inspector: Timeframe 1-4 selects, a Trigger timeframe select that offers only the selected timeframes.
//  - Canvas: one output port per selected timeframe (labelled with it, the trigger marked), none for unused slots;
//    an old single-timeframe block still shows just "Bar".
//  - A real mouse drag from a timeframe's port connects, and the graph the app sends carries the new parameters
//    and the edge from that port.

import { expect, test as base, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi, type MockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const NODE = (id: string) => `.react-flow__node[data-id="${id}"]`;
const HANDLE = (node: string, id: string) => `${NODE(node)} .react-flow__handle[data-handleid="${id}"]`;
const node = (id: string, type: string, params: Record<string, unknown>, x: number, y: number) => ({ id, type, params, position: { x, y } });

const test = base.extend<{ api: MockApi }>({
  api: async ({ page }, use) => {
    await use(
      await mockApi(page, {
        graph: {
          schema_version: 1,
          name: "e2e strategy",
          nodes: [node("src", "bars", { instrument_id: BTC, interval: "1-MINUTE" }, 0, 0), node("px", "price", { field: "close" }, 420, 0)],
          edges: [],
        },
      }),
    );
  },
});

async function centre(page: Page, selector: string) {
  const b = await page.locator(selector).boundingBox();
  if (!b) throw new Error(`no box for ${selector}`);
  return { x: b.x + b.width / 2, y: b.y + b.height / 2 };
}

test("a single-timeframe Bars block shows only the Bar port", async ({ page, api }) => {
  void api;
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(page.locator(NODE("src"))).toBeVisible();
  await expect(page.locator(`${NODE("src")} .react-flow__handle`)).toHaveCount(1);
  await expect(page.locator(HANDLE("src", "bar"))).toHaveCount(1);
  await expect(page.locator(`${NODE("src")} .sn-port.out`)).toHaveText("Bar");
});

test("timeframes are chosen in the Inspector; ports follow, the trigger is one of them, and a port connects", async ({ page, api }) => {
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await page.locator(NODE("src")).click();
  await expect(page.getByTestId("timeframes-heading")).toContainText("Timeframes (up to 4)");
  const tf2 = page.getByLabel("Timeframe 2", { exact: true });
  const tf3 = page.getByLabel("Timeframe 3", { exact: true });
  const trigger = page.getByLabel("Trigger timeframe", { exact: true });

  // unused slots are offered as "none"; with one timeframe the trigger can only be Timeframe 1
  await expect(tf2.locator("option").first()).toHaveText("none");
  await expect(trigger.locator("option")).toHaveText(["Timeframe 1 (1-MINUTE)"]);

  await tf2.selectOption("15-MINUTE");
  await tf3.selectOption("1-HOUR");
  await expect(trigger.locator("option")).toHaveText(["Timeframe 1 (1-MINUTE)", "15-MINUTE", "1-HOUR"]);
  await trigger.selectOption("1-HOUR");

  // one port per selected timeframe, none for the unused fourth slot; the trigger is marked
  await expect(page.locator(HANDLE("src", "bar"))).toHaveCount(1);
  await expect(page.locator(HANDLE("src", "bar_2"))).toHaveCount(1);
  await expect(page.locator(HANDLE("src", "bar_3"))).toHaveCount(1);
  await expect(page.locator(HANDLE("src", "bar_4"))).toHaveCount(0);
  await expect(page.locator(`${NODE("src")} .sn-port.out`)).toHaveText(["1-MINUTE", "15-MINUTE", "1-HOUR ▸ trigger"]);

  // drag from the 1-hour port to the Price block's bar input
  await page.getByRole("button", { name: "Fit", exact: true }).click();
  await page.waitForTimeout(600);
  const from = await centre(page, HANDLE("src", "bar_3"));
  const to = await centre(page, HANDLE("px", "bar"));
  await page.mouse.move(from.x, from.y);
  await page.mouse.down();
  await page.mouse.move(from.x + 30, from.y + 20, { steps: 4 });
  await page.mouse.move(to.x, to.y, { steps: 12 });
  await page.mouse.up();
  await expect(page.locator(".react-flow__edge")).toHaveCount(1);

  await page.waitForTimeout(1900); // live validation is debounced
  const sent = api.compiles.at(-1);
  expect(sent?.edges.map((e) => `${e.source}.${e.source_port}>${e.target}.${e.target_port}`)).toEqual(["src.bar_3>px.bar"]);
  const params = sent?.nodes.find((n) => n.id === "src")?.params;
  expect(params).toMatchObject({ interval: "1-MINUTE", interval_2: "15-MINUTE", interval_3: "1-HOUR", trigger_interval: "1-HOUR" });
});

test("a second timeframe can be removed again and the block returns to the single Bar port", async ({ page, api }) => {
  void api;
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await page.locator(NODE("src")).click();
  const tf2 = page.getByLabel("Timeframe 2", { exact: true });
  await tf2.selectOption("5-MINUTE");
  await expect(page.locator(`${NODE("src")} .sn-port.out`)).toHaveText(["1-MINUTE ▸ trigger", "5-MINUTE"]);
  await tf2.selectOption("");
  await expect(page.locator(`${NODE("src")} .sn-port.out`)).toHaveText("Bar");
  await expect(page.locator(`${NODE("src")} .react-flow__handle`)).toHaveCount(1);
});
