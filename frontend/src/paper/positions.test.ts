import { describe, expect, it } from "vitest";
import { pnlLevel, positionSide } from "./positions";

describe("positionSide", () => {
  it("is long for positive qty", () => {
    expect(positionSide("0.1")).toBe("long");
  });

  it("is short for negative qty", () => {
    expect(positionSide("-0.1")).toBe("short");
  });

  it("treats zero as long (flat positions are filtered out upstream, not displayed)", () => {
    expect(positionSide("0")).toBe("long");
  });
});

describe("pnlLevel", () => {
  it("is neutral for null (no market data yet)", () => {
    expect(pnlLevel(null)).toBe("neutral");
  });

  it("is positive for a gain", () => {
    expect(pnlLevel("12.5")).toBe("positive");
  });

  it("is negative for a loss", () => {
    expect(pnlLevel("-12.5")).toBe("negative");
  });

  it("is neutral for exactly zero", () => {
    expect(pnlLevel("0")).toBe("neutral");
  });
});
