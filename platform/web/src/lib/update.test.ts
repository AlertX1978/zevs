// The notice about a new version (UPDATE-NOTICE.md, step 1). Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  LATER_IMPORTANT_SECONDS,
  LATER_SECONDS,
  UPDATE_HINT,
  canUpdateNow,
  downloadUrl,
  later,
  lineText,
  shownNotice,
  storedLater,
  storedNotice,
  updateStore,
  type UpdateNotice,
} from "./update.ts";

const NOW = 1_800_000_000;

function notice(change: Partial<UpdateNotice> = {}): UpdateNotice {
  return { version: "1.1.1", important: false, summary: "", changes_url: "c", zip_url: "z", setup_url: "s", ...change };
}

test("the line of a release and of an important one", () => {
  assert.equal(lineText(notice()), "Version 1.1.1 is available.");
  assert.equal(
    lineText(notice({ important: true })),
    "Version 1.1.1 is available. It fixes an important fault. Please update soon.",
  );
});

test("Later hides it for 7 days, an important release for 1 day", () => {
  for (const [important, wait] of [[false, LATER_SECONDS], [true, LATER_IMPORTANT_SECONDS]] as const) {
    const n = notice({ important });
    const hidden = later(n, NOW);
    assert.equal(shownNotice(n, hidden, NOW + wait - 1), null);
    assert.equal(shownNotice(n, hidden, NOW + wait), n);
  }
  assert.equal(LATER_SECONDS, 7 * 86400);
  assert.equal(LATER_IMPORTANT_SECONDS, 86400);
});

test("a newer version and a release that became important show it again", () => {
  const hidden = later(notice(), NOW);
  const next = notice({ version: "1.1.2" });
  assert.equal(shownNotice(next, hidden, NOW), next);
  const urgent = notice({ important: true });
  assert.equal(shownNotice(urgent, hidden, NOW), urgent);
});

test("a clock that was set back does not hide it for months", () => {
  const n = notice();
  assert.equal(shownNotice(n, later(n, NOW), NOW - 30 * 86400), n);
});

test("Download is the setup file on Windows and the ZIP elsewhere", () => {
  assert.equal(downloadUrl(notice(), "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"), "s");
  assert.equal(downloadUrl(notice({ setup_url: null }), "Mozilla/5.0 (Windows NT 10.0)"), "z");
  assert.equal(downloadUrl(notice(), "Mozilla/5.0 (X11; Linux x86_64)"), "z");
  assert.equal(downloadUrl(notice(), "Mozilla/5.0 (Macintosh)"), "z");
});

test("Update Zevs is named on Windows, on this computer, with a setup file, and the page has no link for it", () => {
  const windows = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)";
  assert.equal(canUpdateNow(notice(), windows, "127.0.0.1"), true);
  assert.equal(canUpdateNow(notice(), windows, "localhost"), true);
  for (const host of ["192.168.1.20", "zevs.local", "127.0.0.1.example.com", "localhost.example.com", ""])
    assert.equal(canUpdateNow(notice(), windows, host), false, host);
  for (const other of [
    "Mozilla/5.0 (X11; Linux x86_64)",
    "Mozilla/5.0 (Macintosh)",
    "Mozilla/5.0 (Linux; Android 15; Mobile)",
    "Mozilla/5.0 (Windows Phone 10.0; Android 6.0.1)",
  ])
    assert.equal(canUpdateNow(notice(), other, "127.0.0.1"), false, other);
  assert.equal(canUpdateNow(notice({ setup_url: null }), windows, "127.0.0.1"), false);
  assert.match(UPDATE_HINT, /^Open Update Zevs in the Start menu\./);
  assert.doesNotMatch(UPDATE_HINT, /zevs-update:/);
  // setup proposes its own folder, which need not be the one of the ZIP
  assert.match(UPDATE_HINT, /Installed from the ZIP\? Use Download and choose the folder of your Zevs\.$/);
});

test("a stored notice counts only when every field is what it must be", () => {
  const good = notice({ setup_url: null });
  assert.deepEqual(storedNotice(JSON.stringify(good)), good);
  const wrong = [
    null, "", "{", "5", "[]", "null",
    JSON.stringify({ ...good, summary: { a: 1 } }),
    JSON.stringify({ ...good, version: 2 }),
    JSON.stringify({ ...good, important: "yes" }),
    JSON.stringify({ ...good, changes_url: null }),
    JSON.stringify({ ...good, zip_url: undefined }),
    JSON.stringify({ ...good, setup_url: 5 }),
  ];
  for (const text of wrong) assert.equal(storedNotice(text), null, String(text));
  assert.equal(storedLater('{"version": "1.1.1"}'), null);
  assert.deepEqual(storedLater('{"version": "1", "important": false, "until": 5}'), { version: "1", important: false, until: 5 });
});

test("storage that throws never breaks anything, and Later still holds", () => {
  const refused = () => {
    throw new Error("blocked");
  };
  for (const storage of [refused, () => null, () => ({ getItem: refused, setItem: refused, removeItem: refused })]) {
    const store = updateStore(storage);
    assert.equal(store.read("k"), null);
    store.write("k", "v");
    assert.equal(store.read("k"), "v");
    store.write("k", null);
    assert.equal(store.read("k"), null);
  }
});

test("a full storage keeps the new value for the page, not the old one", () => {
  const full = { getItem: () => "old", setItem: () => { throw new Error("full"); }, removeItem: () => {} };
  const store = updateStore(() => full);
  assert.equal(store.read("k"), "old");
  store.write("k", "new");
  assert.equal(store.read("k"), "new");
  store.write("k", null);
});
