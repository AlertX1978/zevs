"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { api, ApiError, setCsrf } from "@/lib/api";
import { afterLogin } from "@/lib/premium";
import { newPasswordProblem, offerOwnPassword, onceValue, ownPasswordOffered, REOPEN, signInError } from "@/lib/sign-in";
import { useAuth } from "@/components/Providers";
import { LoginCard } from "@/components/LoginCard";
import { NewPasswordFields } from "@/components/NewPasswordFields";
import { Alert, Spinner } from "@/components/ui";

/** "link": opened by the installer or Start Zevs; "offer": after the starting password was typed. */
type Way = "link" | "offer";

export default function WelcomePage() {
  const { status, refresh } = useAuth();
  const router = useRouter();
  const once = useRef<string | null>(null);
  /** null until the address was read */
  const [link, setLink] = useState<boolean | null>(null);
  const [first, setFirst] = useState("");
  const [second, setSecond] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [used, setUsed] = useState(false);
  const done = useRef(false);

  useEffect(() => {
    const value = onceValue(window.location.hash);
    if (value) {
      // out of the address bar and this history entry at once; the page keeps it in memory only. The browser's
      // own history files may still hold the link: it works once, for ten minutes
      once.current = value;
      window.history.replaceState(window.history.state, "", window.location.pathname);
    }
    void Promise.resolve().then(() => setLink(once.current !== null));
  }, []);

  const offered = status === "authed" && ownPasswordOffered();
  const way: Way | null = link === null ? null : link ? "link" : offered ? "offer" : null;

  useEffect(() => {
    if (!done.current && link === false && status !== "loading" && !offered) router.replace("/login");
  }, [link, offered, status, router]);

  function go() {
    done.current = true;
    offerOwnPassword(false);
    router.replace(afterLogin(window.sessionStorage, Math.floor(Date.now() / 1000)));
  }

  async function submit(e: FormEvent) {
    e.preventDefault();
    const problem = newPasswordProblem(first, second);
    setError(problem);
    if (problem) return;
    setBusy(true);
    try {
      if (way === "link") {
        await api.post("/auth/first", { value: once.current, password: first }, { anonymous: true });
        once.current = null;
      } else {
        const answer = await api.post<{ csrf_token: string }>("/auth/password", { new: first });
        setCsrf(answer.csrf_token);
      }
      done.current = true;
      await refresh();
      setFirst("");
      setSecond("");
      go();
    } catch (err) {
      if (err instanceof ApiError && err.code === "link_used") setUsed(true);
      else setError(signInError(err));
    } finally {
      setBusy(false);
    }
  }

  if (used) {
    return (
      <LoginCard onSubmit={(e) => e.preventDefault()}>
        <Alert kind="warn">This link was used already or is too old. {REOPEN}</Alert>
        <Link className="btn" href="/login">
          Sign in
        </Link>
      </LoginCard>
    );
  }
  if (!way) {
    return (
      <div className="login-wrap">
        <Spinner label="Checking session…" />
      </div>
    );
  }
  return (
    <LoginCard onSubmit={submit}>
      <p className="dim" style={{ margin: 0 }}>
        Choose your own password. From then on only this one opens Zevs.
      </p>
      <NewPasswordFields first={first} second={second} onFirst={setFirst} onSecond={setSecond} disabled={busy} autoFocus />
      {error && <Alert kind="bad">{error}</Alert>}
      <button className="btn primary" type="submit" disabled={busy || !first || !second} style={{ height: 38 }}>
        {busy && <span className="spinner" />}
        Save
      </button>
      {way === "offer" && (
        <button type="button" className="btn" onClick={go} disabled={busy}>
          Later
        </button>
      )}
    </LoginCard>
  );
}
