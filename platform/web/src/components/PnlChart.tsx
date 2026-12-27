"use client";

import { useEffect, useRef } from "react";
import { LineSeries, createChart, type IChartApi, type ISeriesApi } from "lightweight-charts";
import { chartOptions } from "@/components/charts";
import { chartData } from "@/components/CurveChart";
import type { NamedCurve } from "@/lib/strategy-pnl";

/** Distinct, theme-neutral line colours; a curve keeps its colour while the list keeps its order. */
export const CURVE_COLORS = ["#5eaaff", "#f5b83d", "#4ad6a0", "#c58bff", "#ff8e5e", "#59d4e8", "#ff7ab6", "#a6e05a"];
export const curveColor = (i: number): string => CURVE_COLORS[i % CURVE_COLORS.length];

/**
 * Several P&L curves (Patch 4.4) on one chart: realized + unrealized P&L of each strategy over time, from 0, in the
 * account currency. Same chart library and theme as the equity curves. The legend names every line.
 */
export function PnlChart({ curves, currency, height = 190, testId }: { curves: NamedCurve[]; currency: string | null; height?: number; testId?: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const lines = useRef(new Map<string, ISeriesApi<"Line">>());
  const fitted = useRef(false);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const chart = createChart(el, { ...chartOptions(height), width: el.clientWidth });
    chart.applyOptions({ timeScale: { secondsVisible: true } });
    chartRef.current = chart;
    const map = lines.current;
    const ro = new ResizeObserver(() => chart.applyOptions({ width: el.clientWidth }));
    ro.observe(el);
    return () => {
      ro.disconnect();
      chart.remove();
      chartRef.current = null;
      map.clear();
      fitted.current = false;
    };
  }, [height]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    const wanted = new Set(curves.map((c) => c.key));
    for (const [key, series] of lines.current) {
      if (!wanted.has(key)) {
        chart.removeSeries(series);
        lines.current.delete(key);
      }
    }
    curves.forEach((c, i) => {
      let series = lines.current.get(c.key);
      if (!series) {
        series = chart.addSeries(LineSeries, { color: curveColor(i), lineWidth: 2, priceLineVisible: false, lastValueVisible: true, title: "", priceFormat: { type: "price", precision: 2, minMove: 0.01 } });
        lines.current.set(c.key, series);
      } else {
        series.applyOptions({ color: curveColor(i) });
      }
      series.setData(chartData(c.points));
    });
    if (!fitted.current && curves.some((c) => c.points.length > 1)) {
      chart.timeScale().fitContent();
      fitted.current = true;
    }
  }, [curves]);

  const total = curves.reduce((n, c) => n + c.points.length, 0);
  return (
    <div>
      <div ref={ref} className="chart-box" style={{ height }} role="img" aria-label={`Strategy P&L curves${currency ? ` (${currency})` : ""}`} data-testid={testId} data-points={total} data-curves={curves.map((c) => c.key).join("|")} />
      <div className="row wrap" style={{ gap: 14, marginTop: 6, fontSize: 12 }} data-testid={testId ? `${testId}-legend` : undefined}>
        {curves.map((c, i) => (
          <span key={c.key} data-testid="pnl-curve-legend" data-key={c.key}>
            <span style={{ display: "inline-block", width: 10, height: 10, borderRadius: 2, background: curveColor(i), marginRight: 6 }} aria-hidden="true" />
            {c.label}
          </span>
        ))}
      </div>
    </div>
  );
}
