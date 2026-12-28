"use client";

// Patch D76: the backtest type (Fast / Realistic) and the Realistic settings, as ONE control. The Backtest page
// ("Fill mode") renders it, with the words, defaults and
// validation of `lib/realistic.ts`. The markup and the test ids are the ones the
// Backtest page had before it was moved here.

import { Field } from "@/components/ui";
import {
  BPS_HINT,
  FUNDING_LABEL,
  FUNDING_SENTENCE,
  LIMIT_CHOICES,
  LIMIT_LABEL,
  LIMIT_SENTENCE,
  MODE_LABEL,
  MODE_SENTENCE,
  SLIPPAGE_FIELDS,
  type BacktestMode,
  type LimitFill,
  type SlippageKey,
  type SlippageTexts,
} from "@/lib/realistic";

export interface RealisticOptionsProps {
  /** The heading of the control: "Fill mode" on the Backtest page. */
  label: string;
  /** The type buttons in the order they are shown (the page that opens on Realistic lists it first). */
  modes: readonly BacktestMode[];
  mode: BacktestMode;
  onMode: (mode: BacktestMode) => void;
  bps: SlippageTexts;
  /** Called with the new texts when the user types in one of the three fields. */
  onBps: (next: SlippageTexts) => void;
  /** The message per bad slippage field (from `checkSlippage`); shown through `aria-invalid`. */
  errors: Partial<Record<SlippageKey, string>>;
  funding: boolean;
  onFunding: (on: boolean) => void;
  limitFill: LimitFill;
  onLimitFill: (v: LimitFill) => void;
  /** An extra note under the slippage fields (the Backtest page names the coin's measured numbers there). */
  note?: string | null;
}

export function RealisticOptions(p: RealisticOptionsProps) {
  return (
    <fieldset className="col" style={{ border: 0, padding: 0, margin: 0, gap: 6 }} data-testid="mode-options">
      <span className="lbl">{p.label}</span>
      <div className="seg" role="group" aria-label="Backtest mode">
        {p.modes.map((m) => (
          <button key={m} type="button" className={p.mode === m ? "on" : ""} aria-pressed={p.mode === m} onClick={() => p.onMode(m)}>
            {MODE_LABEL[m]}
          </button>
        ))}
      </div>
      <span className="dim" style={{ fontSize: 11.5 }} data-testid="mode-sentence">
        {MODE_SENTENCE[p.mode]}
      </span>
      {p.mode === "realistic" && (
        <>
          <div className="grid c2" data-testid="bps-fields">
            {SLIPPAGE_FIELDS.map((fld) => (
              <Field key={fld.key} label={fld.label} hint={BPS_HINT}>
                <input
                  className="input mono"
                  inputMode="decimal"
                  aria-label={fld.label}
                  aria-invalid={!!p.errors[fld.key]}
                  value={p.bps[fld.key]}
                  onChange={(e) => p.onBps({ ...p.bps, [fld.key]: e.target.value })}
                />
              </Field>
            ))}
          </div>
          {p.note && (
            <span className="dim" style={{ fontSize: 11.5 }} data-testid="measured-note">
              {p.note}
            </span>
          )}
          <div className="grid c2" data-testid="realistic-switches">
            <div className="col" style={{ gap: 4 }}>
              <span className="lbl">{FUNDING_LABEL}</span>
              <div className="seg" role="group" aria-label={FUNDING_LABEL}>
                {([true, false] as const).map((on) => (
                  <button key={String(on)} type="button" className={p.funding === on ? "on" : ""} aria-pressed={p.funding === on} onClick={() => p.onFunding(on)}>
                    {on ? "On" : "Off"}
                  </button>
                ))}
              </div>
              <span className="dim" style={{ fontSize: 11.5 }} data-testid="funding-sentence">
                {FUNDING_SENTENCE[p.funding ? "on" : "off"]}
              </span>
            </div>
            <div className="col" style={{ gap: 4 }}>
              <span className="lbl">{LIMIT_LABEL}</span>
              <div className="seg" role="group" aria-label={LIMIT_LABEL} style={{ flexDirection: "column" }}>
                {LIMIT_CHOICES.map((c) => (
                  <button key={c.value} type="button" className={p.limitFill === c.value ? "on" : ""} aria-pressed={p.limitFill === c.value} onClick={() => p.onLimitFill(c.value)}>
                    {c.label}
                  </button>
                ))}
              </div>
              <span className="dim" style={{ fontSize: 11.5 }} data-testid="limit-sentence">
                {LIMIT_SENTENCE[p.limitFill]}
              </span>
            </div>
          </div>
        </>
      )}
    </fieldset>
  );
}
