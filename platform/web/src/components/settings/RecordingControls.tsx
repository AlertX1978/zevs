"use client";

import { useState } from "react";
import { api } from "@/lib/api";
import { useToast } from "@/components/Providers";
import { Alert, Badge } from "@/components/ui";
import { ErrorNote, toMapped } from "./common";
import type { MappedError } from "@/lib/settings";
import { recordingChanges, recordingDraftOf, recordingLines, sameRecording, type RecordingDraft } from "@/lib/recording";
import type { MarketRecording, MarketRecordingSaveResponse } from "@/lib/types";

/**
 * Patch D73: live candle recording (it used to be set in the .env file). The node reads these when it starts: saving never restarts it, and the card says what is saved and what
 * the node runs now.
 */
export function RecordingControls({ rec, disabled, onSaved }: { rec: MarketRecording; disabled: boolean; onSaved: () => void }) {
  const toast = useToast();
  const [draft, setDraft] = useState<RecordingDraft | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<MappedError | null>(null);
  const shown = draft ?? recordingDraftOf(rec);
  const dirty = draft !== null && !sameRecording(draft, recordingDraftOf(rec));
  const lines = recordingLines(rec);
  const anyStored = Object.values(rec.stored).some((v) => v !== null);

  async function save(body: Record<string, unknown>, done: string) {
    setSaving(true);
    setError(null);
    try {
      await api.put<MarketRecordingSaveResponse>("/settings/market-data/recording", body);
      setDraft(null);
      toast.success(done);
      onSaved();
    } catch (e) {
      setError(toMapped(e));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="col gap-8" data-testid="recording-controls">
      <div className="row wrap" style={{ gap: 8 }}>
        <b>Live candle recording</b>
        <Badge kind={rec.running?.enabled ? "ok" : "warn"}>{rec.running ? (rec.running.enabled ? "node recording" : "node not recording") : "node state unknown"}</Badge>
        {anyStored ? <Badge kind="info">set here</Badge> : <Badge>default (not changed here)</Badge>}
      </div>
      <p className="dim" style={{ margin: 0, fontSize: 11.5 }}>
        The node records the completed candles of the instruments below and builds the second candles from them. The recorder stores them. A change is saved at once and
        takes effect when the node next starts; saving never restarts the node.
      </p>
      {rec.problems.length > 0 && (
        <Alert kind="warn">
          <div data-testid="recording-problems">A saved recording value is not valid and is ignored (the default counts instead): {rec.problems.join("; ")}</div>
        </Alert>
      )}
      {rec.pending && (
        <Alert kind="info">
          <div data-testid="recording-pending">
            This applies when the node next starts. {lines.map((t) => (
              <span key={t}>{t} </span>
            ))}
          </div>
        </Alert>
      )}
      <div className="row wrap" style={{ gap: 16, alignItems: "center" }}>
        <label className="row" style={{ gap: 6 }}>
          <input
            type="checkbox"
            data-testid="recording-enabled"
            checked={shown.enabled}
            disabled={disabled || saving}
            onChange={(e) => setDraft({ ...shown, enabled: e.target.checked })}
          />
          Record live candles
        </label>
        <label className="row" style={{ gap: 6 }}>
          Candle size
          <select
            className="input mono"
            data-testid="recording-spec"
            value={shown.bar_spec}
            disabled={disabled || saving || !shown.enabled}
            onChange={(e) => setDraft({ ...shown, bar_spec: e.target.value })}
          >
            {(rec.bar_specs.includes(shown.bar_spec) ? rec.bar_specs : [shown.bar_spec, ...rec.bar_specs]).map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        </label>
        <label className="row" style={{ gap: 6 }}>
          <input
            type="checkbox"
            data-testid="recording-second"
            checked={shown.second_bars}
            disabled={disabled || saving || !shown.enabled}
            onChange={(e) => setDraft({ ...shown, second_bars: e.target.checked })}
          />
          Build second candles
        </label>
      </div>
      <ErrorNote error={error} />
      <div className="row wrap">
        <button
          className="btn"
          data-testid="recording-save"
          disabled={!dirty || disabled || saving}
          onClick={() => void save(recordingChanges(shown, rec), "Recording saved. It applies when the node next starts.")}
        >
          {saving && <span className="spinner" />}
          Save recording
        </button>
        {dirty && (
          <button className="btn" disabled={saving} onClick={() => setDraft(null)}>
            Revert
          </button>
        )}
        {anyStored && (
          <button
            className="btn"
            data-testid="recording-reset"
            disabled={disabled || saving}
            onClick={() => void save({ reset: true }, "Recording is back to the default. It applies when the node next starts.")}
            title="Forget what is saved here and use the default again"
          >
            Use the default
          </button>
        )}
      </div>
    </div>
  );
}
