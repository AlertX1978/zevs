// Patch D9: a Delete button on every row of the Data page catalog. /api is mocked.
//  - every row (1-minute and recorded second series) has Delete, next to Update/Backtest or "recorded live"
//  - the dialog shows instrument, bar type, rows and date range
//  - a recorded-live row needs the acknowledgement checkbox before the confirm button works
//  - success sends DELETE (with confirm_recorded for recorded series) and refreshes the table
//  - a 409 message is shown in the dialog and the series stays

import { expect, test, type Page, type Route } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const series = (interval: string, source: "EXTERNAL" | "INTERNAL", rows: number) => ({
  bar_type: `${BTC}-${interval}-LAST-${source}`,
  instrument_id: BTC,
  interval,
  price_type: "LAST",
  aggregation_source: source,
  start: "2026-11-04T10:00:00Z",
  end: "2026-11-04T15:00:00Z",
  segments: [{ start: "2026-11-04T10:00:00Z", end: "2026-11-04T15:00:00Z" }],
  rows,
});
const rows = (page: Page) => page.locator("table.tbl").filter({ hasText: "Coverage" }).locator("tbody tr");
const json = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

async function setup(page: Page, opts: { deleteStatus?: number; deleteBody?: unknown; recorded?: string[]; requireConfirm?: boolean } = {}) {
  await mockApi(page);
  let bars = [series("1-MINUTE", "EXTERNAL", 300), series("5-SECOND", "INTERNAL", 3600), series("30-SECOND", "INTERNAL", 600)];
  const deletes: { path: string; body: unknown }[] = [];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    if (req.method() === "GET" && path === "/data/catalog") {
      return json(route, { instruments: [{ instrument_id: BTC, type: "CryptoPerpetual", price_precision: 2, size_precision: 3, base_currency: "BTC", quote_currency: "USDT" }], bar_types: bars });
    }
    if (req.method() === "GET" && path === "/data/jobs") return json(route, { jobs: [] });
    if (req.method() === "GET" && path === "/data/recording") return json(route, { node_recording: { enabled: false }, recorder: { alive: true, bar_types: Object.fromEntries((opts.recorded ?? []).map((b) => [b, { written: 5, buffered: 0, last_bar: null }])) }, streams: [], note: "" });
    if (req.method() === "DELETE" && path.startsWith("/data/catalog/")) {
      deletes.push({ path, body: req.postData() ? req.postDataJSON() : null });
      const sent = deletes[deletes.length - 1].body as { confirm_recorded?: boolean } | null;
      if (opts.requireConfirm && !sent?.confirm_recorded) return json(route, { error: "confirm_recorded_required", message: 'this series is recorded live; send {"confirm_recorded": true} to delete it', recorded: true }, 422);
      if ((opts.deleteStatus ?? 200) !== 200) return json(route, opts.deleteBody, opts.deleteStatus);
      const bt = decodeURIComponent(path.slice("/data/catalog/".length));
      const gone = bars.find((b) => b.bar_type === bt);
      bars = bars.filter((b) => b.bar_type !== bt);
      return json(route, { deleted: bt, rows: gone?.rows ?? 0 });
    }
    return route.fallback();
  });
  return deletes;
}

test("every catalog row has a Delete button after Update/Backtest or the recorded-live label", async ({ page }) => {
  await setup(page);
  await page.goto("/data");
  const catalogRows = rows(page);
  await expect(catalogRows).toHaveCount(3);
  await expect(page.getByTestId("delete-series")).toHaveCount(3);
  const minute = catalogRows.filter({ hasText: "1-MINUTE" });
  await expect(minute.getByRole("button", { name: "Update" })).toBeVisible();
  await expect(minute.getByRole("link", { name: "Backtest" })).toBeVisible();
  const order = await minute.locator("button, a").allTextContents();
  expect(order.map((t) => t.trim())).toEqual(["Update", "Backtest", "Delete"]);
  const recorded = catalogRows.filter({ hasText: "5-SECOND" });
  await expect(recorded).toContainText("recorded live");
  await expect(recorded.getByTestId("delete-series")).toBeVisible();
});

test("the dialog shows instrument, bar type, rows and range; a plain series deletes without a checkbox and the table refreshes", async ({ page }) => {
  const deletes = await setup(page);
  await page.goto("/data");
  await rows(page).filter({ hasText: "1-MINUTE" }).getByTestId("delete-series").click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText(BTC);
  await expect(dialog).toContainText("1-MINUTE");
  await expect(dialog).toContainText("300");
  await expect(dialog).toContainText("2026-11-04");
  await expect(dialog.getByRole("checkbox")).toHaveCount(0);
  await dialog.getByRole("button", { name: "Delete series" }).click();
  await expect(dialog).toBeHidden();
  await expect(rows(page)).toHaveCount(2);
  await expect(rows(page).filter({ hasText: "1-MINUTE" })).toHaveCount(0);
  expect(deletes).toEqual([{ path: `/data/catalog/${BTC}-1-MINUTE-LAST-EXTERNAL`, body: null }]);
});

test("a recorded-live series needs the checkbox before Delete series is enabled and sends confirm_recorded", async ({ page }) => {
  const deletes = await setup(page);
  await page.goto("/data");
  await rows(page).filter({ hasText: "5-SECOND" }).getByTestId("delete-series").click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("recording continues from now");
  const confirm = dialog.getByRole("button", { name: "Delete series" });
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("checkbox").check();
  await expect(confirm).toBeEnabled();
  await dialog.getByRole("checkbox").uncheck();
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("checkbox").check();
  await confirm.click();
  await expect(dialog).toBeHidden();
  await expect(rows(page)).toHaveCount(2);
  expect(deletes).toEqual([{ path: `/data/catalog/${BTC}-5-SECOND-LAST-INTERNAL`, body: { confirm_recorded: true } }]);
});

test("a 409 refusal is shown in the dialog and the series stays", async ({ page }) => {
  await setup(page, { deleteStatus: 409, deleteBody: { error: "download_running", message: "a download for BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL is queued or running; cancel it or wait first" } });
  await page.goto("/data");
  await rows(page).filter({ hasText: "1-MINUTE" }).getByTestId("delete-series").click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "Delete series" }).click();
  await expect(dialog).toContainText("queued or running; cancel it or wait first");
  await expect(dialog.getByRole("button", { name: "Delete series" })).toBeEnabled();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  await expect(rows(page)).toHaveCount(3);
});

test("Cancel closes the dialog without deleting", async ({ page }) => {
  const deletes = await setup(page);
  await page.goto("/data");
  await rows(page).filter({ hasText: "30-SECOND" }).getByTestId("delete-series").click();
  await page.getByRole("dialog").getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByRole("dialog")).toBeHidden();
  expect(deletes).toEqual([]);
  await expect(rows(page)).toHaveCount(3);
});

test("a 1-minute series the recorder writes opens with the checkbox (downloadable wording) and sends confirm_recorded", async ({ page }) => {
  const bt = `${BTC}-1-MINUTE-LAST-EXTERNAL`;
  const deletes = await setup(page, { recorded: [bt] });
  await page.goto("/data");
  await expect(rows(page)).toHaveCount(3);
  await page.waitForResponse("**/api/data/recording");
  await rows(page).filter({ hasText: "1-MINUTE" }).getByTestId("delete-series").click();
  const dialog = page.getByRole("dialog");
  const confirm = dialog.getByRole("button", { name: "Delete series" });
  await expect(dialog.getByRole("checkbox")).toBeVisible();
  await expect(dialog).toContainText("can be downloaded again from Bybit");
  await expect(dialog).not.toContainText("cannot be downloaded again");
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("checkbox").check();
  await confirm.click();
  await expect(dialog).toBeHidden();
  expect(deletes).toEqual([{ path: `/data/catalog/${bt}`, body: { confirm_recorded: true } }]);
});

test("fallback: a 422 confirm_recorded_required shows the checkbox without the raw JSON instruction, then the retry carries the confirmation", async ({ page }) => {
  const bt = `${BTC}-1-MINUTE-LAST-EXTERNAL`;
  const deletes = await setup(page, { requireConfirm: true });
  await page.goto("/data");
  await rows(page).filter({ hasText: "1-MINUTE" }).getByTestId("delete-series").click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("checkbox")).toHaveCount(0);
  await dialog.getByRole("button", { name: "Delete series" }).click();
  await expect(dialog.getByRole("checkbox")).toBeVisible();
  await expect(dialog).toContainText("tick the box to confirm");
  await expect(dialog).not.toContainText("confirm_recorded");
  const confirm = dialog.getByRole("button", { name: "Delete series" });
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("checkbox").check();
  await confirm.click();
  await expect(dialog).toBeHidden();
  expect(deletes).toEqual([
    { path: `/data/catalog/${bt}`, body: null },
    { path: `/data/catalog/${bt}`, body: { confirm_recorded: true } },
  ]);
});
