import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider, focusManager, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { PanelVisible } from "./PanelVisibility";
import { useRefetchOnBecomingVisible, useVisiblePolling } from "./usePanelVisibility";

function Polled({ fetcher, withRefetchOnVisible }: { fetcher: () => Promise<number>; withRefetchOnVisible: boolean }) {
  const query = useQuery({
    queryKey: ["polled"],
    queryFn: fetcher,
    ...useVisiblePolling(20),
  });
  // 两个变体共用一个组件,分支只影响挂不挂这个钩子。
  useRefetchOnBecomingVisible(() => {
    if (withRefetchOnVisible) void query.refetch();
  });
  return <p data-testid="value">{query.data ?? "—"}</p>;
}

function Harness({ withRefetchOnVisible = true }: { withRefetchOnVisible?: boolean }) {
  const [visible, setVisible] = useState(true);
  const [calls, setCalls] = useState(0);
  const fetcher = async () => {
    setCalls((n) => n + 1);
    return calls + 1;
  };
  return (
    <>
      <button type="button" onClick={() => setVisible((v) => !v)}>切换可见</button>
      <span data-testid="calls">{calls}</span>
      <PanelVisible visible={visible}>
        <Polled fetcher={fetcher} withRefetchOnVisible={withRefetchOnVisible} />
      </PanelVisible>
    </>
  );
}

function renderHarness(props: { withRefetchOnVisible?: boolean } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={client}>
      <Harness {...props} />
    </QueryClientProvider>,
  );
}

describe("面板可见性门控轮询", () => {
  it("**面板不可见时停止轮询**", async () => {
    // 这是整件事的目的:实测浏览器停在「行情」标签页上,后端 60 秒收到
    // 83 个请求,100% 来自看不见的模拟盘面板。
    renderHarness();
    await waitFor(() => expect(Number(screen.getByTestId("calls").textContent)).toBeGreaterThan(2));

    screen.getByRole("button", { name: "切换可见" }).click();
    await waitFor(() => expect(screen.getByTestId("calls")).toBeInTheDocument());
    const frozen = Number(screen.getByTestId("calls").textContent);

    await new Promise((r) => setTimeout(r, 150));   // 隐藏期间等好几个轮询周期
    expect(Number(screen.getByTestId("calls").textContent)).toBe(frozen);
  });

  it("**切回可见时立刻取一次,不等一整个轮询周期**", async () => {
    // 少了这一步,停轮询就是一个 bug:切回来看到的是离开之前的旧数字。
    // 持仓/挂单页面上,停留五分钟再切回来看到五分钟前的仓位是危险的。
    renderHarness();
    await waitFor(() => expect(Number(screen.getByTestId("calls").textContent)).toBeGreaterThan(1));
    screen.getByRole("button", { name: "切换可见" }).click();
    await new Promise((r) => setTimeout(r, 120));
    const frozen = Number(screen.getByTestId("calls").textContent);

    screen.getByRole("button", { name: "切换可见" }).click();
    // 轮询间隔是 20ms,这里只给 15ms —— 只有"立刻取一次"能让计数变化。
    await waitFor(
      () => expect(Number(screen.getByTestId("calls").textContent)).toBeGreaterThan(frozen),
      { timeout: 15 },
    );
  });

  it("默认可见 —— Provider 之外的组件行为不变", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const fetcher = vi.fn().mockResolvedValue(1);
    render(
      <QueryClientProvider client={client}>
        <Polled fetcher={fetcher} withRefetchOnVisible={false} />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(fetcher.mock.calls.length).toBeGreaterThan(2));
  });

  it("**切回可见时用的是当前参数,不是离开时的旧闭包**", async () => {
    // `useRefetchOnBecomingVisible` 的依赖数组里只有 `visible`,没有
    // `refetch` —— 看着像典型的过期闭包。它其实是对的:React 每次渲染都会
    // 重建 effect 函数,依赖变化时跑的是**最新那个**。
    //
    // 写成测试是因为这件事不显然:后来的人看到那行 eslint-disable 很可能
    // 会"顺手修好",把 refetch 放进依赖——那样每帧都会重跑这个副作用。
    // 隐藏期间换账户、再切回来,必须请求新账户而不是旧账户。
    const seen: number[] = [];
    function Panel({ accountId }: { accountId: number }) {
      const query = useQuery({
        queryKey: ["acct", accountId],
        queryFn: async () => {
          seen.push(accountId);
          return accountId;
        },
        // **轮询间隔故意设得很长。** 设成几十毫秒的话,断言窗口里恢复的
        // 轮询自己就会打一次请求,这条测试就分不出"切回来立刻取"和
        // "轮询恢复了"——两种情况都会通过。
        ...useVisiblePolling(5000),
      });
      useRefetchOnBecomingVisible(query.refetch);
      return <p>{query.data ?? "—"}</p>;
    }

    function Switcher() {
      const [visible, setVisible] = useState(true);
      const [accountId, setAccountId] = useState(1);
      return (
        <>
          <button type="button" onClick={() => setVisible((v) => !v)}>切换可见</button>
          <button type="button" onClick={() => setAccountId(2)}>换账户</button>
          <PanelVisible visible={visible}>
            <Panel accountId={accountId} />
          </PanelVisible>
        </>
      );
    }

    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    render(
      <QueryClientProvider client={client}>
        <Switcher />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(seen).toContain(1));

    screen.getByRole("button", { name: "切换可见" }).click();   // 隐藏
    await new Promise((r) => setTimeout(r, 80));
    screen.getByRole("button", { name: "换账户" }).click();      // 隐藏期间换账户
    await new Promise((r) => setTimeout(r, 80));

    seen.length = 0;
    screen.getByRole("button", { name: "切换可见" }).click();   // 切回可见
    // 轮询间隔 5000ms,这里只给 250ms —— 只有"立刻取一次"能让它变化。
    await waitFor(() => expect(seen.length).toBeGreaterThan(0), { timeout: 250 });
    expect(seen.every((id) => id === 2)).toBe(true);
  });

  it("**看不见的面板不会被「窗口重新获得焦点」拉起来**", async () => {
    // 这是第一版漏掉的那一半:门控只盖住了 `refetchInterval`,而
    // `refetchOnWindowFocus` 默认是 true(main.tsx 用的是 `new QueryClient()`)。
    // 于是用户 alt-tab 走开再回来,七个面板——包括看不见的六个——的全部
    // 查询一次性重取,"看不见的面板不再轮询"在最常见的交互下不成立。
    //
    // 用默认配置的 QueryClient,与 `src/main.tsx` 一致;换成收紧过的
    // client 就测不出这件事。
    let calls = 0;
    function Hidden() {
      useQuery({
        queryKey: ["focus-hidden"],
        queryFn: async () => {
          calls += 1;
          return 1;
        },
        ...useVisiblePolling(3000),
      });
      return null;
    }
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <PanelVisible visible={false}>
          <Hidden />
        </PanelVisible>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(calls).toBe(1));   // 挂载那一次

    focusManager.setFocused(false);
    focusManager.setFocused(true);
    await new Promise((r) => setTimeout(r, 200));

    expect(calls).toBe(1);
  });

  it("可见的面板仍然在窗口回焦时刷新 —— 那是有用的行为,没被一起关掉", async () => {
    let calls = 0;
    function Shown() {
      useQuery({
        queryKey: ["focus-visible"],
        queryFn: async () => {
          calls += 1;
          return 1;
        },
        ...useVisiblePolling(3000),
      });
      return null;
    }
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <PanelVisible visible>
          <Shown />
        </PanelVisible>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(calls).toBe(1));

    focusManager.setFocused(false);
    focusManager.setFocused(true);
    await waitFor(() => expect(calls).toBeGreaterThan(1));
  });

  it("**enabled 为 false 的查询,切回可见时不该被 refetch 拉起来**", async () => {
    // `refetch()` 是无视 `enabled: false` 的(实测:enabled 为 false 的查询,
    // 切回可见时 queryFn 照样被调了一次)。行情页三个批量查询都是
    // `enabled: instrumentRefs.length > 0`,合约列表为空时(后端挂了、
    // 或者一个还没同步过合约的新库)切到行情页会发出三个 `instruments: []`
    // 的请求 —— 实测后端三个全 422。
    let calls = 0;
    function Disabled() {
      const query = useQuery({
        queryKey: ["disabled-on-visible"],
        queryFn: async () => {
          calls += 1;
          return 1;
        },
        enabled: false,
        ...useVisiblePolling(3000),
      });
      useRefetchOnBecomingVisible(query.refetch, false);
      return null;
    }
    function Harness() {
      const [visible, setVisible] = useState(false);
      return (
        <>
          <button type="button" onClick={() => setVisible(true)}>显示</button>
          <PanelVisible visible={visible}>
            <Disabled />
          </PanelVisible>
        </>
      );
    }
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <Harness />
      </QueryClientProvider>,
    );
    screen.getByRole("button", { name: "显示" }).click();
    await new Promise((r) => setTimeout(r, 250));
    expect(calls).toBe(0);
  });

  it("enabled 为 true 时照常立刻取一次 —— 上一条不能把功能一起关掉", async () => {
    let calls = 0;
    function Enabled() {
      const query = useQuery({
        queryKey: ["enabled-on-visible"],
        queryFn: async () => {
          calls += 1;
          return 1;
        },
        ...useVisiblePolling(5000),
      });
      useRefetchOnBecomingVisible(query.refetch, true);
      return null;
    }
    function Harness() {
      const [visible, setVisible] = useState(true);
      return (
        <>
          <button type="button" onClick={() => setVisible((v) => !v)}>切换</button>
          <PanelVisible visible={visible}>
            <Enabled />
          </PanelVisible>
        </>
      );
    }
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <Harness />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(calls).toBe(1));
    screen.getByRole("button", { name: "切换" }).click();   // 隐藏
    await new Promise((r) => setTimeout(r, 100));
    const frozen = calls;
    screen.getByRole("button", { name: "切换" }).click();   // 切回
    // 轮询 5000ms,这里只给 250ms —— 只有"立刻取一次"能让它变化。
    await waitFor(() => expect(calls).toBeGreaterThan(frozen), { timeout: 250 });
  });
});
