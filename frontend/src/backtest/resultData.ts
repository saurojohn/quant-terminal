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

/** 这次回测**真正模拟过**的区间,以及它与请求区间差多少。
 *
 * **为什么不能只显示请求区间。** 库里的 K 线历史往往比合约的上市时间短得多
 * (实测:BTC 上市 2019-09-08,最早的 1h bar 是 2025-06-15)。请求 2024-01-01
 * 起的回测会照跑,权益曲线却从 2025-06-15 才开始——总收益/年化/夏普全部是按
 * **实际跑过的那一段**算的,而界面上此前**根本不显示任何区间**,读的人只能
 * 拿自己填过的那个日期去理解那几个数字。
 *
 * 显示"实际"而不是"请求",和后端把 `liquidation_fee_rate` 的响应改成回实际
 * 生效值是同一条道理:报告系统真正做了什么,不是它被要求做什么。
 */
export interface SimulatedPeriod {
  actualStart: string;
  actualEnd: string;
  /** 请求区间的头部有多少没被模拟;完全吻合时为 0。 */
  missingHeadDays: number;
  /** 差得够大、值得在界面上并排显示请求区间时为 true。 */
  differs: boolean;
}

const MS_PER_DAY = 24 * 3600 * 1000;

export function simulatedPeriod(
  points: EquityPointOut[],
  requestedStart: string,
  // 容差与后端 `services/coverage.py` 的一天一致:最后一根 bar 天然早于请求
  // 终点,交易所对"上市时刻"的定义也本就有几小时出入,差这么点不值得标红。
  toleranceDays = 1,
): SimulatedPeriod | null {
  if (points.length === 0) return null;
  const actualStart = points[0].ts;
  const actualEnd = points[points.length - 1].ts;
  const missingMs = Date.parse(actualStart) - Date.parse(requestedStart);
  // 负数(实际起点早于请求起点)不该发生,但真发生时也不该显示成负的天数。
  const missingHeadDays = Math.max(0, missingMs / MS_PER_DAY);
  return {
    actualStart,
    actualEnd,
    missingHeadDays,
    differs: missingHeadDays > toleranceDays,
  };
}
