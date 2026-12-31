"use client";

import Link from "next/link";
import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { api } from "@/lib/api";
import { fmtNum, timeAgo } from "@/lib/format";
import {
  EXCHANGE_RULE,
  KEYS_ACCOUNTS_LINE,
  KEYS_CHECK_LINE,
  MAINNET_PHRASE,
  MODE_LABEL,
  activeMode,
  cleanSecret,
  describeKey,
  describeKeyTest,
  describeTested,
  exchangeKeyFormState,
  phraseMatches,
  type MappedError,
} from "@/lib/settings";
import type { KeyEnvironment, KeySaveResponse, KeyTestResponse, SettingsDoc } from "@/lib/types";
import { usePlatformStatus, useToast } from "@/components/Providers";
import { activeAll, twoNodeState } from "@/lib/two-nodes";
import { Alert, Badge, Field, Modal } from "@/components/ui";
import { ErrorNote, PasswordInput, SecretInput, SettingsCard, toMapped } from "./common";

const ENV_NOTE: Record<KeyEnvironment, string> = {
  testnet: "Bybit testnet (testnet.bybit.com), virtual funds.",
  mainnet: "Bybit mainnet, REAL FUNDS. Create the key with Read + Trade permission only. Never enable Withdraw, and restrict it to your IP address if you can.",
};

// ----------------------------------------------------------------- set / replace

function KeyForm({ env, onClose, onSaved }: { env: KeyEnvironment; onClose: () => void; onSaved: (r: KeySaveResponse) => void }) {
  const toast = useToast();
  const pwRef = useRef<HTMLInputElement>(null);
  // Secrets live ONLY in this component's state (never in a store, URL, storage or log) and are wiped on
  // cancel, on success and when the component unmounts with it.
  const [apiKey, setApiKey] = useState("");
  const [apiSecret, setApiSecret] = useState("");
  const [password, setPassword] = useState("");
  const [phrase, setPhrase] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<MappedError | null>(null);
  const formId = useId();

  const f = exchangeKeyFormState({ env, apiKey, apiSecret, password, phrase });
  const wipe = () => {
    setApiKey("");
    setApiSecret("");
    setPassword("");
    setPhrase("");
  };

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!f.valid || busy) return;
    setBusy(true);
    setError(null);
    try {
      const body = {
        api_key: cleanSecret(apiKey),
        api_secret: cleanSecret(apiSecret),
        password,
        ...(env === "mainnet" ? { confirm_phrase: phrase } : {}),
      };
      const r = await api.put<KeySaveResponse>(`/settings/keys/${env}`, body);
      wipe();
      toast.success(`${MODE_LABEL[env]} keys saved`);
      onSaved(r);
    } catch (err) {
      const mapped = toMapped(err);
      // a failed save also drops the key and secret: nothing sensitive stays in the form
      wipe();
      setError(mapped);
      if (mapped.kind === "password") pwRef.current?.focus();
    } finally {
      setBusy(false);
    }
  }

  return (
    <form id={formId} className="key-form" onSubmit={submit} autoComplete="off">
      <p className="dim" style={{ margin: 0, fontSize: 12.5 }}>
        {KEYS_ACCOUNTS_LINE}
      </p>
      <SecretInput label="API key" hint={EXCHANGE_RULE} value={apiKey} onChange={setApiKey} error={f.keyMessage} disabled={busy} />
      <SecretInput label="API secret" hint="Write-only: it is never shown again, by anyone." value={apiSecret} onChange={setApiSecret} error={f.secretMessage} disabled={busy} />
      <PasswordInput value={password} onChange={setPassword} inputRef={pwRef} disabled={busy} error={error?.kind === "password" ? error.message : null} />
      {env === "mainnet" && (
        <Field label={`Type ${MAINNET_PHRASE}`}>
          <input
            className={`input mono${phrase && !phraseMatches(phrase) ? " invalid" : ""}`}
            autoComplete="off"
            autoCapitalize="off"
            spellCheck={false}
            value={phrase}
            disabled={busy}
            placeholder={MAINNET_PHRASE}
            onChange={(e) => setPhrase(e.target.value)}
          />
        </Field>
      )}
      {error && error.kind !== "password" && <ErrorNote error={error} />}
      <div className="row wrap">
        <button type="submit" className={`btn ${env === "mainnet" ? "danger" : "primary"}`} disabled={!f.valid || busy}>
          {busy && <span className="spinner" />}
          Save {MODE_LABEL[env]} keys
        </button>
        <button
          type="button"
          className="btn"
          disabled={busy}
          onClick={() => {
            wipe();
            onClose();
          }}
        >
          Cancel
        </button>
        <span className="dim" style={{ fontSize: 11.5 }}>
          Encrypted at rest. If {MODE_LABEL[env]} is the active mode the node restarts. {KEYS_CHECK_LINE}
        </span>
      </div>
    </form>
  );
}

// ------------------------------------------------------------------- delete

function DeleteDialog({ env, onClose, onDone }: { env: KeyEnvironment; onClose: () => void; onDone: () => void }) {
  const toast = useToast();
  const formId = useId();
  const pwRef = useRef<HTMLInputElement>(null);
  const [password, setPassword] = useState("");
  const [phrase, setPhrase] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<MappedError | null>(null);
  const mainnet = env === "mainnet";
  const ready = password.length > 0 && (!mainnet || phraseMatches(phrase));

  useEffect(() => {
    pwRef.current?.focus();
  }, []);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!ready || busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.del(`/settings/keys/${env}`, { password, ...(mainnet ? { confirm_phrase: phrase } : {}) });
      setPassword("");
      setPhrase("");
      toast.success(`${MODE_LABEL[env]} keys deleted`);
      onDone();
    } catch (err) {
      const mapped = toMapped(err);
      setPassword("");
      setError(mapped);
      setBusy(false);
      if (mapped.kind === "password") pwRef.current?.focus();
    }
  }

  return (
    <Modal
      title={`Delete ${MODE_LABEL[env]} API keys`}
      danger={mainnet}
      dismissible={!busy}
      onClose={() => !busy && onClose()}
      footer={
        <>
          <button type="button" className="btn" disabled={busy} onClick={onClose}>
            Cancel
          </button>
          <button type="submit" form={formId} className="btn danger" disabled={!ready || busy}>
            {busy && <span className="spinner" />}
            Delete keys
          </button>
        </>
      }
    >
      <form id={formId} className="col gap-12" onSubmit={submit} autoComplete="off">
        <Alert kind="warn">
          Removes the stored {MODE_LABEL[env]} key pair. A fallback pair in <code className="mono">.env</code>, if there is one, applies again. If {MODE_LABEL[env]} is the active mode the node restarts and runs data-only without keys. Keys cannot be deleted while an order-placing deployment targets this environment.
        </Alert>
        <PasswordInput value={password} onChange={setPassword} inputRef={pwRef} disabled={busy} error={error?.kind === "password" ? error.message : null} />
        {mainnet && (
          <Field label={`Type ${MAINNET_PHRASE}`}>
            <input
              className={`input mono${phrase && !phraseMatches(phrase) ? " invalid" : ""}`}
              autoComplete="off"
              autoCapitalize="off"
              spellCheck={false}
              value={phrase}
              disabled={busy}
              placeholder={MAINNET_PHRASE}
              onChange={(e) => setPhrase(e.target.value)}
            />
          </Field>
        )}
        {error && error.kind !== "password" && <ErrorNote error={error} />}
      </form>
    </Modal>
  );
}

// -------------------------------------------------------------------- block

function ExchangeKeyBlock({ env, settings }: { env: KeyEnvironment; settings: SettingsDoc }) {
  const { deployments, refreshSettings } = usePlatformStatus();
  const key = settings.keys[env];
  const storeOk = settings.secrets_store.ok;
  const [editing, setEditing] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testRes, setTestRes] = useState<KeyTestResponse | null>(null);
  const [testErr, setTestErr] = useState<MappedError | null>(null);
  const [saved, setSaved] = useState<KeySaveResponse | null>(null);
  const [savedUnchecked, setSavedUnchecked] = useState(false);
  const checkNo = useRef(0); // an answer about keys that were replaced or deleted meanwhile is dropped

  const two = twoNodeState(deployments, settings);
  // Patch D62b: with a second node the real-money deployments live on it; any active order-placing deployment of this environment blocks
  const placing = (d: { environment: string; places_orders: boolean; dry_run: boolean }) => d.environment === env && d.places_orders && !d.dry_run;
  const blocked = two.twoNodes ? activeAll(deployments).some(placing) : !!deployments?.current && placing(deployments.current);
  const isActive = two.twoNodes ? two.running && two.environment === env : activeMode(settings.mode) === env;
  const tested = describeTested(key.tested, (t) => timeAgo(t));
  const live = isActive && !two.twoNodes ? settings.exchange_account : null; // with a second node this field is the demo node's reading, not the mainnet node's

  function dropCheck() {
    checkNo.current += 1;
    setTesting(false);
    setTestRes(null);
    setTestErr(null);
    setSavedUnchecked(false);
  }

  // the button, and by itself right after a save. It only reads: the stored keys stay whatever the answer is.
  async function runTest(afterSave = false) {
    dropCheck();
    const mine = checkNo.current;
    setTesting(true);
    try {
      const answer = await api.post<KeyTestResponse>(`/settings/keys/${env}/test`);
      if (mine !== checkNo.current) return;
      setTestRes(answer);
      refreshSettings();
    } catch (e) {
      if (mine !== checkNo.current) return;
      setTestErr(toMapped(e));
      setSavedUnchecked(afterSave);
    }
    setTesting(false);
  }

  const result = testRes ? describeKeyTest(testRes) : null;

  return (
    <div className={`key-block ${env}`}>
      <div className="row wrap">
        <h4 style={{ color: env === "mainnet" ? "#ff8a98" : undefined }}>{MODE_LABEL[env]}</h4>
        {isActive && <Badge kind={env === "mainnet" ? "bad" : "warn"}>{two.twoNodes ? (env === "mainnet" ? "mainnet node runs this" : "second node runs this") : "active mode"}</Badge>}
        <div className="sp" />
        {key.set ? <Badge kind="ok">keys present</Badge> : <Badge>no keys</Badge>}
      </div>
      <div className="dim" style={{ fontSize: 12.5 }}>
        {ENV_NOTE[env]}
      </div>

      <dl className="kv">
        <dt>Status</dt>
        <dd className="mono">{describeKey(key, (t) => timeAgo(t))}</dd>
        <dt>Last test</dt>
        <dd>
          {tested.ok === null ? <Badge>{tested.text}</Badge> : <Badge kind={tested.ok ? "ok" : "bad"}>{tested.text}</Badge>}
        </dd>
      </dl>
      {key.source === "env" && (
        <div className="dim" style={{ fontSize: 12 }}>
          Using the fallback pair from <code className="mono">.env</code>. Keys entered here take precedence over it; the fallback pair cannot be tested or deleted from the UI.
        </div>
      )}

      {blocked && (
        <Alert kind="warn">
          An order-placing deployment targets {MODE_LABEL[env]}. Stop it first (<Link href="/deploy">Deploy</Link>) before the keys can be replaced or deleted.
        </Alert>
      )}

      <div className="row wrap">
        <button className={`btn ${key.set ? "" : "primary"}`} disabled={editing || !storeOk || blocked} aria-expanded={editing} onClick={() => { setEditing(true); setSaved(null); }}>
          {key.set ? "Replace keys…" : "Set keys…"}
        </button>
        <button className="btn" disabled={testing || key.source !== "store" || !storeOk} onClick={() => runTest()} title={key.source === "store" ? "One signed read-only balance request to Bybit" : "Only stored keys can be tested"}>
          {testing && <span className="spinner" />}
          Test connection
        </button>
        <button className="btn danger" disabled={key.source !== "store" || blocked} onClick={() => setDeleting(true)}>
          Delete…
        </button>
      </div>

      {saved && (
        <Alert kind="ok">
          <b>Saved.</b> <span className="mono">set · …{saved.key.last4 ?? "????"}</span>
          {saved.node_restarts ? " The node restarts to load the new keys." : ""}
          <div style={{ marginTop: 4 }}>
            <button className="btn sm" onClick={() => setSaved(null)}>
              Dismiss
            </button>
          </div>
        </Alert>
      )}

      {editing && (
        <KeyForm
          env={env}
          onClose={() => setEditing(false)}
          onSaved={(r) => {
            setEditing(false);
            setSaved(r);
            refreshSettings();
            void runTest(true);
          }}
        />
      )}

      {result && testRes && (
        <Alert kind={result.kind}>
          <b>{result.title}</b>
          {result.lines.map((l) => (
            <div key={l} className="mono" style={{ fontSize: 12 }}>
              {l}
            </div>
          ))}
        </Alert>
      )}
      {savedUnchecked && <Alert kind="warn">The keys are saved and were not checked. Press Test connection.</Alert>}
      {testErr && <ErrorNote error={testErr} />}

      {live && (
        <div className="col gap-4">
          <div className="field">
            <span className="lbl">Live account (read-only, from the running node)</span>
          </div>
          <div className="row wrap mono" style={{ fontSize: 12.5 }}>
            <span>{live.account_id ?? "account"}</span>
            <span>equity {live.equity === null ? "—" : fmtNum(Number(live.equity))}</span>
            <span>balance {live.balance === null ? "—" : fmtNum(Number(live.balance))}</span>
            {live.stale && <Badge kind="warn">stale</Badge>}
            <span className="dim">updated {timeAgo(live.updated_at)}</span>
          </div>
          {live.balances.length > 0 && (
            <div className="tbl-wrap">
              <table className="tbl">
                <thead>
                  <tr>
                    <th>Currency</th>
                    <th className="num">Total</th>
                    <th className="num">Free</th>
                    <th className="num">Locked</th>
                  </tr>
                </thead>
                <tbody>
                  {live.balances.map((b) => (
                    <tr key={b.currency}>
                      <td>{b.currency}</td>
                      <td className="num">{b.total}</td>
                      <td className="num">{b.free}</td>
                      <td className="num">{b.locked}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {deleting && (
        <DeleteDialog
          env={env}
          onClose={() => setDeleting(false)}
          onDone={() => {
            setDeleting(false);
            dropCheck();
            setSaved(null);
            refreshSettings();
          }}
        />
      )}
    </div>
  );
}

export function KeysCard({ settings }: { settings: SettingsDoc }) {
  const demoOnly = settings.mode.demo_only === true;
  return (
    <SettingsCard name="keys" title="Exchange API keys">
      <div className="col gap-12">
        <p className="dim" style={{ margin: 0 }}>
          Keys are write-only: they are encrypted on the server and no screen, response or log ever shows them again, only <span className="mono">set · …last4</span>. Saving or deleting asks for your platform password again. Demo needs no keys.
        </p>
        {demoOnly && (
          <p className="dim" style={{ margin: 0 }} data-testid="keys-env-note">
            The demo node holds no exchange keys. A key pair that only exists as a fallback in the .env file shows as not set here. Keys saved here are not affected.
          </p>
        )}
        <div className="grid" style={{ alignItems: "start", gridTemplateColumns: "repeat(auto-fit, minmax(min(320px, 100%), 1fr))" }}>
          <ExchangeKeyBlock env="testnet" settings={settings} />
          <ExchangeKeyBlock env="mainnet" settings={settings} />
        </div>
      </div>
    </SettingsCard>
  );
}
