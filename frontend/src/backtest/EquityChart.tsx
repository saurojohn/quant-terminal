import { useEffect, useMemo, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  ColorType,
  createChart,
  CrosshairMode,
  LineSeries,
  type IChartApi,
  type ISeriesApi,
  type Time,
} from "lightweight-charts";
import { fetchBenchmarkKlines, alignBenchmarkToEquityCurve } from "./benchmark";
import { leverageSymbols, toDrawdownLineData, toEquityLineData, toLeverageLineData } from "./resultData";
import type { EquityPointOut } from "./types";
import "./EquityChart.css";

const LEVERAGE_COLORS = ["#38bdf8", "#facc15", "#c084fc", "#fb923c", "#34d399", "#f472b6"];

/** 权益曲线 + 基准对比 + 回撤 + 杠杆时序,三个 pane 共享一条时间轴——
 * "杠杆使用时序图,与权益曲线共享时间轴"是 Task 22 的明确验收项,用同一个
 * `createChart` 实例的多 pane(而不是三个独立图表)是让"共享"真正成立
 * 的唯一办法:独立图表各自的十字光标、缩放都不会联动。
 */
export function EquityChart({
  exchange,
  interval,
  initialCapital,
  points,
}: {
  exchange: string;
  interval: string;
  initialCapital: number;
  points: EquityPointOut[];
}) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);

  const start = points[0]?.ts;
  const end = points[points.length - 1]?.ts;

  const benchmarkQuery = useQuery({
    queryKey: ["benchmark", exchange, interval, start, end],
    queryFn: () => fetchBenchmarkKlines(exchange, interval, start as string, end as string),
    enabled: start !== undefined && end !== undefined,
  });

  const symbols = useMemo(() => leverageSymbols(points), [points]);

  useEffect(() => {
    const container = containerRef.current;
    if (container === null || points.length === 0) return;

    const chart = createChart(container, {
      layout: { background: { type: ColorType.Solid, color: "transparent" }, textColor: "#ccc" },
      grid: { vertLines: { color: "#222" }, horzLines: { color: "#222" } },
      crosshair: { mode: CrosshairMode.Normal },
      timeScale: { timeVisible: true, secondsVisible: false },
      autoSize: true,
    });
    chartRef.current = chart;

    const equitySeries = chart.addSeries(LineSeries, {
      color: "#4ade80", lineWidth: 2, title: "权益", priceScaleId: "equity",
    });
    equitySeries.setData(
      toEquityLineData(points).map((p) => ({ ...p, time: p.time as Time })),
    );

    let benchmarkSeries: ISeriesApi<"Line"> | null = null;
    if (benchmarkQuery.data && benchmarkQuery.data.klines.length > 0) {
      benchmarkSeries = chart.addSeries(LineSeries, {
        color: "#94a3b8", lineWidth: 1, title: "基准(买入持有 BTC)", priceScaleId: "equity",
      });
      benchmarkSeries.setData(
        alignBenchmarkToEquityCurve(points, benchmarkQuery.data.klines, initialCapital).map((p) => ({
          ...p,
          time: p.time as Time,
        })),
      );
    }

    const drawdownSeries = chart.addSeries(
      LineSeries,
      { color: "#f87171", lineWidth: 1, title: "回撤", priceScaleId: "drawdown" },
      1,
    );
    drawdownSeries.setData(
      toDrawdownLineData(points).map((p) => ({ ...p, time: p.time as Time })),
    );

    const leverageSeries = symbols.map((symbol, i) =>
      chart.addSeries(
        LineSeries,
        {
          color: LEVERAGE_COLORS[i % LEVERAGE_COLORS.length],
          lineWidth: 1,
          title: symbol,
          priceScaleId: "leverage",
        },
        2,
      ),
    );
    leverageSeries.forEach((series, i) => {
      series.setData(
        toLeverageLineData(points, symbols[i]).map((p) => ({ ...p, time: p.time as Time })),
      );
    });

    return () => {
      chart.remove();
      chartRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 整个图表随 points/benchmark 数据一起重建,回测结果加载后不会再变
  }, [points, symbols, benchmarkQuery.data, initialCapital]);

  if (points.length === 0) {
    return <p className="equity-chart-status">没有权益曲线数据</p>;
  }

  return (
    <div className="equity-chart">
      {benchmarkQuery.data?.truncated && (
        <p className="equity-chart-note">
          基准历史因回测窗口过长被截断,只覆盖了最近的一段——图表前半段可能缺少基准对比线。
        </p>
      )}
      <div ref={containerRef} className="equity-chart-canvas" data-testid="equity-chart-canvas" />
    </div>
  );
}
