import { createContext, useContext, useEffect, useRef } from "react";

/** 当前这个面板在不在用户眼前。
 *
 * **默认 `true`。** 在 Provider 之外用到的组件(单测、以及任何不属于七个
 * 面板之一的东西)行为与这套机制加入之前完全一致——不可见才是需要显式
 * 声明的那一侧。
 */
export const PanelVisibleContext = createContext(true);

export function usePanelVisible(): boolean {
  return useContext(PanelVisibleContext);
}

/** 轮询间隔:面板可见时是 `pollMs`,不可见时停掉。
 *
 * `refetchIntervalInBackground` 仍然是 `true`,**这两件事是正交的**:
 * 它管的是"浏览器标签页切到后台",这里管的是"应用内切到了别的面板"。
 * 前者被去掉过一次又加回来(见 `BacktestForm.test.tsx` 里那条真机验证
 * 的注释),不要顺手一起动。
 */
export function useVisibleRefetchInterval(pollMs: number): number | false {
  return usePanelVisible() ? pollMs : false;
}

/** 面板从看不见变回看得见时,立刻取一次数。
 *
 * **少了这一步,停轮询就是一个 bug 而不是优化**:切回来时看到的是离开
 * 之前的旧数字,要等一整个轮询周期才更新——持仓/挂单这种页面上,停留
 * 五分钟再切回来看到五分钟前的仓位是危险的。而且 `QueryStatus` 的陈旧
 * 判据(距上次成功刷新的时长)会立刻把它标成"已停止更新"。
 */
export function useRefetchOnBecomingVisible(refetch: () => void): void {
  const visible = usePanelVisible();
  const previous = useRef(visible);
  useEffect(() => {
    if (visible && !previous.current) refetch();
    previous.current = visible;
    // refetch 每次渲染都是新引用,放进依赖会让这个副作用每帧都跑。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [visible]);
}
