import type { RebalanceOut } from "./types";
import "./RebalanceTable.css";

function pct(value: string): string {
  return `${(Number(value) * 100).toFixed(2)}%`;
}

function symbolsIn(rebalance: RebalanceOut): string[] {
  return [...new Set([...Object.keys(rebalance.target_weights), ...Object.keys(rebalance.achieved_weights)])].sort();
}

/** 调仓明细,按时间展开——每次调仓的目标权重、实际达成权重、权重偏差
 * (Task 22 验收项字面要求的三样)都在同一行里,不用来回切换就能对比。
 */
export function RebalanceTable({ rebalances }: { rebalances: RebalanceOut[] }) {
  if (rebalances.length === 0) {
    return <p className="rebalance-table-status">没有调仓记录</p>;
  }

  return (
    <div className="rebalance-table">
      {rebalances.map((rebalance) => (
        <details className="rebalance-table-entry" key={rebalance.ts}>
          <summary>
            {new Date(rebalance.ts).toLocaleString()}
            {rebalance.scaled_down !== null && (
              <span className="rebalance-table-badge">
                保证金不足,加仓缩减至 {pct(rebalance.scaled_down)}
              </span>
            )}
            {rebalance.skipped.length > 0 && (
              <span className="rebalance-table-badge rebalance-table-badge--warn">
                {rebalance.skipped.length} 项未达成
              </span>
            )}
          </summary>

          <table>
            <thead>
              <tr>
                <th>标的</th>
                <th>目标权重</th>
                <th>实际达成</th>
                <th>偏差</th>
              </tr>
            </thead>
            <tbody>
              {symbolsIn(rebalance).map((symbol) => (
                <tr key={symbol}>
                  <td>{symbol}</td>
                  <td>{pct(rebalance.target_weights[symbol] ?? "0")}</td>
                  <td>{pct(rebalance.achieved_weights[symbol] ?? "0")}</td>
                  <td>{pct(rebalance.deviation[symbol] ?? "0")}</td>
                </tr>
              ))}
            </tbody>
          </table>

          {rebalance.skipped.length > 0 && (
            <ul className="rebalance-table-skipped">
              {rebalance.skipped.map((s) => (
                <li key={s.symbol}>
                  {s.symbol}:{s.reason}(目标 {pct(s.target_weight)},实际 {pct(s.achieved_weight)})
                </li>
              ))}
            </ul>
          )}
        </details>
      ))}
    </div>
  );
}
