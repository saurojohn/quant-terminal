import { describe, expect, it } from "vitest";
import { applyPriceUpdate, type PriceEntry } from "./priceStore";

describe("applyPriceUpdate", () => {
  it("首次收到某合约价格时,不产生涨跌方向", () => {
    const result = applyPriceUpdate({}, "gateio:BTC/USDT:USDT", "60000", "t1");
    expect(result["gateio:BTC/USDT:USDT"]).toMatchObject({ price: 60000, direction: null });
  });

  it("价格上涨时方向为 up", () => {
    const prev: Record<string, PriceEntry> = {
      k: { price: 100, ts: "t0", direction: null, version: 1 },
    };
    const result = applyPriceUpdate(prev, "k", "110", "t1");
    expect(result.k.direction).toBe("up");
  });

  it("价格下跌时方向为 down", () => {
    const prev: Record<string, PriceEntry> = {
      k: { price: 100, ts: "t0", direction: null, version: 1 },
    };
    const result = applyPriceUpdate(prev, "k", "90", "t1");
    expect(result.k.direction).toBe("down");
  });

  it("价格不变时方向为 null —— 不该在没有变化时闪动", () => {
    const prev: Record<string, PriceEntry> = {
      k: { price: 100, ts: "t0", direction: "up", version: 1 },
    };
    const result = applyPriceUpdate(prev, "k", "100", "t1");
    expect(result.k.direction).toBeNull();
  });

  it("version 每次更新递增,用于强制重放闪动动画", () => {
    let state = applyPriceUpdate({}, "k", "100", "t0");
    state = applyPriceUpdate(state, "k", "101", "t1");
    state = applyPriceUpdate(state, "k", "102", "t2");
    expect(state.k.version).toBe(3);
  });

  it("非法价格字符串被静默丢弃,不污染既有状态", () => {
    const prev: Record<string, PriceEntry> = {
      k: { price: 100, ts: "t0", direction: null, version: 1 },
    };
    const result = applyPriceUpdate(prev, "k", "not-a-number", "t1");
    expect(result).toBe(prev);
  });

  it("不修改传入的对象(不可变更新)", () => {
    const prev: Record<string, PriceEntry> = {
      k: { price: 100, ts: "t0", direction: null, version: 1 },
    };
    const result = applyPriceUpdate(prev, "k", "200", "t1");
    expect(prev.k.price).toBe(100);
    expect(result).not.toBe(prev);
  });

  it("不同 key 互不影响", () => {
    let state = applyPriceUpdate({}, "a", "100", "t0");
    state = applyPriceUpdate(state, "b", "200", "t0");
    state = applyPriceUpdate(state, "a", "150", "t1");
    expect(state.a.direction).toBe("up");
    expect(state.b.price).toBe(200);
    expect(state.b.direction).toBeNull();
  });
});
