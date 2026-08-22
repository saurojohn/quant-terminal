import { describe, expect, it } from "vitest";
import {
  buildScreenerRequest,
  emptyScreenerFormState,
  referencedFactorNames,
  validateScreenerForm,
} from "./screenerRequest";

describe("validateScreenerForm", () => {
  it("requires a universe to be selected", () => {
    const state = emptyScreenerFormState();
    expect(validateScreenerForm(state)).toBe("请先选择一个标的池");
  });

  it("accepts a universe with no conditions", () => {
    const state = { ...emptyScreenerFormState(), universeId: 1 };
    expect(validateScreenerForm(state)).toBeNull();
  });

  it("rejects a condition with an operator but no threshold", () => {
    const state = {
      ...emptyScreenerFormState(),
      universeId: 1,
      conditions: [{ factor_name: "momentum_20", op: "gt" as const, threshold: null }],
    };
    expect(validateScreenerForm(state)).toBe("有筛选条件未填写完整");
  });

  it("rejects a condition with neither a threshold nor a quantile bound", () => {
    const state = {
      ...emptyScreenerFormState(),
      universeId: 1,
      conditions: [{ factor_name: "momentum_20" }],
    };
    expect(validateScreenerForm(state)).toBe("有筛选条件未填写完整");
  });

  it("accepts a quantile-only condition", () => {
    const state = {
      ...emptyScreenerFormState(),
      universeId: 1,
      conditions: [{ factor_name: "momentum_20", min_quantile: 0.8 }],
    };
    expect(validateScreenerForm(state)).toBeNull();
  });
});

describe("buildScreenerRequest", () => {
  it("maps form state onto the API shape, defaulting ts to null when empty", () => {
    const state = { ...emptyScreenerFormState(), universeId: 3 };
    const request = buildScreenerRequest(state);
    expect(request).toMatchObject({
      universe_id: 3,
      ts: null,
      interval: "1h",
      logic: "and",
      sort: null,
      page: 1,
      page_size: 20,
    });
  });

  it("converts a local datetime-local string to an ISO timestamp", () => {
    const state = { ...emptyScreenerFormState(), universeId: 1, ts: "2026-01-01T00:00" };
    const request = buildScreenerRequest(state);
    expect(request.ts).toBe(new Date("2026-01-01T00:00").toISOString());
  });

  it("builds a sort object only when a sort factor is chosen", () => {
    const state = { ...emptyScreenerFormState(), universeId: 1, sortFactor: "momentum_20", sortDescending: false };
    const request = buildScreenerRequest(state);
    expect(request.sort).toEqual({ factor_name: "momentum_20", descending: false });
  });
});

describe("referencedFactorNames", () => {
  it("dedupes condition factors and appends the sort factor, preserving first-seen order", () => {
    const state = {
      ...emptyScreenerFormState(),
      conditions: [
        { factor_name: "momentum_20", op: "gt" as const, threshold: 0 },
        { factor_name: "volatility_20", op: "lt" as const, threshold: 1 },
        { factor_name: "momentum_20", op: "lt" as const, threshold: 5 },
      ],
      sortFactor: "rsi_14",
    };
    expect(referencedFactorNames(state)).toEqual(["momentum_20", "volatility_20", "rsi_14"]);
  });

  it("does not duplicate the sort factor if it's already referenced by a condition", () => {
    const state = {
      ...emptyScreenerFormState(),
      conditions: [{ factor_name: "momentum_20", op: "gt" as const, threshold: 0 }],
      sortFactor: "momentum_20",
    };
    expect(referencedFactorNames(state)).toEqual(["momentum_20"]);
  });
});


describe("表达式模式", () => {
  function base() {
    return { ...emptyScreenerFormState(), universeId: 1 };
  }

  it("默认关着——既有用法不受影响", () => {
    expect(emptyScreenerFormState().useExpression).toBe(false);
    expect(buildScreenerRequest(base()).expression).toBeNull();
  });

  it("开启后表达式进请求,条件被清空", () => {
    // 后端约定是"给了表达式就忽略 conditions"。前端也把它们清掉,免得
    // 请求体里躺着一组不会生效的条件,查问题时误导人。
    const state = {
      ...base(),
      useExpression: true,
      expression: "momentum_7 > momentum_20",
      conditions: [{ factor_name: "rsi_14", op: "gt" as const, threshold: 70 }],
    };
    const request = buildScreenerRequest(state);
    expect(request.expression).toBe("momentum_7 > momentum_20");
    expect(request.conditions).toEqual([]);
  });

  it("首尾空白会被去掉", () => {
    const state = { ...base(), useExpression: true, expression: "  momentum_7 > 0  " };
    expect(buildScreenerRequest(state).expression).toBe("momentum_7 > 0");
  });

  it("空表达式挡在提交之前", () => {
    const state = { ...base(), useExpression: true, expression: "   " };
    expect(validateScreenerForm(state)).toBe("请填写筛选表达式");
  });

  it("表达式模式下不校验结构化条件是否填完整", () => {
    // 条件那边留着半截草稿不该挡住表达式提交——它根本不会被发出去。
    const state = {
      ...base(),
      useExpression: true,
      expression: "momentum_7 > 0",
      conditions: [{ factor_name: "rsi_14", op: "gt" as const, threshold: null }],
    };
    expect(validateScreenerForm(state)).toBeNull();
  });

  it("结果表的因子列从表达式里扫出来", () => {
    const state = {
      ...base(),
      useExpression: true,
      expression: "momentum_7 / volatility_20 > 2 and rank(funding_rate_3) < 0.2",
    };
    expect(referencedFactorNames(state)).toEqual([
      "momentum_7",
      "volatility_20",
      "funding_rate_3",
    ]);
  });

  it("关键字不会被当成因子名", () => {
    const state = { ...base(), useExpression: true, expression: "not momentum_7 > 0 or rsi_14 < 30" };
    expect(referencedFactorNames(state)).toEqual(["momentum_7", "rsi_14"]);
  });

  it("排序因子也进列", () => {
    const state = {
      ...base(),
      useExpression: true,
      expression: "momentum_7 > 0",
      sortFactor: "volatility_20",
    };
    expect(referencedFactorNames(state)).toEqual(["momentum_7", "volatility_20"]);
  });
});
