// Patch D67b: browser storage keys were renamed (`nautilus.*` -> `zevs.*`, `nsl.panel.*` -> `zsl.panel.*`). What a person saved
// under the old name must not be lost, so every read goes through `readMigrated`: when the new key is empty and the old one
// holds a value, the value is copied to the new key and the old key is removed. When both exist, the new one wins and the
// stale old one is removed. A store that refuses writes (full, blocked) keeps the old key, and the old value is still returned.
// Nothing here ever throws.

export interface MigratableStore {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem?(key: string): void;
}

export function readMigrated(store: MigratableStore | null | undefined, key: string, oldKey: string): string | null {
  if (!store) return null;
  let current: string | null = null;
  let old: string | null = null;
  try {
    current = store.getItem(key);
    old = store.getItem(oldKey);
  } catch {
    return current;
  }
  if (old === null) return current;
  if (current !== null) {
    removeQuietly(store, oldKey);
    return current;
  }
  try {
    store.setItem(key, old);
  } catch {
    return old; // cannot write the new key now: keep the old one for the next visit
  }
  removeQuietly(store, oldKey);
  return old;
}

/** removes both the new and the old key (a reset must not bring the old value back through the migration) */
export function removeBoth(store: MigratableStore | null | undefined, key: string, oldKey: string): void {
  removeQuietly(store, key);
  removeQuietly(store, oldKey);
}

function removeQuietly(store: MigratableStore | null | undefined, key: string): void {
  try {
    store?.removeItem?.(key);
  } catch {
    /* blocked storage */
  }
}
