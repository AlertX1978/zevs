// Patch D74: the number in front of a page's title is the number the side menu shows for that page. Both are read from the page
// (nothing is typed twice here): for every link of the main menu, the number next to the link equals the number in the heading of
// the page it opens. /api and the /monitor/ws WebSocket are mocked.

import { expect, test } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

test("every page shows the number its menu entry shows, and the numbers run 01.. without a gap", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await mockApi(page);
  await page.routeWebSocket(/\/monitor\/ws$/, () => undefined);
  await page.goto("/strategies");
  const links = page.locator('nav[aria-label="Main"] a');
  await expect(links.first()).toBeVisible();
  const entries = await links.evaluateAll((els) => els.map((a) => ({ href: a.getAttribute("href") ?? "", number: (a.querySelector(".idx")?.textContent ?? "").trim(), label: (a.textContent ?? "").trim() })));
  expect(entries.length).toBeGreaterThanOrEqual(8);
  expect(entries.map((e) => e.number), "the menu counts 01, 02, 03 ... without a gap").toEqual(entries.map((_, i) => String(i + 1).padStart(2, "0")));
  for (const entry of entries) {
    await page.goto(entry.href);
    const kicker = page.locator(".page-head .kicker").first();
    await expect(kicker, `the heading of ${entry.href}`).toBeVisible();
    const text = ((await kicker.textContent()) ?? "").trim();
    expect(text, `${entry.href}: "${text}" must start with the menu number ${entry.number}`).toMatch(new RegExp(`^${entry.number} · \\S`));
    // and the menu of that page shows the same number for the entry
    const there = await page.locator(`nav[aria-label="Main"] a[href="${entry.href}"] .idx`).textContent();
    expect((there ?? "").trim()).toBe(entry.number);
  }
  expect(errors).toEqual([]);
});

test("the pages outside the menu show the number of the menu entry they belong to", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await mockApi(page);
  await page.routeWebSocket(/[/]monitor[/]ws$/, () => undefined);
  await page.goto("/strategies");
  const numberOf = async (href: string) => ((await page.locator(`nav[aria-label="Main"] a[href="${href}"] .idx`).textContent()) ?? "").trim();
  const parents: [string, string][] = [
    ["/compare?deployment=00000000-0000-4000-8000-000000000001", "/deploy"],
  ];
  for (const [url, parent] of parents) {
    const want = await numberOf(parent);
    await page.goto(url);
    const kicker = page.locator(".page-head .kicker").first();
    await expect(kicker, url).toBeVisible();
    const text = ((await kicker.textContent()) ?? "").trim();
    expect(text, `${url}: "${text}" must start with ${want}`).toMatch(new RegExp("^" + want + " · [^0-9]+$"));
  }
  expect(errors).toEqual([]);
});

test("the Premium page says what the Premium version adds and links to the site", async ({ page }) => {
  await mockApi(page);
  await page.routeWebSocket(/[/]monitor[/]ws$/, () => undefined);
  await page.goto("/premium");
  const body = page.getByTestId("premium-page");
  await expect(body).toContainText("The Premium version adds four functions that are not part of this free version.");
  await expect(body).not.toContainText("opens soon");
  for (const name of ["AutoPilot", "Assistant", "Kronos AI-LAB", "MCP"]) await expect(body.getByRole("heading", { name, exact: true })).toBeVisible();
  await expect(body.getByRole("link", { name: "https://zevs.app" })).toHaveAttribute("href", "https://zevs.app");
});

test("no page and no menu entry says coming soon", async ({ page }) => {
  await mockApi(page);
  await page.routeWebSocket(/[/]monitor[/]ws$/, () => undefined);
  await page.goto("/strategies");
  const links = page.locator('nav[aria-label="Main"] a');
  await expect(links.first()).toBeVisible();
  const hrefs = await links.evaluateAll((els) => els.map((a) => a.getAttribute("href") ?? ""));
  for (const href of hrefs) {
    await page.goto(href);
    await expect(page.locator(".page-head .kicker").first()).toBeVisible();
    await expect(page.locator("body"), href).not.toContainText(/coming soon/i);
  }
});
