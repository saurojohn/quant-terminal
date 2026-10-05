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
  walk_forward_folds: number;
  walk_forward_scheme: WalkForwardScheme;
  hyperparams: Record<string, number>;
}

/** 滚动训练里训练窗口怎么随折数移动(功能 #6)。 */
export type WalkForwardScheme = "expanding" | "rolling";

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
  /** 各折 IC 均值之间的标准差。单折时为 null——一个数没有离散程度可言。 */
  ic_mean_std?: number | null;
  /** IC 均值为正的折数。与 `ic_mean_std` 一起,才是 walk-forward 相对
   * 单窗口验证多出来的那部分信息。 */
  folds_positive?: number;
  walk_forward?: {
    folds: number;
    scheme: WalkForwardScheme;
    /** 训练集与测试集之间的隔离带够不够宽。false = 训练窗口末尾的标签
     * 取自测试窗口内部,指标偏乐观。 */
    embargo_sufficient: boolean;
  };
}

/** 一折的样本外指标。 */
export interface MLFoldMetricsOut extends MLModelValMetricsOut {
  fold: number;
  train_start: string;
  train_end: string;
  test_start: string;
  test_end: string;
}

export interface MLModelResultOut {
  val_metrics: MLModelValMetricsOut;
  feature_importance: Record<string, number>;
  ic_series: Record<string, number>;
  /** 可能是 null:切分功能上线之前训练的模型没有逐折数据。 */
  fold_metrics: MLFoldMetricsOut[] | null;
}

export interface MLModelDetailOut extends MLModelSummaryOut {
  feature_factor_names: string[];
  interval: string;
  train_start: string;
  train_end: string;
  val_start: string;
  val_end: string;
  sample_interval_hours: number;
  walk_forward_folds: number;
  walk_forward_scheme: WalkForwardScheme;
  hyperparams: Record<string, number>;
  result: MLModelResultOut | null;
}


// --- 超参网格搜索。形状对应 app/schemas/ml_model.py。 ---

/** 某个算法认识的全部超参名。 */
export interface HyperparamNamesOut {
  algorithm: MLAlgorithm;
  names: string[];
}

/** 搜索请求 = 一份普通训练配置 + 一张超参网格。 */
export interface MLSweepCreate extends MLModelCreate {
  grid: Record<string, unknown[]>;
}

export interface MLSweepPointOut {
  model_id: number;
  status: MLModelStatus;
  /** 只含网格里的键——固定超参每一格都一样,列出来是噪声。 */
  hyperparams: Record<string, unknown>;
  /** 训练完才有;失败/进行中为 null。 */
  val_metrics: MLModelValMetricsOut | null;
  error: string | null;
}

export interface MLSweepSummaryOut {
  id: number;
  name: string;
  algorithm: string;
  grid: Record<string, unknown[]>;
  created_at: string;
  total_points: number;
  completed_points: number;
  failed_points: number;
}

export interface MLSweepDetailOut extends MLSweepSummaryOut {
  points: MLSweepPointOut[];
}
