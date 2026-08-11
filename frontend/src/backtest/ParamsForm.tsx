import type { ParamFieldSchema } from "./types";
import { WEIGHTING_LABELS, type ParamValues } from "./paramFields";

/** 策略参数表单,由 `params_schema` 动态生成——新增/删除策略字段不需要
 * 改这个组件(Task 22 验收项)。完全受控:不持有自己的状态,值与变更都
 * 由父组件(`BacktestForm`)拥有,方便和其它表单字段一起做整体校验/提交。
 */
export function ParamsForm({
  schema,
  values,
  errors,
  onChange,
}: {
  schema: Record<string, ParamFieldSchema>;
  values: ParamValues;
  errors: Record<string, string>;
  onChange: (name: string, value: string | number | boolean) => void;
}) {
  const names = Object.keys(schema);
  if (names.length === 0) return null;

  return (
    <fieldset className="params-form">
      <legend>策略参数</legend>
      {names.map((name) => {
        const field = schema[name];
        const value = values[name];
        const error = errors[name];
        const inputId = `param-${name}`;
        return (
          <div className="params-form-field" key={name}>
            <label htmlFor={inputId}>{name}</label>
            {field.type === "bool" ? (
              <input
                id={inputId}
                type="checkbox"
                checked={Boolean(value)}
                onChange={(e) => onChange(name, e.target.checked)}
              />
            ) : field.type === "weighting" ? (
              <select
                id={inputId}
                value={String(value)}
                onChange={(e) => onChange(name, e.target.value)}
              >
                {Object.entries(WEIGHTING_LABELS).map(([v, label]) => (
                  <option key={v} value={v}>
                    {label}
                  </option>
                ))}
              </select>
            ) : field.type === "int" ? (
              <input
                id={inputId}
                type="number"
                step="1"
                min="1"
                value={String(value)}
                onChange={(e) => onChange(name, e.target.value)}
              />
            ) : field.type === "decimal" ? (
              <input
                id={inputId}
                type="text"
                inputMode="decimal"
                value={String(value)}
                onChange={(e) => onChange(name, e.target.value)}
              />
            ) : (
              <input
                id={inputId}
                type="text"
                value={String(value)}
                onChange={(e) => onChange(name, e.target.value)}
              />
            )}
            <p className="params-form-description">{field.description}</p>
            {error && <p className="params-form-error">{error}</p>}
          </div>
        );
      })}
    </fieldset>
  );
}
