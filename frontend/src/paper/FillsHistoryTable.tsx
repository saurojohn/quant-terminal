import { useQuery } from "@tanstack/react-query";
import { useRefetchOnBecomingVisible, useVisibleRefetchInterval } from "../shell/usePanelVisibility";
import { fetchPaperFills } from "../api/client";
import { num } from "./format";
import { FillsExportButton } from "./FillsExportButton";
import { QueryStatus } from "../shell/QueryStatus";
import "./FillsHistoryTable.css";

export function FillsHistoryTable({ accountId }: { accountId: number }) {
  const fillsQuery = useQuery({
    queryKey: ["paper-fills", accountId],
    queryFn: () => fetchPaperFills(accountId),
    refetchInterval: useVisibleRefetchInterval(10_000),
    refetchIntervalInBackground: true,
  });
  useRefetchOnBecomingVisible(fillsQuery.refetch);

  const fills = fillsQuery.data ?? [];

  return (
    <section className="paper-fills-table" data-testid="paper-fills-table">
      <div className="paper-fills-header">
        <h3>成交历史</h3>
        <FillsExportButton accountId={accountId} />
      </div>
      <QueryStatus query={fillsQuery} noun="成交历史" staleAfterMs={35000} />
      {fills.length === 0 && !fillsQuery.isLoading && <p className="paper-fills-status">暂无成交</p>}
      {fills.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>时间</th>
              <th>合约</th>
              <th>数量</th>
              <th>价格</th>
              <th>手续费</th>
              <th>Maker</th>
              <th>已实现盈亏</th>
            </tr>
          </thead>
          <tbody>
            {fills.map((fill) => (
              <tr key={`${fill.order_id}-${fill.ts}`}>
                <td>{new Date(fill.ts).toLocaleString()}</td>
                <td>{fill.symbol}</td>
                <td>{num(fill.qty, 4)}</td>
                <td>{num(fill.price, 2)}</td>
                <td>{num(fill.fee, 4)}</td>
                <td>{fill.is_maker ? "是" : "否"}</td>
                <td
                  className={
                    Number(fill.realized_pnl) > 0
                      ? "paper-fills-pnl--positive"
                      : Number(fill.realized_pnl) < 0
                        ? "paper-fills-pnl--negative"
                        : undefined
                  }
                >
                  {num(fill.realized_pnl, 2)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
