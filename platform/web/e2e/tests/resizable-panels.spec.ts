// Patch D12: flexible-width side panels. The Builder's inspector (right) and palette (left), the Backtest
// form and the app shell's navigation sidebar are resized by dragging the handle on their inner edge; the
// width is remembered per panel in localStorage (zsl.panel.<id>), double-click resets, arrows move by 16 px.

import { expect, test, type Locator, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const INSPECTOR_KEY = "zsl.panel.builder.inspector";

const inspector = (page: Page) => page.getByRole("complementary", { name: "Inspector" });
const handle = (page: Page, id: string) => page.getByTestId(`resize-${id}`);
const widthOf = async (l: Locator) => Math.round((await l.boundingBox())!.width);

async function dragBy(page: Page, h: Locator, dx: number) {
  const b = (await h.boundingBox())!;
  const x = b.x + b.width / 2;
  const y = b.y + b.height / 2;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x + dx / 2, y, { steps: 5 });
  await page.mouse.move(x + dx, y, { steps: 5 });
  await page.mouse.up();
}

test.beforeEach(async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(inspector(page)).toBeVisible();
});

test("dragging the inspector edge changes its width, within the limits", async ({ page }) => {
  const h = handle(page, "builder.inspector");
  await expect(h).toHaveAttribute("role", "separator");
  await expect(h).toHaveAttribute("aria-orientation", "vertical");
  await expect(h).toHaveAttribute("aria-valuenow", "348");
  await expect(h).toHaveAttribute("aria-valuemin", "200");
  expect(await widthOf(inspector(page))).toBe(348);

  await dragBy(page, h, -100); // the inspector is on the right: dragging left widens it
  await expect.poll(() => widthOf(inspector(page))).toBe(448);
  await expect(h).toHaveAttribute("aria-valuenow", "448");

  await dragBy(page, h, 900); // far right: stops at the minimum
  await expect.poll(() => widthOf(inspector(page))).toBe(200);

  // far left: stops where the canvas still has 320 px (grid 1228 - palette 216 - 320 = 692), below 60% (864)
  await dragBy(page, h, -1500);
  await expect.poll(() => widthOf(inspector(page))).toBe(692);
  expect(await widthOf(page.locator(".canvas-wrap"))).toBeGreaterThanOrEqual(320);
  await expect(h).toHaveAttribute("aria-valuenow", "692");
  await expect(h).toHaveAttribute("aria-valuetext", "692 px");
  await expect(h).toHaveAttribute("aria-valuemax", "692");

  // the widest navigation rail takes room from the grid: the canvas still keeps 320 px
  await dragBy(page, handle(page, "shell.rail"), 400);
  await expect.poll(() => widthOf(page.locator("aside.rail"))).toBe(360);
  await expect.poll(() => widthOf(page.locator(".canvas-wrap"))).toBeGreaterThanOrEqual(320);
  expect(await widthOf(inspector(page))).toBeLessThan(692);
});

test("the width survives a reload and is stored under one key per panel", async ({ page }) => {
  await dragBy(page, handle(page, "builder.inspector"), -80);
  await expect.poll(() => widthOf(inspector(page))).toBe(428);
  expect(await page.evaluate((k) => localStorage.getItem(k), INSPECTOR_KEY)).toBe("428");
  expect(await page.evaluate(() => localStorage.getItem("zsl.panel.builder.palette"))).toBeNull();

  await page.reload();
  await expect(inspector(page)).toBeVisible();
  await expect.poll(() => widthOf(inspector(page))).toBe(428);
  await expect(handle(page, "builder.inspector")).toHaveAttribute("aria-valuenow", "428");
});

test("double-clicking the edge resets to the default width", async ({ page }) => {
  const h = handle(page, "builder.inspector");
  await dragBy(page, h, -120);
  await expect.poll(() => widthOf(inspector(page))).toBe(468);
  await h.dblclick();
  await expect.poll(() => widthOf(inspector(page))).toBe(348);
  expect(await page.evaluate((k) => localStorage.getItem(k), INSPECTOR_KEY)).toBeNull();
});

test("keyboard: the handle is focusable and the arrows change the width by 16 px", async ({ page }) => {
  const h = handle(page, "builder.inspector");
  await h.focus();
  await page.keyboard.press("ArrowLeft"); // moves the handle left = widens the right-hand inspector
  await expect.poll(() => widthOf(inspector(page))).toBe(364);
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("ArrowRight");
  await expect.poll(() => widthOf(inspector(page))).toBe(332);
  await expect(h).toHaveAttribute("aria-valuenow", "332");
});

test("the palette resizes too, and the canvas keeps working", async ({ page }) => {
  const palette = page.getByRole("complementary", { name: "Node palette" });
  expect(await widthOf(palette)).toBe(216);
  await dragBy(page, handle(page, "builder.palette"), 60);
  await expect.poll(() => widthOf(palette)).toBe(276);

  const canvas = page.locator(".canvas-wrap");
  const before = await widthOf(canvas);
  await dragBy(page, handle(page, "builder.inspector"), -100);
  await expect.poll(() => widthOf(canvas)).toBe(before - 100);
  // the React Flow viewport follows its container and still takes nodes
  await page.locator(".pal-item", { hasText: "Constant" }).click();
  await expect(page.locator(".react-flow__node")).toHaveCount(1);
  const flow = (await page.locator(".react-flow").boundingBox())!;
  expect(Math.abs(flow.width - (await widthOf(canvas)))).toBeLessThanOrEqual(1);
});

test("the Backtest form panel and the navigation sidebar resize as well", async ({ page }) => {
  await page.goto("/backtest");
  const form = handle(page, "backtest.form");
  await expect(form).toBeVisible();
  const col = page.locator(".grid.sidebar > .rp").first();
  expect(await widthOf(col)).toBe(380);
  await dragBy(page, form, 70);
  await expect.poll(() => widthOf(col)).toBe(450);
  await page.reload();
  await expect.poll(() => widthOf(page.locator(".grid.sidebar > .rp").first())).toBe(450);

  const rail = page.locator("aside.rail");
  expect(await widthOf(rail)).toBe(212);
  await dragBy(page, handle(page, "shell.rail"), 40);
  await expect.poll(() => widthOf(rail)).toBe(252);
  await handle(page, "shell.rail").dblclick();
  await expect.poll(() => widthOf(rail)).toBe(212);
});

test("a shrinking window fits the panels and keeps the canvas at 320 px; growing restores the stored width", async ({ page }) => {
  await page.evaluate((k) => localStorage.setItem(k, "800"), INSPECTOR_KEY);
  await page.reload();
  await expect(inspector(page)).toBeVisible();
  // 1440 wide: grid 1228 - palette 216 - canvas 320 = 692 (the stored 800 is kept in storage)
  await expect.poll(() => widthOf(inspector(page))).toBe(692);
  await page.setViewportSize({ width: 1000, height: 800 });
  await expect.poll(async () => (await widthOf(page.locator(".canvas-wrap"))) >= 320).toBe(true);
  expect(await widthOf(inspector(page))).toBeLessThan(692);
  await page.setViewportSize({ width: 1440, height: 900 });
  await expect.poll(() => widthOf(inspector(page))).toBe(692);
  expect(await page.evaluate((k) => localStorage.getItem(k), INSPECTOR_KEY)).toBe("800");
});

test("a plain click on a handle writes nothing to storage", async ({ page }) => {
  const h = handle(page, "builder.inspector");
  await h.click();
  await h.click();
  expect(await page.evaluate(() => Object.keys(localStorage).filter((k) => k.startsWith("zsl.panel.")))).toEqual([]);
});

test("blocked localStorage: the page still renders and the panel still resizes in memory", async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(window, "localStorage", {
      get() {
        throw new DOMException("blocked", "SecurityError");
      },
    });
  });
  await page.reload();
  await expect(inspector(page)).toBeVisible();
  await dragBy(page, handle(page, "builder.inspector"), -60);
  await expect.poll(() => widthOf(inspector(page))).toBe(408);
});

test("a drag that loses pointer capture ends: later moves do not resize and the body is released", async ({ page }) => {
  const h = handle(page, "builder.inspector");
  const b = (await h.boundingBox())!;
  const x = b.x + b.width / 2;
  const y = b.y + b.height / 2;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x - 40, y, { steps: 4 });
  await h.evaluate((el) => el.releasePointerCapture(1));
  await page.mouse.move(x - 200, y + 100, { steps: 4 });
  await page.mouse.up();
  await expect.poll(() => widthOf(inspector(page))).toBe(388);
  await expect(page.locator("body")).not.toHaveClass(/rp-dragging/);
  const nb = (await h.boundingBox())!;
  await page.mouse.move(nb.x + nb.width / 2 - 5, nb.y + 200); // hovering over the handle, no button
  await page.mouse.move(nb.x + nb.width / 2 + 30, nb.y + 200);
  expect(await widthOf(inspector(page))).toBe(388);
});

test("leaving the page mid-drag releases the body (no stuck col-resize / user-select)", async ({ page }) => {
  const h = handle(page, "builder.palette");
  const b = (await h.boundingBox())!;
  await page.mouse.move(b.x + b.width / 2, b.y + 200);
  await page.mouse.down();
  await page.mouse.move(b.x + b.width / 2 + 30, b.y + 200, { steps: 4 });
  await expect(page.locator("body")).toHaveClass(/rp-dragging/);
  await page.evaluate(() => (document.querySelector('a[href^="/data"]') as HTMLElement).click());
  await page.waitForURL(/\/data/);
  await page.mouse.up();
  await expect(page.locator("body")).not.toHaveClass(/rp-dragging/);
  expect(await page.evaluate(() => getComputedStyle(document.body).userSelect)).not.toBe("none");
});

test("Backtest at 1180 px: the form stops where the results column keeps 520 px", async ({ page }) => {
  await page.setViewportSize({ width: 1180, height: 800 });
  await page.goto("/backtest");
  const form = handle(page, "backtest.form");
  await expect(form).toBeVisible();
  await dragBy(page, form, 600);
  const results = page.locator(".grid.sidebar > .col");
  await expect.poll(async () => (await widthOf(results)) >= 520).toBe(true);
  expect(await widthOf(page.locator(".grid.sidebar > .rp").first())).toBeGreaterThan(240);
});
