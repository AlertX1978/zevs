"use client";

import { deadBlocksCount, warmupText, type DeadBlock } from "@/lib/deadblocks";
import { Alert, Modal } from "../ui";

/** Patch 6.1b: the strategy has blocks that feed no action. Never blocks the run: "Run anyway" is today's behaviour. */
export function DeadBlocksDialog({
  blocks,
  warmup,
  busy,
  onRemoveAndRun,
  onRunAnyway,
  onCancel,
}: {
  blocks: DeadBlock[];
  warmup?: { from: number; to: number } | null;
  busy?: boolean;
  onRemoveAndRun: () => void;
  onRunAnyway: () => void;
  onCancel: () => void;
}) {
  return (
    <Modal
      title="Unconnected blocks"
      onClose={onCancel}
      footer={
        <>
          <button className="btn" onClick={onCancel} disabled={busy}>
            Cancel
          </button>
          <button className="btn" onClick={onRunAnyway} disabled={busy}>
            Run anyway
          </button>
          <button className="btn primary" onClick={onRemoveAndRun} disabled={busy}>
            {busy && <span className="spinner" />}
            Remove them and run
          </button>
        </>
      }
    >
      <div data-testid="dead-blocks-dialog">
        <p style={{ marginTop: 0 }}>
          {deadBlocksCount(blocks.length)} not connected to any action and {blocks.length === 1 ? "is" : "are"} ignored:
        </p>
        <ul data-testid="dead-blocks-list" style={{ margin: "6px 0", paddingLeft: 18 }}>
          {blocks.map((b) => (
            <li key={b.id}>{b.label}</li>
          ))}
        </ul>
        {warmup && (
          <Alert kind="warn">
            <div data-testid="dead-blocks-warmup">{warmupText(warmup)}</div>
          </Alert>
        )}
        <div className="dim">
          &quot;Remove them and run&quot; saves a new version of the strategy without them (the old version stays) and runs that one. The new version becomes the strategy&apos;s current version.
        </div>
      </div>
    </Modal>
  );
}
