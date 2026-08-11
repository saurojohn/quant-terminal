import { create } from "zustand";

export type PriceDirection = "up" | "down" | null;

export interface PriceEntry {
  price: number;
  ts: string;
  direction: PriceDirection;
  /** 每次更新自增。列表用它当 React key 的一部分来强制重挂载闪动元素——
   * CSS 动画只在元素挂载或 class 变化时触发,同一个 class 连续两次赋值
   * 不会重新播放动画,`version` 就是用来打破这种"没变化"的错觉。 */
  version: number;
}

/** 把一条行情推送并入既有价格表,返回**新对象**(不可变更新,配合 zustand
 * 的浅比较订阅)。方向的判定只在有历史价格时才有意义——第一次收到某个
 * 合约的价格时不该显示涨跌闪动,那不是"涨了"或"跌了",只是"终于有数据了"。
 */
export function applyPriceUpdate(
  prev: Record<string, PriceEntry>,
  key: string,
  priceRaw: string,
  ts: string,
): Record<string, PriceEntry> {
  const price = Number(priceRaw);
  if (!Number.isFinite(price)) {
    // 畸形推送不该污染状态,也不该让整个列表崩掉——静默丢弃这一条即可,
    // 下一条正常的推送会很快覆盖过来。
    return prev;
  }
  const previous = prev[key];
  const direction: PriceDirection =
    previous === undefined
      ? null
      : price > previous.price
        ? "up"
        : price < previous.price
          ? "down"
          : null;

  return {
    ...prev,
    [key]: { price, ts, direction, version: (previous?.version ?? 0) + 1 },
  };
}

interface PriceState {
  prices: Record<string, PriceEntry>;
  update: (key: string, priceRaw: string, ts: string) => void;
}

export const usePriceStore = create<PriceState>((set) => ({
  prices: {},
  update: (key, priceRaw, ts) =>
    set((state) => ({ prices: applyPriceUpdate(state.prices, key, priceRaw, ts) })),
}));
