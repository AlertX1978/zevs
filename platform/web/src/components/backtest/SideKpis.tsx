"use client";

// Patch D14: the All / Long / Short KPI table of a backtest result.

import type { BacktestResult } from "@/lib/types";
import { KPI_ROWS, SIDES, SIDE_CURVE_HELP, SIDE_FUNDING_HELP, SIDE_LABEL, resolveBySide } from "@/lib/sidekpis";
import { fmtNum } from "@/lib/format";
import { Alert, InfoTip } from "../ui";

export function SideKpiTable({ result }: { result: Pick<BacktestResult, "by_side" | "trades" | "summary"> }) {
  const { by, source } = resolveBySide(result);
  const afterFunding = result.summary.figures_after_funding === true;
  if (!by) {
    return (
      <div data-testid="side-kpis-unavailable">
        <Alert kind="info">Long / Short KPIs are not available for this result — re-run the backtest to get them.</Alert>
      </div>
    );
  }
  return (
    <div className="col gap-12" data-testid="side-kpis" data-source={source}>
      <div className="row" style={{ fontWeight: 600 }}>
        <span>KPIs by side</span>
        <InfoTip text={afterFunding ? `${SIDE_CURVE_HELP} ${SIDE_FUNDING_HELP}` : SIDE_CURVE_HELP} label="How the KPIs are defined" />
      </div>
      <div className="tbl-wrap">
        <table className="tbl side-kpis">
          <thead>
            <tr>
              <th>Metric</th>
              {SIDES.map((side) => (
                <th key={side} className="num">
                  {SIDE_LABEL[side]}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {KPI_ROWS.map((row) => (
              <tr key={row.key}>
                <td className="dim">{row.label}</td>
                {SIDES.map((side) => (
                  <td key={side} className={`num ${row.tone?.(by.stats[side]) ?? ""}`} data-kpi={row.key} data-side={side}>
                    {row.value(by.stats[side])}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="dim" style={{ margin: 0, fontSize: 11.5 }}>
        Realised at trade close, net of commissions{afterFunding ? " and funding" : ""}; a trade counts for the side it was opened on. Max / final equity and drawdown come from each column&apos;s own realised curve
        {by.mark_to_market ? ` (mark-to-market All: max equity ${fmtNum(by.mark_to_market.max_equity)}, final ${fmtNum(by.mark_to_market.final_equity)}, max drawdown ${fmtNum(by.mark_to_market.max_drawdown)} / ${fmtNum(by.mark_to_market.max_drawdown_pct)}%, as in the cards above)` : ""}.
        {source === "computed" && " Computed in the browser from the stored trades: this result was stored before per-side KPIs existed."}
      </p>
    </div>
  );
}
