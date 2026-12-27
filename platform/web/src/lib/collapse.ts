// Collapsible Monitor panels (Patch 5.4): which panels are folded to their header, remembered per panel in localStorage
// under `monitor.collapsed.<panel>` ("1" while collapsed; the key is removed when the panel is expanded again, so the default
// is expanded and nothing accumulates). Pure helpers; the React hooks are in collapse-hooks.ts.

export const COLLAPSE_PREFIX = "monitor.collapsed.";

/** The storage key of a panel name; names are limited to a safe alphabet and 80 characters (anything else is replaced). */
export function collapseKey(name: string): string {
  return COLLAPSE_PREFIX + name.replace(/[^A-Za-z0-9._:-]/g, "_").slice(0, 80);
}

/** The part of the Storage API used here (so tests need no browser). */
export interface KeyValueStore {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

/** True when the panel is stored as collapsed. A missing, odd or unreadable value (private mode, disabled storage) means expanded. */
export function readCollapsed(store: KeyValueStore | null, name: string): boolean {
  if (!store || !name) return false;
  try {
    return store.getItem(collapseKey(name)) === "1";
  } catch {
    return false;
  }
}

/** Remember the state; expanded removes the key. Never throws (a full or disabled storage just forgets). */
export function writeCollapsed(store: KeyValueStore | null, name: string, collapsed: boolean): void {
  if (!store || !name) return;
  try {
    if (collapsed) store.setItem(collapseKey(name), "1");
    else store.removeItem(collapseKey(name));
  } catch {
    /* the state is simply not remembered */
  }
}

/** The names among `names` that are collapsed, joined with newlines (a primitive, so it can be a stable snapshot). */
export function collapsedAmong(store: KeyValueStore | null, names: readonly string[]): string {
  return names.filter((n) => readCollapsed(store, n)).join("\n");
}
