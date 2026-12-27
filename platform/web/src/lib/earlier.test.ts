// Unit tests of the earlier paper sessions model (Patch D57). Run with `npm test`.

import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import {
  EARLIER_PREF_KEY,
  ENDED_LATE_NOTE,
  openAtEndNote,
  allSessionsRow,
  appendPage,
  dividerText,
  emptyEarlier,
  fetchEarlier,
  fetchEarlierTotals,
  openAtEndText,
  parseFill,
  parsePage,
  parseTotals,
  readEarlierPref,
  sessionEndText,
  sessionNotes,
  shownLine,
  totalsLine,
  totalsNotes,
  totalsToPnl,
  viewFromPage,
  writeEarlierPref,
  type EarlierFill,
  type KeyValueStore,
} from "./earlier.ts";
import { newSessionLine } from "./ledger.ts";
import type { HistoryRow } from "./position-history.ts";

const row = (over: Record<string, unknown> = {}) => ({
  id: "P:1",
  position_id: "P",
  instrument_id: "SOLUSDT-LINEAR.BYBIT",
  strategy_id: "GraphStrategy-a1",
  deployment_id: "dep1",
  side: "LONG",
  quantity: "0.5",
  avg_px_open: "150",
  avg_px_close: "155",
  ts_opened: 1000,
  ts_closed: 1060,
  duration_s: 60,
  realized_pnl: { amount: "2.5", currency: "USDT" },
  fees: null,
  return_pct: "3.3333",
  exit_reason: null,
  ...over,
});
const fill = (over: Record<string, unknown> = {}) => ({
  id: "f1",
  ts: 1010,
  instrument_id: "SOLUSDT-LINEAR.BYBIT",
  side: "BUY",
  qty: "0.5",
  px: "150",
  fee: { amount: "0.04", currency: "USDT" },
  strategy_id: "GraphStrategy-a1",
  order_id: "O-1",
  trade_id: "T-1",
  position_id: "P",
  ...over,
});
const session = (over: Record<string, unknown> = {}, rows: unknown[] = [row()]) => ({
  sid: "1793721000-peaaaabb",
  started_at: 1000,
  ended_at: 1900,
  started_approx: false,
  ended_late: false,
  end_reason: "node_restart",
  truncated: false,
  fills: 2,
  trades: 1,
  records: 5,
  labels: { "GraphStrategy-a1": { name: "SOL Momentum", version: 7, deployment_id: "dep1", instrument_id: null } },
  open_at_end: [],
  open_at_end_total: 0,
  available: true,
  skipped: 0,
  rows_total: rows.length,
  rows,
  ...over,
});
const totals = (over: Record<string, unknown> = {}) => ({
  runs: 3,
  fills: 8,
  trades: 4,
  wins: 3,
  losses: 1,
  win_rate: 0.75,
  realized: { USDT: "12.500000" },
  unrealized: { USDT: "0.000000" },
  total: { USDT: "12.500000" },
  fees: { USDT: "0.320000" },
  sessions: 2,
  open_at_end: 0,
  unlisted_runs: 0,
  unlisted_trades: 0,
  without_figures: 0,
  ...over,
});
const page = (kind: string, over: Record<string, unknown> = {}, sessions: unknown[] = [session()]) => ({
  earlier: kind,
  ready: true,
  paper: true,
  sessions,
  next: null,
  stored: 1,
  skipped: 0,
  pending: 0,
  totals: totals(),
  paper_session: { sid: "1793722000-peaaaabb", started_at: 2000, previous: { ended_at: 1900, reason: "node_restart" }, has_earlier: true },
  server_time: 3000,
  ...over,
});

test("a page of positions keeps the usable sessions and rows and refuses what is not an earlier page", () => {
  const p = parsePage(page("positions", {}, [session({}, [row(), row({ id: "" }), null, row({ id: "P:2", ts_closed: "x" }), row({ id: "P:3", side: "UP", quantity: { x: 1 } })]), null, { sid: "" }]), "positions");
  assert.ok(p);
  assert.equal(p.sessions.length, 1);
  const rows = p.sessions[0].rows as HistoryRow[];
  assert.deepEqual(rows.map((r) => r.id), ["P:1", "P:3"]);
  assert.equal(rows[1].side, null);
  assert.equal(rows[1].quantity, null);
  assert.equal(p.sessions[0].labels["GraphStrategy-a1"].name, "SOL Momentum");
  assert.equal(p.totals?.trades, 4);
  assert.equal(p.session?.previous?.reason, "node_restart");
  // the plain list of sessions an older dashboard answers has no marker; another kind's page is not this kind's
  assert.equal(parsePage({ sessions: [], max_sessions: 30 }, "positions"), null);
  assert.equal(parsePage(page("fills"), "positions"), null);
  assert.equal(parsePage(null, "positions"), null);
  assert.equal(parsePage({ earlier: "positions", sessions: "no" }, "positions"), null);
});

test("a page of fills carries only what the journal stored", () => {
  const p = parsePage(page("fills", {}, [session({}, [fill(), fill({ id: "f2", side: "SELL", fee: { amount: "x", currency: "USDT" } }), { id: "f3" }, fill({ ts: NaN, id: "f4" })])]), "fills");
  assert.ok(p);
  const rows = p.sessions[0].rows as EarlierFill[];
  assert.deepEqual(rows.map((f) => f.id), ["f1", "f2"]);
  assert.equal(rows[1].fee, null, "a fee that is not a number is not shown");
  assert.deepEqual(Object.keys(rows[0]).sort(), ["fee", "id", "instrument_id", "order_id", "position_id", "px", "qty", "side", "strategy_id", "trade_id", "ts"]);
  assert.equal(parseFill({ id: "a" }), null);
});

test("an odd session is cleaned, never trusted", () => {
  const p = parsePage(page("positions", {}, [session({ ended_at: 5, fills: -3, trades: "x", labels: { a: 5, b: { name: 7 } }, rows_total: 0, open_at_end: "no", started_approx: "yes" }, [row()])]), "positions");
  assert.ok(p);
  const s = p.sessions[0];
  assert.equal(s.ended_at, s.started_at, "never before it started");
  assert.equal(s.fills, 0);
  assert.equal(s.trades, 0);
  assert.deepEqual(s.labels, {});
  assert.equal(s.rowsTotal, 1, "never fewer than the rows held");
  assert.equal(s.startedApprox, false);
  assert.deepEqual(s.openAtEnd, []);
});

test("the totals keep decimal strings, and null where the dashboard did not tell", () => {
  const t = parseTotals({ ...totals(), unlisted_runs: undefined, without_figures: "x", realized: { USDT: "1e22", BTC: "0.5" } });
  assert.ok(t);
  assert.deepEqual(t.realized, { BTC: "0.5" });
  assert.equal(t.unlistedRuns, null);
  assert.equal(t.withoutFigures, null);
  assert.equal(parseTotals(null), null);
  assert.equal(parseTotals({ trades: 4, wins: 3 })?.win_rate, 0.75);
});

test("Show more adds older sessions below, and a session already held is never added twice", () => {
  const first = viewFromPage(parsePage(page("positions", { next: "s1" }, [session({ sid: "1793721000-a" }), session({ sid: "1793720000-b" })]), "positions")!);
  assert.equal(first.status, "ready");
  const more = appendPage(first, parsePage(page("positions", { next: null, skipped: 1 }, [session({ sid: "1793720000-b" }), session({ sid: "1793719000-c" })]), "positions")!);
  assert.deepEqual(more.sessions.map((s) => s.sid), ["1793721000-a", "1793720000-b", "1793719000-c"]);
  assert.equal(more.next, null);
  assert.equal(more.skipped, 1);
  assert.equal(emptyEarlier().status, "idle");
  assert.equal(viewFromPage(parsePage(page("positions", { pending: 1 }), "positions")!).pending, true);
});

test("the dividing line names the session in the words of Strategy ledger, with the approximate marks", () => {
  const s = parsePage(page("positions"), "positions")!.sessions[0];
  assert.equal(sessionEndText(s), "Session ended: node restarted");
  assert.match(dividerText(s), /^Earlier session: started \d{4}-\d\d-\d\d \d\d:\d\d:\d\d · ended \d{4}-\d\d-\d\d \d\d:\d\d:\d\d · Session ended: node restarted$/);
  assert.equal(sessionEndText({ endReason: "paper_reset" }), "Session ended: paper account reset");
  assert.equal(sessionEndText({ endReason: "mode_switch" }), "Session ended: mode switched");
  assert.equal(sessionEndText({ endReason: null }), "Session ended");
  assert.ok(!dividerText(s).includes("~"));
  const late = { ...s, endedLate: true, startedApprox: true };
  assert.equal((dividerText(late).match(/~/g) ?? []).length, 2);
});

test("a session says what the list does not show", () => {
  const s = parsePage(page("positions", {}, [session({ rows_total: 800, truncated: true, skipped: 2 })]), "positions")!.sessions[0];
  const notes = sessionNotes(s, "positions");
  assert.equal(notes.length, 3);
  assert.match(notes.join("|"), /only the first recorded events are stored/);
  assert.match(notes.join("|"), /Showing the newest 1 of 800 closed positions/);
  assert.match(notes.join("|"), /2 stored records were unreadable/);
  assert.match(sessionNotes({ ...s, rows: [], rowsTotal: 4 }, "fills").join("|"), /newest 0 of 4 fills/);
  const gone = { ...s, available: false };
  // Patch D75: in a strategy tab no sentence names a total or the size of the whole session
  const longOne = { ...s, truncated: true, rows: [], rowsTotal: 40 };
  assert.ok(!/total|of 40/i.test(sessionNotes(longOne, "positions", "strategy").join(" ")), sessionNotes(longOne, "positions", "strategy").join(" "));
  assert.ok(!/total/i.test(sessionNotes(gone, "positions", "strategy").join(" ")));
  assert.deepEqual(sessionNotes(gone, "positions"), ["The records of this session are no longer stored. The totals below still count it."]);
  assert.deepEqual(sessionNotes(parsePage(page("positions"), "positions")!.sessions[0], "positions"), []);
});

test("a position still open at the end is worded as the session stored it, never as a fill or a trade", () => {
  const s = parsePage(
    page("positions", {}, [session({ open_at_end: [{ position_id: "P9", instrument_id: "SOLUSDT-LINEAR.BYBIT", side: "LONG", quantity: "3", avg_px_open: "150", close_px: "151.5", pnl: { amount: "4.5", currency: "USDT" }, source: "estimate" }], open_at_end_total: 1 })]),
    "positions",
  )!.sessions[0];
  const text = openAtEndText(s.openAtEnd[0]);
  assert.match(text, /closed by the restart at 151.5/);
  assert.match(text, /estimate from the last mark the dashboard saw/);
  assert.match(text, /Not a trade of the list above/);
  assert.match(openAtEndText({ ...s.openAtEnd[0], source: "node_paper_state" }), /price from the node's paper state/);
  assert.match(openAtEndText({ ...s.openAtEnd[0], source: "unknown", close_px: null, pnl: null }), /closing price unknown/);
});

test("the footers say what is shown and the totals of all earlier sessions, and why they can differ", () => {
  const p = parsePage(page("positions", { totals: totals({ unlisted_trades: 2, without_figures: 1 }) }), "positions")!;
  const rows = p.sessions[0].rows as HistoryRow[];
  assert.equal(shownLine(rows, 1), "Shown from 1 earlier session: 1 closed · 1 won · 0 lost · win rate 100% · net +2.5 USDT");
  assert.equal(totalsLine(p.totals!), "All 2 earlier sessions with figures: 4 closed · 3 won · 1 lost · win rate 75% · realized +12.5 USDT · fees 0.32 USDT");
  const notes = totalsNotes(p.totals!, { next: null, skipped: 1 });
  assert.equal(notes.length, 3);
  assert.match(notes[0], /2 of these trades belong to older sessions whose details are no longer stored/);
  assert.match(notes[1], /1 stored session has no per-strategy figures/);
  assert.match(notes[2], /1 stored session could not be read and was skipped/);
  assert.deepEqual(totalsNotes(parseTotals(totals())!, { next: null, skipped: 0 }), []);
});

test("All paper sessions is the earlier totals plus the running session, so no trade is counted twice or left out", () => {
  const earlier = parseTotals(totals())!;
  const live = { open_positions: 1, unpriced_positions: 0, fills: 4, trades: 2, wins: 1, losses: 1, win_rate: 0.5, currencies: { USDT: { realized: 3, unrealized: 1.5, total: 4.5, fees: 0.1 }, BTC: { realized: 0.1, unrealized: 0, total: 0.1, fees: 0 } } };
  const all = allSessionsRow(earlier, live);
  assert.equal(all.trades, 6);
  assert.equal(all.wins, 4);
  assert.equal(all.losses, 2);
  assert.equal(all.fills, 12);
  assert.equal(all.open_positions, 1);
  assert.equal(all.win_rate, 4 / 6);
  assert.equal(all.currencies.USDT.realized, 15.5);
  assert.equal(all.currencies.USDT.total, 17);
  assert.ok(Math.abs(all.currencies.USDT.fees - 0.42) < 1e-9);
  assert.equal(all.currencies.BTC.realized, 0.1, "currencies are never added together");
  assert.deepEqual(allSessionsRow(earlier, null), totalsToPnl(earlier));
});

test("the choice is on for a browser that never chose, off only when stored as 0, and a broken storage never breaks the page", () => {
  const mem = new Map<string, string>();
  const store: KeyValueStore = { getItem: (k) => mem.get(k) ?? null, setItem: (k, v) => void mem.set(k, v), removeItem: (k) => void mem.delete(k) };
  assert.equal(readEarlierPref(store), true);
  assert.equal(readEarlierPref(null), true);
  writeEarlierPref(store, false);
  assert.equal(mem.get(EARLIER_PREF_KEY), "0");
  assert.equal(readEarlierPref(store), false);
  mem.set(EARLIER_PREF_KEY, "garbage");
  assert.equal(readEarlierPref(store), true);
  writeEarlierPref(store, true);
  assert.equal(mem.has(EARLIER_PREF_KEY), false, "on is the default: nothing is stored");
  const broken: KeyValueStore = {
    getItem: () => {
      throw new Error("blocked");
    },
    setItem: () => {
      throw new Error("blocked");
    },
    removeItem: () => {
      throw new Error("blocked");
    },
  };
  assert.equal(readEarlierPref(broken), true);
  assert.doesNotThrow(() => writeEarlierPref(broken, false));
  assert.doesNotThrow(() => writeEarlierPref(null, false));
});

test("the new-session line says the earlier sessions are below only when the block lists them", () => {
  const info = { sid: "s", started_at: 1000, previous: { ended_at: 990, reason: "node_restart" }, has_earlier: true };
  const plain = newSessionLine(info, 1100, true);
  assert.match(plain!, /Earlier history is in Strategy ledger and Previous paper sessions\.$/);
  const below = newSessionLine(info, 1100, true, "The closed positions of earlier paper sessions are listed below.");
  assert.match(below!, /because the node was restarted\. The closed positions of earlier paper sessions are listed below\. More history is in Strategy ledger and Previous paper sessions\.$/);
  assert.equal(newSessionLine(null, 1100, true, "x"), null);
  assert.equal(newSessionLine(info, 1000 + 7200, false, "x"), null);
});

const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
});
const answer = (status: number, body: unknown, seen?: string[]) =>
  (async (url: string | URL | Request) => {
    seen?.push(String(url));
    return new Response(JSON.stringify(body), { status });
  }) as typeof fetch;

test("a dashboard without the earlier sessions is recognised: 404, or the plain list of sessions", async () => {
  globalThis.fetch = answer(404, {});
  assert.equal(await fetchEarlier("positions", null), "unavailable");
  assert.equal(await fetchEarlierTotals(), "unavailable");
  globalThis.fetch = answer(200, { sessions: [], max_sessions: 30 });
  assert.equal(await fetchEarlier("positions", null), "unavailable");
  assert.equal(await fetchEarlier("fills", null), "unavailable");
  assert.equal(await fetchEarlierTotals(), "unavailable");
  globalThis.fetch = answer(500, {});
  await assert.rejects(() => fetchEarlier("fills", null));
  await assert.rejects(() => fetchEarlierTotals());
});

test("the requests: a few sessions at a time, the next ones after the last one held, and the totals alone", async () => {
  const seen: string[] = [];
  globalThis.fetch = answer(200, page("positions"), seen);
  assert.notEqual(await fetchEarlier("positions", null), "unavailable");
  await fetchEarlier("positions", "1793721000-peaaaabb");
  assert.deepEqual(seen, ["/monitor/api/paper-sessions?earlier=positions&limit=3", "/monitor/api/paper-sessions?earlier=positions&limit=3&after=1793721000-peaaaabb"]);
  globalThis.fetch = answer(200, { earlier: "totals", ready: true, paper: true, totals: totals(), paper_session: page("x").paper_session }, seen);
  const t = await fetchEarlierTotals();
  assert.notEqual(t, "unavailable");
  if (t !== "unavailable") {
    assert.equal(t.totals?.trades, 4);
    assert.equal(t.session?.sid, "1793722000-peaaaabb");
  }
  assert.equal(seen[2], "/monitor/api/paper-sessions?earlier=totals");
  // outside paper mode the dashboard lists nothing
  globalThis.fetch = answer(200, page("positions", { paper: false, totals: null }, []));
  const off = await fetchEarlier("positions", null);
  assert.notEqual(off, "unavailable");
  if (off !== "unavailable") assert.deepEqual([off.paper, off.sessions.length, off.totals], [false, 0, null]);
});

test("positions still open at the end are named in the footer notes, in the words the P&L line uses", () => {
  const some = parseTotals(totals({ open_at_end: 2 }))!;
  assert.equal(some.openAtEnd, 2);
  const notes = totalsNotes(some, { next: null, skipped: 0 });
  assert.deepEqual(notes, [openAtEndNote(2)]);
  assert.match(notes[0], /^2 positions were still open when their session ended\. Their realized part \(the fee of the opening fill and any partial close\) is in these totals, but they are not rows, so the realized figure can differ from the rows listed\.$/);
  assert.match(openAtEndNote(1), /^1 position was still open when its session ended\. Its realized part .* it is not a row, so/);
  assert.deepEqual(totalsNotes(parseTotals(totals({ open_at_end: 0 }))!, { next: null, skipped: 0 }), []);
  assert.equal(parseTotals({ ...totals(), open_at_end: undefined })?.openAtEnd, null);
});

test("a Show more that finds nothing and skipped nothing says the list changed; a skipped session does not", () => {
  const first = viewFromPage(parsePage(page("positions", { next: "s1" }, [session({ sid: "1793721000-a" })]), "positions")!);
  const gone = appendPage(first, parsePage(page("positions", { next: null }, []), "positions")!);
  assert.equal(gone.cursorLost, true);
  assert.equal(gone.next, null);
  assert.equal(gone.sessions.length, 1, "what is shown stays");
  const skipped = appendPage(first, parsePage(page("positions", { next: null, skipped: 1 }, []), "positions")!);
  assert.equal(skipped.cursorLost, false);
  assert.equal(first.stalled, false);
});

test("the late-end note no longer claims every figure is exact", () => {
  assert.match(ENDED_LATE_NOTE, /The closed positions are exact/);
  assert.doesNotMatch(ENDED_LATE_NOTE, /figures are exact/);
});
