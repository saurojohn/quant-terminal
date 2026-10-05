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
  /** 冲击成本系数(bps)。空串按 0 处理 = 关闭,滑点与下单量无关。 */
  impactBps: string;
  /** 限价单最多挂住几根 bar 等成交。空串按 0 处理(不成交即撤)。 */
  limitRestingBars: string;
  /** 挂单要穿过挂单价才算成交。默认 false = 触及即成交(与此前一致)。 */
  fillRequiresTradeThrough: boolean;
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
    slippageBps: "",
    impactBps: "0",
    limitRestingBars: "0",
    fillRequiresTradeThrough: false,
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

  // **滑点此前是回测表单里唯一不校验的执行成本字段**:预填 "0"、无 placeholder、
  // 无校验。而 0 不是一个中性的默认值,它是"假设每笔都按理想价成交"这个
  // 相当强的假设——换手越高的策略,回测收益因此偏高得越多。
  // 现在要求显式填写(可以填 0,但那必须是一次决定,不是一个没人看见的默认)。
  const resting = Number(state.limitRestingBars);
  if (!Number.isInteger(resting) || resting < 0 || resting > 100) {
    errors.limitRestingBars = "必须是 0 到 100 之间的整数";
  }

  const slippage = Number(state.slippageBps);
  if (state.slippageBps.trim() === "" || !Number.isFinite(slippage)) {
    errors.slippageBps = "必填,且必须是数字(填 0 表示假设零滑点)";
  } else if (slippage < 0) {
    // 负滑点 = 每笔都成交在比预期更好的价格上,那不是保守估计,是白送。
    errors.slippageBps = "不能为负——负滑点意味着每笔都成交在更好的价格上";
  }

  if (state.impactBps.trim() !== "") {
    const impact = Number(state.impactBps);
    if (!Number.isFinite(impact) || impact < 0) {
      errors.impactBps = "必须是不小于 0 的数字(0 = 不建模冲击成本)";
    }
  }

  return errors;
}

export function buildSweepRequest(
  state: BacktestFormState,
  name: string,
  grid: Record<string, (string | number)[]>,
  costGrid: Record<string, string[]> = {},
  windowCount = 1,
): SweepCreate {
  // 扫描请求就是普通回测请求外加 name/grid/cost_grid/window_count——除了被扫
  // 的那几个轴,一次扫描的其余配置必须完全一致,否则各格之间的差异就不只
  // 来自被扫的东西了。
  return {
    ...buildRequest(state),
    name,
    grid,
    cost_grid: costGrid,
    window_count: windowCount,
  };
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
      limit_resting_bars: Number(state.limitRestingBars || 0),
      bps: state.slippageBps,
      impact_bps_at_full_bar: state.impactBps.trim() === "" ? "0" : state.impactBps,
      fill_requires_trade_through: state.fillRequiresTradeThrough,
    },
  };
}
