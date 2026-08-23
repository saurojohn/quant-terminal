import type { ParamFieldSchema } from "./types";

export type ParamValues = Record<string, string | number | boolean>;

export const WEIGHTING_LABELS: Record<string, string> = {
  equal: "等权",
  score_proportional: "打分比例",
  inverse_vol: "逆波动率",
  risk_parity: "风险平价",
};

/** 周期格式:<数字><m/h/d>(如 4h、1d),或 "1w"。与后端
 * `app/domain/periods.py` 的 `period_to_timedelta` 同一条正则,
 * 客户端先挡一道明显错误的输入,减少一次无谓的 422 往返。
 *
 * 用它的不止调仓周期——多周期过滤的 `trend_period` 也是这个类型。 */
const PERIOD_PATTERN = /^\d+[mhd]$/;

export function isValidPeriod(value: string): boolean {
  return value === "1w" || PERIOD_PATTERN.test(value);
}

/** 由某个策略的 `default` 值构造一份初始参数——切换策略时用它重置表单,
 * 而不是把上一个策略残留的字段值原样带过去(字段集合可能完全不同)。 */
export function defaultParamValues(schema: Record<string, ParamFieldSchema>): ParamValues {
  const values: ParamValues = {};
  for (const [name, field] of Object.entries(schema)) {
    values[name] = field.default;
  }
  return values;
}

/** 每个字段是否通过了客户端校验;不通过的字段名 → 原因。 */
export function validateParamValues(
  schema: Record<string, ParamFieldSchema>,
  values: ParamValues,
): Record<string, string> {
  const errors: Record<string, string> = {};
  for (const [name, field] of Object.entries(schema)) {
    const value = values[name];
    if (field.type === "int") {
      const n = Number(value);
      if (!Number.isInteger(n) || n <= 0) errors[name] = "必须为正整数";
    } else if (field.type === "decimal") {
      const n = Number(value);
      if (!Number.isFinite(n) || n <= 0) errors[name] = "必须为正数";
    } else if (field.type === "optional_bps") {
      // 留空 = 不开这个功能,是合法输入(而且是默认)。0 也合法——挂在标记价
      // 上是最激进的挂单位置,不是"没填"。
      const text = String(value ?? "").trim();
      if (text !== "") {
        const n = Number(text);
        if (!Number.isFinite(n) || n < 0 || n > 1000) {
          errors[name] = "必须在 0 到 1000 基点之间,留空表示走市价单";
        }
      }
    } else if (field.type === "period") {
      if (typeof value !== "string" || !isValidPeriod(value)) {
        errors[name] = "格式应为 <数字><m/h/d>,如 4h、1d,或 1w";
      }
    }
  }
  return errors;
}
