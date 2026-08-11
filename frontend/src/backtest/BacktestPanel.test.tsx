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
import { BacktestPanel } from "./BacktestPanel";
import type { BacktestDetailOut, BacktestSummaryOut } from "./types";

function summary(overrides: Partial<BacktestSummaryOut> = {}): BacktestSummaryOut {
  return {
    id: 1,
    status: "completed",
    progress_pct: 100,
    strategy_id: 1,
    universe_id: 1,
    start: "2024-01-01T00:00:00Z",
    end: "2024-06-01T00:00:00Z",
    initial_capital: "100000",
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
      <BacktestPanel />
    </QueryClientProvider>,
  );
}

describe("<BacktestPanel />", () => {
  afterEach(() => vi.restoreAllMocks());

  function stubFormDeps() {
    vi.spyOn(apiClient, "fetchStrategies").mockResolvedValue([]);
    vi.spyOn(apiClient, "fetchInstruments").mockResolvedValue([]);
  }

  it("shows the form by default, with no history section when there are no past runs", async () => {
    stubFormDeps();
    vi.spyOn(apiClient, "fetchBacktests").mockResolvedValue([]);
    renderPanel();

    await waitFor(() => expect(screen.getByText("新建回测")).toBeInTheDocument());
    expect(screen.queryByText("历史回测")).not.toBeInTheDocument();
  });

  it("lists past runs and switches to the results view when one is clicked", async () => {
    stubFormDeps();
    vi.spyOn(apiClient, "fetchBacktests").mockResolvedValue([
      summary({ id: 3, status: "completed" }),
      summary({ id: 4, status: "failed" }),
    ]);
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue({
      ...summary({ id: 3 }),
      params: {},
      fee_config: {},
      slippage_config: {},
      result: null,
    } as BacktestDetailOut);

    renderPanel();
    await waitFor(() => expect(screen.getByText(/#3 · completed/)).toBeInTheDocument());
    expect(screen.getByText(/#4 · failed/)).toBeInTheDocument();

    await userEvent.click(screen.getByText(/#3 · completed/));

    await waitFor(() => expect(screen.getByText("回测 #3")).toBeInTheDocument());
    expect(screen.queryByText("新建回测")).not.toBeInTheDocument();
  });

  it("returns to the form when the results view's back button is clicked", async () => {
    stubFormDeps();
    vi.spyOn(apiClient, "fetchBacktests").mockResolvedValue([summary({ id: 3 })]);
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue({
      ...summary({ id: 3 }),
      params: {},
      fee_config: {},
      slippage_config: {},
      result: null,
    } as BacktestDetailOut);

    renderPanel();
    await waitFor(() => expect(screen.getByText(/#3/)).toBeInTheDocument());
    await userEvent.click(screen.getByText(/#3/));

    await waitFor(() => expect(screen.getByText("← 返回")).toBeInTheDocument());
    await userEvent.click(screen.getByText("← 返回"));

    await waitFor(() => expect(screen.getByText("新建回测")).toBeInTheDocument());
  });

  it("shows in-flight runs' progress in the history list", async () => {
    stubFormDeps();
    vi.spyOn(apiClient, "fetchBacktests").mockResolvedValue([
      summary({ id: 5, status: "running", progress_pct: 37 }),
    ]);
    renderPanel();
    await waitFor(() => expect(screen.getByText(/#5 · running \(37%\)/)).toBeInTheDocument());
  });
});
