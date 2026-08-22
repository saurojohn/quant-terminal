import { describe, expect, it } from "vitest";
import { formatScoreSummary, predictsLossOnEverything } from "./scoreSummary";
import type { ScoreSummaryOut } from "./types";

function summary(overrides: Partial<ScoreSummaryOut> = {}): ScoreSummaryOut {
  return {
    universe_size: 20,
    selected_size: 3,
    selected_mean: 0.002,
    universe_mean: 0.0001,
    edge: 0.0019,
    dispersion: 0.0015,
    top_symbol: "ETH/USDT:USDT",
    top_score: 0.0031,
    bottom_symbol: "SOL/USDT:USDT",
    bottom_score: -0.004,
    ...overrides,
  };
}

describe("formatScoreSummary", () => {
  it("小到 1e-3 量级的分用科学计数法,而不是一串 0.000", () => {
    // 真实打分就是这个量级(实测 -0.0011308402107015631)。
    expect(formatScoreSummary(summary({ top_score: 0.00031 }))).toContain("3.10e-4");
  });

  it("够大的分正常显示", () => {
    expect(formatScoreSummary(summary({ top_score: 0.25 }))).toContain("0.2500");
  });

  it("0 就写 0,不写 0.00e+0", () => {
    expect(formatScoreSummary(summary({ top_score: 0 }))).toContain("· 最高 0");
  });

  it("带上池子大小和选中数——「20 选 3」和「3 选 3」是完全不同的两件事", () => {
    expect(formatScoreSummary(summary())).toContain("20 选 3");
  });
});

describe("predictsLossOnEverything", () => {
  it("全池最高分为负时提示", () => {
    // 实测真实数据:两个标的分别是 -0.00113 和 -0.00123,模型预测两个都要跌,
    // 而 top-N 仍然给出了 100% 做多 ETH。
    expect(predictsLossOnEverything(summary({ top_score: -0.0011 }), false)).toBe(true);
  });

  it("最高分为正时不提示", () => {
    expect(predictsLossOnEverything(summary({ top_score: 0.0011 }), false)).toBe(false);
  });

  it("开了做空就不提示——拿负分标的做空正是策略的本意", () => {
    expect(predictsLossOnEverything(summary({ top_score: -0.0011 }), true)).toBe(false);
  });

  it("最高分恰好为 0 不算「预测都要跌」", () => {
    expect(predictsLossOnEverything(summary({ top_score: 0 }), false)).toBe(false);
  });
});
