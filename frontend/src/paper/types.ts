// 模拟盘(Task 24 API / Task 25 UI)相关类型。字段名与后端 Pydantic schema
// 保持一致的 snake_case——直接对应网络 JSON,与 market/types.ts、
// backtest/types.ts 同一约定。

export type MarginMode = "cross" | "isolated";
export type PositionMode = "one_way" | "hedge";
export type OrderSide = "buy" | "sell";
export type OrderType = "market" | "limit" | "stop_market" | "stop_limit" | "take_profit";
export type TimeInForce = "gtc" | "ioc" | "fok" | "post_only";
export type OrderStatus =
  | "new"
  | "partially_filled"
  | "filled"
  | "canceled"
  | "rejected"
  | "expired";

export interface FeeConfigIn {
  maker_fee: string;
  taker_fee: string;
  liquidation_fee_rate: string;
}

export interface AccountCreate {
  name: string;
  settle_currency: string;
  wallet_balance: string;
  margin_mode: MarginMode;
  position_mode: PositionMode;
  fee_config: FeeConfigIn;
}

export interface AccountOut {
  id: number;
  name: string;
  settle_currency: string;
  margin_mode: MarginMode;
  position_mode: PositionMode;
  wallet_balance: string;
  equity: string;
  available_margin: string;
  used_margin: string;
  margin_ratio: string | null;
  maker_fee: string;
  taker_fee: string;
  liquidation_fee_rate: string;
}

export interface OrderCreate {
  exchange: string;
  symbol: string;
  side: OrderSide;
  order_type: OrderType;
  qty: string;
  price?: string;
  stop_price?: string;
  reduce_only?: boolean;
  time_in_force?: TimeInForce;
  client_order_id?: string;
}

export interface OrderPreviewOut {
  accepted: boolean;
  required_margin: string | null;
  liquidation_price: string | null;
  rejection_code: string | null;
  rejection_message: string | null;
}

export interface FillOut {
  order_id: number;
  symbol: string;
  price: string;
  qty: string;
  fee: string;
  is_maker: boolean;
  realized_pnl: string;
  ts: string;
}

export interface OrderOut {
  accepted: boolean;
  order_id: number | null;
  status: OrderStatus | null;
  fill: FillOut | null;
  rejection_code: string | null;
  rejection_message: string | null;
}

export interface PendingOrderOut {
  order_id: number;
  symbol: string;
  side: OrderSide;
  order_type: OrderType;
  qty: string;
  price: string | null;
  stop_price: string | null;
  reduce_only: boolean;
  time_in_force: TimeInForce;
}

export interface PositionOut {
  symbol: string;
  qty: string;
  entry_price: string;
  mark_price: string | null;
  leverage: number;
  isolated_margin: string;
  unrealized_pnl: string | null;
  liquidation_price: string | null;
  margin_ratio: string | null;
}

export interface FundingPaymentOut {
  symbol: string;
  rate: string;
  amount: string;
  ts: string;
}

export interface LeverageChangeIn {
  symbol: string;
  leverage: number;
}

export interface LeverageChangeOut {
  accepted: boolean;
  rejection: string | null;
}

// 模拟盘账户 WS(`/ws/paper/{account_id}`)推送的事件——`app.services.
// paper_engine.PaperTradingEngine._publish`/`_publish_position` 的镜像。
export interface PaperFillEvent {
  type: "fill";
  symbol: string;
  order_id: number;
  qty: string;
  price: string;
  fee: string;
  is_maker: boolean;
  realized_pnl: string;
  ts: string;
}

export interface PaperPositionEvent {
  type: "position";
  symbol: string;
  flat: boolean;
  qty?: string;
  entry_price?: string;
  leverage?: number;
}

export interface PaperLiquidationEvent {
  type: "liquidation";
  symbol: string;
  qty: string;
  price: string;
  loss: string;
  ts: string;
}

export interface PaperFundingEvent {
  type: "funding";
  symbol: string;
  rate: string;
  amount: string;
  ts: string;
}

export type PaperAccountEvent =
  | PaperFillEvent
  | PaperPositionEvent
  | PaperLiquidationEvent
  | PaperFundingEvent;

// --- 自动调仓(Phase D) ---

export interface AutoTradeConfigIn {
  model_id: number;
  universe_id: number;
  enabled: boolean;
  top_n: number;
  allow_short: boolean;
  leverage_cap: string;
  interval: string;
  min_rebalance_interval_minutes: number;
  margin_buffer: string;
  min_weight_change: string;
}

export interface AutoTradeConfigOut {
  account_id: number;
  model_id: number;
  universe_id: number;
  enabled: boolean;
  top_n: number;
  allow_short: boolean;
  leverage_cap: string;
  interval: string;
  min_rebalance_interval_minutes: number;
  margin_buffer: string;
  min_weight_change: string;
  kill_switch_tripped: boolean;
  kill_switch_reason: string | null;
  last_run_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface SkippedAdjustmentOut {
  symbol: string;
  reason: string;
  target_weight: string;
  achieved_weight: string;
}

export interface AutoTradeRunOut {
  id: number;
  account_id: number;
  ts: string;
  target_weights: Record<string, string>;
  achieved_weights: Record<string, string>;
  skipped: SkippedAdjustmentOut[];
  scaled_down: string | null;
  order_count: number;
  error: string | null;
  created_at: string;
}
