"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import {
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  LineStyle,
  LineType,
  createChart,
  createSeriesMarkers,
  type DeepPartial,
  type ChartOptions,
  type IChartApi,
  type ISeriesApi,
  type SeriesMarker,
  type UTCTimestamp,
} from "lightweight-charts";
import { SIDE_CURVE_HELP, alignToGrid, drawdownPct } from "@/lib/sidekpis";
import type { Bar, EquityPoint, Side, TradeMarker } from "@/lib/types";
import { InfoTip } from "./ui";

const C = {
  text: "#77818f",
  grid: "#161c23",
  border: "#222932",
  long: "#2ed3a0",
  short: "#ff5d73",
  amber: "#f7a823",
  info: "#5eaaff",
};

export const chartOptions = (height: number): DeepPartial<ChartOptions> => ({
  height,
  autoSize: false,
  layout: {
    background: { type: ColorType.Solid, color: "transparent" },
    textColor: C.text,
    fontFamily: '"IBM Plex Mono", ui-monospace, monospace',
    fontSize: 11,
    panes: { separatorColor: "#2e3743", separatorHoverColor: "#3b4757" },
  },
  grid: { vertLines: { color: C.grid }, horzLines: { color: C.grid } },
  rightPriceScale: { borderColor: C.border },
  timeScale: { borderColor: C.border, timeVisible: true, secondsVisible: false },
  crosshair: { mode: CrosshairMode.Normal },
  localization: { locale: "en-US" },
});

/** Create a chart in `ref`, keep it sized to its container, dispose on unmount. */
function useChartHost(height: number, build: (chart: IChartApi) => void, deps: unknown[], fill = false) {
  const ref = useRef<HTMLDivElement>(null);
  const buildRef = useRef(build);
  useEffect(() => {
    buildRef.current = build;
  });
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    // `fill`: the box takes the height of its (flex) parent, e.g. a resizable Monitor panel
    const chart = createChart(el, { ...chartOptions(fill ? el.clientHeight || height : height), width: el.clientWidth });
    buildRef.current(chart);
    const ro = new ResizeObserver(() => chart.applyOptions(fill ? { width: el.clientWidth, height: el.clientHeight || height } : { width: el.clientWidth }));
    ro.observe(el);
    return () => {
      ro.disconnect();
      chart.remove();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [height, fill, ...deps]);
  return ref;
}

const ts = (t: number) => t as UTCTimestamp;

const upSorted = (points: EquityPoint[]) => {
  const data: { time: UTCTimestamp; value: number }[] = [];
  for (const p of points) if (data.length === 0 || p.t > data[data.length - 1].time) data.push({ time: ts(p.t), value: p.v });
  return data;
};

/** Patch D14: the curves of the equity chart. Blue / violet / teal / orange stay distinguishable with the common colour-vision deficiencies. */
export const EQUITY_LINES: { key: "mtm" | Side; label: string; color: string; dashed?: boolean; stepped?: boolean }[] = [
  { key: "mtm", label: "Equity (All, mark-to-market)", color: C.info },
  { key: "all", label: "Equity (All, realised)", color: "#b78cff", dashed: true, stepped: true },
  { key: "long", label: "Equity Longs", color: "#2ed3a0", stepped: true },
  { key: "short", label: "Equity Shorts", color: "#ff8a3d", stepped: true },
];

/**
 * Equity chart with a drawdown pane below. "Equity (All, mark-to-market)" is the mark-to-market `equity` series; with
 * `sides` the realised-at-close curves of All / Longs / Shorts are added. Clicking a legend entry hides
 * or shows that curve in both panes.
 */
export function EquityChart({
  equity,
  startingBalance,
  sides,
  height = 380,
}: {
  equity: EquityPoint[];
  startingBalance: number;
  sides?: Record<Side, EquityPoint[]> | null;
  height?: number;
}) {
  const lines = useMemo(
    () =>
      EQUITY_LINES.flatMap((l) => {
        const raw = l.key === "mtm" ? equity : sides?.[l.key];
        // the realised curves are sampled onto the equity timestamps: the chart spaces the union of all series' times
        // evenly, so extra times (trade closes, period start) would warp the mark-to-market line
        const points = raw && l.key !== "mtm" && equity.length > 0 ? alignToGrid(raw, equity.map((p) => p.t)) : raw;
        return points ? [{ ...l, points }] : [];
      }),
    [equity, sides],
  );
  const [hidden, setHidden] = useState<ReadonlySet<string>>(new Set());
  const hiddenRef = useRef(hidden);
  const seriesRef = useRef<Map<string, ISeriesApi<"Line">[]>>(new Map());
  const ref = useChartHost(
    height,
    (chart) => {
      const made = new Map<string, ISeriesApi<"Line">[]>();
      for (const l of lines) {
        const style = {
          color: l.color,
          lineStyle: l.dashed ? LineStyle.Dashed : LineStyle.Solid,
          lineType: l.stepped ? LineType.WithSteps : LineType.Simple,
          visible: !hiddenRef.current.has(l.key),
          priceLineVisible: false,
        } as const;
        const eq = chart.addSeries(
          LineSeries,
          { ...style, lineWidth: 2, priceFormat: { type: "price", precision: 2, minMove: 0.01 }, title: l.key === "mtm" ? "equity" : "" },
          0,
        );
        eq.setData(upSorted(l.points));
        if (l.key === "mtm") eq.createPriceLine({ price: startingBalance, color: C.text, lineWidth: 1, lineStyle: LineStyle.Dotted, axisLabelVisible: true, title: "start" });
        const dd = chart.addSeries(
          LineSeries,
          { ...style, lineWidth: 1, priceFormat: { type: "custom", formatter: (v: number) => `${v.toFixed(2)}%`, minMove: 0.01 }, title: l.key === "mtm" ? "drawdown" : "" },
          1,
        );
        dd.setData(upSorted(drawdownPct(l.points).map((p) => ({ t: p.t, v: p.v }))));
        made.set(l.key, [eq, dd]);
      }
      seriesRef.current = made;
      chart.panes()[0]?.setStretchFactor(3);
      chart.panes()[1]?.setStretchFactor(1);
      chart.timeScale().fitContent();
    },
    [lines, startingBalance],
  );
  useEffect(() => {
    hiddenRef.current = hidden;
    for (const [key, series] of seriesRef.current) for (const s of series) s.applyOptions({ visible: !hidden.has(key) });
  }, [hidden]);
  const toggle = (key: string) =>
    setHidden((cur) => {
      const n = new Set(cur);
      if (n.has(key)) n.delete(key);
      else n.add(key);
      return n;
    });
  return (
    <div data-testid="equity-chart" data-series={lines.map((l) => l.key).join(",")} data-counts={lines.map((l) => upSorted(l.points).length).join(",")} data-hidden={[...hidden].sort().join(",")}>
      <div className="eq-legend" role="group" aria-label="Equity and drawdown curves">
        {lines.map((l) => (
          <button key={l.key} type="button" className="eq-legend-btn" style={{ color: l.color }} aria-pressed={!hidden.has(l.key)} data-testid={`legend-${l.key}`} onClick={() => toggle(l.key)}>
            <span className={`eq-legend-swatch${l.dashed ? " dashed" : ""}`} aria-hidden="true" />
            <span style={{ color: "var(--fg-1)" }}>{l.label}</span>
          </button>
        ))}
        {sides && <InfoTip text={SIDE_CURVE_HELP} label="How the curves are defined" align="end" />}
      </div>
      <div ref={ref} className="chart-box" style={{ height }} aria-label="Equity curves and drawdown (UTC)" role="img" />
    </div>
  );
}

/** Binary search: latest bar open time <= t. */
function snapTime(times: number[], t: number): number | null {
  let lo = 0;
  let hi = times.length - 1;
  let ans = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (times[mid] <= t) {
      ans = mid;
      lo = mid + 1;
    } else hi = mid - 1;
  }
  return ans >= 0 ? times[ans] : null;
}

export function PriceChart({
  bars,
  markers,
  focusTime,
  height = 460,
}: {
  bars: Bar[];
  markers: TradeMarker[];
  focusTime?: { t: number; nonce: number } | null;
  height?: number;
}) {
  const chartRef = useRef<IChartApi | null>(null);
  const barTimes = useMemo(() => bars.map((b) => b.t), [bars]);
  const ref = useChartHost(
    height,
    (chart) => {
      chartRef.current = chart;
      const candles = chart.addSeries(CandlestickSeries, {
        upColor: C.long,
        downColor: C.short,
        borderUpColor: C.long,
        borderDownColor: C.short,
        wickUpColor: C.long,
        wickDownColor: C.short,
        priceFormat: { type: "price", precision: 2, minMove: 0.01 },
      });
      const cd: { time: UTCTimestamp; open: number; high: number; low: number; close: number }[] = [];
      const vd: { time: UTCTimestamp; value: number; color: string }[] = [];
      for (const b of bars) {
        if (cd.length && b.t <= cd[cd.length - 1].time) continue;
        cd.push({ time: ts(b.t), open: b.o, high: b.h, low: b.l, close: b.c });
        vd.push({ time: ts(b.t), value: b.v, color: b.c >= b.o ? "rgba(46,211,160,0.28)" : "rgba(255,93,115,0.28)" });
      }
      candles.setData(cd);
      const vol = chart.addSeries(HistogramSeries, { priceFormat: { type: "volume" }, priceScaleId: "vol", lastValueVisible: false, priceLineVisible: false });
      vol.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
      vol.setData(vd);

      const mk: SeriesMarker<UTCTimestamp>[] = [];
      const labels = markers.length <= 300; // thousands of labels would be unreadable
      for (const m of markers) {
        const t = snapTime(barTimes, m.time);
        if (t === null) continue;
        const buy = m.side === "BUY";
        if (m.kind === "entry") {
          mk.push({
            time: ts(t),
            position: buy ? "belowBar" : "aboveBar",
            shape: buy ? "arrowUp" : "arrowDown",
            color: buy ? C.long : C.short,
            text: labels ? (buy ? "L" : "S") : undefined,
          });
        } else {
          const pnl = m.pnl;
          mk.push({
            time: ts(t),
            position: buy ? "belowBar" : "aboveBar",
            shape: "circle",
            color: pnl === undefined || pnl === null ? C.amber : pnl >= 0 ? C.long : C.short,
            text: !labels ? undefined : pnl === undefined || pnl === null ? "x" : pnl >= 0 ? `+${pnl.toFixed(1)}` : pnl.toFixed(1),
          });
        }
      }
      mk.sort((a, b) => (a.time as number) - (b.time as number));
      createSeriesMarkers(candles as ISeriesApi<"Candlestick">, mk);
      chart.timeScale().fitContent();
    },
    [bars, markers, barTimes],
  );

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || !focusTime || barTimes.length === 0) return;
    const step = barTimes.length > 1 ? (barTimes[barTimes.length - 1] - barTimes[0]) / (barTimes.length - 1) : 60;
    chart.timeScale().setVisibleRange({ from: ts(focusTime.t - step * 40), to: ts(focusTime.t + step * 40) });
  }, [focusTime, barTimes]);

  return <div ref={ref} className="chart-box" style={{ height }} aria-label="Price chart with trade markers (UTC)" role="img" />;
}

export interface CompareSeries {
  label: string;
  color: string;
  equity: EquityPoint[];
  startingBalance: number;
}

/** Overlay of several runs as return % since start. */
export function CompareChart({ runs, height = 340 }: { runs: CompareSeries[]; height?: number }) {
  const ref = useChartHost(
    height,
    (chart) => {
      for (const r of runs) {
        const s = chart.addSeries(LineSeries, {
          color: r.color,
          lineWidth: 2,
          title: r.label,
          priceFormat: { type: "custom", formatter: (v: number) => `${v.toFixed(2)}%`, minMove: 0.01 },
        });
        const data: { time: UTCTimestamp; value: number }[] = [];
        for (const p of r.equity) {
          if (data.length && p.t <= data[data.length - 1].time) continue;
          data.push({ time: ts(p.t), value: (p.v / r.startingBalance - 1) * 100 });
        }
        s.setData(data);
      }
      chart.timeScale().fitContent();
    },
    [runs],
  );
  return <div ref={ref} className="chart-box" style={{ height }} aria-label="Equity comparison (return %)" role="img" />;
}

/** Streaming line chart of one instrument's mid price (monitor). Points are [epoch s, value]. */
export function LiveChart({ points, rev, resetKey, height = 150, fill = false }: { points: [number, number][]; rev: number; resetKey: string; height?: number; fill?: boolean }) {
  const seriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const lastRef = useRef<number>(0);
  const pointsRef = useRef(points);
  useEffect(() => {
    pointsRef.current = points;
  });
  const ref = useChartHost(
    height,
    (chart) => {
      chartRef.current = chart;
      chart.applyOptions({ timeScale: { secondsVisible: true } });
      const s = chart.addSeries(LineSeries, { color: C.info, lineWidth: 2, priceLineVisible: true });
      seriesRef.current = s;
      const data: { time: UTCTimestamp; value: number }[] = [];
      for (const [t, v] of pointsRef.current) if (data.length === 0 || t > data[data.length - 1].time) data.push({ time: ts(t), value: v });
      s.setData(data);
      lastRef.current = data.length ? data[data.length - 1].time : 0;
      chart.timeScale().scrollToRealTime();
    },
    [resetKey],
    fill,
  );
  useEffect(() => {
    const s = seriesRef.current;
    if (!s) return;
    for (const [t, v] of pointsRef.current) {
      if (t < lastRef.current) continue;
      s.update({ time: ts(t), value: v });
      lastRef.current = t;
    }
  }, [rev]);
  return fill ? <div ref={ref} className="chart-box chart-grow" /> : <div ref={ref} className="chart-box" style={{ height }} />;
}
