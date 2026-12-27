import assert from "node:assert/strict";
import { test } from "node:test";
import { balanceText, closeSourceLabel, moneyMapText, parseDetail, parseSession, parseSessions, pnlTone, reasonLabel, trimZeros } from "./paper-sessions.ts";

const session = {
  sid: "1793721000-pe1",
  started_at: 1793721000,
  ended_at: 1793721400,
  end_reason: "node_restart",
  strategies: ["GraphStrategy-000"],
  fills: 2,
  trades: 1,
  realized_pnl: { USDT: "23.075" },
  fees: { USDT: "3.85" },
  start_balance: { currency: "USDT", total: "10000.00", free: "10000", locked: "0", ts: 1793721005 },
  end_balance: { currency: "USDT", total: "9998.075", free: "9998", locked: "0" },
  end_equity: { currency: "USDT", total: "10053.575" },
  closed_by_restart: [{ position_id: "P-1", instrument_id: "BTCUSDT-LINEAR.BYBIT", side: "LONG", quantity: "0.05", close_px: "71110", pnl: { amount: "55.5", currency: "USDT" }, source: "node_paper_state", note: "closed by restart at the last mark price" }],
  end_estimated: false,
  truncated: false,
  records: 7,
};

test("a session summary is parsed with its closed-by-restart positions", () => {
  const s = parseSession(session);
  assert.ok(s);
  assert.equal(s.sid, "1793721000-pe1");
  assert.equal(s.closed_by_restart[0].pnl?.amount, "55.5");
  assert.equal(s.closed_by_restart[0].source, "node_paper_state");
  assert.equal(s.end_equity?.total, "10053.575");
  assert.deepEqual(s.strategies, ["GraphStrategy-000"]);
});

test("unusable sessions are dropped instead of breaking the page", () => {
  assert.equal(parseSession(null), null);
  assert.equal(parseSession({ sid: 5 }), null);
  assert.equal(parseSession({ sid: "x", started_at: "soon" }), null);
  assert.deepEqual(parseSessions({ sessions: [session, { nope: true }, 3, null] }).map((s) => s.sid), ["1793721000-pe1"]);
  assert.deepEqual(parseSessions(undefined), []);
  assert.deepEqual(parseSessions({ sessions: "x" }), []);
});

test("missing optional parts get safe defaults", () => {
  const s = parseSession({ sid: "1793721000-pe1", started_at: 1 });
  assert.ok(s);
  assert.deepEqual([s.fills, s.trades, s.strategies, s.closed_by_restart, s.ended_at, s.start_balance], [0, 0, [], [], null, null]);
  assert.deepEqual(s.realized_pnl, {});
});

test("a session detail keeps only well-formed records", () => {
  const d = parseDetail({ session, fills: [{ k: "fill", ts: 5 }, { ts: 6 }], trades: [], events: [{ k: "order", ts: 4 }, "x"], events_total: 40 });
  assert.ok(d);
  assert.equal(d.fills.length, 1);
  assert.equal(d.events.length, 1);
  assert.equal(d.events_total, 40);
  assert.equal(parseDetail({ fills: [] }), null);
});

test("labels and number text", () => {
  assert.equal(reasonLabel("node_restart"), "Node restart");
  assert.equal(reasonLabel("paper_reset"), "Paper account reset");
  assert.equal(reasonLabel("mode_switch"), "Mode switch");
  assert.equal(reasonLabel("something_new"), "something_new");
  assert.equal(reasonLabel(null), "—");
  assert.match(closeSourceLabel("estimate"), /estimate/);
  assert.match(closeSourceLabel("node_paper_state"), /node/);
  assert.match(closeSourceLabel("whatever"), /unknown/);
  assert.equal(trimZeros("10000.00"), "10000");
  assert.equal(trimZeros("1.2500"), "1.25");
  assert.equal(trimZeros("-0.5"), "-0.5");
  assert.equal(trimZeros(null), "—");
  assert.equal(balanceText({ currency: "USDT", total: "9998.0750" }), "9998.075 USDT");
  assert.equal(balanceText(null), "—");
});

test("PnL text and colour", () => {
  assert.equal(moneyMapText({ USDT: "23.075" }), "+23.075 USDT");
  assert.equal(moneyMapText({ USDT: "-4.10" }), "-4.1 USDT");
  assert.equal(moneyMapText({}), "—");
  assert.equal(moneyMapText({ USDT: "1", USDC: "-2" }), "+1 USDT, -2 USDC");
  assert.equal(pnlTone({ USDT: "0.5" }), "pos");
  assert.equal(pnlTone({ USDT: "-0.5" }), "neg");
  assert.equal(pnlTone({ USDT: "0" }), "");
  assert.equal(pnlTone({}), "");
});

test("Patch D20: a session carries its recorded strategy labels and equity totals; older ones have neither", () => {
  const s = parseSession({
    ...session,
    strategy_labels: { "GraphStrategy-000": { name: "SOL Momentum", version: 7, deployment_id: "d1" } },
    equity_summary: { currency: "USDT", points: 4, start: 10000, end: 10043.65, peak: 10100, max_drawdown_pct: -1.5 },
  });
  assert.ok(s);
  assert.equal(s.strategy_labels?.["GraphStrategy-000"].name, "SOL Momentum");
  assert.equal(s.strategy_labels?.["GraphStrategy-000"].source, "journal");
  assert.equal(s.equity_summary?.max_drawdown_pct, -1.5);
  const old = parseSession(session);
  assert.ok(old);
  assert.deepEqual(old.strategy_labels, {});
  assert.equal(old.equity_summary, null);
});

test("Patch D20: the session detail carries the stored equity curve, or null", () => {
  const withCurve = parseDetail({ session, fills: [], trades: [], events: [], events_total: 0, equity: { currency: "USDT", peak: 10100, max_drawdown_pct: -2, points: [[1793721010, 10000, 0], [1793721040, 9900, -0.99]] } });
  assert.equal(withCurve?.equity?.points.length, 2);
  assert.equal(parseDetail({ session, fills: [], trades: [], events: [], events_total: 0 })?.equity, null);
  assert.equal(parseDetail({ session, fills: [], trades: [], events: [], events_total: 0, equity: null })?.equity, null);
});

test("Patch 4.4: a session carries its per-strategy P&L summary and the detail its curves; older ones have neither", () => {
  const row = { strategy_id: "GraphStrategy-000", deployment_id: "d1", name: "SOL Momentum", version: 7, fills: 2, trades: 1, wins: 1, losses: 0, win_rate: 1, open_positions: 1, unpriced_positions: 0, currencies: { USDT: { realized: "23.0750", unrealized: "55.5000", total: "78.5750", fees: "3.850000" } } };
  const s = parseSession({ ...session, strategy_pnl: { strategies: [row], deployments: [], combined: row, unrealized_is: "settled_at_restart" } });
  assert.equal(s?.strategy_pnl?.strategies[0].currencies.USDT.total, 78.575);
  assert.equal(s?.strategy_pnl?.combined.trades, 1);
  assert.equal(parseSession(session)?.strategy_pnl, null);
  const detail = parseDetail({ session, fills: [], trades: [], events: [], events_total: 0, strategy_pnl_series: { currency: "USDT", series: { "GraphStrategy-000": [[1793721010, 0], [1793721040, 55.5]] } } });
  assert.equal(detail?.strategy_pnl_series?.series["GraphStrategy-000"].length, 2);
  assert.equal(parseDetail({ session, fills: [], trades: [], events: [], events_total: 0 })?.strategy_pnl_series, null);
});
