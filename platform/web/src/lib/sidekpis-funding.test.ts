// Backtest figures after funding: the words of the tooltip and when compared runs are said to differ.
import assert from "node:assert/strict";
import { test } from "node:test";
import { SIDE_CURVE_HELP, SIDE_FUNDING_HELP, mixedFundingRules } from "./sidekpis.ts";

test("the tooltip mentions funding only in the added sentence", () => {
  assert.doesNotMatch(SIDE_CURVE_HELP, /funding/i);
  assert.match(SIDE_FUNDING_HELP, /includes the funding/);
});

test("compared runs are said to differ only when funding was counted by both rules", () => {
  const newRun = { funding_total: -1, figures_after_funding: true };
  const oldRun = { funding_total: -1 };
  const fast = {};
  assert.equal(mixedFundingRules([newRun, oldRun]), true);
  assert.equal(mixedFundingRules([oldRun, fast, newRun]), true);
  assert.equal(mixedFundingRules([{ ...newRun, funding_total: 0 }, { funding_total: 0 }]), true);
  assert.equal(mixedFundingRules([newRun, newRun]), false);
  assert.equal(mixedFundingRules([oldRun, oldRun]), false);
  assert.equal(mixedFundingRules([newRun, fast]), false);
  assert.equal(mixedFundingRules([oldRun, fast]), false);
});
