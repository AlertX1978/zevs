"use client";

import { useId, useRef, useState, type FormEvent } from "react";
import { api } from "@/lib/api";
import type { MappedError } from "@/lib/settings";
import { usePlatformStatus, useToast } from "@/components/Providers";
import { Alert, Panel } from "@/components/ui";
import { ErrorNote, PasswordInput, toMapped } from "./common";

/** Shown when GET /api/settings answers 500 settings_unreadable (corrupt settings.json). */
export function RepairCard({ message }: { message: string }) {
  const toast = useToast();
  const { refreshSettings, refresh } = usePlatformStatus();
  const formId = useId();
  const pwRef = useRef<HTMLInputElement>(null);
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<MappedError | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!password || busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.post("/settings/repair", { password });
      toast.success("Settings reset to Demo (paper)");
      refreshSettings();
      refresh();
    } catch (err) {
      const mapped = toMapped(err);
      setError(mapped);
      if (mapped.kind === "password") pwRef.current?.focus();
    } finally {
      setPassword("");
      setBusy(false);
    }
  }

  return (
    <Panel title="Settings unreadable" className="mainnet-card">
      <form id={formId} className="col gap-12" onSubmit={submit} autoComplete="off">
        <Alert kind="bad">
          <b>settings.json is unreadable:</b> {message}. The node meanwhile runs in <b>Demo (paper)</b> mode.
        </Alert>
        <p className="dim" style={{ margin: 0 }}>
          Resetting rewrites the settings with the Demo (paper) defaults. Choose the mode you want afterwards.
        </p>
        <PasswordInput value={password} onChange={setPassword} inputRef={pwRef} disabled={busy} error={error?.kind === "password" ? error.message : null} />
        {error && error.kind !== "password" && <ErrorNote error={error} />}
        <div className="row">
          <button type="submit" className="btn danger" disabled={!password || busy}>
            {busy && <span className="spinner" />}
            Reset settings to Demo
          </button>
        </div>
      </form>
    </Panel>
  );
}
