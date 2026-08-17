import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("lightweight-charts", () => ({
  ColorType: { Solid: "solid" },
  CrosshairMode: { Normal: 0 },
  LineSeries: "LineSeries",
  createChart: vi.fn(() => ({
    addSeries: vi.fn(() => ({ setData: vi.fn(), applyOptions: vi.fn() })),
    remove: vi.fn(),
  })),
}));

import * as apiClient from "../api/client";
import { ModelResults } from "./ModelResults";
import type { MLModelDetailOut } from "./types";

function baseModel(overrides: Partial<MLModelDetailOut> = {}): MLModelDetailOut {
  return {
    id: 4,
    name: "phase-b-verify",
    status: "completed",
    algorithm: "ridge",
    progress_pct: 100,
    universe_id: 10,
    target_horizon: 1,
    created_at: "2026-08-11T12:15:42Z",
    finished_at: "2026-08-11T12:15:47Z",
    error: null,
    feature_factor_names: ["momentum_7", "rsi_14"],
    interval: "1h",
    train_start: "2026-08-01T00:00:00Z",
    train_end: "2026-08-09T00:00:00Z",
    val_start: "2026-08-09T00:00:00Z",
    val_end: "2026-08-11T00:00:00Z",
    sample_interval_hours: 4,
    walk_forward_folds: 1,
    walk_forward_scheme: "expanding",
    hyperparams: {},
    result: null,
    ...overrides,
  };
}

function renderResults(modelId = 4) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <ModelResults modelId={modelId} />
    </QueryClientProvider>,
  );
}

describe("<ModelResults />", () => {
  afterEach(() => vi.restoreAllMocks());

  it("shows a pending status message and no metrics when the model has no result yet", async () => {
    vi.spyOn(apiClient, "fetchMLModel").mockResolvedValue(baseModel({ status: "pending", progress_pct: 0 }));
    renderResults();

    await waitFor(() => expect(screen.getByText("#4 · phase-b-verify")).toBeInTheDocument());
    expect(screen.getByText(/状态:pending/)).toBeInTheDocument();
    expect(screen.queryByText("验证集指标")).not.toBeInTheDocument();
  });

  it("shows the failure error detail when training failed", async () => {
    vi.spyOn(apiClient, "fetchMLModel").mockResolvedValue(
      baseModel({ status: "failed", error: "TrainingDataError: 标的池为空" }),
    );
    renderResults();

    await waitFor(() => expect(screen.getByText(/TrainingDataError/)).toBeInTheDocument());
  });

  it("renders real metrics, and displays degenerate null IC fields as em-dashes instead of crashing", async () => {
    // 这次的具体数字来自真实的 live 验证(见 tasks/todo.md Phase A 记录)——
    // 2 个标的的验证窗口下 IC 摘要全是 null(样本点不足 3 个),这里断言
    // 前端不会对 null 调用 `.toFixed()` 崩掉,而是显式渲染成 "—"。
    vi.spyOn(apiClient, "fetchMLModel").mockResolvedValue(
      baseModel({
        result: {
          val_metrics: {
            ic_summary: {
              mean: null, std: null, ir: null, t_stat: null, p_value: null,
              sample_periods: 0, avg_cross_section_size: null, ci_low: null, ci_high: null,
            },
            rmse: 0.003103886235564527,
            mae: 0.0026354149402637414,
            r2: -0.33055726126123064,
            train_row_count: 152,
            val_row_count: 35,
          },
          feature_importance: { rsi_14: 0.10495630700267711, momentum_7: -0.00037509232336891963 },
          ic_series: {},
          // 这条记录来自切分功能上线之前的真实训练——那时没有逐折数据,
          // null 是它的真实形态,不是省略。
          fold_metrics: null,
        },
      }),
    );
    renderResults();

    await waitFor(() => expect(screen.getByText("验证集指标")).toBeInTheDocument());
    expect(screen.getByText("0.003104")).toBeInTheDocument(); // RMSE
    expect(screen.getByText("-0.3306")).toBeInTheDocument(); // R²

    const icSummary = screen.getByTestId("ic-summary");
    expect(icSummary.textContent).toContain("—"); // 退化样本下的 null 字段

    const importance = screen.getByTestId("feature-importance");
    expect(importance.textContent).toContain("rsi_14");
    expect(importance.textContent).toContain("momentum_7");
  });
});
