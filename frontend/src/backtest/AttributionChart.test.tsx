import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { AttributionChart } from "./AttributionChart";
import type { AttributionOut } from "./types";

function attribution(overrides: Partial<AttributionOut> = {}): AttributionOut {
  return {
    price_pnl: "1000",
    fees: "50",
    funding_cost: "20",
    liquidation_loss: "0",
    wallet_change: "930",
    residual: "0",
    ...overrides,
  };
}

describe("<AttributionChart />", () => {
  it("renders one bar per attribution component with its formatted value", () => {
    render(<AttributionChart attribution={attribution()} />);
    expect(screen.getByTestId("attribution-bar-price_pnl")).toBeInTheDocument();
    expect(screen.getByTestId("attribution-bar-fees")).toBeInTheDocument();
    expect(screen.getByTestId("attribution-bar-funding_cost")).toBeInTheDocument();
    expect(screen.getByTestId("attribution-bar-liquidation_loss")).toBeInTheDocument();
    expect(screen.getByText("+1,000")).toBeInTheDocument();
    expect(screen.getByText("-50")).toBeInTheDocument();
  });

  it("shows the wallet change total for a sanity cross-check against the bars", () => {
    render(<AttributionChart attribution={attribution()} />);
    expect(screen.getByText(/钱包变动 \+930/)).toBeInTheDocument();
  });

  it("positions a positive bar above the zero line and a negative bar below it", () => {
    render(<AttributionChart attribution={attribution({ fees: "50" })} />);
    const priceBar = screen.getByTestId("attribution-bar-price_pnl");
    const feesBar = screen.getByTestId("attribution-bar-fees");
    const priceTop = Number.parseFloat(priceBar.style.top);
    const feesTop = Number.parseFloat(feesBar.style.top);
    // 正的价格盈亏柱子应当画在零线**以上**(top 更小),负的手续费柱子在零线以下。
    expect(priceTop).toBeLessThan(feesTop);
  });
});
