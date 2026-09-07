import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import App from "./App";
import * as apiClient from "./api/client";
import { useAuthStore } from "./auth/authStore";
import { usePaperAccountStore } from "./paper/accountStore";

function renderWithQueryClient() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <App />
    </QueryClientProvider>,
  );
}

/** 单用户模式是默认场景——这些既有测试关心的是健康状态展示/模块状态
 * 保持,不是鉴权本身,统一 mock 成单用户模式让它们跟登录页无关。
 */
function mockSingleUserMode() {
  vi.spyOn(apiClient, "fetchAuthMode").mockResolvedValue({ mode: "single" });
}

describe("App", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    useAuthStore.setState({ token: null });
  });

  it("显示后端健康状态为 ok", async () => {
    mockSingleUserMode();
    vi.spyOn(apiClient, "fetchHealth").mockResolvedValue({
      status: "ok",
      db: true,
      redis: true,
    });

    renderWithQueryClient();

    await waitFor(() => {
      expect(screen.getByText(/后端状态: ok/)).toBeInTheDocument();
    });
    expect(screen.getByText(/数据库: 已连接/)).toBeInTheDocument();
    expect(screen.getByText(/Redis: 已连接/)).toBeInTheDocument();
  });

  it("在请求失败时显示错误提示", async () => {
    mockSingleUserMode();
    vi.spyOn(apiClient, "fetchHealth").mockRejectedValue(new Error("network error"));

    renderWithQueryClient();

    await waitFor(() => {
      expect(screen.getByText("无法连接后端")).toBeInTheDocument();
    });
  });

  it("切换标签页不卸载模块,未提交的表单内容不会丢失(Task 31 验收标准)", async () => {
    mockSingleUserMode();
    vi.spyOn(apiClient, "fetchHealth").mockResolvedValue({ status: "ok", db: true, redis: true });
    vi.spyOn(apiClient, "fetchUniverses").mockResolvedValue([]);
    vi.spyOn(apiClient, "fetchInstruments").mockResolvedValue([]);
    vi.spyOn(apiClient, "fetchStrategies").mockResolvedValue([]);
    vi.spyOn(apiClient, "fetchBacktests").mockResolvedValue([]);
    vi.spyOn(apiClient, "fetchPaperAccounts").mockResolvedValue([]);
    vi.spyOn(apiClient, "fetchFactors").mockResolvedValue([]);
    vi.spyOn(apiClient, "fetchMLModels").mockResolvedValue([]);
    const user = userEvent.setup();

    renderWithQueryClient();

    await user.click(screen.getByRole("tab", { name: "标的池" }));
    const nameInput = await screen.findByLabelText("名称");
    await user.type(nameInput, "草稿标的池");
    expect(nameInput).toHaveValue("草稿标的池");

    // 切到别的模块,再切回来——之前是条件渲染,组件会被卸载重挂载,
    // 草稿输入就没了;现在六个模块常驻挂载,只用 CSS 显隐切换。
    await user.click(screen.getByRole("tab", { name: "行情" }));
    await user.click(screen.getByRole("tab", { name: "标的池" }));

    expect(screen.getByLabelText("名称")).toHaveValue("草稿标的池");
  });

  it("单用户模式下不需要 token 也能直接看到主界面(Task 32 验收标准)", async () => {
    mockSingleUserMode();
    vi.spyOn(apiClient, "fetchHealth").mockResolvedValue({ status: "ok", db: true, redis: true });

    renderWithQueryClient();

    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "行情" })).toBeInTheDocument();
    });
    expect(screen.queryByRole("button", { name: "登录" })).not.toBeInTheDocument();
  });

  it("多用户模式下没有 token 时只显示登录页,不挂载主界面", async () => {
    vi.spyOn(apiClient, "fetchAuthMode").mockResolvedValue({ mode: "multi" });
    vi.spyOn(apiClient, "fetchHealth").mockResolvedValue({ status: "ok", db: true, redis: true });

    renderWithQueryClient();

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "登录" })).toBeInTheDocument();
    });
    expect(screen.queryByRole("tab", { name: "行情" })).not.toBeInTheDocument();
  });

  it("多用户模式下登录成功后切换到主界面", async () => {
    vi.spyOn(apiClient, "fetchAuthMode").mockResolvedValue({ mode: "multi" });
    vi.spyOn(apiClient, "fetchHealth").mockResolvedValue({ status: "ok", db: true, redis: true });
    vi.spyOn(apiClient, "login").mockResolvedValue({ access_token: "tok", token_type: "bearer" });
    const user = userEvent.setup();

    renderWithQueryClient();

    await screen.findByRole("button", { name: "登录" });
    await user.type(screen.getByLabelText("邮箱"), "alice@example.com");
    await user.type(screen.getByLabelText("密码"), "correct-horse-1");
    await user.click(screen.getByRole("button", { name: "登录" }));

    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "行情" })).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: "退出登录" })).toBeInTheDocument();
  });
});

describe("账户切换器与 URL 的同步", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    useAuthStore.setState({ token: null });
    usePaperAccountStore.setState({ accountId: null });
    window.location.hash = "";
  });

  /** **URL 是唯一事实来源,但那必须是双向的。**
   *
   * `App.tsx` 里 URL↔store 的同步只实现了 URL→store 那一半:URL 上带了
   * accountId 时直接 `return`,永远不把用户在 UI 里的选择写回 URL。于是
   * 用户在顶栏下拉框选新账户时:
   *
   *   1. `select(200)` 把 store 改成 200
   *   2. effect 触发,此时 URL 里还是旧的 51
   *   3. `51 !== 200` → `selectAccount(51)`,**把它改回去**
   *   4. `return` —— URL 永远没机会更新
   *
   * 而 URL 上那个 accountId 是首次加载时应用自己写进去的,所以**从第二次
   * 交互起这个下拉框就永久失效**。实测:界面上选了没有任何反应,最后只能
   * 直接改 localStorage 才切得动账户 —— 而普通用户没有这个选项。
   */
  it("在下拉框里选另一个账户,选择要生效并写回 URL", async () => {
    mockSingleUserMode();
    vi.spyOn(apiClient, "fetchHealth").mockResolvedValue({ status: "ok", db: true, redis: true });
    vi.spyOn(apiClient, "fetchPaperAccounts").mockResolvedValue([
      { id: 51, name: "老账户" },
      { id: 200, name: "新账户" },
    ] as never);

    // 先让应用进入"URL 上已经有 accountId"的状态 —— 这正是首屏加载之后的常态。
    usePaperAccountStore.setState({ accountId: 51 });
    renderWithQueryClient();
    await waitFor(() => expect(window.location.hash).toContain("account=51"));

    const switcher = await screen.findByLabelText("模拟盘账户");
    await userEvent.selectOptions(switcher, "200");

    await waitFor(() => {
      expect(usePaperAccountStore.getState().accountId).toBe(200);
    });
    expect(window.location.hash).toContain("account=200");
  });
});
