import type { AutoTradeConfigIn, AutoTradeConfigOut } from "./types";

export interface AutoTradeFormState {
  modelId: number | null;
  universeId: number | null;
  enabled: boolean;
  topN: number;
  allowShort: boolean;
  leverageCap: string;
  interval: string;
  minRebalanceIntervalMinutes: number;
  marginBuffer: string;
  minWeightChange: string;
  /** 最低分门槛,空串表示关闭。 */
  minScore: string;
  /** 挂单调仓的偏移基点,空串 = 走市价单。 */
  makerOffsetBps: string;
  maxNotionalPerTick: string;
  /** 单个标的的加仓最多占该标的一根 bar 典型成交额的比例(0.1 = 10%)。
   *  空串 = 不限制。**与 `maxNotionalPerTick` 不是一回事**:那个管一轮
   *  动多少钱,这个管单个市场吃不吃得下。 */
  maxBarParticipation: string;
  maxDrawdownPct: string;
  maxDailyLossPct: string;
  /** 空字符串 = 未设置(`buildAutoTradeConfigIn` 转成 `null`)——模拟盘
   * 账户允许留空,实盘账户 `enabled=true` 时后端会拒绝,见
   * `validateAutoTradeForm` 的 `isLive` 分支。 */
}

export function emptyAutoTradeFormState(): AutoTradeFormState {
  return {
    modelId: null,
    universeId: null,
    // 默认关闭——与后端 `AutoTradeConfigIn.enabled` 默认值同一个理由,
    // 首次配置不该顺手就开始自动下单。
    enabled: false,
    topN: 3,
    allowShort: false,
    leverageCap: "1",
    interval: "1h",
    minRebalanceIntervalMinutes: 60,
    marginBuffer: "0.10",
    minWeightChange: "0.005",
    minScore: "",
    makerOffsetBps: "",
    maxNotionalPerTick: "",
    maxBarParticipation: "",
    maxDrawdownPct: "",
    maxDailyLossPct: "",
  };
}

export function stateFromConfig(config: AutoTradeConfigOut): AutoTradeFormState {
  return {
    modelId: config.model_id,
    universeId: config.universe_id,
    enabled: config.enabled,
    topN: config.top_n,
    allowShort: config.allow_short,
    leverageCap: config.leverage_cap,
    interval: config.interval,
    minRebalanceIntervalMinutes: config.min_rebalance_interval_minutes,
    marginBuffer: config.margin_buffer,
    minWeightChange: config.min_weight_change,
    minScore: config.min_score ?? "",
    makerOffsetBps: config.maker_offset_bps ?? "",
    maxNotionalPerTick: config.max_notional_per_tick ?? "",
    maxBarParticipation: config.max_bar_participation ?? "",
    maxDrawdownPct: config.max_drawdown_pct ?? "",
    maxDailyLossPct: config.max_daily_loss_pct ?? "",
  };
}

export function validateAutoTradeForm(
  state: AutoTradeFormState,
  { isLive = false }: { isLive?: boolean } = {},
): Record<string, string> {
  const errors: Record<string, string> = {};

  if (state.modelId === null) errors.modelId = "请选择一个已训练完成的模型";
  if (state.universeId === null) errors.universeId = "请选择一个标的池";
  if (!Number.isInteger(state.topN) || state.topN <= 0) errors.topN = "必须为正整数";
  if (!Number.isInteger(state.minRebalanceIntervalMinutes) || state.minRebalanceIntervalMinutes <= 0) {
    errors.minRebalanceIntervalMinutes = "必须为正整数";
  }

  const leverage = Number(state.leverageCap);
  if (!Number.isFinite(leverage) || leverage <= 0) errors.leverageCap = "必须为正数";

  const marginBuffer = Number(state.marginBuffer);
  if (!Number.isFinite(marginBuffer) || marginBuffer < 0 || marginBuffer >= 1) {
    errors.marginBuffer = "必须在 [0, 1) 之间";
  }

  const minWeightChange = Number(state.minWeightChange);
  if (!Number.isFinite(minWeightChange) || minWeightChange < 0 || minWeightChange >= 1) {
    errors.minWeightChange = "必须在 [0, 1) 之间";
  }

  // 留空 = 关闭门槛,是合法配置。**不校验上下界**:打分是模型的原始输出,
  // 尺度随算法和特征而变(实测在 1e-3 量级,换个目标变量就可能是 1e-1),
  // 任何写死的范围都会在某个合理配置上误伤。负门槛也合法——"只要不是太差
  // 就做"是一个真实的策略立场。只挡"根本不是数字"。
  if (state.minScore.trim() !== "" && !Number.isFinite(Number(state.minScore))) {
    errors.minScore = "必须是数字,留空表示不设门槛";
  }

  // 留空 = 走市价单。上界 1000bp(10%)挡的是单位搞错:想表达「0.05%」的人
  // 写成 0.0005 只是激进(半个基点),写成 5000 则是挂到 50% 之外、永远不会
  // 成交——那是这一轮静默地什么都不做,几天后才发现策略没在交易。
  if (state.makerOffsetBps.trim() !== "") {
    const bps = Number(state.makerOffsetBps);
    if (!Number.isFinite(bps) || bps < 0 || bps > 1000) {
      errors.makerOffsetBps = "必须在 0 到 1000 基点之间,留空表示走市价单";
    }
  }

  // 实盘账户开启自动调仓必须设置这个安全阀——与后端 `app/api/auto_
  // trade.py::upsert_auto_trade_config` 的同一条校验对齐,前端先挡一次
  // 是为了不让用户点了保存才在响应里看到 422。模拟盘账户/还没开启的草稿
  // 配置不受这条限制。
  if (isLive && state.enabled) {
    if (state.maxNotionalPerTick.trim() === "") {
      errors.maxNotionalPerTick = "实盘账户开启自动调仓必须设置这个安全阀";
    } else {
      const notional = Number(state.maxNotionalPerTick);
      if (!Number.isFinite(notional) || notional <= 0) errors.maxNotionalPerTick = "必须为正数";
    }

    // **这两条是唯一会因为"在亏钱"而停手的安全阀。** 另外几条约束的都是
    // "单次调仓能做多大动作",没有一条读取盈亏——少了它们,一个持续给出
    // 错误方向的模型可以每小时亏一轮、连亏几十轮,全程零异常零告警。
    for (const [key, label] of [
      ["maxDrawdownPct", "回撤上限"],
      ["maxDailyLossPct", "日亏上限"],
    ] as const) {
      const raw = state[key].trim();
      if (raw === "") {
        errors[key] = `实盘账户开启自动调仓必须设置${label}`;
        continue;
      }
      const value = Number(raw);
      // 上界排除 1:100% 的"上限"等于没有上限,填了会给人一种配了风控的
      // 错觉。下界排除 0:0 意味着跌 0% 就熔断,任何账户都会立刻停。
      if (!Number.isFinite(value) || value <= 0 || value >= 1) {
        errors[key] = "必须是 0 到 1 之间的小数(0.15 = 15%)";
      }
    }
  }

  // 流动性闸对模拟盘和实盘都可选,所以**不放在上面那个 isLive 块里**:
  // 它约束的是"下单相对市场深度",模拟盘上开着也有意义(能提前看出策略在
  // 哪些标的上会撞墙)。只在填了的时候校验。
  if (state.maxBarParticipation.trim() !== "") {
    const participation = Number(state.maxBarParticipation);
    if (!Number.isFinite(participation) || participation <= 0) {
      errors.maxBarParticipation = "必须为正数(比例,0.1 = 10%)";
    } else if (participation > 10) {
      errors.maxBarParticipation = "上限 10(=1000%)。注意这里填的是比例不是百分数";
    }
  }

  return errors;
}

export function buildAutoTradeConfigIn(state: AutoTradeFormState): AutoTradeConfigIn {
  return {
    model_id: state.modelId as number,
    universe_id: state.universeId as number,
    enabled: state.enabled,
    top_n: state.topN,
    allow_short: state.allowShort,
    leverage_cap: state.leverageCap,
    interval: state.interval,
    min_rebalance_interval_minutes: state.minRebalanceIntervalMinutes,
    margin_buffer: state.marginBuffer,
    min_weight_change: state.minWeightChange,
    min_score: state.minScore.trim() === "" ? null : state.minScore,
    maker_offset_bps: state.makerOffsetBps.trim() === "" ? null : state.makerOffsetBps,
    max_notional_per_tick: state.maxNotionalPerTick.trim() === "" ? null : state.maxNotionalPerTick,
    max_bar_participation:
      state.maxBarParticipation.trim() === "" ? null : state.maxBarParticipation,
    max_drawdown_pct: state.maxDrawdownPct.trim() === "" ? null : state.maxDrawdownPct,
    max_daily_loss_pct: state.maxDailyLossPct.trim() === "" ? null : state.maxDailyLossPct,
  };
}
