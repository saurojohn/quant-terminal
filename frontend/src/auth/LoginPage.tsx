import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { login, register } from "../api/client";
import { useAuthStore } from "./authStore";
import "./LoginPage.css";

/** 只有 `AUTH_MODE=multi` 时 `App.tsx` 才会渲染这个页面——单用户模式下
 * 所有接口都不检查 token,硬塞一个登录页只会让唯一的用户多点一次无意义
 * 的按钮(见 `app/schemas/auth.py::AuthModeOut` 的说明)。
 *
 * 登录/注册共用一个页面,靠一个开关切换——这是一个量化终端,不是面向
 * 公众的产品,不需要两个独立路由。
 */
export function LoginPage() {
  const [mode, setMode] = useState<"login" | "register">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const setToken = useAuthStore((s) => s.setToken);

  const mutation = useMutation({
    mutationFn: () => (mode === "login" ? login(email, password) : register(email, password)),
    onSuccess: (result) => setToken(result.access_token),
  });

  return (
    <div className="login-page">
      <form
        className="login-form"
        onSubmit={(e) => {
          e.preventDefault();
          mutation.mutate();
        }}
      >
        <h1>加密货币期货量化终端</h1>
        {/* `role="tab"`(不是普通 button)——提交按钮的文案在登录模式下
            也是"登录",两个按钮字面文本一样,靠不同的 accessible role
            (tab vs button)区分,不是硬凑文案凑出唯一性。 */}
        <div className="login-form-tabs" role="tablist" aria-label="登录或注册">
          <button
            type="button"
            role="tab"
            aria-selected={mode === "login"}
            className={mode === "login" ? "login-form-tab login-form-tab--active" : "login-form-tab"}
            onClick={() => setMode("login")}
          >
            登录
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === "register"}
            className={mode === "register" ? "login-form-tab login-form-tab--active" : "login-form-tab"}
            onClick={() => setMode("register")}
          >
            注册
          </button>
        </div>

        <label>
          邮箱
          <input
            type="email"
            required
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            autoComplete="username"
          />
        </label>
        <label>
          密码
          <input
            type="password"
            required
            minLength={mode === "register" ? 8 : undefined}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete={mode === "login" ? "current-password" : "new-password"}
          />
        </label>
        {/* 提示文字放在 label 外面——放里面会被当作 accessible name 的
            一部分拼接进去("密码至少 8 位"),`getByLabelText("密码")`
            这种精确匹配就找不到了,标签本该只标注控件本身。 */}
        {mode === "register" && <span className="login-form-hint">密码至少 8 位</span>}

        {mutation.isError && (
          <p className="login-form-error">{(mutation.error as Error).message}</p>
        )}

        <button type="submit" disabled={mutation.isPending}>
          {mutation.isPending ? "处理中…" : mode === "login" ? "登录" : "注册并登录"}
        </button>
      </form>
    </div>
  );
}
