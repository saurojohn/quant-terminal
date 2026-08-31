import { describe, expect, it } from "vitest";
import {
  leverageSymbols,
  simulatedPeriod,
  toAttributionBars,
  toDrawdownLineData,
  toEquityLineData,
  toLeverageLineData,
} from "./resultData";
import type { AttributionOut, EquityPointOut } from "./types";

function point(ts: string, equity: string, leverage: Record<string, number> = {}): EquityPointOut {
  return {
    ts,
    equity,
    wallet_balance: equity,
    used_margin: "0",
    gross_exposure: "0",
    leverage,
  };
}

describe("toEquityLineData", () => {
  it("maps ts/equity straight through as time/value pairs", () => {
    const points = [point("2024-01-01T00:00:00Z", "1000"), point("2024-01-02T00:00:00Z", "1100")];
    const line = toEquityLineData(points);
    expect(line).toHaveLength(2);
    expect(line[1].value).toBe(1100);
  });
});

describe("toDrawdownLineData", () => {
  it("is zero while the curve is at or above its running peak", () => {
    const points = [
      point("2024-01-01T00:00:00Z", "1000"),
      point("2024-01-02T00:00:00Z", "1200"),
    ];
    const line = toDrawdownLineData(points);
    expect(line.map((p) => p.value)).toEqual([0, 0]);
  });

  it("computes drawdown against the peak seen so far, not the immediately preceding point", () => {
    // 峰值 1200 在第二点确立;第三点从 1200 跌到 900 → 回撤 25%,
    // 不是相对第二个点(1200)自己的"下一步"这种局部比较——这里恰好一致,
    // 关键是第四点验证峰值不会被后续的反弹或再跌重置。
    const points = [
      point("t0", "1000"),
      point("t1", "1200"),
      point("t2", "900"),
      point("t3", "1100"), // 仍低于峰值 1200,回撤应为 (1200-1100)/1200
    ];
    const line = toDrawdownLineData(points);
    expect(line[2].value).toBeCloseTo(0.25, 6);
    expect(line[3].value).toBeCloseTo((1200 - 1100) / 1200, 6);
  });

  it("never resets the peak after a new high is exceeded and then given back", () => {
    const points = [point("t0", "1000"), point("t1", "2000"), point("t2", "500")];
    const line = toDrawdownLineData(points);
    expect(line[2].value).toBeCloseTo((2000 - 500) / 2000, 6);
  });
});

describe("leverageSymbols", () => {
  it("collects the union of symbols across all points, sorted", () => {
    const points = [
      point("t0", "1000", { "ETH/USDT:USDT": 2 }),
      point("t1", "1000", { "BTC/USDT:USDT": 3, "ETH/USDT:USDT": 2 }),
    ];
    expect(leverageSymbols(points)).toEqual(["BTC/USDT:USDT", "ETH/USDT:USDT"]);
  });

  it("returns an empty list when no point ever carried leverage (e.g. always flat)", () => {
    expect(leverageSymbols([point("t0", "1000")])).toEqual([]);
  });
});

describe("toLeverageLineData", () => {
  it("skips points where the symbol had no position, rather than filling in 0", () => {
    // 中间那个点没有 BTC 仓位——0 倍杠杆和"没有仓位"是不同的信息,
    // 不该被静默地当成同一回事画出来。
    const points = [
      point("t0", "1000", { "BTC/USDT:USDT": 3 }),
      point("t1", "1000", {}),
      point("t2", "1000", { "BTC/USDT:USDT": 5 }),
    ];
    const line = toLeverageLineData(points, "BTC/USDT:USDT");
    expect(line).toHaveLength(2);
    expect(line.map((p) => p.value)).toEqual([3, 5]);
  });
});

describe("toAttributionBars", () => {
  function attribution(overrides: Partial<AttributionOut> = {}): AttributionOut {
    return {
      price_pnl: "100",
      fees: "10",
      funding_cost: "5",
      liquidation_loss: "0",
      wallet_change: "85",
      residual: "0",
      ...overrides,
    };
  }

  it("keeps price_pnl's sign but flips fees/funding/liquidation to negative", () => {
    const bars = toAttributionBars(attribution());
    const byKey = Object.fromEntries(bars.map((b) => [b.key, b.value]));
    expect(byKey.price_pnl).toBe(100);
    expect(byKey.fees).toBe(-10);
    expect(byKey.funding_cost).toBe(-5);
    expect(byKey.liquidation_loss).toBe(-0);
  });

  it("turns a funding *income* (negative funding_cost) into a positive bar", () => {
    // funding_cost 为负表示净收入(见后端 attribute() 的符号约定);
    // 取负号展示后应当是正的一根柱子,不能被误画成"拖累收益"。
    const bars = toAttributionBars(attribution({ funding_cost: "-20" }));
    const funding = bars.find((b) => b.key === "funding_cost");
    expect(funding?.value).toBe(20);
  });

  it("sums back to the wallet change when nothing is dropped", () => {
    const a = attribution();
    const bars = toAttributionBars(a);
    const total = bars.reduce((sum, b) => sum + b.value, 0);
    expect(total).toBeCloseTo(Number(a.wallet_change), 6);
  });
});

describe("simulatedPeriod", () => {
  function pts(...timestamps: string[]): EquityPointOut[] {
    return timestamps.map((ts) => ({
      ts, equity: "100000", wallet_balance: "100000",
      used_margin: "0", gross_exposure: "0", leverage: {},
    }));
  }

  it("没有点时返回 null,而不是编一个区间出来", () => {
    expect(simulatedPeriod([], "2024-01-01T00:00:00Z")).toBeNull();
  });

  it("区间吻合时不标为「有差异」", () => {
    const p = simulatedPeriod(
      pts("2025-07-01T00:00:00Z", "2026-08-17T00:00:00Z"), "2025-07-01T00:00:00Z",
    );
    expect(p?.differs).toBe(false);
    expect(p?.missingHeadDays).toBe(0);
  });

  it("最后一根 bar 天然早于请求终点,不算差异", () => {
    // 只看头部——尾部差几个小时是每个回测都有的正常现象。
    const p = simulatedPeriod(
      pts("2025-07-01T00:00:00Z", "2026-08-16T23:00:00Z"), "2025-07-01T00:00:00Z",
    );
    expect(p?.differs).toBe(false);
  });

  it("**实测那一例:请求 2024-01-01,实际 2025-06-15**", () => {
    const p = simulatedPeriod(
      pts("2025-06-15T18:00:00Z", "2026-08-17T01:00:00Z"), "2024-01-01T00:00:00Z",
    );
    expect(p?.differs).toBe(true);
    // 531 天 18 小时 —— 2024 是闰年(366 天)+ 到 6/15 的 165 天,再加 18 小时。
    expect(p!.missingHeadDays).toBeCloseTo(531.75, 2);
    expect(p?.actualStart).toBe("2025-06-15T18:00:00Z");
  });

  it("一天以内的出入不标红", () => {
    const p = simulatedPeriod(
      pts("2025-07-01T06:00:00Z", "2026-08-17T00:00:00Z"), "2025-07-01T00:00:00Z",
    );
    expect(p?.differs).toBe(false);
  });

  it("实际起点早于请求起点时不显示成负天数", () => {
    const p = simulatedPeriod(
      pts("2025-06-01T00:00:00Z", "2026-08-17T00:00:00Z"), "2025-07-01T00:00:00Z",
    );
    expect(p?.missingHeadDays).toBe(0);
    expect(p?.differs).toBe(false);
  });
});
