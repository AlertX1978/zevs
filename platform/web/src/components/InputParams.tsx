"use client";

import type { InputSpec } from "@/lib/types";
import { collectInputs, describeRange, inputText } from "@/lib/inputs";
import { Field } from "./ui";

/**
 * Editable fields for a strategy's input parameters (Patch 2.1). Shown by the Backtest form and the
 * Deploy wizard; each run / deployment records the values it used.
 */
export function InputParams({
  specs,
  texts,
  onChange,
  what,
  reference,
}: {
  specs: InputSpec[];
  texts: Record<string, string>;
  onChange: (name: string, text: string) => void;
  /** "backtest" | "deployment": wording of the hint */
  what: string;
  /** Patch 3.2: a running deployment this one was copied from; its values are shown beside the new ones */
  reference?: { label: string; values: Record<string, number> } | null;
}) {
  if (specs.length === 0) return null;
  const { errors } = collectInputs(specs, texts);
  return (
    <div className="col" style={{ gap: 8 }} data-testid="input-params">
      <div className="field">
        <span className="lbl">Input parameters</span>
        <span className="hint">Defined by the strategy&apos;s input variables. This {what} records the values it runs with.</span>
        {reference && (
          <span className="hint" data-testid="input-reference-note">
            Copied from <b>{reference.label}</b>; its running values are shown beside each field.
          </span>
        )}
      </div>
      <div className="grid fit" style={{ ["--min" as string]: "170px" }}>
        {specs.map((s) => (
          <Field
            key={s.name}
            label={<span className="mono">${s.name}</span>}
            hint={
              errors[s.name] ? (
                <span style={{ color: "var(--short)" }}>{errors[s.name]}</span>
              ) : (
                <>
                  {describeRange(s)} · default {inputText(s.default)}
                </>
              )
            }
          >
            <input
              className={`input mono ${errors[s.name] ? "invalid" : ""}`}
              data-testid={`input-${s.name}`}
              aria-label={`Input ${s.name}`}
              aria-invalid={!!errors[s.name]}
              inputMode={s.integer ? "numeric" : "decimal"}
              value={texts[s.name] ?? inputText(s.default)}
              onChange={(e) => onChange(s.name, e.target.value)}
            />
            {/* Patch 3.2: the strategy's default beside this deployment's own value (and the running one it was copied from) */}
            <span className="dim mono" style={{ fontSize: 11.5, display: "flex", gap: 10, flexWrap: "wrap" }} data-testid={`input-compare-${s.name}`}>
              <span data-testid={`input-default-${s.name}`}>default: {inputText(s.default)}</span>
              {reference && s.name in reference.values && <span data-testid={`input-running-${s.name}`}>running: {inputText(reference.values[s.name])}</span>}
              {Number((texts[s.name] ?? inputText(s.default)).trim()) !== s.default && <span data-testid={`input-changed-${s.name}`} style={{ color: "var(--warn, #b7791f)" }}>changed</span>}
            </span>
          </Field>
        ))}
      </div>
    </div>
  );
}
