// Unit tests of the Strategy ledger model (Patch D53). Run with `npm test`.

import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import {
  APPROX_NOTE,
  NEW_SESSION_S,
  clockText,
  endedDetail,
  endedText,
  fetchLedger,
  fetchRun,
  footerLine,
  newSessionLine,
  pageQuery,
  parseDetail,
  parsePage,
  parseRun,
  parseSessionInfo,
  runName,
  unavailableText,
  type LedgerRun,
} from "./ledger.ts";
import { parseTable } from "./strategy-pnl.ts";

const money = { realized: "50.0000", unrealized: "0.0000", total: "50.0000", fees: "1.9250" };
const run = (over: Record<string, unknown> = {}) => ({
  id: "a".repeat(16),
  session: "1793721000-peaaaabb",
  strategy_id: "GraphStrategy-a1",
  deployment_id: "dep1",
  name: "SOL Momentum",
  version: 7,
  instrument_id: "SOLUSDT-LINEAR.BYBIT",
  started_at: 1000,
  ended_at: 1600,
  duration_s: 600,
  ended_by: "stopped",
  replaced_by: null,
  approx: false,
  shared: false,
  source: "live",
  idle: false,
  open_positions: 0,
  unpriced_positions: 0,
  fills: 2,
  trades: 1,
  wins: 1,
  losses: 0,
  win_rate: 1,
  currencies: { USDT: money },
  open_at_end: [],
  sids: ["GraphStrategy-a1"],
  keys: ["GraphStrategy-a1@dep1"],
  ...over,
});
const page = (over: Record<string, unknown> = {}) => ({
  ledger: "runs",
  ready: true,
  paper: true,
  runs: [run()],
  total: 1,
  idle_hidden: 0,
  totals: { runs: 1, fills: 2, trades: 1, wins: 1, losses: 0, win_rate: 1, realized: { USDT: "50.000000" }, total: { USDT: "50.000000" }, fees: { USDT: "1.925000" } },
  coins: ["SOLUSDT-LINEAR.BYBIT"],
  stored: 1,
  capacity: 2000,
  limit: 50,
  offset: 0,
  paper_session: null,
  ...over,
});

test("a run is parsed with every figure of a P&L row", () => {
  const r = parseRun(run()) as LedgerRun;
  assert.equal(r.name, "SOL Momentum");
  assert.equal(r.trades, 1);
  assert.equal(r.currencies.USDT.realized, 50);
  assert.equal(r.duration_s, 600);
  assert.equal(r.ended_by, "stopped");
  assert.equal(runName(r), "SOL Momentum v7");
  assert.equal(runName({ name: null, version: null, strategy_id: "GraphStrategy-a1" }), "GraphStrategy-a1");
});

test("an unusable run gives null, an odd value inside a usable one is cleaned", () => {
  for (const bad of [null, [], "x", 5, {}, run({ id: "" }), run({ session: 5 }), run({ strategy_id: null }), run({ started_at: "1" }), run({ ended_at: Infinity }), run({ started_at: NaN })]) {
    assert.equal(parseRun(bad), null, JSON.stringify(bad));
  }
  const r = parseRun(run({ ended_by: "exploded", name: 5, version: "7", currencies: { USDT: 7, BTC: { realized: "nope", fees: {} } }, trades: -3, ended_at: 10 })) as LedgerRun;
  assert.equal(r.ended_by, "unknown");
  assert.equal(r.name, null);
  assert.equal(r.version, null);
  assert.equal(r.trades, 0);
  assert.equal(r.ended_at, r.started_at, "never before it started");
  assert.deepEqual(Object.keys(r.currencies), ["BTC"]);
  assert.equal(r.currencies.BTC.realized, 0);
});

test("a page keeps the usable runs, the totals as text, and refuses what is not a ledger page", () => {
  const p = parsePage(page({ runs: [run(), null, { id: 5 }, run({ id: "b".repeat(16) })], idle_hidden: 3, paper_session: { sid: "1793721000-peaaaabb", started_at: 1700, previous: { ended_at: 1690, reason: "node_restart" }, has_earlier: true } }));
  assert.ok(p);
  assert.equal(p.runs.length, 2);
  assert.equal(p.idleHidden, 3);
  assert.deepEqual(p.totals.realized, { USDT: "50.000000" });
  assert.deepEqual(p.coins, ["SOLUSDT-LINEAR.BYBIT"]);
  assert.equal(p.capacity, 2000);
  assert.equal(p.session?.previous?.reason, "node_restart");
  // the plain list of sessions an older dashboard answers has no marker
  assert.equal(parsePage({ sessions: [], max_sessions: 30 }), null);
  assert.equal(parsePage(null), null);
  assert.equal(parsePage({ ledger: "runs" }), null);
  assert.equal(parsePage({ ledger: "runs", runs: "x" }), null);
  const odd = parsePage(page({ total: "many", totals: 7, coins: [5, "A"], stored: -1, ready: false }));
  assert.ok(odd);
  assert.equal(odd.total, 1);
  assert.equal(odd.totals.runs, 0);
  assert.deepEqual(odd.coins, ["A"]);
  assert.equal(odd.ready, false);
});

test("a run's detail is parsed, and the plain session an older dashboard answers is refused", () => {
  const d = parseDetail({
    ledger: "run",
    run: run(),
    available: true,
    reason: null,
    positions: [],
    positions_total: 0,
    fills: [{ k: "fill", ts: 5 }, { k: "fill" }, 5],
    fills_total: 1,
    events: [{ k: "order", ts: 6 }],
    events_total: 1,
    curve: { key: "GraphStrategy-a1@dep1", currency: "USDT", points: [[1, 0], [2, 3], [2, 4], ["x", 1], [3, NaN]] },
    truncated: false,
    skipped: 0,
  });
  assert.ok(d);
  assert.equal(d.fills.length, 1);
  assert.deepEqual(d.curve?.points, [[1, 0], [2, 3]]);
  assert.equal(parseDetail({ session: {}, fills: [] }), null);
  assert.equal(parseDetail({ ledger: "run", run: { id: 5 } }), null);
  const gone = parseDetail({ ledger: "run", run: run(), available: false, reason: "removed" });
  assert.equal(gone?.available, false);
  assert.equal(gone?.reason, "removed");
  assert.equal(parseDetail({ ledger: "run", run: run(), curve: { points: [[1, 1]] } })?.curve, null, "one point is no curve");
});

test("how a run ended is said in plain words", () => {
  assert.equal(endedText({ ended_by: "stopped", replaced_by: null }), "You stopped it");
  assert.equal(endedText({ ended_by: "replaced", replaced_by: "SOL Trend v1" }), "Replaced by SOL Trend v1");
  assert.equal(endedText({ ended_by: "replaced", replaced_by: null }), "Replaced by another deployment");
  assert.equal(endedText({ ended_by: "node_restart", replaced_by: null }), "Session ended: node restarted");
  assert.equal(endedText({ ended_by: "paper_reset", replaced_by: null }), "Session ended: paper account reset");
  assert.equal(endedText({ ended_by: "mode_switch", replaced_by: null }), "Session ended: mode switched");
  assert.equal(endedText({ ended_by: "unknown", replaced_by: null }), "Ended");
  const open = parseRun(run({ ended_by: "node_restart", open_at_end: [{ position_id: "p", instrument_id: "X", side: "LONG", quantity: "1", avg_px_open: "1", close_px: "2", pnl: { amount: "1", currency: "USDT" }, source: "estimate" }] })) as LedgerRun;
  assert.match(endedDetail(open), /still open and closed by the restart/);
  assert.match(endedDetail(parseRun(run()) as LedgerRun), /removed from Deployment/);
  assert.match(unavailableText("removed"), /30 newest sessions/);
  assert.match(unavailableText("idle"), /did not trade/);
  assert.match(unavailableText("unattributed"), /do not say which deployment/);
  assert.ok(APPROX_NOTE.length > 20);
});

test("the new-session line says when it started and why, and where the history is", () => {
  const info = parseSessionInfo({ sid: "s", started_at: 1_800_000_000, previous: { ended_at: 1_799_999_990, reason: "node_restart" }, has_earlier: true });
  const clock = clockText(1_800_000_000);
  assert.match(clock, /^\d\d:\d\d$/);
  const now = 1_800_000_000 + 60;
  assert.equal(newSessionLine(info, now, false), `A new paper session started at ${clock} because the node was restarted. Earlier history is in Strategy ledger and Previous paper sessions.`);
  const reset = parseSessionInfo({ sid: "s", started_at: 1_800_000_000, previous: { ended_at: 1, reason: "paper_reset" }, has_earlier: true });
  assert.match(newSessionLine(reset, now, true) ?? "", /because the paper account was reset/);
  const unknown = parseSessionInfo({ sid: "s", started_at: 1_800_000_000, previous: null, has_earlier: true });
  assert.equal(newSessionLine(unknown, now, true), `A new paper session started at ${clock}. Earlier history is in Strategy ledger and Previous paper sessions.`);
  // an old session whose block has rows says nothing; an empty block still says it
  const later = 1_800_000_000 + NEW_SESSION_S + 1;
  assert.equal(newSessionLine(info, later, false), null);
  assert.ok(newSessionLine(info, later, true));
  // nothing earlier, nothing to point at
  assert.equal(newSessionLine(parseSessionInfo({ sid: "s", started_at: 1_800_000_000, previous: null, has_earlier: false }), now, true), null);
  assert.equal(newSessionLine(null, now, true), null);
  assert.equal(parseSessionInfo({ sid: 5 }), null);
  assert.equal(parseSessionInfo(null), null);
});

test("the footer line names the runs, the trades and the money", () => {
  const p = parsePage(page());
  assert.ok(p);
  assert.equal(footerLine(p.totals, (m, signed) => Object.entries(m).map(([c, a]) => `${signed ? "+" : ""}${a} ${c}`).join(", ")), "1 run · 1 trades · 1 won · 0 lost · win rate 100% · realized +50.000000 USDT · fees 1.925000 USDT");
});

test("the query string carries only what is set", () => {
  assert.equal(pageQuery({}), "ledger=runs&limit=50&offset=0");
  assert.equal(pageQuery({ limit: 10, offset: 20, instrumentId: "SOLUSDT-LINEAR.BYBIT", q: "  mean  ", idle: true, session: "1793721000-pe" }), "ledger=runs&limit=10&offset=20&instrument_id=SOLUSDT-LINEAR.BYBIT&q=mean&idle=1&session=1793721000-pe");
  assert.equal(pageQuery({ q: "   " }), "ledger=runs&limit=50&offset=0");
  assert.equal(pageQuery({ q: "x".repeat(100) }).includes("x".repeat(65)), false, "at most 64 characters");
});

const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
});
const answer = (status: number, body: unknown) => (async () => new Response(JSON.stringify(body), { status })) as typeof fetch;

test("a dashboard without the ledger is recognised: 404, or the plain list of sessions", async () => {
  globalThis.fetch = answer(404, {});
  assert.equal(await fetchLedger({}), "unavailable");
  globalThis.fetch = answer(200, { sessions: [], max_sessions: 30 });
  assert.equal(await fetchLedger({}), "unavailable");
  globalThis.fetch = answer(200, page());
  const p = await fetchLedger({});
  assert.notEqual(p, "unavailable");
  globalThis.fetch = answer(500, {});
  await assert.rejects(() => fetchLedger({}));
  globalThis.fetch = answer(200, { session: {}, fills: [] });
  assert.equal(await fetchRun("1793721000-pe", "a".repeat(16)), "unavailable");
  globalThis.fetch = answer(404, { error: "not_found" });
  assert.equal(await fetchRun("1793721000-pe", "a".repeat(16)), "gone");
});

test("the P&L table carries the running rows, their state and the whole-session figures", () => {
  const row = { key: "a@d", strategy_id: "a", deployment_id: "d", name: "N", version: 1, instrument_id: null, open_positions: 1, unpriced_positions: 0, fills: 1, trades: 0, wins: 0, losses: 0, win_rate: null, currencies: {} };
  const t = parseTable({ generation: 1, paper: true, strategies: [{ ...row, run_state: "stopping" }, { ...row, key: "b@d", strategy_id: "b" }, { ...row, key: "c@d", strategy_id: "c", run_state: "weird" }], session: { fills: 9, trades: 4, wins: 3, losses: 1, currencies: { USDT: { realized: "12.5", unrealized: "0", total: "12.5", fees: "1" } } }, ended_runs: 2 });
  assert.ok(t);
  assert.deepEqual(t.strategies.map((r) => r.run_state), ["stopping", "running", "running"]);
  assert.equal(t.endedRuns, 2);
  assert.equal(t.session?.trades, 4);
  assert.equal(t.session?.currencies.USDT.realized, 12.5);
  // an older dashboard: no session figures, nothing ended
  const old = parseTable({ generation: 1, strategies: [row] });
  assert.equal(old?.session, null);
  assert.equal(old?.endedRuns, 0);
  assert.equal(old?.strategies[0].run_state, "running");
  assert.equal(parseTable({ generation: 1, strategies: [], session: "x", ended_runs: "no" })?.session, null);
});

test("every way a run can end has its own plain words, and a removal is not worded as a stop by you", () => {
  const word = (ended_by: LedgerRun["ended_by"]) => endedText({ ended_by, replaced_by: null });
  assert.equal(word("stopped"), "You stopped it");
  assert.equal(word("removed"), "It was removed from Deployment");
  assert.equal(word("error"), "It ended with an error");
  assert.equal(word("killed"), "It was ended by the kill switch");
  assert.equal(word("paused"), "It is paused until the node restarts");
  for (const code of ["stopped", "removed", "replaced", "error", "killed", "paused", "node_restart", "paper_reset", "mode_switch"]) {
    assert.equal(parseRun(run({ ended_by: code }))?.ended_by, code, code);
  }
  assert.equal(parseRun(run({ ended_by: "who knows" }))?.ended_by, "unknown");
  assert.notEqual(word("removed"), word("stopped"));
  const removed = parseRun(run({ ended_by: "removed" })) as LedgerRun;
  assert.match(endedDetail(removed), /cannot tell a stop by you from another removal/);
  assert.match(endedDetail(parseRun(run({ ended_by: "error" })) as LedgerRun), /node status said so/);
});
