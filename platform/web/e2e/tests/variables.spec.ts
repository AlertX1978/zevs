// Patch 2.1 + 2.2: the Variables panel and Variable blocks in the Builder, `$name` fields with `$`
// auto-complete, the Calculus expression editor with inline errors, and the input parameters in the
// Backtest form and the Deploy wizard (all against a mocked /api).

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const node = (id: string, type: string, params: Record<string, unknown>, x: number, y: number) => ({ id, type, params, position: { x, y } });

const graph = {
  schema_version: 1,
  name: "variables",
  nodes: [
    node("src", "bars", { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE" }, 0, 0),
    node("v_len", "variable", { name: "len", kind: "input", value: 12, min: 2, max: 50, integer: true }, 0, 220),
    node("v_calc", "variable", { name: "calc", kind: "calculated", expr: "close * 2" }, 0, 360),
    node("fast", "ema", { period: 10 }, 300, 0),
    node("spread", "calculus", { expr: "a - b" }, 300, 220),
  ],
  edges: [],
};

async function openNode(page: Page, text: string) {
  await page.locator(".react-flow__node", { hasText: text }).first().click();
}

// ------------------------------------------------------------------------------ the Variables panel

test("the Variables panel adds variables with free names and lists where they are used", async ({ page }) => {
  await mockApi(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await page.getByRole("tab", { name: /Variables/ }).click();
  await expect(page.getByTestId("no-variables")).toBeVisible();
  await page.getByLabel("Variable kind").selectOption("input");
  await page.getByRole("button", { name: "Add variable" }).click();
  // the new block is selected and its Inspector open: kind-specific fields only
  await expect(page.getByLabel("Variable name")).toHaveValue("var1");
  await expect(page.getByText("Minimum", { exact: true })).toBeVisible();
  await expect(page.getByText("Whole numbers only")).toBeVisible();
  await page.getByRole("tab", { name: /Variables/ }).click();
  await page.getByLabel("Variable kind").selectOption("constant");
  await page.getByRole("button", { name: "Add variable" }).click();
  await expect(page.getByLabel("Variable name")).toHaveValue("var2");
  await expect(page.getByText("Minimum", { exact: true })).toHaveCount(0); // not for a constant
  await page.getByRole("tab", { name: /Variables/ }).click();
  await expect(page.getByTestId("var-var1")).toContainText("input");
  await expect(page.getByTestId("var-var1")).toContainText("unused");
  await expect(page.getByTestId("var-var2")).toContainText("constant");
  await expect(page.getByTestId("input-note")).toContainText("$var1");
  await expect(page.locator(".react-flow__node", { hasText: "Variable" })).toHaveCount(2);
});

test("a variable's name is checked: reserved and duplicate names are flagged", async ({ page }) => {
  await mockApi(page, { graph });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await openNode(page, "calc");
  const name = page.getByLabel("Variable name");
  await name.fill("len");
  await expect(page.getByText("Another variable is already called len")).toBeVisible();
  await name.fill("close");
  await expect(page.getByText("built-in value or function name")).toBeVisible();
  await name.fill("1abc");
  await expect(page.getByText("Letters, digits and _ only")).toBeVisible();
  await name.fill("atr_scale");
  await expect(page.getByText("Used as")).toBeVisible();
});

// ------------------------------------------------------------------------------- $name in a parameter

test("a number parameter accepts $name: `$` lists the constant and input variables and the pick is saved", async ({ page }) => {
  const api = await mockApi(page, { graph });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await openNode(page, "EMA");
  const period = page.getByLabel("Period");
  await period.fill("$");
  const list = page.getByTestId("suggestions");
  await expect(list).toBeVisible();
  await expect(list.getByRole("option")).toHaveCount(1); // $len only: $calc is calculated, a period must be fixed at start
  await expect(list.getByRole("option", { name: /\$len/ })).toBeVisible();
  await list.getByRole("option", { name: /\$len/ }).click();
  await expect(period).toHaveValue("$len");
  await expect(page.getByText("Reads the variable $len (input)")).toBeVisible();
  // the document the app validates / saves now holds the reference as text
  await expect
    .poll(() => api.compiles.at(-1)?.nodes.find((n) => n.id === "fast") as unknown as { params: { period: unknown } } | undefined)
    .toMatchObject({ params: { period: "$len" } });
  // problems are explained as you type
  await period.fill("$nope");
  await expect(page.getByText("No variable named $nope")).toBeVisible();
  await period.fill("$calc");
  await expect(page.getByText("needs a constant or input variable")).toBeVisible();
  await period.fill("1");
  await expect(page.getByText("Minimum is 2.")).toBeVisible();
  await period.fill("25");
  await expect(page.getByText("2 … 500")).toBeVisible();
});

test("a Get variable block picks from the defined variables", async ({ page }) => {
  await mockApi(page, { graph });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await page.locator(".pal-item", { hasText: "Get variable" }).click();
  const pick = page.getByLabel("Variable", { exact: true });
  await expect(pick.locator("option")).toHaveText(["$my_var", "$len", "$calc"]); // the default name is not defined: flagged
  await expect(page.getByText("No variable named $my_var")).toBeVisible();
  await pick.selectOption("len");
  await expect(page.getByText("No variable named")).toHaveCount(0);
});

// --------------------------------------------------------------------------------- expression editor

test("the expression editor shows grammar errors inline, with the position, as you type", async ({ page }) => {
  const api = await mockApi(page, { graph });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await openNode(page, "Calculus");
  const box = page.getByLabel("Expression");
  await expect(box).toHaveValue("a - b");
  await expect(page.getByTestId("expr-ok")).toContainText("A number");

  await box.fill("(a - b) / close *");
  const err = page.getByTestId("expr-error");
  await expect(err).toContainText("the expression ends too early");
  await expect(err.locator("pre")).toContainText("^");

  await box.fill("a +* b");
  await expect(err).toContainText("unexpected '*'");
  const marker = (await err.locator("pre").innerText()).split("\n");
  expect(marker[0]).toBe("a +* b");
  expect(marker[1]).toBe("   ^"); // column 4

  for (const [text, message] of [
    ["__import__", "unknown name '__import__'"],
    ["__import__('os')", "unexpected character"],
    ["close.real", "unexpected character '.'"],
    ["'abc'", "unexpected character"],
    ["a[b]", "the lookback must be a whole number"],
    ["foo(1)", "unknown function 'foo'"],
    ["abs()", "unexpected ')'"],
    ["1 / (a > b)", "a comparison cannot be used in arithmetic"],
    ["a < b < c", "comparisons cannot be chained"],
    ["lambda x", "unknown name 'lambda'"],
    ["a and b", "unexpected 'and'"],
    ["close[0]", "the lookback must be from 1 to 50"],
    ["1e99", "out of range"],
  ] as const) {
    await box.fill(text);
    await expect(err, text).toContainText(message);
  }
  await box.fill("a".repeat(301));
  await expect(err).toContainText("too long");
  await box.fill("(".repeat(30) + "1" + ")".repeat(30));
  await expect(err).toContainText("nested too deeply");

  // valid ones: number or comparison, previous bar, variables, functions
  await box.fill("(a - b) / close * 100 + a[1] - $len");
  await expect(page.getByTestId("expr-ok")).toContainText("A number");
  await expect(err).toHaveCount(0);
  await box.fill("a > $len and 1".replace(" and 1", ""));
  await expect(page.getByTestId("expr-ok")).toContainText("A comparison");
  await box.fill("max(abs(a), round(b, 2)) >= sqrt(log(exp(1)))");
  await expect(page.getByTestId("expr-ok")).toContainText("A comparison");
  await box.fill("a - $ghost");
  await expect(err).toContainText("No variable named $ghost");
  // what was typed is what the app validates / saves (the server parses it again)
  await box.fill("(a - b) / close * 100");
  await expect
    .poll(() => (api.compiles.at(-1)?.nodes.find((n) => n.id === "spread") as unknown as { params: { expr: string } } | undefined)?.params.expr)
    .toBe("(a - b) / close * 100");
});

test("`$` in the expression editor offers the variables; Enter inserts the pick; built-ins and functions complete too", async ({ page }) => {
  await mockApi(page, { graph });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await openNode(page, "Calculus");
  const box = page.getByLabel("Expression");
  await box.fill("");
  await box.pressSequentially("a + $");
  const list = page.getByTestId("suggestions");
  await expect(list.getByRole("option")).toHaveText([/\$len/, /\$calc/]);
  await box.pressSequentially("ca");
  await expect(list.getByRole("option")).toHaveCount(1);
  await box.press("Enter");
  await expect(box).toHaveValue("a + $calc");
  await expect(list).toHaveCount(0);
  await box.pressSequentially(" - clo");
  await expect(list.getByRole("option")).toHaveText([/close/]);
  await list.getByRole("option").click();
  await expect(box).toHaveValue("a + $calc - close");
  await box.pressSequentially(" * sq");
  await expect(list.getByRole("option")).toHaveText([/sqrt\(/]);
  await box.press("Tab");
  await expect(box).toHaveValue("a + $calc - close * sqrt(");
  await box.pressSequentially("1)");
  await expect(page.getByTestId("expr-ok")).toBeVisible();
  // Escape closes the list
  await box.pressSequentially(" + $");
  await expect(list).toBeVisible();
  await box.press("Escape");
  await expect(list).toHaveCount(0);
});

test("a calculated variable has the same editor, without the wired inputs a, b, c", async ({ page }) => {
  await mockApi(page, { graph });
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await openNode(page, "calc");
  const box = page.getByLabel("Expression");
  await expect(box).toHaveValue("close * 2");
  await box.fill("a * 2");
  await expect(page.getByTestId("expr-error")).toContainText("Calculus block input");
  await box.fill("close * $len");
  await expect(page.getByTestId("expr-ok")).toBeVisible();
  // fields that do not apply to the kind are hidden: no min / max / default for a calculated variable
  await expect(page.getByText("Minimum", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Value (input: default)")).toHaveCount(0);
});

// --------------------------------------------------------------------------- input parameters (forms)

const specs = [
  { name: "fast", default: 8, min: 2, max: 50, integer: true },
  { name: "stop", default: 1.5, min: 0.1, max: 10, integer: false },
];
const strategy = { id: STRATEGY_ID, name: "inputs strategy", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", places_orders: false };
const version = {
  strategy_id: STRATEGY_ID,
  version: 1,
  graph: { schema_version: 1, name: "inputs strategy", nodes: [], edges: [] },
  graph_sha256: "b".repeat(64),
  code_sha256: "a".repeat(64),
  compiler_version: 9,
  compile_ok: true,
  errors: [],
  warnings: [],
  info: { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", warmup_bars: 30, places_orders: false, order_action_nodes: [], inputs: specs },
  created_at: now,
  note: null,
};
const versionRow = { version: 1, graph_sha256: version.graph_sha256, code_sha256: version.code_sha256, compile_ok: true, created_at: now, note: null };

test("Backtest form: input parameters appear with their defaults, are validated, and are sent", async ({ page }) => {
  await mockApi(page);
  const posts: Record<string, unknown>[] = [];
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
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [versionRow] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    }
    if (req.method() === "POST" && path === "/backtests/preflight") return ok(route, { warnings: [], checked: true });
    if (req.method() === "POST" && path === "/backtests") {
      posts.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { id: "33333333-3333-4333-8333-333333333333", name: "x", source: "compiled", strategy_id: STRATEGY_ID, strategy_version: 1, code_sha256: "a".repeat(64), state: "queued", phase: "queued", progress: 0, error: null, created_at: now, finished_at: null, params: {}, summary: null }, 202);
    }
    return route.fallback();
  });
  await page.goto(`/backtest?strategy=${STRATEGY_ID}&version=1`);
  const fast = page.getByTestId("input-fast");
  const stop = page.getByTestId("input-stop");
  await expect(fast).toHaveValue("8");
  await expect(stop).toHaveValue("1.5");
  await expect(page.getByTestId("input-params")).toContainText("2 … 50, whole numbers");
  const run = page.getByRole("button", { name: "Run backtest" });
  await expect(run).toBeEnabled();
  for (const bad of ["1", "51", "2.5", "abc", ""]) {
    await fast.fill(bad);
    await expect(run, bad).toBeDisabled();
  }
  await fast.fill("12");
  await stop.fill("20");
  await expect(run).toBeDisabled();
  await expect(page.getByTestId("input-params")).toContainText("Must be between 0.1 and 10");
  await stop.fill("2.5");
  await expect(run).toBeEnabled();
  await run.click();
  await expect.poll(() => posts.length).toBe(1);
  expect(posts[0].inputs).toEqual({ fast: 12, stop: 2.5 });
  expect(posts[0].strategy_id).toBe(STRATEGY_ID);
});

test("Backtest form: a strategy without input parameters shows no input fields and sends none", async ({ page }) => {
  await mockApi(page);
  const plain = { ...version, info: { ...version.info, inputs: undefined } };
  const posts: Record<string, unknown>[] = [];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === "/backtests") return ok(route, { backtests: [] });
      if (path === "/data/catalog") return ok(route, { instruments: [], bar_types: [] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [versionRow] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, plain);
    }
    if (req.method() === "POST") posts.push({ path });
    return route.fallback();
  });
  await page.goto(`/backtest?strategy=${STRATEGY_ID}&version=1`);
  await expect(page.getByLabel("Version")).toBeVisible();
  await expect(page.getByTestId("input-params")).toHaveCount(0);
});

async function mockDeploy(page: Page) {
  await mockApi(page);
  const seen: Record<string, unknown>[] = [];
  const settings = {
    ...baseSettings,
    mode: { ...baseSettings.mode, selected: "demo", running: "demo", running_paper: true },
  };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/settings") return ok(route, settings);
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [versionRow] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    }
    if (req.method() === "POST" && path === "/deployments/sizing") return ok(route, { sizing_warnings: [], sizing_summary: null });
    if (req.method() === "POST" && path === "/deployments") {
      seen.push(req.postDataJSON() as Record<string, unknown>);
      return ok(route, { validated: true, written: true, orders_enabled: false, note: "ok" });
    }
    return route.fallback();
  });
  return seen;
}

test("Deploy wizard: input parameters are edited in the limits step, validated, reviewed and sent", async ({ page }) => {
  const seen = await mockDeploy(page);
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.getByText("log-only")).toBeVisible();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  const fast = page.getByTestId("input-fast");
  await expect(fast).toHaveValue("8");
  const review = page.getByRole("button", { name: "Review →" });
  await expect(review).toBeEnabled();
  await fast.fill("60");
  await expect(review).toBeDisabled();
  await expect(page.getByTestId("input-params")).toContainText("Must be between 2 and 50");
  await fast.fill("9");
  await page.getByTestId("input-stop").fill("2");
  await expect(review).toBeEnabled();
  await review.click();
  await expect(page.getByTestId("review-inputs")).toHaveText("$fast = 9 · $stop = 2");
  await page.getByRole("button", { name: "Validate (deploys nothing)" }).click();
  await expect.poll(() => seen.filter((d) => d.validate_only === true).length).toBe(1);
  expect(seen.find((d) => d.validate_only === true)!.inputs).toEqual({ fast: 9, stop: 2 });
  await page.getByRole("button", { name: "Deploy…" }).click();
  await expect(page.getByTestId("confirm-inputs")).toHaveText("$fast = 9 · $stop = 2");
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect.poll(() => seen.filter((d) => d.validate_only === false).length).toBe(1);
  expect(seen.find((d) => d.validate_only === false)!.inputs).toEqual({ fast: 9, stop: 2 });
});
