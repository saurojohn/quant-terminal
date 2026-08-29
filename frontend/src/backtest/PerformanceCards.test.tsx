import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { PerformanceCards } from "./PerformanceCards";
import type { PerformanceReportOut } from "./types";
import type { CurveMetrics } from "./curveMetrics";

function report(overrides: Partial<PerformanceReportOut> = {}): PerformanceReportOut {
  return {
    initial_equity: "100000", final_equity: "82000",
    total_return: "-0.18", annualized_return: "-0.25",
    sharpe: "-1.1", sortino: "-1.3",
    drawdown: { max_drawdown: "0.26", peak_index: 0, trough_index: 1, duration_seconds: 0 },
    calmar: "-0.9", win_rate: "0.4", profit_factor: "0.8", turnover: "3",
    funding_paid: "0", funding_received: "0", total_fees: "100",
    liquidation_count: 0, liquidation_loss: "0", max_margin_usage: "0.5",
    leverage_series: [], sample_size: 5000, degradations: [],
    attribution: null,
    ...overrides,
  } as never;
}

const BENCHMARK: CurveMetrics = {
  totalReturn: -0.3,
  annualizedReturn: -0.42,
  sharpe: -1.8,
  maxDrawdown: 0.35,
};

describe("<PerformanceCards /> 基准数字", () => {
  it("**没有基准的绝对指标决定不了任何事**", () => {
    // 同一份 −18% 的回测,在 BTC 同期 −30% 时是个值得继续做的策略,
    // 在 +40% 时是个该扔掉的策略 —— 而这两种情况在只有绝对数字的卡片上
    // 长得完全一样。此前基准只是权益图上的一条线,一个数字都没有。
    render(<PerformanceCards report={report()} benchmark={BENCHMARK} benchmarkLabel="持有 BTC" />);
    const cells = screen.getAllByTestId("card-benchmark").map((e) => e.textContent);
    expect(cells).toContain("持有 BTC -30.00%");
    expect(cells).toContain("持有 BTC -1.8000");
  });

  it("只在有可比基准的那几项上显示 —— 换手率/手续费没有基准可比", () => {
    render(<PerformanceCards report={report()} benchmark={BENCHMARK} />);
    // 总收益 / 年化 / 夏普 / 最大回撤 四项
    expect(screen.getAllByTestId("card-benchmark")).toHaveLength(4);
  });

  it("拿不到基准时一个都不显示,而不是显示 0 或「—」", () => {
    // 显示 0 会被读成"基准同期不涨不跌",而真相是"没取到"。
    render(<PerformanceCards report={report()} benchmark={null} />);
    expect(screen.queryAllByTestId("card-benchmark")).toHaveLength(0);
  });

  it("不传 benchmark 时行为与这个功能加入之前完全一样", () => {
    render(<PerformanceCards report={report()} />);
    expect(screen.queryAllByTestId("card-benchmark")).toHaveLength(0);
    expect(screen.getByText("-18.00%")).toBeInTheDocument();
  });

  it("基准夏普为 null 时那一项不显示,其余照常", () => {
    render(
      <PerformanceCards report={report()} benchmark={{ ...BENCHMARK, sharpe: null }} />,
    );
    expect(screen.getAllByTestId("card-benchmark")).toHaveLength(3);
  });
});
