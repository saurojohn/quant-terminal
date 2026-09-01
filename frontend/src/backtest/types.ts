// 回测任务(Task 21 API / Task 22 UI)相关类型。与 market/types.ts 同一约定:
// 字段名跟后端 Pydantic schema 保持 snake_case,直接对应网络 JSON。

export type ParamFieldType =
  | "int"
  | "decimal"
  /** 留空 = 不开这个功能;允许 0。见后端 `registry.py::ParamField.type`。 */
  | "optional_bps"
  | "bool"
  | "weighting"
  | "period";

export interface ParamFieldSchema {
  type: ParamFieldType;
  default: string | number | boolean;
  description: string;
}

export interface StrategyOut {
  key: string;
  display_name: string;
  description: string;
  params_schema: Record<string, ParamFieldSchema>;
}

export interface FeeConfigIn {
  maker_fee: string;
  taker_fee: string;
  liquidation_fee_rate: string;
}

export interface SlippageConfigIn {
  /** 限价单最多挂住几根 bar 等成交;0 = 不成交即撤(默认)。 */
  limit_resting_bars?: number;
  bps: string;
  /** 冲击成本系数:一笔吃掉整根 bar 全部成交额的单要付多少 bps。
   *  0 = 关闭,滑点与下单量无关。 */
  impact_bps_at_full_bar?: string;
  /** 挂单要**穿过**挂单价才算成交(默认 false = 触及即成交)。 */
  fill_requires_trade_through?: boolean;
}

export interface BacktestCreate {
  strategy_key: string;
  strategy_params: Record<string, string | number | boolean>;
  exchange: string;
  symbols: string[];
  interval: string;
  start: string;
  end: string;
  initial_capital: string;
  leverage: number;
  fee_config: FeeConfigIn;
  slippage_config: SlippageConfigIn;
}

export type BacktestStatus = "pending" | "running" | "completed" | "failed";

export interface BacktestSummaryOut {
  id: number;
  status: BacktestStatus;
  progress_pct: number;
  strategy_id: number;
  universe_id: number;
  start: string;
  end: string;
  initial_capital: string;
  created_at: string;
  finished_at: string | null;
  error: string | null;
}

// --- 结果载荷。形状对应 app/backtest/serialize.py 的输出。 ---

export interface DrawdownOut {
  max_drawdown: string;
  peak_index: number;
  trough_index: number;
  duration_seconds: number;
}

export interface AttributionOut {
  price_pnl: string;
  fees: string;
  funding_cost: string;
  liquidation_loss: string;
  wallet_change: string;
  residual: string;
}

export interface LeverageRunOut {
  symbol: string;
  leverage: number;
  runs: number;
}

export interface PerformanceReportOut {
  initial_equity: string;
  final_equity: string;
  total_return: string;
  annualized_return: string;
  sharpe: string | null;
  sortino: string | null;
  drawdown: DrawdownOut;
  calmar: string | null;
  win_rate: string | null;
  profit_factor: string | null;
  turnover: string;
  funding_paid: string;
  funding_received: string;
  total_fees: string;
  liquidation_count: number;
  liquidation_loss: string;
  max_margin_usage: string;
  leverage_series: LeverageRunOut[];
  attribution: AttributionOut | null;
  sample_size: number;
  degradations: string[];
}

export interface EquityPointOut {
  ts: string;
  equity: string;
  wallet_balance: string;
  used_margin: string;
  gross_exposure: string;
  leverage: Record<string, number>;
}

export interface EquityCurveOut {
  points: EquityPointOut[];
}

export interface FillOut {
  ts: string;
  symbol: string;
  qty: string;
  price: string;
  fee: string;
  realized_pnl: string;
  is_maker: boolean;
}

export interface SkippedAdjustmentOut {
  symbol: string;
  reason: string;
  target_weight: string;
  achieved_weight: string;
}

export interface RebalanceOut {
  ts: string;
  target_weights: Record<string, string>;
  achieved_weights: Record<string, string>;
  deviation: Record<string, string>;
  skipped: SkippedAdjustmentOut[];
  scaled_down: string | null;
  orders: { symbol: string; side: string; qty: string }[];
}

export interface BacktestResultOut {
  metrics: PerformanceReportOut;
  equity_curve: EquityCurveOut;
  fills: FillOut[];
  rebalances: RebalanceOut[];
  degradations: { items: string[] };
}

export interface BacktestDetailOut extends BacktestSummaryOut {
  params: Record<string, unknown>;
  fee_config: Record<string, unknown>;
  slippage_config: Record<string, unknown>;
  result: BacktestResultOut | null;
}

// --- 参数扫描(功能 #5)。一次扫描 = 同一份配置 × 一组策略参数的笛卡尔积。 ---

export interface SweepCreate extends BacktestCreate {
  name: string;
  /** {策略参数名: [取值...]}。没出现在这里的参数用 `strategy_params` 的固定值。 */
  grid: Record<string, (string | number | boolean)[]>;
  /** 成本轴网格,与 `grid` 做笛卡尔积。省略 = 全部格点共用同一份成本配置。 */
  cost_grid?: Record<string, string[]>;
  /** 把 `[start, end]` 等分成几段互不重叠的样本外窗口,每段单独跑一次。
   *  1(默认)= 整段跑一次。 */
  window_count?: number;
}

export interface SweepPointOut {
  run_id: number;
  /** 这一格实际跑的区间。多窗口扫描里每格各不相同 —— 前端靠它算同期基准。 */
  start: string;
  end: string;
  status: BacktestStatus;
  progress_pct: number;
  /** 只含被扫的参数——固定参数每格都一样,后端不重复回。 */
  params: Record<string, string | number | boolean>;
  metrics: PerformanceReportOut | null;
  error: string | null;
}

export interface SweepSummaryOut {
  id: number;
  name: string;
  strategy_key: string;
  grid: Record<string, (string | number | boolean)[]>;
  created_at: string;
  total_points: number;
  completed_points: number;
  failed_points: number;
}

export interface SweepDetailOut extends SweepSummaryOut {
  points: SweepPointOut[];
}
