import type { PerformanceReportOut } from "./types";
import type { CurveMetrics } from "./curveMetrics";
import "./PerformanceCards.css";

function pct(value: string | null): string {
  if (value === null) return "—";
  return `${(Number(value) * 100).toFixed(2)}%`;
}

function num(value: string | null, digits = 4): string {
  if (value === null) return "—";
  return Number(value).toFixed(digits);
}

function money(value: string): string {
  return Number(value).toLocaleString("en-US", { maximumFractionDigits: 2 });
}

interface Card {
  label: string;
  value: string;
  warn?: boolean;
  /** 同一指标在「买入持有基准」上的值。`undefined` = 这一项没有可比的基准。 */
  benchmark?: string;
}

function buildCards(
  report: PerformanceReportOut,
  benchmark: CurveMetrics | null,
): Card[] {
  const bpct = (v: number | undefined) =>
    v === undefined ? undefined : `${(v * 100).toFixed(2)}%`;
  const bnum = (v: number | null | undefined) =>
    v === undefined || v === null ? undefined : v.toFixed(4);
  return [
    {
      label: "总收益",
      value: pct(report.total_return),
      benchmark: bpct(benchmark?.totalReturn),
    },
    {
      label: "年化收益",
      value: pct(report.annualized_return),
      benchmark: bpct(benchmark?.annualizedReturn),
    },
    { label: "夏普", value: num(report.sharpe, 4), benchmark: bnum(benchmark?.sharpe) },
    { label: "索提诺", value: num(report.sortino, 4) },
    {
      label: "最大回撤",
      value: pct(report.drawdown.max_drawdown),
      warn: true,
      benchmark: bpct(benchmark?.maxDrawdown),
    },
    { label: "Calmar", value: num(report.calmar, 4) },
    { label: "胜率", value: pct(report.win_rate) },
    { label: "盈亏比", value: num(report.profit_factor, 4) },
    { label: "换手率", value: num(report.turnover, 2) },
    { label: "资金费支出", value: money(report.funding_paid) },
    { label: "资金费收入", value: money(report.funding_received) },
    { label: "手续费合计", value: money(report.total_fees) },
    {
      label: "强平次数",
      value: String(report.liquidation_count),
      warn: report.liquidation_count > 0,
    },
    { label: "强平损失", value: money(report.liquidation_loss) },
    { label: "最大保证金占用率", value: pct(report.max_margin_usage) },
  ];
}

/** 绩效指标卡片。**样本量小时的警示不是装饰**——DESIGN.md 对因子 IC 的
 * 同一条要求也适用于这里:夏普/索提诺这类统计量在小样本下不可靠,读者
 * 得知道这份报告的样本量才能判断该信几分。
 */
export function PerformanceCards({
  report,
  benchmark,
  benchmarkLabel,
}: {
  report: PerformanceReportOut;
  /** 同期「买入持有基准」的指标;取不到(基准 K 线还没加载 / 区间没数据)传 null。 */
  benchmark?: CurveMetrics | null;
  benchmarkLabel?: string;
}) {
  return (
    <div className="performance-cards">
      {report.sample_size < 30 && (
        <p className="performance-cards-warning">
          样本量仅 {report.sample_size} 个采样点——夏普等统计量在小样本下不可靠。
        </p>
      )}
      <div className="performance-cards-grid">
        {buildCards(report, benchmark ?? null).map((card) => (
          <div
            className={card.warn ? "performance-card performance-card--warn" : "performance-card"}
            key={card.label}
          >
            <span className="performance-card-label">{card.label}</span>
            <span className="performance-card-value">{card.value}</span>
            {/* **没有基准的绝对指标决定不了任何事。** 同一份 −18% 的回测,
                在 BTC 同期 −30% 时是个值得继续做的策略,在 +40% 时是个该扔掉的
                策略——而这两种情况在只有绝对数字的卡片上长得完全一样。 */}
            {card.benchmark !== undefined && (
              <span className="performance-card-benchmark" data-testid="card-benchmark">
                {benchmarkLabel ?? "基准"} {card.benchmark}
              </span>
            )}
          </div>
        ))}
      </div>
      {report.degradations.length > 0 && (
        <details className="performance-cards-degradations">
          <summary>数据降级记录({report.degradations.length})</summary>
          <ul>
            {report.degradations.map((note, i) => (
              // eslint-disable-next-line react/no-array-index-key -- 降级记录是纯文本流水账,没有稳定的自然 key
              <li key={i}>{note}</li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}
