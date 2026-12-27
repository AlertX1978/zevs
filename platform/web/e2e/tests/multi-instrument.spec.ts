// Patch 3.1: one deployment of one strategy on several coins (DEPLOYMENT_ENGINE=multi). The Deploy wizard
// chooses the coins with the instrument picker (multi-select), lists coins that another deployment already
// uses (before and after the request: a coin has ONE deployment), warns that exposure adds up across coins
// (also in the mainnet confirmation), and shows one row per instance with its own state on the Deploy page
// and on the Monitor. With the single engine the wizard is unchanged. /api is mocked; the asserted data is
// what the app sends.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const DOGE = "DOGEUSDT-LINEAR.BYBIT";
const A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const ok = (route: Route, body: unknown) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });

const strategy = { id: STRATEGY_ID, name: "pct strategy", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: true };
const version = {
  strategy_id: STRATEGY_ID, version: 1, graph: { schema_version: 1, name: "pct strategy", nodes: [], edges: [] }, graph_sha256: "b".repeat(64), code_sha256: "a".repeat(64),
  compiler_version: 25, compile_ok: true, errors: [], warnings: [],
  info: { instrument_id: BTC, interval: "1-MINUTE", warmup_bars: 30, places_orders: true, order_action_nodes: ["market_buy"] },
  created_at: now, note: null,
};

function deployment(id: string, coins: string[], over: Record<string, unknown> = {}) {
  const many = coins.length > 1;
  return {
    id, strategy_id: STRATEGY_ID, strategy_version: 1, strategy_name: many ? "multi coin strategy" : "single strategy", code_sha256: "a".repeat(64),
    environment: "demo", instrument_id: coins[0], instruments: coins, instrument_count: coins.length,
    risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
    dry_run: false, flatten_only: false, sizing_leverage: 1, places_orders: true, state: "active", created_at: now, stopped_at: null, stop_reason: null,
    slot: id.slice(0, 5).toUpperCase(), nautilus_strategy_id: `GraphStrategy-${id.slice(0, 5).toUpperCase()}`,
    paused_restart: false, node_state: "loaded", node_error: null, deployment_state: "running",
    instances: coins.map((c, i) => ({ instrument_id: c, slot: `S${i}`, nautilus_strategy_id: `GraphStrategy-S${i}`, state: "loaded", error: null, risk_cap: "code-only", since: now })),
    ...over,
  };
}

interface Seen { deployments: Record<string, unknown>[]; sizing: Record<string, unknown>[]; stops: string[]; errors: string[] }

interface Opts {
  engine?: "single" | "multi";
  mode?: "demo" | "mainnet";
  active?: Record<string, unknown>[];
  exposure?: Record<string, unknown>;
  /** answer to the real (non validate-only) POST /deployments */
  deployReply?: { status: number; body: unknown };
  positions?: unknown[];
}

async function setup(page: Page, o: Opts = {}): Promise<Seen> {
  const seen: Seen = { deployments: [], sizing: [], stops: [], errors: [] };
  page.on("pageerror", (e) => seen.errors.push(e.message));
  await mockApi(page);
  const mode = o.mode ?? "demo";
  const active = o.active ?? [];
  const settings = {
    ...baseSettings,
    mode: { ...baseSettings.mode, selected: mode, running: mode, running_paper: mode === "demo" },
    mainnet_gate: { ...baseSettings.mainnet_gate, set: true },
    keys: { ...baseSettings.keys, mainnet: { set: true, last4: "ab12", saved_at: now, source: "store", tested: null } },
  };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/settings") return ok(route, settings);
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [{ version: 1, graph_sha256: version.graph_sha256, code_sha256: version.code_sha256, compile_ok: true, created_at: now, note: null }] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
      if (path === "/deployments") {
        return ok(route, {
          engine: o.engine ?? "multi", current: active[0] ?? null, active,
          node: { available: true, age_seconds: 1, engine: o.engine ?? "multi", mode: "DATA + ACCOUNT", environment: mode, key_pairs: { demo: true, mainnet: true }, supervisor: { state: "running", restarts: 0 }, deployment: { state: "loaded" } },
          history: [], mainnet_confirm_phrase_required: true,
        });
      }
    }
    if (req.method() === "POST" && path === "/deployments/sizing") {
      seen.sizing.push(req.postDataJSON() as Record<string, unknown>);
      const count = ((req.postDataJSON() as { instrument_ids?: string[] }).instrument_ids ?? [BTC]).length;
      // a strategy without percent sizes: the API sends a summary with no sizes (only the exposure)
      return ok(route, { sizing_warnings: [], sizing_summary: count > 1 ? { sizes: [], exposure: o.exposure ?? { instances: count, per_instance_percent: null, total_percent: null, per_instance_notional: null, total_notional: null, max_order_notional: 500, total_max_order_notional: 500 * count } } : null });
    }
    if (req.method() === "POST" && path === "/deployments") {
      const body = req.postDataJSON() as Record<string, unknown>;
      seen.deployments.push(body);
      if (!body.validate_only && o.deployReply) return route.fulfill({ status: o.deployReply.status, contentType: "application/json", body: JSON.stringify(o.deployReply.body) });
      return ok(route, { validated: true, written: !body.validate_only, orders_enabled: !body.dry_run, note: "ok", confirm_phrase_required: false });
    }
    if (req.method() === "POST" && /^\/deployments\/[^/]+\/stop$/.test(path)) {
      seen.stops.push(path);
      return ok(route, { stopped: true, stop_id: A, was_active: null, open_positions: { count: 0, ids: [], source: "test" } });
    }
    return route.fallback();
  });
  await page.route("**/monitor/api/candles**", (route) => ok(route, { candles: [] }));
  await page.route("**/monitor/api/state", (route) => ok(route, { positions: o.positions ?? [] }));
  await page.routeWebSocket(/\/monitor\/ws$/, () => {});
  return seen;
}

const picker = (page: Page) => page.getByTestId("instrument-picker");
const pick = (page: Page, id: string) => page.getByRole("checkbox", { name: `Select ${id}` });

async function toTargetStep(page: Page) {
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.getByText("places orders")).toBeVisible();
  await page.getByRole("button", { name: "Next →" }).click();
}

async function chooseCoins(page: Page, ids: string[]) {
  await page.getByRole("button", { name: "Choose coins…" }).click();
  await expect(picker(page)).toBeVisible();
  for (const id of ids) await pick(page, id).check();
  await page.getByRole("button", { name: "Done" }).click();
}

const capInputs = (page: Page) => page.locator('[data-testid^="position-cap-"]');

/** Multi mode has one position cap per coin (in that coin's own units); single mode the shared field. */
async function fillCaps(page: Page, caps: Record<string, string> = {}) {
  const n = await capInputs(page).count();
  if (n === 0) return page.getByPlaceholder("e.g. 0.02").fill("0.02");
  for (let i = 0; i < n; i++) {
    const input = capInputs(page).nth(i);
    const coin = (await input.getAttribute("data-testid"))!.replace("position-cap-", "");
    await input.fill(caps[coin] ?? "0.02");
  }
}

async function toReview(page: Page, caps: Record<string, string> = {}) {
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByPlaceholder("e.g. 500").fill("500");
  await fillCaps(page, caps);
  await page.getByRole("button", { name: "Review →" }).click();
}

test("multi engine: several coins are chosen in the picker, shown as removable chips and sent as instrument_ids", async ({ page }) => {
  const seen = await setup(page);
  await toTargetStep(page);
  await expect(page.getByTestId("coin-chip")).toHaveCount(1); // the strategy's own coin
  await expect(page.getByTestId("coin-count")).toHaveText("1 of 20 coins");
  await chooseCoins(page, [ETH, SOL]);
  await expect(page.getByTestId("coin-chip")).toHaveCount(3);
  await expect(page.getByTestId("coin-count")).toHaveText("3 of 20 coins");
  await page.getByRole("button", { name: `Remove ${SOL}` }).click();
  await expect(page.getByTestId("coin-chip")).toHaveCount(2);
  await expect(page.getByTestId("coin-chip").nth(1)).toHaveAttribute("data-coin", ETH);

  await toReview(page);
  await expect(page.getByTestId("review-instruments")).toHaveText(`${BTC}, ${ETH}`);
  await expect(page.getByTestId("review-instance-count")).toContainText("2");
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect.poll(() => seen.deployments.filter((d) => !d.validate_only).length).toBe(1);
  const sent = seen.deployments.find((d) => !d.validate_only)!;
  expect(sent.instrument_ids).toEqual([BTC, ETH]);
  expect(sent.instrument_id).toBe(BTC);
  expect(seen.errors).toEqual([]);
});

test("a single chosen coin is sent exactly as before (no instrument_ids)", async ({ page }) => {
  const seen = await setup(page);
  await toTargetStep(page);
  await toReview(page);
  await expect(page.getByTestId("multi-exposure-warning")).toHaveCount(0);
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect.poll(() => seen.deployments.filter((d) => !d.validate_only).length).toBe(1);
  expect(seen.deployments.at(-1)).not.toHaveProperty("instrument_ids");
});

test("coins already used by active deployments are flagged in the picker and listed before any request", async ({ page }) => {
  const seen = await setup(page, { active: [deployment(B, [SOL, DOGE]), deployment(A, [ETH])] });
  await toTargetStep(page);
  await page.getByRole("button", { name: "Choose coins…" }).click();
  await expect(page.getByTestId(`picker-row-${ETH}`).getByTestId("picker-in-use")).toContainText(A.slice(0, 8));
  await expect(page.getByTestId(`picker-row-${BTC}`).getByTestId("picker-in-use")).toHaveCount(0);
  await pick(page, ETH).check();
  await pick(page, DOGE).check();
  await page.getByRole("button", { name: "Done" }).click();

  const alert = page.getByTestId("coin-conflict-alert");
  await expect(alert).toHaveAttribute("data-source", "client");
  await expect(page.getByTestId("coin-conflict-row")).toHaveCount(2);
  await expect(alert).toContainText(ETH);
  await expect(alert).toContainText(DOGE);
  await expect(alert).toContainText(A.slice(0, 8)); // the holder of ETH
  await expect(alert).toContainText(B.slice(0, 8)); // the multi deployment that holds DOGE
  await expect(page.getByTestId("coin-chip").filter({ hasText: "in use" })).toHaveCount(2);
  await expect(page.getByRole("button", { name: "Next →" })).toBeDisabled();
  // the banner lists the coins of the multi deployment too
  await expect(page.getByTestId("coins-in-use")).toContainText(DOGE);

  await page.getByRole("button", { name: `Remove ${ETH}` }).click();
  await page.getByRole("button", { name: `Remove ${DOGE}` }).click();
  await expect(page.getByTestId("coin-conflict-alert")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Next →" })).toBeEnabled();
  expect(seen.deployments).toEqual([]); // nothing was requested
});

test("a 409 instrument_in_use lists every conflicting coin with its holder and says nothing was deployed", async ({ page }) => {
  const holder = (id: string, name: string) => ({ id, strategy_name: name, strategy_version: 3, instrument_id: ETH });
  await setup(page, {
    deployReply: {
      status: 409,
      body: {
        error: "instrument_in_use", message: "x", instrument_id: ETH, holder: holder(A, "RSI"),
        conflicts: [{ instrument_id: ETH, holder: holder(A, "RSI") }, { instrument_id: SOL, holder: holder(B, "EMA") }],
      },
    },
  });
  await toTargetStep(page);
  await chooseCoins(page, [ETH, SOL]);
  await toReview(page);
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  const alert = page.getByTestId("coin-conflict-alert");
  await expect(alert).toHaveAttribute("data-source", "server");
  await expect(page.getByTestId("coin-conflict-row")).toHaveCount(2);
  await expect(alert).toContainText(`${ETH}: deployment ${A.slice(0, 8)} (RSI v3)`);
  await expect(alert).toContainText(`${SOL}: deployment ${B.slice(0, 8)} (EMA v3)`);
  await expect(alert).toContainText("Nothing was deployed");
});

test("other multi-coin refusals are explained: registry problems, the engine, the cap", async ({ page }) => {
  const cases: [number, unknown, RegExp][] = [
    [422, { error: "instrument_not_in_registry", message: "m", problems: [{ code: "instrument_not_in_registry", instrument_id: "ADAUSDT-LINEAR.BYBIT", message: "ADAUSDT-LINEAR.BYBIT is not in the instrument registry" }, { code: "instrument_not_in_registry", instrument_id: "XRPUSDT-LINEAR.BYBIT", message: "XRPUSDT-LINEAR.BYBIT is not trading" }] }, /No coin was deployed.*ADAUSDT.*XRPUSDT/],
    [409, { error: "multi_instrument_needs_multi_engine", message: "2 coins were requested, but the 'single' deployment engine runs one coin per deployment." }, /one coin per deployment/],
    [409, { error: "too_many_deployments", message: "19 strategy instance(s) are active and this request adds 2" }, /19 strategy instance/],
    [422, { error: "position_cap_required", message: "an order-placing multi-coin deployment needs max_position_qty for EVERY coin. Missing: ETHUSDT-LINEAR.BYBIT", missing: [ETH] }, /Missing: ETHUSDT-LINEAR/],
    [409, { error: "slot_collision", message: "AKSDUSDT-LINEAR.BYBIT and ALSDUSDT-LINEAR.BYBIT map to the same strategy slot 5NJ5F", slot: "5NJ5F", instrument_ids: ["AKSDUSDT-LINEAR.BYBIT", "ALSDUSDT-LINEAR.BYBIT"] }, /same strategy slot 5NJ5F/],
  ];
  for (const [status, body, text] of cases) {
    const p = await page.context().newPage();
    await setup(p, { deployReply: { status, body } });
    await toTargetStep(p);
    await chooseCoins(p, [ETH]);
    await toReview(p);
    await p.getByRole("button", { name: "Deploy…" }).click();
    await p.getByRole("button", { name: "Deploy", exact: true }).click();
    await expect(p.getByText(text).first()).toBeVisible();
    if (status === 409 && (body as { error: string }).error === "slot_collision") {
      await expect(p.getByTestId("slot-collision-alert")).toContainText("AKSDUSDT-LINEAR.BYBIT and ALSDUSDT-LINEAR.BYBIT");
    }
    await p.close();
  }
});

test("the exposure warning says N coins x size each in the Review step, and a mainnet deploy is one click", async ({ page }) => {
  const seen = await setup(page, {
    mode: "mainnet",
    exposure: { instances: 3, per_instance_percent: 20, total_percent: 60, per_instance_notional: null, total_notional: null, per_instrument: [], has_fixed_qty: false, max_order_notional: 500, total_max_order_notional: 1500 },
  });
  await toTargetStep(page);
  await chooseCoins(page, [ETH, SOL]);
  await page.locator("label.check", { hasText: "orders disabled" }).click(); // orders enabled
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByPlaceholder("e.g. 500").fill("500");
  await fillCaps(page);
  await page.getByRole("button", { name: "Review →" }).click();
  const warn = page.getByTestId("multi-exposure-warning");
  await expect(warn).toContainText("3 coins × 20% of equity per order each; 60% of equity per order across all coins");
  await expect(warn).toContainText("can go beyond this");
  await expect(warn).not.toContainText("up to");
  expect(seen.sizing.at(-1)?.instrument_ids).toEqual([BTC, ETH, SOL]);

  // Patch D63: a mainnet deploy is one click on the real-money button; no dialog, no phrase, no acknowledgement
  await expect(page.getByTestId("review-position-caps")).toContainText(`${BTC}: 0.02 · ${ETH}: 0.02 · ${SOL}: 0.02`);
  await expect(page.getByPlaceholder("TRADE REAL MONEY ON MAINNET")).toHaveCount(0);
  await expect(page.getByRole("checkbox")).toHaveCount(0);
  const go = page.getByRole("button", { name: "Deploy to MAINNET (real money)" });
  await expect(go).toBeEnabled();
  await go.click();
  await expect.poll(() => seen.deployments.filter((d) => !d.validate_only).length).toBe(1);
  expect(seen.deployments.find((d) => !d.validate_only)).toMatchObject({ instrument_ids: [BTC, ETH, SOL] });
  expect(seen.deployments.find((d) => !d.validate_only)).not.toHaveProperty("confirm_phrase");
  expect(seen.errors).toEqual([]);
});

test("every coin needs its own position cap (own units); they are sent per coin and shown in Review and the card", async ({ page }) => {
  const seen = await setup(page);
  await toTargetStep(page);
  await chooseCoins(page, [ETH]);
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByPlaceholder("e.g. 500").fill("500");
  // no shared position field in multi mode, one input per coin chip
  await expect(page.getByPlaceholder("e.g. 0.02")).toHaveCount(2);
  await expect(page.getByTestId("position-caps")).toContainText("one number cannot suit both");
  const review = page.getByRole("button", { name: "Review →" });
  await expect(review).toBeDisabled();
  await page.getByTestId(`position-cap-${BTC}`).fill("0.02");
  await expect(review).toBeDisabled(); // ETH still has none
  await expect(page.getByText(`Max position quantity of ${ETH} is required`)).toBeVisible();
  await page.getByTestId(`position-cap-${ETH}`).fill("-1");
  await expect(review).toBeDisabled();
  await page.getByTestId(`position-cap-${ETH}`).fill("0.5");
  await expect(review).toBeEnabled();
  await review.click();
  await expect(page.getByTestId("review-position-caps")).toHaveText(`${BTC}: 0.02 · ${ETH}: 0.5`);
  await page.getByRole("button", { name: "Deploy…" }).click();
  await expect(page.getByTestId("confirm-position-caps")).toHaveText(`${BTC}: 0.02 · ${ETH}: 0.5`);
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect.poll(() => seen.deployments.filter((d) => !d.validate_only).length).toBe(1);
  const sent = seen.deployments.find((d) => !d.validate_only)!;
  expect(sent.risk_by_instrument).toEqual({ [BTC]: { max_position_qty: 0.02 }, [ETH]: { max_position_qty: 0.5 } });
  expect(sent.instrument_ids).toEqual([BTC, ETH]);
  expect(seen.errors).toEqual([]);
});

test("a single coin keeps the shared position field and sends no per-coin caps", async ({ page }) => {
  const seen = await setup(page);
  await toTargetStep(page);
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("position-caps")).toHaveCount(0);
  await page.getByPlaceholder("e.g. 500").fill("500");
  await page.getByPlaceholder("e.g. 0.02").fill("0.02");
  await page.getByRole("button", { name: "Review →" }).click();
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect.poll(() => seen.deployments.filter((d) => !d.validate_only).length).toBe(1);
  expect(seen.deployments.find((d) => !d.validate_only)).not.toHaveProperty("risk_by_instrument");
});

test("the exposure text of a fixed quantity lists each coin's own notional and never says up to", async ({ page }) => {
  await setup(page, {
    exposure: { instances: 2, per_instance_percent: null, total_percent: null, per_instance_notional: 2000, total_notional: 2030, per_instrument: [{ instrument_id: BTC, notional: 2000, capped_by: null }, { instrument_id: ETH, notional: 30, capped_by: null }], has_fixed_qty: true, max_order_notional: 500, total_max_order_notional: 1000 },
  });
  await toTargetStep(page);
  await chooseCoins(page, [ETH]);
  await toReview(page);
  const warn = page.getByTestId("multi-exposure-warning");
  await expect(warn).toContainText("same number of coins on every instrument");
  await expect(warn).toContainText("BTCUSDT 2,000 USDT, ETHUSDT 30 USDT");
  await expect(warn).toContainText("About 2,030 USDT notional if every coin enters once.");
  await expect(warn).not.toContainText("up to");
});

test("the deployment card lists each coin's position cap", async ({ page }) => {
  const dep = deployment(A, [BTC, DOGE], { risk_by_instrument: { [BTC]: { max_position_qty: 0.02 }, [DOGE]: { max_position_qty: 5000 } } });
  await setup(page, { active: [dep] });
  await page.goto("/deploy");
  const rows = page.getByTestId("deployment-card").first().getByTestId("deployment-instance");
  await expect(rows.nth(0).getByTestId("instance-position-cap")).toHaveText("0.02");
  await expect(rows.nth(1).getByTestId("instance-position-cap")).toHaveText("5000");
});

test("a degraded deployment shows its instances on the Deploy page and stop says all instances", async ({ page }) => {
  const coins = [BTC, ETH, SOL];
  const dep = deployment(A, coins, {
    node_state: "degraded", deployment_state: "degraded", node_error: `${ETH}: strategy failed to start: claim refused`,
    instances: coins.map((c, i) => ({ instrument_id: c, slot: `S${i}`, nautilus_strategy_id: `GraphStrategy-S${i}`, state: c === ETH ? "error" : "loaded", error: c === ETH ? "strategy failed to start: claim refused" : null, risk_cap: i === 0 ? "engine+code" : "code-only", since: now })),
  });
  const seen = await setup(page, { active: [dep, deployment(B, [DOGE])], positions: [{ position_id: "p1", instrument_id: SOL, side: "LONG", quantity: "2.5" }] });
  await page.goto("/deploy");
  const card = page.getByTestId("deployment-card").first();
  await expect(card).toContainText("3 coins");
  await expect(card).toContainText("degraded 2/3");
  await expect(card.getByTestId("degraded-note")).toContainText("claim refused");
  const rows = card.getByTestId("deployment-instance");
  await expect(rows).toHaveCount(3);
  await expect(rows.nth(0)).toHaveAttribute("data-state", "loaded");
  await expect(rows.nth(1)).toHaveAttribute("data-state", "error");
  await expect(rows.nth(1)).toContainText("claim refused");
  await expect(rows.nth(0)).toContainText("engine+code");
  await expect(rows.nth(2)).toHaveAttribute("data-instrument", SOL);
  await expect(rows.nth(2).getByTestId("instance-position")).toContainText("2.5"); // live position of that coin
  // the single-coin deployment next to it keeps the old card
  await expect(page.getByTestId("deployment-card").nth(1).getByTestId("deployment-instances")).toHaveCount(0);

  await card.getByRole("button", { name: "Stop deployment…" }).click();
  await expect(page.getByTestId("all-instances-note")).toContainText("all 3 instances");
  await page.getByRole("button", { name: "Stop strategy" }).click();
  await expect.poll(() => seen.stops.length).toBe(1);
  expect(seen.stops[0]).toBe(`/deployments/${A}/stop`);
  expect(seen.errors).toEqual([]);
});

test("the Monitor shows one row per deployment with its instances and a degraded state", async ({ page }) => {
  const coins = [BTC, ETH, SOL];
  const dep = deployment(A, coins, {
    node_state: "degraded", deployment_state: "degraded",
    instances: coins.map((c, i) => ({ instrument_id: c, slot: `S${i}`, nautilus_strategy_id: `GraphStrategy-S${i}`, state: c === SOL ? "error" : "loaded", error: c === SOL ? "claim refused" : null, risk_cap: "code-only", since: now })),
  });
  await setup(page, { active: [dep, deployment(B, [DOGE])] });
  await page.goto("/live");
  const rows = page.getByTestId("monitor-deployment");
  await expect(rows).toHaveCount(2);
  const multiRow = rows.filter({ hasText: "3 coins" });
  await expect(multiRow.getByTestId("monitor-coin-count")).toHaveText("3 coins");
  await expect(multiRow).toContainText("degraded 2/3");
  const instances = multiRow.getByTestId("monitor-instance");
  await expect(instances).toHaveCount(3);
  await expect(instances.nth(2)).toHaveAttribute("data-state", "error");
  await expect(instances.nth(2)).toContainText(SOL);
  await expect(instances.nth(0)).toContainText("running");
  // the single-coin row is the old one
  const single = rows.filter({ hasText: DOGE });
  await expect(single.getByTestId("monitor-instances")).toHaveCount(0);
  await expect(single).toContainText("running");
});

test("single engine: the wizard still takes one coin and offers no multi-select", async ({ page }) => {
  await setup(page, { engine: "single" });
  await toTargetStep(page);
  await expect(page.getByRole("button", { name: "Choose coins…" })).toHaveCount(0);
  await expect(page.getByTestId("coin-chip")).toHaveCount(0);
  await expect(page.locator("input.mono").first()).toHaveValue(BTC);
  await page.getByRole("button", { name: "Browse instruments…" }).click();
  await pick(page, ETH).or(page.getByRole("radio", { name: `Select ${ETH}` })).click();
  await expect(page.locator("input.mono").first()).toHaveValue(ETH);
});
