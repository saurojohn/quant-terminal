import type { FactorOut, ScreenerCondition, ScreenerOp } from "./types";
import "./ConditionBuilder.css";

const OPS: { value: ScreenerOp; label: string }[] = [
  { value: "gt", label: ">" },
  { value: "gte", label: ">=" },
  { value: "lt", label: "<" },
  { value: "lte", label: "<=" },
  { value: "eq", label: "=" },
];

function emptyCondition(factorName: string): ScreenerCondition {
  return { factor_name: factorName, op: null, threshold: null, min_quantile: null, max_quantile: null };
}

export function ConditionBuilder({
  factors,
  conditions,
  onChange,
}: {
  factors: FactorOut[];
  conditions: ScreenerCondition[];
  onChange: (conditions: ScreenerCondition[]) => void;
}) {
  const firstFactorName = factors[0]?.name ?? "";

  function updateAt(index: number, patch: Partial<ScreenerCondition>) {
    onChange(conditions.map((c, i) => (i === index ? { ...c, ...patch } : c)));
  }

  function removeAt(index: number) {
    onChange(conditions.filter((_, i) => i !== index));
  }

  function add() {
    onChange([...conditions, emptyCondition(firstFactorName)]);
  }

  return (
    <div className="condition-builder" data-testid="condition-builder">
      {conditions.map((cond, index) => (
        <div className="condition-row" key={index}>
          <select
            value={cond.factor_name}
            onChange={(e) => updateAt(index, { factor_name: e.target.value })}
          >
            {factors.map((f) => (
              <option key={f.name} value={f.name}>
                {f.name}
              </option>
            ))}
          </select>

          <select
            value={cond.op ?? ""}
            onChange={(e) =>
              updateAt(index, { op: e.target.value === "" ? null : (e.target.value as ScreenerOp) })
            }
          >
            <option value="">(不按阈值)</option>
            {OPS.map((op) => (
              <option key={op.value} value={op.value}>
                {op.label}
              </option>
            ))}
          </select>
          <input
            type="number"
            placeholder="阈值"
            value={cond.threshold ?? ""}
            disabled={!cond.op}
            onChange={(e) =>
              updateAt(index, { threshold: e.target.value === "" ? null : Number(e.target.value) })
            }
          />

          <label>
            分位数下限
            <input
              type="number"
              min={0}
              max={1}
              step={0.05}
              placeholder="min"
              value={cond.min_quantile ?? ""}
              onChange={(e) =>
                updateAt(index, { min_quantile: e.target.value === "" ? null : Number(e.target.value) })
              }
            />
          </label>
          <label>
            上限
            <input
              type="number"
              min={0}
              max={1}
              step={0.05}
              placeholder="max"
              value={cond.max_quantile ?? ""}
              onChange={(e) =>
                updateAt(index, { max_quantile: e.target.value === "" ? null : Number(e.target.value) })
              }
            />
          </label>

          <button type="button" className="condition-row-remove" onClick={() => removeAt(index)}>
            删除
          </button>
        </div>
      ))}
      <button type="button" onClick={add} disabled={factors.length === 0}>
        + 添加条件
      </button>
    </div>
  );
}
