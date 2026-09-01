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

describe("<BacktestResults /> 基准选择器", () => {
  afterEach(() => vi.restoreAllMocks());

  it("默认仍是持有 BTC —— 与这个选择器加入之前一致", async () => {
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue(detail());
    renderResults();
    await waitFor(() => expect(screen.getByLabelText("基准")).toBeInTheDocument());
    const select = screen.getByLabelText("基准") as HTMLSelectElement;
    expect(select.value).toBe("btc");
  });

  it("**等权基准要分页取,不能一发 limit 了事**", async () => {
    // 这条是照着一个真实 bug 补的:我一开始用 `fetchKlines(..., limit=5000)`
    // 一发了事,而 `load_klines(limit=…)` 取的是**最新的** 5000 根。回测 #93
    // 的权益曲线有 10,256 个点,于是只拿到后半段,等权基准整个算不出来。
    //
    // 判据是"同一个标的被请求了不止一次",也就是真的翻了页 —— 这是行为,
    // 不是实现细节。
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue(
      detail({ params: { exchange: "gateio", interval: "1h", symbols: ["A/USDT:USDT"] } }),
    );
    // **返回的这一页必须够不到请求的起点**,分页器才会继续往前翻——
    // 第一版的 fixture 第一页就覆盖到了起点,于是它正确地只请求了一次,
    // 而我把那当成了"没分页"。`detail()` 的权益曲线起点是 2024-01-01,
    // 所以这里让 K 线从 2024-06-01 才开始。
    const full = Array.from({ length: 5000 }, (_, i) => ({
      open_time: new Date(Date.UTC(2024, 5, 1) + i * 3600_000).toISOString().replace(".000", ""),
      open: "1", high: "1", low: "1", close: "1", volume: "1", quote_volume: "1",
    }));
    const klines = vi.spyOn(apiClient, "fetchKlines").mockResolvedValue(full as never);
    renderResults();
    await waitFor(() => expect(screen.getByLabelText("基准")).toBeInTheDocument());

    await userEvent.selectOptions(screen.getByLabelText("基准"), "equal_weight");
    await waitFor(() =>
      expect(klines.mock.calls.filter((c) => c[1] === "A/USDT:USDT").length).toBeGreaterThan(1),
    );
  });

  it("切到「等权持有标的池」时,按标的池逐个取 K 线", async () => {
    // 对选股/轮动策略,这才是对的基准——它把"挑标的"这件事单独摘出来。
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue(
      detail({ params: { exchange: "gateio", interval: "1h", symbols: ["A/USDT:USDT", "B/USDT:USDT"] } }),
    );
    const klines = vi.spyOn(apiClient, "fetchKlines").mockResolvedValue([]);
    renderResults();
    await waitFor(() => expect(screen.getByLabelText("基准")).toBeInTheDocument());

    await userEvent.selectOptions(screen.getByLabelText("基准"), "equal_weight");
    await waitFor(() => expect(klines).toHaveBeenCalled());
    const asked = klines.mock.calls.map((c) => c[1]);
    expect(asked).toContain("A/USDT:USDT");
    expect(asked).toContain("B/USDT:USDT");
  });
});

describe("<BacktestResults /> 区间行", () => {
  afterEach(() => vi.restoreAllMocks());

  /** 在 `detail()` 的基础上换掉请求区间和权益曲线的首尾点。 */
  function withPeriod(start: string, end: string, curve: string[]): BacktestDetailOut {
    const base = detail();
    return {
      ...base,
      start,
      end,
      result: {
        ...base.result!,
        equity_curve: {
          points: curve.map((ts) => ({
            ts, equity: "100000", wallet_balance: "100000",
            used_margin: "0", gross_exposure: "0", leverage: {},
          })),
        },
      },
    };
  }

  it("**显示真正模拟过的区间** —— 此前这一页根本不显示任何区间", async () => {
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue(
      withPeriod("2025-07-01T00:00:00Z", "2026-08-17T00:00:00Z",
                 ["2025-07-01T00:00:00Z", "2026-08-16T23:00:00Z"]),
    );
    renderResults();
    await waitFor(() => expect(screen.getByTestId("backtest-period")).toBeInTheDocument());
    const line = screen.getByTestId("backtest-period");
    expect(line).toHaveTextContent("2025-07-01");
    expect(line).toHaveTextContent("2026-08-16");
    // 区间吻合时不该有任何警告字样。
    expect(line).not.toHaveTextContent("没有被回测过");
  });

  it("**请求区间的头部没数据时,当场说出来**", async () => {
    // 实测那一例:请求 2024-01-01,权益曲线从 2025-06-15 才开始,总收益
    // −40.37% / 年化 −35.7% 全是按后 428 天算的,而界面上什么都不说。
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue(
      withPeriod("2024-01-01T00:00:00Z", "2026-08-17T00:00:00Z",
                 ["2025-06-15T18:00:00Z", "2026-08-17T01:00:00Z"]),
    );
    renderResults();
    await waitFor(() => expect(screen.getByTestId("backtest-period")).toBeInTheDocument());
    const line = screen.getByTestId("backtest-period");
    expect(line).toHaveTextContent("532");
    expect(line).toHaveTextContent("没有被回测过");
    expect(line).toHaveTextContent("按实际跑过的这一段算的");
  });
});
