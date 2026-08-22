import { useCallback, useEffect, useState } from "react";
import { formatRoute, parseRoute, shouldPushHistory, type Route } from "./route";

/** 把 `location.hash` 接成 React 状态。
 *
 * **URL 是唯一事实来源**,不是"顺便同步一份"。前后退、手动改地址栏、别人
 * 发来的链接,三者走的是同一条路径——`hashchange` 事件 → 重新解析 → 渲染。
 * 反过来在应用里导航时写回 hash,写回这一步又会触发同一个事件,于是两个
 * 方向汇合成一条,不存在"哪份状态更新"这种问题。
 *
 * 参数变化用 `replaceState`,模块切换才 `pushState`——理由见
 * `route.ts::shouldPushHistory`。
 */
export function useRoute(): [Route, (next: Partial<Route>) => void] {
  const [route, setRoute] = useState<Route>(() => parseRoute(window.location.hash));

  useEffect(() => {
    const onChange = () => setRoute(parseRoute(window.location.hash));
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);

  const navigate = useCallback((patch: Partial<Route>) => {
    // 从 `location.hash` 而不是闭包里的 `route` 读当前值:这个回调会被存进
    // 各个子组件的 props,闭包里那份可能是好几次导航之前的。
    const current = parseRoute(window.location.hash);
    const next = { ...current, ...patch };
    const hash = formatRoute(next);
    if (hash === window.location.hash) return;

    if (shouldPushHistory(current, next)) {
      window.location.hash = hash;
    } else {
      // `replaceState` 不触发 hashchange,所以要自己更新一次状态。
      window.history.replaceState(null, "", hash);
      setRoute(next);
    }
  }, []);

  // 首次进入时 hash 是空的——补一个规范形式,这样地址栏里就有一个可以
  // 直接复制的链接,而不是一个光秃秃的域名。
  useEffect(() => {
    if (window.location.hash === "") {
      window.history.replaceState(null, "", formatRoute(parseRoute("")));
    }
  }, []);

  return [route, navigate];
}
