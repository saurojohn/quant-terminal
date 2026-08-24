import { describe, expect, it } from "vitest";
import { buildRequest, emptyFormState, validateForm, type BacktestFormState } from "./formValidation";

function validState(overrides: Partial<BacktestFormState> = {}): BacktestFormState {
  return {
    ...emptyFormState(),
    strategyKey: "momentum_rotation",
    symbols: ["BTC/USDT:USDT"],
    startDate: "2024-01-01",
    endDate: "2024-06-01",
    initialCapital: "100000",
    leverage: "1",
    makerFee: "-0.0001",
    takerFee: "0.00075",
    // 滑点现在是必填——它此前是这个表单里唯一不校验、还预填了 0 的
    // 执行成本字段,而 0 是"假设每笔都按理想价成交"这个相当强的假设。
    slippageBps: "5",
    impactBps: "0",
    fillRequiresTradeThrough: false,
    ...overrides,
  };
}

describe("validateForm", () => {
  it("passes for a fully filled-in, internally consistent form", () => {
    expect(validateForm(validState(), {})).toEqual({});
  });

  it("requires a strategy to be selected", () => {
    expect(validateForm(validState({ strategyKey: "" }), {})).toHaveProperty("strategyKey");
  });

  it("requires at least one symbol", () => {
    expect(validateForm(validState({ symbols: [] }), {})).toHaveProperty("symbols");
  });

  it("rejects end date not after start date", () => {
    const errors = validateForm(
      validState({ startDate: "2024-06-01", endDate: "2024-01-01" }),
      {},
    );
    expect(errors).toHaveProperty("endDate");
  });

  it("rejects end date equal to start date", () => {
    const errors = validateForm(
      validState({ startDate: "2024-01-01", endDate: "2024-01-01" }),
      {},
    );
    expect(errors).toHaveProperty("endDate");
  });

  it.each(["0", "-100", "abc", ""])("rejects a non-positive initial_capital %s", (value) => {
    expect(validateForm(validState({ initialCapital: value }), {})).toHaveProperty(
      "initialCapital",
    );
  });

  it.each(["0", "-1", "1.5", "abc"])("rejects a non-positive-integer leverage %s", (value) => {
    expect(validateForm(validState({ leverage: value }), {})).toHaveProperty("leverage");
  });

  it("requires maker_fee — no default is guessed client-side either", () => {
    expect(validateForm(validState({ makerFee: "" }), {})).toHaveProperty("makerFee");
  });

  it("requires taker_fee", () => {
    expect(validateForm(validState({ takerFee: "" }), {})).toHaveProperty("takerFee");
  });

  it("accepts a negative maker_fee (Gate.io maker rebates are negative)", () => {
    expect(validateForm(validState({ makerFee: "-0.0002" }), {})).toEqual({});
  });

  it("surfaces param-level errors passed in from ParamsForm", () => {
    const errors = validateForm(validState(), { top_n: "必须为正整数" });
    expect(errors.top_n).toBe("必须为正整数");
  });
});

describe("buildRequest", () => {
  it("stamps start/end as UTC midnight rather than relying on browser-local parsing", () => {
    const request = buildRequest(validState({ startDate: "2024-03-01", endDate: "2024-03-02" }));
    expect(request.start).toBe("2024-03-01T00:00:00Z");
    expect(request.end).toBe("2024-03-02T00:00:00Z");
  });

  it("defaults liquidation_fee_rate to 0 when left blank", () => {
    const request = buildRequest(validState({ liquidationFeeRate: "" }));
    expect(request.fee_config.liquidation_fee_rate).toBe("0");
  });

  it("滑点原样传过去,不再悄悄补一个 0", () => {
    expect(buildRequest(validState({ slippageBps: "0" })).slippage_config.bps).toBe("0");
    expect(buildRequest(validState({ slippageBps: "7.5" })).slippage_config.bps).toBe("7.5");
  });

  it("passes fee values through verbatim, as strings (Decimal on the wire)", () => {
    const request = buildRequest(validState({ makerFee: "-0.0001", takerFee: "0.00075" }));
    expect(request.fee_config.maker_fee).toBe("-0.0001");
    expect(request.fee_config.taker_fee).toBe("0.00075");
  });

  it("coerces leverage to a number", () => {
    const request = buildRequest(validState({ leverage: "5" }));
    expect(request.leverage).toBe(5);
    expect(typeof request.leverage).toBe("number");
  });
});

describe("滑点校验", () => {
  it("留空不通过——0 必须是一次决定,不是一个没人看见的默认值", () => {
    // 手续费填错会被硬拒,滑点填 0 却一路绿灯:这是回测里唯一一个可以
    // 悄悄假设"完美成交"的执行成本字段,而换手越高的策略被它抬得越多。
    const errors = validateForm(validState({ slippageBps: "" }), {});
    expect(errors.slippageBps).toBeTruthy();
  });

  it("显式填 0 是允许的", () => {
    expect(validateForm(validState({ slippageBps: "0" }), {}).slippageBps).toBeUndefined();
  });

  it("非数字不通过", () => {
    expect(validateForm(validState({ slippageBps: "abc" }), {}).slippageBps).toBeTruthy();
  });

  it("负滑点不通过——那意味着每笔都成交在更好的价格上", () => {
    // 不是保守估计,是白送:回测收益会被系统性抬高,而且抬得毫无道理。
    expect(validateForm(validState({ slippageBps: "-5" }), {}).slippageBps).toBeTruthy();
  });
});

describe("冲击成本系数(impactBps)", () => {
  it("默认关闭 —— 与这个字段加入之前的行为一致", () => {
    expect(emptyFormState().impactBps).toBe("0");
    expect(buildRequest(validState()).slippage_config.impact_bps_at_full_bar).toBe("0");
  });

  it("填了就原样带进请求", () => {
    expect(
      buildRequest(validState({ impactBps: "150" })).slippage_config.impact_bps_at_full_bar,
    ).toBe("150");
  });

  it("空串按 0 处理,不发一个空字符串给后端", () => {
    // 后端那边是 Decimal 字段,空串会变成一次 422,而用户看到的是"我什么
    // 都没填怎么就错了"。
    expect(
      buildRequest(validState({ impactBps: "" })).slippage_config.impact_bps_at_full_bar,
    ).toBe("0");
  });

  it("负数不让提交 —— 负的冲击成本意味着单越大成交价越好", () => {
    expect(validateForm(validState({ impactBps: "-1" }), {}).impactBps).toBeTruthy();
  });

  it("非数字不让提交", () => {
    expect(validateForm(validState({ impactBps: "abc" }), {}).impactBps).toBeTruthy();
  });

  it("**留空不算错**——这个字段是可选的,不该一进表单就亮红", () => {
    expect(validateForm(validState({ impactBps: "" }), {}).impactBps).toBeUndefined();
  });
});

describe("挂单成交判据(fillRequiresTradeThrough)", () => {
  it("默认「触及即成交」 —— 与这个字段加入之前的行为一致", () => {
    expect(emptyFormState().fillRequiresTradeThrough).toBe(false);
    expect(buildRequest(validState()).slippage_config.fill_requires_trade_through).toBe(false);
  });

  it("选了「要求穿过」就带进请求", () => {
    expect(
      buildRequest(validState({ fillRequiresTradeThrough: true })).slippage_config
        .fill_requires_trade_through,
    ).toBe(true);
  });
});
