import { useEffect, useRef } from "react";
import { createChart, LineSeries, type IChartApi, type Time } from "lightweight-charts";
import type { NormalizedSeries } from "./compareData";
import { toChartTime } from "../chart/timeUtils";
import "./CompareChart.css";

/** 多条归一化权益曲线叠在同一张图上。
 *
 * **归一化到起点 = 1 是这张图能说明问题的前提**——不同 run 的初始资金
 * 可能不同,画绝对权益的话"哪条线高"反映的是本金规模而不是策略优劣。
 * 归一化之后纵轴读作"1 块钱变成了几块钱",跨 run 才可比。
 */
const COLORS = ["#22c55e", "#60a5fa", "#f59e0b", "#f87171", "#a78bfa", "#2dd4bf"];

export function CompareChart({ series }: { series: NormalizedSeries[] }) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);

  useEffect(() => {
    const container = containerRef.current;
    if (container === null || series.length === 0) return;

    const chart = createChart(container, {
      height: 320,
      layout: { background: { color: "transparent" }, textColor: "#bbb" },
      grid: { vertLines: { color: "#222" }, horzLines: { color: "#222" } },
      rightPriceScale: { borderColor: "#333" },
      timeScale: { borderColor: "#333", timeVisible: true },
    });
    chartRef.current = chart;

    series.forEach((s, index) => {
      const line = chart.addSeries(LineSeries, {
        color: COLORS[index % COLORS.length],
        lineWidth: 2,
        title: `#${s.runId}`,
      });
      line.setData(
        s.points.map((p) => ({ time: toChartTime(p.time) as Time, value: p.value })),
      );
    });
    chart.timeScale().fitContent();

    return () => {
      chart.remove();
      chartRef.current = null;
    };
  }, [series]);

  if (series.length === 0) {
    return <p className="backtest-compare-empty">选中的回测还没有可用的权益曲线。</p>;
  }

  return (
    <div className="backtest-compare-chart">
      <div className="backtest-compare-legend">
        {series.map((s, index) => (
          <span key={s.runId}>
            <i style={{ background: COLORS[index % COLORS.length] }} />#{s.runId}
          </span>
        ))}
      </div>
      <div ref={containerRef} data-testid="compare-chart-container" />
      <p className="backtest-compare-hint">
        纵轴为归一化权益(起点 = 1)——不同回测的初始资金可能不同,归一化后才可比。
      </p>
    </div>
  );
}
