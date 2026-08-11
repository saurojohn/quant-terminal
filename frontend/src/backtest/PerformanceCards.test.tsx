import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { PerformanceCards } from "./PerformanceCards";
import type { PerformanceReportOut } from "./types";

function report(overrides: Partial<PerformanceReportOut> = {}): PerformanceReportOut {
  return {
    initial_equity: "100000",
    final_equity: "90000",
    total_return: "-0.1",
    annualized_return: "-0.2",
    sharpe: "-0.5",
    sortino: "-0.6",
    drawdown: { max_drawdown: "0.3", peak_index: 0, trough_index: 1, duration_seconds: 3600 },
    calmar: "-0.66",
    win_rate: "0.4",
    profit_factor: "1.2",
    turnover: "3.5",
    funding_paid: "100",
    funding_received: "50",
    total_fees: "20",
    liquidation_count: 0,
    liquidation_loss: "0",
    max_margin_usage: "0.5",
    leverage_series: [],
    attribution: null,
    sample_size: 500,
    degradations: [],
    ...overrides,
  };
}

describe("<PerformanceCards />", () => {
  it("formats returns and drawdown as percentages", () => {
    render(<PerformanceCards report={report()} />);
    expect(screen.getByText("-10.00%")).toBeInTheDocument(); // total_return
    expect(screen.getByText("-20.00%")).toBeInTheDocument(); // annualized_return
    expect(screen.getByText("30.00%")).toBeInTheDocument(); // max_drawdown
  });

  it("shows an em dash rather than crashing or printing 'null' for a None metric", () => {
    render(<PerformanceCards report={report({ sharpe: null, calmar: null })} />);
    const dashes = screen.getAllByText("—");
    expect(dashes.length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText("null")).not.toBeInTheDocument();
  });

  it("warns when the sample size is small enough that statistics are unreliable", () => {
    render(<PerformanceCards report={report({ sample_size: 10 })} />);
    expect(screen.getByText(/样本量仅 10 个采样点/)).toBeInTheDocument();
  });

  it("does not show the small-sample warning for a healthy sample size", () => {
    render(<PerformanceCards report={report({ sample_size: 9001 })} />);
    expect(screen.queryByText(/样本量仅/)).not.toBeInTheDocument();
  });

  it("flags a nonzero liquidation count visibly rather than blending it in", () => {
    render(<PerformanceCards report={report({ liquidation_count: 3 })} />);
    const card = screen.getByText("3").closest(".performance-card");
    expect(card).toHaveClass("performance-card--warn");
  });

  it("surfaces degradation notes when present", () => {
    render(<PerformanceCards report={report({ degradations: ["2025-01-01 BTC 无开盘价,订单顺延"] })} />);
    expect(screen.getByText(/无开盘价,订单顺延/)).toBeInTheDocument();
  });
});
