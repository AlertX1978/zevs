// Zevs Premium in the web page: what `/api/premium/status` says, the box of the page Premium with the texts
// of spec 10.1, the question before a restart, and the part after `#` that the shop sends back.

export interface PremiumStatus {
  agent: "ok" | "silent";
  test_shop: boolean;
  clock_off_seconds: number;
  connection: {
    state: "none" | "waiting" | "connected";
    url: string;
    check: string;
    expires_at: number | null;
    name: string;
    account: string;
    error: string;
    trying_again: boolean;
    next_at: number | null;
  };
  licence: {
    state: "none" | "active" | "offline" | "paused" | "ended" | "moved" | "reconnect";
    reason: string;
    renewed_at: number | null;
    valid_until: number | null;
  };
  order: "none" | "awaiting_payment" | "confirming" | "review";
  package: {
    state:
      | "none"
      | "downloading"
      | "checking"
      | "ready"
      | "starting"
      | "active"
      | "failed"
      | "rolled_back"
      | "waiting_for_version";
    version: string;
    previous: string;
    done: number;
    total: number;
    error: string;
    numbers: { n?: number; m?: number };
    parts_down: string[];
    to?: "" | "previous" | "free";
    repairing?: boolean;
    removed?: boolean;
  };
  running: { id?: string; name: string; real_money: boolean; trained_model?: boolean }[];
  autopilot_running: number;
}

export type PremiumAction =
  | "get"
  | "code"
  | "reopen"
  | "reload"
  | "cancel"
  | "connect_code"
  | "pay"
  | "check"
  | "other_account"
  | "account"
  | "restart"
  | "later"
  | "disconnect"
  | "remove"
  | "connect"
  | "try_again"
  | "help";

export interface PremiumButton {
  action: PremiumAction;
  label: string;
  primary?: boolean;
}

export interface PremiumBox {
  id: string;
  title: string;
  text: string[];
  buttons: PremiumButton[];
}

const button = (action: PremiumAction, label: string, primary = false): PremiumButton => ({ action, label, primary });

export function formatDate(seconds: number | null): string {
  if (seconds === null) return "";
  return new Date(seconds * 1000).toLocaleDateString("en-GB", { day: "numeric", month: "long", year: "numeric" });
}

export function formatMb(bytes: number): string {
  return (bytes / (1024 * 1024)).toFixed(1);
}

export function reasonText(code: string, numbers: { n?: number; m?: number } = {}): string {
  switch (code) {
    case "disk_full":
      return `There is not enough space. Zevs needs ${numbers.n} MB, and ${numbers.m} MB are free.`;
    case "checksum":
      return "The file was damaged on the way.";
    case "signature":
      return "The file does not carry our signature, so Zevs refused it.";
    case "network":
      return "zevs.app could not be reached.";
    case "tls":
      return "The secure connection to zevs.app was changed on the way, for example by a company proxy or a virus scanner.";
    default:
      return `Error ${code}.`;
  }
}

const AGENT_SILENT: PremiumBox = {
  id: "agent_silent",
  title: "The licence service does not answer",
  text: ["Restart Zevs with Start Zevs. Your strategies are not affected."],
  buttons: [],
};

function rolledBack(s: PremiumStatus): PremiumBox {
  const back = s.package.to === "previous" ? "the version before" : "the free version";
  return {
    id: "rolled_back",
    title: "The new version did not start",
    text: [
      `Zevs went back to ${back}. Your strategies and data are unchanged.`,
      ...(s.package.repairing
        ? ["The files of this version were damaged on this computer. Zevs fetches them again and does not restart before they are there. This needs the internet."]
        : []),
    ],
    buttons: [button("try_again", "Try again", true), button("help", "Get help")],
  };
}

function ready(s: PremiumStatus): PremiumBox {
  const buttons = [button("restart", "Restart now", true), button("later", "Later")];
  if (s.package.previous) {
    return { id: "update_ready", title: `A new Premium version is ready: ${s.package.version}`, text: [], buttons };
  }
  return { id: "ready", title: `Premium ${s.package.version} is ready`, text: ["Zevs needs a short restart."], buttons };
}

// A refund that is asked for stops Premium until it is taken back or paid: nothing here may say that it
// goes on by itself.
export const REFUND_ASKED =
  "You asked for a refund. Premium is stopped. If you want to keep it, press Keep Premium in your account on zevs.app.";

const refundAsked = (s: Pick<PremiumStatus, "licence">): boolean =>
  s.licence.state === "ended" && s.licence.reason === "refund_requested";

function licenceBox(s: PremiumStatus, now: number): PremiumBox | null {
  const { state, reason, valid_until } = s.licence;
  if (state === "paused") {
    const first = "Zevs could not renew the licence for 14 days. Your strategies and positions run on as before.";
    // the clock is the reason: never "connect to the internet" then (the line above the box says what to do)
    const last = s.clock_off_seconds ? "" : " Connect to the internet and press Check now.";
    return { id: "paused", title: "Premium is paused", text: [first + last], buttons: [button("check", "Check now", true)] };
  }
  if (refundAsked(s)) {
    return {
      id: "refund_asked",
      title: "Premium is stopped",
      text: [REFUND_ASKED, "The free functions, running strategies and open positions go on. Your strategies, results and trained models stay."],
      buttons: [button("account", "Open my account", true), button("check", "Check now")],
    };
  }
  if (state === "ended") {
    return {
      id: "ended",
      title: "Your licence has ended",
      text: ["Premium is paused. Everything of the free version works. Your strategies and positions run on as before."],
      buttons: [button("account", "Open my account", true)],
    };
  }
  if (state === "moved" && reason === "disconnected") {
    return {
      id: "disconnected",
      title: "This computer is disconnected",
      text: ["Premium is paused here. Your strategies and positions run on as before."],
      buttons: [button("connect", "Connect this computer", true), ...(s.package.removed ? [] : [button("remove", "Remove Premium")])],
    };
  }
  if (state === "moved") {
    return {
      id: "moved",
      title: "Premium is on another computer now",
      text: ["You can bring it back here."],
      buttons: [button("connect", "Connect this computer", true)],
    };
  }
  if (state === "reconnect") {
    // a date that is over is never named: by then everything is locked
    const until =
      valid_until !== null && valid_until > now ? ` Premium works until ${formatDate(valid_until)}.` : " Premium is paused until then.";
    return {
      id: "reconnect",
      title: "Please connect this computer again",
      text: [`zevs.app does not know its last state, for example after a backup was restored.${until}`],
      buttons: [button("connect", "Connect again", true), button("other_account", "Use another account")],
    };
  }
  return null;
}

const LICENCE_REFUSED: PremiumBox = {
  id: "licence_refused",
  title: "Zevs could not check your licence",
  text: [
    "zevs.app says that you have a licence, but Zevs could not confirm it. Do not pay again. Press Check now. If this stays, open a ticket on zevs.app.",
  ],
  buttons: [button("check", "Check now", true), button("help", "Get help")],
};

const PART_DOWN: Record<string, string> = {
  lab: "Kronos AI-LAB did not start. Everything else works.",
  tools: "The web search of AutoPilot did not start. Everything else works.",
};

const LOST = ["network", "server_error", "bad_answer", "busy"];

export const ZEVS_SILENT = "Zevs does not answer. Wait a minute. If this stays, restart Zevs with Start Zevs.";

/** What `connection.error` means; "" when there is none. */
export function connectionError(s: {
  connection: { state?: PremiumStatus["connection"]["state"]; error: string; next_at?: number | null; trying_again?: boolean };
  licence?: Pick<PremiumStatus["licence"], "state" | "valid_until">;
}): string {
  const code = s.connection.error;
  if (s.connection.trying_again && LOST.includes(code)) {
    return "zevs.app could not be reached. Zevs tries again by itself for about one minute. You do not need to do anything.";
  }
  // Premium works: there is no button to press
  if (code === "licence_refused" && s.licence && (s.licence.state === "active" || s.licence.state === "offline")) {
    return `Zevs could not renew the licence. Premium works until ${formatDate(s.licence.valid_until)}. If this message stays, open a ticket on zevs.app.`;
  }
  switch (code) {
    case "":
      return "";
    case "code_invalid": {
      // while a connection is waited for there is no button "Get Premium"
      const again = s.connection.state === "waiting" ? "Open the page again" : "Get Premium";
      return `This code does not work. It may be old or already used. Press ${again} to get a new one.`;
    }
    case "move_limit":
      return `You have moved Premium five times in 30 days. The next move is possible on ${formatDate(s.connection.next_at ?? null)}. If you need it earlier, open a ticket on zevs.app.`;
    case "limited":
    case "busy":
      return "zevs.app is busy. Wait one minute, then try again.";
    case "network":
    case "too_slow":
    case "server_error":
    case "bad_answer":
      return "zevs.app could not be reached. Check your internet connection, then try again.";
    case "tls":
      return reasonText("tls");
    case "wrong_time":
      return "The clock of this computer is wrong. Set the date and time, then try again.";
    case "state_unknown":
    case "state_expired":
      return REFUSED;
    case "licence_refused":
      return LICENCE_REFUSED.text[0];
    case "state_changed":
      return "Something changed in the meantime, so nothing was restarted. Please look at this page again.";
    case "fetching_first":
      return "Zevs fetches a good copy first. Nothing was restarted. Press Try again when the download is done.";
    case "agent_slow":
      return "Zevs is still working on it. Look at this page again in a minute.";
    case "agent_busy":
      return "Zevs is waiting for zevs.app. Nothing was changed. Try again in a minute.";
    default:
      return `Something went wrong (error ${code}). Try again. If it stays, open a ticket on zevs.app.`;
  }
}

/** The one box of the page Premium: one box, one main button, and what did not work. */
export function premiumBox(s: PremiumStatus, tabBlocked = false, now = Date.now() / 1000): PremiumBox {
  const box = stateBox(s, tabBlocked, now);
  const trouble = box.id === LICENCE_REFUSED.id ? "" : connectionError(s);
  const down = s.package.parts_down.map((part) => PART_DOWN[part]).filter(Boolean);
  const lines = [...(trouble ? [trouble] : []), ...down];
  return lines.length ? { ...box, text: [...lines, ...box.text] } : box;
}

/** Zevs still serves the Premium pages after the wait for the free ones: a person loads them. */
export const LOAD_AGAIN: PremiumBox = {
  id: "load_again",
  title: "Load this page again",
  text: ["This page is still the one from before Premium was removed."],
  buttons: [{ action: "reload", label: "Load this page again", primary: true }],
};

/** While "Remove Premium" is on its way: until Zevs answers as the free version. */
export const REMOVING: PremiumBox = {
  id: "removing",
  title: "Removing Premium",
  text: ["Zevs goes back to the free version. This takes about 20 seconds."],
  buttons: [],
};

const REMOVED: PremiumBox = {
  id: "removed",
  title: "Premium is removed",
  text: ["Zevs runs as the free version. Your licence stays."],
  buttons: [button("restart", "Turn Premium on again", true)],
};

function stateBox(s: PremiumStatus, tabBlocked: boolean, now: number): PremiumBox {
  const p = s.package;
  if (s.agent === "silent") return p.state === "rolled_back" ? { ...rolledBack(s), buttons: [button("help", "Get help")] } : AGENT_SILENT;
  if (p.state === "starting") {
    return {
      id: "starting",
      title: "Zevs restarts",
      text: [
        "This takes about 20 seconds. If the new version does not start, Zevs goes back by itself. That can take up to 4 minutes.",
      ],
      buttons: [],
    };
  }
  if (p.state === "downloading") {
    return { id: "downloading", title: "Downloading Premium", text: [`${formatMb(p.done)} of ${formatMb(p.total)} MB`], buttons: [] };
  }
  if (p.state === "checking") {
    return { id: "checking", title: "Checking the download", text: ["Zevs checks the signature and every file."], buttons: [] };
  }
  if (s.connection.state === "waiting") {
    return {
      id: "waiting",
      title: "Continue in your browser",
      text: [
        tabBlocked
          ? `Press Open the page again. Check that zevs.app shows the number ${s.connection.check}.`
          : `We opened zevs.app in a new tab. Check that it shows the number ${s.connection.check}.`,
      ],
      buttons: [button("reopen", "Open the page again", true), button("code", "I have a code"), button("cancel", "Cancel")],
    };
  }
  // before the licence and payment boxes: never ask somebody who has paid to pay
  if (s.connection.error === "licence_refused" && (s.licence.state === "none" || s.licence.state === "paused")) {
    return LICENCE_REFUSED;
  }
  const licence = licenceBox(s, now);
  if (licence) return licence;
  if (p.state === "failed") {
    return {
      id: "failed",
      title: "Premium could not be installed",
      text: [reasonText(p.error, p.numbers), "Nothing was changed. Zevs works as before."],
      buttons: [button("try_again", "Try again", true), button("help", "Get help")],
    };
  }
  if (p.state === "rolled_back") return rolledBack(s);
  // the files are still here, so the agent says `ready`: never offer them as if they were new
  if (p.state === "ready") return p.removed ? REMOVED : ready(s);
  if (p.state === "waiting_for_version") {
    return {
      id: "no_package",
      title: `Premium for Zevs ${p.version} is not ready yet`,
      text: ["Zevs looks for it every hour. Until then the free functions work."],
      buttons: [button("check", "Check now", true)],
    };
  }
  if (s.licence.state === "offline") {
    return {
      id: "offline",
      title: `Premium works without internet until ${formatDate(s.licence.valid_until)}`,
      text: [`Zevs could not reach zevs.app since ${formatDate(s.licence.renewed_at)}.`],
      buttons: [button("check", "Check now", true)],
    };
  }
  // Premium runs, but there is no licence at all: its functions are locked, so it is not "on"
  if (p.state === "active" && s.licence.state === "none" && !(s.connection.state === "connected" && (s.order === "confirming" || s.order === "review"))) {
    return {
      id: "no_licence",
      title: "Premium is paused",
      text: ["There is no valid licence on this computer. Your strategies and positions run on as before."],
      buttons: [button("connect", "Connect this computer", true), button("check", "Check now")],
    };
  }
  if (p.state === "active" && s.licence.state !== "none") {
    return {
      id: "active",
      title: "Premium is on",
      text: [`Version ${p.version}. Licence renewed on ${formatDate(s.licence.renewed_at)}.`],
      buttons: [button("disconnect", "Disconnect this computer"), button("remove", "Remove Premium")],
    };
  }
  // a paid licence without a package on this computer: never ask to pay again
  if (s.licence.state === "active") {
    return {
      id: "fetching",
      title: "Zevs fetches Premium",
      text: ["Your licence is active. Zevs gets the files of Premium from zevs.app. This needs the internet."],
      buttons: [button("check", "Check now", true)],
    };
  }
  if (s.connection.state === "connected") {
    if (s.order === "confirming") {
      return {
        id: "payment_seen",
        title: "We see your payment",
        text: ["It is being confirmed on the network. This takes a few minutes."],
        buttons: [button("check", "Check now", true)],
      };
    }
    if (s.order === "review") {
      return {
        id: "payment_review",
        title: "We are looking at your payment",
        text: [
          "The amount or the time was not as expected. You do not need to pay again. We write to you in your ticket on zevs.app.",
        ],
        buttons: [button("account", "Open my account", true)],
      };
    }
    return {
      id: "not_paid",
      title: "Waiting for your payment",
      text: [
        `This computer is connected to ${s.connection.account}. When your payment is confirmed, Zevs downloads Premium by itself. You can close this page.`,
        "Did you pay with another e-mail address? Then do not pay again. Press Use another account.",
      ],
      buttons: [button("pay", "Open the payment page", true), button("check", "Check now"), button("other_account", "Use another account")],
    };
  }
  return {
    id: "not_connected",
    title: "Get Premium",
    text: [
      "Premium adds AutoPilot, the Assistant, Kronos AI-LAB and access for AI apps. You pay once on zevs.app. Your strategies and data stay on this computer.",
      "The AI functions need your own account at an AI provider, which you pay there.",
    ],
    buttons: [button("get", "Get Premium", true), button("code", "I have a code")],
  };
}

/** Asked before "Remove Premium": what goes, what a trained model means then, and the restart question. */
export function removeQuestion(s: Pick<PremiumStatus, "running" | "autopilot_running">): Question {
  const trained = s.running.filter((r) => r.trained_model).map(
    (r) => `${r.name} uses a model you trained. It keeps running and you can stop it. You cannot change, test or deploy it again without Premium.`,
  );
  const autopilot = s.autopilot_running
    ? ["An AutoPilot search is running. It stops. You can resume it when Premium is on again."]
    : [];
  return { title: "Remove Premium?", lines: [REMOVE_TEXT, ...trained, ...runningLines(s), ...autopilot] };
}

export const ACCOUNT_URL = "https://zevs.app/account";
export const HELP_URL = "https://zevs.app/account/tickets/new";

/** A click that the API refused. `message` is the API's own sentence, for the words that are not about zevs.app. */
export function refusedText(code: string, message: string): string {
  if (code === "agent_silent") return SILENT;
  if (code === "busy" || code === "inbox") return message;
  // the page's own requests to Zevs: zevs.app is not the one that is missing
  if (code === "network" || code === "network_error" || /^http_5\d\d$/.test(code)) return ZEVS_SILENT;
  return connectionError({ connection: { error: code } });
}

export const FAST_POLL_MS = 2000;
export const PAYMENT_POLL_MS = 15000;
export const IDLE_POLL_MS = 60000;

/** How long until the page asks the status again: often only while something is going on. */
export function pollMs(s: PremiumStatus | null): number {
  if (!s) return FAST_POLL_MS;
  const moving = ["downloading", "checking", "starting"].includes(s.package.state);
  if (moving || s.connection.state === "waiting" || s.connection.trying_again || s.package.repairing) return FAST_POLL_MS;
  if (s.connection.state === "connected" && s.licence.state === "none") return PAYMENT_POLL_MS;
  // "Zevs fetches Premium": the download starts within seconds
  if (s.licence.state === "active" && s.package.state === "none") return FAST_POLL_MS;
  return IDLE_POLL_MS;
}

type Pack = Pick<PremiumStatus["package"], "state" | "removed">;

/** After a restart (also one asked for in another tab), or when Premium has gone, the page in the browser is old. */
export function needsReload(before: Pack | null, now: Pack): boolean {
  if (before === null) return false;
  return (
    (before.state === "starting" && now.state !== "starting") ||
    (before.state === "active" && now.state === "none") ||
    (before.state !== "active" && now.state === "active")
  );
}

/** Premium was removed while this page showed it on (here or in another tab). */
export function removedUnderThePage(before: Pack | null, now: Pack): boolean {
  return !!before && before.state !== "none" && !before.removed && !!now.removed;
}

export const CODE_FIELD_TEXT = "Type the code that zevs.app shows. It starts with CONN. Never give this code to anybody.";
export const CODE_FIELD_BUTTON = button("connect_code", "Connect", true);

/** The line above the box while the clock of this computer is wrong. */
export function clockLine(s: PremiumStatus): string | null {
  const off = Math.abs(s.clock_off_seconds);
  if (!off) return null;
  const units: [number, string][] = [[86400, "day"], [3600, "hour"], [60, "minute"]];
  const [size, name] = units.find(([length]) => off >= length) ?? [60, "minute"];
  const count = Math.max(1, Math.round(off / size));
  const paused = s.licence.state === "paused" ? " Premium is paused until then." : "";
  return `The clock of this computer is wrong by ${count} ${name}${count === 1 ? "" : "s"}. Set the date and time, then press Check now.${paused}`;
}

export const LINE_KEY = "zevs.premium.line";

/** What the yellow line needs of a status, kept for the next page. */
export function lineState(s: PremiumStatus): string {
  return JSON.stringify({ state: s.licence.state, valid_until: s.licence.valid_until });
}

export function storedLine(text: string | null, now: number): string | null {
  try {
    const licence = JSON.parse(text ?? "null") as Pick<PremiumStatus["licence"], "state" | "valid_until"> | null;
    return licence ? internetLine({ licence: { ...licence, reason: "", renewed_at: null } }, now) : null;
  } catch {
    return null;
  }
}

/** The yellow line on all pages, from 3 days before the end; never while a refund is asked (state `ended`). */
export function internetLine(s: Pick<PremiumStatus, "licence">, now: number): string | null {
  const { state, valid_until } = s.licence;
  if ((state !== "active" && state !== "offline") || valid_until === null) return null;
  // a date that is over (a line kept from days ago) is not shown
  if (valid_until <= now || valid_until - now > 3 * 86400) return null;
  return `Premium needs the internet until ${formatDate(valid_until)}.`;
}

export interface Question {
  title: string;
  lines: string[];
}

/** What a restart means for the strategies that run; none when none does. */
function runningLines(s: Pick<PremiumStatus, "running">): string[] {
  const n = s.running.length;
  if (!n) return [];
  const names = s.running.map((r) => r.name).join(", ");
  const real = s.running.filter((r) => r.real_money).length;
  let first = n === 1 ? `1 strategy is running: ${names}.` : `${n} strategies are running: ${names}.`;
  if (real && n === 1) first += " It uses real money.";
  else if (real === 1) first += " One of them uses real money.";
  else if (real) first += ` ${real} of them use real money.`;
  return [
    first,
    n === 1
      ? "It keeps running during the restart. Its stop loss and take profit keep working."
      : "They keep running during the restart. Stop loss and take profit keep working.",
    `For about 20 seconds you cannot open Zevs, stop ${n === 1 ? "the" : "a"} strategy or use the kill switch.`,
  ];
}

/** Asked before a restart when a strategy runs; null when none does. */
export function restartQuestion(s: Pick<PremiumStatus, "running" | "autopilot_running">): Question | null {
  if (!s.running.length) return null;
  const lines = [
    ...runningLines(s),
    "If the new version does not start, Zevs goes back by itself. That can take up to 4 minutes. In that time you can close positions on Bybit.",
  ];
  if (s.autopilot_running) lines.push("An AutoPilot search is running. You can resume it afterwards.");
  return { title: "Restart Zevs now?", lines };
}

/** Whether a question that showed `shown` still says everything that runs in `now`. */
export function sameRunning(shown: Pick<PremiumStatus, "running" | "autopilot_running">, now: Pick<PremiumStatus, "running" | "autopilot_running">): boolean {
  const key = (s: typeof shown) =>
    JSON.stringify([s.running.map((r) => [r.id ?? "", r.name, r.real_money, !!r.trained_model]).sort(), s.autopilot_running > 0]);
  return key(shown) === key(now);
}

export const DISCONNECT_TEXT =
  "Premium pauses on this computer. You can connect it again, or connect another one. Five moves in 30 days are possible.";
export const REMOVE_TEXT = "Zevs goes back to the free version. Your runs, forks and settings stay on this computer.";

// ------------------------------------------------------------------ the page /premium/connect

export const CONNECT_PATH = "/premium/connect";
export const PAYMENT_URL = "https://zevs.app/buy";
export const CONNECTING = "Connecting this computer ...";
export const CONNECTED = "This computer is connected.";
export const NEXT_PAYMENT = "Next: the payment page.";
export const REFUSED =
  "This link was not started by this Zevs. Nothing was connected. Open the page Premium here and press Get Premium.";

export const PENDING_KEY = "zevs-premium-connect";
const PENDING_SECONDS = 600;

export interface Pending {
  code: string;
  state: string;
}

export interface Store {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

/** `#code=CONN-...&state=...` */
export function parseFragment(hash: string): Pending | null {
  const found = new URLSearchParams(hash.replace(/^#/, ""));
  const code = found.get("code") ?? "";
  const state = found.get("state") ?? "";
  if (!/^[A-Za-z0-9-]{1,64}$/.test(code) || !/^[A-Za-z0-9_-]{1,64}$/.test(state)) return null;
  return { code, state };
}

/** The code waits while Zevs asks for the password, at most 10 minutes. */
export function keepPending(store: Store, pending: Pending, now: number): void {
  store.setItem(PENDING_KEY, JSON.stringify({ ...pending, at: now }));
}

export function readPending(store: Store, now: number): Pending | null {
  try {
    const kept = JSON.parse(store.getItem(PENDING_KEY) ?? "null") as (Pending & { at: number }) | null;
    if (kept && now - kept.at >= 0 && now - kept.at < PENDING_SECONDS) return { code: kept.code, state: kept.state };
  } catch {
    /* not ours: dropped */
  }
  store.removeItem(PENDING_KEY);
  return null;
}

export function forgetPending(store: Store): void {
  store.removeItem(PENDING_KEY);
}

/** Where the login page goes after the password. */
export function afterLogin(store: Store, now: number): string {
  return readPending(store, now) ? CONNECT_PATH : "/strategies";
}

/** Only somebody without a licence and without a payment on the way is sent to the payment page. */
export function goesToPayment(s: Pick<PremiumStatus, "licence" | "order" | "connection">): boolean {
  return s.licence.state === "none" && (s.order === "none" || s.order === "awaiting_payment") && !s.connection.error;
}

export const NOT_CONNECTED = "This computer was not connected. Open the page Premium here and press Get Premium.";
export const SILENT = "The licence service does not answer. Restart Zevs with Start Zevs. Your strategies are not affected.";
export const ASK_AGAIN_MS = 2000;
export const WAIT_AT_MOST_MS = 180000;

export type ConnectResult =
  | { kind: "working" }
  | { kind: "waiting"; text: string }
  | { kind: "failed"; text: string }
  | { kind: "connected"; pay: boolean; note?: string };

/** While Zevs tries the code again by itself the page asks again; a request that fails ends nothing. */
export async function waitForConnection(
  first: PremiumStatus | null,
  read: () => Promise<PremiumStatus>,
  show: (result: ConnectResult) => void,
  sleep: (ms: number) => Promise<unknown>,
  now: () => number,
): Promise<ConnectResult> {
  let status = first;
  const until = now() + WAIT_AT_MOST_MS;
  // without a first answer nothing is known yet: it is asked for like the later ones
  while ((!status || status.connection.trying_again) && now() < until) {
    if (status) show({ kind: "waiting", text: connectionError(status) });
    await sleep(ASK_AGAIN_MS);
    try {
      status = await read();
    } catch {
      /* asked again in a moment */
    }
  }
  if (!status || status.agent === "silent") return { kind: "failed", text: SILENT };
  // after the longest wait nothing is promised any more
  const text = connectionError({ ...status, connection: { ...status.connection, trying_again: false } });
  if (!text && status.connection.state === "connected") {
    const note = refundAsked(status) ? { note: REFUND_ASKED } : {};
    return { kind: "connected", pay: goesToPayment(status), ...note };
  }
  return { kind: "failed", text: text || NOT_CONNECTED };
}
