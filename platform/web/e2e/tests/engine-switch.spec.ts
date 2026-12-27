// Patch D25: Settings -> Deployment engine. The card shows the engine in force and what each engine means,
// the blockers of a switch (open positions / orders, active deployments), a confirm dialog that explains
// the strategy-id change and the node restart (mainnet: password + the word SWITCH), and the progress
// until the node reports the new engine; the Deploy page shows the engine as a badge. /api is mocked and
// stateful: the asserted data is the PUT body the app sends.

import { expect, test, type Page } from "@playwright/test";
import { baseSettings, mockApi } from "../mock-api.ts";

type Engine = "single" | "multi";

interface EngineState {
  selected: Engine;
  running: Engine;
  phase: "applied" | "switching" | "node_unavailable" | "node_error";
  node_state: string;
  source: "settings" | "env" | "env_locked";
  locked: boolean;
  positions: number;
  orders: number | null;
  deployments: Record<string, unknown>[];
  mainnet: boolean;
  refuse: { status: number; error: string; message: string } | null;
}

function dep(id: string, over: Record<string, unknown> = {}) {
  return { id, label: null, strategy_name: "EMA cross", environment: "demo", places_orders: true, dry_run: false, instrument_count: 1, ...over };
}

function fresh(over: Partial<EngineState> = {}): EngineState {
  return { selected: "single", running: "single", phase: "applied", node_state: "running", source: "env", locked: false, positions: 0, orders: 0, deployments: [], mainnet: false, refuse: null, ...over };
}

function engineDoc(s: EngineState) {
  const target: Engine = s.selected === "single" ? "multi" : "single";
  const problems: { code: string; message: string }[] = [];
  if (s.positions > 0 || s.orders === null || s.orders > 0) {
    problems.push({ code: "engine_switch_not_flat", message: `The account must be flat first: ${s.positions} open position(s), ${s.orders ?? "unknown"} open order(s).` });
  }
  if (target === "single" && s.deployments.length > 1) {
    problems.push({ code: "engine_switch_too_many_deployments", message: `the single engine runs one deployment, but ${s.deployments.length} are active; stop all but one first` });
  }
  if (s.phase === "switching") problems.push({ code: "engine_switch_in_progress", message: "wait until the previous switch is applied" });
  return {
    selected: s.selected,
    source: s.source,
    env_default: "multi",
    locked: s.locked,
    running: s.running,
    node_state: s.node_state,
    phase: s.phase,
    node_available: s.phase !== "node_unavailable",
    target,
    meanings: {
      single: "One deployment at a time. Any deploy, stop or change restarts the node. The strategy is always GraphStrategy-001.",
      multi: "Several deployments at once, added and removed without a restart. Each runs as GraphStrategy-<slot>.",
    },
    blockers: {
      open_positions: { count: s.positions, ids: s.positions ? ["BTCUSDT-LINEAR.BYBIT LONG"] : [] },
      open_orders: s.orders,
      active_deployments: s.deployments,
    },
    problems: s.locked ? [] : problems,
    can_switch: !s.locked && problems.length === 0,
    password_required: s.mainnet,
    confirm_word: s.mainnet ? "SWITCH" : null,
    note: null,
  };
}

interface Seen {
  puts: Record<string, unknown>[];
  errors: string[];
}

async function setup(page: Page, s: EngineState): Promise<Seen> {
  const seen: Seen = { puts: [], errors: [] };
  page.on("pageerror", (e) => seen.errors.push(e.message));
  await mockApi(page);
  await page.route("**/api/settings", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ ...baseSettings, engine: engineDoc(s) }) });
  });
  await page.route("**/api/settings/engine", (route) => {
    const body = route.request().postDataJSON() as Record<string, unknown>;
    seen.puts.push(body);
    if (s.refuse) return route.fulfill({ status: s.refuse.status, contentType: "application/json", body: JSON.stringify({ error: s.refuse.error, message: s.refuse.message }) });
    const previous = s.selected;
    s.selected = body.engine as Engine;
    s.source = "settings";
    s.phase = "switching"; // the node still reports the old engine
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ changed: true, engine: s.selected, previous, deployments_moved: [], mainnet_paused: [], notes: ["no deployment was active"], note: "the node restarts into the new engine (about 10-40 s); poll GET /api/settings" }),
    });
  });
  return seen;
}

const card = (page: Page) => page.locator("section.panel", { has: page.getByRole("heading", { name: "Deployment engine" }) });
const open = async (page: Page) => {
  await page.goto("/settings");
  await expect(card(page)).toBeVisible();
};

test("the card shows the engine in force, where it comes from and what each engine means", async ({ page }) => {
  const seen = await setup(page, fresh());
  await open(page);
  await expect(page.getByTestId("engine-current")).toHaveText("Single");
  await expect(card(page)).toContainText("DEPLOYMENT_ENGINE=multi");
  await expect(card(page)).toContainText("the .env default");
  await expect(page.getByTestId("engine-opt-single")).toContainText("GraphStrategy-001");
  await expect(page.getByTestId("engine-opt-multi")).toContainText("GraphStrategy-<slot>");
  await expect(page.getByTestId("engine-opt-single")).toContainText("selected");
  await expect(page.getByTestId("engine-opt-single")).toContainText("node running this");
  await expect(page.getByTestId("engine-running")).toHaveText("Single");
  await expect(page.getByTestId("engine-progress")).toContainText("applied");
  await expect(page.getByTestId("engine-switch-btn")).toBeEnabled();
  expect(seen.errors).toEqual([]);
});

test("the blockers are listed and a non-flat account disables the switch", async ({ page }) => {
  await setup(page, fresh({ positions: 1, orders: 2, deployments: [dep("d1")] }));
  await open(page);
  const list = page.getByTestId("engine-blockers");
  await expect(page.getByTestId("engine-blocker-positions")).toContainText("1 (BTCUSDT-LINEAR.BYBIT LONG)");
  await expect(page.getByTestId("engine-blocker-positions")).toHaveAttribute("data-ok", "false");
  await expect(page.getByTestId("engine-blocker-orders")).toContainText("2");
  await expect(page.getByTestId("engine-blocker-orders")).toHaveAttribute("data-ok", "false");
  await expect(page.getByTestId("engine-blocker-deployments")).toContainText("1");
  await expect(page.getByTestId("engine-blocker-deployments")).toHaveAttribute("data-ok", "true");
  await expect(list).toBeVisible();
  await expect(page.getByTestId("engine-problems")).toContainText("must be flat first");
  await expect(page.getByTestId("engine-switch-btn")).toBeDisabled();
  await expect(page.getByTestId("engine-opt-multi")).toBeDisabled();
});

test("unknown orders block too", async ({ page }) => {
  await setup(page, fresh({ orders: null }));
  await open(page);
  await expect(page.getByTestId("engine-blocker-orders")).toContainText("unknown");
  await expect(page.getByTestId("engine-switch-btn")).toBeDisabled();
});

test("going to single with two active deployments is blocked and says which rule", async ({ page }) => {
  await setup(page, fresh({ selected: "multi", running: "multi", source: "settings", deployments: [dep("d1"), dep("d2", { label: "SOL/XRP" })] }));
  await open(page);
  await expect(page.getByTestId("engine-blocker-deployments")).toContainText("2 (the single engine runs one: stop the others first)");
  await expect(page.getByTestId("engine-blocker-deployments")).toHaveAttribute("data-ok", "false");
  await expect(page.getByTestId("engine-switch-btn")).toBeDisabled();
  await expect(page.getByTestId("engine-problems")).toContainText("stop all but one first");
  await expect(card(page)).toContainText("chosen here");
});

test("the confirm dialog explains the strategy-id change and the restart, then the card follows the node until it reports the new engine", async ({ page }) => {
  const s = fresh();
  const seen = await setup(page, s);
  await open(page);
  await page.getByTestId("engine-switch-btn").click();
  const dialog = page.getByTestId("engine-dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("GraphStrategy-001 becomes GraphStrategy-<slot>");
  await expect(dialog).toContainText("The trading node restarts");
  await expect(dialog.getByLabel("Type SWITCH")).toHaveCount(0); // not mainnet: no word
  const confirm = page.getByRole("button", { name: "Switch to Multi", exact: true });
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("checkbox").check();
  await expect(confirm).toBeEnabled();
  await confirm.click();
  expect(seen.puts).toEqual([{ engine: "multi" }]);
  await expect(page.getByTestId("engine-result")).toContainText("Engine switched: Single → Multi");
  // the node has not applied it yet: selected = multi, node reports single
  await expect(page.getByTestId("engine-progress")).toContainText("switching");
  await expect(page.getByTestId("engine-running")).toHaveText("Single");
  await expect(page.getByTestId("engine-switch-btn")).toBeDisabled();
  // the node restarts into multi
  s.running = "multi";
  s.phase = "applied";
  await expect(page.getByTestId("engine-progress")).toContainText("applied", { timeout: 15_000 });
  await expect(page.getByTestId("engine-running")).toHaveText("Multi");
  await expect(page.getByTestId("engine-current")).toHaveText("Multi");
  expect(seen.errors).toEqual([]);
});

test("mainnet needs the password and the word SWITCH", async ({ page }) => {
  const s = fresh({ selected: "multi", running: "multi", source: "settings", mainnet: true });
  const seen = await setup(page, s);
  await open(page);
  await page.getByTestId("engine-switch-btn").click();
  const dialog = page.getByTestId("engine-dialog");
  await expect(dialog).toContainText("The mode is mainnet");
  await expect(dialog).toContainText("type SWITCH");
  const confirm = page.getByRole("button", { name: "Switch to Single", exact: true });
  await dialog.getByRole("checkbox").check();
  await expect(confirm).toBeDisabled(); // nothing typed
  await dialog.getByLabel("Platform password").fill("hunter2 hunter2");
  await expect(confirm).toBeDisabled(); // still no word
  const word = dialog.getByPlaceholder("SWITCH");
  await word.fill("switch");
  await expect(confirm).toBeDisabled(); // the word is case-sensitive
  await word.fill("SWITCH");
  await expect(confirm).toBeEnabled();
  await confirm.click();
  expect(seen.puts).toEqual([{ engine: "single", password: "hunter2 hunter2", confirm_word: "SWITCH" }]);
  await expect(page.getByTestId("engine-result")).toContainText("Engine switched: Multi → Single");
});

test("a refusal from the server is shown in the dialog and nothing changes", async ({ page }) => {
  const s = fresh({ refuse: { status: 409, error: "engine_switch_not_flat", message: "the account must be flat first: 1 open position(s)" } });
  const seen = await setup(page, s);
  await open(page);
  await page.getByTestId("engine-switch-btn").click();
  const dialog = page.getByTestId("engine-dialog");
  await dialog.getByRole("checkbox").check();
  await page.getByRole("button", { name: "Switch to Multi", exact: true }).click();
  await expect(dialog).toContainText("The account is not flat.");
  await expect(dialog).toContainText("the account must be flat first: 1 open position(s)");
  await expect(dialog).toContainText("engine_switch_not_flat");
  expect(seen.puts.length).toBe(1);
  await expect(page.getByTestId("engine-current")).toHaveText("Single");
});

test("an engine locked by .env is read-only", async ({ page }) => {
  await setup(page, fresh({ source: "env_locked", locked: true }));
  await open(page);
  await expect(card(page)).toContainText("DEPLOYMENT_ENGINE_FROM_ENV=true");
  await expect(card(page)).toContainText("Engine locked");
  await expect(page.getByTestId("engine-switch-btn")).toBeDisabled();
  await expect(page.getByTestId("engine-opt-multi")).toBeDisabled();
});

test("an API from before the switch shows a hint instead of a broken card", async ({ page }) => {
  await mockApi(page); // the default settings document has no `engine`
  await page.goto("/settings");
  await expect(card(page)).toContainText("predates the engine switch");
});

// ------------------------------------------------------------------ Deploy page badge

async function deployPage(page: Page, s: EngineState, engine: Engine) {
  await setup(page, s);
  await page.route("**/api/deployments", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        engine,
        current: null,
        active: [],
        node: { available: true, age_seconds: 1, engine, mode: "DATA + ACCOUNT", environment: "demo", key_pairs: {}, supervisor: { state: "running", restarts: 0 }, deployment: { state: "none" } },
        history: [],
        mainnet_confirm_phrase_required: true,
      }),
    });
  });
  await page.goto("/deploy");
}

test("the Deploy page shows the engine as a badge", async ({ page }) => {
  await deployPage(page, fresh({ selected: "multi", running: "multi", source: "settings" }), "multi");
  await expect(page.getByTestId("engine-badge")).toHaveText("engine: multi");
});

test("the Deploy badge shows a switch in progress and the single engine", async ({ page }) => {
  await deployPage(page, fresh({ selected: "single", running: "multi", phase: "switching", source: "settings" }), "single");
  await expect(page.getByTestId("engine-badge")).toHaveText("engine: single · switching…");
});
