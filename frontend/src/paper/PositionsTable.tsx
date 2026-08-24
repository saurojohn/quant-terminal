import { useQuery } from "@tanstack/react-query";
import { useRefetchOnBecomingVisible, useVisibleRefetchInterval } from "../shell/usePanelVisibility";
import { fetchPaperPositions } from "../api/client";
import { marginRatioLevel, num, pct } from "./format";
import { pnlLevel, positionSide } from "./positions";
import { QueryStatus } from "../shell/QueryStatus";
import "./PositionsTable.css";

export function PositionsTable({ accountId }: { accountId: number }) {
  const positionsQuery = useQuery({
    queryKey: ["paper-positions", accountId],
    queryFn: () => fetchPaperPositions(accountId),
    // 强平价/未实现盈亏随行情持续变动(Task 25 验收:"随行情实时更新"),
    // WS 只在成交/强平/资金费这些离散事件时推送,标记价的连续漂移靠轮询
    // 兜底——与 AccountOverview 同一个理由,同样要带上
    // refetchIntervalInBackground(见 25a 的真机验证发现)。
    refetchInterval: useVisibleRefetchInterval(3000),
    refetchIntervalInBackground: true,
  });
  useRefetchOnBecomingVisible(positionsQuery.refetch);

  const positions = positionsQuery.data ?? [];

  return (
    <section className="paper-positions-table" data-testid="paper-positions-table">
      <h3>持仓</h3>
      {/* **强平价与未实现盈亏是这个面板里最容易悄悄冻结的两个数**——它们被
          设计成随行情持续更新,后端一断就停在最后一次成功的值上,而界面上
          没有任何区别。取不到就必须说出来。 */}
      <QueryStatus query={positionsQuery} noun="持仓" staleAfterMs={10000} />
      {positions.length === 0 && !positionsQuery.isLoading && (
        <p className="paper-positions-status">暂无持仓</p>
      )}
      {positions.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>合约</th>
              <th>方向</th>
              <th>数量</th>
              <th>开仓价</th>
              <th>标记价</th>
              <th>杠杆</th>
              <th>未实现盈亏</th>
              <th>强平价</th>
              <th>保证金率</th>
            </tr>
          </thead>
          <tbody>
            {positions.map((position) => {
              const side = positionSide(position.qty);
              const ratioLevel = marginRatioLevel(position.margin_ratio);
              return (
                <tr key={position.symbol}>
                  <td>{position.symbol}</td>
                  <td className={side === "long" ? "paper-positions-side--long" : "paper-positions-side--short"}>
                    {side === "long" ? "多" : "空"}
                  </td>
                  <td>{num(position.qty, 4)}</td>
                  <td>{num(position.entry_price, 2)}</td>
                  <td>{position.mark_price ? num(position.mark_price, 2) : "—"}</td>
                  <td>{position.leverage}x</td>
                  <td className={`paper-positions-pnl--${pnlLevel(position.unrealized_pnl)}`}>
                    {position.unrealized_pnl ? num(position.unrealized_pnl, 2) : "—"}
                  </td>
                  <td>{position.liquidation_price ? num(position.liquidation_price, 2) : "—"}</td>
                  <td
                    className={
                      ratioLevel === "danger" || ratioLevel === "critical"
                        ? `paper-positions-ratio--${ratioLevel}`
                        : undefined
                    }
                  >
                    {pct(position.margin_ratio)}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </section>
  );
}
