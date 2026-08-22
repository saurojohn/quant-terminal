import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThresholdPreview } from "./ThresholdPreview";
import * as apiClient from "../api/client";
import type { ThresholdOutcomeOut } from "./types";

function outcome(overrides: Partial<ThresholdOutcomeOut> = {}): ThresholdOutcomeOut {
  return { threshold: 0.0012, rounds: 20, flat_rounds: 5, avg_gross: 0.6, ...overrides };
}

function renderPreview() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <ThresholdPreview accountId={51} />
    </QueryClientProvider>,
  );
}

describe("<ThresholdPreview />", () => {
  afterEach(() => vi.restoreAllMocks());

  it("还没跑过和跑得不够,说的不是同一句话", async () => {
    // 混成一句"暂无数据",用户不知道该等还是该去查配置。
    vi.spyOn(apiClient, "fetchThresholdPreview").mockResolvedValue({
      outcomes: [],
      scored_runs: 0,
    });
    const { unmount } = renderPreview();
    await waitFor(() => expect(screen.getByText(/还没有带打分的调仓记录/)).toBeInTheDocument());
    unmount();

    vi.spyOn(apiClient, "fetchThresholdPreview").mockResolvedValue({
      outcomes: [],
      scored_runs: 3,
    });
    renderPreview();
    await waitFor(() => expect(screen.getByText(/只有 3 轮/)).toBeInTheDocument());
  });

  it("标出 0 这一档的含义——它不随打分尺度变化", async () => {
    vi.spyOn(apiClient, "fetchThresholdPreview").mockResolvedValue({
      outcomes: [outcome({ threshold: -0.0011 }), outcome({ threshold: 0 })],
      scored_runs: 20,
    });
    renderPreview();

    await waitFor(() => expect(screen.getByText("只做预测会涨的")).toBeInTheDocument());
  });

  it("门槛把每一轮都拦成空仓时明说", async () => {
    // 账户 51 的真实形状:六轮全池都是负分,门槛设在 0 就永远不交易。
    vi.spyOn(apiClient, "fetchThresholdPreview").mockResolvedValue({
      outcomes: [outcome({ threshold: 0, rounds: 7, flat_rounds: 7, avg_gross: 0 })],
      scored_runs: 7,
    });
    renderPreview();

    await waitFor(() => expect(screen.getByText("全程空仓")).toBeInTheDocument());
  });

  it("门槛什么都没改变时也明说", async () => {
    vi.spyOn(apiClient, "fetchThresholdPreview").mockResolvedValue({
      outcomes: [outcome({ threshold: -0.002, rounds: 7, flat_rounds: 0, avg_gross: 1 })],
      scored_runs: 7,
    });
    renderPreview();

    await waitFor(() => expect(screen.getByText("与不设门槛无异")).toBeInTheDocument());
  });

  it("平均敞口按百分比显示,不显示原始小数", async () => {
    vi.spyOn(apiClient, "fetchThresholdPreview").mockResolvedValue({
      outcomes: [outcome({ avg_gross: 0.3333333 })],
      scored_runs: 20,
    });
    renderPreview();

    await waitFor(() => expect(screen.getByText("33%")).toBeInTheDocument());
  });

  it("提醒平均敞口比空仓轮数更该看", async () => {
    // 门槛更常见的作用是让某几个名额空着,那不会让某一轮变成空仓。
    vi.spyOn(apiClient, "fetchThresholdPreview").mockResolvedValue({
      outcomes: [outcome()],
      scored_runs: 20,
    });
    renderPreview();

    await waitFor(() => expect(screen.getByText(/名额空着/)).toBeInTheDocument());
  });

  it("没配自动调仓时安静地什么都不渲染", async () => {
    // 后端返回 404,那不是错误,是"还没配"。
    vi.spyOn(apiClient, "fetchThresholdPreview").mockRejectedValue(new Error("404"));
    const { container } = renderPreview();

    await waitFor(() => expect(container).toBeEmptyDOMElement());
  });
});
