// Unit tests of the stream note model (Patch D55). Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import { chartFeedOff, parseStreamsNote, seriesText, streamsWarning, type StreamsNote } from "./streams-note.ts";

const raw = (over: Record<string, unknown> = {}) => ({
  limit: 640,
  followed: 640,
  ignored: { heartbeat: 0, events: 0, telemetry: 0, prices: 0, candles: 2 },
  names: ["data.bars.BTCUSDT-LINEAR.BYBIT-5-SECOND-LAST-INTERNAL", "data.bars.ETHUSDT-LINEAR.BYBIT-5-SECOND-LAST-INTERNAL"],
  candles_off: [
    ["BTCUSDT-LINEAR.BYBIT", "5-SECOND"],
    ["ETHUSDT-LINEAR.BYBIT", "1-MINUTE"],
  ],
  ...over,
});

const note = (over: Record<string, unknown> = {}): StreamsNote => {
  const parsed = parseStreamsNote(raw(over));
  assert.ok(parsed);
  return parsed;
};

test("no note, no ignored stream and malformed values give null, never an error", () => {
  for (const v of [undefined, null, 5, "x", [], {}, { limit: 1 }, raw({ ignored: null }), raw({ limit: "640" }), raw({ followed: -1 }), raw({ limit: 1.5 })]) {
    assert.equal(parseStreamsNote(v), null, JSON.stringify(v));
  }
  assert.equal(parseStreamsNote(raw({ ignored: { heartbeat: 0, events: 0, telemetry: 0, prices: 0, candles: 0 } })), null);
});

test("a good note keeps its numbers and bounds the lists", () => {
  const n = note();
  assert.equal(n.limit, 640);
  assert.equal(n.ignored.candles, 2);
  assert.equal(n.ignored.events, 0);
  assert.equal(n.candlesOff.length, 2);
  const big = note({
    names: Array.from({ length: 50 }, (_, i) => `events.order.S-${i}`),
    candles_off: Array.from({ length: 80 }, (_, i) => [`C${i}USDT-LINEAR.BYBIT`, "5-SECOND"]),
  });
  assert.equal(big.names.length, 6);
  assert.equal(big.candlesOff.length, 24);
});

test("odd entries inside a usable note are dropped", () => {
  const n = note({
    names: ["ok", 5, null, "", "x".repeat(500)],
    candles_off: [["a", "b"], ["a"], "xy", [1, 2], ["c", "d", "e"], ["", "5-SECOND"]],
    ignored: { events: "3", candles: 2, telemetry: -1, prices: 1.5, heartbeat: null, other: 9 },
  });
  assert.deepEqual(n.ignored, { heartbeat: 0, events: 0, telemetry: 0, prices: 0, candles: 2 });
  assert.equal(n.names[0], "ok");
  assert.ok(n.names.every((s) => s.length <= 160));
  assert.deepEqual(n.candlesOff, [{ instrument: "a", interval: "b" }]);
});

test("the warning says what is missing, per kind, in plain words", () => {
  const lines = streamsWarning(
    note({
      followed: 200,
      ignored: { heartbeat: 1, events: 2, telemetry: 1, prices: 3, candles: 8 },
      names: ["events.order.GraphStrategy-009", "events.position.GraphStrategy-009"],
      candles_off: [["BTCUSDT-LINEAR.BYBIT", "5-SECOND"]],
    }),
  );
  assert.equal(lines.length, 6);
  assert.match(lines[0], /follows 200 of the node's streams and has reached its limit/);
  assert.match(lines[1], /heartbeat/);
  assert.match(lines[2], /2 account, order and position streams are not followed \(events\.order\.GraphStrategy-009, events\.position\.GraphStrategy-009\)/);
  assert.match(lines[2], /missing from Orders, Position history, P&L per strategy and the Strategy ledger/);
  assert.match(lines[3], /1 strategy decision stream is not followed.*Decision log of that strategy/);
  assert.match(lines[4], /3 price streams are not followed.*Prices, funding and unrealized profit of those coins/);
  assert.match(lines[5], /8 candle streams are not followed.*BTCUSDT 5 s and 7 more/);
});

test("a single ignored stream is worded in the singular, and only the kinds that are affected appear", () => {
  const lines = streamsWarning(note({ ignored: { heartbeat: 0, events: 1, telemetry: 0, prices: 0, candles: 0 }, names: [] }));
  assert.equal(lines.length, 2);
  assert.match(lines[1], /^1 account, order or position stream is not followed\. Trades of the strategies behind it are missing/);
});

test("series are named by coin and interval", () => {
  assert.equal(seriesText({ instrument: "BTCUSDT-LINEAR.BYBIT", interval: "1-MINUTE" }), "BTCUSDT 1 m");
  assert.equal(seriesText({ instrument: "ETHUSDT-SPOT.BYBIT", interval: "30-SECOND" }), "ETHUSDT-SPOT 30 s");
});

test("a chart is marked when its own series or a series it is folded from is not fed", () => {
  const n = note();
  // 5 s of BTC is off: its own stream
  assert.match(chartFeedOff(n, "BTCUSDT-LINEAR.BYBIT", "5-SECOND") ?? "", /Live feed stopped.*5 s candles of this coin/);
  // BTC 1 s is fed, the 5 s chart of ETH is fed
  assert.equal(chartFeedOff(n, "BTCUSDT-LINEAR.BYBIT", "1-SECOND"), null);
  assert.equal(chartFeedOff(n, "ETHUSDT-LINEAR.BYBIT", "5-SECOND"), null);
  // ETH 1 m is off: its own chart, and every chart of 3 m and longer folds its forming candle from it
  assert.match(chartFeedOff(n, "ETHUSDT-LINEAR.BYBIT", "1-MINUTE") ?? "", /1 m candles/);
  assert.match(chartFeedOff(n, "ETHUSDT-LINEAR.BYBIT", "1-HOUR") ?? "", /1 m candles/);
  assert.equal(chartFeedOff(n, "ETHUSDT-LINEAR.BYBIT", "30-SECOND"), null);
  // a 1 s feed that is off marks every longer chart of the coin
  const one = note({ candles_off: [["BTCUSDT-LINEAR.BYBIT", "1-SECOND"]], ignored: { heartbeat: 0, events: 0, telemetry: 0, prices: 0, candles: 1 } });
  assert.match(chartFeedOff(one, "BTCUSDT-LINEAR.BYBIT", "10-SECOND") ?? "", /1 s candles/);
  assert.match(chartFeedOff(one, "BTCUSDT-LINEAR.BYBIT", "1-SECOND") ?? "", /1 s candles/);
  assert.equal(chartFeedOff(null, "BTCUSDT-LINEAR.BYBIT", "1-SECOND"), null);
});

test("no candle stream ignored: no chart is marked", () => {
  const n = note({ ignored: { heartbeat: 0, events: 1, telemetry: 0, prices: 0, candles: 0 }, candles_off: [["BTCUSDT-LINEAR.BYBIT", "5-SECOND"]] });
  assert.equal(chartFeedOff(n, "BTCUSDT-LINEAR.BYBIT", "5-SECOND"), null);
});
