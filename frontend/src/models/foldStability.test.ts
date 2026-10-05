import { describe, expect, it } from "vitest";
import { assessStability, embargoWarning, foldIcSeries } from "./foldStability";
import type { MLFoldMetricsOut, MLModelValMetricsOut } from "./types";

function fold(index: number, icMean: number | null): MLFoldMetricsOut {
  return {
    fold: index,
    train_start: "2026-01-01T00:00:00Z",
    train_end: "2026-02-01T00:00:00Z",
    test_start: "2026-02-01T00:00:00Z",
    test_end: "2026-03-01T00:00:00Z",
    ic_summary: {
      mean: icMean,
      std: null,
      ir: null,
      t_stat: null,
      p_value: null,
      sample_periods: 10,
      avg_cross_section_size: 5,
      ci_low: null,
      ci_high: null,
    },
    rmse: 0.01,
    mae: 0.008,
    r2: 0.1,
    train_row_count: 100,
    val_row_count: 30,
  };
}

describe("assessStability", () => {
  it("所有折为正 = 稳定", () => {
    const result = assessStability([fold(0, 0.05), fold(1, 0.03), fold(2, 0.08)]);
    expect(result.verdict).toBe("stable");
    expect(result.foldsPositive).toBe(3);
    expect(result.summary).toContain("3 折");
  });

  it("过半为正 = 有边缘但不稳", () => {
    const result = assessStability([fold(0, 0.05), fold(1, 0.03), fold(2, -0.08)]);
    expect(result.verdict).toBe("mixed");
    expect(result.summary).toContain("2 折为正");
  });

  it("半数或以下为正 = 不稳定", () => {
    expect(assessStability([fold(0, 0.05), fold(1, -0.03)]).verdict).toBe("unstable");
    expect(assessStability([fold(0, 0.5), fold(1, -0.03), fold(2, -0.04)]).verdict).toBe(
      "unstable",
    );
  });

  it("一折暴涨拉高平均值,仍然判为不稳定", () => {
    // **这正是 walk-forward 存在的意义**:平均 IC = (0.9 - 0.01 - 0.01)/3
    // ≈ 0.29,单窗口验证下会是一个非常好看的数字,但真相是三折里两折为负。
    const result = assessStability([fold(0, 0.9), fold(1, -0.01), fold(2, -0.01)]);
    expect(result.verdict).toBe("unstable");
  });

  it("单折是「没有可比的第二个观测」,不是「不稳定」", () => {
    const result = assessStability([fold(0, 0.05)]);
    expect(result.verdict).toBe("unknown");
    expect(result.summary).toContain("只有一折");
  });

  it("一折都算不出 IC 时说清楚是横截面太少,不是模型差", () => {
    const result = assessStability([fold(0, null), fold(1, null)]);
    expect(result.verdict).toBe("unknown");
    expect(result.summary).toContain("横截面");
  });

  it("算不出 IC 的折不计入分母", () => {
    const result = assessStability([fold(0, 0.05), fold(1, 0.03), fold(2, null)]);
    expect(result.totalFolds).toBe(2);
    expect(result.verdict).toBe("stable");
  });

  it("IC 恰好为 0 不算正", () => {
    // 0 是"没有预测能力",归到正的一边会让判定偏乐观。
    expect(assessStability([fold(0, 0), fold(1, 0.05)]).verdict).toBe("unstable");
  });
});

describe("embargoWarning", () => {
  function metrics(walkForward?: MLModelValMetricsOut["walk_forward"]): MLModelValMetricsOut {
    return {
      ic_summary: fold(0, 0.1).ic_summary,
      rmse: 0.01,
      mae: 0.01,
      r2: 0.1,
      train_row_count: 10,
      val_row_count: 10,
      walk_forward: walkForward,
    };
  }

  it("隔离带不足时给出警告", () => {
    const warning = embargoWarning(
      metrics({ folds: 3, scheme: "expanding", embargo_sufficient: false }),
    );
    expect(warning).toContain("偏乐观");
  });

  it("隔离带够宽时什么都不说", () => {
    expect(
      embargoWarning(metrics({ folds: 3, scheme: "expanding", embargo_sufficient: true })),
    ).toBeNull();
  });

  it("老结果没有 walk_forward 字段时不硬编一个警告", () => {
    // 切分功能上线之前训练的模型没有这个字段,那是"不知道",不是"有问题"。
    expect(embargoWarning(metrics(undefined))).toBeNull();
  });
});

describe("foldIcSeries", () => {
  it("保留算不出来的折为 null,不跳过", () => {
    // 跳过会让"第 1 折算不出来"看起来像"只有两折"。
    expect(foldIcSeries([fold(0, 0.05), fold(1, null), fold(2, 0.02)])).toEqual([0.05, null, 0.02]);
  });
});
