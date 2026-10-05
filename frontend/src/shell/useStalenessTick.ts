import { useEffect, useState } from "react";

/** 每隔 `intervalMs` 触发一次重渲染,`enabled` 为假时不装定时器。
 *
 * **"数据有多旧"是时间的函数,所以它需要一个由时间驱动的重渲染。**
 * 组件默认只在自己的 state/props 变化时重渲染;一个卡住不动的查询恰恰
 * 什么都不变,于是"距上次成功已经一分钟"这个判断永远不会被重新求值。
 * 实测撞上过:健康栏的判据写好了,后端挂了 54 秒仍然显示"ok",因为
 * `App` 根本没有重渲染过。
 */
export function useStalenessTick(enabled: boolean, intervalMs = 5_000): void {
  const [, setTick] = useState(0);
  useEffect(() => {
    if (!enabled) return;
    const id = setInterval(() => setTick((n) => n + 1), intervalMs);
    return () => clearInterval(id);
  }, [enabled, intervalMs]);
}

/** 一个查询在界面上该说什么:加载中、取不到、或者**取不到但下面还在显示旧值**。
 *
 * **第三种是这个组件存在的理由。** 轮询面板此前的写法是
 * `const rows = query.data ?? []`,从不看 `isError`——后端断了、账户 404 了、
 * 网络抖了,面板会**一声不响地继续显示最后一次成功拿到的数字**,和正常状态
 * 长得一模一样。
 *
 * 在交易终端里这不是小事:`PositionsTable` 的注释明写着强平价与未实现盈亏要
 * "随行情实时更新",而它们恰恰是最容易悄悄冻结的两个数。一个看起来正常、
 * 实际是几小时前的强平价,比一个空面板危险得多——空面板至少会让人去查为什么。
 *
 * `dataUpdatedAt` 是 React Query 记录的**最后一次成功**时刻,所以能如实说出
 * 数据有多旧,而不是只给一句"出错了"。
 *
 * ## 为什么不能只看 `isError`
 *
 * **实测:把后端 kill 掉两分钟,查询的状态是 `status: "pending"` +
 * `fetchStatus: "paused"`,`isError` 始终是假的**,而控制台里全是
 * `ERR_CONNECTION_REFUSED`。React Query 的 `onlineManager` 判定浏览器离线之后
 * 会把重试挂起,`status` 压根到不了 `error`(试过把 `networkMode` 设成
 * `"always"`,`q.options.networkMode` 确实变了,但仍然 paused——所以那条路
 * 没走通,也就没留在代码里)。
 *
 * 代码库里散落的 `retry: false` 就是在逐个绕开这条路径(见 `PaperPanel` 的
 * 那段注释),只有带了它的查询才会真的进 `error`。
 *
 * 所以这里**不去依赖库怎么给失败归类**,而是直接问"现在还在正常刷新吗":
 * `isError`(失败了)或 `fetchStatus === "paused"`(冻住了、且不会自己重试)
 * ——两者对用户是同一件事:屏幕上的数字不再是当前值。
 */
