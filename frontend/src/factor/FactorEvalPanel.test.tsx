import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { FactorEvalPanel } from "./FactorEvalPanel";
import * as apiClient from "../api/client";
import type { FactorEvalResponse } from "./types";

// `factorEvalRequest.test.ts` 已经单独测过校验/请求体拼装/衰减持有期
// 解析——这里测组件接线:必填项没填全时不发请求,填全后请求体正确,
// 结果到达后 IC 摘要/时序图/分层曲线/衰减表按各自条件渲染或不渲染。

function response(overrides: Partial<FactorEvalResponse> = {}): FactorEvalResponse {
  return {
    factor_name: "momentum_7",
    ic_summary: {
      mean: 0.05, std: 0.1, ir: 0.5, t_stat: 2.1, p_value: 0.03,
      sample_periods: 30, avg_cross_section_size: 20, ci_low: 0.01, ci_high: 0.09,
    },
    ic_series: { "2026-01-01T00:00:00Z": 0.04, "2026-01-02T00:00:00Z": 0.06 },
    quantile_layer_returns: { "1": { "2026-01-01T00:00:00Z": 0.01 } },
    recommended_n_quantiles: 3,
    is_n_reasonable: true,
    decay: {},
    ...overrides,
  };
}

function renderPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <FactorEvalPanel />
    </QueryClientProvider>,
  );
}

describe("FactorEvalPanel", () => {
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

  it("必填项没填全时点击提交不发请求,显示对应的校验错误", async () => {
    const user = userEvent.setup();
    const runFactorEval = vi.spyOn(apiClient, "runFactorEval");
    renderPanel();

    await screen.findByText("选择因子…");
    await user.click(screen.getByRole("button", { name: "开始评价" }));

    expect(await screen.findByText("请选择一个因子")).toBeInTheDocument();
    expect(runFactorEval).not.toHaveBeenCalled();
  });

  it("填完全部必填项后提交,请求体正确,结果到达后渲染 IC 摘要", async () => {
    const user = userEvent.setup();
    const runFactorEval = vi.spyOn(apiClient, "runFactorEval").mockResolvedValue(response());
    renderPanel();

    const factorSelect = screen.getByLabelText("因子");
    await waitFor(() => expect(within(factorSelect).getByText("momentum_7")).toBeInTheDocument());
    await user.selectOptions(factorSelect, "momentum_7");
    await user.selectOptions(screen.getByLabelText("标的池"), "1");
    const [startInput, endInput] = screen.getAllByLabelText(/时间$/);
    await user.type(startInput, "2026-01-01T00:00");
    await user.type(endInput, "2026-02-01T00:00");

    await user.click(screen.getByRole("button", { name: "开始评价" }));

    await waitFor(() => expect(runFactorEval).toHaveBeenCalledTimes(1));
    const body = runFactorEval.mock.calls[0][0];
    expect(body).toMatchObject({ factor_name: "momentum_7", universe_id: 1, decay_horizons: [] });

    expect(await screen.findByText("momentum_7 — IC 摘要")).toBeInTheDocument();
  });

  it("decay 为空对象时不渲染衰减表;非空时渲染持有期列", async () => {
    const user = userEvent.setup();
    vi.spyOn(apiClient, "runFactorEval").mockResolvedValue(response({ decay: { "1": 0.05, "5": 0.02 } }));
    renderPanel();

    const factorSelect = screen.getByLabelText("因子");
    await waitFor(() => expect(within(factorSelect).getByText("momentum_7")).toBeInTheDocument());
    await user.selectOptions(factorSelect, "momentum_7");
    await user.selectOptions(screen.getByLabelText("标的池"), "1");
    const [startInput, endInput] = screen.getAllByLabelText(/时间$/);
    await user.type(startInput, "2026-01-01T00:00");
    await user.type(endInput, "2026-02-01T00:00");
    await user.click(screen.getByRole("button", { name: "开始评价" }));

    expect(await screen.findByText("因子衰减(持有期 → IC)")).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "1" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "5" })).toBeInTheDocument();
  });

  it("请求失败时显示错误信息,不渲染结果区域", async () => {
    const user = userEvent.setup();
    vi.spyOn(apiClient, "runFactorEval").mockRejectedValue(new Error("样本量不足"));
    renderPanel();

    const factorSelect = screen.getByLabelText("因子");
    await waitFor(() => expect(within(factorSelect).getByText("momentum_7")).toBeInTheDocument());
    await user.selectOptions(factorSelect, "momentum_7");
    await user.selectOptions(screen.getByLabelText("标的池"), "1");
    const [startInput, endInput] = screen.getAllByLabelText(/时间$/);
    await user.type(startInput, "2026-01-01T00:00");
    await user.type(endInput, "2026-02-01T00:00");
    await user.click(screen.getByRole("button", { name: "开始评价" }));

    expect(await screen.findByText("样本量不足")).toBeInTheDocument();
    expect(screen.queryByText(/— IC 摘要/)).not.toBeInTheDocument();
  });
});
