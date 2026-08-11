import type { FactorOut } from "./types";
import type { ScreenerFormState } from "./screenerRequest";
import { ConditionBuilder } from "./ConditionBuilder";
import "./ScreenerForm.css";

export function ScreenerForm({
  state,
  onChange,
  factors,
  universes,
  onSubmit,
  isSubmitting,
  error,
}: {
  state: ScreenerFormState;
  onChange: (state: ScreenerFormState) => void;
  factors: FactorOut[];
  universes: { id: number; name: string }[];
  onSubmit: () => void;
  isSubmitting: boolean;
  error: string | null;
}) {
  return (
    <form
      className="screener-form"
      onSubmit={(e) => {
        e.preventDefault();
        onSubmit();
      }}
    >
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

      <label>
        时间点(留空 = 当前)
        <input
          type="datetime-local"
          value={state.ts}
          onChange={(e) => onChange({ ...state, ts: e.target.value })}
        />
      </label>

      <label>
        周期
        <select value={state.interval} onChange={(e) => onChange({ ...state, interval: e.target.value })}>
          <option value="1h">1h</option>
          <option value="4h">4h</option>
          <option value="1d">1d</option>
        </select>
      </label>

      <div className="screener-form-conditions">
        <div className="screener-form-conditions-header">
          <span>筛选条件</span>
          <label className="screener-form-logic">
            组合方式
            <select value={state.logic} onChange={(e) => onChange({ ...state, logic: e.target.value as "and" | "or" })}>
              <option value="and">全部满足(AND)</option>
              <option value="or">满足任一(OR)</option>
            </select>
          </label>
        </div>
        <ConditionBuilder
          factors={factors}
          conditions={state.conditions}
          onChange={(conditions) => onChange({ ...state, conditions })}
        />
      </div>

      <div className="screener-form-sort">
        <label>
          排序因子
          <select value={state.sortFactor} onChange={(e) => onChange({ ...state, sortFactor: e.target.value })}>
            <option value="">(不排序)</option>
            {factors.map((f) => (
              <option key={f.name} value={f.name}>
                {f.name}
              </option>
            ))}
          </select>
        </label>
        <label className="screener-form-sort-direction">
          <input
            type="checkbox"
            checked={state.sortDescending}
            disabled={state.sortFactor === ""}
            onChange={(e) => onChange({ ...state, sortDescending: e.target.checked })}
          />
          降序
        </label>
      </div>

      {error && <p className="screener-form-error">{error}</p>}

      <button type="submit" disabled={isSubmitting}>
        {isSubmitting ? "筛选中…" : "开始筛选"}
      </button>
    </form>
  );
}
