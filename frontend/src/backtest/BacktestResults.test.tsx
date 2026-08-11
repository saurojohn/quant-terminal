import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";

vi.mock("lightweight-charts", () => ({
  ColorType: { Solid: "solid" },
  CrosshairMode: { Normal: 0 },
  LineSeries: "LineSeries",
  createChart: vi.fn(() => ({
    addSeries: vi.fn(() => ({ setData: vi.fn(), applyOptions: vi.fn() })),
    remove: vi.fn(),
  })),
}));

import * as apiClient from "../api/client";
import { BacktestResults } from "./BacktestResults";
import type { BacktestDetailOut } from "./types";

function detail(overrides: Partial<BacktestDetailOut> = {}): BacktestDetailOut {
  return {
    id: 7,
    status: "completed",
    progress_pct: 100,
    strategy_id: 1,
    universe_id: 1,
    start: "2024-01-01T00:00:00Z",
    end: "2024-06-01T00:00:00Z",
    initial_capital: "100000",
    created_at: "2026-01-01T00:00:00Z",
    finished_at: "2026-01-01T00:01:00Z",
    error: null,
    params: { exchange: "gateio", interval: "1h" },
    fee_config: {},
    slippage_config: {},
    result: {
      metrics: {
        initial_equity: "100000",
        final_equity: "90000",
        total_return: "-0.1",
        annualized_return: "-0.2",
        sharpe: "-0.5",
        sortino: "-0.6",
        drawdown: { max_drawdown: "0.3", peak_index: 0, trough_index: 1, duration_seconds: 0 },
        calmar: null,
        win_rate: null,
        profit_factor: null,
        turnover: "1",
        funding_paid: "10",
        funding_received: "5",
        total_fees: "3",
        liquidation_count: 0,
        liquidation_loss: "0",
        max_margin_usage: "0.2",
        leverage_series: [],
        attribution: {
          price_pnl: "-90",
          fees: "3",
          funding_cost: "5",
          liquidation_loss: "0",
          wallet_change: "-98",
          residual: "0",
        },
        sample_size: 100,
        degradations: [],
      },
      equity_curve: {
        points: [
          { ts: "2024-01-01T00:00:00Z", equity: "100000", wallet_balance: "100000", used_margin: "0", gross_exposure: "0", leverage: {} },
        ],
      },
      fills: [],
      rebalances: [],
      degradations: { items: [] },
    },
    ...overrides,
  };
}

function renderResults(runId = 7, onBack?: () => void) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <BacktestResults runId={runId} onBack={onBack} />
    </QueryClientProvider>,
  );
}

describe("<BacktestResults />", () => {
  afterEach(() => vi.restoreAllMocks());

  it("renders all six result sections once the run has completed", async () => {
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue(detail());
    renderResults();

    await waitFor(() => expect(screen.getByText("绩效指标")).toBeInTheDocument());
    expect(screen.getByText("盈亏归因")).toBeInTheDocument();
    expect(screen.getByText("权益曲线 / 回撤 / 杠杆时序")).toBeInTheDocument();
    expect(screen.getByText("调仓明细")).toBeInTheDocument();
    expect(screen.getByText("成交明细")).toBeInTheDocument();
  });

  it("shows status and progress instead of results while still running", async () => {
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue(
      detail({ status: "running", progress_pct: 42, result: null }),
    );
    renderResults();
    await waitFor(() => expect(screen.getByText(/状态:running \(42%\)/)).toBeInTheDocument());
    expect(screen.queryByText("绩效指标")).not.toBeInTheDocument();
  });

  it("shows the full error text for a failed run", async () => {
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue(
      detail({ status: "failed", result: null, error: "标的池为空" }),
    );
    renderResults();
    await waitFor(() => expect(screen.getByText("标的池为空")).toBeInTheDocument());
  });

  it("calls onBack when the back button is clicked", async () => {
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue(detail());
    const onBack = vi.fn();
    renderResults(7, onBack);

    await waitFor(() => expect(screen.getByText("← 返回")).toBeInTheDocument());
    await userEvent.click(screen.getByText("← 返回"));
    expect(onBack).toHaveBeenCalled();
  });
});
