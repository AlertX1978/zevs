// No page says that the mainnet node is not started, that nothing runs, or shows a count of zero while it does not know:
// the list of deployments answers an error or has not answered, the API could not open the mainnet folder, the node runs
// a strategy that is in no list, or the Monitor has received nothing.

import { expect, test, type Page, type Route } from "@playwright/test";
import { BTC, ETH, MAIN_DEP, deploymentsDoc, newWorld, row, setupTwoNodes, type World } from "../two-nodes.ts";

const STRAY = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";
const NOT_READ = "The list of mainnet deployments could not be read, so this page does not know what runs with real money.";
const LOADING = "Loading the deployments…";
const DEPLOY_NOT_STARTED = "The mainnet node is not started, so nothing runs with real money.";

type Answer = (route: Route) => unknown;
const error500: Answer = (route) => route.fulfill({ status: 500, json: { error: "boom", message: "boom" } });
const never: Answer = () => new Promise(() => {});
const UNKNOWN = [
  { name: "the list answers 500", list: error500, text: NOT_READ },
  { name: "the list has not answered", list: never, text: LOADING },
];

const active = () => newWorld({ mainnetActive: [row(MAIN_DEP, ETH, "mainnet")] });

async function setup(page: Page, world: World, list?: Answer) {
  const seen = await setupTwoNodes(page, world);
  if (list) await page.route("**/api/deployments", (route) => (route.request().method() === "GET" ? list(route) : route.fallback()));
  return seen;
}

/** The answer of the API when it could not open the mainnet folder: no node, no rows, the reason. */
const folderError: Answer = (route) => {
  const doc = deploymentsDoc(newWorld()) as Record<string, any>;
  doc.nodes.mainnet = { configured: false, engine: "multi", environment: "mainnet", current: null, active: [], node: { available: false }, history: [], migration_note: null, error: "permission denied" };
  return route.fulfill({ json: doc });
};

const withStray = (world: World, node: "demo" | "mainnet"): Answer => (route) => route.fulfill({ json: { ...deploymentsDoc(world), unlisted: [{ id: STRAY, instrument_ids: [BTC], node }] } });

const noFalseClaim = async (page: Page) => {
  await expect(page.getByText("is not started")).toHaveCount(0);
  await expect(page.getByText("nothing runs")).toHaveCount(0);
};

for (const c of UNKNOWN) {
  test(`Deploy, ${c.name}: no claim about the mainnet node`, async ({ page }) => {
    await setup(page, active(), c.list);
    await page.goto("/deploy");
    await expect(page.getByTestId("mainnet-not-started")).toContainText(c.text);
    await expect(page.getByText("No deployments yet.")).toHaveCount(0);
    await noFalseClaim(page);
  });

  test(`Monitor on Mainnet, ${c.name}: no claim about the mainnet node`, async ({ page }) => {
    await setup(page, active(), c.list);
    await page.goto("/live");
    const button = page.getByTestId("monitor-node-mainnet");
    await expect(button).toHaveAttribute("title", "It is not known whether the mainnet node is started");
    await button.click();
    await expect(page.getByTestId("mainnet-not-started")).toContainText(c.text);
    await noFalseClaim(page);
  });

  test(`Settings, ${c.name}: the mainnet node is not known`, async ({ page }) => {
    await setup(page, active(), c.list);
    await page.goto("/settings");
    const card = page.getByTestId("mainnet-node-card");
    await expect(page.getByTestId("mainnet-node-state")).toHaveText("not known");
    await expect(card).not.toContainText("not started");
    await expect(card).not.toContainText("not running");
    await expect(card).not.toContainText("0 active");
    await expect(page.getByTestId("mainnet-check-started")).toHaveAttribute("data-done", "unknown");
  });
}

test("Deploy wizard, the list answers 500: the reason at Mainnet does not say that the node is not started", async ({ page }) => {
  await setup(page, active(), error500);
  await page.goto("/deploy");
  await page.getByLabel("Strategy").selectOption({ index: 1 });
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("target-mainnet")).toBeDisabled();
  await expect(page.getByTestId("target-mainnet-reason")).toHaveText("It is not known whether the mainnet node is started.");
});

test("the API could not open the mainnet folder: Deploy, Monitor and Settings say that it is not known", async ({ page }) => {
  await setup(page, newWorld(), folderError);
  await page.goto("/deploy");
  await expect(page.getByTestId("mainnet-not-started")).toContainText(NOT_READ);
  await expect(page.getByTestId("mainnet-not-started")).toContainText("permission denied");
  await noFalseClaim(page);
  await page.goto("/live");
  await page.getByTestId("monitor-node-mainnet").click();
  await expect(page.getByTestId("mainnet-not-started")).toContainText(NOT_READ);
  await noFalseClaim(page);
  await page.goto("/settings");
  await expect(page.getByTestId("mainnet-node-state")).toHaveText("not known");
  await expect(page.getByTestId("mainnet-node-card")).not.toContainText("0 active");
});

test("a real mainnet node that is not started still says so on Deploy, Monitor and Settings", async ({ page }) => {
  const w = newWorld();
  w.mainnet.running = false;
  await setup(page, w);
  await page.goto("/deploy");
  await expect(page.getByTestId("mainnet-not-started")).toContainText(DEPLOY_NOT_STARTED);
  await page.goto("/live");
  const button = page.getByTestId("monitor-node-mainnet");
  await expect(button).toHaveAttribute("title", "The mainnet node is not started");
  await button.click();
  await expect(page.getByTestId("mainnet-not-started")).toContainText("The mainnet node is not started. There is nothing to show until it runs.");
  await page.goto("/settings");
  await expect(page.getByTestId("mainnet-node-state")).toHaveText("not started");
  await expect(page.getByTestId("mainnet-node-card")).toContainText("0 active");
  await expect(page.getByTestId("mainnet-check-started")).toHaveAttribute("data-done", "0");
});

test("Deploy with only an unlisted strategy on a node does not say that none is deployed there", async ({ page }) => {
  const w = newWorld();
  await setup(page, w, withStray(w, "mainnet"));
  await page.goto("/deploy");
  const mainnet = page.getByTestId("node-section-mainnet");
  await expect(mainnet).toContainText("The node runs a strategy that is not in this list");
  await expect(mainnet).not.toContainText("No strategy deployed");
  await expect(mainnet).not.toContainText("data-only (market data");
  await expect(page.getByTestId("node-section-demo")).toContainText("No strategy deployed"); // the other node is as before
});

test("Settings and the header count an unlisted mainnet strategy", async ({ page }) => {
  const w = newWorld();
  await setup(page, w, withStray(w, "mainnet"));
  await page.goto("/settings");
  await expect(page.getByTestId("mainnet-node-card")).toContainText("0 active, and a strategy that is not in this list");
  await expect(page.getByTestId("mainnet-indicator")).toHaveText("MAINNET NODE RUNNING · 0 deployments and a strategy that is not in the list");
});

test("Settings, Real-money trading is on and the node publishes no status: the badge does not say that it is not running", async ({ page }) => {
  const w = newWorld();
  w.mainnet.running = false;
  w.mainnet.gate = null as unknown as boolean;
  await setup(page, w);
  await page.goto("/settings");
  await expect(page.getByText("on, node status unknown")).toBeVisible();
  await expect(page.getByText("on, node not running")).toHaveCount(0);
});

test("Monitor before anything arrived: no count of zero and no 'data-only'", async ({ page }) => {
  await setup(page, newWorld());
  await page.routeWebSocket(/\/monitor\/ws/, () => {});
  await page.goto("/live");
  await expect(page.getByText("so positions are not known")).toBeVisible();
  await expect(page.getByText("so orders are not known")).toBeVisible();
  await expect(page.getByText("so balances are not known")).toBeVisible();
  await expect(page.getByText("0 open")).toHaveCount(0);
  await expect(page.getByText("0 orders")).toHaveCount(0);
  await expect(page.getByText("data-only mode): positions")).toHaveCount(0);
});

const ENDED = { generation: 1, paper: true, scope: "since_monitor_start", since: 1, currency: "USDT", strategies: [], deployments: [], combined: {}, series: [], truncated: false, ended_runs: 2, session: { realized: { USDT: "3" }, unrealized: {}, total: { USDT: "3" }, fees: {}, trades: 2, wins: 1, losses: 1, win_rate: 0.5, open_positions: 0 } };

for (const c of [
  { name: "a deployment is active", rows: () => [row(MAIN_DEP, ETH, "mainnet", { node_state: "kill_incomplete" })], list: undefined, says: false },
  { name: "the list answers 500", rows: () => [], list: error500, says: false },
  { name: "the node runs a strategy that is not in the list", rows: () => [], list: undefined, stray: true, says: false },
  { name: "nothing is deployed", rows: () => [], list: undefined, says: true },
]) {
  test(`Profit panel after ended runs, ${c.name}`, async ({ page }) => {
    const w = newWorld({ demoActive: c.rows().map((r) => ({ ...r, node: "demo" as const, environment: "demo" })) });
    await setup(page, w, c.stray ? withStray(w, "demo") : c.list);
    await page.route("**/monitor/api/strategies/pnl**", (route) => route.fulfill({ json: ENDED }));
    await page.routeWebSocket(/\/monitor\/ws/, (ws) =>
      ws.send(JSON.stringify({ type: "snapshot", status: { environment: "demo", paper: true, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, node_stale: false, messages: 1 }, instruments: {}, accounts: [], positions: [], orders: [], events: [], strategies: {}, strategy_pnl: ENDED })),
    );
    await page.goto("/live");
    const empty = page.getByTestId("pnl-empty");
    await expect(empty).toContainText("runs of this session that ended are in Strategy ledger");
    if (c.says) await expect(empty).toContainText("No strategy is running.");
    else await expect(empty).not.toContainText("No strategy is running.");
  });
}
