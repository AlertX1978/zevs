// Thin fetch client for the platform API: JSON, session cookie, CSRF header, uniform errors.
// Patch D28: a mutating request that fails with a stale CSRF token refreshes the token from
// GET /auth/session once (shared by concurrent failures) and is retried once.

import type { SessionInfo } from "./types";

export interface ErrorDetail {
  path?: string | string[];
  message?: string;
}

export class ApiError extends Error {
  status: number;
  code: string;
  payload: Record<string, unknown>;
  retryAfter: number | null;

  constructor(
    status: number,
    code: string,
    message: string,
    payload: Record<string, unknown> = {},
    retryAfter: number | null = null,
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.payload = payload;
    this.retryAfter = retryAfter;
  }

  get details(): ErrorDetail[] {
    const d = this.payload.details;
    return Array.isArray(d) ? (d as ErrorDetail[]) : [];
  }
}

export function isAbort(err: unknown): boolean {
  return err instanceof DOMException && err.name === "AbortError";
}

let csrfToken: string | null = null;
const unauthorizedListeners = new Set<(arg?: undefined) => void>();
const sessionListeners = new Set<(s: SessionInfo) => void>();

/** Bumped whenever the token is cleared (sign-out, expiry): a session read started earlier must not undo it. */
let signOutGeneration = 0;

export function setCsrf(token: string | null) {
  if (token === null) signOutGeneration++;
  csrfToken = token;
}

/** Run listeners one by one; a throwing listener must not break the others or the caller. */
function notify<T>(listeners: Set<(arg: T) => void>, arg: T) {
  listeners.forEach((fn) => {
    try {
      fn(arg);
    } catch {
      /* a listener's bug is not an API failure */
    }
  });
}

export function onUnauthorized(fn: () => void): () => void {
  unauthorizedListeners.add(fn);
  return () => {
    unauthorizedListeners.delete(fn);
  };
}

/** Called with the authenticated session document whenever the client re-reads it after a stale CSRF token. */
export function onSessionRefreshed(fn: (s: SessionInfo) => void): () => void {
  sessionListeners.add(fn);
  return () => {
    sessionListeners.delete(fn);
  };
}

const MUTATING = new Set(["POST", "PUT", "DELETE", "PATCH"]);

export interface RequestOptions {
  signal?: AbortSignal;
  /** do not treat a 401 as "session expired" (login endpoint, session probe) */
  anonymous?: boolean;
}

/** Message of the pre-D28 API, whose CSRF failure was a plain `http_403`. */
const LEGACY_CSRF_MESSAGE = "missing or invalid CSRF token";

export function isCsrfFailure(err: unknown): boolean {
  if (!(err instanceof ApiError) || err.status !== 403) return false;
  return err.code === "csrf_invalid" || (err.code === "http_403" && err.message === LEGACY_CSRF_MESSAGE);
}

let refreshInFlight: Promise<boolean | null> | null = null;
let lastRefreshAt = 0;

/** Epoch ms of the last session re-read (0 = never); lets focus handlers avoid request storms. */
export function lastSessionRefresh(): number {
  return lastRefreshAt;
}

/**
 * Re-read GET /auth/session (anonymous). Concurrent callers share one request. Resolves true when the
 * session is still authenticated (new CSRF token stored, listeners told), false when it is not (the
 * unauthorized listeners have fired), null when the API could not be reached (nothing changed).
 */
export function refreshSession(): Promise<boolean | null> {
  if (refreshInFlight) return refreshInFlight;
  const run = (async (): Promise<boolean | null> => {
    const generation = signOutGeneration;
    let s: SessionInfo;
    try {
      s = await send<SessionInfo>("GET", "/auth/session", undefined, { anonymous: true });
    } catch {
      return null;
    }
    lastRefreshAt = Date.now();
    // the user signed out (or the session was dropped) while the read was in flight: do not sign them back in
    if (generation !== signOutGeneration) return null;
    if (s && s.authenticated && s.csrf_token) {
      setCsrf(s.csrf_token);
      notify(sessionListeners, s);
      return true;
    }
    setCsrf(null);
    notify(unauthorizedListeners, undefined);
    return false;
  })();
  refreshInFlight = run;
  const clear = () => {
    if (refreshInFlight === run) refreshInFlight = null;
  };
  run.then(clear, clear);
  return run;
}

const MIN_HIDDEN_MS = 60_000;

/**
 * Re-read the session when the tab becomes visible after more than a minute hidden, and on window focus at
 * most once a minute. `doc` and `win` are injectable for tests. Returns the cleanup.
 */
export function watchSession(
  doc: Pick<Document, "addEventListener" | "removeEventListener" | "visibilityState">,
  win: Pick<Window, "addEventListener" | "removeEventListener">,
): () => void {
  const now = () => Date.now();
  const since = now(); // the session was read at (or shortly before) mount
  let hiddenAt: number | null = doc.visibilityState === "hidden" ? now() : null;
  const onVisibility = () => {
    if (doc.visibilityState === "hidden") {
      hiddenAt = now();
      return;
    }
    const wasHidden = hiddenAt !== null && now() - hiddenAt > MIN_HIDDEN_MS;
    hiddenAt = null;
    if (wasHidden) void refreshSession();
  };
  const onFocus = () => {
    if (now() - Math.max(since, lastRefreshAt) >= MIN_HIDDEN_MS) void refreshSession();
  };
  doc.addEventListener("visibilitychange", onVisibility);
  win.addEventListener("focus", onFocus);
  return () => {
    doc.removeEventListener("visibilitychange", onVisibility);
    win.removeEventListener("focus", onFocus);
  };
}

function abortError(): DOMException {
  return new DOMException("The operation was aborted.", "AbortError");
}

/** `p`, but rejecting with an AbortError as soon as `signal` aborts. */
function abortable<T>(p: Promise<T>, signal?: AbortSignal): Promise<T> {
  if (!signal) return p;
  if (signal.aborted) return Promise.reject(abortError());
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(abortError());
    signal.addEventListener("abort", onAbort, { once: true });
    p.then(
      (v) => {
        signal.removeEventListener("abort", onAbort);
        resolve(v);
      },
      (e) => {
        signal.removeEventListener("abort", onAbort);
        reject(e);
      },
    );
  });
}

export async function request<T>(
  method: string,
  path: string,
  body?: unknown,
  opts: RequestOptions = {},
): Promise<T> {
  const sentToken = csrfToken;
  try {
    return await send<T>(method, path, body, opts);
  } catch (err) {
    // never for the anonymous endpoints (login, logout, session) and never more than one retry
    if (opts.anonymous || !MUTATING.has(method) || !isCsrfFailure(err)) throw err;
    // another request may already have refreshed the token since this one was sent
    if (!(csrfToken && csrfToken !== sentToken)) {
      const ok = await abortable(refreshSession(), opts.signal);
      // false: signed out (listeners fired), so do not also show the CSRF text; null: API unreachable
      if (ok === false) throw new ApiError(401, "http_401", "not authenticated");
      if (ok !== true) throw err;
      if (csrfToken === sentToken) throw err; // the same token again: the retry could only fail
    }
    if (opts.signal?.aborted) throw abortError();
    return await send<T>(method, path, body, opts);
  }
}

async function send<T>(
  method: string,
  path: string,
  body?: unknown,
  opts: RequestOptions = {},
): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  const init: RequestInit = {
    method,
    headers,
    credentials: "same-origin",
    signal: opts.signal,
    cache: "no-store",
  };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  if (MUTATING.has(method) && csrfToken) headers["X-CSRF-Token"] = csrfToken;

  let res: Response;
  try {
    res = await fetch(`/api${path}`, init);
  } catch (err) {
    if (isAbort(err)) throw err;
    throw new ApiError(0, "network_error", "Cannot reach the platform API (network error).");
  }
  if (res.status === 204) return undefined as T;

  const text = await res.text();
  let data: unknown = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = null;
    }
  }
  if (!res.ok) {
    const obj = (data && typeof data === "object" ? data : {}) as Record<string, unknown>;
    const code = typeof obj.error === "string" ? obj.error : `http_${res.status}`;
    let message = typeof obj.message === "string" ? obj.message : "";
    if (!message) {
      message =
        res.status === 504 || res.status === 502
          ? "The platform API did not answer in time (gateway error)."
          : `Request failed (HTTP ${res.status}).`;
    }
    const ra = res.headers.get("Retry-After");
    const retry = ra ? Number(ra) : typeof obj.retry_after === "number" ? obj.retry_after : null;
    const err = new ApiError(res.status, code, message, obj, retry);
    if (res.status === 401 && !opts.anonymous) notify(unauthorizedListeners, undefined);
    throw err;
  }
  return data as T;
}

export const api = {
  get: <T>(path: string, opts?: RequestOptions) => request<T>("GET", path, undefined, opts),
  post: <T>(path: string, body?: unknown, opts?: RequestOptions) =>
    request<T>("POST", path, body ?? {}, opts),
  put: <T>(path: string, body?: unknown, opts?: RequestOptions) =>
    request<T>("PUT", path, body ?? {}, opts),
  /** DELETE; an optional JSON body carries the re-authentication fields of the settings endpoints */
  del: <T = void>(path: string, body?: unknown, opts?: RequestOptions) => request<T>("DELETE", path, body, opts),
};

/** Code + message + first validation details of an error, for toasts. */
export function describeError(err: unknown): { code: string; message: string; lines: string[] } {
  if (err instanceof ApiError) {
    const lines: string[] = [];
    for (const d of err.details.slice(0, 4)) {
      const p = Array.isArray(d.path) ? d.path.join(".") : d.path;
      lines.push(p ? `${p}: ${d.message ?? ""}` : (d.message ?? ""));
    }
    const errors = err.payload.errors;
    if (Array.isArray(errors)) {
      for (const e of errors.slice(0, 4)) {
        if (e && typeof e === "object" && "message" in e) {
          lines.push(String((e as { message: unknown }).message));
        }
      }
    }
    return { code: err.code, message: err.message, lines };
  }
  if (err instanceof Error) return { code: "error", message: err.message, lines: [] };
  return { code: "error", message: String(err), lines: [] };
}
