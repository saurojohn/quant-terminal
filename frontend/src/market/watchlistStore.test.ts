import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { useWatchlistStore } from "./watchlistStore";

describe("useWatchlistStore", () => {
  beforeEach(() => {
    useWatchlistStore.setState({ keys: [] });
  });

  afterEach(() => {
    localStorage.clear();
  });

  it("初始为空", () => {
    expect(useWatchlistStore.getState().keys).toEqual([]);
  });

  it("toggle 加入自选", () => {
    useWatchlistStore.getState().toggle("gateio", "BTC/USDT:USDT");
    expect(useWatchlistStore.getState().isWatched("gateio", "BTC/USDT:USDT")).toBe(true);
  });

  it("再次 toggle 移出自选", () => {
    const { toggle } = useWatchlistStore.getState();
    toggle("gateio", "BTC/USDT:USDT");
    toggle("gateio", "BTC/USDT:USDT");
    expect(useWatchlistStore.getState().isWatched("gateio", "BTC/USDT:USDT")).toBe(false);
  });

  it("同一 symbol 不同交易所是独立的两条记录", () => {
    const { toggle } = useWatchlistStore.getState();
    toggle("gateio", "BTC/USDT:USDT");
    expect(useWatchlistStore.getState().isWatched("binance", "BTC/USDT:USDT")).toBe(false);
    expect(useWatchlistStore.getState().isWatched("gateio", "BTC/USDT:USDT")).toBe(true);
  });

  it("持久化到 localStorage,键名固定", () => {
    useWatchlistStore.getState().toggle("gateio", "ETH/USDT:USDT");
    const raw = localStorage.getItem("quant-terminal-watchlist");
    expect(raw).not.toBeNull();
    expect(JSON.parse(raw as string).state.keys).toContain("gateio:ETH/USDT:USDT");
  });
});
