import { useQuery } from "@tanstack/react-query";
import { fetchMLModel } from "../api/client";
import { FoldTable } from "./FoldTable";
import { LineChart } from "../factor/LineChart";
import { icSeriesToLineChart } from "../factor/chartData";
import "./ModelResults.css";

/** 与 `factor/ICSummaryCard.tsx` 顶部注释同一个理由:退化样本下这些字段
 * 后端会算成 NaN,序列化成 null——不是数据丢了,是"当前样本不足以谈这个
 * 统计量",要显式展示成 "—"。
 */
function fmt(value: number | null, digits: number): string {
  return value === null ? "—" : value.toFixed(digits);
}

export function ModelResults({ modelId, onBack }: { modelId: number; onBack?: () => void }) {
  const query = useQuery({
    queryKey: ["ml-model", modelId],
    queryFn: () => fetchMLModel(modelId),
  });

  if (query.isLoading) {
    return <p className="model-results-status">正在加载模型详情…</p>;
  }
  if (query.isError || query.data === undefined) {
    return <p className="model-results-status model-results-status--error">无法加载模型详情</p>;
  }

  const model = query.data;
  const importanceEntries = model.result
    ? Object.entries(model.result.feature_importance).sort((a, b) => Math.abs(b[1]) - Math.abs(a[1]))
    : [];
  const maxImportance = importanceEntries.length > 0 ? Math.abs(importanceEntries[0][1]) : 0;

  return (
    <div className="model-results">
      <div className="model-results-header">
        <h2>
          #{model.id} · {model.name}
        </h2>
        {onBack && (
          <button type="button" onClick={onBack}>
            ← 返回
          </button>
        )}
      </div>

      <p className="model-results-meta">
        算法:{model.algorithm} · 特征:{model.feature_factor_names.join(", ")} · 前瞻期:{model.target_horizon}
        {" · "}
        滚动验证:{model.walk_forward_folds} 折(
        {model.walk_forward_scheme === "rolling" ? "定长滑动" : "累积扩张"})
      </p>

      {model.status !== "completed" && (
        <p className="model-results-status">
          状态:{model.status}
          {model.status !== "failed" && <> ({model.progress_pct}%)</>}
        </p>
      )}
      {model.status === "failed" && <pre className="model-results-error">{model.error}</pre>}

      {model.result && (
        <>
          {/* 逐折结果排在汇总指标**前面**:汇总是这几折的平均,先看到
              "各折之间差多少"才知道那个平均值能不能当真。切分功能上线之前
              训练的模型没有逐折数据,那时候就只有汇总可看。 */}
          {model.result.fold_metrics !== null && (
            <FoldTable folds={model.result.fold_metrics} metrics={model.result.val_metrics} />
          )}

          <section>
            <h3>{model.walk_forward_folds > 1 ? "样本外指标(各折平均)" : "验证集指标"}</h3>
            <div className="model-results-metrics">
              <div className="model-results-metric">
                <span>RMSE</span>
                <strong>{fmt(model.result.val_metrics.rmse, 6)}</strong>
              </div>
              <div className="model-results-metric">
                <span>MAE</span>
                <strong>{fmt(model.result.val_metrics.mae, 6)}</strong>
              </div>
              <div className="model-results-metric">
                <span>R²</span>
                <strong>{fmt(model.result.val_metrics.r2, 4)}</strong>
              </div>
              <div className="model-results-metric">
                <span>训练 / 验证行数</span>
                <strong>
                  {model.result.val_metrics.train_row_count} / {model.result.val_metrics.val_row_count}
                </strong>
              </div>
            </div>
          </section>

          <section>
            <h3>验证集 IC 摘要(预测值 vs. 实际前瞻收益)</h3>
            {/* 不复用 `factor/ICSummaryCard.tsx`——那个组件的"建议分层数"
                行来自分层回测(`quantile_backtest`),这里的 IC 是模型
                验证集预测值算出来的,没有那个概念,硬塞一个不相关的 0
                进去只会误导,不如照同一份字段直接列出来。 */}
            <div className="model-results-ic-summary" data-testid="ic-summary">
              <div className="model-results-metric">
                <span>IC 均值</span>
                <strong>{fmt(model.result.val_metrics.ic_summary.mean, 4)}</strong>
              </div>
              <div className="model-results-metric">
                <span>IR</span>
                <strong>{fmt(model.result.val_metrics.ic_summary.ir, 4)}</strong>
              </div>
              <div className="model-results-metric">
                <span>t 统计量 / p 值</span>
                <strong>
                  {fmt(model.result.val_metrics.ic_summary.t_stat, 3)} /{" "}
                  {fmt(model.result.val_metrics.ic_summary.p_value, 4)}
                </strong>
              </div>
              <div className="model-results-metric">
                <span>采样期数 / 平均横截面样本量</span>
                <strong>
                  {model.result.val_metrics.ic_summary.sample_periods} /{" "}
                  {fmt(model.result.val_metrics.ic_summary.avg_cross_section_size, 1)}
                </strong>
              </div>
            </div>
          </section>

          {Object.keys(model.result.ic_series).length > 0 && (
            <section>
              <h3>IC 时序图</h3>
              <LineChart series={icSeriesToLineChart(model.result.ic_series)} />
            </section>
          )}

          <section>
            <h3>特征重要性</h3>
            {importanceEntries.length === 0 ? (
              <p className="model-results-status">无特征重要性数据</p>
            ) : (
              <ul className="model-results-importance" data-testid="feature-importance">
                {importanceEntries.map(([name, value]) => (
                  <li key={name}>
                    <span className="model-results-importance-name">{name}</span>
                    <span className="model-results-importance-bar-track">
                      <span
                        className={value < 0 ? "model-results-importance-bar model-results-importance-bar--negative" : "model-results-importance-bar"}
                        style={{ width: maxImportance > 0 ? `${(Math.abs(value) / maxImportance) * 100}%` : "0%" }}
                      />
                    </span>
                    <span className="model-results-importance-value">{value.toFixed(4)}</span>
                  </li>
                ))}
              </ul>
            )}
          </section>
        </>
      )}
    </div>
  );
}
