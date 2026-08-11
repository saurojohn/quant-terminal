import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider, QueryClient } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";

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
import { ModelsPanel } from "./ModelsPanel";
import type { MLModelDetailOut, MLModelSummaryOut } from "./types";

function summary(overrides: Partial<MLModelSummaryOut> = {}): MLModelSummaryOut {
  return {
    id: 1,
    name: "test-model",
    status: "completed",
    algorithm: "ridge",
    progress_pct: 100,
    universe_id: 1,
    target_horizon: 1,
    created_at: "2026-01-01T00:00:00Z",
    finished_at: "2026-01-01T00:01:00Z",
    error: null,
    ...overrides,
  };
}

function renderPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <ModelsPanel />
    </QueryClientProvider>,
  );
}

describe("<ModelsPanel />", () => {
  afterEach(() => vi.restoreAllMocks());

  function stubFormDeps() {
    vi.spyOn(apiClient, "fetchFactors").mockResolvedValue([]);
    vi.spyOn(apiClient, "fetchUniverses").mockResolvedValue([]);
  }

  it("shows the form by default, with no history section when there are no past models", async () => {
    stubFormDeps();
    vi.spyOn(apiClient, "fetchMLModels").mockResolvedValue([]);
    renderPanel();

    await waitFor(() => expect(screen.getByText("训练新模型")).toBeInTheDocument());
    expect(screen.queryByText("历史模型")).not.toBeInTheDocument();
  });

  it("lists past models and switches to the results view when one is clicked", async () => {
    stubFormDeps();
    vi.spyOn(apiClient, "fetchMLModels").mockResolvedValue([
      summary({ id: 3, name: "model-a", status: "completed" }),
      summary({ id: 4, name: "model-b", status: "failed" }),
    ]);
    vi.spyOn(apiClient, "fetchMLModel").mockResolvedValue({
      ...summary({ id: 3, name: "model-a" }),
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

    renderPanel();
    await waitFor(() => expect(screen.getByText(/#3 · model-a · completed/)).toBeInTheDocument());
    expect(screen.getByText(/#4 · model-b · failed/)).toBeInTheDocument();

    await userEvent.click(screen.getByText(/#3 · model-a · completed/));

    await waitFor(() => expect(screen.getByText("#3 · model-a")).toBeInTheDocument());
    expect(screen.queryByText("训练新模型")).not.toBeInTheDocument();
  });

  it("returns to the form when the results view's back button is clicked", async () => {
    stubFormDeps();
    vi.spyOn(apiClient, "fetchMLModels").mockResolvedValue([summary({ id: 3 })]);
    vi.spyOn(apiClient, "fetchMLModel").mockResolvedValue({
      ...summary({ id: 3 }),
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

    renderPanel();
    await waitFor(() => expect(screen.getByText(/#3/)).toBeInTheDocument());
    await userEvent.click(screen.getByText(/#3/));

    await waitFor(() => expect(screen.getByText("← 返回")).toBeInTheDocument());
    await userEvent.click(screen.getByText("← 返回"));

    await waitFor(() => expect(screen.getByText("训练新模型")).toBeInTheDocument());
  });

  it("shows in-flight models' progress in the history list", async () => {
    stubFormDeps();
    vi.spyOn(apiClient, "fetchMLModels").mockResolvedValue([
      summary({ id: 5, status: "running", progress_pct: 42 }),
    ]);
    renderPanel();
    await waitFor(() => expect(screen.getByText(/#5 · test-model · running \(42%\)/)).toBeInTheDocument());
  });
});
