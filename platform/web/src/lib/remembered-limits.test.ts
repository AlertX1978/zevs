// Patch D63: which limit fields the remembered limits of the last mainnet deployment may fill.

import assert from "node:assert/strict";
import { test } from "node:test";
import { askableCoins, capField, fillableFields, rememberedKey, rememberedNote, rememberedPath, type RememberedLimits } from "./remembered-limits.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";

const FOUND: RememberedLimits = {
  found: true,
  deployment_id: "d1",
  created_at: "2026-11-02T10:00:00Z",
  strategy_version: 3,
  environment: "mainnet",
  risk: { max_order_notional: 100, max_position_qty: 0.02, max_order_submit_rate: "10/00:00:01" },
  sizing_leverage: 3,
  caps: { [BTC]: 0.02, [ETH]: 0.5 },
};

test("nothing remembered fills nothing", () => {
  assert.deepEqual(fillableFields({ found: false }, [BTC], new Set()), { patch: { caps: {} }, filled: [] });
  assert.deepEqual(fillableFields(null, [BTC], new Set()).filled, []);
  assert.deepEqual(fillableFields(FOUND, [], new Set()).filled, []);
});

test("one coin fills the notional, the single position field and the leverage", () => {
  const r = fillableFields(FOUND, [BTC], new Set());
  assert.deepEqual(r.patch, { maxNotional: "100", maxQty: "0.02", leverage: "3", caps: {} });
  assert.deepEqual(r.filled, ["maxNotional", "leverage", "maxQty"]);
});

test("several coins fill each coin's own cap and nothing else (N9: no other coin's figure)", () => {
  const r = fillableFields(FOUND, [BTC, ETH], new Set());
  assert.deepEqual(r.patch.caps, { [BTC]: "0.02", [ETH]: "0.5" });
  assert.equal(r.patch.maxQty, undefined, "the single field is not used with several coins");
  const noCaps = fillableFields({ ...FOUND, caps: {} }, [BTC, ETH], new Set());
  assert.deepEqual(noCaps.patch.caps, {}, "the head deployment's own figure may be another coin's units: no cap, no fill");
});

test("a field the owner typed is never filled", () => {
  const typed = new Set(["maxNotional", "leverage", capField(ETH)]);
  const one = fillableFields(FOUND, [BTC], typed);
  assert.equal(one.patch.maxNotional, undefined);
  assert.equal(one.patch.leverage, undefined);
  assert.equal(one.patch.maxQty, "0.02");
  const many = fillableFields(FOUND, [BTC, ETH], typed);
  assert.deepEqual(many.patch.caps, { [BTC]: "0.02" });
  assert.deepEqual(many.filled, [capField(BTC)]);
});

test("a value the API does not have leaves the field alone; leverage only when the form has the field", () => {
  const partial: RememberedLimits = { found: true, risk: { max_order_notional: null, max_position_qty: 0.02 }, caps: { [BTC]: 0.02 } };
  const r = fillableFields(partial, [BTC], new Set());
  assert.deepEqual(r.filled, ["maxQty"]);
  assert.deepEqual(fillableFields({ ...partial, caps: {} }, [BTC], new Set()).filled, [], "no cap of this coin: nothing is filled");
  assert.equal(fillableFields(FOUND, [BTC], new Set(), false).patch.leverage, undefined);
});

test("the request path carries the strategy and every coin; the key and the note", () => {
  assert.equal(rememberedPath("s 1", [BTC, ETH]), `/deployments/remembered-limits?strategy_id=s+1&instrument_id=${BTC}&instrument_id=${ETH}`);
  assert.equal(rememberedKey("s1", [BTC, ETH]), `s1|${BTC},${ETH}`);
  assert.equal(
    rememberedNote(FOUND, [BTC]),
    "Filled in from your last mainnet deployment of this strategy on BTCUSDT (2026-11-02). Change them if you want.",
  );
});

test("a half-typed instrument is not asked about", () => {
  assert.equal(askableCoins([BTC]), true);
  assert.equal(askableCoins(["BTCUS"]), false);
  assert.equal(askableCoins([]), false);
  assert.equal(askableCoins([BTC, "ETH"]), false);
});
