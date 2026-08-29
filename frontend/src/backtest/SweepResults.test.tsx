import { describe, expect, it, vi, afterEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SweepResults } from "./SweepResults";
import * as apiClient from "../api/client";
import type { SweepDetailOut, SweepPointOut } from "./types";

function point(runId: number, lookback: number, sharpe: number | null): SweepPointOut {
  return {
    run_id: runId,
    status: sharpe === null ? "failed" : "completed",
    progress_pct: 100,
    params: { lookback },
    // 表格会渲染 SWEEP_SORT_METRICS 全部列(不只是当前排序那一个),
    // 所以每个指标都得有——少 drawdown 会让整张表崩掉。
    metrics:
      sharpe === null
        ? null
        : ({
            sharpe: String(sharpe),
            sortino: String(sharpe),
            calmar: String(sharpe),
            total_return: "0",
            drawdown: { max_drawdown: "0.1" },
          } as never),
    error: null,
  };
}

/** 一根尖峰(lookback=40,自身 1.9、邻居 1.5/0.1)和一片高原(30,自身 1.5、邻居 1.4/1.9)。 */
function sweep(): SweepDetailOut {
  return {
    id: 1,
    name: "test-sweep",
    strategy_key: "momentum_rotation",
    grid: { lookback: [10, 20, 30, 40, 50] },
    created_at: "2026-08-01T00:00:00Z",
    total_points: 5,
    completed_points: 5,
    failed_points: 0,
    points: [
      point(1, 10, 0.1),
      point(2, 20, 1.4),
      point(3, 30, 1.5),
      point(4, 40, 1.9),
      point(5, 50, 0.1),
    ],
  } as never;
}

function renderResults() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <SweepResults sweepId={1} onBack={() => {}} />
    </QueryClientProvider>,
  );
}

afterEach(() => vi.restoreAllMocks());

describe("<SweepResults /> 邻域稳健性", () => {
  it("**每一格都显示挪一格之后还剩多少,以及有几个邻居**", async () => {
    // 表本身按指标排序,相邻参数被打散到天南地北,靠眼睛找不出邻居。
    // 邻居数一起显示是因为边缘格只有一个邻居,它排前面时证据更少。
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(sweep());
    renderResults();
    await waitFor(() => expect(screen.getByText("test-sweep")).toBeInTheDocument());

    await userEvent.selectOptions(screen.getByLabelText("排序指标"), "sharpe");
    const cells = screen.getAllByTestId("neighbourhood-cell").map((c) => c.textContent);
    // 内部格 2 邻,边缘格 1 邻
    expect(cells.filter((t) => t?.includes("(2 邻)")).length).toBe(3);
    expect(cells.filter((t) => t?.includes("(1 邻)")).length).toBe(2);
  });

  it("**打开开关之后,高原排在尖峰前面**", async () => {
    // 这是整件事的意义:自身 1.9 的那格邻居掉到 0.1(噪声里的一根刺),
    // 自身 1.5 的那格邻居还有 1.4(高原)。按自身排,尖峰是第一。
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(sweep());
    renderResults();
    await waitFor(() => expect(screen.getByText("test-sweep")).toBeInTheDocument());
    await userEvent.selectOptions(screen.getByLabelText("排序指标"), "sharpe");

    const lookbackOrder = () =>
      screen.getAllByRole("row").slice(1).map((r) => r.querySelector("td")?.textContent);

    const before = lookbackOrder();
    expect(before[0]).toBe("40"); // 按自身排,尖峰第一

    await userEvent.click(screen.getByLabelText("按邻域最差排序"));
    const after = lookbackOrder();
    expect(after.indexOf("30")).toBeLessThan(after.indexOf("40"));
  });

  it("默认仍按自身指标排序 —— 不悄悄改变既有行为", async () => {
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(sweep());
    renderResults();
    await waitFor(() => expect(screen.getByText("test-sweep")).toBeInTheDocument());
    expect((screen.getByLabelText("按邻域最差排序") as HTMLInputElement).checked).toBe(false);
  });

  it("跑失败的格在邻域列显示「—」,不参与邻居统计", async () => {
    const data = sweep();
    data.points = [
      point(1, 10, 1.0),
      point(2, 20, 1.0),
      point(3, 30, null),
      point(4, 40, 1.0),
      point(5, 50, 1.0),
    ];
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(data);
    renderResults();
    await waitFor(() => expect(screen.getByText("test-sweep")).toBeInTheDocument());
    await userEvent.selectOptions(screen.getByLabelText("排序指标"), "sharpe");

    const cells = screen.getAllByTestId("neighbourhood-cell").map((c) => c.textContent);
    // 20 与 40 各自少了一个有效邻居(30 失败了)
    expect(cells.filter((t) => t?.includes("(1 邻)")).length).toBeGreaterThanOrEqual(3);
  });
});
