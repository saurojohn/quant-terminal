import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { ICSummaryCard } from "./ICSummaryCard";
import type { ICSummaryOut } from "./types";

function summary(overrides: Partial<ICSummaryOut> = {}): ICSummaryOut {
  return {
    mean: 0.12,
    std: 0.05,
    ir: 2.4,
    t_stat: 3.1,
    p_value: 0.01,
    sample_periods: 40,
    avg_cross_section_size: 12.5,
    ci_low: 0.05,
    ci_high: 0.19,
    ...overrides,
  };
}

describe("ICSummaryCard", () => {
  it("renders formatted numbers for a well-defined summary", () => {
    render(<ICSummaryCard summary={summary()} isNReasonable={true} recommendedNQuantiles={3} />);
    expect(screen.getByText("0.1200")).toBeInTheDocument();
    expect(screen.getByText("3.100 / 0.0100")).toBeInTheDocument();
  });

  it("renders '—' instead of crashing when the backend sends null for a degenerate sample (n < 2 or zero variance)", () => {
    render(
      <ICSummaryCard
        summary={summary({ ir: null, t_stat: null, p_value: null, std: null, ci_low: null, ci_high: null })}
        isNReasonable={false}
        recommendedNQuantiles={1}
      />,
    );
    expect(screen.getByText("—")).toBeInTheDocument();
    expect(screen.getByText("— / —")).toBeInTheDocument();
    expect(screen.getByText("[—, —]")).toBeInTheDocument();
  });

  it("treats a null p_value as not significant, not a crash", () => {
    render(
      <ICSummaryCard
        summary={summary({ p_value: null })}
        isNReasonable={true}
        recommendedNQuantiles={3}
      />,
    );
    expect(screen.getByText(/3\.100 \/ —/)).toHaveClass("ic-summary-insignificant");
  });
});
