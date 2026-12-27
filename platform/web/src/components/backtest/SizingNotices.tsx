"use client";

import { KRONOS_WARN_CODE, summaryLines, type ForecastRefusal } from "@/lib/forecast";
import type { FeedRefusal } from "@/lib/feeds";
import type { BacktestResult, ForecastInfo, SizingWarning } from "@/lib/types";
import { Alert } from "../ui";

/** Reasons that only mean "the position cap was reached" (expected, not a mis-sized strategy). */
const INFORMATIONAL = new Set(["max_position_reached"]);

/** Entries skipped because of the order size, shown above the results (prominent at 0 trades). */
export function SkippedEntriesBanner({ result }: { result: BacktestResult }) {
  const skipped = result.skipped_entries;
  if (!skipped || skipped.total <= 0) return null;
  const rows = skipped.by_reason.filter((r) => !INFORMATIONAL.has(r.reason));
  if (rows.length === 0) return null;
  const count = rows.reduce((n, r) => n + r.count, 0);
  const none = result.summary.trades === 0 && (result.summary.fills ?? 0) === 0;
  return (
    <Alert kind={none ? "bad" : "warn"}>
      <div data-testid="skipped-entries" style={none ? { fontSize: 14 } : undefined}>
        <b>
          {none
            ? `0 trades and no fills: ${count} entry signal${count === 1 ? " was" : "s were"} skipped because of the order size.`
            : `${count} entry signal${count === 1 ? " was" : "s were"} skipped because of the order size.`}
        </b>
        <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
          {rows.map((r) => (
            <li key={r.reason}>
              <code className="mono">{r.reason}</code> × {r.count}
              {r.detail ? <>: {r.detail}</> : null}
            </li>
          ))}
        </ul>
        <div className="dim" style={{ marginTop: 6 }}>
          Orders smaller than the instrument&apos;s minimum order size are never sent. Raise the position size / Max position
          in the strategy, or pick an instrument with a smaller lot step.
        </div>
      </div>
    </Alert>
  );
}

/** Non-blocking pre-flight sizing warnings, optionally with a "Run anyway" decision. */
export function SizingWarnings({
  warnings,
  forecast,
  otherCoins,
  onRunAnyway,
  onCancel,
  busy,
}: {
  warnings: SizingWarning[];
  /** Patch D45: the pre-flight's other-coins line ("Other coins: BTC (1-MINUTE) · data complete"), null without other coins */
  otherCoins?: string | null;
  /** Patch 5.3: the Kronos forecast summary, shown under the kronos_many_forecasts warning */
  forecast?: ForecastInfo | null;
  onRunAnyway?: () => void;
  onCancel?: () => void;
  busy?: boolean;
}) {
  if (warnings.length === 0) return null;
  return (
    <Alert kind="warn">
      <div data-testid="sizing-warnings">
        <b>Pre-flight check</b>
        {otherCoins && (
          <div className="dim" style={{ fontSize: 12 }} data-testid="preflight-other-coins">
            {otherCoins}
          </div>
        )}
        <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
          {warnings.map((w, i) => (
            <li key={`${w.code}-${i}`}>
              {w.message}
              {w.suggestion ? <span className="dim"> ({w.suggestion})</span> : null}
              {w.code === KRONOS_WARN_CODE && forecast ? <ForecastSummary forecast={forecast} /> : null}
            </li>
          ))}
        </ul>
        {onRunAnyway && (
          <div className="row" style={{ marginTop: 8, gap: 8 }}>
            <button className="btn primary sm" disabled={busy} onClick={onRunAnyway}>
              Run anyway
            </button>
            {onCancel && (
              <button className="btn sm ghost" onClick={onCancel}>
                Dismiss
              </button>
            )}
          </div>
        )}
      </div>
    </Alert>
  );
}

/** Patch 5.3: the Kronos forecast summary of a pre-flight: per block N (and where it came from), forecasts, cache, time. */
export function ForecastSummary({ forecast }: { forecast: ForecastInfo }) {
  return (
    <ul style={{ margin: "4px 0 0", paddingLeft: 18 }} data-testid="kronos-summary">
      {summaryLines(forecast).map((line, i) => (
        <li key={i} className="dim" style={{ fontSize: 12 }}>
          {line}
        </li>
      ))}
    </ul>
  );
}

/** Patch 5.3: a Kronos refusal (too many forecasts, forecaster unavailable): the message, no "Run anyway". */
export function ForecastRefusalPanel({ refusal, onDismiss }: { refusal: ForecastRefusal; onDismiss?: () => void }) {
  return (
    <Alert kind="bad">
      <div data-testid="kronos-refusal" data-kind={refusal.kind}>
        <b>{refusal.kind === "too_many" ? "Too many Kronos forecasts to compute for this run" : refusal.kind === "too_large" ? "Too many Kronos forecasts for one backtest" : "Kronos forecaster unavailable"}</b>
        <div data-testid="kronos-refusal-message" style={{ marginTop: 4 }}>
          {refusal.message}
        </div>
        {refusal.kind !== "unavailable" && refusal.forecast ? <ForecastSummary forecast={refusal.forecast} /> : null}
        {onDismiss && (
          <div className="row" style={{ marginTop: 8 }}>
            <button className="btn sm ghost" onClick={onDismiss}>
              Dismiss
            </button>
          </div>
        )}
      </div>
    </Alert>
  );
}

/** Patch D45: a refusal about the strategy's other coins (data missing, instrument conflict, too many bars): the coins, the lines, no "Run anyway". */
export function FeedRefusalPanel({ refusal, onDismiss }: { refusal: FeedRefusal; onDismiss?: () => void }) {
  return (
    <Alert kind="bad">
      <div data-testid="feed-refusal" data-kind={refusal.kind}>
        <b>{refusal.title}</b>
        <ul style={{ margin: "6px 0 0", paddingLeft: 18 }} data-testid="feed-refusal-lines">
          {refusal.lines.map((l, i) => (
            <li key={i}>{l}</li>
          ))}
        </ul>
        {refusal.hint && (
          <div className="dim" style={{ marginTop: 4 }} data-testid="feed-refusal-hint">
            {refusal.hint}
          </div>
        )}
        {onDismiss && (
          <div className="row" style={{ marginTop: 8 }}>
            <button className="btn sm ghost" onClick={onDismiss}>
              Dismiss
            </button>
          </div>
        )}
      </div>
    </Alert>
  );
}
