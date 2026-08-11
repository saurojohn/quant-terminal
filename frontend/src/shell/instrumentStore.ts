import { create } from "zustand";

export interface SelectedInstrument {
  exchange: string;
  symbol: string;
}

interface InstrumentSelectionState {
  selected: SelectedInstrument | null;
  select: (exchange: string, symbol: string) => void;
  clear: () => void;
}

/** 全局"当前标的"——顶栏的标的选择器、行情列表的行选中、选股结果的
 * "跳转看盘"都写同一份状态,看盘图表和模拟盘下单面板都读同一份状态,这样
 * "顶栏选中标的后,看盘/模拟盘同步切换"才不需要每对组件之间单独拉一条
 * props 通道。不持久化(不用 persist 中间件)——这是"当前在看哪个合约"
 * 这种会话内瞬时状态,不是"我保存的账户"那种跨会话身份,刷新页面回到
 * 空选择是符合预期的。
 */
export const useInstrumentStore = create<InstrumentSelectionState>()((set) => ({
  selected: null,
  select: (exchange, symbol) => set({ selected: { exchange, symbol } }),
  clear: () => set({ selected: null }),
}));
