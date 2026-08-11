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
  it("is safe when there is no position (null ratio)", () => {
    expect(marginRatioLevel(null)).toBe("safe");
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
