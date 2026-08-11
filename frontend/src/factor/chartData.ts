import type { LineChartSeries } from "./LineChart";

const LAYER_COLORS = ["#f87171", "#facc15", "#4ade80", "#38bdf8", "#c084fc", "#fb923c"];

export function icSeriesToLineChart(icSeries: Record<string, number>): LineChartSeries[] {
  const points = Object.entries(icSeries)
    .map(([time, value]) => ({ time, value }))
    .sort((a, b) => a.time.localeCompare(b.time));
  return [{ name: "IC", color: "#38bdf8", points }];
}

/** 分层回测的原始输出是"每期平均前瞻收益",不是"累计收益曲线"——
 * 把每层的逐期收益按时间顺序累乘成净值曲线,才是"收益曲线"这个词在图表上
 * 该长的样子,不是把原始每期收益直接连成折线(那样看不出分层间的长期分化)。
 */
export function quantileLayersToLineChart(
  layerReturns: Record<string, Record<string, number>>,
): LineChartSeries[] {
  const layerKeys = Object.keys(layerReturns).sort((a, b) => Number(a) - Number(b));
  return layerKeys.map((layer, i) => {
    const sortedTimes = Object.keys(layerReturns[layer]).sort((a, b) => a.localeCompare(b));
    let cumulative = 1;
    const points = sortedTimes.map((time) => {
      cumulative *= 1 + layerReturns[layer][time];
      return { time, value: cumulative - 1 };
    });
    return { name: `层 ${layer}`, color: LAYER_COLORS[i % LAYER_COLORS.length], points };
  });
}
