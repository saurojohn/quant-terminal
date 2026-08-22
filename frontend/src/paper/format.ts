// 模拟盘数值展示的公共格式化——与 backtest/PerformanceCards.tsx 同一套
// 风格(pct/num/money),独立成模块是因为下单面板、账户总览、持仓表
// (Task 25a/25b/25c)都要用同一套,不该各自写一份容易走样的格式化。

export function pct(value: string | null): string {
  if (value === null) return "—";
  return `${(Number(value) * 100).toFixed(2)}%`;
}

export function num(value: string | null, digits = 4): string {
  if (value === null) return "—";
  return Number(value).toFixed(digits);
}

export function money(value: string | null, digits = 2): string {
  if (value === null) return "—";
  return Number(value).toLocaleString("en-US", { maximumFractionDigits: digits, minimumFractionDigits: digits });
}

/** 保证金率的危险阈值(Task 25 验收:"保证金率危险时高亮预警")。
 *
 * 交易所强平线是 100%(`margin_ratio >= 1`);80% 起标黄色是提前预警,
 * 不是照抄哪一家交易所的具体数字,只是给用户留出反应时间的经验值。
 */
export const MARGIN_RATIO_DANGER = 0.8;
export const MARGIN_RATIO_CRITICAL = 1;

export type MarginRatioLevel = "safe" | "danger" | "critical" | "unknown";

/** 保证金率的危险等级。
 *
 * **`null` 是 `"unknown"` 而不是 `"safe"`。** 曾经返回 "safe" ——那意味着
 * 一个拿不到保证金率的账户,它的卡片会**永远显示安全色**;不是少了一条
 * 信息,而是在积极地告诉用户"一切正常",比没有这张卡片更糟。实盘账户在
 * 补上这个字段之前正是这种状态。
 */
export function marginRatioLevel(value: string | null): MarginRatioLevel {
  if (value === null) return "unknown";
  const ratio = Number(value);
  if (!Number.isFinite(ratio)) return "unknown";
  if (ratio >= MARGIN_RATIO_CRITICAL) return "critical";
  if (ratio >= MARGIN_RATIO_DANGER) return "danger";
  return "safe";
}
