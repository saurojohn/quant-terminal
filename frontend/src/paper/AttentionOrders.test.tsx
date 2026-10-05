import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AttentionOrders } from "./AttentionOrders";
import * as apiClient from "../api/client";
import type { AttentionOrderOut } from "./types";

function order(overrides: Partial<AttentionOrderOut> = {}): AttentionOrderOut {
  return {
    order_id: 1,
    symbol: "BTC/USDT:USDT",
    side: "buy",
    order_type: "market",
    qty: "0.1",
    price: null,
    client_order_id: "cid-abc-123",
    created_at: "2026-08-16T10:00:00Z",
    ...overrides,
  };
}

function renderIt(accountId = 7) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <AttentionOrders accountId={accountId} />
    </QueryClientProvider>,
  );
}

describe("<AttentionOrders />", () => {
  afterEach(() => vi.restoreAllMocks());

  it("没有不确定订单时整个区块不渲染", async () => {
    // 常驻的"当前 0 条异常"面板会让人几天之后就不再看它,而那正是它真的
    // 变成 1 条时最糟糕的状态。
    vi.spyOn(apiClient, "fetchOrdersNeedingAttention").mockResolvedValue([]);
    const { container } = renderIt();

    await waitFor(() => expect(apiClient.fetchOrdersNeedingAttention).toHaveBeenCalled());
    expect(screen.queryByTestId("attention-orders")).not.toBeInTheDocument();
    expect(container.textContent).toBe("");
  });

  it("列出订单,并把 client_order_id 显示成可复制的样子", async () => {
    // exchange_order_id 恰恰是这个状态缺的东西,client_order_id 是去交易所
    // 后台核对时两边唯一能对上号的凭据——它必须完整可见、可整串选中。
    vi.spyOn(apiClient, "fetchOrdersNeedingAttention").mockResolvedValue([order()]);
    renderIt();

    await waitFor(() => expect(screen.getByTestId("attention-orders")).toBeInTheDocument());
    expect(screen.getByText("cid-abc-123")).toBeInTheDocument();
    expect(screen.getByText("BTC/USDT:USDT")).toBeInTheDocument();
  });

  it("标题里给出条数", async () => {
    vi.spyOn(apiClient, "fetchOrdersNeedingAttention").mockResolvedValue([
      order({ order_id: 1 }),
      order({ order_id: 2, client_order_id: "cid-2" }),
    ]);
    renderIt();

    await waitFor(() => expect(screen.getByTestId("attention-orders")).toBeInTheDocument());
    expect(screen.getByText(/2 笔订单的提交结果不确定/)).toBeInTheDocument();
  });

  it("提示文案要说清楚:不要直接重下", async () => {
    // 这段文字是这个区块真正的产出:没有它,用户看到一笔"失败"的单,
    // 最自然的反应就是再下一次——而那可能是重复下单。
    vi.spyOn(apiClient, "fetchOrdersNeedingAttention").mockResolvedValue([order()]);
    renderIt();

    await waitFor(() => expect(screen.getByTestId("attention-orders")).toBeInTheDocument());
    // 文案被 <strong> 和 JSX 换行拆成了多个文本节点,按整块 textContent
    // 归一化空白后再断言——否则测的是排版而不是内容。
    const text = screen.getByTestId("attention-orders").textContent?.replace(/\s+/g, "");
    expect(text).toContain("可能已经成立");
    expect(text).toContain("没查到才可以重新下单");
  });

  it("市价单没有价格时显示 市价 而不是空白", async () => {
    vi.spyOn(apiClient, "fetchOrdersNeedingAttention").mockResolvedValue([
      order({ price: null }),
    ]);
    renderIt();

    await waitFor(() => expect(screen.getByTestId("attention-orders")).toBeInTheDocument());
    expect(screen.getByText("市价")).toBeInTheDocument();
  });
});
