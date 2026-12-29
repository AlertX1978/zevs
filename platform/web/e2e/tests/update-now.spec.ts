// The update line on Windows, in a browser on the computer that runs Zevs, when there is a setup file: it names
// "Update Zevs" of the Start menu, with Download beside it. The page has no link that starts a program.
// /api is mocked.

import { expect, test, type Page } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const WINDOWS = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36";
const LINUX = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36";
const PHONE = "Mozilla/5.0 (Linux; Android 15) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Mobile Safari/537.36";
const HINT = "Open Update Zevs in the Start menu. Installed from the ZIP? Use Download and choose the folder of your Zevs.";

// another computer's name for this server, only inside this browser
test.use({ userAgent: WINDOWS, launchOptions: { args: ["--host-resolver-rules=MAP other-computer 127.0.0.1"] } });

async function setup(page: Page, setupFile = true): Promise<void> {
  await mockApi(page);
  const files = "https://zevs.app/download/9.9.9/";
  const notice = {
    version: "9.9.9", important: false, summary: "", changes_url: "https://github.com/alertx1978/zevs/releases/tag/v9.9.9",
    zip_url: `${files}zevs-9.9.9.zip`, setup_url: setupFile ? `${files}Zevs-Setup-9.9.9.exe` : null,
  };
  // the line shows what was known when the page was opened: known from an earlier page here
  await page.addInitScript((known) => window.localStorage.setItem("zevs.update.notice", known), JSON.stringify(notice));
  await page.route("**/api/update", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ enabled: true, checked_at: 1_800_000_000, version: "1.1.0", notice }) }),
  );
}

const line = (page: Page) => page.getByTestId("update-line");
const download = (page: Page) => line(page).getByRole("link", { name: "Download" });
// a link of an own type, such as zevs-update:, would start a program on the computer
const programLinks = (page: Page) => page.locator('a[href^="zevs" i]');

for (const host of ["127.0.0.1", "localhost"]) {
  test(`Windows at ${host}: the line names Update Zevs, Download beside it`, async ({ page }) => {
    await setup(page);
    await page.goto(`http://${host}:4173/strategies`);
    await expect(line(page)).toContainText(HINT);
    await expect(download(page)).toHaveAttribute("href", /Zevs-Setup-9\.9\.9\.exe$/);
    await expect(line(page)).not.toContainText("Update now");
    await expect(programLinks(page)).toHaveCount(0);
    await expect(line(page)).not.toContainText("Stop your strategies first");
  });
}

async function onlyDownload(page: Page): Promise<void> {
  await expect(line(page)).toContainText("Version 9.9.9 is available.");
  await expect(download(page)).toBeVisible();
  await expect(line(page)).toContainText("On Windows: run the new setup file on the computer that runs Zevs.");
  await expect(line(page)).not.toContainText(HINT);
  await expect(programLinks(page)).toHaveCount(0);
}

test("a browser on another computer gets Download only", async ({ page }) => {
  await setup(page);
  await page.goto("http://other-computer:4173/strategies");
  await onlyDownload(page);
});

test("without a setup file Update Zevs is not named", async ({ page }) => {
  await setup(page, false);
  await page.goto("/strategies");
  await onlyDownload(page);
});

for (const [name, userAgent] of [["Linux", LINUX], ["a telephone", PHONE]]) {
  test.describe(name, () => {
    test.use({ userAgent });
    test("Download only", async ({ page }) => {
      await setup(page);
      await page.goto("/strategies");
      await onlyDownload(page);
    });
  });
}

test.describe("a small screen with a running strategy", () => {
  test.use({ viewport: { width: 390, height: 740 } });

  test("the line leaves the Kill button free", async ({ page }) => {
    await setup(page);
    const active = {
      id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", strategy_id: "11111111-1111-4111-8111-111111111111", strategy_version: 1,
      strategy_name: "EMA risk", code_sha256: "a".repeat(64), environment: "demo", instrument_id: "BTCUSDT-LINEAR.BYBIT",
      instruments: ["BTCUSDT-LINEAR.BYBIT"], instrument_count: 1, risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
      dry_run: false, flatten_only: false, sizing_leverage: 1, inputs: {}, label: "EMA risk v1", places_orders: true, state: "active",
      created_at: 1_800_000_000, stopped_at: null, stop_reason: null, slot: "AAAAA", nautilus_strategy_id: "GraphStrategy-AAAAA",
      paused_restart: false, node_state: "loaded", node_error: null, deployment_state: "running", instances: [], alerts: [],
    };
    await page.route("**/api/deployments", (route) =>
      route.fulfill({
        status: 200, contentType: "application/json",
        body: JSON.stringify({
          engine: "multi", current: active, active: [active], history: [], mainnet_confirm_phrase_required: false,
          node: { available: true, age_seconds: 1, engine: "multi", environment: "demo", deployment: { state: "loaded" } },
        }),
      }),
    );
    await page.goto("/deploy");
    await expect(line(page)).toContainText(HINT);
    const kill = page.getByTestId("deployment-card").getByRole("button", { name: /kill/i });
    await kill.scrollIntoViewIfNeeded();
    // a trial click says whether anything lies over the button
    await kill.click({ trial: true });
    const [a, b] = [await line(page).boundingBox(), await kill.boundingBox()];
    expect(a && b && (b.y >= a.y + a.height || b.y + b.height <= a.y)).toBeTruthy();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  });
});
