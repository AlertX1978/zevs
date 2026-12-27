// Patch D43: the panels added to the Monitor after a layout was saved (see `missingLateKinds` in layout.ts) are drawn under
// the grid until the user places them or hides them. What the user hid is remembered per saved layout in this browser only
// (the layout document on the server is never changed by it).

import type { KeyValueStore } from "./monitor-filter.ts";
import { readMigrated } from "./storage-migrate.ts";

/** The browser's localStorage, or null when it is not there or access is refused (blocked storage throws). */
export function safeStorage(): KeyValueStore | null {
  try {
    return typeof window === "undefined" ? null : window.localStorage;
  } catch {
    return null;
  }
}

export const HIDDEN_LATE_KEY = "zevs.monitor.hidden-new-panels.v1";
/** the name before patch D67b (see storage-migrate.ts) */
export const OLD_HIDDEN_LATE_KEY = "nautilus.monitor.hidden-new-panels.v1";
const MAX_LAYOUTS = 100;
const MAX_KINDS = 20;

/** layout id -> the late panel kinds the user hid for it */
export type HiddenLate = Record<string, string[]>;

export function cleanHidden(v: unknown): HiddenLate {
  const out: HiddenLate = {};
  if (typeof v !== "object" || v === null || Array.isArray(v)) return out;
  for (const [id, kinds] of Object.entries(v).slice(0, MAX_LAYOUTS)) {
    if (!Array.isArray(kinds)) continue;
    const list = kinds.filter((k): k is string => typeof k === "string" && k.length > 0 && k.length <= 32).slice(0, MAX_KINDS);
    if (list.length > 0) out[id] = [...new Set(list)];
  }
  return out;
}

export function loadHidden(store: KeyValueStore | null): HiddenLate {
  if (!store) return {};
  try {
    const raw = readMigrated(store, HIDDEN_LATE_KEY, OLD_HIDDEN_LATE_KEY);
    return raw ? cleanHidden(JSON.parse(raw)) : {};
  } catch {
    return {};
  }
}

export function saveHidden(store: KeyValueStore | null, hidden: HiddenLate): void {
  try {
    store?.setItem(HIDDEN_LATE_KEY, JSON.stringify(hidden));
  } catch {
    // storage full or blocked: the panel simply shows again next time
  }
}

/** `hidden` with `kind` hidden (or shown again) for the layout; the same object when nothing changes. */
export function setHidden(hidden: HiddenLate, layoutId: string, kind: string, on: boolean): HiddenLate {
  const have = hidden[layoutId] ?? [];
  if (have.includes(kind) === on) return hidden;
  const next = { ...hidden };
  const list = on ? [...have, kind] : have.filter((k) => k !== kind);
  if (list.length > 0) next[layoutId] = list;
  else delete next[layoutId];
  return next;
}
