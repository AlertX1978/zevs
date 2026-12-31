// Pure logic of the Settings feature (mode switching, exchange keys, Demo paper account):
// validators, typed-phrase matching, mode-change consequences, error-code -> message mapping and
// display helpers. No React, no network and no runtime imports, so `npm test` covers it directly.
//
// Secrets: nothing in this file ever returns, logs or formats the value of a key, secret or password;
// the validators only report *which rule* failed.

import type { Environment, KeyEnvironment, KeyTestResponse, KeyStatus, MarketDeployment, ModeInfo } from "./types";
import { needsRestartFallback } from "./feeds.ts";
import { twoNodeRefusal } from "./two-nodes.ts";

// ------------------------------------------------------------------ constants

/** Typed confirmation for every real-money action (exact, case-sensitive, no trimming). */
export const MAINNET_PHRASE = "TRADE REAL MONEY ON MAINNET";

export const MODE_LABEL: Record<Environment, string> = { demo: "Demo", testnet: "Testnet", mainnet: "Mainnet" };

export const KEY_ENVIRONMENTS: KeyEnvironment[] = ["testnet", "mainnet"];

export const RESTART_HINT = "about 10–40 s";

export function phraseMatches(input: string): boolean {
  return input === MAINNET_PHRASE;
}

// ----------------------------------------------------------------- mode state

/** The mode the node is running, or (node silent) the stored choice; null while neither is known. */
export function activeMode(mode: ModeInfo): Environment | null {
  return mode.running ?? mode.selected;
}

/** One-time migration: no settings.json yet, the node runs its legacy .env mode until the user chooses. */
export function isMigrationPending(mode: ModeInfo): boolean {
  return mode.migration_pending === true || mode.selected === null;
}

/** The node runs another mode than the selected one, publishes status and follows the platform settings. */
export function isSwitching(mode: ModeInfo): boolean {
  return !mode.locked && mode.node_available && mode.selected !== null && mode.running !== null && mode.running !== mode.selected;
}

/** After this long a switch that has not been applied is reported as stalled and the fast poll stops. */
export const SWITCH_TIMEOUT_MS = 120_000;

export type SwitchPhase = "idle" | "switching" | "stalled";

/** `elapsedMs` = time since the switch was first seen (null = not tracked). */
export function switchPhase(mode: ModeInfo, elapsedMs: number | null): SwitchPhase {
  if (!isSwitching(mode)) return "idle";
  return elapsedMs !== null && elapsedMs >= SWITCH_TIMEOUT_MS ? "stalled" : "switching";
}

/** Demo means local paper trading unless the node takes its mode from .env (Bybit demo trading). */
export function isPaperMode(mode: ModeInfo): boolean {
  if (mode.running === "demo") return mode.running_paper;
  if (mode.running === null) return mode.selected === "demo" && mode.source !== "env";
  return false;
}

export interface ModeBannerInfo {
  /** colour family of the banner */
  tone: Environment;
  label: string;
  sub: string;
  switching: boolean;
  /** a switch the node has not applied after SWITCH_TIMEOUT_MS */
  stalled: boolean;
  /** the one-time migration: the user has to choose a mode */
  needsChoice: boolean;
}

export function modeBannerInfo(mode: ModeInfo, stalled = false): ModeBannerInfo {
  const base = { switching: false, stalled: false, needsChoice: false };
  const runLabel = mode.running ? MODE_LABEL[mode.running] : null;
  if (isMigrationPending(mode)) {
    return {
      ...base,
      tone: mode.running === "mainnet" ? "mainnet" : "testnet",
      label: "CHOOSE THE MODE",
      sub: runLabel ? `one-time migration: the node runs ${runLabel} from .env until you choose` : "one-time migration: choose the mode in Settings",
      needsChoice: true,
    };
  }
  const selected = mode.selected as Environment;
  if (isSwitching(mode)) {
    const running = mode.running as Environment;
    const tone: Environment = selected === "mainnet" || running === "mainnet" ? "mainnet" : "testnet";
    if (stalled) {
      return {
        ...base,
        tone,
        label: `MODE NOT APPLIED (${selected.toUpperCase()})`,
        sub: `node did not apply the mode after ${SWITCH_TIMEOUT_MS / 60000} min - check the node (still running ${MODE_LABEL[running]})`,
        stalled: true,
      };
    }
    return { ...base, tone, label: `SWITCHING TO ${selected.toUpperCase()}…`, sub: `node restarting (still running ${MODE_LABEL[running]})`, switching: true };
  }
  const active = activeMode(mode) ?? selected;
  if (active === "mainnet") return { ...base, tone: "mainnet", label: "MAINNET — REAL FUNDS", sub: "orders go to the real exchange account" };
  if (active === "testnet") return { ...base, tone: "testnet", label: "TESTNET", sub: "Bybit testnet — virtual funds" };
  if (isPaperMode(mode)) return { ...base, tone: "demo", label: "DEMO · PAPER", sub: "simulated account — no exchange orders" };
  return { ...base, tone: "demo", label: "DEMO", sub: "Bybit demo trading (mode taken from .env)" };
}

// ----------------------------------------------------------------- validators

export type CredentialCheck = "ok" | "empty" | "too_short" | "too_long" | "bad_chars";

/** Surrounding whitespace (copy/paste) is dropped before validation and before sending. */
export function cleanSecret(v: string): string {
  return v.trim();
}

function checkCharset(raw: string, charset: RegExp, min: number, max: number): CredentialCheck {
  const v = cleanSecret(raw);
  if (v.length === 0) return "empty";
  if (!charset.test(v)) return "bad_chars";
  if (v.length < min) return "too_short";
  if (v.length > max) return "too_long";
  return "ok";
}

const EXCHANGE_CHARS = /^[A-Za-z0-9_-]+$/;

/** Bybit API key / secret: 12-128 characters of [A-Za-z0-9_-]. */
export function checkExchangeCredential(raw: string): CredentialCheck {
  return checkCharset(raw, EXCHANGE_CHARS, 12, 128);
}

/** Message for a failed check; never contains the value. `empty` yields null (no nagging before typing). */
export function credentialMessage(c: CredentialCheck, label: string, rule: string): string | null {
  switch (c) {
    case "ok":
    case "empty":
      return null;
    case "too_short":
      return `${label} is too short (${rule}).`;
    case "too_long":
      return `${label} is too long (${rule}).`;
    case "bad_chars":
      return `${label} contains characters that are not allowed (${rule}).`;
  }
}

export const EXCHANGE_RULE = "12–128 characters: letters, digits, _ and -";

export interface ExchangeKeyFormInput {
  env: KeyEnvironment;
  apiKey: string;
  apiSecret: string;
  password: string;
  phrase: string;
}

export interface KeyFormState {
  valid: boolean;
  keyMessage: string | null;
  secretMessage: string | null;
}

export function exchangeKeyFormState(f: ExchangeKeyFormInput): KeyFormState {
  const k = checkExchangeCredential(f.apiKey);
  const s = checkExchangeCredential(f.apiSecret);
  const valid = k === "ok" && s === "ok" && f.password.length > 0 && (f.env !== "mainnet" || phraseMatches(f.phrase));
  return {
    valid,
    keyMessage: credentialMessage(k, "API key", EXCHANGE_RULE),
    secretMessage: credentialMessage(s, "API secret", EXCHANGE_RULE),
  };
}

export interface PaperLimits {
  min_balance: number;
  max_balance: number;
  max_leverage: number;
}

export interface PaperInputCheck {
  balance: number | null;
  leverage: number | null;
  balanceMessage: string | null;
  leverageMessage: string | null;
  valid: boolean;
}

export function checkPaperInputs(balanceRaw: string, leverageRaw: string, limits: PaperLimits): PaperInputCheck {
  const b = balanceRaw.trim() === "" ? NaN : Number(balanceRaw.trim());
  const l = leverageRaw.trim() === "" ? NaN : Number(leverageRaw.trim());
  let balanceMessage: string | null = null;
  let leverageMessage: string | null = null;
  if (!Number.isFinite(b) || b < limits.min_balance || b > limits.max_balance) {
    balanceMessage = `Starting balance must be between ${limits.min_balance} and ${limits.max_balance.toLocaleString("en-US")} USDT.`;
  }
  if (!Number.isInteger(l) || l < 1 || l > limits.max_leverage) {
    leverageMessage = `Leverage must be a whole number from 1 to ${limits.max_leverage}.`;
  }
  return {
    balance: balanceMessage ? null : b,
    leverage: leverageMessage ? null : l,
    balanceMessage,
    leverageMessage,
    valid: balanceMessage === null && leverageMessage === null,
  };
}

// ------------------------------------------------------- mode-change consequences

export interface ModeChangeInput {
  /** the mode the node runs now (null = unknown) */
  from: Environment | null;
  to: Environment;
  /** the active deployment; null = none; "unknown" = not loaded yet */
  deployment: { name: string; environment: Environment; placesOrders: boolean; dryRun: boolean } | null | "unknown";
  /** are API keys set for the target (null = not applicable / unknown) */
  targetKeysSet: boolean | null;
  fromPaper: boolean;
  /** SwitchInfo.password_required */
  passwordRequired: boolean;
  /** SwitchInfo.open_positions (null = not reported: treated as unknown) */
  openPositions: { count: number | null; ids: string[] } | null;
}

export interface ModeChangeConsequences {
  severity: "warn" | "bad";
  items: string[];
  needsPassword: boolean;
  needsPhrase: boolean;
  /** the deployment (if any) is known: the confirm button may be enabled */
  deploymentKnown: boolean;
  /** a real order-placing deployment would be stopped while positions are (or may be) open */
  needsAck: boolean;
}

export function modeChangeConsequences(i: ModeChangeInput): ModeChangeConsequences {
  const items: string[] = [];
  const real = i.to === "mainnet";
  const dep = i.deployment === "unknown" ? null : i.deployment;
  const stops = !!dep && dep.environment !== i.to;
  const open = i.openPositions ?? { count: null, ids: [] };
  const needsAck = stops && !!dep && dep.placesOrders && !dep.dryRun && dep.environment !== "demo" && (open.count === null || open.count > 0);
  if (real) items.push("REAL FUNDS: the node will trade on the Bybit mainnet with your real account.");
  if (i.deployment === "unknown") {
    items.push("Checking for an active deployment…");
  } else if (!dep) {
    items.push("No deployment is active, so nothing needs to be stopped.");
  } else if (stops) {
    items.push(
      `The active deployment (${dep.name}, ${MODE_LABEL[dep.environment]}) is stopped first. A deployment never follows a mode change; deploy again in the new mode if you want it.`,
    );
  } else {
    items.push(`The active deployment (${dep.name}) already targets ${MODE_LABEL[i.to]}, so it is NOT stopped.`);
  }
  items.push(`The trading node restarts into ${MODE_LABEL[i.to]} (${RESTART_HINT}); balances and live data are briefly unavailable.`);
  if (real) {
    items.push(
      i.targetKeysSet === false
        ? "No mainnet API keys are set: the node will run data-only on mainnet until you add them (Settings → API keys)."
        : "The mainnet API key pair (Settings → API keys) is used by the node.",
    );
  } else if (i.to === "testnet") {
    items.push(
      i.targetKeysSet === false
        ? "No testnet API keys are set: the node will run data-only on testnet until you add them."
        : "The testnet API key pair (virtual funds) is used by the node.",
    );
  } else {
    items.push("No API keys are needed: fills are simulated locally and no order is ever sent to an exchange.");
  }
  if (i.from !== null && i.from !== "demo") {
    items.push(
      `Open positions on the ${MODE_LABEL[i.from]} exchange account stay open and UNPROTECTED after the stop: stop loss / take profit are checks inside the strategy, not exchange orders. Close them first (Deploy → Stop & flatten) if you want them closed.`,
    );
  } else if (i.from === "demo" && i.fromPaper) {
    items.push("The paper account is carried over: positions open at the restart are closed at the last mark price, orders are discarded.");
  }
  if (real) {
    items.push(
      "Switching the mode starts no strategy. A mainnet deployment needs an API key pair and Real-money trading switched on in Settings.",
    );
  }
  return {
    severity: real || needsAck ? "bad" : "warn",
    items,
    needsPassword: real || i.passwordRequired,
    needsPhrase: real,
    deploymentKnown: i.deployment !== "unknown",
    needsAck,
  };
}

/** `open_positions` of a 409 open_positions_ack_required body. */
export function parseOpenPositions(payload: Record<string, unknown>): { count: number | null; ids: string[] } | null {
  const op = payload.open_positions;
  if (!op || typeof op !== "object") return null;
  const o = op as { count?: unknown; ids?: unknown };
  return {
    count: typeof o.count === "number" ? o.count : null,
    ids: Array.isArray(o.ids) ? o.ids.filter((x): x is string => typeof x === "string").slice(0, 20) : [],
  };
}

// -------------------------------------------------------------- error mapping

/** Structural subset of ApiError (kept structural so this module has no runtime import). */
export interface ErrorLike {
  status: number;
  code: string;
  message: string;
  retryAfter: number | null;
  payload: Record<string, unknown>;
}

export type ErrorKind =
  | "password"
  | "rate_limited"
  | "gate"
  | "locked"
  | "node"
  | "secrets"
  | "deployment_active"
  | "phrase"
  | "no_keys"
  | "validation"
  | "csrf"
  | "ack"
  | "settings"
  | "network"
  | "other";

export interface MappedError {
  kind: ErrorKind;
  code: string;
  message: string;
}

export function isErrorLike(e: unknown): e is ErrorLike {
  return typeof e === "object" && e !== null && "status" in e && "code" in e && "payload" in e;
}

/** GET /api/settings answered 500 settings_unreadable (corrupt settings.json): offer the repair card. */
export function isSettingsUnreadable(e: unknown): boolean {
  return isErrorLike(e) && e.code === "settings_unreadable";
}

function waitText(secs: number | null): string {
  if (secs === null || !Number.isFinite(secs) || secs <= 0) return "a little while";
  return secs >= 120 ? `${Math.ceil(secs / 60)} min` : `${Math.ceil(secs)} s`;
}

/** Validation paths only (never the server's per-field text, which could echo input). */
function validationPaths(payload: Record<string, unknown>): string {
  const d = payload.details;
  if (!Array.isArray(d)) return "";
  const paths: string[] = [];
  for (const x of d.slice(0, 4)) {
    const p = x && typeof x === "object" ? (x as { path?: unknown }).path : undefined;
    const s = Array.isArray(p) ? p.join(".") : typeof p === "string" ? p : "";
    if (s) paths.push(s);
  }
  return paths.length ? ` (${paths.join(", ")})` : "";
}

/**
 * Patch D70 round 2: the order-placing mainnet deployments that are still active while the switch is OFF. They start
 * trading as soon as it is turned on, so the page says so before the click (a note, never a confirmation step).
 */
export function deploymentsThatWillStart(gate: { switch?: { on: boolean; blocked_off_by?: { id: string; strategy_name?: string | null }[] } } | null | undefined): { id: string; strategy_name?: string | null }[] {
  const sw = gate?.switch;
  return sw && !sw.on ? (sw.blocked_off_by ?? []) : [];
}

export function mapSettingsError(e: ErrorLike): MappedError {
  const code = e.code;
  const m = (kind: ErrorKind, message: string): MappedError => ({ kind, code, message });
  switch (code) {
    case "invalid_password":
      return m("password", "Wrong password. Enter the platform password you sign in with.");
    case "rate_limited":
      return m("rate_limited", `Too many attempts or requests. Try again in ${waitText(e.retryAfter)}.`);
    case "mainnet_env_gate":
      return m("gate", "Real-money trading is off. Turn it on in the Real-money trading card in Settings, then try again.");
    case "mainnet_trading_deployments_active":
      // the API's own text names the deployments; the page adds only the link to Deploy
      return m("deployment_active", e.message || "Real-money trading cannot be turned off while an order-placing mainnet deployment is active. Stop it first.");
    case "recording_in_use":
      // the API names the deployment and says "Nothing was changed."
      return m("deployment_active", e.message || "A deployed strategy uses second candles. Switching recording off would stop its candles at the node's next start. Stop it first. Nothing was changed.");
    case "mainnet_node_unavailable":
      return m("node", "The mainnet node is not configured on this API, so there is nothing to switch.");
    case "mainnet_settings_unwritable":
      return m("settings", "The mainnet node's settings could not be written. Nothing was changed.");
    case "mode_locked":
      return m("locked", "The mode is locked: the node takes it from .env (BYBIT_ENVIRONMENT), so it cannot be changed here.");
    case "node_status_unavailable":
      return m("node", "The trading node is not publishing its status, so the mode cannot be switched blind. Check that the node is running and try again.");
    case "secrets_unavailable":
      return m("secrets", "The encrypted key store is unavailable (PLATFORM_SECRETS_KEY is missing or wrong in .env). Keys cannot be saved or read.");
    case "deployment_active":
      return m("deployment_active", "An order-placing deployment is active on this environment. Stop it first (Deploy → Stop deployment), then retry.");
    case "mainnet_confirmation_required":
      return m("phrase", `The confirmation phrase was not accepted. Type it exactly: ${MAINNET_PHRASE}`);
    case "no_keys":
    case "no_key":
      return m("no_keys", "There is no stored key to use (an .env fallback cannot be tested or deleted here).");
    case "restart_ack_required":
      return m("ack", "Saving restarts the node while a deployment is active. Tick the acknowledgement and confirm again.");
    case "instrument_not_offered":
    case "bad_market_data":
      return m("validation", `The market-data settings were rejected${e.message ? `: ${e.message}` : ""}.`);
    case "open_positions_ack_required":
      return m("ack", "Open positions would stay open and unprotected on the exchange. Close them first (Deploy → Stop & flatten), or tick the acknowledgement and confirm again.");
    case "settings_unreadable":
      return m("settings", `settings.json is unreadable${e.message ? `: ${e.message}` : ""}. The node meanwhile runs in Demo (paper) mode.`);
    case "http_403":
      return m("csrf", "Your session expired or the page is stale. Reload the page and try again.");
    case "validation_error":
      return m("validation", `The server rejected the input${validationPaths(e.payload)}. Check the field rules.`);
    case "network_error":
      return m("network", "Cannot reach the platform API (network error).");
    case "http_401":
      return m("other", "Not authenticated.");
    case "mode_moved_to_mainnet_node":
      // Patch D62b: a page that was open before the second node existed
      return m("other", twoNodeRefusal(e)?.message ?? e.message);
    default:
      return m("other", e.message || `Request failed (HTTP ${e.status}).`);
  }
}

export interface DeployErrorInfo {
  code: string;
  message: string;
  /** offer a link to Settings */
  settingsLink: boolean;
}

/** Patch D44: the refusal code of a deployment that needs a newer node than the running one. */
export const NODE_NEEDS_RESTART_CODE = "node_needs_restart";
const NODE_NEEDS_RESTART_FALLBACK =
  "This strategy needs a feature the running node does not support yet (a Kronos forecast or a Volume Profile on an additional timeframe of the Bars block).";

/** Patch D44: the points the wizard adds under the API's own message of `node_needs_restart`. */
export const NODE_NEEDS_RESTART_POINTS: readonly string[] = [
  "The node must be restarted into the new image first. That is your decision: nothing here restarts it.",
  "A paper-mode restart clears the sandbox position and the Monitor history, so check your open positions first.",
  "Nothing was deployed.",
];

/** Errors of POST /api/deployments that the new Settings model introduces; null = not one of them. */
export function mapDeployError(e: ErrorLike): DeployErrorInfo | null {
  switch (e.code) {
    case "environment_mismatch":
      return {
        code: e.code,
        message: "The active mode changed while this page was open. Deployments always follow the mode set in Settings: review the target and try again.",
        settingsLink: true,
      };
    case "paper_currency":
      return {
        code: e.code,
        message: "Order-placing Demo (paper) deployments are limited to USDT-quoted contracts (for example BTCUSDT-LINEAR.BYBIT). Pick a USDT instrument or use dry-run.",
        settingsLink: false,
      };
    case "sizing_leverage_paper":
      return {
        code: e.code,
        message: "Demo (paper) sizes with the paper account leverage from Settings; the sizing leverage cannot be set per deployment here.",
        settingsLink: true,
      };
    case "second_candles_switched_off_in_settings":
      return { code: e.code, message: e.message, settingsLink: true };
    case "second_candles_not_recorded":
      return {
        code: e.code,
        message: e.message || "This strategy needs second candles that are not recorded for the instrument. Enable them in Settings → Market data, or pick another interval.",
        settingsLink: true,
      };
    case "node_needs_restart":
      // Patch D44: the strategy needs a node feature the running node does not publish (Kronos / Volume Profile on an additional timeframe)
      return {
        code: e.code,
        // the API client fills an empty message with "Request failed (HTTP 409).": that is not the API's own text
        message: (e.message && !/^Request failed \(HTTP \d+\)\.$/.test(e.message) ? e.message : "") || needsRestartFallback(e.payload?.needs) || NODE_NEEDS_RESTART_FALLBACK,
        settingsLink: false,
      };
    case "no_api_keys":
      return {
        code: e.code,
        message: "This strategy places orders but no API key pair is set for the active mode. Add the keys in Settings, or use dry-run.",
        settingsLink: true,
      };
    default:
      // Patch D62b: the refusals of the second (mainnet) node
      return twoNodeRefusal(e);
  }
}

// ----------------------------------------------------------- display helpers

export type KeyLike = Pick<KeyStatus, "set" | "last4" | "saved_at" | "source">;

/** `set · …ab12 · saved <time>` | `using the fallback ... from .env` | `not set` */
export function describeKey(k: KeyLike, fmtTime: (epochSeconds: number) => string, envLabel = "the fallback pair from .env", unsetLabel = "not set"): string {
  if (!k.set) return unsetLabel;
  if (k.source === "env") return `using ${envLabel}`;
  const parts = ["set", `…${k.last4 ?? "????"}`];
  if (k.saved_at) parts.push(`saved ${fmtTime(k.saved_at)}`);
  return parts.join(" · ");
}

export interface TestedLike {
  ok: boolean;
  checked_at: number | null;
  error_code: string | null;
}

export function describeTested(t: TestedLike | null | undefined, fmtTime: (epochSeconds: number) => string): { ok: boolean | null; text: string } {
  if (!t) return { ok: null, text: "never tested" };
  const when = t.checked_at ? ` · ${fmtTime(t.checked_at)}` : "";
  if (!t.ok && KEYS_NOT_JUDGED.has(t.error_code ?? "")) return { ok: null, text: `last test got no answer about the keys: ${t.error_code}${when}` };
  return t.ok ? { ok: true, text: `last test OK${when}` } : { ok: false, text: `last test failed: ${t.error_code ?? "error"}${when}` };
}

/** The one line beside the key fields: regional Bybit sites are not supported. */
export const KEYS_ACCOUNTS_LINE = "Works with accounts from bybit.com.";

/** Beside the save button: saving asks Bybit once by itself. */
export const KEYS_CHECK_LINE = "After saving, Zevs checks the keys with one read-only request to Bybit.";

/** Answers that judge nothing about the keys: Bybit was not reached, or could not say. */
const KEYS_NOT_JUDGED = new Set(["timeout", "connection_error", "exchange_unavailable", "rate_limited", "bad_response", "http_error", "unexpected_redirect", "timestamp_out_of_window"]);

/** What to show after "Test connection" (exchange). */
export function describeKeyTest(r: KeyTestResponse): { ok: boolean; kind: "ok" | "warn" | "bad"; title: string; lines: string[] } {
  if (!r.ok) {
    const lines = [`${r.error.code}: ${r.error.message}`];
    if (!KEYS_NOT_JUDGED.has(r.error.code)) return { ok: false, kind: "bad", title: "Test failed", lines };
    return { ok: false, kind: "warn", title: "Not checked", lines: [...lines, "This says nothing about your keys."] };
  }
  const lines: string[] = [];
  const cur = r.currency ?? "USD";
  const head: string[] = [];
  if (r.equity) head.push(`equity ${r.equity} ${cur}`);
  if (r.available) head.push(`available ${r.available} ${cur}`);
  if (typeof r.latency_ms === "number") head.push(`${r.latency_ms} ms`);
  lines.push(head.length ? head.join(" · ") : "connection OK");
  if (r.usdt) {
    const u: string[] = [];
    if (r.usdt.equity) u.push(`equity ${r.usdt.equity}`);
    if (r.usdt.wallet_balance) u.push(`wallet ${r.usdt.wallet_balance}`);
    if (r.usdt.available_to_withdraw) u.push(`available ${r.usdt.available_to_withdraw}`);
    if (u.length) lines.push(`USDT: ${u.join(" · ")}`);
  }
  return { ok: true, kind: "ok", title: "Connection OK", lines };
}

// --------------------------------------------------------- market data (second candles)

/** Stored candle intervals, in the order the server uses. 1-SECOND is live only and not configurable. */
export const SECOND_INTERVALS = ["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"] as const;

/** instrument id -> enabled intervals (what the checkboxes show / what is sent). */
export type IntervalDraft = Record<string, string[]>;

const inOrder = (list: string[]): string[] => SECOND_INTERVALS.filter((i) => list.includes(i));

export function draftFromRows(rows: { instrument_id: string; intervals: string[] }[]): IntervalDraft {
  const out: IntervalDraft = {};
  for (const r of rows) out[r.instrument_id] = inOrder(r.intervals);
  return out;
}

export function toggleInterval(draft: IntervalDraft, instrument: string, interval: string): IntervalDraft {
  const cur = draft[instrument] ?? [];
  const next = cur.includes(interval) ? cur.filter((i) => i !== interval) : [...cur, interval];
  return { ...draft, [instrument]: inOrder(next) };
}

export function sameDraft(a: IntervalDraft, b: IntervalDraft): boolean {
  const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
  for (const k of keys) {
    if (inOrder(a[k] ?? []).join() !== inOrder(b[k] ?? []).join()) return false;
  }
  return true;
}

export interface RetentionCheck {
  value: number | null;
  message: string | null;
}

/** Whole days between min and max (default 1-90); anything else yields a message and no value. */
export function checkRetention(raw: string, min = 1, max = 90): RetentionCheck {
  const t = raw.trim();
  const n = t === "" ? NaN : Number(t);
  if (!/^\d+$/.test(t) || !Number.isInteger(n) || n < min || n > max) {
    return { value: null, message: `Retention must be a whole number of days from ${min} to ${max}.` };
  }
  return { value: n, message: null };
}

export interface MarketRestartInfo {
  /** the saved intervals differ from the stored ones: the node restarts */
  restart: boolean;
  /** a deployment is active, so the restart must be acknowledged */
  needsAck: boolean;
  /** an order-placing testnet/mainnet deployment is active: the password again */
  needsPassword: boolean;
  severity: "info" | "warn" | "bad";
  items: string[];
}

export function marketRestartInfo(intervalsChanged: boolean, deployment: MarketDeployment | null, passwordRequired: boolean): MarketRestartInfo {
  if (!intervalsChanged) {
    return { restart: false, needsAck: false, needsPassword: false, severity: "info", items: ["Only the retention changes: nothing restarts."] };
  }
  const items = [`The trading node restarts (${RESTART_HINT}); live data and balances are briefly unavailable.`];
  if (!deployment) {
    items.push("No deployment is active.");
    return { restart: true, needsAck: false, needsPassword: false, severity: "info", items };
  }
  const name = `${deployment.strategy_name}, ${MODE_LABEL[deployment.environment]}`;
  if (passwordRequired) {
    items.push(`The active deployment (${name}) places real orders. It resumes after the restart. If an older node left it paused, one click on Resume in Deploy starts it again.`);
    items.push("While the node restarts its stop loss / take profit checks do not run: open positions are UNPROTECTED (they are not exchange orders).");
    return { restart: true, needsAck: true, needsPassword: true, severity: "bad", items };
  }
  items.push(`The active deployment (${name}) resumes automatically after the restart (Demo and testnet deployments are never paused).`);
  return { restart: true, needsAck: true, needsPassword: false, severity: "warn", items };
}

const REASON_TEXT: Record<string, string> = {
  one_second_live_only: "1-second readings (live only)",
  interval_disabled: "disabled intervals",
  unsupported_bar_type: "unsupported bar types",
  stream_mismatch: "mismatched entries",
  future_timestamp: "future timestamps",
};

export function describeDropped(reasons: Record<string, number>): string {
  const parts = Object.entries(reasons)
    .filter(([, n]) => n > 0)
    .map(([k, n]) => `${n.toLocaleString("en-US")} ${REASON_TEXT[k] ?? k.replace(/_/g, " ")}`);
  return parts.length ? parts.join(", ") : "nothing";
}
