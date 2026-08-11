import { describe, expect, it } from "vitest";
import {
  buildScreenerRequest,
  emptyScreenerFormState,
  referencedFactorNames,
  validateScreenerForm,
} from "./screenerRequest";

describe("validateScreenerForm", () => {
  it("requires a universe to be selected", () => {
    const state = emptyScreenerFormState();
    expect(validateScreenerForm(state)).toBe("请先选择一个标的池");
  });

  it("accepts a universe with no conditions", () => {
    const state = { ...emptyScreenerFormState(), universeId: 1 };
    expect(validateScreenerForm(state)).toBeNull();
  });

  it("rejects a condition with an operator but no threshold", () => {
    const state = {
      ...emptyScreenerFormState(),
      universeId: 1,
      conditions: [{ factor_name: "momentum_20", op: "gt" as const, threshold: null }],
    };
    expect(validateScreenerForm(state)).toBe("有筛选条件未填写完整");
  });

  it("rejects a condition with neither a threshold nor a quantile bound", () => {
    const state = {
      ...emptyScreenerFormState(),
      universeId: 1,
      conditions: [{ factor_name: "momentum_20" }],
    };
    expect(validateScreenerForm(state)).toBe("有筛选条件未填写完整");
  });

  it("accepts a quantile-only condition", () => {
    const state = {
      ...emptyScreenerFormState(),
      universeId: 1,
      conditions: [{ factor_name: "momentum_20", min_quantile: 0.8 }],
    };
    expect(validateScreenerForm(state)).toBeNull();
  });
});

describe("buildScreenerRequest", () => {
  it("maps form state onto the API shape, defaulting ts to null when empty", () => {
    const state = { ...emptyScreenerFormState(), universeId: 3 };
    const request = buildScreenerRequest(state);
    expect(request).toMatchObject({
      universe_id: 3,
      ts: null,
      interval: "1h",
      logic: "and",
      sort: null,
      page: 1,
      page_size: 20,
    });
  });

  it("converts a local datetime-local string to an ISO timestamp", () => {
    const state = { ...emptyScreenerFormState(), universeId: 1, ts: "2026-01-01T00:00" };
    const request = buildScreenerRequest(state);
    expect(request.ts).toBe(new Date("2026-01-01T00:00").toISOString());
  });

  it("builds a sort object only when a sort factor is chosen", () => {
    const state = { ...emptyScreenerFormState(), universeId: 1, sortFactor: "momentum_20", sortDescending: false };
    const request = buildScreenerRequest(state);
    expect(request.sort).toEqual({ factor_name: "momentum_20", descending: false });
  });
});

describe("referencedFactorNames", () => {
  it("dedupes condition factors and appends the sort factor, preserving first-seen order", () => {
    const state = {
      ...emptyScreenerFormState(),
      conditions: [
        { factor_name: "momentum_20", op: "gt" as const, threshold: 0 },
        { factor_name: "volatility_20", op: "lt" as const, threshold: 1 },
        { factor_name: "momentum_20", op: "lt" as const, threshold: 5 },
      ],
      sortFactor: "rsi_14",
    };
    expect(referencedFactorNames(state)).toEqual(["momentum_20", "volatility_20", "rsi_14"]);
  });

  it("does not duplicate the sort factor if it's already referenced by a condition", () => {
    const state = {
      ...emptyScreenerFormState(),
      conditions: [{ factor_name: "momentum_20", op: "gt" as const, threshold: 0 }],
      sortFactor: "momentum_20",
    };
    expect(referencedFactorNames(state)).toEqual(["momentum_20"]);
  });
});
