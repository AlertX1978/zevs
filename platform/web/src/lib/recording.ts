import type { MarketRecording } from "@/lib/types";

/** Patch D73: helpers of the live candle recording controls (Settings, Market data). */
export interface RecordingDraft {
  enabled: boolean;
  bar_spec: string;
  second_bars: boolean;
}

const FALLBACK: RecordingDraft = { enabled: false, bar_spec: "1-MINUTE-LAST", second_bars: true };

/** What the controls show: what the node will use at its next start, else what it runs now, else the built-in default. */
export function recordingDraftOf(rec: MarketRecording): RecordingDraft {
  const pick = <K extends keyof RecordingDraft>(key: K): RecordingDraft[K] => {
    const effective = rec.effective[key];
    if (effective !== null && effective !== undefined) return effective as RecordingDraft[K];
    const running = rec.running?.[key];
    if (running !== null && running !== undefined) return running as RecordingDraft[K];
    return FALLBACK[key];
  };
  return { enabled: pick("enabled"), bar_spec: pick("bar_spec"), second_bars: pick("second_bars") };
}

export function sameRecording(a: RecordingDraft, b: RecordingDraft): boolean {
  return a.enabled === b.enabled && a.bar_spec === b.bar_spec && a.second_bars === b.second_bars;
}

/** The request body: only the values the owner changed (the others stay as they are). */
export function recordingChanges(draft: RecordingDraft, rec: MarketRecording): Partial<RecordingDraft> {
  const base = recordingDraftOf(rec);
  const out: Partial<RecordingDraft> = {};
  if (draft.enabled !== base.enabled) out.enabled = draft.enabled;
  if (draft.bar_spec !== base.bar_spec) out.bar_spec = draft.bar_spec;
  if (draft.second_bars !== base.second_bars) out.second_bars = draft.second_bars;
  return out;
}

const onOff = (v: boolean | string | null | undefined) => (typeof v === "boolean" ? (v ? "on" : "off") : String(v ?? "unknown"));

/** One short sentence per value that is saved but not yet used by the running node. */
export function recordingLines(rec: MarketRecording): string[] {
  const out: string[] = [];
  const running = rec.running;
  if (!running) return out;
  if ("enabled" in rec.waiting) out.push(`Recording: the node runs it ${onOff(running.enabled)}, waiting ${onOff(rec.waiting.enabled)}.`);
  if ("bar_spec" in rec.waiting) out.push(`Candle size: the node runs ${onOff(running.bar_spec)}, waiting ${onOff(rec.waiting.bar_spec)}.`);
  if ("second_bars" in rec.waiting) out.push(`Second candles: the node runs them ${onOff(running.second_bars)}, waiting ${onOff(rec.waiting.second_bars)}.`);
  return out;
}
