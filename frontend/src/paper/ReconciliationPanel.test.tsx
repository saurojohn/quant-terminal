import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ReconciliationPanel } from "./ReconciliationPanel";
import * as apiClient from "../api/client";
import type { ReconciliationBreakOut } from "./types";

function brk(overrides: Partial<ReconciliationBreakOut> = {}): ReconciliationBreakOut {
  return {
    id: 1,
    symbol: "ETH/USDT:USDT",
    kind: "position_drift",
    first_seen_at: new Date(Date.now() - 3 * 86_400_000).toISOString(),
    last_seen_at: new Date().toISOString(),
    local_qty: "1",
    remote_qty: "0.4",
    delta: "-0.6",
    resolved_at: null,
    resolution: null,
    resolution_note: null,
    acknowledged_delta: null,
    ...overrides,
  };
}

function renderPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <ReconciliationPanel accountId={51} />
    </QueryClientProvider>,
  );
}

describe("<ReconciliationPanel />", () => {
  afterEach(() => vi.restoreAllMocks());

  it("没有差异时说清楚流水是完整的,而不是留一张空表", async () => {
    vi.spyOn(apiClient, "fetchReconciliationBreaks").mockResolvedValue([]);
    renderPanel();

    await waitFor(() => expect(screen.getByText(/没有未处理的差异/)).toBeInTheDocument());
  });

  it("默认只拉未处理的", async () => {
    // 打开这个面板的人问的是「现在还有什么没处理」。
    const spy = vi.spyOn(apiClient, "fetchReconciliationBreaks").mockResolvedValue([]);
    renderPanel();

    await waitFor(() => expect(spy).toHaveBeenCalledWith(51, true));
  });

  it("角标给出未处理条数", async () => {
    vi.spyOn(apiClient, "fetchReconciliationBreaks").mockResolvedValue([
      brk({ id: 1 }),
      brk({ id: 2, symbol: "BTC/USDT:USDT" }),
    ]);
    renderPanel();

    await waitFor(() => expect(screen.getByTestId("recon-badge")).toHaveTextContent("2"));
  });

  it("说明为空时核销按钮点不动", async () => {
    // 一条没写理由的核销在台账上等于没有——三个月后没人记得为什么认了它。
    vi.spyOn(apiClient, "fetchReconciliationBreaks").mockResolvedValue([brk()]);
    renderPanel();

    await waitFor(() => expect(screen.getByRole("button", { name: "核销" })).toBeDisabled());
  });

  it("只填空格也点不动", async () => {
    vi.spyOn(apiClient, "fetchReconciliationBreaks").mockResolvedValue([brk()]);
    renderPanel();

    await waitFor(() => expect(screen.getByRole("button", { name: "核销" })).toBeInTheDocument());
    fireEvent.change(screen.getByLabelText("ETH/USDT:USDT 核销说明"), {
      target: { value: "   " },
    });
    expect(screen.getByRole("button", { name: "核销" })).toBeDisabled();
  });

  it("核销时把说明发给后端", async () => {
    vi.spyOn(apiClient, "fetchReconciliationBreaks").mockResolvedValue([brk({ id: 7 })]);
    const ack = vi
      .spyOn(apiClient, "acknowledgeReconciliationBreak")
      .mockResolvedValue(brk({ id: 7, resolved_at: new Date().toISOString() }));
    renderPanel();

    await waitFor(() => expect(screen.getByRole("button", { name: "核销" })).toBeInTheDocument());
    fireEvent.change(screen.getByLabelText("ETH/USDT:USDT 核销说明"), {
      target: { value: "8 月 20 日在 App 上手工平的仓" },
    });
    fireEvent.click(screen.getByRole("button", { name: "核销" }));

    await waitFor(() =>
      expect(ack).toHaveBeenCalledWith(51, 7, "8 月 20 日在 App 上手工平的仓"),
    );
  });

  it("已核销与已自行消失分开显示", async () => {
    // 后者只是「这一轮对上了」,完全不代表有人弄明白过发生了什么——
    // 混成一句话会让人以为问题查清楚了。
    vi.spyOn(apiClient, "fetchReconciliationBreaks").mockResolvedValue([
      brk({
        id: 1, resolved_at: new Date().toISOString(),
        resolution: "acknowledged", resolution_note: "手工平的仓",
      }),
      brk({
        id: 2, symbol: "BTC/USDT:USDT", resolved_at: new Date().toISOString(),
        resolution: "disappeared", resolution_note: null,
      }),
    ]);
    renderPanel();

    await waitFor(() => expect(screen.getByText(/已核销:手工平的仓/)).toBeInTheDocument());
    expect(screen.getByText("已自行消失")).toBeInTheDocument();
  });

  it("已处理的行不再提供核销入口", async () => {
    vi.spyOn(apiClient, "fetchReconciliationBreaks").mockResolvedValue([
      brk({ resolved_at: new Date().toISOString(), resolution: "acknowledged", resolution_note: "认了" }),
    ]);
    renderPanel();

    await waitFor(() => expect(screen.getByTestId("recon-panel")).toBeInTheDocument());
    expect(screen.queryByRole("button", { name: "核销" })).not.toBeInTheDocument();
    expect(screen.queryByTestId("recon-badge")).not.toBeInTheDocument();
  });

  it("说明白核销不会补上缺失的成交", async () => {
    // 这是这个面板最容易被误解的一点:核销看起来像「修好了」。
    vi.spyOn(apiClient, "fetchReconciliationBreaks").mockResolvedValue([brk()]);
    renderPanel();

    await waitFor(() => expect(screen.getByTestId("recon-panel")).toBeInTheDocument());
    expect(screen.getByText(/不会补上缺失的成交/)).toBeInTheDocument();
  });

  it("显示差异是从多久以前开始的——那直接圈定了要翻哪一段流水", async () => {
    vi.spyOn(apiClient, "fetchReconciliationBreaks").mockResolvedValue([
      brk({ first_seen_at: new Date(Date.now() - 5 * 86_400_000).toISOString() }),
    ]);
    renderPanel();

    await waitFor(() => expect(screen.getByText("5 天前")).toBeInTheDocument());
  });
});
