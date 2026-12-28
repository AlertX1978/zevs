"use client";

// One line on top of the pages when a newer version is published (UPDATE-NOTICE.md, step 1).
// The line never appears under the pointer: what the server says now is kept, and shown with the next page.
// So a Stop or kill button does not move while somebody is about to press it.

import { usePathname } from "next/navigation";
import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { safeStorage } from "@/lib/late-kinds";
import {
  HOW_OTHER_TEXT,
  HOW_TEXT,
  LATER_KEY,
  SEEN_KEY,
  UPDATE_HINT,
  UPDATE_LINK,
  canUpdateNow,
  downloadUrl,
  later,
  lineText,
  shownNotice,
  storedLater,
  storedNotice,
  updateStore,
  type UpdateNotice,
  type UpdateView,
} from "@/lib/update";

const now = () => Math.floor(Date.now() / 1000);
const store = updateStore(safeStorage);

export function UpdateLine() {
  const pathname = usePathname();
  const [notice, setNotice] = useState<UpdateNotice | null>(null);
  // the server has no notice any more: the line is not seen, but keeps its place until the next page
  const [gone, setGone] = useState(false);

  useEffect(() => {
    const stored = storedNotice(store.read(SEEN_KEY));
    const hidden = storedLater(store.read(LATER_KEY));
    // what was known when this page was opened; in a callback, after the effect
    void Promise.resolve().then(() => {
      setNotice(shownNotice(stored, hidden, now()));
      setGone(false);
    });
    api.get<UpdateView>("/update").then(
      (view) => {
        store.write(SEEN_KEY, view.notice ? JSON.stringify(view.notice) : null);
        if (!view.notice) setGone(true); // installed, or withdrawn
      },
      () => undefined,
    );
  }, [pathname]);

  if (!notice) return null;
  const here = canUpdateNow(notice, window.navigator.userAgent, window.location.hostname);
  return (
    <div className="update-line" role="status" data-testid="update-line" style={gone ? { visibility: "hidden" } : undefined}>
      <strong>{lineText(notice)}</strong>
      {notice.summary && <span>{notice.summary}</span>}
      <a className="btn sm" href={notice.changes_url} target="_blank" rel="noopener noreferrer">
        What changed
      </a>
      {here && (
        <a className="btn sm primary" href={UPDATE_LINK} data-testid="update-now">
          Update now
        </a>
      )}
      <a className={here ? "btn sm" : "btn sm primary"} href={downloadUrl(notice, window.navigator.userAgent)} target="_blank" rel="noopener noreferrer">
        Download
      </a>
      <button
        type="button"
        className="btn sm"
        onClick={() => {
          store.write(LATER_KEY, JSON.stringify(later(notice, now())));
          setNotice(null);
        }}
      >
        Later
      </button>
      <span className="update-how">{here ? UPDATE_HINT : `${HOW_TEXT} ${HOW_OTHER_TEXT}`}</span>
    </div>
  );
}
