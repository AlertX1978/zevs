"use client";

import Link from "next/link";
import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { api } from "@/lib/api";
import {
  ENGINE_LABEL,
  engineBlockers,
  engineConsequences,
  engineDialogReady,
  engineErrorTitle,
  engineProgress,
  sourceText,
} from "@/lib/engine-switch";
import { RESTART_HINT, type MappedError } from "@/lib/settings";
import type { EngineId, EngineInfo, EngineSwitchResponse, SettingsDoc } from "@/lib/types";
import { usePlatformStatus, useToast } from "@/components/Providers";
import { Alert, Badge, Field, Modal } from "@/components/ui";
import { ErrorNote, PasswordInput, SettingsCard, toMapped } from "./common";

const ENGINES: EngineId[] = ["single", "multi"];

// ------------------------------------------------------------------- dialog

function EngineDialog({ info, onClose, onDone }: { info: EngineInfo; onClose: () => void; onDone: (r: EngineSwitchResponse) => void }) {
  const formId = useId();
  const pwRef = useRef<HTMLInputElement>(null);
  const wordRef = useRef<HTMLInputElement>(null);
  const [password, setPassword] = useState("");
  const [word, setWord] = useState("");
  const [understood, setUnderstood] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<MappedError | null>(null);

  const target = info.target;
  const mainnet = info.password_required;
  const ready = engineDialogReady({ info, password, word, understood });

  useEffect(() => {
    (mainnet ? pwRef : wordRef).current?.focus();
  }, [mainnet]);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!ready || busy) return;
    setBusy(true);
    setError(null);
    try {
      const body = {
        engine: target,
        ...(info.password_required ? { password } : {}),
        ...(info.confirm_word ? { confirm_word: word } : {}),
      };
      const r = await api.put<EngineSwitchResponse>("/settings/engine", body);
      setPassword("");
      setWord("");
      onDone(r);
    } catch (err) {
      const mapped = toMapped(err);
      setError(mapped);
      setPassword("");
      setBusy(false);
      if (mapped.kind === "password") pwRef.current?.focus();
    }
  }

  const title = mainnet ? `⚠ Switch the deployment engine to ${ENGINE_LABEL[target]} — MAINNET` : `Switch the deployment engine to ${ENGINE_LABEL[target]}`;
  return (
    <Modal
      title={title}
      danger={mainnet}
      dismissible={!busy}
      onClose={() => !busy && onClose()}
      footer={
        <>
          <button type="button" className="btn" disabled={busy} onClick={onClose}>
            Cancel
          </button>
          <button type="submit" form={formId} className={`btn ${mainnet ? "danger" : "primary"}`} disabled={busy || !ready}>
            {busy && <span className="spinner" />}
            Switch to {ENGINE_LABEL[target]}
          </button>
        </>
      }
    >
      <form id={formId} className="col gap-12" onSubmit={submit} data-testid="engine-dialog">
        <div className="row wrap">
          <Badge big>{ENGINE_LABEL[info.selected]}</Badge>
          <span className="dim">→</span>
          <Badge big kind="warn">
            {ENGINE_LABEL[target]}
          </Badge>
        </div>
        <Alert kind={mainnet ? "bad" : "warn"}>
          <b>What happens:</b>
          <ul>
            {engineConsequences(info).map((it) => (
              <li key={it}>{it}</li>
            ))}
          </ul>
        </Alert>
        {mainnet && (
          <Alert kind="bad">
            <b>The mode is mainnet (or a mainnet deployment is active).</b> {info.confirm_word ? `Enter your password and type ${info.confirm_word} to confirm.` : "Enter your password to confirm."}
          </Alert>
        )}
        {info.password_required && (
          <PasswordInput value={password} onChange={setPassword} inputRef={pwRef} disabled={busy} error={error?.kind === "password" ? error.message : null} />
        )}
        {info.confirm_word && (
          <Field label={`Type ${info.confirm_word}`}>
            <input
              ref={wordRef}
              className={`input mono${word && word !== info.confirm_word ? " invalid" : ""}`}
              autoComplete="off"
              autoCapitalize="off"
              spellCheck={false}
              value={word}
              disabled={busy}
              placeholder={info.confirm_word}
              onChange={(e) => setWord(e.target.value)}
            />
          </Field>
        )}
        <label className="check">
          <input type="checkbox" checked={understood} disabled={busy} onChange={(e) => setUnderstood(e.target.checked)} />I understand that the strategy id changes and that the node restarts.
        </label>
        {error && error.kind !== "password" && <ErrorNote error={{ ...error, message: [engineErrorTitle(error.code), error.message].filter(Boolean).join(" ") }} />}
      </form>
    </Modal>
  );
}

// -------------------------------------------------------------------- card

function ProgressRow({ info, stalled }: { info: EngineInfo; stalled: boolean }) {
  const p = engineProgress(info, stalled);
  switch (p) {
    case "applied":
      return <Badge kind="ok">applied: the node runs {ENGINE_LABEL[info.selected]}</Badge>;
    case "switching":
      return (
        <Badge kind="warn">
          <span className="spinner" /> switching… the node reports {info.running ? ENGINE_LABEL[info.running] : "nothing"}
          {info.node_state && info.node_state !== "running" ? ` (${info.node_state})` : ""}, restarting into {ENGINE_LABEL[info.selected]} ({RESTART_HINT})
        </Badge>
      );
    case "stalled":
      return <Badge kind="bad">the node did not report {ENGINE_LABEL[info.selected]} after 2 min - check the node</Badge>;
    case "node_unavailable":
      return <Badge kind="warn">node status unavailable</Badge>;
    case "node_error":
      return <Badge kind="bad">the node reports an error (state {info.node_state ?? "unknown"})</Badge>;
  }
}

export function EngineCard({ settings }: { settings: SettingsDoc }) {
  const { refresh, refreshSettings, switchStalled } = usePlatformStatus();
  const toast = useToast();
  const [open, setOpen] = useState(false);
  const [result, setResult] = useState<EngineSwitchResponse | null>(null);
  const info = settings.engine;
  if (!info) {
    return (
      <SettingsCard name="engine" title="Deployment engine">
        <Alert kind="info">This platform API predates the engine switch (Patch D25); rebuild platform-api to use it.</Alert>
      </SettingsCard>
    );
  }
  const blockers = engineBlockers(info);
  const switching = info.phase === "switching";
  const target = info.target;
  const canOpen = !info.locked && !switching && info.node_available && info.can_switch;

  return (
    <SettingsCard
      name="engine"
      title="Deployment engine"
      attention={(!info.can_switch && !info.locked && info.problems.length > 0) || !!info.note || ["stalled", "node_error"].includes(engineProgress(info, switchStalled && switching))}
      actions={<span data-testid="engine-current"><Badge kind={info.selected === "multi" ? "ok" : undefined}>{ENGINE_LABEL[info.selected]}</Badge></span>}>
      <div className="col gap-12">
        <p className="dim" style={{ margin: 0 }}>
          The engine decides how many strategies the trading node runs. The choice is saved with the platform settings and wins over <code className="mono">DEPLOYMENT_ENGINE</code> in <code className="mono">.env</code>, which is only the default while nothing is saved here.
        </p>

        <div className="mode-grid" role="group" aria-label="Deployment engine">
          {ENGINES.map((id) => {
            const selected = info.selected === id;
            const running = info.running === id;
            return (
              <button
                key={id}
                type="button"
                data-testid={`engine-opt-${id}`}
                className={`mode-opt${selected ? " on" : ""}`}
                aria-pressed={selected}
                disabled={!selected && !canOpen}
                onClick={() => {
                  if (!selected && canOpen) setOpen(true);
                }}
              >
                <span className="t">{ENGINE_LABEL[id]}</span>
                <span className="tags">
                  {selected && <Badge kind="warn">selected</Badge>}
                  {running && <Badge kind="ok">node running this</Badge>}
                </span>
                <span className="dim" style={{ fontSize: 12.5 }}>
                  {info.meanings[id]}
                </span>
                {!selected && canOpen && <span style={{ fontSize: 12, color: "var(--amber-hi)", fontWeight: 600 }}>Switch to {ENGINE_LABEL[id]}…</span>}
              </button>
            );
          })}
        </div>

        <dl className="kv">
          <dt>Selected</dt>
          <dd>
            <b>{ENGINE_LABEL[info.selected]}</b> <span className="dim">— {sourceText(info)}</span>
          </dd>
          <dt>Node reports</dt>
          <dd>
            <b data-testid="engine-running">{info.running ? ENGINE_LABEL[info.running] : "unknown (the node is not publishing status)"}</b>
          </dd>
          <dt>Status</dt>
          <dd data-testid="engine-progress">
            <ProgressRow info={info} stalled={switchStalled && switching} />
          </dd>
        </dl>

        <div className="col gap-4">
          <div className="field">
            <span className="lbl">Before switching to {ENGINE_LABEL[target]}</span>
          </div>
          <ul className="engine-blockers" data-testid="engine-blockers" style={{ margin: 0, paddingLeft: 18 }}>
            {blockers.map((b) => (
              <li key={b.id} data-testid={`engine-blocker-${b.id}`} data-ok={b.ok}>
                {b.ok ? "✓" : "✗"} <b>{b.label}:</b> {b.detail}
              </li>
            ))}
          </ul>
          {!info.can_switch && !info.locked && info.problems.length > 0 && (
            <Alert kind="warn">
              <span data-testid="engine-problems">
                <b>Cannot switch yet.</b>
                <ul>
                  {info.problems.map((p) => (
                    <li key={p.code}>{p.message}</li>
                  ))}
                </ul>
              </span>
              <Link href="/deploy">Open Deploy →</Link>
            </Alert>
          )}
        </div>

        {info.locked && (
          <Alert kind="info">
            <b>Engine locked.</b> <code className="mono">DEPLOYMENT_ENGINE_FROM_ENV=true</code> in <code className="mono">.env</code> makes the .env value ({info.env_default}) the only source, so it cannot be switched here.
          </Alert>
        )}
        {info.note && (
          <Alert kind="warn">
            <b>Note:</b> {info.note}
          </Alert>
        )}
        {result && (
          <Alert kind="ok">
            <div data-testid="engine-result">
              <b>{result.changed ? `Engine switched: ${result.previous ? ENGINE_LABEL[result.previous] + " → " : ""}${ENGINE_LABEL[result.engine]}.` : `The engine was already ${ENGINE_LABEL[result.engine]}; nothing changed.`}</b>{" "}
              {result.changed && (result.note ? result.note.charAt(0).toUpperCase() + result.note.slice(1) : `The node restarts into the new engine (${RESTART_HINT}).`)}
              {(result.notes ?? []).map((n) => (
                <div key={n} style={{ marginTop: 4 }}>
                  {n}
                </div>
              ))}
              {(result.mainnet_paused ?? []).length > 0 && <div style={{ marginTop: 4 }}>A mainnet deployment comes back paused: resume it on the Deploy page.</div>}
            </div>
            <div style={{ marginTop: 6 }}>
              <button className="btn sm" onClick={() => setResult(null)}>
                Dismiss
              </button>
            </div>
          </Alert>
        )}

        <div className="row">
          <button type="button" className="btn primary" data-testid="engine-switch-btn" disabled={!canOpen} onClick={() => setOpen(true)}>
            Switch to {ENGINE_LABEL[target]}…
          </button>
        </div>
      </div>

      {open && (
        <EngineDialog
          info={info}
          onClose={() => setOpen(false)}
          onDone={(r) => {
            setOpen(false);
            setResult(r);
            toast.success(r.changed ? `Deployment engine switched to ${ENGINE_LABEL[r.engine]}` : "Engine unchanged");
            refreshSettings();
            refresh();
          }}
        />
      )}
    </SettingsCard>
  );
}
