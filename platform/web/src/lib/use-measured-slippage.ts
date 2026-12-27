// Patch D76 (from Patch D65): the slippage measured from the live trades of a coin (a stored setting) opens the three
// slippage fields of a Realistic backtest or run, until the user types his own. The Backtest
// form uses THIS hook.
import { useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { seg } from "@/lib/ids";
import { textsOf, type StoredSlippage } from "@/lib/comparison";
import { DEFAULT_SLIPPAGE_TEXTS, type SlippageTexts } from "@/lib/realistic";

/**
 * Looks up `GET /slippage/{coin}` when the coin changes (and `enabled`). Calls `fill` with the coin's numbers, or the
 * defaults when it has none, unless `touched()` says the user already typed (or the settings were copied from a run).
 * Returns the stored setting (for the "measured" note) or null.
 */
export function useMeasuredSlippage(instrument: string, enabled: boolean, touched: () => boolean, fill: (texts: SlippageTexts) => void): StoredSlippage | null {
  const [measured, setMeasured] = useState<StoredSlippage | null>(null);
  // the latest callbacks without making the lookup run again every render
  const latest = useRef({ touched, fill });
  useEffect(() => {
    latest.current = { touched, fill };
  });
  useEffect(() => {
    if (!instrument || !enabled) return;
    let live = true;
    api.get<{ setting: StoredSlippage | null }>(`/slippage/${seg(instrument)}`).then(
      (r) => {
        if (!live) return;
        setMeasured(r.setting);
        if (!latest.current.touched()) latest.current.fill(r.setting ? textsOf(r.setting) : DEFAULT_SLIPPAGE_TEXTS);
      },
      () => {
        if (live) setMeasured(null);
      },
    );
    return () => {
      live = false;
    };
  }, [instrument, enabled]);
  return measured;
}
