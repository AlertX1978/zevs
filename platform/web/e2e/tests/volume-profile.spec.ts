// Patch 2.5: the Volume Profile POC block in the Builder (mode-dependent parameters, `$` completion,
// the compiler's messages on the block) and the Backtest form's block for the live-only Precise mode
// (all against a mocked /api).

import { expect, test, type Locator, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, mockApi, type GraphDoc } from "../mock-api.ts";

const now = 1_800_000_000;
const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
const PRECISE = "Precise POC needs live trades; use Rolling or Session for backtests";

const node = (id: string, type: string, params: Record<string, unknown>, x: number, y: number) => ({ id, type, params, position: { x, y } });

const base = {
  schema_version: 1,
  name: "volume profile",
  nodes: [
    node("src", "bars", { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-HOUR" }, 0, 0),
    node("v_bins", "variable", { name: "bins", kind: "input", value: 20, min: 1, max: 200, integer: true }, 0, 220),
    node("v_calc", "variable", { name: "calc", kind: "calculated", expr: "close * 0.01" }, 0, 360),
  ],
  edges: [],
};

type SavedNode = { id: string; type: string; params: Record<string, unknown> };
const saved = (api: { compiles: GraphDoc[] }, id: string) => () => (api.compiles.at(-1)?.nodes as SavedNode[] | undefined)?.find((n) => n.id === id)?.params;

/** the Inspector row of a parameter, by its visible label */
function row(page: Page, label: string): Locator {
  return page.locator("label.field").filter({ has: page.locator(".lbl", { hasText: new RegExp(`^${label.replace(/[()+*?.]/g, "\\$&")}$`) }) });
}
const visible = (page: Page, label: string) => expect(row(page, label)).toHaveCount(1);
const hidden = (page: Page, label: string) => expect(row(page, label)).toHaveCount(0);

async function addBlock(page: Page) {
  await page.locator(".pal-item", { hasText: "Volume Profile POC" }).click();
  await expect(page.getByRole("heading", { name: "Volume Profile POC" })).toBeVisible();
}

test("the block has seven outputs and a rolling form by default; the other modes change the fields", async ({ page }) => {
  const api = await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await addBlock(page);
  const block = page.locator(".react-flow__node", { hasText: "Volume Profile POC" });
  await expect(block.locator(".sn-port.out")).toHaveText(["POC", "Value area high", "Value area low", "Distance to POC (%)", "Previous POC", "Previous VAH", "Previous VAL"]);
  await expect(block.locator(".sn-port:not(.out)")).toHaveText("Bar");

  // rolling (default): the window, the bin size and the value area; no session
  for (const label of ["Mode", "Candles (window)", "Bin size (ticks)", "Value area (%)"]) await visible(page, label);
  await hidden(page, "Session");
  await expect(page.getByLabel("Candles (window)", { exact: true })).toHaveValue("100");
  await expect(page.getByLabel("Bin size (ticks)", { exact: true })).toHaveValue("10");
  await expect(page.getByLabel("Value area (%)", { exact: true })).toHaveValue("70");
  const mode = row(page, "Mode").locator("select");
  await expect(mode.locator("option")).toHaveText(["rolling", "session", "precise"]);
  await expect.poll(saved(api, "volume_profile_poc")).toMatchObject({ mode: "rolling", rolling_bars: 100, bin_ticks: 10, value_area_pct: 70 });

  await mode.selectOption("session");
  await visible(page, "Session");
  await hidden(page, "Candles (window)");
  await expect(row(page, "Session").locator("select").locator("option")).toHaveText(["day", "week"]);
  await row(page, "Session").locator("select").selectOption("week");
  await expect.poll(saved(api, "volume_profile_poc")).toMatchObject({ mode: "session", session: "week" });

  await mode.selectOption("precise");
  await visible(page, "Session");
  await hidden(page, "Candles (window)");
  await expect.poll(saved(api, "volume_profile_poc")).toMatchObject({ mode: "precise", session: "week" });

  await mode.selectOption("rolling");
  await visible(page, "Candles (window)");
  await hidden(page, "Session");
});

test("the numbers have bounds and accept constant and input variables only", async ({ page }) => {
  const api = await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await addBlock(page);
  const window = page.getByLabel("Candles (window)", { exact: true });
  await window.fill("1");
  await expect(page.getByText("Minimum is 2.")).toBeVisible();
  await window.fill("2001");
  await expect(page.getByText("Maximum is 2000.")).toBeVisible();
  await window.fill("250");
  await expect.poll(saved(api, "volume_profile_poc")).toMatchObject({ rolling_bars: 250 });

  const bins = page.getByLabel("Bin size (ticks)", { exact: true });
  await bins.fill("0");
  await expect(page.getByText("Minimum is 1.")).toBeVisible();
  await bins.fill("100001");
  await expect(page.getByText("Maximum is 100000.")).toBeVisible();
  await bins.fill("$");
  const list = page.getByTestId("suggestions");
  await expect(list.getByRole("option")).toHaveCount(1); // $bins only: $calc changes every bar, the bin size is fixed at start
  await expect(list.getByRole("option", { name: /\$bins/ })).toBeVisible();
  await bins.fill("$calc");
  await expect(page.getByText("needs a constant or input variable")).toBeVisible();
  await bins.fill("$bins");
  await expect.poll(saved(api, "volume_profile_poc")).toMatchObject({ bin_ticks: "$bins" });

  const va = page.getByLabel("Value area (%)", { exact: true });
  await va.fill("0.5");
  await expect(page.getByText("Minimum is 1.")).toBeVisible();
  await va.fill("101");
  await expect(page.getByText("Maximum is 100.")).toBeVisible();
  await va.fill("68.27");
  await expect.poll(saved(api, "volume_profile_poc")).toMatchObject({ value_area_pct: 68.27 });
});

test("the compiler's messages show on the block", async ({ page }) => {
  const issue = (severity: string, code: string, message: string, port: string | null) => ({ severity, code, message, node_id: "volume_profile_poc", port, edge_id: null });
  const compile = (graph: GraphDoc) => {
    const params = (graph.nodes as SavedNode[]).find((n) => n.type === "volume_profile_poc")?.params ?? {};
    const warnings = params.mode === "precise" ? [issue("warning", "precise_live_only", PRECISE, "mode")] : [];
    return { ok: true, errors: [], warnings, info: params.mode === "precise" ? { precise_poc: true } : {} };
  };
  await mockApi(page, { graph: base, compile });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await addBlock(page);
  const alerts = page.locator(".alert");
  await expect(alerts.filter({ hasText: "precise_live_only" })).toHaveCount(0);
  await row(page, "Mode").locator("select").selectOption("precise");
  await expect(alerts.filter({ hasText: "precise_live_only" })).toContainText(PRECISE);
  await row(page, "Mode").locator("select").selectOption("session");
  await expect(alerts.filter({ hasText: "precise_live_only" })).toHaveCount(0);
});

// ------------------------------------------------------------------------------ backtest form

async function backtestForm(page: Page, info: Record<string, unknown>, posts: Record<string, unknown>[]) {
  await mockApi(page);
  const strategy = { id: STRATEGY_ID, name: "vp", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", places_orders: true };
  const version = {
    strategy_id: STRATEGY_ID,
    version: 1,
    graph: { schema_version: 1, name: "vp", nodes: [], edges: [] },
    graph_sha256: "b".repeat(64),
    code_sha256: "a".repeat(64),
    compiler_version: 11,
    compile_ok: true,
    errors: [],
    warnings: [],
    info: { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", warmup_bars: 30, places_orders: true, order_action_nodes: [], ...info },
    created_at: now,
    note: null,
  };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === "/backtests") return ok(route, { backtests: [] });
      if (path === "/data/catalog")
        return ok(route, {
          instruments: [{ instrument_id: "BTCUSDT-LINEAR.BYBIT", type: "CryptoPerpetual", price_precision: 2, size_precision: 3, base_currency: "BTC", quote_currency: "USDT" }],
          bar_types: [
            {
              bar_type: "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
              instrument_id: "BTCUSDT-LINEAR.BYBIT",
              interval: "1-MINUTE",
              price_type: "LAST",
              aggregation_source: "EXTERNAL",
              start: "2026-11-01T00:00:00Z",
              end: "2026-11-04T00:00:00Z",
              segments: [{ start: "2026-11-01T00:00:00Z", end: "2026-11-04T00:00:00Z" }],
              rows: 4000,
            },
          ],
        });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [{ version: 1, graph_sha256: version.graph_sha256, code_sha256: version.code_sha256, compile_ok: true, created_at: now, note: null }] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    }
    if (req.method() === "POST" && path === "/backtests/preflight") return ok(route, { checked: true, warnings: [] });
    if (req.method() === "POST" && path === "/backtests") {
      posts.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { id: "33333333-3333-4333-8333-333333333333", name: "x", source: "compiled", strategy_id: STRATEGY_ID, strategy_version: 1, code_sha256: "a".repeat(64), state: "queued", phase: "queued", progress: 0, error: null, created_at: now, finished_at: null, params: {}, summary: null }, 202);
    }
    return route.fallback();
  });
  await page.goto(`/backtest?strategy=${STRATEGY_ID}&version=1`);
}

test("a strategy with Precise POC cannot be backtested: the form says why and holds the run back", async ({ page }) => {
  const posts: Record<string, unknown>[] = [];
  await backtestForm(page, { precise_poc: true }, posts);
  await expect(page.getByText(PRECISE, { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Run backtest" })).toBeDisabled();
  expect(posts).toHaveLength(0);
});

test("a Rolling or Session profile backtests normally", async ({ page }) => {
  const posts: Record<string, unknown>[] = [];
  await backtestForm(page, {}, posts);
  await expect(page.getByRole("button", { name: "Run backtest" })).toBeEnabled();
  await expect(page.getByText(PRECISE, { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Run backtest" }).click();
  await expect.poll(() => posts.length).toBe(1);
});

test("the API's refusal of a Precise POC backtest is shown as the error", async ({ page }) => {
  // an older page state (or another client): the API answers 422 with the same text
  const posts: Record<string, unknown>[] = [];
  await backtestForm(page, {}, posts);
  await page.route("**/api/backtests", async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    return ok(route, { error: "precise_poc_needs_live", message: PRECISE }, 422);
  });
  await page.getByRole("button", { name: "Run backtest" }).click();
  await expect(page.getByText(PRECISE, { exact: false }).first()).toBeVisible();
});
