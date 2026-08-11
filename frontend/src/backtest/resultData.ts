import type { LinePoint } from "../chart/chartData";
import { toChartTime } from "../chart/timeUtils";
import type { AttributionOut, EquityPointOut } from "./types";

export function toEquityLineData(points: EquityPointOut[]): LinePoint[] {
  return points.map((p) => ({ time: toChartTime(p.ts), value: Number(p.equity) }));
}

/** 逐点回撤(正数 = 回撤幅度,0.2 = 回撤 20%),峰值是**到当前点为止**的
 * 历史最高权益——与后端 `app/backtest/metrics.py::max_drawdown` 同一定义,
 * 只是这里要整条曲线而不是"最坏的一次"。
 */
export function toDrawdownLineData(points: EquityPointOut[]): LinePoint[] {
  let peak = -Infinity;
  return points.map((p) => {
    const equity = Number(p.equity);
    if (equity > peak) peak = equity;
    const drawdown = peak > 0 ? (peak - equity) / peak : 0;
    return { time: toChartTime(p.ts), value: drawdown };
  });
}

/** 权益曲线里出现过杠杆的全部标的,按字母序——用来给杠杆时序图建一条
 * 线一个标的,顺序稳定不随采样点里字典键的迭代顺序摆动。
 */
export function leverageSymbols(points: EquityPointOut[]): string[] {
  const symbols = new Set<string>();
  for (const p of points) {
    for (const symbol of Object.keys(p.leverage)) symbols.add(symbol);
  }
  return [...symbols].sort();
}

/** 某个标的的杠杆时序。**空仓的采样点被跳过而不是补 0**——0 倍杠杆会被
 * 误读成"这个标的当时没加杠杆",而实际含义是"当时根本没有仓位",两者
 * 是不同的信息(与 `chart/chartData.ts::toLineData` 对指标缺失值的处理
 * 同一个理由)。
 */
export function toLeverageLineData(points: EquityPointOut[], symbol: string): LinePoint[] {
  const result: LinePoint[] = [];
  for (const p of points) {
    const leverage = p.leverage[symbol];
    if (leverage !== undefined) result.push({ time: toChartTime(p.ts), value: leverage });
  }
  return result;
}

export interface AttributionBar {
  key: "price_pnl" | "fees" | "funding_cost" | "liquidation_loss";
  label: string;
  value: number;
  color: string;
}

/** 归因分解 → 堆叠图的四根柱子。**手续费/资金费成本/强平损失都取负号
 * 展示**——它们是从钱包变动里被减去的项,图上应该看起来"拖累了收益",
 * 而不是跟价格盈亏同方向堆叠、让人误读成它们也是收益的一部分。
 */
export function toAttributionBars(attribution: AttributionOut): AttributionBar[] {
  return [
    { key: "price_pnl", label: "价格盈亏", value: Number(attribution.price_pnl), color: "#4ade80" },
    { key: "fees", label: "手续费", value: -Number(attribution.fees), color: "#f87171" },
    {
      key: "funding_cost",
      label: "资金费成本",
      value: -Number(attribution.funding_cost),
      color: "#facc15",
    },
    {
      key: "liquidation_loss",
      label: "强平损失",
      value: -Number(attribution.liquidation_loss),
      color: "#c084fc",
    },
  ];
}
