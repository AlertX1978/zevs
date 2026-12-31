// The exchange keys card: one line says which accounts work, and saving keys runs the existing connection test
// right away. A check that fails removes and replaces nothing. /api is mocked: nothing reaches Bybit.

import { expect, test, type Page } from "@playwright/test";
import { baseSettings, mockApi } from "../mock-api.ts";

const REGIONAL = "Bybit does not know this key at api-testnet.bybit.com. If you opened your account on a regional Bybit site, Zevs cannot trade with it yet.";
const stored = { set: true, last4: "abcd", saved_at: "2026-01-01T00:00:00Z", source: "store", tested: null };

async function setup(page: Page, answer: { status: number; json: unknown }, calls: string[]) {
  await mockApi(page);
  let saved = false;
  await page.route("**/api/settings", (route) =>
    route.request().method() === "GET"
      ? route.fulfill({ json: { ...baseSettings, keys: { ...baseSettings.keys, testnet: saved ? stored : baseSettings.keys.testnet } } })
      : route.fallback(),
  );
  await page.route("**/api/settings/keys/**", (route) => {
    const method = route.request().method();
    const path = new URL(route.request().url()).pathname.replace("/api/settings/keys/", "");
    calls.push(`${method} ${path}`);
    if (method === "PUT") {
      saved = true;
      return route.fulfill({ json: { environment: "testnet", saved: true, key: stored, node_restarts: false } });
    }
    return route.fulfill(answer);
  });
  await page.goto("/settings");
}

async function save(page: Page) {
  const card = page.locator(".key-block.testnet");
  await card.getByRole("button", { name: "Set keys…" }).click();
  await expect(card.getByText("Works with accounts from bybit.com.")).toBeVisible();
  await expect(card.getByText("After saving, Zevs checks the keys with one read-only request to Bybit.")).toBeVisible();
  await card.getByLabel("API key").fill("INVENTEDKEY000000");
  await card.getByLabel("API secret").fill("INVENTEDSECRET000000000000");
  await card.locator('input[autocomplete="current-password"]').fill("invented-password");
  await card.getByRole("button", { name: /^Save .* keys$/ }).click();
  return card;
}

function failure(code: string, message: string) {
  return { status: 200, json: { environment: "testnet", checked_at: 1, ok: false, error: { code, message } } };
}

test("saved keys are checked at once and the answer is shown", async ({ page }) => {
  const calls: string[] = [];
  await setup(page, failure("invalid_api_key", REGIONAL), calls);
  const card = await save(page);
  await expect(card.getByText("Saved.")).toBeVisible();
  await expect(card.getByText("Test failed")).toBeVisible();
  await expect(card.getByText(REGIONAL)).toBeVisible();
  await expect(card.getByText("keys present")).toBeVisible();
  await expect(card.getByRole("button", { name: "Replace keys…" })).toBeEnabled();
  expect(calls).toEqual(["PUT testnet", "POST testnet/test"]);
});

test("a Bybit that cannot be reached does not blame the keys", async ({ page }) => {
  await setup(page, failure("connection_error", "could not reach https://api-testnet.bybit.com: ConnectError"), []);
  const card = await save(page);
  await expect(card.getByText("Not checked")).toBeVisible();
  await expect(card.getByText("This says nothing about your keys.")).toBeVisible();
  await expect(card.getByText("Test failed")).toHaveCount(0);
});

test("a check that is not allowed yet says that the keys are saved and not checked", async ({ page }) => {
  await setup(page, { status: 429, json: { detail: { error: "rate_limited", message: "wait a few seconds between connection tests" } } }, []);
  const card = await save(page);
  await expect(card.getByText("Saved.")).toBeVisible();
  await expect(card.getByText("The keys are saved and were not checked. Press Test connection.")).toBeVisible();
});
