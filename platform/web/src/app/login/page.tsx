"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState, type FormEvent } from "react";
import { ApiError } from "@/lib/api";
import { useAuth } from "@/components/Providers";
import { Alert, BrandMark } from "@/components/ui";

export default function LoginPage() {
  const { status, login } = useAuth();
  const router = useRouter();
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (status === "authed") router.replace("/strategies");
  }, [status, router]);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await login(password);
      setPassword("");
    } catch (err) {
      if (err instanceof ApiError && err.status === 429) {
        setError(`Too many failed attempts. Try again in ${err.retryAfter ?? 300} s.`);
      } else if (err instanceof ApiError && err.status === 401) {
        setError("Wrong password.");
      } else if (err instanceof ApiError) {
        setError(`${err.code}: ${err.message}`);
      } else {
        setError("Login failed.");
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="login-wrap">
      <form className="login-card col gap-16" onSubmit={submit}>
        <div className="row gap-12">
          <BrandMark size={44} />
          <div>
            <div className="brand-name" style={{ fontSize: 22 }}>
              ZEVS
            </div>
            <div className="brand-sub">STRATEGY LAB AND TRADER · BYBIT</div>
          </div>
        </div>
        <p className="dim" style={{ margin: 0 }}>
          Sign in with the platform password from <code className="mono">.env</code> (
          <code className="mono">PLATFORM_PASSWORD</code>).
        </p>
        <label className="field">
          <span className="lbl">Password</span>
          <input
            className="input"
            type="password"
            autoFocus
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
          />
        </label>
        {error && <Alert kind="bad">{error}</Alert>}
        <button className="btn primary" type="submit" disabled={busy || password.length === 0} style={{ height: 38 }}>
          {busy && <span className="spinner" />}
          Sign in
        </button>
      </form>
    </div>
  );
}
