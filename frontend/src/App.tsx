import { useEffect, useRef } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { fetchAuthMode, fetchHealth } from "./api/client";
import { MarketList } from "./market/MarketList";
import { KlineChart } from "./chart/KlineChart";
import { BacktestPanel } from "./backtest/BacktestPanel";
import { PaperPanel } from "./paper/PaperPanel";
import { UniversePanel } from "./universe/UniversePanel";
import { ScreenerPanel } from "./screener/ScreenerPanel";
import { FactorEvalPanel } from "./factor/FactorEvalPanel";
import { ModelsPanel } from "./models/ModelsPanel";
import { Sidebar, type NavItem } from "./shell/Sidebar";
import { TopBar } from "./shell/TopBar";
import { useInstrumentStore } from "./shell/instrumentStore";
import { usePaperAccountStore } from "./paper/accountStore";
import { formatSymbolKey, parseSymbolKey, VIEWS, type View } from "./shell/route";
import { useRoute } from "./shell/useRoute";
import { PanelBoundary } from "./shell/PanelBoundary";
import { PanelVisible } from "./shell/PanelVisibility";
import { useStalenessTick } from "./shell/useStalenessTick";
import { useAuthStore } from "./auth/authStore";
import { LoginPage } from "./auth/LoginPage";
import { LogoutButton } from "./auth/LogoutButton";
import "./App.css";
// 窄屏覆盖必须排在各组件 CSS 之后才盖得住(同优先级看顺序)。
import "./shell/responsive.css";

const NAV_LABELS: Record<View, string> = {
  market: "行情",
  backtest: "回测",
  paper: "模拟盘",
  universe: "标的池",
  screener: "选股",
  factor: "因子分析",
  models: "模型",
};

// 从 `VIEWS` 生成而不是各写一遍:少一处"加了新模块但忘了加进导航"的机会,
// 而且 `Record<View, string>` 会在漏写标签时直接编译不过。
const NAV_ITEMS: NavItem<View>[] = VIEWS.map((view) => ({ view, label: NAV_LABELS[view] }));

function viewClassName(view: View, active: View): string {
  return view === active ? "shell-view shell-view--active" : "shell-view";
}

function App() {
  const queryClient = useQueryClient();
  const healthQuery = useQuery({
    queryKey: ["health"],
    queryFn: fetchHealth,
    refetchInterval: 10_000,
    // **这条查询是整个应用的连通性探针**,所以它必须在后台标签页里也继续
    // 探——否则后端恢复了没人知道。其它面板可以等被唤醒,它不行。
    refetchIntervalInBackground: true,
    // 探针不需要重试:失败本身就是要报告的结果,重试只会把"什么时候算断了"
    // 推迟几秒。
    retry: false,
  });
  const { data } = healthQuery;
  // **后端连不上时,这一栏绝不能还显示"ok"。** 它的全部职责就是回答
  // "后端还活着吗";而 `isError` 在连接被拒时并不会变成真(见
  // `QueryStatus` 的文档字符串:查询会停在 paused),所以这里跟它用同一个
  // 判据。实测把后端 kill 掉两分钟,状态栏一直显示"后端状态: ok"。
  // 判据用"多久没成功刷新过"而不是 `isError`/`paused`:实测同一次宕机,
  // 不同查询落在不同状态上——持仓停在 paused、账户进了 error,而这条健康
  // 查询在 fetching 与 idle 之间循环,两个标志都不为真,状态栏于是一直
  // 显示"后端状态: ok"。轮询间隔 10 秒,连着三拍没成功就不正常了。
  // 见 `useStalenessTick`:不加这一下,后端挂了之后这一栏不会重渲染,
  // 判据写得再对也不会被重新求值。
  useStalenessTick(true, 5_000);

  const healthUnavailable =
    healthQuery.isError ||
    healthQuery.fetchStatus === "paused" ||
    (healthQuery.dataUpdatedAt > 0 && Date.now() - healthQuery.dataUpdatedAt > 35_000);

  // **后端恢复时让所有面板自己回来。**
  //
  // 不能指望各个查询自行恢复:实测后端挂掉之后,它们分别停在 `paused`、
  // `error`、以及"根本没再发起"三种状态上,而 React Query 的 `onlineManager`
  // 判定离线之后挂起的查询不会自动重来(试过 `networkMode: "always"` 和
  // `onlineManager.setOnline(true)`,两者都没能阻止 paused,所以都没留在代码里)。
  //
  // 与其跟库的连通性模型较劲,不如把健康检查当成这个应用**唯一的**连通性
  // 探针:它一旦从"连不上"变回"通了",就把全部查询作废重取。判据单一、
  // 行为确定,也不依赖库怎么给失败归类。
  const wasUnavailable = useRef(false);
  useEffect(() => {
    if (healthUnavailable) {
      wasUnavailable.current = true;
      return;
    }
    if (wasUnavailable.current) {
      wasUnavailable.current = false;
      void queryClient.invalidateQueries();
    }
  }, [healthUnavailable, queryClient]);
  // URL 是唯一事实来源:前后退、手动改地址栏、别人发来的链接走的是同一
  // 条路径。见 `shell/useRoute.ts`。
  const [route, navigate] = useRoute();
  const view = route.view;
  const setView = (next: View) => navigate({ view: next });
  const selected = useInstrumentStore((s) => s.selected);
  const selectInstrument = useInstrumentStore((s) => s.select);
  const accountId = usePaperAccountStore((s) => s.accountId);
  const selectAccount = usePaperAccountStore((s) => s.select);

  // **URL 与本地状态的同步,每个方向只有一个写入者。**
  //
  // 最初写成两条 effect(URL→状态、状态→URL)各写各的,实测能跑通,但那是
  // 运气:两条 effect 在同一次 commit 里读到的是同一份旧值,谁最后写谁赢
  // 取决于 React 的批处理顺序。改成下面这个形状之后,两个分支互斥,无论
  // effect 以什么顺序执行都收敛到同一个结果。
  //
  // 优先级:**链接里写了什么就以什么为准**。别人发来一个"看这个账户"的
  // 链接,打开后就该看到那个账户,而不是我 localStorage 里上次看的那个。
  // 链接里没写才反过来用本地状态把地址栏补全——这样地址栏里的链接始终是
  // 完整、可以直接复制给别人的。
  useEffect(() => {
    if (route.symbol !== null) {
      const key = parseSymbolKey(route.symbol);
      if (key === null) return;
      if (selected?.exchange !== key.exchange || selected?.symbol !== key.symbol) {
        selectInstrument(key.exchange, key.symbol);
      }
      return;
    }
    if (selected !== null) navigate({ symbol: formatSymbolKey(selected) });
  }, [route.symbol, selected, selectInstrument, navigate]);

  // **URL↔store 的同步必须是双向的。**
  //
  // 早先的写法是「URL 上有 accountId 就只做 URL→store,然后 return」——
  // 而 URL 上那个值是首屏加载时应用自己写进去的,于是从第二次交互起,
  // 顶栏账户下拉框就**永久失效**:用户选 200 → store 变 200 → 这个 effect
  // 发现 URL 还是 51 → 立刻把 store 改回 51 → return,URL 永远没机会更新。
  // 实测中只能靠直接改 localStorage 才切得动账户,而普通用户没有这个选项。
  //
  // 用一个 ref 记住「上一次我们看到的 URL 值」来分辨两个方向:
  // URL 变了(前进后退、手改地址栏、别人发来的链接)→ 跟随 URL;
  // URL 没变而 store 变了(用户在界面上选的)→ 把它写回 URL。
  // 这样 `useRoute` 文档字符串里「URL 是唯一事实来源」那条依然成立——
  // 用户操作最终也落到 URL 上,只是多了一条通往它的路。
  const lastSeenRouteAccountId = useRef(route.accountId);
  useEffect(() => {
    const urlChanged = route.accountId !== lastSeenRouteAccountId.current;
    lastSeenRouteAccountId.current = route.accountId;

    if (urlChanged && route.accountId !== null) {
      if (route.accountId !== accountId) selectAccount(route.accountId);
      return;
    }
    if (accountId !== null && accountId !== route.accountId) navigate({ accountId });
  }, [route.accountId, accountId, selectAccount, navigate]);

  const token = useAuthStore((s) => s.token);
  const authModeQuery = useQuery({ queryKey: ["auth-mode"], queryFn: fetchAuthMode });

  // 单用户模式(含"还没查到模式"的加载期,默认按单用户对待——不能让
  // 一次慢查询把唯一的用户挡在登录页外面)下不需要登录;多用户模式下
  // 没有 token 就只渲染登录页,连侧边栏/顶栏都不挂载。
  const requiresLogin = authModeQuery.data?.mode === "multi" && token === null;
  if (requiresLogin) {
    return <LoginPage />;
  }

  return (
    <div className="shell">
      <Sidebar items={NAV_ITEMS} active={view} onSelect={setView} />

      <div className="shell-main">
        <TopBar
          health={
            <span data-testid="health-status">
              {/* **失败优先,而且不能与缓存的"ok"同时显示。** 此前这两段是
                  各自独立渲染的:后端挂掉之后 `data` 还留着上一次成功的
                  结果,状态栏于是一边显示"无法连接后端"、一边显示"后端
                  状态: ok"——而这一栏的全部职责就是告诉人后端还活着没有。
                  实测把后端 kill 掉之后,它确实还在显示 ok。 */}
              {/* 三种状态互斥且**穷尽**:重试退避期间 `isLoading` 与
                  `isError` 会同时为假、`data` 还是空的,只判这两个标志会让
                  整栏变成空白——实测就撞上了。以"有没有数据"兜底。 */}
              {healthUnavailable ? (
                <span className="status-bad">无法连接后端</span>
              ) : data === undefined ? (
                <span>正在检查后端连接…</span>
              ) : (
                (
                  <>
                    <span className={data.status === "ok" ? "status-ok" : "status-bad"}>
                      后端状态: {data.status}
                    </span>
                    {" · "}
                    <span>数据库: {data.db ? "已连接" : "未连接"}</span>
                    {" · "}
                    <span>Redis: {data.redis ? "已连接" : "未连接"}</span>
                  </>
                )
              )}
            </span>
          }
          extra={authModeQuery.data?.mode === "multi" ? <LogoutButton /> : undefined}
        />

        {/* 七个模块全部常驻挂载,靠 CSS 显隐切换——切换标签页不卸载组件,
            各自的表单草稿/展开状态才不会在来回切换时丢掉(Task 31 验收标准)。*/}
        <div className="shell-content">
          <div className={viewClassName("market", view)}>
            <PanelVisible visible={view === "market"}>
              <PanelBoundary name="行情列表">
                <MarketList
                  onSelect={(exchange, symbol) => selectInstrument(exchange, symbol)}
                  selected={selected}
                />
              </PanelBoundary>
              {selected && (
                // 图表单独包一层:K 线渲染依赖第三方绘图库,它挂掉不该把
                // 旁边的行情列表一起带走。
                <PanelBoundary name="K 线图">
                  <KlineChart key={`${selected.exchange}:${selected.symbol}`} {...selected} />
                </PanelBoundary>
              )}
            </PanelVisible>
          </div>

          <div className={viewClassName("backtest", view)}>
            <PanelVisible visible={view === "backtest"}>
              <PanelBoundary name="回测"><BacktestPanel /></PanelBoundary>
            </PanelVisible>
          </div>

          <div className={viewClassName("paper", view)}>
            <PanelVisible visible={view === "paper"}>
              <PanelBoundary name="模拟盘"><PaperPanel /></PanelBoundary>
            </PanelVisible>
          </div>

          <div className={viewClassName("universe", view)}>
            <PanelVisible visible={view === "universe"}>
              <PanelBoundary name="标的池"><UniversePanel /></PanelBoundary>
            </PanelVisible>
          </div>

          <div className={viewClassName("screener", view)}>
            <PanelVisible visible={view === "screener"}>
              <PanelBoundary name="选股">
                <ScreenerPanel
                  onSelectSymbol={(exchange, symbol) => {
                    selectInstrument(exchange, symbol);
                    setView("market");
                  }}
                />
              </PanelBoundary>
            </PanelVisible>
          </div>

          <div className={viewClassName("factor", view)}>
            <PanelVisible visible={view === "factor"}>
              <PanelBoundary name="因子分析"><FactorEvalPanel /></PanelBoundary>
            </PanelVisible>
          </div>

          <div className={viewClassName("models", view)}>
            <PanelVisible visible={view === "models"}>
              <PanelBoundary name="模型"><ModelsPanel /></PanelBoundary>
            </PanelVisible>
          </div>
        </div>
      </div>
    </div>
  );
}

export default App;
