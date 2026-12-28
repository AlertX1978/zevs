"use client";

// Small shared pieces of the Settings cards. Nothing here stores, logs or echoes a secret.

import Link from "next/link";
import { useEffect, useId, type ReactNode, type Ref } from "react";
import { ApiError } from "@/lib/api";
import { mapSettingsError, type MappedError } from "@/lib/settings";
import type { MainnetGate } from "@/lib/types";
import { cardNameFromHash, settingsCardId } from "@/lib/settings-collapse";
import { useSettingsCardOpen } from "@/lib/settings-collapse-hooks";
import { Alert, Field } from "@/components/ui";

/** Any thrown value -> a clear, secret-free message (for ApiError via the code table). */
export function toMapped(e: unknown): MappedError {
  if (e instanceof ApiError) return mapSettingsError(e);
  return { kind: "other", code: "error", message: e instanceof Error ? e.message : "Unexpected error." };
}

/**
 * Password-type input that is never pre-filled and never spell-checked. By default it opts out of browser
 * and password-manager autofill (Chrome ignores autocomplete="off", so "new-password" plus the vendor
 * opt-outs are used): otherwise the platform password could be autofilled into an API key field, where it
 * would pass the key pattern. `autofill="current-password"` is for the platform-password re-entry fields.
 */
export function SecretInput({
  label,
  hint,
  value,
  onChange,
  error,
  inputRef,
  disabled,
  placeholder,
  autofill = "block",
}: {
  label: ReactNode;
  hint?: ReactNode;
  value: string;
  onChange: (v: string) => void;
  error?: string | null;
  inputRef?: Ref<HTMLInputElement>;
  disabled?: boolean;
  placeholder?: string;
  autofill?: "block" | "current-password";
}) {
  const vendor = autofill === "block" ? { "data-1p-ignore": true, "data-lpignore": "true", "data-form-type": "other" } : {};
  return (
    <Field label={label} hint={hint}>
      <input
        ref={inputRef}
        className={`input mono${error ? " invalid" : ""}`}
        type="password"
        autoComplete={autofill === "block" ? "new-password" : "current-password"}
        {...vendor}
        autoCapitalize="off"
        autoCorrect="off"
        spellCheck={false}
        value={value}
        placeholder={placeholder}
        disabled={disabled}
        aria-invalid={error ? true : undefined}
        onChange={(e) => onChange(e.target.value)}
      />
      {error && (
        <span className="field-err" role="alert">
          {error}
        </span>
      )}
    </Field>
  );
}

/** The platform-password re-entry field used by every sensitive mutation. */
export function PasswordInput({
  value,
  onChange,
  inputRef,
  disabled,
  error,
  label = "Platform password",
}: {
  value: string;
  onChange: (v: string) => void;
  inputRef?: Ref<HTMLInputElement>;
  disabled?: boolean;
  error?: string | null;
  label?: string;
}) {
  return (
    <SecretInput
      label={label}
      hint="The password you sign in with. Required again for this change."
      value={value}
      onChange={onChange}
      inputRef={inputRef}
      disabled={disabled}
      error={error}
      autofill="current-password"
    />
  );
}

/** Inline error of a failed action (role="alert"). */
export function ErrorNote({ error, gate }: { error: MappedError | null; gate?: MainnetGate | null }) {
  if (!error) return null;
  return (
    <Alert kind="bad">
      <div>{error.message}</div>
      <div className="dim mono" style={{ fontSize: 11 }}>
        {error.code}
      </div>
      {error.kind === "gate" && gate && (
        <div style={{ marginTop: 8 }}>
          <GateSteps gate={gate} />
        </div>
      )}
      {error.kind === "deployment_active" && (
        <div style={{ marginTop: 6 }}>
          <Link href="/deploy">Open Deploy →</Link>
        </div>
      )}
    </Alert>
  );
}

/** Patch D70: the steps to real-money trading, all of them in Settings (nothing to edit by hand, no command to run). */
export function GateSteps({ gate }: { gate: MainnetGate }) {
  return (
    <ol className="col gap-4" style={{ margin: 0, paddingLeft: 18 }} aria-label="Steps to real-money trading" data-testid="gate-steps">
      {gate.steps.map((step) => (
        <li key={step}>{step}</li>
      ))}
    </ol>
  );
}

/**
 * A collapsible Settings card (Patch D42). The header is a real button (chevron + title; `aria-expanded`, `aria-controls`;
 * Enter / Space) and a click on the empty header row or a badge toggles it too. A folded body stays mounted (hidden), so inputs,
 * loaded data, polling and running requests keep working. The badges in `actions` stay visible while folded; `attention` shows a
 * warning mark in the header while folded. The open state is remembered per `name` (lib/settings-collapse.ts), and a URL hash
 * `#settings-<name>` opens the card and scrolls to it.
 */
export function SettingsCard({
  name,
  title,
  actions,
  attention,
  className = "",
  children,
}: {
  name: string;
  title: string;
  actions?: ReactNode;
  attention?: boolean;
  className?: string;
  children: ReactNode;
}) {
  const uid = useId();
  const id = settingsCardId(name);
  const [open, setOpen] = useSettingsCardOpen(name);
  const bodyId = `${uid}-body`;

  useEffect(() => {
    let timers: number[] = [];
    const stop = () => {
      timers.forEach((t) => window.clearTimeout(t));
      timers = [];
    };
    function reveal() {
      stop();
      if (cardNameFromHash(window.location.hash) !== name) return;
      setOpen(true);
      // the cards above may still be loading and change height, so scroll again a little later; the user taking over stops it
      const go = () => document.getElementById(id)?.scrollIntoView({ block: "start" });
      for (const ms of [0, 400, 1200]) timers.push(window.setTimeout(go, ms));
    }
    reveal();
    window.addEventListener("hashchange", reveal);
    window.addEventListener("wheel", stop, { passive: true });
    window.addEventListener("touchstart", stop, { passive: true });
    window.addEventListener("keydown", stop);
    window.addEventListener("pointerdown", stop);
    return () => {
      stop();
      window.removeEventListener("hashchange", reveal);
      window.removeEventListener("wheel", stop);
      window.removeEventListener("touchstart", stop);
      window.removeEventListener("keydown", stop);
      window.removeEventListener("pointerdown", stop);
    };
  }, [name, id, setOpen]);

  return (
    <section id={id} className={`panel settings-card ${className}${open ? "" : " is-collapsed"}`} data-testid={`settings-card-${name}`} data-collapsed={String(!open)}>
      <div
        className="panel-head settings-card-head"
        onClick={(e) => {
          // a click on the empty row (or a badge) is a click on the toggle; a real control inside `actions` keeps its own click
          if (!(e.target as HTMLElement).closest("button, a, input, select, textarea, label, summary, [role=button]")) setOpen(!open);
        }}
      >
        <h3>
          <button type="button" className="settings-toggle" aria-expanded={open} aria-controls={bodyId} data-testid={`settings-toggle-${name}`} onClick={() => setOpen(!open)}>
            <span className="settings-chevron" aria-hidden="true">{open ? "▾" : "▸"}</span>
            {title}
          </button>
        </h3>
        {!open && attention && (
          <span className="settings-attn" role="img" aria-label="Needs attention" title="Needs attention" data-testid={`settings-attn-${name}`}>
            ⚠
          </span>
        )}
        <div className="sp" />
        {actions}
      </div>
      <div id={bodyId} hidden={!open} className="panel-body" data-testid={`settings-body-${name}`}>
        {children}
      </div>
    </section>
  );
}
