"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { api, ApiError } from "@/lib/api";
import { afterLogin } from "@/lib/premium";
import { FORGOT, ON_BYBIT, offerOwnPassword, signInError, type LoginResult } from "@/lib/sign-in";
import { useAuth } from "@/components/Providers";
import { LoginCard } from "@/components/LoginCard";
import { Alert, Field } from "@/components/ui";

export default function LoginPage() {
  const { status, login, sendCode } = useAuth();
  const router = useRouter();
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  /** set while the second step is asked for */
  const [step, setStep] = useState<LoginResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const welcome = useRef(false);
  /** false once the API said that no own password was chosen */
  const [chosen, setChosen] = useState(true);

  useEffect(() => {
    // the reason is shown at once when sign-in is locked
    api.get<{ own_password: boolean }>("/auth/state", { anonymous: true }).then(
      (state) => setChosen(state.own_password),
      (err) => {
        if (err instanceof ApiError && err.code === "sign_in_damaged") setError(err.message);
      },
    );
  }, []);

  useEffect(() => {
    // back to the connect page when a code waits there, else to the strategies; with the starting password
    // first the offer of an own one
    if (status !== "authed") return;
    router.replace(welcome.current ? "/welcome" : afterLogin(window.sessionStorage, Math.floor(Date.now() / 1000)));
  }, [status, router]);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      if (step) {
        await sendCode(step.ticket ?? "", code);
        setCode("");
        setStep(null);
      } else {
        await login(password, (result) => {
          welcome.current = result.choose_password === true;
          offerOwnPassword(welcome.current);
          if (result.code_required) setStep(result);
        });
        setPassword("");
      }
    } catch (err) {
      if (err instanceof ApiError && err.code === "ticket_expired") {
        setStep(null);
        setCode("");
      }
      setError(signInError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <LoginCard onSubmit={submit}>
      {step ? (
        <>
          <p className="dim" style={{ margin: 0 }}>
            {step.recovery_only
              ? "The app code cannot be checked: the key of this installation was changed. Enter a recovery code."
              : "Enter the 6-digit code of your authenticator app, or a recovery code."}
          </p>
          <Field label="Code">
            <input key="code" className="input mono" autoFocus autoComplete="one-time-code" autoCapitalize="off" spellCheck={false} maxLength={64} value={code} onChange={(e) => setCode(e.target.value)} required />
          </Field>
        </>
      ) : (
        <>
          <p className="dim" style={{ margin: 0 }}>
            Sign in with your password.
          </p>
          {!chosen && (
            <p className="dim" style={{ margin: 0 }}>
              No password chosen yet? Open Zevs from the Start menu (macOS and Linux: run sh start.sh). A page opens where you choose one.
            </p>
          )}
          <Field label="Password">
            <input key="password" className="input" type="password" autoFocus autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} required />
          </Field>
        </>
      )}
      {error && <Alert kind="bad">{error}</Alert>}
      <button className="btn primary" type="submit" disabled={busy || (step ? code.trim() : password).length === 0} style={{ height: 38 }}>
        {busy && <span className="spinner" />}
        {step ? "Confirm" : "Sign in"}
      </button>
      {step && (
        <button type="button" className="btn" onClick={() => { setStep(null); setCode(""); setError(null); }}>
          Back
        </button>
      )}
      <p className="dim" style={{ margin: 0, fontSize: 12 }}>
        {FORGOT} {ON_BYBIT}
      </p>
    </LoginCard>
  );
}
