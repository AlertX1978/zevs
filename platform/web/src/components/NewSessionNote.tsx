"use client";

import { useNow } from "@/lib/hooks";
import { newSessionLine, type PaperSessionInfo } from "@/lib/ledger";

/**
 * Patch D53: one plain line above a live block that starts empty with every new paper session (events, orders, position
 * history, P&L per strategy): a new session began at HH:MM (and why), and the earlier history is in Strategy ledger and
 * Previous paper sessions. Shown while the session is new or the block is empty; nothing outside paper mode. Patch D57:
 * Position history and Orders list the earlier sessions themselves (`below`), and say so.
 */
export function NewSessionNote({ session, empty, below }: { session: PaperSessionInfo | null; empty: boolean; below?: string }) {
  const nowMs = useNow(30_000);
  const line = newSessionLine(session, nowMs / 1000, empty, below);
  if (!line) return null;
  return (
    <div className="dim" style={{ padding: "8px 14px", fontSize: 12 }} data-testid="new-session-note">
      {line}
    </div>
  );
}
