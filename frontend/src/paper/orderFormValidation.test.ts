import { describe, expect, it } from "vitest";
import {
  buildOrderRequest,
  emptyOrderFormState,
  validateOrderForm,
  type OrderFormState,
} from "./orderFormValidation";

function validState(overrides: Partial<OrderFormState> = {}): OrderFormState {
  return {
    ...emptyOrderFormState(),
    exchange: "gateio",
    symbol: "BTC/USDT:USDT",
    qty: "0.1",
    ...overrides,
  };
}

describe("validateOrderForm", () => {
  it("passes for a valid market order", () => {
    expect(validateOrderForm(validState())).toEqual({});
  });

  it("requires a symbol", () => {
    expect(validateOrderForm(validState({ symbol: "" }))).toHaveProperty("symbol");
  });

  it("rejects a blank quantity", () => {
    expect(validateOrderForm(validState({ qty: "" }))).toHaveProperty("qty");
  });

  it("rejects a non-positive quantity", () => {
    expect(validateOrderForm(validState({ qty: "0" }))).toHaveProperty("qty");
    expect(validateOrderForm(validState({ qty: "-1" }))).toHaveProperty("qty");
  });

  it("rejects a non-numeric quantity", () => {
    expect(validateOrderForm(validState({ qty: "abc" }))).toHaveProperty("qty");
  });

  it("requires a price for limit orders", () => {
    expect(
      validateOrderForm(validState({ orderType: "limit", price: "" })),
    ).toHaveProperty("price");
  });

  it("does not require a price for market orders even if blank", () => {
    expect(validateOrderForm(validState({ orderType: "market", price: "" }))).toEqual({});
  });

  it("accepts a limit order with a positive price", () => {
    expect(
      validateOrderForm(validState({ orderType: "limit", price: "50000" })),
    ).toEqual({});
  });
});

describe("buildOrderRequest", () => {
  it("omits price for market orders", () => {
    const body = buildOrderRequest(validState({ orderType: "market", price: "50000" }));
    expect(body.price).toBeUndefined();
  });

  it("includes price for limit orders", () => {
    const body = buildOrderRequest(validState({ orderType: "limit", price: "50000" }));
    expect(body.price).toBe("50000");
  });

  it("carries through side, qty, and reduce_only", () => {
    const body = buildOrderRequest(validState({ side: "sell", qty: "0.5", reduceOnly: true }));
    expect(body.side).toBe("sell");
    expect(body.qty).toBe("0.5");
    expect(body.reduce_only).toBe(true);
  });
});
