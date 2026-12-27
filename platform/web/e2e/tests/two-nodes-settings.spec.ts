// Patch D62b: Settings with two nodes. With `mode.demo_only` the testnet / mainnet mode buttons are gone and a "Mainnet node" part
// of the Mode card shows the node's state and what has to be true to enable it (a short checklist, done / not done). An API without a
// second node (no `demo_only`) keeps the three mode buttons exactly as today. The exchange key cards stay.

import { expect, test } from "@playwright/test";
import { newWorld, setupTwoNodes } from "../two-nodes.ts";

const item = (page: import("@playwright/test").Page, id: string) => page.getByTestId(`mainnet-check-${id}`);

test("one node only (today): the three mode buttons, no Mainnet node part", async ({ page }) => {
  await setupTwoNodes(page, newWorld({ twoNodes: false }));
  await page.goto("/settings");
  const group = page.getByRole("group", { name: "Trading mode" });
  await expect(group.getByRole("button")).toHaveCount(3);
  await expect(group.getByText("Switch to Testnet…")).toBeVisible();
  await expect(group.getByText("Switch to Mainnet…")).toBeVisible();
  await expect(page.getByTestId("mainnet-node-card")).toHaveCount(0);
  await expect(page.getByTestId("keys-env-note")).toHaveCount(0);
});

test("demo_only: the testnet and mainnet buttons are gone and the Mainnet node shows its state", async ({ page }) => {
  const w = newWorld();
  w.mainnet.running = false;
  await setupTwoNodes(page, w);
  await page.goto("/settings");
  const group = page.getByRole("group", { name: "Trading mode" });
  await expect(group.getByRole("button")).toHaveCount(1); // Demo only
  await expect(group.getByText(/Switch to (Testnet|Mainnet)/)).toHaveCount(0);
  const card = page.getByTestId("mainnet-node-card");
  await expect(card).toBeVisible();
  await expect(page.getByTestId("mainnet-node-state")).toHaveText("not started");
  await expect(item(page, "started")).toHaveAttribute("data-done", "0");
  await expect(item(page, "gate")).toHaveAttribute("data-done", "1");
  await expect(item(page, "keys")).toHaveAttribute("data-done", "1");
  await expect(item(page, "demo_recreated")).toHaveAttribute("data-done", "1");
  await expect(item(page, "started")).toContainText("not done");
  await expect(card).toContainText("Mainnet (real money)");
  // the exchange key cards stay, with the note about the .env fallback keys
  await expect(page.getByTestId("keys-env-note")).toContainText("fallback in the .env file shows as not set here");
  await expect(page.getByTestId("settings-toggle-keys")).toBeVisible();
});

test("the checklist follows the API: running and complete, then each missing part", async ({ page }) => {
  const w = newWorld();
  await setupTwoNodes(page, w);
  await page.goto("/settings");
  await expect(page.getByTestId("mainnet-node-state")).toHaveText("running");
  for (const id of ["gate", "keys", "demo_recreated", "started"]) await expect(item(page, id)).toHaveAttribute("data-done", "1");
  // keys not saved
  w.mainnet.keys = false;
  await expect(item(page, "keys")).toHaveAttribute("data-done", "0", { timeout: 15_000 });
  await expect(item(page, "keys")).toContainText("not done");
  // the one-time .env line missing
  w.mainnet.keys = true;
  w.mainnet.gate = false;
  await expect(item(page, "gate")).toHaveAttribute("data-done", "0", { timeout: 15_000 });
  await expect(item(page, "gate")).toContainText("Without it the mainnet node only reads data");
  // the demo node still on its old settings
  w.mainnet.gate = true;
  w.demoNode.pinned = false;
  await expect(item(page, "demo_recreated")).toHaveAttribute("data-done", "0", { timeout: 15_000 });
  await expect(item(page, "demo_recreated")).toContainText("ends the current paper session");
  // the demo node not running: not known, and it does not block
  w.demoNode.available = false;
  await expect(item(page, "demo_recreated")).toHaveAttribute("data-done", "unknown", { timeout: 15_000 });
});

test("the mainnet node folder error is shown", async ({ page }) => {
  const w = newWorld();
  w.mainnet.error = "the mainnet deployment folder cannot be opened";
  await setupTwoNodes(page, w);
  await page.goto("/settings");
  await expect(page.getByTestId("mainnet-node-card")).toContainText("the mainnet deployment folder cannot be opened");
});
