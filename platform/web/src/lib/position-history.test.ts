// Unit tests of the Position history row model (Patch D43). Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  SORT,
  addDecimal,
  applyPage,
  applyUpdate,
  coverageNote,
  emptyHistory,
  filterRows,
  fmtDecimal,
  fmtMoney,
  fmtNet,
  fmtReturn,
  footerText,
  fromSnapshot,
  mergeRows,
  parseBlock,
  parseRow,
  parseRows,
  resultTone,
  totals,
  trimDecimal,
  type HistoryRow,
} from "./position-history.ts";
import { fmtDuration } from "./format.ts";
import { NO_FILTER } from "./monitor-filter.ts";
import { HIDDEN_LATE_KEY, cleanHidden, loadHidden, saveHidden, setHidden } from "./late-kinds.ts";
import type { LabelMap } from "./strategy-labels.ts";

const LINK = "LINKUSDT-LINEAR.BYBIT";
const BTC = "BTCUSDT-LINEAR.BYBIT";

const raw = (over: Record<string, unknown> = {}) => ({
  id: "LINKUSDT-LINEAR.BYBIT-GraphStrategy-003:abc",
  position_id: "LINKUSDT-LINEAR.BYBIT-GraphStrategy-003",
  instrument_id: LINK,
  strategy_id: "GraphStrategy-003",
  deployment_id: "dep-1",
  side: "SHORT",
  quantity: "41.5",
  avg_px_open: "12.480",
  avg_px_close: "12.560",
  ts_opened: 1_800_000_001,
  ts_closed: 1_800_000_152,
  duration_s: 151,
  realized_pnl: { amount: "-3.89153800", currency: "USDT" },
  fees: { amount: "0.57153800", currency: "USDT" },
  return_pct: "-0.7514",
  exit_reason: "stop loss (mark 1 s)",
  ...over,
});

const row = (over: Record<string, unknown> = {}): HistoryRow => {
  const r = parseRow(raw(over));
  assert.ok(r);
  return r;
};

const labels: LabelMap = {
  "GraphStrategy-003": { name: "LINK Scalper", version: 4, deployment_id: "dep-1", instrument_id: LINK },
  "GraphStrategy-004": { name: "BTC Trend", version: 2, deployment_id: "dep-2", instrument_id: BTC },
};

test("a row from the dashboard is read as is; money and prices stay decimal strings", () => {
  const r = row();
  assert.equal(r.side, "SHORT");
  assert.equal(r.quantity, "41.5");
  assert.deepEqual(r.realized_pnl, { amount: "-3.89153800", currency: "USDT" });
  assert.deepEqual(r.fees, { amount: "0.57153800", currency: "USDT" });
  assert.equal(r.return_pct, "-0.7514");
  assert.equal(r.exit_reason, "stop loss (mark 1 s)");
  assert.equal(fmtDuration(r.duration_s), "2m 31s");
});

test("what the dashboard could not tell is null, never a made-up value", () => {
  const r = row({ side: "FLAT", quantity: null, avg_px_close: "x", realized_pnl: { amount: "1", currency: "" }, fees: null, return_pct: null, exit_reason: "", duration_s: null, ts_opened: null, strategy_id: null });
  assert.deepEqual([r.side, r.quantity, r.avg_px_close, r.realized_pnl, r.fees, r.return_pct, r.exit_reason, r.duration_s, r.ts_opened, r.strategy_id], Array(10).fill(null));
});

test("a row without an id or a close time, or not an object, is dropped", () => {
  assert.equal(parseRow(null), null);
  assert.equal(parseRow([]), null);
  assert.equal(parseRow(raw({ id: "" })), null);
  assert.equal(parseRow(raw({ ts_closed: "now" })), null);
  assert.equal(parseRow(raw({ ts_closed: Number.NaN })), null);
  assert.deepEqual(parseRows([raw(), 5, raw({ id: undefined })]).length, 1);
  assert.deepEqual(parseRows("nope"), []);
});

test("a block needs its figures and a rows list; the cut flag is carried", () => {
  assert.equal(parseBlock(null), null);
  assert.equal(parseBlock({ generation: 1, total: 2 }), null);
  const b = parseBlock({ generation: 3, total: 120, dropped: 4, capacity: 1000, rows: [raw()], cut: true });
  assert.ok(b);
  assert.deepEqual([b.generation, b.total, b.dropped, b.capacity, b.rows.length, b.cut], [3, 120, 4, 1000, 1, true]);
  assert.equal(parseBlock({ generation: 1, total: 0, rows: [] })?.cut, false);
});

test("merging keeps one row per id, newest first, and the newer copy wins", () => {
  const a = row({ id: "a", ts_closed: 100 });
  const b = row({ id: "b", ts_closed: 300 });
  const c = row({ id: "c", ts_closed: 200 });
  assert.deepEqual(mergeRows([a, b], [c]).map((r) => r.id), ["b", "c", "a"]);
  const later = row({ id: "a", ts_closed: 100, exit_reason: "take profit" });
  const merged = mergeRows([a, b], [later]);
  assert.equal(merged.find((r) => r.id === "a")?.exit_reason, "take profit");
  assert.equal(merged.length, 2);
  const same = [a];
  assert.equal(mergeRows(same, []), same, "nothing incoming: the same list");
  const many = Array.from({ length: 1100 }, (_, i) => row({ id: `r${i}`, ts_closed: i }));
  assert.equal(mergeRows([], many).length, 1000);
  assert.equal(mergeRows([], many)[0].id, "r1099");
});

test("a snapshot replaces the view; an update of the same generation adds rows; another generation is not taken", () => {
  const block = parseBlock({ generation: 2, total: 2, rows: [raw({ id: "a", ts_closed: 10 })] });
  assert.ok(block);
  const view = fromSnapshot(block);
  assert.deepEqual([view.generation, view.loaded, view.rows.length], [2, true, 1]);
  const next = parseBlock({ generation: 2, total: 3, dropped: 0, rows: [raw({ id: "b", ts_closed: 20 })] });
  assert.ok(next);
  const updated = applyUpdate(view, next);
  assert.deepEqual([updated.rows.map((r) => r.id), updated.total], [["b", "a"], 3]);
  const other = parseBlock({ generation: 3, total: 1, rows: [raw({ id: "z", ts_closed: 30 })] });
  assert.ok(other);
  assert.equal(applyUpdate(view, other), view);
});

test("a page from the endpoint is merged; a page of another session replaces what was held", () => {
  const first = parseBlock({ generation: 1, total: 3, rows: [raw({ id: "c", ts_closed: 30 })] });
  assert.ok(first);
  let view = fromSnapshot(first);
  const older = parseBlock({ generation: 1, total: 3, rows: [raw({ id: "b", ts_closed: 20 }), raw({ id: "a", ts_closed: 10 })] });
  assert.ok(older);
  view = applyPage({ ...view, loadingMore: true }, older);
  assert.deepEqual([view.rows.map((r) => r.id), view.loadingMore, view.error], [["c", "b", "a"], false, null]);
  const restarted = parseBlock({ generation: 2, total: 1, rows: [raw({ id: "n", ts_closed: 99 })] });
  assert.ok(restarted);
  view = applyPage(view, restarted);
  assert.deepEqual([view.rows.map((r) => r.id), view.generation], [["n"], 2]);
  assert.equal(applyPage(emptyHistory(), restarted).generation, 2);
});

test("exact decimal sums: no float drift, any scale, signs", () => {
  assert.equal(addDecimal("0.1", "0.2"), "0.3");
  assert.equal(addDecimal("-3.89153800", "0.89153800"), "-3");
  assert.equal(addDecimal("1.5", "-1.5"), "0");
  assert.equal(addDecimal("-0.00000001", "0"), "-0.00000001");
  assert.equal(addDecimal("123456789012345678.123456789", "0.000000001"), "123456789012345678.12345679");
  assert.equal(addDecimal("-5", "2.25"), "-2.75");
  assert.equal(addDecimal("0", "0"), "0");
});

test("totals: wins, losses, break-even, win rate and the exact net result per currency", () => {
  const rows = [
    row({ id: "1", realized_pnl: { amount: "12.5", currency: "USDT" } }),
    row({ id: "2", realized_pnl: { amount: "-3.1", currency: "USDT" } }),
    row({ id: "3", realized_pnl: { amount: "0.00", currency: "USDT" } }),
    row({ id: "4", realized_pnl: { amount: "-0.2", currency: "USDT" } }),
    row({ id: "5", realized_pnl: null }),
    row({ id: "6", realized_pnl: { amount: "1", currency: "USDC" } }),
  ];
  const t = totals(rows);
  assert.deepEqual([t.count, t.wins, t.losses, t.flat], [6, 2, 2, 2]);
  assert.equal(t.winRate, 2 / 6);
  assert.deepEqual(t.net, { USDT: "9.2", USDC: "1" });
  assert.equal(fmtNet(t.net), "+1 USDC, +9.2 USDT");
  assert.equal(footerText(t), "6 closed · 2 won · 2 lost · 2 break-even · win rate 33.3% · net +1 USDC, +9.2 USDT");
  const empty = totals([]);
  assert.equal(empty.winRate, null);
  assert.equal(footerText(empty), "0 closed · 0 won · 0 lost · win rate — · net —");
  assert.equal(totals([row({ realized_pnl: { amount: "-3.89153800", currency: "USDT" } })]).net.USDT, "-3.891538");
});

test("the number text: grouping, trimmed zeros, signed money, colour, return", () => {
  assert.equal(fmtDecimal("51207.15"), "51,207.15");
  assert.equal(fmtDecimal("12.480"), "12.480");
  assert.equal(fmtDecimal(null), "—");
  assert.equal(trimDecimal("0.84994000"), "0.84994");
  assert.equal(trimDecimal("10.000"), "10");
  assert.equal(trimDecimal("100"), "100");
  assert.equal(fmtMoney({ amount: "-3.89153800", currency: "USDT" }, true), "-3.891538 USDT");
  assert.equal(fmtMoney({ amount: "0.84994000", currency: "USDT" }, true), "+0.84994 USDT");
  assert.equal(fmtMoney({ amount: "0.00000000", currency: "USDT" }, true), "0 USDT");
  assert.equal(fmtMoney({ amount: "0.57153800", currency: "USDT" }), "0.571538 USDT");
  assert.equal(fmtMoney(null), "—");
  assert.deepEqual([resultTone({ amount: "1", currency: "X" }), resultTone({ amount: "-1", currency: "X" }), resultTone({ amount: "0.000", currency: "X" }), resultTone(null)], ["pos", "neg", "", ""]);
  assert.equal(fmtReturn("-0.7514"), "-0.75%");
  assert.equal(fmtReturn("1.2"), "+1.20%");
  assert.equal(fmtReturn(null), "—");
});

test("the strategy / coin filter works like the one of the positions and orders blocks", () => {
  const link = row({ id: "n", strategy_id: "GraphStrategy-003", deployment_id: "dep-1", instrument_id: LINK });
  const btc = row({ id: "b", strategy_id: "GraphStrategy-004", deployment_id: "dep-2", instrument_id: BTC });
  const ghost = row({ id: "g", strategy_id: "GraphStrategy-099", deployment_id: null, instrument_id: BTC });
  const all = [link, btc, ghost];
  assert.equal(filterRows(all, NO_FILTER, labels).length, 3);
  assert.deepEqual(filterRows(all, { strategies: ["dep-1"], coins: [] }, labels).map((r) => r.id), ["n"], "by deployment key");
  assert.deepEqual(filterRows(all, { strategies: ["GraphStrategy-099"], coins: [] }, labels).map((r) => r.id), ["g"], "by strategy id");
  assert.deepEqual(filterRows(all, { strategies: [], coins: [BTC] }, labels).map((r) => r.id), ["b", "g"]);
  assert.deepEqual(filterRows(all, { strategies: ["dep-2"], coins: [LINK] }, labels), [], "both filters apply");
  // a row of a deployment that stopped keeps matching its own deployment even when the id is reused
  const reused = row({ id: "r", strategy_id: "GraphStrategy-003", deployment_id: "dep-0" });
  assert.deepEqual(filterRows([reused], { strategies: ["dep-0"], coins: [] }, labels).map((r) => r.id), ["r"]);
  assert.deepEqual(filterRows([reused], { strategies: ["dep-1"], coins: [] }, labels), []);
});

test("sorting by a column: numbers numerically, text as text, unknown values last", () => {
  const a = row({ id: "a", quantity: "9", avg_px_open: "100", realized_pnl: { amount: "-2", currency: "USDT" }, duration_s: 5, return_pct: "-1" });
  const b = row({ id: "b", quantity: "10", avg_px_open: "20", realized_pnl: { amount: "3", currency: "USDT" }, duration_s: 70, return_pct: "2" });
  assert.ok((SORT.qty(a) as number) < (SORT.qty(b) as number), "9 < 10 (not as text)");
  assert.ok((SORT.entry(a) as number) > (SORT.entry(b) as number));
  assert.ok((SORT.result(a) as number) < (SORT.result(b) as number));
  assert.ok((SORT.duration(a) as number) < (SORT.duration(b) as number));
  assert.equal(SORT.fees(row({ fees: null })), null);
  assert.equal(SORT.result(row({ realized_pnl: null })), null);
  assert.equal(SORT.side(row({ side: "LONG" })), "LONG");
  assert.equal(SORT.closed(a), 1_800_000_152);
});

test("what the footer note says about rows not loaded and rows dropped", () => {
  const base = { ...emptyHistory(), loaded: true, capacity: 1000 };
  // Patch D75: a strategy tab names no count of the whole session's closed positions
  const own = coverageNote({ ...base, rows: [row()], total: 120, dropped: 3, incomplete: true }, 1, true, "strategy") ?? "";
  assert.ok(!/120|3/.test(own), own);
  assert.match(own, /Older closed positions are not loaded yet/);
  assert.equal(coverageNote({ ...base, rows: [row()], total: 1 }, 1, false, "strategy"), null);
  assert.equal(coverageNote({ ...base, rows: [row()], total: 1 }, 1, false), null);
  assert.equal(coverageNote({ ...base, rows: [row()], total: 120 }, 1, false), "1 newest of 120 closed positions are loaded.");
  assert.match(coverageNote({ ...base, rows: [row()], total: 120 }, 0, true) ?? "", /the filter applies to them/);
  assert.match(coverageNote({ ...base, rows: [row()], total: 1, dropped: 3 }, 1, false) ?? "", /3 older closed positions were dropped \(the dashboard keeps the newest 1000\)/);
  assert.match(coverageNote({ ...base, rows: [row()], total: 1, dropped: 1 }, 1, false) ?? "", /1 older closed position was dropped/);
});

// ---- the panels added later, hidden per layout (late-kinds.ts) ----------------------------------------------------

test("hiding a new panel is remembered per layout in this browser", () => {
  const mem = new Map<string, string>();
  const store = { getItem: (k: string) => mem.get(k) ?? null, setItem: (k: string, v: string) => void mem.set(k, v) };
  assert.deepEqual(loadHidden(store), {});
  const one = setHidden({}, "L1", "history", true);
  assert.deepEqual(one, { L1: ["history"] });
  assert.equal(setHidden(one, "L1", "history", true), one, "unchanged: the same object");
  saveHidden(store, one);
  assert.ok(mem.has(HIDDEN_LATE_KEY));
  assert.deepEqual(loadHidden(store), { L1: ["history"] });
  assert.deepEqual(setHidden(one, "L1", "history", false), {}, "shown again: the entry goes");
  mem.set(HIDDEN_LATE_KEY, "not json");
  assert.deepEqual(loadHidden(store), {});
  assert.deepEqual(cleanHidden({ a: ["history", 3, "history", ""], b: "x", c: [] }), { a: ["history"] });
  assert.deepEqual(cleanHidden([1, 2]), {});
  assert.deepEqual(loadHidden(null), {});
});

// ---- review round 1 -----------------------------------------------------------------------------------------------

test("blocked browser storage never throws: no store, and hiding a panel is simply not remembered", async () => {
  const { safeStorage } = await import("./late-kinds.ts");
  const g = globalThis as unknown as { window?: unknown };
  const before = g.window;
  try {
    g.window = {
      get localStorage(): never {
        throw new DOMException("denied", "SecurityError");
      },
    };
    assert.equal(safeStorage(), null);
    assert.deepEqual(loadHidden(safeStorage()), {});
    saveHidden(safeStorage(), { L1: ["history"] }); // does nothing, does not throw
    const store = { getItem: () => null, setItem: () => {} };
    g.window = { localStorage: store };
    assert.equal(safeStorage(), store);
    delete g.window;
    assert.equal(safeStorage(), null, "no window (a server render)");
  } finally {
    g.window = before;
  }
});

test("a truncated journal is said in the note; the newest page after a burst replaces the rows (no gap behind it)", () => {
  const blockOf = (rows: unknown[], over: Record<string, unknown> = {}) => {
    const b = parseBlock({ generation: 1, total: 300, rows, ...over });
    assert.ok(b);
    return b;
  };
  const view = fromSnapshot(blockOf([raw({ id: "a", ts_closed: 10 })], { incomplete: true }));
  assert.equal(view.incomplete, true);
  assert.match(coverageNote(view, 1, false) ?? "", /Some older closes may be missing: the session's journal was truncated/);
  assert.equal(coverageNote({ ...view, incomplete: false, total: 1 }, 1, false), null);
  // rows 10 and 20 held, a burst, the page of the newest rows arrives: only those stay
  const held = applyUpdate(view, blockOf([raw({ id: "b", ts_closed: 20 })]));
  assert.deepEqual(held.rows.map((r) => r.id), ["b", "a"]);
  const page = blockOf([raw({ id: "z", ts_closed: 900 }), raw({ id: "y", ts_closed: 800 })]);
  assert.deepEqual(applyPage(held, page, true).rows.map((r) => r.id), ["z", "y"]);
  assert.deepEqual(applyPage(held, page).rows.map((r) => r.id), ["z", "y", "b", "a"], "Show more still merges");
});

test("the newest page after a burst keeps the socket's rows that are newer than the page's oldest row", () => {
  const blockOf = (rows: unknown[], generation = 1) => {
    const b = parseBlock({ generation, total: 300, rows });
    assert.ok(b);
    return b;
  };
  const held = fromSnapshot(blockOf([raw({ id: "live", ts_closed: 905 }), raw({ id: "old", ts_closed: 10 })]));
  const page = blockOf([raw({ id: "z", ts_closed: 900 }), raw({ id: "y", ts_closed: 800 })]);
  assert.deepEqual(applyPage(held, page, true).rows.map((r) => r.id), ["live", "z", "y"]);
  assert.deepEqual(applyPage(held, blockOf(page.rows.map((r) => ({ ...raw(), id: r.id, ts_closed: r.ts_closed })), 2), true).rows.map((r) => r.id), ["z", "y"], "another session: nothing is kept");
});

// ------------------------------------------------------------------------------------------------ Patch D51

const blockWith = (rows: unknown[], total: number, generation = 1) => {
  const b = parseBlock({ generation, total, rows });
  assert.ok(b);
  return b;
};

test("D51: a row carries its version when the dashboard sends one, and parses without it", () => {
  assert.equal(row({ rev: 1_800_000_000_000_001 }).rev, 1_800_000_000_000_001);
  assert.equal("rev" in row(), false, "an older dashboard sends none: the field is absent");
  assert.equal("rev" in row({ rev: "7" }), false);
  assert.equal("rev" in row({ rev: -1 }), false);
  assert.equal("rev" in row({ rev: null }), false);
});

test("D51: a page built after a socket update replaces the older copy the socket delivered first", () => {
  const stale = raw({ id: "a", ts_closed: 905, exit_reason: null, rev: 100 });
  const held = fromSnapshot(blockWith([stale, raw({ id: "old", ts_closed: 10, rev: 1 })], 300));
  const page = blockWith([raw({ id: "a", ts_closed: 905, exit_reason: "stop loss", rev: 200 }), raw({ id: "z", ts_closed: 900, rev: 150 })], 300);
  const merged = applyPage(held, page, true);
  assert.equal(merged.rows.find((r) => r.id === "a")?.exit_reason, "stop loss", "the page's copy is the later version");
  assert.deepEqual(merged.rows.map((r) => r.id), ["a", "z"]);
});

test("D51: a socket copy that is a later version than the page's stays", () => {
  const held = fromSnapshot(blockWith([raw({ id: "a", ts_closed: 905, exit_reason: "take profit", rev: 300 })], 300));
  const page = blockWith([raw({ id: "a", ts_closed: 905, exit_reason: null, rev: 200 }), raw({ id: "z", ts_closed: 900, rev: 150 })], 300);
  assert.equal(applyPage(held, page, true).rows.find((r) => r.id === "a")?.exit_reason, "take profit");
  // "Show more" pages and socket updates merge the same way
  const more = applyPage(held, page);
  assert.equal(more.rows.find((r) => r.id === "a")?.exit_reason, "take profit");
  assert.equal(mergeRows(held.rows, page.rows).find((r) => r.id === "a")?.exit_reason, "take profit");
});

test("D51: rows without a version keep the old rule (the incoming copy wins; the socket's copy wins after a burst)", () => {
  const held = fromSnapshot(blockWith([raw({ id: "a", ts_closed: 905, exit_reason: "socket" })], 300));
  const page = blockWith([raw({ id: "a", ts_closed: 905, exit_reason: "page" }), raw({ id: "z", ts_closed: 900 })], 300);
  assert.equal(applyPage(held, page, true).rows.find((r) => r.id === "a")?.exit_reason, "socket", "as before: a held row overrides the page's copy");
  assert.equal(applyPage(held, page).rows.find((r) => r.id === "a")?.exit_reason, "page");
  // one side without a version never decides
  const mixed = mergeRows([row({ id: "a", exit_reason: "held", rev: 500 })], [row({ id: "a", exit_reason: "incoming" })]);
  assert.equal(mixed[0].exit_reason, "incoming");
});

test("D51: after the merge the count is right at once, so rows never outnumber the total and Show more is not hidden", () => {
  // the socket delivered three rows after the page was built: the page says 5, the view already knew 8
  const held = fromSnapshot(blockWith([raw({ id: "n3", ts_closed: 930, rev: 3 }), raw({ id: "n2", ts_closed: 920, rev: 2 }), raw({ id: "n1", ts_closed: 910, rev: 1 })], 8));
  const page = blockWith([raw({ id: "z", ts_closed: 900 }), raw({ id: "y", ts_closed: 800 })], 5);
  const burst = applyPage(held, page, true);
  assert.deepEqual(burst.rows.map((r) => r.id), ["n3", "n2", "n1", "z", "y"]);
  assert.equal(burst.total, 8);
  assert.ok(burst.rows.length < burst.total, "three older rows are still to load: Show more stays");
  assert.match(coverageNote(burst, 5, false) ?? "", /5 newest of 8 closed positions are loaded/);
  // an old view without a count (the first page of a dashboard that sent no snapshot block) trusts the page,
  // and the rows held always count
  assert.equal(applyPage(emptyHistory(), page).total, 5);
  const crowded = applyPage(fromSnapshot(blockWith([raw({ id: "a", ts_closed: 50 }), raw({ id: "b", ts_closed: 60 })], 2)), blockWith([raw({ id: "c", ts_closed: 70 })], 1));
  assert.equal(crowded.total, 3, "never fewer than the rows held");
  // Show more: the page was built before a row arrived on the socket
  const shown = applyPage(held, blockWith([raw({ id: "o", ts_closed: 5 })], 6));
  assert.equal(shown.total, 8);
  // another session: the count of the old one is not used
  assert.equal(applyPage(held, blockWith([raw({ id: "q", ts_closed: 1 })], 1, 2), true).total, 1);
});

test("D51: the count of another generation is not used on the Show more path either", () => {
  const empty = fromSnapshot(blockWith([], 8));
  assert.equal(empty.generation, 1);
  assert.equal(applyPage(empty, blockWith([raw({ id: "q", ts_closed: 1 })], 2, 2)).total, 2, "generation 2: the old 8 is not used");
  assert.equal(applyPage(empty, blockWith([raw({ id: "q", ts_closed: 1 })], 2, 1)).total, 8, "the same generation: the larger count");
});

test("D51: two copies with the same version are the same row: the incoming one is taken", () => {
  const merged = mergeRows([row({ id: "a", exit_reason: "held", rev: 5 })], [row({ id: "a", exit_reason: "incoming", rev: 5 })]);
  assert.equal(merged[0].exit_reason, "incoming");
});
