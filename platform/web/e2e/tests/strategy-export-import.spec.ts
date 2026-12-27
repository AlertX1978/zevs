// Patch D17: strategy export / import (.zsl.json since D67b; .nsl.json files of before D67b still import). /api is mocked.
//  - Strategies page: "Download" per row and per version produces a real browser download (Playwright `download` event)
//  - Builder: "Download" saves the last saved version and says so when there are unsaved changes
//  - "Import strategy" opens the file chooser, posts the parsed file, shows warnings and an "Open in builder" link
//  - a file that is not JSON / not this format is refused locally with a clean message (nothing is posted);
//    an API refusal is shown too

import { readFileSync } from "node:fs";
import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, mockApi } from "../mock-api.ts";

const NEW_ID = "22222222-2222-4222-8222-222222222222";
const now = 1_800_000_000;
const json = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const strategy = {
  id: STRATEGY_ID,
  name: "e2e strategy",
  created_at: now,
  updated_at: now,
  current_version: 2,
  compile_ok: true,
  code_sha256: "a".repeat(64),
  graph_sha256: "b".repeat(64),
  instrument_id: "BTCUSDT-LINEAR.BYBIT",
  interval: "1-MINUTE",
  places_orders: false,
};

const fileDoc = {
  format: "zevs-strategy-lab/strategy",
  format_version: 1,
  exported_at: "2026-11-05T10:00:00Z",
  strategy: { name: "Shared EMA" },
  version: { number: 3, compiler_version: 19, graph_sha256: "c".repeat(64) },
  graph: { schema_version: 1, name: "Shared EMA", nodes: [], edges: [] },
  inputs: [],
  info: {},
  code: "print('ignored by the import')",
};

async function setup(page: Page, opts: { importStatus?: number; importBody?: unknown } = {}) {
  await mockApi(page);
  const exports: string[] = [];
  const imports: Record<string, unknown>[] = [];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET" && path === "/strategies") return json(route, { strategies: [strategy] });
    if (req.method() === "GET" && path === `/strategies/${STRATEGY_ID}/versions`) {
      return json(route, {
        versions: [1, 2].map((v) => ({ version: v, graph_sha256: "b".repeat(64), code_sha256: "a".repeat(64), compile_ok: true, created_at: now, note: null })),
      });
    }
    const m = new RegExp(`^/strategies/${STRATEGY_ID}/versions/(\\d+)/export$`).exec(path);
    if (req.method() === "GET" && m) {
      exports.push(m[1]);
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { "Content-Disposition": `attachment; filename="e2e-strategy-v${m[1]}.zsl.json"` },
        body: JSON.stringify({ ...fileDoc, strategy: { name: "e2e strategy" }, version: { number: Number(m[1]) } }),
      });
    }
    if (req.method() === "POST" && path === "/strategies/import") {
      imports.push(req.postDataJSON() as Record<string, unknown>);
      if ((opts.importStatus ?? 201) !== 201) return json(route, opts.importBody, opts.importStatus);
      return json(
        route,
        {
          id: NEW_ID,
          name: "Shared EMA (imported)",
          renamed: true,
          version: 1,
          compile_ok: true,
          compiler_version: 21,
          graph_sha256: "c".repeat(64),
          code_sha256: "d".repeat(64),
          errors: [],
          compile_warnings: [],
          warnings: ["compiled with v21; the file was exported with v19, results may differ"],
        },
        201,
      );
    }
    return route.fallback();
  });
  return { exports, imports };
}

const pick = async (page: Page, name: string, body: string | Buffer, mimeType = "application/json") => {
  const chooser = page.waitForEvent("filechooser");
  await page.getByRole("button", { name: "Import strategy" }).click();
  await (await chooser).setFiles({ name, mimeType, buffer: Buffer.from(body) });
};

test("Download on a strategy row produces a .zsl.json file of its current version", async ({ page }) => {
  const { exports } = await setup(page);
  await page.goto("/strategies");
  const row = page.locator("tbody tr", { hasText: "e2e strategy" });
  const [download] = await Promise.all([page.waitForEvent("download"), row.getByRole("button", { name: "Download" }).click()]);
  expect(download.suggestedFilename()).toBe("e2e-strategy-v2.zsl.json");
  const doc = JSON.parse(readFileSync((await download.path())!, "utf8"));
  expect(doc.format).toBe("zevs-strategy-lab/strategy");
  expect(doc.version.number).toBe(2);
  expect(exports).toEqual(["2"]);
  await expect(page.getByText("Downloaded e2e-strategy-v2.zsl.json")).toBeVisible();
});

test("Versions dialog downloads an older version", async ({ page }) => {
  const { exports } = await setup(page);
  await page.goto("/strategies");
  await page.locator("tbody tr", { hasText: "e2e strategy" }).getByRole("button", { name: "Versions" }).click();
  const [download] = await Promise.all([page.waitForEvent("download"), page.getByRole("button", { name: "Download version 1" }).click()]);
  expect(download.suggestedFilename()).toBe("e2e-strategy-v1.zsl.json");
  expect(exports).toEqual(["1"]);
});

test("Builder Download saves the saved version and warns about unsaved changes", async ({ page }) => {
  const { exports } = await setup(page);
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await expect(page.getByLabel("Strategy name")).toBeVisible();
  const [download] = await Promise.all([page.waitForEvent("download"), page.getByRole("button", { name: "Download", exact: true }).click()]);
  expect(download.suggestedFilename()).toBe("e2e-strategy-v1.zsl.json");
  expect(exports).toEqual(["1"]);
  await expect(page.getByText("Downloaded e2e-strategy-v1.zsl.json").first()).toBeVisible();

  // an unsaved edit: the file is still the saved version and the toast says so
  await page.getByLabel("Strategy name").fill("renamed on canvas");
  await expect(page.getByText("unsaved changes")).toBeVisible();
  await Promise.all([page.waitForEvent("download"), page.getByRole("button", { name: "Download", exact: true }).click()]);
  await expect(page.getByText(/Unsaved changes are not in the file/)).toBeVisible();
});

test("Import strategy: file chooser, posted document, warning and a link to the builder", async ({ page }) => {
  const { imports } = await setup(page);
  await page.goto("/strategies");
  await pick(page, "shared.zsl.json", JSON.stringify(fileDoc));
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText("Strategy imported")).toBeVisible();
  await expect(dialog.getByText("Shared EMA (imported)")).toBeVisible();
  await expect(dialog.getByText(/exported with v19, results may differ/)).toBeVisible();
  await expect(dialog.getByRole("link", { name: "Open in builder" })).toHaveAttribute("href", `/builder?id=${NEW_ID}`);
  expect(imports).toHaveLength(1);
  expect(imports[0].format).toBe("zevs-strategy-lab/strategy");
  expect((imports[0].graph as { name: string }).name).toBe("Shared EMA");
});

test("Import strategy: a file exported before the rename (old marker, .nsl.json) still imports", async ({ page }) => {
  const { imports } = await setup(page);
  await page.goto("/strategies");
  await pick(page, "old.nsl.json", JSON.stringify({ ...fileDoc, format: "nautilus-strategy-lab/strategy" }));
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText("Strategy imported")).toBeVisible();
  expect(imports).toHaveLength(1);
  expect(imports[0].format).toBe("nautilus-strategy-lab/strategy");
});

test("Import strategy: a backtest export or another marker is refused locally", async ({ page }) => {
  const { imports } = await setup(page);
  await page.goto("/strategies");
  await pick(page, "bt.json", JSON.stringify({ ...fileDoc, format: "zevs-backtest-export" }));
  await expect(page.getByRole("dialog").getByText(/not a Zevs Strategy Lab and Trader strategy file/)).toBeVisible();
  expect(imports).toHaveLength(0);
});

test("Import strategy: a file that is not JSON or not a strategy file is refused locally", async ({ page }) => {
  const { imports } = await setup(page);
  await page.goto("/strategies");
  await pick(page, "notes.json", "this is not json {");
  await expect(page.getByRole("dialog").getByText(/not valid JSON/)).toBeVisible();
  await page.getByRole("dialog").locator("button.btn", { hasText: "Close" }).click();
  await pick(page, "other.json", JSON.stringify({ hello: "world" }));
  await expect(page.getByRole("dialog").getByText(/not a Zevs Strategy Lab and Trader strategy file/)).toBeVisible();
  expect(imports).toHaveLength(0);
});

test("Import strategy: an API refusal is shown in the dialog", async ({ page }) => {
  await setup(page, {
    importStatus: 422,
    importBody: { error: "unsupported_format_version", message: "unsupported format_version 2: this platform reads version 1" },
  });
  await page.goto("/strategies");
  await pick(page, "future.zsl.json", JSON.stringify({ ...fileDoc, format_version: 2 }));
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText("Import failed")).toBeVisible();
  await expect(dialog.getByText(/unsupported format_version 2/)).toBeVisible();
  await expect(dialog.getByRole("link", { name: "Open in builder" })).toHaveCount(0);
});
