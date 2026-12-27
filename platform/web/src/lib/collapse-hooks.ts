"use client";

// Patch 5.4: React side of the collapsible Monitor panels (see collapse.ts). The state lives in localStorage and is shared by
// everything that reads it (a panel's own header and the layout grid, which makes a collapsed panel as high as its header), so
// a change made in one place is seen at once everywhere, and in other tabs.

import { useCallback, useMemo, useSyncExternalStore } from "react";
import { collapsedAmong, readCollapsed, writeCollapsed, type KeyValueStore } from "./collapse";

const listeners = new Set<() => void>();
let attached = false;

function store(): KeyValueStore | null {
  try {
    return typeof window === "undefined" ? null : window.localStorage;
  } catch {
    return null; // storage disabled
  }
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

/** Fold or unfold the panel stored under `name` (everything that shows it follows). */
export function toggleCollapsed(name: string | undefined): void {
  if (!name) return;
  writeCollapsed(store(), name, !readCollapsed(store(), name));
  listeners.forEach((l) => l());
}

/** `[collapsed, toggle]` of one panel name; expanded on the server render and until the stored state is read. */
export function useCollapsed(name: string | undefined): [boolean, () => void] {
  const collapsed = useSyncExternalStore(
    subscribe,
    () => readCollapsed(store(), name ?? ""),
    () => false,
  );
  const toggle = useCallback(() => toggleCollapsed(name), [name]);
  return [collapsed, toggle];
}

/** The collapsed ones among `names` (for the layout grid). */
export function useCollapsedSet(names: readonly string[]): ReadonlySet<string> {
  const joined = names.join("\n");
  const snapshot = useSyncExternalStore(
    subscribe,
    () => collapsedAmong(store(), joined ? joined.split("\n") : []),
    () => "",
  );
  return useMemo(() => new Set(snapshot ? snapshot.split("\n") : []), [snapshot]);
}
