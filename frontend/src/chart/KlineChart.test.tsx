import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as apiClient from "../api/client";
import type { Kline } from "../market/types";

/** `lightweight-charts` 用 canvas 画图,jsdom 没有 canvas——组件测试的目标
 * 不是"图表画得对不对"(那是浏览器验证的职责),而是"组件围绕图表库调对了
 * 参数":周期切换时用新周期重新拉数据、滚到起点附近时用正确的 `end` 翻页、
 * 勾选指标时确实调了 `applyOptions({visible})`。把整个库替换成一个记录调用
 * 参数的假实现,断言就能精确落在这些"组件自己的逻辑"上。
 */
const fakeSeries = () => ({
  setData: vi.fn(),
  applyOptions: vi.fn(),
  update: vi.fn(),
});

let createdSeries: ReturnType<typeof fakeSeries>[] = [];
let crosshairHandler: ((param: unknown) => void) | undefined;
let rangeHandler: ((range: { from: number; to: number } | null) => void) | undefined;
let chartRemoveMock: () => void;

vi.mock("lightweight-charts", () => {
  return {
    ColorType: { Solid: "solid" },
    CrosshairMode: { Normal: 0 },
    CandlestickSeries: "CandlestickSeries",
    LineSeries: "LineSeries",
    HistogramSeries: "HistogramSeries",
    createChart: vi.fn(() => {
      chartRemoveMock = vi.fn();
      return {
        addSeries: vi.fn(() => {
          const s = fakeSeries();
          createdSeries.push(s);
          return s;
        }),
        subscribeCrosshairMove: vi.fn((handler: (param: unknown) => void) => {
          crosshairHandler = handler;
        }),
        timeScale: () => ({
          subscribeVisibleLogicalRangeChange: vi.fn(
            (handler: (range: { from: number; to: number } | null) => void) => {
              rangeHandler = handler;
            },
          ),
        }),
        remove: () => chartRemoveMock(),
      };
    }),
  };
});

import { KlineChart } from "./KlineChart";

function kline(hoursAgo: number, close: string): Kline {
  const t = new Date(Date.now() - hoursAgo * 3_600_000).toISOString();
  return {
    open_time: t, open: close, high: close, low: close, close,
    volume: "1", quote_volume: "1", trades: 1,
  };
}

function renderChart(exchange = "gateio", symbol = "BTC/USDT:USDT") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <KlineChart exchange={exchange} symbol={symbol} />
    </QueryClientProvider>,
  );
}

describe("KlineChart", () => {
  beforeEach(() => {
    createdSeries = [];
    crosshairHandler = undefined;
    rangeHandler = undefined;
    // 300 根 = 组件的 INITIAL_LOAD:满页意味着"可能还有更早的历史",
    // 组件据此决定是否允许翻页加载——用不足一页的数据会让"还有没有更多"
    // 的判断恒为否,后面翻页加载的测试就测不到真实路径。
    vi.spyOn(apiClient, "fetchKlines").mockResolvedValue(
      Array.from({ length: 300 }, (_, i) => kline(300 - i, String(60000 + i))),
    );
    vi.spyOn(apiClient, "fetchFundingRates").mockResolvedValue([]);
    vi.spyOn(apiClient, "fetchOpenInterestHistory").mockResolvedValue([]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("挂载时创建图表并渲染画布容器", async () => {
    renderChart();
    expect(screen.getByTestId("kline-chart-canvas")).toBeInTheDocument();
    await waitFor(() => expect(apiClient.fetchKlines).toHaveBeenCalled());
  });

  it("初始加载用默认周期 1h", async () => {
    renderChart();
    await waitFor(() => {
      expect(apiClient.fetchKlines).toHaveBeenCalledWith(
        "gateio", "BTC/USDT:USDT", "1h", 300,
      );
    });
  });

  it("点击周期按钮切换后,用新周期重新拉取数据", async () => {
    const user = userEvent.setup();
    renderChart();
    await waitFor(() => expect(apiClient.fetchKlines).toHaveBeenCalled());

    await user.click(screen.getByRole("button", { name: "4h" }));

    await waitFor(() => {
      expect(apiClient.fetchKlines).toHaveBeenCalledWith(
        "gateio", "BTC/USDT:USDT", "4h", 300,
      );
    });
  });

  it("切换周期后按钮的选中态随之更新", async () => {
    const user = userEvent.setup();
    renderChart();
    const oneHourButton = screen.getByRole("button", { name: "1h" });
    await waitFor(() => expect(oneHourButton).toHaveAttribute("aria-pressed", "true"));

    const fourHourButton = screen.getByRole("button", { name: "4h" });
    await user.click(fourHourButton);

    expect(fourHourButton).toHaveAttribute("aria-pressed", "true");
    expect(oneHourButton).toHaveAttribute("aria-pressed", "false");
  });

  it("滚动到接近数据起点时,用最早一根的时间作为 end 翻页加载更多历史", async () => {
    renderChart();
    await waitFor(() => expect(apiClient.fetchKlines).toHaveBeenCalledTimes(1));
    // 等到蜡烛图数据真正落进 state(不只是 fetch 被调用),否则
    // `loadMoreHistory` 会因为 `barsRef.current` 还是空数组而提前返回。
    await waitFor(() => expect(createdSeries[0]?.setData).toHaveBeenCalledWith(
      expect.arrayContaining([expect.anything()]),
    ));

    const older = Array.from({ length: 200 }, (_, i) => kline(300 - i, String(59000 + i)));
    vi.mocked(apiClient.fetchKlines).mockResolvedValueOnce(older);

    // 模拟用户把可视区间拖到离数据起点很近的地方(from=5 < 阈值 20)。
    expect(rangeHandler).toBeDefined();
    rangeHandler?.({ from: 5, to: 50 });

    await waitFor(() => expect(apiClient.fetchKlines).toHaveBeenCalledTimes(2));
    const secondCall = vi.mocked(apiClient.fetchKlines).mock.calls[1];
    expect(secondCall[0]).toBe("gateio");
    expect(secondCall[2]).toBe("1h");
    expect(secondCall[4]).toEqual({ end: expect.any(String) });
  });

  it("可视区间未接近起点时不触发翻页加载", async () => {
    renderChart();
    await waitFor(() => expect(apiClient.fetchKlines).toHaveBeenCalledTimes(1));

    rangeHandler?.({ from: 100, to: 150 });

    await new Promise((r) => setTimeout(r, 50));
    expect(apiClient.fetchKlines).toHaveBeenCalledTimes(1);
  });

  it("勾选/取消 MA 会切换对应系列的 visible", async () => {
    const user = userEvent.setup();
    renderChart();
    await waitFor(() => expect(createdSeries.length).toBeGreaterThan(0));

    const maCheckbox = screen.getByLabelText("MA");
    expect(maCheckbox).toBeChecked(); // 默认开启

    await user.click(maCheckbox);
    // 三条 MA 线是最先创建的三个系列(candlestick 之后)。
    const maSeries = createdSeries.slice(1, 4);
    for (const s of maSeries) {
      expect(s.applyOptions).toHaveBeenCalledWith({ visible: false });
    }
  });

  it("MACD 默认关闭,勾选后打开三条相关系列", async () => {
    const user = userEvent.setup();
    renderChart();
    await waitFor(() => expect(createdSeries.length).toBeGreaterThan(0));

    const macdCheckbox = screen.getByLabelText("MACD");
    expect(macdCheckbox).not.toBeChecked();

    await user.click(macdCheckbox);
    // MACD 三条线是第 5-7 个系列(candlestick + 3×MA 之后)。
    const macdSeries = createdSeries.slice(4, 7);
    for (const s of macdSeries) {
      expect(s.applyOptions).toHaveBeenCalledWith({ visible: true });
    }
  });

  it("十字光标移动到某个时间点时更新 OHLC 读数", async () => {
    renderChart();
    await waitFor(() => expect(crosshairHandler).toBeDefined());

    const candleSeries = createdSeries[0];
    const seriesData = new Map([[candleSeries, { open: 1, high: 2, low: 0.5, close: 1.5 }]]);
    crosshairHandler?.({ time: 1735689600, seriesData });

    await waitFor(() => {
      expect(screen.getByTestId("crosshair-reading")).toHaveTextContent("O 1");
      expect(screen.getByTestId("crosshair-reading")).toHaveTextContent("C 1.5");
    });
  });

  it("十字光标移出图表区域时清空读数", async () => {
    renderChart();
    await waitFor(() => expect(crosshairHandler).toBeDefined());

    const candleSeries = createdSeries[0];
    crosshairHandler?.({
      time: 1735689600,
      seriesData: new Map([[candleSeries, { open: 1, high: 2, low: 0.5, close: 1.5 }]]),
    });
    await waitFor(() => expect(screen.getByTestId("crosshair-reading")).toBeInTheDocument());

    crosshairHandler?.({ time: undefined, seriesData: new Map() });
    await waitFor(() => {
      expect(screen.queryByTestId("crosshair-reading")).not.toBeInTheDocument();
    });
  });

  it("切换标的时重新拉取该标的的数据", async () => {
    const { rerender } = renderChart("gateio", "BTC/USDT:USDT");
    await waitFor(() => expect(apiClient.fetchKlines).toHaveBeenCalledTimes(1));

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    rerender(
      <QueryClientProvider client={queryClient}>
        <KlineChart exchange="binance" symbol="ETH/USDT:USDT" />
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(apiClient.fetchKlines).toHaveBeenCalledWith(
        "binance", "ETH/USDT:USDT", "1h", 300,
      );
    });
  });
});
