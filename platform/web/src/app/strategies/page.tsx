"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { api, describeError } from "@/lib/api";
import { usePoll } from "@/lib/hooks";
import { seg } from "@/lib/ids";
import { emaCrossTemplate, emptyGraph } from "@/lib/graph";
import { fmtDateTime, shortHash, timeAgo } from "@/lib/format";
import { coinNames } from "@/lib/feeds";
import { downloadStrategyFile, precheckImport, type ImportResult } from "@/lib/strategy-file";
import type { Strategy, StrategyDetail, VersionRow } from "@/lib/types";
import { usePlatformStatus, useToast } from "@/components/Providers";
import { deploymentsOfNode } from "@/lib/two-nodes";
import { Alert, Badge, ConfirmDialog, DataTable, Modal, PageHead, Panel, Spinner, type Col } from "@/components/ui";

function CreateDialog({ onClose }: { onClose: () => void }) {
  const router = useRouter();
  const toast = useToast();
  const [name, setName] = useState("My strategy");
  const [template, setTemplate] = useState<"empty" | "ema">("ema");
  const [busy, setBusy] = useState(false);

  async function create() {
    setBusy(true);
    try {
      const graph = template === "ema" ? emaCrossTemplate(name.trim()) : emptyGraph(name.trim());
      const res = await api.post<{ id: string }>("/strategies", { name: name.trim(), graph });
      toast.success("Strategy created");
      router.push(`/builder?id=${res.id}`);
    } catch (e) {
      toast.error(e, "Create failed");
      setBusy(false);
    }
  }

  return (
    <Modal
      title="New strategy"
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Cancel
          </button>
          <button className="btn primary" disabled={busy || !name.trim()} onClick={create}>
            {busy && <span className="spinner" />}
            Create and open builder
          </button>
        </>
      }
    >
      <div className="col gap-12">
        <label className="field">
          <span className="lbl">Name</span>
          <input className="input" autoFocus value={name} maxLength={80} onChange={(e) => setName(e.target.value)} />
        </label>
        <div className="field">
          <span className="lbl">Start from</span>
          <div className="seg" role="group">
            <button className={template === "ema" ? "on" : ""} onClick={() => setTemplate("ema")}>
              EMA 10/30 cross
            </button>
            <button className={template === "empty" ? "on" : ""} onClick={() => setTemplate("empty")}>
              Empty canvas
            </button>
          </div>
          <span className="hint">
            The EMA template buys on a fast/slow cross-up and sells on a cross-down, with a position cap of 0.02. It is a
            starting point for backtests, not advice.
          </span>
        </div>
      </div>
    </Modal>
  );
}

function VersionsDialog({ s, onClose }: { s: Strategy; onClose: () => void }) {
  const toast = useToast();
  const { data, loading, error } = usePoll<{ versions: VersionRow[] }>(
    (signal) => api.get(`/strategies/${seg(s.id)}/versions`, { signal }),
    null,
    s.id,
  );
  useEffect(() => {
    if (error) toast.error(error, "Could not load versions");
  }, [error, toast]);
  async function download(version: number) {
    try {
      const file = await downloadStrategyFile(s.id, version, s.name);
      toast.success(`Downloaded ${file}`);
    } catch (e) {
      toast.error(e, "Download failed");
    }
  }
  const cols: Col<VersionRow>[] = [
    { key: "v", label: "Version", sort: (r) => r.version, render: (r) => <span className="mono">v{r.version}</span> },
    {
      key: "c",
      label: "Compile",
      render: (r) => (r.compile_ok ? <Badge kind="ok">compiled</Badge> : <Badge kind="bad">errors</Badge>),
    },
    { key: "t", label: "Saved", sort: (r) => r.created_at, render: (r) => fmtDateTime(r.created_at) },
    { key: "h", label: "Graph hash", render: (r) => <code className="mono dim">{shortHash(r.graph_sha256)}</code> },
    { key: "n", label: "Note", render: (r) => <span className="dim">{r.note ?? ""}</span> },
    {
      key: "a",
      label: "",
      render: (r) => (
        <div className="row gap-4" style={{ justifyContent: "flex-end" }}>
          <Link className="btn sm" href={`/builder?id=${s.id}&v=${r.version}`}>
            Open
          </Link>
          <button className="btn sm" aria-label={`Download version ${r.version}`} onClick={() => download(r.version)}>
            Download
          </button>
        </div>
      ),
    },
  ];
  return (
    <Modal title={`Versions of ${s.name}`} wide onClose={onClose}>
      {loading && !data ? (
        <Spinner label="Loading versions…" />
      ) : (
        <DataTable rows={data?.versions ?? []} cols={cols} rowKey={(r) => String(r.version)} initialSort={{ key: "v", dir: "desc" }} maxHeight={420} />
      )}
      <p className="dim" style={{ marginBottom: 0 }}>
        Opening an older version loads its graph into the builder; saving creates a new version on top of the newest.
      </p>
    </Modal>
  );
}

function ImportResultDialog({
  info,
  onClose,
}: {
  info: { file: string; result?: ImportResult; error?: string; lines?: string[] };
  onClose: () => void;
}) {
  const r = info.result;
  return (
    <Modal
      title={r ? "Strategy imported" : "Import failed"}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Close
          </button>
          {r && (
            <Link className="btn primary" href={`/builder?id=${r.id}`}>
              Open in builder
            </Link>
          )}
        </>
      }
    >
      <div className="col gap-12">
        <p style={{ margin: 0 }} className="dim">
          File: <code className="mono">{info.file}</code>
        </p>
        {r ? (
          <>
            <Alert kind={r.compile_ok ? "ok" : "warn"}>
              Created <strong>{r.name}</strong> (v{r.version}, compiler v{r.compiler_version}).{" "}
              {r.compile_ok ? "It was validated and compiled by this platform." : "The graph has errors, so it was imported as a draft; fix them in the builder."}
              {r.renamed && " A strategy with that name already exists, so the new one was renamed."}
            </Alert>
            {r.warnings.map((w) => (
              <Alert key={w} kind="warn">
                {w}
              </Alert>
            ))}
            {r.errors.length > 0 && (
              <ul style={{ margin: 0, paddingLeft: 18 }}>
                {r.errors.slice(0, 8).map((e, i) => (
                  <li key={i}>{e.message ?? e.code}</li>
                ))}
              </ul>
            )}
          </>
        ) : (
          <Alert kind="bad">
            {info.error}
            {info.lines && info.lines.length > 0 && (
              <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
                {info.lines.map((l, i) => (
                  <li key={i}>{l}</li>
                ))}
              </ul>
            )}
          </Alert>
        )}
      </div>
    </Modal>
  );
}

export default function StrategiesPage() {
  const toast = useToast();
  const { data, loading, reload } = usePoll<{ strategies: Strategy[] }>(
    (signal) => api.get("/strategies", { signal }),
    null,
  );
  const [creating, setCreating] = useState(false);
  const [versionsOf, setVersionsOf] = useState<Strategy | null>(null);
  const [deleting, setDeleting] = useState<Strategy | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [importing, setImporting] = useState(false);
  const [imported, setImported] = useState<{ file: string; result?: ImportResult; error?: string; lines?: string[] } | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const platform = usePlatformStatus().deployments;
  // Patch D62b: the strategies of the mainnet node's deployments count too (the demo node's `current`, as before)
  const deployedIds = new Set<string>([...(platform?.current ? [platform.current.strategy_id] : []), ...deploymentsOfNode(platform, "mainnet").map((d) => d.strategy_id)]);

  async function duplicate(s: Strategy) {
    setBusyId(s.id);
    try {
      const d = await api.get<StrategyDetail>(`/strategies/${seg(s.id)}`);
      const name = `${s.name} (copy)`.slice(0, 80);
      await api.post("/strategies", { name, graph: { ...d.version.graph, name } });
      toast.success(`Duplicated as "${name}"`);
      reload();
    } catch (e) {
      toast.error(e, "Duplicate failed");
    } finally {
      setBusyId(null);
    }
  }

  async function download(s: Strategy) {
    setBusyId(s.id);
    try {
      const file = await downloadStrategyFile(s.id, s.current_version, s.name);
      toast.success(`Downloaded ${file}`);
    } catch (e) {
      toast.error(e, "Download failed");
    } finally {
      setBusyId(null);
    }
  }

  async function importFile(file: File) {
    setImporting(true);
    try {
      const text = file.size > 2 * 1024 * 1024 ? "" : await file.text();
      const check = precheckImport(text, file.size);
      if (!check.ok) {
        setImported({ file: file.name, error: check.message });
        return;
      }
      const result = await api.post<ImportResult>("/strategies/import", check.doc);
      setImported({ file: file.name, result });
      reload();
    } catch (e) {
      const d = describeError(e);
      setImported({ file: file.name, error: d.message, lines: d.lines });
    } finally {
      setImporting(false);
      if (fileRef.current) fileRef.current.value = "";
    }
  }

  async function remove(s: Strategy) {
    setBusyId(s.id);
    try {
      await api.del(`/strategies/${seg(s.id)}`);
      toast.success(`Deleted "${s.name}" (stored backtests and deployments remain)`);
      setDeleting(null);
      reload();
    } catch (e) {
      toast.error(e, "Delete failed");
    } finally {
      setBusyId(null);
    }
  }

  const cols: Col<Strategy>[] = [
    {
      key: "name",
      label: "Strategy",
      sort: (r) => r.name.toLowerCase(),
      render: (r) => (
        <Link href={`/builder?id=${r.id}`} style={{ fontWeight: 600, fontSize: 14 }}>
          {r.name}
        </Link>
      ),
    },
    { key: "v", label: "Ver", num: true, sort: (r) => r.current_version, render: (r) => `v${r.current_version}` },
    {
      key: "c",
      label: "Compile",
      sort: (r) => Number(r.compile_ok),
      render: (r) => (r.compile_ok ? <Badge kind="ok">compiled</Badge> : <Badge kind="bad">has errors</Badge>),
    },
    {
      key: "m",
      label: "Market",
      sort: (r) => r.instrument_id ?? "",
      render: (r) => (
        <span className="mono">
          {r.instrument_id ?? "—"} <span className="dim">{r.interval ?? ""}</span>
          {(r.other_coins ?? []).length > 0 && (
            <span className="dim" data-testid="other-coins" title={`Also reads (never trades): ${(r.other_coins ?? []).join(", ")}`}>
              {" "}
              + {coinNames(r.other_coins ?? [])}
            </span>
          )}
        </span>
      ),
    },
    {
      key: "o",
      label: "Orders",
      render: (r) => (r.places_orders === null ? "—" : r.places_orders ? <Badge kind="warn">places orders</Badge> : <Badge>log only</Badge>),
    },
    { key: "h", label: "Code hash", render: (r) => <code className="mono dim">{shortHash(r.code_sha256)}</code> },
    { key: "u", label: "Updated", sort: (r) => r.updated_at, render: (r) => <span className="dim">{timeAgo(r.updated_at)}</span> },
    {
      key: "a",
      label: "",
      render: (r) => (
        <div className="row gap-4" style={{ justifyContent: "flex-end" }}>
          <Link className="btn sm" href={`/builder?id=${r.id}`}>
            Open
          </Link>
          <Link className="btn sm" href={`/backtest?strategy=${r.id}`}>
            Backtest
          </Link>
          <button className="btn sm" disabled={busyId === r.id} onClick={() => duplicate(r)}>
            Duplicate
          </button>
          <button className="btn sm" onClick={() => setVersionsOf(r)}>
            Versions
          </button>
          <button className="btn sm" disabled={busyId === r.id} title="Download the current version as a .zsl.json file" onClick={() => download(r)}>
            Download
          </button>
          <button
            className="btn sm ghost"
            style={{ color: "var(--short)" }}
            disabled={deployedIds.has(r.id)}
            title={deployedIds.has(r.id) ? "Part of the active deployment: stop the deployment first" : undefined}
            onClick={() => setDeleting(r)}
          >
            Delete
          </button>
        </div>
      ),
    },
  ];

  const list = data?.strategies ?? [];
  return (
    <div className="page">
      <PageHead
        page="/strategies"
        title="Strategies"
        sub="Node graphs compile deterministically into Nautilus strategy modules. Every save is a version; only compiled versions can be backtested or deployed."
      >
        <input
          ref={fileRef}
          type="file"
          accept=".json,application/json"
          aria-label="Strategy file"
          hidden
          onChange={(e) => {
            const f = e.target.files?.[0];
            if (f) void importFile(f);
          }}
        />
        <button className="btn" disabled={importing} title="Create a new strategy from a .zsl.json (or older .nsl.json) file" onClick={() => fileRef.current?.click()}>
          {importing && <span className="spinner" />}
          Import strategy
        </button>
        <button className="btn primary" onClick={() => setCreating(true)}>
          + New strategy
        </button>
      </PageHead>
      <Panel flush>
        {loading && !data ? (
          <div className="empty">
            <Spinner label="Loading…" />
          </div>
        ) : list.length === 0 ? (
          <div className="empty-state">
            <h3>No strategies yet</h3>
            <p>Start from the EMA cross template and tweak it on the canvas.</p>
            <button className="btn primary" onClick={() => setCreating(true)}>
              + New strategy
            </button>
          </div>
        ) : (
          <DataTable rows={list} cols={cols} rowKey={(r) => r.id} initialSort={{ key: "u", dir: "desc" }} />
        )}
      </Panel>
      {creating && <CreateDialog onClose={() => setCreating(false)} />}
      {imported && <ImportResultDialog info={imported} onClose={() => setImported(null)} />}
      {versionsOf && <VersionsDialog s={versionsOf} onClose={() => setVersionsOf(null)} />}
      {deleting && (
        <ConfirmDialog
          title="Delete strategy"
          confirmLabel="Delete"
          danger
          busy={busyId === deleting.id}
          onClose={() => setDeleting(null)}
          onConfirm={() => remove(deleting)}
        >
          <p style={{ marginTop: 0 }}>
            Delete <strong>{deleting.name}</strong> with all its versions? It disappears from the library and can no
            longer be opened, backtested or deployed (a soft delete: stored backtest results stay). A strategy that is part
            of the active deployment cannot be deleted until that deployment is stopped.
          </p>
        </ConfirmDialog>
      )}
    </div>
  );
}
