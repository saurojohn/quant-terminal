import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchBacktests } from "../api/client";
import { BacktestForm } from "./BacktestForm";
import { BacktestResults } from "./BacktestResults";
import "./BacktestPanel.css";

/** "回测"标签页的顶层容器:新建表单(默认视图)↔ 结果视图,加一份历史
 * 回测列表——提交完成后自动跳到结果,也能随时点回来看之前跑过的任意一次。
 */
export function BacktestPanel() {
  const [activeRunId, setActiveRunId] = useState<number | null>(null);
  const runsQuery = useQuery({ queryKey: ["backtests"], queryFn: fetchBacktests });

  if (activeRunId !== null) {
    return <BacktestResults runId={activeRunId} onBack={() => setActiveRunId(null)} />;
  }

  const runs = runsQuery.data ?? [];

  return (
    <div className="backtest-panel">
      <BacktestForm onCompleted={setActiveRunId} />

      {runs.length > 0 && (
        <section className="backtest-panel-history">
          <h3>历史回测</h3>
          <ul>
            {runs.map((run) => (
              <li key={run.id}>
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
