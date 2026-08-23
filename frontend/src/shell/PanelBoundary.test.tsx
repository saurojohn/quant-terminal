import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { PanelBoundary } from "./PanelBoundary";

function Boom({ throwing = true }: { throwing?: boolean }) {
  if (throwing) throw new Error("Cannot read properties of undefined");
  return <p>面板内容</p>;
}

beforeEach(() => {
  // React 会把边界捕获的错误再往 console.error 打一遍;测试里这是预期的,
  // 不静默的话输出全是红字,真正的失败反而看不见。
  vi.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => vi.restoreAllMocks());

describe("<PanelBoundary />", () => {
  it("正常时原样渲染子组件", () => {
    render(
      <PanelBoundary name="持仓">
        <Boom throwing={false} />
      </PanelBoundary>,
    );
    expect(screen.getByText("面板内容")).toBeInTheDocument();
  });

  it("子组件抛异常时显示是哪一块坏了,而不是整页白屏", () => {
    // 本项目里真实发生过:一个字段在旧版后端上是 undefined,严格判 === null
    // 没挡住,漏进格式化函数,整个终端白掉了——包括紧急停止按钮。
    render(
      <PanelBoundary name="持仓">
        <Boom />
      </PanelBoundary>,
    );
    expect(screen.getByTestId("panel-boundary")).toHaveTextContent("「持仓」出错了");
    expect(screen.getByText(/Cannot read properties of undefined/)).toBeInTheDocument();
  });

  it("**一个面板崩了不影响旁边的面板**", () => {
    // 边界放在每个面板上而不是应用顶层,理由就在这里:顶层边界照样会让
    // 整页变成一句错误提示,而这个终端的价值恰恰在于出事时还能用。
    render(
      <div>
        <PanelBoundary name="持仓">
          <Boom />
        </PanelBoundary>
        <PanelBoundary name="紧急操作">
          <button type="button">平掉本账户全部持仓</button>
        </PanelBoundary>
      </div>,
    );
    expect(screen.getByTestId("panel-boundary")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "平掉本账户全部持仓" })).toBeInTheDocument();
  });

  it("堆栈仍然进控制台——界面上那句话是给用户的,堆栈是给排查的人的", () => {
    render(
      <PanelBoundary name="持仓">
        <Boom />
      </PanelBoundary>,
    );
    const logged = (console.error as unknown as { mock: { calls: unknown[][] } }).mock.calls;
    expect(logged.some((args) => String(args[0]).includes("[PanelBoundary]"))).toBe(true);
  });

  it("重试按钮能让恢复正常的子组件重新渲染", () => {
    function Toggle() {
      const [broken, setBroken] = useState(true);
      return (
        <>
          <button type="button" onClick={() => setBroken(false)}>
            修好它
          </button>
          <PanelBoundary name="持仓">
            <Boom throwing={broken} />
          </PanelBoundary>
        </>
      );
    }
    render(<Toggle />);
    expect(screen.getByTestId("panel-boundary")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "修好它" }));
    fireEvent.click(screen.getByRole("button", { name: "重试这一块" }));

    expect(screen.getByText("面板内容")).toBeInTheDocument();
  });
});
