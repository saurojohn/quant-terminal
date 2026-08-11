import { describe, expect, it } from "vitest";
import {
  buildFactorEvalRequest,
  emptyFactorEvalFormState,
  parseDecayHorizons,
  validateFactorEvalForm,
} from "./factorEvalRequest";

describe("parseDecayHorizons", () => {
  it("parses a comma-separated list into deduped numbers", () => {
    expect(parseDecayHorizons("1, 3, 5, 3")).toEqual([1, 3, 5]);
  });

  it("returns an empty array for blank input", () => {
    expect(parseDecayHorizons("")).toEqual([]);
    expect(parseDecayHorizons("   ")).toEqual([]);
  });
});

describe("validateFactorEvalForm", () => {
  const base = { ...emptyFactorEvalFormState("momentum_20"), universeId: 1, start: "2026-01-01T00:00", end: "2026-01-05T00:00" };

  it("accepts a complete valid form", () => {
    expect(validateFactorEvalForm(base)).toBeNull();
  });

  it("requires a factor", () => {
    expect(validateFactorEvalForm({ ...base, factorName: "" })).toBe("请选择一个因子");
  });

  it("requires a universe", () => {
    expect(validateFactorEvalForm({ ...base, universeId: null })).toBe("请先选择一个标的池");
  });

  it("rejects start >= end", () => {
    expect(validateFactorEvalForm({ ...base, start: "2026-01-05T00:00", end: "2026-01-01T00:00" })).toBe(
      "开始时间必须早于结束时间",
    );
  });

  it("rejects a non-positive sample interval", () => {
    expect(validateFactorEvalForm({ ...base, sampleIntervalHours: 0 })).toBe("采样间隔必须大于 0");
  });

  it("rejects decay horizons that aren't positive numbers", () => {
    expect(validateFactorEvalForm({ ...base, decayHorizonsText: "1,-2,3" })).toBe(
      "衰减曲线的持有期必须是正数,用逗号分隔",
    );
  });
});

describe("buildFactorEvalRequest", () => {
  it("maps form state onto the API shape", () => {
    const state = {
      ...emptyFactorEvalFormState("momentum_20"),
      universeId: 4,
      start: "2026-01-01T00:00",
      end: "2026-01-05T00:00",
      decayHorizonsText: "1,2,3",
    };
    const request = buildFactorEvalRequest(state);
    expect(request).toMatchObject({
      factor_name: "momentum_20",
      universe_id: 4,
      interval: "1h",
      sample_interval_hours: 24,
      horizon: 1,
      decay_horizons: [1, 2, 3],
      n_quantiles: 3,
      method: "spearman",
    });
    expect(request.start).toBe(new Date("2026-01-01T00:00").toISOString());
    expect(request.end).toBe(new Date("2026-01-05T00:00").toISOString());
  });
});
