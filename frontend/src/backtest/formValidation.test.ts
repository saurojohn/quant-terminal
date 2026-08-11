import { describe, expect, it } from "vitest";
import { buildRequest, emptyFormState, validateForm, type BacktestFormState } from "./formValidation";

function validState(overrides: Partial<BacktestFormState> = {}): BacktestFormState {
  return {
    ...emptyFormState(),
    strategyKey: "momentum_rotation",
    symbols: ["BTC/USDT:USDT"],
    startDate: "2024-01-01",
    endDate: "2024-06-01",
    initialCapital: "100000",
    leverage: "1",
    makerFee: "-0.0001",
    takerFee: "0.00075",
    ...overrides,
  };
}

describe("validateForm", () => {
  it("passes for a fully filled-in, internally consistent form", () => {
    expect(validateForm(validState(), {})).toEqual({});
  });

  it("requires a strategy to be selected", () => {
    expect(validateForm(validState({ strategyKey: "" }), {})).toHaveProperty("strategyKey");
  });

  it("requires at least one symbol", () => {
    expect(validateForm(validState({ symbols: [] }), {})).toHaveProperty("symbols");
  });

  it("rejects end date not after start date", () => {
    const errors = validateForm(
      validState({ startDate: "2024-06-01", endDate: "2024-01-01" }),
      {},
    );
    expect(errors).toHaveProperty("endDate");
  });

  it("rejects end date equal to start date", () => {
    const errors = validateForm(
      validState({ startDate: "2024-01-01", endDate: "2024-01-01" }),
      {},
    );
    expect(errors).toHaveProperty("endDate");
  });

  it.each(["0", "-100", "abc", ""])("rejects a non-positive initial_capital %s", (value) => {
    expect(validateForm(validState({ initialCapital: value }), {})).toHaveProperty(
      "initialCapital",
    );
  });

  it.each(["0", "-1", "1.5", "abc"])("rejects a non-positive-integer leverage %s", (value) => {
    expect(validateForm(validState({ leverage: value }), {})).toHaveProperty("leverage");
  });

  it("requires maker_fee — no default is guessed client-side either", () => {
    expect(validateForm(validState({ makerFee: "" }), {})).toHaveProperty("makerFee");
  });

  it("requires taker_fee", () => {
    expect(validateForm(validState({ takerFee: "" }), {})).toHaveProperty("takerFee");
  });

  it("accepts a negative maker_fee (Gate.io maker rebates are negative)", () => {
    expect(validateForm(validState({ makerFee: "-0.0002" }), {})).toEqual({});
  });

  it("surfaces param-level errors passed in from ParamsForm", () => {
    const errors = validateForm(validState(), { top_n: "必须为正整数" });
    expect(errors.top_n).toBe("必须为正整数");
  });
});

describe("buildRequest", () => {
  it("stamps start/end as UTC midnight rather than relying on browser-local parsing", () => {
    const request = buildRequest(validState({ startDate: "2024-03-01", endDate: "2024-03-02" }));
    expect(request.start).toBe("2024-03-01T00:00:00Z");
    expect(request.end).toBe("2024-03-02T00:00:00Z");
  });

  it("defaults slippage bps and liquidation_fee_rate to 0 when left blank", () => {
    const request = buildRequest(validState({ slippageBps: "", liquidationFeeRate: "" }));
    expect(request.slippage_config.bps).toBe("0");
    expect(request.fee_config.liquidation_fee_rate).toBe("0");
  });

  it("passes fee values through verbatim, as strings (Decimal on the wire)", () => {
    const request = buildRequest(validState({ makerFee: "-0.0001", takerFee: "0.00075" }));
    expect(request.fee_config.maker_fee).toBe("-0.0001");
    expect(request.fee_config.taker_fee).toBe("0.00075");
  });

  it("coerces leverage to a number", () => {
    const request = buildRequest(validState({ leverage: "5" }));
    expect(request.leverage).toBe(5);
    expect(typeof request.leverage).toBe("number");
  });
});
