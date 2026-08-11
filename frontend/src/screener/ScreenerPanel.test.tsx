import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ScreenerPanel } from "./ScreenerPanel";
import * as apiClient from "../api/client";
import type { ScreenerResponse } from "./types";

// `screenerRequest.test.ts` 已经单独测过 validateScreenerForm/
// buildScreenerRequest 这些纯函数——这里测组件把它们接起来的效果:
// 校验失败真的挡住请求、提交后真的把表单状态原样转成请求体、分页按钮
// 真的用新的 page 重新请求。

function screenerResponse(overrides: Partial<ScreenerResponse> = {}): ScreenerResponse {
  return {
    total: 1,
    page: 1,
    page_size: 20,
    results: [
      { exchange: "gateio", symbol: "BTC/USDT:USDT", factors: {} },
    ],
    ...overrides,
  };
}

function renderPanel(onSelectSymbol = vi.fn()) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <ScreenerPanel onSelectSymbol={onSelectSymbol} />
    </QueryClientProvider>,
  );
  return { onSelectSymbol };
}

describe("ScreenerPanel", () => {
  beforeEach(() => {
    vi.spyOn(apiClient, "fetchFactors").mockResolvedValue([
      { name: "momentum_7", description: "7 日动量", lookback: 7 },
    ]);
    vi.spyOn(apiClient, "fetchUniverses").mockResolvedValue([
      { id: 1, name: "主流币", description: null, created_at: "2026-01-01T00:00:00Z" },
    ]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("没选标的池时点击提交不发请求,显示校验错误", async () => {
    const user = userEvent.setup();
    const runScreener = vi.spyOn(apiClient, "runScreener");
    renderPanel();

    await screen.findByText("选择标的池…");
    await user.click(screen.getByRole("button", { name: "开始筛选" }));

    expect(await screen.findByText("请先选择一个标的池")).toBeInTheDocument();
    expect(runScreener).not.toHaveBeenCalled();
  });

  it("选好标的池后提交,请求体带上选中的标的池 id,结果表渲染返回的标的", async () => {
    const user = userEvent.setup();
    const runScreener = vi.spyOn(apiClient, "runScreener").mockResolvedValue(screenerResponse());
    renderPanel();

    await screen.findByText("主流币");
    await user.selectOptions(screen.getByLabelText("标的池"), "1");
    await user.click(screen.getByRole("button", { name: "开始筛选" }));

    await waitFor(() => expect(runScreener).toHaveBeenCalledTimes(1));
    expect(runScreener.mock.calls[0][0]).toMatchObject({ universe_id: 1, page: 1 });
    expect(await screen.findByText("共 1 个匹配标的,第 1/1 页")).toBeInTheDocument();
    expect(screen.getByText("BTC/USDT:USDT")).toBeInTheDocument();
  });

  it("翻页按钮用新的页码重新请求,而不是复用第一页的结果", async () => {
    const user = userEvent.setup();
    const runScreener = vi
      .spyOn(apiClient, "runScreener")
      .mockResolvedValueOnce(screenerResponse({ total: 45, page: 1, page_size: 20 }))
      .mockResolvedValueOnce(screenerResponse({ total: 45, page: 2, page_size: 20 }));
    renderPanel();

    await screen.findByText("主流币");
    await user.selectOptions(screen.getByLabelText("标的池"), "1");
    await user.click(screen.getByRole("button", { name: "开始筛选" }));
    await screen.findByText("共 45 个匹配标的,第 1/3 页");

    await user.click(screen.getByRole("button", { name: "下一页" }));

    await waitFor(() => expect(runScreener).toHaveBeenCalledTimes(2));
    expect(runScreener.mock.calls[1][0]).toMatchObject({ page: 2 });
    expect(await screen.findByText("共 45 个匹配标的,第 2/3 页")).toBeInTheDocument();
  });

  it("请求失败时显示错误信息", async () => {
    const user = userEvent.setup();
    vi.spyOn(apiClient, "runScreener").mockRejectedValue(new Error("服务暂不可用"));
    renderPanel();

    await screen.findByText("主流币");
    await user.selectOptions(screen.getByLabelText("标的池"), "1");
    await user.click(screen.getByRole("button", { name: "开始筛选" }));

    expect(await screen.findByText("服务暂不可用")).toBeInTheDocument();
  });
});
