// Patch 1.2: the reusable instrument picker (search, product / quote / status / turnover filters, favourites,
// multi-select, Sync now) on Data, Builder, Deploy and Settings -> Market data (recorded instruments, cap 20,
// save with the restart confirmation). /api is mocked (REGISTRY in mock-api.ts filters like the real API).

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi, type MockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const DOGE = "DOGEUSDT-LINEAR.BYBIT";
const ALL = ["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"];
const ok = (route: Route, body: unknown) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });

const picker = (page: Page) => page.getByTestId("instrument-picker");
const row = (page: Page, id: string) => page.getByTestId(`picker-row-${id}`);
const pick = (page: Page, id: string) => page.getByRole("checkbox", { name: `Select ${id}` }).or(page.getByRole("radio", { name: `Select ${id}` }));
const lastQuery = (api: MockApi) => Object.fromEntries(api.instrumentQueries.at(-1)!);

// ------------------------------------------------------------------------------------------------ Data
async function openData(page: Page) {
  const api = await mockApi(page);
  const posts: Record<string, unknown>[] = [];
  await page.route("**/api/data/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (path === "/data/jobs") return ok(route, { jobs: [] });
    if (path === "/data/recording") return ok(route, { node_recording: null, recorder: null, streams: [] });
    if (req.method() === "POST" && path === "/data/download") {
      posts.push(req.postDataJSON() as Record<string, unknown>);
      return route.fulfill({ status: 202, contentType: "application/json", body: JSON.stringify({ id: "j1", state: "queued", progress: 0, params: {}, created_at: now }) });
    }
    return route.fallback();
  });
  await page.goto("/data");
  await expect(picker(page)).toBeVisible();
  await expect(row(page, BTC)).toBeVisible();
  return { api, posts };
}

test("data: search, filters and multi-select feed the download", async ({ page }) => {
  const { api, posts } = await openData(page);
  // the product is the download form's: only LINEAR rows, trading only, by turnover
  await expect(picker(page).getByLabel("Product")).toBeDisabled();
  await expect(row(page, "BTCUSDT-SPOT.BYBIT")).toHaveCount(0);
  await expect(row(page, "OLDUSDT-LINEAR.BYBIT")).toHaveCount(0); // delisted: hidden by the Trading default
  expect(lastQuery(api)).toMatchObject({ product: "LINEAR", status: "Trading" });

  // search
  await picker(page).getByLabel("Search instruments").fill("doge");
  await expect(row(page, DOGE)).toBeVisible();
  await expect(row(page, ETH)).toHaveCount(0);
  await expect.poll(() => lastQuery(api).q).toBe("doge");
  await pick(page, DOGE).check();
  await picker(page).getByLabel("Search instruments").fill("");

  // filters: minimum turnover and quote coin
  await picker(page).getByLabel("Minimum 24 h turnover").selectOption({ label: "≥ 100 M" });
  await expect(row(page, DOGE)).toHaveCount(0); // 20 M turnover is below 100 M
  await expect(row(page, SOL)).toBeVisible(); // 600 M is above it
  await expect.poll(() => lastQuery(api).min_turnover).toBe("100000000");
  await picker(page).getByLabel("Minimum 24 h turnover").selectOption({ label: "Any turnover" });
  await picker(page).getByLabel("Quote coin").selectOption("USDC");
  await expect(row(page, "PEPEUSDC-LINEAR.BYBIT")).toBeVisible();
  await expect(row(page, BTC)).toHaveCount(0);
  await picker(page).getByLabel("Quote coin").selectOption("");
  await picker(page).getByLabel("Trading status").selectOption({ label: "Delisted" });
  await expect(row(page, "OLDUSDT-LINEAR.BYBIT")).toBeVisible();
  await picker(page).getByLabel("Trading status").selectOption({ label: "Trading" });

  // multi-select: BTC (the default symbol) + DOGE + ETH
  await pick(page, ETH).check();
  await expect(page.getByRole("button", { name: `Remove ${ETH}` })).toBeVisible();
  await expect(picker(page).getByText("3/10")).toBeVisible();
  await page.getByRole("button", { name: "Start download" }).click();
  await expect.poll(() => posts.length).toBe(1);
  expect(posts[0]).toMatchObject({ symbols: ["BTCUSDT", "DOGEUSDT", "ETHUSDT"], product: "LINEAR" });
});

test("data: a typed symbol that is not in the registry can still be used", async ({ page }) => {
  await openData(page);
  await picker(page).getByLabel("Search instruments").fill("zzzusdt");
  await expect(picker(page).getByText("No instrument matches the filters.")).toHaveCount(0); // the custom entry shows
  await picker(page).getByRole("button", { name: "Use ZZZUSDT-LINEAR.BYBIT" }).click();
  await expect(page.getByRole("button", { name: "Remove ZZZUSDT-LINEAR.BYBIT" })).toBeVisible();
});

test("picker: favourites are stored through the API and filter the list; Sync now posts", async ({ page }) => {
  const { api } = await openData(page);
  await page.getByRole("button", { name: `Star ${SOL}` }).click();
  await expect.poll(() => api.favoritePuts.length).toBe(1);
  expect(api.favoritePuts[0]).toEqual({ instrument_id: SOL, favorite: true });
  await expect(page.getByRole("button", { name: `Unstar ${SOL}` })).toHaveAttribute("aria-pressed", "true");
  await picker(page).getByLabel("Favourites").check();
  await expect(row(page, SOL)).toBeVisible();
  await expect(row(page, BTC)).toHaveCount(0);
  await expect.poll(() => lastQuery(api).favorites).toBe("true");
  await picker(page).getByLabel("Favourites").uncheck();
  await expect(row(page, BTC)).toBeVisible();

  await expect(page.getByTestId("picker-sync-line")).toContainText("Registry: 9 instruments");
  await picker(page).getByRole("button", { name: "Sync now" }).click();
  await expect.poll(() => api.syncPosts).toBe(1);
});

// -------------------------------------------------------------------------------------------- Builder
test("builder: Browse instruments sets the Bars instrument (the same instrument_id string)", async ({ page }) => {
  const node = (id: string, type: string, params: Record<string, unknown>, x: number, y: number) => ({ id, type, params, position: { x, y } });
  const api = await mockApi(page, { graph: { schema_version: 1, name: "e2e strategy", nodes: [node("src", "bars", { instrument_id: BTC, interval: "1-MINUTE" }, 0, 0)], edges: [] } });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await page.locator('.react-flow__node[data-id="src"]').click();
  const input = page.locator('input.mono[value="BTCUSDT-LINEAR.BYBIT"]').first();
  await expect(input).toBeVisible();
  await page.getByRole("button", { name: "Browse instruments…" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Search instruments").fill("sol");
  await expect(row(page, SOL)).toBeVisible();
  await pick(page, SOL).click(); // single mode: selecting closes the dialog
  await expect(dialog).toHaveCount(0);
  await expect(page.locator(`input.mono[value="${SOL}"]`).first()).toBeVisible();
  await expect
    .poll(() => (api.compiles.at(-1)?.nodes as unknown as { id: string; params: Record<string, unknown> }[] | undefined)?.find((n) => n.id === "src")?.params.instrument_id)
    .toBe(SOL);
});

// --------------------------------------------------------------------------------------------- Deploy
const strategy = { id: STRATEGY_ID, name: "EMA", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: false };
const version = {
  strategy_id: STRATEGY_ID,
  version: 1,
  graph: { schema_version: 1, name: "EMA", nodes: [], edges: [] },
  graph_sha256: "b".repeat(64),
  code_sha256: "a".repeat(64),
  compiler_version: 8,
  compile_ok: true,
  errors: [],
  warnings: [],
  info: { instrument_id: BTC, interval: "1-MINUTE", warmup_bars: 30, places_orders: false, order_action_nodes: [] },
  created_at: now,
  note: null,
};

test("deploy: the picker flags instruments with no catalog data", async ({ page }) => {
  await mockApi(page); // the catalog holds BTCUSDT-LINEAR only
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname.replace(/^\/api/, "");
    if (route.request().method() === "GET") {
      if (path === "/settings") return ok(route, { ...baseSettings });
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [{ version: 1, graph_sha256: version.graph_sha256, code_sha256: version.code_sha256, compile_ok: true, created_at: now, note: null }] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    }
    return route.fallback();
  });
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("no-catalog-note")).toHaveCount(0); // BTCUSDT-LINEAR has catalog data
  await page.getByRole("button", { name: "Browse instruments…" }).click();
  const dialog = page.getByRole("dialog");
  await expect(row(page, BTC)).toBeVisible();
  await expect(row(page, BTC)).not.toContainText("no catalog data");
  await expect(row(page, ETH)).toContainText("no catalog data");
  await pick(page, ETH).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.locator("input.mono").first()).toHaveValue(ETH);
  await expect(page.getByTestId("no-catalog-note")).toContainText("has no data in the catalog");
});

// -------------------------------------------------------------------------------------------- Settings
function marketRow(id: string) {
  return {
    instrument_id: id,
    source: "recorded",
    intervals: ALL,
    explicit: false,
    live: { bar_type: `${id}-1-SECOND-LAST-INTERNAL`, state: "live", last_bar: "2026-11-04T15:00:00Z", stream_entries: 1800, stored: false },
    series: ALL.map((i) => ({ interval: i, bar_type: `${id}-${i}-LAST-INTERNAL`, enabled: true, running: true, state: "recording", bars_written: 10, buffered: 0, last_bar: "2026-11-04T15:00:00Z" })),
  };
}

function marketDoc(recorded: string[], source: "env" | "settings", deployment: object | null, max = 20) {
  return {
    pending: false,
    intervals: ALL,
    live_interval: "1-SECOND",
    retention: { days: 7, default: 7, min: 1, max: 90, last_run: null, deleted_rows_total: 0 },
    instruments: recorded.map(marketRow),
    record: { instruments: recorded, source, env_default: [BTC, ETH], max },
    node: { available: true, recording: true, second_candles_enabled: true, applied: true },
    recorder: { alive: true, dropped_by_reason: {}, last_error: null },
    restart: { active_deployment: deployment, password_required: false, note: "" },
    notes: [],
  };
}

async function openSettings(page: Page, doc: object) {
  const api = await mockApi(page);
  const puts: Record<string, unknown>[] = [];
  await page.route("**/api/settings/market-data", async (route) => {
    if (route.request().method() === "PUT") {
      puts.push(route.request().postDataJSON());
      return ok(route, { saved: true, changed: true, restart_required: true });
    }
    return ok(route, doc);
  });
  await page.goto("/settings");
  await expect(page.getByTestId("recorded-instruments")).toBeVisible();
  return { api, puts };
}

const card = (page: Page) => page.locator("section.panel", { has: page.getByRole("heading", { name: "Market data" }) });
const save = (page: Page) => card(page).getByRole("button", { name: "Save", exact: true });

test("settings: add recorded instruments with the picker and save (no deployment: no prompt)", async ({ page }) => {
  const { puts } = await openSettings(page, marketDoc([BTC, ETH], "env", null));
  await expect(page.getByTestId("recorded-instruments")).toContainText("from .env (default)");
  await expect(page.getByTestId("recorded-instruments")).toContainText("2/20");
  await page.getByRole("button", { name: "Add or remove instruments…" }).click();
  const dialog = page.getByRole("dialog");
  await expect(pick(page, BTC)).toBeChecked(); // the current list is pre-selected
  await pick(page, SOL).check();
  await pick(page, DOGE).check();
  await pick(page, ETH).uncheck();
  await dialog.getByRole("button", { name: "Done" }).click();
  await expect(page.getByTestId("recorded-instruments")).toContainText("3/20");
  await expect(page.getByText("adds SOLUSDT-LINEAR.BYBIT, DOGEUSDT-LINEAR.BYBIT")).toBeVisible();
  await expect(page.getByText("removes ETHUSDT-LINEAR.BYBIT")).toBeVisible();
  await expect(page.getByRole("checkbox", { name: `${SOL} 5-SECOND` })).toBeChecked(); // new rows start with all intervals
  await save(page).click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toEqual({
    second_intervals: { [BTC]: ALL, [SOL]: ALL, [DOGE]: ALL },
    retention_days: 7,
    record_instruments: [BTC, SOL, DOGE],
  });
});

test("settings: saving a changed list with a deployment asks for the restart acknowledgement", async ({ page }) => {
  const deployment = { id: "d1", strategy_name: "EMA", environment: "demo", instrument_id: BTC, places_orders: true, dry_run: false };
  const { puts } = await openSettings(page, marketDoc([BTC, ETH], "env", deployment));
  await page.getByRole("button", { name: `Stop recording ${BTC}` }).click();
  // the deployed instrument is not dropped from the node: it stays in the table, labelled
  await expect(page.getByText(`${BTC} is not in the list but stays streamed`)).toBeVisible();
  await expect(page.getByText("instrument of the active deployment")).toBeVisible();
  await save(page).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("resumes automatically");
  const confirm = dialog.getByRole("button", { name: "Save and restart the node" });
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("checkbox").check();
  await confirm.click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toMatchObject({ record_instruments: [ETH], acknowledge_restart: true });
  expect(puts[0]).not.toHaveProperty("password");
});

test("settings: the list is capped (the picker stops at the maximum) and the .env list can be restored", async ({ page }) => {
  const { puts } = await openSettings(page, marketDoc([BTC, ETH, SOL], "settings", null, 3));
  await expect(page.getByTestId("recorded-instruments")).toContainText("chosen here");
  await page.getByRole("button", { name: "Add or remove instruments…" }).click();
  await expect(pick(page, DOGE)).toBeDisabled(); // 3/3: nothing more can be added
  await expect(page.getByRole("dialog")).toContainText("Limit of 3 reached");
  await pick(page, SOL).uncheck();
  await expect(pick(page, DOGE)).toBeEnabled();
  await page.getByRole("dialog").getByRole("button", { name: "Done" }).click();
  await page.getByRole("button", { name: "Revert" }).click();
  await expect(page.getByTestId("recorded-instruments")).toContainText("3/3");
  await page.getByRole("button", { name: "Use the .env list" }).click();
  await save(page).click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toMatchObject({ record_instruments: [BTC, ETH] });
});

test("picker: Sync now while a sync is already running (409) just waits, with no error toast", async ({ page }) => {
  await openData(page);
  let posts = 0;
  await page.route("**/api/instruments/sync", async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    posts++;
    return route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ error: "sync_running", message: "a sync is already running" }) });
  });
  await picker(page).getByRole("button", { name: "Sync now" }).click();
  await expect.poll(() => posts).toBe(1);
  await expect(page.getByText("a sync is already running")).toHaveCount(0);
  await expect(page.getByText("Sync failed")).toHaveCount(0);
  await expect(page.getByText("Instruments synchronized")).toBeVisible({ timeout: 10_000 });
});
