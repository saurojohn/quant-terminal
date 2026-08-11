import type { FillOut } from "./types";
import "./FillsTable.css";

/** 成交明细表。按时间倒序——最近的成交排在最前面,与"看结果关心最新
 * 发生了什么"的直觉一致,和 `BacktestRunRepository.list_runs` 对运行
 * 列表的排序理由相同。
 */
export function FillsTable({ fills }: { fills: FillOut[] }) {
  if (fills.length === 0) {
    return <p className="fills-table-status">没有成交记录</p>;
  }

  const sorted = [...fills].sort((a, b) => b.ts.localeCompare(a.ts));

  return (
    <div className="fills-table">
      <table>
        <thead>
          <tr>
            <th>时间</th>
            <th>标的</th>
            <th>方向</th>
            <th>数量</th>
            <th>价格</th>
            <th>手续费</th>
            <th>已实现盈亏</th>
            <th>Maker</th>
          </tr>
        </thead>
        <tbody>
          {sorted.map((fill, i) => {
            const qty = Number(fill.qty);
            return (
              // eslint-disable-next-line react/no-array-index-key -- 成交可能在同一时刻发生多笔,ts 不足以唯一标识一行
              <tr key={`${fill.ts}-${i}`}>
                <td>{new Date(fill.ts).toLocaleString()}</td>
                <td>{fill.symbol}</td>
                <td className={qty >= 0 ? "fills-table-buy" : "fills-table-sell"}>
                  {qty >= 0 ? "买" : "卖"}
                </td>
                <td>{Math.abs(qty)}</td>
                <td>{fill.price}</td>
                <td>{fill.fee}</td>
                <td className={Number(fill.realized_pnl) >= 0 ? "fills-table-buy" : "fills-table-sell"}>
                  {fill.realized_pnl}
                </td>
                <td>{fill.is_maker ? "✓" : ""}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
