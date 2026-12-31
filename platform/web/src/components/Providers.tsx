"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { useRouter } from "next/navigation";
import { api, describeError, onSessionRefreshed, onUnauthorized, setCsrf, watchSession } from "@/lib/api";
import type { DeploymentsResponse, Health, SessionInfo, SettingsDoc } from "@/lib/types";
import { isEngineSwitching } from "@/lib/engine-switch";
import { SWITCH_TIMEOUT_MS, isSwitching } from "@/lib/settings";
import { usePoll } from "@/lib/hooks";
import type { LoginResult } from "@/lib/sign-in";

// ------------------------------------------------------------------ toasts

type ToastKind = "error" | "success" | "info" | "warn";
interface ToastItem {
  id: number;
  kind: ToastKind;
  code?: string;
  message: string;
  lines: string[];
}

interface ToastApi {
  error: (err: unknown, title?: string) => void;
  success: (msg: string) => void;
  info: (msg: string) => void;
  /** something went through only in part */
  warn: (msg: string) => void;
}

const ToastCtx = createContext<ToastApi | null>(null);

/** every dialog is a Modal, and every Modal has this backdrop */
const dialogOpen = () => document.querySelector(".overlay") !== null;

export function useToast(): ToastApi {
  const v = useContext(ToastCtx);
  if (!v) throw new Error("ToastProvider missing");
  return v;
}

function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([]);
  const seq = useRef(0);
  const list = useRef<HTMLDivElement>(null);

  const push = useCallback((t: Omit<ToastItem, "id">, ttl: number) => {
    const id = ++seq.current;
    const held = dialogOpen();
    setItems((cur) => {
      const all = [...cur.filter((c) => !(c.message === t.message && c.code === t.code)), { ...t, id }];
      if (!held) return all.slice(-4);
      // over a dialog the messages scroll in their strip, and a later success or info message never pushes an error out
      const errors = all.filter((c) => c.kind === "error").slice(-4);
      const others = all.filter((c) => c.kind !== "error").slice(-4);
      return all.filter((c) => errors.includes(c) || others.includes(c));
    });
    // no message runs out while a dialog is open (it may be below the others in the strip); after it closes, a message that
    // waited gets a short time more: not its full time, or an old "Stop failed" would outlive the "Deployment stopped" after it
    const expire = (waited: boolean) => {
      if (dialogOpen()) setTimeout(() => expire(true), 500);
      else if (waited) setTimeout(() => expire(false), Math.min(ttl, 4500));
      else setItems((cur) => cur.filter((c) => c.id !== id));
    };
    setTimeout(() => expire(false), ttl);
  }, []);

  // a new message is at the top of the strip: show it, also when the strip was scrolled down
  const newest = items.length > 0 ? items[items.length - 1].id : 0;
  useEffect(() => {
    if (list.current) list.current.scrollTop = 0;
  }, [newest]);

  const apiValue = useMemo<ToastApi>(
    () => ({
      error: (err, title) => {
        const d = describeError(err);
        push(
          { kind: "error", code: d.code, message: title ? `${title}: ${d.message}` : d.message, lines: d.lines },
          10000,
        );
      },
      success: (message) => push({ kind: "success", message, lines: [] }, 4500),
      info: (message) => push({ kind: "info", message, lines: [] }, 5000),
      warn: (message) => push({ kind: "warn", message, lines: [] }, 9000),
    }),
    [push],
  );

  return (
    <ToastCtx.Provider value={apiValue}>
      {children}
      <div ref={list} className="toasts" role="region" aria-label="Notifications" aria-live="polite">
        {items.map((t) => (
          <div
            key={t.id}
            className={`toast ${t.kind}`}
            role={t.kind === "error" ? "alert" : "status"}
            style={{ "--toast-newest-first": -t.id, "--toast-success-last": t.kind === "success" ? -t.id : -1_000_000 - t.id } as CSSProperties}
          >
            <div className="grow">
              {t.code && <div className="t-code">{t.code}</div>}
              <div className="t-msg">{t.message}</div>
              {t.lines.length > 0 && (
                <ul>
                  {t.lines.map((l, i) => (
                    <li key={i}>{l}</li>
                  ))}
                </ul>
              )}
            </div>
            <button
              className="btn ghost icon sm"
              aria-label="Dismiss"
              onClick={() => setItems((cur) => cur.filter((c) => c.id !== t.id))}
            >
              ×
            </button>
          </div>
        ))}
      </div>
    </ToastCtx.Provider>
  );
}

// -------------------------------------------------------------------- auth

interface AuthState {
  status: "loading" | "anon" | "authed";
  expiresAt: number | null;
}

const ANON: AuthState = { status: "anon", expiresAt: null };

interface AuthApi extends AuthState {
  /** `answered` hears what the API said before the session changes (and pages react to it) */
  login: (password: string, answered?: (result: LoginResult) => void) => Promise<void>;
  /** the second step of two-step sign-in */
  sendCode: (ticket: string, code: string) => Promise<void>;
  /** read the session again, after a request that signed in */
  refresh: () => Promise<void>;
  logout: () => Promise<void>;
}

const AuthCtx = createContext<AuthApi | null>(null);

export function useAuth(): AuthApi {
  const v = useContext(AuthCtx);
  if (!v) throw new Error("AuthProvider missing");
  return v;
}

function AuthProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<AuthState>({ ...ANON, status: "loading" });
  const toast = useToast();

  const applySession = useCallback((s: SessionInfo) => {
    if (s.authenticated) {
      setCsrf(s.csrf_token ?? null);
      setState({
        status: "authed",
        expiresAt: s.expires_at ?? null,
      });
    } else {
      setCsrf(null);
      setState(ANON);
    }
  }, []);

  useEffect(() => {
    let alive = true;
    api
      .get<SessionInfo>("/auth/session", { anonymous: true })
      .then((s) => alive && applySession(s))
      .catch(() => alive && setState(ANON));
    return () => {
      alive = false;
    };
  }, [applySession]);

  useEffect(
    () =>
      onUnauthorized(() => {
        setCsrf(null);
        setState((s) => {
          if (s.status === "authed") toast.info("Session expired — please sign in again.");
          return ANON;
        });
      }),
    [toast],
  );

  // Patch D28: the API client re-read the session after a stale CSRF token; keep the expiry in step
  useEffect(
    () =>
      onSessionRefreshed((s) => {
        if (s.authenticated) applySession(s);
      }),
    [applySession],
  );

  // Patch D28: a tab that was hidden for a while (or unfocused) re-reads the session, so a login in another tab
  // is picked up before the first mutating request. Throttled: at most one re-read per minute from focus.
  const authed = state.status === "authed";
  useEffect(() => (authed ? watchSession(document, window) : undefined), [authed]);

  const refresh = useCallback(async () => {
    // the session probe carries the CSRF token
    applySession(await api.get<SessionInfo>("/auth/session", { anonymous: true }));
  }, [applySession]);

  const login = useCallback(
    async (password: string, answered?: (result: LoginResult) => void) => {
      const result = await api.post<LoginResult>("/auth/login", { password }, { anonymous: true });
      answered?.(result);
      if (!result?.code_required) await refresh();
    },
    [refresh],
  );

  const sendCode = useCallback(
    async (ticket: string, code: string) => {
      await api.post("/auth/code", { ticket, code }, { anonymous: true });
      await refresh();
    },
    [refresh],
  );

  const logout = useCallback(async () => {
    try {
      await api.post("/auth/logout", {}, { anonymous: true });
    } finally {
      setCsrf(null);
      setState(ANON);
    }
  }, []);

  const value = useMemo(() => ({ ...state, login, sendCode, refresh, logout }), [state, login, sendCode, refresh, logout]);
  return <AuthCtx.Provider value={value}>{children}</AuthCtx.Provider>;
}

// ------------------------------------------------- platform status (banner)

interface StatusApi {
  deployments: DeploymentsResponse | null;
  health: Health | null;
  /** GET /api/settings: the active mode, key status, paper account (null until the first answer) */
  settings: SettingsDoc | null;
  /** the last error of the settings poll (cleared by the next success) */
  settingsError: unknown;
  /** the node has not applied the selected mode after SWITCH_TIMEOUT_MS (the fast poll has stopped) */
  switchStalled: boolean;
  /** reload the deployments */
  refresh: () => void;
  refreshSettings: () => void;
  refreshHealth: () => void;
  /** true once the first deployments fetch has completed (successfully or not) */
  ready: boolean;
}

const noop = () => {};
const StatusCtx = createContext<StatusApi>({
  deployments: null,
  health: null,
  settings: null,
  settingsError: null,
  switchStalled: false,
  refresh: noop,
  refreshSettings: noop,
  refreshHealth: noop,
  ready: false,
});

export function usePlatformStatus(): StatusApi {
  return useContext(StatusCtx);
}

export function StatusProvider({ children }: { children: ReactNode }) {
  const dep = usePoll<DeploymentsResponse>((signal) => api.get("/deployments", { signal }), 4000);
  const health = usePoll<Health>((signal) => api.get("/health", { signal, anonymous: true }), 10000);
  // cheap: one small document every 8 s; every 2.5 s while the node is switching modes, but only for
  // SWITCH_TIMEOUT_MS: a switch the node never applies (locked mode, node stuck) is then reported as stalled
  const [stalledKey, setStalledKey] = useState<string | null>(null);
  const [liveSwitchKey, setLiveSwitchKey] = useState<string | null>(null);
  const settings = usePoll<SettingsDoc>(
    (signal) => api.get("/settings", { signal }),
    liveSwitchKey !== null && stalledKey !== liveSwitchKey ? 2500 : 8000,
  );
  const settingsData = settings.data;
  const settingsError = settings.error;
  // Patch D25: a deployment-engine switch the node has not applied yet polls (and stalls) the same way
  const engineKey = settingsData && isEngineSwitching(settingsData.engine) ? `engine:${settingsData.engine?.running}>${settingsData.engine?.selected}` : null;
  const switchKey = settingsData && isSwitching(settingsData.mode) ? `${settingsData.mode.running}>${settingsData.mode.selected}` : engineKey;
  if (switchKey !== liveSwitchKey) setLiveSwitchKey(switchKey);
  useEffect(() => {
    if (switchKey === null) return;
    const t = setTimeout(() => setStalledKey(switchKey), SWITCH_TIMEOUT_MS);
    return () => {
      clearTimeout(t);
      setStalledKey(null);
    };
  }, [switchKey]);
  const switchStalled = switchKey !== null && stalledKey === switchKey;
  const reload = dep.reload;
  const reloadSettings = settings.reload;
  const reloadHealth = health.reload;
  const value = useMemo<StatusApi>(
    () => ({
      deployments: dep.data,
      health: health.data,
      settings: settingsData,
      settingsError: settingsError,
      switchStalled,
      refresh: reload,
      refreshSettings: reloadSettings,
      refreshHealth: reloadHealth,
      ready: !dep.loading || dep.data !== null,
    }),
    [dep.data, dep.loading, health.data, settingsData, settingsError, switchStalled, reload, reloadSettings, reloadHealth],
  );
  return <StatusCtx.Provider value={value}>{children}</StatusCtx.Provider>;
}

// ---------------------------------------------------------------- root

export function Providers({ children }: { children: ReactNode }) {
  return (
    <ToastProvider>
      <AuthProvider>{children}</AuthProvider>
    </ToastProvider>
  );
}

/** Redirects to /login while anonymous. */
export function useRequireAuth(open = false): AuthState["status"] {
  const { status } = useAuth();
  const router = useRouter();
  useEffect(() => {
    // `open`: a page that works without a session
    if (status === "anon" && !open) router.replace("/login");
  }, [status, router, open]);
  return status;
}
