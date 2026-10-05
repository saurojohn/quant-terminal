// 行情列表(Task 10)相关类型。字段名与后端 Pydantic schema 保持一致的
// snake_case——直接对应网络 JSON,不额外引入一层 camelCase 映射,减少
// "映射写错导致某个字段悄悄丢失"的可能性。

export interface Instrument {
  exchange: string;
  symbol: string;
  contract_type: string;
  base: string;
  quote: string;
  settle: string;
  tick_size: string;
  qty_step: string;
  min_qty: string;
  min_notional: string;
  contract_size: string;
  max_leverage: number;
  margin_model: string;
  funding_interval_hours: number;
  status: string;
  listed_at: string;
  delisted_at: string | null;
}

export interface Kline {
  open_time: string;
  open: string;
  high: string;
  low: string;
  close: string;
  volume: string;
  quote_volume: string;
  trades: number;
}

export interface FundingRate {
  funding_time: string;
  rate: string;
  mark_price: string;
}

export interface FundingStatus {
  exchange: string;
  symbol: string;
  current_rate: string | null;
  last_funding_time: string | null;
  next_funding_time: string;
}

export interface OpenInterest {
  ts: string;
  oi: string;
  oi_value: string | null;
}

/** 批量持仓量端点的单项——比 `OpenInterest` 多带 exchange/symbol,好把
 * 批量响应里的每一项对应回是哪个合约。 */
export interface OpenInterestStatus {
  exchange: string;
  symbol: string;
  ts: string;
  oi: string;
  oi_value: string | null;
}

/** 唯一标识一个合约。跨交易所场景下 symbol 本身不够——见 DESIGN.md AD-2
 * 之外的另一个教训:Binance 的 "BTCUSDT" 这类原始符号天生二义,规范化
 * symbol 仍然要配交易所才能唯一定位。 */
export function instrumentKey(exchange: string, symbol: string): string {
  return `${exchange}:${symbol}`;
}

/** `/api/klines/batch` 的一项。 */
export interface SymbolKlinesOut {
  exchange: string;
  symbol: string;
  klines: Kline[];
}
