"use client";

import { useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useCollapsed } from "@/lib/collapse-hooks";
import { pageKicker, type NavHref } from "@/lib/nav";
import type { Environment } from "@/lib/types";

export function Spinner({ label }: { label?: string }) {
  return (
    <span className="row" role="status" aria-live="polite">
      <span className="spinner" aria-hidden />
      {label && <span className="muted">{label}</span>}
    </span>
  );
}

export function PageHead({
  page,
  word,
  title,
  sub,
  children,
}: {
  /** the menu entry this page is (its number comes from the menu), or the entry it belongs to */
  page: NavHref;
  /** the page's own word after the number, when it is not a menu entry itself */
  word?: string;
  title: string;
  sub?: ReactNode;
  children?: ReactNode;
}) {
  return (
    <div className="page-head">
      <div>
        <div className="kicker">{pageKicker(page, word)}</div>
        <h1>{title}</h1>
        {sub && <p>{sub}</p>}
      </div>
      <div className="sp" />
      {children}
    </div>
  );
}

/**
 * A titled box. With `collapsible` (a stable name, e.g. "deployments") the panel can be folded to its header: a chevron button
 * (`aria-expanded`, `aria-controls`; Enter / Space) and a click on the title toggle it, `summary` is shown in the header while it
 * is folded, and the state is remembered per name in localStorage (`monitor.collapsed.<name>`, expanded by default).
 * A folded body stays mounted (hidden): the panel keeps its state and polling, and its charts resize when it is shown again.
 */
export function Panel({
  title,
  actions,
  children,
  flush,
  className = "",
  collapsible,
  summary,
}: {
  title?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  flush?: boolean;
  className?: string;
  collapsible?: string;
  summary?: ReactNode;
}) {
  const uid = useId();
  const [collapsed, toggle] = useCollapsed(collapsible);
  const shut = !!collapsible && collapsed;
  const bodyId = `${uid}-body`;
  const titleId = `${uid}-title`;
  return (
    <section className={`panel ${className}${collapsible ? " collapsible" : ""}${shut ? " is-collapsed" : ""}`} data-collapsed={collapsible ? String(shut) : undefined}>
      {(title || actions || collapsible) && (
        <div className="panel-head">
          {collapsible && (
            <button type="button" className="panel-toggle no-drag" aria-expanded={!shut} aria-controls={bodyId} aria-labelledby={title ? titleId : undefined} aria-label={title ? undefined : `${shut ? "Expand" : "Collapse"} panel`} data-testid="panel-toggle" data-panel={collapsible} onClick={toggle}>
              <span aria-hidden="true">{shut ? "▸" : "▾"}</span>
            </button>
          )}
          {title && (
            <h3
              id={titleId}
              className={collapsible ? "panel-title-toggle" : undefined}
              data-testid={collapsible ? "panel-title" : undefined}
              onClick={
                collapsible
                  ? (e) => {
                      // a click on a control inside the title (an info tip) is that control's, not a fold
                      if (!(e.target as HTMLElement).closest("button, a, input, select")) toggle();
                    }
                  : undefined
              }
            >
              {title}
            </h3>
          )}
          {shut && summary ? <span className="dim panel-summary" data-testid="panel-summary">{summary}</span> : null}
          <div className="sp" />
          {actions}
        </div>
      )}
      <div id={bodyId} hidden={shut} className={`panel-body${flush ? " flush" : ""}`}>{children}</div>
    </section>
  );
}

export function Badge({ kind, children, big, wrap }: { kind?: "ok" | "bad" | "warn" | "info"; children: ReactNode; big?: boolean; wrap?: boolean }) {
  return <span className={`badge ${kind ?? ""} ${big ? "big" : ""} ${wrap ? "wrapping" : ""}`}>{children}</span>;
}

/** `paper` marks the Demo environment as the local paper account ("DEMO · PAPER"). */
export function EnvBadge({ env, big, paper }: { env: Environment | string | null | undefined; big?: boolean; paper?: boolean }) {
  if (!env) return <Badge>—</Badge>;
  const label = env === "mainnet" ? "MAINNET · REAL FUNDS" : env === "demo" && paper ? "DEMO · PAPER" : env.toUpperCase();
  return <span className={`badge env-${env} ${big ? "big" : ""}`}>{label}</span>;
}

export function Stat({
  label,
  value,
  sub,
  tone,
}: {
  label: string;
  value: ReactNode;
  sub?: ReactNode;
  tone?: "pos" | "neg" | "";
}) {
  return (
    <div className={`stat ${tone ?? ""}`}>
      <div className="k">{label}</div>
      <div className="v">{value}</div>
      {sub && <div className="s">{sub}</div>}
    </div>
  );
}

/** Patch D14: a small "i" with a hover / focus popover (also in the title attribute for assistive tech and touch). */
export function InfoTip({ text, label = "More information", align = "start" }: { text: string; label?: string; align?: "start" | "end" }) {
  return (
    <span className={`info-tip${align === "end" ? " end" : ""}`} tabIndex={0} role="note" aria-label={`${label}: ${text}`} title={text} data-testid="info-tip">
      <span aria-hidden="true">i</span>
      <span className="info-tip-body" aria-hidden="true">
        {text}
      </span>
    </span>
  );
}

export function Alert({ kind = "info", children }: { kind?: "info" | "warn" | "bad" | "ok"; children: ReactNode }) {
  return (
    <div className={`alert ${kind}`} role={kind === "bad" ? "alert" : undefined}>
      <div>{children}</div>
    </div>
  );
}

export function ProgressBar({ value, indeterminate }: { value?: number; indeterminate?: boolean }) {
  const pct = Math.max(0, Math.min(1, value ?? 0)) * 100;
  return (
    <div className={`progress ${indeterminate ? "indeterminate" : ""}`} role="progressbar" aria-valuenow={Math.round(pct)} aria-valuemin={0} aria-valuemax={100}>
      <i style={{ width: `${pct}%` }} />
    </div>
  );
}

export function Switch({
  checked,
  onChange,
  label,
  disabled,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  label?: ReactNode;
  disabled?: boolean;
}) {
  return (
    <label className="check">
      <span className="switch">
        <input type="checkbox" checked={checked} disabled={disabled} onChange={(e) => onChange(e.target.checked)} />
        <i />
      </span>
      {label}
    </label>
  );
}

export function Field({
  label,
  hint,
  children,
  className = "",
}: {
  label: ReactNode;
  hint?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <label className={`field ${className}`}>
      <span className="lbl">{label}</span>
      {children}
      {hint && <span className="hint">{hint}</span>}
    </label>
  );
}

export function Tabs<T extends string>({
  tabs,
  value,
  onChange,
}: {
  tabs: { id: T; label: ReactNode; count?: number; err?: boolean }[];
  value: T;
  onChange: (id: T) => void;
}) {
  return (
    <div className="tabs" role="tablist">
      {tabs.map((t) => (
        <button key={t.id} role="tab" aria-selected={value === t.id} className={`tab ${value === t.id ? "active" : ""}`} onClick={() => onChange(t.id)}>
          {t.label}
          {t.count !== undefined && t.count > 0 && <span className={`cnt ${t.err ? "err" : ""}`}>{t.count}</span>}
        </button>
      ))}
    </div>
  );
}

export function Modal({
  title,
  onClose,
  children,
  footer,
  wide,
  danger,
  dismissible = true,
}: {
  title: ReactNode;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  wide?: boolean;
  danger?: boolean;
  dismissible?: boolean;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const titleId = useId();
  // Parents pass inline callbacks and re-render on every poll: keep the latest ones in refs and run
  // the focus/keydown effect exactly once, otherwise focus would jump out of the dialog's inputs
  // (e.g. the mainnet confirmation phrase) every time the parent re-renders.
  const closeRef = useRef(onClose);
  const dismissibleRef = useRef(dismissible);
  useEffect(() => {
    closeRef.current = onClose;
    dismissibleRef.current = dismissible;
  });
  useEffect(() => {
    const prev = document.activeElement as HTMLElement | null;
    ref.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && dismissibleRef.current) closeRef.current();
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      prev?.focus?.();
    };
  }, []);
  // Patch 5.4: rendered in <body>. A dialog opened from a panel of the layout grid (react-grid-layout positions its items with a CSS
  // transform) would otherwise be fixed to that panel, not to the window: its backdrop would cover one cell and the panels below
  // could sit over its buttons (Kill, Stop).
  const dialog = (
    <div className="overlay" onMouseDown={(e) => e.target === e.currentTarget && dismissible && onClose()}>
      <div ref={ref} tabIndex={-1} className={`modal ${wide ? "wide" : ""} ${danger ? "danger" : ""}`} role="dialog" aria-modal="true" aria-labelledby={titleId}>
        <div className="modal-head">
          <h3 id={titleId}>{title}</h3>
          <div className="sp" />
          {dismissible && (
            <button className="btn ghost icon sm" aria-label="Close" onClick={onClose}>
              ×
            </button>
          )}
        </div>
        <div className="modal-body">{children}</div>
        {footer && <div className="modal-foot">{footer}</div>}
      </div>
    </div>
  );
  return typeof document === "undefined" ? dialog : createPortal(dialog, document.body);
}

export function ConfirmDialog({
  title,
  children,
  confirmLabel,
  onConfirm,
  onClose,
  danger,
  busy,
  disabled,
  dismissible,
}: {
  title: ReactNode;
  children: ReactNode;
  confirmLabel: string;
  onConfirm: () => void;
  onClose: () => void;
  danger?: boolean;
  busy?: boolean;
  disabled?: boolean;
  /** false: Escape, the backdrop and the close button do nothing (default: they close it) */
  dismissible?: boolean;
}) {
  return (
    <Modal
      title={title}
      onClose={onClose}
      danger={danger}
      dismissible={dismissible}
      footer={
        <>
          <button className="btn" onClick={onClose} disabled={busy}>
            Cancel
          </button>
          <button className={`btn ${danger ? "danger" : "primary"}`} onClick={onConfirm} disabled={busy || disabled}>
            {busy && <span className="spinner" />}
            {confirmLabel}
          </button>
        </>
      }
    >
      {children}
    </Modal>
  );
}

// ------------------------------------------------------------------ table

export interface Col<T> {
  key: string;
  label: ReactNode;
  num?: boolean;
  sort?: (row: T) => number | string | null | undefined;
  render: (row: T) => ReactNode;
  className?: (row: T) => string;
  /** a click in this cell is the cell's own: it does not reach `onRowClick` (e.g. a checkbox column) */
  stopRowClick?: boolean;
}

export function DataTable<T>({
  rows,
  cols,
  rowKey,
  initialSort,
  onRowClick,
  selectedKey,
  empty = "Nothing here yet.",
  maxHeight,
}: {
  rows: T[];
  cols: Col<T>[];
  rowKey: (row: T) => string;
  initialSort?: { key: string; dir: "asc" | "desc" };
  onRowClick?: (row: T) => void;
  selectedKey?: string | null;
  empty?: ReactNode;
  maxHeight?: number | string;
}) {
  const [sort, setSort] = useState(initialSort ?? null);
  const sorted = useMemo(() => {
    if (!sort) return rows;
    const col = cols.find((c) => c.key === sort.key);
    if (!col?.sort) return rows;
    const get = col.sort;
    const dir = sort.dir === "asc" ? 1 : -1;
    return [...rows].sort((a, b) => {
      const x = get(a);
      const y = get(b);
      if (x === y) return 0;
      if (x === null || x === undefined) return 1;
      if (y === null || y === undefined) return -1;
      return (x < y ? -1 : 1) * dir;
    });
  }, [rows, cols, sort]);

  return (
    <div className="tbl-wrap" style={{ maxHeight }}>
      <table className="tbl">
        <thead>
          <tr>
            {cols.map((c) => (
              <th
                key={c.key}
                className={`${c.num ? "num" : ""} ${c.sort ? "sortable" : ""}`}
                aria-sort={sort?.key === c.key ? (sort.dir === "asc" ? "ascending" : "descending") : undefined}
                onClick={
                  c.sort
                    ? () =>
                        setSort((s) =>
                          s?.key === c.key ? { key: c.key, dir: s.dir === "asc" ? "desc" : "asc" } : { key: c.key, dir: "desc" },
                        )
                    : undefined
                }
              >
                {c.label}
                {sort?.key === c.key && <span className="arr">{sort.dir === "asc" ? "▲" : "▼"}</span>}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {sorted.length === 0 && (
            <tr>
              <td colSpan={cols.length} className="empty">
                {empty}
              </td>
            </tr>
          )}
          {sorted.map((r) => {
            const k = rowKey(r);
            return (
              <tr key={k} className={`${onRowClick ? "click" : ""} ${selectedKey === k ? "sel" : ""}`} onClick={onRowClick ? () => onRowClick(r) : undefined}>
                {cols.map((c) => (
                  <td key={c.key} className={`${c.num ? "num" : ""} ${c.className?.(r) ?? ""}`} onClick={c.stopRowClick ? (e) => e.stopPropagation() : undefined}>
                    {c.render(r)}
                  </td>
                ))}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

export function CopyButton({ text, label = "Copy" }: { text: string; label?: string }) {
  const [done, setDone] = useState(false);
  return (
    <button
      className="btn sm"
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          setDone(true);
          setTimeout(() => setDone(false), 1500);
        } catch {
          /* clipboard unavailable (non-secure context): ignore */
        }
      }}
    >
      {done ? "Copied" : label}
    </button>
  );
}

/** Lightning-bolt mark of the Zevs Strategy Lab and Trader (same box and colours as before). */
export function BrandMark({ size = 30 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 40 40" aria-hidden data-testid="brand-mark" data-mark="bolt">
      <rect x="0.5" y="0.5" width="39" height="39" rx="9" fill="#12161c" stroke="#2e3743" />
      <path d="M23.5 6 L10.5 22.5 H18.5 L15.5 34 L29.5 16.5 H21.5 Z" fill="#f7a823" stroke="#f7a823" strokeWidth="1.2" strokeLinejoin="round" />
      <path d="M22.4 11.2 L16.2 19.6 H20.4 Z" fill="#ffc45c" />
    </svg>
  );
}
