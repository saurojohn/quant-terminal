import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchMLModels } from "../api/client";
import { ModelForm } from "./ModelForm";
import { ModelResults } from "./ModelResults";
import "./ModelsPanel.css";

/** "模型"标签页的顶层容器:新建训练表单(默认视图)↔ 结果视图,加一份
 * 历史模型列表——与 `backtest/BacktestPanel.tsx` 同一个结构。
 */
export function ModelsPanel() {
  const [activeModelId, setActiveModelId] = useState<number | null>(null);
  const modelsQuery = useQuery({ queryKey: ["ml-models"], queryFn: fetchMLModels });

  if (activeModelId !== null) {
    return <ModelResults modelId={activeModelId} onBack={() => setActiveModelId(null)} />;
  }

  const models = modelsQuery.data ?? [];

  return (
    <div className="models-panel">
      <ModelForm onCompleted={setActiveModelId} />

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
