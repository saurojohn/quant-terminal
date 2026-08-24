import { useEffect } from "react";
import { useRefetchOnBecomingVisible, useVisibleRefetchInterval } from "../shell/usePanelVisibility";
import { useQuery } from "@tanstack/react-query";
import { ApiError, fetchPaperAccount } from "../api/client";
import { usePaperAccountStore } from "./accountStore";
import { usePaperAccountSocket } from "./usePaperAccountSocket";
import { AccountPicker } from "./AccountPicker";
import { AccountOverview } from "./AccountOverview";
import { OrderForm } from "./OrderForm";
import { PositionsTable } from "./PositionsTable";
import { PendingOrdersTable } from "./PendingOrdersTable";
import { AttentionOrders } from "./AttentionOrders";
import { EmergencyControls } from "./EmergencyControls";
import { EquityCurve } from "./EquityCurve";
import { AttributionPanel } from "./AttributionPanel";
import { ReconciliationPanel } from "./ReconciliationPanel";
import { PanelBoundary } from "../shell/PanelBoundary";
import { QueryStatus } from "../shell/QueryStatus";
import { BacktestComparison } from "./BacktestComparison";
import { FillsHistoryTable } from "./FillsHistoryTable";
import { FundingHistoryTable } from "./FundingHistoryTable";
import { AutoTradeConfigForm } from "./AutoTradeConfigForm";
import "./PaperPanel.css";

/** "模拟盘"标签页的顶层容器。选中的账户 id 持久化在 localStorage
 * (`accountStore.ts`)——刷新页面后应当继续看到同一个账户,不必每次都
 * 重新选一遍。
 */
export function PaperPanel() {
  const { accountId, select, clear } = usePaperAccountStore();
  usePaperAccountSocket(accountId);

  const accountQuery = useQuery({
    queryKey: ["paper-account", accountId],
    queryFn: () => fetchPaperAccount(accountId as number),
    enabled: accountId !== null,
    // 下单/成交/资金费结算都会改变账户总览,轮询给个保守的兜底——真正
    // 的实时更新走 WS(Task 25b 接入持仓表时一起做),这里先保证不看着一份
    // 长期过期的数字。
    refetchInterval: useVisibleRefetchInterval(5000),
    // TanStack Query 默认后台标签页暂停 refetchInterval(省电)——与
    // Task 22a 的 BacktestForm 是同一个坑,真实浏览器验证时发现的:自动化
    // 标签页长期处于 `document.visibilityState === "hidden"`,账户总览
    // 因此永远停在下单前的旧数字,即使已经真的成交。
    refetchIntervalInBackground: true,
    // 这条查询的意义是"这个 account_id 现在还是我的账户吗",不是"尽力
    // 拿到账户数据"——404 表示账户不存在/不归当前用户,重试不会让它
    // 变成别的结果,默认的 3 次退避重试纯属浪费,还会让下面"账户不存在
    // 就清掉本地状态回到选择器"这条兜底逻辑的触发延迟到重试轮空之后。
    // Task 32 浏览器验证登录流程时复现过一个更糟的表现:默认 `retry` +
    // `networkMode: "online"` 组合在这个环境下会让重试永久停在
    // `fetchStatus: "paused"`(`onlineManager` 判定"离线"但重试期间不重新
    // 探测),`status` 压根到不了 `error`,页面永久卡在"正在加载账户…"。
    // 关掉重试从根上绕开这整条路径,不用继续跟 `networkMode` 的细节纠缠。
    retry: false,
  });
  useRefetchOnBecomingVisible(accountQuery.refetch);

  // 404 只有一种含义:存的账户 id 已经不存在了(比如手动清过库,或者
  // 切换到另一个用户后这个 account_id 不再属于当前用户——Task 32 加了
  // 跨用户校验,以前不存在这类 404)——清掉本地状态,回到选择器,而不是
  // 让页面卡在一个永远 404 的请求上。
  //
  // 实盘账户新增的 422/502(交易所连接失败,见 `live_engine.py::
  // LiveExchangeUnavailableError`)是另一回事——这是一条用户能看懂、能
  // 采取行动的消息(比如"API 凭据无效"),曾经这里对所有错误一律静默
  // 回退到选择器,用户只会看到页面"莫名其妙"跳回去,看不到真正原因
  // (浏览器实测 `gateio-testnet-verify` 这个已知凭据无效的账户发现的)。
  const accountNotFound = accountQuery.error instanceof ApiError && accountQuery.error.status === 404;

  useEffect(() => {
    if (accountNotFound) clear();
  }, [accountNotFound, clear]);

  if (accountId === null || accountNotFound) {
    return (
      <div className="paper-panel">
        <AccountPicker onSelect={select} />
      </div>
    );
  }

  // **只有在从来没拿到过账户时才整页替换。** 此前 `isError` 排在 `data`
  // 之前,于是一次瞬时失败(后端重启、网络抖一下)会把整个页面清空——
  // 持仓、挂单、紧急操作全都消失,而我们其实知道这是哪个账户。轮询失败
  // 应该是"这些数字不再更新了",不是"这一页没有了"。
  if (accountQuery.isError && !accountQuery.data) {
    return (
      <div className="paper-panel">
        <p className="paper-panel-status paper-panel-status--error">
          {(accountQuery.error as Error).message}
        </p>
        <button type="button" className="paper-panel-switch" onClick={clear}>
          切换账户
        </button>
      </div>
    );
  }

  if (accountQuery.isLoading || !accountQuery.data) {
    return <p className="paper-panel-status">正在加载账户…</p>;
  }

  const isLive = accountQuery.data.mode === "live";

  return (
    <div className="paper-panel">
      <div className="paper-panel-header">
        <button type="button" className="paper-panel-switch" onClick={clear}>
          切换账户
        </button>
      </div>
      {/* 账户还在、但已经拿不到最新的了——下面每一个数字都可能是旧的。 */}
      <QueryStatus query={accountQuery} noun="账户数据" />
      {isLive && (
        <p className="paper-panel-live-warning">
          ⚠ 当前是实盘账户({accountQuery.data.exchange})——这里的下单会用真实资金在交易所成交。
        </p>
      )}
      {/* 紧跟在实盘警示横幅之后:提交结果不确定的订单是这一页上唯一
          "必须由人立刻处理"的东西,排在持仓/挂单之后会被滚动条藏起来。
          没有这类订单时该组件自己不渲染,不占位。 */}
      {isLive && <PanelBoundary name="待核对订单"><AttentionOrders accountId={accountId} /></PanelBoundary>}
      <div className="paper-panel-body">
        <PanelBoundary name="账户总览"><AccountOverview account={accountQuery.data} /></PanelBoundary>
        <PanelBoundary name="下单">
          <OrderForm
            accountId={accountId}
            isLive={isLive}
            onOrderPlaced={() => void accountQuery.refetch()}
          />
        </PanelBoundary>
      </div>
      <div className="paper-panel-body">
        <PanelBoundary name="持仓"><PositionsTable accountId={accountId} /></PanelBoundary>
        <PanelBoundary name="挂单"><PendingOrdersTable accountId={accountId} /></PanelBoundary>
      </div>
      <div className="paper-panel-body">
        <PanelBoundary name="权益曲线"><EquityCurve accountId={accountId} /></PanelBoundary>
      </div>
      <div className="paper-panel-body">
        <PanelBoundary name="盈亏归因"><AttributionPanel accountId={accountId} /></PanelBoundary>
      </div>
      <div className="paper-panel-body">
        <PanelBoundary name="与回测对比"><BacktestComparison accountId={accountId} /></PanelBoundary>
      </div>
      <div className="paper-panel-body">
        <PanelBoundary name="对账差异"><ReconciliationPanel accountId={accountId} /></PanelBoundary>
      </div>
      <div className="paper-panel-body">
        <PanelBoundary name="成交历史"><FillsHistoryTable accountId={accountId} /></PanelBoundary>
        <PanelBoundary name="资金费流水"><FundingHistoryTable accountId={accountId} /></PanelBoundary>
      </div>
      <div className="paper-panel-body">
        <PanelBoundary name="自动调仓"><AutoTradeConfigForm accountId={accountId} isLive={isLive} /></PanelBoundary>
        <PanelBoundary name="紧急操作"><EmergencyControls accountId={accountId} /></PanelBoundary>
      </div>
    </div>
  );
}
