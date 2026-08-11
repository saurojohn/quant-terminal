import type { InstrumentRef } from "../screener/types";

export interface FactorEvalRequest {
  factor_name: string;
  universe_id?: number | null;
  members?: InstrumentRef[] | null;
  interval: string;
  start: string;
  end: string;
  sample_interval_hours: number;
  horizon: number;
  decay_horizons: number[];
  n_quantiles: number;
  method: "pearson" | "spearman";
}

export interface ICSummaryOut {
  mean: number | null;
  std: number | null;
  ir: number | null;
  t_stat: number | null;
  p_value: number | null;
  sample_periods: number;
  avg_cross_section_size: number | null;
  ci_low: number | null;
  ci_high: number | null;
}

export interface FactorEvalResponse {
  factor_name: string;
  ic_summary: ICSummaryOut;
  ic_series: Record<string, number>;
  quantile_layer_returns: Record<string, Record<string, number>>;
  recommended_n_quantiles: number;
  is_n_reasonable: boolean;
  decay: Record<string, number>;
}
