"use client";

import { useEffect, useRef } from "react";
import { BaselineSeries, LineSeries, createChart, type IChartApi, type ISeriesApi, type UTCTimestamp } from "lightweight-charts";
import { chartOptions } from "@/components/charts";

const INFO = "#5eaaff";
const SHORT = "#ff5d73";

export type CurveKind = "equity" | "drawdown";

/** [epoch s, value] sorted and strictly increasing in whole seconds (the chart library needs that). */
export function chartData(points: [number, number][]): { time: UTCTimestamp; value: number }[] {
  const data: { time: UTCTimestamp; value: number }[] = [];
  for (const [t, v] of points) {
    const time = Math.floor(t) as UTCTimestamp;
    if (!Number.isFinite(v)) continue;
    if (data.length && time <= data[data.length - 1].time) {
      if (time === data[data.length - 1].time) data[data.length - 1] = { time, value: v };
      continue;
    }
    data.push({ time, value: v });
  }
  return data;
}

/**
 * A time series line (Patch D20): the running equity (a line) or the drawdown in % (a red area under zero).
 * Same chart library and theme as the Monitor's price charts. `points` are [epoch s, value].
 */
export function CurveChart({ points, kind, label, height = 190, testId }: { points: [number, number][]; kind: CurveKind; label: string; height?: number; testId?: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const seriesRef = useRef<ISeriesApi<"Line"> | ISeriesApi<"Baseline"> | null>(null);
  const fitted = useRef(false);
  const latest = useRef(points);
  useEffect(() => {
    latest.current = points;
  });

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const chart = createChart(el, { ...chartOptions(height), width: el.clientWidth });
    chart.applyOptions({ timeScale: { secondsVisible: true } });
    chartRef.current = chart;
    if (kind === "equity") {
      seriesRef.current = chart.addSeries(LineSeries, { color: INFO, lineWidth: 2, priceLineVisible: true, priceFormat: { type: "price", precision: 2, minMove: 0.01 } });
    } else {
      seriesRef.current = chart.addSeries(BaselineSeries, {
        baseValue: { type: "price", price: 0 },
        topLineColor: SHORT,
        topFillColor1: "rgba(255,93,115,0.0)",
        topFillColor2: "rgba(255,93,115,0.0)",
        bottomLineColor: SHORT,
        bottomFillColor1: "rgba(255,93,115,0.30)",
        bottomFillColor2: "rgba(255,93,115,0.05)",
        lineWidth: 2,
        priceLineVisible: false,
        priceFormat: { type: "custom", formatter: (v: number) => `${v.toFixed(2)}%`, minMove: 0.01 },
      });
    }
    fitted.current = false;
    const draw = () => {
      const s = seriesRef.current;
      if (!s) return;
      s.setData(chartData(latest.current));
      if (!fitted.current && latest.current.length > 1) {
        chart.timeScale().fitContent();
        fitted.current = true;
      }
    };
    draw();
    const ro = new ResizeObserver(() => chart.applyOptions({ width: el.clientWidth }));
    ro.observe(el);
    return () => {
      ro.disconnect();
      chart.remove();
      chartRef.current = null;
      seriesRef.current = null;
    };
  }, [kind, height]);

  useEffect(() => {
    const s = seriesRef.current;
    if (!s) return;
    s.setData(chartData(points));
    if (!fitted.current && points.length > 1) {
      chartRef.current?.timeScale().fitContent();
      fitted.current = true;
    }
  }, [points]);

  return <div ref={ref} className="chart-box" style={{ height }} role="img" aria-label={label} data-testid={testId} data-points={points.length} />;
}
