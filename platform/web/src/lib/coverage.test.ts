import assert from "node:assert/strict";
import { test } from "node:test";
import { dayText, describeMissing, downloadAndWait, shortInterval, shouldAutoDownload, summarize, type CoverageDeps, type CoverageReport } from "./coverage.ts";

const report = (over: Partial<CoverageReport> = {}): CoverageReport => ({
  purpose: "backtest",
  instrument_id: "BTCUSDT-LINEAR.BYBIT",
  applicable: true,
  native_warmup: true,
  series: [
    {
      role: "native",
      slot: 2,
      interval: "1-HOUR",
      bar_type: "BTCUSDT-LINEAR.BYBIT-1-HOUR-LAST-EXTERNAL",
      symbol: "BTCUSDT",
      start: "2026-09-01T00:00:00Z",
      end: "2026-10-01T00:00:00Z",
      expected_bars: 720,
      existing_bars: 0,
      missing_bars: 720,
      missing: [{ start: "2026-09-01T00:00:00Z", end: "2026-10-01T00:00:00Z", bars: 720 }],
    },
    {
      role: "base",
      slot: 1,
      interval: "1-MINUTE",
      bar_type: "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL",
      symbol: "BTCUSDT",
      start: "2026-09-30T23:00:00Z",
      end: "2026-10-05T10:30:00Z",
      expected_bars: 6000,
      existing_bars: 5000,
      missing_bars: 1000,
      missing: [{ start: "2026-10-04T00:00:00Z", end: "2026-10-04T16:40:00Z", bars: 1000 }],
    },
  ],
  missing_total_bars: 1720,
  missing_series: 2,
  estimated_requests: 2,
  auto_download: true,
  auto_download_max_klines: 2000,
  complete: false,
  ...over,
});

test("shortInterval and dayText", () => {
  assert.equal(shortInterval("1-HOUR"), "1h");
  assert.equal(shortInterval("15-MINUTE"), "15m");
  assert.equal(shortInterval("1-DAY"), "1d");
  assert.equal(shortInterval("7-FOO"), "7-FOO");
  assert.equal(dayText("2026-09-01T00:00:00Z"), "2026-09-01");
  assert.equal(dayText("2026-10-04T16:40:00Z"), "2026-10-04 16:40");
  assert.equal(dayText("garbage"), "garbage");
});

test("describeMissing labels the Kronos history of a block's own timeframe", () => {
  const base = report().series[0];
  const lines = describeMissing(report({ series: [{ ...base, role: "kronos", slot: 2 }] }));
  assert.deepEqual(lines, ["BTCUSDT 1h (Kronos history): 2026-09-01 → 2026-10-01, ~720 klines"]);
});

test("describeMissing names symbol, interval, role, range and kline count", () => {
  assert.deepEqual(describeMissing(report()), [
    "BTCUSDT 1h (warm-up): 2026-09-01 → 2026-10-01, ~720 klines",
    "BTCUSDT 1m (run range): 2026-10-04 → 2026-10-04 16:40, ~1,000 klines",
  ]);
  assert.deepEqual(describeMissing(report({ series: [] })), []);
});

test("summarize", () => {
  assert.equal(summarize(report()), "1,720 klines in 2 series (about 2 requests)");
  assert.equal(summarize(report({ missing_total_bars: 1, missing_series: 1, estimated_requests: 1 })), "1 kline in 1 series (about 1 request)");
});

test("shouldAutoDownload: only when something is missing and the server says it is small", () => {
  assert.equal(shouldAutoDownload(report()), true);
  assert.equal(shouldAutoDownload(report({ auto_download: false })), false);
  assert.equal(shouldAutoDownload(report({ missing_total_bars: 0, auto_download: false, complete: true })), false);
  assert.equal(shouldAutoDownload(report({ missing_total_bars: 0, auto_download: true })), false);
  assert.equal(shouldAutoDownload(null), false);
});

type States = Record<string, { state: string; progress: number; message: string }[]>;

function fake(states: States, jobs: { id: string; interval: string; reused: boolean }[]) {
  const calls: string[] = [];
  const seen: Record<string, number> = {};
  const deps: CoverageDeps = {
    post: async (path: string) => {
      calls.push(`POST ${path}`);
      return { jobs, report: report() } as never;
    },
    get: async (path: string) => {
      calls.push(`GET ${path}`);
      const id = path.split("/").pop() as string;
      const list = states[id];
      const k = Math.min(seen[id] ?? 0, list.length - 1);
      seen[id] = (seen[id] ?? 0) + 1;
      return { id, ...list[k] } as never;
    },
    sleep: async () => {},
  };
  return { deps, calls };
}

test("downloadAndWait: waits for every job and reports progress", async () => {
  const { deps, calls } = fake(
    {
      a: [
        { state: "running", progress: 0.5, message: "1m: page 1" },
        { state: "completed", progress: 1, message: "BTCUSDT: +10 bars" },
      ],
      b: [{ state: "completed", progress: 1, message: "BTCUSDT: +5 bars" }],
    },
    [
      { id: "a", interval: "1-MINUTE", reused: false },
      { id: "b", interval: "1-HOUR", reused: false },
    ],
  );
  const seen: [number, string][] = [];
  const out = await downloadAndWait(deps, { purpose: "backtest", strategy_id: "s" }, (f, t) => seen.push([f, t]));
  assert.equal(out.ok, true);
  assert.equal(out.message, "BTCUSDT: +10 bars | BTCUSDT: +5 bars");
  assert.equal(calls[0], "POST /coverage/download");
  assert.deepEqual(seen[0], [0.75, "1m: page 1"]);
  assert.equal(seen[seen.length - 1][0], 1);
});

test("downloadAndWait: nothing to download, a failed job, a timeout", async () => {
  const none = await downloadAndWait(fake({}, []).deps, { purpose: "deploy", strategy_id: "s" }, () => {});
  assert.deepEqual([none.ok, none.message], [true, "nothing to download"]);
  const failed = await downloadAndWait(
    fake({ a: [{ state: "failed", progress: 0.2, message: "Bybit refused" }] }, [{ id: "a", interval: "1-HOUR", reused: false }]).deps,
    { purpose: "backtest", strategy_id: "s" },
    () => {},
  );
  assert.deepEqual([failed.ok, failed.message], [false, "Bybit refused"]);
  const slow = await downloadAndWait(
    fake({ a: [{ state: "running", progress: 0.1, message: "slow" }] }, [{ id: "a", interval: "1-HOUR", reused: true }]).deps,
    { purpose: "backtest", strategy_id: "s" },
    () => {},
    { pollMs: 10, timeoutMs: 30 },
  );
  assert.equal(slow.ok, false);
  assert.match(slow.message, /taking too long/);
});
