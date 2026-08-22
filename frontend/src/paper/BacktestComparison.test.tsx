import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BacktestComparison } from "./BacktestComparison";
import * as apiClient from "../api/client";
import type { BacktestSummaryOut } from "../backtest/types";
import type { ComparisonOut, CurveMetricsOut } from "./types";

function metrics(overrides: Partial<CurveMetricsOut> = {}): CurveMetricsOut {
  return {
    points: 1465,
    span_days: 61,
    sample_interval_seconds: 3600,
    annualized_return: "-0.43",
    sharpe: "-0.94",
    max_drawdown: "0.18",
    ...overrides,
  };
}

function comparison(overrides: Partial<ComparisonOut> = {}): ComparisonOut {
  return {
    backtest: metrics(),
    live: metrics({ annualized_return: "-0.20", sharpe: "-0.40", max_drawdown: "0.09" }),
    resampled_to_seconds: 3600,
    note: null,
    ...overrides,
  };
}

function run(id: number): BacktestSummaryOut {
  return {
    id,
    status: "completed",
    progress_pct: 100,
    strategy_id: 1,
    universe_id: 1,
    start: "2026-06-01T00:00:00Z",
    end: "2026-08-01T00:00:00Z",
    initial_capital: "100000",
    created_at: "2026-08-01T00:00:00Z",
    finished_at: "2026-08-01T00:05:00Z",
  } as BacktestSummaryOut;
}

function renderPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <BacktestComparison accountId={51} />
    </QueryClientProvider>,
  );
}

async function pickRun(id = 9) {
  // 等到选项真的到位再选——回测列表是异步来的,提前 change 一个不存在的
  // 值,受控 select 会把它丢掉,后面所有断言都会莫名其妙地失败。
  await waitFor(() =>
    expect(screen.getByRole("option", { name: new RegExp(`^#${id} `) })).toBeInTheDocument(),
  );
  fireEvent.change(screen.getByLabelText("选择回测"), { target: { value: String(id) } });
}

describe("<BacktestComparison />", () => {
  afterEach(() => vi.restoreAllMocks());

  it("只列已完成的回测——跑到一半的没有曲线可比", async () => {
    vi.spyOn(apiClient, "fetchBacktests").mockResolvedValue([
      run(9),
      { ...run(10), status: "running" } as BacktestSummaryOut,
    ]);
    renderPanel();

    await waitFor(() =>
      expect(screen.getByRole("option", { name: /^#9 / })).toBeInTheDocument(),
    );
    const options = [...screen.getByLabelText("选择回测").querySelectorAll("option")];
    expect(options.map((o) => o.value)).toEqual(["", "9"]);
  });

  it("样本不够时显示后端给的原因,不显示一张空表", async () => {
    // 十几个点算出来的夏普是噪声,而它长得和一个真结论一模一样。
    vi.spyOn(apiClient, "fetchBacktests").mockResolvedValue([run(9)]);
    vi.spyOn(apiClient, "fetchBacktestComparison").mockResolvedValue(
      comparison({ live: null, note: "账户的权益采样……不足 30 个点——再跑一段时间才谈得上比较。" }),
    );
    renderPanel();
    await pickRun();

    await waitFor(() => expect(screen.getByText(/再跑一段时间/)).toBeInTheDocument());
    expect(screen.queryByText("夏普")).not.toBeInTheDocument();
  });

  it("回撤是「越小越好」,不能和夏普用同一套配色", async () => {
    // 账户回撤比回测小 → 这是好事,必须是绿的。一刀切按"数值更大=好"
    // 上色会把它标成红的。
    vi.spyOn(apiClient, "fetchBacktests").mockResolvedValue([run(9)]);
    vi.spyOn(apiClient, "fetchBacktestComparison").mockResolvedValue(comparison());
    renderPanel();
    await pickRun();

    await waitFor(() => expect(screen.getByText("最大回撤")).toBeInTheDocument());
    const drawdownRow = screen.getByText("最大回撤").closest("tr")!;
    expect(drawdownRow.querySelector(".cmp-good")).not.toBeNull();
    expect(drawdownRow.querySelector(".cmp-bad")).toBeNull();
  });

  it("夏普低于回测标红", async () => {
    vi.spyOn(apiClient, "fetchBacktests").mockResolvedValue([run(9)]);
    vi.spyOn(apiClient, "fetchBacktestComparison").mockResolvedValue(
      comparison({
        backtest: metrics({ sharpe: "1.5" }),
        live: metrics({ sharpe: "0.2" }),
      }),
    );
    renderPanel();
    await pickRun();

    await waitFor(() => expect(screen.getByText("夏普")).toBeInTheDocument());
    expect(screen.getByText("夏普").closest("tr")!.querySelector(".cmp-bad")).not.toBeNull();
  });

  it("不显示总收益——回测跑三年、账户跑三周,放一起没有意义", async () => {
    vi.spyOn(apiClient, "fetchBacktests").mockResolvedValue([run(9)]);
    vi.spyOn(apiClient, "fetchBacktestComparison").mockResolvedValue(comparison());
    renderPanel();
    await pickRun();

    await waitFor(() => expect(screen.getByText("年化收益")).toBeInTheDocument());
    expect(screen.queryByText("总收益")).not.toBeInTheDocument();
  });

  it("报出两边的样本量与跨度——读的人得知道自己拿多长的样本在判断", async () => {
    vi.spyOn(apiClient, "fetchBacktests").mockResolvedValue([run(9)]);
    vi.spyOn(apiClient, "fetchBacktestComparison").mockResolvedValue(
      comparison({ live: metrics({ points: 200, span_days: 8.3 }) }),
    );
    renderPanel();
    await pickRun();

    await waitFor(() => expect(screen.getByText(/回测 1465 点/)).toBeInTheDocument());
    expect(screen.getByText(/账户 200 点 \/ 8.3 天/)).toBeInTheDocument();
  });

  it("没选回测之前不请求后端", async () => {
    vi.spyOn(apiClient, "fetchBacktests").mockResolvedValue([run(9)]);
    const spy = vi.spyOn(apiClient, "fetchBacktestComparison");
    renderPanel();

    await waitFor(() => expect(screen.getByLabelText("选择回测")).toBeInTheDocument());
    expect(spy).not.toHaveBeenCalled();
  });
});
