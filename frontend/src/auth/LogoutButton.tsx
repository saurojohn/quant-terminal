import { useAuthStore } from "./authStore";

export function LogoutButton() {
  const clear = useAuthStore((s) => s.clear);
  return (
    <button type="button" className="shell-logout-button" onClick={clear}>
      退出登录
    </button>
  );
}
