// Patch 5.3: Settings -> Kronos forecasts. One row per bar interval with a whole-number "Every N bars" input
// (validated in the browser), the built-in default next to it, a marker when it differs, Reset to defaults,
// Save (the PUT body is what the app sends: the full set of values), and the status line of the optional
// forecaster. Also: a failing GET (the page still works), an older API without the endpoint (404) and a
// failing save. /api is mocked.

import { expect, test as base, type Page, type Route } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const INTERVALS = ["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND", "1-MINUTE", "3-MINUTE", "5-MINUTE", "15-MINUTE", "30-MINUTE", "1-HOUR", "2-HOUR", "4-HOUR", "6-HOUR", "12-HOUR", "1-DAY"];
const DEFAULTS: Record<string, number> = {
  "5-SECOND": 180,
  "10-SECOND": 90,
  "15-SECOND": 60,
  "30-SECOND": 30,
  "1-MINUTE": 15,
  "3-MINUTE": 5,
  "5-MINUTE": 5,
  "15-MINUTE": 1,
  "30-MINUTE": 1,
  "1-HOUR": 1,
  "2-HOUR": 1,
  "4-HOUR": 1,
  "6-HOUR": 1,
  "12-HOUR": 1,
  "1-DAY": 1,
};
const MODEL = "NeoQuasar/Kronos-small@901c26c1332695a2a8f243eb2f37243a37bea320";

function doc(over: { every_n?: Record<string, number>; forecaster?: Record<string, unknown>; engine?: Record<string, unknown> } = {}) {
  const every_n = { ...DEFAULTS, ...(over.every_n ?? {}) };
  return {
    intervals: INTERVALS,
    every_n,
    defaults: DEFAULTS,
    custom: INTERVALS.filter((i) => every_n[i] !== DEFAULTS[i]),
    min: 1,
    max: 1000,
    forecaster: { configured: true, reachable: true, message: "", model: MODEL, ...(over.forecaster ?? {}) },
    ...(over.engine ? { engine: over.engine } : {}),
  };
}

const json = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const test = base.extend<{ puts: Record<string, unknown>[] }>({
  puts: async ({ page }, use) => {
    await mockApi(page);
    await use([]);
  },
});

type Reply = { status: number; body: unknown } | ((req: { method: string; body: Record<string, unknown> | null }) => { status: number; body: unknown });

/** Scripted GET / PUT /api/settings/forecast: PUT bodies are recorded in `puts`, the answer defaults to the saved values. */
async function open(page: Page, puts: Record<string, unknown>[], get: Reply, put?: Reply) {
  await page.route("**/api/settings/forecast", async (route) => {
    const req = route.request();
    const isPut = req.method() === "PUT";
    const body = isPut ? (req.postDataJSON() as Record<string, unknown>) : null;
    if (isPut) puts.push(body!);
    const reply = isPut && put ? put : get;
    const r = typeof reply === "function" ? reply({ method: req.method(), body }) : reply;
    return json(route, r.body, r.status);
  });
  await page.goto("/settings");
}

const card = (page: Page) => page.locator("section.panel", { has: page.getByRole("heading", { name: "Kronos forecasts" }) });
const input = (page: Page, interval: string) => page.getByTestId(`forecast-input-${interval}`);
const save = (page: Page) => page.getByTestId("forecast-save");

test("one row per interval with the effective value, the built-in default and a marker only where it differs", async ({ page, puts }) => {
  await open(page, puts, { status: 200, body: doc({ every_n: { "1-MINUTE": 20 } }) });
  await expect(card(page)).toBeVisible();
  await expect(page.getByTestId("forecast-table").locator("tbody tr")).toHaveCount(INTERVALS.length);
  for (const i of INTERVALS) {
    await expect(input(page, i), i).toHaveValue(String(i === "1-MINUTE" ? 20 : DEFAULTS[i]));
    await expect(page.getByTestId(`forecast-default-${i}`), i).toHaveText(`default ${DEFAULTS[i]}`);
  }
  await expect(page.getByTestId("forecast-row-1-MINUTE")).toContainText("1 minute");
  await expect(page.getByTestId("forecast-row-5-SECOND")).toContainText("5 seconds");
  await expect(page.locator('[data-testid^="forecast-custom-"]')).toHaveCount(1);
  await expect(page.getByTestId("forecast-custom-1-MINUTE")).toBeVisible();
  await expect(page.getByTestId("forecast-explain")).toContainText("refreshed every N bars and held in between");
  await expect(page.getByTestId("forecast-explain")).toContainText("A running strategy keeps the value it started with");
  await expect(save(page)).toBeDisabled();
  await expect(page.getByTestId("forecast-reset")).toBeEnabled();
  await card(page).screenshot({ path: "test-results/kronos-forecast-card.png" });
});

test("a reachable forecaster shows its model; an unreachable one shows the message and that it starts with the lab", async ({ page, puts }) => {
  await open(page, puts, { status: 200, body: doc() });
  await expect(page.getByTestId("forecast-status")).toContainText("Forecaster reachable");
  await expect(page.getByTestId("forecast-model")).toContainText(MODEL);
  await expect(page.getByTestId("forecast-badge")).toHaveText("forecaster reachable");
  await expect(page.getByTestId("forecast-status")).toContainText("starts with the lab by itself");
  await expect(page.getByTestId("forecast-status")).not.toContainText("docker");
});

test("Patch D61: the card names the forecast engine and how many stored forecasts belong to it", async ({ page, puts }) => {
  const engine = {
    name: "fast",
    label: "fast (version d61-1)",
    text: "Forecast engine: fast (version d61-1)",
    ready: true,
    fingerprint: "0123456789ab",
    batch_workers: 6,
    stored_current: 600,
    stored_other: 48213,
    changed_from: "exact",
  };
  await open(page, puts, { status: 200, body: doc({ engine }) });
  await expect(page.getByTestId("forecast-engine")).toContainText("Forecast engine: fast (version d61-1)");
  await expect(page.getByTestId("forecast-engine")).toContainText("600 stored forecasts belong to this engine");
  await expect(page.getByTestId("forecast-engine")).toContainText("48,213 belong to other engines (kept, not used)");
});

test("an API older than D61 sends no engine: the card shows no engine line", async ({ page, puts }) => {
  await open(page, puts, { status: 200, body: doc() });
  await expect(page.getByTestId("forecast-status")).toBeVisible();
  await expect(page.getByTestId("forecast-engine")).toHaveCount(0);
});

test("an unreachable forecaster: the message is shown and the starts-with-the-lab hint stays", async ({ page, puts }) => {
  const message = "forecaster not reachable: connection refused";
  await open(page, puts, { status: 200, body: doc({ forecaster: { reachable: false, message, model: null } }) });
  await expect(page.getByTestId("forecast-status")).toContainText("Forecaster not reachable");
  await expect(page.getByTestId("forecast-status")).toContainText(message);
  await expect(page.getByTestId("forecast-status")).toContainText("starts with the lab by itself");
  await expect(page.getByTestId("forecast-status")).not.toContainText("docker");
  await expect(page.getByTestId("forecast-model")).toHaveCount(0);
  await expect(page.getByTestId("forecast-badge")).toHaveText("forecaster not reachable");
  // the inputs still work
  await expect(input(page, "1-MINUTE")).toBeEnabled();
});

test("editing sends the full set of values; the saved document replaces the form", async ({ page, puts }) => {
  await open(page, puts, { status: 200, body: doc() }, ({ body }) => ({ status: 200, body: doc({ every_n: (body as { every_n: Record<string, number> }).every_n }) }));
  await expect(input(page, "1-MINUTE")).toHaveValue("15");
  await input(page, "1-MINUTE").fill("20");
  await input(page, "5-MINUTE").fill("3");
  await expect(page.getByTestId("forecast-custom-1-MINUTE")).toBeVisible();
  await expect(page.getByTestId("forecast-custom-5-MINUTE")).toBeVisible();
  await expect(save(page)).toBeEnabled();
  await save(page).click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toEqual({ every_n: { ...DEFAULTS, "1-MINUTE": 20, "5-MINUTE": 3 } });
  // saved: the form shows the answer, nothing left to save
  await expect(save(page)).toBeDisabled();
  await expect(input(page, "1-MINUTE")).toHaveValue("20");
  await expect(page.getByTestId("forecast-custom-1-MINUTE")).toBeVisible();
  await expect(page.getByText("Kronos forecast settings saved")).toBeVisible();
});

test("invalid values are named per row and Save stays disabled; nothing is sent", async ({ page, puts }) => {
  await open(page, puts, { status: 200, body: doc() });
  const cases: [string, RegExp][] = [
    ["0", /Minimum is 1/],
    ["1001", /Maximum is 1000/],
    ["1.5", /whole number/],
    ["-2", /whole number/],
    ["abc", /whole number/],
    ["", /Enter a whole number/],
  ];
  for (const [value, message] of cases) {
    await input(page, "1-HOUR").fill(value);
    await expect(page.getByTestId("forecast-error-1-HOUR"), value).toHaveText(message);
    await expect(save(page), value).toBeDisabled();
  }
  // a second bad row keeps Save disabled until both are fixed
  await input(page, "1-MINUTE").fill("0");
  await input(page, "1-HOUR").fill("2");
  await expect(page.getByTestId("forecast-error-1-HOUR")).toHaveCount(0);
  await expect(save(page)).toBeDisabled();
  await input(page, "1-MINUTE").fill("16");
  await expect(save(page)).toBeEnabled();
  expect(puts).toHaveLength(0);
  // Revert drops the draft
  await page.getByTestId("forecast-revert").click();
  await expect(input(page, "1-MINUTE")).toHaveValue("15");
  await expect(input(page, "1-HOUR")).toHaveValue("1");
});

test("Reset to defaults refills every row and saves the built-in values", async ({ page, puts }) => {
  const custom = { "1-MINUTE": 20, "5-MINUTE": 3, "1-DAY": 7 };
  await open(page, puts, { status: 200, body: doc({ every_n: custom }) }, ({ body }) => ({ status: 200, body: doc({ every_n: (body as { every_n: Record<string, number> }).every_n }) }));
  await expect(page.locator('[data-testid^="forecast-custom-"]')).toHaveCount(3);
  await page.getByTestId("forecast-reset").click();
  for (const i of INTERVALS) await expect(input(page, i), i).toHaveValue(String(DEFAULTS[i]));
  await expect(page.locator('[data-testid^="forecast-custom-"]')).toHaveCount(0);
  await expect(page.getByTestId("forecast-reset")).toBeDisabled();
  await expect(save(page)).toBeEnabled(); // the stored values still differ
  await save(page).click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toEqual({ every_n: DEFAULTS });
  await expect(save(page)).toBeDisabled();
});

test("a failing GET shows an error in the card; the rest of the Settings page still works", async ({ page, puts }) => {
  await open(page, puts, { status: 500, body: { error: "internal_error", message: "boom" } });
  await expect(page.getByTestId("forecast-load-error")).toContainText("Could not load the Kronos forecast settings");
  await expect(page.getByTestId("forecast-table")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Settings", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Market data" })).toBeVisible();
});

test("an older API without the endpoint (404): the card says it is not available in this API version", async ({ page, puts }) => {
  await open(page, puts, { status: 404, body: { error: "not_found", message: "no such route" } });
  await expect(page.getByTestId("forecast-unavailable")).toHaveText("Kronos forecast settings are not available in this API version.");
  await expect(page.getByTestId("forecast-load-error")).toHaveCount(0);
  await expect(page.getByTestId("forecast-table")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Settings", exact: true })).toBeVisible();
});

test("a rejected or failed save shows the error and keeps the edit", async ({ page, puts }) => {
  let answer: { status: number; body: unknown } = { status: 422, body: { error: "bad_forecast_settings", message: "every_n for 1-MINUTE must be 1..1000" } };
  await open(page, puts, { status: 200, body: doc() }, () => answer);
  await input(page, "1-MINUTE").fill("20");
  await save(page).click();
  await expect(card(page).getByRole("alert").filter({ hasText: "every_n for 1-MINUTE must be 1..1000" })).toBeVisible();
  await expect(input(page, "1-MINUTE")).toHaveValue("20");
  await expect(save(page)).toBeEnabled();
  expect(puts).toHaveLength(1);
  // a server error, then a retry that works
  answer = { status: 500, body: { error: "internal_error", message: "The platform API failed." } };
  await save(page).click();
  await expect(card(page).getByRole("alert").filter({ hasText: "The platform API failed." })).toBeVisible();
  answer = { status: 200, body: doc({ every_n: { "1-MINUTE": 20 } }) };
  await save(page).click();
  await expect(save(page)).toBeDisabled();
  await expect(card(page).getByRole("alert")).toHaveCount(0);
  expect(puts).toHaveLength(3);
  expect(puts[2]).toEqual({ every_n: { ...DEFAULTS, "1-MINUTE": 20 } });
});
