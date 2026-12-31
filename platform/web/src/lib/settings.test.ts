// Unit tests of the pure Settings logic. Run with `npm test`. Only obviously fake values are used.

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MAINNET_PHRASE,
  activeMode,
  SWITCH_TIMEOUT_MS,
  checkExchangeCredential,
  checkPaperInputs,
  cleanSecret,
  credentialMessage,
  describeKey,
  describeKeyTest,
  describeTested,
  exchangeKeyFormState,
  isMigrationPending,
  isPaperMode,
  isSettingsUnreadable,
  isSwitching,
  mapDeployError,
  NODE_NEEDS_RESTART_CODE,
  NODE_NEEDS_RESTART_POINTS,
  mapSettingsError,
  modeBannerInfo,
  modeChangeConsequences,
  parseOpenPositions,
  phraseMatches,
  switchPhase,
  SECOND_INTERVALS,
  checkRetention,
  describeDropped,
  draftFromRows,
  marketRestartInfo,
  sameDraft,
  toggleInterval,
  type ErrorLike,
  type ModeChangeInput,
} from "./settings.ts";
import type { ModeInfo } from "./types.ts";

const mode = (p: Partial<ModeInfo> = {}): ModeInfo => ({
  selected: "demo",
  running: "demo",
  running_paper: true,
  applied: true,
  source: "platform",
  locked: false,
  locked_reason: null,
  node_available: true,
  notice: null,
  updated_at: null,
  ...p,
});

const err = (code: string, p: Partial<ErrorLike> = {}): ErrorLike => ({
  status: 400,
  code,
  message: `server says ${code}`,
  retryAfter: null,
  payload: {},
  ...p,
});

// ------------------------------------------------------------------ phrase

test("typed phrase must match exactly", () => {
  assert.equal(phraseMatches(MAINNET_PHRASE), true);
  assert.equal(phraseMatches("TRADE REAL MONEY ON MAINNET "), false);
  assert.equal(phraseMatches(" TRADE REAL MONEY ON MAINNET"), false);
  assert.equal(phraseMatches("trade real money on mainnet"), false);
  assert.equal(phraseMatches(""), false);
  assert.equal(phraseMatches("TRADE REAL MONEY"), false);
});

// -------------------------------------------------------------- credentials

test("exchange credentials: 12-128 of [A-Za-z0-9_-]", () => {
  assert.equal(checkExchangeCredential("abcdefghijkl"), "ok");
  assert.equal(checkExchangeCredential("A_b-C_d-E_f-1234"), "ok");
  assert.equal(checkExchangeCredential("a".repeat(128)), "ok");
  assert.equal(checkExchangeCredential("a".repeat(129)), "too_long");
  assert.equal(checkExchangeCredential("abcdefghijk"), "too_short");
  assert.equal(checkExchangeCredential(""), "empty");
  assert.equal(checkExchangeCredential("   "), "empty");
  assert.equal(checkExchangeCredential("abcdefghijkl!"), "bad_chars");
  assert.equal(checkExchangeCredential("abcdefgh ijkl"), "bad_chars", "inner whitespace is not allowed");
  assert.equal(checkExchangeCredential("abcdefgh\nijkl"), "bad_chars");
  assert.equal(checkExchangeCredential("abcdefghijk.l"), "bad_chars", "a dot is not valid");
});

test("surrounding whitespace is trimmed before validation", () => {
  assert.equal(cleanSecret("  abcdefghijkl\n"), "abcdefghijkl");
  assert.equal(checkExchangeCredential("  abcdefghijkl \n"), "ok");
});

test("credential messages never contain the value", () => {
  const secret = "fake secret with spaces!!";
  const msg = credentialMessage(checkExchangeCredential(secret), "API secret", "rule");
  assert.ok(msg);
  assert.ok(!msg.includes("fake"));
  assert.equal(credentialMessage("empty", "API key", "rule"), null);
  assert.equal(credentialMessage("ok", "API key", "rule"), null);
});

test("exchange key form: all fields required, mainnet needs the phrase", () => {
  const base = { env: "testnet" as const, apiKey: "fakefakefake1", apiSecret: "fakesecret0001", password: "pw", phrase: "" };
  assert.equal(exchangeKeyFormState(base).valid, true);
  assert.equal(exchangeKeyFormState({ ...base, password: "" }).valid, false);
  assert.equal(exchangeKeyFormState({ ...base, apiKey: "bad key" }).valid, false);
  assert.equal(exchangeKeyFormState({ ...base, apiSecret: "" }).valid, false);
  assert.equal(exchangeKeyFormState({ ...base, env: "mainnet" }).valid, false);
  assert.equal(exchangeKeyFormState({ ...base, env: "mainnet", phrase: "nope" }).valid, false);
  assert.equal(exchangeKeyFormState({ ...base, env: "mainnet", phrase: MAINNET_PHRASE }).valid, true);
  const bad = exchangeKeyFormState({ ...base, apiKey: "x" });
  assert.ok(bad.keyMessage);
  assert.equal(bad.secretMessage, null);
});

// ------------------------------------------------------------- model / url

test("describeKey with an own label for 'not set' (optional gateway token)", () => {
  const fmt = () => "just now";
  assert.equal(describeKey({ set: false, last4: null, saved_at: null, source: null }, fmt), "not set");
  assert.equal(describeKey({ set: false, last4: null, saved_at: null, source: null }, fmt, undefined, "no token"), "no token");
  assert.equal(describeKey({ set: true, last4: "abcd", saved_at: 1, source: "store" }, fmt, undefined, "no token"), "set · …abcd · saved just now");
});

// -------------------------------------------------------------------- paper

test("paper account inputs", () => {
  const limits = { min_balance: 10, max_balance: 1e9, max_leverage: 100 };
  const ok = checkPaperInputs("10000", "3", limits);
  assert.equal(ok.valid, true);
  assert.equal(ok.balance, 10000);
  assert.equal(ok.leverage, 3);
  assert.equal(checkPaperInputs("9.99", "1", limits).valid, false);
  assert.equal(checkPaperInputs("10", "1", limits).valid, true);
  assert.equal(checkPaperInputs("1000000001", "1", limits).valid, false);
  assert.equal(checkPaperInputs("", "1", limits).valid, false);
  assert.equal(checkPaperInputs("abc", "1", limits).valid, false);
  assert.equal(checkPaperInputs("100", "0", limits).valid, false);
  assert.equal(checkPaperInputs("100", "101", limits).valid, false);
  assert.equal(checkPaperInputs("100", "1.5", limits).valid, false);
  assert.ok(checkPaperInputs("100", "", limits).leverageMessage);
});

// ---------------------------------------------------------------- mode state

test("active / switching / paper", () => {
  assert.equal(activeMode(mode({ selected: "mainnet", running: "demo" })), "demo");
  assert.equal(activeMode(mode({ selected: "testnet", running: null, node_available: false })), "testnet");
  assert.equal(activeMode(mode({ selected: null, running: null })), null);
  assert.equal(isSwitching(mode()), false);
  assert.equal(isSwitching(mode({ selected: "testnet", running: "demo" })), true);
  assert.equal(isSwitching(mode({ selected: "testnet", running: null, node_available: false })), false);
  assert.equal(isSwitching(mode({ selected: "testnet", running: "demo", node_available: false })), false);
  assert.equal(isPaperMode(mode()), true);
  assert.equal(isPaperMode(mode({ running_paper: false, source: "env" })), false);
  assert.equal(isPaperMode(mode({ selected: "testnet", running: "testnet", running_paper: false })), false);
});

test("a locked mode never counts as switching (the node ignores the platform setting)", () => {
  const locked = mode({ selected: "testnet", running: "demo", locked: true, locked_reason: "BYBIT_ENVIRONMENT" });
  assert.equal(isSwitching(locked), false);
  assert.equal(switchPhase(locked, 10 * SWITCH_TIMEOUT_MS), "idle");
  const b = modeBannerInfo(locked);
  assert.equal(b.switching, false);
  assert.equal(b.stalled, false);
  assert.doesNotMatch(b.label, /SWITCHING/);
});

test("switch phase: switching, then stalled after the bound; unavailable node is idle", () => {
  const sw = mode({ selected: "testnet", running: "demo" });
  assert.equal(switchPhase(sw, null), "switching");
  assert.equal(switchPhase(sw, 0), "switching");
  assert.equal(switchPhase(sw, SWITCH_TIMEOUT_MS - 1), "switching");
  assert.equal(switchPhase(sw, SWITCH_TIMEOUT_MS), "stalled");
  assert.equal(switchPhase(sw, SWITCH_TIMEOUT_MS * 5), "stalled");
  assert.equal(switchPhase(mode({ selected: "testnet", running: "demo", node_available: false }), SWITCH_TIMEOUT_MS * 5), "idle");
  assert.equal(switchPhase(mode(), SWITCH_TIMEOUT_MS * 5), "idle");
  assert.equal(SWITCH_TIMEOUT_MS, 120000);
});

test("banner text per mode", () => {
  const demo = modeBannerInfo(mode());
  assert.equal(demo.label, "DEMO · PAPER");
  assert.equal(demo.tone, "demo");
  assert.equal(modeBannerInfo(mode({ selected: "testnet", running: "testnet", running_paper: false })).label, "TESTNET");
  const main = modeBannerInfo(mode({ selected: "mainnet", running: "mainnet", running_paper: false }));
  assert.equal(main.label, "MAINNET — REAL FUNDS");
  assert.equal(main.tone, "mainnet");
  const sw = modeBannerInfo(mode({ selected: "mainnet", running: "demo" }));
  assert.equal(sw.switching, true);
  assert.equal(sw.label, "SWITCHING TO MAINNET…");
  assert.equal(sw.tone, "mainnet");
  const swBack = modeBannerInfo(mode({ selected: "demo", running: "mainnet", running_paper: false }));
  assert.equal(swBack.tone, "mainnet", "still red while the real-money node has not restarted yet");
  assert.equal(modeBannerInfo(mode({ selected: "testnet", running: "demo" })).tone, "testnet");
  assert.equal(modeBannerInfo(mode({ source: "env", running_paper: false })).label, "DEMO");
  assert.equal(modeBannerInfo(mode({ source: null })).label, "DEMO · PAPER", "source null = unknown, not legacy");
});

test("stalled switch banner explains the problem", () => {
  const b = modeBannerInfo(mode({ selected: "testnet", running: "demo" }), true);
  assert.equal(b.stalled, true);
  assert.equal(b.switching, false);
  assert.match(b.label, /NOT APPLIED/);
  assert.match(b.sub, /did not apply the mode after 2 min/);
});

test("migration pending: no selected mode, banner asks the user to choose", () => {
  const m = mode({ selected: null, running: "mainnet", running_paper: false, migration_pending: true, source: null });
  assert.equal(isMigrationPending(m), true);
  assert.equal(isSwitching(m), false);
  const b = modeBannerInfo(m);
  assert.equal(b.needsChoice, true);
  assert.equal(b.label, "CHOOSE THE MODE");
  assert.match(b.sub, /Mainnet from \.env/);
  assert.equal(b.tone, "mainnet");
  assert.equal(isMigrationPending(mode()), false);
});

// ------------------------------------------------------ mode-change consequences

const input = (p: Partial<ModeChangeInput> = {}): ModeChangeInput => ({
  from: "demo",
  to: "testnet",
  deployment: null,
  targetKeysSet: true,
  fromPaper: true,
  passwordRequired: false,
  openPositions: { count: 0, ids: [] },
  ...p,
});

test("switching to mainnet lists every real-money consequence and needs password + phrase", () => {
  const c = modeChangeConsequences(
    input({ to: "mainnet", deployment: { name: "EMA cross v3", environment: "demo", placesOrders: true, dryRun: false } }),
  );
  const text = c.items.join("\n");
  assert.equal(c.severity, "bad");
  assert.equal(c.needsPassword, true);
  assert.equal(c.needsPhrase, true);
  assert.equal(c.needsAck, false, "stopping a paper deployment never needs the position acknowledgement");
  assert.match(text, /REAL FUNDS/);
  assert.match(text, /EMA cross v3/);
  assert.match(text, /stopped first/);
  assert.match(text, /restarts/);
  assert.match(text, /mainnet API key pair/);
  assert.doesNotMatch(text, /typed phrase/);
  assert.match(text, /needs an API key pair/);
  assert.match(text, /paper account is carried over/);
});

test("leaving mainnet warns about unprotected positions", () => {
  const c = modeChangeConsequences(input({ from: "mainnet", to: "demo", targetKeysSet: null, fromPaper: false, passwordRequired: true }));
  const text = c.items.join("\n");
  assert.equal(c.severity, "warn");
  assert.equal(c.needsPassword, true, "password_required from the server also applies to a non-mainnet target");
  assert.equal(c.needsPhrase, false);
  assert.match(text, /UNPROTECTED/);
  assert.match(text, /No deployment is active/);
  assert.match(text, /no order is ever sent/);
});

test("leaving paper needs neither password nor acknowledgement", () => {
  const c = modeChangeConsequences(input({ deployment: { name: "S v1", environment: "demo", placesOrders: true, dryRun: false } }));
  assert.equal(c.needsPassword, false);
  assert.equal(c.needsAck, false);
});

test("leaving testnet also warns; missing keys are called out", () => {
  const c = modeChangeConsequences(input({ from: "testnet", to: "mainnet", targetKeysSet: false, fromPaper: false }));
  const text = c.items.join("\n");
  assert.match(text, /Testnet exchange account stay open and UNPROTECTED/);
  assert.match(text, /No mainnet API keys are set/);
  const t = modeChangeConsequences(input({ targetKeysSet: false }));
  assert.match(t.items.join("\n"), /No testnet API keys are set/);
});

test("stopping a real order-placing deployment with open (or unknown) positions needs the acknowledgement", () => {
  const dep = { name: "S v1", environment: "testnet" as const, placesOrders: true, dryRun: false };
  const base = { from: "testnet" as const, to: "demo" as const, targetKeysSet: null, fromPaper: false, passwordRequired: true, deployment: dep };
  assert.equal(modeChangeConsequences(input({ ...base, openPositions: { count: 2, ids: ["a", "b"] } })).needsAck, true);
  assert.equal(modeChangeConsequences(input({ ...base, openPositions: { count: null, ids: [] } })).needsAck, true, "unknown count");
  assert.equal(modeChangeConsequences(input({ ...base, openPositions: null })).needsAck, true, "not reported = unknown");
  assert.equal(modeChangeConsequences(input({ ...base, openPositions: { count: 0, ids: [] } })).needsAck, false);
  assert.equal(modeChangeConsequences(input({ ...base, deployment: { ...dep, dryRun: true }, openPositions: { count: 3, ids: [] } })).needsAck, false);
  assert.equal(modeChangeConsequences(input({ ...base, deployment: { ...dep, placesOrders: false }, openPositions: { count: 3, ids: [] } })).needsAck, false);
});

test("a deployment that already targets the target mode is not stopped", () => {
  const c = modeChangeConsequences(
    input({ from: "testnet", to: "testnet", fromPaper: false, deployment: { name: "S v1", environment: "testnet", placesOrders: true, dryRun: false }, openPositions: { count: 4, ids: [] } }),
  );
  const text = c.items.join("\n");
  assert.match(text, /already targets Testnet, so it is NOT stopped/);
  assert.doesNotMatch(text, /is stopped first/);
  assert.equal(c.needsAck, false);
});

test("deployment not loaded yet: 'checking', never 'no deployment'", () => {
  const c = modeChangeConsequences(input({ deployment: "unknown" }));
  const text = c.items.join("\n");
  assert.equal(c.deploymentKnown, false);
  assert.match(text, /Checking for an active deployment/);
  assert.doesNotMatch(text, /No deployment is active/);
  assert.equal(modeChangeConsequences(input()).deploymentKnown, true);
});

test("open positions of a 409 body", () => {
  assert.deepEqual(parseOpenPositions({ open_positions: { count: 2, ids: ["p1", "p2", 7] } }), { count: 2, ids: ["p1", "p2"] });
  assert.deepEqual(parseOpenPositions({ open_positions: { count: null } }), { count: null, ids: [] });
  assert.equal(parseOpenPositions({}), null);
  assert.equal(parseOpenPositions({ open_positions: "x" }), null);
});

// ------------------------------------------------------------ error mapping

test("settings error codes map to clear messages", () => {
  assert.equal(mapSettingsError(err("invalid_password", { status: 403 })).kind, "password");
  const rl = mapSettingsError(err("rate_limited", { status: 429, retryAfter: 42 }));
  assert.equal(rl.kind, "rate_limited");
  assert.match(rl.message, /42 s/);
  assert.match(mapSettingsError(err("rate_limited", { status: 429, retryAfter: 600 })).message, /10 min/);
  assert.match(mapSettingsError(err("rate_limited", { status: 429 })).message, /a little while/);
  const gate = mapSettingsError(err("mainnet_env_gate", { status: 409 }));
  assert.equal(gate.kind, "gate");
  assert.match(gate.message, /Real-money trading is off/);
  assert.equal(mapSettingsError(err("mode_locked", { status: 409 })).kind, "locked");
  assert.equal(mapSettingsError(err("node_status_unavailable", { status: 503 })).kind, "node");
  assert.equal(mapSettingsError(err("secrets_unavailable", { status: 503 })).kind, "secrets");
  assert.equal(mapSettingsError(err("deployment_active", { status: 409 })).kind, "deployment_active");
  assert.equal(mapSettingsError(err("mainnet_confirmation_required", { status: 403 })).kind, "phrase");
  assert.equal(mapSettingsError(err("no_keys", { status: 404 })).kind, "no_keys");
  assert.equal(mapSettingsError(err("network_error", { status: 0 })).kind, "network");
});

test("new error codes: stale session, open positions, unreadable settings", () => {
  const csrf = mapSettingsError(err("http_403", { status: 403 }));
  assert.equal(csrf.kind, "csrf");
  assert.match(csrf.message, /session expired or the page is stale/);
  assert.equal(mapSettingsError(err("open_positions_ack_required", { status: 409 })).kind, "ack");
  const su = mapSettingsError(err("settings_unreadable", { status: 500, message: "bad json at line 3" }));
  assert.equal(su.kind, "settings");
  assert.match(su.message, /bad json at line 3/);
  assert.match(su.message, /Demo \(paper\)/);
  assert.equal(isSettingsUnreadable(err("settings_unreadable", { status: 500 })), true);
  assert.equal(isSettingsUnreadable(err("not_found", { status: 404 })), false);
  assert.equal(isSettingsUnreadable(new Error("x")), false);
  assert.equal(isSettingsUnreadable(null), false);
});

test("unknown codes fall back to the server message; validation shows paths only", () => {
  assert.equal(mapSettingsError(err("something_new", { message: "hello" })).message, "hello");
  assert.match(mapSettingsError(err("weird", { message: "", status: 500 })).message, /HTTP 500/);
  const v = mapSettingsError(err("validation_error", { status: 422, payload: { details: [{ path: ["body", "api_key"], message: "echoes fakevalue" }] } }));
  assert.match(v.message, /body\.api_key/);
  assert.ok(!v.message.includes("fakevalue"));
});

test("deploy errors introduced by the Settings model", () => {
  assert.equal(mapDeployError(err("environment_mismatch", { status: 409 }))?.settingsLink, true);
  assert.equal(mapDeployError(err("no_api_keys", { status: 409 }))?.settingsLink, true);
  const p = mapDeployError(err("paper_currency", { status: 422 }));
  assert.equal(p?.settingsLink, false);
  assert.match(p?.message ?? "", /USDT/);
  assert.equal(mapDeployError(err("hash_mismatch", { status: 409 })), null);
});

test("Patch D44: node_needs_restart keeps the API message and says who decides the restart", () => {
  const m = mapDeployError(err("node_needs_restart", { status: 409, message: "restart the node (new image) before deploying it. Nothing was deployed." }));
  assert.equal(m?.code, "node_needs_restart");
  assert.match(m?.message ?? "", /restart the node/);
  assert.equal(m?.settingsLink, false);
  assert.match(mapDeployError(err("node_needs_restart", { status: 409, message: "" }))?.message ?? "", /does not support yet/);
  assert.equal(NODE_NEEDS_RESTART_CODE, "node_needs_restart");
  const points = NODE_NEEDS_RESTART_POINTS.join(" ");
  assert.match(points, /your decision/);
  assert.match(points, /sandbox position and the Monitor history/);
  assert.match(points, /Nothing was deployed/);
});

// ------------------------------------------------------------ display helpers

test("key status text", () => {
  const fmt = (t: number) => `T${t}`;
  assert.equal(describeKey({ set: false, last4: null, saved_at: null, source: null }, fmt), "not set");
  assert.equal(describeKey({ set: true, last4: "ab12", saved_at: 5, source: "store" }, fmt), "set · …ab12 · saved T5");
  assert.equal(describeKey({ set: true, last4: null, saved_at: null, source: "env" }, fmt), "using the fallback pair from .env");
  assert.equal(describeKey({ set: true, last4: null, saved_at: null, source: "env" }, fmt, "the fallback from .env"), "using the fallback from .env");
  assert.equal(describeKey({ set: true, last4: "wxyz", saved_at: null, source: "store" }, fmt), "set · …wxyz");
});

test("tested chip text", () => {
  const fmt = (t: number) => `T${t}`;
  assert.deepEqual(describeTested(null, fmt), { ok: null, text: "never tested" });
  assert.deepEqual(describeTested({ ok: true, checked_at: 7, error_code: null }, fmt), { ok: true, text: "last test OK · T7" });
  assert.deepEqual(describeTested({ ok: false, checked_at: null, error_code: "invalid_api_key" }, fmt), { ok: false, text: "last test failed: invalid_api_key" });
  assert.deepEqual(describeTested({ ok: false, checked_at: 7, error_code: "timeout" }, fmt), { ok: null, text: "last test got no answer about the keys: timeout · T7" });
});

test("key test result lines", () => {
  const ok = describeKeyTest({ environment: "testnet", checked_at: 1, ok: true, equity: "1234.5", available: "1100.2", currency: "USD", latency_ms: 212, usdt: { equity: "1000", wallet_balance: "1000", available_to_withdraw: "950" } });
  assert.equal(ok.ok, true);
  assert.equal(ok.lines[0], "equity 1234.5 USD · available 1100.2 USD · 212 ms");
  assert.equal(ok.lines[1], "USDT: equity 1000 · wallet 1000 · available 950");
  const bare = describeKeyTest({ environment: "mainnet", checked_at: 1, ok: true });
  assert.deepEqual(bare.lines, ["connection OK"]);
  const bad = describeKeyTest({ environment: "mainnet", checked_at: 1, ok: false, error: { code: "invalid_signature", message: "wrong secret" } });
  assert.equal(bad.ok, false);
  assert.equal(bad.lines[0], "invalid_signature: wrong secret");
});

test("key test: a Bybit that cannot be asked says nothing about the keys", () => {
  const failed = (code: string) => describeKeyTest({ environment: "mainnet", checked_at: 1, ok: false, error: { code, message: "m" } });
  for (const code of ["timeout", "connection_error", "exchange_unavailable", "rate_limited", "bad_response", "http_error", "unexpected_redirect", "timestamp_out_of_window"]) {
    assert.equal(failed(code).title, "Not checked", code);
    assert.equal(failed(code).kind, "warn", code);
    assert.deepEqual(failed(code).lines, [`${code}: m`, "This says nothing about your keys."], code);
  }
  for (const code of ["invalid_api_key", "region_restricted", "ip_not_allowed", "bybit_error"]) {
    assert.equal(failed(code).title, "Test failed", code);
    assert.deepEqual(failed(code).lines, [`${code}: m`], code);
  }
  assert.equal(describeKeyTest({ environment: "mainnet", checked_at: 1, ok: true }).title, "Connection OK");
});

// ------------------------------------------------------- market data (second candles)

test("market data: the stored intervals exclude the live-only 1-second reading", () => {
  assert.deepEqual([...SECOND_INTERVALS], ["5-SECOND", "10-SECOND", "15-SECOND", "30-SECOND"]);
  assert.ok(!(SECOND_INTERVALS as readonly string[]).includes("1-SECOND"));
});

test("market data: toggling keeps the canonical order and never mutates", () => {
  const rows = [
    { instrument_id: "BTCUSDT-LINEAR.BYBIT", intervals: ["30-SECOND", "5-SECOND"] },
    { instrument_id: "ETHUSDT-LINEAR.BYBIT", intervals: [] },
  ];
  const base = draftFromRows(rows);
  assert.deepEqual(base["BTCUSDT-LINEAR.BYBIT"], ["5-SECOND", "30-SECOND"]);
  const on = toggleInterval(base, "ETHUSDT-LINEAR.BYBIT", "15-SECOND");
  const more = toggleInterval(on, "ETHUSDT-LINEAR.BYBIT", "5-SECOND");
  assert.deepEqual(more["ETHUSDT-LINEAR.BYBIT"], ["5-SECOND", "15-SECOND"]);
  assert.deepEqual(base["ETHUSDT-LINEAR.BYBIT"], []);
  const off = toggleInterval(more, "ETHUSDT-LINEAR.BYBIT", "15-SECOND");
  assert.deepEqual(off["ETHUSDT-LINEAR.BYBIT"], ["5-SECOND"]);
  assert.ok(sameDraft(base, draftFromRows(rows)));
  assert.ok(!sameDraft(base, on));
  assert.ok(sameDraft(on, toggleInterval(toggleInterval(on, "ETHUSDT-LINEAR.BYBIT", "10-SECOND"), "ETHUSDT-LINEAR.BYBIT", "10-SECOND")));
});

test("market data: retention accepts whole days 1-90 only", () => {
  for (const ok of ["1", "7", " 30 ", "90"]) assert.equal(checkRetention(ok).message, null, ok);
  assert.equal(checkRetention("7").value, 7);
  for (const bad of ["", "0", "91", "7.5", "-3", "abc", "1e1", "07x", "+7"]) {
    const r = checkRetention(bad);
    assert.equal(r.value, null, bad);
    assert.match(r.message ?? "", /1 to 90/, bad);
  }
  assert.equal(checkRetention("200", 1, 365).value, 200);
});

const dep = (over: Partial<import("./types.ts").MarketDeployment> = {}): import("./types.ts").MarketDeployment => ({
  id: "d1",
  strategy_name: "EMA",
  environment: "demo",
  instrument_id: "BTCUSDT-LINEAR.BYBIT",
  places_orders: true,
  dry_run: false,
  ...over,
});

test("market data: a retention-only change restarts nothing and asks for nothing", () => {
  const r = marketRestartInfo(false, dep({ environment: "mainnet" }), true);
  assert.deepEqual([r.restart, r.needsAck, r.needsPassword], [false, false, false]);
});

test("market data: interval change without a deployment restarts without a prompt", () => {
  const r = marketRestartInfo(true, null, false);
  assert.deepEqual([r.restart, r.needsAck, r.needsPassword, r.severity], [true, false, false, "info"]);
});

test("market data: a demo/testnet-dry deployment needs the acknowledgement only", () => {
  const r = marketRestartInfo(true, dep(), false);
  assert.deepEqual([r.restart, r.needsAck, r.needsPassword, r.severity], [true, true, false, "warn"]);
  assert.match(r.items.join(" "), /resumes automatically/);
});

test("market data: an order-placing real deployment needs password + acknowledgement and warns about the pause", () => {
  const r = marketRestartInfo(true, dep({ environment: "mainnet" }), true);
  assert.deepEqual([r.restart, r.needsAck, r.needsPassword, r.severity], [true, true, true, "bad"]);
  const text = r.items.join(" ");
  assert.match(text, /Resume/);
  assert.match(text, /UNPROTECTED/);
});

test("market data: errors map to messages and drop reasons are readable", () => {
  assert.equal(mapSettingsError(err("restart_ack_required")).kind, "ack");
  assert.equal(mapSettingsError(err("instrument_not_offered")).kind, "validation");
  assert.equal(mapSettingsError(err("bad_market_data")).kind, "validation");
  assert.equal(describeDropped({}), "nothing");
  assert.match(describeDropped({ one_second_live_only: 1200, interval_disabled: 3 }), /1,200 1-second readings \(live only\), 3 disabled intervals/);
  assert.equal(describeDropped({ some_new_reason: 2 }), "2 some new reason");
});
