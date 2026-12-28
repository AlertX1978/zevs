"use client";

// Settings -> New versions (UPDATE-NOTICE.md, step 1): the switch, the last check and "Check now".

import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { fmtDateTime } from "@/lib/format";
import { NOT_REACHED, SWITCH_LABEL, SWITCH_TEXT, lineText, type UpdateView } from "@/lib/update";
import { useToast } from "@/components/Providers";
import { SettingsCard } from "./common";

export function UpdateCard() {
  const toast = useToast();
  const [view, setView] = useState<UpdateView | null>(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");

  useEffect(() => {
    api.get<UpdateView>("/update").then(setView, () => undefined);
  }, []);

  async function send(path: string, body: unknown) {
    setBusy(true);
    setNote("");
    try {
      const answer = await api.post<UpdateView & { reached?: boolean }>(path, body);
      setView(answer);
      if (answer.reached === false) setNote(NOT_REACHED);
      else if (answer.reached) setNote(answer.notice ? lineText(answer.notice) : "You have the newest version.");
    } catch (e) {
      toast.error(e, "That did not work");
    } finally {
      setBusy(false);
    }
  }

  return (
    <SettingsCard name="update" title="New versions">
      <label className="row gap-8">
        <input
          type="checkbox"
          data-testid="update-switch"
          checked={view?.enabled ?? true}
          disabled={!view || busy}
          onChange={(e) => void send("/update/settings", { enabled: e.target.checked })}
        />
        {SWITCH_LABEL}
      </label>
      <p className="dim">{SWITCH_TEXT}</p>
      <div className="row gap-8">
        <button type="button" className="btn sm" data-testid="update-check" disabled={!view || busy} onClick={() => void send("/update/check", {})}>
          Check now
        </button>
        <span className="dim">
          {view ? (view.checked_at ? `Last check: ${fmtDateTime(view.checked_at)}.` : "Not checked yet.") : ""} {note}
        </span>
      </div>
    </SettingsCard>
  );
}
