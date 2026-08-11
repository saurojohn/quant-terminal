import type { FactorOut } from "../screener/types";
import type { FactorEvalFormState } from "./factorEvalRequest";
import "./FactorEvalForm.css";

export function FactorEvalForm({
  state,
  onChange,
  factors,
  universes,
  onSubmit,
  isSubmitting,
  error,
}: {
  state: FactorEvalFormState;
  onChange: (state: FactorEvalFormState) => void;
  factors: FactorOut[];
  universes: { id: number; name: string }[];
  onSubmit: () => void;
  isSubmitting: boolean;
  error: string | null;
}) {
  return (
    <form
      className="factor-eval-form"
      onSubmit={(e) => {
        e.preventDefault();
        onSubmit();
      }}
    >
      <label>
        因子
        <select value={state.factorName} onChange={(e) => onChange({ ...state, factorName: e.target.value })}>
          <option value="">选择因子…</option>
          {factors.map((f) => (
            <option key={f.name} value={f.name}>
              {f.name}
            </option>
          ))}
        </select>
      </label>

      <label>
        标的池
        <select
          value={state.universeId ?? ""}
          onChange={(e) => onChange({ ...state, universeId: e.target.value === "" ? null : Number(e.target.value) })}
        >
          <option value="">选择标的池…</option>
          {universes.map((u) => (
            <option key={u.id} value={u.id}>
              {u.name}
            </option>
          ))}
        </select>
      </label>

      <div className="factor-eval-form-row">
        <label>
          开始时间
          <input type="datetime-local" value={state.start} onChange={(e) => onChange({ ...state, start: e.target.value })} />
        </label>
        <label>
          结束时间
          <input type="datetime-local" value={state.end} onChange={(e) => onChange({ ...state, end: e.target.value })} />
        </label>
      </div>

      <div className="factor-eval-form-row">
        <label>
          周期
          <select value={state.interval} onChange={(e) => onChange({ ...state, interval: e.target.value })}>
            <option value="1h">1h</option>
            <option value="4h">4h</option>
            <option value="1d">1d</option>
          </select>
        </label>
        <label>
          采样间隔(小时)
          <input
            type="number"
            min={1}
            value={state.sampleIntervalHours}
            onChange={(e) => onChange({ ...state, sampleIntervalHours: Number(e.target.value) })}
          />
        </label>
        <label>
          前瞻期
          <input
            type="number"
            min={1}
            value={state.horizon}
            onChange={(e) => onChange({ ...state, horizon: Number(e.target.value) })}
          />
        </label>
      </div>

      <div className="factor-eval-form-row">
        <label>
          分层数
          <input
            type="number"
            min={1}
            value={state.nQuantiles}
            onChange={(e) => onChange({ ...state, nQuantiles: Number(e.target.value) })}
          />
        </label>
        <label>
          相关系数方法
          <select value={state.method} onChange={(e) => onChange({ ...state, method: e.target.value as "pearson" | "spearman" })}>
            <option value="spearman">Spearman</option>
            <option value="pearson">Pearson</option>
          </select>
        </label>
      </div>

      <label>
        衰减曲线持有期(逗号分隔,留空则不计算)
        <input
          type="text"
          placeholder="例如 1,3,5,10"
          value={state.decayHorizonsText}
          onChange={(e) => onChange({ ...state, decayHorizonsText: e.target.value })}
        />
      </label>

      {error && <p className="factor-eval-form-error">{error}</p>}

      <button type="submit" disabled={isSubmitting}>
        {isSubmitting ? "评价中…" : "开始评价"}
      </button>
    </form>
  );
}
