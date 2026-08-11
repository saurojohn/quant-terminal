import { describe, expect, it } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { RebalanceTable } from "./RebalanceTable";
import type { RebalanceOut } from "./types";

function rebalance(overrides: Partial<RebalanceOut> = {}): RebalanceOut {
  return {
    ts: "2024-01-01T00:00:00Z",
    target_weights: { "BTC/USDT:USDT": "0.5", "ETH/USDT:USDT": "0.5" },
    achieved_weights: { "BTC/USDT:USDT": "0.45", "ETH/USDT:USDT": "0.5" },
    deviation: { "BTC/USDT:USDT": "-0.05", "ETH/USDT:USDT": "0" },
    skipped: [],
    scaled_down: null,
    orders: [],
    ...overrides,
  };
}

describe("<RebalanceTable />", () => {
  it("shows a placeholder when there is nothing to show", () => {
    render(<RebalanceTable rebalances={[]} />);
    expect(screen.getByText("没有调仓记录")).toBeInTheDocument();
  });

  it("shows target weight, achieved weight, and deviation per symbol", () => {
    render(<RebalanceTable rebalances={[rebalance()]} />);
    const btcRow = screen.getByText("BTC/USDT:USDT").closest("tr") as HTMLElement;
    const cells = within(btcRow).getAllByRole("cell").map((c) => c.textContent);
    expect(cells).toEqual(["BTC/USDT:USDT", "50.00%", "45.00%", "-5.00%"]);
  });

  it("badges a rebalance where the margin buffer scaled the order down", () => {
    render(<RebalanceTable rebalances={[rebalance({ scaled_down: "0.9" })]} />);
    expect(screen.getByText(/加仓缩减至 90.00%/)).toBeInTheDocument();
  });

  it("badges and lists a rebalance with skipped adjustments", () => {
    render(
      <RebalanceTable
        rebalances={[
          rebalance({
            skipped: [
              {
                symbol: "SOL/USDT:USDT",
                reason: "合约粒度够不着",
                target_weight: "0.1",
                achieved_weight: "0",
              },
            ],
          }),
        ]}
      />,
    );
    expect(screen.getByText("1 项未达成")).toBeInTheDocument();
    expect(screen.getByText(/SOL\/USDT:USDT:合约粒度够不着/)).toBeInTheDocument();
  });

  it("renders one entry per rebalance timestamp", () => {
    render(
      <RebalanceTable
        rebalances={[
          rebalance({ ts: "2024-01-01T00:00:00Z" }),
          rebalance({ ts: "2024-01-02T00:00:00Z" }),
        ]}
      />,
    );
    expect(document.querySelectorAll(".rebalance-table-entry")).toHaveLength(2);
  });
});
