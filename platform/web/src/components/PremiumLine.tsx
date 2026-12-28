"use client";

// The yellow line on all pages from 3 days before a licence ends without the internet (10.1). Like the line
// of a new version it never appears under the pointer: what the server says now is kept for the next page.

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { safeStorage } from "@/lib/late-kinds";
import { LINE_KEY, lineState, storedLine, type PremiumStatus } from "@/lib/premium";
import { updateStore } from "@/lib/update";

const now = () => Math.floor(Date.now() / 1000);
const store = updateStore(safeStorage);

export function PremiumLine() {
  const pathname = usePathname();
  const [line, setLine] = useState<string | null>(null);
  // no longer true: the line is not seen, but keeps its place until the next page
  const [gone, setGone] = useState(false);

  useEffect(() => {
    const stored = storedLine(store.read(LINE_KEY), now());
    void Promise.resolve().then(() => {
      setLine(stored);
      setGone(false);
    });
    api.get<PremiumStatus>("/premium/status").then(
      (status) => {
        store.write(LINE_KEY, lineState(status));
        if (!storedLine(lineState(status), now())) setGone(true);
      },
      () => undefined,
    );
  }, [pathname]);

  if (!line) return null;
  return (
    <div className="update-line" role="status" data-testid="premium-line" style={gone ? { visibility: "hidden" } : undefined}>
      <strong>{line}</strong>
      <Link className="btn sm" href="/premium">
        Premium
      </Link>
    </div>
  );
}
