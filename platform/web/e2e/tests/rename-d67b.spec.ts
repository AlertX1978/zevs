// Patch D67b: the internal names changed. A browser that saved something under the old names must still find it
// (panel widths, the Builder draft), and the favicon and the sign-in logo are in place. /api is mocked.

import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

/** put values into a storage ONCE per tab (addInitScript runs on every navigation, the seed must not come back after a reload) */
async function seed(page: Page, kind: "local" | "session", values: Record<string, string>) {
  await page.addInitScript(
    ([k, v]) => {
      const flag = `__seeded_${k}`;
      if (sessionStorage.getItem(flag)) return;
      sessionStorage.setItem(flag, "1");
      const store = k === "local" ? localStorage : sessionStorage;
      for (const [key, value] of Object.entries(v)) store.setItem(key, value);
    },
    [kind, values] as const,
  );
}

test("a panel width saved under the old name is used, moved to the new name, and a reset does not bring the old one back", async ({ page }) => {
  await mockApi(page);
  await seed(page, "local", { "nsl.panel.builder.inspector": "420" });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  const inspector = page.getByRole("complementary", { name: "Inspector" });
  await expect(inspector).toBeVisible();
  await expect.poll(async () => Math.round((await inspector.boundingBox())!.width)).toBe(420);
  expect(await page.evaluate(() => localStorage.getItem("zsl.panel.builder.inspector"))).toBe("420");
  expect(await page.evaluate(() => localStorage.getItem("nsl.panel.builder.inspector"))).toBeNull();
  // double-click on the handle resets to the default width and leaves no key of either name
  await page.getByTestId("resize-builder.inspector").dblclick();
  await expect.poll(async () => Math.round((await inspector.boundingBox())!.width)).toBe(348);
  expect(await page.evaluate(() => Object.keys(localStorage).filter((k) => k.endsWith("panel.builder.inspector")))).toEqual([]);
  await page.reload();
  await expect.poll(async () => Math.round((await inspector.boundingBox())!.width)).toBe(348);
});

test("an unsaved Builder draft kept under the old name is restored and moved to the new name", async ({ page }) => {
  await mockApi(page);
  await seed(page, "session", {
    [`nautilus.draft.${STRATEGY_ID}`]: JSON.stringify({ graph: { schema_version: 1, name: "Draft from before D67b", nodes: [], edges: [] }, baseVersion: 1 }),
  });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(page.getByLabel("Strategy name")).toHaveValue("Draft from before D67b");
  await expect
    .poll(() => page.evaluate((id) => [sessionStorage.getItem(`zevs.draft.${id}`) !== null, sessionStorage.getItem(`nautilus.draft.${id}`)], STRATEGY_ID))
    .toEqual([true, null]);
});

test("the page offers a bolt favicon, and the file is the bolt", async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  const href = await page.locator('link[rel~="icon"]').first().getAttribute("href");
  expect(href).toMatch(/icon\.svg/);
  const res = await page.request.get(new URL(href!, page.url()).toString());
  expect(res.status()).toBe(200);
  expect(res.headers()["content-type"]).toContain("image/svg+xml");
  const svg = await res.text();
  expect(svg).toContain('d="M23.5 6 L10.5 22.5 H18.5 L15.5 34 L29.5 16.5 H21.5 Z"');
  expect(svg).toContain("#f7a823");
  await page.goto("/login");
  await expect(page.locator('link[rel~="icon"]').first()).toHaveAttribute("href", /icon\.svg/);
});

for (const width of [375, 320]) {
  test(`the sign-in logo keeps its 44 px size at a ${width} px window`, async ({ page }) => {
    await page.setViewportSize({ width, height: 700 });
    await mockApi(page);
    // no session: the page stays on the sign-in form (with a session it would move on to /strategies at once)
    await page.route("**/api/auth/session", (route) =>
      route.fulfill({ status: 401, contentType: "application/json", body: JSON.stringify({ error: "unauthorized", message: "sign in" }) }),
    );
    await page.goto("/login");
    const mark = page.locator(".login-card").getByTestId("brand-mark");
    await expect(mark).toBeVisible();
    const box = (await mark.boundingBox())!;
    expect(Math.round(box.width)).toBe(44);
    expect(Math.round(box.height)).toBe(44);
    expect(await page.locator(".login-card .row > svg").evaluate((el) => getComputedStyle(el).getPropertyValue("flex-shrink"))).toBe("0");
  });
}
