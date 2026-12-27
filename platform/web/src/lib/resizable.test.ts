import assert from "node:assert/strict";
import { test } from "node:test";
import {
  ABS_MIN,
  KEY_STEP,
  clampWidth,
  clearStoredWidth,
  dragWidth,
  fitPanels,
  maxInContainer,
  keyWidth,
  panelMax,
  panelMin,
  parseStored,
  readStoredWidth,
  storageKey,
  writeStoredWidth,
} from "./resizable.ts";

class MemStore {
  m = new Map<string, string>();
  getItem(k: string) {
    return this.m.get(k) ?? null;
  }
  setItem(k: string, v: string) {
    this.m.set(k, v);
  }
  removeItem(k: string) {
    this.m.delete(k);
  }
}

test("panelMin defaults to 200 and never goes below the hard floor", () => {
  assert.equal(panelMin({ def: 300 }), 200);
  assert.equal(panelMin({ def: 300, min: 240 }), 240);
  assert.equal(panelMin({ def: 300, min: 10 }), ABS_MIN);
});

test("panelMax is 60% of the viewport, capped by maxPx and by the reserve, never below min", () => {
  assert.equal(panelMax({ def: 300 }, 1000), 600);
  assert.equal(panelMax({ def: 300, maxPx: 420 }, 1000), 420);
  assert.equal(panelMax({ def: 300, maxPx: 900 }, 1000), 600);
  assert.equal(panelMax({ def: 300, reserve: 700 }, 1000), 300);
  assert.equal(panelMax({ def: 300 }, 200), 200); // tiny window: the minimum wins
  assert.equal(panelMax({ def: 300, reserve: 990 }, 1000), 200);
});

test("clampWidth keeps the width inside [min, max] and survives junk", () => {
  assert.equal(clampWidth(100, 200, 600), 200);
  assert.equal(clampWidth(900, 200, 600), 600);
  assert.equal(clampWidth(333.4, 200, 600), 333);
  assert.equal(clampWidth(Number.NaN, 200, 600), 200);
  assert.equal(clampWidth(Infinity, 200, 600), 200);
  assert.equal(clampWidth(500, 200, 100), 200); // max below min -> min
});

test("shrinking the window clamps the same stored width, growing it restores it", () => {
  const cfg = { def: 348 };
  const stored = 700;
  assert.equal(clampWidth(stored, panelMin(cfg), panelMax(cfg, 1000)), 600);
  assert.equal(clampWidth(stored, panelMin(cfg), panelMax(cfg, 800)), 480);
  assert.equal(clampWidth(stored, panelMin(cfg), panelMax(cfg, 1600)), 700);
});

test("parseStored accepts sane numbers only", () => {
  assert.equal(parseStored("348"), 348);
  assert.equal(parseStored("348.6"), 349);
  assert.equal(parseStored(null), null);
  assert.equal(parseStored(undefined), null);
  assert.equal(parseStored(""), null);
  assert.equal(parseStored("abc"), null);
  assert.equal(parseStored("-300"), null);
  assert.equal(parseStored("12"), null); // below the hard floor
  assert.equal(parseStored("1e9"), null);
  assert.equal(parseStored("NaN"), null);
});

test("persistence: one key per panel, read back, cleared on reset", () => {
  const s = new MemStore();
  assert.equal(storageKey("builder.inspector"), "zsl.panel.builder.inspector");
  assert.equal(readStoredWidth(s, "builder.inspector"), null);
  writeStoredWidth(s, "builder.inspector", 410.4);
  writeStoredWidth(s, "builder.palette", 250);
  assert.equal(s.getItem("zsl.panel.builder.inspector"), "410");
  assert.equal(readStoredWidth(s, "builder.inspector"), 410);
  assert.equal(readStoredWidth(s, "builder.palette"), 250);
  clearStoredWidth(s, "builder.inspector");
  assert.equal(readStoredWidth(s, "builder.inspector"), null);
  assert.equal(readStoredWidth(s, "builder.palette"), 250);
});

test("a stored garbage value falls back to the default (null)", () => {
  const s = new MemStore();
  s.setItem("zsl.panel.x", "wide");
  assert.equal(readStoredWidth(s, "x"), null);
});

test("blocked storage never throws", () => {
  const boom = {
    getItem() {
      throw new Error("blocked");
    },
    setItem() {
      throw new Error("quota");
    },
    removeItem() {
      throw new Error("blocked");
    },
  };
  assert.equal(readStoredWidth(boom, "x"), null);
  assert.doesNotThrow(() => writeStoredWidth(boom, "x", 300));
  assert.doesNotThrow(() => clearStoredWidth(boom, "x"));
  assert.equal(readStoredWidth(null, "x"), null);
});

test("dragWidth: the right edge grows with the pointer, the left edge shrinks with it; clamped", () => {
  assert.equal(dragWidth(300, 50, "right", 200, 600), 350);
  assert.equal(dragWidth(300, -50, "right", 200, 600), 250);
  assert.equal(dragWidth(300, 50, "left", 200, 600), 250);
  assert.equal(dragWidth(300, -50, "left", 200, 600), 350);
  assert.equal(dragWidth(300, -500, "right", 200, 600), 200);
  assert.equal(dragWidth(300, -900, "left", 200, 600), 600);
});

test("keyboard: arrows move the handle by 16 px, Home/End jump to the limits, other keys are ignored", () => {
  assert.equal(KEY_STEP, 16);
  assert.equal(keyWidth("ArrowRight", 300, "right", 200, 600), 316);
  assert.equal(keyWidth("ArrowLeft", 300, "right", 200, 600), 284);
  assert.equal(keyWidth("ArrowLeft", 300, "left", 200, 600), 316);
  assert.equal(keyWidth("ArrowRight", 300, "left", 200, 600), 284);
  assert.equal(keyWidth("ArrowLeft", 205, "right", 200, 600), 200); // clamped at min
  assert.equal(keyWidth("ArrowRight", 595, "right", 200, 600), 600); // clamped at max
  assert.equal(keyWidth("Home", 300, "right", 200, 600), 200);
  assert.equal(keyWidth("End", 300, "right", 200, 600), 600);
  assert.equal(keyWidth("Tab", 300, "right", 200, 600), null);
  assert.equal(keyWidth("a", 300, "left", 200, 600), null);
});

test("fitPanels: fits as-is, shrinks the last panel first, then the one before, mins last", () => {
  assert.deepEqual(fitPanels(1200, 320, [216, 348], [200, 200]), [216, 348]);
  assert.deepEqual(fitPanels(800, 320, [216, 348], [200, 200]), [216, 264]);
  assert.deepEqual(fitPanels(700, 320, [216, 348], [200, 200]), [200, 200]);
  assert.deepEqual(fitPanels(600, 320, [300, 400], [200, 200]), [200, 200]); // mins do not fit: the canvas gets the rest
  assert.deepEqual(fitPanels(900, 320, [300, 400], [200, 200]), [300, 280]);
  assert.deepEqual(fitPanels(700, 320, [300, 400], [200, 200]), [200, 200]);
});

test("maxInContainer keeps the canvas room and never goes below the minimum", () => {
  assert.equal(maxInContainer(1228, 320, [216], 200), 692);
  assert.equal(maxInContainer(600, 320, [216], 200), 200);
});

test("panelMax honours an absolute container maximum", () => {
  assert.equal(panelMax({ def: 380, min: 240, maxPx: 720, maxAbs: 500 }, 1440), 500);
  assert.equal(panelMax({ def: 380, min: 240, maxPx: 720, maxAbs: 100 }, 1440), 240);
});
