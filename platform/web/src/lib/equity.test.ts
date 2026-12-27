import assert from "node:assert/strict";
import { test } from "node:test";
import { drawdownLine, equityLine, fmtEquity, fmtPct, mergePoints, parseEquityResponse, parsePoints, parseSessionEquity, parseSessionEquitySummary, parseSummary, isStaleSeries, newSessionNote, seriesStart, withLiveTail, type EquityPoint } from "./equity.ts";

const summary = { generation: 2, currency: "USDT", points: 3, equity: 10055.5, peak: 10100, drawdown_pct: -0.4406, max_drawdown_pct: -1.2, thinned: false, unpriced_positions: 0, started_at: 1_800_000_000, reset_reason: "restart" };

test("the summary is parsed and a wrong shape is not a summary", () => {
  assert.deepEqual(parseSummary(summary), summary);
  assert.equal(parseSummary(null), null);
  assert.equal(parseSummary({ currency: "USDT" }), null);
  const odd = parseSummary({ generation: 1, equity: "x", peak: null, max_drawdown_pct: "y" });
  assert.ok(odd);
  assert.equal(odd.equity, null);
  assert.equal(odd.max_drawdown_pct, 0);
  assert.equal(odd.currency, null);
});

test("points must be finite triples in strictly increasing time", () => {
  const pts = parsePoints([[1, 10, 0], [2, 11, 0], [2, 99, 0], [1.5, 5, 0], ["3", 1, 0], [4, null, 0], [5, 12], [6, 12, -1], "x", null]);
  assert.deepEqual(pts, [[1, 10, 0], [2, 11, 0], [6, 12, -1]]);
  assert.deepEqual(parsePoints(undefined), []);
});

test("merging dedupes by time, sorts, and keeps the newest points under the cap", () => {
  const a: EquityPoint[] = [[1, 10, 0], [2, 11, 0], [3, 12, 0]];
  const b: EquityPoint[] = [[3, 13, -1], [4, 14, 0]];
  assert.deepEqual(mergePoints(a, b), [[1, 10, 0], [2, 11, 0], [3, 13, -1], [4, 14, 0]]); // the later point at t=3 wins
  assert.equal(mergePoints(a, []), a);
  assert.deepEqual(mergePoints(a, b, 2), [[3, 13, -1], [4, 14, 0]]);
  assert.deepEqual(mergePoints([], a), a);
  assert.deepEqual(mergePoints([[5, 1, 0]], [[1, 2, 0]]), [[1, 2, 0], [5, 1, 0]]); // late series arriving after live points
});

test("the two lines are the equity and the drawdown of the same points", () => {
  const pts: EquityPoint[] = [[1, 100, 0], [2, 90, -10]];
  assert.deepEqual(equityLine(pts), [[1, 100], [2, 90]]);
  assert.deepEqual(drawdownLine(pts), [[1, 0], [2, -10]]);
});

test("figures are formatted for display", () => {
  assert.equal(fmtPct(-3.2145), "-3.21%");
  assert.equal(fmtPct(0), "0.00%");
  assert.equal(fmtPct(null), "—");
  assert.equal(fmtPct(Number.NaN), "—");
  assert.equal(fmtEquity(10055.5, "USDT"), "10,055.50 USDT");
  assert.equal(fmtEquity(null, "USDT"), "—");
  assert.equal(fmtEquity(5, null), "5.00");
});

test("the endpoint answer is parsed whole", () => {
  const r = parseEquityResponse({ ...summary, series: [[1, 10, 0], [2, 9, -10]], paper: true });
  assert.equal(r.summary?.generation, 2);
  assert.equal(r.series.length, 2);
  assert.equal(r.paper, true);
  const empty = parseEquityResponse("nope");
  assert.deepEqual([empty.summary, empty.series, empty.paper], [null, [], false]);
});

test("a stored session curve needs points; its list summary is just totals", () => {
  assert.equal(parseSessionEquity(null), null);
  assert.equal(parseSessionEquity({ points: [] }), null);
  const doc = parseSessionEquity({ currency: "USDT", peak: 10100, max_drawdown_pct: -2, points: [[1, 10000, 0], [2, 9900, -1]] });
  assert.ok(doc);
  assert.equal(doc.points.length, 2);
  assert.equal(doc.max_drawdown_pct, -2);
  const s = parseSessionEquitySummary({ currency: "USDT", points: 2, start: 10000, end: 9900, peak: 10100, max_drawdown_pct: -2 });
  assert.equal(s?.end, 9900);
  assert.equal(parseSessionEquitySummary(5), null);
});

const LIVE = { live: true };

test("the live tail draws the last value on to the current time", () => {
  const pts: EquityPoint[] = [[100, 10, 0], [105, 9.5, -5]];
  assert.deepEqual(withLiveTail(pts, 130, LIVE), [[100, 10, 0], [105, 9.5, -5], [130, 9.5, -5]]);
  assert.deepEqual(pts.length, 2); // the input is not changed
  assert.equal(withLiveTail(pts, 105.5, LIVE), pts); // less than a second: nothing to add
  assert.equal(withLiveTail(pts, 90, LIVE), pts); // a clock behind the last point: nothing to add
  assert.deepEqual(withLiveTail([], 130, LIVE), []); // no point, no line
  const one = withLiveTail([[100, 10, 0]], 160, LIVE);
  assert.equal(one.length, 2); // a single sample becomes a line
  assert.deepEqual(equityLine(one), [[100, 10], [160, 10]]);
  assert.deepEqual(drawdownLine(one), [[100, 0], [160, 0]]);
});

test("no tail when the feed is not live, when the data is older than 300 s, and never past the dashboard's now", () => {
  const pts: EquityPoint[] = [[1000, 10, 0]];
  assert.equal(withLiveTail(pts, 1030, { live: false }), pts); // socket closed / node stale / Redis down
  assert.equal(withLiveTail(pts, 1000 + 300.5, LIVE), pts); // too old
  assert.equal(withLiveTail(pts, 1000 + 300, LIVE).length, 2);
  assert.equal(isStaleSeries(pts, 1000 + 301), true);
  assert.equal(isStaleSeries(pts, 1000 + 60), false);
  assert.equal(isStaleSeries([], 5000), false);
  // a browser clock 60 s ahead: with the offset (dashboard clock - browser clock = -60) the tail ends at the dashboard's now
  const dashboardNow = 1020;
  const browserNow = dashboardNow + 60;
  const tail = withLiveTail(pts, browserNow + (dashboardNow - browserNow), LIVE);
  assert.equal(tail[tail.length - 1][0], dashboardNow);
  assert.equal(withLiveTail(pts, dashboardNow + 0.5 - 20, LIVE), pts); // dashboard time just after the point: still nothing
});

test("the start of a series", () => {
  assert.equal(seriesStart(parseSummary(summary), []), 1_800_000_000);
  assert.equal(seriesStart(parseSummary({ ...summary, started_at: undefined }), [[7, 1, 0]]), 7);
  assert.equal(seriesStart(parseSummary({ ...summary, started_at: undefined }), []), null);
  assert.equal(seriesStart(null, []), null);
});

test("the new-session note gives the real reason", () => {
  const sm = (over: Record<string, unknown>) => parseSummary({ ...summary, ...over });
  const pt: EquityPoint[] = [[1, 1, 0]];
  const restart = newSessionNote(sm({ reset_reason: "restart" }), pt, true, "10:00:00");
  assert.equal(restart?.kind, "restart");
  assert.match(restart?.text ?? "", /^New paper session since 10:00:00 \(the node restarted, e\.g\. after a deploy\); the previous session's curve is in Previous paper sessions\.$/);
  assert.match(newSessionNote(sm({ reset_reason: "restart" }), pt, false, "10:00:00")?.text ?? "", /^New series since 10:00:00 \(the node restarted/);
  const ccy = newSessionNote(sm({ reset_reason: "currency", currency: "BTC" }), pt, true, "10:00:00");
  assert.equal(ccy?.kind, "currency");
  assert.match(ccy?.text ?? "", /account currency changed to BTC/);
  assert.doesNotMatch(ccy?.text ?? "", /restarted/);
  // the monitor itself just started: no "new session"
  assert.equal(newSessionNote(sm({ reset_reason: "start", generation: 1 }), pt, true, "10:00:00"), null);
  const collecting = newSessionNote(sm({ reset_reason: "start", generation: 1 }), [], true, "10:00:00");
  assert.equal(collecting?.kind, "collecting");
  assert.match(collecting?.text ?? "", /^Collecting since 10:00:00 \(the monitor service started\)/);
  assert.doesNotMatch(collecting?.text ?? "", /New session/);
  // an older dashboard without the reason: a series that restarted is a restart, the first one is a start
  assert.equal(newSessionNote(sm({ reset_reason: undefined, generation: 2 }), pt, true, "")?.kind, "restart");
  assert.equal(newSessionNote(sm({ reset_reason: undefined, generation: 1 }), pt, true, ""), null);
  assert.match(newSessionNote(sm({ reset_reason: "restart" }), [], true, "")?.text ?? "", /^New paper session \(the node restarted.*first sample follows/);
  assert.equal(newSessionNote(null, pt, true, ""), null);
});
