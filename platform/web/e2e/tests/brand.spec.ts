// Patch D67a: the visible name. The product is "Zevs Strategy Lab and Trader": the browser tab title, the
// two brand lines in the sidebar (they must fit at every width the sidebar can have), the sign-in page, and
// the logo (a lightning bolt, no longer the nautilus-shell spiral).

import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const RAIL_KEY = "zsl.panel.shell.rail";

async function railLines(page: Page) {
  return page.evaluate(() => {
    const rail = document.querySelector(".rail")!.getBoundingClientRect();
    const box = (sel: string) => {
      const el = document.querySelector(sel) as HTMLElement;
      const r = el.getBoundingClientRect();
      return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, scrollW: el.scrollWidth, clientW: el.clientWidth };
    };
    const railEl = document.querySelector(".rail") as HTMLElement;
    const firstNav = document.querySelector(".nav a")!.getBoundingClientRect();
    return {
      rail: { left: rail.left, right: rail.right, scrollW: railEl.scrollWidth, clientW: railEl.clientWidth },
      name: box(".rail .brand-name"),
      sub: box(".rail .brand-sub"),
      brand: box(".rail .brand"),
      navTop: firstNav.top,
    };
  });
}

test("the browser tab says Zevs Strategy Lab and Trader", async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(page).toHaveTitle("Zevs Strategy Lab and Trader");
});

test("the sidebar brand has the two new lines and the bolt logo, not the spiral", async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(page.locator(".rail .brand-name")).toHaveText("ZEVS");
  await expect(page.locator(".rail .brand-sub")).toHaveText("STRATEGY LAB AND TRADER");
  await expect(page.locator(".rail")).not.toContainText("NAUTILUS");
  const mark = page.locator(".rail .brand").getByTestId("brand-mark");
  await expect(mark).toHaveAttribute("data-mark", "bolt");
  await expect(mark).toHaveAttribute("aria-hidden", "true");
  await expect(mark).toHaveAttribute("viewBox", "0 0 40 40");
  expect(await mark.locator("circle").count()).toBe(0); // the spiral had a centre dot
  expect(await mark.locator("path").count()).toBe(2); // bolt + highlight; the spiral was one 121-point path
  const longest = await mark.locator("path").evaluateAll((ps) => Math.max(...ps.map((p) => (p.getAttribute("d") ?? "").length)));
  expect(longest).toBeLessThan(100);
  const box = (await mark.boundingBox())!;
  expect(Math.round(box.width)).toBe(30);
  expect(Math.round(box.height)).toBe(30);
});

test("the sign-in page shows the new name and the bolt", async ({ page }) => {
  await mockApi(page);
  await page.goto("/login");
  await expect(page.locator(".login-card .brand-name")).toHaveText("ZEVS");
  await expect(page.locator(".login-card .brand-sub")).toHaveText("STRATEGY LAB AND TRADER · BYBIT");
  await expect(page.locator(".login-card").getByTestId("brand-mark")).toHaveAttribute("data-mark", "bolt");
  await expect(page.locator("body")).not.toContainText(/nautilus/i);
});

for (const [panel, viewport] of [
  [180, { width: 1440, height: 900 }], // the narrowest the user can drag the sidebar to
  [212, { width: 1440, height: 900 }], // the default
  [212, { width: 1180, height: 800 }],
  [212, { width: 900, height: 700 }],
  [212, { width: 768, height: 900 }],
  [360, { width: 1440, height: 900 }], // the widest
] as const) {
  test(`both brand lines fit in the sidebar at ${panel}px (window ${viewport.width}px)`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await page.addInitScript(([k, v]) => localStorage.setItem(k, v), [RAIL_KEY, String(panel)]);
    await mockApi(page);
    await page.goto(`/builder?id=${STRATEGY_ID}`);
    await expect(page.locator(".rail .brand-sub")).toBeVisible();
    const m = await railLines(page);
    // nothing sticks out of the sidebar or is clipped inside its own box
    expect(m.rail.scrollW).toBeLessThanOrEqual(m.rail.clientW);
    for (const part of [m.name, m.sub, m.brand]) {
      expect(part.left).toBeGreaterThanOrEqual(m.rail.left);
      expect(part.right).toBeLessThanOrEqual(m.rail.right);
      expect(part.scrollW).toBeLessThanOrEqual(part.clientW);
    }
    // the menu starts below the brand: the wrapped second line does not run into it
    expect(m.navTop).toBeGreaterThanOrEqual(m.brand.bottom);
    // never more than two lines of the second line (9.5px font, 1.3 line height)
    expect(m.sub.bottom - m.sub.top).toBeLessThanOrEqual(2 * 9.5 * 1.3 + 1);
  });
}
