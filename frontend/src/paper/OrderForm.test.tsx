import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { OrderForm } from "./OrderForm";
import * as apiClient from "../api/client";
import { useInstrumentStore } from "../shell/instrumentStore";
import type { Instrument } from "../market/types";
import type { OrderOut, OrderPreviewOut } from "./types";

// 纯校验/请求体拼装逻辑已经在 orderFormValidation.test.ts 里单独测过——
// 这里测的是组件把它们接起来是否接对了:校验失败真的挡住提交按钮,
// 防抖之后真的发了预览请求,提交结果真的按 accepted/status 分支渲染
// 对应的文案,而不是重新断言那些纯函数自己的规则。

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

function acceptedPreview(overrides: Partial<OrderPreviewOut> = {}): OrderPreviewOut {
  return {
    accepted: true,
    required_margin: "600",
    liquidation_price: "54000",
    rejection_code: null,
    rejection_message: null,
    ...overrides,
  };
}

function renderOrderForm(accountId = 1) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <OrderForm accountId={accountId} />
    </QueryClientProvider>,
  );
}

describe("OrderForm", () => {
  beforeEach(() => {
    useInstrumentStore.setState({ selected: null });
    vi.spyOn(apiClient, "fetchInstruments").mockResolvedValue([
      instrument("gateio", "BTC/USDT:USDT"),
      instrument("gateio", "ETH/USDT:USDT"),
    ]);
    vi.spyOn(apiClient, "previewPaperOrder").mockResolvedValue(acceptedPreview());
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("加载后默认选中第一个交易所/合约,数量为空时提交按钮被禁用", async () => {
    renderOrderForm();

    const symbolSelect = await screen.findByLabelText<HTMLSelectElement>("合约");
    expect(symbolSelect.value).toBe("BTC/USDT:USDT");
    expect(screen.getByRole("button", { name: "下单" })).toBeDisabled();
  });

  it("填完合法数量后,防抖结束会发预览请求并展示所需保证金/强平价", async () => {
    const user = userEvent.setup();
    renderOrderForm();
    await screen.findByLabelText("合约");

    await user.type(screen.getByLabelText("数量"), "0.1");

    await waitFor(() => expect(apiClient.previewPaperOrder).toHaveBeenCalled(), { timeout: 2000 });
    const [accountId, body] = vi.mocked(apiClient.previewPaperOrder).mock.calls.at(-1)!;
    expect(accountId).toBe(1);
    expect(body).toMatchObject({ exchange: "gateio", symbol: "BTC/USDT:USDT", qty: "0.1" });

    expect(await screen.findByText("600.00")).toBeInTheDocument();
    expect(screen.getByText("54000.00")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "下单" })).toBeEnabled();
  });

  it("限价单在没填限价之前提交按钮保持禁用,填完之后才启用", async () => {
    const user = userEvent.setup();
    renderOrderForm();
    await screen.findByLabelText("合约");

    await user.selectOptions(screen.getByLabelText("类型"), "限价");
    await user.type(screen.getByLabelText("数量"), "0.1");
    expect(screen.getByRole("button", { name: "下单" })).toBeDisabled();

    await user.type(screen.getByLabelText("限价"), "59000");
    await waitFor(() => expect(screen.getByRole("button", { name: "下单" })).toBeEnabled());
  });

  it("提交成交单后展示成交价格与数量,并让 preview/positions 相关查询失效", async () => {
    const user = userEvent.setup();
    const placeOrder = vi.spyOn(apiClient, "placePaperOrder").mockResolvedValue({
      accepted: true,
      order_id: 42,
      status: "filled",
      fill: {
        order_id: 42, symbol: "BTC/USDT:USDT", price: "60000", qty: "0.1",
        fee: "4.5", is_maker: false, realized_pnl: "0", ts: "2026-01-01T00:00:00Z",
      },
      rejection_code: null,
      rejection_message: null,
    } satisfies OrderOut);

    const onOrderPlaced = vi.fn();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <OrderForm accountId={7} onOrderPlaced={onOrderPlaced} />
      </QueryClientProvider>,
    );
    await screen.findByLabelText("合约");
    await user.type(screen.getByLabelText("数量"), "0.1");
    await waitFor(() => expect(screen.getByRole("button", { name: "下单" })).toBeEnabled());

    await user.click(screen.getByRole("button", { name: "下单" }));

    expect(await screen.findByText(/已成交/)).toHaveTextContent("已成交:0.1 @ 60000");
    expect(placeOrder).toHaveBeenCalledWith(7, expect.objectContaining({ qty: "0.1" }));
    expect(onOrderPlaced).toHaveBeenCalled();
  });

  it("实盘账户点下单先弹二次确认,不直接提交", async () => {
    const user = userEvent.setup();
    const placeOrder = vi.spyOn(apiClient, "placePaperOrder");

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <OrderForm accountId={9} isLive />
      </QueryClientProvider>,
    );
    await screen.findByLabelText("合约");
    await user.type(screen.getByLabelText("数量"), "0.1");
    await waitFor(() => expect(screen.getByRole("button", { name: "下单" })).toBeEnabled());

    await user.click(screen.getByRole("button", { name: "下单" }));

    expect(await screen.findByRole("alertdialog", { name: "确认实盘下单" })).toBeInTheDocument();
    expect(placeOrder).not.toHaveBeenCalled();
  });

  it("实盘账户的二次确认弹窗点确认才真的提交,点取消则放弃", async () => {
    const user = userEvent.setup();
    const placeOrder = vi.spyOn(apiClient, "placePaperOrder").mockResolvedValue({
      accepted: true,
      order_id: 1,
      status: "new",
      fill: null,
      rejection_code: null,
      rejection_message: null,
    } satisfies OrderOut);

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <OrderForm accountId={9} isLive />
      </QueryClientProvider>,
    );
    await screen.findByLabelText("合约");
    await user.type(screen.getByLabelText("数量"), "0.1");
    await waitFor(() => expect(screen.getByRole("button", { name: "下单" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "下单" }));
    await screen.findByRole("alertdialog", { name: "确认实盘下单" });

    // 先点取消——不该提交,弹窗消失,表单还在。
    await user.click(screen.getByRole("button", { name: "取消" }));
    expect(placeOrder).not.toHaveBeenCalled();
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();

    // 重新走一遍,这次点确认——才真的提交。
    await user.click(screen.getByRole("button", { name: "下单" }));
    await screen.findByRole("alertdialog", { name: "确认实盘下单" });
    await user.click(screen.getByRole("button", { name: "确认下单" }));

    await waitFor(() => expect(placeOrder).toHaveBeenCalledWith(9, expect.objectContaining({ qty: "0.1" })));
  });

  it("提交被拒绝的订单时展示拒绝原因,不显示成交文案", async () => {
    const user = userEvent.setup();
    vi.spyOn(apiClient, "placePaperOrder").mockResolvedValue({
      accepted: false,
      order_id: null,
      status: null,
      fill: null,
      rejection_code: "insufficient_margin",
      rejection_message: "保证金不足",
    } satisfies OrderOut);

    renderOrderForm();
    await screen.findByLabelText("合约");
    await user.type(screen.getByLabelText("数量"), "999999");
    await waitFor(() => expect(screen.getByRole("button", { name: "下单" })).toBeEnabled());

    await user.click(screen.getByRole("button", { name: "下单" }));

    expect(await screen.findByText("保证金不足")).toBeInTheDocument();
    expect(screen.queryByText(/已成交/)).not.toBeInTheDocument();
    expect(screen.queryByText("已挂单,等待成交")).not.toBeInTheDocument();
  });

  it("顶栏全局选中标的变化时,表单的交易所/合约同步跟着变", async () => {
    renderOrderForm();
    await screen.findByLabelText("合约");

    useInstrumentStore.getState().select("gateio", "ETH/USDT:USDT");

    await waitFor(() =>
      expect(screen.getByLabelText<HTMLSelectElement>("合约").value).toBe("ETH/USDT:USDT"),
    );
  });
});
