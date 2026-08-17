import { useQueries } from "@tanstack/react-query";
import { fetchBacktest } from "../api/client";
import { CompareChart } from "./CompareChart";
import { bestRunId, buildMetricRows, toNormalizedSeries } from "./compareData";
import type { BacktestDetailOut } from "./types";
import "./BacktestCompare.css";

/** 多个回测的并排对比:归一化权益曲线叠图 + 指标对照表。
 *
 * **策略研究的核心动作是"改个参数再跑一次,看哪个更好"**,而在此之前
 * 这个界面只能一次看一个 run,比较全靠人脑记住上一次的数字。
 *
 * 用 `useQueries` 并行拉每个 run 的详情,而不是让调用方先拉好再传进来:
 * 选中的 run 集合是用户随时在改的,把请求放在这里,增删一个 run 只会
 * 触发那一个请求,已经拉过的仍然命中 react-query 的缓存。
 */
export function BacktestCompare({
  runIds,
  onBack,
}: {
  runIds: number[];
  onBack: () => void;
}) {
  const queries = useQueries({
    queries: runIds.map((id) => ({
      queryKey: ["backtest", id],
      queryFn: () => fetchBacktest(id),
    })),
  });

  const loaded = queries
    .map((q) => q.data)
    .filter((d): d is BacktestDetailOut => d !== undefined);

  if (loaded.length < runIds.length) {
    return (
      <div className="backtest-compare">
        <button type="button" className="backtest-compare-back" onClick={onBack}>
          ← 返回
        </button>
        <p className="backtest-compare-empty">正在加载对比数据…</p>
      </div>
    );
  }

  const series = loaded
    .filter((run) => run.result !== null)
    .map((run) => toNormalizedSeries(run.id, run.result!.equity_curve.points));
  const rows = buildMetricRows(loaded);

  return (
    <div className="backtest-compare">
      <div className="backtest-compare-header">
        <button type="button" className="backtest-compare-back" onClick={onBack}>
          ← 返回
        </button>
        <h3>对比 {loaded.length} 次回测</h3>
      </div>

      <CompareChart series={series} />

      <table className="backtest-compare-table">
        <thead>
          <tr>
            <th>指标</th>
            {loaded.map((run) => (
              <th key={run.id}>#{run.id}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const best = bestRunId(row);
            return (
              <tr key={row.label}>
                <th scope="row">{row.label}</th>
                {loaded.map((run) => (
                  <td
                    key={run.id}
                    className={best === run.id ? "backtest-compare-best" : undefined}
                  >
                    {row.values[run.id] ?? "—"}
                  </td>
                ))}
              </tr>
            );
          })}
        </tbody>
      </table>
      <p className="backtest-compare-hint">
        绿色 = 该指标下表现最好的一次。并列或只有一个有效值时不高亮——
        那种情况下"最好"没有意义。
      </p>
    </div>
  );
}
