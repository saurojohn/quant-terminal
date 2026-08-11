import { create } from "zustand";
import { persist } from "zustand/middleware";
import { instrumentKey } from "./types";

interface WatchlistState {
  keys: string[];
  toggle: (exchange: string, symbol: string) => void;
  isWatched: (exchange: string, symbol: string) => boolean;
}

/** 自选持久化到 localStorage。用数组而不是 Set——`persist` 中间件序列化
 * 依赖 JSON.stringify,Set 序列化不出内容(`{}`),数组是唯一简单可靠的选择。 */
export const useWatchlistStore = create<WatchlistState>()(
  persist(
    (set, get) => ({
      keys: [],
      toggle: (exchange, symbol) => {
        const key = instrumentKey(exchange, symbol);
        set((state) => ({
          keys: state.keys.includes(key)
            ? state.keys.filter((k) => k !== key)
            : [...state.keys, key],
        }));
      },
      isWatched: (exchange, symbol) => get().keys.includes(instrumentKey(exchange, symbol)),
    }),
    { name: "quant-terminal-watchlist" },
  ),
);
