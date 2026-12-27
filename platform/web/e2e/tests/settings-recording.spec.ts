// Patch D73: Settings -> Market data -> Live candle recording (it was RECORD_BARS, RECORD_BAR_SPEC and
// RECORD_SECOND_BARS in the .env file). The card shows what is saved, what the node runs now and what waits for the
// node's next start; a save never restarts anything. /api is mocked: the PUT body is what the app would send.

import { expect, test as base, type Page } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const INTERVALS = ["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"];
const SPECS = ["1-MINUTE-LAST", "3-MINUTE-LAST", "5-MINUTE-LAST", "15-MINUTE-LAST", "30-MINUTE-LAST", "1-HOUR-LAST", "2-HOUR-LAST", "4-HOUR-LAST", "6-HOUR-LAST", "12-HOUR-LAST", "1-DAY-LAST"];
const RUNNING = { enabled: true, bar_spec: "1-MINUTE-LAST", second_bars: true };

type Rec = {
  stored: Record<string, unknown>;
  effective: typeof RUNNING;
  running: typeof RUNNING | null;
  waiting: Record<string, unknown>;
  pending: boolean;
  problems: string[];
};

function recording(over: Partial<Rec> = {}) {
  return {
    stored: { enabled: null, bar_spec: null, second_bars: null },
    env_default: RUNNING,
    effective: RUNNING,
    sources: { enabled: "env", bar_spec: "env", second_bars: "env" },
    running: RUNNING,
    pending: false,
    waiting: {},
    problems: [],
    bar_specs: SPECS,
    applies: "next_start",
    note: "Recording is read when the node starts.",
    ...over,
  };
}

function doc(rec: unknown) {
  return {
    pending: false,
    intervals: INTERVALS,
    live_interval: "1-SECOND",
    retention: { days: 7, default: 7, min: 1, max: 90, last_run: null, deleted_rows_total: 0 },
    record: { instruments: [BTC], source: "env", env_default: [BTC], max: 20 },
    instruments: [
      {
        instrument_id: BTC,
        source: "recorded",
        intervals: INTERVALS,
        explicit: false,
        live: { bar_type: `${BTC}-1-SECOND-LAST-INTERNAL`, state: "live", last_bar: "2026-11-04T15:00:00Z", stream_entries: 10, stored: false },
        series: [],
      },
    ],
    node: { available: true, recording: true, second_candles_enabled: true, applied: true },
    recorder: { alive: true, dropped_by_reason: {}, last_error: null },
    restart: { active_deployment: null, password_required: false, note: "" },
    notes: [],
    ...(rec === undefined ? {} : { recording: rec }),
  };
}

const test = base.extend<{ puts: Record<string, unknown>[] }>({
  puts: async ({ page }, use) => {
    await mockApi(page);
    await use([]);
  },
});

async function open(page: Page, puts: Record<string, unknown>[], rec: unknown, put: { status: number; body: unknown } = { status: 200, body: { saved: true, changed: true, node_restarts: false } }) {
  await page.route("**/api/settings/market-data/recording", async (route) => {
    puts.push(route.request().postDataJSON());
    return route.fulfill({ status: put.status, contentType: "application/json", body: JSON.stringify(put.body) });
  });
  await page.route("**/api/settings/market-data", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(doc(rec)) }));
  await page.goto("/settings");
  await expect(page.getByText("1-second readings are live only and never stored.")).toBeVisible();
}

const card = (page: Page) => page.locator("section.panel", { has: page.getByRole("heading", { name: "Market data" }) });
const controls = (page: Page) => card(page).getByTestId("recording-controls");

test("the controls show what the node will use and say that a change waits for the next start", async ({ page, puts }) => {
  await open(page, puts, recording());
  await expect(controls(page)).toContainText("Live candle recording");
  await expect(page.getByTestId("recording-enabled")).toBeChecked();
  await expect(page.getByTestId("recording-spec")).toHaveValue("1-MINUTE-LAST");
  await expect(page.getByTestId("recording-second")).toBeChecked();
  await expect(controls(page)).toContainText("takes effect when the node next starts");
  await expect(controls(page)).toContainText("saving never restarts the node");
  await expect(page.getByTestId("recording-save")).toBeDisabled();
  await expect(page.getByTestId("recording-reset")).toHaveCount(0); // nothing saved here yet
  // no .env file, no docker command anywhere on the card
  await expect(card(page)).not.toContainText("RECORD_BARS");
  await expect(card(page)).not.toContainText("docker");
  await expect(controls(page)).not.toContainText(".env");
});

test("switching recording off sends only that change and never asks for a password or a restart", async ({ page, puts }) => {
  await open(page, puts, recording());
  await page.getByTestId("recording-enabled").uncheck();
  await expect(page.getByTestId("recording-spec")).toBeDisabled();
  await page.getByTestId("recording-save").click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toEqual({ enabled: false });
  await expect(page.getByRole("dialog")).toHaveCount(0);
});

test("a candle size change sends the size only", async ({ page, puts }) => {
  await open(page, puts, recording());
  await page.getByTestId("recording-spec").selectOption("5-MINUTE-LAST");
  await page.getByTestId("recording-second").uncheck();
  await page.getByTestId("recording-save").click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toEqual({ bar_spec: "5-MINUTE-LAST", second_bars: false });
});

test("a saved value the node has not started with yet is shown as waiting, with both values", async ({ page, puts }) => {
  const rec = recording({
    stored: { enabled: false, bar_spec: null, second_bars: null },
    effective: { ...RUNNING, enabled: false },
    waiting: { enabled: false },
    pending: true,
  });
  await open(page, puts, rec);
  const note = page.getByTestId("recording-pending");
  await expect(note).toContainText("This applies when the node next starts");
  await expect(note).toContainText("the node runs it on, waiting off");
  await expect(page.getByTestId("recording-enabled")).not.toBeChecked();
  await expect(page.getByTestId("recording-reset")).toBeVisible();
});

test("the default button forgets what was saved", async ({ page, puts }) => {
  await open(page, puts, recording({ stored: { enabled: true, bar_spec: null, second_bars: null } }));
  await page.getByTestId("recording-reset").click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toEqual({ reset: true });
});

test("a refusal of the API is shown in plain words", async ({ page, puts }) => {
  await open(page, puts, recording(), { status: 422, body: { error: "bad_recording", message: "recording.bar_spec '7-HOUR-LAST' is not streamable by Bybit" } });
  await page.getByTestId("recording-spec").selectOption("3-MINUTE-LAST");
  await page.getByTestId("recording-save").click();
  await expect(controls(page)).toContainText("not streamable by Bybit");
});

test("a saved value that is not valid is reported and ignored", async ({ page, puts }) => {
  await open(page, puts, recording({ problems: ["recording.enabled must be true or false"] }));
  await expect(page.getByTestId("recording-problems")).toContainText("is not valid and is ignored");
  await expect(page.getByTestId("recording-problems")).toContainText("recording.enabled must be true or false");
});

test("an API from before the patch: no controls, and no instruction to edit the .env file or run docker", async ({ page, puts }) => {
  await page.route("**/api/settings/market-data", (route) => {
    const body = doc(undefined);
    body.node.recording = false;
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto("/settings");
  await expect(page.getByText("1-second readings are live only and never stored.")).toBeVisible();
  await expect(page.getByTestId("recording-controls")).toHaveCount(0);
  const note = card(page).getByText("The node is not recording bars");
  await expect(note).toBeVisible();
  await expect(note).not.toContainText(".env");
  await expect(card(page)).not.toContainText("RECORD_BARS");
  await expect(card(page)).not.toContainText("docker");
  void puts;
});
