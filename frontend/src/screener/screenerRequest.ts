import type { ScreenerCondition, ScreenerRequest } from "./types";

export interface ScreenerFormState {
  universeId: number | null;
  ts: string;
  interval: string;
  conditions: ScreenerCondition[];
  logic: "and" | "or";
  /** 表达式模式:非空时完全取代 `conditions`/`logic`(后端同一约定)。 */
  expression: string;
  /** 用表达式还是用结构化条件。**由用户显式切换,不靠"表达式非空就用它"
   * 推断**——那样清空输入框会静默退回条件模式,而用户以为自己只是删了几个字。 */
  useExpression: boolean;
  sortFactor: string;
  sortDescending: boolean;
  page: number;
  pageSize: number;
}

export function emptyScreenerFormState(): ScreenerFormState {
  return {
    universeId: null,
    ts: "",
    interval: "1h",
    conditions: [],
    logic: "and",
    expression: "",
    useExpression: false,
    sortFactor: "",
    sortDescending: true,
    page: 1,
    pageSize: 20,
  };
}

export function validateScreenerForm(state: ScreenerFormState): string | null {
  if (state.universeId === null) return "请先选择一个标的池";

  if (state.useExpression) {
    // 语法在后端解析(那里才是唯一权威的实现)——前端只挡"什么都没填",
    // 不在这里另写一份解析器:两份实现迟早会对不上,而对不上的表现是
    // "前端说没问题、后端 422",最难查。
    return state.expression.trim() === "" ? "请填写筛选表达式" : null;
  }

  const incomplete = state.conditions.some(
    (c) =>
      (c.op != null && c.threshold == null) ||
      (c.op == null &&
        c.threshold == null &&
        c.min_quantile == null &&
        c.max_quantile == null),
  );
  if (incomplete) return "有筛选条件未填写完整";
  return null;
}

export function buildScreenerRequest(state: ScreenerFormState): ScreenerRequest {
  return {
    universe_id: state.universeId,
    ts: state.ts === "" ? null : new Date(state.ts).toISOString(),
    interval: state.interval,
    ...(state.useExpression
      ? { expression: state.expression.trim(), conditions: [], logic: "and" as const }
      : { expression: null, conditions: state.conditions, logic: state.logic }),
    sort: state.sortFactor === "" ? null : { factor_name: state.sortFactor, descending: state.sortDescending },
    page: state.page,
    page_size: state.pageSize,
  };
}

/** 结果表要展示的因子列——条件引用的因子 ∪ 排序因子,按首次出现的顺序去重,
 * 不是字典序——用户更容易在自己刚配置的条件顺序里找到对应列。
 */
export function referencedFactorNames(state: ScreenerFormState): string[] {
  const names: string[] = [];
  if (state.useExpression) {
    // 表达式里的因子名用词法扫一遍就够了——这里只是决定结果表显示哪几列,
    // 多一列少一列不影响筛选正确性,不值得为它在前端再实现一遍解析器。
    // 跳过关键字和 `rank`,以及紧跟 `(` 的名字(那只可能是 rank 本身)。
    for (const match of state.expression.matchAll(/[A-Za-z_][A-Za-z0-9_]*/g)) {
      const name = match[0];
      if (["and", "or", "not", "rank"].includes(name)) continue;
      if (!names.includes(name)) names.push(name);
    }
    if (state.sortFactor !== "" && !names.includes(state.sortFactor)) names.push(state.sortFactor);
    return names;
  }
  for (const c of state.conditions) {
    if (!names.includes(c.factor_name)) names.push(c.factor_name);
  }
  if (state.sortFactor !== "" && !names.includes(state.sortFactor)) {
    names.push(state.sortFactor);
  }
  return names;
}
