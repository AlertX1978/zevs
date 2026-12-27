// Patch D81: Settings -> Storage. The pure logic of the backtest cleanup block: the document the API sends, the plain
// words for every group, the sizes, the choice of groups, the confirmation text and the progress. No React here.

export const REMOVE_GROUPS = ["deleted_strategies", "stuck", "orphan_files"] as const;
export type RemoveGroup = (typeof REMOVE_GROUPS)[number];

export const KEPT_GROUPS = [
  "deployed",
  "comparisons",
  "in_progress",
  "manual",
  "other",
] as const;
export type KeptGroup = (typeof KEPT_GROUPS)[number];

export interface GroupInfo {
  kind: "remove" | "kept";
  count: number;
  bytes: number;
  trace_bytes: number;
}

export interface CleanupStatus {
  state: "idle" | "running" | "done" | "failed";
  groups?: string[];
  total?: number | null;
  removed?: number;
  bytes_freed?: number;
  failures?: number;
  by_group?: Record<string, number>;
  started_at?: number | null;
  finished_at?: number | null;
}

export interface StorageDoc {
  totals: { backtests: number; bytes: number; trace_bytes: number };
  groups: Record<string, GroupInfo>;
  cleanup: CleanupStatus;
}

export interface GroupText {
  title: string;
  why: string;
}

export const REMOVE_TEXT: Record<RemoveGroup, GroupText> = {
  deleted_strategies: {
    title: "Backtests of deleted strategies",
    why: "The strategy was deleted, so nothing uses these any more.",
  },
  stuck: {
    title: "Backtests that never ran",
    why: "They have waited for more than a day and nothing is running them.",
  },
  orphan_files: {
    title: "Leftover files",
    why: "Result files that belong to no backtest. An interrupted cleanup can leave some.",
  },
};

export const KEPT_TEXT: Record<KeptGroup, GroupText> = {
  deployed: { title: "Strategies you deployed", why: "A strategy with a deployment that has not ended keeps all its backtests." },
  comparisons: { title: "Comparisons with live trading", why: "A deployment is compared with these." },
  in_progress: { title: "Running or waiting now", why: "They are not finished yet." },
  manual: { title: "Backtests you started", why: "Started on the Backtest page, on a strategy that still exists." },
  other: { title: "Everything else", why: "No strategy is named for them, so they are kept to be safe." },
};

/** "4,000" */
export function formatCount(n: number): string {
  return Math.round(n).toLocaleString("en-US");
}

/** "3.00 GB", "812 MB", "3 KB", "0 B" (the lab's storage is counted in powers of 1024). */
export function formatSize(n: number | null | undefined): string {
  if (n === null || n === undefined || !Number.isFinite(n) || n < 0) return "—";
  if (n >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(2)} GB`;
  if (n >= 1024 ** 2) return `${(n / 1024 ** 2).toFixed(0)} MB`;
  if (n >= 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${Math.round(n)} B`;
}

export function isStorageDoc(v: unknown): v is StorageDoc {
  if (typeof v !== "object" || v === null) return false;
  const d = v as Partial<StorageDoc>;
  return (
    typeof d.totals?.backtests === "number" &&
    typeof d.totals?.bytes === "number" &&
    typeof d.groups === "object" &&
    d.groups !== null &&
    typeof d.cleanup?.state === "string"
  );
}

export function groupOf(doc: StorageDoc, name: string): GroupInfo {
  return doc.groups[name] ?? { kind: "remove", count: 0, bytes: 0, trace_bytes: 0 };
}

/** All three removable groups ticked: the first view. */
export function allTicked(): Set<RemoveGroup> {
  return new Set(REMOVE_GROUPS);
}

export function toggleGroup(ticked: ReadonlySet<RemoveGroup>, name: RemoveGroup): Set<RemoveGroup> {
  const next = new Set(ticked);
  if (next.has(name)) next.delete(name);
  else next.add(name);
  return next;
}

/** The groups that go into the request: ticked ones with something in them, in the API's order. */
export function chosenGroups(doc: StorageDoc, ticked: ReadonlySet<RemoveGroup>): RemoveGroup[] {
  return REMOVE_GROUPS.filter((g) => ticked.has(g) && groupOf(doc, g).count > 0);
}

/** What the ticked groups hold: backtests (the number the button names), leftover files (named apart) and bytes. */
export function chosenTotals(doc: StorageDoc, ticked: ReadonlySet<RemoveGroup>): { count: number; leftover: number; bytes: number } {
  let count = 0;
  let leftover = 0;
  let bytes = 0;
  for (const g of chosenGroups(doc, ticked)) {
    if (g === "orphan_files") leftover += groupOf(doc, g).count;
    else count += groupOf(doc, g).count;
    bytes += groupOf(doc, g).bytes;
  }
  return { count, leftover, bytes };
}

/** The `expected` of the request: the count the page showed for every group it asks for (an upper bound for the server). */
export function expectedOf(doc: StorageDoc, groups: readonly RemoveGroup[]): Record<string, number> {
  return Object.fromEntries(groups.map((g) => [g, groupOf(doc, g).count]));
}

/** The label of the confirming button: it names the number of backtests (leftover files only when there is nothing else). */
export function confirmLabel(count: number, leftover = 0): string {
  if (count === 0 && leftover > 0) return `Delete ${formatCount(leftover)} leftover ${leftover === 1 ? "file" : "files"}`;
  return `Delete ${formatCount(count)} ${count === 1 ? "backtest" : "backtests"}`;
}

/** Why the "Clean up" button is off, or null when it can be used. */
export function cleanupDisabledReason(doc: StorageDoc, ticked: ReadonlySet<RemoveGroup>): string | null {
  if (doc.cleanup.state === "running") return "A cleanup is running.";
  const anything = REMOVE_GROUPS.some((g) => groupOf(doc, g).count > 0);
  if (!anything) return "There is nothing to clean up.";
  const t = chosenTotals(doc, ticked);
  if (t.count + t.leftover === 0) return "Tick a group that has something in it.";
  return null;
}

/** "Removed 600 of 4,000" and a 0 to 1 share (null while the plan is still being made). */
export function progressOf(s: CleanupStatus): { text: string; fraction: number | null } {
  const removed = s.removed ?? 0;
  if (s.total === null || s.total === undefined) return { text: "Making the list…", fraction: null };
  if (s.total === 0) return { text: "Nothing to remove.", fraction: 1 };
  return { text: `Removed ${formatCount(removed)} of ${formatCount(s.total)}`, fraction: Math.min(1, removed / s.total) };
}

/** What a finished cleanup says. */
export function resultLine(s: CleanupStatus): string {
  const removed = s.removed ?? 0;
  const freed = formatSize(s.bytes_freed ?? 0);
  if (s.state === "failed") {
    return `The cleanup stopped with an error after removing ${formatCount(removed)} ${removed === 1 ? "backtest" : "backtests"} (${freed}). Nothing else was touched. You can run it again.`;
  }
  const base = `Removed ${formatCount(removed)} ${removed === 1 ? "backtest" : "backtests"} and freed ${freed}.`;
  const failures = s.failures ?? 0;
  return failures > 0 ? `${base} ${formatCount(failures)} could not be removed. They stay and the next cleanup tries again.` : base;
}

/** The honest sentence under the block. */
export const STORAGE_NOTE =
  "Removing backtests frees space inside the lab's storage. A removed backtest cannot be opened again.";

/** What the Backtest page says for a backtest that is gone. */
export const REMOVED_BACKTEST_NOTE = "This backtest is no longer stored. A cleanup or a delete removed it.";

/** What the card says when the server found more to remove than the owner confirmed (it removed nothing). */
export const PLAN_CHANGED_NOTE = "There is more to remove than the figures you confirmed, so nothing was removed. Check the new figures and confirm again.";
