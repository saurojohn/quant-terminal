import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryStatus } from "./QueryStatus";
import { PanelVisible } from "./PanelVisibility";

function q(overrides: Record<string, unknown>) {
  return {
    isLoading: false,
    isError: false,
    error: null,
    dataUpdatedAt: Date.now(),
    fetchStatus: "idle",
    ...overrides,
  } as never;
}

describe("<QueryStatus />", () => {
  it("正常时什么都不渲染", () => {
    const { container } = render(<QueryStatus query={q({ data: [] })} noun="持仓" />);
    expect(container).toBeEmptyDOMElement();
  });

  it("加载中说加载中", () => {
    render(<QueryStatus query={q({ isLoading: true })} noun="持仓" />);
    expect(screen.getByText("加载中…")).toBeInTheDocument();
  });

  it("没有旧数据时直接说取不到", () => {
    render(
      <QueryStatus
        query={q({ isError: true, error: new Error("网络断了"), data: undefined })}
        noun="持仓"
      />,
    );
    expect(screen.getByTestId("query-error")).toHaveTextContent("无法加载持仓:网络断了");
    expect(screen.queryByTestId("query-stale")).not.toBeInTheDocument();
  });

  it("**有旧数据时必须说清楚下面显示的不是当前值**", () => {
    // 这是整个组件存在的理由:此前面板会一声不响地继续显示最后一次成功
    // 拿到的数字,和正常状态长得一模一样。
    render(
      <QueryStatus
        query={q({ isError: true, error: new Error("后端 503"), data: [{ symbol: "BTC" }] })}
        noun="持仓"
      />,
    );
    const stale = screen.getByTestId("query-stale");
    expect(stale).toHaveTextContent("已停止更新");
    expect(stale).toHaveTextContent("不是当前值");
    expect(screen.queryByTestId("query-error")).not.toBeInTheDocument();
  });

  it("说出数据有多旧,而不是只给一句「出错了」", () => {
    // 「3 分钟前」和「3 小时前」对要不要照着它下单是完全不同的信息。
    vi.spyOn(Date, "now").mockReturnValue(1_000_000_000);
    render(
      <QueryStatus
        query={q({
          isError: true,
          error: new Error("x"),
          data: [1],
          dataUpdatedAt: 1_000_000_000 - 180_000,
        })}
        noun="持仓"
      />,
    );
    expect(screen.getByTestId("query-stale")).toHaveTextContent("3 分钟前");
    vi.restoreAllMocks();
  });

  it("秒级与小时级各自读得懂", () => {
    vi.spyOn(Date, "now").mockReturnValue(1_000_000_000);
    const { rerender } = render(
      <QueryStatus
        query={q({ isError: true, error: new Error("x"), data: [1], dataUpdatedAt: 1_000_000_000 - 5_000 })}
        noun="持仓"
      />,
    );
    expect(screen.getByTestId("query-stale")).toHaveTextContent("5 秒前");

    rerender(
      <QueryStatus
        query={q({ isError: true, error: new Error("x"), data: [1], dataUpdatedAt: 1_000_000_000 - 7_200_000 })}
        noun="持仓"
      />,
    );
    expect(screen.getByTestId("query-stale")).toHaveTextContent("2 小时前");
    vi.restoreAllMocks();
  });

  it("空数组也算「有旧数据」——它和 undefined 不是一回事", () => {
    // `data: []` 表示"上次成功查到的结果就是空",而 `undefined` 表示"从来
    // 没查到过"。前者要报陈旧,后者要报取不到。
    render(
      <QueryStatus query={q({ isError: true, error: new Error("x"), data: [] })} noun="持仓" />,
    );
    expect(screen.getByTestId("query-stale")).toBeInTheDocument();
  });

  it("**paused 与 error 一视同仁**——库怎么归类不重要,数字停更就得说", () => {
    // 实测:后端 kill 掉两分钟,状态是 pending + paused,`isError` 始终为假,
    // 而控制台里全是 ERR_CONNECTION_REFUSED。只看 isError 会一声不响。
    render(
      <QueryStatus
        query={q({ fetchStatus: "paused", error: null, data: [{ symbol: "BTC" }] })}
        noun="持仓"
      />,
    );
    expect(screen.getByTestId("query-stale")).toHaveTextContent("已停止更新");
    expect(screen.getByTestId("query-stale")).toHaveTextContent("连接不上后端");
  });

  it("paused 且从没拿到过数据时,说取不到而不是一直「加载中」", () => {
    render(
      <QueryStatus
        query={q({ isLoading: true, fetchStatus: "paused", error: null, data: undefined })}
        noun="持仓"
      />,
    );
    expect(screen.getByTestId("query-error")).toBeInTheDocument();
    expect(screen.queryByText("加载中…")).not.toBeInTheDocument();
  });

  it("**只看库的状态标志不够**——很久没成功刷新过本身就是停更", () => {
    // 实测:同一次后端宕机,持仓查询停在 paused、账户查询进了 error,而
    // 健康查询在 fetching 与 idle 之间循环,两个标志都不为真,状态栏因此
    // 一直显示"后端状态: ok"。
    vi.spyOn(Date, "now").mockReturnValue(1_000_000_000);
    render(
      <QueryStatus
        query={q({ fetchStatus: "fetching", data: [1], dataUpdatedAt: 1_000_000_000 - 60_000 })}
        noun="持仓"
        staleAfterMs={10_000}
      />,
    );
    expect(screen.getByTestId("query-stale")).toHaveTextContent("已停止更新");
    vi.restoreAllMocks();
  });

  it("刚刷新过就不报停更", () => {
    vi.spyOn(Date, "now").mockReturnValue(1_000_000_000);
    const { container } = render(
      <QueryStatus
        query={q({ data: [1], dataUpdatedAt: 1_000_000_000 - 2_000 })}
        noun="持仓"
        staleAfterMs={10_000}
      />,
    );
    expect(container).toBeEmptyDOMElement();
    vi.restoreAllMocks();
  });

  it("错误对象缺失时不崩", () => {
    render(<QueryStatus query={q({ isError: true, error: null, data: undefined })} noun="持仓" />);
    expect(screen.getByTestId("query-error")).toHaveTextContent("刷新已停止");
  });

  it("**面板刚从隐藏切回来时不报陈旧** —— 那段时间本来就没在轮询", () => {
    // 停轮询之后这条判据会必然误报:切到别的面板待够 `staleAfterMs`,
    // 再切回来,在第一次 refetch 返回之前 `dataUpdatedAt` 还是离开前那一刻,
    // 于是画出一条红色的「持仓已停止更新……下面显示的不是当前值」。
    // 那是一个必然发生的良性操作,几次之后这个本来指示"后端断了"的信号
    // 就没人当真了。
    vi.spyOn(Date, "now").mockReturnValue(1_000_000_000);
    const { container } = render(
      <PanelVisible visible={false}>
        <QueryStatus
          query={q({ data: [1], dataUpdatedAt: 1_000_000_000 - 60_000 })}
          noun="持仓"
          staleAfterMs={10_000}
        />
      </PanelVisible>,
    );
    // 隐藏时不报
    expect(container).toBeEmptyDOMElement();
    vi.restoreAllMocks();
  });

  it("切回来之后确实开始轮询了,再久不刷新仍然要报", () => {
    // 上一条不能演变成"永远不报"。面板可见、而且已经可见了足够久,
    // 陈旧告警必须照常出现。
    vi.spyOn(Date, "now").mockReturnValue(1_000_000_000);
    render(
      <PanelVisible visible>
        <QueryStatus
          query={q({ data: [1], dataUpdatedAt: 1_000_000_000 - 60_000 })}
          noun="持仓"
          staleAfterMs={10_000}
        />
      </PanelVisible>,
    );
    expect(screen.getByTestId("query-stale")).toHaveTextContent("已停止更新");
    vi.restoreAllMocks();
  });
});
