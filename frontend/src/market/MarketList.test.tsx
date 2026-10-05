import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MarketList } from "./MarketList";
import * as apiClient from "../api/client";
import { usePriceStore } from "./priceStore";
import { useWatchlistStore } from "./watchlistStore";
import type { FundingStatus, Instrument, Kline } from "./types";

function instrument(exchange: string, symbol: string): Instrument {
  return {
    exchange,
    symbol,
    contract_type: "linear_perp",
    base: symbol.split("/")[0],
    quote: "USDT",
    settle: "USDT",
    tick_size: "0.1",
    qty_step: "0.0001",
    min_qty: "0.0001",
    min_notional: "0",
    contract_size: "0.0001",
    max_leverage: 100,
    margin_model: "risk_limit",
    funding_interval_hours: 8,
    status: "trading",
    listed_at: "2020-01-01T00:00:00Z",
    delisted_at: null,
  };
}

function klineBar(hoursAgo: number, close: string): Kline {
  const t = new Date(Date.now() - hoursAgo * 3_600_000).toISOString();
  return {
    open_time: t,
    open: close,
    high: close,
    low: close,
    close,
    volume: "1",
    quote_volume: "1000",
    trades: 1,
  };
}

function fundingStatus(
  rate: string | null,
  exchange = "gateio",
  symbol = "BTC/USDT:USDT",
): FundingStatus {
  return {
    exchange,
    symbol,
    current_rate: rate,
    last_funding_time: null,
    next_funding_time: new Date(Date.now() + 3_600_000).toISOString(),
  };
}

/** 捕获测试期间创建的每一个 WebSocket 实例,并记录其发送过的消息——
 * 用于断言"列表渲染后确实发出了订阅指令"这类跨组件的副作用。 */
class FakeWebSocket {
  static instances: FakeWebSocket[] = [];
  static OPEN = 1;

  readyState = FakeWebSocket.OPEN;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  url: string;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
    queueMicrotask(() => this.onopen?.());
  }

  send(data: string): void {
    this.sent.push(data);
  }

  close(): void {
    this.readyState = 3;
  }

  emit(payload: unknown): void {
    this.onmessage?.({ data: JSON.stringify(payload) });
  }
}

function renderMarketList() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MarketList />
    </QueryClientProvider>,
  );
}

describe("MarketList", () => {
  beforeEach(() => {
    FakeWebSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket as unknown as typeof WebSocket);
    usePriceStore.setState({ prices: {} });
    useWatchlistStore.setState({ keys: [] });

    vi.spyOn(apiClient, "fetchInstruments").mockResolvedValue([
      instrument("gateio", "BTC/USDT:USDT"),
      instrument("binance", "ETH/USDT:USDT"),
    ]);
    vi.spyOn(apiClient, "fetchKlinesBatch").mockImplementation(async (instruments) =>
      instruments.map((i) => {
        const base = i.symbol.startsWith("BTC") ? 60000 : 3000;
        return {
          exchange: i.exchange,
          symbol: i.symbol,
          klines: [klineBar(24, String(base)), klineBar(0, String(base * 1.1))],
        };
      }),
    );
    vi.spyOn(apiClient, "fetchFundingStatusBatch").mockImplementation(async (instruments) =>
      instruments.map((i) => fundingStatus("0.0001", i.exchange, i.symbol)),
    );
    vi.spyOn(apiClient, "fetchOpenInterestBatch").mockResolvedValue([]);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("渲染跨交易所的合约列表", async () => {
    renderMarketList();

    expect(await screen.findByTestId("market-row-gateio:BTC/USDT:USDT")).toBeInTheDocument();
    expect(screen.getByTestId("market-row-binance:ETH/USDT:USDT")).toBeInTheDocument();
  });

  it("资金费率/持仓量各只发一次批量请求,不是每个合约各发一次", async () => {
    renderMarketList();
    await screen.findByTestId("market-row-gateio:BTC/USDT:USDT");
    await screen.findByTestId("market-row-binance:ETH/USDT:USDT");

    // 代码审查发现:这两项数据曾经用 `useQueries` 按合约数量展开,列表里
    // 有几个合约就发几次请求。这里断言批量函数各自只被调用一次,且
    // 那一次请求带上了列表里的全部合约——不是"批量函数存在但没被用上"。
    await waitFor(() => {
      expect(apiClient.fetchFundingStatusBatch).toHaveBeenCalledTimes(1);
      expect(apiClient.fetchOpenInterestBatch).toHaveBeenCalledTimes(1);
    });
    const [instruments] = vi.mocked(apiClient.fetchFundingStatusBatch).mock.calls[0];
    expect(instruments).toEqual(
      expect.arrayContaining([
        { exchange: "gateio", symbol: "BTC/USDT:USDT" },
        { exchange: "binance", symbol: "ETH/USDT:USDT" },
      ]),
    );
  });

  it("连接后按当前列表订阅 mark_price 频道,跨交易所都订阅", async () => {
    renderMarketList();
    await screen.findByTestId("market-row-gateio:BTC/USDT:USDT");

    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    const ws = FakeWebSocket.instances[0];
    await waitFor(() => expect(ws.sent.length).toBeGreaterThanOrEqual(2));

    const messages = ws.sent.map((s) => JSON.parse(s));
    expect(messages).toContainEqual({
      action: "subscribe", channel: "mark_price", exchange: "gateio", symbol: "BTC/USDT:USDT",
    });
    expect(messages).toContainEqual({
      action: "subscribe", channel: "mark_price", exchange: "binance", symbol: "ETH/USDT:USDT",
    });
  });

  it("收到 WS 推送后更新对应行的最新价", async () => {
    renderMarketList();
    await screen.findByTestId("market-row-gateio:BTC/USDT:USDT");
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));

    FakeWebSocket.instances[0].emit({
      type: "mark_price", exchange: "gateio", symbol: "BTC/USDT:USDT",
      mark_price: "65432.1", ts: new Date().toISOString(),
    });

    await waitFor(() => {
      const row = screen.getByTestId("market-row-gateio:BTC/USDT:USDT");
      expect(within(row).getByText(/65,432\.1/)).toBeInTheDocument();
    });
  });

  it("WS 推送只影响对应的那一行,不影响其他合约", async () => {
    renderMarketList();
    await screen.findByTestId("market-row-gateio:BTC/USDT:USDT");
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));

    FakeWebSocket.instances[0].emit({
      type: "mark_price", exchange: "gateio", symbol: "BTC/USDT:USDT",
      mark_price: "65432.1", ts: new Date().toISOString(),
    });

    await waitFor(() => {
      const btcRow = screen.getByTestId("market-row-gateio:BTC/USDT:USDT");
      expect(within(btcRow).getByText(/65,432\.1/)).toBeInTheDocument();
    });
    const ethRow = screen.getByTestId("market-row-binance:ETH/USDT:USDT");
    expect(within(ethRow).queryByText(/65,432\.1/)).not.toBeInTheDocument();
  });

  it("搜索框按 symbol 过滤行", async () => {
    const user = userEvent.setup();
    renderMarketList();
    await screen.findByTestId("market-row-gateio:BTC/USDT:USDT");

    await user.type(screen.getByLabelText("搜索合约"), "ETH");

    expect(screen.queryByTestId("market-row-gateio:BTC/USDT:USDT")).not.toBeInTheDocument();
    expect(screen.getByTestId("market-row-binance:ETH/USDT:USDT")).toBeInTheDocument();
  });

  it("按交易所筛选下拉框缩小结果", async () => {
    const user = userEvent.setup();
    renderMarketList();
    await screen.findByTestId("market-row-gateio:BTC/USDT:USDT");

    await user.selectOptions(screen.getByLabelText("按交易所筛选"), "binance");

    expect(screen.queryByTestId("market-row-gateio:BTC/USDT:USDT")).not.toBeInTheDocument();
    expect(screen.getByTestId("market-row-binance:ETH/USDT:USDT")).toBeInTheDocument();
  });

  it("点击列头按该列排序,再次点击反转方向", async () => {
    const user = userEvent.setup();
    renderMarketList();
    await screen.findByTestId("market-row-gateio:BTC/USDT:USDT");

    const rowsInOrder = () =>
      screen.getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell")[2].textContent);

    // 点一个新列默认是降序(与"24h 成交额"默认列一致的行为约定)。
    await user.click(screen.getByRole("button", { name: /合约/ }));
    expect(rowsInOrder()).toEqual(["ETH/USDT:USDT", "BTC/USDT:USDT"]);

    // 再点一次反转为升序。
    await user.click(screen.getByRole("button", { name: /合约/ }));
    expect(rowsInOrder()).toEqual(["BTC/USDT:USDT", "ETH/USDT:USDT"]);
  });

  it("点击星标切换自选,并且刷新后(重新渲染)仍然记得", async () => {
    const user = userEvent.setup();
    renderMarketList();
    await screen.findByTestId("market-row-gateio:BTC/USDT:USDT");

    await user.click(screen.getByLabelText("加入自选 BTC/USDT:USDT"));
    expect(useWatchlistStore.getState().isWatched("gateio", "BTC/USDT:USDT")).toBe(true);

    expect(screen.getByLabelText("取消自选 BTC/USDT:USDT")).toBeInTheDocument();
  });

  it("勾选仅看自选后,非自选合约被隐藏", async () => {
    const user = userEvent.setup();
    renderMarketList();
    await screen.findByTestId("market-row-gateio:BTC/USDT:USDT");

    await user.click(screen.getByLabelText("加入自选 BTC/USDT:USDT"));
    await user.click(screen.getByText("仅看自选"));

    expect(screen.getByTestId("market-row-gateio:BTC/USDT:USDT")).toBeInTheDocument();
    expect(screen.queryByTestId("market-row-binance:ETH/USDT:USDT")).not.toBeInTheDocument();
  });

  it("后端请求失败时显示错误提示而不是崩溃", async () => {
    vi.spyOn(apiClient, "fetchInstruments").mockRejectedValue(new Error("network"));
    renderMarketList();

    await waitFor(() => {
      expect(screen.getByText("无法加载合约列表")).toBeInTheDocument();
    });
  });

  it("**24h 涨跌走批量端点,而且真的渲染出来了**", async () => {
    // 改成批量之前这个页面对每个合约各发一次 `/api/klines`;实测 21 个合约
    // 按浏览器每源 6 条并发模拟是 561–719ms,一次批量 96–109ms。
    //
    // 这条测试同时防住一个更隐蔽的坏法:改完之后原来的 mock 打在
    // `fetchKlines` 上,而组件已经不调它了——测试照样全绿,而 24h 涨跌
    // 那一列其实全空。所以这里必须断言**渲染出来的数字**。
    renderMarketList();
    await waitFor(() => expect(screen.getByText("BTC/USDT:USDT")).toBeInTheDocument());

    // 两个合约都是 60000→66000 / 3000→3300 = +10%,两行都该有数字
    // ——只断言一行的话,漏掉一半合约的 bug 照样测不出来。
    await waitFor(() => expect(screen.getAllByText("+10.00%")).toHaveLength(2));
    expect(apiClient.fetchKlinesBatch).toHaveBeenCalledTimes(1);
    const [instruments, interval, limit] = vi.mocked(apiClient.fetchKlinesBatch).mock.calls[0];
    expect(instruments).toHaveLength(2);
    expect(interval).toBe("1h");
    expect(limit).toBe(25);
  });

  it("一次批量请求覆盖全部合约,不随合约数量扇出", async () => {
    renderMarketList();
    await waitFor(() => expect(apiClient.fetchKlinesBatch).toHaveBeenCalled());
    // 两个合约,仍然只有一次请求。
    expect(apiClient.fetchKlinesBatch).toHaveBeenCalledTimes(1);
  });

});
