import { describe, expect, it } from "vitest";
import { bestRunId, buildMetricRows, toNormalizedSeries } from "./compareData";
import type { BacktestDetailOut, EquityPointOut, PerformanceReportOut } from "./types";

function point(ts: string, equity: string): EquityPointOut {
  return {
    ts, equity, wallet_balance: equity, used_margin: "0",
    gross_exposure: "0", leverage: {},
  };
}

function report(overrides: Partial<PerformanceReportOut> = {}): PerformanceReportOut {
  return {
    initial_equity: "10000", final_equity: "12000", total_return: "0.2",
    annualized_return: "0.5", sharpe: "1.5", sortino: "2.0",
    drawdown: { max_drawdown: "0.1", peak_index: 0, trough_index: 1, duration_seconds: 3600 },
    calmar: "5.0", win_rate: "0.6", profit_factor: "1.8", turnover: "3.2",
    funding_paid: "10", funding_received: "5", total_fees: "20",
    liquidation_count: 0, liquidation_loss: "0", max_margin_usage: "0.5",
    leverage_series: [],
    ...overrides,
  } as PerformanceReportOut;
}

function run(id: number, metrics: PerformanceReportOut, points: EquityPointOut[] = []): BacktestDetailOut {
  return {
    id, status: "completed", progress_pct: 100, strategy_id: 1, universe_id: 1,
    start: "2026-01-01T00:00:00Z", end: "2026-02-01T00:00:00Z", initial_capital: "10000",
    created_at: "2026-01-01T00:00:00Z", finished_at: "2026-01-01T01:00:00Z", error: null,
    params: {}, fee_config: {}, slippage_config: {},
    result: {
      metrics,
      equity_curve: { points },
      fills: [], rebalances: [], degradations: { items: [] },
    },
  } as BacktestDetailOut;
}

describe("toNormalizedSeries", () => {
  it("归一化到起点 = 1", () => {
    const series = toNormalizedSeries(1, [
      point("2026-01-01T00:00:00Z", "10000"),
      point("2026-01-02T00:00:00Z", "12000"),
    ]);
    expect(series.points[0].value).toBe(1);
    expect(series.points[1].value).toBeCloseTo(1.2);
  });

  it("本金不同的两次回测归一化后可比", () => {
    // 两条曲线都翻倍,但本金差 10 倍——归一化后应该完全重合。
    const small = toNormalizedSeries(1, [point("t1", "1000"), point("t2", "2000")]);
    const large = toNormalizedSeries(2, [point("t1", "10000"), point("t2", "20000")]);
    expect(small.points.map((p) => p.value)).toEqual(large.points.map((p) => p.value));
  });

  it("起点权益为 0 时退化成空序列而不是 Infinity", () => {
    const series = toNormalizedSeries(1, [point("t1", "0"), point("t2", "100")]);
    expect(series.points).toEqual([]);
  });
});

describe("buildMetricRows / bestRunId", () => {
  it("越大越好的指标高亮最大值", () => {
    const rows = buildMetricRows([
      run(1, report({ sharpe: "1.0" })),
      run(2, report({ sharpe: "2.0" })),
    ]);
    const sharpeRow = rows.find((r) => r.label === "夏普")!;
    expect(bestRunId(sharpeRow)).toBe(2);
  });

  it("最大回撤越小越好——后端给的是正数,不能当成越大越好", () => {
    const rows = buildMetricRows([
      run(1, report({ drawdown: { max_drawdown: "0.05", peak_index: 0, trough_index: 1, duration_seconds: 0 } })),
      run(2, report({ drawdown: { max_drawdown: "0.30", peak_index: 0, trough_index: 1, duration_seconds: 0 } })),
    ]);
    const ddRow = rows.find((r) => r.label === "最大回撤")!;
    expect(bestRunId(ddRow)).toBe(1);
  });

  it("并列第一时不高亮——高亮其中任意一个都是错的", () => {
    const rows = buildMetricRows([
      run(1, report({ sharpe: "1.5" })),
      run(2, report({ sharpe: "1.5" })),
    ]);
    expect(bestRunId(rows.find((r) => r.label === "夏普")!)).toBeNull();
  });

  it("换手率不分好坏,不参与高亮", () => {
    const rows = buildMetricRows([
      run(1, report({ turnover: "1.0" })),
      run(2, report({ turnover: "9.0" })),
    ]);
    const row = rows.find((r) => r.label === "换手率")!;
    expect(row.higherIsBetter).toBeNull();
    expect(bestRunId(row)).toBeNull();
  });

  it("只有一个 run 时最好没有意义,不高亮", () => {
    const rows = buildMetricRows([run(1, report())]);
    expect(bestRunId(rows.find((r) => r.label === "夏普")!)).toBeNull();
  });

  it("指标为 null 的 run 显示为缺失而不是 NaN", () => {
    const rows = buildMetricRows([
      run(1, report({ sharpe: null })),
      run(2, report({ sharpe: "2.0" })),
    ]);
    const row = rows.find((r) => r.label === "夏普")!;
    expect(row.values[1]).toBeNull();
    expect(bestRunId(row)).toBeNull(); // 只剩一个有效值
  });
});
