import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRefetchOnBecomingVisible, useVisibleRefetchInterval } from "../shell/usePanelVisibility";
import { cancelPaperOrder, fetchPaperPendingOrders } from "../api/client";
import { num } from "./format";
import "./PendingOrdersTable.css";

const SIDE_LABEL: Record<string, string> = { buy: "买入", sell: "卖出" };
const TYPE_LABEL: Record<string, string> = {
  market: "市价",
  limit: "限价",
  stop_market: "止损市价",
  stop_limit: "止损限价",
  take_profit: "止盈",
};

export function PendingOrdersTable({ accountId }: { accountId: number }) {
  const queryClient = useQueryClient();
  const ordersQuery = useQuery({
    queryKey: ["paper-pending-orders", accountId],
    queryFn: () => fetchPaperPendingOrders(accountId),
    refetchInterval: useVisibleRefetchInterval(5000),
    refetchIntervalInBackground: true,
  });
  useRefetchOnBecomingVisible(ordersQuery.refetch);

  const cancelMutation = useMutation({
    mutationFn: (orderId: number) => cancelPaperOrder(accountId, orderId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["paper-pending-orders", accountId] });
    },
  });

  const orders = ordersQuery.data ?? [];

  return (
    <section className="paper-pending-orders-table" data-testid="paper-pending-orders-table">
      <h3>挂单</h3>
      {ordersQuery.isLoading && <p className="paper-pending-orders-status">加载中…</p>}
      {orders.length === 0 && !ordersQuery.isLoading && (
        <p className="paper-pending-orders-status">暂无挂单</p>
      )}
      {orders.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>合约</th>
              <th>方向</th>
              <th>类型</th>
              <th>数量</th>
              <th>价格</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {orders.map((order) => (
              <tr key={order.order_id}>
                <td>{order.symbol}</td>
                <td
                  className={
                    order.side === "buy"
                      ? "paper-pending-orders-side--buy"
                      : "paper-pending-orders-side--sell"
                  }
                >
                  {SIDE_LABEL[order.side]}
                </td>
                <td>{TYPE_LABEL[order.order_type]}</td>
                <td>{num(order.qty, 4)}</td>
                <td>{order.price ? num(order.price, 2) : "—"}</td>
                <td>
                  <button
                    type="button"
                    onClick={() => cancelMutation.mutate(order.order_id)}
                    disabled={cancelMutation.isPending}
                  >
                    撤单
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {cancelMutation.isError && (
        <p className="paper-pending-orders-status paper-pending-orders-status--error">
          {(cancelMutation.error as Error).message}
        </p>
      )}
    </section>
  );
}
