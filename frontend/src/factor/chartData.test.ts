import { describe, expect, it } from "vitest";
import { icSeriesToLineChart, quantileLayersToLineChart } from "./chartData";

describe("icSeriesToLineChart", () => {
  it("sorts points chronologically into a single named series", () => {
    const series = icSeriesToLineChart({
      "2026-01-02T00:00:00Z": 0.2,
      "2026-01-01T00:00:00Z": 0.1,
    });
    expect(series).toHaveLength(1);
    expect(series[0].name).toBe("IC");
    expect(series[0].points.map((p) => p.value)).toEqual([0.1, 0.2]);
  });
});

describe("quantileLayersToLineChart", () => {
  it("compounds per-period returns into a cumulative curve per layer", () => {
    const series = quantileLayersToLineChart({
      "0": { "2026-01-01T00:00:00Z": 0.1, "2026-01-02T00:00:00Z": 0.1 },
      "1": { "2026-01-01T00:00:00Z": -0.05, "2026-01-02T00:00:00Z": 0.0 },
    });
    expect(series).toHaveLength(2);
    // 层 0: (1.1 * 1.1) - 1 = 0.21
    expect(series[0].name).toBe("层 0");
    expect(series[0].points[1].value).toBeCloseTo(0.21, 10);
    // 层 1: (0.95 * 1.0) - 1 = -0.05
    expect(series[1].points[1].value).toBeCloseTo(-0.05, 10);
  });

  it("orders layers numerically, not lexicographically", () => {
    const series = quantileLayersToLineChart({
      "10": { "2026-01-01T00:00:00Z": 0 },
      "2": { "2026-01-01T00:00:00Z": 0 },
    });
    expect(series.map((s) => s.name)).toEqual(["层 2", "层 10"]);
  });
});
