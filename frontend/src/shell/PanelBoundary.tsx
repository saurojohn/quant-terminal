import { Component, type ErrorInfo, type ReactNode } from "react";
import "./PanelBoundary.css";

/** 把一个面板的渲染错误挡在它自己里面。
 *
 * **在这之前整个应用连一个错误边界都没有**(`main.tsx` 裸渲染 `<App/>`),
 * 任意一个组件抛异常就是整页白屏。这不是理论问题:本项目里就发生过——
 * 一个字段在旧版后端上是 `undefined`,严格判 `=== null` 没挡住,它漏进格式化
 * 函数,于是**整个终端白掉了,包括紧急停止按钮**。
 *
 * **边界放在每个面板上,而不是应用顶层。** 顶层边界照样会让整页变成一句
 * 错误提示;而这个终端的价值恰恰在于出事时还能用——持仓表崩了,紧急平仓
 * 按钮必须还在那里。
 *
 * 刻意不做自动重试:渲染错误是代码 bug,重试只会再抛一次,把控制台刷满。
 * 给一个"重试"按钮让人自己决定,因为有些错误确实来自一次性的坏数据。
 */
interface Props {
  /** 出错时显示"「{name}」出错了",让人知道是哪一块坏了。 */
  name: string;
  children: ReactNode;
}

interface State {
  error: Error | null;
}

export class PanelBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    // 控制台仍要留下完整堆栈——界面上那句话是给用户的,这条是给排查的人的。
    console.error(`[PanelBoundary] ${this.props.name} 渲染失败`, error, info.componentStack);
  }

  render(): ReactNode {
    const { error } = this.state;
    if (error === null) return this.props.children;

    return (
      <section className="panel-boundary" data-testid="panel-boundary">
        <p className="panel-boundary-title">「{this.props.name}」出错了,其余部分不受影响。</p>
        <p className="panel-boundary-message">{error.message}</p>
        <button type="button" onClick={() => this.setState({ error: null })}>
          重试这一块
        </button>
      </section>
    );
  }
}
