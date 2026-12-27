// Patch D67b: the favicon is the same lightning bolt as BrandMark (same paths, same colours).

import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { test } from "node:test";

const icon = new URL("../app/icon.svg", import.meta.url);

test("the favicon file exists, is an SVG, and has no script or external reference", () => {
  assert.ok(existsSync(icon), "src/app/icon.svg is missing");
  const svg = readFileSync(icon, "utf8");
  assert.match(svg, /^<svg xmlns="http:\/\/www\.w3\.org\/2000\/svg"/);
  assert.match(svg, /viewBox="0 0 40 40"/);
  assert.doesNotMatch(svg, /<script|href=|url\(|<image|<style|\son[a-z]+=/i);
});

test("the favicon draws the same bolt as BrandMark: same box, same two paths, same colours", () => {
  const svg = readFileSync(icon, "utf8");
  const mark = readFileSync(new URL("../components/ui.tsx", import.meta.url), "utf8");
  const brand = mark.slice(mark.indexOf("export function BrandMark"));
  const paths = (s: string) => [...s.matchAll(/<path d="([^"]+)"/g)].map((m) => m[1]);
  assert.equal(paths(svg).length, 2);
  assert.deepEqual(paths(svg), paths(brand).slice(0, 2));
  for (const colour of ["#12161c", "#2e3743", "#f7a823", "#ffc45c"]) {
    assert.ok(svg.includes(colour), colour);
    assert.ok(brand.includes(colour), colour);
  }
  assert.match(svg, /<rect x="0\.5" y="0\.5" width="39" height="39" rx="9"/);
});
