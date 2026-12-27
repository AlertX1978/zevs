import assert from "node:assert/strict";
import { test } from "node:test";
import { describeEffectiveSize, describeMargin, parseLeverage } from "./leverage.ts";
import type { SizingSummary } from "./types.ts";

test("parseLeverage: default 1, bounds 1..100, rejects junk", () => {
  assert.deepEqual(parseLeverage(""), { value: 1, error: null });
  assert.deepEqual(parseLeverage(" 2.5 "), { value: 2.5, error: null });
  assert.deepEqual(parseLeverage("100"), { value: 100, error: null });
  for (const bad of ["0", "0.5", "-3", "100.1", "abc", "NaN", "Infinity", "0x10", "1e2"]) {
    const r = parseLeverage(bad);
    assert.equal(r.value, null, bad);
    assert.match(r.error ?? "", /between 1 and 100|must be a number/);
  }
});

const summary = (over: Partial<SizingSummary["sizes"][number]> = {}, leverage = 10): SizingSummary => ({
  leverage,
  price: 60000,
  balance: null,
  margin_rate: 0.1,
  paper: false,
  max_order_notional: 500,
  max_position_qty: 0.02,
  sizes: [{ mode: "percent_equity", value: 1, effective_percent: leverage, margin_percent: 0.1, quantity: null, notional: null, margin: null, capped_by: null, ...over }],
});

test("describeEffectiveSize: percent x leverage, fixed quantity unchanged", () => {
  assert.deepEqual(describeEffectiveSize(summary()), ["1% of equity × 10 = 10% of equity per entry"]);
  const fixed = summary({ mode: "fixed_qty", value: 0.01, effective_percent: null });
  assert.match(describeEffectiveSize(fixed)[0], /fixed 0\.01 .*does not change/);
});

test("describeMargin: share of equity without a balance, amounts with one", () => {
  assert.match(describeMargin(summary(), 0), /initial margin ≈ 0\.1% of equity if Bybit's leverage for the symbol is 10× .*a lower Bybit leverage locks more/);
  assert.equal(describeMargin({ ...summary(), paper: true }, 0), "initial margin ≈ 0.1% of equity (catalog margin rate 0.1)");
  const amounts = { ...summary({ quantity: 0.0166, notional: 1000, margin: 10, capped_by: "max_order_notional" }), paper: true };
  assert.equal(describeMargin(amounts, 0), "≈ 1000 USDT notional, ≈ 10 USDT initial margin (capped by max order notional)");
  const live = summary({ notional: 600, margin: 6 });
  assert.match(describeMargin(live, 0), /≈ 6 USDT initial margin if Bybit's leverage for the symbol is 10×; a lower Bybit leverage locks more/);
  assert.equal(describeMargin(summary(), 5), "");
});
