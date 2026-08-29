import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchSweep } from "../api/client";
import {
  SWEEP_SORT_METRICS,
  bestPointRunId,
  metricValue,
  sortPoints,
  type SweepSortKey,
  neighbourhoods,
  sortByWorstNeighbour,
  type Neighbourhood,
} from "./sweepGrid";
import type { SweepPointOut } from "./types";
import "./SweepResults.css";

/** 一次参数扫描的结果表:一行一个网格点,被扫的参数各占一列。
 *
 * **表格而不是热力图**是有意的:热力图只在恰好扫两个参数时读得懂,扫一个
 * 或三个以上就退化成一堆没法排布的方块;而且它天生只能显示一个指标,
 * 掩盖"收益最高那格夏普其实垫底"这类最值得看见的情况。
 */
export function SweepResults({ sweepId, onBack }: { sweepId: number; onBack: () => void }) {
  const [byNeighbourhood, setByNeighbourhood] = useState(false);
  const [sortKey, setSortKey] = useState<SweepSortKey>("total_return");

  const query = useQuery({
    queryKey: ["sweep", sweepId],
    queryFn: () => fetchSweep(sweepId),
    // 还有点没跑完就继续轮询——一次扫描要跑几十个回测,用户会一直开着这一页看。
    refetchInterval: (q) => {
      const d = q.state.data;
      if (d === undefined) return 2000;
      return d.completed_points + d.failed_points < d.total_points ? 2000 : false;
    },
    refetchIntervalInBackground: true,
  });

  if (query.isLoading) return <p className="sweep-results-status">正在加载扫描结果…</p>;
  if (query.isError || query.data === undefined) {
    return <p className="sweep-results-status sweep-results-status--error">无法加载扫描 #{sweepId}</p>;
  }

  const sweep = query.data;
  const paramNames = Object.keys(sweep.grid).sort();
  const stats = neighbourhoods(sweep.points, sweep.grid, sortKey);
  const sorted = byNeighbourhood
    ? sortByWorstNeighbour(sweep.points, sweep.grid, sortKey)
    : sortPoints(sweep.points, sortKey);
  const bestId = bestPointRunId(sweep.points, sortKey);
  const done = sweep.completed_points + sweep.failed_points;

  return (
    <div className="sweep-results">
      <button type="button" className="sweep-results-back" onClick={onBack}>
        ← 返回
      </button>
      <h2>{sweep.name}</h2>
      <p className="sweep-results-meta">
        {sweep.strategy_key} · {sweep.total_points} 个网格点 · 已完成 {sweep.completed_points}
        {sweep.failed_points > 0 && <> · 失败 {sweep.failed_points}</>}
        {done < sweep.total_points && <> · 进行中 {sweep.total_points - done}</>}
      </p>

      <div className="sweep-results-sort">
        <label htmlFor="sweep-sort">排序指标</label>
        <select
          id="sweep-sort"
          value={sortKey}
          onChange={(e) => setSortKey(e.target.value as SweepSortKey)}
        >
          {SWEEP_SORT_METRICS.map((m) => (
            <option key={m.key} value={m.key}>
              {m.label}
            </option>
          ))}
        </select>
        <label className="sweep-results-toggle">
          <input
            type="checkbox"
            checked={byNeighbourhood}
            onChange={(e) => setByNeighbourhood(e.target.checked)}
          />
          按邻域最差排序
        </label>
        <span className="sweep-results-hint">
          换个指标看看第一名还是不是同一格——只盯着收益最高那格调参,调出来的
          多半是过拟合。
          {" "}
          <strong>「邻域最差」是挪一格之后还剩多少</strong>:自身 1.8 而两个邻居
          都只有 0.2,那 1.8 是噪声里的一根刺;三者都在 1.5 上下,这个参数才能用。
          邻居数少的格(网格边缘)证据也少,所以那一列把数量一起标出来。
        </span>
      </div>

      <div className="sweep-results-table-wrap">
        <table className="sweep-results-table">
          <thead>
            <tr>
              {paramNames.map((name) => (
                <th key={name}>{name}</th>
              ))}
              <th>状态</th>
              {SWEEP_SORT_METRICS.map((m) => (
                <th key={m.key}>{m.label}</th>
              ))}
              <th>邻域最差</th>
            </tr>
          </thead>
          <tbody>
            {sorted.map((point) => (
              <Row
                key={point.run_id}
                point={point}
                paramNames={paramNames}
                isBest={point.run_id === bestId}
                neighbourhood={stats.get(point.run_id)}
                sortKey={sortKey}
              />
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function Row({
  point,
  paramNames,
  isBest,
  neighbourhood,
  sortKey,
}: {
  point: SweepPointOut;
  paramNames: string[];
  isBest: boolean;
  neighbourhood: Neighbourhood | undefined;
  sortKey: SweepSortKey;
}) {
  return (
    <tr className={isBest ? "sweep-results-best" : undefined}>
      {paramNames.map((name) => (
        <td key={name} className="sweep-results-param">
          {String(point.params[name] ?? "—")}
        </td>
      ))}
      <td title={point.error ?? undefined}>
        {point.status === "completed"
          ? "完成"
          : point.status === "failed"
            ? "失败"
            : `${point.progress_pct}%`}
      </td>
      {SWEEP_SORT_METRICS.map((m) => (
        <td key={m.key}>{formatMetric(point, m.key)}</td>
      ))}
      {/* 邻居数一起显示:网格边缘的格只有一个邻居,它排在前面时证据比
          内部格少一半。判据本身不替用户加权(那是凭空发明一个权重),
          但这件事必须让人看得见。 */}
      <td className="sweep-results-neighbourhood" data-testid="neighbourhood-cell">
        {neighbourhood === undefined || neighbourhood.worstNeighbour === null ? (
          "—"
        ) : (
          <>
            {formatValue(neighbourhood.worstNeighbour, sortKey)}
            <span className="sweep-results-neighbour-count">
              {" "}
              ({neighbourhood.neighbourCount} 邻)
            </span>
          </>
        )}
      </td>
    </tr>
  );
}

function formatMetric(point: SweepPointOut, key: SweepSortKey): string {
  const value = metricValue(point, key);
  if (value === null) return "—";
  return formatValue(value, key);
}

function formatValue(value: number, key: SweepSortKey): string {
  // 收益/回撤是比率,读作百分比;夏普那几个是无量纲比值,保留四位。
  if (key === "total_return" || key === "max_drawdown") return `${(value * 100).toFixed(2)}%`;
  return value.toFixed(4);
}
