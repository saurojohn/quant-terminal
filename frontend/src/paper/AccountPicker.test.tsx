import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AccountPicker } from "./AccountPicker";
import * as apiClient from "../api/client";

/** 实盘账户创建表单里与交易所相关的分支(功能 #8)。
 *
 * 重点是 OKX 的 passphrase:少填它不会在前端报错,而是到第一次调用交易所
 * 时以一个含糊的鉴权失败暴露出来——那时候人已经离开这个表单了。
 */
function renderPicker() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <AccountPicker onSelect={() => {}} />
    </QueryClientProvider>,
  );
}

async function openLiveForm() {
  await userEvent.click(screen.getByRole("tab", { name: /实盘/ }));
  // 表单默认收起,要先点开——这一步不做的话下面所有 getByLabelText 都
  // 找不到元素。
  await userEvent.click(await screen.findByRole("button", { name: /新建实盘账户/ }));
}

async function fillCommonFields() {
  await userEvent.type(screen.getByLabelText("账户名"), "测试账户");
  await userEvent.click(screen.getByLabelText("API Key"));
  await userEvent.paste("k");
  await userEvent.click(screen.getByLabelText("API Secret"));
  await userEvent.paste("s");
}

describe("<AccountPicker /> 实盘账户 · 交易所选项", () => {
  beforeEach(() => {
    vi.spyOn(apiClient, "fetchPaperAccounts").mockResolvedValue([]);
    vi.spyOn(apiClient, "fetchLiveAccounts").mockResolvedValue([]);
  });

  afterEach(() => vi.restoreAllMocks());

  it("四家交易所都可选", async () => {
    renderPicker();
    await openLiveForm();

    const select = await screen.findByLabelText("交易所");
    const values = [...select.querySelectorAll("option")].map((o) => o.getAttribute("value"));
    expect(values).toEqual(["gateio", "binance", "okx", "bybit"]);
  });

  it("只有选中 OKX 时才出现 passphrase 输入框", async () => {
    // 另外三家的 API Key 压根没有这个字段,永远摆在那里只会让人以为
    // 自己漏填了什么。
    renderPicker();
    await openLiveForm();

    expect(screen.queryByLabelText("API Passphrase")).not.toBeInTheDocument();

    await userEvent.selectOptions(await screen.findByLabelText("交易所"), "okx");
    expect(screen.getByLabelText("API Passphrase")).toBeInTheDocument();

    await userEvent.selectOptions(screen.getByLabelText("交易所"), "bybit");
    expect(screen.queryByLabelText("API Passphrase")).not.toBeInTheDocument();
  });

  it("OKX 未填 passphrase 时拒绝提交", async () => {
    renderPicker();
    await openLiveForm();
    await userEvent.selectOptions(await screen.findByLabelText("交易所"), "okx");
    await fillCommonFields();

    expect(screen.getByText(/OKX 必填/)).toBeInTheDocument();
  });

  it("OKX 的 passphrase 会真的进请求体", async () => {
    const createLive = vi.spyOn(apiClient, "createLiveAccount");
    renderPicker();
    await openLiveForm();
    await userEvent.selectOptions(await screen.findByLabelText("交易所"), "okx");
    await fillCommonFields();
    await userEvent.click(screen.getByLabelText("API Passphrase"));
    await userEvent.paste("pp");

    await userEvent.click(screen.getByRole("button", { name: /创建实盘账户/ }));

    await waitFor(() => expect(createLive).toHaveBeenCalled());
    expect(createLive.mock.calls[0][0].api_passphrase).toBe("pp");
  });

  it("非 OKX 交易所传 null 而不是空串", async () => {
    // "这家不需要"与"用户忘了填"必须可区分——空串会把两者混成一个值,
    // 排查鉴权失败时就没有线索了。
    const createLive = vi.spyOn(apiClient, "createLiveAccount");
    renderPicker();
    await openLiveForm();
    await userEvent.selectOptions(await screen.findByLabelText("交易所"), "bybit");
    await fillCommonFields();

    await userEvent.click(screen.getByRole("button", { name: /创建实盘账户/ }));

    await waitFor(() => expect(createLive).toHaveBeenCalled());
    expect(createLive.mock.calls[0][0].api_passphrase).toBeNull();
  });
});
