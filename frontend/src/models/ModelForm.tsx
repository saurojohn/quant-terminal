import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createMLModel, fetchFactors, fetchMLModel, fetchUniverses } from "../api/client";
import {
  MAX_WALK_FORWARD_FOLDS,
  buildModelCreateRequest,
  emptyModelFormState,
  validateModelForm,
  type MLModelFormState,
} from "./modelFormState";
import type { MLAlgorithm, WalkForwardScheme } from "./types";
import "./ModelForm.css";

const INTERVALS = ["1m", "5m", "15m", "30m", "1h", "4h", "8h", "1d"] as const;
const ALGORITHMS: { value: MLAlgorithm; label: string }[] = [
  { value: "ridge", label: "Ridge(线性回归,快,系数可解释)" },
  { value: "hist_gradient_boosting", label: "HistGradientBoosting(非线性,原生容忍缺特征)" },
];

/** 提交后仍处于这两种状态时继续轮询——与后端 `MLModelStatus` 的四态
 * 对应,同 `BacktestForm.tsx::isInFlight` 一个理由。
 */
function isInFlight(status: string): boolean {
  return status === "pending" || status === "running";
}

/** 训练特征只能选内核里手写的静态因子,不能选另一个 ML 模型的预测值——
 * 后端 `assemble_training_matrix` 目前只认 `app.factors.registry.get_factor`
 * (静态注册表),选了 `ml_model_*` 会在提交后直接训练失败("未知因子"),
 * 干脆在选择器里就不列出来,不让用户凭直觉选出一个必然失败的组合。
 */
function isStaticFactor(name: string): boolean {
  return !/^ml_model_\d+$/.test(name);
}

export function ModelForm({ onCompleted }: { onCompleted?: (modelId: number) => void }) {
  const queryClient = useQueryClient();
  const [form, setForm] = useState<MLModelFormState>(emptyModelFormState());
  const [submittedId, setSubmittedId] = useState<number | null>(null);

  const factorsQuery = useQuery({ queryKey: ["factors"], queryFn: fetchFactors });
  const universesQuery = useQuery({ queryKey: ["universes"], queryFn: fetchUniverses });

  const factors = useMemo(() => (factorsQuery.data ?? []).filter((f) => isStaticFactor(f.name)), [factorsQuery.data]);
  const universes = universesQuery.data ?? [];

  function toggleFactor(name: string): void {
    setForm((f) => ({
      ...f,
      featureFactorNames: f.featureFactorNames.includes(name)
        ? f.featureFactorNames.filter((n) => n !== name)
        : [...f.featureFactorNames, name],
    }));
  }

  const formErrors = validateModelForm(form);
  const isValid = Object.keys(formErrors).length === 0;

  const submitMutation = useMutation({
    mutationFn: () => createMLModel(buildModelCreateRequest(form)),
    onSuccess: (summary) => {
      setSubmittedId(summary.id);
      void queryClient.invalidateQueries({ queryKey: ["ml-models"] });
    },
  });

  const submittedQuery = useQuery({
    queryKey: ["ml-model", submittedId],
    queryFn: () => fetchMLModel(submittedId as number),
    enabled: submittedId !== null,
    refetchInterval: (query) => (query.state.data && !isInFlight(query.state.data.status) ? false : 1000),
    // 同 `BacktestForm.tsx` 的既有发现:后台标签页也要继续轮询,训练是
    // 分钟级的异步任务,用户切走标签页等待是正常操作。
    refetchIntervalInBackground: true,
  });

  useEffect(() => {
    if (submittedQuery.data?.status === "completed" && submittedId !== null) {
      onCompleted?.(submittedId);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 只在状态变为 completed 时触发一次回调
  }, [submittedQuery.data?.status]);

  if (factorsQuery.isLoading || universesQuery.isLoading) {
    return <p className="model-form-status">正在加载因子与标的池列表…</p>;
  }
  if (factorsQuery.isError || universesQuery.isError) {
    return <p className="model-form-status model-form-status--error">无法加载因子或标的池列表</p>;
  }

  return (
    <form
      className="model-form"
      onSubmit={(e) => {
        e.preventDefault();
        if (isValid) submitMutation.mutate();
      }}
    >
      <h2>训练新模型</h2>

      <div className="model-form-row">
        {/* 不叫"名称"——七个模块常驻挂载(Task 31),`universe/UniverseForm.tsx`
            的标的池名称字段已经占用了那个 label 文本,两个表单同时挂载时
            `getByLabelText("名称")` 会指向两个元素,在真实浏览器里对屏幕
            阅读器同样是歧义的,不只是测试选择器的问题。 */}
        <label htmlFor="mf-name">模型名称</label>
        <input
          id="mf-name"
          type="text"
          value={form.name}
          onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
        />
        {formErrors.name && <span className="model-form-error">{formErrors.name}</span>}
      </div>

      <div className="model-form-row">
        <label htmlFor="mf-algorithm">算法</label>
        <select
          id="mf-algorithm"
          value={form.algorithm}
          onChange={(e) => setForm((f) => ({ ...f, algorithm: e.target.value as MLAlgorithm }))}
        >
          {ALGORITHMS.map((a) => (
            <option key={a.value} value={a.value}>
              {a.label}
            </option>
          ))}
        </select>
      </div>

      <fieldset className="model-form-factors">
        <legend>
          特征因子
          {formErrors.featureFactorNames && <span className="model-form-error"> — {formErrors.featureFactorNames}</span>}
        </legend>
        {factors.map((factor) => (
          <label key={factor.name} className="model-form-factor-item" title={factor.description}>
            <input
              type="checkbox"
              checked={form.featureFactorNames.includes(factor.name)}
              onChange={() => toggleFactor(factor.name)}
            />
            {factor.name}
          </label>
        ))}
        {factors.length === 0 && <p>暂无可用因子</p>}
      </fieldset>

      <div className="model-form-row">
        <label htmlFor="mf-universe">标的池</label>
        <select
          id="mf-universe"
          value={form.universeId ?? ""}
          onChange={(e) => setForm((f) => ({ ...f, universeId: e.target.value === "" ? null : Number(e.target.value) }))}
        >
          <option value="">选择标的池…</option>
          {universes.map((u) => (
            <option key={u.id} value={u.id}>
              {u.name}
            </option>
          ))}
        </select>
        {formErrors.universeId && <span className="model-form-error">{formErrors.universeId}</span>}
      </div>

      <div className="model-form-row">
        <label htmlFor="mf-interval">K 线周期</label>
        <select
          id="mf-interval"
          value={form.interval}
          onChange={(e) => setForm((f) => ({ ...f, interval: e.target.value }))}
        >
          {INTERVALS.map((iv) => (
            <option key={iv} value={iv}>
              {iv}
            </option>
          ))}
        </select>
      </div>

      <div className="model-form-row">
        <label htmlFor="mf-horizon">预测前瞻期(bar 数)</label>
        <input
          id="mf-horizon"
          type="number"
          min="1"
          value={form.targetHorizon}
          onChange={(e) => setForm((f) => ({ ...f, targetHorizon: Number(e.target.value) }))}
        />
        {formErrors.targetHorizon && <span className="model-form-error">{formErrors.targetHorizon}</span>}
      </div>

      <div className="model-form-row">
        <label htmlFor="mf-sample-interval">采样间隔(小时)</label>
        <input
          id="mf-sample-interval"
          type="number"
          min="1"
          value={form.sampleIntervalHours}
          onChange={(e) => setForm((f) => ({ ...f, sampleIntervalHours: Number(e.target.value) }))}
        />
        {formErrors.sampleIntervalHours && <span className="model-form-error">{formErrors.sampleIntervalHours}</span>}
      </div>

      <fieldset className="model-form-walk-forward">
        <legend>滚动样本外验证</legend>
        <p className="model-form-hint">
          把验证区间切成 N 段,每段都用它之前的数据训练、在它自己身上评估——
          得到 N 个互相独立的样本外观测。1 折等于单窗口验证:平均表现好看,
          但分不出"模型有效"和"那段行情碰巧适合它"。
        </p>
        <div className="model-form-row">
          <label htmlFor="mf-wf-folds">折数</label>
          <input
            id="mf-wf-folds"
            type="number"
            min="1"
            max={MAX_WALK_FORWARD_FOLDS}
            value={form.walkForwardFolds}
            onChange={(e) => setForm((f) => ({ ...f, walkForwardFolds: Number(e.target.value) }))}
          />
          {formErrors.walkForwardFolds && (
            <span className="model-form-error">{formErrors.walkForwardFolds}</span>
          )}
        </div>
        <div className="model-form-row">
          <label htmlFor="mf-wf-scheme">训练窗口</label>
          <select
            id="mf-wf-scheme"
            value={form.walkForwardScheme}
            onChange={(e) =>
              setForm((f) => ({ ...f, walkForwardScheme: e.target.value as WalkForwardScheme }))
            }
          >
            <option value="expanding">累积扩张(每折都用上全部历史)</option>
            <option value="rolling">定长滑动(只用最近的一段历史)</option>
          </select>
        </div>
      </fieldset>

      <fieldset className="model-form-windows">
        <legend>训练 / 验证窗口</legend>
        <div className="model-form-row">
          <label htmlFor="mf-train-start">训练开始</label>
          <input
            id="mf-train-start"
            type="datetime-local"
            value={form.trainStart}
            onChange={(e) => setForm((f) => ({ ...f, trainStart: e.target.value }))}
          />
          {formErrors.trainStart && <span className="model-form-error">{formErrors.trainStart}</span>}
        </div>
        <div className="model-form-row">
          <label htmlFor="mf-train-end">训练结束</label>
          <input
            id="mf-train-end"
            type="datetime-local"
            value={form.trainEnd}
            onChange={(e) => setForm((f) => ({ ...f, trainEnd: e.target.value }))}
          />
          {formErrors.trainEnd && <span className="model-form-error">{formErrors.trainEnd}</span>}
        </div>
        <div className="model-form-row">
          <label htmlFor="mf-val-start">验证开始</label>
          <input
            id="mf-val-start"
            type="datetime-local"
            value={form.valStart}
            onChange={(e) => setForm((f) => ({ ...f, valStart: e.target.value }))}
          />
          {formErrors.valStart && <span className="model-form-error">{formErrors.valStart}</span>}
        </div>
        <div className="model-form-row">
          <label htmlFor="mf-val-end">验证结束</label>
          <input
            id="mf-val-end"
            type="datetime-local"
            value={form.valEnd}
            onChange={(e) => setForm((f) => ({ ...f, valEnd: e.target.value }))}
          />
          {formErrors.valEnd && <span className="model-form-error">{formErrors.valEnd}</span>}
        </div>
      </fieldset>

      <div className="model-form-row">
        <label htmlFor="mf-hyperparams">超参数(JSON,可留空)</label>
        <input
          id="mf-hyperparams"
          type="text"
          placeholder='例如 {"alpha": 1.0}'
          value={form.hyperparamsText}
          onChange={(e) => setForm((f) => ({ ...f, hyperparamsText: e.target.value }))}
        />
        {formErrors.hyperparamsText && <span className="model-form-error">{formErrors.hyperparamsText}</span>}
      </div>

      <button type="submit" disabled={!isValid || submitMutation.isPending}>
        {submitMutation.isPending ? "提交中…" : "开始训练"}
      </button>

      {submitMutation.isError && (
        <p className="model-form-status model-form-status--error">
          提交失败:{(submitMutation.error as Error).message}
        </p>
      )}

      {submittedId !== null && (
        <div className="model-form-progress" data-testid="model-progress">
          <p>
            模型 #{submittedId}:{submittedQuery.data?.status ?? "提交中"}
            {submittedQuery.data && isInFlight(submittedQuery.data.status) && (
              <> ({submittedQuery.data.progress_pct}%)</>
            )}
          </p>
          {submittedQuery.data?.status === "failed" && (
            <pre className="model-form-error-detail">{submittedQuery.data.error}</pre>
          )}
        </div>
      )}
    </form>
  );
}
