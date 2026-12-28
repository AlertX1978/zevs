"use client";

// A backtest gets its market data by itself: the instrument list of a new computer is fetched by the page, and a
// download that went on while the user was elsewhere is shown when he comes back. Nothing here starts a backtest.

import { useCallback, useEffect, useState } from "react";
import { ApiError, api } from "@/lib/api";
import { keptText } from "@/lib/backtest-data";
import { jobText } from "@/lib/coverage";
import { seg } from "@/lib/ids";
import type { InstrumentList, InstrumentSync } from "@/lib/types";
import { Alert, ProgressBar, Spinner } from "../ui";

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

export type ListState = "ready" | "fetching" | "failed";

/** An empty instrument registry is filled at once. `round` changes when the list has arrived. */
export function useInstrumentListFill(): { state: ListState; round: number; retry: () => void } {
  const [state, setState] = useState<ListState>("ready");
  const [round, setRound] = useState(0);
  const [tries, setTries] = useState(0);

  useEffect(() => {
    let alive = true;
    const run = async () => {
      const list = await api.get<InstrumentList>("/instruments?product=LINEAR&limit=1");
      if (!alive || !list.sync || list.total > 0) return;
      setState("fetching");
      try {
        await api.post("/instruments/sync");
      } catch (e) {
        // 409: the start-up sync is on; 429: it has just run. Either way its outcome is what counts.
        if (!(e instanceof ApiError && (e.status === 409 || e.status === 429))) throw e;
      }
      for (let i = 0; i < 180 && alive; i++) {
        const sync = await api.get<InstrumentSync>("/instruments/sync");
        if (!sync.running) break;
        await sleep(1000);
      }
      const after = await api.get<InstrumentList>("/instruments?product=LINEAR&limit=1");
      if (!alive) return;
      setState(after.total > 0 ? "ready" : "failed");
      setRound((n) => n + 1);
    };
    // (a registry that cannot be asked is not an empty one: the form works without it)
    run().catch(() => alive && setState((s) => (s === "fetching" ? "failed" : s)));
    return () => {
      alive = false;
    };
  }, [tries]);

  const retry = useCallback(() => {
    setState("fetching");
    setTries((n) => n + 1);
  }, []);
  return { state, round, retry };
}

export function InstrumentListNotice({ state, onRetry }: { state: ListState; onRetry: () => void }) {
  if (state === "ready") return null;
  if (state === "fetching") {
    return (
      <Alert kind="info">
        <span data-testid="instrument-fill">
          <Spinner label="Fetching the list of coins from Bybit…" />
        </span>
      </Alert>
    );
  }
  return (
    <Alert kind="warn">
      <span data-testid="instrument-fill">The list of coins could not be fetched from Bybit: check the internet connection. </span>
      <button className="btn sm" onClick={onRetry}>
        Try again
      </button>
    </Alert>
  );
}

// ------------------------------------------------------------------ a download the user walked away from

const KEY = "zevs.backtest.pending";

export interface PendingDownload {
  /** the form as it was, so coming back shows the same backtest */
  form: Record<string, unknown>;
  jobs: string[];
}

export function savePending(value: PendingDownload | null): void {
  try {
    if (value) window.sessionStorage.setItem(KEY, JSON.stringify(value));
    else window.sessionStorage.removeItem(KEY);
  } catch {
    /* private mode: only the form is forgotten */
  }
}

export function loadPending(): PendingDownload | null {
  try {
    const doc = JSON.parse(window.sessionStorage.getItem(KEY) ?? "null") as PendingDownload | null;
    return doc && typeof doc.form === "object" && Array.isArray(doc.jobs) ? doc : null;
  } catch {
    return null;
  }
}

interface Job {
  id: string;
  state: string;
  progress: number;
  message: string;
  params: { symbols?: string[]; interval?: string; requested_by?: string };
}

const ACTIVE = new Set(["queued", "running"]);

/** The downloads of an earlier visit: how far they are, Cancel, and that the test waits for a new press. */
export function EarlierDownload({ onFinished }: { onFinished: () => void }) {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [silent, setSilent] = useState(false);

  useEffect(() => {
    let alive = true;
    const run = async () => {
      let ids = loadPending()?.jobs ?? [];
      if (ids.length === 0) {
        const all = await api.get<{ jobs: Job[] }>("/data/jobs");
        ids = all.jobs.filter((j) => ACTIVE.has(j.state) && j.params.requested_by === "backtest").map((j) => j.id);
      }
      let failedSince = 0;
      while (alive && ids.length > 0) {
        let found: Job[];
        try {
          found = await Promise.all(ids.map((id) => api.get<Job>(`/data/jobs/${seg(id)}`)));
        } catch {
          // one failed question ends nothing: a long silence is said, and the asking goes on
          failedSince ||= Date.now();
          if (alive) setSilent(Date.now() - failedSince >= 60_000);
          await sleep(1000);
          continue;
        }
        if (!alive) return;
        failedSince = 0;
        setSilent(false);
        setJobs(found);
        if (!found.some((j) => ACTIVE.has(j.state))) {
          onFinished();
          return;
        }
        await sleep(1000);
      }
    };
    run().catch(() => {
      /* nothing to show */
    });
    return () => {
      alive = false;
    };
    // the visit is looked at once
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  if (jobs.length === 0) return null;
  const running = jobs.filter((j) => ACTIVE.has(j.state));
  const bad = jobs.filter((j) => !ACTIVE.has(j.state) && j.state !== "completed");
  const what = [...new Set(jobs.map((j) => `${j.params.symbols?.join(", ") ?? ""} ${j.params.interval ?? ""}`.trim()))].join(", ");
  if (running.length > 0) {
    const fraction = jobs.reduce((a, j) => a + (ACTIVE.has(j.state) ? j.progress : 1), 0) / jobs.length;
    return (
      <Alert kind="info">
        <div data-testid="earlier-download">
          <b>A download for a backtest is still running</b> <span className="dim">({what})</span>
          <div style={{ margin: "8px 0 4px" }}>
            <ProgressBar value={fraction} indeterminate={fraction === 0} />
          </div>
          <div className="dim mono" style={{ fontSize: 11.5 }}>
            {silent ? "Zevs did not answer; the download may still be running" : `${Math.round(fraction * 100)} % · ${jobText(running[0].message)}`}
          </div>
          <div className="row wrap" style={{ marginTop: 8, gap: 8, alignItems: "center" }}>
            <button className="btn sm" data-testid="cancel-download" onClick={() => running.forEach((j) => void api.post(`/data/jobs/${seg(j.id)}/cancel`).catch(() => undefined))}>
              Cancel
            </button>
            <span className="dim" style={{ fontSize: 11.5 }}>No backtest starts by itself in this window: press Run backtest when the download is done.</span>
          </div>
        </div>
      </Alert>
    );
  }
  return (
    <Alert kind={bad.length ? "warn" : "info"}>
      <span data-testid="earlier-download">
        {bad.length
          ? `The download of ${what} did not finish (${jobText(bad[0].message || bad[0].state)}).${keptText(bad[0].message)}`
          : `The download of ${what} has finished. No backtest was started: press Run backtest.`}
      </span>
    </Alert>
  );
}
