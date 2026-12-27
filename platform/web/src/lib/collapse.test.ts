// Unit tests of the collapsible Monitor panels' storage rules (Patch 5.4). Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import { COLLAPSE_PREFIX, collapseKey, collapsedAmong, readCollapsed, writeCollapsed, type KeyValueStore } from "./collapse.ts";

class Memory implements KeyValueStore {
  data = new Map<string, string>();
  getItem(k: string) {
    return this.data.get(k) ?? null;
  }
  setItem(k: string, v: string) {
    this.data.set(k, v);
  }
  removeItem(k: string) {
    this.data.delete(k);
  }
}

const broken: KeyValueStore = {
  getItem() {
    throw new Error("storage disabled");
  },
  setItem() {
    throw new Error("quota");
  },
  removeItem() {
    throw new Error("storage disabled");
  },
};

test("the key is namespaced per panel", () => {
  assert.equal(COLLAPSE_PREFIX, "monitor.collapsed.");
  assert.equal(collapseKey("deployments"), "monitor.collapsed.deployments");
  assert.equal(collapseKey("chart.abc.p1"), "monitor.collapsed.chart.abc.p1");
  assert.equal(collapseKey("a b/c<d>"), "monitor.collapsed.a_b_c_d_", "anything outside the safe alphabet is replaced");
  assert.equal(collapseKey("x".repeat(200)).length, COLLAPSE_PREFIX.length + 80);
});

test("the default is expanded; collapsing is remembered and expanding removes the key", () => {
  const m = new Memory();
  assert.equal(readCollapsed(m, "pnl"), false);
  writeCollapsed(m, "pnl", true);
  assert.equal(m.data.get("monitor.collapsed.pnl"), "1");
  assert.equal(readCollapsed(m, "pnl"), true);
  assert.equal(readCollapsed(m, "orders"), false, "per panel");
  writeCollapsed(m, "pnl", false);
  assert.equal(m.data.size, 0, "nothing accumulates");
  assert.equal(readCollapsed(m, "pnl"), false);
});

test("only the exact stored value counts as collapsed", () => {
  const m = new Memory();
  for (const odd of ["", "0", "true", "yes", "11", " 1"]) {
    m.setItem("monitor.collapsed.pnl", odd);
    assert.equal(readCollapsed(m, "pnl"), false, JSON.stringify(odd));
  }
});

test("a missing or failing storage never throws and means expanded", () => {
  assert.equal(readCollapsed(null, "pnl"), false);
  assert.equal(readCollapsed(broken, "pnl"), false);
  assert.doesNotThrow(() => writeCollapsed(broken, "pnl", true));
  assert.doesNotThrow(() => writeCollapsed(broken, "pnl", false));
  assert.doesNotThrow(() => writeCollapsed(null, "pnl", true));
  assert.equal(readCollapsed(new Memory(), ""), false);
});

test("collapsedAmong lists the folded ones among some names", () => {
  const m = new Memory();
  writeCollapsed(m, "a", true);
  writeCollapsed(m, "c", true);
  assert.equal(collapsedAmong(m, ["a", "b", "c"]), "a\nc");
  assert.equal(collapsedAmong(m, []), "");
  assert.equal(collapsedAmong(null, ["a"]), "");
});
