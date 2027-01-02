// The narrow window: below 768 px the side menu is a bar with a Menu button and the pages get the whole width;
// below 900 px the columns of a page go below each other; and
// Stop, Stop & flatten and Kill stay on Deploy and Monitor, on screen and uncovered, with the menu closed or open.
// From 768 px on the side menu is as it was. From 900 px on the Monitor's Deployments table keeps its columns; the one
// with the buttons stays at the right edge of the card. /api and the dashboard are mocked.

import { expect, test, type Locator, type Page, type Route } from "@playwright/test";
import { STRATEGY_ID, baseSettings, mockApi } from "../mock-api.ts";
import { newWorld, row, setupTwoNodes } from "../two-nodes.ts";

const now = 1_800_000_000;
const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";
const A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const ok = (route: Route, body: unknown) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });

const SPECS = [
  { name: "fast", default: 8, min: 2, max: 50, integer: true },
  { name: "slow", default: 21, min: 3, max: 200, integer: true },
];
const strategy = { id: STRATEGY_ID, name: "EMA inputs", created_at: now, updated_at: now, current_version: 1, compile_ok: true, code_sha256: "a".repeat(64), graph_sha256: "b".repeat(64), instrument_id: BTC, interval: "1-MINUTE", places_orders: true };
const version = {
  strategy_id: STRATEGY_ID, version: 1, graph: { schema_version: 1, name: "EMA inputs", nodes: [], edges: [] }, graph_sha256: "b".repeat(64), code_sha256: "a".repeat(64),
  compiler_version: 25, compile_ok: true, errors: [], warnings: [],
  info: { instrument_id: BTC, interval: "1-MINUTE", warmup_bars: 30, places_orders: true, order_action_nodes: ["market_buy"], inputs: SPECS },
  created_at: now, note: null,
};

function deployment(id: string, coin: string, inputs: Record<string, number>, label: string, over: Record<string, unknown> = {}) {
  const slot = id.slice(0, 5).toUpperCase();
  return {
    id, strategy_id: STRATEGY_ID, strategy_version: 1, strategy_name: "EMA inputs", code_sha256: "a".repeat(64),
    environment: "demo", instrument_id: coin, instruments: [coin], instrument_count: 1,
    risk: { max_order_notional: 500, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
    dry_run: true, flatten_only: false, sizing_leverage: 1, inputs, label, places_orders: true, state: "active", created_at: now, stopped_at: null, stop_reason: null,
    slot, nautilus_strategy_id: `GraphStrategy-${slot}`,
    paused_restart: false, node_state: "loaded", node_error: null, deployment_state: "running",
    instances: [{ instrument_id: coin, slot, nautilus_strategy_id: `GraphStrategy-${slot}`, state: "loaded", error: null, risk_cap: "code-only", since: now }],
    ...over,
  };
}

const depA = () => deployment(A, BTC, { fast: 5, slow: 21 }, "EMA inputs v1 · BTCUSDT · fast=5");
const depB = () => deployment(B, ETH, { fast: 12, slow: 21 }, "EMA inputs v1 · ETHUSDT · fast=12");
const SID_A = "GraphStrategy-AAAAA";
const SID_B = "GraphStrategy-BBBBB";
const T0 = 1_800_000_000;

interface Seen { deployments: Record<string, unknown>[]; errors: string[] }

async function setup(page: Page, active: Record<string, unknown>[] = [depA(), depB()], engine: "single" | "multi" = "multi"): Promise<Seen> {
  const seen: Seen = { deployments: [], errors: [] };
  page.on("pageerror", (e) => seen.errors.push(e.message));
  await mockApi(page);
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
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [{ version: 1, graph_sha256: version.graph_sha256, code_sha256: version.code_sha256, compile_ok: true, created_at: now, note: null }] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, version);
      if (path === "/deployments") {
        return ok(route, {
          engine, current: active[0] ?? null, active,
          node: { available: true, age_seconds: 1, engine, mode: "DATA + ACCOUNT", environment: "demo", key_pairs: { demo: true }, supervisor: { state: "running", restarts: 0 }, deployment: { state: "loaded" } },
          history: [], mainnet_confirm_phrase_required: true,
        });
      }
    }
    if (req.method() === "POST" && path === "/deployments/sizing") return ok(route, { sizing_warnings: [], sizing_summary: null });
    if (req.method() === "POST" && path === "/deployments") {
      const body = req.postDataJSON() as Record<string, unknown>;
      seen.deployments.push(body);
      return ok(route, { validated: true, written: !body.validate_only, orders_enabled: !body.dry_run, note: "ok", confirm_phrase_required: false });
    }
    return route.fallback();
  });
  const positions = [
    { position_id: "P-A", instrument_id: BTC, side: "LONG", quantity: "0.05", avg_px_open: "70000", unrealized_pnl: { amount: "12.5", currency: "USDT", source: "mark" }, strategy_id: SID_A },
    { position_id: "P-B", instrument_id: ETH, side: "SHORT", quantity: "1", avg_px_open: "3000", unrealized_pnl: { amount: "-4", currency: "USDT", source: "mark" }, strategy_id: SID_B },
  ];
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
      positions,
      orders: [],
      events: [],
      // the dashboard knows the strategy name and version only; the platform adds the deployment's own name
      strategies: { [SID_A]: { name: "EMA inputs", version: 1, deployment_id: A }, [SID_B]: { name: "EMA inputs", version: 1, deployment_id: B } },
    }));
  });
  return seen;
}

const live = () => [deployment(A, BTC, { fast: 5, slow: 21 }, "EMA inputs v1 · BTCUSDT · fast=5", { dry_run: false }), deployment(B, ETH, { fast: 12, slow: 21 }, "EMA inputs v1 · ETHUSDT · fast=12", { dry_run: false })];
const PAGES = ["Strategies", "Builder", "Backtest", "Data", "Deploy", "Monitor", "Settings", "Premium"];

/** on screen from left to right, enabled, and nothing lies over its middle */
async function uncovered(button: Locator) {
  await button.scrollIntoViewIfNeeded();
  await expect(button).toBeVisible();
  await expect(button).toBeEnabled();
  const state = await button.evaluate((el) => {
    const r = el.getBoundingClientRect();
    const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    return { left: r.left, right: r.right, over: top !== null && (top === el || el.contains(top)) ? "" : (top?.outerHTML.slice(0, 120) ?? "outside the window") };
  });
  expect(state.left).toBeGreaterThanOrEqual(0);
  expect(state.right).toBeLessThanOrEqual(button.page().viewportSize()!.width);
  expect(state.over).toBe("");
}

async function stopButtons(page: Page, path: "/deploy" | "/live") {
  const scope = path === "/deploy" ? page.getByTestId("deployment-card") : page.getByTestId("monitor-deployment");
  await expect(scope).toHaveCount(2);
  const buttons = scope.getByRole("button", { name: /^(Stop|Kill)/ });
  await expect(buttons).toHaveCount(6); // Stop, Stop & flatten and Kill of both deployments
  return buttons.all();
}

const noSideScroll = (page: Page) => page.locator("main.main").evaluate((m) => m.scrollWidth - m.clientWidth);

for (const width of [360, 375, 640, 767]) {
  test.describe(`${width} px`, () => {
    test.use({ viewport: { width, height: 800 } });

    test("the menu is a bar: every page by mouse and keyboard, the connection state stays on screen", async ({ page }) => {
      await setup(page, live());
      await page.goto("/deploy");
      const menu = page.getByRole("button", { name: "Menu" });
      const nav = page.getByRole("navigation", { name: "Main" });
      await expect(menu).toBeVisible();
      await expect(menu).toHaveAttribute("aria-expanded", "false");
      await expect(nav).toBeHidden();
      expect((await page.locator("main.main").boundingBox())!.width).toBeGreaterThanOrEqual(width - 1);
      for (const part of ["Lab", "Engine", "Node", "Backtester"]) await expect(page.getByRole("img", { name: new RegExp(`^${part}:`) })).toBeVisible();
      await expect(page.locator(".env-banner")).toBeVisible();

      await menu.click();
      await expect(menu).toHaveAttribute("aria-expanded", "true");
      for (const name of PAGES) await expect(nav.getByRole("link", { name })).toBeVisible();
      await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();
      await nav.getByRole("link", { name: "Settings" }).click();
      await expect(page).toHaveURL(/\/settings/);
      await expect(nav).toBeHidden(); // a chosen page closes the menu

      await menu.focus();
      await page.keyboard.press("Enter");
      await expect(nav).toBeVisible();
      await page.keyboard.press("Tab");
      await expect(nav.getByRole("link", { name: "Strategies" })).toBeFocused();
      await page.keyboard.press("Escape");
      await expect(nav).toBeHidden();
      await expect(menu).toBeFocused();

      // left by another way than the menu, it does not stand open again on the way back
      await menu.click();
      await page.goBack();
      await expect(page).toHaveURL(/\/deploy/);
      await page.goForward();
      await expect(page).toHaveURL(/\/settings/);
      await expect(nav).toBeHidden();
    });

    for (const path of ["/deploy", "/live"] as const) {
      test(`${path}: Stop, Flatten and Kill are on screen and uncovered, menu closed or open`, async ({ page }) => {
        await setup(page, live());
        await page.goto(path);
        for (const b of await stopButtons(page, path)) await uncovered(b);
        expect(await noSideScroll(page)).toBeLessThanOrEqual(0);
        if (path === "/live") {
          // the Deployments card is as tall as its rows: no button waits below the edge of a box that scrolls on its own
          const cell = page.locator(".mon-cell").filter({ has: page.getByTestId("monitor-deployments") });
          await expect.poll(() => cell.evaluate((c) => c.scrollHeight - c.clientHeight)).toBeLessThanOrEqual(1);
        }
        await page.getByRole("button", { name: "Menu" }).click();
        for (const b of await stopButtons(page, path)) await uncovered(b);
      });
    }

    test("Settings, Premium and Builder fit the window", async ({ page }) => {
      await setup(page, live());
      for (const path of ["/settings", "/premium"]) {
        await page.goto(path);
        await expect(page.locator("main.main h1")).toBeVisible();
        expect(await noSideScroll(page)).toBeLessThanOrEqual(0);
      }
      await page.goto(`/builder?id=${STRATEGY_ID}`);
      await expect(page.locator(".canvas-wrap")).toBeVisible();
      const canvas = (await page.locator(".canvas-wrap").boundingBox())!;
      expect(canvas.width).toBeGreaterThanOrEqual(width - 1);
      expect(canvas.height).toBeGreaterThanOrEqual(400);
    });
  });
}

test.describe("touch", () => {
  test.use({ viewport: { width: 375, height: 800 }, hasTouch: true, isMobile: true });
  test("a tap opens the menu and a tap on a page goes there", async ({ page }) => {
    await setup(page, live());
    await page.goto("/deploy");
    await page.getByRole("button", { name: "Menu" }).tap();
    await page.getByRole("link", { name: "Monitor" }).tap();
    await expect(page).toHaveURL(/\/live/);
    await expect(page.getByRole("navigation", { name: "Main" })).toBeHidden();
  });
});

// beside the side menu, but the columns already go below each other
for (const width of [768, 899]) {
  for (const path of ["/deploy", "/live"] as const) {
    test(`${width} px ${path}: Stop, Flatten and Kill are on screen and uncovered`, async ({ page }) => {
      await page.setViewportSize({ width, height: 800 });
      await setup(page, live());
      await page.goto(path);
      for (const b of await stopButtons(page, path)) await uncovered(b);
      expect(await noSideScroll(page)).toBeLessThanOrEqual(0);
    });
  }
}

for (const width of [768, 899, 900, 1280]) {
  test(`${width} px: the side menu as before, no Menu button`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await setup(page, live());
    await page.goto("/deploy");
    await expect(page.getByRole("button", { name: "Menu" })).toBeHidden();
    await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
    const rail = (await page.locator("aside.rail").boundingBox())!;
    expect(rail.width).toBe(212);
    expect((await page.locator("main.main").boundingBox())!.x).toBe(212);
  });
}

// ---- the Monitor's Deployments table from 900 px on: wider than its card, the buttons stay in sight

const LONG_NAME = "A long strategy name with many words and one_part_that_cannot_break_0123456789 v12 · BTCUSDT · fast=5";
const wideRows = () => [
  deployment(A, BTC, { fast: 5, slow: 21 }, LONG_NAME, { dry_run: false }),
  deployment(B, ETH, { fast: 12, slow: 21 }, "EMA inputs v1 · ETHUSDT · fast=12", { dry_run: false, paused_restart: true, node_state: "paused_restart" }),
];

/** one saved layout that opens on load: only the Deployments card, `w` of 24 columns wide, with a set height */
async function savedCard(page: Page, w: number, h: number) {
  const spec = { version: 3, panels: [{ id: "p1", kind: "deployments", x: 0, y: 0, w, h, fit: false }] };
  await page.route("**/api/monitor/layouts**", (route) => ok(route, { layouts: [{ id: "00000000-0000-4000-8000-000000000001", name: "small", is_default: true, created_at: now, updated_at: now, spec }], max_layouts: 50 }));
}

/** every Resume, Stop, Stop & flatten and Kill: whole on screen and uncovered while the table is not scrolled sideways */
async function inSight(page: Page) {
  const rows = page.getByTestId("monitor-deployment");
  await expect(rows).toHaveCount(2);
  const buttons = await rows.getByRole("button", { name: /^(Resume|Stop|Kill)/ }).all();
  expect(buttons.length).toBe(7);
  const wrap = page.getByTestId("monitor-deployments").locator(".tbl-wrap");
  for (const b of buttons) {
    await uncovered(b);
    expect(await wrap.evaluate((e) => e.scrollLeft)).toBe(0);
    const [button, card] = [(await b.boundingBox())!, (await wrap.boundingBox())!];
    expect(button.x).toBeGreaterThanOrEqual(card.x);
    expect(button.x + button.width).toBeLessThanOrEqual(card.x + card.width);
  }
  return wrap;
}

for (const width of [900, 1024, 1280, 1920]) {
  test(`${width} px Monitor: the buttons stay in sight, and every other column can be scrolled clear of them`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await setup(page, wideRows());
    await page.goto("/live");
    const wrap = await inSight(page);
    // scrolled to the end, the last column before the buttons is whole: nothing hides behind them for good
    const covered = await wrap.evaluate((e) => {
      e.scrollLeft = e.scrollWidth;
      const heads = [...e.querySelectorAll("th")];
      const [last, acts] = heads.slice(-2).map((h) => h.getBoundingClientRect());
      return last.right - acts.left;
    });
    expect(covered).toBeLessThanOrEqual(1);
    // the button that is pressed belongs to its row
    await page.getByTestId("monitor-deployment").nth(1).getByTestId("monitor-kill").click();
    await expect(page.getByTestId("kill-dialog")).toContainText(ETH);
  });
}

test("a small Deployments card of a saved layout: the buttons are in sight too, and a part of the row beside them", async ({ page }) => {
  await page.setViewportSize({ width: 900, height: 800 });
  await setup(page, wideRows());
  await savedCard(page, 8, 60);
  await page.goto("/live");
  await expect(page.locator('[data-panel-id="p1"]')).toBeVisible();
  const wrap = await inSight(page);
  const free = await wrap.evaluate((e) => e.querySelector("td.acts")!.getBoundingClientRect().left - e.getBoundingClientRect().left);
  expect(free).toBeGreaterThanOrEqual(60);
});

test("a small Deployments card with two nodes: the mode and the state of every row are left of its buttons", async ({ page }) => {
  await page.setViewportSize({ width: 900, height: 800 });
  await twoNodeMonitor(page, "demo", 3, 0);
  await savedCard(page, 8, 60);
  await page.goto("/live");
  await expect(page.getByTestId("monitor-deployment")).toHaveCount(3);
  for (const r of await page.getByTestId("monitor-deployment").all()) {
    const buttons = (await r.locator("td.acts").boundingBox())!.x;
    for (const name of ["monitor-deployment-mode", "monitor-deployment-state"]) {
      const badge = (await r.locator(`.dep-node [data-testid="${name}"]`).boundingBox())!;
      expect(badge.x + badge.width).toBeLessThanOrEqual(buttons + 1);
    }
  }
});

/** an orders row, a paused one (it has Resume), a dry run, a row of three coins and one the node refused */
function saidRows(node: "demo" | "mainnet") {
  const coins = ["XRPUSDT-LINEAR.BYBIT", "DOGEUSDT-LINEAR.BYBIT", "ADAUSDT-LINEAR.BYBIT"];
  const make = (i: number, coin: string, over: Record<string, unknown> = {}) =>
    row(`${(node === "demo" ? "abcde" : "fghij")[i].repeat(8)}-1111-4111-8111-111111111111`, coin, node, { strategy_name: "EMA", label: `EMA v1 · ${i + 1}`, inputs: { fast: 5 }, ...over });
  return [
    make(0, BTC),
    make(1, ETH, { paused_restart: true, node_state: "paused_restart" }),
    make(2, SOL, { dry_run: true, node_state: "needs_restart" }),
    make(3, coins[0], {
      instruments: coins,
      instrument_count: 3,
      instances: coins.map((id, k) => ({ instrument_id: id, slot: `TRIO${k}`, nautilus_strategy_id: `GraphStrategy-TRIO${k}`, state: "loaded", error: null, risk_cap: "code-only", since: now })),
    }),
    make(4, "LINKUSDT-LINEAR.BYBIT", { flatten_only: true, node_state: "error", node_error: "The node refused this strategy" }),
  ];
}

/** two badges are wider than the room of a card of 8 columns at 900 px: they stay cut there, but begin in sight */
const WIDER_THAN_THE_ROOM = ["node restarts once", "MAINNET · REAL FUNDS"];

for (const columns of [8, 10]) {
  for (const nodes of ["one node", "demo of two nodes", "mainnet of two nodes"] as const) {
    test(`900 px, a saved card of ${columns} columns, ${nodes}: every state badge, also "refused", is wholly in sight`, async ({ page }) => {
      await page.setViewportSize({ width: 900, height: 800 });
      const node = nodes === "mainnet of two nodes" ? "mainnet" : "demo";
      await setupTwoNodes(page, newWorld({ twoNodes: nodes !== "one node", demoActive: saidRows("demo"), mainnetActive: saidRows("mainnet") }));
      await savedCard(page, columns, 60);
      await page.goto("/live");
      if (node === "mainnet") await page.getByTestId("monitor-node-mainnet").click();
      const rows = page.getByTestId("monitor-deployment");
      await expect(rows).toHaveCount(5);
      await expect(rows.first()).toHaveAttribute("data-deployment-id", saidRows(node)[0].id as string);
      await expect(rows.nth(2).getByTestId("monitor-deployment-state")).toHaveText("node restarts once");
      await expect(rows.nth(4).getByTestId("monitor-deployment-state")).toHaveText("refused");
      const smallCard = await page.getByTestId("monitor-deployments").locator(".tbl-wrap").evaluate((e) => e.clientWidth);
      expect(smallCard).toBeLessThanOrEqual(420);
      for (const r of await rows.all()) {
        // mode and state, and with two nodes the environment before them: none of them may be missing
        const badges = r.locator(".dep-node .badge");
        await expect(badges).toHaveCount(nodes === "one node" ? 2 : 3);
        for (const badge of await badges.all()) {
          await expect(badge).toBeVisible();
          await badge.scrollIntoViewIfNeeded();
          if (columns === 8 && WIDER_THAN_THE_ROOM.includes((await badge.textContent())!)) {
            const start = await badge.evaluate((el) => {
              const box = el.getBoundingClientRect();
              const points = [0.04, 0.5].flatMap((x) => [0.15, 0.5, 0.85].map((y) => [box.left + box.width * x, box.top + box.height * y]));
              return {
                inCard: box.left - el.closest(".tbl-wrap")!.getBoundingClientRect().left,
                covered: points.filter(([x, y]) => !el.parentElement!.contains(document.elementFromPoint(x, y))).length,
              };
            });
            expect(start.inCard).toBeGreaterThanOrEqual(0);
            expect(start.covered).toBe(0);
            continue;
          }
          const at = await badge.evaluate((el) => {
            const box = el.getBoundingClientRect();
            const points = [0.04, 0.5, 0.96].flatMap((x) => [0.15, 0.5, 0.85].map((y) => [box.left + box.width * x, box.top + box.height * y]));
            return {
              // its own wrapper: a point in a rounded corner of the badge falls through to it
              covered: points.filter(([x, y]) => !el.parentElement!.contains(document.elementFromPoint(x, y))).length,
              beyond: box.right - el.closest("tr")!.querySelector("td.acts")!.getBoundingClientRect().left,
              cut: el.scrollWidth - el.clientWidth,
            };
          });
          expect(at.covered).toBe(0);
          expect(at.beyond).toBeLessThanOrEqual(0);
          expect(at.cut).toBeLessThanOrEqual(0);
        }
      }
    });
  }
}

test("375 px, a saved layout with a set card height: the card is still as tall as its rows", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 800 });
  await setup(page, wideRows());
  await savedCard(page, 24, 18);
  await page.goto("/live");
  await expect(page.locator('[data-panel-id="p1"]')).toBeVisible();
  await inSight(page);
  const cell = page.locator(".mon-cell").filter({ has: page.getByTestId("monitor-deployments") });
  await expect.poll(() => cell.evaluate((c) => c.scrollHeight - c.clientHeight)).toBeLessThanOrEqual(1);
});

test("a low window (a phone on its side): the open menu leaves a part of the page, Stop and Kill can be reached", async ({ page }) => {
  await page.setViewportSize({ width: 667, height: 375 });
  await setup(page, live());
  for (const path of ["/deploy", "/live"] as const) {
    await page.goto(path);
    await page.getByRole("button", { name: "Menu" }).click();
    expect((await page.locator("main.main").boundingBox())!.height).toBeGreaterThanOrEqual(100);
    for (const b of await stopButtons(page, path)) await uncovered(b);
    await page.getByRole("link", { name: "Premium" }).scrollIntoViewIfNeeded();
    await expect(page.getByRole("link", { name: "Premium" })).toBeInViewport();
  }
});

for (const width of [375, 1280]) {
  test(`${width} px Monitor: the page opens at its top, and stays where it is when another deployment ends`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    const C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
    const active = [...live(), deployment(C, SOL, { fast: 5, slow: 21 }, "EMA inputs v1 · SOLUSDT · fast=5", { dry_run: false })];
    await setup(page, active);
    await page.goto("/live");
    const rows = page.getByTestId("monitor-deployment");
    await expect(rows).toHaveCount(3);
    await expect(page.getByTestId("strategy-tab")).toHaveCount(4);
    const top = () => page.locator("main.main").evaluate((m) => m.scrollTop);
    expect(await top()).toBe(0);
    const kill = rows.nth(0).getByTestId("monitor-kill");
    await kill.scrollIntoViewIfNeeded();
    const before = (await kill.boundingBox())!.y;
    active.pop();
    await expect(rows).toHaveCount(2, { timeout: 30_000 });
    await expect(page.getByTestId("strategy-tab")).toHaveCount(3);
    await page.waitForTimeout(300);
    expect(Math.abs((await kill.boundingBox())!.y - before)).toBeLessThanOrEqual(1);
  });
}

// ------------------------------------------------------------------ two nodes: demo or real money stays readable

/** Three deployments of one node with long names, as real ones have; the second one is paused, so its row has Resume too. */
function nodeRows(node: "demo" | "mainnet", count = 3) {
  const coins = [BTC, ETH, SOL];
  const id = (i: number) => `${node === "mainnet" ? "e" : "c"}${i}eeeeee-eeee-4eee-8eee-eeeeeeeeeeee`;
  return Array.from({ length: count }, (_, i) => {
    const coin = coins[i % coins.length];
    return row(id(i), coin, node, {
      strategy_name: LONG_NAME,
      label: `${LONG_NAME} v1 · ${coin.split("-")[0]} · fast=5`,
      inputs: { fast: 5, slow: 21, threshold_long: 30, threshold_short: 70 },
      ...(i === 1 ? { paused_restart: true, node_state: "paused_restart" } : {}),
    });
  });
}

async function twoNodeMonitor(page: Page, node: "demo" | "mainnet", demo = 3, mainnet = 3) {
  await setupTwoNodes(page, newWorld({ demoActive: nodeRows("demo", demo), mainnetActive: nodeRows("mainnet", mainnet) }));
  await page.goto("/live");
  if (node === "mainnet") await page.getByTestId("monitor-node-mainnet").click();
  const rows = page.getByTestId("monitor-deployment");
  await expect(rows).toHaveCount(node === "mainnet" ? mainnet : demo);
  return rows;
}

for (const width of [900, 1024, 1280, 1440]) {
  for (const [node, text] of [["mainnet", "MAINNET"], ["demo", "DEMO"]] as const) {
    test(`${width} px, two nodes, ${node}: beside Stop and Kill every row says ${text}, whole and uncovered`, async ({ page }) => {
      await page.setViewportSize({ width, height: 800 });
      const rows = await twoNodeMonitor(page, node);
      await expect(rows.nth(1).getByRole("button", { name: "Resume" })).toBeVisible();
      for (const r of await rows.all()) {
        const badge = r.getByTestId("monitor-deployment-node").locator(".badge");
        await expect(badge).toContainText(text);
        await badge.scrollIntoViewIfNeeded();
        const state = await badge.evaluate((el) => {
          const b = el.getBoundingClientRect();
          const acts = el.closest("tr")!.querySelector("td.acts")!.getBoundingClientRect();
          const wrap = el.closest(".tbl-wrap")!;
          const hit = (x: number) => el.contains(document.elementFromPoint(x, b.y + b.height / 2));
          return { beyond: b.right - acts.left, whole: hit(b.left + 1) && hit(b.right - 1), scrolled: wrap.scrollLeft };
        });
        expect(state.beyond).toBeLessThanOrEqual(0);
        expect(state.whole).toBe(true);
        expect(state.scrolled).toBe(0);
        for (const b of await r.getByRole("button", { name: /^(Stop|Kill|Resume)/ }).all()) await uncovered(b);
      }
    });
  }
}

for (const width of [375, 899]) {
  test(`${width} px, two nodes: the block form keeps its one "Env" line and no second badge`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    const rows = await twoNodeMonitor(page, "mainnet", 5, 1);
    await expect(rows.getByTestId("monitor-deployment-node")).toBeHidden();
    await expect(rows.locator('td[data-label="Env"] .badge')).toBeVisible();
    await expect(rows.locator('td[data-label="Env"] .badge')).toContainText("MAINNET");
    for (const b of await rows.getByRole("button", { name: /^(Stop|Kill)/ }).all()) await uncovered(b);
    await noSideScroll(page);
  });
}

for (const [width, height] of [[360, 640], [375, 667], [667, 375]]) {
  test(`${width}x${height}: after a refused Kill, Stop or Stop & flatten the message leaves both dialog buttons free to try again`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    const rows = await twoNodeMonitor(page, "mainnet", 1, 1);
    await page.route(/\/api\/deployments\/[^/]+\/(kill|stop)$/, (route) => route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ error: "node_unavailable", code: "node_unavailable", message: "The node did not answer. Nothing was changed. Try again." }) }));
    for (const [open, confirm] of [["Kill…", "Kill now"], ["Stop & flatten…", "Flatten positions now"], ["Stop…", "Stop strategy"]]) {
      await rows.getByRole("button", { name: open, exact: true }).click();
      await page.getByRole("button", { name: confirm }).click();
      await expect(page.locator(".toast.error").filter({ hasText: "The node did not answer" }).first()).toBeVisible();
      await footerInside(page, ["Cancel", confirm]);
      await page.locator(".modal-foot").getByRole("button", { name: "Cancel" }).click();
      while ((await page.locator(".toast").count()) > 0) await page.getByRole("button", { name: "Dismiss" }).first().click();
    }
  });
}

test("one node: a Monitor row has no second environment badge", async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 800 });
  await setup(page, wideRows());
  await page.goto("/live");
  await expect(page.getByTestId("monitor-deployment")).toHaveCount(2);
  await expect(page.getByTestId("monitor-deployment-node")).toHaveCount(0);
});

for (const width of [900, 1024, 1280, 1440]) {
  for (const nodes of ["two nodes, mainnet", "one node"] as const) {
    test(`${width} px, ${nodes}: beside Stop and Kill every row says what it does (orders, dry run) and whether it runs`, async ({ page }) => {
      await page.setViewportSize({ width, height: 800 });
      const node = nodes === "one node" ? "demo" : "mainnet";
      const [orders, paused, dry] = nodeRows(node);
      const refused = row("f1eeeeee-eeee-4eee-8eee-eeeeeeeeeeee", "XRPUSDT-LINEAR.BYBIT", node, { label: LONG_NAME, flatten_only: true, node_state: "error", node_error: "The node refused this strategy" });
      const active = [orders, paused, { ...dry, dry_run: true, node_state: "needs_restart" }, refused];
      await setupTwoNodes(page, newWorld(nodes === "one node" ? { twoNodes: false, demoActive: active } : { mainnetActive: active }));
      await page.goto("/live");
      if (nodes !== "one node") await page.getByTestId("monitor-node-mainnet").click();
      const rows = page.getByTestId("monitor-deployment");
      await expect(rows).toHaveCount(4);
      const says = [["orders", "running"], ["orders", "PAUSED"], ["dry-run", "node restarts once"], ["flatten-only", "refused"]];
      for (const [i, [mode, state]] of says.entries()) {
        const r = rows.nth(i);
        await expect(r.getByTestId("monitor-deployment-mode")).toHaveText(mode);
        await expect(r.getByTestId("monitor-deployment-state")).toHaveText(state);
        for (const badge of await r.locator(".dep-node .badge").all()) {
          await uncovered(badge);
          const at = await badge.evaluate((el) => ({ beyond: el.getBoundingClientRect().right - el.closest("tr")!.querySelector("td.acts")!.getBoundingClientRect().left, scrolled: el.closest(".tbl-wrap")!.scrollLeft }));
          expect(at.beyond).toBeLessThanOrEqual(0);
          expect(at.scrolled).toBe(0);
        }
        for (const b of await r.getByRole("button", { name: /^(Stop|Kill|Resume)/ }).all()) await uncovered(b);
      }
    });
  }
}

// ------------------------------------------------------------------ the buttons of a dialog stay in the window

/** every button under the open dialog is inside the window and nothing lies over it */
async function footerInside(page: Page, names: string[]) {
  const foot = page.locator(".modal-foot");
  await expect(foot.locator(".btn")).toHaveText(names);
  await page.waitForTimeout(300); // the dialog rises into its place
  for (const b of await foot.locator(".btn").all()) await uncovered(b);
  expect(await page.locator(".modal").evaluate((m) => m.scrollWidth - m.clientWidth)).toBeLessThanOrEqual(0);
}

for (const width of [360, 375, 899]) {
  for (const node of ["mainnet", "demo"] as const) {
    test(`${width} px, ${node}: Stop, Stop & flatten, Kill and Stop all keep both dialog buttons in the window`, async ({ page }) => {
      await page.setViewportSize({ width, height: 800 });
      const rows = await twoNodeMonitor(page, node);
      const first = rows.nth(0);
      const cases = [
        [first.getByRole("button", { name: "Stop…", exact: true }), "Stop strategy"],
        [first.getByRole("button", { name: "Stop & flatten…" }), "Flatten positions now"],
        [first.getByRole("button", { name: "Kill…" }), "Kill now"],
        [page.getByTestId("monitor-stop-all"), `Stop all ${node} deployments`],
      ] as const;
      for (const [open, confirm] of cases) {
        await open.click();
        await footerInside(page, ["Cancel", confirm]);
        await page.locator(".modal-foot").getByRole("button", { name: "Cancel" }).click();
        await expect(page.locator(".modal")).toHaveCount(0);
      }
    });
  }

  test(`${width} px Backtest: the dialog with three buttons keeps all of them in the window`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await mockApi(page);
    const unused = { severity: "warning", code: "unused_node", message: "node does not feed any action and is ignored", node_id: "dead_up" };
    const graph = { schema_version: 1, name: "EMA inputs", nodes: [{ id: "dead_up", type: "crosses_above", params: {} }], edges: [] };
    await page.route("**/api/**", async (route) => {
      const path = new URL(route.request().url()).pathname.replace(/^\/api/, "");
      if (path === "/strategies") return ok(route, { strategies: [strategy] });
      if (path === `/strategies/${STRATEGY_ID}/versions`) return ok(route, { versions: [{ version: 1, graph_sha256: version.graph_sha256, code_sha256: version.code_sha256, compile_ok: true, created_at: now, note: null }] });
      if (path === `/strategies/${STRATEGY_ID}/versions/1`) return ok(route, { ...version, graph, warnings: [unused] });
      if (path === "/compile") return ok(route, { ok: true, errors: [], warnings: [unused], info: version.info });
      return route.fallback();
    });
    await page.goto("/backtest");
    await page.locator("select.select").first().selectOption(STRATEGY_ID);
    await expect(page.locator("select.select").nth(1)).toHaveValue("1");
    await page.getByRole("button", { name: /Run backtest/ }).click();
    await expect(page.getByTestId("dead-blocks-dialog")).toBeVisible();
    await footerInside(page, ["Cancel", "Run anyway", "Remove them and run"]);
  });
}
