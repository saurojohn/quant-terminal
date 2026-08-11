import type { FactorEvalRequest } from "./types";

export interface FactorEvalFormState {
  factorName: string;
  universeId: number | null;
  start: string;
  end: string;
  interval: string;
  sampleIntervalHours: number;
  horizon: number;
  decayHorizonsText: string;
  nQuantiles: number;
  method: "pearson" | "spearman";
}

export function emptyFactorEvalFormState(firstFactorName = ""): FactorEvalFormState {
  return {
    factorName: firstFactorName,
    universeId: null,
    start: "",
    end: "",
    interval: "1h",
    sampleIntervalHours: 24,
    horizon: 1,
    decayHorizonsText: "",
    nQuantiles: 3,
    method: "spearman",
  };
}

export function parseDecayHorizons(text: string): number[] {
  return [
    ...new Set(
      text
        .split(",")
        .map((s) => s.trim())
        .filter((s) => s !== "")
        .map((s) => Number(s)),
    ),
  ];
}

export function validateFactorEvalForm(state: FactorEvalFormState): string | null {
  if (state.factorName === "") return "请选择一个因子";
  if (state.universeId === null) return "请先选择一个标的池";
  if (state.start === "" || state.end === "") return "请填写开始与结束时间";
  if (new Date(state.start) >= new Date(state.end)) return "开始时间必须早于结束时间";
  if (state.sampleIntervalHours <= 0) return "采样间隔必须大于 0";
  if (state.horizon <= 0) return "前瞻期必须大于 0";
  if (state.nQuantiles <= 0) return "分层数必须大于 0";
  const horizons = parseDecayHorizons(state.decayHorizonsText);
  if (horizons.some((h) => !Number.isFinite(h) || h <= 0)) return "衰减曲线的持有期必须是正数,用逗号分隔";
  return null;
}

export function buildFactorEvalRequest(state: FactorEvalFormState): FactorEvalRequest {
  return {
    factor_name: state.factorName,
    universe_id: state.universeId,
    interval: state.interval,
    start: new Date(state.start).toISOString(),
    end: new Date(state.end).toISOString(),
    sample_interval_hours: state.sampleIntervalHours,
    horizon: state.horizon,
    decay_horizons: parseDecayHorizons(state.decayHorizonsText),
    n_quantiles: state.nQuantiles,
    method: state.method,
  };
}
