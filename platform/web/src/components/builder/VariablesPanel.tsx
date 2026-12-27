"use client";

import { useState } from "react";
import type { VarInfo } from "@/lib/variables";
import { VARIABLE_KINDS } from "@/lib/variables";

const KIND_HELP: Record<string, string> = {
  constant: "a fixed number",
  input: "an editable field in the Backtest form and the Deploy wizard",
  calculated: "an expression, refreshed every bar",
  state: "set by entries: price at the last entry, bars since it, number of entries",
};

function summary(v: VarInfo): string {
  if (v.kind === "constant") return String(v.value ?? 0);
  if (v.kind === "input") return `default ${v.value ?? 0}${v.integer ? " (whole)" : ""}`;
  if (v.kind === "calculated") return v.expr ?? "";
  return v.state ?? "";
}

/** The "Variables" tab of the Builder: every Variable block, where it is read, and a shortcut to add one. */
export function VariablesPanel({
  variables,
  usage,
  onAdd,
  onSelect,
}: {
  variables: VarInfo[];
  usage: Map<string, number>;
  onAdd: (kind: string) => void;
  onSelect: (nodeId: string) => void;
}) {
  const [kind, setKind] = useState<string>("input");
  const inputs = variables.filter((v) => v.kind === "input");
  return (
    <div className="col gap-12" data-testid="variables-panel">
      <p className="dim" style={{ margin: 0 }}>
        A variable is a named value. Use it as <code className="mono">$name</code> in any number parameter or in a Calculus expression, or put it
        on a wire with a <b>Get variable</b> block.
      </p>
      <div className="row wrap">
        <select className="select" aria-label="Variable kind" value={kind} onChange={(e) => setKind(e.target.value)} style={{ width: "auto" }}>
          {VARIABLE_KINDS.map((k) => (
            <option key={k} value={k}>
              {k}
            </option>
          ))}
        </select>
        <button className="btn sm primary" onClick={() => onAdd(kind)}>
          Add variable
        </button>
      </div>
      <span className="hint">{KIND_HELP[kind]}</span>
      {variables.length === 0 ? (
        <p className="dim" data-testid="no-variables">
          No variables yet.
        </p>
      ) : (
        <div className="col" style={{ gap: 4 }} role="list" aria-label="Variables">
          {variables.map((v) => {
            const used = usage.get(v.name) ?? 0;
            return (
              <button key={v.nodeId} role="listitem" className="pal-item" onClick={() => onSelect(v.nodeId)} title="Select this block on the canvas" data-testid={`var-${v.name}`}>
                <span>
                  <b className="mono">${v.name}</b> <span className="badge">{v.kind}</span>
                </span>
                <span className="dim mono" style={{ fontSize: 11, maxWidth: 150, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  {summary(v)}
                </span>
                <span className={`badge ${used === 0 ? "warn" : ""}`}>{used === 0 ? "unused" : `${used} use${used === 1 ? "" : "s"}`}</span>
              </button>
            );
          })}
        </div>
      )}
      {inputs.length > 0 && (
        <div className="hint" data-testid="input-note">
          Input parameters ({inputs.map((v) => `$${v.name}`).join(", ")}) appear as editable fields when you run a backtest or deploy; each run records its
          values.
        </div>
      )}
    </div>
  );
}
