import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BacktestForm } from "./BacktestForm";
import * as apiClient from "../api/client";
import type { BacktestDetailOut, BacktestSummaryOut, StrategyOut } from "./types";
import type { Instrument } from "../market/types";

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

const MOMENTUM: StrategyOut = {
  key: "momentum_rotation",
  display_name: "动量轮动",
  description: "按过去 N 根 bar 的累计收益打分",
  params_schema: {
    top_n: { type: "int", default: 3, description: "做多标的数" },
    rebalance: { type: "period", default: "1d", description: "调仓周期" },
    weighting: { type: "weighting", default: "equal", description: "权重方案" },
    leverage: { type: "decimal", default: "1", description: "目标组合杠杆" },
    allow_short: { type: "bool", default: false, description: "是否做空" },
    lookback: { type: "int", default: 60, description: "历史 bar 数" },
  },
};

const FUNDING_CARRY: StrategyOut = {
  key: "funding_carry",
  display_name: "资金费率套利",
  description: "做多资金费率最负的合约",
  params_schema: {
    top_n: { type: "int", default: 3, description: "做多标的数" },
    rebalance: { type: "period", default: "8h", description: "调仓周期" },
    weighting: { type: "weighting", default: "equal", description: "权重方案" },
    leverage: { type: "decimal", default: "1", description: "目标组合杠杆" },
    allow_short: { type: "bool", default: false, description: "是否做空" },
  },
};

function summary(overrides: Partial<BacktestSummaryOut> = {}): BacktestSummaryOut {
  return {
    id: 1,
    status: "pending",
    progress_pct: 0,
    strategy_id: 1,
    universe_id: 1,
    start: "2024-01-01T00:00:00Z",
    end: "2024-06-01T00:00:00Z",
    initial_capital: "100000",
    created_at: "2026-01-01T00:00:00Z",
    finished_at: null,
    error: null,
    ...overrides,
  };
}

function renderForm(onCompleted?: (id: number) => void) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <BacktestForm onCompleted={onCompleted} />
    </QueryClientProvider>,
  );
}

async function fillMinimumValidForm(): Promise<void> {
  // 交易所默认选中按字母序排第一个的("binance",因为它在 "gateio" 前面),
  // 不是 BTC 所在的 gateio——显式切换过去,而不是依赖巧合的默认值。
  await userEvent.selectOptions(screen.getByLabelText("交易所"), "gateio");
  await userEvent.type(screen.getByLabelText("起始日期"), "2024-01-01");
  await userEvent.type(screen.getByLabelText("结束日期"), "2024-06-01");
  await userEvent.type(screen.getByLabelText("Maker 费率"), "-0.0001");
  await userEvent.type(screen.getByLabelText("Taker 费率"), "0.00075");
  // 滑点现在也是必填(此前预填 0 且不校验)——最小可提交表单必须包含它。
  await userEvent.type(screen.getByLabelText("滑点(bps)"), "5");
  await userEvent.click(screen.getByLabelText("BTC/USDT:USDT"));
}

describe("<BacktestForm />", () => {
  beforeEach(() => {
    vi.spyOn(apiClient, "fetchStrategies").mockResolvedValue([MOMENTUM, FUNDING_CARRY]);
    vi.spyOn(apiClient, "fetchInstruments").mockResolvedValue([
      instrument("gateio", "BTC/USDT:USDT"),
      instrument("gateio", "ETH/USDT:USDT"),
      instrument("binance", "SOL/USDT:USDT"),
    ]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("defaults to the first strategy with its schema defaults pre-filled", async () => {
    renderForm();
    await waitFor(() => expect(screen.getByLabelText("top_n")).toBeInTheDocument());
    expect(screen.getByLabelText("top_n")).toHaveValue(3);
    expect(screen.getByLabelText("rebalance")).toHaveValue("1d");
  });

  it("lists only symbols belonging to the selected exchange", async () => {
    renderForm();
    // 默认选中按字母序排第一的交易所("binance"),此时只该看到 SOL。
    await waitFor(() => expect(screen.getByLabelText("SOL/USDT:USDT")).toBeInTheDocument());
    expect(screen.queryByLabelText("BTC/USDT:USDT")).not.toBeInTheDocument();

    await userEvent.selectOptions(screen.getByLabelText("交易所"), "gateio");

    // 切到 gateio 后反过来:只见 BTC/ETH,SOL 消失(且已选合约被清空,
    // 不会带着一个新交易所下不存在的符号去提交)。
    await waitFor(() => expect(screen.getByLabelText("BTC/USDT:USDT")).toBeInTheDocument());
    expect(screen.getByLabelText("ETH/USDT:USDT")).toBeInTheDocument();
    expect(screen.queryByLabelText("SOL/USDT:USDT")).not.toBeInTheDocument();
  });

  it("resets strategy params to the new strategy's own defaults on switch — not the old strategy's leftover values", async () => {
    renderForm();
    await waitFor(() => expect(screen.getByLabelText("rebalance")).toHaveValue("1d"));

    // 先把当前策略(动量轮动)的 rebalance 改掉,证明切换后不是"残留旧值"。
    const rebalanceInput = screen.getByLabelText("rebalance");
    await userEvent.clear(rebalanceInput);
    await userEvent.type(rebalanceInput, "4h");
    expect(screen.getByLabelText("rebalance")).toHaveValue("4h");

    await userEvent.selectOptions(screen.getByLabelText("策略"), "funding_carry");

    // 资金费率套利的默认周期是 8h,不是动量轮动改过的 4h,也不是动量轮动原本的 1d。
    await waitFor(() => expect(screen.getByLabelText("rebalance")).toHaveValue("8h"));
  });

  it("disables submit until the form is valid, and re-enables once it is", async () => {
    renderForm();
    await waitFor(() => expect(screen.getByLabelText("SOL/USDT:USDT")).toBeInTheDocument());

    expect(screen.getByRole("button", { name: /开始回测/ })).toBeDisabled();
    await fillMinimumValidForm();
    await waitFor(() => expect(screen.getByRole("button", { name: /开始回测/ })).toBeEnabled());
  });

  it("submits the built request and shows the returned id", async () => {
    const createSpy = vi.spyOn(apiClient, "createBacktest").mockResolvedValue(summary());
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue({
      ...summary(),
      params: {},
      fee_config: {},
      slippage_config: {},
      result: null,
    } as BacktestDetailOut);

    renderForm();
    await waitFor(() => expect(screen.getByLabelText("SOL/USDT:USDT")).toBeInTheDocument());
    await fillMinimumValidForm();
    await userEvent.click(screen.getByRole("button", { name: /开始回测/ }));

    await waitFor(() => expect(screen.getByTestId("backtest-progress")).toHaveTextContent("#1"));
    expect(createSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        strategy_key: "momentum_rotation",
        symbols: ["BTC/USDT:USDT"],
        start: "2024-01-01T00:00:00Z",
        end: "2024-06-01T00:00:00Z",
        fee_config: { maker_fee: "-0.0001", taker_fee: "0.00075", liquidation_fee_rate: "0" },
      }),
    );
  });

  it("polls until the run leaves pending/running, then calls onCompleted", async () => {
    vi.spyOn(apiClient, "createBacktest").mockResolvedValue(summary({ status: "pending" }));
    const fetchSpy = vi
      .spyOn(apiClient, "fetchBacktest")
      .mockResolvedValueOnce({
        ...summary({ status: "running", progress_pct: 0 }),
        params: {},
        fee_config: {},
        slippage_config: {},
        result: null,
      } as BacktestDetailOut)
      .mockResolvedValue({
        ...summary({ status: "completed", progress_pct: 100 }),
        params: {},
        fee_config: {},
        slippage_config: {},
        result: null,
      } as BacktestDetailOut);

    const onCompleted = vi.fn();
    renderForm(onCompleted);
    await waitFor(() => expect(screen.getByLabelText("SOL/USDT:USDT")).toBeInTheDocument());
    await fillMinimumValidForm();
    await userEvent.click(screen.getByRole("button", { name: /开始回测/ }));

    // 组件按真实的 1s 间隔轮询(未打桩计时器),等到状态变成 completed 至少
    // 要跨过一次那个间隔——默认 1000ms 的 waitFor 超时和它几乎撞在一起,
    // 给够余量避免偶发超时。
    await waitFor(() => expect(onCompleted).toHaveBeenCalledWith(1), { timeout: 3000 });
    expect(fetchSpy.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(screen.getByTestId("backtest-progress")).toHaveTextContent("completed");
  });

  it("keeps polling while the tab is in the background — found via real browser verification", async () => {
    // TanStack Query 默认在 `document.visibilityState !== "visible"` 时暂停
    // `refetchInterval`(省电)。真实浏览器验证时踩到了这个坑:提交回测后
    // 自动化标签页处于后台,进度永远停在提交那一刻的 "pending (0%)",尽管
    // 后端早就跑完了。这条用例把标签页钉在 hidden,证明轮询依然继续——
    // `refetchIntervalInBackground: true` 就是为它加的。
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => "hidden",
    });
    document.dispatchEvent(new Event("visibilitychange"));

    vi.spyOn(apiClient, "createBacktest").mockResolvedValue(summary({ status: "pending" }));
    const fetchSpy = vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue({
      ...summary({ status: "pending", progress_pct: 0 }),
      params: {},
      fee_config: {},
      slippage_config: {},
      result: null,
    } as BacktestDetailOut);

    renderForm();
    await waitFor(() => expect(screen.getByLabelText("SOL/USDT:USDT")).toBeInTheDocument());
    await fillMinimumValidForm();
    await userEvent.click(screen.getByRole("button", { name: /开始回测/ }));

    await waitFor(() => expect(fetchSpy.mock.calls.length).toBeGreaterThanOrEqual(1));
    const callsAfterFirstFetch = fetchSpy.mock.calls.length;
    await waitFor(() => expect(fetchSpy.mock.calls.length).toBeGreaterThan(callsAfterFirstFetch), {
      timeout: 3000,
    });

    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => "visible",
    });
  });

  it("shows the full error text inline when the run fails", async () => {
    vi.spyOn(apiClient, "createBacktest").mockResolvedValue(summary());
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue({
      ...summary({ status: "failed", error: "标的池里没有任何合约在请求的时间区间内有 K 线数据" }),
      params: {},
      fee_config: {},
      slippage_config: {},
      result: null,
    } as BacktestDetailOut);

    renderForm();
    await waitFor(() => expect(screen.getByLabelText("SOL/USDT:USDT")).toBeInTheDocument());
    await fillMinimumValidForm();
    await userEvent.click(screen.getByRole("button", { name: /开始回测/ }));

    await waitFor(() =>
      expect(screen.getByText(/标的池里没有任何合约在请求的时间区间内有 K 线数据/)).toBeInTheDocument(),
    );
  });

  it("surfaces a submission-time error from the API (e.g. unknown symbol) without crashing", async () => {
    vi.spyOn(apiClient, "createBacktest").mockRejectedValue(new Error("未知合约:gateio/BTC/USDT:USDT"));

    renderForm();
    await waitFor(() => expect(screen.getByLabelText("SOL/USDT:USDT")).toBeInTheDocument());
    await fillMinimumValidForm();
    await userEvent.click(screen.getByRole("button", { name: /开始回测/ }));

    await waitFor(() => expect(screen.getByText(/未知合约/)).toBeInTheDocument());
  });
});

describe("<BacktestForm /> 滑点", () => {
  beforeEach(() => {
    vi.spyOn(apiClient, "fetchStrategies").mockResolvedValue([MOMENTUM, FUNDING_CARRY]);
    vi.spyOn(apiClient, "fetchInstruments").mockResolvedValue([
      instrument("gateio", "BTC/USDT:USDT"),
    ]);
  });

  afterEach(() => vi.restoreAllMocks());

  it("默认不再预填 0——它必须是一次决定", async () => {
    renderForm();
    await waitFor(() => expect(screen.getByLabelText("滑点(bps)")).toBeInTheDocument());
    expect(screen.getByLabelText("滑点(bps)")).toHaveValue("");
  });

  it("填 0 时当面说清楚它意味着什么", async () => {
    // 值是合法的,所以不是报错——但使用者应当知道自己选了什么。
    renderForm();
    await waitFor(() => expect(screen.getByLabelText("滑点(bps)")).toBeInTheDocument());
    await userEvent.type(screen.getByLabelText("滑点(bps)"), "0");

    expect(screen.getByTestId("zero-slippage-warning")).toHaveTextContent("理想价格");
  });

  it("填了正常值就不再提示", async () => {
    renderForm();
    await waitFor(() => expect(screen.getByLabelText("滑点(bps)")).toBeInTheDocument());
    await userEvent.type(screen.getByLabelText("滑点(bps)"), "5");

    expect(screen.queryByTestId("zero-slippage-warning")).not.toBeInTheDocument();
  });
});

describe("<BacktestForm /> 参数扫描模式(功能 #5)", () => {
  beforeEach(() => {
    vi.spyOn(apiClient, "fetchStrategies").mockResolvedValue([MOMENTUM, FUNDING_CARRY]);
    vi.spyOn(apiClient, "fetchInstruments").mockResolvedValue([
      instrument("gateio", "BTC/USDT:USDT"),
      instrument("binance", "SOL/USDT:USDT"),
    ]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  function renderSweepForm(onSweepCreated?: (id: number) => void) {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <QueryClientProvider client={queryClient}>
        <BacktestForm onSweepCreated={onSweepCreated} />
      </QueryClientProvider>,
    );
  }

  async function switchToSweep(): Promise<void> {
    await waitFor(() => expect(screen.getByLabelText("模式")).toBeInTheDocument());
    await userEvent.selectOptions(screen.getByLabelText("模式"), "sweep");
  }

  it("只为可扫的参数提供取值输入框", async () => {
    // bool/weighting 只有两三个取值,"扫"它等于跑两次,列出来只是噪音。
    renderSweepForm();
    await switchToSweep();

    expect(screen.getByLabelText("top_n 取值")).toBeInTheDocument();
    expect(screen.getByLabelText("rebalance 取值")).toBeInTheDocument();
    expect(screen.getByLabelText("lookback 取值")).toBeInTheDocument();
    expect(screen.queryByLabelText("allow_short 取值")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("weighting 取值")).not.toBeInTheDocument();
  });

  it("实时显示组合数,让人在提交前就看见自己按下的是多大一个按钮", async () => {
    renderSweepForm();
    await switchToSweep();

    await userEvent.type(screen.getByLabelText("top_n 取值"), "1,2,3");
    await userEvent.type(screen.getByLabelText("lookback 取值"), "20,60");
    expect(screen.getByTestId("sweep-combination-count")).toHaveTextContent("6 次回测");
  });

  it("组合数超过上限时拒绝提交并说明原因", async () => {
    renderSweepForm();
    await switchToSweep();
    await fillMinimumValidForm();
    await userEvent.type(screen.getByLabelText("扫描名称"), "太大了");
    await userEvent.type(screen.getByLabelText("top_n 取值"), "1,2,3,4,5,6,7,8,9");
    await userEvent.type(screen.getByLabelText("lookback 取值"), "10,20,30,40,50,60,70,80,90");

    expect(screen.getByTestId("sweep-combination-count")).toHaveTextContent("81");
    expect(screen.getByRole("button", { name: /开始扫描/ })).toBeDisabled();
  });

  it("空网格不能提交——那和单次回测没有区别", async () => {
    renderSweepForm();
    await switchToSweep();
    await fillMinimumValidForm();
    await userEvent.type(screen.getByLabelText("扫描名称"), "空的");

    expect(screen.getByRole("button", { name: /开始扫描/ })).toBeDisabled();
    expect(screen.getByTestId("sweep-combination-count")).toHaveTextContent("至少");
  });

  it("没起名字不能提交", async () => {
    renderSweepForm();
    await switchToSweep();
    await fillMinimumValidForm();
    await userEvent.type(screen.getByLabelText("top_n 取值"), "1,2");

    expect(screen.getByRole("button", { name: /开始扫描/ })).toBeDisabled();
  });

  it("提交的请求体里网格与固定参数各就各位", async () => {
    const createSweep = vi
      .spyOn(apiClient, "createSweep")
      .mockResolvedValue({
        id: 7,
        name: "调 top_n",
        strategy_key: "momentum_rotation",
        grid: { top_n: [1, 2] },
        created_at: "2026-01-01T00:00:00Z",
        total_points: 2,
        completed_points: 0,
        failed_points: 0,
      });
    const onSweepCreated = vi.fn();

    renderSweepForm(onSweepCreated);
    await switchToSweep();
    await fillMinimumValidForm();
    await userEvent.type(screen.getByLabelText("扫描名称"), "调 top_n");
    await userEvent.type(screen.getByLabelText("top_n 取值"), "1,2");

    await userEvent.click(screen.getByRole("button", { name: /开始扫描/ }));

    await waitFor(() => expect(createSweep).toHaveBeenCalled());
    const body = createSweep.mock.calls[0][0];
    expect(body.name).toBe("调 top_n");
    expect(body.grid).toEqual({ top_n: [1, 2] });
    // 没被扫的参数仍然要以固定值传过去,否则策略拿不到完整参数。
    expect(body.strategy_params.lookback).toBe(60);
    expect(body.symbols).toEqual(["BTC/USDT:USDT"]);

    // 扫描没有"就地看进度"这一步——几十个点的进度只有结果表读得懂。
    await waitFor(() => expect(onSweepCreated).toHaveBeenCalledWith(7));
  });

  it("切换策略时清空网格,避免残留一个新策略不认识的参数名", async () => {
    renderSweepForm();
    await switchToSweep();
    await userEvent.type(screen.getByLabelText("lookback 取值"), "20,60");
    expect(screen.getByTestId("sweep-combination-count")).toHaveTextContent("2 次回测");

    // funding_carry 没有 lookback 这个参数。
    await userEvent.selectOptions(screen.getByLabelText("策略"), "funding_carry");
    expect(screen.queryByLabelText("lookback 取值")).not.toBeInTheDocument();
    expect(screen.getByLabelText("top_n 取值")).toHaveValue("");
  });
});
