// Patch D72: the one plain line the dashboard adds to its status when the Monitor's open positions and the node's own
// account disagree for more than a short time (or the start of the paper run could not be read). It is `status.monitor_note`:
// absent when there is nothing to say. Anything that is not a non-empty text gives no line, never an error.

export const MONITOR_NOTE_MAX = 400;

export function parseMonitorNote(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const text = raw.trim();
  return text.length > 0 ? text.slice(0, MONITOR_NOTE_MAX) : null;
}
