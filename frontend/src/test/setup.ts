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
