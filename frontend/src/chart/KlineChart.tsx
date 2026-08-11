import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  CandlestickSeries,
  ColorType,
  createChart,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  type IChartApi,
  type ISeriesApi,
  type Time,
} from "lightweight-charts";
import {
  fetchFundingRates,
  fetchKlines,
  fetchOpenInterestHistory,
} from "../api/client";
import { macd, rsi, sma } from "./indicators";
import { mergeOlderBars, toCandleData, toLineData } from "./chartData";
import { toChartTime } from "./timeUtils";
import type { Kline } from "../market/types";
import "./KlineChart.css";

const PERIODS = ["1m", "5m", "15m", "30m", "1h", "4h", "8h", "1d"] as const;
type Period = (typeof PERIODS)[number];

const INITIAL_LOAD = 300;
const PAGE_SIZE = 200;
/** 可视区间左端离数据起点还剩这么多根 bar 时,开始加载更早的历史——
 * 提前量是为了让加载在用户滑到底之前就完成,体感上是"无限"的。 */
const LOAD_MORE_THRESHOLD = 20;

const MA_PERIODS = [7, 25, 99] as const;
const MA_COLORS = ["#facc15", "#38bdf8", "#c084fc"];

interface CrosshairReading {
  time: string;
  open: number;
  high: number;
  low: number;
  close: number;
}

export function KlineChart({ exchange, symbol }: { exchange: string; symbol: string }) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const maSeriesRefs = useRef<ISeriesApi<"Line">[]>([]);
  const macdSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const signalSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const histogramSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);
  const rsiSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const fundingSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const oiSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);

  const [period, setPeriod] = useState<Period>("1h");
  const [showMA, setShowMA] = useState(true);
  const [showMACD, setShowMACD] = useState(false);
  const [showRSI, setShowRSI] = useState(false);
  const [bars, setBars] = useState<Kline[]>([]);
  const [reading, setReading] = useState<CrosshairReading | null>(null);
  const barsRef = useRef<Kline[]>([]);
  barsRef.current = bars;
  const loadingMoreRef = useRef(false);
  const hasMoreRef = useRef(true);

  // --- 初始加载:切换标的或周期时重置整条序列 ---
  const initialQuery = useQuery({
    queryKey: ["chart-klines", exchange, symbol, period],
    queryFn: () => fetchKlines(exchange, symbol, period, INITIAL_LOAD),
  });

  useEffect(() => {
    if (initialQuery.data === undefined) return;
    setBars(initialQuery.data);
    hasMoreRef.current = initialQuery.data.length >= INITIAL_LOAD;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 只在这批数据到达时同步一次
  }, [initialQuery.data]);

  const fundingQuery = useQuery({
    queryKey: ["chart-funding", exchange, symbol],
    queryFn: () => fetchFundingRates(exchange, symbol, INITIAL_LOAD),
  });
  const oiQuery = useQuery({
    queryKey: ["chart-oi", exchange, symbol],
    queryFn: () => fetchOpenInterestHistory(exchange, symbol, INITIAL_LOAD),
  });

  // --- 图表挂载:只在组件挂载时创建一次,标的/周期切换不重新创建 ---
  useEffect(() => {
    const container = containerRef.current;
    if (container === null) return;

    const chart = createChart(container, {
      layout: { background: { type: ColorType.Solid, color: "transparent" }, textColor: "#ccc" },
      grid: { vertLines: { color: "#222" }, horzLines: { color: "#222" } },
      crosshair: { mode: CrosshairMode.Normal },
      timeScale: { timeVisible: true, secondsVisible: false },
      autoSize: true,
    });
    chartRef.current = chart;

    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: "#4ade80", downColor: "#f87171", borderVisible: false,
      wickUpColor: "#4ade80", wickDownColor: "#f87171",
    });
    candleSeriesRef.current = candleSeries;

    maSeriesRefs.current = MA_PERIODS.map((p, i) =>
      chart.addSeries(LineSeries, {
        color: MA_COLORS[i], lineWidth: 1, title: `MA${p}`, priceLineVisible: false,
        crosshairMarkerVisible: false,
      }),
    );

    macdSeriesRef.current = chart.addSeries(
      LineSeries, { color: "#38bdf8", lineWidth: 1, title: "MACD", priceScaleId: "macd" }, 1,
    );
    signalSeriesRef.current = chart.addSeries(
      LineSeries, { color: "#f97316", lineWidth: 1, title: "Signal", priceScaleId: "macd" }, 1,
    );
    histogramSeriesRef.current = chart.addSeries(
      HistogramSeries, { color: "#666", priceScaleId: "macd" }, 1,
    );

    rsiSeriesRef.current = chart.addSeries(
      LineSeries, { color: "#c084fc", lineWidth: 1, title: "RSI", priceScaleId: "rsi" }, 2,
    );

    fundingSeriesRef.current = chart.addSeries(
      LineSeries,
      { color: "#facc15", lineWidth: 1, title: "资金费率", priceScaleId: "funding" },
      3,
    );
    oiSeriesRef.current = chart.addSeries(
      HistogramSeries, { color: "#4b5563", priceScaleId: "oi", title: "持仓量" }, 3,
    );

    chart.subscribeCrosshairMove((param) => {
      if (param.time === undefined) {
        setReading(null);
        return;
      }
      const data = param.seriesData.get(candleSeries) as
        | { open: number; high: number; low: number; close: number }
        | undefined;
      if (data === undefined) {
        setReading(null);
        return;
      }
      const bar = barsRef.current.find((b) => toChartTime(b.open_time) === param.time);
      setReading({
        time: bar?.open_time ?? String(param.time),
        open: data.open, high: data.high, low: data.low, close: data.close,
      });
    });

    chart.timeScale().subscribeVisibleLogicalRangeChange((range) => {
      if (range === null) return;
      if (range.from < LOAD_MORE_THRESHOLD && !loadingMoreRef.current && hasMoreRef.current) {
        void loadMoreHistory();
      }
    });

    return () => {
      chart.remove();
      chartRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 只在挂载时建一次,loadMoreHistory 通过闭包读最新 period/exchange/symbol
  }, []);

  // --- 周期切换时重置分页状态(不同周期的历史不可续接)---
  useEffect(() => {
    setBars([]);
    hasMoreRef.current = true;
  }, [exchange, symbol, period]);

  async function loadMoreHistory(): Promise<void> {
    const current = barsRef.current;
    if (current.length === 0) return;
    loadingMoreRef.current = true;
    try {
      const older = await fetchKlines(exchange, symbol, period, PAGE_SIZE, {
        end: current[0].open_time,
      });
      // 只拿到那一根重叠的边界点,说明再往前没有数据了。
      if (older.length <= 1) {
        hasMoreRef.current = false;
        return;
      }
      setBars((prev) => mergeOlderBars(prev, older));
    } finally {
      loadingMoreRef.current = false;
    }
  }

  // --- K 线数据变化:刷新蜡烛图与三项指标 ---
  const closes = useMemo(() => bars.map((b) => Number(b.close)), [bars]);

  useEffect(() => {
    // `chartData.ts` 的输出用的是普通 number 时间戳,故意不依赖
    // `lightweight-charts` 的品牌类型(`UTCTimestamp` 是 nominal type)——
    // 那样 chartData.ts 才能脱离图表库单独跑纯函数测试。这里是唯一需要
    // 把 number 断言成 `Time` 的地方,集中在图表组件内部,不扩散到别处。
    candleSeriesRef.current?.setData(
      toCandleData(bars).map((p) => ({ ...p, time: p.time as Time })),
    );
    maSeriesRefs.current.forEach((series, i) => {
      series.setData(
        toLineData(bars, sma(closes, MA_PERIODS[i])).map((p) => ({ ...p, time: p.time as Time })),
      );
    });
    const { macd: macdLine, signal, histogram } = macd(closes);
    macdSeriesRef.current?.setData(
      toLineData(bars, macdLine).map((p) => ({ ...p, time: p.time as Time })),
    );
    signalSeriesRef.current?.setData(
      toLineData(bars, signal).map((p) => ({ ...p, time: p.time as Time })),
    );
    histogramSeriesRef.current?.setData(
      toLineData(bars, histogram).map((p) => ({ ...p, time: p.time as Time })),
    );
    rsiSeriesRef.current?.setData(
      toLineData(bars, rsi(closes)).map((p) => ({ ...p, time: p.time as Time })),
    );
  }, [bars, closes]);

  useEffect(() => {
    if (fundingQuery.data === undefined) return;
    fundingSeriesRef.current?.setData(
      fundingQuery.data.map((f) => ({
        time: toChartTime(f.funding_time) as Time,
        value: Number(f.rate) * 100,
      })),
    );
  }, [fundingQuery.data]);

  useEffect(() => {
    if (oiQuery.data === undefined) return;
    oiSeriesRef.current?.setData(
      oiQuery.data.map((p) => ({ time: toChartTime(p.ts) as Time, value: Number(p.oi) })),
    );
  }, [oiQuery.data]);

  useEffect(() => {
    maSeriesRefs.current.forEach((s) => s.applyOptions({ visible: showMA }));
  }, [showMA]);
  useEffect(() => {
    macdSeriesRef.current?.applyOptions({ visible: showMACD });
    signalSeriesRef.current?.applyOptions({ visible: showMACD });
    histogramSeriesRef.current?.applyOptions({ visible: showMACD });
  }, [showMACD]);
  useEffect(() => {
    rsiSeriesRef.current?.applyOptions({ visible: showRSI });
  }, [showRSI]);

  return (
    <div className="kline-chart">
      <div className="kline-chart-toolbar">
        <div className="kline-chart-periods" role="group" aria-label="K 线周期">
          {PERIODS.map((p) => (
            <button
              key={p}
              type="button"
              className={p === period ? "kline-chart-period kline-chart-period--active" : "kline-chart-period"}
              aria-pressed={p === period}
              onClick={() => setPeriod(p)}
            >
              {p}
            </button>
          ))}
        </div>
        <label className="kline-chart-toggle">
          <input type="checkbox" checked={showMA} onChange={(e) => setShowMA(e.target.checked)} />
          MA
        </label>
        <label className="kline-chart-toggle">
          <input
            type="checkbox"
            checked={showMACD}
            onChange={(e) => setShowMACD(e.target.checked)}
          />
          MACD
        </label>
        <label className="kline-chart-toggle">
          <input
            type="checkbox"
            checked={showRSI}
            onChange={(e) => setShowRSI(e.target.checked)}
          />
          RSI
        </label>
      </div>

      {reading && (
        <div className="kline-chart-legend" data-testid="crosshair-reading">
          <span>O {reading.open}</span>
          <span>H {reading.high}</span>
          <span>L {reading.low}</span>
          <span>C {reading.close}</span>
        </div>
      )}

      <div ref={containerRef} className="kline-chart-canvas" data-testid="kline-chart-canvas" />
    </div>
  );
}
