// Settings -> Market data (second candles): the card renders one row per instrument with the four
// stored-interval checkboxes, says that 1-second readings are live only, validates the retention, and
// guards a save that restarts the node (acknowledgement with a deployment, the password too for an
// order-placing real deployment). /api is mocked: the PUT body is what the app would send.

import { expect, test as base, type Page } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const INTERVALS = ["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"];

function row(id: string, enabled: string[]) {
  return {
    instrument_id: id,
    source: "recorded",
    intervals: enabled,
    explicit: false,
    live: { bar_type: `${id}-1-SECOND-LAST-INTERNAL`, state: "live", last_bar: "2026-11-04T15:00:00Z", stream_entries: 1800, stored: false },
    series: INTERVALS.map((i) => ({
      interval: i,
      bar_type: `${id}-${i}-LAST-INTERNAL`,
      enabled: enabled.includes(i),
      running: true,
      state: enabled.includes(i) ? "recording" : "off",
      bars_written: 1234,
      buffered: 0,
      last_bar: "2026-11-04T15:00:00Z",
    })),
  };
}

function doc(deployment: object | null, passwordRequired: boolean) {
  return {
    pending: false,
    intervals: INTERVALS,
    live_interval: "1-SECOND",
    retention: { days: 7, default: 7, min: 1, max: 90, last_run: null, deleted_rows_total: 0 },
    instruments: [row(BTC, INTERVALS), row(ETH, INTERVALS)],
    node: { available: true, recording: true, second_candles_enabled: true, applied: true },
    recorder: { alive: true, dropped_by_reason: { one_second_live_only: 4200 }, last_error: null },
    restart: { active_deployment: deployment, password_required: passwordRequired, note: "" },
    notes: [],
  };
}

const DEMO = { id: "d1", strategy_name: "EMA", environment: "demo", instrument_id: ETH, places_orders: true, dry_run: false };
const TESTNET = { ...DEMO, id: "d2", environment: "testnet" };

const test = base.extend<{ puts: Record<string, unknown>[] }>({
  puts: async ({ page }, use) => {
    await mockApi(page);
    await use([]);
  },
});

async function open(page: Page, puts: Record<string, unknown>[], deployment: object | null, passwordRequired: boolean) {
  await page.route("**/api/settings/market-data", async (route) => {
    const req = route.request();
    if (req.method() === "PUT") {
      puts.push(req.postDataJSON());
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ saved: true, changed: true, restart_required: true }) });
    }
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(doc(deployment, passwordRequired)) });
  });
  await page.goto("/settings");
  await expect(page.getByText("1-second readings are live only and never stored.")).toBeVisible();
}

// the Settings page has several cards with a Save button: everything is scoped to this one
const card = (page: Page) => page.locator("section.panel", { has: page.getByRole("heading", { name: "Market data" }) });
const save = (page: Page) => card(page).getByRole("button", { name: "Save", exact: true });
const box = (page: Page, id: string, interval: string) => page.getByRole("checkbox", { name: `${id} ${interval}` });

test("one row per instrument with the four stored intervals, all on by default", async ({ page, puts }) => {
  await open(page, puts, null, false);
  for (const id of [BTC, ETH]) for (const i of INTERVALS) await expect(box(page, id, i)).toBeChecked();
  await expect(card(page).getByRole("checkbox")).toHaveCount(8);
  await expect(page.getByText("not stored").first()).toBeVisible(); // the live 1-second column
  await expect(page.getByText("1-second readings", { exact: false }).first()).toBeVisible();
  await expect(save(page)).toBeDisabled();
  await card(page).screenshot({ path: "test-results/market-data-card.png" });
});

test("no deployment: an interval change saves straight away", async ({ page, puts }) => {
  await open(page, puts, null, false);
  await box(page, BTC, "10-SECOND").uncheck();
  await expect(page.getByText("The trading node restarts")).toBeVisible();
  await save(page).click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toEqual({
    second_intervals: { [BTC]: ["5-SECOND", "15-SECOND", "30-SECOND"], [ETH]: INTERVALS },
    retention_days: 7,
  });
});

test("retention only: no restart notice, no prompt even with a deployment", async ({ page, puts }) => {
  await open(page, puts, DEMO, false);
  await card(page).getByLabel("Retention (days)").fill("30");
  await expect(page.getByText("Only the retention changes: nothing restarts.")).toBeVisible();
  await save(page).click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toMatchObject({ retention_days: 30 });
  expect(puts[0]).not.toHaveProperty("acknowledge_restart");
});

test("retention outside 1-90 is refused in the form", async ({ page, puts }) => {
  await open(page, puts, null, false);
  for (const bad of ["0", "91", "7.5", "abc", ""]) {
    await card(page).getByLabel("Retention (days)").fill(bad);
    await expect(page.getByText("Retention must be a whole number of days from 1 to 90.")).toBeVisible();
    await expect(save(page)).toBeDisabled();
  }
  expect(puts).toHaveLength(0);
});

test("active demo deployment: the restart must be acknowledged", async ({ page, puts }) => {
  await open(page, puts, DEMO, false);
  await box(page, ETH, "5-SECOND").uncheck();
  await save(page).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("resumes automatically");
  const confirm = dialog.getByRole("button", { name: "Save and restart the node" });
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("checkbox").check();
  await expect(confirm).toBeEnabled();
  await confirm.click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toMatchObject({ acknowledge_restart: true });
  expect(puts[0]).not.toHaveProperty("password");
});

test("order-placing real deployment: password and acknowledgement, with the unprotected-positions warning", async ({ page, puts }) => {
  await open(page, puts, TESTNET, true);
  await box(page, BTC, "30-SECOND").uncheck();
  await save(page).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("UNPROTECTED");
  await expect(dialog).toContainText("Resume");
  const confirm = dialog.getByRole("button", { name: "Save and restart the node" });
  await dialog.getByRole("checkbox").check();
  await expect(confirm).toBeDisabled(); // the password is still missing
  await dialog.locator('input[type="password"]').fill("not-the-real-password");
  await expect(confirm).toBeEnabled();
  await confirm.click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toMatchObject({ acknowledge_restart: true, password: "not-the-real-password" });
});

test("lowering the retention warns that older candles will be deleted; raising it does not", async ({ page, puts }) => {
  await open(page, puts, null, false);
  await card(page).getByLabel("Retention (days)").fill("30");
  await expect(card(page).getByText("will be permanently deleted")).toHaveCount(0);
  await card(page).getByLabel("Retention (days)").fill("3");
  await expect(card(page).getByText("Second candles older than 3 days will be permanently deleted at the next daily retention run.")).toBeVisible();
});
