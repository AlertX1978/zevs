// Patch 2.4a "Indicator pack": the palette lists the new indicator blocks (18 + ADX), the Inspector edits their
// parameters (with the catalog's ranges and `$name` variables), bounded outputs carry their range tag,
// and validation messages from the compiler reach the Issues tab (all against a mocked /api).

import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const LABELS = [
  "Stochastic",
  "CCI",
  "ROC",
  "Aroon",
  "Directional Movement",
  "ADX",
  "Keltner Channels",
  "Donchian Channels",
  "Highest high",
  "Lowest low",
  "VWAP",
  "OBV",
  "WMA",
  "HMA",
  "DEMA",
  "Adaptive MA (AMA)",
  "Z-score",
  "Efficiency ratio",
  "Swing high/low",
];

const item = (page: Page, label: string) => page.locator(".pal-item").filter({ has: page.getByText(label, { exact: true }) });
const canvasNode = (page: Page, label: string) => page.locator(".react-flow__node").filter({ hasText: label });

const node = (id: string, type: string, params: Record<string, unknown>, x: number, y: number) => ({ id, type, params, position: { x, y } });

test("the palette lists the 18 new indicator blocks and search finds them", async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  for (const label of LABELS) await expect(item(page, label), label).toHaveCount(1);
  // the original indicators are still there, in the same group (the new blocks come after them)
  const labels = await page.locator(".pal-item > span:first-child").allInnerTexts();
  const start = labels.indexOf("EMA");
  expect(labels.slice(start, start + 6)).toEqual(["EMA", "SMA", "RSI", "MACD", "Bollinger Bands", "ATR"]);
  expect(labels.slice(start + 6, start + 6 + LABELS.length)).toEqual(LABELS);
  const search = page.getByLabel("Search nodes");
  await search.fill("stoch");
  await expect(page.locator(".pal-item")).toHaveCount(1);
  await search.fill("channel");
  await expect(page.locator(".pal-item")).toHaveText([/CCI/, /Keltner/, /Donchian/, /Highest/, /Lowest/]); // names and descriptions are searched
  await search.fill("no such indicator");
  await expect(page.getByText("No node matches")).toBeVisible();
  await search.fill("aroon");
  await expect(page.locator(".pal-item")).toHaveCount(1);
});

test("adding a Stochastic: bar input, %K / %D outputs with their 0-100 range, editable parameters", async ({ page }) => {
  const api = await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await item(page, "Stochastic").click();
  const block = canvasNode(page, "Stochastic");
  await expect(block).toHaveCount(1);
  await expect(block.locator(".sn-range").first()).toHaveText("0–100");
  await expect(block).toContainText("%K");
  await expect(block).toContainText("%D");
  // the inspector opens on the new block with the catalog defaults
  await expect(page.getByLabel("Period K")).toHaveValue("14");
  await expect(page.getByLabel("Period D")).toHaveValue("3");
  await expect(page.getByLabel("Slowing")).toHaveValue("1");
  // client-side validation from the catalog's min / max
  await page.getByLabel("Period K").fill("1");
  await expect(page.getByText("Minimum is 2.")).toBeVisible();
  await page.getByLabel("Period K").fill("9");
  await expect(page.getByText("Minimum is 2.")).toHaveCount(0);
  await expect(page.getByText("2 … 200")).toBeVisible();
  // the document the app validates / saves holds the edit
  await expect
    .poll(() => api.compiles.at(-1)?.nodes.find((n) => n.type === "stochastic") as unknown as { params: Record<string, unknown> } | undefined)
    .toMatchObject({ params: { period_k: 9, period_d: 3, slowing: 1 } });
});

test("every new block can be added and shows its ports", async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  for (const label of LABELS) await item(page, label).click();
  await expect(page.locator(".react-flow__node")).toHaveCount(LABELS.length);
  // bounded outputs carry a range tag: Stochastic x2, Aroon x3 (up/down 0-100, oscillator -100-100), Efficiency ratio
  await expect(canvasNode(page, "Aroon").locator(".sn-range")).toHaveText(["0–100", "0–100", "-100–100"]);
  await expect(canvasNode(page, "Efficiency ratio").locator(".sn-range")).toHaveText("0–1");
  await expect(canvasNode(page, "Stochastic").locator(".sn-range")).toHaveText(["0–100", "0–100"]);
  // price-kind and unbounded outputs have none
  for (const label of ["Keltner Channels", "VWAP", "OBV", "CCI", "Z-score", "WMA"]) {
    await expect(canvasNode(page, label).locator(".sn-range"), label).toHaveCount(0);
  }
});

test("a pack parameter accepts $name; an AMA problem reported by the compiler reaches the Issues tab", async ({ page }) => {
  const graph = {
    schema_version: 1,
    name: "pack",
    nodes: [
      node("src", "bars", { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE" }, 0, 0),
      node("len", "variable", { name: "len", kind: "input", value: 12, min: 2, max: 50, integer: true }, 0, 300),
      node("calc", "variable", { name: "calc", kind: "calculated", expr: "close * 2" }, 0, 420),
      node("ama", "ama", { er_period: 10, fast_period: 2, slow_period: 30 }, 300, 0),
    ],
    edges: [],
  };
  const api = await mockApi(page, { graph });
  // the compiler's rule fast < slow comes back as an error on the AMA node
  await page.route("**/api/compile", async (route) => {
    const body = route.request().postDataJSON() as { graph: { nodes: { id: string; params: Record<string, unknown> }[] } };
    api.compiles.push(body.graph as never);
    const ama = body.graph.nodes.find((n) => n.id === "ama");
    const bad = ama && typeof ama.params.fast_period === "number" && ama.params.fast_period >= Number(ama.params.slow_period);
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        ok: !bad,
        errors: bad ? [{ severity: "error", code: "bad_param", message: "ama: fast_period must be < slow_period", node_id: "ama", port: null, edge_id: null }] : [],
        warnings: [],
        info: {},
      }),
    });
  });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await canvasNode(page, "Adaptive MA").first().click();
  const fast = page.getByLabel("Fast Period");
  await fast.fill("$");
  const list = page.getByTestId("suggestions");
  await expect(list.getByRole("option")).toHaveCount(1); // $len only: $calc is re-read every bar, a period must be fixed at start
  await list.getByRole("option", { name: /\$len/ }).click();
  await expect(fast).toHaveValue("$len");
  await fast.fill("$calc");
  await expect(page.getByText("needs a constant or input variable")).toBeVisible();
  await fast.fill("1");
  await expect(page.getByText("Minimum is 2.")).toHaveCount(0); // AMA's fast period may be 1
  // the cross-parameter rule is the compiler's: its message appears in the Issues tab
  await fast.fill("40");
  await expect(page.getByRole("tab", { name: /Issues/ })).toContainText("1");
  await page.getByRole("tab", { name: /Issues/ }).click();
  await expect(page.getByRole("button", { name: /bad_param · ama/ })).toContainText("fast_period must be < slow_period");
  await page.getByRole("tab", { name: /Node/ }).click();
  await fast.fill("3");
  await page.getByRole("tab", { name: /Issues/ }).click();
  await expect(page.getByText("No validation issues.")).toBeVisible();
});

// Patch 2.4a+: the ADX block and the VWAP reset option

test("ADX: bar input, adx / +DI / -DI outputs with their 0-100 range, editable period", async ({ page }) => {
  const api = await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(item(page, "ADX")).toHaveCount(1);
  await page.getByLabel("Search nodes").fill("trend strength");
  await expect(page.locator(".pal-item")).toHaveText([/ADX/]); // the description is searched
  await item(page, "ADX").click();
  const block = canvasNode(page, "ADX");
  await expect(block).toHaveCount(1);
  await expect(block.locator(".sn-range")).toHaveText(["0–100", "0–100", "0–100"]);
  await expect(block).toContainText("+DI");
  await expect(block).toContainText("-DI");
  await expect(page.getByLabel("Period")).toHaveValue("14");
  await page.getByLabel("Period").fill("1");
  await expect(page.getByText("Minimum is 2.")).toBeVisible();
  await page.getByLabel("Period").fill("20");
  await expect(page.getByText("Minimum is 2.")).toHaveCount(0);
  await expect
    .poll(() => api.compiles.at(-1)?.nodes.find((n) => n.type === "adx") as unknown as { params: Record<string, unknown> } | undefined)
    .toMatchObject({ params: { period: 20 } });
});

test("VWAP: a newly added block resets daily; a select switches to cumulative", async ({ page }) => {
  const api = await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await item(page, "VWAP").click();
  const reset = page.getByLabel("Reset");
  await expect(reset).toHaveValue("day");
  await expect(reset.locator("option")).toHaveText(["day", "none"]);
  await expect
    .poll(() => api.compiles.at(-1)?.nodes.find((n) => n.type === "vwap") as unknown as { params: Record<string, unknown> } | undefined)
    .toMatchObject({ params: { reset: "day" } });
  await reset.selectOption("none");
  await expect
    .poll(() => api.compiles.at(-1)?.nodes.find((n) => n.type === "vwap") as unknown as { params: Record<string, unknown> } | undefined)
    .toMatchObject({ params: { reset: "none" } });
});

test("a saved VWAP without the reset parameter opens as none (an old strategy is not changed)", async ({ page }) => {
  const graph = {
    schema_version: 1,
    name: "old vwap",
    nodes: [node("src", "bars", { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE" }, 0, 0), node("vw", "vwap", {}, 300, 0)],
    edges: [],
  };
  const api = await mockApi(page, { graph });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await canvasNode(page, "VWAP").first().click();
  await expect(page.getByLabel("Reset")).toHaveValue("none");
  await expect
    .poll(() => api.compiles.at(-1)?.nodes.find((n) => n.type === "vwap") as unknown as { params: Record<string, unknown> } | undefined)
    .toMatchObject({ params: { reset: "none" } });
});
