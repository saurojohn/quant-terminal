import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { PanelVisible } from "./PanelVisibility";
import { useRefetchOnBecomingVisible, useVisibleRefetchInterval } from "./usePanelVisibility";

function Polled({ fetcher, withRefetchOnVisible }: { fetcher: () => Promise<number>; withRefetchOnVisible: boolean }) {
  const query = useQuery({
    queryKey: ["polled"],
    queryFn: fetcher,
    refetchInterval: useVisibleRefetchInterval(20),
    refetchIntervalInBackground: true,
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
});
