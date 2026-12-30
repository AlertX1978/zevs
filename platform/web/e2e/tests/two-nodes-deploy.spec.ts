// Patch D62b: deploying with two nodes. The wizard's Target step offers Demo (paper) and Mainnet (real money); Demo is always the
// default and never remembered; Mainnet is selectable only when the mainnet node is usable and otherwise says why in plain words;
// the caps and the gate of today's mainnet deploy are unchanged and a mainnet deploy is one click (Patch D63: no typed phrase); every refusal of the second node is shown in
// plain words. An API without a second node keeps today's page. /api and both Monitor backends are mocked (e2e/two-nodes.ts).

import { expect, test, type Page } from "@playwright/test";
import { BTC, DEMO_DEP, ETH, MAIN_DEP, PHRASE, newWorld, row, setupTwoNodes, toTargetStep, type Seen, type World } from "../two-nodes.ts";

async function limitsAndReview(page: Page) {
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByPlaceholder("e.g. 500").fill("500");
  await page.getByPlaceholder("e.g. 0.02").fill("0.02");
  await page.getByRole("button", { name: "Review →" }).click();
}

const deployPosts = (seen: Seen) => seen.posts.filter((p) => p.path === "/deployments");

test("one node only (today): no target choice, the old mode card in the wizard, no request to the second backend", async ({ page }) => {
  const w = newWorld({ twoNodes: false });
  const seen = await setupTwoNodes(page, w);
  await toTargetStep(page);
  await expect(page.getByText("Environment (active mode)")).toBeVisible();
  await expect(page.getByTestId("deploy-target")).toHaveCount(0);
  await expect(page.getByText("change in Settings →")).toBeVisible();
  await limitsAndReview(page);
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect.poll(() => deployPosts(seen).filter((p) => !p.body.validate_only).length).toBe(1);
  expect(deployPosts(seen).find((p) => !p.body.validate_only)?.body.environment).toBe("demo");
  expect(seen.mainnetRequests).toEqual([]);
  expect(seen.errors).toEqual([]);
});

test("both nodes ready: Demo is the default target and a Demo deployment sends environment demo", async ({ page }) => {
  const w = newWorld();
  const seen = await setupTwoNodes(page, w);
  await toTargetStep(page);
  await expect(page.getByTestId("target-demo")).toHaveAttribute("aria-checked", "true");
  await expect(page.getByTestId("target-mainnet")).toHaveAttribute("aria-checked", "false");
  await expect(page.getByTestId("target-mainnet")).toBeEnabled();
  await expect(page.getByTestId("mainnet-blockers")).toHaveCount(0);
  await limitsAndReview(page);
  await expect(page.getByText("(deploy target)")).toBeVisible();
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect.poll(() => deployPosts(seen).filter((p) => !p.body.validate_only).length).toBe(1);
  expect(deployPosts(seen).find((p) => !p.body.validate_only)?.body).toMatchObject({ environment: "demo", dry_run: true });
  expect(seen.errors).toEqual([]);
});

test("Mainnet: the gate note and the caps of today's mainnet deploy, one click and no phrase; the target is never remembered", async ({ page }) => {
  const w = newWorld();
  const seen = await setupTwoNodes(page, w);
  await toTargetStep(page);
  await page.getByTestId("target-mainnet").click();
  await expect(page.getByTestId("target-mainnet")).toHaveAttribute("aria-checked", "true");
  await expect(page.getByText("MAINNET trades real money.")).toBeVisible();
  await limitsAndReview(page);
  // Patch D63: the final button is the real-money action; one click deploys, nothing is typed, no dialog opens
  await expect(page.getByRole("button", { name: "Deploy…" })).toHaveCount(0);
  const confirm = page.getByRole("button", { name: "Deploy to MAINNET (real money)" });
  await expect(confirm).toBeEnabled();
  await expect(page.getByPlaceholder(PHRASE)).toHaveCount(0);
  await expect(page.getByRole("checkbox")).toHaveCount(0);
  await confirm.click();
  await expect.poll(() => deployPosts(seen).filter((p) => !p.body.validate_only).length).toBe(1);
  const sent = deployPosts(seen).find((p) => !p.body.validate_only)!.body;
  expect(sent).toMatchObject({ environment: "mainnet", risk: { max_order_notional: 500, max_position_qty: 0.02 } });
  expect(sent).not.toHaveProperty("confirm_phrase");
  expect(JSON.stringify(sent)).not.toContain(PHRASE);
  // a new visit of the page starts on Demo again
  await page.reload();
  await page.locator("select.select").first().selectOption({ index: 1 });
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("target-demo")).toHaveAttribute("aria-checked", "true");
  expect(seen.errors).toEqual([]);
});

const SLEEP = "While this computer is off or asleep, nothing protects an open position, and an entry order that already waits on the exchange can still be filled.";

// the last screen before a deployment: the window "Confirm deployment", or the Review step for Mainnet (one click, no window)
for (const target of ["paper", "Mainnet", "testnet"] as const) {
  test(`the sleep sentence before a deployment: ${target}`, async ({ page }) => {
    const w = newWorld(target === "testnet" ? { mainnet: { running: true, environment: "testnet", keys: true, gate: true, error: null } } : {});
    const seen = await setupTwoNodes(page, w);
    await toTargetStep(page);
    if (target !== "paper") await page.getByTestId("target-mainnet").click();
    await limitsAndReview(page);
    await expect(page.getByText("(deploy target)")).toBeVisible();
    if (target === "Mainnet") {
      await expect(page.getByTestId("deploy-mainnet")).toBeVisible();
      await expect(page.getByRole("button", { name: "Deploy…" })).toHaveCount(0);
      await expect(page.getByTestId("review-sleep-note")).toHaveText(SLEEP);
    } else {
      await expect(page.getByTestId("review-sleep-note")).toHaveCount(0);
      await page.getByRole("button", { name: "Deploy…" }).click();
      const window = page.getByRole("dialog");
      await expect(window).toContainText("checks inside the strategy, not exchange orders.");
      if (target === "testnet") await expect(window).toContainText(SLEEP);
      else await expect(window).not.toContainText("off or asleep");
    }
    expect(deployPosts(seen).filter((p) => !p.body.validate_only)).toHaveLength(0);
    expect(seen.errors).toEqual([]);
  });
}

const BLOCKED: { name: string; world: Partial<World>; reason: RegExp; code: string }[] = [
  { name: "the mainnet node is not started", world: { mainnet: { running: false, environment: "mainnet", keys: true, gate: true, error: null } }, reason: /The mainnet node is not started/, code: "not_started" },
  { name: "no mainnet keys are saved", world: { mainnet: { running: true, environment: "mainnet", keys: false, gate: true, error: null } }, reason: /No mainnet API keys are saved/, code: "no_keys" },
  { name: "Real-money trading is switched off", world: { mainnet: { running: true, environment: "mainnet", keys: true, gate: false, error: null } }, reason: /Real-money trading is switched off/, code: "no_gate" },
  { name: "the demo node was not recreated", world: { demoNode: { available: true, pinned: false, environment: "demo", paper: true } }, reason: /demo node has to be recreated once/, code: "demo_not_pinned" },
  { name: "another node trades this account", world: { demoNode: { available: true, pinned: false, environment: "mainnet", paper: false } }, reason: /Another node trades this account/, code: "other_node_trades" },
];

for (const c of BLOCKED) {
  test(`Mainnet is disabled with its plain reason: ${c.name}`, async ({ page }) => {
    const w = newWorld(c.world);
    const seen = await setupTwoNodes(page, w);
    await toTargetStep(page);
    await expect(page.getByTestId("target-mainnet")).toBeDisabled();
    await expect(page.getByTestId("target-mainnet")).toHaveAttribute("aria-checked", "false");
    await expect(page.getByTestId("target-mainnet-reason")).toContainText(c.reason);
    await expect(page.getByTestId("target-demo")).toHaveAttribute("aria-checked", "true"); // Demo still deploys
    await expect(page.getByRole("button", { name: "Next →" })).toBeEnabled();
    expect(seen.errors).toEqual([]);
  });
}

test("the mainnet node stopped after Mainnet was chosen: the reasons are listed and nothing can be deployed", async ({ page }) => {
  const w = newWorld();
  await setupTwoNodes(page, w);
  await toTargetStep(page);
  await page.getByTestId("target-mainnet").click();
  w.mainnet.running = false;
  await expect(page.getByTestId("mainnet-blockers")).toContainText("The mainnet node is not started.", { timeout: 10_000 });
  await expect(page.getByRole("button", { name: "Next →" })).toBeDisabled();
});

const REFUSALS: { code: string; status: number; payload?: Record<string, unknown>; text: RegExp }[] = [
  { code: "demo_node_not_pinned", status: 409, text: /recreated once before the first mainnet deployment/ },
  { code: "another_node_trades_this_account", status: 409, text: /Another node trades this account/ },
  { code: "no_node_for_environment", status: 409, text: /No node runs this environment/ },
  { code: "node_status_unavailable", status: 503, payload: { node: "mainnet" }, text: /mainnet node is not publishing its status/ },
  { code: "mode_moved_to_mainnet_node", status: 409, text: /cannot change to testnet or mainnet any more/ },
];

for (const r of REFUSALS) {
  test(`the refusal ${r.code} is shown in plain words`, async ({ page }) => {
    const w = newWorld({ refuseValidate: { status: r.status, code: r.code, payload: r.payload } });
    const seen = await setupTwoNodes(page, w);
    await toTargetStep(page);
    await page.getByTestId("target-mainnet").click();
    await limitsAndReview(page);
    await page.getByRole("button", { name: /Validate/ }).click();
    await expect(page.getByText(r.code, { exact: true }).first()).toBeVisible();
    await expect(page.getByText(r.text).first()).toBeVisible();
    expect(deployPosts(seen).filter((p) => !p.body.validate_only)).toHaveLength(0);
    expect(seen.errors).toEqual([]);
  });
}

test("a refusal on the real deploy keeps the wizard and writes nothing", async ({ page }) => {
  const w = newWorld({ refuse: { status: 409, code: "demo_node_not_pinned" } });
  const seen = await setupTwoNodes(page, w);
  await toTargetStep(page);
  await page.getByTestId("target-mainnet").click();
  await limitsAndReview(page);
  await page.getByRole("button", { name: "Deploy to MAINNET (real money)" }).click();
  await expect(page.getByText(/recreated once before the first mainnet deployment/).first()).toBeVisible();
  expect(deployPosts(seen).filter((p) => !p.body.validate_only)).toHaveLength(1); // one attempt, refused
});

test("a coin is used by one deployment PER NODE: a demo coin can still run on mainnet", async ({ page }) => {
  const w = newWorld({ demoActive: [row(DEMO_DEP, BTC, "demo")], mainnetActive: [row(MAIN_DEP, ETH, "mainnet")] });
  await setupTwoNodes(page, w);
  await toTargetStep(page);
  // Demo: BTC is taken by the demo deployment
  await expect(page.getByTestId("coin-conflict-alert")).toContainText(DEMO_DEP.slice(0, 8));
  await expect(page.getByRole("button", { name: "Next →" })).toBeDisabled();
  // Mainnet: BTC is free there
  await page.getByTestId("target-mainnet").click();
  await expect(page.getByTestId("coin-conflict-alert")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Next →" })).toBeEnabled();
});

test("after a successful Mainnet deployment the next wizard starts on Demo again (same visit)", async ({ page }) => {
  const w = newWorld();
  const seen = await setupTwoNodes(page, w);
  await toTargetStep(page);
  await page.getByTestId("target-mainnet").click();
  await limitsAndReview(page);
  await page.getByRole("button", { name: "Deploy to MAINNET (real money)" }).click();
  await expect.poll(() => deployPosts(seen).filter((p) => !p.body.validate_only).length).toBe(1);
  // back on step 1 without a reload (the strategy is still chosen): go on
  await expect(page.getByText("Strategy (compiled only)")).toBeVisible();
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("target-demo")).toHaveAttribute("aria-checked", "true");
  await expect(page.getByTestId("target-mainnet")).toHaveAttribute("aria-checked", "false");
});

test("the refusal texts of the second node never name a host command", async ({ page }) => {
  const w = newWorld({ refuseValidate: { status: 409, code: "demo_node_not_pinned", message: "Recreate the demo node once (docker compose up -d --no-deps node) before the first mainnet deployment." } });
  await setupTwoNodes(page, w);
  await toTargetStep(page);
  await page.getByTestId("target-mainnet").click();
  await limitsAndReview(page);
  await page.getByRole("button", { name: /Validate/ }).click();
  await expect(page.getByText(/recreated once before the first mainnet deployment/).first()).toBeVisible();
  await expect(page.getByText(/docker|compose/i)).toHaveCount(0);
});
