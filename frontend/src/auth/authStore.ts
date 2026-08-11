import { create } from "zustand";
import { persist } from "zustand/middleware";

interface AuthState {
  token: string | null;
  setToken: (token: string) => void;
  clear: () => void;
}

/** JWT 持久化到 localStorage——刷新页面不该把用户重新踢回登录页。没有
 * refresh token(见 `app/config.py::jwt_expiry_minutes` 的说明),过期后
 * 唯一的恢复路径就是重新登录:`api/client.ts` 的请求封装收到 401 会调用
 * `clear()`,`App.tsx` 订阅 `token` 变成 `null` 后自然切回登录页,不需要
 * 额外的"会话过期"弹窗之类的机制。
 */
export const useAuthStore = create<AuthState>()(
  persist(
    (set) => ({
      token: null,
      setToken: (token) => set({ token }),
      clear: () => set({ token: null }),
    }),
    { name: "quant-terminal-auth" },
  ),
);
