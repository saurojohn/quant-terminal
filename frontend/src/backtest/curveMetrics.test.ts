import { describe, expect, it } from "vitest";
import { curveMetrics, periodsPerYear, simpleReturns } from "./curveMetrics";
import fixture from "./__fixture_curve.json";

describe("curveMetrics 与后端口径一致", () => {
  it("**拿真实回测自己的权益曲线跑,必须复现后端报告的数字**", () => {
    // 这是这个模块存在的前提。它算出来的基准指标要和后端算的策略指标
    // 摆在一起比较,口径差一点点(比如标准差用总体而不是样本)就会让读的人
    // 以为差异来自策略,实际来自算法。
    //
    // 数据来自真实回测 #27(5425 个采样点),连同后端报告的四个数字一起
    // 存成 fixture —— 不是手编的,也不是我自己算的。
    const curve = fixture.points.map((p) => ({ ts: p.ts, equity: Number(p.equity) }));
    const result = curveMetrics(curve);
    expect(result).not.toBeNull();

    expect(result!.totalReturn).toBeCloseTo(Number(fixture.expected.total_return), 10);
    expect(result!.annualizedReturn).toBeCloseTo(Number(fixture.expected.annualized), 8);
    expect(result!.sharpe).toBeCloseTo(Number(fixture.expected.sharpe), 8);
    expect(result!.maxDrawdown).toBeCloseTo(Number(fixture.expected.max_drawdown), 10);
  });
});

describe("curveMetrics 的边界", () => {
  const hourly = (equities: number[]) =>
    equities.map((equity, i) => ({
      ts: new Date(Date.UTC(2026, 0, 1, i)).toISOString(),
      equity,
    }));

  it("少于两个点算不出来,返回 null 而不是 0", () => {
    // 0 会被读成"这段时间没赚没赔",而真相是"样本不够,不知道"。
    expect(curveMetrics([])).toBeNull();
    expect(curveMetrics(hourly([100]))).toBeNull();
  });

  it("初始权益非正时返回 null", () => {
    expect(curveMetrics(hourly([0, 100]))).toBeNull();
  });

  it("完全没有波动时夏普是 null,不是 0 或 Infinity", () => {
    const result = curveMetrics(hourly([100, 100, 100, 100]));
    expect(result!.sharpe).toBeNull();
    expect(result!.totalReturn).toBe(0);
  });

  it("**权益跌到 0 以下的区段收益记为 0**,与后端一致", () => {
    // 负权益会让比值符号翻转、污染整条曲线 —— 账户已经爆了,再算"收益率"
    // 没有意义。
    const returns = simpleReturns(hourly([100, 50, -10, -20]));
    expect(returns[0]).toBeCloseTo(-0.5, 10);
    expect(returns[1]).toBeCloseTo(-1.2, 10);
    expect(returns[2]).toBe(0); // 从 -10 到 -20:前值非正 → 记 0
  });

  it("年化倍数从时间戳自己推,换周期不会算错", () => {
    // 1 小时采样 → 每年 8760 期(365 × 24,与后端常量一致)
    expect(periodsPerYear(hourly([1, 2, 3]))).toBeCloseTo(8760, 0); // 365 × 24
    // 1 天采样 → 每年 365 期
    const daily = [0, 1, 2].map((i) => ({
      ts: new Date(Date.UTC(2026, 0, 1 + i)).toISOString(),
      equity: 1,
    }));
    expect(periodsPerYear(daily)).toBeCloseTo(365, 2);
  });

  it("最大回撤取相对历史高点的最大跌幅,是正数", () => {
    const result = curveMetrics(hourly([100, 120, 60, 90]));
    expect(result!.maxDrawdown).toBeCloseTo(0.5, 10); // 120 → 60
  });
});
