"use client";

import "@xyflow/react/dist/style.css";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  BackgroundVariant,
  Controls,
  MiniMap,
  ReactFlow,
  ReactFlowProvider,
  addEdge,
  useNodesState,
  useEdgesState,
  useReactFlow,
  type Connection,
  type Edge,
  type OnConnectEnd,
} from "@xyflow/react";
import { api } from "@/lib/api";
import { downloadStrategyFile } from "@/lib/strategy-file";
import { readMigrated, removeBoth } from "@/lib/storage-migrate";
import { useDebounced, usePoll } from "@/lib/hooks";
import { seg, uuidParam, versionParam } from "@/lib/ids";
import { kronosInfoLines, needsNodeText } from "@/lib/forecast";
import { MARKET_BARS_ID, canvasCoins, extraFeedsNeedText, feedInfoLines, isBarsBlock, suggestFeedCoin, limitsOf, typeLimit } from "@/lib/feeds";
import { CATEGORY_SOLID, checkConnection, constantScaleHint, defaultParams, newEdgeId, newNodeId, visibleOutputs } from "@/lib/graph";
import { shortHash } from "@/lib/format";
import type {
  Catalog,
  CompileResult,
  Graph,
  Issue,
  NodeDef,
  NodesResponse,
  ParamValue,
  Strategy,
  StrategyCompileResult,
  Version,
} from "@/lib/types";
import { useToast } from "@/components/Providers";
import { Alert, Badge, PageHead, Spinner, Tabs } from "@/components/ui";
import { ResizablePanel, limitPanel, useElementWidth, useResizablePanel } from "@/components/ResizablePanel";
import { fitPanels, maxInContainer } from "@/lib/resizable";
import { wireLayout } from "@/lib/wire-layout";
import { CodeView } from "@/components/CodeView";
import { StrategyNode, type SNode } from "@/components/builder/StrategyNode";
import { DND_TYPE, Palette } from "@/components/builder/Palette";
import { Inspector } from "@/components/builder/Inspector";
import { VariablesPanel } from "@/components/builder/VariablesPanel";
import { uniqueVariableName, usageOf, variablesOf } from "@/lib/variables";
import { edgeStyleFor, fromGraph, structSig, toGraph } from "@/components/builder/convert";

const nodeTypes = { strategy: StrategyNode };

// rough size of a freshly added node (real size is only known after it is measured)
const NODE_W = 210;
const NODE_H = 130;
const NODE_GAP = 24;

// Snap distance (flow units, zoom-independent) for a drop that misses a handle. Must stay below the 22px
// pitch of port rows: from a handle's own centre the neighbouring handle's centre is out of reach, and
// React Flow picks the CLOSEST handle in range, so a drop can never snap to a farther row. (The hit area
// itself is a 20px circle, see globals.css.)
const CONNECTION_RADIUS = 16;

/** Nearest position to `want` (spiralling outwards) where a new node overlaps no existing one. */
function freeSpot(nodes: SNode[], want: { x: number; y: number }): { x: number; y: number } {
  const boxes = nodes.map((n) => ({
    x: n.position.x,
    y: n.position.y,
    w: n.measured?.width ?? n.width ?? NODE_W,
    h: n.measured?.height ?? n.height ?? NODE_H,
  }));
  const free = (x: number, y: number) =>
    boxes.every((b) => x + NODE_W + NODE_GAP <= b.x || b.x + b.w + NODE_GAP <= x || y + NODE_H + NODE_GAP <= b.y || b.y + b.h + NODE_GAP <= y);
  const step = 40;
  for (let r = 0; r <= 60; r++) {
    for (let dx = -r; dx <= r; dx++) {
      for (let dy = -r; dy <= r; dy++) {
        if (Math.max(Math.abs(dx), Math.abs(dy)) !== r) continue;
        const x = want.x + dx * step;
        const y = want.y + dy * step;
        if (free(x, y)) return { x, y };
      }
    }
  }
  return want;
}

type Tab = "node" | "issues" | "code" | "variables";

interface EditorProps {
  strategyId: string;
  strategyName: string;
  version: Version;
  catalog: NodesResponse;
  instruments: string[];
  /** unsaved edits of a previous visit (reload, expired session), based on this very version */
  draft: Graph | null;
}

const draftKey = (id: string) => `zevs.draft.${id}`;
/** the key before patch D67b: a draft saved under it is moved on the first read (storage-migrate.ts) */
const oldDraftKey = (id: string) => `nautilus.draft.${id}`;

function readDraft(id: string, baseVersion: number): Graph | null {
  try {
    const raw = readMigrated(sessionStorage, draftKey(id), oldDraftKey(id));
    if (!raw) return null;
    const d = JSON.parse(raw) as { graph?: Graph; baseVersion?: number };
    return d.graph && d.baseVersion === baseVersion && Array.isArray(d.graph.nodes) ? d.graph : null;
  } catch {
    return null;
  }
}

/** the canvas never gets narrower than this because of the side panels (px) */
const CANVAS_MIN = 320;

function Editor({ strategyId, strategyName, version, catalog, instruments, draft }: EditorProps) {
  const toast = useToast();
  const flow = useReactFlow();
  const wrapRef = useRef<HTMLDivElement>(null);
  // side panels (Patch D12): the palette and the inspector are resizable. They are fitted against the real
  // width of the builder grid (which already excludes the navigation rail) so the canvas keeps >= CANVAS_MIN;
  // the stored widths stay as the user set them, a wider window restores them.
  const [builderW, builderRef] = useElementWidth();
  const palRaw = useResizablePanel("builder.palette", { def: 216, min: 200, maxPx: 420 });
  const inspRaw = useResizablePanel("builder.inspector", { def: 348, min: 200 });
  const [palFit, inspFit] = builderW === null ? [palRaw.wanted, inspRaw.wanted] : fitPanels(builderW, CANVAS_MIN, [palRaw.wanted, inspRaw.wanted], [palRaw.min, inspRaw.min]);
  const palW = limitPanel(palRaw, palFit, builderW === null ? palRaw.max : maxInContainer(builderW, CANVAS_MIN, [inspFit], palRaw.min));
  const inspW = limitPanel(inspRaw, inspFit, builderW === null ? inspRaw.max : maxInContainer(builderW, CANVAS_MIN, [palFit], inspRaw.min));
  const defs = useMemo(() => new Map<string, NodeDef>(catalog.nodes.map((n) => [n.id, n])), [catalog]);

  const [base] = useState(() => fromGraph(version.graph, defs)); // what the server has
  const [init] = useState(() => (draft ? fromGraph(draft, defs) : base)); // what the canvas starts with
  const [restored, setRestored] = useState(draft !== null);
  // a restored draft is not autosaved until the user edits something after the restore
  const [restoredSig] = useState(() => (draft ? JSON.stringify(toGraph(draft.name, init.nodes, init.edges)) : null));
  const [nodes, setNodes, onNodesChange] = useNodesState<SNode>(init.nodes);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>(init.edges);
  const [name, setName] = useState(draft?.name ?? strategyName);
  const [baseVersion, setBaseVersion] = useState(version.version);
  const [issues, setIssues] = useState<Issue[]>([...(version.errors ?? []), ...(version.warnings ?? [])]);
  const [compiled, setCompiled] = useState<CompileResult | null>(
    version.code ? { ok: version.compile_ok, code: version.code, code_sha256: version.code_sha256 ?? undefined, graph_sha256: version.graph_sha256 ?? undefined, info: version.info ?? undefined, errors: version.errors, warnings: version.warnings } : null,
  );
  const [tab, setTab] = useState<Tab>("node");
  const [compiledPersisted, setCompiledPersisted] = useState<boolean | null>(null);
  const [autosave, setAutosave] = useState(true);
  const [busy, setBusy] = useState<"" | "save" | "compile">("");
  const [lastSaved, setLastSaved] = useState<number | null>(null);
  const graph = useMemo(() => toGraph(name, nodes, edges), [name, nodes, edges]);
  const sig = useMemo(() => JSON.stringify(graph), [graph]);
  const [savedSig, setSavedSig] = useState(() => JSON.stringify(toGraph(strategyName, base.nodes, base.edges)));
  const [savedStruct, setSavedStruct] = useState(() => structSig(toGraph(strategyName, base.nodes, base.edges)));
  const [savedName, setSavedName] = useState(strategyName);
  const dirty = sig !== savedSig;
  // logic/name changed (not only the layout): this is what autosave reacts to
  const structNow = useMemo(() => structSig(graph), [graph]);
  const logicDirty = structNow !== savedStruct || name !== savedName;
  const stale = compiled !== null && dirty; // shown code belongs to an older graph

  // ---------------------------------------------------------------- selection
  const selected = nodes.find((n) => n.selected) ?? null;

  const issuesByNode = useMemo(() => {
    const m = new Map<string, Issue[]>();
    for (const i of issues) {
      if (i.node_id) m.set(i.node_id, [...(m.get(i.node_id) ?? []), i]);
    }
    return m;
  }, [issues]);
  const errorEdges = useMemo(() => new Set(issues.filter((i) => i.severity === "error" && i.edge_id).map((i) => i.edge_id as string)), [issues]);

  const displayNodes = useMemo(
    () =>
      nodes.map((n) => {
        return { ...n, data: { ...n.data, issues: issuesByNode.get(n.id) ?? [] } };
      }),
    [nodes, issuesByNode],
  );
  const displayEdges = useMemo(
    () =>
      edges.map((e) => {
        return errorEdges.has(e.id) ? { ...e, className: "err" } : e;
      }),
    [edges, errorEdges],
  );

  const usedSingletons = useMemo(() => new Set(nodes.filter((n) => n.data.def.singleton).map((n) => n.data.def.id)), [nodes]);
  // Patch D45: how many blocks of each type are on the canvas (the Market bars block is limited to three) and the coins they read
  const typeCounts = useMemo(() => {
    const m: Record<string, number> = {};
    for (const n of nodes) m[n.data.def.id] = (m[n.data.def.id] ?? 0) + 1;
    return m;
  }, [nodes]);
  const coins = useMemo(() => canvasCoins(nodes), [nodes]);
  // Variables (Patch 2.1): for `$name` fields, expression checks and the Variables tab
  const variables = useMemo(() => variablesOf(nodes), [nodes]);
  const variableUsage = useMemo(() => usageOf(nodes, variables), [nodes, variables]);

  // ----------------------------------------------------------------- editing
  const addNode = useCallback(
    (def: NodeDef, at?: { x: number; y: number }, overrides?: Record<string, ParamValue>) => {
      if (def.singleton && usedSingletons.has(def.id)) {
        toast.info(`Only one "${def.label}" node is allowed per strategy.`);
        return;
      }
      const limit = typeLimit(def.id, typeCounts[def.id] ?? 0, limitsOf(catalog).maxMarketBars);
      if (limit.blocked) {
        toast.info(`"${def.label}": ${limit.reason}.`);
        return;
      }
      let pos = at;
      if (!pos) {
        const r = wrapRef.current?.getBoundingClientRect();
        const c = r ? flow.screenToFlowPosition({ x: r.left + r.width / 2, y: r.top + r.height / 2 }) : { x: 0, y: 0 };
        pos = freeSpot(nodes, { x: c.x - NODE_W / 2, y: c.y - NODE_H / 2 });
      }
      const id = newNodeId(def.id, nodes.map((n) => n.id));
      // a new Market bars block starts on a coin that is not yet in use (a duplicate coin is a compile error)
      const freeCoin = (d: NodeDef): Record<string, ParamValue> => {
        const dflt = String(d.params.find((p) => p.name === "instrument_id")?.default ?? "");
        const pick = suggestFeedCoin(coins.main, coins.feeds.map((f) => f.instrument), dflt);
        return pick ? { instrument_id: pick } : {};
      };
      const node: SNode = {
        id,
        type: "strategy",
        position: pos,
        selected: true,
        data: {
          def,
          // a new variable gets a free name ($var1, $var2 ...) so two blocks never collide
          params: {
            ...defaultParams(def),
            ...(def.id === "variable" ? { name: uniqueVariableName(variablesOf(nodes).map((v) => v.name)) } : {}),
            ...(def.id === MARKET_BARS_ID ? freeCoin(def) : {}),
            ...overrides,
          },
          label: null,
          issues: [],
        },
      };
      setNodes((ns) => [...ns.map((n) => ({ ...n, selected: false })), node]);
      setTab("node");
    },
    [flow, nodes, setNodes, toast, usedSingletons, typeCounts, coins, catalog],
  );

  const addVariable = (kind: string) => {
    const def = defs.get("variable");
    if (!def) return;
    const extra: Record<string, ParamValue> =
      kind === "input" ? { value: 10, min: 0, max: 100 } : kind === "calculated" ? { expr: "close * 1" } : {};
    addNode(def, undefined, { kind, ...extra });
  };

  const onConnect = useCallback(
    (c: Connection) => {
      setEdges((eds) =>
        addEdge(
          { ...c, id: newEdgeId(), style: edgeStyleFor(nodes, c.source, c.sourceHandle ?? "") },
          eds,
        ),
      );
    },
    [nodes, setEdges],
  );

  // `nodes` are canvas nodes (React Flow type "strategy"): checkConnection reads `data.def`
  const isValidConnection = useCallback(
    (c: Connection | Edge) => checkConnection(nodes, edges, c).ok,
    [nodes, edges],
  );

  const onConnectEnd: OnConnectEnd = useCallback(
    (_e, state) => {
      if (state.toNode && state.toHandle && state.fromNode && state.fromHandle && !state.isValid) {
        if (state.fromHandle.type === state.toHandle.type) {
          // output->output or input->input: there is no direction to infer a connection from
          toast.info("Connect an output (right side) to an input (left side).");
          return;
        }
        const c =
          state.fromHandle.type === "source"
            ? { source: state.fromNode.id, sourceHandle: state.fromHandle.id, target: state.toNode.id, targetHandle: state.toHandle.id }
            : { source: state.toNode.id, sourceHandle: state.toHandle.id, target: state.fromNode.id, targetHandle: state.fromHandle.id };
        const res = checkConnection(nodes, edges, c);
        if (!res.ok && res.reason) toast.info(res.reason);
      }
    },
    [nodes, edges, toast],
  );

  const onDrop = useCallback(
    (e: React.DragEvent) => {
      e.preventDefault();
      const id = e.dataTransfer.getData(DND_TYPE);
      const def = defs.get(id);
      if (!def) return;
      const p = flow.screenToFlowPosition({ x: e.clientX, y: e.clientY });
      addNode(def, { x: p.x - 90, y: p.y - 30 });
    },
    [defs, flow, addNode],
  );

  const setParam = (id: string, pname: string, v: ParamValue) => {
    const cur = nodes.find((n) => n.id === id);
    setNodes((ns) => ns.map((n) => (n.id === id ? { ...n, data: { ...n.data, params: { ...n.data.params, [pname]: v } } } : n)));
    // Patch D44: a Bars block that loses a timeframe loses that port; a connection still leaving it would be hidden on the canvas
    // (no handle) yet sent to the compiler, so it is removed here, and the user is told. Patch D45: the same for a Market bars block.
    if (cur && isBarsBlock(cur.data.def.id)) {
      const keep = new Set(visibleOutputs(cur.data.def, { ...cur.data.params, [pname]: v }).map((p) => p.name));
      const gone = edges.filter((e) => e.source === id && !keep.has(e.sourceHandle ?? "bar"));
      if (gone.length > 0) {
        const ids = new Set(gone.map((e) => e.id));
        setEdges((es) => es.filter((e) => !ids.has(e.id)));
        toast.info(`Removed ${gone.length} connection${gone.length === 1 ? "" : "s"} from the port of a timeframe that is no longer selected.`);
      }
    }
  };
  const setLabel = (id: string, v: string) =>
    setNodes((ns) => ns.map((n) => (n.id === id ? { ...n, data: { ...n.data, label: v || null } } : n)));
  const deleteNode = (id: string) => {
    setNodes((ns) => ns.filter((n) => n.id !== id));
    setEdges((es) => es.filter((e) => e.source !== id && e.target !== id));
  };

  // positions only, from the blocks as drawn: sizes and port places are what the wires are routed by
  const relayout = () => {
    const boxes = nodes.map((n) => {
      const drawn = flow.getInternalNode(n.id);
      const ports = (list: { id?: string | null; y: number; height: number }[] | null | undefined) =>
        Object.fromEntries((list ?? []).map((h) => [h.id ?? "", h.y + h.height / 2]));
      return {
        id: n.id,
        w: drawn?.measured.width ?? NODE_W,
        h: drawn?.measured.height ?? NODE_H,
        inY: ports(drawn?.internals.handleBounds?.target),
        outY: ports(drawn?.internals.handleBounds?.source),
      };
    });
    const wires = edges.map((e) => ({ source: e.source, sourcePort: e.sourceHandle ?? "", target: e.target, targetPort: e.targetHandle ?? "" }));
    const { positions, hidden } = wireLayout(boxes, wires);
    setNodes((ns) => ns.map((n) => ({ ...n, position: positions.get(n.id) ?? n.position })));
    if (hidden > 0) toast.info(`${hidden} wire${hidden === 1 ? " still runs" : "s still run"} behind a block: this graph is too tangled to show every wire.`);
    requestAnimationFrame(() => flow.fitView({ padding: 0.2, duration: 300 }));
  };

  const focusIssue = (i: Issue) => {
    if (!i.node_id) return;
    setNodes((ns) => ns.map((n) => ({ ...n, selected: n.id === i.node_id })));
    flow.fitView({ nodes: [{ id: i.node_id }], duration: 300, maxZoom: 1.1, padding: 0.6 });
    setTab("node");
  };

  // ------------------------------------------------------------ live validation
  const liveSig = useDebounced(useMemo(() => structSig(graph), [graph]), 1100);
  const lastLive = useRef("");
  const graphRef = useRef(graph);
  useEffect(() => {
    graphRef.current = graph;
  });
  useEffect(() => {
    if (liveSig === lastLive.current) return;
    lastLive.current = liveSig;
    const g = graphRef.current;
    if (g.nodes.length === 0) return;
    api
      .post<CompileResult>("/compile", { graph: g, include_code: false })
      .then((r) => setIssues([...r.errors, ...r.warnings]))
      .catch(() => {
        /* live validation is best effort */
      });
  }, [liveSig]);

  // --------------------------------------------------------------- save / compile
  const savingRef = useRef(false);
  const save = useCallback(
    async (note?: string): Promise<number | null> => {
      if (savingRef.current) return null;
      savingRef.current = true;
      setBusy("save");
      const g = graphRef.current;
      const gSig = JSON.stringify(g);
      try {
        const res = await api.put<{ id: string; name: string; version: Version | null }>(`/strategies/${seg(strategyId)}`, {
          name: g.name,
          graph: g,
          note,
        });
        setSavedSig(gSig);
        setSavedStruct(structSig(g));
        setSavedName(g.name);
        setLastSaved(Date.now());
        if (res.version) {
          setBaseVersion(res.version.version);
          setIssues([...(res.version.errors ?? []), ...(res.version.warnings ?? [])]);
          return res.version.version;
        }
        return baseVersion;
      } catch (e) {
        toast.error(e, "Save failed");
        return null;
      } finally {
        savingRef.current = false;
        setBusy("");
      }
    },
    [strategyId, toast, baseVersion],
  );

  async function compile() {
    setBusy("compile");
    try {
      let ver: number | null = baseVersion;
      if (dirty) {
        savingRef.current = false;
        ver = await save("compile");
        if (ver === null) return;
      }
      setBusy("compile");
      const r = await api.post<StrategyCompileResult>(`/strategies/${seg(strategyId)}/compile`, { version: ver });
      setCompiled(r);
      setCompiledPersisted(r.persisted ?? null);
      setIssues([...r.errors, ...r.warnings]);
      if (r.persisted === false) toast.info(r.persist_note ?? "This version was deployed: its stored module was left unchanged.");
      if (r.ok) {
        toast.success(`Compiled v${r.version}: ${shortHash(r.code_sha256, 12)}`);
        setTab("code");
      } else {
        toast.info(`Compile found ${r.errors.length} error(s) — highlighted on the canvas.`);
        setTab("issues");
      }
    } catch (e) {
      toast.error(e, "Compile failed");
    } finally {
      setBusy("");
    }
  }

  // autosave (explicit Save remains available)
  // Only logic/name changes autosave: moving nodes around must not create a version every few
  // seconds (versions are capped; the layout is stored with the next logic change or manual Save).
  const autoKey = `${structNow}\u0000${name}`;
  const autoSig = useDebounced(autoKey, 12000);
  useEffect(() => {
    if (autosave && autoSig === autoKey && logicDirty && sig !== restoredSig && !savingRef.current && nodes.length > 0) {
      void save("autosave");
    }
  }, [autoSig, autoKey, autosave, logicDirty, sig, restoredSig, save, nodes.length]);

  // keep unsaved edits in sessionStorage: they survive a reload and an expired session (the
  // editor unmounts when a 401 sends the user to the login page) and are restored after sign-in
  const draftSig = useDebounced(sig, 400);
  const draftRef = useRef({ graph, sig, savedSig, baseVersion });
  useEffect(() => {
    draftRef.current = { graph, sig, savedSig, baseVersion };
  });
  useEffect(() => {
    try {
      if (draftSig !== savedSig) {
        sessionStorage.setItem(draftKey(strategyId), JSON.stringify({ graph: draftRef.current.graph, baseVersion }));
      } else {
        removeBoth(sessionStorage, draftKey(strategyId), oldDraftKey(strategyId));
      }
    } catch {
      /* storage unavailable or full: drafts are best effort */
    }
  }, [draftSig, savedSig, strategyId, baseVersion]);
  useEffect(
    () => () => {
      // flush on unmount (the debounce may not have fired yet)
      try {
        const d = draftRef.current;
        if (d.sig !== d.savedSig) sessionStorage.setItem(draftKey(strategyId), JSON.stringify({ graph: d.graph, baseVersion: d.baseVersion }));
      } catch {
        /* ignore */
      }
    },
    [strategyId],
  );

  function discardDraft() {
    try {
      removeBoth(sessionStorage, draftKey(strategyId), oldDraftKey(strategyId));
    } catch {
      /* ignore */
    }
    setNodes(base.nodes);
    setEdges(base.edges);
    setName(strategyName);
    setRestored(false);
    setIssues([...(version.errors ?? []), ...(version.warnings ?? [])]);
    requestAnimationFrame(() => flow.fitView({ padding: 0.2, duration: 250 }));
  }

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        void save("manual");
      }
    };
    const onUnload = (e: BeforeUnloadEvent) => {
      if (sig !== savedSig) e.preventDefault();
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("beforeunload", onUnload);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("beforeunload", onUnload);
    };
  }, [save, sig, savedSig]);

  async function downloadFile() {
    try {
      const file = await downloadStrategyFile(strategyId, baseVersion, savedName);
      if (dirty) toast.info(`Downloaded ${file} (saved v${baseVersion}). Unsaved changes are not in the file: press Save first to include them.`);
      else toast.success(`Downloaded ${file}`);
    } catch (e) {
      toast.error(e, "Download failed");
    }
  }

  const compiledNotPersisted = compiledPersisted === false;
  const errCount = issues.filter((i) => i.severity === "error").length;
  const warnCount = issues.length - errCount;

  return (
    <div className="builder" ref={builderRef} style={{ ["--pal-w" as string]: `${palW.width}px`, ["--insp-w" as string]: `${inspW.width}px` }}>
      <div className="builder-bar">
        <input className="name" value={name} maxLength={80} aria-label="Strategy name" onChange={(e) => setName(e.target.value)} />
        <Badge>v{baseVersion}</Badge>
        {dirty ? (
          <Badge kind="warn">{logicDirty ? "unsaved changes" : "layout changed (Save keeps it)"}</Badge>
        ) : (
          <Badge kind="ok">saved{lastSaved ? "" : ""}</Badge>
        )}
        {restored && dirty && (
          <span className="row gap-4">
            <Badge kind="info">restored unsaved edits</Badge>
            <button className="btn sm ghost" onClick={discardDraft}>
              Discard
            </button>
          </span>
        )}
        {errCount > 0 ? <Badge kind="bad">{errCount} error{errCount > 1 ? "s" : ""}</Badge> : issues.length === 0 && nodes.length > 0 ? <Badge kind="ok">valid</Badge> : null}
        {warnCount > 0 && <Badge kind="warn">{warnCount} warning{warnCount > 1 ? "s" : ""}</Badge>}
        <div className="sp" />
        <label className="check dim" title="Saves a new version 9 s after your last change">
          <span className="switch">
            <input type="checkbox" checked={autosave} onChange={(e) => setAutosave(e.target.checked)} />
            <i />
          </span>
          Autosave
        </label>
        <button className="btn sm" onClick={relayout}>
          Auto layout
        </button>
        <button className="btn sm" onClick={() => flow.fitView({ padding: 0.2, duration: 250 })}>
          Fit
        </button>
        <button className="btn" disabled={busy !== "" || !dirty} onClick={() => save("manual")}>
          {busy === "save" && <span className="spinner" />}Save
        </button>
        <button
          className="btn"
          disabled={busy !== ""}
          title={dirty ? "Downloads the last SAVED version (unsaved changes are not included)" : "Download this version as a .zsl.json file"}
          onClick={downloadFile}
        >
          Download
        </button>
        <button className="btn primary" disabled={busy !== "" || nodes.length === 0} onClick={compile}>
          {busy === "compile" && <span className="spinner" />}Compile
        </button>
        <Link className="btn" href={`/backtest?strategy=${strategyId}&version=${baseVersion}`} aria-disabled={dirty}>
          Backtest →
        </Link>
      </div>

      <ResizablePanel panel={palW} edge="right" label="node palette">
        <Palette catalog={catalog} usedSingletons={usedSingletons} typeCounts={typeCounts} onAdd={(d) => addNode(d)} />
      </ResizablePanel>

      <div className="canvas-wrap" ref={wrapRef}>
        <ReactFlow
          nodes={displayNodes}
          edges={displayEdges}
          nodeTypes={nodeTypes}
          onNodesChange={onNodesChange}
          onEdgesChange={onEdgesChange}
          onConnect={onConnect}
          onConnectEnd={onConnectEnd}
          isValidConnection={isValidConnection}
          connectionRadius={CONNECTION_RADIUS}
          onDrop={onDrop}
          onDragOver={(e) => {
            e.preventDefault();
            e.dataTransfer.dropEffect = "move";
          }}
          fitView
          fitViewOptions={{ padding: 0.2 }}
          minZoom={0.2}
          maxZoom={1.6}
          deleteKeyCode={["Backspace", "Delete"]}
          colorMode="dark"
          proOptions={{ hideAttribution: true }}
          onPaneClick={() => setNodes((ns) => ns.map((n) => (n.selected ? { ...n, selected: false } : n)))}
        >
          <Background variant={BackgroundVariant.Dots} gap={22} size={1.3} color="#2a323d" />
          <Controls showInteractive={false} />
          <MiniMap
            pannable
            zoomable
            nodeColor={(n) => {
              const d = (n as SNode).data?.def;
              return d ? CATEGORY_SOLID[d.category] : "#566273";
            }}
            maskColor="rgba(10,12,15,0.7)"
          />
        </ReactFlow>
        {nodes.length === 0 && (
          <div style={{ position: "absolute", inset: 0, display: "grid", placeItems: "center", pointerEvents: "none" }}>
            <div className="empty-state">
              <h3>Empty canvas</h3>
              <p>Click or drag nodes from the palette and connect ports of the same colour.</p>
            </div>
          </div>
        )}
      </div>

      <ResizablePanel panel={inspW} edge="left" label="inspector">
      <aside className="side-panel" aria-label="Inspector">
        <Tabs
          value={tab}
          onChange={setTab}
          tabs={[
            { id: "node", label: "Node" },
            { id: "issues", label: "Issues", count: issues.length, err: errCount > 0 },
            { id: "variables", label: "Variables", count: variables.length },
            { id: "code", label: "Code" },
          ]}
        />
        <div className="sp-body">
          {tab === "node" &&
            (selected ? (
              <Inspector
                key={selected.id}
                nodeId={selected.id}
                def={selected.data.def}
                params={selected.data.params}
                label={selected.data.label}
                issues={issuesByNode.get(selected.id) ?? []}
                instruments={instruments}
                barsInstrument={String(nodes.find((n) => n.data.def.id === "bars")?.data.params.instrument_id ?? "") || null}
                coins={coins}
                scaleHint={selected.data.def.id === "constant" ? constantScaleHint(nodes, edges, selected.id) : null}
                variables={variables}
                onParam={(p, v) => setParam(selected.id, p, v)}
                onLabel={(v) => setLabel(selected.id, v)}
                onDelete={() => deleteNode(selected.id)}
              />
            ) : (
              <div className="col gap-12">
                <p className="dim" style={{ margin: 0 }}>
                  Select a node to edit its parameters. Drag from a port to another port of the <b>same colour</b> to connect;
                  each input takes exactly one edge. Select an edge or node and press <kbd className="mono">Del</kbd> to remove it.
                </p>
                <dl className="kv">
                  <dt>Nodes</dt>
                  <dd className="mono">{nodes.length}</dd>
                  <dt>Edges</dt>
                  <dd className="mono">{edges.length}</dd>
                  <dt>Saved version</dt>
                  <dd className="mono">v{baseVersion}</dd>
                </dl>
              </div>
            ))}

          {tab === "variables" && (
            <VariablesPanel
              variables={variables}
              usage={variableUsage}
              onAdd={addVariable}
              onSelect={(id) => {
                setNodes((ns) => ns.map((n) => ({ ...n, selected: n.id === id })));
                flow.fitView({ nodes: [{ id }], duration: 300, maxZoom: 1.1, padding: 0.6 });
                setTab("node");
              }}
            />
          )}
          {tab === "issues" && (
            <div className="col" style={{ gap: 6 }}>
              {issues.length === 0 ? (
                <Alert kind="ok">No validation issues.</Alert>
              ) : (
                issues.map((i, k) => (
                  <button key={k} className={`issue-item ${i.severity}`} onClick={() => focusIssue(i)} disabled={!i.node_id && !i.edge_id}>
                    <div style={{ textAlign: "left" }}>
                      <div className="c">
                        {i.code}
                        {i.node_id ? ` · ${i.node_id}` : ""}
                        {i.port ? `.${i.port}` : ""}
                        {i.edge_id ? ` · edge ${i.edge_id}` : ""}
                      </div>
                      <div>{i.message}</div>
                    </div>
                  </button>
                ))
              )}
            </div>
          )}

          {tab === "code" &&
            (compiled?.code ? (
              <div className="col gap-12">
                {stale && <Alert kind="warn">The graph changed since this code was compiled. Compile again to refresh.</Alert>}
                {compiledNotPersisted && (
                  <Alert kind="info">
                    This version was deployed: the code shown is a fresh compile for information; the stored module of the deployed version is unchanged. Save the graph as a new version to use it.
                  </Alert>
                )}
                <div className="row wrap">
                  {compiled.ok ? <Badge kind="ok">compiled</Badge> : <Badge kind="bad">errors</Badge>}
                  {compiled.info?.places_orders !== undefined && (compiled.info.places_orders ? <Badge kind="warn">places orders</Badge> : <Badge>log only</Badge>)}
                </div>
                <dl className="kv">
                  <dt>code sha256</dt>
                  <dd className="mono" style={{ fontSize: 11 }}>
                    {compiled.code_sha256}
                  </dd>
                  <dt>graph sha256</dt>
                  <dd className="mono" style={{ fontSize: 11 }}>
                    {compiled.graph_sha256}
                  </dd>
                  {compiled.info?.bar_type && (
                    <>
                      <dt>bar type</dt>
                      <dd className="mono" style={{ fontSize: 11 }}>
                        {compiled.info.bar_type}
                      </dd>
                    </>
                  )}
                  {compiled.info?.warmup_bars !== undefined && (
                    <>
                      <dt>warm-up</dt>
                      <dd className="mono">{compiled.info.warmup_bars} bars</dd>
                    </>
                  )}
                  {kronosInfoLines(compiled.info?.kronos).length > 0 && (
                    <>
                      <dt>Kronos</dt>
                      <dd className="mono" style={{ fontSize: 11 }} data-testid="code-kronos">
                        {kronosInfoLines(compiled.info?.kronos).map((l) => (
                          <div key={l}>{l}</div>
                        ))}
                      </dd>
                    </>
                  )}
                  {feedInfoLines(compiled.info?.feeds).length > 0 && (
                    <>
                      <dt>Other coins</dt>
                      <dd className="mono" style={{ fontSize: 11 }} data-testid="code-feeds">
                        {feedInfoLines(compiled.info?.feeds).map((l) => (
                          <div key={l}>{l}</div>
                        ))}
                      </dd>
                    </>
                  )}
                  {compiled.info?.order_action_nodes && (
                    <>
                      <dt>order nodes</dt>
                      <dd className="mono">{compiled.info.order_action_nodes.join(", ") || "—"}</dd>
                    </>
                  )}
                </dl>
                {extraFeedsNeedText(compiled.info?.needs_node) && (
                  <Alert kind="info">
                    <span data-testid="code-needs-extra-feeds">{extraFeedsNeedText(compiled.info?.needs_node)}</span>
                  </Alert>
                )}
                {needsNodeText(compiled.info?.needs_node) && (
                  <Alert kind="info">
                    <span data-testid="code-needs-node">{needsNodeText(compiled.info?.needs_node)}</span>
                  </Alert>
                )}
                <CodeView code={compiled.code} title="strategy.py (read-only)" maxHeight="calc(100vh - 470px)" />
              </div>
            ) : (
              <div className="empty-state" style={{ padding: "30px 8px" }}>
                <h3>No code yet</h3>
                <p>Compile the graph to generate the deterministic Python strategy module and its hash.</p>
                <button className="btn primary" disabled={busy !== "" || nodes.length === 0} onClick={compile}>
                  Compile now
                </button>
              </div>
            ))}

        </div>
      </aside>
      </ResizablePanel>
    </div>
  );
}

// -------------------------------------------------------------------- loader

function BuilderLoader({ id, v }: { id: string; v: number | null }) {
  const toast = useToast();
  const nodes = usePoll<NodesResponse>((signal) => api.get("/nodes", { signal }), null);
  const strat = usePoll<{ strategy: Strategy; version: Version }>(
    async (signal) => {
      const s = await api.get<Strategy & { version: Version }>(`/strategies/${seg(id)}`, { signal });
      const wanted = v ?? s.version.version;
      const full = await api.get<Version>(`/strategies/${seg(id)}/versions/${seg(wanted)}`, { signal });
      return { strategy: s, version: full };
    },
    null,
    `${id}:${v ?? ""}`,
  );
  const cat = usePoll<Catalog>((signal) => api.get("/data/catalog", { signal }), null);

  useEffect(() => {
    if (nodes.error) toast.error(nodes.error, "Could not load the node palette");
  }, [nodes.error, toast]);
  useEffect(() => {
    if (strat.error) toast.error(strat.error, "Could not load the strategy");
  }, [strat.error, toast]);

  if (strat.error && !strat.data) {
    return (
      <div className="page">
        <Alert kind="bad">Could not load strategy. It may have been deleted. <Link href="/strategies">Back to strategies</Link></Alert>
      </div>
    );
  }
  if (!nodes.data || !strat.data) {
    return (
      <div className="page">
        <Spinner label="Loading builder…" />
      </div>
    );
  }
  const instruments = (cat.data?.instruments ?? []).map((i) => i.instrument_id);
  return (
    <ReactFlowProvider>
      <Editor
        key={`${id}:${v ?? ""}`}
        strategyId={id}
        strategyName={strat.data.strategy.name}
        version={strat.data.version}
        catalog={nodes.data}
        instruments={instruments}
        draft={readDraft(id, strat.data.version.version)}
      />
    </ReactFlowProvider>
  );
}

function StrategyPicker() {
  const router = useRouter();
  const { data, loading } = usePoll<{ strategies: Strategy[] }>((signal) => api.get("/strategies", { signal }), null);
  return (
    <div className="page">
      <PageHead page="/builder" title="Builder" sub="Pick a strategy to open on the canvas, or create a new one." />
      {loading && !data ? (
        <Spinner label="Loading…" />
      ) : (
        <div className="grid c3">
          {(data?.strategies ?? []).map((s) => (
            <button key={s.id} className="env-card" onClick={() => router.push(`/builder?id=${s.id}`)}>
              <span className="t">{s.name}</span>
              <span className="dim mono" style={{ fontSize: 11 }}>
                v{s.current_version} · {s.instrument_id ?? "—"} {s.interval ?? ""}
              </span>
              <span>{s.compile_ok ? <Badge kind="ok">compiled</Badge> : <Badge kind="bad">has errors</Badge>}</span>
            </button>
          ))}
          <Link className="env-card" href="/strategies" style={{ textDecoration: "none", justifyContent: "center", alignItems: "center", minHeight: 90 }}>
            <span className="t">+ New strategy</span>
          </Link>
        </div>
      )}
    </div>
  );
}

function BuilderRoute() {
  const sp = useSearchParams();
  const rawId = sp.get("id");
  const id = uuidParam(rawId);
  const v = versionParam(sp.get("v"));
  if (rawId !== null && !id) {
    return (
      <div className="page">
        <Alert kind="bad">
          Invalid strategy id in the link. <Link href="/builder">Pick a strategy</Link>
        </Alert>
      </div>
    );
  }
  if (!id) return <StrategyPicker />;
  return (
    <div className="page full">
      <BuilderLoader id={id} v={v} />
    </div>
  );
}

export default function BuilderPage() {
  return (
    <Suspense fallback={null}>
      <BuilderRoute />
    </Suspense>
  );
}
