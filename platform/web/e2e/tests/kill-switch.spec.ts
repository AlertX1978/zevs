// Patch 3.3: isolation and risk for several deployments (DEPLOYMENT_ENGINE=multi). Every deployment shows its order
// budget, who enforces its per-order cap, how long its handlers take on the shared event loop and its alerts, on the Deploy
// page and on the Monitor; and it has a Kill button, the emergency stop of ONE deployment (new orders off, orders
// cancelled, positions closed with market orders, strategy removed). The confirm dialog needs no phrase, on mainnet
// either. /api and the dashboard are mocked; the asserted data is what the app sends and shows.

import { expect, test, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";

const now = 1_800_000_000;
const T0 = 1_800_000_000;
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const ok = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const strategy = { id: STRATEGY_ID, name: "EMA risk", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: true };

const quiet = { calls: 120, p50_ms: 0.4, p99_ms: 2.5, max_ms: 8.1, alert: null, paused: null };
const budget = { rate_per_sec: 10, own_rate_per_sec: 10, share_per_sec: 10, node_rate_per_sec: 20, alert: null };

function instance(coin: string, slot: string, over: Record<string, unknown> = {}) {
  return { instrument_id: coin, slot, nautilus_strategy_id: `GraphStrategy-${slot}`, state: "loaded", error: null, risk_cap: "engine+code", risk_cap_note: "the risk engine caps each order of this coin", watchdog: quiet, order_budget: budget, kill: null, since: now, ...over };
}

function deployment(id: string, coin: string, slot: string, over: Record<string, unknown> = {}, inst: Record<string, unknown> = {}) {
  return {
    id, strategy_id: STRATEGY_ID, strategy_version: 1, strategy_name: "EMA risk", code_sha256: "a".repeat(64),
    environment: "demo", instrument_id: coin, instruments: [coin], instrument_count: 1,
    risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
    dry_run: false, flatten_only: false, sizing_leverage: 1, inputs: {}, label: `EMA risk v1 · ${coin.split("-")[0]}`, places_orders: true, state: "active", created_at: now, stopped_at: null, stop_reason: null,
    slot, nautilus_strategy_id: `GraphStrategy-${slot}`,
    paused_restart: false, node_state: "loaded", node_error: null, deployment_state: "running",
    instances: [instance(coin, slot, inst)], alerts: [],
    ...over,
  };
}

const depA = (over: Record<string, unknown> = {}, inst: Record<string, unknown> = {}) => deployment(A, BTC, "AAAAA", over, inst);
const depB = (over: Record<string, unknown> = {}, inst: Record<string, unknown> = {}) => deployment(B, ETH, "BBBBB", over, inst);

const REPORT_STEPS = [
  { step: "disable_new_orders", ok: true, detail: "entry orders are refused by the node's guard" },
  { step: "cleanup_orders", ok: true, cancel_requests: 0 },
  { step: "cancel_orders", ok: true, opened: 2, cancelled: 2, remaining: 0 },
  { step: "close_positions", ok: true, opened: 1, closed: 1, remaining: 0 },
  { step: "remove_strategy", ok: true },
];
const DONE = {
  state: "done", kill_id: "k1", ok: true, deployment_id: A, orders_cancelled: 2, orders_remaining: 0, positions_closed: 1, positions_remaining: 0, errors: [],
  instances: [{ instrument_id: BTC, ok: true, steps: REPORT_STEPS, errors: [], orders_cancelled: 2, positions_closed: 1 }],
};

interface Seen { kills: { path: string; body: unknown }[]; gets: number; errors: string[] }
interface Options { active?: Record<string, unknown>[]; engine?: "single" | "multi"; post?: (n: number) => { status: number; body: unknown }; status?: () => unknown }

async function setup(page: Page, opts: Options = {}): Promise<Seen> {
  const seen: Seen = { kills: [], gets: 0, errors: [] };
  page.on("pageerror", (e) => seen.errors.push(e.message));
  await mockApi(page);
  const engine = opts.engine ?? "multi";
  let active = opts.active ?? [depA(), depB()];
  const settings = { ...baseSettings, mode: { ...baseSettings.mode, selected: "demo", running: "demo", running_paper: true } };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace(/^\/api/, "");
    const killPath = path.match(/^\/deployments\/([^/]+)\/kill$/);
    if (killPath && req.method() === "POST") {
      seen.kills.push({ path, body: req.postDataJSON() });
      const answer = opts.post ? opts.post(seen.kills.length) : { status: 200, body: DONE };
      if (answer.status === 200) active = active.filter((d) => d.id !== killPath[1]); // the API finalised it: it is gone
      return ok(route, answer.body, answer.status);
    }
    if (killPath && req.method() === "GET") {
      seen.gets += 1;
      const body = opts.status ? opts.status() : DONE;
      if ((body as { state?: string }).state === "done") active = active.filter((d) => d.id !== killPath[1]);
      return ok(route, body);
    }
    if (req.method() === "GET") {
      if (path === "/settings") return ok(route, settings);
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === "/deployments") {
        return ok(route, {
          engine, current: active[0] ?? null, active,
          node: { available: true, age_seconds: 1, engine, mode: "DATA + ACCOUNT", environment: "demo", key_pairs: { demo: true, mainnet: true }, supervisor: { state: "running", restarts: 0 }, deployment: { state: "loaded" } },
          history: [], mainnet_confirm_phrase_required: true,
        });
      }
    }
    return route.fallback();
  });
  const positions = [{ position_id: "P-A", instrument_id: BTC, side: "LONG", quantity: "0.05", avg_px_open: "70000", unrealized_pnl: { amount: "12.5", currency: "USDT", source: "mark" }, strategy_id: "GraphStrategy-AAAAA" }];
  await page.route("**/monitor/api/candles**", (route) => ok(route, { candles: [] }));
  await page.route("**/monitor/api/state", (route) => ok(route, { positions }));
  await page.route("**/monitor/api/equity", (route) => ok(route, { generation: 1, currency: "USDT", points: 0, equity: null, peak: null, drawdown_pct: null, max_drawdown_pct: null, thinned: false, unpriced_positions: 0, series: [], paper: true }));
  await page.route("**/monitor/api/paper-sessions**", (route) => ok(route, { sessions: [], max_sessions: 30 }));
  await page.routeWebSocket(/\/monitor\/ws$/, (ws) => {
    ws.send(JSON.stringify({
      type: "snapshot",
      status: { environment: "demo", paper: true, mode: "DATA+ACCOUNT", msgbus_streams: true, redis_connected: true, redis_error: null, streams: 9, node_age_s: 0.5, heartbeat_age_s: 0.5, node_stale: false, messages: 100 },
      instruments: Object.fromEntries([BTC, ETH].map((id) => [id, { instrument_id: id, quote: { bid: "100.1", ask: "100.2", ts: T0 }, mid: "100.15", spread: "0.1", spread_bps: 1, trade: null, mark: null, index: null, funding: null, age_s: 0.2, history: [[T0, 100.15]] }])),
      accounts: [{ account_id: "BYBIT-PAPER-001", account_type: "MARGIN", source: "stream", updated: T0, balances: [{ currency: "USDT", total: "10000", locked: "0", free: "10000" }] }],
      positions, orders: [], events: [], strategies: {},
    }));
  });
  return seen;
}

const slow = () => depA(
  { alerts: [{ kind: "watchdog", instrument_id: BTC, text: "BTCUSDT: _on_probe_alert took 2500 ms in one call (limit 2000 ms), 3 s ago: it blocks every deployment on this node" }] },
  { watchdog: { calls: 40, p50_ms: 12, p99_ms: 310.4, max_ms: 2500, alert: "_on_probe_alert took 2500 ms in one call (limit 2000 ms), 3 s ago: it blocks every deployment on this node", paused: null } },
);

test("Deploy page: each deployment shows its order budget, who enforces its cap and its handler timing", async ({ page }) => {
  const share = { rate_per_sec: 5, own_rate_per_sec: 10, share_per_sec: 5, node_rate_per_sec: 20, alert: null };
  const seen = await setup(page, { active: [depA({}, { order_budget: share, risk_cap: "code-only", risk_cap_note: "no engine cap for this coin: it was not known when the node started" }), depB({}, { order_budget: share, risk_cap: "engine-cap-lower" })] });
  await page.goto("/deploy");
  const cards = page.getByTestId("deployment-card");
  await expect(cards).toHaveCount(2);
  const a = cards.nth(0).getByTestId("isolation-instance");
  await expect(a.getByTestId("isolation-budget")).toContainText("5 new orders/s (its share of the node's 20/s)");
  await expect(a.getByTestId("isolation-riskcap")).toContainText("code cap only");
  await expect(a.getByTestId("isolation-riskcap")).toHaveAttribute("title", /not known when the node started/);
  await expect(a.getByTestId("isolation-watchdog")).toContainText("p50 0.4 · p99 2.5 · max 8.1 ms");
  await expect(a.getByTestId("isolation-watchdog")).toHaveAttribute("data-alert", "0");
  await expect(cards.nth(1).getByTestId("isolation-riskcap")).toContainText("engine cap LOWER");
  await expect(page.getByTestId("isolation-alert")).toHaveCount(0);
  expect(seen.errors).toEqual([]);
});

test("a dry run has no order budget; an older node without the numbers shows nothing and no error", async ({ page }) => {
  const dry = depB({ dry_run: true }, { order_budget: null, risk_cap: "code-only" });
  const older = { ...depA(), alerts: undefined, instances: [{ instrument_id: BTC, slot: "AAAAA", nautilus_strategy_id: "GraphStrategy-AAAAA", state: "loaded", error: null }] };
  const seen = await setup(page, { active: [older, dry] });
  await page.goto("/deploy");
  const cards = page.getByTestId("deployment-card");
  await expect(cards).toHaveCount(2);
  await expect(cards.nth(0).getByTestId("isolation-info")).toHaveCount(0);
  await expect(cards.nth(1).getByTestId("isolation-budget")).toHaveText("Budget: no orders");
  expect(seen.errors).toEqual([]);
});

test("a slow strategy raises an alert on the Deploy page and on the Monitor", async ({ page }) => {
  const seen = await setup(page, { active: [slow(), depB({ alerts: [{ kind: "order_budget", instrument_id: ETH, text: "ETHUSDT: 4 new order(s) dropped in the last 60 s: this deployment exceeded its budget of 10.0 orders per second" }] }, { order_budget: { ...budget, alert: "4 new order(s) dropped", dropped: 4 } })] });
  await page.goto("/deploy");
  const alerts = page.getByTestId("isolation-alert");
  await expect(alerts).toHaveCount(2);
  await expect(alerts.nth(0)).toHaveAttribute("data-kind", "watchdog");
  await expect(alerts.nth(0)).toContainText("took 2500 ms in one call");
  await expect(alerts.nth(1)).toHaveAttribute("data-kind", "order_budget");
  await expect(alerts.nth(1)).toContainText("exceeded its budget of 10.0 orders per second");
  const cardA = page.getByTestId("deployment-card").nth(0);
  await expect(cardA.getByTestId("isolation-watchdog")).toHaveAttribute("data-alert", "1");
  await expect(cardA.getByTestId("isolation-watchdog")).toContainText("p99 310 · max 2500 ms");

  await page.goto("/live");
  const monitor = page.getByTestId("monitor-isolation-alert");
  await expect(monitor).toHaveCount(2);
  await expect(monitor.nth(0)).toContainText("took 2500 ms in one call");
  const rows = page.getByTestId("monitor-deployment-isolation");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(0).getByTestId("isolation-watchdog")).toContainText("p99 310 · max 2500 ms");
  await expect(rows.nth(0).getByTestId("isolation-budget")).toContainText("10 new orders/s (its own limit)");
  expect(seen.errors).toEqual([]);
});

test("the watchdog pause is shown and says that no position was closed", async ({ page }) => {
  const paused = depA({}, { watchdog: { calls: 40, p50_ms: 12, p99_ms: 310, max_ms: 2500, alert: "took 2500 ms", paused: "took 2500 ms", auto_pause: true } });
  await setup(page, { active: [paused] });
  await page.goto("/deploy");
  await expect(page.getByTestId("isolation-instance")).toContainText("new orders paused by the watchdog");
});

test("Kill: the confirm dialog explains the four steps, asks for no phrase, and Cancel sends nothing", async ({ page }) => {
  const seen = await setup(page);
  await page.goto("/deploy");
  await page.getByTestId("deployment-card").nth(0).getByTestId("kill-deployment").click();
  const dialog = page.getByTestId("kill-dialog");
  await expect(dialog).toContainText("stops this deployment's new orders");
  await expect(dialog).toContainText("cancels its open orders");
  await expect(dialog).toContainText("closes its positions");
  await expect(dialog).toContainText("The other deployments keep running");
  await expect(dialog).toContainText("not \"Stop\"");
  await expect(dialog.locator("input")).toHaveCount(0); // no phrase to type
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByTestId("kill-dialog")).toHaveCount(0);
  expect(seen.kills).toEqual([]);
});

test("Kill: confirming sends the request, shows the node's report step by step, and the other deployment stays", async ({ page }) => {
  const seen = await setup(page);
  await page.goto("/deploy");
  await expect(page.getByTestId("deployment-card")).toHaveCount(2);
  await page.getByTestId("deployment-card").nth(0).getByTestId("kill-deployment").click();
  await page.getByRole("button", { name: "Kill now" }).click();
  const report = page.getByTestId("kill-report");
  await expect(report).toHaveAttribute("data-state", "done");
  await expect(report).toHaveAttribute("data-ok", "1");
  await expect(page.getByTestId("kill-summary")).toHaveText("2 orders cancelled · 1 position closed · nothing left open");
  const steps = page.getByTestId("kill-step");
  await expect(steps).toHaveCount(5);
  await expect(steps.nth(0)).toContainText("New orders switched off");
  await expect(steps.nth(2)).toHaveText("✓ Open orders cancelled: 2 of 2");
  await expect(steps.nth(3)).toHaveText("✓ Positions closed: 1 of 1");
  await expect(steps.nth(4)).toContainText("Strategy stopped and removed");
  expect(seen.kills).toHaveLength(1);
  expect(seen.kills[0].path).toBe(`/deployments/${A}/kill`);
  expect(seen.kills[0].body).toEqual({ reason: "operator: kill switch" }); // no confirm_phrase
  await page.getByTestId("kill-close").click();
  await expect(page.getByTestId("last-kill")).toContainText("2 orders cancelled · 1 position closed");
  // the killed deployment left the list, the other one is still there
  await expect(page.getByTestId("deployment-card")).toHaveCount(1);
  await expect(page.getByTestId("deployment-card")).toHaveAttribute("data-deployment-id", B);
  expect(seen.errors).toEqual([]);
});

test("Kill on MAINNET needs no phrase and no arming", async ({ page }) => {
  const seen = await setup(page, { active: [depA({ environment: "mainnet" }), depB()] });
  await page.goto("/deploy");
  await page.getByTestId("deployment-card").nth(0).getByTestId("kill-deployment").click();
  const dialog = page.getByTestId("kill-dialog");
  await expect(dialog).toContainText("asks for nothing more");
  await expect(dialog).not.toContainText(/phrase/i);
  await expect(dialog.locator("input")).toHaveCount(0);
  const confirm = page.getByRole("button", { name: "Kill now" });
  await expect(confirm).toBeEnabled(); // not gated by a typed phrase, unlike Stop & flatten
  await confirm.click();
  await expect(page.getByTestId("kill-report")).toBeVisible();
  expect(seen.kills[0].body).toEqual({ reason: "operator: kill switch" });
});

test("Kill: a node that is still working answers 202; the dialog asks again until it has the report", async ({ page }) => {
  let polls = 0;
  const seen = await setup(page, {
    post: () => ({ status: 202, body: { state: "pending", kill_id: "k1", instances: [{ instrument_id: BTC, state: "loaded", kill: { state: "running" } }] } }),
    status: () => (++polls < 2 ? { state: "pending", kill_id: "k1" } : DONE),
  });
  await page.goto("/deploy");
  await page.getByTestId("deployment-card").nth(0).getByTestId("kill-deployment").click();
  await page.getByRole("button", { name: "Kill now" }).click();
  await expect(page.getByRole("button", { name: /Kill now/ })).toBeDisabled(); // busy while waiting
  await expect(page.getByTestId("kill-report")).toHaveAttribute("data-state", "done", { timeout: 15_000 });
  expect(seen.gets).toBeGreaterThanOrEqual(2);
});

test("Kill: a report with errors is shown as such (positions left open are named)", async ({ page }) => {
  const bad = {
    state: "done", kill_id: "k1", ok: false, orders_cancelled: 1, orders_remaining: 0, positions_closed: 0, positions_remaining: 1,
    errors: ["BTCUSDT-LINEAR.BYBIT: 1 position(s) still open after the kill: close them"],
    instances: [{ instrument_id: BTC, ok: false, steps: [{ step: "close_positions", ok: false, opened: 1, closed: 0, remaining: 1 }, { step: "remove_strategy", ok: true }], errors: ["1 position(s) still open after the kill: close them"] }],
  };
  await setup(page, { post: () => ({ status: 200, body: bad }) });
  await page.goto("/deploy");
  await page.getByTestId("deployment-card").nth(0).getByTestId("kill-deployment").click();
  await page.getByRole("button", { name: "Kill now" }).click();
  await expect(page.getByTestId("kill-report")).toHaveAttribute("data-ok", "0");
  await expect(page.getByTestId("kill-error")).toContainText("1 position(s) still open after the kill");
  await expect(page.getByTestId("kill-summary")).toHaveText("1 order cancelled · 0 positions closed · 1 left open");
  await expect(page.getByTestId("kill-step").nth(0)).toHaveText("✗ Positions closed: 0 of 1 (1 still open)");
});

test("Kill: an API error keeps the dialog open so it can be tried again", async ({ page }) => {
  const seen = await setup(page, { post: (n) => (n === 1 ? { status: 503, body: { error: "node_unavailable", message: "the node is not reporting, so it cannot kill the deployment: if it holds a position, close it on Bybit" } } : { status: 200, body: DONE }) });
  await page.goto("/deploy");
  await page.getByTestId("deployment-card").nth(0).getByTestId("kill-deployment").click();
  await page.getByRole("button", { name: "Kill now" }).click();
  await expect(page.getByText("close it on Bybit")).toBeVisible();
  await expect(page.getByTestId("kill-dialog")).toBeVisible();
  await page.getByRole("button", { name: "Kill now" }).click();
  await expect(page.getByTestId("kill-report")).toBeVisible();
  expect(seen.kills).toHaveLength(2);
});

test("Monitor: the Kill button opens the same dialog, and the panel keeps the report after the deployment is gone", async ({ page }) => {
  const seen = await setup(page, { active: [depA()] });
  await page.goto("/live");
  await expect(page.getByTestId("monitor-deployment")).toHaveCount(1);
  await page.getByTestId("monitor-kill").click();
  await expect(page.getByTestId("kill-dialog")).toContainText("This acts at once");
  await page.getByRole("button", { name: "Kill now" }).click();
  await expect(page.getByTestId("kill-report")).toHaveAttribute("data-ok", "1");
  await page.getByTestId("kill-close").click();
  await expect(page.getByTestId("monitor-last-kill")).toContainText("2 orders cancelled · 1 position closed");
  await expect(page.getByTestId("monitor-deployment")).toHaveCount(0); // it was the only one
  expect(seen.kills).toHaveLength(1);
  expect(seen.errors).toEqual([]);
});

test("the single engine has no Kill button and no isolation numbers (it is a multi-engine feature)", async ({ page }) => {
  const single = depA({ instances: [{ instrument_id: BTC, slot: "AAAAA", nautilus_strategy_id: "GraphStrategy-AAAAA", state: "loaded" }] });
  const seen = await setup(page, { active: [single], engine: "single" });
  await page.goto("/deploy");
  await expect(page.getByTestId("deployment-card")).toHaveCount(1);
  await expect(page.getByTestId("kill-deployment")).toHaveCount(0);
  await page.goto("/live");
  await expect(page.getByTestId("monitor-deployment")).toHaveCount(1);
  await expect(page.getByTestId("monitor-kill")).toHaveCount(0);
  await expect(page.getByTestId("monitor-deployment-isolation")).toHaveCount(0);
  expect(seen.errors).toEqual([]);
});

test("a two-coin deployment lists the numbers of each coin and the kill report of each", async ({ page }) => {
  const two = depA({
    instruments: [BTC, ETH], instrument_count: 2,
    instances: [instance(BTC, "AAAAA"), instance(ETH, "BBBBB", { watchdog: { ...quiet, p99_ms: 5 }, order_budget: { ...budget, rate_per_sec: 4, share_per_sec: 4 } })],
  });
  await setup(page, {
    active: [two],
    post: () => ({ status: 200, body: { ...DONE, instances: [{ instrument_id: BTC, ok: true, steps: REPORT_STEPS, errors: [] }, { instrument_id: ETH, ok: true, steps: REPORT_STEPS.slice(0, 2), errors: [] }] } }),
  });
  await page.goto("/deploy");
  const rows = page.getByTestId("isolation-instance");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(1)).toContainText("ETHUSDT");
  await expect(rows.nth(1).getByTestId("isolation-budget")).toContainText("4 new orders/s");
  await page.getByTestId("kill-deployment").click();
  await expect(page.getByTestId("all-instances-note")).toContainText("all 2 instances");
  await page.getByRole("button", { name: "Kill now" }).click();
  await expect(page.getByTestId("kill-instance")).toHaveCount(2);
});

test("an incomplete kill stays on both pages as a warning next to Stop, and the dialog says the strategy was not removed", async ({ page }) => {
  const alert = "KILL INCOMPLETE: 1 position(s) and 0 order(s) of BTCUSDT-LINEAR.BYBIT still open (GraphStrategy-AAAAA): the strategy keeps trying to close them; if it cannot, close them on Bybit";
  const stuck = depA(
    { node_state: "kill_incomplete", deployment_state: "kill_incomplete", alerts: [{ kind: "kill_incomplete", instrument_id: BTC, text: alert }] },
    { state: "kill_incomplete", kill: { state: "incomplete", ok: false, alert, positions_remaining: 1, errors: ["the exit did not finish within 30 s"] } },
  );
  const seen = await setup(page, { active: [stuck, depB()] });
  await page.goto("/deploy");
  const cardA = page.getByTestId("deployment-card").nth(0);
  await expect(cardA.getByTestId("isolation-alert")).toContainText("KILL INCOMPLETE: 1 position(s)");
  await expect(cardA).toContainText("KILL INCOMPLETE");
  await expect(cardA.getByTestId("kill-deployment")).toHaveCount(0); // already killing: Stop is the way out
  await expect(cardA.getByRole("button", { name: "Stop deployment…" })).toBeVisible();
  await page.goto("/live");
  await expect(page.getByTestId("monitor-isolation-alert")).toContainText("KILL INCOMPLETE: 1 position(s)");
  await expect(page.getByTestId("monitor-kill")).toHaveCount(1); // only deployment B can be killed
  expect(seen.errors).toEqual([]);
});

test("Kill: an incomplete report says the strategy was not removed", async ({ page }) => {
  const bad = { state: "incomplete", kill_id: "k1", ok: false, orders_cancelled: 0, orders_remaining: 0, positions_closed: 0, positions_remaining: 1, errors: ["the exit did not finish within 30 s"], instances: [{ instrument_id: BTC, ok: false, steps: [{ step: "close_positions", ok: false, opened: 1, closed: 0, remaining: 1 }], errors: [] }] };
  await setup(page, { post: () => ({ status: 200, body: bad }) });
  await page.goto("/deploy");
  await page.getByTestId("deployment-card").nth(0).getByTestId("kill-deployment").click();
  await page.getByRole("button", { name: "Kill now" }).click();
  await expect(page.getByTestId("kill-incomplete")).toContainText("NOT removed");
  await expect(page.getByTestId("kill-report")).toHaveAttribute("data-state", "incomplete");
});

const KILL_FULL = "Zevs could not write to its disk, so nothing was changed. The strategy and its stop loss go on. To close now, press Stop, then close the position on Bybit. Then free some space.";
const STOP_FULL = "Zevs could not write to its disk, so nothing was changed. The strategy and its stop loss go on, and it can open a new position. To end it now, stop Zevs in Docker Desktop first, then close the position on Bybit. Then free some space.";

test("a full disk: Kill and Stop show the sentence that says what to do", async ({ page }) => {
  const refused = (message: string) => ({ error: "disk_write_failed", message });
  await setup(page, { post: () => ({ status: 503, body: refused(KILL_FULL) }) });
  await page.route("**/api/deployments/*/stop", (route) => ok(route, refused(STOP_FULL), 503));
  await page.goto("/deploy");
  await page.getByTestId("deployment-card").nth(0).getByTestId("kill-deployment").click();
  await page.getByRole("button", { name: "Kill now" }).click();
  await expect(page.getByText(`Kill failed: ${KILL_FULL}`)).toBeVisible();
  await page.getByRole("button", { name: "Cancel" }).click();
  await page.getByTestId("deployment-card").nth(0).getByRole("button", { name: "Stop deployment…" }).click();
  await page.getByRole("button", { name: "Stop strategy" }).click();
  await expect(page.getByText(`Stop failed: ${STOP_FULL}`)).toBeVisible();
});

test("a stop that could not be recorded yet says so", async ({ page }) => {
  await setup(page);
  const note = "It is stopped. The list shows it as active until there is free disk space.";
  await page.route("**/api/deployments/*/stop", (route) => ok(route, { stopped: true, stop_id: A, was_active: null, note }));
  await page.goto("/deploy");
  await page.getByTestId("deployment-card").nth(0).getByRole("button", { name: "Stop deployment…" }).click();
  await page.getByRole("button", { name: "Stop strategy" }).click();
  await expect(page.getByText(note)).toBeVisible();
});

test("a strategy the node runs without being listed is named, with a Stop for exactly that one", async ({ page }) => {
  const C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
  await setup(page);
  let unlisted = [{ id: C, instrument_ids: [BTC], node: "demo" }];
  const bodies: unknown[] = [];
  await page.route("**/api/deployments", (route) => ok(route, {
    engine: "multi", current: null, active: [], history: [], mainnet_confirm_phrase_required: false,
    node: { available: true, age_seconds: 1, engine: "multi", mode: "DATA + ACCOUNT", environment: "demo", key_pairs: { demo: true }, supervisor: { state: "running", restarts: 0 }, deployment: { state: "loaded" } },
    ...(unlisted.length ? { unlisted } : {}),
  }));
  await page.route(`**/api/deployments/${C}/stop`, (route) => {
    bodies.push(route.request().postDataJSON());
    unlisted = [];
    return ok(route, { stopped: true, stop_id: C, was_active: null });
  });
  await page.goto("/deploy");
  const line = page.getByTestId("unlisted-deployment");
  await expect(line).toContainText(`The trading node runs a strategy that is not in this list: ${C}, BTC`);
  await line.locator("..").getByRole("button", { name: "Stop", exact: true }).click();
  await expect(line).toHaveCount(0);
  expect(bodies).toEqual([{ node: "demo" }]);
});
