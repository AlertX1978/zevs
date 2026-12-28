// Patch D45c: pure helpers of the supplementary Bars blocks ("Market bars (other coin)"): the coins of a
// strategy, the port labels, the limit of three blocks, the same-coin rules the compiler enforces, the
// backtest phases, the readable refusals of the API and the live status of the other coins' streams.
// No React and no network, so `npm test` covers it directly.

import type { DeploymentFeed, FeedInfoRow, FeedStatus, FeedsMeta, ParamValue, PreflightOtherCoins } from "./types";

/** Catalog id of the block that reads another coin, and of the main (traded coin) block. */
export const MARKET_BARS_ID = "market_bars";
export const MAIN_BARS_ID = "bars";
/**
 * The compiler allows at most three USED Market bars blocks (`too_many_feeds`). Patch D45d: only the FALLBACK for an
 * API that does not send `limits` with `GET /api/nodes` (`limitsOf`); the API's number and its refusal are the authority.
 */
export const MAX_MARKET_BARS = 3;

/** Both kinds of block have up to four timeframes in fixed slots (interval, interval_2 .. interval_4). */
export function isBarsBlock(typeId: string): boolean {
  return typeId === MAIN_BARS_ID || typeId === MARKET_BARS_ID;
}

/** `BTCUSDT-LINEAR.BYBIT` -> `BTCUSDT`. */
export function symbolOf(instrumentId: string): string {
  return instrumentId.split("-")[0] ?? instrumentId;
}

/** `BTCUSDT-LINEAR.BYBIT` -> `LINEAR` (empty when the id has no product). */
export function productOf(instrumentId: string): string {
  const rest = instrumentId.split("-").slice(1).join("-");
  return rest.split(".")[0] ?? "";
}

/** `BTCUSDT-LINEAR.BYBIT` -> `BTC` (the quote currency is dropped when the symbol ends with one; else the symbol). */
export function coinOf(instrumentId: string): string {
  const sym = symbolOf(instrumentId);
  const m = /^(.+?)(USDT|USDC|USD)$/.exec(sym);
  return m ? m[1] : sym;
}

/** The label of an output port of a Market bars block: `BTC · 1-HOUR`. */
export function feedPortLabel(instrumentId: string, interval: string): string {
  return `${coinOf(instrumentId)} · ${interval}`;
}

/** `BTCUSDT-LINEAR.BYBIT, ETHUSDT-LINEAR.BYBIT` -> `BTC, ETH`. */
export function coinNames(instrumentIds: readonly string[]): string {
  return instrumentIds.map(coinOf).join(", ");
}

// ------------------------------------------------------------------ the palette limit

export interface PaletteLimit {
  blocked: boolean;
  /** shown under the palette entry when blocked, null otherwise */
  reason: string | null;
}

/** Whether another Market bars block may be added to a canvas that already has `count` of them (`max`: the API's limit). */
export function marketBarsLimit(count: number, max: number = MAX_MARKET_BARS): PaletteLimit {
  if (count < max) return { blocked: false, reason: null };
  return { blocked: true, reason: `at most ${max} per strategy (${count} on the canvas)` };
}

/** Per-block-type limits for the palette; types that are not limited are absent. */
export function typeLimit(typeId: string, count: number, maxMarketBars: number = MAX_MARKET_BARS): PaletteLimit {
  return typeId === MARKET_BARS_ID ? marketBarsLimit(count, maxMarketBars) : { blocked: false, reason: null };
}

/**
 * Patch D45d: the two numbers the web only SHOWS, from the one authority (`GET /api/nodes` `limits`: the compiler's
 * block limit and the node's live history limit). A missing or unusable value (an older API) falls back to this
 * file's constants; the API's own refusal is what decides.
 */
export function limitsOf(doc: { limits?: { max_market_bars?: unknown; live_feed_history_limit?: unknown } | null } | null | undefined): {
  maxMarketBars: number;
  liveFeedHistoryLimit: number;
} {
  const whole = (v: unknown, fallback: number): number => (typeof v === "number" && Number.isInteger(v) && v > 0 ? v : fallback);
  return {
    maxMarketBars: whole(doc?.limits?.max_market_bars, MAX_MARKET_BARS),
    liveFeedHistoryLimit: whole(doc?.limits?.live_feed_history_limit, LIVE_FEED_HISTORY_LIMIT),
  };
}

// ------------------------------------------------------------------ the coin rules (the compiler's, mirrored)

/**
 * The inline refusal of an instrument of a Market bars block (null = fine): the coin the main Bars block trades,
 * another Market bars block's coin, or another product type than the traded coin. Same rules and wording as the
 * compiler (`feed_same_coin`, `feed_duplicate_coin`, `feed_product_mismatch`); the server validates again.
 */
export function feedCoinProblem(instrumentId: string, main: string | null, otherFeeds: readonly string[]): string | null {
  if (!instrumentId) return null;
  if (main && instrumentId === main) {
    return `${instrumentId} is the coin the Bars block trades: use another coin here (the traded coin's own timeframes belong to the Bars block).`;
  }
  if (otherFeeds.includes(instrumentId)) {
    return `${instrumentId} is already read by another Market bars block: every block needs its own coin (put the timeframes of one coin on one block).`;
  }
  if (main && productOf(main) && productOf(instrumentId) && productOf(main) !== productOf(instrumentId)) {
    return `${instrumentId} is a ${productOf(instrumentId)} instrument but the traded coin is ${productOf(main)}: a Market bars block must be the same product type (SPOT, LINEAR or INVERSE) as the traded coin.`;
  }
  return null;
}

/** The inline problem of the MAIN block's instrument: it must not be the coin of a Market bars block. */
export function mainCoinProblem(instrumentId: string, feeds: readonly string[]): string | null {
  if (!instrumentId || !feeds.includes(instrumentId)) return null;
  return `${instrumentId} is already read by a Market bars block: the traded coin cannot also be another coin (change that block first).`;
}

interface NodeLike {
  id: string;
  data: { def: { id: string }; params?: Record<string, ParamValue> };
}

/** The instruments of the canvas: the traded coin and, per Market bars block, its coin. */
export function canvasCoins(nodes: readonly NodeLike[]): { main: string | null; feeds: { id: string; instrument: string }[] } {
  const main = nodes.find((n) => n.data.def.id === MAIN_BARS_ID);
  return {
    main: main ? String(main.data.params?.instrument_id ?? "") || null : null,
    feeds: nodes.filter((n) => n.data.def.id === MARKET_BARS_ID).map((n) => ({ id: n.id, instrument: String(n.data.params?.instrument_id ?? "") })),
  };
}

// ------------------------------------------------------------------ compile info

/** `info.feeds` as the compact list the wizard, the lists and the code panel show. */
export function feedsOf(feeds: FeedInfoRow[] | undefined | null): DeploymentFeed[] {
  if (!Array.isArray(feeds)) return [];
  return feeds.map((f) => ({
    node_id: f.node_id,
    instrument_id: f.instrument_id,
    intervals: (f.timeframes ?? []).filter((t) => t.used !== false).map((t) => t.interval),
  }));
}

/** One line per other coin for the code panel: `BTC: 1-MINUTE, 1-HOUR (block btc)`. */
export function feedInfoLines(feeds: FeedInfoRow[] | undefined | null): string[] {
  return feedsOf(feeds).map((f) => `${coinOf(f.instrument_id)}: ${f.intervals.join(", ") || "no timeframe in use"} (block ${f.node_id})`);
}

/** The code panel's note when the strategy needs `extra_feeds` from the node; null otherwise. */
export function extraFeedsNeedText(needs: string[] | undefined | null): string | null {
  if (!Array.isArray(needs) || !needs.includes("extra_feeds")) return null;
  return "Reads other coins (Market bars blocks): the node has to support this (node feature extra_feeds). A node that does not yet has to be restarted into the new image before this strategy can be deployed.";
}

/** `SOLUSDT + BTC` / `SOLUSDT + BTC, ETH`; the traded coin alone when there are no other coins. */
export function strategyCoinsText(instrumentId: string | null | undefined, otherCoins: readonly string[] | undefined | null): string {
  const main = instrumentId ? symbolOf(instrumentId) : "—";
  const others = otherCoins ?? [];
  return others.length > 0 ? `${main} + ${coinNames(others)}` : main;
}

/** The deployment's other coins: `BTC (1-MINUTE, 1-HOUR) · ETH (1-HOUR)`; "" without any. */
export function deploymentFeedsText(feeds: readonly DeploymentFeed[] | undefined | null): string {
  return (feeds ?? []).map((f) => `${coinOf(f.instrument_id)} (${(f.intervals ?? []).filter(Boolean).join(", ")})`).join(" · ");
}

// ------------------------------------------------------------------ backtest phases and result

const PHASES = ["queued", "starting", "validating", "loading_data", "running", "reporting", "finished"];

/**
 * The phases a job passes, in order: a job with Kronos forecasts starts with `forecasting`, a job with other coins
 * has `loading_other_coins` after `loading_data` and before `running` (the worker emits them in that order). The
 * stepper shows the extra phase once the job has been in it (`withOtherCoins`), so it never disappears again.
 */
export function phasesFor(phase: string, withOtherCoins = false): string[] {
  let out = PHASES;
  if (phase === "loading_other_coins" || withOtherCoins) out = [...out.slice(0, out.indexOf("loading_data") + 1), "loading_other_coins", ...out.slice(out.indexOf("loading_data") + 1)];
  if (phase === "forecasting") out = ["forecasting", ...out];
  if (phase === "downloading_data") out = ["downloading_data", ...out]; // Patch D64: mark price and candles, before queued
  return out;
}

/** `loading_other_coins` -> `loading other coins`. */
export function phaseText(phase: string): string {
  return phase.replace(/_/g, " ");
}

export function feedsMetaText(meta: FeedsMeta | undefined | null): string | null {
  if (!meta || !Array.isArray(meta.coins) || meta.coins.length === 0) return null;
  return `Other coins: ${meta.coins.map((c) => `${coinLabel(c)} ${figure(c?.bars)} bars`).join(", ")}`;
}

/** A figure as text; a missing or non-numeric value is an en dash (never NaN / undefined). */
export function figure(v: unknown): string {
  return typeof v === "number" && Number.isFinite(v) ? v.toLocaleString("en-US") : "–";
}

function coinLabel(c: { instrument_id?: unknown } | null | undefined): string {
  return typeof c?.instrument_id === "string" && c.instrument_id ? coinOf(c.instrument_id) : "?";
}

/** The counters of one coin that may be present in a result besides the classic ones (shown when present, in this order). */
const COIN_EXTRA: [string, string][] = [
  ["missing_before_first", "missing before the first bar"],
  ["missing_after_last", "missing after the last bar"],
];

/**
 * One line per other coin of a result: `BTC (id, block btc): 43,200 bars, 25 of history, 0 holes, 0 late`. Every figure
 * is optional (a missing one reads "–"); known extra counters are listed when present, unknown keys are ignored.
 */
export function feedsMetaLines(meta: FeedsMeta | undefined | null): string[] {
  if (!meta || !Array.isArray(meta.coins)) return [];
  return meta.coins.map((c) => {
    const holes = typeof c?.holes === "number" ? `${c.holes} hole${c.holes === 1 ? "" : "s"}` : "holes –";
    const late = typeof c?.late === "number" ? `${c.late} late` : "late –";
    const extra = COIN_EXTRA.filter(([k]) => typeof (c as Record<string, unknown> | null)?.[k] === "number").map(([k, label]) => `${figure((c as Record<string, unknown>)[k])} ${label}`);
    const id = typeof c?.instrument_id === "string" ? c.instrument_id : "?";
    const block = typeof c?.node_id === "string" ? `, block ${c.node_id}` : "";
    return [`${coinLabel(c)} (${id}${block}): ${figure(c?.bars)} bars`, `${figure(c?.history_bars)} of history`, holes, late, ...extra].join(", ");
  });
}

/** The counters of the sync between the coins: deferred / timeouts / ignored / holes / late; only the present ones. */
export function feedsCounterText(meta: FeedsMeta | undefined | null): string | null {
  if (!meta) return null;
  const parts: [string, unknown][] = [
    ["deferred", meta.deferred],
    ["timeouts", meta.timeouts],
    ["ignored", meta.ignored],
    ["holes", meta.holes],
    ["late", meta.late],
  ];
  const shown = parts.filter(([, v]) => typeof v === "number" && Number.isFinite(v)).map(([k, v]) => `${k} ${v}`);
  return shown.length > 0 ? shown.join(" · ") : null;
}

/** The pre-flight's other-coins summary: `Other coins: BTC (1-MINUTE) · data complete` ; null without any. */
export function preflightCoinsText(doc: PreflightOtherCoins | undefined | null): string | null {
  if (!doc || !Array.isArray(doc.coins) || doc.coins.length === 0) return null;
  const coins = doc.coins.map((c) => `${coinOf(c.instrument_id)} (${c.base_interval})`).join(", ");
  return `Other coins: ${coins} · ${doc.data_ok ? "data complete" : `${(doc.problems ?? []).length} problem${(doc.problems ?? []).length === 1 ? "" : "s"}`}`;
}

// ------------------------------------------------------------------ backtest refusals

export interface FeedRefusal {
  kind: "feed_data_missing" | "feed_instrument_conflict" | "feeds_too_many_bars";
  title: string;
  /** one readable line per coin / per problem */
  lines: string[];
  hint: string | null;
}

interface ErrorLike {
  status?: unknown;
  code?: unknown;
  message?: unknown;
  payload?: unknown;
}

const text = (v: unknown): string => (typeof v === "string" ? v : "");

/**
 * The API refusals of a backtest that concern the other coins (409 feed_data_missing, 422 feed_instrument_conflict,
 * 422 feeds_too_many_bars) as a title and lines; any other error: null.
 */
export function feedRefusal(e: unknown): FeedRefusal | null {
  if (typeof e !== "object" || e === null) return null;
  const x = e as ErrorLike;
  const message = text(x.message);
  const payload = (typeof x.payload === "object" && x.payload !== null ? x.payload : {}) as Record<string, unknown>;
  if (x.code === "feed_data_missing" && x.status === 409) {
    const rows = Array.isArray(payload.feeds) ? (payload.feeds as Record<string, unknown>[]) : [];
    const lines = rows.map((r) => text(r.message) || `${coinOf(text(r.instrument_id))}: no usable data (${text(r.reason) || "missing"})`);
    return {
      kind: "feed_data_missing",
      title: "Data missing for the other coins",
      lines: lines.length > 0 ? lines : message ? [message] : ["The other coins of this strategy have no data for the run."],
      hint: "Download the missing series: press Run backtest again and it is done first. If Bybit has no older candles of that coin, choose a later start.",
    };
  }
  if (x.code === "feed_instrument_conflict" && x.status === 422) {
    return {
      kind: "feed_instrument_conflict",
      title: "That instrument conflicts with the strategy's other coins",
      lines: [message || "The instrument of the run is one of the strategy's other coins (or another product type)."],
      hint: "The instrument of a run changes the TRADED coin only; the other coins of the strategy stay as built.",
    };
  }
  if (x.code === "feeds_too_many_bars" && x.status === 422) {
    return {
      kind: "feeds_too_many_bars",
      title: "Too many bars with the other coins",
      lines: [message || "The period needs more bars than a run can hold."],
      hint: "Shorten the period or use a longer base timeframe on the other coins' blocks.",
    };
  }
  return null;
}

/** The note under the instrument override of the backtest form (the strategy has other coins). */
export function overrideNote(otherCoins: readonly string[]): string | null {
  if (otherCoins.length === 0) return null;
  return `This changes the TRADED coin only. The strategy's other coins (${coinNames(otherCoins)}) are read as built; the traded coin cannot be one of them.`;
}

// ------------------------------------------------------------------ deploy refusals

/**
 * 422 feed_coin_is_traded and 422 feed_instrument_unavailable of POST /deployments as one readable text;
 * null for any other code.
 */
export function feedDeployError(code: string, message: string, payload: Record<string, unknown>): string | null {
  // the API's message is complete (it says what to do and that nothing was deployed): shown as it is; the texts
  // below only stand in when it is empty
  const given = message.trim() !== "" && !/^Request failed \(HTTP \d+\)\.?$/.test(message.trim()) ? message : "";
  if (code === "feed_coin_is_traded") {
    const traded = Array.isArray(payload.instrument_ids) ? (payload.instrument_ids as unknown[]).map(String) : [];
    const feeds = Array.isArray(payload.feed_instrument_ids) ? (payload.feed_instrument_ids as unknown[]).map(String) : [];
    return given || `${coinNames(traded) || "A coin"} is one of the strategy's other coins (${coinNames(feeds) || "Market bars blocks"}): the same deployment cannot trade a coin it also reads. Nothing was deployed. Pick other coins to trade, or change the strategy's Market bars blocks.`;
  }
  if (code === "feed_instrument_unavailable") {
    const rows = Array.isArray(payload.problems) ? (payload.problems as Record<string, unknown>[]) : [];
    const lines = rows.map((r) => text(r.message) || `${text(r.instrument_id)} is not available`).filter(Boolean);
    return given || `${lines.length > 0 ? lines.join(" · ") : "An other coin of the strategy is not available."} Nothing was deployed.`;
  }
  if (code === "feeds_need_market_data") {
    return given || "Only Demo (paper) and Mainnet can run a strategy with other coins: switch the mode in Settings. Nothing was deployed.";
  }
  if (code === "feed_history_too_long") {
    const coins = Array.isArray(payload.coins) ? (payload.coins as Record<string, unknown>[]) : [];
    const names = coins.map((c) => `${coinOf(text(c.instrument_id))} needs ${figure(c.history_bars as number)} bars`).join("; ");
    return given || `The live node prepares at most ${figure(payload.limit as number)} bars of history per other coin${names ? `: ${names}` : ""}. This strategy can be backtested but not deployed. Nothing was deployed.`;
  }
  return null;
}

/**
 * What the node prepares for a live start (`node/feed_warmup.MAX_HISTORY_BARS`, the API's `supplementary.
 * MAX_FEED_HISTORY_BARS`): used ONLY for the note shown before the user tries; the API's refusal is the authority.
 * Patch D45d: a FALLBACK; `GET /api/nodes` `limits` carries the real number (`limitsOf`).
 */
export const LIVE_FEED_HISTORY_LIMIT = 10000;
const FEED_HISTORY_MARGIN = 2;

/** The other coins whose history a live start cannot prepare (`history_bars` + the margin above the limit). */
export function feedsTooLong(feeds: FeedInfoRow[] | undefined | null, limit: number = LIVE_FEED_HISTORY_LIMIT): { instrument_id: string; bars: number; interval: string }[] {
  if (!Array.isArray(feeds)) return [];
  return feeds
    .filter((f) => (f.history_bars ?? 0) + FEED_HISTORY_MARGIN > limit)
    .map((f) => ({ instrument_id: f.instrument_id, bars: (f.history_bars ?? 0) + FEED_HISTORY_MARGIN, interval: f.base_interval ?? "" }));
}

/** The note before the user tries: a strategy with other coins cannot run on Testnet (or a node on the legacy `.env` Demo). */
export function feedsModeNote(hasFeeds: boolean, mode: string | null, paper: boolean): string | null {
  if (!hasFeeds || mode === null) return null;
  if (mode === "mainnet" || paper) return null;
  return `Only Demo (paper) and Mainnet can run a strategy with other coins: the node prepares their history from Bybit's mainnet market data. The active mode is ${mode.toUpperCase()}${mode === "demo" ? " (Bybit's demo trading, not paper)" : ""}: switch the mode in Settings first.`;
}

/** The fallback text of `node_needs_restart` when the API sent no message and the needs name other coins. */
export function needsRestartFallback(needs: unknown): string | null {
  if (!Array.isArray(needs) || !needs.includes("extra_feeds")) return null;
  return "This strategy reads other coins (Market bars blocks), which the running node does not support yet: restart the node (new image) before deploying it. Nothing was deployed.";
}

/** The sentence under the coin picker of the wizard when the strategy has other coins. */
export function tradedCoinNote(otherCoins: readonly string[]): string | null {
  if (otherCoins.length === 0) return null;
  return `This strategy reads ${coinNames(otherCoins)} as other coin${otherCoins.length === 1 ? "" : "s"}: a deployment cannot trade ${otherCoins.length === 1 ? "it" : "them"} (the same coin cannot be traded and read by one strategy).`;
}

// ------------------------------------------------------------------ live status

/** The counters of one instance's other-coin streams without the state: `BTC 0 bars behind · deferred 3 · timeouts 0`; "" without status. */
export function feedStatusDetail(f: FeedStatus | null | undefined): string {
  if (!f) return "";
  // `behind_bars: null` is a coin that has not delivered a bar yet
  const coins = (Array.isArray(f.coins) ? f.coins : []).map((c) => {
    const behind = typeof c?.behind_bars === "number" ? `${c.behind_bars} bar${c.behind_bars === 1 ? "" : "s"} behind` : "no bar yet";
    return `${coinLabel(c)} ${behind}${c?.late ? `, ${c.late} late` : ""}`;
  });
  const counters = (["deferred", "timeouts", "ignored", "held", "held_dropped"] as const)
    .filter((k) => typeof f[k] === "number")
    .map((k) => `${k.replace("_", " ")} ${f[k]}`);
  const waiting = f.waiting_for_history ? ["waiting for history"] : [];
  return [...coins, ...counters, ...waiting].join(" · ");
}

/**
 * Patch D45d: the bars of an other coin that the node could not put into its history when the strategy started
 * (`history.gap_bars` per feed number > 0: the exchange was down or slow, the shared start budget was used up, or
 * more than five bars were missing), with the coin and what the start top-up said. null when nothing is missing.
 */
export function feedGapText(f: FeedStatus | null | undefined): string | null {
  const history = f?.history;
  const gaps = history && typeof history === "object" ? (history as Record<string, unknown>).gap_bars : null;
  if (!gaps || typeof gaps !== "object") return null;
  const byFeed = new Map<string, string>();
  for (const c of Array.isArray(f?.coins) ? (f?.coins ?? []) : []) {
    if (typeof c?.feed === "number" && typeof c.instrument_id === "string") byFeed.set(String(c.feed), coinOf(c.instrument_id));
  }
  const parts = Object.entries(gaps as Record<string, unknown>)
    .filter(([, n]) => typeof n === "number" && Number.isFinite(n) && n > 0)
    .map(([feed, n]) => `${byFeed.get(feed) ?? `coin ${feed}`} is missing ${n} bar${n === 1 ? "" : "s"} of its history`);
  if (parts.length === 0) return null;
  const top = (history as Record<string, unknown>).start_top_up;
  const note = top && typeof top === "object" && typeof (top as Record<string, unknown>).note === "string" ? ((top as Record<string, unknown>).note as string) : "";
  return `${parts.join("; ")} (a hole since the start${note ? `; start top-up: ${note}` : ""})`;
}

/**
 * Patch D45d: why loading instances wait a moment before they start (the engine defers a strategy that reads other
 * coins until their newest bar is final): the node's `start_wait` text per instance, `[]` for an older node or when
 * nobody waits.
 */
export function startWaits(instances: readonly { start_wait?: unknown }[] | undefined | null): string[] {
  return (Array.isArray(instances) ? instances : []).map((i) => i?.start_wait).filter((t): t is string => typeof t === "string" && t !== "");
}

/** `ok` / `stale` and the counters of one instance: `ok · BTC 0 bars behind · deferred 3 · timeouts 0`; "" without status. */
export function feedStatusText(f: FeedStatus | null | undefined): string {
  if (!f) return "";
  return [f.state, feedStatusDetail(f)].filter(Boolean).join(" · ");
}

// ------------------------------------------------------------------ a free default coin for a new block

const SUGGESTED_COINS = ["ETHUSDT", "BTCUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT"];

/**
 * The instrument a NEW Market bars block starts with: the first of a few liquid coins that is neither the traded
 * coin nor another block's coin, in the traded coin's product type (LINEAR when there is no traded coin yet). Null
 * when `fallback` (the catalog default) is already free, so the catalog value stays as it is.
 */
export function suggestFeedCoin(main: string | null, feeds: readonly string[], fallback: string): string | null {
  const taken = new Set([...(main ? [main] : []), ...feeds]);
  if (!taken.has(fallback)) return null;
  const product = (main ? productOf(main) : "") || "LINEAR";
  const free = SUGGESTED_COINS.map((s) => `${s}-${product}.BYBIT`).find((id) => !taken.has(id));
  return free ?? null;
}
