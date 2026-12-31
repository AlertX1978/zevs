// While a dialog is open no message ever lies over one of its buttons: after a refused Kill, Stop or Delete the person can
// try again at once. The newest message can be read and dismissed, an error stays above a success, the dialog never
// moves when a message comes or goes, and every message stays in the live region. With no dialog open, the buttons of the rows
// can always be reached. /api and both Monitors are mocked.

import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID } from "../mock-api.ts";
import { BTC, ETH, SOL, newWorld, row, setupTwoNodes, strategy, toTargetStep } from "../two-nodes.ts";

const SIZES = [[360, 640], [375, 667], [640, 360], [667, 375], [899, 375], [900, 600], [1024, 600], [1366, 600], [1366, 768], [1920, 1080]] as const;
const LONG_NAME = "A long strategy name with many words and one_part_that_cannot_break_0123456789";
const DEP = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";
const PAUSED = "ffffffff-ffff-4fff-8fff-ffffffffffff";

/** The refusal of the n-th request: short and very long ones in turn, all different (the same one twice is one message). */
function refusal(n: number) {
  const long = Array.from({ length: 6 }, () => "The node did not answer in time, so nothing was changed on the exchange or on the node.").join(" ");
  const message = n % 2 === 0 ? `Refusal ${n}: not accepted.` : `Refusal ${n}: ${long} one_part_that_cannot_break_0123456789_0123456789_0123456789 END`;
  return { error: `refused_${n}`, code: `refused_${n}`, message };
}

/** every POST to Kill, Stop or Resume and every DELETE of a strategy is refused with a new message */
async function refuseAll(page: Page) {
  let n = 0;
  await page.route(/\/api\/(deployments\/(stop|[^/]+\/(kill|stop|resume))|strategies\/[^/]+)$/, async (route) => {
    const method = route.request().method();
    if (method !== "POST" && method !== "DELETE") return route.fallback();
    await route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify(refusal(n++)) });
  });
}

async function monitor(page: Page, nodes: "one node" | "two nodes") {
  const two = nodes === "two nodes";
  const node = two ? "mainnet" : "demo";
  const coins = [BTC, ETH, SOL];
  const active = [
    row(DEP, BTC, node, { strategy_name: LONG_NAME, label: LONG_NAME, instruments: coins, instrument_count: 3, instances: coins.map((c, i) => ({ instrument_id: c, slot: `S${i}`, nautilus_strategy_id: `GraphStrategy-S${i}`, state: "loaded", error: null, risk_cap: "code-only", since: 1 })) }),
    row(PAUSED, ETH, node, { paused_restart: true, node_state: "paused_restart" }),
  ];
  await setupTwoNodes(page, newWorld(two ? { mainnetActive: active } : { twoNodes: false, demoActive: active }));
  await refuseAll(page);
  await page.goto("/live");
  if (two) await page.getByTestId("monitor-node-mainnet").click();
  await expect(page.getByTestId("monitor-deployment")).toHaveCount(2);
}

/** What is wrong on screen now: buttons of the dialog that a click cannot reach, and the newest message not being readable. */
async function faults(page: Page) {
  await page.waitForTimeout(250); // messages and the dialog rise into their places
  return page.evaluate(() => {
    const out: string[] = [];
    const hit = (el: Element, x: number, y: number) => el.contains(document.elementFromPoint(x, y));
    const inWindow = (r: DOMRect) => r.left >= 0 && r.top >= 0 && r.right <= window.innerWidth + 0.5 && r.bottom <= window.innerHeight + 0.5;
    for (const button of document.querySelectorAll<HTMLElement>(".modal-head button, .modal-foot button")) {
      const r = button.getBoundingClientRect();
      const points = [0.08, 0.5, 0.92].flatMap((x) => [0.2, 0.5, 0.8].map((y) => [r.left + r.width * x, r.top + r.height * y]));
      // a disabled button is measured too: it must not be hidden either
      const bad = points.filter(([x, y]) => !hit(button, x, y)).length;
      if (bad > 0 || !inWindow(r)) out.push(`button "${button.textContent}" covered at ${bad}/9 points${inWindow(r) ? "" : ", outside the window"}`);
    }
    const toasts = [...document.querySelectorAll<HTMLElement>(".toast")];
    if (toasts.length === 0) return out;
    const newest = toasts[toasts.length - 1];
    const dismiss = newest.querySelector<HTMLElement>('button[aria-label="Dismiss"]')!;
    const text = newest.querySelector<HTMLElement>(".t-msg")!;
    for (const [name, el] of [["its Dismiss", dismiss], ["its first line", newest.querySelector<HTMLElement>(".t-code") ?? text]] as const) {
      el.scrollIntoView({ block: "nearest" });
      const r = el.getBoundingClientRect();
      if (!inWindow(r) || !hit(el, r.left + r.width / 2, r.top + Math.min(r.height / 2, 6))) out.push(`newest message: ${name} cannot be seen`);
    }
    text.scrollIntoView({ block: "end" });
    const r = text.getBoundingClientRect();
    if (r.bottom > window.innerHeight + 0.5 || !hit(newest, r.left + 4, r.bottom - 4)) out.push("newest message: its end cannot be reached");
    return out;
  });
}

const boxes = (page: Page) => page.evaluate(() => JSON.stringify([...document.querySelectorAll(".modal, .modal-head button, .modal-foot button")].map((el) => { const r = el.getBoundingClientRect(); return [r.x, r.y, r.width, r.height].map(Math.round); })));
const clearToasts = (page: Page) => page.evaluate(() => document.querySelectorAll<HTMLElement>('.toast button[aria-label="Dismiss"]').forEach((b) => b.click()));

/** The dialog's own confirm button is refused once, then three times more; after each, its buttons are free and in place. */
async function refusedFourTimes(page: Page, confirm: string) {
  const button = page.locator(".modal-foot").getByRole("button", { name: confirm });
  await expect(button).toBeVisible();
  // the dialog has risen into its place (a fixed wait was too short on a busy computer)
  await page.locator(".modal").evaluate((m) => Promise.all(m.getAnimations().map((a) => a.finished)).then(() => undefined));
  const before = await boxes(page);
  const found: string[] = [];
  for (let i = 1; i <= 4; i++) {
    await button.click({ timeout: 5000 });
    await expect(page.locator(".toast.error")).toHaveCount(i);
    await expect(button).toBeEnabled();
    if (i === 1 || i === 4) found.push(...(await faults(page)).map((f) => `${i} message(s): ${f}`));
    expect.soft(await boxes(page), `the dialog stays where it is (${i} messages)`).toBe(before);
    if (found.length > 0) break;
  }
  expect(found).toEqual([]);
  // every message is in the live region for a screen reader, also one that has scrolled out of sight
  const region = page.getByRole("region", { name: "Notifications" });
  await expect(region).toHaveAttribute("aria-live", "polite");
  await expect(region.getByRole("alert")).toHaveCount(4);
  await clearToasts(page);
  await expect(page.locator(".toast")).toHaveCount(0);
  expect(await boxes(page)).toBe(before);
}

const rowButton = (page: Page, name: string) => page.getByTestId("monitor-deployment").first().getByRole("button", { name, exact: true });

for (const [width, height] of SIZES) {
  test.describe(`${width}x${height}`, () => {
    test.use({ viewport: { width, height } });

    for (const [name, open, confirm] of [["Kill", "Kill…", "Kill now"], ["Stop", "Stop…", "Stop strategy"], ["Stop & flatten", "Stop & flatten…", "Flatten positions now"]] as const) {
      test(`${name} on mainnet, three coins: refusals never cover the dialog's buttons`, async ({ page }) => {
        await monitor(page, "two nodes");
        await rowButton(page, open).click();
        await refusedFourTimes(page, confirm);
      });
    }

    test("Stop all mainnet deployments: refusals never cover the dialog's buttons", async ({ page }) => {
      await monitor(page, "two nodes");
      await page.getByTestId("monitor-stop-all").click();
      await refusedFourTimes(page, "Stop all mainnet deployments");
    });

    test("Delete strategy: refusals never cover the dialog's buttons", async ({ page }) => {
      await setupTwoNodes(page, newWorld());
      await refuseAll(page);
      await page.goto("/strategies");
      await page.getByRole("row").filter({ hasText: strategy.name }).getByRole("button", { name: "Delete" }).click();
      await refusedFourTimes(page, "Delete");
    });

    test("Switch to MAINNET: messages that are already there do not cover the dialog's buttons", async ({ page }) => {
      await monitor(page, "one node");
      const resume = page.getByRole("button", { name: "Resume" });
      for (let i = 1; i <= 4; i++) {
        await resume.click();
        await expect(page.locator(".toast.error")).toHaveCount(i);
      }
      // by the menu, not by address, so the messages stay; dispatched, because with no dialog open a message may lie over
      // the link or the button until it is dismissed
      if (width < 768) await page.getByRole("button", { name: "Menu" }).dispatchEvent("click");
      await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Settings" }).dispatchEvent("click");
      await page.locator("button.mode-opt.mainnet").dispatchEvent("click");
      await expect(page.getByRole("dialog")).toContainText("REAL FUNDS");
      await expect(page.locator(".toast.error")).toHaveCount(4);
      expect(await faults(page)).toEqual([]);
    });

    test("an error stays above a later success message while a dialog is open", async ({ page }) => {
      await monitor(page, "two nodes");
      await rowButton(page, "Kill…").click();
      await page.getByRole("button", { name: "Kill now" }).click();
      await expect(page.locator(".toast.error")).toHaveCount(1);
      await page.locator(".modal-foot").getByRole("button", { name: "Cancel" }).click();
      await page.route(/\/resume$/, (route) => route.fulfill({ status: 200, contentType: "application/json", body: "{}" }));
      await page.getByRole("button", { name: "Resume" }).click();
      await expect(page.locator(".toast.success")).toHaveCount(1);
      await rowButton(page, "Stop…").click();
      await page.waitForTimeout(250);
      const error = page.locator(".toast.error");
      const seen = await error.evaluate((el) => {
        const r = el.getBoundingClientRect();
        return { top: r.top, hit: el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + 6)) };
      });
      expect(seen.hit).toBe(true);
      expect(seen.top).toBeLessThan((await page.locator(".toast.success").boundingBox())!.y);
      // and it does not run out while the dialog is open (an error otherwise leaves after 10 s, a success after 4.5 s)
      if (width === 1366 && height === 768) {
        await page.waitForTimeout(11_000);
        await expect(page.locator(".toast")).toHaveCount(2);
        await page.locator(".modal-foot").getByRole("button", { name: "Cancel" }).click();
        await expect(page.locator(".toast")).toHaveCount(0, { timeout: 15_000 });
      }
    });

    test("Confirm deployment: a later refusal that is an info message is on top of an earlier error", async ({ page }) => {
      await setupTwoNodes(page, newWorld());
      let refusals = 0;
      await page.route(/\/api\/deployments$/, async (route) => {
        if (route.request().method() !== "POST" || route.request().postDataJSON().validate_only) return route.fallback();
        const [status, code] = refusals++ === 0 ? [503, "node_busy"] : [409, "no_node_for_environment"];
        await route.fulfill({ status, contentType: "application/json", body: JSON.stringify({ error: code, code, message: "The node did not answer in time, so nothing was changed on the exchange or on the node." }) });
      });
      await toTargetStep(page);
      await page.getByRole("button", { name: "Next →" }).click();
      await page.getByPlaceholder("e.g. 500").fill("500");
      await page.getByPlaceholder("e.g. 0.02").fill("0.02");
      await page.getByRole("button", { name: "Review →" }).click();
      await page.getByRole("button", { name: "Deploy…" }).click();
      const deploy = page.locator(".modal-foot").getByRole("button", { name: "Deploy", exact: true });
      await deploy.click();
      await expect(page.locator(".toast.error")).toHaveCount(1);
      await deploy.click();
      const refusal = page.locator(".toast.info");
      await expect(refusal).toContainText("Nothing was deployed");
      await page.waitForTimeout(250);
      // read without scrolling: its first line is in sight, above the older error, which is still there
      expect(await refusal.evaluate((el) => { const r = el.getBoundingClientRect(); return el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + 14)); })).toBe(true);
      expect((await refusal.boundingBox())!.y).toBeLessThan((await page.locator(".toast.error").boundingBox())!.y);
      await expect(page.locator(".toast")).toHaveCount(2);
      expect(await faults(page)).toEqual([]);
    });

    // with no dialog open the messages scroll in their strip too: four of them once lay over every button of the rows
    for (const path of ["/live", "/deploy"]) {
      test(`${path}: four refused presses on Resume leave every Stop, Stop & flatten, Kill and Resume of the rows free`, async ({ page }) => {
        await monitor(page, "one node");
        if (path !== "/live") await page.goto(path);
        const rows = page.getByTestId(path === "/live" ? "monitor-deployment" : "deployment-card");
        await expect(rows).toHaveCount(2);
        const resume = rows.getByRole("button", { name: "Resume", exact: true });
        for (let i = 1; i <= 4; i++) {
          await resume.click({ timeout: 5000 }); // a real click: it fails when a message lies over the button
          await expect(page.locator(".toast.error")).toHaveCount(i);
        }
        await page.waitForTimeout(250);
        const buttons = rows.getByRole("button", { name: /^(Stop|Kill|Resume)/ });
        expect(await buttons.count()).toBeGreaterThanOrEqual(7);
        const covered = await buttons.evaluateAll((all) =>
          all.filter((button) => {
            button.scrollIntoView({ block: "center" });
            const r = button.getBoundingClientRect();
            return [0.08, 0.5, 0.92].some((x) => [0.2, 0.5, 0.8].some((y) => !button.contains(document.elementFromPoint(r.left + r.width * x, r.top + r.height * y))));
          }).map((button) => button.textContent),
        );
        expect(covered).toEqual([]);
        // the newest message is on top and can be dismissed; the others are still there
        await page.locator(".toast.error").last().getByRole("button", { name: "Dismiss" }).click({ timeout: 5000 });
        await expect(page.locator(".toast.error")).toHaveCount(3);
      });
    }
  });
}

test("Stop is refused, later it works: the success is on top, and the old error does not outlive it", async ({ page }) => {
  await monitor(page, "two nodes");
  await rowButton(page, "Stop…").click();
  const stop = page.locator(".modal-foot").getByRole("button", { name: "Stop strategy" });
  await stop.click();
  await expect(page.locator(".toast.error")).toHaveCount(1);
  await page.waitForTimeout(11_000); // longer than an error stays without a dialog
  await expect(page.locator(".toast.error")).toHaveCount(1);
  await page.route(/\/stop$/, (route) => route.fulfill({ status: 200, contentType: "application/json", body: "{}" }));
  await stop.click();
  await expect(page.locator(".toast.success")).toHaveCount(1);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await page.waitForTimeout(250);
  expect((await page.locator(".toast.success").boundingBox())!.y).toBeLessThan((await page.locator(".toast.error").boundingBox())!.y);
  await expect(page.locator(".toast.success")).toHaveCount(0, { timeout: 10_000 });
  await expect(page.locator(".toast.error")).toHaveCount(0, { timeout: 2_000 });
});
