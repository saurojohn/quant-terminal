import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchMLSweep } from "../api/client";
import {
  ML_SORT_METRICS,
  bestPointModelId,
  isIndistinguishable,
  metricValue,
  sortPoints,
  type MLSortKey,
} from "./mlSweepGrid";
import "./MLSweepResults.css";

/** 一次超参搜索的结果表:一行一个网格点,被扫的超参各占一列。
 *
 * **表格而不是曲线**,理由与回测参数扫描那张表一样:曲线只在恰好扫一个超参
 * 时读得懂,扫两个以上就没法画;而且它天生只能显示一个指标,掩盖"RMSE 最小
 * 那一格 IC 其实垫底"这类最值得看见的情况。
 */
function fmt(value: number | null): string {
  if (value === null) return "—";
  if (value === 0) return "0";
  return Math.abs(value) < 0.001 ? value.toExponential(2) : value.toFixed(4);
}

function paramText(value: unknown): string {
  return typeof value === "number" ? String(value) : JSON.stringify(value);
}

export function MLSweepResults({ sweepId }: { sweepId: number }) {
  const [sortKey, setSortKey] = useState<MLSortKey>("ic_mean");

  const query = useQuery({
    queryKey: ["ml-sweep", sweepId],
    queryFn: () => fetchMLSweep(sweepId),
    // 还有点没跑完就继续轮询——一次搜索要跑几十次训练,用户会一直开着看。
    refetchInterval: (q) => {
      const d = q.state.data;
      if (d === undefined) return 3000;
      return d.completed_points + d.failed_points < d.total_points ? 3000 : false;
    },
    refetchIntervalInBackground: true,
  });

  if (query.isLoading) return <p className="mlsweep-status">正在加载搜索结果…</p>;
  if (query.isError || query.data === undefined) {
    return <p className="mlsweep-status mlsweep-status--error">无法加载搜索 #{sweepId}</p>;
  }

  const sweep = query.data;
  const axes = Object.keys(sweep.grid).sort();
  const ordered = sortPoints(sweep.points, sortKey);
  const bestId = bestPointModelId(sweep.points, sortKey);
  const flat = isIndistinguishable(sweep.points, sortKey);
  const done = sweep.completed_points + sweep.failed_points;

  return (
    <section className="mlsweep" data-testid="ml-sweep-results">
      <div className="mlsweep-header">
        <h3>
          {sweep.name}
          <span className="mlsweep-progress">
            {done}/{sweep.total_points} 已跑完
            {sweep.failed_points > 0 && `,${sweep.failed_points} 个失败`}
          </span>
        </h3>
        <label className="mlsweep-sort">
          按
          <select
            aria-label="排序指标"
            value={sortKey}
            onChange={(event) => setSortKey(event.target.value as MLSortKey)}
          >
            {ML_SORT_METRICS.map((m) => (
              <option key={m.key} value={m.key}>
                {m.label}
              </option>
            ))}
          </select>
          排序
        </label>
      </div>

      {/* **超参搜索最诚实的一句话往往是"这几档之间没有差别"。** 表格会把
          差在小数点后第五位的三个数排出一二三名,看起来像是分出了胜负。 */}
      {flat && (
        <p className="mlsweep-flat" data-testid="mlsweep-flat">
          这几格在该指标上的差异不到 5%——排名分得出先后,但这个差别多半是噪声,
          不值得据此挑一个去用。
        </p>
      )}

      <div className="mlsweep-table-wrap">
        <table className="mlsweep-table">
          <thead>
            <tr>
              {axes.map((axis) => (
                <th key={axis}>{axis}</th>
              ))}
              <th>状态</th>
              {ML_SORT_METRICS.map((m) => (
                <th key={m.key} className={m.key === sortKey ? "mlsweep-active" : undefined}>
                  {m.label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {ordered.map((point) => (
              <tr
                key={point.model_id}
                className={point.model_id === bestId ? "mlsweep-best" : undefined}
              >
                {axes.map((axis) => (
                  <td key={axis} className="mlsweep-param">
                    {paramText(point.hyperparams[axis])}
                  </td>
                ))}
                <td className={point.status === "failed" ? "mlsweep-failed" : undefined}>
                  {point.status === "failed" ? "失败" : point.status === "completed" ? "完成" : "进行中"}
                </td>
                {ML_SORT_METRICS.map((m) => (
                  <td key={m.key} className={m.key === sortKey ? "mlsweep-active" : undefined}>
                    {fmt(metricValue(point, m.key))}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <p className="mlsweep-hint">
        {/* 不写这句的话,人会直接挑排第一的那个拿去用。 */}
        挑之前换两个指标看看这一格还是不是第一。搜完 N 组超参再选验证集上最好的
        那一组,这个"最好"本身就带着乐观偏差——组数越多偏得越远。
      </p>
    </section>
  );
}
