// Patch 2.6 "Direction blocks": the palette (Direction group, Enter in Actions, the two new port colours),
// connecting branch and bias ports with real mouse drags (only the same port type connects), and the
// validator's messages on the canvas. /api is mocked, so the issue texts below are the compiler's own
// messages (asserted verbatim in platform/api/tests/test_direction_pack.py).

import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const NODE = (id: string) => `.react-flow__node[data-id="${id}"]`;
const HANDLE = (node: string, id: string) => `${NODE(node)} .react-flow__handle[data-handleid="${id}"]`;
// handles with the same id can exist as input and output: tell them apart by direction
const IN = (node: string, id: string) => `${HANDLE(node, id)}.target`;
const OUT = (node: string, id: string) => `${HANDLE(node, id)}.source`;
const node = (id: string, type: string, params: Record<string, unknown>, x: number, y: number) => ({ id, type, params, position: { x, y } });
const item = (page: Page, label: string) => page.locator(".pal-item").filter({ has: page.getByText(label, { exact: true }) });

const graph = {
  schema_version: 1,
  name: "branches",
  nodes: [
    node("src", "bars", { instrument_id: BTC, interval: "1-MINUTE" }, 0, 0),
    node("d", "direction", { side: "long" }, 0, 260),
    node("f", "filter", {}, 380, 260),
    node("en", "enter", { close_opposite: true, allow_add: false }, 760, 260),
    node("b", "bias", {}, 0, 520),
  ],
  edges: [],
};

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

test("the palette has a Direction group, Enter among the actions and the two new port types", async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(item(page, "Direction")).toHaveCount(1);
  const headings = await page.locator(".palette h4").allInnerTexts();
  expect(headings.map((h) => h.trim().toLowerCase())).toEqual(["source", "variable", "indicator", "math", "condition", "logic", "direction", "action", "risk"]);
  const labels = await page.locator(".pal-item > span:first-child").allInnerTexts();
  const first = labels.indexOf("Direction");
  expect(labels.slice(first, first + 3)).toEqual(["Direction", "Filter", "Bias"]);
  const actions = labels.indexOf("Market buy");
  expect(labels.slice(actions, actions + 5)).toEqual(["Market buy", "Market sell", "Close position", "Log only", "Enter"]);
  // the legend lists every port type
  for (const t of ["branch", "bias"]) await expect(page.locator(`.palette .pdot.${t}`).first()).toBeVisible();
  // ports of the new blocks in the palette rows: Direction has bias in / branch out, Enter has branch + size in
  await expect(item(page, "Direction").locator(".pdot.bias")).toHaveCount(1);
  await expect(item(page, "Direction").locator(".pdot.branch")).toHaveCount(1);
  await expect(item(page, "Filter").locator(".pdot.branch")).toHaveCount(2);
  await expect(item(page, "Enter").locator(".pdot.branch")).toHaveCount(1);
  await expect(item(page, "Enter").locator(".pdot.size")).toHaveCount(1);
  // the optional bias input of Market buy
  await expect(item(page, "Market buy").locator(".pdot.bias")).toHaveCount(1);
  const search = page.getByLabel("Search nodes");
  await search.fill("trade branch");
  await expect(page.locator(".pal-item")).toHaveText([/Direction/]);
});

test("the new blocks can be added and show their typed ports", async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  for (const label of ["Direction", "Filter", "Enter", "Bias"]) await item(page, label).click();
  await expect(page.locator(".react-flow__node")).toHaveCount(4);
  await expect(page.locator(NODE("direction"))).toContainText("Branch");
  await expect(page.locator(HANDLE("direction", "bias"))).toHaveClass(/handle-bias/);
  await expect(page.locator(HANDLE("direction", "branch"))).toHaveClass(/handle-branch/);
  await expect(page.locator(HANDLE("filter", "when"))).toHaveClass(/handle-bool/);
  await expect(page.locator(HANDLE("enter", "size"))).toHaveClass(/handle-size/);
  await expect(page.locator(HANDLE("bias", "out"))).toHaveClass(/handle-bias/);
  await expect(page.locator(NODE("bias"))).toContainText("Long allowed when");
});

test("a branch port connects to a branch port and a bias port to a bias port, nothing else", async ({ page }) => {
  const api = await mockApi(page, { graph });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(page.locator(NODE("d"))).toBeVisible();
  await page.getByRole("button", { name: "Fit", exact: true }).click();
  await page.waitForTimeout(600);
  const edges = page.locator(".react-flow__edge");

  // wrong types: a branch output cannot feed a size input or a bool input; a bias output cannot feed a branch input
  await drag(page, OUT("d", "branch"), IN("en", "size"));
  await drag(page, OUT("d", "branch"), IN("f", "when"));
  await drag(page, OUT("b", "out"), IN("f", "branch"));
  await expect(edges).toHaveCount(0);

  // right types
  await drag(page, OUT("d", "branch"), IN("f", "branch"));
  await expect(edges).toHaveCount(1);
  await drag(page, OUT("f", "out"), IN("en", "branch"));
  await expect(edges).toHaveCount(2);
  await drag(page, OUT("b", "out"), IN("d", "bias"));
  await expect(edges).toHaveCount(3);

  // an input takes one edge: a second branch into the Enter is refused
  await drag(page, OUT("d", "branch"), IN("en", "branch"));
  await expect(edges).toHaveCount(3);

  await page.waitForTimeout(1900); // live validation is debounced
  const sent = api.compiles.at(-1);
  expect(sent?.edges.map((e) => `${e.source}.${e.source_port}>${e.target}.${e.target_port}`).sort()).toEqual(["b.out>d.bias", "d.branch>f.branch", "f.out>en.branch"]);
});

test("the validator's branch messages show on the blocks and in the Issues tab", async ({ page }) => {
  const issue = (severity: string, code: string, message: string, node_id: string, port: string) => ({ severity, code, message, node_id, port, edge_id: null });
  const errors = [
    issue("error", "branch_no_enter", "Direction 'd' starts a branch that never reaches an Enter block: connect its Branch output to a Filter or an Enter block", "d", "branch"),
    issue("error", "missing_input", "Filter 'f' is not part of a branch: connect its Branch input to a Direction block or to another Filter", "f", "branch"),
    issue("error", "missing_input", "Enter 'en' has no branch: connect its Branch input to a Direction block or to a Filter", "en", "branch"),
  ];
  await mockApi(page, { graph, compile: () => ({ ok: false, code: null, errors, warnings: [], info: {} }) });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(page.locator(NODE("d"))).toBeVisible();
  await page.getByRole("button", { name: "Compile", exact: true }).click();
  await expect(page.locator(`${NODE("d")} .sn-issue`)).toContainText("starts a branch that never reaches an Enter block");
  await expect(page.locator(`${NODE("f")} .sn-issue`)).toContainText("is not part of a branch");
  await expect(page.locator(`${NODE("en")} .sn-issue`)).toContainText("has no branch");
  await page.getByRole("tab", { name: /Issues/ }).click();
  await expect(page.locator(".issue-item.error")).toHaveCount(3);
  await expect(page.locator(".issue-item").first()).toContainText("branch_no_enter · d.branch");
});
