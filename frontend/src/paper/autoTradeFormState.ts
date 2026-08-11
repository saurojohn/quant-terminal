import type { AutoTradeConfigIn, AutoTradeConfigOut } from "./types";

export interface AutoTradeFormState {
  modelId: number | null;
  universeId: number | null;
  enabled: boolean;
  topN: number;
  allowShort: boolean;
  leverageCap: string;
  interval: string;
  minRebalanceIntervalMinutes: number;
  marginBuffer: string;
  minWeightChange: string;
}

export function emptyAutoTradeFormState(): AutoTradeFormState {
  return {
    modelId: null,
    universeId: null,
    // 默认关闭——与后端 `AutoTradeConfigIn.enabled` 默认值同一个理由,
    // 首次配置不该顺手就开始自动下单。
    enabled: false,
    topN: 3,
    allowShort: false,
    leverageCap: "1",
    interval: "1h",
    minRebalanceIntervalMinutes: 60,
    marginBuffer: "0.10",
    minWeightChange: "0.005",
  };
}

export function stateFromConfig(config: AutoTradeConfigOut): AutoTradeFormState {
  return {
    modelId: config.model_id,
    universeId: config.universe_id,
    enabled: config.enabled,
    topN: config.top_n,
    allowShort: config.allow_short,
    leverageCap: config.leverage_cap,
    interval: config.interval,
    minRebalanceIntervalMinutes: config.min_rebalance_interval_minutes,
    marginBuffer: config.margin_buffer,
    minWeightChange: config.min_weight_change,
  };
}

export function validateAutoTradeForm(state: AutoTradeFormState): Record<string, string> {
  const errors: Record<string, string> = {};

  if (state.modelId === null) errors.modelId = "请选择一个已训练完成的模型";
  if (state.universeId === null) errors.universeId = "请选择一个标的池";
  if (!Number.isInteger(state.topN) || state.topN <= 0) errors.topN = "必须为正整数";
  if (!Number.isInteger(state.minRebalanceIntervalMinutes) || state.minRebalanceIntervalMinutes <= 0) {
    errors.minRebalanceIntervalMinutes = "必须为正整数";
  }

  const leverage = Number(state.leverageCap);
  if (!Number.isFinite(leverage) || leverage <= 0) errors.leverageCap = "必须为正数";

  const marginBuffer = Number(state.marginBuffer);
  if (!Number.isFinite(marginBuffer) || marginBuffer < 0 || marginBuffer >= 1) {
    errors.marginBuffer = "必须在 [0, 1) 之间";
  }

  const minWeightChange = Number(state.minWeightChange);
  if (!Number.isFinite(minWeightChange) || minWeightChange < 0 || minWeightChange >= 1) {
    errors.minWeightChange = "必须在 [0, 1) 之间";
  }

  return errors;
}

export function buildAutoTradeConfigIn(state: AutoTradeFormState): AutoTradeConfigIn {
  return {
    model_id: state.modelId as number,
    universe_id: state.universeId as number,
    enabled: state.enabled,
    top_n: state.topN,
    allow_short: state.allowShort,
    leverage_cap: state.leverageCap,
    interval: state.interval,
    min_rebalance_interval_minutes: state.minRebalanceIntervalMinutes,
    margin_buffer: state.marginBuffer,
    min_weight_change: state.minWeightChange,
  };
}
