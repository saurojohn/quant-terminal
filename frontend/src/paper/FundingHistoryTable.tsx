import { useQuery } from "@tanstack/react-query";
import { useRefetchOnBecomingVisible, useVisibleRefetchInterval } from "../shell/usePanelVisibility";
import { fetchPaperFunding } from "../api/client";
import { num, pct } from "./format";
import { QueryStatus } from "../shell/QueryStatus";
import "./FundingHistoryTable.css";

export function FundingHistoryTable({ accountId }: { accountId: number }) {
  const fundingQuery = useQuery({
    queryKey: ["paper-funding", accountId],
    queryFn: () => fetchPaperFunding(accountId),
    refetchInterval: useVisibleRefetchInterval(30_000),
    refetchIntervalInBackground: true,
  });
  useRefetchOnBecomingVisible(fundingQuery.refetch);

  const payments = fundingQuery.data ?? [];

  return (
    <section className="paper-funding-table" data-testid="paper-funding-table">
      <h3>资金费流水</h3>
      <QueryStatus query={fundingQuery} noun="资金费流水" staleAfterMs={100000} />
      {payments.length === 0 && !fundingQuery.isLoading && (
        <p className="paper-funding-status">暂无资金费记录</p>
      )}
      {payments.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>时间</th>
              <th>合约</th>
              <th>费率</th>
              <th>金额</th>
            </tr>
          </thead>
          <tbody>
            {payments.map((payment) => (
              <tr key={`${payment.symbol}-${payment.ts}`}>
                <td>{new Date(payment.ts).toLocaleString()}</td>
                <td>{payment.symbol}</td>
                <td>{pct(payment.rate)}</td>
                <td
                  className={
                    Number(payment.amount) > 0
                      ? "paper-funding-amount--positive"
                      : Number(payment.amount) < 0
                        ? "paper-funding-amount--negative"
                        : undefined
                  }
                >
                  {num(payment.amount, 4)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
