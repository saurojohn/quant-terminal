import { useQuery } from "@tanstack/react-query";
import { fetchPaperAccounts } from "../api/client";
import { usePaperAccountStore } from "../paper/accountStore";

/** 顶栏的账户切换——`usePaperAccountStore` 本来就是全局/持久化的
 * (Task 25a),这里只是给它加一个不用先跳到"模拟盘"标签页就能用的入口。
 * 新建账户仍然走模拟盘标签页里的 `AccountPicker`,这里不重复那份表单。
 */
export function AccountSwitcher() {
  const accountId = usePaperAccountStore((s) => s.accountId);
  const select = usePaperAccountStore((s) => s.select);
  const accountsQuery = useQuery({ queryKey: ["paper-accounts"], queryFn: fetchPaperAccounts });
  const accounts = accountsQuery.data ?? [];

  if (accounts.length === 0) {
    return <span className="shell-account-switcher-empty">还没有模拟盘账户</span>;
  }

  return (
    <select
      className="shell-account-switcher"
      aria-label="模拟盘账户"
      value={accountId ?? ""}
      onChange={(e) => {
        if (e.target.value !== "") select(Number(e.target.value));
      }}
    >
      <option value="" disabled>
        选择账户…
      </option>
      {accounts.map((a) => (
        <option key={a.id} value={a.id}>
          {a.name}
        </option>
      ))}
    </select>
  );
}
