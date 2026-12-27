// Patch 5.3: the Deploy wizard's Review step shows the non-blocking `warnings` of the validate-only answer
// (kronos_forecaster_unreachable) next to the sizing warnings. They never disable Deploy; an older API
// without `warnings` shows nothing. /api is mocked.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const MESSAGE = "The Kronos forecaster is not reachable: forecaster not reachable: connection refused. Blocks of this strategy will have no forecast until it is started.";

const strategy = { id: STRATEGY_ID, name: "kronos trend", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", places_orders: true };
const version = {
  strategy_id: STRATEGY_ID,
  version: 1,
  graph: { schema_version: 1, name: "kronos trend", nodes: [], edges: [] },
  graph_sha256: "b".repeat(64),
  code_sha256: "a".repeat(64),
  compiler_version: 30,
  compile_ok: true,
  errors: [],
  warnings: [],
  info: { instrument_id: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE", warmup_bars: 130, places_orders: true, order_action_nodes: ["market_buy"] },
  created_at: now,
  note: null,
};

const ok = (route: Route, body: unknown) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });

interface Seen {
  sizing: number;
  deployments: Record<string, unknown>[];
}

async function toReview(page: Page, warnings: unknown): Promise<Seen> {
  await mockApi(page);
  const seen: Seen = { sizing: 0, deployments: [] };
  const extra = warnings === undefined ? {} : { warnings };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET") {
      if (path === "/settings") return ok(route, { ...baseSettings, mode: { ...baseSettings.mode, selected: "demo", running: "demo", running_paper: true } });
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [{ version: 1, graph_sha256: version.graph_sha256, code_sha256: version.code_sha256, compile_ok: true, created_at: now, note: null }] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
    }
    if (req.method() === "POST" && path === "/deployments/sizing") {
      seen.sizing++;
      return ok(route, { sizing_warnings: [], sizing_summary: null, ...extra });
    }
    if (req.method() === "POST" && path === "/deployments") {
      const body = req.postDataJSON() as Record<string, unknown>;
      seen.deployments.push(body);
      return ok(route, { validated: true, written: !body.validate_only, orders_enabled: !body.dry_run, note: "ok", ...(body.validate_only ? extra : {}) });
    }
    return route.fallback();
  });
  await page.goto("/deploy");
  await page.locator("select.select").first().selectOption(STRATEGY_ID);
  await expect(page.getByText("places orders")).toBeVisible();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.locator("label.check", { hasText: "orders disabled" }).click();
  await page.getByRole("button", { name: "Next →" }).click();
  await page.getByPlaceholder("e.g. 500").fill("500");
  await page.getByPlaceholder("e.g. 0.02").fill("0.02");
  await page.getByRole("button", { name: "Review →" }).click();
  return seen;
}

const warning = { severity: "warning", code: "kronos_forecaster_unreachable", message: MESSAGE };

test("the Review step shows the unreachable-forecaster notice and Deploy stays enabled", async ({ page }) => {
  const seen = await toReview(page, [warning]);
  const notice = page.getByTestId("deploy-notices");
  await expect(notice).toBeVisible();
  await expect(notice).toContainText(MESSAGE);
  await expect(notice.locator("li")).toHaveCount(1);
  await expect(notice.locator("li")).toHaveAttribute("data-code", "kronos_forecaster_unreachable");
  await expect(notice).toContainText("does not stop the deployment");
  await expect(page.getByRole("button", { name: "Deploy…" })).toBeEnabled();
  expect(seen.sizing).toBeGreaterThan(0);
});

test("the Validate button's own answer carries the same notice", async ({ page }) => {
  const seen = await toReview(page, [warning]);
  await expect(page.getByTestId("deploy-notices")).toBeVisible();
  await page.getByRole("button", { name: /Validate \(deploys nothing\)/ }).click();
  await expect.poll(() => seen.deployments.filter((d) => d.validate_only === true).length).toBe(1);
  await expect(page.getByTestId("deploy-notices")).toContainText(MESSAGE);
  await expect(page.getByRole("button", { name: "Deploy…" })).toBeEnabled();
});

test("an older API without `warnings` shows no notice", async ({ page }) => {
  await toReview(page, undefined);
  await expect(page.getByRole("button", { name: "Deploy…" })).toBeEnabled();
  await expect(page.getByTestId("deploy-notices")).toHaveCount(0);
});

test("an empty warnings list shows no notice", async ({ page }) => {
  await toReview(page, []);
  await expect(page.getByRole("button", { name: "Deploy…" })).toBeEnabled();
  await expect(page.getByTestId("deploy-notices")).toHaveCount(0);
});
