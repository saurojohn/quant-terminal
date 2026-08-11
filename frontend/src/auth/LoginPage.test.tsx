import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { LoginPage } from "./LoginPage";
import { useAuthStore } from "./authStore";
import * as apiClient from "../api/client";

function renderLoginPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <LoginPage />
    </QueryClientProvider>,
  );
}

describe("LoginPage", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    useAuthStore.setState({ token: null });
  });

  it("logs in and stores the returned token", async () => {
    vi.spyOn(apiClient, "login").mockResolvedValue({ access_token: "the-token", token_type: "bearer" });
    const user = userEvent.setup();
    renderLoginPage();

    await user.type(screen.getByLabelText("邮箱"), "alice@example.com");
    await user.type(screen.getByLabelText("密码"), "correct-horse-1");
    await user.click(screen.getByRole("button", { name: "登录" }));

    await waitFor(() => {
      expect(useAuthStore.getState().token).toBe("the-token");
    });
    expect(apiClient.login).toHaveBeenCalledWith("alice@example.com", "correct-horse-1");
  });

  it("switches to the register tab and calls register instead of login", async () => {
    vi.spyOn(apiClient, "register").mockResolvedValue({ access_token: "new-token", token_type: "bearer" });
    const registerSpy = vi.spyOn(apiClient, "register");
    const loginSpy = vi.spyOn(apiClient, "login");
    const user = userEvent.setup();
    renderLoginPage();

    await user.click(screen.getByRole("tab", { name: "注册" }));
    await user.type(screen.getByLabelText("邮箱"), "bob@example.com");
    await user.type(screen.getByLabelText("密码"), "another-password");
    await user.click(screen.getByRole("button", { name: "注册并登录" }));

    await waitFor(() => {
      expect(useAuthStore.getState().token).toBe("new-token");
    });
    expect(registerSpy).toHaveBeenCalledWith("bob@example.com", "another-password");
    expect(loginSpy).not.toHaveBeenCalled();
  });

  it("shows the server error message and does not store a token when login fails", async () => {
    vi.spyOn(apiClient, "login").mockRejectedValue(new Error("邮箱或密码不正确"));
    const user = userEvent.setup();
    renderLoginPage();

    await user.type(screen.getByLabelText("邮箱"), "alice@example.com");
    await user.type(screen.getByLabelText("密码"), "wrong-password");
    await user.click(screen.getByRole("button", { name: "登录" }));

    await waitFor(() => {
      expect(screen.getByText("邮箱或密码不正确")).toBeInTheDocument();
    });
    expect(useAuthStore.getState().token).toBeNull();
  });
});
