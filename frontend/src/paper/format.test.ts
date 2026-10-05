import { describe, expect, it } from "vitest";
import { marginRatioLevel, money, num, pct } from "./format";

describe("pct", () => {
  it("renders a dash for null", () => {
    expect(pct(null)).toBe("—");
  });

  it("converts a fraction to a percentage with two decimals", () => {
    expect(pct("0.1234")).toBe("12.34%");
  });
});

describe("num", () => {
  it("renders a dash for null", () => {
    expect(num(null)).toBe("—");
  });

  it("defaults to four decimal places", () => {
    expect(num("1.5")).toBe("1.5000");
  });

  it("respects a custom digit count", () => {
    expect(num("1.23456", 2)).toBe("1.23");
  });
});

describe("money", () => {
  it("renders a dash for null", () => {
    expect(money(null)).toBe("—");
  });

  it("adds thousands separators", () => {
    expect(money("1234567.891")).toBe("1,234,567.89");
  });
});

describe("marginRatioLevel", () => {
  it("拿不到保证金率时是 unknown,不是 safe", () => {
    // **这条改过。** 原来返回 "safe" —— 那意味着一个拿不到保证金率的账户
    // 卡片会永远显示安全色:不是少了一条信息,而是在积极地告诉用户
    // "一切正常"。实盘账户在补上这个字段之前正是这种状态,比没有这张
    // 卡片更糟。
    expect(marginRatioLevel(null)).toBe("unknown");
  });

  it("解析不出数字时也是 unknown", () => {
    expect(marginRatioLevel("abc")).toBe("unknown");
  });

  it("is safe below the danger threshold", () => {
    expect(marginRatioLevel("0.5")).toBe("safe");
  });

  it("is danger at and above 0.8", () => {
    expect(marginRatioLevel("0.8")).toBe("danger");
    expect(marginRatioLevel("0.95")).toBe("danger");
  });

  it("is critical at and above 1 (the actual liquidation line)", () => {
    expect(marginRatioLevel("1")).toBe("critical");
    expect(marginRatioLevel("1.5")).toBe("critical");
  });
});
