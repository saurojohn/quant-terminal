import type { OrderCreate, OrderSide, OrderType } from "./types";

export interface OrderFormState {
  exchange: string;
  symbol: string;
  side: OrderSide;
  orderType: OrderType;
  qty: string;
  price: string;
  stopPrice: string;
  reduceOnly: boolean;
}

/** 触发价类订单——下单时必须给 `stop_price`。 */
const TRIGGER_ORDER_TYPES: ReadonlySet<OrderType> = new Set([
  "stop_market",
  "stop_limit",
  "take_profit",
]);

/** 触发后按限价挂出的订单——除触发价外还要给限价。 */
const LIMIT_PRICED_ORDER_TYPES: ReadonlySet<OrderType> = new Set(["limit", "stop_limit"]);

export function needsTriggerPrice(orderType: OrderType): boolean {
  return TRIGGER_ORDER_TYPES.has(orderType);
}

export function needsLimitPrice(orderType: OrderType): boolean {
  return LIMIT_PRICED_ORDER_TYPES.has(orderType);
}

export function emptyOrderFormState(): OrderFormState {
  return {
    exchange: "",
    symbol: "",
    side: "buy",
    orderType: "market",
    qty: "",
    price: "",
    stopPrice: "",
    reduceOnly: false,
  };
}

/** 纯校验函数,不碰 DOM——与 `backtest/formValidation.ts` 同一约定,
 * 组件测试与纯函数测试因此可以分开写,不必每条规则都靠渲染 + 交互触发。
 */
export function validateOrderForm(state: OrderFormState): Record<string, string> {
  const errors: Record<string, string> = {};

  if (state.symbol === "") errors.symbol = "请选择合约";

  const qty = Number(state.qty);
  if (state.qty.trim() === "" || !Number.isFinite(qty) || qty <= 0) {
    errors.qty = "必须为正数";
  }

  if (needsLimitPrice(state.orderType)) {
    const price = Number(state.price);
    if (state.price.trim() === "" || !Number.isFinite(price) || price <= 0) {
      errors.price = "限价单必须填写限价";
    }
  }

  // 条件单没有触发价是无意义的——后端适配器层也会在发出任何网络请求之前
  // 拒绝(`UnsupportedOrderTypeError`),这里提前拦住只是为了不让用户白跑
  // 一次请求。
  if (needsTriggerPrice(state.orderType)) {
    const stopPrice = Number(state.stopPrice);
    if (state.stopPrice.trim() === "" || !Number.isFinite(stopPrice) || stopPrice <= 0) {
      errors.stopPrice = "条件单必须填写触发价";
    }
  }

  return errors;
}

/** 预览与真正下单共用同一份请求体——两处如果各自拼一份,数量/价格转换
 * 稍有出入就会导致"预览的强平价"与"真的下单后的强平价"对不上。
 */
export function buildOrderRequest(state: OrderFormState): OrderCreate {
  const body: OrderCreate = {
    exchange: state.exchange,
    symbol: state.symbol,
    side: state.side,
    order_type: state.orderType,
    qty: state.qty,
    reduce_only: state.reduceOnly,
  };
  if (needsLimitPrice(state.orderType) && state.price.trim() !== "") {
    body.price = state.price;
  }
  if (needsTriggerPrice(state.orderType) && state.stopPrice.trim() !== "") {
    body.stop_price = state.stopPrice;
  }
  return body;
}
