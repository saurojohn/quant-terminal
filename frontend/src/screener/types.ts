export interface InstrumentRef {
  exchange: string;
  symbol: string;
}

export interface FactorOut {
  name: string;
  description: string;
  lookback: number;
}

export interface FactorValueOut {
  factor_name: string;
  ts: string;
  value: number;
  rank_pct: number | null;
}

export type ScreenerOp = "gt" | "gte" | "lt" | "lte" | "eq";

export interface ScreenerCondition {
  factor_name: string;
  op?: ScreenerOp | null;
  threshold?: number | null;
  min_quantile?: number | null;
  max_quantile?: number | null;
}

export interface ScreenerSort {
  factor_name: string;
  descending: boolean;
}

export interface ScreenerRequest {
  universe_id?: number | null;
  members?: InstrumentRef[] | null;
  ts?: string | null;
  interval: string;
  /** 筛选表达式;非空时后端忽略 conditions/logic。 */
  expression?: string | null;
  conditions: ScreenerCondition[];
  logic: "and" | "or";
  sort?: ScreenerSort | null;
  page: number;
  page_size: number;
}

export interface ScreenerResultItem {
  exchange: string;
  symbol: string;
  factors: Record<string, FactorValueOut>;
}

export interface ScreenerResponse {
  total: number;
  page: number;
  page_size: number;
  results: ScreenerResultItem[];
}
