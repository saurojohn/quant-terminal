import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchBacktests, fetchSweeps } from "../api/client";
import { BacktestCompare } from "./BacktestCompare";
import { BacktestForm } from "./BacktestForm";
import { BacktestResults } from "./BacktestResults";
import { SweepResults } from "./SweepResults";
import "./BacktestPanel.css";

/** "回测"标签页的顶层容器:新建表单(默认视图)↔ 结果视图,加两份历史
 * 列表(单次回测 / 参数扫描)——提交完成后自动跳到结果,也能随时点回来看
 * 之前跑过的任意一次。
 */
export function BacktestPanel() {
  const [activeRunId, setActiveRunId] = useState<number | null>(null);
  const [activeSweepId, setActiveSweepId] = useState<number | null>(null);
  const [comparing, setComparing] = useState<number[] | null>(null);
  // 勾选集合与"正在对比的集合"是两个状态:勾完之后点"对比"才进入对比视图,
  // 从对比视图返回时勾选还在,方便加减一个 run 再看一次。
  const [selected, setSelected] = useState<number[]>([]);
  const runsQuery = useQuery({ queryKey: ["backtests"], queryFn: fetchBacktests });
  const sweepsQuery = useQuery({ queryKey: ["sweeps"], queryFn: fetchSweeps });

  if (comparing !== null) {
    return <BacktestCompare runIds={comparing} onBack={() => setComparing(null)} />;
  }
  if (activeSweepId !== null) {
    return <SweepResults sweepId={activeSweepId} onBack={() => setActiveSweepId(null)} />;
  }
  if (activeRunId !== null) {
    return <BacktestResults runId={activeRunId} onBack={() => setActiveRunId(null)} />;
  }

  const runs = runsQuery.data ?? [];
  const sweeps = sweepsQuery.data ?? [];
  const toggle = (id: number) =>
    setSelected((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));

  return (
    <div className="backtest-panel">
      <BacktestForm onCompleted={setActiveRunId} onSweepCreated={setActiveSweepId} />

      {sweeps.length > 0 && (
        <section className="backtest-panel-history">
          <div className="backtest-panel-history-header">
            <h3>参数扫描</h3>
          </div>
          <ul>
            {sweeps.map((sweep) => (
              <li key={sweep.id}>
                <button type="button" onClick={() => setActiveSweepId(sweep.id)}>
                  #{sweep.id} · {sweep.name} · {sweep.completed_points}/{sweep.total_points}
                  {sweep.failed_points > 0 && ` · 失败 ${sweep.failed_points}`}
                  {" · "}
                  {new Date(sweep.created_at).toLocaleString()}
                </button>
              </li>
            ))}
          </ul>
        </section>
      )}

      {runs.length > 0 && (
        <section className="backtest-panel-history">
          <div className="backtest-panel-history-header">
            <h3>历史回测</h3>
            <button
              type="button"
              className="backtest-panel-compare"
              // 一个 run 没什么可"对比"的——两个起步。
              disabled={selected.length < 2}
              onClick={() => setComparing(selected)}
            >
              对比选中({selected.length})
            </button>
          </div>
          <ul>
            {runs.map((run) => (
              <li key={run.id}>
                <input
                  type="checkbox"
                  aria-label={`选择回测 #${run.id} 用于对比`}
                  // 只有跑完的才有结果可比;运行中/失败的勾了也没有曲线和指标。
                  disabled={run.status !== "completed"}
                  checked={selected.includes(run.id)}
                  onChange={() => toggle(run.id)}
                />
                <button type="button" onClick={() => setActiveRunId(run.id)}>
                  #{run.id} · {run.status}
                  {run.status !== "completed" && run.status !== "failed" && ` (${run.progress_pct}%)`}
                  {" · "}
                  {new Date(run.created_at).toLocaleString()}
                </button>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
