// Patch D44: Kronos forecast and Volume Profile POC blocks on ANY timeframe port of a multi-timeframe Bars block,
// in the Builder. /api is mocked, and the mock's compile answers like the real compiler now does for them:
//  - Kronos and Rolling / Session POC on bar_2 (or any port): no error; the compile `info` names the timeframe;
//  - a Precise POC off the trigger timeframe's port: `mtf_volume_profile` (kept); a VWAP off the shortest
//    timeframe's port: `mtf_bar_object` (kept); a timeframe no block reads: the `unused_timeframe` warning.
// Also: the ports are labelled with their timeframe, the Inspector says so, a removed timeframe takes its
// connections with it, and the compiled code view shows the Kronos timeframes and the node need.

import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi, type GraphDoc } from "../mock-api.ts";

const SOL = "SOLUSDT-LINEAR.BYBIT";
const NODE = (id: string) => `.react-flow__node[data-id="${id}"]`;
const HANDLE = (node: string, id: string) => `${NODE(node)} .react-flow__handle[data-handleid="${id}"]`;
const IN = (node: string, id: string) => `${HANDLE(node, id)}.target`;
const OUT = (node: string, id: string) => `${HANDLE(node, id)}.source`;
const ISSUE = (id: string) => `.sn-issue[data-node="${id}"]`;
const node = (id: string, type: string, params: Record<string, unknown>, x: number, y: number) => ({ id, type, params, position: { x, y } });
const edge = (id: string, source: string, source_port: string, target: string, target_port: string) => ({ id, source, source_port, target, target_port });

const BARS = { instrument_id: SOL, interval: "1-MINUTE", interval_2: "1-HOUR", trigger_interval: "" };
const PORTS = ["bar", "bar_2", "bar_3", "bar_4"];
const SLOTS = ["interval", "interval_2", "interval_3", "interval_4"];

type Params = Record<string, unknown>;
type GNode = { id: string; type: string; params?: Params };

/** What the real compiler answers for these graphs (rules of Patch 2.4d-1 and D44, reduced to what the tests need). */
function compileLike(g: GraphDoc) {
  const nodes = g.nodes as GNode[];
  const bars = nodes.find((n) => n.type === "bars");
  const p = bars?.params ?? {};
  const tfs = SLOTS.map((s, i) => ({ port: PORTS[i], slot: i + 1, interval: String(p[s] ?? (i === 0 ? "1-MINUTE" : "")) })).filter((t) => t.interval !== "");
  const trigger = tfs.find((t) => t.interval === p.trigger_interval) ?? tfs[0];
  const errors: Record<string, unknown>[] = [];
  const warnings: Record<string, unknown>[] = [];
  const kronos: Record<string, unknown>[] = [];
  const read = new Set<string>();
  for (const e of g.edges) {
    const target = nodes.find((n) => n.id === e.target);
    const from = e.source === bars?.id ? tfs.find((t) => t.port === e.source_port) : undefined;
    if (from) read.add(from.port);
    if (!target || !from) continue;
    if (target.type === "volume_profile_poc" && target.params?.mode === "precise" && from.port !== trigger.port) {
      errors.push({ severity: "error", code: "mtf_volume_profile", message: `volume_profile_poc in Precise mode (built from live trades) must be fed by the trigger timeframe's bars (${trigger.port}); Rolling and Session profiles work on any timeframe`, node_id: target.id, port: e.target_port, edge_id: e.id ?? null });
    }
    if (target.type === "vwap" && from.port !== tfs[0].port) {
      errors.push({ severity: "error", code: "mtf_bar_object", message: `vwap needs the original bars: connect it to the shortest timeframe's port (${tfs[0].port})`, node_id: target.id, port: e.target_port, edge_id: e.id ?? null });
    }
    if (target.type === "kronos_forecast") kronos.push({ slot: from.slot, interval: from.interval, bar_ns: 0, bar_type: `${SOL}-${from.interval}-LAST-EXTERNAL`, base: from.slot === 1, late: false, trigger_ns: 0 });
  }
  if (tfs.length > 1) {
    for (const t of tfs) if (!read.has(t.port)) warnings.push({ severity: "warning", code: "unused_timeframe", message: `bars: timeframe ${t.interval} (port ${t.port}) is not connected to any block`, node_id: bars?.id, port: t.port });
  }
  const needs_node = kronos.some((k) => k.base === false) || g.edges.some((e) => e.source === bars?.id && e.source_port !== "bar" && nodes.find((n) => n.id === e.target)?.type === "volume_profile_poc") ? ["timeframe_blocks"] : undefined;
  return { ok: errors.length === 0, errors, warnings, info: { ...(kronos.length ? { kronos } : {}), ...(needs_node ? { needs_node } : {}) } };
}

/** Bars (1-MINUTE + 1-HOUR) with a Kronos block on each timeframe and a rolling POC on the 1-hour candles. */
function userGraph() {
  return {
    schema_version: 1,
    name: "sol 1m + 1h",
    nodes: [
      node("src", "bars", BARS, 0, 0),
      node("kr_1m", "kronos_forecast", { lookback: 128, horizon: 10, samples: 1, seed: 42, every_n: 0 }, 420, 0),
      node("kr_1h", "kronos_forecast", { lookback: 128, horizon: 10, samples: 1, seed: 42, every_n: 0 }, 420, 330),
      node("poc", "volume_profile_poc", { mode: "rolling", rolling_bars: 100, session: "day", bin_ticks: 10, value_area_pct: 70 }, 420, 660),
      node("gt", "greater_than", {}, 900, 100),
      node("buy", "market_buy", {}, 1300, 100),
    ],
    edges: [
      edge("e1", "src", "bar", "kr_1m", "bar"),
      edge("e2", "src", "bar_2", "kr_1h", "bar"),
      edge("e3", "src", "bar_2", "poc", "bar"),
      edge("e4", "kr_1h", "close", "gt", "a"),
      edge("e5", "poc", "poc", "gt", "b"),
      edge("e6", "gt", "out", "buy", "when"),
    ],
  };
}

async function open(page: Page, graph: unknown) {
  const api = await mockApi(page, { graph, compile: (g) => compileLike(g) });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(page.locator(NODE("src"))).toBeVisible();
  return api;
}

async function centre(page: Page, selector: string) {
  const b = await page.locator(selector).boundingBox();
  if (!b) throw new Error(`no box for ${selector}`);
  return { x: b.x + b.width / 2, y: b.y + b.height / 2 };
}

async function drag(page: Page, from: string, to: string) {
  const a = await centre(page, from);
  const b = await centre(page, to);
  await page.mouse.move(a.x, a.y);
  await page.mouse.down();
  await page.mouse.move(a.x + 30, a.y + 20, { steps: 4 });
  await page.mouse.move(b.x, b.y, { steps: 12 });
  await page.mouse.up();
}

test("Kronos on bar and bar_2 and a rolling POC on bar_2: the ports carry the timeframes and nothing is marked as an error", async ({ page }) => {
  const api = await open(page, userGraph());
  await expect(page.locator(`${NODE("src")} .sn-port.out`)).toHaveText(["1-MINUTE ▸ trigger", "1-HOUR"]);
  await expect(page.locator(".react-flow__edge")).toHaveCount(6); // every edge found its handle, bar_2 included
  await expect.poll(() => api.compiles.length).toBeGreaterThan(0);
  // the live validation ran for this graph and answered without an error
  await page.getByRole("tab", { name: /Issues/ }).click();
  await expect(page.getByText("No validation issues.")).toBeVisible();
  for (const id of ["src", "kr_1m", "kr_1h", "poc"]) await expect(page.locator(ISSUE(id)), id).toHaveCount(0);
  await expect(page.locator(`${NODE("kr_1h")} .sn.has-err, ${NODE("poc")} .sn.has-err`)).toHaveCount(0);
  await expect(page.getByText("valid", { exact: true })).toBeVisible();
  // what was sent: the three blocks read the right ports
  const sent = api.compiles.at(-1)!;
  expect(sent.edges.map((e) => `${e.source}.${e.source_port}>${e.target}.${e.target_port}`)).toEqual(
    expect.arrayContaining(["src.bar>kr_1m.bar", "src.bar_2>kr_1h.bar", "src.bar_2>poc.bar"]),
  );
});

test("a block dragged onto a timeframe port connects there, and the compiler's answer shows no error", async ({ page }) => {
  const graph = {
    schema_version: 1,
    name: "drag",
    nodes: [node("src", "bars", BARS, 0, 0), node("kr", "kronos_forecast", { lookback: 128, horizon: 10, samples: 1, seed: 42, every_n: 0 }, 420, 0), node("poc", "volume_profile_poc", { mode: "session", session: "day", bin_ticks: 10, value_area_pct: 70 }, 420, 330)],
    edges: [],
  };
  const api = await open(page, graph);
  await page.getByRole("button", { name: "Fit", exact: true }).click();
  await page.waitForTimeout(600);
  await drag(page, OUT("src", "bar_2"), IN("kr", "bar"));
  await drag(page, OUT("src", "bar_2"), IN("poc", "bar"));
  await expect(page.locator(".react-flow__edge")).toHaveCount(2);
  await expect.poll(() => api.compiles.at(-1)?.edges.map((e) => `${e.source}.${e.source_port}>${e.target}.${e.target_port}`).sort()).toEqual(["src.bar_2>kr.bar", "src.bar_2>poc.bar"]);
  await expect.poll(() => api.compiles.length).toBeGreaterThan(1);
  await expect(page.locator(ISSUE("kr"))).toHaveCount(0);
  await expect(page.locator(ISSUE("poc"))).toHaveCount(0);
  // the 1-minute port is read by nobody: the compiler's unused-timeframe warning sits on the Bars block
  await expect(page.locator(ISSUE("src"))).toContainText("timeframe 1-MINUTE (port bar) is not connected to any block");
});

test("the rules that stay: a Precise POC off the trigger port and a VWAP off the shortest port are errors, and Rolling clears the first", async ({ page }) => {
  const graph = {
    schema_version: 1,
    name: "rules",
    nodes: [node("src", "bars", BARS, 0, 0), node("poc", "volume_profile_poc", { mode: "precise", session: "day", bin_ticks: 10, value_area_pct: 70 }, 420, 0), node("vw", "vwap", {}, 420, 330)],
    edges: [edge("e1", "src", "bar_2", "poc", "bar"), edge("e2", "src", "bar_2", "vw", "bar")],
  };
  await open(page, graph);
  await expect(page.locator(ISSUE("poc"))).toContainText("Precise mode");
  await expect(page.locator(ISSUE("vw"))).toContainText("shortest timeframe's port (bar)");
  await expect(page.locator(`${NODE("poc")} .sn.has-err`)).toHaveCount(1);
  await page.locator(NODE("poc")).click();
  await page.locator("label.field").filter({ has: page.locator(".lbl", { hasText: /^Mode$/ }) }).locator("select").selectOption("rolling");
  await expect(page.locator(ISSUE("poc"))).toHaveCount(0);
  await expect(page.locator(ISSUE("vw"))).toHaveCount(1); // VWAP is unchanged
});

test("the Inspector of the Bars block names each port's timeframe and says which blocks can read which port", async ({ page }) => {
  await open(page, userGraph());
  await page.locator(NODE("src")).click();
  await expect(page.getByTestId("port-timeframe")).toHaveText([" (1-MINUTE ▸ trigger)", " (1-HOUR)"]);
  await expect(page.getByTestId("timeframes-heading")).toContainText("can be wired to any port");
  await expect(page.getByTestId("timeframes-heading")).toContainText("a Precise Volume Profile needs the trigger timeframe's port");
  // a single-timeframe block shows no timeframe next to its port
  await page.getByLabel("Timeframe 2", { exact: true }).selectOption("");
  await expect(page.getByTestId("port-timeframe")).toHaveCount(0);
});

test("the Kronos Inspector note says a block works on the candles of the port's own timeframe", async ({ page }) => {
  await open(page, userGraph());
  await page.locator(NODE("kr_1h")).click();
  await expect(page.getByTestId("kronos-note")).toContainText("wire it to any port: it forecasts from the candles of that port's own timeframe");
});

test("removing a timeframe takes the connections of its port with it, and tells the user", async ({ page }) => {
  const api = await open(page, userGraph());
  await expect(page.locator(".react-flow__edge")).toHaveCount(6);
  await page.locator(NODE("src")).click();
  await page.getByLabel("Timeframe 2", { exact: true }).selectOption("");
  // the two connections that left bar_2 are gone, the others stay; the canvas and the compiled graph agree
  await expect(page.locator(".react-flow__edge")).toHaveCount(4);
  await expect(page.getByText("Removed 2 connections from the port of a timeframe that is no longer selected.")).toBeVisible();
  await expect(page.locator(`${NODE("src")} .sn-port.out`)).toHaveText("Bar");
  await expect.poll(() => api.compiles.at(-1)?.edges.some((e) => e.source_port === "bar_2")).toBe(false);
  expect(api.compiles.at(-1)?.edges.map((e) => e.id).sort()).toEqual(["e1", "e4", "e5", "e6"]);
});

test("a timeframe that stays selected keeps its connections when another one changes", async ({ page }) => {
  await open(page, userGraph());
  await page.locator(NODE("src")).click();
  await page.getByLabel("Timeframe 3", { exact: true }).selectOption("4-HOUR");
  await expect(page.locator(".react-flow__edge")).toHaveCount(6);
  await page.getByLabel("Timeframe 3", { exact: true }).selectOption("");
  await expect(page.locator(".react-flow__edge")).toHaveCount(6);
  await expect(page.getByText("Removed", { exact: false })).toHaveCount(0);
});

test("Compile: the code view lists the timeframe of each Kronos block and the node feature the strategy needs", async ({ page }) => {
  const g = userGraph();
  const api = await open(page, g);
  const info = compileLike(g as unknown as GraphDoc).info;
  const code = "class Strategy:\n    pass\n";
  await page.route("**/api/strategies/*/compile", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ ok: true, errors: [], warnings: [], strategy_id: STRATEGY_ID, version: 1, persisted: true, code, code_sha256: "c".repeat(64), graph_sha256: "d".repeat(64), compiler_version: 31, info }),
    });
  });
  await page.getByRole("button", { name: "Compile", exact: true }).click();
  const kronos = page.getByTestId("code-kronos");
  await expect(kronos).toBeVisible();
  await expect(kronos.locator("div")).toHaveText(["1-MINUTE (bar): forecasts from the base series", "1-HOUR (bar_2): forecasts from the candles of its own timeframe"]);
  await expect(page.getByTestId("code-needs-node")).toContainText("restarted into the new image");
  await expect(page.getByText("strategy.py (read-only)")).toBeVisible();
  expect(api.unmocked).toEqual([]);
});
