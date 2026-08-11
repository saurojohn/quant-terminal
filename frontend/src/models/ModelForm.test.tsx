import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ModelForm } from "./ModelForm";
import * as apiClient from "../api/client";
import type { MLModelDetailOut, MLModelSummaryOut } from "./types";
import type { FactorOut } from "../screener/types";

const FACTORS: FactorOut[] = [
  { name: "momentum_7", description: "过去 7 根 bar 的累计收益率", lookback: 7 },
  { name: "rsi_14", description: "14 周期相对强弱指标", lookback: 14 },
  // 已训练完成的 ML 模型也会出现在 /api/factors 里(Phase B)——训练特征
  // 选择器必须把它过滤掉,不能让用户选一个必然导致训练失败的组合。
  { name: "ml_model_1", description: "训练模型 #1 预测的未来收益率", lookback: 14 },
];

const UNIVERSES = [{ id: 1, name: "测试标的池" }];

function summary(overrides: Partial<MLModelSummaryOut> = {}): MLModelSummaryOut {
  return {
    id: 1,
    name: "test-model",
    status: "pending",
    algorithm: "ridge",
    progress_pct: 0,
    universe_id: 1,
    target_horizon: 1,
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
      <ModelForm onCompleted={onCompleted} />
    </QueryClientProvider>,
  );
}

async function fillMinimumValidForm(): Promise<void> {
  await userEvent.type(screen.getByLabelText("模型名称"), "my-model");
  await userEvent.click(screen.getByLabelText("momentum_7"));
  await userEvent.selectOptions(screen.getByLabelText("标的池"), "1");
  await userEvent.type(screen.getByLabelText("训练开始"), "2026-01-01T00:00");
  await userEvent.type(screen.getByLabelText("训练结束"), "2026-01-05T00:00");
  await userEvent.type(screen.getByLabelText("验证开始"), "2026-01-05T00:00");
  await userEvent.type(screen.getByLabelText("验证结束"), "2026-01-08T00:00");
}

describe("<ModelForm />", () => {
  beforeEach(() => {
    vi.spyOn(apiClient, "fetchFactors").mockResolvedValue(FACTORS);
    vi.spyOn(apiClient, "fetchUniverses").mockResolvedValue(UNIVERSES as never);
  });

  afterEach(() => vi.restoreAllMocks());

  it("only lists static kernel factors as selectable features, not ML models", async () => {
    renderForm();
    await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
    expect(screen.getByLabelText("rsi_14")).toBeInTheDocument();
    expect(screen.queryByLabelText("ml_model_1")).not.toBeInTheDocument();
  });

  it("disables submit until the form is valid, and re-enables once it is", async () => {
    renderForm();
    await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());

    expect(screen.getByRole("button", { name: /开始训练/ })).toBeDisabled();
    await fillMinimumValidForm();
    await waitFor(() => expect(screen.getByRole("button", { name: /开始训练/ })).toBeEnabled());
  });

  it("submits the built request and shows the returned id", async () => {
    const createSpy = vi.spyOn(apiClient, "createMLModel").mockResolvedValue(summary());
    vi.spyOn(apiClient, "fetchMLModel").mockResolvedValue({
      ...summary(),
      feature_factor_names: ["momentum_7"],
      interval: "1h",
      train_start: "2026-01-01T00:00:00Z",
      train_end: "2026-01-05T00:00:00Z",
      val_start: "2026-01-05T00:00:00Z",
      val_end: "2026-01-08T00:00:00Z",
      sample_interval_hours: 4,
      hyperparams: {},
      result: null,
    } as MLModelDetailOut);

    renderForm();
    await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
    await fillMinimumValidForm();
    await userEvent.click(screen.getByRole("button", { name: /开始训练/ }));

    await waitFor(() => expect(screen.getByTestId("model-progress")).toHaveTextContent("#1"));
    expect(createSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "my-model",
        algorithm: "ridge",
        feature_factor_names: ["momentum_7"],
        universe_id: 1,
        train_start: new Date("2026-01-01T00:00").toISOString(),
        val_end: new Date("2026-01-08T00:00").toISOString(),
        hyperparams: {},
      }),
    );
  });

  it("rejects a validation window overlapping the training window before submitting", async () => {
    renderForm();
    await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
    await fillMinimumValidForm();

    // 验证集开始时间改到训练集结束之前——必须重新变成不可提交状态。
    const valStart = screen.getByLabelText("验证开始");
    await userEvent.clear(valStart);
    await userEvent.type(valStart, "2026-01-03T00:00");

    await waitFor(() => expect(screen.getByRole("button", { name: /开始训练/ })).toBeDisabled());
    expect(screen.getByText("不能早于训练集结束时间——验证集不能与训练集重叠")).toBeInTheDocument();
  });

  it("shows the failure error detail when training fails", async () => {
    vi.spyOn(apiClient, "createMLModel").mockResolvedValue(summary());
    vi.spyOn(apiClient, "fetchMLModel").mockResolvedValue({
      ...summary({ status: "failed", error: "TrainingDataError: 标的池为空" }),
      feature_factor_names: ["momentum_7"],
      interval: "1h",
      train_start: "2026-01-01T00:00:00Z",
      train_end: "2026-01-05T00:00:00Z",
      val_start: "2026-01-05T00:00:00Z",
      val_end: "2026-01-08T00:00:00Z",
      sample_interval_hours: 4,
      hyperparams: {},
      result: null,
    } as MLModelDetailOut);

    renderForm();
    await waitFor(() => expect(screen.getByLabelText("momentum_7")).toBeInTheDocument());
    await fillMinimumValidForm();
    await userEvent.click(screen.getByRole("button", { name: /开始训练/ }));

    await waitFor(() => expect(screen.getByText(/TrainingDataError/)).toBeInTheDocument());
  });
});
