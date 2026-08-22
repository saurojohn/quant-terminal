import { useQuery } from "@tanstack/react-query";
import { fetchThresholdPreview } from "../api/client";
import type { ThresholdOutcomeOut } from "./types";
import "./ThresholdPreview.css";

/** 最低分门槛该定在多少——拿这个账户自己的历史打分回答。
 *
 * **表单只能写一句"打分实测在 1e-3 量级",而那是某一个账户上的数字。** 换个
 * 模型、换个目标变量就完全不是那个尺度。让人凭一句话去猜一个直接决定要不要
 * 下单的阈值,等于把这个功能的成败押在猜得准不准上。
 *
 * 这张表是事实陈述,不是建议:它不说该选哪个,只说每个选择当初意味着什么。
 * 选哪个取决于"我宁愿错过机会还是宁愿白交手续费"——那是人的偏好,不是数据
 * 能决定的事。
 */
function pct(value: number): string {
  return `${(value * 100).toFixed(0)}%`;
}

/** 打分普遍在 1e-3 量级,固定小数位会显示成一串 0.000。 */
function score(value: number): string {
  if (value === 0) return "0";
  return Math.abs(value) < 0.001 ? value.toExponential(2) : value.toFixed(4);
}

function Row({ outcome }: { outcome: ThresholdOutcomeOut }) {
  const flatAll = outcome.flat_rounds === outcome.rounds;
  const noEffect = outcome.flat_rounds === 0 && outcome.avg_gross >= 1;
  return (
    <tr>
      <td className="threshold-value">
        {score(outcome.threshold)}
        {/* 0 的含义不随打分尺度变化——它是"模型认为会涨还是会跌"的分界,
            标出来省得人去对着一串科学计数法猜它是哪一档。 */}
        {outcome.threshold === 0 && <span className="threshold-note">只做预测会涨的</span>}
      </td>
      <td>
        {outcome.flat_rounds}/{outcome.rounds}
      </td>
      <td className={flatAll ? "threshold-flat" : undefined}>{pct(outcome.avg_gross)}</td>
      <td className="threshold-verdict">
        {flatAll ? "全程空仓" : noEffect ? "与不设门槛无异" : ""}
      </td>
    </tr>
  );
}

export function ThresholdPreview({ accountId }: { accountId: number }) {
  const query = useQuery({
    queryKey: ["threshold-preview", accountId],
    queryFn: () => fetchThresholdPreview(accountId),
    // 配置不存在时后端返回 404——那不是错误,是"还没配自动调仓"。
    retry: false,
  });

  if (query.isLoading || query.isError || query.data === undefined) return null;

  const { outcomes, scored_runs: scoredRuns } = query.data;

  if (outcomes.length === 0) {
    return (
      <p className="threshold-status">
        {/* "还没跑够"和"跑了但算不出"是两回事,别混成一句"暂无数据"。 */}
        {scoredRuns === 0
          ? "还没有带打分的调仓记录——跑几轮之后这里会告诉你各个门槛当初会拦掉什么。"
          : `只有 ${scoredRuns} 轮带打分的记录,还不足以回放门槛的效果。`}
      </p>
    );
  }

  return (
    <div className="threshold-preview" data-testid="threshold-preview">
      <p className="threshold-intro">
        拿这个账户最近 <strong>{scoredRuns}</strong> 轮的历史打分回放:
      </p>
      <table className="threshold-table">
        <thead>
          <tr>
            <th>门槛</th>
            <th>空仓轮数</th>
            <th>平均敞口</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {outcomes.map((outcome) => (
            <Row key={outcome.threshold} outcome={outcome} />
          ))}
        </tbody>
      </table>
      {/* 「空仓轮数」只数极端情况,而门槛更常见的作用是让某几个名额空着——
          那不体现在空仓轮数里,却实实在在改变了承担多少风险。 */}
      <p className="threshold-hint">
        「平均敞口」比「空仓轮数」更该看:门槛更常见的作用是让某几个名额空着,
        那不会让某一轮变成空仓,但确实降低了这个策略承担的风险。
      </p>
    </div>
  );
}
