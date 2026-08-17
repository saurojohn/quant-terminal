import { describe, expect, it } from "vitest";
import {
  buildAutoTradeConfigIn,
  emptyAutoTradeFormState,
  stateFromConfig,
  validateAutoTradeForm,
} from "./autoTradeFormState";
import type { AutoTradeConfigOut } from "./types";

function baseState() {
  return { ...emptyAutoTradeFormState(), modelId: 4, universeId: 10 };
}

describe("validateAutoTradeForm", () => {
  it("accepts a complete valid form", () => {
    expect(validateAutoTradeForm(baseState())).toEqual({});
  });

  it("requires a model", () => {
    expect(validateAutoTradeForm({ ...baseState(), modelId: null })).toHaveProperty("modelId");
  });

  it("requires a universe", () => {
    expect(validateAutoTradeForm({ ...baseState(), universeId: null })).toHaveProperty("universeId");
  });

  it("rejects a non-positive top_n", () => {
    expect(validateAutoTradeForm({ ...baseState(), topN: 0 })).toHaveProperty("topN");
  });

  it("rejects a non-positive leverage cap", () => {
    expect(validateAutoTradeForm({ ...baseState(), leverageCap: "0" })).toHaveProperty("leverageCap");
    expect(validateAutoTradeForm({ ...baseState(), leverageCap: "not-a-number" })).toHaveProperty("leverageCap");
  });

  it("rejects a margin buffer outside [0, 1)", () => {
    expect(validateAutoTradeForm({ ...baseState(), marginBuffer: "1" })).toHaveProperty("marginBuffer");
    expect(validateAutoTradeForm({ ...baseState(), marginBuffer: "-0.1" })).toHaveProperty("marginBuffer");
  });

  it("accepts a margin buffer of exactly 0", () => {
    expect(validateAutoTradeForm({ ...baseState(), marginBuffer: "0" })).toEqual({});
  });

  it("does not require max_notional_per_tick for a paper account", () => {
    expect(validateAutoTradeForm({ ...baseState(), enabled: true })).toEqual({});
  });

  it("does not require max_notional_per_tick for a disabled draft live config", () => {
    expect(
      validateAutoTradeForm({ ...baseState(), enabled: false }, { isLive: true }),
    ).toEqual({});
  });

  it("requires max_notional_per_tick for an enabled live account", () => {
    expect(
      validateAutoTradeForm({ ...baseState(), enabled: true }, { isLive: true }),
    ).toHaveProperty("maxNotionalPerTick");
  });

  it("rejects a non-positive max_notional_per_tick for an enabled live account", () => {
    expect(
      validateAutoTradeForm(
        { ...baseState(), enabled: true, maxNotionalPerTick: "0" },
        { isLive: true },
      ),
    ).toHaveProperty("maxNotionalPerTick");
  });

  it("accepts a positive max_notional_per_tick for an enabled live account", () => {
    expect(
      validateAutoTradeForm(
        { ...baseState(), enabled: true, maxNotionalPerTick: "10000" },
        { isLive: true },
      ),
    ).toEqual({});
  });
});

describe("buildAutoTradeConfigIn", () => {
  it("maps form state onto the API shape", () => {
    const request = buildAutoTradeConfigIn(baseState());
    expect(request).toEqual({
      model_id: 4,
      universe_id: 10,
      enabled: false,
      top_n: 3,
      allow_short: false,
      leverage_cap: "1",
      interval: "1h",
      min_rebalance_interval_minutes: 60,
      margin_buffer: "0.10",
      min_weight_change: "0.005",
      max_notional_per_tick: null,
    });
  });

  it("passes through a set max_notional_per_tick instead of null", () => {
    const request = buildAutoTradeConfigIn({ ...baseState(), maxNotionalPerTick: "10000" });
    expect(request.max_notional_per_tick).toBe("10000");
  });
});

describe("stateFromConfig", () => {
  it("round-trips a fetched config back into editable form state", () => {
    const config: AutoTradeConfigOut = {
      account_id: 51, model_id: 4, universe_id: 10, enabled: true, top_n: 1, allow_short: false,
      leverage_cap: "1.0000", interval: "1h", min_rebalance_interval_minutes: 1,
      margin_buffer: "0.1000000000", min_weight_change: "0.0050000000", max_notional_per_tick: null,
      kill_switch_tripped: false, kill_switch_reason: null, last_run_at: null,
      created_at: "2026-08-11T13:26:03Z", updated_at: "2026-08-11T13:26:03Z",
    };
    const state = stateFromConfig(config);
    expect(state.modelId).toBe(4);
    expect(state.enabled).toBe(true);
    expect(state.topN).toBe(1);
    expect(state.leverageCap).toBe("1.0000");
    expect(state.maxNotionalPerTick).toBe("");
    expect(validateAutoTradeForm(state)).toEqual({});
  });

  it("round-trips a set max_notional_per_tick", () => {
    const config: AutoTradeConfigOut = {
      account_id: 51, model_id: 4, universe_id: 10, enabled: true, top_n: 1, allow_short: false,
      leverage_cap: "1.0000", interval: "1h", min_rebalance_interval_minutes: 1,
      margin_buffer: "0.1000000000", min_weight_change: "0.0050000000",
      max_notional_per_tick: "10000.00000000",
      kill_switch_tripped: false, kill_switch_reason: null, last_run_at: null,
      created_at: "2026-08-11T13:26:03Z", updated_at: "2026-08-11T13:26:03Z",
    };
    expect(stateFromConfig(config).maxNotionalPerTick).toBe("10000.00000000");
  });
});
