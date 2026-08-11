import { describe, expect, it } from "vitest";
import { buildModelCreateRequest, emptyModelFormState, validateModelForm } from "./modelFormState";

function baseState() {
  return {
    ...emptyModelFormState(),
    name: "test-model",
    featureFactorNames: ["momentum_7", "rsi_14"],
    universeId: 1,
    trainStart: "2026-01-01T00:00",
    trainEnd: "2026-01-05T00:00",
    valStart: "2026-01-05T00:00",
    valEnd: "2026-01-08T00:00",
  };
}

describe("validateModelForm", () => {
  it("accepts a complete valid form", () => {
    expect(validateModelForm(baseState())).toEqual({});
  });

  it("requires a name", () => {
    expect(validateModelForm({ ...baseState(), name: "  " })).toHaveProperty("name");
  });

  it("requires at least one feature factor", () => {
    expect(validateModelForm({ ...baseState(), featureFactorNames: [] })).toHaveProperty("featureFactorNames");
  });

  it("requires a universe", () => {
    expect(validateModelForm({ ...baseState(), universeId: null })).toHaveProperty("universeId");
  });

  it("rejects a non-positive target horizon", () => {
    expect(validateModelForm({ ...baseState(), targetHorizon: 0 })).toHaveProperty("targetHorizon");
  });

  it("rejects train_end <= train_start", () => {
    expect(
      validateModelForm({ ...baseState(), trainStart: "2026-01-05T00:00", trainEnd: "2026-01-01T00:00" }),
    ).toHaveProperty("trainEnd");
  });

  it("rejects val_end <= val_start", () => {
    expect(
      validateModelForm({ ...baseState(), valStart: "2026-01-08T00:00", valEnd: "2026-01-05T00:00" }),
    ).toHaveProperty("valEnd");
  });

  it("rejects val_start earlier than train_end — validation must not overlap training", () => {
    const errors = validateModelForm({
      ...baseState(),
      trainEnd: "2026-01-05T00:00",
      valStart: "2026-01-03T00:00",
      valEnd: "2026-01-08T00:00",
    });
    expect(errors.valStart).toBe("不能早于训练集结束时间——验证集不能与训练集重叠");
  });

  it("accepts val_start exactly equal to train_end", () => {
    const errors = validateModelForm({
      ...baseState(),
      trainEnd: "2026-01-05T00:00",
      valStart: "2026-01-05T00:00",
    });
    expect(errors.valStart).toBeUndefined();
  });

  it("rejects malformed JSON hyperparams", () => {
    expect(validateModelForm({ ...baseState(), hyperparamsText: "{not json" })).toHaveProperty("hyperparamsText");
  });

  it("rejects a JSON array as hyperparams — must be an object", () => {
    expect(validateModelForm({ ...baseState(), hyperparamsText: "[1,2,3]" })).toHaveProperty("hyperparamsText");
  });

  it("accepts empty hyperparams text", () => {
    expect(validateModelForm({ ...baseState(), hyperparamsText: "" })).toEqual({});
  });

  it("accepts valid JSON object hyperparams", () => {
    expect(validateModelForm({ ...baseState(), hyperparamsText: '{"alpha": 1.0}' })).toEqual({});
  });
});

describe("buildModelCreateRequest", () => {
  it("maps form state onto the API shape", () => {
    const state = { ...baseState(), hyperparamsText: '{"alpha": 2.0}' };
    const request = buildModelCreateRequest(state);

    expect(request).toMatchObject({
      name: "test-model",
      algorithm: "ridge",
      feature_factor_names: ["momentum_7", "rsi_14"],
      target_horizon: 1,
      universe_id: 1,
      interval: "1h",
      sample_interval_hours: 4,
      hyperparams: { alpha: 2.0 },
    });
    expect(request.train_start).toBe(new Date("2026-01-01T00:00").toISOString());
    expect(request.val_end).toBe(new Date("2026-01-08T00:00").toISOString());
  });

  it("defaults hyperparams to an empty object when the text field is blank", () => {
    const request = buildModelCreateRequest(baseState());
    expect(request.hyperparams).toEqual({});
  });
});
