// Patch D71: what the Data page says about damaged candle files. The recorder status lists the files that
// were moved to quarantine, the series that cannot be stored right now and the repairs it applied.
import type { Recording } from "./types";

export type RecorderStatus = NonNullable<Recording["recorder"]>;

export interface StoreNotice {
  kind: "bad" | "warn";
  title: string;
  lines: string[];
}

/** "BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL" -> "BTCUSDT-LINEAR 1-MINUTE" (the series as people name it) */
export function seriesLabel(barType: string | null | undefined): string {
  if (!barType) return "a candle file";
  const m = /^(.+)\.BYBIT-(.+?)-(?:LAST|MARK)-(?:EXTERNAL|INTERNAL)$/.exec(barType);
  return m ? `${m[1]} ${m[2]}` : barType;
}

/** what a quarantined file belonged to: its series, or the instrument whose definition it was */
function whatIsDamaged(q: { series: string | null; folder?: string | null }): string {
  if (q.series) return seriesLabel(q.series);
  return q.folder ? `the definition of ${q.folder}` : "a candle file";
}

/** "2026-11-23T11:00:34Z" -> "2026-11-23 11:00 UTC" */
export function shortUtc(iso: string | null | undefined): string {
  const m = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/.exec(iso ?? "");
  return m ? `${m[1]} ${m[2]} UTC` : (iso ?? "");
}

/**
 * The notices to show, worst first. A quarantined file whose time span the series covers again
 * (`history_back`) needs nothing from the owner and is not listed.
 */
export function storeNotices(r: RecorderStatus | null | undefined): StoreNotice[] {
  const out: StoreNotice[] = [];
  if (!r) return out;
  const open = (r.quarantined ?? []).filter((q) => !q.history_back);
  if (open.length > 0) {
    out.push({
      kind: "bad",
      title: "Some stored candle files were damaged, most likely by a power cut or a crash. They were moved aside and kept (nothing was deleted). Download the history again for these series:",
      lines: open.map((q) => `${whatIsDamaged(q)}: a damaged file was moved aside at ${shortUtc(q.time)}${q.span_start && q.span_end ? `; it held candles from ${shortUtc(q.span_start)} to ${shortUtc(q.span_end)}` : ""}.`),
    });
  }
  const failing = r.flush_failing ?? [];
  if (failing.length > 0) {
    out.push({
      kind: "bad",
      title: "The recorder cannot store new candles for these series right now. It keeps them in memory and tries again. If this stays, download the history again for these series:",
      lines: failing.map((f) => `${seriesLabel(f.series)}: ${f.error} (since ${shortUtc(f.since)})`),
    });
  }
  const fixed = r.recovered ?? [];
  if (fixed.length > 0) {
    out.push({
      kind: "warn",
      title: "A rewrite of these candle series was interrupted. It was repaired and no candles were lost. Nothing to do:",
      lines: fixed.map((f) => `${seriesLabel(f.series)}: repaired ${shortUtc(f.time)}.`),
    });
  }
  const stuck = r.recovery_failed ?? [];
  if (stuck.length > 0) {
    out.splice(0, 0, {
      kind: "bad",
      title: "A repair of these candle series could not be finished. The old candles are kept safe. Download the history again for these series, and ask for help if this stays:",
      lines: stuck.map((s) => `${seriesLabel(s.series)}: not repaired yet (since ${shortUtc(s.time)}).`),
    });
  }
  return out;
}
