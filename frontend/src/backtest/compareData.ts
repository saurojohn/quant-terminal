import type { BacktestDetailOut, EquityPointOut, PerformanceReportOut } from "./types";

/** 一条参与对比的曲线。归一化到起点 = 1,**这是对比能成立的前提**:
 * 不同 run 的初始资金可能不同(改过 `initial_capital`,或就是想试不同规模),
 * 直接画绝对权益会让"哪条更高"变成"哪条本金更多",与策略好坏无关。
 */
export interface NormalizedSeries {
  runId: number;
  points: { time: string; value: number }[];
}

export function toNormalizedSeries(runId: number, points: EquityPointOut[]): NormalizedSeries {
  const base = Number(points[0]?.equity);
  // 起点权益是 0 或非法时无法归一化——退化成空序列而不是产出 Infinity/NaN,
  // 让图表少画一条线,而不是画一条错的。
  if (!Number.isFinite(base) || base === 0) return { runId, points: [] };
  return {
    runId,
    points: points.map((p) => ({ time: p.ts, value: Number(p.equity) / base })),
  };
}

/** 指标并排对比表的一行:一个指标 × 每个 run 的取值。 */
export interface MetricRow {
  label: string;
  /** `runId -> 显示值`。缺失(该 run 没跑完/该指标为 null)时是 `null`。 */
  values: Record<number, string | null>;
  /** 数值越大越好?决定高亮哪一列。`null` = 不参与好坏比较(如换手率)。 */
  higherIsBetter: boolean | null;
  /** 用于挑出最优列的原始数值,与 `values` 同键。 */
  raw: Record<number, number | null>;
}

const pct = (v: string | null): string | null =>
  v === null ? null : `${(Number(v) * 100).toFixed(2)}%`;
const num = (v: string | null, digits: number): string | null =>
  v === null ? null : Number(v).toFixed(digits);
const money = (v: string | null): string | null =>
  v === null ? null : Number(v).toFixed(2);

interface MetricSpec {
  label: string;
  higherIsBetter: boolean | null;
  pick: (r: PerformanceReportOut) => string | null;
  format: (v: string | null) => string | null;
}

const METRIC_SPECS: MetricSpec[] = [
  { label: "总收益", higherIsBetter: true, pick: (r) => r.total_return, format: pct },
  { label: "年化收益", higherIsBetter: true, pick: (r) => r.annualized_return, format: pct },
  { label: "夏普", higherIsBetter: true, pick: (r) => r.sharpe, format: (v) => num(v, 4) },
  { label: "索提诺", higherIsBetter: true, pick: (r) => r.sortino, format: (v) => num(v, 4) },
  // 最大回撤在后端是**正数**(0.2 表示回撤 20%),越小越好。
  { label: "最大回撤", higherIsBetter: false, pick: (r) => r.drawdown.max_drawdown, format: pct },
  { label: "Calmar", higherIsBetter: true, pick: (r) => r.calmar, format: (v) => num(v, 4) },
  { label: "胜率", higherIsBetter: true, pick: (r) => r.win_rate, format: pct },
  { label: "盈亏比", higherIsBetter: true, pick: (r) => r.profit_factor, format: (v) => num(v, 4) },
  // 换手率没有"越高越好"或"越低越好"的普适答案——高换手可能是策略特性
  // 而非缺陷,只是成本更高。列出来供人判断,不替人下结论。
  { label: "换手率", higherIsBetter: null, pick: (r) => r.turnover, format: (v) => num(v, 2) },
  { label: "手续费合计", higherIsBetter: false, pick: (r) => r.total_fees, format: money },
  {
    label: "强平次数",
    higherIsBetter: false,
    pick: (r) => String(r.liquidation_count),
    format: (v) => v,
  },
];

/** 把若干个 run 的指标转成"一行一个指标、一列一个 run"的表。
 *
 * **行列这样摆是刻意的**:对比时人眼要做的是"同一个指标在不同 run 之间
 * 差多少",横向扫一行就能完成;反过来(一行一个 run)会逼着人在十几列
 * 里找同一个指标的位置。
 */
export function buildMetricRows(runs: BacktestDetailOut[]): MetricRow[] {
  return METRIC_SPECS.map((spec) => {
    const values: Record<number, string | null> = {};
    const raw: Record<number, number | null> = {};
    for (const run of runs) {
      const report = run.result?.metrics ?? null;
      const picked = report === null ? null : spec.pick(report);
      values[run.id] = spec.format(picked);
      const asNumber = picked === null ? NaN : Number(picked);
      raw[run.id] = Number.isFinite(asNumber) ? asNumber : null;
    }
    return { label: spec.label, values, higherIsBetter: spec.higherIsBetter, raw };
  });
}

/** 这一行里表现最好的那个 run。没有可比数值(全 null)或该指标不分好坏时
 * 返回 `null`——不高亮好过高亮一个没有意义的格子。 */
export function bestRunId(row: MetricRow): number | null {
  if (row.higherIsBetter === null) return null;
  const entries = Object.entries(row.raw).filter(([, v]) => v !== null) as [string, number][];
  if (entries.length < 2) return null; // 只有一个值时"最好"没有意义
  const sorted = [...entries].sort((a, b) =>
    row.higherIsBetter ? b[1] - a[1] : a[1] - b[1],
  );
  // 并列第一时不高亮——高亮其中任意一个会暗示它更好,那是错的。
  if (sorted.length > 1 && sorted[0][1] === sorted[1][1]) return null;
  return Number(sorted[0][0]);
}
