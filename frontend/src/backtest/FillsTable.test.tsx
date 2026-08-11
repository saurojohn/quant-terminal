import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { FillsTable } from "./FillsTable";
import type { FillOut } from "./types";

function fill(overrides: Partial<FillOut> = {}): FillOut {
  return {
    ts: "2024-01-01T00:00:00Z",
    symbol: "BTC/USDT:USDT",
    qty: "0.1",
    price: "60000",
    fee: "6",
    realized_pnl: "0",
    is_maker: false,
    ...overrides,
  };
}

describe("<FillsTable />", () => {
  it("shows a placeholder when there are no fills", () => {
    render(<FillsTable fills={[]} />);
    expect(screen.getByText("没有成交记录")).toBeInTheDocument();
  });

  it("labels a positive qty as buy and a negative qty as sell", () => {
    render(<FillsTable fills={[fill({ qty: "0.1" }), fill({ ts: "2024-01-02T00:00:00Z", qty: "-0.2" })]} />);
    expect(screen.getByText("买")).toBeInTheDocument();
    expect(screen.getByText("卖")).toBeInTheDocument();
  });

  it("sorts newest first", () => {
    render(
      <FillsTable
        fills={[
          fill({ ts: "2024-01-01T00:00:00Z", price: "100" }),
          fill({ ts: "2024-01-03T00:00:00Z", price: "300" }),
          fill({ ts: "2024-01-02T00:00:00Z", price: "200" }),
        ]}
      />,
    );
    const rows = screen.getAllByRole("row").slice(1); // 去掉表头行
    expect(rows[0]).toHaveTextContent("300");
    expect(rows[1]).toHaveTextContent("200");
    expect(rows[2]).toHaveTextContent("100");
  });

  it("marks maker fills distinctly from taker fills", () => {
    render(<FillsTable fills={[fill({ is_maker: true })]} />);
    expect(screen.getByText("✓")).toBeInTheDocument();
  });
});
