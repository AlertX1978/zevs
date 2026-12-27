"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  CandlestickSeries,
  HistogramSeries,
  LineSeries,
  LineStyle,
  createChart,
  createSeriesMarkers,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type ISeriesMarkersPluginApi,
  type Time,
  type UTCTimestamp,
} from "lightweight-charts";
import { ApiError, isAbort } from "@/lib/api";
import { fetchKlines, fetchLive, loadHistory } from "@/lib/candle-fetch";
import { formingCandle, formingSeriesOp, periodStart, sameCandle, shouldPromote, type FormingBases } from "@/lib/candle-forming";
import { CANDLE_INTERVALS, MAX_CANDLES, applyLive, candlesFrom, mergeCandles, pricePrecision, pushCandle, volumeColor, type Candle } from "@/lib/candles";
import { chartOptions } from "@/components/charts";
import type { GhostData } from "@/lib/chart-forecast";
import { useMonitorNode } from "@/lib/monitor-node";

const C = { long: "#2ed3a0", short: "#ff5d73" };
const GHOST = "#a78bfa";
const VISIBLE_CANDLES = 150;
const RESET_SLACK = 500;
/** a promoted candle (3 m ... 1 d) is replaced by the real one fetched this long after its period ended */
const TAIL_REFRESH_MS = 6000;
/** a history whose gaps Bybit could not fill (budget used up, error) is asked once more after this long */
const FILL_RETRY_MS = 65_000;
/** fill statuses worth one retry */
const RETRY_STATUSES = new Set(["rate_limited", "error"]);
const ts = (t: number) => t as UTCTimestamp;
const candleData = (c: Candle) => ({ time: ts(c.t), open: c.o, high: c.h, low: c.l, close: c.c });
const volumeData = (c: Candle) => ({ time: ts(c.t), value: c.v, color: volumeColor(c) });
const formingVolumeData = (c: Candle) => ({ time: ts(c.t), value: c.v, color: c.c >= c.o ? "rgba(46,211,160,0.14)" : "rgba(255,93,115,0.14)" });

/**
 * Patch 4.2: a strategy's telemetry drawn over the candles: indicator lines on the price scale, entry / exit / signal
 * markers, and the live stop loss / take profit / trailing price lines. Times are chart candle open times (UTC s).
 */
export interface ChartOverlay {
  /** `hidden` (Patch D77): kept on the chart but not drawn, so a pane never disappears because its only line was switched off */
  lines: { key: string; label: string; color: string; hidden?: boolean; dash?: number; data: { time: number; value: number }[] }[];
  markers: { time: number; position: "aboveBar" | "belowBar"; shape: "arrowUp" | "arrowDown" | "circle" | "square"; color: string; text: string }[];
  levels: { id: string; price: number; color: string; title: string }[];
}

/**
 * Patch D77: a sub-pane under the price pane (the Indicators block): lines on a scale of their own, on the same time axis as the
 * candles. The pane exists while it has at least one line; `refs` are fixed reference lines (30 / 70 of the RSI) on the first line.
 */
export interface IndicatorPane {
  id: string;
  title: string;
  refs: number[];
  lines: { key: string; label: string; color: string; hidden?: boolean; dash?: number; precision: number; data: { time: number; value: number }[] }[];
}

interface PaneState {
  series: Map<string, ISeriesApi<"Line">>;
  refs: IPriceLine[];
}

interface OverlayState {
  lines: Map<string, ISeriesApi<"Line">>;
  markers: ISeriesMarkersPluginApi<Time> | null;
  levels: IPriceLine[];
}
const freshOverlay = (): OverlayState => ({ lines: new Map(), markers: null, levels: [] });

/** what the last finished load put on the chart (set from the async load only; live candles are derived at render) */
interface Loaded {
  key: string;
  count: number;
  lastT: number | null;
  note: string | null;
  /** candles of the history that came from Bybit (gap fill) */
  filled: number;
}

/**
 * Candlestick chart with volume of one instrument and interval (Monitor). It loads the stored history
 * (platform-api, not for the live-only 1-second series; gaps are filled on the server) and the dashboard's live
 * buffer once, then applies the candles that arrive over the monitor socket in place. `live` is the monitor store's
 * list per interval of this instrument (mutated in place, announced by `rev`). A new `epoch` (the socket
 * reconnected) reloads, so a gap while it was down is filled.
 *
 * Patch D22: the newest candle is a "forming" candle, folded from the live 1-second / 1-minute candles (see
 * `candle-forming.ts`) and drawn hollow on its own series, so a tick never touches the closed candles. The real
 * candle replaces it: over the socket (1 s ... 1 m) or, for 3 m ... 1 d, from the history fetched right after the period.
 */
export function CandleChart({
  instrumentId,
  interval,
  live,
  rev,
  epoch,
  height = 210,
  fill = false,
  volume: showVolume = true,
  overlay = null,
  ghost = null,
  feedOff = null,
  panes = null,
  minHeight,
  testId = "candle-chart",
  pageWheel = false,
}: {
  instrumentId: string;
  interval: string;
  live: Map<string, Candle[]> | undefined;
  rev: number;
  epoch: number;
  height?: number;
  /** take the height of the (flex) parent instead of `height` (a resizable Monitor panel) */
  fill?: boolean;
  /** show the volume histogram under the candles */
  volume?: boolean;
  /** Patch 4.2: strategy telemetry drawn over the candles (null: none) */
  overlay?: ChartOverlay | null;
  /** Patch 5.4: Kronos ghost candles after the last closed candle (null: none); drawn translucent, never mixed with the real candles */
  ghost?: GhostData | null;
  /** Patch D55: the words to show when the dashboard no longer follows a candle stream this chart is fed from (null: it is live) */
  feedOff?: string | null;
  /** Patch D77: sub-panes of indicator lines under the price pane (null: none) */
  panes?: IndicatorPane[] | null;
  /** Patch D77: with `fill`, the chart is never lower than this many pixels (its card scrolls when its cell is lower) */
  minHeight?: number;
  /** Patch D77: the test id of the chart (the Indicators block's chart is told apart from a chart block) */
  testId?: string;
  /** Patch D77: the mouse wheel over the chart scrolls the page (the chart is not zoomed by it); drag and pinch still work. Off for the chart blocks. */
  pageWheel?: boolean;
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const volumeRef = useRef<ISeriesApi<"Histogram"> | null>(null);
  const formingSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const formingVolumeRef = useRef<ISeriesApi<"Histogram"> | null>(null);
  const ghostRef = useRef<{ candles: ISeriesApi<"Candlestick">; upper: ISeriesApi<"Line">; lower: ISeriesApi<"Line"> } | null>(null);
  const ghostShownRef = useRef("");
  const liveRef = useRef(live);
  const lastTRef = useRef<number | null>(null);
  const dataRef = useRef<Candle[]>([]); // what the chart shows (bounded)
  const basesRef = useRef<FormingBases>({ s1: [], m1: [] }); // the inputs of the forming candle
  const formingRef = useRef<Candle | null>(null); // what the forming series shows
  const tailTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const retryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const loadKey = `${instrumentId}|${interval}|${epoch}`;
  const loadKeyRef = useRef(loadKey);
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [formingState, setFormingState] = useState<{ key: string; candle: Candle | null; points: number } | null>(null);
  const volumeOnRef = useRef(showVolume);
  const overlayRef = useRef<OverlayState>(freshOverlay());
  const paneStateRef = useRef<Map<string, PaneState>>(new Map());
  const [pricePrec, setPricePrec] = useState<number | null>(null); // Patch D77: the candles' price precision, also used by the indicator lines on the price pane
  const [chartGen, setChartGen] = useState(0); // bumped when the chart is (re)created, so the overlay is drawn again
  useEffect(() => {
    liveRef.current = live;
  });

  // the chart itself: created once, kept sized to its box, disposed on unmount
  useEffect(() => {
    const el = hostRef.current;
    if (!el) return;
    const chart = createChart(el, { ...chartOptions(fill ? el.clientHeight || height : height), width: el.clientWidth });
    chart.applyOptions({ timeScale: { secondsVisible: true } });
    if (pageWheel) chart.applyOptions({ handleScroll: { mouseWheel: false }, handleScale: { mouseWheel: false } });
    const candles = chart.addSeries(CandlestickSeries, {
      upColor: C.long,
      downColor: C.short,
      borderUpColor: C.long,
      borderDownColor: C.short,
      wickUpColor: C.long,
      wickDownColor: C.short,
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
    });
    // the forming candle: hollow (translucent body, solid border), its own series, no price line of its own
    const forming = chart.addSeries(CandlestickSeries, {
      upColor: "rgba(46,211,160,0.12)",
      downColor: "rgba(255,93,115,0.12)",
      borderUpColor: C.long,
      borderDownColor: C.short,
      wickUpColor: C.long,
      wickDownColor: C.short,
      lastValueVisible: false,
      priceLineVisible: false,
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
    });
    // Patch 5.4: the Kronos ghost candles: a separate series, violet and translucent (a different look from every real candle), and the p10 / p90 band as two thin lines
    const ghostCandles = chart.addSeries(CandlestickSeries, {
      upColor: "rgba(167,139,250,0.22)",
      downColor: "rgba(167,139,250,0.08)",
      borderUpColor: GHOST,
      borderDownColor: GHOST,
      wickUpColor: GHOST,
      wickDownColor: GHOST,
      lastValueVisible: false,
      priceLineVisible: false,
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
    });
    const bandLine = () => chart.addSeries(LineSeries, { color: "rgba(167,139,250,0.55)", lineWidth: 1, lineStyle: LineStyle.Dotted, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false, title: "" });
    ghostRef.current = { candles: ghostCandles, upper: bandLine(), lower: bandLine() };
    ghostShownRef.current = "";
    const volume = chart.addSeries(HistogramSeries, { priceFormat: { type: "volume" }, priceScaleId: "vol", lastValueVisible: false, priceLineVisible: false, visible: volumeOnRef.current });
    const formingVolume = chart.addSeries(HistogramSeries, { priceFormat: { type: "volume" }, priceScaleId: "vol", lastValueVisible: false, priceLineVisible: false, visible: volumeOnRef.current });
    volume.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
    chartRef.current = chart;
    candleRef.current = candles;
    volumeRef.current = volume;
    formingSeriesRef.current = forming;
    formingVolumeRef.current = formingVolume;
    const ro = new ResizeObserver(() => chart.applyOptions(fill ? { width: el.clientWidth, height: el.clientHeight || height } : { width: el.clientWidth }));
    ro.observe(el);
    overlayRef.current = freshOverlay();
    paneStateRef.current = new Map();
    queueMicrotask(() => setChartGen((g) => g + 1));
    return () => {
      ro.disconnect();
      overlayRef.current = freshOverlay();
      paneStateRef.current = new Map();
      chart.remove();
      chartRef.current = null;
      candleRef.current = null;
      volumeRef.current = null;
      formingSeriesRef.current = null;
      formingVolumeRef.current = null;
      ghostRef.current = null;
      lastTRef.current = null;
      dataRef.current = [];
      formingRef.current = null;
    };
  }, [height, fill, pageWheel]);

  // Patch 4.2: the strategy overlay (indicator lines, markers, exit level lines), in place
  useEffect(() => {
    const chart = chartRef.current;
    const candles = candleRef.current;
    if (!chart || !candles) return;
    const st = overlayRef.current;
    const want = new Map((overlay?.lines ?? []).map((l) => [l.key, l]));
    for (const [key, series] of st.lines) {
      if (!want.has(key)) {
        chart.removeSeries(series);
        st.lines.delete(key);
      }
    }
    for (const [key, line] of want) {
      let series = st.lines.get(key);
      if (!series) {
        series = chart.addSeries(LineSeries, { color: line.color, lineWidth: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false, title: "" });
        st.lines.set(key, series);
      }
      series.applyOptions({ color: line.color, visible: !line.hidden, lineStyle: line.dash ?? LineStyle.Solid });
      // Patch D77: the indicator lines of the price pane show the candles' digits, not the library's default
      if (panes !== null && pricePrec !== null) series.applyOptions({ priceFormat: { type: "price", precision: pricePrec, minMove: 1 / 10 ** pricePrec } });
      series.setData(line.data.map((d) => ({ time: ts(d.time), value: d.value })));
    }
    const markers = (overlay?.markers ?? []).map((m) => ({ time: ts(m.time), position: m.position, shape: m.shape, color: m.color, text: m.text }));
    if (st.markers) st.markers.setMarkers(markers);
    else if (markers.length > 0) st.markers = createSeriesMarkers(candles, markers);
    for (const line of st.levels) candles.removePriceLine(line);
    st.levels = (overlay?.levels ?? []).map((lv) => candles.createPriceLine({ price: lv.price, color: lv.color, lineWidth: 1, lineStyle: LineStyle.Dashed, axisLabelVisible: true, title: lv.title }));
  }, [overlay, chartGen, panes, pricePrec]);

  // Patch D77: the sub-panes of the Indicators block, in place. A pane is a pane of the chart (one time axis, one crosshair); a line the user
  // hid stays on its pane (not visible), so no pane appears or goes away because of a click on the legend.
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || !candleRef.current) return;
    const st = paneStateRef.current;
    const want = (panes ?? []).filter((p) => p.lines.length > 0);
    const wanted = new Set(want.flatMap((p) => p.lines.map((l) => `${p.id}|${l.key}`)));
    for (const [paneId, ps] of st) {
      for (const [key, series] of ps.series) {
        if (wanted.has(`${paneId}|${key}`)) continue;
        chart.removeSeries(series);
        ps.series.delete(key);
      }
      if (ps.series.size === 0) st.delete(paneId);
    }
    want.forEach((pane, n) => {
      let ps = st.get(pane.id);
      if (!ps) {
        ps = { series: new Map(), refs: [] };
        st.set(pane.id, ps);
      }
      for (const line of pane.lines) {
        let series = ps.series.get(line.key);
        if (!series) {
          // panes are created in the order of `want` (earlier ones first), so this pane's index is its place in the list, below the price pane
          series = chart.addSeries(LineSeries, { color: line.color, lineWidth: 2, priceLineVisible: false, lastValueVisible: true, crosshairMarkerVisible: true, title: "" }, n + 1);
          ps.series.set(line.key, series);
        }
        series.applyOptions({ color: line.color, visible: !line.hidden, lineStyle: line.dash ?? LineStyle.Solid, priceFormat: { type: "price", precision: line.precision, minMove: 1 / 10 ** line.precision } });
        series.setData(line.data.map((d) => ({ time: ts(d.time), value: d.value })));
      }
      const first = pane.lines.length > 0 ? ps.series.get(pane.lines[0].key) : undefined;
      for (const r of ps.refs) {
        try {
          first?.removePriceLine(r);
        } catch {
          // the line belonged to a series that is gone (the strategy's graph changed): it went with it
        }
      }
      ps.refs = first ? pane.refs.map((price) => first.createPriceLine({ price, color: "#6b7685", lineWidth: 1, lineStyle: LineStyle.Dotted, axisLabelVisible: false, title: "" })) : [];
    });
    // the price pane takes the larger share of the height
    chart.panes().forEach((pane, i) => pane.setStretchFactor(i === 0 ? 3 : 1));
  }, [panes, chartGen]);

  // Patch 5.4: the Kronos ghost candles, in place. Real candles are never touched; with no ghost the series are empty.
  useEffect(() => {
    const g = ghostRef.current;
    const chart = chartRef.current;
    if (!g || !chart) return;
    const next = ghost && ghost.candles.length > 0 ? ghost : null;
    g.candles.setData((next?.candles ?? []).map((c) => ({ time: ts(c.time), open: c.open, high: c.high, low: c.low, close: c.close })));
    g.upper.setData((next?.band?.upper ?? []).map((p) => ({ time: ts(p.time), value: p.value })));
    g.lower.setData((next?.band?.lower ?? []).map((p) => ({ time: ts(p.time), value: p.value })));
    // make room for the ghost candles on the right when they first appear for this chart / load; a later forecast (the next bar)
    // is drawn in place and leaves the user's zoom and pan alone
    const part = `${loadKeyRef.current}|${loaded?.key ?? ""}`;
    const shown = next ? `${part}|${next.anchorT}:${next.candles.length}` : "";
    if (next && !ghostShownRef.current.startsWith(`${part}|`)) {
      const n = dataRef.current.length;
      if (n > 0) chart.timeScale().setVisibleLogicalRange({ from: Math.max(0, n - VISIBLE_CANDLES + next.candles.length), to: n + next.candles.length + 2 });
    }
    ghostShownRef.current = shown;
  }, [ghost, chartGen, loaded]);

  // volume on or off without reloading anything
  useEffect(() => {
    volumeOnRef.current = showVolume;
    volumeRef.current?.applyOptions({ visible: showVolume });
    formingVolumeRef.current?.applyOptions({ visible: showVolume });
  }, [showVolume]);

  /** show `next` as the forming candle (null: none), replacing what is shown; skips redundant redraws */
  function showForming(next: Candle | null) {
    const prev = formingRef.current;
    const op = formingSeriesOp(prev, next);
    if (op === "none") return;
    const series = formingSeriesRef.current;
    const vol = formingVolumeRef.current;
    if (!series || !vol) return;
    if (op === "update" && next) {
      series.update(candleData(next));
      vol.update(formingVolumeData(next));
    } else {
      // a new period (or none): exactly this one point, never an old hollow candle left behind
      series.setData(next ? [candleData(next)] : []);
      vol.setData(next ? [formingVolumeData(next)] : []);
    }
    formingRef.current = next;
    const key = loadKeyRef.current;
    const points = series.data().length; // what the forming series really holds: one point at most
    queueMicrotask(() => setFormingState((old) => (old && old.key === key && sameCandle(old.candle, next) && old.points === points ? old : { key, candle: next, points })));
  }

  /** a period ended and nobody streams its real candle: show the folded one as closed now, replace it by the real one soon */
  const promote = useCallback((prev: Candle) => {
    const candles = candleRef.current;
    const volume = volumeRef.current;
    if (!candles || !volume) return;
    candles.update(candleData(prev));
    volume.update(volumeData(prev));
    pushCandle(dataRef.current, prev, Number.MAX_SAFE_INTEGER);
    lastTRef.current = prev.t;
    queueMicrotask(() => setLoaded((old) => (old && old.key === loadKeyRef.current ? { ...old, count: old.count + 1, lastT: prev.t } : old)));
    const key = loadKeyRef.current;
    const id = interval;
    const instrument = instrumentId;
    if (tailTimerRef.current) clearTimeout(tailTimerRef.current);
    tailTimerRef.current = setTimeout(() => {
      void fetchKlines(instrument, id, { start: prev.t, limit: 5 })
        .then((res) => {
          if (loadKeyRef.current !== key) return;
          const series = candleRef.current;
          const vol = volumeRef.current;
          if (!series || !vol) return;
          for (const c of res.candles) {
            if (c.t < (lastTRef.current ?? 0)) continue; // a chart can only replace its last candle or append
            series.update(candleData(c));
            vol.update(volumeData(c));
            pushCandle(dataRef.current, c, Number.MAX_SAFE_INTEGER);
            if (c.t > (lastTRef.current ?? 0)) lastTRef.current = c.t;
          }
        })
        .catch(() => undefined); // the folded candle stays: it is a good approximation
    }, TAIL_REFRESH_MS);
  }, [interval, instrumentId]);

  // load: history + live buffer, merged with what the socket already delivered
  const node = useMonitorNode();
  useEffect(() => {
    const ctl = new AbortController();
    const meta = CANDLE_INTERVALS.find((i) => i.id === interval);
    const seconds = meta?.seconds ?? 60;
    loadKeyRef.current = loadKey;
    if (tailTimerRef.current) clearTimeout(tailTimerRef.current);
    tailTimerRef.current = null;
    if (retryTimerRef.current) clearTimeout(retryTimerRef.current);
    retryTimerRef.current = null;
    lastTRef.current = null; // live updates wait until this load has set the data
    dataRef.current = [];
    basesRef.current = { s1: [], m1: [] };
    formingRef.current = null;
    candleRef.current?.setData([]);
    volumeRef.current?.setData([]);
    formingSeriesRef.current?.setData([]);
    formingVolumeRef.current?.setData([]);
    void (async () => {
      const nowS = Math.floor(Date.now() / 1000);
      const seedStart = periodStart(nowS, seconds) - 60;
      const needMinutes = seconds >= 180;
      const none = Promise.resolve<Candle[]>([]);
      const [hist, buf, s1buf, m1buf, seed] = await Promise.allSettled([
        loadHistory(instrumentId, meta, ctl.signal),
        meta?.streamed ? fetchLive(instrumentId, interval, ctl.signal, node) : none,
        seconds > 1 ? fetchLive(instrumentId, "1-SECOND", ctl.signal, node) : none,
        needMinutes ? fetchLive(instrumentId, "1-MINUTE", ctl.signal, node) : none,
        // the minutes of the current period (a 1 d candle needs up to 1,440): what the forming candle is folded from
        needMinutes ? fetchKlines(instrumentId, "1-MINUTE", { start: seedStart, limit: Math.min(MAX_CANDLES, Math.ceil((nowS - seedStart) / 60) + 2) }, ctl.signal) : Promise.resolve(null),
      ]);
      if (ctl.signal.aborted) return;
      const notes: string[] = [];
      if (hist.status === "rejected" && !isAbort(hist.reason)) {
        const e = hist.reason;
        notes.push(e instanceof ApiError && e.code === "catalog_busy" ? "History is busy, showing live candles only." : "History unavailable, showing live candles only.");
      }
      const history = hist.status === "fulfilled" ? hist.value : null;
      if (history?.unsupported) notes.push("This size needs an updated platform API.");
      else if (history && (history.fillStatus === "partial" || history.fillStatus === "rate_limited" || history.fillStatus === "error") && history.missing > 0) {
        notes.push(`${history.missing} candle${history.missing === 1 ? "" : "s"} could not be filled from Bybit.`);
      }
      const data = mergeCandles(
        MAX_CANDLES,
        history?.candles ?? [],
        buf.status === "fulfilled" ? buf.value : [],
        meta?.streamed ? (liveRef.current?.get(interval) ?? []) : [],
      );
      basesRef.current = {
        s1: mergeCandles(MAX_CANDLES, s1buf.status === "fulfilled" ? s1buf.value : [], liveRef.current?.get("1-SECOND") ?? []),
        m1: mergeCandles(
          MAX_CANDLES,
          seed.status === "fulfilled" && seed.value ? seed.value.candles : [],
          m1buf.status === "fulfilled" ? m1buf.value : [],
          liveRef.current?.get("1-MINUTE") ?? [],
        ),
      };
      const candles = candleRef.current;
      const volume = volumeRef.current;
      const chart = chartRef.current;
      if (!candles || !volume || !chart) return;
      const precision = pricePrecision(data.length ? data : basesRef.current.m1.length ? basesRef.current.m1 : basesRef.current.s1);
      const priceFormat = { type: "price" as const, precision, minMove: 1 / 10 ** precision };
      candles.applyOptions({ priceFormat });
      setPricePrec(precision);
      formingSeriesRef.current?.applyOptions({ priceFormat });
      chart.applyOptions({ timeScale: { secondsVisible: seconds < 60 } });
      candles.setData(data.map(candleData));
      volume.setData(data.map(volumeData));
      if (data.length > VISIBLE_CANDLES) chart.timeScale().setVisibleLogicalRange({ from: data.length - VISIBLE_CANDLES, to: data.length + 3 });
      else chart.timeScale().fitContent();
      lastTRef.current = data.length ? data[data.length - 1].t : 0;
      dataRef.current = data.slice();
      showForming(formingCandle(seconds, basesRef.current, lastTRef.current || null));
      setLoaded({ key: loadKey, count: data.length, lastT: data.length ? data[data.length - 1].t : null, note: notes[0] ?? null, filled: history?.filled ?? 0 });
      // the gap could not be filled for now (budget / error): ask once more later, silently, only while this load is current
      if (history && history.missing > 0 && RETRY_STATUSES.has(history.fillStatus)) {
        retryTimerRef.current = setTimeout(() => {
          retryTimerRef.current = null;
          void loadHistory(instrumentId, meta)
            .then((again) => {
              if (loadKeyRef.current !== loadKey) return;
              const series = candleRef.current;
              const vol = volumeRef.current;
              if (!series || !vol) return;
              const merged = mergeCandles(MAX_CANDLES, again.candles, dataRef.current); // what the chart has (live) wins
              series.setData(merged.map(candleData));
              vol.setData(merged.map(volumeData));
              dataRef.current = merged;
              const last = merged.length ? merged[merged.length - 1].t : null;
              lastTRef.current = last ?? 0;
              const note = again.missing > 0 ? `${again.missing} candle${again.missing === 1 ? "" : "s"} could not be filled from Bybit.` : null;
              setLoaded((old) => (old && old.key === loadKey ? { ...old, count: merged.length, lastT: last, note, filled: again.filled } : old));
            })
            .catch(() => undefined); // no retry loop: the caption stays
        }, FILL_RETRY_MS);
      }
    })();
    return () => {
      ctl.abort();
      if (tailTimerRef.current) clearTimeout(tailTimerRef.current);
      tailTimerRef.current = null;
      if (retryTimerRef.current) clearTimeout(retryTimerRef.current);
      retryTimerRef.current = null;
    };
  }, [loadKey, instrumentId, interval, node]);

  // live: candles that closed since the last applied one, in place; then the forming candle
  useEffect(() => {
    const lastT = lastTRef.current;
    const candles = candleRef.current;
    const volume = volumeRef.current;
    if (lastT === null || !candles || !volume) return;
    const meta = CANDLE_INTERVALS.find((i) => i.id === interval);
    const seconds = meta?.seconds ?? 60;
    const liveMap = liveRef.current;
    const list = meta?.streamed ? liveMap?.get(interval) : undefined;
    if (list && list.length > 0) {
      const fresh = candlesFrom(list, lastT);
      if (fresh.length > 0) {
        for (const c of fresh) {
          if (c.t < (lastTRef.current ?? 0)) continue;
          candles.update(candleData(c));
          volume.update(volumeData(c));
          lastTRef.current = c.t;
        }
        const last = lastTRef.current ?? lastT;
        const trimmed = applyLive(dataRef.current, fresh, MAX_CANDLES, RESET_SLACK);
        if (trimmed) {
          // a long-running 1-second chart: rebuild from the bounded data (history included) so the chart's memory stays bounded
          candles.setData(dataRef.current.map(candleData));
          volume.setData(dataRef.current.map(volumeData));
          const n = dataRef.current.length;
          queueMicrotask(() => setLoaded((prev) => (prev ? { ...prev, count: n, lastT: last } : prev)));
        }
      }
    }
    // the inputs of the forming candle: whatever the socket delivered since
    if (seconds > 1) {
      const bases = basesRef.current;
      for (const [name, id] of [["s1", "1-SECOND"], ["m1", "1-MINUTE"]] as const) {
        const src = liveMap?.get(id);
        if (!src || src.length === 0) continue;
        const target = bases[name];
        const from = target.length ? target[target.length - 1].t : 0;
        for (const c of candlesFrom(src, from)) pushCandle(target, c);
      }
      const prev = formingRef.current;
      const next = formingCandle(seconds, bases, lastTRef.current || null);
      if (prev && meta && shouldPromote(prev, next, meta.streamed, lastTRef.current)) promote(prev);
      showForming(next);
    }
  }, [rev, interval, promote]);

  // the caption and data-* attributes: the loaded state plus the live candles newer than it
  const base = loaded && loaded.key === loadKey ? loaded : null;
  const list = live?.get(interval);
  const fresh = base && list && CANDLE_INTERVALS.find((i) => i.id === interval)?.streamed ? candlesFrom(list, (base.lastT ?? 0) + 1) : [];
  const count = base ? base.count + fresh.length : 0;
  const lastT = fresh.length ? fresh[fresh.length - 1].t : (base?.lastT ?? null);
  const forming = formingState && formingState.key === loadKey ? formingState.candle : null;
  const status = !base ? "loading" : count > 0 || forming ? "ready" : "empty";

  const caption =
    status === "loading"
      ? "Loading candles…"
      : status === "empty"
        ? interval === "1-SECOND"
          ? "Waiting for the first 1-second candle…"
          : "No candles stored for this interval yet."
        : `${count.toLocaleString("en-US")} candles`;
  return (
    <div className={fill ? "chart-fill" : undefined} style={fill && minHeight ? { minHeight: minHeight + 22 } : undefined}>
      <div
        ref={hostRef}
        className={fill ? "chart-box chart-grow" : "chart-box"}
        style={fill ? (minHeight ? { minHeight } : undefined) : { height }}
        role="img"
        aria-label={`${instrumentId} ${interval} candles (UTC)`}
        data-testid={testId}
        data-status={status}
        data-interval={interval}
        data-volume={showVolume ? "on" : "off"}
        data-count={count}
        data-last-t={lastT ?? ""}
        data-filled={base?.filled ?? 0}
        data-forming={forming ? "on" : "off"}
        data-forming-t={forming?.t ?? ""}
        data-forming-o={forming?.o ?? ""}
        data-forming-h={forming?.h ?? ""}
        data-forming-l={forming?.l ?? ""}
        data-forming-c={forming?.c ?? ""}
        data-forming-points={formingState && formingState.key === loadKey ? formingState.points : 0}
        data-ghost={ghost && ghost.candles.length > 0 ? "on" : "off"}
        data-ghost-count={ghost?.candles.length ?? 0}
        data-ghost-anchor-t={ghost?.anchorT ?? ""}
        data-ghost-first-t={ghost?.candles[0]?.time ?? ""}
        data-ghost-last-t={ghost?.candles.length ? ghost.candles[ghost.candles.length - 1].time : ""}
        data-ghost-band={ghost?.band ? "on" : "off"}
        data-ghost-close={ghost?.candles.length ? ghost.candles[ghost.candles.length - 1].close : ""}
        data-feed={feedOff ? "off" : "live"}
        data-overlay-lines={overlay?.lines.filter((l) => !l.hidden).map((l) => l.key).join(",") ?? ""}
        data-pane-count={(panes ?? []).filter((p) => p.lines.length > 0).length}
        data-pane-lines={(panes ?? []).filter((p) => p.lines.length > 0).map((p) => `${p.id}=${p.lines.filter((l) => !l.hidden).map((l) => l.key).join(",")}`).join(";")}
        data-pane-points={(panes ?? []).reduce((n, p) => n + p.lines.reduce((m, l) => m + l.data.length, 0), 0)}
        data-overlay-points={overlay?.lines.reduce((n, l) => n + l.data.length, 0) ?? 0}
        data-overlay-markers={overlay?.markers.length ?? 0}
        data-overlay-levels={overlay?.levels.map((l) => `${l.id}:${l.price}`).join(",") ?? ""}
      />
      <div className="dim mono" style={{ fontSize: 11, marginTop: 2 }} data-testid={testId === "candle-chart" ? "candle-status" : `${testId}-status`}>
        {caption}
        {base?.note ? ` · ${base.note}` : ""}
        {feedOff && (
          <span data-testid="candle-feed-off" style={{ color: "var(--amber-hi)" }}>
            {" · "}
            {feedOff}
          </span>
        )}
        {forming && (
          <span data-testid="candle-forming" title="The newest candle is still forming: it is built from the live 1-second / 1-minute candles and replaced by the real candle when it closes">
            {" · "}
            <span style={{ color: "var(--amber-hi)" }}>● live</span> {forming.c}
          </span>
        )}
      </div>
    </div>
  );
}
