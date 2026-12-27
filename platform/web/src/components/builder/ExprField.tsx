"use client";

import { useId, useState } from "react";
import { applyCompletion, checkExpression, completionsAt, type Suggestion } from "@/lib/expr";
import type { VarInfo } from "@/lib/variables";

/** Dropdown of completions under a text field; `onMouseDown` keeps the focus in the field. */
function Suggestions({ items, active, onPick, id }: { items: Suggestion[]; active: number; onPick: (s: Suggestion) => void; id: string }) {
  if (items.length === 0) return null;
  return (
    <div className="suggest" role="listbox" id={id} data-testid="suggestions" aria-label="Suggestions">
      {items.map((s, i) => (
        <button
          key={s.label}
          type="button"
          role="option"
          aria-selected={i === active}
          className={`suggest-item ${i === active ? "on" : ""}`}
          onMouseDown={(e) => e.preventDefault()}
          onClick={() => onPick(s)}
        >
          <span className="mono">{s.label}</span>
          <span className="dim">{s.detail}</span>
        </button>
      ))}
    </div>
  );
}

/** The expression with a marker under the column of the error, for the inline message. */
function ErrorLine({ text, message, pos }: { text: string; message: string; pos: number }) {
  const single = text.replace(/\s/g, " ");
  return (
    <div className="expr-error" role="alert" data-testid="expr-error">
      <div>{message}</div>
      {pos > 0 && pos <= single.length + 1 && (
        <pre className="mono" aria-hidden>
          {single}
          {"\n"}
          {" ".repeat(pos - 1)}^
        </pre>
      )}
    </div>
  );
}

/**
 * Expression editor (Calculus and calculated variables): a text area with `$` auto-complete and the
 * grammar checked as you type. The server parses it again on every compile.
 */
export function ExprField({
  value,
  onChange,
  allowInputs,
  variables,
  label,
}: {
  value: string;
  onChange: (v: string) => void;
  allowInputs: boolean;
  variables: VarInfo[];
  label: string;
}) {
  const [text, setText] = useState(value);
  const [lastValue, setLastValue] = useState(value);
  const [caret, setCaret] = useState(value.length);
  const [active, setActive] = useState(0);
  const [open, setOpen] = useState(true);
  const listId = useId();
  if (value !== lastValue) {
    // changed from outside (undo, another node selected with the same component instance)
    setLastValue(value);
    setText(value);
  }
  const result = checkExpression(text, allowInputs);
  const known = new Set(variables.map((v) => v.name));
  const unknown = result.variables.filter((n) => !known.has(n));
  const completion = open ? completionsAt(text, caret, variables, allowInputs) : { from: 0, items: [] };
  const items = completion.items;

  function pick(s: Suggestion) {
    const r = applyCompletion(text, completion.from, caret, s.label);
    setText(r.text);
    setLastValue(r.text);
    setCaret(r.caret);
    setActive(0);
    onChange(r.text);
  }

  return (
    <>
      <textarea
        className={`textarea mono ${result.ok && unknown.length === 0 ? "" : "invalid"}`}
        rows={3}
        spellCheck={false}
        aria-label={label}
        aria-invalid={!result.ok || unknown.length > 0}
        aria-controls={items.length ? listId : undefined}
        value={text}
        onChange={(e) => {
          setText(e.target.value);
          setLastValue(e.target.value);
          setCaret(e.target.selectionStart);
          setActive(0);
          setOpen(true);
          onChange(e.target.value);
        }}
        onSelect={(e) => setCaret(e.currentTarget.selectionStart)}
        onKeyDown={(e) => {
          if (items.length === 0) return;
          if (e.key === "ArrowDown") {
            e.preventDefault();
            setActive((a) => (a + 1) % items.length);
          } else if (e.key === "ArrowUp") {
            e.preventDefault();
            setActive((a) => (a + items.length - 1) % items.length);
          } else if (e.key === "Enter" || e.key === "Tab") {
            e.preventDefault();
            pick(items[Math.min(active, items.length - 1)]);
          } else if (e.key === "Escape") {
            e.preventDefault();
            setOpen(false);
          }
        }}
      />
      <Suggestions items={items} active={active} onPick={pick} id={listId} />
      {!result.ok && result.error ? (
        <ErrorLine text={text} message={result.error.message} pos={result.error.pos} />
      ) : unknown.length > 0 ? (
        <div className="expr-error" role="alert" data-testid="expr-error">
          No variable named {unknown.map((n) => `$${n}`).join(", ")}. Add a Variable block with that name.
        </div>
      ) : (
        <span className="hint" data-testid="expr-ok">
          {result.type === "bool" ? "A comparison: true/false, leaves on the Signal output." : "A number: leaves on the Number output."}
        </span>
      )}
    </>
  );
}

/**
 * A number parameter that also takes a variable written $name (`ref` parameters): shows `$` suggestions
 * for the variables this parameter may read ("static": constants and inputs only).
 */
export function RefNumberField({
  value,
  onChange,
  variables,
  isInt,
  min,
  max,
  staticOnly,
  label,
}: {
  value: number | string;
  onChange: (v: number | string) => void;
  variables: VarInfo[];
  isInt: boolean;
  min?: number;
  max?: number;
  staticOnly: boolean;
  label: string;
}) {
  const [text, setText] = useState(String(value));
  const [lastValue, setLastValue] = useState(value);
  const [focus, setFocus] = useState(false);
  const [active, setActive] = useState(0);
  const listId = useId();
  if (value !== lastValue) {
    setLastValue(value);
    setText(String(value));
  }
  const t = text.trim();
  const isRef = t.startsWith("$");
  const usable = variables.filter((v) => !staticOnly || v.kind === "constant" || v.kind === "input");
  let problem: string | null = null;
  if (isRef) {
    const name = t.slice(1);
    const v = variables.find((x) => x.name === name);
    if (!/^\$[A-Za-z_][A-Za-z0-9_]{0,31}$/.test(t)) problem = "A variable is written $name (letters, digits, _).";
    else if (!v) problem = `No variable named ${t}. Add a Variable block, or pick one from the list.`;
    else if (staticOnly && v.kind !== "constant" && v.kind !== "input") problem = `${t} is a ${v.kind} variable; this parameter needs a constant or input variable.`;
    else if (v.kind === "constant" && v.value !== null && ((min !== undefined && v.value < min) || (max !== undefined && v.value > max) || (isInt && !Number.isInteger(v.value))))
      problem = `${t} = ${v.value} does not fit this parameter (${min ?? "−∞"} … ${max ?? "∞"}${isInt ? ", whole numbers" : ""}).`;
  } else {
    const n = Number(t);
    if (t === "" || !Number.isFinite(n)) problem = "Enter a number, or a variable written $name.";
    else if (isInt && !Number.isInteger(n)) problem = "Must be a whole number.";
    else if (min !== undefined && n < min) problem = `Minimum is ${min}.`;
    else if (max !== undefined && n > max) problem = `Maximum is ${max}.`;
  }
  const word = t.startsWith("$") ? t : "";
  const items: Suggestion[] =
    focus && word
      ? usable
          .filter((v) => `$${v.name}`.toLowerCase().startsWith(word.toLowerCase()) && `$${v.name}` !== word)
          .slice(0, 8)
          .map((v) => ({ label: `$${v.name}`, kind: "variable" as const, detail: v.kind }))
      : [];

  function commit(next: string) {
    setText(next);
    const tt = next.trim();
    const n = Number(tt);
    if (tt.startsWith("$")) {
      if (/^\$[A-Za-z_][A-Za-z0-9_]{0,31}$/.test(tt)) {
        setLastValue(tt);
        onChange(tt);
      }
    } else if (tt !== "" && Number.isFinite(n)) {
      setLastValue(n);
      onChange(n);
    }
  }

  return (
    <>
      <input
        className={`input mono ${problem ? "invalid" : ""}`}
        aria-label={label}
        aria-invalid={!!problem}
        aria-controls={items.length ? listId : undefined}
        spellCheck={false}
        autoComplete="off"
        value={text}
        placeholder="number or $variable"
        onFocus={() => setFocus(true)}
        onBlur={() => setFocus(false)}
        onChange={(e) => {
          setActive(0);
          commit(e.target.value);
        }}
        onKeyDown={(e) => {
          if (items.length === 0) return;
          if (e.key === "ArrowDown") {
            e.preventDefault();
            setActive((a) => (a + 1) % items.length);
          } else if (e.key === "ArrowUp") {
            e.preventDefault();
            setActive((a) => (a + items.length - 1) % items.length);
          } else if (e.key === "Enter" || e.key === "Tab") {
            e.preventDefault();
            commit(items[Math.min(active, items.length - 1)].label);
          }
        }}
      />
      <Suggestions items={items} active={active} onPick={(s) => commit(s.label)} id={listId} />
      {problem ? (
        <span className="hint" style={{ color: "var(--short)" }}>
          {problem}
        </span>
      ) : (
        <span className="hint">
          {isRef ? `Reads the variable ${t} (${usable.find((v) => `$${v.name}` === t)?.kind ?? ""}).` : `${min ?? "−∞"} … ${max ?? "∞"} — or type $ to use a variable`}
        </span>
      )}
    </>
  );
}
