// Patch D78: a recompile on the Deploy page keeps what the owner set. The strategy of a running deployment was
// compiled by an older compiler; the owner presses "Deploy again with other settings…" on its card, Validate answers
// 409 hash_mismatch, and (Patch D83) the wizard saves version 2 by itself. The wizard then holds version 2 with the SAME
// "Deploying again from" reference, coin, limits and every typed input the new version still has; an input that is new, gone
// or changed in kind takes the new default and one plain notice names it. /api and the dashboard are mocked.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const BTC = "BTCUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const F = "ffffffff-ffff-4fff-8fff-ffffffffffff"; // the flatten-only deployment that "Stop & flatten" makes
const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const FAST = { name: "fast", default: 8, min: 2, max: 50, integer: true };
const SLOW = { name: "slow", default: 21, min: 3, max: 200, integer: true };
const strategy = (current: number) => ({ id: STRATEGY_ID, name: "EMA inputs", created_at: now, updated_at: now, current_version: current, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: true });
const versionDoc = (n: number, inputs: unknown[]) => ({
  strategy_id: STRATEGY_ID, version: n, graph: { schema_version: 1, name: "EMA inputs", nodes: [], edges: [] }, graph_sha256: "b".repeat(64), code_sha256: `${n}`.repeat(64),
  compiler_version: n === 1 ? 28 : 29, compile_ok: true, errors: [], warnings: [],
  info: { instrument_id: BTC, interval: "1-MINUTE", warmup_bars: 30, places_orders: true, order_action_nodes: ["market_buy"], inputs },
  created_at: now, note: null,
});
const row = (n: number) => ({ version: n, graph_sha256: "b".repeat(64), code_sha256: `${n}`.repeat(64), compile_ok: true, created_at: now, note: null });

const depA = {
  id: A, strategy_id: STRATEGY_ID, strategy_version: 1, strategy_name: "EMA inputs", code_sha256: "1".repeat(64),
  environment: "demo", instrument_id: BTC, instruments: [BTC], instrument_count: 1,
  risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
  dry_run: true, flatten_only: false, sizing_leverage: 1, inputs: { fast: 5, slow: 21 }, label: "EMA inputs v1 · BTCUSDT · fast=5", places_orders: true, state: "active", created_at: now, stopped_at: null, stop_reason: null,
  slot: "AAAAA", nautilus_strategy_id: "GraphStrategy-AAAAA",
  paused_restart: false, node_state: "loaded", node_error: null, deployment_state: "running",
  instances: [{ instrument_id: BTC, slot: "AAAAA", nautilus_strategy_id: "GraphStrategy-AAAAA", state: "loaded", error: null, risk_cap: "code-only", since: now }],
};

interface Seen { deployments: Record<string, unknown>[]; compiles: Record<string, unknown>[]; stops: Record<string, unknown>[]; errors: string[] }

/** `v2` are the inputs the recompiled version 2 declares; `active` the running deployments. */
async function setup(page: Page, v2: unknown[], active: Record<string, unknown>[]): Promise<Seen> {
  const seen: Seen = { deployments: [], compiles: [], stops: [], errors: [] };
  let recompiled = false;
  page.on("pageerror", (e) => seen.errors.push(e.message));
  await mockApi(page);
  const settings = { ...baseSettings, mode: { ...baseSettings.mode, selected: "demo", running: "demo", running_paper: true } };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/settings") return ok(route, settings);
      if (path === "/strategies") return ok(route, { strategies: [strategy(recompiled ? 2 : 1)] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: recompiled ? [row(2), row(1)] : [row(1)] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, versionDoc(1, [FAST, SLOW]));
      if (path === `/strategies/${STRATEGY_ID}/versions/2`) return ok(route, versionDoc(2, v2));
      if (path === "/deployments") {
        return ok(route, {
          engine: "multi", current: active[0] ?? null, active,
          node: { available: true, age_seconds: 1, engine: "multi", mode: "DATA + ACCOUNT", environment: "demo", key_pairs: { demo: true }, supervisor: { state: "running", restarts: 0 }, deployment: { state: "loaded" } },
          history: [], mainnet_confirm_phrase_required: true,
        });
      }
    }
    if (req.method() === "POST" && path === `/strategies/${STRATEGY_ID}/compile`) {
      seen.compiles.push(req.postDataJSON() as Record<string, unknown>);
      recompiled = true;
      return ok(route, { strategy_id: STRATEGY_ID, version: 2, persisted: true, new_version: true, created: true, from_version: 1 });
    }
    if (req.method() === "POST" && /^\/deployments\/[^/]+\/stop$/.test(path)) {
      const body = req.postDataJSON() as Record<string, unknown>;
      seen.stops.push(body);
      const was = { ...active[0] };
      if (body.flatten === true) {
        // the real answer of a flatten: the strategy is swapped for a flatten-only one (no node restart); it is still on the card
        const flat = { ...was, id: F, flatten_only: true };
        active[0] = flat;
        return ok(route, { stopped: false, flattening: true, deployment: flat, open_positions: { count: 0, positions: [] }, note: "the node swaps the strategy for a flatten-only one (no node restart), closes the positions and enters nothing; stop it once they are flat" });
      }
      active.length = 0; // the card is gone; the coin is free
      return ok(route, { stopped: true, stop_id: "stop-1", was_active: was, note: "the node removes this strategy only (no node restart)" });
    }
    if (req.method() === "POST" && path === "/deployments/sizing") return ok(route, { sizing_warnings: [], sizing_summary: null });
    if (req.method() === "POST" && path === "/deployments") {
      const body = req.postDataJSON() as Record<string, unknown>;
      seen.deployments.push(body);
      if (body.version === 1) {
        // the stored compile of version 1 is from compiler 28: a fresh compile no longer matches it
        return ok(route, { error: "hash_mismatch", message: "This version was stored by an older compiler (28); the lab now uses compiler 29. Compile the version again, then deploy.", stored_compiler_version: 28, compiler_version: 29, deployed_before: true, remedy: "new_version" }, 409);
      }
      return ok(route, { validated: true, written: !body.validate_only, orders_enabled: !body.dry_run, note: "ok", confirm_phrase_required: false });
    }
    return route.fallback();
  });
  await page.route("**/monitor/api/**", (route) => ok(route, {}));
  await page.routeWebSocket(/\/monitor\/ws$/, () => undefined);
  return seen;
}

async function chooseSol(page: Page) {
  await page.getByRole("button", { name: "Choose coins…" }).click();
  await page.getByRole("checkbox", { name: `Select ${SOL}` }).check();
  await page.getByRole("button", { name: "Done" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
}

/** Validate meets the old compiler: the wizard saves version 2 by itself and checks it (Patch D83). */
async function validateAndRecompile(page: Page) {
  await page.getByRole("button", { name: "Validate (deploys nothing)" }).click();
  await expect(page.getByTestId("compiled-note")).toContainText("saved as version 2");
}

/** The same, when an input goes back to its default: the wizard stops and says so (Patch D83). */
async function validateAndStop(page: Page) {
  await page.getByRole("button", { name: "Validate (deploys nothing)" }).click();
  await expect(page.getByTestId("compile-stopped")).toContainText("saved as version 2, but these inputs went back to their defaults");
}

/** From the running card to the recompiled version 2: returns once the wizard is back on the inputs step. */
async function recompileFromTheCard(page: Page, recompile = validateAndRecompile) {
  await page.goto("/deploy");
  await page.getByTestId("deployment-card").getByTestId("deploy-again").click();
  await chooseSol(page);
  await expect(page.getByTestId("input-fast")).toHaveValue("5");
  await page.getByTestId("input-slow").fill("30");
  await page.getByPlaceholder("e.g. 0.02").fill("1");
  await page.getByRole("button", { name: "Review →" }).click();
  await recompile(page);
  await page.getByRole("button", { name: "← Back" }).click(); // Review -> the inputs and limits step
}

test("a recompile from Deploy again keeps the reference, the coin, the limits and the typed inputs, and Deploy sends them for version 2", async ({ page }) => {
  const seen = await setup(page, [FAST, SLOW], [depA]);
  await recompileFromTheCard(page);
  expect(seen.compiles).toEqual([{ version: 1, as_new_version: true }]);
  await expect(page.getByTestId("input-reference-note")).toContainText("EMA inputs v1 · BTCUSDT · fast=5");
  await expect(page.getByTestId("input-fast")).toHaveValue("5");
  await expect(page.getByTestId("input-slow")).toHaveValue("30");
  await expect(page.getByTestId("input-running-fast")).toHaveText("running: 5");
  await expect(page.getByTestId("inputs-reset-notice")).toHaveCount(0); // nothing was reset: no notice
  await expect(page.getByPlaceholder("e.g. 500")).toHaveValue("500");
  await expect(page.getByPlaceholder("e.g. 0.02")).toHaveValue("1");
  await page.getByRole("button", { name: "Review →" }).click();
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect.poll(() => seen.deployments.filter((d) => !d.validate_only).length).toBe(1);
  const sent = seen.deployments.find((d) => !d.validate_only)!;
  expect(sent).toMatchObject({ strategy_id: STRATEGY_ID, version: 2, instrument_id: SOL, dry_run: true, inputs: { fast: 5, slow: 30 }, risk: { max_order_notional: 500, max_position_qty: 1 } });
  expect(sent).not.toHaveProperty("instrument_ids");
  expect(seen.errors).toEqual([]);
});

test("a recompile whose new version changed the inputs puts only those back to the default and names them", async ({ page }) => {
  // version 2: fast as before; slow is no longer a whole number; mid is new
  const seen = await setup(page, [FAST, { ...SLOW, integer: false }, { name: "mid", default: 1.5, min: 0, max: 9, integer: false }], [depA]);
  await recompileFromTheCard(page, validateAndStop);
  await expect(page.getByTestId("input-fast")).toHaveValue("5");
  await expect(page.getByTestId("input-slow")).toHaveValue("21");
  await expect(page.getByTestId("input-mid")).toHaveValue("1.5");
  await expect(page.getByTestId("inputs-reset-notice")).toHaveText("Inputs that are new, gone, changed or not valid are back at their defaults: slow, mid. Check them before you deploy.");
  await expect(page.getByTestId("input-reference-note")).toContainText("fast=5"); // the reference stays
  await expect(page.getByPlaceholder("e.g. 0.02")).toHaveValue("1");
  // picking by hand resets as before: the notice goes with the pick
  await page.getByRole("button", { name: "← Back" }).click();
  await page.getByRole("button", { name: "← Back" }).click();
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.getByTestId("inputs-reset-notice")).toHaveCount(0);
  expect(seen.errors).toEqual([]);
});

test("the plain wizard keeps the typed inputs and the coin over a recompile", async ({ page }) => {
  const seen = await setup(page, [FAST, SLOW], []);
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: `Remove ${BTC}` }).click(); // the strategy's own coin; the owner trades SOL
  await page.getByRole("button", { name: "Choose coins…" }).click();
  await page.getByRole("checkbox", { name: `Select ${SOL}` }).check();
  await page.getByRole("button", { name: "Done" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByTestId("input-fast").fill("5");
  await page.getByPlaceholder("e.g. 500").fill("300");
  await page.getByPlaceholder("e.g. 0.02").fill("2");
  await page.getByRole("button", { name: "Review →" }).click();
  await validateAndRecompile(page);
  await page.getByRole("button", { name: "← Back" }).click();
  await expect(page.getByTestId("input-fast")).toHaveValue("5");
  await expect(page.getByTestId("input-slow")).toHaveValue("21");
  await expect(page.getByTestId("input-reference-note")).toHaveCount(0); // there was no reference
  await expect(page.getByTestId("inputs-reset-notice")).toHaveCount(0);
  await expect(page.getByPlaceholder("e.g. 500")).toHaveValue("300");
  await page.getByRole("button", { name: "Review →" }).click();
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect.poll(() => seen.deployments.filter((d) => !d.validate_only).length).toBe(1);
  expect(seen.deployments.find((d) => !d.validate_only)).toMatchObject({ version: 2, instrument_id: SOL, inputs: { fast: 5, slow: 21 }, risk: { max_order_notional: 300, max_position_qty: 2 } });
  expect(seen.errors).toEqual([]);
});

test("the usual order: Deploy again, stop the card, then the same coin, Validate, Recompile, check, Deploy", async ({ page }) => {
  const seen = await setup(page, [FAST, SLOW], [{ ...depA }]);
  await page.goto("/deploy");
  await page.getByTestId("deployment-card").getByTestId("deploy-again").click();
  // the running deployment holds its coin: it is refused and Next stays disabled
  await page.getByRole("button", { name: "Choose coins…" }).click();
  await page.getByRole("checkbox", { name: `Select ${BTC}` }).check();
  await page.getByRole("button", { name: "Done" }).click();
  await expect(page.getByTestId("coin-conflict-alert")).toContainText(A.slice(0, 8));
  await expect(page.getByRole("button", { name: "Next →" })).toBeDisabled();
  // stop it on its card, with the wizard still open
  await page.getByTestId("deployment-card").getByRole("button", { name: "Stop deployment…" }).click();
  await page.getByRole("button", { name: "Stop strategy" }).click();
  await expect(page.getByTestId("deployment-card")).toHaveCount(0);
  expect(seen.stops).toHaveLength(1);
  await expect(page.getByTestId("again-note")).toContainText("EMA inputs v1 · BTCUSDT · fast=5"); // the wizard kept its note
  await expect(page.getByTestId("coin-conflict-alert")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Next →" })).toBeEnabled(); // the same coin is accepted now
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("input-fast")).toHaveValue("5");
  await expect(page.getByTestId("input-reference-note")).toContainText("fast=5");
  await page.getByPlaceholder("e.g. 0.02").fill("1");
  await page.getByRole("button", { name: "Review →" }).click();
  await validateAndRecompile(page);
  await page.getByRole("button", { name: "← Back" }).click();
  await expect(page.getByTestId("input-fast")).toHaveValue("5");
  await expect(page.getByTestId("input-reference-note")).toContainText("fast=5");
  await expect(page.getByTestId("inputs-reset-notice")).toHaveCount(0);
  await page.getByRole("button", { name: "Review →" }).click();
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect.poll(() => seen.deployments.filter((d) => !d.validate_only).length).toBe(1);
  expect(seen.deployments.find((d) => !d.validate_only)).toMatchObject({ version: 2, instrument_id: BTC, dry_run: true, inputs: { fast: 5, slow: 21 }, risk: { max_order_notional: 500, max_position_qty: 1 } });
  expect(seen.errors).toEqual([]);
});

test("a version picked by hand clears the reset notice", async ({ page }) => {
  const seen = await setup(page, [FAST, { ...SLOW, integer: false }], []);
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByTestId("input-fast").fill("5");
  await page.getByPlaceholder("e.g. 500").fill("300");
  await page.getByPlaceholder("e.g. 0.02").fill("2");
  await page.getByRole("button", { name: "Review →" }).click();
  await validateAndStop(page);
  await page.getByRole("button", { name: "← Back" }).click();
  await expect(page.getByTestId("inputs-reset-notice")).toContainText("slow");
  await page.getByRole("button", { name: "← Back" }).click();
  await page.getByRole("button", { name: "← Back" }).click();
  await page.locator("select.select").nth(1).selectOption("1"); // the VERSION, not the strategy
  await expect(page.locator("select.select").nth(1)).toHaveValue("1");
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("input-fast")).toHaveValue("8"); // back at the defaults, as on main
  await expect(page.getByTestId("inputs-reset-notice")).toHaveCount(0);
  expect(seen.errors).toEqual([]);
});

test("the order with Stop & flatten first (an order-placing deployment): flatten, stop, same coin, Validate, Recompile, check, Deploy", async ({ page }) => {
  const seen = await setup(page, [FAST, SLOW], [{ ...depA, dry_run: false }]);
  await page.goto("/deploy");
  await page.getByTestId("deployment-card").getByTestId("deploy-again").click();
  await page.getByTestId("deployment-card").getByRole("button", { name: "Stop & flatten…" }).click();
  await page.getByRole("button", { name: "Flatten positions now" }).click();
  // the card stays (flatten-only now), so does the wizard with its note and fast=5
  await expect(page.getByTestId("again-note")).toContainText("fast=5");
  await page.getByTestId("deployment-card").getByRole("button", { name: "Stop deployment…" }).click();
  await page.getByRole("button", { name: "Stop strategy" }).click();
  await expect(page.getByTestId("deployment-card")).toHaveCount(0);
  expect(seen.stops.map((b) => b.flatten)).toEqual([true, false]);
  await page.getByRole("button", { name: "Choose coins…" }).click();
  await page.getByRole("checkbox", { name: `Select ${BTC}` }).check();
  await page.getByRole("button", { name: "Done" }).click();
  await expect(page.getByRole("button", { name: "Next →" })).toBeEnabled();
  await page.getByRole("button", { name: "Next →" }).click();
  await expect(page.getByTestId("input-fast")).toHaveValue("5");
  await page.getByPlaceholder("e.g. 0.02").fill("1"); // the per-coin position limit is not copied: typed again
  await page.getByRole("button", { name: "Review →" }).click();
  await validateAndRecompile(page);
  await page.getByRole("button", { name: "← Back" }).click();
  await expect(page.getByTestId("input-fast")).toHaveValue("5");
  await page.getByRole("button", { name: "Review →" }).click();
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: "Deploy and enable orders" }).click(); // an order-placing deployment asks once more
  await expect.poll(() => seen.deployments.filter((d) => !d.validate_only).length).toBe(1);
  expect(seen.deployments.find((d) => !d.validate_only)).toMatchObject({ version: 2, instrument_id: BTC, dry_run: false, inputs: { fast: 5, slow: 21 }, risk: { max_position_qty: 1 } });
  expect(seen.errors).toEqual([]);
});
