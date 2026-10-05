import type { MLSweepPointOut } from "./types";

/** 与后端 `app/services/sweep_grid.py::MAX_SWEEP_POINTS` 保持一致。
 *
 * 在前端也算一遍不是不信任后端,而是**这个错误必须在按下提交之前就看见**:
 * 一次训练比一次回测慢得多,填的人在填第三行时通常还没意识到组合数已经
 * 乘出去了(与 `backtest/sweepGrid.ts` 同一条理由)。 */
export const MAX_SWEEP_POINTS = 64;

/** 可用来给网格点排序的验证指标。
 *
 * **没有默认按某一个指标排,而是让人自己选。** 超参搜索最容易犯的错和参数
 * 扫描完全一样:挑出某个指标最好的那一格,然后过拟合到它上面。把 IC 和
 * 误差类指标放在同一个下拉里,至少让"换个指标看看这一格还是不是第一"
 * 只需要一次点击。
 *
 * **IC 排在最前面**:预测收益的模型,真正要紧的是排序能力(IC),不是
 * 逐点误差——RMSE 最小的模型完全可能在横截面上排不出任何有用的顺序。
 */
export const ML_SORT_METRICS = [
  { key: "ic_mean", label: "IC 均值", higherIsBetter: true },
  { key: "ic_ir", label: "IC IR", higherIsBetter: true },
  { key: "folds_positive", label: "IC 为正的折数", higherIsBetter: true },
  { key: "r2", label: "R²", higherIsBetter: true },
  { key: "rmse", label: "RMSE", higherIsBetter: false },
  { key: "mae", label: "MAE", higherIsBetter: false },
] as const;

export type MLSortKey = (typeof ML_SORT_METRICS)[number]["key"];

/** 取某个网格点的排序指标数值;取不到(没跑完 / 该指标为 null)返回 null。
 *
 * IC 系列藏在 `ic_summary` 下面一层,而且**横截面标的少于 3 个时整段都是
 * null**(后端 `compute_ic_series` 会跳过这种时间点)——那不是"这个模型
 * 不好",是这个标的池根本算不出横截面 IC。 */
export function metricValue(point: MLSweepPointOut, key: MLSortKey): number | null {
  const metrics = point.val_metrics;
  if (metrics === null || metrics === undefined) return null;

  let raw: unknown;
  if (key === "ic_mean") raw = metrics.ic_summary?.mean;
  else if (key === "ic_ir") raw = metrics.ic_summary?.ir;
  else if (key === "folds_positive") raw = metrics.folds_positive;
  else raw = metrics[key];

  if (raw === null || raw === undefined) return null;
  const n = Number(raw);
  return Number.isFinite(n) ? n : null;
}

/** 按指标排序。**没有数值的点一律沉底**,不参与好坏比较——把一个还在跑的
 * 格子排在第一或最后都是在暗示一个它还没有的结论。 */
export function sortPoints(points: MLSweepPointOut[], key: MLSortKey): MLSweepPointOut[] {
  const spec = ML_SORT_METRICS.find((m) => m.key === key);
  const higherIsBetter = spec?.higherIsBetter ?? true;
  return [...points].sort((a, b) => {
    const va = metricValue(a, key);
    const vb = metricValue(b, key);
    if (va === null && vb === null) return a.model_id - b.model_id;
    if (va === null) return 1;
    if (vb === null) return -1;
    return higherIsBetter ? vb - va : va - vb;
  });
}

/** 排序后表现最好的那个点。全都没数值时返回 null;并列第一时也返回 null
 * ——高亮其中任意一个会暗示它更好,那是错的。 */
export function bestPointModelId(points: MLSweepPointOut[], key: MLSortKey): number | null {
  const scored = points.filter((p) => metricValue(p, key) !== null);
  if (scored.length < 2) return null;
  const sorted = sortPoints(scored, key);
  if (metricValue(sorted[0], key) === metricValue(sorted[1], key)) return null;
  return sorted[0].model_id;
}

/** 这个指标在这批结果里到底有没有区分度。
 *
 * **超参搜索最诚实的一句话往往是"这几档之间没有差别"。** 三个 alpha 跑出来
 * RMSE 分别是 0.0025238 / 0.0025168 / 0.0025169——差在小数点后第五位,而
 * 表格会把它们排出一二三名,看起来像是分出了胜负。
 *
 * 用极差相对于均值的比例来判断:`(max - min) / |mean|` 小于 `threshold`
 * 就认为没有实质差别。用相对而不是绝对差,因为不同指标的量级差着好几个
 * 数量级(IC 是 0.0x,RMSE 是 0.00x,R² 可能是 0.001)。
 */
export function isIndistinguishable(
  points: MLSweepPointOut[],
  key: MLSortKey,
  threshold = 0.05,
): boolean {
  const values = points
    .map((p) => metricValue(p, key))
    .filter((v): v is number => v !== null);
  if (values.length < 2) return false;
  const max = Math.max(...values);
  const min = Math.min(...values);
  const mean = values.reduce((a, b) => a + b, 0) / values.length;
  if (mean === 0) return max === min;
  return (max - min) / Math.abs(mean) < threshold;
}
