import { useEffect, useRef } from "react";
import { ColorType, LineSeries, createChart, type IChartApi, type ISeriesApi, type Time } from "lightweight-charts";
import "./LineChart.css";

export interface LineChartSeries {
  name: string;
  color: string;
  points: { time: string; value: number }[];
}

/** 通用多序列折线图——IC 时序图与分层回测收益曲线共用同一个渲染组件,
 * 差别只在传入的 series 数量与数据,不必各画各的。
 */
export function LineChart({ series, height = 220 }: { series: LineChartSeries[]; height?: number }) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const seriesRefs = useRef<ISeriesApi<"Line">[]>([]);

  useEffect(() => {
    const container = containerRef.current;
    if (container === null) return;

    const chart = createChart(container, {
      layout: { background: { type: ColorType.Solid, color: "transparent" }, textColor: "#ccc" },
      grid: { vertLines: { color: "#222" }, horzLines: { color: "#222" } },
      timeScale: { timeVisible: true, secondsVisible: false },
      autoSize: true,
      height,
    });
    chartRef.current = chart;

    return () => {
      chart.remove();
      chartRef.current = null;
      seriesRefs.current = [];
    };
  }, [height]);

  useEffect(() => {
    const chart = chartRef.current;
    if (chart === null) return;

    seriesRefs.current.forEach((s) => chart.removeSeries(s));
    seriesRefs.current = series.map((s) => {
      const line = chart.addSeries(LineSeries, { color: s.color, lineWidth: 2, title: s.name });
      line.setData(
        [...s.points]
          .sort((a, b) => a.time.localeCompare(b.time))
          .map((p) => ({ time: (new Date(p.time).getTime() / 1000) as Time, value: p.value })),
      );
      return line;
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- series 数组每次筛选结果都是新引用,按内容变化即可
  }, [series]);

  return <div ref={containerRef} className="line-chart-canvas" data-testid="line-chart-canvas" />;
}
