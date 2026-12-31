"use client";

import { useRef, useState } from "react";
import { api } from "@/lib/api";
import { fmtInt, fmtUtc } from "@/lib/format";
import { sameSet } from "@/lib/instruments";
import { usePoll } from "@/lib/hooks";
import {
  RESTART_HINT,
  SECOND_INTERVALS,
  checkRetention,
  describeDropped,
  draftFromRows,
  marketRestartInfo,
  sameDraft,
  toggleInterval,
  type IntervalDraft,
  type MappedError,
} from "@/lib/settings";
import type { MarketDataDoc, MarketDataSaveResponse, MarketInstrument, SeriesState } from "@/lib/types";
import { InstrumentPickerDialog } from "@/components/InstrumentPicker";
import { useToast } from "@/components/Providers";
import { Alert, Badge, ConfirmDialog, Field } from "@/components/ui";
import { ErrorNote, PasswordInput, SettingsCard, toMapped } from "./common";
import { RecordingControls } from "./RecordingControls";

const POLL_MS = 10_000;

const STATE_BADGE: Record<SeriesState, "ok" | "warn" | "neutral"> = { recording: "ok", waiting: "warn", off: "neutral" };

function badgeKind(k: "ok" | "warn" | "neutral"): "ok" | "warn" | undefined {
  return k === "neutral" ? undefined : k;
}

/** A row for an instrument that was just added to the list: nothing is recorded for it yet. */
function newRow(instrumentId: string): MarketInstrument {
  return {
    instrument_id: instrumentId,
    source: "recorded",
    intervals: [...SECOND_INTERVALS],
    explicit: false,
    live: { bar_type: "", state: "off", last_bar: null, stream_entries: null, stored: false },
    series: [],
  };
}

function seriesFor(row: MarketInstrument, interval: string) {
  return row.series.find((s) => s.interval === interval);
}

export function MarketDataCard() {
  const toast = useToast();
  const poll = usePoll<MarketDataDoc>((signal) => api.get("/settings/market-data", { signal }), POLL_MS, "market-data");
  const doc = poll.data;
  const [draft, setDraft] = useState<IntervalDraft | null>(null);
  // Patch 1.2: the instruments to record (null = as saved) and the picker dialog
  const [recordDraft, setRecordDraft] = useState<string[] | null>(null);
  const [picking, setPicking] = useState(false);
  const [retention, setRetention] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<MappedError | null>(null);
  const [confirm, setConfirm] = useState(false);
  const [ack, setAck] = useState(false);
  const [password, setPassword] = useState("");
  const pwRef = useRef<HTMLInputElement>(null);

  if (!doc) {
    return (
      <SettingsCard name="market" title="Market data" attention={!!poll.error}>
        {poll.error ? <Alert kind="bad">Could not load the market-data settings.</Alert> : <div className="dim">Loading market data…</div>}
      </SettingsCard>
    );
  }

  const stored = draftFromRows(doc.instruments);
  const current = draft ?? stored;
  const retentionText = retention ?? String(doc.retention.days);
  const retentionCheck = checkRetention(retentionText, doc.retention.min, doc.retention.max);
  // an API older than Patch 1.2 sends no `record`: the rows are then the recorded instruments (.env list)
  const record = doc.record ?? { instruments: doc.instruments.map((r) => r.instrument_id), source: "env" as const, env_default: doc.instruments.map((r) => r.instrument_id), max: 20 };
  const recordStored = record.instruments;
  const recordCurrent = recordDraft ?? recordStored;
  const recordChanged = recordDraft !== null && !sameSet(recordDraft, recordStored);
  const added = recordCurrent.filter((i) => !recordStored.includes(i));
  const removed = recordStored.filter((i) => !recordCurrent.includes(i));
  // the deployed instrument stays streamed (and shown) even when it is not in the list
  const deployed = doc.restart.active_deployment?.instrument_id ?? null;
  const keptForDeployment = deployed !== null && !recordCurrent.includes(deployed) ? deployed : null;
  const rowIds = keptForDeployment ? [...recordCurrent, keptForDeployment] : recordCurrent;
  const rows = rowIds.map((id) => {
    const known = doc.instruments.find((r) => r.instrument_id === id);
    return known ? (id === keptForDeployment ? { ...known, source: "deployment" as const } : known) : newRow(id);
  });
  const intervalsChanged = !sameDraft(current, stored);
  const retentionChanged = retentionCheck.value !== null && retentionCheck.value !== doc.retention.days;
  const dirty = intervalsChanged || retentionChanged || recordChanged;
  const info = marketRestartInfo(intervalsChanged || recordChanged, doc.restart.active_deployment, doc.restart.password_required);
  const noInstruments = rows.length === 0;
  const lowersRetention = retentionCheck.value !== null && retentionCheck.value < doc.retention.days;
  const deletionWarning = lowersRetention
    ? `Second candles older than ${retentionCheck.value} days will be permanently deleted at the next daily retention run.`
    : null;

  function chooseRecorded(ids: string[]) {
    // an added instrument starts with all four intervals on (the default for an unlisted one)
    const next = { ...current };
    for (const id of ids) if (!(id in next)) next[id] = [...SECOND_INTERVALS];
    setDraft(next);
    setRecordDraft(ids);
  }

  function resetForm() {
    setDraft(null);
    setRecordDraft(null);
    setPicking(false);
    setRetention(null);
    setError(null);
    setConfirm(false);
    setAck(false);
    setPassword("");
  }

  function clickSave() {
    if (!dirty || !retentionCheck.value || saving) return;
    setError(null);
    if (info.restart && info.needsAck) {
      setAck(false);
      setPassword("");
      setConfirm(true);
    } else {
      void save();
    }
  }

  async function save() {
    if (retentionCheck.value === null) return;
    setSaving(true);
    setError(null);
    try {
      const r = await api.put<MarketDataSaveResponse>("/settings/market-data", {
        second_intervals: Object.fromEntries(rowIds.map((id) => [id, current[id] ?? [...SECOND_INTERVALS]])),
        retention_days: retentionCheck.value,
        ...(recordChanged ? { record_instruments: recordCurrent } : {}),
        ...(info.needsPassword ? { password } : {}),
        ...(info.needsAck && ack ? { acknowledge_restart: true } : {}),
      });
      resetForm();
      toast.success(r.restart_required ? `Market data saved — the node restarts (${RESTART_HINT})` : "Market data saved");
      if (r.kept_for_deployment && r.kept_for_deployment.length > 0) {
        toast.success(`${r.kept_for_deployment.join(", ")} stays streamed while its deployment runs`);
      }
      poll.reload();
    } catch (e) {
      setError(toMapped(e));
    } finally {
      setPassword("");
      setSaving(false);
    }
  }

  const canConfirm = ack && (!info.needsPassword || password.length > 0);
  const notApplied = !doc.node.applied && doc.node.available && !dirty;

  return (
    <SettingsCard
      name="market"
      title="Market data"
      attention={!!doc.recorder.last_error || doc.pending || notApplied || !doc.node.recording}
      actions={
        <span className="row">
          <Badge kind={doc.node.recording ? "ok" : "warn"}>{doc.node.recording ? "node recording" : "node not recording"}</Badge>
          <Badge kind={doc.recorder.alive ? "ok" : "bad"}>recorder {doc.recorder.alive ? "alive" : "no heartbeat"}</Badge>
        </span>
      }
    >
      <div className="col gap-12">
        <Alert kind="info">
          <b>1-second readings are live only and never stored.</b> The node builds a 1-second reading of every recorded instrument from its trades for the live views; the recorder drops it. Tick the candles
          below to have them stored: they are built from <b>every trade</b> in the window (open, high, low, close, volume), stamped at the window close.
        </Alert>
        {!doc.node.recording && (
          <Alert kind="warn">
            The node is not recording bars, so no second candle is built. {doc.recording ? "Switch recording on below. It takes effect when the node next starts." : "Recording is switched on when the lab is installed."}
          </Alert>
        )}
        {doc.recording && <RecordingControls rec={doc.recording} disabled={doc.pending} onSaved={poll.reload} />}
        {doc.pending && <Alert kind="warn">The platform mode has not been chosen yet; choose it above before changing the market data.</Alert>}
        {notApplied && <Alert kind="warn">The node is still running other intervals than the saved ones (it restarts after a save and may take {RESTART_HINT}).</Alert>}
        {doc.recorder.last_error && <Alert kind="bad">Recorder error: {doc.recorder.last_error}</Alert>}

        <div className="col gap-8" data-testid="recorded-instruments">
          <div className="row wrap" style={{ gap: 8 }}>
            <b>Recorded instruments</b>
            <span className="dim mono" style={{ fontSize: 11.5 }}>{recordCurrent.length}/{record.max}</span>
            <Badge kind={record.source === "settings" ? "info" : undefined}>{record.source === "settings" ? "chosen here" : "from .env (default)"}</Badge>
            <div className="sp" />
            <button className="btn sm" disabled={saving || doc.pending} onClick={() => setPicking(true)}>Add or remove instruments…</button>
            {record.source === "settings" && !sameSet(recordCurrent, record.env_default) && (
              <button className="btn sm" disabled={saving || doc.pending} onClick={() => chooseRecorded(record.env_default)} title="Record the default list of instruments again">
                Use the .env list
              </button>
            )}
          </div>
          <div className="row wrap" style={{ gap: 6 }}>
            {recordCurrent.map((id) => (
              <span key={id} className="chip">
                {id}
                <button aria-label={`Stop recording ${id}`} disabled={saving || doc.pending || recordCurrent.length <= 1} onClick={() => chooseRecorded(recordCurrent.filter((x) => x !== id))}>×</button>
              </span>
            ))}
          </div>
          <p className="dim" style={{ margin: 0, fontSize: 11.5 }}>
            Up to {record.max} instruments, each one trading on Bybit (from the synchronized instrument list). The node streams and records them; saving a change restarts the node. Until you choose a list here, the node records BYBIT_INSTRUMENTS of <code className="mono">.env</code>.
          </p>
          {keptForDeployment && (
            <Alert kind="info">{keptForDeployment} is not in the list but stays streamed and recorded while the active deployment uses it.</Alert>
          )}
        </div>

        <div className="tbl-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th>Instrument</th>
                <th>Live 1-second</th>
                {SECOND_INTERVALS.map((i) => (
                  <th key={i} className="num" title={`Store ${i.replace("-SECOND", " s")} candles`}>
                    {i.replace("-SECOND", " s")}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {noInstruments && (
                <tr>
                  <td colSpan={2 + SECOND_INTERVALS.length} className="empty">
                    The node records no instruments.
                  </td>
                </tr>
              )}
              {rows.map((row) => {
                const enabled = current[row.instrument_id] ?? (row.series.length ? [] : [...SECOND_INTERVALS]);
                return (
                  <tr key={row.instrument_id}>
                    <td>
                      <span className="mono" style={{ fontWeight: 600 }}>
                        {row.instrument_id}
                      </span>
                      {row.source === "deployment" && <div className="dim" style={{ fontSize: 11 }}>instrument of the active deployment</div>}
                    </td>
                    <td>
                      <Badge kind={row.live.state === "live" ? "ok" : row.live.state === "waiting" ? "warn" : undefined}>{row.live.state === "live" ? "live" : row.live.state}</Badge>
                      <div className="dim mono" style={{ fontSize: 11 }}>
                        {row.live.last_bar ? `${fmtUtc(row.live.last_bar, true).slice(11)} UTC` : "no reading yet"} · not stored
                      </div>
                    </td>
                    {SECOND_INTERVALS.map((interval) => {
                      const s = seriesFor(row, interval);
                      const on = enabled.includes(interval);
                      return (
                        <td key={interval} className="num" style={{ verticalAlign: "top" }}>
                          <label className="row" style={{ justifyContent: "flex-end", gap: 6 }}>
                            <input
                              type="checkbox"
                              checked={on}
                              disabled={saving || doc.pending}
                              aria-label={`${row.instrument_id} ${interval}`}
                              onChange={() => setDraft(toggleInterval(current, row.instrument_id, interval))}
                            />
                            {s && <Badge kind={badgeKind(on ? STATE_BADGE[s.state] : "neutral")}>{on ? s.state : "off"}</Badge>}
                          </label>
                          {s && (
                            <div className="dim mono" style={{ fontSize: 11 }} title={`${fmtInt(s.bars_written)} bars written since the recorder started${s.last_bar ? `; last bar ${fmtUtc(s.last_bar, true)} UTC` : ""}`}>
                              {fmtInt(s.bars_written)}{s.last_bar ? ` · ${fmtUtc(s.last_bar, true).slice(11)}` : ""}
                            </div>
                          )}
                        </td>
                      );
                    })}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>

        <p className="dim" style={{ margin: 0, fontSize: 11.5 }}>
          Under each checkbox: bars written since the recorder started · time of the last bar (UTC).
        </p>
        <div className="grid" style={{ alignItems: "start", gridTemplateColumns: "repeat(auto-fit, minmax(min(300px, 100%), 1fr))" }}>
          <Field label="Retention (days)" hint={`${doc.retention.min}–${doc.retention.max}, default ${doc.retention.default}`}>
            <input
              className={`input mono${retentionCheck.message ? " invalid" : ""}`}
              inputMode="numeric"
              autoComplete="off"
              value={retentionText}
              disabled={saving || doc.pending}
              onChange={(e) => setRetention(e.target.value)}
              aria-invalid={retentionCheck.message ? true : undefined}
            />
            {retentionCheck.message && (
              <span className="field-err" role="alert">
                {retentionCheck.message}
              </span>
            )}
          </Field>
          <div className="dim" style={{ fontSize: 12.5 }}>
            Second candles older than this are deleted once a day by the recorder. 1-minute and longer candles are never touched.
            {doc.retention.deleted_rows_total !== null && doc.retention.deleted_rows_total > 0 && <> Deleted so far: {fmtInt(doc.retention.deleted_rows_total)} rows.</>}
          </div>
        </div>

        {dirty && (
          <Alert kind={info.severity === "bad" ? "bad" : info.severity === "warn" || deletionWarning ? "warn" : "info"}>
            <div className="col gap-4">
              {recordChanged && (
                <div>
                  Recorded instruments: {added.length > 0 && <>adds {added.join(", ")}</>}
                  {added.length > 0 && removed.length > 0 && "; "}
                  {removed.length > 0 && <>removes {removed.join(", ")}</>}. The recorder keeps the candles already stored.
                </div>
              )}
              {info.items.map((t) => (
                <div key={t}>{t}</div>
              ))}
              {deletionWarning && <div><b>{deletionWarning}</b></div>}
            </div>
          </Alert>
        )}
        <ErrorNote error={confirm ? null : error} />
        <div className="row wrap">
          <button className="btn primary" disabled={!dirty || !retentionCheck.value || saving || doc.pending} onClick={clickSave}>
            {saving && !confirm && <span className="spinner" />}
            Save
          </button>
          {dirty && (
            <button className="btn" disabled={saving} onClick={resetForm}>
              Revert
            </button>
          )}
        </div>

        <dl className="kv">
          <dt>Not stored by the recorder</dt>
          <dd className="mono">{describeDropped(doc.recorder.dropped_by_reason)}</dd>
          <dt>Edge cases</dt>
          <dd>
            A window without trades gives a flat candle (volume 0); the partial candle after a node restart is skipped.
          </dd>
        </dl>
      </div>

      {picking && (
        <InstrumentPickerDialog
          title="Recorded instruments"
          mode="multi"
          max={record.max}
          label="Recorded instruments"
          value={recordCurrent}
          onChange={(ids) => ids.length > 0 && chooseRecorded(ids)}
          onClose={() => setPicking(false)}
        />
      )}
      {confirm && (
        <ConfirmDialog
          title="Restart the node to apply the new intervals"
          danger={info.severity === "bad"}
          confirmLabel="Save and restart the node"
          busy={saving}
          disabled={!canConfirm}
          onClose={() => !saving && setConfirm(false)}
          onConfirm={() => void save()}
        >
          <div className="col gap-12">
            <ul style={{ margin: 0, paddingLeft: 18 }}>
              {info.items.map((t) => (
                <li key={t}>{t}</li>
              ))}
            </ul>
            {info.needsPassword && <PasswordInput value={password} onChange={setPassword} inputRef={pwRef} disabled={saving} error={error?.kind === "password" ? error.message : null} />}
            <label className="row" style={{ gap: 8 }}>
              <input type="checkbox" checked={ack} disabled={saving} onChange={(e) => setAck(e.target.checked)} />I understand that the node restarts and the active deployment is interrupted meanwhile.
            </label>
            <ErrorNote error={error?.kind === "password" ? null : error} />
          </div>
        </ConfirmDialog>
      )}
    </SettingsCard>
  );
}
