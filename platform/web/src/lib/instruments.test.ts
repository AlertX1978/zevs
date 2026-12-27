import assert from "node:assert/strict";
import { test } from "node:test";
import { DEFAULT_FILTERS, customCandidate, fmtTurnover, idOf, instrumentsQuery, sameSet, symbolOf, toggleSelection } from "./instruments.ts";

test("instrumentsQuery: only the set filters, trading by default, favourites flag", () => {
  assert.equal(instrumentsQuery(DEFAULT_FILTERS), "status=Trading&limit=100");
  const q = instrumentsQuery({ q: " eth ", product: "LINEAR", quote: "USDT", status: "", minTurnover: 1_000_000, favoritesOnly: true }, 50);
  const p = new URLSearchParams(q);
  assert.deepEqual(Object.fromEntries(p), { q: "eth", product: "LINEAR", quote: "USDT", min_turnover: "1000000", favorites: "true", limit: "50" });
  assert.equal(p.has("status"), false);
});

test("fmtTurnover", () => {
  assert.equal(fmtTurnover(null), "—");
  assert.equal(fmtTurnover(0), "—");
  assert.equal(fmtTurnover(950), "950");
  assert.equal(fmtTurnover(12_345), "12.3 K");
  assert.equal(fmtTurnover(3_400_000), "3.4 M");
  assert.equal(fmtTurnover(512_000_000), "512 M");
  assert.equal(fmtTurnover(2_100_000_000), "2.1 B");
});

test("toggleSelection: multi toggles and respects the cap, single replaces", () => {
  assert.deepEqual(toggleSelection(["A"], "B", "multi"), ["A", "B"]);
  assert.deepEqual(toggleSelection(["A", "B"], "A", "multi"), ["B"]);
  assert.deepEqual(toggleSelection(["A", "B"], "C", "multi", 2), ["A", "B"]); // full: unchanged
  assert.deepEqual(toggleSelection(["A", "B"], "A", "multi", 2), ["B"]); // removing is always allowed
  assert.deepEqual(toggleSelection(["A"], "B", "single"), ["B"]);
});

test("symbol / id helpers and set comparison", () => {
  assert.equal(symbolOf("BTCUSDT-LINEAR.BYBIT"), "BTCUSDT");
  assert.equal(idOf("SOLUSDT", "SPOT"), "SOLUSDT-SPOT.BYBIT");
  assert.equal(sameSet(["A", "B"], ["B", "A"]), true);
  assert.equal(sameSet(["A"], ["A", "B"]), false);
});

test("customCandidate: a full id, or a bare symbol only when the product is locked", () => {
  assert.equal(customCandidate("btcusdt-linear.bybit", null), "BTCUSDT-LINEAR.BYBIT");
  assert.equal(customCandidate("SOLUSDT", null), null);
  assert.equal(customCandidate("sol", "LINEAR"), "SOL-LINEAR.BYBIT");
  assert.equal(customCandidate("not valid!", "LINEAR"), null);
});
