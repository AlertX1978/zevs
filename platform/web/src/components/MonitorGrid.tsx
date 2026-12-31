"use client";

import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import ReactGridLayout, { useContainerWidth, verticalCompactor, type Layout } from "react-grid-layout";
import "react-grid-layout/css/styles.css";
import { describeError } from "@/lib/api";
import { toggleCollapsed, useCollapsedSet } from "@/lib/collapse-hooks";
import {
  GRID_COLS,
  INFO_KINDS,
  KIND_META,
  LATE_INFO_KINDS,
  MAX_LAYOUTS,
  MAX_PANELS,
  NARROW_PX,
  PICKER_KINDS,
  ROW_HEIGHT,
  addInfoPanel,
  addPanel,
  applyPositions,
  canAdd,
  coinChoices,
  configurePanel,
  defaultViewSpec,
  firstUnusedCoin,
  fullDefaultLayout,
  infoKindsIn,
  isChart,
  kindOf,
  missingLateKinds,
  nameProblem,
  openSpec,
  ownsCell,
  panelFit,
  removePanel,
  rowsForPx,
  sameSpec,
  setCompact,
  setFit,
  stackedItems,
  toGridItems,
  type AnyPanel,
  type LayoutSpec,
  type PanelConfig,
  type PanelKind,
  type PanelSpec,
  type GridItem,
  type SavedLayout,
} from "@/lib/layout";
import { useNarrowWindow } from "@/lib/hooks";
import { createLayout, deleteLayout, listLayouts, updateLayout } from "@/lib/layouts-api";
import { loadHidden, safeStorage, saveHidden, setHidden, type HiddenLate } from "@/lib/late-kinds";
import { freeCompactor } from "@/lib/grid-compactors";
import { Alert } from "@/components/ui";

/** What a panel gets from the grid besides its own settings. */
export interface PanelControls {
  editing: boolean;
  /** the panel follows the height of its grid cell (false: a card of natural height, as under the grid) */
  fill: boolean;
  /** the page's own arrangement, not a saved layout and not being edited: a panel with nothing to show then draws nothing (it takes no room) */
  defaultView: boolean;
  /** the instruments the Monitor knows (plus the panel's own) for the instrument select */
  instrumentOptions: string[];
  onConfigure: (patch: Partial<PanelConfig>) => void;
  onRemove: () => void;
  /** Patch 5.4: the panel is folded to its header (remembered per panel in localStorage) */
  collapsed: boolean;
  onToggleCollapse: () => void;
  /** the storage name of this panel's folded state (`monitor.collapsed.<name>`) */
  collapseName: string;
}

interface Problem {
  message: string;
  lines: string[];
}

const sortByName = (list: SavedLayout[]) => [...list].sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base" }));

/** `one` stored in `list` (replacing its old version); when it opens on load, no other layout does. */
function withSaved(list: SavedLayout[], one: SavedLayout): SavedLayout[] {
  const rest = list.filter((l) => l.id !== one.id).map((l) => (one.is_default && l.is_default ? { ...l, is_default: false } : l));
  return sortByName([...rest, one]);
}

/** The name a panel's folded state is stored under: an info panel is single-instance (its kind), a chart is per layout and panel. */
const collapseNameOf = (layoutKey: string, p: AnyPanel) => (isChart(p) ? `chart.${layoutKey}.${p.id}` : p.kind);

/**
 * The Monitor's panel grid with named layouts (Patch 4.1; Patch 5.4: every panel is part of it). The default layout is today's
 * page (one chart card per instrument the Monitor knows, then the info panels); a layout can be edited (add a chart for a chosen
 * coin or an info panel, remove, drag, resize from every edge and corner, configure a chart, fit a panel to its content, fold),
 * saved under a name on the server and opened again from any browser. Edits live in the browser until saved: a failed save shows
 * the problem and keeps them. Read-only for trading: panels only display data.
 *
 * Patch D74: ONE way to draw. The default view is the same grid as a saved layout (from a generated default layout), on a finer
 * grid (24 columns, rows of 14 px, 7 px of padding in every cell so that the visible gap stays 14 px). A panel that follows its
 * content (`fit`) or is folded is drawn only as high as its content, measured with a ResizeObserver and rounded up to whole rows;
 * the stored height is the maximum and is never replaced by the measured one. With `compact` on (the default) the grid closes
 * vertical gaps by itself, with it off blocks stay where they were put (they never overlap). react-grid-layout 2.3.0: `gridConfig`
 * (cols 24, rowHeight 14, margin 0), `resizeConfig.handles` (all eight), `compactor` (`verticalCompactor` or `freeCompactor`).
 */
export function MonitorGrid({
  instrumentIds,
  renderPanel,
  emptyNote,
  visible,
  initialChoice,
  onChoice,
  initialDraft,
  onDraft,
}: {
  instrumentIds: string[];
  /** a panel of the layout: a chart card or an info panel (by `panel.kind`) */
  renderPanel: (panel: AnyPanel, controls: PanelControls) => ReactNode;
  emptyNote: ReactNode;
  /** Patch 4.4: the Monitor's coin filter (plus pinned coins): charts of other instruments are hidden while not editing; saved layouts are never changed by it */
  visible?: (instrumentId: string) => boolean;
  /** Patch D75: the layout the owner chose before a visit to a strategy tab (this grid is not mounted there), and where the page is told about a choice */
  initialChoice?: string | null;
  onChoice?: (id: string | null | undefined) => void;
  /** Patch D75: the unsaved edits (and Edit layout) of this grid when a strategy tab was opened, handed back here, and told about every change */
  initialDraft?: { working: LayoutSpec | null; editing: boolean };
  onDraft?: (draft: { working: LayoutSpec | null; editing: boolean }) => void;
}) {
  const [saved, setSaved] = useState<SavedLayout[] | null>(null);
  const [loadProblem, setLoadProblem] = useState<string | null>(null);
  // the layout the user chose; undefined until they choose or edit, so the "open on load" layout can apply
  const [choice, setChoiceState] = useState<string | null | undefined>(initialChoice);
  const setChoice = (value: string | null | undefined) => {
    onChoice?.(value);
    setChoiceState(value);
  };
  const [working, setWorking] = useState<LayoutSpec | null>(initialDraft?.working ?? null);
  const [editing, setEditing] = useState(initialDraft?.editing ?? false);
  useEffect(() => {
    onDraft?.({ working, editing });
  }, [working, editing, onDraft]);
  const [naming, setNaming] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<Problem | null>(null);
  const [addKind, setAddKind] = useState<PanelKind>("chart");
  const [addCoin, setAddCoin] = useState<string>("");
  const { width, containerRef, mounted } = useContainerWidth();
  // Patch D43: panels added after a layout was saved are drawn under its grid until placed or hidden (per layout, this browser)
  const [hiddenLate, setHiddenLate] = useState<HiddenLate>(() => loadHidden(safeStorage()));

  // load the saved layouts once; the one marked "open on load" is shown unless the user already acted
  useEffect(() => {
    const ctl = new AbortController();
    listLayouts(ctl.signal)
      .then((list) => setSaved(list))
      .catch((err: unknown) => {
        if (ctl.signal.aborted) return;
        setSaved([]);
        setLoadProblem(describeError(err).message);
      });
    return () => ctl.abort();
  }, []);

  const idsKey = instrumentIds.join("|");
  const ids = useMemo(() => (idsKey ? idsKey.split("|") : []), [idsKey]);
  const startup = saved?.find((l) => l.is_default) ?? null;
  // an unreadable "open on load" layout must not hide the page: fall back to the default cards (with a note)
  const startupBroken = choice === undefined && startup?.invalid === true;
  const activeId = choice !== undefined ? choice : startup && !startup.invalid ? startup.id : null;
  const active = saved?.find((l) => l.id === activeId) ?? null;
  // what a layout is when it is drawn: a 4.1 layout (charts only) gets the info panels below its charts, a Patch 5.4 layout is as saved;
  // without a layout, editing starts from today's page (the charts that fit, then every info panel)
  // Patch D74: the default view shows EVERY instrument (as the page always did) and, with no layout and no edit, is never saved; editing starts from the arrangement a layout can hold
  const defaultView = active === null && !editing && working === null;
  const opened = useMemo(
    () => (active ? (active.invalid ? { spec: active.spec, left: [] } : openSpec(active.spec)) : defaultView ? { spec: defaultViewSpec(ids), left: [] } : fullDefaultLayout(ids)),
    [active, ids, defaultView],
  );
  const base: LayoutSpec = opened.spec;
  const shown = working ?? base;
  const dirty = working !== null && !sameSpec(working, base);
  const layoutKey = activeId ?? "default";
  const isShown = (p: AnyPanel) => editing || !visible || !isChart(p) || visible(p.instrument_id);
  // an edit that moves blocks (add, remove, switching compaction) takes the positions the grid then reports (see `fromGrid`)
  const [syncNext, setSyncNext] = useState(false);
  useEffect(() => {
    if (!syncNext) return;
    const t = window.setTimeout(() => setSyncNext(false), 400); // the grid answers within a frame or two; later changes are not ours
    return () => window.clearTimeout(t);
  }, [syncNext]);

  const edit = (fn: (s: LayoutSpec) => LayoutSpec, moves = false) => {
    const next = fn(shown);
    if (next === shown) return;
    setChoice(activeId);
    setWorking(next);
    if (moves) setSyncNext(true);
  };

  const choose = (id: string | null) => {
    if (dirty && !window.confirm("Discard the unsaved changes to this layout?")) return;
    setChoice(id);
    setWorking(null);
    setNaming(null);
    setProblem(null);
  };

  const run = async (job: () => Promise<void>) => {
    setBusy(true);
    setProblem(null);
    try {
      await job();
    } catch (err) {
      const d = describeError(err);
      setProblem({ message: d.message, lines: d.lines });
    } finally {
      setBusy(false);
    }
  };

  // the last layout the grid showed while editing (ids without the layout prefix): a save sends what is SHOWN, so the positions the
  // grid computed (overlaps closed, gaps closed) are stored even when nothing was dragged. Not read while rendering.
  const lastGrid = useRef<GridItem[] | null>(null);
  const foldedNow = useRef<ReadonlySet<string>>(new Set());
  // a Save pressed while the window is narrow stores the last WIDE arrangement the grid showed (`lastGrid` is only recorded while wide)
  const gridPositions = () => (editing ? lastGrid.current : null);

  // (collapsedIds is declared further down: this runs only from the Save buttons)
  const withGridOf = (spec: LayoutSpec): LayoutSpec => {
    const last = gridPositions();
    return last ? applyPositions(spec, last, foldedNow.current) : spec;
  };
  const saveActive = () =>
    run(async () => {
      if (!active || !working) return;
      const updated = await updateLayout(active.id, { spec: withGridOf(working) });
      setSaved((l) => withSaved(l ?? [], updated));
      setWorking(null);
    });

  const saveAs = () =>
    run(async () => {
      const name = naming ?? "";
      const bad = nameProblem(name);
      if (bad) throw new Error(bad);
      const toSave = withGridOf(shown);
      const created = await createLayout(name, toSave);
      markLateAbsent(created.id, toSave);
      setSaved((l) => withSaved(l ?? [], created));
      setChoice(created.id);
      setWorking(null);
      setNaming(null);
    });

  const remove = () =>
    run(async () => {
      if (!active) return;
      if (!window.confirm(`Delete the layout "${active.name}"?`)) return;
      try {
        await deleteLayout(active.id);
      } catch (err) {
        if (describeError(err).code !== "not_found") throw err; // already gone elsewhere: same result
      }
      const gone = active.id;
      setSaved((l) => (l ?? []).filter((x) => x.id !== gone));
      setChoice(null);
      setWorking(null);
    });

  const setStartup = (on: boolean) =>
    run(async () => {
      if (!active) return;
      const updated = await updateLayout(active.id, { is_default: on });
      setSaved((l) => withSaved(l ?? [], updated));
    });

  const resetToDefault = () => {
    if (!window.confirm("Reset this layout to the default arrangement (a chart per instrument, then every other panel)? Your changes stay unsaved until you save.")) return;
    setChoice(activeId);
    setWorking(fullDefaultLayout(ids).spec);
    setNaming(null);
    setProblem(null);
  };

  // ---- the "Add panel" picker: a panel type and, for a chart, the coin ----
  const choices = useMemo(() => coinChoices(shown, ids), [shown, ids]);
  const coin = choices.some((c) => c.id === addCoin) ? addCoin : (firstUnusedCoin(shown, choices.map((c) => c.id)) ?? "");
  const onLayout = infoKindsIn(shown);
  const kind: PanelKind = addKind;
  const canAddNow = canAdd(shown, kind) && (kind !== "chart" || coin !== "");
  const hideLateFor = (layoutId: string, k: string, on: boolean) => {
    setHiddenLate((h) => {
      const next = setHidden(h, layoutId, k, on);
      if (next !== h) saveHidden(safeStorage(), next);
      return next;
    });
  };
  const hideLate = (k: string, on: boolean) => {
    if (activeId) hideLateFor(activeId, k, on);
  };
  // a layout written by this page lacks a late panel on purpose: it is not "new" for that layout any more
  const markLateAbsent = (layoutId: string, spec: LayoutSpec) => {
    // only for a panel that was NOT shown under the grid of the layout this is saved from (a copy of a layout whose
    // block is still shown keeps showing it); a plain Save never marks anything
    for (const k of LATE_INFO_KINDS) if (!infoKindsIn(spec).has(k) && !lateUnplaced.includes(k)) hideLateFor(layoutId, k, true);
  };
  const addSelected = () => {
    if (kind !== "chart") hideLate(kind, false); // placed in the grid: it is not "hidden" any more
    edit((s) => (kind === "chart" ? addPanel(s, coin) : addInfoPanel(s, kind)), true);
  };
  // removing a late panel from the grid hides it for this layout (it must not come back under the grid)
  const removeFromGrid = (p: AnyPanel) => {
    if (!isChart(p) && LATE_INFO_KINDS.includes(p.kind)) hideLate(p.kind, true);
    edit((s) => removePanel(s, p.id), true);
  };

  // grid children and items are keyed by layout + panel id: switching layouts never reuses a card's state
  const keyPrefix = `${layoutKey}:`;
  const hiddenKey = shown.panels.filter((p) => !isShown(p)).map((p) => p.id).join("|");
  const hiddenIds = useMemo(() => new Set(hiddenKey ? hiddenKey.split("|") : []), [hiddenKey]);
  const shownPanels = shown.panels.filter((p) => !hiddenIds.has(p.id));
  const collapsedNames = useCollapsedSet(shown.panels.map((p) => collapseNameOf(layoutKey, p)));
  const collapsedIds = useMemo(() => new Set(shown.panels.filter((p) => collapsedNames.has(collapseNameOf(layoutKey, p))).map((p) => p.id)), [shown, collapsedNames, layoutKey]);
  useEffect(() => {
    foldedNow.current = collapsedIds;
  }, [collapsedIds]);
  // how many rows the content of each panel needs (a panel that follows its content, or is folded), measured in the cells below
  const [measuredAll, setMeasuredAll] = useState<ReadonlyMap<string, number>>(new Map());
  const pending = useRef(new Map<string, number>());
  const frame = useRef<number | null>(null);
  const onRows = useCallback((key: string, rows: number) => {
    pending.current.set(key, rows);
    if (frame.current !== null) return;
    frame.current = window.requestAnimationFrame(() => {
      frame.current = null;
      const batch = pending.current;
      pending.current = new Map();
      setMeasuredAll((old) => {
        let next: Map<string, number> | null = null;
        for (const [k, v] of batch) {
          if (old.get(k) === v) continue;
          next ??= new Map(old);
          next.set(k, v);
        }
        return next ?? old;
      });
    });
  }, []);
  useEffect(() => () => {
    if (frame.current !== null) window.cancelAnimationFrame(frame.current);
  }, []);
  const measured = useMemo(() => {
    const m = new Map<string, number>();
    for (const [k, v] of measuredAll) if (k.startsWith(keyPrefix)) m.set(k.slice(keyPrefix.length), v);
    if (defaultView) {
      // the default view: the cards of a row are equally tall (as before), as high as the tallest of them needs
      const rowMax = new Map<number, number>();
      for (const p of shown.panels) if (isChart(p) && !collapsedIds.has(p.id) && m.has(p.id)) rowMax.set(p.y, Math.max(rowMax.get(p.y) ?? 0, m.get(p.id) as number));
      for (const p of shown.panels) if (isChart(p) && !collapsedIds.has(p.id) && m.has(p.id)) m.set(p.id, rowMax.get(p.y) as number);
    }
    return m;
  }, [measuredAll, keyPrefix, defaultView, shown, collapsedIds]);
  const compact = shown.compact !== false;
  const narrow = mounted && width > 0 && width < NARROW_PX;
  // A grid that comes back in edit mode (a draft kept while a strategy tab was shown) starts with the library's own first width, not the
  // real one: what it reports then must never become the layout a Save stores. `widthKnown` is true once `width` is the real width.
  const [widthKnown, setWidthKnown] = useState(!initialDraft?.editing);
  useEffect(() => {
    if (widthKnown) return;
    const el = containerRef.current;
    if (el && el.offsetWidth > 0 && Math.abs(el.offsetWidth - width) <= 2) setWidthKnown(true);
  }, [widthKnown, width, containerRef]);
  const naturalCharts = defaultView === true;
  const wholeDeployments = useNarrowWindow();
  const items = useMemo(() => {
    const list = toGridItems({ ...shown, panels: shownPanels }, { editing, folded: collapsedIds, measured, naturalCharts, wholeDeployments }).map((it) => ({ ...it, i: keyPrefix + it.i }));
    return narrow ? stackedItems(list) : list;
  }, [shown, shownPanels, keyPrefix, editing, collapsedIds, measured, narrow, naturalCharts, wholeDeployments]);
  const hiddenCount = shown.panels.filter((p) => !isShown(p)).length;
  const controlsFor = (p: AnyPanel, fill: boolean): PanelControls => ({
    editing,
    fill,
    defaultView,
    instrumentOptions: isChart(p) ? [...new Set([...ids, p.instrument_id])].sort() : ids,
    onConfigure: (patch) => edit((s) => configurePanel(s, p.id, patch)),
    onRemove: () => removeFromGrid(p),
    collapsed: collapsedNames.has(collapseNameOf(layoutKey, p)),
    onToggleCollapse: () => toggleCollapsed(collapseNameOf(layoutKey, p)),
    collapseName: collapseNameOf(layoutKey, p),
  });
  // every block the grid reports, not only the one that was dragged (blocks it pushed or closed up are taken too)
  const fromGrid = (layout: Layout) => {
    if (!editing || narrow) return;
    edit((s) => applyPositions(s, layout.map((it) => ({ i: it.i.startsWith(keyPrefix) ? it.i.slice(keyPrefix.length) : it.i, x: it.x, y: it.y, w: it.w, h: it.h })), collapsedIds));
  };
  // the grid also reports a change nobody dragged (a block added or removed, gaps closed): taken only right after an edit that moves blocks
  const fromGridChange = (layout: Layout) => {
    if (editing && !narrow && widthKnown) lastGrid.current = layout.map((it) => ({ i: it.i.startsWith(keyPrefix) ? it.i.slice(keyPrefix.length) : it.i, x: it.x, y: it.y, w: it.w, h: it.h }));
    if (!syncNext) return;
    setSyncNext(false);
    fromGrid(layout);
  };
  const atLimit = (saved?.length ?? 0) >= MAX_LAYOUTS;
  const room = MAX_PANELS - INFO_KINDS.length;
  const notes: string[] = [];
  if (active?.dropped) notes.push(`${active.dropped} panel${active.dropped === 1 ? "" : "s"} of a kind this page does not know ${active.dropped === 1 ? "was" : "were"} left out of this layout.`);
  // a 4.1 layout with so many charts that some info panels do not fit: they are drawn under the grid, as the page always had them
  const lateUnplaced = active && !active.invalid ? missingLateKinds(shown, new Set(hiddenLate[active.id] ?? [])) : [];
  const stray = [...new Set([...opened.left, ...lateUnplaced])].filter((k) => !infoKindsIn(shown).has(k));
  if (active && opened.left.length > 0) notes.push(`These panels do not fit in the grid (a layout holds at most ${MAX_PANELS} panels), so they are shown under it: ${opened.left.map((k) => KIND_META[k].label).join(", ")}. Remove a chart and add them with "Add panel" to place them in the grid; a layout saved without them no longer shows them.`);
  if (!active && opened.left.length > 0 && editing) notes.push(`Not on the default arrangement (a layout holds at most ${MAX_PANELS} panels): ${opened.left.map((k) => KIND_META[k].label).join(", ")}.`);

  return (
    <div className="mon-wrap">
      <div className="mon-bar" role="group" aria-label="Layout">
        <label className="dim" htmlFor="mon-layout" style={{ fontSize: 12 }}>Layout</label>
        <select id="mon-layout" className="select" value={active?.id ?? ""} onChange={(e) => choose(e.target.value || null)} disabled={busy}>
          <option value="">Default (one card per instrument)</option>
          {(saved ?? []).map((l) => (
            <option key={l.id} value={l.id}>{l.name}{l.invalid ? " (unreadable)" : ""}{l.is_default ? " (opens on load)" : ""}</option>
          ))}
        </select>
        <button className={`btn sm ${editing ? "primary" : ""}`} aria-pressed={editing} onClick={() => { lastGrid.current = null; setEditing((v) => !v); }}>
          {editing ? "Done editing" : "Edit layout"}
        </button>
        {dirty && <span className="badge warn" data-testid="layout-dirty">Unsaved changes</span>}
        {editing && (
          <>
            {active && <button className="btn sm primary" onClick={() => void saveActive()} disabled={!dirty || busy}>Save</button>}
            <button className="btn sm" onClick={() => setNaming(naming === null ? (active ? `${active.name} copy`.slice(0, 64) : "") : null)} disabled={busy || atLimit}>Save as…</button>
            {dirty && <button className="btn sm ghost" onClick={() => { setWorking(null); setProblem(null); }} disabled={busy}>Discard changes</button>}
            <button className="btn sm ghost" data-testid="reset-default" onClick={resetToDefault} disabled={busy}>Reset to default</button>
            <label className="check" style={{ fontSize: 12 }} title="On: a block dropped lower than the free space allows moves up, so there is never an empty band between blocks. Off: a block stays where you drop it.">
              <input type="checkbox" data-testid="compact-toggle" checked={compact} onChange={(e) => edit((s) => setCompact(s, e.target.checked), true)} disabled={busy} />
              Close vertical gaps automatically
            </label>
            {active && (
              <>
                <label className="check" style={{ fontSize: 12 }}>
                  <input type="checkbox" checked={active.is_default} onChange={(e) => void setStartup(e.target.checked)} disabled={busy} />
                  Open on load
                </label>
                <button className="btn sm danger" onClick={() => void remove()} disabled={busy}>Delete layout</button>
              </>
            )}
          </>
        )}
      </div>
      {editing && (
        <div className="mon-bar" role="group" aria-label="Add a panel" data-testid="add-panel-bar">
          <span className="mon-add">
            <select className="select" aria-label="Panel type" data-testid="add-kind" value={kind} onChange={(e) => setAddKind(e.target.value as PanelKind)}>
              <option value="chart">Chart</option>
              {PICKER_KINDS.map((k) => (
                <option key={k} value={k} disabled={onLayout.has(k)}>{KIND_META[k].label}{onLayout.has(k) ? " (on layout)" : ""}</option>
              ))}
            </select>
            {kind === "chart" && (
              <select className="select" aria-label="Coin to add" data-testid="add-coin" value={coin} onChange={(e) => setAddCoin(e.target.value)} disabled={choices.length === 0}>
                {choices.length === 0 && <option value="">No instruments yet</option>}
                {choices.map((c) => <option key={c.id} value={c.id}>{c.id}{c.onLayout ? " (on layout)" : ""}</option>)}
              </select>
            )}
            <button className="btn sm" data-testid="add-panel" onClick={addSelected} disabled={!canAddNow}>Add panel</button>
          </span>
        </div>
      )}
      {editing && naming !== null && (
        <form className="mon-bar" onSubmit={(e) => { e.preventDefault(); void saveAs(); }}>
          <input className="input" aria-label="Layout name" placeholder="Layout name" value={naming} maxLength={80} autoFocus onChange={(e) => setNaming(e.target.value)} />
          <button className="btn sm primary" type="submit" disabled={busy}>Save layout</button>
          <button className="btn sm ghost" type="button" onClick={() => { setNaming(null); setProblem(null); }}>Cancel</button>
        </form>
      )}
      {problem && (
        <div style={{ marginBottom: 10 }}>
          <Alert kind="bad">
            Layout not saved: {problem.message}
            {problem.lines.length > 0 && <ul style={{ margin: "4px 0 0 18px" }}>{problem.lines.map((l, i) => <li key={i}>{l}</li>)}</ul>}
            {" "}Your changes are still here.
          </Alert>
        </div>
      )}
      {startupBroken && startup && <div className="dim" style={{ fontSize: 12, marginBottom: 8 }}>The layout &ldquo;{startup.name}&rdquo; that opens on load is unreadable, so the default cards are shown. Choose it to delete or replace it.</div>}
      {editing && active === null && working === null && instrumentIds.length > room && <div className="dim" style={{ fontSize: 12, marginBottom: 8 }}>The Monitor reports {instrumentIds.length} instruments; editing starts from the first {room} (a layout holds at most {MAX_PANELS} panels, the other panels count too).</div>}
      {notes.map((n) => <div key={n} className="dim" style={{ fontSize: 12, marginBottom: 8 }} data-testid="layout-note">{n}</div>)}
      {lateUnplaced.map((k) => (
        <div key={k} className="dim row wrap" style={{ fontSize: 12, marginBottom: 8, gap: 8 }} data-testid="layout-new-panel" data-kind={k}>
          <span>{KIND_META[k].label} is a new panel that this saved layout does not have yet, so it is shown under the grid. Edit layout, Add panel puts it in the grid (save the layout to keep it there).</span>
          <button className="btn sm ghost" data-testid="hide-new-panel" onClick={() => hideLate(k, true)}>Hide it</button>
        </div>
      ))}
      {loadProblem && <div className="dim" style={{ fontSize: 12, marginBottom: 8 }}>Saved layouts are unavailable ({loadProblem}). The default layout is shown.</div>}
      {editing && narrow && <div className="dim" style={{ fontSize: 12, marginBottom: 8 }}>The window is narrow, so the blocks are stacked in one column. Widen it to move and resize them.</div>}
      {shown.panels.length === 0 && (
        <div className="panel"><div className="empty">{active?.invalid ? "This layout is unreadable. Delete it (Edit layout, then Delete layout), or add panels and save to replace it." : active || working ? "This layout has no panels. Choose Edit layout, then Add panel." : emptyNote}</div></div>
      )}
      {defaultView && instrumentIds.length === 0 && (
        <div className="panel"><div className="empty">{emptyNote}</div></div>
      )}
      {hiddenCount > 0 && (
        <div className="dim" style={{ fontSize: 12, marginBottom: 8 }} data-testid="monitor-hidden-note">
          {hiddenCount} chart{hiddenCount === 1 ? "" : "s"} hidden by the coin filter. Use Pin on a chart to keep it visible.
        </div>
      )}
      <div ref={containerRef} className="mon-grid" data-testid="monitor-grid" data-editing={editing ? "on" : "off"} data-narrow={narrow ? "on" : "off"} data-compact={compact ? "on" : "off"}>
        {mounted && shownPanels.length > 0 && (
          <ReactGridLayout
            key={widthKnown ? "measured" : "first"}
            width={width}
            layout={items}
            gridConfig={{ cols: narrow ? 1 : GRID_COLS, rowHeight: ROW_HEIGHT, margin: [0, 0], containerPadding: [0, 0] }}
            dragConfig={{ enabled: editing && !narrow, handle: ".panel-drag", cancel: ".no-drag" }}
            resizeConfig={{ enabled: editing && !narrow, handles: ["s", "w", "e", "n", "sw", "nw", "se", "ne"] }}
            compactor={compact ? verticalCompactor : freeCompactor}
            onDragStop={fromGrid}
            onResizeStop={fromGrid}
            onLayoutChange={fromGridChange}
          >
            {shownPanels.map((p) => {
              const folded = collapsedIds.has(p.id);
              return (
                <div key={keyPrefix + p.id} className={`mon-item${!editing && !folded && panelFit(p) && measured.get(p.id) === 0 ? " is-empty" : ""}`} data-panel-id={p.id} data-kind={kindOf(p)}>
                  <div className={`mon-cell ${ownsCell(p) ? "is-chart" : ""} ${editing ? "editing" : ""}`} data-testid="panel-box">
                    {editing && !isChart(p) && !ownsCell(p) && (
                      <div className="mon-cell-bar panel-drag" data-testid="panel-bar" data-kind={p.kind}>
                        <span className="grip" aria-hidden="true">⠿</span>
                        <b>{KIND_META[p.kind].label}</b>
                        <div className="sp" />
                        <label className="check no-drag" style={{ fontSize: 12 }} title="On: the block is only as high as its content needs (at most the height you set). Off: it keeps the height you set.">
                          <input type="checkbox" data-testid="panel-fit" aria-label={`Fit ${KIND_META[p.kind].label} to content`} checked={panelFit(p)} onChange={(e) => edit((s) => setFit(s, p.id, e.target.checked))} />
                          Fit to content
                        </label>
                        <button className="btn sm danger no-drag" aria-label={`Remove ${KIND_META[p.kind].label}`} data-testid="panel-remove" onClick={() => removeFromGrid(p)}>Remove</button>
                      </div>
                    )}
                    <Measure measureKey={keyPrefix + p.id} active={folded || panelFit(p) || (defaultView && isChart(p)) || (wholeDeployments && kindOf(p) === "deployments")} natural={defaultView && isChart(p) && !folded} fill={ownsCell(p) && !folded} onRows={onRows}>
                      {renderPanel(p, controlsFor(p, !defaultView))}
                    </Measure>
                  </div>
                </div>
              );
            })}
          </ReactGridLayout>
        )}
      </div>
      {stray.length > 0 && (
        <div className="col gap-12" data-testid="monitor-left">
          {stray.map((k) => {
            const p: AnyPanel = { id: k, kind: k, x: 0, y: 0, w: GRID_COLS, h: KIND_META[k].h };
            return <Fragment key={k}>{renderPanel(p, controlsFor(p, false))}</Fragment>;
          })}
        </div>
      )}
    </div>
  );
}

/**
 * The content of one cell. While it is `active` (the panel follows its content or is folded) its natural height is observed and
 * reported in whole grid rows; the wrapper is as high as its content, so the number never depends on the height of the cell
 * (no feedback). A chart that is not folded fills its cell (`fill`) and is not measured.
 */
export function Measure({ measureKey, active, natural, fill, onRows, children }: { measureKey: string; active: boolean; natural: boolean; fill: boolean; onRows: (key: string, rows: number) => void; children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el || !active || typeof ResizeObserver === "undefined") return;
    // natural: the chart card of the default view fills its cell (so the cards of a row are equally tall) and its content is as high
    // as the parts it holds (padding, border and the heights and margins of its direct children): never a number that depends on the cell
    const card = natural ? el.querySelector<HTMLElement>(":scope > .inst-card") : null;
    const naturalPx = (c: HTMLElement) => {
      const cs = window.getComputedStyle(c);
      let h = parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom) + parseFloat(cs.borderTopWidth) + parseFloat(cs.borderBottomWidth);
      const kids = Array.from(c.children) as HTMLElement[];
      for (const k of kids) {
        const ks = window.getComputedStyle(k);
        h += k.getBoundingClientRect().height + parseFloat(ks.marginTop) + parseFloat(ks.marginBottom);
      }
      const gap = parseFloat(cs.rowGap);
      return h + (Number.isFinite(gap) && kids.length > 1 ? gap * (kids.length - 1) : 0);
    };
    const read = () => {
      const px = Math.ceil(card ? naturalPx(card) : el.getBoundingClientRect().height);
      onRows(measureKey, px === 0 ? 0 : rowsForPx(px)); // 0: the panel draws nothing
    };
    const observer = new ResizeObserver(read);
    observer.observe(el);
    if (card) {
      observer.observe(card);
      for (const k of Array.from(card.children)) observer.observe(k);
    }
    read();
    return () => observer.disconnect();
  }, [measureKey, active, natural, onRows]);
  return (
    <div ref={ref} className={`mon-measure${fill ? " fill" : ""}`}>
      {children}
    </div>
  );
}

/** Re-exported so the page can type a chart panel. */
export type { PanelSpec };
