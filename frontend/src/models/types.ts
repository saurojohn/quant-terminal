// ML 训练任务(Phase A/B API)相关类型。字段名跟后端 Pydantic schema
// 保持 snake_case,直接对应网络 JSON——与 backtest/types.ts 同一约定。

import type { ICSummaryOut } from "../factor/types";

export type MLAlgorithm = "ridge" | "hist_gradient_boosting";
export type MLModelStatus = "pending" | "running" | "completed" | "failed";

export interface MLModelCreate {
  name: string;
  algorithm: MLAlgorithm;
  feature_factor_names: string[];
  target_horizon: number;
  universe_id: number;
  interval: string;
  train_start: string;
  train_end: string;
  val_start: string;
  val_end: string;
  sample_interval_hours: number;
  hyperparams: Record<string, number>;
}

export interface MLModelSummaryOut {
  id: number;
  name: string;
  status: MLModelStatus;
  algorithm: MLAlgorithm;
  progress_pct: number;
  universe_id: number;
  target_horizon: number;
  created_at: string;
  finished_at: string | null;
  error: string | null;
}

export interface MLModelValMetricsOut {
  ic_summary: ICSummaryOut;
  // 与 `ic_summary` 的字段同理:退化样本(比如验证窗口标的数不足 3 个)
  // 下后端会把这些也算成 NaN,序列化成 null——不是"这条数据丢了"。
  rmse: number | null;
  mae: number | null;
  r2: number | null;
  train_row_count: number;
  val_row_count: number;
}

export interface MLModelResultOut {
  val_metrics: MLModelValMetricsOut;
  feature_importance: Record<string, number>;
  ic_series: Record<string, number>;
}

export interface MLModelDetailOut extends MLModelSummaryOut {
  feature_factor_names: string[];
  interval: string;
  train_start: string;
  train_end: string;
  val_start: string;
  val_end: string;
  sample_interval_hours: number;
  hyperparams: Record<string, number>;
  result: MLModelResultOut | null;
}
