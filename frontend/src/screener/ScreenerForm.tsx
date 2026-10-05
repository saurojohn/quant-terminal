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
          {/* **由用户显式切换,不靠"表达式非空就用它"推断**——那样清空
              输入框会静默退回条件模式,而用户以为自己只是删了几个字。 */}
          <label className="screener-form-mode">
            <input
              type="checkbox"
              checked={state.useExpression}
              onChange={(e) => onChange({ ...state, useExpression: e.target.checked })}
            />
            用表达式
          </label>
          {!state.useExpression && (
            <label className="screener-form-logic">
              组合方式
              <select value={state.logic} onChange={(e) => onChange({ ...state, logic: e.target.value as "and" | "or" })}>
                <option value="and">全部满足(AND)</option>
                <option value="or">满足任一(OR)</option>
              </select>
            </label>
          )}
        </div>

        {state.useExpression ? (
          <div className="screener-form-expression">
            <textarea
              aria-label="筛选表达式"
              rows={2}
              placeholder="momentum_7 / volatility_20 > 2 and rank(funding_rate_3) < 0.2"
              value={state.expression}
              onChange={(e) => onChange({ ...state, expression: e.target.value })}
            />
            {/* 这几行是这个模式的全部说明书——一个只在这里出现的小语言,
                不写清楚等于没做。 */}
            <p className="screener-form-expression-help">
              支持 <code>+ - * /</code>、括号、<code>and / or / not</code>、
              <code>&gt; &gt;= &lt; &lt;= == !=</code>,以及取横截面分位的{" "}
              <code>rank(因子名)</code>。两个因子可以直接相比,例如{" "}
              <code>momentum_7 &gt; momentum_20</code>。
              <br />
              算不出来的标的(缺数据、除零)一律判为不满足。
            </p>
            <details className="screener-form-factors">
              <summary>可用因子({factors.length})</summary>
              <p>{factors.map((f) => f.name).join("、")}</p>
            </details>
          </div>
        ) : (
          <ConditionBuilder
            factors={factors}
            conditions={state.conditions}
            onChange={(conditions) => onChange({ ...state, conditions })}
          />
        )}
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
