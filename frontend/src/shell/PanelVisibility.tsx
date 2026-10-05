import type { ReactNode } from "react";
import { PanelVisibleContext } from "./usePanelVisibility";

/** 包住一个面板,声明它当前可不可见。
 *
 * **面板是常驻挂载的**(Task 31:切标签页不能丢表单草稿),所以看不见的
 * 六个面板照样在跑各自的轮询。实测:浏览器停在「行情」标签页上,后端
 * 60 秒收到 83 个请求,**其中 100% 来自看不见的模拟盘面板**。
 */
export function PanelVisible({ visible, children }: { visible: boolean; children: ReactNode }) {
  return <PanelVisibleContext.Provider value={visible}>{children}</PanelVisibleContext.Provider>;
}
