// Patch D62b: the deployments of both nodes on the Deploy page, with a clear node badge; stop, stop-all, kill and resume act on the
// right node (stop all is per node and names it); the header says when the mainnet node runs and how many mainnet deployments are
// active; "Deploy to mainnet" only prefills the wizard (from an active card and from the history). /api and both Monitors are mocked.

import { expect, test } from "@playwright/test";
import { BTC, DEMO_DEP, ETH, MAIN_DEP, PHRASE, SOL, newWorld, row, setupTwoNodes, type Seen } from "../two-nodes.ts";

const stops = (seen: Seen) => seen.posts.filter((p) => p.path.includes("/stop") || p.path.includes("/kill") || p.path.includes("/resume"));
const realDeploys = (seen: Seen) => seen.posts.filter((p) => p.path === "/deployments" && !p.body.validate_only);

const both = () => newWorld({ demoActive: [row(DEMO_DEP, BTC, "demo")], mainnetActive: [row(MAIN_DEP, ETH, "mainnet", { risk_by_instrument: {} })] });

test("both nodes' deployments are listed under their node, each card with its node badge", async ({ page }) => {
  const seen = await setupTwoNodes(page, both());
  await page.goto("/deploy");
  const demo = page.getByTestId("node-section-demo");
  const main = page.getByTestId("node-section-mainnet");
  await expect(demo.getByTestId("deployment-card")).toHaveCount(1);
  await expect(main.getByTestId("deployment-card")).toHaveCount(1);
  await expect(demo.getByTestId("deployment-card")).toHaveAttribute("data-deployment-id", DEMO_DEP);
  await expect(main.getByTestId("deployment-card")).toHaveAttribute("data-deployment-id", MAIN_DEP);
  await expect(demo.getByTestId("node-badge")).toHaveAttribute("data-node", "demo");
  await expect(main.getByTestId("node-badge")).toHaveAttribute("data-node", "mainnet");
  await expect(main.getByText("MAINNET · REAL FUNDS").first()).toBeVisible();
  // the demo node holds no exchange keys: its panel does not show them; the mainnet node's does
  await expect(demo.getByTestId("node-panel-demo")).not.toContainText("API keys");
  await expect(main.getByTestId("node-panel-mainnet")).toContainText("API keys");
  // the mainnet card reads the mainnet Monitor, the demo card the demo one
  await expect.poll(() => seen.mainnetRequests.some((u) => u === "/monitor-mainnet/api/state")).toBe(true);
  expect(seen.errors).toEqual([]);
});

test("the header says the mainnet node runs and how many mainnet deployments are active", async ({ page }) => {
  const w = both();
  await setupTwoNodes(page, w);
  await page.goto("/deploy");
  await expect(page.getByTestId("mainnet-indicator")).toHaveText("MAINNET NODE RUNNING · 1 deployment");
  w.mainnetActive = [];
  await expect(page.getByTestId("mainnet-indicator")).toHaveText("MAINNET NODE RUNNING · 0 deployments", { timeout: 10_000 });
  w.mainnet.running = false;
  await expect(page.getByTestId("mainnet-indicator")).toHaveCount(0, { timeout: 10_000 });
});

test("the mainnet node down with deployments on it is said in the header; the demo node down does not hide the mainnet one", async ({ page }) => {
  const w = both();
  w.mainnet.running = false;
  await setupTwoNodes(page, w);
  await page.goto("/deploy");
  await expect(page.getByTestId("mainnet-down")).toContainText("1 deployment cannot be seen");
  await expect(page.getByTestId("node-section-mainnet").getByText("node status unavailable")).toBeVisible();
  w.mainnet.running = true;
  w.demoNode.available = false;
  await expect(page.getByTestId("mainnet-indicator")).toBeVisible({ timeout: 10_000 });
  await expect(page.getByTestId("node-section-mainnet").getByText("loaded on node")).toBeVisible();
});

test("mainnet not started and nothing deployed: a short note, no card, no request to the second backend", async ({ page }) => {
  const w = newWorld();
  w.mainnet.running = false;
  const seen = await setupTwoNodes(page, w);
  await page.goto("/deploy");
  await expect(page.getByTestId("mainnet-not-started")).toContainText("The mainnet node is not started");
  await expect(page.getByTestId("node-section-mainnet").getByTestId("deployment-card")).toHaveCount(0);
  await page.waitForTimeout(1200);
  expect(seen.mainnetRequests).toEqual([]);
});

test("stop all is per node, says which node, and names it in the request", async ({ page }) => {
  const w = both();
  const seen = await setupTwoNodes(page, w);
  await page.goto("/deploy");
  await expect(page.getByTestId("stop-all-mainnet")).toHaveText("Stop all mainnet deployments (1)…");
  await expect(page.getByTestId("stop-all-demo")).toHaveText("Stop all demo deployments (1)…");
  await page.getByTestId("stop-all-mainnet").click();
  const dialog = page.getByTestId("stop-all-dialog");
  await expect(dialog).toHaveAttribute("data-node", "mainnet");
  await expect(dialog).toContainText("mainnet node");
  await expect(dialog).toContainText("The demo node keeps running");
  await page.getByRole("button", { name: "Stop all mainnet deployments" }).last().click();
  await expect.poll(() => stops(seen).length).toBe(1);
  expect(stops(seen)[0]).toMatchObject({ path: "/deployments/stop", body: { all: true, node: "mainnet" } });
  // the demo node's button works the same way for the demo node
  await page.getByTestId("stop-all-demo").click();
  await expect(page.getByTestId("stop-all-dialog")).toHaveAttribute("data-node", "demo");
  await page.getByRole("button", { name: "Stop all demo deployments" }).last().click();
  await expect.poll(() => stops(seen).length).toBe(2);
  expect(stops(seen)[1]).toMatchObject({ path: "/deployments/stop", body: { all: true, node: "demo" } });
  expect(stops(seen).every((s) => s.body.node === "mainnet" || s.body.node === "demo")).toBe(true);
  expect(seen.errors).toEqual([]);
});

test("stop, flatten and kill of a mainnet deployment go to its own id; a flatten on mainnet needs no phrase", async ({ page }) => {
  const seen = await setupTwoNodes(page, both());
  await page.goto("/deploy");
  const main = page.getByTestId("node-section-mainnet").getByTestId("deployment-card");
  await main.getByRole("button", { name: "Stop deployment…" }).click();
  await page.getByRole("button", { name: "Stop strategy" }).click();
  await expect.poll(() => stops(seen).length).toBe(1);
  expect(stops(seen)[0]).toMatchObject({ path: `/deployments/${MAIN_DEP}/stop`, body: { flatten: false } });
  await main.getByRole("button", { name: "Stop & flatten…" }).click();
  const go = page.getByRole("button", { name: "Flatten positions now" });
  await expect(page.getByPlaceholder(PHRASE)).toHaveCount(0);
  await expect(go).toBeEnabled();
  await go.click();
  await expect.poll(() => stops(seen).length).toBe(2);
  expect(stops(seen)[1]).toMatchObject({ path: `/deployments/${MAIN_DEP}/stop`, body: { flatten: true } });
  expect(stops(seen)[1].body).not.toHaveProperty("confirm_phrase");
  await main.getByTestId("kill-deployment").click();
  await page.getByRole("button", { name: "Kill now" }).click();
  await expect.poll(() => stops(seen).length).toBe(3);
  expect(stops(seen)[2].path).toBe(`/deployments/${MAIN_DEP}/kill`);
});

test("a paused mainnet deployment is resumed on its own id with one click and no phrase", async ({ page }) => {
  const w = newWorld({ mainnetActive: [row(MAIN_DEP, ETH, "mainnet", { paused_restart: true, node_state: "paused_restart" })] });
  const seen = await setupTwoNodes(page, w);
  await page.goto("/deploy");
  await expect(page.getByText("PAUSED AFTER RESTART").first()).toBeVisible();
  await expect(page.getByText("Paused after a node restart.").first()).toBeVisible();
  await page.getByTestId("node-section-mainnet").getByRole("button", { name: "Resume", exact: true }).first().click();
  await expect.poll(() => stops(seen).length).toBe(1);
  expect(stops(seen)[0]).toMatchObject({ path: `/deployments/${MAIN_DEP}/resume`, body: {} });
  expect(stops(seen)[0].body).toEqual({});
});

test("the history lists both nodes with a node column; only demo rows offer Deploy to mainnet", async ({ page }) => {
  const w = newWorld({
    demoHistory: [row("hhhhhhhh-1111-4111-8111-111111111111", SOL, "demo", { state: "stopped", stopped_at: 1_799_999_000, stop_reason: "operator: stop", created_at: 1_799_990_000 })],
    mainnetHistory: [row("hhhhhhhh-2222-4222-8222-222222222222", ETH, "mainnet", { state: "stopped", stopped_at: 1_799_999_500, stop_reason: "operator: stop", created_at: 1_799_995_000 })],
  });
  await setupTwoNodes(page, w);
  await page.goto("/deploy");
  const nodes = page.getByTestId("history-node");
  await expect(nodes).toHaveCount(2);
  await expect(page.getByTestId("history-node").filter({ hasText: "Mainnet" })).toHaveAttribute("data-node", "mainnet");
  await expect(page.getByTestId("history-to-mainnet")).toHaveCount(1);
});

// ------------------------------------------------------------------------------- promote

test("Deploy to mainnet from a running demo deployment only prefills: strategy version, coin, inputs, caps and the target Mainnet", async ({ page }) => {
  const seen = await setupTwoNodes(page, both());
  await page.goto("/deploy");
  await expect(page.getByTestId("node-section-mainnet").getByTestId("deploy-to-mainnet")).toHaveCount(0); // a mainnet card has no promote
  await page.getByTestId("node-section-demo").getByTestId("deploy-to-mainnet").click();
  await expect(page.getByTestId("promote-note")).toContainText("EMA inputs v1 · BTCUSDT · fast=5");
  await expect(page.getByTestId("target-mainnet")).toHaveAttribute("aria-checked", "true");
  await expect(page.getByTestId("coin-chip")).toHaveAttribute("data-coin", BTC); // the coin is copied: it runs on both nodes
  await expect(page.getByRole("button", { name: "Next →" })).toBeEnabled();
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("input-fast")).toHaveValue("5");
  await expect(page.getByPlaceholder("e.g. 500")).toHaveValue("500");
  await expect(page.getByPlaceholder("e.g. 0.02")).toHaveValue("0.02");
  await expect(page.getByTestId("sizing-leverage")).toHaveValue("1");
  await page.getByRole("button", { name: "Review →" }).click();
  await expect(page.getByTestId("review-instruments")).toHaveText(BTC);
  // nothing was sent: the owner still presses Deploy (Patch D63: the real-money button itself, one click)
  expect(realDeploys(seen)).toHaveLength(0);
  await expect(page.getByRole("button", { name: "Deploy to MAINNET (real money)" })).toBeEnabled();
  expect(realDeploys(seen)).toHaveLength(0);
});

test("Deploy to mainnet from a stopped demo deployment in the history", async ({ page }) => {
  const stopped = row("hhhhhhhh-1111-4111-8111-111111111111", SOL, "demo", { state: "stopped", stopped_at: 1_799_999_000, stop_reason: "operator: stop", created_at: 1_799_990_000, inputs: { fast: 12, slow: 21 }, label: "EMA inputs v1 · SOLUSDT · fast=12", risk: { max_order_notional: 300, max_position_qty: 5, max_order_submit_rate: "10/00:00:01" } });
  const w = newWorld({ demoHistory: [stopped] });
  const seen = await setupTwoNodes(page, w);
  await page.goto("/deploy");
  await page.getByTestId("history-to-mainnet").click();
  await expect(page.getByTestId("promote-note")).toContainText("fast=12");
  await expect(page.getByTestId("target-mainnet")).toHaveAttribute("aria-checked", "true");
  await expect(page.getByTestId("coin-chip")).toHaveAttribute("data-coin", SOL);
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("input-fast")).toHaveValue("12");
  await expect(page.getByPlaceholder("e.g. 500")).toHaveValue("300");
  await expect(page.getByPlaceholder("e.g. 0.02")).toHaveValue("5");
  expect(realDeploys(seen)).toHaveLength(0);
});

test("Deploy to mainnet while the mainnet node cannot take it: the form opens on Mainnet, says why, and cannot go on", async ({ page }) => {
  const w = both();
  w.mainnet.running = false;
  await setupTwoNodes(page, w);
  await page.goto("/deploy");
  await page.getByTestId("node-section-demo").getByTestId("deploy-to-mainnet").click();
  await expect(page.getByTestId("target-mainnet")).toHaveAttribute("aria-checked", "true");
  await expect(page.getByTestId("mainnet-blockers")).toContainText("The mainnet node is not started.");
  await expect(page.getByRole("button", { name: "Next →" })).toBeDisabled();
});

test("Deploy again of a mainnet deployment stays on Mainnet", async ({ page }) => {
  await setupTwoNodes(page, both());
  await page.goto("/deploy");
  await page.getByTestId("node-section-mainnet").getByTestId("deploy-again").click();
  await expect(page.getByTestId("target-mainnet")).toHaveAttribute("aria-checked", "true");
  await expect(page.getByTestId("again-note")).toContainText("Deploying again");
});

test("Deploy to mainnet, then Back: the next wizard step opens on Demo again", async ({ page }) => {
  await setupTwoNodes(page, both());
  await page.goto("/deploy");
  await page.getByTestId("node-section-demo").getByTestId("deploy-to-mainnet").click();
  await expect(page.getByTestId("target-mainnet")).toHaveAttribute("aria-checked", "true");
  await page.getByRole("button", { name: "← Back" }).click();
  await page.locator("select.select").first().selectOption({ index: 1 });
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("target-demo")).toHaveAttribute("aria-checked", "true");
});

test("Deploy to mainnet, then the owner picks Demo: the note no longer says the target is Mainnet", async ({ page }) => {
  await setupTwoNodes(page, both());
  await page.goto("/deploy");
  await page.getByTestId("node-section-demo").getByTestId("deploy-to-mainnet").click();
  await expect(page.getByTestId("promote-note")).toBeVisible();
  await page.getByTestId("target-demo").click();
  await expect(page.getByTestId("promote-note")).toHaveCount(0);
  await expect(page.getByTestId("again-note")).toContainText("Deploying again");
  await expect(page.getByTestId("again-note")).not.toContainText("target is Mainnet");
  // and back to Mainnet: the promote note returns
  await page.getByTestId("target-mainnet").click();
  await expect(page.getByTestId("promote-note")).toBeVisible();
});

test("a refused resume of a mainnet deployment is shown without a host command", async ({ page }) => {
  const w = newWorld({ mainnetActive: [row(MAIN_DEP, ETH, "mainnet", { paused_restart: true, node_state: "paused_restart" })] });
  await setupTwoNodes(page, w);
  await page.route("**/api/deployments/*/resume", (route) => route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ error: "demo_node_not_pinned", code: "demo_node_not_pinned", message: "Recreate the demo node once (docker compose up -d --no-deps node) before the first mainnet deployment." }) }));
  await page.goto("/deploy");
  await page.getByTestId("node-section-mainnet").getByRole("button", { name: "Resume", exact: true }).first().click();
  await expect(page.getByText(/recreated once before the first mainnet deployment/).first()).toBeVisible();
  await expect(page.getByText(/docker|compose/i)).toHaveCount(0);
  await expect(page.getByText("Nothing was changed.").first()).toBeVisible(); // a resume changes nothing; "Nothing was deployed." is for deploys
  await expect(page.getByText("Nothing was deployed.")).toHaveCount(0);
});
