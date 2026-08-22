import { useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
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
import { useAuthStore } from "./auth/authStore";
import { LoginPage } from "./auth/LoginPage";
import { LogoutButton } from "./auth/LogoutButton";
import "./App.css";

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
  const { data, isLoading, isError } = useQuery({
    queryKey: ["health"],
    queryFn: fetchHealth,
    refetchInterval: 10_000,
  });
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

  useEffect(() => {
    if (route.accountId !== null) {
      if (route.accountId !== accountId) selectAccount(route.accountId);
      return;
    }
    if (accountId !== null) navigate({ accountId });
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
              {isLoading && <span>正在检查后端连接…</span>}
              {isError && <span className="status-bad">无法连接后端</span>}
              {data && (
                <>
                  <span className={data.status === "ok" ? "status-ok" : "status-bad"}>
                    后端状态: {data.status}
                  </span>
                  {" · "}
                  <span>数据库: {data.db ? "已连接" : "未连接"}</span>
                  {" · "}
                  <span>Redis: {data.redis ? "已连接" : "未连接"}</span>
                </>
              )}
            </span>
          }
          extra={authModeQuery.data?.mode === "multi" ? <LogoutButton /> : undefined}
        />

        {/* 七个模块全部常驻挂载,靠 CSS 显隐切换——切换标签页不卸载组件,
            各自的表单草稿/展开状态才不会在来回切换时丢掉(Task 31 验收标准)。*/}
        <div className="shell-content">
          <div className={viewClassName("market", view)}>
            <MarketList
              onSelect={(exchange, symbol) => selectInstrument(exchange, symbol)}
              selected={selected}
            />
            {selected && <KlineChart key={`${selected.exchange}:${selected.symbol}`} {...selected} />}
          </div>

          <div className={viewClassName("backtest", view)}>
            <BacktestPanel />
          </div>

          <div className={viewClassName("paper", view)}>
            <PaperPanel />
          </div>

          <div className={viewClassName("universe", view)}>
            <UniversePanel />
          </div>

          <div className={viewClassName("screener", view)}>
            <ScreenerPanel
              onSelectSymbol={(exchange, symbol) => {
                selectInstrument(exchange, symbol);
                setView("market");
              }}
            />
          </div>

          <div className={viewClassName("factor", view)}>
            <FactorEvalPanel />
          </div>

          <div className={viewClassName("models", view)}>
            <ModelsPanel />
          </div>
        </div>
      </div>
    </div>
  );
}

export default App;
