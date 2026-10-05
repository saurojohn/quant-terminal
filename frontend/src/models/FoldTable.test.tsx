import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { FoldTable } from "./FoldTable";
import type { MLFoldMetricsOut, MLModelValMetricsOut } from "./types";

function fold(index: number, icMean: number | null): MLFoldMetricsOut {
  return {
    fold: index,
    train_start: `2026-0${index + 1}-01T00:00:00Z`,
    train_end: `2026-0${index + 2}-01T00:00:00Z`,
    test_start: `2026-0${index + 2}-01T00:00:00Z`,
    test_end: `2026-0${index + 3}-01T00:00:00Z`,
    ic_summary: {
      mean: icMean, std: null, ir: 0.5, t_stat: null, p_value: null,
      sample_periods: 10, avg_cross_section_size: 5, ci_low: null, ci_high: null,
    },
    rmse: 0.01,
    mae: 0.008,
    r2: 0.12,
    train_row_count: 100 + index * 20,
    val_row_count: 30,
  };
}

function metrics(overrides: Partial<MLModelValMetricsOut> = {}): MLModelValMetricsOut {
  return {
    ic_summary: fold(0, 0.05).ic_summary,
    rmse: 0.01,
    mae: 0.008,
    r2: 0.12,
    train_row_count: 300,
    val_row_count: 90,
    walk_forward: { folds: 3, scheme: "expanding", embargo_sufficient: true },
    ...overrides,
  };
}

describe("<FoldTable />", () => {
  it("一折一行,连同它自己的训练/测试区间", () => {
    render(<FoldTable folds={[fold(0, 0.05), fold(1, 0.03)]} metrics={metrics()} />);

    expect(screen.getByText("0.0500")).toBeInTheDocument();
    expect(screen.getByText("0.0300")).toBeInTheDocument();
    // 每折的训练/测试区间必须写出来——否则读的人不知道"第 1 折"是哪段时间。
    expect(screen.getByText("2026-01-01 → 2026-02-01")).toBeInTheDocument();
  });

  it("给出一句话稳定性结论,而不是把几个 IC 丢给人自己数", () => {
    render(<FoldTable folds={[fold(0, 0.05), fold(1, 0.03), fold(2, 0.08)]} metrics={metrics()} />);

    const verdict = screen.getByTestId("stability-verdict");
    expect(verdict).toHaveTextContent("3 折 IC 全为正");
    expect(verdict.className).toContain("stable");
  });

  it("一折暴涨拉高平均值时如实判为不稳定", () => {
    render(
      <FoldTable folds={[fold(0, 0.9), fold(1, -0.01), fold(2, -0.01)]} metrics={metrics()} />,
    );
    expect(screen.getByTestId("stability-verdict").className).toContain("unstable");
  });

  it("隔离带不足时给出显眼的警告", () => {
    render(
      <FoldTable
        folds={[fold(0, 0.05), fold(1, 0.03)]}
        metrics={metrics({
          walk_forward: { folds: 2, scheme: "expanding", embargo_sufficient: false },
        })}
      />,
    );
    expect(screen.getByTestId("embargo-warning")).toHaveTextContent("偏乐观");
  });

  it("隔离带够宽时不显示警告——没问题就什么都不说", () => {
    render(<FoldTable folds={[fold(0, 0.05)]} metrics={metrics()} />);
    expect(screen.queryByTestId("embargo-warning")).not.toBeInTheDocument();
  });

  it("算不出 IC 的折显示为破折号,不是 0", () => {
    // 0 会被读成"算出来了,恰好没有预测能力",与"横截面样本不足以算"
    // 是完全不同的两件事。
    render(<FoldTable folds={[fold(0, null)]} metrics={metrics()} />);
    expect(screen.getAllByText("—").length).toBeGreaterThan(0);
  });

  it("单折时不显示离散度——一个数没有离散程度可言", () => {
    render(<FoldTable folds={[fold(0, 0.05)]} metrics={metrics({ ic_mean_std: null })} />);
    expect(screen.queryByText(/各折 IC 均值的标准差/)).not.toBeInTheDocument();
  });

  it("多折时把离散度和均值并排给出", () => {
    render(
      <FoldTable
        folds={[fold(0, 0.05), fold(1, 0.03)]}
        metrics={metrics({ ic_mean_std: 0.0141 })}
      />,
    );
    expect(screen.getByText(/各折 IC 均值的标准差:0.0141/)).toBeInTheDocument();
  });
});
