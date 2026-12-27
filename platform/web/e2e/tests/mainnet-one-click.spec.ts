// Patch D63: fewer confirmation steps for mainnet (real money). A mainnet deploy is ONE click on a button that says so; stop all,
// flatten, kill and resume ask for nothing typed; the size limits of the last mainnet deployment of a strategy and its coins are
// remembered by the API and fill the limit fields the owner has not typed in yet; the node's own size limits show as an alert.
// /api and both Monitors are mocked (e2e/two-nodes.ts).

import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID } from "../mock-api.ts";
import { BTC, DEMO_DEP, ETH, MAIN_DEP, PHRASE, SOL, newWorld, row, setupTwoNodes, toTargetStep, type Seen } from "../two-nodes.ts";

const realDeploys = (seen: Seen) => seen.posts.filter((p) => p.path === "/deployments" && !p.body.validate_only);
const acts = (seen: Seen) => seen.posts.filter((p) => p.path.includes("/stop") || p.path.includes("/kill") || p.path.includes("/resume"));

const REMEMBERED = {
  found: true,
  deployment_id: "rrrrrrrr-rrrr-4rrr-8rrr-rrrrrrrrrrrr",
  created_at: "2026-11-02T10:00:00Z",
  strategy_version: 1,
  environment: "mainnet",
  risk: { max_order_notional: 120, max_position_qty: 0.015, max_order_submit_rate: "10/00:00:01" },
  sizing_leverage: 3,
  caps: { [BTC]: 0.015, [ETH]: 0.4 },
};

const notional = (page: Page) => page.getByPlaceholder("e.g. 500");
const position = (page: Page) => page.getByPlaceholder("e.g. 0.02");
const leverage = (page: Page) => page.getByTestId("sizing-leverage");
const toMainnet = async (page: Page) => {
  await toTargetStep(page);
  await page.getByTestId("target-mainnet").click();
};

// ------------------------------------------------------------------------- one click

test("Mainnet deploys with one click on a real-money button: no dialog, no phrase field, no checkbox, no phrase in the request", async ({ page }) => {
  const seen = await setupTwoNodes(page, newWorld());
  await toMainnet(page);
  await page.getByRole("button", { name: "Next →" }).click();
  await notional(page).fill("500");
  await position(page).fill("0.02");
  await page.getByRole("button", { name: "Review →" }).click();
  const go = page.getByTestId("deploy-mainnet");
  await expect(go).toHaveText("Deploy to MAINNET (real money)");
  await expect(go).toHaveClass(/danger/);
  await expect(page.getByPlaceholder(PHRASE)).toHaveCount(0);
  await expect(page.getByRole("checkbox")).toHaveCount(0);
  await go.click();
  await expect.poll(() => realDeploys(seen).length).toBe(1);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(JSON.stringify(realDeploys(seen)[0].body)).not.toContain("confirm_phrase");
  expect(JSON.stringify(realDeploys(seen)[0].body)).not.toContain("understood");
  expect(seen.errors).toEqual([]);
});

test("Demo keeps its own button and its confirmation dialog", async ({ page }) => {
  const seen = await setupTwoNodes(page, newWorld());
  await toTargetStep(page);
  await page.getByRole("button", { name: "Next →" }).click();
  await notional(page).fill("500");
  await position(page).fill("0.02");
  await page.getByRole("button", { name: "Review →" }).click();
  await expect(page.getByTestId("deploy-mainnet")).toHaveCount(0);
  await page.getByRole("button", { name: "Deploy…" }).click();
  await expect(page.getByText("Confirm deployment")).toBeVisible();
  expect(realDeploys(seen)).toHaveLength(0);
});

test("stop all mainnet deployments, flatten, kill: nothing typed, no phrase in any request", async ({ page }) => {
  const w = newWorld({ demoActive: [row(DEMO_DEP, BTC, "demo")], mainnetActive: [row(MAIN_DEP, ETH, "mainnet")] });
  const seen = await setupTwoNodes(page, w);
  await page.goto("/deploy");
  const main = page.getByTestId("node-section-mainnet");
  await main.getByTestId("deployment-card").getByRole("button", { name: "Stop & flatten…" }).click();
  await expect(page.getByRole("dialog").locator("input")).toHaveCount(0);
  await page.getByRole("button", { name: "Flatten positions now" }).click();
  await main.getByTestId("deployment-card").getByTestId("kill-deployment").click();
  await expect(page.getByTestId("kill-dialog").locator("input")).toHaveCount(0);
  await page.getByRole("button", { name: "Kill now" }).click();
  await page.getByTestId("kill-close").click();
  await main.getByTestId("stop-all-mainnet").click();
  await expect(page.getByTestId("stop-all-dialog").locator("input")).toHaveCount(0);
  await expect(page.getByTestId("stop-all-dialog")).not.toContainText(/phrase/i);
  await page.getByRole("button", { name: "Stop all mainnet deployments" }).last().click();
  await expect.poll(() => acts(seen).length).toBe(3);
  expect(acts(seen)[0]).toMatchObject({ path: `/deployments/${MAIN_DEP}/stop`, body: { flatten: true } });
  expect(acts(seen)[2]).toMatchObject({ path: "/deployments/stop", body: { all: true, node: "mainnet" } });
  for (const a of acts(seen)) expect(a.body).not.toHaveProperty("confirm_phrase");
  expect(seen.errors).toEqual([]);
});

test("a deployment an older node left paused shows plain text and a one-click Resume that sends no phrase", async ({ page }) => {
  const w = newWorld({ mainnetActive: [row(MAIN_DEP, ETH, "mainnet", { paused_restart: true, node_state: "paused_restart" })] });
  const seen = await setupTwoNodes(page, w);
  await page.goto("/deploy");
  const card = page.getByTestId("node-section-mainnet").getByTestId("deployment-card");
  await expect(card).toContainText("Paused after a node restart.");
  await expect(card).not.toContainText(/phrase/i);
  await card.getByRole("button", { name: "Resume deployment" }).click();
  await expect.poll(() => acts(seen).length).toBe(1);
  expect(acts(seen)[0]).toMatchObject({ path: `/deployments/${MAIN_DEP}/resume`, body: {} });
  await expect(page.getByRole("dialog")).toHaveCount(0);
});

// ------------------------------------------------------------------ what the page says about who checks the limits (B3)

const NODE_CHECKS = "The node itself refuses any order above them, and the generated code checks them too.";
const CODE_CHECKS = "They are enforced inside the generated code; order notional and submit rate also by the node's risk engine.";

test("the limits step claims the node's own check only for a target node that says it has one", async ({ page }) => {
  const seen = await setupTwoNodes(page, newWorld({ capabilities: { demo: ["timeframe_blocks", "extra_feeds"], mainnet: ["timeframe_blocks", "extra_feeds", "order_limits"] } }));
  // Demo target: an old demo node (no `order_limits`): the old sentence, never the claim
  await toTargetStep(page);
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByText(CODE_CHECKS)).toBeVisible();
  await expect(page.getByText(NODE_CHECKS)).toHaveCount(0);
  // Mainnet target: this node says it checks
  await page.getByRole("button", { name: "← Back" }).click();
  await page.getByTestId("target-mainnet").click();
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByText(NODE_CHECKS)).toBeVisible();
  await expect(page.getByText(CODE_CHECKS)).toHaveCount(0);
  expect(seen.errors).toEqual([]);
});

test("a mainnet node without the capability gets the old sentence, a demo node with it gets the claim", async ({ page }) => {
  await setupTwoNodes(page, newWorld({ capabilities: { demo: ["order_limits"], mainnet: ["timeframe_blocks"] } }));
  await toTargetStep(page);
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByText(NODE_CHECKS)).toBeVisible();
  await page.getByRole("button", { name: "← Back" }).click();
  await page.getByTestId("target-mainnet").click();
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByText(CODE_CHECKS)).toBeVisible();
  await expect(page.getByText(NODE_CHECKS)).toHaveCount(0);
});

// ------------------------------------------------------------------ remembered limits

test("remembered limits fill the notional, the position cap and the leverage, say so, and go in the request", async ({ page }) => {
  const seen = await setupTwoNodes(page, newWorld({ remembered: REMEMBERED }));
  await toMainnet(page);
  await expect.poll(() => seen.remembered.length).toBe(1);
  expect(seen.remembered[0]).toContain(`strategy_id=${STRATEGY_ID}`);
  expect(seen.remembered[0]).toContain(`instrument_id=${BTC}`);
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(notional(page)).toHaveValue("120");
  await expect(position(page)).toHaveValue("0.015");
  await expect(leverage(page)).toHaveValue("3");
  await expect(page.getByTestId("remembered-note")).toHaveText("Filled in from your last mainnet deployment of this strategy on BTCUSDT (2026-11-02). Change them if you want.");
  await page.getByRole("button", { name: "Review →" }).click();
  await page.getByTestId("deploy-mainnet").click();
  await expect.poll(() => realDeploys(seen).length).toBe(1);
  expect(realDeploys(seen)[0].body).toMatchObject({ environment: "mainnet", sizing_leverage: 3, risk: { max_order_notional: 120, max_position_qty: 0.015 } });
  // asked once per strategy and coin set: going back and forth asks nothing more
  expect(seen.remembered).toHaveLength(1);
});

test("the lookup is asked once, only for Mainnet, and never for Demo", async ({ page }) => {
  const seen = await setupTwoNodes(page, newWorld({ remembered: REMEMBERED }));
  await toTargetStep(page);
  await page.waitForTimeout(500);
  expect(seen.remembered).toHaveLength(0);
  await page.getByTestId("target-mainnet").click();
  await expect.poll(() => seen.remembered.length).toBe(1);
  await page.getByTestId("target-demo").click();
  await page.getByTestId("target-mainnet").click();
  await page.waitForTimeout(500);
  expect(seen.remembered).toHaveLength(1);
});

test("a value the owner typed is never overwritten by the remembered limits", async ({ page }) => {
  const seen = await setupTwoNodes(page, newWorld());
  let release!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  // the answer comes late: the owner is already typing
  await page.route("**/api/deployments/remembered-limits*", async (route) => {
    await held;
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(REMEMBERED) });
  });
  await toMainnet(page);
  await page.getByRole("button", { name: "Next →" }).click();
  await notional(page).fill("250");
  await leverage(page).fill("7");
  release();
  await expect(position(page)).toHaveValue("0.015"); // the field the owner left alone is filled
  await expect(notional(page)).toHaveValue("250");
  await expect(leverage(page)).toHaveValue("7");
  await expect(page.getByTestId("remembered-note")).toBeVisible();
  await page.getByRole("button", { name: "Review →" }).click();
  await page.getByTestId("deploy-mainnet").click();
  await expect.poll(() => realDeploys(seen).length).toBe(1);
  expect(realDeploys(seen)[0].body).toMatchObject({ sizing_leverage: 7, risk: { max_order_notional: 250, max_position_qty: 0.015 } });
});

test("several coins: each coin's own cap comes from the remembered caps", async ({ page }) => {
  const seen = await setupTwoNodes(page, newWorld({ remembered: REMEMBERED }));
  await toMainnet(page);
  await expect.poll(() => seen.remembered.length).toBe(1);
  await page.getByRole("button", { name: "Choose coins…" }).click();
  await page.getByRole("checkbox", { name: `Select ${ETH}` }).check();
  await page.getByRole("button", { name: "Done" }).click();
  await expect.poll(() => seen.remembered.length).toBe(2);
  expect(seen.remembered[1]).toContain(`instrument_id=${BTC}`);
  expect(seen.remembered[1]).toContain(`instrument_id=${ETH}`);
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId(`position-cap-${BTC}`)).toHaveValue("0.015");
  await expect(page.getByTestId(`position-cap-${ETH}`)).toHaveValue("0.4");
  await expect(notional(page)).toHaveValue("120");
  await expect(page.getByTestId("remembered-note")).toContainText("BTCUSDT, ETHUSDT");
});

test("nothing remembered: the fields stay empty and required, there is no note", async ({ page }) => {
  const seen = await setupTwoNodes(page, newWorld());
  await toMainnet(page);
  await expect.poll(() => seen.remembered.length).toBe(1);
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(notional(page)).toHaveValue("");
  await expect(position(page)).toHaveValue("");
  await expect(leverage(page)).toHaveValue("1");
  await expect(page.getByTestId("remembered-note")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Review →" })).toBeDisabled();
  await notional(page).fill("500");
  await position(page).fill("0.02");
  await expect(page.getByRole("button", { name: "Review →" })).toBeEnabled();
});

test("a failed lookup is ignored: the fields stay as they are and nothing is shown", async ({ page }) => {
  const seen = await setupTwoNodes(page, newWorld({ remembered: "fail" }));
  await toMainnet(page);
  await expect.poll(() => seen.remembered.length).toBe(1);
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(notional(page)).toHaveValue("");
  await expect(page.getByTestId("remembered-note")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Review →" })).toBeDisabled();
  expect(seen.errors).toEqual([]);
});

test("Deploy to mainnet from a demo deployment: the remembered mainnet limits win over the demo values", async ({ page }) => {
  const w = newWorld({ demoActive: [row(DEMO_DEP, BTC, "demo")], remembered: REMEMBERED });
  await setupTwoNodes(page, w);
  await page.goto("/deploy");
  await page.getByTestId("node-section-demo").getByTestId("deploy-to-mainnet").click();
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(notional(page)).toHaveValue("120"); // the demo deployment had 500
  await expect(position(page)).toHaveValue("0.015"); // and 0.02
  await expect(leverage(page)).toHaveValue("3"); // and 1
  await expect(page.getByTestId("remembered-note")).toBeVisible();
});

test("Deploy to mainnet from a demo deployment with nothing remembered: the demo values and leverage 1", async ({ page }) => {
  const w = newWorld({ demoActive: [row(DEMO_DEP, SOL, "demo", { risk: { max_order_notional: 300, max_position_qty: 5, max_order_submit_rate: "10/00:00:01" } })] });
  await setupTwoNodes(page, w);
  await page.goto("/deploy");
  await page.getByTestId("node-section-demo").getByTestId("deploy-to-mainnet").click();
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(notional(page)).toHaveValue("300");
  await expect(position(page)).toHaveValue("5");
  await expect(leverage(page)).toHaveValue("1");
  await expect(page.getByTestId("remembered-note")).toHaveCount(0);
});

// --------------------------------------------------------------- the node's size limits

test("the node's size limits are shown with the refused count, and its alert is shown like the order budget's", async ({ page }) => {
  const limits = { max_order_notional: 100, max_position_qty: 0.02, enforced_by: "node", checked: 40, denied_notional: 2, denied_position: 1, denied_price_unknown: 0, alert: "ETHUSDT: 3 order(s) refused in the last 60 s", last_denied: { at: "2026-11-02T10:00:00Z", reason: "notional above 100" } };
  const instance = { instrument_id: ETH, slot: "MMMMM", nautilus_strategy_id: "GraphStrategy-MMMMM", state: "loaded", error: null, risk_cap: "code-only", since: 1_800_000_000, order_limits: limits };
  const dep = row(MAIN_DEP, ETH, "mainnet", { instances: [instance], alerts: [{ kind: "order_limits", instrument_id: ETH, text: limits.alert }] });
  const seen = await setupTwoNodes(page, newWorld({ mainnetActive: [dep] }));
  await page.goto("/deploy");
  const card = page.getByTestId("node-section-mainnet").getByTestId("deployment-card");
  await expect(card.getByTestId("current-isolation")).toContainText("Size limits: order max 100, position max 0.02 (checked by the node, 3 refused)");
  await expect(card.getByTestId("isolation-alert")).toHaveAttribute("data-kind", "order_limits");
  await expect(card.getByTestId("isolation-alert")).toContainText("Size limit: ETHUSDT: 3 order(s) refused in the last 60 s");
  expect(seen.errors).toEqual([]);
});

test("a mainnet deployment with no alert shows the size limits but no alert", async ({ page }) => {
  const limits = { max_order_notional: 100, max_position_qty: null, enforced_by: "node", checked: 0, denied_notional: 0, denied_position: 0, denied_price_unknown: 0, alert: null, last_denied: null };
  const instance = { instrument_id: ETH, slot: "MMMMM", nautilus_strategy_id: "GraphStrategy-MMMMM", state: "loaded", error: null, risk_cap: "code-only", since: 1_800_000_000, order_limits: limits };
  await setupTwoNodes(page, newWorld({ mainnetActive: [row(MAIN_DEP, ETH, "mainnet", { instances: [instance], alerts: [] })] }));
  await page.goto("/deploy");
  const card = page.getByTestId("node-section-mainnet").getByTestId("deployment-card");
  await expect(card.getByTestId("isolation-limits")).toContainText("order max 100, position max not set (checked by the node, 0 refused)");
  await expect(card.getByTestId("isolation-alert")).toHaveCount(0);
});
