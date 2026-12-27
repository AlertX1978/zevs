// Patch D70: the "Real-money trading" switch in Settings replaces the hand-typed `.env` line. One click turns it on or off (no
// password, no phrase, only the CSRF header), turning it off is refused while an order-placing mainnet deployment is active, the
// card says when the node has not picked a change up yet, and the Deploy page, the header and the Mainnet node card talk about the
// switch and about a node that is "started, data only" instead of an .env line or a docker command. /api and both Monitors are mocked.

import { expect, test } from "@playwright/test";
import { MAIN_DEP, ETH, newWorld, row, setupTwoNodes, toTargetStep, type World } from "../two-nodes.ts";

const NOT_THIS = [/BYBIT_MAINNET_CONFIRM/, /deploy\/\.env/, /docker/i, /--profile/];

async function noOldWords(page: import("@playwright/test").Page, scope?: string) {
  const text = await (scope ? page.getByTestId(scope) : page.locator("body")).innerText();
  for (const bad of NOT_THIS) expect(text, String(bad)).not.toMatch(bad);
}

const off = (): World => {
  const w = newWorld();
  w.switch.on = false;
  w.mainnet.gate = false;
  return w;
};

// ------------------------------------------------------------------ the switch

test("off -> on with one click: no password, no phrase, only the CSRF header and {enabled: true}", async ({ page }) => {
  const w = off();
  const seen = await setupTwoNodes(page, w);
  await page.goto("/settings");
  const button = page.getByTestId("mainnet-switch");
  await expect(button).toHaveText("Turn on real-money trading");
  await expect(button).toHaveAttribute("data-on", "0");
  await expect(page.getByTestId("settings-card-gate")).toContainText("Real-money trading");
  await button.click();
  await expect(button).toHaveText("Turn off real-money trading");
  expect(seen.puts).toEqual([{ path: "/settings/mainnet-trading", body: { enabled: true }, csrf: true }]);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByTestId("mainnet-trading-state")).toHaveText("on");
  await noOldWords(page, "settings-card-gate");
  expect(seen.errors).toEqual([]);
});

test("on -> off with one click when nothing order-placing is active; the node then says data only", async ({ page }) => {
  const w = newWorld();
  const seen = await setupTwoNodes(page, w);
  await page.goto("/settings");
  const button = page.getByTestId("mainnet-switch");
  await expect(button).toHaveText("Turn off real-money trading");
  await expect(page.getByTestId("mainnet-node-state")).toHaveText("running");
  await button.click();
  await expect(button).toHaveText("Turn on real-money trading");
  expect(seen.puts.map((p) => p.body)).toEqual([{ enabled: false }]);
  await expect(page.getByTestId("mainnet-node-state")).toHaveText("started, data only");
  await expect(page.getByTestId("mainnet-data-only")).toContainText("market data only");
  await expect(page.getByTestId("mainnet-trading-state")).toHaveText("off");
});

test("the card says in two or three plain sentences what it does, what is still needed and that it places no order", async ({ page }) => {
  await setupTwoNodes(page, off());
  await page.goto("/settings");
  const card = page.getByTestId("settings-card-gate");
  await expect(card).toContainText("trades real money only while this switch is on");
  await expect(card).toContainText("Mainnet API keys");
  await expect(card).toContainText("both size limits");
  await expect(card).toContainText("places no order by itself");
  await noOldWords(page, "settings-card-gate");
});

test("turning it off is refused while an order-placing mainnet deployment is active: the button is off and the page names it", async ({ page }) => {
  const w = newWorld({ mainnetActive: [row(MAIN_DEP, ETH, "mainnet", { risk_by_instrument: {} })] });
  w.switch.blocked = [{ id: MAIN_DEP, strategy_name: "EMA inputs" }];
  const seen = await setupTwoNodes(page, w);
  await page.goto("/settings");
  await expect(page.getByTestId("mainnet-switch")).toBeDisabled();
  const note = page.getByTestId("mainnet-switch-blocked");
  await expect(note).toContainText("EMA inputs");
  await expect(note).toContainText("Stop it first");
  await expect(note).toContainText("Nothing is stopped for you");
  expect(seen.puts).toEqual([]);
});

test("a stale page: the API refuses to turn it off (409), the card keeps it on and shows the API's text with a link to Deploy", async ({ page }) => {
  const w = newWorld();
  w.switch.refuse = {
    status: 409,
    code: "mainnet_trading_deployments_active",
    message: "Real-money trading cannot be turned off while an order-placing mainnet deployment is active (EMA inputs). Stop it first. Nothing was changed.",
  };
  const seen = await setupTwoNodes(page, w);
  await page.goto("/settings");
  await page.getByTestId("mainnet-switch").click();
  const alert = page.getByRole("alert").filter({ hasText: "cannot be turned off" });
  await expect(alert).toContainText("EMA inputs");
  await expect(alert).toContainText("mainnet_trading_deployments_active");
  await expect(alert.getByRole("link", { name: "Open Deploy →" })).toBeVisible();
  await expect(page.getByTestId("mainnet-switch")).toHaveText("Turn off real-money trading");
  expect(seen.puts.length).toBe(1);
});

test("any other refusal is shown and nothing changes on the page", async ({ page }) => {
  const w = off();
  w.switch.refuse = { status: 500, code: "mainnet_settings_unwritable", message: "The mainnet node's settings could not be written. Nothing was changed." };
  await setupTwoNodes(page, w);
  await page.goto("/settings");
  await page.getByTestId("mainnet-switch").click();
  await expect(page.getByRole("alert").filter({ hasText: "could not be written" })).toBeVisible();
  await expect(page.getByTestId("mainnet-switch")).toHaveText("Turn on real-money trading");
});

test("the switch is on but the node has not picked it up yet: the card says so and clears by itself", async ({ page }) => {
  const w = newWorld();
  w.mainnet.gate = false;
  w.switch.pendingReads = 3;
  await setupTwoNodes(page, w);
  await page.goto("/settings");
  await expect(page.getByTestId("mainnet-switch-pending")).toContainText("has not picked the change up yet");
  await expect(page.getByTestId("settings-card-gate")).toContainText("turning on…");
  w.mainnet.gate = true;
  w.switch.pendingReads = 0;
  await expect(page.getByTestId("mainnet-switch-pending")).toHaveCount(0, { timeout: 15_000 });
});

test("the old .env line still opens the gate: the card says where it comes from and that the switch cannot close it", async ({ page }) => {
  const w = newWorld();
  w.switch.on = false;
  w.switch.source = "env";
  await setupTwoNodes(page, w);
  await page.goto("/settings");
  await expect(page.getByTestId("mainnet-switch-env")).toContainText("does not close the gate while that line is set");
  await expect(page.getByTestId("settings-card-gate")).toContainText("old .env line");
});

test("an API from before the switch: no button, only the steps", async ({ page }) => {
  const w = newWorld();
  w.switch.old = true;
  await setupTwoNodes(page, w);
  await page.goto("/settings");
  await expect(page.getByTestId("mainnet-switch")).toHaveCount(0);
  await expect(page.getByTestId("settings-card-gate")).toBeVisible();
});

// ------------------------------------------------------------------ a started node that only reads data

test("Settings: the Mainnet node card says 'started, data only' instead of 'not started'", async ({ page }) => {
  await setupTwoNodes(page, off());
  await page.goto("/settings");
  const state = page.getByTestId("mainnet-node-state");
  await expect(state).toHaveText("started, data only");
  await expect(page.getByTestId("mainnet-node-card")).toContainText("started, data only");
  await expect(page.getByTestId("mainnet-check-started")).toHaveAttribute("data-done", "1");
  await expect(page.getByTestId("mainnet-check-gate")).toHaveAttribute("data-done", "0");
  await expect(page.getByTestId("mainnet-check-gate")).toContainText("Turn it on in the Real-money trading card");
  await noOldWords(page, "mainnet-node-card");
});

test("the header shows a quiet 'data only' mark, not the red 'running' one, while the node cannot trade", async ({ page }) => {
  const w = off();
  await setupTwoNodes(page, w);
  await page.goto("/deploy");
  await expect(page.getByTestId("mainnet-data-only-indicator")).toHaveText("MAINNET NODE: DATA ONLY");
  await expect(page.getByTestId("mainnet-indicator")).toHaveCount(0);
  w.mainnet.gate = true;
  await expect(page.getByTestId("mainnet-indicator")).toHaveText("MAINNET NODE RUNNING · 0 deployments", { timeout: 15_000 });
  await expect(page.getByTestId("mainnet-data-only-indicator")).toHaveCount(0);
});

// ------------------------------------------------------------------ the Deploy page

test("Deploy: the mainnet section of a data-only node says so and points to Settings; the node panel names the source", async ({ page }) => {
  const w = off();
  await setupTwoNodes(page, w);
  await page.goto("/deploy");
  const section = page.getByTestId("node-section-mainnet");
  await expect(section.getByTestId("mainnet-data-only")).toContainText("started and reads market data only");
  await expect(section.getByTestId("mainnet-data-only")).toContainText("Real-money trading is switched off");
  await expect(section.getByTestId("node-panel-mainnet")).toContainText("off (data only)");
  await noOldWords(page, "node-section-mainnet");
  w.switch.on = true;
  w.mainnet.gate = true;
  await expect(section.getByTestId("node-panel-mainnet")).toContainText("on (Settings switch)", { timeout: 15_000 });
  await expect(section.getByTestId("mainnet-data-only")).toHaveCount(0);
});

test("Deploy: the target step explains the closed switch in plain words and never mentions a file or a command", async ({ page }) => {
  await setupTwoNodes(page, off());
  await toTargetStep(page);
  await expect(page.getByTestId("target-mainnet")).toBeDisabled();
  const reason = page.getByTestId("target-mainnet-reason");
  await expect(reason).toContainText("Real-money trading is switched off. Turn it on in Settings.");
  for (const bad of NOT_THIS) expect(await reason.innerText()).not.toMatch(bad);
  await expect(page.getByTestId("target-mainnet")).toHaveAttribute("title", /Real-money trading is switched off/);
});

test("Deploy: with the switch on, the wizard says real money needs the switch, keys and both limits, and never mentions a file", async ({ page }) => {
  await setupTwoNodes(page, newWorld());
  await toTargetStep(page);
  await page.getByTestId("target-mainnet").click();
  const alert = page.getByRole("alert").filter({ hasText: "MAINNET trades real money" });
  await expect(alert).toContainText("needs Real-money trading switched on");
  await expect(alert).toContainText("Real-money trading is on.");
  for (const bad of NOT_THIS) expect(await alert.innerText()).not.toMatch(bad);
});

test("Deploy: with the switch off the wizard alert says the API will refuse and where to turn it on", async ({ page }) => {
  const w = newWorld();
  await setupTwoNodes(page, w);
  await toTargetStep(page);
  await page.getByTestId("target-mainnet").click();
  w.mainnet.gate = false;
  w.switch.on = false;
  const blockers = page.getByTestId("mainnet-blockers");
  await expect(blockers).toContainText("Real-money trading is switched off. Turn it on in Settings.", { timeout: 15_000 });
  for (const bad of NOT_THIS) expect(await blockers.innerText()).not.toMatch(bad);
});

test("switch off with order-placing mainnet deployments still active: a note says they start as soon as it is turned on, and the click is still one click", async ({ page }) => {
  const w = off();
  w.mainnetActive = [row(MAIN_DEP, ETH, "mainnet", { risk_by_instrument: {} })];
  w.switch.blocked = [{ id: MAIN_DEP, strategy_name: "EMA inputs" }];
  const seen = await setupTwoNodes(page, w);
  await page.goto("/settings");
  const note = page.getByTestId("mainnet-switch-will-start");
  await expect(note).toContainText("still active and start trading as soon as you turn this on");
  await expect(note).toContainText("EMA inputs");
  await expect(note).toContainText("Stop them first on the Deploy page");
  await expect(page.getByTestId("mainnet-switch")).toBeEnabled();
  await page.getByTestId("mainnet-switch").click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(seen.puts.map((p) => p.body)).toEqual([{ enabled: true }]);
});

test("the OFF note says what stays on Bybit; no will-start note when nothing is active", async ({ page }) => {
  await setupTwoNodes(page, off());
  await page.goto("/settings");
  await expect(page.getByTestId("mainnet-switch-off-note")).toContainText("positions or orders that are still on Bybit stay there");
  await expect(page.getByTestId("mainnet-switch-will-start")).toHaveCount(0);
});
