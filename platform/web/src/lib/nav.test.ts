import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { NAV, navNumber, pageKicker } from "./nav.ts";

const APP = join(fileURLToPath(new URL(".", import.meta.url)), "..", "app");

function pageFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const p = join(dir, name);
    return statSync(p).isDirectory() ? pageFiles(p) : name === "page.tsx" ? [p] : [];
  });
}

test("the menu numbers run 01..NN without a gap, in menu order", () => {
  const numbers = NAV.map((n) => navNumber(n.href));
  assert.deepEqual(numbers, NAV.map((_, i) => String(i + 1).padStart(2, "0")));
  assert.equal(numbers[0], "01");
  assert.equal(numbers.length, 8);
  assert.equal(new Set(NAV.map((n) => n.href)).size, NAV.length);
});

test("every menu entry's page heading carries the number the menu shows", () => {
  for (const n of NAV) {
    const kicker = pageKicker(n.href);
    assert.match(kicker, /^\d\d · \S/);
    assert.equal(kicker.slice(0, 2), navNumber(n.href), n.href);
    assert.equal(kicker, `${navNumber(n.href)} · ${n.word}`);
  }
});

test("the headings are the ones the owner reads", () => {
  assert.deepEqual(
    NAV.map((n) => pageKicker(n.href)),
    ["01 · Library", "02 · Canvas", "03 · Simulation", "04 · Market data", "05 · Live trading", "06 · Live", "07 · Configuration", "08 · Add-on"],
  );
});

test("pages outside the menu take the number of the page they belong to", () => {
  assert.equal(pageKicker("/settings"), "07 · Configuration");
  assert.equal(pageKicker("/deploy", "Compare"), "05 · Compare");
});

test("no word of a heading contains a digit (the number comes from the menu only)", () => {
  for (const n of NAV) assert.doesNotMatch(n.word, /[0-9]/, n.href);
});

test("a page that is not in the menu has no number", () => {
  assert.throws(() => navNumber("/nowhere"));
  assert.throws(() => pageKicker("/nowhere" as never));
});

// pages that are not a menu entry and the menu entry they belong to
const BELONGS_TO: Record<string, string> = { "compare/page.tsx": "/deploy" };

test("a page's heading is the number of its own menu entry (or of the page it belongs to)", () => {
  const hrefs = new Set<string>(NAV.map((n) => n.href));
  let checked = 0;
  for (const file of pageFiles(APP)) {
    const rel = file.slice(APP.length + 1).replaceAll("\\", "/");
    const own = "/" + rel.replace(/\/?page\.tsx$/, "");
    const want = hrefs.has(own) ? own : BELONGS_TO[rel];
    const src = readFileSync(file, "utf8");
    const pages = [...src.matchAll(/<PageHead\b[^>]*?\bpage="([^"]+)"/g)].map((m) => m[1]);
    if (!want) {
      assert.deepEqual(pages, [], `${rel} is not a menu page and has no listed parent`);
      continue;
    }
    assert.ok(pages.length > 0, `${rel} has no PageHead`);
    for (const page of pages) assert.equal(page, want, `${rel} shows the number of ${page} instead of ${want}`);
    checked++;
  }
  assert.ok(checked >= 8, `only ${checked} pages checked`);
});

test("no page keeps a hard-coded heading: every PageHead names a menu page", () => {
  const hrefs = new Set<string>(NAV.map((n) => n.href));
  const files = pageFiles(APP);
  assert.ok(files.length > 8);
  let heads = 0;
  for (const file of files) {
    const src = readFileSync(file, "utf8");
    assert.ok(!/kicker\s*=/.test(src), `${file} sets a kicker by hand`);
    for (const m of src.matchAll(/<PageHead\b([\s\S]*?)(?:\n\s*)?(?:sub=|title=)/g)) {
      heads++;
      const page = /page="([^"]+)"/.exec(m[1]);
      assert.ok(page && hrefs.has(page[1]), `${file}: a PageHead without a menu page`);
    }
  }
  assert.ok(heads >= 8, `only ${heads} headings found`);
});
