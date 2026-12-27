// Patch D67b: browser storage keys were renamed. Nothing a person saved under the old name may be lost.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { HIDDEN_LATE_KEY, OLD_HIDDEN_LATE_KEY, loadHidden } from "./late-kinds.ts";
import {
  FILTER_STORAGE_KEY,
  OLD_FILTER_STORAGE_KEY,
  OLD_PINNED_STORAGE_KEY,
  PINNED_STORAGE_KEY,
  loadPinned,
  loadStoredFilter,
} from "./monitor-filter.ts";
import { clearStoredWidth, oldStorageKey, readStoredWidth, storageKey, writeStoredWidth } from "./resizable.ts";
import { readMigrated, removeBoth, type MigratableStore } from "./storage-migrate.ts";

class Mem implements MigratableStore {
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

test("the new key names", () => {
  assert.equal(FILTER_STORAGE_KEY, "zevs.monitor.filter.v1");
  assert.equal(PINNED_STORAGE_KEY, "zevs.monitor.pinned.v1");
  assert.equal(HIDDEN_LATE_KEY, "zevs.monitor.hidden-new-panels.v1");
  assert.equal(OLD_FILTER_STORAGE_KEY, "nautilus.monitor.filter.v1");
  assert.equal(OLD_PINNED_STORAGE_KEY, "nautilus.monitor.pinned.v1");
  assert.equal(OLD_HIDDEN_LATE_KEY, "nautilus.monitor.hidden-new-panels.v1");
  assert.equal(storageKey("shell.rail"), "zsl.panel.shell.rail");
  assert.equal(oldStorageKey("shell.rail"), "nsl.panel.shell.rail");
});

test("old key only: the value moves to the new key, byte for byte, and the old key is gone", () => {
  const s = new Mem();
  const value = JSON.stringify({ strategies: ["a b", "ü"], coins: ["BTCUSDT"] });
  s.setItem("old", value);
  assert.equal(readMigrated(s, "new", "old"), value);
  assert.equal(s.getItem("new"), value);
  assert.equal(s.getItem("old"), null);
  assert.equal(readMigrated(s, "new", "old"), value); // reading again changes nothing
});

test("both keys: the new one wins, the stale old one is removed", () => {
  const s = new Mem();
  s.setItem("old", "OLD");
  s.setItem("new", "NEW");
  assert.equal(readMigrated(s, "new", "old"), "NEW");
  assert.equal(s.getItem("new"), "NEW");
  assert.equal(s.getItem("old"), null);
});

test("new key only, and neither key", () => {
  const s = new Mem();
  assert.equal(readMigrated(s, "new", "old"), null);
  s.setItem("new", "NEW");
  assert.equal(readMigrated(s, "new", "old"), "NEW");
  assert.equal(s.getItem("new"), "NEW");
  assert.equal(readMigrated(null, "new", "old"), null);
  assert.equal(readMigrated(undefined, "new", "old"), null);
});

test("an empty string is a saved value and is moved too", () => {
  const s = new Mem();
  s.setItem("old", "");
  assert.equal(readMigrated(s, "new", "old"), "");
  assert.equal(s.getItem("new"), "");
  assert.equal(s.getItem("old"), null);
});

test("a store that refuses the write keeps the old key and still returns its value; one that throws on read returns null", () => {
  const data = new Map([["old", "V"]]);
  const full: MigratableStore = {
    getItem: (k) => data.get(k) ?? null,
    setItem() {
      throw new Error("quota");
    },
    removeItem: (k) => void data.delete(k),
  };
  assert.equal(readMigrated(full, "new", "old"), "V");
  assert.equal(data.get("old"), "V"); // not lost: the next visit tries again
  const blocked: MigratableStore = {
    getItem() {
      throw new Error("blocked");
    },
    setItem() {
      throw new Error("blocked");
    },
  };
  assert.equal(readMigrated(blocked, "new", "old"), null);
  assert.doesNotThrow(() => removeBoth(blocked, "new", "old"));
});

test("a store without removeItem still returns the value", () => {
  const data = new Map([["old", "V"]]);
  const s: MigratableStore = { getItem: (k) => data.get(k) ?? null, setItem: (k, v) => void data.set(k, v) };
  assert.equal(readMigrated(s, "new", "old"), "V");
  assert.equal(data.get("new"), "V");
});

test("the Monitor filter and the pinned coins saved under the old names are still there", () => {
  const s = new Mem();
  s.setItem(OLD_FILTER_STORAGE_KEY, JSON.stringify({ strategies: ["dep-1"], coins: ["BTCUSDT-LINEAR.BYBIT"] }));
  s.setItem(OLD_PINNED_STORAGE_KEY, JSON.stringify(["BTCUSDT-LINEAR.BYBIT"]));
  assert.deepEqual(loadStoredFilter(s), { strategies: ["dep-1"], coins: ["BTCUSDT-LINEAR.BYBIT"] });
  assert.deepEqual(loadPinned(s), ["BTCUSDT-LINEAR.BYBIT"]);
  assert.equal(s.getItem(OLD_FILTER_STORAGE_KEY), null);
  assert.equal(s.getItem(OLD_PINNED_STORAGE_KEY), null);
  assert.ok(s.getItem(FILTER_STORAGE_KEY));
  assert.ok(s.getItem(PINNED_STORAGE_KEY));
});

test("the panels the user hid under the old name stay hidden", () => {
  const s = new Mem();
  s.setItem(OLD_HIDDEN_LATE_KEY, JSON.stringify({ "layout-1": ["positions"] }));
  assert.deepEqual(loadHidden(s), { "layout-1": ["positions"] });
  assert.equal(s.getItem(OLD_HIDDEN_LATE_KEY), null);
  assert.deepEqual(JSON.parse(s.getItem(HIDDEN_LATE_KEY) ?? "null"), { "layout-1": ["positions"] });
});

test("a panel width saved under nsl.panel.* is read, moved to zsl.panel.*, and a reset removes both", () => {
  const s = new Mem();
  s.setItem("nsl.panel.builder.inspector", "410");
  s.setItem("nsl.panel.builder.palette", "250");
  assert.equal(readStoredWidth(s, "builder.inspector"), 410);
  assert.equal(s.getItem("zsl.panel.builder.inspector"), "410");
  assert.equal(s.getItem("nsl.panel.builder.inspector"), null);
  assert.equal(s.getItem("nsl.panel.builder.palette"), "250"); // not read yet: moved when it is
  clearStoredWidth(s, "builder.palette"); // a reset must not let the old value come back
  assert.equal(readStoredWidth(s, "builder.palette"), null);
  writeStoredWidth(s, "builder.palette", 300);
  assert.equal(readStoredWidth(s, "builder.palette"), 300);
});

test("the code that reads sessionStorage drafts goes through the migration", () => {
  const builder = readFileSync(new URL("../app/builder/page.tsx", import.meta.url), "utf8");
  assert.match(builder, /readMigrated\(sessionStorage, draftKey\(id\), oldDraftKey\(id\)\)/);
  assert.match(builder, /zevs\.draft\./);
  assert.match(builder, /nautilus\.draft\./); // the old key, read once
  const palette = readFileSync(new URL("../components/builder/Palette.tsx", import.meta.url), "utf8");
  assert.match(palette, /DND_TYPE = "application\/x-zevs-node"/);
});
