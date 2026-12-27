// Patch D45c: the "Market bars (other coin)" block in the Builder. /api is mocked (the node catalog is the registry fixture).
//  - the palette: at most three blocks, the entry is disabled with a visible reason, a new block starts on a free coin;
//  - the coin rules, inline in the Inspector (same coin as the main block, a coin another block reads, another product type);
//  - ports labelled with the coin and the timeframe on the canvas and in the Inspector, the main block marked "traded coin";
//  - wiring an indicator to an other-coin port; removing a timeframe or the block removes the wires of its ports;
//  - the compiler's answers (errors and warnings) sit on the right nodes; the Code tab lists the other coins and the node need;

import { readFileSync } from "node:fs";
import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi, type GraphDoc } from "../mock-api.ts";

const SOL = "SOLUSDT-LINEAR.BYBIT";
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const NODE = (id: string) => `.react-flow__node[data-id="${id}"]`;
const HANDLE = (node: string, id: string) => `${NODE(node)} .react-flow__handle[data-handleid="${id}"]`;
const IN = (node: string, id: string) => `${HANDLE(node, id)}.target`;
const OUT = (node: string, id: string) => `${HANDLE(node, id)}.source`;
const ISSUE = (id: string) => `.sn-issue[data-node="${id}"]`;
const item = (page: Page, label: string) => page.locator(".pal-item").filter({ has: page.getByText(label, { exact: true }) });
// the canvas fills every parameter with its catalog default, so the test graphs do too (so a comparison compares like with like)
const catalog = JSON.parse(readFileSync(new URL("../fixtures/nodes.json", import.meta.url), "utf8")) as { nodes: { id: string; params: { name: string; default: unknown }[] }[] };
const defaultsOf = (type: string): Record<string, unknown> => Object.fromEntries((catalog.nodes.find((n) => n.id === type)?.params ?? []).map((p) => [p.name, p.default]));
const node = (id: string, type: string, params: Record<string, unknown>, x: number, y: number) => ({ id, type, params: { ...defaultsOf(type), ...params }, position: { x, y } });
const edge = (id: string, source: string, source_port: string, target: string, target_port: string) => ({ id, source, source_port, target, target_port });
const coinInput = (page: Page) => page.locator('aside[aria-label="Inspector"] input[list]');
const MARKET = "Market bars (other coin)";

const MAIN = { instrument_id: SOL, interval: "1-MINUTE", interval_2: "", interval_3: "", interval_4: "", trigger_interval: "" };
const feed = (instrument_id: string, over: Record<string, unknown> = {}) => ({ instrument_id, interval: "1-MINUTE", interval_2: "", interval_3: "", interval_4: "", ...over });

/** SOL traded, BTC read on 1-minute and 1-hour candles; an indicator on the 1-hour candles of BTC. */
function userGraph() {
  return {
    schema_version: 1,
    name: "sol + btc",
    nodes: [
      node("src", "bars", MAIN, 0, 0),
      node("btc", "market_bars", feed(BTC, { interval_2: "1-HOUR" }), 0, 300),
      node("px1", "price", { field: "close" }, 420, 300),
      node("px2", "price", { field: "close" }, 420, 520),
      node("trend", "ema", { period: 20 }, 800, 520),
    ],
    edges: [edge("e1", "btc", "bar", "px1", "bar"), edge("e2", "btc", "bar_2", "px2", "bar"), edge("e3", "px2", "value", "trend", "input")],
  };
}

async function open(page: Page, graph: unknown, compile?: (g: GraphDoc) => unknown) {
  const api = await mockApi(page, { graph, ...(compile ? { compile } : {}) });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(page.locator(".react-flow__node").first()).toBeVisible();
  return api;
}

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

test("the palette allows three Market bars blocks, shows why the fourth is refused, and each new block starts on a free coin", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  const api = await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  const entry = item(page, MARKET);
  await expect(entry).toBeEnabled();
  await expect(page.getByTestId("palette-limit-market_bars")).toHaveCount(0);
  for (let i = 0; i < 3; i++) await entry.click();
  await expect(page.locator(".react-flow__node")).toHaveCount(3);
  await expect(entry).toBeDisabled();
  await expect(page.getByTestId("palette-limit-market_bars")).toHaveText("at most 3 per strategy (3 on the canvas)");
  await expect(entry).toHaveAttribute("title", /at most 3 per strategy/);
  // the Bars block is a singleton of its own and stays unaffected
  await expect(item(page, "Bars")).toBeEnabled();
  // every block opened on a coin that no other block reads (a duplicate coin is a compile error)
  await expect.poll(() => api.compiles.at(-1)?.nodes.map((n) => n.params?.instrument_id)).toEqual([ETH, BTC, SOL]);
  // removing one frees the entry again
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await expect(page.locator(".react-flow__node")).toHaveCount(2);
  await expect(entry).toBeEnabled();
  await expect(page.getByTestId("palette-limit-market_bars")).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("a coin the Bars block trades, another block reads, or of another product type is refused inline", async ({ page }) => {
  const graph = { ...userGraph(), nodes: [...userGraph().nodes, node("eth", "market_bars", feed(ETH), 0, 700)] };
  await open(page, graph);
  await page.locator(NODE("eth")).click();
  const problem = page.getByTestId("feed-coin-problem");
  await expect(problem).toHaveCount(0); // ETH is free
  await coinInput(page).fill(SOL);
  await expect(problem).toContainText("is the coin the Bars block trades");
  await coinInput(page).fill(BTC);
  await expect(problem).toContainText("already read by another Market bars block");
  await coinInput(page).fill("BTCUSDT-SPOT.BYBIT");
  await expect(problem).toContainText("SPOT instrument but the traded coin is LINEAR");
  await coinInput(page).fill("DOGEUSDT-LINEAR.BYBIT");
  await expect(problem).toHaveCount(0);
  // a block's own coin is not "another block's coin": reopening the first one shows no problem
  await page.locator(NODE("btc")).click();
  await expect(problem).toHaveCount(0);
  // the traded coin cannot be changed into a coin that a Market bars block reads
  await page.locator(NODE("src")).click();
  await coinInput(page).fill(BTC);
  await expect(problem).toContainText("traded coin cannot also be another coin");
  await coinInput(page).fill(SOL);
  await expect(problem).toHaveCount(0);
});

test("ports carry the coin and the timeframe on the canvas and in the Inspector; the Bars block is marked as the traded coin", async ({ page }) => {
  await open(page, userGraph());
  await expect(page.locator(`${NODE("btc")} .sn-port.out`)).toHaveText(["BTC · 1-MINUTE", "BTC · 1-HOUR"]);
  await expect(page.locator(`${NODE("src")} .sn-port.out`)).toHaveText("Bar"); // the traded coin's block keeps its own labels
  await expect(page.locator(`${NODE("src")} [data-testid="traded-coin-tag"]`)).toHaveText("traded coin");
  await expect(page.locator(`${NODE("btc")} [data-testid="reads-only-tag"]`)).toHaveText("read only");
  await expect(page.locator('[data-testid="traded-coin-tag"]')).toHaveCount(1);
  await page.locator(NODE("btc")).click();
  await expect(page.getByTestId("port-timeframe")).toHaveText([" (BTC · 1-MINUTE)", " (BTC · 1-HOUR)"]);
  await expect(page.getByTestId("market-bars-note")).toContainText("Read only: this block never trades its coin");
  await expect(page.getByTestId("timeframes-heading")).toContainText("labelled with the coin and the timeframe");
  // a single timeframe is labelled too, and a new coin relabels the ports
  await page.getByLabel("Timeframe 2", { exact: true }).selectOption("");
  await expect(page.locator(`${NODE("btc")} .sn-port.out`)).toHaveText("BTC · 1-MINUTE");
  await coinInput(page).fill(ETH);
  await expect(page.locator(`${NODE("btc")} .sn-port.out`)).toHaveText("ETH · 1-MINUTE");
  await page.locator(NODE("src")).click();
  await expect(page.getByTestId("traded-coin-note")).toContainText("traded coin");
});

test("an indicator can be wired to an other-coin port", async ({ page }) => {
  const graph = {
    schema_version: 1,
    name: "wire",
    nodes: [node("btc", "market_bars", feed(BTC, { interval_2: "1-HOUR" }), 0, 0), node("px", "price", { field: "close" }, 420, 0), node("src", "bars", MAIN, 0, 330)],
    edges: [],
  };
  const api = await open(page, graph);
  await page.getByRole("button", { name: "Fit", exact: true }).click();
  await page.waitForTimeout(600);
  await drag(page, OUT("btc", "bar_2"), IN("px", "bar"));
  await expect(page.locator(".react-flow__edge")).toHaveCount(1);
  await expect.poll(() => api.compiles.at(-1)?.edges.map((e) => `${e.source}.${e.source_port}>${e.target}.${e.target_port}`)).toEqual(["btc.bar_2>px.bar"]);
});

test("removing a timeframe or the block removes the connections of its ports", async ({ page }) => {
  const api = await open(page, userGraph());
  await expect(page.locator(".react-flow__edge")).toHaveCount(3);
  await page.locator(NODE("btc")).click();
  await page.getByLabel("Timeframe 2", { exact: true }).selectOption("");
  await expect(page.locator(".react-flow__edge")).toHaveCount(2); // bar_2 > px2 is gone, bar > px1 and px2 > trend stay
  await expect(page.getByText("Removed 1 connection from the port of a timeframe that is no longer selected.")).toBeVisible();
  await expect.poll(() => api.compiles.at(-1)?.edges.some((e) => e.source_port === "bar_2")).toBe(false);
  // a timeframe that stays selected keeps its wire
  await page.getByLabel("Timeframe 3", { exact: true }).selectOption("4-HOUR");
  await expect(page.locator(".react-flow__edge")).toHaveCount(2);
  // the block itself: its remaining wire goes with it
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await expect(page.locator(NODE("btc"))).toHaveCount(0);
  await expect(page.locator(".react-flow__edge")).toHaveCount(1); // only px2 > trend is left
  await expect.poll(() => api.compiles.at(-1)?.edges.map((e) => e.id)).toEqual(["e3"]);
});

test("the compiler's errors and warnings about the other coins sit on the right nodes", async ({ page }) => {
  const graph = {
    schema_version: 1,
    name: "issues",
    nodes: [
      node("src", "bars", MAIN, 0, 0),
      node("btc", "market_bars", feed(SOL), 0, 300),
      node("px", "price", { field: "close" }, 420, 300),
      node("gt", "greater_than", {}, 800, 300),
      node("b1", "market_bars", feed(ETH), 0, 600),
      node("b2", "market_bars", feed(BTC), 0, 900),
      node("b3", "market_bars", feed("XRPUSDT-LINEAR.BYBIT"), 0, 1200),
    ],
    edges: [],
  };
  const answer = {
    ok: false,
    errors: [
      { severity: "error", code: "feed_same_coin", message: `market_bars: ${SOL} is the coin the Bars block trades: use another coin here`, node_id: "btc", port: "instrument_id" },
      { severity: "error", code: "too_many_feeds", message: "at most 3 Market bars blocks can be used (this is the 4th): remove one, or leave it unconnected", node_id: "b3" },
    ],
    warnings: [
      { severity: "warning", code: "mixed_coin_prices", message: "greater_than compares price-scale values of different coins (BTCUSDT-LINEAR.BYBIT against SOLUSDT-LINEAR.BYBIT)", node_id: "gt" },
      { severity: "warning", code: "feed_builtin_means_traded_coin", message: "calculus: close always mean the TRADED coin (SOLUSDT-LINEAR.BYBIT), not the coin whose bars feed this block", node_id: "px" },
    ],
    info: {},
  };
  await open(page, graph, () => answer);
  await expect(page.locator(ISSUE("btc"))).toContainText("is the coin the Bars block trades");
  await expect(page.locator(ISSUE("b3"))).toContainText("at most 3 Market bars blocks can be used");
  await expect(page.locator(ISSUE("gt"))).toContainText("compares price-scale values of different coins");
  await expect(page.locator(ISSUE("px"))).toContainText("always mean the TRADED coin");
  await expect(page.locator(`${NODE("btc")} .sn.has-err`)).toHaveCount(1);
  await expect(page.locator(`${NODE("gt")} .sn.has-warn`)).toHaveCount(1);
  // the Inspector of the block shows its own error with the code
  await page.locator(NODE("btc")).click();
  await expect(page.locator('aside[aria-label="Inspector"] .alert.bad')).toContainText("feed_same_coin");
  await page.getByRole("tab", { name: /Issues/ }).click();
  await expect(page.locator(".issue-item")).toHaveCount(4);
});

test("Compile: the code view lists the other coins and the node feature the strategy needs", async ({ page }) => {
  const g = userGraph();
  const api = await open(page, g);
  const info = {
    instrument_id: SOL,
    interval: "1-MINUTE",
    needs_node: ["extra_feeds"],
    feeds: [
      {
        index: 1,
        node_id: "btc",
        instrument_id: BTC,
        product: "LINEAR",
        base_interval: "1-MINUTE",
        base_ns: 60_000_000_000,
        bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`,
        timeframes: [
          { slot: 1, clock: 11, port: "bar", interval: "1-MINUTE", bars_per_bar: 1, used: true },
          { slot: 2, clock: 12, port: "bar_2", interval: "1-HOUR", bars_per_bar: 60, used: true },
        ],
        span_ns: 0,
        history_bars: 25,
      },
    ],
  };
  await page.route("**/api/strategies/*/compile", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ ok: true, errors: [], warnings: [], strategy_id: STRATEGY_ID, version: 1, persisted: true, code: "class Strategy:\n    pass\n", code_sha256: "c".repeat(64), graph_sha256: "d".repeat(64), compiler_version: 32, info }),
    });
  });
  await page.getByRole("button", { name: "Compile", exact: true }).click();
  await expect(page.getByTestId("code-feeds").locator("div")).toHaveText(["BTC: 1-MINUTE, 1-HOUR (block btc)"]);
  await expect(page.getByTestId("code-needs-extra-feeds")).toContainText("node feature extra_feeds");
  await expect(page.getByTestId("code-needs-node")).toHaveCount(0); // the D44 text is for the other need
  expect(api.unmocked).toEqual([]);
});

// Patch D45d, N7: the block limit is the API's (`GET /api/nodes` `limits`), the web's 3 is only a fallback for an older API
test("the palette limit is the one the API sends with the catalog", async ({ page }) => {
  await mockApi(page);
  await page.route("**/api/nodes", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ ...catalog, limits: { max_market_bars: 2, live_feed_history_limit: 10000 } }) }),
  );
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  const entry = item(page, MARKET);
  await expect(entry).toBeEnabled();
  for (let i = 0; i < 2; i++) await entry.click();
  await expect(page.locator(".react-flow__node")).toHaveCount(2);
  await expect(entry).toBeDisabled();
  await expect(page.getByTestId("palette-limit-market_bars")).toHaveText("at most 2 per strategy (2 on the canvas)");
});

test("an API that sends no limits keeps the web's fallback of three", async ({ page }) => {
  await mockApi(page); // the catalog fixture has no `limits`
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  const entry = item(page, MARKET);
  for (let i = 0; i < 3; i++) await entry.click();
  await expect(entry).toBeDisabled();
  await expect(page.getByTestId("palette-limit-market_bars")).toHaveText("at most 3 per strategy (3 on the canvas)");
});

test("the coin problem is ONE alert outside the input's label: it is not part of the input's accessible name", async ({ page }) => {
  const graph = { ...userGraph(), nodes: [...userGraph().nodes, node("eth", "market_bars", feed(ETH), 0, 700)] };
  await open(page, graph);
  await page.locator(NODE("eth")).click();
  await coinInput(page).fill(SOL);
  const problem = page.getByTestId("feed-coin-problem");
  await expect(problem).toContainText("is the coin the Bars block trades");
  await expect(page.getByRole("alert").filter({ hasText: "is the coin the Bars block trades" })).toHaveCount(1);
  await expect(coinInput(page)).not.toHaveAccessibleName(/is the coin the Bars block trades/);
  await expect(coinInput(page)).toHaveAttribute("aria-invalid", "true");
  expect(await problem.evaluate((el) => el.closest("label"))).toBeNull();
  // another problem replaces the text in the same single alert
  await coinInput(page).fill(BTC);
  await expect(page.getByRole("alert").filter({ hasText: "already read by another Market bars block" })).toHaveCount(1);
  await expect(page.getByTestId("feed-coin-problem")).toHaveCount(1);
  await expect(coinInput(page)).not.toHaveAccessibleName(/already read by another/);
});
