"use client";

// Patch D75: the chosen strategy tab of the Monitor lives in the address (`?tab=<deployment id>`), so a reload and a shared link keep it.
// Read through `useSyncExternalStore` (the server render has no address: "All"); written with `replaceState` like the filter, keeping
// every other parameter.

import { useSyncExternalStore } from "react";
import { parseTabQuery, tabToQuery } from "./strategy-tabs";

const listeners = new Set<() => void>();

function subscribe(cb: () => void): () => void {
  listeners.add(cb);
  window.addEventListener("popstate", cb);
  return () => {
    listeners.delete(cb);
    window.removeEventListener("popstate", cb);
  };
}

/** Make `tab` (a deployment id, or null for "All") the tab in the address. */
export function setTabParam(tab: string | null): void {
  if (typeof window === "undefined") return;
  const q = tabToQuery(tab, window.location.search);
  if (q !== window.location.search) window.history.replaceState(window.history.state, "", `${window.location.pathname}${q}${window.location.hash}`);
  listeners.forEach((l) => l());
}

/** The deployment id named by the address, or null ("All"). */
export function useTabParam(): string | null {
  return useSyncExternalStore(
    subscribe,
    () => parseTabQuery(window.location.search),
    () => null,
  );
}
