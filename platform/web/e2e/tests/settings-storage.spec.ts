// Patch D81: Settings -> Storage. The block shows how many backtests are stored and their size, what a cleanup would remove
// (a checkbox per group, all ticked) and what is kept and why. One button, one confirmation that names the number, no
// typed phrase and no password. The cleanup runs on the server: the block follows its progress and then shows the result
// and the new figures. Also: nothing to remove, a second start (409), an older API, a failing read. /api is mocked.

import { expect, test, type Page, type Route } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const GB = 1024 ** 3;
const json = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const REMOVE = ["deleted_strategies", "stuck", "orphan_files"];
const KEPT = ["deployed", "comparisons", "in_progress", "manual", "other"];

type G = { count: number; bytes: number };
function doc(groups: Record<string, G>, cleanup: Record<string, unknown> = { state: "idle" }) {
  const all: Record<string, unknown> = {};
  for (const name of [...REMOVE, ...KEPT]) {
    const g = groups[name] ?? { count: 0, bytes: 0 };
    all[name] = { kind: REMOVE.includes(name) ? "remove" : "kept", count: g.count, bytes: g.bytes, trace_bytes: 0 };
  }
  const count = Object.values(groups).reduce((n, g) => n + g.count, 0);
  const bytes = Object.values(groups).reduce((n, g) => n + g.bytes, 0);
  return { totals: { backtests: count, bytes, trace_bytes: 0 }, groups: all, cleanup };
}

const FULL = {
  deleted_strategies: { count: 1200, bytes: 3 * GB },
  stuck: { count: 7, bytes: 0 },
  orphan_files: { count: 0, bytes: 0 },
  deployed: { count: 100, bytes: 0.2 * GB },
  manual: { count: 500, bytes: 1 * GB },
};

interface Sim {
  gets: number;
  posts: Record<string, unknown>[];
  /** what the next GET answers (the test moves it on) */
  current: unknown;
  postReply: { status: number; body: unknown } | null;
}

async function open(page: Page, first: unknown, opts: { getStatus?: number } = {}): Promise<Sim> {
  await mockApi(page);
  const sim: Sim = { gets: 0, posts: [], current: first, postReply: null };
  await page.route("**/api/storage/backtests**", async (route) => {
    const req = route.request();
    if (req.method() === "POST") {
      sim.posts.push(req.postDataJSON() as Record<string, unknown>);
      const r = sim.postReply ?? { status: 202, body: { cleanup: { state: "running", total: null, removed: 0, bytes_freed: 0, failures: 0, by_group: {} } } };
      return json(route, r.body, r.status);
    }
    sim.gets++;
    if (opts.getStatus) return json(route, { error: "x", message: "x" }, opts.getStatus);
    return json(route, sim.current);
  });
  await page.goto("/settings");
  await expect(page.getByTestId("settings-card-storage")).toBeVisible();
  return sim;
}

const tick = (page: Page, g: string) => page.getByTestId(`storage-tick-${g}`);

test("it shows what is stored, what would go (all ticked) and what is kept with a reason each", async ({ page }) => {
  await open(page, doc(FULL));
  await expect(page.getByTestId("storage-totals")).toContainText("1,807 backtests are stored");
  await expect(page.getByTestId("storage-totals")).toContainText("GB");
  for (const g of REMOVE) await expect(tick(page, g)).toBeChecked();
  await expect(page.getByTestId("storage-count-deleted_strategies")).toHaveText("1,200");
  await expect(page.getByTestId("storage-size-deleted_strategies")).toHaveText("3.00 GB");
  for (const g of KEPT) await expect(page.getByTestId(`storage-kept-${g}`), g).toBeVisible();
  await expect(page.getByTestId("storage-kept-manual")).toContainText("500");
  await expect(page.getByTestId("storage-kept-manual")).toContainText("Started on the Backtest page, on a strategy that still exists.");
  await expect(page.getByTestId("storage-note")).toContainText("frees space inside the lab's storage");
  await expect(page.getByTestId("storage-note")).toContainText("A removed backtest cannot be opened again");
  await expect(page.getByTestId("storage-clean")).toBeEnabled();
  await expect(page.getByTestId("storage-why-off")).toHaveCount(0);
});

test("one preview, one confirming click: the dialog names the number, there is no typed phrase and no password", async ({ page }) => {
  const sim = await open(page, doc(FULL));
  await page.getByTestId("storage-clean").click();
  const dlg = page.getByRole("dialog");
  await expect(dlg).toBeVisible();
  await expect(page.getByTestId("storage-confirm-deleted_strategies")).toContainText("1,200 (3.00 GB)");
  await expect(page.getByTestId("storage-confirm-stuck")).toContainText("7");
  await expect(page.getByTestId("storage-confirm-orphan_files")).toHaveCount(0); // nothing in it
  await expect(page.getByTestId("storage-confirm-total")).toContainText("1,207");
  await expect(dlg).toContainText("This cannot be undone.");
  await expect(dlg.getByRole("textbox")).toHaveCount(0);
  await expect(dlg.locator('input[type="password"]')).toHaveCount(0);
  await expect(dlg.getByRole("button", { name: "Delete 1,207 backtests" })).toBeEnabled();
  // Cancel sends nothing
  await dlg.getByRole("button", { name: "Cancel" }).click();
  await expect(dlg).toHaveCount(0);
  expect(sim.posts).toEqual([]);
});

test("unticking a group changes the number in the confirmation and the request", async ({ page }) => {
  const sim = await open(page, doc(FULL));
  await tick(page, "deleted_strategies").uncheck();
  await page.getByTestId("storage-clean").click();
  const dlg = page.getByRole("dialog");
  await expect(page.getByTestId("storage-confirm-deleted_strategies")).toHaveCount(0);
  await expect(dlg.getByRole("button", { name: "Delete 7 backtests" })).toBeVisible();
  await dlg.getByRole("button", { name: "Delete 7 backtests" }).click();
  await expect.poll(() => sim.posts.length).toBe(1);
  expect(sim.posts[0]).toEqual({ groups: ["stuck"], expected: { stuck: 7 } });
});

test("the whole flow: confirm, progress, then what was removed and the new figures", async ({ page }) => {
  const sim = await open(page, doc(FULL));
  await page.getByTestId("storage-clean").click();
  sim.current = doc(FULL, { state: "running", total: 1207, removed: 600, bytes_freed: 2 * GB, failures: 0, by_group: { deleted_strategies: 600 } });
  await page.getByRole("dialog").getByRole("button", { name: "Delete 1,207 backtests" }).click();
  await expect.poll(() => sim.posts.length).toBe(1);
  expect(sim.posts[0]).toEqual({ groups: ["deleted_strategies", "stuck"], expected: { deleted_strategies: 1200, stuck: 7 } });
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByTestId("storage-progress-text")).toHaveText("Removed 600 of 1,207");
  await expect(page.getByTestId("storage-badge")).toHaveText("cleaning up");
  await expect(page.getByTestId("storage-clean")).toBeDisabled();
  await expect(page.getByTestId("storage-why-off")).toHaveText("A cleanup is running.");
  await expect(tick(page, "stuck")).toBeDisabled();
  // it ends: the server shows the new figures
  const after = { ...FULL, deleted_strategies: { count: 0, bytes: 0 }, stuck: { count: 0, bytes: 0 } };
  sim.current = doc(after, { state: "done", total: 1207, removed: 1207, bytes_freed: 3 * GB, failures: 0, by_group: { deleted_strategies: 1200, stuck: 7 } });
  await expect(page.getByTestId("storage-result")).toHaveText("Removed 1,207 backtests and freed 3.00 GB.", { timeout: 15_000 });
  await expect(page.getByTestId("storage-progress")).toHaveCount(0);
  await expect(page.getByTestId("storage-totals")).toContainText("600 backtests are stored");
  await expect(page.getByTestId("storage-count-deleted_strategies")).toHaveText("0");
  await expect(page.getByTestId("storage-clean")).toBeDisabled();
  await expect(page.getByTestId("storage-why-off")).toHaveText("There is nothing to clean up.");
});

test("a failed cleanup says what was removed before it stopped", async ({ page }) => {
  await open(page, doc(FULL, { state: "failed", total: 100, removed: 40, bytes_freed: 1024 ** 2 * 5, failures: 3 }));
  await expect(page.getByTestId("storage-result")).toContainText("stopped with an error after removing 40 backtests");
  await expect(page.getByTestId("storage-clean")).toBeEnabled(); // it can be run again
});

test("nothing to remove: the button is off and says why", async ({ page }) => {
  await open(page, doc({ manual: { count: 12, bytes: 1024 ** 2 } }));
  await expect(page.getByTestId("storage-clean")).toBeDisabled();
  await expect(page.getByTestId("storage-why-off")).toHaveText("There is nothing to clean up.");
});

test("with every group unticked the button is off and says why", async ({ page }) => {
  await open(page, doc(FULL));
  for (const g of REMOVE) await tick(page, g).uncheck();
  await expect(page.getByTestId("storage-clean")).toBeDisabled();
  await expect(page.getByTestId("storage-why-off")).toHaveText("Tick a group that has something in it.");
  await tick(page, "stuck").check();
  await expect(page.getByTestId("storage-clean")).toBeEnabled();
});

test("a second start while one runs (409) closes the dialog and shows the running cleanup", async ({ page }) => {
  const sim = await open(page, doc(FULL));
  sim.postReply = { status: 409, body: { error: "cleanup_running", message: "a cleanup is already running" } };
  await page.getByTestId("storage-clean").click();
  sim.current = doc(FULL, { state: "running", total: 100, removed: 10, bytes_freed: 100, failures: 0, by_group: {} });
  await page.getByRole("dialog").getByRole("button", { name: /^Delete / }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByTestId("storage-progress-text")).toHaveText("Removed 10 of 100");
});

test("a refused start (not the 409) shows the error and keeps the block usable", async ({ page }) => {
  const sim = await open(page, doc(FULL));
  sim.postReply = { status: 403, body: { error: "forbidden", message: "this route is not available to this session" } };
  await page.getByTestId("storage-clean").click();
  await page.getByRole("dialog").getByRole("button", { name: /^Delete / }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByTestId("storage-card").getByRole("alert")).toBeVisible();
  await expect(page.getByTestId("storage-clean")).toBeEnabled();
});

test("an older API without the endpoint: a plain note, and the rest of the page works", async ({ page }) => {
  await open(page, null, { getStatus: 404 });
  await expect(page.getByTestId("storage-unavailable")).toHaveText("The storage cleanup is not available in this API version.");
  await expect(page.getByTestId("settings-card-paper")).toBeVisible();
});

test("a failing read shows an error with Try again", async ({ page }) => {
  const sim = await open(page, null, { getStatus: 500 });
  await expect(page.getByTestId("storage-load-error")).toBeVisible();
  const before = sim.gets;
  await page.getByTestId("storage-card").getByRole("button", { name: "Try again" }).click();
  await expect.poll(() => sim.gets).toBeGreaterThan(before);
});

test("the server found more than the owner confirmed (409 plan_changed): nothing is removed, the card shows the new figures and asks again", async ({ page }) => {
  const sim = await open(page, doc(FULL));
  sim.postReply = { status: 409, body: { error: "plan_changed", message: "there is more to remove than you confirmed; nothing was removed", counts: { deleted_strategies: 2000, stuck: 7 } } };
  await page.getByTestId("storage-clean").click();
  await page.getByRole("dialog").getByRole("button", { name: "Delete 1,207 backtests" }).click();
  await expect.poll(() => sim.posts.length).toBe(1);
  expect(sim.posts[0]).toMatchObject({ expected: { deleted_strategies: 1200 } });
  sim.current = doc({ ...FULL, deleted_strategies: { count: 2000, bytes: 5 * GB } });
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByTestId("storage-changed")).toContainText("nothing was removed");
  await expect(page.getByTestId("storage-count-deleted_strategies")).toHaveText("2,000");
  // one more click on the same button, with the new number, and this time the server accepts
  sim.postReply = null;
  await page.getByTestId("storage-clean").click();
  await page.getByRole("dialog").getByRole("button", { name: "Delete 2,007 backtests" }).click();
  await expect.poll(() => sim.posts.length).toBe(2);
  expect(sim.posts[1]).toMatchObject({ groups: ["deleted_strategies", "stuck"], expected: { deleted_strategies: 2000, stuck: 7 } });
  await expect(page.getByTestId("storage-changed")).toHaveCount(0);
});

test("leftover files are named apart: the button counts backtests only", async ({ page }) => {
  await open(page, doc({ ...FULL, orphan_files: { count: 4, bytes: 4096 } }));
  await page.getByTestId("storage-clean").click();
  const dlg = page.getByRole("dialog");
  await expect(page.getByTestId("storage-confirm-total")).toContainText("1,207 backtests and 4 leftover files");
  await expect(dlg.getByRole("button", { name: "Delete 1,207 backtests" })).toBeVisible();
});
