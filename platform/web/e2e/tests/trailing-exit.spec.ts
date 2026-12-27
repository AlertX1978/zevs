// Patch 2.3: the Armed Trailing Exit block in the Builder (arming and distance kinds, the tightening
// rows, `$variable` fields, one block per strategy), the validation messages of the compiler and the
// pre-flight "distance below one tick" warning (all against a mocked /api).

import { expect, test, type Locator, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, mockApi, type GraphDoc } from "../mock-api.ts";

const now = 1_800_000_000;
const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const node = (id: string, type: string, params: Record<string, unknown>, x: number, y: number) => ({ id, type, params, position: { x, y } });

const base = {
  schema_version: 1,
  name: "trailing",
  nodes: [
    node("src", "bars", { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE" }, 0, 0),
    node("v_step", "variable", { name: "step", kind: "input", value: 1, min: 0.1, max: 5, integer: false }, 0, 220),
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
  await page.locator(".pal-item", { hasText: "Armed trailing exit" }).click();
  await expect(page.getByRole("heading", { name: "Armed trailing exit" })).toBeVisible();
}

test("the palette adds the block with its default form; only one is allowed", async ({ page }) => {
  const api = await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await addBlock(page);
  // defaults: arm at +1 % profit, trail 1 %, no tightening, close everything
  for (const label of ["Arm when", "Arm at profit (%)", "Trail distance", "Distance (%)", "Tighten 1: at peak profit (%)", "Tighten 1: distance", "Tighten 2: at peak profit (%)", "Tighten 2: distance", "Close at the trail (%)"]) {
    await visible(page, label);
  }
  for (const label of ["Arm at price", "Arm while variable is not 0", "Distance (price units)", "ATR period", "ATR multiple"]) await hidden(page, label);
  await expect(page.getByTestId("tighten-heading")).toContainText("Tightening (optional)");
  await expect(page.getByLabel("Arm at profit (%)", { exact: true })).toHaveValue("1");
  await expect(page.getByLabel("Distance (%)", { exact: true })).toHaveValue("1");
  await expect(page.getByLabel("Close at the trail (%)", { exact: true })).toHaveValue("100");
  // the optional signal input is a port of the node and not required
  const block = page.locator(".react-flow__node", { hasText: "Armed trailing exit" });
  await expect(block.locator(".sn-port")).toHaveText("Arm when");
  await expect(page.getByText("in · arm")).toBeVisible();
  await expect(page.locator(".badge.warn", { hasText: "required" })).toHaveCount(0);
  // one block per strategy: the palette entry is disabled
  await expect(page.locator(".pal-item", { hasText: "Armed trailing exit" })).toBeDisabled();
  await expect.poll(saved(api, "armed_trailing_exit")).toMatchObject({ arm_kind: "profit_pct", arm_profit_pct: 1, trail_kind: "percent", trail_percent: 1, exit_percent: 100, tighten_1_profit: 0 });
});

test("each arming kind shows its own field and is saved in the document", async ({ page }) => {
  const api = await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await addBlock(page);
  const kind = row(page, "Arm when").locator("select");
  await expect(kind.locator("option")).toHaveText(["profit_pct", "price_level", "condition", "variable"]);

  await kind.selectOption("price_level");
  await visible(page, "Arm at price");
  await hidden(page, "Arm at profit (%)");
  await hidden(page, "Arm while variable is not 0");
  // a price is re-read every bar, so ANY variable kind may be used (the calculated one too)
  const level = page.getByLabel("Arm at price", { exact: true });
  await level.fill("$");
  await expect(page.getByTestId("suggestions").getByRole("option")).toHaveCount(2);
  await page.getByTestId("suggestions").getByRole("option", { name: /\$calc/ }).click();
  await expect(level).toHaveValue("$calc");
  await expect(page.getByText("Reads the variable $calc (calculated)")).toBeVisible();
  await expect.poll(saved(api, "armed_trailing_exit")).toMatchObject({ arm_kind: "price_level", arm_level: "$calc" });
  await level.fill("64000.5");
  await expect.poll(saved(api, "armed_trailing_exit")).toMatchObject({ arm_level: 64000.5 });
  await level.fill("0");
  await expect(page.getByText("Minimum is 1e-9.")).toBeVisible();

  await kind.selectOption("variable");
  await visible(page, "Arm while variable is not 0");
  await hidden(page, "Arm at price");
  await page.getByLabel("Arm while variable is not 0", { exact: true }).fill("$nope");
  await expect(page.getByText("No variable named $nope")).toBeVisible();
  await page.getByLabel("Arm while variable is not 0", { exact: true }).fill("$calc");
  await expect.poll(saved(api, "armed_trailing_exit")).toMatchObject({ arm_kind: "variable", arm_variable: "$calc" });

  await kind.selectOption("condition");
  for (const label of ["Arm at profit (%)", "Arm at price", "Arm while variable is not 0"]) await hidden(page, label);
  await expect(row(page, "Arm when")).toContainText("the signal wired to 'Arm when' is true");
  await expect.poll(saved(api, "armed_trailing_exit")).toMatchObject({ arm_kind: "condition" });

  await kind.selectOption("profit_pct");
  const pct = page.getByLabel("Arm at profit (%)", { exact: true });
  await pct.fill("2.5");
  await expect.poll(saved(api, "armed_trailing_exit")).toMatchObject({ arm_kind: "profit_pct", arm_profit_pct: 2.5 });
  await pct.fill("0");
  await expect(page.getByText("Minimum is 0.01.")).toBeVisible();
  await pct.fill("1001");
  await expect(page.getByText("Maximum is 1000.")).toBeVisible();
});

test("each distance kind shows its own fields; distances take constant and input variables only", async ({ page }) => {
  const api = await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await addBlock(page);
  const kind = row(page, "Trail distance").locator("select");
  await expect(kind.locator("option")).toHaveText(["percent", "absolute", "atr", "profit_steps"]);

  const pct = page.getByLabel("Distance (%)", { exact: true });
  await pct.fill("0");
  await expect(page.getByText("Minimum is 0.01.")).toBeVisible();
  await pct.fill("100");
  await expect(page.getByText("Maximum is 99.")).toBeVisible();
  await pct.fill("$");
  const list = page.getByTestId("suggestions");
  await expect(list.getByRole("option")).toHaveCount(1); // $step only: $calc changes every bar, a distance is fixed at start
  await expect(list.getByRole("option", { name: /\$step/ })).toBeVisible();
  await pct.fill("$calc");
  await expect(page.getByText("needs a constant or input variable")).toBeVisible();
  await pct.fill("$step");
  await expect.poll(saved(api, "armed_trailing_exit")).toMatchObject({ trail_kind: "percent", trail_percent: "$step" });

  await kind.selectOption("absolute");
  await visible(page, "Distance (price units)");
  await hidden(page, "Distance (%)");
  await page.getByLabel("Distance (price units)", { exact: true }).fill("25.5");
  await expect.poll(saved(api, "armed_trailing_exit")).toMatchObject({ trail_kind: "absolute", trail_absolute: 25.5 });

  await kind.selectOption("atr");
  await visible(page, "ATR period");
  await visible(page, "ATR multiple");
  await hidden(page, "Distance (price units)");
  await hidden(page, "Distance (%)");
  await page.getByLabel("ATR period", { exact: true }).fill("2.5");
  await expect(page.getByText("Must be a whole number.")).toBeVisible();
  await page.getByLabel("ATR period", { exact: true }).fill("1");
  await expect(page.getByText("Minimum is 2.")).toBeVisible();
  await page.getByLabel("ATR period", { exact: true }).fill("21");
  await page.getByLabel("ATR multiple", { exact: true }).fill("2.5");
  await expect.poll(saved(api, "armed_trailing_exit")).toMatchObject({ trail_kind: "atr", atr_period: 21, atr_mult: 2.5 });
  await page.getByLabel("ATR multiple", { exact: true }).fill("51");
  await expect(page.getByText("Maximum is 50.")).toBeVisible();
});

test("the tightening rows and the partial exit are saved and bounded", async ({ page }) => {
  const api = await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await addBlock(page);
  await page.getByLabel("Distance (%)", { exact: true }).fill("1");
  await page.getByLabel("Tighten 1: at peak profit (%)", { exact: true }).fill("3");
  await page.getByLabel("Tighten 1: distance", { exact: true }).fill("0.5");
  await page.getByLabel("Tighten 2: at peak profit (%)", { exact: true }).fill("6");
  await page.getByLabel("Tighten 2: distance", { exact: true }).fill("0.25");
  await page.getByLabel("Close at the trail (%)", { exact: true }).fill("50");
  await expect
    .poll(saved(api, "armed_trailing_exit"))
    .toMatchObject({ trail_percent: 1, tighten_1_profit: 3, tighten_1_trail: 0.5, tighten_2_profit: 6, tighten_2_trail: 0.25, exit_percent: 50 });
  // the rows follow the unit of the distance kind (the hint under the distance says which)
  await expect(row(page, "Tighten 1: distance")).toContainText("Same unit as the trail distance");
  await page.getByLabel("Tighten 1: at peak profit (%)", { exact: true }).fill("-1");
  await expect(page.getByText("Minimum is 0.")).toBeVisible();
  await page.getByLabel("Tighten 1: at peak profit (%)", { exact: true }).fill("1001");
  await expect(page.getByText("Maximum is 1000.")).toBeVisible();
  await page.getByLabel("Tighten 1: at peak profit (%)", { exact: true }).fill("0"); // off
  await page.getByLabel("Close at the trail (%)", { exact: true }).fill("0.5");
  await expect(page.getByText("Minimum is 1.")).toBeVisible();
  await page.getByLabel("Close at the trail (%)", { exact: true }).fill("101");
  await expect(page.getByText("Maximum is 100.")).toBeVisible();
  // tightening distances may also read input variables
  const to = page.getByLabel("Tighten 2: distance", { exact: true });
  await to.fill("$step");
  await expect.poll(saved(api, "armed_trailing_exit")).toMatchObject({ tighten_2_trail: "$step" });
});

test("the compiler's validation messages show on the block", async ({ page }) => {
  const issue = (code: string, message: string, port: string | null, node_id = "armed_trailing_exit") => ({ severity: "error", code, message, node_id, port, edge_id: null });
  const compile = (graph: GraphDoc) => {
    const blocks = (graph.nodes as SavedNode[]).filter((n) => n.type === "armed_trailing_exit");
    const params = blocks[0]?.params ?? {};
    const errors = [];
    if (blocks.length > 1) errors.push(issue("duplicate_singleton", "only one 'armed_trailing_exit' node is allowed", null, blocks[1].id));
    if (params.arm_kind === "condition") errors.push(issue("missing_input", "armed_trailing_exit: arming on a condition needs a signal connected to 'Arm when'", "arm"));
    if (Number(params.tighten_1_profit) > 0 && Number(params.tighten_1_trail) >= Number(params.trail_percent ?? 1))
      errors.push(issue("bad_param", `armed_trailing_exit: tighten_1_trail (${params.tighten_1_trail} %) must be narrower than the trail distance (${params.trail_percent} %)`, "tighten_1_trail"));
    const warnings =
      Number(params.exit_percent) < 100
        ? [{ severity: "warning", code: "partial_trail_unprotected", message: "armed_trailing_exit closes only 50 % at the trail and then never arms again for that position: add a Stop loss % so the rest is protected", node_id: "armed_trailing_exit", port: "exit_percent", edge_id: null }]
        : [];
    return { ok: errors.length === 0, errors, warnings, info: {} };
  };
  await mockApi(page, { graph: base, compile });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await addBlock(page);
  const alerts = page.locator(".alert");
  await row(page, "Arm when").locator("select").selectOption("condition");
  await expect(alerts.filter({ hasText: "missing_input · arm" })).toContainText("needs a signal connected to 'Arm when'");
  await expect(page.locator(".sn-issue", { hasText: "needs a signal connected" })).toBeVisible();
  await row(page, "Arm when").locator("select").selectOption("profit_pct");
  await expect(alerts.filter({ hasText: "missing_input" })).toHaveCount(0);
  await page.getByLabel("Tighten 1: at peak profit (%)", { exact: true }).fill("3");
  await page.getByLabel("Tighten 1: distance", { exact: true }).fill("2");
  await expect(alerts.filter({ hasText: "bad_param · tighten_1_trail" })).toContainText("must be narrower than the trail distance (1 %)");
  await page.getByLabel("Tighten 1: distance", { exact: true }).fill("0.5");
  await expect(alerts.filter({ hasText: "bad_param" })).toHaveCount(0);
  await page.getByLabel("Close at the trail (%)", { exact: true }).fill("50");
  await expect(alerts.filter({ hasText: "partial_trail_unprotected" })).toContainText("add a Stop loss %");
});

test("a second block in an imported graph is flagged by the compiler", async ({ page }) => {
  const twoBlocks = { ...base, nodes: [...base.nodes, node("t1", "armed_trailing_exit", {}, 300, 0), node("t2", "armed_trailing_exit", {}, 300, 200)] };
  const compile = (graph: GraphDoc) => {
    const blocks = (graph.nodes as SavedNode[]).filter((n) => n.type === "armed_trailing_exit");
    return blocks.length > 1
      ? { ok: false, errors: [{ severity: "error", code: "duplicate_singleton", message: "only one 'armed_trailing_exit' node is allowed", node_id: blocks[1].id, port: null, edge_id: null }], warnings: [], info: {} }
      : { ok: true, errors: [], warnings: [], info: {} };
  };
  await mockApi(page, { graph: twoBlocks, compile });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(page.locator(".pal-item", { hasText: "Armed trailing exit" })).toBeDisabled();
  const second = page.locator(".react-flow__node").filter({ hasText: "Armed trailing exit" }).nth(1);
  await expect(second.locator(".sn-issue")).toContainText("only one 'armed_trailing_exit' node is allowed");
});

// ------------------------------------------------------------------------------ pre-flight warning

test("the Backtest form shows the trail-below-one-tick warning and lets the run continue", async ({ page }) => {
  await mockApi(page);
  const strategy = { id: STRATEGY_ID, name: "trail", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", places_orders: true };
  const version = {
    strategy_id: STRATEGY_ID,
    version: 1,
    graph: { schema_version: 1, name: "trail", nodes: [], edges: [] },
    graph_sha256: "b".repeat(64),
    code_sha256: "a".repeat(64),
    compiler_version: 10,
    compile_ok: true,
    errors: [],
    warnings: [],
    info: { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", warmup_bars: 30, places_orders: true, order_action_nodes: [] },
    created_at: now,
    note: null,
  };
  const posts: Record<string, unknown>[] = [];
  let preflights = 0;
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
    if (req.method() === "POST" && path === "/backtests/preflight") {
      preflights++;
      return ok(route, {
        checked: true,
        warnings: [
          {
            severity: "warning",
            code: "trail_below_tick",
            message: "Armed trailing exit: the trail distance (0.05 = 0.05 price units) is smaller than one tick of BTCUSDT (0.1): the level would sit on the best price and any pullback would exit.",
            suggestion: "use a distance of at least 0.1 (a few ticks or more is usual)",
            node_id: "trail",
          },
        ],
      });
    }
    if (req.method() === "POST" && path === "/backtests") {
      posts.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { id: "33333333-3333-4333-8333-333333333333", name: "x", source: "compiled", strategy_id: STRATEGY_ID, strategy_version: 1, code_sha256: "a".repeat(64), state: "queued", phase: "queued", progress: 0, error: null, created_at: now, finished_at: null, params: {}, summary: null }, 202);
    }
    return route.fallback();
  });
  await page.goto(`/backtest?strategy=${STRATEGY_ID}&version=1`);
  await page.getByRole("button", { name: "Run backtest" }).click();
  const warning = page.getByTestId("sizing-warnings");
  await expect(warning).toContainText("trail distance (0.05 = 0.05 price units) is smaller than one tick of BTCUSDT (0.1)");
  await expect(warning).toContainText("a few ticks or more is usual");
  expect(posts).toHaveLength(0); // held back until the user decides
  await warning.getByRole("button", { name: "Run anyway" }).click();
  await expect.poll(() => posts.length).toBe(1);
  expect(preflights).toBe(1);
});

test("the profit_steps distance shows its five step fields and is saved in the document (Patch 2.3b)", async ({ page }) => {
  const api = await mockApi(page, { graph: base });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await addBlock(page);
  const kind = row(page, "Trail distance").locator("select");
  const stepFields = ["Steps: start at peak profit (%)", "Steps: start distance (%)", "Steps: profit step (%)", "Steps: distance change per step (%)", "Steps: max distance (%)", "Steps: min distance (%)"];
  for (const label of stepFields) await hidden(page, label);

  await kind.selectOption("profit_steps");
  for (const label of stepFields) await visible(page, label);
  for (const label of ["Distance (%)", "Distance (price units)", "ATR period", "ATR multiple"]) await hidden(page, label);
  // the block's default steps: 0.5 % at 1 % profit, +0.1 % for every +0.2 %, up to 2 % (the defaults)
  await expect(page.getByLabel("Steps: start at peak profit (%)", { exact: true })).toHaveValue("1");
  await expect(page.getByLabel("Steps: start distance (%)", { exact: true })).toHaveValue("0.5");
  await expect(page.getByLabel("Steps: profit step (%)", { exact: true })).toHaveValue("0.2");
  await expect(page.getByLabel("Steps: distance change per step (%)", { exact: true })).toHaveValue("0.1");
  await expect(page.getByLabel("Steps: max distance (%)", { exact: true })).toHaveValue("2");
  await expect(row(page, "Steps: distance change per step (%)")).toContainText("0.6 % at 1.2 %");
  await expect(row(page, "Trail distance")).toContainText("cannot be combined with the tightening steps");
  await page.getByLabel("Steps: max distance (%)", { exact: true }).fill("3");
  await page.getByLabel("Steps: profit step (%)", { exact: true }).fill("0");
  await expect(page.getByText("Minimum is 0.01.")).toBeVisible();
  await page.getByLabel("Steps: profit step (%)", { exact: true }).fill("0.25");
  await expect.poll(saved(api, "armed_trailing_exit")).toMatchObject({ trail_kind: "profit_steps", ps_start_profit: 1, ps_start_distance: 0.5, ps_profit_step: 0.25, ps_distance_step: 0.1, ps_max_distance: 3 });

  // a step field takes a constant or input variable like the other distances
  const maxField = page.getByLabel("Steps: max distance (%)", { exact: true });
  await maxField.fill("$step");
  await expect(page.getByText("Reads the variable $step (input)")).toBeVisible();
  await expect.poll(saved(api, "armed_trailing_exit")).toMatchObject({ ps_max_distance: "$step" });

  await kind.selectOption("percent");
  for (const label of stepFields) await hidden(page, label);
  await visible(page, "Distance (%)");
});
