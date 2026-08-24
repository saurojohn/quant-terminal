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

/** 面板可见时才轮询的整套查询选项。
 *
 * **返回整个选项对象而不是单个间隔,是被一次真实的疏漏逼出来的。** 第一版
 * 只导出了 `useVisibleRefetchInterval`,于是门控只盖住了 `refetchInterval`
 * ——而 `refetchOnWindowFocus` 默认是 `true`(`src/main.tsx` 用的是
 * `new QueryClient()`,全默认)。结果是:用户 alt-tab 走开再回来,**七个
 * 面板(包括看不见的六个)的全部查询一次性重取**,"看不见的面板不再轮询"
 * 在最常见的交互下根本不成立。把三个字段绑在一起返回,就没法只改一个。
 *
 * `refetchIntervalInBackground` 恒为 `true`,**和面板可见性是正交的**:
 * 它管的是"浏览器标签页切到后台",这里管的是"应用内切到了别的面板"。
 * 前者被去掉过一次又加回来(见 `BacktestForm.test.tsx` 里那条真机验证
 * 的注释),不要顺手一起动。
 */
export function useVisiblePolling(pollMs: number): {
  refetchInterval: number | false;
  refetchIntervalInBackground: boolean;
  refetchOnWindowFocus: boolean;
} {
  const visible = usePanelVisible();
  return {
    refetchInterval: visible ? pollMs : false,
    refetchIntervalInBackground: true,
    refetchOnWindowFocus: visible,
  };
}

/** 面板从看不见变回看得见时,立刻取一次数。
 *
 * `enabled` 要跟着查询自己的 `enabled` 传进来:**`refetch()` 是无视
 * `enabled: false` 的**(实测:一个 `enabled: false` 的查询,切回可见时
 * queryFn 照样被调用了一次)。行情页三个批量查询都是
 * `enabled: instrumentRefs.length > 0`,合约列表为空时(后端挂了、或者
 * 一个还没同步过合约的新库)切到行情页会发出三个 `instruments: []` 的
 * 请求,后端三个全 422。
 *
 * **少了这一步,停轮询就是一个 bug 而不是优化**:切回来时看到的是离开
 * 之前的旧数字,要等一整个轮询周期才更新——持仓/挂单这种页面上,停留
 * 五分钟再切回来看到五分钟前的仓位是危险的。而且 `QueryStatus` 的陈旧
 * 判据(距上次成功刷新的时长)会立刻把它标成"已停止更新"。
 */
export function useRefetchOnBecomingVisible(refetch: () => void, enabled = true): void {
  const visible = usePanelVisible();
  const previous = useRef(visible);
  const enabledRef = useRef(enabled);
  enabledRef.current = enabled;
  useEffect(() => {
    if (visible && !previous.current && enabledRef.current) refetch();
    previous.current = visible;
    // refetch 每次渲染都是新引用,放进依赖会让这个副作用每帧都跑。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [visible]);
}

/** 这个面板最近一次变得可见是什么时候(epoch 毫秒)。一直可见就是挂载时刻。
 *
 * 给"陈旧判据"用:`QueryStatus` 的 `staleAfterMs` 含义是"已经有这么久没
 * 成功刷新过了",而面板隐藏期间**本来就不刷新**——拿绝对时间去判,每次
 * 切回一个停留超过 `staleAfterMs` 的面板都会先闪一条"已停止更新、下面
 * 显示的不是当前值"的红色告警。那是一个必然发生的良性操作,让这个本来
 * 用来指示"后端断了"的信号变得没人再当真。
 *
 * 从"变得可见"开始计时之后,判据回到它本来的意思:**在我们确实应该在
 * 轮询的这段时间里**,有没有刷新成功过。
 */
export function usePanelVisibleSince(): number {
  const visible = usePanelVisible();
  // **初值 0,不是 `Date.now()`。** 只有"从隐藏变回可见"这个**跳变**才
  // 重新计时;一直没被隐藏过的面板(以及 Provider 之外的组件)从来没有
  // 停过轮询,它的"已轮询时长"就该是从头算起,行为与这套机制加入之前
  // 完全一致。初值取当前时刻的话,连"页面刚打开就一直可见"的面板都会
  // 被当成刚恢复,陈旧告警在头 `staleAfterMs` 内被整个屏蔽掉。
  const since = useRef(0);
  const previous = useRef(visible);
  if (visible && !previous.current) since.current = Date.now();
  previous.current = visible;
  return since.current;
}
