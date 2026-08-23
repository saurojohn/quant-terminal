import { describe, expect, it } from "vitest";
import {
  MAX_SWEEP_POINTS,
  buildModelCreateRequest,
  emptyModelFormState,
  parseAxisValue,
  summarizeGrid,
  validateGrid,
  validateModelForm,
} from "./modelFormState";

function baseState() {
  return {
    ...emptyModelFormState(),
    name: "test-model",
    featureFactorNames: ["momentum_7", "rsi_14"],
    universeId: 1,
    trainStart: "2026-01-01T00:00",
    trainEnd: "2026-01-05T00:00",
    valStart: "2026-01-05T00:00",
    valEnd: "2026-01-08T00:00",
  };
}

describe("validateModelForm", () => {
  it("accepts a complete valid form", () => {
    expect(validateModelForm(baseState())).toEqual({});
  });

  it("requires a name", () => {
    expect(validateModelForm({ ...baseState(), name: "  " })).toHaveProperty("name");
  });

  it("requires at least one feature factor", () => {
    expect(validateModelForm({ ...baseState(), featureFactorNames: [] })).toHaveProperty("featureFactorNames");
  });

  it("requires a universe", () => {
    expect(validateModelForm({ ...baseState(), universeId: null })).toHaveProperty("universeId");
  });

  it("rejects a non-positive target horizon", () => {
    expect(validateModelForm({ ...baseState(), targetHorizon: 0 })).toHaveProperty("targetHorizon");
  });

  it("rejects train_end <= train_start", () => {
    expect(
      validateModelForm({ ...baseState(), trainStart: "2026-01-05T00:00", trainEnd: "2026-01-01T00:00" }),
    ).toHaveProperty("trainEnd");
  });

  it("rejects val_end <= val_start", () => {
    expect(
      validateModelForm({ ...baseState(), valStart: "2026-01-08T00:00", valEnd: "2026-01-05T00:00" }),
    ).toHaveProperty("valEnd");
  });

  it("rejects val_start earlier than train_end — validation must not overlap training", () => {
    const errors = validateModelForm({
      ...baseState(),
      trainEnd: "2026-01-05T00:00",
      valStart: "2026-01-03T00:00",
      valEnd: "2026-01-08T00:00",
    });
    expect(errors.valStart).toBe("不能早于训练集结束时间——验证集不能与训练集重叠");
  });

  it("accepts val_start exactly equal to train_end", () => {
    const errors = validateModelForm({
      ...baseState(),
      trainEnd: "2026-01-05T00:00",
      valStart: "2026-01-05T00:00",
    });
    expect(errors.valStart).toBeUndefined();
  });

  it("rejects malformed JSON hyperparams", () => {
    expect(validateModelForm({ ...baseState(), hyperparamsText: "{not json" })).toHaveProperty("hyperparamsText");
  });

  it("rejects a JSON array as hyperparams — must be an object", () => {
    expect(validateModelForm({ ...baseState(), hyperparamsText: "[1,2,3]" })).toHaveProperty("hyperparamsText");
  });

  it("accepts empty hyperparams text", () => {
    expect(validateModelForm({ ...baseState(), hyperparamsText: "" })).toEqual({});
  });

  it("accepts valid JSON object hyperparams", () => {
    expect(validateModelForm({ ...baseState(), hyperparamsText: '{"alpha": 1.0}' })).toEqual({});
  });
});

describe("buildModelCreateRequest", () => {
  it("maps form state onto the API shape", () => {
    const state = { ...baseState(), hyperparamsText: '{"alpha": 2.0}' };
    const request = buildModelCreateRequest(state);

    expect(request).toMatchObject({
      name: "test-model",
      algorithm: "ridge",
      feature_factor_names: ["momentum_7", "rsi_14"],
      target_horizon: 1,
      universe_id: 1,
      interval: "1h",
      sample_interval_hours: 4,
      hyperparams: { alpha: 2.0 },
    });
    expect(request.train_start).toBe(new Date("2026-01-01T00:00").toISOString());
    expect(request.val_end).toBe(new Date("2026-01-08T00:00").toISOString());
  });

  it("defaults hyperparams to an empty object when the text field is blank", () => {
    const request = buildModelCreateRequest(baseState());
    expect(request.hyperparams).toEqual({});
  });
});

describe("summarizeGrid / validateGrid(超参搜索的网格)", () => {
  function axes(...rows: [string, string][]) {
    return rows.map(([name, values]) => ({ name, values }));
  }

  it("一根轴展开成它自己的取值个数", () => {
    const summary = summarizeGrid(axes(["alpha", "0.1, 1, 10"]));
    expect(summary.grid).toEqual({ alpha: [0.1, 1, 10] });
    expect(summary.combinations).toBe(3);
    expect(validateGrid(summary)).toBeNull();
  });

  it("多根轴相乘,而不是相加", () => {
    // 这正是提交前必须把数字显示出来的理由:2 和 3 看着都很小。
    const summary = summarizeGrid(axes(["alpha", "0.1, 1"], ["max_iter", "100, 200, 300"]));
    expect(summary.combinations).toBe(6);
  });

  it("**整行空白不算错**——那是还没填,不是填错了", () => {
    const summary = summarizeGrid(axes(["alpha", "1, 2"], ["", ""]));
    expect(summary.errors).toEqual({});
    expect(summary.grid).toEqual({ alpha: [1, 2] });
  });

  it("填了取值却没填名字要报错,不能被当成空白行悄悄丢掉", () => {
    // 悄悄丢掉的话,用户提交后得到的是一个比他以为的小的网格,而且没有任何
    // 地方提示过。
    const summary = summarizeGrid(axes(["", "0.1, 1"]));
    expect(summary.errors[0]).toContain("没填超参名");
    expect(summary.grid).toEqual({});
  });

  it("填了名字却没填取值也要报错", () => {
    const summary = summarizeGrid(axes(["alpha", "  "]));
    expect(summary.errors[0]).toContain("没有给出任何取值");
  });

  it("**同一个超参填两行要报错**——对象键唯一,后一行会静悄悄覆盖前一行", () => {
    const summary = summarizeGrid(axes(["alpha", "0.1, 1"], ["alpha", "10, 100"]));
    expect(summary.errors[1]).toContain("不止一行");
    expect(summary.grid).toEqual({ alpha: [0.1, 1] });
  });

  it("取值重复要报错,而不是悄悄去重", () => {
    // 后端(`expand_grid`)就是直接拒绝的;这里悄悄去重会让前后端对同一份
    // 输入给出不同结论,而且用户会疑惑"我写了 3 个怎么只跑了 2 次"。
    const summary = summarizeGrid(axes(["alpha", "1, 1, 2"]));
    expect(summary.errors[0]).toContain("重复");
  });

  it("单轴取值超过 32 个要在本地就挡下", () => {
    const many = Array.from({ length: 33 }, (_, i) => i + 1).join(", ");
    const summary = summarizeGrid(axes(["alpha", many]));
    expect(summary.errors[0]).toContain("32");
  });

  it("**组合数超上限要在提交前挡下**", () => {
    // 每一格都是一次完整训练,还要乘上 walk-forward 的折数。
    const summary = summarizeGrid(
      axes(["a", "1,2,3,4,5"], ["b", "1,2,3,4,5"], ["c", "1,2,3,4,5"]),
    );
    expect(summary.combinations).toBe(125);
    expect(validateGrid(summary)).toContain(String(MAX_SWEEP_POINTS));
  });

  it("正好等于上限时放行——上限是不超过而不是小于", () => {
    const summary = summarizeGrid(axes(["a", "1,2,3,4,5,6,7,8"], ["b", "1,2,3,4,5,6,7,8"]));
    expect(summary.combinations).toBe(MAX_SWEEP_POINTS);
    expect(validateGrid(summary)).toBeNull();
  });

  it("一根轴都没填时不让提交", () => {
    expect(validateGrid(summarizeGrid(axes(["", ""])))).toContain("至少");
  });

  it("有非法行时不让提交,哪怕组合数本身没超", () => {
    const summary = summarizeGrid(axes(["alpha", "1, 1"]));
    expect(validateGrid(summary)).not.toBeNull();
  });

  it("超过 8 根轴不让提交", () => {
    const nine = Array.from({ length: 9 }, (_, i) => [`p${i}`, "1, 2"] as [string, string]);
    expect(validateGrid(summarizeGrid(axes(...nine)))).toContain("8");
  });
});

describe("parseAxisValue(取值的字面量推断)", () => {
  it("数字按数字送出,不是字符串", () => {
    // 送成 "0.1" 的话 sklearn 那边会在 fit 时才炸,而且报的是类型错误。
    expect(parseAxisValue("0.1")).toBe(0.1);
    expect(parseAxisValue("100")).toBe(100);
    expect(parseAxisValue("-3")).toBe(-3);
    expect(parseAxisValue("1e-4")).toBe(0.0001);
  });

  it("字符串枚举原样送出,不用加引号", () => {
    // sklearn 的超参有相当一部分是字符串枚举(loss、solver…),要求用户
    // 写成 JSON 字面量(带引号)只会让最常见的数值输入也变麻烦。
    expect(parseAxisValue("squared_error")).toBe("squared_error");
  });

  it("布尔与 null 按字面量", () => {
    expect(parseAxisValue("true")).toBe(true);
    expect(parseAxisValue("false")).toBe(false);
    expect(parseAxisValue("null")).toBeNull();
  });
});
