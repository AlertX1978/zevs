// Patch D71: the Data page says so, in plain words, when candle files were damaged by a crash. /api is mocked.
//  - a quarantined file: the series is named and the owner is told to download its history again
//  - a series that cannot be stored shows its error
//  - a recovery shows as a plain notice
//  - nothing damaged: no notice at all

import { expect, test, type Page, type Route } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BT = "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL";
const json = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

async function setup(page: Page, recorder: Record<string, unknown>) {
  await mockApi(page);
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname.replace(/^\/api/, "");
    if (route.request().method() === "GET" && path === "/data/catalog") return json(route, { instruments: [], bar_types: [] });
    if (route.request().method() === "GET" && path === "/data/jobs") return json(route, { jobs: [] });
    if (route.request().method() === "GET" && path === "/data/recording") {
      return json(route, { node_recording: { enabled: true, bar_spec: "1-MINUTE", bar_types: [] }, recorder: { alive: true, ts: Date.now() / 1000, bars_written_total: 0, last_flush: null, last_error: null, streams: [], bar_types: {}, ...recorder }, streams: [], note: "" });
    }
    return route.fallback();
  });
}

test("a damaged file names the series and says to download its history again", async ({ page }) => {
  await setup(page, {
    quarantined: [{ time: "2026-11-23T11:05:00Z", series: BT, file: "x.parquet", reason: "the file is empty (0 bytes)", bytes: 0, kept_in: ".broken/x/x.parquet", span_start: "2026-08-09T18:01:00Z", span_end: "2026-11-23T11:00:00Z", history_back: false }],
  });
  await page.goto("/data");
  const notice = page.getByTestId("store-notice");
  await expect(notice).toHaveCount(1);
  await expect(notice).toContainText("Download the history again for these series");
  await expect(page.getByRole("alert").filter({ hasText: "BTCUSDT-LINEAR 1-MINUTE: a damaged file was moved aside at 2026-11-23 11:05 UTC; it held candles from 2026-08-09 18:01 UTC to 2026-11-23 11:00 UTC." })).toBeVisible();
});

test("a series that cannot be stored shows the last error, and a recovery is a plain notice", async ({ page }) => {
  await setup(page, {
    flush_failing: [{ series: BT, error: "OSError: Query failed", since: "2026-11-23T11:01:00Z", last: "2026-11-23T11:05:00Z" }],
    recovered: [{ time: "2026-11-23T12:00:00Z", series: "XRPUSDT-LINEAR.BYBIT-5-MINUTE-LAST-EXTERNAL", operation: "consolidate", bars_restored: 10 }],
  });
  await page.goto("/data");
  await expect(page.getByTestId("store-notice")).toHaveCount(2);
  await expect(page.getByText("BTCUSDT-LINEAR 1-MINUTE: OSError: Query failed (since 2026-11-23 11:01 UTC)")).toBeVisible();
  await expect(page.getByText("XRPUSDT-LINEAR 5-MINUTE: repaired 2026-11-23 12:00 UTC.")).toBeVisible();
  await expect(page.getByText("It was repaired and no candles were lost")).toBeVisible();
  await expect(page.getByText("Nothing to do")).toBeVisible();
});

test("no notice when nothing is damaged", async ({ page }) => {
  await setup(page, { quarantined: [], flush_failing: [], recovered: [] });
  await page.goto("/data");
  await expect(page.getByText("Live recording")).toBeVisible();
  await expect(page.getByTestId("store-notice")).toHaveCount(0);
});
