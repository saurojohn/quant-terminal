import type { ICSummaryOut } from "./types";
import "./ICSummaryCard.css";

/** 样本点太少或方差为 0 时,后端把 `summarize_ic` 算出的 NaN 序列化成
 * null(见 app/schemas/factor.py 的 ICSummaryOut docstring)——这不是缺
 * 数据的异常,是"当前样本不足以谈这个统计量"的正常表达,要显式展示成
 * "—",不能对 null 调用 `.toFixed()` 直接崩掉。
 */
function fmt(value: number | null, digits: number): string {
  return value === null ? "—" : value.toFixed(digits);
}

export function ICSummaryCard({ summary, isNReasonable, recommendedNQuantiles }: {
  summary: ICSummaryOut;
  isNReasonable: boolean;
  recommendedNQuantiles: number;
}) {
  const significant = summary.p_value !== null && summary.p_value < 0.05;
  return (
    <div className="ic-summary-card" data-testid="ic-summary-card">
      <div className="ic-summary-row">
        <span>IC 均值</span>
        <strong>{fmt(summary.mean, 4)}</strong>
      </div>
      <div className="ic-summary-row">
        <span>IR</span>
        <strong>{fmt(summary.ir, 4)}</strong>
      </div>
      <div className="ic-summary-row">
        <span>t 统计量 / p 值</span>
        <strong className={significant ? "ic-summary-significant" : "ic-summary-insignificant"}>
          {fmt(summary.t_stat, 3)} / {fmt(summary.p_value, 4)}
        </strong>
      </div>
      <div className="ic-summary-row">
        <span>95% 置信区间</span>
        <strong>
          [{fmt(summary.ci_low, 4)}, {fmt(summary.ci_high, 4)}]
        </strong>
      </div>
      <div className="ic-summary-row">
        <span>采样期数 / 平均横截面样本量</span>
        <strong>
          {summary.sample_periods} / {fmt(summary.avg_cross_section_size, 1)}
        </strong>
      </div>
      <div className="ic-summary-row">
        <span>建议分层数</span>
        <strong>
          {recommendedNQuantiles}
          {!isNReasonable && <span className="ic-summary-warning"> (当前分层数可能不合理)</span>}
        </strong>
      </div>
    </div>
  );
}
