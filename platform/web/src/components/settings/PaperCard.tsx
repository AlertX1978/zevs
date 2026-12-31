"use client";

import { useState } from "react";
import { api } from "@/lib/api";
import { fmtNum, pnlClass, timeAgo } from "@/lib/format";
import { checkPaperInputs, type MappedError } from "@/lib/settings";
import type { PaperAccount, PaperResetResponse, SettingsDoc } from "@/lib/types";
import { usePlatformStatus, useToast } from "@/components/Providers";
import { Alert, Badge, ConfirmDialog, Field, Stat } from "@/components/ui";
import { ErrorNote, SettingsCard, toMapped } from "./common";

const num = (v: string | null | undefined): number | null => {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
};

function AccountView({ account, currency }: { account: PaperAccount; currency: string }) {
  const unreal = num(account.unrealized);
  return (
    <div className="col gap-12">
      <div className="row wrap">
        <Badge kind={account.source === "live" ? "ok" : "info"}>{account.source === "live" ? "live (running node)" : "stored (last saved state)"}</Badge>
        {account.stale && <Badge kind="warn">stale</Badge>}
        {!account.epoch_matches && <Badge kind="warn">epoch mismatch</Badge>}
        <span className="dim mono" style={{ fontSize: 11.5 }}>
          updated {timeAgo(account.updated_at)}
        </span>
      </div>
      {!account.epoch_matches && (
        <Alert kind="warn">This snapshot belongs to a different paper-account epoch than the one the node runs (a reset or a restart is in progress). Numbers may be outdated until the node reports again.</Alert>
      )}
      <div className="grid" style={{ gap: 10, gridTemplateColumns: "repeat(auto-fit, minmax(130px, 1fr))" }}>
        <Stat label={`Equity (${currency})`} value={fmtNum(num(account.equity))} />
        <Stat label={`Balance (${currency})`} value={fmtNum(num(account.balance))} />
        <Stat label={`Unrealized PnL (${currency})`} value={fmtNum(unreal)} tone={pnlClass(unreal) as "pos" | "neg" | ""} />
      </div>
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr>
              <th>Instrument</th>
              <th>Side</th>
              <th className="num">Qty</th>
              <th className="num">Entry</th>
              <th className="num">Last</th>
              <th className="num">uPnL</th>
            </tr>
          </thead>
          <tbody>
            {account.positions.length === 0 && (
              <tr>
                <td colSpan={6} className="empty">
                  No open paper positions.
                </td>
              </tr>
            )}
            {account.positions.map((p) => (
              <tr key={`${p.instrument_id}:${p.side}`}>
                <td className="mono">{p.instrument_id}</td>
                <td className={`side-${p.side.toLowerCase()}`}>{p.side}</td>
                <td className="num">{p.quantity}</td>
                <td className="num">{p.avg_px_open ?? "—"}</td>
                <td className="num">{p.last_px ?? "—"}</td>
                <td className={`num ${pnlClass(num(p.unrealized))}`}>{p.unrealized ?? "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export function PaperCard({ settings }: { settings: SettingsDoc }) {
  const { refreshSettings, refresh } = usePlatformStatus();
  const toast = useToast();
  const p = settings.paper;
  // pristine = null: the fields follow the server; once the user types they keep their own text
  const [draft, setDraft] = useState<{ balance: string; leverage: string } | null>(null);
  const balance = draft?.balance ?? String(p.starting_balance);
  const leverage = draft?.leverage ?? String(p.leverage);
  const check = checkPaperInputs(balance, leverage, p.limits);
  const dirty = draft !== null && (Number(draft.balance) !== p.starting_balance || Number(draft.leverage) !== p.leverage);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<MappedError | null>(null);
  const [resetOpen, setResetOpen] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [resetErr, setResetErr] = useState<MappedError | null>(null);
  const demoActive = settings.mode.selected === "demo";

  async function save() {
    if (!check.valid || saving) return;
    setSaving(true);
    setError(null);
    try {
      await api.put("/settings/paper", { starting_balance: check.balance, leverage: check.leverage });
      setDraft(null);
      toast.success("Paper account settings saved (they apply on the next reset)");
      refreshSettings();
    } catch (e) {
      setError(toMapped(e));
    } finally {
      setSaving(false);
    }
  }

  async function reset() {
    setResetting(true);
    setResetErr(null);
    try {
      const r = await api.post<PaperResetResponse>("/settings/paper/reset");
      setResetOpen(false);
      toast.success(r.node_restarts ? "Paper account reset — the node restarts" : "Paper account reset");
      refreshSettings();
      refresh();
    } catch (e) {
      setResetErr(toMapped(e));
    } finally {
      setResetting(false);
    }
  }

  const rw = p.running_with;
  return (
    <SettingsCard name="paper" title="Demo (paper) account" attention={!!p.account && !p.account.epoch_matches} actions={demoActive ? <Badge kind="info">selected mode</Badge> : <Badge>not the selected mode</Badge>}>
      <div className="col gap-12">
        <div className="grid" style={{ alignItems: "start", gridTemplateColumns: "repeat(auto-fit, minmax(min(340px, 100%), 1fr))" }}>
          <div className="col gap-12">
            <div className="grid c2" style={{ gap: 10 }}>
              <Field label={`Starting balance (${p.currency})`} hint={`${p.limits.min_balance}–${p.limits.max_balance.toLocaleString("en-US")}`}>
                <input
                  className={`input mono${check.balanceMessage ? " invalid" : ""}`}
                  inputMode="decimal"
                  autoComplete="off"
                  value={balance}
                  onChange={(e) => setDraft({ balance: e.target.value, leverage })}
                  aria-invalid={check.balanceMessage ? true : undefined}
                />
              </Field>
              <Field label="Leverage (×)" hint={`1–${p.limits.max_leverage}`}>
                <input
                  className={`input mono${check.leverageMessage ? " invalid" : ""}`}
                  inputMode="numeric"
                  autoComplete="off"
                  value={leverage}
                  onChange={(e) => setDraft({ balance, leverage: e.target.value })}
                  aria-invalid={check.leverageMessage ? true : undefined}
                />
              </Field>
            </div>
            {(check.balanceMessage || check.leverageMessage) && (
              <div className="field-err" role="alert">
                {check.balanceMessage} {check.leverageMessage}
              </div>
            )}
            <Alert kind="info">
              <b>Saving only stores these values.</b> They apply when the paper account is created or <b>reset</b>; they never change a running account and do not restart the node.
            </Alert>
            <ErrorNote error={error} />
            <div className="row wrap">
              <button className="btn primary" disabled={!check.valid || !dirty || saving} onClick={save}>
                {saving && <span className="spinner" />}
                Save
              </button>
              {draft && (
                <button className="btn" disabled={saving} onClick={() => setDraft(null)}>
                  Revert
                </button>
              )}
              <div className="sp" />
              <button className="btn danger" onClick={() => { setResetErr(null); setResetOpen(true); }}>
                Reset paper account…
              </button>
            </div>
            <dl className="kv">
              <dt>Configured</dt>
              <dd className="mono">
                {fmtNum(p.starting_balance)} {p.currency} · leverage {p.leverage}×
              </dd>
              <dt>Running with</dt>
              <dd className="mono">
                {rw && (rw.configured_balance !== undefined || rw.starting_balance !== undefined)
                  ? `${fmtNum(rw.starting_balance ?? rw.configured_balance ?? null)} ${p.currency} · leverage ${rw.leverage ?? "—"}×`
                  : "— (the node does not run the paper account)"}
              </dd>
              <dt>Account</dt>
              <dd className="mono">{p.account_id}</dd>
              {p.reset_at && (
                <>
                  <dt>Last reset</dt>
                  <dd className="mono">{p.reset_at.replace("T", " ").replace(/:\d\dZ$/, "")} UTC</dd>
                </>
              )}
            </dl>
            {rw?.carry_note && <Alert kind="warn">{rw.carry_note}</Alert>}
          </div>

          <div className="col gap-12">
            {p.account ? (
              <AccountView account={p.account} currency={p.account.currency || p.currency} />
            ) : (
              <div className="dim">No paper account state yet. It appears once the node has run in Demo mode.</div>
            )}
          </div>
        </div>

        {p.semantics.length > 0 && (
          <div>
            <div className="field">
              <span className="lbl">How the paper account behaves</span>
            </div>
            <ul className="dim" style={{ margin: "4px 0 0", paddingLeft: 18, fontSize: 12.5 }}>
              {p.semantics.map((t) => (
                <li key={t}>{t}</li>
              ))}
            </ul>
          </div>
        )}
      </div>

      {resetOpen && (
        <ConfirmDialog
          title="Reset the paper account"
          danger
          confirmLabel="Reset paper account"
          busy={resetting}
          onClose={() => !resetting && setResetOpen(false)}
          onConfirm={reset}
        >
          <div className="col gap-12">
            <p style={{ margin: 0 }}>
              This <b>discards the paper account, its positions and orders</b> and starts a new one with <b className="mono">{fmtNum(p.starting_balance)} {p.currency}</b> (leverage {p.leverage}×). The old equity and history are not recoverable.
            </p>
            <Alert kind="warn">{demoActive ? "Demo is the selected mode: the node restarts (about 10–40 s) and starts the new account." : "Demo is not the selected mode: the node does not restart; the new account is created when you switch to Demo."}</Alert>
            <ErrorNote error={resetErr} />
          </div>
        </ConfirmDialog>
      )}
    </SettingsCard>
  );
}
