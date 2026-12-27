// Patch D28: the API client refreshes a stale CSRF token once and retries. Run with `npm test`.
// `fetch` is replaced by a scripted fake; only obviously fake tokens are used.

import assert from "node:assert/strict";
import { afterEach, beforeEach, mock, test } from "node:test";
import { ApiError, api, onSessionRefreshed, onUnauthorized, refreshSession, setCsrf, watchSession } from "./api.ts";

interface Call {
  method: string;
  path: string;
  token: string | null;
  body: string | null;
  signal: AbortSignal | null | undefined;
}

type Handler = (call: Call, n: number) => Response | Promise<Response>;

const realFetch = globalThis.fetch;
let calls: Call[] = [];
let handler: Handler = () => json(200, {});

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

const csrfBody = { error: "csrf_invalid", message: "missing or invalid CSRF token" };
const session = (token: string) => ({ authenticated: true, csrf_token: token, expires_at: 123 });

beforeEach(() => {
  calls = [];
  handler = () => json(200, {});
  setCsrf("old");
  globalThis.fetch = (async (url: string, init: RequestInit) => {
    const headers = (init.headers ?? {}) as Record<string, string>;
    const call: Call = {
      method: init.method ?? "GET",
      path: String(url).replace(/^\/api/, ""),
      token: headers["X-CSRF-Token"] ?? null,
      body: typeof init.body === "string" ? init.body : null,
      signal: init.signal,
    };
    calls.push(call);
    return handler(call, calls.length);
  }) as typeof fetch;
});

afterEach(() => {
  globalThis.fetch = realFetch;
  setCsrf(null);
});

const sessionCalls = () => calls.filter((c) => c.path === "/auth/session");

test("a stale token is refreshed and the request retried once with the same body", async () => {
  handler = (c) => {
    if (c.path === "/auth/session") return json(200, session("new"));
    return c.token === "new" ? json(200, { ok: true }) : json(403, csrfBody);
  };
  const seen: string[] = [];
  const off = onSessionRefreshed((s) => seen.push(String(s.csrf_token)));
  const out = await api.post<{ ok: boolean }>("/data/coverage", { a: 1 });
  off();
  assert.deepEqual(out, { ok: true });
  assert.deepEqual(
    calls.map((c) => [c.method, c.path, c.token]),
    [
      ["POST", "/data/coverage", "old"],
      ["GET", "/auth/session", null],
      ["POST", "/data/coverage", "new"],
    ],
  );
  assert.equal(calls[0].body, calls[2].body);
  assert.deepEqual(seen, ["new"]);
});

test("the legacy http_403 message is treated the same", async () => {
  handler = (c) => {
    if (c.path === "/auth/session") return json(200, session("new"));
    return c.token === "new" ? json(200, { ok: 1 }) : json(403, { error: "http_403", message: "missing or invalid CSRF token" });
  };
  assert.deepEqual(await api.put("/x", { a: 1 }), { ok: 1 });
  assert.equal(sessionCalls().length, 1);
});

test("concurrent failures share one session request", async () => {
  handler = async (c) => {
    if (c.path === "/auth/session") {
      await new Promise((r) => setTimeout(r, 20));
      return json(200, session("new"));
    }
    return c.token === "new" ? json(200, { path: c.path }) : json(403, csrfBody);
  };
  const [a, b, d] = await Promise.all([api.post("/a"), api.del("/b"), api.put("/c")]);
  assert.deepEqual([a, b, d], [{ path: "/a" }, { path: "/b" }, { path: "/c" }]);
  assert.equal(sessionCalls().length, 1);
  assert.equal(calls.length, 7);
});

test("a refresh that finds no session signs the user out and surfaces the original error", async () => {
  handler = (c) => (c.path === "/auth/session" ? json(200, { authenticated: false }) : json(403, csrfBody));
  let unauthorized = 0;
  const off = onUnauthorized(() => unauthorized++);
  // "not authenticated", not the CSRF text: the user sees "Session expired" only
  await assert.rejects(api.post("/x", {}), (e: unknown) => e instanceof ApiError && e.status === 401);
  off();
  assert.equal(unauthorized, 1);
  assert.equal(calls.filter((c) => c.path === "/x").length, 1);
});

test("a second 403 after the retry is surfaced, no loop", async () => {
  handler = (c) => (c.path === "/auth/session" ? json(200, session("new")) : json(403, csrfBody));
  await assert.rejects(api.post("/x", {}), (e: unknown) => e instanceof ApiError && e.status === 403);
  assert.equal(calls.filter((c) => c.path === "/x").length, 2);
  assert.equal(sessionCalls().length, 1);
});

test("GET 403, a non-CSRF 403 and anonymous requests are not retried", async () => {
  handler = () => json(403, csrfBody);
  await assert.rejects(api.get("/x"));
  await assert.rejects(api.post("/login", {}, { anonymous: true }));
  handler = () => json(403, { error: "forbidden_origin", message: "origin not allowed" });
  await assert.rejects(api.post("/y", {}), (e: unknown) => e instanceof ApiError && e.code === "forbidden_origin");
  handler = () => json(403, { error: "http_403", message: "something else" });
  await assert.rejects(api.post("/z", {}));
  assert.equal(sessionCalls().length, 0);
  assert.equal(calls.length, 4);
});

test("an unreachable session endpoint surfaces the original error", async () => {
  handler = (c) => {
    if (c.path === "/auth/session") throw new TypeError("network down");
    return json(403, csrfBody);
  };
  await assert.rejects(api.post("/x", {}), (e: unknown) => e instanceof ApiError && e.code === "csrf_invalid");
  assert.equal(calls.filter((c) => c.path === "/x").length, 1);
});

test("aborting while the token is refreshed rejects with AbortError and does not retry", async () => {
  handler = async (c) => {
    if (c.path === "/auth/session") {
      await new Promise((r) => setTimeout(r, 30));
      return json(200, session("new"));
    }
    return json(403, csrfBody);
  };
  const ac = new AbortController();
  const p = api.post("/x", {}, { signal: ac.signal });
  setTimeout(() => ac.abort(), 10);
  await assert.rejects(p, (e: unknown) => e instanceof DOMException && e.name === "AbortError");
  assert.equal(calls.filter((c) => c.path === "/x").length, 1);
  await new Promise((r) => setTimeout(r, 40)); // let the shared session read finish before the next test
});

test("the retry carries the caller's abort signal", async () => {
  handler = (c) => {
    if (c.path === "/auth/session") return json(200, session("new"));
    return c.token === "new" ? json(200, {}) : json(403, csrfBody);
  };
  const ac = new AbortController();
  await api.post("/x", {}, { signal: ac.signal });
  const xs = calls.filter((c) => c.path === "/x");
  assert.equal(xs.length, 2);
  assert.equal(xs[1].signal, ac.signal);
});

test("a refresh that returns the rejected token again is not retried", async () => {
  handler = (c) => (c.path === "/auth/session" ? json(200, session("old")) : json(403, csrfBody));
  await assert.rejects(api.post("/x", {}), (e: unknown) => e instanceof ApiError && e.code === "csrf_invalid");
  assert.equal(calls.filter((c) => c.path === "/x").length, 1);
});

test("a throwing listener does not turn a good refresh into a failure", async () => {
  handler = (c) => (c.path === "/auth/session" ? json(200, session("new")) : c.token === "new" ? json(200, { ok: 1 }) : json(403, csrfBody));
  const off = onSessionRefreshed(() => {
    throw new Error("listener bug");
  });
  assert.deepEqual(await api.post("/x", {}), { ok: 1 });
  off();
});

test("after a failed refresh the next failure makes a new session request", async () => {
  let down = true;
  handler = (c) => {
    if (c.path === "/auth/session") {
      if (down) throw new TypeError("network down");
      return json(200, session("new"));
    }
    return c.token === "new" ? json(200, { ok: 1 }) : json(403, csrfBody);
  };
  await assert.rejects(api.post("/a", {}), (e: unknown) => e instanceof ApiError && e.code === "csrf_invalid");
  down = false;
  assert.deepEqual(await api.post("/b", {}), { ok: 1 });
  assert.equal(sessionCalls().length, 2);
});

test("signing out while a session read is in flight is not undone by its answer", async () => {
  handler = async (c) => {
    if (c.path === "/auth/session") {
      await new Promise((r) => setTimeout(r, 20));
      return json(200, session("late"));
    }
    return json(200, {});
  };
  const seen: string[] = [];
  const off = onSessionRefreshed((s) => seen.push(String(s.csrf_token)));
  const p = refreshSession();
  setTimeout(() => setCsrf(null), 5); // logout()
  assert.equal(await p, null);
  off();
  assert.deepEqual(seen, []);
  await api.post("/after", {});
  assert.equal(calls[calls.length - 1].token, null);
});

class FakeTarget {
  handlers = new Map<string, Set<() => void>>();
  visibilityState: DocumentVisibilityState = "visible";
  addEventListener(type: string, fn: () => void) {
    if (!this.handlers.has(type)) this.handlers.set(type, new Set());
    this.handlers.get(type)!.add(fn);
  }
  removeEventListener(type: string, fn: () => void) {
    this.handlers.get(type)?.delete(fn);
  }
  fire(type: string) {
    this.handlers.get(type)?.forEach((fn) => fn());
  }
}

// Date is mocked (timers stay real). The module remembers the last session read, so each test starts its fake
// clock far beyond any earlier one.
const settle = () => new Promise((r) => setImmediate(r)).then(() => new Promise((r) => setImmediate(r)));

test("watchSession: visible after more than a minute hidden re-reads once", async () => {
  handler = (c) => (c.path === "/auth/session" ? json(200, session("new")) : json(200, {}));
  const doc = new FakeTarget();
  const win = new FakeTarget();
  mock.timers.enable({ apis: ["Date"], now: Date.now() + 10_000_000 });
  try {
    const off = watchSession(doc as never, win as never);
    // hidden 30 s: nothing
    doc.visibilityState = "hidden";
    doc.fire("visibilitychange");
    mock.timers.tick(30_000);
    doc.visibilityState = "visible";
    doc.fire("visibilitychange");
    await settle();
    assert.equal(sessionCalls().length, 0);
    // hidden 61 s: one read
    doc.visibilityState = "hidden";
    doc.fire("visibilitychange");
    mock.timers.tick(61_000);
    doc.visibilityState = "visible";
    doc.fire("visibilitychange");
    await settle();
    assert.equal(sessionCalls().length, 1);
    off();
    assert.equal(doc.handlers.get("visibilitychange")?.size, 0);
    assert.equal(win.handlers.get("focus")?.size, 0);
  } finally {
    mock.timers.reset();
  }
});

test("watchSession: focus re-reads at most once a minute", async () => {
  handler = (c) => (c.path === "/auth/session" ? json(200, session("new")) : json(200, {}));
  const doc = new FakeTarget();
  const win = new FakeTarget();
  mock.timers.enable({ apis: ["Date"], now: Date.now() + 100_000_000 });
  try {
    const off = watchSession(doc as never, win as never);
    win.fire("focus");
    await settle();
    assert.equal(sessionCalls().length, 0); // 0 s after mount
    mock.timers.tick(59_000);
    win.fire("focus");
    await settle();
    assert.equal(sessionCalls().length, 0); // 59 s
    mock.timers.tick(1_000);
    win.fire("focus");
    await settle();
    assert.equal(sessionCalls().length, 1); // 60 s: reads
    mock.timers.tick(30_000);
    win.fire("focus");
    await settle();
    assert.equal(sessionCalls().length, 1); // throttled by the last read
    mock.timers.tick(30_000);
    win.fire("focus");
    await settle();
    assert.equal(sessionCalls().length, 2); // 60 s after the read
    off();
  } finally {
    mock.timers.reset();
  }
});
