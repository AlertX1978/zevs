// The page Premium (spec 10.1, REFUND-STOP.md): every state of its box on a large and a small screen, and the
// whole way from "Get Premium" to "Premium is on". /api is mocked; the stand-in for the shop and for the
// computer's licence service is a status that the test moves on. zevs.app is answered inside the browser.

import { expect, test, type Page, type Route } from "@playwright/test";
import { PREMIUM_OFF, mockApi } from "../mock-api.ts";

const DAY = 86400;
const MB = 1048576;
const CODE = "CONN-01ABC-DEFGH-JKMNP-QRSTV";
const now = () => Math.floor(Date.now() / 1000);

type Status = Record<string, any>;
type Patch = Record<string, unknown>;

const merged = (base: Status, patch: Patch): Status => {
  const out: Status = structuredClone(base);
  for (const [key, value] of Object.entries(patch)) {
    out[key] = value && typeof value === "object" && !Array.isArray(value) ? { ...out[key], ...value } : value;
  }
  return out;
};

const CONNECTED = { state: "connected", account: "a***@example.com" };
const paid = () => ({ state: "active", renewed_at: now(), valid_until: now() + 14 * DAY });

interface StandIn {
  status: Status;
  set(patch: Patch): void;
  posts: { name: string; body: Status }[];
  asked: () => number;
  refuse: Record<string, { status: number; body: Status }>;
  /** what a POST does to the status */
  on: Record<string, (body: Status) => void>;
}

/** For the page and every tab it opens. */
async function standIn(page: Page, patch: Patch = {}): Promise<StandIn> {
  const context = page.context();
  await mockApi(context as unknown as Page);
  let asked = 0;
  const shop: StandIn = {
    status: merged(PREMIUM_OFF, patch),
    set(change) {
      shop.status = merged(shop.status, change);
    },
    posts: [],
    asked: () => asked,
    refuse: {},
    on: {},
  };
  const json = (route: Route, status: number, body: unknown) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
  await context.route("**/api/premium/**", async (route) => {
    const name = new URL(route.request().url()).pathname.replace("/api/premium/", "");
    if (route.request().method() === "GET") {
      asked += 1;
      return json(route, 200, shop.status);
    }
    const body = route.request().postDataJSON() as Status;
    shop.posts.push({ name, body });
    const refused = shop.refuse[name];
    if (refused) return json(route, refused.status, refused.body);
    shop.on[name]?.(body);
    return json(route, 200, name === "connect" ? { url: shop.status.connection.url, check: "482 177", expires_at: now() + 1800 } : { accepted: true });
  });
  await context.route("https://zevs.app/**", (route) =>
    route.fulfill({ status: 200, contentType: "text/html", body: `<!doctype html><title>stand-in</title><p>${new URL(route.request().url()).pathname}</p>` }),
  );
  return shop;
}

const box = (page: Page) => page.getByTestId("premium-box");
const title = (page: Page) => box(page).locator("h3");
const buttons = (page: Page) => box(page).getByRole("button");
const sent = (shop: StandIn, name: string) => shop.posts.filter((p) => p.name === name).map((p) => p.body);

/** What the web server says it serves; in the real one it follows the API up to 2 seconds later. */
async function webServer(page: Page): Promise<{ serving: string }> {
  const web = { serving: "0123456789abcdef" };
  await page.context().route("**/premium-package.txt", (route) => route.fulfill({ status: 200, contentType: "text/plain", body: web.serving }));
  return web;
}

async function noSideScroll(page: Page): Promise<void> {
  expect(await page.evaluate(() => [...document.querySelectorAll("#main, body")].every((e) => e.scrollWidth <= e.clientWidth + 1))).toBeTruthy();
}

const STATES: [string, () => Patch, string, string[], RegExp?][] = [
  ["not connected", () => ({}), "Get Premium", ["Get Premium", "I have a code"], /You pay once on zevs\.app/],
  ["waiting for the browser", () => ({ connection: { state: "waiting", url: "https://zevs.app/connect/abc" } }), "Continue in your browser", ["Open the page again", "I have a code", "Cancel"], /482 177/],
  ["connected, not paid", () => ({ connection: CONNECTED }), "Waiting for your payment", ["Open the payment page", "Check now", "Use another account"], /a\*\*\*@example\.com/],
  ["payment seen", () => ({ connection: CONNECTED, order: "confirming" }), "We see your payment", ["Check now"]],
  ["payment in review", () => ({ connection: CONNECTED, order: "review" }), "We are looking at your payment", ["Open my account"]],
  ["downloading", () => ({ licence: paid(), package: { state: "downloading", done: 3.1 * MB, total: 9.6 * MB } }), "Downloading Premium", [], /3\.1 of 9\.6 MB/],
  ["checking", () => ({ licence: paid(), package: { state: "checking" } }), "Checking the download", []],
  ["fetching", () => ({ licence: paid(), connection: CONNECTED }), "Zevs fetches Premium", ["Check now"]],
  ["ready", () => ({ licence: paid(), package: { state: "ready", version: "1.1.0.1" } }), "Premium 1.1.0.1 is ready", ["Restart now", "Later"]],
  ["update ready", () => ({ licence: paid(), package: { state: "ready", version: "1.1.0.2", previous: "1.1.0.1" } }), "A new Premium version is ready: 1.1.0.2", ["Restart now", "Later"]],
  ["starting", () => ({ licence: paid(), package: { state: "starting" } }), "Zevs restarts", []],
  ["on", () => ({ licence: paid(), package: { state: "active", version: "1.1.0.1" } }), "Premium is on", ["Disconnect this computer", "Remove Premium"], /Version 1\.1\.0\.1/],
  ["offline", () => ({ licence: { ...paid(), state: "offline", renewed_at: now() - 3 * DAY }, package: { state: "active" } }), "Premium works without internet until", ["Check now"]],
  ["paused", () => ({ licence: { state: "paused" } }), "Premium is paused", ["Check now"]],
  ["ended", () => ({ connection: CONNECTED, licence: { state: "ended", reason: "refunded" } }), "Your licence has ended", ["Open my account"]],
  ["refund asked", () => ({ connection: CONNECTED, licence: { state: "ended", reason: "refund_requested" } }), "Premium is stopped", ["Open my account", "Check now"], /press Keep Premium/],
  ["moved", () => ({ licence: { state: "moved", reason: "other_computer" } }), "Premium is on another computer now", ["Connect this computer"]],
  ["disconnected", () => ({ licence: { state: "moved", reason: "disconnected" } }), "This computer is disconnected", ["Connect this computer", "Remove Premium"]],
  ["reconnect", () => ({ licence: { ...paid(), state: "reconnect" } }), "Please connect this computer again", ["Connect again", "Use another account"]],
  ["no package yet", () => ({ licence: paid(), package: { state: "waiting_for_version", version: "1.2.0" } }), "Premium for Zevs 1.2.0 is not ready yet", ["Check now"]],
  ["failed", () => ({ licence: paid(), package: { state: "failed", error: "disk_full", numbers: { n: 260, m: 90 } } }), "Premium could not be installed", ["Try again", "Get help"], /needs 260 MB, and 90 MB are free/],
  ["damaged download", () => ({ licence: paid(), package: { state: "failed", error: "checksum" } }), "Premium could not be installed", ["Try again", "Get help"], /damaged on the way/],
  ["damaged package", () => ({ licence: paid(), package: { state: "rolled_back", to: "free", repairing: true } }), "The new version did not start", ["Try again", "Get help"], /were damaged on this computer/],
  ["licence service silent", () => ({ agent: "silent" }), "The licence service does not answer", []],
];

for (const [size, viewport] of [["large", { width: 1440, height: 900 }], ["small", { width: 390, height: 740 }]] as const) {
  test.describe(`${size} screen`, () => {
    test.use({ viewport });
    test("every state has its box and its buttons", async ({ page }) => {
      test.setTimeout(180_000);
      const errors: string[] = [];
      page.on("pageerror", (e) => errors.push(e.message));
      const shop = await standIn(page);
      for (const [name, patch, heading, names, text] of STATES) {
        shop.status = merged(PREMIUM_OFF, patch());
        await page.goto("/premium");
        await expect(title(page), name).toContainText(heading);
        await expect(buttons(page), name).toHaveText(names);
        if (text) await expect(box(page), name).toContainText(text);
        if (names.length) await buttons(page).last().scrollIntoViewIfNeeded();
        await noSideScroll(page);
      }
      // the four functions stay below the box
      await expect(page.getByTestId("premium-page").getByRole("heading", { level: 3 })).toHaveCount(5);
      expect(errors).toEqual([]);
    });
  });
}

test("the whole way: Get Premium, connect, pay, download, restart, Premium is on", async ({ page }) => {
  const shop = await standIn(page);
  shop.on.connect = () => shop.set({ connection: { state: "waiting", url: "https://zevs.app/connect/abc" } });
  shop.on["connect/finish"] = () => shop.set({ connection: CONNECTED });
  shop.on.restart = () => shop.set({ package: { state: "starting" } });
  shop.set({ running: [{ id: "d1", name: "BTC Trend", real_money: true }] });

  await page.goto("/premium");
  await expect(title(page)).toHaveText("Get Premium");
  await expect.poll(() => sent(shop, "check").length).toBe(1);

  // the tab is opened by the click itself and gets the address of the link
  const opening = page.context().waitForEvent("page");
  await box(page).getByRole("button", { name: "Get Premium" }).click();
  const tab = await opening;
  await tab.waitForURL("https://zevs.app/connect/abc");
  expect(await tab.evaluate(() => window.opener)).toBeNull();
  await expect(title(page)).toHaveText("Continue in your browser");

  // the shop sends the browser back
  await tab.goto(`http://127.0.0.1:4173/premium/connect#code=${CODE}&state=abc`);
  await expect(tab.getByTestId("premium-connect")).toContainText("This computer is connected.");
  await tab.waitForURL("https://zevs.app/buy");
  expect(sent(shop, "connect/finish")).toEqual([{ code: CODE, state: "abc" }]);
  await expect(title(page)).toHaveText("Waiting for your payment");

  shop.set({ order: "confirming" });
  await box(page).getByRole("button", { name: "Check now" }).click();
  await expect(title(page)).toHaveText("We see your payment");

  shop.set({ order: "none", licence: paid(), package: { state: "downloading", version: "1.1.0.1", done: MB, total: 9 * MB } });
  await box(page).getByRole("button", { name: "Check now" }).click();
  await expect(title(page)).toHaveText("Downloading Premium");
  await expect(box(page).getByRole("progressbar")).toHaveAttribute("aria-valuenow", "11");
  shop.set({ package: { state: "ready", done: 0, total: 0 } });
  await expect(title(page)).toHaveText("Premium 1.1.0.1 is ready");

  await box(page).getByRole("button", { name: "Restart now" }).click();
  const question = page.getByRole("dialog");
  await expect(question).toContainText("Restart Zevs now?");
  await expect(question).toContainText("1 strategy is running: BTC Trend. It uses real money.");
  await question.getByRole("button", { name: "Later" }).click();
  expect(sent(shop, "restart")).toEqual([]);
  await box(page).getByRole("button", { name: "Restart now" }).click();
  await question.getByRole("button", { name: "Restart now" }).click();
  await expect(title(page)).toHaveText("Zevs restarts");
  expect(sent(shop, "restart")).toEqual([{ strategies_seen: true, seen_ids: ["d1"], state: "ready" }]);

  // back again: the page is loaded anew, since its files are the new version's
  await page.evaluate(() => ((window as unknown as { before: boolean }).before = true));
  shop.set({ package: { state: "active" } });
  await expect(title(page)).toHaveText("Premium is on");
  await expect.poll(() => page.evaluate(() => (window as unknown as { before?: boolean }).before ?? false)).toBe(false);
});

test("a typed code, a wrong one and the right one", async ({ page }) => {
  const shop = await standIn(page);
  shop.on["connect/finish"] = (body) => shop.set(body.code === "wrong" ? { connection: { error: "code_invalid" } } : { connection: { ...CONNECTED, error: "" } });
  await page.goto("/premium");
  await box(page).getByRole("button", { name: "I have a code" }).click();
  await expect(box(page)).toContainText("Never give this code to anybody.");
  await expect(box(page).locator(".btn.primary")).toHaveText(["Connect"]);
  await box(page).getByRole("textbox").fill("wrong");
  await box(page).getByRole("button", { name: "Connect", exact: true }).click();
  await expect(box(page)).toContainText("This code does not work.");
  await box(page).getByRole("textbox").fill(CODE);
  await box(page).getByRole("textbox").press("Enter");
  await expect(title(page)).toHaveText("Waiting for your payment");
  await expect(box(page).getByRole("textbox")).toHaveCount(0);
  expect(sent(shop, "connect/finish")).toEqual([{ code: "wrong", state: null }, { code: CODE, state: null }]);
});

test("a refund that is asked for, and Keep Premium", async ({ page }) => {
  const shop = await standIn(page, { connection: CONNECTED, licence: paid(), package: { state: "active", version: "1.1.0.1" } });
  await page.goto("/premium");
  await expect(title(page)).toHaveText("Premium is on");
  shop.set({ licence: { state: "ended", reason: "refund_requested" } });
  await page.reload();
  await expect(title(page)).toHaveText("Premium is stopped");
  await expect(page.locator("body")).not.toContainText(/by itself|Premium needs the internet/);
  shop.on.check = () => shop.set({ licence: { ...paid(), reason: "" } });
  await box(page).getByRole("button", { name: "Check now" }).click();
  await expect(title(page)).toHaveText("Premium is on");
  delete shop.on.check; // the page asks on opening: from here it changes nothing
  const account = page.context().waitForEvent("page");
  shop.set({ licence: { state: "ended", reason: "refund_requested" } });
  await page.reload();
  await box(page).getByRole("button", { name: "Open my account" }).click();
  await (await account).waitForURL("https://zevs.app/account");
});

test("disconnect, remove and what is refused", async ({ page }) => {
  const shop = await standIn(page, { connection: CONNECTED, licence: paid(), package: { state: "active", version: "1.1.0.1" }, running: [{ id: "d1", name: "Trend", real_money: false, trained_model: true }] });
  await page.goto("/premium");
  const question = page.getByRole("dialog");
  await box(page).getByRole("button", { name: "Disconnect this computer" }).click();
  await expect(question).toContainText("Five moves in 30 days are possible.");
  await question.getByRole("button", { name: "Cancel" }).click();
  expect(sent(shop, "disconnect")).toEqual([]);

  await box(page).getByRole("button", { name: "Remove Premium" }).click();
  await expect(question).toContainText("Zevs goes back to the free version.");
  await expect(question).toContainText("Trend uses a model you trained.");
  await expect(question).toContainText("1 strategy is running: Trend.");
  shop.refuse.remove = { status: 409, body: { error: "busy", message: "A deployment is being started or stopped. Try again." } };
  await question.getByRole("button", { name: "Remove Premium" }).click();
  await expect(page.getByTestId("premium-refused")).toHaveText("A deployment is being started or stopped. Try again.");
  expect(sent(shop, "remove")).toEqual([{ strategies_seen: true, seen_ids: ["d1"] }]);

  await box(page).getByRole("button", { name: "Disconnect this computer" }).click();
  shop.on.disconnect = () => shop.set({ connection: { state: "none" }, licence: { state: "moved", reason: "disconnected" } });
  await question.getByRole("button", { name: "Disconnect this computer" }).click();
  await expect(title(page)).toHaveText("This computer is disconnected");
});

test("Get Premium that is refused closes its tab, Later puts the box away, try again and the clock", async ({ page }) => {
  const shop = await standIn(page);
  shop.refuse.connect = { status: 503, body: { error: "agent_busy", message: "x" } };
  await page.goto("/premium");
  const opening = page.context().waitForEvent("page");
  await box(page).getByRole("button", { name: "Get Premium" }).click();
  const tab = await opening;
  await expect.poll(() => tab.isClosed()).toBe(true);
  await expect(page.getByTestId("premium-refused")).toContainText("Nothing was changed.");

  shop.status = merged(PREMIUM_OFF, { licence: paid(), package: { state: "ready", version: "1.1.0.1" } });
  await page.reload();
  await box(page).getByRole("button", { name: "Later" }).click();
  await expect(box(page)).toHaveCount(0);

  shop.status = merged(PREMIUM_OFF, { licence: paid(), package: { state: "failed", error: "signature" } });
  await page.reload();
  await box(page).getByRole("button", { name: "Try again" }).click();
  await expect.poll(() => sent(shop, "restart")).toEqual([{ strategies_seen: false, state: "failed" }]);

  shop.status = merged(PREMIUM_OFF, { clock_off_seconds: 3 * DAY, licence: { state: "paused" } });
  await page.reload();
  await expect(page.getByTestId("premium-clock")).toContainText("wrong by 3 days");
  await expect(box(page)).not.toContainText("Connect to the internet");
});

test("the yellow line is on the other pages too, and not while a refund is asked", async ({ page }) => {
  const shop = await standIn(page, { connection: CONNECTED, licence: { ...paid(), valid_until: now() + 2 * DAY } });
  const line = page.getByTestId("premium-line");
  await page.goto("/strategies");
  const kept = () => page.evaluate(() => localStorage.getItem("zevs.premium.line"));
  await expect.poll(kept).toContain("valid_until");
  // never under the pointer: known from the page before
  await page.goto("/backtest");
  await expect(line).toContainText("Premium needs the internet until");
  shop.set({ licence: { state: "ended", reason: "refund_requested" } });
  await page.goto("/strategies");
  await expect.poll(kept).toContain("ended");
  await expect(line).toBeHidden();
  await page.goto("/backtest");
  await expect(line).toHaveCount(0);
});

test("a page with nothing going on does not hammer the API", async ({ page }) => {
  const shop = await standIn(page, { connection: CONNECTED, licence: paid(), package: { state: "active", version: "1.1.0.1" } });
  await page.goto("/premium");
  await expect(title(page)).toHaveText("Premium is on");
  // past the quick asking that follows the check of the opening
  await page.waitForTimeout(18_000);
  const before = shop.asked();
  await page.waitForTimeout(8_000);
  expect(shop.asked()).toBe(before);
});

// ------------------------------------------------------------------ the first review of the page

const RUNNING = () => ({ connection: CONNECTED, licence: paid(), package: { state: "active", version: "1.1.0.1" } });
const OLD = { id: "d1", name: "Old", real_money: false };
const REAL = { id: "d2", name: "Real money one", real_money: true };

test("Remove Premium: the page says it is removed and never offers it as a new version", async ({ page }) => {
  const shop = await standIn(page, RUNNING());
  let serving = "0123456789abcdef";
  await page.context().route("**/api/health", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "ok", premium: { package: serving, up_seconds: 5 } }) }),
  );
  const web = await webServer(page);
  shop.on.remove = () => shop.set({ package: { state: "ready", removed: true } });
  shop.on.restart = () => shop.set({ package: { state: "starting", removed: false } });
  await page.goto("/premium");
  await box(page).getByRole("button", { name: "Remove Premium" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Remove Premium" }).click();
  await expect(title(page)).toHaveText("Removing Premium");
  await expect(box(page)).toContainText("Zevs goes back to the free version. This takes about 20 seconds.");
  await expect(buttons(page)).toHaveCount(0);
  await page.evaluate(() => ((window as unknown as { before: boolean }).before = true));
  serving = "free";
  // the web server follows 2 seconds after the API: no reload before it has
  await page.waitForTimeout(2_000);
  expect(await page.evaluate(() => (window as unknown as { before?: boolean }).before ?? false)).toBe(true);
  web.serving = "free";
  await expect.poll(() => page.evaluate(() => (window as unknown as { before?: boolean }).before ?? false), { timeout: 15_000 }).toBe(false);
  await expect(title(page)).toHaveText("Premium is removed");
  await expect(box(page)).toContainText("Zevs runs as the free version. Your licence stays.");
  await expect(buttons(page)).toHaveText(["Turn Premium on again"]);
  await box(page).getByRole("button", { name: "Turn Premium on again" }).click();
  await expect.poll(() => sent(shop, "restart")).toEqual([{ strategies_seen: false, state: "ready" }]);
});

test("a remove that is refused for a running strategy asks about the remove again", async ({ page }) => {
  const shop = await standIn(page, RUNNING());
  await page.goto("/premium");
  await box(page).getByRole("button", { name: "Remove Premium" }).click();
  // it starts between the question and the answer of the API
  shop.refuse.remove = { status: 409, body: { error: "strategies_running", message: "x" } };
  await page.getByRole("dialog").getByRole("button", { name: "Remove Premium" }).click();
  await expect(page.getByRole("dialog")).toContainText("Remove Premium?");
  delete shop.refuse.remove;
  await page.getByRole("dialog").getByRole("button", { name: "Remove Premium" }).click();
  await expect.poll(() => sent(shop, "remove").length).toBe(2);
  expect(sent(shop, "restart")).toEqual([]);
});

test("no question leaves out a strategy that has just started, also not one that starts while it is open", async ({ page }) => {
  const shop = await standIn(page, { licence: paid(), package: { state: "ready", version: "1.1.0.1" }, running: [OLD] });
  await page.goto("/premium");
  await expect(title(page)).toHaveText("Premium 1.1.0.1 is ready");
  // past the quick asking: the page now asks once a minute
  await page.waitForTimeout(17_000);
  shop.set({ running: [OLD, REAL] });
  const question = page.getByRole("dialog");
  await box(page).getByRole("button", { name: "Restart now" }).click();
  await expect(question).toContainText("2 strategies are running: Old, Real money one. One of them uses real money.");
  // one more starts while the question is open: nothing is posted, the question shows it
  shop.set({ running: [OLD, REAL, { id: "d3", name: "Third", real_money: true }] });
  await question.getByRole("button", { name: "Restart now" }).click();
  await expect(question).toContainText("3 strategies are running: Old, Real money one, Third. 2 of them use real money.");
  expect(sent(shop, "restart")).toEqual([]);
  await question.getByRole("button", { name: "Restart now" }).click();
  await expect.poll(() => sent(shop, "restart")).toEqual([{ strategies_seen: true, seen_ids: ["d1", "d2", "d3"], state: "ready" }]);
});

test("the state the question was asked in is the one that is posted", async ({ page }) => {
  const shop = await standIn(page, { licence: paid(), package: { state: "ready", version: "1.1.0.1" }, running: [OLD] });
  await page.goto("/premium");
  await box(page).getByRole("button", { name: "Restart now" }).click();
  await expect(page.getByRole("dialog")).toBeVisible();
  shop.set({ package: { state: "rolled_back", to: "free" } });
  await page.getByRole("dialog").getByRole("button", { name: "Restart now" }).click();
  await expect.poll(() => sent(shop, "restart")).toEqual([{ strategies_seen: true, seen_ids: ["d1"], state: "ready" }]);
});

test("when the status cannot be had before a question, nothing is asked and nothing is posted", async ({ page }) => {
  const shop = await standIn(page, RUNNING());
  await page.goto("/premium");
  await expect(title(page)).toHaveText("Premium is on");
  await page.context().route("**/api/premium/status", (route) => route.fulfill({ status: 502, body: "bad gateway" }));
  await box(page).getByRole("button", { name: "Remove Premium" }).click();
  await expect(page.getByTestId("premium-refused")).toContainText("Zevs does not answer. Wait a minute.");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(sent(shop, "remove")).toEqual([]);
});

test("a page that Zevs does not answer says so", async ({ page }) => {
  await standIn(page);
  await page.context().route("**/api/premium/**", (route) => route.abort());
  await page.goto("/premium");
  await expect(page.getByTestId("premium-silent")).toContainText("Zevs does not answer. Wait a minute. If this stays, restart Zevs with Start Zevs.");
});

test("another tab: Premium turned on there loads this page again", async ({ page }) => {
  const shop = await standIn(page, { licence: paid(), package: { state: "ready", version: "1.1.0.1" } });
  await page.goto("/premium");
  await expect(title(page)).toHaveText("Premium 1.1.0.1 is ready");
  await page.evaluate(() => ((window as unknown as { before: boolean }).before = true));
  shop.set({ package: { state: "active" } });
  await box(page).getByRole("button", { name: "Later" }).waitFor();
  await page.context().route("**/api/premium/check", (route) => route.fulfill({ status: 200, contentType: "application/json", body: "{}" }));
  await expect(title(page)).toHaveText("Premium is on", { timeout: 70_000 });
  await expect.poll(() => page.evaluate(() => (window as unknown as { before?: boolean }).before ?? false)).toBe(false);
});

test("a used code is gone, an old error is not kept beside a new box", async ({ page }) => {
  const shop = await standIn(page, { connection: { state: "waiting", url: "https://zevs.app/connect/abc" } });
  shop.on["connect/finish"] = () => shop.set({ connection: CONNECTED });
  await page.goto("/premium");
  await box(page).getByRole("button", { name: "I have a code" }).click();
  await box(page).getByRole("textbox").fill(CODE);
  await box(page).getByRole("textbox").press("Enter");
  await expect(title(page)).toHaveText("Waiting for your payment");
  shop.set({ connection: { state: "none" } });
  shop.refuse.check = { status: 502, body: {} };
  await expect(title(page)).toHaveText("Get Premium", { timeout: 30_000 });
  await expect(box(page).getByRole("textbox")).toHaveCount(0);
  await box(page).getByRole("button", { name: "I have a code" }).click();
  await expect(box(page).getByRole("textbox")).toHaveValue("");

  shop.status = merged(PREMIUM_OFF, RUNNING());
  shop.refuse.disconnect = { status: 502, body: {} };
  await page.reload();
  await box(page).getByRole("button", { name: "Disconnect this computer" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Disconnect this computer" }).click();
  await expect(page.getByTestId("premium-refused")).toContainText("Zevs does not answer.");
  shop.set({ licence: { state: "ended", reason: "refunded" } });
  await expect(title(page)).toHaveText("Your licence has ended", { timeout: 30_000 });
  await expect(page.getByTestId("premium-refused")).toHaveCount(0);
});

test("the new tab says what it waits for, and a blocked tab is not called opened", async ({ page }) => {
  const shop = await standIn(page);
  let release = () => {};
  const held = new Promise<void>((done) => (release = done));
  await page.context().route("**/api/premium/connect", async (route) => {
    await held;
    shop.set({ connection: { state: "waiting", url: "https://zevs.app/connect/abc" } });
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ url: "https://zevs.app/connect/abc" }) });
  });
  await page.goto("/premium");
  const opening = page.context().waitForEvent("page");
  await box(page).getByRole("button", { name: "Get Premium" }).click();
  const tab = await opening;
  await expect(tab.locator("body")).toContainText("Zevs prepares the link ...");
  release();
  await tab.waitForURL("https://zevs.app/connect/abc");
  await tab.close();

  shop.status = merged(PREMIUM_OFF, {});
  await page.addInitScript(() => (window.open = () => null));
  await page.reload();
  await box(page).getByRole("button", { name: "Get Premium" }).click();
  await expect(box(page)).toContainText("Press Open the page again.");
  await expect(box(page)).not.toContainText("We opened zevs.app");
});

test.describe("a narrow screen", () => {
  test.use({ viewport: { width: 390, height: 740 } });
  test("a long title stays inside the box", async ({ page }) => {
    await standIn(page, { licence: { state: "moved", reason: "disconnected" } });
    await page.goto("/premium");
    await expect(title(page)).toHaveText("This computer is disconnected");
    // the letters themselves keep the distance to the edge that the text of the box has
    const room = await title(page).evaluate((h) => {
      const letters = document.createRange();
      letters.selectNodeContents(h);
      return h.closest(".panel")!.getBoundingClientRect().right - letters.getBoundingClientRect().right;
    });
    expect(room).toBeGreaterThanOrEqual(8);
  });
});

// ------------------------------------------------------------------ the second review of the page

const before = (page: Page) => page.evaluate(() => (window as unknown as { before?: boolean }).before ?? false).catch(() => false);
const mark = (page: Page) => page.evaluate(() => ((window as unknown as { before: boolean }).before = true));

test("Remove Premium: a web server that never follows ends in Load this page again, not in a circle", async ({ page }) => {
  const shop = await standIn(page, RUNNING());
  await webServer(page);
  await page.context().route("**/api/health", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "ok", premium: { package: "free", up_seconds: 5 } }) }),
  );
  shop.on.remove = () => shop.set({ package: { state: "ready", removed: true } });
  await page.clock.install();
  await page.goto("/premium");
  await box(page).getByRole("button", { name: "Remove Premium" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Remove Premium" }).click();
  await expect(title(page)).toHaveText("Removing Premium");
  await mark(page);
  for (let second = 0; second < 110; second += 10) await page.clock.runFor(10_000);
  await expect(title(page)).toHaveText("Removing Premium");
  for (let second = 0; second < 30; second += 5) await page.clock.runFor(5_000);
  await expect(title(page)).toHaveText("Load this page again");
  await expect(buttons(page)).toHaveText(["Load this page again"]);
  expect(await before(page)).toBe(true);
  await buttons(page).click();
  await expect.poll(() => before(page)).toBe(false);
  await expect(title(page)).toHaveText("Premium is removed");
});

test("another tab removed Premium: this one waits for the free version and loads itself again", async ({ page }) => {
  const shop = await standIn(page, RUNNING());
  const web = await webServer(page);
  let serving = "0123456789abcdef";
  await page.context().route("**/api/health", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "ok", premium: { package: serving, up_seconds: 5 } }) }),
  );
  await page.goto("/premium");
  await expect(title(page)).toHaveText("Premium is on");
  await mark(page);
  shop.set({ package: { state: "ready", removed: true } });
  await expect(title(page)).toHaveText("Removing Premium");
  serving = "free";
  web.serving = "free";
  await expect.poll(() => before(page), { timeout: 15_000 }).toBe(false);
  await expect(title(page)).toHaveText("Premium is removed");
});

test("a button pressed after another tab turned Premium on loads the page instead of asking", async ({ page }) => {
  const shop = await standIn(page, { licence: paid(), package: { state: "ready", version: "1.1.0.1" }, running: [OLD] });
  await page.goto("/premium");
  await expect(title(page)).toHaveText("Premium 1.1.0.1 is ready");
  // past the quick asking: the page now asks once a minute
  await page.waitForTimeout(17_000);
  await mark(page);
  shop.set({ package: { state: "active" } });
  await box(page).getByRole("button", { name: "Restart now" }).click();
  await expect.poll(() => before(page)).toBe(false);
  await expect(title(page)).toHaveText("Premium is on");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(sent(shop, "restart")).toEqual([]);
});

test("something changed in the meantime: the new box and the words stay", async ({ page }) => {
  const shop = await standIn(page, { licence: paid(), package: { state: "failed", error: "signature" } });
  await page.goto("/premium");
  await expect(title(page)).toHaveText("Premium could not be installed");
  shop.refuse.restart = { status: 409, body: { error: "state_changed", message: "x" } };
  await page.context().route("**/api/premium/restart", (route) => {
    shop.set({ package: { state: "ready", version: "1.1.0.1", error: "" } });
    return route.fallback();
  });
  await box(page).getByRole("button", { name: "Try again" }).click();
  await expect(title(page)).toHaveText("Premium 1.1.0.1 is ready");
  await page.waitForTimeout(5_000);
  await expect(page.getByTestId("premium-refused")).toContainText("Something changed in the meantime");
});

test("the last strategy stops while the question is open: the question says so", async ({ page }) => {
  const shop = await standIn(page, { licence: paid(), package: { state: "ready", version: "1.1.0.1" }, running: [OLD] });
  await page.goto("/premium");
  await box(page).getByRole("button", { name: "Restart now" }).click();
  const question = page.getByRole("dialog");
  await expect(question).toContainText("1 strategy is running: Old.");
  shop.set({ running: [] });
  await question.getByRole("button", { name: "Restart now" }).click();
  await expect(question).toContainText("No strategy is running now.");
  expect(sent(shop, "restart")).toEqual([]);
});

test.describe("390 wide", () => {
  test.use({ viewport: { width: 390, height: 740 } });
  test("the words of the titles are not broken", async ({ page }) => {
    const shop = await standIn(page);
    for (const [patch, heading] of [
      [{ licence: { state: "moved", reason: "disconnected" } }, "This computer is disconnected"],
      [{ licence: paid(), package: { state: "downloading", done: MB, total: 9 * MB } }, "Downloading Premium"],
    ] as const) {
      shop.status = merged(PREMIUM_OFF, patch);
      await page.goto("/premium");
      await expect(title(page)).toHaveText(heading);
      const broken = await title(page).evaluate((h) => {
        const text = h.firstChild as Text;
        return [...(text.textContent ?? "").matchAll(/\S+/g)].filter((word) => {
          const range = document.createRange();
          range.setStart(text, word.index);
          range.setEnd(text, word.index + word[0].length);
          return range.getClientRects().length > 1;
        }).map((word) => word[0]);
      });
      expect(broken).toEqual([]);
    }
  });
});

for (const [name, pack, heading] of [
  ["on", { state: "active", version: "1.1.0.1" }, "Premium is on"],
  ["a new version ready", { state: "ready", version: "1.1.0.2", previous: "1.1.0.1" }, "A new Premium version is ready: 1.1.0.2"],
  ["a new version downloading", { state: "downloading", done: MB, total: 9 * MB, previous: "1.1.0.1" }, "Downloading Premium"],
  ["gone back to the version before", { state: "rolled_back", to: "previous", previous: "1.1.0.1" }, "The new version did not start"],
] as const) {
  test(`another tab removed Premium while this one showed: ${name}`, async ({ page }) => {
    const shop = await standIn(page, { connection: CONNECTED, licence: paid(), package: pack });
    const web = await webServer(page);
    let serving = "0123456789abcdef";
    await page.context().route("**/api/health", (route) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "ok", premium: { package: serving, up_seconds: 5 } }) }),
    );
    await page.goto("/premium");
    await expect(title(page)).toHaveText(heading);
    await mark(page);
    shop.set({ package: { state: "ready", removed: true } });
    await expect(title(page)).toHaveText("Removing Premium");
    await expect(page.getByRole("dialog")).toHaveCount(0);
    serving = "free";
    web.serving = "free";
    await expect.poll(() => before(page), { timeout: 15_000 }).toBe(false);
    await expect(title(page)).toHaveText("Premium is removed");
  });
}

test("Premium runs without any licence: it says paused, and Connect this computer and Check now work", async ({ page }) => {
  const shop = await standIn(page, { connection: CONNECTED, package: { state: "active", version: "1.1.0.1" } });
  shop.set({ connection: { url: "https://zevs.app/connect#x" } });
  await page.goto("/premium");
  await expect(title(page)).toHaveText("Premium is paused");
  await expect(box(page)).toContainText("There is no valid licence on this computer.");
  await expect(buttons(page)).toHaveText(["Connect this computer", "Check now"]);
  await expect.poll(() => sent(shop, "check").length).toBe(1); // the page asks when it is opened
  await box(page).getByRole("button", { name: "Check now" }).click();
  await expect.poll(() => sent(shop, "check").length).toBe(2);
  const tab = page.waitForEvent("popup");
  await box(page).getByRole("button", { name: "Connect this computer" }).click();
  await expect.poll(() => sent(shop, "connect").length).toBe(1);
  await (await tab).waitForURL("https://zevs.app/connect#x");
});

test("Premium runs without a licence and a payment is being confirmed: the payment is shown, not paused", async ({ page }) => {
  const shop = await standIn(page, { connection: CONNECTED, order: "confirming", package: { state: "active", version: "1.1.0.1" } });
  await page.goto("/premium");
  await expect(title(page)).toHaveText("We see your payment");
  await expect(buttons(page)).toHaveText(["Check now"]);
  shop.set({ order: "review" });
  await box(page).getByRole("button", { name: "Check now" }).click();
  await expect(title(page)).toHaveText("We are looking at your payment");
});
