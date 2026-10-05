import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchMLModels, fetchMLSweeps } from "../api/client";
import { ModelForm } from "./ModelForm";
import { ModelResults } from "./ModelResults";
import { MLSweepResults } from "./MLSweepResults";
import "./ModelsPanel.css";

/** "模型"标签页的顶层容器:新建训练表单(默认视图)↔ 结果视图,加一份
 * 历史模型列表——与 `backtest/BacktestPanel.tsx` 同一个结构。
 */
export function ModelsPanel() {
  const [activeModelId, setActiveModelId] = useState<number | null>(null);
  const [activeSweepId, setActiveSweepId] = useState<number | null>(null);
  const modelsQuery = useQuery({ queryKey: ["ml-models"], queryFn: fetchMLModels });
  const sweepsQuery = useQuery({ queryKey: ["ml-sweeps"], queryFn: fetchMLSweeps });

  if (activeModelId !== null) {
    return <ModelResults modelId={activeModelId} onBack={() => setActiveModelId(null)} />;
  }
  if (activeSweepId !== null) {
    return (
      <div className="models-panel">
        <button type="button" className="models-panel-back" onClick={() => setActiveSweepId(null)}>
          ← 返回
        </button>
        <MLSweepResults sweepId={activeSweepId} />
      </div>
    );
  }

  const models = modelsQuery.data ?? [];
  const sweeps = sweepsQuery.data ?? [];

  return (
    <div className="models-panel">
      <ModelForm onCompleted={setActiveModelId} onSweepCreated={setActiveSweepId} />

      {sweeps.length > 0 && (
        <section className="models-panel-history">
          {/* 搜索的网格点不出现在"历史模型"里(后端 `list_runs` 排除了
              `sweep_id` 非空的行)——一次 3×3 的搜索会产出 9 行,几次之后
              那个列表就全是它们了。 */}
          <h3>超参搜索</h3>
          <ul>
            {sweeps.map((sweep) => (
              <li key={sweep.id}>
                <button type="button" onClick={() => setActiveSweepId(sweep.id)}>
                  #{sweep.id} · {sweep.name} · {sweep.completed_points + sweep.failed_points}/
                  {sweep.total_points} 已跑完
                  {sweep.failed_points > 0 && ` · ${sweep.failed_points} 失败`}
                  {" · "}
                  {new Date(sweep.created_at).toLocaleString()}
                </button>
              </li>
            ))}
          </ul>
        </section>
      )}

      {models.length > 0 && (
        <section className="models-panel-history">
          <h3>历史模型</h3>
          <ul>
            {models.map((model) => (
              <li key={model.id}>
                <button type="button" onClick={() => setActiveModelId(model.id)}>
                  #{model.id} · {model.name} · {model.status}
                  {model.status !== "completed" && model.status !== "failed" && ` (${model.progress_pct}%)`}
                  {" · "}
                  {new Date(model.created_at).toLocaleString()}
                </button>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
