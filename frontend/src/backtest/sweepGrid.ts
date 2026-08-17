import type { ParamFieldSchema, SweepPointOut } from "./types";
import { isValidPeriod } from "./paramFields";

/** 与后端 `app/services/sweep_grid.py::MAX_SWEEP_POINTS` 保持一致。
 *
 * 在前端也算一遍不是不信任后端,而是**这个错误必须在按下提交之前就看见**:
 * 三个参数各填五档就是 125 次完整回测,填的人在填第三行的时候通常还没意识到
 * 组合数已经乘出去了。等一次 422 回来才知道,体验上是"我哪里写错了?"。 */
export const MAX_SWEEP_POINTS = 64;

/** 扫描网格的表单态:参数名 → 用户填的那一行文本(逗号分隔)。
 * 留空 = 这个参数不扫,用固定值。 */
export type GridDraft = Record<string, string>;

/** 只有这几类参数适合扫。
 *
 * `bool` 排除掉是因为它只有两个取值,"扫"它等于跑两次——直接建两个回测
 * 更直白;`weighting` 是枚举,同理。留着它们只会让网格这一栏变成一长串
 * 无人填写的空输入框。 */
export function isSweepable(field: ParamFieldSchema): boolean {
  return field.type === "int" || field.type === "decimal" || field.type === "period";
}

export interface ParsedAxis {
  values: (string | number)[];
  error: string | null;
}

/** 把一行 `"5, 10, 20"` 解析成取值数组,按参数类型校验每一项。
 *
 * 空白行返回空数组且**不算错误**——那表示"这个参数不扫",是最常见的状态,
 * 不该在用户还没填的时候就先亮一片红。
 */
export function parseAxis(text: string, field: ParamFieldSchema): ParsedAxis {
  const parts = text
    .split(",")
    .map((p) => p.trim())
    .filter((p) => p !== "");
  if (parts.length === 0) return { values: [], error: null };

  const values: (string | number)[] = [];
  for (const part of parts) {
    if (field.type === "period") {
      if (!isValidPeriod(part)) {
        return { values: [], error: `"${part}" 不是合法周期(如 4h、1d、1w)` };
      }
      values.push(part);
      continue;
    }
    const n = Number(part);
    if (!Number.isFinite(n) || n <= 0) {
      return { values: [], error: `"${part}" 必须是正数` };
    }
    if (field.type === "int" && !Number.isInteger(n)) {
      return { values: [], error: `"${part}" 必须是整数` };
    }
    values.push(n);
  }

  // 后端对重复取值是直接拒绝的(悄悄去重会让"我写了 4 个怎么只有 3 行"
  // 变成一个谜)——这里用同样的规则,让用户在本地就看到原因。
  if (new Set(values.map(String)).size !== values.length) {
    return { values: [], error: "取值有重复" };
  }
  return { values, error: null };
}

export interface GridSummary {
  /** 可直接放进请求体的网格;只含真正填了取值的参数。 */
  grid: Record<string, (string | number)[]>;
  /** 参数名 → 该行的错误;没有错误时为空对象。 */
  errors: Record<string, string>;
  /** 展开后的网格点数。任一轴为空时是 0。 */
  combinations: number;
}

export function summarizeGrid(
  draft: GridDraft,
  schema: Record<string, ParamFieldSchema>,
): GridSummary {
  const grid: Record<string, (string | number)[]> = {};
  const errors: Record<string, string> = {};

  for (const [name, field] of Object.entries(schema)) {
    if (!isSweepable(field)) continue;
    const { values, error } = parseAxis(draft[name] ?? "", field);
    if (error !== null) errors[name] = error;
    else if (values.length > 0) grid[name] = values;
  }

  const axes = Object.values(grid);
  const combinations = axes.reduce((acc, axis) => acc * axis.length, axes.length > 0 ? 1 : 0);
  return { grid, errors, combinations };
}

/** 网格本身能不能提交(不含回测配置那部分的校验)。 */
export function validateGrid(summary: GridSummary): string | null {
  if (Object.keys(summary.errors).length > 0) return "网格里有非法取值";
  if (summary.combinations === 0) return "至少要给一个参数填上取值";
  if (summary.combinations > MAX_SWEEP_POINTS) {
    return `会展开成 ${summary.combinations} 个回测,超过上限 ${MAX_SWEEP_POINTS}`;
  }
  return null;
}

// ----------------------------------------------------------------------
// 结果表
// ----------------------------------------------------------------------

/** 可用来给网格点排序的指标。
 *
 * **没有默认按总收益排**,而是让人自己选:参数扫描最容易犯的错就是挑出
 * 收益最高的那一格然后过拟合到它上面。把夏普/回撤放在同一个下拉里,至少
 * 让"换个指标看看这一格还是不是第一"只需要一次点击。 */
export const SWEEP_SORT_METRICS = [
  { key: "total_return", label: "总收益", higherIsBetter: true },
  { key: "sharpe", label: "夏普", higherIsBetter: true },
  { key: "sortino", label: "索提诺", higherIsBetter: true },
  { key: "calmar", label: "Calmar", higherIsBetter: true },
  { key: "max_drawdown", label: "最大回撤", higherIsBetter: false },
] as const;

export type SweepSortKey = (typeof SWEEP_SORT_METRICS)[number]["key"];

/** 取某个网格点的排序指标原始数值;取不到(没跑完/该指标为 null)返回 null。 */
export function metricValue(point: SweepPointOut, key: SweepSortKey): number | null {
  const metrics = point.metrics;
  if (metrics === null) return null;
  const raw = key === "max_drawdown" ? metrics.drawdown.max_drawdown : metrics[key];
  if (raw === null || raw === undefined) return null;
  const n = Number(raw);
  return Number.isFinite(n) ? n : null;
}

/** 按指标排序。**没有数值的点一律沉底**,不参与好坏比较——把一个还在跑的
 * 格子排在第一或最后都是在暗示一个它还没有的结论。 */
export function sortPoints(points: SweepPointOut[], key: SweepSortKey): SweepPointOut[] {
  const spec = SWEEP_SORT_METRICS.find((m) => m.key === key);
  const higherIsBetter = spec?.higherIsBetter ?? true;
  return [...points].sort((a, b) => {
    const va = metricValue(a, key);
    const vb = metricValue(b, key);
    if (va === null && vb === null) return a.run_id - b.run_id;
    if (va === null) return 1;
    if (vb === null) return -1;
    return higherIsBetter ? vb - va : va - vb;
  });
}

/** 排序后表现最好的那个点。全都没数值时返回 null;并列第一时也返回 null
 * ——高亮其中任意一个会暗示它更好,那是错的(与 `compareData.bestRunId`
 * 同一条规则)。 */
export function bestPointRunId(points: SweepPointOut[], key: SweepSortKey): number | null {
  const scored = points.filter((p) => metricValue(p, key) !== null);
  if (scored.length < 2) return null;
  const sorted = sortPoints(scored, key);
  if (metricValue(sorted[0], key) === metricValue(sorted[1], key)) return null;
  return sorted[0].run_id;
}
