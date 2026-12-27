"use client";

import { useMemo, type ReactNode } from "react";
import { CopyButton } from "./ui";

const KEYWORDS = new Set([
  "False", "None", "True", "and", "as", "assert", "async", "await", "break", "class", "continue", "def",
  "del", "elif", "else", "except", "finally", "for", "from", "global", "if", "import", "in", "is",
  "lambda", "nonlocal", "not", "or", "pass", "raise", "return", "try", "while", "with", "yield", "self",
]);

const TOKEN_RE =
  /("""[\s\S]*?"""|'''[\s\S]*?''')|(#[^\n]*)|("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')|(\b\d[\d_]*(?:\.\d+)?(?:e[+-]?\d+)?\b)|(@[\w.]+)|\b(def|class)(\s+)(\w+)|(\b[A-Za-z_]\w*\b)/g;

interface Tok {
  text: string;
  cls?: string;
}

function tokenize(src: string): Tok[] {
  const out: Tok[] = [];
  let last = 0;
  for (const m of src.matchAll(TOKEN_RE)) {
    const idx = m.index ?? 0;
    if (idx > last) out.push({ text: src.slice(last, idx) });
    if (m[1] !== undefined) out.push({ text: m[1], cls: "tk-str" });
    else if (m[2] !== undefined) out.push({ text: m[2], cls: "tk-com" });
    else if (m[3] !== undefined) out.push({ text: m[3], cls: "tk-str" });
    else if (m[4] !== undefined) out.push({ text: m[4], cls: "tk-num" });
    else if (m[5] !== undefined) out.push({ text: m[5], cls: "tk-dec" });
    else if (m[6] !== undefined) {
      out.push({ text: m[6], cls: "tk-kw" }, { text: m[7] ?? "" }, { text: m[8] ?? "", cls: m[6] === "class" ? "tk-cls" : "tk-fn" });
    } else if (m[9] !== undefined) {
      out.push(KEYWORDS.has(m[9]) ? { text: m[9], cls: "tk-kw" } : { text: m[9] });
    }
    last = idx + m[0].length;
  }
  if (last < src.length) out.push({ text: src.slice(last) });
  return out;
}

/** Split tokens at newlines so every source line becomes one block (line numbers via CSS counters). */
function toLines(toks: Tok[]): Tok[][] {
  const lines: Tok[][] = [[]];
  for (const t of toks) {
    const parts = t.text.split("\n");
    parts.forEach((p, i) => {
      if (i > 0) lines.push([]);
      if (p) lines[lines.length - 1].push({ text: p, cls: t.cls });
    });
  }
  return lines;
}

export function CodeView({
  code,
  title,
  meta,
  maxHeight,
}: {
  code: string;
  title?: ReactNode;
  meta?: ReactNode;
  maxHeight?: number | string;
}) {
  const lines = useMemo(() => toLines(tokenize(code)), [code]);
  return (
    <div className="col" style={{ gap: 6, minHeight: 0 }}>
      <div className="row">
        {title && <strong>{title}</strong>}
        <span className="dim mono" style={{ fontSize: 11 }}>
          {lines.length} lines
        </span>
        <div className="sp" />
        {meta}
        <CopyButton text={code} />
      </div>
      <div className="code" style={{ maxHeight }}>
        <pre aria-label="Generated strategy code (read-only)">
          <code>
            {lines.map((ln, i) => (
              <span className="ln" key={i}>
                {ln.length === 0
                  ? "​"
                  : ln.map((t, j) => (
                      <span key={j} className={t.cls}>
                        {t.text}
                      </span>
                    ))}
              </span>
            ))}
          </code>
        </pre>
      </div>
    </div>
  );
}
