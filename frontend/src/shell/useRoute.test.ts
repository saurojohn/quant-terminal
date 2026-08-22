import { beforeEach, describe, expect, it } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { useRoute } from "./useRoute";

beforeEach(() => {
  window.history.replaceState(null, "", "/");
});

describe("useRoute", () => {
  it("从当前 hash 读初始状态——别人发来的链接就是这样进来的", () => {
    window.history.replaceState(null, "", "#/paper?account=51");
    const { result } = renderHook(() => useRoute());
    expect(result.current[0]).toEqual({ view: "paper", accountId: 51, symbol: null });
  });

  it("切换模块在历史里留一条,后退回得来", () => {
    window.history.replaceState(null, "", "#/market");
    const before = window.history.length;
    const { result } = renderHook(() => useRoute());

    act(() => result.current[1]({ view: "paper" }));

    expect(window.location.hash).toBe("#/paper");
    expect(window.history.length).toBeGreaterThan(before);
  });

  it("只改参数不留历史记录", () => {
    // 在行情列表里点过十几个合约之后,后退键要按十几下才能离开这一页。
    window.history.replaceState(null, "", "#/market");
    const { result } = renderHook(() => useRoute());
    const before = window.history.length;

    act(() => result.current[1]({ symbol: "gateio:BTC/USDT:USDT" }));
    act(() => result.current[1]({ symbol: "gateio:ETH/USDT:USDT" }));
    act(() => result.current[1]({ symbol: "gateio:SOL/USDT:USDT" }));

    expect(window.history.length).toBe(before);
    expect(result.current[0].symbol).toBe("gateio:SOL/USDT:USDT");
  });

  it("参数变化后状态立刻更新——replaceState 不会触发 hashchange", () => {
    // 忘了这一点的话,地址栏变了但界面没变。
    window.history.replaceState(null, "", "#/paper");
    const { result } = renderHook(() => useRoute());

    act(() => result.current[1]({ accountId: 7 }));

    expect(result.current[0].accountId).toBe(7);
    expect(window.location.hash).toBe("#/paper?account=7");
  });

  it("响应外部的 hash 变化(前后退、手动改地址栏)", () => {
    window.history.replaceState(null, "", "#/market");
    const { result } = renderHook(() => useRoute());

    act(() => {
      window.history.replaceState(null, "", "#/models");
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });

    expect(result.current[0].view).toBe("models");
  });

  it("导航到同一个地方不做任何事", () => {
    window.history.replaceState(null, "", "#/paper?account=7");
    const { result } = renderHook(() => useRoute());
    const before = window.history.length;

    act(() => result.current[1]({ accountId: 7 }));

    expect(window.history.length).toBe(before);
    expect(window.location.hash).toBe("#/paper?account=7");
  });

  it("首次进入把空 hash 补成规范形式,地址栏里才有可复制的链接", () => {
    const { result } = renderHook(() => useRoute());
    expect(window.location.hash).toBe("#/market");
    expect(result.current[0].view).toBe("market");
  });

  it("navigate 读的是当前 hash,不是闭包里那份旧的", () => {
    // 这个回调会被存进各个子组件的 props,闭包里那份可能是好几次导航之前的。
    window.history.replaceState(null, "", "#/market");
    const { result } = renderHook(() => useRoute());
    const navigate = result.current[1];

    act(() => navigate({ view: "paper" }));
    act(() => navigate({ accountId: 9 }));

    expect(window.location.hash).toBe("#/paper?account=9");
  });
});
