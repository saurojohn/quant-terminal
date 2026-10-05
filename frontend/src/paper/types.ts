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
  /** 模拟盘撮合时收的半价差(基点)。`null`/省略 = 不收,与这个字段
   *  加入之前完全一样。 */
  spread_bps?: string | null;
  /** 挂单要**穿过**挂单价才算成交。省略 = false = 触及即成交。 */
  fill_requires_trade_through?: boolean;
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
  spread_bps: string | null;
  fill_requires_trade_through: boolean;
  // 实盘 Phase 2 新增——区分模拟盘/实盘账户,驱动下单二次确认弹窗、
  // 真实资金警示横幅这类只在 mode==="live" 时才该出现的 UI。
  mode: "backtest" | "paper" | "live";
  exchange: string | null;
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
  /** 最低分门槛,null 表示关闭。 */
  min_score: string | null;
  /** 挂单调仓的偏移基点,null = 走市价单。 */
  maker_offset_bps: string | null;
  max_notional_per_tick: string | null;
  /** 单个标的的加仓最多占该标的一根 bar 典型成交额的比例(0.1 = 10%)。null = 不限制。 */
  max_bar_participation: string | null;
  max_drawdown_pct: string | null;
  max_daily_loss_pct: string | null;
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
  /** 最低分门槛,null 表示关闭。 */
  min_score: string | null;
  /** 挂单调仓的偏移基点,null = 走市价单。 */
  maker_offset_bps: string | null;
  max_notional_per_tick: string | null;
  /** 单个标的的加仓最多占该标的一根 bar 典型成交额的比例(0.1 = 10%)。null = 不限制。 */
  max_bar_participation: string | null;
  max_drawdown_pct: string | null;
  max_daily_loss_pct: string | null;
  kill_switch_tripped: boolean;
  kill_switch_reason: string | null;
  last_run_at: string | null;
  created_at: string;
  updated_at: string;
}

// --- 实盘账户(实盘 Phase 1) ---

export type LiveExchangeName = "gateio" | "binance" | "okx" | "bybit";
/** 与后端 `app/schemas/live_account.py::LiveExchangeName` 一一对应。 */

export interface LiveAccountCreate {
  name: string;
  exchange: LiveExchangeName;
  settle_currency: string;
  margin_mode: MarginMode;
  position_mode: PositionMode;
  fee_config: FeeConfigIn;
  api_key: string;
  api_secret: string;
  /** 签名的第三个要素,只有 OKX 需要;其余交易所传 null。 */
  api_passphrase: string | null;
  is_testnet: boolean;
}

export interface LiveAccountOut {
  id: number;
  name: string;
  exchange: string;
  settle_currency: string;
  margin_mode: MarginMode;
  position_mode: PositionMode;
  wallet_balance: string;
  maker_fee: string;
  taker_fee: string;
  liquidation_fee_rate: string;
  is_testnet: boolean;
}

export interface TestConnectionOut {
  ok: boolean;
  currency: string;
  total: string;
  free: string;
  used: string;
}

export interface SkippedAdjustmentOut {
  symbol: string;
  reason: string;
  target_weight: string;
  achieved_weight: string;
}

export interface ScoreSummaryOut {
  universe_size: number;
  selected_size: number;
  selected_mean: number;
  universe_mean: number;
  edge: number;
  dispersion: number;
  top_symbol: string;
  top_score: number;
  bottom_symbol: string;
  bottom_score: number;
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
  model_id: number | null;
  /** 为 null 表示这一轮压根没走到打分那一步(标的池为空/模型不可用/熔断),
   * 与"打了分但都是 0"是两回事。
   *
   * 声明成可选:滚动发布期间前端可能打到还没升级的后端实例,那时这个字段
   * 整个不存在。渲染处按 falsy 判断,不要用 `=== null`。 */
  score_summary?: ScoreSummaryOut | null;
}

/** 提交结果不确定、需要人去交易所后台核对的订单(实盘)。
 * 与 `PendingOrderOut` 分开是因为它**不是挂单**:撤单需要 `exchange_order_id`,
 * 而那正是它缺的东西。 */
/** 一次权益采样。字段名与回测那侧的权益曲线一致,前端才能用同一个图表
 * 组件画实盘净值和回测净值——"拿实盘曲线跟当初那条回测曲线比一比"是这张
 * 表最终要支撑的问题。 */
export interface AccountEquityPointOut {
  ts: string;
  equity: string;
  wallet_balance: string;
  margin_ratio: string | null;
}

export interface EmergencyStopAllOut {
  stopped_account_ids: number[];
  note: string;
}

export interface EmergencyCloseAllOut {
  cancelled_orders: number[];
  closed: { symbol: string; qty: string; side: string }[];
  failed: { symbol: string; error: string }[];
  fully_flat: boolean;
  note: string;
}

export interface AttentionOrderOut {
  order_id: number;
  symbol: string;
  side: OrderSide;
  order_type: OrderType;
  qty: string;
  price: string | null;
  /** 去交易所后台核对时用的就是这个。 */
  client_order_id: string;
  created_at: string;
}

/** 盈亏归因。符号约定与回测报告一致,两份可以直接并排比较。 */
export interface SymbolAttributionOut {
  symbol: string;
  price_pnl: string;
  /** 正数 = 成本(maker 返佣会让它为负)。 */
  fees: string;
  /** 正数 = 收到(净多头在正费率下通常为负)。 */
  funding: string;
  net: string;
  fill_count: number;
}

export interface AttributionOut {
  since: string;
  until: string;
  price_pnl: string;
  fees: string;
  funding: string;
  /** 强平损失(正数 = 损失)。模拟盘的强平不写成交行,单独从
   *  `liquidation_events` 取;实盘的交易所强平以普通成交进 fills,
   *  已计入 price_pnl,两者不重复计数。 */
  liquidation_loss: string;
  net: string;
  /** 四项里拖累最大的那一项;账户纯赚时为 null。 */
  dominant_cost: "price_pnl" | "fees" | "funding" | "liquidation" | null;
  by_symbol: SymbolAttributionOut[];
}

/** 一条对账差异,从被发现到被核销。
 *
 * `local_qty` 是本地成交流水累加出来的净持仓,`remote_qty` 是交易所的真实
 * 持仓。两者对不上说明有仓位变化没经过本系统——交易所侧强平/ADL、或者你
 * 自己在交易所 App 上手工交易过。 */
export interface ReconciliationBreakOut {
  id: number;
  symbol: string;
  kind: string;
  first_seen_at: string;
  last_seen_at: string;
  local_qty: string;
  remote_qty: string;
  delta: string;
  resolved_at: string | null;
  /** `acknowledged`(人核销)或 `disappeared`(差异自行消失)。两者必须分得清:
   * 后者只是"这一轮对上了",完全不代表有人弄明白过发生了什么。 */
  resolution: string | null;
  resolution_note: string | null;
  acknowledged_delta: string | null;
}

/** 一个候选门槛在这个账户历史上的表现。 */
export interface ThresholdOutcomeOut {
  threshold: number;
  rounds: number;
  flat_rounds: number;
  /** 平均总敞口,1.0 表示满仓。 */
  avg_gross: number;
}

export interface ThresholdPreviewOut {
  outcomes: ThresholdOutcomeOut[];
  /** 有打分记录的轮数。`outcomes` 为空时,这个数说明是"还没跑够"还是
   * "跑够了但没有可区分的候选"。 */
  scored_runs: number;
}

export interface CurveMetricsOut {
  points: number;
  span_days: number;
  sample_interval_seconds: number;
  annualized_return: string | null;
  sharpe: string | null;
  /** 正数表示回撤幅度(0.2 = 回撤 20%)。 */
  max_drawdown: string | null;
}

/** 账户 vs 回测的并排指标。只放按周期归一化、因而可比的三个——总收益不在
 * 其中:回测跑三年、账户跑三周,放在一起没有意义。 */
export interface ComparisonOut {
  backtest: CurveMetricsOut | null;
  live: CurveMetricsOut | null;
  resampled_to_seconds: number | null;
  note: string | null;
}
