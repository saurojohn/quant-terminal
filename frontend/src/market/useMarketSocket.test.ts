import { describe, expect, it } from "vitest";
import { diffSubscriptions } from "./useMarketSocket";

describe("diffSubscriptions", () => {
  it("全新列表:全部需要订阅,无需退订", () => {
    const result = diffSubscriptions(new Set(), new Set(["a", "b"]));
    expect(result.toSubscribe.sort()).toEqual(["a", "b"]);
    expect(result.toUnsubscribe).toEqual([]);
  });

  it("列表清空:全部需要退订", () => {
    const result = diffSubscriptions(new Set(["a", "b"]), new Set());
    expect(result.toSubscribe).toEqual([]);
    expect(result.toUnsubscribe.sort()).toEqual(["a", "b"]);
  });

  it("增删混合:只返回真正变化的部分", () => {
    const result = diffSubscriptions(new Set(["a", "b"]), new Set(["b", "c"]));
    expect(result.toSubscribe).toEqual(["c"]);
    expect(result.toUnsubscribe).toEqual(["a"]);
  });

  it("完全相同:两边都是空数组", () => {
    const result = diffSubscriptions(new Set(["a", "b"]), new Set(["a", "b"]));
    expect(result.toSubscribe).toEqual([]);
    expect(result.toUnsubscribe).toEqual([]);
  });
});
