import { useQuery } from "@tanstack/react-query";
import { useRefetchOnBecomingVisible, useVisibleRefetchInterval } from "../shell/usePanelVisibility";
import { fetchOrdersNeedingAttention } from "../api/client";
import { QueryStatus } from "../shell/QueryStatus";
import "./AttentionOrders.css";

/** 提交结果不确定、系统不会再自动处理的订单。
 *
 * **这个区块存在的理由是那个状态本身。** `SUBMISSION_UNKNOWN` 的含义是
 * "下单请求发出去了,响应没回来,连查询也失败"——交易所那边到底有没有
 * 成立这笔单,只有人去后台看才知道。系统刻意不猜、不重试、不撤单,因为
 * 每一种猜法都可能是"重复下了一笔真实资金的单"。
 *
 * 但"系统不处理"不等于"没人需要知道"。在此之前这个状态只出现在日志和
 * Prometheus 计数器里,界面上一点痕迹都没有——一个必须由人接手的状态,
 * 却没有任何地方告诉人它发生了。
 *
 * **没有这类订单时整个区块不渲染。** 一个常驻的"当前 0 条异常"面板会让
 * 人几天之后就不再看它,那正是它真的变成 1 条时最糟糕的状态。
 */
export function AttentionOrders({ accountId }: { accountId: number }) {
  const query = useQuery({
    queryKey: ["orders-attention", accountId],
    queryFn: () => fetchOrdersNeedingAttention(accountId),
    // 比挂单刷得慢:这个列表的内容不会自己变好,快速轮询没有意义。
    refetchInterval: useVisibleRefetchInterval(15_000),
  });
  useRefetchOnBecomingVisible(query.refetch);

  const orders = query.data ?? [];

  // **查不到不等于没有。** 这个面板的全部用途就是"有事必须让人看见",
  // 而它平时是靠"没有就不渲染"来保持安静的——冷启动时查询失败会让它
  // 直接消失,于是"没有待核对的单"和"我没查到"在界面上长得一模一样。
  if (query.isError && query.data === undefined) {
    return (
      <section className="attention-orders" data-testid="attention-orders">
        <h3>⚠ 无法确认是否有待人工核对的订单</h3>
        <QueryStatus query={query} noun="待核对订单" />
      </section>
    );
  }

  if (orders.length === 0) return null;

  return (
    <section className="attention-orders" data-testid="attention-orders">
      <h3>⚠ {orders.length} 笔订单的提交结果不确定,需要人工核对</h3>
      <QueryStatus query={query} noun="待核对订单" compact />
      <p className="attention-orders-hint">
        这些单发出去了但没收到确认,交易所那边<strong>可能已经成立</strong>。
        系统不会自动重试或撤销——重试可能变成重复下单。请拿下面的
        client_order_id 去交易所后台查:查到了说明这笔单是真的,没查到才可以
        重新下单。
      </p>
      <div className="attention-orders-wrap">
        <table>
          <thead>
            <tr>
              <th>合约</th>
              <th>方向</th>
              <th>类型</th>
              <th>数量</th>
              <th>价格</th>
              <th>client_order_id</th>
              <th>提交时间</th>
            </tr>
          </thead>
          <tbody>
            {orders.map((order) => (
              <tr key={order.order_id}>
                <td>{order.symbol}</td>
                <td className={order.side === "buy" ? "attention-buy" : "attention-sell"}>
                  {order.side === "buy" ? "买入" : "卖出"}
                </td>
                <td>{order.order_type}</td>
                <td>{order.qty}</td>
                <td>{order.price ?? "市价"}</td>
                {/* 可选中复制——去交易所后台核对时要把它整串粘过去。 */}
                <td className="attention-orders-cid">{order.client_order_id}</td>
                <td>{new Date(order.created_at).toLocaleString()}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
