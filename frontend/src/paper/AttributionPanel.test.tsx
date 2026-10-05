import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AttributionPanel } from "./AttributionPanel";
import * as apiClient from "../api/client";
import type { AttributionOut } from "./types";

function data(overrides: Partial<AttributionOut> = {}): AttributionOut {
  return {
    since: "2026-07-18T00:00:00Z",
    until: "2026-08-17T00:00:00Z",
    price_pnl: "100",
    fees: "20",
    funding: "-30",
    liquidation_loss: "0",
    net: "50",
    dominant_cost: null,
    by_symbol: [],
    ...overrides,
  };
}

function renderPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <AttributionPanel accountId={7} />
    </QueryClientProvider>,
  );
}

describe("<AttributionPanel />", () => {
  afterEach(() => vi.restoreAllMocks());

  it("没有成交也没有资金费时说清楚,而不是显示一堆 0", async () => {
    vi.spyOn(apiClient, "fetchAttribution").mockResolvedValue(
      data({ price_pnl: "0", fees: "0", funding: "0", net: "0" }),
    );
    renderPanel();

    await waitFor(() => expect(screen.getByText(/没有成交/)).toBeInTheDocument());
  });

  it("三项分开显示,并在标签里写出各自的符号语义", async () => {
    // "资金费 -320" 到底是收了还是付了?不在标签里说明,读的人得去翻文档。
    vi.spyOn(apiClient, "fetchAttribution").mockResolvedValue(
      data({
        by_symbol: [
          {
            symbol: "BTC/USDT:USDT", price_pnl: "100", fees: "20",
            funding: "-30", net: "50", fill_count: 4,
          },
        ],
      }),
    );
    renderPanel();

    await waitFor(() => expect(screen.getByTestId("attribution-panel")).toBeInTheDocument());
    expect(screen.getByText("手续费(正=成本)")).toBeInTheDocument();
    expect(screen.getByText("资金费(正=收到)")).toBeInTheDocument();
  });

  it("手续费的正负与它自己的标签、以及下面的明细表三者一致", async () => {
    // 这条是照着屏幕上真实出现过的错补的:表头写着"正=成本"却显示 -74.20,
    // 而下面明细表同一笔是 74.20——同一个数在同一屏上出现两种符号。
    vi.spyOn(apiClient, "fetchAttribution").mockResolvedValue(
      data({
        fees: "74.2",
        by_symbol: [
          {
            symbol: "ETH/USDT:USDT", price_pnl: "0", fees: "74.2",
            funding: "-3.09", net: "-77.29", fill_count: 2,
          },
        ],
      }),
    );
    renderPanel();

    await waitFor(() => expect(screen.getByTestId("attribution-panel")).toBeInTheDocument());
    expect(screen.getAllByText("74.20")).toHaveLength(2);
    expect(screen.queryByText("-74.20")).not.toBeInTheDocument();
  });

  it("maker 返佣让手续费变成负数时,配色要认得出这是收益", async () => {
    // `cls(`-${fees}`)` 那种写法会拼出 "--5" 并 Number() 成 NaN,颜色悄悄消失。
    vi.spyOn(apiClient, "fetchAttribution").mockResolvedValue(
      data({
        fees: "-5",
        by_symbol: [
          {
            symbol: "BTC/USDT:USDT", price_pnl: "0", fees: "-5",
            funding: "0", net: "5", fill_count: 1,
          },
        ],
      }),
    );
    renderPanel();

    await waitFor(() => expect(screen.getByTestId("attribution-panel")).toBeInTheDocument());
    expect(screen.getAllByText("-5.00")[0]).toHaveClass("attribution-up");
  });

  it("提示语里不重复「最大拖累」那三个字", async () => {
    vi.spyOn(apiClient, "fetchAttribution").mockResolvedValue(
      data({
        dominant_cost: "fees",
        by_symbol: [
          { symbol: "BTC/USDT:USDT", price_pnl: "0", fees: "300", funding: "0", net: "-300", fill_count: 9 },
        ],
      }),
    );
    renderPanel();

    await waitFor(() => expect(screen.getByTestId("attribution-advice")).toBeInTheDocument());
    const text = screen.getByTestId("attribution-advice").textContent ?? "";
    expect(text.match(/手续费/g)).toHaveLength(1);
  });

  it("指出最大拖累,并给出与之匹配的下一步", async () => {
    // 三项的处理完全相反(重训模型 / 少动手 / 拉长持仓周期),点出是哪一项
    // 才是这个面板真正的产出。
    vi.spyOn(apiClient, "fetchAttribution").mockResolvedValue(
      data({
        dominant_cost: "funding",
        by_symbol: [
          {
            symbol: "BTC/USDT:USDT", price_pnl: "100", fees: "5",
            funding: "-300", net: "-205", fill_count: 2,
          },
        ],
      }),
    );
    renderPanel();

    await waitFor(() => expect(screen.getByTestId("attribution-advice")).toBeInTheDocument());
    expect(screen.getByTestId("attribution-advice")).toHaveTextContent("慢性放血");
  });

  it("账户纯赚时不硬挑一个「最大拖累」", async () => {
    vi.spyOn(apiClient, "fetchAttribution").mockResolvedValue(
      data({
        dominant_cost: null,
        by_symbol: [
          {
            symbol: "BTC/USDT:USDT", price_pnl: "100", fees: "-5",
            funding: "20", net: "125", fill_count: 2,
          },
        ],
      }),
    );
    renderPanel();

    await waitFor(() => expect(screen.getByTestId("attribution-panel")).toBeInTheDocument());
    expect(screen.queryByTestId("attribution-advice")).not.toBeInTheDocument();
  });

  it("逐合约明细按后端给的顺序原样渲染(净贡献降序)", async () => {
    vi.spyOn(apiClient, "fetchAttribution").mockResolvedValue(
      data({
        by_symbol: [
          { symbol: "SOL/USDT:USDT", price_pnl: "300", fees: "5", funding: "0", net: "295", fill_count: 3 },
          { symbol: "BTC/USDT:USDT", price_pnl: "10", fees: "2", funding: "0", net: "8", fill_count: 1 },
          { symbol: "ETH/USDT:USDT", price_pnl: "-200", fees: "3", funding: "0", net: "-203", fill_count: 2 },
        ],
      }),
    );
    renderPanel();

    await waitFor(() => expect(screen.getByTestId("attribution-panel")).toBeInTheDocument());
    const symbols = [...document.querySelectorAll(".attribution-symbol")].map(
      (el) => el.textContent,
    );
    expect(symbols).toEqual(["SOL/USDT:USDT", "BTC/USDT:USDT", "ETH/USDT:USDT"]);
  });

  it("**强平损失要显示出来,而且要被认成主要拖累**", async () => {
    // 此前这一项完全不在分解里,后果不是"少一项"而是给出错误答案:实测一个
    // 被强平的账户,事件表里记着损失 598.10,而面板显示净额 -0.45、最大拖累
    // "手续费"——差约 1300 倍,用户会照着它去调手续费假设,而真正发生的是
    // 仓位被强平清掉了。
    vi.spyOn(apiClient, "fetchAttribution").mockResolvedValue(
      data({
        price_pnl: "0",
        fees: "0.45",
        funding: "0",
        liquidation_loss: "598.10",
        net: "-598.55",
        dominant_cost: "liquidation",
        by_symbol: [
          { symbol: "BTC/USDT:USDT", price_pnl: "0", fees: "0.45", funding: "0",
            net: "-0.45", fill_count: 1 },
        ],
      }),
    );
    renderPanel();
    // `/强平损失/` 会同时命中分解那一行的标签和下方的建议句,用精确文本
    // 区分开——含糊的选择器在两处只剩一处时也照样通过,测不出漏渲染。
    await waitFor(() =>
      expect(screen.getByText("强平损失(正=损失)")).toBeInTheDocument(),
    );
    expect(screen.getByText("598.10")).toBeInTheDocument();
    expect(screen.getByTestId("attribution-advice")).toHaveTextContent("不是调参数能解决");
  });

  it("没爆过仓的账户不显示这一行 —— 不给它平添噪声", async () => {
    vi.spyOn(apiClient, "fetchAttribution").mockResolvedValue(
      data({
        liquidation_loss: "0",
        by_symbol: [
          { symbol: "BTC/USDT:USDT", price_pnl: "100", fees: "20", funding: "-30",
            net: "50", fill_count: 4 },
        ],
      }),
    );
    renderPanel();
    await waitFor(() =>
      expect(screen.getByText("手续费(正=成本)")).toBeInTheDocument(),
    );
    expect(screen.queryByText("强平损失(正=损失)")).not.toBeInTheDocument();
  });

  it("**一笔成交都没有、只被强平过的账户,不能显示成「什么都没发生」**", async () => {
    // 空状态此前只看 by_symbol(成交),而强平不写成交行 —— 于是一个被强平
    // 清仓、期间没有别的成交的账户会被判成"这段时间没有成交,也没有资金费
    // 结算",而它刚亏掉几百块。
    vi.spyOn(apiClient, "fetchAttribution").mockResolvedValue(
      data({
        price_pnl: "0", fees: "0", funding: "0",
        liquidation_loss: "598.10", net: "-598.10",
        dominant_cost: "liquidation", by_symbol: [],
      }),
    );
    renderPanel();
    await waitFor(() =>
      expect(screen.getByText("强平损失(正=损失)")).toBeInTheDocument(),
    );
    expect(screen.queryByText(/没有成交/)).not.toBeInTheDocument();
  });
});
