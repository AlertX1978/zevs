// Patch D65: the helpers of the deployment comparison page and of the stored slippage on the Backtest page.

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  assumedText,
  canCompare,
  compareHref,
  exitKindText,
  fmtBp,
  fmtGap,
  isBusy,
  leftOutText,
  measuredNote,
  slippageHint,
  textsOf,
  type ComparisonView,
  type StoredSlippage,
} from "./comparison.ts";

const stored: StoredSlippage = { candle_close: 2.5, stop: 8, target: 0.5, matched: 12, measured_at: "2026-10-01T10:00:00Z" };

test("only a deployment that places orders can be compared", () => {
  assert.equal(canCompare({ places_orders: true, dry_run: false, flatten_only: false }), true);
  assert.equal(canCompare({ places_orders: true, dry_run: true, flatten_only: false }), false);
  assert.equal(canCompare({ places_orders: false, dry_run: false, flatten_only: false }), false);
  assert.equal(canCompare({ places_orders: true, dry_run: false, flatten_only: true }), false);
  assert.equal(canCompare({ places_orders: true, dry_run: false }), true);
});

test("the page address carries the deployment and, when asked, the coin", () => {
  assert.equal(compareHref("abc"), "/compare?deployment=abc");
  assert.equal(compareHref("abc", "ETHUSDT-LINEAR.BYBIT"), "/compare?deployment=abc&coin=ETHUSDT-LINEAR.BYBIT");
});

test("preparing and running are the busy states", () => {
  assert.deepEqual((["none", "preparing", "running", "failed", "ready"] as const).map(isBusy), [false, true, true, false, false]);
  assert.equal(isBusy(undefined), false);
});

test("basis points and gaps are read at a glance", () => {
  assert.equal(fmtBp(1.234), "+1.2 bp");
  assert.equal(fmtBp(-0.04), "-0.0 bp");
  assert.equal(fmtBp(0), "0.0 bp");
  assert.equal(fmtBp(null), "—");
  assert.equal(fmtGap(3), "+3 s");
  assert.equal(fmtGap(-30), "-30 s");
  assert.equal(fmtGap(300), "+5.0 min");
  assert.equal(fmtGap(undefined), "—");
});

test("exit kinds have plain names", () => {
  assert.equal(exitKindText("stop_loss"), "stop loss");
  assert.equal(exitKindText("unknown"), "not known");
  assert.equal(exitKindText("something_new"), "something_new");
});

test("the note shows only while the fields still hold the stored numbers", () => {
  assert.equal(measuredNote(stored, textsOf(stored)), "Measured from 12 live trades on 2026-10-01");
  assert.equal(measuredNote(stored, { ...textsOf(stored), stop: "9" }), null);
  assert.equal(measuredNote(null, { candle_close: "1", stop: "5", target: "0" }), null);
  assert.equal(measuredNote({ ...stored, matched: 1 }, textsOf(stored)), "Measured from 1 live trade on 2026-10-01");
});

function view(over: Partial<NonNullable<ComparisonView["report"]>["slippage"]> = {}, live = true): ComparisonView {
  return {
    state: "ready",
    message: "",
    eligible: true,
    problem: null,
    instrument_id: "BTCUSDT-LINEAR.BYBIT",
    instruments: ["BTCUSDT-LINEAR.BYBIT"],
    deployment: { id: "d", label: "x", strategy_name: "x", strategy_version: 1, node: "demo", state: "stopped", created_at: 0, stopped_at: 1 },
    stored_slippage: null,
    default_slippage: { candle_close: 1, stop: 5, target: 0 },
    min_fills: 5,
    report: {
      slippage: { kinds: {} as never, min_fills: 5, ready: [], can_save: false, stored: null, would_store: null, ...over },
      live: { available: live, message: null, known_from: null, sessions: [] },
    } as never,
  };
}

test("the sentence under the slippage table says why the button is off or what it stores", () => {
  assert.match(slippageHint(view({}, false)), /cannot be read now/);
  assert.match(slippageHint(view()), /at least 5 matched fills/);
  const w = { candle_close: 2, stop: 7.5, target: 0, counts: { candle_close: 6, stop: 6, target: 0 }, measured_kinds: ["candle_close", "stop"] as ("candle_close" | "stop" | "target")[] };
  const text = slippageHint(view({ can_save: true, ready: w.measured_kinds, would_store: w }));
  assert.match(text, /entries 2 bp, stop exits 7.5 bp, target exits 0 bp/);
  assert.match(text, /target exits\) keep their current number/);
});

test("exits that are left out of the slippage are named", () => {
  assert.equal(leftOutText(undefined), "");
  assert.equal(leftOutText({ count: 5, mean: 1, median: 1, min: 1, max: 1, left_out: { trailing: 0, mixed: 0, no_level: 0 } }), "");
  assert.equal(
    leftOutText({ count: 0, mean: null, median: null, min: null, max: null, left_out: { trailing: 3, mixed: 1, no_level: 2 } }),
    "3 trailing stops, 1 exit closed in orders of different kinds, 2 exits without a known level not measured",
  );
});

test("exits whose live kind was taken from the backtest are counted in words", () => {
  assert.equal(assumedText(undefined), "");
  assert.equal(assumedText({ count: 5, mean: 1, median: 1, min: 1, max: 1 }), "");
  assert.equal(assumedText({ count: 5, mean: 1, median: 1, min: 1, max: 1, assumed: 0 }), "");
  assert.equal(assumedText({ count: 5, mean: 1, median: 1, min: 1, max: 1, assumed: 7 }), "7 assumed");
  assert.equal(
    leftOutText({ count: 0, mean: null, median: null, min: null, max: null, left_out: { trailing: 0, mixed: 0, no_level: 0, no_live_reason: 2 } }),
    "2 exits with no recorded live reason and more than 60 seconds from the backtest exit not measured",
  );
  assert.equal(
    leftOutText({ count: 0, mean: null, median: null, min: null, max: null, left_out: { no_live_reason: 1 } }),
    "1 exit with no recorded live reason and more than 60 seconds from the backtest exit not measured",
  );
});

test("exits whose price was too far from the backtest's to take its kind are named", () => {
  assert.equal(
    leftOutText({ count: 0, mean: null, median: null, min: null, max: null, left_out: { trailing: 0, mixed: 0, no_level: 0, no_live_reason: 0, assumed_too_far: 1 } }),
    "1 exit with no recorded live reason and a price more than 25 basis points from the backtest's price not measured",
  );
  assert.equal(
    leftOutText({ count: 0, mean: null, median: null, min: null, max: null, left_out: { no_live_reason: 1, assumed_too_far: 3 } }),
    "1 exit with no recorded live reason and more than 60 seconds from the backtest exit, 3 exits with no recorded live reason and a price more than 25 basis points from the backtest's price not measured",
  );
  assert.equal(leftOutText({ count: 5, mean: 1, median: 1, min: 1, max: 1, left_out: { assumed_too_far: 0 } }), "");
});
