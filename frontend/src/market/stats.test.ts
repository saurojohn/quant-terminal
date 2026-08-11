import { describe, expect, it } from "vitest";
import { computeDailyStats, formatCountdown } from "./stats";
import type { Kline } from "./types";

function bar(openTime: string, close: string, quoteVolume: string): Kline {
  return {
    open_time: openTime,
    open: close,
    high: close,
    low: close,
    close,
    volume: "1",
    quote_volume: quoteVolume,
    trades: 1,
  };
}

describe("computeDailyStats", () => {
  it("涨跌幅用最早与最新收盘价计算", () => {
    const bars = [
      bar("2026-01-01T00:00:00Z", "100", "10"),
      bar("2026-01-01T01:00:00Z", "110", "10"),
    ];
    const { changePct } = computeDailyStats(bars);
    expect(changePct).toBeCloseTo(10);
  });

  it("跌幅算出负数", () => {
    const bars = [bar("2026-01-01T00:00:00Z", "100", "10"), bar("2026-01-01T01:00:00Z", "90", "10")];
    expect(computeDailyStats(bars).changePct).toBeCloseTo(-10);
  });

  it("不依赖输入顺序 —— 内部按时间重排序", () => {
    const outOfOrder = [
      bar("2026-01-01T01:00:00Z", "110", "10"),
      bar("2026-01-01T00:00:00Z", "100", "10"),
    ];
    expect(computeDailyStats(outOfOrder).changePct).toBeCloseTo(10);
  });

  it("成交额只累加最近 24 根,丢弃多取的第 25 根", () => {
    const bars = Array.from({ length: 25 }, (_, i) =>
      bar(`2026-01-01T${String(i).padStart(2, "0")}:00:00Z`, "100", "1"),
    );
    // 25 根每根成交额 1,若把第 0 根(多取的锚点)也算进去会得到 25,
    // 正确答案应是丢掉最早一根后的 24。
    expect(computeDailyStats(bars).quoteVolume).toBe(24);
  });

  it("不足两根数据时返回 null,而不是编造一个 0% 涨跌", () => {
    expect(computeDailyStats([bar("2026-01-01T00:00:00Z", "100", "1")])).toEqual({
      changePct: null,
      quoteVolume: null,
    });
    expect(computeDailyStats([])).toEqual({ changePct: null, quoteVolume: null });
  });

  it("锚点价格为 0 时不做除法,返回 null 而不是 Infinity", () => {
    const bars = [bar("2026-01-01T00:00:00Z", "0", "1"), bar("2026-01-01T01:00:00Z", "100", "1")];
    expect(computeDailyStats(bars).changePct).toBeNull();
  });
});

describe("formatCountdown", () => {
  it("格式化为 HH:MM:SS", () => {
    const now = new Date("2026-01-01T00:00:00Z");
    const target = new Date("2026-01-01T01:02:03Z").toISOString();
    expect(formatCountdown(target, now)).toBe("01:02:03");
  });

  it("已过去的时刻返回 00:00:00,而不是负数", () => {
    const now = new Date("2026-01-01T01:00:00Z");
    const target = new Date("2026-01-01T00:00:00Z").toISOString();
    expect(formatCountdown(target, now)).toBe("00:00:00");
  });

  it("恰好为 0 时同样是 00:00:00", () => {
    const now = new Date("2026-01-01T00:00:00Z");
    expect(formatCountdown(now.toISOString(), now)).toBe("00:00:00");
  });
});
