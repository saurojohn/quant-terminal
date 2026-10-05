import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { PaperPanel } from "./PaperPanel";
import { usePaperAccountStore } from "./accountStore";
import * as apiClient from "../api/client";
import { ApiError } from "../api/client";

/** 账户加载失败时的两条分支。
 *
 * **区别不是装饰性的**:404 表示"这个账户没了",静默退回选择器是对的;
 * 其它错误(尤其是密钥换掉导致的解密失败)表示服务端配置坏了,退回选择器
 * 会让用户看到"点了账户没反应",真正的原因一个字都看不到。
 */
function renderPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <PaperPanel />
    </QueryClientProvider>,
  );
}

describe("<PaperPanel /> 账户加载失败", () => {
  beforeEach(() => {
    usePaperAccountStore.setState({ accountId: 7 });
    vi.spyOn(apiClient, "fetchPaperAccounts").mockResolvedValue([]);
    vi.spyOn(apiClient, "fetchLiveAccounts").mockResolvedValue([]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    usePaperAccountStore.setState({ accountId: null });
  });

  it("500 要把原因显示出来,不能退回选择器", async () => {
    // 这正是换过 CREDENTIAL_ENCRYPTION_KEY 之后的表现。报成 404 的年代,
    // 用户看到的是"点了账户没反应"。
    vi.spyOn(apiClient, "fetchPaperAccount").mockRejectedValue(
      new ApiError("凭据解密失败——CREDENTIAL_ENCRYPTION_KEY 自加密以来被更换过", 500),
    );

    renderPanel();

    await waitFor(() =>
      expect(screen.getByText(/CREDENTIAL_ENCRYPTION_KEY/)).toBeInTheDocument(),
    );
    // 仍然留一条出路,但不是自动跳走。
    expect(screen.getByRole("button", { name: "切换账户" })).toBeInTheDocument();
  });

  it("404 才静默退回账户选择器", async () => {
    vi.spyOn(apiClient, "fetchPaperAccount").mockRejectedValue(
      new ApiError("账户 7 不存在", 404),
    );

    renderPanel();

    await waitFor(() => expect(usePaperAccountStore.getState().accountId).toBeNull());
    expect(screen.queryByText(/不存在/)).not.toBeInTheDocument();
  });

  it("502(交易所不可达)同样要显示出来", async () => {
    // 交易所挂了不代表账户没了——退回选择器等于把一个临时故障演成了
    // "你的账户消失了"。
    vi.spyOn(apiClient, "fetchPaperAccount").mockRejectedValue(
      new ApiError("连接交易所失败:网络超时", 502),
    );

    renderPanel();

    await waitFor(() => expect(screen.getByText(/连接交易所失败/)).toBeInTheDocument());
  });
});
