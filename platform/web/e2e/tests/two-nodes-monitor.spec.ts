// Patch D62b: the Monitor with two nodes. A Demo / Mainnet switch (remembered, but Demo again when the mainnet node is not
// running); Mainnet reads the second backend (/monitor-mainnet/..., REST and WebSocket); the two nodes' data never mix, not even
// for a moment after a switch; a mainnet node that is not started is said in plain words with no request and no socket; the paper
// parts are not shown for Mainnet. Both backends are mocked with DISTINCT data (accounts, prices, positions).

import { expect, test } from "@playwright/test";
import { BTC, DEMO_ACCOUNT, DEMO_DEP, DEMO_MID, ETH, MAIN_ACCOUNT, MAIN_DEP, MAIN_MID, newWorld, row, setupTwoNodes } from "../two-nodes.ts";

const withDeployments = () => newWorld({ demoActive: [row(DEMO_DEP, BTC, "demo")], mainnetActive: [row(MAIN_DEP, ETH, "mainnet")] });

test("one node only (today): no switch, the demo Monitor as always, no request to the second backend", async ({ page }) => {
  const seen = await setupTwoNodes(page, newWorld({ twoNodes: false }));
  await page.goto("/live");
  await expect(page.getByTestId("monitor-node-switch")).toHaveCount(0);
  await expect(page.getByText(DEMO_ACCOUNT)).toBeVisible();
  await expect(page.getByText("Simulated account (paper)")).toBeVisible();
  await page.waitForTimeout(1000);
  expect(seen.mainnetRequests).toEqual([]);
  expect(seen.sockets.mainnet).toBe(0);
  expect(seen.errors).toEqual([]);
});

test("the switch: Demo first, then Mainnet shows the other backend's data and none of the demo data", async ({ page }) => {
  const seen = await setupTwoNodes(page, withDeployments());
  await page.goto("/live");
  await expect(page.getByTestId("monitor-node-demo")).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByText(DEMO_ACCOUNT)).toBeVisible();
  await expect(page.getByText(DEMO_MID).first()).toBeVisible();
  await expect(page.getByText("Simulated account (paper)")).toBeVisible();
  expect(seen.sockets.mainnet, "Demo is shown: the mainnet backend is not asked").toBe(0);
  expect(seen.mainnetRequests).toEqual([]);

  await page.getByTestId("monitor-node-mainnet").click();
  await expect(page.getByTestId("monitor-node-mainnet")).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByText(MAIN_ACCOUNT)).toBeVisible();
  await expect(page.getByText(MAIN_MID).first()).toBeVisible();
  await expect(page.getByText("MAINNET · REAL FUNDS").first()).toBeVisible();
  // nothing of the demo node under the Mainnet label
  await expect(page.getByText(DEMO_ACCOUNT)).toHaveCount(0);
  await expect(page.getByText(DEMO_MID)).toHaveCount(0);
  await expect(page.getByText("Simulated account (paper)")).toHaveCount(0);
  await expect(page.getByText("Previous paper sessions")).toHaveCount(0);
  // the demo socket was closed; the demo backend is not read any more
  await expect.poll(() => seen.closed.demo).toBe(1);
  expect(seen.sockets.mainnet).toBe(1);
  // while Mainnet is shown nothing asks the DEMO backend any more (REST, candles, socket)
  const demoBefore = seen.demoRequests.length;
  await page.waitForTimeout(2000);
  expect(seen.demoRequests.slice(demoBefore), "no request to /monitor/ while Mainnet is shown").toEqual([]);
  // the Deployments panel lists the mainnet node's deployments only
  const rows = page.getByTestId("monitor-deployments").getByTestId("monitor-deployment");
  await expect(rows).toHaveCount(1);
  await expect(rows).toHaveAttribute("data-deployment-id", MAIN_DEP);
  await expect(page.getByTestId("monitor-stop-all")).toHaveAttribute("data-node", "mainnet");
  await expect(page.getByTestId("monitor-stop-all")).toContainText("Stop all mainnet deployments (1)");

  // and back: the mainnet data is gone again
  await page.getByTestId("monitor-node-demo").click();
  await expect(page.getByText(DEMO_ACCOUNT)).toBeVisible();
  await expect(page.getByText(MAIN_ACCOUNT)).toHaveCount(0);
  await expect(page.getByText(MAIN_MID)).toHaveCount(0);
  await expect.poll(() => seen.closed.mainnet).toBe(1);
  await expect(page.getByTestId("monitor-deployments").getByTestId("monitor-deployment")).toHaveAttribute("data-deployment-id", DEMO_DEP);
  expect(seen.errors).toEqual([]);
});

test("no demo data flashes under the Mainnet label while the mainnet snapshot is still on its way", async ({ page }) => {
  const w = withDeployments();
  w.mainnetSnapshotDelayMs = 1800;
  await setupTwoNodes(page, w);
  await page.goto("/live");
  await expect(page.getByText(DEMO_ACCOUNT)).toBeVisible();
  // from the click on, the demo account must never be in the page again, not even for one frame (watched on every DOM change)
  await page.evaluate((account) => {
    const w = window as unknown as { __armed: boolean; __sawDemo: boolean };
    w.__armed = false;
    w.__sawDemo = false;
    const check = () => {
      if (w.__armed && document.body.innerText.includes(account)) { w.__sawDemo = true; (w as unknown as { __snap: string }).__snap = document.body.innerText.slice(0, 1500); }
    };
    new MutationObserver(check).observe(document.body, { subtree: true, childList: true, characterData: true });
    requestAnimationFrame(function tick() {
      check();
      requestAnimationFrame(tick);
    });
  }, DEMO_ACCOUNT);
  // arm and click in one task, so the watch starts at the click and not before it
  await page.evaluate(() => {
    (window as unknown as { __armed: boolean }).__armed = true;
    (document.querySelector('[data-testid="monitor-node-mainnet"]') as HTMLElement).click();
  });
  // the delay window: the demo account and price are already gone, the mainnet ones not there yet
  await expect(page.getByText(DEMO_ACCOUNT)).toHaveCount(0);
  await expect(page.getByText(DEMO_MID)).toHaveCount(0);
  await expect(page.getByText(MAIN_ACCOUNT)).toHaveCount(0);
  await expect(page.getByText("Waiting for the first snapshot…")).toBeVisible();
  await expect(page.getByText(MAIN_ACCOUNT)).toBeVisible({ timeout: 8_000 });
  await expect(page.getByText(DEMO_ACCOUNT)).toHaveCount(0);
  expect(await page.evaluate(() => (window as unknown as { __sawDemo: boolean }).__sawDemo), "the demo account was in the page after the switch: " + (await page.evaluate(() => (window as unknown as { __snap?: string }).__snap))).toBe(false);
});

test("the choice is remembered, and Demo is shown again when the mainnet node is not running", async ({ page }) => {
  const w = withDeployments();
  const seen = await setupTwoNodes(page, w);
  await page.goto("/live");
  await page.getByTestId("monitor-node-mainnet").click();
  await expect(page.getByText(MAIN_ACCOUNT)).toBeVisible();
  expect(await page.evaluate(() => window.localStorage.getItem("monitor.node"))).toBe("mainnet");
  await page.reload();
  await expect(page.getByTestId("monitor-node-mainnet")).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByText(MAIN_ACCOUNT)).toBeVisible();

  // the mainnet node is not started any more: after a reload the page falls back to Demo, with no request to the mainnet backend
  w.mainnet.running = false;
  w.mainnetActive = []; // nothing is deployed on it: with real-money deployments the page stays on Mainnet (next tests)
  await expect(page.getByTestId("monitor-node-demo")).toHaveAttribute("aria-pressed", "true", { timeout: 10_000 }); // the open page notices: Demo again, and the mainnet backend is not asked any more
  await page.waitForTimeout(500);
  const before = seen.mainnetRequests.length;
  const sockets = seen.sockets.mainnet;
  await page.reload();
  await expect(page.getByTestId("monitor-node-demo")).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByText(DEMO_ACCOUNT)).toBeVisible();
  await page.waitForTimeout(1000);
  expect(seen.mainnetRequests.length).toBe(before);
  expect(seen.sockets.mainnet).toBe(sockets);
});

test("Mainnet clicked while the node is not started: a plain note, no request, no socket, no error noise", async ({ page }) => {
  const w = withDeployments();
  w.mainnet.running = false;
  w.mainnetActive = [];
  const seen = await setupTwoNodes(page, w);
  await page.goto("/live");
  await page.getByTestId("monitor-node-mainnet").click();
  await expect(page.getByTestId("mainnet-not-started")).toContainText("The mainnet node is not started.");
  await expect(page.getByText("Lost connection to the monitor service")).toHaveCount(0);
  await page.waitForTimeout(1500);
  expect(seen.mainnetRequests).toEqual([]);
  expect(seen.sockets.mainnet).toBe(0);
  expect(seen.errors).toEqual([]);
  // Demo is one click away
  await page.getByTestId("monitor-node-demo").click();
  await expect(page.getByText(DEMO_ACCOUNT)).toBeVisible();
});

test("the demo node down while the mainnet node runs: the mainnet Monitor still works", async ({ page }) => {
  const w = withDeployments();
  w.demoNode.available = false;
  await setupTwoNodes(page, w);
  await page.goto("/live");
  await page.getByTestId("monitor-node-mainnet").click();
  await expect(page.getByText(MAIN_ACCOUNT)).toBeVisible();
  await expect(page.getByTestId("monitor-deployments").getByTestId("monitor-deployment")).toHaveAttribute("data-deployment-id", MAIN_DEP);
});

test("the mainnet Monitor stops by node: Stop all in its Deployments panel names the mainnet node", async ({ page }) => {
  const seen = await setupTwoNodes(page, withDeployments());
  await page.goto("/live");
  await page.getByTestId("monitor-node-mainnet").click();
  await page.getByTestId("monitor-stop-all").click();
  await expect(page.getByTestId("stop-all-dialog")).toHaveAttribute("data-node", "mainnet");
  await page.getByRole("button", { name: "Stop all mainnet deployments" }).last().click();
  await expect.poll(() => seen.posts.filter((p) => p.path === "/deployments/stop").length).toBe(1);
  expect(seen.posts.find((p) => p.path === "/deployments/stop")?.body).toMatchObject({ all: true, node: "mainnet" });
});

test("a strategy filter chosen on one node is cleared by a switch to the other node", async ({ page }) => {
  await setupTwoNodes(page, withDeployments());
  await page.goto("/live");
  await page.evaluate(() => window.localStorage.setItem("zevs.monitor.filter.v1", JSON.stringify({ strategies: ["GraphStrategy-DDDDD"], coins: [] })));
  await page.reload();
  await expect(page.getByText(DEMO_ACCOUNT)).toBeVisible();
  await page.getByTestId("monitor-node-mainnet").click();
  await expect(page.getByText(MAIN_ACCOUNT)).toBeVisible();
  await expect.poll(async () => JSON.parse((await page.evaluate(() => window.localStorage.getItem("zevs.monitor.filter.v1"))) ?? "{}").strategies).toEqual([]);
});

test("with browser storage blocked the switch still works for this visit (nothing is remembered)", async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(window, "localStorage", {
      get() {
        throw new DOMException("denied", "SecurityError");
      },
    });
  });
  const seen = await setupTwoNodes(page, withDeployments());
  await page.goto("/live");
  await expect(page.getByText(DEMO_ACCOUNT)).toBeVisible();
  await page.getByTestId("monitor-node-mainnet").click();
  await expect(page.getByText(MAIN_ACCOUNT)).toBeVisible();
  expect(seen.errors).toEqual([]);
});

test("real-money deployments active and the node status gone stale: Mainnet stays, with a plain warning (picked)", async ({ page }) => {
  const w = withDeployments();
  await setupTwoNodes(page, w);
  await page.goto("/live");
  await page.getByTestId("monitor-node-mainnet").click();
  await expect(page.getByText(MAIN_ACCOUNT)).toBeVisible();
  w.mainnet.running = false;
  await expect(page.getByTestId("mainnet-stale")).toContainText("1 deployment cannot be checked", { timeout: 10_000 });
  await expect(page.getByTestId("monitor-node-mainnet")).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByText("The mainnet node is not started")).toHaveCount(0);
});

test("the same after a reload with Mainnet remembered: the page stays on Mainnet and warns", async ({ page }) => {
  const w = withDeployments();
  await setupTwoNodes(page, w);
  await page.goto("/live");
  await page.getByTestId("monitor-node-mainnet").click();
  await expect(page.getByText(MAIN_ACCOUNT)).toBeVisible();
  w.mainnet.running = false;
  await page.reload();
  await expect(page.getByTestId("monitor-node-mainnet")).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByTestId("mainnet-stale")).toBeVisible();
  await expect(page.getByText("The mainnet node is not started")).toHaveCount(0);
});

test("Mainnet remembered: no demo socket is opened and thrown away while the node state is loading", async ({ page }) => {
  const w = withDeployments();
  const seen = await setupTwoNodes(page, w);
  await page.goto("/live");
  await page.getByTestId("monitor-node-mainnet").click();
  await expect(page.getByText(MAIN_ACCOUNT)).toBeVisible();
  const demoSockets = seen.sockets.demo;
  await page.reload();
  await expect(page.getByText(MAIN_ACCOUNT)).toBeVisible();
  expect(seen.sockets.demo, "no new demo socket").toBe(demoSockets);
});

test("data check: demo telemetry rows are never shown under the Mainnet label after a switch", async ({ page }) => {
  const w = withDeployments();
  await setupTwoNodes(page, w);
  const rows = { strategies: [{ strategy_id: "GraphStrategy-LEAKD", instrument_id: BTC, bars: 5, events: 1, age_s: 1, bar: null }], dropped: 0, server_time: 1_800_000_000, hours: 6 };
  await page.route("**/monitor/api/telemetry/latest**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(route.request().url().includes("strategy_id=") ? {} : rows) }));
  // the mainnet backend answers the same call only after a while: whatever is in the page meanwhile came from before the switch
  await page.route("**/monitor-mainnet/api/telemetry/latest**", async (route) => {
    await new Promise((r) => setTimeout(r, 3500));
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(route.request().url().includes("strategy_id=") ? {} : { strategies: [], dropped: 0, server_time: 1_800_000_000, hours: 6 }) });
  });
  const leak = page.locator('[data-testid="decision-strategy"][data-strategy-id="GraphStrategy-LEAKD"]');
  await page.goto("/live");
  await expect(leak.first()).toBeVisible({ timeout: 10_000 });
  await page.getByTestId("monitor-node-mainnet").click();
  await expect(page.getByText(MAIN_ACCOUNT)).toBeVisible();
  await page.waitForTimeout(1500); // inside the mainnet backend's delay
  expect(await leak.count(), "a demo telemetry row is in the page while the mainnet backend has not answered").toBe(0); // a point-in-time check: no retry that would wait for the mainnet answer
});

test("Mainnet remembered and the deployments never load: no endless spinner, the owner can reach the Monitor", async ({ page }) => {
  const w = withDeployments();
  await setupTwoNodes(page, w);
  await page.goto("/live");
  await page.getByTestId("monitor-node-mainnet").click();
  await expect(page.getByText(MAIN_ACCOUNT)).toBeVisible();
  await page.route("**/api/deployments", (route) => (route.request().method() === "GET" ? route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ code: "internal", message: "boom" }) }) : route.fallback()));
  await page.reload();
  await expect(page.getByText("Loading…")).toHaveCount(0, { timeout: 10_000 });
  // the one-node look: Demo is shown (the node state is unknown), and nothing is stuck
  await expect(page.getByText(DEMO_ACCOUNT)).toBeVisible();
});
