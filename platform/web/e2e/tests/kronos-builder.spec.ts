// Patch 5.3: the Kronos forecast block in the Builder. It is listed in the Indicators group (the palette is
// data driven from GET /api/nodes), can be added, shows its five parameters and six typed outputs, its `bar`
// input connects to a Bars output, its series / bool outputs only connect to inputs of the same type, and
// the Inspector adds one sentence about the optional forecaster. /api is mocked, so the posted (compiled)
// graph is what is asserted.

import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const NODE = (id: string) => `.react-flow__node[data-id="${id}"]`;
const HANDLE = (node: string, id: string) => `${NODE(node)} .react-flow__handle[data-handleid="${id}"]`;
const IN = (node: string, id: string) => `${HANDLE(node, id)}.target`;
const OUT = (node: string, id: string) => `${HANDLE(node, id)}.source`;
const node = (id: string, type: string, params: Record<string, unknown>, x: number, y: number) => ({ id, type, params, position: { x, y } });
const item = (page: Page, label: string) => page.locator(".pal-item").filter({ has: page.getByText(label, { exact: true }) });

const NOTE =
  "Needs the forecaster service, which starts with the lab by itself. A forecast made at the close of bar t uses bars up to t and is usable from bar t+1; with no forecast the outputs have no value, except fresh, which is false (so a rule on not fresh is true then). On a Bars block with several timeframes, wire it to any port: it forecasts from the candles of that port's own timeframe.";

async function centre(page: Page, selector: string) {
  const b = await page.locator(selector).boundingBox();
  if (!b) throw new Error(`no box for ${selector}`);
  return { x: b.x + b.width / 2, y: b.y + b.height / 2 };
}

async function drag(page: Page, from: string, to: string) {
  const a = await centre(page, from);
  const b = await centre(page, to);
  await page.mouse.move(a.x, a.y);
  await page.mouse.down();
  await page.mouse.move(a.x + 30, a.y + 20, { steps: 4 });
  await page.mouse.move(b.x, b.y, { steps: 12 });
  await page.mouse.up();
}

test("the palette lists Kronos forecast in the Indicators group with its bar input and six outputs", async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(item(page, "Kronos forecast")).toHaveCount(1);
  // it sits in the Indicators group: after the last indicator before it, before the Math heading
  const order = await page.locator(".palette h4, .pal-item > span:first-child").allInnerTexts();
  const at = order.indexOf("Kronos forecast");
  const indicators = order.findIndex((t) => t.trim().toLowerCase() === "indicator");
  const math = order.findIndex((t) => t.trim().toLowerCase() === "math");
  expect(indicators).toBeGreaterThanOrEqual(0);
  expect(at).toBeGreaterThan(indicators);
  expect(at).toBeLessThan(math);
  await expect(item(page, "Kronos forecast").locator(".pdot.bar")).toHaveCount(1);
  await expect(item(page, "Kronos forecast").locator(".pdot.series")).toHaveCount(5);
  await expect(item(page, "Kronos forecast").locator(".pdot.bool")).toHaveCount(1);
  const search = page.getByLabel("Search nodes");
  await search.fill("kronos");
  await expect(page.locator(".pal-item")).toHaveText([/Kronos forecast/]);
  await search.fill("candle forecast");
  await expect(page.locator(".pal-item")).toHaveText([/Kronos forecast/]); // the description is searched
});

test("adding the block: typed ports, the five parameters with their labels, the extra Inspector sentence", async ({ page }) => {
  const api = await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await item(page, "Kronos forecast").click();
  const block = page.locator(NODE("kronos_forecast"));
  await expect(block).toHaveCount(1);
  await expect(page.locator(IN("kronos_forecast", "bar"))).toHaveClass(/handle-bar/);
  for (const port of ["close", "high", "low", "pct", "spread"]) await expect(page.locator(OUT("kronos_forecast", port)), port).toHaveClass(/handle-series/);
  await expect(page.locator(OUT("kronos_forecast", "fresh"))).toHaveClass(/handle-bool/);
  await expect(block).toContainText("Predicted close");
  await expect(block).toContainText("Predicted high");
  await expect(block).toContainText("Predicted low");
  await expect(block).toContainText("Fresh");
  await expect(block.locator(".sn-range")).toHaveCount(0); // price-kind and unbounded outputs carry no tag
  // the inspector opens on the new block with the catalog defaults and labels
  await expect(page.getByLabel("Lookback (bars)")).toHaveValue("128");
  await expect(page.getByLabel("Horizon (bars)")).toHaveValue("10");
  await expect(page.getByLabel("Samples")).toHaveValue("1");
  await expect(page.getByLabel("Seed")).toHaveValue("42");
  await expect(page.getByLabel("Every N bars (0 = Settings default)")).toHaveValue("0");
  await expect(page.getByTestId("kronos-note")).toHaveText(NOTE);
  await expect(page.getByTestId("kronos-note")).toHaveCount(1);
  // client-side validation from the catalog's ranges
  const every = page.getByLabel("Every N bars (0 = Settings default)");
  await every.fill("1001");
  await expect(page.getByText("Maximum is 1000.")).toBeVisible();
  await every.fill("15");
  await expect(page.getByText("Maximum is 1000.")).toHaveCount(0);
  await page.getByLabel("Lookback (bars)").fill("8");
  await expect(page.getByText("Minimum is 16.")).toBeVisible();
  await page.getByLabel("Lookback (bars)").fill("256");
  await expect
    .poll(() => api.compiles.at(-1)?.nodes.find((n) => n.type === "kronos_forecast") as unknown as { params: Record<string, unknown> } | undefined)
    .toMatchObject({ params: { lookback: 256, horizon: 10, samples: 1, seed: 42, every_n: 15 } });
});

test("other blocks do not get the Kronos sentence", async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await item(page, "Stochastic").click();
  await expect(page.getByLabel("Period K")).toBeVisible();
  await expect(page.getByTestId("kronos-note")).toHaveCount(0);
});

test("wired to Bars: the bar input takes a Bars output, series outputs feed series inputs, the bool one does not", async ({ page }) => {
  const graph = {
    schema_version: 1,
    name: "kronos",
    nodes: [
      node("src", "bars", { instrument_id: BTC, interval: "1-MINUTE" }, 0, 0),
      node("kr", "kronos_forecast", { lookback: 128, horizon: 10, samples: 1, seed: 42, every_n: 0 }, 380, 0),
      node("px", "price", { field: "close" }, 380, 360),
      node("gt", "greater_than", {}, 800, 120),
      node("buy", "market_buy", {}, 1180, 120),
    ],
    edges: [],
  };
  const api = await mockApi(page, { graph });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(page.locator(NODE("kr"))).toBeVisible();
  await page.getByRole("button", { name: "Fit", exact: true }).click();
  await page.waitForTimeout(600);
  const edges = page.locator(".react-flow__edge");

  // wrong types are refused: a bar output into a series input, a bool output into a series input
  await drag(page, OUT("src", "bar"), IN("gt", "b"));
  await drag(page, OUT("kr", "fresh"), IN("gt", "a"));
  await expect(edges).toHaveCount(0);

  // right types
  await drag(page, OUT("src", "bar"), IN("kr", "bar"));
  await expect(edges).toHaveCount(1);
  await drag(page, OUT("kr", "close"), IN("gt", "a"));
  await expect(edges).toHaveCount(2);
  await drag(page, OUT("px", "value"), IN("gt", "b"));
  await expect(edges).toHaveCount(3);
  await drag(page, OUT("kr", "fresh"), IN("buy", "when"));
  await expect(edges).toHaveCount(4);

  await expect
    .poll(() => api.compiles.at(-1)?.edges.map((e) => `${e.source}.${e.source_port}>${e.target}.${e.target_port}`).sort())
    .toEqual(["kr.close>gt.a", "kr.fresh>buy.when", "px.value>gt.b", "src.bar>kr.bar"]);
  const sent = api.compiles.at(-1)?.nodes.find((n) => n.type === "kronos_forecast") as unknown as { params: Record<string, unknown> };
  expect(sent.params).toMatchObject({ lookback: 128, horizon: 10, samples: 1, seed: 42, every_n: 0 });
});

test("a Constant compared with the predicted close gets the price-units hint", async ({ page }) => {
  const graph = {
    schema_version: 1,
    name: "kronos hints",
    nodes: [
      node("src", "bars", { instrument_id: BTC, interval: "1-MINUTE" }, 0, 0),
      node("kr", "kronos_forecast", { lookback: 128, horizon: 10, samples: 2, seed: 42, every_n: 0 }, 380, 0),
      node("k", "constant", { value: 1 }, 380, 400),
      node("gt", "greater_than", {}, 800, 120),
    ],
    edges: [
      { id: "e1", source: "src", source_port: "bar", target: "kr", target_port: "bar" },
      { id: "e2", source: "kr", source_port: "close", target: "gt", target_port: "a" },
      { id: "e3", source: "k", source_port: "value", target: "gt", target_port: "b" },
    ],
  };
  await mockApi(page, { graph });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await page.locator(NODE("k")).click();
  await expect(page.getByTestId("scale-hint")).toContainText("compared with Kronos forecast (price units)");
});
