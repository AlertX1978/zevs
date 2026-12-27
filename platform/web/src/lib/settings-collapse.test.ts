// Unit tests of the stored state of the collapsible Settings cards (Patch D42). Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MAX_STORED_LENGTH,
  SETTINGS_CARD_NAMES,
  cardNameFromHash,
  isCardOpen,
  parseOpenState,
  serializeOpenState,
  settingsCardId,
  withAllOpen,
  withCardOpen,
} from "./settings-collapse.ts";

test("nothing stored: every card is open", () => {
  for (const raw of [null, undefined, "", "{}"]) {
    const s = parseOpenState(raw);
    for (const n of SETTINGS_CARD_NAMES) assert.equal(isCardOpen(s, n), true, `${raw} ${n}`);
  }
});

test("malformed, non-object and oversized input gives the default", () => {
  for (const raw of ["{", "not json", "null", "5", "true", '"mode"', "[true,false]", "[]"]) assert.deepEqual(parseOpenState(raw), {}, raw);
  const big = JSON.stringify({ mode: false, pad: "x".repeat(MAX_STORED_LENGTH) });
  assert.ok(big.length > MAX_STORED_LENGTH);
  assert.deepEqual(parseOpenState(big), {});
});

test("unknown ids and non-boolean values are dropped", () => {
  const s = parseOpenState(JSON.stringify({ mode: false, keys: "no", paper: 0, engine: true, bogus: false, __proto__: { x: 1 } }));
  assert.deepEqual(s, { mode: false, engine: true });
  assert.equal(isCardOpen(s, "keys"), true);
  assert.equal(isCardOpen(s, "paper"), true);
  assert.equal(isCardOpen(s, "bogus"), true);
  assert.equal(isCardOpen(s, "mode"), false);
});

test("withCardOpen changes one card and ignores unknown names", () => {
  const s0 = parseOpenState(null);
  const s1 = withCardOpen(s0, "storage", false);
  assert.equal(isCardOpen(s1, "storage"), false);
  assert.equal(isCardOpen(s1, "mode"), true);
  assert.equal(isCardOpen(s0, "storage"), true, "the old state is not mutated");
  assert.equal(withCardOpen(s1, "nope", false), s1);
  assert.equal(isCardOpen(withCardOpen(s1, "storage", true), "storage"), true);
});

test("withAllOpen opens or closes every card", () => {
  const closed = withAllOpen(false);
  const open = withAllOpen(true);
  for (const n of SETTINGS_CARD_NAMES) {
    assert.equal(isCardOpen(closed, n), false);
    assert.equal(isCardOpen(open, n), true);
  }
});

test("round trip keeps the state and stays small", () => {
  const s = withCardOpen(withCardOpen(parseOpenState(null), "gate", false), "engine", true);
  const text = serializeOpenState(s);
  assert.deepEqual(parseOpenState(text), s);
  assert.ok(text.length < 300);
  const all = serializeOpenState(withAllOpen(false));
  assert.ok(all.length < MAX_STORED_LENGTH);
  assert.deepEqual(parseOpenState(all), withAllOpen(false));
});

test("serialising drops unknown names and non-booleans", () => {
  const text = serializeOpenState({ mode: false, bogus: true, keys: "x" as unknown as boolean });
  assert.deepEqual(JSON.parse(text), { mode: false });
});

test("a hash names a card only when it is exactly settings-<name>", () => {
  assert.equal(cardNameFromHash("#settings-storage"), "storage");
  assert.equal(cardNameFromHash("settings-market"), "market");
  for (const h of ["", "#", "#storage", "#settings-", "#settings-bogus", "#settings-storage2", "#Settings-storage", null, undefined]) assert.equal(cardNameFromHash(h), null, String(h));
  for (const n of SETTINGS_CARD_NAMES) assert.equal(cardNameFromHash(`#${settingsCardId(n)}`), n);
});
