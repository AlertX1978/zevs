// Patch D45c: the pure helpers of the supplementary Bars blocks (port labels, the limit of three, the coin rules,
// phases, refusal texts, live status). Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MAX_MARKET_BARS,
  canvasCoins,
  coinNames,
  coinOf,
  deploymentFeedsText,
  extraFeedsNeedText,
  feedCoinProblem,
  feedDeployError,
  feedInfoLines,
  feedPortLabel,
  feedRefusal,
  feedGapText,
  feedStatusText,
  startWaits,
  feedsModeNote,
  feedsTooLong,
  feedsMetaLines,
  feedsMetaText,
  feedsCounterText,
  feedsOf,
  isBarsBlock,
  limitsOf,
  mainCoinProblem,
  marketBarsLimit,
  needsRestartFallback,
  overrideNote,
  phaseText,
  phasesFor,
  preflightCoinsText,
  productOf,
  strategyCoinsText,
  suggestFeedCoin,
  tradedCoinNote,
  typeLimit,
} from "./feeds.ts";
import { visibleOutputs } from "./graph.ts";
import { describeMissing, feedMessages, isOtherCoin, type CoverageReport, type CoverageSeries } from "./coverage.ts";
import { deploymentAlerts } from "./isolation.ts";
import { mapDeployError } from "./settings.ts";
import type { FeedInfoRow, NodeDef } from "./types.ts";

const BTC = "BTCUSDT-LINEAR.BYBIT";
const ETH = "ETHUSDT-LINEAR.BYBIT";
const SOL = "SOLUSDT-LINEAR.BYBIT";

test("coin names and product types", () => {
  assert.equal(coinOf(BTC), "BTC");
  assert.equal(coinOf("BTCUSD-INVERSE.BYBIT"), "BTC");
  assert.equal(coinOf("PEPEUSDC-LINEAR.BYBIT"), "PEPE");
  assert.equal(coinOf("WEIRD-LINEAR.BYBIT"), "WEIRD");
  assert.equal(productOf(BTC), "LINEAR");
  assert.equal(productOf("BTCUSDT-SPOT.BYBIT"), "SPOT");
  assert.equal(productOf("nonsense"), "");
  assert.equal(coinNames([BTC, ETH]), "BTC, ETH");
  assert.equal(feedPortLabel(BTC, "1-HOUR"), "BTC · 1-HOUR");
  assert.equal(isBarsBlock("bars"), true);
  assert.equal(isBarsBlock("market_bars"), true);
  assert.equal(isBarsBlock("ema"), false);
});

test("the palette limit is three blocks, with a reason", () => {
  assert.equal(MAX_MARKET_BARS, 3);
  assert.deepEqual(marketBarsLimit(0), { blocked: false, reason: null });
  assert.deepEqual(marketBarsLimit(2), { blocked: false, reason: null });
  const three = marketBarsLimit(3);
  assert.equal(three.blocked, true);
  assert.match(three.reason ?? "", /at most 3 per strategy \(3 on the canvas\)/);
  assert.equal(typeLimit("market_bars", 3).blocked, true);
  assert.equal(typeLimit("ema", 99).blocked, false);
});

test("the coin rules mirror the compiler's", () => {
  assert.equal(feedCoinProblem(BTC, SOL, []), null);
  assert.equal(feedCoinProblem("", SOL, []), null);
  assert.match(feedCoinProblem(SOL, SOL, []) ?? "", /is the coin the Bars block trades/);
  assert.match(feedCoinProblem(BTC, SOL, [BTC]) ?? "", /already read by another Market bars block/);
  assert.match(feedCoinProblem("BTCUSDT-SPOT.BYBIT", SOL, []) ?? "", /SPOT instrument but the traded coin is LINEAR/);
  // no traded coin on the canvas yet: only the duplicate rule can apply
  assert.equal(feedCoinProblem(BTC, null, []), null);
  assert.match(feedCoinProblem(BTC, null, [BTC]) ?? "", /already read/);
  assert.match(mainCoinProblem(BTC, [BTC, ETH]) ?? "", /traded coin cannot also be another coin/);
  assert.equal(mainCoinProblem(SOL, [BTC, ETH]), null);
  assert.equal(mainCoinProblem("", [BTC]), null);
});

test("canvas coins and a free default coin", () => {
  const node = (id: string, type: string, instrument?: string) => ({ id, data: { def: { id: type }, params: (instrument ? { instrument_id: instrument } : {}) as Record<string, string> } });
  const c = canvasCoins([node("src", "bars", SOL), node("btc", "market_bars", BTC), node("e", "ema"), node("eth", "market_bars", ETH)]);
  assert.deepEqual(c, { main: SOL, feeds: [{ id: "btc", instrument: BTC }, { id: "eth", instrument: ETH }] });
  assert.deepEqual(canvasCoins([node("e", "ema")]), { main: null, feeds: [] });
  assert.equal(suggestFeedCoin(SOL, [], ETH), null); // the catalog default is free
  assert.equal(suggestFeedCoin(ETH, [], ETH), BTC); // the traded coin is the default: next free one
  assert.equal(suggestFeedCoin(SOL, [ETH], ETH), BTC);
  assert.equal(suggestFeedCoin(SOL, [ETH, BTC], ETH), "XRPUSDT-LINEAR.BYBIT"); // SOL is traded: XRP is the next one
  assert.equal(suggestFeedCoin("BTCUSDT-SPOT.BYBIT", [], "BTCUSDT-SPOT.BYBIT"), "ETHUSDT-SPOT.BYBIT");
});

test("Market bars ports are labelled with the coin and the timeframe, one per selected timeframe", () => {
  const out = (name: string) => ({ name, type: "bar" as const, label: name });
  const def = {
    id: "market_bars",
    category: "source",
    label: "Market bars (other coin)",
    description: "",
    singleton: false,
    params: [{ name: "instrument_id", type: "instrument", label: "Instrument", default: ETH }],
    inputs: [],
    outputs: [out("bar"), out("bar_2"), out("bar_3"), out("bar_4")],
  } as unknown as NodeDef;
  assert.deepEqual(visibleOutputs(def, { instrument_id: BTC, interval: "1-MINUTE", interval_2: "1-HOUR" }).map((p) => [p.name, p.label]), [
    ["bar", "BTC · 1-MINUTE"],
    ["bar_2", "BTC · 1-HOUR"],
  ]);
  // one timeframe: still labelled, and only the first port
  assert.deepEqual(visibleOutputs(def, { instrument_id: BTC, interval: "5-MINUTE", interval_2: "" }).map((p) => [p.name, p.label]), [["bar", "BTC · 5-MINUTE"]]);
  // a node that lacks the parameter uses the catalog default coin and 1-MINUTE
  assert.deepEqual(visibleOutputs(def, {}).map((p) => p.label), ["ETH · 1-MINUTE"]);
});

const row = (over: Partial<FeedInfoRow> = {}): FeedInfoRow => ({
  index: 1,
  node_id: "btc",
  instrument_id: BTC,
  timeframes: [
    { slot: 1, clock: 11, port: "bar", interval: "1-MINUTE", used: true },
    { slot: 2, clock: 12, port: "bar_2", interval: "1-HOUR", used: true },
    { slot: 3, clock: 13, port: "bar_3", interval: "1-DAY", used: false },
  ],
  ...over,
});

test("the other coins of a compile", () => {
  assert.deepEqual(feedsOf([row()]), [{ node_id: "btc", instrument_id: BTC, intervals: ["1-MINUTE", "1-HOUR"] }]);
  assert.deepEqual(feedsOf(undefined), []);
  assert.deepEqual(feedInfoLines([row()]), ["BTC: 1-MINUTE, 1-HOUR (block btc)"]);
  assert.deepEqual(feedInfoLines([row({ timeframes: [] })]), ["BTC: no timeframe in use (block btc)"]);
  assert.deepEqual(feedInfoLines(null), []);
  assert.match(extraFeedsNeedText(["extra_feeds"]) ?? "", /extra_feeds/);
  assert.equal(extraFeedsNeedText(["timeframe_blocks"]), null);
  assert.equal(extraFeedsNeedText(undefined), null);
  assert.equal(strategyCoinsText(SOL, [BTC]), "SOLUSDT + BTC");
  assert.equal(strategyCoinsText(SOL, [BTC, ETH]), "SOLUSDT + BTC, ETH");
  assert.equal(strategyCoinsText(SOL, []), "SOLUSDT");
  assert.equal(strategyCoinsText(SOL, undefined), "SOLUSDT");
  assert.equal(strategyCoinsText(null, undefined), "—");
  assert.equal(deploymentFeedsText([{ node_id: "btc", instrument_id: BTC, intervals: ["1-MINUTE", "1-HOUR"] }, { node_id: "eth", instrument_id: ETH, intervals: ["1-HOUR"] }]), "BTC (1-MINUTE, 1-HOUR) · ETH (1-HOUR)");
  assert.equal(deploymentFeedsText(undefined), "");
});

test("the job phases know loading_other_coins and forecasting", () => {
  assert.deepEqual(phasesFor("running"), ["queued", "starting", "validating", "loading_data", "running", "reporting", "finished"]);
  assert.deepEqual(phasesFor("loading_other_coins"), ["queued", "starting", "validating", "loading_data", "loading_other_coins", "running", "reporting", "finished"]);
  // the worker emits loading_data, loading_other_coins, running: the stepper keeps the phase once it was seen
  assert.deepEqual(phasesFor("running", true), ["queued", "starting", "validating", "loading_data", "loading_other_coins", "running", "reporting", "finished"]);
  assert.equal(phasesFor("forecasting")[0], "forecasting");
  assert.equal(phaseText("loading_other_coins"), "loading other coins");
  assert.equal(phaseText("loading_data"), "loading data");
});

test("the result's other coins and counters", () => {
  const meta = {
    coins: [{ feed: 1, node_id: "btc", instrument_id: BTC, bar_type: "x", bars: 43200, history_bars: 25, holes: 1, late: 0 }],
    deferred: 3,
    timeouts: 1,
    ignored: 0,
    holes: 1,
    late: 0,
  };
  assert.equal(feedsMetaText(meta), "Other coins: BTC 43,200 bars");
  assert.deepEqual(feedsMetaLines(meta), ["BTC (BTCUSDT-LINEAR.BYBIT, block btc): 43,200 bars, 25 of history, 1 hole, 0 late"]);
  assert.equal(feedsCounterText(meta), "deferred 3 · timeouts 1 · ignored 0 · holes 1 · late 0");
  assert.equal(feedsCounterText({ coins: [] }), null);
  assert.equal(feedsMetaText(undefined), null);
  // defensive: a coin object that lacks keys reads as en dashes, never NaN / undefined; unknown keys are ignored
  const sparse = { coins: [{ instrument_id: BTC, bars: 10, surprise: 1 }, {}] } as unknown as Parameters<typeof feedsMetaLines>[0];
  assert.deepEqual(feedsMetaLines(sparse), ["BTC (BTCUSDT-LINEAR.BYBIT): 10 bars, – of history, holes –, late –", "? (?): – bars, – of history, holes –, late –"]);
  assert.equal(feedsMetaText(sparse), "Other coins: BTC 10 bars, ? – bars");
  assert.equal(feedsCounterText({ coins: [], deferred: Number.NaN, late: 2 }), "late 2");
  // the new per-coin counters are listed when present
  const richer = { coins: [{ feed: 1, node_id: "btc", instrument_id: BTC, bars: 100, history_bars: 25, holes: 4, late: 0, missing_before_first: 1200, missing_after_last: 3 }], holes: 4 };
  assert.deepEqual(feedsMetaLines(richer), ["BTC (BTCUSDT-LINEAR.BYBIT, block btc): 100 bars, 25 of history, 4 holes, 0 late, 1,200 missing before the first bar, 3 missing after the last bar"]);
  assert.equal(feedStatusText({ state: "ok", alert: null, coins: [{}] }), "ok · ? no bar yet");
  assert.equal(feedStatusText({ state: "ok", alert: null }), "ok");
  assert.equal(feedsMetaText({ coins: [] }), null);
  assert.deepEqual(feedsMetaLines(undefined), []);
  assert.equal(preflightCoinsText({ coins: [{ index: 1, node_id: "btc", instrument_id: BTC, base_interval: "1-MINUTE" }], data_ok: true, problems: [], warnings: [] }), "Other coins: BTC (1-MINUTE) · data complete");
  assert.equal(preflightCoinsText({ coins: [{ index: 1, node_id: "btc", instrument_id: BTC, base_interval: "1-MINUTE" }], data_ok: false, problems: [{ message: "m" }], warnings: [] }), "Other coins: BTC (1-MINUTE) · 1 problem");
  assert.equal(preflightCoinsText(undefined), null);
});

test("backtest refusals about the other coins are readable", () => {
  const err = (status: number, code: string, message: string, payload: Record<string, unknown> = {}) => ({ status, code, message, payload });
  const missing = feedRefusal(
    err(409, "feed_data_missing", "joined", {
      feeds: [
        { feed: 1, node_id: "btc", instrument_id: BTC, reason: "absent", message: "BTCUSDT (Market bars block 'btc') has no 1-MINUTE bars" },
        { feed: 2, node_id: "eth", instrument_id: ETH, reason: "history" },
      ],
    }),
  );
  assert.equal(missing?.kind, "feed_data_missing");
  assert.deepEqual(missing?.lines, ["BTCUSDT (Market bars block 'btc') has no 1-MINUTE bars", "ETH: no usable data (history)"]);
  assert.match(missing?.hint ?? "", /Download/);
  assert.deepEqual(feedRefusal(err(409, "feed_data_missing", "only a message"))?.lines, ["only a message"]);
  const conflict = feedRefusal(err(422, "feed_instrument_conflict", "BTCUSDT is one of the strategy's other coins"));
  assert.equal(conflict?.kind, "feed_instrument_conflict");
  assert.deepEqual(conflict?.lines, ["BTCUSDT is one of the strategy's other coins"]);
  assert.match(conflict?.hint ?? "", /TRADED coin only/);
  const bars = feedRefusal(err(422, "feeds_too_many_bars", "the API's own text with figures 123 and 456", { bars: 123, limit: 456 }));
  assert.equal(bars?.kind, "feeds_too_many_bars");
  assert.deepEqual(bars?.lines, ["the API's own text with figures 123 and 456"]); // the message as given, no figures added
  // other errors and wrong statuses are not ours
  assert.equal(feedRefusal(err(409, "something_else", "x")), null);
  assert.equal(feedRefusal(err(500, "feed_data_missing", "x")), null);
  assert.equal(feedRefusal(null), null);
  assert.equal(feedRefusal("boom"), null);
  assert.match(overrideNote([BTC, ETH]) ?? "", /TRADED coin only.*BTC, ETH/);
  assert.equal(overrideNote([]), null);
});

test("deploy refusals about the other coins: the API's own message is shown as it is", () => {
  // the real wording of platform/api/deployments.py (_check_feeds)
  const tradedMessage = `${ETH} is one of this strategy's other coins (a Market bars block reads it), so it cannot also be a coin this deployment trades: pick another coin to trade, or change the strategy's Market bars blocks. Nothing was deployed.`;
  assert.equal(feedDeployError("feed_coin_is_traded", tradedMessage, { instrument_ids: [ETH], feed_instrument_ids: [ETH] }), tradedMessage);
  // only when the API said nothing does the fallback speak (and it is not repeated after a real message)
  const fallback = feedDeployError("feed_coin_is_traded", "", { instrument_ids: [BTC], feed_instrument_ids: [BTC, ETH] });
  assert.match(fallback ?? "", /BTC is one of the strategy's other coins \(BTC, ETH\)/);
  assert.equal((fallback ?? "").match(/Nothing was deployed/g)?.length, 1);
  assert.match(feedDeployError("feed_coin_is_traded", "Request failed (HTTP 422).", { instrument_ids: [BTC], feed_instrument_ids: [BTC] }) ?? "", /one of the strategy's other coins/);
  const unavailableMessage =
    `this strategy reads other coins that cannot be used: ${BTC} is not in the instrument registry: sync the registry (Data page) or pick a listed coin; ${ETH} must be the same product type (LINEAR) as the traded coin. Nothing was deployed.`;
  assert.equal(
    feedDeployError("feed_instrument_unavailable", unavailableMessage, {
      problems: [
        { code: "instrument_not_in_registry", instrument_id: BTC, message: `${BTC} is not in the instrument registry: sync the registry (Data page) or pick a listed coin` },
        { code: "feed_product_mismatch", instrument_id: ETH, message: `${ETH} must be the same product type (LINEAR) as the traded coin` },
      ],
    }),
    unavailableMessage,
  );
  assert.equal(
    feedDeployError("feed_instrument_unavailable", "", { problems: [{ code: "feed_product_mismatch", instrument_id: ETH, message: "" }] }),
    "ETHUSDT-LINEAR.BYBIT is not available Nothing was deployed.",
  );
  const mode = "only Demo (paper) and Mainnet can run a strategy with other coins (Market bars blocks): the node prepares their history from Bybit's mainnet market data (the active mode is TESTNET). Nothing was deployed.";
  assert.equal(feedDeployError("feeds_need_market_data", mode, { environment: "testnet" }), mode);
  assert.match(feedDeployError("feeds_need_market_data", "", {}) ?? "", /Only Demo \(paper\) and Mainnet/);
  const longMessage = "the live node prepares at most 10,000 bars of history per other coin before a start, and BTCUSDT-LINEAR.BYBIT needs 12,002 1-MINUTE bars: this strategy can be backtested but not deployed. Nothing was deployed.";
  assert.equal(feedDeployError("feed_history_too_long", longMessage, { limit: 10000, coins: [{ instrument_id: BTC, history_bars: 12002 }] }), longMessage);
  assert.match(feedDeployError("feed_history_too_long", "", { limit: 10000, coins: [{ instrument_id: BTC, history_bars: 12002 }] }) ?? "", /BTC needs 12,002 bars/);
  assert.equal(feedDeployError("node_needs_restart", "x", {}), null);
  assert.match(needsRestartFallback(["extra_feeds"]) ?? "", /other coins/);
  assert.equal(needsRestartFallback(["timeframe_blocks"]), null);
  assert.equal(needsRestartFallback(undefined), null);
  assert.match(tradedCoinNote([BTC]) ?? "", /reads BTC as other coin: a deployment cannot trade it/);
  assert.match(tradedCoinNote([BTC, ETH]) ?? "", /reads BTC, ETH as other coins: a deployment cannot trade them/);
  assert.equal(tradedCoinNote([]), null);
});

test("the notes shown before the user tries to deploy", () => {
  const row = (history: number) => ({ index: 1, node_id: "btc", instrument_id: BTC, base_interval: "1-MINUTE", history_bars: history });
  assert.deepEqual(feedsTooLong([row(9998)]), []);
  assert.deepEqual(feedsTooLong([row(9999)]), [{ instrument_id: BTC, bars: 10001, interval: "1-MINUTE" }]);
  assert.deepEqual(feedsTooLong(undefined), []);
  assert.equal(feedsModeNote(false, "testnet", false), null);
  assert.equal(feedsModeNote(true, "mainnet", false), null);
  assert.equal(feedsModeNote(true, "demo", true), null);
  assert.match(feedsModeNote(true, "testnet", false) ?? "", /Only Demo \(paper\) and Mainnet.*TESTNET/);
  assert.match(feedsModeNote(true, "demo", false) ?? "", /DEMO \(Bybit's demo trading, not paper\)/);
  assert.equal(feedsModeNote(true, null, false), null);
});

test("the live status of the other coins' streams", () => {
  assert.equal(feedStatusText(null), "");
  assert.equal(feedStatusText({ state: "ok", alert: null, coins: [{ feed: 1, instrument_id: BTC, behind_bars: 0, late: 0 }], deferred: 3, timeouts: 0 }), "ok · BTC 0 bars behind · deferred 3 · timeouts 0");
  // a coin that has not delivered a bar yet is `null`, never "0 bars behind"
  assert.equal(feedStatusText({ state: "ok", alert: null, coins: [{ feed: 1, instrument_id: BTC, behind_bars: null, late: 0 }] }), "ok · BTC no bar yet");
  assert.equal(
    feedStatusText({ state: "stale", alert: "x", coins: [{ feed: 1, instrument_id: BTC, behind_bars: 1, late: 2 }], waiting_for_history: true }),
    "stale · BTC 1 bar behind, 2 late · waiting for history",
  );
});

test("node_needs_restart names the other coins when the API sent no message", () => {
  const err = (payload: Record<string, unknown>, message = "") => ({ status: 409, code: "node_needs_restart", message, retryAfter: null, payload });
  assert.match(mapDeployError(err({ needs: ["extra_feeds"] }))?.message ?? "", /reads other coins \(Market bars blocks\)/);
  assert.match(mapDeployError(err({ needs: ["timeframe_blocks"] }))?.message ?? "", /Kronos forecast or a Volume Profile/); // D44 text stays
  assert.equal(mapDeployError(err({ needs: ["extra_feeds"] }, "the API's own message"))?.message, "the API's own message");
  // the API client's own filler for an empty message is not the API's text
  assert.match(mapDeployError(err({ needs: ["extra_feeds"] }, "Request failed (HTTP 409)."))?.message ?? "", /reads other coins/);
  assert.match(mapDeployError(err({}, "Request failed (HTTP 409)."))?.message ?? "", /Kronos forecast or a Volume Profile/);
});

test("coverage: the other coins' series are listed with their own symbol and per-coin message", () => {
  const series = (over: Partial<CoverageSeries>): CoverageSeries => ({
    role: "base",
    slot: 1,
    interval: "1-MINUTE",
    bar_type: "x",
    symbol: "SOLUSDT",
    start: "2026-10-01T00:00:00Z",
    end: "2026-10-02T00:00:00Z",
    expected_bars: 1440,
    existing_bars: 0,
    missing_bars: 1440,
    missing: [{ start: "2026-10-01T00:00:00Z", end: "2026-10-02T00:00:00Z", bars: 1440 }],
    ...over,
  });
  const report: CoverageReport = {
    purpose: "backtest",
    instrument_id: SOL,
    applicable: true,
    native_warmup: false,
    series: [
      series({}),
      series({ role: "feed", symbol: "BTCUSDT", instrument_id: BTC, node_id: "btc", message: "BTCUSDT (Market bars block 'btc'): 1-MINUTE bars are missing" }),
      series({ role: "feed", slot: 2, interval: "1-HOUR", symbol: "BTCUSDT", instrument_id: BTC, node_id: "btc", message: "BTCUSDT (Market bars block 'btc'): 1-MINUTE bars are missing" }),
      series({ role: "feed", symbol: "ETHUSDT", instrument_id: ETH, node_id: "eth", missing_bars: 0, missing: [], message: "complete" }),
    ],
    missing_total_bars: 2880,
    missing_series: 3,
    estimated_requests: 3,
    auto_download: false,
    auto_download_max_klines: 2000,
    complete: false,
    other_coins: ["BTCUSDT", "ETHUSDT"],
  };
  assert.deepEqual(describeMissing(report), [
    "SOLUSDT 1-minute candles (run range): 2026-10-01 → 2026-10-02, about 1,440",
    "BTCUSDT 1-minute candles (other coin): 2026-10-01 → 2026-10-02, about 1,440",
    "BTCUSDT 1-hour candles (other coin): 2026-10-01 → 2026-10-02, about 1,440",
  ]);
  assert.deepEqual(feedMessages(report), ["BTCUSDT (Market bars block 'btc'): 1-MINUTE bars are missing"]); // once, and only where something is missing
  assert.deepEqual(report.series.map(isOtherCoin), [false, true, true, true]);
});

test("a deployment's feed alert is rebuilt from its instances on an older API and labelled", () => {
  const dep = { instances: [{ instrument_id: SOL, slot: "s", nautilus_strategy_id: "n", feeds: { state: "stale" as const, alert: "BTCUSDT bars stopped 3 minutes ago" } }] };
  assert.deepEqual(deploymentAlerts(dep), [{ kind: "feed", instrument_id: SOL, text: "BTCUSDT bars stopped 3 minutes ago" }]);
  assert.deepEqual(deploymentAlerts({ alerts: [{ kind: "feed", instrument_id: BTC, text: "x" }], instances: [] }), [{ kind: "feed", instrument_id: BTC, text: "x" }]);
});

// Patch D45d, N7: the numbers the web only shows come from the API (`GET /api/nodes` `limits`); the constants are the fallback
test("the limits come from the API's nodes document and fall back to the constants for an older API", () => {
  assert.deepEqual(limitsOf({ limits: { max_market_bars: 2, live_feed_history_limit: 5000 } }), { maxMarketBars: 2, liveFeedHistoryLimit: 5000 });
  assert.deepEqual(limitsOf({}), { maxMarketBars: MAX_MARKET_BARS, liveFeedHistoryLimit: 10000 });
  assert.deepEqual(limitsOf(null), { maxMarketBars: 3, liveFeedHistoryLimit: 10000 });
  assert.deepEqual(limitsOf(undefined), { maxMarketBars: 3, liveFeedHistoryLimit: 10000 });
  // an unusable value (zero, negative, fractional, text) never replaces the fallback
  for (const bad of [0, -1, 2.5, "3", null, Number.NaN]) {
    assert.deepEqual(limitsOf({ limits: { max_market_bars: bad, live_feed_history_limit: bad } }), { maxMarketBars: 3, liveFeedHistoryLimit: 10000 });
  }
  assert.deepEqual(limitsOf({ limits: { max_market_bars: 5 } }), { maxMarketBars: 5, liveFeedHistoryLimit: 10000 });
});

test("the palette limit and the too-long note follow the limit they are given", () => {
  assert.deepEqual(marketBarsLimit(2, 2), { blocked: true, reason: "at most 2 per strategy (2 on the canvas)" });
  assert.deepEqual(marketBarsLimit(3, 5), { blocked: false, reason: null });
  assert.equal(typeLimit("market_bars", 4, 4).blocked, true);
  assert.equal(typeLimit("market_bars", 3, 4).blocked, false);
  assert.equal(typeLimit("ema", 99, 1).blocked, false);
  const long = row({ base_interval: "1-MINUTE", history_bars: 5000 });
  assert.deepEqual(feedsTooLong([long]), []);
  assert.deepEqual(feedsTooLong([long], 5000), [{ instrument_id: BTC, bars: 5002, interval: "1-MINUTE" }]);
  assert.equal(feedsTooLong([long], 4999).length, 1);
});

// Patch D45d, B1: a hole in an other coin's history at the start is visible, with the coin and the start top-up's note
test("feedGapText names the coin, the missing bars and what the start top-up said", () => {
  const status = (history: Record<string, unknown>) => ({ state: "ok" as const, alert: null, coins: [{ feed: 1, instrument_id: BTC }, { feed: 2, instrument_id: ETH }], history });
  assert.equal(feedGapText(null), null);
  assert.equal(feedGapText(status({})), null);
  assert.equal(feedGapText(status({ gap_bars: { 1: 0, 2: 0 } })), null);
  assert.equal(
    feedGapText(status({ gap_bars: { 1: 2, 2: 0 }, start_top_up: { note: "nothing could be fetched; the exchange did not answer within the budget (timed out)" } })),
    "BTC is missing 2 bars of its history (a hole since the start; start top-up: nothing could be fetched; the exchange did not answer within the budget (timed out))",
  );
  assert.equal(feedGapText(status({ gap_bars: { 2: 1 } })), "ETH is missing 1 bar of its history (a hole since the start)");
  assert.match(feedGapText(status({ gap_bars: { 1: 1, 2: 3 } })) ?? "", /BTC is missing 1 bar of its history; ETH is missing 3 bars/);
  // malformed documents never throw
  assert.equal(feedGapText({ state: "ok", alert: null, history: { gap_bars: "x" } }), null);
  assert.equal(feedGapText({ state: "ok", alert: null, history: { gap_bars: { 1: "2" } } }), null);
  assert.equal(feedGapText({ state: "ok", alert: null, history: { gap_bars: { 7: 1 } } }), "coin 7 is missing 1 bar of its history (a hole since the start)");
});

// Patch D45d: the reason a loading instance waits before it starts; an older node (no key) shows nothing
test("startWaits lists the texts of the waiting instances only", () => {
  assert.deepEqual(startWaits(undefined), []);
  assert.deepEqual(startWaits(null), []);
  assert.deepEqual(startWaits([{}, { start_wait: null }, { start_wait: "" }, { start_wait: 5 }]), []);
  assert.deepEqual(startWaits([{ start_wait: "starting in about 1.4 s" }, {}]), ["starting in about 1.4 s"]);
});

// Patch D64: the new job phase downloading_data comes first, like forecasting
test("phasesFor puts downloading_data first and leaves the other phases alone", () => {
  assert.equal(phasesFor("downloading_data")[0], "downloading_data");
  assert.deepEqual(phasesFor("downloading_data").slice(1), phasesFor("queued"));
  assert.equal(phaseText("downloading_data"), "downloading data");
});
