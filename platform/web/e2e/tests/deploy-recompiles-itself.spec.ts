// Patch D83: a version stored by an older compiler. Validate, the size check and Deploy are answered `409 hash_mismatch`; the
// wizard compiles the version again by itself, asks Validate (or the size check) once more, and never deploys by itself. /api and
// the dashboard are mocked.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";
import { newWorld, setupTwoNodes, toTargetStep, version as twoNodeVersion } from "../two-nodes.ts";

const now = 1_800_000_000;
const BTC = "BTCUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
const FAST = { name: "fast", default: 8, min: 2, max: 50, integer: true };
const OTHER = "22222222-2222-4222-8222-222222222222"; // a second strategy
const CARD = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";

interface Options {
  /** the version was deployed before: the new compile is saved as version 3 */
  deployed?: boolean;
  /** which requests meet the old compiler */
  refuse?: { validate?: boolean; deploy?: boolean; sizing?: boolean };
  /** still refused after the recompile */
  stillRefused?: boolean;
  /** the inputs of the recompiled version */
  newInputs?: unknown[];
  /** answers of the compile route, one per call; after the last one it succeeds */
  compileAnswers?: { status: number; body: unknown }[];
  /** holds the compile answer back until the test releases it */
  hold?: Promise<void>;
  holdValidate?: Promise<void>;
  holdSizing?: Promise<void>;
  /** the stored versions are 1..count (2 when not given); `from` is the one with the old compiler (1 when not given) */
  count?: number;
  from?: number;
  /** a running deployment's card ("Deploy again"): its strategy and version; `copy` holds or fails the loading of the copy */
  card?: { strategy: string; version: number; copy?: Promise<void>; fails?: boolean; loads?: { wait: Promise<void>; fails?: boolean }[] };
}

interface Seen {
  deployments: Record<string, unknown>[];
  sizing: Record<string, unknown>[];
  compiles: Record<string, unknown>[];
  errors: string[];
}

const row = (n: number, sha: string) => ({ version: n, graph_sha256: "b".repeat(64), code_sha256: sha, compile_ok: true, created_at: now, note: null });

async function setup(page: Page, o: Options = {}): Promise<Seen> {
  const seen: Seen = { deployments: [], sizing: [], compiles: [], errors: [] };
  const refuse = o.refuse ?? { validate: true, deploy: true };
  const from = o.from ?? 1;
  const count = o.count ?? 2;
  const to = o.deployed ? (o.count ? count + 1 : 3) : from;
  let compiled = false;
  const sha = (n: number) => (compiled && n === to ? "c" : `${n}`).repeat(64);
  const versionDoc = (n: number) => ({
    strategy_id: STRATEGY_ID, version: n, graph: { schema_version: 1, name: "EMA", nodes: [], edges: [] }, graph_sha256: "b".repeat(64), code_sha256: sha(n),
    compiler_version: compiled && n === to ? 30 : 28, compile_ok: true, errors: [], warnings: [],
    info: { instrument_id: BTC, interval: "1-MINUTE", warmup_bars: 30, places_orders: true, order_action_nodes: ["market_buy"], inputs: compiled && n === to && o.newInputs ? o.newInputs : [FAST] },
    created_at: now, note: null,
  });
  const old = (n: unknown) => (n === from && !(compiled && from === to && !o.stillRefused)) || (n === to && from !== to && !!o.stillRefused);
  // after a recompile in place the real API answers with the compiler in use as the stored number
  const refusal = () => {
    const stored = compiled && !o.deployed ? 30 : 28;
    return { error: "hash_mismatch", message: "refused", stored_compiler_version: stored, compiler_version: 30, deployed_before: !!o.deployed, remedy: o.deployed ? "new_version" : "recompile" };
  };
  const card = o.card && {
    id: CARD, strategy_id: o.card.strategy, strategy_version: o.card.version, strategy_name: "EMA", code_sha256: "1".repeat(64),
    environment: "demo", instrument_id: BTC, instruments: [BTC], instrument_count: 1,
    risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
    dry_run: true, flatten_only: false, sizing_leverage: 1, inputs: { fast: 7 }, label: "EMA card", places_orders: true, state: "active", created_at: now, stopped_at: null, stop_reason: null,
    slot: "AAAAA", nautilus_strategy_id: "GraphStrategy-AAAAA", paused_restart: false, node_state: "loaded", node_error: null, deployment_state: "running",
    instances: [{ instrument_id: BTC, slot: "AAAAA", nautilus_strategy_id: "GraphStrategy-AAAAA", state: "loaded", error: null, risk_cap: "code-only", since: now }],
  };
  page.on("pageerror", (e) => seen.errors.push(e.message));
  await mockApi(page);
  const settings = { ...baseSettings, mode: { ...baseSettings.mode, selected: "demo", running: "demo", running_paper: true } };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      // version 2 is a current one; version 1 is the old one; version 3 is the new compile of a deployed version 1
      const stored = Array.from({ length: count }, (_, i) => count - i);
      const numbers = compiled && o.deployed ? [to, ...stored] : stored;
      if (o.card && path === `/strategies/${o.card.strategy}/versions/${o.card.version}`) {
        const load = o.card.loads?.shift(); // one per request, in order
        await (load?.wait ?? o.card.copy);
        if (o.card.fails || load?.fails) return ok(route, { error: "boom", message: "boom" }, 500);
        return ok(route, { ...versionDoc(o.card.version), strategy_id: o.card.strategy });
      }
      if (path === `/strategies/${OTHER}/versions`) return ok(route, { versions: [row(7, "7".repeat(64))] });
      if (path === "/settings") return ok(route, settings);
      const strategy = { id: STRATEGY_ID, name: "EMA", created_at: now, updated_at: now, current_version: numbers[0], compile_ok: true, code_sha256: sha(numbers[0]), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: true };
      if (path === "/strategies") return ok(route, { strategies: [strategy, { ...strategy, id: OTHER, name: "Other", current_version: 7 }] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: numbers.map((n) => row(n, sha(n))) });
      const m = /\/versions\/(\d+)$/.exec(path);
      if (m) return ok(route, versionDoc(Number(m[1])));
      if (path === "/deployments") {
        return ok(route, {
          engine: "multi", current: card ?? null, active: card ? [card] : [], history: [],
          node: { available: true, age_seconds: 1, engine: "multi", mode: "DATA + ACCOUNT", environment: "demo", key_pairs: { demo: true }, supervisor: { state: "running", restarts: 0 }, deployment: null },
        });
      }
    }
    // of either strategy: a compile that should not happen must be counted
    if (req.method() === "POST" && /^\/strategies\/[^/]+\/compile$/.test(path)) {
      seen.compiles.push(req.postDataJSON() as Record<string, unknown>);
      const answer = o.compileAnswers?.[seen.compiles.length - 1];
      if (answer) return ok(route, answer.body, answer.status);
      await o.hold;
      compiled = true;
      return ok(route, { ok: true, strategy_id: STRATEGY_ID, version: to, persisted: true, ...(o.deployed ? { new_version: true, created: true, from_version: 1 } : {}) });
    }
    if (req.method() === "POST" && path === "/deployments/sizing") {
      const body = req.postDataJSON() as Record<string, unknown>;
      seen.sizing.push(body);
      const refused = !!refuse.sizing && old(body.version);
      await o.holdSizing;
      return refused ? ok(route, refusal(), 409) : ok(route, { sizing_warnings: [], sizing_summary: null });
    }
    if (req.method() === "POST" && path === "/deployments") {
      const body = req.postDataJSON() as Record<string, unknown>;
      seen.deployments.push(body);
      const refused = (body.validate_only ? refuse.validate : refuse.deploy) && old(body.version);
      if (body.validate_only) await o.holdValidate;
      if (refused) return ok(route, refusal(), 409);
      return ok(route, { validated: true, written: !body.validate_only, orders_enabled: !body.dry_run, note: "published" });
    }
    return route.fallback();
  });
  await page.route("**/monitor/api/**", (route) => ok(route, {}));
  await page.routeWebSocket(/\/monitor\/ws$/, () => undefined);
  return seen;
}

/** The wizard on the Review step with version 1 (the old one), the coin BTC and a typed input. */
async function toReview(page: Page, from = 1, newest = 2, coin = BTC) {
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.locator("select.select").nth(1)).toHaveValue(String(newest));
  await page.locator("select.select").nth(1).selectOption(String(from));
  await page.getByRole("button", { name: "Next →" }).click();
  if (coin !== BTC) {
    await page.getByRole("button", { name: `Remove ${BTC}` }).click();
    await page.getByRole("button", { name: "Choose coins…" }).click();
    await page.getByRole("checkbox", { name: `Select ${coin}` }).check();
    await page.getByRole("button", { name: "Done" }).click();
  }
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByTestId("input-fast").fill("5");
  await page.getByPlaceholder("e.g. 500").fill("300");
  await page.getByPlaceholder("e.g. 0.02").fill("2");
  await page.getByRole("button", { name: "Review →" }).click();
}

const validate = (page: Page) => page.getByRole("button", { name: "Validate (deploys nothing)" }).click();
const real = (seen: Seen) => seen.deployments.filter((d) => !d.validate_only);
const checks = (seen: Seen) => seen.deployments.filter((d) => d.validate_only);
const validated = (page: Page) => page.getByText("against the node status and key gates");

for (const deployed of [false, true]) {
  test(`Validate recompiles by itself (${deployed ? "deployed before: new version" : "never deployed: in place"}), checks again and Deploy sends that version`, async ({ page }) => {
    const seen = await setup(page, { deployed });
    const to = deployed ? 3 : 1;
    await toReview(page);
    await validate(page);
    await expect(validated(page)).toBeVisible();
    await expect(page.getByTestId("compiled-note")).toHaveText(
      `Version 1 was stored by an older compiler (28). It was compiled again with the current one (30)${deployed ? " and saved as version 3; version 1 stays as it was" : ""}. The strategy blocks are unchanged; the generated code is new. Nothing was deployed by this. Check the summary and deploy.`,
    );
    await expect(page.getByTestId("compile-stopped")).toHaveCount(0);
    expect(seen.compiles).toEqual([{ version: 1, as_new_version: true }]);
    expect(checks(seen).map((d) => d.version)).toEqual([1, to]);
    expect(checks(seen)[1]).toMatchObject({ code_sha256: "c".repeat(64), instrument_id: BTC, inputs: { fast: 5 }, risk: { max_order_notional: 300, max_position_qty: 2 } });
    expect(real(seen)).toHaveLength(0);
    await page.getByRole("button", { name: "Deploy…" }).click();
    await expect(page.getByRole("dialog")).toContainText(`EMA v${to}`);
    await page.getByRole("button", { name: "Deploy", exact: true }).click();
    await expect(page.getByText(`Version ${to}: published`)).toBeVisible();
    expect(real(seen)).toHaveLength(1);
    expect(real(seen)[0]).toMatchObject({ version: to, code_sha256: "c".repeat(64), inputs: { fast: 5 } });
    expect(seen.compiles).toHaveLength(1);
    // the note is gone after the deploy, also for the same version
    for (let i = 0; i < 2; i++) await page.getByRole("button", { name: "Next →" }).click();
    await page.getByRole("button", { name: "Review →" }).click();
    await expect(page.getByRole("button", { name: "Validate (deploys nothing)" })).toBeVisible();
    await expect(page.getByTestId("compiled-note")).toHaveCount(0);
    expect(seen.errors).toEqual([]);
  });
}

test("Deploy itself meets the old compiler: it recompiles, returns to Review and deploys nothing until Deploy is pressed again", async ({ page }) => {
  const seen = await setup(page, { deployed: true });
  await toReview(page);
  await page.getByRole("button", { name: "Deploy…" }).click();
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect(page.getByTestId("compiled-note")).toContainText("saved as version 3");
  await expect(validated(page)).toBeVisible();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(real(seen).map((d) => d.version)).toEqual([1]); // the refused one; nothing was sent again
  expect(checks(seen).map((d) => d.version)).toEqual([3]);
  expect(seen.compiles).toHaveLength(1);
  await page.getByRole("button", { name: "Deploy…" }).click();
  await expect(page.getByRole("dialog")).toContainText("EMA v3");
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect.poll(() => real(seen).length).toBe(2);
  expect(real(seen)[1]).toMatchObject({ version: 3 });
  expect(seen.errors).toEqual([]);
});

test("still refused after the recompile: the alert with the button, and no second compile", async ({ page }) => {
  const seen = await setup(page, { stillRefused: true });
  await toReview(page);
  await validate(page);
  await expect(page.getByTestId("compile-stopped")).toHaveText("The stored code of version 1 is not what the lab's compiler (30) makes now. It was already tried once, and the version is still refused. Nothing was deployed.");
  await expect(page.getByRole("button", { name: "Recompile", exact: true })).toBeEnabled();
  await expect(page.getByTestId("compiled-note")).toHaveCount(0);
  await expect(validated(page)).toHaveCount(0);
  expect(seen.compiles).toHaveLength(1);
  expect(checks(seen)).toHaveLength(2);
  expect(real(seen)).toHaveLength(0);
  expect(seen.errors).toEqual([]);
});

test("an input that goes back to its default stops: named, not checked again, no button", async ({ page }) => {
  const seen = await setup(page, { deployed: true, newInputs: [{ ...FAST, integer: false }] });
  await toReview(page);
  await validate(page);
  await expect(page.getByTestId("compile-stopped")).toContainText("saved as version 3, but these inputs went back to their defaults: fast.");
  await expect(page.getByTestId("review-inputs")).toContainText("$fast = 8");
  await expect(page.getByRole("button", { name: /^Recompile/ })).toHaveCount(0);
  await expect(validated(page)).toHaveCount(0);
  expect(checks(seen)).toHaveLength(1);
  expect(real(seen)).toHaveLength(0);
  expect(seen.errors).toEqual([]);
});

test("a failed recompile stops with its message; the button still works", async ({ page }) => {
  const seen = await setup(page, { compileAnswers: [{ status: 409, body: { error: "version_limit", message: "the strategy holds 200 versions" } }] });
  await toReview(page);
  await validate(page);
  await expect(page.getByTestId("compile-stopped")).toContainText("Compiling it again did not finish: the strategy holds 200 versions. Nothing was deployed.");
  expect(checks(seen)).toHaveLength(1);
  expect(seen.compiles).toHaveLength(1);
  await page.getByRole("button", { name: "Recompile", exact: true }).click();
  await expect(page.getByTestId("compiled-note")).toBeVisible();
  await expect(page.getByTestId("compile-stopped")).toHaveCount(0);
  expect(seen.compiles).toHaveLength(2);
  expect(checks(seen)).toHaveLength(1); // the button only compiles, as before
  expect(real(seen)).toHaveLength(0);
  expect(seen.errors).toEqual([]);
});

test("a compile that no longer works (answered 200) stops with the compiler's message", async ({ page }) => {
  const seen = await setup(page, { compileAnswers: [{ status: 200, body: { ok: false, version: 1, persisted: true, errors: [{ message: "no bars block" }] } }] });
  await toReview(page);
  await validate(page);
  await expect(page.getByTestId("compile-stopped")).toContainText("Compiling it again did not finish: no bars block.");
  expect(checks(seen)).toHaveLength(1);
  expect(seen.errors).toEqual([]);
});

test("the size check meets the old compiler: one recompile, the size check again, nothing validated or deployed", async ({ page }) => {
  const seen = await setup(page, { refuse: { sizing: true } });
  await toReview(page);
  await expect(page.getByTestId("compiled-note")).toContainText("compiled again with the current one (30)");
  await expect.poll(() => seen.sizing.length).toBe(2);
  expect(seen.sizing[1]).toMatchObject({ version: 1, code_sha256: "c".repeat(64), inputs: { fast: 5 } });
  expect(seen.compiles).toHaveLength(1);
  expect(seen.deployments).toHaveLength(0);
  expect(seen.errors).toEqual([]);
});

test("the size check is still refused after the recompile: no second compile", async ({ page }) => {
  const seen = await setup(page, { refuse: { sizing: true }, stillRefused: true });
  await toReview(page);
  await expect(page.getByTestId("compile-stopped")).toContainText("still refused");
  await expect(page.getByTestId("compiled-note")).toHaveCount(0);
  expect(seen.compiles).toHaveLength(1);
  expect(seen.sizing).toHaveLength(2);
  expect(seen.deployments).toHaveLength(0);
  expect(seen.errors).toEqual([]);
});

test("every coin removed while the recompile runs: it stops and does not put the coin back", async ({ page }) => {
  let release = () => {};
  const seen = await setup(page, { hold: new Promise<void>((r) => (release = r)) });
  await toReview(page);
  await validate(page);
  await expect.poll(() => seen.compiles.length).toBe(1);
  for (let i = 0; i < 2; i++) await page.getByRole("button", { name: "← Back" }).click();
  await page.getByRole("button", { name: `Remove ${BTC}` }).click();
  const reloaded = page.waitForResponse((r) => r.url().endsWith(`/strategies/${STRATEGY_ID}/versions/1`));
  release();
  await reloaded;
  await page.waitForTimeout(300); // the wizard takes the answer
  await expect(page.getByTestId("coin-chips")).toContainText("no coin chosen");
  await expect(page.getByRole("button", { name: "Next →" })).toBeDisabled();
  expect(checks(seen)).toHaveLength(1);
  expect(real(seen)).toHaveLength(0);
  expect(seen.errors).toEqual([]);
});

test("another version picked while the recompile runs: the late answer changes nothing", async ({ page }) => {
  let release = () => {};
  const seen = await setup(page, { hold: new Promise<void>((r) => (release = r)) });
  await toReview(page);
  await validate(page);
  await expect.poll(() => seen.compiles.length).toBe(1);
  for (let i = 0; i < 3; i++) await page.getByRole("button", { name: "← Back" }).click();
  await page.locator("select.select").nth(1).selectOption("2");
  release();
  await expect(page.getByText("You picked something else while version 1 was being compiled again. Nothing was deployed.")).toBeVisible();
  await expect(page.locator("select.select").nth(1)).toHaveValue("2");
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByPlaceholder("e.g. 500").fill("300");
  await page.getByRole("button", { name: "Review →" }).click();
  await expect(page.getByTestId("compiled-note")).toHaveCount(0);
  await expect(page.getByTestId("compile-stopped")).toHaveCount(0);
  expect(checks(seen)).toHaveLength(1);
  expect(real(seen)).toHaveLength(0);
  expect(seen.errors).toEqual([]);
});

test("the coin changed while the recompile runs: it stops and does not check again", async ({ page }) => {
  let release = () => {};
  const seen = await setup(page, { hold: new Promise<void>((r) => (release = r)) });
  await toReview(page);
  await validate(page);
  await expect.poll(() => seen.compiles.length).toBe(1);
  for (let i = 0; i < 2; i++) await page.getByRole("button", { name: "← Back" }).click();
  await page.getByRole("button", { name: `Remove ${BTC}` }).click();
  await page.getByRole("button", { name: "Choose coins…" }).click();
  await page.getByRole("checkbox", { name: `Select ${SOL}` }).check();
  await page.getByRole("button", { name: "Done" }).click();
  release();
  await expect(page.getByTestId("coin-chip")).toHaveAttribute("data-coin", SOL);
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Review →" }).click();
  await expect(page.getByTestId("compile-stopped")).toContainText("the coins are not the same as before");
  await expect(page.getByTestId("review-instruments")).toHaveText(SOL);
  expect(checks(seen)).toHaveLength(1);
  expect(real(seen)).toHaveLength(0);
  expect(seen.errors).toEqual([]);
});

// ------------------------------------------------------------------------------------------------ review round 1

/** A promise the test resolves when it wants the held answer to be sent. */
function gate(): { wait: Promise<void>; open: () => void } {
  let open = () => {};
  const wait = new Promise<void>((r) => (open = r));
  return { wait, open };
}

const back = async (page: Page, times: number) => {
  for (let i = 0; i < times; i++) await page.getByRole("button", { name: "← Back" }).click();
};
const answered = (page: Page, end: string) => page.waitForResponse((r) => r.url().endsWith(end));
const settle = (page: Page) => page.waitForTimeout(400); // the wizard takes an answer (nothing to see when it rightly ignores it)

for (const step of ["validate", "size check", "deploy"] as const) {
  test(`200 versions, met by ${step}: nothing is compiled until the owner presses the button`, async ({ page }) => {
    const seen = await setup(page, { deployed: true, count: 200, from: 200, refuse: { validate: true, deploy: true, sizing: step === "size check" } });
    await toReview(page, 200, 200);
    if (step === "validate") await validate(page);
    if (step === "deploy") {
      await page.getByRole("button", { name: "Deploy…" }).click();
      await page.getByRole("button", { name: "Deploy", exact: true }).click();
    }
    await expect(page.getByTestId("compile-stopped")).toHaveText(
      "Version 200 was stored by an older compiler (28). The lab now uses compiler 30. This strategy already has 200 versions. Saving one more can delete its oldest version that was never deployed. Press the button to do it anyway. Nothing was deployed.",
    );
    await expect(page.getByRole("dialog")).toHaveCount(0);
    expect(seen.compiles).toHaveLength(0);
    await page.getByRole("button", { name: "Recompile as a new version" }).click();
    await expect(page.getByTestId("compiled-note")).toContainText("saved as version 201");
    expect(seen.compiles).toEqual([{ version: 200, as_new_version: true }]);
    expect(real(seen)).toHaveLength(step === "deploy" ? 1 : 0); // only the refused one
    expect(seen.errors).toEqual([]);
  });
}

test("199 versions: one more fits, so it is compiled by itself", async ({ page }) => {
  const seen = await setup(page, { deployed: true, count: 199, from: 199 });
  await toReview(page, 199, 199);
  await validate(page);
  await expect(page.getByTestId("compiled-note")).toContainText("saved as version 200");
  expect(seen.compiles).toHaveLength(1);
  expect(seen.errors).toEqual([]);
});

for (const other of [false, true]) {
  const which = other ? "another" : "the same";
  const strategy = other ? OTHER : STRATEGY_ID;
  const version = other ? 7 : 6; // not the version the wizard loads by itself

  /** The wizard holds what "Deploy again" copied, and nothing of the late answer. */
  async function copied(page: Page, seen: Seen) {
    await expect(page.getByTestId("again-note")).toBeVisible();
    await settle(page);
    await back(page, 1);
    await expect(page.locator("select.select").first()).toHaveValue(strategy);
    await expect(page.locator("select.select").nth(1)).toHaveValue(String(version));
    await expect(page.getByTestId("compiled-note")).toHaveCount(0);
    expect(checks(seen).map((d) => d.version)).toEqual([1]);
    expect(real(seen)).toHaveLength(0);
    expect(seen.errors).toEqual([]);
  }

  test(`"Deploy again" (${which} strategy) and Validate while the copy loads, refused before it is there: nothing is compiled`, async ({ page }) => {
    const copy = gate();
    const seen = await setup(page, { deployed: true, count: 7, card: { strategy, version, copy: copy.wait } });
    await toReview(page, 1, 7, SOL);
    await page.getByTestId("deploy-again").click();
    await validate(page);
    await expect(page.getByText("You picked something else, so version 1 was not compiled again. Nothing was deployed.")).toBeVisible();
    copy.open();
    await copied(page, seen);
    expect(seen.compiles).toHaveLength(0);
  });

  test(`"Deploy again" (${which} strategy) and Validate while the copy loads, refused after it is there: nothing is compiled`, async ({ page }) => {
    const copy = gate();
    const answer = gate();
    const seen = await setup(page, { deployed: true, count: 7, holdValidate: answer.wait, card: { strategy, version, copy: copy.wait } });
    await toReview(page, 1, 7, SOL);
    await page.getByTestId("deploy-again").click();
    await validate(page);
    await expect.poll(() => checks(seen).length).toBe(1);
    copy.open();
    await expect(page.getByTestId("again-note")).toBeVisible();
    const done = answered(page, "/api/deployments");
    answer.open();
    await done;
    await copied(page, seen);
    expect(seen.compiles).toHaveLength(0);
  });

  test(`"Deploy again" (${which} strategy) while the compile runs: the late compile changes nothing`, async ({ page }) => {
    const compile = gate();
    const seen = await setup(page, { deployed: true, count: 7, hold: compile.wait, card: { strategy, version } });
    await toReview(page, 1, 7, SOL);
    await validate(page);
    await expect.poll(() => seen.compiles.length).toBe(1);
    await page.getByTestId("deploy-again").click();
    await expect(page.getByTestId("again-note")).toBeVisible();
    compile.open();
    await expect(page.getByText("You picked something else while version 1 was being compiled again. Nothing was deployed.")).toBeVisible();
    await copied(page, seen);
  });
}

test('"Deploy again" clicked during the compile, and the copy fails: the late answer is still ignored', async ({ page }) => {
  const compile = gate();
  const seen = await setup(page, { count: 7, hold: compile.wait, card: { strategy: STRATEGY_ID, version: 6, fails: true } });
  await toReview(page, 1, 7, SOL);
  await validate(page);
  await expect.poll(() => seen.compiles.length).toBe(1);
  const failed = answered(page, "/versions/6");
  await page.getByTestId("deploy-again").click();
  await failed;
  compile.open();
  await expect(page.getByText("You picked something else while version 1 was being compiled again. Nothing was deployed.")).toBeVisible();
  await expect(page.getByTestId("compiled-note")).toHaveCount(0);
  expect(checks(seen)).toHaveLength(1);
  expect(seen.errors).toEqual([]);
});

test("another version picked while Validate is answered: its refusal compiles nothing", async ({ page }) => {
  const answer = gate();
  const seen = await setup(page, { holdValidate: answer.wait });
  await toReview(page);
  await validate(page);
  await expect.poll(() => checks(seen).length).toBe(1);
  await back(page, 3);
  await page.locator("select.select").nth(1).selectOption("2");
  const done = answered(page, "/api/deployments");
  answer.open();
  await done;
  await settle(page);
  expect(seen.compiles).toHaveLength(0);
  await expect(page.locator("select.select").nth(1)).toHaveValue("2");
  expect(seen.errors).toEqual([]);
});

test("another version picked while a good Validate is answered: it is not shown as validated", async ({ page }) => {
  const answer = gate();
  const seen = await setup(page, { holdValidate: answer.wait });
  await toReview(page, 2);
  await validate(page);
  await expect.poll(() => checks(seen).length).toBe(1);
  await back(page, 3);
  await page.locator("select.select").nth(1).selectOption("1");
  const done = answered(page, "/api/deployments");
  answer.open();
  await done;
  await settle(page);
  for (let i = 0; i < 2; i++) await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Review →" }).click();
  await expect(page.getByRole("button", { name: "Validate (deploys nothing)" })).toBeEnabled();
  await expect(validated(page)).toHaveCount(0);
  expect(seen.errors).toEqual([]);
});

for (const shown of ["note", "alert"] as const) {
  test(`"Deploy again" takes the ${shown} of the old form away`, async ({ page }) => {
    const seen = await setup(page, { stillRefused: shown === "alert", card: { strategy: STRATEGY_ID, version: 1 } });
    await toReview(page, 1, 2, SOL);
    await validate(page);
    const what = page.getByTestId(shown === "note" ? "compiled-note" : "compile-stopped");
    await expect(what).toBeVisible();
    await page.getByTestId("deploy-again").click();
    await expect(page.getByTestId("again-note")).toBeVisible();
    await page.getByRole("button", { name: "Choose coins…" }).click();
    await page.getByRole("checkbox", { name: `Select ${SOL}` }).check();
    await page.getByRole("button", { name: "Done" }).click();
    await page.getByRole("button", { name: "Next →" }).click();
    await page.getByPlaceholder("e.g. 0.02").fill("1");
    await page.getByRole("button", { name: "Review →" }).click();
    await expect(page.getByRole("button", { name: "Validate (deploys nothing)" })).toBeVisible();
    await expect(what).toHaveCount(0);
    expect(seen.errors).toEqual([]);
  });
}

test("the Recompile button stops at a reset input too: it is named and there is no note", async ({ page }) => {
  const seen = await setup(page, { newInputs: [{ ...FAST, integer: false }], compileAnswers: [{ status: 500, body: { error: "boom", message: "boom" } }] });
  await toReview(page);
  await validate(page);
  await page.getByRole("button", { name: "Recompile", exact: true }).click();
  await expect(page.getByTestId("compile-stopped")).toContainText("these inputs went back to their defaults: fast.");
  await expect(page.getByTestId("compiled-note")).toHaveCount(0);
  await expect(page.getByTestId("review-inputs")).toContainText("$fast = 8");
  expect(checks(seen)).toHaveLength(1);
  expect(seen.errors).toEqual([]);
});

test("an input typed while the recompile runs is the one that is checked", async ({ page }) => {
  const compile = gate();
  const seen = await setup(page, { hold: compile.wait });
  await toReview(page);
  await validate(page);
  await expect.poll(() => seen.compiles.length).toBe(1);
  await back(page, 1);
  await page.getByTestId("input-fast").fill("6");
  compile.open();
  await expect.poll(() => checks(seen).length).toBe(2);
  expect(checks(seen)[1].inputs).toEqual({ fast: 6 });
  await expect(page.getByTestId("input-fast")).toHaveValue("6");
  expect(seen.errors).toEqual([]);
});

test("the size check is refused while Validate is on its way: Validate handles it, not the size check", async ({ page }) => {
  const size = gate();
  const answer = gate();
  const seen = await setup(page, { refuse: { validate: true, sizing: true }, holdSizing: size.wait, holdValidate: answer.wait });
  await toReview(page);
  await validate(page);
  await expect.poll(() => checks(seen).length).toBe(1);
  const refused = answered(page, "/api/deployments/sizing");
  size.open();
  await refused;
  await settle(page);
  expect(seen.compiles).toHaveLength(0);
  answer.open();
  await expect(validated(page)).toBeVisible();
  expect(seen.compiles).toHaveLength(1);
  expect(checks(seen)).toHaveLength(2);
  expect(seen.errors).toEqual([]);
});

// ------------------------------------------------------------------------------------------------ the mainnet button (one click)

/** Two nodes; version 1 was stored by compiler 28 until it is compiled again. `log`: the deploy requests in the order they were sent. */
async function mainnet(page: Page, holdReal?: Promise<void>) {
  const seen = await setupTwoNodes(page, newWorld());
  const log: string[] = [];
  const all: string[] = []; // every API request, in the order it was sent
  let compiled = false;
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    all.push(path === "/deployments" && req.method() === "POST" ? ((req.postDataJSON() as { validate_only?: boolean }).validate_only ? "check" : "real") : `${req.method()} ${path}`);
    if (req.method() === "GET" && path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, { ...twoNodeVersion, code_sha256: (compiled ? "c" : "a").repeat(64) });
    if (req.method() === "POST" && path === `/strategies/${STRATEGY_ID}/compile`) {
      compiled = true;
      return ok(route, { ok: true, strategy_id: STRATEGY_ID, version: 1, persisted: true });
    }
    if (req.method() === "POST" && path === "/deployments") {
      const body = req.postDataJSON() as Record<string, unknown>;
      const sha = String(body.code_sha256)[0];
      log.push(`${body.validate_only ? "check" : "real"}:${sha}`);
      const refused = !compiled;
      if (!body.validate_only) await holdReal;
      if (refused) return ok(route, { error: "hash_mismatch", message: "refused", stored_compiler_version: 28, compiler_version: 30, deployed_before: false, remedy: "recompile" }, 409);
      return ok(route, { validated: true, written: !body.validate_only, orders_enabled: !body.dry_run, note: "ok", confirm_phrase_required: false });
    }
    return route.fallback();
  });
  await toTargetStep(page);
  await page.getByTestId("target-mainnet").click();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByPlaceholder("e.g. 500").fill("500");
  await page.getByPlaceholder("e.g. 0.02").fill("0.02");
  await page.getByRole("button", { name: "Review →" }).click();
  return { seen, log, all };
}

test("mainnet: a refused Deploy recompiles and checks; one more click sends exactly one real request", async ({ page }) => {
  const { seen, log, all } = await mainnet(page);
  await page.getByTestId("deploy-mainnet").click();
  await expect(validated(page)).toBeVisible();
  await expect(page.getByTestId("compiled-note")).toBeVisible();
  await settle(page);
  expect(log).toEqual(["real:a", "check:c"]);
  // the repeated check is sent before the size check of the new version
  const after = all.slice(all.indexOf(`POST /strategies/${STRATEGY_ID}/compile`) + 1).filter((r) => r === "check" || r === "POST /deployments/sizing");
  expect(after).toEqual(["check", "POST /deployments/sizing"]);
  await page.getByTestId("deploy-mainnet").click();
  await expect(page.getByText("Version 1: ok")).toBeVisible();
  expect(log).toEqual(["real:a", "check:c", "real:c"]);
  expect(seen.errors).toEqual([]);
});

test("mainnet: a click the moment the button is enabled again comes after the check", async ({ page }) => {
  const { seen, log } = await mainnet(page);
  await expect(page.getByTestId("deploy-mainnet")).toBeEnabled();
  await page.evaluate(() => {
    let wasDisabled = false;
    let clicked = false;
    new MutationObserver(() => {
      const button = document.querySelector<HTMLButtonElement>('[data-testid="deploy-mainnet"]');
      if (!button || clicked) return;
      if (button.disabled) wasDisabled = true;
      else if (wasDisabled) {
        clicked = true;
        button.click();
      }
    }).observe(document.body, { subtree: true, attributes: true, attributeFilter: ["disabled"] });
  });
  await page.getByTestId("deploy-mainnet").click();
  await expect.poll(() => log.filter((l) => l === "real:c").length).toBe(1);
  expect(log).toEqual(["real:a", "check:c", "real:c"]);
  expect(seen.errors).toEqual([]);
});

test("mainnet: a Deploy refused after the owner picked something else says so and compiles nothing", async ({ page }) => {
  const answer = gate();
  const { seen, log } = await mainnet(page, answer.wait);
  await page.getByTestId("deploy-mainnet").click();
  await expect.poll(() => log.length).toBe(1);
  await back(page, 3);
  await page.locator("select.select").first().selectOption("");
  answer.open();
  await expect(page.getByText("The deploy was refused after you picked something else. Nothing was deployed.")).toBeVisible();
  expect(log).toEqual(["real:a"]);
  expect(seen.errors).toEqual([]);
});

// ------------------------------------------------------------------------------------------------ review round 2

/** A running card holds BTC, so after a pick by hand (which brings the version's own coin back) SOL is chosen again. */
async function reviewWithSol(page: Page) {
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: `Remove ${BTC}` }).click();
  await page.getByRole("button", { name: "Choose coins…" }).click();
  await page.getByRole("checkbox", { name: `Select ${SOL}` }).check();
  await page.getByRole("button", { name: "Done" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Review →" }).click();
}

test('a copy dropped by a pick by hand does not block the recompile of that version later', async ({ page }) => {
  const copy = gate();
  const card: NonNullable<Options["card"]> = { strategy: STRATEGY_ID, version: 1 };
  const seen = await setup(page, { card });
  await toReview(page, 1, 2, SOL);
  card.loads = [{ wait: copy.wait }]; // the copy's request only: the picks by hand load at once
  await page.getByTestId("deploy-again").click();
  await expect.poll(() => card.loads?.length).toBe(0);
  await back(page, 3);
  await page.locator("select.select").nth(1).selectOption("2");
  const dropped = answered(page, "/versions/1");
  copy.open();
  await dropped;
  await settle(page);
  await page.locator("select.select").nth(1).selectOption("1");
  await reviewWithSol(page);
  await validate(page);
  await expect(page.getByTestId("compiled-note")).toBeVisible();
  await expect(validated(page)).toBeVisible();
  expect(seen.compiles).toHaveLength(1);
  expect(seen.errors).toEqual([]);
});

test('the same card clicked twice and the first load fails: the second copy still counts as loading', async ({ page }) => {
  const first = gate();
  const second = gate();
  const card: NonNullable<Options["card"]> = { strategy: STRATEGY_ID, version: 6 };
  const seen = await setup(page, { deployed: true, count: 7, card });
  await toReview(page, 1, 7, SOL);
  card.loads = [{ wait: first.wait, fails: true }, { wait: second.wait }];
  await page.getByTestId("deploy-again").click();
  await expect.poll(() => card.loads?.length).toBe(1);
  await page.getByTestId("deploy-again").click();
  await expect.poll(() => card.loads?.length).toBe(0);
  const failed = answered(page, "/versions/6");
  first.open();
  await failed;
  await settle(page);
  await validate(page);
  await expect(page.getByText("You picked something else, so version 1 was not compiled again. Nothing was deployed.")).toBeVisible();
  expect(seen.compiles).toHaveLength(0);
  second.open();
  await expect(page.getByTestId("again-note")).toBeVisible();
  expect(seen.compiles).toHaveLength(0);
  expect(seen.errors).toEqual([]);
});

test("a version stopped as full was not tried: a later size check refusal says full again", async ({ page }) => {
  const seen = await setup(page, { deployed: true, count: 200, from: 200, refuse: { sizing: true } });
  await toReview(page, 200, 200);
  const alert = page.getByTestId("compile-stopped");
  await expect(alert).toContainText("This strategy already has 200 versions.");
  await back(page, 3);
  await page.locator("select.select").nth(1).selectOption("199");
  await page.locator("select.select").nth(1).selectOption("200");
  for (let i = 0; i < 2; i++) await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Review →" }).click();
  await expect(alert).toContainText("This strategy already has 200 versions.");
  await expect(alert).not.toContainText("already tried once");
  expect(seen.compiles).toHaveLength(0);
  expect(seen.errors).toEqual([]);
});
