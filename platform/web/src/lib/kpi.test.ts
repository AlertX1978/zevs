// Unit tests of the KPI figures (Patch D75): the account cards and the figures line of a strategy tab.

import assert from "node:assert/strict";
import { test } from "node:test";
import { parseSummary, type EquitySummary } from "./equity.ts";
import { deploymentRunState, fmtMoney, fmtSignedMoney, fmtSignedPct, kpiOf, rowsOfDeployment, strategyFigures } from "./kpi.ts";
import { parseRisk, parseTable, type PnlRow } from "./strategy-pnl.ts";
import type { Deployment } from "./types.ts";

const base = { generation: 1, currency: "USDT", points: 5, thinned: false, unpriced_positions: 0, started_at: 1_800_000_000, reset_reason: "start" };
const summary = (over: Record<string, unknown> = {}): EquitySummary => parseSummary({ ...base, equity: 10055.5, peak: 10100, drawdown_pct: -0.4406, max_drawdown_pct: -1.98, start_equity: 10000, max_drawdown_amount: 200, ...over }) as EquitySummary;

test("worked example: equity 10,055.50, peak 10,100, start 10,000, deepest fall 200", () => {
  const k = kpiOf(summary());
  assert.equal(k.equityNow, 10055.5);
  assert.equal(k.equityMax, 10100);
  assert.equal(k.pnlNow, 55.5);
  assert.ok(Math.abs((k.pnlNowPct as number) - 0.555) < 1e-9);
  assert.equal(k.pnlMax, 100);
  assert.equal(k.pnlMaxPct, 1);
  assert.ok(Math.abs((k.ddNowAmount as number) - -44.5) < 1e-9);
  assert.equal(k.ddNowPct, -0.4406);
  assert.equal(k.ddMaxAmount, -200);
  assert.equal(k.ddMaxPct, -1.98);
  assert.equal(k.since, 1_800_000_000);
  assert.equal(k.currency, "USDT");
});

test("P&L max is the peak minus the start, not the current equity minus the start", () => {
  const k = kpiOf(summary({ equity: 9900, peak: 10500, start_equity: 10000, drawdown_pct: -5.71 }));
  assert.equal(k.pnlNow, -100);
  assert.equal(k.pnlMax, 500);
});

test("no sample yet: nothing is known, so every figure is empty (never 0 or NaN)", () => {
  for (const s of [null, undefined, parseSummary({ ...base, equity: null, peak: null, drawdown_pct: null, max_drawdown_pct: 0 })]) {
    const k = kpiOf(s as EquitySummary | null);
    for (const [key, v] of Object.entries(k)) assert.equal(v, null, key);
  }
});

test("an older Monitor service without the new fields: equity and the percent drawdowns show, P&L and the amount do not", () => {
  const k = kpiOf(parseSummary({ ...base, equity: 10055.5, peak: 10100, drawdown_pct: -0.44, max_drawdown_pct: -1.2 }));
  assert.equal(k.equityNow, 10055.5);
  assert.equal(k.equityMax, 10100);
  assert.equal(k.pnlNow, null);
  assert.equal(k.pnlNowPct, null);
  assert.equal(k.pnlMax, null);
  assert.equal(k.startEquity, null);
  assert.equal(k.ddNowPct, -0.44);
  assert.equal(k.ddMaxPct, -1.2);
  assert.equal(k.ddMaxAmount, null);
  assert.ok(Math.abs((k.ddNowAmount as number) - -44.5) < 1e-9, "the amount now is equity minus the peak");
});

test("a starting equity of 0 gives amounts but no percent; a flat account is 0, not -0", () => {
  const k = kpiOf(summary({ equity: 0, peak: 0, start_equity: 0, drawdown_pct: 0, max_drawdown_pct: 0, max_drawdown_amount: 0 }));
  assert.equal(k.pnlNow, 0);
  assert.equal(k.pnlNowPct, null);
  const flat = kpiOf(summary({ equity: 10000, peak: 10000, start_equity: 10000, drawdown_pct: 0, max_drawdown_pct: 0, max_drawdown_amount: 0 }));
  assert.ok(Object.is(flat.ddNowAmount, 0) && Object.is(flat.pnlNow, 0) && Object.is(flat.ddMaxAmount, 0));
});

test("garbage in the summary gives nulls, never NaN or a crash", () => {
  const s = parseSummary({ ...base, equity: 100, peak: "x", drawdown_pct: Infinity, max_drawdown_pct: NaN, start_equity: "10", max_drawdown_amount: -5 });
  const k = kpiOf(s);
  for (const v of Object.values(k)) assert.ok(v === null || typeof v === "string" || Number.isFinite(v));
  assert.equal(k.pnlNow, null, "a start sent as text is not a number");
  assert.equal(k.ddMaxAmount, null, "a negative deepest fall is refused");
});

test("the new summary fields are only there when the Monitor service sends them (the old summary shape is unchanged)", () => {
  const old = parseSummary({ ...base, equity: 1, peak: 1, drawdown_pct: 0, max_drawdown_pct: 0 })!;
  assert.equal("start_equity" in old, false);
  assert.equal("max_drawdown_amount" in old, false);
  const now = parseSummary({ ...base, equity: 1, peak: 1, drawdown_pct: 0, max_drawdown_pct: 0, start_equity: 5, max_drawdown_amount: 2 })!;
  assert.equal(now.start_equity, 5);
  assert.equal(now.max_drawdown_amount, 2);
});

test("formatting: signed amounts and percents, a dash for nothing", () => {
  assert.equal(fmtMoney(10055.5), "10,055.50");
  assert.equal(fmtSignedMoney(55.5), "+55.50");
  assert.equal(fmtSignedMoney(-44.5), "-44.50");
  assert.equal(fmtSignedMoney(0), "0.00");
  assert.equal(fmtSignedPct(0.555), "+0.56%");
  assert.equal(fmtSignedPct(-1.98), "-1.98%");
  for (const f of [fmtMoney, fmtSignedMoney, fmtSignedPct]) for (const v of [null, undefined, NaN, Infinity]) assert.equal(f(v as number), "—");
});

// ---- the figures line of a strategy tab ---------------------------------------------------------------------------------------

const dep = (over: Partial<Deployment> = {}): Deployment => ({ id: "dep-1", strategy_id: "s1", strategy_name: "BTC Trend", strategy_version: 7, code_sha256: "a", environment: "demo", instrument_id: "BTCUSDT-LINEAR.BYBIT", risk: {}, dry_run: false, flatten_only: false, places_orders: true, state: "active", created_at: 1, stopped_at: null, stop_reason: null, node_state: "loaded", nautilus_strategy_id: "GraphStrategy-a1", ...over }) as Deployment;
const rawRow = (id: string, dep: string | null, total: number, trades: number, wins: number, risk?: unknown) => ({
  key: dep ? `${id}@${dep}` : id, strategy_id: id, deployment_id: dep, name: "S", version: 7, instrument_id: "BTCUSDT-LINEAR.BYBIT", open_positions: 0, unpriced_positions: 0, fills: trades * 2, trades, wins, losses: trades - wins, win_rate: null,
  currencies: { USDT: { realized: String(total), unrealized: "0", total: String(total), fees: "0" } }, ...(risk ? { risk } : {}),
});
const risk = (peak: number, dd: number, max: number) => ({ USDT: { peak: peak.toFixed(4), drawdown: dd.toFixed(4), max_drawdown: max.toFixed(4), drawdown_pct: dd / 100, max_drawdown_pct: max / 100 } });
const tableOf = (rows: unknown[], extra: Record<string, unknown> = {}) => parseTable({ generation: 1, paper: true, scope: "session", since: 1, currency: "USDT", strategies: rows, series: [], truncated: false, server_time: 1, ...extra })!;

test("figures of a one-instance deployment come from its row", () => {
  const t = tableOf([rawRow("GraphStrategy-a1", "dep-1", -12, 5, 3, risk(30, 42, 60)), rawRow("GraphStrategy-b1", "dep-2", 99, 9, 9, risk(99, 0, 0))]);
  const f = strategyFigures(dep(), t);
  assert.equal(f.pnlNow, -12);
  assert.equal(f.pnlMax, 30);
  assert.equal(f.ddNowAmount, -42);
  assert.equal(f.ddNowPct, -0.42);
  assert.equal(f.ddMaxAmount, -60);
  assert.equal(f.ddMaxPct, -0.6);
  assert.equal(f.trades, 5);
  assert.equal(f.winRate, 0.6);
  assert.equal(f.coins, "BTCUSDT");
  assert.deepEqual(f.state, { label: "running", kind: "ok" });
  assert.equal(f.rows, 1, "the other deployment's row is not counted");
});

test("a multi-coin deployment adds its rows up and takes the peak of the SUM from the deployment's own figures", () => {
  const d = dep({ instruments: ["SOLUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"], instrument_id: "SOLUSDT-LINEAR.BYBIT", nautilus_strategy_id: "A1", instances: [{ instrument_id: "SOLUSDT-LINEAR.BYBIT", nautilus_strategy_id: "A1" }, { instrument_id: "ETHUSDT-LINEAR.BYBIT", nautilus_strategy_id: "A2" }] as Deployment["instances"] });
  const t = tableOf([rawRow("A1", "dep-1", 10, 2, 1, risk(10, 0, 0)), rawRow("A2", "dep-1", 5, 3, 2, risk(10, 5, 5))], { deployment_risk: { "dep-1": risk(15, 0, 4) } });
  const f = strategyFigures(d, t);
  assert.equal(f.pnlNow, 15);
  assert.equal(f.pnlMax, 15, "not 10 + 10");
  assert.equal(f.ddMaxAmount, -4);
  assert.equal(f.trades, 5);
  assert.equal(f.winRate, 0.6);
  assert.equal(f.coins, "SOLUSDT, ETHUSDT");
  // an older Monitor service sends no deployment figures: a deployment with two rows shows no max rather than a wrong one
  const old = strategyFigures(d, tableOf([rawRow("A1", "dep-1", 10, 2, 1, risk(10, 0, 0)), rawRow("A2", "dep-1", 5, 3, 2, risk(10, 5, 5))]));
  assert.equal(old.pnlNow, 15);
  assert.equal(old.pnlMax, null);
  assert.equal(old.ddMaxAmount, null);
});

test("no row yet, no table, an older Monitor service: empty figures, never zeros or NaN", () => {
  const empty = strategyFigures(dep(), tableOf([]));
  assert.equal(empty.pnlNow, null);
  assert.equal(empty.trades, 0);
  assert.equal(empty.winRate, null);
  const none = strategyFigures(dep(), null);
  assert.equal(none.trades, null);
  assert.equal(none.pnlMax, null);
  const noRisk = strategyFigures(dep(), tableOf([rawRow("GraphStrategy-a1", "dep-1", 3, 1, 1)]));
  assert.equal(noRisk.pnlNow, 3);
  assert.equal(noRisk.pnlMax, null);
  assert.equal(noRisk.ddNowAmount, null);
});

test("rows of a deployment: by its deployment id, or by its strategy ids when the row has none", () => {
  const rows = tableOf([rawRow("GraphStrategy-a1", null, 1, 0, 0), rawRow("GraphStrategy-a1", "dep-9", 2, 0, 0), rawRow("x", "dep-1", 3, 0, 0)]).strategies as PnlRow[];
  const mine = rowsOfDeployment(rows, dep());
  assert.deepEqual(mine.map((r) => r.currencies.USDT.total).sort(), [1, 3]);
});

test("the run state: running, stopped, paused, starting", () => {
  assert.equal(deploymentRunState(dep()).label, "running");
  assert.equal(deploymentRunState(dep({ state: "stopped" })).label, "stopped");
  assert.equal(deploymentRunState(dep({ state: "superseded" })).label, "stopped");
  assert.equal(deploymentRunState(dep({ paused_restart: true })).label, "paused");
  assert.equal(deploymentRunState(dep({ node_state: "loading" })).label, "loading");
  assert.equal(deploymentRunState(dep({ node_state: null as unknown as string })).label, "waiting");
});

test("risk figures from the Monitor service: text amounts parse, anything else is skipped", () => {
  assert.deepEqual(parseRisk({ USDT: { peak: "1.5", drawdown: "0.5", max_drawdown: "2", drawdown_pct: 0.01, max_drawdown_pct: null } }), { USDT: { peak: 1.5, drawdown: 0.5, max_drawdown: 2, drawdown_pct: 0.01, max_drawdown_pct: null } });
  assert.deepEqual(parseRisk({ USDT: { peak: null, drawdown: "1", max_drawdown: "1" }, BTC: { peak: "x", drawdown: "1", max_drawdown: "1" }, E: 5, F: { peak: "", drawdown: "1", max_drawdown: "1" } }), {});
  assert.deepEqual(parseRisk(null), {});
  assert.deepEqual(parseRisk([1]), {});
});

test("a multi-coin deployment the Monitor service has no figures for shows no max (a dash), also when it has figures for others", () => {
  const d = dep({ instruments: ["SOLUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"], instrument_id: "SOLUSDT-LINEAR.BYBIT", nautilus_strategy_id: "A1", instances: [{ instrument_id: "SOLUSDT-LINEAR.BYBIT", nautilus_strategy_id: "A1" }, { instrument_id: "ETHUSDT-LINEAR.BYBIT", nautilus_strategy_id: "A2" }] as Deployment["instances"] });
  const t = tableOf([rawRow("A1", "dep-1", 10, 2, 1, risk(10, 0, 0)), rawRow("A2", "dep-1", 5, 3, 2, risk(10, 5, 5))], { deployment_risk: { "dep-other": risk(1, 0, 0) } });
  const f = strategyFigures(d, t);
  assert.equal(f.pnlNow, 15);
  for (const v of [f.pnlMax, f.ddNowAmount, f.ddNowPct, f.ddMaxAmount, f.ddMaxPct]) assert.equal(v, null);
});
