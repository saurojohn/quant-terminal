import type { MLAlgorithm, MLModelCreate, WalkForwardScheme } from "./types";

/** 与后端 `app/services/walk_forward.py::MAX_WALK_FORWARD_FOLDS` 一致。 */
export const MAX_WALK_FORWARD_FOLDS = 12;

export interface MLModelFormState {
  name: string;
  algorithm: MLAlgorithm;
  featureFactorNames: string[];
  targetHorizon: number;
  universeId: number | null;
  interval: string;
  // `datetime-local` 输入(不是 formValidation.ts 里 startDate/endDate 那种
  // 纯日期)——训练/验证窗口的边界需要小时级精度,`val_start >= train_end`
  // 这条硬校验在只有日期粒度时太粗,凑不出合法的短窗口配置。
  trainStart: string;
  trainEnd: string;
  valStart: string;
  valEnd: string;
  sampleIntervalHours: number;
  walkForwardFolds: number;
  walkForwardScheme: WalkForwardScheme;
  hyperparamsText: string;
}

export function emptyModelFormState(): MLModelFormState {
  return {
    name: "",
    algorithm: "ridge",
    featureFactorNames: [],
    targetHorizon: 1,
    universeId: null,
    interval: "1h",
    trainStart: "",
    trainEnd: "",
    valStart: "",
    valEnd: "",
    sampleIntervalHours: 4,
    // 默认 1 折 = 切分之前的单窗口行为,不擅自替既有用法改语义;要多折
    // 得自己挑,那是一个应该有意识做出的选择。
    walkForwardFolds: 1,
    walkForwardScheme: "expanding",
    hyperparamsText: "",
  };
}

/** 纯校验函数,不碰 DOM——同 `factorEvalRequest.ts`/`formValidation.ts`
 * 的既有约定,方便直接单测每条规则,不必逐条通过渲染 + 用户交互触发。
 */
export function validateModelForm(state: MLModelFormState): Record<string, string> {
  const errors: Record<string, string> = {};

  if (state.name.trim() === "") errors.name = "必填";
  if (state.featureFactorNames.length === 0) errors.featureFactorNames = "至少选择一个特征因子";
  if (state.universeId === null) errors.universeId = "请先选择一个标的池";
  if (!Number.isInteger(state.targetHorizon) || state.targetHorizon <= 0) {
    errors.targetHorizon = "必须为正整数";
  }
  if (!Number.isInteger(state.sampleIntervalHours) || state.sampleIntervalHours <= 0) {
    errors.sampleIntervalHours = "必须为正整数";
  }

  if (state.trainStart === "") errors.trainStart = "必填";
  if (state.trainEnd === "") errors.trainEnd = "必填";
  if (state.valStart === "") errors.valStart = "必填";
  if (state.valEnd === "") errors.valEnd = "必填";

  if (state.trainStart !== "" && state.trainEnd !== "" && !(state.trainStart < state.trainEnd)) {
    errors.trainEnd = "训练集结束时间必须晚于开始时间";
  }
  if (state.valStart !== "" && state.valEnd !== "" && !(state.valStart < state.valEnd)) {
    errors.valEnd = "验证集结束时间必须晚于开始时间";
  }
  // 与后端 `MLModelCreate._windows_are_ordered` 同一条规则,提前在前端
  // 拦下——验证集不能与训练集在时间上重叠,否则模型会在看过的数据上
  // 被评估,IC 摘要数字会好看得不真实。
  if (state.trainEnd !== "" && state.valStart !== "" && state.valStart < state.trainEnd) {
    errors.valStart = "不能早于训练集结束时间——验证集不能与训练集重叠";
  }

  if (
    !Number.isInteger(state.walkForwardFolds) ||
    state.walkForwardFolds < 1 ||
    state.walkForwardFolds > MAX_WALK_FORWARD_FOLDS
  ) {
    errors.walkForwardFolds = `必须是 1 到 ${MAX_WALK_FORWARD_FOLDS} 之间的整数`;
  }

  if (state.hyperparamsText.trim() !== "") {
    try {
      const parsed: unknown = JSON.parse(state.hyperparamsText);
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
        errors.hyperparamsText = "必须是一个 JSON 对象,例如 {\"alpha\": 1.0}";
      }
    } catch {
      errors.hyperparamsText = "不是合法的 JSON";
    }
  }

  return errors;
}

export function buildModelCreateRequest(state: MLModelFormState): MLModelCreate {
  const hyperparams =
    state.hyperparamsText.trim() === "" ? {} : (JSON.parse(state.hyperparamsText) as Record<string, number>);
  return {
    name: state.name,
    algorithm: state.algorithm,
    feature_factor_names: state.featureFactorNames,
    target_horizon: state.targetHorizon,
    universe_id: state.universeId as number,
    interval: state.interval,
    train_start: new Date(state.trainStart).toISOString(),
    train_end: new Date(state.trainEnd).toISOString(),
    val_start: new Date(state.valStart).toISOString(),
    val_end: new Date(state.valEnd).toISOString(),
    sample_interval_hours: state.sampleIntervalHours,
    walk_forward_folds: state.walkForwardFolds,
    walk_forward_scheme: state.walkForwardScheme,
    hyperparams,
  };
}
