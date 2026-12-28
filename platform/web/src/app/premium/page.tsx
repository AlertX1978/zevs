"use client";

// The page Premium (spec 10.1): one box with what the computer is doing now and one main button, above the
// text that says what Premium is. The free and the Premium version use this same file. The page does nothing
// by itself but ask: "check now" when it is opened, and the status again while something is going on.

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { Alert, Modal, PageHead, Panel, ProgressBar } from "@/components/ui";
import { ApiError, api } from "@/lib/api";
import {
  ACCOUNT_URL,
  CODE_FIELD_BUTTON,
  CODE_FIELD_TEXT,
  DISCONNECT_TEXT,
  FAST_POLL_MS,
  HELP_URL,
  PAYMENT_URL,
  REMOVING,
  ZEVS_SILENT,
  clockLine,
  needsReload,
  removedUnderThePage,
  LOAD_AGAIN,
  pollMs,
  premiumBox,
  refusedText,
  removeQuestion,
  restartQuestion,
  sameRunning,
  type PremiumAction,
  type PremiumStatus,
} from "@/lib/premium";

const FUNCTIONS = [
  { name: "AutoPilot", text: "Searches for better versions of a strategy on its own: it changes blocks, backtests each version and keeps a record of every step." },
  { name: "Assistant", text: "An AI model that builds or edits a strategy on the canvas from a description in plain words." },
  { name: "Kronos AI-LAB", text: "Trains and evaluates your own versions of the Kronos forecast model on your market data." },
  { name: "MCP", text: "Lets an AI app of your choice read and work on your strategies and backtests through the Model Context Protocol." },
] as const;

// after a click the agent needs a moment: ask often for a while
const AFTER_CLICK_MS = 15000;

type Kind = "restart" | "remove";
/** A question keeps what it showed: the list of strategies and the state of the package. */
type Ask = { kind: "disconnect" } | { kind: Kind; shown: PremiumStatus };

// longer than the launcher ever needs to get back to the free version
const REMOVE_AT_MOST_MS = 120000;

const open = (url: string) => void window.open(url, "_blank", "noopener,noreferrer");

export default function PremiumPage() {
  const [status, setStatus] = useState<PremiumStatus | null>(null);
  const [ask, setAsk] = useState<Ask | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [codeOpen, setCodeOpen] = useState(false);
  const [code, setCode] = useState("");
  const [later, setLater] = useState("");
  const [blocked, setBlocked] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [stale, setStale] = useState(false);
  const [silent, setSilent] = useState(false);
  const [round, setRound] = useState(0);
  const last = useRef<PremiumStatus | null>(null);
  const fastUntil = useRef(0);
  const opened = useRef(false);

  /** Ask now and often for a while: something was asked of the agent. */
  const hurry = useCallback(() => {
    fastUntil.current = Date.now() + AFTER_CLICK_MS;
    setRound((n) => n + 1);
  }, []);

  /** A new status, from wherever it was asked. False when the page is loaded again because of it. */
  const take = useCallback((found: PremiumStatus): boolean => {
    const before = last.current?.package ?? null;
    if (needsReload(before, found.package)) {
      window.location.reload();
      return false;
    }
    // removed here or in another tab: wait until Zevs answers as the free version
    if (removedUnderThePage(before, found.package)) setRemoving(true);
    last.current = found;
    setStatus(found);
    return true;
  }, []);

  useEffect(() => {
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let failed = 0;
    const run = async () => {
      try {
        const found = await api.get<PremiumStatus>("/premium/status");
        if (stopped) return;
        // an error belongs to the box it was said in
        if (last.current && premiumBox(last.current).id !== premiumBox(found).id) setError("");
        // the code did its work
        if (found.connection.state === "connected") {
          setCode("");
          setCodeOpen(false);
        }
        if (!take(found)) return;
        failed = 0;
        setSilent(false);
      } catch {
        // while Zevs restarts nothing answers: the box stays as it is. Without any box, say so.
        failed += 1;
        if (!stopped && !last.current && failed >= 2) setSilent(true);
      }
      if (!stopped) timer = setTimeout(run, Date.now() < fastUntil.current ? FAST_POLL_MS : pollMs(last.current));
    };
    void run();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
    };
  }, [round, take]);

  // after "Remove Premium": the page is loaded anew as soon as the free version answers
  useEffect(() => {
    if (!removing) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const until = Date.now() + REMOVE_AT_MOST_MS;
    const run = async () => {
      try {
        const health = await api.get<{ premium?: { package?: string } }>("/health");
        // the web server follows the API up to 2 seconds later: before that a reload gets the Premium page again
        const served = await fetch("/premium-package.txt", { cache: "no-store" }).then((r) => (r.ok ? r.text() : ""));
        if (!stopped && health.premium?.package === "free" && served.trim() === "free") {
          window.location.reload();
          return;
        }
      } catch {
        // it restarts
      }
      if (stopped) return;
      if (Date.now() > until) {
        setRemoving(false);
        setStale(true);
      } else timer = setTimeout(run, FAST_POLL_MS);
    };
    timer = setTimeout(run, FAST_POLL_MS);
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
    };
  }, [removing]);

  useEffect(() => {
    if (opened.current) return;
    opened.current = true;
    api.post("/premium/check", {}).then(hurry, () => undefined);
  }, [hurry]);

  /** Whether it was done. `kind` is the question to ask when the API says that strategies run. */
  async function act(work: () => Promise<unknown>, kind: Kind = "restart"): Promise<boolean> {
    setError("");
    setBusy(true);
    try {
      await work();
      return true;
    } catch (err) {
      const refused = err instanceof ApiError ? err : null;
      if (refused?.code === "strategies_running") {
        // one started since the page last asked: ask the person with the new list
        const found = await api.get<PremiumStatus>("/premium/status").catch(() => null);
        const shown = last.current?.package ?? null;
        if (found && take(found) && !removedUnderThePage(shown, found.package)) setAsk((now) => now ?? { kind, shown: found });
      } else {
        if (refused?.code === "state_changed") {
          // the new box first, then the words: otherwise the next status wipes them
          const found = await api.get<PremiumStatus>("/premium/status").catch(() => null);
          if (found && !take(found)) return false;
        }
        setError(refusedText(refused?.code ?? "network", refused?.message ?? ""));
      }
    } finally {
      setBusy(false);
      hurry();
    }
    return false;
  }

  const post = (path: string, body: object = {}, kind?: Kind) => act(() => api.post(`/premium/${path}`, body), kind);

  /** The status of this moment, for a question; null (and said so) when Zevs does not answer. */
  async function fresh(): Promise<PremiumStatus | null> {
    setError("");
    setBusy(true);
    try {
      const found = await api.get<PremiumStatus>("/premium/status");
      const before = last.current?.package ?? null;
      // no question on a page that is about to go
      return take(found) && !removedUnderThePage(before, found.package) ? found : null;
    } catch {
      setError(ZEVS_SILENT);
      return null;
    } finally {
      setBusy(false);
    }
  }

  /** The tab is opened in the click itself (a later one is blocked) and gets its address when the link is here. */
  function connect(): void {
    const tab = window.open("", "_blank");
    setBlocked(!tab);
    if (tab) {
      tab.opener = null;
      tab.document.body.textContent = "Zevs prepares the link ...";
    }
    void act(async () => {
      try {
        const link = await api.post<{ url: string }>("/premium/connect", {});
        if (tab) tab.location.href = link.url;
      } catch (err) {
        tab?.close();
        throw err;
      }
    });
  }

  /** Nothing is restarted or removed on the list of a minute ago: the status is asked for first. */
  async function restartOrAsk(s: PremiumStatus): Promise<void> {
    const found = await fresh();
    if (!found) return;
    if (restartQuestion(found)) setAsk({ kind: "restart", shown: { ...found, package: s.package } });
    else await post("restart", { strategies_seen: false, state: s.package.state });
  }

  async function removeAfterAsking(s: PremiumStatus): Promise<void> {
    const found = await fresh();
    if (found) setAsk({ kind: "remove", shown: { ...found, package: s.package } });
  }

  function click(action: PremiumAction, s: PremiumStatus): void {
    switch (action) {
      case "get":
      case "connect":
      case "other_account":
        return connect();
      case "reload":
        return window.location.reload();
      case "reopen":
        setBlocked(false);
        return open(s.connection.url);
      case "code":
        return setCodeOpen(true);
      case "cancel":
        setCodeOpen(false);
        return void post("connect/cancel");
      case "pay":
        return open(PAYMENT_URL);
      case "account":
        return open(ACCOUNT_URL);
      case "help":
        return open(HELP_URL);
      case "check":
        return void post("check");
      case "later":
        return setLater(s.package.version);
      case "disconnect":
        return setAsk({ kind: "disconnect" });
      case "remove":
        return void removeAfterAsking(s);
      case "restart":
        return void restartOrAsk(s);
      case "try_again": {
        // a download that failed, or a damaged package: nothing is restarted, so nothing is asked
        const restarts = s.package.state === "rolled_back" && !s.package.repairing;
        return restarts ? void restartOrAsk(s) : void post("restart", { strategies_seen: false, state: s.package.state });
      }
    }
  }

  async function confirmed(asked: Ask): Promise<void> {
    setAsk(null);
    if (asked.kind === "disconnect") return void (await post("disconnect"));
    const { kind, shown } = asked;
    const found = await fresh();
    if (!found) return;
    // something started or stopped while the question was open: ask again with what runs now
    if (!sameRunning(shown, found)) return setAsk({ kind, shown: { ...found, package: shown.package } });
    const body = { strategies_seen: shown.running.length > 0, seen_ids: shown.running.map((r) => r.id ?? "") };
    if (kind === "restart") await post("restart", { ...body, state: shown.package.state }, kind);
    else if (await post("remove", body, kind)) setRemoving(true);
  }

  function typed(event: FormEvent): void {
    event.preventDefault();
    void post("connect/finish", { code, state: null });
  }

  const box = status && (removing ? REMOVING : stale ? LOAD_AGAIN : premiumBox(status, blocked));
  const clock = status && clockLine(status);
  const hidden = !!box && !!status && (box.id === "ready" || box.id === "update_ready") && later === status.package.version;
  const takesCode = codeOpen && !!box?.buttons.some((b) => b.action === "code");
  const question = !ask
    ? null
    : ask.kind === "disconnect"
      ? { title: "Disconnect this computer?", lines: [DISCONNECT_TEXT] }
      : ask.kind === "remove"
        ? removeQuestion(ask.shown)
        : (restartQuestion(ask.shown) ?? { title: "Restart Zevs now?", lines: ["No strategy is running now."] });
  const yes = ask?.kind === "disconnect" ? "Disconnect this computer" : ask?.kind === "remove" ? "Remove Premium" : "Restart now";

  return (
    <div className="page premium-page">
      <PageHead page="/premium" title="Premium" sub="Premium version" />
      <div className="col gap-12" style={{ maxWidth: 720 }} data-testid="premium-page">
        {clock && (
          <Alert kind="warn">
            <span data-testid="premium-clock">{clock} </span>
            <button type="button" className="btn sm" disabled={busy} onClick={() => void post("check")}>
              Check now
            </button>
          </Alert>
        )}
        {!status && silent && (
          <Alert kind="bad">
            <span data-testid="premium-silent">{ZEVS_SILENT}</span>
          </Alert>
        )}
        {status && box && !hidden && (
          <div data-testid="premium-box" data-box={box.id}>
            <Panel title={box.title} className="premium-panel">
              <div className="col gap-12 premium-box">
                {box.text.map((line) => (
                  <p key={line} style={{ margin: 0, overflowWrap: "anywhere" }}>
                    {line}
                  </p>
                ))}
                {box.id === "downloading" && <ProgressBar value={status.package.total ? status.package.done / status.package.total : 0} />}
                {error && (
                  <Alert kind="bad">
                    <span data-testid="premium-refused">{error}</span>
                  </Alert>
                )}
                {takesCode && (
                  <form className="col gap-12" onSubmit={typed}>
                    <label className="field">
                      <span className="hint">{CODE_FIELD_TEXT}</span>
                      <input className="input mono" value={code} maxLength={64} autoComplete="off" spellCheck={false} autoFocus onChange={(e) => setCode(e.target.value)} />
                    </label>
                    <div className="row">
                      <button type="submit" className="btn primary" disabled={busy || !code.trim()}>
                        {CODE_FIELD_BUTTON.label}
                      </button>
                    </div>
                  </form>
                )}
                {box.buttons.length > 0 && (
                  <div className="row wrap gap-12">
                    {box.buttons.map((b) => (
                      <button
                        key={b.action}
                        type="button"
                        // the code field has the one main button while it is open
                        className={b.primary && !takesCode ? "btn primary" : "btn"}
                        disabled={busy}
                        onClick={() => click(b.action, status)}
                      >
                        {b.label}
                      </button>
                    ))}
                  </div>
                )}
                {busy && <p className="dim" style={{ margin: 0 }} role="status">One moment ...</p>}
              </div>
            </Panel>
          </div>
        )}
        <p>Premium adds these four functions.</p>
        {FUNCTIONS.map((f) => (
          <div key={f.name}>
            <h3 style={{ margin: "0 0 4px" }}>{f.name}</h3>
            <p className="dim" style={{ margin: 0 }}>
              {f.text}
            </p>
          </div>
        ))}
        <p>
          More at{" "}
          <a href="https://zevs.app" target="_blank" rel="noreferrer">
            https://zevs.app
          </a>
        </p>
      </div>
      {question && ask && (
        <Modal
          title={question.title}
          onClose={() => setAsk(null)}
          footer={
            <>
              <button type="button" className="btn" onClick={() => setAsk(null)}>
                {ask.kind === "restart" ? "Later" : "Cancel"}
              </button>
              <button type="button" className="btn primary" onClick={() => void confirmed(ask)}>
                {yes}
              </button>
            </>
          }
        >
          <div className="col gap-12" data-testid="premium-question">
            {question.lines.map((line) => (
              <p key={line} style={{ margin: 0 }}>
                {line}
              </p>
            ))}
          </div>
        </Modal>
      )}
    </div>
  );
}
