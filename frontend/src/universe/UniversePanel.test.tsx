import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { UniversePanel } from "./UniversePanel";
import * as apiClient from "../api/client";
import type { Instrument } from "../market/types";
import type { UniverseDetailOut, UniverseOut } from "./types";

// `universeFormValidation.test.ts` 已经单独测过校验/请求体拼装——这里测
// 组件把创建/列表/详情/删除接起来是否正确:创建成功后列表刷新并自动选中
// 新建的标的池,删除前会走确认弹窗,删除后回到"未选中"状态。

function instrument(exchange: string, symbol: string): Instrument {
  return {
    exchange, symbol, contract_type: "linear_perp", base: symbol.split("/")[0],
    quote: "USDT", settle: "USDT", tick_size: "0.1", qty_step: "0.0001",
    min_qty: "0.0001", min_notional: "0", contract_size: "0.0001", max_leverage: 100,
    margin_model: "risk_limit", funding_interval_hours: 8, status: "trading",
    listed_at: "2020-01-01T00:00:00Z", delisted_at: null,
  };
}

function universe(id: number, name: string): UniverseOut {
  return { id, name, description: null, created_at: "2026-01-01T00:00:00Z" };
}

function detail(id: number, name: string, members: { exchange: string; symbol: string }[]): UniverseDetailOut {
  return { ...universe(id, name), members };
}

function renderPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <UniversePanel />
    </QueryClientProvider>,
  );
}

describe("UniversePanel", () => {
  beforeEach(() => {
    vi.spyOn(apiClient, "fetchInstruments").mockResolvedValue([
      instrument("gateio", "BTC/USDT:USDT"),
      instrument("gateio", "ETH/USDT:USDT"),
    ]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("未选中任何标的池时主区域显示提示文案", async () => {
    vi.spyOn(apiClient, "fetchUniverses").mockResolvedValue([]);
    renderPanel();

    expect(await screen.findByText("还没有标的池")).toBeInTheDocument();
    expect(screen.getByText("选择一个标的池,或新建一个")).toBeInTheDocument();
  });

  it("点击列表里的标的池会加载并展示它的详情", async () => {
    const user = userEvent.setup();
    vi.spyOn(apiClient, "fetchUniverses").mockResolvedValue([universe(1, "主流币")]);
    vi.spyOn(apiClient, "fetchUniverse").mockResolvedValue(
      detail(1, "主流币", [{ exchange: "gateio", symbol: "BTC/USDT:USDT" }]),
    );

    renderPanel();
    await user.click(await screen.findByRole("button", { name: "主流币" }));

    const detailSection = await screen.findByTestId("universe-detail");
    expect(detailSection).toHaveTextContent("当前成分(1)");
    expect(detailSection).toHaveTextContent("gateio:BTC/USDT:USDT");
  });

  it("填完名称并至少选一个合约后创建标的池,成功后自动选中新建的那个", async () => {
    const user = userEvent.setup();
    vi.spyOn(apiClient, "fetchUniverses").mockResolvedValue([]);
    const createUniverse = vi.spyOn(apiClient, "createUniverse").mockResolvedValue(
      detail(9, "新标的池", [{ exchange: "gateio", symbol: "BTC/USDT:USDT" }]),
    );
    vi.spyOn(apiClient, "fetchUniverse").mockResolvedValue(
      detail(9, "新标的池", [{ exchange: "gateio", symbol: "BTC/USDT:USDT" }]),
    );

    renderPanel();
    await user.type(screen.getByLabelText("名称"), "新标的池");
    expect(screen.getByRole("button", { name: "创建标的池" })).toBeDisabled();

    await screen.findByText("gateio:BTC/USDT:USDT");
    await user.click(screen.getByLabelText("gateio:BTC/USDT:USDT"));
    await waitFor(() => expect(screen.getByRole("button", { name: "创建标的池" })).toBeEnabled());

    await user.click(screen.getByRole("button", { name: "创建标的池" }));

    await waitFor(() => expect(createUniverse).toHaveBeenCalledWith(
      expect.objectContaining({ name: "新标的池", members: [{ exchange: "gateio", symbol: "BTC/USDT:USDT" }] }),
    ));
    expect(await screen.findByTestId("universe-detail")).toHaveTextContent("新标的池");
  });

  it("删除前弹确认框,取消时不调用删除接口", async () => {
    const user = userEvent.setup();
    vi.spyOn(apiClient, "fetchUniverses").mockResolvedValue([universe(1, "主流币")]);
    vi.spyOn(apiClient, "fetchUniverse").mockResolvedValue(detail(1, "主流币", []));
    const deleteUniverse = vi.spyOn(apiClient, "deleteUniverse");
    vi.spyOn(window, "confirm").mockReturnValue(false);

    renderPanel();
    await user.click(await screen.findByRole("button", { name: "主流币" }));
    await screen.findByTestId("universe-detail");

    await user.click(screen.getByRole("button", { name: "删除" }));

    expect(window.confirm).toHaveBeenCalledWith("确定删除标的池「主流币」?");
    expect(deleteUniverse).not.toHaveBeenCalled();
  });

  it("确认删除后清空选中状态,回到未选中提示", async () => {
    const user = userEvent.setup();
    vi.spyOn(apiClient, "fetchUniverses").mockResolvedValue([universe(1, "主流币")]);
    vi.spyOn(apiClient, "fetchUniverse").mockResolvedValue(detail(1, "主流币", []));
    vi.spyOn(apiClient, "deleteUniverse").mockResolvedValue(undefined);
    vi.spyOn(window, "confirm").mockReturnValue(true);

    renderPanel();
    await user.click(await screen.findByRole("button", { name: "主流币" }));
    await screen.findByTestId("universe-detail");

    await user.click(screen.getByRole("button", { name: "删除" }));

    expect(await screen.findByText("选择一个标的池,或新建一个")).toBeInTheDocument();
  });
});
