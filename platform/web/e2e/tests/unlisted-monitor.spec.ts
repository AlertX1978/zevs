// The Monitor and a strategy that the node runs but no list holds (GET /deployments `unlisted`): the Deployments panel never
// says that nothing runs then, and points to the Deploy page, which has its Stop.

import { expect, test, type Page } from "@playwright/test";
import { BTC, MAIN_DEP, deploymentsDoc, newWorld, row, setupTwoNodes } from "../two-nodes.ts";

const STRAY = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";
const NOTHING = "No deployment is running. Start one from the Deploy page.";
const UNLISTED = "The node runs a strategy that is not in this list. Open the Deploy page to see it and stop it.";

async function open(page: Page, strayOn: "demo" | "mainnet" | null, extra: Record<string, unknown> = {}) {
  const world = newWorld();
  await setupTwoNodes(page, world);
  const doc = () => ({ ...deploymentsDoc(world), ...extra, ...(strayOn ? { unlisted: [{ id: STRAY, instrument_ids: [BTC], node: strayOn }] } : {}) });
  await page.route("**/api/deployments", (route) => (route.request().method() === "GET" ? route.fulfill({ json: doc() }) : route.fallback()));
  await page.goto("/live");
}

const empty = (page: Page) => page.getByTestId("monitor-deployments-empty");
const layoutView = (page: Page) => page.getByRole("button", { name: "Edit layout", exact: true }).click();

test("a layout view with only an unlisted strategy never says that nothing runs", async ({ page }) => {
  await open(page, "demo");
  await layoutView(page);
  await expect(empty(page)).toHaveText([UNLISTED]);
  await empty(page).getByRole("link", { name: "Deploy page" }).click();
  await expect(page.getByTestId("unlisted-deployment")).toContainText("not in this list");
});

test("the plain Monitor with only an unlisted strategy says so, also beside a migration note", async ({ page }) => {
  await open(page, "demo", { migration_note: "a note" });
  await expect(page.getByTestId("monitor-migration-note")).toContainText("a note");
  await expect(empty(page)).toHaveText([UNLISTED]);
});

test("an unlisted strategy of the other node does not count", async ({ page }) => {
  await open(page, "mainnet");
  await layoutView(page);
  await expect(empty(page)).toHaveText([NOTHING]);
  await page.getByTestId("monitor-node-mainnet").click();
  await expect(empty(page)).toHaveText([UNLISTED]);
});

test("with nothing unlisted the empty panel is as before", async ({ page }) => {
  await open(page, null);
  await layoutView(page);
  await expect(empty(page)).toHaveText([NOTHING]);
});

// A layout that was saved, so that the page opens with the Deployments panel in it.
async function openSavedLayout(page: Page, list: (route: import("@playwright/test").Route, call: number) => unknown) {
  await setupTwoNodes(page, newWorld());
  const layout = { id: "00000000-0000-4000-8000-000000000001", name: "Mine", is_default: true, created_at: 1, updated_at: 1, spec: { version: 2, panels: [{ id: "deployments", kind: "deployments", x: 0, y: 0, w: 12, h: 9 }] } };
  await page.route("**/api/monitor/layouts**", (route) => route.fulfill({ json: { layouts: [layout], max_layouts: 50 } }));
  let calls = 0;
  await page.route("**/api/deployments", (route) => (route.request().method() === "GET" ? list(route, ++calls) : route.fallback()));
  await page.goto("/live");
  await expect(page.getByTestId("monitor-grid")).toBeVisible();
}

const unknown = (page: Page) => page.getByTestId("monitor-deployments-unknown");

test("saved layout, the list answers 500: the panel says that it does not know what runs", async ({ page }) => {
  await openSavedLayout(page, (route) => route.fulfill({ status: 500, json: { error: "boom", message: "boom" } }));
  await expect(unknown(page)).toHaveText("The list of deployments could not be read, so this page does not know what runs.");
  await expect(page.getByText("No deployment is running")).toHaveCount(0);
});

test("saved layout, the list has not answered: loading, not 'nothing runs'", async ({ page }) => {
  await openSavedLayout(page, () => new Promise(() => {}));
  await expect(unknown(page)).toHaveText("Loading the deployments…");
  await expect(page.getByText("No deployment is running")).toHaveCount(0);
});

test("saved layout, an error after a good answer keeps what was known", async ({ page }) => {
  let failed = 0;
  await openSavedLayout(page, (route, call) => (call === 1 ? route.fulfill({ json: deploymentsDoc(newWorld()) }) : (failed++, route.fulfill({ status: 500, json: { error: "boom", message: "boom" } }))));
  await expect(empty(page)).toHaveText([NOTHING]);
  await expect.poll(() => failed, { timeout: 15_000 }).toBeGreaterThan(0);
  await expect(empty(page)).toHaveText([NOTHING]);
  await expect(unknown(page)).toHaveCount(0);
});

test("the plain Monitor shows no Deployments panel while the list cannot be read", async ({ page }) => {
  await setupTwoNodes(page, newWorld());
  await page.route("**/api/deployments", (route) => (route.request().method() === "GET" ? route.fulfill({ status: 500, json: { error: "boom", message: "boom" } }) : route.fallback()));
  await page.goto("/live");
  await expect(page.getByRole("button", { name: "Edit layout", exact: true })).toBeVisible();
  await page.waitForTimeout(1000);
  await expect(unknown(page)).toHaveCount(0);
  await expect(empty(page)).toHaveCount(0);
});

// A narrow window: the header badge, which names the unlisted strategy too, wraps. Both badges: the node that can trade
// and the one that only reads data (Real-money trading off).
for (const width of [375, 430]) {
  for (const gate of [true, false]) {
    test(`${width} px, ${gate ? "trading on" : "data only"}: an unlisted mainnet strategy gives no sideways scroll and its Stop stays clickable`, async ({ page }) => {
      await page.setViewportSize({ width, height: 800 });
      const world = newWorld({ mainnetActive: [row(MAIN_DEP, BTC, "mainnet")] });
      world.mainnet.gate = gate;
      await setupTwoNodes(page, world);
      await page.route("**/api/deployments", (route) => (route.request().method() === "GET" ? route.fulfill({ json: { ...deploymentsDoc(world), unlisted: [{ id: STRAY, instrument_ids: [BTC], node: "mainnet" }] } }) : route.fallback()));
      const sideways = () => page.evaluate(() => Math.max(document.documentElement.scrollWidth - document.documentElement.clientWidth, ...[...document.querySelectorAll("main.main")].map((m) => m.scrollWidth - m.clientWidth)));

      await page.goto("/deploy");
      await expect(page.getByTestId("mainnet-indicator")).toContainText("and a strategy that is not in the list");
      const stop = page.getByTestId("unlisted-deployment").locator("xpath=..").getByRole("button", { name: "Stop" });
      await stop.click({ trial: true }); // on screen, enabled and nothing over it
      expect(await sideways()).toBeLessThanOrEqual(0);

      await page.goto("/live");
      await page.getByTestId("monitor-node-mainnet").click();
      await expect(page.getByTestId("mainnet-indicator")).toContainText("and a strategy that is not in the list");
      await page.getByTestId("monitor-deployment").getByRole("button", { name: "Stop…", exact: true }).click({ trial: true });
      await page.getByTestId("monitor-stop-all").click({ trial: true });
      expect(await sideways()).toBeLessThanOrEqual(0);
    });
  }
}
