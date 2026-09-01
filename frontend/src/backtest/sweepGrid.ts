import type { ParamFieldSchema, SweepPointOut } from "./types";
import { isValidPeriod } from "./paramFields";

/** 与后端 `app/services/sweep_grid.py::MAX_SWEEP_POINTS` 保持一致。
 *
 * 在前端也算一遍不是不信任后端,而是**这个错误必须在按下提交之前就看见**:
 * 三个参数各填五档就是 125 次完整回测,填的人在填第三行的时候通常还没意识到
 * 组合数已经乘出去了。等一次 422 回来才知道,体验上是"我哪里写错了?"。 */
export const MAX_SWEEP_POINTS = 64;

/** 与后端 `app/services/sweep_grid.py::MAX_SWEEP_WINDOWS` 保持一致。
 *  上限比格点数小得多,理由不是成本而是统计意义:切得越碎,"每一段都赚"
 *  看起来越难得,实际上只是越来越像在读随机数。 */
export const MAX_SWEEP_WINDOWS = 12;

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

/** 可以被扫的**成本**轴。与后端 `app/services/sweep_grid.py::COST_AXES`
 * 一一对应 —— 那边是白名单,这边多列一个只会换来一次 422。
 *
 * **为什么成本可以扫,而初始资金/时间区间不行:** 真实滑点是这个系统里
 * 唯一一个用户自己也不确定的输入。既然这个数注定不确定,研究流程里就该有
 * 一步是"在一段区间上都试一遍,看结论在哪一档翻转",而不是挑一个数跑一次
 * 然后当真。高换手策略的夏普对成本几乎是线性衰减的。
 */
export const COST_AXES = [
  { key: "slippage.bps", label: "滑点(bps)", placeholder: "如 0, 5, 10, 20" },
  {
    key: "slippage.impact_bps_at_full_bar",
    label: "冲击成本系数",
    placeholder: "如 0, 50, 100",
  },
  { key: "fee.taker_fee", label: "taker 费率", placeholder: "如 0.00075, 0.001" },
  { key: "fee.maker_fee", label: "maker 费率", placeholder: "如 -0.0001, 0" },
] as const;

/** 成本网格:轴名 → 用户填的那一行文本(逗号分隔)。留空 = 这一轴不扫。 */
export type CostGridDraft = Record<string, string>;

export interface CostGridSummary {
  grid: Record<string, string[]>;
  errors: Record<string, string>;
  /** 展开后的档数;一轴都没填时是 1(= 一个"什么都不改"的点)。 */
  combinations: number;
}

/** 解析成本网格。
 *
 * **取值一律按字符串送出**,不转成数字:费率是 `0.00075` 这种量级,
 * 后端字段是 `Decimal`,经过 JS 的 number 会引入二进制浮点误差,而这个误差
 * 会一路进到成交价里。回测配置里所有金额/费率字段都是这么处理的。
 */
export function summarizeCostGrid(draft: CostGridDraft): CostGridSummary {
  const grid: Record<string, string[]> = {};
  const errors: Record<string, string> = {};

  for (const axis of COST_AXES) {
    const raw = draft[axis.key] ?? "";
    const parts = raw.split(",").map((p) => p.trim()).filter((p) => p !== "");
    if (parts.length === 0) continue;

    if (parts.some((p) => !Number.isFinite(Number(p)))) {
      errors[axis.key] = "只能填数字,逗号分隔";
      continue;
    }
    if (new Set(parts).size !== parts.length) {
      // 与后端 `expand_grid` 同一条规则:悄悄去重会让"我写了 4 档怎么只跑了
      // 3 档"变成一个谜。
      errors[axis.key] = "取值有重复";
      continue;
    }
    if (parts.length > 32) {
      errors[axis.key] = "取值超过 32 个";
      continue;
    }
    grid[axis.key] = parts;
  }

  const combinations = Object.values(grid).reduce((acc, axis) => acc * axis.length, 1);
  return { grid, errors, combinations };
}

/** 网格本身能不能提交(不含回测配置那部分的校验)。 */
export function validateGrid(
  summary: GridSummary,
  costSummary?: CostGridSummary,
  windowCount = 1,
): string | null {
  if (Object.keys(summary.errors).length > 0) return "网格里有非法取值";
  if (costSummary && Object.keys(costSummary.errors).length > 0) return "成本网格里有非法取值";
  if (summary.combinations === 0) return "至少要给一个参数填上取值";
  if (!Number.isInteger(windowCount) || windowCount < 1 || windowCount > MAX_SWEEP_WINDOWS) {
    return `样本外窗口数要在 1 到 ${MAX_SWEEP_WINDOWS} 之间`;
  }
  // **三条轴的乘积才是真正要跑的回测次数。** 分开各自检查上限,三条都
  // 合法的轴能组合出远超上限的点数——后端会拒,但那时用户已经填完整张
  // 表单点了提交。
  const total = summary.combinations * (costSummary?.combinations ?? 1) * windowCount;
  if (total > MAX_SWEEP_POINTS) {
    return `会展开成 ${total} 个回测,超过上限 ${MAX_SWEEP_POINTS}`;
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

// ----------------------------------------------------------------------
// 邻域稳健性
// ----------------------------------------------------------------------

/** 一格及其在参数空间里的直接邻居。 */
export interface Neighbourhood {
  runId: number;
  /** 这一格自己的指标值;取不到为 null。 */
  own: number | null;
  /** 各根轴上 ±1 邻居里**最差**的那个值。没有任何邻居时为 null。 */
  worstNeighbour: number | null;
  /** 邻居数量(不含自己)。单轴扫描最多 2 个,双轴最多 4 个。 */
  neighbourCount: number;
}

/** 每一格的邻域统计。
 *
 * **扫描表只回答"哪一格数最大",回答不了"这一格是高原还是一根尖峰"。**
 * 而后者才是参数拿去跑实盘时真正会失效的那种脆:lookback=18 夏普 1.8、
 * 17 和 19 都只有 0.2,那个 1.8 是噪声里的一根刺;三者都在 1.5 上下,
 * 这个参数才能用。
 *
 * 现在的表按指标排序,相邻参数在表里被打散到天南地北,靠眼睛根本找不出来;
 * 三个参数的网格更是彻底看不出。
 *
 * 判据用**邻居里最差的那个**而不是邻居均值:均值会被一个很好的邻居把一个
 * 很差的邻居盖过去,而"最差的邻居有多差"正是这个参数掉进坑里的下界。
 *
 * 跑失败/还没跑完的格按缺失处理,不参与任何一格的邻域统计——与
 * `sortPoints` 里"没数值一律沉底"同一条规则:一个还在跑的格子既不该
 * 拉低也不该抬高它邻居的评价。
 */
export function neighbourhoods(
  points: SweepPointOut[],
  grid: Record<string, (string | number | boolean)[]>,
  key: SweepSortKey,
): Map<number, Neighbourhood> {
  const axes = Object.keys(grid).sort();
  // 每根轴的取值 → 下标。取值按它在 grid 里出现的顺序编号,与后端
  // `expand_grid` 的顺序一致(那边也是按参数名排序后做笛卡尔积)。
  const indexByValue = new Map<string, Map<string, number>>();
  for (const axis of axes) {
    const m = new Map<string, number>();
    grid[axis].forEach((value, i) => m.set(String(value), i));
    indexByValue.set(axis, m);
  }

  const coordOf = (point: SweepPointOut): string | null => {
    const parts: number[] = [];
    for (const axis of axes) {
      const raw = point.params[axis];
      const idx = indexByValue.get(axis)?.get(String(raw));
      if (idx === undefined) return null; // 这一格的参数不在网格里——不参与
      parts.push(idx);
    }
    return parts.join(",");
  };

  const byCoord = new Map<string, SweepPointOut>();
  for (const point of points) {
    const coord = coordOf(point);
    if (coord !== null) byCoord.set(coord, point);
  }

  const result = new Map<number, Neighbourhood>();
  for (const point of points) {
    const coord = coordOf(point);
    if (coord === null) {
      result.set(point.run_id, {
        runId: point.run_id, own: metricValue(point, key),
        worstNeighbour: null, neighbourCount: 0,
      });
      continue;
    }
    const parts = coord.split(",").map(Number);
    const values: number[] = [];
    axes.forEach((axis, i) => {
      // **窗口轴进坐标,但不沿着它迈步。**「邻域最差」问的是"参数挪一格
      // 之后还剩多少";沿时间挪一格是完全另一个问题(那是样本外稳健性,
      // 有它自己的视图)。把两者混进同一个数,这一列对每一行都是错的,
      // 而表面上完全看不出来。窗口仍然要进坐标,否则不同窗口的同一组
      // 参数会撞成同一格,`byCoord` 只留得下最后一个。
      if (axis === WINDOW_AXIS) return;
      for (const delta of [-1, 1]) {
        const shifted = [...parts];
        shifted[i] += delta;
        if (shifted[i] < 0 || shifted[i] >= grid[axis].length) continue;
        const neighbour = byCoord.get(shifted.join(","));
        if (neighbour === undefined) return;
        const value = metricValue(neighbour, key);
        if (value !== null) values.push(value);
      }
    });
    result.set(point.run_id, {
      runId: point.run_id,
      own: metricValue(point, key),
      worstNeighbour: values.length > 0 ? Math.min(...values) : null,
      neighbourCount: values.length,
    });
  }
  return result;
}

/** 按「邻居里最差的那个」排序,最差的邻居最好的排最前。
 *
 * **这是「高原」的定义**:一格值得用,不在于它自己多高,而在于挪一格之后
 * 还剩多少。没有邻居数据的格子沉底(与 `sortPoints` 同一条规则)。
 */
export function sortByWorstNeighbour(
  points: SweepPointOut[],
  grid: Record<string, (string | number | boolean)[]>,
  key: SweepSortKey,
): SweepPointOut[] {
  const spec = SWEEP_SORT_METRICS.find((m) => m.key === key);
  const higherIsBetter = spec?.higherIsBetter ?? true;
  const stats = neighbourhoods(points, grid, key);
  return [...points].sort((a, b) => {
    const va = stats.get(a.run_id)?.worstNeighbour ?? null;
    const vb = stats.get(b.run_id)?.worstNeighbour ?? null;
    if (va === null && vb === null) return a.run_id - b.run_id;
    if (va === null) return 1;
    if (vb === null) return -1;
    return higherIsBetter ? vb - va : va - vb;
  });
}


// ----------------------------------------------------------------------
// 多窗口样本外
// ----------------------------------------------------------------------

/** 窗口列在 `sweep.grid` 和每个点的 `params` 里用的键。与后端
 *  `app/services/sweep_grid.py::WINDOW_AXIS` 必须一致。 */
export const WINDOW_AXIS = "window";

export function hasWindowAxis(grid: Record<string, (string | number | boolean)[]>): boolean {
  return WINDOW_AXIS in grid;
}

export interface OutOfSampleRow {
  /** 这一组参数(不含窗口)的稳定标识,也用作 React key。 */
  key: string;
  /** 参数名 → 取值,不含窗口。 */
  params: Record<string, string | number | boolean>;
  /** 按 `grid[WINDOW_AXIS]` 的顺序排好的逐窗口取值;缺的窗口是 null。 */
  perWindow: (number | null)[];
  /** **这一行真正的产出。** 最差的那个窗口——没见过的行情里能指望的下限。 */
  worst: number | null;
  best: number | null;
  /** 有多少个窗口的取值"好于零"(收益/夏普 > 0;回撤这类越小越好的指标
   *  不适用,此时为 null)。 */
  positiveWindows: number | null;
  /** 有结果的窗口数。少于总窗口数说明有格子还没跑完或失败了。 */
  completedWindows: number;

  /** **"这么好的成绩,纯靠运气能拿到的概率有多大。"** null = 算不出
   *  (指标没有"为正"的语义,或窗口数不足)。
   *
   *  **给了基准就按"跑赢基准"算,没给才退回"为正"。** 后者在多数上涨的
   *  行情里几乎测不出东西——见 `beatWindows`。 */
  chanceProbability: number | null;

  /** 跑赢同期基准的窗口数;没有基准数据时为 null。
   *
   *  **这一列才是问 alpha 的那一列。** 实测:某组参数 7/10 段为正,看起来
   *  不错,但把每段与「同期持有 BTC」并排之后,10 段里有 8 段正负完全同步
   *  ——它只是放大了的做多。"为正"问的是行情涨没涨,"跑赢基准"问的才是
   *  这个策略有没有本事。 */
  beatWindows: number | null;

  /** 逐窗口的基准收益,与 `perWindow` 同序;取不到的位置是 null。 */
  benchmarkPerWindow: (number | null)[];
}

/** 二项分布上尾:n 次里至少 k 次成功的概率。 */
function atLeast(k: number, n: number, p: number): number {
  let total = 0;
  for (let i = k; i <= n; i += 1) {
    let c = 1;
    for (let j = 0; j < i; j += 1) c = (c * (n - j)) / (j + 1);
    total += c * p ** i * (1 - p) ** (n - i);
  }
  return Math.min(1, Math.max(0, total));
}

/** 把带窗口轴的扫描结果按「同一组参数」聚合成一行,给出逐窗口的取值和最差值。
 *
 * **为什么窗口不能和参数一样摆在同一张表里挑第一名。** `grid`/`cost_grid` 的
 * 格点是候选项——你从中挑一个拿去用;窗口不是,你不能"选择"在哪段行情里交易。
 * 把窗口当成普通一列、按夏普排序取第一名,得到的是"这组参数在它表现最好的那
 * 段历史上有多好",而那恰恰是过拟合本身的定义。
 *
 * 所以这个视图只回答一句话:**这组参数在最差的那一段里是多少。**
 */
export function outOfSampleRows(
  points: SweepPointOut[],
  grid: Record<string, (string | number | boolean)[]>,
  key: SweepSortKey,
  /** 窗口标签 → 该段基准收益率。省略 = 没有基准,退回"为正"口径。 */
  benchmarkByWindow?: Map<string, number | null>,
): OutOfSampleRow[] {
  const windows = (grid[WINDOW_AXIS] ?? []).map(String);
  const paramAxes = Object.keys(grid)
    .filter((name) => name !== WINDOW_AXIS)
    .sort();
  const spec = SWEEP_SORT_METRICS.find((m) => m.key === key);
  const higherIsBetter = spec?.higherIsBetter ?? true;

  // **基准概率取这次扫描自己的"窗口为正"比例,而不是写死 0.5。**
  //
  // 长仓策略在普涨的行情里本来就该多数窗口为正 —— 拿 0.5 当基准会把"市场
  // 涨了"误判成"策略有效"。用同批格点的实际比例作基准,问的就变成了
  // **"这组参数比同一段行情里的其他参数更好吗"**,那才是要问的问题。
  //
  // 附带一个正确的副作用:如果每组参数都赚钱,基准会趋近 1,于是没有任何
  // 一组显得特别 —— 那正是实情(赚钱的是行情,不是这个策略)。
  const byKey = new Map<string, OutOfSampleRow>();
  for (const point of points) {
    const params: Record<string, string | number | boolean> = {};
    for (const axis of paramAxes) {
      const raw = point.params[axis];
      if (raw !== undefined) params[axis] = raw;
    }
    const rowKey = paramAxes.map((a) => `${a}=${String(params[a] ?? "")}`).join("|");
    let row = byKey.get(rowKey);
    if (row === undefined) {
      row = {
        key: rowKey,
        params,
        perWindow: windows.map(() => null),
        worst: null,
        best: null,
        positiveWindows: null,
        completedWindows: 0,
        chanceProbability: null,
        beatWindows: null,
        benchmarkPerWindow: windows.map(() => null),
      };
      byKey.set(rowKey, row);
    }
    const label = String(point.params[WINDOW_AXIS] ?? "");
    const slot = windows.indexOf(label);
    const value = metricValue(point, key);
    if (slot >= 0 && value !== null) {
      row.perWindow[slot] = value;
      row.benchmarkPerWindow[slot] = benchmarkByWindow?.get(label) ?? null;
    }
  }

  for (const row of byKey.values()) {
    const values = row.perWindow.filter((v): v is number => v !== null);
    row.completedWindows = values.length;
    if (values.length === 0) continue;
    // "最差"跟着指标的方向走:回撤越小越好,它的"最差窗口"是最大的那个。
    row.worst = higherIsBetter ? Math.min(...values) : Math.max(...values);
    row.best = higherIsBetter ? Math.max(...values) : Math.min(...values);
    // 越小越好的指标(回撤)没有"为正就是赚"这回事,不硬凑一个数。
    row.positiveWindows = higherIsBetter ? values.filter((v) => v > 0).length : null;
  }

  const scored = [...byKey.values()];

  // **有基准就统计"跑赢基准"的段数。** 只在这一格和它的基准都拿得到时计数,
  // 免得把"没有基准数据"混成"没跑赢"。
  let comparable = 0;
  let beats = 0;
  for (const row of scored) {
    let rowComparable = 0;
    let rowBeats = 0;
    row.perWindow.forEach((v, i) => {
      const b = row.benchmarkPerWindow[i];
      if (v === null || b === null) return;
      rowComparable += 1;
      if (v > b * 100) rowBeats += 1; // perWindow 是百分比,基准是比率
    });
    row.beatWindows = rowComparable > 0 ? rowBeats : null;
    comparable += rowComparable;
    beats += rowBeats;
  }

  // 基准概率。**优先用"跑赢基准",没有基准数据才退回"窗口为正"。**
  const useBeat = higherIsBetter && comparable > 0;
  const allValues = scored.flatMap((r) => r.perWindow.filter((v): v is number => v !== null));
  const baseRate = useBeat
    ? beats / comparable
    : higherIsBetter && allValues.length > 0
      ? allValues.filter((v) => v > 0).length / allValues.length
      : null;
  for (const row of scored) {
    const successes = useBeat ? row.beatWindows : row.positiveWindows;
    const trials = useBeat
      ? row.perWindow.filter((v, i) => v !== null && row.benchmarkPerWindow[i] !== null).length
      : row.completedWindows;
    if (baseRate === null || successes === null || trials < 2) continue;
    row.chanceProbability = atLeast(successes, trials, baseRate);
  }

  // 按最差窗口排序。**没有跑完全部窗口的行一律沉底**:三段里只跑完一段的
  // "最差"就是那一段自己,拿它和跑满三段的行比是拿最好和最差比。
  const total = windows.length;
  return [...byKey.values()].sort((a, b) => {
    const aFull = a.completedWindows === total && a.worst !== null;
    const bFull = b.completedWindows === total && b.worst !== null;
    if (aFull !== bFull) return aFull ? -1 : 1;
    if (a.worst === null || b.worst === null) return a.key.localeCompare(b.key);
    return higherIsBetter ? b.worst - a.worst : a.worst - b.worst;
  });
}
