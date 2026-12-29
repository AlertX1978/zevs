// The notice about a new version (UPDATE-NOTICE.md, step 1). Pure: the components only show what this says.

import type { KeyValueStore } from "./monitor-filter.ts";

export interface UpdateNotice {
  version: string;
  important: boolean;
  summary: string;
  changes_url: string;
  zip_url: string;
  setup_url: string | null;
}

export interface UpdateView {
  enabled: boolean;
  checked_at: number | null;
  version: string;
  notice: UpdateNotice | null;
}

export interface Later {
  version: string;
  important: boolean;
  until: number;
}

export const LATER_KEY = "zevs.update.later";
export const SEEN_KEY = "zevs.update.notice";
const DAY = 86400;
export const LATER_SECONDS = 7 * DAY;
export const LATER_IMPORTANT_SECONDS = DAY;

export const HOW_TEXT =
  "Stop your strategies first. Your strategies, keys and settings stay. On Windows: run the new setup file on the computer that runs Zevs.";
export const HOW_OTHER_TEXT = "On Linux and macOS: unpack the new version over the old folder and run the installer again.";
export const SWITCH_LABEL = "Look for new versions once a day";
export const SWITCH_TEXT =
  "Zevs asks zevs.app once a day which version is the newest. It sends no name, no number of your computer and nothing about your trading. zevs.app sees your internet address, as with every visit.";
export const NOT_REACHED = "No answer from zevs.app. Try again later.";

export function lineText(notice: UpdateNotice): string {
  const first = `Version ${notice.version} is available.`;
  return notice.important ? `${first} It fixes an important fault. Please update soon.` : first;
}

export function later(notice: UpdateNotice, now: number): Later {
  const wait = notice.important ? LATER_IMPORTANT_SECONDS : LATER_SECONDS;
  return { version: notice.version, important: notice.important, until: now + wait };
}

/** The notice to show now: not while "Later" holds for this version. */
export function shownNotice(notice: UpdateNotice | null, hidden: Later | null, now: number): UpdateNotice | null {
  if (!notice) return null;
  const same = hidden && hidden.version === notice.version && (hidden.important || !notice.important);
  // a clock that was set back never hides it for longer than the longest wait
  if (same && now < hidden.until && hidden.until - now <= LATER_SECONDS) return null;
  return notice;
}

/** The setup file on Windows when there is one, else the ZIP. */
export function downloadUrl(notice: UpdateNotice, userAgent: string): string {
  return /windows/i.test(userAgent) && notice.setup_url ? notice.setup_url : notice.zip_url;
}

// The setup file adds "Update Zevs" to the Start menu on Windows. A page cannot start a program, so the line only
// names it; the program asks zevs.app itself and shows its own question.
export const UPDATE_HINT = "Open Update Zevs in the Start menu. Installed from the ZIP? Use Download and choose the folder of your Zevs.";

/** Whether the line names Update Zevs: in a browser on the Windows computer that runs Zevs, with a setup file. */
export function canUpdateNow(notice: UpdateNotice, userAgent: string, hostname: string): boolean {
  return Boolean(notice.setup_url) && /windows nt/i.test(userAgent) && (hostname === "127.0.0.1" || hostname === "localhost");
}

function parsed(text: string | null): Record<string, unknown> | null {
  if (!text) return null;
  try {
    const value: unknown = JSON.parse(text);
    return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

/** The stored notice, or nothing when one of its fields is not what it must be. */
export function storedNotice(text: string | null): UpdateNotice | null {
  const v = parsed(text);
  if (!v) return null;
  const texts = [v.version, v.summary, v.changes_url, v.zip_url].every((x) => typeof x === "string");
  const rest = typeof v.important === "boolean" && (v.setup_url === null || typeof v.setup_url === "string");
  return texts && rest ? (v as unknown as UpdateNotice) : null;
}

export function storedLater(text: string | null): Later | null {
  const v = parsed(text);
  if (!v) return null;
  const good = typeof v.version === "string" && typeof v.important === "boolean" && typeof v.until === "number";
  return good ? (v as unknown as Later) : null;
}

/**
 * The browser's storage, which may be refused, full or missing: nothing here ever throws, and what could not be
 * stored is kept for as long as the page lives, so "Later" holds also then.
 */
export function updateStore(storage: () => KeyValueStore | null) {
  const kept = new Map<string, string | null>();
  return {
    read(key: string): string | null {
      const own = kept.get(key);
      if (own !== undefined) return own;
      try {
        return storage()?.getItem(key) ?? null;
      } catch {
        return null;
      }
    },
    write(key: string, value: string | null): void {
      try {
        const store = storage();
        if (!store) throw new Error("no storage");
        if (value === null) store.removeItem?.(key);
        else store.setItem(key, value);
        kept.delete(key);
      } catch {
        kept.set(key, value);
      }
    },
  };
}
