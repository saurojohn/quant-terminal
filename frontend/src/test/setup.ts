import "@testing-library/jest-dom/vitest";

// jsdom 不实现 matchMedia——`LineChart`(factor/screener 等结果页用它画曲线)
// 底层的 lightweight-charts/fancy-canvas 会在挂载时读它探测像素比,不 mock
// 就是一堆 unhandled rejection 噪音(不影响断言本身,但会污染每次跑测试的
// 输出)。返回值只要形状对就行,这里没有任何测试真的依赖响应式媒体查询。
if (typeof window !== "undefined" && !window.matchMedia) {
  window.matchMedia = (query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  });
}

// 同一个坑的第二半:jsdom 也不实现 `HTMLCanvasElement.getContext()`,
// 默认返回 null。lightweight-charts 拿到 null 后在 `ensureNotNull` 里抛
// `Error: Value is null`,而这个异常发生在它自己的 requestAnimationFrame
// 回调里——**不属于任何一个测试**,断言全部照常通过,但 vitest 会把它记成
// unhandled error 并以退出码 1 结束。表现就是"335 个测试全绿,退出码却是 1",
// 接了 CI 之后这会让流水线从第一天起就是红的。
//
// 装 `canvas` npm 包也能解决,但那是个需要编译的原生依赖,在 CI 里又慢又
// 容易出问题;这些测试没有一个真的断言画出来的像素,要的只是"图表组件能
// 挂载、不炸",所以给一个形状正确的假 2D context 就够了。
if (typeof HTMLCanvasElement !== "undefined") {
  const noop = () => {};
  HTMLCanvasElement.prototype.getContext = ((): unknown => ({
    canvas: document.createElement("canvas"),
    // lightweight-charts measure 文字宽度用它算价格轴宽度——返回 0 会让
    // 布局算出退化的尺寸但不会抛异常,给个非零常数更接近真实行为。
    measureText: (text: string) => ({ width: text.length * 6 }),
    createLinearGradient: () => ({ addColorStop: noop }),
    getImageData: () => ({ data: new Uint8ClampedArray(4) }),
    save: noop, restore: noop, beginPath: noop, closePath: noop,
    moveTo: noop, lineTo: noop, arc: noop, rect: noop,
    fill: noop, stroke: noop, clip: noop,
    fillRect: noop, clearRect: noop, strokeRect: noop,
    fillText: noop, strokeText: noop,
    translate: noop, scale: noop, rotate: noop, setTransform: noop, transform: noop,
    setLineDash: noop, getLineDash: () => [],
    drawImage: noop, putImageData: noop, createImageData: () => ({ data: new Uint8ClampedArray(4) }),
  })) as typeof HTMLCanvasElement.prototype.getContext;
}

// **测试套件必须是封闭的:任何测试都不该真的开一条 WebSocket 出去。**
// 不 stub 的话,挂载了 `useMarketSocket`/`usePaperAccountSocket` 的组件测试
// 会真的去连 `ws://localhost:8010`——本地开着 dev backend 时它甚至**连得上**,
// 于是 Node 22 内置的 undici WebSocket 在连接建立回调里派发 Event,撞上
// jsdom 自己那套 Event 实现,抛 `TypeError: The "event" argument must be an
// instance of Event`。这个异常发生在 rAF/microtask 里,不属于任何一个测试:
// 断言全绿,vitest 却以退出码 1 结束(接了 CI 之后就是"335 个测试全过但
// 流水线是红的")。
//
// 更根本的问题是"测试结果取决于本机有没有开着后端"——这本身就不该发生。
// 这里给一个立刻进入 OPEN、什么也不做的替身;需要断言 WS 行为的测试各自
// 用 `vi.stubGlobal("WebSocket", ...)` 覆盖它(`MarketList.test.tsx` 就是
// 这么做的),局部 stub 优先级高于这个全局兜底。
class InertWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;

  readyState = InertWebSocket.OPEN;
  onopen: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  url: string;

  // 不用构造函数参数属性(`constructor(readonly url: string)`)——本项目的
  // tsconfig 开了 `erasableSyntaxOnly`,那个语法不是纯类型、不能被直接擦除。
  constructor(url: string) {
    this.url = url;
  }

  send(): void {}
  close(): void {
    this.readyState = InertWebSocket.CLOSED;
  }
  addEventListener(): void {}
  removeEventListener(): void {}
}

globalThis.WebSocket = InertWebSocket as unknown as typeof WebSocket;
