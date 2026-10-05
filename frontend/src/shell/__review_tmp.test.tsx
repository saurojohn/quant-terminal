import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { fireEvent, render, screen, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";
import { PanelVisible } from "./PanelVisibility";
import { PositionsTable } from "../paper/PositionsTable";
import { fetchPaperPositions } from "../api/client";

vi.mock("../api/client", () => ({ fetchPaperPositions: vi.fn() }));

const ROWS = [
  {
    symbol: "BTCUSDT",
    qty: 1,
    entry_price: 100,
    mark_price: 101,
    leverage: 5,
    unrealized_pnl: 1,
    liquidation_price: 50,
    margin_ratio: 0.1,
  },
];

let resolvers: Array<(v: unknown) => void> = [];
let realNow = 0;
let offset = 0;

function Harness() {
  const [visible, setVisible] = useState(true);
  return (
    <>
      <button type="button" onClick={() => setVisible((v) => !v)}>切换</button>
      <PanelVisible visible={visible}>
        <PositionsTable accountId={1} />
      </PanelVisible>
    </>
  );
}

beforeEach(() => {
  resolvers = [];
  offset = 0;
  realNow = Date.now();
  vi.spyOn(Date, "now").mockImplementation(() => realNow + offset);
  (fetchPaperPositions as unknown as ReturnType<typeof vi.fn>).mockImplementation(
    () => new Promise((res) => resolvers.push(res as (v: unknown) => void)),
  );
});
afterEach(() => vi.restoreAllMocks());

async function settle(value: unknown = ROWS) {
  await act(async () => {
    const rs = resolvers;
    resolvers = [];
    rs.forEach((r) => r(value));
    await Promise.resolve();
  });
}

describe("REVIEW: 切回可见时是否闪一条陈旧告警", () => {
  it("离开 >10s 再切回来", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    render(
      <QueryClientProvider client={client}>
        <Harness />
      </QueryClientProvider>,
    );
    await settle();
    expect(await screen.findByText("BTCUSDT")).toBeInTheDocument();
    expect(screen.queryByTestId("query-stale")).not.toBeInTheDocument();

    // 切走
    fireEvent.click(screen.getByRole("button", { name: "切换" }));
    // 在别的面板停留 15 秒
    offset += 15_000;
    process.stdout.write("LOG "+JSON.stringify(["[hidden 15s] stale banner present:", !!screen.queryByTestId("query-stale")])+"\n");

    // 切回来
    fireEvent.click(screen.getByRole("button", { name: "切换" }));
    const flash = screen.queryByTestId("query-stale");
    process.stdout.write("LOG "+JSON.stringify(["[just became visible] stale banner present:", !!flash])+"\n");
    process.stdout.write("LOG "+JSON.stringify(["[just became visible] text:", flash?.textContent])+"\n");
    process.stdout.write("LOG "+JSON.stringify(["[refetch called times]", (fetchPaperPositions as unknown as ReturnType<typeof vi.fn>).mock.calls.length])+"\n");
    process.stdout.write("LOG "+JSON.stringify(["[rows still on screen]", !!screen.queryByText("BTCUSDT")])+"\n");

    // refetch 回来之后
    await settle();
    process.stdout.write("LOG "+JSON.stringify(["[after refetch resolved] stale banner present:", !!screen.queryByTestId("query-stale")])+"\n");
  });
});
