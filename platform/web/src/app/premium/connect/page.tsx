"use client";

// The shop sends the browser back here with `#code=...&state=...`. The part after `#` is taken from the
// address at once and posted; while Zevs asks for the password it waits in sessionStorage.

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { useAuth } from "@/components/Providers";
import { BrandMark } from "@/components/ui";
import { ApiError, api } from "@/lib/api";
import {
  CONNECTED,
  CONNECTING,
  NEXT_PAYMENT,
  PAYMENT_URL,
  REFUSED,
  SILENT,
  connectionError,
  forgetPending,
  keepPending,
  parseFragment,
  readPending,
  waitForConnection,
  type ConnectResult,
  type Pending,
  type PremiumStatus,
} from "@/lib/premium";

async function finish(pending: Pending, show: (result: ConnectResult) => void): Promise<ConnectResult> {
  try {
    await api.post("/premium/connect/finish", pending);
    const read = () => api.get<PremiumStatus>("/premium/status");
    const sleep = (ms: number) => new Promise((done) => setTimeout(done, ms));
    const first = await read().catch(() => null);
    return await waitForConnection(first, read, show, sleep, () => Date.now());
  } catch (err) {
    if (err instanceof ApiError && err.code === "state_unknown") return { kind: "failed", text: REFUSED };
    if (err instanceof ApiError && err.code === "agent_silent") return { kind: "failed", text: SILENT };
    const code = err instanceof ApiError ? err.code : "network";
    return { kind: "failed", text: connectionError({ connection: { error: code } }) };
  }
}

export default function PremiumConnectPage() {
  const { status } = useAuth();
  const router = useRouter();
  const [result, setResult] = useState<ConnectResult>({ kind: "working" });
  const posted = useRef(false);

  useEffect(() => {
    if (!window.location.hash) return;
    const found = parseFragment(window.location.hash);
    window.history.replaceState(window.history.state, "", window.location.pathname);
    if (found) keepPending(window.sessionStorage, found, Math.floor(Date.now() / 1000));
  }, []);

  useEffect(() => {
    if (status === "anon") router.replace("/login");
    if (status !== "authed" || posted.current) return;
    posted.current = true;
    const pending = readPending(window.sessionStorage, Math.floor(Date.now() / 1000));
    forgetPending(window.sessionStorage);
    void (pending ? finish(pending, setResult) : Promise.resolve<ConnectResult>({ kind: "failed", text: REFUSED })).then(setResult);
  }, [status, router]);

  const pay = result.kind === "connected" && result.pay;
  useEffect(() => {
    if (!pay) return;
    const timer = setTimeout(() => window.location.assign(PAYMENT_URL), 2000);
    return () => clearTimeout(timer);
  }, [pay]);

  return (
    <div className="login-wrap">
      <div className="login-card col gap-16" data-testid="premium-connect" role="status">
        <div className="row gap-12">
          <BrandMark size={44} />
          <div className="brand-name" style={{ fontSize: 22 }}>
            ZEVS
          </div>
        </div>
        {result.kind === "working" && <p style={{ margin: 0 }}>{CONNECTING}</p>}
        {(result.kind === "failed" || result.kind === "waiting") && <p style={{ margin: 0 }}>{result.text}</p>}
        {result.kind === "connected" && <p style={{ margin: 0 }}>{CONNECTED}</p>}
        {result.kind === "connected" && result.note && <p style={{ margin: 0 }}>{result.note}</p>}
        {pay && (
          <p style={{ margin: 0 }}>
            <a href={PAYMENT_URL}>{NEXT_PAYMENT}</a>
          </p>
        )}
        {result.kind !== "working" && result.kind !== "waiting" && <Link href="/premium">Premium</Link>}
      </div>
    </div>
  );
}
