import { describe, expect, it } from "vitest";
import { drawdownHeadroom, summarize, toEquitySeries } from "./equityData";
import type { AccountEquityPointOut } from "./types";

function pts(...equities: number[]): AccountEquityPointOut[] {
  return equities.map((e, i) => ({
    ts: `2026-08-${String(i + 1).padStart(2, "0")}T00:00:00Z`,
    equity: String(e),
    wallet_balance: String(e),
    margin_ratio: null,
  }));
}

describe("toEquitySeries", () => {
  it("回撤用的是「截至该时刻」的高点,不是全区间最大值", () => {
    // 100 → 120 → 90。如果用全区间最大值 120 当基线,第一个点会显示
    // 回撤 16.7%——那时候 120 还没发生,等于把未来信息画进了过去。
    const series = toEquitySeries(pts(100, 120, 90));
    expect(series[0].drawdown).toBe(0);
    expect(series[1].drawdown).toBe(0);
    expect(series[2].drawdown).toBeCloseTo(0.25);
  });

  it("单调上涨时回撤恒为 0", () => {
    expect(toEquitySeries(pts(100, 110, 120)).every((p) => p.drawdown === 0)).toBe(true);
  });

  it("回撤恒非负", () => {
    expect(toEquitySeries(pts(100, 90, 200)).every((p) => p.drawdown >= 0)).toBe(true);
  });

  it("跳过解析不出数字的采样,而不是让 NaN 传进图表", () => {
    const bad: AccountEquityPointOut[] = [
      { ts: "2026-08-01T00:00:00Z", equity: "abc", wallet_balance: "0", margin_ratio: null },
      ...pts(100),
    ];
    const series = toEquitySeries(bad);
    expect(series).toHaveLength(1);
    expect(series[0].equity).toBe(100);
  });

  it("峰值为 0 时不产生除零", () => {
    expect(toEquitySeries(pts(0, 0))[1].drawdown).toBe(0);
  });
});

describe("summarize", () => {
  it("给出起点、终点、高点与两种回撤", () => {
    const s = summarize(pts(100, 150, 120));
    expect(s.first).toBe(100);
    expect(s.last).toBe(120);
    expect(s.peak).toBe(150);
    expect(s.currentDrawdown).toBeCloseTo(0.2);
    expect(s.maxDrawdown).toBeCloseTo(0.2);
    expect(s.totalReturn).toBeCloseTo(0.2);
  });

  it("最大回撤记的是区间内出现过的最深处,不是当下这一刻", () => {
    // 100 → 50(回撤 50%)→ 95(回撤降到 5%)。当下只有 5%,但这段区间
    // 确实经历过 50%——两个数问的是不同的问题,都要留。
    const s = summarize(pts(100, 50, 95));
    expect(s.currentDrawdown).toBeCloseTo(0.05);
    expect(s.maxDrawdown).toBeCloseTo(0.5);
  });

  it("空序列全部返回 null,而不是 0", () => {
    // 0 会被读成"没有回撤、收益为零",而真相是"还没有数据"。
    const s = summarize([]);
    expect(s.last).toBeNull();
    expect(s.maxDrawdown).toBeNull();
    expect(s.totalReturn).toBeNull();
  });

  it("起点为 0 时收益率是 null 而不是 Infinity", () => {
    expect(summarize(pts(0, 100)).totalReturn).toBeNull();
  });
});

describe("drawdownHeadroom", () => {
  it("给出当前回撤占阈值的比例", () => {
    expect(drawdownHeadroom(0.075, 0.15)).toBeCloseTo(0.5);
  });

  it("超过阈值时封顶在 1", () => {
    expect(drawdownHeadroom(0.3, 0.15)).toBe(1);
  });

  it("没配阈值时返回 null", () => {
    // 画一个 0% 的进度条会暗示有一条并不存在的防线。
    expect(drawdownHeadroom(0.1, null)).toBeNull();
  });

  it("没有回撤数据时返回 null", () => {
    expect(drawdownHeadroom(null, 0.15)).toBeNull();
  });
});
