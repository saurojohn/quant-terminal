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
    start: "2026-01-01T00:00:00Z",
    end: "2026-02-01T00:00:00Z",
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

describe("<SweepResults /> 样本外视图", () => {
  afterEach(() => vi.restoreAllMocks());

  function wpoint(
    runId: number,
    lookback: number,
    window: string,
    sharpe: number,
  ): SweepPointOut {
    return {
      run_id: runId,
      start: "2026-01-01T00:00:00Z",
      end: "2026-02-01T00:00:00Z",
      status: "completed",
      progress_pct: 100,
      params: { lookback, window },
      metrics: {
        sharpe: String(sharpe),
        sortino: String(sharpe),
        calmar: String(sharpe),
        total_return: "0",
        drawdown: { max_drawdown: "0.1" },
      } as never,
      error: null,
    };
  }

  const WINDOWS = ["1/3 2025-01-01→2025-05-02", "2/3 2025-05-03→2025-09-01", "3/3 2025-09-02→2026-01-01"];

  /** A(lookback=20)在一段里 3.0、另一段 -2.0;B(40)三段都是 0.6。 */
  function windowedSweep(): SweepDetailOut {
    return {
      id: 2,
      name: "oos-sweep",
      strategy_key: "momentum_rotation",
      grid: { lookback: [20, 40], window: WINDOWS },
      created_at: "2026-08-01T00:00:00Z",
      total_points: 6,
      completed_points: 6,
      failed_points: 0,
      points: [
        wpoint(1, 20, WINDOWS[0], 3.0),
        wpoint(2, 20, WINDOWS[1], 2.0),
        wpoint(3, 20, WINDOWS[2], -2.0),
        wpoint(4, 40, WINDOWS[0], 0.6),
        wpoint(5, 40, WINDOWS[1], 0.6),
        wpoint(6, 40, WINDOWS[2], 0.6),
      ],
    };
  }

  function renderIt() {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <QueryClientProvider client={queryClient}>
        <SweepResults sweepId={2} onBack={() => {}} />
      </QueryClientProvider>,
    );
  }

  it("有窗口轴时**默认就进样本外视图**", async () => {
    // 用户特地把区间切开跑了 N 遍,想看的就是这个;藏在复选框后面等于把
    // 这次扫描的产出藏起来。
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(windowedSweep());
    renderIt();
    await waitFor(() => expect(screen.getByTestId("oos-table")).toBeInTheDocument());
    expect(screen.getAllByTestId("oos-row")).toHaveLength(2);
  });

  it("没有窗口轴时这个视图完全不出现", async () => {
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(sweep());
    renderIt();
    await waitFor(() => expect(screen.getByText("test-sweep")).toBeInTheDocument());
    expect(screen.queryByTestId("oos-table")).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/样本外视图/)).not.toBeInTheDocument();
  });

  it("**按最差窗口排序,不按最好** —— 三段里塌掉一段的那组排在后面", async () => {
    // 这条是整个视图存在的理由:A 的最好一段(3.0)是 B(0.6)的五倍,
    // 按任何一种"看起来最亮"的排法 A 都在前面,而它有一整段是 -2.0。
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(windowedSweep());
    renderIt();
    await waitFor(() => expect(screen.getByTestId("oos-table")).toBeInTheDocument());

    await userEvent.selectOptions(screen.getByLabelText("排序指标"), "sharpe");
    const worst = screen.getAllByTestId("oos-worst").map((el) => el.textContent);
    expect(worst).toEqual(["0.6000", "-2.0000"]);
  });

  it("逐窗口的列按网格顺序排,并且把「几段为正」写出来", async () => {
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(windowedSweep());
    renderIt();
    await waitFor(() => expect(screen.getByTestId("oos-table")).toBeInTheDocument());
    await userEvent.selectOptions(screen.getByLabelText("排序指标"), "sharpe");

    // 表头竖排之后完整标签不再是单个文本节点,完整精度在 title 里——
    // 「相邻两段不重叠」仍然可核,只是从正文移到了悬浮提示。
    for (const label of WINDOWS) {
      expect(document.querySelector(`th[title="${label}"]`)).not.toBeNull();
    }
    // B 三段全为正,A 只有两段。**必须限定在单元格里取**:表头的窗口序号
    // (3/3)和「几段为正」的值(3/3)现在是一模一样的文本。
    const counts = screen.getAllByTestId("oos-positive").map((el) => el.textContent);
    expect(counts).toContain("3/3");
    expect(counts).toContain("2/3");
  });

  it("样本外视图里不解释一个屏幕上不存在的列", async () => {
    // 「邻域最差」那段只在逐格表里说得通;它在样本外视图里既没有对应的列,
    // 讲的又是另一回事(参数邻域 vs 时间分段)。
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(windowedSweep());
    renderIt();
    await waitFor(() => expect(screen.getByTestId("oos-table")).toBeInTheDocument());
    expect(screen.queryByText(/挪一格之后还剩多少/)).not.toBeInTheDocument();

    await userEvent.click(screen.getByLabelText("样本外视图"));
    expect(screen.getByText(/挪一格之后还剩多少/)).toBeInTheDocument();
  });

  it("**有窗口轴时,逐格表不给任何一格标绿**", async () => {
    // 一格 =(一组参数, 某一段行情)。把其中一格标成"最好"等于说"这组参数
    // 在它表现最好的那段历史上最好"——那正是过拟合本身。实测屏幕上曾经把
    // lookback=60 / 窗口 1/3 标成绿色,而这组参数的最差窗口是全场最差。
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(windowedSweep());
    const { container } = renderIt();
    await waitFor(() => expect(screen.getByTestId("oos-table")).toBeInTheDocument());
    await userEvent.click(screen.getByLabelText("样本外视图"));
    // **必须换到取值真的有差别的指标上。** 第一版停在默认的"总收益",而
    // fixture 里每个点的 total_return 都是 "0" —— 全场并列,
    // `bestPointRunId` 本来就返回 null,这条测试对着去掉防护的版本照样绿。
    await userEvent.selectOptions(screen.getByLabelText("排序指标"), "sharpe");

    expect(screen.getAllByTestId("neighbourhood-cell")).toHaveLength(6);
    expect(container.querySelectorAll(".sweep-results-best")).toHaveLength(0);
  });

  it("**「纯靠运气」这一列把看起来漂亮的结果标出来**", async () => {
    // A(lookback=20)三段全正,B 三段全负 → 基准 0.5 → A 是 12.5%。
    // 这一列存在的理由:实测中它三次推翻了"看起来有效"的结论。
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(windowedSweep());
    renderIt();
    await waitFor(() => expect(screen.getByTestId("oos-table")).toBeInTheDocument());
    await userEvent.selectOptions(screen.getByLabelText("排序指标"), "sharpe");

    const cells = screen.getAllByTestId("oos-chance").map((el) => el.textContent);
    expect(cells).toHaveLength(2);
    // 两组都有值(不是 "—"),且是百分比。
    expect(cells.every((c) => c?.endsWith("%"))).toBe(true);
  });

  it("基准可以切换,默认仍是持有 BTC", async () => {
    // 默认不变是刻意的:这个选择器加入之前所有人看到的都是对比 BTC。
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(windowedSweep());
    renderIt();
    await waitFor(() => expect(screen.getByTestId("oos-table")).toBeInTheDocument());

    const select = screen.getByLabelText("基准") as HTMLSelectElement;
    expect(select.value).toBe("btc");
    expect([...select.options].map((o) => o.value)).toEqual(["btc", "equal_weight"]);
  });

  it("**扫描视图的等权基准同样要分页取**", async () => {
    // 与 `BacktestResults` 同一个 bug 的同一条防护:limit=5000 拿到的是最新
    // 的 5000 根,长区间上会静默截断成后半段。
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(windowedSweep());
    vi.spyOn(apiClient, "fetchBacktest").mockResolvedValue({
      params: { exchange: "gateio", interval: "1d", symbols: ["A/USDT:USDT"] },
    } as never);
    const full = Array.from({ length: 5000 }, (_, i) => ({
      open_time: new Date(Date.UTC(2026, 5, 1) + i * 86_400_000).toISOString().replace(".000", ""),
      open: "1", high: "1", low: "1", close: "1", volume: "1", quote_volume: "1",
    }));
    const klines = vi.spyOn(apiClient, "fetchKlines").mockResolvedValue(full as never);
    renderIt();
    await waitFor(() => expect(screen.getByTestId("oos-table")).toBeInTheDocument());

    await userEvent.selectOptions(screen.getByLabelText("基准"), "equal_weight");
    await waitFor(() =>
      expect(klines.mock.calls.filter((c) => c[1] === "A/USDT:USDT").length).toBeGreaterThan(1),
    );
  });

  it("没开样本外视图时不显示基准选择器", async () => {
    // 逐格表里没有「跑赢基准」那一列,摆一个只影响它的选择器只会让人困惑。
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(windowedSweep());
    renderIt();
    await waitFor(() => expect(screen.getByTestId("oos-table")).toBeInTheDocument());
    await userEvent.click(screen.getByLabelText("样本外视图"));
    expect(screen.queryByLabelText("基准")).not.toBeInTheDocument();
  });

  it("关掉开关能退回原来那张逐格表", async () => {
    vi.spyOn(apiClient, "fetchSweep").mockResolvedValue(windowedSweep());
    renderIt();
    await waitFor(() => expect(screen.getByTestId("oos-table")).toBeInTheDocument());

    await userEvent.click(screen.getByLabelText("样本外视图"));
    expect(screen.queryByTestId("oos-table")).not.toBeInTheDocument();
    expect(screen.getAllByTestId("neighbourhood-cell")).toHaveLength(6);
  });
});
