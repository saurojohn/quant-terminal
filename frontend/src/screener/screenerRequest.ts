import type { ScreenerCondition, ScreenerRequest } from "./types";

export interface ScreenerFormState {
  universeId: number | null;
  ts: string;
  interval: string;
  conditions: ScreenerCondition[];
  logic: "and" | "or";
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
    sortFactor: "",
    sortDescending: true,
    page: 1,
    pageSize: 20,
  };
}

export function validateScreenerForm(state: ScreenerFormState): string | null {
  if (state.universeId === null) return "请先选择一个标的池";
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
    conditions: state.conditions,
    logic: state.logic,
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
  for (const c of state.conditions) {
    if (!names.includes(c.factor_name)) names.push(c.factor_name);
  }
  if (state.sortFactor !== "" && !names.includes(state.sortFactor)) {
    names.push(state.sortFactor);
  }
  return names;
}
