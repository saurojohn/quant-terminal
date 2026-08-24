import { describe, expect, it } from "vitest";
import {
  buildAutoTradeConfigIn,
  emptyAutoTradeFormState,
  stateFromConfig,
  validateAutoTradeForm,
} from "./autoTradeFormState";
import type { AutoTradeConfigOut } from "./types";

function baseState() {
  return { ...emptyAutoTradeFormState(), modelId: 4, universeId: 10 };
}

describe("validateAutoTradeForm", () => {
  it("accepts a complete valid form", () => {
    expect(validateAutoTradeForm(baseState())).toEqual({});
  });

  it("requires a model", () => {
    expect(validateAutoTradeForm({ ...baseState(), modelId: null })).toHaveProperty("modelId");
  });

  it("requires a universe", () => {
    expect(validateAutoTradeForm({ ...baseState(), universeId: null })).toHaveProperty("universeId");
  });

  it("rejects a non-positive top_n", () => {
    expect(validateAutoTradeForm({ ...baseState(), topN: 0 })).toHaveProperty("topN");
  });

  it("rejects a non-positive leverage cap", () => {
    expect(validateAutoTradeForm({ ...baseState(), leverageCap: "0" })).toHaveProperty("leverageCap");
    expect(validateAutoTradeForm({ ...baseState(), leverageCap: "not-a-number" })).toHaveProperty("leverageCap");
  });

  it("rejects a margin buffer outside [0, 1)", () => {
    expect(validateAutoTradeForm({ ...baseState(), marginBuffer: "1" })).toHaveProperty("marginBuffer");
    expect(validateAutoTradeForm({ ...baseState(), marginBuffer: "-0.1" })).toHaveProperty("marginBuffer");
  });

  it("accepts a margin buffer of exactly 0", () => {
    expect(validateAutoTradeForm({ ...baseState(), marginBuffer: "0" })).toEqual({});
  });

  it("does not require max_notional_per_tick for a paper account", () => {
    expect(validateAutoTradeForm({ ...baseState(), enabled: true })).toEqual({});
  });

  it("does not require max_notional_per_tick for a disabled draft live config", () => {
    expect(
      validateAutoTradeForm({ ...baseState(), enabled: false }, { isLive: true }),
    ).toEqual({});
  });

  it("requires max_notional_per_tick for an enabled live account", () => {
    expect(
      validateAutoTradeForm({ ...baseState(), enabled: true }, { isLive: true }),
    ).toHaveProperty("maxNotionalPerTick");
  });

  it("rejects a non-positive max_notional_per_tick for an enabled live account", () => {
    expect(
      validateAutoTradeForm(
        { ...baseState(), enabled: true, maxNotionalPerTick: "0" },
        { isLive: true },
      ),
    ).toHaveProperty("maxNotionalPerTick");
  });

  it("accepts an enabled live account once all three safety valves are set", () => {
    // **三条缺一不可。** 前两条约束"单次调仓能做多大动作",第三、四条
    // (回撤/日亏)是唯一会因为"在亏钱"而停手的——只填名义价值上限,
    // 一个持续给错方向的模型可以每小时亏一轮、连亏几十轮。
    expect(
      validateAutoTradeForm(
        {
          ...baseState(),
          enabled: true,
          maxNotionalPerTick: "10000",
          maxDrawdownPct: "0.15",
          maxDailyLossPct: "0.10",
        },
        { isLive: true },
      ),
    ).toEqual({});
  });

  it("rejects an enabled live account that only set the notional cap", () => {
    const errors = validateAutoTradeForm(
      { ...baseState(), enabled: true, maxNotionalPerTick: "10000" },
      { isLive: true },
    );
    expect(errors.maxDrawdownPct).toBeTruthy();
    expect(errors.maxDailyLossPct).toBeTruthy();
  });

  it("rejects a drawdown limit of 100% — that is not a limit", () => {
    // 填 1 会让人以为配了风控,实际上等于没配。
    const errors = validateAutoTradeForm(
      {
        ...baseState(), enabled: true, maxNotionalPerTick: "10000",
        maxDrawdownPct: "1", maxDailyLossPct: "0.10",
      },
      { isLive: true },
    );
    expect(errors.maxDrawdownPct).toBeTruthy();
  });

  it("rejects a zero drawdown limit — every account would trip instantly", () => {
    const errors = validateAutoTradeForm(
      {
        ...baseState(), enabled: true, maxNotionalPerTick: "10000",
        maxDrawdownPct: "0", maxDailyLossPct: "0.10",
      },
      { isLive: true },
    );
    expect(errors.maxDrawdownPct).toBeTruthy();
  });
});

describe("buildAutoTradeConfigIn", () => {
  it("maps form state onto the API shape", () => {
    const request = buildAutoTradeConfigIn(baseState());
    expect(request).toEqual({
      model_id: 4,
      universe_id: 10,
      enabled: false,
      top_n: 3,
      allow_short: false,
      leverage_cap: "1",
      interval: "1h",
      min_rebalance_interval_minutes: 60,
      margin_buffer: "0.10",
      min_weight_change: "0.005",
      min_score: null,
      maker_offset_bps: null,
      max_notional_per_tick: null, max_bar_participation: null,
      max_drawdown_pct: null,
      max_daily_loss_pct: null,
    });
  });

  it("passes through a set max_notional_per_tick instead of null", () => {
    const request = buildAutoTradeConfigIn({ ...baseState(), maxNotionalPerTick: "10000" });
    expect(request.max_notional_per_tick).toBe("10000");
  });
});

describe("stateFromConfig", () => {
  it("round-trips a fetched config back into editable form state", () => {
    const config: AutoTradeConfigOut = {
      account_id: 51, model_id: 4, universe_id: 10, enabled: true, top_n: 1, allow_short: false,
      leverage_cap: "1.0000", interval: "1h", min_rebalance_interval_minutes: 1,
      margin_buffer: "0.1000000000", min_weight_change: "0.0050000000", min_score: null, maker_offset_bps: null, max_notional_per_tick: null, max_bar_participation: null,
    max_drawdown_pct: null, max_daily_loss_pct: null,
      kill_switch_tripped: false, kill_switch_reason: null, last_run_at: null,
      created_at: "2026-08-11T13:26:03Z", updated_at: "2026-08-11T13:26:03Z",
    };
    const state = stateFromConfig(config);
    expect(state.modelId).toBe(4);
    expect(state.enabled).toBe(true);
    expect(state.topN).toBe(1);
    expect(state.leverageCap).toBe("1.0000");
    expect(state.maxNotionalPerTick).toBe("");
    expect(validateAutoTradeForm(state)).toEqual({});
  });

  it("round-trips a set max_notional_per_tick", () => {
    const config: AutoTradeConfigOut = {
      account_id: 51, model_id: 4, universe_id: 10, enabled: true, top_n: 1, allow_short: false,
      leverage_cap: "1.0000", interval: "1h", min_rebalance_interval_minutes: 1,
      margin_buffer: "0.1000000000", min_weight_change: "0.0050000000",
      min_score: null,
      maker_offset_bps: null, max_notional_per_tick: "10000.00000000", max_bar_participation: null,
      max_drawdown_pct: null, max_daily_loss_pct: null,
      kill_switch_tripped: false, kill_switch_reason: null, last_run_at: null,
      created_at: "2026-08-11T13:26:03Z", updated_at: "2026-08-11T13:26:03Z",
    };
    expect(stateFromConfig(config).maxNotionalPerTick).toBe("10000.00000000");
  });
});

function savedConfig(): AutoTradeConfigOut {
  return {
    account_id: 51, model_id: 4, universe_id: 10, enabled: true, top_n: 1, allow_short: false,
    leverage_cap: "1.0000", interval: "1h", min_rebalance_interval_minutes: 1,
    margin_buffer: "0.1000000000", min_weight_change: "0.0050000000",
    min_score: null,
    maker_offset_bps: null, max_notional_per_tick: null, max_bar_participation: null,
    max_drawdown_pct: null, max_daily_loss_pct: null,
    kill_switch_tripped: false, kill_switch_reason: null, last_run_at: null,
    created_at: "2026-08-11T13:26:03Z", updated_at: "2026-08-11T13:26:03Z",
  };
}

describe("最低分门槛", () => {
  it("留空是合法配置——表示不设门槛", () => {
    const errors = validateAutoTradeForm({ ...baseState(), minScore: "" });
    expect(errors.minScore).toBeUndefined();
  });

  it("留空时不往后端发 0", () => {
    // `min_score: 0` 的含义是"只做预测为正的",和"不设门槛"完全是两回事。
    expect(buildAutoTradeConfigIn({ ...baseState(), minScore: "" }).min_score).toBeNull();
  });

  it("负门槛合法——「只要不是太差就做」是一个真实的策略立场", () => {
    const errors = validateAutoTradeForm({ ...baseState(), minScore: "-0.002" });
    expect(errors.minScore).toBeUndefined();
    expect(buildAutoTradeConfigIn({ ...baseState(), minScore: "-0.002" }).min_score).toBe("-0.002");
  });

  it("不校验上界——打分的尺度随模型而变,写死范围会误伤合理配置", () => {
    expect(validateAutoTradeForm({ ...baseState(), minScore: "5" }).minScore).toBeUndefined();
  });

  it("不是数字的挡下来", () => {
    expect(validateAutoTradeForm({ ...baseState(), minScore: "高一点" }).minScore).toBeDefined();
  });

  it("原样带回已保存的门槛,不把它变成空", () => {
    const state = stateFromConfig({ ...savedConfig(), min_score: "0.0012" });
    expect(state.minScore).toBe("0.0012");
  });
});

describe("挂单调仓偏移", () => {
  it("默认关着——既有账户仍然走市价单", () => {
    expect(emptyAutoTradeFormState().makerOffsetBps).toBe("");
    expect(buildAutoTradeConfigIn(baseState()).maker_offset_bps).toBeNull();
  });

  it("留空写 null 不写 0", () => {
    // `maker_offset_bps: 0` 的含义是"挂在标记价上"(最激进的挂单位置),
    // 和"走市价单"完全是两回事。
    const state = { ...baseState(), makerOffsetBps: "   " };
    expect(buildAutoTradeConfigIn(state).maker_offset_bps).toBeNull();
  });

  it("0 是合法值——挂在标记价上", () => {
    expect(validateAutoTradeForm({ ...baseState(), makerOffsetBps: "0" }).makerOffsetBps).toBeUndefined();
    expect(buildAutoTradeConfigIn({ ...baseState(), makerOffsetBps: "0" }).maker_offset_bps).toBe("0");
  });

  it("挡住量级离谱的值", () => {
    // 想写「0.05%」却写成 5000 的话,单是挂到 50% 之外、永远不会成交
    // ——那是这一轮静默地什么都不做,几天后才发现策略没在交易。
    expect(validateAutoTradeForm({ ...baseState(), makerOffsetBps: "5000" }).makerOffsetBps).toBeDefined();
  });

  it("负数不合法——那会挂到能立即成交的一侧,变成吃单", () => {
    expect(validateAutoTradeForm({ ...baseState(), makerOffsetBps: "-5" }).makerOffsetBps).toBeDefined();
  });

  it("不是数字的挡下来", () => {
    expect(validateAutoTradeForm({ ...baseState(), makerOffsetBps: "五个基点" }).makerOffsetBps).toBeDefined();
  });

  it("原样带回已保存的值", () => {
    expect(stateFromConfig({ ...savedConfig(), maker_offset_bps: "5.0000" }).makerOffsetBps).toBe("5.0000");
  });
});

describe("单标的流动性上限(maxBarParticipation)", () => {
  it("默认关闭 —— 与这个字段加入之前的行为一致", () => {
    expect(emptyAutoTradeFormState().maxBarParticipation).toBe("");
    expect(buildAutoTradeConfigIn(baseState()).max_bar_participation).toBeNull();
  });

  it("填了就原样带进请求", () => {
    expect(
      buildAutoTradeConfigIn({ ...baseState(), maxBarParticipation: "0.05" })
        .max_bar_participation,
    ).toBe("0.05");
  });

  it("留空不算错 —— 这个字段是可选的", () => {
    expect(
      validateAutoTradeForm({ ...baseState(), maxBarParticipation: "" }, { isLive: true }),
    ).not.toHaveProperty("maxBarParticipation");
  });

  it("0 与负数不让提交", () => {
    for (const bad of ["0", "-0.1"]) {
      expect(
        validateAutoTradeForm({ ...baseState(), maxBarParticipation: bad }),
      ).toHaveProperty("maxBarParticipation");
    }
  });

  it("**大于 10 的值当成单位填错拦下** —— 想填 10% 却写了 10", () => {
    // 这个字段是比例不是百分数。写 10 的人多半以为是 10%,而它实际是
    // 1000%——等于把闸开到形同虚设,而且不会有任何提示。
    expect(
      validateAutoTradeForm({ ...baseState(), maxBarParticipation: "10.5" }),
    ).toHaveProperty("maxBarParticipation");
  });

  it("模拟盘账户也能设 —— 它约束的是下单相对市场深度,不是资金安全", () => {
    expect(
      validateAutoTradeForm({ ...baseState(), maxBarParticipation: "0.1" }, { isLive: false }),
    ).not.toHaveProperty("maxBarParticipation");
  });

  it("**填不填它都不影响实盘对回撤/日亏上限的强制要求**", () => {
    // 这条针对的是一次真实的改坏:新字段的校验块把回撤/日亏那个循环
    // 吞了进去,于是实盘账户只要不填流动性上限,就能在没有任何熔断阈值的
    // 情况下开启自动调仓。
    const live = { ...baseState(), enabled: true, maxNotionalPerTick: "10000" };
    for (const participation of ["", "0.1"]) {
      const errors = validateAutoTradeForm(
        { ...live, maxBarParticipation: participation, maxDrawdownPct: "", maxDailyLossPct: "" },
        { isLive: true },
      );
      expect(errors).toHaveProperty("maxDrawdownPct");
      expect(errors).toHaveProperty("maxDailyLossPct");
    }
  });
});
