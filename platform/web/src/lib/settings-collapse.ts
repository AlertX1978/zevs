// Collapsible Settings cards (Patch D42): which cards are open, remembered in ONE localStorage key as a small JSON object
// `{ "<cardName>": true | false }` (true = expanded). A card that is not in the object is expanded, so the default is "everything open".
// Pure helpers (no React, no browser): the hook is in settings-collapse-hooks.ts.

export const SETTINGS_COLLAPSE_KEY = "settings.cards.open";

/** The stable names of the cards (the section id of a card is `settings-<name>`, which is also the URL hash that opens it). */
export const SETTINGS_CARD_NAMES = ["mode", "gate", "keys", "paper", "engine", "market", "forecast", "signin", "storage", "update"] as const;
export type SettingsCardName = (typeof SETTINGS_CARD_NAMES)[number];

/** Anything larger is not something this app wrote (the real size is a few hundred bytes): ignored. */
export const MAX_STORED_LENGTH = 2000;

export type OpenState = Readonly<Record<string, boolean>>;

export function settingsCardId(name: string): string {
  return `settings-${name}`;
}

/** The card name a URL hash points to (`#settings-storage` gives `storage`), or null for any other or unknown hash. */
export function cardNameFromHash(hash: string | null | undefined): SettingsCardName | null {
  if (!hash) return null;
  const h = hash.startsWith("#") ? hash.slice(1) : hash;
  return SETTINGS_CARD_NAMES.find((n) => settingsCardId(n) === h) ?? null;
}

/** Parse the stored text. Missing, malformed, oversized or non-object input gives {} (all open); unknown ids and non-boolean values are dropped. */
export function parseOpenState(raw: string | null | undefined): OpenState {
  if (!raw || raw.length > MAX_STORED_LENGTH) return {};
  let v: unknown;
  try {
    v = JSON.parse(raw);
  } catch {
    return {};
  }
  if (typeof v !== "object" || v === null || Array.isArray(v)) return {};
  const out: Record<string, boolean> = {};
  for (const name of SETTINGS_CARD_NAMES) {
    const x = (v as Record<string, unknown>)[name];
    if (typeof x === "boolean") out[name] = x;
  }
  return out;
}

/** A card is open unless it is stored as closed. */
export function isCardOpen(state: OpenState, name: string): boolean {
  return state[name] !== false;
}

/** The new state with one card opened or closed (unknown names are ignored). */
export function withCardOpen(state: OpenState, name: string, open: boolean): OpenState {
  if (!(SETTINGS_CARD_NAMES as readonly string[]).includes(name)) return state;
  return { ...state, [name]: open };
}

/** The new state with every card opened or closed. */
export function withAllOpen(open: boolean): OpenState {
  return Object.fromEntries(SETTINGS_CARD_NAMES.map((n) => [n, open]));
}

/** The text to store: only known names, only booleans. */
export function serializeOpenState(state: OpenState): string {
  const out: Record<string, boolean> = {};
  for (const name of SETTINGS_CARD_NAMES) if (typeof state[name] === "boolean") out[name] = state[name];
  return JSON.stringify(out);
}
