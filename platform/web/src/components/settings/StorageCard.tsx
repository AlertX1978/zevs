"use client";

// Settings -> Storage (Patch D81): how many backtests are stored and how big they are, what a cleanup would remove
// (a checkbox per group, all ticked) and what is kept and why. One button, one confirmation that names the number,
// no typed phrase and no password. The cleanup runs in the background on the server; the block follows it.

import { useState } from "react";
import { ApiError, api } from "@/lib/api";
import { usePoll } from "@/lib/hooks";
import { isEndpointMissing } from "@/lib/forecast";
import {
  KEPT_GROUPS,
  KEPT_TEXT,
  REMOVE_GROUPS,
  REMOVE_TEXT,
  STORAGE_NOTE,
  allTicked,
  chosenGroups,
  chosenTotals,
  cleanupDisabledReason,
  PLAN_CHANGED_NOTE,
  confirmLabel,
  expectedOf,
  formatCount,
  formatSize,
  groupOf,
  isStorageDoc,
  progressOf,
  resultLine,
  toggleGroup,
  type CleanupStatus,
  type RemoveGroup,
  type StorageDoc,
} from "@/lib/storage-cleanup";
import type { MappedError } from "@/lib/settings";
import { useToast } from "@/components/Providers";
import { Alert, Badge, ConfirmDialog, ProgressBar } from "@/components/ui";
import { ErrorNote, SettingsCard, toMapped } from "./common";

export function StorageCard() {
  const toast = useToast();
  const [running, setRunning] = useState(false);
  // while a cleanup runs the block asks every second, otherwise every half minute
  const poll = usePoll<StorageDoc>((signal) => api.get("/storage/backtests", { signal }), running ? 1000 : 30_000, running ? "storage-busy" : "storage");
  const [ticked, setTicked] = useState<Set<RemoveGroup>>(allTicked);
  const [confirming, setConfirming] = useState(false);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<MappedError | null>(null);
  // the last start was refused because there was more to remove than confirmed (cleared when a new start is asked)
  const [changed, setChanged] = useState(false);
  // the status the start answered with, until the next poll shows a newer one
  const [started, setStarted] = useState<{ status: CleanupStatus; base: StorageDoc | null } | null>(null);
  const polled = poll.data && isStorageDoc(poll.data) ? poll.data : null;
  // (only until the next answer of the server replaces it: after an API restart the server says idle and that is the truth)
  const doc: StorageDoc | null = polled ? { ...polled, cleanup: started && started.base === polled ? started.status : polled.cleanup } : null;
  const busy = doc?.cleanup.state === "running";
  if (busy !== running) setRunning(busy);

  if (!doc) {
    return (
      <SettingsCard name="storage" title="Storage" attention={!!poll.error && !isEndpointMissing(poll.error)}>
        <div data-testid="storage-card">
          {poll.error ? (
            isEndpointMissing(poll.error) ? (
              <Alert kind="info">
                <span data-testid="storage-unavailable">The storage cleanup is not available in this API version.</span>
              </Alert>
            ) : (
              <Alert kind="bad">
                <span data-testid="storage-load-error">Could not load the storage figures.</span>{" "}
                <button className="btn sm" onClick={poll.reload}>
                  Try again
                </button>
              </Alert>
            )
          ) : (
            <div className="dim">Loading the storage figures…</div>
          )}
        </div>
      </SettingsCard>
    );
  }

  const reason = cleanupDisabledReason(doc, ticked);
  const totals = chosenTotals(doc, ticked);
  const groups = chosenGroups(doc, ticked);
  const status = doc.cleanup;
  const progress = progressOf(status);

  async function start() {
    if (!doc || starting) return;
    setStarting(true);
    setError(null);
    setChanged(false);
    try {
      const out = await api.post<{ cleanup: CleanupStatus }>("/storage/backtests/cleanup", { groups, expected: expectedOf(doc, groups) });
      setStarted({ status: out.cleanup, base: polled });
      setConfirming(false);
      setRunning(true);
      poll.reload();
    } catch (e) {
      setConfirming(false);
      if (e instanceof ApiError && e.status === 409 && e.code === "plan_changed") {
        setChanged(true);
        poll.reload();
      } else if (e instanceof ApiError && e.status === 409) {
        toast.error(e, "A cleanup is already running");
        poll.reload();
      } else {
        setError(toMapped(e));
      }
    } finally {
      setStarting(false);
    }
  }

  return (
    <SettingsCard
      name="storage"
      title="Storage"
      actions={
        busy ? (
          <Badge kind="warn">
            <span data-testid="storage-badge">cleaning up</span>
          </Badge>
        ) : undefined
      }
    >
      <div className="col gap-12" data-testid="storage-card">
        <p style={{ margin: 0 }} data-testid="storage-totals">
          <b>{formatCount(doc.totals.backtests)}</b> backtests are stored. They take <b>{formatSize(doc.totals.bytes)}</b>.
        </p>

        <div className="col gap-4">
          <div className="lbl">A cleanup would remove</div>
          {REMOVE_GROUPS.map((g) => {
            const info = groupOf(doc, g);
            return (
              <label key={g} className="row" style={{ gap: 8, alignItems: "flex-start" }}>
                <input
                  type="checkbox"
                  data-testid={`storage-tick-${g}`}
                  checked={ticked.has(g)}
                  disabled={busy || starting}
                  onChange={() => setTicked(toggleGroup(ticked, g))}
                />
                <span>
                  <b>{REMOVE_TEXT[g].title}</b>: <span data-testid={`storage-count-${g}`}>{formatCount(info.count)}</span> ({" "}
                  <span data-testid={`storage-size-${g}`}>{formatSize(info.bytes)}</span> )
                  <br />
                  <span className="dim" style={{ fontSize: 12.5 }}>
                    {REMOVE_TEXT[g].why}
                  </span>
                </span>
              </label>
            );
          })}
        </div>

        <div className="col gap-4">
          <div className="lbl">Kept, and why</div>
          {KEPT_GROUPS.map((g) => {
            const info = groupOf(doc, g);
            return (
              <div key={g} data-testid={`storage-kept-${g}`}>
                <b>{KEPT_TEXT[g].title}</b>: {formatCount(info.count)} ({formatSize(info.bytes)})
                <br />
                <span className="dim" style={{ fontSize: 12.5 }}>
                  {KEPT_TEXT[g].why}
                </span>
              </div>
            );
          })}
        </div>

        <p className="dim" style={{ margin: 0, fontSize: 12.5 }} data-testid="storage-note">
          {STORAGE_NOTE}
        </p>

        {busy && (
          <div className="col gap-4" data-testid="storage-progress">
            <ProgressBar value={progress.fraction ?? undefined} indeterminate={progress.fraction === null} />
            <span data-testid="storage-progress-text">{progress.text}</span>
          </div>
        )}
        {!busy && (status.state === "done" || status.state === "failed") && (
          <Alert kind={status.state === "failed" || (status.failures ?? 0) > 0 ? "warn" : "ok"}>
            <span data-testid="storage-result">{resultLine(status)}</span>
          </Alert>
        )}

        {changed && (
          <Alert kind="warn">
            <span data-testid="storage-changed">{PLAN_CHANGED_NOTE}</span>
          </Alert>
        )}
        <ErrorNote error={error} />
        <div className="row wrap" style={{ alignItems: "center" }}>
          <button className="btn danger" data-testid="storage-clean" disabled={reason !== null || starting} onClick={() => setConfirming(true)}>
            Clean up
          </button>
          {reason !== null && (
            <span className="dim" style={{ fontSize: 12.5 }} data-testid="storage-why-off">
              {reason}
            </span>
          )}
        </div>
      </div>

      {confirming && (
        <ConfirmDialog title="Delete backtests?" confirmLabel={confirmLabel(totals.count, totals.leftover)} danger busy={starting} onConfirm={() => void start()} onClose={() => setConfirming(false)}>
          <div className="col gap-8" data-testid="storage-confirm">
            <div>These groups will be removed:</div>
            <ul style={{ margin: 0, paddingLeft: 18 }}>
              {groups.map((g) => (
                <li key={g} data-testid={`storage-confirm-${g}`}>
                  {REMOVE_TEXT[g].title}: {formatCount(groupOf(doc, g).count)} ({formatSize(groupOf(doc, g).bytes)})
                </li>
              ))}
            </ul>
            <div data-testid="storage-confirm-total">
              In all <b>{formatCount(totals.count)}</b> {totals.count === 1 ? "backtest" : "backtests"}
              {totals.leftover > 0 && (
                <>
                  {" "}
                  and <b>{formatCount(totals.leftover)}</b> leftover {totals.leftover === 1 ? "file" : "files"}
                </>
              )}
              , about <b>{formatSize(totals.bytes)}</b>.
            </div>
            <div>
              <b>This cannot be undone.</b> The runs and their messages stay.
            </div>
          </div>
        </ConfirmDialog>
      )}
    </SettingsCard>
  );
}
