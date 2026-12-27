import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { SIDES, alignToGrid, computeBySide, drawdownPct, fmtDrawdown, fmtProfitFactor, fmtRatio, fmtWinRate, kpiTable, resolveBySide } from "./sidekpis.ts";
import type { BySide, Summary, Trade } from "./types.ts";

const T0 = 1_000_000;
const START = 1000;
const END = T0 + 10_000;

let n = 0;
const trade = (side: "LONG" | "SHORT", pnl: number, closeOffset: number, duration = 60): Trade => ({
  id: String(++n),
  side,
  qty: 1,
  entry_time: new Date((T0 + closeOffset - duration) * 1000).toISOString(),
  entry_price: 100,
  exit_time: new Date((T0 + closeOffset) * 1000).toISOString(),
  exit_price: 101,
  pnl,
  return_pct: 0,
  fees: 0,
  duration_s: duration,
});

// the same trades as test_mixed in platform/worker/tests/test_side_kpis.py
const MIXED = [trade("LONG", 100, 10, 30), trade("SHORT", -40, 20, 90), trade("LONG", -20, 30, 60), trade("SHORT", 60, 40, 30), trade("LONG", 50, 50, 120)];

test("computeBySide: mixed trades split by entry side", () => {
  const { stats } = computeBySide(MIXED, START, T0, END);
  assert.deepEqual([stats.all.trades, stats.long.trades, stats.short.trades], [5, 3, 2]);
  assert.equal(stats.long.win_rate, 2 / 3);
  assert.equal(stats.long.profit_factor, 150 / 20);
  assert.equal(stats.long.avg_win, 75);
  assert.equal(stats.long.avg_loss, -20);
  assert.equal(stats.long.avg_win_loss_ratio, 75 / 20);
  assert.equal(stats.long.net_pnl, 130);
  assert.equal(stats.long.largest_win, 100);
  assert.equal(stats.long.largest_loss, -20);
  assert.equal(stats.long.avg_duration_s, 70);
  assert.equal(stats.short.profit_factor, 60 / 40);
  assert.equal(stats.all.net_pnl, stats.long.net_pnl + stats.short.net_pnl);
  assert.equal(stats.all.profit_factor, 210 / 60);
});

test("computeBySide: realised curves step at each close and cover the whole period", () => {
  const { curves } = computeBySide(MIXED.slice(0, 3), START, T0, END);
  assert.deepEqual(curves.long, [
    { t: T0, v: 1000 },
    { t: T0 + 10, v: 1100 },
    { t: T0 + 30, v: 1080 },
    { t: END, v: 1080 },
  ]);
  assert.deepEqual(curves.short, [
    { t: T0, v: 1000 },
    { t: T0 + 20, v: 960 },
    { t: END, v: 960 },
  ]);
  assert.deepEqual(
    curves.all.map((p) => p.v),
    [1000, 1100, 1060, 1040, 1040],
  );
});

test("computeBySide: curve times strictly increase when trades close in the same second", () => {
  const { curves, stats } = computeBySide([trade("LONG", 10, 5), trade("SHORT", 5, 5), trade("LONG", 1, 5)], START, T0, END);
  const times = curves.all.map((p) => p.t);
  assert.deepEqual(times, [...new Set(times)].sort((a, b) => a - b));
  assert.deepEqual(curves.all[1], { t: T0 + 5, v: 1016 });
  assert.equal(stats.all.max_equity, 1016);
});

test("computeBySide: drawdown, max and final equity on a known curve", () => {
  const trades = [200, -300, 100, 300, -130].map((p, i) => trade("LONG", p, 10 * (i + 1)));
  const s = computeBySide(trades, START, T0, END).stats.long;
  assert.equal(s.max_drawdown, 300);
  assert.equal(s.max_drawdown_pct, 25);
  assert.equal(s.max_equity, 1300);
  assert.equal(s.final_equity, 1170);
  // the start is a peak too
  const t = computeBySide([trade("SHORT", -100, 1), trade("SHORT", 20, 2)], START, T0, END).stats.short;
  assert.equal(t.max_drawdown, 100);
  assert.equal(t.max_drawdown_pct, 10);
  assert.equal(t.max_equity, START);
  assert.equal(t.final_equity, 920);
});

test("computeBySide: no trades and no losses", () => {
  const empty = computeBySide([], START, T0, END);
  for (const side of SIDES) {
    assert.equal(empty.stats[side].trades, 0);
    assert.equal(empty.stats[side].final_equity, START);
    assert.equal(fmtProfitFactor(empty.stats[side]), "—");
    assert.equal(fmtWinRate(empty.stats[side]), "—");
  }
  const wins = computeBySide([trade("LONG", 10, 1), trade("LONG", 5, 2)], START, T0, END).stats.long;
  assert.equal(wins.profit_factor, null);
  assert.equal(wins.profit_factor_infinite, true);
  assert.equal(fmtProfitFactor(wins), "∞");
  assert.equal(wins.avg_win_loss_ratio, null);
  const losses = computeBySide([trade("SHORT", -10, 1)], START, T0, END).stats.short;
  assert.equal(losses.profit_factor, 0);
  assert.equal(fmtProfitFactor(losses), "0.00");
});

test("computeBySide: a break-even trade is neither a win nor a loss; fees are already in the pnl", () => {
  const s = computeBySide([trade("LONG", 0, 1), trade("LONG", 1.0 - 1.2, 2)], START, T0, END).stats.long;
  assert.deepEqual([s.trades, s.winning_trades, s.losing_trades], [2, 0, 1]);
  assert.ok(Math.abs(s.net_pnl - -0.2) < 1e-12);
});

test("computeBySide: a reversal gives one trade per side", () => {
  const s = computeBySide([trade("LONG", 30, 100), trade("SHORT", -10, 200), trade("LONG", 5, 300)], START, T0, END).stats;
  assert.deepEqual([s.long.trades, s.short.trades, s.all.trades], [2, 1, 3]);
});

const summary = (trades: number): Summary =>
  ({ starting_balance: START, trades, period_start: new Date(T0 * 1000).toISOString(), period_end: new Date(END * 1000).toISOString() }) as Summary;

test("resolveBySide: stored, computed from the trades, or unavailable", () => {
  const stored = computeBySide(MIXED, START, T0, END);
  assert.equal(resolveBySide({ by_side: stored, trades: [], summary: summary(5) }).source, "stored");
  const computed = resolveBySide({ trades: MIXED, summary: summary(5) });
  assert.equal(computed.source, "computed");
  assert.deepEqual(computed.by?.stats, stored.stats);
  // the API keeps at most 5000 trades: a cut list must not be presented as exact
  const cut = resolveBySide({ trades: MIXED.slice(0, 3), summary: summary(5) });
  assert.deepEqual(cut, { by: null, source: "unavailable" });
  // an old result without trades at all still renders (zero trades => all zero)
  assert.equal(resolveBySide({ trades: [], summary: summary(0) }).by?.stats.all.trades, 0);
});

test("formatting: win rate, ratio, drawdown, table rows", () => {
  const { stats } = computeBySide(MIXED, START, T0, END);
  assert.equal(fmtWinRate(stats.long), "66.7%");
  assert.equal(fmtProfitFactor(stats.long), "7.50");
  assert.equal(fmtRatio(stats.long.avg_win_loss_ratio), "3.75");
  assert.equal(fmtRatio(null), "—");
  assert.match(fmtDrawdown(stats.short), /^40\.00 \(\d+\.\d{2}%\)$/);
  const by: BySide = computeBySide(MIXED, START, T0, END);
  const rows = kpiTable(by);
  const find = (k: string) => rows.find((r) => r.key === k)?.cells;
  assert.deepEqual(find("trades"), ["5", "3", "2"]);
  assert.deepEqual(find("win_rate"), ["60.0%", "66.7%", "50.0%"]);
  assert.deepEqual(find("final_equity"), ["1,150.00", "1,130.00", "1,020.00"]);
  assert.equal(find("largest_loss")?.[0], "-40.00");
});

test("drawdownPct: percent below the running maximum", () => {
  const dd = drawdownPct([
    { t: 1, v: 100 },
    { t: 2, v: 120 },
    { t: 3, v: 90 },
    { t: 4, v: 130 },
  ]);
  assert.deepEqual(
    dd.map((p) => p.v),
    [0, 0, -25, 0],
  );
  assert.deepEqual(drawdownPct([{ t: 1, v: -5 }]), [{ t: 1, v: 0 }]);
});

test("alignToGrid: samples a step curve onto the grid times", () => {
  const curve = [
    { t: 10, v: 1000 },
    { t: 25, v: 1100 },
    { t: 40, v: 1060 },
    { t: 100, v: 1060 },
  ];
  const grid = [12, 20, 30, 41, 60, 100];
  const out = alignToGrid(curve, grid);
  assert.deepEqual(
    out.map((p) => p.t),
    grid,
  );
  assert.deepEqual(
    out.map((p) => p.v),
    [1000, 1000, 1100, 1060, 1060, 1060],
  );
  // a grid point before the curve starts takes the starting value; a close before the first grid point lands on it
  assert.deepEqual(alignToGrid(curve, [5, 26]).map((p) => p.v), [1000, 1100]);
  assert.deepEqual(alignToGrid([{ t: 1, v: 1000 }, { t: 3, v: 900 }], [50]), [{ t: 50, v: 900 }]);
  // the final value lands on the last grid point
  assert.equal(alignToGrid(curve, [1000]).at(-1)?.v, 1060);
  assert.deepEqual(alignToGrid([], [1, 2]), []);
});

// Real engine output (ema_cross: both sides; trail_partial: chunked exits) written by the worker test
// platform/worker/tests/test_side_kpis.py (UPDATE_SIDE_FIXTURE=1); the browser derivation must agree with it.
type Fixture = Record<string, { trades: Trade[]; summary: Summary; by_side: BySide }>;
const fixture = JSON.parse(readFileSync(new URL("./fixtures/side_kpis_golden.json", import.meta.url), "utf8")) as Fixture;

test("resolveBySide reproduces the worker's by_side on real engine output", () => {
  assert.deepEqual(Object.keys(fixture).sort(), ["ema_cross", "trail_partial"]);
  for (const [name, f] of Object.entries(fixture)) {
    const { by, source } = resolveBySide({ trades: f.trades, summary: f.summary });
    assert.equal(source, "computed", name);
    assert.ok(by, name);
    assert.deepEqual(by.curves, f.by_side.curves, name);
    for (const side of SIDES) {
      const want = f.by_side.stats[side] as unknown as Record<string, unknown>;
      const got = by.stats[side] as unknown as Record<string, unknown>;
      assert.deepEqual(Object.keys(got).sort(), Object.keys(want).sort(), name);
      for (const k of Object.keys(want)) {
        if (typeof want[k] === "number") assert.ok(Math.abs((got[k] as number) - (want[k] as number)) <= 1e-9, `${name} ${side} ${k}: ${got[k]} vs ${want[k]}`);
        else assert.equal(got[k], want[k], `${name} ${side} ${k}`);
      }
    }
  }
});
