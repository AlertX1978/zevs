// Patch D42: the Settings cards fold to their header. All open on a first visit; the header is a real button (click,
// Enter, Space; aria-expanded / aria-controls); a folded body stays mounted but is hidden and out of the Tab order; a typed
// value survives fold / unfold; the state is remembered in one localStorage key; "Collapse all" / "Expand all"; a
// `#settings-<name>` hash opens and scrolls to its card; badges stay in a folded header; a card with a load error shows a
// warning mark while folded; the Repair card has no toggle. /api is mocked.

import { expect, test, type Page } from "@playwright/test";
import { baseSettings, mockApi } from "../mock-api.ts";

const KEY = "settings.cards.open";
const json = (body: unknown, status = 200) => ({ status, contentType: "application/json", body: JSON.stringify(body) });
const toggle = (page: Page, name: string) => page.getByTestId(`settings-toggle-${name}`);
const body = (page: Page, name: string) => page.getByTestId(`settings-body-${name}`);
const NAMES = ["mode", "gate", "keys", "paper", "engine", "market", "forecast", "signin", "storage", "update"];

test.beforeEach(async ({ page }) => {
  await mockApi(page);
});

async function open(page: Page, path = "/settings") {
  await page.goto(path);
  await expect(toggle(page, "storage")).toBeVisible();
  await expect(toggle(page, "paper")).toBeVisible();
}

test("a first visit shows every card expanded with a toggle each", async ({ page }) => {
  await open(page);
  for (const n of NAMES) {
    await expect(toggle(page, n), n).toHaveAttribute("aria-expanded", "true");
    await expect(body(page, n), n).toBeVisible();
  }
  await expect(page.locator('[data-testid^="settings-toggle-"]')).toHaveCount(NAMES.length);
  expect(await page.evaluate((k) => window.localStorage.getItem(k), KEY)).toBeNull();
  // the toggle is a real button inside the heading and names its body
  const t = toggle(page, "paper");
  expect(await t.evaluate((el) => el.tagName)).toBe("BUTTON");
  const controls = await t.getAttribute("aria-controls");
  expect(await page.locator(`[id="${controls}"]`).getAttribute("data-testid")).toBe("settings-body-paper");
  await expect(page.getByRole("heading", { name: "Demo (paper) account" })).toBeVisible();
  await expect(page.getByTestId("settings-card-paper")).toHaveAttribute("id", "settings-paper");
});

test("a click on the toggle or on the empty header row folds and unfolds; the body stays mounted but hidden", async ({ page }) => {
  await open(page);
  await toggle(page, "paper").click();
  await expect(toggle(page, "paper")).toHaveAttribute("aria-expanded", "false");
  await expect(body(page, "paper")).toBeHidden();
  await expect(body(page, "paper")).toHaveCount(1); // still in the DOM
  await expect(body(page, "paper")).toHaveAttribute("hidden", "");
  await expect(toggle(page, "mode")).toHaveAttribute("aria-expanded", "true"); // the others are untouched
  await toggle(page, "paper").click();
  await expect(toggle(page, "paper")).toHaveAttribute("aria-expanded", "true");
  await expect(body(page, "paper")).toBeVisible();
  // the empty part of the header row (right of the title) toggles as well
  const head = page.getByTestId("settings-card-paper").locator(".panel-head");
  const box = (await head.boundingBox())!;
  await head.click({ position: { x: box.width / 2, y: box.height / 2 } });
  await expect(toggle(page, "paper")).toHaveAttribute("aria-expanded", "false");
});

test("Enter and Space on the focused toggle fold and unfold it", async ({ page }) => {
  await open(page);
  await toggle(page, "keys").focus();
  await page.keyboard.press("Enter");
  await expect(toggle(page, "keys")).toHaveAttribute("aria-expanded", "false");
  await page.keyboard.press("Space");
  await expect(toggle(page, "keys")).toHaveAttribute("aria-expanded", "true");
  await page.keyboard.press("Space");
  await expect(toggle(page, "keys")).toHaveAttribute("aria-expanded", "false");
});

test("a folded body is not reachable with Tab and is not in the accessibility tree", async ({ page }) => {
  await open(page);
  const input = page.getByTestId("settings-card-paper").getByRole("textbox").first();
  await expect(input).toBeVisible();
  await toggle(page, "paper").click();
  await expect(input).toBeHidden();
  await expect(page.getByTestId("settings-card-paper").getByRole("textbox")).toHaveCount(0); // role queries skip hidden content
  // Tab from the folded paper toggle goes to the next card's toggle, never into the folded body
  await toggle(page, "paper").focus();
  await page.keyboard.press("Tab");
  expect(await page.evaluate(() => document.activeElement?.getAttribute("data-testid"))).toBe("settings-toggle-engine");
  const focusable = await body(page, "paper").evaluate((el) => getComputedStyle(el).display);
  expect(focusable).toBe("none");
});

test("a value typed into a card survives fold and unfold", async ({ page }) => {
  await open(page);
  const input = page.getByTestId("settings-card-paper").getByRole("textbox").first();
  await input.fill("12345");
  await toggle(page, "paper").click();
  await expect(body(page, "paper")).toBeHidden();
  await toggle(page, "paper").click();
  await expect(input).toHaveValue("12345");
});

test("the state is remembered per card in one localStorage key and survives a reload", async ({ page }) => {
  await open(page);
  await toggle(page, "gate").click();
  await toggle(page, "engine").click();
  const stored = JSON.parse((await page.evaluate((k) => window.localStorage.getItem(k), KEY))!);
  expect(stored).toEqual({ gate: false, engine: false });
  await page.reload();
  await expect(toggle(page, "gate")).toHaveAttribute("aria-expanded", "false");
  await expect(toggle(page, "engine")).toHaveAttribute("aria-expanded", "false");
  await expect(body(page, "gate")).toBeHidden();
  await expect(toggle(page, "mode")).toHaveAttribute("aria-expanded", "true");
  await toggle(page, "gate").click();
  await page.reload();
  await expect(toggle(page, "gate")).toHaveAttribute("aria-expanded", "true");
  await expect(toggle(page, "engine")).toHaveAttribute("aria-expanded", "false");
});

test("a malformed stored value is ignored: every card is open and nothing throws", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.addInitScript((k) => window.localStorage.setItem(k, "{not json"), KEY);
  await open(page);
  for (const n of NAMES) await expect(toggle(page, n)).toHaveAttribute("aria-expanded", "true");
  await toggle(page, "mode").click(); // and it still saves
  await expect(toggle(page, "mode")).toHaveAttribute("aria-expanded", "false");
  expect(errors).toEqual([]);
});

test("Collapse all and Expand all", async ({ page }) => {
  await open(page);
  await page.getByTestId("settings-collapse-all").click();
  for (const n of NAMES) await expect(toggle(page, n), n).toHaveAttribute("aria-expanded", "false");
  for (const n of NAMES) await expect(body(page, n), n).toBeHidden();
  await page.reload();
  await expect(toggle(page, "storage")).toHaveAttribute("aria-expanded", "false");
  await toggle(page, "paper").click();
  await expect(toggle(page, "paper")).toHaveAttribute("aria-expanded", "true");
  await page.getByTestId("settings-expand-all").click();
  for (const n of NAMES) await expect(toggle(page, n), n).toHaveAttribute("aria-expanded", "true");
  for (const n of NAMES) await expect(body(page, n), n).toBeVisible();
});

test("the badge of a folded card stays visible", async ({ page }) => {
  await open(page);
  await toggle(page, "forecast").click();
  await expect(body(page, "forecast")).toBeHidden();
  await expect(page.getByTestId("forecast-badge")).toBeVisible();
});

test("a folded card whose own load failed shows a warning mark; a healthy one does not", async ({ page }) => {
  await page.route("**/api/settings/forecast", (route) => route.fulfill(json({ error: "internal_error", message: "boom" }, 500)));
  await open(page);
  await expect(page.getByTestId("forecast-load-error")).toBeVisible();
  await expect(page.getByTestId("settings-attn-forecast")).toHaveCount(0); // expanded: the error itself is on screen
  await toggle(page, "forecast").click();
  await expect(page.getByTestId("settings-attn-forecast")).toBeVisible();
  await expect(page.getByTestId("settings-attn-forecast")).toHaveAccessibleName("Needs attention");
  await toggle(page, "paper").click();
  await expect(page.getByTestId("settings-attn-paper")).toHaveCount(0);
  await toggle(page, "forecast").click();
  await expect(page.getByTestId("settings-attn-forecast")).toHaveCount(0);
});

test("a hash that names a card expands it (even when stored closed) and scrolls it into view", async ({ page }) => {
  await page.addInitScript((k) => window.localStorage.setItem(k, JSON.stringify({ storage: false, engine: false })), KEY);
  await page.setViewportSize({ width: 1280, height: 600 });
  await open(page, "/settings#settings-storage");
  await expect(toggle(page, "storage")).toHaveAttribute("aria-expanded", "true");
  await expect(toggle(page, "engine")).toHaveAttribute("aria-expanded", "false"); // only the named card
  await expect(page.getByTestId("settings-card-storage")).toBeInViewport();
  expect(await page.locator(".main").evaluate((el) => el.scrollTop)).toBeGreaterThan(0); // the page scrolls inside .main
});

test("an unknown hash changes nothing", async ({ page }) => {
  await page.addInitScript((k) => window.localStorage.setItem(k, JSON.stringify({ storage: false })), KEY);
  await open(page, "/settings#settings-nope");
  await expect(toggle(page, "storage")).toHaveAttribute("aria-expanded", "false");
});

test("the Repair card (settings unreadable) has no toggle and cannot be folded; the other cards still can", async ({ page }) => {
  await page.route("**/api/settings", (route) => route.fulfill(json({ error: "settings_unreadable", message: "bad json at line 3" }, 500)));
  await page.goto("/settings");
  const repair = page.locator("section.panel", { has: page.getByRole("heading", { name: "Settings unreadable" }) });
  await expect(repair).toBeVisible();
  await expect(repair.getByRole("button", { name: /Reset settings to Demo/ })).toBeVisible();
  await expect(repair.locator('[aria-expanded], [data-testid^="settings-toggle-"]')).toHaveCount(0);
  await page.getByTestId("settings-collapse-all").click();
  await expect(repair.getByRole("button", { name: /Reset settings to Demo/ })).toBeVisible();
  await expect(toggle(page, "storage")).toHaveAttribute("aria-expanded", "false");
});

test("when localStorage writes fail the toggles still work for this page and nothing throws", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.addInitScript(() => {
    Storage.prototype.setItem = () => {
      throw new DOMException("full", "QuotaExceededError");
    };
  });
  await open(page);
  await toggle(page, "paper").click();
  await expect(toggle(page, "paper")).toHaveAttribute("aria-expanded", "false");
  await toggle(page, "paper").click();
  await expect(toggle(page, "paper")).toHaveAttribute("aria-expanded", "true");
  await page.getByTestId("settings-collapse-all").click();
  for (const n of NAMES) await expect(toggle(page, n), n).toHaveAttribute("aria-expanded", "false");
  await page.getByTestId("settings-expand-all").click();
  for (const n of NAMES) await expect(toggle(page, n), n).toHaveAttribute("aria-expanded", "true");
  expect(errors).toEqual([]);
});

test("a hashchange after load opens and scrolls to a folded card", async ({ page }) => {
  await page.addInitScript((k) => window.localStorage.setItem(k, JSON.stringify({ storage: false })), KEY);
  await open(page);
  await expect(toggle(page, "storage")).toHaveAttribute("aria-expanded", "false");
  await page.evaluate(() => {
    window.location.hash = "#settings-storage";
  });
  await expect(toggle(page, "storage")).toHaveAttribute("aria-expanded", "true");
});

test("a folded Mode card shows the warning mark when the node is not publishing its status", async ({ page }) => {
  const settings = { ...baseSettings, mode: { ...baseSettings.mode, node_available: false } };
  await page.route("**/api/settings", (route) => route.fulfill(json(settings)));
  await open(page);
  await expect(page.getByTestId("settings-attn-mode")).toHaveCount(0);
  await toggle(page, "mode").click();
  await expect(page.getByTestId("settings-attn-mode")).toBeVisible();
  await toggle(page, "mode").click();
  await expect(page.getByTestId("settings-attn-mode")).toHaveCount(0);
});

test("a folded Market data card shows the warning mark when the recorder reports an error", async ({ page }) => {
  const series = (i: string) => ({ interval: i, bar_type: `X-${i}`, enabled: false, running: true, state: "off", bars_written: 0, buffered: 0, last_bar: null });
  const doc = {
    pending: false,
    intervals: ["5-SECOND"],
    live_interval: "1-SECOND",
    retention: { days: 7, default: 7, min: 1, max: 90, last_run: null, deleted_rows_total: 0 },
    instruments: [{ instrument_id: "BTCUSDT-LINEAR.BYBIT", source: "recorded", intervals: [], explicit: false, live: { bar_type: "X", state: "live", last_bar: null, stream_entries: 0, stored: false }, series: [series("5-SECOND")] }],
    node: { available: true, recording: true, second_candles_enabled: true, applied: true },
    recorder: { alive: true, dropped_by_reason: {}, last_error: "disk full" },
    restart: { active_deployment: null, password_required: false, note: "" },
    notes: [],
  };
  await page.route("**/api/settings/market-data", (route) => route.fulfill(json(doc)));
  await open(page);
  await expect(page.getByText("Recorder error: disk full")).toBeVisible();
  await expect(page.getByTestId("settings-attn-market")).toHaveCount(0);
  await toggle(page, "market").click();
  await expect(page.getByTestId("settings-attn-market")).toBeVisible();
  await toggle(page, "market").click();
  await expect(page.getByTestId("settings-attn-market")).toHaveCount(0);
});
