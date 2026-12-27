// Deleting a strategy. A refusal of the API keeps the dialog open and shows its message in an error toast; nothing is
// removed from the list. /api is mocked.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const json = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const strategy = {
  id: STRATEGY_ID,
  name: "e2e strategy",
  created_at: now,
  updated_at: now,
  current_version: 1,
  compile_ok: true,
  code_sha256: "a".repeat(64),
  graph_sha256: "b".repeat(64),
  instrument_id: "BTCUSDT-LINEAR.BYBIT",
  interval: "1-MINUTE",
  places_orders: false,
};

const REFUSED = {
  error: "strategy_deployed",
  message: "this strategy is deployed: stop the deployment first",
};

async function setup(page: Page, answer: { status: number; body?: unknown }) {
  await mockApi(page);
  const deletes: string[] = [];
  let listed = [strategy];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET" && path === "/strategies") return json(route, { strategies: listed });
    if (req.method() === "DELETE" && path === `/strategies/${STRATEGY_ID}`) {
      deletes.push(path);
      if (answer.status === 204) {
        listed = [];
        return route.fulfill({ status: 204 });
      }
      return json(route, answer.body, answer.status);
    }
    return route.fallback();
  });
  return deletes;
}

const open = async (page: Page) => {
  await page.goto("/strategies");
  await page.locator("tbody tr", { hasText: "e2e strategy" }).getByRole("button", { name: "Delete" }).click();
};

test("a 409 refusal shows the API's message, keeps the dialog open and the strategy listed", async ({ page }) => {
  const deletes = await setup(page, { status: 409, body: REFUSED });
  await open(page);
  await page.getByRole("dialog").getByRole("button", { name: "Delete", exact: true }).click();
  await expect.poll(() => deletes.length).toBe(1);
  const toast = page.getByRole("alert").filter({ hasText: "Delete failed" });
  await expect(toast).toContainText("this strategy is deployed");
  await expect(toast).toContainText("stop the deployment first");
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.getByRole("dialog").getByRole("button", { name: "Cancel" }).click();
  await expect(page.locator("tbody tr", { hasText: "e2e strategy" })).toBeVisible();
});

test("a strategy nothing holds is deleted", async ({ page }) => {
  const deletes = await setup(page, { status: 204 });
  await open(page);
  await page.getByRole("dialog").getByRole("button", { name: "Delete", exact: true }).click();
  await expect.poll(() => deletes.length).toBe(1);
  await expect(page.getByText('Deleted "e2e strategy"')).toBeVisible();
  await expect(page.locator("tbody tr", { hasText: "e2e strategy" })).toHaveCount(0);
});
