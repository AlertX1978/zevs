"use client";

import { useCallback, useEffect, useState, type FormEvent } from "react";
import { api, setCsrf } from "@/lib/api";
import { newPasswordProblem, qrPath, recoveryFileText, signInError, type SignInStatus } from "@/lib/sign-in";
import { useToast } from "@/components/Providers";
import { NewPasswordFields } from "@/components/NewPasswordFields";
import { Alert, Badge, Field, Spinner } from "@/components/ui";
import { PasswordInput, SettingsCard } from "./common";

interface Setup {
  secret: string;
  uri: string;
  qr: string[] | null;
}

/** Every change that signs other browsers out answers with a new session for this one. */
interface NewSession {
  csrf_token: string;
}

function QrPicture({ rows }: { rows: string[] }) {
  const { d, size } = qrPath(rows);
  return (
    <svg viewBox={`0 0 ${size} ${size}`} width={220} height={220} role="img" aria-label="QR code for your authenticator app" shapeRendering="crispEdges">
      <rect width={size} height={size} fill="#fff" />
      <path d={d} fill="#000" />
    </svg>
  );
}

export function SignInCard() {
  const toast = useToast();
  const [status, setStatus] = useState<SignInStatus | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [current, setCurrent] = useState("");
  const [first, setFirst] = useState("");
  const [second, setSecond] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [setup, setSetup] = useState<Setup | null>(null);
  const [codes, setCodes] = useState<string[] | null>(null);

  const load = useCallback(async () => {
    try {
      setStatus(await api.get<SignInStatus>("/auth/sign-in"));
      setLoadError(null);
    } catch (err) {
      setLoadError(signInError(err));
    }
  }, []);

  useEffect(() => {
    let alive = true;
    api.get<SignInStatus>("/auth/sign-in").then(
      (s) => alive && setStatus(s),
      (err) => alive && setLoadError(signInError(err)),
    );
    return () => {
      alive = false;
    };
  }, []);

  async function run(e: FormEvent | null, action: () => Promise<void>) {
    e?.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await action();
      await load();
    } catch (err) {
      setError(signInError(err));
    } finally {
      setBusy(false);
    }
  }

  const changePassword = (e: FormEvent) => {
    const problem = newPasswordProblem(first, second);
    if (problem) {
      e.preventDefault();
      setError(problem);
      return;
    }
    void run(e, async () => {
      const answer = await api.post<NewSession>("/auth/password", { current: current || undefined, new: first });
      setCsrf(answer.csrf_token);
      setCurrent("");
      setFirst("");
      setSecond("");
      toast.success("Password changed. Other browsers are signed out.");
    });
  };

  const start = (e: FormEvent) =>
    run(e, async () => {
      try {
        setSetup(await api.post<Setup>("/auth/two-step/start", { password }));
      } finally {
        setPassword("");
      }
    });

  const confirm = (e: FormEvent) =>
    run(e, async () => {
      const answer = await api.post<NewSession & { recovery_codes: string[] }>("/auth/two-step/confirm", { code });
      setCsrf(answer.csrf_token);
      setCodes(answer.recovery_codes);
      setSetup(null);
      setCode("");
    });

  const off = (e: FormEvent) =>
    run(e, async () => {
      try {
        await api.post("/auth/two-step/off", { password, code });
        setCodes(null);
        toast.success("Two-step sign-in is off");
      } finally {
        setPassword("");
        setCode("");
      }
    });

  const everywhere = () =>
    run(null, async () => {
      const answer = await api.post<NewSession>("/auth/everywhere", {});
      setCsrf(answer.csrf_token);
      toast.success("All other browsers are signed out");
    });

  function saveCodes(list: string[]) {
    const url = URL.createObjectURL(new Blob([recoveryFileText(list)], { type: "text/plain" }));
    const a = document.createElement("a");
    a.href = url;
    a.download = "zevs-recovery-codes.txt";
    a.click();
    URL.revokeObjectURL(url);
  }

  const codeInput = (
    <Field label="Code">
      <input className="input mono" autoComplete="one-time-code" autoCapitalize="off" spellCheck={false} maxLength={64} value={code} disabled={busy} onChange={(e) => setCode(e.target.value)} />
    </Field>
  );

  return (
    <SettingsCard name="signin" title="Sign-in" actions={status && <Badge kind={status.two_step ? "ok" : "info"}>{status.two_step ? "two-step on" : "two-step off"}</Badge>}>
      {loadError && <Alert kind="bad">{loadError}</Alert>}
      {!status ? (
        !loadError && <Spinner label="Loading…" />
      ) : (
        <div className="col gap-16">
          {error && <Alert kind="bad">{error}</Alert>}

          <form className="col gap-12" onSubmit={changePassword} aria-label="Change password" autoComplete="off">
            <h4 style={{ margin: 0 }}>{status.own_password ? "Change password" : "Choose your own password"}</h4>
            {status.own_password && <PasswordInput label="Your present password" value={current} onChange={setCurrent} disabled={busy} />}
            <NewPasswordFields first={first} second={second} onFirst={setFirst} onSecond={setSecond} disabled={busy} />
            <div className="row">
              <button type="submit" className="btn primary" disabled={busy || !first || !second || (status.own_password && !current)}>
                Save password
              </button>
            </div>
          </form>

          <div className="col gap-12">
            <h4 style={{ margin: 0 }}>Two-step sign-in</h4>
            <p className="dim" style={{ margin: 0 }}>
              After the password Zevs also asks for a code from an authenticator app on your phone. Closing positions, Stop and Kill ask for nothing.
            </p>
            {codes && (
              <div className="col gap-8" data-testid="recovery-codes">
                <Alert kind="warn">These recovery codes are shown only now. Each works once, in place of the code of your phone.</Alert>
                <pre className="mono" style={{ margin: 0 }}>
                  {codes.join("\n")}
                </pre>
                <div className="row gap-8">
                  <button type="button" className="btn sm" onClick={() => navigator.clipboard.writeText(codes.join("\n")).then(() => toast.success("Copied"), () => toast.error(new Error("Copying is not allowed here. Use Save as file.")))}>
                    Copy
                  </button>
                  <button type="button" className="btn sm" onClick={() => saveCodes(codes)}>
                    Save as file
                  </button>
                  <button type="button" className="btn sm" onClick={() => setCodes(null)}>
                    I kept them
                  </button>
                </div>
              </div>
            )}
            {status.two_step ? (
              <form className="col gap-12" onSubmit={off} aria-label="Switch two-step sign-in off" autoComplete="off">
                <p style={{ margin: 0 }}>On. Recovery codes left: {status.recovery_left}.</p>
                <PasswordInput label="Your present password" value={password} onChange={setPassword} disabled={busy} />
                {codeInput}
                <div className="row">
                  <button type="submit" className="btn danger" disabled={busy || !password || !code}>
                    Switch off
                  </button>
                </div>
              </form>
            ) : setup ? (
              <form className="col gap-12" onSubmit={confirm} aria-label="Switch two-step sign-in on" autoComplete="off">
                <p style={{ margin: 0 }}>Scan the picture with your authenticator app, or type the key into it. Then enter the code it shows.</p>
                {setup.qr && <QrPicture rows={setup.qr} />}
                <code className="mono" data-testid="totp-secret" style={{ overflowWrap: "anywhere" }}>
                  {setup.secret}
                </code>
                {codeInput}
                <div className="row gap-8">
                  <button type="submit" className="btn primary" disabled={busy || !code}>
                    Switch on
                  </button>
                  <button type="button" className="btn" onClick={() => { setSetup(null); setCode(""); setError(null); }}>
                    Cancel
                  </button>
                </div>
              </form>
            ) : !status.own_password ? (
              <p style={{ margin: 0 }}>Choose your own password first.</p>
            ) : (
              <form className="col gap-12" onSubmit={start} aria-label="Start two-step sign-in" autoComplete="off">
                <PasswordInput label="Your present password" value={password} onChange={setPassword} disabled={busy} />
                <div className="row">
                  <button type="submit" className="btn" disabled={busy || !password}>
                    Set up two-step sign-in
                  </button>
                </div>
              </form>
            )}
          </div>

          <div className="col gap-8">
            <h4 style={{ margin: 0 }}>Other browsers</h4>
            <p className="dim" style={{ margin: 0 }}>
              Signs out every other browser. A Monitor page open in another browser keeps showing until it is reloaded.
            </p>
            <div className="row">
              <button type="button" className="btn" onClick={everywhere} disabled={busy}>
                Sign out everywhere
              </button>
            </div>
          </div>
        </div>
      )}
    </SettingsCard>
  );
}
