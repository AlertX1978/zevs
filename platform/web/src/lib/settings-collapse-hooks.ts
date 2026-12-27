"use client";

// Patch D42: React side of the collapsible Settings cards (see settings-collapse.ts). The state lives in localStorage and is
// shared by every card and by the "Collapse all / Expand all" buttons. The server render and the first client render are
// "everything open"; useSyncExternalStore then reads the stored state after hydration, so the static export has no mismatch.

import { useCallback, useSyncExternalStore } from "react";
import { isCardOpen, parseOpenState, serializeOpenState, SETTINGS_COLLAPSE_KEY, withAllOpen, withCardOpen, type OpenState } from "./settings-collapse";

const listeners = new Set<() => void>();
let attached = false;
// used when storage is unavailable (private mode): the choice then lasts until the page is closed
let memory: string | null = null;
// true after a failed write (quota, private mode): reads then use `memory`, or the toggles would do nothing
let writeFailed = false;

function storage(): Storage | null {
  try {
    return typeof window === "undefined" ? null : window.localStorage;
  } catch {
    return null;
  }
}

function readRaw(): string | null {
  const s = storage();
  if (!s || writeFailed) return memory;
  try {
    return s.getItem(SETTINGS_COLLAPSE_KEY);
  } catch {
    return memory;
  }
}

function writeState(next: OpenState): void {
  const text = serializeOpenState(next);
  memory = text;
  try {
    storage()?.setItem(SETTINGS_COLLAPSE_KEY, text);
    writeFailed = false;
  } catch {
    writeFailed = true; // the state is then kept in memory for this page only
  }
  listeners.forEach((l) => l());
}

function subscribe(fn: () => void): () => void {
  listeners.add(fn);
  if (!attached && typeof window !== "undefined") {
    attached = true;
    window.addEventListener("storage", () => listeners.forEach((l) => l())); // another tab
  }
  return () => {
    listeners.delete(fn);
  };
}

export function setSettingsCardOpen(name: string, open: boolean): void {
  writeState(withCardOpen(parseOpenState(readRaw()), name, open));
}

export function setAllSettingsCardsOpen(open: boolean): void {
  writeState(withAllOpen(open));
}

/** `[open, setOpen]` of one card; open on the server render and until the stored state is read. */
export function useSettingsCardOpen(name: string): [boolean, (open: boolean) => void] {
  const raw = useSyncExternalStore(subscribe, readRaw, () => null);
  const open = isCardOpen(parseOpenState(raw), name);
  const set = useCallback((o: boolean) => setSettingsCardOpen(name, o), [name]);
  return [open, set];
}
