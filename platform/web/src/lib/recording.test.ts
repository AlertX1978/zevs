import assert from "node:assert/strict";
import { test } from "node:test";
import { recordingChanges, recordingDraftOf, recordingLines, sameRecording } from "./recording.ts";
import type { MarketRecording } from "./types.ts";

const RUN = { enabled: true, bar_spec: "1-MINUTE-LAST", second_bars: true };

function rec(over: Partial<MarketRecording> = {}): MarketRecording {
  return {
    stored: { enabled: null, bar_spec: null, second_bars: null },
    env_default: RUN,
    effective: RUN,
    sources: { enabled: "env", bar_spec: "env", second_bars: "env" },
    running: RUN,
    pending: false,
    waiting: {},
    problems: [],
    bar_specs: ["1-MINUTE-LAST", "5-MINUTE-LAST"],
    applies: "next_start",
    note: "",
    ...over,
  };
}

test("the controls show what the node will use at its next start", () => {
  assert.deepEqual(recordingDraftOf(rec()), RUN);
  assert.deepEqual(recordingDraftOf(rec({ effective: { enabled: false, bar_spec: "5-MINUTE-LAST", second_bars: false } })), { enabled: false, bar_spec: "5-MINUTE-LAST", second_bars: false });
});

test("a value the API does not know yet falls back to what the node runs, then to the built-in default", () => {
  const unknown = { enabled: null, bar_spec: null, second_bars: null };
  assert.deepEqual(recordingDraftOf(rec({ effective: unknown, env_default: null, running: { enabled: false, bar_spec: "1-HOUR-LAST", second_bars: false } })), { enabled: false, bar_spec: "1-HOUR-LAST", second_bars: false });
  assert.deepEqual(recordingDraftOf(rec({ effective: unknown, env_default: null, running: null })), { enabled: false, bar_spec: "1-MINUTE-LAST", second_bars: true });
});

test("only the values the owner changed are sent", () => {
  const base = recordingDraftOf(rec());
  assert.deepEqual(recordingChanges(base, rec()), {});
  assert.deepEqual(recordingChanges({ ...base, enabled: false }, rec()), { enabled: false });
  assert.deepEqual(recordingChanges({ ...base, bar_spec: "5-MINUTE-LAST", second_bars: false }, rec()), { bar_spec: "5-MINUTE-LAST", second_bars: false });
  assert.equal(sameRecording(base, { ...base }), true);
  assert.equal(sameRecording(base, { ...base, enabled: false }), false);
});

test("one plain line per value that waits for the node's next start", () => {
  assert.deepEqual(recordingLines(rec()), []);
  const lines = recordingLines(rec({ waiting: { enabled: false, bar_spec: "5-MINUTE-LAST" }, pending: true }));
  assert.deepEqual(lines, ["Recording: the node runs it on, waiting off.", "Candle size: the node runs 1-MINUTE-LAST, waiting 5-MINUTE-LAST."]);
  assert.deepEqual(recordingLines(rec({ running: null, waiting: { enabled: false } })), []);
  for (const line of lines) assert.doesNotMatch(line, /docker|\.env|RECORD_/);
});

test("the refusal of switching recording off with a second-candle deployment is shown in the API's own words (round 2)", async () => {
  const { mapSettingsError } = await import("./settings.ts");
  const text = "A deployed strategy uses second candles (EMA, 1a2b3c4d). Switching recording off would stop its candles at the node's next start. Stop it first. Nothing was changed.";
  const mapped = mapSettingsError({ status: 409, code: "recording_in_use", message: text, payload: {} } as never);
  assert.equal(mapped.message, text);
  assert.equal(mapped.kind, "deployment_active");
  assert.match(mapSettingsError({ status: 409, code: "recording_in_use", message: "", payload: {} } as never).message, /Nothing was changed/);
});
