"use client";

// Settings -> Kronos forecasts (Patch 5.3): how often a Kronos forecast block refreshes its forecast, per
// bar interval (blocks that leave "Every N bars" empty use these values), and the status of the optional
// forecaster service. No password and no restart: it applies to new deployments and to the next backtest.

import { useState } from "react";
import { api } from "@/lib/api";
import { usePoll } from "@/lib/hooks";
import {
  buildPutBody,
  defaultsDraft,
  describeEngine,
  describeForecaster,
  differsFromDefault,
  draftFromDoc,
  draftProblems,
  intervalLabel,
  isDraftDirty,
  isEndpointMissing,
} from "@/lib/forecast";
import type { MappedError } from "@/lib/settings";
import type { ForecastDoc } from "@/lib/types";
import { useToast } from "@/components/Providers";
import { Alert, Badge } from "@/components/ui";
import { ErrorNote, SettingsCard, toMapped } from "./common";

export function ForecastCard() {
  const toast = useToast();
  const poll = usePoll<ForecastDoc>((signal) => api.get("/settings/forecast", { signal }), null, "forecast");
  // the document the last save returned (newer than the first GET)
  const [saved, setSaved] = useState<ForecastDoc | null>(null);
  const [draft, setDraft] = useState<Record<string, string> | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<MappedError | null>(null);
  // the forecaster status keeps following the poll after a save; the values are those of the last save
  const doc: ForecastDoc | null = saved ? { ...saved, forecaster: poll.data?.forecaster ?? saved.forecaster } : poll.data;

  if (!doc) {
    return (
      <SettingsCard name="forecast" title="Kronos forecasts" attention={!!poll.error && !isEndpointMissing(poll.error)}>
        <div data-testid="forecast-card">
          {poll.error ? (
            isEndpointMissing(poll.error) ? (
              <Alert kind="info">
                <span data-testid="forecast-unavailable">Kronos forecast settings are not available in this API version.</span>
              </Alert>
            ) : (
              <Alert kind="bad">
                <span data-testid="forecast-load-error">Could not load the Kronos forecast settings.</span>{" "}
                <button className="btn sm" onClick={poll.reload}>
                  Try again
                </button>
              </Alert>
            )
          ) : (
            <div className="dim">Loading Kronos forecast settings…</div>
          )}
        </div>
      </SettingsCard>
    );
  }

  const current = draft ?? draftFromDoc(doc);
  const problems = draftProblems(doc, current);
  const invalid = Object.keys(problems).length > 0;
  const dirty = isDraftDirty(doc, current);
  const atDefaults = doc.intervals.every((i) => current[i] === String(doc.defaults[i]));
  const status = describeForecaster(doc.forecaster);
  const engine = describeEngine(doc.engine);

  async function save() {
    if (!doc) return;
    const body = buildPutBody(doc, current);
    if (!body || saving) return;
    setSaving(true);
    setError(null);
    try {
      const next = await api.put<ForecastDoc>("/settings/forecast", body);
      setSaved(next);
      setDraft(null);
      toast.success("Kronos forecast settings saved");
    } catch (e) {
      setError(toMapped(e));
    } finally {
      setSaving(false);
    }
  }

  return (
    <SettingsCard
      name="forecast"
      title="Kronos forecasts"
      actions={
        <Badge kind={status.kind === "neutral" ? undefined : status.kind}>
          <span data-testid="forecast-badge">{status.kind === "ok" ? "forecaster reachable" : status.kind === "warn" ? "forecaster not reachable" : "forecaster off"}</span>
        </Badge>
      }
    >
      <div className="col gap-12" data-testid="forecast-card">
        <p className="dim" style={{ margin: 0, fontSize: 12.5 }} data-testid="forecast-explain">
          Kronos blocks that leave &lsquo;Every N bars&rsquo; empty use these values. A forecast is refreshed every N bars and held in between; a larger N is cheaper. A running strategy keeps the value it
          started with until it is redeployed; a backtest uses the value saved here when it starts.
        </p>

        <Alert kind={status.kind === "warn" ? "warn" : "info"}>
          <div className="col gap-4" data-testid="forecast-status">
            <div>
              <b>{status.headline}.</b>
              {status.detail ? <> {status.detail}</> : null}
            </div>
            {status.model && (
              <div className="dim mono" style={{ fontSize: 11.5 }} data-testid="forecast-model">
                model {status.model}
              </div>
            )}
            {engine && (
              <div data-testid="forecast-engine">
                <b>{engine.headline}.</b>
                {engine.detail ? <> {engine.detail}</> : null}
              </div>
            )}
            <div className="dim" style={{ fontSize: 11.5 }}>
              The forecaster runs as its own service and starts with the lab by itself. If it is off, the lab is still starting or the forecaster is down.
            </div>
          </div>
        </Alert>

        <div className="tbl-wrap">
          <table className="tbl" data-testid="forecast-table">
            <thead>
              <tr>
                <th>Bar interval</th>
                <th className="num">Every N bars</th>
                <th>Built-in default</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {doc.intervals.map((interval) => {
                const text = current[interval] ?? "";
                const problem = problems[interval];
                const custom = differsFromDefault(doc, interval, text);
                return (
                  <tr key={interval} data-testid={`forecast-row-${interval}`}>
                    <td>
                      <span style={{ fontWeight: 600 }}>{intervalLabel(interval)}</span>{" "}
                      <span className="dim mono" style={{ fontSize: 11 }}>
                        {interval}
                      </span>
                    </td>
                    <td className="num" style={{ verticalAlign: "top" }}>
                      <input
                        className={`input mono${problem ? " invalid" : ""}`}
                        style={{ width: 90, textAlign: "right" }}
                        inputMode="numeric"
                        autoComplete="off"
                        aria-label={`Every N bars on ${intervalLabel(interval)}`}
                        data-testid={`forecast-input-${interval}`}
                        value={text}
                        disabled={saving}
                        aria-invalid={problem ? true : undefined}
                        onChange={(e) => setDraft({ ...current, [interval]: e.target.value })}
                      />
                      {problem && (
                        <span className="field-err" role="alert" data-testid={`forecast-error-${interval}`}>
                          {problem}
                        </span>
                      )}
                    </td>
                    <td className="dim mono" data-testid={`forecast-default-${interval}`}>
                      default {doc.defaults[interval]}
                    </td>
                    <td>{custom && <Badge kind="info"><span data-testid={`forecast-custom-${interval}`}>changed</span></Badge>}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        <span className="dim" style={{ fontSize: 11.5 }}>
          Whole numbers from {doc.min} to {doc.max}. A value equal to the built-in default is stored as &ldquo;default&rdquo;.
        </span>

        <ErrorNote error={error} />
        <div className="row wrap">
          <button className="btn primary" data-testid="forecast-save" disabled={!dirty || invalid || saving} onClick={() => void save()}>
            {saving && <span className="spinner" />}
            Save
          </button>
          <button className="btn" data-testid="forecast-reset" disabled={saving || atDefaults} onClick={() => setDraft(defaultsDraft(doc))}>
            Reset to defaults
          </button>
          {dirty && (
            <button className="btn" data-testid="forecast-revert" disabled={saving} onClick={() => setDraft(null)}>
              Revert
            </button>
          )}
        </div>
      </div>
    </SettingsCard>
  );
}
