// Input parameters of a strategy (Patch 2.1): the editable fields of the Backtest form and the Deploy
// wizard. The API validates again (and the strategy a third time); this only tells the user first.

import type { InputSpec } from "./types.ts";

const NUMBER_RE = /^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$/;

/** Shortest text that reads back as the same number. */
export function inputText(value: number): string {
  return String(value);
}

export function initialInputTexts(specs: InputSpec[]): Record<string, string> {
  return Object.fromEntries(specs.map((s) => [s.name, inputText(s.default)]));
}

export function describeRange(spec: InputSpec): string {
  const lo = spec.min <= -1e12 ? "−∞" : String(spec.min);
  const hi = spec.max >= 1e12 ? "∞" : String(spec.max);
  return `${lo} … ${hi}${spec.integer ? ", whole numbers" : ""}`;
}

export function parseInput(spec: InputSpec, text: string): { value: number | null; error: string | null } {
  const t = text.trim();
  if (!NUMBER_RE.test(t)) return { value: null, error: "Enter a number." };
  const value = Number(t);
  if (!Number.isFinite(value)) return { value: null, error: "Enter a finite number." };
  if (spec.integer && !Number.isInteger(value)) return { value: null, error: "Must be a whole number." };
  if (value < spec.min || value > spec.max) return { value: null, error: `Must be between ${spec.min} and ${spec.max}.` };
  return { value, error: null };
}

/**
 * Patch D78: the inputs of a wizard after the strategy was recompiled as a new version. An input keeps what was typed when the new
 * version still has it under the same name and of the same kind (whole numbers or not) and the text still passes its own check;
 * any other input (new, gone, changed in kind, or no longer valid) takes the new version's default and is named in `reset`.
 */
export function keepInputs(
  oldSpecs: InputSpec[],
  oldTexts: Record<string, string>,
  newSpecs: InputSpec[],
): { texts: Record<string, string>; reset: string[] } {
  const texts: Record<string, string> = {};
  const reset: string[] = [];
  for (const s of newSpecs) {
    const before = oldSpecs.find((o) => o.name === s.name);
    const typed = oldTexts[s.name];
    if (before && before.integer === s.integer && typed !== undefined && parseInput(s, typed).error === null) texts[s.name] = typed;
    else {
      texts[s.name] = inputText(s.default);
      reset.push(s.name);
    }
  }
  for (const o of oldSpecs) if (!newSpecs.some((s) => s.name === o.name)) reset.push(o.name);
  return { texts, reset };
}

/** The one plain sentence that names the inputs `keepInputs` put back to their defaults ("" when none). */
export function resetNotice(reset: string[]): string {
  if (reset.length === 0) return "";
  return `Inputs that are new, gone, changed or not valid are back at their defaults: ${reset.join(", ")}. Check ${reset.length === 1 ? "it" : "them"} before you deploy.`;
}

/** All values (or null when any is invalid) plus the error message per input name. */
export function collectInputs(specs: InputSpec[], texts: Record<string, string>): { values: Record<string, number> | null; errors: Record<string, string> } {
  const values: Record<string, number> = {};
  const errors: Record<string, string> = {};
  for (const s of specs) {
    const r = parseInput(s, texts[s.name] ?? inputText(s.default));
    if (r.error || r.value === null) errors[s.name] = r.error ?? "Enter a number.";
    else values[s.name] = r.value;
  }
  return { values: Object.keys(errors).length ? null : values, errors };
}
