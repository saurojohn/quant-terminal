import { useState } from "react";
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
import { useAuthStore } from "./auth/authStore";
import { LoginPage } from "./auth/LoginPage";
import { LogoutButton } from "./auth/LogoutButton";
import "./App.css";

type View = "market" | "backtest" | "paper" | "universe" | "screener" | "factor" | "models";

const NAV_ITEMS: NavItem<View>[] = [
  { view: "market", label: "行情" },
  { view: "backtest", label: "回测" },
  { view: "paper", label: "模拟盘" },
  { view: "universe", label: "标的池" },
  { view: "screener", label: "选股" },
  { view: "factor", label: "因子分析" },
  { view: "models", label: "模型" },
];

function viewClassName(view: View, active: View): string {
  return view === active ? "shell-view shell-view--active" : "shell-view";
}

function App() {
  const { data, isLoading, isError } = useQuery({
    queryKey: ["health"],
    queryFn: fetchHealth,
    refetchInterval: 10_000,
  });
  const [view, setView] = useState<View>("market");
  const selected = useInstrumentStore((s) => s.selected);
  const selectInstrument = useInstrumentStore((s) => s.select);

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
