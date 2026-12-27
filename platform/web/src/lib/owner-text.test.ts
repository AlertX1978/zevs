// Patch D73: nothing the owner reads in the web names a docker command or tells him to edit the .env file for
// candle recording or for the forecaster. This reads the source of the web (not its tests).

import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = fileURLToPath(new URL("..", import.meta.url));

function sources(dir: string): string[] {
  const out: string[] = [];
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) out.push(...sources(path));
    else if (/\.(ts|tsx)$/.test(name) && !/\.test\.ts$/.test(name)) out.push(path);
  }
  return out;
}

const FILES = sources(ROOT);
const SEP = " ## ";

test("the web has source files to read", () => {
  assert.ok(FILES.length > 50);
});

test("no source of the web names a docker compose command, a compose profile or the model download", () => {
  const bad: string[] = [];
  for (const file of FILES) {
    const text = readFileSync(file, "utf8");
    for (const word of ["docker compose", "--profile", "forecaster-download"]) {
      if (text.includes(word)) bad.push(`${file}: ${word}`);
    }
  }
  assert.deepEqual(bad, []);
});

// Round 2: the words "docker " and "recreate the" may only appear on the lines listed here (file and whole trimmed
// line). D73 rewrites none of them; an entry is "left for a later patch" or describes the setup without a command.
// A new text in a listed file is caught because only the exact line is allowed.
const ALLOWED_LINES: Record<string, string[]> = {};

test("the words docker and recreate the are only on the listed lines", () => {
  const found = new Set<string>();
  for (const file of FILES) {
    const rel = file.slice(ROOT.length).split("\\").join("/");
    for (const line of readFileSync(file, "utf8").split("\n")) {
      const lower = line.toLowerCase();
      if (lower.includes("docker ") || lower.includes("recreate the")) found.add(rel + SEP + line.trim());
    }
  }
  const allowed = new Set(Object.entries(ALLOWED_LINES).flatMap(([file, lines]) => lines.map((l) => file + SEP + l)));
  assert.deepEqual([...found].filter((x) => !allowed.has(x)), []);
  assert.deepEqual([...allowed].filter((x) => !found.has(x)), []); // the list only ever shrinks
});

test("no source of the web tells the owner to set RECORD_BARS in the .env file", () => {
  const bad: string[] = [];
  for (const file of FILES) {
    const text = readFileSync(file, "utf8");
    if (/RECORD_BARS|RECORD_BAR_SPEC|RECORD_SECOND_BARS/.test(text)) bad.push(file);
  }
  assert.deepEqual(bad, []);
});
