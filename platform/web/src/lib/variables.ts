// Variables of a graph (Patch 2.1): listing, usage counts and unique names for the Builder.

import type { NodeDef, ParamDef, ParamValue } from "./types.ts";
import { REF_RE, VARIABLE_NAME_RE, RESERVED_VARIABLE_NAMES } from "./expr.ts";

/** A canvas node as far as this file needs it. */
export interface VarNode {
  id: string;
  data: { def: Pick<NodeDef, "id" | "params">; params?: Record<string, ParamValue> };
}

export interface VarInfo {
  name: string;
  nodeId: string;
  kind: string;
  /** constant value / input default (null for calculated and state) */
  value: number | null;
  expr: string | null;
  state: string | null;
  min: number | null;
  max: number | null;
  integer: boolean;
}

export const VARIABLE_KINDS = ["constant", "input", "calculated", "state"] as const;

const str = (v: ParamValue | undefined): string => (typeof v === "string" ? v : "");
const num = (v: ParamValue | undefined): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);

/** Every `variable` node with a usable name, in canvas order. */
export function variablesOf(nodes: VarNode[]): VarInfo[] {
  const out: VarInfo[] = [];
  for (const n of nodes) {
    if (n.data.def.id !== "variable") continue;
    const p = n.data.params ?? {};
    const name = str(p.name);
    if (!VARIABLE_NAME_RE.test(name)) continue;
    const kind = str(p.kind) || "constant";
    out.push({
      name,
      nodeId: n.id,
      kind,
      value: kind === "constant" || kind === "input" ? num(p.value) : null,
      expr: kind === "calculated" ? str(p.expr) : null,
      state: kind === "state" ? str(p.state) : null,
      min: kind === "input" ? num(p.min) : null,
      max: kind === "input" ? num(p.max) : null,
      integer: kind === "input" && p.integer === true,
    });
  }
  return out;
}

const VAR_IN_TEXT = /\$([A-Za-z_][A-Za-z0-9_]{0,31})/g;

/** How many places read each variable: `$name` parameters, expressions, Get variable blocks. */
export function usageOf(nodes: VarNode[], vars: VarInfo[]): Map<string, number> {
  const counts = new Map<string, number>(vars.map((v) => [v.name, 0]));
  const bump = (name: string) => {
    if (counts.has(name)) counts.set(name, (counts.get(name) ?? 0) + 1);
  };
  for (const n of nodes) {
    const p = n.data.params ?? {};
    if (n.data.def.id === "get_variable") bump(str(p.variable));
    for (const spec of n.data.def.params as ParamDef[]) {
      const v = p[spec.name];
      if (typeof v !== "string") continue;
      if (spec.type === "expr") {
        // a variable's own expression only counts while the expression is the active field
        if (n.data.def.id === "variable" && p.kind !== "calculated") continue;
        for (const m of v.matchAll(VAR_IN_TEXT)) bump(m[1]);
      } else if (spec.ref && REF_RE.test(v)) bump(v.slice(1));
    }
  }
  return counts;
}

/** `var`, `var2`, ... that no variable (case-insensitively) and no reserved word uses. */
export function uniqueVariableName(existing: Iterable<string>, base = "var"): string {
  const taken = new Set([...existing].map((n) => n.toLowerCase()));
  for (let i = 1; i < 10000; i++) {
    const candidate = i === 1 ? `${base}1` : `${base}${i}`;
    if (!taken.has(candidate.toLowerCase()) && !RESERVED_VARIABLE_NAMES.has(candidate)) return candidate;
  }
  return `${base}_${Math.random().toString(36).slice(2, 7)}`;
}

/** The message for a `$name` parameter value that does not name a variable, else null. */
export function refProblem(value: string, vars: VarInfo[]): string | null {
  if (!REF_RE.test(value)) return "Write a number, or a variable as $name.";
  const name = value.slice(1);
  return vars.some((v) => v.name === name) ? null : `No variable named ${value}. Add a Variable block, or pick one from the list.`;
}
