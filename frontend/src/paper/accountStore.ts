import { create } from "zustand";
import { persist } from "zustand/middleware";

interface PaperAccountState {
  accountId: number | null;
  select: (accountId: number) => void;
  clear: () => void;
}

/** 当前选中的模拟盘账户 id,持久化到 localStorage——与
 * `market/watchlistStore.ts` 同一约定。刷新页面后应当继续看到同一个账户,
 * 不该每次都回到"新建账户"这一步。
 */
export const usePaperAccountStore = create<PaperAccountState>()(
  persist(
    (set) => ({
      accountId: null,
      select: (accountId) => set({ accountId }),
      clear: () => set({ accountId: null }),
    }),
    { name: "quant-terminal-paper-account" },
  ),
);
