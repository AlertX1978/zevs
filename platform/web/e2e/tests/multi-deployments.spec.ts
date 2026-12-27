// Patch 3.0: several active deployments (DEPLOYMENT_ENGINE=multi). The Deploy page shows one card per
// deployment with its own stop / flatten / resume (each posts to the per-id endpoint and never to the old
// "stop everything" one), the wizard names the coins in use, and the Monitor lists the deployments with the
// same actions. /api is mocked; the asserted data is what the app sends.

import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";

function deployment(id: string, instrument: string, over: Record<string, unknown> = {}) {
  return {
    id, strategy_id: STRATEGY_ID, strategy_version: 1, strategy_name: "multi strategy", code_sha256: "a".repeat(64),
    environment: "mainnet", instrument_id: instrument, risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
    dry_run: false, flatten_only: false, sizing_leverage: 1, places_orders: true, state: "active", created_at: now, stopped_at: null, stop_reason: null,
    slot: id.slice(0, 5).toUpperCase(), nautilus_strategy_id: `GraphStrategy-${id.slice(0, 5).toUpperCase()}`,
    paused_restart: false, node_state: "loaded", node_error: null,
    ...over,
  };
}

interface Seen { stops: { path: string; body: Record<string, unknown> }[]; resumes: { path: string; body: Record<string, unknown> }[]; errors: string[] }

async function setup(page: Page, active: Record<string, unknown>[]): Promise<Seen> {
  const seen: Seen = { stops: [], resumes: [], errors: [] };
  page.on("pageerror", (e) => seen.errors.push(e.message));
  await mockApi(page);
  await page.route("**/api/deployments", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        engine: "multi", current: active[0] ?? null, active,
        node: { available: true, age_seconds: 1, engine: "multi", mode: "DATA + ACCOUNT", environment: "mainnet", key_pairs: { mainnet: true }, supervisor: { state: "running", restarts: 0 }, deployment: { state: "loaded" } },
        history: [], mainnet_confirm_phrase_required: true,
      }),
    });
  });
  await page.route("**/api/deployments/*/stop", (route) => {
    const url = new URL(route.request().url());
    seen.stops.push({ path: url.pathname, body: route.request().postDataJSON() as Record<string, unknown> });
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ stopped: true, stop_id: A, was_active: null, open_positions: { count: 0, ids: [], source: "test" } }) });
  });
  await page.route("**/api/deployments/*/resume", (route) => {
    const url = new URL(route.request().url());
    seen.resumes.push({ path: url.pathname, body: route.request().postDataJSON() as Record<string, unknown> });
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ written: true, deployment: deployment(B, ETH) }) });
  });
  await page.route("**/api/deployments/stop", (route) => {
    seen.errors.push("the old stop-everything endpoint was called");
    return route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ error: "deployment_id_required", message: "several" }) });
  });
  return seen;
}

test("the Deploy page shows one card per deployment and stops exactly the chosen one", async ({ page }) => {
  const seen = await setup(page, [deployment(B, ETH), deployment(A, BTC)]);
  await page.goto("/deploy");
  const cards = page.getByTestId("deployment-card");
  await expect(cards).toHaveCount(2);
  await expect(cards.nth(0)).toContainText(ETH);
  await expect(cards.nth(1)).toContainText(BTC);
  await expect(page.getByTestId("current-strategy-id").first()).toContainText("GraphStrategy-");
  await expect(page.getByTestId("coins-in-use")).toContainText(`${BTC}`);
  await expect(page.getByTestId("coins-in-use")).toContainText("one");

  await cards.nth(1).getByRole("button", { name: "Stop deployment…" }).click();
  await expect(page.getByText("this strategy only", { exact: false })).toBeVisible();
  await page.getByRole("button", { name: "Stop strategy" }).click();
  await expect.poll(() => seen.stops.length).toBe(1);
  expect(seen.stops[0].path).toBe(`/api/deployments/${A}/stop`);
  expect(seen.stops[0].body.flatten).toBe(false);
  expect(seen.errors).toEqual([]);
});

test("stop & flatten and resume act on the chosen deployment, with no phrase", async ({ page }) => {
  const seen = await setup(page, [deployment(B, ETH, { paused_restart: true, node_state: "paused_restart" }), deployment(A, BTC)]);
  await page.goto("/deploy");
  const second = page.getByTestId("deployment-card").nth(1);
  await second.getByRole("button", { name: "Stop & flatten…" }).click();
  const confirm = page.getByRole("button", { name: "Flatten positions now" });
  await expect(page.getByPlaceholder("TRADE REAL MONEY ON MAINNET")).toHaveCount(0); // Patch D63: no phrase on mainnet
  await expect(confirm).toBeEnabled();
  await confirm.click();
  await expect.poll(() => seen.stops.length).toBe(1);
  expect(seen.stops[0].path).toBe(`/api/deployments/${A}/stop`);
  expect(seen.stops[0].body).toMatchObject({ flatten: true });
  expect(seen.stops[0].body).not.toHaveProperty("confirm_phrase");

  // only the paused one offers a resume, and it names its own id
  const first = page.getByTestId("deployment-card").nth(0);
  await expect(first.getByText("PAUSED AFTER RESTART")).toBeVisible();
  await expect(second.getByRole("button", { name: "Resume deployment" })).toHaveCount(0);
  await first.getByRole("button", { name: "Resume deployment" }).first().click(); // Patch D63: one click, no dialog, no phrase
  await expect.poll(() => seen.resumes.length).toBe(1);
  expect(seen.resumes[0].body).toEqual({});
  expect(seen.resumes[0].path).toBe(`/api/deployments/${B}/resume`);
  expect(seen.errors).toEqual([]);
});

test("the node's refusal of one deployment is shown on that card only", async ({ page }) => {
  await setup(page, [deployment(B, ETH, { node_state: "error", node_error: "strategy failed to start: claim refused" }), deployment(A, BTC)]);
  await page.goto("/deploy");
  const cards = page.getByTestId("deployment-card");
  await expect(cards.nth(0)).toContainText("claim refused");
  await expect(cards.nth(1)).not.toContainText("claim refused");
  await expect(cards.nth(1)).toContainText("loaded on node");
});

test("the Monitor lists every deployment with per-deployment actions", async ({ page }) => {
  const seen = await setup(page, [deployment(B, ETH, { paused_restart: true, node_state: "paused_restart" }), deployment(A, BTC, { dry_run: true })]);
  await page.route("**/monitor/api/candles**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ candles: [] }) }));
  await page.routeWebSocket(/\/monitor\/ws$/, () => {});
  await page.goto("/live");
  const rows = page.getByTestId("monitor-deployment");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(0)).toContainText("PAUSED");
  await expect(rows.nth(1)).toContainText("dry-run");
  await expect(rows.nth(1).getByRole("button", { name: "Stop & flatten…" })).toHaveCount(0); // a dry run places no orders
  await rows.nth(1).getByRole("button", { name: "Stop…" }).click();
  await page.getByRole("button", { name: "Stop strategy" }).click();
  await expect.poll(() => seen.stops.length).toBe(1);
  expect(seen.stops[0].path).toBe(`/api/deployments/${A}/stop`);
  await rows.nth(0).getByRole("button", { name: "Resume", exact: true }).click(); // Patch D63: one click, no dialog
  await expect.poll(() => seen.resumes.length).toBe(1);
  expect(seen.resumes[0].path).toBe(`/api/deployments/${B}/resume`);
});

test("the single-deployment responses of the older API still render one card", async ({ page }) => {
  const seen = await setup(page, []);
  await page.route("**/api/deployments", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ current: deployment(A, BTC, { slot: undefined, nautilus_strategy_id: undefined, node_state: undefined }), node: { available: true, age_seconds: 1, deployment: { id: A, state: "loaded" } }, history: [], mainnet_confirm_phrase_required: true }),
    });
  });
  await page.goto("/deploy");
  await expect(page.getByTestId("deployment-card")).toHaveCount(1);
  await expect(page.getByText("loaded on node")).toBeVisible();
  await expect(page.getByTestId("coins-in-use")).toHaveCount(0);
  await expect(page.getByText("supersedes", { exact: false })).toBeVisible();
  expect(seen.errors).toEqual([]);
});

test("the migration warning is shown on the Deploy page and on the Monitor", async ({ page }) => {
  const note = "migrated the single deployment x into active/. Its strategy id changes from the positional GraphStrategy-00x to GraphStrategy-K7QWA: an open position under the old id is NOT managed, so the account must be flat on that coin";
  await setup(page, [deployment(A, BTC)]);
  await page.route("**/api/deployments", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ engine: "multi", current: deployment(A, BTC), active: [deployment(A, BTC)], migration_note: note, node: { available: true, age_seconds: 1, engine: "multi", deployment: { state: "loaded" } }, history: [], mainnet_confirm_phrase_required: true }),
    });
  });
  await page.route("**/monitor/api/candles**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ candles: [] }) }));
  await page.routeWebSocket(/\/monitor\/ws$/, () => {});
  await page.goto("/deploy");
  await expect(page.getByTestId("migration-note")).toContainText("must be flat");
  await expect(page.getByTestId("migration-note")).toContainText("GraphStrategy-K7QWA");
  await page.goto("/live");
  await expect(page.getByTestId("monitor-migration-note")).toContainText("must be flat");
});

test("engine warnings of a stop are shown on the Deploy page and on the Monitor", async ({ page }) => {
  const warn = "engine_mismatch: the API runs 'multi' but the node reports 'single'; check that the strategy really stopped";
  await setup(page, [deployment(A, BTC)]);
  await page.route("**/api/deployments/*/stop", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ stopped: true, stop_id: A, was_active: null, engine_warnings: [warn] }) }));
  await page.route("**/monitor/api/candles**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ candles: [] }) }));
  await page.routeWebSocket(/\/monitor\/ws$/, () => {});
  for (const [url, id] of [["/deploy", "engine-warning"], ["/live", "monitor-engine-warning"]] as const) {
    await page.goto(url);
    await page.getByRole("button", { name: "Stop deployment…" }).or(page.getByRole("button", { name: "Stop…" })).first().click();
    await page.getByRole("button", { name: "Stop strategy" }).click();
    await expect(page.getByTestId(id)).toContainText("engine_mismatch");
  }
});

test("the Monitor keeps a stop's engine warning when the stop emptied the list", async ({ page }) => {
  const warn = "engine_mismatch: the API runs 'single' but the node reports 'multi'";
  await setup(page, [deployment(A, BTC)]);
  let stopped = false;
  await page.route("**/api/deployments", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const active = stopped ? [] : [deployment(A, BTC)];
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ engine: "single", current: active[0] ?? null, active, node: { available: true, age_seconds: 1, deployment: { state: "loaded" } }, history: [], mainnet_confirm_phrase_required: true }),
    });
  });
  await page.route("**/api/deployments/*/stop", (route) => {
    stopped = true;
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ stopped: true, stop_id: A, was_active: null, engine_warnings: [warn] }) });
  });
  await page.route("**/monitor/api/candles**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ candles: [] }) }));
  await page.routeWebSocket(/\/monitor\/ws$/, () => {});
  await page.goto("/live");
  await page.getByRole("button", { name: "Stop…" }).click();
  await page.getByRole("button", { name: "Stop strategy" }).click();
  await expect(page.getByTestId("monitor-deployment")).toHaveCount(0, { timeout: 15000 });
  await expect(page.getByTestId("monitor-engine-warning")).toContainText("engine_mismatch");
});
