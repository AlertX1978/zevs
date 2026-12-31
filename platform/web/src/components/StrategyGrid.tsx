"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import ReactGridLayout, { useContainerWidth, verticalCompactor, type Layout } from "react-grid-layout";
import "react-grid-layout/css/styles.css";
import { describeError } from "@/lib/api";
import { toggleCollapsed, useCollapsedSet } from "@/lib/collapse-hooks";
import { INDICATORS_KIND, KIND_META, NARROW_PX, GRID_COLS, ROW_HEIGHT, isChart, kindOf, ownsCell, panelFit, stackedItems, toGridItems, type AnyPanel, type GridItem, type PanelConfig } from "@/lib/layout";
import { useNarrowWindow } from "@/lib/hooks";
import {
  TAB_INFO_KINDS,
  canAddTab,
  defaultTabOmitted,
  isTabIndicators,
  openTabSpec,
  sameTab,
  tabAddChart,
  tabAddIndicators,
  tabAddInfo,
  tabApplyPositions,
  tabConfigure,
  tabInfoKindsIn,
  tabRemove,
  tabSetCompact,
  tabSetFit,
  toView,
  type TabInfoKind,
  type TabLayouts,
  type TabSpec,
} from "@/lib/tab-layout";
import { getTabLayouts, removeOwnLayout, removeSharedLayout, saveOwnLayout, saveSharedLayout } from "@/lib/tab-layouts-api";
import { freeCompactor } from "@/lib/grid-compactors";
import { Alert } from "@/components/ui";
import { Measure, type PanelControls } from "@/components/MonitorGrid";

interface Problem {
  message: string;
  lines: string[];
}

/** The name a block's folded state is stored under: an info block is single-instance (its kind, shared with the "All" tab), a chart or an indicator chart is per strategy and block. */
const collapseNameOf = (strategyId: string, p: AnyPanel) => (isChart(p) ? `chart.tab.${strategyId}.${p.id}` : p.kind === INDICATORS_KIND ? `indicators.tab.${strategyId}.${p.id}` : p.kind);

const SOURCE_TEXT = { own: "this strategy's own layout", shared: "the shared layout (every strategy without one of its own)", default: "the default arrangement" } as const;

/**
 * The block grid of one strategy tab (Patch D75): the same 24-column grid as the Monitor's "All" tab (rows of 14 px, `fit`,
 * "Close vertical gaps", fold, resize from every edge), with the layout of THIS strategy. The layout is stored on the server per
 * platform strategy id (so it survives a new version and a redeploy and is the same on the Demo and the Mainnet node), with a shared
 * layout for the strategies that have none. A chart block names a coin SLOT (0 = the deployment's first coin), never a coin.
 *
 * Opening uses, in this order: the strategy's own layout, the shared layout, a generated default. In "Edit layout": "Save for this
 * strategy", "Save for all strategies" (the shared layout, and the layouts of the other strategies are removed so that every strategy
 * really shows it; one confirmation when there are any) and "Use the shared layout" (removes this strategy's own). Nothing here
 * changes the named layouts of the "All" tab. Read-only for trading: blocks only display data.
 */
/** The unsaved part of a layout the page keeps while another tab is shown (a reload still loses it, as on the All tab). */
export interface TabDraft {
  working: TabSpec | null;
  editing: boolean;
}

export function StrategyGrid({
  strategyId,
  coins,
  renderPanel,
  visible,
  initialDraft,
  onDraft,
}: {
  /** the unsaved edits this strategy's tab had when another tab was opened (the grid is not mounted there) */
  initialDraft?: TabDraft;
  /** told about every change of the unsaved edits and of Edit layout, so the page can hand them back */
  onDraft?: (draft: TabDraft) => void;
  /** the PLATFORM strategy id (the layout is stored under it) */
  strategyId: string;
  /** the coins of the deployment, in order: a chart block's slot is a position in this list */
  coins: string[];
  renderPanel: (panel: AnyPanel, controls: PanelControls) => ReactNode;
  /** the tab's coin filter: charts of other coins are hidden while not editing; the stored layout is never changed by it */
  visible: (instrumentId: string) => boolean;
}) {
  const [stored, setStored] = useState<TabLayouts | null>(null);
  const [loadProblem, setLoadProblem] = useState<string | null>(null);
  const [working, setWorking] = useState<TabSpec | null>(initialDraft?.working ?? null);
  const [editing, setEditing] = useState(initialDraft?.editing ?? false);
  useEffect(() => {
    onDraft?.({ working, editing });
  }, [working, editing, onDraft]);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<Problem | null>(null);
  const [addKind, setAddKind] = useState<"chart" | typeof INDICATORS_KIND | TabInfoKind>("chart");
  const [addSlot, setAddSlot] = useState(0);
  const { width, containerRef, mounted } = useContainerWidth();

  const reload = useCallback(
    (signal?: AbortSignal) =>
      getTabLayouts(strategyId, signal).then((s) => {
        setStored(s);
        setLoadProblem(null);
      }),
    [strategyId],
  );
  useEffect(() => {
    const ctl = new AbortController();
    reload(ctl.signal).catch((err: unknown) => {
      if (ctl.signal.aborted) return;
      setStored({ own: null, ownInvalid: false, shared: null, sharedInvalid: false, ownCount: 0 });
      setLoadProblem(describeError(err).message);
    });
    return () => ctl.abort();
  }, [reload]);

  const coinsKey = coins.join("|");
  const coinList = useMemo(() => (coinsKey ? coinsKey.split("|") : []), [coinsKey]);
  const opened = useMemo(() => openTabSpec(stored, coinList.length), [stored, coinList.length]);
  const base = opened.spec;
  const shown = working ?? base;
  const dirty = working !== null && !sameTab(working, base);
  const { view, absent } = useMemo(() => toView(shown, coinList), [shown, coinList]);
  const isShown = (p: AnyPanel) => editing || (isChart(p) ? visible(p.instrument_id) : p.kind !== INDICATORS_KIND || p.coin === undefined || visible(p.coin));
  const [syncNext, setSyncNext] = useState(false);
  useEffect(() => {
    if (!syncNext) return;
    const t = window.setTimeout(() => setSyncNext(false), 400); // the grid answers within a frame or two; later changes are not ours
    return () => window.clearTimeout(t);
  }, [syncNext]);

  const edit = (fn: (s: TabSpec) => TabSpec, moves = false) => {
    const next = fn(shown);
    if (next === shown) return;
    setWorking(next);
    if (moves) setSyncNext(true);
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

  // the last layout the grid showed while editing: a save sends what is SHOWN (overlaps and gaps closed by the grid), even for a
  // block nobody dragged. Also while the window is narrow: the narrow window shows a stack, but the layout is the last wide one.
  const lastGrid = useRef<GridItem[] | null>(null);
  const foldedNow = useRef<ReadonlySet<string>>(new Set());
  const withGridOf = (spec: TabSpec): TabSpec => {
    const last = editing ? lastGrid.current : null;
    return last ? tabApplyPositions(spec, coinList, last, foldedNow.current) : spec;
  };

  const saveOwn = () =>
    run(async () => {
      const result = await saveOwnLayout(strategyId, withGridOf(shown));
      setStored(result);
      setWorking(null);
    });
  const saveAll = () =>
    run(async () => {
      // the number is read again now: another browser tab may have saved layouts of its own since this one opened
      const fresh = await getTabLayouts(strategyId);
      const n = fresh.ownCount;
      if (n > 0) {
        const who = n === 1 ? "1 strategy has a layout of its own" : `${n} strategies have a layout of their own`;
        if (!window.confirm(`${who}. Saving for all strategies removes ${n === 1 ? "it" : "them"}, so every strategy shows this layout. Continue?`)) return;
      }
      await saveSharedLayout(withGridOf(shown), true);
      await reload();
      setWorking(null);
    });
  const dropOwn = () =>
    run(async () => {
      await removeOwnLayout(strategyId);
      await reload();
      setWorking(null);
    });
  const dropShared = () =>
    run(async () => {
      await removeSharedLayout();
      await reload();
    });

  const shownPanels = view.panels.filter(isShown);
  const hiddenCount = view.panels.filter((p) => !isShown(p)).length;
  const keyPrefix = `tab.${strategyId}:`;
  const collapsedNames = useCollapsedSet(view.panels.map((p) => collapseNameOf(strategyId, p)));
  const collapsedIds = useMemo(() => new Set(view.panels.filter((p) => collapsedNames.has(collapseNameOf(strategyId, p))).map((p) => p.id)), [view, collapsedNames, strategyId]);
  useEffect(() => {
    foldedNow.current = collapsedIds;
  }, [collapsedIds]);
  // how many rows the content of each block needs (a block that follows its content, or is folded), measured in the cells below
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
  useEffect(
    () => () => {
      if (frame.current !== null) window.cancelAnimationFrame(frame.current);
    },
    [],
  );
  const measured = useMemo(() => {
    const m = new Map<string, number>();
    for (const [k, v] of measuredAll) if (k.startsWith(keyPrefix)) m.set(k.slice(keyPrefix.length), v);
    return m;
  }, [measuredAll, keyPrefix]);
  const compact = shown.compact !== false;
  const narrow = mounted && width > 0 && width < NARROW_PX;
  // see MonitorGrid: what an unmeasured first render reports is never recorded
  const [widthKnown, setWidthKnown] = useState(!initialDraft?.editing);
  useEffect(() => {
    if (widthKnown) return;
    const el = containerRef.current;
    if (el && el.offsetWidth > 0 && Math.abs(el.offsetWidth - width) <= 2) setWidthKnown(true);
  }, [widthKnown, width, containerRef]);
  const wholeDeployments = useNarrowWindow();
  const items = useMemo(() => {
    const list = toGridItems({ ...view, panels: shownPanels }, { editing, folded: collapsedIds, measured, wholeDeployments }).map((it) => ({ ...it, i: keyPrefix + it.i }));
    return narrow ? stackedItems(list) : list;
  }, [view, shownPanels, keyPrefix, editing, collapsedIds, measured, narrow, wholeDeployments]);

  const controlsFor = (p: AnyPanel): PanelControls => ({
    editing,
    fill: true,
    defaultView: false,
    instrumentOptions: coinList,
    onConfigure: (patch: Partial<PanelConfig>) => {
      // a chart's coin is a slot: choosing a coin of the deployment picks its position
      const slot = patch.instrument_id === undefined ? -1 : coinList.indexOf(patch.instrument_id);
      edit((s) => tabConfigure(s, p.id, { ...(slot >= 0 ? { slot } : {}), interval: patch.interval, chart: patch.chart, volume: patch.volume }));
    },
    onRemove: () => edit((s) => tabRemove(s, p.id), true),
    collapsed: collapsedNames.has(collapseNameOf(strategyId, p)),
    onToggleCollapse: () => toggleCollapsed(collapseNameOf(strategyId, p)),
    collapseName: collapseNameOf(strategyId, p),
  });
  const keyed = (layout: Layout): GridItem[] => layout.map((it) => ({ i: it.i.startsWith(keyPrefix) ? it.i.slice(keyPrefix.length) : it.i, x: it.x, y: it.y, w: it.w, h: it.h }));
  // every block the grid reports, not only the one that was dragged (blocks it pushed or closed up are taken too)
  const fromGrid = (layout: Layout) => {
    if (!editing || narrow) return;
    edit((s) => tabApplyPositions(s, coinList, keyed(layout), collapsedIds));
  };
  const fromGridChange = (layout: Layout) => {
    if (editing && !narrow && widthKnown) lastGrid.current = keyed(layout);
    if (!syncNext) return;
    setSyncNext(false);
    fromGrid(layout);
  };

  // the grid's own div is always there (the width is measured from it); until the server has answered nothing is drawn in it
  const loading = stored === null;
  const st: TabLayouts = stored ?? { own: null, ownInvalid: false, shared: null, sharedInvalid: false, ownCount: 0 };
  const slotTaken = addKind === INDICATORS_KIND && shown.panels.some((q) => isTabIndicators(q) && q.slot === (addSlot < coinList.length ? addSlot : 0));
  const canAddNow = canAddTab(shown, addKind) && ((addKind !== "chart" && addKind !== INDICATORS_KIND) || coinList.length > 0) && !slotTaken;
  const slot = addSlot < coinList.length ? addSlot : 0;
  const onLayout = tabInfoKindsIn(shown);
  const notes: string[] = [];
  if (st.ownInvalid) notes.push("The stored layout of this strategy is unreadable, so another layout is shown. Saving for this strategy replaces it.");
  if (st.sharedInvalid && !st.own) notes.push("The shared layout is unreadable, so the default arrangement is shown. Saving for all strategies replaces it.");
  const omitted = opened.source === "default" ? defaultTabOmitted(coinList.length) : 0;
  if (editing && omitted > 0) notes.push(`A layout holds at most 24 blocks, so the generated default has an Indicators block for the first ${Math.min(coinList.length, 12) - omitted} of ${Math.min(coinList.length, 12)} coins only. Add the others with Add block.`);
  const absentWord = absent.every((id) => shown.panels.find((q) => q.id === id)?.kind === "chart") ? "chart block" : "block";
  if (editing && absent.length > 0) notes.push(`${absent.length} ${absentWord}${absent.length === 1 ? "" : "s"} of this layout ${absent.length === 1 ? "has" : "have"} no coin on this strategy (it has ${coinList.length} coin${coinList.length === 1 ? "" : "s"}), so ${absent.length === 1 ? "it is" : "they are"} not drawn. They stay in the layout.`);

  return (
    <div className="mon-wrap" data-testid="strategy-grid-wrap" data-layout-source={loading ? "loading" : opened.source}>
      {loading && <div className="dim" style={{ fontSize: 12, marginBottom: 8 }} data-testid="strategy-grid-loading">Loading the layout of this strategy…</div>}
      <div className="mon-bar" role="group" aria-label="Layout of this strategy">
        <span className="dim" style={{ fontSize: 12 }} data-testid="strategy-layout-source">Layout: {SOURCE_TEXT[opened.source]}</span>
        <button className={`btn sm ${editing ? "primary" : ""}`} aria-pressed={editing} data-testid="strategy-edit-layout" onClick={() => { lastGrid.current = null; setEditing((v) => !v); }}>
          {editing ? "Done editing" : "Edit layout"}
        </button>
        {dirty && <span className="badge warn" data-testid="layout-dirty">Unsaved changes</span>}
        {editing && (
          <>
            <button className="btn sm primary" data-testid="save-own" onClick={() => void saveOwn()} disabled={busy || (!dirty && opened.source === "own")}>Save for this strategy</button>
            <button className="btn sm" data-testid="save-all" onClick={() => void saveAll()} disabled={busy} title="Stores this layout for every strategy. The layouts the other strategies have of their own are removed, so every strategy shows this one.">Save for all strategies</button>
            {st.own && <button className="btn sm" data-testid="use-shared" onClick={() => void dropOwn()} disabled={busy} title="Remove this strategy's own layout. It then shows the shared layout, or the default arrangement when there is none.">Use the shared layout</button>}
            {st.shared && <button className="btn sm" data-testid="use-default" onClick={() => void dropShared()} disabled={busy} title="Remove the shared layout. Every strategy without a layout of its own then shows the default arrangement.">Use the default arrangement</button>}
            {dirty && <button className="btn sm ghost" onClick={() => { setWorking(null); setProblem(null); }} disabled={busy}>Discard changes</button>}
            <label className="check" style={{ fontSize: 12 }} title="On: a block dropped lower than the free space allows moves up, so there is never an empty band between blocks. Off: a block stays where you drop it.">
              <input type="checkbox" data-testid="compact-toggle" checked={compact} onChange={(e) => edit((s) => tabSetCompact(s, e.target.checked), true)} disabled={busy} />
              Close vertical gaps automatically
            </label>
          </>
        )}
      </div>
      {editing && (
        <div className="mon-bar" role="group" aria-label="Add a block" data-testid="add-panel-bar">
          <span className="mon-add">
            <select className="select" aria-label="Block type" data-testid="add-kind" value={addKind} onChange={(e) => setAddKind(e.target.value as "chart" | typeof INDICATORS_KIND | TabInfoKind)}>
              <option value="chart">Chart</option>
              {TAB_INFO_KINDS.map((k) => (
                <option key={k} value={k} disabled={onLayout.has(k)}>{KIND_META[k].label}{onLayout.has(k) ? " (on layout)" : ""}</option>
              ))}
              <option value={INDICATORS_KIND}>{KIND_META[INDICATORS_KIND].label}</option>
            </select>
            {(addKind === "chart" || addKind === INDICATORS_KIND) && (
              <select className="select" aria-label="Coin to add" data-testid="add-coin" value={slot} onChange={(e) => setAddSlot(Number(e.target.value))} disabled={coinList.length === 0}>
                {coinList.map((c, i) => <option key={c} value={i}>{c}</option>)}
              </select>
            )}
            {slotTaken && <span className="dim" style={{ fontSize: 12 }} data-testid="add-slot-taken">This coin has an Indicators block already.</span>}
            <button className="btn sm" data-testid="add-panel" onClick={() => edit((s) => (addKind === "chart" ? tabAddChart(s, slot) : addKind === INDICATORS_KIND ? tabAddIndicators(s, slot) : tabAddInfo(s, addKind)), true)} disabled={!canAddNow}>Add block</button>
          </span>
        </div>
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
      {loadProblem && <div className="dim" style={{ fontSize: 12, marginBottom: 8 }}>Saved layouts are unavailable ({loadProblem}). The default arrangement is shown.</div>}
      {notes.map((n) => <div key={n} className="dim" style={{ fontSize: 12, marginBottom: 8 }} data-testid="layout-note">{n}</div>)}
      {editing && narrow && <div className="dim" style={{ fontSize: 12, marginBottom: 8 }}>The window is narrow, so the blocks are stacked in one column. Widen it to move and resize them.</div>}
      {hiddenCount > 0 && (
        <div className="dim" style={{ fontSize: 12, marginBottom: 8 }} data-testid="monitor-hidden-note">
          {hiddenCount} chart{hiddenCount === 1 ? "" : "s"} hidden by the coin filter.
        </div>
      )}
      {view.panels.length === 0 && <div className="panel"><div className="empty">This layout has no blocks. Choose Edit layout, then Add block.</div></div>}
      <div ref={containerRef} className="mon-grid" data-testid="monitor-grid" data-editing={editing ? "on" : "off"} data-narrow={narrow ? "on" : "off"} data-compact={compact ? "on" : "off"} data-strategy-grid="on">
        {mounted && !loading && shownPanels.length > 0 && (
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
                          <input type="checkbox" data-testid="panel-fit" aria-label={`Fit ${KIND_META[p.kind].label} to content`} checked={panelFit(p)} onChange={(e) => edit((s) => tabSetFit(s, p.id, e.target.checked))} />
                          Fit to content
                        </label>
                        <button className="btn sm danger no-drag" aria-label={`Remove ${KIND_META[p.kind].label}`} data-testid="panel-remove" onClick={() => edit((s) => tabRemove(s, p.id), true)}>Remove</button>
                      </div>
                    )}
                    <Measure measureKey={keyPrefix + p.id} active={folded || panelFit(p) || (wholeDeployments && kindOf(p) === "deployments")} natural={false} fill={ownsCell(p) && !folded} onRows={onRows}>
                      {renderPanel(p, controlsFor(p))}
                    </Measure>
                  </div>
                </div>
              );
            })}
          </ReactGridLayout>
        )}
      </div>
    </div>
  );
}
