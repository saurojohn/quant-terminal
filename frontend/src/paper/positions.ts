export type PositionSide = "long" | "short";

/** 持仓方向由带符号数量的正负表达(与后端 `Position.sign` 同一约定,见
 * `app/engine/position.py`)——单向模式下不需要单独的 side 字段。
 */
export function positionSide(qty: string): PositionSide {
  return Number(qty) >= 0 ? "long" : "short";
}

export type PnlLevel = "positive" | "negative" | "neutral";

export function pnlLevel(value: string | null): PnlLevel {
  if (value === null) return "neutral";
  const n = Number(value);
  if (n > 0) return "positive";
  if (n < 0) return "negative";
  return "neutral";
}
