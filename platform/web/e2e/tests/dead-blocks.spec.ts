// Patch 6.1b: blocks that feed no action are ignored by a run. The Backtest page says so before it runs the version:
//  - the dialog lists them; Cancel runs nothing; "Run anyway" runs the version as it is (today's behaviour);
//    "Remove them and run" saves a new version without them (and without their edges) and runs that one;
//  - a clean version runs straight away; a Bars block that reads as unused is never offered for removal.
// /api is mocked.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const strategy = { id: STRATEGY_ID, name: "EMA cross", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: true };
const edge = (source: string, target: string, port = "a") => ({ id: `${source}-${target}`, source, source_port: "out", target, target_port: port });
const graph = {
  schema_version: 1,
  name: "EMA cross",
  nodes: [
    { id: "src", type: "bars", params: {} },
    { id: "fast", type: "ema", params: { period: 10 } },
    { id: "up", type: "crosses_above", params: {} },
    { id: "dead_up", type: "crosses_above", params: {} },
    { id: "dead_dn", type: "crosses_below", params: {} },
    { id: "buy", type: "market_buy", params: {} },
  ],
  edges: [edge("src", "fast"), edge("fast", "up"), edge("up", "buy"), edge("fast", "dead_up"), edge("fast", "dead_dn")],
};
const unused = (node_id: string) => ({ severity: "warning", code: "unused_node", message: "node does not feed any action and is ignored", node_id });
const info = { instrument_id: BTC, interval: "1-MINUTE", warmup_bars: 50, places_orders: true, order_action_nodes: ["buy"], second_bars: false, live_warmup_seconds: null, timeframes: [] };
const makeVersion = (n: number, g: typeof graph, warnings: unknown[]) => ({
  strategy_id: STRATEGY_ID,
  version: n,
  graph: g,
  graph_sha256: "b".repeat(64),
  code_sha256: "a".repeat(64),
  compiler_version: 23,
  compile_ok: true,
  errors: [],
  warnings,
  info,
  created_at: now,
  note: null,
});
const row = (n: number) => ({ version: n, graph_sha256: "b".repeat(64), code_sha256: "a".repeat(64), compile_ok: true, created_at: now, note: null });
const series = {
  bar_type: `${BTC}-1-MINUTE-LAST-EXTERNAL`,
  instrument_id: BTC,
  interval: "1-MINUTE",
  price_type: "LAST",
  aggregation_source: "EXTERNAL",
  start: "2026-10-01T00:00:00Z",
  end: "2026-11-04T00:00:00Z",
  segments: [{ start: "2026-10-01T00:00:00Z", end: "2026-11-04T00:00:00Z" }],
  rows: 48000,
};

interface Seen {
  log: string[];
  puts: { graph: typeof graph; note: string }[];
  runs: Record<string, unknown>[];
}

/** `v1` is the version the page opens; a PUT stores the posted graph as version 2. */
async function mockRun(page: Page, v1: ReturnType<typeof makeVersion>, opts: { warmup?: [number, number]; compileFails?: boolean } = {}): Promise<Seen> {
  await mockApi(page);
  const seen: Seen = { log: [], puts: [], runs: [] };
  let stored = false;
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    const method = req.method();
    if (method === "GET" && path === "/data/catalog") {
      return ok(route, { instruments: [{ instrument_id: BTC, type: "CryptoPerpetual", price_precision: 2, size_precision: 3, base_currency: "BTC", quote_currency: "USDT" }], bar_types: [series] });
    }
    if (method === "POST" && path === "/compile") {
      if (opts.compileFails) return ok(route, { error: "boom", message: "x" }, 500);
      // a fresh compile: the dead Crosses blocks are warned about while they are in the graph; the warm-up counts them
      const g = (req.postDataJSON() as { graph: typeof graph }).graph;
      const dead = g.nodes.filter((n) => n.id.startsWith("dead_")).map((n) => unused(n.id));
      const [before, after] = opts.warmup ?? [50, 50];
      return ok(route, { ok: true, errors: [], warnings: dead, info: { ...info, warmup_bars: dead.length > 0 ? before : after } });
    }
    if (method === "GET" && path === "/strategies") return ok(route, { strategies: [strategy] });
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: stored ? [row(2), row(1)] : [row(1)] });
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, v1);
    if (method === "PUT" && path === `/strategies/${STRATEGY_ID}`) {
      const body = req.postDataJSON() as { graph: typeof graph; note: string };
      seen.log.push("save");
      seen.puts.push(body);
      stored = true;
      return ok(route, { id: STRATEGY_ID, name: "EMA cross", version: makeVersion(2, body.graph, []) });
    }
    if (method === "GET" && path === `/strategies/${STRATEGY_ID}/versions/2`) return ok(route, makeVersion(2, seen.puts[0].graph, []));
    if (method === "GET" && path === "/backtests") return ok(route, { backtests: [] });
    if (method === "POST" && path === "/coverage/check") return ok(route, { purpose: "backtest", instrument_id: "", applicable: true, native_warmup: false, series: [], missing_total_bars: 0, missing_series: 0, estimated_requests: 0, auto_download: false, auto_download_max_klines: 2000, complete: true }); // nothing is missing
    if (method === "POST" && path === "/backtests/preflight") return ok(route, { warnings: [], checked: true });
    if (method === "POST" && path === "/backtests") {
      seen.log.push("run");
      seen.runs.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { id: "bt-1", name: "x", state: "running", phase: "running", progress: 0.3, params: {}, created_at: now, finished_at: null, error: null, summary: null, source: "compiled" }, 202);
    }
    if (method === "GET" && path === "/backtests/bt-1") {
      return ok(route, { id: "bt-1", name: "x", state: "running", phase: "running", progress: 0.3, params: {}, created_at: now, finished_at: null, error: null, summary: null, source: "compiled" });
    }
    return route.fallback();
  });
  await page.goto("/backtest");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.locator("select.select").nth(1)).toHaveValue("1");
  return seen;
}

const runButton = (page: Page) => page.getByRole("button", { name: /Run backtest/ });
const dialog = (page: Page) => page.getByTestId("dead-blocks-dialog");

test("a version with unconnected blocks asks first and lists them; Cancel runs nothing", async ({ page }) => {
  const seen = await mockRun(page, makeVersion(1, graph, [unused("dead_up"), unused("dead_dn"), unused("src")]));
  await runButton(page).click();
  await expect(dialog(page)).toBeVisible();
  await expect(dialog(page)).toContainText("2 blocks are not connected to any action and are ignored");
  const items = page.getByTestId("dead-blocks-list").locator("li");
  await expect(items).toHaveText(["Crosses above 'dead_up'", "Crosses below 'dead_dn'"]); // the Bars block is never offered
  expect(seen.log).toEqual([]);
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(dialog(page)).toHaveCount(0);
  expect(seen.log).toEqual([]);
});

test("Run anyway runs the version as it is and saves nothing", async ({ page }) => {
  const seen = await mockRun(page, makeVersion(1, graph, [unused("dead_up"), unused("dead_dn")]));
  await runButton(page).click();
  await page.getByRole("button", { name: "Run anyway" }).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.log).toEqual(["run"]);
  expect(seen.runs[0]).toMatchObject({ strategy_id: STRATEGY_ID, version: 1 });
  await expect(dialog(page)).toHaveCount(0);
});

test("Remove them and run saves a pruned new version and runs that one", async ({ page }) => {
  const seen = await mockRun(page, makeVersion(1, graph, [unused("dead_up"), unused("dead_dn")]));
  await runButton(page).click();
  await page.getByRole("button", { name: "Remove them and run" }).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.log).toEqual(["save", "run"]);
  const saved = seen.puts[0];
  expect(saved.graph.nodes.map((n) => n.id)).toEqual(["src", "fast", "up", "buy"]);
  expect(saved.graph.edges.map((e) => e.id)).toEqual(["src-fast", "fast-up", "up-buy"]);
  expect(saved.note).toBe("Removed 2 unconnected blocks before a backtest: Crosses above 'dead_up', Crosses below 'dead_dn'");
  expect(seen.runs[0]).toMatchObject({ strategy_id: STRATEGY_ID, version: 2 });
  await expect(dialog(page)).toHaveCount(0);
  await expect(page.locator("select.select").nth(1)).toHaveValue("2"); // the new version is selected
});

test("a clean version runs straight away; so does one whose only unused block is the Bars block", async ({ page }) => {
  const clean = { ...graph, nodes: [graph.nodes[0], graph.nodes[1], graph.nodes[2], graph.nodes[5]], edges: graph.edges.slice(0, 3) };
  const seen = await mockRun(page, makeVersion(1, clean, [unused("src")]));
  await runButton(page).click();
  await expect.poll(() => seen.runs.length).toBe(1);
  expect(seen.log).toEqual(["run"]);
  await expect(dialog(page)).toHaveCount(0);
});

test("the dialog says when removing the blocks shortens the warm-up, and the sentence about the current version", async ({ page }) => {
  const seen = await mockRun(page, makeVersion(1, graph, []), { warmup: [500, 50] }); // the stored warnings are empty: the fresh compile finds them
  await runButton(page).click();
  await expect(dialog(page)).toBeVisible();
  await expect(page.getByTestId("dead-blocks-warmup")).toContainText("shortens the warm-up history from 500 to 50 bars");
  await expect(dialog(page)).toContainText("becomes the strategy's current version");
  expect(seen.log).toEqual([]);
});

test("no warm-up line when the warm-up is the same", async ({ page }) => {
  await mockRun(page, makeVersion(1, graph, [unused("dead_up"), unused("dead_dn")]), { warmup: [50, 50] });
  await runButton(page).click();
  await expect(dialog(page)).toBeVisible();
  await expect(page.getByTestId("dead-blocks-warmup")).toHaveCount(0);
});

test("a failing compile falls back to the stored warnings and shows no warm-up line", async ({ page }) => {
  await mockRun(page, makeVersion(1, graph, [unused("dead_up"), unused("dead_dn")]), { compileFails: true });
  await runButton(page).click();
  await expect(dialog(page)).toBeVisible();
  await expect(page.getByTestId("dead-blocks-list").locator("li")).toHaveCount(2);
  await expect(page.getByTestId("dead-blocks-warmup")).toHaveCount(0);
});
