import type { BacktestCreate, SweepCreate } from "./types";
import type { ParamValues } from "./paramFields";

export interface BacktestFormState {
  strategyKey: string;
  strategyParams: ParamValues;
  exchange: string;
  symbols: string[];
  interval: string;
  startDate: string; // yyyy-mm-dd,当作 UTC 零点处理——避免 datetime-local 的
  endDate: string; //   本地时区隐式换算把回测窗口悄悄挪动几个小时
  initialCapital: string;
  leverage: string;
  makerFee: string;
  takerFee: string;
  liquidationFeeRate: string;
  slippageBps: string;
}

export function emptyFormState(): BacktestFormState {
  return {
    strategyKey: "",
    strategyParams: {},
    exchange: "",
    symbols: [],
    interval: "1h",
    startDate: "",
    endDate: "",
    initialCapital: "100000",
    leverage: "1",
    makerFee: "",
    takerFee: "",
    liquidationFeeRate: "0",
    slippageBps: "0",
  };
}

/** 纯校验函数,不碰 DOM——`BacktestForm.test.tsx` 可以直接测,不必每条
 * 规则都通过渲染 + 用户交互去触发。返回空对象即为通过。
 */
export function validateForm(
  state: BacktestFormState,
  paramErrors: Record<string, string>,
): Record<string, string> {
  const errors: Record<string, string> = { ...paramErrors };

  if (state.strategyKey === "") errors.strategyKey = "请选择策略";
  if (state.symbols.length === 0) errors.symbols = "至少选择一个合约";
  if (state.startDate === "") errors.startDate = "必填";
  if (state.endDate === "") errors.endDate = "必填";
  if (state.startDate !== "" && state.endDate !== "" && !(state.startDate < state.endDate)) {
    errors.endDate = "结束日期必须晚于起始日期";
  }

  const capital = Number(state.initialCapital);
  if (state.initialCapital.trim() === "" || !Number.isFinite(capital) || capital <= 0) {
    errors.initialCapital = "必须为正数";
  }

  const leverage = Number(state.leverage);
  if (!Number.isInteger(leverage) || leverage <= 0) {
    errors.leverage = "必须为正整数";
  }

  if (state.makerFee.trim() === "" || !Number.isFinite(Number(state.makerFee))) {
    errors.makerFee = "必填,且必须是数字——手续费不猜默认值(见后端设计说明)";
  }
  if (state.takerFee.trim() === "" || !Number.isFinite(Number(state.takerFee))) {
    errors.takerFee = "必填,且必须是数字";
  }

  return errors;
}

export function buildSweepRequest(
  state: BacktestFormState,
  name: string,
  grid: Record<string, (string | number)[]>,
): SweepCreate {
  // 扫描请求就是普通回测请求外加 name/grid——除了被扫的那几个参数,一次扫描
  // 的其余配置必须完全一致,否则各格之间的差异就不只来自参数了。
  return { ...buildRequest(state), name, grid };
}

export function buildRequest(state: BacktestFormState): BacktestCreate {
  return {
    strategy_key: state.strategyKey,
    strategy_params: state.strategyParams,
    exchange: state.exchange,
    symbols: state.symbols,
    interval: state.interval,
    start: `${state.startDate}T00:00:00Z`,
    end: `${state.endDate}T00:00:00Z`,
    initial_capital: state.initialCapital,
    leverage: Number(state.leverage),
    fee_config: {
      maker_fee: state.makerFee,
      taker_fee: state.takerFee,
      liquidation_fee_rate: state.liquidationFeeRate.trim() === "" ? "0" : state.liquidationFeeRate,
    },
    slippage_config: {
      bps: state.slippageBps.trim() === "" ? "0" : state.slippageBps,
    },
  };
}
