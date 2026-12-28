// The notice about a new version (UPDATE-NOTICE.md, step 1) must never move, hide or take away Stop, Flatten or Kill.
// /api is mocked.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const NOTICE = { version: "9.9.9", important: true, summary: "A fault is fixed.", changes_url: "https://example.test/c", zip_url: "https://example.test/z", setup_url: null };
const ok = (route: Route, body: unknown) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });

const running = {
  id: ID, strategy_id: STRATEGY_ID, strategy_version: 1, strategy_name: "EMA", code_sha256: "a".repeat(64), environment: "demo",
  instrument_id: BTC, instruments: [BTC], instrument_count: 1, risk: { max_order_notional: 500, max_position_qty: 0.02 }, dry_run: false,
  flatten_only: false, sizing_leverage: 1, inputs: {}, label: "EMA v1", places_orders: true, state: "active", created_at: now,
  stopped_at: null, stop_reason: null, slot: "AAAAA", nautilus_strategy_id: "GraphStrategy-AAAAA", paused_restart: false,
  node_state: "loaded", node_error: null, deployment_state: "running", alerts: [],
  instances: [{ instrument_id: BTC, slot: "AAAAA", nautilus_strategy_id: "GraphStrategy-AAAAA", state: "loaded", error: null, kill: null, since: now }],
};

async function setup(page: Page, answer: unknown, afterMs: number): Promise<string[]> {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await mockApi(page);
  const settings = { ...baseSettings, mode: { ...baseSettings.mode, selected: "demo", running: "demo", running_paper: true } };
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname.replace(/^\/api/, "");
    if (path === "/update") {
      await new Promise((done) => setTimeout(done, afterMs));
      return ok(route, { enabled: true, checked_at: now, version: "1.1.0", notice: answer });
    }
    if (path === "/settings") return ok(route, settings);
    if (path === "/deployments") {
      return ok(route, {
        engine: "multi", current: running, active: [running], history: [],
        node: { available: true, age_seconds: 1, engine: "multi", mode: "DATA + ACCOUNT", environment: "demo", key_pairs: { demo: true }, supervisor: { state: "running", restarts: 0 }, deployment: { state: "loaded" } },
      });
    }
    return route.fallback();
  });
  return errors;
}

const stored = (page: Page, value: unknown) =>
  page.addInitScript((text) => window.localStorage.setItem("zevs.update.notice", text), JSON.stringify(value));

test("a notice that turns out to be gone keeps its place: the Kill button does not move", async ({ page }) => {
  await setup(page, null, 2500);
  await stored(page, NOTICE);
  const answered = page.waitForResponse("**/api/update");
  await page.goto("/deploy");
  const kill = page.getByTestId("kill-deployment");
  await expect(page.getByTestId("update-line")).toBeVisible();
  await expect(kill).toBeVisible();
  await page.waitForTimeout(500);
  const before = await kill.boundingBox();
  await answered;
  await expect(page.getByTestId("update-line")).toBeHidden();
  await page.waitForTimeout(200);
  expect(await kill.boundingBox()).toEqual(before);
});

test("blocked browser storage leaves the page and its Kill button", async ({ page }) => {
  const errors = await setup(page, NOTICE, 0);
  await page.addInitScript(() => {
    Object.defineProperty(window, "localStorage", {
      get() {
        throw new DOMException("blocked", "SecurityError");
      },
    });
  });
  await page.goto("/deploy");
  await expect(page.getByTestId("kill-deployment")).toBeVisible();
  await page.waitForTimeout(1000);
  await expect(page.getByTestId("kill-deployment")).toBeVisible();
  expect(errors).toEqual([]);
});

test("a stored notice with a wrong field is nothing, not a broken page", async ({ page }) => {
  const errors = await setup(page, null, 1500);
  await stored(page, { ...NOTICE, summary: { a: 1 } });
  await page.goto("/deploy");
  await expect(page.getByTestId("kill-deployment")).toBeVisible();
  await expect(page.getByTestId("update-line")).toHaveCount(0);
  expect(errors).toEqual([]);
});
