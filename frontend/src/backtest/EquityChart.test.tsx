import { afterEach, describe, expect, it, vi } from "vitest";
import { render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as apiClient from "../api/client";
import type { EquityPointOut } from "./types";

/** 与 `chart/KlineChart.test.tsx` 同一套理由:jsdom 没有 canvas,组件测试
 * 只验证"围绕图表库调对了参数",不验证像素级渲染——那是浏览器验证的职责。
 */
const fakeSeries = () => ({ setData: vi.fn(), applyOptions: vi.fn() });
let createdSeries: { options: Record<string, unknown>; series: ReturnType<typeof fakeSeries> }[] = [];
let chartRemoveMock: () => void;

vi.mock("lightweight-charts", () => ({
  ColorType: { Solid: "solid" },
  CrosshairMode: { Normal: 0 },
  LineSeries: "LineSeries",
  createChart: vi.fn(() => {
    chartRemoveMock = vi.fn();
    return {
      addSeries: vi.fn((_type: string, options: Record<string, unknown>) => {
        const series = fakeSeries();
        createdSeries.push({ options, series });
        return series;
      }),
      remove: () => chartRemoveMock(),
    };
  }),
}));

import { EquityChart } from "./EquityChart";

function point(ts: string, equity: string, leverage: Record<string, number> = {}): EquityPointOut {
  return { ts, equity, wallet_balance: equity, used_margin: "0", gross_exposure: "0", leverage };
}

function renderChart(points: EquityPointOut[]) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <EquityChart exchange="gateio" interval="1h" initialCapital={100000} points={points} />
    </QueryClientProvider>,
  );
}

describe("<EquityChart />", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    createdSeries = [];
  });

  it("shows a status message instead of an empty chart when there is no data", () => {
    vi.spyOn(apiClient, "fetchKlines").mockResolvedValue([]);
    const { getByText } = renderChart([]);
    expect(getByText("没有权益曲线数据")).toBeInTheDocument();
  });

  it("always creates an equity series and a drawdown series", async () => {
    vi.spyOn(apiClient, "fetchKlines").mockResolvedValue([]);
    renderChart([point("2024-01-01T00:00:00Z", "1000"), point("2024-01-02T00:00:00Z", "1100")]);

    await waitFor(() => expect(createdSeries.length).toBeGreaterThanOrEqual(2));
    const titles = createdSeries.map((s) => s.options.title);
    expect(titles).toContain("权益");
    expect(titles).toContain("回撤");
  });

  it("creates one leverage series per symbol that ever appeared, not per sample point", async () => {
    vi.spyOn(apiClient, "fetchKlines").mockResolvedValue([]);
    renderChart([
      point("t0", "1000", { "BTC/USDT:USDT": 3 }),
      point("t1", "1000", { "BTC/USDT:USDT": 3, "ETH/USDT:USDT": 2 }),
    ]);

    await waitFor(() => {
      const titles = createdSeries.map((s) => s.options.title);
      expect(titles).toContain("BTC/USDT:USDT");
      expect(titles).toContain("ETH/USDT:USDT");
    });
  });

  it("adds a benchmark series once the benchmark klines resolve", async () => {
    vi.spyOn(apiClient, "fetchKlines").mockResolvedValue([
      { open_time: "2024-01-01T00:00:00Z", open: "100", high: "100", low: "100", close: "100", volume: "1", quote_volume: "1", trades: 1 },
    ]);
    renderChart([point("2024-01-01T00:00:00Z", "1000")]);

    await waitFor(() => {
      const titles = createdSeries.map((s) => s.options.title);
      expect(titles).toContain("基准(买入持有 BTC)");
    });
  });

  it("does not add a benchmark series when there is no benchmark history at all", async () => {
    vi.spyOn(apiClient, "fetchKlines").mockResolvedValue([]);
    renderChart([point("2024-01-01T00:00:00Z", "1000")]);

    await waitFor(() => expect(createdSeries.length).toBeGreaterThanOrEqual(2));
    const titles = createdSeries.map((s) => s.options.title);
    expect(titles).not.toContain("基准(买入持有 BTC)");
  });

  it("removes the chart on unmount", async () => {
    vi.spyOn(apiClient, "fetchKlines").mockResolvedValue([]);
    const { unmount } = renderChart([point("t0", "1000")]);
    await waitFor(() => expect(createdSeries.length).toBeGreaterThanOrEqual(2));
    unmount();
    expect(chartRemoveMock).toHaveBeenCalled();
  });
});
