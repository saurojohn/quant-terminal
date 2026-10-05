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

describe("条件单(实盘 Phase 5)", () => {
  function state(overrides: Partial<OrderFormState> = {}): OrderFormState {
    return { ...emptyOrderFormState(), symbol: "BTC/USDT:USDT", qty: "1", ...overrides };
  }

  it("止损单缺触发价被拦下", () => {
    const errors = validateOrderForm(state({ orderType: "stop_market" }));
    expect(errors.stopPrice).toBeTruthy();
  });

  it("止损限价单触发价和限价都要填", () => {
    const errors = validateOrderForm(state({ orderType: "stop_limit" }));
    expect(errors.stopPrice).toBeTruthy();
    expect(errors.price).toBeTruthy();
  });

  it("填齐之后请求体同时带上 price 与 stop_price", () => {
    const body = buildOrderRequest(
      state({ orderType: "stop_limit", price: "54900", stopPrice: "55000" }),
    );
    expect(body.price).toBe("54900");
    expect(body.stop_price).toBe("55000");
  });

  it("止盈单只需要触发价,不需要限价", () => {
    const s = state({ orderType: "take_profit", stopPrice: "70000" });
    expect(validateOrderForm(s)).toEqual({});
    const body = buildOrderRequest(s);
    expect(body.stop_price).toBe("70000");
    expect(body.price).toBeUndefined();
  });

  it("普通市价单即使填了触发价也不会带进请求体", () => {
    const body = buildOrderRequest(state({ orderType: "market", stopPrice: "55000" }));
    expect(body.stop_price).toBeUndefined();
  });
});
